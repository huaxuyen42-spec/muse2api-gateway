"""Regressions for Issue #71: sequential multi-reference upload confirmation."""
import base64
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine as engine_mod
from engine import MuseEngine, MuseGenerationError

_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")
_DATA_URL_1 = f"data:image/png;base64,{_PNG_B64}"
_DATA_URL_2 = f"data:image/png;base64,{_PNG_B64}"


def test_attach_images_waits_for_file_1_before_sending_file_2(tmp_path):
    eng = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path), login_wait=1))
    events = []
    mounted = [0]
    js_polls = [0]

    def fake_set_files(paths):
        events.append(("set", os.path.basename(paths[0]), mounted[0]))

    def fake_js(_script):
        js_polls[0] += 1
        # File 1 mounts on 2nd poll; file 2 mounts on 4th poll
        if js_polls[0] == 2:
            mounted[0] = 1
        elif js_polls[0] >= 4:
            mounted[0] = 2
        return mounted[0]

    eng.page = SimpleNamespace(js=fake_js)
    with patch.object(eng, "_clear_attachments"), \
         patch.object(eng, "_set_input_files", side_effect=fake_set_files), \
         patch.object(engine_mod.time, "sleep"):
        res = eng._attach_images([_DATA_URL_1, _DATA_URL_2])

    try:
        assert events == [("set", "reference_1.png", 0), ("set", "reference_2.png", 1)]
        assert os.path.isdir(res["dir"])
    finally:
        shutil.rmtree(res["dir"], ignore_errors=True)


def test_attach_images_retries_once_after_8s_and_cleans_up_on_timeout(tmp_path):
    eng = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path), login_wait=1))
    now_box = [100.0]
    set_calls = []

    def fake_sleep(dt):
        now_box[0] += dt

    def fake_set_files(paths):
        set_calls.append((os.path.basename(paths[0]), round(now_box[0] - 100.0, 1)))

    # File 1 mounts only after the 8s retry; file 2 mounts immediately
    def fake_js(_script):
        if len(set_calls) >= 3:
            return 2
        if len(set_calls) >= 2:
            return 1
        return 0

    eng.page = SimpleNamespace(js=fake_js)
    with patch.object(eng, "_clear_attachments"), \
         patch.object(eng, "_set_input_files", side_effect=fake_set_files), \
         patch.object(engine_mod.time, "monotonic", side_effect=lambda: now_box[0]), \
         patch.object(engine_mod.time, "sleep", side_effect=fake_sleep):
        res = eng._attach_images([_DATA_URL_1, _DATA_URL_2])
    shutil.rmtree(res["dir"], ignore_errors=True)
    assert len(set_calls) == 3
    assert set_calls[0][0] == "reference_1.png" and set_calls[1][0] == "reference_1.png"
    assert set_calls[1][1] >= 8.0
    assert set_calls[2][0] == "reference_2.png"

    # When mount never confirms, raises MuseGenerationError and cleans temp dir
    now_box[0] = 200.0
    eng.page = SimpleNamespace(js=lambda _s: 0)
    with patch.object(eng, "_clear_attachments"), \
         patch.object(eng, "_set_input_files"), \
         patch.object(engine_mod.time, "monotonic", side_effect=lambda: now_box[0]), \
         patch.object(engine_mod.time, "sleep", side_effect=fake_sleep):
        with pytest.raises(MuseGenerationError, match="参考素材上传未确认（0/2）"):
            eng._attach_images([_DATA_URL_1, _DATA_URL_2])
    assert not list(tmp_path.glob("muse2api-refs-*"))
