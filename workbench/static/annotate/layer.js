/* Comments layer, inlined into every page opened through the shell (workbench/panes/annotate.py). The page side only: it proposes spots (a selection, a
   click), keeps anchors, draws pins and highlights. It holds no comment text and cannot write one: the composer lives in the shell, on the other side of
   the sandbox. It never stops a click from reaching the page. Armed, a page's control just works and takes no comment (Alt+click comments on it), as in Kun Chen's
   lavish-axi; a plain link takes a comment and Ctrl+click follows it. Also here: a page's declared options (data-option), its revisions legend, its place across a reload.
   Highlights use the CSS Custom Highlight API, so the page's DOM is not touched and its scripts keep their text nodes. */
(() => {
'use strict';
if (window.__annCommentLayer || window.parent === window) return; window.__annCommentLayer = true;
/* A design inside a page's own iframe (a redesign preview opened full window) takes comments too. Its layer talks only to the layer above it, which relays spots up with the
   frame's offset and swallows the rest: the shell still hears one page, the one it loaded, and the comment belongs to that page's maker, marked with the frame it sits in. */
const NESTED = window.parent !== window.top;
const OWN_CONTROLS = !!window.__annLayer || NESTED;       // the page set this itself: it draws its options' controls and posts through the shell (the redesign page). The comments still work on it. A nested page's decisions are its outer page's.
const SKIP = 'script,style,noscript,textarea,input,select,title,desc,defs,metadata,template';
const QMAX = 2000, FIX = 64, CROP_W = 240, CROP_H = 160;
const CONTROL = 'button,input,select,textarea,label,summary,ann-rate,[data-no-comment],[role=button],[role=checkbox],[role=combobox],[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],[role=option],[role=radio],[role=switch],[role=tab],[role=treeitem],a[role]';
/* A drawn thing with a pick (a kit node, a mark: [data-pick]) is the page's picture, not a control: armed, its own click runs and it takes the comment too. A real control inside it is still a control. */
const isControl = el => { const c = el && el.closest && el.closest(CONTROL); return !!c && !c.matches('[data-pick]'); };
const send = m => parent.postMessage(NESTED ? {ann: 2, m} : Object.assign({ann: 1}, m), '*');   // nested: wrapped, so a page's own message handler reads nothing in it
let pins = [], armed = false, hide = false, hot = '', draft = null, dirty = true, ratings = {};
let allPins = [], rawDraft = null, me = '';      // me: which frame this layer is, as the layer above named it; '' in the shell's frame
const kids = new Map();                          // a child frame's window -> {frame, states}
const found = new Map();          // id -> {state, range?, el?, x?, y?}
let host, root, boxEl, pinsEl;

/* ---------- text index ---------- */
function index() {
  const nodes = [], starts = []; let text = '', n;
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT,
    {acceptNode: x => (x.parentElement && x.parentElement.closest(SKIP)) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT});
  while ((n = w.nextNode())) { nodes.push(n); starts.push(text.length); text += n.data; }
  return {nodes, starts, text};
}
function offsetOf(ix, c, o) {
  const i = ix.nodes.indexOf(c);
  if (i >= 0) return ix.starts[i] + o;
  const r = document.createRange(); r.setStart(c, o);
  for (let k = 0; k < ix.nodes.length; k++) if (r.comparePoint(ix.nodes[k], 0) >= 0) return ix.starts[k];
  return ix.text.length;
}
function rangeAt(ix, s, e) {
  const find = at => { let lo = 0, hi = ix.nodes.length - 1;
    while (lo < hi) { const m = (lo + hi + 1) >> 1; if (ix.starts[m] <= at) lo = m; else hi = m - 1; } return lo; };
  const a = find(s), b = find(Math.max(s, e - 1));
  const r = document.createRange();
  r.setStart(ix.nodes[a], s - ix.starts[a]); r.setEnd(ix.nodes[b], Math.min(e - ix.starts[b], ix.nodes[b].data.length));
  return r;
}
function headings() { return [...document.querySelectorAll('h1,h2,h3,h4')]; }
function sectionOf(node) {
  let best = '';
  for (const h of headings()) {
    if (h === node || h.contains(node) || (h.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING)) best = h.textContent;
    else break;
  }
  return best.replace(/\s+/g, ' ').trim().slice(0, 200);
}
function textAnchor(range) {
  const ix = index();
  let s = offsetOf(ix, range.startContainer, range.startOffset), e = offsetOf(ix, range.endContainer, range.endOffset);
  while (s < e && /\s/.test(ix.text[s])) s++;
  while (e > s && /\s/.test(ix.text[e - 1])) e--;
  if (e <= s) return null;
  return {quote: ix.text.slice(s, Math.min(e, s + QMAX)), prefix: ix.text.slice(Math.max(0, s - FIX), s), suffix: ix.text.slice(e, e + FIX),
          pos: s, section: sectionOf(range.startContainer), too_long: e - s > QMAX};
}
function common(a, b, fromEnd) {
  let k = 0; const n = Math.min(a.length, b.length);
  while (k < n && (fromEnd ? a[a.length - 1 - k] === b[b.length - 1 - k] : a[k] === b[k])) k++;
  return k;
}
/* The rebuilt page: the exact words; the same words spaced differently; else what stood on both sides of them, when the words themselves changed. */
function squeeze(text) {
  const map = []; let out = '', sp = true;
  for (let i = 0; i < text.length; i++) {
    const ws = /\s/.test(text[i]);
    if (ws && sp) continue;
    out += ws ? ' ' : text[i]; map.push(i); sp = ws;
  }
  return {out, map};
}
function locateText(ix, t) {
  const q = t.quote || ''; if (!q) return null;
  let best = -1, score = -Infinity, i = ix.text.indexOf(q);
  while (i >= 0) {
    const sc = common(ix.text.slice(Math.max(0, i - FIX), i), t.prefix || '', true) + common(ix.text.slice(i + q.length, i + q.length + FIX), t.suffix || '', false)
             - Math.abs(i - (t.pos || 0)) / 1e7;
    if (sc > score) { score = sc; best = i; }
    i = ix.text.indexOf(q, i + 1);
  }
  if (best >= 0) return {s: best, e: best + q.length, state: 'exact'};
  const sq = squeeze(ix.text), nq = squeeze(q.trim()).out;
  const at = nq ? sq.out.indexOf(nq) : -1;
  if (at >= 0) return {s: sq.map[at], e: sq.map[at + nq.length - 1] + 1, state: 'moved'};
  const pre = squeeze(t.prefix || '').out.trim().slice(-24), suf = squeeze(t.suffix || '').out.trim().slice(0, 24);
  if (pre.length >= 8 && suf.length >= 8) {
    const a = sq.out.indexOf(pre);
    if (a >= 0) {
      const b = sq.out.indexOf(suf, a + pre.length);
      if (b > a && b - a < q.length * 3 + 400) {
        let from = a + pre.length; while (from < b && sq.out[from] === ' ') from++;
        let to = b; while (to > from && sq.out[to - 1] === ' ') to--;
        if (to > from) return {s: sq.map[from], e: sq.map[to - 1] + 1, state: 'changed'};
      }
    }
  }
  return null;
}

/* ---------- a spot on an element ---------- */
function cssPath(el) {
  const parts = [];
  while (el && el.nodeType === 1 && el !== document.documentElement && el !== document.body) {
    if (el.id && document.querySelectorAll('#' + CSS.escape(el.id)).length === 1) { parts.unshift('#' + CSS.escape(el.id)); break; }
    const name = CSS.escape(el.localName);
    const key = ['data-id', 'data-key', 'data-name', 'data-node', 'data-t'].find(a => el.hasAttribute(a));
    const sibs = el.parentElement ? [...el.parentElement.children].filter(c => c.localName === el.localName) : [el];
    if (key && sibs.filter(c => c.getAttribute(key) === el.getAttribute(key)).length === 1) parts.unshift(`${name}[${key}="${CSS.escape(el.getAttribute(key))}"]`);
    else parts.unshift(sibs.length > 1 ? `${name}:nth-of-type(${sibs.indexOf(el) + 1})` : name);
    el = el.parentElement;
  }
  return parts.join('>') || 'body';
}
function labelOf(el) {
  const cell = el.closest && el.closest('td,th');
  if (cell && cell.closest('table')) {                 // a table cell says its row and column, so a sorted table does not misdirect the note
    const row = cell.parentElement, head = row && row.querySelector(':scope > th'), table = cell.closest('table');
    const col = table.querySelector('thead th:nth-child(' + (cell.cellIndex + 1) + ')');
    const bits = [(cell.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120)];
    if (head && head !== cell) bits.push('row ' + head.textContent.trim().slice(0, 60));
    if (col && col !== cell) bits.push('column ' + col.textContent.trim().slice(0, 60));
    return bits.join(', ');
  }
  const direct = el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('alt'));
  if (direct) return direct.trim().slice(0, 200);
  const svgTitle = el.querySelector && el.querySelector(':scope > title');
  if (svgTitle && svgTitle.textContent.trim()) return svgTitle.textContent.trim().slice(0, 200);
  const own = (el.textContent || '').replace(/\s+/g, ' ').trim();
  if (own && own.length <= 200) return own;
  if (own) return own.slice(0, 120);
  const g = el.closest && el.closest('g,a,button,[data-id],[data-key]');
  if (g && g !== el) { const t = (g.textContent || '').replace(/\s+/g, ' ').trim(); if (t) return t.slice(0, 200); }
  return '';
}
const POINTY = new Set(['canvas', 'img', 'video', 'picture', 'svg']);
function crop(el, x, y) {
  if (el.localName !== 'canvas') return '';
  try {
    const sx = el.width / (el.getBoundingClientRect().width || 1), sy = el.height / (el.getBoundingClientRect().height || 1);
    const c = document.createElement('canvas'); c.width = CROP_W; c.height = CROP_H;
    const g = c.getContext('2d');
    g.drawImage(el, x * sx - CROP_W / 2, y * sy - CROP_H / 2, CROP_W, CROP_H, 0, 0, CROP_W, CROP_H);
    g.strokeStyle = '#e0a800'; g.lineWidth = 2; g.beginPath(); g.arc(CROP_W / 2, CROP_H / 2, 9, 0, 7); g.stroke();
    return c.toDataURL('image/png');
  } catch (_) { return ''; }                 // a tainted canvas: the point alone
}
function spotAnchor(el, e) {
  const r = el.getBoundingClientRect();
  const px = e.clientX - r.left, py = e.clientY - r.top;
  return {spot: {selector: cssPath(el), tag: el.localName, label: labelOf(el), x: r.width ? 100 * px / r.width : 50, y: r.height ? 100 * py / r.height : 50,
                 point: POINTY.has(el.localName)},
          section: sectionOf(el), crop: crop(el, px, py)};
}
function locateSpot(s) {
  let el = null;
  try { el = document.querySelector(s.selector); } catch (_) {}
  const same = x => x && x.localName === s.tag && (!s.label || labelOf(x) === s.label);
  if (same(el)) return {el, state: 'exact'};
  if (s.label) {
    const hits = []; let seen = 0;                    // moved only when one element can be it: "worktree" on three nodes says nothing
    try { for (const x of document.querySelectorAll(CSS.escape(s.tag || '*'))) { if (++seen > 8000) break; if (labelOf(x) === s.label) hits.push(x); } } catch (_) {}
    if (hits.length === 1) return {el: hits[0], state: 'moved'};
  }
  if (el && el.localName === s.tag) return {el, state: 'changed'};
  return null;
}
function sectionHeading(name) {
  if (!name) return null;
  return headings().find(h => h.textContent.replace(/\s+/g, ' ').trim().slice(0, 200) === name) || null;
}

/* ---------- finding every pin ---------- */
function relocate() {
  dirty = false;
  found.clear();
  const ix = index(); const ranges = [], hots = [];
  for (const p of pins) {
    let got = null;
    if (p.spot) { const f = locateSpot(p.spot); if (f) got = {state: f.state, el: f.el, x: p.spot.x, y: p.spot.y}; }
    else if (p.quote) { const f = locateText(ix, p); if (f) got = {state: f.state, range: rangeAt(ix, f.s, f.e)}; }
    if (!got) {
      const h = sectionHeading(p.section);
      got = h ? {state: 'near', el: h, x: 100, y: 0} : {state: 'gone'};
    }
    found.set(p.id, got);
    if (got.range) (p.id === hot ? hots : ranges).push(got.range);
  }
  paintHighlights(ranges, hots);
  report();
}
function paintHighlights(ranges, hots) {
  if (!window.CSS || !CSS.highlights || !window.Highlight) return;
  CSS.highlights.set('ann', new Highlight(...(hide ? [] : ranges)));
  CSS.highlights.set('ann-hot', new Highlight(...(hide ? [] : hots)));
  draftPaint();
}
let fragRange = null;       // the words a link with a text fragment landed on; a repaint of the pins must not take them off
function draftPaint() {
  if (!window.CSS || !CSS.highlights || !window.Highlight) return;
  let dr = [];
  if (draft && draft.quote) { const ix = index(), f = locateText(ix, draft); if (f) dr = [rangeAt(ix, f.s, f.e)]; }
  if (fragRange) dr.push(fragRange);
  CSS.highlights.set('ann-draft', new Highlight(...dr));
}
function rectOf(g) {
  if (g.range) { const rs = g.range.getClientRects(); return rs.length ? rs[0] : null; }   // the first line: below it the pin would sit on what he marked
  if (!g.el || !g.el.isConnected) return null;
  const r = g.el.getBoundingClientRect();
  return r.width || r.height ? r : null;
}
function hiddenBy(g) {
  const n = g.range ? g.range.startContainer.parentElement : g.el;
  const d = n && n.closest && n.closest('details:not([open])');
  return d ? d.querySelector('summary') || d : null;
}
function pointOf(g) {
  const r = rectOf(g);
  if (r) {
    if (g.range) return {x: r.right + 9, y: r.top - 7, seen: true};
    if (typeof g.x === 'number') return {x: r.left + r.width * g.x / 100, y: r.top + r.height * g.y / 100, seen: true};
    return {x: r.right, y: r.top, seen: true};
  }
  const s = hiddenBy(g);
  if (s) { const b = s.getBoundingClientRect(); return {x: b.left, y: b.top + b.height / 2, seen: false, summary: true}; }
  return null;
}
function report() {
  const states = {};
  for (const p of pins) {
    const g = found.get(p.id); if (!g) continue;
    const pt = g.state === 'gone' ? null : pointOf(g);
    states[p.id] = g.state === 'gone' ? (NESTED ? 'hidden' : 'gone') : (pt && pt.seen) ? g.state : 'hidden';     // a nested page changes view: gone from this view is not gone from the page
  }
  for (const w of kids.keys()) if (w.closed) kids.delete(w);
  if (!NESTED) for (const p of allPins) if (p.frame) states[p.id] = 'hidden';                                      // its frame is closed, until a frame below says otherwise
  for (const k of kids.values()) Object.assign(states, k.states);
  const key = JSON.stringify(states);
  if (key !== report.last) { report.last = key; send({t: 'where', states}); }
}

/* ---------- drawing ---------- */
function boot() {
  host = document.createElement('div'); host.id = 'ann-host';
  host.style.cssText = 'all:initial;position:fixed;inset:0;z-index:2147483646;pointer-events:none;display:block';
  root = host.attachShadow({mode: 'open'});
  root.innerHTML = `<style>
    .pin{position:fixed;width:20px;height:20px;margin:-10px 0 0 -10px;border-radius:50%;box-sizing:border-box;pointer-events:auto;cursor:pointer;display:grid;place-items:center;
      font:600 11px/1 system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--pin,#fff);color:var(--pinc,#7a4e08);border:2px solid #c07f22;box-shadow:0 1px 4px rgba(0,0,0,.35);padding:0;transition:transform .12s}
    .pin:hover,.pin.hot{transform:scale(1.25)}
    .pin.answered{background:#c07f22;color:#141414}
    .pin.wait{border-style:dashed;animation:spin 2.4s linear infinite}
    .pin.wait b{animation:spin 2.4s linear infinite reverse;font-weight:600}
    .pin.note{border-radius:5px}
    .pin.near{opacity:.6;border-style:dotted}
    .pin.off{display:none}
    @keyframes spin{to{transform:rotate(360deg)}}
    @media (pointer:coarse){.pin::after{content:"";position:absolute;inset:-10px;border-radius:50%}}
    @media (prefers-reduced-motion:reduce){.pin,.pin b{animation:none!important;transition:none}}
    #box{position:fixed;display:none;box-sizing:border-box;border:2px solid #c07f22;border-radius:4px;background:rgba(192,127,34,.1);pointer-events:none}
  </style><div id="pins"></div><div id="box"></div>`;
  pinsEl = root.getElementById('pins'); boxEl = root.getElementById('box');
  document.documentElement.appendChild(host);
  wire();
  tone();
  options();
  room();
  send({t: 'ready', rel: window.ANN_REL, title: document.title, theme: themeNow(), dark: isDark(), options: OWN_CONTROLS ? [] : optionList(), revisions: revisions()});
  /* A page that retitles itself as he reads (a book's chapter) tells the chat where he is now ("ill likely have questions as i go"). */
  let told = document.title;
  if (!NESTED) new MutationObserver(() => { if (document.title !== told) { told = document.title; send({t: 'place', title: told}); } }).observe(document.head, {subtree: true, childList: true, characterData: true});
  keepPlace();
}
/* A page that asks to keep its place (<meta name="keep-place" content="its first section">): each #section goes up to the shell, which opens the page there next time and hands back what the page called read. A sandboxed page has no storage of its own (my-project book, blind review 04-11). */
function keepPlace() {
  const meta = document.querySelector('meta[name="keep-place"]');
  if (!meta || NESTED) return;
  const up = () => send({t: 'at', hash: location.hash || '#' + meta.content});
  addEventListener('hashchange', up);
  up();
}
/* A page that scrolls gets room at its end, so the shell's bar covers none of its last words, whoever built it. A phone has a strip of its own (shell.css). */
function room() {
  if (NESTED) return;
  const add = () => {
    if (document.getElementById('ann-room') || innerWidth <= 640 || document.documentElement.scrollHeight <= innerHeight + 1) return false;
    const r = document.createElement('div'); r.id = 'ann-room'; r.setAttribute('aria-hidden', 'true'); r.style.cssText = 'height:56px;clear:both;pointer-events:none';
    document.body.append(r);
    return true;
  };
  if (add()) return;
  const watch = new ResizeObserver(() => { if (document.getElementById('ann-room') || add()) watch.disconnect(); });
  watch.observe(document.documentElement);
}
function tone() { const d = isDark(); host.style.setProperty('--pin', d ? '#1f1f1f' : '#fff'); host.style.setProperty('--pinc', d ? '#e0a040' : '#7a4e08'); }
const pinEls = new Map();
function drawPins() {
  const want = new Set(pins.map(p => p.id));
  for (const [id, b] of pinEls) if (!want.has(id)) { b.remove(); pinEls.delete(id); }
  for (const p of pins) {
    let b = pinEls.get(p.id);
    if (!b) {
      b = document.createElement('button'); b.type = 'button'; b.innerHTML = '<b></b>';
      b.addEventListener('click', e => { e.stopPropagation(); e.preventDefault(); const r = b.getBoundingClientRect(); send({t: 'pin', id: p.id, rect: {x: r.right, y: r.top, b: r.bottom, l: r.left}}); });
      pinsEl.appendChild(b); pinEls.set(p.id, b);
    }
    b.dataset.id = p.id;
    b.firstChild.textContent = String(p.n);
    b.className = 'pin ' + (p.state || '') + (p.id === hot ? ' hot' : '');
  }
  place();
}
function place() {
  for (const p of pins) {
    const b = pinEls.get(p.id), g = found.get(p.id); if (!b) continue;
    const pt = !hide && g && g.state !== 'gone' ? pointOf(g) : null;
    const show = pt && pt.y > -12 && pt.y < innerHeight + 12 && pt.x > -12 && pt.x < innerWidth + 12;
    b.classList.toggle('off', !show);
    if (show) { b.style.left = Math.min(innerWidth - 12, Math.max(12, pt.x)) + 'px'; b.style.top = Math.max(12, pt.y) + 'px'; b.classList.toggle('near', g.state === 'near' || !!pt.summary); }
  }
  placeDraftBox();
}
let hoverEl = null, draftEl = null;
function placeDraftBox() {
  const el = draftEl || (armed ? hoverEl : null);
  if (!el || !el.isConnected) { boxEl.style.display = 'none'; return; }
  const r = el.getBoundingClientRect();
  boxEl.style.cssText += `;display:block;left:${r.left - 2}px;top:${r.top - 2}px;width:${r.width + 4}px;height:${r.height + 4}px`;
}
function goTo(id) {
  const g = found.get(id); if (!g) return;
  const n = g.range ? g.range.startContainer.parentElement : g.el;
  const d = n && n.closest && n.closest('details:not([open])');
  if (d) d.open = true;
  const instant = matchMedia('(prefers-reduced-motion:reduce)').matches;
  if (n && n.scrollIntoView) n.scrollIntoView({block: 'center', behavior: instant ? 'auto' : 'smooth'});
  setTimeout(place, 450);
}
function frag(words) {
  const ix = index(); let at = ix.text.indexOf(words);
  if (at < 0) { const sq = squeeze(ix.text), i = sq.out.indexOf(words); if (i < 0) return; at = sq.map[i]; }
  const r = rangeAt(ix, at, at + words.length);
  r.startContainer.parentElement.scrollIntoView({block: 'center'});
  fragRange = r; draftPaint();
  setTimeout(() => { fragRange = null; draftPaint(); }, 3000);
}

/* ---------- a page's options: data-option="<id>" data-option-title="<name>" ---------- */
const OPTION_MARK = {pass: '\u2713', fail: '\u2715'};
function optionEls() { return [...document.querySelectorAll('[data-option]')].filter(el => !el.closest('svg')); }
function optionTitle(el) { return (el.getAttribute('data-option-title') || el.getAttribute('aria-label') || labelOf(el) || el.dataset.option).trim().slice(0, 200); }
function optionList() { return optionEls().map(el => ({id: el.dataset.option, title: optionTitle(el)})); }

function options() {
  if (OWN_CONTROLS) return;
  for (const el of optionEls()) {
    if (el.querySelector(':scope > ann-rate')) continue;
    const h = document.createElement('ann-rate');
    h.style.cssText = 'all:initial;display:block;margin:8px 0 2px';
    const sr = h.attachShadow({mode: 'open'});
    sr.innerHTML = `<style>
      .r{display:flex;flex-wrap:wrap;align-items:center;gap:5px;font:600 13px/1 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--rink,#555)}
      button{font:inherit;color:inherit;background:none;border:1px solid var(--rline,#8886);border-radius:6px;padding:6px 11px;cursor:pointer;min-height:30px}
      button:hover{border-color:currentColor}
      button[data-v=pass].on{background:#0f7f62;border-color:#0f7f62;color:#fff}
      button[data-v=fail].on{background:#b23f2c;border-color:#b23f2c;color:#fff}
      .c{border-style:dashed;font-weight:500}
      @media (pointer:coarse){button{min-height:38px;padding:8px 14px}}
    </style><div class="r" role="group" aria-label="Your verdict"><button type="button" data-v="pass">${OPTION_MARK.pass} Pass</button><button type="button" data-v="fail">${OPTION_MARK.fail} Fail</button><button type="button" class="c" data-c="1">Comment</button></div>`;
    sr.addEventListener('click', e => {
      e.stopPropagation();
      const b = e.target.closest('button'); if (!b) return;
      if (b.dataset.c) { const r = b.getBoundingClientRect(); const a = spotAnchor(el, {clientX: r.left, clientY: r.top}); a.option = el.dataset.option; a.spot.label = optionTitle(el); send({t: 'spot', anchor: a, rect: {x: r.left, y: r.top}}); return; }
      const now = (ratings[el.dataset.option] || {}).verdict, v = now === b.dataset.v ? null : b.dataset.v;
      ratings[el.dataset.option] = v ? {verdict: v} : undefined; paintOptions();
      send({t: 'rate', id: el.dataset.option, title: optionTitle(el), verdict: v, options: optionList()});
    });
    el.appendChild(h);
  }
  paintOptions();
}
function paintOptions() {
  const d = isDark();
  for (const el of optionEls()) {
    const h = el.querySelector(':scope > ann-rate'); if (!h || !h.shadowRoot) continue;
    h.style.setProperty('--rink', d ? '#ccc' : '#444'); h.style.setProperty('--rline', d ? '#555' : '#bbb');
    const v = (ratings[el.dataset.option] || {}).verdict;
    h.shadowRoot.querySelectorAll('button[data-v]').forEach(b => { b.classList.toggle('on', b.dataset.v === v); b.setAttribute('aria-pressed', String(b.dataset.v === v)); });
  }
}

/* ---------- a revisions legend the page may carry: a JSON script tag with data-revisions, [{id,label,summary}], and data-revision="<id>" on what changed ---------- */
function revisions() {
  try {
    const raw = document.querySelector('script[type="application/json"][data-revisions]');
    const list = raw ? JSON.parse(raw.textContent) : [];
    return Array.isArray(list) ? list.slice(-6).map(r => ({id: String(r.id).slice(0, 40), label: String(r.label || r.id).slice(0, 80), summary: String(r.summary || '').slice(0, 300),
      n: document.querySelectorAll('[data-revision="' + CSS.escape(String(r.id)) + '"]').length})) : [];
  } catch (_) { return []; }
}
function reveal(id) {
  const els = [...document.querySelectorAll('[data-revision="' + CSS.escape(String(id)) + '"]')];
  let i = 0;
  const step = () => {
    if (i >= els.length) { draftEl = null; placeDraftBox(); return; }
    const el = els[i++]; el.scrollIntoView({block: 'center'}); draftEl = el; placeDraftBox(); setTimeout(step, 1100);
  };
  step();
}

/* His place after a revision. A page that builds itself after load is still short when the shell asks, and the browser clamps: try again while it grows, until he moves. */
function backTo(x, y) {
  const el = document.scrollingElement, t0 = Date.now(); if (!el) return;
  let moved = false; const stop = () => { moved = true; };
  for (const ev of ['wheel', 'touchstart', 'keydown', 'pointerdown']) addEventListener(ev, stop, {capture: true, passive: true, once: true});
  const go = () => { if (moved) return; el.scrollTo({left: x, top: y, behavior: 'instant'});
    if (Math.abs(el.scrollTop - y) > 2 && Date.now() - t0 < 3000) setTimeout(go, 120); };
  go();
}

/* ---------- theme ---------- */
function themeNow() { const t = document.documentElement.dataset.theme; return t === 'dark' || t === 'light' ? t : ''; }
function isDark() {
  const lum = el => { const m = /rgba?\(([\d.]+)[ ,]+([\d.]+)[ ,]+([\d.]+)(?:[ ,/]+([\d.]+))?/.exec(getComputedStyle(el).backgroundColor);
    if (!m || (m[4] !== undefined && +m[4] < .5)) return null; return .2126 * m[1] + .7152 * m[2] + .0722 * m[3]; };
  const l = lum(document.body); if (l !== null) return l < 128;
  const h = lum(document.documentElement); if (h !== null) return h < 128;
  return matchMedia('(prefers-color-scheme:dark)').matches && !!document.querySelector('meta[name=color-scheme][content*=dark]');
}

/* ---------- the bar's corner: the page's own button or words kept there win (KGMoN's receipts, a course's hint); the bar takes the other corner ---------- */
function cornerBusy(r) {
  const still = document.documentElement.scrollHeight <= innerHeight + 2;   // a page that does not scroll: all of it stays under the bar
  for (const el of document.body.querySelectorAll('*')) {
    if (el === host || el.childElementCount && !el.matches(CONTROL)) continue;
    const b = el.getBoundingClientRect();
    if (!b.width || !b.height || b.right <= r.x || b.left >= r.x + r.w || b.bottom <= r.y || b.top >= r.y + r.h) continue;
    if (!el.textContent.trim() && !el.matches(CONTROL)) continue;
    if (el.closest('script,style,svg,canvas,ann-rate') || getComputedStyle(el).visibility === 'hidden' || getComputedStyle(el).opacity === '0') continue;
    if (still) return true;
    for (let p = el; p && p !== document.documentElement; p = p.parentElement) if (/fixed|sticky/.test(getComputedStyle(p).position)) return true;
  }
  return false;
}

/* ---------- events ---------- */
let selTimer = 0;
function selRange() {
  const s = getSelection();
  if (!s || s.isCollapsed || !s.rangeCount || !String(s).trim()) return null;
  return s.getRangeAt(0);
}
function selNow() {
  const r = selRange();
  if (!r) { if (selNow.had) { selNow.had = false; send({t: 'sel', anchor: null}); } return; }
  const a = textAnchor(r); if (!a) return;
  const rs = r.getClientRects(), last = rs[rs.length - 1] || r.getBoundingClientRect();
  selNow.had = true;
  send({t: 'sel', anchor: a, rect: {x: last.right, y: last.bottom, t: rs[0] ? rs[0].top : last.top}});
}
function selSoon() { clearTimeout(selTimer); selTimer = setTimeout(selNow, 180); }
const target = e => (e.composedPath && e.composedPath()[0] && e.composedPath()[0].nodeType === 1 ? e.composedPath()[0] : e.target);
/* What a voice note is anchored on, lit for a moment so he sees it (Addendum 6). */
function ring(el) {
  if (!root || !el || !el.getBoundingClientRect) return;
  const r = el.getBoundingClientRect(), d = document.createElement('div');
  d.className = 'vring';
  d.style.cssText = `position:fixed;left:${r.left - 3}px;top:${r.top - 3}px;width:${r.width + 6}px;height:${r.height + 6}px;box-sizing:border-box;border:2px solid #e0a040;` +
    'border-radius:6px;box-shadow:0 0 0 4px rgba(224,160,64,.25);pointer-events:none;transition:opacity .6s;opacity:1';
  root.append(d);
  setTimeout(() => { d.style.opacity = '0'; }, 900);
  setTimeout(() => d.remove(), 1600);
}
function setArm(on) {
  armed = !!on; document.documentElement.classList.toggle('ann-arm', armed);
  if (!armed) hoverEl = null; placeDraftBox();
}
/* ---------- a page's own frames ---------- */
const UP = new Set(['spot', 'sel', 'pin', 'press', 'key', 'ptt-down', 'ptt-up']);      // all a frame may say to the shell, through here. Its ready never goes up: the shell alone knows which page it loaded
const toKid = (w, k, m) => { try { w.postMessage(Object.assign({ann: 1}, m, m.t === 'pins' ? {me: k.frame} : null), '*'); } catch (_) {} };
const toKids = m => { for (const [w, k] of kids) toKid(w, k, m); };
const pinsMsg = () => ({t: 'pins', list: allPins, hide, ratings});
function fromKid(e) {
  const w = e.source, m = e.data.m, f = [...document.querySelectorAll('iframe')].find(x => x.contentWindow === w);
  if (!f || !m || typeof m !== 'object') return;
  if (m.t === 'ready') {
    const rel = typeof m.rel === 'string' ? m.rel : '';
    const k = {frame: rel && rel !== window.ANN_REL ? rel : window.ANN_REL + '#' + (f.id || f.title || 'frame'), states: {}};     // a frame with no page of its own (srcdoc) is named by its place in this page
    kids.set(w, k);
    toKid(w, k, pinsMsg()); toKid(w, k, {t: 'arm', on: armed}); if (rawDraft) toKid(w, k, {t: 'draft', anchor: rawDraft}); if (hot) toKid(w, k, {t: 'hot', id: hot});
    return;
  }
  const k = kids.get(w); if (!k) return;
  if (m.t === 'where') { k.states = m.states && typeof m.states === 'object' ? m.states : {}; report(); return; }
  if (!UP.has(m.t)) return;
  const out = Object.assign({}, m), r = f.getBoundingClientRect(), sx = f.offsetWidth ? r.width / f.offsetWidth : 1, sy = f.offsetHeight ? r.height / f.offsetHeight : 1;
  if (m.anchor) out.anchor = Object.assign({}, m.anchor, {frame: m.anchor.frame || k.frame});
  if (m.rect) {
    const X = v => r.left + f.clientLeft * sx + v * sx, Y = v => r.top + f.clientTop * sy + v * sy, q = {};
    for (const [n, go] of [['x', X], ['l', X], ['y', Y], ['t', Y], ['b', Y]]) if (typeof m.rect[n] === 'number') q[n] = go(m.rect[n]);
    out.rect = q;
  }
  send(out);
}
/* A frame the page writes itself (srcdoc) has no server to put the layer in it, and in a sandbox a fresh origin of its own: the layer goes into what the page wrote, as the server does for a served page. */
function adopt(f) {
  const html = f.getAttribute('srcdoc'), src = document.getElementById('ann-layer'), css = document.getElementById('ann-style');
  if (!html || !src || html.includes('<script id="ann-layer">')) return;
  f.setAttribute('srcdoc', html + (css ? css.outerHTML : '') + '<script id="ann-layer">' + src.textContent + '</' + 'script>');
}
function wire() {
  document.querySelectorAll('iframe[srcdoc]').forEach(adopt);
  new MutationObserver(ms => { for (const m of ms) {
    if (m.type === 'attributes') { if (m.target.localName === 'iframe') adopt(m.target); continue; }
    for (const n of m.addedNodes) if (n.nodeType === 1) { if (n.matches('iframe[srcdoc]')) adopt(n); else if (n.firstElementChild) n.querySelectorAll('iframe[srcdoc]').forEach(adopt); }
  } }).observe(document.documentElement, {subtree: true, childList: true, attributes: true, attributeFilter: ['srcdoc']});
  addEventListener('message', e => {
    if (e.data && e.data.ann === 2 && e.source !== parent) { fromKid(e); return; }
    if (e.source !== parent || !e.data || !e.data.ann) return;
    const m = e.data;
    if (m.t === 'pins') {
      if (typeof m.me === 'string') me = m.me;
      allPins = Array.isArray(m.list) ? m.list : []; hide = !!m.hide; dirty = true;
      pins = allPins.filter(p => (p.frame || '') === me);
      ratings = m.ratings && typeof m.ratings === 'object' ? m.ratings : {}; paintOptions();
      relocate(); drawPins(); toKids(pinsMsg());
    } else if (m.t === 'rows') rowWords(m.rows);
    else if (m.t === 'arm') { setArm(m.on); toKids({t: 'arm', on: armed}); }
    else if (m.t === 'goto') { hot = m.id; dirty = true; relocate(); drawPins(); goTo(m.id); toKids(m); }
    else if (m.t === 'hot') { toKids(m); if (hot !== m.id) { hot = m.id || ''; relocate(); drawPins(); } }
    else if (m.t === 'theme') { if ((m.theme === 'dark' || m.theme === 'light') && themeNow() !== m.theme) { document.documentElement.dataset.theme = m.theme; window.dispatchEvent(new CustomEvent('themechange', {detail: m.theme})); } }
    else if (m.t === 'frag') frag(String(m.text || ''));
    else if (m.t === 'corner') send({t: 'corner', side: cornerBusy(m.right) && !cornerBusy(m.left) ? 'left' : 'right'});
    else if (m.t === 'restore') backTo(+m.x || 0, +m.y || 0);
    else if (m.t === 'been' && document.querySelector('meta[name="keep-place"]')) dispatchEvent(new CustomEvent('ann-been', {detail: Array.isArray(m.ids) ? m.ids.map(String) : []}));
    else if (m.t === 'reveal') reveal(m.id);
    else if (m.t === 'draft') {
      rawDraft = m.anchor || null; toKids(m);
      draft = rawDraft && (rawDraft.frame || '') === me ? rawDraft : null;
      if (draft && draft.quote) { const s = getSelection(); if (s) s.removeAllRanges(); }
      draftEl = null;
      if (draft && draft.spot) { const f = locateSpot(draft.spot); draftEl = f ? f.el : null; }
      draftPaint(); placeDraftBox();
    }
  });
  new MutationObserver(() => { tone(); send({t: 'theme', theme: themeNow(), dark: isDark()}); })
    .observe(document.documentElement, {attributes: true, attributeFilter: ['data-theme']});
  addEventListener('themechange', () => { tone(); send({t: 'theme', theme: themeNow(), dark: isDark()}); });
  new MutationObserver(() => { dirty = true; }).observe(document.body, {childList: true, subtree: true, characterData: true});
  /* a click never stops here: the page's own handler runs too, armed or not. Only a link that would leave the page waits, armed. */
  addEventListener('click', e => {
    if (!armed && !e.altKey) return;
    if (selRange()) return;
    const el = target(e);
    if (!el || el === host || !el.getBoundingClientRect) return;
    if (e.ctrlKey || e.metaKey) return;                                  // Ctrl+click follows a link, armed or not
    if (!e.altKey && isControl(el)) return;          // armed, a control is a control: it works, and the mode stays
    const a = el.closest && el.closest('a[href]');
    if (a && !(a.getAttribute('href') || '').startsWith('#')) e.preventDefault();
    send({t: 'spot', anchor: spotAnchor(el, e), rect: {x: e.clientX, y: e.clientY}});
    setArm(false);
  }, true);
  /* a link to another Workbench page: the whole tab goes there, shell and all */
  if (!NESTED) addEventListener('click', e => {                         // a link inside a page's own frame stays that page's business
    if (e.defaultPrevented || armed || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
    const a = e.target.closest && e.target.closest('a[href]');
    if (!a) return;
    let u; try { u = new URL(a.href); } catch (_) { return; }
    // a report may carry the desk's address, target=_blank as the report kit writes it: off the desk that is the phone itself, so it comes through this door
    const desk = /^(?:127\.0\.0\.1|localhost):8380$/.test(u.host) && !/^(?:127\.0\.0\.1|localhost|\[::1\])$/.test(location.hostname);
    if (a.target && a.target !== '_self' && !desk) return;
    if ((u.host === location.host || desk) && /^\/api\/(board\/file|annotate\/view)$/.test(u.pathname) && !(u.pathname === location.pathname && u.search === location.search)) {
      e.preventDefault(); send({t: 'nav', href: u.pathname + u.search + u.hash});
    }
  });
  addEventListener('pointerdown', e => { send({t: 'press'}); }, true);
  /* Push-to-talk on the spot (Addendum 6, "have my mouse on a certain location ... with no clicking, just from my mouse position"): a mouse
     side button held over the page anchors a voice note on what is under the pointer. Back and Forward never fire here. The shell records only with a
     real press behind it (its user activation), so a page's own script posting ptt-down starts nothing. */
  const SIDE = b => b === 3 || b === 4;
  addEventListener('mousedown', e => {
    if (!SIDE(e.button)) return;
    e.preventDefault(); e.stopPropagation();
    let el = document.elementFromPoint(e.clientX, e.clientY);
    if (el === host) el = null;
    const anchor = el && el !== document.documentElement && el !== document.body ? spotAnchor(el, e) : null;
    if (anchor) { const o = el.closest('[data-option]'); if (o) anchor.option = o.dataset.option; }
    ring(el);
    send({t: 'ptt-down', anchor, rect: {x: e.clientX, y: e.clientY}});
  }, true);
  addEventListener('mouseup', e => { if (SIDE(e.button)) { e.preventDefault(); e.stopPropagation(); send({t: 'ptt-up'}); } }, true);
  addEventListener('auxclick', e => { if (SIDE(e.button)) e.preventDefault(); }, true);
  addEventListener('pointermove', e => {
    if (!armed) return;
    let el = target(e); if (isControl(el)) el = null;     // a control takes no comment: nothing lights
    if (el !== hoverEl) { hoverEl = el; placeDraftBox(); }
  }, {capture: true, passive: true});
  addEventListener('keydown', e => {
    if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
    const f = e.target;
    if (f && (f.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(f.tagName))) return;
    if (e.key === 'c' || e.key === 'Escape') send({t: 'key', key: e.key});
  });
  document.addEventListener('selectionchange', selSoon);
  addEventListener('mouseup', () => setTimeout(selNow, 0));
  let raf = 0;
  let keep = 0;
  const again = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(() => { place(); if (selNow.had) selNow(); });
    clearTimeout(keep); keep = setTimeout(() => { const el = document.scrollingElement; if (el) send({t: 'scroll', x: el.scrollLeft, y: el.scrollTop}); }, 300); };
  addEventListener('scroll', again, {capture: true, passive: true});
  addEventListener('resize', again);
  document.addEventListener('toggle', () => { place(); report(); }, true);
  /* what moves on its own (SVG motion, a sheet that opens): pins follow at 4 Hz; a changed DOM re-finds them at most once a second. Nothing runs with no pins. */
  let tick = 0;
  setInterval(() => {
    if (document.hidden || (!pins.length && !armed && !draftEl && !dirty && !kids.size)) return;
    place();
    if (++tick % 4 === 0) { if (dirty) { relocate(); options(); } else report(); }
  }, 250);
}
/* A report's own rows (the kit's Send, baked into each page, so this is the one place that reaches old reports too). The kit knows one fixed line for "waiting":
   here it reads what the agent really does. His words and the answer go under the box he typed in: on a row low on the screen they came in below the fold ("i feel like put my answer and the agents only when the agents answer is done"), so a row he used follows them, as long as he has not gone elsewhere on the page. */
const FIXED_WAIT = /^The worker has it and is answering$/, BAR_ROOM = 90;
let rowText = {}, rowSaid = {};
const rowOf = n => n.closest && n.closest('[data-fb]');
function rowWord(st) {
  const s = rowOf(st), w = s && rowText[s.dataset.fb];
  if (!w || st.classList.contains('bad') || st.textContent === w) return;
  if (FIXED_WAIT.test(st.textContent) || st.textContent === rowSaid[s.dataset.fb]) { st.textContent = w; rowSaid[s.dataset.fb] = w; }
}
function rowWords(rows) { rowText = rows && typeof rows === 'object' ? rows : {}; document.querySelectorAll('[data-fb] .fb-st').forEach(rowWord); }
const usedRows = new WeakSet(), rowCount = new WeakMap();
const usedRow = e => { const s = rowOf(e.target); if (s) usedRows.add(s); };
document.addEventListener('pointerdown', usedRow, true);
document.addEventListener('keydown', usedRow, true);
function follow(ms) {
  const n = ms.childElementCount, was = rowCount.get(ms) || 0, s = rowOf(ms);
  rowCount.set(ms, n);
  if (n <= was || !s || !usedRows.has(s)) return;
  const r = s.getBoundingClientRect();
  if (r.bottom < 0 || r.top > innerHeight) return;
  ms.lastElementChild.style.scrollMarginBottom = BAR_ROOM + 'px';
  ms.lastElementChild.scrollIntoView({block: 'nearest', behavior: 'instant'});      // the kit's pages scroll smoothly: this one is not to take a moment
}
new MutationObserver(ms => { for (const m of ms) { const c = m.target.classList; if (!c) continue; if (c.contains('fb-st')) rowWord(m.target); else if (c.contains('fb-ms')) follow(m.target); } })
  .observe(document.documentElement, {subtree: true, childList: true});
if (document.body) boot(); else document.addEventListener('DOMContentLoaded', boot);
})();
