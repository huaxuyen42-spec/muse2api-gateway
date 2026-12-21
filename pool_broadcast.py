"""Queue-based prompt broadcast across the Muse Account Pool with bounded concurrency N.

Invariants:
- At most N profiles execute concurrently per batch.
- Each enabled account with cookies is dispatched at most once per batch (no duplicate sends).
- Coordinates account leases via ACCOUNT_POOL.busy_accounts without holding GEN_LOCK slots,
  and yields whenever image/video tasks are queued so media production is never starved.
"""
from __future__ import annotations

import copy
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

MAX_BROADCAST_CONCURRENCY = 50
MAX_BROADCAST_PROMPT_CHARS = 16000


class BroadcastStoppedError(RuntimeError):
    """Raised when a broadcast worker aborts because the user clicked Stop."""


def is_dry_run() -> bool:
    return os.environ.get("MUSE2API_BROADCAST_DRY_RUN", "").strip() == "1"


def simulate_dry_run_turn(acc: dict, prompt: str, stop_event: threading.Event) -> str:
    """Offline dry-run turn (enabled ONLY when MUSE2API_BROADCAST_DRY_RUN=1).

    Never touches Chromium or muse.ai network endpoints; simulates realistic pacing
    while remaining immediately interruptible via stop_event.
    """
    delay_ms = max(20, int(os.environ.get("MUSE2API_BROADCAST_DRY_RUN_MS", "450")))
    slices = max(1, delay_ms // 50)
    per_slice = (delay_ms / 1000.0) / slices
    for _ in range(slices):
        if stop_event.is_set():
            raise BroadcastStoppedError("已按请求停止")
        time.sleep(per_slice)
    if stop_event.is_set():
        raise BroadcastStoppedError("已按请求停止")
    if acc.get("ok") is False:
        raise RuntimeError(acc.get("note") or "会话已过期（离线模拟）")
    preview = prompt.replace("\n", " ").strip()[:48]
    return f"[DRY-RUN] 模拟发送完成 ({len(prompt)} 字符): {preview}"


@dataclass
class BroadcastItem:
    index: int
    account_id: str
    label: str
    status: str = "pending"  # pending | running | succeeded | failed | stopped
    message: str = "等待中"
    started_at: float | None = None
    finished_at: float | None = None

    def to_dict(self, now: float | None = None) -> dict:
        elapsed = None
        if self.started_at is not None:
            end = self.finished_at if self.finished_at is not None else (time.time() if now is None else now)
            elapsed = round(max(0.0, end - self.started_at), 1)
        return {
            "index": self.index,
            "account_id": self.account_id,
            "label": self.label,
            "status": self.status,
            "message": self.message,
            "elapsed": elapsed,
        }


class BroadcastPromptManager:
    """Thread-safe N-worker queue manager for Account Pool prompt broadcasting."""

    def __init__(
        self,
        store,
        account_pool,
        cfg,
        *,
        runner: Callable[[dict, str, int, threading.Event], str],
        has_queued_media: Callable[[], bool] | None = None,
    ):
        self.store = store
        self.account_pool = account_pool
        self.cfg = cfg
        self._runner = runner
        self._has_queued_media = has_queued_media
        self._lock = threading.RLock()
        self._state = "idle"  # idle | running | stopping | stopped | completed
        self._run_id: str = ""
        self._prompt: str = ""
        self._concurrency: int = 5
        self._timeout: int = 300
        self._items: list[BroadcastItem] = []
        self._dispatched_ids: set[str] = set()
        self._stop_event = threading.Event()
        self._workers: list[threading.Thread] = []
        self._active_workers: int = 0
        self._started_at: int | None = None
        self._finished_at: int | None = None

    def _collect_eligible_accounts(self) -> list[BroadcastItem]:
        seen_ids: set[str] = set()
        built: list[BroadcastItem] = []
        for raw_acc in list(self.store.accounts):
            if not raw_acc.get("enabled", True) or not raw_acc.get("cookies"):
                continue
            aid = str(raw_acc.get("id") or "").strip()
            if not aid or aid in seen_ids:
                continue
            seen_ids.add(aid)
            built.append(BroadcastItem(
                index=len(built),
                account_id=aid,
                label=str(raw_acc.get("label") or aid),
            ))
        return built

    def start(self, *, prompt: str, concurrency: int = 5, timeout: int | None = None) -> dict:
        clean_prompt = (prompt or "").strip()
        if not clean_prompt:
            raise ValueError("提示词不能为空")
        if len(clean_prompt) > MAX_BROADCAST_PROMPT_CHARS:
            raise ValueError(f"提示词过长（最多 {MAX_BROADCAST_PROMPT_CHARS} 字符）")
        try:
            n = int(concurrency)
        except (TypeError, ValueError):
            raise ValueError("并发配置数 N 无效") from None
        if not (1 <= n <= MAX_BROADCAST_CONCURRENCY):
            raise ValueError(f"并发配置数 N 必须在 1 到 {MAX_BROADCAST_CONCURRENCY} 之间")

        with self._lock:
            if self._state in ("running", "stopping") and self._active_workers > 0:
                raise RuntimeError("当前已有批量发送任务正在运行，请先停止或等待完成")

            built = self._collect_eligible_accounts()
            if not built:
                raise ValueError("账号池中没有可用账号（需已启用且包含有效 Cookie）")

            run_id = uuid.uuid4().hex[:12]
            stop_event = threading.Event()
            eff_timeout = max(5, int(timeout or getattr(self.cfg, "chat_timeout", 300)))
            worker_count = min(n, len(built))

            self._run_id = run_id
            self._prompt = clean_prompt
            self._concurrency = n
            self._timeout = eff_timeout
            self._items = built
            self._dispatched_ids = set()
            self._stop_event = stop_event
            self._started_at = int(time.time())
            self._finished_at = None
            self._state = "running"
            self._active_workers = worker_count
            self._workers = []

            for idx in range(worker_count):
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(run_id, stop_event, clean_prompt, eff_timeout),
                    name=f"muse-broadcast-{run_id[:6]}-{idx}",
                    daemon=True,
                )
                self._workers.append(t)
                t.start()

            return self.status()

    def stop(self) -> dict:
        with self._lock:
            if self._state == "running":
                self._stop_event.set()
                for it in self._items:
                    if it.status == "pending":
                        it.status = "stopped"
                        it.message = "发送前已停止"
                if self._active_workers > 0:
                    self._state = "stopping"
                else:
                    self._state = "stopped"
                    self._finished_at = int(time.time())
            elif self._state == "stopping":
                self._stop_event.set()
            return self.status()

    def shutdown(self):
        with self._lock:
            self._stop_event.set()
            workers = list(self._workers)
        deadline = time.monotonic() + 6.0
        for w in workers:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if w.is_alive():
                w.join(timeout=rem)

    def status(self) -> dict:
        with self._lock:
            now = time.time()
            counts = {
                "total": len(self._items),
                "processed": 0,
                "running": 0,
                "succeeded": 0,
                "failed": 0,
                "pending": 0,
                "stopped": 0,
            }
            items_out = []
            for it in self._items:
                st = it.status
                if st in counts:
                    counts[st] += 1
                items_out.append(it.to_dict(now))
            counts["processed"] = counts["succeeded"] + counts["failed"]
            return {
                "state": self._state,
                "run_id": self._run_id,
                "prompt": self._prompt,
                "concurrency": self._concurrency,
                "active_workers": self._active_workers,
                "dry_run": is_dry_run(),
                "eligible_accounts": len(self._collect_eligible_accounts()),
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "counts": counts,
                "items": items_out,
            }

    def _worker_loop(self, run_id: str, stop_event: threading.Event, prompt: str, timeout: int):
        try:
            while not stop_event.is_set():
                if self._has_queued_media is not None:
                    try:
                        if self._has_queued_media():
                            if stop_event.wait(0.2):
                                break
                            continue
                    except Exception:  # noqa: BLE001
                        pass

                claimed: BroadcastItem | None = None
                with self._lock:
                    if stop_event.is_set() or run_id != self._run_id:
                        break
                    pending_items = [
                        it for it in self._items
                        if it.status == "pending" and it.account_id not in self._dispatched_ids
                    ]
                    if not pending_items:
                        break
                    with self.account_pool.cond:
                        for it in pending_items:
                            if it.account_id not in self.account_pool.busy_accounts:
                                self.account_pool.busy_accounts.add(it.account_id)
                                self._dispatched_ids.add(it.account_id)
                                it.status = "running"
                                it.started_at = time.time()
                                it.message = "正在发送提示词…"
                                claimed = it
                                break

                if claimed is None:
                    # Remaining pending accounts are currently busy (e.g. active image/video tasks).
                    if stop_event.wait(0.25):
                        break
                    continue

                aid = claimed.account_id
                try:
                    acc = self.store.get_account(aid)
                    if not acc or not acc.get("enabled", True) or not acc.get("cookies"):
                        with self._lock:
                            claimed.status = "failed"
                            claimed.finished_at = time.time()
                            claimed.message = "账号不可用（已禁用、已删除或缺少 Cookie）"
                        continue
                    summary = self._runner(copy.deepcopy(acc), prompt, timeout, stop_event)
                    with self._lock:
                        if stop_event.is_set() and not summary:
                            claimed.status = "stopped"
                            claimed.message = "已按请求停止"
                        else:
                            claimed.status = "succeeded"
                            claimed.message = (summary or "发送成功")[:200]
                        claimed.finished_at = time.time()
                except BroadcastStoppedError:
                    with self._lock:
                        claimed.status = "stopped"
                        claimed.finished_at = time.time()
                        claimed.message = "已按请求停止"
                except Exception as exc:  # noqa: BLE001
                    with self._lock:
                        if stop_event.is_set():
                            claimed.status = "stopped"
                            claimed.message = "已按请求停止"
                        else:
                            claimed.status = "failed"
                            claimed.message = (str(exc) or type(exc).__name__)[:200]
                        claimed.finished_at = time.time()
                finally:
                    self.account_pool.release(aid)
        finally:
            with self._lock:
                if run_id == self._run_id:
                    self._active_workers = max(0, self._active_workers - 1)
                    if self._active_workers == 0:
                        if stop_event.is_set():
                            for it in self._items:
                                if it.status == "pending":
                                    it.status = "stopped"
                                    it.message = "发送前已停止"
                            self._state = "stopped"
                        else:
                            self._state = "completed"
                        self._finished_at = int(time.time())
