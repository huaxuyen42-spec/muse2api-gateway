"""Muse 生成引擎：用真实网页会话驱动 muse.ai 完成生图/生视频。

已验证流程：
  注入 cookie -> 打开 https://muse.ai/ -> 定位 textarea(placeholder=消息)
  -> Input.insertText 填入 -> 点「发送」
  -> 等待新的附件容器 [data-testid^=hatch-chat-attachment-presentation-]
  -> 从该容器内的 img/video 取 blob 字节 -> 落盘
"""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import http.client
import ipaddress
import mimetypes
import math
import urllib.error
import urllib.parse
import urllib.request
import json
import logging
import os
import re
import shutil
import struct
import socket
import subprocess
import tempfile
import threading
import time
import uuid
import unicodedata

from cdp import CDP, http_json
from proxy import HTTPProxyRelay, request_proxy_context

log = logging.getLogger("muse2api")

ATT_SEL = '[data-testid^="hatch-chat-attachment-presentation-"]'
# 参考素材上限对齐 muse.ai 网页端（maxFilesPerUpload=10 / maxFileSize=40 MiB /
# maxVideoDurationSeconds=120）。常量名沿用 *_IMAGES，但统计的是全部素材。
MAX_REFERENCE_IMAGES = 10
MAX_REFERENCE_IMAGE_BYTES = 40 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 100 * 1024 * 1024
MAX_REFERENCE_VIDEO_SECONDS = 120
_MIB = 1024 * 1024

# 允许上传到 muse 输入框的素材类型 -> 落盘扩展名。
# 图片/视频/文档取自 muse 前端白名单；音频不在白名单里，但输入框接受，
# 且实测模型能读出 wav 的内容，所以一并放开。
REFERENCE_MIME_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/heic": ".heic", "image/heif": ".heif",
    "image/avif": ".avif",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/3gpp": ".3gp",
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/mp4": ".m4a",
    "audio/ogg": ".ogg", "audio/flac": ".flac", "audio/aac": ".aac",
    "audio/opus": ".opus",
    "application/pdf": ".pdf", "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}
_MIME_ALIASES = {
    "image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg",
    "video/x-m4v": "video/mp4", "video/mov": "video/quicktime",
    "audio/mp3": "audio/mpeg", "audio/x-mp3": "audio/mpeg", "audio/mpeg3": "audio/mpeg",
    "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/vnd.wave": "audio/wav",
    "audio/x-m4a": "audio/mp4", "audio/m4a": "audio/mp4", "audio/x-flac": "audio/flac",
    "audio/x-aac": "audio/aac", "audio/aacp": "audio/aac",
}
# 这些声明类型不可信，按文件头识别
_GENERIC_MIMES = {"", "application/octet-stream", "binary/octet-stream",
                  "application/binary", "application/unknown"}


def reference_kind(mime: str) -> str:
    """image / video / audio / document。"""
    head = (mime or "").split("/", 1)[0]
    return head if head in ("image", "video", "audio") else "document"


def _sniff_mime(data: bytes) -> str | None:
    """按文件头识别素材类型；识别不了返回 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4"
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand.startswith(b"3g"):
            return "video/3gpp"
        return "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if data[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "audio/aac"
    if data.startswith(b"OggS"):
        return "audio/opus" if b"OpusHead" in data[:64] else "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return None


def _mp4_duration(data: bytes) -> float | None:
    """读 mp4/mov 的 moov/mvhd 时长（秒）；解析不了返回 None。"""
    def boxes(start: int, end: int):
        pos = start
        while pos + 8 <= end:
            size = int.from_bytes(data[pos:pos + 4], "big")
            kind = data[pos + 4:pos + 8]
            header = 8
            if size == 1 and pos + 16 <= end:
                size = int.from_bytes(data[pos + 8:pos + 16], "big")
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                return
            yield kind, pos + header, pos + size
            pos += size

    for kind, body, end in boxes(0, len(data)):
        if kind != b"moov":
            continue
        for sub, sbody, send in boxes(body, end):
            if sub != b"mvhd" or send - sbody < 20:
                continue
            if data[sbody] == 1:
                if send - sbody < 32:
                    return None
                scale = int.from_bytes(data[sbody + 20:sbody + 24], "big")
                duration = int.from_bytes(data[sbody + 24:sbody + 32], "big")
            else:
                scale = int.from_bytes(data[sbody + 12:sbody + 16], "big")
                duration = int.from_bytes(data[sbody + 16:sbody + 20], "big")
            return duration / scale if scale else None
    return None


def _webm_duration(data: bytes) -> float | None:
    """Read EBML Segment/Info duration; unknown or malformed metadata fails closed."""
    def vint(pos, end, keep_marker=False):
        if pos >= end or not data[pos]:
            raise ValueError("invalid EBML integer")
        width = 1
        while width <= 8 and not (data[pos] & (0x80 >> (width - 1))):
            width += 1
        if width > 8 or pos + width > end:
            raise ValueError("truncated EBML integer")
        value = int.from_bytes(data[pos:pos + width], "big")
        if not keep_marker:
            value &= (1 << (7 * width)) - 1
            if value == (1 << (7 * width)) - 1:
                value = None
        return value, pos + width

    def elements(start, end):
        while start < end:
            tag, pos = vint(start, end, True)
            size, body = vint(pos, end)
            stop = end if size is None else body + size
            if stop > end or stop <= start:
                raise ValueError("invalid EBML element size")
            yield tag, body, stop
            start = stop

    try:
        for tag, body, end in elements(0, len(data)):
            if tag != 0x18538067:  # Segment
                continue
            for tag, body, end in elements(body, end):
                if tag != 0x1549A966:  # Info
                    continue
                scale, duration = 1000000, None
                for tag, body, end in elements(body, end):
                    if tag == 0x2AD7B1 and 0 < end - body <= 8:
                        scale = int.from_bytes(data[body:end], "big")
                    elif tag == 0x4489 and end - body in (4, 8):
                        duration = struct.unpack(">f" if end - body == 4 else ">d", data[body:end])[0]
                return duration * scale / 1e9 if duration is not None and scale else None
    except (ValueError, struct.error):
        return None
    return None


# 决定账号生死的核心 cookie（缺失或过期 = 会话失效）
# hatch_sess 是登录凭据；hatch_vml 可由工作区签发，缺少不阻止导入
ESSENTIAL_COOKIES = ("hatch_sess",)


class MuseAuthError(RuntimeError):
    pass


class MuseGenerationError(RuntimeError):
    pass


class MuseQuotaError(MuseGenerationError):
    pass


class MuseVideoLimitError(MuseGenerationError):
    """Account hit a video-only generation limit (weekly/7-day or 24-hour); image/chat remain usable."""

    def __init__(self, message: str, *, limit_kind: str = "WEEKLY_VIDEO_LIMIT", scheduled_task: bool = False):
        super().__init__(message)
        self.limit_kind = limit_kind
        self.scheduled_task = scheduled_task


class MuseProxyError(MuseGenerationError):
    """The account's configured proxy failed; this is not Cookie invalidation."""


class MuseSessionUnavailable(MuseGenerationError):
    """/api/session returned 200 without an assigned workspace.

    muse.ai may rotate hatch_sess / hatch_gw in that same response and revoke the old
    values, so the merged cookies are carried here and callers must keep using them.
    """

    def __init__(self, message: str, cookies: dict | None = None,
                 cookies_exp: dict | None = None, rotated: bool = False):
        super().__init__(message)
        self.cookies = cookies or {}
        self.cookies_exp = cookies_exp or {}
        self.rotated = rotated


class MuseModelRefusalError(MuseGenerationError):
    """Muse completed the turn with text instead of the requested media."""


class MuseServiceBusyError(MuseGenerationError):
    """Muse's own media backend reported a temporary outage (overload / HTTP 503).

    Unlike a refusal this says nothing about the prompt or the account, so the
    generation is retried after a short pause while the time budget allows.
    """


class RefImageSafetyError(MuseGenerationError):
    """A reference image source is forbidden by the configured input policy."""


class _RefImageHTTPHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def __init__(self, address: str):
        super().__init__()
        self.address = address

    def _connection(self, host, connection_type, **kwargs):
        connection = connection_type(host, **kwargs)

        def create_connection(address, timeout, source_address):
            return socket.create_connection((self.address, address[1]), timeout, source_address)

        # Keep the original host for Host, TLS SNI and certificate validation;
        # only the socket destination is pinned to the checked address.
        connection._create_connection = create_connection
        return connection

    def http_open(self, req):
        return self.do_open(lambda host, **kw: self._connection(
            host, http.client.HTTPConnection, **kw), req)

    def https_open(self, req):
        return self.do_open(lambda host, **kw: self._connection(
            host, http.client.HTTPSConnection, **kw), req)


class _NoRefImageRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_public_ref_image(url: str):
    """Open one public HTTP(S) URL with DNS rebinding and redirect checks."""
    for _ in range(11):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RefImageSafetyError("参考图重定向仅允许有效的 http(s) URL")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        checked = []
        for address in addresses:
            ip = ipaddress.ip_address(address[4][0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if not ip.is_global:
                raise RefImageSafetyError(
                    "参考图地址被拒绝：仅允许公网地址；如确需私网抓取，请显式设置 "
                    "MUSE2API_REF_IMAGE_PRIVATE_FETCH=1")
            checked.append(str(ip))
        if not checked:
            raise urllib.error.URLError("参考图域名未解析到地址")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRefImageRedirect(),
            _RefImageHTTPHandler(checked[0]))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            return opener.open(req, timeout=20)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location")
            if exc.code not in (301, 302, 303, 307, 308) or not location:
                raise
            exc.close()
            url = urllib.parse.urljoin(url, location)
    raise urllib.error.URLError("参考图重定向次数过多")


class MuseEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.browser: CDP | None = None
        self._local = threading.local()
        self._start_lock = threading.Lock()
        self._active_contexts: set[str] = set()
        self._contexts_lock = threading.Lock()
        self._proxy_relays: set[HTTPProxyRelay] = set()
        self._download_dirs: set[str] = set()
        self.proxy_resolver = None
        self._last_http_renew: dict[str, float] = {}
        self._log = None
        os.makedirs(cfg.profile_dir, exist_ok=True)

    def _ensure_local(self):
        local = getattr(self, "_local", None)
        if local is None:
            local = threading.local()
            self._local = local
        return local

    @property
    def page(self) -> CDP | None:
        return getattr(self._ensure_local(), "page", None)

    @page.setter
    def page(self, val: CDP | None):
        self._ensure_local().page = val

    @property
    def current_acc_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_acc_id", None)

    @current_acc_id.setter
    def current_acc_id(self, val: str | None):
        self._ensure_local().current_acc_id = val

    @property
    def current_context_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_context_id", None)

    @current_context_id.setter
    def current_context_id(self, val: str | None):
        self._ensure_local().current_context_id = val

    # ---------------- 浏览器生命周期 ----------------
    def _debug_url(self):
        return f"http://127.0.0.1:{self.cfg.cdp_port}/json/version"

    def start(self):
        with self._start_lock:
            if self.proc and self.proc.poll() is None and self.browser:
                return
            env = dict(os.environ)
            env.setdefault("HOME", self.cfg.home_dir)
            env["PATH"] = (self.cfg.extra_path + os.pathsep + env.get("PATH", "")) if self.cfg.extra_path else env.get("PATH", "")
            args = [
                self.cfg.chromium,
                "--headless=new", "--no-sandbox", "--disable-gpu",
                "--disable-dev-shm-usage", "--disable-background-networking",
                "--no-first-run", "--no-default-browser-check",
                "--autoplay-policy=no-user-gesture-required",
                "--mute-audio",
                "--window-size=1440,2400",
                f"--remote-debugging-port={self.cfg.cdp_port}",
                "--remote-allow-origins=*",
                f"--user-data-dir={self.cfg.profile_dir}",
                "about:blank",
            ]
            # 尝试复用已有健康 CDP
            if not self.proc:
                try:
                    v = http_json(self._debug_url(), timeout=1)
                    if v and "webSocketDebuggerUrl" in v:
                        self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                        return
                except Exception:
                    pass

            # 清理残留锁
            for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                lp = os.path.join(self.cfg.profile_dir, lock_name)
                if os.path.exists(lp) or os.path.islink(lp):
                    try:
                        os.unlink(lp)
                    except Exception:
                        pass

            os.makedirs(self.cfg.data_dir, exist_ok=True)
            self._log = open(os.path.join(self.cfg.data_dir, "chromium.log"), "ab", buffering=0)
            cwd_dir = self.cfg.home_dir if (self.cfg.home_dir and os.path.isdir(self.cfg.home_dir)) else None
            try:
                self.proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT,
                                             env=env, cwd=cwd_dir)
            except Exception:
                self._reap_proc()
                raise
            last = None
            for _ in range(90):
                try:
                    v = http_json(self._debug_url(), timeout=2)
                    self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                    return
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    time.sleep(1)
            self._reap_proc()
            raise MuseGenerationError(f"Chromium 启动失败: {last}")

    def _reap_proc(self, terminate_timeout: float = 10, kill_timeout: float = 5):
        """Reap ONLY the Chromium subprocess spawned by this engine and close its log handle (#68)."""
        proc = self.proc
        self.proc = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=terminate_timeout)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        proc.wait(timeout=kill_timeout)
                    except Exception:  # noqa: BLE001
                        pass
            else:
                try:
                    proc.wait(timeout=1)
                except Exception:  # noqa: BLE001
                    pass
        log_f = getattr(self, "_log", None)
        self._log = None
        if log_f is not None:
            try:
                log_f.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        with self._start_lock:
            self._close_page()
            if self.browser:
                with self._contexts_lock:
                    for ctx_id in list(self._active_contexts):
                        try:
                            self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
                        except Exception:
                            pass
                    self._active_contexts.clear()
                try:
                    self.browser.close()
                except Exception:
                    pass
                self.browser = None
            self._reap_proc()
            with self._contexts_lock:
                relays = list(self._proxy_relays)
                self._proxy_relays.clear()
            for relay in relays:
                relay.close()
            with self._contexts_lock:
                download_dirs = list(self._download_dirs)
                self._download_dirs.clear()
            for directory in download_dirs:
                shutil.rmtree(directory, ignore_errors=True)

    # ---------------- 页面 ----------------
    @property
    def download_dir(self) -> str:
        return getattr(self._ensure_local(), "download_dir", None) or self.cfg.download_dir

    def _new_download_dir(self) -> str:
        os.makedirs(self.cfg.download_dir, exist_ok=True)
        directory = tempfile.mkdtemp(prefix="context-", dir=self.cfg.download_dir)
        self._ensure_local().download_dir = directory
        with self._contexts_lock:
            self._download_dirs.add(directory)
        return directory

    def _close_page(self):
        """关闭当前线程专属的页面并销毁隔离的 BrowserContext，彻底释放内存与 Session。"""
        p = self.page
        ctx_id = self.current_context_id
        if p:
            try:
                p.close()
            except Exception:
                pass
            self.page = None
        if ctx_id and self.browser:
            try:
                self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
            except Exception:
                pass
            with self._contexts_lock:
                self._active_contexts.discard(ctx_id)
            self.current_context_id = None
        self.current_acc_id = None
        local = self._ensure_local()
        relay = getattr(local, "proxy_relay", None)
        if relay:
            relay.close()
            with self._contexts_lock:
                self._proxy_relays.discard(relay)
            local.proxy_relay = None
        local.proxy_config = None
        directory = getattr(local, "download_dir", None)
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
            with self._contexts_lock:
                self._download_dirs.discard(directory)
            local.download_dir = None

    def _open_page(self, proxy: dict | None = None):
        """Create an isolated account context; never fall back to shared cookies."""
        if not self.browser:
            error = MuseProxyError if proxy else MuseGenerationError
            raise error("浏览器未连接，无法创建独立账号会话；未回退共享标签页")
        page = None
        try:
            if proxy:
                relay = HTTPProxyRelay(proxy)
                self._ensure_local().proxy_relay = relay
                with self._contexts_lock:
                    self._proxy_relays.add(relay)
                res = self.browser.send("Target.createBrowserContext", {
                    "proxyServer": relay.url,
                    "proxyBypassList": "<-loopback>",
                })
            else:
                res = self.browser.send("Target.createBrowserContext")
            ctx_id = res.get("result", {}).get("browserContextId")
            if not ctx_id:
                raise MuseGenerationError("Chromium 未返回独立上下文 ID")
            self.current_context_id = ctx_id
            with self._contexts_lock:
                self._active_contexts.add(ctx_id)
            t_res = self.browser.send("Target.createTarget", {
                "url": "about:blank", "browserContextId": ctx_id,
            })
            target_id = t_res.get("result", {}).get("targetId")
            if not target_id:
                raise MuseGenerationError("Chromium 未返回独立页面 ID")
            ws_url = f"ws://127.0.0.1:{self.cfg.cdp_port}/devtools/page/{target_id}"
            page = CDP(ws_url, timeout=180)
            page.send("Network.enable")
            page.send("Page.enable")
            page.send("Runtime.enable")
            page.send("Browser.setDownloadBehavior", {
                "behavior": "allow", "downloadPath": self._new_download_dir(),
                "browserContextId": ctx_id,
            })
            return page
        except Exception:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
            self._close_page()
            error = MuseProxyError if proxy else MuseGenerationError
            raise error("无法创建该账号的独立浏览器会话；未回退共享标签页或直连") from None

    @staticmethod
    def _harvest_response_cookies(resp, cur_cookies: dict, cur_exp: dict,
                                  ignore_deletions: bool = False) -> bool:
        """按原始 Set-Cookie 顺序提取轮换 Cookie（兼容同响应先 Max-Age=0 清旧域再下发新值，及测试桩 CookieJar）。"""
        from email.utils import parsedate_to_datetime
        from http.cookies import SimpleCookie
        from store import EPHEMERAL_AUTH_COOKIES

        rotated = False
        raw_list: list[str] = []
        raw_obj = getattr(resp, "raw", None)
        raw_headers = getattr(raw_obj, "headers", None)
        if raw_headers is not None:
            if hasattr(raw_headers, "getlist"):
                raw_list = list(raw_headers.getlist("Set-Cookie") or [])
            elif hasattr(raw_headers, "get_all"):
                raw_list = list(raw_headers.get_all("Set-Cookie") or [])

        if raw_list:
            now_ts = int(time.time())
            for header in raw_list:
                sc = SimpleCookie()
                try:
                    sc.load(header)
                except Exception:
                    continue
                for name, morsel in sc.items():
                    val = morsel.value
                    max_age = str(morsel["max-age"] or "").strip()
                    expires_raw = str(morsel["expires"] or "").strip()
                    is_delete = (
                        val == ""
                        or max_age == "0"
                        or (max_age.lstrip("-").isdigit() and int(max_age) <= 0)
                    )
                    if is_delete:
                        if not ignore_deletions:
                            cur_cookies.pop(name, None)
                            cur_exp.pop(name, None)
                        continue
                    if cur_cookies.get(name) != val and name not in EPHEMERAL_AUTH_COOKIES:
                        rotated = True
                    cur_cookies[name] = val
                    exp_ts = None
                    if max_age.isdigit():
                        exp_ts = now_ts + int(max_age)
                    elif expires_raw:
                        try:
                            exp_ts = int(parsedate_to_datetime(expires_raw).timestamp())
                        except Exception:
                            exp_ts = None
                    if exp_ts and exp_ts > 0:
                        cur_exp[name] = exp_ts
            return rotated

        for c in (getattr(resp, "cookies", None) or []):
            if getattr(c, "value", None):
                if cur_cookies.get(c.name) != c.value and c.name not in EPHEMERAL_AUTH_COOKIES:
                    rotated = True
                cur_cookies[c.name] = c.value
            if getattr(c, "expires", None):
                cur_exp[c.name] = int(float(c.expires))
        return rotated

    @staticmethod
    def needs_one_tap_renewal(cookies: dict | None,
                              expires: dict | None = None,
                              now: float | None = None) -> bool:
        from store import needs_one_tap_renewal as _needs
        return _needs(cookies, expires, now)

    @staticmethod
    def _renew_one_tap_with_proxy(cookies: dict, expires: dict | None,
                                  proxy: dict | None, proxy_options: dict) -> dict:
        """通过 muse.ai 原生 One-Tap 协议静默续签 hatch_sess (+30d) / __Host-hatch_one_tap (+90d) / device (+30d)。
        在独立拷贝上执行，失败时绝不污染或覆盖原账号有效 Cookie。"""
        import requests
        from store import EPHEMERAL_AUTH_COOKIES, ONE_TAP_COOKIE, _is_pos, clean_auth_cookies

        base_cookies, base_exp = clean_auth_cookies(cookies, expires)
        if not base_cookies.get(ONE_TAP_COOKIE):
            raise MuseAuthError("账号缺少 __Host-hatch_one_tap 免密凭据，无法自动免密续签")
        ot_exp = base_exp.get(ONE_TAP_COOKIE)
        if _is_pos(ot_exp) and int(ot_exp) <= int(time.time()):
            raise MuseAuthError("__Host-hatch_one_tap 免密令牌已过期，请在官网重新登录一次")

        # 构造未登录态握手 Cookie 罐（剥离旧 hatch_sess / hatch_vml，保留 __Host-hatch_one_tap / device / datr）
        flow_jar = {k: v for k, v in base_cookies.items() if k not in ("hatch_sess", "hatch_vml")}
        flow_exp = {k: v for k, v in base_exp.items() if k in flow_jar}

        base_headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/login",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }

        def _post_native(endpoint: str, payload: dict, csrf_token: str | None = None, timeout: int = 15):
            hdrs = dict(base_headers)
            if csrf_token:
                hdrs["X-Hatch-CSRF-Token"] = csrf_token
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in flow_jar.items() if v)
            try:
                resp = requests.post(
                    f"https://muse.ai/api/auth/native/{endpoint}",
                    headers=hdrs,
                    data=json.dumps(payload),
                    timeout=timeout,
                    allow_redirects=False,
                    **proxy_options,
                )
            except requests.RequestException as exc:
                if proxy:
                    raise MuseProxyError(
                        f"账号代理请求 One-Tap /{endpoint} 失败 ({type(exc).__name__})；未回退直连") from None
                raise MuseGenerationError(
                    f"One-Tap /{endpoint} 网络请求失败 ({type(exc).__name__})") from None
            if proxy and resp.status_code == 407:
                raise MuseProxyError("账号代理认证失败 (HTTP 407)，One-Tap 免密续签中止")
            MuseEngine._harvest_response_cookies(resp, flow_jar, flow_exp)
            return resp

        r_restart = _post_native("restart", {})
        if r_restart.status_code not in (200, 201):
            raise MuseGenerationError(f"One-Tap /restart 返回 HTTP {r_restart.status_code}")
        try:
            j_restart = r_restart.json()
        except ValueError:
            raise MuseGenerationError("One-Tap /restart 返回非 JSON") from None
        csrf = j_restart.get("csrf_token") if isinstance(j_restart, dict) else None
        if not isinstance(csrf, str) or not csrf:
            raise MuseGenerationError("One-Tap /restart 未返回有效 csrf_token")

        saved_accounts = j_restart.get("saved_accounts") if isinstance(j_restart, dict) else None
        if not isinstance(saved_accounts, list) or not saved_accounts:
            r_saved = _post_native("saved-accounts", {}, csrf_token=csrf)
            if r_saved.status_code != 200:
                raise MuseGenerationError(f"One-Tap /saved-accounts 返回 HTTP {r_saved.status_code}")
            try:
                j_saved = r_saved.json()
            except ValueError:
                raise MuseGenerationError("One-Tap /saved-accounts 返回非 JSON") from None
            saved_accounts = j_saved.get("saved_accounts") if isinstance(j_saved, dict) else None

        candidate = next(
            (item for item in (saved_accounts or [])
             if isinstance(item, dict)
             and isinstance(item.get("saved_account_id"), str)
             and item["saved_account_id"]
             and item.get("one_tap_available", True) is not False),
            None,
        )
        if not candidate:
            raise MuseAuthError("One-Tap 免密卡片不可用或已失效，请在官网重新登录一次")

        r_login = _post_native(
            "one-tap-login",
            {"saved_account_id": candidate["saved_account_id"], "security_key_related_origins": False},
            csrf_token=csrf,
            timeout=20,
        )
        if r_login.status_code not in (200, 201, 302, 303):
            raise MuseAuthError(f"One-Tap 免密续签被拒 (HTTP {r_login.status_code})")
        if r_login.status_code in (200, 201):
            try:
                j_login = r_login.json()
            except ValueError:
                j_login = {}
            if isinstance(j_login, dict):
                if j_login.get("one_tap") == "unavailable":
                    raise MuseAuthError(f"One-Tap 免密续签不可用 ({j_login.get('reason') or 'unavailable'})")
                if j_login.get("registration_state") == "two_factor_required":
                    raise MuseAuthError("One-Tap 免密续签需二次验证 (2FA)")
                if j_login.get("reactivation_required") is True:
                    raise MuseAuthError("账号需在官网确认重新激活 (reactivation_required)")

        if not flow_jar.get("hatch_sess"):
            raise MuseAuthError("One-Tap 免密续签未下发新 hatch_sess")

        merged_cookies = {
            **{k: v for k, v in base_cookies.items() if k not in EPHEMERAL_AUTH_COOKIES},
            **{k: v for k, v in flow_jar.items() if v and k not in EPHEMERAL_AUTH_COOKIES},
        }
        merged_exp = {
            **{k: v for k, v in base_exp.items() if k not in EPHEMERAL_AUTH_COOKIES},
            **{k: v for k, v in flow_exp.items() if k not in EPHEMERAL_AUTH_COOKIES},
        }
        merged_cookies, merged_exp = clean_auth_cookies(merged_cookies, merged_exp)
        return {
            "ok": True,
            "one_tap_renewed": True,
            "cookies": merged_cookies,
            "cookies_exp": merged_exp,
            "display_label": candidate.get("display_label"),
        }

    @staticmethod
    def renew_one_tap_http(cookies: dict, expires: dict | None = None,
                           proxy: dict | None = None) -> dict:
        """独立调用 One-Tap 静默免密续签（严格遵循账号独立代理上下文）。"""
        with request_proxy_context(proxy) as proxy_options:
            return MuseEngine._renew_one_tap_with_proxy(cookies, expires, proxy, proxy_options)

    @staticmethod
    def renew_session_http(cookies: dict, expires: dict | None = None,
                           wake_vm: bool = True, proxy: dict | None = None,
                           allow_one_tap: bool = True) -> dict:
        """双层静默保活续签：
        1. 当 hatch_sess(<15d) / device(<15d) / one_tap(<30d) 进入续签窗口，或 /api/session 返回 401 时，
           自动调用原生 One-Tap 免密协议续签 hatch_sess (+30d) 与 __Host-hatch_one_tap (+90d)（最多尝试 1 次）；
        2. 调用 muse.ai/api/session 续签 hatch_vml (+48h)，并按需调用 /api/hatch/vm/wake 唤醒工作区 VM；
        3. 续签失败时绝不覆盖或清空原有合法 Cookie。"""
        import requests
        from store import EPHEMERAL_AUTH_COOKIES, ONE_TAP_COOKIE, _is_pos, clean_auth_cookies

        with request_proxy_context(proxy) as proxy_options:
            cur_cookies, cur_exp = clean_auth_cookies(cookies, expires)
            one_tap_renewed = False
            one_tap_attempted = False

            if allow_one_tap and MuseEngine.needs_one_tap_renewal(cur_cookies, cur_exp):
                one_tap_attempted = True
                try:
                    ot_res = MuseEngine._renew_one_tap_with_proxy(
                        cur_cookies, cur_exp, proxy, proxy_options)
                    cur_cookies = ot_res["cookies"]
                    cur_exp = ot_res["cookies_exp"]
                    one_tap_renewed = True
                    log.info("【One-Tap 免密续签】已自动续签 30 天 hatch_sess 与 90 天 one_tap (%s)",
                             ot_res.get("display_label") or "ok")
                except MuseProxyError:
                    raise
                except Exception as ot_exc:
                    if not cur_cookies.get("hatch_sess"):
                        raise
                    log.warning("【One-Tap 预续签】免密刷新未通过，保留现有合法 Cookie 继续检测: %s", ot_exc)

            def _fetch_session():
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
                    "Origin": "https://muse.ai",
                    "Referer": "https://muse.ai/thread/new",
                    "Sec-Fetch-Site": "same-origin",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Dest": "empty",
                    "Cookie": "; ".join(f"{k}={v}" for k, v in cur_cookies.items()
                                        if v and k not in EPHEMERAL_AUTH_COOKIES),
                }
                try:
                    return hdrs, requests.get("https://muse.ai/api/session", headers=hdrs,
                                              timeout=12, allow_redirects=False, **proxy_options)
                except requests.RequestException as exc:
                    # 不回显请求内容：异常可能包含带凭据的代理 URL。
                    if proxy:
                        raise MuseProxyError(
                            f"账号代理请求失败 ({type(exc).__name__})；请检查代理连接或认证，未回退直连") from None
                    raise MuseGenerationError(
                        f"/api/session 网络请求失败 ({type(exc).__name__})；请检查服务器网络/代理后重试") from None

            headers, r = _fetch_session()
            if proxy and r.status_code == 407:
                raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")

            # 被动自愈：hatch_sess 过期返回 401 时，若持有未过期的 __Host-hatch_one_tap 则最多尝试静默重登一次
            ot_exp = cur_exp.get(ONE_TAP_COOKIE)
            ot_usable = bool(cur_cookies.get(ONE_TAP_COOKIE)) and not (_is_pos(ot_exp) and int(ot_exp) <= int(time.time()))
            if r.status_code == 401 and allow_one_tap and not one_tap_attempted and ot_usable:
                one_tap_attempted = True
                try:
                    ot_res = MuseEngine._renew_one_tap_with_proxy(
                        cur_cookies, cur_exp, proxy, proxy_options)
                    cur_cookies = ot_res["cookies"]
                    cur_exp = ot_res["cookies_exp"]
                    one_tap_renewed = True
                    log.info("【One-Tap 401 自愈】账号 hatch_sess 已过期，免密自动重登成功 (%s)",
                             ot_res.get("display_label") or "ok")
                    headers, r = _fetch_session()
                    if proxy and r.status_code == 407:
                        raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")
                except MuseProxyError:
                    raise
                except Exception as ot_exc:
                    log.warning("【One-Tap 401 自愈】免密重登未通过: %s", ot_exc)

            if r.status_code == 401:
                raise MuseAuthError("会话认证失败 (/api/session HTTP 401)，请在官网确认登录后重新导入 cookie")
            if r.status_code != 200:
                hint = ("访问被拒绝，请检查服务器出口/地区/访问限制；不能据此判定 Cookie 失效"
                        if r.status_code == 403 else "上游请求未成功，请稍后重试并检查服务器网络")
                raise MuseGenerationError(f"/api/session HTTP {r.status_code}：{hint}")
            try:
                sj = r.json()
            except ValueError:
                raise MuseGenerationError("/api/session HTTP 200 返回非 JSON；会话状态未确认") from None
            if not isinstance(sj, dict):
                raise MuseGenerationError("/api/session HTTP 200 未返回 assigned 会话；请在官网检查账号/工作区状态")
            # A genuine session answer may rotate credentials even when no workspace is
            # assigned. Harvest Set-Cookie before evaluating the workspace status.
            rotated = MuseEngine._harvest_response_cookies(
                r, cur_cookies, cur_exp, ignore_deletions=True) or one_tap_renewed
            cur_cookies, cur_exp = clean_auth_cookies(cur_cookies, cur_exp)
            if sj.get("status") != "assigned":
                status = sj.get("status")
                raise MuseSessionUnavailable(
                    f"/api/session HTTP 200 未返回 assigned 会话（status={status}）；"
                    f"工作区暂未分配，已保留 muse.ai 轮换下发的新 cookie",
                    cur_cookies, cur_exp, rotated)
            vm_id = sj.get("vm_id")
            vm_state = sj.get("vm_state")
            wake_ok = False
            wake_requested = False
            if wake_vm and vm_id and vm_state != "DISABLED":
                try:
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                    rw = requests.post("https://muse.ai/api/hatch/vm/wake", headers=headers, json={
                        "vm_id": vm_id,
                        "retry_count": 0,
                        "connect_attempt_id": str(uuid.uuid4()),
                    }, timeout=8, allow_redirects=False, **proxy_options)
                    if proxy and rw.status_code == 407:
                        raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成 VM 唤醒")
                    wake_requested = rw.status_code == 200
                    MuseEngine._harvest_response_cookies(
                        rw, cur_cookies, cur_exp, ignore_deletions=True)
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                    if wake_requested:
                        # HTTP 200 acknowledges the request; only session state confirms the VM woke.
                        verify = requests.get("https://muse.ai/api/session", headers=headers,
                                              timeout=12, allow_redirects=False, **proxy_options)
                        if proxy and verify.status_code == 407:
                            raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成 VM 状态确认")
                        MuseEngine._harvest_response_cookies(
                            verify, cur_cookies, cur_exp, ignore_deletions=True)
                        if verify.status_code == 200:
                            verified_session = verify.json()
                            if isinstance(verified_session, dict) and verified_session.get("status") == "assigned":
                                vm_state = verified_session.get("vm_state") or vm_state
                                wake_ok = vm_state == "RUNNING"
                except MuseProxyError:
                    raise
                except requests.RequestException as exc:
                    if proxy:
                        raise MuseProxyError(
                            f"经账号代理唤醒或确认 VM 失败 ({type(exc).__name__})；未回退直连") from None
                except Exception:
                    pass
            cur_cookies, cur_exp = clean_auth_cookies(cur_cookies, cur_exp)
            return {
                "ok": sj.get("status") == "assigned",
                "status": sj.get("status"),
                "vm_id": vm_id,
                "vm_state": vm_state,
                "wake_ok": wake_ok,
                "wake_requested": wake_requested,
                "one_tap_renewed": one_tap_renewed,
                "cookies": cur_cookies,
                "cookies_exp": cur_exp,
            }

    def _apply_cookies(self, page: CDP, cookies: dict, expires: dict | None = None):
        """注入 cookie。彻底清空旧账号 cookie 保证隔离；__Host- 前缀按 RFC 注入无 domain 主机级凭据；未知 expires 不伪造 7 天有效期。"""
        from store import EPHEMERAL_AUTH_COOKIES, ONE_TAP_COOKIE
        try:
            page.send("Network.clearBrowserCookies")
        except Exception:
            pass
        now = time.time()
        for name, value in cookies.items():
            if not value or name in EPHEMERAL_AUTH_COOKIES:
                continue
            exp = (expires or {}).get(name)
            exp_val = None
            if exp:
                try:
                    raw_exp = float(exp)
                    if raw_exp > 0:
                        if name == ONE_TAP_COOKIE and raw_exp <= now:
                            continue
                        exp_val = raw_exp if raw_exp > now + 300 else (now + 300)
                except (TypeError, ValueError):
                    exp_val = None
            if name.startswith("__Host-"):
                params = {
                    "name": name,
                    "value": value,
                    "url": "https://muse.ai/",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                    "sameSite": "Strict",
                }
                if exp_val is not None:
                    params["expires"] = exp_val
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass
                continue
            for dom in (".muse.ai", "muse.ai"):
                params = {
                    "name": name,
                    "value": value,
                    "domain": dom,
                    "path": "/",
                    "secure": True,
                }
                if exp_val is not None:
                    params["expires"] = exp_val
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass

    def read_cookies(self) -> dict[str, dict]:
        """从当前页面读回 cookie（**包含 httpOnly**，这是网页 JS 做不到的）。

        返回 {name: {"value":..., "expires": unix秒 或 -1}}。
        用途：muse.ai 在访问时会续期部分 cookie，生成完读回来写进账号池，
        账号就不容易过期。
        """
        if not self.page:
            return {}
        try:
            msg = self.page.send("Network.getCookies",
                                 {"urls": [self.cfg.site_url]}, timeout=20)
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, dict] = {}
        for c in (msg.get("result", {}).get("cookies") or []):
            name = c.get("name")
            if not name:
                continue
            try:
                exp = int(float(c.get("expires", -1)))
            except (TypeError, ValueError):
                exp = -1
            out[name] = {"value": c.get("value", ""), "expires": exp}
        return out

    def _wait_ws_ready(self, page: CDP, timeout: float = 15.0) -> bool:
        """等待 muse.ai 页面完成 React hydration 且不再处于 Connecting... 状态。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                st = page.js("""(function(){
                    if (document.readyState !== 'complete') return 'loading';
                    if (!document.querySelector('textarea')) return 'no-ta';
                    var h = document.querySelector('[data-hatch-shell-hydration-state]');
                    if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
                    var b = document.body ? (document.body.innerText || '') : '';
                    if (b.indexOf('Connecting...') !== -1) return 'connecting';
                    // Empty composers may not render Send until text has been entered.
                    if (document.querySelector('textarea').disabled) return 'input-disabled';
                    return 'ready';
                })()""")
                self._ensure_local().composer_state = st if isinstance(st, str) else 'evaluation-error'
                if st == "ready":
                    return True
            except Exception:
                pass
            time.sleep(0.1)
        return False

    def reset_thread(self, for_chat: bool = False):
        """关闭残留弹窗并确保处于干净会话且 WebSocket 已就绪。
        对于纯文本对话（for_chat=True），若当前热页面无附件、无卡死且气泡数较少，直接复用现有热连接以实现 2s 级秒回。"""
        if not self.page:
            return
        try:
            needs_nav = self.page.js("""(function(forChat){
                var d = document.querySelector('[role="dialog"], [aria-modal="true"]');
                if (d) {
                    var b = Array.from(d.querySelectorAll('button[aria-label]')).find(function(x){
                        return /(?:^|\\b)close\\b|^đóng$|关闭|關閉/iu.test((x.getAttribute('aria-label') || '').trim());
                    });
                    if (b) {
                        b.click();
                    } else {
                        ['keydown', 'keyup'].forEach(function(k){
                            d.dispatchEvent(new KeyboardEvent(k, {
                                key: 'Escape', code: 'Escape', keyCode: 27, which: 27,
                                bubbles: true, cancelable: true
                            }));
                        });
                    }
                }
                var scope = document.querySelector('main,[class*="chat-scroll"],[class*="hatch-chat-scroll"]') || document.body;
                var bubbleCount = scope ? scope.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length : 0;
                var hasAtts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]').length > 0;
                var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                    || document.querySelector('button[aria-label*="Stop" i]')
                    || document.querySelector('button[aria-label*="停止"]'));
                var bodyTxt = document.body ? (document.body.innerText || '') : '';
                var hasStuck = bodyTxt.indexOf('Still sending') !== -1 || bodyTxt.indexOf('Connecting...') !== -1;
                if (hasStop || hasStuck || hasAtts) return true;
                if (forChat) {
                    return bubbleCount >= 24;
                }
                return (window.location.pathname !== '/thread/new') || bubbleCount > 0;
            })(%s)""" % ("true" if for_chat else "false"))
            if needs_nav:
                self.page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                t_end = time.time() + 10.0
                while time.time() < t_end:
                    time.sleep(0.08)
                    ready = self.page.js("""(function(){
                        return document.readyState === 'complete'
                            && !!document.querySelector('textarea')
                            && document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length === 0;
                    })()""")
                    if ready:
                        break
                self._wait_ws_ready(self.page, timeout=12.0)
        except Exception:
            pass

    # Set by the app: persist cookies that muse.ai rotated during an engine-side renewal.
    cookie_sink = None

    def _report_rotated_cookies(self, account_id, cookies: dict, expires: dict | None):
        sink = self.cookie_sink
        if not (sink and account_id and cookies):
            return
        try:
            sink(account_id, dict(cookies), dict(expires or {}))
        except Exception as e:  # noqa: BLE001
            log.warning("保存轮换后的 cookie 失败 %s: %s", account_id, e)

    def ensure_page(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        resolver = getattr(self, "proxy_resolver", None)
        local = self._ensure_local()
        # A lease snapshots routing; a concurrent config edit must never change its exit.
        proxy = copy.deepcopy(local.proxy_snapshot if hasattr(local, "proxy_snapshot")
                              else resolver(account_id) if resolver and account_id else None)
        if (self.page is not None
                and getattr(self._ensure_local(), "proxy_config", None) == proxy
                and (account_id is None or getattr(self, "current_acc_id", None) == account_id)):
            try:
                if self.page.js("!!document.querySelector('textarea')") and self._wait_ws_ready(self.page, timeout=8.0):
                    return self.page
            except Exception:
                pass
        self._close_page()
        # 仅当距离上次 HTTP 续签超过 10 分钟时才在主链路调用 /api/session，避免每次切号重复阻塞
        last_map = getattr(self, "_last_http_renew", None)
        if last_map is None:
            last_map = {}
            self._last_http_renew = last_map
        now_ts = time.time()
        if not account_id or (now_ts - last_map.get(account_id, 0) > 600) or self.needs_one_tap_renewal(cookies, expires, now_ts):
            try:
                renewed = self.renew_session_http(cookies, expires, wake_vm=True,
                                                  **({"proxy": proxy} if proxy else {}))
                if renewed.get("cookies"):
                    cookies = renewed["cookies"]
                if renewed.get("cookies_exp"):
                    expires = renewed["cookies_exp"]
                if renewed.get("one_tap_renewed"):
                    self._report_rotated_cookies(account_id, cookies, expires)
                if account_id:
                    last_map[account_id] = now_ts
            except (MuseAuthError, MuseProxyError):
                raise
            except MuseSessionUnavailable as e:
                if e.cookies:
                    cookies = e.cookies
                    expires = e.cookies_exp or expires
                    if e.rotated:
                        self._report_rotated_cookies(account_id, cookies, expires)
                if account_id:
                    last_map[account_id] = now_ts
                log.warning("预续签 /api/session 未分配工作区（继续用%s cookie 加载页面）: %s",
                            "轮换后的新" if e.rotated else "现有", e)
            except Exception as e:
                log.warning("预续签 /api/session 失败（继续尝试浏览器加载）: %s", e)

        page = self._open_page(proxy=proxy) if proxy else self._open_page()
        self.page = page  # Cleanup must also own pages that never become ready.
        self._ensure_local().proxy_config = proxy
        self._apply_cookies(page, cookies, expires)
        page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
        _raw_lw = getattr(self.cfg, "login_wait", None)
        login_wait = 60.0 if _raw_lw is None else float(_raw_lw)
        if login_wait > 20.0:
            first_wait = min(45.0, login_wait * 0.5)
            stage_waits = (first_wait, max(15.0, login_wait - first_wait))
        else:
            stage_waits = (login_wait, login_wait)
        body = ""
        for navigation, stage_timeout in enumerate(stage_waits):
            if self._wait_ws_ready(page, timeout=stage_timeout):
                self.current_acc_id = account_id
                return page
            try:
                body = (page.js("document.body ? document.body.innerText.slice(0,1200) : ''") or "").lower()
            except Exception:
                body = ""
            state = getattr(self._ensure_local(), 'composer_state', 'unknown')
            proxy_failed = bool(proxy and re.search(
                r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", body, re.I))
            signed_out = bool(re.search(
                r"log in|sign in|create an account|登录|use another account", body))
            if navigation == 0 and not proxy_failed and not signed_out:
                # Retry navigation once before any prompt is sent (#84 + hydration reload).
                if state == 'hydrating' or 'connection reset by peer' in body:
                    log.warning("muse.ai 首轮导航 %.0fs 停留在 %s，正在刷新页面重试...", stage_timeout, state)
                    try:
                        page.send('Page.reload', {'ignoreCache': True})
                    except Exception:
                        pass
                    continue
                if login_wait > 20.0:
                    log.warning("muse.ai 首轮导航 %.0fs 未就绪，正在重发 Page.navigate（剩余预算 %.0fs）...",
                                stage_timeout, stage_waits[1])
                    try:
                        page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                    except Exception:
                        pass
                    continue
            try:
                from composer_diagnostics import capture
                capture(page, self.cfg.data_dir, cookies, account_id, state)
            except Exception:
                log.warning('Composer timeout evidence unavailable; credentials omitted')
            break
        self._close_page()
        if proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", body, re.I):
            raise MuseProxyError("账号代理浏览器连接失败，请检查节点或认证；未回退直连")
        if "connecting..." in body:
            raise MuseGenerationError("页面网关连接超时 (Connecting...)，正在自动切换账号")
        # Distinguish an expired session from a page that never became ready.
        if re.search(r"log in|sign in|create an account|登录|use another account", body):
            raise MuseAuthError("会话已被 muse.ai 登出（可能被其它登录挤掉或触发风控），"
                                "请用浏览器扩展重新导入 cookie")
        raise MuseGenerationError("muse.ai 页面加载超时（未出现聊天输入框），请检查服务器网络后重试；未确认会话失效")

    def close_current_page(self):
        """显式释放当前线程所持有的页面和隔离上下文。"""
        self._close_page()

    def refresh(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        self._close_page()
        return self.ensure_page(cookies, expires, account_id=account_id)

    # ---------------- 额度查询（Settings 面板） ----------------
    # muse.ai 的额度在底部 Settings 菜单 → Settings 项 → 设置面板的
    # General → Usage 区块里，形如：
    #   Free plan
    #   Weekly limit resets on Sep 30
    #   1% used
    #   Additional tokens / Never expires / 0% used (2B tokens left)
    def _click_point(self, x: int, y: int):
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": x, "y": y,
                            "button": "left", "clickCount": 1})

    _CLICK_JS = (
        "(function(){var sel=%s;"
        "var b=[...document.querySelectorAll(sel)]"
        ".filter(function(x){return x.offsetParent!==null;})[0];"
        "if(!b)return null;var r=b.getBoundingClientRect();"
        "return JSON.stringify({x:Math.round(r.x+r.width/2),"
        "y:Math.round(r.y+r.height/2)});})()")

    _QUOTA_SETTINGS_JS = r"""(() => {
        const visible = e => e.getClientRects().length > 0
            && getComputedStyle(e).visibility !== 'hidden'
            && getComputedStyle(e).pointerEvents !== 'none';
        // SSR renders hatch-dock-more before Radix attaches the menu trigger.
        // Wait for menu-trigger attributes instead of clicking an unhydrated shell button.
        const ready = e => visible(e)
            && !e.disabled
            && e.getAttribute('aria-disabled') !== 'true'
            && (e.getAttribute('aria-haspopup') === 'menu' || e.hasAttribute('aria-expanded'));
        const labels = ['Settings', '設定', '设置', 'Cài đặt'];
        const b = [...document.querySelectorAll('[data-testid="hatch-dock-more"]')].find(ready)
            || [...document.querySelectorAll('button,[role=button]')].find(e =>
                ready(e) && labels.includes((e.getAttribute('aria-label') || '').trim()));
        if (!b) return null;
        const r = b.getBoundingClientRect();
        return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});
    })()"""

    _QUOTA_DIAG_JS = r"""(() => {
        const h = document.querySelector('[data-hatch-shell-hydration-state]');
        const t = document.querySelector('[data-testid="hatch-dock-more"]');
        const ds = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')]
            .filter(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden');
        return JSON.stringify({
            lang: document.documentElement.lang || '',
            hydration: h ? h.getAttribute('data-hatch-shell-hydration-state') : null,
            trigger: t ? {
                haspopup: t.getAttribute('aria-haspopup'),
                expanded: t.getAttribute('aria-expanded'),
                disabled: !!t.disabled,
                visible: t.getClientRects().length > 0
            } : null,
            menus: document.querySelectorAll('[role=menu]').length,
            menuitems: document.querySelectorAll('[role=menuitem]').length,
            dialogs: ds.length,
            dialogLen: ds[0] ? (ds[0].innerText || '').length : 0
        });
    })()"""

    _QUOTA_MENU_JS = r"""(() => {
        const visible = e => e.getClientRects().length > 0
            && getComputedStyle(e).visibility !== 'hidden'
            && getComputedStyle(e).pointerEvents !== 'none';
        const labels = ['Settings', '設定', '设置', 'Cài đặt'];
        const exact = e => labels.includes((e.textContent || '').trim());
        const hasSettingsShortcut = e => [...e.querySelectorAll('span,kbd,div')]
            .some(c => /^(?:ctrl\+,|⌘,)$/i.test((c.textContent || '').trim()));
        // Prefer the language-independent Ctrl+, / ⌘, shortcut when present;
        // fall back to exact localized labels (menu items may append shortcut text).
        const items = [...document.querySelectorAll('[role=menuitem]')].filter(visible);
        const b = items.find(hasSettingsShortcut)
            || items.find(e => exact(e) || [...e.querySelectorAll('span,div')].some(exact))
            || [...document.querySelectorAll('[role=menu] button,[role=menu] span,[role=menu] div')]
                .find(e => visible(e) && exact(e));
        if (!b) return null;
        const menu = b.closest('[role=menu]');
        if (menu && menu.getAttribute('data-state') && menu.getAttribute('data-state') !== 'open') {
            return null;
        }
        const r = b.getBoundingClientRect();
        if (!(r.width > 0 && r.height > 0)
            || r.left < 0 || r.top < 0
            || r.right > window.innerWidth || r.bottom > window.innerHeight) {
            return null;
        }
        const cx = Math.round(r.x + r.width / 2);
        const cy = Math.round(r.y + r.height / 2);
        const hit = document.elementFromPoint(cx, cy);
        if (!hit || (hit !== b && !b.contains(hit))) return null;
        return JSON.stringify({x: cx, y: cy});
    })()"""

    _QUOTA_DIALOG_JS = r"""(() => {
        const d = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')]
            .find(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden');
        return d ? (d.innerText || '') : '';
    })()"""

    def _quota_click(self, expr: str, error: str, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while True:
            raw = self.page.js(expr)
            if raw:
                pt = json.loads(raw)
                self._click_point(pt['x'], pt['y'])
                return
            if time.monotonic() >= deadline:
                try:
                    log.warning("Quota UI click timed out (%s): %s", error, self.page.js(self._QUOTA_DIAG_JS))
                except Exception:  # noqa: BLE001
                    pass
                raise MuseGenerationError(error)
            time.sleep(0.15)

    def _dismiss_quota_ui(self):
        # A failed lookup can leave a menu open; clean up menus and dialogs.
        for _ in range(2):
            for typ in ('keyDown', 'keyUp'):
                self.page.send('Input.dispatchKeyEvent',
                               {'type': typ, 'key': 'Escape', 'code': 'Escape',
                                'windowsVirtualKeyCode': 27, 'nativeVirtualKeyCode': 27})
            time.sleep(0.1)  # Let the UI finish closing before the next interaction.

    def quota(self, cookies: dict, expires: dict | None = None,
              account_id: str | None = None) -> dict:
        """Read one account's quota in a fresh, disposable browser context."""
        # Muse's Settings menu can remain in a half-closed React state after a read.
        # A disposable context is slower, but prevents consecutive reads from
        # inheriting stale UI and keeps account cookies strictly isolated.
        self._close_page()
        try:
            self.ensure_page(cookies, expires, account_id=account_id)
            self._quota_click(self._QUOTA_SETTINGS_JS, '找不到设置入口（Settings／設定／设置）')
            menu_started = time.monotonic()
            menu_deadline = menu_started + 8.0
            retried_trigger = False
            while True:
                raw_menu = self.page.js(self._QUOTA_MENU_JS)
                if raw_menu:
                    pt = json.loads(raw_menu)
                    self._click_point(pt['x'], pt['y'])
                    break
                if not retried_trigger and time.monotonic() - menu_started >= 1.5:
                    # If the first click landed before the dock trigger reacted, re-click once when still closed.
                    raw_trigger = self.page.js(self._QUOTA_SETTINGS_JS)
                    if raw_trigger and not self.page.js("document.querySelectorAll('[role=menu]').length"):
                        pt = json.loads(raw_trigger)
                        self._click_point(pt['x'], pt['y'])
                        retried_trigger = True
                if time.monotonic() >= menu_deadline:
                    try:
                        log.warning("Quota UI click timed out (%s): %s",
                                    '设置菜单未出现可识别的设置项', self.page.js(self._QUOTA_DIAG_JS))
                    except Exception:  # noqa: BLE001
                        pass
                    raise MuseGenerationError('设置菜单未出现可识别的设置项')
                time.sleep(0.15)
            started = time.monotonic()
            deadline = started + 12.0
            retried_menu = False
            while True:
                dialog_txt = self.page.js(self._QUOTA_DIALOG_JS) or ''
                parsed = self._parse_quota(dialog_txt)
                if parsed['found']:
                    return parsed
                if not dialog_txt and not retried_menu and time.monotonic() - started >= 1.5:
                    # If Radix swallowed the first click during open animation, the menu is still open.
                    raw_pt = self.page.js(self._QUOTA_MENU_JS)
                    if raw_pt:
                        pt = json.loads(raw_pt)
                        self._click_point(pt['x'], pt['y'])
                        retried_menu = True
                if time.monotonic() >= deadline:
                    try:
                        log.warning("Quota dialog timed out: %s", self.page.js(self._QUOTA_DIAG_JS))
                    except Exception:  # noqa: BLE001
                        pass
                    raise MuseGenerationError('额度面板未读到有效用量；旧缓存未覆盖')
                time.sleep(0.2)
        finally:
            self._close_page()

    @staticmethod
    def _parse_quota(txt: str) -> dict:
        """Parse English, Vietnamese, traditional Chinese and simplified Chinese usage text."""
        normalized = unicodedata.normalize('NFKC', txt or '')
        lines = [re.sub(r'\s+', ' ', ln).strip() for ln in normalized.splitlines() if ln.strip()]
        # Avoid unrelated account/profile text before the Usage section.
        start = next((i + 1 for i, ln in enumerate(lines)
                      if ln.lower() in ('usage', '用量', '使用量', 'mức sử dụng')), 0)
        lines = lines[start:]
        end = next((i for i, ln in enumerate(lines)
                    if ln.lower() in ('language', '语言', '語言', 'ngôn ngữ')), len(lines))
        lines = lines[:end]
        out: dict = {'raw': '\n'.join(lines[:40])}
        for ln in lines:
            if re.fullmatch(r'(?:.{1,60}?(?:\s+plan|計劃|计划|方案)|gói\s+.{1,60})', ln, re.I):
                out['plan'] = ln
                break
        text = '\n'.join(lines)
        reset = re.search(r'Weekly limit resets? on ([^\n]+)', text, re.I)
        if not reset:
            reset = re.search(
                r'(?:每(?:週|周|星期)|週|周)(?:上限|限額|限额|額度|额度)'
                r'(?:會|会|將|将)?(?:於|于|在)\s*([^\n]+?)\s*(?:重設|重置)', text)
        if not reset:
            reset = re.search(r'Giới hạn hàng tuần(?:\s+sẽ)?\s+đặt lại vào\s+([^\n]+)', text, re.I)
        if reset:
            out['weekly_reset'] = reset.group(1).strip()

        extra_at = next((i for i, ln in enumerate(lines) if re.match(
            r'^(?:(?:Additional|Extra)\s+tokens|'
            r'(?:額外|额外)(?:的)?(?:符元|符記|代幣|代币|令牌|憑證|凭证|tokens)|'
            r'token\s+bổ\s+sung\b)',
            ln, re.I)), len(lines))

        def percentage(line):
            m = re.search(r'(\d+(?:[.,]\d+)?)\s*%\s*(?:used\b|已(?:使)?用|đã\s+dùng\b)', line, re.I)
            if not m:
                m = re.search(r'(?:已(?:使)?用|đã\s+dùng)\s*(\d+(?:[.,]\d+)?)\s*%', line, re.I)
            if not m:
                return None
            value = float(m.group(1).replace(',', '.'))
            if not 0 <= value <= 100:
                return None
            return int(value) if value.is_integer() else value

        def normalize_extra_left(raw_left: str) -> str:
            vi_left = re.fullmatch(
                r'còn\s+(\d+(?:[.,]\d+)*)\s*(nghìn|ngàn|triệu|tỷ|tỉ|[kmb])?\s*tokens?',
                raw_left, re.I)
            if not vi_left:
                return raw_left
            num_str = vi_left.group(1)
            unit_key = (vi_left.group(2) or '').lower()
            units = {'nghìn': 'K', 'ngàn': 'K', 'k': 'K',
                     'triệu': 'M', 'm': 'M', 'tỷ': 'B', 'tỉ': 'B', 'b': 'B', '': ''}
            unit = units[unit_key]
            if '.' in num_str and ',' in num_str:
                cleaned = (num_str.replace('.', '').replace(',', '.')
                           if num_str.rfind(',') > num_str.rfind('.')
                           else num_str.replace(',', ''))
            elif ',' in num_str:
                cleaned = (num_str.replace(',', '')
                           if not unit and re.fullmatch(r'\d{1,3}(?:,\d{3})+', num_str)
                           else num_str.replace(',', '.'))
            elif '.' in num_str:
                cleaned = (num_str.replace('.', '')
                           if not unit and re.fullmatch(r'\d{1,3}(?:\.\d{3})+', num_str)
                           else num_str)
            else:
                cleaned = num_str
            if not re.fullmatch(r'\d+(?:\.\d+)?', cleaned):
                return raw_left
            val = float(cleaned)
            formatted = str(int(val)) if val.is_integer() else f'{val:.6f}'.rstrip('0').rstrip('.')
            return f'{formatted}{unit} tokens left'

        for ln in lines[:extra_at]:
            value = percentage(ln)
            if value is not None:
                out['weekly_used_pct'] = value
                break
        for ln in lines[extra_at:]:
            value = percentage(ln)
            if value is not None:
                out['extra_used_pct'] = value
                left = re.search(r'\(([^)]+)\)', ln)
                if left:
                    out['extra_left'] = normalize_extra_left(left.group(1).strip())
                break
        if re.search(r'Never expires|永不過期|永不过期|không bao giờ hết hạn', text, re.I):
            out['extra_expires'] = 'never'
        # A plan label alone is not a successful quota read. Preserve old cache.
        out['found'] = 'weekly_used_pct' in out
        return out

    # ---------------- 附件（生成结果） ----------------
    _ATT_JS = (
        "(function(){"
        "var list = []; var seen = new Set();"
        "function addEl(el, tid){"
        "  if(!el || seen.has(el)) return;"
        "  seen.add(el);"
        "  if(el.closest('form, [class*=chat-user-bubble], [class*=\"group/msg\"]')) return;"
        "  var v = el.querySelector('video') || (el.tagName === 'VIDEO' ? el : null);"
        "  var img = el.querySelector('img') || (el.tagName === 'IMG' ? el : null);"
        "  var vw = el.querySelector('[data-hatch-video-wrapper=\"true\"]') || (el.getAttribute('data-hatch-video-wrapper') === 'true' ? el : null);"
        "  var isVid = (tid || '').includes('video') || !!v || !!vw;"
        "  var primary = isVid ? (v || img) : (img || v);"
        "  var src = primary ? (primary.currentSrc || primary.src || '') : '';"
        "  if(src && !seen.has(src)){"
        "    seen.add(src);"
        "    list.push({"
        "      tid: tid || el.getAttribute('data-testid') || (isVid ? 'video' : 'image'),"
        "      hasVideo: !!v,"
        "      hasImg: !!img,"
        "      videoWrapper: !!vw,"
        "      src: src,"
        "      vSrc: v ? (v.currentSrc || v.src || '') : '',"
        "      iSrc: img ? (img.currentSrc || img.src || '') : '',"
        "      w: primary ? (primary.videoWidth || primary.naturalWidth || 0) : 0,"
        "      h: primary ? (primary.videoHeight || primary.naturalHeight || 0) : 0"
        "    });"
        "  }"
        "}"
        "document.querySelectorAll('[data-testid^=\"hatch-chat-attachment-presentation-\"]').forEach(function(a){ addEl(a, a.getAttribute('data-testid')); });"
        "document.querySelectorAll('div[class*=\"hatch-agent-bubble-bg\"] img, div[class*=\"hatch-agent-bubble-bg\"] video').forEach(function(m){"
        "  var s = m.currentSrc || m.src || '';"
        "  if(s && !s.includes('avatar') && !s.includes('emoji')) addEl(m.parentElement || m, 'agent-media');"
        "});"
        "return JSON.stringify(list);"
        "})()"
    )

    def attachments(self) -> list[dict]:
        try:
            raw = self.page.js(self._ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            return []

    # ---------------- 发送 ----------------
    # 检查「文字真的进了输入框 + Send 按钮真的被渲染出来」。
    # 两个条件缺一不可：Send 按钮只有 React state 里有文字才会渲染 ——
    # 它在，就说明 React 真的收到了输入（不是 DOM value 被改了而已）。
    _SEND_BUTTON_JS = r"""(function(){
        function visible(e){
            return e.getClientRects().length > 0
                && getComputedStyle(e).visibility !== 'hidden';
        }
        var ta = document.activeElement;
        if (!ta || !ta.matches('textarea') || !visible(ta)) {
            ta = Array.from(document.querySelectorAll('textarea')).find(visible);
        }
        if (!ta) return null;
        var label = /^(?:send(?:\s+message)?|gửi(?:\s+tin\s+nhắn)?|发送(?:消息)?|發送(?:訊息)?|傳送(?:訊息)?|送出)$/iu;
        var testId = /^(?:hatch-composer-send-button|composer-send-button|send-button)$/i;
        function isSend(b){
            // The Send button itself uses the bg-chat-user-bubble color class.
            // Exclude message containers, not buttons carrying that color token.
            if (!visible(b) || b.closest('aside,nav,[role="navigation"],'
                + 'div[class*="chat-user-bubble"],div[class*="group/msg"],'
                + 'div[class*="hatch-chat-groupable-bubble"]')) return false;
            return label.test((b.getAttribute('aria-label') || '').trim())
                || testId.test((b.getAttribute('data-testid') || '').trim())
                || label.test((b.innerText || '').trim());
        }
        // Search the nearest composer first. Never search the whole document:
        // a history preview may itself contain "send", "Resend" or "Send feedback".
        for (var r = ta.parentElement; r && r !== document.body; r = r.parentElement) {
            var b = Array.from(r.querySelectorAll('button,[role="button"]')).find(isSend);
            if (b) return b;
            if (r.matches('form,main,[role="main"]')) break;
        }
        return null;
    })()"""
    _SEND_DISABLED_JS = (
        "b.disabled || b.matches(':disabled')"
        " || b.getAttribute('aria-disabled') === 'true' || b.closest('[inert]')"
    )
    _SEND_STATE_JS = (
        "(function(){var ta=document.querySelector('textarea');"
        "var b=" + _SEND_BUTTON_JS + ";"
        "return JSON.stringify({v:ta?ta.value:'',btn:b?("
        + _SEND_DISABLED_JS + "?2:1):0});})()"
    )
    _CLICK_SEND_JS = (
        "(function(){var b=" + _SEND_BUTTON_JS + ";"
        "if(!b)return 'no-button';"
        "if(" + _SEND_DISABLED_JS + ")return 'disabled';"
        "b.click();return 'clicked';})()"
    )

    def _send(self, prompt: str, *, one_send=None):
        # 1. 确保 textarea 滚动到视口中央并获得真实焦点
        try:
            self.page.js("""(function(){
                var ta = document.querySelector('textarea');
                if (ta) {
                    ta.scrollIntoView({block: 'center', inline: 'nearest'});
                    ta.focus();
                }
            })()""")
        except Exception:
            pass
        time.sleep(0.1)

        rect = self.page.js(
            "(function(){var t=document.querySelector('textarea');if(!t)return null;"
            "var r=t.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),"
            "y:Math.round(r.top+r.height/2)});})()")
        if not rect:
            raise MuseGenerationError("找不到聊天输入框")
        c = json.loads(rect)
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": c["x"], "y": c["y"],
                            "button": "left", "clickCount": 1})
        time.sleep(0.1)

        # 触发 React 18 原型 setter 以及 input/change 事件以同步发送按钮状态
        # （对于 DeepSeek/Codex 等 100KB+ 超长上下文，直接走原型 setter 仅需 <1s，避免 Input.insertText 逐字注入卡死）
        _SETTER_JS = (
            "(function(t){var ta=document.querySelector('textarea');"
            "if(!ta) return 0;"
            "ta.focus();"
            "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
            "s.call(ta,t);"
            "ta.dispatchEvent(new Event('input',{bubbles:true}));"
            "ta.dispatchEvent(new Event('change',{bubbles:true}));"
            "return (ta.value||'').length;})(%s)")
        val_len = self.page.js(_SETTER_JS % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            self.page.send("Input.insertText", {"text": prompt})
            self.page.js(_SETTER_JS % json.dumps(prompt))

        if one_send is not None:
            state = json.loads(self.page.js(self._SEND_STATE_JS) or '{}')
            if state.get('v') != prompt or state.get('btn') != 1:
                raise MuseGenerationError('Composer not ready')
            one_send()
            return self._click_send()

        # 等待发送按钮就绪并点击
        clicked = "no-button"
        t_deadline = time.time() + 3.0
        while time.time() < t_deadline:
            res = self._click_send()
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            # 兜底：Ctrl+Enter 或普通 Enter
            for combo in ({"modifiers": 1}, {}):
                for t in ("keyDown", "char", "keyUp"):
                    params = {"type": t, "key": "Enter", "code": "Enter",
                              "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                              "modifiers": combo.get("modifiers", 0)}
                    if t == "char":
                        params["text"] = "\r"
                        params["unmodifiedText"] = "\r"
                    self.page.send("Input.dispatchKeyEvent", params)
                time.sleep(1.0)
                try:
                    if self.page.js("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:
                    pass
        time.sleep(0.3)
        return clicked

    def _composer_unsent(self) -> str:
        """输入框里还留着什么（没发出去的附件 / 文字）；空串 = 输入框是空的。读不到时按空处理（不误判）。"""
        try:
            n = int(self.page.js(self._ATTACHED_COUNT_JS) or 0)
            t = int(self.page.js("(document.querySelector('textarea')||{value:''}).value.length") or 0)
        except Exception:  # noqa: BLE001
            return ""
        parts = []
        if n:
            parts.append("%d 个附件" % n)
        if t:
            parts.append("%d 字提示词" % t)
        return "、".join(parts)

    def _click_send(self) -> str:
        """只点当前输入框的发送按钮（不重新填字），不把点击等同于上游送达。"""
        try:
            return str(self.page.js(self._CLICK_SEND_JS))
        except Exception:  # noqa: BLE001
            return "error"

    # ---------------- 等待生成 ----------------
    def _last_attachment(self) -> dict | None:
        atts = self.attachments()
        return atts[-1] if atts else None

    def _scroll_bottom(self):
        """滚到聊天底部。muse.ai 的聊天滚动容器是内层 div（不是 document），
        虚拟列表按滚动位置渲染节点 —— 不滚到底，新消息根本不在 DOM 里。"""
        try:
            self.page.js(
                "(function(){"
                "var els=[...document.querySelectorAll('*')].filter(function(e){"
                "var s=getComputedStyle(e);"
                "return (s.overflowY==='auto'||s.overflowY==='scroll')"
                "&&e.scrollHeight>e.clientHeight+100;});"
                "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
                "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
                "var s=document.scrollingElement||document.body;"
                "s.scrollTop=s.scrollHeight;"
                "var el=document.querySelector('textarea');"
                "if(el)el.scrollIntoView({block:'end'});return 1;})()")
        except Exception:  # noqa: BLE001
            pass

    # Notifications must be outside chat bubbles and the user composer.
    _LIMIT_ALERTS_JS = """(function(){
        return [...document.querySelectorAll('[role="alert"],[role="status"],[data-sonner-toast],[class*="toast" i],[class*="banner" i]')]
            .filter(n => n.getClientRects().length && !n.closest('div[class*="hatch-chat-groupable-bubble"],textarea,[contenteditable="true"]')
                && !n.querySelector('div[class*="hatch-chat-groupable-bubble"],textarea,[contenteditable="true"]'))
            .map(n => (n.innerText||'').trim()).filter(Boolean).join(' ').slice(0,4000);
    })()"""

    def _wait_attachment(self, baseline_src: str, timeout: int, expect: str,
                         on_progress=None, base_agent_cnt: int = 0,
                         base_att_cnt: int = 0, stop_event=None, baseline_sources=None,
                         one_send=False, baseline_banner="") -> dict | None:
        baseline_sources = set(baseline_sources or ()) | {baseline_src}
        deadline = time.time() + timeout
        t_start = time.time()
        stable_src, stable_n = "", 0
        last_txt, txt_stable = "", 0
        refusal_last, refusal_stable = "", 0
        limit_last, limit_stable = "", 0
        latched_banner = ("", "")
        old_banner = self.detect_system_video_limit_banner(baseline_banner)[1] if expect == "video" else ""
        seen_stop = False
        previous_state = None
        last_activity = t_start
        progress_sent = 0
        resent = False
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("客户端已断开连接，终止生成任务")
            time.sleep(0.6)
            self._scroll_bottom()
            atts = self.attachments()
            # 严格按期望类型挑选附件，绝不接受跨模态兜底（如将视频请求降级为图片封面）
            matching_atts = []
            for a in atts:
                tid = (a.get("tid") or "").lower()
                has_video = bool(a.get("hasVideo"))
                has_video_wrapper = bool(a.get("videoWrapper"))
                src = a.get("src") or ""
                v_src = a.get("vSrc") or ""
                if expect == "video":
                    # tid 含 "video" 不足以命中：muse 会先把 data-testid 标成
                    # ...-presentation-video，此时 <video> 可能尚未挂上，_ATT_JS 的
                    # primary = v || img 会退回封面 img，src/w/h 全是静帧。
                    # 认真正的视频源（vSrc / hasVideo / 视频扩展名），或新版可点开播放器的
                    # data-hatch-video-wrapper（由上层点开 dialog 校验真实 <video>）。
                    is_match = (
                        has_video
                        or bool(v_src)
                        or src.endswith((".mp4", ".webm", ".mov"))
                        or (has_video_wrapper and bool(src))
                    )
                else:
                    is_match = ("image" in tid) or (
                        not has_video and not has_video_wrapper and not src.endswith((".mp4", ".webm", ".mov"))
                    )
                if is_match:
                    matching_atts.append(a)

            att = matching_atts[-1] if matching_atts else None
            has_new_matching_att = False
            for m_att in matching_atts:
                m_src = m_att.get("src") or ""
                m_vsrc = m_att.get("vSrc") or ""
                m_check = (
                    (m_vsrc if m_vsrc else (m_src if (m_src.endswith((".mp4", ".webm", ".mov")) or m_att.get("videoWrapper")) else ""))
                    if expect == "video"
                    else m_src
                )
                if m_check and m_check not in baseline_sources:
                    has_new_matching_att = True
                    break
            has_new_video_card = expect == "video" and any(
                "video" in (a.get("tid") or "").lower()
                and any((a.get(k) or "") not in baseline_sources for k in ("src", "vSrc", "iSrc") if a.get(k))
                for a in atts
            )
            if att:
                src = att.get("src") or ""
                v_src = att.get("vSrc") or ""
                w = att.get("w", 0) or 0
                h = att.get("h", 0) or 0
                # 视频任务禁止用封面 src 冒充成品；无 vSrc 时仅接受显式视频后缀或新版视频播放器卡片
                if expect == "video":
                    check_src = v_src if v_src else (
                        src if (src.endswith((".mp4", ".webm", ".mov")) or att.get("videoWrapper")) else ""
                    )
                else:
                    check_src = src
                if check_src and check_src not in baseline_sources:
                    if w > 0 and h > 0:
                        return att
                    if check_src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = check_src, 0
                    if stable_n >= 1:
                        return att
            elapsed = time.time() - t_start
            cur_cnt = base_agent_cnt
            cur_txt = ""
            turn_txt = ""
            has_stop = False
            tail = ""
            try:
                st_raw = self.page.js("""(function(){
                    var bs=[].slice.call(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
                        .filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});
                    var lastTxt = bs.length ? (bs[bs.length-1].innerText||'').trim() : '';
                    var turnBs = bs.slice(%d);
                    var turnTxt = turnBs.map(function(b){return (b.innerText||'').trim();}).filter(Boolean).join('\\n');
                    var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                        || document.querySelector('button[aria-label*="Stop" i]')
                        || document.querySelector('button[aria-label*="停止"]'));
                    var fullTxt = document.body ? (document.body.innerText||'') : '';
                    var tail = fullTxt.slice(-1200);
                    var banner = (""" % max(0, int(base_agent_cnt)) + self._LIMIT_ALERTS_JS + """);
                    return JSON.stringify({cnt: bs.length, txt: turnBs.length ? turnTxt : lastTxt, turn_txt: turnTxt,
                        stop: hasStop, tail: tail, banner: banner,
                        path: location.pathname || '', href: location.href || ''});
                })()""")
                st = json.loads(st_raw) if st_raw else {}
            except Exception:
                st = {}
            tail = st.get("tail") or ""
            banner = st.get("banner") or ""
            cur_cnt = int(st.get("cnt") or 0)
            cur_txt = st.get("txt") or ""
            turn_txt = (
                (st.get("turn_txt") or "")
                if "turn_txt" in st
                else (cur_txt if cur_cnt > base_agent_cnt else "")
            )
            has_stop = bool(st.get("stop"))
            path = st.get("path") or ""
            seen_stop = seen_stop or has_stop
            state = (cur_cnt, turn_txt or cur_txt, len(atts), has_stop, path)
            if previous_state is None or state != previous_state:
                last_activity = time.time()
                previous_state = state

            if on_progress:
                milestone = 25 if seen_stop else 20
                if cur_cnt > base_agent_cnt:
                    milestone = 40
                if milestone > progress_sent:
                    try:
                        on_progress(milestone)
                        progress_sent = milestone
                    except Exception:
                        pass

            # COOL AI 2026-11-08：发出 25 秒后模型毫无回复、输入框里还留着附件 / 文字 = 这条消息没发出去。
            # 补点一次发送；60 秒仍没发出就报错，交给外层换号重试（以前要干等到总超时 10 分钟）。
            if not one_send and elapsed > 25.0 and cur_cnt == base_agent_cnt:
                unsent = self._composer_unsent()
                if unsent and not resent:
                    resent = True
                    log.warning("提示词发出 %.0f 秒后仍在输入框（%s），补点一次发送", elapsed, unsent)
                    self._click_send()
                elif unsent and elapsed > 60.0:
                    raise MuseGenerationError("提示词没有发出去（%s 仍在输入框里），终止等待并换号重试" % unsent)

            if expect == "video":
                # System banner (e.g. "Muse: You’ve reached your weekly video generation limit. Upgrade now...")
                # may render outside agent bubbles, above a long (>1200-char) prompt/reply, or as an auto-dismissing
                # toast while `has_stop` is briefly true. Latch any system banner observed during this turn so it
                # can never be truncated out of `tail` or misclassified as REFUSAL_POLICY.
                if banner:
                    sys_kind, sys_msg = self.detect_system_video_limit_banner(banner)
                    if sys_kind and sys_msg != old_banner:
                        latched_banner = (sys_kind, sys_msg)
                limit_probe = turn_txt if cur_cnt > base_agent_cnt else ""
                limit_kind, limit_msg = self.detect_video_limit_text(limit_probe)
                if not limit_kind and latched_banner[0]:
                    limit_kind, limit_msg = latched_banner
                if limit_kind and not has_stop and not has_new_matching_att:
                    sig_lim = limit_kind
                    if sig_lim == limit_last:
                        limit_stable += 1
                    else:
                        limit_last, limit_stable = sig_lim, 0
                    if limit_stable >= 2 and elapsed > 3.0:
                        sched = self.scheduled_task_detected(turn_txt if cur_cnt > base_agent_cnt else banner)
                        raise MuseVideoLimitError(
                            f"账号触达视频生成限额 ({limit_kind}): {limit_msg}",
                            limit_kind=limit_kind,
                            scheduled_task=sched,
                        )
                else:
                    limit_last, limit_stable = "", 0

            quota_text = (turn_txt if cur_cnt > base_agent_cnt else "") if expect == "video" else tail
            if re.search(r"额度不足|积分不足|out of credits|达到上限|token limit", quota_text, re.I):
                raise MuseQuotaError("账号额度不足")
            # A Stop button is also shown for messages never acknowledged by the gateway.
            if elapsed > 30.0 and cur_cnt == base_agent_cnt and re.search(
                    r"Still sending|Delivery not confirmed|正在发送|未确认送达", tail, re.I):
                raise MuseGenerationError(
                    "提示词未成功送达后端（Still sending / Delivery not confirmed），终止等待并重试")

            refusal_source = turn_txt if cur_cnt > base_agent_cnt else (
                tail if seen_stop and not has_stop and elapsed > 20.0 else "")
            # A region restriction must come from this turn's agent reply,
            # not the page tail (which can contain prompts and older replies).
            region_txt = (
                self.detect_video_region_text(turn_txt) if expect == "video" and cur_cnt > base_agent_cnt else ""
            )
            refusal = region_txt or self._media_refusal_text(refusal_source, expect)
            if refusal and not has_stop and not has_new_matching_att:
                if refusal == refusal_last:
                    refusal_stable += 1
                else:
                    refusal_last, refusal_stable = refusal, 0
                if refusal_stable >= 4 and elapsed > 8.0:
                    if expect == "video" and latched_banner[0]:
                        sched = self.scheduled_task_detected(turn_txt if cur_cnt > base_agent_cnt else banner)
                        raise MuseVideoLimitError(
                            f"账号触达视频生成限额 ({latched_banner[0]}): {latched_banner[1]}",
                            limit_kind=latched_banner[0],
                            scheduled_task=sched,
                        )
                    raise MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {refusal}")
            else:
                refusal_last, refusal_stable = "", 0

            if cur_cnt > base_agent_cnt and turn_txt and not has_stop and not has_new_matching_att and not has_new_video_card:
                # Media-status text can precede a real attachment; do not fail on it.
                is_media_report = self._media_status_pending(turn_txt)
                if not is_media_report:
                    if turn_txt == last_txt:
                        txt_stable += 1
                    else:
                        last_txt, txt_stable = turn_txt, 0
                    if txt_stable >= 15 and elapsed > 8.0:
                        clean = self._clean_model_text(turn_txt)
                        if expect == "video" and latched_banner[0]:
                            sched = self.scheduled_task_detected(turn_txt or tail)
                            raise MuseVideoLimitError(
                                f"账号触达视频生成限额 ({latched_banner[0]}): {latched_banner[1]}",
                                limit_kind=latched_banner[0],
                                scheduled_task=sched,
                            )
                        if self._media_service_busy(turn_txt):
                            raise MuseServiceBusyError(
                                f"Muse 媒体服务暂时不可用（上游过载/503），本次未生成媒体: {clean}")
                        raise MuseModelRefusalError(
                            f"模型未生成媒体，仅返回文本: {clean}")
                else:
                    txt_stable = 0
            else:
                txt_stable = 0

            # Muse accepted the click but never created a thread. Requiring a completed
            # Stop-button lifecycle, an idle page, no messages/attachments and /thread/new
            # avoids treating ordinary long video rendering as failure.
            if (expect == "video" and seen_stop and not has_stop
                    and path.rstrip("/").endswith("/thread/new")
                    and cur_cnt <= base_agent_cnt and len(atts) <= base_att_cnt
                    and elapsed >= 180.0 and time.time() - last_activity >= 90.0):
                raise MuseGenerationError(
                    "Muse 未建立视频任务线程，页面在提交结束后持续无响应（已提前停止等待）")
        return None

    @staticmethod
    def _clean_model_text(text: str, limit: int = 240) -> str:
        clean = re.sub(r"\s+", " ", text or "").strip()
        return clean[:limit]

    _NEGATED_VIDEO_REGION_RE = re.compile(
        r"(?:"
        r"\b(?:không\s+phải|chứ\s+không\s+phải|khác(?:\s+với)?)\s+"
        r"(?:(?:do|lỗi|vì|bởi|mã\s+lỗi)\s+){0,2}[^.,;—–!?\n]{0,60}?(?:quốc\s+gia|khu\s+vực)"
        r"|\bnot\s+(?:(?:due\s+to|because\s+of)\s+[^.,;—–!?\n]{0,45}?\b(?:country|region)\b|(?:a|an|the)\s+(?:country(?:\s*(?:/|or)\s*region)?|region)\s+(?:issue|error|restriction|limit|block))"
        r"|(?:不是|并非|不同于)(?:因为)?[^，,。；;!?\n]{0,30}?(?:国家|地区)(?:限制|不支持|不可用|问题)"
        r")",
        re.I,
    )

    _VIDEO_REGION_VI_RE = re.compile(
        r"(?P<reason>(?:tính\s+năng\s+)?(?:(?:tạo|sinh|dựng)\s+video|video\s+generation)\s+"
        r"(?:hiện\s+)?(?:tạm\s+thời\s+)?(?:vẫn\s+)?"
        r"(?:chưa\s+|không\s+)(?:khả\s+dụng|(?:được\s+)?hỗ\s+trợ|mở)\s+"
        r"(?:(?:cho|với|đối\s+với)\s+tài\s+khoản(?:\s+này)?\s+)?"
        r"(?:ở|tại|cho|với|trong)\s+"
        r"(?:quốc\s+gia\s*/\s*khu\s+vực|quốc\s+gia(?:\s+(?:hoặc|hay)\s+khu\s+vực)?|khu\s+vực)"
        r"(?:\s+(?:hiện\s+tại|này|đó|của\s+(?:tài\s+khoản(?:\s+hiện\s+tại|\s+này)?|bạn|anh\s*/?\s*chị|mình)))?)",
        re.I,
    )

    _VIDEO_REGION_EN_RE = re.compile(
        r"(?P<reason>(?:video\s+generation|generating\s+videos?|creating\s+videos?|(?:that|this)\s+(?:video|feature)|it)\s+"
        r"(?:is\s+not|isn['’ʼ]?t|not|currently\s+not)\s+(?:currently\s+)?(?:available|supported)\s+"
        r"(?:for\s+(?:your|this)\s+account\s+)?in\s+(?:your|this|the\s+current)\s+"
        r"(?:country(?:\s*(?:/|or)\s*region)?|region)\b"
        r"|\bnot\s+(?:available|supported)\s+in\s+your\s+(?:country(?:\s*(?:/|or)\s*region)?|region)\b)",
        re.I,
    )

    _VIDEO_REGION_ZH_RE = re.compile(
        r"(?P<reason>(?:当前|您(?:当前)?|所在|该|本|此)(?:账号)?(?:所在)?(?:的)?(?:国家\s*/\s*地区|国家|地区)"
        r"[^。！？!?\n]{0,18}?(?:暂不|不|未|无法)(?:支持|可用|开放|提供)[^。！？!?\n]{0,12}?(?:视频|影片)?"
        r"|(?:视频|影片)(?:生成|服务|功能)?(?:在)?[^。！？!?\n]{0,16}?(?:国家\s*/\s*地区|国家|地区)"
        r"[^。！？!?\n]{0,12}?(?:暂不|不|未|无法)(?:支持|可用|开放|提供))",
        re.I,
    )

    @classmethod
    def _strip_region_negations(cls, text: str) -> str:
        clean = re.sub(r"\s+", " ", unicodedata.normalize("NFC", text or "")).strip()
        body = clean.removeprefix("模型未生成媒体，仅返回文本: ")
        return cls._NEGATED_VIDEO_REGION_RE.sub(" ", body)

    @classmethod
    def video_region_vi_text(cls, text: str) -> str:
        match = cls._VIDEO_REGION_VI_RE.search(cls._strip_region_negations(text))
        return match["reason"] if match else ""

    @classmethod
    def detect_video_region_text(cls, text: str) -> str:
        body = cls._strip_region_negations(text)
        if not body:
            return ""
        for rx in (cls._VIDEO_REGION_VI_RE, cls._VIDEO_REGION_EN_RE, cls._VIDEO_REGION_ZH_RE):
            m = rx.search(body)
            if m:
                return m["reason"]
        return ""

    _NEGATED_VIDEO_LIMIT_RE = re.compile(
        r"(?:"
        r"\b(?:không\s+phải|chứ\s+không\s+phải|khác(?:\s+với)?)\s+"
        r"(?:(?:do|lỗi|vì|bởi|mã\s+lỗi)\s+){0,2}"
        r"(?:(?:hệ\s+thống\s+(?:tạo|sinh|dựng)\s+video\s+)?(?:đã\s+)?(?:chạm|đạt|hết|vượt)\s+)?"
        r"(?:giới\s+hạn|hạn\s+mức)\s+"
        r"[^.!?\n]{0,85}?(?:7\s*ngày|bảy\s*ngày|tuần|24\s*giờ|24h|ngày|(?:1\s*)?giờ)"
        r"|\bnot\s+(?:due\s+to|because\s+of|a|an|the)\s+[^.,;—–!?\n]{0,55}?"
        r"(?:weekly|7[- ]day|daily|24[- ]?h(?:our)?|hourly|1[- ]?h(?:our)?|(?:past|last)\s+hour)\s+"
        r"(?:video\s+)?(?:generation\s+)?(?:limit|quota)"
        r"|(?:不是|并非|不同于)(?:因为)?[^，,。；;!?\n]{0,30}?"
        r"(?:每周|每週|本周|本週|7\s*天|七天|每日|24\s*小时|每小时|每小時|(?:过去|最近|近)?\s*(?:1|一)\s*(?:个)?小时|1\s*小时|一小时)"
        r"(?:的)?(?:视频|影片)?(?:生成)?(?:次数|额度|限额|上限|配额)"
        r")",
        re.I,
    )

    _VI_WEEKLY_WINDOW = (
        r"(?:(?:trong\s+)?(?:7\s*ngày|bảy\s*ngày)(?:\s+(?:gần\s+nhất|gần\s+đây|qua|vừa\s+qua))?"
        r"|hàng\s+tuần|hằng\s+tuần|mỗi\s+tuần|tuần\s+này|tuần)"
    )
    _VI_DAILY_WINDOW = (
        r"(?:(?:trong\s+)?(?:24\s*giờ|24h)(?:\s+(?:gần\s+nhất|gần\s+đây|qua|vừa\s+qua))?"
        r"|hằng\s+ngày|hàng\s+ngày|mỗi\s+ngày|trong\s+ngày|hôm\s+nay|ngày)"
    )
    _VI_HOURLY_WINDOW = (
        r"(?:(?:trong\s+)?(?<!24\s)(?<!24)(?:1\s*giờ|một\s+giờ|60\s*phút)(?:\s+(?:gần\s+nhất|gần\s+đây|qua|vừa\s+qua))?"
        r"|trong\s+giờ\s+(?:qua|vừa\s+qua|gần\s+nhất|này)|hàng\s+giờ|hằng\s+giờ|mỗi\s+giờ)"
    )
    _VI_VIDEO_SUBJ = (
        r"(?:(?:hệ\s+thống|tính\s+năng|dịch\s+vụ|công\s+cụ|lượt|yêu\s+cầu)\s+)?"
        r"(?:(?:tạo|sinh|dựng)\s+video|video)\s+"
        r"(?:hiện\s+|vừa\s+)?(?:đã\s+|đang\s+|vẫn\s+(?:đã\s+|đang\s+)?)?"
        r"(?:chạm|đạt|hết|vượt|đầy|bị(?:\s+chặn(?:\s+(?:bởi|do))?)?)\s+"
        r"(?:(?:đến|mức|ngưỡng)\s+)?(?:giới\s+hạn|hạn\s+mức)(?:\s+(?:(?:tạo|sinh|dựng)\s+)?video)?"
    )

    _WEEKLY_VIDEO_LIMIT_RE = re.compile(
        r"(?:"
        r"(?:you['’ʼ]?ve|you\s+have)\s+reached\s+your\s+weekly\s+video\s+generation\s+limit"
        r"|\b(?:reached|hit|exceeded)\s+(?:(?:your|the|its)\s+)?(?:weekly|7[- ]day)\s+video\s+(?:generation\s+)?(?:limit|quota)\b"
        r"|\b(?:weekly|7[- ]day)\s+video\s+(?:generation\s+)?(?:limit|quota)\s+(?:has\s+been\s+|is\s+)?(?:reached|exceeded|exhausted|used\s+up|full)\b"
        r"|\b(?:(?:your|the|its)\s+)?(?:video\s+(?:generation\s+)?(?:system\s+)?)?(?:limit|quota)\s+for\s+the\s+(?:last|past)\s+(?:7\s+days|week)\s+(?:has\s+been\s+|is\s+)?(?:reached|exceeded|exhausted|used\s+up|full)\b"
        r"|\bvideo\s+generation\s+(?:system\s+)?(?:is\s+|has\s+)?(?:blocked|paused|limited|reached|exceeded)\s+(?:by|due\s+to|its)?\s*(?:(?:your|the)\s+)?(?:weekly|7[- ]day|(?:last|past)\s+7\s+days)\s+(?:video\s+)?(?:limit|quota)\b"
        rf"|\b(?:chạm|đạt|hết|vượt|đầy|(?:(?:đang|vẫn(?:\s+đang)?|tạm|bị)\s+)?chặn(?:\s+(?:theo|bởi|do|vì))?|bị)\s+(?:(?:đến|mức|ngưỡng)\s+)?(?:giới\s+hạn|hạn\s+mức)\s+(?:(?:tạo|sinh|dựng)\s+)?video\s+{_VI_WEEKLY_WINDOW}\b"
        rf"|\b{_VI_VIDEO_SUBJ}\s+{_VI_WEEKLY_WINDOW}\b"
        rf"|\b(?:giới\s+hạn|hạn\s+mức)\s+(?:(?:tạo|sinh|dựng)\s+)?video\s+{_VI_WEEKLY_WINDOW}\s+(?:(?:vẫn\s+)?(?:đã|đang|còn|vẫn)\s+(?:hết|đạt|chạm|đầy|bị\s+chặn)|(?:vẫn\s+)?chưa\s+(?:được\s+)?mở(?:\s+lại)?)\b"
        r"|(?:每周|每週|本周|本週|(?:过去|最近|近)\s*7\s*天|7\s*天|七天)(?:的)?(?:视频|影片)(?:生成)?(?:次数|额度|限额|上限|配额){1,2}[^。！？!?\n]{0,16}(?:已达|已用完|耗尽|达到上限|用完|已满|受限|拦截|限制|阻止|挡住|卡住)"
        r"|被\s*(?:过去|最近|近)?\s*(?:每周|每週|本周|本週|7\s*天|七天)(?:的)?(?:视频|影片)(?:生成)?(?:次数|额度|限额|上限|配额){1,2}[^。！？!?\n]{0,12}(?:拦截|限制|阻止|挡住|卡住|拒绝)"
        r"|(?:已达|达到|触达|超出|仍是|还是|依然是|仍处于|处于|卡在)[^。！？!?\n]{0,12}(?:每周|每週|本周|本週|(?:过去|最近|近)\s*7\s*天|7\s*天|七天)(?:的)?(?:视频|影片)(?:生成)?(?:次数|额度|限额|上限|配额)+"
        r"|(?:视频|影片)(?:生成)?(?:系统|服务|功能)?(?:次数|额度|限额|配额)?\s*(?:已达|达到|触达|超出|已到|已用完|耗尽)\s*(?:过去|最近|近)?\s*(?:7\s*天|七天|每周|每週|本周|本週)(?:的)?(?:(?:视频|影片)(?:生成)?)?(?:上限|限额|额度|次数)"
        r")",
        re.I,
    )

    _DAILY_VIDEO_LIMIT_RE = re.compile(
        r"(?:"
        rf"\b(?:hết|đạt|chạm|vượt|đầy|(?:(?:đang|vẫn(?:\s+đang)?|tạm|bị)\s+)?chặn(?:\s+(?:theo|bởi|do|vì))?)\s+(?:(?:đến|mức|ngưỡng)\s+)?(?:giới\s+hạn|hạn\s+mức)\s+(?:(?:tạo|sinh|dựng)\s+)?video\s+{_VI_DAILY_WINDOW}\b"
        rf"|\b{_VI_VIDEO_SUBJ}\s+{_VI_DAILY_WINDOW}\b"
        rf"|\b(?:giới\s+hạn|hạn\s+mức)\s+(?:(?:tạo|sinh|dựng)\s+)?video\s+{_VI_DAILY_WINDOW}\s+(?:(?:vẫn\s+)?chưa\s+(?:được\s+)?mở(?:\s+lại)?|(?:vẫn\s+)?(?:đã|đang|còn)\s+(?:hết|đạt|chạm|đầy|bị\s+chặn))\b"
        r"|\bdaily\s+(?:video\s+(?:generation\s+)?|budget\s+)?(?:limit|quota)\s+(?:has\s+been\s+|is\s+)?(?:reached|exhausted|exceeded)\b"
        r"|\b(?:reached|hit|exceeded)\s+(?:(?:your|the|its)\s+)?(?:daily|rolling\s+24[- ]?h(?:our)?|24[- ]?h(?:our)?)\s+(?:video\s+(?:generation\s+)?|budget\s+)?(?:limit|quota)\b"
        r"|\bvideo\s+generation\s+(?:failed\s+due\s+to|blocked\s+by)\s+(?:the\s+)?(?:daily|24[- ]?h(?:our)?)\s+(?:budget\s+|video\s+)?(?:limit|quota)\b"
        r"|\b(?:rolling\s+)?24[- ]?h(?:our)?\s+video\s+(?:generation\s+)?(?:limit|quota)\s+(?:has\s+been\s+|is\s+)?(?:reached|exhausted|exceeded)\b"
        r"|\bblocked\s+video\s+generation\s+pending\s+24[- ]?hour\s+limit\s+reset\b"
        r"|(?:滚动\s*24\s*小时|每日|每天|今日|今天|24\s*小时)(?:的)?(?:视频|影片)?(?:生成)?(?:次数|额度|限额|上限|配额)[^。！？!?\n]{0,18}(?:已达|已用完|耗尽|达到上限|用完|已满|不足)"
        r"|(?:仍是|还是|依然是|仍处于|处于)[^。！？!?\n]{0,12}(?:滚动\s*24\s*小时|每日|每天|今日|今天|24\s*小时)(?:的)?(?:视频|影片)(?:生成)?(?:次数|额度|限额|上限|配额)+"
        r")",
        re.I,
    )

    _HOURLY_VIDEO_LIMIT_RE = re.compile(
        r"(?:"
        rf"\b(?:hết|đạt|chạm|vượt|đầy|(?:(?:đang|vẫn(?:\s+đang)?|tạm|bị)\s+)?chặn(?:\s+(?:theo|bởi|do|vì))?)\s+(?:(?:đến|mức|ngưỡng)\s+)?(?:giới\s+hạn|hạn\s+mức)\s+(?:(?:tạo|sinh|dựng)\s+)?video\s+{_VI_HOURLY_WINDOW}\b"
        rf"|\b{_VI_VIDEO_SUBJ}\s+{_VI_HOURLY_WINDOW}\b"
        rf"|\b(?:giới\s+hạn|hạn\s+mức)\s+(?:(?:tạo|sinh|dựng)\s+)?video\s+{_VI_HOURLY_WINDOW}\s+(?:(?:vẫn\s+)?chưa\s+(?:được\s+)?mở(?:\s+lại)?|(?:vẫn\s+)?(?:đã|đang|còn)\s+(?:hết|đạt|chạm|đầy|bị\s+chặn))\b"
        r"|(?:you['’ʼ]?ve|you\s+have)\s+reached\s+your\s+hourly\s+video\s+(?:generation\s+)?limit\b"
        r"|\b(?:reached|hit|exceeded)\s+(?:(?:your|the|its)\s+)?(?:hourly|rolling\s+1[- ]?h(?:our)?|1[- ]?h(?:our)?|60[- ]?minute)\s+video\s+(?:generation\s+)?(?:limit|quota)\b"
        r"|\b(?:hourly|1[- ]?h(?:our)?|60[- ]?minute)\s+video\s+(?:generation\s+)?(?:limit|quota)\s+(?:has\s+been\s+|is\s+)?(?:reached|exceeded|exhausted|used\s+up|full)\b"
        r"|\b(?:(?:your|the|its)\s+)?(?:video\s+(?:generation\s+)?(?:system\s+)?)?(?:limit|quota)\s+for\s+the\s+(?:last|past)\s+(?:1\s+)?hour\s+(?:has\s+been\s+|is\s+)?(?:reached|exceeded|exhausted|used\s+up|full)\b"
        r"|\bvideo\s+(?:generation\s+)?(?:system\s+)?(?:has\s+)?(?:reached|hit|exceeded)\s+(?:its|the|your)\s+(?:video\s+)?(?:limit|quota)\s+(?:for|in)\s+the\s+(?:last|past)\s+(?:1\s+)?hour\b"
        r"|(?:每小时|每小時|(?:过去|最近|近)\s*(?:1|一)\s*(?:个)?小时|1\s*小时|一小时|60\s*分钟)(?:的)?(?:视频|影片)(?:生成)?(?:次数|额度|限额|上限|配额){1,2}[^。！？!?\n]{0,16}(?:已达|已用完|耗尽|达到上限|用完|已满|受限|拦截|限制|阻止)"
        r"|(?:已达|达到|触达|超出|仍是|还是|依然是|仍处于|处于)[^。！？!?\n]{0,12}(?:每小时|每小時|(?:过去|最近|近)\s*(?:1|一)\s*(?:个)?小时|1\s*小时|一小时|60\s*分钟)(?:的)?(?:视频|影片)(?:生成)?(?:次数|额度|限额|上限|配额)+"
        r")",
        re.I,
    )

    _SYSTEM_WEEKLY_BANNER_RE = re.compile(
        r"(?:"
        r"(?:you['’ʼ]?ve|you\s+have)\s+reached\s+your\s+weekly\s+video\s+generation\s+limit[.!\s]+upgrade\s+now\s+to\s+create\s+more\s+videos"
        r"|bạn\s+đã\s+(?:đạt|chạm)\s+giới\s+hạn\s+tạo\s+video\s+hàng\s+tuần[.!\s]+hãy\s+nâng\s+cấp\s+ngay\s+để\s+tạo\s+nhiều\s+video\s+hơn"
        r"|您本周的视频生成次数已用完[，,。!\s]*升级套餐可继续生成更多视频"
        r")",
        re.I,
    )

    _SCHEDULED_TASK_RE = re.compile(
        r"(?:"
        r"\bview\s+scheduled\s+task\b"
        r"|\bscheduled\s+task\b[\s\S]{0,160}\b(?:video|limit|giới\s+hạn|chạy\s+lại|tạo\s+lại)\b"
        r"|\bhẹn\s+(?:tự\s+)?chạy\s+lại\b"
        r"|\bcứ\s+3\s*giờ\s+thử\s+(?:lại\s+)?một\s+lần\b"
        r"|\bevery\s+3\s*hours?\b"
        r"|定时任务|(?:每日)?自动重试队列"
        r"|额度恢复后(?:(?:会|将)\s*(?:直接|自动)\s*按|(?:再|自动)\s*(?:重新)?(?:生成|重试))"
        r")",
        re.I,
    )

    @classmethod
    def scheduled_task_detected(cls, text: str) -> bool:
        clean = unicodedata.normalize("NFC", text or "")
        clean = re.sub(
            r"(?:\bkhông\s+(?:tự(?:\s+động)?\s+)?(?:tạo\s+lịch\s+|hẹn(?:\s+tự(?:\s+động)?)?\s+(?:chạy|tạo|thử)\s+lại|tạo\s+scheduled\s+task)[^.!?\n]*"
            r"|\bno\s+scheduled\s+task[^.!?\n]*|(?:未|没有|不再)(?:自动)?创建定时任务[^。！？\n]*)",
            "", clean, flags=re.I)
        return bool(clean and cls._SCHEDULED_TASK_RE.search(clean))

    @classmethod
    def detect_video_limit_text(cls, text: str) -> tuple[str, str]:
        clean = cls._clean_model_text(unicodedata.normalize("NFC", text or ""), limit=4000)
        if not clean:
            return "", ""
        body = clean.removeprefix("模型未生成媒体，仅返回文本: ")
        probe = cls._NEGATED_VIDEO_LIMIT_RE.sub(" ", body)
        if cls._WEEKLY_VIDEO_LIMIT_RE.search(probe):
            return "WEEKLY_VIDEO_LIMIT", body[:360]
        if cls._DAILY_VIDEO_LIMIT_RE.search(probe):
            return "LIMIT_REACHED", body[:360]
        if cls._HOURLY_VIDEO_LIMIT_RE.search(probe):
            return "HOURLY_VIDEO_LIMIT", body[:360]
        # Scheduled task card expressly waiting for video limit to reopen (when 24h vs 7d wasn't repeated in card title)
        if cls.scheduled_task_detected(probe) and re.search(
            r"(?:khi\s+(?:hết\s+)?(?:giới\s+hạn|hạn\s+mức)\s+(?:tạo\s+)?video\s*(?:mở\s+lại)?|when\s+(?:the\s+)?video\s+(?:generation\s+)?limit\s+resets?)",
            probe, re.I,
        ):
            return "LIMIT_REACHED", body[:360]
        return "", ""

    @classmethod
    def detect_system_video_limit_banner(cls, tail: str) -> tuple[str, str]:
        clean = cls._clean_model_text(unicodedata.normalize("NFC", tail or ""), limit=4000)
        m = cls._SYSTEM_WEEKLY_BANNER_RE.search(clean)
        if m:
            return "WEEKLY_VIDEO_LIMIT", m.group(0)
        return "", ""

    @classmethod
    def _media_status_pending(cls, text: str) -> bool:
        """A success claim can precede an attachment; it is never delivery proof."""
        if cls.detect_video_limit_text(text)[0] or cls.detect_video_region_text(text) or cls.scheduled_task_detected(text):
            return False
        if re.search(
                r"(?:未|没(?:有)?|无法|不能|未能)[^。！？!?\n]{0,16}(?:生成|制作|提供|完成)|"
                r"(?:生成|制作|渲染|处理)[^。！？!?\n]{0,12}(?:失败|未成功)|"
                r"\b(?:không\s+thể|chưa\s+thể|không\s+(?:tạo|sinh|dựng)\s+được|thất\s+bại)\b|"
                r"\b(?:not|never|hasn['’]t|wasn['’]t|isn['’]t)\s+(?:(?:be|been|successfully)\s+){0,3}"
                r"(?:generated|created|completed|ready)|"
                r"\b(?:no|without)\s+(?:video|clip|image|picture|animation)\b"
                r"[^.\n]{0,60}\b(?:generated|created|ready)|"
                r"\b(?:failed|cannot|can['’]t|could not|couldn['’]t|unable to)\b"
                r"[^.\n]{0,60}\b(?:generat(?:e|ed|ing)|creat(?:e|ed|ing)|render|provide|video|image)\b|"
                r"\b(?:video|image|render|upload)\b[^.\n]{0,32}\bfailed\b",
                text, re.I):
            return False
        return bool(re.search(
            r"\.(?:webp|png|jpe?g|mp4|webm)|imagine_media|deliverable|"
            r"generated\s+.*image|verified\s+generated|artifact|"
            r"(?:^|[。.!！\n])\s*我?已经?按照?[^，,。.!！？?；;\n]{1,48}(?:作为|用作)"
            r"(?:第一帧|首帧)(?:参考图)?生成了?(?:视频)?(?=\s*(?:[，,。.!！；;]|$))|"
            r"(?:^|[.!\n])\s*(?:mình\s+)?đã\s+(?:tạo|dựng|sinh)\s+video[^.!?\n]{0,60}"
            r"(?:khung\s+hình\s+đầu|ảnh\s+đầu\s+tiên|first\s+frame)|"
            r"(?:^|[.!\n])\s*(?:i(?:'ve|\s+have)\s+)?generated\s+(?:the\s+|a\s+)?video\s+"
            r"(?:using|with|from)\b[^.!?\n]{0,60}\bfirst\s+frame\b|"
            r"^(?:已(?:经)?(?:成功)?生成|生成好了|生成完毕|已完成|做好了)(?:[，。！\s]|$)|"
            r"(?:视频|影片|短片|图片|图像)[^。！？!?\n]{0,40}"
            r"(?:已(?:经)?(?:成功)?生成|生成(?:成功|好了|完毕|完成)|已(?:经)?完成|做好了)|"
            r"(?:已(?:经)?(?:成功)?生成|生成好了|生成完毕|已完成|做好了)"
            r"[^。！？!?\n]{0,32}(?:视频|影片|短片|图片|图像)|"
            r"\b(?:video|clip|image|picture|animation)\b[^.\n]{0,60}"
            r"\b(?:generated|created|rendered|completed|ready)\b|"
            r"\b(?:generated|created|rendered|completed)\b[^.\n]{0,32}"
            r"\b(?:video|clip|image|picture|animation)\b", text, re.I))

    # Muse's agent reports its own media-backend outages in prose, e.g.
    # "视频服务那边暂时过载了（503）" / "视频生成服务暂时不可用" / "video service is overloaded".
    _SERVICE_BUSY_RE = re.compile(
        r"(?:\b50[234]\b|过载|超载|繁忙|拥挤|"
        r"(?:服务|接口|后端|那边)[^。！？!?\n]{0,12}(?:暂时)?(?:不可用|无法使用|出错|返回(?:了)?(?:错误|不可用))|"
        r"暂时不可用|暂不可用|"
        r"\boverload(?:ed)?\b|\btemporarily unavailable\b|\bservice unavailable\b|"
        r"\b(?:service|server|backend)\b[^.\n]{0,40}\b(?:unavailable|down|busy|error)\b)",
        re.I)
    # Content/policy/region problems are not transient even if the reply also says "try again".
    _SERVICE_BUSY_EXCLUDE_RE = re.compile(
        r"国家|地区|country|region|违规|政策|policy|安全|safety|不允许|not allowed|"
        r"额度|积分|credits?\b|quota|上限|limit reached",
        re.I)

    @classmethod
    def _media_service_busy(cls, text: str) -> bool:
        """True only when the reply blames a temporary outage of Muse's media service."""
        clean = cls._clean_model_text(text, limit=2000)
        if not clean or cls._SERVICE_BUSY_EXCLUDE_RE.search(clean):
            return False
        return bool(cls._SERVICE_BUSY_RE.search(clean))

    @classmethod
    def _media_refusal_text(cls, text: str, expect: str) -> str:
        """Return only an explicit media refusal line, never an arbitrary page tail."""
        if not text:
            return ""
        patterns = [
            r"^(?:没生成成|视频没生成成功|视频未生成成功|视频生成失败)[^\n]{0,240}"
            r"(?:国家|地区|country|region)[^\n]{0,160}(?:不支持|不可用|无法|not available|unavailable|not supported)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}video[^\n]{0,160}"
            r"(?:country|region|not available|unavailable|not supported)",
        ] if expect == "video" else [
            r"^(?:图片没生成成功|图片未生成成功|图片生成失败|无法生成图片)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}image",
        ]
        for line in reversed((text or "").splitlines()):
            clean = cls._clean_model_text(line)
            if clean and any(re.search(pattern, clean, re.I) for pattern in patterns):
                return clean
        return ""

    # ---------------- 取字节 ----------------
    _EXTRACT_JS = r"""
    (async function(src, expect){
      try{
        var u = src;
        if(!u) return JSON.stringify({ok:false,err:'no-media-src'});
        var r = await fetch(u);
        if(!r.ok) return JSON.stringify({ok:false,err:'media-http-'+r.status});
        var b = await r.blob();
        var ab = await b.arrayBuffer();
        var bytes = new Uint8Array(ab);
        var s = '';
        for(var i=0; i<bytes.length; i+=65536){
          s += String.fromCharCode.apply(null, bytes.subarray(i, i+65536));
        }
        return JSON.stringify({ok:true, mime:b.type||'', size:b.size, url:u, b64:btoa(s)});
      }catch(e){
        return JSON.stringify({ok:false, err:String(e)});
      }
    })(%s, %s)
    """

    # ---------------- 文本 / 代码对话 ----------------
    _AGENT_TEXT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "for(var i=bs.length-1;i>=0;i--){"
        "var cs=bs[i].className||'';"
        "if(/hatch-agent-bubble-bg/.test(cs))return bs[i].innerText||'';}"
        "return '';})()"
    )
    _USER_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/chat-user-bubble/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _AGENT_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/hatch-agent-bubble-bg/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _POLL_CHAT_JS = (
        "(function(){"
        "var els=[...document.querySelectorAll('*')].filter(function(e){"
        "var s=getComputedStyle(e);"
        "return (s.overflowY==='auto'||s.overflowY==='scroll')&&e.scrollHeight>e.clientHeight+100;});"
        "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
        "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
        "var scope=document.querySelector('main,[class*=\"chat-scroll\"],[class*=\"hatch-chat-scroll\"]')||document.body;"
        "var bs=[].slice.call(scope.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]'))"
        ".filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});"
        "var nonEmpty=bs.filter(function(b){return ((b.innerText||'').trim().length)>0;});"
        "var txt=nonEmpty.length?(nonEmpty[nonEmpty.length-1].innerText||'').trim():'';"
        "var stop=!!(document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
        "||document.querySelector('button[aria-label*=\"Stop\" i]')"
        "||document.querySelector('button[aria-label*=\"停止\"]'));"
        "return JSON.stringify({cnt:nonEmpty.length,total:bs.length,txt:txt,stop:stop});})()"
    )

    def _agent_text(self) -> str:
        """最后一个助手气泡的文本（取不到就返回空串）。"""
        try:
            return (self.page.js(self._AGENT_TEXT_JS) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _agent_count(self) -> int:
        try:
            return int(self.page.js(self._AGENT_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _user_count(self) -> int:
        try:
            return int(self.page.js(self._USER_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _poll_chat(self) -> tuple[int, str, bool]:
        try:
            raw = self.page.js(self._POLL_CHAT_JS)
            if raw:
                d = json.loads(raw)
                return int(d.get("cnt") or 0), (d.get("txt") or "").strip(), bool(d.get("stop"))
        except Exception:
            pass
        return 0, "", False

    def chat_stream(self, cookies: dict, prompt: str, expires: dict | None = None,
                    timeout: int | None = None, account_id: str | None = None,
                    stop_event=None):
        """发一条消息，流式 yield 增量文本。"""
        timeout = int(timeout or getattr(self.cfg, "chat_timeout", 300))
        if stop_event is not None and stop_event.is_set():
            return
        self.ensure_page(cookies, expires, account_id=account_id)
        if stop_event is not None and stop_event.is_set():
            return
        self.reset_thread(for_chat=True)
        if stop_event is not None and stop_event.is_set():
            return
        base_agent, base_text, _ = self._poll_chat()
        self._send(prompt)

        t_sent = time.time()
        deadline = t_sent + timeout
        first_token_deadline = min(deadline, t_sent + 40.0)
        sent, last, stable = "", None, 0
        got_first = False

        # 1. 等待助手生成并开始吐字（高频 60ms 采样，捕获到首批增量文字瞬间 yield 出去）
        while time.time() < first_token_deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur or (cnt <= base_agent and cur == base_text):
                if time.time() - t_sent > 14.0:
                    try:
                        tail = self.page.js("document.body.innerText.slice(-500)") or ""
                    except Exception:
                        tail = ""
                    if "Still sending" in tail or "Connecting..." in tail:
                        raise MuseGenerationError("云端 VM 连接超时 (Still sending)")
                continue

            delta = cur[len(sent):] if cur.startswith(sent) else cur
            if delta:
                sent = cur
                yield delta
                last = cur
                got_first = True
                break

        if not got_first:
            raise MuseGenerationError("等待助手首字响应超时")

        # 2. 持续捕获增量文本
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur:
                continue

            if cur != last:
                delta = cur[len(sent):] if cur.startswith(sent) else cur
                if delta:
                    sent = cur
                    yield delta
                last, stable = cur, 0
            else:
                stable += 1
                # Stop 按钮消失说明前端生成彻底结束，连续 3 次（约 0.18s）无新文本即正常退出
                if not has_stop and stable >= 3:
                    return
                # Stop 按钮仍在时绝不过早截断（模型思考、代码块或网络抖动），允许等待至 stable >= 80（约 5s）防卡死
                if has_stop and stable >= 80:
                    return

        raise MuseGenerationError("等待助手回复超时")

    def chat(self, cookies: dict, prompt: str, expires: dict | None = None,
             timeout: int | None = None, account_id: str | None = None) -> str:
        """发一条消息，返回完整回复文本（非流式）。"""
        out = ""
        for chunk in self.chat_stream(cookies, prompt, expires, timeout, account_id=account_id):
            out += chunk
        return out

    def extract_bytes(self, src: str, expect: str = "image", retries: int = 4):
        last = "未知"
        for _ in range(retries):
            raw = self.page.js(self._EXTRACT_JS % (json.dumps(src), json.dumps(expect)),
                               await_promise=True, timeout=600)
            try:
                info = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:  # noqa: BLE001
                info = {"ok": False, "err": f"解析失败 {str(raw)[:150]}"}
            if info.get("ok"):
                return base64.b64decode(info["b64"]), info.get("mime", ""), info.get("url", "")
            last = info.get("err", "未知")
            time.sleep(2)
        raise MuseGenerationError(f"未能取回生成结果: {last}")

    # ---------------- 原图（#62）----------------
    # muse.ai 2026-11-19 起聊天气泡里只画一张约 498px 宽的缩略图（blob:，usage=thumbnail），
    # 原图要等用户点开图片查看器时才经网关取回。图片任务在这里点开查看器、取更大的那张，再关掉。
    # 只对看起来是缩略图的结果做（长边 < 1000）；查看器打不开或没有更大的图就退回缩略图并记日志。
    _OPEN_VIEWER_JS = r"""(function(src){
      var img=[...document.querySelectorAll('img')].find(function(m){return (m.currentSrc||m.src||'')===src;});
      if(!img) return 'no-thumbnail';
      var box=img.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
      var b=img.closest('button,[role=button]');
      if(!b||!box||!box.contains(b)) return 'no-button';
      if(b.disabled||b.getAttribute('aria-disabled')==='true') return 'disabled';
      b.click(); return 'clicked';
    })(%s)"""
    _VIEWER_IMG_JS = r"""(function(src, minW){
      var best=null;
      document.querySelectorAll('img').forEach(function(m){
        var s=m.currentSrc||m.src||'';
        if(!s||s===src||!m.complete||!(m.naturalWidth>minW)) return;
        if(m.closest('[data-testid^="hatch-chat-attachment-presentation-"]')) return;
        var area=m.naturalWidth*m.naturalHeight;
        if(!best||area>best.area) best={src:s,w:m.naturalWidth,h:m.naturalHeight,area:area,
          dialog:!!m.closest('[role=dialog],[aria-modal=true]')};
      });
      return JSON.stringify(best);
    })(%s, %s)"""
    _VIEWER_VIDEO_JS = r"""(function(){
      var best=null;
      document.querySelectorAll('[role=dialog] video,[aria-modal=true] video').forEach(function(v){
        var s=v.currentSrc||v.src||'';
        if(!s) return;
        var w=v.videoWidth||0, h=v.videoHeight||0, area=w*h;
        if(!best||area>best.area||(area===best.area&&(v.readyState||0)>(best.ready||0))){
          best={src:s,w:w,h:h,area:area,ready:v.readyState||0};
        }
      });
      return JSON.stringify(best);
    })()"""
    _CLOSE_VIEWER_JS = (
        "(function(){var t=document.activeElement||document.body;"
        "['keydown','keyup'].forEach(function(k){t.dispatchEvent(new KeyboardEvent(k,"
        "{key:'Escape',code:'Escape',keyCode:27,which:27,bubbles:true,cancelable:true}));});"
        "var d=document.querySelector('[role=dialog],[aria-modal=true]');"
        "if(d){var c=[...d.querySelectorAll('button,[role=button]')].find(function(b){"
        "return /^(?:close|\\u0111\\u00f3ng|\\u5173\\u95ed|\\u95dc\\u9589)$/iu.test((b.getAttribute('aria-label')||'').trim());});"
        "if(c)c.click();}return 1;})()"
    )

    _DIALOG_COUNT_JS = "document.querySelectorAll('[role=dialog],[aria-modal=true]').length"
    _DIALOG_CLOSE_RECT_JS = r"""(function(){
      var d=document.querySelector('[role=dialog],[aria-modal=true]');
      if(!d) return '';
      var c=[...d.querySelectorAll('button,[role=button]')].find(function(b){
        return /^(?:close|\u0111\u00f3ng|\u5173\u95ed|\u95dc\u9589)$/iu.test((b.getAttribute('aria-label')||'').trim());
      });
      if(!c) return '';
      var r=c.getBoundingClientRect();
      if(!(r.width>0&&r.height>0)) return '';
      return JSON.stringify({x:Math.round(r.left+r.width/2),y:Math.round(r.top+r.height/2)});
    })()"""

    def _full_video_src(self, att: dict, timeout: float = 25.0) -> dict | None:
        """{src, w, h} of the dialog <video> behind a poster-only video card, or None."""
        src = att.get("src") or ""
        if not src or att.get("vSrc") or not att.get("videoWrapper"):
            return None
        try:
            opened = self.page.js(self._OPEN_VIEWER_JS % json.dumps(src))
        except Exception as exc:  # noqa: BLE001
            opened = "error: %s" % type(exc).__name__
        if opened != "clicked":
            log.warning("视频卡片未能打开播放器查看器（%s）", opened)
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = self.page.js(self._VIEWER_VIDEO_JS)
                cur = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                cur = None
            if not cur or not cur.get("src"):
                continue
            # Require decoded video dimensions (w>0, h>0) so a transient poster blob
            # (image/webp, videoWidth=0, readyState=0) is never mistaken for the video.
            if (cur.get("w") or 0) > 0 and (cur.get("h") or 0) > 0:
                return cur
        log.warning("视频播放器里未加载出真实视频流")
        return None

    def _full_image_src(self, att: dict, timeout: float = 20.0, *, require_viewer=False) -> dict | None:
        """{src, w, h} of the full-size picture behind a chat thumbnail, or None (keep the thumbnail)."""
        src = att.get("src") or ""
        w, h = int(att.get("w") or 0), int(att.get("h") or 0)
        if not src or not w or (not require_viewer and max(w, h) >= 1000):
            return None
        try:
            opened = self.page.js(self._OPEN_VIEWER_JS % json.dumps(src))
        except Exception as exc:  # noqa: BLE001
            opened = "error: %s" % type(exc).__name__
        if opened != "clicked":
            log.warning("图片只有 %sx%s 缩略图，没能打开查看器取原图（%s），先返回缩略图", w, h, opened)
            return None
        best, stable = None, 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = self.page.js(self._VIEWER_IMG_JS % (json.dumps(src), w))
                cur = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                cur = None
            if not cur or (require_viewer and not cur.get('dialog')):
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
            else:
                best, stable = cur, 0
            if stable >= 2:     # the same larger picture for about a second: fully loaded
                break
        if not best:
            log.warning("查看器里没有出现比 %sx%s 更大的图片，先返回缩略图", w, h)
        return best

    def _close_viewer(self, timeout: float = 3.0) -> bool:
        """Close an open media dialog and wait until it actually unmounts."""
        def open_count() -> int:
            try:
                return int(self.page.js(self._DIALOG_COUNT_JS) or 0)
            except Exception:  # noqa: BLE001
                return 0

        if open_count() == 0:
            return True
        send = getattr(self.page, "send", None)
        if callable(send):
            # Trusted CDP mouse click on the dialog's Close button works even on unfocused tabs.
            try:
                rect_raw = self.page.js(self._DIALOG_CLOSE_RECT_JS)
                if rect_raw:
                    pt = json.loads(rect_raw)
                    for event_type in ("mousePressed", "mouseReleased"):
                        send("Input.dispatchMouseEvent", {
                            "type": event_type, "x": pt["x"], "y": pt["y"],
                            "button": "left", "clickCount": 1,
                        })
            except Exception:  # noqa: BLE001
                pass
            # Also send trusted CDP Escape for dialogs without a Close button.
            if open_count() > 0:
                try:
                    for event_type in ("keyDown", "keyUp"):
                        send("Input.dispatchKeyEvent", {
                            "type": event_type, "key": "Escape", "code": "Escape",
                            "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27,
                        })
                except Exception:  # noqa: BLE001
                    pass
        t0 = time.time()
        deadline = t0 + max(0.2, timeout)
        fallback_tried = False
        while time.time() < deadline:
            if open_count() == 0:
                return True
            if not fallback_tried and (not callable(send) or time.time() - t0 >= 0.6):
                fallback_tried = True
                try:
                    self.page.js(self._CLOSE_VIEWER_JS)
                except Exception:  # noqa: BLE001
                    pass
                if open_count() == 0:
                    return True
            time.sleep(0.15)
        closed = open_count() == 0
        if not closed:
            log.warning("媒体查看器在 %.1fs 内未关闭", timeout)
        return closed

    # ---------------- 下载兜底 ----------------
    def _download_fallback(self, src: str, timeout: int = 180) -> str | None:
        directory = self.download_dir
        before = set(os.listdir(directory))
        # ponytail: fail closed when the selected result has no local download;
        # never click an unrelated/global button that can return the upload.
        clicked = self.page.js("""(function(src){
            var media=[...document.querySelectorAll('img,video')]
                .find(m=>(m.currentSrc||m.src||'')===src);
            var node=media && media.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
            if(!node) return 'none';
            node=node.closest('[class*="group/widget-presentation"]')||node;
            var b=[...node.querySelectorAll('button,[role=button]')]
                .find(x=>/下载|保存|download/i.test(x.getAttribute('aria-label')||''));
            if(!b) return 'none';
            b.click();return 'ok';
        })(%s)""" % json.dumps(src))
        if clicked == "none":
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.5)
            new = [f for f in (set(os.listdir(directory)) - before)
                   if not f.endswith(".crdownload")]
            if new:
                p = os.path.join(directory, max(
                    new, key=lambda f: os.path.getmtime(os.path.join(directory, f))))
                if os.path.getsize(p) > 0:
                    return p
        return None

    def _normalize_image(self, img: str) -> tuple[str, str]:
        """Normalize one reference file (image/video/audio/document) and enforce
        source, MIME, size and video-duration policy."""
        if not img:
            return "", "image/png"
        img = str(img).strip()

        def checked(data: bytes, mime: str, fallback: str = "image/png",
                    name: str = "") -> tuple[str, str]:
            mime = (mime or "").split(";", 1)[0].strip().lower()
            mime = _MIME_ALIASES.get(mime, mime)
            if mime in _GENERIC_MIMES:
                mime = (_sniff_mime(data)
                        or _MIME_ALIASES.get(mimetypes.guess_type(name)[0] or "",
                                             mimetypes.guess_type(name)[0] or "")
                        or "")
            if mime not in REFERENCE_MIME_EXT:
                raise MuseGenerationError(
                    f"参考文件类型不受支持（{mime or 'unknown'}）；"
                    "支持图片、视频(mp4/mov/webm/3gp)、音频(mp3/wav/m4a/ogg/flac/aac/opus)与 PDF/Word")
            if len(data) > MAX_REFERENCE_IMAGE_BYTES:
                raise MuseGenerationError(
                    f"单个参考素材超过 {MAX_REFERENCE_IMAGE_BYTES // _MIB} MiB 限制")
            if mime.startswith("video/"):
                seconds = _webm_duration(data) if mime == "video/webm" else _mp4_duration(data)
                if seconds is None or not math.isfinite(seconds) or seconds <= 0:
                    raise MuseGenerationError("无法确认参考视频时长，请提供带有效时长信息的 MP4/MOV/WebM/3GP 文件")
                if seconds > MAX_REFERENCE_VIDEO_SECONDS:
                    raise MuseGenerationError(
                        f"参考视频时长 {seconds:.0f} 秒，超过 {MAX_REFERENCE_VIDEO_SECONDS} 秒限制")
            return base64.b64encode(data).decode("ascii"), mime

        if img.startswith("data:"):
            head, sep, payload = img.partition(",")
            if not sep:
                raise MuseGenerationError("参考图 Data URL 格式无效")
            mime = head[5:].split(";", 1)[0]
            try:
                data = (base64.b64decode(payload.strip(), validate=True)
                        if ";base64" in head.lower()
                        else urllib.parse.unquote_to_bytes(payload))
            except (binascii.Error, ValueError) as exc:
                raise MuseGenerationError("参考图 Data URL 编码无效") from exc
            return checked(data, mime)

        if img.startswith(("http://", "https://")):
            try:
                req = urllib.request.Request(img, headers={"User-Agent": "Mozilla/5.0"})
                response = (urllib.request.urlopen(req, timeout=20)
                            if self.cfg.ref_image_private_fetch
                            else _open_public_ref_image(img))
                with response as resp:
                    declared = resp.headers.get("Content-Type")
                    mime = resp.headers.get_content_type() if declared else ""
                    data = resp.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                return checked(data, mime, name=urllib.parse.urlsplit(img).path)
            except (RefImageSafetyError, MuseGenerationError):
                raise
            except Exception as exc:
                raise MuseGenerationError(
                    f"下载远程参考图失败: {type(exc).__name__}") from exc

        # Raw Base64 contains no server-side path and remains safe in restricted mode.
        try:
            return checked(base64.b64decode(img, validate=True), "")
        except (binascii.Error, ValueError):
            pass

        if not self.cfg.ref_image_local_files:
            raise RefImageSafetyError(
                "参考图本地路径被拒绝；如确需读取服务器文件，请显式设置 "
                "MUSE2API_REF_IMAGE_LOCAL_FILES=1")
        if os.path.isfile(img):
            try:
                if os.path.getsize(img) > MAX_REFERENCE_IMAGE_BYTES:
                    raise MuseGenerationError(
                        f"单个参考素材超过 {MAX_REFERENCE_IMAGE_BYTES // _MIB} MiB 限制")
                with open(img, "rb") as f:
                    return checked(f.read(MAX_REFERENCE_IMAGE_BYTES + 1),
                                   mimetypes.guess_type(img)[0] or "", name=img)
            except MuseGenerationError:
                raise
            except Exception as exc:
                raise MuseGenerationError(
                    f"读取本地参考图失败: {type(exc).__name__}") from exc
        raise MuseGenerationError("参考图必须是 URL、Data URL、本地图片或有效 Base64")

    # 新版 muse 页面已没有 hatch-composer-placeholder-overlay，也不包 <form>：
    # 输入框所在容器是 textarea 往上第二层，附件的「Remove attachment」按钮在那里。
    # 旧结构（overlay / form）优先，新结构从 textarea 逐级向上找最近的一层。
    _COMPOSER_ROOTS_JS = """
        function __composerRoots(){
            var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
            var legacy = ov ? (ov.closest('form') || ov.parentElement.parentElement.parentElement) : null;
            if (legacy) return [legacy];
            var ta = document.querySelector('textarea');
            if (!ta) return [];
            var form = ta.closest('form');
            if (form) return [form];
            var out = [], el = ta.parentElement;
            for (var i = 0; i < 4 && el && el !== document.body; i++) { out.push(el); el = el.parentElement; }
            return out;
        }
    """

    _ATTACHMENT_BUTTONS_JS = _COMPOSER_ROOTS_JS + """
        function __composerAttachmentButtons(){
            var rx = /remove\\s*attachment|移除附件|删除附件|gỡ\\s*(?:file|tệp)\\s*đính\\s*kèm/iu;
            var bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
            var roots = __composerRoots();
            for (var r of roots) {
                var btns = Array.from(r.querySelectorAll('button[aria-label]')).filter(function(b){
                    return rx.test((b.getAttribute('aria-label') || '').trim()) && !b.closest(bubble);
                });
                if (btns.length) return btns;
            }
            return [];
        }
    """

    _CLEAR_ATTACHMENTS_JS = "(function(){" + _ATTACHMENT_BUTTONS_JS + """
        var btns = __composerAttachmentButtons();
        btns.forEach(function(b){ b.click(); });
        var roots = __composerRoots();
        var bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
        for (var r of roots) {
            var inputs = Array.from(r.querySelectorAll('input[type="file"]')).filter(function(inp){
                return !inp.closest(bubble);
            });
            if (inputs.length) {
                inputs.forEach(function(inp){ inp.value = ''; });
                break;
            }
        }
        return btns.length;
    })()"""

    def _clear_attachments(self):
        """清除聊天输入框里遗留的附件缩略图（仅限 composer 内，兼容中/英/越 UI）。"""
        try:
            self.page.js(self._CLEAR_ATTACHMENTS_JS)
            time.sleep(0.3)
        except Exception:
            pass

    _FILE_INPUT_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
        var roots = __composerRoots();
        for (var r of roots) {
            var hit = inputs.find(function(x){ return r.contains(x); });
            if (hit) return hit;
        }
        return null;
    })()"""

    _ATTACHED_COUNT_JS = "(function(){" + _ATTACHMENT_BUTTONS_JS + """
        return __composerAttachmentButtons().length;
    })()"""

    def _set_input_files(self, paths: list[str]):
        """用 CDP 直接把磁盘文件交给上传控件（大视频不再经 base64 注入页面）。"""
        res = self.page.send("Runtime.evaluate", {
            "expression": self._FILE_INPUT_JS, "returnByValue": False})
        object_id = (res.get("result", {}).get("result", {}) or {}).get("objectId")
        if not object_id:
            raise MuseGenerationError("找不到上传控件，已停止生成")
        self.page.send("DOM.setFileInputFiles",
                       {"files": paths, "objectId": object_id}, timeout=60)

    def _attach_images(self, image_data: list[str]) -> dict | None:
        """逐个附加参考素材（图片/视频/音频/文档），并确认全部进入输入框。

        返回 {"dir": 临时目录, "hashes": 素材 sha256 集合}；调用方在生成结束后
        删除临时目录（Chromium 在发送时才读取文件内容），并用 hashes 防止把
        刚上传的素材当成生成结果交付。
        """
        if len(image_data) > MAX_REFERENCE_IMAGES:
            raise MuseGenerationError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个")
        files = []
        total_bytes = 0
        for index, value in enumerate(image_data):
            if not value:
                continue
            b64, mime = self._normalize_image(value)
            if not b64:
                raise MuseGenerationError(f"第 {index + 1} 个参考素材读取失败，已停止生成")
            try:
                data = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise MuseGenerationError(f"第 {index + 1} 个参考素材编码无效") from exc
            total_bytes += len(data)
            if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
                raise MuseGenerationError(
                    f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // _MIB} MiB 限制")
            files.append((index + 1, data, mime))
        if not files:
            return None

        self._clear_attachments()
        # Snap Chromium cannot read the host's /tmp; profile_dir is shared with it.
        os.makedirs(self.cfg.profile_dir, exist_ok=True)
        upload_dir = tempfile.mkdtemp(prefix="muse2api-refs-", dir=self.cfg.profile_dir)
        hashes = set()
        file_paths = []
        try:
            for index, data, mime in files:
                path = os.path.join(
                    upload_dir, f"reference_{index}{REFERENCE_MIME_EXT.get(mime, '.bin')}")
                with open(path, "wb") as f:
                    f.write(data)
                hashes.add(hashlib.sha256(data).hexdigest())
                file_paths.append(path)
        except Exception as e:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise MuseGenerationError("附加参考素材失败，已停止生成") from e

        try:
            # A remove button proves attachment presence, not upstream processing success.
            # Wait for each file to mount before feeding the next one so rapid consecutive
            # DOM.setFileInputFiles calls do not overwrite React's in-flight upload state (#71).
            deadline = time.monotonic() + max(30.0, 15.0 * len(file_paths))
            attached_count = 0
            for expected, path in enumerate(file_paths, 1):
                try:
                    self._set_input_files([path])
                except MuseGenerationError:
                    raise
                except Exception as e:
                    raise MuseGenerationError("附加参考素材失败，已停止生成") from e
                retry_at = time.monotonic() + 8.0
                retried = False
                while time.monotonic() < deadline:
                    attached_count = int(self.page.js(self._ATTACHED_COUNT_JS) or 0)
                    if attached_count >= expected:
                        break
                    if not retried and time.monotonic() >= retry_at:
                        retried = True
                        try:
                            self._set_input_files([path])
                        except MuseGenerationError:
                            raise
                        except Exception as e:
                            raise MuseGenerationError("附加参考素材失败，已停止生成") from e
                    time.sleep(0.3)
                else:
                    raise MuseGenerationError(
                        f"参考素材上传未确认（{attached_count}/{len(file_paths)}），已停止生成")
                if expected < len(file_paths):
                    time.sleep(0.25)
            time.sleep(0.5)
            return {"dir": upload_dir, "hashes": hashes}
        except Exception:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise

    def _attach_image(self, image_data: str):
        """Backward-compatible single-reference wrapper."""
        self._attach_images([image_data])
    @staticmethod
    def _safe_id(raw: str | None) -> str:
        val = str(raw or "").strip()
        if not val:
            return "-"
        if "@" in val or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", val):
            return "h_" + hashlib.sha256(val.encode("utf-8")).hexdigest()[:12]
        return val

    # ---------------- 主流程 ----------------
    def generate(self, cookies: dict, prompt: str, expect: str = "image",
                 timeout: int = 240, expires: dict | None = None, account_id: str | None = None,
                 on_progress=None, reference_image: str | None = None,
                 reference_images: list[str] | None = None,
                 stop_event=None, on_send=None, strict_image=False) -> dict:
        t_start = time.monotonic()
        deadline = t_start + timeout
        upload = None
        local = self._ensure_local()
        local.image_stage = 'ENSURE_PAGE'
        stages = {"page_ms": None, "attach_ms": None, "send_ms": None, "wait_ms": None, "extract_ms": None}
        local.stage_ms = stages
        outcome = "ok"
        try:
            self.ensure_page(cookies, expires, account_id=account_id)
            local.image_stage = 'RESET_THREAD'
            self.reset_thread(for_chat=False)
            self._scroll_bottom()
            t_page = time.monotonic()
            stages["page_ms"] = round((t_page - t_start) * 1000)
            refs = list(reference_images or ([] if not reference_image else [reference_image]))
            local.image_stage = 'ATTACH_REFERENCES'
            upload = self._attach_images(refs) if refs else None
            if not refs:
                self._clear_attachments()
            local.image_stage = 'VERIFY_REFERENCES'
            if strict_image and (not upload or int(self.page.js(self._ATTACHED_COUNT_JS) or 0) != len(refs)):
                raise MuseGenerationError('Reference count not confirmed')
            t_attach = time.monotonic()
            stages["attach_ms"] = round((t_attach - t_page) * 1000)
            return self._generate_attached(prompt, expect, deadline, on_progress,
                                           stop_event, (upload or {}).get("hashes") or set(),
                                           on_send=on_send, strict_image=strict_image)
        except Exception as exc:
            outcome = f"err:{type(exc).__name__}"
            if strict_image and self.page:
                try:
                    from composer_diagnostics import capture
                    capture(self.page, self.cfg.data_dir, cookies, account_id, local.image_stage)
                except Exception:
                    log.warning('Image failure evidence unavailable; credentials omitted')
            raise
        finally:
            if upload:
                shutil.rmtree(upload["dir"], ignore_errors=True)
            log.info(
                "muse_stage_timing task=%s account_id=%s kind=%s outcome=%s stage=%s "
                "page_ms=%s attach_ms=%s send_ms=%s wait_ms=%s extract_ms=%s total_ms=%d",
                self._safe_id(getattr(local, "task_id", None)),
                self._safe_id(account_id),
                self._safe_id(expect),
                outcome,
                getattr(local, "image_stage", "-"),
                stages["page_ms"],
                stages["attach_ms"],
                stages["send_ms"],
                stages["wait_ms"],
                stages["extract_ms"],
                round((time.monotonic() - t_start) * 1000),
            )

    def _generate_attached(self, prompt: str, expect: str, deadline: float,
                           on_progress, stop_event, upload_hashes: set, on_send=None, strict_image=False) -> dict:
        local = self._ensure_local()
        stages = getattr(local, "stage_ms", None)
        t_pre_send = time.monotonic()
        local.image_stage = 'RESULT_BASELINE'
        atts_before = self.attachments()
        baseline_sources = {a.get(k) for a in atts_before for k in ("src", "vSrc", "iSrc") if a.get(k)}
        base = atts_before[-1] if atts_before else {}
        baseline_src = base.get("src") or ""
        base_agent_cnt = self._agent_count()
        baseline_banner = ""
        if expect == "video":
            try:
                baseline_banner = self.page.js(self._LIMIT_ALERTS_JS) or ""
            except Exception:
                pass
        if time.monotonic() >= deadline:
            raise MuseGenerationError("任务准备超时，已停止发送")
        if strict_image and on_send is None:
            raise MuseGenerationError('Missing durable send receipt')
        if on_send is not None and not strict_image:
            # Reported before typing/clicking: from here a failure may already
            # have reached Muse, so callers must not treat it as "never sent".
            on_send()
        local.image_stage = 'SEND_PROMPT'
        send_result = self._send(prompt, one_send=on_send) if strict_image else self._send(prompt)
        if send_result not in ("clicked", "enter-sent"):
            raise MuseGenerationError("提示词发送未确认，已停止生成")
        t_sent = time.monotonic()
        if isinstance(stages, dict):
            stages["send_ms"] = round((t_sent - t_pre_send) * 1000)
        local.image_stage = 'WAIT_RESULT'
        os.makedirs(self.cfg.media_dir, exist_ok=True)
        # 页面若把刚上传的素材渲染成"结果"，按哈希识别出来并继续等待真正的成品
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("任务已取消")
            options = {'one_send': True} if strict_image else {}
            if expect == "video":
                options['baseline_banner'] = baseline_banner
            try:
                att = self._wait_attachment(
                    baseline_src, max(0, deadline - time.monotonic()), expect, on_progress=on_progress,
                    base_agent_cnt=base_agent_cnt, base_att_cnt=len(atts_before),
                    stop_event=stop_event, baseline_sources=baseline_sources, **options
                )
            finally:
                if isinstance(stages, dict):
                    stages["wait_ms"] = round((time.monotonic() - t_sent) * 1000)
            t_seen = time.monotonic()
            if not att:
                if not strict_image:
                    self._debug_dump("no-attachment")
                raise MuseGenerationError("等待生成超时，未出现新的生成结果")
            local.image_stage = 'EXTRACT_RESULT'

            data = mime = url = None
            selected_src = (att.get("vSrc") if expect == "video" else None) or att.get("src") or ""
            out_w, out_h = att.get("w"), att.get("h")
            if expect == "video" and not att.get("vSrc") and att.get("videoWrapper"):
                vid = self._full_video_src(att, timeout=min(30, max(5, deadline - time.monotonic())))
                if vid:
                    try:
                        data, mime, url = self.extract_bytes(vid["src"], expect="video")
                        if vid.get("w") and vid.get("h"):
                            out_w, out_h = vid["w"], vid["h"]
                    except Exception:  # noqa: BLE001
                        data = mime = url = None
                        self._debug_dump("extract-fail")
                    finally:
                        self._close_viewer()
                else:
                    self._close_viewer()
                if not data:
                    if time.monotonic() + 2 < deadline:
                        time.sleep(2)
                        continue
                    raise MuseGenerationError("视频查看器未加载出可下载的视频")
            else:
                full = (self._full_image_src(att, timeout=min(20, max(0, deadline - time.monotonic())), require_viewer=True)
                        if strict_image else self._full_image_src(att) if expect == 'image' else None)
                if full:
                    try:
                        data, mime, url = self.extract_bytes(full["src"], expect=expect)
                        out_w, out_h = full["w"], full["h"]
                        log.info("取到原图 %sx%s（聊天里的缩略图 %sx%s）", full["w"], full["h"], att.get("w"), att.get("h"))
                    except Exception:  # noqa: BLE001
                        data = mime = url = None
                        if not strict_image:
                            log.warning("原图读取失败，改用缩略图")
                    self._close_viewer()
            if strict_image and not data:
                path = self._download_fallback(selected_src, timeout=min(45, max(1, deadline - time.monotonic())))
                if not path:
                    raise MuseGenerationError('Original image unavailable')
                with open(path, 'rb') as downloaded:
                    data = downloaded.read(20 * 1024 * 1024 + 1)
                source_format = _sniff_mime(data)
                if source_format not in ('image/png', 'image/jpeg', 'image/webp'):
                    raise MuseGenerationError('Invalid original image download')
                mime, url = source_format, ''
            try:
                if not data:
                    if strict_image:
                        raise MuseGenerationError('Original image unavailable')
                    data, mime, url = self.extract_bytes(selected_src, expect=expect)
            except Exception:  # noqa: BLE001
                if strict_image:
                    raise
                self._debug_dump("extract-fail")

            if data and hashlib.sha256(data).hexdigest() in upload_hashes:
                log.warning("Ignoring an attachment that matches an input reference")
                baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc") if att.get(k)}
                time.sleep(0.1)
                continue

            if data:
                ext = self._pick_ext(mime, url, expect)
                name = f"{uuid.uuid4().hex}{ext}"
                dst = os.path.join(self.cfg.media_dir, name)
                with open(dst, "wb") as f:
                    f.write(data)
                kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
                if expect == "video" and kind != "video":
                    raise MuseGenerationError(f"期望生成视频，但提取成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
                if isinstance(stages, dict):
                    stages["extract_ms"] = round((time.monotonic() - t_seen) * 1000)
                return {"path": dst, "filename": name, "size": len(data), "ext": ext, "mime": mime,
                        "kind": kind,
                        "via": "blob", "attachment": att.get("tid"),
                        "w": out_w, "h": out_h}

            path = self._download_fallback(selected_src)
            if not path:
                raise MuseGenerationError("已生成但未能取回文件")
            with open(path, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            if digest in upload_hashes:
                os.remove(path)
                log.warning("下载到的文件是本次上传的参考素材，忽略并继续等待")
                baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc") if att.get(k)}
                time.sleep(0.1)
                continue
            ext = os.path.splitext(path)[1].lower() or ".bin"
            name = f"{uuid.uuid4().hex}{ext}"
            dst = os.path.join(self.cfg.media_dir, name)
            shutil.move(path, dst)
            kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
            if expect == "video" and kind != "video":
                raise MuseGenerationError(f"期望生成视频，但下载成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
            if isinstance(stages, dict):
                stages["extract_ms"] = round((time.monotonic() - t_seen) * 1000)
            return {"path": dst, "filename": name, "size": os.path.getsize(dst), "ext": ext, "mime": "",
                    "kind": kind,
                    "via": "download", "attachment": att.get("tid"),
                    "w": att.get("w"), "h": att.get("h")}
        raise MuseGenerationError("页面只返回了本次上传的参考素材，未出现新的生成结果")

    @staticmethod
    def _pick_ext(mime: str, url: str, expect: str) -> str:
        m = (mime or "").lower()
        for key, ext in (("mp4", ".mp4"), ("webm", ".webm"), ("png", ".png"),
                         ("jpeg", ".jpg"), ("jpg", ".jpg"), ("webp", ".webp"),
                         ("gif", ".gif")):
            if key in m:
                return ext
        for e in (".mp4", ".webm", ".png", ".jpg", ".webp"):
            if e in (url or "").lower():
                return e
        return ".mp4" if expect == "video" else ".png"

    def _debug_dump(self, tag: str):
        try:
            info = self.page.js(
                "JSON.stringify({atts:[...document.querySelectorAll('" + ATT_SEL + "')]"
                ".map(function(a){var m=a.querySelector('img,video');return {"
                "tid:a.getAttribute('data-testid'),"
                "src:m?(m.currentSrc||m.src||'').slice(0,60):''};}),"
                "buttons:[...document.querySelectorAll('button,[role=button]')]"
                ".filter(b=>b.offsetParent!==null)"
                ".map(b=>b.getAttribute('aria-label')||b.innerText.trim().slice(0,20))"
                ".filter(Boolean).slice(-40),"
                "tail:document.body.innerText.slice(-500)})")
            with open(os.path.join(self.cfg.data_dir, f"debug-{tag}.json"), "w",
                      encoding="utf-8") as f:
                f.write(str(info))
        except Exception:  # noqa: BLE001
            pass
