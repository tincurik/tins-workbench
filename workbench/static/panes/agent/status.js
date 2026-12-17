const agentStatus = {
  /* ── push transport ────────────────────────────────────────────────── */
  /* One held EventSource replaces the 140ms/900ms poll. While it is healthy
     this pane makes ZERO periodic requests; the poll loop is kept, exactly as
     it was, as the fallback for any path that cannot carry a long-lived
     response (a phone through a buffering proxy, a tunnel that closes idle
     sockets). Only ever one of the two is live: they share `S.since`, and
     running both would render some events twice. */

  /* The scrim fades into the pane's real ground, which is whichever ancestor
     paints one — the cell, in practice. Read it rather than guess a token. */
  _scrimColor(root, wrap) {
    let e = root, bg = '';
    try {
      while (e) {
        bg = getComputedStyle(e).backgroundColor;
        if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') break;
        e = e.parentElement;
      }
    } catch (_) { e = null; }
    wrap.style.setProperty('--agent-bg', e ? bg : 'var(--bg)');
  },

  /* tokens, the way the user asked: K to one decimal, then M */
  /* The prompt cache, counted down. It ticks on its own as well as on every
     snapshot, because the interesting part of a cache's life is the part where
     nothing else is happening. */
  _paintCache(d) {
    const S = this._s;
    if (!S || S.dead || !S.cacheBtn) return;
    d = d || S.snap || {};
    if (d.provider === 'local') { S.cacheBtn.hidden = true; return; }
    S.cacheBtn.hidden = false;
    if (d.provider === 'google') {
      const at = d.cache_at || 0, ttl = d.cache_ttl || 300, last = d.cache_last || {};
      const left = at && ttl ? ttl - (Date.now() / 1000 - at) : 0;
      const warm = left > 0, mins = Math.ceil(left / 60), winMins = Math.round(ttl / 60);
      S.cacheBtn.textContent = (at && warm) ? (mins <= 1 ? '<1' : mins) + 'm' : 'cold';
      S.cacheBtn.style.color = warm ? 'var(--a)' : 'var(--b)';
      S.cacheBtn.title = (warm
        ? 'Implicit prompt cache is warm for about ' + (mins <= 1 ? 'another minute' : mins + ' more minutes') + '.'
        : at ? 'Implicit prompt cache has likely gone cold (~' + winMins + ' min TTL).'
             : 'Nothing cached yet — the first turn populates the implicit cache.')
        + '\nWindow ~' + winMins + ' min (kept warm / compacted by role policy).'
        + ((last.cr || last.in) ? '\nLast request: ' + WB.fmt.n(last.cr || 0) + ' cached read, ' + WB.fmt.n(last.in || 0) + ' uncached input.' : '')
        + '\nClick for the token detail.';
      return;
    }
    if (d.provider === 'openai') {
      const at = d.cache_at || 0, ttl = d.cache_ttl || 0, last = d.cache_last || {};
      const left = at && ttl ? ttl - (Date.now() / 1000 - at) : 0;
      const warm = left > 0, observed = last.cr || last.cw;
      S.cacheBtn.textContent = warm ? '~' + Math.ceil(left / 60) + 'm' : 'cache?';
      S.cacheBtn.style.color = warm ? 'var(--a)' : 'var(--dim)';
      S.cacheBtn.title = (warm ? 'Estimated warm cache window: about ' + Math.ceil(left / 60) + ' minutes left.'
        : 'Current cache warmth is unknown; expiry is not reported by Codex.') +
        (ttl ? '\nAstra/Sol API minimum: 30 minutes after a write or reuse. Cache may survive longer.' : '') +
        (observed ? '\nLast request: ' + WB.fmt.n(last.cr) + ' cached input tokens read, ' + WB.fmt.n(last.cw) + ' written.'
          : '\nNo cache activity observed for the latest request on this model.') +
        '\nThis estimate does not guarantee the next prompt will match the cached prefix.\nClick for token details.';
      return;
    }
    const at = d.cache_at || 0, ttl = d.cache_ttl || 300;
    const left = at ? ttl - (Date.now() / 1000 - at) : 0;
    const warm = left > 0;
    const mins = Math.ceil(left / 60);
    /* Warm needs no word: a countdown IS the warm state, and "cold" is the
       only thing that has to be spelled out because there is no time left to
       print. The colour carries the rest. */
    S.cacheBtn.textContent = (at && warm) ? (mins <= 1 ? '<1' : mins) + 'm' : 'cold';
    S.cacheBtn.style.color = warm ? 'var(--a)' : 'var(--b)';
    S.cacheBtn.title = (warm
      ? 'Prompt cache is warm for about ' + (mins <= 1 ? 'another minute' : mins + ' more minutes')
        + '.\nA turn sent now re-reads the conversation from cache.'
      : at ? 'Prompt cache has gone cold.\nThe next turn re-sends the whole '
             + 'conversation and pays to write the cache again.'
           : 'Nothing cached yet — the first turn writes it.')
      + '\nWindow ' + Math.round(ttl / 60) + ' min.\nClick for the token detail.';
  },

  _kmt(v) {
    v = Number(v || 0);
    if (v >= 1e6) return (v / 1e6).toFixed(1) + 'M';
    if (v >= 1e3) return (v / 1e3).toFixed(1) + 'K';
    return String(Math.round(v));
  },

  /* ── header, composer bar, usage ───────────────────────────────────── */
  _paint(d) {
    const was = this._s.snap;
    this._s.snap = d;
    const S = this._s;
    if (!S || S.dead) return;
    // the goal loop changes on its own (a wake, LOOP DONE): an open "/" menu shows it (menus.js _loopSig)
    if (S.menuRedraw && this._loopSig(was) !== this._loopSig(d)) S.menuRedraw();

    if (d.title || d.name) {
      const t = d.name || d.title;
      S.titleEl.textContent = t;
      S.titleEl.title = t + '\nclick to rename\n' + (d.provider === 'openai' ? 'Codex' : d.provider === 'google' ? 'Antigravity' : d.provider === 'local' ? 'Local' : 'Claude') + ' session ' + (d.session_id || '') +
        ((d.views || 1) > 1
          ? '\n\n' + d.views + ' views share this session: one process, one ' +
            'transcript. A second turn is refused while one is running.' : '');
    }
    S.views = d.views || 1;
    // ghost mode (panes/ghost.py): the badge before the name and a tinted pane while it is on
    const ghost = !!d.ghost;
    if (S.ghostEl) S.ghostEl.hidden = !ghost;
    if (S.laptopEl) S.laptopEl.hidden = d.where !== 'laptop';
    if (S.wrap) S.wrap.classList.toggle('ghostmode', ghost);
    this._refreshAccess(S.key, ghost);
    if (S.ta) {
      if (!S.ta.dataset.ph) S.ta.dataset.ph = S.ta.placeholder;
      S.ta.placeholder = ghost ? 'Ghost chat · not saved' : S.ta.dataset.ph;
    }

    /* The mode pill IS the permission warning. bypassPermissions is the
       default and the user must be able to tell at a glance — but a red banner
       eating a third of a 330px cell is not "at a glance", it is shouting. */
    const mode = d.mode || 'bypassPermissions';
    const bypass = mode === 'bypassPermissions';
    const meta = this.MODE_META[mode] || {s: mode || 'Bypass', i: 'bypass'};
    S.modePill.firstChild.innerHTML = this.ICON[meta.i] || this.ICON.bypass;
    S.modePill.lastChild.textContent = meta.s;
    S.modePill.classList.toggle('danger', bypass);
    S.modePill.classList.toggle('mode-nonbypass', !bypass);
    const mi0 = (S.models || []).find(m => m.value === this._activeModelValue(d));
    /* the one button's indicator: the model and, where the model takes one, its effort */
    const eff = this._effortLabel(d, mi0), pill = S.modelPill;
    const set = (n, t) => { if (n.textContent !== t) n.textContent = t; };
    set(pill.querySelector('.full .nm'), this._modelShort(d));
    /* compact · Del badge only when Delegation is ON on a front-facing pane */
    const del = d.orchestrates && d.delegation ? 'Del' : '';
    set(pill.querySelector('.full .eff'), (eff ? ' · ' + eff.full : '') + (del ? ' · ' + del : ''));
    set(pill.querySelector('.abbr .nm'), this._modelLetter(d, mi0));
    set(pill.querySelector('.abbr .eff'), eff ? eff.abbr : '');
    pill.dataset.provider = d.provider || 'anthropic';
    if ((pill.dataset.home || '') !== (d.home ? '1' : '')) pill.dataset.home = d.home ? '1' : '';     /* Home, his assistant pane: the chip before the model (app.css) */
    pill.dataset.effort = eff ? eff.key : '';
    pill.title = 'Model — ' + (mi0 ? (mi0.description || mi0.displayName) : (d.model || 'default')) +
      (this._harness(d.model) ? '\nHarness ' + this._harness(d.model).label
        : eff ? '\nEffort ' + (d.effort || eff.full + ' (default)') : '') +
      (d.orchestrates ? '\nDelegation ' + (d.delegation ? 'ON' : 'OFF') + (d.home ? ' · this is Home' : '') : '') +
      '\nClick for the model, effort and every command (or press /).';
    // CC colours the focus ring by permission mode: normal = claude orange,
    // acceptEdits = plain foreground, plan = blue, bypass = error red.
    // Every mode's ring is lightened the same way (2026-09-01): VS Code's is a
    // bright hairline, not a dark one. Bypass stays red — it is a warning.
    S.box.style.setProperty('--cc-mode',
      bypass ? 'color-mix(in srgb,var(--loss) 80%,white)'
      : d.mode === 'acceptEdits' ? 'var(--dim)'
      : d.mode === 'plan' ? 'color-mix(in srgb,var(--b) 80%,white)' : '#e8875e');
    if (S.wrap) this._scrimColor(S.root, S.wrap);
    S.modePill.title = (bypass
      ? 'Permissions bypassed — every tool the model calls runs immediately, ' +
        'as you, with nothing to stop it.'
      : d.asks
        ? 'Gated tools ask you here before they run.'
        : d.mode + ' — nothing will ask.') +
      '\n\nRuns in ' + (d.cwd || '') + '\nClick to change.';
    if (d.provider === 'local') S.modePill.title = this._localModeDescription(mode, d) + '\nRuns in ' + (d.cwd || '');

    /* The reading measures against where the context is actually CUT, not the
       model's raw window. A [1m] model auto-compacting at 250k (the default,
       set in agent.py) fills up at 200k — reading the same tokens against a
       million would sit at 20% at the very moment it compacts, which is why
       the gauge "showed 1 million" when auto-compact was 200k. When auto-compact
       is a concrete number below the window, that number IS the working window;
       'auto'/'off' send no number and the raw window stands. */
    const modelWin = d.ctx_window || 200000;
    const ac = Number(d.autocompact_effective);
    const win = (ac > 0 && ac < modelWin) ? ac : modelWin, used = d.ctx_used || 0;
    const pct = Math.round(Math.max(0, Math.min(1, used / win)) * 100);
    const t = d.tok || {};
    const spent = (t.tok_in || 0) + (t.tok_out || 0) + (t.cache_read || 0) + (t.cache_write || 0);
    /* Weighted the way the Usage pane weights, because a cache read and an
       output token are not the same thing to the meter or to the bill. A raw
       total flatters a long conversation: most of its tokens are cache reads
       at a tenth of the price, and a plain sum hides that entirely. */
    const W = {tok_in: 1, cache_write: 1.25, cache_read: 0.1, tok_out: 5};
    const wt = Object.keys(W).reduce((n, k) => n + (t[k] || 0) * W[k], 0);
    S.usageEl.textContent = this._kmt(spent);
    S.usageEl.style.color = 'var(--dim)';
    /* Straight after a compaction the number is worked out, not measured — the
       CLI reports the new size without the fixed system-prompt floor. The
       tilde says so, and the next turn's real reading drops it. */
    this._paintMissed(d);
    if (S.wkPill && d.weekly_spend) {
      const ws = d.weekly_spend, pw = Number(ws.pct_week) || 0, dp = Number(ws.dept_pct_week) || 0, kp = Number(ws.kids_pct_week) || 0;
      S.wkPill.hidden = dp < 0.1 && pw < 0.1;
      S.wkPill.textContent = kp >= 0.1 ? `${pw.toFixed(1)}% · dept ${dp.toFixed(1)}% wk` : `${dp.toFixed(1)}% wk`;
      S.wkPill.title = `This agent: ${pw.toFixed(1)}% wk` + (kp >= 0.1 ? `\nWorkers: ${kp.toFixed(1)}% wk\nDept total: ${dp.toFixed(1)}% wk` : '') + (ws.meter_week_pct != null ? `\nWeekly meter total: ${ws.meter_week_pct}%` : '');
    }
    S.ctxBtn.textContent = (d.ctx_est ? '~' : '') + pct + '% ctx';
    const ctxUnk = d.provider === 'openai' && !d.ctx_window;
    if (ctxUnk) S.ctxBtn.textContent = '— ctx';
    S.ctxBtn.style.color = pct >= 85 ? 'var(--loss)' : pct > 60 ? 'var(--a)' : 'var(--dim)';
    S.ctxBtn.classList.toggle('ctx-warn', !ctxUnk && pct >= 85);
    S.ctxBtn.title = 'Context ' + WB.fmt.n(used) + ' / ' + WB.fmt.n(win) + ' (' + pct + '%)' +
      (win < modelWin ? '\nAuto-compacts at ' + WB.fmt.n(win) +
        ' (model window ' + WB.fmt.n(modelWin) + ').' : '') +
      (d.ctx_est ? '\nEstimated from the compaction — measured again next turn.' : '') +
      '\nClick to compact.';
    if (d.provider === 'openai' && !d.ctx_window) S.ctxBtn.title = 'Context measurement is available after the first turn.';
    this._paintCache(d);
    S.usageEl.title =
      'Weighted  ' + WB.fmt.n(Math.round(wt)) +
        '  (in ×1 · cache-write ×1.25 · cache-read ×0.1 · out ×5)\n' +
      'Raw       ' + WB.fmt.n(spent) + ' tokens\n' +
      'Context   ' + WB.fmt.n(used) + ' / ' + WB.fmt.n(win) + '  (' + pct + '%)\n' +
      'Turns     ' + (d.turns || 0) + '\n' +
      'Time      ' + WB.fmt.dur((d.dur_ms || 0) / 1000) + '\n' +
      'Tokens    ' + WB.fmt.n(t.tok_in) + ' in / ' + WB.fmt.n(t.tok_out) + ' out\n' +
      'Cache     ' + WB.fmt.n(t.cache_read) + ' read / ' +
        WB.fmt.n(t.cache_write) + ' write\n' +
      'Cost      $' + (d.cost || 0).toFixed(4) + '  — API-EQUIVALENT PRICING.\n' +
      '          Not your subscription spend: these turns bill the ' +
      (((d.account || S.account || {}).subscriptionType) || 'subscription') +
      ' plan,\n          and the CLI exposes no subscription-usage figure.' +
      (d.rate_limit ? '\n\n' + String(d.rate_limit.rateLimitType || 'window')
        .replace(/_/g, '-') + '  ' + (d.rate_limit.status || '?') +
        (d.rate_limit.resetsAt ? ', resets ' +
          new Date(d.rate_limit.resetsAt * 1000)
            .toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : '') : '');
    if (d.provider !== 'anthropic') S.usageEl.title =
      'Conversation · ' + WB.fmt.n(spent) + ' tokens across requests\n' +
      'Fresh input ' + WB.fmt.n(t.tok_in) + '\nCached input ' + WB.fmt.n(t.cache_read) +
      '\nCache writes ' + WB.fmt.n(t.cache_write) + '\nOutput ' + WB.fmt.n(t.tok_out) +
      ' (includes ' + WB.fmt.n(t.reasoning_out) + ' reasoning)\n' +
      'Real money ' + (d.cost == null ? 'unavailable' : WB.eurText(d.cost, d.provider)) +
      '\nIts share of the plan. The whole picture is in Ops › Usage.';
    /* The money left the pane top (03-11, D2); the number stays in this tooltip and in Ops › Usage. */

    S.quiet = !!d.quiet;
    S.cardModelText = this._modelShort(d);
    this._paintBell();
    this._paintCard();
    S.onAir = !!d.on_air;
    this._heard(d.heed, d.asked, d.needed);
    this._setRunning(!!d.running, !!d.starting, d.queued || 0, !!d.interrupting);
    // The panel is NOT repainted from the poll. It would rebuild its inputs
    // twice a second, throwing away half-typed text and the caret with it; and
    // poll data carries no catalogue, so the model list would empty itself.
    // It refreshes when opened, which is when its values are read.
  },

  _bellKey() { return 'wb.agent.bell:' + this._s.key; },
  /* One button whose drawing says the mode; a click steps Quiet, Asks, Every reply (B4 Morph, "it doesnt need to be
     a dropdown if the icon is self explanatory enough i can just click the icon to switch"). A bell set before the modes ('1') is Every reply. */
  _bellMode() {
    let v = null;
    try { v = localStorage.getItem(this._bellKey()); } catch (_) {}
    return v === '1' || v === 'all' ? 'all' : v === 'ask' ? 'ask' : 'off';
  },
  _bellStep() {
    const next = {off: 'ask', ask: 'all', all: 'off'}[this._bellMode()];
    try { localStorage.setItem(this._bellKey(), next); } catch (_) {}
    this._paintBell();
    if (next !== 'off') this._ping();       // so you hear what you turned on
  },
  _paintBell() {
    const b = this._s && this._s.pingBtn;
    if (!b) return;
    const m = this._bellMode();
    if (b.dataset.m === m) return;
    const bell = 'M4 11V7a4 4 0 0 1 8 0v4l1 1.5H3zM6.6 14.2a1.6 1.6 0 0 0 2.8 0';
    const draw = {
      off: `<path d="${bell}"/><path class="slash" d="M2.5 2.5l11 11"/>`,
      ask: `<path d="${bell}"/><path class="qm" d="M6.9 6.3a1.2 1.2 0 1 1 1.6 1.2c-.4.2-.5.5-.5.9"/><circle class="qd" cx="8" cy="10.2" r=".4"/>`,
      all: `<path class="fill" d="${bell}"/><path class="wave" d="M1.3 4.6A6 6 0 0 1 3 2.2M14.7 4.6A6 6 0 0 0 13 2.2"/>`,
    }[m];
    const say = {off: 'Quiet. Click: ring when it asks you', ask: 'Rings when it asks you. Click: ring every reply', all: 'Rings every reply. Click: quiet'}[m];
    b.dataset.m = m;
    b.setAttribute('aria-pressed', String(m !== 'off'));
    b.innerHTML = `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">${draw}</svg>`;
    b.title = say + '. Silent while you are in this chat.';
    b.setAttribute('aria-label', say);
  },
  /* The chat he is in: the window has focus (attention.js's test), the pane shows, and among several it is the active one. The mode
     holds while he is here and rings once he is not (B5's rule under B4, 03-11: "a switch that silences it while im on the tab"). */
  _inFront() {
    const w = this._s && this._s.wrap;
    if (document.hidden || !document.hasFocus() || !w || !w.offsetParent) return false;
    const box = w.closest('.wbcell');
    return !box || !document.querySelector('.wbcell.active') || box.classList.contains('active');
  },

  /* The chat's own node: its state, its model, what it is doing in a few words.
     Keep one steady 'working' spinner + stable word across thinking/tool flips so
     the header card never flashes a half-moon glyph or jumps horizontally mid-turn
     (the live pill in the transcript already shows the active tool name). */
  _paintCard() {
    const S = this._s;
    if (!S || !S.card || S.dead) return;
    if (S.wrap) S.wrap.dataset.work = S.running ? '1' : '';
    const st = S.running ? 'working' : 'idle';
    const lbl = S.busyLabel ? S.busyLabel.textContent : '';
    const said = S.running ? (lbl && lbl !== 'running' ? lbl : 'working') : 'idle';
    if (S.card.dataset.state !== st || !S.cardState.firstChild) {
      S.card.dataset.state = st;
      if (window.WBswarm) S.cardState.replaceChildren(WBswarm.glyph(st));
    }
    if (S.cardStep.textContent !== said) S.cardStep.textContent = said;
    const m = S.cardModelText || '';
    if (S.cardModel.textContent !== m) S.cardModel.textContent = m;
  },

  /* Org / personal visibility pill beside the header buttons (08-12). Fetched once per pane key, zero polling. */
  _refreshAccess(key, ghost) {
    const S = this._s;
    if (!S || !S.accessBtn || S.dead || !key || (window.WB && WB.guest)) return;
    const sig = key + '|' + (ghost ? 1 : 0);
    if (S._accessSig === sig) return;
    S._accessSig = sig;
    if (ghost) { this._paintAccess({key, personal: true, ghost: true, project: null, people: []}); return; }
    if (WB.hasRoute?.('/api/guests/pane-access') === false) { S.accessBtn.hidden = true; return; }     // no guest door in this build
    fetch('/api/guests/pane-access?key=' + encodeURIComponent(key), {headers: {'X-Workbench': '1'}, cache: 'no-store'})
      .then(r => r.ok ? r.json() : null)
      .then(info => { if (info && !S.dead && S._accessSig === sig) this._paintAccess(info); })
      .catch(() => {});
  },

  _paintAccess(info) {
    const S = this._s, b = S && S.accessBtn;
    if (!b) return;
    S._accessInfo = info || {personal: true, ghost: false, project: null, people: []};
    const people = S._accessInfo.people || [];
    const ic = b.querySelector('.aa-ic'), tx = b.querySelector('.aa-txt');
    const lockSvg = '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/></svg>';
    const pplSvg = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="5.5" r="2.2"/><path d="M2 13c0-2.1 1.8-3.5 4-3.5s4 1.4 4 3.5"/><circle cx="11.2" cy="6.2" r="1.7"/><path d="M11.2 9.8c1.6 0 2.8 1 2.8 2.7"/></svg>';
    if (!people.length) {
      b.dataset.scope = 'personal';
      if (ic) ic.innerHTML = lockSvg;
      if (tx) tx.textContent = S._accessInfo.ghost ? 'Ghost' : 'Personal';
      const tip = S._accessInfo.ghost ? 'Ghost chat — not saved, only visible to you' : 'Personal — only you can see this chat';
      b.title = tip;
      b.setAttribute('aria-label', tip);
      return;
    }
    const drivers = people.filter(p => p.role === 'drive' || p.role === 'owner').length;
    const roleTag = drivers === people.length ? (people[0].role === 'owner' && people.length === 1 ? 'owner' : 'drive')
      : drivers === 0 ? 'view' : `${drivers}d/${people.length - drivers}v`;
    b.dataset.scope = drivers > 0 ? 'drive' : 'view';
    if (ic) ic.innerHTML = pplSvg;
    if (tx) tx.textContent = `${people.length} · ${roleTag}`;
    const tip = `Shared with ${people.length} org member${people.length > 1 ? 's' : ''}` +
      (S._accessInfo.project ? ` (${S._accessInfo.project})` : '') + ': ' +
      people.map(p => `${p.name} (${p.role})`).join(', ');
    b.title = tip;
    b.setAttribute('aria-label', tip);
  },

  _toggleAccessPop() {
    const S = this._s, el = WB.el;
    if (!S || !S.accessBtn) return;
    if (S._accessPop) { S._accessPop.__close ? S._accessPop.__close() : S._accessPop.remove(); S._accessPop = null; return; }
    const info = S._accessInfo || {personal: true, people: []};
    const people = info.people || [];
    const roleLabel = r => r === 'drive' ? 'can drive' : r === 'owner' ? 'owner' : 'view only';
    const rows = people.length
      ? people.map(p => el('div', {class: 'aa-row'},
          el('span', {class: 'aa-who'}, p.name),
          el('span', {class: 'aa-role', 'data-role': p.role}, roleLabel(p.role))))
      : [el('div', {class: 'aa-empty'}, info.ghost
          ? 'Ghost chat — ephemeral and visible only to you.'
          : 'Only you have access to this chat.')];
    const head = el('div', {class: 'aa-head'},
      people.length ? `Org access · ${people.length}` : 'Personal chat',
      info.project ? el('span', {class: 'aa-proj'}, info.project) : null);
    const pop = el('div', {class: 'agent-access-pop'}, head, ...rows);
    document.body.append(pop);
    const r = S.accessBtn.getBoundingClientRect();
    const pw = pop.offsetWidth || 210;
    pop.style.left = Math.max(8, Math.min(window.innerWidth - pw - 8, r.right - pw)) + 'px';
    pop.style.top = (r.bottom + 6) + 'px';
    const close = ev => {
      if (ev && (pop.contains(ev.target) || S.accessBtn.contains(ev.target))) return;
      pop.remove();
      if (S._accessPop === pop) S._accessPop = null;
      document.removeEventListener('pointerdown', close, true);
      document.removeEventListener('keydown', onKey);
    };
    const onKey = ev => { if (ev.key === 'Escape') close(); };
    pop.__close = () => close();
    document.addEventListener('pointerdown', close, true);
    document.addEventListener('keydown', onKey);
    S._accessPop = pop;
  },

  /* Two short notes, a fifth apart, from the Web Audio oscillator — no file
     to ship, no asset to load, and nothing to fail offline. Short (~180ms) and still
     gentle, because it fires beside a person wearing headphones at midnight:
     0.09 gain, 1.5x the original 0.06 (louder, same sound). */
  _ping() {
    try {
      const A = window.AudioContext || window.webkitAudioContext;
      if (!A) return;
      const ac = window.__wbPingAC || (window.__wbPingAC = new A());
      if (ac.state === 'suspended') ac.resume();
      const t0 = ac.currentTime;
      [[880, 0], [1320, 0.09]].forEach(([hz, dt]) => {
        const o = ac.createOscillator(), g = ac.createGain();
        o.type = 'sine'; o.frequency.value = hz;
        g.gain.setValueAtTime(0.0001, t0 + dt);
        g.gain.exponentialRampToValueAtTime(0.09, t0 + dt + 0.012);
        g.gain.exponentialRampToValueAtTime(0.0001, t0 + dt + 0.16);
        o.connect(g).connect(ac.destination);
        o.start(t0 + dt); o.stop(t0 + dt + 0.18);
      });
    } catch (_) {}
  },

  /* A reply for the owner rings when the server counts it: session._heed bumps `heed` as a turn that is not a quiet
     automatic one ends. The running edge missed it: a worker's report or his queued message starts the next turn
     ~20 ms later, the poll never sees the pane idle, and a pane with workers stayed silent ("i think its a
     delegation issue maybe bcs i tested on a fresh opus pane and it worked normally"). The count is also what keeps a
     dictated message (a local `running` the server never had) and a quiet check-up from ringing (04-10, 09-10).
     The first count a mounted pane sees, and the first after it switches to another session, is the baseline. */
  _heard(heed, asked, needed) {
    const S = this._s, n = Number(heed) || 0, a = Number(asked) || 0, nd = Number(needed) || 0;
    const rang = S.heedOf === S.key && n > S.heed, asks = S.heedOf === S.key && a > S.asked, need = S.heedOf === S.key && nd > S.need;
    S.heed = n; S.asked = a; S.need = nd; S.heedOf = S.key;
    const m = this._bellMode();
    /* No chime while he is live on Discord (24-11): each new sound on the server resets his stream to 600 kb/s and his
       viewers hear it (panes/_agent/onair.py). The pane still turns amber below. */
    if ((m === 'all' ? rang || asks : m === 'ask' && asks) && !this._inFront() && !S.onAir) this._ping();
    if (need) this._needYou();
    return rang;
  },

  /* Something is for him in this pane: the strip of a minimized pane goes amber until he opens it, and only this counts toward the tab's badge
     ("it might have answered and it's working without needing my input"). `needed` comes from the server (session._heed: a reply to
     his message, @user, a question, a permission card, a failed turn); the sign-off ledger and the question cards add theirs below. A routine
     turn that only ended is not here: it leaves the pane idle. */
  _needYou() {
    const S = this._s;
    if (S.wrap) S.wrap.dataset.need = String(Date.now());
    try { WB.attention && WB.attention.waiting(S); } catch (_) {}
  },
  _needQuestions(ids) {
    const S = this._s, seen = S.qSeen;
    S.qSeen = new Set(ids);
    if (seen && ids.some(id => !seen.has(id))) this._needYou();
  },

  _setRunning(on, starting, queued, interrupting) {
    const S = this._s;
    S.running = on;
    S.starting = !!starting;
    if (S.wrap) S.wrap.dataset.running = on ? '1' : '';    // the strip of a minimized pane reads these two (app.js paintStrips)
    S.stopBtn.style.display = 'none';
    S.busyDot.style.display = on ? 'inline-flex' : 'none';
    // "Running" and "waiting for the process to come up" are different states
    // and the pane says which, so a slow cold start never looks like a hang.
    S.busyLabel.textContent = interrupting ? 'stopping'
      : starting ? 'starting' + (queued > 1 ? ' · ' + queued + ' queued' : '')
      : 'running';
    S.busyDot.firstChild.title = S.busyLabel.textContent;
    S.interrupting = !!interrupting;
    if (!on) { S.liveThinkText = ''; S.thinkOpen = false; }
    this._paintSend();
    this._paintWaiting();
    this._paintCard();
    if (on) this._vibeOn(); else this._vibeOff();
    this._syncThinkPill();
    this._emitState();
  },

  _liveWriteWords() {
    const S = this._s;
    const n = S && S.lives && S.lives.get('t:');
    if (!n || !n.isConnected || n.classList.contains('quiet-wake')) return 0;
    return Number(n.dataset.words || 0) || (n.__src ? Math.max(1, Math.round(n.__src.length / 6)) : 0);
  },

  _hasLiveWrite() {
    const S = this._s;
    const n = S && S.lives && S.lives.get('t:');
    return !!(n && n.isConnected && !n.classList.contains('quiet-wake'));
  },

  _activityState() {
    const S = this._s || {};
    const snap = S.snap || {};
    const sa = snap.activity && typeof snap.activity === 'object' ? snap.activity : null;
    const perms = (snap.perms || []).length;
    const hasWrite = this._hasLiveWrite();
    const openTool = S.running ? this._openTool() : null;
    let phase = 'idle', tool = '', since = 0;
    if (S.interrupting) {
      phase = 'stopping';
    } else if (perms > 0) {
      phase = 'waiting';
      tool = (snap.perms[0] && snap.perms[0].tool) || (sa && sa.tool) || '';
    } else if (S.starting) {
      phase = 'starting';
    } else if (S.running) {
      if (hasWrite) {
        phase = 'writing';
      } else if (sa && sa.phase && sa.phase !== 'idle') {
        phase = sa.phase;
        tool = sa.tool || (openTool ? openTool.name : '');
      } else if (openTool) {
        phase = 'tool';
        tool = openTool.name || '';
      } else {
        phase = 'thinking';
      }
    }
    const nowS = Date.now() / 1000;
    if (phase !== 'idle') {
      if (sa && sa.phase === phase && sa.since && Math.abs(nowS - sa.since) < 86400) since = sa.since;
      else if (snap.elapsed != null && S.running) since = Math.round((nowS - Number(snap.elapsed)) * 10) / 10;
      else if (S.vibeAt) since = Math.round(S.vibeAt / 100) / 10;
      else since = Math.round(nowS * 10) / 10;
      if (S._actPhase !== phase || S._actTool !== tool || !S._actSince) {
        S._actPhase = phase; S._actTool = tool; S._actSince = since;
      } else {
        since = S._actSince;
      }
    } else {
      S._actPhase = 'idle'; S._actTool = ''; S._actSince = 0;
    }
    return {phase, tool, since};
  },

  _syncThinkPill() {
    const S = this._s, el = WB.el;
    if (!S || S.dead || !S.feed) return;
    const show = !!S.running && !this._hasLiveWrite();
    if (!S.running) {
      if (S.thinkRow && S.thinkRow.parentNode) S.thinkRow.remove();
      S.thinkRow = null; S.thinkBtn = null; S.thinkLbl = null; S.thinkChev = null; S.thinkBody = null;
      S.thinkOpen = false;
      return;
    }
    if (!show) {
      if (S.thinkRow) S.thinkRow.hidden = true;
      return;
    }
    const near = this._nearBottom();
    if (!S.thinkRow) {
      const dot = el('span', {class: 'live-think-dot', 'aria-hidden': 'true'});
      const lbl = el('span', {class: 'live-think-label'}, 'Thinking…');
      const chev = el('span', {class: 'live-think-chev', hidden: true, 'aria-hidden': 'true'});
      const body = el('div', {class: 'live-think-body', hidden: true});
      const btn = el('button', {class: 'live-think-pill', type: 'button', role: 'status',
        'aria-expanded': 'false', 'data-expandable': '0',
        onclick: () => {
          if (btn.dataset.expandable !== '1') return;
          S.thinkOpen = !S.thinkOpen;
          body.hidden = !S.thinkOpen;
          btn.setAttribute('aria-expanded', String(S.thinkOpen));
          if (S.thinkOpen) {
            body.scrollTop = body.scrollHeight;
            requestAnimationFrame(() => { if (S.scroll && S.thinkOpen && !S.held && !this._handOn()) S.scroll.scrollTop = S.scroll.scrollHeight; });
          }
        }}, dot, lbl, chev);
      const row = el('div', {class: 'row live-think-row'}, btn, body);
      S.thinkRow = row; S.thinkBtn = btn; S.thinkLbl = lbl; S.thinkChev = chev; S.thinkBody = body;
      S.feed.append(row);
    } else if (S.thinkRow.parentNode !== S.feed) {
      S.feed.append(S.thinkRow);
    }
    S.thinkRow.hidden = false;
    const act = this._activityState();
    const dt = act.since ? Math.max(0, Math.round(Date.now() / 1000 - act.since)) : 0;
    const sec = dt >= 2 ? ' · ' + dt + 's' : '';
    const text = act.phase === 'stopping' ? 'Stopping…'
      : act.phase === 'waiting' ? (act.tool ? 'Needs approval · ' + act.tool : 'Needs approval')
      : act.phase === 'starting' ? 'Starting…' + sec
      : act.phase === 'tool' ? (act.tool ? 'In ' + act.tool + '…' : 'Working…') + sec
      : 'Thinking…' + sec;
    if (S.thinkLbl.textContent !== text) S.thinkLbl.textContent = text;
    if (S.thinkBtn.dataset.phase !== act.phase) S.thinkBtn.dataset.phase = act.phase;
    const thinkTxt = S.liveThinkText || '';
    const expandable = !!thinkTxt.trim();
    S.thinkBtn.dataset.expandable = expandable ? '1' : '0';
    S.thinkChev.hidden = !expandable;
    if (expandable) {
      const body = S.thinkBody;
      if (!body.__tn || !thinkTxt.startsWith(body.__src || '')) {
        body.textContent = '';
        body.__tn = document.createTextNode(thinkTxt);
        body.append(body.__tn);
      } else if (thinkTxt.length > body.__src.length) {
        body.__tn.appendData(thinkTxt.slice(body.__src.length));
      }
      body.__src = thinkTxt;
      body.hidden = !S.thinkOpen;
      S.thinkBtn.setAttribute('aria-expanded', String(!!S.thinkOpen));
      if (S.thinkOpen) body.scrollTop = body.scrollHeight;
    } else {
      S.thinkOpen = false;
      S.thinkBody.hidden = true;
      S.thinkBtn.setAttribute('aria-expanded', 'false');
    }
    if (near && S.scroll) S.scroll.scrollTop = S.scroll.scrollHeight;
  },

  _emitState() {
    const S = this._s;
    if (!S || S.dead || !S.key) return;
    const act = this._activityState();
    const snap = S.snap || {};
    const waiting = (snap.perms || []).length;
    const words = this._liveWriteWords();
    const sig = [S.key, S.running ? 1 : 0, S.starting ? 1 : 0, S.interrupting ? 1 : 0,
      waiting, act.phase, act.tool, words > 0 ? Math.floor(words / 5) + 1 : 0].join('|');
    if (sig === S._stateSig) return;
    S._stateSig = sig;
    window.dispatchEvent(new CustomEvent('wb:agent-state', {detail: {
      key: S.key, running: !!S.running, starting: !!S.starting, interrupting: !!S.interrupting,
      waiting, activity: act, elapsed: snap.elapsed ?? null, words,
    }}));
  },

  /* ── "Vibing…" — the sign that a turn is alive ────────────────────────
     A running turn can go a long time with nothing to show: no text yet, the
     tool rows folded away behind a chip. The composer's little wheel is at the
     far bottom of the pane and easy to miss, so the transcript gets its own
     line, last, the way Claude Code's terminal does — an animated mark, a word
     that changes as it goes, and the elapsed seconds once it stops being
     instant (2026-09-02). */
  VIBE_WORDS: ['Vibing', 'Simmering', 'Percolating', 'Noodling', 'Puttering',
               'Cogitating', 'Pondering', 'Whirring', 'Tinkering', 'Brewing',
               'Mulling', 'Shucking', 'Wrangling', 'Marinating', 'Ruminating',
               'Sussing', 'Hatching', 'Conjuring', 'Fiddling', 'Churning'],

  VIBE_MARKS: ['·', '✢', '✳', '∗', '✻', '✽', '✻', '∗', '✳', '✢'],

  _vibeOn() {
    const S = this._s, el = WB.el;
    if (!S || S.vibe) return;
    S.vibeAt = Date.now();
    S.vibeI = 0;
    S.vibeW = Math.floor(Math.random() * this.VIBE_WORDS.length);
    const mark = el('span', {class: 'vibe-mark'}, this.VIBE_MARKS[0]);
    const word = el('span', {class: 'vibe-word'}, this.VIBE_WORDS[S.vibeW] + '…');
    const secs = el('span', {class: 'vibe-secs'}, '');
    const quiet = el('span', {class: 'vibe-quiet'}, '');
    S.vibe = el('div', {class: 'row vibe'}, mark, word, secs, quiet);
    S.feed.append(S.vibe);
    S.vibeT = setInterval(() => {
      if (!S.vibe) return;
      S.vibeI++;
      mark.textContent = this.VIBE_MARKS[S.vibeI % this.VIBE_MARKS.length];
      const dt = Math.round((Date.now() - S.vibeAt) / 1000);
      secs.textContent = dt >= 4 ? dt + 's' : '';
      if (S.vibeI % 8 === 1) {
        quiet.textContent = this._quietNote();
        S.vibe.classList.toggle('quiet', !!quiet.textContent);   // shown even with tools hidden (app.css)
        this._syncThinkPill();
      }
      // a new word every ~5s, so a long turn does not read as a frozen one
      if (S.vibeI % 40 === 0) {
        S.vibeW = (S.vibeW + 1 + Math.floor(Math.random() * 3)) % this.VIBE_WORDS.length;
        word.textContent = this.VIBE_WORDS[S.vibeW] + '…';
      }
    }, 130);
    this._nearBottom() && (S.scroll.scrollTop = S.scroll.scrollHeight);
  },

  _vibeOff() {
    const S = this._s;
    if (!S) return;
    clearInterval(S.vibeT); S.vibeT = 0;
    if (S.vibe && S.vibe.parentNode) S.vibe.remove();
    S.vibe = null;
  },

  /* ── what a running turn is doing, from its own events ─────────────────
     Every event carries the server's `t`. The open top-level tool and the time
     of the last text answer what the pane could not say before: what a queued
     message waits behind, and that a quiet turn is quiet ("ur
     working for 30 min no answers no reports no nothing??"). Subagent rows
     (`parent`) are inside their Agent call, which is the tool that counts. */
  _clock(ev) {
    const S = this._s;
    if (!S || ev.parent || !ev.t || ev.replayed) return;   // replayed history is not this turn's timing
    const c = S.clock || (S.clock = {open: new Map(), last: 0, gaps: []});
    if (ev.kind === 'user') { c.open.clear(); c.last = ev.t; }
    else if (ev.kind === 'tool' && ev.id) { c.open.set(ev.id, {name: ev.name || 'a tool', t: ev.t}); this._syncThinkPill(); this._emitState(); }
    else if (ev.kind === 'tool_result') { c.open.delete(ev.id); this._syncThinkPill(); this._emitState(); }
    else if (ev.kind === 'text') {
      if (c.last) { c.gaps.push(ev.t - c.last); if (c.gaps.length > 200) c.gaps.shift(); }
      c.last = ev.t;
    } else if (ev.kind === 'result' || ev.kind === 'stopped') { c.open.clear(); c.last = 0; }
  },

  /* The oldest top-level tool still open; null while the model itself works. */
  _openTool() {
    let o = null;
    for (const v of ((this._s.clock || {}).open || new Map()).values()) if (!o || v.t < o.t) o = v;
    return o;
  },

  _ago(sec) {
    sec = Math.max(0, sec);
    return sec < 60 ? Math.floor(sec) + ' s' : sec < 5400 ? Math.floor(sec / 60) + ' min'
      : (sec / 3600).toFixed(1) + ' h';
  },

  /* "Quiet" is longer than this session's own usual gap between texts: the
     90th percentile of the gaps it has shown (turn start to first text, text to
     text), never under 2 min. A session that always works 5 min between
     messages is not called quiet at 2, and no knob has to be set for it. */
  _quietAfter() {
    const g = ((this._s.clock || {}).gaps || []).slice().sort((a, b) => a - b);
    return Math.max(120, g.length ? g[Math.min(g.length - 1, Math.floor(g.length * .9))] : 0);
  },

  _quietNote() {
    const S = this._s, c = S.clock || {}, now = Date.now() / 1000;
    const run = (S.snap || {}).elapsed;
    // a `t` a day or more from now is not this turn's clock (a fixture's small
    // fake `t`, a missing one): fall back to the server's own turn clock
    const sane = t => t > 0 && Math.abs(now - t) < 86400;
    const since = sane(c.last) ? c.last : (run != null ? now - run : 0);   // backlog cut before the turn began
    if (!S.running || !since || now - since < this._quietAfter()) return '';
    const tool = this._openTool();
    return 'no text for ' + this._ago(now - since) +
      (tool ? ' · in ' + tool.name + (sane(tool.t) ? ' ' + this._ago(now - tool.t) : '') : '');
  },
};
