"""Offline regressions for MUSE_ACCOUNT_IMPORT_HELPER on Muse Gateway:
- Parses pasted/TXT `mail|pass|2fa|link` without ever storing or logging pass/2fa/link.
- Detects & skips duplicates (both existing in pool and repeated in input list).
- Runs strictly sequentially (1 isolated Chrome profile at a time), checks One-Tap,
  strips ephemeral auth cookies, and advances automatically.
- Verifies Pause/Resume, Skip, Retry, Clear, HTTP auth/400/409 contracts, and
  guaranteed browser + temp-profile cleanup in run_isolated_chrome_login.
"""
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="m2a-imp-"))
os.environ.setdefault("MUSE2API_KEY", "test-imp-key")

import app
import import_helper as ih
from store import ONE_TAP_COOKIE


def _wait_until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for import helper state")


def test_parse_account_lines_strips_secrets_and_flags_invalid():
    raw = (
        "\ufeff# comment line\n"
        "Alice@Example.com|SuperSecretPass123|JBSWY3DPEHPK3PXP|https://2fa.example/alice\n"
        "  bob@example.com | AnotherPass999 \n"
        "not-an-email|LeakPassShouldNotAppear|OTPSECRET\n"
        "\n"
        "carol@example.com\n"
    )
    parsed = ih.parse_account_lines(raw)
    assert len(parsed) == 4
    assert [p["email"] for p in parsed if p["valid"]] == [
        "Alice@Example.com",
        "bob@example.com",
        "carol@example.com",
    ]
    assert parsed[2]["valid"] is False
    serialized = str(parsed)
    for secret in ("SuperSecretPass123", "JBSWY3DPEHPK3PXP", "https://2fa.example/alice",
                   "AnotherPass999", "LeakPassShouldNotAppear", "OTPSECRET"):
        assert secret not in serialized


def test_sequential_import_skips_duplicates_checks_onetap_and_logs_no_secrets(caplog):
    caplog.set_level(logging.DEBUG)
    existing = app.store.add_account({"hatch_sess": "old-sess"}, label="Existing@Example.com")
    created_ids = [existing["id"]]

    active_now = [0]
    peak = [0]
    seen_order = []
    future = int(time.time()) + 60 * 86400

    def fake_runner(email, cfg, timeout, should_abort, on_capturing):
        active_now[0] += 1
        peak[0] = max(peak[0], active_now[0])
        seen_order.append(email)
        try:
            on_capturing()
            time.sleep(0.03)
            if email.lower().startswith("first@"):
                return (
                    {
                        "hatch_sess": "sess-first-token",
                        "hatch_vml": "vml-first-token",
                        ONE_TAP_COOKIE: "onetap-first-token",
                        "hatch_native_auth_csrf": "ephemeral-csrf-must-drop",
                    },
                    {"hatch_sess": future, ONE_TAP_COOKIE: future},
                )
            return ({"hatch_sess": "sess-second-token"}, {"hatch_sess": future})
        finally:
            active_now[0] -= 1

    mgr = ih.ImportHelperManager(app.store, app.CFG, runner=fake_runner)
    try:
        raw = "\n".join([
            "existing@example.com|SecretPass0|TOTP0|https://link0",
            "first@example.com|SecretPass1|TOTP1|https://link1",
            "FIRST@example.com|SecretPassDup|TOTPDup|https://linkdup",
            "second@example.com|SecretPass2|TOTP2|https://link2",
        ])
        mgr.start(text=raw, timeout=120)
        _wait_until(lambda: mgr.status()["state"] == "completed")

        st = mgr.status()
        assert peak[0] == 1, "Must run strictly sequentially (1 Chrome at a time)"
        assert seen_order == ["first@example.com", "second@example.com"]
        assert st["counts"]["imported"] == 2
        assert st["counts"]["skipped_duplicate"] == 2
        assert st["items"][0]["status"] == "skipped_duplicate"
        assert st["items"][1]["status"] == "imported" and st["items"][1]["one_tap_ready"] is True
        assert st["items"][2]["status"] == "skipped_duplicate"
        assert st["items"][3]["status"] == "imported" and st["items"][3]["one_tap_ready"] is False

        for it in (st["items"][1], st["items"][3]):
            created_ids.append(it["account_id"])
            acc = app.store.get_account(it["account_id"])
            assert "hatch_native_auth_csrf" not in acc["cookies"]

        # Verify ZERO sensitive credentials appear in status JSON or logs
        combined = str(st) + "\n" + caplog.text
        for secret in ("SecretPass0", "SecretPass1", "SecretPass2", "TOTP1", "https://link1"):
            assert secret not in combined
    finally:
        mgr.clear()
        for aid in created_ids:
            app.store.delete_account(aid)


def test_pause_resume_skip_and_retry_state_machine():
    entered = threading.Event()
    fail_once = {"u3@example.com": True}
    future = int(time.time()) + 30 * 86400
    created_ids = []

    def fake_runner(email, cfg, timeout, should_abort, on_capturing):
        if email in ("u1@example.com", "u2@example.com"):
            entered.set()
            # Wait for pause/skip signal unless resumed
            end = time.monotonic() + 2.0
            while time.monotonic() < end:
                reason = should_abort()
                if reason:
                    raise ih._ControlAbort(reason)
                if email == "u1@example.com" and fail_once.get("u1_allow"):
                    return ({"hatch_sess": "s-u1", ONE_TAP_COOKIE: "ot-u1"}, {ONE_TAP_COOKIE: future})
                time.sleep(0.02)
            raise RuntimeError("Hết thời gian chờ")
        if email == "u3@example.com" and fail_once["u3@example.com"]:
            fail_once["u3@example.com"] = False
            raise RuntimeError("Cửa sổ Chrome đã đóng trước khi hoàn tất đăng nhập.")
        return ({"hatch_sess": f"s-{email}", ONE_TAP_COOKIE: f"ot-{email}"}, {ONE_TAP_COOKIE: future})

    mgr = ih.ImportHelperManager(app.store, app.CFG, runner=fake_runner)
    try:
        mgr.start(items=["u1@example.com", "u2@example.com", "u3@example.com"])
        assert entered.wait(timeout=3.0)

        # 1) Pause while u1 is active -> u1 reverts to pending, session becomes paused
        mgr.pause()
        _wait_until(lambda: mgr.status()["state"] == "paused" and mgr.status()["items"][0]["status"] == "pending")

        # 2) Resume -> u1 completes, then u2 opens; Skip u2 -> u3 runs and fails once -> completed
        entered.clear()
        fail_once["u1_allow"] = True
        mgr.resume()
        _wait_until(lambda: mgr.status()["items"][0]["status"] == "imported")
        _wait_until(lambda: mgr.status()["items"][1]["status"] == "active")
        mgr.skip()
        _wait_until(lambda: mgr.status()["state"] == "completed")

        st = mgr.status()
        assert st["items"][0]["status"] == "imported"
        assert st["items"][1]["status"] == "skipped"
        assert st["items"][2]["status"] == "failed"

        # 3) Retry failed item u3 -> succeeds!
        mgr.retry(2)
        _wait_until(lambda: mgr.status()["state"] == "completed" and mgr.status()["items"][2]["status"] == "imported")
        st2 = mgr.status()
        assert st2["counts"]["imported"] == 2
        assert st2["counts"]["skipped"] == 1
        assert st2["counts"]["failed"] == 0
        for it in st2["items"]:
            if it["account_id"]:
                created_ids.append(it["account_id"])
    finally:
        mgr.clear()
        for aid in created_ids:
            app.store.delete_account(aid)


def test_run_isolated_chrome_login_creates_and_cleans_profile_and_waits_for_onetap():
    launched_cmds = []
    ws_calls = []
    ws_closed = []
    autofill_calls = []
    poll_count = [0]
    future = int(time.time()) + 90 * 86400

    class FakeProc:
        def __init__(self, cmd, **_kw):
            launched_cmds.append(cmd)
            self._done = False
        def poll(self):
            return 0 if self._done else None
        def wait(self, timeout=None):
            self._done = True
            return 0
        def terminate(self):
            self._done = True
        def kill(self):
            self._done = True

    class FakeWS:
        def __init__(self, url, timeout=15.0):
            self.url = url
        def call(self, method, params=None, timeout=10.0):
            ws_calls.append((method, params or {}))
            if method == "Browser.close":
                ws_closed.append("Browser.close")
            return {}
        def close(self):
            ws_closed.append("close")

    def fake_read_cookies(_ws):
        poll_count[0] += 1
        if poll_count[0] == 1:
            return {}
        if poll_count[0] == 2:
            return {"hatch_sess": {"value": "sess-val", "expires": future}}
        return {
            "hatch_sess": {"value": "sess-val", "expires": future},
            "hatch_vml": {"value": "vml-val", "expires": future},
            ONE_TAP_COOKIE: {"value": "ot-val", "expires": future},
        }

    def fake_autofill(port, email):
        autofill_calls.append((port, email))
        return "filled"

    capturing_called = [False]
    mailbox = "https://mail.example.com/inbox?token=secret-mailbox-tok"
    with patch.object(ih, "_resolve_chrome", return_value="/fake/chrome"), \
         patch.object(ih.subprocess, "Popen", side_effect=FakeProc), \
         patch.object(ih.gmc, "wait_cdp", return_value="ws://127.0.0.1:12345/devtools/browser/1"), \
         patch.object(ih.gmc, "WS", FakeWS), \
         patch.object(ih.gmc, "read_cookies", side_effect=fake_read_cookies), \
         patch.object(ih, "_try_autofill_muse_email", side_effect=fake_autofill), \
         patch.object(ih.time, "sleep"):
        cookies, expires = ih.run_isolated_chrome_login(
            "demo@example.com", app.CFG, 60,
            should_abort=lambda: None,
            on_capturing=lambda: capturing_called.__setitem__(0, True),
            mailbox_url=mailbox,
        )

    assert capturing_called[0] is True
    assert cookies["hatch_sess"] == "sess-val"
    assert cookies[ONE_TAP_COOKIE] == "ot-val"
    assert expires[ONE_TAP_COOKIE] == future
    assert "Browser.close" in ws_closed and "close" in ws_closed
    # Tab 2 opened via CDP background target, NEVER placed on OS process command line!
    assert ("Target.createTarget", {"url": mailbox, "background": True}) in ws_calls
    assert all("secret-mailbox-tok" not in arg for arg in launched_cmds[0])
    # Email autofilled exactly once (not repeatedly overwriting user input)
    assert len(autofill_calls) == 1 and autofill_calls[0][1] == "demo@example.com"

    profile_arg = next(a for a in launched_cmds[0] if a.startswith("--user-data-dir="))
    profile_dir = profile_arg.split("=", 1)[1]
    assert not os.path.exists(profile_dir), "Isolated temp Chrome profile must be removed after closing"


def test_mailbox_url_sanitization_and_no_leak_in_status_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    assert ih.sanitize_mailbox_url("https://mail.example.com/box?id=1") == "https://mail.example.com/box?id=1"
    assert ih.sanitize_mailbox_url("http://127.0.0.1:8080/mail") == "http://127.0.0.1:8080/mail"
    for bad in ("javascript:alert(1)", "file:///C:/Windows/win.ini", "chrome://settings", "ftp://x.com", "https://a b.com"):
        assert ih.sanitize_mailbox_url(bad) == ""

    seen_mailbox = []
    future = int(time.time()) + 60 * 86400
    created = []

    def fake_runner(email, cfg, timeout, should_abort, on_capturing, mailbox_url=""):
        seen_mailbox.append((email, mailbox_url))
        return ({"hatch_sess": "s-mb", ONE_TAP_COOKIE: "ot-mb"}, {ONE_TAP_COOKIE: future})

    mgr = ih.ImportHelperManager(app.store, app.CFG, runner=fake_runner)
    try:
        secret_url = "https://mail.example.com/u/token-never-log-987654"
        mgr.start(entries=[{"email": "mb@example.com", "mailbox_url": secret_url}])
        _wait_until(lambda: mgr.status()["state"] == "completed")
        st = mgr.status()
        assert seen_mailbox == [("mb@example.com", secret_url)]
        assert st["items"][0]["status"] == "imported"
        assert "token-never-log-987654" not in (str(st) + "\n" + caplog.text)
        if st["items"][0]["account_id"]:
            created.append(st["items"][0]["account_id"])
    finally:
        mgr.clear()
        for aid in created:
            app.store.delete_account(aid)


def test_autofill_verifies_after_delay_retries_once_on_wipe_and_respects_user_edits():
    now_box = [1000.0]
    future = 1000 + 90 * 86400
    calls = []

    class FakeProc:
        def __init__(self, *_a, **_kw): pass
        def poll(self): return None
        def wait(self, timeout=None): return 0
        def terminate(self): pass
        def kill(self): pass

    class FakeWS:
        def __init__(self, *_a, **_kw): pass
        def call(self, *_a, **_kw): return {}
        def close(self): pass

    def fake_sleep(dt):
        now_box[0] += dt

    def fake_read_cookies(_ws):
        # Complete login once verification cycle has run (> 7s simulated time)
        if now_box[0] >= 1008.0:
            return {
                "hatch_sess": {"value": "s-ok", "expires": future},
                "hatch_vml": {"value": "v-ok", "expires": future},
                ONE_TAP_COOKIE: {"value": "ot-ok", "expires": future},
            }
        return {}

    # Timeline: waiting_hydration -> filled -> verify(wiped) -> filled (retry 1) -> verify(verified) -> done!
    seq = iter(["waiting_hydration", "filled", "wiped", "filled", "verified"])

    def fake_autofill(port, email, mode="fill"):
        res = next(seq, "SHOULD_NOT_BE_CALLED_AGAIN")
        calls.append((mode, res, round(now_box[0] - 1000.0, 1)))
        return res

    with patch.object(ih, "_resolve_chrome", return_value="/fake/chrome"), \
         patch.object(ih.subprocess, "Popen", side_effect=FakeProc), \
         patch.object(ih.gmc, "wait_cdp", return_value="ws://127.0.0.1:12345/devtools/browser/1"), \
         patch.object(ih.gmc, "WS", FakeWS), \
         patch.object(ih.gmc, "read_cookies", side_effect=fake_read_cookies), \
         patch.object(ih, "_try_autofill_muse_email", side_effect=fake_autofill), \
         patch.object(ih.time, "time", side_effect=lambda: now_box[0]), \
         patch.object(ih.time, "sleep", side_effect=fake_sleep):
        cookies, _ = ih.run_isolated_chrome_login(
            "hydr@example.com", app.CFG, 60, should_abort=lambda: None, on_capturing=lambda: None
        )

    assert cookies["hatch_sess"] == "s-ok"
    assert [(m, r) for m, r, _ in calls] == [
        ("fill", "waiting_hydration"),
        ("fill", "filled"),
        ("verify", "wiped"),
        ("fill", "filled"),
        ("verify", "verified"),
    ]
    # Verify >= 2.5s elapsed between fill and verify
    assert calls[2][2] - calls[1][2] >= 2.5
    assert calls[4][2] - calls[3][2] >= 2.5


def test_http_import_helper_routes_and_auth():
    client = TestClient(app.app)
    headers = {"Authorization": f"Bearer {app.CFG.api_key}"}

    assert client.get("/admin/import-helper/status").status_code == 401
    r0 = client.get("/admin/import-helper/status", headers=headers)
    assert r0.status_code == 200 and r0.json()["state"] == "idle"

    r_empty = client.post("/admin/import-helper/start", headers=headers, json={"items": []})
    assert r_empty.status_code == 400

    # Existing duplicate only -> completes immediately without launching Chrome
    ex = app.store.add_account({"hatch_sess": "s-http"}, label="dup-http@example.com")
    try:
        r_dup = client.post("/admin/import-helper/start", headers=headers,
                            json={"items": ["dup-http@example.com"]})
        assert r_dup.status_code == 200
        body = r_dup.json()
        assert body["state"] == "completed"
        assert body["counts"]["skipped_duplicate"] == 1
        r_clear = client.post("/admin/import-helper/clear", headers=headers)
        assert r_clear.status_code == 200 and r_clear.json()["state"] == "idle"
    finally:
        app.store.delete_account(ex["id"])
