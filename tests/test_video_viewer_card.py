"""Offline regression for poster-only video cards (data-hatch-video-wrapper):
Muse renders a poster <img> inside a role="button" wrapper in the chat bubble and mounts the
real <video> only after opening the modal dialog. Must ignore outside avatar <video> nodes,
skip transient 0x0 poster blobs on <video>, extract the dialog video bytes, wait for dialog
unmount on close, and refuse poster-only fallback."""
import base64
import importlib.util
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
source = next((a for a in sys.argv[1:] if not a.startswith('--')), str(ROOT / 'engine.py'))
spec = importlib.util.spec_from_file_location('candidate', source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
checks = 0


def ok(cond, label):
    global checks
    assert cond, label
    checks += 1
    print('PASS', label)


def png_url(w, h, rgb):
    raw = b''.join(b'\x00' + bytes(rgb) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    data = (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))
    return 'data:image/png;base64,' + base64.b64encode(data).decode()


POSTER = png_url(498, 885, (180, 90, 40))
FAKE_MP4 = b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom' + b'\x00' * 128
MP4_URL = 'data:video/mp4;base64,' + base64.b64encode(FAKE_MP4).decode()
AVATAR_URL = 'data:video/mp4;base64,' + base64.b64encode(b'\x00\x00\x00\x18ftypisom' + b'A' * 64).decode()


def card_js(poster, dialog_video, transient_poster_src=None):
    return '''document.body.innerHTML=`
      <video id="avatar" src="%s"></video>
      <div data-testid="hatch-chat-attachment-presentation-video">
        <div id="wrap" role="button" tabindex="0" data-hatch-video-wrapper="true"
             data-hatch-video-ready="false" aria-label="Open animated video clip.mp4">
          <img src="%s"><span>0:10</span>
        </div>
      </div>`;
      window.clicks=0; window.viewerClosed=0;
      document.getElementById('wrap').addEventListener('click',function(){
        window.clicks++;
        var v=%s, transientSrc=%s;
        setTimeout(function(){
          var body = transientSrc ? '<video id="realvid" src="'+transientSrc+'"></video>' : (v ? '<video id="realvid" src="'+v+'"></video>' : '<p>loading</p>');
          document.body.insertAdjacentHTML('beforeend',
            '<div role="dialog" id="viewer" style="position:fixed;inset:0;"><button aria-label="Close" id="closeBtn" style="width:36px;height:36px;">X</button>'+body+'</div>');
          document.getElementById('closeBtn').addEventListener('click',function(){
            setTimeout(function(){var d=document.getElementById('viewer'); if(d){d.remove(); window.viewerClosed++;}}, 200);
          });
          var rv=document.getElementById('realvid');
          if(rv && v){
            var readyDelay = transientSrc ? 700 : 100;
            setTimeout(function(){
              rv.src=v;
              Object.defineProperty(rv,'videoWidth',{configurable:true,get:function(){return 720;}});
              Object.defineProperty(rv,'videoHeight',{configurable:true,get:function(){return 1280;}});
              Object.defineProperty(rv,'readyState',{configurable:true,get:function(){return 4;}});
            }, readyDelay);
          }
        }, 200);
      });''' % (AVATAR_URL, poster, json.dumps(dialog_video), json.dumps(transient_poster_src))


with tempfile.TemporaryDirectory(prefix='muse-video-card-test-', dir=Path.home(), ignore_cleanup_errors=True) as tmp:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    chromium = os.environ.get('MUSE2API_CHROMIUM') or next(
        (shutil.which(n) for n in ('chromium', 'chromium-browser', 'google-chrome',
                                   r'C:\Program Files\Google\Chrome\Application\chrome.exe')
         if shutil.which(n) or os.path.isfile(n)), None)
    if not chromium:
        raise SystemExit('Chromium required; set MUSE2API_CHROMIUM to its executable.')
    cfg = SimpleNamespace(chromium=chromium, cdp_port=port, home_dir=str(Path.home()), extra_path='',
                          profile_dir=tmp + '/profile', data_dir=tmp, download_dir=tmp + '/downloads',
                          media_dir=tmp + '/media')
    Path(cfg.download_dir).mkdir()
    engine = module.MuseEngine(cfg)
    try:
        engine.start()
        page = engine._open_page()
        engine.page = page
        engine._scroll_bottom = lambda: None
        engine._agent_count = lambda: 0

        # 1. Poster-only video wrapper detected; transient 0x0 poster blob on <video> is skipped
        #    until decoded 720x1280 stream arrives; avatar video ignored; async Close waited.
        page.js('document.body.innerHTML="";')
        def send_with_video(prompt):
            page.js(card_js(POSTER, MP4_URL, transient_poster_src=POSTER))
            return 'clicked'
        engine._send = send_with_video
        res = engine._generate_attached('duck', 'video', time.monotonic() + 20, None, None, set())
        ok(res['kind'] == 'video' and res['ext'] == '.mp4' and (res['w'], res['h']) == (720, 1280),
           'video card skips 0x0 poster blob and delivers 720x1280 mp4')
        ok(Path(res['path']).read_bytes() == FAKE_MP4, 'dialog video bytes extracted (avatar video ignored)')
        ok(page.js('window.viewerClosed') == 1 and page.js("!!document.getElementById('viewer')") is False,
           'dialog closed and unmounted via Close button')

        # 2. Image request must not select a video wrapper card.
        att_for_image = engine._wait_attachment('', 1, 'image')
        ok(att_for_image is None, 'image request ignores poster-only video wrapper')

        # 3. Dialog opens with only a 0x0 <video> (or no <video>) -> fails closed, never returns poster.
        page.js('document.body.innerHTML="";')
        def send_empty_dialog(prompt):
            page.js(card_js(POSTER, None, transient_poster_src=POSTER))
            return 'clicked'
        engine._send = send_empty_dialog
        engine._full_video_src = lambda a, timeout=1.5: module.MuseEngine._full_video_src(engine, a, timeout=1.5)
        try:
            engine._generate_attached('duck', 'video', time.monotonic() + 3.5, None, None, set())
            ok(False, 'poster-only video card without decoded dialog video must fail')
        except module.MuseGenerationError as exc:
            ok('视频查看器' in str(exc) or '超时' in str(exc), 'missing decoded dialog video fails closed: %s' % exc)
        ok(page.js("!!document.getElementById('viewer')") is False, 'dialog cleaned up after failure')

        # 4. Async dialog unmount via Escape (like Radix transition): _close_viewer waits until removed.
        page.js('''document.body.innerHTML='<div role="dialog" id="viewer"><p>animating</p></div>';
                   document.addEventListener('keydown',function(e){
                     if(e.key==='Escape'){
                       setTimeout(function(){var d=document.getElementById('viewer'); if(d) d.remove();}, 400);
                     }
                   });''')
        t0 = time.time()
        closed = engine._close_viewer(timeout=3.0)
        elapsed = time.time() - t0
        ok(closed is True and elapsed >= 0.35 and page.js("!!document.getElementById('viewer')") is False,
           'async dialog unmount waited until removed (%.2fs)' % elapsed)

        # 5. Stubborn dialog that refuses to close returns False after timeout.
        page.js('''document.body.innerHTML='<div role="dialog" id="stuck"><p>stuck</p></div>';''')
        ok(engine._close_viewer(timeout=0.5) is False, 'unclosable dialog reports False instead of silent success')
    finally:
        try:
            engine.stop()
        except Exception:
            pass
print('VIDEO_VIEWER_CARD %d passed' % checks)
