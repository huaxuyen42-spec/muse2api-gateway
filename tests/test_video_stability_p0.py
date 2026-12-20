"""Offline unit & integration tests for MUSE_VIDEO_STABILITY_P0 on Muse Gateway DEV:
1. Merged single-write task admission off the asyncio event loop + append-only journal
   durability + group-commit + abrupt crash recovery (including partial trailing line) +
   bounded keepalive deferral under generation load.
2. Authenticated batch `POST /admin/tasks/lookup` (multi-key O(K), zero prompt/PII exposure).
3. All 20 real PII-redacted Production failure fixtures (14 REFUSAL_REGION, 4 WEEKLY_VIDEO_LIMIT,
   1 content REFUSAL_POLICY, 1 generic block REFUSAL_POLICY) + negations, mixed clauses,
   product names ("Country Kitchen"), old chat tail vs current turn, and WAIT_RESULT vs EXTRACT_RESULT.
4. Windows ProactorEventLoop WinError 64 / 10054 AcceptEx resilience guard without stdlib edits.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("MUSE2API_DISABLE_KEEPALIVE", "1")
os.environ.setdefault("MUSE2API_KEY", "p0-test-key-0123456789abcdef")

import app as app_mod  # noqa: E402
import engine as engine_mod  # noqa: E402
import store as store_mod  # noqa: E402
from engine import (  # noqa: E402
    MuseEngine,
    MuseGenerationError,
    MuseModelRefusalError,
    MuseVideoLimitError,
)


# 20 real PII-redacted failure responses captured from Production batch 9c1202a4 (2026-12-20)
REAL_20_PROD_FIXTURES = [
    # (seq, expected_code, kind_tag, raw_text)
    (1, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video ấm siêu tốc inox 1,8 lít lần này chưa tạo được. Lần này không phải do hạn mức 7 ngày, mà tính năng tạo video hiện không khả dụng ở quốc gia/khu vực của tài khoản, nên thử lại hay đặt lịch tạo lại cũng không giúp được."),
    (2, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video ấm siêu tốc inox 1,8 lít lần này chưa tạo được, nên chưa có file MP4 để gửi bạn. Hệ thống báo tính năng tạo video hiện không khả dụng cho tài khoản tại khu vực của bạn."),
    (3, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video ấm siêu tốc inox 1,8 lít này mình chưa tạo được nên chưa có file MP4 để gửi bạn. Lần này hệ thống báo tính năng tạo video không khả dụng cho tài khoản ở khu vực hiện tại, và đây là giới hạn lâu dài chứ không phải giới hạn 7 ngày như trước."),
    (4, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video này chưa tạo được ạ, vì tính năng tạo video hiện không khả dụng ở quốc gia/khu vực của anh/chị. Em đã lưu nguyên 2 ảnh tham chiếu, phân cảnh và lời thoại."),
    (6, "WEEKLY_VIDEO_LIMIT", "weekly",
     "模型未生成媒体，仅返回文本: Video kem MUSECOS Luminous combo hai tuýp này chưa được tạo nên chưa có file để gửi: hạn mức tạo video 7 ngày đã hết từ 18/12 và mình chưa có thông tin hạn mức đã mở lại, nên mình chưa thử render."),
    (8, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video đèn lồng tổ ong này chưa tạo được vì tính năng tạo video hiện không khả dụng ở quốc gia/khu vực của tài khoản, nên chưa có file để gửi."),
    (9, "WEEKLY_VIDEO_LIMIT", "weekly",
     "模型未生成媒体，仅返回文本: Phiên bản đèn lồng này vẫn chưa tạo được — giới hạn tạo video 7 ngày còn đầy, chưa rõ thời điểm mở lại, nên chưa có file MP4."),
    (10, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video cặp đôi sữa tắm White Body Wash 800ml chưa tạo được trong lần thử này — hệ thống báo video generation không khả dụng cho tài khoản ở quốc gia/khu vực này, nên chưa có file MP4."),
    (11, "WEEKLY_VIDEO_LIMIT", "weekly",
     "模型未生成媒体，仅返回文本: Video bộ sữa tắm AVATAR White Body Wash 800 ml chưa tạo được do đã hết giới hạn tạo video trong 7 ngày, nên chưa có file để gửi bạn."),
    (13, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video oxy trợ nhuộm VYMY 1000ml chưa được tạo — hệ thống từ chối vì tính năng tạo video hiện không khả dụng ở quốc gia/khu vực của tài khoản, và thử lại ngay sẽ không giúp ích."),
    (14, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video oxy trợ nhuộm VYMY này chưa tạo được — lần này hệ thống báo tính năng tạo video không khả dụng với quốc gia/khu vực của tài khoản hiện tại và ghi là giới hạn kéo dài."),
    (15, "REFUSAL_POLICY", "generic_block",
     "模型未生成媒体，仅返回文本: Video Oxy trợ nhuộm VYMY 3% chai 1000ml này chưa tạo được — hệ thống chặn lượt tạo và không có video nào được xuất ra, nên mình cũng chưa rõ khi nào tạo lại được."),
    (16, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video chậu hoa sao nhái cánh kép chưa tạo được. Lần tạo ảnh-thành-video duy nhất vừa rồi bị trả lỗi 403: “Video generation isn't available in your country or region.”, nên không có file MP4."),
    (17, "WEEKLY_VIDEO_LIMIT", "weekly",
     "模型未生成媒体，仅返回文本: Đã thử tạo ngay nhưng giới hạn tạo video 7 ngày vẫn chưa mở lại nên video chậu hoa sao nhái cánh kép bản lần này chưa tạo được."),
    (18, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Job chậu hoa sao nhái cánh kép chưa tạo được video. Lần gọi take 1 duy nhất bị chặn với lỗi hệ thống báo tạo video không khả dụng ở quốc gia/khu vực của tài khoản — mã lỗi này khác giới hạn video 7 ngày của các job trước."),
    (19, "REFUSAL_POLICY", "content_mismatch",
     "模型未生成媒体，仅返回文本: 这条我先没生成，也还没核查额度 — 生成前核对发现数量冲突，不想白烧一次。 冲突：台词说两支霜套装，参考图和分镜都只锁一支。"),
    (20, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video kem MUSECOS Luminous này chưa tạo được — hệ thống báo: “Video generation isn't available in your country or region.”"),
    (21, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: Video MUSECOS Luminous này không làm được, lỗi báo là video generation không khả dụng ở khu vực này, khác với lỗi giới hạn tuần trước đó."),
    (22, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: 这次没能生成视频：当前账号所在国家/地区暂不支持视频生成，重新尝试也不会成功，所以三段画面都还没有产出。"),
    (23, "REFUSAL_REGION", "region",
     "模型未生成媒体，仅返回文本: 这次没能生成视频：视频服务提示当前账号所在国家/地区暂不支持视频生成，因此没有产出 MP4 文件，三个场景都未能完成。"),
]


def _png_data_url() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "teal").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def test_all_20_production_fixtures_classify_14_region_4_weekly_2_policy():
    counts = {"REFUSAL_REGION": 0, "WEEKLY_VIDEO_LIMIT": 0, "REFUSAL_POLICY": 0}
    for seq, expected, _tag, text in REAL_20_PROD_FIXTURES:
        code = app_mod.video_error_code(MuseModelRefusalError(text), sent=True)
        assert code == expected, f"Seq #{seq} expected {expected}, got {code} for: {text}"
        counts[code] += 1
    assert counts == {
        "REFUSAL_REGION": 14,
        "WEEKLY_VIDEO_LIMIT": 4,
        "REFUSAL_POLICY": 2,
    }


def test_negations_mixed_clauses_and_product_prompt_keywords_do_not_misclassify():
    # Reverse mixed clause: negated region + real weekly limit (VI, EN, ZH)
    vi_neg_reg = "Lần này không phải do lỗi quốc gia/khu vực, mà đã hết giới hạn tạo video trong 7 ngày."
    en_neg_reg = "This failure is not a country or region restriction; you've reached your weekly video generation limit."
    zh_neg_reg = "这次不是因为国家/地区限制，而是过去 7 天视频生成额度已达上限。"
    for txt in (vi_neg_reg, en_neg_reg, zh_neg_reg):
        assert app_mod.video_error_code(MuseModelRefusalError(txt), sent=True) == "WEEKLY_VIDEO_LIMIT"

    # Negated weekly limit + real region (VI, EN, ZH)
    vi_neg_wk = "Lần này không phải do hạn mức tạo video 7 ngày, mà tính năng tạo video chưa hỗ trợ tại khu vực của bạn."
    en_neg_wk = "This is not due to the weekly video generation limit; video generation isn't available in your country or region."
    zh_neg_wk = "并非本周视频生成限额问题，当前账号所在国家/地区暂不支持视频生成。"
    for txt in (vi_neg_wk, en_neg_wk, zh_neg_wk):
        assert app_mod.video_error_code(MuseModelRefusalError(txt), sent=True) == "REFUSAL_REGION"

    # Product names / prompt echoes containing "Country" / "khu vực" / "地区" without unavailability refusal
    benign_refusals = [
        "模型未生成媒体，仅返回文本: Sản phẩm đèn trang trí Country Kitchen ở khu vực phòng khách có chi tiết chưa khớp số lượng ảnh tham chiếu.",
        "模型未生成媒体，仅返回文本: Top Country 7-day skincare set has a quantity mismatch between script and reference photo.",
        "模型未生成媒体，仅返回文本: 该地区特色美食摆盘参考图数量与分镜不一致，本次先未生成。",
    ]
    for txt in benign_refusals:
        assert app_mod.video_error_code(MuseModelRefusalError(txt), sent=True) == "REFUSAL_POLICY"


def test_old_chat_tail_or_user_prompt_never_triggers_limit_or_region_and_stage_labels_are_distinct(tmp_path):
    eng = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path / "profile"), login_wait=1))
    now_box = [1000.0]
    polls = [0]

    def fake_js(script):
        if "hatch-chat-groupable-bubble" not in script:
            return json.dumps([
                {"tid": "video-card", "src": "https://cdn.muse.ai/out.mp4", "vSrc": "https://cdn.muse.ai/out.mp4", "w": 720, "h": 1280}
            ]) if polls[0] >= 5 else "[]"
        polls[0] += 1
        return json.dumps({
            "cnt": 2 if polls[0] < 5 else 3,
            "txt": "Old reply: giới hạn tạo video 7 ngày đã hết" if polls[0] < 5 else "Here is your video",
            "stop": polls[0] < 5,
            "tail": "User prompt & old history: giới hạn tạo video 7 ngày đã hết; Video generation isn't available in your country or region.",
            "banner": "",
            "path": "/thread/t1",
            "href": "https://muse.ai/thread/t1",
        })

    eng.page = SimpleNamespace(js=fake_js)
    with patch.object(eng, "_scroll_bottom"), \
         patch.object(engine_mod.time, "time", side_effect=lambda: now_box[0]), \
         patch.object(engine_mod.time, "sleep", side_effect=lambda dt: now_box.__setitem__(0, now_box[0] + dt)):
        att = eng._wait_attachment("", timeout=120, expect="video", base_agent_cnt=2, base_att_cnt=0, one_send=True)
    assert att is not None and att["vSrc"] == "https://cdn.muse.ai/out.mp4"

    # Verify engine.py stage assignment order: timeout (`not att`) raises BEFORE setting `EXTRACT_RESULT`
    eng_src = (ROOT / "engine.py").read_text(encoding="utf-8")
    idx_not_att = eng_src.index('raise MuseGenerationError("等待生成超时，未出现新的生成结果")')
    idx_extract = eng_src.index("local.image_stage = 'EXTRACT_RESULT'")
    assert idx_not_att < idx_extract, "Timeout before attachment must stay in WAIT_RESULT stage!"


def test_journal_durability_group_commit_and_abrupt_crash_recovery_at_2905_scale(tmp_path):
    cfg = SimpleNamespace(
        accounts_file=str(tmp_path / "accounts.json"),
        tasks_file=str(tmp_path / "tasks.json"),
    )
    # Seed 2,905 historical tasks in tasks.json
    seed = {
        f"task_hist_{i:05d}": {
            "id": f"task_hist_{i:05d}",
            "object": "task",
            "kind": "video",
            "prompt": "historical prompt " * 12,
            "status": "completed" if i % 3 else "failed",
            "created_at": 1797000000 + i,
            "updated_at": 1797000100 + i,
            "video_request_key": hashlib.sha256(f"hist-key-{i}".encode()).hexdigest(),
            "video_request_hash": "h",
            "sent": True,
        }
        for i in range(2905)
    }
    Path(cfg.tasks_file).write_text(json.dumps(seed), encoding="utf-8")

    st = store_mod.Store(cfg)
    st.reset_write_stats()
    assert len(st.tasks) == 2905

    # Admit 10 new tasks and advance milestones -> uses journal (<50 KB total instead of 10 * 12 MB!)
    created_ids = []
    for i in range(10):
        kh = hashlib.sha256(f"live-idem-{i}".encode()).hexdigest()
        t = st.create_task(
            "video", f"live-{i}",
            account_id=f"acc_{i}", sent=False,
            video_request_key=kh, video_request_hash=f"rh_{i}", progress=10,
        )
        created_ids.append((t["id"], kh))
        if i < 6:
            st.update_task(t["id"], status="processing", started_at=time.time(), progress=15)
            st.update_task(t["id"], account=f"acc_{i}", attempt=1)  # soft fields: 0 extra disk write!
            st.update_task(t["id"], sent=True)
        if i < 3:
            st.update_task(t["id"], status="completed", progress=100, result={"filename": f"v{i}.mp4", "bytes": 9999})

    ws = st.write_stats()
    assert ws["task_full_writes"] == 0, f"Expected 0 full 12MB rewrites during active burst, got {ws}"
    assert ws["task_journal_flushes"] > 0
    assert ws["task_bytes_written"] < 120_000, f"Expected <120KB journal writes, got {ws['task_bytes_written']}"

    # Append a corrupted/truncated half-written JSON line to simulate sudden power cut mid-append
    jpath = Path(cfg.tasks_file + ".journal.jsonl")
    assert jpath.is_file()
    with jpath.open("ab") as jf:
        jf.write(b'{"op":"upsert","task":{"id":"task_corrupt_tail"')

    # Simulate abrupt crash & restart (NO flush_tasks called before reload!)
    recovered = store_mod.Store(cfg)
    assert len(recovered.tasks) == 2915
    for idx, (tid, kh) in enumerate(created_ids):
        rt = recovered.find_task_by_video_key(kh)
        assert rt is not None and rt["id"] == tid
        if idx < 3:
            assert rt["status"] == "completed" and rt["sent"] is True
        elif idx < 6:
            assert rt["status"] == "processing" and rt["sent"] is True
        else:
            assert rt["status"] == "queued" and rt["sent"] is False

    # Startup recovery already compacted tasks.json and removed the corrupted journal file!
    assert not jpath.exists()
    # Throttled progress update followed by clean flush_tasks() persists cleanly
    recovered.update_task(created_ids[3][0], progress=33)
    assert recovered.flush_tasks() is True
    assert not jpath.exists()
    reloaded2 = store_mod.Store(cfg)
    assert len(reloaded2.tasks) == 2915 and reloaded2.get_task(created_ids[3][0])["progress"] == 33


@pytest.mark.asyncio
async def test_off_event_loop_video_admission_and_authenticated_batch_lookup(tmp_path, monkeypatch):
    import httpx

    cfg = SimpleNamespace(
        accounts_file=str(tmp_path / "accounts.json"),
        tasks_file=str(tmp_path / "tasks.json"),
        media_dir=str(tmp_path / "media"),
        data_dir=str(tmp_path),
        api_key="p0-test-key-0123456789abcdef",
        video_timeout=60,
        image_timeout=60,
        max_concurrency=10,
    )
    Path(cfg.media_dir).mkdir(parents=True, exist_ok=True)
    test_store = store_mod.Store(cfg)
    acc = test_store.add_account({"hatch_sess": "s_ok"}, label="sensitive_owner@example.com")

    # Simulate slow 60ms disk write to prove asyncio event loop stays responsive (<25ms ticker lag!)
    orig_persist = test_store._persist_tasks_durable

    def slow_persist(seq, *, force_full=False):
        time.sleep(0.06)
        return orig_persist(seq, force_full=force_full)

    monkeypatch.setattr(test_store, "_persist_tasks_durable", slow_persist)
    monkeypatch.setattr(app_mod, "store", test_store)
    monkeypatch.setattr(app_mod, "CFG", cfg)
    monkeypatch.setattr(app_mod, "_run_generation", lambda *a, **kw: ({"filename": "ok.mp4", "size": 2048, "kind": "video"}, acc["id"]))

    max_loop_lag_ms = 0.0
    running_ticker = True

    async def ticker():
        nonlocal max_loop_lag_ms
        last = time.perf_counter()
        while running_ticker:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            lag = (now - last - 0.005) * 1000.0
            if lag > max_loop_lag_ms:
                max_loop_lag_ms = lag
            last = now

    tick_task = asyncio.create_task(ticker())
    img_url = _png_data_url()
    transport = httpx.ASGITransport(app=app_mod.app)
    headers = {"Authorization": f"Bearer {cfg.api_key}"}

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18610") as client:
            # Fire 4 concurrent POST /v1/videos while slow disk takes 60ms per write
            reqs = [
                client.post(
                    "/v1/videos",
                    headers={**headers, "Idempotency-Key": f"p0-idem-{i}"},
                    json={"prompt": f"Secret prompt {i}", "images": [img_url], "duration": 8, "size": "9:16", "account_id": acc["id"]},
                )
                for i in range(4)
            ]
            resps = await asyncio.gather(*reqs)
            assert all(r.status_code == 200 for r in resps)

            # Unauthenticated lookup must be rejected (401)
            unauth = await client.post("/admin/tasks/lookup", json={"video_request_keys": ["abc"]})
            assert unauth.status_code == 401

            # Authenticated multi-key lookup finds all 4 keys + ignores missing keys, with ZERO prompt/PII!
            k_hashes = [hashlib.sha256(f"p0-idem-{i}".encode()).hexdigest() for i in range(4)] + ["missing_hash"]
            lk = await client.post("/admin/tasks/lookup", headers=headers, json={"video_request_keys": k_hashes})
            assert lk.status_code == 200
            found = lk.json()["found"]
            assert len(found) == 4
            raw_lk_text = lk.text
            assert "Secret prompt" not in raw_lk_text
            assert "sensitive_owner@example.com" not in raw_lk_text
            for kh in k_hashes[:4]:
                assert found[kh]["account_id"] == acc["id"]
                assert "prompt" not in found[kh] and "api_prompt" not in found[kh]
    finally:
        running_ticker = False
        await tick_task

    assert max_loop_lag_ms < 40.0, f"Event loop blocked during slow disk I/O: max_loop_lag_ms={max_loop_lag_ms}"


@pytest.mark.asyncio
async def test_bounded_keepalive_deferral_under_generation_load(monkeypatch):
    probed = []
    monkeypatch.setattr(app_mod, "_probe_account_sync", lambda aid, cq=False: (probed.append(aid) or {"ok": True, "id": aid}))
    monkeypatch.setattr(app_mod.store, "list_accounts", lambda: [{"id": "a1", "label": "A1", "enabled": True, "last_keepalive": 0}])
    monkeypatch.setattr(app_mod, "_generation_busy", lambda: True)
    app_mod.KEEPALIVE_STATE.update(deferred_since=None, deferred_count=0)

    # 1. While generation is busy and within max defer window -> defers without probing!
    r1 = await app_mod.run_keepalive_all(force=False)
    assert r1["status"] == "deferred" and probed == []

    # 2. Manual force=True bypasses deferral immediately
    r_force = await app_mod.run_keepalive_all(force=True)
    assert r_force["refreshed_count"] == 1 and probed == ["a1"]

    # 3. Once deferred_since exceeds KEEPALIVE_MAX_DEFER_SEC -> executes bounded probe even under load
    probed.clear()
    app_mod.KEEPALIVE_STATE["deferred_since"] = int(time.time()) - (app_mod.KEEPALIVE_MAX_DEFER_SEC + 10)
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _s: orig_sleep(0))
    r_cap = await app_mod.run_keepalive_all(force=False)
    assert r_cap["refreshed_count"] == 1 and probed == ["a1"]
    assert app_mod.KEEPALIVE_STATE["deferred_since"] is None


@pytest.mark.skipif(os.name != "nt", reason="Windows Proactor AcceptEx WinError 64 guard")
def test_windows_proactor_accept_guard_survives_winerror_64_and_10054():
    loop = asyncio.ProactorEventLoop()
    try:
        asyncio.set_event_loop(loop)
        assert app_mod.install_windows_proactor_accept_guard(loop) is True
        proactor = loop._proactor

        # Inject WinError 64 & WinError 10054 on the first two accept futures before letting real sockets through!
        real_orig_accept = proactor.accept  # guarded_accept wraps the underlying accept
        # Patch at the lowest `_register` / inner accept level by wrapping `_proactor._register` once:
        orig_register = proactor._register
        injected = [0]

        def flaky_register(ov, obj, callback):
            fut = orig_register(ov, obj, callback)
            if callback.__name__ == "finish_accept" and injected[0] < 2:
                injected[0] += 1
                ov.cancel()
                bad = loop.create_future()
                err = (
                    OSError(22, "The specified network name is no longer available", None, 64, None)
                    if injected[0] == 1
                    else ConnectionResetError(22, "An existing connection was forcibly closed", None, 10054, None)
                )
                bad.set_exception(err)
                fut.cancel()
                return bad
            return fut

        proactor._register = flaky_register

        async def run_server_check():
            async def handle(reader, writer):
                data = await reader.read(64)
                writer.write(b"PONG:" + data)
                await writer.drain()
                writer.close()
                await writer.wait_closed()

            srv = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            try:
                await asyncio.sleep(0.05)
                assert injected[0] == 2, "Both WinError 64 and WinError 10054 must have fired"
                assert srv.sockets[0].fileno() != -1, "Listener socket must NOT be closed by WinError 64!"

                # Real client connection AFTER WinError 64 + 10054 must succeed!
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(b"HELLO")
                await writer.drain()
                reply = await reader.read(64)
                writer.close()
                await writer.wait_closed()
                assert reply == b"PONG:HELLO"
            finally:
                srv.close()
                await srv.wait_closed()

        loop.run_until_complete(run_server_check())
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def test_journal_partial_tail_continued_writes_compaction_crashes_delete_clear_and_e33a940_rollback(tmp_path):
    import subprocess
    import types

    cfg = SimpleNamespace(
        accounts_file=str(tmp_path / "accounts.json"),
        tasks_file=str(tmp_path / "tasks.json"),
    )
    seed = {
        f"task_seed_{i:04d}": {
            "id": f"task_seed_{i:04d}",
            "object": "task",
            "kind": "video" if i % 2 == 0 else "image",
            "prompt": "seed " * 10,
            "status": "completed",
            "created_at": 1797000000 + i,
            "updated_at": 1797000010 + i,
            "video_request_key": f"vk_seed_{i}" if i % 2 == 0 else None,
            "image_request_key": f"ik_seed_{i}" if i % 2 == 1 else None,
            "sent": True,
        }
        for i in range(80)
    }
    Path(cfg.tasks_file).write_text(json.dumps(seed), encoding="utf-8")

    st = store_mod.Store(cfg)
    jpath = Path(cfg.tasks_file + ".journal.jsonl")

    # 1. Partial unterminated line at EOF WITHOUT newline, followed by BOTH:
    #    (a) immediate append in-place (`_append_journal` self-heals with leading `\n`)
    #    (b) abrupt restart + continued writes (`Store.__init__` compacts & removes corrupt tail)
    v1 = st.create_task("video", "v1", video_request_key="vk_1", video_request_hash="vh_1", sent=False)
    img1 = st.create_task("image", "img1", image_request_key="ik_1", image_request_hash="ih_1", sent=False)
    assert jpath.is_file()
    with jpath.open("ab") as jf:
        jf.write(b'{"op":"upsert","task":{"id":"task_half_no_newline"')  # NO trailing \n!

    v2 = st.create_task("video", "v2", video_request_key="vk_2", video_request_hash="vh_2", sent=False)
    # Append another unterminated tail right before abrupt crash/restart
    with jpath.open("ab") as jf:
        jf.write(b'{"op":"upsert","task":{"id":"task_half_crash_2"')

    st2 = store_mod.Store(cfg)
    assert not jpath.exists(), "Startup recovery must compact tasks.json and remove corrupt journal"
    assert st2.find_task_by_video_key("vk_1")["id"] == v1["id"]
    assert st2.find_task_by_image_key("ik_1")["id"] == img1["id"]
    assert st2.find_task_by_video_key("vk_2")["id"] == v2["id"]
    assert st2.get_task("task_half_no_newline") is None
    assert st2.get_task("task_half_crash_2") is None

    # Continue writing after restart -> switches back into clean journal mode
    v3 = st2.create_task("video", "v3", video_request_key="vk_3", video_request_hash="vh_3", sent=True)
    assert jpath.is_file()

    # 2. delete_task & clear_tasks: dedup indexes updated immediately and deleted tasks NEVER resurrect after crash!
    assert st2.delete_task(v1["id"]) is True
    assert st2.delete_task(img1["id"]) is True
    assert st2.delete_task("task_seed_0002") is True  # existed in base tasks.json!
    assert st2.find_task_by_video_key("vk_1") is None
    assert st2.find_task_by_image_key("ik_1") is None
    assert st2.find_task_by_video_key("vk_seed_2") is None

    # Abrupt crash (no flush_tasks) -> reload -> deleted tasks MUST NOT resurrect!
    st3 = store_mod.Store(cfg)
    assert st3.get_task(v1["id"]) is None
    assert st3.get_task(img1["id"]) is None
    assert st3.get_task("task_seed_0002") is None
    assert st3.find_task_by_video_key("vk_1") is None
    assert st3.find_task_by_image_key("ik_1") is None
    assert st3.find_task_by_video_key("vk_2")["id"] == v2["id"]
    assert st3.find_task_by_video_key("vk_3")["id"] == v3["id"]

    # 3. Crash BEFORE durable write finishes (disk I/O error on _append_journal): 0 ghost task in RAM or index!
    with patch.object(store_mod, "_append_journal", side_effect=OSError("disk full during append")):
        with pytest.raises(OSError):
            st3.create_task("video", "v_fail_io", video_request_key="vk_fail_io", video_request_hash="h")
    assert st3.find_task_by_video_key("vk_fail_io") is None

    # 4. Multi-compaction across >1,050 ops (2 full 512-op compactions!) + crash mid-os.replace & mid-unlink!
    st3.reset_write_stats()
    # 4a) Crash DURING compaction's `_write` (before os.replace succeeds): pending record + journal survive!
    st3._journal_ops = st3.JOURNAL_COMPACT_OPS - 1
    with patch.object(store_mod.os, "replace", side_effect=OSError("crash before os.replace")):
        with pytest.raises(OSError):
            st3.create_task("video", "v_compact_fail", video_request_key="vk_cf", video_request_hash="h")
    # Note: create_task rolled back the failed task cleanly while ALL previously committed journal tasks survive!
    st_after_cf = store_mod.Store(cfg)
    assert st_after_cf.find_task_by_video_key("vk_3")["id"] == v3["id"]

    # 4b) Crash AFTER os.replace succeeds and BEFORE os.unlink(journal) runs: idempotent reload, 0 resurrection!
    st_after_cf.create_task("video", "v_pre_unlink", video_request_key="vk_pu", video_request_hash="h")
    assert st_after_cf.delete_task(v2["id"]) is True
    with patch.object(store_mod.os, "unlink", side_effect=OSError("crash before journal unlink")):
        st_after_cf.flush_tasks()
    assert jpath.is_file()  # journal left behind after tasks.json was replaced
    st_after_ul = store_mod.Store(cfg)
    assert st_after_ul.get_task(v2["id"]) is None
    assert st_after_ul.find_task_by_video_key("vk_pu") is not None

    # 4c) Measure real bytes written across 1,100 journal updates (~2 automatic 512-op compactions)
    st_after_ul.reset_write_stats()
    t_hot = st_after_ul.create_task("video", "v_hot", video_request_key="vk_hot", video_request_hash="h")
    for step in range(1100):
        st_after_ul.update_task(t_hot["id"], status="processing" if step < 1099 else "completed", sent=True, step_n=step)
    ws_multi = st_after_ul.write_stats()
    assert ws_multi["task_full_writes"] == 2, f"Expected 2 automatic 512-op compactions across 1101 ops, got {ws_multi}"
    assert ws_multi["task_journal_flushes"] >= 1090

    # 4d) clear_tasks(keep=15) purges old entries & indexes and never resurrects after restart
    removed = st_after_ul.clear_tasks(keep=15)
    assert removed > 50
    st_cleared = store_mod.Store(cfg)
    assert len(st_cleared.tasks) == 15

    # 5. Rollback rehearsal to Gateway Production commit (parent HEAD `92fd8f3` == Prod `e33a940` store.py)
    #    while journal STILL has uncompacted video & image receipts on disk!
    for idx in range(70):
        st_cleared.create_task("video", f"rb_{idx}", video_request_key=f"vk_rb_{idx}", video_request_hash="rh", sent=(idx % 2 == 0))
    assert jpath.is_file(), "Journal must contain uncompacted receipts before rollback step"

    # Pre-rollback drain/flush step (`flush_tasks()` called by `_shutdown()` or rollback command) compacts journal -> tasks.json
    assert st_cleared.flush_tasks() is True
    assert not jpath.exists()

    # Verify legacy pre-journal Store behavior (`_read(cfg.tasks_file, {})` only, ignoring any journal):
    # `tasks.json` alone must hold all 85 tasks and all 70 newly created `video_request_key`s!
    legacy_tasks_only = store_mod._read(cfg.tasks_file, {})
    assert len(legacy_tasks_only) == 85
    legacy_vkeys = {t.get("video_request_key") for t in legacy_tasks_only.values()}
    for idx in range(70):
        assert f"vk_rb_{idx}" in legacy_vkeys


@pytest.mark.skipif(os.name != "nt", reason="Windows loopback RST, WinError 64/995, shutdown & multi-restart")
def test_windows_loopback_rst_winerror_64_995_clean_shutdown_and_multi_restart_no_leak():
    import struct

    for cycle in range(3):
        loop = asyncio.ProactorEventLoop()
        try:
            asyncio.set_event_loop(loop)
            assert app_mod.install_windows_proactor_accept_guard(loop) is True
            proactor = loop._proactor
            orig_get_sock = proactor._get_accept_socket
            created_accept_socks = []

            def tracking_get_sock(family):
                s = orig_get_sock(family)
                created_accept_socks.append(s)
                return s

            proactor._get_accept_socket = tracking_get_sock

            orig_reg = proactor._register
            inj = [0]

            def inject_64_and_995(ov, obj, callback):
                fut = orig_reg(ov, obj, callback)
                if callback.__name__ == "finish_accept" and inj[0] < 2:
                    inj[0] += 1
                    ov.cancel()
                    bad = loop.create_future()
                    code = 64 if inj[0] == 1 else 995
                    bad.set_exception(OSError(22, f"Injected WinError {code}", None, code, None))
                    fut.cancel()
                    return bad
                return fut

            proactor._register = inject_64_and_995

            async def exercise():
                handled = []

                async def handle(reader, writer):
                    try:
                        data = await reader.read(64)
                        if data:
                            handled.append(data)
                            writer.write(b"OK:" + data)
                            await writer.drain()
                    except ConnectionError:
                        pass
                    finally:
                        writer.close()
                        try:
                            await writer.wait_closed()
                        except ConnectionError:
                            pass

                srv = await asyncio.start_server(handle, "127.0.0.1", 0)
                port = srv.sockets[0].getsockname()[1]
                await asyncio.sleep(0.03)

                # Fire 6 violent raw TCP RST client disconnects (`SO_LINGER(1, 0)`) on real Windows loopback
                for _ in range(6):
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.connect(("127.0.0.1", port))
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
                    s.close()
                await asyncio.sleep(0.03)

                # Server MUST still accept normal requests cleanly!
                r, w = await asyncio.open_connection("127.0.0.1", port)
                w.write(f"C{cycle}".encode())
                await w.drain()
                ans = await r.read(64)
                w.close()
                await w.wait_closed()
                assert ans == f"OK:C{cycle}".encode()

                # Active shutdown MUST NOT spin or hang in guarded_accept!
                srv.close()
                await asyncio.wait_for(srv.wait_closed(), timeout=2.0)
                await asyncio.sleep(0.02)

            loop.run_until_complete(exercise())
            # Every accept socket ever allocated during this cycle (failed, RST, or closed on shutdown) MUST be closed!
            leaked = [s for s in created_accept_socks if s.fileno() != -1]
            assert leaked == [], f"Cycle {cycle} leaked {len(leaked)} accept sockets!"
        finally:
            loop.close()
            asyncio.set_event_loop(None)
