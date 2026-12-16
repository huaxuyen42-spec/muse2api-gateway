"""Regressions for Issue #68: reap ONLY Gateway-managed Chromium process & close chromium.log."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine as engine_mod
from engine import MuseEngine, MuseGenerationError


class _FakeProc:
    def __init__(self, *, exit_on_terminate=True, already_exited=False):
        self.exit_on_terminate = exit_on_terminate
        self.already_exited = already_exited
        self.events = []

    def poll(self):
        return 0 if self.already_exited else None

    def terminate(self):
        self.events.append("terminate")

    def kill(self):
        self.events.append("kill")

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        if not self.exit_on_terminate and "kill" not in self.events and not self.already_exited:
            raise subprocess.TimeoutExpired(cmd="chrome", timeout=timeout)
        self.already_exited = True
        return 0


def _make_cfg(tmp_path):
    return SimpleNamespace(
        chromium="/fake/chrome",
        home_dir=str(tmp_path),
        extra_path="",
        cdp_port=19999,
        profile_dir=str(tmp_path / "prof"),
        data_dir=str(tmp_path / "data"),
        login_wait=1,
    )


def test_stop_reaps_managed_process_with_kill_fallback_and_closes_log(tmp_path):
    eng = MuseEngine(_make_cfg(tmp_path))
    proc = _FakeProc(exit_on_terminate=False)
    log_path = tmp_path / "chromium.log"
    log_f = open(log_path, "ab", buffering=0)
    eng.proc = proc
    eng._log = log_f

    eng.stop()

    assert eng.proc is None
    assert eng._log is None
    assert log_f.closed is True
    assert proc.events == ["terminate", ("wait", 10), "kill", ("wait", 5)]


def test_start_failure_reaps_spawned_process_and_closes_log(tmp_path):
    cfg = _make_cfg(tmp_path)
    Path(cfg.profile_dir).mkdir(parents=True, exist_ok=True)
    eng = MuseEngine(cfg)
    proc = _FakeProc(exit_on_terminate=True)

    with patch.object(engine_mod, "http_json", side_effect=OSError("no cdp")), \
         patch.object(engine_mod.subprocess, "Popen", return_value=proc), \
         patch.object(engine_mod.time, "sleep"):
        with pytest.raises(MuseGenerationError, match="Chromium 启动失败"):
            eng.start()

    assert eng.proc is None
    assert eng._log is None
    assert proc.events == ["terminate", ("wait", 10)]
    # Log file handle must be closed so Windows can delete/rotate it cleanly
    (Path(cfg.data_dir) / "chromium.log").unlink()


def test_reap_proc_noop_when_no_managed_process(tmp_path):
    """When Gateway attached to an external CDP (self.proc is None), stop() touches no OS process."""
    eng = MuseEngine(_make_cfg(tmp_path))
    eng.proc = None
    eng._log = None
    eng.stop()
    assert eng.proc is None
