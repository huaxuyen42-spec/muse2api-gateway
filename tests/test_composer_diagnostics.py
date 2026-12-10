import base64
import json
from types import SimpleNamespace

import pytest

from composer_diagnostics import capture


def test_timeout_evidence_redacts_credentials(tmp_path):
    class Page:
        def js(self, script):
            if 'ready:document.readyState' in script:
                return {'text': 'fixture-secret user@example.com https://muse.ai/private?token=secret'}
            if 'outerHTML' in script:
                return '<main>fixture-secret user@example.com</main>'

        def send(self, method, params):
            assert method == 'Page.captureScreenshot'
            return {'result': {'data': base64.b64encode(b'fixture-png').decode()}}

    capture(Page(), tmp_path, {'hatch_sess': 'fixture-secret'})
    files = list((tmp_path / 'composer-diagnostics').iterdir())
    assert {f.suffix for f in files} == {'.png', '.html', '.json'}
    for file in files:
        assert b'fixture-secret' not in file.read_bytes()
        assert b'user@example.com' not in file.read_bytes()
    state = json.loads(next(f for f in files if f.suffix == '.json').read_text())
    assert state['text'] == '[REDACTED] [EMAIL] [URL]'


@pytest.mark.parametrize('capture_fails', [False, True])
def test_capture_precedes_context_disposal(monkeypatch, tmp_path, capture_fails):
    from engine import MuseEngine, MuseGenerationError
    import composer_diagnostics

    events = []
    page = SimpleNamespace(js=lambda script: 'Loading workspace', send=lambda *a, **kw: None)
    engine = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path), data_dir=str(tmp_path), login_wait=0))
    monkeypatch.setattr(engine, '_close_page', lambda: events.append('close'))
    monkeypatch.setattr(engine, '_open_page', lambda: page)
    monkeypatch.setattr(engine, '_apply_cookies', lambda *args: None)
    engine._last_http_renew['fixture'] = __import__('time').time()

    def evidence(*args):
        assert engine.page is page
        events.append('capture')
        if capture_fails:
            raise OSError('fixture: disk full')

    monkeypatch.setattr(composer_diagnostics, 'capture', evidence)
    with pytest.raises(MuseGenerationError, match='未确认会话失效'):
        engine.ensure_page({'hatch_sess': 'fixture'}, account_id='fixture')
    assert events == ['close', 'capture', 'close']


@pytest.mark.parametrize('state,body', [('hydrating', 'Connected Message'), ('no-ta', 'Connection reset by peer')])
def test_stalled_document_reloads_once_before_send(monkeypatch, tmp_path, state, body):
    from engine import MuseEngine, MuseGenerationError
    import composer_diagnostics

    events = []
    page = SimpleNamespace(js=lambda script: body, send=lambda method, params: events.append(method))
    engine = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path), data_dir=str(tmp_path), login_wait=60))
    engine._last_http_renew['fixture'] = __import__('time').time()
    monkeypatch.setattr(engine, '_close_page', lambda: None)
    monkeypatch.setattr(engine, '_open_page', lambda: page)
    monkeypatch.setattr(engine, '_apply_cookies', lambda *args: None)
    monkeypatch.setattr(composer_diagnostics, 'capture', lambda *args: events.append('capture'))

    def wait(*args, **kwargs):
        engine._ensure_local().composer_state = state
        return False

    monkeypatch.setattr(engine, '_wait_ws_ready', wait)
    with pytest.raises(MuseGenerationError):
        engine.ensure_page({'hatch_sess': 'fixture'}, account_id='fixture')
    assert events == ['Page.navigate', 'capture', 'Page.reload', 'capture']


def test_reload_recovery_requires_ready_composer(monkeypatch, tmp_path):
    from engine import MuseEngine
    import composer_diagnostics

    events = []
    page = SimpleNamespace(js=lambda script: 'Connected Message', send=lambda method, params: events.append(method))
    engine = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path), data_dir=str(tmp_path), login_wait=60))
    engine._last_http_renew['fixture'] = __import__('time').time()
    monkeypatch.setattr(engine, '_close_page', lambda: None)
    monkeypatch.setattr(engine, '_open_page', lambda: page)
    monkeypatch.setattr(engine, '_apply_cookies', lambda *args: None)
    monkeypatch.setattr(composer_diagnostics, 'capture', lambda *args: None)
    reads = iter([False, True])

    def wait(*args, **kwargs):
        engine._ensure_local().composer_state = 'hydrating'
        return next(reads)

    monkeypatch.setattr(engine, '_wait_ws_ready', wait)
    assert engine.ensure_page({'hatch_sess': 'fixture'}, account_id='fixture') is page
    assert events == ['Page.navigate', 'Page.reload']
    assert engine.current_acc_id == 'fixture'


def test_signed_out_page_never_reloads(monkeypatch, tmp_path):
    from engine import MuseEngine, MuseAuthError
    import composer_diagnostics

    events = []
    page = SimpleNamespace(js=lambda script: 'Sign in', send=lambda method, params: events.append(method))
    engine = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path), data_dir=str(tmp_path), login_wait=0))
    engine._last_http_renew['fixture'] = __import__('time').time()
    monkeypatch.setattr(engine, '_close_page', lambda: None)
    monkeypatch.setattr(engine, '_open_page', lambda: page)
    monkeypatch.setattr(engine, '_apply_cookies', lambda *args: None)
    monkeypatch.setattr(composer_diagnostics, 'capture', lambda *args: None)
    engine._ensure_local().composer_state = 'hydrating'
    with pytest.raises(MuseAuthError):
        engine.ensure_page({'hatch_sess': 'fixture'}, account_id='fixture')
    assert events == ['Page.navigate']


def test_image_failure_captures_account_and_stage(monkeypatch, tmp_path):
    from engine import MuseEngine, MuseGenerationError
    import composer_diagnostics

    engine = MuseEngine(SimpleNamespace(profile_dir=str(tmp_path), data_dir=str(tmp_path)))
    page = SimpleNamespace(js=lambda script: 0)
    engine.page = page
    monkeypatch.setattr(engine, 'ensure_page', lambda *a, **kw: page)
    monkeypatch.setattr(engine, 'reset_thread', lambda **kw: None)
    monkeypatch.setattr(engine, '_scroll_bottom', lambda: None)
    monkeypatch.setattr(engine, '_attach_images', lambda refs: {'dir':str(tmp_path / 'upload'), 'hashes':set()})
    captures = []
    monkeypatch.setattr(composer_diagnostics, 'capture', lambda *args: captures.append(args))
    with pytest.raises(MuseGenerationError, match='Reference count not confirmed'):
        engine.generate({'hatch_sess':'fixture'}, 'portrait', account_id='account-18',
                        reference_images=['one','two'], strict_image=True)
    assert captures[0][3:] == ('account-18', 'VERIFY_REFERENCES')
