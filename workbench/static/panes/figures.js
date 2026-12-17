/* Figures — the gallery, grouped by what each figure is ABOUT.
 *
 * THE PANE'S ONE JOB: see the figures, grouped by what they are about.
 *
 * Three axes used to be one field called "lane", and the result was a gallery
 * whose biggest groups were `figure code` (20) and `reports` (17) — the
 * DIRECTORY of the generating script, which for two generic multi-topic
 * generators says nothing at all about subject — plus `unfiled` (9), which is
 * a status. So:
 *
 *   TOPIC   is the grouping. It comes from registry/figure_topics.tsv, a file
 *           the user edits; the pane hardcodes no taxonomy.
 *   FACETS  purpose / validation scheme / cohort axis / status are filters and
 *           badges. Never groups.
 *   PROV.   which script wrote it stays on every card and stays a filter — it
 *           is how you get from a figure to the code behind it.
 *
 * Cards are built once and hidden/shown/reordered on filter. Rebuilding them
 * would re-request 131 thumbnails on every keystroke. Thumbnails load through
 * one IntersectionObserver, so a card that is filtered out never decodes.
 *
 * 2026-08-31: the search box, the sort/script selects and the five facet
 * rails (topic/purpose/scheme/cohort/status — 24 chips) are gone. Every one
 * of them was a sentence to the ask bar (DESIGN.md §4): "figures about
 * calibration", "the frozen qc figures", "spectra plots newest first". What
 * is left is the one thing a sentence cannot BE — the receipt of what is
 * currently applied, and a one-click way to clear it (`stateChip` below,
 * matching the pattern runs.js already established). The state itself
 * (st.q / st.sel / st.sortMode) did not shrink: applyAsk still writes every
 * field the deleted controls used to, and the provenance tag on each card
 * still pivots to "only this script" — that one survives because it costs no
 * extra surface (it is the tag already shown for attribution) and needs no
 * recall of a script's name to use, which typing would.
 *
 * 2026-10-05, the phone (PHONE.md §3.2): under the phone media query the pane
 * is a two-column gallery, newest first, and a black full-screen lightbox with
 * pinch, pan, double-tap, swipe to the neighbour and drag down to close. The
 * desktop gallery above is untouched; `phone()` below is the whole phone pane.
 */

/* WB.pinch(el, opts) — the one touch-zoom surface, shared with the Reader.
 *
 * It lives here because Figures is its first user; the Reader evaluates this
 * file once for it when Figures has never mounted (see reader.js `pinchKit`).
 * Installed on the global WB, so every cell's WB inherits it.
 *
 * Pointer events, two modes:
 *   box (default)  el is a fixed surface; `target` (an element or a function
 *                  returning one) is CSS-transformed: two pointers pinch about
 *                  their midpoint, one pointer pans while zoomed, translate is
 *                  clamped so the picture never leaves the screen. At 1x a
 *                  one-pointer drag goes to opts.onDrag(dx, dy, phase).
 *   scroll         el is a native scroll container (the Reader). One finger
 *                  stays the browser's scroll; two fingers scale `target` in
 *                  CSS while they move and hand the factor to
 *                  opts.onPinchEnd(k, x, y) on release, for one real re-render.
 *                  These two fingers are read from touch events: on a scroller
 *                  the browser may cancel the pointers to pan, but a cancelled
 *                  touchmove keeps them.
 * A double tap calls opts.onDouble(x, y) or toggles fit and opts.dbl; a single
 * tap calls opts.onTap(x, y) once the double-tap window has passed. x, y are
 * relative to el. `touch-action` is set on el only, never on the page. */
(() => {
  const G = window.WB;
  if (!G || G.pinch) return;
  G.pinch = function pinch(el, opts) {
    const o = Object.assign({max: 8, dbl: 2.5, scroll: false}, opts || {});
    const tgt = () => typeof o.target === 'function' ? o.target()
                                                     : (o.target || el.firstElementChild);
    const pts = new Map();
    let s = 1, x = 0, y = 0, g = null, last = null, tapT = null;
    el.style.touchAction = o.scroll ? 'pan-x pan-y' : 'none';
    // Rects and client px are on-screen px; scroll, offset and transform px are local to #shell's zoom (bughunt Q1-49)
    const wz = () => el.currentCSSZoom || 1;
    const rel = (cx, cy) => { const r = el.getBoundingClientRect(); return [(cx - r.left) / wz(), (cy - r.top) / wz()]; };
    const mid = () => { const [a, b] = [...pts.values()];
                        return rel((a.x + b.x) / 2, (a.y + b.y) / 2); };
    const dist = () => { const [a, b] = [...pts.values()]; return Math.hypot(a.x - b.x, a.y - b.y) || 1; };
    // the target's untransformed box inside el (offset* ignore transforms)
    const box = () => { const t = tgt(); return t && {L: t.offsetLeft, T: t.offsetTop,
                                                      w: t.offsetWidth, h: t.offsetHeight}; };
    function clamp() {
      const b = box(); if (!b) return;
      const one = (len, off, view, v) => len * s <= view ? (view - len * s) / 2 - off
        : Math.min(-off, Math.max(view - off - len * s, v));
      x = one(b.w, b.L, el.clientWidth, x); y = one(b.h, b.T, el.clientHeight, y);
    }
    function paint() {
      const t = tgt(); if (!t) return;
      t.style.transformOrigin = '0 0';
      t.style.transform = (s === 1 && !x && !y) ? '' : `translate(${x}px,${y}px) scale(${s})`;
      if (o.onChange) o.onChange(api);
    }
    // keep the picture point under (fx, fy) where it is while the scale moves
    function zoomAt(s2, fx, fy, from) {
      const b = box(); if (!b) return;
      const f = from || {s, x, y};
      s2 = Math.max(1, Math.min(o.max, s2));
      const px = (fx - b.L - f.x) / f.s, py = (fy - b.T - f.y) / f.s;
      s = s2; x = fx - b.L - s * px; y = fy - b.T - s * py;
      clamp(); paint();
    }
    function tap(cx, cy) {
      const now = Date.now(), [fx, fy] = rel(cx, cy);
      if (last && now - last.t < 320 && Math.hypot(cx - last.x, cy - last.y) < 40) {
        clearTimeout(tapT); last = null;
        if (o.onDouble) o.onDouble(fx, fy, api);
        else if (s > 1.01) api.reset();
        else zoomAt(o.dbl, fx, fy);
        return;
      }
      last = {t: now, x: cx, y: cy};
      clearTimeout(tapT);
      tapT = setTimeout(() => { last = null; if (o.onTap) o.onTap(fx, fy, api); }, 320);
    }
    function startPinch() {
      const [mx, my] = mid();
      g = {kind: 'pinch', d0: dist(), m0: [mx, my], from: {s, x, y}, multi: true};
    }
    function down(e) {
      if (e.button > 0 || (e.target.closest && e.target.closest('button,a,input,select,textarea'))) return;
      pts.set(e.pointerId, {x: e.clientX, y: e.clientY});
      if (!o.scroll) { try { el.setPointerCapture(e.pointerId); } catch (_) {} }
      if (pts.size === 2) { if (o.scroll) g = {kind: 'touch', multi: true}; else startPinch(); }
      else if (pts.size === 1) g = {kind: 'one', x0: e.clientX, y0: e.clientY, t0: Date.now(),
                                    from: {s, x, y}, moved: false, multi: false};
    }
    function move(e) {
      const p = pts.get(e.pointerId); if (!p || !g) return;
      p.x = e.clientX; p.y = e.clientY;
      if (g.kind === 'pinch' && pts.size >= 2) {
        const k = dist() / g.d0, [mx, my] = mid();
        // scale about the first midpoint, then follow the midpoint as it moves
        zoomAt(g.from.s * k, g.m0[0], g.m0[1], g.from);
        x += mx - g.m0[0]; y += my - g.m0[1]; clamp(); paint();
        return;
      }
      if (g.kind !== 'one') return;
      const dx = e.clientX - g.x0, dy = e.clientY - g.y0;
      if (!g.moved && Math.hypot(dx, dy) < 10) return;
      g.moved = true;
      if (o.scroll) return;
      if (g.from.s > 1.01) { x = g.from.x + dx / wz(); y = g.from.y + dy / wz(); clamp(); paint(); }
      else if (o.onDrag) o.onDrag(dx, dy, 'move', api);
    }
    function up(e) {
      const p = pts.get(e.pointerId); if (!p) return;
      pts.delete(e.pointerId);
      if (!g) return;
      const cancel = e.type === 'pointercancel';
      if (g.kind === 'pinch') {
        if (pts.size === 1) {                    // one finger left: carry on as a pan
          const [q] = [...pts.values()];
          g = {kind: 'one', x0: q.x, y0: q.y, t0: 0, from: {s, x, y}, moved: true, multi: true};
          return;
        }
        if (s < 1.03) api.reset();
        g = null;
        return;
      }
      if (pts.size) return;
      if (g.kind === 'touch') { g = null; return; }
      const gone = g; g = null;
      if (cancel) { if (!o.scroll && gone.from.s <= 1.01 && o.onDrag) o.onDrag(0, 0, 'cancel', api); return; }
      const dx = e.clientX - gone.x0, dy = e.clientY - gone.y0;
      if (!gone.moved && !gone.multi && Date.now() - gone.t0 < 350) { tap(e.clientX, e.clientY); return; }
      if (!o.scroll && gone.moved && gone.from.s <= 1.01 && o.onDrag) o.onDrag(dx, dy, 'end', api);
    }
    // Two fingers never reach the browser's own pan or zoom; in scroll mode
    // they are the pinch.
    let tp = null;
    const tmid = ts => rel((ts[0].clientX + ts[1].clientX) / 2, (ts[0].clientY + ts[1].clientY) / 2);
    const tdist = ts => Math.hypot(ts[0].clientX - ts[1].clientX, ts[0].clientY - ts[1].clientY) || 1;
    function tstart(e) {
      if (e.touches.length < 2) return;
      if (e.cancelable) e.preventDefault();
      if (o.scroll && !tp) tp = {d0: tdist(e.touches), m0: tmid(e.touches), k: 1};
    }
    function tmove(e) {
      if (e.touches.length < 2) return;
      if (e.cancelable) e.preventDefault();
      const t = tp && tgt(); if (!t) return;
      tp.k = Math.max(o.min || .25, Math.min(o.max, tdist(e.touches) / tp.d0));
      t.style.transformOrigin = `${el.scrollLeft + tp.m0[0] - t.offsetLeft}px ` +
                                `${el.scrollTop + tp.m0[1] - t.offsetTop}px`;
      t.style.transform = `scale(${tp.k})`;
    }
    function tend(e) {
      if (!tp || e.touches.length >= 2) return;
      const done = tp, t = tgt();
      tp = null;
      if (t) { t.style.transform = ''; t.style.transformOrigin = ''; }
      if (o.onPinchEnd && Math.abs(done.k - 1) > .02) o.onPinchEnd(done.k, done.m0[0], done.m0[1], api);
    }
    el.addEventListener('pointerdown', down);
    el.addEventListener('pointermove', move);
    el.addEventListener('pointerup', up);
    el.addEventListener('pointercancel', up);
    el.addEventListener('touchstart', tstart, {passive: false});
    el.addEventListener('touchmove', tmove, {passive: false});
    el.addEventListener('touchend', tend);
    el.addEventListener('touchcancel', tend);
    const api = {
      get scale() { return s; }, get x() { return x; }, get y() { return y; },
      zoomAt,
      reset() { s = 1; x = 0; y = 0; paint(); },
      destroy() {
        clearTimeout(tapT);
        el.removeEventListener('pointerdown', down);
        el.removeEventListener('pointermove', move);
        el.removeEventListener('pointerup', up);
        el.removeEventListener('pointercancel', up);
        el.removeEventListener('touchstart', tstart);
        el.removeEventListener('touchmove', tmove);
        el.removeEventListener('touchend', tend);
        el.removeEventListener('touchcancel', tend);
        el.style.touchAction = '';
      },
    };
    return api;
  };
})();

/* ── the phone pane ─────────────────────────────────────────────────────────
   Its CSS is its own (app.css and phone.css belong to other work). The gallery
   rules sit inside the phone query; the lightbox only ever opens there. */
const PHONE_Q = '(max-width:760px), (pointer:coarse) and (max-width:1080px)';
const PHONE_CSS = `
@media (max-width:760px),(pointer:coarse) and (max-width:1080px){
  .fgp-root{padding:8px 8px 24px!important}
  .fgp-head{display:flex;align-items:baseline;gap:8px;margin:2px 2px 10px;color:var(--dim);font-size:13px}
  .fgp-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
  .paneview .fgp-card{display:flex;flex-direction:column;min-width:0;padding:0;margin:0;text-align:left;
    font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:8px;
    overflow:hidden}
  .fgp-shot{aspect-ratio:4/3;background:var(--sunk);display:flex;align-items:center;
    justify-content:center;overflow:hidden;border-bottom:1px solid var(--hair)}
  .fgp-shot img{max-width:100%;max-height:100%;object-fit:contain;display:block}
  .fgp-meta{padding:7px 9px 9px;min-width:0}
  .fgp-name{font-family:var(--mono);font-size:12.5px;font-weight:600;overflow:hidden;
    text-overflow:ellipsis;white-space:nowrap}
  .paneview .fgp-age{font-size:12px!important;color:var(--faint)}
}
.fgp-lb{position:fixed;inset:0;z-index:9000;background:#000;color:#fff;overscroll-behavior:contain;
  transition:background .15s}
.fgp-lb-stage{position:absolute;inset:0;overflow:hidden}
.fgp-lb-slide{position:absolute;inset:0;display:flex;align-items:center;justify-content:center}
.fgp-lb-slide.spring{transition:transform .18s ease-out}
.fgp-lb-img{max-width:100%;max-height:100%;display:block;user-select:none;-webkit-user-select:none;
  -webkit-user-drag:none;-webkit-touch-callout:none}
.fgp-lb-top{position:absolute;left:0;right:0;top:0;display:flex;align-items:center;gap:8px;
  padding:4px 4px 14px 14px;background:linear-gradient(#000d,#0000)}
.fgp-lb-t{flex:1;min-width:0}
.fgp-lb-name{font-family:var(--mono);font-size:14px;font-weight:600;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.fgp-lb-pos{font-family:var(--mono);font-size:12px;color:#bbb}
.fgp-lb-x{width:48px;height:48px;flex:0 0 48px;font-size:28px;line-height:1;background:none;
  border:0;color:#fff;padding:0}
.fgp-lb-chat{position:absolute;right:14px;bottom:max(16px,env(safe-area-inset-bottom));
  min-height:48px;padding:0 22px;border-radius:24px;border:0;background:var(--accent);color:#fff;
  font-size:15px;font-weight:600;box-shadow:0 2px 10px #0008}
`;

const ago = t => {
  if (!Number.isFinite(t)) return '';
  const sec = Math.max(0, Date.now() / 1000 - t);
  return sec < 90 ? 'just now' : sec < 5400 ? Math.round(sec / 60) + ' min'
    : sec < 129600 ? Math.round(sec / 3600) + ' h' : Math.round(sec / 86400) + ' d';
};

/* "To chat" lands in the chat the phone last showed: the phone shell's current
   one when it says (WBphone, the phone-deck unit), else the conversation this
   cell held last, else this project's live chat touched most recently (the
   one on screen keeps polling, so it is the freshest), else a new one, minted
   like Todo's hand-off. The cell is bound to the chosen chat so Chat opens it. */
async function chatKey() {
  try {
    const c = window.WBphone && WBphone.current && WBphone.current();
    const k = c && (typeof c === 'string' ? c : c.key);
    if (k && k !== '+') return k;   // '+' is the new-chat card, not a chat
  } catch (_) {}
  const cell = (WB.cell && WB.cell.key) ||
    ((WB.cell && typeof WB.cell.index === 'number') ? WB.cell.index : 0);
  const kk = WB.agentKey(WB.project, cell);
  let key = null;
  try { key = localStorage.getItem(kk); } catch (_) {}
  if (!key) {
    let d = null;
    try { d = await WB.get('/api/ops/agents'); } catch (_) {}
    const last = ((d && d.agents) || []).filter(a => (a.project || 'workspace') === (WB.project || 'workspace'))
      .sort((a, b) => (b.touched || 0) - (a.touched || 0))[0];
    key = last ? last.key : 'wb-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    try { localStorage.setItem(kk, key); } catch (_) {}
  }
  return key;
}
async function toChat(text) {
  const key = await chatKey(), dk = 'wb-agent-draft:' + key;
  try {
    const was = localStorage.getItem(dk) || '';
    localStorage.setItem(dk, was.trim() ? was.replace(/\s+$/, '') + ' ' + text : text);
  } catch (_) {}
  // a chat the deck does not list yet (minted just now) is opened by binding the Agent pane to it
  if (!(window.WBphone && WBphone.goTo && WBphone.goTo(key))) WB.goTo('agent');
}

function phone(root, figs, url, st) {
  const el = WB.el;
  if (!document.getElementById('wb-figures-phone-css'))
    document.head.append(el('style', {id: 'wb-figures-phone-css', html: PHONE_CSS}));
  root.classList.add('fgp-root');
  root.append(el('div', {class: 'fgp-head'},
    el('span', {style: {fontWeight: 650, color: 'var(--ink)'}}, figs.length + ' figures'),
    el('span', {class: 'mono'}, WB.project || 'workspace')));
  const grid = el('div', {class: 'fgp-grid'});
  figs.forEach(f => grid.append(el('button', {class: 'fgp-card', title: f.path,
    onclick: () => open(f)},
    el('div', {class: 'fgp-shot'},
      el('img', {alt: f.stem, loading: 'lazy', src: url('/api/figures/thumb', f, {w: 420})})),
    el('div', {class: 'fgp-meta'},
      el('div', {class: 'fgp-name'}, f.stem),
      el('div', {class: 'fgp-age'}, ago(f.mtime))))));
  root.append(grid);

  function open(f) {
    if (st.viewer) st.viewer.close(true);
    let idx = Math.max(0, figs.indexOf(f)), img = null;
    const name = el('div', {class: 'fgp-lb-name'});
    const pos = el('div', {class: 'fgp-lb-pos'});
    const slide = el('div', {class: 'fgp-lb-slide'});
    const stage = el('div', {class: 'fgp-lb-stage'}, slide);
    const lb = el('div', {class: 'fgp-lb', role: 'dialog', 'aria-label': 'figure'}, stage,
      el('div', {class: 'fgp-lb-top'}, el('div', {class: 'fgp-lb-t'}, name, pos),
        el('button', {class: 'fgp-lb-x', title: 'Close', 'aria-label': 'Close',
          onclick: () => close()}, '×')),
      el('button', {class: 'fgp-lb-chat', title: 'Put this figure\'s path in the chat',
        onclick: () => { const p = figs[idx].path; close().then(() => toChat(p)).catch(() => {}); }}, 'To chat'));
    document.body.append(lb);

    const z = WB.pinch(stage, {target: () => img, max: 8, dbl: 2.5, onDrag: drag});
    function show() {
      const f2 = figs[idx];
      img = el('img', {class: 'fgp-lb-img', alt: f2.stem, draggable: 'false',
        src: url('/api/figures/raw', f2)});           // the open figure only
      slide.replaceChildren(img);
      z.reset();
      name.textContent = f2.stem;
      pos.textContent = `${idx + 1} / ${figs.length}`;
    }
    // At 1x a sideways drag steps to the neighbour and a downward one closes;
    // the picture follows the finger and springs back if the drag falls short.
    function drag(dx, dy, phase) {
      const W = stage.clientWidth;
      const side = Math.abs(dx) >= Math.abs(dy);
      if (phase === 'move') {
        slide.classList.remove('spring');
        slide.style.transform = side ? `translateX(${dx}px)` : `translateY(${Math.max(0, dy)}px)`;
        lb.style.background = side ? '#000' : `rgba(0,0,0,${Math.max(.35, 1 - Math.max(0, dy) / 400)})`;
        return;
      }
      lb.style.background = '';
      // a quarter of the width, but never more than 160 px: a quarter of a
      // landscape phone is a long way for a thumb
      if (phase === 'end' && side && Math.abs(dx) > Math.min(W * .25, 160) && figs.length > 1) {
        slide.style.transform = '';
        idx = (idx + (dx < 0 ? 1 : -1) + figs.length) % figs.length;
        show();
        return;
      }
      if (phase === 'end' && !side && dy > 120) { close(); return; }
      slide.classList.add('spring');
      slide.style.transform = '';
    }

    /* Android's back gesture closes the lightbox: one history entry, same URL,
       taken off again when the lightbox closes any other way. */
    let popped = false;
    const pushed = location.href;
    try { history.pushState({wbFigLb: 1}, ''); } catch (_) {}
    const onPop = () => { popped = true; close(); };
    const onKey = e => { if (e.key === 'Escape') { e.preventDefault(); close(); } };
    window.addEventListener('popstate', onPop);
    window.addEventListener('wb:back', onPop);
    window.addEventListener('keydown', onKey, true);
    /* `keep` is the unmount path: the shell is already routing elsewhere, and
       a Back now would land after its route write and route back here. The
       promise settles once the Back has, so a pane switch can follow it. */
    function close(keep) {
      if (st.viewer !== api) return Promise.resolve();
      st.viewer = null;
      z.destroy();
      lb.remove();
      window.removeEventListener('popstate', onPop);
      window.removeEventListener('wb:back', onPop);
      window.removeEventListener('keydown', onKey, true);
      if (keep || popped || !(history.state && history.state.wbFigLb) || location.href !== pushed)
        return Promise.resolve();
      return new Promise(res => {
        const done = () => { clearTimeout(t); window.removeEventListener('popstate', done); res(); };
        const t = setTimeout(done, 400);
        window.addEventListener('popstate', done);
        history.back();
      });
    }
    const api = {close};
    st.viewer = api;
    show();
  }

  WB.bus.on('surface:figures', c => {
    if (!c || c.target !== WB.cell.index || !c.ref) return;
    const needle = String(c.ref).toLowerCase();
    const f = figs.find(x => x.path.toLowerCase() === needle ||
      x.rel.toLowerCase() === needle || x.path.toLowerCase().includes(needle));
    if (f) open(f); else WB.toast('figure not found: ' + c.ref);
  });
  root._figures = {state: st, figs};
}

WB.registerPane('figures', {

  async mount(root, ctx) {
    this._dead = false;
    /* Reachable by sentence — PANE_CONTRACT.md. Taken here, applied once the
       cards exist: this pane fetches everything and filters in the browser, so
       the ask costs one extra apply() and no extra request. */
    const ask = WB.askTake('figures');
    const mem = WB.paneState('figures', ctx);   // what this panel was showing
    /* The viewer anchors to the CELL's box, not to this scroll container: root's
       parent is `.paneview`, which scrolls, so a viewer absolute in it moves with
       the gallery and opens off-screen once the gallery is scrolled (bughunt
       Q1-54). `.wbcell` does not scroll and is position:relative already. */
    const view = root.parentElement;
    const cellBox = root.closest('.wbcell');
    if (view && !cellBox) view.style.position = 'relative';
    root.append(WB.el('div', {class: 'empty'}, WB.el('span', {class: 'spin'})));
    let d;
    try { d = await WB.get('/api/figures/list'); }
    catch (e) { d = {error: (e && e.message) || 'could not load figures'}; }
    if (this._dead) return;
    WB.clear(root);
    if (!d || d.error) { root.append(WB.el('div', {class: 'warn'}, (d && d.error) || 'could not load figures')); return; }

    const figs = d.figures || [];
    if (!figs.length) {
      root.append(WB.el('div', {class: 'empty'},
        'This project has no figures/ or qc/figures/ directory.'));
      return;
    }

    /* ── ordering ──
       Natural, not lexicographic: figS2 belongs before figS10 and fig1..fig6
       belong in series order. A gallery that gets this wrong feels broken, and
       every numbered series in this project (fig1-6, figS1-5, c1/c2/c3/c5)
       hits it. Used as the tiebreaker in EVERY mode too, because a whole
       series is usually written by one script in one second and would
       otherwise fall back to filesystem order.                            */
    const coll = new Intl.Collator(undefined, {numeric: true, sensitivity: 'base'});
    const natcmp = (a, b) => coll.compare(a, b);
    const byName = (a, b) => natcmp(a.stem, b.stem) || natcmp(a.path, b.path);
    const cmp = {
      new:  (a, b) => b.mtime - a.mtime || byName(a, b),
      old:  (a, b) => a.mtime - b.mtime || byName(a, b),
      name: byName,
      big:  (a, b) => b.size - a.size || byName(a, b),
    };
    const SORT_LABEL = {old: 'oldest first', name: 'by name', big: 'largest first'};

    const st = {figs, view: figs.slice(), cards: new Map(), q: '',
                sel: {topic: null, purpose: null, scheme: null, cohort: null,
                      status: null, script: null},
                sortMode: 'new',
                io: null, viewer: null, keys: null};
    this._st = st;

    const url = (route, f, extra) =>
      route + '?' + new URLSearchParams(Object.assign(
        {project: WB.project, root: f.root, rel: f.rel}, extra || {})).toString();

    /* Crossing the phone query (a desktop window narrowed, a tablet turned)
       remounts, so the pane is always the one built for the screen it is on. */
    const mq = matchMedia(PHONE_Q), wasPhone = mq.matches;
    const onMq = () => { if (mq.matches !== wasPhone) WB.goTo('figures'); };
    mq.addEventListener('change', onMq);
    if (wasPhone) {
      this._st = {io: null, keys: null, viewer: null, mq: [mq, onMq]};
      phone(root, figs.slice().sort(cmp.new), url, this._st);
      return;
    }
    st.mq = [mq, onMq];

    /* ── lazy thumbnails ──
       131 images cannot all decode at once. Nothing carries a src until it is
       near the viewport, which also means a card hidden by a filter costs
       nothing. The scroll box is the cell's .paneview, not the window.     */
    const io = st.io = new IntersectionObserver(es => {
      for (const e of es) {
        if (!e.isIntersecting) continue;
        const img = e.target;
        io.unobserve(img);
        if (img.dataset.src) { img.src = img.dataset.src; delete img.dataset.src; }
      }
    }, {root: root.closest('.paneview') || null, rootMargin: '420px 0px'});
    const lazyImg = (f, w, style) => {
      const img = WB.el('img', {alt: f.stem, style});
      img.dataset.src = url('/api/figures/thumb', f, {w});
      io.observe(img);
      return img;
    };

    /* ── colour: tokens only, read through WB.css(). The provenance tag's ink
       says how solid the attribution is — solid, archived code, a shortened
       stem match, or nothing at all. onTheme() re-reads them.            ── */
    const provTok = f => !f.script ? '--faint' : f.archived ? '--a'
                       : f.weak ? '--dim' : '--b';
    const provName = f => !f.script ? 'no script'
      : (f.weak ? '~' : '') + f.script.split('/').pop().replace(/\.py$/, '');
    const tags = [];
    const paint = () => {
      // the viewer mints a fresh tag on every step; drop the detached ones
      for (let i = tags.length - 1; i >= 0; i--)
        if (!tags[i][0].isConnected) tags.splice(i, 1);
      tags.forEach(([t, f]) => t.style.color = WB.css(provTok(f)));
    };
    this._paint = paint;
    // Kept deliberately: clicking the tag every card already shows for
    // attribution pivots to "only this script" with no new surface and no
    // need to recall/type the script's name — the one place a click plainly
    // beats a sentence. Filtering to it still updates the state chip below.
    const provTag = (f, pickable) => {
      const pick = !!(pickable && f.script);
      const t = WB.el('span', {class: 'tag', style: {color: WB.css(provTok(f)),
        cursor: pick ? 'pointer' : 'default'},
        title: (f.script
          ? 'produced by ' + f.script + (f.weak
              ? '\n(matched on a shortened stem — verify before trusting it)' : '')
          : 'no script in qc/code, figures/code, archive/ or reports/code ' +
            'mentions this stem') +
          (pick ? '\nclick: show only this script' : ''),
        onclick: !pick ? null : e => {
          e.stopPropagation();
          st.sel.script = f.script; apply();
        }}, provName(f));
      tags.push([t, f]);
      return t;
    };

    const topics = (d.topics || []);
    const tmeta = new Map(topics.map(t => [t.id, t]));
    const SCHEME = {lobo: 'LOBO', lofo: 'LOFO', randomcv: 'random CV'};
    const label = (kind, v) => kind === 'scheme' ? (SCHEME[v] || v) : v;

    // Same pattern as runs.js's stateChip: a control ONLY once a filter is
    // applied, and then it does one thing — say what, and clear it in a click.
    const stateChip = WB.el('button', {class: 'mini', style: {display: 'none'},
      onclick: () => {
        st.q = '';
        Object.keys(st.sel).forEach(k => st.sel[k] = null);
        st.sortMode = 'new';
        apply();
      }});
    // 2026-09-01: the count line and the "edit topics" button are gone
    // ("remove the top text"); the row only ever shows the filter receipt.
    root.append(WB.el('div', {class: 'row', style: {gap: '9px',
      marginBottom: '4px', alignItems: 'center'}}, stateChip));

    /* ── one card per figure, built once ── */
    const facetLine = f => [f.purpose && f.purpose !== 'exploratory' ? f.purpose : '',
                            f.scheme ? label('scheme', f.scheme) : '',
                            f.cohort || ''].filter(Boolean).join(' · ');
    const card = f => {
      const shot = WB.el('div', {style: {height: '146px', background: 'var(--sunk)',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        borderBottom: '1px solid var(--hair)', overflow: 'hidden'}},
        lazyImg(f, 420, {maxWidth: '100%', maxHeight: '100%',
          objectFit: 'contain', display: 'block'}));

      // marginTop:auto pins the provenance row to the card's bottom, so tags
      // line up across a grid row even when a second line pushes one taller.
      // nowrap + an ellipsised tag: a long script name must not silently make
      // one card in a row taller than its neighbours.
      const tag = provTag(f, true);
      Object.assign(tag.style, {overflow: 'hidden', textOverflow: 'ellipsis',
        whiteSpace: 'nowrap', minWidth: '0', maxWidth: '100%'});
      const meta = WB.el('div', {class: 'row', style: {gap: '4px',
        marginTop: 'auto', paddingTop: '7px', flexWrap: 'nowrap'}},
        tag,
        f.frozen ? WB.el('span', {class: 'chip', style: {flex: '0 0 auto'},
          title: 'qc/figures — the frozen pre-2026-08-28 era'}, '❄') : null,
        WB.el('span', {class: 'chip', style: {flex: '0 0 auto',
          marginLeft: 'auto'}}, f.date));

      const sub = facetLine(f) || f.dir;
      // NB: display is set by apply(), not here — an inline `display:flex`
      // would beat [hidden]{display:none} and the filter would do nothing.
      const c = WB.el('div', {class: 'card', style: {overflow: 'hidden',
        cursor: 'pointer', flexDirection: 'column'},
        title: f.path + (f.script ? '\n← ' + f.script : '') +
          '\n' + (tmeta.get(f.topic) || {label: f.topic}).label,
        onclick: () => open(f, st.view, true, false)},
        shot,
        WB.el('div', {style: {padding: '9px 11px', flex: '1', display: 'flex',
          flexDirection: 'column', minWidth: '0'}},
          WB.el('div', {class: 'mono', style: {fontSize: '11.5px', fontWeight: 600,
            overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap'}},
            f.stem),
          sub ? WB.el('div', {class: 'faint', style: {fontSize: '10px',
            overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap'}},
            sub) : null,
          meta));
      c.addEventListener('mouseenter', () => c.style.borderColor = 'var(--accent)');
      c.addEventListener('mouseleave', () => c.style.borderColor = 'var(--line)');
      st.cards.set(f, c);
      return c;
    };

    /* ── one section per topic, newest topic first ──
       Topics are told apart typographically and structurally — a caps heading,
       a count, a rule and a blurb — never by a hue. Eight colours here would
       collide with --a/--b, which already mean something on every card.
       No "only this topic" button: it did exactly what the deleted topic
       rail's chips did, and "only <topic>" is one sentence away.          */
    const sections = [];
    // Sections run newest-first: the topic whose latest figure is the most
    // recent comes first, so "what did I just make" is at the top without a
    // separate strip repeating the cards below it (removed 2026-09-01).
    const newest = new Map();
    figs.forEach(f => newest.set(f.topic, Math.max(newest.get(f.topic) || 0, f.mtime || 0)));
    const order = (topics.length ? topics.slice()
      : [{id: '', label: 'all figures', blurb: '', n: figs.length}])
      .sort((x, y) => (newest.get(y.id) || 0) - (newest.get(x.id) || 0));
    order.forEach(t => {
      const cnt = WB.el('span', {class: 'chip'});
      const grid = WB.el('div', {class: 'grid', style:
        {gridTemplateColumns: 'repeat(auto-fill,minmax(212px,1fr))'}});
      const headRow = WB.el('div', {style: {position: 'sticky', top: '0',
        background: 'var(--bg)', zIndex: '2', padding: '9px 0 7px',
        borderBottom: '1px solid var(--line)', marginBottom: '12px'}},
        WB.el('div', {class: 'row', style: {gap: '8px'}},
          WB.el('span', {style: {fontSize: '12px', fontWeight: 700,
            letterSpacing: '.06em', textTransform: 'uppercase'}}, t.label),
          cnt),
        null);   // topic blurbs removed 2026-09-01 — the heading is enough
      const box2 = WB.el('section', {style: {marginBottom: '22px'}}, headRow, grid);
      sections.push({id: t.id, box: box2, grid, cnt, total: t.n});
      root.append(box2);
    });
    const secById = new Map(sections.map(s => [s.id, s]));
    figs.forEach(f => {
      const s = secById.get(f.topic) || sections[0];
      s.grid.append(card(f));
    });

    const none = WB.el('div', {class: 'empty'}, 'No figure matches that filter.');
    none.hidden = true;
    root.append(none);

    /* ── filtering: reorder + hide, never rebuild ── */
    const key = f => (f.stem + ' ' + f.dir + ' ' + f.topic + ' ' +
      (tmeta.get(f.topic) || {label: ''}).label + ' ' + (f.purpose || '') + ' ' +
      (f.scheme || '') + ' ' + (f.cohort || '') + ' ' +
      (f.script || '')).toLowerCase();

    // What the receipt says, in the same words the card badges use — never a
    // second vocabulary for the same value.
    function filterSummary() {
      const s = st.sel, bits = [];
      if (st.q) bits.push('"' + st.q + '"');
      if (s.topic) bits.push((tmeta.get(s.topic) || {label: s.topic}).label);
      if (s.purpose) bits.push(s.purpose);
      if (s.scheme) bits.push(label('scheme', s.scheme));
      if (s.cohort) bits.push(s.cohort);
      if (s.status) bits.push(s.status);
      if (s.script) bits.push(s.script.split('/').pop());
      if (st.sortMode !== 'new') bits.push(SORT_LABEL[st.sortMode] || st.sortMode);
      return bits.join(' · ');
    }

    function apply() {
      const terms = st.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
      const s = st.sel;
      const view = figs.filter(f =>
        (!s.topic   || f.topic === s.topic) &&
        (!s.purpose || f.purpose === s.purpose) &&
        (!s.scheme  || f.scheme === s.scheme) &&
        (!s.cohort  || f.cohort === s.cohort) &&
        (!s.status  || (f.flags || []).includes(s.status)) &&
        (!s.script  || f.script === s.script) &&
        terms.every(t => key(f).includes(t)));
      view.sort(cmp[st.sortMode] || cmp.new);
      st.view = view;

      const rank = new Map(view.map((f, i) => [f, i]));
      const per = new Map();
      figs.forEach(f => {
        const c = st.cards.get(f), r = rank.get(f);
        c.style.display = r === undefined ? 'none' : 'flex';
        if (r !== undefined) {
          c.style.order = String(r);
          per.set(f.topic, (per.get(f.topic) || 0) + 1);
        }
      });
      sections.forEach(sec => {
        const n = sec.id ? (per.get(sec.id) || 0) : view.length;
        sec.box.hidden = !n;
        sec.cnt.textContent = n === sec.total ? String(n) : `${n} / ${sec.total}`;
      });
      none.hidden = view.length > 0;

      const summary = filterSummary();
      stateChip.textContent = summary ? summary + '  ✕' : '';
      stateChip.title = summary ? 'clear filters — ' + summary : '';
      stateChip.style.display = summary ? '' : 'none';
      if (st.viewer) st.viewer.resync();
    }

    /* ── the viewer ──
       Full screen, mounted on <body> so the shell's own scroll container
       cannot clip it. Everything about it is keyboard reachable.          */
    const open = (f, list, live, full) => {
      // one viewer at a time: an agent's surface:figures over an open one left it on screen with its keydown listener
      if (st.viewer) st.viewer.close(true);
      let big = !!full;                 // false = fills this panel only
      let seq = list.slice();
      let idx = seq.indexOf(f);
      if (idx < 0) { seq = seq.concat([f]); idx = seq.length - 1; }

      const title = WB.el('div', {class: 'mono', style: {fontWeight: 650,
        fontSize: '13px'}});
      const path = WB.el('div', {class: 'faint mono', style: {fontSize: '10.5px',
        overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap'}});
      const prov = WB.el('div', {class: 'row', style: {gap: '5px'}});
      const bFig = WB.el('button', {class: 'mini'}, 'open in VS Code');
      const bDir = WB.el('button', {class: 'mini',
        title: 'open its folder in File Explorer with this figure selected'},
        'show in folder');
      const bScript = WB.el('button', {class: 'mini'}, 'open script');
      const pos = WB.el('span', {class: 'faint mono', style: {fontSize: '11px'}});
      const stage = WB.el('div', {class: 'figstage', style: {position: 'relative',
        flex: '1', minHeight: '0', margin: '0 12px 12px'}});

      const chev = (glyph, step) => WB.el('button', {class: 'icon',
        title: step < 0 ? 'previous (←)' : 'next (→)',
        style: {position: 'absolute', top: '50%', transform: 'translateY(-50%)',
          [step < 0 ? 'left' : 'right']: '10px', height: '56px', width: '32px',
          zIndex: '4', background: 'var(--panel)', fontSize: '15px'},
        onclick: e => { e.stopPropagation(); go(step); }}, glyph);
      const prev = chev('‹', -1), next = chev('›', 1);

      const bBig = WB.el('button', {class: 'icon',
        onclick: e => { e.stopPropagation(); setBig(!big); }}, '');
      const bar = WB.el('div', {class: 'dlgbar'},
        WB.el('div', {class: 'grow', style: {minWidth: '0'}}, title, path),
        prov, bFig, bDir, bScript, bBig,
        WB.el('button', {class: 'icon', title: 'close (Esc)',
          onclick: () => close()}, '×'));

      const foot = WB.el('div', {class: 'row', style: {padding: '0 14px 10px',
        justifyContent: 'space-between'}},
        pos,
        WB.el('span', {class: 'faint', style: {fontSize: '10.5px'}},
          'wheel zooms at the cursor · drag pans · double-click fills the ' +
          'workbench · 0 fits · ← → steps through this set · Esc backs out'));

      /* A figure opens INSIDE its panel — that is the whole point of having
         panels, and a viewer that takes the screen every time makes the other
         four unusable while you look at one chart. Double-click (or the
         button) promotes it to the whole workbench; Esc walks back down. */
      const ov = WB.el('div', {class: 'figview'}, bar, stage, foot);
      stage.append(prev, next);
      const openedAt = Date.now();
      let z = null, cur = f;
      /* In the panel it covers the scrollport only, below the pane bar, whose height can change with the width. */
      const seat = () => { ov.style.top = !big && cellBox && view ? view.offsetTop + 'px' : ''; };
      const seatWatch = cellBox && view && window.ResizeObserver ? new ResizeObserver(seat) : null;
      if (seatWatch) seatWatch.observe(view);
      function setBig(v) {
        big = !!v;
        mem.merge({open: cur ? cur.path : f.path, big});
        ov.classList.toggle('big', big);
        (big ? document.body : (cellBox || view || root)).append(ov);
        seat();
        bBig.textContent = big ? '⤡' : '⤢';
        bBig.title = big ? 'back into the panel (Esc)'
                         : 'fill the workbench (double-click)';
        requestAnimationFrame(() => { if (z) z.fit(); });
      }
      /* Double-clicking a card is one click on the card and one on the viewer
         that just covered it, so no dblclick event ever fires — the second
         click is caught here instead. Only on the picture: a fast second
         click on the ‹ › chevrons is someone stepping through the gallery,
         and it used to throw them into full screen. */
      let downAt = null, curImg = null;
      stage.addEventListener('pointerdown', e => { downAt = [e.clientX, e.clientY]; });
      stage.addEventListener('click', e => {
        if (e.target.closest('button')) return;
        if (!big && Date.now() - openedAt < 450) { setBig(true); return; }
        // A click on the dark space around the picture closes the viewer (The owner: going to the × every
        // time is tedious). Not on the picture, and not at the end of a drag-to-pan.
        // The zoom wrap covers the stage, so test the picture's on-screen box (it follows zoom and pan).
        const moved = downAt && Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 5;
        const r = curImg && curImg.getBoundingClientRect();
        const onPic = r && e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
        if (!moved && !onPic) close();
      });
      setBig(big);

      function render() {
        const f2 = cur = seq[idx];
        if (z) { z.destroy(); if (z.wrap) z.wrap.remove(); z = null; }
        const img = WB.el('img', {src: url('/api/figures/raw', f2), alt: f2.stem});
        stage.append(img); curImg = img;
        z = WB.zoomable(img, {dblclick: () => setBig(!big)});
        Object.assign(z.wrap.style, {position: 'absolute', inset: '0'});
        stage.append(prev, next);                 // keep chevrons above the wrap

        title.textContent = f2.stem;
        path.textContent = f2.path + '  ·  ' + WB.fmt.bytes(f2.size) + '  ·  ' + f2.date;
        WB.clear(prov);
        prov.append(WB.el('span', {class: 'chip', title:
          (tmeta.get(f2.topic) || {blurb: ''}).blurb},
          (tmeta.get(f2.topic) || {label: f2.topic}).label));
        [f2.purpose && f2.purpose !== 'exploratory' ? f2.purpose : null,
         f2.scheme ? label('scheme', f2.scheme) : null, f2.cohort]
          .filter(Boolean).forEach(v => prov.append(WB.el('span', {class: 'chip'}, v)));
        if (f2.frozen) prov.append(WB.el('span', {class: 'chip'}, '❄ frozen'));
        prov.append(provTag(f2, false));
        prov.append(WB.el('span', {class: 'chip', title: f2.script ?
          'the script that writes this figure' : 'no producing script found'},
          f2.script || 'unsourced'));
        bFig.onclick = () => Promise.resolve(WB.openInEditor(f2.path)).catch(() => {});
        bDir.onclick = () => WB.post('/api/figures/reveal', {root: f2.root, rel: f2.rel})
          .then(r => WB.toast((r && r.msg) || 'opened')).catch(() => {});
        bScript.disabled = !f2.script;
        bScript.style.opacity = f2.script ? '1' : '.45';
        bScript.onclick = () => f2.script && Promise.resolve(WB.openInEditor(f2.script)).catch(() => {});
        pos.textContent = `${idx + 1} / ${seq.length}`;
        prev.disabled = next.disabled = seq.length < 2;
        [-1, 1].forEach(k => {                    // make the arrows feel instant
          const n = seq[(idx + k + seq.length) % seq.length];
          if (n && n !== f2) new Image().src = url('/api/figures/raw', n);
        });
      }
      function go(step) {
        if (seq.length < 2) return;
        idx = (idx + step + seq.length) % seq.length;
        render();
        mem.merge({open: cur.path, big});
      }
      /* `keep` is the unmount path: the panel is being swapped out, not the
         figure dismissed, and forgetting it there is exactly what stopped the
         panel coming back as it was. */
      function close(keep) {
        if (z) { z.destroy(); z = null; }
        window.removeEventListener('keydown', st.keys, true);
        st.keys = null; st.viewer = null; ov.remove();
        if (seatWatch) seatWatch.disconnect();
        if (!keep) mem.merge({open: null, big: false});
      }
      st.keys = e => {
        const t = e.target;
        if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)))
          return;                       // the viewer does not own the keyboard
        if (e.key === 'Escape') {
          e.preventDefault();
          if (big) setBig(false); else close();
        }
        else if (e.key === 'ArrowRight' || e.key === 'ArrowDown') { e.preventDefault(); go(1); }
        else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') { e.preventDefault(); go(-1); }
        else if (e.key === '+' || e.key === '=') z && z.zoom(1.25);
        else if (e.key === '-') z && z.zoom(0.8);
        else if (e.key === '0' || e.key === 'f') z && z.fit();
      };
      window.addEventListener('keydown', st.keys, true);
      st.viewer = {
        close,
        // the filtered set can change under the viewer; keep the position
        // pinned to the figure actually on screen. Only the grid viewer
        // follows the filter — one opened off the recent strip keeps its set.
        resync() {
          if (!live) return;
          seq = st.view.slice();
          if (!seq.length) { close(); return; }
          const j = seq.indexOf(cur);
          if (j >= 0) { idx = j; }
          else { idx = 0; render(); return; }   // the open figure was filtered out
          pos.textContent = `${idx + 1} / ${seq.length}`;
          prev.disabled = next.disabled = seq.length < 2;
        },
      };
      render();
    };

    WB.bus.on('surface:figures', c => {
      if (!c || c.target !== ctx.cell || !c.ref) return;
      const needle = String(c.ref).toLowerCase();
      const f = figs.find(x => x.path.toLowerCase() === needle ||
        x.rel.toLowerCase() === needle || x.path.toLowerCase().includes(needle));
      if (f) open(f, st.view, false, false);
      else WB.toast('figure not found: ' + c.ref);
    });

    /* Handle for the console and for tests: the ordering rules above are the
       part of this pane most likely to regress silently, so they are reachable
       without reaching into a closure. */
    root._figures = {natcmp, byName, cmp, state: st,
                     sortStems: a => a.slice().sort(natcmp)};

    /* The ask's filters, and one line back to the bar about what came out.
       A value the server could not validate never reaches here; a script name
       is resolved by substring because a sentence says "the bakeoff script",
       not "figures/code/bakeoff_figures.py". This is the whole replacement
       for the deleted search box, sort/script selects and five facet rails —
       every field they used to write, this still writes. */
    this.applyAsk = f => {
      if (!f) return;
      if (f.q) st.q = f.q;
      ['topic', 'purpose', 'scheme', 'cohort', 'status'].forEach(k => {
        if (f[k]) st.sel[k] = f[k];
      });
      if (f.script) {
        const needle = String(f.script).toLowerCase();
        const hit = (d.scripts || []).map(x => x[0])
          .find(x => (x || '').toLowerCase().includes(needle));
        if (hit) st.sel.script = hit;
      }
      if (f.sort && cmp[f.sort]) st.sortMode = f.sort;
    };
    this.applyAsk(ask);

    apply();
    /* Come back to the figure this panel was on. The gallery is rebuilt from
       the server every mount, so the figure is matched by path — one that has
       since been deleted simply does not reopen. */
    const back0 = mem.get();
    if (back0.open) {
      const f0 = figs.find(x => x.path === back0.open);
      if (f0) open(f0, st.view, true, !!back0.big);
      else mem.merge({open: null});
    }
    if (ask) WB.askSaid(st.view.length + ' of ' + figs.length + ' figures');
  },

  unmount() {
    this._dead = true;
    const st = this._st;
    this._st = null; this._paint = null; this.applyAsk = null;
    if (!st) return;
    if (st.io) st.io.disconnect();
    if (st.keys) window.removeEventListener('keydown', st.keys, true);
    if (st.viewer) st.viewer.close(true);   // swapped out, not dismissed
    if (st.mq) st.mq[0].removeEventListener('change', st.mq[1]);
  },

  // provenance-tag ink is read from tokens with WB.css(), so a theme flip has
  // to re-read it. Everything else is a class.
  onTheme() { if (this._paint) this._paint(); },
});
