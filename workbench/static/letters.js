/* Letters: agents ask the owner for a ruling (The owner, 2026-10-07; server panes/letters.py).
   One envelope button right of "add a pane" in the header, and the same button in the phone top bar
   (phone.js): closed with a red count while letters are unread, open when there are none. Click it
   and a list drops down: who asks, the question, its age, links to the context, a reply box and a
   dismiss. Opening the list marks what it shows read. A letter the asker decided itself (blocked, no
   answer) stays listed as "Decided by the agent", never unread; a reply overrules it, the × lets it
   stand. Opening selects the first reply box (Enter or push-to-talk answers it), and each answer moves
   on to the next. Quiet on purpose: no toast, sound or popup.
   PUSH ("i shouldnt have to refresh to get new notifications ... they should be instant"):
   a held server-sent stream, /api/letters/stream (panes/letters.py), carries the whole list on every change,
   so a letter posted from the CLI shows in about half a second. The browser allows ~6 connections per host and
   the agent panes already hold streams, so only ONE page per browser holds it: the others wait on a Web Lock
   and get the list over a BroadcastChannel; when the holder closes, the next page takes the lock. A page without
   either API opens its own stream. The slow poll (SLOW_MS) runs only while no stream is delivering; a dropped
   stream reconnects with a backoff (a server restart is one or two tries) and its first frame is the full list.
   Exposes window.WBletters.button(). */
(() => {
  const ON = false;                // off since 28-10, code kept (panes/letters.py ON, test_letters keeps them equal)
  const SLOW_MS = 60000;           // the fallback poll, only while no stream delivers
  const STALL_MS = 45000;          // the server's heartbeat is 15 s
  const svg = d => '<svg class="wbi" viewBox="0 0 16 16" fill="none" stroke="currentColor" ' +
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" ' +
    'focusable="false">' + d + '</svg>';
  const ICON = {
    closed: svg('<rect x="1.8" y="3.6" width="12.4" height="8.8" rx="1.4"/><path d="m2.4 4.4 5.6 4.3 5.6-4.3"/>'),
    open: svg('<path d="M1.8 7v5.1c0 .7.6 1.3 1.3 1.3h9.8c.7 0 1.3-.6 1.3-1.3V7L8 2.6z"/>' +
              '<path d="m2.3 7.3 5.7 3.7 5.7-3.7"/>'),
  };
  const S = {letters: [], unread: 0, skew: 0, buttons: new Set(), pop: null, anchor: null, timer: null,
             sel: null, settled: 0, started: false, live: false, lead: false, es: null, fails: 0, reT: null,
             stallT: null, dirty: false, bc: null, raw: null};
  const el = (...a) => WB.el(...a);

  function age(t) {
    const s = Math.max(0, Date.now() / 1000 + S.skew - (t || 0));
    return s < 60 ? 'now' : s < 3600 ? Math.floor(s / 60) + ' min' : s < 86400 ? Math.floor(s / 3600) + ' h'
      : Math.floor(s / 86400) + ' d';
  }

  // what a person would notice moving in a list: a redraw only when this changes
  const sig = ls => ls.map(l => [l.id, l.state, l.read ? 1 : 0, l.decision || ''].join('|')).join(';');
  // Takes a list from anywhere (poll, stream, another page); true when it differs from what is shown.
  function take(r) {
    const changed = sig(r.letters || []) !== sig(S.letters);
    S.letters = r.letters || [];
    S.unread = r.unread || 0;
    S.skew = (r.now || Date.now() / 1000) - Date.now() / 1000;
    paint();
    return changed;
  }
  async function load() {
    if (!ON || (window.WB && WB.guest)) return false;
    const r = await WB.get('/api/letters/list').catch(() => null);
    if (!r || r.error || r.guest_hidden) return false;
    return take(r);
  }
  // An open list shows the change too: new letters appear and are read, since the list shows them.
  // Not under an answer in flight (settle redraws when it is done).
  function redraw() {
    if (!isOpen()) return;
    if (S.pop.querySelector('.lt-busy')) { S.dirty = true; return; }
    S.dirty = false;
    draw(false);
    read();
  }
  async function refresh() {
    if (await load()) redraw();
  }
  function schedule() {
    clearTimeout(S.timer);
    S.timer = setTimeout(() => { if (!document.hidden && !S.live) refresh(); schedule(); }, SLOW_MS);
  }

  /* ── push ── */
  const LOCK = 'wb-letters-stream', CHAN = 'wb-letters';
  function arm(ms) {
    clearTimeout(S.stallT);
    S.stallT = setTimeout(() => { if (S.lead) fail(); else S.live = false; }, ms);
  }
  function heard(r) {                         // a list from the stream or from the page holding it
    S.live = true;
    arm(STALL_MS);
    if (take(r)) redraw();
  }
  function closeStream() {
    clearTimeout(S.reT); clearTimeout(S.stallT);
    S.reT = S.stallT = null;
    if (S.es) { try { S.es.close(); } catch (_) {} }
    S.es = null;
  }
  function fail(wait) {
    closeStream();
    S.live = false;
    S.fails++;
    S.reT = setTimeout(openStream, wait || Math.min(1000 * Math.pow(2, S.fails - 1), 10000));
  }
  function openStream() {
    closeStream();
    let es;
    try { es = new EventSource('/api/letters/stream'); } catch (_) { fail(); return; }
    S.es = es;
    arm(20000);                               // the first frame is the proof; an open socket is not
    const on = (name, fn) => es.addEventListener(name, e => {
      if (es !== S.es) return;
      let d = null;
      try { d = JSON.parse(e.data); } catch (_) { return; }
      fn(d);
    });
    on('list', d => {
      S.fails = 0;
      S.raw = d;
      heard(d);
      if (S.bc) S.bc.postMessage({list: d});
    });
    on('hb', () => { S.fails = 0; S.live = true; arm(STALL_MS); if (S.bc) S.bc.postMessage({hb: 1}); });
    on('bye', () => fail(30000));
    es.onerror = () => { if (es === S.es) fail(); };
  }
  function lead() { S.lead = true; openStream(); }
  function start() {
    S.started = true;
    try { S.bc = new BroadcastChannel(CHAN); } catch (_) { S.bc = null; }
    if (S.bc) S.bc.onmessage = e => {
      const m = e.data || {};
      if (S.lead) { if (m.hello && S.raw) S.bc.postMessage({list: S.raw}); return; }   // a page just opened
      if (m.list) heard(m.list);
      else if (m.hb) { S.live = true; arm(STALL_MS); }
    };
    refresh();
    schedule();
    if (S.bc) S.bc.postMessage({hello: 1});   // the page holding the stream answers with its list
    if (S.bc && navigator.locks && navigator.locks.request) {
      // granted to one page; the never-settling promise holds it until that page closes
      navigator.locks.request(LOCK, () => { lead(); return new Promise(() => {}); }).catch(lead);
    } else lead();
  }
  // back on screen (a phone woken, a laptop resumed): fresh list now, and the stream at once if it was down
  function wake() {
    if (!S.started) return;                   // letters off (ON) or no envelope on this page: nothing to fetch
    refresh();
    if (S.lead && !S.es) { S.fails = 0; openStream(); }
  }

  function paint() {
    const waiting = S.letters.filter(l => l.state !== 'decided').length;
    const decided = S.letters.length - waiting;
    // at most two per page (header, phone bar), made before they are in the DOM: never pruned
    S.buttons.forEach(b => {
      const closed = S.unread > 0;
      b.innerHTML = closed ? ICON.closed : ICON.open;
      if (closed) b.append(el('b', {class: 'lt-badge'}, S.unread > 99 ? '99+' : String(S.unread)));
      b.classList.toggle('lt-unread', closed);
      b.dataset.unread = String(S.unread);
      b.dataset.waiting = String(waiting);
      b.dataset.decided = String(decided);
      const t = closed ? `${S.unread} unread letter${S.unread > 1 ? 's' : ''} from agents`
        : waiting ? `${waiting} letter${waiting > 1 ? 's' : ''} waiting for your answer`
        : decided ? `${decided} letter${decided > 1 ? 's' : ''} decided by the agent, yours to overrule`
        : 'No letters';
      b.title = t;
      b.setAttribute('aria-label', 'Letters: ' + t);
    });
  }

  function button(cls) {
    if (!ON) return el('span', {hidden: ''});   // no envelope, no stream
    const b = el('button', {class: cls || 'icon', 'data-menu': 'letters', 'aria-haspopup': 'true',
      onclick: e => toggle(e.currentTarget)});
    S.buttons.add(b);
    paint();
    if (!S.started) start();
    return b;
  }

  const isOpen = () => S.pop && S.pop.isConnected;
  function close() { if (isOpen()) S.pop.remove(); S.pop = null; }
  function toggle(anchor) {
    if (isOpen()) { const same = S.anchor === anchor; close(); if (same) return; }
    document.querySelectorAll('.wbmenu').forEach(m => m.remove());
    S.anchor = anchor;
    S.pop = el('div', {class: 'wbmenu lt-menu', role: 'dialog', 'aria-label': 'Letters'});
    S.pop.dataset.owner = 'letters';
    document.body.append(S.pop);
    place();
    S.sel = null; S.settled = 0;
    draw(!phone());
    load().then(() => { if (isOpen()) { draw(!phone() && !S.pop.contains(document.activeElement)); read(); } });
  }
  function place() {
    if (!isOpen() || phone()) return;
    const r = S.anchor.getBoundingClientRect();
    S.pop.style.top = (r.bottom + 5) + 'px';
    S.pop.style.right = Math.max(6, window.innerWidth - r.right) + 'px';
  }
  async function read() {
    const ids = S.letters.filter(l => !l.read).map(l => l.id);
    if (!ids.length) return;
    S.letters.forEach(l => { l.read = l.read || Date.now() / 1000; });
    S.unread = 0;
    paint();
    await WB.post('/api/letters/read', {ids}).catch(() => {});
  }

  // The sender's chat: the pane that asked (Ops › Agents' adopt handoff), the phone's deck first.
  function openChat(l) {
    close();
    if (window.WBphone && WBphone.goTo(l.key)) return;
    try { localStorage.setItem('wb-agent-adopt', JSON.stringify({session: l.key, project: l.project,
      targetSlot: WB.windowSlot, at: Date.now()})); } catch (_) {}
    WB.goTo('agent', l.project || WB.project);
  }
  // a URL as it is; a workspace file through the letter's own route (text, images, HTML, PDF)
  const fileHref = l => /^https?:\/\//.test(l.link) ? l.link : '/api/letters/file?id=' + encodeURIComponent(l.id);

  /* Answering in a row (The owner, 2026-10-07): "when i open the notifications i wanted the first reply chat box to be
     selected so i can switch to keyboard and i want to be able to push to talk answer, and then when each
     notification is answered it auto selects the next one". The selected box has the cursor and is
     push-to-talk's target (data-ptt-default, static/ptt.js), so dictation lands there and sends like Enter.
     Letters an agent decided itself are skipped: they need no answer. On the phone the cursor would pop the
     keyboard over the list before it is read, so opening selects without focusing; after a reply sent from the
     keyboard the next box takes it, so the keyboard stays up. */
  const phone = () => document.documentElement.classList.contains('phone-shell');
  const boxes = () => isOpen()
    ? [...S.pop.querySelectorAll('.lt-row:not(.lt-decided):not(.lt-busy) .lt-input')] : [];
  function select(box, focus) {
    if (!isOpen()) return;
    S.pop.querySelectorAll('[data-ptt-default]').forEach(x => x.removeAttribute('data-ptt-default'));
    S.sel = box ? box.closest('.lt-row').dataset.id : null;
    if (!box) return;
    box.setAttribute('data-ptt-default', '');
    if (focus) box.focus();
  }
  // Redraws keep what was typed and where the cursor was.
  function draw(focus) {
    if (!isOpen()) return;
    const drafts = {};
    let at = null;
    S.pop.querySelectorAll('.lt-row').forEach(r => {
      const i = r.querySelector('.lt-input');
      if (i.value) drafts[r.dataset.id] = i.value;
      if (i === document.activeElement) at = r.dataset.id;
    });
    WB.clear(S.pop);
    if (!S.letters.some(l => l.state !== 'decided')) S.pop.append(el('div', {class: 'lt-empty'},
      S.settled ? 'All answered.' : S.letters.length ? 'Nothing to answer.' : 'No letters.'));
    S.letters.forEach(l => S.pop.append(row(l)));
    S.pop.querySelectorAll('.lt-row').forEach(r => {
      if (drafts[r.dataset.id]) r.querySelector('.lt-input').value = drafts[r.dataset.id];
    });
    const want = at || S.sel;
    const keep = want && boxes().find(b => b.closest('.lt-row').dataset.id === want);
    select(keep || boxes()[0], focus || !!at);
  }
  function row(l) {
    const decided = l.state === 'decided';
    const input = el('input', {class: 'lt-input', type: 'text', placeholder: decided ? 'Overrule' : 'Reply',
      maxlength: '1000', 'aria-label': (decided ? 'Overrule ' : 'Reply to ') + (l.from || 'agent'), 'data-ptt': ''});
    const send = () => {
      const text = input.value.trim();
      if (text) settle(r, '/api/letters/answer', {id: l.id, text});
    };
    // Enter sends: typed, or the Enter push-to-talk sends after the dictated words (ptt.js stop)
    input.addEventListener('keydown', e => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); send(); }
    });
    input.addEventListener('focus', () => select(input, false));
    const links = [
      l.key ? el('button', {class: 'lt-link', onclick: () => openChat(l)}, 'open chat') : null,
      l.link ? el('a', {class: 'lt-link', href: fileHref(l), target: '_blank', rel: 'noopener',
        title: l.link}, l.link.split(/[\\/]/).filter(Boolean).pop() || l.link) : null,
    ].filter(Boolean);
    const r = el('div', {class: 'lt-row' + (decided ? ' lt-decided' : l.read ? '' : ' lt-new'), 'data-id': l.id},
      el('div', {class: 'lt-head'},
        el('span', {class: 'lt-from'}, l.from || 'agent'),
        el('span', {class: 'lt-age mono'}, age(l.created)),
        el('button', {class: 'lt-x', title: decided ? 'Let the decision stand' : 'Dismiss. The agent keeps its default.',
          'aria-label': 'Dismiss', onclick: () => settle(r, '/api/letters/dismiss', {id: l.id})}, '×')),
      el('div', {class: 'lt-q'}, l.text),
      decided ? el('div', {class: 'lt-dec'}, 'Decided by the agent: ' + (l.decision || ''))
        : l.default ? el('div', {class: 'lt-def'}, 'If no answer: ' + l.default) : null,
      links.length ? el('div', {class: 'lt-links'}, links) : null,
      el('form', {class: 'lt-reply', 'data-ptt-pane': '', onsubmit: e => { e.preventDefault(); send(); }},
        input, el('button', {class: 'lt-send', type: 'submit'}, 'Send')));
    return r;
  }
  async function settle(r, route, body) {
    if (r.classList.contains('lt-busy')) return;
    r.classList.add('lt-busy');
    let res = null;
    try { res = await WB.post(route, body); } catch (_) {}   // network down: the row must not stay busy
    if (!res || res.error) { r.classList.remove('lt-busy'); return; }
    S.letters = S.letters.filter(l => l.id !== body.id);
    S.settled++;
    // the next letter to answer: the first below this one, else the first above it
    const rows = isOpen() ? [...S.pop.querySelectorAll('.lt-row')] : [];
    const after = rows.slice(rows.indexOf(r) + 1).concat(rows.slice(0, rows.indexOf(r)));
    const next = boxes().sort((a, b) => after.indexOf(a.closest('.lt-row')) - after.indexOf(b.closest('.lt-row')))[0];
    // the cursor follows when it was in this row (or nowhere); on the phone only when it was in the reply box
    const here = document.activeElement;
    const inRow = r.contains(here), typing = inRow && here.matches('.lt-input');
    const follow = phone() ? typing : inRow || !here || here === document.body || here === S.pop;
    r.remove();
    if (!next) draw(false);
    else select(next, follow);
    paint();
    if (S.dirty) redraw();                    // a change pushed while this answer was in flight
  }

  window.addEventListener('focus', wake);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) wake(); });
  window.addEventListener('pagehide', () => { closeStream(); clearTimeout(S.timer); if (S.bc) { try { S.bc.close(); } catch (_) {} S.bc = null; } });
  window.addEventListener('resize', place);
  window.WBletters = {button, refresh, get state() { return {letters: S.letters.slice(), unread: S.unread, live: S.live, lead: S.lead}; }};
})();
