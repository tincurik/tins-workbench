/* Workbench shell — split row, cells, drag/resize/reorder, pane docking, minimize strips, pop-out windows & zoom. */
(() => {
  'use strict';

  const S = (window.__WBshell = window.__WBshell || {});
  const {LS, state, el, $, clear, ICON, WINSLOT, agentKey} = S;

  const MAXCELLS = 6;
  const NEW_PANE = 'agent', NEW_PROJECT = 'workspace';

  /* ── project & cell accessors ── */
  const cellProject = c => (c && c.project) || 'workspace';
  const knownProject = id => state.projects.some(p => p.id === id) || state.archived.some(p => p.id === id);
  const activeCell = () => state.cells[state.active] || state.cells[0];
  function setProject(pid) {
    const cell = activeCell();
    if (cell) setCellProject(cell.i, pid);
  }
  const followersOf = c => state.cells.filter(x => x.follow === c);
  function tellFollow(c) {
    const t = c.follow && state.cells.includes(c.follow) ? c.follow : null;
    if (c.impl && c.impl.onFollow) {
      try { c.impl.onFollow(t ? {pane: t.pane, index: t.i} : null); } catch (e) { console.error(e); }
    }
  }

  function setBarNote(cell, text, title) {
    const bar = cell.bar;
    if (!bar) return;
    let n = bar.querySelector(':scope > .barNote');
    if (!text) { if (n) n.remove(); return; }
    if (!n) {
      n = el('span', {class: 'barNote mono'});
      const grow = bar.querySelector(':scope > .grow');
      if (grow) grow.after(n); else if (bar.classList.contains('barMerged')) bar.prepend(n); else bar.append(n);
    }
    if (n.textContent !== text) n.textContent = text;
    if (title != null && n.title !== title) n.title = title;
  }

  /* ── cells & per-cell navigation ── */
  function newCell(i, pane, project, uid) {
    project = project || 'workspace';
    const box = el('div', {class: 'wbcell', 'data-cell': String(i)});
    const bar = el('div', {class: 'panebar'});
    const view = el('div', {class: 'paneview'});
    box.append(bar, view);
    const cell = {i, uid: uid || ('c' + Math.random().toString(36).slice(2, 9)),
                  pane, project: project || null, box, bar, view,
                  history: [{pane, project: project || null}], historyAt: 0,
                  impl: null, root: null, offs: [], zooms: [], mounts: 0};
    box.addEventListener('pointerdown', () => setActive(cell.i), true);
    return cell;
  }

  function setActive(i) {
    if (state.cells[i] && minned(state.cells[i])) { minimize(state.cells[i], false); return; }
    if (i === state.active) return;
    state.active = Math.min(i, state.cells.length - 1);
    state.cells.forEach(c => c.box.classList.toggle('active',
      c.i === state.active && state.cells.length > 1));
    S.syncChrome(); S.writeRoute();
  }

  function rememberCell(cell) {
    if (!cell) return;
    const cur = {pane: cell.pane, project: cell.project || null};
    const hist = cell.history || (cell.history = []);
    const at = Number.isInteger(cell.historyAt) ? cell.historyAt : hist.length - 1;
    const prev = hist[at];
    if (prev && prev.pane === cur.pane && prev.project === cur.project) return;
    hist.splice(at + 1);
    hist.push(cur);
    if (hist.length > 60) hist.shift();
    cell.historyAt = hist.length - 1;
    buildBar(cell);
  }

  function travelCell(cell, step) {
    if (!cell || !cell.history) return;
    const to = cell.historyAt + step;
    if (to < 0 || to >= cell.history.length) return;
    cell.historyAt = to;
    const dest = cell.history[to];
    cell.pane = dest.pane; cell.project = dest.project || null;
    S.mountCell(cell); S.syncChrome(); S.saveLayout(); S.writeRoute();
  }

  function setCellPane(i, pane) {
    const c = state.cells[i]; if (!c || c.pane === pane) return;
    c.pane = pane;
    rememberCell(c);
    S.mountCell(c);
    S.syncChrome(); S.saveLayout(); S.writeRoute();
  }

  function setCellProject(i, pid, viaFollow) {
    const c = state.cells[i]; if (!c) return;
    if (!viaFollow) c.follow = null;
    const next = pid || cellProject(c);
    if (!knownProject(next)) return;
    if (next === c.project) { if (!viaFollow) buildBar(c); return; }
    c.project = next;
    if (!viaFollow) rememberCell(c);
    S.mountCell(c);
    S.syncChrome(); S.saveLayout(); S.writeRoute();
    followersOf(c).forEach(f => setCellProject(f.i, c.project, true));
  }
  const mount = id => setCellPane(state.active, id);

  /* ── strip sizing, slot memory & minimize strips ── */
  const evenSizes = n => Array.from({length: n}, () => 100 / n);
  function sizesNow() {
    const n = state.cells.length;
    if (!state.sizes || state.sizes.length !== n ||
        state.sizes.some(v => !(v > 0))) state.sizes = evenSizes(n);
    return state.sizes;
  }

  function pickPane(taken) {
    const ids = state.panes.map(p => p.id);
    if (ids.includes('agent')) return 'agent';
    const order = ['agent', 'reader', 'figures'];
    return order.find(p => ids.includes(p) && !taken.includes(p)) ||
           ids.find(p => !taken.includes(p)) || ids[0];
  }

  function newPaneDefaults() {
    const pane = state.panes.some(p => p.id === NEW_PANE) ? NEW_PANE
      : pickPane(state.cells.map(x => x.pane));
    const project = state.projects.some(p => p.id === NEW_PROJECT) ? NEW_PROJECT
      : cellProject(activeCell());
    return {pane, project};
  }

  function forgetCell(i) {
    const pre = 'wb.pane:', mid = ':' + i + ':';
    const agentPre = 'wb-agent-key:' + WINSLOT + ':', agentEnd = ':' + i;
    try {
      for (const k of Object.keys(localStorage))
        if ((k.startsWith(pre) && k.includes(mid)) ||
            (k.startsWith(agentPre) && k.endsWith(agentEnd))) localStorage.removeItem(k);
    } catch (_) {}
  }

  const shut = new Map();
  function refileCells(old) {
    const order = state.cells.map(c => old.indexOf(c));
    try {
      const lim = Math.max(-1, ...order);
      const rows = Object.keys(localStorage).map(k => /^(wb\.pane:[^:]+:)(\d+)(:.+)$/.exec(k)).filter(m => m && +m[2] <= lim)
        .map(m => [m, localStorage.getItem(m[0])]);
      rows.forEach(([m]) => localStorage.removeItem(m[0]));
      old.forEach((c, i) => { if (!order.includes(i)) { shut.set(c.uid, rows.filter(([m]) => +m[2] === i)); if (shut.size > 40) shut.delete(shut.keys().next().value); } });
      rows.forEach(([m, v]) => { const j = order.indexOf(+m[2]); if (j >= 0) localStorage.setItem(m[1] + j + m[3], v); });
      state.cells.forEach((c, j) => { if (order[j] < 0) (shut.get(c.uid) || []).forEach(([m, v]) => localStorage.setItem(m[1] + j + m[3], v)); });
    } catch (_) {}
    state.cells.forEach((c, j) => { c.i = j; c.box.dataset.cell = String(j); });
  }

  const MIN_KEY = 'wb.cells.min';
  const MIN_REPLY = 'wb.cells.minreply';
  const minSet = new Set(LS.json(MIN_KEY, []));
  const minReply = new Set(LS.json(MIN_REPLY, []));
  const minned = c => minSet.has(c.uid) && state.cells.length > 1 && mergedBar(c);
  const minSave = () => {
    LS.put(MIN_KEY, [...minSet].slice(-50));
    LS.put(MIN_REPLY, [...minReply].slice(-50));
  };
  function minHold() {
    const drop = c => { if (c && minSet.delete(c.uid)) { minReply.delete(c.uid); minSave(); } };
    if (state.cells.length === 1) drop(state.cells[0]);
    else if (state.cells.length && state.cells.every(minned)) drop(state.cells[state.active] || state.cells[0]);
    const a = state.cells[state.active];
    if (a && minned(a)) {
      const next = state.cells.find(c => !minned(c));
      if (next) setActive(next.i);
    }
  }
  function minimize(cell, on) {
    if (on && state.cells.filter(c => c !== cell && !minned(c)).length < 1) return;
    if (on) cell.box.style.setProperty('--minw', cell.box.getBoundingClientRect().width + 'px');
    if (on) minSet.add(cell.uid); else minSet.delete(cell.uid);
    minReply.delete(cell.uid);
    minSave();
    if (on && cell.i === state.active) {
      const next = state.cells.find(c => !minned(c) && c !== cell);
      if (next) setActive(next.i);
    }
    if (!on) setActive(cell.i);
    renderLayout();
  }
  function paintStrips() {
    let any = false;
    const open = state.cells.filter(c => !minned(c));
    state.cells.forEach(c => {
      c.box.classList.toggle('lastopen', open.length === 1 && open[0] === c);
      if (!minned(c)) { if (c.strip) { c.strip.remove(); c.strip = null; } return; }
      any = true;
      if (!c.strip) {
        c.strip = el('button', {class: 'wbstrip', type: 'button', 'aria-label': 'bring this pane back',
          onclick: () => minimize(c, false)}, el('i'), el('span'));
        c.stripSince = Date.now();
        c.box.append(c.strip);
      }
      const pane = c.box.querySelector('.agentpane');
      const name = (c.box.querySelector('.agent-title') || {}).textContent || c.pane;
      if (c.strip.lastChild.textContent !== name) c.strip.lastChild.textContent = name;
      if (pane && +pane.dataset.need > c.stripSince && !minReply.has(c.uid)) { minReply.add(c.uid); minSave(); }
      const st = minReply.has(c.uid) ? 'need' : pane && (pane.dataset.running === '1' || pane.dataset.work === '1') ? 'run' : 'idle';
      c.strip.dataset.s = st;
      const tip = name + ({need: ' · needs you', run: ' · working', idle: ' · idle, nothing for you'})[st];
      if (c.strip.title !== tip) c.strip.title = tip;
    });
    clearTimeout(state.stripT);
    if (any && !document.hidden) state.stripT = setTimeout(paintStrips, 1500);
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden && minSet.size) paintStrips(); });

  /* ── row rendering, divider drag, add/close/move & pointer reorder ── */
  function renderLayout() {
    const main = $('#main'); if (!main) return;
    minHold();
    const sz = sizesNow();
    main.querySelectorAll(':scope > .wbdiv').forEach(d => d.remove());
    document.body.classList.remove('resizing');
    if (state.drop && state.drop.parentNode) state.drop.remove();
    const kids = Array.from(main.children);
    const moveIntact = typeof main.moveBefore === 'function';
    let at = 0;
    const keep = [];
    state.cells.forEach(c => {
      if (kids[at] === c.box) { at++; return; }
      if (!c.box.isConnected || moveIntact) return;
      c.box.querySelectorAll('*').forEach(n => {
        if (n.scrollTop || n.scrollLeft) keep.push([n, n.scrollTop, n.scrollLeft]);
      });
    });
    let ref = main.firstChild;
    state.cells.forEach((c, i) => {
      c.box.style.flex = minned(c) ? '0 0 34px' : `${sz[i]} 1 0px`;
      c.box.classList.toggle('min', minned(c));
      if (c.box === ref) ref = ref.nextSibling;
      else if (moveIntact && c.box.parentNode === main) main.moveBefore(c.box, ref);
      else main.insertBefore(c.box, ref);
    });
    while (ref) { const nx = ref.nextSibling; ref.remove(); ref = nx; }
    state.cells.forEach((c, i) => { if (i && !minned(c) && !minned(state.cells[i - 1])) main.insertBefore(divider(i - 1), c.box); });
    paintStrips();
    if (!state.drop) state.drop = el('div', {class: 'wbdrop', hidden: true});
    main.append(state.drop);
    keep.forEach(([n, t, l]) => { if (n.scrollTop !== t) n.scrollTop = t;
                                  if (n.scrollLeft !== l) n.scrollLeft = l; });
    if (state.cells.length && !(state.active >= 0 && state.active < state.cells.length))
      state.active = 0;
    state.cells.forEach(c => c.box.classList.toggle('active',
      c.i === state.active && state.cells.length > 1));
    document.body.classList.toggle('split', state.cells.length > 1);
  }

  function divider(k) {
    const d = el('div', {class: 'wbdiv', title: 'drag to resize · double-click to even out'});
    let dragging = false, start = 0, aStart = 0, bStart = 0, px = 0;
    d.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      const ca = state.cells[k], cb = state.cells[k + 1];
      if (!ca || !cb) return;
      px = ca.box.getBoundingClientRect().width + cb.box.getBoundingClientRect().width;
      if (px <= 0) return;
      const sz = sizesNow();
      dragging = true; start = e.clientX; aStart = sz[k]; bStart = sz[k + 1];
      try { d.setPointerCapture(e.pointerId); } catch (_) {}
      d.classList.add('on');
      document.body.classList.add('resizing');
      e.preventDefault();
    });
    d.addEventListener('pointermove', e => {
      if (!dragging || !state.sizes || !state.cells[k] || !state.cells[k + 1]) return;
      const sz = state.sizes, pair = aStart + bStart;
      const delta = (e.clientX - start) / px * pair;
      const min = Math.min(pair / 3, Math.max(pair * 0.08, 120 / px * pair));
      const a = Math.max(min, Math.min(pair - min, aStart + delta));
      sz[k] = a; sz[k + 1] = pair - a;
      state.cells[k].box.style.flex = `${sz[k]} 1 0px`;
      state.cells[k + 1].box.style.flex = `${sz[k + 1]} 1 0px`;
    });
    const stop = e => {
      if (!dragging) return;
      dragging = false; d.classList.remove('on');
      document.body.classList.remove('resizing');
      try { d.releasePointerCapture(e.pointerId); } catch (_) {}
      S.saveLayout(); S.writeRoute();
    };
    d.addEventListener('pointerup', stop);
    d.addEventListener('pointercancel', stop);
    d.addEventListener('lostpointercapture', stop);
    d.addEventListener('dblclick', () => {
      state.sizes = evenSizes(state.cells.length);
      renderLayout(); S.saveLayout(); S.writeRoute();
    });
    return d;
  }

  function addCell(pane, project) {
    const def = newPaneDefaults();
    if (project && knownProject(project)) def.project = project;
    if (state.solo) return popOut(pane || def.pane, def.project);
    if (state.cells.length >= MAXCELLS)
      return S.toast(`${MAXCELLS} panes in one window is the limit — pop one out instead`);
    forgetCell(state.cells.length);
    const c = newCell(state.cells.length, pane || def.pane, def.project);
    state.cells.push(c);
    state.sizes = null;
    state.active = c.i;
    S.mountCell(c);
    state.cells.forEach(x => buildBar(x));
    renderLayout(); S.syncChrome(); S.saveLayout(); S.writeRoute();
    if (c.impl && c.impl.focusNow) c.impl.focusNow();
    return c;
  }

  function closeCell(i) {
    if (state.cells.length <= 1) return;
    const gone = state.cells[i]; if (!gone) return;
    if (minSet.has(gone.uid)) minimize(gone, false);
    S.unmountCell(gone); gone.box.remove();
    const old = state.cells.slice();
    state.cells.splice(i, 1);
    state.cells.forEach(c => { if (c.follow === gone) { c.follow = null; buildBar(c); tellFollow(c); } });
    refileCells(old);
    state.sizes = null;
    state.active = Math.max(0, Math.min(state.active > i ? state.active - 1 : state.active,
                                        state.cells.length - 1));
    state.cells.forEach(c => buildBar(c));
    renderLayout(); S.syncChrome(); S.saveLayout(); S.writeRoute();
  }

  function moveCell(from, to) {
    to = Math.max(0, Math.min(state.cells.length - 1, to));
    if (from === to || !state.cells[from]) return false;
    const sz = sizesNow().slice(), old = state.cells.slice();
    const [c] = state.cells.splice(from, 1);
    state.cells.splice(to, 0, c);
    const [w] = sz.splice(from, 1);
    sz.splice(to, 0, w);
    state.sizes = sz;
    refileCells(old);
    state.active = to;
    state.cells.forEach(x => buildBar(x));
    renderLayout(); S.syncChrome(); S.saveLayout(); S.writeRoute();
    return true;
  }

  function showDrop(rects, from, to) {
    const d = state.drop; if (!d) return;
    if (to === from) return void (d.hidden = true);
    const main = $('#main'), m = main.getBoundingClientRect(), wz = main.currentCSSZoom || 1;
    const x = to < from ? rects[to].left : rects[to].right;
    d.style.left = Math.max(1, Math.min(m.width / wz - 3, (x - m.left) / wz - 1)) + 'px';
    d.hidden = false;
  }
  const hideDrop = () => { if (state.drop) state.drop.hidden = true; };

  function startReorder(e, cell) {
    if (e.button !== 0 || state.solo || state.cells.length < 2) return;
    if (e.target.closest && e.target.closest('select,button,input,a,[role=button]')) return;
    const bar = cell.bar, x0 = e.clientX;
    let live = false, rects = null;
    const from = cell.i;
    let to = from;
    try { bar.setPointerCapture(e.pointerId); } catch (_) {}

    const move = ev => {
      const dx = ev.clientX - x0;
      if (!live) {
        if (Math.abs(dx) < 5) return;
        live = true;
        rects = state.cells.map(c => c.box.getBoundingClientRect());
        cell.box.classList.add('moving');
        document.body.classList.add('reordering');
      }
      if (!rects || !rects[from]) return;
      cell.box.style.transform = `translateX(${dx / (cell.box.currentCSSZoom || 1)}px)`;
      const cx = rects[from].left + rects[from].width / 2 + dx;
      to = from;
      rects.forEach((r, j) => {
        const mid = r.left + r.width / 2;
        if (j < from && cx < mid) to = Math.min(to, j);
        if (j > from && cx > mid) to = Math.max(to, j);
      });
      showDrop(rects, from, to);
    };
    let ended = false;
    const end = ev => {
      if (ended) return;
      ended = true;
      bar.removeEventListener('pointermove', move);
      bar.removeEventListener('pointerup', end);
      bar.removeEventListener('pointercancel', end);
      bar.removeEventListener('lostpointercapture', end);
      try { bar.releasePointerCapture(ev.pointerId); } catch (_) {}
      cell.box.style.transform = '';
      cell.box.classList.remove('moving');
      document.body.classList.remove('reordering');
      hideDrop();
      if (live) { ev.preventDefault(); moveCell(from, to); }
    };
    bar.addEventListener('pointermove', move);
    bar.addEventListener('pointerup', end);
    bar.addEventListener('pointercancel', end);
    bar.addEventListener('lostpointercapture', end);
  }

  function wireHeadReorder(cell, head) {
    if (head._wbReorder) return;
    head._wbReorder = true;
    head.addEventListener('pointerdown', e => {
      if (e.target.closest && e.target.closest('.panebar')) return;
      startReorder(e, cell);
    });
  }

  /* ── per-cell pane bar & docking ── */
  const MERGED = new Set(['agent']);
  const NARROW = matchMedia('(max-width:760px), (pointer:coarse) and (max-width:1080px)');
  const mergedBar = cell => MERGED.has(cell.pane) && !state.solo && !NARROW.matches;
  NARROW.addEventListener('change', () => { state.cells.forEach(buildBar); renderLayout(); });

  function buildBar(cell) {
    const bar = cell.bar;
    clear(bar);
    const merged = mergedBar(cell);
    bar.classList.toggle('barMerged', merged);
    bar.style.display = '';
    bar.classList.toggle('soloBar', state.solo);
    bar.classList.toggle('handle', !state.solo && state.cells.length > 1);
    bar.draggable = false;
    if (!bar._wired) {
      bar._wired = true;
      bar.addEventListener('dragstart', e => e.preventDefault());
      bar.addEventListener('pointerdown', e => startReorder(e, cell));
    }
    if (!state.solo && state.cells.length > 1) {
      const go = d => setActive((state.active + d + state.cells.length) % state.cells.length);
      const step = (label, d, title) => el('button', {class: 'mini barStep', title,
        onpointerdown: e => e.stopPropagation(),
        onclick: e => { e.stopPropagation(); go(d); }}, label);
      bar.append(el('span', {class: 'barStack'},
        step('‹', -1, 'previous pane'),
        el('span', {class: 'barStackN'}, (cell.i + 1) + '/' + state.cells.length),
        step('›', 1, 'next pane')));
    }
    const hist = cell.history || [];
    const hat = Number.isInteger(cell.historyAt) ? cell.historyAt : hist.length - 1;
    const historyButton = (icon, step, title, disabled) => el('button', {
      class: 'barIcon barHistory', title, 'aria-label': title, html: icon, disabled,
      onpointerdown: e => e.stopPropagation(),
      onclick: e => { e.stopPropagation(); travelCell(cell, step); },
    });
    if (!merged) bar.append(historyButton(ICON.left, -1, 'back to previous pane', hat <= 0),
                            historyButton(ICON.right, 1, 'forward to next pane', hat >= hist.length - 1));
    const spec = state.panes.find(p => p.id === cell.pane) || {};
    if (!merged) bar.append(el('span', {class: 'barTitle', title: spec.hint || ''}, spec.title || cell.pane));
    if (!merged) bar.append(el('span', {class: 'grow'}));

    if (state.solo) {
      bar.append(
        el('button', {class: 'barIcon', title: 'zoom out', 'aria-label': 'zoom out',
          html: ICON.zoomOut, onclick: () => setZoom(state.zoom - 0.1)}),
        el('button', {class: 'barIcon', title: 'zoom in', 'aria-label': 'zoom in',
          html: ICON.zoomIn, onclick: () => setZoom(state.zoom + 0.1)}),
        el('button', {class: 'barIcon', title: 'open the full workbench',
          'aria-label': 'open the full workbench', html: ICON.home,
          onclick: () => window.open('/#' + cellProject(cell) + '/' + cell.pane, 'wb-main')}));
    } else {
      bar.append(
        ...(merged ? [el('button', {class: 'barIcon barMin', title: 'minimize this pane to a strip',
          'aria-label': 'minimize this pane', html: ICON.minimize, onclick: () => minimize(cell, true)})] : []),
        ...(cell.pane === 'agent' ? [] : [el('button', {class: 'barIcon barPop', title: 'pop this pane out into its own window',
          'aria-label': 'pop out', html: ICON.popout,
          onclick: () => popOut(cell.pane, cellProject(cell), {from: cell})})]),
        el('button', {class: 'barIcon barClose', title: 'close this pane  (drag this bar to reorder)',
          'aria-label': 'close this pane', html: ICON.closeGap,
          onclick: () => closeCell(cell.i)}));
    }
  }

  /* ── pop-out windows, multi-monitor placement & zoom ── */
  let screenDetails = null;
  function winKey(pane, project) { return 'wb-' + pane + '-' + (project || 'follow'); }
  function windowsList() { return LS.json('wb-windows', []); }
  function rememberWindow(w) {
    if (!w || !w.key) return;
    const all = windowsList().filter(x => x.key !== w.key);
    all.push(w); LS.put('wb-windows', all.slice(-12));
    S.syncChrome();
  }
  function rememberedGeom(key) {
    const w = windowsList().find(x => x.key === key);
    return w && w.w ? {x: w.x, y: w.y, w: w.w, h: w.h} : null;
  }
  function defaultGeom(pane, screen) {
    const scr = window.screen || {};
    const s = screen || (screenDetails && screenDetails.currentScreen) || {
      availLeft: scr.availLeft || 0, availTop: scr.availTop || 0,
      availWidth: scr.availWidth || 1280, availHeight: scr.availHeight || 800};
    const sx = s.availLeft !== undefined ? s.availLeft : (s.left || 0);
    const sy = s.availTop !== undefined ? s.availTop : (s.top || 0);
    const sw = s.availWidth || s.width || 1280, sh = s.availHeight || s.height || 800;
    const narrow = pane === 'runs';
    const w = narrow ? Math.min(460, sw - 40) : Math.min(1100, Math.round(sw * 0.62));
    const h = Math.min(narrow ? sh - 90 : 900, sh - 60);
    return {x: narrow ? sx + sw - w - 24 : sx + Math.round((sw - w) / 2), y: sy + 30, w, h};
  }
  function popOut(pane, project, opts = {}) {
    const cur = activeCell();
    pane = pane || (cur && cur.pane);
    if (!pane) return null;
    project = project || cellProject(cur);
    const key = opts.key || winKey(pane, project);
    let agentSession = '';
    if (opts.from && opts.from.pane === 'agent') {
      const sk = opts.from.agentKey ||
                 LS.get(agentKey(cellProject(opts.from), opts.from.uid), null) ||
                 LS.get(agentKey(cellProject(opts.from), opts.from.i), null);
      if (sk) {
        agentSession = sk;
        LS.put('wb-agent-adopt', {session: sk, project: cellProject(opts.from), targetWindowKey: key, at: Date.now()});
      }
    }
    const pin = true;
    const url = location.origin + '/#' + project + '/' + pane +
      '?solo=1&pin=1&k=' + encodeURIComponent(key) +
      (agentSession ? '&agent=' + encodeURIComponent(agentSession) : '');
    const g = opts.geom || rememberedGeom(key) || defaultGeom(pane, opts.screen);
    const feat = `popup=yes,width=${Math.round(g.w)},height=${Math.round(g.h)},left=${Math.round(g.x)},top=${Math.round(g.y)}`;
    let w = null;
    try { w = window.open(url, key, feat); } catch (_) {}
    if (!w || w.closed) {
      if (!opts.quiet) S.toast('The browser blocked that window — allow pop-ups for ' + location.host + ', then try again', 6000);
      return null;
    }
    try { w.focus(); } catch (_) {}
    rememberWindow({key, pane, project, pin, ...g});
    return w;
  }
  function reopenWindows() {
    const ids = state.panes.map(p => p.id);
    const all = windowsList().filter(w => w && w.key && ids.includes(w.pane));
    if (!all.length) return S.toast('no popped-out windows remembered yet');
    let ok = 0;
    all.forEach(w => {
      if (popOut(w.pane, w.project, {pin: w.pin, key: w.key, quiet: true,
                                     geom: {x: w.x, y: w.y, w: w.w, h: w.h}})) ok++;
    });
    S.toast(ok === all.length
      ? `reopened ${ok} window${ok === 1 ? '' : 's'}`
      : `opened ${ok} of ${all.length}. The browser only allows several windows from one click when pop-ups are allowed for ${location.host} — allow them and click again, or pop the rest out one at a time.`, 8000);
    return ok;
  }
  async function askScreens() {
    if (!('getScreenDetails' in window)) {
      S.toast('this browser has no Window Management API — using plain window placement');
      return null;
    }
    try {
      const next = await window.getScreenDetails();
      if (next !== screenDetails) {
        screenDetails = next;
        if (screenDetails.addEventListener) screenDetails.addEventListener('screenschange', () => S.syncChrome());
      }
      S.toast(`monitor placement enabled — ${screenDetails.screens.length} screen(s)`);
      return screenDetails;
    } catch (_) {
      S.toast('monitor placement not permitted — pop-outs still work, just unplaced');
      return null;
    }
  }
  function screens() {
    if (!screenDetails) return null;
    return screenDetails.screens.map((s, i) => ({
      i, label: s.label || `Screen ${i + 1}`, x: s.availLeft, y: s.availTop,
      w: s.availWidth, h: s.availHeight, primary: s.isPrimary,
      current: s === screenDetails.currentScreen, _s: s}));
  }
  const zoomKey = () => 'wb-zoom-' + (state.solo ? 'solo:' + ((activeCell() || {}).pane || 'agent') : 'main');
  function setZoom(z, quiet) {
    if (!Number.isFinite(z)) return;
    state.zoom = Math.max(0.6, Math.min(2, Math.round(z * 20) / 20));
    document.documentElement.style.setProperty('--z', String(state.zoom));
    LS.set(zoomKey(), String(state.zoom));
    if (state.booted) S.saveLayout();
    if (!quiet && Math.abs(state.zoom - 1) > 0.001) S.toast('zoom ' + Math.round(state.zoom * 100) + '%');
  }
  function soloWiring() {
    const report = () => {
      const cur = activeCell(); if (!cur) return;
      S.send({t: 'geom', w: {key: state.winKey || winKey(cur.pane, cellProject(cur)),
        pane: cur.pane, project: cellProject(cur), pin: state.pinned,
        x: window.screenX, y: window.screenY, w: window.outerWidth, h: window.outerHeight}});
    };
    let t = null;
    window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(report, 700); });
    window.addEventListener('pagehide', report);
    setTimeout(report, 1200);
  }

  Object.assign(S, {
    MAXCELLS, NEW_PANE, NEW_PROJECT,
    cellProject, knownProject, activeCell, setProject, followersOf, tellFollow, setBarNote,
    newCell, setActive, rememberCell, travelCell, setCellPane, setCellProject, mount,
    evenSizes, sizesNow, pickPane, newPaneDefaults, forgetCell, refileCells,
    minSet, minReply, minned, minHold, minimize, paintStrips,
    renderLayout, divider, addCell, closeCell, moveCell, startReorder, wireHeadReorder, showDrop, hideDrop,
    MERGED, NARROW, mergedBar, buildBar,
    winKey, windowsList, rememberWindow, rememberedGeom, defaultGeom,
    popOut, reopenWindows, askScreens, screens, zoomKey, setZoom, soloWiring,
  });
})();
