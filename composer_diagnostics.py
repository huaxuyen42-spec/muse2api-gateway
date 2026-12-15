"""Save redacted evidence before a failed composer context is disposed."""
import base64
import json
from pathlib import Path
import re
import time


def capture(page, directory, cookies, account_id=None, wait_state=None):
    secrets = [v for v in cookies.values() if isinstance(v, str) and len(v) > 3]

    def redact(text):
        for value in secrets:
            text = text.replace(value, '[REDACTED]')
        text = re.sub(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', '[EMAIL]', text)
        return re.sub(r'https?://[^\s<>"\']+', '[URL]', text)

    state = page.js("""(() => {
      const ta=document.querySelector('textarea');
      const h=document.querySelector('[data-hatch-shell-hydration-state]');
      const attRx=/remove\\s*attachment|移除附件|删除附件|gỡ\\s*(?:file|tệp)\\s*đính\\s*kèm/iu;
      const bubble='[class*=chat-user-bubble],[class*="group/msg"],[class*=hatch-chat-groupable-bubble]';
      const ov=document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
      const legacy=ov?(ov.closest('form')||ov.parentElement?.parentElement?.parentElement):null;
      const roots=legacy?[legacy]:ta?(ta.closest('form')?[ta.closest('form')]:(()=>{
        const out=[]; let el=ta.parentElement;
        for(let i=0;i<4&&el&&el!==document.body;i++){out.push(el);el=el.parentElement;}
        return out;
      })()):[];
      let attachments=0;
      for(const r of roots){
        const n=[...r.querySelectorAll('button[aria-label]')].filter(
          b=>attRx.test((b.getAttribute('aria-label')||'').trim())&&!b.closest(bubble)).length;
        if(n){attachments=n;break;}
      }
      return {path:location.pathname,ready:document.readyState,textarea:!!ta,
        draft_length:ta?.value?.length ?? 0,
        attachments,
        buttons:[...document.querySelectorAll('button')].filter(e=>e.getClientRects().length).map(e=>({label:e.getAttribute('aria-label')||e.innerText,disabled:e.disabled})).slice(-30),
        disabled:ta?.disabled ?? null,hydration:h?.getAttribute('data-hatch-shell-hydration-state') ?? null,
        text:document.body?.innerText||'',dialogs:[...document.querySelectorAll('[role=dialog],[aria-modal=true]')].map(e=>e.innerText)};
    })()""")
    state.update(account_id=account_id, wait_state=wait_state)
    # Change only a failed isolated context, immediately before its disposal.
    page.js("""(() => {
      const secrets=%s;
      const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
      let n; while(n=w.nextNode()) {
        for(const s of secrets) n.textContent=n.textContent.split(s).join('[REDACTED]');
        n.textContent=n.textContent.replace(/[\\w.+-]+@[\\w.-]+\\.[A-Za-z]{2,}/g,'[EMAIL]');
      }
      document.querySelectorAll('img,input').forEach(e=>{e.style.visibility='hidden';e.removeAttribute('value');});
      document.querySelectorAll('textarea').forEach(e=>{e.value='';});
    })()""" % json.dumps(secrets))
    shot = page.send('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': False})
    markup = page.js("""(() => {
      const c=document.documentElement.cloneNode(true);
      c.querySelectorAll('script,style,link,meta,svg').forEach(e=>e.remove());
      c.querySelectorAll('*').forEach(e=>{for(const a of [...e.attributes])
        if(!/^(role|type|disabled|contenteditable|aria-modal|aria-disabled|aria-label|placeholder|data-testid|data-hatch-shell-hydration-state|class)$/.test(a.name)) e.removeAttribute(a.name);});
      return '<!doctype html>'+c.outerHTML;
    })()""")
    root = Path(directory) / 'composer-diagnostics'
    root.mkdir(parents=True, exist_ok=True)
    safe_id = account_id if account_id and re.fullmatch(r'[a-zA-Z0-9_-]+', account_id) else 'unknown'
    stem = root / f'{safe_id}-{time.time_ns()}'
    stem.with_suffix('.json').write_text(redact(json.dumps(state, indent=2)), encoding='utf-8')
    stem.with_suffix('.html').write_text(redact(markup), encoding='utf-8')
    stem.with_suffix('.png').write_bytes(base64.b64decode(shot['result']['data']))
