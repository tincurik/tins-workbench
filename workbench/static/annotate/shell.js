/* The one small bar around a page, on the Workbench origin; the page runs in the sandboxed iframe under it (workbench/panes/annotate.py). Comment, chat with the agent that
   made the page, the page's verdicts, and for a page on his ledger pass, fail, later. The page proposes a spot by postMessage and nothing more: a comment is posted only by a
   trusted click or key here, so a page's script cannot speak as the owner, and no comment text ever goes into the frame. Pass, fail and later go through the ledger's own door
   (panes/signoff.py), where only his real browser counts. A switched setting stays switched (localStorage wb.comments.*). */
(() => {
'use strict';
const H = {'Content-Type': 'application/json', 'X-Workbench': '1'};
const LS = 'wb.comments.', frame = document.getElementById('f'), ui = document.getElementById('ui');
const store = {get: (k, d) => { try { const v = localStorage.getItem(LS + k); return v === null ? d : v; } catch (_) { return d; } },
               set: (k, v) => { try { localStorage.setItem(LS + k, v); } catch (_) {} }};
const rel = REL;              // what this shell loaded, never what the frame says (blind review 03-11: a page's script claimed another page and his click signed off that task)
let stripId = '', cornerW = 0, threads = [], owner = null, ledger = null, ratings = {}, options = [], sentRatings = null, ratingsError = '', revisions = [], states = {};
let armed = false, pointing = false, attached = null, draft = null, open = '', sel = null, lastJson = '', timer = 0, showDone = false, rev = '', place0 = {x: 0, y: 0}, seenAgent = 0;
let selfUpdating = false;      // the page said {t: 'selfupdate'}: it takes a new version in place (a live dashboard), so a change of its file only nudges it (repaints flashed)
let bridge = !!BRIDGE, lastOwn = '', lastRows = '', ledgerAll = null, picked = null, manyTasks = false, roundOf = null, rounds = [], listOnce = false;
let saved_ = [], outbox = [], postGen = 0, pollSeq = 0, skew = 0, bottomNext = false, pumping = false;     // saved_: the threads as the server has them; `threads` is those plus what he sent that it has not confirmed
let pageNow = '';       // the title the page has now: a book's chapter, so a chat message says where he was reading
let hideMarks = store.get('hide', '0') === '1', primary = store.get('kind', 'note') === 'ask' ? 'ask' : 'note';
const el = (tag, attrs, ...kids) => {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) { if (k === 'class') n.className = v; else if (k.startsWith('on')) n.addEventListener(k.slice(2), v); else if (v !== null && v !== undefined) n.setAttribute(k, v); }
  for (const c of kids) if (c !== null && c !== undefined && c !== false) n.append(c);
  return n;
};
const fill = (node, ...kids) => node.replaceChildren(...kids.filter(k => k !== null && k !== undefined && k !== false));
const PLUS = '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M6 2v8M2 6h8"/></svg>';
const BUBBLE = '<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M2 3.2c0-.7.5-1.2 1.2-1.2h7.6c.7 0 1.2.5 1.2 1.2v5.1c0 .7-.5 1.2-1.2 1.2H6.2L3.4 12V9.5h-.2c-.7 0-1.2-.5-1.2-1.2z"/></svg>';
const dot = el('button', {id: 'dot', class: 'bb', type: 'button', 'aria-label': 'Comment on this page', title: 'Comment: click anything or select text (c)'});
const talk = el('button', {id: 'talk', class: 'bb', type: 'button', 'aria-label': 'Chat with the agent that made this page', title: 'Chat with the agent that made this page'});
const nowChip = el('button', {id: 'nowchip', class: 'bb', type: 'button', hidden: '', title: 'What happens with your message'});
const rated = el('button', {id: 'rated', class: 'bb', type: 'button', hidden: '', title: 'Your verdicts on this page\'s options'});
const task = el('span', {id: 'task', style: 'display:none'});
const roundLink = el('span', {id: 'round', style: 'display:contents'});
const bar = el('div', {id: 'bar'}, dot, talk, nowChip, rated, task, roundLink);
const hint = el('div', {id: 'hint'}, 'Click anything, or select text');
const pill = el('button', {id: 'pill', type: 'button'}, 'Comment');
const list = el('div', {id: 'list', class: 'pop', hidden: ''});
const card = el('div', {id: 'card', class: 'pop', hidden: ''});
const why = el('div', {id: 'why', class: 'pop', hidden: ''});
const toastEl = el('div', {id: 'toast'});
ui.append(bar, hint, pill, list, card, why, toastEl);
talk.innerHTML = BUBBLE;

const toFrame = m => { if (frame.contentWindow) frame.contentWindow.postMessage(Object.assign({ann: 1}, m), '*'); };
function toast(s, action) {
  fill(toastEl, s, action || null); toastEl.style.display = 'block';
  clearTimeout(toast.h); toast.h = setTimeout(() => { toastEl.style.display = 'none'; }, action ? 15000 : 4500);
}
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const inline = s => esc(s).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>').replace(/(^|[^*])\*([^*\s][^*]*)\*/g, '$1<i>$2</i>');
function md(s) {                 // an agent's answer: escaped first, then a few marks; his own words stay as he typed them
  const out = [];
  for (const block of String(s).replace(/\r/g, '').split(/\n{2,}/)) {
    const lines = block.split('\n');
    if (lines.every(l => /^\s*([-*]|\d+[.)])\s+/.test(l))) {
      const ol = /^\s*\d/.test(lines[0]);
      out.push((ol ? '<ol>' : '<ul>') + lines.map(l => '<li>' + inline(l.replace(/^\s*([-*]|\d+[.)])\s+/, '')) + '</li>').join('') + (ol ? '</ol>' : '</ul>'));
    } else out.push('<p>' + lines.map(inline).join('<br>') + '</p>');
  }
  return out.join('');
}
const hhmm = at => { const m = /T(\d\d:\d\d)/.exec(at || ''); return m ? m[1] : ''; };
const words = t => (t.quote ? '\u201c' + t.quote.replace(/\s+/g, ' ').slice(0, 220) + '\u201d' : (t.spot && (t.spot.label || '<' + t.spot.tag + '>')) || (t.chat ? 'The page' : 'this spot'));
const phone = () => matchMedia('(max-width:640px)').matches;
const showFrame = () => frame.classList.add('shown');       // until the page has painted its own colours, the shell's night or day shows, never a white frame
const liveThreads = () => roundOf ? threads : threads.filter(t => !t.resolved);     // an old report shows everything he said on it, done or not
// The page's own control wrote it and the page draws it (the redesign page's designs, the agent-head page's designs and hearts): no number or pin of ours. Nothing from the shell looks like this: a comment has a spot, a chat is marked.
const ownThread = t => bridge && !!t.section && !t.chat && !t.spot && !t.prefix && !t.suffix && t.pos == null;
/* The list is read from the bottom, where the box is: the thread with the newest message goes last, so what he just sent and its reply are never drawn above the visible part
   ("the report chat stopped working": a passage comment made after the chat opened sat below it). A sorted copy: the pin numbers keep creation order. */
const lastAt = t => { const m = t.messages || [], end = m[m.length - 1]; return (end && end.out ? '9' : '') + String((end ? end.at : t.created) || ''); };     // what he just sent has no server time yet: it is the newest
const byLastMessage = ts => ts.map((t, i) => [t, i]).sort((a, b) => (lastAt(a[0]) < lastAt(b[0]) ? -1 : lastAt(a[0]) > lastAt(b[0]) ? 1 : a[1] - b[1])).map(x => x[0]);
const numbered = () => { const m = new Map(); threads.filter(t => !t.chat && !ownThread(t)).forEach((t, i) => m.set(t.id, i + 1)); return m; };
const nameOf = t => (t && t.with && t.with.name) || (owner && owner.name) || 'the agent';
const agentCount = () => threads.reduce((n, t) => n + t.messages.filter(m => m.who !== 'tin').length, 0);

/* ---------- server ---------- */
async function poll() {
  clearTimeout(timer);
  if (!document.hidden) {
    try {
      const gen = postGen, me = ++pollSeq;
      const d = await fetch('/api/annotate/threads?rel=' + encodeURIComponent(rel), {cache: 'no-store'}).then(r => r.json());
      if (!d.error && gen === postGen && me === pollSeq) take(d);      // an answer that left before a save, or before a newer read, would take back what he just saw
    } catch (_) {}
  }
  clearTimeout(timer);
  timer = setTimeout(poll, threads.some(t => t.pending && !t.stuck) || outbox.length ? 2000 : 8000);
}
/* A report that came back starts clean: the small link between the new one and the old one that keeps what he said (panes/annotate.py start_round). */
const pageHref = r => '/api/annotate/view?rel=' + encodeURIComponent(r).replace(/%2F/g, '/');
function paintRound() {
  const a = (r, words, title) => el('a', {class: 'bb oldlink', href: pageHref(r), title}, words);
  if (roundOf) {
    fill(roundLink, el('span', {class: 'sep'}), roundOf.prev ? a(roundOf.prev, 'Older', 'The report before this one') : null,
      el('span', {class: 'oldnow', title: 'What you said on this report, read-only. It stays here'}, 'Old report, ' + roundOf.at.slice(8, 10) + '-' + roundOf.at.slice(5, 7) + ' ' + hhmm(roundOf.at)),
      a(roundOf.rel, 'New report', 'The report as it is now'));
    return;
  }
  const last = rounds[rounds.length - 1];
  const n = last ? (last.comments || 0) + (last.verdicts || 0) : 0;
  fill(roundLink, last ? el('span', {class: 'sep'}) : null, last ? a(last.rel, 'Old report' + (n ? ' (' + n + ')' : ''), 'What you already said on the report before this one') : null);
}
function take(d) {
  const wasOld = !!roundOf;
  roundOf = d.round_of || null;
  if (d.now) skew = d.now - Date.now() / 1000;
  if (roundOf && !wasOld) { document.documentElement.classList.add('oldround'); }
  if (JSON.stringify(d.rounds || []) !== JSON.stringify(rounds) || roundOf && !wasOld) { rounds = d.rounds || []; paintRound(); }
  if (d.owner !== undefined) owner = d.owner || null;
  if (d.bridge !== undefined) bridge = !!d.bridge;
  if (d.ledger !== undefined) { const j = JSON.stringify(d.ledger); if (j !== take.led) { take.led = j; takeLedger(d.ledger); paintTask(); } }
  if (d.rev && rev && d.rev !== rev) { rev = d.rev; if (selfUpdating) toFrame({t: 'rev'}); else reloadPage(); } else if (d.rev) rev = d.rev;   // a live page refreshes itself in place: blanking it would flash
  ratingsError = d.ratings_error || '';
  sentRatings = d.ratings_sent || null;
  const rj = JSON.stringify(d.ratings || {}), j = JSON.stringify(d.threads || []);
  const changed = j !== lastJson || rj !== take.rj, was = take.rj;
  take.rj = rj;
  if (d.options && d.options.length && !options.length) options = d.options;
  const rated = rj !== was;
  ratings = d.ratings || {};
  if (rated && !ledger) paintTask();
  if (changed) { lastJson = j; saved_ = d.threads || []; mergeOut(); sendPins(); pushOwn(); }
  if (roundOf && !listOnce) { listOnce = true; list.hidden = false; }      // what he came to read
  paintBar(); if (!list.hidden) paintList(); if (open && changed) paintThread();
  paintGo();
  markRead();
}
const reading = new Set();
function markRead() {       // an answer he had on screen is read: only then may the next report leave it behind
  if (roundOf || document.hidden) return;
  const ids = threads.filter(t => t.unread && !reading.has(t.id) && (!list.hidden || open === t.id)).map(t => t.id);
  if (!ids.length) return;
  ids.forEach(id => reading.add(id));
  post({op: 'read', ids}).catch(() => {}).finally(() => ids.forEach(id => reading.delete(id)));
}
async function post(body) {
  postGen++;
  try {
    const d = await fetch('/api/annotate/post', {method: 'POST', headers: H, body: JSON.stringify(Object.assign({rel}, body))}).then(r => r.json());
    if (d.error) throw new Error(d.error);
    postGen++;
    take(d); poll();
    return d;
  } finally { postGen++; }
}

/* ---------- what he sent: on the screen in the frame he sent it, whatever the server does next ("my request isnt immediately put there") ----------
   An item stays here until a read of the server shows its cid: then it is the server's message and this copy goes, so it never shows twice. One save at a time, so a second message
   in a row replies to the thread the first one made. A failed item stays on the screen, marked, with Send again; it survives a reload (localStorage wb.comments.out.<page>). */
const OUT_KEY = 'out.' + rel, SAVE_MS = 15000, RETRY_MS = [0, 1500, 3000];      // the retries outlast the server restarting itself (1 to 2 s)
const virtual = id => String(id).startsWith('c');
const newCid = () => 'c' + Array.from(crypto.getRandomValues(new Uint8Array(8)), b => b.toString(16).padStart(2, '0')).join('');
const nowIso = () => { const d = new Date(), z = n => String(n).padStart(2, '0'); return d.getFullYear() + '-' + z(d.getMonth() + 1) + '-' + z(d.getDate()) + 'T' + z(d.getHours()) + ':' + z(d.getMinutes()) + ':' + z(d.getSeconds()); };
const keepOut = () => store.set(OUT_KEY, JSON.stringify(outbox.filter(o => !o.own).map(o => ({cid: o.cid, body: o.body, parent: o.parent, at: o.at, state: 'failed', error: o.error || 'This page closed before the server answered.'}))));
try { outbox = JSON.parse(store.get(OUT_KEY, '[]')); } catch (_) { outbox = []; }
const homeOf = cid => { for (const t of saved_) if ((t.messages || []).some(m => m.cid === cid)) return t.id; return ''; };
function mergeOut() {
  if (open && virtual(open) && homeOf(open)) open = homeOf(open);
  const before = outbox.length;
  outbox = outbox.filter(o => !homeOf(o.cid));
  if (outbox.length !== before) keepOut();
  const all = saved_.slice();
  for (const o of outbox) {
    const b = o.body, msg = {who: 'tin', text: b.text, at: o.at, out: o.state, error: o.error, cid: o.cid};
    const id = b.thread || homeOf(o.parent) || o.parent, i = id ? all.findIndex(t => t.id === id) : -1;
    if (i >= 0) all[i] = Object.assign({}, all[i], {messages: all[i].messages.concat(msg), unsent: true});
    else all.push({id: o.cid, kind: b.kind || 'ask', quote: b.quote || '', prefix: b.prefix || '', suffix: b.suffix || '', pos: b.pos, spot: b.spot || null, section: b.section || '', frame: b.frame || '', crop: '', chat: !!b.chat, created: o.at, resolved: false, messages: [msg], unsent: true});
  }
  threads = all;
}
function outChanged() {
  mergeOut(); sendPins(); pushOwn(); paintBar(); if (typeof paintGo === 'function') paintGo();
  if (!list.hidden) paintList();
  if (open) paintThread();
}
function sendOut(body, parent, done, own) {
  const o = {cid: newCid(), body: Object.assign({}, body), parent: parent || '', at: nowIso(), state: 'sending', done, own};     // own(why): a page's own control asked; its failure goes back to it, and its words are still in its box
  o.body.cid = o.cid;
  outbox.push(o); keepOut(); bottomNext = true;
  outChanged();
  pump();
  return o;
}
async function pump() {
  if (pumping) return;
  pumping = true;
  try {
    for (let o; (o = outbox.find(x => x.state === 'sending'));) await saveOne(o);
  } finally { pumping = false; }
}
function failOut(o, why) {
  if (o.own) { outbox = outbox.filter(x => x !== o); outChanged(); o.own(why); return; }
  o.state = 'failed'; o.error = why; keepOut(); outChanged();
}
async function saveOne(o) {
  if (o.parent) {
    const home = homeOf(o.parent);
    if (home) { o.body.op = 'reply'; o.body.thread = home; }
    else if (outbox.some(x => x.cid === o.parent)) return failOut(o, 'The message before this one was not saved.');
    else { o.body.op = 'new'; if (!o.own) o.body.chat = true; }      // the one before it was removed: these words stand on their own
  }
  let last = '';
  for (const wait of RETRY_MS) {
    if (wait) await new Promise(r => setTimeout(r, wait));
    if (o.state !== 'sending') return;
    postGen++;
    const ctl = new AbortController(), h = setTimeout(() => ctl.abort(), SAVE_MS);
    try {
      const r = await fetch('/api/annotate/post', {method: 'POST', headers: H, signal: ctl.signal, body: JSON.stringify(Object.assign({rel}, o.body))});
      const d = await r.json().catch(() => null);
      if (d && d.error) return failOut(o, d.error);
      if (d && d.threads) {
        postGen++; lastJson = ''; bottomNext = true;
        take(d);
        seenAgent = agentCount();
        if (o.done) o.done(homeOf(o.cid));
        poll();
        return;
      }
      last = 'The server answered ' + r.status + '.';
    } catch (_) { last = 'The server did not answer.'; }
    finally { clearTimeout(h); postGen++; }
  }
  failOut(o, last);
}
function retryOut(cid) {
  for (const o of outbox) if (o.cid === cid || o.parent === cid) { o.state = 'sending'; o.error = ''; }
  bottomNext = true; outChanged(); pump();
}
function dropOut(cid) { outbox = outbox.filter(o => o.cid !== cid); keepOut(); outChanged(); }
function sendPins() {
  const nums = numbered();
  toFrame({t: 'pins', hide: hideMarks, ratings, list: liveThreads().filter(t => !t.chat && !ownThread(t)).map(t => ({id: t.id, n: nums.get(t.id), quote: t.quote, prefix: t.prefix, suffix: t.suffix, pos: t.pos, spot: t.spot, section: t.section, frame: t.frame || '',
    state: t.pending ? 'wait' : (t.messages[t.messages.length - 1] || {}).who === 'agent' ? 'answered' : t.kind === 'note' ? 'note' : ''}))});
}
function reloadPage() {
  selfUpdating = false;
  frame.classList.remove('shown');
  frame.src = docUrl();
  toast('Page updated.');
}
/* A page's place across sittings, only for a page that asks (layer.js keepPlace): its #section stays in this tab's address, so a rebuild's reload holds it, and in his browser for the next open. What the page itself calls read ({t: 'read', id}) comes back to it on each open. */
const PLACE = /^#[\w-]{1,80}$/, atHash = h => history.replaceState(null, '', location.pathname + location.search + h);
function beenThere() { try { const v = JSON.parse(store.get('been:' + rel, '[]')); return Array.isArray(v) ? v : []; } catch (_) { return []; } }
function keepAt(hash) {
  if (!PLACE.test(hash)) return;
  store.set('at:' + rel, hash);
  atHash(hash);
}
function keepRead(id) {
  const been = beenThere();
  if (PLACE.test('#' + id) && !been.includes(id) && been.length < 500) store.set('been:' + rel, JSON.stringify(been.concat(id)));
}
const docUrl = () => '/api/annotate/doc?frame=1&rel=' + encodeURIComponent(rel) + location.hash;

/* ---------- the door his ledger uses: only his real browser counts there ---------- */
/* Two tasks can link one page: the bar names them and signs off nothing until he picks, because a guess signs off the wrong one (blind review 03-11) */
/* His "For the owner" tray (brief Addendum 5): a look is off his tray once he has this page open, so the bar takes it off by itself, with an Undo; what he thinks
   goes in a note here or in its chat. A gate keeps Approve / Deny on the bar. A look with a test copy or an unmerged branch is never taken off by opening it
   (24-11, "i didnt pass it i opened and closed"): the server keeps it (`kept`), and the bar offers its Pass, his own click. */
const openedHere = new Set();
function takeLedger(l) {
  ledgerAll = l;
  const all = l && l.tasks;
  if (!all) { ledger = l; if (l && l.tray === 'look' && !l.copy && !openedHere.has(l.key)) { openedHere.add(l.key); setTimeout(() => verdict('open'), 0); } return; }
  manyTasks = true;
  const got = all.find(t => t.key === picked);
  ledger = got ? Object.assign({}, l, got) : Object.assign({}, l, {choose: true, name: 'the task you pick'});
}
function pick(key) { picked = key; fill(why); why.hidden = true; takeLedger(ledgerAll); paintTask(); }
/* The server mints the token per process, so a report left open across a self-restart held a dead one and his Pass came back refused. As the pane does (static/signoff.js):
   ask at the click, wait out a restart (nothing has been sent yet), and ask once more when the restart fell between the token and the post. */
async function liveToken() {
  const end = Date.now() + 20000;
  for (;;) {
    try { return (await fetch('/api/agent/state', {headers: {'X-Workbench': '1'}, cache: 'no-store'}).then(r => r.json())).token; } catch (e) {
      if (Date.now() >= end) throw e;
      await new Promise(go => setTimeout(go, 400));
    }
  }
}
async function door(body) {
  const send = token => fetch('/api/agent/signoff/click', {method: 'POST', headers: H, body: JSON.stringify(Object.assign({token, worker: ledger.key, report: ledger.report}, body))}).then(r => r.json());
  const r = await send(await liveToken());
  return r && /did not come from the workbench page/.test(r.error || '') ? send(await liveToken()) : r;
}
/* Every pane open in this browser hears it at once (static/signoff.js): a decided row leaves them on the click, before the server answers, and comes back only if it refuses */
function tellPanes(m) { try { const c = new BroadcastChannel('wb.signoff'); c.postMessage(m || 1); c.close(); } catch (_) {} }
/* One decision at a time, as the pane has (static/signoff.js L.busy): a double-click sent two, and the second's refusal read "is back on your list" and took his Undo. The button shows it took at once, and a
   wait on a restart says so, because silence there invites the second click (blind review 05-11). `settled`: a second click just after the answer would land on the bar a page off his list has. */
let deciding = null, settled = 0;
const saving = () => setInterval(() => toast('Not saved yet, waiting for the server. No need to click again.'), 800);
async function verdict(choice, extra) {
  if (!ledger || ledger.choose || deciding || Date.now() < settled) return;
  deciding = choice;
  paintTask();
  const wait = saving();
  try { await decide(choice, extra); } finally { clearInterval(wait); deciding = null; paintTask(); }
}
async function undoVerdict(was) {
  if (deciding) return;
  deciding = 'undo';
  ledger = was; picked = was.tasks ? was.key : null;
  const wait = saving();
  let u;
  try { u = await door({choice: 'undo'}); } catch (e) { u = {error: String(e.message || e)}; }
  clearInterval(wait);
  deciding = null;
  if (u && !u.error) { tellPanes({op: 'back', key: was.key}); toast('Taken back.'); } else { ledger = null; picked = null; toast((u && u.error) || 'Not undone'); }
  paintTask();
  poll();
}
async function decide(choice, extra) {
  const was = ledger, leaves = ['pass', 'fail', 'later', 'approve', 'deny'].includes(choice) || (choice === 'open' && !was.copy) || (choice === 'together' && !was.stopped);
  if (leaves) tellPanes({op: 'gone', key: was.key});
  let r;
  try { r = await door(Object.assign({choice}, extra || {})); } catch (e) { r = {error: String(e.message || e)}; }
  if (!r || r.error) {
    if (leaves) tellPanes({op: 'back', key: was.key, name: was.name, why: (r && r.error) || 'not saved'});
    if (r && r.notes && choice === 'pass') { toast(r.error + ' ', el('button', {class: 'link', type: 'button', onclick: ev => { if (ev.isTrusted) verdict('pass', {drop_notes: true}); }}, 'Pass anyway')); return; }
    toast((r && r.error) || 'Not saved'); poll(); return;
  }
  if (r.kept) {         // something to merge: opening it is no Pass, it stays his (panes/signoff.py _look)
    tellPanes(leaves ? {op: 'back', key: was.key} : 1);
    ledger = Object.assign({}, was, {kept: true});
    toast('Still on your tray. ' + r.kept + '.');
    return;
  }
  tellPanes(leaves ? {op: 'ok', key: was.key} : 1);
  fill(why); why.hidden = true;
  settled = Date.now() + 600;
  const copySaid = r.testcopy ? 'That also passes its test copy at ' + r.testcopy + ', so its branch can merge. This click ran the live server, not the copy. ' : was.copy ? 'It is NOT on record for its test copy, so its branch cannot merge yet. ' : '';
  if (choice === 'open') toast('Off your tray: ' + was.name + '. Say what you think in a note here or in its chat. ', el('button', {class: 'link', type: 'button', onclick: ev => { if (ev.isTrusted) undoVerdict(was); }}, 'Undo'));
  else if (choice === 'approve') toast('Approved: ' + was.name + '. ', el('button', {class: 'link', type: 'button', onclick: ev => { if (ev.isTrusted) undoVerdict(was); }}, 'Undo'));
  else if (choice === 'deny') toast('Denied: ' + was.name + ' does not happen and its worker stops. ', el('button', {class: 'link', type: 'button', onclick: ev => { if (ev.isTrusted) undoVerdict(was); }}, 'Undo'));
  else if (choice === 'pass') toast('Signed off ' + was.name + '. ' + copySaid, el('button', {class: 'link', type: 'button', onclick: ev => { if (ev.isTrusted) undoVerdict(was); }}, 'Undo'));
  else if (choice === 'fail') toast('Sent back to the worker, with your comments.');
  else if (choice === 'later') toast('Off your ledger. It waits on your Unfinished list until you pick it up.');
  else if (choice === 'together') toast('Working on it with ' + was.name + '. Comments reach it as you go. Left alone for 3 hours, it goes on Unfinished.');      // unfinished.py GRACE_S
  if (choice !== 'together') { ledger = null; picked = null; }
  poll();
}
function paintTask() {
  bar.classList.add('task');
  task.style.display = 'contents';
  if (roundOf) {        // what he decided stays readable; nothing here changes it any more
    const was = (ratings.page || {}).verdict;
    fill(task, was ? el('span', {class: 'bb ' + was + ' on', 'data-verdict': was}, was === 'pass' ? 'Passed' : 'Failed') : null);
    return;
  }
  if (!ledger) {        // every page has them, on his list or not: off it they tell its maker and sign nothing off
    const now = (ratings.page || {}).verdict;
    const c = (v, label, title, on) => el('button', {class: 'bb ' + v + (now === v ? ' on' : ''), type: 'button', title, 'aria-pressed': String(now === v), 'data-verdict': v, onclick: e => { if (e.isTrusted && Date.now() >= settled) on(); }}, label);
    fill(task, el('span', {class: 'sep'}),
      c('pass', 'Pass', 'Tell its maker this passes. Not on your list, so nothing is signed off', () => pageVerdict('pass')),
      c('fail', 'Fail', 'Tell its maker this fails, and why', () => now === 'fail' ? pageVerdict('fail') : askWhy()));
    return;
  }
  if (ledger.choose) {
    fill(task, el('span', {class: 'sep'}), el('span', {class: 'taskname'}, 'Which task?'),
      ...ledger.tasks.map(t => el('button', {class: 'bb pick', type: 'button', title: 'Pass and Fail then go to ' + t.name, 'data-task': t.key, onclick: e => { if (e.isTrusted) pick(t.key); }}, t.name)));
    return;
  }
  const b = (c, label, title, on) => { const n = el('button', {class: 'bb ' + c + (deciding === c ? ' on' : ''), type: 'button', title, 'data-verdict': c, onclick: e => { if (e.isTrusted) on(); }}, label); n.disabled = !!deciding; return n; };
  /* A task with a test copy: this page runs on the server it is read on, which has none of the copy's change until it merges. So it says so once, offers the copy, and its Pass says what it records ("ledger rows2 just took 7-8 seconds"). */
  const copy = ledger.copy;
  if (copy && !paintTask.saidCopy) { paintTask.saidCopy = true; toast('This page runs on the live server, which does not have this change yet. To try the change, open the test copy.'); }
  fill(task, el('span', {class: 'sep'}),
    copy ? el('a', {class: 'copylink', href: copy.link, target: '_blank', rel: 'noopener', 'data-testcopy': copy.sha, title: 'The change itself, ' + copy.branch + ' at ' + copy.sha + '. This page runs on the live server, without it'}, 'Test copy') : null,
    ledger.tasks ? el('button', {class: 'bb pick now', type: 'button', title: 'Pick the other task on this page', onclick: e => { if (e.isTrusted) pick(null); }}, ledger.name)
      : manyTasks ? el('span', {class: 'taskname'}, ledger.name) : null,
    ...(ledger.tray === 'gate'
      ? [b('approve', 'Approve', 'Approve ' + ledger.name + ': it goes ahead', () => verdict('approve')),
         b('deny', 'Deny', ledger.name + ' does not happen and its worker stops', () => verdict('deny'))]
      : ledger.copy || ledger.kept
        ? [b('pass', 'Pass', 'Pass ' + ledger.name + ': it goes on record' + (copy ? ' for its test copy at ' + copy.sha : '') + ' and its owner merges it', () => verdict('pass'))]
        : [b('open', 'Done', 'Off your tray. What you think goes in a note here or in its chat', () => verdict('open'))]));
}
async function pageVerdict(v, words) {
  const was = (ratings.page || {}).verdict, to = was === v ? null : v;
  try {
    await post({op: 'rate', option: 'page', title: 'The whole page', verdict: to});
    if (words) await post({op: 'new', kind: 'note', chat: true, text: 'Fail: ' + words});
    fill(why); why.hidden = true;
    toast(to ? 'Told ' + nameOf() + '. Not on your list, so nothing is signed off.' : 'Taken back.');
  } catch (er) { toast('Not saved: ' + er.message); }
}
function askWhy() {
  const n = ledger ? liveThreads().length : 0;
  const input = el('input', {type: 'text', placeholder: n ? 'Why? Your comments on the page go too' : ledger ? 'Why? Your words go to the worker' : 'Why? Your words go to its maker', 'aria-label': 'Why it failed'});
  const send = () => { const t = input.value.trim(); if (!ledger) pageVerdict('fail', t); else if (t || n) verdict('fail', t ? {why: t} : {}); else input.focus(); };
  input.addEventListener('keydown', e => { if (e.key === 'Enter' && e.isTrusted) { e.preventDefault(); send(); } if (e.key === 'Escape') { why.hidden = true; } });
  fill(why, n ? el('div', {class: 'said'}, n + (n > 1 ? ' comments go' : ' comment goes') + ' with it, each on its spot.') : null, input,
    el('div', {class: 'acts'}, el('button', {class: 'btn', type: 'button', onclick: () => { why.hidden = true; }}, 'Cancel'),
      el('button', {class: 'btn primary', type: 'button', 'data-send-fail': '1', onclick: e => { if (e.isTrusted) send(); }}, ledger ? 'Send back' : 'Send')));
  why.hidden = false; setTimeout(() => input.focus(), 0);
}

/* ---------- the bar ---------- */
function paintBar() {
  const n = liveThreads().filter(t => !t.chat && !ownThread(t)).length;
  dot.classList.toggle('has', n > 0); dot.classList.toggle('on', armed); bar.classList.toggle('on', armed);
  if (n) dot.textContent = String(n); else dot.innerHTML = PLUS;
  hint.classList.toggle('on', armed);
  if (!pointing) hint.textContent = 'Click anything, or select text';
  const newAnswer = agentCount() > seenAgent;
  talk.classList.toggle('new', newAnswer && list.hidden); talk.classList.toggle('open', !list.hidden);
  const total = options.length, done = Object.keys(ratings).filter(k => k !== 'page').length;
  rated.hidden = !total;
  if (total) rated.textContent = done + '/' + total;
  paintChip();
  askCorner();
}
function arm(on) { armed = !!on && !roundOf; if (!armed) pointing = false; toFrame({t: 'arm', on: armed}); paintBar(); }
dot.addEventListener('click', e => {
  if (!e.isTrusted) return;
  const on = !armed;
  closeCard(); list.hidden = true; arm(on);
});
nowChip.addEventListener('click', e => { if (e.isTrusted) { if (list.hidden) openList(); else { list.hidden = true; paintBar(); } } });
const openList = () => { closeCard(true); list.hidden = false; seenAgent = agentCount(); paintList(); paintBar(); markRead(); const ta = list.querySelector('textarea'); if (ta && !matchMedia('(max-width:640px)').matches) setTimeout(() => ta.focus(), 0); };
talk.addEventListener('click', e => { if (!e.isTrusted) return; if (list.hidden) openList(); else { list.hidden = true; paintBar(); } });
rated.addEventListener('click', e => { if (e.isTrusted) { if (list.hidden) openList(); else { list.hidden = true; paintBar(); } } });

/* ---------- the conversation: every thread on the page, its spot named, and the chat box ---------- */
function marks(t) {
  // what the server saw, as in lavish-axi's receipts: it got it, it changed the page since, it answered
  const last = t.messages[t.messages.length - 1] || {};
  const seen = !!(t.with || t.delivered) && !t.left && !(t.live && ['waking', 'queued'].includes(t.live.state)), working = seen && !!t.sent_rev && t.sent_rev !== rev, done = last.who === 'agent';      // an earlier answer in the thread is no answer to what he just asked
  if (!seen && !done) return null;
  const m = (on, s) => el('span', {class: on ? 'lit' : ''}, s);
  return el('div', {class: 'marks'}, m(seen, 'Seen'), m(working, 'Changed the page'), m(done, 'Answered'));
}
function msgEl(m, t) {
  const ag = m.who !== 'tin', out = m.out;
  return el('div', {class: 'msg ' + (ag ? 'agent' : 'tin') + (out ? ' ' + out : ''), 'data-cid': out ? m.cid : null},
    el('div', {class: 'who'}, ag ? nameOf(t) : m.sent ? el('span', {class: 'whoby', 'data-who': m.sent.c}, m.sent.name, el('span', {class: 'at'}, ' · ' + m.sent.dev)) : 'You', el('span', {class: 'at'}, hhmm(m.at)), m.from === 'pane' ? el('span', {class: 'at'}, 'in the pane') : null),
    ag ? (() => { const d = el('div', {class: 'txt md'}); d.innerHTML = md(m.text); return d; })() : el('div', {class: 'txt'}, m.text),
    out === 'sending' ? el('div', {class: 'outline'}, 'Sending') : null,
    out === 'failed' ? el('div', {class: 'outline err'}, 'Not saved: ' + (m.error || 'no answer') + ' ',
      el('button', {class: 'link', type: 'button', 'data-out-again': '1', onclick: e => { if (e.isTrusted) retryOut(m.cid); }}, 'Send again'), ' ',
      el('button', {class: 'link', type: 'button', onclick: e => { if (e.isTrusted) dropOut(m.cid); }}, 'Remove')) : null);
}
function block(t, nums) {
  const st = states[t.id];
  const tag = t.resolved ? 'done' : st === 'gone' ? 'gone' : st === 'hidden' ? 'hidden' : t.kind === 'note' ? 'note' : '';
  const box = el('div', {class: 'block' + (t.resolved ? ' done' : '')});
  if (!t.chat) box.append(el('button', {class: 'row' + (t.resolved ? ' done' : ''), type: 'button', onclick: () => openThread(t.id)},
    el('span', {class: 'n'}, String(nums.get(t.id) || '')), el('span', {class: 'line'}, words(t)), el('span', {class: 'tag'}, tag)));
  for (const m of t.messages) box.append(msgEl(m, t));
  const line = t.id === stripId ? null : stateLine(t); if (line) { line.style.padding = '0 11px'; box.append(line); }
  const r = marks(t); if (r) box.append(r);
  return box;
}
function verdictsLine() {
  if (!options.length) return null;
  const c = v => Object.values(ratings).filter(x => x.verdict === v).length, n = Object.keys(ratings).filter(k => k !== 'page').length, words = c('pass') + c('fail') ? ['Pass ' + c('pass'), ', fail ' + c('fail')] : ['Want ' + c('want'), ', maybe ' + c('maybe') + ', no ' + c('no')];
  const state = ratingsError ? el('span', {style: 'color:var(--loss)'}, ' ' + ratingsError) : sentRatings ? ' With ' + (sentRatings.name || nameOf()) + '.' : n ? ' Reaches ' + nameOf() + ' in a few minutes.' : '';
  return el('div', {class: 'verdicts'}, el('b', {}, words[0]), words[1] + ' of ' + options.length + '.', state,
    n && !sentRatings ? el('button', {class: 'link send', type: 'button', onclick: e => { if (e.isTrusted) post({op: 'send_verdicts'}).then(() => toast('Sent.')).catch(er => toast(er.message)); }}, 'Send now') : null);
}
function revisionsLine() {
  if (!revisions.length) return null;
  return el('div', {class: 'revs'}, ...revisions.map(r => el('button', {type: 'button', title: 'Show what changed', onclick: () => toFrame({t: 'reveal', id: r.id})}, el('b', {}, r.label), r.summary ? ' ' + r.summary : '')));
}
function paintList() {
  const old = list.querySelector('textarea'), kept = old ? old.value : '', hadFocus = old && document.activeElement === old, oldRows = list.querySelector('.rows'), top = oldRows ? oldRows.scrollTop : 0, stuck = oldRows ? oldRows.scrollHeight - oldRows.scrollTop - oldRows.clientHeight < 30 : true;
  const nums = numbered(), rows = el('div', {class: 'rows'}), now = nowThread();
  stripId = now ? now.id : '';
  byLastMessage(liveThreads()).forEach(t => rows.append(block(t, nums)));
  const done = roundOf ? [] : threads.filter(t => t.resolved);
  if (showDone) done.forEach(t => rows.append(block(t, nums)));
  const send = (kind = 'ask') => {
    const text = ta.value.trim(); if (!text) { ta.focus(); return; }
    ta.value = '';       // his words go to the list now; a repaint keeps what the box holds
    const a = attached, page = kind === 'ask' && !a && liveThreads().find(t => t.chat && t.kind !== 'note');     // a note is its own thread: a reply would carry only the last words
    attached = null; toFrame({t: 'draft', anchor: null}); seenAgent = agentCount();
    const done = kind === 'note' ? id => { toast(noteSaid()); if (id) onRow(id, text, a || {}); } : null;
    if (page) sendOut({op: 'reply', thread: virtual(page.id) ? '' : page.id, kind, text, section: pageNow}, virtual(page.id) ? page.id : '', done);
    else if (a) sendOut({op: 'new', kind, text, quote: a.quote || '', prefix: a.prefix || '', suffix: a.suffix || '', pos: Number.isInteger(a.pos) ? a.pos : null, section: a.section || '', spot: a.spot || null, crop: a.crop || '', option: a.option || '', frame: a.frame || ''}, '', done);
    else sendOut({op: 'new', kind, text, chat: true, section: pageNow}, '', done);
    if (!phone()) { const box = list.querySelector('textarea'); if (box) box.focus(); }
  };
  const ta = el('textarea', {placeholder: 'Ask or leave a note for ' + (owner && owner.name ? owner.name : 'the agent that made this page'), rows: '2', 'aria-label': 'Message to the agent', 'data-ptt': ''});
  ta.value = kept;
  ta.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.isTrusted) { e.preventDefault(); send(); }
    if (e.key === 'Escape' && !ta.value) { e.preventDefault(); list.hidden = true; paintBar(); try { frame.focus(); } catch (_) {} }
  });
  const st = now ? '' : owner ? {working: 'working', here: 'here', asleep: 'asleep, wakes on your message'}[owner.state] || '' : 'no agent is alive; it stays saved';
  fill(list,
    el('div', {class: 'who-now'}, el('span', {class: 'grow', title: owner ? owner.why : ''}, owner && owner.name ? owner.name : 'No agent'), el('span', {class: 'st'}, st), el('button', {class: 'x', type: 'button', 'aria-label': 'Close', onclick: () => { list.hidden = true; paintBar(); }}, '\u00d7')),
    verdictsLine(), revisionsLine(),
    done.length || threads.length ? el('div', {class: 'foot'},
      done.length ? el('button', {type: 'button', onclick: () => { showDone = !showDone; paintList(); }}, (showDone ? 'Hide done' : 'Done') + ' (' + done.length + ')') : null,
      liveThreads().some(t => !t.chat) ? el('button', {type: 'button', onclick: () => { hideMarks = !hideMarks; store.set('hide', hideMarks ? '1' : '0'); sendPins(); paintList(); }}, hideMarks ? 'Show marks' : 'Hide marks') : null) : null,
    rows,
    roundOf ? el('div', {class: 'oldnote'}, 'Read-only: what you said on this report.' + (roundOf.page_later ? ' The page below is the version from when it came back, so it can be newer than your comments.' : '')) : null,
    roundOf ? null : attached ? el('div', {class: 'chip'}, el('span', {}, words(attached)), el('button', {class: 'x', type: 'button', 'aria-label': 'Remove', onclick: () => { attached = null; toFrame({t: 'draft', anchor: null}); paintList(); }}, '\u00d7')) : null,
    now && !roundOf ? nowLine(now) : null,
    roundOf ? null : ta,
    roundOf ? null : el('div', {class: 'acts'},
      el('button', {class: 'point' + (pointing ? ' on' : ''), type: 'button', title: 'Point at something on the page; it goes with your message', onclick: () => { pointing = !pointing; if (pointing) hint.textContent = 'Click what you mean'; arm(pointing); if (!pointing) paintList(); else paintList(); }}, pointing ? 'Click it on the page\u2026' : 'Point at something'),
      el('span', {class: 'grow'}),
      el('button', {class: 'btn', type: 'button', 'data-chat-note': '1', title: noteTitle(), onclick: e => { if (e.isTrusted) send('note'); }}, 'Note'),
      el('button', {class: 'btn primary', type: 'button', 'data-chat-send': '1', onclick: e => { if (e.isTrusted) send(); }}, 'Send')));
  rows.scrollTop = stuck || bottomNext ? rows.scrollHeight : top;
  bottomNext = false;
  if (hadFocus) ta.focus();
}

/* ---------- the composer and the thread on the spot ---------- */
function place(rect) {
  if (matchMedia('(max-width:640px)').matches) { card.style.left = card.style.top = ''; return; }
  card.hidden = false;
  const W = card.offsetWidth, h = card.offsetHeight, x = rect ? rect.x : innerWidth - W - 18, y = rect ? rect.y : 60;
  const left = x + 14 + W < innerWidth - 8 ? x + 14 : Math.max(8, x - W - 14);
  card.style.left = left + 'px';
  card.style.top = Math.max(8, Math.min(innerHeight - h - 8, y - 12)) + 'px';
}
const held = () => ledger && !ledger.together;
const noteTitle = () => held() ? 'Stays with the task: it reaches the worker with your verdict. No reply.' : 'Nobody is woken: it reads it on its next turn. No reply.';
const noteSaid = () => held() ? 'Saved with the task. It reaches the worker with your verdict.' : 'Saved. It reads it on its next turn. No reply will come.';
function kinds(ta, send) {
  const b = (kind, label, title) => el('button', {class: 'btn' + (kind === primary ? ' primary' : ''), type: 'button', title, 'data-kind': kind,
    onclick: e => { if (e.isTrusted) send(kind); }}, label);
  return [b('note', 'Note', noteTitle()), b('ask', 'Answer me', 'A reply in a thread on this spot.')];
}
function area(placeholder, send) {
  const ta = el('textarea', {placeholder, rows: '2', 'aria-label': placeholder, 'data-ptt': ''});      // focused, push-to-talk writes here (static/ptt.js own())
  ta.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.isTrusted) { e.preventDefault(); send(primary); }
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); if (draft || !ta.value) closeCard(); else ta.blur(); }
  });
  ta.addEventListener('input', () => { ta.style.height = 'auto'; ta.style.height = Math.min(170, ta.scrollHeight + 2) + 'px'; });
  return ta;
}
function remember(kind) { primary = kind; store.set('kind', kind); }
async function onRow(tid, text, anchor) {
  /* a note on a task also lives on its ledger row (review card's door, once that branch is here), which then carries it on a fail */
  if (!ledger || ledger.choose || !ledger.notes_door) return;
  const s = anchor.spot || {};
  try {
    const r = await door({choice: 'note', words: text, where: {kind: 'page', page: location.pathname + location.search, element: {selector: s.selector || '', text: anchor.quote || s.label || '', tag: s.tag || ''}}});
    if (r && r.ok) await post({op: 'on_row', thread: tid});
  } catch (_) {}
}
function compose(anchor, rect) {
  closeCard(true); arm(false);
  if (roundOf) return;
  if (anchor.too_long) { toast('Select a shorter passage.'); return; }
  draft = {anchor, rect}; open = '';
  list.hidden = true; pill.style.display = 'none'; sel = null;
  toFrame({t: 'draft', anchor});
  const send = kind => {
    const text = ta.value.trim(); if (!text) { ta.focus(); return; }
    remember(kind);
    const o = sendOut({op: 'new', kind, text, quote: anchor.quote || '', prefix: anchor.prefix || '', suffix: anchor.suffix || '', pos: Number.isInteger(anchor.pos) ? anchor.pos : null,
                       section: anchor.section || '', spot: anchor.spot || null, crop: anchor.crop || '', option: anchor.option || '', frame: anchor.frame || ''}, '',
                      kind === 'note' ? id => { toast(noteSaid()); if (id) onRow(id, text, anchor); } : null);
    closeCard();
    if (kind === 'ask') openThread(o.cid, rect);
  };
  const ta = area('Comment', send);
  const who = owner && owner.name ? 'To ' + owner.name : '';
  fill(card,
    el('div', {class: 'head'}, el('div', {class: 'spot'}, words(anchor)), el('button', {class: 'x', type: 'button', 'aria-label': 'Cancel', onclick: () => closeCard()}, '\u00d7')),
    anchor.crop ? el('img', {class: 'crop', alt: 'What you pointed at', src: anchor.crop}) : null,
    ta, el('div', {class: 'acts'}, el('span', {class: 'grow', title: who}, who), ...kinds(ta, send)));
  place(rect); card.hidden = false;
  setTimeout(() => ta.focus(), 0);
}
function closeCard(keep) {
  const had = draft || open;
  draft = null; open = '';
  card.hidden = true; fill(card);
  toFrame({t: 'draft', anchor: attached}); toFrame({t: 'hot', id: ''});
  if (had && !keep) { try { frame.focus(); } catch (_) {} }
}
const resend = t => el('button', {class: 'link', type: 'button', onclick: e => { if (e.isTrusted) post({op: 'resend', thread: t.id}).catch(er => toast(er.message)); }}, 'Send again');
/* What the session behind a waiting question is doing, in plain words (panes/annotate.py live_state): never a fixed timer, and never a spinner on a dead agent. */
const span = s => { s = Math.max(0, Math.round(s)); return s < 60 ? s + ' s' : s < 3600 ? Math.floor(s / 60) + ' min' : Math.floor(s / 3600) + ' h ' + Math.floor(s % 3600 / 60) + ' min'; };
const nowS = () => Date.now() / 1000 + skew;
function liveWords(t) {
  const L = t.live || {}, n = nameOf(t), waited = t.pending_since ? ', ' + span(nowS() - t.pending_since) : '';
  if (L.state === 'waking') return {finding: 'Waking ' + n, starting: n + ' is starting up', memory: n + ' waits for free memory and then starts by itself'}[L.why] || 'Waking ' + n;
  if (L.silent) return n + ' has shown nothing for ' + span(nowS() - L.sign) + (L.doing ? ' (' + L.doing + ')' : '') + '. It may be stuck.';
  if (L.state === 'queued') return n + ' is in the middle of a step and reads your message when that step ends' + waited;
  if (L.state === 'working') {
    return n + ' is working' + (L.doing ? ': ' + L.doing : '') + waited;
  }
  if (L.state === 'stopped') return {asleep: n + '\'s session is not running.', closed: n + '\'s pane was closed.'}[L.why] || n + ' ended its turn without answering here.';
  if (L.state === 'failed') return ({limit: n + ' hit its usage limit.', died: n + '\'s session died.', lost: 'No agent got this.', unreadable: 'Cannot read what ' + n + ' is doing.'}[L.why] || n + ' failed.') + (L.text ? ' ' + L.text : '');
  return 'Waking ' + n;
}
function liveEl(t, cls) {
  const L = t.live || {};
  return el('div', {class: cls + (t.stuck ? ' err' : ' wait')}, el('span', {class: 'lw', 'data-tid': t.id}, liveWords(t)), t.stuck ? ' ' : null,
    t.stuck ? resend(t) : null, t.stuck && L.url ? ' ' : null, t.stuck && L.url ? el('a', {class: 'link', href: L.url, target: '_blank', rel: 'noopener', 'data-open-pane': '1'}, 'Open its pane') : null,
    L.said ? el('div', {class: 'said'}, 'Last said: ' + L.said) : null);
}
/* The thread the strip above the box speaks for: what he sent last, or the newest he waits on. The strip does not scroll away, and the bar's chip says it with the list closed. */
function nowThread() {
  if (roundOf) return null;
  const lastAt = t => { const m = t.messages[t.messages.length - 1]; return m ? (m.out ? '9' : '') + (m.at || '') : ''; };
  const waiting = threads.filter(t => !t.resolved && (t.unsent || t.pending || t.error)).sort((a, b) => lastAt(a) < lastAt(b) ? -1 : lastAt(a) > lastAt(b) ? 1 : 0);
  return waiting[waiting.length - 1] || null;
}
function nowLine(t) {
  if (t.unsent) {
    const m = t.messages[t.messages.length - 1];
    return m.out === 'failed' ? el('div', {class: 'now err'}, 'Not saved. Your words are above, with Send again.') : el('div', {class: 'now wait'}, 'Sending');
  }
  if (t.error) return el('div', {class: 'now err'}, t.error + ' ', resend(t));
  return liveEl(t, 'now');
}
function paintChip() {
  const t = nowThread();
  nowChip.hidden = !t;
  if (!t) return;
  const failed = t.unsent && t.messages[t.messages.length - 1].out === 'failed', L = t.live || {};
  nowChip.textContent = t.unsent ? (failed ? 'Not saved' : 'Sending') : t.error ? 'Failed' : t.stuck ? (L.silent ? 'Stuck?' : L.state === 'failed' ? 'Failed' : 'Stopped') : {waking: 'Waking', queued: 'Busy', working: 'Working'}[L.state] || 'Waking';
  nowChip.classList.toggle('err', !!(failed || t.error || t.stuck));
  nowChip.title = t.unsent ? (failed ? 'Your message was not saved: open the chat to send it again' : 'Saving your message') : t.error || liveWords(t);
}
setInterval(() => {        // the running seconds, read from the same state; nothing else repaints
  if (document.hidden) return;
  ui.querySelectorAll('.lw').forEach(n => { const t = threads.find(x => x.id === n.dataset.tid); if (t && t.pending) n.textContent = liveWords(t); });
}, 1000);
function stateLine(t) {
  if (t.error) return el('div', {class: 'state err'}, t.error + ' ', resend(t));
  if (t.unsent) return null;         // his newest words are still on their way: the message itself says so
  if (t.pending) return liveEl(t, 'state');
  if (t.resolved) return el('div', {class: 'state'}, 'Done' + (t.handled_by ? ' by ' + t.handled_by : '') + (t.how ? ': ' + t.how : ''));
  if (t.kind === 'note' && t.voice && (t.messages[t.messages.length - 1] || {}).who === 'tin') {      // a spoken note: it waits for his go, then goes with the others in one wake
    if (t.queued) return el('div', {class: 'state'}, 'Waiting for your go: say "go work on it" or press Go.');
    if (!t.delivered) return el('div', {class: 'state'}, 'Going to ' + nameOf(t) + ' with your other notes.');
    return el('div', {class: 'state'}, 'With ' + nameOf(t) + ', with your other notes. It reports back when done.');
  }
  if (t.kind === 'note' && (t.messages[t.messages.length - 1] || {}).who === 'tin') {
    if (t.delivered && !t.left) return el('div', {class: 'state'}, 'With ' + nameOf(t) + '. No reply will come.');
    if (!t.delivered && held()) return el('div', {class: 'state'}, 'With the task. It reaches ' + ledger.name + ' with your verdict.');
    return el('div', {class: 'state'}, nameOf(t) + ' reads it on its next turn. No reply will come.');
  }
  return null;
}
function goneLine(t) {
  const st = states[t.id];
  if (t.resolved) return null;
  if (st === 'gone') return el('div', {class: 'gone'}, 'This spot is no longer on the page. Your comment stays.');
  if (st === 'near') return el('div', {class: 'gone'}, 'This spot is gone; the mark sits on its heading.');
  if (st === 'hidden' && t.frame) return el('div', {class: 'gone'}, 'This spot is inside ' + t.frame.split('/').pop() + ': open it on the page to see the mark.');
  if (st === 'hidden') return el('div', {class: 'gone'}, 'This spot is hidden right now: a closed panel or another view.');
  if (st === 'changed') return el('div', {class: 'gone'}, 'The page changed here since you wrote this.');
  return null;
}
function paintThread() {
  const t = threads.find(x => x.id === open); if (!t) { closeCard(); return; }
  const old = card.querySelector('textarea'), kept = old ? old.value : '', hadFocus = old && document.activeElement === old;
  const send = kind => {
    const text = ta.value.trim(); if (!text) { ta.focus(); return; }
    remember(kind);
    ta.value = '';       // his words go to the card now; a repaint keeps what the box holds
    sendOut({op: 'reply', thread: virtual(t.id) ? '' : t.id, kind, text}, virtual(t.id) ? t.id : '');
  };
  const ta = area('Reply', send); ta.value = kept;
  const body = el('div', {class: 'body'});
  for (const m of t.messages) body.append(msgEl(m, t));
  const line = stateLine(t); if (line) body.append(line);
  const r = marks(t); if (r) { r.style.padding = '6px 0 0'; body.append(r); }
  fill(card,
    el('div', {class: 'head'}, el('div', {class: 'spot', title: words(t)}, words(t)), el('button', {class: 'x', type: 'button', 'aria-label': 'Close', onclick: () => closeCard()}, '\u00d7')),
    goneLine(t), t.crop ? el('img', {class: 'crop', alt: 'What you pointed at', src: '/api/board/file?rel=' + encodeURIComponent(t.crop)}) : null,
    body, roundOf ? null : ta,
    roundOf ? null : el('div', {class: 'acts'},
      virtual(t.id) ? null : el('button', {class: 'btn', type: 'button', 'data-act': t.resolved ? 'reopen' : 'done', title: t.resolved ? 'Back on the page' : 'Off the page, still saved',
                    onclick: e => { if (e.isTrusted) post({op: 'resolve', thread: t.id, resolved: !t.resolved}).then(() => { closeCard(); }).catch(er => toast(er.message)); }}, t.resolved ? 'Reopen' : 'Done'),
      el('span', {class: 'grow'}), ...kinds(ta, send)));
  body.scrollTop = body.scrollHeight;
  if (hadFocus) ta.focus();
}
function openThread(id, rect) {
  closeCard(true); arm(false);
  open = id; list.hidden = true; card.hidden = false;
  seenAgent = agentCount(); paintBar(); markRead();
  paintThread(); place(rect);
  const t = threads.find(x => x.id === id);
  toFrame({t: 'hot', id});
  if (t && !t.resolved && !rect) toFrame({t: 'goto', id});
}
pill.addEventListener('click', e => {
  if (!e.isTrusted || !sel) return;
  if (pointing || !list.hidden) { attached = sel.anchor; pill.style.display = 'none'; sel = null; arm(false); toFrame({t: 'draft', anchor: attached}); paintList(); return; }
  compose(sel.anchor, sel.rect);
});
pill.addEventListener('mousedown', e => e.preventDefault());

/* ---------- a page that draws its own controls (a sidecar beside it, the redesign page): the messages it has always used, nothing for a page with no sidecar ---------- */
function pushOwn() {
  if (!bridge) return;
  // What its own controls posted, the moment they post it: a report's own rows show his words as the bar's chat does, old reports included, because they paint what this hands them.
  // His comments never go into the frame. A dead or stopped agent reaches an old report as the error line it already draws, with its Send again; it knew only a fixed 5 minutes.
  const rows = {};
  const own = threads.filter(ownThread).map(({live, unsent, ...t}) => {
    if (!t.pending) return t;
    const words = liveWords(Object.assign({live}, t));
    if (t.stuck) return Object.assign(t, {pending: false, stuck: false, error: words});
    rows[t.section.replace(/^design:/, '')] = words;
    return t;
  });
  const s = JSON.stringify(own), w = JSON.stringify(rows), win = frame.contentWindow;
  if (s !== lastOwn && win) win.postMessage({t: 'threads', data: {threads: own}}, '*');
  lastOwn = s;
  // the words go apart from the threads: they change every poll, and a repaint of the rows would take his selection in them
  if (w !== lastRows && win) win.postMessage({ann: 1, t: 'rows', rows}, '*');
  lastRows = w;
}
/* A page's own control counts only just after his real click or key in it. The browser sets this on every ancestor of the frame he touched, and no script can: a page's script
   alone posts nothing. It lasts about 5 s; the grace on top is for a page that waits before it posts (the agent-head hearts wait 5 s). There is no way to use one up, so a page
   may post within about 17 s of a real click: what it posts then is marked as the page's (`via`), never as his message. */
const GESTURE_GRACE_MS = 12000;
let activeAt = 0;
const stampGesture = () => { const u = navigator.userActivation; if (u && u.isActive) activeAt = Date.now(); };
const hisClick = () => { stampGesture(); return activeAt > 0 && Date.now() - activeAt < GESTURE_GRACE_MS; };
setInterval(stampGesture, 1000);
const OWN_OPS = ['new', 'reply', 'resend', 'resolve'], cut = (v, n) => typeof v === 'string' ? v.slice(0, n) : '';
async function ownMessage(e) {
  const m = e.data, r = typeof m.r === 'string' && m.r.length < 20 ? m.r : '', say = x => e.source.postMessage(Object.assign({r}, x), '*');
  if (m.t === 'ready') { lastOwn = ''; lastRows = ''; const t = store.get('theme', ''); e.source.postMessage({t: 'ui', ui: {theme: t}}, '*'); pushOwn(); return; }
  if (m.t === 'ui') { if (m.ui && ['dark', 'light'].includes(m.ui.theme)) store.set('theme', m.ui.theme); return; }
  if (m.t !== 'post') return;
  try {
    if (!OWN_OPS.includes(m.op)) throw new Error('unknown op');
    if (!hisClick()) throw new Error('nothing saved: no click of his');
    const said = {op: m.op, via: 'page', thread: cut(m.thread, 20), text: cut(m.text, 6000), quote: cut(m.quote, 2000), prefix: cut(m.prefix, 200), suffix: cut(m.suffix, 200), section: cut(m.section, 200),
                  pos: Number.isInteger(m.pos) ? m.pos : null, resolved: m.resolved !== false};
    if (m.op === 'new' || m.op === 'reply') {
      const home = m.op === 'reply' && virtual(said.thread) ? said.thread : '';
      if (home) said.thread = '';
      sendOut(said, home, () => { if (r) say({t: 'ok'}); }, why => { if (r) say({t: 'error', error: String(why)}); });
      return;
    }
    await post(said);
    if (r) say({t: 'ok'});
  } catch (err) { if (r) say({t: 'error', error: String(err.message || err)}); }
}

/* ---------- the frame ---------- */
/* ---------- spoken notes on the spot (Addendum 6, "with no clicking, just from my mouse position, and just push to talking, and they are notes,
   they wouldn't start up agent turns and then at the end I would just like be like go work on it") ----------
   A side button held over the page: the layer names what is under the pointer (ptt-down), static/ptt.js records and transcribes into a box of its own made for
   that press (data-ptt-default), and the words become a queued note on that spot: saved, pinned, waking nobody. "Go work on it (N notes)" sends them all in
   one wake (annotate.py op go); so does a short spoken "go work on it" while notes wait, after a 2 s undo. A focused comment box takes the words instead. */
const GO_WORDS = /^(?:(?:ok(?:ay)?|right|alright|now|so)[,\s]+)?(?:(?:please|just)\s+)?(?:go\s+(?:and\s+)?work\s+on\s+(?:it|them|these|this|that)|work\s+on\s+(?:it|them|these)|send\s+(?:the\s+|my\s+|these\s+|all\s+)?notes|apply\s+(?:these|them|the\s+notes|those)|go\s+ahead|do\s+(?:it|them|these))(?:\s+(?:now|please))?[.!]*$/i;
const goBtn = el('button', {id: 'vgo', type: 'button', hidden: '', onclick: e => { if (e.isTrusted) goNow(); }});
const vnotes = el('div', {id: 'vnotes', 'data-ptt-pane': ''}, goBtn);
ui.append(vnotes);
paintGo.ready = true;
const queuedN = () => saved_.filter(t => t.queued && !t.resolved && !t.delivered).length + outbox.filter(o => o.body.queue && o.state === 'sending').length;
function paintGo() {
  if (!paintGo.ready) return;                       // called by outChanged/take before this block has run
  const n = queuedN();
  goBtn.hidden = !n || roundOf;
  goBtn.textContent = 'Go work on it (' + n + ' note' + (n === 1 ? '' : 's') + ')';
  goBtn.title = 'Send your ' + n + ' spoken note' + (n === 1 ? '' : 's') + ' to ' + (owner && owner.name ? owner.name : 'the agent that made this page') + ' in one go';
  placeGo();
}
/* On the comment pill's row, beside it (The owner's eye is there for comments): never over the page's own controls, under #list and the toast. */
function placeGo() {
  const r = bar.getBoundingClientRect(), left = document.documentElement.classList.contains('barleft');
  vnotes.style.left = left ? (r.right + 8) + 'px' : 'auto';
  vnotes.style.right = left ? 'auto' : (innerWidth - r.left + 8) + 'px';
}
addEventListener('resize', () => paintGo.ready && placeGo());
let goTimer = 0;
async function goNow() {
  clearTimeout(goTimer); goTimer = 0;
  const n = queuedN();
  if (!n) return;
  try { await post({op: 'go'}); toast(n + ' note' + (n === 1 ? '' : 's') + ' sent' + (owner && owner.name ? ' to ' + owner.name : '') + '. It comes back to you.'); }
  catch (er) { toast('Not sent: ' + er.message); }
  paintGo();
}
function goSoon() {                                 // spoken: a moment to take it back
  const n = queuedN();
  const undo = el('button', {class: 'btn', type: 'button', onclick: () => { clearTimeout(goTimer); goTimer = 0; toast('Kept. Nothing sent.'); }}, 'Undo');
  toast('Sending ' + n + ' note' + (n === 1 ? '' : 's') + ' in 2 s ', undo);
  clearTimeout(goTimer); goTimer = setTimeout(goNow, 2000);
}
function voiceBox(anchor) {
  for (const b of vnotes.querySelectorAll('textarea[data-ptt-default]')) b.removeAttribute('data-ptt-default');
  const box = el('textarea', {class: 'vbox', 'data-ptt-default': '', tabindex: '-1', 'aria-hidden': 'true', rows: '1'});
  box._anchor = anchor || null;
  box.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); spoken(box); } });     // ptt.js's Enter after the words land
  vnotes.append(box);
  setTimeout(() => box.remove(), 600000);           // a clip that never came back
  return box;
}
function spoken(box) {
  const text = box.value.trim(), a = box._anchor || {};
  box.remove();
  if (!text) return;
  if (queuedN() && text.split(/\s+/).length <= 6 && GO_WORDS.test(text)) { goSoon(); return; }
  if (roundOf) { toast('This is the old report: it stays as it was.'); return; }
  sendOut({op: 'new', kind: 'note', queue: true, text, quote: a.quote || '', prefix: a.prefix || '', suffix: a.suffix || '', pos: Number.isInteger(a.pos) ? a.pos : null,
           section: a.section || pageNow, spot: a.spot || null, crop: a.crop || '', option: a.option || '', frame: a.frame || '', chat: !a.spot && !a.quote},
          '', () => { const n = queuedN(); toast('Noted' + (a.spot ? ' on the spot' : '') + '. ' + n + ' waiting: say "go work on it" or press Go.'); });
}
const composing = () => { const a = document.activeElement; return !!(a && a.matches && a.matches('textarea[data-ptt]')); };
/* Over the bar or the shell itself: a note on the page as a whole. This runs before ptt.js's own listener (ptt.js is inlined after this file). */
addEventListener('mousedown', e => { if ((e.button === 3 || e.button === 4) && !composing()) voiceBox(null); }, true);
function pttDown(m) {
  if (!navigator.userActivation || !navigator.userActivation.isActive || !window.WBptt) return;       // a real press behind it, never a page's script
  if (!composing()) voiceBox(m.anchor && typeof m.anchor === 'object' ? m.anchor : null);
  WBptt.start({how: 'mouse'});
}

addEventListener('message', e => {
  if (e.source !== frame.contentWindow || !e.data || typeof e.data !== 'object') return;
  if (e.data.course) return;
  if (e.data.ann !== 1) { if (bridge) ownMessage(e); return; }
  const m = e.data;
  if (m.t === 'selfupdate') { selfUpdating = true; return; }
  if (m.t === 'ready') {
    if (typeof m.rel === 'string' && m.rel && m.rel !== rel) {         // the frame says it is another page: load that page whole, here, and whatever said so is gone
      location.replace('/api/annotate/view?rel=' + encodeURIComponent(m.rel));
      return;
    }
    showFrame();
    if (typeof m.title === 'string' && m.title) { document.title = m.title.slice(0, 200); pageNow = document.title; }
    theme(m); const saved = store.get('theme', '');
    if (saved && saved !== m.theme) toFrame({t: 'theme', theme: saved});
    if (Array.isArray(m.options) && m.options.length) options = m.options.slice(0, 200).map(o => ({id: String(o.id), title: String(o.title || o.id)}));
    revisions = Array.isArray(m.revisions) ? m.revisions : [];
    sendPins(); arm(armed); paintBar(); lastOwn = ''; lastRows = ''; pushOwn(); askCorner(true);
    if (draft) toFrame({t: 'draft', anchor: draft.anchor}); else if (attached) toFrame({t: 'draft', anchor: attached});
    if (place0.y || place0.x) toFrame({t: 'restore', x: place0.x, y: place0.y});
    if (beenThere().length) toFrame({t: 'been', ids: beenThere()});
    try { frame.focus(); } catch (_) {}
    if (FRAGMENT) toFrame({t: 'frag', text: FRAGMENT});
    poll();
  } else if (m.t === 'theme') {
    theme(m);
    if (m.theme === 'dark' || m.theme === 'light') store.set('theme', m.theme);
  } else if (m.t === 'spot') {
    if (!m.anchor) return;
    if (pointing) { attached = m.anchor; arm(false); toFrame({t: 'draft', anchor: attached}); paintList(); return; }
    arm(false); compose(m.anchor, m.rect);
  } else if (m.t === 'sel') {
    if (!m.anchor) { sel = null; pill.style.display = 'none'; return; }
    if (draft) return;
    sel = {anchor: m.anchor, rect: {x: m.rect.x, y: m.rect.y}};
    pill.style.display = 'block';
    pill.textContent = pointing || !list.hidden ? 'Attach' : 'Comment';
    const w = pill.offsetWidth, ph = pill.offsetHeight;
    const y = m.rect.y + 8 + ph > innerHeight ? Math.max(8, m.rect.t - ph - 8) : m.rect.y + 8;
    pill.style.left = Math.max(8, Math.min(innerWidth - w - 8, m.rect.x - w / 2)) + 'px';
    pill.style.top = y + 'px';
  } else if (m.t === 'pin') { if (threads.some(t => t.id === m.id)) openThread(m.id, m.rect && {x: m.rect.x, y: m.rect.y}); }
  else if (m.t === 'where') { states = m.states && typeof m.states === 'object' ? m.states : {}; if (open) { const g = card.querySelector('.gone'), t = threads.find(x => x.id === open), n = t && goneLine(t); if (g) g.replaceWith(n || ''); else if (n) card.querySelector('.head').after(n); } }
  else if (m.t === 'press') {
    if (!why.hidden) why.hidden = true;
    const ta = card.querySelector('textarea');
    if (!card.hidden && !(ta && ta.value.trim())) closeCard(true);
  } else if (m.t === 'key') key(m.key);
  else if (m.t === 'ptt-down') pttDown(m);
  else if (m.t === 'ptt-up') { if (window.WBptt) WBptt.stop(); }
  else if (m.t === 'corner') { document.documentElement.classList.toggle('barleft', m.side === 'left' && !phone()); paintGo(); }
  else if (m.t === 'place') { if (typeof m.title === 'string') pageNow = m.title.slice(0, 200); }
  else if (m.t === 'nav') { if (/^\/api\/(board\/file|annotate\/view)\?/.test(String(m.href))) location.href = m.href; }
  else if (m.t === 'scroll') { place0 = {x: +m.x || 0, y: +m.y || 0}; }
  else if (m.t === 'at') keepAt(String(m.hash || ''));
  else if (m.t === 'read') keepRead(String(m.id || ''));
  else if (m.t === 'rate') {
    if (typeof m.id !== 'string' || !hisClick()) return;
    if (Array.isArray(m.options)) options = m.options.slice(0, 200).map(o => ({id: String(o.id), title: String(o.title || o.id)}));
    post({op: 'rate', option: m.id, title: String(m.title || ''), verdict: m.verdict || null, options}).catch(er => toast('Not saved: ' + er.message));
  }
});
function key(k) {
  if (k === 'Escape') { if (armed) arm(false); if (!card.hidden) { const ta = card.querySelector('textarea'); if (!(ta && ta.value.trim())) closeCard(); } }
  else if (k === 'c' && card.hidden) { arm(!armed); }
}
addEventListener('keydown', e => {
  if (e.target && /^(TEXTAREA|INPUT)$/.test(e.target.tagName)) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === 'c' || e.key === 'Escape') key(e.key);
});
/* The bar keeps off what the page keeps in that corner: the layer knows, the shell moves. */
function askCorner(force) {
  if (phone()) { document.documentElement.classList.remove('barleft'); return; }      // there the bar is a strip of its own under the page
  const r = bar.getBoundingClientRect();
  if (!r.width || (!force && r.width === cornerW)) return;
  cornerW = r.width;
  const gap = parseFloat(getComputedStyle(bar).bottom) || 12, y = innerHeight - gap - r.height, side = Math.max(10, Math.min(18, innerWidth * .04));
  toFrame({t: 'corner', right: {x: innerWidth - side - r.width, y, w: r.width, h: r.height}, left: {x: side, y, w: r.width, h: r.height}});
}
addEventListener('resize', () => askCorner(true));
function theme(m) { if (typeof m.dark === 'boolean') document.documentElement.classList.toggle('dark', m.dark); }
document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
/* a link with a text fragment (a review card's check): the browser cannot scroll a sandboxed frame to it, so the layer does. location.hash has it stripped. */
const FRAGMENT = (() => {
  let url = ''; try { url = performance.getEntriesByType('navigation')[0].name || ''; } catch (_) {}
  const m = /:~:text=([^&]*)/.exec(url); if (!m) return '';
  const parts = m[1].split(',').filter(p => !p.endsWith('-') && !p.startsWith('-'));
  try { return decodeURIComponent(parts[0] || ''); } catch (_) { return ''; }
})();
const saved = store.get('theme', '');
if (saved) frame.name = 'tsw=' + saved;         // the page's own switch reads window.name in a sandbox, before first paint
if (!location.hash && !FRAGMENT && PLACE.test(store.get('at:' + rel, ''))) atHash(store.get('at:' + rel, ''));
paintBar();
frame.addEventListener('load', showFrame);      // no layer in it, or a page that never says ready
frame.src = docUrl();
})();
