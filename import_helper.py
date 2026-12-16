"""Sequential Muse account import helper reusing tools/get_muse_cookie.py.

Opens an isolated Chrome window (--user-data-dir + ephemeral CDP port) per account
for manual login, detects session cookies via CDP, checks One-Tap readiness,
imports directly into Store without writing or logging credentials, closes Chrome,
and advances sequentially to the next account.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from store import ESSENTIAL_COOKIES, ONE_TAP_COOKIE, _is_pos, clean_auth_cookies

# Reuse tools/get_muse_cookie.py directly instead of rebuilding CDP/Chrome logic.
_TOOLS_DIR = str(Path(__file__).resolve().parent / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import get_muse_cookie as gmc  # noqa: E402

log = logging.getLogger("muse2api.import_helper")

_EMAIL_RE = re.compile(r"^[^\s@|]+@[^\s@|]+\.[^\s@|]+$")
ONE_TAP_GRACE_SEC = 5.0
DEFAULT_TIMEOUT_SEC = 300
AUTOFILL_VERIFY_SEC = 2.5
AUTOFILL_MAX_ATTEMPTS = 2


def normalize_email(raw: str) -> str:
    return (raw or "").strip().lower()


def sanitize_mailbox_url(raw: str) -> str:
    """Accept only explicit http(s) mailbox URLs; reject file/javascript/chrome schemes."""
    url = (raw or "").strip()
    if not url or any(ch.isspace() for ch in url):
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return url


def _extract_mailbox_from_parts(parts: list[str]) -> str:
    if len(parts) >= 4:
        return sanitize_mailbox_url("|".join(parts[3:]))
    if len(parts) >= 2:
        cand = parts[-1].strip()
        if cand.lower().startswith(("http://", "https://")):
            return sanitize_mailbox_url(cand)
    return ""


def parse_account_lines(text: str, *, include_mailbox: bool = False) -> list[dict]:
    """Parse pasted text or TXT content in `mail|pass|2fa|link` format.

    Security invariant: password and 2FA secret segments are always immediately
    discarded here. `mailbox_url` is retained only when `include_mailbox=True`
    (after explicit user confirmation) and is never logged.
    """
    out: list[dict] = []
    for raw_line in (text or "").lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("|")
        first_field = parts[0].strip()
        norm = normalize_email(first_field)
        if not norm or not _EMAIL_RE.match(norm):
            # Never echo the full raw line back in error messages (it may contain pass/2fa).
            out.append({
                "email": first_field[:80] if "@" in first_field else "(dòng không hợp lệ)",
                "norm": "",
                "mailbox_url": "",
                "valid": False,
                "error": "Email không hợp lệ (cần dạng mail|pass|2fa|link)",
            })
            continue
        mailbox = _extract_mailbox_from_parts(parts) if include_mailbox else ""
        out.append({"email": first_field, "norm": norm, "mailbox_url": mailbox, "valid": True, "error": ""})
    return out


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _resolve_chrome(cfg) -> str | None:
    cand = getattr(cfg, "chromium_path", "") or os.environ.get("MUSE2API_CHROMIUM", "")
    if cand and os.path.isfile(cand):
        return cand
    return gmc.find_chrome()


def _close_browser(proc: subprocess.Popen | None, ws, profile_dir: str | None):
    if ws is not None:
        try:
            ws.call("Browser.close", {}, timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
    if proc is not None:
        try:
            proc.wait(timeout=4.0)
        except Exception:  # noqa: BLE001
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
    if profile_dir:
        for _ in range(5):
            shutil.rmtree(profile_dir, ignore_errors=True)
            if not os.path.exists(profile_dir):
                break
            time.sleep(0.3)


def _check_one_tap_ready(cookies: dict, cookies_exp: dict, now: float | None = None) -> bool:
    if not cookies.get(ONE_TAP_COOKIE):
        return False
    now_ts = int(time.time() if now is None else now)
    exp = cookies_exp.get(ONE_TAP_COOKIE)
    return not _is_pos(exp) or int(exp) > now_ts


_FIND_EMAIL_INPUT_JS = """
  const isVisible = el => !!(el && !el.disabled && !el.readOnly && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const cands = [...document.querySelectorAll('input')].filter(el => {
    if (!isVisible(el)) return false;
    const t = (el.type || 'text').toLowerCase();
    if (t !== 'text' && t !== 'email') return false;
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    if (ac.includes('one-time-code') || ac.includes('password')) return false;
    const hint = `${ac} ${el.name || ''} ${el.id || ''} ${el.placeholder || ''} ${el.getAttribute('aria-label') || ''}`.toLowerCase();
    return t === 'email' || ac.includes('username') || /email|e-mail|邮箱|di động|mobile/.test(hint);
  });
  const el = cands[0] || null;
"""


def _try_autofill_muse_email(port: int, email: str, *, mode: str = "fill") -> str:
    """Hydration-safe autofill and post-fill verification for muse.ai's email input.

    - Waits for document.readyState === 'complete', React hydration (__react* keys),
      and DOM node stability (~0.8s) before inserting so React hydration never wipes it.
    - Uses CDP Input.insertText (real browser text event) with JS setter fallback.
    - Tracks real user keydown/beforeinput/paste so user typing/edits are never overwritten.
    - Never clicks Continue/submit and never touches password or OTP fields.
    """
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2.0) as r:
            tabs = json.load(r)
    except Exception:  # noqa: BLE001
        return "cdp_unavailable"

    target = next(
        (t for t in tabs if t.get("type") == "page"
         and "muse.ai" in (urlsplit(t.get("url") or "").hostname or "").lower()
         and t.get("webSocketDebuggerUrl")),
        None,
    )
    if not target:
        return "no_muse_tab"

    page_ws = None
    try:
        page_ws = gmc.WS(target["webSocketDebuggerUrl"], timeout=5.0)

        def _eval(js: str):
            res = page_ws.call("Runtime.evaluate", {"expression": js, "returnByValue": True}, timeout=5.0)
            return (res.get("result") or {}).get("value")

        if mode == "verify":
            ver_js = f"""(() => {{
              if (!location.hostname.endsWith('muse.ai')) return 'other_host';
              if (window.__museImportUserTouched) return 'user_touched';
              {_FIND_EMAIL_INPUT_JS}
              if (!el) return 'verified';
              const cur = (el.value || '').trim();
              if (!cur) return 'wiped';
              return (cur === {json.dumps(email)}) ? 'verified' : 'user_edited';
            }})()"""
            return str(_eval(ver_js) or "")

        prep_js = f"""(() => {{
          if (!location.hostname.endsWith('muse.ai')) return 'other_host';
          if (!window.__museImportGuardInstalled) {{
            window.__museImportGuardInstalled = true;
            window.__museImportUserTouched = false;
            window.__museImportInserting = false;
            const markUser = (ev) => {{
              if (!window.__museImportInserting && ev && ev.isTrusted) {{
                window.__museImportUserTouched = true;
              }}
            }};
            document.addEventListener('keydown', markUser, true);
            document.addEventListener('beforeinput', markUser, true);
            document.addEventListener('paste', markUser, true);
          }}
          if (window.__museImportUserTouched) return 'user_touched';
          if (document.readyState !== 'complete') return 'waiting_load';
          {_FIND_EMAIL_INPUT_JS}
          if (!el) return 'not_found';
          if ((el.value || '').trim()) return 'already_filled';
          const now = Date.now();
          const reactKeys = Object.keys(el).filter(k => k.startsWith('__react')).length;
          if (window.__museImportEl !== el) {{
            window.__museImportEl = el;
            window.__museImportSeenAt = now;
            window.__museImportReadyAt = reactKeys > 0 ? now : 0;
            return 'waiting_hydration';
          }}
          if (reactKeys > 0 && !window.__museImportReadyAt) {{
            window.__museImportReadyAt = now;
            return 'waiting_hydration';
          }}
          const hydratedStable = reactKeys > 0 && (now - window.__museImportReadyAt) >= 800;
          const fallbackStable = reactKeys === 0 && (now - window.__museImportSeenAt) >= 2000;
          if (!hydratedStable && !fallbackStable) return 'waiting_hydration';
          window.__museImportInserting = true;
          el.focus();
          el.click();
          return (document.activeElement === el) ? 'ready_focused' : 'ready_unfocused';
        }})()"""

        prep = str(_eval(prep_js) or "")
        if prep not in ("ready_focused", "ready_unfocused"):
            return prep

        try:
            if prep == "ready_focused":
                page_ws.call("Input.insertText", {"text": email}, timeout=5.0)

            finish_js = f"""(() => {{
              try {{
                {_FIND_EMAIL_INPUT_JS}
                if (!el) return 'not_found';
                const target = {json.dumps(email)};
                if ((el.value || '').trim() !== target) {{
                  if ((el.value || '').trim()) return 'already_filled';
                  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
                  if (setter) setter.call(el, target);
                  else el.value = target;
                  el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                  el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                }}
                return ((el.value || '').trim() === target) ? 'filled' : 'not_filled';
              }} finally {{
                window.__museImportInserting = false;
              }}
            }})()"""
            return str(_eval(finish_js) or "")
        except Exception:  # noqa: BLE001
            try:
                _eval("window.__museImportInserting = false;")
            except Exception:  # noqa: BLE001
                pass
            return "eval_error"
    except Exception:  # noqa: BLE001
        return "eval_error"
    finally:
        if page_ws is not None:
            page_ws.close()


def run_isolated_chrome_login(
    email: str,
    cfg,
    timeout: int,
    should_abort: Callable[[], str | None],
    on_capturing: Callable[[], None],
    mailbox_url: str = "",
) -> tuple[dict[str, str], dict[str, int]]:
    """Launch one isolated Chrome window for manual login and return (cookies, expires).

    - Opens Tab 1 on muse.ai and autofills the email into Muse's login field (never submits).
    - If a user-confirmed mailbox_url is supplied, opens Tab 2 in the background via CDP
      (never placing the URL on the OS process command line).
    - User retrieves and enters OTP manually.
    """
    chrome = _resolve_chrome(cfg)
    if not chrome:
        raise RuntimeError("Không tìm thấy trình duyệt Chrome/Edge/Chromium trên máy.")

    port = _pick_free_port()
    profile_dir = tempfile.mkdtemp(prefix="muse-import-profile-")
    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        gmc.SITE,
    ]
    if sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0:
        cmd.insert(-2, "--no-sandbox")

    proc: subprocess.Popen | None = None
    ws = None
    safe_mailbox = sanitize_mailbox_url(mailbox_url)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = gmc.wait_cdp(port, timeout=30.0)
        ws = gmc.WS(ws_url, timeout=15.0)

        if safe_mailbox:
            try:
                ws.call("Target.createTarget", {"url": safe_mailbox, "background": True}, timeout=10.0)
            except Exception:  # noqa: BLE001
                pass

        started_at = time.time()
        deadline = started_at + max(30, int(timeout or DEFAULT_TIMEOUT_SEC))
        sess_seen_at: float | None = None
        autofill_done = False
        autofill_filled_at: float | None = None
        autofill_attempts = 0
        last_got: dict[str, dict] = {}

        while time.time() < deadline:
            abort_reason = should_abort()
            if abort_reason:
                raise _ControlAbort(abort_reason)
            if proc.poll() is not None:
                raise RuntimeError("Cửa sổ Chrome đã đóng trước khi hoàn tất đăng nhập.")

            now_t = time.time()
            if not autofill_done and sess_seen_at is None and (now_t - started_at) <= 45.0:
                if autofill_filled_at is None:
                    fill_state = _try_autofill_muse_email(port, email)
                    if fill_state == "filled":
                        autofill_attempts += 1
                        autofill_filled_at = now_t
                    elif fill_state in ("already_filled", "user_touched"):
                        autofill_done = True
                elif (now_t - autofill_filled_at) >= AUTOFILL_VERIFY_SEC:
                    ver_state = _try_autofill_muse_email(port, email, mode="verify")
                    if ver_state == "wiped" and autofill_attempts < AUTOFILL_MAX_ATTEMPTS:
                        autofill_filled_at = None
                    else:
                        autofill_done = True

            try:
                got = gmc.read_cookies(ws)
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    raise RuntimeError("Cửa sổ Chrome đã đóng trước khi hoàn tất đăng nhập.")
                time.sleep(0.5)
                continue

            if all(got.get(k, {}).get("value") for k in ESSENTIAL_COOKIES):
                last_got = got
                if sess_seen_at is None:
                    sess_seen_at = time.time()
                    on_capturing()
                # Wait briefly so __Host-hatch_one_tap & hatch_vml finish setting after redirect.
                has_one_tap = bool(got.get(ONE_TAP_COOKIE, {}).get("value"))
                has_vml = bool(got.get("hatch_vml", {}).get("value"))
                if (has_one_tap and has_vml) or (time.time() - sess_seen_at >= ONE_TAP_GRACE_SEC):
                    cookies = {k: v["value"] for k, v in last_got.items() if v.get("value")}
                    expires = {k: int(v["expires"]) for k, v in last_got.items() if _is_pos(v.get("expires"))}
                    return cookies, expires
                time.sleep(0.5)
                continue

            # Sleep in short slices so Pause/Skip responds immediately.
            for _ in range(4):
                abort_reason = should_abort()
                if abort_reason:
                    raise _ControlAbort(abort_reason)
                if proc.poll() is not None:
                    raise RuntimeError("Cửa sổ Chrome đã đóng trước khi hoàn tất đăng nhập.")
                time.sleep(0.25)

        raise RuntimeError(f"Hết thời gian chờ đăng nhập ({timeout}s).")
    finally:
        _close_browser(proc, ws, profile_dir)


class _ControlAbort(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class ImportItem:
    index: int
    email: str
    norm: str
    status: str = "pending"  # pending | active | importing | imported | skipped_duplicate | skipped | failed | invalid
    message: str = ""
    account_id: str | None = None
    one_tap_ready: bool | None = None
    cookie_count: int = 0
    mailbox_url: str = ""  # Runtime-only (never serialized or logged)

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "email": self.email,
            "status": self.status,
            "message": self.message,
            "account_id": self.account_id,
            "one_tap_ready": self.one_tap_ready,
            "cookie_count": self.cookie_count,
            "has_mailbox": bool(self.mailbox_url),
        }


class ImportHelperManager:
    """Thread-safe sequential batch account importer for Muse Gateway."""

    def __init__(self, store, cfg, *, runner=None):
        self.store = store
        self.cfg = cfg
        self._runner = runner or run_isolated_chrome_login
        self._lock = threading.RLock()
        self._state = "idle"  # idle | running | paused | completed
        self._items: list[ImportItem] = []
        self._current_index: int | None = None
        self._timeout = DEFAULT_TIMEOUT_SEC
        self._abort_reason: str | None = None
        self._worker: threading.Thread | None = None
        self._started_at: int | None = None

    def _existing_norms(self) -> set[str]:
        return {
            normalize_email(a.get("label") or "")
            for a in self.store.list_accounts()
            if (a.get("label") or "").strip()
        }

    def start(self, *, text: str = "", items: list[str] | None = None,
              entries: list[dict] | None = None, open_mailbox: bool = False,
              timeout: int = DEFAULT_TIMEOUT_SEC) -> dict:
        if entries:
            parsed = []
            for e in entries:
                raw_email = (e.get("email") or "").strip()
                norm = normalize_email(raw_email)
                if not norm or not _EMAIL_RE.match(norm):
                    parsed.append({
                        "email": raw_email[:80] if "@" in raw_email else "(dòng không hợp lệ)",
                        "norm": "",
                        "mailbox_url": "",
                        "valid": False,
                        "error": "Email không hợp lệ (cần dạng mail|pass|2fa|link)",
                    })
                else:
                    parsed.append({
                        "email": raw_email,
                        "norm": norm,
                        "mailbox_url": sanitize_mailbox_url(e.get("mailbox_url") or ""),
                        "valid": True,
                        "error": "",
                    })
        else:
            raw_text = text if text else "\n".join(items or [])
            parsed = parse_account_lines(raw_text, include_mailbox=bool(open_mailbox))
        if not parsed:
            raise ValueError("Danh sách trống; hãy dán danh sách hoặc tải file TXT.")

        with self._lock:
            if self._state == "running" and self._worker and self._worker.is_alive():
                raise RuntimeError("Đang có phiên nhập tài khoản chạy; hãy tạm dừng hoặc xóa trước.")

            existing = self._existing_norms()
            seen_batch: set[str] = set()
            built: list[ImportItem] = []
            for idx, entry in enumerate(parsed):
                if not entry["valid"]:
                    built.append(ImportItem(idx, entry["email"], "", "invalid", entry["error"]))
                    continue
                norm = entry["norm"]
                if norm in existing:
                    built.append(ImportItem(idx, entry["email"], norm, "skipped_duplicate", "Đã tồn tại trong pool"))
                    continue
                if norm in seen_batch:
                    built.append(ImportItem(idx, entry["email"], norm, "skipped_duplicate", "Trùng trong danh sách nhập"))
                    continue
                seen_batch.add(norm)
                built.append(ImportItem(
                    idx, entry["email"], norm, "pending", "Chờ mở Chrome",
                    mailbox_url=entry.get("mailbox_url") or "",
                ))

            self._items = built
            self._timeout = max(30, min(1800, int(timeout or DEFAULT_TIMEOUT_SEC)))
            self._current_index = None
            self._abort_reason = None
            self._started_at = int(time.time())

            if any(it.status == "pending" for it in self._items):
                self._state = "running"
                self._spawn_worker_locked()
            else:
                self._state = "completed"
            return self.status()

    def pause(self) -> dict:
        with self._lock:
            if self._state == "running":
                self._state = "paused"
                self._abort_reason = "pause"
            return self.status()

    def resume(self) -> dict:
        with self._lock:
            if self._state != "paused":
                return self.status()
            if self._worker and self._worker.is_alive():
                # Wait briefly for prior abort cleanup outside lock? No, spawn cleanly after short join.
                worker = self._worker
            else:
                worker = None
        if worker:
            worker.join(timeout=8.0)
        with self._lock:
            if self._state != "paused":
                return self.status()
            if not any(it.status == "pending" for it in self._items):
                self._state = "completed"
                return self.status()
            self._abort_reason = None
            self._state = "running"
            self._spawn_worker_locked()
            return self.status()

    def skip(self, index: int | None = None) -> dict:
        with self._lock:
            target_idx = self._current_index if index is None else index
            if target_idx is None or not (0 <= target_idx < len(self._items)):
                return self.status()
            item = self._items[target_idx]
            if target_idx == self._current_index and item.status in ("active", "importing"):
                self._abort_reason = "skip"
            elif item.status in ("pending", "failed"):
                item.status = "skipped"
                item.message = "Người dùng bỏ qua"
                if self._state == "paused" and not any(it.status == "pending" for it in self._items):
                    self._state = "completed"
            return self.status()

    def retry(self, index: int | None = None) -> dict:
        with self._lock:
            existing = self._existing_norms()
            targets = (
                [self._items[index]] if index is not None and 0 <= index < len(self._items)
                else [it for it in self._items if it.status == "failed"]
            )
            requeued = 0
            for item in targets:
                if item.status not in ("failed", "skipped"):
                    continue
                if item.norm in existing:
                    item.status = "skipped_duplicate"
                    item.message = "Đã tồn tại trong pool"
                    continue
                item.status = "pending"
                item.message = "Chờ thử lại"
                item.account_id = None
                item.one_tap_ready = None
                item.cookie_count = 0
                requeued += 1

            if requeued and self._state in ("completed", "paused", "idle"):
                if self._state != "paused":
                    self._abort_reason = None
                    self._state = "running"
                    if not (self._worker and self._worker.is_alive()):
                        self._spawn_worker_locked()
            return self.status()

    def clear(self) -> dict:
        worker = None
        with self._lock:
            self._abort_reason = "clear"
            worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=8.0)
        with self._lock:
            self._items = []
            self._current_index = None
            self._state = "idle"
            self._abort_reason = None
            self._started_at = None
            return self.status()

    def shutdown(self):
        with self._lock:
            self._abort_reason = "shutdown"
            if self._state == "running":
                self._state = "paused"
            worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=6.0)

    def _spawn_worker_locked(self):
        t = threading.Thread(target=self._run_loop, name="muse-import-helper", daemon=True)
        self._worker = t
        t.start()

    def _run_loop(self):
        while True:
            with self._lock:
                if self._state != "running" or self._abort_reason in ("pause", "clear", "shutdown"):
                    self._current_index = None
                    return
                nxt = next((it for it in self._items if it.status == "pending"), None)
                if nxt is None:
                    self._current_index = None
                    self._state = "completed"
                    return
                # Re-check duplicate right before launching Chrome.
                if nxt.norm in self._existing_norms():
                    nxt.status = "skipped_duplicate"
                    nxt.message = "Đã tồn tại trong pool"
                    continue
                nxt.status = "active"
                nxt.message = (
                    "Đang mở Chrome cách ly (đã điền email + mở sẵn tab hộp thư) — vui lòng lấy & nhập OTP thủ công"
                    if nxt.mailbox_url
                    else "Đang mở Chrome cách ly (tự điền email) — vui lòng đăng nhập muse.ai thủ công"
                )
                self._current_index = nxt.index
                self._abort_reason = None
                email = nxt.email
                norm = nxt.norm
                mailbox_url = nxt.mailbox_url
                timeout = self._timeout

            def _should_abort() -> str | None:
                with self._lock:
                    return self._abort_reason

            def _on_capturing():
                with self._lock:
                    if self._current_index == nxt.index and nxt.status == "active":
                        nxt.status = "importing"
                        nxt.message = "Đã thấy phiên đăng nhập — đang kiểm tra One-Tap & lưu vào pool…"

            try:
                if mailbox_url:
                    raw_cookies, raw_expires = self._runner(
                        email, self.cfg, timeout, _should_abort, _on_capturing, mailbox_url=mailbox_url,
                    )
                else:
                    raw_cookies, raw_expires = self._runner(
                        email, self.cfg, timeout, _should_abort, _on_capturing,
                    )
                clean_ck, clean_ce = clean_auth_cookies(raw_cookies, raw_expires)
                if not all(clean_ck.get(k) for k in ESSENTIAL_COOKIES):
                    raise RuntimeError("Thiếu cookie cốt lõi hatch_sess sau khi đăng nhập.")

                with self._lock:
                    if norm in self._existing_norms():
                        nxt.status = "skipped_duplicate"
                        nxt.message = "Đã tồn tại trong pool"
                        nxt.mailbox_url = ""
                        self._current_index = None
                        continue

                one_tap_ready = _check_one_tap_ready(clean_ck, clean_ce)
                acc = self.store.add_account(clean_ck, label=email, cookies_exp=clean_ce)
                note = (
                    "Đã nhập qua Trợ lý nhập hàng loạt (One-Tap sẵn sàng)"
                    if one_tap_ready
                    else "Đã nhập qua Trợ lý nhập hàng loạt (chưa có One-Tap)"
                )
                self.store.update_account(acc["id"], note=note)
                log.info("Imported account %s via import helper (one_tap_ready=%s, cookies=%d)",
                         acc["id"], one_tap_ready, len(clean_ck))

                with self._lock:
                    nxt.status = "imported"
                    nxt.account_id = acc["id"]
                    nxt.one_tap_ready = one_tap_ready
                    nxt.cookie_count = len(clean_ck)
                    nxt.mailbox_url = ""
                    nxt.message = "Đã nhập · One-Tap sẵn sàng" if one_tap_ready else "Đã nhập · Chưa có One-Tap"
                    self._current_index = None
            except _ControlAbort as ab:
                with self._lock:
                    if ab.reason == "skip":
                        nxt.status = "skipped"
                        nxt.message = "Người dùng bỏ qua"
                        nxt.mailbox_url = ""
                        self._abort_reason = None
                        self._current_index = None
                        continue
                    # pause / clear / shutdown -> revert active item back to pending so resume picks it up
                    if nxt.status in ("active", "importing"):
                        nxt.status = "pending"
                        nxt.message = "Đã tạm dừng — bấm Tiếp tục để mở lại Chrome"
                    self._current_index = None
                    return
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)[:240]
                log.warning("Import helper item #%d failed: %s", nxt.index + 1, err_msg)
                with self._lock:
                    nxt.status = "failed"
                    nxt.message = err_msg
                    self._current_index = None

    def status(self) -> dict:
        with self._lock:
            counts = {
                "total": len(self._items),
                "pending": 0,
                "active": 0,
                "importing": 0,
                "imported": 0,
                "skipped_duplicate": 0,
                "skipped": 0,
                "failed": 0,
                "invalid": 0,
            }
            for it in self._items:
                counts[it.status] = counts.get(it.status, 0) + 1
            done = counts["imported"] + counts["skipped_duplicate"] + counts["skipped"] + counts["failed"] + counts["invalid"]
            current = (
                self._items[self._current_index].to_dict()
                if self._current_index is not None and 0 <= self._current_index < len(self._items)
                else None
            )
            return {
                "state": self._state,
                "started_at": self._started_at,
                "timeout": self._timeout,
                "current_index": self._current_index,
                "current": current,
                "done": done,
                "counts": counts,
                "items": [it.to_dict() for it in self._items],
            }
