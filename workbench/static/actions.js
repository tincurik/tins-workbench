/* The action log's browser half (workbench/actionlog.py, tools/actions.py): every click, key, send, cancel, focus, scroll and pane change, one row each, in order, tied to the requests it caused, with its timings
 * ("detailed logging of everything"; "like my actions with timings etc etc like super detailed"). Loaded first in the shell, and put by the server into any other page opened at the top of a tab,
 * except the vault's. It needs no WB.
 *
 * A row goes on a queue kept in localStorage until the server has answered for it, so a send that fails because the network or the server is down still reaches the log once they are back, with the
 * time of the click. A tab that died leaves its queue; the next tab to load sends it. Nothing here waits on anything: a listener only pushes a row; a failed write or post costs a row, never a click.
 *
 * TIMINGS. Every row has `ct` (the clock, ms) and `up` (ms since this page opened, to 0.1). An input adds `input_ms`, the event to its handler. `effect` says what an action caused: `paint_ms`, `first_req_ms`,
 * `answered_ms`. `fetch` is every request the page made, from the browser's own resource timing. `page-load`, `pane-drawn`, `longtask` and `slow-event` are load and render times. The browser measures all of
 * these anyway; reading them costs a few property reads.
 *
 * NEVER RECORDED. What is typed: `typing` says the field, how many edits, how long it took and how long the text got, no key and no word. A password or one-time-code field gives no row at all, not even its
 * length or a focus. A message's words go in only at Send, as the transcript has them. A key is named only outside a text box, or when it is Enter, Escape or a combination with Ctrl, Alt or Meta. An attached
 * image is a count. A request's row has its path, never its query.
 */
(() => {
  'use strict';
  if (window.WBact || self !== top) return;       // a sandboxed report frame has no storage; its comments arrive through its shell's fetches

  const FLUSH_MS = 1500, LAZY_MS = 10000, FLUSH_WAIT_MS = 15000, BATCH = 100, BATCH_BYTES = 60000, KEEP = 2000, TIMING_KEEP = 500, FRESH_MS = 1500, POLL_MS = 1000, SHOWN_MAX_S = 300, ORPHAN_MS = 60000;
  const EFFECT_MAX_MS = 60000, SLOW_EVENT_MS = 100, HIS_SCROLL_MS = 600, SCROLL_MAX_MS = 5000, LOAD_SETTLE_MS = 2500;
  const PREFIX = 'wb.actions.q.';
  const FLUSH_PATH = '/api/actions/flush';
  const realFetch = window.fetch.bind(window);
  const rand = () => Math.random().toString(36).slice(2, 10);
  const TAB = rand() + rand();
  const QKEY = PREFIX + TAB;
  const DEV = /Android|iPhone|iPad|Mobile/i.test(navigator.userAgent) ? 'phone' : 'desktop';
  const SECRET_Q = /([?&](?:t|token|csrf|secret|password|passwd|pwd|auth|authorization|cookie|api_?key|apikey|code|otp|value|session_?token)=)[^&#\s"']*/gi;
  const cleanText = s => String(s || '').replace(SECRET_Q, '$1[redacted]');
  const cleanUrl = () => (location.pathname + (location.hash ? location.hash.slice(0, 80) : '')).slice(0, 200);
  const PAGE = location.pathname === '/' ? 'shell' : cleanText(location.pathname + (location.search.match(/[?&](rel|path|name)=[^&]*/) || [''])[0]);
  const tenth = ms => Math.round(ms * 10) / 10;
  const up = () => tenth(performance.now());
  let n = 0, queue = [], busy = false, timer = null, due = 0, retry = 2000, lastAid = null, lastAt = 0;

  /* What survives a dead tab: his acts and a message's hops. A timing row a poll makes all day stays in memory, or a tab with no server would fill localStorage, which the whole Workbench shares. */
  const timingRows = new WeakSet();
  const save = () => { try { localStorage.setItem(QKEY, JSON.stringify({at: Date.now(), rows: queue.filter(r => !timingRows.has(r))})); } catch (_) {} };
  let saveT = null;
  const saveSoon = () => { if (!saveT) saveT = setTimeout(() => { saveT = null; save(); }, 250); };
  let shed = 0;

  /* `how`: true goes now and is saved first; 'lazy' waits for the next flush and at most LAZY_MS (a row about timing); else within FLUSH_MS. */
  function push(ev, fields, how) {
    if (how === 'lazy' && queue.length >= TIMING_KEEP) { shed++; return null; }     // the server has not answered for a while: the `shed` row says how many went
    const row = {ev, id: TAB.slice(0, 8) + '.' + (++n), ct: Date.now(), up: up(), ...fields};
    queue.push(row);
    if (queue.length > KEEP) queue.splice(0, queue.length - KEEP);
    if (how === true) { save(); flush(); } else if (how === 'lazy') { timingRows.add(row); schedule(LAZY_MS); } else { saveSoon(); schedule(FLUSH_MS); }
    return row;
  }
  /* The earliest row sets the time: a click after a lazy row must not wait for it. */
  function schedule(ms) {
    const at = Date.now() + ms;
    if (timer && due <= at) return;
    clearTimeout(timer);
    due = at;
    timer = setTimeout(() => { timer = null; flush(); }, ms);
  }

  function batch() {
    const out = [];
    let bytes = 0;
    for (const r of queue) {
      bytes += JSON.stringify(r).length;
      if (out.length && (bytes > BATCH_BYTES || out.length >= BATCH)) break;
      out.push(r);
    }
    return out;
  }
  const payload = rows => JSON.stringify({rows, now: Date.now(), win: TAB.slice(0, 8), dev: DEV, page: PAGE});
  const HEADERS = {'Content-Type': 'application/json', 'X-Workbench': '1'};

  async function flush() {
    if (busy || !queue.length) return;
    busy = true;
    const rows = batch();
    let ok = false;
    try {
      const r = await realFetch(FLUSH_PATH, {method: 'POST', headers: HEADERS, credentials: 'same-origin', body: payload(rows), signal: AbortSignal.timeout(FLUSH_WAIT_MS)});
      ok = r.ok;
    } catch (_) {}
    busy = false;
    if (ok) {
      const sent = new Set(rows);
      queue = queue.filter(r => !sent.has(r));
      save();
      retry = 2000;
      if (shed) { const rows = shed; shed = 0; push('shed', {rows}); }
      if (queue.length) schedule(50);
    } else {
      retry = Math.min(retry * 2, 30000);
      schedule(retry);
    }
  }

  /* A tab that closed or died before its rows went out: its queue stays, unchanged for a minute, and this tab takes it over. The server skips an id it has seen. */
  function adopt() {
    try {
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (!k || !k.startsWith(PREFIX) || k === QKEY) continue;
        let got;
        try { got = JSON.parse(localStorage.getItem(k) || '{}'); }
        catch (_) { localStorage.removeItem(k); continue; }       // a corrupt orphan: drop it, scan on
        if (!got || !got.rows || !got.rows.length) { localStorage.removeItem(k); continue; }
        if (Date.now() - (got.at || 0) < ORPHAN_MS) continue;
        queue = got.rows.concat(queue);
        localStorage.removeItem(k);
      }
      if (queue.length) { save(); schedule(200); }
    } catch (_) {}
  }

  /* ── where it happened ─────────────────────────────────────────────── */
  function diag() { try { return window.WB && WB.diag ? WB.diag() : null; } catch (_) { return null; } }
  function place(node) {
    const out = {};
    const box = node && node.closest && node.closest('.wbcell');
    const d = diag();
    if (box && d) {
      const c = (d.cells || [])[Number(box.dataset.cell)];
      if (c) { out.pane = c.pane; out.project = c.shown || undefined; out.key = c.agentKey || undefined; }
    } else if (node && node.closest && node.closest('header, .askbar, .phone-top')) out.pane = '_shell';
    if (out.pane) {
      try { const t = localStorage.getItem('wb.' + out.pane + '.tab'); if (t && t !== out.pane) out.tab = t; } catch (_) {}
    }
    return out;
  }
  const secret = el => !!el && el.matches && el.matches('input[type=password], input[autocomplete=one-time-code], input[autocomplete^=cc-], input[data-t]');
  const isText = el => !!el && el.matches && el.matches('input:not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit]), textarea, [contenteditable=""], [contenteditable=true]');
  const CONTROL = 'button, a, [role=button], [role=tab], [role=menuitem], select, input, textarea, summary, label, [data-wb], [tabindex]';

  function target(e) {
    let t = e.target;
    if (t && t.nodeType !== 1) t = t.parentElement;
    for (let hops = 0, x = t; x && hops < 8; hops++, x = x.parentElement) {
      if ((x.matches && x.matches(CONTROL)) || (x.style && x.style.cursor === 'pointer')) return {el: x, control: true};
    }
    return {el: t, control: false};
  }
  function name(el) {
    if (!el || !el.getAttribute) return null;
    const out = {tag: el.tagName.toLowerCase()};
    const by = (el.dataset && el.dataset.wb) || el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder');
    // the words on a control, never a field's content (.textContent of an input is empty; a textarea's is its default)
    const words = by || (isText(el) ? '' : (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80));
    if (words) out.label = words;
    if (el.id) out.dom = el.id;
    else if (typeof el.className === 'string' && el.className) out.dom = el.className.split(/\s+/).slice(0, 2).join('.');
    if (el.href && el.tagName === 'A') { try { const u = new URL(el.href); u.searchParams.delete('t'); u.searchParams.delete('token'); out.href = cleanText(u.origin === location.origin ? u.pathname + u.search : u.href); } catch (_) {} }
    return out;
  }

  /* After the browser has painted what the handlers did: the next frame, then the task after it. A hidden tab paints nothing, so this never calls back there. */
  function afterPaint(fn) {
    if (document.visibilityState !== 'visible') return;
    requestAnimationFrame(() => {
      const c = new MessageChannel();
      c.port1.onmessage = () => { c.port1.close(); c.port2.close(); fn(); };
      c.port2.postMessage(0);
    });
  }

  /* ── what an action caused, and how long it took: a row once its requests have answered ── */
  const watching = new Map();
  function watch(aid, of, t0) {
    const w = {aid, of, t0, at: performance.now(), reqs: 0, open: 0, failed: 0, first: null, answered: null, paint: null, codes: []};
    watching.set(aid, w);
    afterPaint(() => { w.paint = tenth(performance.now() - t0); });
    setTimeout(() => settle(w), FRESH_MS + 200);    // a request it causes starts within FRESH_MS (see the fetch wrapper)
  }
  function settle(w) {
    if (w.open > 0 && performance.now() - w.at < EFFECT_MAX_MS) { setTimeout(() => settle(w), 500); return; }
    watching.delete(w.aid);
    push('effect', {aid: w.aid, of: w.of, paint_ms: w.paint === null ? undefined : w.paint, reqs: w.reqs || undefined, first_req_ms: w.first === null ? undefined : w.first,
                    answered_ms: w.answered === null ? undefined : w.answered, failed: w.failed || undefined, open: w.open || undefined, codes: w.codes.length ? w.codes.slice(0, 8) : undefined}, 'lazy');
  }

  /* ── what he does ──────────────────────────────────────────────────── */
  function action(ev, node, fields, e) {
    const aid = 'a-' + rand();
    lastAid = aid; lastAt = Date.now();
    const t0 = e && e.timeStamp ? e.timeStamp : performance.now();
    push(ev, {aid, input_ms: e && e.timeStamp ? tenth(performance.now() - e.timeStamp) : undefined, ...place(node), ...fields});
    watch(aid, ev, t0);
    return aid;
  }

  function wire() {
    const on = (t, f, opt) => document.addEventListener(t, f, {capture: true, passive: true, ...opt});
    const click = kind => e => {
      const {el, control} = target(e);
      const f = (control && name(el)) || {tag: el && el.tagName ? el.tagName.toLowerCase() : '?', plain: true};
      if (e.button) f.button = e.button;
      if (e.isTrusted === false) f.synthetic = true;
      if (typeof e.clientX === 'number') { f.x = Math.round(e.clientX); f.y = Math.round(e.clientY); }
      if (e.detail > 1) f.taps = e.detail;
      if (el && el.matches && el.matches('input[type=checkbox], input[type=radio]')) f.checked = !!el.checked;
      action(kind, el, f, e);
    };
    on('click', click('click')); on('auxclick', click('click'));
    on('contextmenu', click('contextmenu')); on('dblclick', click('dblclick'));

    let lastInput = -1e9;
    on('keydown', e => {
      if (!e.key || e.repeat || ['Shift', 'Control', 'Alt', 'Meta'].includes(e.key)) return;
      const t = e.target;
      if (secret(t)) return;
      lastInput = performance.now();
      const combo = e.ctrlKey || e.altKey || e.metaKey;
      if (isText(t) && !combo && e.key !== 'Enter' && e.key !== 'Escape') return;   // what he types is not a row; see `typing`
      const key = (e.ctrlKey ? 'Ctrl+' : '') + (e.altKey ? 'Alt+' : '') + (e.metaKey ? 'Meta+' : '') + (e.shiftKey && (combo || e.key.length > 1) ? 'Shift+' : '') + (e.key.length === 1 && !combo ? 'char' : e.key);
      action('key', t, {keyname: key, ...(t && t.tagName ? {tag: t.tagName.toLowerCase()} : {})}, e);
    });

    /* One row per burst of typing in one field, timed from its first key: which field, how many edits and deletions, how long it took, how long the text got. */
    const typing = new Map();
    const endTyping = el => {
      const b = typing.get(el);
      if (!b) return;
      typing.delete(el);
      clearTimeout(b.t);
      let len;
      try { len = el.value !== undefined ? el.value.length : (el.textContent || '').length; } catch (_) {}
      push('typing', {...place(el), ...name(el), edits: b.n, dels: b.dels || undefined, pastes: b.pastes || undefined, len, began: b.at, ct: b.at, up: b.up, ms: Date.now() - b.at, longest_gap_ms: b.gap});
    };
    on('input', e => {
      const el = e.target;
      if (!isText(el) || secret(el)) return;
      const now = Date.now();
      const b = typing.get(el) || {n: 0, dels: 0, pastes: 0, at: now, up: up(), last: now, gap: 0};
      b.n++;
      if (String(e.inputType || '').startsWith('delete')) b.dels++;
      if (e.inputType === 'insertFromPaste') b.pastes++;
      b.gap = Math.max(b.gap, now - b.last);
      b.last = now;
      clearTimeout(b.t);
      b.t = setTimeout(() => endTyping(el), 2000);
      typing.set(el, b);
    });
    /* Which field has the cursor, and for how long. */
    let held = null;
    on('focusin', e => {
      const el = e.target;
      if (secret(el) || !el || !el.getAttribute) return;
      held = {el, at: Date.now()};
      push('focus', {...place(el), ...name(el)});
    });
    on('focusout', e => {
      if (typing.has(e.target)) endTyping(e.target);
      if (!held || held.el !== e.target) return;
      push('blur', {...place(e.target), ...name(e.target), ms: Date.now() - held.at});
      held = null;
    });
    on('change', e => {
      const el = e.target;
      if (!el || isText(el) || secret(el)) return;
      const f = name(el) || {};
      if (el.tagName === 'SELECT') { const o = el.selectedOptions && el.selectedOptions[0]; f.choice = o ? (o.label || o.text || '').slice(0, 60) : ''; }
      else if (el.type === 'file') f.files = el.files ? el.files.length : 0;
      else if ('checked' in el) f.checked = !!el.checked;
      action('change', el, f, e);
    });
    on('submit', e => action('submit', e.target, name(e.target) || {}, e));
    on('paste', e => {
      if (secret(e.target)) return;
      const d = e.clipboardData;
      action('paste', e.target, {files: d && d.files ? d.files.length : 0, chars: d ? (d.getData('text') || '').length : 0}, e);
    });
    on('copy', e => { if (!secret(e.target)) action('copy', e.target, {}, e); });
    on('cut', e => { if (!secret(e.target)) action('cut', e.target, {}, e); });
    on('drop', e => action('drop', e.target, {files: e.dataTransfer && e.dataTransfer.files ? e.dataTransfer.files.length : 0}, e));

    /* One row per scroll: where, how far, how long, how many steps, how far down it ended. `his` when a wheel, a finger or a key moved it, not a chat that follows its stream. */
    on('wheel', () => { lastInput = performance.now(); });
    on('touchmove', () => { lastInput = performance.now(); });
    let scroller = null;
    on('scroll', e => {
      const el = e.target === document ? document.documentElement : e.target;
      if (!scroller || scroller.el !== el) {
        if (scroller) endScroll();
        scroller = {el, from: el.scrollTop || 0, at: Date.now(), up: up(), n: 0, his: false};
      }
      scroller.n++;
      if (performance.now() - lastInput < HIS_SCROLL_MS) scroller.his = true;
      clearTimeout(scroller.t);
      if (Date.now() - scroller.at > SCROLL_MAX_MS) endScroll();
      else scroller.t = setTimeout(endScroll, 800);
    });
    function endScroll() {
      if (!scroller) return;
      const s = scroller;
      scroller = null;
      clearTimeout(s.t);
      const by = Math.round((s.el.scrollTop || 0) - s.from);
      if (by) push('scroll', {...place(s.el.nodeType === 1 ? s.el : document.body), by, steps: s.n, ms: Date.now() - s.at, top: Math.round(s.el.scrollTop || 0), height: s.el.scrollHeight, his: s.his || undefined, ct: s.at, up: s.up});
    }
    let touch = null;
    on('touchstart', e => { const t = e.touches[0]; touch = t && e.touches.length === 1 ? {x: t.clientX, y: t.clientY, at: Date.now(), el: e.target} : null; });
    on('touchend', e => {
      const t = e.changedTouches[0];
      if (!touch || !t) return;
      const dx = t.clientX - touch.x, dy = t.clientY - touch.y;
      if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.5) action('swipe', touch.el, {dir: dx > 0 ? 'right' : 'left', ms: Date.now() - touch.at}, e);
      touch = null;
    });

    let hiddenAt = document.visibilityState === 'hidden' ? Date.now() : 0, blurAt = 0;
    document.addEventListener('visibilitychange', () => {
      const hidden = document.visibilityState === 'hidden';
      push(hidden ? 'tab-hidden' : 'tab-shown', hidden ? {} : {hidden_ms: hiddenAt ? Date.now() - hiddenAt : undefined});
      hiddenAt = hidden ? Date.now() : 0;
      if (hidden) { save(); flush(); } else { adopt(); flush(); }
    });
    window.addEventListener('focus', () => { push('window-focus', {away_ms: blurAt ? Date.now() - blurAt : undefined}); blurAt = 0; });
    window.addEventListener('blur', () => { blurAt = Date.now(); push('window-blur', {inframe: document.activeElement && document.activeElement.tagName === 'IFRAME' ? true : undefined}); });
    window.addEventListener('online', () => { push('online', {}); retry = 2000; flush(); });
    window.addEventListener('offline', () => push('offline', {}));
    window.addEventListener('hashchange', () => push('nav', {hash: location.hash.slice(0, 120)}));
    window.addEventListener('popstate', () => push('nav', {hash: location.hash.slice(0, 120), how: 'back'}));
    let sizeT = null;
    window.addEventListener('resize', () => { clearTimeout(sizeT); sizeT = setTimeout(() => push('resize', {w: innerWidth, h: innerHeight}), 800); });
    window.addEventListener('error', e => {
      if (!e.message) return;
      const file = String(e.filename || '').split(/[?#]/)[0].split('/').pop();
      push('js-error', {text: cleanText(e.message).slice(0, 300), where: file + ':' + (e.lineno || 0), col: e.colno || undefined, url: cleanUrl()});
    });
    window.addEventListener('unhandledrejection', e => push('js-error', {text: cleanText((e.reason && e.reason.message) || e.reason).slice(0, 300), how: 'promise', url: cleanUrl()}));
    window.addEventListener('pagehide', () => {
      for (const [mid, m] of inflight) push('msg', {mid, hop: 'left-page', key: m.key, ms: Date.now() - m.at});
      inflight.clear();
      push('page-leave', {open_ms: Math.round(performance.now())});
      save();
      const rows = batch();
      const body = payload(rows);
      if (body.length < BATCH_BYTES) realFetch(FLUSH_PATH, {method: 'POST', headers: HEADERS, credentials: 'same-origin', keepalive: true, body}).catch(() => {});
    });
  }

  /* ── which panes are on screen: there is no mount event, so a one-second look at WB.diag(), which costs a few property reads, while the tab is on screen ── */
  let layoutWas = null;
  function pollLayout() {
    if (document.visibilityState !== 'visible') return;
    const d = diag();
    if (!d) return;
    const cells = (d.cells || []).map(c => {
      let tab = null;
      try { tab = localStorage.getItem('wb.' + c.pane + '.tab'); } catch (_) {}
      return [c.pane, tab && tab !== c.pane ? tab : '', c.shown || '', c.agentKey || ''].join('|');
    });
    const now = JSON.stringify([cells, d.active, location.hash]);
    if (now === layoutWas) return;
    const first = layoutWas === null;
    layoutWas = now;
    push(first ? 'layout-first' : 'layout', {cells, active: d.active, hash: location.hash.slice(0, 120)});
  }

  /* ── every request: a click ties to what it caused, and a request that fails says so here, as the server never saw it ── */
  const inflight = new Map();
  const tiedTo = new Map();           // path -> the ids of the requests under way to it, oldest first; the resource entry takes one when it comes
  window.fetch = function (input, init) {
    let path = '';
    try { path = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, location.href); } catch (_) {}
    const same = path && path.origin === location.origin;
    const logged = same && path.pathname !== FLUSH_PATH;
    const aid = logged && Date.now() - lastAt < FRESH_MS ? lastAid : null;
    const plain = init && init.headers;
    const held = plain ? (plain instanceof Headers ? plain.get('X-WB-Aid') : plain['X-WB-Aid']) : null;   // a send's own id, set by the composer
    if (aid && !held) {
      init = {...(init || {})};
      const headers = new Headers(init.headers || (typeof input !== 'string' && input && input.headers) || undefined);
      headers.set('X-WB-Aid', aid);
      init.headers = headers;
    }
    const tied = held || aid;
    const started = performance.now();
    if (held && String(held).startsWith('m-')) {
      const m = inflight.get(held);
      push('msg', {mid: held, hop: 'sent', key: m && m.key, path: path.pathname, ms: m ? Date.now() - m.at : undefined});
    }
    if (logged && tied) {
      const q = tiedTo.get(path.pathname) || [];
      q.push(tied); if (q.length > 20) q.shift();
      tiedTo.set(path.pathname, q);
    }
    const w = tied ? watching.get(tied) : null;
    if (w) {
      w.reqs++; w.open++;
      if (w.first === null) w.first = tenth(started - w.t0);
    }
    const p = realFetch(input, init);
    if (w) {
      p.then(r => { w.open--; w.answered = tenth(performance.now() - w.t0); w.codes.push(r.status); },
             () => { w.open--; w.failed++; w.answered = tenth(performance.now() - w.t0); });
    }
    if (logged) {
      p.then(r => {
        if (!r || typeof r.status !== 'number' || r.status < 400 || !path.pathname.startsWith('/api/')) return;
        const st = r.status, method = (init && init.method) || 'GET', ms = tenth(performance.now() - started), url = cleanUrl();
        const emit = raw => {
          if (st === 403 && method === 'GET' && raw && raw.includes('guest_hidden')) return;
          let err = '';
          try { const j = JSON.parse(raw); if (j && j.error) err = String(j.error); } catch (_) {}
          if (!err && raw) err = String(raw);
          push('api-error', {aid: tied || undefined, path: path.pathname, method, st, err: err ? cleanText(err).slice(0, 200) : undefined, ms, url});
        };
        try {
          if (typeof r.clone === 'function') r.clone().text().then(emit, () => emit(''));
          else emit('');
        } catch (_) { emit(''); }
      }, () => {});
      p.catch(e => {
        if (init && init.signal && init.signal.aborted) return;
        if (e && e.name === 'AbortError') return;
        push('fetch-failed', {aid: tied || undefined, path: path.pathname, method: (init && init.method) || 'GET', err: cleanText((e && e.message) || e).slice(0, 200), ms: tenth(performance.now() - started),
                              online: navigator.onLine, url: cleanUrl()}, (init && init.method) === 'POST' ? true : undefined);
      });
    }
    return p;
  };

  /* ── what the browser measures anyway: every request and script, the page's load, long tasks, slow input. Each observer is optional: an old phone has fewer. ── */
  function observe(type, fn, opts) {
    try {
      if (!PerformanceObserver.supportedEntryTypes.includes(type)) return;
      new PerformanceObserver(list => { try { list.getEntries().forEach(fn); } catch (_) {} }).observe({type, buffered: true, ...opts});
    } catch (_) {}
  }
  function resource(e) {
    let u;
    try { u = new URL(e.name); } catch (_) { return; }
    if (u.origin !== location.origin || u.pathname === FLUSH_PATH) return;     // a flush that made a row would make a flush
    const q = tiedTo.get(u.pathname);
    const aid = q ? q.shift() : undefined;
    if (q && !q.length) tiedTo.delete(u.pathname);
    push('fetch', {path: u.pathname, kind: e.initiatorType, ct: Math.round(performance.timeOrigin + e.startTime), up: tenth(e.startTime), wait_ms: e.requestStart ? tenth(e.requestStart - e.startTime) : undefined,
                   ttfb_ms: e.responseStart ? tenth(e.responseStart - e.startTime) : undefined, ms: tenth(e.duration), bytes: e.transferSize, st: e.responseStatus || undefined, aid}, 'lazy');
  }
  let fp, fcp, lcp, cls = 0, loadDone = false;
  function pageLoad() {
    if (loadDone) return;
    loadDone = true;
    const nav = performance.getEntriesByType('navigation')[0];
    const f = nav ? {how: nav.type, ttfb_ms: tenth(nav.responseStart), dom_ms: tenth(nav.domInteractive), ready_ms: tenth(nav.domContentLoadedEventEnd), load_ms: tenth(nav.loadEventEnd), bytes: nav.transferSize, size: nav.decodedBodySize} : {};
    push('page-load', {...f, fp_ms: fp, fcp_ms: fcp, lcp_ms: lcp, shift: cls ? Math.round(cls * 1000) / 1000 : undefined, hidden: document.visibilityState !== 'visible' || undefined});
  }
  function timings() {
    observe('resource', resource);
    observe('paint', e => { if (e.name === 'first-paint') fp = tenth(e.startTime); else if (e.name === 'first-contentful-paint') fcp = tenth(e.startTime); });
    observe('largest-contentful-paint', e => { lcp = tenth(e.startTime); });
    observe('layout-shift', e => { if (!e.hadRecentInput) cls += e.value; });
    observe('longtask', e => push('longtask', {ms: tenth(e.duration), ct: Math.round(performance.timeOrigin + e.startTime), up: tenth(e.startTime)}, 'lazy'));
    observe('event', e => {
      if (!e.interactionId && (e.duration < SLOW_EVENT_MS * 2 || /^(pointer|mouse)(enter|leave|over|out|move)$/.test(e.name))) return;     // a hover during a slow load is one row per element under the mouse
      push('slow-event', {name: e.name, ms: tenth(e.duration), input_ms: tenth(e.processingStart - e.startTime), work_ms: tenth(e.processingEnd - e.processingStart), paint_ms: tenth(e.startTime + e.duration - e.processingEnd),
                          ct: Math.round(performance.timeOrigin + e.startTime), up: tenth(e.startTime)}, 'lazy');
    }, {durationThreshold: SLOW_EVENT_MS});
    const settle = () => setTimeout(pageLoad, LOAD_SETTLE_MS);
    if (document.readyState === 'complete') settle(); else window.addEventListener('load', settle, {once: true});
    // a resource entry stays in the page's own buffer too; a long-lived tab fills it, and the observer above has had them
    try { performance.addEventListener('resourcetimingbufferfull', () => performance.clearResourceTimings()); } catch (_) {}
  }

  /* ── a message, from his click ─────────────────────────────────────── */
  const seen = new Set();
  const clicked = new Map();         // mid -> when he pressed Send, in this tab
  const replying = new Map();        // pane -> the message whose answer has not been drawn yet
  const panes = new Map();           // pane -> its first drawing, until it settles
  const drewFirst = new Set();

  function firstDrawing(key) {
    if (drewFirst.has(key)) return;
    let p = panes.get(key);
    if (!p) { p = {at: up(), n: 0}; panes.set(key, p); }
    p.n++;
    clearTimeout(p.t);
    p.t = setTimeout(() => {
      panes.delete(key);
      drewFirst.add(key);
      const filled = up();
      push('pane-drawn', {key, rows: p.n, first_ms: p.at, filled_ms: filled, drew_ms: tenth(filled - p.at - 120)});
    }, 120);
  }
  function shown(ev, key) {
    if (!ev.mids || !ev.t || Date.now() / 1000 - ev.t > SHOWN_MAX_S) return;
    for (const mid of ev.mids) {
      if (seen.has(mid)) continue;
      seen.add(mid);
      const at = clicked.get(mid);
      push('msg', {mid, hop: 'shown', key, ms: at ? Date.now() - at : undefined});     // another tab or device that shows it says so too, with no ms: only the tab he pressed Send in has that clock
      if (!at) continue;
      replying.set(key, {mid, at});
      afterPaint(() => push('msg', {mid, hop: 'painted', key, ms: Date.now() - at}));
    }
  }
  /* The first word of the answer on his screen, as a stream or a whole row. */
  function answered(key) {
    const r = replying.get(key);
    if (!r) return;
    replying.delete(key);
    push('msg', {mid: r.mid, hop: 'reply-shown', key, ms: Date.now() - r.at});
  }
  window.WBact = {
    /* Send pressed. The row is saved before the request goes, so a tab that dies with it still says what he sent. */
    send(fields) {
      const mid = 'm-' + rand() + rand().slice(0, 4);
      const near = Date.now() - lastAt < FRESH_MS;
      push('msg', {mid, hop: 'click', cause: near ? lastAid : undefined, after_ms: near ? Date.now() - lastAt : undefined, ...fields}, true);
      const now = Date.now();
      inflight.set(mid, {key: fields.key, at: now});
      clicked.set(mid, now);
      if (clicked.size > 400) clicked.delete(clicked.keys().next().value);
      return mid;
    },
    answer(mid, d, extra) {
      if (!mid) return;
      const m = inflight.get(mid);
      inflight.delete(mid);
      const err = !d ? 'no answer' : d.error;
      push('msg', {mid, hop: 'answer', key: m && m.key, ok: !err, err: err ? String(err).slice(0, 300) : undefined, ms: m ? Date.now() - m.at : undefined, ...extra}, true);
    },
    /* A row of this pane's transcript goes on the screen. A replay of an old message is not news. */
    drawn(ev, key) {
      firstDrawing(key);
      if (ev.kind === 'user') shown(ev, key);
      else if (ev.kind === 'text' || ev.kind === 'thinking' || ev.kind === 'tool') answered(key);
    },
    /* A stream's first words, before their row is whole. */
    streaming: answered,
    act(ev, fields) { push(ev, fields || {}, true); },
    flushNow: flush,
    diag: () => ({queued: queue.length, tab: TAB, retry}),
  };

  setInterval(pollLayout, POLL_MS);
  push('page-open', {ref: document.referrer ? document.referrer.replace(/[?#].*$/, '').slice(0, 200) : undefined, ua: navigator.userAgent.slice(0, 160), w: innerWidth, h: innerHeight, online: navigator.onLine, ct: Math.round(performance.timeOrigin), up: 0});
  timings();
  adopt();
  wire();
})();
