/* Workbench shell — window identity, cross-window bus, HTTP/CSRF, agent session helpers, autoreload & study cues. */
(() => {
  'use strict';

  const S = (window.__WBshell = window.__WBshell || {});
  const {LS, state, el, $, qs} = S;

  /* ── window & tab identity ── */
  const WINID = Math.random().toString(36).slice(2, 8);
  const CHAN = 'workbench';
  const onPhone = () => document.documentElement.classList.contains('phone-shell');

  const WTAB = (() => {
    const ok = v => v && /^[A-Za-z0-9_-]{2,20}$/.test(v) ? v : null;
    let id = null;
    const h = location.hash || '';
    if (/[?&]solo=1(&|$)/.test(h)) return null;
    try { id = ok(new URLSearchParams(location.search).get('wt')); } catch (_) {}
    if (!id) { try { id = ok(sessionStorage.getItem('wb-wtab')); } catch (_) {} }
    if (!id) return null;
    try { sessionStorage.setItem('wb-wtab', id); } catch (_) {}
    try {
      const u = new URL(location.href);
      if (u.searchParams.get('wt') !== id) {
        u.searchParams.set('wt', id);
        history.replaceState(history.state, '', u.pathname + u.search + u.hash);
      }
    } catch (_) {}
    return id;
  })();

  const MIGRATE = (() => {
    if (WTAB) return false;
    let had = false, seen = false;
    try {
      had = !!sessionStorage.getItem('wb-win');
      seen = !!sessionStorage.getItem('wb-wtab-free');
      sessionStorage.setItem('wb-wtab-free', '1');
    } catch (_) {}
    return had && !seen;
  })();

  const WINSLOT = (() => {
    if (WTAB) return WTAB;
    let id = null;
    try { id = sessionStorage.getItem('wb-win'); } catch (_) {}
    if (!id) { try { id = history.state && history.state.wbWindowSlot; } catch (_) {} }
    if (!id) {
      try {
        const m = String(window.name || '').match(/(?:^|;)wb-slot=([A-Za-z0-9_-]+)(?:;|$)/);
        id = m && m[1];
      } catch (_) {}
    }
    const remember = slot => {
      try { sessionStorage.setItem('wb-win', slot); } catch (_) {}
      try { history.replaceState({...history.state, wbWindowSlot: slot}, ''); } catch (_) {}
      try {
        const rest = String(window.name || '').split(';').filter(x => x && !x.startsWith('wb-slot='));
        rest.push('wb-slot=' + slot); window.name = rest.join(';');
      } catch (_) {}
    };
    if (id) { remember(id); return id; }
    let nav = '';
    try { nav = (performance.getEntriesByType('navigation')[0] || {}).type || ''; } catch (_) {}
    const reloaded = nav === 'reload' || nav === 'back_forward';
    let held = 0;
    try { held = Number(localStorage.getItem('wb-win-main') || 0); } catch (_) {}
    id = (reloaded || Date.now() - held > 120000)
      ? 'main'
      : 'w' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
    remember(id);
    return id;
  })();
  if (WINSLOT === 'main') {
    const beat = () => { try { localStorage.setItem('wb-win-main', String(Date.now())); } catch (_) {} };
    beat();
    setInterval(beat, 25000);
    document.addEventListener('visibilitychange', beat);
  }

  function agentKey(project, i) { return 'wb-agent-key:' + WINSLOT + ':' + project + ':' + i; }

  if (WINSLOT === 'main') {
    try {
      for (const k of Object.keys(localStorage)) {
        if (!k.startsWith('wb-agent-key:') || k.split(':').length !== 3) continue;
        const [, project, i] = k.split(':');
        const v = localStorage.getItem(k);
        localStorage.removeItem(k);
        if (v && !localStorage.getItem(agentKey(project, i))) localStorage.setItem(agentKey(project, i), v);
      }
    } catch (_) {}
  }

  /* ── HTTP & CSRF ── */
  const WBH = {'X-Workbench': '1'};
  async function http(path, {params, body, project, quiet, signal, timeout} = {}) {
    const u = path + '?' + qs({project, ...(params || {})});
    let sig = signal, timer = null, ac = null, onAbort = null;
    if (body === undefined && onPhone() && timeout !== 0) {
      const ms = typeof timeout === 'number' && timeout > 0 ? timeout : 8000;
      if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
        const ts = AbortSignal.timeout(ms);
        if (!signal) sig = ts;
        else if (typeof AbortSignal.any === 'function') sig = AbortSignal.any([signal, ts]);
      }
      if (!sig || (signal && sig === signal)) {
        ac = new AbortController();
        sig = ac.signal;
        if (signal) {
          if (signal.aborted) ac.abort();
          else { onAbort = () => ac.abort(); signal.addEventListener('abort', onAbort, {once: true}); }
        }
        timer = setTimeout(() => ac.abort(new DOMException('Timeout', 'TimeoutError')), ms);
      }
    }
    let r;
    try {
      r = body === undefined ? await fetch(u, {headers: WBH, signal: sig})
        : await fetch(u, {method: 'POST',
                          headers: {'Content-Type': 'application/json', ...WBH},
                          body: JSON.stringify(body || {}), signal: sig});
    } catch (e) {
      if (signal && signal.aborted) return new Promise(() => {});
      throw e;
    } finally {
      if (timer) clearTimeout(timer);
      if (onAbort && signal) signal.removeEventListener('abort', onAbort);
    }
    if (r.status === 401) {
      window.dispatchEvent(new Event('wb:auth-required'));
      return {error: 'Phone access expired. Reopen the sign-in link from Ops.'};
    }
    const j = await r.json().catch(() => ({error: 'bad JSON from ' + path}));
    if (signal && signal.aborted) return new Promise(() => {});
    if (j && j.error && !quiet) { S.toast(j.error); console.error(path, j); }
    return j;
  }
  const curProject = () => (S.cellProject && S.activeCell ? S.cellProject(S.activeCell()) : 'workspace');
  const get = (path, params, opts) => http(path, {params, project: curProject(), ...opts});
  const post = (path, body, opts) => http(path, {body: body || {}, project: curProject(), ...opts});

  async function fetchBoot() {
    for (let wait = 1000; ; wait = Math.min(wait * 2, 10000)) {
      try {
        const response = await fetch('/api/boot', {headers: WBH});
        if (response.status === 401) { window.dispatchEvent(new Event('wb:auth-required')); return null; }
        if (response.ok) { const b = await response.json(); if (b && Array.isArray(b.panes)) return b; }
      } catch (_) {}
      await new Promise(go => setTimeout(go, wait));
    }
  }

  /* Minimal CSRF token helper (migrated from retired static/signoff.js) for grantcard.js & question.js. */
  const signoff = (() => {
    const DOWN_MS = 20000, DOWN_STEP_MS = 400, HELD_MS = 300000, PRIME_MS = 10000;
    let held = {token: '', at: 0}, priming = null;
    const hold = token => { if (token) held = {token, at: Date.now()}; return token; };
    async function liveToken() {
      const end = Date.now() + DOWN_MS;
      for (;;) {
        try { return hold((await get('/api/agent/state')).token); } catch (e) {
          if (Date.now() >= end) throw e;
          await new Promise(go => setTimeout(go, DOWN_STEP_MS));
        }
      }
    }
    function prime() {
      if (state.guest) return;
      if (priming || Date.now() - held.at < PRIME_MS) return;
      priming = liveToken().catch(() => '').finally(() => { priming = null; });
    }
    async function withToken(send) {
      const now = held.token && Date.now() - held.at < HELD_MS ? held.token : '';
      let r = await send(now || await liveToken());
      if (r && /did not come from the workbench page/.test(r.error || '')) r = await send(await liveToken());
      return r && /missing X-Workbench/.test(r.error || '') ? {error: 'click again', again: true} : r;
    }
    return {withToken, prime, hold};
  })();

  /* Shared agent session handoff & close helpers (used by desktop headbar & mobile phone.js). */
  function adoptAgent(key, project, extra) {
    LS.put('wb-agent-adopt', {session: key, project, targetSlot: WINSLOT, at: Date.now(), ...(extra || {})});
  }
  function expectedAgentKey(cell, idx) {
    if (!cell || cell.pane !== 'agent') return null;
    if (cell.agentKey) return cell.agentKey;
    const a = LS.json('wb-agent-adopt', null);
    if (a && a.session && Date.now() - Number(a.at || 0) < 20000 && a.project === cell.shown &&
        (!a.targetWindowKey || a.targetWindowKey === state.winKey) &&
        (!a.targetSlot || a.targetSlot === WINSLOT)) return a.session;
    return LS.get(agentKey(cell.shown, cell.uid || idx), null);
  }
  async function closeAgentSession(closedKey, beforeClose, nextKeyFn) {
    const wb = window.WB || {};
    let token = wb._agentToken || '';
    if (!token) {
      try {
        const st = await get('/api/agent/state', {key: closedKey, history: 0});
        if (st && st.token) token = wb._agentToken = st.token;
      } catch (_) {}
    }
    if (beforeClose) beforeClose(closedKey);
    let res = null;
    try { res = await post('/api/agent/close', {key: closedKey, token}); } catch (_) {}
    if (!res || res.error) {
      try {
        const probeKey = (nextKeyFn && nextKeyFn()) || closedKey;
        const st = await get('/api/agent/state', {key: probeKey, history: 0});
        if (st && st.token && st.token !== token) {
          token = wb._agentToken = st.token;
          res = await post('/api/agent/close', {key: closedKey, token});
        }
      } catch (_) {}
    }
    return res;
  }

  /* ── real-cost currency helpers ── */
  const realRate = {now: 0.0371, windows: [], usdPerEur: 1.1216};
  const eurOf = (usd, t) => {
    if (usd === null || usd === undefined || !isFinite(usd)) return null;
    const w = t ? realRate.windows.find(x => x[0] <= t && t < x[1]) : null;
    return usd * (w ? w[2] : realRate.now);
  };
  const eurText = (usd, provider) => provider && provider !== 'anthropic' ? '€0' : S.fmt.eur(eurOf(usd));
  const billEur = usd => (usd == null || !isFinite(usd)) ? null : usd / realRate.usdPerEur;
  const readRate = () => {
    if (!document.hidden && S.PUB) get('/api/realcost/rate').then(r => {
      if (r && r.eur_per_usd) Object.assign(realRate, {now: r.eur_per_usd, windows: r.windows || [], usdPerEur: r.usd_per_eur || realRate.usdPerEur});
    }).catch(() => {});
  };
  setTimeout(readRate, 50);
  setInterval(readRate, 600000);

  /* ── cross-window bus ── */
  const subs = new Map();
  let bc = null;
  try { bc = new BroadcastChannel(CHAN); } catch (_) { bc = null; }

  function send(msg) {
    msg = {...msg, from: WINID};
    if (bc) { try { bc.postMessage(msg); return; } catch (_) {} }
    LS.put('wb-bc', {...msg, _n: Math.random()});
  }
  function deliver(topic, data, remote) {
    const s = subs.get(topic); if (!s) return;
    for (const fn of [...s]) { try { fn(data, {remote: !!remote}); } catch (e) { console.error(e); } }
  }
  function onMessage(m) {
    if (!m || m.from === WINID) return;
    if (m.t === 'theme') S.applyTheme?.(m.v, false);
    else if (m.t === 'wtab') S.tabHeard?.(m);
    else if (m.t === 'bus') { deliver(m.topic, m.data, true); deliver('*', {topic: m.topic, data: m.data}, true); }
    else if (m.t === 'geom') S.rememberWindow?.(m.w);
  }
  if (bc) bc.onmessage = e => onMessage(e.data);
  window.addEventListener('storage', e => {
    if (e.key === 'wb-bc' && e.newValue) { try { onMessage(JSON.parse(e.newValue)); } catch (_) {} }
  });
  const bus = {
    emit(topic, data) { deliver(topic, data, false); deliver('*', {topic, data}, false); send({t: 'bus', topic, data}); },
    on(topic, fn) {
      if (!subs.has(topic)) subs.set(topic, new Set());
      subs.get(topic).add(fn);
      return () => { const s = subs.get(topic); if (s) s.delete(fn); };
    },
  };

  /* ── study correctness cue (rides /api/autoreload stamp) ── */
  let lastCueId = LS.get('wb.study.lastCueId', null), cueAc = null, cueBannerT = 0, cuePulseT = 0;
  function cueAudio(force = false) {
    if (LS.get('wb.study.sound', '1') === '0' && !force) return;
    try {
      const A = window.AudioContext || window.webkitAudioContext;
      if (!A) return;
      if (cueAc && cueAc.state === 'closed') cueAc = null;
      const ac = cueAc || (cueAc = new A());
      if (ac.state === 'suspended') ac.resume().catch(() => {});
      const t0 = ac.currentTime;
      [[1046.5, 0.00, 0.14], [1318.5, 0.07, 0.16], [1567.98, 0.14, 0.22]].forEach(([hz, dt, dur]) => {
        const o = ac.createOscillator(), g = ac.createGain();
        o.type = 'sine'; o.frequency.value = hz;
        g.gain.setValueAtTime(0.0001, t0 + dt);
        g.gain.exponentialRampToValueAtTime(0.045, t0 + dt + 0.015);
        g.gain.exponentialRampToValueAtTime(0.0001, t0 + dt + dur);
        o.connect(g).connect(ac.destination);
        o.start(t0 + dt); o.stop(t0 + dt + dur + 0.02);
      });
    } catch (_) {}
  }
  function cueVisual(cue) {
    let banner = $('#study-cue-banner');
    if (!banner) { banner = el('div', {id: 'study-cue-banner', class: 'study-cue-banner'}); document.body.append(banner); }
    const label = cue.grade === 'easy' ? '✦ Mastered' : '✓ Correct';
    const target = typeof cue.target === 'string' && cue.target ? ' · ' + cue.target.slice(0, 48) : '';
    banner.textContent = label + target;
    clearTimeout(cueBannerT);
    banner.classList.remove('cue-active'); void banner.offsetWidth; banner.classList.add('cue-active');
    cueBannerT = setTimeout(() => { if (banner) banner.classList.remove('cue-active'); }, 2200);
    const activeView = $('.board-view, .agentpane, .wb-cell[data-active="true"]');
    if (activeView) {
      clearTimeout(cuePulseT);
      activeView.classList.remove('cue-pulse'); void activeView.offsetWidth; activeView.classList.add('cue-pulse');
      cuePulseT = setTimeout(() => { if (activeView) activeView.classList.remove('cue-pulse'); }, 1400);
    }
  }
  function handleCue(cue) {
    if (!cue || !cue.id || cue.id === lastCueId) return;
    const age = Number.isFinite(cue.ts) ? Date.now() / 1000 - cue.ts : Infinity;
    lastCueId = cue.id;
    LS.set('wb.study.lastCueId', cue.id);
    if (age > 15) return;
    cueAudio(); cueVisual(cue); bus.emit('study:cue', cue);
  }
  async function pollCue() {
    if (state.routes && !state.routes.has('/api/rehearse/cue')) return;   // no panes/rehearse.py in this build (/api/boot routes, WB.hasRoute)
    try { const res = await get('/api/rehearse/cue'); if (res && res.cue) handleCue(res.cue); } catch (_) {}
  }
  let cueStamp = null;
  window.addEventListener('wb:autoreload', e => {
    const s = e.detail && e.detail.cue;
    if (!s || s === cueStamp || document.visibilityState === 'hidden') return;
    cueStamp = s; pollCue();
  });

  /* ── pane module loading & autoreload hot-swap ── */
  const early = {};
  const seen = {};
  async function pullSrc(file) {
    const k = seen[file], h = k ? {'If-None-Match': k.tag} : {};
    const r = await fetch(`/static/panes/${file}.js`, {cache: 'no-cache', headers: h});
    if (r.status === 304 && k) return k.text;
    if (!r.ok) return null;
    const text = await r.text(), tag = r.headers.get('ETag');
    if (tag) seen[file] = {tag, text}; else delete seen[file];
    return text;
  }
  function prefetch(file) {
    early[file] = {at: Date.now(), text: pullSrc(file).catch(() => null)};
    return early[file].text;
  }
  async function freshSrc(id) {
    const p = state.panes.find(x => x.id === id);
    if (!p) return false;
    const file = p.module || p.id, e = early[file];
    try {
      let t = e && Date.now() - e.at < 10000 ? await e.text : null;
      if (t == null) t = await pullSrc(file);
      if (t == null || t === state.src[id]) return false;
      state.src[id] = t;
      return true;
    } catch (_) { return false; }
  }
  const KEEP_MOUNTED = new Set(['agent', 'reader']);
  let codeCheck = false;
  async function staleCheck() {
    if (codeCheck || document.hidden || !state.booted || onPhone()) return;
    codeCheck = true;
    try {
      for (const id of new Set(state.cells.map(c => c.pane))) {
        if (!(await freshSrc(id)) || KEEP_MOUNTED.has(id)) continue;
        state.cells.filter(c => c.pane === id).forEach(c => {
          const a = document.activeElement;
          if (a && c.box.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return;
          S.mountCell(c);
        });
      }
    } finally { codeCheck = false; }
  }

  const LIVE = {rev: '', assets: null, data: null, busy: false, held: new Set(), input: 0, press: 0};
  ['keydown', 'input'].forEach(t => document.addEventListener(t, () => { LIVE.input = Date.now(); }, true));
  document.addEventListener('pointerdown', () => { LIVE.press = Date.now(); }, true);
  const typing = box => {
    const a = document.activeElement;
    return !!(a && (!box || box.contains(a)) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)
              && Date.now() - LIVE.input < 4000);
  };
  const dictating = () => !!(window.WBptt && WBptt.dictating);
  const assetPane = rel => (/^panes\/agent\/[^/]+\.js$/.test(rel) ? 'agent'
    : ((/^panes\/([^/]+)\.js$/.exec(rel) || [])[1] || null));
  const looking = () => !document.hidden && document.hasFocus();
  const shellAsset = k => k === 'index.html' || [...document.scripts].some(s => {
    try { return !!(s.src && new URL(s.src, location.href).pathname === '/static/' + k); } catch (_) { return false; }
  });

  const DRAFTS_KEY = 'wb.live.drafts';
  const textBoxes = root => [...root.querySelectorAll(
    'textarea, input:not([type]), input[type=text], input[type=search], input[type=url], input[type=email], input[type=number]')];
  const boxSigs = root => {
    const n = {};
    return textBoxes(root).map(b => {
      const k = [b.tagName, b.type, b.name, b.placeholder, b.getAttribute('aria-label')].join('|');
      n[k] = (n[k] || 0) + 1;
      return [k + '#' + n[k], b];
    });
  };
  const drafts = v => {
    if (v !== undefined) { try { sessionStorage.setItem(DRAFTS_KEY, JSON.stringify(v)); } catch (_) {} return; }
    try { return JSON.parse(sessionStorage.getItem(DRAFTS_KEY) || '{}'); } catch (_) { return {}; }
  };
  function noteDrafts(cell) {
    const a = document.activeElement;
    const rows = boxSigs(cell.view).filter(([, b]) => b.value || b === a).map(([sig, b]) => ({
      sig, value: b.value, focus: b === a,
      start: b === a ? b.selectionStart : null, end: b === a ? b.selectionEnd : null}));
    const all = drafts();
    if (rows.length) all[cell.uid] = {at: Date.now(), rows}; else delete all[cell.uid];
    drafts(all);
  }
  function giveDrafts(cell) {
    const all = drafts(), mine = all[cell.uid];
    if (!mine) return;
    delete all[cell.uid]; drafts(all);
    if (Date.now() - mine.at > 60000) return;
    const t0 = Date.now(), tok = cell.mountTok, want = mine.rows.find(r => r.focus);
    let left = mine.rows;
    const step = () => {
      if (cell.mountTok !== tok || LIVE.input > t0 || LIVE.press > t0) return;
      const here = new Map(boxSigs(cell.view));
      left = left.filter(r => {
        const b = here.get(r.sig);
        if (!b) return true;
        if (!b.value && r.value) {
          b.value = r.value;
          const was = LIVE.input;
          b.dispatchEvent(new Event('input', {bubbles: true}));
          LIVE.input = was;
        }
        return false;
      });
      const b = want && here.get(want.sig);
      if (b && document.activeElement !== b) {
        b.focus({preventScroll: true});
        try { if (want.start != null) b.setSelectionRange(want.start, want.end); } catch (_) {}
      }
      if ((left.length || (want && Date.now() - t0 < 800)) && Date.now() - t0 < 5000) setTimeout(step, 100);
    };
    step();
  }
  function liveNote(n) {
    let box = document.querySelector('.wb-live-note');
    const gone = LS.get('wb-live-dismissed', '');
    if (!n || n.id === gone) { if (box) box.remove(); return; }
    if (box && box.dataset.id === n.id) return;
    if (box) box.remove();
    const held = (n.waits || []).filter(f => f !== n.file);
    box = el('div', {class: 'wb-live-note', role: 'status', 'data-id': n.id,
                     title: (n.error || '') + (held.length ? '\nalso waiting: ' + held.join(', ') : '')},
      el('span', {class: 'wb-live-dot'}),
      el('b', {}, (n.daemon ? n.daemon + ': ' : '') + (n.kind === 'restart' ? 'Restart failed' : n.kind === 'loop' ? 'Restart loop' : 'Not applied')),
      el('code', {}, (n.file || '') + (n.line ? ':' + n.line : '')),
      held.length ? el('span', {class: 'wb-live-waits'}, '+ ' + held.map(f => f.split('/').pop()).join(', ') + ' wait') : null,
      el('span', {class: 'wb-live-err'}, n.error || ''),
      el('button', {class: 'wb-live-x', title: 'Dismiss', 'aria-label': 'Dismiss', onclick: () => {
        LS.set('wb-live-dismissed', n.id);
        box.remove();
      }}, '×'));
    document.body.append(box);
  }
  function liveApply() {
    const held = [...LIVE.held];
    held.filter(k => !k.endsWith('.css') && !assetPane(k) && !shellAsset(k)).forEach(k => LIVE.held.delete(k));
    if (held.some(k => !k.endsWith('.css') && !assetPane(k) && shellAsset(k))) {
      if (typing() || dictating()) return;
      state.cells.forEach(c => { noteDrafts(c); S.unmountCell(c); });
      S.saveLayout();
      location.reload();
      return;
    }
    held.filter(k => k.endsWith('.css')).forEach(k => {
      document.querySelectorAll('link[rel="stylesheet"]').forEach(l => {
        try {
          if (l.href && new URL(l.href, location.href).pathname === '/static/' + k)
            l.href = '/static/' + k + '?v=' + encodeURIComponent(LIVE.assets[k] || Date.now());
        } catch (_) {}
      });
      LIVE.held.delete(k);
    });
    new Set(held.map(assetPane).filter(Boolean)).forEach(async id => {
      const cells = state.cells.filter(c => c.pane === id || c.view.querySelector(`[data-subpane="${id}"]`));
      if (cells.some(c => typing(c.box)) || dictating()) return;
      if (id === 'agent' && cells.length && looking()) return;
      held.filter(k => assetPane(k) === id).forEach(k => LIVE.held.delete(k));
      await freshSrc(id);
      state.cells.forEach(c => { if (c.parked && c.parked.pane === id) S.dropParked(c); });
      cells.filter(c => state.cells.includes(c)).forEach(c => { noteDrafts(c); S.mountCell(c); });
    });
  }
  async function liveCheck() {
    if (LIVE.busy || !state.booted) return;
    LIVE.busy = true;
    try {
      const sig = onPhone() && typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function'
        ? AbortSignal.timeout(8000) : undefined;
      const r = await fetch('/api/autoreload?rev=' + encodeURIComponent(LIVE.rev),
                            {headers: WBH, cache: 'no-store', signal: sig});
      if (!r.ok) return;
      const d = await r.json();
      LIVE.data = d;
      window.dispatchEvent(new CustomEvent('wb:autoreload', {detail: d}));
      liveNote(d.notice);
      if (d.on && d.assets) {
        const was = LIVE.assets;
        LIVE.assets = d.assets; LIVE.rev = d.rev;
        if (was) Object.keys({...was, ...d.assets}).forEach(k => {
          if (was[k] !== d.assets[k]) LIVE.held.add(k);
        });
      }
      if (LIVE.held.size) liveApply();
    } catch (_) {} finally { LIVE.busy = false; }
  }

  /* ── stall recorder & stray file-drop swallow ── */
  (() => {
    const KEY = 'wb-stalls', EVERY = 1000, LATE = 900;
    let last = performance.now(), wasHidden = document.hidden;
    document.addEventListener('visibilitychange', () => { if (document.hidden) wasHidden = true; });
    setInterval(() => {
      const now = performance.now(), late = now - last - EVERY;
      last = now;
      const skip = wasHidden || document.hidden;
      wasHidden = document.hidden;
      if (skip || late < LATE) return;
      const log = LS.json(KEY, []);
      const cell = state.cells[state.active] || {};
      log.push({at: new Date().toISOString(), stalled: Math.round(late),
                pane: cell.pane || '', project: S.cellProject(cell),
                nodes: document.getElementsByTagName('*').length,
                mem: (performance.memory || {}).usedJSHeapSize || null});
      LS.put(KEY, log.slice(-40));
      console.warn('[workbench] main thread stalled ' + Math.round(late) + 'ms on pane ' + (cell.pane || '?'));
    }, EVERY);
  })();

  ['dragover', 'drop'].forEach(k => window.addEventListener(k, e => {
    if (e.defaultPrevented || !e.dataTransfer) return;
    const t = e.dataTransfer.types;
    if (!t || !(t.includes ? t.includes('Files') : [].includes.call(t, 'Files'))) return;
    e.preventDefault();
    try { e.dataTransfer.dropEffect = 'none'; } catch (_) {}
  }));

  Object.assign(S, {
    WINID, CHAN, WTAB, MIGRATE, WINSLOT, agentKey, onPhone,
    WBH, http, get, post, fetchBoot, signoff,
    adoptAgent, expectedAgentKey, closeAgentSession,
    eurOf, eurText, billEur, readRate,
    send, deliver, bus,
    cueAudio, cueVisual, handleCue, pollCue,
    pullSrc, prefetch, freshSrc, staleCheck,
    LIVE, noteDrafts, giveDrafts, liveCheck, liveApply, liveNote,
  });
})();
