/* Usage collector — loaded ONCE for the whole shell (one <script> tag in
 * index.html, right beside ask.js), never per-pane. Its only job is to
 * answer, later, from the Usage pane: which controls does the user never
 * touch? DESIGN.md section 4 says a control must earn its place; this is
 * what turns that from a judgement call into a measurement.
 *
 * WHY THIS FILE, NOT app.js. Same reason as ask.js (see its own header):
 * everything here hangs off the public `WB` object so a pane never has to
 * know this exists, and the whole feature can be deleted by deleting two
 * files (this one, and panes/usage.py) plus the one <script> tag that loads
 * it. It never imports, calls or depends on ask.js.
 *
 * WHAT IS RECORDED, and the shape it takes:
 *   visit    a pane mounted in a cell, how long it stayed before something
 *            else replaced it. Detected by POLLING `WB.diag()` (see below —
 *            there is no mount/unmount event on the public WB object, and
 *            this file may not add one to app.js), so a visit's start/end is
 *            only accurate to POLL_MS.
 *   ctl      a control was clicked, key-activated, typed into or changed.
 *            Resolved to a STABLE IDENTITY (see identify() below) and
 *            counted — never logged per-click, always aggregated in memory
 *            and flushed as one {pane,key,n} row per flush window.
 *   seen     the same identity, recorded once per pane VISIT when the
 *            control is scanned off the DOM (not when it is clicked). This
 *            is the denominator "never used" needs: a control that is
 *            NEVER clicked produces zero `ctl` rows on its own, so without a
 *            `seen` count the server could not tell "never used" apart from
 *            "never existed for this user to click."
 *   heat     pointer dwell, bucketed into a 24x24 grid over the pane's own
 *            box and counted — NEVER a raw pointermove trail. Throttled and
 *            flushed as sparse [index, count] pairs.
 *
 * WHAT IS NEVER RECORDED, and why the code below cannot slip on this:
 *   - No function in this file ever reads `.value` off an <input>,
 *     <textarea> or <select> — search it; the string ".value" appears
 *     nowhere in this file except in the one opt-in ask-text path below,
 *     which is gated on a config flag that defaults OFF and is re-checked
 *     server-side (panes/usage.py) in case a page is left open across a
 *     config edit.
 *   - A CLICKED element's own on-screen TEXT is content when the element is
 *     part of a repeated row (a dataset file row, a todo card, a project
 *     tile, a feed item) — see isRepeatedRow()/identify() below, which is
 *     the part of this file doing the actual privacy-critical work, not the
 *     opt-in gate. Those collapse to one coarse "row" identity per pane, no
 *     matter what the row displayed.
 *
 * STABLE IDENTITY — the hard part, and the whole value of this file.
 * identify(el) below resolves an element to {pane, project, key, label,
 * method}, preferring, in order: an explicit `data-wb="…"` attribute (added
 * by hand to the controls of the three panes this collector instruments
 * most deeply — see todo.js, datasets.js, home.js), then aria-label, title,
 * placeholder, the element's own trimmed text, and finally its ordinal
 * position among siblings of the same tag. `method` records WHICH of those
 * was used, and the Usage pane surfaces it: a key built from text/title/
 * aria-label is UNSTABLE — rename the button and the key changes, and the
 * control silently starts a fresh "never used" clock while the OLD key's
 * history sits orphaned under a label that no longer exists on screen. A
 * `data-wb` key is immune to that; a `position` key is immune to relabelling
 * but breaks if a sibling is added or removed before it. This is exactly the
 * failure mode that could make the pane recommend deleting something the
 * user actually relies on, so the Usage pane shows `method` next to every
 * claim rather than hiding it.
 *
 * PERFORMANCE. Every listener below is either passive+capture (click,
 * keydown, input, change — cheap, and capture only so a pane's own
 * stopPropagation cannot hide a control from this file) or throttled
 * (pointermove, at most one sample per MOVE_THROTTLE_MS). The one
 * per-visit DOM scan (runSeenScan) is capped at a fixed element count and
 * timed into PERF so the cost is measurable, not assumed — see
 * WB.usageDiag(). Nothing here ever runs on a timer faster than POLL_MS.
 *
 * navigator.sendBeacon is deliberately NOT used, though the task that
 * produced this file asked for it. PANE_CONTRACT.md says why in its own
 * words: "navigator.sendBeacon will not work on a mutating route. A beacon
 * cannot set a header — that is precisely why it is never preflighted... Use
 * fetch(url, {keepalive: true, …}) instead." /api/usage/flush is a two-
 * parameter (q, body) handler, which server.py's own arity guard treats as
 * mutating and therefore requires the X-Workbench header on — a beacon
 * cannot set that header, so every beacon here would 403. `fetch` with
 * `keepalive: true` gets the same "survives the page going away" property
 * and can still carry the header.
 */
(() => {
  'use strict';
  if (!window.WB || window.WB._usageLoaded) return;   // loaded once per document
  window.WB._usageLoaded = true;

  const GRID = 24;                       // cells per side of the pointer heatmap
  const MOVE_THROTTLE_MS = 120;          // ~8 samples/sec cap, never 60fps
  const POLL_MS = 2000;                  // visit/dwell detection interval
  const BEAT_MS = 20000;                 // at most one activity heartbeat this often
  const FLUSH_MS = 20000;                // periodic flush of aggregated counters
  const SEEN_SETTLE_MS = 500;            // let an async pane.mount() populate the DOM
  const ROW_SIBLING_THRESHOLD = 6;       // see isRepeatedRow()
  const MAX_SCAN_NODES = 1200;           // hard cap so one pathological pane cannot
                                          // make a seen-scan expensive
  const MAX_BUFFERED_KEYS = 4000;        // safety valve; forces an early flush
  const LABEL_CHARS = 48;

  /* ── session id: one per tab lifetime, shared with any window this tab
     pops out (window.open clones sessionStorage at creation), which is the
     right unit for "how many DISTINCT sessions has this control gone unused
     in" — a page reload keeps counting the same session; a new tab starts a
     new one. */
  const SESSION = (() => {
    try {
      let s = sessionStorage.getItem('wb-usage-session');
      if (!s) {
        s = (crypto.randomUUID ? crypto.randomUUID()
          : Math.random().toString(36).slice(2) + Date.now().toString(36));
        sessionStorage.setItem('wb-usage-session', s);
      }
      return s;
    } catch (_) { return 'nosession-' + Math.random().toString(36).slice(2); }
  })();

  let CFG = {enabled: false, log_ask_text: false};
  const PERF = {scans: 0, scanMs: 0, flushes: 0, bytesSent: 0, clicks: 0};

  /* ── identity ─────────────────────────────────────────────────────────
     See the file header for what each method means and why the order is
     what it is. Kept as pure functions of the DOM so the click path, the
     keydown path and the periodic seen-scan all resolve the SAME control to
     the SAME key. */
  const CONTROL_SELECTOR = 'button, a, [role="button"], select, input, textarea, [tabindex]';

  function isRepeatedRow(node) {
    // A table body row, or anything explicitly marked as one (a pane may add
    // data-wb-row="1" to a list container it knows renders per-item content —
    // see home.js's project cards and feed list, and datasets.js's
    // breadcrumbs, all of which show a NAME the pane itself chose, not this
    // file's business to record).
    if (node.closest('tbody')) return true;
    if (node.closest('[data-wb-row]')) return true;
    // a fixed toolbar with more buttons than the threshold below (the agent composer's: the model pill and the mode pill
    // read as one "row:button" until 02-11, so their use could not be counted)
    if (node.closest('[data-wb-toolbar]')) return false;
    // Generic signal with no pane cooperation needed at all: fixed toolbars
    // rarely exceed a handful of buttons; a rendered LIST of data (files,
    // cards, feed items) commonly repeats a tag many times under one parent.
    const p = node.parentElement;
    if (!p) return false;
    let n = 0;
    for (const sib of p.children) {
      if (sib.tagName === node.tagName) { n++; if (n > ROW_SIBLING_THRESHOLD) return true; }
    }
    return false;
  }

  function paneOf(node) {
    const cellBox = node.closest && node.closest('.wbcell');
    if (!cellBox) {
      if (node.closest && node.closest('.askbar')) return {pane: '_ask', project: null, cell: null};
      return {pane: '_shell', project: null, cell: null};
    }
    const idx = Number(cellBox.dataset.cell);
    let d;
    try { d = window.WB.diag(); } catch (_) { d = {cells: []}; }
    const c = (d.cells || [])[idx];
    return {pane: (c && c.pane) || '_shell', project: (c && c.shown) || null, cell: idx};
  }

  function siblingIndex(node) {
    const p = node.parentElement;
    if (!p) return 0;
    let i = 0;
    for (const sib of p.children) {
      if (sib === node) return i;
      if (sib.tagName === node.tagName) i++;
    }
    return i;
  }

  function labelOf(node) {
    // Deliberately never .value — see the file header. aria-label/title/placeholder are pane-authored.
    for (const m of ['aria-label', 'title', 'placeholder']) {
      const v = (node.getAttribute(m) || '').replace(/\s+/g, ' ').trim().slice(0, LABEL_CHARS);
      if (v) return [m, v];
    }
    const v = (node.textContent || '').replace(/\s+/g, ' ').trim().slice(0, LABEL_CHARS);
    return v ? ['text', v] : null;
  }

  function identify(target) {
    const ctx = paneOf(target);
    if (target.dataset && target.dataset.wb) {
      const v = target.dataset.wb;
      return {pane: ctx.pane, project: ctx.project, key: v, label: v, method: 'data-wb'};
    }
    if (isRepeatedRow(target)) {
      const tag = target.tagName.toLowerCase();
      let col = '';
      if (tag === 'td' || tag === 'th') {
        const table = target.closest('tr')?.closest('table');
        const th = table && table.querySelectorAll('thead th')[target.cellIndex];
        col = th ? ':' + (th.textContent || '').trim().slice(0, 20).toLowerCase() : '';
      }
      return {pane: ctx.pane, project: ctx.project, key: 'row:' + tag + col, label: '(a repeated row)', method: 'row'};
    }
    const got = labelOf(target);
    if (got) return {pane: ctx.pane, project: ctx.project, key: got[0] + ':' + got[1].toLowerCase(), label: got[1], method: got[0]};
    const pos = target.tagName.toLowerCase() + '#' + siblingIndex(target);
    return {pane: ctx.pane, project: ctx.project, key: pos, label: pos, method: 'position'};
  }

  /* Several panes (todo.js's "click to edit" title/body, among others) make a
     plain <div> clickable via an addEventListener onclick with no role or
     tabindex — WB.el() attaches handlers that way, so there is no DOM
     attribute that says "this div is a button." Those divs consistently set
     style.cursor='pointer' as the visual affordance, though, and WB.el()
     applies inline styles directly (Object.assign(n.style, …)), so reading
     the element's OWN style.cursor is a free, reliable enough signal to
     widen the click/keydown path — cheap because it is one property read per
     ancestor hop, not a DOM query. The periodic seen-scan below deliberately
     does NOT do the same widening (see its own comment): querying every
     [style] element on a pane like datasets.js, which sets an inline style
     on nearly everything, would make that scan far more expensive for no
     benefit on the panes that matter most, since those are exactly the ones
     this file's data-wb instrumentation already covers. */
  function controlTarget(e) {
    let t = e.target;
    for (let hops = 0; t && hops < 6; hops++, t = t.parentElement) {
      if (t.nodeType !== 1) continue;
      if ((t.matches && t.matches(CONTROL_SELECTOR)) ||
          (t.style && t.style.cursor === 'pointer')) return t;
    }
    return null;
  }

  /* ── in-memory buffers: aggregated, never one row per event ───────────── */
  const buf = {ctl: new Map(), seen: new Map(), visits: [], heat: new Map(), askText: [],
               beats: new Map()};
  const bufKey = info => info.pane + '::' + info.key;

  function bump(map, info) {
    const k = bufKey(info);
    let e = map.get(k);
    if (!e) { e = {pane: info.pane, project: info.project, key: info.key, label: info.label, method: info.method, n: 0}; map.set(k, e); }
    e.n++;
  }
  function bumpCtl(info) { bump(buf.ctl, info); PERF.clicks++; maybeFlushSoon(); }
  function bumpSeen(info) { bump(buf.seen, info); }

  /* usedThisVisit collapses repeated 'input' events into ONE "used" count
     per field per pane-visit, so typing a sentence into a filter box counts
     as one use, not one per keystroke — and, being a count and never a
     value, this is still nowhere near the field's contents. */
  let usedThisVisit = new Set();

  function wire() {
    document.addEventListener('click', e => {
      const t = controlTarget(e);
      if (!t) return;
      const tag = t.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return; // see input/change below
      bumpCtl(identify(t));
    }, {capture: true, passive: true});

    document.addEventListener('keydown', e => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const t = document.activeElement;
      if (!t || !t.matches) return;
      if (t.matches('input,textarea,select,[contenteditable=""],[contenteditable=true]')) return;
      if (!t.matches(CONTROL_SELECTOR)) return;
      bumpCtl(identify(t));
    }, {capture: true, passive: true});

    document.addEventListener('input', e => {
      const t = e.target;
      if (!t || (t.tagName !== 'INPUT' && t.tagName !== 'TEXTAREA')) return;
      const info = identify(t);
      const k = bufKey(info);
      if (usedThisVisit.has(k)) return;
      usedThisVisit.add(k);
      bumpCtl(info);                      // count only — .value is never read
    }, {capture: true, passive: true});

    document.addEventListener('change', e => {
      const t = e.target;
      if (!t || t.tagName !== 'SELECT') return;
      bumpCtl(identify(t));               // which OPTION was picked is not recorded
    }, {capture: true, passive: true});

    // Opt-in only. Reads the ask bar's own input value, but ONLY when the
    // user has explicitly turned this on in usage.config.json, and even then
    // this is the one place in the file that touches .value — everywhere
    // else above never does. Capture-phase on document fires before ask.js's
    // own bubble-phase submit handler on the form (the event's target), so
    // the value is still there; no preventDefault, so ask.js runs normally.
    document.addEventListener('submit', e => {
      if (!CFG.log_ask_text) return;
      const f = e.target;
      if (!f || !f.classList || !f.classList.contains('askrow')) return;
      const inp = f.querySelector('.askin');
      const v = inp && inp.value && inp.value.trim();
      if (v) { buf.askText.push(v.slice(0, 400)); maybeFlushSoon(); }
    }, true);

    /* ── the activity heartbeat ───────────────────────────────────────
       A text box was recorded as used ONCE per visit and keydown only fired
       for Enter/Space on non-text controls, so composing a long message
       emitted one event at the start and nothing for the next quarter of an
       hour — and panes/hours.py, which counts a minute as active when a flush
       carries a click or pointer heat, saw a dead machine (user, 2026-09-05:
       "i hope [activity] is not counted only by pointer actions but also
       keyboard strokes since im writing this for like 15 min"). So typing
       raises a heartbeat: ONE counter per pane per minute, no key identity,
       no field identity, no content — the same privacy shape as the pointer
       heat grid, and less detailed than it. */
    let lastBeat = 0;
    function beat() {
      const now = Date.now();
      if (now - lastBeat < BEAT_MS) return;
      lastBeat = now;
      let d; try { d = window.WB.diag(); } catch (_) { return; }
      const c = (d.cells || [])[d.active || 0] || (d.cells || [])[0];
      const pane = cellPaneId(c) || '_shell';
      const k = pane + '|' + Math.floor(now / 60000);
      buf.beats.set(k, {pane, project: (c && c.shown) || null,
                        minute: Math.floor(now / 60000), n: (buf.beats.get(k) || {n: 0}).n + 1});
      maybeFlushSoon();
    }
    document.addEventListener('keydown', beat, {capture: true, passive: true});
    document.addEventListener('input', beat, {capture: true, passive: true});

    let lastMove = 0;
    document.addEventListener('pointermove', e => {
      beat();
      const now = performance.now();
      if (now - lastMove < MOVE_THROTTLE_MS) return;
      lastMove = now;
      const cellBox = e.target && e.target.closest && e.target.closest('.wbcell');
      if (!cellBox) return;
      const r = cellBox.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const fx = (e.clientX - r.left) / r.width, fy = (e.clientY - r.top) / r.height;
      if (fx < 0 || fx >= 1 || fy < 0 || fy >= 1) return;
      const cx = Math.min(GRID - 1, Math.floor(fx * GRID));
      const cy = Math.min(GRID - 1, Math.floor(fy * GRID));
      const idx = cy * GRID + cx;
      const idxN = Number(cellBox.dataset.cell);
      let d; try { d = window.WB.diag(); } catch (_) { d = {cells: []}; }
      const c = (d.cells || [])[idxN];
      const pane = (c && c.pane) || '_shell';
      const project = (c && c.shown) || null;
      let h = buf.heat.get(pane);
      if (!h) { h = {project, cells: new Map()}; buf.heat.set(pane, h); }
      h.project = project;
      h.cells.set(idx, (h.cells.get(idx) || 0) + 1);
    }, {passive: true});
  }

  /* ── seen-scan: what controls exist on screen, once per pane visit ──────
     LIMITATION, stated once here rather than left implicit: a control that
     only renders after ANOTHER control discloses it (todo.js's status
     picker, log panel, edit form) is not "seen" until that gate is opened —
     so its seen_sessions undercounts sessions that never got that deep. That
     is arguably correct (fewer sessions really did reach it) but it means a
     freshly-opened disclosure will show low evidence for a while even if the
     control itself is old. */
  function runSeenScan(cellIndex) {
    const cellBox = document.querySelector('.wbcell[data-cell="' + cellIndex + '"]');
    if (!cellBox) return;
    const root = cellBox.querySelector('.paneview');
    if (!root) return;
    const t0 = performance.now();
    const nodes = root.querySelectorAll(CONTROL_SELECTOR);
    const done = new Set();
    let n = 0;
    for (const node of nodes) {
      if (n++ > MAX_SCAN_NODES) break;
      const info = identify(node);
      const k = bufKey(info);
      if (done.has(k)) continue;
      done.add(k);
      bumpSeen(info);
    }
    PERF.scans++;
    PERF.scanMs += (performance.now() - t0);
  }

  function scanShellOnce() {
    for (const sel of ['#shell > header', '.askbar'])
      document.querySelector(sel)?.querySelectorAll(CONTROL_SELECTOR).forEach(n => bumpSeen(identify(n)));
  }

  /* ── visits: polling WB.diag(), the shell's own sanctioned introspection
     surface ("Assert against this in tests rather than poking the DOM" —
     PANE_CONTRACT.md). There is no pane-mount/unmount EVENT on the public WB
     object, and this file may not add one to app.js, so a visit's start and
     end are only known to within POLL_MS.
     KNOWN LIMITATION: cells are matched by ARRAY INDEX between polls. Closing
     a cell in a strip renumbers every cell after it (app.js's own closeCell),
     so a surviving cell that shifts index reads here as "a new pane mounted"
     and its dwell restarts from that poll instead of its true mount time.
     Rare in practice (most sessions run one pane at a time) and always an
     UNDERCOUNT of dwell, never a fabricated one. */
  /* A host pane (Lab, Ops, Board) shows one of its tabs, and WB.diag() only
     reports the CELL's pane — so every minute inside datasets/model/runs/
     results was credited to "lab", and the one measurement built to justify
     deleting a pane (DESIGN.md 4) was blind to exactly the panes folded into
     hosts on 2026-09-01 (user, 2026-09-05). The hosts remember their tab in
     localStorage under `wb.<host>.tab`; read it rather than ask app.js for a
     new API. `pane` stays the cell's own id so old rows keep their meaning;
     `tab` is the new, finer one. */
  const HOSTS = {ops: 'wb.ops.tab', board: 'wb.board.tab',
                 knowledge: 'wb.knowledge.tab'};
  function tabOf(pane) {
    const key = HOSTS[pane];
    if (!key) return null;
    try { return localStorage.getItem(key) || null; } catch (_) { return null; }
  }
  // NB: paneOf() above me identifies the pane a DOM node sits in; this one
  // names a cell from WB.diag(). Different jobs, so different names.
  function cellPaneId(c) {
    if (!c || !c.pane) return null;
    const t = tabOf(c.pane);
    return t && t !== c.pane ? c.pane + '/' + t : c.pane;
  }

  let lastCells = [];
  function endVisit(v, endMs) {
    buf.visits.push({pane: v.pane, tab: v.tab || null, project: v.project, cell: v.cell,
                     mounted_ms: Math.round(v.mounted_ms),
                     dwell_ms: Math.max(0, Math.round(endMs - v.mounted_ms))});
  }
  function pollVisits() {
    if (document.hidden) return;        // hiding ended the visit; the next one starts when the tab is on screen again
    let d; try { d = window.WB.diag(); } catch (_) { return; }
    const now = Date.now();
    const cells = d.cells || [];
    const seenIdx = new Set();
    cells.forEach((c, i) => {
      seenIdx.add(i);
      const prev = lastCells[i];
      const tab = tabOf(c.pane);
      // switching the tab of a host is leaving one pane for another, even
      // though the cell never remounts — end the visit and start a new one
      if (!prev || prev.mounts !== c.mounts || prev.pane !== c.pane || prev.tab !== tab) {
        if (prev) endVisit(prev._v, now);
        const v = {pane: c.pane, tab, project: c.shown, cell: i, mounted_ms: now};
        lastCells[i] = {pane: c.pane, tab, project: c.shown, mounts: c.mounts, _v: v};
        usedThisVisit = new Set();
        setTimeout(() => runSeenScan(i), SEEN_SETTLE_MS);
      }
    });
    lastCells.forEach((prev, i) => {
      if (prev && !seenIdx.has(i)) { endVisit(prev._v, now); lastCells[i] = null; }
    });
    if (buf.visits.length) maybeFlushSoon();
  }
  function finalizeVisits() {
    const now = Date.now();
    lastCells.forEach((prev, i) => { if (prev) { endVisit(prev._v, now); lastCells[i] = null; } });
  }

  /* ── flush ────────────────────────────────────────────────────────────
     Aggregated counters only — see the buffers above. A flush that has
     nothing to say sends nothing at all. */
  function snapshot() {
    const ctl = [...buf.ctl.values()]; buf.ctl.clear();
    const seen = [...buf.seen.values()]; buf.seen.clear();
    const visits = buf.visits.splice(0);
    const heat = [...buf.heat.entries()].map(([pane, h]) =>
      ({pane, project: h.project, cells: [...h.cells.entries()]}));
    buf.heat.clear();
    const askText = buf.askText.splice(0);
    const beats = [...buf.beats.values()]; buf.beats.clear();
    return {ctl, seen, visits, heat, askText, beats};
  }

  function flush() {
    if (!CFG.enabled) return;
    scanShellOnce();
    const snap = snapshot();
    if (!snap.ctl.length && !snap.seen.length && !snap.visits.length &&
        !snap.heat.length && !snap.askText.length && !snap.beats.length) return;
    const body = {session: SESSION, window: (window.WB && WB.windowId) || '',
                  ts: Date.now() / 1000, ctl: snap.ctl, seen: snap.seen,
                  visits: snap.visits, heat: snap.heat, beats: snap.beats};
    if (CFG.log_ask_text && snap.askText.length) body.ask_text = snap.askText;
    let payload;
    try { payload = JSON.stringify(body); } catch (_) { return; }
    PERF.flushes++;
    PERF.bytesSent += payload.length;
    // keepalive fetch, NOT sendBeacon — see the file header for why a beacon
    // cannot pass this route's cross-site guard.
    fetch('/api/usage/flush', {
      method: 'POST', keepalive: true,
      headers: {'Content-Type': 'application/json', 'X-Workbench': '1'},
      body: payload,
    }).catch(() => {});
  }

  let flushTimer = null;
  function scheduleFlush() {
    if (flushTimer) return;
    flushTimer = setTimeout(() => { flushTimer = null; flush(); }, FLUSH_MS);
  }
  function maybeFlushSoon() {
    const total = buf.ctl.size + buf.seen.size + buf.visits.length + buf.heat.size + buf.beats.size;
    if (total > MAX_BUFFERED_KEYS) flush();
    else scheduleFlush();
  }

  /* ── diagnostics, the way the shell does it (WB.diag(), WB.askDiag()) —
     assert against this in a test rather than poking the DOM or reading the
     log file mid-session. */
  window.WB.usageDiag = () => ({
    enabled: CFG.enabled, logAskText: CFG.log_ask_text, session: SESSION,
    buffered: {ctl: buf.ctl.size, seen: buf.seen.size,
               visits: buf.visits.length, heat: buf.heat.size},
    perf: {scans: PERF.scans, flushes: PERF.flushes, clicks: PERF.clicks,
           bytesSent: PERF.bytesSent,
           avgScanMs: PERF.scans ? +(PERF.scanMs / PERF.scans).toFixed(3) : 0},
  });

  async function init() {
    try {
      const j = await (await fetch('/api/usage/config')).json();
      CFG = {enabled: !!(j && j.enabled), log_ask_text: !!(j && j.log_ask_text)};
    } catch (_) { CFG = {enabled: false, log_ask_text: false}; }   // fail closed: no config, no collection
    if (!CFG.enabled) return;
    wire();
    document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') { finalizeVisits(); flush(); } });
    window.addEventListener('pagehide', () => { finalizeVisits(); flush(); });
    setInterval(pollVisits, POLL_MS);
    setInterval(() => { if (!document.hidden) scanShellOnce(); }, 30000);
    setTimeout(scanShellOnce, 1500);
  }

  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', init, {once: true});
  else init();
})();
