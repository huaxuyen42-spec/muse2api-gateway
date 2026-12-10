import base64
import io
import json
from pathlib import Path
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient
from PIL import Image
import pytest


@pytest.mark.parametrize('persisted', [True, False])
def test_strict_composer_click_requires_durable_marker(monkeypatch, persisted):
    from engine import MuseEngine

    engine = MuseEngine.__new__(MuseEngine)
    events = []

    class Page:
        def js(self, expression):
            if expression == engine._SEND_STATE_JS:
                return '{"v":"portrait","btn":1}'
            if 'getBoundingClientRect' in expression:
                return '{"x":10,"y":10}'
            return 8

        def send(self, method, params):
            assert method == 'Input.dispatchMouseEvent'

    monkeypatch.setattr(MuseEngine, 'page', Page())
    monkeypatch.setattr(engine, '_click_send', lambda: events.append('click') or 'clicked')

    def mark_sent():
        events.append('persist')
        if not persisted:
            raise OSError('fixture: write failed')

    if persisted:
        assert engine._send('portrait', one_send=mark_sent) == 'clicked'
        assert events == ['persist', 'click']
    else:
        with pytest.raises(OSError):
            engine._send('portrait', one_send=mark_sent)
        assert events == ['persist']


def test_pinned_image_receipt(monkeypatch, tmp_path):
    monkeypatch.setenv('MUSE2API_HOME', str(tmp_path))
    monkeypatch.setenv('MUSE2API_PROFILE_ROOT', str(tmp_path / 'profile'))
    monkeypatch.setenv('MUSE2API_KEY', 'fixture-only')
    import app
    import flowkit_image

    account = app.store.add_account({'hatch_sess': 'fixture'}, 'test')
    account_id = account['id']
    ref = io.BytesIO()
    Image.new('RGB', (90, 160), 'red').save(ref, 'PNG')
    encoded = 'data:image/png;base64,' + base64.b64encode(ref.getvalue()).decode()
    name = 'a' * 32 + '.png'
    Image.new('RGB', (900, 1600), 'blue').save(Path(app.CFG.media_dir) / name)
    release = Event()
    calls = []

    def generate(prompt, kind, timeout, **kw):
        calls.append(kw['account_id'])
        assert kind == 'image' and kw['strict_account']
        assert kw['reference_images'] == [encoded, encoded]
        assert 'First image: KOL' in prompt
        assert release.wait(3)
        kw['on_send']()
        disk = json.loads(Path(app.CFG.tasks_file).read_bytes())
        assert len(disk) == 1 and next(iter(disk.values()))['sent'] is True
        return dict(filename=name, kind='image'), account_id

    monkeypatch.setattr(flowkit_image, '_run_generation', generate)
    client = TestClient(app.app, headers={'Authorization': 'Bearer fixture-only', 'Idempotency-Key': 'same'})
    url = '/v1/images/tasks'
    body = dict(prompt='A portrait', n=1, aspect_ratio='9:16', reference_roles=['KOL', 'REF_A'],
                images=[encoded, encoded], account_id=account_id)
    first = client.post(url, json=body)
    assert first.status_code == 202, first.text
    task = first.json()
    assert client.post(url, json=body).json()['id'] == task['id']
    assert client.post(url, json=dict(body, prompt='Other')).status_code == 409
    assert client.get(url + '/by-key').json()['id'] == task['id']
    release.set()
    deadline = monotonic() + 5
    while monotonic() < deadline:
        outcome = client.get(url + '/' + task['id']).json()
        if outcome['status'] in ('completed', 'failed'):
            break
        sleep(.02)
    assert outcome['status'] == 'completed', outcome
    assert outcome['result']['width'] == 900 and outcome['result']['height'] == 1600
    assert calls == [account_id]


def test_media_webp_uses_portable_mime(monkeypatch, tmp_path):
    import app
    monkeypatch.setattr(app.CFG, 'base_dir', str(tmp_path))
    media = Path(app.CFG.media_dir)
    media.mkdir(parents=True)
    name = 'b' * 32 + '.webp'
    Image.new('RGB', (32, 48), 'blue').save(media / name, 'WEBP')
    response = TestClient(app.app).get('/v1/media/' + name)
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/webp'
