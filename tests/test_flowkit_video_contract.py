"""FlowKit patch contract for /v1/videos. Offline: no browser, network or live account.

Run: python tests/test_flowkit_video_contract.py
"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unicodedata import normalize
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Error excerpts from the ten screenshots, in order and without product details.
VI_REGION_REPLIES = (
    "Hệ thống báo video generation không khả dụng với tài khoản này ở quốc gia/khu vực hiện tại.",
    "Công cụ tạo video vẫn đang bị chặn với lỗi 403: video generation không khả dụng cho tài khoản này ở quốc gia/khu vực hiện tại.",
    "Công cụ tạo video vẫn đang bị chặn với lỗi 403: video generation không khả dụng cho tài khoản này ở quốc gia/khu vực hiện tại.",
    "Công cụ tạo video vừa báo lỗi 403: video generation không khả dụng cho tài khoản này ở quốc gia/khu vực hiện tại.",
    "Xin lỗi, clip này mình không tạo được: hệ thống vừa báo tạo video không khả dụng cho tài khoản này ở quốc gia/khu vực hiện tại.",
    "Hệ thống vừa báo tạo video không khả dụng cho tài khoản này ở quốc gia/khu vực hiện tại.",
    "Lý do là tạo video hiện không khả dụng với tài khoản này ở khu vực hiện tại, đây là giới hạn cố định chứ không phải lỗi tạm thời.",
    "Lý do là tạo video hiện không khả dụng với tài khoản này ở khu vực hiện tại, đây là giới hạn cố định chứ không phải lỗi tạm thời.",
    "Lý do là tạo video hiện không khả dụng với tài khoản này ở khu vực hiện tại, đây là giới hạn cố định chứ không phải lỗi tạm thời.",
    "Hệ thống báo tạo video không khả dụng với tài khoản này ở quốc gia/khu vực hiện tại.",
)


class Response:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return json.loads(self.body)


async def call(app, method, path, body=None, headers=None):
    hdr = {"authorization": "Bearer test-only", **(headers or {})}
    raw = json.dumps(body).encode() if body is not None else b""
    if body is not None:
        hdr["content-type"] = "application/json"
    hdr["content-length"] = str(len(raw))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "",
             "headers": [(k.lower().encode(), v.encode()) for k, v in hdr.items()],
             "server": ("test", 80), "client": ("test", 1)}
    messages, done = [], [False]

    async def receive():
        if not done[0]:
            done[0] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    return Response(status, b"".join(m.get("body", b"") for m in messages))


def wait_terminal(app, tid, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        task = app.store.get_task(tid)
        if task and task.get("status") not in ("queued", "processing"):
            return task
        time.sleep(0.02)
    raise AssertionError(f"task {tid} did not finish: {app.store.get_task(tid)}")


async def main(home):
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="test-only",
                      MUSE2API_CONCURRENCY="4", MUSE2API_PUBLIC_BASE="")
    spec = importlib.util.spec_from_file_location("flowkit_video_contract", ROOT / "app.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    for name in ("one", "two", "three"):
        m.store.add_account({"hatch_sess": name, "hatch_vml": name}, name)
    ids = {a["label"]: a["id"] for a in m.store.list_accounts()}

    calls: list[str] = []
    gate = threading.Event()
    plan: dict[str, tuple] = {}

    def generate(cookies, prompt, **kwargs):
        name = cookies["hatch_sess"]
        calls.append(name)
        outcome, send_first, text = plan.get(name, ("ok", True, ""))
        if send_first and kwargs.get("on_send"):
            kwargs["on_send"]()
        if outcome == "block":
            gate.wait(5)
            outcome = "ok"
        if outcome == "ok":
            return {"filename": f"{name}.mp4", "size": 1, "kind": "video"}
        if outcome == "busy":
            raise m.MuseServiceBusyError(text or "overload 503")
        if outcome == "refuse":
            raise m.MuseModelRefusalError(text)
        if outcome == "auth":
            raise m.MuseAuthError(text or "401")
        raise m.MuseGenerationError(text)

    patches = [patch.object(m, "_renew_and_persist", side_effect=lambda ident, **_: m.store.get_account(ident)),
               patch.object(m, "_bind_account_proxy"), patch.object(m, "_clear_account_proxy"),
               patch.object(m, "_sync_cookies"), patch.object(m.engine, "start"),
               patch.object(m.engine, "reset_thread"), patch.object(m.engine, "close_current_page"),
               patch.object(m.engine, "generate", side_effect=generate),
               patch.object(m, "BUSY_RETRIES", 3), patch.object(m, "BUSY_RETRY_DELAY", 0.0),
               patch.object(m, "BUSY_RETRY_MIN_REMAINING", 0.0), patch.object(m, "VIDEO_HEDGE", True)]
    for p in patches:
        p.start()
    try:
        async def submit(body, key=None):
            headers = {"idempotency-key": key} if key else None
            return await call(m.app, "POST", "/v1/videos", {"prompt": "p", "duration": 8, **body}, headers)

        def reset(new_plan=None):
            calls.clear()
            plan.clear()
            plan.update(new_plan or {})

        # 1. Pinned success runs once on exactly that account.
        reset()
        r = await submit({"account_id": ids["two"]})
        assert r.status_code == 200, r.body
        assert r.json()["account_id"] == ids["two"], r.json()
        task = wait_terminal(m, r.json()["id"])
        assert task["status"] == "completed" and task["account"] == ids["two"], task
        assert task["sent"] is True and calls == ["two"], (task, calls)
        print("PASS: pinned video runs once on the chosen account")

        # 2. Pinned failure is never retried, rotated or hedged, even with busy retries armed.
        with m._OVERLOAD_LOCK:
            m._last_overload = time.monotonic()
        cases = [
            ("busy", True, "service overloaded 503", "SERVICE_BUSY"),
            ("refuse", True, "Could not generate that video, it isn't available in your country or region", "REFUSAL_REGION"),
            ("refuse", True, "视频生成在您当前国家/地区不可用，重试也无法解决。", "REFUSAL_REGION"),
            ("refuse", True, "You have reached your daily video limit, try again tomorrow", "LIMIT_REACHED"),
            ("refuse", True, "Hết giới hạn tạo video 24 giờ rồi, nên video này chưa tạo được.", "LIMIT_REACHED"),
            ("refuse", True, "Video generation failed due to daily budget limit", "LIMIT_REACHED"),
            ("refuse", True, "24-hour video generation limit reached", "LIMIT_REACHED"),
            ("refuse", True, "I can't create that because it violates policy", "REFUSAL_POLICY"),
            ("refuse", True, "I can't create that video because it exceeds the content length limit", "REFUSAL_POLICY"),
            ("refuse", True, "Không thể tạo video do chính sách nội dung. Bối cảnh diễn ra trong 24 giờ.", "REFUSAL_POLICY"),
            ("refuse", True, "Lỗi 403: không có quyền truy cập.", "REFUSAL_POLICY"),
            ("refuse", True, "Không tạo được video do chính sách nội dung. Cảnh quay ở khu vực hiện tại.", "REFUSAL_POLICY"),
            ("refuse", True, "Tạo video không khả dụng do hết quota. Khu vực hiện tại: Việt Nam.", "REFUSAL_POLICY"),
            ("error", True, "账号额度不足", "QUOTA_EXHAUSTED"),
            ("error", True, "等待生成超时，未出现新的生成结果", "TIMEOUT"),
            ("error", True, "提示词没有发出去（1 个附件 仍在输入框里）", "UNKNOWN_AFTER_SEND"),
            ("error", False, "找不到上传控件，已停止生成", "NOT_SENT"),
            ("auth", False, "会话认证失败", "AUTH"),
        ]
        cases += [("refuse", True, text, "REFUSAL_REGION") for text in VI_REGION_REPLIES]
        cases.append(("refuse", True, normalize("NFD", "Tạo video không được hỗ trợ ở quốc gia hiện tại."),
                      "REFUSAL_REGION"))
        for outcome, send_first, text, code in cases:
            reset({"one": (outcome, send_first, text)})
            r = await submit({"account_id": ids["one"]})
            task = wait_terminal(m, r.json()["id"])
            assert task["status"] == "failed", task
            detail = (await call(m.app, "GET", f"/v1/videos/{task['id']}")).json()
            assert detail["error_code"] == code, (text, code, detail["error_code"])
            assert task["sent"] is send_first, task
            assert calls == ["one"], (code, calls)
            m.store.mark(ids["one"], True, "")
        reset({"one": ("refuse", True, "Daily video limit reached. Resets at 2030-01-02T09:00:00+07:00.")})
        r = await submit({"account_id": ids["one"]})
        task = wait_terminal(m, r.json()["id"])
        detail = (await call(m.app, "GET", f"/v1/videos/{task['id']}")).json()
        assert detail["error_code"] == "LIMIT_REACHED"
        assert detail["video_limit_reset_at"] == "2030-01-02T02:00:00Z"
        assert m.video_limit_reset_at("Resets at 2030-01-02T09:00:00") is None
        with m._OVERLOAD_LOCK:
            m._last_overload = 0.0
        print("PASS: pinned failures run once and carry a stable error_code + sent flag")
        print(f"PASS: {len(VI_REGION_REPLIES)} Vietnamese region samples from screenshots")

        # 3. Unknown or disabled account is refused before a task exists.
        before = len(m.store.tasks)
        r = await submit({"account_id": "no-such-account"})
        assert r.status_code == 409 and len(m.store.tasks) == before, (r.status_code, r.body)
        m.store.update_account(ids["three"], enabled=False)
        r = await submit({"account_id": ids["three"]})
        assert r.status_code == 409 and len(m.store.tasks) == before, (r.status_code, r.body)
        m.store.update_account(ids["three"], enabled=True)
        print("PASS: unknown/disabled account_id is rejected without creating a task")

        # 4. Idempotency-Key returns the same task and never submits twice.
        reset()
        first = await submit({"account_id": ids["two"]}, key="clip-1-attempt-1")
        again = await submit({"account_id": ids["two"]}, key="clip-1-attempt-1")
        assert first.json()["id"] == again.json()["id"], (first.body, again.body)
        wait_terminal(m, first.json()["id"])
        assert calls == ["two"], calls
        clash = await submit({"account_id": ids["one"]}, key="clip-1-attempt-1")
        assert clash.status_code == 409, clash.body
        print("PASS: Idempotency-Key replays the same task; a changed body is refused")

        # 5. /admin/accounts reports which account is busy right now.
        reset({"three": ("block", True, "")})
        gate.clear()
        r = await submit({"account_id": ids["three"]})
        for _ in range(200):
            if ids["three"] in m.ACCOUNT_POOL.busy_accounts:
                break
            time.sleep(0.01)
        listing = (await call(m.app, "GET", "/admin/accounts")).json()["accounts"]
        busy = {a["label"]: a["busy"] for a in listing}
        assert busy == {"one": False, "two": False, "three": True}, busy
        gate.set()
        wait_terminal(m, r.json()["id"])
        listing = (await call(m.app, "GET", "/admin/accounts")).json()["accounts"]
        assert not any(a["busy"] for a in listing), listing
        print("PASS: /admin/accounts exposes the busy flag")

        # 6. Unpinned requests keep upstream behaviour (rotate once after a failure).
        reset({"one": ("error", True, "x"), "two": ("error", True, "x"), "three": ("error", True, "x")})
        r = await submit({})
        task = wait_terminal(m, r.json()["id"])
        assert task["status"] == "failed" and len(calls) == 2 and len(set(calls)) == 2, (task, calls)
        assert "account_id" in r.json() and r.json()["account_id"] is None
        print("PASS: unpinned videos still rotate as before")

        # 7. Restart: never-sent tasks become NOT_SENT, others INTERRUPTED.
        queued = m.store.create_task("video", "q")
        m.store.update_task(queued["id"], sent=False)
        running = m.store.create_task("video", "r")
        m.store.update_task(running["id"], status="processing", sent=True)
        legacy = m.store.create_task("video", "l")
        async def no_loop():
            return None
        with patch.object(m, "_keepalive_loop", no_loop):
            await m._startup()
        assert m.store.get_task(queued["id"])["error_code"] == "NOT_SENT"
        assert m.store.get_task(running["id"])["error_code"] == "INTERRUPTED"
        assert m.store.get_task(legacy["id"])["error_code"] == "INTERRUPTED"
        print("PASS: restart marks never-sent tasks NOT_SENT and the rest INTERRUPTED")

        assert not m.GEN_LOCK.locked() and not m.ACCOUNT_POOL.busy_accounts
        print("PASS: no slot or account lease leaked")
    finally:
        for p in reversed(patches):
            p.stop()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        asyncio.run(main(home))
    print("ALL FLOWKIT VIDEO CONTRACT CHECKS PASSED")
