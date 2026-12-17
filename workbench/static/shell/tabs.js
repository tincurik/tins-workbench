/* Workbench shell — pane mount/unmount lifecycle, URL hash routing, workspace tabs & keyboard shortcuts. */
(() => {
  'use strict';

  const S = (window.__WBshell = window.__WBshell || {});
  const {LS, state, el, clear, qs, safeDecode, zoomable, WBH, WTAB, MIGRATE, agentKey, onPhone, http, bus, send, freshSrc, giveDrafts} = S;

  /* ── per-panel memory ── */
  function paneState(pane, ctx) {
    const project = (ctx && ctx.project) || S.cellProject(S.activeCell());
    const k = () => 'wb.pane:' + pane + ':' + ((ctx && ctx.cell) || 0) + ':' + project;
    return {
      get() { return LS.json(k(), {}); },
      set(v) { LS.put(k(), v || {}); },
      merge(v) { const o = this.get(); Object.assign(o, v); this.set(o); },
    };
  }

  /* ── pane instances & per-cell API ── */
  const registry = {};
  const registerPane = (id, impl) => { registry[id] = impl; };
  const READS = new WeakMap();
  const LIFE = new WeakMap();
  const endReads = impl => { const f = impl && READS.get(impl); if (f) f(); };

  function paneAPI(cell, capture) {
    const api = Object.create(S.PUB);
    const project = S.cellProject(cell);
    Object.defineProperty(api, 'project', {value: project, enumerable: true});
    const reads = new AbortController(), kids = [];
    const life = capture.life = {parked: false};
    api.get = (p, params, opts) => http(p, {params, project, signal: reads.signal, ...opts});
    capture.abort = () => { reads.abort(); kids.splice(0).forEach(f => f()); };
    api.post = (p, body) => http(p, {body: body || {}, project});
    api.setProject = pid => S.setCellProject(cell.i, pid);
    api.registerPane = (id, impl) => capture(impl);
    api.popOut = opts => S.popOut(cell.pane, S.cellProject(cell), opts);
    api.bus = {
      emit: bus.emit,
      on(topic, fn) { const off = bus.on(topic, fn); (life.parked && cell.parked ? cell.parked.offs : cell.offs).push(off); return off; },
    };
    api.zoomable = (t, o) => { const z = zoomable(t, o); (life.parked && cell.parked ? cell.parked.zooms : cell.zooms).push(z); return z; };
    api.cell = {
      index: cell.i, key: cell.uid, solo: state.solo,
      note: (text, title) => { if (!life.parked) S.setBarNote(cell, text, title); },
      dock: target => {
        if (life.parked || !S.mergedBar(cell) || !target) return false;
        cell.dockAt = target;
        target.append(cell.bar); cell.bar.classList.add('docked');
        S.wireHeadReorder(cell, target); return true;
      },
      bindAgent: key => {
        cell.agentKey = key || null; tabSave();
        window.dispatchEvent(new CustomEvent('wb:agent-bound', {detail: {key, cell: cell.i}}));
      },
      get project() { return cell.project || null; },
      get width() { return cell.view.clientWidth; },
      get follows() {
        const t = cell.follow;
        return t && state.cells.includes(t) ? {pane: t.pane, index: t.i, agentKey: t.agentKey || null} : null;
      },
      get followers() {
        return state.cells.filter(x => x.follow === cell)
          .map(x => ({pane: x.pane, index: x.i, agentKey: x.agentKey || null}));
      },
      get projectAgents() {
        return state.cells.filter(x => x !== cell && x.agentKey && S.cellProject(x) === S.cellProject(cell))
          .map(x => x.agentKey);
      },
    };
    api.goTo = (pane, proj) => goTo(pane, proj, cell.i);
    api.subpane = async (id, root) => {
      await freshSrc(id);
      if (reads.signal.aborted || !root.isConnected) return {impl: null, unmount() { clear(root); }};
      const impl = instantiate(id, cell);
      if (impl && READS.get(impl)) kids.push(READS.get(impl));
      const spec = state.panes.find(p => p.id === id);
      if (!impl) {
        root.append(el('div', {class: 'warn'}, `Pane "${id}" has no client module.`));
        return {impl: null, unmount() { clear(root); }};
      }
      root.classList.add('pane'); if (impl.full) root.classList.add('full');
      root.dataset.subpane = id;
      let stopped = false;
      const unmount = () => {
        if (stopped) return;
        stopped = true;
        if (impl.unmount) { try { impl.unmount(); } catch (e) { console.error(e); } }
        endReads(impl);
        clear(root);
      };
      kids.push(unmount);
      try {
        await impl.mount(root, {project: S.cellProject(cell), spec, get cell() { return cell.i; },
                                cellKey: cell.uid, solo: state.solo, embedded: true});
      } catch (e) {
        if (!reads.signal.aborted && root.isConnected) {
          console.error(e);
          root.append(el('div', {class: 'warn'}, 'Pane crashed: ' + ((e && e.message) || e)));
        }
      }
      if (reads.signal.aborted || !root.isConnected) { unmount(); return {impl: null, unmount() {}}; }
      return {impl, unmount};
    };
    return api;
  }

  function instantiate(id, cell) {
    const src = state.src[id];
    if (!src) return registry[id] || null;
    let captured = null;
    const capture = i => { captured = i; };
    try {
      new Function('WB', src + `\n//# sourceURL=/static/panes/${id}.js`)(paneAPI(cell, capture));
    } catch (e) {
      console.error(`pane ${id} failed to evaluate`, e);
      return null;
    }
    if (captured && capture.abort) READS.set(captured, capture.abort);
    if (captured && capture.life) LIFE.set(captured, capture.life);
    return captured;
  }

  /* ── mount / unmount / park / scroll memory ── */
  const PARK = new Set(['agent']);
  const canPark = () => !onPhone();

  function teardown(o) {
    if (o.impl && o.impl.unmount) { try { o.impl.unmount(); } catch (e) { console.error(e); } }
    endReads(o.impl);
    o.offs.forEach(f => { try { f(); } catch (_) {} });
    o.zooms.forEach(z => { try { z.destroy(); } catch (_) {} });
  }
  function dropParked(cell) {
    const p = cell.parked; if (!p) return;
    cell.parked = null; teardown(p); p.view.remove();
  }
  function unmountCell(cell, keepParked) {
    cell.mountTok = (cell.mountTok || 0) + 1;
    if (!keepParked) dropParked(cell);
    teardown(cell);
    Object.assign(cell, {offs: [], zooms: [], impl: null, root: null, mounted: null, dockAt: null});
    clear(cell.view);
    if (cell.bar.parentNode !== cell.box) cell.box.prepend(cell.bar);
    cell.bar.classList.remove('docked');
  }
  function parkCell(cell) {
    dropParked(cell);
    cell.mountTok = (cell.mountTok || 0) + 1;
    const life = LIFE.get(cell.impl);
    if (life) life.parked = true;
    if (cell.bar.parentNode !== cell.box) cell.box.prepend(cell.bar);
    cell.bar.classList.remove('docked');
    const view = cell.view, fresh = el('div', {class: 'paneview'});
    view.classList.add('parked');
    cell.box.insertBefore(fresh, view);
    cell.parked = {pane: cell.mounted, shown: cell.shown, impl: cell.impl, root: cell.root, view, offs: cell.offs,
                   zooms: cell.zooms, dockAt: cell.dockAt, agentKey: cell.agentKey || null};
    Object.assign(cell, {view: fresh, impl: null, root: null, mounted: null, dockAt: null, offs: [], zooms: [],
                         agentKey: null});
  }
  function resumeCell(cell) {
    const p = cell.parked;
    cell.parked = null;
    unmountCell(cell, true);
    cell.view.remove();
    p.view.classList.remove('parked');
    Object.assign(cell, {view: p.view, impl: p.impl, root: p.root, mounted: p.pane, shown: p.shown, offs: p.offs,
                         zooms: p.zooms, agentKey: p.agentKey});
    const life = LIFE.get(p.impl);
    if (life) life.parked = false;
    S.buildBar(cell);
    if (p.dockAt && p.dockAt.isConnected && S.mergedBar(cell)) {
      p.dockAt.append(cell.bar); cell.bar.classList.add('docked'); cell.dockAt = p.dockAt;
      S.wireHeadReorder(cell, p.dockAt);
    }
    if (p.impl && p.impl.resume) { try { p.impl.resume(); } catch (e) { console.error(e); } }
  }

  async function mountCell(cell) {
    const id = cell.pane;
    if (cell.parked && cell.parked.pane === id) {
      if (cell.parked.shown === S.cellProject(cell) && cell.mounted !== id) return resumeCell(cell);
      dropParked(cell);
    }
    if (cell.impl && cell.mounted !== id && PARK.has(cell.mounted) && canPark()) parkCell(cell);
    else unmountCell(cell, true);
    const spec = state.panes.find(p => p.id === id);
    S.buildBar(cell);
    const tok = cell.mountTok;
    const current = () => cell.mountTok === tok && cell.pane === id;
    if (!(id === 'agent' && state.src[id])) {
      await freshSrc(id);
      if (!current()) return;
    }
    const impl = instantiate(id, cell);
    const full = !!(impl && impl.full);
    cell.view.className = 'paneview' + (full ? ' full' : '');
    const root = el('div', {class: 'pane' + (full ? ' full' : '')});
    cell.view.append(root);
    cell.root = root; cell.impl = impl; cell.mounted = id;
    cell.shown = S.cellProject(cell);
    cell.mounts++; state.mounts++;
    if (!impl) {
      root.append(el('div', {class: 'warn'},
        spec && spec.broken
          ? `Pane "${id}" failed to load on the server — see the console log.`
          : `Pane "${id}" has no client module.`));
      return;
    }
    try {
      await impl.mount(root, {project: S.cellProject(cell), spec,
                              get cell() { return cell.i; }, cellKey: cell.uid, solo: state.solo,
                              popOutSelf: state.solo ? null : () => S.popOut(cell.pane, S.cellProject(cell), {from: cell})});
    } catch (e) {
      if (!current()) return;
      console.error(e);
      root.append(el('div', {class: 'warn'}, 'Pane crashed: ' + ((e && e.message) || e)));
    }
    if (!current()) return;
    if (id !== 'agent' && id !== 'reader') keepScroll(cell, id);
    giveDrafts(cell);
  }

  function keepScroll(cell, id) {
    const root = cell.root, proj = cell.shown;
    const memAt = () => paneState(id, {cell: cell.i, project: proj});
    const was = memAt().get();
    let t = null, retry = null, live = null, restoring = false, stopped = false;
    const managed = node => node && (node.closest('[data-scroll-managed]') || node.querySelector('[data-scroll-managed]'));
    const idOf = n => (n === root ? ':root'
      : n === cell.view ? ':view'
      : (String(n.className || '').trim().split(/\s+/)[0] || ''));
    const write = () => {
      if (!live || !live.isConnected || restoring || managed(live)) return;
      if (live.scrollHeight <= live.clientHeight + 4) return;
      const sel = idOf(live);
      const nth = sel && sel[0] !== ':' ? [...root.querySelectorAll('.' + CSS.escape(sel))].indexOf(live) : 0;
      memAt().merge({scroll: Math.round(live.scrollTop), sh: Math.round(live.scrollHeight), sel, nth: Math.max(0, nth)});
    };
    const onScroll = e => {
      const n = e.target;
      if (!n || n === document || !n.scrollHeight || managed(n)) return;
      live = n; clearTimeout(t); t = setTimeout(write, 250);
    };
    const scroller = cell.view;
    scroller.addEventListener('scroll', onScroll, {capture: true, passive: true});
    const hide = () => write();
    window.addEventListener('pagehide', hide);
    cell.offs.push(() => {
      clearTimeout(t); clearTimeout(retry); stopped = true; write();
      scroller.removeEventListener('scroll', onScroll, {capture: true});
      window.removeEventListener('pagehide', hide);
    });
    if (!was.scroll || !was.sel) return;
    const find = () => was.sel === ':root' ? root
      : was.sel === ':view' ? cell.view
      : root.querySelectorAll('.' + CSS.escape(was.sel))[was.nth || 0] || root.querySelector('.' + CSS.escape(was.sel));
    let n = 0;
    restoring = true;
    const KEYS = /^(Arrow(Up|Down)|Page(Up|Down)|Home|End| )$/;
    const yours = e => { if (e.type !== 'keydown' || KEYS.test(e.key)) done(); };
    const HANDS = ['wheel', 'touchstart', 'pointerdown'];
    const done = () => {
      restoring = false; clearTimeout(retry);
      HANDS.forEach(k => scroller.removeEventListener(k, yours, {capture: true}));
      window.removeEventListener('keydown', yours, {capture: true});
    };
    HANDS.forEach(k => scroller.addEventListener(k, yours, {capture: true, passive: true}));
    window.addEventListener('keydown', yours, {capture: true, passive: true});
    cell.offs.push(done);
    const put = () => {
      if (!restoring || stopped || !root.isConnected) return done();
      const node = find();
      if (managed(node)) return done();
      if (node && node.scrollHeight > node.clientHeight + 4) {
        node.scrollTop = Math.min(was.scroll, node.scrollHeight);
        live = node;
        if (node.scrollHeight >= (was.sh || 0) - 4) return done();
      }
      if (++n > 70) return done();
      retry = setTimeout(put, 120);
    };
    put();
  }

  /* ── routing & pane focus ── */
  const HOST = {book: 'board', playbook: 'board', courses: 'board', videos: 'reader',
                quota: 'ops', machines: 'ops', todo: 'ops'};
  const GONE = {lab: 'runs'}, MOVED = {agents: 'swarm', ...GONE};
  const wasPane = p => GONE[p] || p;

  function goTo(pane, project, index) {
    pane = MOVED[pane] || pane;
    if (HOST[pane] && !(state.guest && pane === 'quota')) {
      LS.set('wb.' + HOST[pane] + '.tab', pane);
      pane = HOST[pane];
    }
    const i = index === undefined ? state.active : index;
    const c = state.cells[i];
    if (!c) return;
    if (project && S.knownProject(project)) { c.project = project; c.follow = null; }
    if (pane && state.panes.some(p => p.id === pane)) c.pane = pane;
    S.rememberCell(c);
    mountCell(c);
    S.syncChrome(); saveLayout(); writeRoute();
  }

  function showPane(pane) {
    const c = state.cells.find(x => x.pane === pane);
    if (!c) return false;
    S.setActive(c.i);
    try { c.box.scrollIntoView({block: 'nearest', inline: 'nearest'}); } catch (_) {}
    return true;
  }

  function showAgent(key) {
    const c = key && state.cells.find(x => x.agentKey === key);
    if (!c) return false;
    S.setActive(c.i);
    try { c.box.scrollIntoView({block: 'nearest', inline: 'nearest'}); } catch (_) {}
    const ta = c.box.querySelector('textarea');
    if (ta) ta.focus();
    return true;
  }

  let routeWriting = false;
  function parseRoute() {
    const raw = (location.hash || '').replace(/^#/, '');
    const qi = raw.indexOf('?');
    const path = qi < 0 ? raw : raw.slice(0, qi);
    const q = new URLSearchParams(qi < 0 ? '' : raw.slice(qi + 1));
    const bits = path.split('/').filter(Boolean).map(safeDecode);
    return {bits, q};
  }
  function writeRoute() {
    if (!state.booted) return;
    const cur = S.activeCell(); if (!cur) return;
    tabSave();
    const parts = [];
    if (state.solo) {
      parts.push('solo=1');
      if (state.pinned) parts.push('pin=1');
      if (state.winKey) parts.push('k=' + encodeURIComponent(state.winKey));
      const carriedAgent = parseRoute().q.get('agent');
      if (carriedAgent) parts.push('agent=' + encodeURIComponent(carriedAgent));
    } else if (state.cells.length > 1) {
      parts.push('split=' + state.cells.map(c => c.pane + (c.project ? '@' + c.project : '')).join(','));
      parts.push('cid=' + state.cells.map(c => encodeURIComponent(c.uid)).join(','));
      parts.push('sz=' + S.sizesNow().map(s => Math.round(s)).join(','));
      parts.push('at=' + state.active);
    } else if (state.pinned) parts.push('pin=1');
    if (!parts.some(x => x.startsWith('cid=')))
      parts.push('cid=' + state.cells.map(c => encodeURIComponent(c.uid)).join(','));
    const carriedCh = parseRoute().q.get('ch');
    if (carriedCh) parts.push('ch=' + encodeURIComponent(carriedCh));
    const h = '#' + S.cellProject(cur) + '/' + cur.pane + (parts.length ? '?' + parts.join('&') : '');
    if (('#' + location.hash.replace(/^#/, '')) === h) return;
    routeWriting = true;
    try { history.replaceState(history.state, '', h); } catch (_) { location.hash = h.slice(1); }
    routeWriting = false;
  }

  window.addEventListener('hashchange', () => {
    if (routeWriting || !state.booted) return;
    const {bits} = parseRoute();
    if (!bits.length || bits[0].startsWith('wiki:')) return;
    applyRoute(true);
  });

  function applyRoute(fromHash) {
    const {bits, q} = parseRoute();
    const paneIds = state.panes.map(p => p.id);
    const defPane = paneIds.includes('agent') ? 'agent' : paneIds[0];
    const projIds = [...state.projects, ...state.archived].map(p => p.id);
    let proj = null, pane = null;
    if (bits.length >= 2) { proj = projIds.includes(bits[0]) ? bits[0] : null; pane = wasPane(bits[1]); }
    else if (bits.length === 1) {
      if (paneIds.includes(wasPane(bits[0]))) pane = wasPane(bits[0]);
      else if (projIds.includes(bits[0])) proj = bits[0];
    }
    const saved = LS.get('wb-project', null);
    const routeProject = proj || S.activeCell()?.project ||
      (projIds.includes(saved) ? saved : (projIds.includes('workspace') ? 'workspace' : projIds[0]));

    state.solo = q.get('solo') === '1';
    state.pinned = true;
    state.winKey = q.get('k') || null;
    document.body.classList.toggle('solo', state.solo);

    const split = q.get('split');
    const cellIds = (q.get('cid') || '').split(',').filter(Boolean);
    let want;
    if (!state.solo && split) {
      want = split.split(',').filter(Boolean).slice(0, S.MAXCELLS).map((s, i) => {
        const [was, pr] = s.split('@'), p = wasPane(was);
        return {pane: paneIds.includes(p) ? p : defPane, project: projIds.includes(pr) ? pr : null,
                uid: cellIds[i] || null};
      });
      const sz = (q.get('sz') || '').split(',').map(Number).filter(n => n > 0);
      state.sizes = sz.length === want.length ? sz : null;
    } else if (!state.solo && !split && !fromHash) {
      const L2 = LS.json('wb-layout', null);
      if (L2 && L2.cells && L2.cells.length) {
        want = L2.cells.slice(0, S.MAXCELLS).map(c => ({
          pane: paneIds.includes(wasPane(c.pane)) ? wasPane(c.pane) : defPane,
          project: projIds.includes(c.project) ? c.project : null,
          uid: c.uid || null}));
        state.sizes = (L2.sizes && L2.sizes.length === want.length) ? L2.sizes : null;
        if (pane || proj) want[0] = {...want[0], pane: pane || want[0].pane, project: proj || want[0].project};
      }
    }
    if (!want) {
      const savedPane = LS.get('wb-pane', null);
      want = [{pane: paneIds.includes(pane) ? pane : (savedPane && paneIds.includes(wasPane(savedPane)) && !fromHash ? wasPane(savedPane) : defPane),
               project: null, uid: cellIds[0] || null}];
      state.sizes = null;
    }
    want.forEach(w => { w.project = w.project || routeProject; });

    const old = state.cells;
    state.cells = want.map((w, i) => {
      const hit = old.find(c => c && !c._used &&
        ((w.uid && c.uid === w.uid) || (!w.uid && c.pane === w.pane &&
          (c.project || null) === (w.project || null))));
      if (hit) {
        hit._used = true;
        if (hit.pane !== w.pane || hit.project !== w.project) {
          unmountCell(hit); hit.impl = null; hit.pane = w.pane; hit.project = w.project;
          hit.follow = null; S.rememberCell(hit);
        }
        return hit;
      }
      const made = S.newCell(i, w.pane, w.project, w.uid);
      made._new = true;
      return made;
    });
    old.forEach(c => { if (!c._used) { unmountCell(c); c.box.remove(); } });
    S.refileCells(old);
    const savedFollow = new Map(((LS.json('wb-layout', null) || {}).cells || [])
      .filter(c => c && c.uid && c.follow).map(c => [c.uid, c.follow]));
    state.cells.forEach(c => {
      if (!c._new) return;
      delete c._new;
      const t = state.cells.find(x => x !== c && x.uid === savedFollow.get(c.uid));
      if (t && t.follow !== c) c.follow = t;
    });
    state.cells.forEach(c => {
      delete c._used;
      if (!c.impl || c.shown !== S.cellProject(c)) mountCell(c);
      else S.buildBar(c);
    });
    state.active = Math.min(Number(q.get('at') || 0) || 0, state.cells.length - 1);
    if (state.booted) S.buildHeader();
    S.renderLayout(); S.syncChrome(); writeRoute();
  }

  function saveLayout() {
    const cur = S.activeCell(); if (!cur) return;
    if (state.solo) {
      LS.put('wb-solo:' + cur.pane, {project: S.cellProject(cur), pin: true, zoom: state.zoom});
      return;
    }
    LS.put('wb-layout', {sizes: S.sizesNow().slice(), active: state.active,
      cells: state.cells.map(c => ({pane: c.pane, project: c.project, uid: c.uid,
        follow: c.follow && state.cells.includes(c.follow) ? c.follow.uid : null}))});
    LS.set('wb-pane', cur.pane);
  }

  /* ── Workbench tabs (panes/tabs.py) ── */
  const TABS = {id: WTAB, rev: 0, sig: '', t: null, applying: false, list: null, known: null, polling: false};
  const newTabId = () => 't' + Math.random().toString(36).slice(2, 9);
  const tabSig = l => JSON.stringify([(l.sizes || []).map(Math.round), l.active || 0,
    (l.cells || []).map(c => [c.pane, c.project || null, c.uid || null, c.follow || null, c.agent || null])]);

  function tabLayout() {
    const n = state.cells.length;
    return {sizes: n > 1 ? S.sizesNow().map(s => Math.round(s)) : null, active: state.active,
      cells: state.cells.map(c => ({pane: c.pane, project: S.cellProject(c), uid: c.uid,
        follow: c.follow && state.cells.includes(c.follow) ? c.follow.uid : null,
        agent: c.pane === 'agent' ? (c.agentKey || LS.get(agentKey(S.cellProject(c), c.uid), null)) : null}))};
  }
  function tabRoute(lay) {
    const cs = lay.cells, a = Math.max(0, Math.min(Number(lay.active) || 0, cs.length - 1)), cur = cs[a];
    const parts = [];
    if (cs.length > 1) {
      parts.push('split=' + cs.map(c => c.pane + (c.project ? '@' + c.project : '')).join(','));
      parts.push('cid=' + cs.map(c => encodeURIComponent(c.uid)).join(','));
      if (lay.sizes && lay.sizes.length === cs.length) parts.push('sz=' + lay.sizes.map(Math.round).join(','));
      parts.push('at=' + a);
    } else parts.push('cid=' + encodeURIComponent(cur.uid));
    return '#' + (cur.project || 'workspace') + '/' + cur.pane + '?' + parts.join('&');
  }
  async function tabsCall(path, params, body) {
    const u = path + (params ? '?' + qs(params) : '');
    const r = await fetch(u, body === undefined ? {headers: WBH}
      : {method: 'POST', headers: {'Content-Type': 'application/json', ...WBH}, body: JSON.stringify(body)});
    if (!r.ok) throw new Error(path + ' ' + r.status);
    return r.json();
  }
  function tabName() {
    try {
      if (!TABS.id) return '';
      const t = (TABS.list || []).find(x => x.id === TABS.id), k = 'wb-wtab-name:' + TABS.id;
      if (t && t.name) { sessionStorage.setItem(k, t.name); return t.name; }
      return sessionStorage.getItem(k) || '';
    } catch (_) { return ''; }
  }
  function tabsChanged() {
    const n = !state.solo && tabName();
    if (n && document.title !== n) document.title = n;
    window.dispatchEvent(new CustomEvent('wb:tabs', {detail: {id: TABS.id, list: TABS.list}}));
  }
  let tabsSeq = 0;
  async function tabsRefresh() {
    const my = ++tabsSeq;
    try {
      const list = (await tabsCall('/api/tabs/list')).tabs || [];
      if (my !== tabsSeq) return TABS.list;
      TABS.list = list;
    } catch (_) { return null; }
    tabsChanged();
    return TABS.list;
  }
  function tabsTold(kind) { send({t: 'wtab', kind, id: TABS.id, rev: TABS.rev}); }

  function applyTabLayout(lay, live) {
    const cells = ((lay && lay.cells) || []).filter(c => c && c.pane && c.uid);
    if (!cells.length) return false;
    cells.forEach(c => { if (c.agent) LS.set(agentKey(c.project || 'workspace', c.uid), c.agent); });
    LS.put('wb-layout', {sizes: lay.sizes || null, active: lay.active || 0,
      cells: cells.map(c => ({pane: c.pane, project: c.project || null, uid: c.uid, follow: c.follow || null}))});
    TABS.applying = true;
    try {
      history.replaceState(history.state, '', tabRoute({...lay, cells}));
      if (live) {
        applyRoute(true);
        state.cells.forEach(c => {
          const w = cells.find(x => x.uid === c.uid);
          if (w && w.agent && c.pane === 'agent' && c.agentKey && c.agentKey !== w.agent) mountCell(c);
        });
      }
    } finally { TABS.applying = false; }
    TABS.sig = tabSig({...lay, cells});
    TABS.known = cells.map(c => c.uid);
    return true;
  }

  function tabSave() {
    if (!TABS.id || state.solo || !state.booted || TABS.applying || onPhone()) return;
    if (!TABS.t) TABS.t = setTimeout(() => tabFlush(false), 500);
  }
  async function tabFlush(leaving) {
    clearTimeout(TABS.t); TABS.t = null;
    if (!TABS.id || state.solo || !state.cells.length || onPhone()) return;
    const lay = tabLayout(), sig = tabSig(lay), id = TABS.id;
    if (sig === TABS.sig) return;
    TABS.sig = sig;
    LS.put('wb-tab-cache:' + id, lay);
    try {
      const r = await fetch('/api/tabs/save', {method: 'POST', keepalive: !!leaving,
        headers: {'Content-Type': 'application/json', ...WBH}, body: JSON.stringify({id, layout: lay, known: TABS.known})});
      const j = r.ok ? await r.json() : null;
      if (!j || !j.tab) { if (TABS.sig === sig) TABS.sig = ''; return; }
      if (id !== TABS.id) return;
      TABS.rev = j.tab.rev;
      const saved = j.tab.layout || {};
      if (tabSig(saved) !== sig && (saved.cells || []).length && !TABS.t) applyTabLayout(saved, true);
      else TABS.known = (saved.cells || []).map(c => c.uid);
      const known = (TABS.list || []).find(t => t.id === id);
      if (known) { known.used = j.tab.used; known.rev = j.tab.rev; known.layout = j.tab.layout; tabsChanged(); }
      else tabsRefresh();
      tabsTold(known ? 'save' : 'list');
    } catch (_) { if (TABS.sig === sig) TABS.sig = ''; }
  }
  window.addEventListener('pagehide', () => { if (TABS.t) tabFlush(true); });

  async function tabPull() {
    if (!TABS.id || state.solo || !state.booted || TABS.t || onPhone()) return;
    let rec = null;
    try { rec = (await tabsCall('/api/tabs/get', {id: TABS.id})).tab; } catch (_) { return; }
    if (!rec || (rec.rev || 0) <= TABS.rev || TABS.t) return;
    TABS.rev = rec.rev;
    const lay = rec.layout || {};
    if (!(lay.cells || []).length || tabSig(lay) === tabSig(tabLayout())) {
      TABS.sig = tabSig(lay); TABS.known = (lay.cells || []).map(c => c.uid); return;
    }
    applyTabLayout(lay, true);
  }
  async function tabLive() {
    if (TABS.polling || !TABS.id || state.solo || !state.booted || onPhone()) return;
    TABS.polling = true;
    try {
      const revs = (await tabsCall('/api/tabs/revs')).revs || {};
      const mine = revs[TABS.id] || 0;
      if (mine > TABS.rev) { if (TABS.t) await tabFlush(false); else await tabPull(); }
      const list = TABS.list || [];
      if (Object.keys(revs).some(id => { const t = list.find(x => x.id === id); return !t || (t.rev || 0) !== revs[id]; })) tabsRefresh();
    } catch (_) {} finally { TABS.polling = false; }
  }
  if (window.WBpulse) window.WBpulse.on('tabs_rev', tabLive); else setInterval(() => { if (!document.hidden) tabLive(); }, 3000);
  function tabHeard(m) {
    if (m.kind === 'list' || !(TABS.list || []).some(t => t.id === m.id)) tabsRefresh();
    if (m.id && m.id === TABS.id && (m.rev || 0) > TABS.rev) tabPull();
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden || !state.booted || onPhone()) return;
    tabPull(); tabsRefresh();
  });

  function bindTabId(id) {
    try { sessionStorage.setItem('wb-wtab', id); } catch (_) {}
    const u = new URL(location.href); u.searchParams.set('wt', id);
    history.replaceState(history.state, '', u.pathname + u.search + u.hash);
  }
  async function tabAdopt(name) {
    if (TABS.id || state.solo) return TABS.id;
    TABS.id = newTabId(); bindTabId(TABS.id); TABS.sig = '';
    if (name) { try { await tabsCall('/api/tabs/save', null, {id: TABS.id, layout: tabLayout(), name}); } catch (_) {} }
    await tabFlush(false); await tabsRefresh(); tabsTold('list');
    return TABS.id;
  }

  async function tabsBoot(phone) {
    if (parseRoute().q.get('solo') === '1') return null;
    if (TABS.id) {
      let rec = null;
      try { rec = (await tabsCall('/api/tabs/get', {id: TABS.id})).tab; } catch (_) {}
      if (rec) TABS.rev = rec.rev || 0;
      const lay = rec ? rec.layout : LS.json('wb-tab-cache:' + TABS.id, null);
      if (!applyTabLayout(lay, false)) {
        const d = S.newPaneDefaults();
        applyTabLayout({cells: [{pane: d.pane, project: d.project,
          uid: 'c' + Math.random().toString(36).slice(2, 9)}], active: 0}, false);
        TABS.sig = '';
      }
      if (rec) tabsCall('/api/tabs/open', null, {id: TABS.id}).catch(() => {});
      tabsRefresh();
      return null;
    }
    if (phone) return null;
    const list = await tabsRefresh();
    if (list === null) return null;
    const asked = new URLSearchParams(location.search).has('pick');
    if (!list.length && !asked) return 'adopt';
    const route = parseRoute().bits.length > 0 || new URLSearchParams(location.search).has('tab');
    if (route && !asked) return MIGRATE ? 'adopt' : null;
    if (state.guest && !asked) {
      const live = list.filter(t => !t.archived);
      if (live.length === 1 && live[0].layout && (live[0].layout.cells || []).length) {
        const t = live[0];
        TABS.id = t.id; TABS.rev = t.rev || 0;
        bindTabId(t.id);
        applyTabLayout(t.layout, false);
        tabsChanged();
        return null;
      }
    }
    if (!window.WBtabsUI) return null;
    return (await WBtabsUI.choose(list)) ? 'away' : null;
  }

  const tabsAPI = {
    get id() { return TABS.id; },
    get list() { return TABS.list; },
    refresh: tabsRefresh, keep: tabAdopt, layout: () => tabLayout(),
    url: id => location.origin + '/?wt=' + encodeURIComponent(id),
    newId: newTabId,
    async open(id) {
      if (!id || id === TABS.id) return;
      if (TABS.t) await tabFlush(false);
      location.href = '/?wt=' + encodeURIComponent(id);
    },
    openChooser() { window.open('/?pick=1', '_blank', 'noopener'); },
    async rename(id, name) {
      const r = await tabsCall('/api/tabs/rename', null, {id, name});
      if (r.error) { S.toast(r.error); return false; }
      await tabsRefresh(); tabsTold('list'); return true;
    },
    async close(id) {
      const r = await tabsCall('/api/tabs/close', null, {id});
      if (r.error) { S.toast(r.error); return false; }
      if (id === TABS.id) {
        clearTimeout(TABS.t); TABS.t = null; TABS.id = null;
        try { sessionStorage.removeItem('wb-wtab'); } catch (_) {}
        tabsTold('list');
        location.href = '/';
        return true;
      }
      await tabsRefresh(); tabsTold('list'); return true;
    },
    async reopen(id) {
      const r = await tabsCall('/api/tabs/reopen', null, {id});
      if (r.error) { S.toast(r.error); return false; }
      await tabsRefresh(); tabsTold('list'); return true;
    },
    async create(layout, name) {
      const r = await tabsCall('/api/tabs/new', null, {layout: layout || null, name: name || ''});
      if (r.error) { S.toast(r.error); return null; }
      await tabsRefresh(); tabsTold('list'); return r.tab;
    },
  };

  /* ── keyboard shortcuts & app-shortcut launcher ── */
  function keys() {
    window.addEventListener('keydown', e => {
      const paneKey = (e.ctrlKey && e.key === '\\') || (e.altKey && !e.ctrlKey && !e.metaKey);
      if (!paneKey && e.target.matches && e.target.matches('input,textarea,select')) return;
      if (e.ctrlKey && e.key === '\\') {
        e.preventDefault(); S.addCell();
      } else if (e.altKey && !e.ctrlKey && /^[1-6]$/.test(e.key)) {
        const i = +e.key - 1;
        if (i < state.cells.length) { e.preventDefault(); S.setActive(i); state.cells[i].box.focus?.(); }
      } else if (e.altKey && !e.ctrlKey && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
        if (state.cells.length < 2) return;
        e.preventDefault();
        S.moveCell(state.active, state.active + (e.key === 'ArrowLeft' ? -1 : 1));
      }
    });
  }

  function launchTab() {
    const u = new URL(location.href), id = u.searchParams.get('tab');
    if (!id || onPhone()) return;
    u.searchParams.delete('tab');
    history.replaceState(history.state, '', u.pathname + u.search + u.hash);
    const pane = {chat: 'agent', runs: 'runs', reader: 'reader', figures: 'figures'}[id];
    if (pane) goTo(pane);
  }

  Object.assign(S, {
    paneState, registry, registerPane, paneAPI, instantiate,
    dropParked, unmountCell, parkCell, resumeCell, mountCell, keepScroll,
    HOST, GONE, MOVED, wasPane, goTo, showPane, showAgent,
    parseRoute, writeRoute, applyRoute, saveLayout,
    TABS, tabName, tabSave, tabFlush, tabPull, tabLive, tabHeard, tabAdopt, tabsBoot, tabsAPI,
    keys, launchTab,
  });
})();
