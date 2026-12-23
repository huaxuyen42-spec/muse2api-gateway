"""Offline reproduction & regression tests for MUSE_VIDEO_SMART_RECOVERY on Muse Gateway DEV:
1. Clip 46C v6 stall reproduction: multi-bubble turn (`bs.slice(base_agent_cnt)`) + auxiliary
   non-video attachment (`brief.md` preview image inflating `len(atts) > base_att_cnt`) must
   fast-fail in <10s instead of stalling to the 600s timeout, without aborting active renders
   or misreading older history/user prompt/sidebar.
2. Hourly (`HOURLY_VIDEO_LIMIT`), Daily (`LIMIT_REACHED`), and Weekly 7-day (`WEEKLY_VIDEO_LIMIT`)
   video limit recognition across VI / EN / ZH, including real Production subject-first phrases
   ("đã chạm giới hạn tạo video trong giờ qua", "hệ thống tạo video đã hết giới hạn trong giờ qua",
   "hệ thống tạo video đã hết giới hạn trong 7 ngày gần nhất").
3. 168-hour (7-day) weekly video cooldown (`WEEKLY_VIDEO_COOLDOWN_SEC = 168 * 3600`), separate 1h
   hourly & 24h daily windows, idempotent non-extending timestamp while active, persistence across
   Store reload, and `POST /admin/accounts/{aid}/video-limit/clear`.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="m2a-smart-rec-"))
os.environ.setdefault("MUSE2API_KEY", "test-smart-rec-key")

import app
import engine as engine_mod
from engine import (
    MuseEngine,
    MuseModelRefusalError,
    MuseServiceBusyError,
    MuseVideoLimitError,
)


def _eval_wait_js_against_bubbles(
    script: str,
    bubbles: list[str],
    *,
    stop: bool = False,
    tail: str = "",
    banner: str = "",
    path: str = "/thread/clip-46c-v6",
) -> str:
    """Simulate real browser execution of `_wait_attachment`'s status JS on `bubbles`:
    - Unpatched `engine.py` only reads `bs[bs.length-1]`.
    - Patched `engine.py` slices `bs.slice(base_agent_cnt)` so all agent bubbles of the
      current send turn are joined while older history bubbles `< base_agent_cnt` stay excluded.
    """
    import re as _re

    cnt = len(bubbles)
    last_txt = bubbles[-1].strip() if bubbles else ""
    m = _re.search(r"bs\.slice\((\d+)\)", script)
    if m:
        base_idx = int(m.group(1))
        turn_bubbles = [b.strip() for b in bubbles[base_idx:] if b and b.strip()]
        turn_txt = "\n".join(turn_bubbles)
        return json.dumps({
            "cnt": cnt,
            "txt": turn_txt if turn_bubbles else last_txt,
            "turn_txt": turn_txt,
            "stop": stop,
            "tail": tail,
            "banner": banner,
            "path": path,
            "href": f"https://muse.ai{path}",
        })
    return json.dumps({
        "cnt": cnt,
        "txt": last_txt,
        "stop": stop,
        "tail": tail,
        "banner": banner,
        "path": path,
        "href": f"https://muse.ai{path}",
    })


def test_clip_46c_v6_brief_md_preview_and_followup_bubble_fast_fails_instead_of_600s_stall():
    """Exact offline reproduction of Clip 46C v6 (batch 08bb48b8-0cce-441b-8d4f-0fe5533828bf):
    - Thread already has 1 older bubble (`base_agent_cnt = 1`).
    - Current turn produces TWO agent bubbles:
      Bubble 1: "Bạn đã chạm giới hạn tạo video trong 7 ngày nên yêu cầu đã bị hủy, chưa có file MP4."
      Bubble 2 (last): "Mình đã đính kèm brief.md. Chỉ khi bạn gửi lệnh mới sau khi giới hạn reset mình mới tạo lại."
    - Current turn ALSO attaches a `brief.md` card with a preview image (`hasVideo=False`, `videoWrapper=False`),
      inflating `len(atts)` from `base_att_cnt=0` to `1`.
    Must fast-fail with `MuseVideoLimitError(WEEKLY_VIDEO_LIMIT)` in <10s, NEVER stall 600s!
    """
    eng = MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    now_box = [10_000.0]

    bubbles = [
        "Xin chào, mình sẵn sàng hỗ trợ.",
        "Bạn đã chạm giới hạn tạo video trong 7 ngày nên lần tạo này đã hủy, không có file MP4.",
        "Mình đã lưu kịch bản vào brief.md. Chỉ khi bạn gửi lệnh mới sau khi giới hạn reset mình mới tạo lại.",
    ]
    brief_preview_att = [{
        "tid": "hatch-chat-attachment-presentation-file",
        "hasVideo": False,
        "hasImg": True,
        "videoWrapper": False,
        "src": "https://cdn.muse.ai/ previews/brief_md_preview.png",
        "vSrc": "",
        "iSrc": "https://cdn.muse.ai/previews/brief_md_preview.png",
        "w": 640,
        "h": 900,
    }]

    def fake_js(script: str) -> str:
        if "hatch-chat-groupable-bubble" not in script:
            return json.dumps(brief_preview_att)
        return _eval_wait_js_against_bubbles(
            script,
            bubbles,
            stop=False,
            tail=bubbles[-1],
            banner="",
        )

    eng.page = SimpleNamespace(js=fake_js)
    with patch.object(eng, "_scroll_bottom"), \
         patch.object(engine_mod.time, "time", side_effect=lambda: now_box[0]), \
         patch.object(engine_mod.time, "sleep", side_effect=lambda dt: now_box.__setitem__(0, now_box[0] + dt)):
        t0 = now_box[0]
        with pytest.raises(MuseVideoLimitError) as cm:
            eng._wait_attachment(
                "",
                timeout=600,
                expect="video",
                base_agent_cnt=1,
                base_att_cnt=0,
                one_send=True,
            )
        elapsed = now_box[0] - t0

    assert elapsed < 10.0, f"Clip 46C v6 stalled for {elapsed:.1f}s instead of fast-failing"
    assert cm.value.limit_kind == "WEEKLY_VIDEO_LIMIT"


def test_non_video_auxiliary_attachment_does_not_block_region_busy_or_policy_refusal():
    """When Muse returns a region refusal, 503 overload, or policy refusal alongside a non-video
    preview image / brief card, `_wait_attachment(expect='video')` must fast-fail in <20s."""
    eng = MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    aux_att = [{
        "tid": "agent-media",
        "hasVideo": False,
        "hasImg": True,
        "videoWrapper": False,
        "src": "https://cdn.muse.ai/aux-doc-thumb.webp",
        "vSrc": "",
        "iSrc": "https://cdn.muse.ai/aux-doc-thumb.webp",
        "w": 512,
        "h": 512,
    }]

    cases = [
        (
            [
                "Hệ thống vừa báo tạo video hiện không khả dụng ở quốc gia/khu vực hiện tại.",
                "Bạn có thể tải brief.md bên dưới.",
            ],
            MuseModelRefusalError,
            "REFUSAL_REGION",
        ),
        (
            [
                "视频生成服务暂时不可用（503 过载），本次未生成视频。",
                "已附上分镜草稿供参考。",
            ],
            MuseServiceBusyError,
            "SERVICE_BUSY",
        ),
        (
            [
                "生成前发现一处冲突，我先暂停了：台词说的是面霜，但参考图只有精华瓶。",
                "请确认后再发新指令。",
            ],
            MuseModelRefusalError,
            "REFUSAL_POLICY",
        ),
    ]

    for turn_bubbles, expected_exc, expected_code in cases:
        now_box = [20_000.0]

        def fake_js(script: str, tb=turn_bubbles) -> str:
            if "hatch-chat-groupable-bubble" not in script:
                return json.dumps(aux_att)
            return _eval_wait_js_against_bubbles(script, tb, stop=False, tail=tb[-1])

        eng.page = SimpleNamespace(js=fake_js)
        with patch.object(eng, "_scroll_bottom"), \
             patch.object(engine_mod.time, "time", side_effect=lambda: now_box[0]), \
             patch.object(engine_mod.time, "sleep", side_effect=lambda dt: now_box.__setitem__(0, now_box[0] + dt)):
            t0 = now_box[0]
            with pytest.raises(expected_exc) as cm:
                eng._wait_attachment("", timeout=600, expect="video", base_agent_cnt=0, base_att_cnt=0, one_send=True)
            elapsed = now_box[0] - t0
        assert elapsed < 25.0, f"{expected_code} stalled for {elapsed:.1f}s"
        assert app.video_error_code(cm.value, sent=True) == expected_code


def test_old_history_user_prompt_and_slow_active_video_render_never_false_fail():
    """Safety guard:
    1. Old agent bubbles (`< base_agent_cnt`) and `tail` (user prompt / sidebar) containing
       7-day/hourly limit text must NEVER be read as the current turn's error.
    2. A slow legitimate 240s video render (`stop=True` until 210s, then `presentation-video`
       poster mounting `<video>` until 240s) must complete cleanly without lowering the 600s timeout.
    """
    eng = MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
    now_box = [30_000.0]
    t0 = now_box[0]

    old_bubbles = [
        "Lượt cũ: hệ thống tạo video đã hết giới hạn trong 7 ngày gần nhất.",
        "Lượt cũ 2: đã chạm giới hạn tạo video trong giờ qua.",
    ]
    poison_tail = (
        "Sidebar + User Prompt: You've reached your weekly video generation limit. "
        "Hệ thống tạo video đã hết giới hạn trong giờ qua."
    )

    def fake_js(script: str) -> str:
        elapsed = now_box[0] - t0
        if "hatch-chat-groupable-bubble" not in script:
            if elapsed < 210.0:
                return "[]"
            if elapsed < 240.0:
                # Pending video presentation card (poster only, <video> mounting for 30s!)
                return json.dumps([{
                    "tid": "hatch-chat-attachment-presentation-video",
                    "hasVideo": False,
                    "hasImg": True,
                    "videoWrapper": False,
                    "src": "blob:https://muse.ai/poster-mounting",
                    "vSrc": "",
                    "iSrc": "blob:https://muse.ai/poster-mounting",
                    "w": 720,
                    "h": 1280,
                }])
            return json.dumps([{
                "tid": "hatch-chat-attachment-presentation-video",
                "hasVideo": True,
                "hasImg": True,
                "videoWrapper": True,
                "src": "blob:https://muse.ai/final-video.mp4",
                "vSrc": "blob:https://muse.ai/final-video.mp4",
                "iSrc": "blob:https://muse.ai/poster-mounting",
                "w": 720,
                "h": 1280,
            }])
        cur_bubbles = list(old_bubbles)
        if elapsed >= 5.0:
            cur_bubbles.append("Đang dựng video sản phẩm 9:16 theo kịch bản của bạn.")
        return _eval_wait_js_against_bubbles(
            script,
            cur_bubbles,
            stop=(elapsed < 210.0),
            tail=poison_tail,
            banner="",
        )

    eng.page = SimpleNamespace(js=fake_js)
    with patch.object(eng, "_scroll_bottom"), \
         patch.object(engine_mod.time, "time", side_effect=lambda: now_box[0]), \
         patch.object(engine_mod.time, "sleep", side_effect=lambda dt: now_box.__setitem__(0, now_box[0] + dt)):
        att = eng._wait_attachment(
            "",
            timeout=600,
            expect="video",
            base_agent_cnt=2,
            base_att_cnt=0,
            one_send=True,
        )
    assert att is not None
    assert att["vSrc"] == "blob:https://muse.ai/final-video.mp4"
    assert (now_box[0] - t0) >= 240.0


@pytest.mark.parametrize(
    "sample, expected_code",
    [
        # Real Production phrases from batch 08bb48b8 (Clip 10B v14, 22A v9, 24A v9)
        ("Video chưa tạo được vì tài khoản đã chạm giới hạn tạo video trong giờ qua.", "HOURLY_VIDEO_LIMIT"),
        ("Lần tạo này bị chặn: hệ thống tạo video đã hết giới hạn trong giờ qua, chưa có MP4.", "HOURLY_VIDEO_LIMIT"),
        ("Không thể tạo video lúc này vì hệ thống tạo video đã hết giới hạn trong 7 ngày gần nhất.", "WEEKLY_VIDEO_LIMIT"),
        # Newly caught 3 Production weekly limit phrasings from batch 08bb48b8 audit
        ("Video tông đơ rồng vàng này chưa tạo được — hệ thống vẫn đang chặn theo giới hạn tạo video 7 ngày.", "WEEKLY_VIDEO_LIMIT"),
        ("Video máy cắt tóc họa tiết rồng này chưa tạo được vì giới hạn tạo video 7 ngày vẫn chưa mở, nên chưa có MP4.", "WEEKLY_VIDEO_LIMIT"),
        ("这条视频没生成出来：已立即尝试 1 次，仍是近 7 天视频生成额度上限，不是参考图或台词的问题。", "WEEKLY_VIDEO_LIMIT"),
        # Additional VI / EN / ZH hourly, daily & weekly subject-first variants
        ("Hạn mức tạo video trong 1 giờ qua đã hết, vui lòng thử lại sau.", "HOURLY_VIDEO_LIMIT"),
        ("You've reached your hourly video generation limit. Please try again in an hour.", "HOURLY_VIDEO_LIMIT"),
        ("Video generation limit for the past hour has been reached.", "HOURLY_VIDEO_LIMIT"),
        ("过去 1 小时的视频生成次数已达上限，请稍后再试。", "HOURLY_VIDEO_LIMIT"),
        ("每小时视频生成额度已用完。", "HOURLY_VIDEO_LIMIT"),
        ("Hệ thống tạo video đã chạm giới hạn trong 24 giờ qua, chưa có file MP4.", "LIMIT_REACHED"),
        ("Hệ thống tạo video đã chạm hạn mức tuần nên yêu cầu bị hủy.", "WEEKLY_VIDEO_LIMIT"),
        # Negations must NOT misclassify content conflicts as rate limits
        (
            "Lỗi này không phải do giới hạn tạo video trong giờ qua hay trong 7 ngày, mà do xung đột kịch bản.",
            "REFUSAL_POLICY",
        ),
        (
            "This failure is not due to an hourly video generation limit; the prompt violates content policy.",
            "REFUSAL_POLICY",
        ),
    ],
)
def test_hourly_daily_weekly_video_limit_classification_vi_en_zh(sample: str, expected_code: str):
    exc = MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {sample}")
    assert app.video_error_code(exc, sent=True) == expected_code, sample
    if expected_code != "REFUSAL_POLICY":
        kind, _ = MuseEngine.detect_video_limit_text(sample)
        assert kind == expected_code
        assert MuseEngine._media_status_pending(sample) is False


def test_168h_weekly_cooldown_separate_hourly_daily_idempotent_repoll_and_clear_endpoint():
    """MUSE_WEEKLY_VIDEO_COOLDOWN_7D on Gateway:
    - Weekly cooldown fallback is 168 hours (7 days = 604800s), hourly is 1h (3600s), daily is 24h (86400s).
    - Re-recording WEEKLY_VIDEO_LIMIT while an active 168h window is already running neither shortens
      nor extends `video_limit_until`.
    - Persists across Store reload and clears cleanly via `POST /admin/accounts/{aid}/video-limit/clear`.
    """
    assert getattr(app, "WEEKLY_VIDEO_COOLDOWN_SEC", app.WEEKLY_VIDEO_PROBE_SEC) == 7 * 24 * 3600
    assert app.DAILY_VIDEO_COOLDOWN_SEC == 24 * 3600
    assert getattr(app, "HOURLY_VIDEO_COOLDOWN_SEC", None) == 3600

    aid = app.store.add_account({"hatch_sess": "s-168h"}, label="wk-168h", cookies_exp={})["id"]
    try:
        now_ts = int(time.time())
        first_until = now_ts + 7 * 24 * 3600
        app.store.record_video_limit(aid, "WEEKLY_VIDEO_LIMIT", first_until, reset_known=False, scheduled_task=False)

        # Duplicate / re-polled observation 45 minutes later must NOT push `video_limit_until` forward
        # or shorten it while `first_until > time.time()`.
        later_until = first_until + 45 * 60
        shorter_until = now_ts + 6 * 3600
        app.store.record_video_limit(aid, "WEEKLY_VIDEO_LIMIT", later_until, reset_known=False)
        app.store.record_video_limit(aid, "WEEKLY_VIDEO_LIMIT", shorter_until, reset_known=False)

        reloaded = app.Store(app.CFG)
        pub = next(a for a in reloaded.list_accounts() if a["id"] == aid)
        assert pub["video_limit_kind"] == "WEEKLY_VIDEO_LIMIT"
        assert pub["video_limit_until"] == first_until
        assert pub["enabled"] is True and pub["essential_ok"] is True

        # Admin clear endpoint wipes the video limit so FlowKit "Mở khóa" stays unlocked across polls
        async def _clear():
            transport = httpx.ASGITransport(app=app.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18610") as client:
                return await client.post(
                    f"/admin/accounts/{aid}/video-limit/clear",
                    headers={"Authorization": f"Bearer {app.CFG.api_key}"},
                )

        resp = asyncio.run(_clear())
        assert resp.status_code == 200
        after = next(a for a in app.store.list_accounts() if a["id"] == aid)
        assert after["video_limit_kind"] is None and after["video_limit_until"] is None
    finally:
        app.store.delete_account(aid)


def test_legacy_6h_weekly_cooldown_upgrades_to_168h_once_without_extending_near_expiry_168h():
    """Upgrade safety:
    - An active legacy 6h weekly cooldown (`detected_ts + 6h`, missing `video_limit_window_sec`)
      upgrades on Store startup to `detected_ts + 168h` (preserving time already elapsed).
    - An already-168h cooldown that happens to have 4h left near day 7 (`video_limit_window_sec=604800`)
      is NEVER extended on restart.
    - An already-expired legacy 6h cooldown (`<= now`) stays expired.
    - Vietnamese negation 'không tự động hẹn tạo lại' is never misclassified as `scheduled_task=True`.
    """
    assert MuseEngine.scheduled_task_detected(
        "Mình không tự động hẹn tạo lại video này; chỉ khi bạn gửi lệnh mới mình mới tạo lại."
    ) is False
    assert MuseEngine.scheduled_task_detected(
        "Hệ thống quá tải 503, mình không tự động hẹn tạo lại cứ 3 giờ thử một lần."
    ) is False
    assert MuseEngine.scheduled_task_detected(
        "Đã tạo Scheduled task: cứ 3 giờ thử lại một lần khi hạn mức mở lại."
    ) is True

    now_ts = int(time.time())
    detected_legacy = now_ts - 2 * 3600  # detected 2h ago -> legacy 6h had 4h left
    legacy_6h_until = detected_legacy + 6 * 3600
    near_expiry_168h_until = now_ts + 4 * 3600  # 164h elapsed of a 168h window -> 4h left
    expired_until = now_ts - 1800

    a_legacy = app.store.add_account({"hatch_sess": "s-leg6h"}, label="leg-6h", cookies_exp={})["id"]
    a_near = app.store.add_account({"hatch_sess": "s-near7d"}, label="near-7d", cookies_exp={})["id"]
    a_exp = app.store.add_account({"hatch_sess": "s-exp6h"}, label="exp-6h", cookies_exp={})["id"]
    try:
        for acc in app.store.accounts:
            if acc["id"] == a_legacy:
                acc.update(
                    video_limit_kind="WEEKLY_VIDEO_LIMIT",
                    video_limit_until=legacy_6h_until,
                    video_limit_reset_known=False,
                )
                acc.pop("video_limit_window_sec", None)
            elif acc["id"] == a_near:
                acc.update(
                    video_limit_kind="WEEKLY_VIDEO_LIMIT",
                    video_limit_until=near_expiry_168h_until,
                    video_limit_window_sec=7 * 24 * 3600,
                    video_limit_reset_known=False,
                )
            elif acc["id"] == a_exp:
                acc.update(
                    video_limit_kind="WEEKLY_VIDEO_LIMIT",
                    video_limit_until=expired_until,
                    video_limit_reset_known=False,
                )
                acc.pop("video_limit_window_sec", None)
        app.store._persist_accounts_durable(app.store._acc_seq + 1)

        # Reload 1: upgrades ONLY `a_legacy` to `detected_legacy + 168h`
        s1 = app.Store(app.CFG)
        by_id1 = {a["id"]: a for a in s1.list_accounts()}
        assert by_id1[a_legacy]["video_limit_until"] == detected_legacy + 7 * 24 * 3600
        assert by_id1[a_near]["video_limit_until"] == near_expiry_168h_until
        assert by_id1[a_exp]["video_limit_until"] is None

        # Reload 2: strictly idempotent
        s2 = app.Store(app.CFG)
        by_id2 = {a["id"]: a for a in s2.list_accounts()}
        assert by_id2[a_legacy]["video_limit_until"] == detected_legacy + 7 * 24 * 3600
        assert by_id2[a_near]["video_limit_until"] == near_expiry_168h_until
    finally:
        for aid in (a_legacy, a_near, a_exp):
            app.store.delete_account(aid)
