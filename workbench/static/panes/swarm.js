/* Agents: every agent as trees, what each is doing now, on one time axis. The page the owner leaves open while a swarm runs.
   One job: at a glance, who is working, who is waiting on what, who needs a look. Clicking a card opens that agent's pane
   beside this page, so the tree stays on screen. Read-only: restart sits on Ops' strip, a worker's stop on its row.
   The drawing is static/swarmtree.js, shared with an agent pane's workers strip. */
WB.registerPane('swarm', {
  full: true,
  async mount(root) {
    const el = WB.el, S = window.WBswarm;
    const lsGet = k => { try { return localStorage.getItem(k); } catch (_) { return null; } };
    this._dead = false; this._gen = 0; this._d = null; this._lane = null; this._sumSig = null; this._offs = []; this._t = null;
    this._root = root;
    this._view = new S.View(WB);
    this._sum = el('div', {class: 'sw-sum'});
    this._themeBtn = el('button', {class: 'sw-theme', title: 'light / night', 'aria-label': 'switch light or night',
      'data-sw-theme': '', onclick: () => WB.cycleTheme()});
    this._paintTheme();
    this._winBtns = new Map();
    const wins = el('div', {class: 'sw-wins', role: 'group', 'aria-label': 'time axis'});
    [[3600, '1h'], [6 * 3600, '6h'], [24 * 3600, '24h']].forEach(([s, label]) => {
      const b = el('button', {'data-win': s, onclick: () => { this._view.setWindow(s); this._paintWins(); this._paintLane(); }}, label);
      this._winBtns.set(s, b); wins.append(b);
    });
    this._paintWins();
    this._axis = el('div', {class: 'sw-axis'});
    /* Every task that stopped short (static/unfinished.js), a view of this page: it is a header and a phone tab away already ("there should be a place where we store all unfinished workbench items"). */
    this._unfinished = WB.unfinished ? WB.unfinished.mount({onCount: n => { if (this._ufCount) this._ufCount.textContent = String(n); }}) : null;
    this._ufCount = el('i', {});
    const views = this._unfinished ? el('div', {class: 'sw-wins sw-views', role: 'group', 'aria-label': 'view'},
      this._treeBtn = el('button', {'data-sw-view': 'tree', onclick: () => this._setView('tree')}, 'Tree'),
      this._ufBtn = el('button', {'data-sw-view': 'unfinished', onclick: () => this._setView('unfinished')}, 'Unfinished ', this._ufCount)) : null;
    this._wins = wins;
    this._scroll = el('div', {class: 'sw-scroll'}, this._view.node);
    root.append(el('div', {class: 'sw-page'},
      el('div', {class: 'sw-top'}, ...(views ? [views] : []), this._sum, this._axis, wins, this._themeBtn),
      ...(this._unfinished ? [this._unfinished.node] : []),
      this._scroll));
    this._onViewAsked = () => this._setView(lsGet('wb.swarm.view') || 'tree');
    window.addEventListener('wb:swarm-view', this._onViewAsked);
    const asked = new URLSearchParams((location.hash.split('?')[1]) || '').get('view');     // the link he gets
    this._setView(asked || lsGet('wb.swarm.view') || 'tree');
    const tick = this._tick = async () => {
      if (this._dead || document.hidden || this._viewName === 'unfinished') return;
      const g = ++this._gen;
      try {
        const d = await WB.get('/api/swarm/tree', {words: 1});
        if (this._dead || g !== this._gen || !d || d.error) return;
        this._d = d;
        if (WB.selecting(root)) return;          // a held text selection stays: the next beat paints
        this._paintSum(); this._paintLane(); this._view.paint(d);
      } catch (e) { console.error(e); }
    };
    this._onBack = () => { if (!document.hidden) tick(); };
    document.addEventListener('visibilitychange', this._onBack);
    await tick();
    if (this._dead) return;
    const pulse = window.WBpulse || (window.WB && WB.pulse);
    this._offs = pulse ? [pulse.on('agents_rev', tick), pulse.on('runs_rev', tick)] : [];
    this._t = this._offs.length ? null : setInterval(tick, document.documentElement.classList.contains('phone-shell') ? 4000 : 2000);
  },
  unmount() { this._dead = true; clearInterval(this._t); this._t = null; (this._offs || []).forEach(f => f()); this._offs = []; if (this._unfinished) this._unfinished.stop(); document.removeEventListener('visibilitychange', this._onBack); window.removeEventListener('wb:swarm-view', this._onViewAsked); },
  _setView(name) {
    if (!this._unfinished) return;
    name = name === 'unfinished' ? 'unfinished' : 'tree';
    this._viewName = name;
    try { localStorage.setItem('wb.swarm.view', name); } catch (_) {}
    const [path, query] = location.hash.split('?'), said = new URLSearchParams(query || '');
    if (said.get('view') && said.get('view') !== name) {     // the link's view gave way to his switch: a reload keeps his
      said.delete('view');
      history.replaceState(history.state, '', path + (said.toString() ? '?' + said : ''));
    }
    const uf = name === 'unfinished';
    this._treeBtn.setAttribute('aria-pressed', String(!uf));
    this._ufBtn.setAttribute('aria-pressed', String(uf));
    [this._axis, this._wins].forEach(n => { n.style.display = uf ? 'none' : ''; });
    this._sum.style.visibility = uf ? 'hidden' : '';
    this._scroll.style.display = uf ? 'none' : '';
    this._unfinished.show(uf);
    if (!uf && this._tick) this._tick();
  },
  onTheme() { this._paintTheme(); },   // colours are var(--token) strings: nothing to redraw

  _paintTheme() {
    if (!this._themeBtn) return;
    const dark = WB.theme === 'dark' || (WB.theme === 'system' && matchMedia('(prefers-color-scheme:dark)').matches);
    this._themeBtn.textContent = dark ? '☾' : '☀';
  },
  _paintWins() { this._winBtns.forEach((b, s) => b.setAttribute('aria-pressed', String(s === this._view.window))); },

  _paintSum() {
    const d = this._d, el = WB.el, S = window.WBswarm, c = (d && d.counts) || {};
    const need = (d && d.need_you) || {total: c.awaiting || 0, signoff: c.awaiting || 0, back: 0, permission: 0};
    const sig = JSON.stringify([c, need, d.total_eur, d.week_pct, d.gemini_week_pct, (d.depts || []).slice(0, 6)]);
    if (sig === this._sumSig) return;
    this._sumSig = sig;
    WB.clear(this._sum);
    /* Only show attention pill when a live agent is actually waiting on permission/approval (sign-off ledger retired 08-12). */
    const why = [need.permission ? `${need.permission} asking permission` : ''].filter(Boolean).join(' · ');
    if (need.total) {
      this._sum.append(el('span', {class: 'sw-count', 'data-count': 'need', title: why || 'Waiting on you',
        onclick: () => this._view.reveal('awaiting')},
        S.glyph('awaiting'), el('b', {}, String(need.total)), ' need you'));
    }
    S.STATES.forEach(st => {
      if (c[st] && st !== 'awaiting') this._sum.append(el('span', {class: 'sw-count', 'data-count': st, title: 'Show the next: ' + S.WORD[st],
        onclick: () => this._view.reveal(st)}, S.glyph(st), el('b', {}, String(c[st])), ' ' + S.WORD[st]));
    });
    const wkp = d.gemini_week_pct != null ? d.gemini_week_pct : d.week_pct;
    if (wkp != null) this._sum.append(el('span', {class: 'sw-count sw-total', title: 'Weekly meter used across all depts'}, `week ${Math.round(wkp)}%`));
    for (const dp of (d.depts || []).slice(0, 5)) {
      const pw = Number(dp.pct_week) || 0, sw = Number(dp.self_pct_week) || 0, kw = Number(dp.kids_pct_week) || 0;
      this._sum.append(el('span', {class: 'sw-count', title: `${dp.name || ''}: ${pw.toFixed(1)}% wk (self ${sw.toFixed(1)}% + workers ${kw.toFixed(1)}%)`,
        onclick: () => this._view.focus && this._view.focus(dp.key)}, el('b', {}, pw.toFixed(1) + '%'), ' ' + String(dp.name || '').slice(0, 14)));
    }
  },

  _paintLane() {
    const d = this._d, S = window.WBswarm, win = this._view.window, bins = 160;
    if (!d) return;
    const n = S.laneOf(d, win, bins), peak = Math.max(1, ...n);
    const path = 'M0 24' + n.map((v, i) => `L${(i / bins * 1000).toFixed(0)} ${(24 - v / peak * 22).toFixed(1)}L${((i + 1) / bins * 1000).toFixed(0)} ${(24 - v / peak * 22).toFixed(1)}`).join('') + 'L1000 24Z';
    if (!this._lane) {
      this._lane = S.svgEl('svg', {class: 'sw-lane', viewBox: '0 0 1000 24', preserveAspectRatio: 'none', 'aria-hidden': 'true'});
      this._lanePath = S.svgEl('path', {});
      this._laneTip = S.svgEl('title', {});
      this._lane.append(this._laneTip, this._lanePath);
      this._lanePeak = WB.el('span', {class: 'sw-lanepeak'});
      this._axis.append(this._lane, this._lanePeak);
    }
    this._lanePath.setAttribute('d', path);
    this._laneTip.textContent = `Agents working over the window, at most ${peak} at once, now ${n[bins - 1]}`;
    this._lanePeak.textContent = 'peak ' + peak;
    this._lanePeak.title = 'most agents working at once in this window';
  }
});
