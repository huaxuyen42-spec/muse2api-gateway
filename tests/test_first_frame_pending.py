"""Regressions for PR #79: treat first-frame generation confirmation replies as pending
delivery (never premature REFUSAL_POLICY), while keeping WEEKLY_VIDEO_LIMIT, LIMIT_REACHED,
Scheduled Task, and explicit refusals/negations fast-failing.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import MuseEngine


def test_first_frame_generation_replies_wait_for_attachment():
    positives = (
        "已按你本轮上传的那张图作为第一帧生成。",
        "我已经按照你上传的图片作为首帧参考图生成了视频，稍等片刻即可播放。",
        "Mình đã tạo video dùng ảnh bạn tải lên làm khung hình đầu tiên.",
        "I've generated the video using your uploaded image as the first frame.",
    )
    for txt in positives:
        assert MuseEngine._media_status_pending(txt) is True, txt


def test_refusals_questions_and_video_limits_do_not_wait():
    negatives = (
        "无法按你本轮上传的那张图作为第一帧生成视频。",
        "是否需要按你上传的图片作为第一帧生成？",
        "Không thể tạo video từ khung hình đầu tiên này do vi phạm chính sách.",
        "Cannot generate video using your uploaded image as the first frame.",
        "Muse: You’ve reached your weekly video generation limit. Upgrade now to create more videos.",
        "Video đang bị chặn bởi giới hạn tạo video trong 7 ngày. Hẹn tự chạy lại cứ 3 giờ thử một lần.",
    )
    for txt in negatives:
        assert MuseEngine._media_status_pending(txt) is False, txt
