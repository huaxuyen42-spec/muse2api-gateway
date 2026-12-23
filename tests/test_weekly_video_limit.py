"""Offline regressions for MUSE_WEEKLY_VIDEO_LIMIT_HANDLING on Muse Gateway:
- Verbatim EN/VI/ZH weekly & 7-day video limit recognition vs 24h limit vs token quota vs policy/region refusal.
- Fast-fail (~4s) in _wait_attachment instead of 600s TIMEOUT, including system banner & Scheduled Task replies.
- Scheduled Task detection ("View scheduled task", "hẹn chạy lại", "cứ 3 giờ thử một lần") without clicking/deleting DOM.
- Per-account video_limit_kind / video_limit_until / video_scheduled_task metadata without blocking image tasks or auto-rotating pinned accounts.
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="m2a-wklim-"))
os.environ.setdefault("MUSE2API_KEY", "test-wklim-key")

import app
import engine as engine_mod
from engine import MuseEngine, MuseModelRefusalError, MuseQuotaError, MuseVideoLimitError


REAL_EN_WEEKLY = (
    "Muse: You’ve reached your weekly video generation limit. "
    "Upgrade now to create more videos. Upgrade"
)
REAL_VI_WEEKLY_SCHED = (
    "Bản này trùng đúng yêu cầu vali JOYWAY TROP 005 bạn gửi lúc 11:40 — cùng 2 ảnh và lời thoại, "
    "đang bị chặn bởi giới hạn tạo video trong 7 ngày. Mình giữ nguyên một hẹn chạy lại duy nhất, "
    "không tạo hẹn trùng: thử lại từ khoảng 16:10 hôm nay, cứ 3 giờ thử một lần."
)
REAL_VI_WEEKLY_PLAIN = (
    "Bạn đã chạm giới hạn tạo video hàng tuần trên tài khoản này. Vui lòng nâng cấp gói hoặc chờ hạn mức mở lại."
)
REAL_ZH_WEEKLY = "您本周的视频生成次数已用完，升级套餐可继续生成更多视频。"

REAL_VI_DAILY_SCHED = (
    "Video gói xông Phong Vân vẫn chưa tạo được — giới hạn tạo video 24 giờ vẫn chưa mở lại nên bị chặn trước khi bắt đầu. "
    "Hẹn tự chạy lại từ 8:30 sáng mai (13-12), cứ 3 giờ thử một lần bằng đúng 2 ảnh và kịch bản này."
)
REAL_VI_SCHED_CARD_COUNTRY_PRODUCT = (
    "Chạy lại video Top Country bản 3 Scheduled task Tự chạy lại video Top Country 10s "
    "khi giới hạn tạo video mở lại và giao vào chat này. View scheduled task"
)
REAL_POLICY_CONFLICT = (
    "生成前发现一处冲突，我先暂停了，避免视频凭空生成面霜。台词说的是面霜锁水，但两张参考图只有精华瓶。"
)
REAL_VI_REGION = (
    "Hệ thống vừa báo tạo video hiện không khả dụng ở quốc gia/khu vực hiện tại."
)


def test_error_code_distinguishes_weekly_24h_quota_region_and_policy():
    for sample in (REAL_EN_WEEKLY, REAL_VI_WEEKLY_SCHED, REAL_VI_WEEKLY_PLAIN, REAL_ZH_WEEKLY):
        exc = MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {sample}")
        assert app.video_error_code(exc, sent=True) == "WEEKLY_VIDEO_LIMIT", sample
        assert MuseEngine._media_status_pending(sample) is False

    for daily in (REAL_VI_DAILY_SCHED, REAL_VI_SCHED_CARD_COUNTRY_PRODUCT,
                  "You have reached your daily video generation limit."):
        exc = MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {daily}")
        # Even when product name contains "Country" ("Top Country"), limit + scheduled task wins over REFUSAL_REGION!
        assert app.video_error_code(exc, sent=True) == "LIMIT_REACHED", daily
        assert MuseEngine._media_status_pending(daily) is False

    assert app.video_error_code(MuseQuotaError("账号额度不足"), sent=True) == "QUOTA_EXHAUSTED"
    assert app.video_error_code(MuseModelRefusalError(REAL_VI_REGION), sent=True) == "REFUSAL_REGION"
    assert app.video_error_code(MuseModelRefusalError(REAL_POLICY_CONFLICT), sent=True) == "REFUSAL_POLICY"
    assert app.video_error_code(RuntimeError("等待生成超时"), sent=True) == "TIMEOUT"
    assert app.video_error_code(RuntimeError("unexpected"), sent=True) == "UNKNOWN_AFTER_SEND"
    assert app.video_error_code(MuseVideoLimitError(REAL_EN_WEEKLY, limit_kind="WEEKLY_VIDEO_LIMIT"), sent=False) == "NOT_SENT"


def test_scheduled_task_detection_across_vi_en_zh():
    assert MuseEngine.scheduled_task_detected(REAL_VI_WEEKLY_SCHED) is True
    assert MuseEngine.scheduled_task_detected(REAL_VI_DAILY_SCHED) is True
    assert MuseEngine.scheduled_task_detected(REAL_VI_SCHED_CARD_COUNTRY_PRODUCT) is True
    assert MuseEngine.scheduled_task_detected("Scheduled task created: retry video every 3 hours.") is True
    assert MuseEngine.scheduled_task_detected(REAL_EN_WEEKLY) is False
    assert MuseEngine.scheduled_task_detected(REAL_POLICY_CONFLICT) is False


def test_wait_attachment_fast_fails_on_weekly_limit_reply_and_system_banner():
    eng = MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    now_box = [1000.0]

    def fake_time():
        return now_box[0]

    def fake_sleep(dt):
        now_box[0] += dt

    # Case 1: Agent bubble replies with Vietnamese 7-day limit + 3h scheduled retry -> fast-fails in <6s (never 600s)!
    eng.page = SimpleNamespace(js=lambda script: json.dumps({
        "cnt": 1, "txt": REAL_VI_WEEKLY_SCHED, "stop": False, "tail": REAL_VI_WEEKLY_SCHED,
        "path": "/thread/abc", "href": "https://muse.ai/thread/abc",
    }) if "hatch-chat-groupable-bubble" in script else "[]")
    with patch.object(eng, "_scroll_bottom"), patch.object(engine_mod.time, "time", side_effect=fake_time), \
         patch.object(engine_mod.time, "sleep", side_effect=fake_sleep):
        t0 = now_box[0]
        with pytest.raises(MuseVideoLimitError) as cm:
            eng._wait_attachment("", timeout=600, expect="video", base_agent_cnt=0, base_att_cnt=0, one_send=True)
        elapsed = now_box[0] - t0
    assert elapsed < 10.0, f"Must fast-fail, took {elapsed}s"
    assert cm.value.limit_kind == "WEEKLY_VIDEO_LIMIT"
    assert cm.value.scheduled_task is True

    # Case 2: System banner outside agent bubbles (cnt == base_agent_cnt) -> also fast-fails!
    eng.page = SimpleNamespace(js=lambda script: json.dumps({
        "cnt": 0, "txt": "", "stop": False, "tail": REAL_EN_WEEKLY, "banner": REAL_EN_WEEKLY,
        "path": "/thread/abc", "href": "https://muse.ai/thread/abc",
    }) if "hatch-chat-groupable-bubble" in script else "[]")
    with patch.object(eng, "_scroll_bottom"), patch.object(engine_mod.time, "time", side_effect=fake_time), \
         patch.object(engine_mod.time, "sleep", side_effect=fake_sleep):
        with pytest.raises(MuseVideoLimitError) as cm2:
            eng._wait_attachment("", timeout=600, expect="video", base_agent_cnt=0, base_att_cnt=0, one_send=True)
    assert cm2.value.limit_kind == "WEEKLY_VIDEO_LIMIT"
    assert cm2.value.scheduled_task is False


def test_store_video_limit_persists_across_reload_without_disabling_account_or_images():
    aid = app.store.add_account({"hatch_sess": "s-wk"}, label="wk-acc", cookies_exp={})["id"]
    try:
        until = int(time.time()) + 7 * 24 * 3600
        app.store.record_video_limit(aid, "WEEKLY_VIDEO_LIMIT", until, reset_known=False, scheduled_task=True)

        # Reload a fresh Store from disk to prove persistence across restart
        reloaded = app.Store(app.CFG)
        pub = next(a for a in reloaded.list_accounts() if a["id"] == aid)
        assert pub["enabled"] is True and pub["essential_ok"] is True
        assert pub["video_limit_kind"] == "WEEKLY_VIDEO_LIMIT"
        assert pub["video_limit_until"] == until
        assert pub["video_limit_reset_known"] is False
        assert pub["video_scheduled_task"] is True

        # Image / chat account lookup still sees the account enabled & healthy!
        raw_acc = reloaded.get_account(aid)
        assert raw_acc["enabled"] is True and raw_acc.get("ok") is not False

        # Once a video genuinely succeeds after limit reopens, clear_video_limit wipes the restriction
        app.store.clear_video_limit(aid)
        pub_cleared = next(a for a in app.store.list_accounts() if a["id"] == aid)
        assert pub_cleared["video_limit_kind"] is None and pub_cleared["video_limit_until"] is None
        assert pub_cleared["video_scheduled_task"] is False
    finally:
        app.store.delete_account(aid)
