/* Friends list and live chat in the top bar ("make it so we can message each other through the workbench somehow in real time like in video games how you have like a friends list ...
   a button next to recording, between recording and goals"; "the guest can ping me"). Server: panes/chat.py. The button sits between the call recorder and the goals pill (the phone has no
   recorder: it joins the tools line of the phone's top bar). A click drops the friends list with a presence dot and an unread count; a click on a friend opens the thread: messages both ways,
   Enter sends, the bell pings (a push to his phone, a ring on his button).

   REAL TIME: one long call to /api/chat/state?wait=20 is always open while the page lives; the server answers it the moment a message arrives and the page asks again. No timer, no second channel.
   Text reaches the page as text, never as markup, and nothing here goes to an agent or into a prompt. Open state and the thread kept: localStorage wb.chat.open / wb.chat.with. A push opens /?friend=<id> (/?chat= is an agent key, push.js). */
(function () {
  const OPEN_KEY = 'wb.chat.open', WITH_KEY = 'wb.chat.with', WAIT = 20;
  const H = {'Content-Type': 'application/json', 'X-Workbench': '1'};
  const ls = {
    get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch (_) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) {} },
  };
  const S = {me: null, friends: [], msgs: [], n: 0, open: ls.get(OPEN_KEY, false), with: ls.get(WITH_KEY, null), btn: null, pop: null, ring: 0, started: false, err: 0, title: '', shown: null};
  const phone = () => document.documentElement.classList.contains('phone-shell');
  const h = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const hhmm = t => Number.isFinite(t) ? new Date(t * 1000).toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'}) : '';
  const day = t => { if (!Number.isFinite(t)) return ''; const d = new Date(t * 1000), n = new Date(); return d.toDateString() === n.toDateString() ? '' : d.toLocaleDateString('en-GB', {day: 'numeric', month: 'short'}) + ' '; };
  const NS = 'http://www.w3.org/2000/svg';
  const ICON = '<circle cx="9" cy="8" r="3.2"/><path d="M3 19c0-3.6 2.7-5.6 6-5.6s6 2 6 5.6"/><circle cx="17" cy="9" r="2.5"/><path d="M16.5 13.6c2.7.2 4.5 1.9 4.5 4.8"/>';
  const BELL = '<path d="M6 16V11a6 6 0 0 1 12 0v5l1.5 2h-15z"/><path d="M10 21h4"/>';
  const svg = (inner, px) => { const s = document.createElementNS(NS, 'svg'); for (const [k, v] of Object.entries({viewBox: '0 0 24 24', width: px || 16, height: px || 16, fill: 'none', stroke: 'currentColor', 'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true'})) s.setAttribute(k, v); s.innerHTML = inner; return s; };   // fixed strings above, no data

  async function call(path, body, timeoutMs) {
    try {
      const sig = phone() && body === undefined && typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function'
        ? AbortSignal.timeout(timeoutMs || 8000) : undefined;
      const r = await fetch(path, body === undefined ? {headers: {'X-Workbench': '1'}, signal: sig}
        : {method: 'POST', headers: H, body: JSON.stringify(body)});
      const j = await r.json();
      return !r.ok && j && !j.error ? {error: 'HTTP ' + r.status} : j;
    } catch (_) { return {error: 'offline'}; }
  }
  const friend = id => S.friends.find(f => f.id === id);
  const unreadTotal = () => S.friends.reduce((a, f) => a + (f.unread || 0), 0);
  const thread = id => S.msgs.filter(m => (m.from === id || m.to === id));
  const who = c => 'var(--who-' + (c == null ? 0 : c) + ',' + ['var(--yel)', 'var(--b)', 'var(--gain)', 'var(--loss)', 'var(--faint)'][c || 0] + ')';

  /* ---- the button ---- */
  function build() {
    if (S.btn) return;
    const b = h('button', 'hb-fr'); b.id = 'wbFriends'; b.type = 'button'; b.setAttribute('aria-haspopup', 'dialog'); b.setAttribute('aria-expanded', 'false'); b.hidden = true;
    b.append(svg(ICON, 16), h('i', 'fr-dot'), h('b', 'fr-n'));
    b.addEventListener('click', e => { e.stopPropagation(); setOpen(!S.open); });
    const p = h('div', 'fr-pop'); p.id = 'wbFriendsPop'; p.setAttribute('role', 'dialog'); p.setAttribute('aria-label', 'Friends'); p.hidden = true;
    document.body.append(p);
    S.btn = b; S.pop = p;
    document.addEventListener('pointerdown', e => { if (S.open && !e.target?.closest?.('#wbFriendsPop,#wbFriends')) setOpen(false); }, true);
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && S.open) setOpen(false); });
    window.addEventListener('resize', place);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) {
        mount();
        markRead();
        if (wakeLoop) { const w = wakeLoop; wakeLoop = null; w(); }
        if (S.pulseSync) sync();
      }
    });
    window.addEventListener('wb:chrome', mount);
  }
  function mount() {
    const b = S.btn;
    if (!b) return;
    const tools = document.querySelector('.phone-top .phone-tools');
    if (phone()) { if (tools && b.parentNode !== tools) tools.prepend(b); return; }
    const header = document.querySelector('#shell > header');
    if (!header) return;
    const mach = document.getElementById('wbMach');
    if (b.parentNode !== header) header.insertBefore(b, mach && mach.parentNode === header ? mach : null);      /* where it sits is CSS order (chat.css): right of the goals pill, left of the recorder; no DOM fight with the pill's own mount */
  }
  function paintBtn() {
    const b = S.btn;
    if (!b) return;
    b.hidden = !S.me;
    const n = unreadTotal(), on = S.friends.filter(f => f.online).length;
    b.querySelector('.fr-n').textContent = n ? String(n > 99 ? '99+' : n) : '';
    b.dataset.unread = n ? '1' : '';
    b.dataset.online = on ? '1' : '';
    b.setAttribute('aria-expanded', String(S.open));
    b.title = (S.friends.length ? S.friends.map(f => f.name + (f.online ? ' online' : ' offline')).join(', ') : 'Friends') + (n ? ' · ' + n + ' unread' : '');
    b.classList.toggle('ring', !!S.ring);
    if (document.title !== S.shown) S.title = document.title;      // app.js renamed the tab since: that is the title now, not the one seen at load
    S.shown = n ? '(' + n + ') ' + S.title : S.title;
    if (document.title !== S.shown) document.title = S.shown;
  }
  function place() {
    if (!S.open || !S.btn || S.pop.hidden) return;
    const r = S.btn.getBoundingClientRect(), w = Math.min(340, innerWidth - 16);
    S.pop.style.width = w + 'px';
    S.pop.style.left = Math.max(8, Math.min(innerWidth - w - 8, r.right - w)) + 'px';
    S.pop.style.top = Math.min(r.bottom + 6, innerHeight - 120) + 'px';
    S.pop.style.maxHeight = Math.max(200, innerHeight - r.bottom - 20) + 'px';
  }
  function setOpen(v) {
    S.open = !!v; ls.set(OPEN_KEY, S.open);
    if (S.open) S.ring = 0;
    paintPop(); place(); paintBtn();
    if (S.open && S.with) { markRead(); const ta = S.pop.querySelector('textarea'); if (ta && !phone()) ta.focus({preventScroll: true}); }
  }

  /* ---- the panel: the list, or one thread ---- */
  function paintPop() {
    const p = S.pop;
    if (!p) return;
    p.hidden = !S.open;
    if (!S.open) return;
    const keep = p.querySelector('textarea'), typed = keep ? keep.value : '', focused = keep && document.activeElement === keep;
    const old = p.querySelector('.fr-msgs'), atEnd = !old || old.scrollHeight - old.scrollTop - old.clientHeight < 40;
    p.textContent = '';
    const f = S.with && friend(S.with);
    if (!f) { if (S.started) { S.with = null; ls.set(WITH_KEY, null); } p.append(listView()); }      // before the first answer nobody is known yet: the thread waits for it
    else { p.append(threadView(f, typed)); const m = p.querySelector('.fr-msgs'); if (m) m.scrollTop = atEnd ? m.scrollHeight : old ? old.scrollTop : m.scrollHeight; if (focused) { const ta = p.querySelector('textarea'); if (ta) { ta.focus(); } } }
    place();
  }
  function listView() {
    const w = h('div', 'fr-list');
    const head = h('div', 'fr-h'); head.append(h('b', null, 'Friends'), h('span', null, S.friends.filter(f => f.online).length + ' online'));
    w.append(head);
    if (!S.friends.length) w.append(h('div', 'fr-empty', 'Nobody here yet.'));
    for (const f of S.friends) {
      const row = h('button', 'fr-row'); row.type = 'button';
      const dot = h('i', 'fr-pres'); dot.dataset.on = f.online ? '1' : '';
      const nm = h('span', 'fr-nm', f.name); nm.style.setProperty('--who', who(f.c));
      row.append(dot, nm, h('em', null, f.online ? 'online' : 'offline'));
      if (f.unread) row.append(h('b', 'fr-bd', String(f.unread)));
      row.addEventListener('click', () => { S.with = f.id; ls.set(WITH_KEY, f.id); paintPop(); markRead(); const ta = S.pop.querySelector('textarea'); if (ta && !phone()) ta.focus(); });
      w.append(row);
    }
    return w;
  }
  function threadView(f, typed) {
    const w = h('div', 'fr-thread');
    const head = h('div', 'fr-h');
    const back = h('button', 'fr-back', '‹'); back.type = 'button'; back.setAttribute('aria-label', 'Friends');
    back.addEventListener('click', () => { S.with = null; ls.set(WITH_KEY, null); paintPop(); });
    const dot = h('i', 'fr-pres'); dot.dataset.on = f.online ? '1' : '';
    const nm = h('b', 'fr-nm', f.name); nm.style.setProperty('--who', who(f.c));
    const ping = h('button', 'fr-ping'); ping.type = 'button'; ping.title = 'Ping ' + f.name + ': a push to his phone and a ring on his button'; ping.setAttribute('aria-label', 'Ping');
    ping.append(svg(BELL, 15), h('span', null, 'Ping'));
    ping.addEventListener('click', () => { send(f.id, '', true); ping.dataset.sent = '1'; setTimeout(() => { ping.dataset.sent = ''; }, 1500); });
    head.append(back, dot, nm, h('span', null, f.online ? 'online' : 'offline'), ping);
    const list = h('div', 'fr-msgs');
    const ms = thread(f.id);
    if (!ms.length) list.append(h('div', 'fr-empty', 'Say something to ' + f.name + '.'));
    let lastDay = '';
    for (const m of ms) {
      const d = day(m.t);
      if (d !== lastDay) { lastDay = d; if (d) list.append(h('div', 'fr-day', d.trim())); }
      const mine = m.from === (S.me && S.me.id), c = mine ? S.me.c : f.c;
      const row = h('div', 'fr-m' + (mine ? ' mine' : '') + (m.ping ? ' ping' : '') + (m.pending ? ' pending' : '')); row.style.setProperty('--who', who(c));
      const bub = h('div', 'fr-b'); bub.textContent = m.ping && !m.text ? '🔔 ' + (mine ? 'you pinged ' + f.name : 'pinged you') : (m.ping ? '🔔 ' : '') + (m.text || '');
      row.append(bub, h('span', 'fr-t', hhmm(m.t)));
      list.append(row);
    }
    const form = h('form', 'fr-send');
    const ta = h('textarea'); ta.rows = 1; ta.placeholder = 'Message ' + f.name; ta.maxLength = 2000; ta.value = typed || ''; ta.setAttribute('enterkeyhint', 'send');
    const go = h('button', 'fr-go', 'Send'); go.type = 'submit';
    const fit = () => { ta.style.height = 'auto'; ta.style.height = Math.min(110, ta.scrollHeight) + 'px'; };
    ta.addEventListener('input', fit);
    ta.addEventListener('keydown', e => { e.stopPropagation(); if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); } });
    form.addEventListener('submit', e => { e.preventDefault(); const t = ta.value.trim(); if (!t) return; ta.value = ''; fit(); send(f.id, t, false); });
    form.append(ta, go);
    w.append(head, list, form);
    requestAnimationFrame(fit);
    return w;
  }

  /* ---- sending and reading ---- */
  async function send(to, text, ping) {
    if (!S.me) return;
    const tmp = {n: -Date.now(), t: Date.now() / 1000, from: S.me.id, to, text, ping, pending: true};
    S.msgs.push(tmp); paintPop();
    const r = await call('/api/chat/send', {to, text, ping});
    S.msgs = S.msgs.filter(m => m !== tmp);
    if (r && r.ok && r.msg) { if (!S.msgs.some(m => m.n === r.msg.n)) S.msgs.push(r.msg); }
    else { S.msgs.push({...tmp, pending: false, text: (text || 'ping') + '  (not sent: ' + ((r && r.error) || 'offline') + ')'}); }
    paintPop();
  }
  async function markRead() {
    const f = S.with && friend(S.with);
    if (!f || !S.open || document.hidden || !f.unread) return;
    f.unread = 0; paintBtn(); paintPop();
    call('/api/chat/read', {with: f.id});
  }
  function beep() {
    let c;
    try {
      const A = window.AudioContext || window.webkitAudioContext; c = new A();
      const o = c.createOscillator(), g = c.createGain();
      o.type = 'sine'; o.frequency.value = 880; g.gain.setValueAtTime(.001, c.currentTime); g.gain.exponentialRampToValueAtTime(.12, c.currentTime + .02); g.gain.exponentialRampToValueAtTime(.001, c.currentTime + .35);
      o.connect(g); g.connect(c.destination); o.start(); o.stop(c.currentTime + .4); setTimeout(() => c.close().catch(() => {}), 600);
    } catch (_) { c?.close?.().catch(() => {}); }
  }
  function arrive(fresh) {
    const mine = S.me && S.me.id, incoming = fresh.filter(m => m.to === mine && !m.pending);
    if (!incoming.length) return;
    const pinged = incoming.some(m => m.ping);
    if (pinged || !S.open || document.hidden) { S.ring = Date.now(); paintBtn(); setTimeout(() => { if (Date.now() - S.ring >= 2900) { S.ring = 0; paintBtn(); } }, 3000); }
    if (pinged) beep();
  }
  function take(d) {
    if (!d || d.error || !d.me) return false;
    S.me = d.me; S.friends = d.friends || [];
    const have = new Set(S.msgs.filter(m => !m.pending).map(m => m.n)), fresh = (d.msgs || []).filter(m => !have.has(m.n));
    const pend = S.msgs.filter(m => m.pending);
    S.msgs = S.msgs.filter(m => !m.pending).concat(fresh).concat(pend);
    S.n = Math.max(S.n, d.n || 0);
    if (S.with && !friend(S.with)) S.with = null;
    if (fresh.length && S.started) arrive(fresh);
    S.started = true;
    paintBtn();
    if (S.open && (fresh.length || !S.pop.querySelector('.fr-list, .fr-thread'))) { paintPop(); if (fresh.some(m => m.to === S.me.id)) markRead(); }
    else if (S.open) { const l = S.pop.querySelector('.fr-list'); if (l) paintPop(); }
    return true;
  }
  /* the long call: answers the moment something arrives for this person, then asks again; pauses while tab is hidden */
  let wakeLoop = null, syncing = false;
  const waitVisible = () => document.hidden ? new Promise(res => { wakeLoop = res; }) : Promise.resolve();
  async function sync() {
    if (syncing || document.hidden) return;
    syncing = true;
    try {
      const d = await call('/api/chat/state' + (S.started ? '?since=' + S.n : ''), undefined, 8000);
      if (take(d)) S.err = 0;
    } finally { syncing = false; }
  }
  async function loop() {
    for (;;) {
      if (document.hidden) { await waitVisible(); continue; }
      const lp = S.started;
      const d = await call('/api/chat/state' + (lp ? '?since=' + S.n + '&wait=' + WAIT : ''), undefined, lp ? (WAIT + 10) * 1000 : 8000);
      if (take(d)) { S.err = 0; continue; }
      S.err = Math.min(S.err + 1, 6);
      await new Promise(r => setTimeout(r, 1500 * S.err));
    }
  }

  function start() {
    if (S.btn) return;
    build(); mount();
    if (!S.btn.isConnected) { let tries = 0; const mt = setInterval(() => { mount(); if ((S.btn && S.btn.isConnected) || ++tries >= 40) clearInterval(mt); }, 1500); }
    const m = /[?&]friend=([a-z0-9_-]+)/.exec(location.search);
    if (m) { S.with = m[1]; S.open = true; ls.set(WITH_KEY, S.with); ls.set(OPEN_KEY, true); try { history.replaceState(null, '', location.pathname + location.hash); } catch (_) {} }
    paintBtn();
    const pulse = !(window.WB && WB.guest) && (window.WBpulse || (window.WB && WB.pulse));
    if (pulse) { S.pulseSync = true; pulse.on('chat_rev', sync); sync(); setInterval(sync, 40000); }
    else loop();
    setInterval(() => { if (!document.hidden) { paintBtn(); if (S.open && S.pop.querySelector('.fr-list')) paintPop(); } }, 15000);
    if (S.open) setTimeout(() => { paintPop(); place(); }, 600);
  }
  window.WBchat = {state: () => ({me: S.me, friends: S.friends, msgs: S.msgs, open: S.open, with: S.with}),
    open: (v, id) => { if (id) { S.with = id; ls.set(WITH_KEY, id); } setOpen(v); }};
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
