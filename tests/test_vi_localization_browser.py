"""Real Chromium offline regressions for Vietnamese/EN/ZH Muse UI selectors.

Uses sanitized DOM fixtures captured from live vi-VN Muse.ai (no account, no network).
"""
from __future__ import annotations

import json
import os
import shutil
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from composer_diagnostics import capture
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


VI_SETTINGS_MENU_HTML = (
    '<div role="menu" data-state="open" data-slot="dropdown-menu-content">'
    '<div role="menuitem" id="item-shortcuts"><div><span></span></div>'
    '<div><div>Phím tắt</div></div><span>Ctrl+/</span></div>'
    '<div role="menuitem" id="item-download"><div><span></span></div>'
    '<div><div>Tải ứng dụng xuống</div></div></div>'
    '<div role="menuitem" id="item-report"><div><span></span></div>'
    '<div><div>Báo cáo vấn đề</div></div></div>'
    '<div role="separator"></div>'
    '<div role="menuitem" id="item-settings"><div><span></span></div>'
    '<div><div>Cài đặt</div></div><span>Ctrl+,</span></div>'
    '</div>'
)


def _composer_html(
    *,
    remove_label: str | None = "Gỡ file đính kèm",
    send_label: str | None = "Gửi",
    send_testid: str = "",
    send_disabled: bool = False,
    send_aria_disabled: bool = False,
    with_overlay: bool = False,
    attachment_count: int = 1,
    history_label: str = "Gỡ file đính kèm",
) -> str:
    chips = ""
    if remove_label and attachment_count:
        chip = (
            '<div><div><div><div><div><div><img alt="dummy.png"><span></span></div>'
            f'<span><button type="button" class="att-rm" aria-label="{remove_label}"><span></span></button></span>'
            '</div></div></div></div></div>'
        )
        chips = chip * attachment_count
    overlay = (
        '<div><span data-testid="hatch-composer-placeholder-overlay" title="Nhắn tin">Nhắn tin</span></div>'
        if with_overlay else ""
    )
    send_attrs = ""
    if send_testid:
        send_attrs += f' data-testid="{send_testid}"'
    if send_disabled:
        send_attrs += " disabled"
    if send_aria_disabled:
        send_attrs += ' aria-disabled="true"'
    send_btn = (
        f'<span><button type="button" id="composer-send" aria-label="{send_label}"{send_attrs}><span></span></button></span>'
        if send_label is not None or send_testid else ""
    )
    return (
        f'<aside><button type="button" id="sidebar-send" aria-label="{send_label or "Gửi"}"></button>'
        f'<button type="button" id="outside-rm" aria-label="{remove_label or "Remove attachment"}"></button></aside>'
        '<main>'
        f'<div class="chat-user-bubble"><button type="button" id="history-rm" aria-label="{history_label}"></button>'
        f'<button type="button" id="history-send" aria-label="{send_label or "Gửi"}"></button>'
        '<input id="history-file" type="file"></div>'
        '<div class="min-w-0 flex-1"><div role="button">'
        f'<div>{chips}<div><input id="composer-file" type="file" multiple>{overlay}'
        '<textarea aria-label="Nhắn tin" placeholder="Nhắn tin" style="width:400px;height:40px"></textarea>'
        '</div></div>'
        '<div><span><button type="button" id="composer-attach" aria-label="Đính kèm file"><span></span></button></span></div>'
        '<div><div><div><div><span><button type="button" id="composer-dictate" aria-label="Nhập tin nhắn bằng giọng nói">'
        '<span></span></button></span></div></div></div>'
        f'<div><div><div>{send_btn}</div></div></div></div>'
        '</div></div></main>'
    )


@pytest.fixture(scope="module")
def browser_engine(tmp_path_factory):
    chromium = _find_chromium()
    if not chromium:
        pytest.skip("Chromium/Chrome executable not available")
    tmp = tmp_path_factory.mktemp("vi-loc-browser")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    download_dir = tmp / "downloads"
    download_dir.mkdir()
    cfg = SimpleNamespace(
        chromium=chromium,
        cdp_port=port,
        home_dir=str(tmp),
        extra_path="",
        profile_dir=str(tmp / "profile"),
        data_dir=str(tmp),
        download_dir=str(download_dir),
    )
    engine = MuseEngine(cfg)
    engine.start()
    engine.page = engine._open_page()
    try:
        yield engine
    finally:
        engine.stop()


def test_settings_dock_and_menu_vi_en_zh_and_shortcut(browser_engine):
    page = browser_engine.page

    # SSR shell button (no aria-haspopup/aria-expanded) must return null until Radix mounts trigger
    page.js(
        "document.body.innerHTML="
        + json.dumps('<button type="button" id="dock-ssr" data-testid="hatch-dock-more" aria-label="Cài đặt">S</button>')
    )
    assert page.js(browser_engine._QUOTA_SETTINGS_JS) is None

    # Hydrated primary trigger (data-testid) must return coordinates; disabled must return null
    page.js(
        "document.body.innerHTML="
        + json.dumps('<button type="button" id="dock-dis" data-testid="hatch-dock-more" aria-label="Cài đặt" aria-haspopup="menu" disabled>S</button>')
    )
    assert page.js(browser_engine._QUOTA_SETTINGS_JS) is None

    page.js(
        "document.body.innerHTML="
        + json.dumps('<button type="button" id="dock" data-testid="hatch-dock-more" aria-label="Cài đặt" aria-haspopup="menu" aria-expanded="false">S</button>')
    )
    pt = json.loads(page.js(browser_engine._QUOTA_SETTINGS_JS))
    assert page.js(f"document.elementFromPoint({pt['x']},{pt['y']}).id") == "dock"

    # Fallback selector (without data-testid) must also wait for SSR -> hydrated across VI/EN/ZH
    for label in ("Cài đặt", "Settings", "設定", "设置"):
        page.js(
            "document.body.innerHTML="
            + json.dumps(f'<button type="button" id="fb-ssr" aria-label="{label}">S</button>')
        )
        assert page.js(browser_engine._QUOTA_SETTINGS_JS) is None, f"SSR fallback clicked early for {label}"

        page.js(
            "document.body.innerHTML="
            + json.dumps(f'<button type="button" id="fb-ready" aria-label="{label}" aria-haspopup="menu" aria-expanded="false">S</button>')
        )
        pt = json.loads(page.js(browser_engine._QUOTA_SETTINGS_JS))
        assert page.js(f"document.elementFromPoint({pt['x']},{pt['y']}).id") == "fb-ready"

    # Real vi-VN menu HTML: must pick item-settings (Cài đặt / Ctrl+,), never item-shortcuts (Ctrl+/)
    page.js("document.body.innerHTML=" + json.dumps(VI_SETTINGS_MENU_HTML))
    pt = json.loads(page.js(browser_engine._QUOTA_MENU_JS))
    hit_id = page.js(f"document.elementFromPoint({pt['x']},{pt['y']}).closest('[role=menuitem]').id")
    assert hit_id == "item-settings"

    # Language-independent shortcut Ctrl+, or ⌘, works for any locale
    for shortcut in ("Ctrl+,", "⌘,"):
        html = (
            '<div role="menu">'
            '<div role="menuitem" id="other"><div>Shortcuts</div><span>Ctrl+/</span></div>'
            f'<div role="menuitem" id="target"><div>Instellingen</div><span>{shortcut}</span></div>'
            '</div>'
        )
        page.js("document.body.innerHTML=" + json.dumps(html))
        pt = json.loads(page.js(browser_engine._QUOTA_MENU_JS))
        assert page.js(f"document.elementFromPoint({pt['x']},{pt['y']}).closest('[role=menuitem]').id") == "target"

    # Exact localized labels without shortcut text still work for VI/EN/ZH
    for label in ("Cài đặt", "Settings", "設定", "设置"):
        html = (
            '<div role="menu">'
            '<div role="menuitem" id="other"><div>Report</div></div>'
            f'<div role="menuitem" id="target"><div>{label}</div></div>'
            '</div>'
        )
        page.js("document.body.innerHTML=" + json.dumps(html))
        pt = json.loads(page.js(browser_engine._QUOTA_MENU_JS))
        assert page.js(f"document.elementFromPoint({pt['x']},{pt['y']}).closest('[role=menuitem]').id") == "target"

    # Closing, offscreen, or occluded menu items must return null so click never misses
    for bad_html in (
        '<div role="menu" data-state="closed"><div role="menuitem"><div>Cài đặt</div><span>Ctrl+,</span></div></div>',
        '<div role="menu" data-state="open" style="position:fixed;left:-500px;top:0"><div role="menuitem"><div>Cài đặt</div><span>Ctrl+,</span></div></div>',
        '<div role="menu" data-state="open" style="position:fixed;left:10px;top:10px"><div role="menuitem" style="width:120px;height:30px"><div>Cài đặt</div><span>Ctrl+,</span></div></div>'
        '<div style="position:fixed;left:0;top:0;width:300px;height:100px;z-index:99"></div>',
    ):
        page.js("document.body.innerHTML=" + json.dumps(bad_html))
        assert page.js(browser_engine._QUOTA_MENU_JS) is None


def test_video_viewer_dialog_close_vi_and_en(browser_engine):
    page = browser_engine.page
    for label in ("Đóng", "Close", "关闭", "關閉"):
        page.js("document.body.innerHTML=" + json.dumps(
            f'<div role="dialog" style="position:fixed;left:20px;top:20px;width:200px;height:120px">'
            f'<button type="button" id="viewer-close" aria-label="{label}" style="width:32px;height:32px">X</button>'
            f'</div>'
        ))
        rect = json.loads(page.js(browser_engine._DIALOG_CLOSE_RECT_JS))
        assert page.js(f"document.elementFromPoint({rect['x']},{rect['y']}).id") == "viewer-close"
        page.js("""(() => {
            window.__viewerClosed = 0;
            document.getElementById('viewer-close').addEventListener('click', () => {
                window.__viewerClosed++;
                document.querySelector('[role=dialog]').remove();
            });
        })()""")
        assert browser_engine._close_viewer(timeout=1.5) is True
        assert page.js("window.__viewerClosed") == 1


@pytest.mark.parametrize("remove_label,send_label", [
    ("Gỡ file đính kèm", "Gửi"),
    ("Gỡ tệp đính kèm", "Gửi tin nhắn"),
    ("Remove attachment", "Send"),
    ("移除附件", "发送"),
    ("删除附件", "傳送"),
])
def test_attachment_count_and_clear_never_clicks_send_or_outside(browser_engine, remove_label, send_label):
    page = browser_engine.page
    for with_overlay in (True, False):
        page.js("document.body.innerHTML=" + json.dumps(
            _composer_html(
                remove_label=remove_label,
                send_label=send_label,
                with_overlay=with_overlay,
                attachment_count=2,
                history_label=remove_label,
            )
        ))
        page.js("""(() => {
            window.clicked = {rm: 0, send: 0, attach: 0, dictate: 0, history: 0, outside: 0};
            document.querySelectorAll('.att-rm').forEach(b => b.addEventListener('click', () => {
                window.clicked.rm++; b.remove();
            }));
            document.getElementById('composer-send').addEventListener('click', () => window.clicked.send++);
            document.getElementById('sidebar-send').addEventListener('click', () => window.clicked.outside++);
            document.getElementById('outside-rm').addEventListener('click', () => window.clicked.outside++);
            document.getElementById('composer-attach').addEventListener('click', () => window.clicked.attach++);
            document.getElementById('composer-dictate').addEventListener('click', () => window.clicked.dictate++);
            document.getElementById('history-rm').addEventListener('click', () => window.clicked.history++);
            document.getElementById('history-send').addEventListener('click', () => window.clicked.history++);
        })()""")
        assert page.js(browser_engine._ATTACHED_COUNT_JS) == 2

        browser_engine._clear_attachments()
        clicked = page.js("window.clicked")
        assert clicked == {"rm": 2, "send": 0, "attach": 0, "dictate": 0, "history": 0, "outside": 0}, clicked
        assert page.js(browser_engine._ATTACHED_COUNT_JS) == 0


def test_send_button_vi_en_zh_and_one_send_guard(browser_engine):
    page = browser_engine.page
    for send_label, testid in (
        ("Gửi", ""),
        ("Gửi tin nhắn", ""),
        ("Send", ""),
        ("发送", ""),
        (None, "hatch-composer-send-button"),
    ):
        page.js("document.body.innerHTML=" + json.dumps(
            _composer_html(send_label=send_label, send_testid=testid, attachment_count=1)
        ))
        page.js("""(() => {
            window.sent = 0; window.wrong = 0;
            document.querySelector('textarea').value = 'prompt';
            document.getElementById('composer-send').addEventListener('click', () => window.sent++);
            ['sidebar-send', 'history-send', 'composer-attach', 'composer-dictate'].forEach(id =>
                document.getElementById(id).addEventListener('click', () => window.wrong++));
        })()""")
        state = json.loads(page.js(browser_engine._SEND_STATE_JS))
        assert state == {"v": "prompt", "btn": 1}, (send_label, state)
        assert browser_engine._click_send() == "clicked"
        assert page.js("({sent: window.sent, wrong: window.wrong})") == {"sent": 1, "wrong": 0}

    # Disabled and missing Vietnamese Send controls must fail closed (btn=2 / btn=0, never click outside)
    for kw, expected_btn, expected_res in (
        ({"send_disabled": True}, 2, "disabled"),
        ({"send_aria_disabled": True}, 2, "disabled"),
        ({"send_label": None, "send_testid": ""}, 0, "no-button"),
    ):
        page.js("document.body.innerHTML=" + json.dumps(_composer_html(**kw)))
        page.js("""(() => {
            window.wrong = 0;
            document.querySelector('textarea').value = 'prompt';
            document.querySelectorAll('button').forEach(b => b.addEventListener('click', () => window.wrong++));
        })()""")
        state = json.loads(page.js(browser_engine._SEND_STATE_JS))
        assert state["btn"] == expected_btn, (kw, state)
        assert browser_engine._click_send() == expected_res
        assert page.js("window.wrong") == 0


def test_reset_thread_dialog_close_vi_and_escape_fallback(browser_engine):
    page = browser_engine.page

    # Case 1: Vietnamese Settings dialog has tab "Chung" first and close button aria-label="Đóng"
    page.js("document.body.innerHTML=" + json.dumps(
        '<div role="dialog">'
        '<button type="button" id="tab-general">Chung</button>'
        '<button type="button" id="close-vi" aria-label="Đóng"></button>'
        '</div>'
        '<textarea></textarea>'
    ))
    page.js("""(() => {
        window.tabClicks = 0; window.closeClicks = 0;
        document.getElementById('tab-general').addEventListener('click', () => window.tabClicks++);
        document.getElementById('close-vi').addEventListener('click', () => {
            window.closeClicks++;
            document.querySelector('[role=dialog]').remove();
        });
    })()""")
    browser_engine.reset_thread(for_chat=True)
    assert page.js("({tab: window.tabClicks, close: window.closeClicks})") == {"tab": 0, "close": 1}

    # Case 2: Dialog with NO close button must dispatch Escape instead of clicking confirm/first button
    page.js("document.body.innerHTML=" + json.dumps(
        '<div role="dialog">'
        '<button type="button" id="confirm">Xác nhận</button>'
        '</div>'
        '<textarea></textarea>'
    ))
    page.js("""(() => {
        window.confirmClicks = 0; window.escEvents = 0;
        document.getElementById('confirm').addEventListener('click', () => window.confirmClicks++);
        document.addEventListener('keydown', e => { if (e.key === 'Escape') window.escEvents++; });
    })()""")
    browser_engine.reset_thread(for_chat=True)
    assert page.js("({confirm: window.confirmClicks, esc: window.escEvents})") == {"confirm": 0, "esc": 1}


def test_composer_diagnostics_counts_vi_en_zh_attachments(browser_engine, tmp_path):
    page = browser_engine.page
    for label in ("Gỡ file đính kèm", "Remove attachment", "移除附件"):
        page.js("document.body.innerHTML=" + json.dumps(
            _composer_html(remove_label=label, attachment_count=2, history_label=label)
        ))
        out_dir = tmp_path / label.replace(" ", "_")
        capture(page, out_dir, {"hatch_sess": "fixture-secret"}, account_id="dev_acc", wait_state="ATTACH_REFERENCES")
        json_file = next((out_dir / "composer-diagnostics").glob("*.json"))
        state = json.loads(json_file.read_text(encoding="utf-8"))
        assert state["attachments"] == 2, (label, state)
