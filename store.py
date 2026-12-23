"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid

from proxy import public_proxy

_LOCK = threading.RLock()

# 登录会话存在性检查；可用性仍须经上游认证（与 engine 一致）
# hatch_vml 是可选工作区令牌，缺失不能据此拒绝会话导入
ESSENTIAL_COOKIES = ("hatch_sess",)
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
DEVICE_COOKIE = "hatch_native_auth_device"

# 登录态瞬时握手 cookie（仅在 /api/auth/native/* 10 分钟窗口内使用，落盘保存会残留负有效期垃圾）
EPHEMERAL_AUTH_COOKIES = frozenset({
    "hatch_native_auth_csrf",
    "hatch_native_auth_state",
    "hatch_native_auth_temp",
    "hatch_native_auth_save_login",
    "hatch_native_auth_provider_sso",
    "hatch_native_auth_provider_disclosure",
    "hatch_native_auth_provider_completion",
    "oauth_csrf_token",
    "hatch_post_login_oauth_url",
})

# One-Tap 静默免密续签提前量：
#   - hatch_sess 寿命 30 天（/api/session 仅续签 48h hatch_vml，不延长 hatch_sess），剩 <15 天提前续签
#   - hatch_native_auth_device 寿命 30 天，剩 <15 天提前续签
#   - __Host-hatch_one_tap 寿命 90 天，剩 <30 天提前续签
SESS_RENEW_THRESHOLD = 15 * 86400
DEVICE_RENEW_THRESHOLD = 15 * 86400
ONETAP_RENEW_THRESHOLD = 30 * 86400


def _is_pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def clean_auth_cookies(cookies: dict | None,
                       cookies_exp: dict | None = None) -> tuple[dict, dict]:
    """清理瞬时认证握手 cookie 与无效过期时间戳，保留有效业务及免密续签凭据。"""
    ck = {k: v for k, v in (cookies or {}).items()
          if v and k not in EPHEMERAL_AUTH_COOKIES}
    ce = {k: int(v) for k, v in (cookies_exp or {}).items()
          if _is_pos(v) and k not in EPHEMERAL_AUTH_COOKIES}
    return ck, ce


def needs_one_tap_renewal(cookies: dict | None,
                          cookies_exp: dict | None = None,
                          now: float | None = None) -> bool:
    """判断账号是否具备有效 __Host-hatch_one_tap 且已进入静默免密续签窗口。"""
    ck = cookies or {}
    if not ck.get(ONE_TAP_COOKIE):
        return False
    ce = cookies_exp or {}
    now_ts = int(time.time() if now is None else now)
    ot_exp = ce.get(ONE_TAP_COOKIE)
    if _is_pos(ot_exp) and int(ot_exp) <= now_ts:
        return False
    if not ck.get("hatch_sess"):
        return True
    sess_exp = ce.get("hatch_sess")
    if _is_pos(sess_exp) and (int(sess_exp) - now_ts) < SESS_RENEW_THRESHOLD:
        return True
    dev_exp = ce.get(DEVICE_COOKIE)
    if ck.get(DEVICE_COOKIE) and _is_pos(dev_exp) and (int(dev_exp) - now_ts) < DEVICE_RENEW_THRESHOLD:
        return True
    if _is_pos(ot_exp) and (int(ot_exp) - now_ts) < ONETAP_RENEW_THRESHOLD:
        return True
    return False


# hatch_vml 固定约 2 天（由 /api/session 续签），hatch_sess 固定 30 天（由 One-Tap 免密续签）。
# 账号实际可用截止时间取决于两者中较早到期的一条，避免 hatch_sess 临期时仍虚报「剩 48 小时」。
VML_TTL = 2 * 86400


def min_expiry(cookies_exp: dict | None) -> int | None:
    """核心 cookie 里最早过期的那个（通用兜底，不区分哪条决定寿命）。"""
    if not cookies_exp:
        return None
    vals = []
    for name in ESSENTIAL_COOKIES:
        v = cookies_exp.get(name)
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    if not vals:
        for v in cookies_exp.values():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                vals.append(v)
    return min(vals) if vals else None


def account_expiry(cookies_exp: dict | None,
                   base_ts: int | None = None) -> int | None:
    """账号实际失效时间。

    优先级：
      1) hatch_vml 的真实 expires（最准）；
      2) 拿不到就用 base_ts(导入/同步时刻) + VML_TTL 估算 —— 因为寿命就是 2 天；
      3) 都没有再退回核心 cookie 最早过期。
    """
    ce = cookies_exp or {}
    vml = ce.get("hatch_vml")
    sess = ce.get("hatch_sess")
    if _is_pos(vml):
        exp = int(vml)
    elif base_ts:
        exp = int(base_ts) + VML_TTL
    else:
        exp = min_expiry(ce)
    if _is_pos(sess):
        sess_ts = int(sess)
        exp = min(exp, sess_ts) if exp is not None else sess_ts
    return exp


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _write(path: str, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _journal_file(tasks_file: str) -> str:
    return tasks_file + ".journal.jsonl"


def _append_journal(jpath: str, entries: list[dict]) -> int:
    if not entries:
        return 0
    d = os.path.dirname(jpath)
    if d:
        os.makedirs(d, exist_ok=True)
    body = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in entries).encode("utf-8")
    fd = os.open(jpath, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        end = os.lseek(fd, 0, os.SEEK_END)
        prefix = b""
        if end > 0:
            os.lseek(fd, end - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                prefix = b"\n"
            os.lseek(fd, 0, os.SEEK_END)
        payload = prefix + body
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    return len(payload)


def _replay_journal(tasks: dict[str, dict], jpath: str) -> int:
    if not os.path.isfile(jpath):
        return 0
    applied = 0
    try:
        with open(jpath, "rb") as f:
            raw_lines = f.read().splitlines()
    except OSError:
        return 0
    for raw in raw_lines:
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001 - ignore trailing partial line after power loss
            continue
        if not isinstance(entry, dict):
            continue
        op = entry.get("op")
        if op == "upsert" and isinstance(entry.get("task"), dict) and entry["task"].get("id"):
            tasks[entry["task"]["id"]] = entry["task"]
            applied += 1
        elif op == "delete" and entry.get("id"):
            tasks.pop(entry["id"], None)
            applied += 1
    return applied


class Store:
    JOURNAL_THRESHOLD = int(os.environ.get("MUSE2API_JOURNAL_THRESHOLD", "64"))
    JOURNAL_COMPACT_OPS = int(os.environ.get("MUSE2API_JOURNAL_COMPACT_OPS", "512"))

    def __init__(self, cfg):
        self.cfg = cfg
        self._last_task_disk_write = 0.0
        self._tasks_dirty = False
        self._flushed_progress: dict[str, float] = {}
        self._task_io_lock = threading.Lock()
        self._account_io_lock = threading.Lock()
        self._task_seq = 0
        self._task_flushed_seq = 0
        self._acc_seq = 0
        self._acc_flushed_seq = 0
        self._pending_journal: list[dict] = []
        self._journal_ops = 0
        self._metrics = {
            "task_full_writes": 0,
            "task_journal_flushes": 0,
            "task_journal_records": 0,
            "task_bytes_written": 0,
            "account_writes": 0,
            "lock_acquires": 0,
            "lock_wait_ms_total": 0.0,
            "lock_wait_ms_max": 0.0,
            "disk_io_ms_total": 0.0,
            "disk_io_ms_max": 0.0,
        }
        self.accounts: list[dict] = _read(cfg.accounts_file, [])
        now_init = int(time.time())
        upgraded_legacy_wk = False
        for a in self.accounts:
            ck, ce = clean_auth_cookies(a.get("cookies"), a.get("cookies_exp"))
            a["cookies"] = ck
            a["cookies_exp"] = ce
            if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                a["expires_at"] = account_expiry(
                    ce, a.get("expiry_anchor") or a.get("created_at"))
            # One-time upgrade of active legacy 6h weekly probe cooldown to full 168h from detection.
            v_until = int(a.get("video_limit_until") or 0)
            if (
                a.get("video_limit_kind") == "WEEKLY_VIDEO_LIMIT"
                and not a.get("video_limit_reset_known")
                and int(a.get("video_limit_window_sec") or 0) < 7 * 24 * 3600
                and now_init < v_until <= now_init + 6 * 3600 + 300
            ):
                detected_ts = v_until - 6 * 3600
                a["video_limit_until"] = detected_ts + 7 * 24 * 3600
                a["video_limit_window_sec"] = 7 * 24 * 3600
                upgraded_legacy_wk = True
        if upgraded_legacy_wk:
            _write(cfg.accounts_file, self.accounts)
        self.tasks: dict[str, dict] = _read(cfg.tasks_file, {})
        jpath = _journal_file(cfg.tasks_file)
        had_journal = os.path.isfile(jpath)
        replayed = _replay_journal(self.tasks, jpath)
        if had_journal:
            # Compact recovered state atomically into tasks.json BEFORE removing journal
            # so any trailing partial line is healed and tasks.json is rollback-ready.
            _write(cfg.tasks_file, self.tasks)
            try:
                os.unlink(jpath)
            except OSError:
                pass
            self._journal_ops = 0
        else:
            self._journal_ops = replayed
        self._video_key_index: dict[str, str] = {}
        self._image_key_index: dict[str, str] = {}
        self._rebuild_task_indexes()

    def _acquire_lock(self):
        t0 = time.perf_counter()
        _LOCK.acquire()
        wait_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics["lock_acquires"] += 1
        self._metrics["lock_wait_ms_total"] += wait_ms
        if wait_ms > self._metrics["lock_wait_ms_max"]:
            self._metrics["lock_wait_ms_max"] = wait_ms

    def _rebuild_task_indexes(self):
        self._video_key_index = {}
        self._image_key_index = {}
        for tid, t in self.tasks.items():
            if not isinstance(t, dict):
                continue
            vk = t.get("video_request_key")
            if vk:
                self._video_key_index[vk] = tid
            ik = t.get("image_request_key")
            if ik:
                self._image_key_index[ik] = tid

    def _index_task(self, tid: str, t: dict):
        vk = t.get("video_request_key")
        if vk:
            self._video_key_index[vk] = tid
        ik = t.get("image_request_key")
        if ik:
            self._image_key_index[ik] = tid

    def write_stats(self) -> dict:
        self._acquire_lock()
        try:
            return dict(self._metrics, journal_pending_ops=self._journal_ops, task_count=len(self.tasks))
        finally:
            _LOCK.release()

    def reset_write_stats(self):
        self._acquire_lock()
        try:
            for k in self._metrics:
                self._metrics[k] = 0.0 if "ms" in k else 0
        finally:
            _LOCK.release()

    def _persist_accounts_durable(self, target_seq: int):
        with self._account_io_lock:
            self._acquire_lock()
            try:
                if self._acc_flushed_seq >= target_seq:
                    return
                snap = [dict(a) for a in self.accounts]
                seq = self._acc_seq
            finally:
                _LOCK.release()
            t0 = time.perf_counter()
            _write(self.cfg.accounts_file, snap)
            io_ms = (time.perf_counter() - t0) * 1000.0
            self._acquire_lock()
            try:
                self._acc_flushed_seq = max(self._acc_flushed_seq, seq)
                self._metrics["account_writes"] += 1
                self._metrics["disk_io_ms_total"] += io_ms
                if io_ms > self._metrics["disk_io_ms_max"]:
                    self._metrics["disk_io_ms_max"] = io_ms
            finally:
                _LOCK.release()

    def _persist_tasks_durable(self, target_seq: int, *, force_full: bool = False):
        jpath = _journal_file(self.cfg.tasks_file)
        with self._task_io_lock:
            self._acquire_lock()
            try:
                if not force_full and self._task_flushed_seq >= target_seq:
                    return
                use_journal = (
                    not force_full
                    and len(self.tasks) >= self.JOURNAL_THRESHOLD
                    and bool(self._pending_journal)
                    and (self._journal_ops + len(self._pending_journal)) < self.JOURNAL_COMPACT_OPS
                )
                if use_journal:
                    batch = list(self._pending_journal)
                    self._pending_journal.clear()
                    snap = None
                    compacted_pending_len = 0
                else:
                    batch = []
                    # Keep _pending_journal intact until _write(tasks_file, snap) succeeds!
                    compacted_pending_len = len(self._pending_journal)
                    snap = {k: dict(v) for k, v in self.tasks.items()}
                seq = self._task_seq
            finally:
                _LOCK.release()

            t0 = time.perf_counter()
            if snap is None:
                written = _append_journal(jpath, batch)
                post_snap_bytes = 0
                post_snap_ops = 0
            else:
                _write(self.cfg.tasks_file, snap)
                written = os.path.getsize(self.cfg.tasks_file) if os.path.isfile(self.cfg.tasks_file) else 0
                # Drain only entries covered by `snap`; if concurrent threads queued newer entries
                # while _write ran, rotate journal atomically without losing those newer entries.
                self._acquire_lock()
                try:
                    del self._pending_journal[:compacted_pending_len]
                    newer_entries = list(self._pending_journal)
                    self._pending_journal.clear()
                    seq = max(seq, self._task_seq)
                finally:
                    _LOCK.release()
                try:
                    if os.path.exists(jpath):
                        os.unlink(jpath)
                except OSError:
                    pass
                if newer_entries:
                    post_snap_bytes = _append_journal(jpath, newer_entries)
                    post_snap_ops = len(newer_entries)
                else:
                    post_snap_bytes = 0
                    post_snap_ops = 0
            io_ms = (time.perf_counter() - t0) * 1000.0

            self._acquire_lock()
            try:
                self._task_flushed_seq = max(self._task_flushed_seq, seq)
                self._last_task_disk_write = time.monotonic()
                if snap is None:
                    self._journal_ops += len(batch)
                    self._metrics["task_journal_flushes"] += 1
                    self._metrics["task_journal_records"] += len(batch)
                else:
                    self._journal_ops = post_snap_ops
                    self._metrics["task_full_writes"] += 1
                    if post_snap_ops:
                        self._metrics["task_journal_flushes"] += 1
                        self._metrics["task_journal_records"] += post_snap_ops
                self._metrics["task_bytes_written"] += (written + post_snap_bytes)
                self._metrics["disk_io_ms_total"] += io_ms
                if io_ms > self._metrics["disk_io_ms_max"]:
                    self._metrics["disk_io_ms_max"] = io_ms
            finally:
                _LOCK.release()

    # ---------- 账号 ----------
    def add_account(self, cookies: dict, label: str = "",
                    cookies_exp: dict | None = None) -> dict:
        self._acquire_lock()
        try:
            aid = uuid.uuid4().hex[:12]
            ck, exp = clean_auth_cookies(cookies, cookies_exp)
            now = int(time.time())
            acc = {"id": aid, "label": label or aid, "cookies": ck,
                   "cookies_exp": exp, "expires_at": account_expiry(exp, now),
                   "expiry_anchor": None,
                   "enabled": True, "created_at": now,
                   "last_used": None, "last_keepalive": None, "use_count": 0,
                   "ok": None, "note": "", "synced_at": None}
            self.accounts.append(acc)
            self._acc_seq += 1
            seq = self._acc_seq
        finally:
            _LOCK.release()
        self._persist_accounts_durable(seq)
        return acc

    @staticmethod
    def public_account(account: dict) -> dict:
        item = {k: v for k, v in account.items() if k not in ("cookies", "proxy")}
        item["proxy"] = public_proxy(account.get("proxy"))
        item["cookie_count"] = len(account.get("cookies", {}))
        return item

    def list_accounts(self) -> list[dict]:
        self._acquire_lock()
        try:
            now = int(time.time())
            out = []
            for a in self.accounts:
                item = self.public_account(a)
                ck = a.get("cookies") or {}
                ce = a.get("cookies_exp") or {}
                if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                    item["expires_at"] = account_expiry(
                        ce, a.get("expiry_anchor") or a.get("created_at"))
                item["vml_expires_at"] = int(ce["hatch_vml"]) if _is_pos(ce.get("hatch_vml")) else None
                item["sess_expires_at"] = int(ce["hatch_sess"]) if _is_pos(ce.get("hatch_sess")) else None
                item["onetap_expires_at"] = int(ce[ONE_TAP_COOKIE]) if _is_pos(ce.get(ONE_TAP_COOKIE)) else None
                item["device_expires_at"] = int(ce[DEVICE_COOKIE]) if _is_pos(ce.get(DEVICE_COOKIE)) else None
                item["one_tap_ready"] = bool(ck.get(ONE_TAP_COOKIE)) and (
                    not _is_pos(ce.get(ONE_TAP_COOKIE)) or int(ce[ONE_TAP_COOKIE]) > now
                )
                item["one_tap_due"] = needs_one_tap_renewal(ck, ce, now)
                v_until = a.get("video_limit_until")
                if _is_pos(v_until) and int(v_until) > now:
                    item["video_limit_kind"] = a.get("video_limit_kind") or "LIMIT_REACHED"
                    item["video_limit_until"] = int(v_until)
                    item["video_limit_reset_known"] = bool(a.get("video_limit_reset_known"))
                    item["video_scheduled_task"] = bool(a.get("video_scheduled_task"))
                else:
                    item["video_limit_kind"] = None
                    item["video_limit_until"] = None
                    item["video_limit_reset_known"] = False
                    item["video_scheduled_task"] = False
                item["cookie_count"] = len(ck)
                item["essential_ok"] = all(ck.get(n) for n in ESSENTIAL_COOKIES)
                # 有效期是 hatch_vml 的实测 expires，还是按「2 天寿命」推算的
                item["expires_estimated"] = not _is_pos(ce.get("hatch_vml"))
                out.append(item)
            return out
        finally:
            _LOCK.release()

    def delete_account(self, aid: str) -> bool:
        self._acquire_lock()
        try:
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            changed = len(self.accounts) != n
            seq = 0
            if changed:
                self._acc_seq += 1
                seq = self._acc_seq
        finally:
            _LOCK.release()
        if changed:
            self._persist_accounts_durable(seq)
        return changed

    def pick_account(self, preferred_id: str | None = None, rotate: bool = True,
                     force_rotate: bool = False, exclude_id: str | None = None,
                     exclude_ids: set[str] | list[str] | None = None,
                     record_use: bool = True) -> dict | None:
        """选择可用账号：优先复用当前已预热的健康账号（减少切号重连耗时），每满 15 次或遇错自动轮转。
        exclude_ids: 需要排除的账号 ID 集合（例如正在被其他并发线程占用的账号）。"""
        seq = 0
        self._acquire_lock()
        try:
            live = [a for a in self.accounts if a.get("enabled", True) and a.get("cookies")]
            if not live:
                return None
            blocked = set(exclude_ids or [])
            if exclude_id:
                blocked.add(exclude_id)
            if blocked:
                available = [a for a in live if a["id"] not in blocked]
                if available:
                    live = available
                elif exclude_ids is not None:
                    # 并发模式下要求避开所有繁忙账号，但当前无剩余空闲账号
                    return None
                elif len(live) > 1:
                    live = [a for a in live if a["id"] != exclude_id] or live
            chosen = None
            if preferred_id and not rotate and not force_rotate:
                for a in live:
                    if a["id"] == preferred_id and a.get("ok") is not False:
                        self._sticky_id = preferred_id
                        self._sticky_count = 1
                        chosen = a
                        break
            if chosen is None:
                healthy = [a for a in live if a.get("ok") is not False]
                candidates = healthy if healthy else live
                candidates.sort(key=lambda a: (a.get("last_used") or 0.0, a.get("use_count") or 0))
                chosen = candidates[0]
                self._sticky_id = chosen["id"]
                self._sticky_count = 1
            if record_use:
                chosen["last_used"] = time.time()
                chosen["use_count"] = chosen.get("use_count", 0) + 1
                self._acc_seq += 1
                seq = self._acc_seq
            result = dict(chosen)
        finally:
            _LOCK.release()
        if seq:
            self._persist_accounts_durable(seq)
        return result

    def touch_keepalive(self, aid: str, ok: bool | None = True, note: str = ""):
        """ok=None 仅记录未确认的检测；保留上次账号状态、成功保活时间和有效期。"""
        self._acquire_lock()
        try:
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if ok is not None:
                        a["ok"] = ok
                    if ok is True:
                        a["last_keepalive"] = now_ts
                        # ponytail: 只信实际 Cookie 到期时间或原导入锚点，不凭检测成功虚推 48h。
                        a["expires_at"] = account_expiry(
                            a.get("cookies_exp"), a.get("expiry_anchor") or a.get("created_at"))
                    if note:
                        a["note"] = note[:300]
                    a["checked_at"] = now_ts
            self._acc_seq += 1
            seq = self._acc_seq
        finally:
            _LOCK.release()
        self._persist_accounts_durable(seq)

    def mark(self, aid: str, ok: bool, note: str = ""):
        self._acquire_lock()
        try:
            for a in self.accounts:
                if a["id"] == aid:
                    a["ok"] = ok
                    a["note"] = note[:300]
                    a["checked_at"] = int(time.time())
            self._acc_seq += 1
            seq = self._acc_seq
        finally:
            _LOCK.release()
        self._persist_accounts_durable(seq)

    def record_video_limit(self, aid: str, kind: str, until_ts: int, *,
                           reset_known: bool = False, scheduled_task: bool = False):
        """Record a video-only generation limit on one account without disabling image/chat."""
        if not aid:
            return
        now_ts = int(time.time())
        seq = 0
        self._acquire_lock()
        try:
            for a in self.accounts:
                if a["id"] == aid:
                    prev_kind = a.get("video_limit_kind")
                    prev_until = int(a.get("video_limit_until") or 0)
                    if kind == "WEEKLY_VIDEO_LIMIT" and prev_kind == "WEEKLY_VIDEO_LIMIT" and prev_until > now_ts:
                        target_until = max(prev_until, int(until_ts)) if reset_known else prev_until
                    elif prev_kind == "WEEKLY_VIDEO_LIMIT" and prev_until > now_ts and kind != "WEEKLY_VIDEO_LIMIT":
                        kind = "WEEKLY_VIDEO_LIMIT"
                        target_until = prev_until
                        reset_known = bool(a.get("video_limit_reset_known"))
                    else:
                        target_until = int(until_ts) if (reset_known or prev_until <= now_ts) else max(prev_until, int(until_ts))
                    a["video_limit_kind"] = kind
                    a["video_limit_until"] = target_until
                    a["video_limit_window_sec"] = max(int(a.get("video_limit_window_sec") or 0), max(0, target_until - now_ts)) if kind == "WEEKLY_VIDEO_LIMIT" else max(0, target_until - now_ts)
                    a["video_limit_reset_known"] = bool(reset_known)
                    a["video_scheduled_task"] = bool(scheduled_task or a.get("video_scheduled_task"))
                    self._acc_seq += 1
                    seq = self._acc_seq
        finally:
            _LOCK.release()
        if seq:
            self._persist_accounts_durable(seq)

    def clear_video_limit(self, aid: str):
        """Clear video limit metadata once a video task genuinely succeeds on this account."""
        if not aid:
            return
        seq = 0
        self._acquire_lock()
        try:
            for a in self.accounts:
                if a["id"] == aid and (a.get("video_limit_kind") or a.get("video_limit_until")):
                    a.pop("video_limit_kind", None)
                    a.pop("video_limit_until", None)
                    a.pop("video_limit_window_sec", None)
                    a.pop("video_limit_reset_known", None)
                    a.pop("video_scheduled_task", None)
                    self._acc_seq += 1
                    seq = self._acc_seq
        finally:
            _LOCK.release()
        if seq:
            self._persist_accounts_durable(seq)

    def get_account(self, aid: str) -> dict | None:
        self._acquire_lock()
        try:
            for a in self.accounts:
                if a["id"] == aid:
                    return dict(a)
            return None
        finally:
            _LOCK.release()

    def update_account(self, aid: str, **kw) -> dict | None:
        """更新标签 / 启用状态 / cookies / 有效期等；值为 None 的字段跳过。"""
        seq = 0
        found = None
        self._acquire_lock()
        try:
            for a in self.accounts:
                if a["id"] == aid:
                    if "cookies" in kw and kw["cookies"] is not None:
                        kw["cookies"], _ = clean_auth_cookies(kw["cookies"], None)
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        _, kw["cookies_exp"] = clean_auth_cookies(None, kw["cookies_exp"])
                    for k, v in kw.items():
                        if v is not None or k == "ok":
                            a[k] = v
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        ce = a["cookies_exp"]
                        if _is_pos(ce.get("hatch_vml")):
                            a["expiry_anchor"] = None
                        elif not a.get("expiry_anchor"):
                            a["expiry_anchor"] = int(time.time())
                        a["expires_at"] = account_expiry(
                            ce, a.get("expiry_anchor") or a.get("created_at"))
                    self._acc_seq += 1
                    seq = self._acc_seq
                    found = dict(a)
                    break
        finally:
            _LOCK.release()
        if seq:
            self._persist_accounts_durable(seq)
        return found

    def stats(self) -> dict:
        self._acquire_lock()
        try:
            now = int(time.time())
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.get("enabled", True))
            bad = sum(1 for a in self.accounts
                      if a.get("enabled", True) and a.get("ok") is False)
            healthy = sum(1 for a in self.accounts
                          if a.get("enabled", True) and a.get("ok") is True)
            expiring = sum(1 for a in self.accounts
                           if a.get("enabled", True)
                           and a.get("expires_at")
                           and a["expires_at"] - now < 3 * 86400)
            expired = sum(1 for a in self.accounts
                          if a.get("enabled", True)
                          and a.get("expires_at") and a["expires_at"] <= now)
            return {"total": total, "enabled": enabled, "disabled": total - enabled,
                    "healthy": healthy, "error": bad,
                    "expiring": expiring, "expired": expired}
        finally:
            _LOCK.release()

    # ---------- 任务 ----------
    TASK_PROGRESS_ONLY_FIELDS = frozenset({
        "progress", "queue_elapsed", "started_at", "account", "attempt", "last_error",
    })
    TASK_WRITE_MIN_INTERVAL_SEC = 3.0
    TASK_PROGRESS_FLUSH_DELTA = 10.0

    def create_task(self, kind: str, prompt: str, **fields) -> dict:
        self._acquire_lock()
        try:
            tid = "task_" + uuid.uuid4().hex[:20]
            now_ts = int(time.time())
            t = {"id": tid, "object": "task", "kind": kind, "prompt": prompt,
                 "status": "queued", "created_at": now_ts,
                 "updated_at": now_ts, "result": None, "error": None}
            t.update(fields)
            self.tasks[tid] = t
            self._index_task(tid, t)
            if isinstance(t.get("progress"), (int, float)):
                self._flushed_progress[tid] = float(t["progress"])
            self._task_seq += 1
            seq = self._task_seq
            self._pending_journal.append({"op": "upsert", "task": dict(t)})
            self._tasks_dirty = False
        finally:
            _LOCK.release()
        try:
            self._persist_tasks_durable(seq)
        except BaseException:
            self._acquire_lock()
            try:
                self.tasks.pop(tid, None)
                self._rebuild_task_indexes()
            finally:
                _LOCK.release()
            raise
        return t

    def update_task(self, tid: str, **kw):
        seq = 0
        self._acquire_lock()
        try:
            t = self.tasks.get(tid)
            if not t:
                return None
            updated = dict(t, **kw)
            updated["updated_at"] = int(time.time())
            progress_only = bool(kw) and set(kw.keys()) <= self.TASK_PROGRESS_ONLY_FIELDS
            now_mono = time.monotonic()
            new_progress = float(updated.get("progress") or 0)
            last_flushed = self._flushed_progress.get(tid, float(t.get("progress") or 0))
            should_flush = (
                not progress_only
                or abs(new_progress - last_flushed) >= self.TASK_PROGRESS_FLUSH_DELTA
                or (now_mono - self._last_task_disk_write) >= self.TASK_WRITE_MIN_INTERVAL_SEC
            )
            t.update(updated)
            self._index_task(tid, t)
            if should_flush:
                self._tasks_dirty = False
                self._flushed_progress[tid] = new_progress
                self._task_seq += 1
                seq = self._task_seq
                self._pending_journal.append({"op": "upsert", "task": dict(t)})
            else:
                self._tasks_dirty = True
            res = t
        finally:
            _LOCK.release()
        if seq:
            self._persist_tasks_durable(seq)
        return res

    def flush_tasks(self) -> bool:
        """Persist any pending throttled updates and compact journal into tasks.json."""
        jpath = _journal_file(self.cfg.tasks_file)
        self._acquire_lock()
        try:
            has_journal = self._journal_ops > 0 or bool(self._pending_journal) or os.path.isfile(jpath)
            if not self._tasks_dirty and not has_journal:
                return False
            self._tasks_dirty = False
            for tid, task in self.tasks.items():
                if isinstance(task.get("progress"), (int, float)):
                    self._flushed_progress[tid] = float(task["progress"])
            self._task_seq += 1
            seq = self._task_seq
        finally:
            _LOCK.release()
        self._persist_tasks_durable(seq, force_full=True)
        return True

    def get_task(self, tid: str) -> dict | None:
        self._acquire_lock()
        try:
            t = self.tasks.get(tid)
            return dict(t) if isinstance(t, dict) else t
        finally:
            _LOCK.release()

    def find_task_by_video_key(self, key_hash: str | None) -> dict | None:
        if not key_hash:
            return None
        self._acquire_lock()
        try:
            tid = self._video_key_index.get(key_hash)
            t = self.tasks.get(tid) if tid else None
            if t and t.get("video_request_key") == key_hash:
                return dict(t)
            return None
        finally:
            _LOCK.release()

    def find_task_by_image_key(self, key_hash: str | None) -> dict | None:
        if not key_hash:
            return None
        self._acquire_lock()
        try:
            tid = self._image_key_index.get(key_hash)
            t = self.tasks.get(tid) if tid else None
            if t and t.get("image_request_key") == key_hash:
                return dict(t)
            return None
        finally:
            _LOCK.release()

    def lookup_video_tasks(self, key_hashes: list[str]) -> dict[str, dict]:
        """Minimal authenticated lookup by video_request_key (never exposes prompt or PII)."""
        self._acquire_lock()
        try:
            found: dict[str, dict] = {}
            for kh in key_hashes:
                if not isinstance(kh, str) or not kh:
                    continue
                tid = self._video_key_index.get(kh)
                t = self.tasks.get(tid) if tid else None
                if not isinstance(t, dict) or t.get("video_request_key") != kh:
                    continue
                found[kh] = {
                    "id": t["id"],
                    "kind": t.get("kind", "video"),
                    "status": t.get("status"),
                    "account_id": t.get("account_id") or t.get("account"),
                    "created_at": t.get("created_at"),
                    "updated_at": t.get("updated_at"),
                    "sent": bool(t.get("sent")),
                    "error_code": t.get("error_code"),
                    "scheduled_task": bool(t.get("scheduled_task")),
                    "video_limit_reset_at": t.get("video_limit_reset_at"),
                }
            return found
        finally:
            _LOCK.release()

    def has_active_tasks(self) -> bool:
        self._acquire_lock()
        try:
            return any(
                isinstance(t, dict) and t.get("status") in ("queued", "processing")
                for t in self.tasks.values()
            )
        finally:
            _LOCK.release()

    def list_tasks(self, limit: int = 50) -> list[dict]:
        self._acquire_lock()
        try:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            return [dict(item) for item in items[:limit]]
        finally:
            _LOCK.release()

    def delete_task(self, tid: str) -> bool:
        seq = 0
        self._acquire_lock()
        try:
            if tid not in self.tasks:
                return False
            old = self.tasks.pop(tid)
            if isinstance(old, dict):
                if old.get("video_request_key"):
                    self._video_key_index.pop(old["video_request_key"], None)
                if old.get("image_request_key"):
                    self._image_key_index.pop(old["image_request_key"], None)
            self._flushed_progress.pop(tid, None)
            self._tasks_dirty = False
            self._task_seq += 1
            seq = self._task_seq
            self._pending_journal.append({"op": "delete", "id": tid})
        finally:
            _LOCK.release()
        self._persist_tasks_durable(seq)
        return True

    def clear_tasks(self, keep: int = 0) -> int:
        self._acquire_lock()
        try:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            keep_ids = {t["id"] for t in items[:keep]}
            removed = len(self.tasks) - len(keep_ids)
            self.tasks = {k: v for k, v in self.tasks.items() if k in keep_ids}
            self._flushed_progress = {k: v for k, v in self._flushed_progress.items() if k in keep_ids}
            self._rebuild_task_indexes()
            self._tasks_dirty = False
            self._task_seq += 1
            seq = self._task_seq
        finally:
            _LOCK.release()
        self._persist_tasks_durable(seq, force_full=True)
        return max(0, removed)
