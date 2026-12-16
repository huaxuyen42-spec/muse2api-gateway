"""Offline regression suite for native One-Tap silent 30d/90d session renewal."""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from urllib3.response import HTTPHeaderDict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="m2a-onetap-"))
os.environ.setdefault("MUSE2API_KEY", "test-only")

import app
import engine as engine_mod
from store import DEVICE_COOKIE, ONE_TAP_COOKIE, account_expiry, needs_one_tap_renewal


def make_raw_response(status_code: int, payload: dict, set_cookie_headers: list[str]) -> requests.Response:
    r = requests.Response()
    r.status_code = status_code
    r._content = json.dumps(payload).encode("utf-8")
    r.headers["Content-Type"] = "application/json"
    hdrs = HTTPHeaderDict()
    for sc in set_cookie_headers:
        hdrs.add("Set-Cookie", sc)
    r.raw = SimpleNamespace(headers=hdrs)
    return r


def test_account_expiry_and_due_thresholds():
    now = 1_900_000_000
    # When hatch_sess expires in 4h while hatch_vml has 48h, account_expiry reflects the true 4h cliff.
    ce_cliff = {"hatch_vml": now + 48 * 3600, "hatch_sess": now + 4 * 3600}
    assert account_expiry(ce_cliff, now) == now + 4 * 3600

    ck = {"hatch_sess": "s1", ONE_TAP_COOKIE: "ot1", DEVICE_COOKIE: "dev1"}
    ce_fresh = {
        "hatch_vml": now + 48 * 3600,
        "hatch_sess": now + 28 * 86400,
        DEVICE_COOKIE: now + 28 * 86400,
        ONE_TAP_COOKIE: now + 80 * 86400,
    }
    assert needs_one_tap_renewal(ck, ce_fresh, now) is False
    assert needs_one_tap_renewal(ck, {**ce_fresh, "hatch_sess": now + 14 * 86400}, now) is True
    assert needs_one_tap_renewal(ck, {**ce_fresh, DEVICE_COOKIE: now + 8 * 3600}, now) is True
    assert needs_one_tap_renewal(ck, {**ce_fresh, ONE_TAP_COOKIE: now + 7 * 3600}, now) is True
    assert needs_one_tap_renewal(ck, {**ce_fresh, ONE_TAP_COOKIE: now - 10}, now) is False


def test_proactive_and_reactive_401_onetap_renewal():
    now = int(time.time())
    calls = []

    def fake_post(url, headers=None, data=None, **kw):
        calls.append(("POST", url, headers.get("Cookie", ""), headers.get("X-Hatch-CSRF-Token"), kw.get("proxies")))
        if url.endswith("/api/auth/native/restart"):
            assert "hatch_sess=" not in headers.get("Cookie", "")
            assert f"{ONE_TAP_COOKIE}=ot-old" in headers.get("Cookie", "")
            return make_raw_response(201, {
                "csrf_token": "csrf-123",
                "flow_state": "started",
                "saved_accounts": [{
                    "saved_account_id": "pfbid-abc",
                    "display_label": "u***@gmail.com",
                    "one_tap_available": True,
                }],
            }, [
                "hatch_native_auth_csrf=; Max-Age=0; Path=/; Domain=.muse.ai; HttpOnly; Secure",
                "hatch_native_auth_csrf=csrf-cookie; Max-Age=600; Path=/; SameSite=Strict; HttpOnly; Secure",
                f"{DEVICE_COOKIE}=dev-new; Max-Age=2592000; Path=/; SameSite=Strict; HttpOnly; Secure",
            ])
        if url.endswith("/api/auth/native/one-tap-login"):
            body = json.loads(data or "{}")
            assert body["saved_account_id"] == "pfbid-abc"
            assert headers.get("X-Hatch-CSRF-Token") == "csrf-123"
            return make_raw_response(200, {"redirect_to": "/"}, [
                "hatch_sess=; Max-Age=0; Path=/; Domain=.muse.ai; HttpOnly; Secure",
                "hatch_sess=sess-renewed-30d; Max-Age=2592000; Path=/; HttpOnly; Secure",
                f"{ONE_TAP_COOKIE}=ot-renewed-90d; Max-Age=7776000; Path=/; SameSite=Strict; HttpOnly; Secure",
                "hatch_native_auth_csrf=; Max-Age=0; Path=/; HttpOnly; Secure",
            ])
        if url.endswith("/api/hatch/vm/wake"):
            return make_raw_response(200, {"ok": True}, [])
        raise AssertionError(f"Unexpected POST {url}")

    def fake_get(url, headers=None, **kw):
        cookie = headers.get("Cookie", "")
        calls.append(("GET", url, cookie, kw.get("proxies")))
        if "hatch_sess=sess-expired" in cookie:
            return make_raw_response(401, {"error": "unauthorized"}, [])
        assert "hatch_sess=sess-renewed-30d" in cookie
        assert "hatch_native_auth_csrf" not in cookie
        return make_raw_response(200, {"status": "assigned", "vm_id": "vm-1", "vm_state": "RUNNING"}, [
            "hatch_vml=vml-fresh-48h; Max-Age=172800; Path=/; HttpOnly; Secure",
        ])

    # 1) Reactive 401 self-healing when hatch_sess expired unexpectedly
    with patch("requests.post", side_effect=fake_post), patch("requests.get", side_effect=fake_get):
        res = engine_mod.MuseEngine.renew_session_http(
            {"hatch_sess": "sess-expired", ONE_TAP_COOKIE: "ot-old", "datr": "d1"},
            {"hatch_sess": now + 25 * 86400, ONE_TAP_COOKIE: now + 60 * 86400},
            wake_vm=False,
        )
    assert res["ok"] is True and res["one_tap_renewed"] is True
    assert res["cookies"]["hatch_sess"] == "sess-renewed-30d"
    assert res["cookies"][ONE_TAP_COOKIE] == "ot-renewed-90d"
    assert res["cookies"][DEVICE_COOKIE] == "dev-new"
    assert res["cookies"]["hatch_vml"] == "vml-fresh-48h"
    assert "hatch_native_auth_csrf" not in res["cookies"]
    assert res["cookies_exp"]["hatch_sess"] >= now + 29 * 86400
    assert res["cookies_exp"][ONE_TAP_COOKIE] >= now + 89 * 86400

    # 2) Proactive renewal before /api/session when sess < 15d
    calls.clear()
    with patch("requests.post", side_effect=fake_post), patch("requests.get", side_effect=fake_get):
        res2 = engine_mod.MuseEngine.renew_session_http(
            {"hatch_sess": "sess-aging", ONE_TAP_COOKIE: "ot-old"},
            {"hatch_sess": now + 10 * 86400, ONE_TAP_COOKIE: now + 60 * 86400},
            wake_vm=False,
        )
    assert res2["one_tap_renewed"] is True
    assert calls[0][0] == "POST" and calls[0][1].endswith("/restart")


def test_failed_onetap_never_overwrites_valid_cookies_and_never_loops():
    now = int(time.time())
    post_calls = []

    def failing_post(url, headers=None, data=None, **kw):
        post_calls.append(url)
        return make_raw_response(403, {"one_tap": "unavailable", "reason": "invalidNonce"}, [])

    def valid_session_get(url, headers=None, **kw):
        assert "hatch_sess=still-valid" in headers.get("Cookie", "")
        return make_raw_response(200, {"status": "assigned", "vm_id": "vm-1", "vm_state": "RUNNING"}, [])

    # A) Proactive renewal fails, but hatch_sess is still valid -> original cookies preserved untouched!
    orig_cookies = {"hatch_sess": "still-valid", ONE_TAP_COOKIE: "ot-keep", "datr": "d-keep"}
    orig_exp = {"hatch_sess": now + 5 * 86400, ONE_TAP_COOKIE: now + 60 * 86400}
    with patch("requests.post", side_effect=failing_post), patch("requests.get", side_effect=valid_session_get):
        res = engine_mod.MuseEngine.renew_session_http(orig_cookies, orig_exp, wake_vm=False)
    assert res["ok"] is True and res["one_tap_renewed"] is False
    assert res["cookies"] == orig_cookies
    assert res["cookies_exp"] == orig_exp
    assert len(post_calls) == 1  # tried /restart once, never looped

    # B) Reactive 401 when One-Tap token is ALREADY expired -> 0 One-Tap POSTs, immediate MuseAuthError!
    post_calls.clear()
    with patch("requests.post", side_effect=failing_post), \
         patch("requests.get", return_value=make_raw_response(401, {"error": "unauthorized"}, [])):
        with pytest.raises(engine_mod.MuseAuthError):
            engine_mod.MuseEngine.renew_session_http(
                {"hatch_sess": "dead", ONE_TAP_COOKIE: "ot-expired"},
                {"hatch_sess": now - 100, ONE_TAP_COOKIE: now - 10},
                wake_vm=False,
            )
    assert post_calls == [], "expired One-Tap token must never trigger /api/auth/native/* calls"

    # C) Reactive 401 when One-Tap token fails -> exactly 1 attempt, no second retry, stored cookies untouched!
    post_calls.clear()
    aid = app.store.add_account(
        {"hatch_sess": "dead-sess", ONE_TAP_COOKIE: "ot-revoked"},
        label="revoked-acc",
        cookies_exp={"hatch_sess": now + 20 * 86400, ONE_TAP_COOKIE: now + 60 * 86400},
    )["id"]
    before_ck = dict(app.store.get_account(aid)["cookies"])
    try:
        with patch("requests.post", side_effect=failing_post), \
             patch("requests.get", return_value=make_raw_response(401, {"error": "unauthorized"}, [])):
            with pytest.raises(engine_mod.MuseAuthError):
                app._renew_and_persist(aid, wake_vm=False, force=True)
        assert len(post_calls) == 1
        saved = app.store.get_account(aid)
        assert saved["cookies"] == before_ck, "failed renewal must not wipe stored cookies"
        assert saved["ok"] is False
    finally:
        app.store.delete_account(aid)


def test_proxy_isolation_and_407_abort_on_onetap():
    now = int(time.time())
    proxy_cfg = {"server": "http://127.0.0.1:18080"}
    seen_proxies = []

    def proxy_407_post(url, headers=None, data=None, **kw):
        seen_proxies.append(kw.get("proxies"))
        return make_raw_response(407, {}, [])

    with patch("requests.post", side_effect=proxy_407_post):
        with pytest.raises(engine_mod.MuseProxyError):
            engine_mod.MuseEngine.renew_session_http(
                {"hatch_sess": "s1", ONE_TAP_COOKIE: "ot1"},
                {"hatch_sess": now + 5 * 86400, ONE_TAP_COOKIE: now + 60 * 86400},
                wake_vm=False,
                proxy=proxy_cfg,
            )
    assert len(seen_proxies) == 1 and seen_proxies[0], "One-Tap must route strictly through the account proxy"


def test_host_prefix_cookie_cdp_injection_and_keepalive_due():
    eng = app.MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    sent = []
    page = SimpleNamespace(send=lambda method, params=None: sent.append((method, params)) or {})
    now = int(time.time())
    eng._apply_cookies(
        page,
        {"hatch_sess": "s1", ONE_TAP_COOKIE: "ot1", "hatch_native_auth_csrf": "drop-me"},
        {ONE_TAP_COOKIE: now + 86400},
    )
    set_calls = [p for m, p in sent if m == "Network.setCookie"]
    ot_calls = [p for p in set_calls if p["name"] == ONE_TAP_COOKIE]
    assert len(ot_calls) == 1
    assert "domain" not in ot_calls[0] and ot_calls[0]["url"] == "https://muse.ai/"
    assert not any(p["name"] == "hatch_native_auth_csrf" for p in set_calls)
    sess_calls = [p for p in set_calls if p["name"] == "hatch_sess"]
    assert all("expires" not in p for p in sess_calls)

    # Expired One-Tap cookie must not be injected with a fabricated future expiry
    sent.clear()
    eng._apply_cookies(page, {"hatch_sess": "s1", ONE_TAP_COOKIE: "ot-dead"}, {ONE_TAP_COOKIE: now - 5})
    assert not any(p["name"] == ONE_TAP_COOKIE for m, p in sent if m == "Network.setCookie")

    # Keepalive scheduler triggers when one_tap_due=True & ok=True, and backs off when ok=False
    orig_store = app.store

    class FakeStore:
        def list_accounts(self):
            return [
                {
                    "id": "due-ot", "label": "due-ot", "enabled": True, "ok": True,
                    "expires_at": now + 47 * 3600, "last_keepalive": now - 600,
                    "one_tap_due": True,
                },
                {
                    "id": "dead-ot", "label": "dead-ot", "enabled": True, "ok": False,
                    "expires_at": now + 47 * 3600, "last_keepalive": now - 600,
                    "one_tap_due": True,
                },
            ]

    app.store = FakeStore()
    probed = []
    try:
        with patch.object(app, "_probe_account_sync", side_effect=lambda aid, cq=False: (probed.append(aid) or {"id": aid, "ok": True})), \
             patch.object(app.asyncio, "sleep", return_value=None):
            summary = asyncio.run(app.run_keepalive_all(force=False))
        assert probed == ["due-ot"] and summary["refreshed_count"] == 1
    finally:
        app.store = orig_store


if __name__ == "__main__":
    test_account_expiry_and_due_thresholds()
    test_proactive_and_reactive_401_onetap_renewal()
    test_failed_onetap_never_overwrites_valid_cookies_and_never_loops()
    test_proxy_isolation_and_407_abort_on_onetap()
    test_host_prefix_cookie_cdp_injection_and_keepalive_due()
    print("PASS: One-Tap proactive/reactive silent renewal, proxy isolation, non-destructive failure, __Host- CDP")
