"""Verify headless Chromium mutes system audio without breaking video metadata or MP4 audio tracks."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine import MuseEngine


def _find_chromium() -> str | None:
    configured = os.environ.get("MUSE2API_CHROMIUM", "").strip()
    if configured and (Path(configured).is_file() or shutil.which(configured)):
        return configured
    for cand in (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ):
        found = cand if Path(cand).is_file() else shutil.which(cand)
        if found:
            return found
    return None


def test_start_passes_mute_audio_and_keeps_autoplay_policy(monkeypatch, tmp_path):
    captured = {}

    class FakeProc:
        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        captured["args"] = list(args)
        return FakeProc()

    import engine as engine_mod

    monkeypatch.setattr(engine_mod, "http_json", lambda url, timeout=1: (
        {"webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/browser/fake"} if captured else None
    ))
    monkeypatch.setattr(engine_mod, "CDP", lambda ws, timeout=180: SimpleNamespace(ws=ws))
    monkeypatch.setattr(engine_mod.subprocess, "Popen", fake_popen)

    cfg = SimpleNamespace(
        chromium="fake-chrome",
        cdp_port=19999,
        home_dir=str(tmp_path),
        extra_path="",
        profile_dir=str(tmp_path / "profile"),
        data_dir=str(tmp_path),
        download_dir=str(tmp_path / "downloads"),
    )
    os.makedirs(cfg.profile_dir, exist_ok=True)
    eng = MuseEngine(cfg)
    eng.start()
    try:
        assert "--mute-audio" in captured["args"]
        assert "--autoplay-policy=no-user-gesture-required" in captured["args"]
    finally:
        if getattr(eng, "_log", None):
            eng._log.close()


def test_muted_chromium_preserves_video_dimensions_and_mp4_audio_track(tmp_path):
    chromium = _find_chromium()
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not (chromium and ffmpeg and ffprobe):
        pytest.skip("Chromium, ffmpeg and ffprobe required for offline MP4 audio check")

    sample_mp4 = tmp_path / "sample.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", "-movflags", "+faststart",
            str(sample_mp4),
        ],
        check=True,
    )
    source_bytes = sample_mp4.read_bytes()
    source_sha = hashlib.sha256(source_bytes).hexdigest()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    cfg = SimpleNamespace(
        chromium=chromium,
        cdp_port=port,
        home_dir=str(tmp_path),
        extra_path="",
        profile_dir=str(tmp_path / "profile"),
        data_dir=str(tmp_path),
        download_dir=str(download_dir),
    )
    eng = MuseEngine(cfg)
    eng.start()
    try:
        assert "--mute-audio" in eng.proc.args
        assert "--autoplay-policy=no-user-gesture-required" in eng.proc.args
        page = eng._open_page()
        eng.page = page

        b64 = base64.b64encode(source_bytes).decode("ascii")
        page.js(
            """((b64) => {
                const bin = atob(b64);
                const arr = new Uint8Array(bin.length);
                for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
                const url = URL.createObjectURL(new Blob([arr], {type: 'video/mp4'}));
                document.body.innerHTML =
                    '<div data-testid="hatch-chat-attachment-presentation-video">' +
                    '<video autoplay playsinline src="' + url + '"></video></div>';
                return url;
            })(%s)""" % json.dumps(b64)
        )

        att = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            atts = eng.attachments()
            if atts and atts[0].get("w") == 320 and atts[0].get("h") == 240:
                att = atts[0]
                break
            time.sleep(0.15)
        assert att is not None, f"Video metadata did not load under --mute-audio: {eng.attachments()}"
        assert att["hasVideo"] is True and att["vSrc"].startswith("blob:")

        extracted, mime, _ = eng.extract_bytes(att["vSrc"], expect="video")
        assert hashlib.sha256(extracted).hexdigest() == source_sha
        assert "mp4" in mime

        out_mp4 = tmp_path / "extracted.mp4"
        out_mp4.write_bytes(extracted)
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(out_mp4)],
            check=True, capture_output=True, text=True,
        )
        stream_types = {s["codec_type"] for s in json.loads(probe.stdout).get("streams", [])}
        assert stream_types == {"video", "audio"}, stream_types
    finally:
        eng.stop()
