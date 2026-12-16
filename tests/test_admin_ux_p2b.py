"""Headless Chromium regressions for Phase 2B Admin UX (#87 & #88):
- #87: Managed deployment suppresses false update banner on same-version commit drift,
       still notifies on a truly newer version, and clears topbar alert pill on dismiss.
- #88: Pasting a valid API Key auto-verifies without persisting; pasting an invalid key
       keeps the working key intact; Enter saves to localStorage; public update checks
       never falsely mark the page as logged in.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cdp import CDP

VALID_KEY = "valid-admin-key-fixture"


def _find_chrome():
    for c in (
        os.environ.get("MUSE2API_CHROMIUM", ""),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ):
        if c and os.path.isfile(c):
            return c
    raise RuntimeError("Chromium/Chrome not found")


def test_managed_update_drift_and_pasted_key_verification(tmp_path):
    html = (ROOT / "admin.html").read_bytes()
    state = {
        "repo": {
            "repo_url": "https://github.com/huaxuyen42-spec/muse2api-gateway",
            "repo_ref": "main",
            "local_version": "1.6.15",
            "remote_version": "1.6.15",
            "local_sha": "1111111",
            "remote_sha": "2222222",
            "up_to_date": False,
            "has_update": True,
            "check_error": "",
            "managed_deployment": True,
            "highlights": [],
            "highlights_en": [],
            "recent_commits": [],
        }
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def _send(self, code, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/", "/admin"):
                return self._send(200, html, "text/html; charset=utf-8")
            if path == "/admin/update/check":
                # Public check (no auth required) — must NOT prove login (#88)
                return self._send(200, state["repo"])
            auth = self.headers.get("Authorization") or ""
            if auth != f"Bearer {VALID_KEY}":
                return self._send(401, {"detail": "unauthorized"})
            if path == "/admin/status":
                return self._send(200, {"browser_running": True, "media_count": 0, "status": "ok"})
            if path == "/admin/accounts":
                return self._send(200, {"accounts": [], "stats": {"total": 0, "healthy": 0}})
            if path == "/admin/apikey":
                return self._send(200, {"api_key": VALID_KEY})
            return self._send(200, {"state": "idle", "items": [], "counts": {"total": 0}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        cdp_port = s.getsockname()[1]

    prof = tmp_path / "chrome-prof"
    proc = subprocess.Popen(
        [
            _find_chrome(), "--headless=new", "--no-sandbox", "--disable-gpu",
            "--remote-allow-origins=*", f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={prof}", f"http://127.0.0.1:{server.server_port}/admin",
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    page = None
    try:
        for _ in range(100):
            try:
                tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1).read())
                tab = next(x for x in tabs if x.get("type") == "page" and x.get("webSocketDebuggerUrl"))
                page = CDP(tab["webSocketDebuggerUrl"], timeout=15)
                break
            except Exception:
                time.sleep(0.1)
        assert page is not None

        def wait_js(expr, timeout=8.0):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if page.js(expr) is True:
                    return
                time.sleep(0.1)
            raise AssertionError(f"Condition timed out: {expr}; got={page.js(expr)!r}")

        # 1) Logged-out initial load: public /admin/update/check succeeded, yet authOK MUST stay false (#88)
        wait_js("document.getElementById('authBanner').classList.contains('show')")
        assert page.js("authOK") is False

        # 2) #87 same-version commit drift in managed deployment -> NO false banner or alert pill!
        wait_js("(() => { const t = document.getElementById('repoBadge').textContent; return t.includes('同版本') || t.includes('Same version'); })()")
        assert page.js("document.getElementById('updateBanner').classList.contains('show')") is False
        assert page.js("document.getElementById('btnRepoTop').classList.contains('updpill-alert')") is False

        # 3) #87 genuinely newer remote_version in managed deployment -> DOES notify, and dismiss clears pill!
        state["repo"] = {**state["repo"], "remote_version": "1.6.16", "remote_sha": "3333333"}
        page.js("loadRepoStatus(false)", await_promise=True)
        assert page.js("document.getElementById('updateBanner').classList.contains('show')") is True
        assert page.js("document.getElementById('btnRepoTop').classList.contains('updpill-alert')") is True
        page.js("dismissUpdateBanner()")
        assert page.js("document.getElementById('updateBanner').classList.contains('show')") is False
        assert page.js("document.getElementById('btnRepoTop').classList.contains('updpill-alert')") is False

        # 4) #88 paste valid API Key -> auto-verifies & logs in for this page without writing localStorage!
        page.js(f"""(() => {{
          const inp = document.getElementById('key');
          inp.value = {json.dumps(VALID_KEY)};
          inp.dispatchEvent(new InputEvent('input', {{ bubbles: true, inputType: 'insertFromPaste', data: {json.dumps(VALID_KEY)} }}));
        }})()""")
        wait_js("authOK === true")
        assert page.js("document.getElementById('authBanner').classList.contains('show')") is False
        assert page.js("localStorage.getItem('muse2api_key')") is None

        # 5) #88 paste invalid API Key -> restores working key & keeps authOK === true
        page.js("""(() => {
          const inp = document.getElementById('key');
          inp.value = 'wrong-key-999';
          inp.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertFromPaste', data: 'wrong-key-999' }));
        })()""")
        wait_js(f"document.getElementById('key').value === {json.dumps(VALID_KEY)}")
        assert page.js("authOK") is True

        # 6) #88 pressing Enter persists the valid key to localStorage
        page.js("""(() => {
          const inp = document.getElementById('key');
          inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
        })()""")
        wait_js(f"localStorage.getItem('muse2api_key') === {json.dumps(VALID_KEY)}")
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        server.shutdown()
