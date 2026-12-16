"""Regressions for Phase 2A Store disk-write throttling and thread-safe reads:
- Throttles progress/queue_elapsed-only updates (<10% delta and <3s interval).
- Never delays writing status, sent, result, error, error_code, or request-key fields.
- Preserves JSON integrity across both clean shutdown (flush_tasks) and abrupt crash.
- Protects get_account / get_task / list_tasks under Store _LOCK under concurrency.
"""
import concurrent.futures
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import store as store_mod


def _make_store(tmp_path: Path):
    cfg = SimpleNamespace(
        accounts_file=str(tmp_path / "accounts.json"),
        tasks_file=str(tmp_path / "tasks.json"),
    )
    return store_mod.Store(cfg), cfg


def test_throttles_progress_only_but_flushes_critical_fields_immediately(tmp_path):
    now_mono = [100.0]
    writes = []
    real_write = store_mod._write

    def spy_write(path, obj):
        writes.append(Path(path).name)
        real_write(path, obj)

    with patch.object(store_mod, "_write", side_effect=spy_write), \
         patch.object(store_mod.time, "monotonic", side_effect=lambda: now_mono[0]):
        st, cfg = _make_store(tmp_path)
        task = st.create_task("video", "prompt-1", account_id="acc1", sent=False, video_request_key="k1")
        tid = task["id"]
        assert writes == ["tasks.json"]

        # Critical field `sent=True` flushes immediately even at dt=0.1s
        now_mono[0] += 0.1
        st.update_task(tid, sent=True, status="processing", progress=15)
        assert len(writes) == 2

        # Small progress-only ticks within <3s and <10% delta MUST NOT hit disk
        for p in (17, 19, 21, 23):
            now_mono[0] += 0.2
            st.update_task(tid, progress=p, queue_elapsed=0.4)
        assert len(writes) == 2
        assert st.get_task(tid)["progress"] == 23

        # Reaching >=10% delta from last flushed (25 - 15 == 10) flushes
        now_mono[0] += 0.2
        st.update_task(tid, progress=25)
        assert len(writes) == 3

        # Small delta after >=3.0s elapsed flushes
        now_mono[0] += 3.1
        st.update_task(tid, progress=26)
        assert len(writes) == 4

        # Critical error / terminal fields flush immediately at dt=0.05s
        now_mono[0] += 0.05
        st.update_task(tid, status="failed", error="weekly limit", error_code="WEEKLY_VIDEO_LIMIT",
                       video_limit_reset_at="2026-12-20T00:00:00Z")
        assert len(writes) == 5

        # Reload fresh Store from disk: all critical fields persisted immediately
        reloaded = store_mod.Store(cfg)
        rt = reloaded.get_task(tid)
        assert rt["status"] == "failed"
        assert rt["sent"] is True
        assert rt["error_code"] == "WEEKLY_VIDEO_LIMIT"
        assert rt["video_limit_reset_at"] == "2026-12-20T00:00:00Z"
        assert rt["video_request_key"] == "k1"


def test_abrupt_crash_and_clean_flush_preserve_data_integrity(tmp_path):
    now_mono = [500.0]
    with patch.object(store_mod.time, "monotonic", side_effect=lambda: now_mono[0]):
        st, cfg = _make_store(tmp_path)
        t_done = st.create_task("video", "done-video")
        st.update_task(t_done["id"], sent=True, status="completed", progress=100,
                       result={"filename": "ok.mp4", "bytes": 2048})

        t_prog = st.create_task("video", "in-flight")
        st.update_task(t_prog["id"], sent=True, status="processing", progress=20)
        # Throttled progress bump (not flushed yet)
        now_mono[0] += 0.5
        st.update_task(t_prog["id"], progress=24)

        # Simulate abrupt crash (no flush_tasks called): disk JSON is valid & critical data intact!
        raw_disk = json.loads(Path(cfg.tasks_file).read_text(encoding="utf-8"))
        assert raw_disk[t_done["id"]]["status"] == "completed"
        assert raw_disk[t_done["id"]]["result"]["filename"] == "ok.mp4"
        assert raw_disk[t_prog["id"]]["sent"] is True
        assert raw_disk[t_prog["id"]]["status"] == "processing"
        assert raw_disk[t_prog["id"]]["progress"] == 20

        # Clean shutdown flush persists the pending progress=24 too
        assert st.flush_tasks() is True
        assert st.flush_tasks() is False
        reloaded = store_mod.Store(cfg)
        assert reloaded.get_task(t_prog["id"])["progress"] == 24


def test_concurrent_readers_and_writers_under_lock(tmp_path):
    st, _ = _make_store(tmp_path)
    acc = st.add_account({"hatch_sess": "s1"}, label="a1@example.com")
    t = st.create_task("video", "conc")

    def writer(i):
        st.update_task(t["id"], progress=10 + (i % 80))
        st.update_account(acc["id"], note=f"n-{i}")

    def reader(_):
        assert st.get_account(acc["id"]) is not None
        assert st.get_task(t["id"]) is not None
        assert len(st.list_tasks(10)) >= 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(writer if i % 2 == 0 else reader, i) for i in range(40)]
        for f in futs:
            f.result()
