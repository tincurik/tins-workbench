"""Vault form: the owner types phone, BSN, IBAN and the rest into his personal-info vault himself (23-10-2026).

The owner said yes to adding phone, BSN and IBAN to the vault (privacy audit 23-10), he runs no commands, and an agent may never
hold or type these values. So a value goes from his browser to this server and into the vault file (tools/vault.py
`set_field`) and nowhere else: not a chat, not an agent, not a log. The response says "saved <field>" and nothing more.

Routes (a service: no nav entry; linked from the Usage card, next to API credits):
    GET  /api/vault/page     the form
    GET  /api/vault/status   which fields exist (names, saved or not, never a value)
    POST /api/vault/set      {field, secret, replace?} -> {ok, saved: field} | {error}

What keeps a value out of everything else:
  - the body key is `secret`: errlog scrubs any body field named like a credential, and never logs bodies in the first place;
  - a POST counts only as the page itself (the server sets `_ui` for a same-origin browser fetch, never from the body), so an
    agent's curl or a stray cross-site page cannot write; the remote (Tailscale) door has already demanded its secret by then;
  - the page clears the input before the answer arrives, keeps nothing in localStorage, and sets autocomplete=off;
  - every error text is built from the field's rule, never from the value;
  - the vault is then read by the same gates as before (agent hook, outbound gate, fleetlog, transcript export, pre-commit),
    which key on the file's mtime, so the new value is gated at the next call with no restart.
Not here: reading a value back (there is no route for it; only the grant flow in tools/vault.py opens the file).
"""
import importlib.util
import sys
import threading

import core

_VAULT = core.WS / "tools" / "vault.py"
_LOCK = threading.Lock()


def _vault():
    """tools/vault.py as its own module (the file the gates load; OWNER_VAULT is read at call time, so tests can point it)."""
    with _LOCK:
        if "owner_vault" not in sys.modules:
            spec = importlib.util.spec_from_file_location("owner_vault", _VAULT)
            m = importlib.util.module_from_spec(spec); sys.modules["owner_vault"] = m
            try: spec.loader.exec_module(m)
            except Exception: sys.modules.pop("owner_vault", None); raise
        return sys.modules["owner_vault"]


def status(q=None):
    v = _vault()
    have = v.present()
    known = {s[0] for s in v.SPECS}
    return {"fields": [{"name": n, "label": lab, "type": typ, "saved": n in have} for n, lab, typ, _ in v.SPECS],
            "other": sorted(n for n in have if n not in known and not n.startswith("_"))}


def _set(q, body):
    b = body if isinstance(body, dict) else {}
    if not b.get("_ui"):
        return {"error": "values are saved from the Workbench page only"}
    name = str(b.get("field") or "")
    try:
        saved = _vault().set_field(name, b.get("secret"), replace=b.get("replace") is True)
    except ValueError as e:
        return {"error": str(e)}                  # built from the field's rule, never the value
    except Exception as e:                        # noqa: BLE001  (the class name only: the text could carry a path or a value)
        return {"error": f"could not save ({type(e).__name__})"}
    return {"ok": True, "saved": saved}


def _page(q):
    return (200, "text/html; charset=utf-8", PAGE.encode("utf-8"), {"Cache-Control": "no-store"})


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Personal info vault</title>
<style>body{font:14px system-ui;background:#16181d;color:#e6e6e6;max-width:560px;margin:24px auto;padding:0 16px}
h1{font-size:20px;margin:0 0 6px}.muted{color:#999;font-size:12px}.ok{color:#6c6}.bad{color:#e66}
.row{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;padding:10px 0;border-top:1px solid #2a2d35}
.row label.n{flex:0 0 150px;font-weight:600}.row .st{flex:0 0 auto;font-size:12px}
.row .in{flex:1 1 220px;display:flex;gap:6px;align-items:center}
input[type=password],input[type=text]{flex:1;min-width:0;background:#22252c;color:#eee;border:1px solid #444;border-radius:6px;padding:8px}
button{background:#2d6cdf;color:#fff;border:0;border-radius:6px;padding:8px 12px;cursor:pointer}button:disabled{opacity:.4;cursor:default}
.msg{flex:1 0 100%;font-size:12px}.rep{font-size:12px;color:#999;white-space:nowrap}
@media(max-width:480px){.row label.n{flex:1 0 100%}}</style>
<h1>Personal info vault</h1>
<div class=muted>Values go from this page into a file only you can open. They do not pass through any agent, chat or log, and this page cannot show them again.</div>
<div class=row style="border:0"><label class=rep><input type=checkbox id=show onchange=toggle()> show what I type</label></div>
<div id=list></div><div class=muted id=other style="margin-top:14px"></div>
<script>
const H={'Content-Type':'application/json','X-Workbench':'1'};
const $=s=>document.getElementById(s);
function toggle(){document.querySelectorAll('.in input[data-t]').forEach(i=>{i.type=$('show').checked?'text':'password'})}
function row(f){
 const r=document.createElement('div');r.className='row';r.id='r-'+f.name;
 r.innerHTML='<label class=n for="i-'+f.name+'"></label><span class=st></span><span class=in><input id="i-'+f.name+'" type=password autocomplete=off data-t=1 spellcheck=false><label class=rep style="display:none"><input type=checkbox> Replace</label><button>Save</button></span><div class=msg></div>';
 r.querySelector('.n').textContent=f.label;
 const st=r.querySelector('.st'),inp=r.querySelector('input'),rep=r.querySelector('.rep'),btn=r.querySelector('button'),msg=r.querySelector('.msg');
 st.innerHTML=f.saved?'<span class=ok>saved</span>':'<span class=bad>missing</span>';
 if(f.saved){rep.style.display='';inp.disabled=true;rep.querySelector('input').onchange=e=>{inp.disabled=!e.target.checked}}
 btn.onclick=()=>{
  const v=inp.value.trim();if(!v){msg.textContent='type a value first';msg.className='msg bad';return}
  inp.value='';btn.disabled=true;msg.textContent='';
  fetch('/api/vault/set',{method:'POST',headers:H,body:JSON.stringify({field:f.name,secret:v,replace:rep.querySelector('input').checked})})
   .then(x=>x.json()).then(j=>{btn.disabled=false;
    if(j.ok){load(j.saved)}
    else{msg.textContent=j.error||'failed';msg.className='msg bad'}})
   .catch(()=>{btn.disabled=false;msg.textContent='request failed';msg.className='msg bad'})};
 inp.onkeydown=e=>{if(e.key==='Enter')btn.click()};
 return r}
function load(just){fetch('/api/vault/status').then(r=>r.json()).then(s=>{
 const l=$('list');l.textContent='';s.fields.forEach(f=>{const r=row(f);l.appendChild(r);
  if(f.name===just){const m=r.querySelector('.msg');m.textContent='saved '+f.name;m.className='msg ok'}});
 $('other').textContent=s.other.length?'Also in the file (edit by hand): '+s.other.join(', '):'';toggle()})}
load()
</script>"""


ROUTES = {
    "/api/vault/status": status,
    "/api/vault/page": _page,
    "/api/vault/set": _set,
}
