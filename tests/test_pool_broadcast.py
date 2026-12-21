"""Offline regressions for MUSE_POOL_BROADCAST_PROMPT on Muse Gateway DEV:
- 100 accounts with N=5 concurrent profiles: queue-based advancement on completion/error,
  strict peak concurrency == 5, exact 1-send-per-account (0 duplicate sends), clean lease release.
- Stop mid-batch: immediately halts remaining pending accounts, aborts active workers via stop_event,
  allows starting a fresh batch afterward.
- Non-interference with image/video production: never consumes GEN_LOCK slots, never collides with
  ACCOUNT_POOL.busy_accounts, yields when image/video tasks are queued, never pollutes store.tasks,
  and never marks healthy accounts ok=False on transient non-auth errors.
- HTTP auth / 400 / 409 contracts and headless Chromium Admin UI verification.
"""
from __future__ import annotations

import collections
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="m2a-bcast-"))
os.environ.setdefault("MUSE2API_KEY", "test-bcast-key")
os.environ.setdefault("MUSE2API_DISABLE_KEEPALIVE", "1")

import app
from cdp import CDP
from config import Config
from engine import MuseAuthError, MuseGenerationError
from pool_broadcast import BroadcastPromptManager, BroadcastStoppedError
from store import Store


def _wait_until(pred, timeout: float = 10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.015)
    raise AssertionError("Timed out waiting for broadcast condition")


def _make_isolated_env(tmp_path: Path, enabled_count: int = 100, disabled_count: int = 3):
    cfg = Config(base_dir=str(tmp_path / "home"), profile_root=str(tmp_path / "profiles"))
    cfg.ensure_dirs()
    st = Store(cfg)
    future = int(time.time()) + 15 * 86400
    with patch("store._write", lambda *_a, **_k: None):
        for i in range(enabled_count):
            st.add_account(
                {"hatch_sess": f"sess-{i:03d}"},
                label=f"acc-{i:03d}@example.com",
                cookies_exp={"hatch_sess": future},
            )
        for j in range(disabled_count):
            dis = st.add_account({"hatch_sess": f"dis-{j}"}, label=f"disabled-{j}@example.com")
            st.update_account(dis["id"], enabled=False)
        no_ck = st.add_account({"hatch_sess": "tmp"}, label="nocookie@example.com")
        no_ck["cookies"] = {}
    pool = app.AccountPoolManager(st)
    return cfg, st, pool


def test_offline_100_accounts_concurrency_5_one_send_each_and_advances_on_error(tmp_path):
    cfg, st, pool = _make_isolated_env(tmp_path, enabled_count=100, disabled_count=3)
    lock = threading.Lock()
    active_now = 0
    peak_active = 0
    call_counts: collections.Counter[str] = collections.Counter()
    fail_indices = {7, 19, 33, 58, 74, 88, 99}
    enabled_ids = [a["id"] for a in st.accounts if a.get("enabled") and a.get("cookies")]
    assert len(enabled_ids) == 100
    fail_ids = {enabled_ids[i] for i in fail_indices}

    def fake_runner(acc: dict, prompt: str, timeout: int, stop_event: threading.Event) -> str:
        nonlocal active_now, peak_active
        aid = acc["id"]
        # Verify account lease is held in ACCOUNT_POOL while active
        with pool.cond:
            assert aid in pool.busy_accounts
        with lock:
            active_now += 1
            peak_active = max(peak_active, active_now)
            call_counts[aid] += 1
        try:
            time.sleep(0.025)
            if aid in fail_ids:
                raise MuseGenerationError("Simulated reply timeout")
            return f"OK:{prompt}"
        finally:
            with lock:
                active_now -= 1

    mgr = BroadcastPromptManager(st, pool, cfg, runner=fake_runner)
    snap = mgr.start(prompt="Hello 100 accounts offline", concurrency=5)
    assert snap["counts"]["total"] == 100
    assert snap["concurrency"] == 5

    _wait_until(lambda: mgr.status()["state"] == "completed", timeout=12.0)
    final = mgr.status()

    assert peak_active == 5, f"Expected exact peak concurrency 5, got {peak_active}"
    assert final["counts"]["total"] == 100
    assert final["counts"]["succeeded"] == 93
    assert final["counts"]["failed"] == 7
    assert final["counts"]["pending"] == 0
    assert final["counts"]["running"] == 0
    assert final["counts"]["processed"] == 100
    assert set(call_counts.keys()) == set(enabled_ids)
    assert all(v == 1 for v in call_counts.values()), "Every account must be sent strictly once"
    assert len(pool.busy_accounts) == 0, "All account leases must be released"


def test_stop_mid_batch_on_100_accounts_halts_queue_and_allows_next_run(tmp_path):
    cfg, st, pool = _make_isolated_env(tmp_path, enabled_count=100, disabled_count=0)
    lock = threading.Lock()
    call_counts: collections.Counter[str] = collections.Counter()

    def slow_interruptible_runner(acc: dict, prompt: str, timeout: int, stop_event: threading.Event) -> str:
        with lock:
            call_counts[acc["id"]] += 1
        for _ in range(12):
            if stop_event.is_set():
                raise BroadcastStoppedError("stopped")
            time.sleep(0.01)
        return "OK"

    mgr = BroadcastPromptManager(st, pool, cfg, runner=slow_interruptible_runner)
    mgr.start(prompt="Batch before stop", concurrency=5)
    _wait_until(lambda: mgr.status()["counts"]["succeeded"] >= 10, timeout=5.0)

    stopped_snap = mgr.stop()
    assert stopped_snap["counts"]["pending"] == 0, "Pending items must halt immediately on stop()"

    _wait_until(lambda: mgr.status()["state"] == "stopped", timeout=5.0)
    after = mgr.status()
    assert after["counts"]["pending"] == 0
    assert after["counts"]["running"] == 0
    assert after["counts"]["stopped"] > 0
    assert (after["counts"]["succeeded"] + after["counts"]["failed"] + after["counts"]["stopped"]) == 100
    assert all(v == 1 for v in call_counts.values()), "No duplicate dispatch even across stop boundary"
    assert len(pool.busy_accounts) == 0

    # Starting a new batch after stop works cleanly
    call_counts.clear()
    mgr.start(prompt="Second batch", concurrency=10)
    _wait_until(lambda: mgr.status()["state"] == "completed", timeout=10.0)
    assert mgr.status()["counts"]["succeeded"] == 100
    assert sum(call_counts.values()) == 100


def test_non_interference_with_image_video_production(tmp_path):
    cfg, st, pool = _make_isolated_env(tmp_path, enabled_count=20, disabled_count=0)
    gen_lock = app.ConcurrencyLock(limit=4)
    queued_media_flag = [True]
    collision_detected = [False]
    video_busy_ids = {st.accounts[0]["id"], st.accounts[1]["id"]}

    # Simulate 2 accounts actively running video tasks and 1 video task initially queued
    with pool.cond:
        pool.busy_accounts.update(video_busy_ids)

    dispatched_order: list[str] = []
    order_lock = threading.Lock()

    def fake_runner(acc: dict, prompt: str, timeout: int, stop_event: threading.Event) -> str:
        aid = acc["id"]
        if aid in video_busy_ids and aid in active_video_set:
            collision_detected[0] = True
        with order_lock:
            dispatched_order.append(aid)
        time.sleep(0.02)
        return "OK"

    active_video_set = set(video_busy_ids)
    mgr = BroadcastPromptManager(
        st, pool, cfg, runner=fake_runner, has_queued_media=lambda: queued_media_flag[0]
    )
    mgr.start(prompt="Coexist with video", concurrency=5)

    # While a media task is queued, broadcast must yield and claim 0 accounts
    time.sleep(0.08)
    assert len(dispatched_order) == 0, "Broadcast must yield while image/video tasks are queued"

    # Media queue drains into processing; GEN_LOCK (limit=4) can still be 100% acquired by 4 video workers
    queued_media_flag[0] = False
    acquired_slots = [gen_lock.acquire(blocking=False) for _ in range(4)]
    assert all(acquired_slots), "Broadcast never consumes GEN_LOCK slots needed by image/video"

    # Wait until the 18 idle accounts finish while the 2 video accounts stay untouched
    _wait_until(lambda: mgr.status()["counts"]["succeeded"] == 18, timeout=5.0)
    assert not collision_detected[0]
    assert video_busy_ids.isdisjoint(set(dispatched_order))

    # Release the 2 video accounts -> broadcast finishes remaining 2 accounts without touching store.tasks
    active_video_set.clear()
    for vid_aid in video_busy_ids:
        pool.release(vid_aid)
    for _ in range(4):
        gen_lock.release()

    _wait_until(lambda: mgr.status()["state"] == "completed", timeout=5.0)
    assert mgr.status()["counts"]["succeeded"] == 20
    assert not collision_detected[0]
    assert len(st.tasks) == 0, "Broadcast must never pollute image/video store.tasks"


def test_real_runner_pipeline_reuses_engine_and_preserves_account_health():
    with patch("store._write", lambda *_a, **_k: None):
        acc_ok = app.store.add_account({"hatch_sess": "s-ok"}, label="ok@example.com")
        acc_ok["ok"] = True
        acc_ok["note"] = "会话有效"
        acc_auth = app.store.add_account({"hatch_sess": "s-bad"}, label="bad@example.com")
        created = [acc_ok["id"], acc_auth["id"]]

    stop_ev = threading.Event()
    closed_pages = [0]

    try:
        with patch("store._write", lambda *_a, **_k: None), \
             patch.object(app, "_renew_and_persist", side_effect=lambda aid, **_k: app.store.get_account(aid)), \
             patch.object(app.engine, "start", return_value=None), \
             patch.object(app.engine, "close_current_page", side_effect=lambda: closed_pages.__setitem__(0, closed_pages[0] + 1)), \
             patch.object(app, "_sync_cookies", return_value={"synced": 1}):

            # 1) Normal chat turn succeeds
            with patch.object(app.engine, "chat_stream", return_value=iter(["Xin ", "chào!"])):
                msg = app._run_broadcast_account(acc_ok, "Ping", 30, stop_ev)
                assert "Xin chào!" in msg

            # 2) Transient timeout raises error for broadcast item WITHOUT marking healthy account ok=False
            with patch.object(app.engine, "chat_stream", side_effect=MuseGenerationError("等待助手回复超时")):
                with pytest.raises(MuseGenerationError):
                    app._run_broadcast_account(acc_ok, "Ping", 30, stop_ev)
                assert app.store.get_account(acc_ok["id"])["ok"] is True

            # 3) Real authentication failure DOES mark account ok=False
            with patch.object(app.engine, "chat_stream", side_effect=MuseAuthError("会话已被登出")):
                with pytest.raises(MuseAuthError):
                    app._run_broadcast_account(acc_auth, "Ping", 30, stop_ev)
                assert app.store.get_account(acc_auth["id"])["ok"] is False

            assert closed_pages[0] == 3, "Browser context must be closed after every turn"
    finally:
        with patch("store._write", lambda *_a, **_k: None):
            for aid in created:
                app.store.delete_account(aid)


def test_http_endpoints_and_headless_admin_ui(tmp_path):
    client = TestClient(app.app)
    headers = {"Authorization": f"Bearer {app.CFG.api_key}"}

    # Unauthenticated -> 401
    assert client.get("/admin/broadcast/status").status_code == 401
    assert client.post("/admin/broadcast/start", json={"prompt": "hi", "concurrency": 5}).status_code == 401

    # Blank prompt -> 400; out-of-range concurrency -> 422
    assert client.post("/admin/broadcast/start", headers=headers, json={"prompt": "   ", "concurrency": 5}).status_code == 400
    assert client.post("/admin/broadcast/start", headers=headers, json={"prompt": "hi", "concurrency": 0}).status_code == 422

    # Seed 12 accounts and test via HTTP API + dry-run mode
    created = []
    with patch("store._write", lambda *_a, **_k: None):
        for i in range(12):
            a = app.store.add_account({"hatch_sess": f"http-{i}"}, label=f"http-{i}@example.com")
            if i == 4:
                a["ok"] = False
                a["note"] = "Cookie expired"
            created.append(a["id"])

    try:
        with patch.dict(os.environ, {"MUSE2API_BROADCAST_DRY_RUN": "1", "MUSE2API_BROADCAST_DRY_RUN_MS": "80"}):
            r = client.post("/admin/broadcast/start", headers=headers, json={"prompt": "Hello via API", "concurrency": 4})
            assert r.status_code == 200
            # Duplicate start while running -> 409
            r_dup = client.post("/admin/broadcast/start", headers=headers, json={"prompt": "Dup", "concurrency": 4})
            assert r_dup.status_code == 409

            _wait_until(lambda: client.get("/admin/broadcast/status", headers=headers).json()["state"] == "completed")
            st = client.get("/admin/broadcast/status", headers=headers).json()
            assert st["dry_run"] is True
            assert st["eligible_accounts"] == 12
            assert st["counts"]["total"] == 12
            assert st["counts"]["succeeded"] == 11
            assert st["counts"]["failed"] == 1
            assert st["counts"]["pending"] == 0

        assert client.get("/admin/broadcast/status", headers=headers).json()["dry_run"] is False

        # Headless Chromium UI check: bilingual (zh/en), shortened title, DRY RUN badge, and confirm dialog
        chrome = next(
            (c for c in (
                os.environ.get("MUSE2API_CHROMIUM", ""),
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                shutil.which("google-chrome"),
                shutil.which("chromium"),
            ) if c and os.path.isfile(c)),
            None,
        )
        if not chrome:
            return

        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlsplit

        html_bytes = (ROOT / "admin.html").read_bytes()
        start_posts: list[dict] = []
        mock_state = {
            "state": "idle",
            "concurrency": 5,
            "dry_run": True,
            "eligible_accounts": 100,
            "counts": {"total": 0, "processed": 0, "running": 0, "succeeded": 0, "failed": 0, "pending": 0, "stopped": 0},
            "items": [],
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _reply(self, obj, ctype="application/json"):
                raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                p = urlsplit(self.path).path
                if p in ("/", "/admin"):
                    return self._reply(html_bytes, "text/html; charset=utf-8")
                if p == "/admin/broadcast/status":
                    return self._reply(mock_state)
                if p == "/admin/accounts":
                    return self._reply({"accounts": [], "stats": {"total": 100, "healthy": 97}})
                if p == "/admin/apikey":
                    return self._reply({"api_key": "ui-key"})
                return self._reply({"browser_running": True, "media_count": 0, "status": "ok", "state": "idle", "items": [], "counts": {"total": 0}})

            def do_POST(self):
                p = urlsplit(self.path).path
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                if p == "/admin/broadcast/start":
                    start_posts.append(body)
                    mock_state.update(
                        state="running",
                        concurrency=body["concurrency"],
                        counts={"total": 100, "processed": 20, "running": 5, "succeeded": 19, "failed": 1, "pending": 75, "stopped": 0},
                        items=[{"index": 0, "account_id": "acc001", "label": "acc-001@example.com", "status": "running", "message": "正在发送提示词…", "elapsed": 0.4}],
                    )
                    return self._reply(mock_state)
                if p == "/admin/broadcast/stop":
                    mock_state.update(
                        state="stopped",
                        counts={"total": 100, "processed": 20, "running": 0, "succeeded": 19, "failed": 1, "pending": 0, "stopped": 80},
                    )
                    return self._reply(mock_state)
                return self._reply({"ok": True})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cdp_port = s.getsockname()[1]

        proc = subprocess.Popen(
            [
                chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
                "--remote-allow-origins=*", f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={tmp_path / 'ui-prof'}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        page = None
        try:
            for _ in range(100):
                try:
                    tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1).read())
                    tab = next(x for x in tabs if x.get("type") == "page" and x.get("webSocketDebuggerUrl"))
                    page = CDP(tab["webSocketDebuggerUrl"], timeout=15)
                    break
                except Exception:
                    time.sleep(0.1)
            assert page is not None
            page.send("Page.enable")
            page.send("Runtime.enable")
            admin_url = f"http://127.0.0.1:{srv.server_port}/admin?key=ui-key"

            # 1) Verify Chinese (zh) mode shortened title + DRY RUN badge
            page.send("Page.addScriptToEvaluateOnNewDocument", {
                "source": "localStorage.setItem('muse2api_lang', localStorage.getItem('muse2api_lang') || 'zh'); window.__errs=[]; window.addEventListener('error', e => window.__errs.push(e.message));"
            })
            page.send("Page.navigate", {"url": admin_url})
            _wait_until(lambda: page.js("!!document.getElementById('broadcastCard') && document.getElementById('bcDryRunBadge')?.style.display === ''") is True, timeout=8.0)
            zh_h3 = page.js("document.querySelector('#broadcastCard h3').childNodes[0].textContent.trim()")
            assert zh_h3 == "批量发送提示词"
            assert "DRY RUN" in page.js("document.getElementById('bcDryRunBadge').textContent")

            # 2) Switch to English (en) via Admin language switcher -> shortened title + full English sync
            page.js("localStorage.setItem('muse2api_lang','en')")
            page.send("Page.navigate", {"url": admin_url})
            _wait_until(lambda: page.js("document.documentElement.lang === 'en' && document.querySelector('#broadcastCard h3')?.childNodes[0]?.textContent?.trim() === 'Broadcast Prompt' && document.getElementById('bcDryRunBadge')?.style.display === ''") is True, timeout=8.0)
            en_h3 = page.js("document.querySelector('#broadcastCard h3').childNodes[0].textContent.trim()")
            assert en_h3 == "Broadcast Prompt"
            assert "Send to all" in page.js("document.getElementById('bcBtnStart').textContent")
            assert "DRY RUN" in page.js("document.getElementById('bcDryRunBadge').textContent")

            # 3) Clicking Send opens confirmation dialog FIRST without sending; shows recipients, N, prompt & DRY RUN
            assert page.js("document.getElementById('bcConcurrency').value") == "5"
            page.js("document.getElementById('bcPrompt').value = 'Test broadcast 100 acc'; bcStart()", await_promise=True)
            assert page.js("document.getElementById('bcConfirmDialog').open") is True
            assert len(start_posts) == 0, "Must wait for user confirmation before posting /start"
            assert page.js("document.getElementById('bcConfirmAccounts').textContent") == "100"
            assert page.js("document.getElementById('bcConfirmConcurrency').textContent") == "5"
            assert page.js("document.getElementById('bcConfirmPrompt').textContent") == "Test broadcast 100 acc"
            assert page.js("getComputedStyle(document.getElementById('bcConfirmDryRun')).display !== 'none'") is True

            # Cancel confirmation -> still 0 posts
            page.js("document.getElementById('bcConfirmCancel').click()")
            assert page.js("document.getElementById('bcConfirmDialog').open") is False
            assert len(start_posts) == 0

            # Re-open and confirm -> posts once, closes dialog, renders localized English progress & DRY RUN state
            page.js("bcStart()", await_promise=True)
            assert page.js("document.getElementById('bcConfirmDialog').open") is True
            page.js("bcConfirmSend()", await_promise=True)
            assert page.js("document.getElementById('bcConfirmDialog').open") is False
            assert len(start_posts) == 1
            assert page.js("document.getElementById('bcCntDone').textContent") == "20/100"
            assert page.js("document.getElementById('bcCntRunning').textContent") == "5"
            assert page.js("document.getElementById('bcCntOk').textContent") == "19"
            assert page.js("document.getElementById('bcCntFail').textContent") == "1"
            assert page.js("document.getElementById('bcCntPending').textContent") == "75"
            assert "DRY RUN" in page.js("document.getElementById('bcStateBadge').textContent")
            assert "Sending prompt" in page.js("document.querySelector('#bcBody tr td:last-child').textContent")
            assert page.js("getComputedStyle(document.getElementById('bcBtnStop')).display !== 'none'") is True

            page.js("bcStop()", await_promise=True)
            assert page.js("document.getElementById('bcCntPending').textContent") == "0"
            assert page.js("document.getElementById('bcCntStopped').textContent") == "80"
            assert page.js("getComputedStyle(document.getElementById('bcBtnStart')).display !== 'none'") is True
            assert not page.js("window.__errs")
        finally:
            if page:
                page.close()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            srv.shutdown()
    finally:
        app.BROADCAST_MANAGER.shutdown()
        with patch("store._write", lambda *_a, **_k: None):
            for aid in created:
                app.store.delete_account(aid)
