/* Workbench shell — DOM helpers, formatting, icons, menus, zoomable, markdown, file links & theme. */
(() => {
  'use strict';

  const S = (window.__WBshell = window.__WBshell || {});

  S.LS = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : v; } catch (_) { return d; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) {} },
    del(k) { try { localStorage.removeItem(k); } catch (_) {} },
    json(k, d) { try { const v = JSON.parse(localStorage.getItem(k)); return v === null || v === undefined ? d : v; } catch (_) { return d; } },
    put(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) {} },
  };
  const LS = S.LS;

  const state = S.state = {
    projects: [], archived: [], panes: [], src: {}, guest: null,
    cells: [], sizes: null, active: 0, drop: null,
    solo: false, pinned: false, zoom: 1, mounts: 0, booted: false,
  };

  /* ── DOM ── */
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === false || v === undefined) continue;
      if (k === 'class') n.className = v;
      else if (k === 'html') n.innerHTML = v;
      else if (k === 'style' && typeof v === 'object') Object.assign(n.style, v);
      else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? '' : v);
    }
    for (const c of kids.flat(9)) {
      if (c === null || c === undefined || c === false) continue;
      n.append(c.nodeType ? c : String(c));
    }
    return n;
  };
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const css = v => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  const clear = n => { while (n.firstChild) n.removeChild(n.firstChild); return n; };
  /* True while the user holds a text selection inside `root`: a timer-driven redraw waits for the next beat. */
  const selecting = root => {
    const s = getSelection();
    return !!(s && root && !s.isCollapsed && s.rangeCount && String(s).trim() && root.contains(s.anchorNode));
  };
  const qs = o => new URLSearchParams(
    Object.entries(o || {}).filter(([, v]) => v !== undefined && v !== null)).toString();

  /* ── formatting helpers ── */
  const fmt = {
    r2: v => (v == null || !isFinite(v)) ? '—' : Number(v).toFixed(3),
    d: v => (v == null || !isFinite(v)) ? '—' : (v >= 0 ? '+' : '') + Number(v).toFixed(4),
    bytes: b => (b == null || !isFinite(b)) ? '—' : b < 1024 ? b + ' B' : b < 1048576 ? (b / 1024).toFixed(0) + ' KB'
      : b < 1073741824 ? (b / 1048576).toFixed(1) + ' MB' : (b / 1073741824).toFixed(2) + ' GB',
    n: v => (v == null || !isFinite(Number(v))) ? '—' : Number(v).toLocaleString(),
    dur: s => (s == null || !isFinite(Number(s))) ? '—'
      : +s < 60 ? (+s).toFixed(0) + 's' : +s < 3600 ? (+s / 60).toFixed(1) + 'm' : (+s / 3600).toFixed(1) + 'h',
    date: t => String(t || '').slice(0, 10),
    eur: v => v == null || !isFinite(v) ? '—' : !v ? '€0' : Math.abs(v) < 0.01 ? '<€0.01'
      : '€' + (Math.abs(v) >= 100 ? Math.round(v).toLocaleString('en-US') : Math.abs(v) >= 10 ? v.toFixed(1).replace(/\.0$/, '') : v.toFixed(2)),
  };
  const ago = t => {
    if (t == null || !isFinite(Number(t))) return '';
    const m = Math.max(0, (Date.now() / 1000 - Number(t)) / 60);
    return m < 1 ? 'now' : m < 60 ? Math.round(m) + 'm' : m < 1440 ? Math.round(m / 60) + 'h' : Math.round(m / 1440) + 'd';
  };

  /* ── inline SVG icons (inherit currentColor, 16-unit grid) ── */
  const SVG = body =>
    '<svg class="wbi" viewBox="0 0 16 16" fill="none" stroke="currentColor" ' +
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" ' +
    'aria-hidden="true" focusable="false">' + body + '</svg>';

  const ICON = {
    minimize: SVG('<path d="M3.5 12.5h9"/>'),
    theme: {
      light: SVG('<circle cx="8" cy="8" r="3.1"/><path d="M8 .9v1.7M8 13.4v1.7M2.6 2.6l1.2 1.2' +
                 'M12.2 12.2l1.2 1.2M.9 8h1.7M13.4 8h1.7M2.6 13.4l1.2-1.2M12.2 3.8l1.2-1.2"/>'),
      dark: SVG('<path d="M13.4 9.9A5.9 5.9 0 0 1 6.1 2.6 6 6 0 1 0 13.4 9.9z" fill="currentColor"/>'),
    },
    popout: SVG('<path d="M9.4 2.3h4.3v4.3"/><path d="M13.7 2.3 8.2 7.8"/>' +
                '<path d="M12.1 9.7v2.8a1.4 1.4 0 0 1-1.4 1.4H3.8a1.4 1.4 0 0 1-1.4-1.4V5.6' +
                'a1.4 1.4 0 0 1 1.4-1.4h2.8"/>'),
    closeGap: SVG('<path class="xs" pathLength="100" d="M3.4 3.4 12.6 12.6"/><path class="xs" pathLength="100" d="M12.6 3.4 3.4 12.6"/>'),
    zoomIn: SVG('<path d="M8 3.3v9.4M3.3 8h9.4"/>'),
    zoomOut: SVG('<path d="M3.3 8h9.4"/>'),
    add: SVG('<rect x="1.8" y="2.7" width="12.4" height="10.6" rx="1.7"/><path d="M8 5.8v4.4M5.8 8h4.4"/>'),
    left: SVG('<path d="M9.6 3.4 5 8l4.6 4.6"/>'),
    right: SVG('<path d="M6.4 3.4 11 8l-4.6 4.6"/>'),
    home: SVG('<rect x="1.6" y="2.7" width="12.8" height="10.6" rx="1.6"/><path d="M1.6 6.2h12.8"/>'),
  };
  const themeIcon = t => ICON.theme[t] || ICON.theme.dark;

  /* ── theme: two states, dark by default ── */
  function themeNow() {
    return LS.get('wb-theme', 'dark') === 'light' ? 'light' : 'dark';
  }
  function applyTheme(next, broadcast = true) {
    next = next === 'light' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    LS.set('wb-theme', next);
    $$('.themeBtn').forEach(b => {
      b.title = `theme: ${next} (click for ${next === 'dark' ? 'light' : 'dark'})`;
      b.setAttribute('aria-label', 'theme: ' + next);
      b.innerHTML = themeIcon(next);
    });
    state.cells.forEach(c => {
      if (!c.impl) return;
      if (c.impl.onTheme) { try { c.impl.onTheme(); } catch (e) { console.error(e); } }
      else S.mountCell(c);
    });
    S.deliver('theme', next, !broadcast);
    if (broadcast) S.send({t: 'theme', v: next});
  }
  function cycleTheme() { applyTheme(themeNow() === 'dark' ? 'light' : 'dark'); }

  /* ── menus ── */
  function closeMenus() { $$('.wbmenu').forEach(m => m.remove()); }
  document.addEventListener('pointerdown', e => {
    if (e.button === 3 || e.button === 4) return;   // side buttons are push-to-talk (ptt.js)
    if (!e.target.closest || (!e.target.closest('.wbmenu') && !e.target.closest('[data-menu]'))) closeMenus();
  }, true);
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeMenus(); });

  function menu(anchor, items) {
    const open = $('.wbmenu');
    closeMenus();
    if (open && open.dataset.owner === anchor.dataset.menu) return;
    const m = el('div', {class: 'wbmenu'});
    m.dataset.owner = anchor.dataset.menu || '';
    items.filter(Boolean).forEach(it => {
      if (it === '-') return void m.append(el('div', {class: 'wbmsep'}));
      if (it.head) return void m.append(el('div', {class: 'wbmhead'}, it.head));
      const item = el('button', {class: 'wbmitem', 'aria-checked': it.on ? 'true' : null,
        disabled: it.disabled || null,
        onclick: e => { closeMenus(); it.run && it.run(e); }},
        el('span', {class: 'wbmg', html: it.glyph || ''}),
        el('span', {class: 'grow'}, it.label),
        it.hint ? el('span', {class: 'wbmhint'}, it.hint) : null);
      m.append(it.side ? el('div', {class: 'wbmrow'}, item, it.side) : item);
    });
    document.body.append(m);
    const r = anchor.getBoundingClientRect(), mw = m.offsetWidth, mh = m.offsetHeight;
    m.style.top = Math.max(6, Math.min(r.bottom + 5, window.innerHeight - mh - 6)) + 'px';
    m.style.right = Math.max(6, Math.min(window.innerWidth - r.right, window.innerWidth - mw - 6)) + 'px';
    return m;
  }

  /* ── zoom / pan (wheel, drag, two-finger pinch, double-tap/dblclick) ── */
  const ZOOMS = new Set();
  function zoomable(target, opts = {}) {
    ZOOMS.forEach(z => { if (!z.wrap.isConnected) z.destroy(); });
    const {min = 0.15, max = 24, hud = true, fitOnLoad = true, dblclick = null} = opts;
    const ac = new AbortController();
    const sig = {signal: ac.signal};
    const wrap = el('div', {class: 'zoomwrap'});
    target.classList.add('zoomtarget');
    target.draggable = false;
    target.setAttribute && target.setAttribute('draggable', 'false');
    target.parentNode && target.parentNode.insertBefore(wrap, target);
    wrap.append(target);
    wrap.addEventListener('dragstart', e => e.preventDefault(), sig);
    let s = 1, x = 0, y = 0, natW = 0, natH = 0;
    const wz = () => wrap.currentCSSZoom || 1;
    const readout = hud ? el('div', {class: 'zoomhud'}, '100%') : null;
    if (readout) wrap.append(readout);

    const apply = () => {
      target.style.transform = `translate(${x}px,${y}px) scale(${s})`;
      if (readout) readout.textContent = Math.round(s * 100) + '%';
    };
    function natural() {
      natW = target.offsetWidth || target.naturalWidth || target.width ||
             target.getBoundingClientRect().width / (s || 1) / wz();
      natH = target.offsetHeight || target.naturalHeight || target.height ||
             target.getBoundingClientRect().height / (s || 1) / wz();
      return natW && natH;
    }
    function fit() {
      if (dead || !natural()) return;
      const r = wrap.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const w = r.width / wz(), h = r.height / wz();
      s = Math.min(w / natW, h / natH);
      x = (w - natW * s) / 2; y = (h - natH * s) / 2;
      apply();
    }
    wrap.addEventListener('wheel', e => {
      e.preventDefault();
      const r = wrap.getBoundingClientRect();
      const px = (e.clientX - r.left) / wz(), py = (e.clientY - r.top) / wz();
      const k = Math.exp(-e.deltaY * 0.0016);
      const ns = Math.min(max, Math.max(min, s * k));
      x = px - (px - x) * (ns / s); y = py - (py - y) * (ns / s);
      s = ns; apply();
    }, {passive: false, signal: ac.signal});
    let dragging = false, lx = 0, ly = 0;
    let tapAt = 0, tapX = 0, tapY = 0, moved = 0, firedAt = -1e9;
    const fireDouble = e => { firedAt = e.timeStamp; (dblclick || fit)(e); };
    const pointers = new Map();
    let pinchD0 = 0, pinchS0 = 1, anchorCX = 0, anchorCY = 0;
    function startPinch() {
      const [a, b] = [...pointers.values()];
      pinchD0 = Math.hypot(b.x - a.x, b.y - a.y) || 1;
      pinchS0 = s;
      const r = wrap.getBoundingClientRect();
      const mx = ((a.x + b.x) / 2 - r.left) / wz(), my = ((a.y + b.y) / 2 - r.top) / wz();
      anchorCX = (mx - x) / s; anchorCY = (my - y) / s;
      dragging = false;
      wrap.classList.add('dragging');
    }
    function pinchMove() {
      const [a, b] = [...pointers.values()];
      const d = Math.hypot(b.x - a.x, b.y - a.y) || 1;
      const r = wrap.getBoundingClientRect();
      const mx = ((a.x + b.x) / 2 - r.left) / wz(), my = ((a.y + b.y) / 2 - r.top) / wz();
      const ns = Math.min(max, Math.max(min, pinchS0 * (d / pinchD0)));
      x = mx - anchorCX * ns; y = my - anchorCY * ns;
      s = ns; apply();
    }
    wrap.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      e.preventDefault();
      try { wrap.setPointerCapture(e.pointerId); } catch (_) {}
      pointers.set(e.pointerId, {x: e.clientX, y: e.clientY});
      if (pointers.size === 1) {
        moved = 0; dragging = true; lx = e.clientX; ly = e.clientY;
        wrap.classList.add('dragging');
      } else if (pointers.size === 2) {
        startPinch();
      }
    }, sig);
    wrap.addEventListener('pointermove', e => {
      if (!pointers.has(e.pointerId)) return;
      pointers.set(e.pointerId, {x: e.clientX, y: e.clientY});
      if (pointers.size >= 2) { pinchMove(); return; }
      if (!dragging) return;
      moved += Math.abs(e.clientX - lx) + Math.abs(e.clientY - ly);
      x += (e.clientX - lx) / wz(); y += (e.clientY - ly) / wz(); lx = e.clientX; ly = e.clientY; apply();
    }, sig);
    const stop = e => {
      if (!pointers.has(e.pointerId)) return;
      if (e.type === 'pointerup' && pointers.size === 1 && moved < 6) {
        const t = e.timeStamp;
        if (t - tapAt < 420 && Math.abs(e.clientX - tapX) < 24 && Math.abs(e.clientY - tapY) < 24) {
          tapAt = 0; fireDouble(e);
        } else { tapAt = t; tapX = e.clientX; tapY = e.clientY; }
      }
      pointers.delete(e.pointerId);
      try { wrap.releasePointerCapture(e.pointerId); } catch (_) {}
      if (pointers.size === 0) {
        dragging = false; wrap.classList.remove('dragging');
      } else if (pointers.size === 1) {
        const [pt] = pointers.values();
        dragging = true; lx = pt.x; ly = pt.y;
        wrap.classList.add('dragging');
      } else {
        startPinch();
      }
    };
    wrap.addEventListener('pointerup', stop, sig);
    wrap.addEventListener('pointercancel', stop, sig);
    wrap.addEventListener('dblclick', e => {
      if (e.timeStamp - firedAt < 400) return;
      fireDouble(e);
    }, sig);
    if (fitOnLoad) {
      if (target.complete || !('complete' in target)) requestAnimationFrame(fit);
      target.addEventListener && target.addEventListener('load', fit, sig);
    }
    const ro = new ResizeObserver(() => { if (s === 1 || !natW) fit(); });
    ro.observe(wrap);
    let dead = false;
    const inst = {
      wrap, fit, get scale() { return s; },
      zoom(k) { s = Math.min(max, Math.max(min, s * k)); apply(); },
      reset() { s = 1; x = 0; y = 0; apply(); },
      destroy() {
        if (dead) return;
        dead = true;
        try { ro.disconnect(); } catch (_) {}
        try { ac.abort(); } catch (_) {}
        ZOOMS.delete(inst);
      },
    };
    ZOOMS.add(inst);
    return inst;
  }

  /* ── markdown + KaTeX math + workspace file links ──
     SECURITY-RELEVANT: untrusted input (prompt-injected replies, repo .md).
     Always escape quotes & angle brackets; allow only safe URL schemes. */
  const MD_SCHEME = /^(?:https?|mailto):/i;
  function safeURL(u) {
    const t = String(u).replace(/[\u0000-\u0020\u007f]/g, '');
    if (!t || /^\/\//.test(t)) return null;
    if (/^[a-z][a-z0-9+.\-]*:/i.test(t)) return MD_SCHEME.test(t) ? t : null;
    return t;
  }
  const MATH_CUR_NUM = /^(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[kKmMbBtT](?![A-Za-z0-9]))?/;
  function mathEscaped(s, idx) {
    let n = 0;
    for (let k = idx - 1; k >= 0 && s[k] === '\\'; k--) n++;
    return (n & 1) === 1;
  }
  function mathFindClosing(s, start, closeStr, multiline) {
    const nl = multiline ? -1 : s.indexOf('\n', start);
    const lim = nl === -1 ? s.length : nl;
    for (let k = start; k <= lim - closeStr.length; k++) {
      if (s[k] === '\\') {
        if (closeStr[0] === '\\' && s.startsWith(closeStr, k)) return k;
        k++; continue;
      }
      if (s.startsWith(closeStr, k)) return k;
    }
    return -1;
  }
  function mathCurrencyStart(inner) {
    const m = MATH_CUR_NUM.exec(inner);
    if (!m) return false;
    const rest = inner.slice(m[0].length);
    if (!rest) return false;
    if (/^[)\]}]/.test(rest)) return true;
    if (/^(?:\*\*|__|~~)/.test(rest)) return true;
    if (/^[–—~"']/.test(rest)) return true;
    if (/^[.;:!?](?:\s|$)/.test(rest)) return true;
    if (/^,\s+(?:[A-Za-z]{2,}|[*_("'])/.test(rest)) return true;
    if (/^\/[A-Za-z]{2,}[\s,.;:!?)\]*"'–—+-]/.test(rest)) return true;
    if (/^\s+(?:[A-Za-z]{2,}(?:[,.;:!?]|\s+[A-Za-z])|[aA]\s+[A-Za-z]{2,}|[*_~"'–—])/.test(rest)) return true;
    return false;
  }
  function mathBadInlineTail(inner, after) {
    if (/(?:\*\*|__|~~)$/.test(inner)) return true;
    const last = inner[inner.length - 1];
    if (!mathEscaped(inner, inner.length - 1)) {
      if (/[(\[{–—~"“‘;:\/]/.test(last)) return true;
      if (last === '|' && (inner.indexOf('|') === inner.length - 1 || /[A-Za-z\\]/.test(after))) return true;
      if (/[*_,+\-']/.test(last) && /[A-Za-z0-9\\(\[{]/.test(after)) {
        if (last === '*' && inner.length >= 2 && (inner[inner.length - 2] === '^' || inner[inner.length - 2] === '{'))
          return false;
        return true;
      }
    }
    return false;
  }
  function extractMath(src, pushMath) {
    let out = '', i = 0;
    const L = src.length;
    while (i < L) {
      const ch = src[i];
      if (ch === '`') {
        let k = i;
        while (k < L && src[k] === '`') k++;
        const ticks = src.slice(i, k);
        const nl = src.indexOf('\n', k);
        const lim = nl === -1 ? L : nl;
        const close = src.indexOf(ticks, k);
        if (close !== -1 && close + ticks.length <= lim) {
          out += src.slice(i, close + ticks.length);
          i = close + ticks.length;
        } else { out += ticks; i = k; }
        continue;
      }
      if (ch === '\\') {
        const nx = src[i + 1];
        if (nx === '\\' || nx === '$') { out += ch + nx; i += 2; continue; }
        if (nx === '[' || nx === '(') {
          const disp = nx === '[';
          const end = mathFindClosing(src, i + 2, disp ? '\\]' : '\\)', disp);
          if (end > i + 2) { out += pushMath(src.slice(i + 2, end), disp); i = end + 2; continue; }
          out += ch + nx; i += 2; continue;
        }
        out += ch; i++; continue;
      }
      if (ch === '$') {
        if (src[i + 1] === '$') {
          const end = mathFindClosing(src, i + 2, '$$', true);
          if (end > i + 2) { out += pushMath(src.slice(i + 2, end), true); i = end + 2; continue; }
          out += '$$'; i += 2; continue;
        }
        const prev = i > 0 ? src[i - 1] : '', next = src[i + 1] || '';
        if (next && !/\s/.test(next) && !/[A-Za-z0-9_]/.test(prev)) {
          const nl = src.indexOf('\n', i + 1), lim = nl === -1 ? L : nl;
          let j = -1;
          for (let k = i + 1; k < lim; k++) {
            if (src[k] === '\\') { k++; continue; }
            if (src[k] === '`') break;
            if (src[k] === '$') { j = k; break; }
          }
          if (j > i + 1 && src[j + 1] !== '$' && !/\s/.test(src[j - 1])
              && !/^(?:\d|\.\d)/.test(src.slice(j + 1))) {
            const inner = src.slice(i + 1, j), after = src[j + 1] || '';
            if (!mathCurrencyStart(inner) && !mathBadInlineTail(inner, after)) {
              out += pushMath(inner, false); i = j + 1; continue;
            }
          }
        }
        out += ch; i++; continue;
      }
      out += ch; i++;
    }
    return out;
  }

  const fesc = t => String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  const attr = v => String(v).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  const safeDecode = t => { try { return decodeURIComponent(t); } catch (_) { return t; } };
  const unesc = t => t.replace(/&(amp|lt|gt|quot|#39);/g, (m, e) => ({amp: '&', lt: '<', gt: '>', quot: '"', '#39': "'"})[e]);

  function md(src, opts) {
    if (!src) return '';
    const files = !!(opts && opts.files);
    if (files) src = String(src).replace(/(^[ \t]*```[\s\S]*?^[ \t]*```[ \t]*$)|^([ \t>*_-]*)QUESTION FOR USER\s*:\s*(.*?)(?:[\s;,.]*\bDEFAULT\s*:\s*(.*))?$/gim, (all, fence, pre, q, d) => {
      if (fence) return all;
      let r = '';
      const off = s => String(s || '').replace(/[\s;,.]*\bRECOMMEND(?:S|ED)?\s*:\s*(.*?)(?=[\s;,.]*\bDEFAULT\s*:|$)/i, (m, x) => { r = x; return ''; });
      q = off(q); d = off(d);
      const tail = [r && 'recommend: ' + r, d && 'default: ' + d].filter(Boolean).join('; ');
      return pre + 'Question: ' + q + (tail ? ' (' + tail + ')' : '') + '\n';
    });
    const fences = [];
    src = String(src).replace(/\r\n/g, '\n')
      .replace(/```(\w*)\n([\s\S]*?)```/g, (m, lang, code) =>
        `\uE000F${fences.push(`<pre class="wb-pre"><button type="button" class="wb-copy">Copy</button><code class="lang-${lang}">${fesc(code)}</code></pre>`) - 1}\uE000`);
    const maths = [];
    const tex = (t, display) => {
      const raw = display ? `$$${t}$$` : `$${t}$`;
      if (!window.katex) return fesc(raw);
      try {
        return katex.renderToString(t, {displayMode: display, throwOnError: true,
          trust: false, strict: 'ignore', maxSize: 50, maxExpand: 200, output: 'htmlAndMathml'});
      } catch (_) { return fesc(raw); }
    };
    src = extractMath(src, (body, display) => `\uE000M${maths.push(tex(body, display)) - 1}\uE000`);
    const outside = u => /^https?:/i.test(u) ? ' target="_blank" rel="noopener"' : '';
    const doorURL = u => {
      const m = /^https?:\/\/([^\/?#]+)(.*)$/i.exec(u);
      if (!m) return u;
      const host = m[1].toLowerCase();
      const here = host === location.host.toLowerCase()
        || (/^(?:127\.0\.0\.1|localhost):8380$/.test(host) && !/^(?:127\.0\.0\.1|localhost|\[::1\])$/.test(location.hostname));
      return here ? (m[2].startsWith('/') ? m[2] : '/' + m[2]) : u;
    };
    const inline = t => fesc(t)
      .replace(/`([^`]+)`/g, (m, c) => files && FPATH.test(c) ? fileRef(c, `<code>${c}</code>`) : `<code>${c}</code>`)
      .replace(/!\[([^\]]*)\]\((?:&lt;([^\s<>]+?)&gt;|([^)\s]+))\)/g, (m, alt, ua, ub) => { const u = ua || ub;  // <url> form too (CommonMark; agents/roles/front.md)
        const v = safeURL(u);
        if (v && files) return chatImg(v, alt);
        return v ? `<img src="${attr(v)}" alt="${attr(alt)}">` : alt;
      })
      .replace(/\[\[([^\]]+)\]\]/g, (m, w) => `<a href="#wiki:${attr(encodeURIComponent(w))}" class="wiki">${w}</a>`)
      .replace(/\[([^\]]+)\]\((?:&lt;([^\s<>]+?)&gt;|([^)\s]+))\)/g, (m, label, ua, ub) => { const u = ua || ub;
        if (files && FPATH.test(u)) return fileRef(u, label);
        const v = safeURL(u);
        if (files && v && !/^(?:[a-z][a-z0-9+.-]*:|#|\/api\/|\/\?|\/#)/i.test(v)) return label;
        return v ? `<a href="${attr(doorURL(v))}"${outside(v)}>${label}</a>` : label;
      })
      .replace(/<code>[\s\S]*?<\/code>|<[^>]*>|(^|[\s(])(https?:\/\/[^\s<]+?)(?=[.,;:!?)]*(?:\s|$|<))/g,
        (m, pre, u) => u === undefined ? m : `${pre}<a href="${attr(doorURL(u))}"${outside(u)}>${u}</a>`)
      .replace(/<code>[\s\S]*?<\/code>|<a\b[\s\S]*?<\/a>|<[^>]*>|(^|[\s(\[*])((?:\/|\.\/)?(?:[\w@+~.-]+\/)+[\w@+~.-]*\.(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,10}(?::\d+(?:[-:]\d+)?)?(?:#[\w.:%~+-]+)?)(?=[.,;:!?)\]*]*(?:\s|$|<))/g,
        (m, pre, p) => !files || p === undefined ? m : pre + fileRef(p, p))
      .replace(/<a href="((?:https?:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?)?\/api\/(board\/file|annotate\/view)\?rel=([^"&#]+)([^"]*))"(?: target="_blank" rel="noopener")?>([\s\S]*?)<\/a>/g,
        (m, href, route, rel, rest, label) => {
          if (!files) return m;
          const r = safeDecode(rel);
          let tail = unesc(rest);
          if (route !== 'board/file') tail = tail.includes('#') ? tail.slice(tail.indexOf('#')) : '';
          if (!IMGX.test(r)) return fileAnchor(r, undefined, tail) + label + '</a>';
          return (label.endsWith(href) ? '' : fileAnchor(r) + label + '</a>') + figImg(fileHref(r), r);
        })
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|\W)\*([^*\n]+)\*/g, '$1<em>$2</em>')
      .replace(/(^|\s)_([^_\n]+)_/g, '$1<em>$2</em>')
      .replace(/~~([^~]+)~~/g, '<del>$1</del>');
    const out = []; const lines = src.split('\n');
    let i = 0, list = null;
    const closeList = () => { if (list) { out.push(`</${list}>`); list = null; } };
    while (i < lines.length) {
      const ln = lines[i];
      let m;
      if (/^\s*$/.test(ln)) { closeList(); i++; continue; }
      if ((m = ln.match(/^(#{1,6})\s+(.*)$/))) {
        closeList(); out.push(`<h${m[1].length}>${inline(m[2])}</h${m[1].length}>`); i++; continue;
      }
      if (/^\s*([-*_])\1{2,}\s*$/.test(ln)) { closeList(); out.push('<hr>'); i++; continue; }
      if (/^\s*>/.test(ln)) {
        closeList(); const buf = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ''));
        out.push(`<blockquote>${md(buf.join('\n'), opts)}</blockquote>`); continue;
      }
      if (/^\s*\|.*\|\s*$/.test(ln) && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1] || '')) {
        closeList();
        const cells = r => r.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
        const head = cells(lines[i]); i += 2;
        const body = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) body.push(cells(lines[i++]));
        out.push('<div class="tablewrap"><table><thead><tr>' +
          head.map(h => `<th>${inline(h)}</th>`).join('') +
          '</tr></thead><tbody>' + body.map(r => '<tr>' +
          r.map(c => `<td>${inline(c)}</td>`).join('') + '</tr>').join('') +
          '</tbody></table></div>');
        continue;
      }
      if ((m = ln.match(/^\s*([-*+]|(\d+)[.)])\s+(.*)$/))) {
        const num = m[2], want = num ? 'ol' : 'ul';
        if (list !== want) { closeList(); out.push(`<${want}>`); list = want; }
        const buf = [m[3]]; i++;
        while (i < lines.length && /^\s+\S/.test(lines[i]) &&
               !/^\s*(?:[-*+]|\d+[.)])\s/.test(lines[i]) &&
               !/^\s*[>|#]/.test(lines[i]) && !/^\s*\uE000F\d+\uE000\s*$/.test(lines[i]))
          buf.push(lines[i++].trim());
        out.push(`<li${num ? ` value="${+num}"` : ''}>${inline(buf.join(' '))}</li>`);
        continue;
      }
      closeList();
      const buf = [];
      while (i < lines.length && !/^\s*$/.test(lines[i]) &&
             !/^(#{1,6}\s|\s*>|\s*\|)/.test(lines[i]) &&
             !/^\s*([-*+]|\d+[.)])\s/.test(lines[i])) buf.push(lines[i++]);
      if (!buf.length) buf.push(lines[i++]);
      const para = buf.join(' ');
      if (/^\s*\uE000F\d+\uE000\s*$/.test(para)) { out.push(para); continue; }
      out.push(`<p>${inline(para)}</p>`);
    }
    closeList();
    let html = out.join('\n').replace(/\uE000F(\d+)\uE000/g, (m, n) => fences[+n]).replace(/\uE000M(\d+)\uE000/g, (m, n) => maths[+n]);
    if (files && html.includes('class="wbfig"')) { const seen = new Set(); html = html.replace(/<img class="wbfig" src="([^"]+)"[^>]*>/g, (m, s) => seen.has(s) ? '' : (seen.add(s), m)); }
    return html;
  }

  /* ── workspace file links & inline figures ── */
  const FPATH = /^(?:\/|\.\/)?(?:[\w@+~.-]+\/)*[\w@+~-][\w@+~.-]*\.(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,10}(?::\d+(?:[-:]\d+)?)?(?:#[\w.:%~+-]+)?$/;
  const FILES = {known: new Map(), want: new Set(), t: 0, next: null};
  try {
    const q = new URLSearchParams(location.hash.split('?')[1] || '');
    if (q.get('solo') === '1' && q.get('file')) FILES.next = {rel: q.get('file'), line: +(q.get('line') || 0)};
  } catch (_) {}
  const FMISS_TTL = 60000;
  const fileHref = rel => '/api/board/file?rel=' + encodeURIComponent(rel).replace(/%2F/g, '/');
  function fileKnown(p) {
    const k = FILES.known.get(p);
    if (!k) return undefined;
    if (!k.info && Date.now() - k.at > FMISS_TTL) { FILES.known.delete(p); return undefined; }
    return k.info;
  }
  function fileAnchor(p, info, tail) {
    info = info || fileKnown(p);
    tail = tail || '';
    const rel = info ? info.rel : p.replace(/:\d+(?:[-:]\d+)?$/, '');
    return `<a class="wbfile" href="${fesc(fileHref(rel) + tail)}" data-path="${fesc(p)}"` +
      (tail ? ` data-tail="${fesc(tail)}"` : '') + (info ? ` data-kind="${fesc(info.kind)}"` : '') + ` title="${fesc(rel)}">`;
  }
  function fileRef(p, inner, alt) {
    const h = p.indexOf('#');
    const tail = h < 0 ? '' : p.slice(h);
    if (h >= 0) p = p.slice(0, h);
    const info = fileKnown(p);
    if (info) return info.kind === 'image'
      ? (inner ? fileAnchor(p, info, tail) + inner + '</a>' : '') + figImg(fileHref(info.rel), alt || info.rel)
      : inner ? fileAnchor(p, info, tail) + inner + '</a>' : fesc(alt || '');
    if (info === undefined) fileWant(p);
    else if (!inner) return fesc(alt || '');
    return `<span class="wbpath" data-path="${fesc(p)}"${tail ? ` data-tail="${fesc(tail)}"` : ''}${alt ? ` data-alt="${fesc(alt)}"` : ''}>${inner}</span>`;
  }
  const IMGX = /\.(?:png|jpe?g|gif|webp|svg|avif|bmp)$/i;
  const figImg = (src, alt) => `<img class="wbfig" src="${fesc(src)}" alt="${fesc(alt || '')}" decoding="async">`;
  function chatImg(u, alt) {
    const m = /^https?:\/\/([^\/?#]+)(\/[^#]*)?/i.exec(u);
    let path = null;
    if (m) {
      const host = m[1].toLowerCase();
      if (/^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?$/.test(host) || host === location.host.toLowerCase())
        path = m[2] || '/';
      else return `<a href="${fesc(unesc(u))}">${alt || u}</a>`;
    } else if (/^\/(?:api|static)\//.test(u)) path = u;
    else if (/^[a-z][a-z0-9+.\-]*:/i.test(u)) return `<a href="${fesc(unesc(u))}">${alt || u}</a>`;
    if (path) return figImg(unesc(path), alt);
    return FPATH.test(u) ? fileRef(u, '', alt) : alt;
  }
  function mdFigures(text) {
    text = String(text || '');
    if (!/!\[|\.(?:png|jpe?g|gif|webp|svg|avif|bmp)\b/i.test(text)) return '';
    const d = document.createElement('template');
    d.innerHTML = md(text, {files: true});
    const seen = new Set();
    return [...d.content.querySelectorAll('img.wbfig, span.wbpath[data-path]')]
      .filter(n => n.tagName === 'IMG' || IMGX.test(n.dataset.path.replace(/:\d+(?:[-:]\d+)?$/, '')))
      .map(n => {
        const k = n.tagName === 'IMG' ? n.getAttribute('src') : fileHref(n.dataset.path.replace(/^\.\//, ''));
        if (seen.has(k)) return '';
        seen.add(k);
        return n.tagName === 'IMG' ? n.outerHTML : `<span class="wbpath" data-path="${fesc(n.dataset.path)}" ` +
          `data-alt="${fesc(n.dataset.path)}" data-src="${fesc(k)}" data-drop="1"></span>`;
      }).join('');
  }
  function fileWant(p) {
    FILES.want.add(p);
    if (!FILES.t) FILES.t = setTimeout(fileFlush, 60);
  }
  async function fileStat(paths) {
    const r = await S.http('/api/fileview/stat', {body: {paths}, quiet: true}).catch(() => null);
    const got = (r && r.files) || {};
    paths.forEach(p => { if (p in got) FILES.known.set(p, {info: got[p], at: Date.now()}); });
    if (FILES.known.size > 2000) {
      let n = FILES.known.size - 1500;
      for (const k of FILES.known.keys()) { FILES.known.delete(k); if (--n <= 0) break; }
    }
    return got;
  }
  async function fileFlush() {
    FILES.t = 0;
    if (FILES.busy) return;
    FILES.busy = true;
    try {
      $$('span.wbpath[data-path]').forEach(s => { if (fileKnown(s.dataset.path) === undefined) FILES.want.add(s.dataset.path); });
      const paths = [...FILES.want].slice(0, 200);
      paths.forEach(p => FILES.want.delete(p));
      if (paths.length) await fileStat(paths);
      $$('span.wbpath[data-path]').forEach(s => {
        const info = fileKnown(s.dataset.path);
        if (info === undefined) return;
        if (s.dataset.drop && !(info && info.kind === 'image')) { s.remove(); return; }
        if (!info) {
          if (!s.firstChild && s.dataset.alt) s.textContent = s.dataset.alt;
          s.classList.add('wbpath-no'); s.removeAttribute('data-path'); return;
        }
        const a = document.createElement('div'), href = info.kind === 'image' ? fileHref(info.rel) : '';
        const box = href && s.closest('.gist-pre, .gist-line, .md');
        const dup = box && [...box.querySelectorAll('img.wbfig')].some(i => i.getAttribute('src') === href);
        a.innerHTML = (s.firstChild ? fileAnchor(s.dataset.path, info, s.dataset.tail) + '</a>' : '') + (href && !dup ? figImg(href, s.dataset.alt || info.rel) : '');
        if (!a.firstChild) a.textContent = s.dataset.alt || '';
        const link = a.firstChild && a.firstChild.tagName === 'A' ? a.firstChild : null;
        if (link) while (s.firstChild) link.append(s.firstChild);
        s.replaceWith(...a.childNodes);
      });
    } finally {
      FILES.busy = false;
      if (FILES.want.size && !FILES.t) FILES.t = setTimeout(fileFlush, 60);
    }
  }

  const docTheme = () => LS.get('docTheme', 'dark') === 'light' ? 'light' : 'dark';
  function paintDocTheme() {
    const t = docTheme();
    $$('.fv, .phone-filesheet').forEach(v => { v.dataset.doctheme = t; });
    $$('.fv-theme').forEach(b => {
      b.textContent = t === 'dark' ? '☀ light' : '☾ dark';
      b.title = 'Switch this view to ' + (t === 'dark' ? 'light' : 'dark');
      b.setAttribute('aria-pressed', String(t === 'light'));
    });
  }
  window.addEventListener('storage', e => { if (e.key === 'docTheme') paintDocTheme(); });

  function fileView(want) {
    const box = el('div', {class: 'fv', 'data-doctheme': docTheme()});
    const head = el('div', {class: 'fv-head'}, el('span', {class: 'fv-path', title: want.rel}, want.rel));
    const body = el('div', {class: 'fv-body'}, el('div', {class: 'muted'}, 'Loading…'));
    head.append(el('button', {class: 'fv-theme', type: 'button', onclick: () => {
      LS.set('docTheme', docTheme() === 'dark' ? 'light' : 'dark');
      paintDocTheme();
    }}));
    head.append(el('a', {class: 'fv-tab', href: fileHref(want.rel), target: '_blank', rel: 'noopener',
                         title: 'Open in a new browser tab'}, 'new tab ↗'));
    box.append(head, body);
    S.http('/api/fileview/doc', {params: {rel: want.rel}, quiet: true})
      .catch(e => ({error: 'could not read the file: ' + ((e && e.message) || e)})).then(d => {
      if (!box.isConnected) return;
      clear(body);
      if (!d || d.error) { body.append(el('div', {class: 'warn'}, (d && d.error) || 'could not read the file')); return; }
      if (d.kind === 'md') {
        const doc = el('div', {class: 'md fv-md', html: md(d.text, {files: true})});
        body.append(doc);
        if (want.line) {
          let fence = false, n = 0;
          d.text.split('\n').slice(0, want.line).forEach(t => {
            if (/^\s*(```|~~~)/.test(t)) fence = !fence;
            else if (!fence && /^#{1,6}\s/.test(t)) n++;
          });
          const h = n ? doc.querySelectorAll('h1,h2,h3,h4,h5,h6')[n - 1] : null;
          if (h) { h.classList.add('fv-at'); requestAnimationFrame(() => { if (body.isConnected) body.scrollTop += h.getBoundingClientRect().top - body.getBoundingClientRect().top - 8; }); }
        }
      } else if (d.kind === 'text') {
        const lines = d.text.split('\n');
        if (lines.length > 1 && lines[lines.length - 1] === '') lines.pop();
        const pre = el('pre', {class: 'fv-code'});
        const numbered = lines.length <= 20000;
        pre.innerHTML = numbered
          ? lines.map((t, i) => `<span class="fv-ln" data-n="${i + 1}">${fesc(t) || ' '}</span>`).join('')
          : fesc(d.text);
        body.append(pre);
        const n = want.line && numbered ? pre.querySelector(`.fv-ln[data-n="${want.line}"]`) : null;
        if (n) { n.classList.add('fv-at'); requestAnimationFrame(() => n.scrollIntoView({block: 'center'})); }
      } else {
        body.append(el('a', {href: fileHref(d.rel), target: '_blank', rel: 'noopener'}, 'Open ' + d.rel + ' ↗'));
      }
      if (d.cut) body.append(el('div', {class: 'muted fv-cut'},
        `Showing the first ${fmt.bytes(2 * 1024 * 1024)} of ${fmt.bytes(d.size)}.`));
    });
    requestAnimationFrame(paintDocTheme);
    return box;
  }

  async function openFile(path, from) {
    const tail = from && from.dataset ? from.dataset.tail || '' : '';
    let info = fileKnown(path);
    if (info === undefined) info = (await fileStat([path]))[path];
    if (!info) { S.toast('Not a workspace file: ' + path); return; }
    const m = /:(\d+)(?:[-:]\d+)?$/.exec(path);
    const want = {rel: info.rel, line: m ? +m[1] : 0};
    if (info.tab) { window.open(fileHref(info.rel) + tail, '_blank', 'noopener'); return; }
    if (document.documentElement.classList.contains('phone-shell') && window.WBphone && WBphone.sheet) {
      const s = WBphone.sheet(info.rel.split('/').pop(), fileView(want), 'phone-filesheet', {back: true});
      if (s) s.dataset.rel = info.rel;
      return;
    }
    const at = from && from.closest ? from.closest('[data-cell]') : null;
    const src = at ? +at.dataset.cell : state.active;
    let c = state.cells.find(x => x.pane === 'fileview');
    if (!c && (state.solo || state.cells.length >= S.MAXCELLS || !state.panes.some(p => p.id === 'fileview'))) {
      window.open(fileHref(info.rel) + tail, '_blank', 'noopener'); return;
    }
    FILES.next = want;
    if (c) { S.mountCell(c); return; }
    c = S.addCell('fileview');
    if (c && c.i !== src + 1) S.moveCell(c.i, src + 1);
  }
  /* Clean copy: strips dark-theme styles, exports KaTeX as TeX, and formats prose fences for Gmail/LinkedIn paste. */
  const COPY_KEEP = /^(PRE|CODE|A|STRONG|B|EM|I|UL|OL|LI|TABLE|THEAD|TBODY|TR|TD|TH|BLOCKQUOTE|H[1-6])$/;
  const PROSE_CODE = /\blang-(?:text|txt|email|mail|linkedin|post|plain|md|markdown)\b/i;
  const proseClip = (txt, li) => {
    const ps = String(txt || '').replace(/\r\n/g, '\n').replace(/^\n+|\n+$/g, '').split(/\n[ \t]*\n+/), t = li ? 'p' : 'div';
    return {plain: ps.join(li ? '\n\n\n' : '\n\n'), html: ps.map(p => `<${t}>${p.split('\n').map(fesc).join('<br>')}</${t}>`).join(`<${t}><br></${t}>`)};
  };
  const copyMath = n => { const k = (n.nodeType === 1 ? n : n.parentElement)?.closest('.katex'), d = k?.parentElement; return d && d.classList.contains('katex-display') ? d : k; };
  document.addEventListener('click', async e => {
    const b = e.target?.closest?.('button.wb-copy'), c = b?.parentElement?.querySelector('code');
    if (b && c) {
      e.preventDefault(); e.stopPropagation();
      const raw = c.textContent || '', d = PROSE_CODE.test(c.className) ? proseClip(raw, /lang-linkedin/i.test(c.className)) : null;
      try {
        if (d && window.ClipboardItem && navigator.clipboard?.write)
          await navigator.clipboard.write([new ClipboardItem({'text/html': new Blob([d.html], {type: 'text/html'}), 'text/plain': new Blob([d.plain], {type: 'text/plain'})})]);
        else await navigator.clipboard.writeText(d ? d.plain : raw);
        clearTimeout(b._t); b.dataset.ok = '1'; b.textContent = 'Copied'; b._t = setTimeout(() => { delete b.dataset.ok; b.textContent = 'Copy'; }, 1400);
      } catch (_) { S.toast('Could not copy'); }
      return;
    }
    const a = e.target?.closest?.('a.wbfile');
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    openFile(a.dataset.path || safeDecode((/[?&]rel=([^&#]+)/.exec(a.getAttribute('href')) || [])[1] || ''), a);
  });
  document.addEventListener('copy', e => {
    const sel = getSelection(), t = e.target;
    if (e.defaultPrevented || !e.clipboardData || !sel || sel.isCollapsed || !sel.rangeCount) return;
    if (t?.closest?.('input, textarea, [contenteditable]:not([contenteditable=false])')) return;
    const anc = sel.getRangeAt(0).commonAncestorContainer, ael = anc.nodeType === 1 ? anc : anc.parentElement, pc = ael?.closest?.('pre > code') || (ael?.matches?.('pre.wb-pre') ? ael.querySelector('code') : null);
    if (pc && PROSE_CODE.test(pc.className)) { const s = sel.toString(); if (/\n/.test(s)) { const d = proseClip(s, /lang-linkedin/i.test(pc.className)); e.clipboardData.setData('text/plain', d.plain); e.clipboardData.setData('text/html', d.html); } else e.clipboardData.setData('text/plain', s); e.preventDefault(); return; }
    const box = document.createElement('div');
    for (let i = 0; i < sel.rangeCount; i++) {
      const r = sel.getRangeAt(i).cloneRange(), a = copyMath(r.startContainer), b = copyMath(r.endContainer);
      if (a) r.setStartBefore(a); if (b) r.setEndAfter(b);
      let frag = r.cloneContents();
      for (let n = r.commonAncestorContainer; n && n !== document.body; n = n.parentNode) if (n.nodeType === 1 && COPY_KEEP.test(n.tagName)) { const w = n.cloneNode(false); w.append(frag); frag = w; }
      box.append(frag);
    }
    box.querySelectorAll('.wb-copy').forEach(n => n.remove());
    for (const n of box.querySelectorAll('[style],[class]')) { n.removeAttribute('style'); if (!n.classList.contains('katex') && !n.classList.contains('katex-display')) n.removeAttribute('class'); }
    for (const n of box.querySelectorAll('[href], [src]')) for (const k of ['href', 'src']) if (n.hasAttribute(k)) n.setAttribute(k, n[k]);
    const maths = box.querySelectorAll('.katex');
    for (const k of maths) { const tex = k.querySelector('annotation[encoding="application/x-tex"]'), w = copyMath(k), d = w && w.classList.contains('katex-display') ? '$$' : '$'; if (tex && w) w.replaceWith(d + tex.textContent.trim() + d); }
    e.clipboardData.setData('text/plain', maths.length ? box.textContent : sel.toString()); e.clipboardData.setData('text/html', box.innerHTML); e.preventDefault();
  });
  const fileLinks = {view: fileView, open: openFile, take() { const w = FILES.next; FILES.next = null; return w; }};
  Object.assign(S, {el, $, $$, css, clear, selecting, qs, fmt, ago, fesc, safeDecode, unesc, SVG, ICON, themeIcon, themeNow, applyTheme, cycleTheme, closeMenus, menu, ZOOMS, zoomable, safeURL, md, mdFigures, fileLinks});
})();
