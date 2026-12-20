"""Offline tests for MUSE_VIDEO_PERFORMANCE_DEV on Gateway DEV:
1. Anonymized real 18/12 VI / ZH / EN 7-day weekly video limit recognition vs
   24h daily limit, standalone video_daily_budget_exhausted, content policy refusal,
   region refusal, and benign mentions of 7 days.
2. Stage timing milestones (page_ready, attach, send, wait_result, extract) logged
   by task_id & opaque account_id without extra tasks.json rewrites and without
   leaking prompt, email, cookie, token, or image data.
"""
import json
import logging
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
os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="m2a-vperf-"))
os.environ.setdefault("MUSE2API_KEY", "test-wklim-key")

import app
import engine as engine_mod
from engine import MuseEngine, MuseModelRefusalError, MuseVideoLimitError


# Anonymized real responses from 18/12 that were previously misclassified as REFUSAL_POLICY
ANON_WEEKLY_7D_SAMPLES = (
    # Chinese subject-first phrasing (13 occurrences on 18/12)
    "这次没能生成：视频生成额度已达过去 7 天的上限，暂时无法产出成片。您的 2 张参考图、三段分镜和原台词已保存，额度恢复后可直接按原规格重新生成，无需重发。",
    "这条产品视频没生成出文件：最近 7 天的视频额度已达上限，不是 brief 冲突，也不是内容被拒。",
    "这次没能生成：已达到近 7 天的视频生成上限，暂时无法再生成这条 9:16、10 秒的视频。",
    # Vietnamese "7 ngày gần nhất ... đã hết / vẫn đã hết / vẫn chưa mở lại / chưa mở lại"
    "Mình vừa thử tạo lại nhưng hạn mức video trong 7 ngày gần nhất vẫn đã hết, nên chưa có file MP4 để gửi.",
    "Video sản phẩm A chưa tạo được lần này — hạn mức tạo video trong 7 ngày gần nhất đã hết, nên chưa có file MP4 để gửi.",
    "Video sản phẩm B chưa tạo được lần này — hạn mức tạo video trong 7 ngày gần nhất vẫn đã hết, nên chưa có file MP4 để gửi.",
    "Video chưa tạo được vì giới hạn tạo video trong 7 ngày gần nhất đã hết. Mình đã lưu sẵn đúng brief và 2 ảnh tham chiếu.",
    "Video sản phẩm C chưa tạo được vì giới hạn tạo video trong 7 ngày gần nhất vẫn chưa mở lại, nên chưa có MP4.",
    "Video sản phẩm D vẫn chưa tạo được vì giới hạn tạo video trong 7 ngày gần nhất chưa mở lại, nên chưa có MP4.",
    # Vietnamese "7 ngày vẫn đang hết / vẫn đang chạm"
    "Video sản phẩm E này chưa tạo được — giới hạn tạo video 7 ngày vẫn đang hết, hệ thống không báo thời điểm mở lại nên chưa có file MP4.",
    "Video sản phẩm F này chưa tạo được — giới hạn tạo video trong 7 ngày vẫn đang chạm, nên chưa có file để gửi bạn.",
    "Chưa tạo được video sản phẩm G lần này vì giới hạn tạo video 7 ngày vẫn đang hết.",
    # English "Your video limit for the last 7 days has been reached" (quoted or standalone)
    "Video sản phẩm H chưa tạo được — lần tạo ảnh-sang-video duy nhất bị trả lỗi hạn mức 7 ngày đã hết (“Your video limit for the last 7 days has been reached”), nên không có file nào.",
    "Your video limit for the last 7 days has been reached.",
    "The video generation quota for the past 7 days is exhausted.",
    # Newly discovered Production samples (MUSE_VIDEO_LIMIT_DETECTION_HARDENING)
    "Video sản phẩm I chưa tạo được vì tài khoản vẫn bị giới hạn tạo video trong 7 ngày, chưa có file MP4.",
    "这次没有产出成片：请求被 7 天视频生成额度上限拦截了，素材与原台词已保留。",
    "You've reached your weekly video generation limit.\n   Upgrade now to create more videos.",
)

DAILY_LIMIT_SAMPLES = (
    "You have reached your daily video generation limit.",
    "Giới hạn tạo video 24 giờ vẫn chưa mở lại nên bị chặn trước khi bắt đầu.",
    "今日视频生成额度已用完，请明天再试。",
)

NON_WEEKLY_LIMIT_SAMPLES = (
    # Standalone daily budget token is NOT sufficient to conclude 7-day weekly limit
    "Error: video_daily_budget_exhausted",
    "Upstream error code: video_daily_budget_exhausted (no 7-day reset info).",
    # Benign mentions of 7 days in product copy / conversational replies
    "Ok, đang tạo video dọc 9:16 giới thiệu chính sách đổi trả trong 7 ngày gần nhất cho sản phẩm này nhé.",
    "Sản phẩm hỗ trợ dùng thử 7 ngày miễn phí, đang dựng video 10 giây từ 2 ảnh tham chiếu.",
    "正在为您生成 7 天护肤打卡挑战的 9:16 产品视频，请稍候。",
    "Creating a 7-day workout transformation video from your reference photos.",
    # Content / brief conflict refusal
    "生成前发现一处冲突，我先暂停了，避免视频凭空生成面霜。台词说的是面霜锁水，但两张参考图只有精华瓶。",
)

REGION_SAMPLES = (
    "Hệ thống vừa báo tạo video hiện không khả dụng ở quốc gia/khu vực hiện tại.",
    "Video generation is not available in your region.",
)


@pytest.mark.parametrize("sample", ANON_WEEKLY_7D_SAMPLES)
def test_anonymized_18_12_weekly_7d_samples_classify_as_weekly_video_limit(sample):
    kind, _ = MuseEngine.detect_video_limit_text(sample)
    assert kind == "WEEKLY_VIDEO_LIMIT", sample
    exc = MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {sample}")
    assert app.video_error_code(exc, sent=True) == "WEEKLY_VIDEO_LIMIT", sample
    assert MuseEngine._media_status_pending(sample) is False


def test_daily_policy_region_and_benign_7d_mentions_are_not_misclassified_as_weekly():
    for daily in DAILY_LIMIT_SAMPLES:
        exc = MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {daily}")
        assert app.video_error_code(exc, sent=True) == "LIMIT_REACHED", daily

    for region in REGION_SAMPLES:
        exc = MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {region}")
        assert app.video_error_code(exc, sent=True) == "REFUSAL_REGION", region

    for sample in NON_WEEKLY_LIMIT_SAMPLES:
        kind, _ = MuseEngine.detect_video_limit_text(sample)
        assert kind != "WEEKLY_VIDEO_LIMIT", f"Must not classify as WEEKLY_VIDEO_LIMIT: {sample}"
        exc = MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {sample}")
        assert app.video_error_code(exc, sent=True) != "WEEKLY_VIDEO_LIMIT", sample


def test_wait_attachment_fast_fails_on_newly_covered_18_12_weekly_phrases():
    eng = MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    now_box = [2000.0]
    sample = ANON_WEEKLY_7D_SAMPLES[0]
    eng.page = SimpleNamespace(js=lambda script: json.dumps({
        "cnt": 1, "txt": sample, "stop": False, "tail": sample,
        "path": "/thread/abc", "href": "https://muse.ai/thread/abc",
    }) if "hatch-chat-groupable-bubble" in script else "[]")
    with patch.object(eng, "_scroll_bottom"), \
         patch.object(engine_mod.time, "time", side_effect=lambda: now_box[0]), \
         patch.object(engine_mod.time, "sleep", side_effect=lambda dt: now_box.__setitem__(0, now_box[0] + dt)):
        t0 = now_box[0]
        with pytest.raises(MuseVideoLimitError) as cm:
            eng._wait_attachment("", timeout=600, expect="video", base_agent_cnt=0, base_att_cnt=0, one_send=True)
    assert (now_box[0] - t0) < 10.0
    assert cm.value.limit_kind == "WEEKLY_VIDEO_LIMIT"


def test_gateway_stage_timing_logs_by_id_without_extra_task_writes_or_sensitive_data(tmp_path, caplog):
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    eng = MuseEngine(SimpleNamespace(
        profile_dir=str(tmp_path), data_dir=str(tmp_path), media_dir=str(media_dir), login_wait=1,
    ))
    eng._ensure_local().task_id = "task_1234567890abcdef1234"
    secret_prompt = "SECRET_PROMPT_DO_NOT_LOG_9911"
    secret_cookie = "SECRET_COOKIE_VALUE_8822"
    secret_ref = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"v" * 2048

    write_calls = []
    orig_update = app.store.update_task

    def spy_update(*args, **kwargs):
        write_calls.append((args, kwargs))
        return orig_update(*args, **kwargs)

    with patch.object(app.store, "update_task", side_effect=spy_update), \
         patch.object(eng, "ensure_page"), \
         patch.object(eng, "reset_thread"), \
         patch.object(eng, "_scroll_bottom"), \
         patch.object(eng, "_attach_images", return_value={"dir": str(tmp_path / "up"), "hashes": set()}), \
         patch.object(eng, "attachments", return_value=[]), \
         patch.object(eng, "_agent_count", return_value=0), \
         patch.object(eng, "_send", return_value="clicked"), \
         patch.object(eng, "_wait_attachment", return_value={"vSrc": "blob:https://muse.ai/1", "w": 720, "h": 1280, "tid": "att1"}), \
         patch.object(eng, "extract_bytes", return_value=(fake_mp4, "video/mp4", "blob:https://muse.ai/1")), \
         caplog.at_level(logging.INFO):
        res = eng.generate(
            {"hatch_sess": secret_cookie},
            secret_prompt,
            expect="video",
            timeout=120,
            account_id="acc123456789",
            reference_images=[secret_ref],
        )

    assert res["kind"] == "video"
    # Stage instrumentation inside engine.generate must NOT trigger tasks.json updates
    assert write_calls == []

    timing_logs = [rec.getMessage() for rec in caplog.records if "muse_stage_timing" in rec.getMessage()]
    assert len(timing_logs) == 1
    line = timing_logs[0]
    assert "task=task_1234567890abcdef1234" in line
    assert "account_id=acc123456789" in line
    for milestone in ("page_ms=", "attach_ms=", "send_ms=", "wait_ms=", "extract_ms="):
        assert milestone in line, f"Missing {milestone} in {line}"
    for forbidden in (secret_prompt, secret_cookie, secret_ref, "@"):
        assert forbidden not in line


def test_english_banner_outside_1200_char_tail_or_auto_dismissed_still_reports_weekly_limit():
    """Root cause regression: when a >1200-char prompt + conversational bubble pushes the
    English UI banner outside `innerText.slice(-1200)` (or the toast banner auto-dismisses
    after early polls while `has_stop` was true), Gateway must latch the banner and raise
    MuseVideoLimitError(WEEKLY_VIDEO_LIMIT) instead of falling through to REFUSAL_POLICY."""
    eng = MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    now_box = [5000.0]
    en_banner = "You've reached your weekly video generation limit.\n   Upgrade now to create more videos."
    # Generic chat reply >1200 chars that does NOT mention weekly limit in the bubble or last 1200 chars
    generic_reply = "Xin lỗi, hiện chưa thể xuất file video cho yêu cầu này. " + ("Chi tiết kịch bản đã lưu. " * 60)
    assert len(generic_reply) > 1300
    polls = [0]

    def fake_js(script):
        if "hatch-chat-groupable-bubble" not in script:
            return "[]"
        polls[0] += 1
        # Poll 1: toast banner visible in `banner` (outside `tail.slice(-1200)`) while `stop` is still True!
        # Polls 2+: toast auto-dismissed (`banner` empty) and `stop` becomes False with only `generic_reply` in bubble/tail!
        return json.dumps({
            "cnt": 1,
            "txt": generic_reply,
            "stop": polls[0] == 1,
            "tail": generic_reply[-1200:],
            "banner": en_banner if polls[0] == 1 else "",
            "path": "/thread/abc",
            "href": "https://muse.ai/thread/abc",
        })

    eng.page = SimpleNamespace(js=fake_js)
    with patch.object(eng, "_scroll_bottom"), \
         patch.object(engine_mod.time, "time", side_effect=lambda: now_box[0]), \
         patch.object(engine_mod.time, "sleep", side_effect=lambda dt: now_box.__setitem__(0, now_box[0] + dt)):
        with pytest.raises(MuseVideoLimitError) as cm:
            eng._wait_attachment("", timeout=600, expect="video", base_agent_cnt=0, base_att_cnt=0, one_send=True)
    assert cm.value.limit_kind == "WEEKLY_VIDEO_LIMIT"
    assert app.video_error_code(cm.value, sent=True) == "WEEKLY_VIDEO_LIMIT"


def test_new_zh_scheduled_task_phrases_detected_without_false_positive_on_passive_can_retry():
    assert MuseEngine.scheduled_task_detected("已加入每日自动重试队列，恢复后自动交付。") is True
    assert MuseEngine.scheduled_task_detected("素材已保存，额度恢复后会直接按原规格重新生成。") is True
    # Passive "可直接按..." ("you can regenerate directly") is NOT an active background Scheduled Task
    assert MuseEngine.scheduled_task_detected("您的参考图已保存，额度恢复后可直接按原规格重新生成，无需重发。") is False


@pytest.mark.parametrize('source', ['old_banner', 'user_prompt', 'old_reply'])
@pytest.mark.parametrize('banner', [
    "You've reached your weekly video generation limit. Upgrade now to create more videos.",
    'Bạn đã đạt giới hạn tạo video hàng tuần. Hãy nâng cấp ngay để tạo nhiều video hơn.',
    '您本周的视频生成次数已用完，升级套餐可继续生成更多视频。',
])
def test_stale_weekly_text_cannot_fail_new_successful_video(source, banner):
    eng = MuseEngine(SimpleNamespace(profile_dir=os.environ['MUSE2API_HOME'], login_wait=1))
    clock = [0.0]
    result = {'vSrc': 'blob:new', 'hasVideo': True, 'w': 720, 'h': 1280}
    eng.page = SimpleNamespace(js=lambda _: json.dumps({
        'cnt': 1, 'txt': banner if source == 'old_reply' else '', 'stop': False,
        'tail': banner, 'banner': banner if source == 'old_banner' else '',
    }))
    with patch.object(eng, '_scroll_bottom'), \
         patch.object(eng, 'attachments', side_effect=lambda: [result] if clock[0] >= 12 else []), \
         patch.object(engine_mod.time, 'time', side_effect=lambda: clock[0]), \
         patch.object(engine_mod.time, 'sleep', side_effect=lambda dt: clock.__setitem__(0, clock[0] + dt)):
        kwargs = {'baseline_banner': banner} if source == 'old_banner' else {}
        assert eng._wait_attachment('', 20, 'video', base_agent_cnt=1, one_send=True, **kwargs) == result


@pytest.mark.parametrize('text', [
    'Không hẹn chạy lại video.',
    'No scheduled task was created for this video.',
    '未创建定时任务。',
])
def test_explicitly_negated_scheduled_task(text):
    assert not MuseEngine.scheduled_task_detected(text)


@pytest.mark.parametrize('text', [
    'No scheduled task was created for this video; try again when the video limit resets.',
    'Không hẹn chạy lại video khi giới hạn tạo video mở lại.',
])
def test_negated_schedule_alone_is_not_proof_of_video_limit(text):
    assert not MuseEngine.scheduled_task_detected(text)
    assert MuseEngine.detect_video_limit_text(text)[0] == ''
