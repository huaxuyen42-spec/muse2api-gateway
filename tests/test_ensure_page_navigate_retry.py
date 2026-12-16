"""Regressions for Issue #84: two-stage Page.navigate retry in ensure_page()."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import MuseAuthError, MuseEngine, MuseProxyError


class _FakePage:
    def __init__(self, body_text=""):
        self.body_text = body_text
        self.sent = []

    def send(self, method, params=None):
        self.sent.append((method, params or {}))
        return {}

    def js(self, _script):
        return self.body_text


def _make_engine(tmp_path, login_wait=60):
    cfg = SimpleNamespace(profile_dir=str(tmp_path), data_dir=str(tmp_path), login_wait=login_wait)
    eng = MuseEngine(cfg)
    eng._last_http_renew = {"acc1": 1e12}  # Skip HTTP renew in unit test
    return eng


def test_stalled_first_navigate_retries_second_stage_and_succeeds(tmp_path):
    eng = _make_engine(tmp_path, login_wait=60)
    page = _FakePage("")
    waits = []
    ready_seq = iter([False, True])

    def fake_wait(_p, timeout):
        waits.append(timeout)
        eng._ensure_local().composer_state = "missing"
        return next(ready_seq)

    with patch.object(eng, "_open_page", return_value=page), \
         patch.object(eng, "_apply_cookies"), \
         patch.object(eng, "_wait_ws_ready", side_effect=fake_wait):
        got = eng.ensure_page({"hatch_sess": "s1"}, account_id="acc1")

    assert got is page
    assert waits == [30.0, 30.0]
    assert page.sent == [
        ("Page.navigate", {"url": "https://muse.ai/thread/new"}),
        ("Page.navigate", {"url": "https://muse.ai/thread/new"}),
    ]


def test_hydrating_first_navigate_uses_reload_on_second_stage(tmp_path):
    eng = _make_engine(tmp_path, login_wait=60)
    page = _FakePage("")
    ready_seq = iter([False, True])

    def fake_wait(_p, timeout):
        eng._ensure_local().composer_state = "hydrating"
        return next(ready_seq)

    with patch.object(eng, "_open_page", return_value=page), \
         patch.object(eng, "_apply_cookies"), \
         patch.object(eng, "_wait_ws_ready", side_effect=fake_wait):
        got = eng.ensure_page({"hatch_sess": "s1"}, account_id="acc1")

    assert got is page
    assert page.sent == [
        ("Page.navigate", {"url": "https://muse.ai/thread/new"}),
        ("Page.reload", {"ignoreCache": True}),
    ]


def test_signed_out_and_proxy_errors_fast_fail_without_stage_2_retry(tmp_path):
    # Case 1: Signed-out login screen -> fast-fail MuseAuthError after stage 1
    eng1 = _make_engine(tmp_path, login_wait=60)
    page1 = _FakePage("Sign in to Muse")
    waits1 = []
    with patch.object(eng1, "_open_page", return_value=page1), \
         patch.object(eng1, "_apply_cookies"), \
         patch.object(eng1, "_close_page"), \
         patch.object(eng1, "_wait_ws_ready", side_effect=lambda _p, timeout: (waits1.append(timeout), False)[1]):
        with pytest.raises(MuseAuthError):
            eng1.ensure_page({"hatch_sess": "s1"}, account_id="acc1")
    assert waits1 == [30.0]
    assert len(page1.sent) == 1

    # Case 2: Proxy failure -> fast-fail MuseProxyError after stage 1
    eng2 = _make_engine(tmp_path, login_wait=60)
    eng2.proxy_resolver = lambda _aid: {"server": "http://127.0.0.1:8888"}
    page2 = _FakePage("ERR_PROXY_CONNECTION_FAILED")
    waits2 = []
    with patch.object(eng2, "_open_page", return_value=page2), \
         patch.object(eng2, "_apply_cookies"), \
         patch.object(eng2, "_close_page"), \
         patch.object(eng2, "_wait_ws_ready", side_effect=lambda _p, timeout: (waits2.append(timeout), False)[1]):
        with pytest.raises(MuseProxyError):
            eng2.ensure_page({"hatch_sess": "s1"}, account_id="acc1")
    assert waits2 == [30.0]
    assert len(page2.sent) == 1
