/* Keep the composer inside the visible viewport when a phone keyboard opens. */
(() => {
  const phone = matchMedia('(max-width:760px), (pointer:coarse) and (max-width:1080px)');
  let vvRaf = 0, settleT = 0, lastH = '', lastTop = '', lastKb = null;
  function clearShell(shell) {
    if (lastH !== '' || shell.style.getPropertyValue('--phone-height')) {
      shell.style.removeProperty('--phone-height'); shell.style.removeProperty('--phone-bottom'); lastH = '';
    }
    if (lastTop !== '' || shell.style.getPropertyValue('--phone-top')) {
      shell.style.removeProperty('--phone-top'); lastTop = '';
    }
  }
  function applyViewport() {
    vvRaf = 0;
    const v = window.visualViewport, root = document.documentElement, shell = document.getElementById('shell');
    if (!phone.matches) {
      if (shell) clearShell(shell);
      if (lastKb) { root.classList.remove('phone-keyboard'); lastKb = false; }
      return;
    }
    if (v && Math.abs(v.scale - 1) > .05) return;
    const h = Math.round(v ? v.height : innerHeight), top = Math.round(v ? v.offsetTop : 0);
    const shrink = v ? innerHeight - v.height : 0, kb = !!v && shrink > 120;
    if (shell) {
      if (!kb && top <= 1 && Math.abs(shrink) <= 2) clearShell(shell);
      else {
        const hs = h + 'px', ts = top + 'px';
        if (hs !== lastH) { shell.style.setProperty('--phone-height', hs); shell.style.setProperty('--phone-bottom', 'auto'); lastH = hs; }
        if (ts !== lastTop) { shell.style.setProperty('--phone-top', ts); lastTop = ts; }
      }
    }
    if (!kb && window.scrollY > 0) window.scrollTo(0, 0);
    root.classList.toggle('phone-keyboard', kb);
    lastKb = kb;
  }
  function resize(settle) {
    if (!vvRaf) vvRaf = requestAnimationFrame(applyViewport);
    if (settle) { clearTimeout(settleT); settleT = setTimeout(() => { if (!vvRaf) vvRaf = requestAnimationFrame(applyViewport); }, 260); }
  }
  window.visualViewport?.addEventListener('resize', () => resize(false));
  window.visualViewport?.addEventListener('scroll', () => resize(false));
  ['resize', 'orientationchange', 'pageshow'].forEach(ev => window.addEventListener(ev, () => resize(true)));
  document.addEventListener('visibilitychange', () => { if (!document.hidden) resize(true); });
  ['focusin', 'focusout'].forEach(ev => document.addEventListener(ev, () => resize(true)));
  if (document.getElementById('shell')) applyViewport();
  else document.addEventListener('DOMContentLoaded', applyViewport, {once: true});
  window.addEventListener('wb:auth-required', () => {
    if (document.querySelector('.phone-auth')) return;
    document.body.append(WB.el('div', {class: 'phone-auth', role: 'alert'},
      'Phone access expired. ', WB.el('a', {href: location.href, onclick: e => { e.preventDefault(); location.reload(); }}, 'Sign in again'),
      ' or scan the phone QR in Ops on the desktop.'));
  });
})();

/* Mobile shell (1 crisp 48px top bar, zero bottom bar, swipe chat deck, bottom sheets). Exposes window.WBphone. */
(() => {
  const phone = matchMedia('(max-width:760px), (pointer:coarse) and (max-width:1080px)');
  if (new URLSearchParams(location.search).get('desktop') === '1') return;
  const root = document.documentElement, $ = s => document.querySelector(s), el = (...a) => WB.el(...a);
  const store = (k, v) => v === undefined ? WB.LS.json(k, {}) : WB.LS.put(k, v);
  const D = {live: [], key: null, tab: 'chat', seen: store('wb-phone-heard'),
             sheet: null, built: false, stub: null, heard: false,
             front: store('wb-phone-front'), activeState: {}};
  const svg = d => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const ICON = {
    menu: svg('<path d="M4 6h16M4 12h16M4 18h16"/>'),
    chat: svg('<path d="M4 5h16v11H9l-5 4z"/>'),
    runs: svg('<path d="M4 19V9M10 19V5M16 19v-7M22 19H2"/>'),
    swarm: svg('<circle cx="5" cy="12" r="2.2"/><circle cx="19" cy="5" r="2.2"/><circle cx="19" cy="12" r="2.2"/><circle cx="19" cy="19" r="2.2"/><path d="M7.2 12h9.6M12 12V7a2 2 0 0 1 2-2h2.8M12 12v5a2 2 0 0 0 2 2h2.8"/>'),
    usage: svg('<path d="M4 18a9 9 0 1 1 16 0"/><path d="m12 15 4-5"/>'),
    todo: svg('<path d="m4 7 2 2 3-3M4 16l2 2 3-3M13 8h7M13 17h7"/>'),
    more: svg('<circle cx="5" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="19" cy="12" r="1.4"/>'),
    plus: svg('<path d="M12 5v14M5 12h14"/>'),
    end: svg('<path d="M12 3v7"/><path d="M6.8 6.4a7.5 7.5 0 1 0 10.4 0"/>'),
    wave: svg('<path d="M4 10.5v3M8 7v10M12 3.5v17M16 7v10M20 10.5v3"/>'),
    camera: svg('<path d="M4 8h3l1.6-2.4h6.8L17 8h3a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z"/><circle cx="12" cy="13" r="3.6"/>'),
    figures: svg('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m3 16 5-5 4 4 3-3 6 6"/>'),
    model: svg('<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/>'),
    loop: svg('<path d="M4 9a8 8 0 0 1 14-3l2 2M20 4v4h-4M20 15a8 8 0 0 1-14 3l-2-2M4 20v-4h4"/>'),
    stop: svg('<rect x="6" y="6" width="12" height="12" rx="2"/>'),
    theme: svg('<circle cx="12" cy="12" r="8.5"/><path d="M12 3.5v17a8.5 8.5 0 0 0 0-17z" fill="currentColor" stroke="none"/>'),
    desktop: svg('<rect x="3" y="4.5" width="18" height="12" rx="1.5"/><path d="M9 20h6M12 16.5V20"/>'),
  };
  const GHOST = '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"><path d="M3.3 13.6V7.2a4.7 4.7 0 0 1 9.4 0v6.4l-1.55-1.25-1.6 1.25L8 12.35 6.45 13.6 4.85 12.35z"/><circle cx="6.3" cy="7.3" r=".95" fill="currentColor" stroke="none"/><circle cx="9.7" cy="7.3" r=".95" fill="currentColor" stroke="none"/></svg>';
  const optRow = (icon, label, sub, attrs) => el('button', {class: 'phone-opt', ...attrs},
    el('span', {class: 'phone-opt-g', 'aria-hidden': 'true', html: ICON[icon] || ''}),
    el('span', {class: 'phone-opt-l'}, label),
    sub !== undefined ? el('span', {class: 'phone-row-s'}, sub) : null);

  /* ── chat deck ── */
  const shown = r => r.turns > 0 || r.running;
  const child = r => !!r.parent;
  const workers = key => D.live.filter(r => child(r) && shown(r) && r.parent === key)
    .sort((a, b) => (b.running - a.running) || (b.created || 0) - (a.created || 0));
  function cards() {
    const list = D.live.filter(r => shown(r) && !child(r));
    const w = D.key && D.live.find(r => r.key === D.key && child(r));
    if (w) { const i = list.findIndex(r => r.key === w.parent); list.splice(i < 0 ? list.length : i + 1, 0, w); }
    if (D.key && D.key !== '+' && !list.some(r => r.key === D.key))
      list.push(D.stub && D.stub.key === D.key ? D.stub : {key: D.key, project: WB.project, turns: 0,
        name: paneName() || (D.front.key === D.key ? D.front.title || '' : ''), pending: true});
    return [...list, {key: '+', name: 'New chat'}];
  }
  const index = () => Math.max(0, cards().findIndex(c => c.key === D.key));
  const ghostly = c => !!c.key && c.key !== '+' && (!!c.ghost || (c.key === D.key && !!$('.agentpane.ghostmode:not(.agent-ghost)')));
  const named = c => c.key === '+' ? 'New chat' : ghostly(c) ? 'Ghost chat' : (c.name || c.title || (D.heard && !c.pending ? '(untitled)' : ''));
  const said = c => c.heed || 0;
  const unread = c => c.key !== '+' && said(c) > (D.seen[c.key] ?? said(c));
  const waiting = c => (c.waiting || 0) > 0;
  const paneNow = () => { const d = WB.diag(); return (d.cells[d.active] || {}).pane; };
  const paneName = () => { const t = ($('.agentpane:not(.agent-ghost) .agent-title') || {}).textContent || ''; return t === 'New session' ? '' : t; };
  const expected = () => { const d = WB.diag(); return WB.expectedAgentKey(d.cells[d.active], d.active); };
  function info() {
    const cs = cards(), i = index(), c = cs[i] || {};
    return {key: D.key, index: i, count: cs.length, project: c.project || null, title: named(c)};
  }
  let lastSig = '';
  function announce() {
    const d = info(), sig = [d.key, d.index, d.count].join(':');
    if (sig === lastSig) return;
    lastSig = sig;
    window.dispatchEvent(new CustomEvent('wb:phone-deck', {detail: {key: d.key, index: d.index, count: d.count}}));
  }

  function bind(c) {
    if (!c || c.key === '+') return;
    if (c.key !== D.key) leaveChat();
    D.key = c.key; D.tab = 'chat';
    const project = WB.projects.some(p => p.id === c.project) ? c.project : WB.project;
    WB.adoptAgent(c.key, project);
    WB.goTo('agent', project);
    paint();
  }
  function offBoard() {
    const h = location.hash, qi = h.indexOf('?'), q = new URLSearchParams(qi < 0 ? '' : h.slice(qi + 1)), ch = q.get('ch');
    if (q.has('ch')) { q.delete('ch'); history.replaceState(history.state, '', h.slice(0, qi) + (q.toString() ? '?' + q : '')); }
    D.tab = 'chat';
    if (ch && /^[A-Za-z0-9_-]{1,80}$/.test(ch)) bind(cards().find(c => c.key === ch) || {key: ch, project: WB.project, turns: 0, name: ''});
    else WB.goTo('agent');
  }
  function goTo(key) {
    const c = cards().find(x => x.key === key);
    if (!c) return false;
    if (c.key !== '+') { bind(c); return true; }
    newChat('workspace');
    return true;
  }
  const step = d => { const c = cards()[index() + d]; return c ? goTo(c.key) : false; };
  function newChat(project, key) {
    key = key || 'wb-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    project = WB.projects.some(p => p.id === project) ? project : WB.project;
    D.stub = {key, project, turns: 0, name: '', created: Date.now() / 1000};
    bind(D.stub);
  }
  const dotWindow = (i, n, max = 9) => n <= max ? [0, n] : [Math.max(0, Math.min(n - max, i - (max >> 1))), Math.max(0, Math.min(n - max, i - (max >> 1))) + max];

  /* ── chrome: ONE 48 px top bar, zero bottom bar ── */
  let top, peek;
  function build() {
    if (D.built) return;
    D.built = true;
    const shell = $('#shell');
    const tools = el('span', {class: 'phone-tools'});
    if (window.WBhead && WBhead.makeGlobalPill && !(window.WB && WB.guest))
      tools.append(WBhead.makeGlobalPill('agents', true));
    tools.append(el('button', {class: 'phone-iconbtn phone-more-btn', type: 'button',
      'aria-label': 'Chat actions', title: 'New chat / End chat', html: ICON.more, onclick: () => actionMenu()}));
    top = el('div', {class: 'phone-top'},
      el('button', {class: 'phone-iconbtn phone-drawer-btn', type: 'button',
        'aria-label': 'Navigation menu', title: 'Menu', html: ICON.menu, onclick: () => navDrawer()}),
      el('button', {class: 'phone-mid', type: 'button', onclick: () => chatList()},
        el('span', {class: 'phone-title'}, el('span', {class: 'phone-ghost', hidden: true, html: GHOST,
          'aria-label': 'Ghost mode on', title: 'Ghost chat: not saved, other agents cannot see it'}),
          el('span', {class: 'phone-name'})),
        el('span', {class: 'phone-subbar'},
          el('span', {class: 'phone-status', hidden: true, role: 'status'},
            el('i', {class: 'phone-status-dot', 'aria-hidden': 'true'}),
            el('span', {class: 'phone-status-txt'})),
          el('span', {class: 'phone-dots', 'aria-hidden': 'true'}))),
      tools);
    peek = el('div', {class: 'phone-peek', hidden: true, 'aria-hidden': 'true'},
      el('div', {class: 'phone-peek-t'}), el('div', {class: 'phone-peek-x'}),
      el('div', {class: 'phone-peek-f md wide chat', hidden: true}));
    shell.prepend(top);
    if (window.WBhead && WBhead.mountPhonePills) WBhead.mountPhonePills(tools);
    shell.append(peek);
    swipe(top); swipe($('#main'));
    window.ResizeObserver && new ResizeObserver(schedulePlace).observe($('#main'));
  }

  let placeRaf = 0, lastPlace = '';
  const schedulePlace = () => { if (!placeRaf && WB.onPhone()) placeRaf = requestAnimationFrame(() => { placeRaf = 0; place(); }); };
  function place() {
    const m = $('#main');
    if (!m || !peek) return;
    const sig = [m.offsetLeft, m.offsetTop, m.offsetWidth, m.offsetHeight].join(',');
    if (sig === lastPlace) return;
    lastPlace = sig;
    Object.assign(peek.style, {left: m.offsetLeft + 'px', top: m.offsetTop + 'px', width: m.offsetWidth + 'px', height: m.offsetHeight + 'px'});
  }

  function resume() {
    const fire = () => document.querySelector('.agentpane [aria-label="Resume a past session"]')?.click();
    if (D.key !== '+' && D.tab === 'chat' && paneNow() === 'agent') return fire();
    const real = cards().filter(c => c.key !== '+'), c = real[real.length - 1];
    if (c) bind(c); else { D.key = null; D.tab = 'chat'; WB.goTo('agent'); }
    setTimeout(() => { if (D.tab === 'chat' && paneNow() === 'agent') fire(); }, 700);
  }
  function tab(id) {
    if (id !== 'chat') leaveChat();
    D.tab = id;
    if (id === 'chat') {
      const c = cards()[index()];
      if (!c || c.key === '+') goTo('+'); else bind(c);
      return;
    }
    WB.goTo(id);
    paint();
  }

  function onClosed(closedKey) {
    if (!closedKey || closedKey === '+') return;
    D.live = D.live.filter(r => r.key !== closedKey);
    delete D.activeState[closedKey];
    if (D.front && D.front.key === closedKey) { D.front = {}; store('wb-phone-front', D.front); }
    const next = cards().find(c => c.key !== '+' && c.key !== closedKey);
    if (next) bind(next); else newChat(WB.project);
    paint(); patchChatsSheet();
  }
  async function endCurrentChat() {
    const closedKey = D.key;
    if (closedKey && closedKey !== '+') {
      const res = await WB.closeAgentSession(closedKey, onClosed, () => D.key && D.key !== '+' ? D.key : closedKey);
      if (!res || res.error) { WB.toast((res && res.error) || 'Could not close chat'); tick(); return; }
      WB.toast('Chat closed');
      return;
    }
    document.querySelector('.agentpane:not(.agent-ghost) .agent-endbtn')?.click();
  }

  function actionMenu() {
    const inChat = D.tab === 'chat' && D.key && D.key !== '+';
    sheet('Chat actions', [
      optRow('plus', 'New chat', '', {'data-phone-act': 'new', onclick: then(() => newChat('workspace'))}),
      inChat ? optRow('end', 'End chat', 'close session', {class: 'phone-opt phone-opt-stop', 'data-phone-act': 'end', onclick: then(() => endCurrentChat())}) : null,
      el('hr'),
      optRow('chat', 'Switch chat', String(Math.max(0, cards().length - 1)), {onclick: then(() => chatList())}),
      optRow('loop', 'Resume a past chat', '', {onclick: then(resume)}),
    ].filter(Boolean), 'phone-list phone-actsheet');
  }

  document.addEventListener('click', e => { if (e.target?.closest?.('.wb-tabs')) setTimeout(paint, 0); });
  function paint() {
    if (!top) return;
    const pane = paneNow();
    if (pane === 'agent') D.tab = 'chat';
    else if (pane && D.tab === 'chat') D.tab = ['swarm', 'runs', 'quota', 'todo'].includes(pane) ? pane : 'other';
    const inChat = D.tab === 'chat';
    top.classList.toggle('phone-tabmode', !inChat);
    root.classList.toggle('phone-chat', inChat);
    if (!D.key && inChat) D.key = expected();
    const cs = cards(), i = index(), c = D.key ? cs[i] || {} : {};
    if (inChat && D.heard && c.key && c.key !== '+' && !c.pending &&
        (D.front.key !== c.key || D.front.title !== named(c))) {
      D.front = {key: c.key, title: named(c)};
      store('wb-phone-front', D.front);
    }
    const meta = WB.panes.find(p => p.id === pane) || {},
      label = ({swarm: 'Agents', runs: 'Runs', quota: 'Usage', todo: 'Todo'})[pane] || meta.name || meta.title || pane || '';
    top.querySelector('.phone-ghost').hidden = !(inChat && ghostly(c));
    top.querySelector('.phone-name').textContent = inChat ? (D.key ? named(c) : 'Chat') : label;
    paintTopStatus();
    const stEl = top.querySelector('.phone-status');
    const stW = stEl && !stEl.hidden ? Math.min(120, Math.ceil(stEl.getBoundingClientRect().width) + 10) : 0;
    const room = Math.floor((top.querySelector('.phone-mid').clientWidth - stW - 11) / 12);
    const [from, to] = dotWindow(i, cs.length, Math.max(3, Math.min(9, room || 9)));
    WB.clear(top.querySelector('.phone-dots')).append(...cs.slice(from, to).map((x, j) => {
      const k = from + j, act = phaseOf(x), run = !!x.running || (act.phase !== 'idle' && act.phase !== 'waiting');
      return el('i', {class: 'phone-dot' + (k === i && D.key ? ' cur' : '') + (x.key === '+' ? ' plus' : '') +
        (unread(x) && k !== i ? ' unread' : '') + (waiting(x) || act.phase === 'waiting' ? ' wait' : '') + (run ? ' run' : '') +
        ((k === from && from > 0) || (k === to - 1 && to < cs.length) ? ' far' : '')});
    }));
    announce();
  }

  function markSeen() {
    if (D.tab !== 'chat' || document.hidden) return;
    const c = D.live.find(r => r.key === D.key);
    if (c && D.seen[c.key] !== said(c)) { D.seen[c.key] = said(c); store('wb-phone-heard', D.seen); }
  }
  function leaveChat() {
    const k = D.key;
    if (!k || k === '+' || D.tab !== 'chat' || document.hidden) return;
    WB.get('/api/agent/live', {ghost: 1}).then(d => {
      const r = d && Array.isArray(d.agents) && d.agents.find(a => a.key === k);
      if (r && (D.seen[k] ?? 0) < said(r)) { D.seen[k] = said(r); store('wb-phone-heard', D.seen); paint(); }
    }).catch(() => {});
  }

  let polling = false;
  async function tick() {
    if (polling || document.hidden || !WB.onPhone()) return;
    polling = true;
    try {
      const d = await WB.get('/api/agent/live', {ghost: 1});
      if (d && Array.isArray(d.agents)) {
        D.heard = true;
        D.live = d.agents.slice().sort((a, b) => (a.created || 0) - (b.created || 0));
        D.live.forEach(r => { if (D.seen[r.key] === undefined || D.seen[r.key] > said(r)) D.seen[r.key] = said(r); });
        if (D.stub && D.live.some(r => r.key === D.stub.key && shown(r))) D.stub = null;
        markSeen();
      }
    } catch (_) {}
    polling = false;
    paint(); patchChatsSheet();
  }

  /* ── swipe between chats (locked out during PTT / composer touch) ── */
  const EDGE = 24, CLAIM = 12, width = () => $('#main').getBoundingClientRect().width || innerWidth;
  function scrollers(t, stop) {
    const out = [];
    for (let n = t; n && n !== stop && n.nodeType === 1; n = n.parentElement) {
      const ox = getComputedStyle(n).overflowX;
      if (n.scrollWidth > n.clientWidth + 1 && (ox === 'auto' || ox === 'scroll'))
        out.push({left: n.scrollLeft, max: n.scrollWidth - n.clientWidth});
    }
    return out;
  }
  function peekBody(n) {
    const x = peek.querySelector('.phone-peek-x'), f = peek.querySelector('.phone-peek-f');
    const tail = n && n.key !== '+' ? WB.LS.json('wb-agent-tail', {})[n.key] : null;
    f.innerHTML = tail && tail.html ? tail.html : '';
    f.hidden = !f.innerHTML; x.hidden = !f.hidden;
    x.textContent = n && n.key !== '+' && f.hidden ? (n.last_text || '') : '';
  }
  function swipe(zone) {
    let g = null;
    zone.addEventListener('pointerdown', e => {
      g = null;
      if (e.pointerType === 'mouse' || !e.isPrimary || D.tab !== 'chat' || D.sheet) return;
      const t = e.target;
      if (e.clientX < EDGE || e.clientX > innerWidth - EDGE) return;
      if (t?.closest?.('textarea, input, select, [contenteditable], .agent-pop, .agent-menu, .agent-composer, .voice-mic')
          || document.querySelector('.agentpane.ptt-rec, .voice-mic.ptt-held')) return;
      const sel = getSelection();
      if (sel && !sel.isCollapsed && String(sel).trim()) return;
      g = {id: e.pointerId, x: e.clientX, y: e.clientY, t: e.timeStamp, state: 'wait', dx: 0, track: [],
           scrollers: zone === top ? [] : scrollers(t, zone)};
    }, true);
    zone.addEventListener('pointermove', e => {
      if (!g || e.pointerId !== g.id || g.state === 'no') return;
      const dx = e.clientX - g.x, dy = e.clientY - g.y;
      if (g.state === 'wait') {
        if (Math.hypot(dx, dy) < CLAIM) return;
        const blocked = g.scrollers.some(s => dx < 0 ? s.left < s.max - 1 : s.left > 1);
        if (Math.abs(dx) <= 2 * Math.abs(dy) || blocked) { g.state = 'no'; return; }
        clearTimeout(settleT);
        g.state = 'drag'; g.dir = dx < 0 ? 1 : -1;
        const n = cards()[index() + g.dir]; g.next = n || null;
        peek.querySelector('.phone-peek-t').textContent = !n ? '' : n.key === '+' ? 'New chat' : (n.project ? n.project + ' · ' : '') + named(n);
        peekBody(n); peek.classList.toggle('from-left', g.dir < 0); peek.hidden = !n; place();
        const body = peek.querySelector('.phone-peek-f');
        if (!body.hidden) body.scrollTop = body.scrollHeight;
        root.classList.add('phone-dragging');
        try { zone.setPointerCapture(e.pointerId); } catch (_) {}
      }
      if (g.state !== 'drag') return;
      e.preventDefault();
      g.dx = g.next && Math.sign(dx) === -g.dir ? dx : dx * .3;
      g.track.push([e.timeStamp, e.clientX]);
      while (g.track.length > 2 && e.timeStamp - g.track[0][0] > 100) g.track.shift();
      move(g.dx, g.dir);
    });
    const end = e => {
      if (!g || e.pointerId !== g.id) return;
      const was = g; g = null;
      if (was.state !== 'drag') return;
      noClick();
      const [t0, x0] = was.track[0] || [was.t, was.x];
      const v = (e.clientX - x0) / Math.max(1, e.timeStamp - t0);
      const go = e.type === 'pointerup' && was.next && Math.sign(was.dx) === -was.dir &&
                 (Math.abs(was.dx) > .25 * width() || (Math.abs(v) > .5 && Math.sign(v) === -was.dir));
      settle(go ? -was.dir * width() : 0, was.dir, () => { if (go) goTo(was.next.key); });
    };
    zone.addEventListener('touchmove', e => { if (g && g.state === 'drag' && e.cancelable) e.preventDefault(); }, {passive: false});
    zone.addEventListener('pointerup', end); zone.addEventListener('pointercancel', end);
  }
  function noClick(ms = 400) {
    const swallow = k => { k.stopPropagation(); k.preventDefault(); };
    window.addEventListener('click', swallow, {capture: true, once: true});
    setTimeout(() => window.removeEventListener('click', swallow, true), ms);
  }
  function move(dx, dir) {
    const m = $('#main');
    if (m) { m.style.transition = 'none'; m.style.transform = `translateX(${dx}px)`; }
    peek.style.transition = 'none'; peek.style.transform = `translateX(${dx + dir * width()}px)`;
  }
  let settleT = 0;
  function settle(to, dir, done) {
    clearTimeout(settleT);
    const ms = 180, ease = `transform ${ms}ms ease-out`, m = $('#main');
    if (m) { m.style.transition = ease; m.style.transform = `translateX(${to}px)`; }
    peek.style.transition = ease; peek.style.transform = `translateX(${to + dir * width()}px)`;
    settleT = setTimeout(() => {
      [m, peek].forEach(n => { if (n) { n.style.transition = 'none'; n.style.transform = ''; } });
      peek.hidden = true; root.classList.remove('phone-dragging'); done();
    }, ms + 10);
  }

  /* ── bottom sheets ── */
  let popping = null, ours = 0;
  function sheet(title, body, cls, opts) {
    const reuse = !!(D.sheet && D.sheet.pushed);
    if (reuse) D.sheet.pushed = false;
    closeSheet(true);
    const grab = el('div', {class: 'phone-grab'}, el('i'));
    const back = opts && opts.back ? el('button', {class: 'phone-back', 'aria-label': 'Back', onclick: () => closeSheet()}, '‹ Back') : null;
    const head = el('div', {class: 'phone-sheet-h'}, back, el('span', {}, title),
      el('button', {class: 'phone-x', 'aria-label': 'Close', onclick: () => closeSheet()}, '✕'));
    const s = el('div', {class: 'phone-sheet ' + (cls || ''), role: 'dialog', 'aria-label': title},
      grab, head, el('div', {class: 'phone-sheet-b'}, body));
    const scrim = el('div', {class: 'phone-scrim', onclick: () => closeSheet()});
    document.body.append(scrim, s);
    D.sheet = {s, scrim, pushed: reuse};
    if (!reuse) try { history.pushState({...(history.state || {}), phoneSheet: 1}, '', location.href); D.sheet.pushed = true; } catch (_) {}
    requestAnimationFrame(() => requestAnimationFrame(() => { s.classList.add('open'); scrim.classList.add('open'); }));
    let y0 = null, dy = 0, t0 = 0;
    [grab, head].forEach(h => {
      h.addEventListener('pointerdown', e => {
        if (e.target?.closest?.('button')) return;
        y0 = e.clientY; dy = 0; t0 = e.timeStamp; s.style.transition = 'none';
        try { h.setPointerCapture(e.pointerId); } catch (_) {}
      });
      h.addEventListener('pointermove', e => { if (y0 !== null) { dy = Math.max(0, e.clientY - y0); s.style.transform = `translateY(${dy}px)`; } });
      const up = e => {
        if (y0 === null) return;
        y0 = null; s.style.transition = '';
        if (dy > 80 || dy / Math.max(1, e.timeStamp - t0) > .5) closeSheet(); else s.style.transform = '';
      };
      h.addEventListener('pointerup', up); h.addEventListener('pointercancel', up);
      h.addEventListener('touchmove', e => { if (y0 !== null && e.cancelable) e.preventDefault(); }, {passive: false});
    });
    return s;
  }
  function closeSheet(now) {
    const o = D.sheet;
    if (!o) return Promise.resolve();
    D.sheet = null;
    o.s.classList.remove('open'); o.scrim.classList.remove('open'); o.s.style.transform = '';
    if (now) { o.s.remove(); o.scrim.remove(); } else setTimeout(() => { o.s.remove(); o.scrim.remove(); }, 200);
    if (!o.pushed || !history.state?.phoneSheet) return Promise.resolve();
    return new Promise(res => {
      popping = res; ours++; history.back();
      setTimeout(() => { if (popping === res) { popping = null; res(); } }, 400);
    });
  }
  window.addEventListener('popstate', () => {
    if (ours) { ours--; const r = popping; popping = null; if (r) r(); return; }
    if (D.sheet) { D.sheet.pushed = false; closeSheet(); }
  });
  window.addEventListener('keydown', e => { if (e.key === 'Escape' && D.sheet) closeSheet(); });
  const then = fn => () => closeSheet().then(fn);

  /* ── activity status & chat list ── */
  function phaseOf(c) {
    if (!c || c.key === '+') return {phase: 'idle', tool: '', since: 0};
    const live = c.key ? D.activeState[c.key] : null;
    if (live && live.activity) return live.activity;
    if (c.activity && typeof c.activity === 'object' && c.activity.phase) return c.activity;
    if (waiting(c)) return {phase: 'waiting', tool: '', since: 0};
    if (c.running) return {phase: 'thinking', tool: '', since: c.elapsed != null ? Math.round((Date.now() / 1000 - Number(c.elapsed)) * 10) / 10 : 0};
    return {phase: 'idle', tool: '', since: 0};
  }
  const elapsedFor = (act, c) => act && act.since && Math.abs(Date.now() / 1000 - act.since) < 86400
    ? Math.max(0, Math.round(Date.now() / 1000 - act.since))
    : (c && c.elapsed != null && Number.isFinite(Number(c.elapsed)) ? Math.max(0, Math.round(Number(c.elapsed))) : 0);
  const phaseLabel = (act, c, cap) => {
    const dt = elapsedFor(act, c), dur = dt >= 2 ? (cap ? ' · ' + dt + 's' : ' ' + (WB.fmt ? WB.fmt.dur(dt) : dt + 's')) : '';
    const p = act.phase;
    if (p === 'waiting' || (!cap && waiting(c))) return cap ? (act.tool ? 'Approve ' + act.tool : 'Needs approval') : 'needs approval';
    if (p === 'stopping') return cap ? 'Stopping…' : 'stopping…';
    if (p === 'starting') return (cap ? 'Starting…' : 'starting…') + dur;
    if (p === 'writing') return cap ? 'Writing…' : 'writing…';
    if (p === 'tool') return (act.tool ? (cap ? 'In ' : 'in ') + act.tool : (cap ? 'Working' : 'working')) + dur;
    if (p === 'thinking' || (!cap && c.running)) return (cap ? 'Thinking' : 'thinking') + dur;
    return '';
  };
  function paintTopStatus() {
    const st = top && top.querySelector('.phone-status');
    if (!st) return;
    const inChat = D.tab === 'chat' && D.key && D.key !== '+';
    const c = inChat ? (D.live.find(r => r.key === D.key) || {key: D.key}) : null;
    const act = c ? phaseOf(c) : {phase: 'idle', tool: '', since: 0};
    const txt = inChat && act.phase !== 'idle' ? phaseLabel(act, c, true) : '';
    st.hidden = !txt;
    if (txt) { st.dataset.phase = act.phase; const t = st.querySelector('.phone-status-txt'); if (t && t.textContent !== txt) t.textContent = txt; }
  }
  function status(c) {
    const s = phaseLabel(phaseOf(c), c, false);
    if (s) return s;
    if (unread(c)) { const n = said(c) - D.seen[c.key]; return n + (n === 1 ? ' new reply' : ' new replies'); }
    return '';
  }
  const dotClass = c => {
    const act = phaseOf(c), run = !!c.running || (act.phase !== 'idle' && act.phase !== 'waiting');
    return 'phone-dot' + (unread(c) ? ' unread' : '') + (waiting(c) || act.phase === 'waiting' ? ' wait' : '') + (run ? ' run' : '');
  };
  const agoOf = c => WB.ago(c.touched || c.created);
  function patchChatsSheet() {
    if (!D.sheet || D.sheet.kind !== 'chats' || !D.sheet.s || !D.sheet.s.isConnected) return;
    const byKey = new Map(D.live.map(r => [r.key, r]));
    D.sheet.s.querySelectorAll('.phone-chatrow[data-chat-key]').forEach(btn => {
      const k = btn.dataset.chatKey;
      const c = byKey.get(k) || (D.activeState[k] ? {key: k, running: D.activeState[k].running, activity: D.activeState[k].activity} : null);
      if (!c) return;
      const dot = btn.querySelector('.phone-dot'), cls = dotClass(c);
      if (dot && dot.className !== cls) dot.className = cls;
      const s = btn.querySelector('.phone-row-s'), txt = status(c) || agoOf(c);
      if (s && s.textContent !== txt) s.textContent = txt;
    });
  }

  const folds = store('wb.phone.workers');
  function fitMenu(menuEl) {
    if (!menuEl || !WB.onPhone()) return;
    const c = document.querySelector('.agentpane:not(.agent-ghost) .agent-composer'), t = document.querySelector('.phone-top');
    if (!c || !t) return;
    menuEl.style.setProperty('--phone-menu-room', Math.max(120, Math.round(c.getBoundingClientRect().top - t.getBoundingClientRect().bottom - 12)) + 'px');
  }
  window.addEventListener('resize', () => {
    if (top) paint();
    document.querySelectorAll('.agentpane .agent-menu, .agentpane .agent-pop').forEach(fitMenu);
  });

  function chatList() {
    const manyProjects = new Set(cards().filter(c => c.key !== '+').map(c => c.project)).size > 1;
    const row = (c, sub) => el('button', {
        class: 'phone-chatrow' + (sub ? ' phone-sub' : '') + (c.key === D.key ? ' cur' : '') + (waiting(c) ? ' asks' : unread(c) ? ' news' : ''),
        'data-chat-key': c.key, 'data-find': ((c.project || '') + ' ' + named(c) + ' ' + (c.last_text || '')).toLowerCase(),
        onclick: then(() => { if (!goTo(c.key)) bind(c); })},
      el('i', {class: dotClass(c)}),
      el('span', {class: 'phone-row-m'},
        el('span', {class: 'phone-row-t'}, manyProjects && c.project && !sub ? el('span', {class: 'phone-row-proj'}, c.project + ' · ') : null, named(c) || 'New chat'),
        c.last_text ? el('span', {class: 'phone-row-p'}, c.last_text) : null),
      el('span', {class: 'phone-row-s'}, status(c) || agoOf(c)));
    const group = (key, ws, label) => {
      if (!ws.length) return [];
      const box = el('div', {class: 'phone-workers', hidden: !folds[key]}, ...ws.map(w => row(w, true)));
      const busy = ws.filter(w => w.running).length, ask = ws.filter(waiting).length;
      const fold = el('button', {class: 'phone-wkrow', 'aria-expanded': String(!!folds[key]), onclick: () => {
          box.hidden = !box.hidden; fold.setAttribute('aria-expanded', String(!box.hidden));
          if (box.hidden) delete folds[key]; else folds[key] = 1; store('wb.phone.workers', folds);
        }},
        el('span', {class: 'phone-row-t'}, label || ws.length + (ws.length === 1 ? ' worker' : ' workers')),
        el('span', {class: 'phone-row-s'}, [busy && busy + ' working', ask && ask + ' need approval'].filter(Boolean).join(' · ')));
      return [fold, box];
    };
    const topRows = cards().filter(c => c.key !== '+' && !child(c));
    const orphans = D.live.filter(r => child(r) && shown(r) && !topRows.some(c => c.key === r.parent));
    const rows = [...topRows.flatMap(c => [row(c), ...group(c.key, workers(c.key))]),
                  ...group('', orphans, orphans.length + (orphans.length === 1 ? ' other worker' : ' other workers'))];
    const filter = rows.length > 8 ? el('input', {class: 'phone-chatfilter', type: 'search', placeholder: 'Find a chat',
      'aria-label': 'Find a chat', autocomplete: 'off', oninput: e => {
        const q = e.target.value.trim().toLowerCase();
        s.querySelectorAll('.phone-chatrow[data-find]').forEach(r => { r.hidden = !!q && !r.dataset.find.includes(q); });
      }}) : null;
    const s = sheet('Chats', [filter, ...rows, el('hr'),
      el('button', {class: 'phone-chatrow phone-act', onclick: then(() => newChat('workspace'))}, '＋ New chat'),
      el('button', {class: 'phone-chatrow phone-act', onclick: then(resume)}, '↺ Resume a past chat')].filter(Boolean), 'phone-list');
    if (D.sheet) D.sheet.kind = 'chats';
    s.querySelector('.phone-chatrow.cur')?.scrollIntoView({block: 'nearest'});
  }

  /* ── navigation drawer (5 essentials + 2 footer actions) ── */
  function navDrawer() {
    const pane = paneNow(), opsTab = pane === 'ops' ? WB.LS.get('wb.ops.tab', 'quota') : '';
    const go = (id, fn) => then(() => { if (fn) fn(); else tab(id); });
    const navRow = (id, label, icon, active, onclick) => optRow(icon, label, undefined, {
      class: 'phone-opt phone-navrow' + (active ? ' cur' : ''), 'data-nav-item': id, onclick,
    });
    const foot = el('div', {class: 'phone-drawer-foot'},
      el('button', {class: 'phone-footbtn', type: 'button', onclick: () => WB.cycleTheme()},
        el('span', {class: 'phone-opt-g', 'aria-hidden': 'true', html: ICON.theme}), el('span', {}, 'Theme')),
      el('button', {class: 'phone-footbtn', type: 'button', onclick: then(() => { location.href = location.pathname + '?desktop=1' + location.hash; })},
        el('span', {class: 'phone-opt-g', 'aria-hidden': 'true', html: ICON.desktop}), el('span', {}, 'Desktop layout')));
    sheet('Workbench', [
      navRow('chats', 'Chats', 'chat', pane === 'agent', go('chat', pane === 'agent' ? () => chatList() : null)),
      navRow('swarm', 'Agents', 'swarm', pane === 'swarm', go('swarm')),
      navRow('runs', 'Runs', 'runs', pane === 'runs', go('runs')),
      navRow('quota', 'Usage', 'usage', pane === 'quota' || opsTab === 'quota', go('quota')),
      navRow('todo', 'Todo', 'todo', pane === 'todo' || opsTab === 'todo', go('todo')),
      el('hr'), foot,
    ], 'phone-list phone-drawer');
  }

  /* ── composer attach, options sheet & decoration ── */
  const composerNow = () => document.querySelector('.agentpane:not(.agent-ghost) .agent-composer');
  const giveFiles = files => composerNow()?.dispatchEvent(new CustomEvent('wb:attach', {bubbles: true, detail: {files: [...files]}}));
  let camInput = null;
  function systemCamera() {
    if (!camInput) {
      camInput = el('input', {type: 'file', accept: 'image/*', capture: 'environment', tabIndex: -1, 'aria-hidden': 'true',
        class: 'phone-caminput', onchange: e => { giveFiles(e.target.files); e.target.value = ''; }});
      document.body.append(camInput);
    }
    camInput.click();
  }
  const room = () => 6 - (composerNow()?.querySelectorAll('.shot:not(.shot-out)').length || 0);
  const camera = () => window.WBcamera ? WBcamera.open({onFile: f => giveFiles([f]), room, fallback: systemCamera}) : systemCamera();
  function attachTiles() {
    const pane = document.querySelector('.agentpane:not(.agent-ghost)');
    const tile = (label, icon, fn, cls) => el('button', {class: 'phone-att' + (cls ? ' ' + cls : ''), type: 'button', onclick: fn},
      el('span', {class: 'phone-att-g', 'aria-hidden': 'true', html: ICON[icon]}), el('span', {}, label));
    return el('div', {class: 'phone-atts'},
      tile('Camera', 'camera', then(camera), 'first'),
      tile('Photos', 'figures', () => { pane?.querySelector('input[type=file]')?.click(); closeSheet(); }));
  }
  const attachMenu = () => sheet('Add an image', attachTiles(), 'phone-list phone-addsheet');
  function optionsSheet() {
    const pane = document.querySelector('.agentpane:not(.agent-ghost)');
    if (!pane) return;
    const q = s => pane.querySelector(s), press = s => then(() => q(s)?.click());
    const txt = s => { const t = (q(s)?.textContent || '').trim(); return t === 'undefined' ? '' : t; };
    const n = +(q('.phone-send')?.dataset.subagents || 0), kills = 'kills ' + n + (n === 1 ? ' subagent' : ' subagents');
    let armT = null;
    const turnLive = () => (D.live.find(r => r.key === D.key) || {}).running || q('.phone-send')?.dataset.stop === '1';
    const stop = !turnLive() ? null : optRow('stop', 'Stop the agent', n ? kills : '', {class: 'phone-opt phone-opt-stop', onclick: () => {
      if (!n) return then(() => q('[aria-label="Interrupt"]')?.click())();
      q('[aria-label="Interrupt"]')?.click(); clearTimeout(armT);
      if (stop.classList.contains('armed') || !+(q('.phone-send')?.dataset.subagents || 0)) return closeSheet();
      stop.classList.add('armed'); stop.querySelector('.phone-opt-l').textContent = 'Tap again to stop';
      armT = setTimeout(() => { stop.classList.remove('armed'); stop.querySelector('.phone-opt-l').textContent = 'Stop the agent'; }, 2800);
    }});
    const inChat = D.key && D.key !== '+';
    sheet('Chat options', [attachTiles(), stop,
      optRow('model', 'Model', txt('.agent-pill-model .full') || txt('.agent-pill-model'), {onclick: press('.agent-pill-model')}),
      optRow('plus', 'New chat', '', {onclick: then(() => newChat('workspace'))}),
      inChat && q('.agent-ctx') ? optRow('loop', 'Compact chat', txt('.agent-ctx'), {onclick: press('.agent-ctx')}) : null,
      inChat ? optRow('end', 'Close chat', 'remove from view', {class: 'phone-opt phone-opt-stop', onclick: then(() => endCurrentChat())}) : null,
    ].filter(Boolean), 'phone-list phone-addsheet');
  }
  function decorate() {
    document.querySelectorAll('.agentpane .agent-composer').forEach(box => {
      const foot = box.querySelector('.agent-foot');
      if (!foot || box.querySelector('.phone-plus')) return;
      foot.lastElementChild?.classList.add('phone-send');
      const ta = box.querySelector('textarea');
      if (ta) { ta.rows = 1; ta.setAttribute('enterkeyhint', 'send'); ta.setAttribute('autocapitalize', 'sentences'); }
      box.prepend(el('button', {class: 'phone-plus', type: 'button', 'aria-label': 'Add images and chat options', html: ICON.plus, onclick: optionsSheet}));
      box.append(el('button', {class: 'phone-pocket', type: 'button', 'aria-label': 'Voice mode', html: ICON.wave, hidden: !window.WBwalk, onclick: () => window.WBwalk?.open()}));
    });
    document.querySelectorAll('.phone-pocket').forEach(b => { b.hidden = !window.WBwalk; });
  }

  /* ── activation & events ── */
  let timer = null, statusTimer = null, mo = null;
  function statusBeat() { if (!document.hidden && WB.onPhone()) { paintTopStatus(); patchChatsSheet(); } }
  function apply() {
    const on = phone.matches && !!$('#shell') && !!window.WB;
    root.classList.toggle('phone-shell', on);
    if (!on) {
      clearInterval(timer); timer = null; clearInterval(statusTimer); statusTimer = null;
      if (mo) { if (mo.t) { cancelAnimationFrame(mo.t); mo.t = null; } mo.disconnect(); }
      if (placeRaf) { cancelAnimationFrame(placeRaf); placeRaf = 0; }
      clearTimeout(settleT); closeSheet(true);
      return;
    }
    build();
    if (!timer) timer = setInterval(tick, 3000);
    if (!statusTimer) statusTimer = setInterval(statusBeat, 1000);
    if (!mo) mo = new MutationObserver(() => {
      if (!mo.t) mo.t = requestAnimationFrame(() => {
        mo.t = null; decorate();
        if (D.key && D.key !== '+' && !D.live.some(r => r.key === D.key)) paint();
      });
    });
    mo.observe($('#main'), {childList: true, subtree: true});
    decorate(); place(); tick();
    if (paneNow() === 'board') WB.goTo('board');
  }
  phone.addEventListener('change', apply);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) tick(); });
  window.addEventListener('wb:agent-bound', e => {
    const k = e.detail && e.detail.key;
    if (!k || !WB.onPhone() || D.key === '+') return;
    D.key = k; D.tab = 'chat'; markSeen(); paint();
    if (D.heard && !D.live.some(r => r.key === k)) setTimeout(tick, 1500);
  });
  window.addEventListener('wb:agent-state', e => {
    const d = e.detail;
    if (!d || !d.key || !WB.onPhone()) return;
    D.activeState[d.key] = {...d, at: Date.now()};
    const row = D.live.find(r => r.key === d.key);
    const runFlipped = row ? !!row.running !== !!d.running : true;
    if (row) {
      row.running = !!d.running;
      if (d.activity) row.activity = d.activity;
      if (typeof d.waiting === 'number') row.waiting = d.waiting;
      if (d.elapsed != null) row.elapsed = d.elapsed;
    }
    if (runFlipped) paint(); else paintTopStatus();
    patchChatsSheet();
  });

  let launch = new URLSearchParams(location.search).get('tab');
  function launched() {
    const id = launch; launch = null;
    const u = new URL(location.href); u.searchParams.delete('tab');
    history.replaceState(history.state, '', u.pathname + u.search + u.hash);
    if (id === 'chat' && paneNow() !== 'agent') { D.tab = 'chat'; WB.goTo('agent'); }
    else if (id === 'reader' || id === 'figures') { D.tab = 'more'; WB.goTo(id); paint(); }
    else if (['swarm', 'runs', 'quota', 'todo'].includes(id)) tab(id);
    else paint();
  }
  window.addEventListener('wb:chrome', () => {
    if (!WB.onPhone()) return;
    if (launch && new URLSearchParams(location.search).get('tab') === launch) return launched();
    launch = null; paint();
  });

  window.WBphone = {
    list: () => cards().map(c => ({key: c.key, project: c.project || null, title: named(c),
                                   running: !!c.running, unread: unread(c), waiting: waiting(c)})),
    current: info, next: () => step(1), prev: () => step(-1), goTo, newChat, offBoard,
    endCurrentChat, onClosed, navDrawer, actionMenu, sheet, closeSheet, attachMenu, camera, fitMenu,
  };
  apply();
})();
