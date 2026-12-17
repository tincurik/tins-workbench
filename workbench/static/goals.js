/* Today's goals: the pill in the top header (The owner's Pass on the sketch analysis/todays-goals, 08-11: "i want it on the top header between the pane icons and
   the compute stats"; todo mw3krzumq07). A ring of the day's goals, the next one for him, and d/n; a click drops the list: what is ticked, what runs, what waits on him,
   the chain, and what is put off. A goal is there only because he typed it in the Add box or an agent was told to set it; nothing is derived from workers, questions or runs. The server
   (panes/goals.py) decides the rest; a plan entry bound to a run ticks when that run ends.

   NO POLL OF ITS OWN. The numbers arrive in /api/head/now, which the header already fetches every 5 s while the page shows (WBhead.onNow). A click on a goal, the
   cross, the plus or the energy switch answers with the new day, so the pill moves at once. Names reach the page as text, never as markup.

   REWARD. A tick the page has not played yet (not in wb.goals.played) plays when it arrives: confetti from the pill, "+1 xN chain" floating up, the ring's segment swelling,
   the row drawing its check when the list is open; the tick that closes the day plays two bursts and a glow around the pill. A tick that is older than FRESH_S on a first look
   is only marked played, so a reload does not replay yesterday. The same on the phone and the desktop, since both read the same day.
   prefers-reduced-motion: no confetti, no motion; the pill still changes. */
(function () {
  const FRESH_S = 45, PLAYED_KEY = 'wb.goals.played', OPEN_KEY = 'wb.goals.open';
  const NS = 'http://www.w3.org/2000/svg';
  const reduced = () => matchMedia('(prefers-reduced-motion:reduce)').matches;
  const ls = {
    get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch (_) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) {} },
  };
  const S = {data: null, rev: '', open: ls.get(OPEN_KEY, false), played: null, first: true, pill: null, pop: null, fx: null, beat: 0};
  const phone = () => document.documentElement.classList.contains('phone-shell');
  const hhmm = t => Number.isFinite(t) ? new Date(t * 1000).toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'}) : '';
  const h = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const sv = (tag, a) => { const n = document.createElementNS(NS, tag); for (const k in a || {}) n.setAttribute(k, a[k]); return n; };

  /* ---- the ring: one segment per goal in the day, ticked ones in the status colour ---- */
  const arc = (a0, a1, r) => { const p = a => [100 + r * Math.sin(a), 100 - r * Math.cos(a)]; const [x0, y0] = p(a0), [x1, y1] = p(a1); return 'M' + x0.toFixed(2) + ' ' + y0.toFixed(2) + 'A' + r + ' ' + r + ' 0 ' + (a1 - a0 > Math.PI ? 1 : 0) + ' 1 ' + x1.toFixed(2) + ' ' + y1.toFixed(2); };
  function ring(d, n, px) {
    const s = sv('svg', {viewBox: '0 0 200 200', width: px, height: px, 'aria-hidden': 'true', class: 'tg-ring'});
    const k = Math.max(n, 1), w = Math.PI * 2 / k, gap = n > 1 ? .16 : .04;
    for (let i = 0; i < k; i++) {
      const p = sv('path', {d: arc(i * w + gap, (i + 1) * w - gap, 82), fill: 'none', 'stroke-width': 20, 'stroke-linecap': 'round', class: 'tg-seg' + (i < d ? ' on' : '')});
      s.append(p);
    }
    return s;
  }
  const MARK = {
    check: '<path d="M3.8 9.4 7.4 13l6.8-7.8" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    ring: '<circle cx="9" cy="9" r="6" fill="none" stroke="currentColor" stroke-width="1.7"/>',
    person: '<circle cx="9" cy="5.6" r="3" fill="currentColor"/><path d="M3.4 16c0-3.4 2.5-5.4 5.6-5.4s5.6 2 5.6 5.4z" fill="currentColor"/>',
    busy: '<circle cx="9" cy="9" r="7.2" fill="none" stroke="currentColor" stroke-width="1.8" opacity=".25"/><circle cx="9" cy="9" r="3" fill="currentColor"/>',
    cross: '<path d="M4.5 4.5l9 9M13.5 4.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
  };
  const mark = k => { const s = sv('svg', {viewBox: '0 0 18 18', width: 14, height: 14, 'aria-hidden': 'true'}); s.innerHTML = MARK[k]; return s; };   // fixed strings above, no data

  /* ---- what a row says on the right ---- */
  function when(g) {
    if (g.st === 'done') return g.at ? hhmm(g.at) : '';
    if (g.st === 'tray') return 'put off';
    if (g.st === 'run') return g.why || 'waits for its run';      /* a plan entry bound to a run */
    return g.timed && g.at ? hhmm(g.at) : '';
  }
  const ticky = g => (g.src === 'hand' || g.src === 'plan') && !g.auto;     /* a plan entry bound to a run is ticked by the run */
  const stIcon = g => g.st === 'done' ? 'check' : g.st === 'run' ? 'busy' : g.st === 'next' ? 'person' : 'ring';
  const stColour = g => g.st === 'done' || g.st === 'run' ? 'var(--gain)' : g.st === 'next' ? 'var(--accent)' : 'var(--faint)';

  /* ---- the calls ---- */
  async function call(path, body) {
    try {
      const r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Workbench': '1'}, body: JSON.stringify(body || {})});
      const d = await r.json();
      if (d && !d.error && d.goals) take(d, true);
      return d;
    } catch (_) { return {error: 'offline'}; }
  }

  /* ---- build ---- */
  function build() {
    if (S.pill) return;
    const p = h('button', 'tg-pill');
    p.id = 'wbGoals'; p.type = 'button'; p.hidden = true; p.setAttribute('aria-haspopup', 'dialog'); p.setAttribute('aria-expanded', String(S.open));
    p.addEventListener('click', e => { e.stopPropagation(); setOpen(!S.open); });
    const pop = h('div', 'tg-pop'); pop.id = 'wbGoalsPop'; pop.setAttribute('role', 'dialog'); pop.setAttribute('aria-label', "Today's goals"); pop.hidden = true;
    const fx = h('div', 'tg-fx'); fx.id = 'wbGoalsFx'; fx.setAttribute('aria-hidden', 'true');
    document.body.append(pop, fx);
    S.pill = p; S.pop = pop; S.fx = fx;
    document.addEventListener('pointerdown', e => { if (S.open && !e.target?.closest?.('#wbGoalsPop,#wbGoals')) setOpen(false); }, true);
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && S.open) setOpen(false); });
    window.addEventListener('resize', place);
  }
  function mountPill() {
    const p = S.pill, header = document.querySelector('#shell > header');
    const tools = document.querySelector('.phone-top .phone-tools');
    if (phone() && tools) { if (p.parentNode !== tools) tools.prepend(p); return; }
    if (!header) return;
    const mach = document.getElementById('wbMach');
    if (p.parentNode !== header || (mach && p.nextSibling !== mach)) header.insertBefore(p, mach || null);
  }
  function place() {
    if (!S.open || !S.pill || S.pop.hidden) return;
    const bar = (phone() && document.querySelector('.phone-top')) || document.querySelector('#shell > header'), r = S.pill.getBoundingClientRect();
    S.pop.style.top = (bar ? bar.getBoundingClientRect().bottom : r.bottom) + 4 + 'px';
    S.pop.style.left = Math.max(8, Math.min(r.left, innerWidth - S.pop.offsetWidth - 8)) + 'px';
  }
  function setOpen(v) {
    S.justOpened = !!v && !S.open; S.open = !!v; ls.set(OPEN_KEY, S.open);
    S.pill.setAttribute('aria-expanded', String(S.open));
    paintPop(); place();
  }

  /* ---- paint ---- */
  function paintPill() {
    const D = S.data, p = S.pill;
    if (!D || D.error) { p.hidden = true; return; }
    p.hidden = false;                  /* at 0/0 too: the list holds the Add box and the Energy switch, so an empty morning can start the day */
    const some = D.goals.length > 0;       /* one meaning of "empty" for the pill and the list: nothing set at all */
    const label = D.next ? D.next.t : D.closed ? 'The day is closed' : some ? 'Nothing for you right now' : 'Add a goal';
    const lead = D.next ? 'Next' : D.closed ? 'Done' : some ? 'Waiting' : 'Today';
    const t = h('span', 'tgh-t'); t.append(h('i', '', lead), ' ' + label);
    const r = ring(D.d, D.n, 20);
    p.replaceChildren(r, t);
    if (some) p.append(h('span', 'tgh-n', D.d + '/' + D.n));      /* nothing set: no 0/0, only the invitation */
    p.dataset.closed = D.closed ? '1' : '';
    p.dataset.empty = some ? '' : '1';
    p.title = some ? "Today's goals: " + D.d + ' of ' + D.n + ' ticked' + (D.chain > 1 ? ', chain x' + D.chain : '') + (D.next ? '. Next: ' + D.next.t : '') : "Today's goals: none set. Click to add one.";
    p.setAttribute('aria-label', p.title);
  }
  function row(g) {
    const r = h('div', 'tgp-r ' + g.st); r.dataset.id = g.id; r.dataset.src = g.src;
    const ic = h(ticky(g) && g.st !== 'tray' ? 'button' : 'i', 'tgp-i'); ic.style.color = stColour(g); ic.append(mark(stIcon(g)));
    if (ic.tagName === 'BUTTON') {
      ic.type = 'button'; ic.title = g.st === 'done' ? 'Untick' : 'Tick it'; ic.setAttribute('aria-label', ic.title);
      ic.addEventListener('click', () => call('/api/goals/tick', {id: g.id, undo: g.st === 'done'}));
    }
    const t = h('span', 'tgp-t', g.t); t.title = g.t + (g.carried ? ' (carried over from an earlier day)' : '') + (g.why ? ' · ' + g.why : '') + (g.by && g.by !== 'tin' ? ' · set by ' + g.by : '') + (g.sent ? ' · from ' + g.sent.name + ' ' + g.sent.dev : '');
    const em = h('em', '', when(g)); if (g.carried) em.dataset.carried = '1';
    const x = h('button', 'tgp-x'); x.type = 'button'; x.title = 'Remove from today'; x.setAttribute('aria-label', 'Remove ' + g.t); x.append(mark('cross'));
    x.addEventListener('click', () => call('/api/goals/rm', {id: g.id}));
    r.append(ic, t, em, x);
    return r;
  }
  function paintPop() {
    const D = S.data, pop = S.pop, jo = S.justOpened;
    S.justOpened = false;
    pop.hidden = !S.open || !D || !!D.error;
    if (pop.hidden) return;
    const head = h('div', 'tgp-h'), none = !D.goals.length, chain = D.chain || 0, done = D.d || 0, tot = D.n || 0;
    const c = h('span', 'tgp-c', 'chain x' + chain); c.title = 'A tick within 45 minutes of the last one adds a link; a longer gap resets it.'; c.dataset.chain = chain;
    head.append(h('b', '', 'Today'), h('span', '', none ? 'nothing set yet' : done + ' of ' + tot + ' ticked'));
    if (!none) head.append(c);
    const body = D.goals.filter(g => g.st !== 'tray').map(row);
    const tray = D.goals.filter(g => g.st === 'tray');
    const foot = h('div', 'tgp-f');
    if (tray.length) foot.append(h('span', 'tgp-nx', 'Not now: ' + tray.map(g => g.t).join(', ')));
    const en = h('button', 'tgp-e', D.energy === 'full' ? 'Energy: full' : 'Energy: low'); en.type = 'button';
    en.title = D.energy === 'full' ? 'Heavy goals are in the day. Click to put them off.' : 'Heavy goals wait under Not now. Click for full energy.';
    en.addEventListener('click', () => call('/api/goals/energy', {v: D.energy === 'full' ? 'low' : 'full'}));
    if (!none) foot.append(en);      /* the energy switch only matters once a goal is heavy */
    const add = h('form', 'tgp-add'); const inp = h('input'); inp.type = 'text'; inp.placeholder = 'Add a goal: 15:05 call <contact>, ! for heavy'; inp.maxLength = 120; inp.setAttribute('aria-label', 'Add a goal, with a time first if you like, and ! for a heavy one'); inp.spellcheck = false; inp.autocomplete = 'off';
    add.append(inp);
    add.addEventListener('submit', async e => {
      e.preventDefault(); const v = inp.value.trim(); if (!v) return; inp.value = '';
      const d = await call('/api/goals/add', {text: v});
      if (d && d.error) { if (!inp.value) inp.value = v; window.WB?.toast?.('Goal not saved: ' + d.error); }
    });
    inp.addEventListener('keydown', e => { if (e.key === 'Escape') setOpen(false); else e.stopPropagation(); });     /* typing stays out of the page's shortcuts; Escape still closes the list */
    const kept = S.pop.querySelector('.tgp-add input'), typed = kept ? kept.value : '', focused = kept && document.activeElement === kept;
    pop.replaceChildren(head, ...body, ...(foot.childNodes.length ? [foot] : []), add);
    if (none && !typed && jo && !phone()) { pop.querySelector('.tgp-add input').focus({preventScroll: true}); }
    if (typed || focused) { const i2 = pop.querySelector('.tgp-add input'); i2.value = typed; if (focused) i2.focus(); }      /* a second goal can follow the first without a click */
    place();
  }

  /* ---- the reward ---- */
  function burst(node, amount) {
    if (reduced() || !node || !S.fx) return;
    const r = node.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2, cols = ['var(--gain)', 'var(--accent)', 'var(--yel)', 'var(--b)'];
    for (let i = 0; i < amount; i++) {
      const p = h('i'); p.style.background = cols[i % 4]; p.style.left = cx + 'px'; p.style.top = cy + 'px'; S.fx.append(p);
      const a = Math.random() * Math.PI * 2, d = 30 + Math.random() * 56;
      const anim = p.animate([{transform: 'translate(-50%,-50%) scale(1)', opacity: 1}, {transform: `translate(${Math.cos(a) * d - 4}px,${Math.sin(a) * d - 4}px) scale(.2)`, opacity: 0}],
        {duration: 650 + Math.random() * 350, easing: 'cubic-bezier(.22,.8,.3,1)'});
      anim.onfinish = anim.oncancel = () => p.remove();
    }
  }
  function plusOne(node, txt) {
    if (reduced() || !node || !S.fx) return;
    const r = node.getBoundingClientRect(), b = h('b', '', txt);
    b.style.left = r.left + r.width / 2 + 14 + 'px'; b.style.top = r.bottom - 2 + 'px'; S.fx.append(b);
    const anim = b.animate([{transform: 'translateY(0)', opacity: 1}, {transform: 'translateY(-26px)', opacity: 0}], {duration: 1100, easing: 'cubic-bezier(.22,.8,.3,1)'});
    anim.onfinish = anim.oncancel = () => b.remove();
  }
  function reward(ids) {
    const D = S.data, p = S.pill;
    if (!ids.length || p.hidden) return;
    S.beat++; p.dataset.beat = String(S.beat);
    const closed = D.closed, ringEl = p.querySelector('.tg-ring');
    requestAnimationFrame(() => {
      burst(ringEl, closed ? 30 : 14);
      plusOne(ringEl, D.chain > 1 ? '+1  x' + D.chain + ' chain' : '+1');
      const segs = p.querySelectorAll('.tg-seg.on'), last = segs[segs.length - 1];
      if (last && !reduced()) last.animate([{strokeWidth: 20}, {strokeWidth: 34}, {strokeWidth: 20}], {duration: 600, easing: 'cubic-bezier(.22,.8,.3,1)'});
      if (!reduced()) p.animate([{transform: 'scale(1)'}, {transform: 'scale(1.07)'}, {transform: 'scale(1)'}], {duration: 450, easing: 'cubic-bezier(.22,.8,.3,1)'});
      if (closed) {
        setTimeout(() => burst(ringEl, 26), 260);
        if (!reduced()) p.animate([{boxShadow: '0 0 0 0 transparent'}, {boxShadow: '0 0 0 7px color-mix(in srgb,var(--gain) 35%,transparent)'}, {boxShadow: '0 0 0 0 transparent'}], {duration: 1100});
      }
      if (S.open) ids.forEach(id => {
        const rowEl = S.pop.querySelector('.tgp-r[data-id="' + CSS.escape(id) + '"]');
        if (!rowEl) return;
        rowEl.classList.add('flash', 'draw');
        burst(rowEl.querySelector('.tgp-i'), closed ? 18 : 10);
      });
    });
  }

  /* ---- take a day from the server ---- */
  function take(D, force) {
    if (!D || D.error || !Array.isArray(D.goals)) return;
    if (S.data && D.t < S.data.t) return;      // a header poll the server answered before his click, arriving after it: older than the day shown
    build();
    const changed = D.rev !== S.rev || force;
    S.data = D; S.rev = D.rev;
    mountPill();                       /* every day-payload: the phone bar appears late, a rebuilt header drops the pill */
    if (!S.played) S.played = new Set(ls.get(PLAYED_KEY, []));
    const now = Date.now() / 1000, mine = new Set((D.ticks || []).map(t => t.id));
    const fresh = (D.ticks || []).filter(t => !S.played.has(t.id) && (!S.first || now - t.at < FRESH_S)).map(t => t.id);
    const keep = new Set([...S.played].filter(id => mine.has(id)));
    (D.ticks || []).forEach(t => keep.add(t.id));
    const same = keep.size === S.played.size && [...keep].every(id => S.played.has(id));
    S.played = keep; if (!same) ls.set(PLAYED_KEY, [...keep].slice(-80));
    S.first = false;
    if (changed) { paintPill(); paintPop(); }
    if (fresh.length) reward(fresh);
  }

  function start(tries = 0) {
    if (!window.WBhead || !WBhead.onNow) { if (tries < 150) setTimeout(() => start(tries + 1), 200); return; }
    build();
    WBhead.onNow(n => { if (n && n.goals) take(n.goals); });
    const n = WBhead.now && WBhead.now(); if (n && n.goals) take(n.goals);
  }
  window.WBgoals = {state: () => S.data, open: setOpen, take};
  start();
})();
