const agentMenus = {
  /* ── command menu ──────────────────────────────────────────────────────
     The extension's "/" menu: one filterable list of everything you can do to
     this conversation — Context · Model · Permissions · Session — with the
     current value on the right of each row. Opens from the / button or by
     typing / into an empty composer; arrows move, Enter runs, Esc closes,
     Backspace on an empty filter steps out of a submenu.

     Remade 2026-10-10 (The owner: "use my usage on what I click, make it prettier, it shouldn't be so
     textural, more like the effort setting"): the root is three zones. Controls (pinned: ghost switch,
     model chip, effort stops, permission-mode icons) are the model
     popover's own controls; Actions are tiles for what the owner uses, most used first; the rest folds into
     More. The order comes from the click counts the server keeps (panes/_agent/cmdusage.py, `cmdmenu`
     in every state answer); nothing is deleted, the filter searches More too.

     Reordered 02-11 from his counts (The owner: "based on my usage and frequency of needing something we should reorder and
     expose or hide different things and minimalise always visible surface"): model and effort, the switches as one row
     of tiles, auto-compact, then More as a level of its own. On both the filter stays hidden until you type or press Filter.
     A switch in More that is on comes up to the root, so nothing runs out of sight. */
  CMD_ICON: (() => {
    const s = (d, extra) => '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" ' +
      'stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"' + (extra || '') + '>' + d + '</svg>';
    return {
      model: s('<rect x="3.5" y="3.5" width="9" height="9" rx="2"/><path d="M6 1.8v1.7M10 1.8v1.7M6 12.5v1.7M10 12.5v1.7M1.8 6h1.7M1.8 10h1.7M12.5 6h1.7M12.5 10h1.7"/>'),
      attach: s('<path d="M11.8 7.4 7.5 11.7a2.6 2.6 0 0 1-3.7-3.7l4.6-4.6a1.7 1.7 0 0 1 2.4 2.4L6.4 10.4a.8.8 0 0 1-1.2-1.2L9 5.4"/>'),
      focus: s('<circle cx="8" cy="8" r="2.2"/><path d="M1.8 8s2.3-4.4 6.2-4.4S14.2 8 14.2 8s-2.3 4.4-6.2 4.4S1.8 8 1.8 8z"/>'),
      thinking: s('<path d="M6 12.5h4M6.6 14h2.8"/><path d="M5.2 10.2A4.4 4.4 0 1 1 10.8 10.2c-.5.4-.8.9-.8 1.5H6c0-.6-.3-1.1-.8-1.5z"/>'),
      fork: s('<circle cx="4.5" cy="3.5" r="1.4"/><circle cx="4.5" cy="12.5" r="1.4"/><circle cx="11.5" cy="5.5" r="1.4"/><path d="M4.5 4.9v6.2M11.5 6.9c0 2.6-7 1.6-7 4.2"/>'),
      delegation: s('<circle cx="8" cy="3.6" r="1.5"/><circle cx="3.6" cy="12.2" r="1.5"/><circle cx="12.4" cy="12.2" r="1.5"/><path d="M8 5.1v2.5M8 7.6l-3.6 3.2M8 7.6l3.6 3.2"/>'),
      loop: s('<path d="M3 7.2V6a2.2 2.2 0 0 1 2.2-2.2H12M10 1.8l2 2-2 2"/><path d="M13 8.8V10a2.2 2.2 0 0 1-2.2 2.2H4M6 14.2l-2-2 2-2"/>'),
      clear: s('<path d="M2.5 8a5.5 5.5 0 1 0 1.7-4"/><path d="M2 2.5V6h3.5"/>'),
      resume: s('<path d="M2.5 8a5.5 5.5 0 1 0 1.7-4"/><path d="M2 2.5V6h3.5"/><path d="M8 5.2V8l2 1.4"/>'),
      rename: s('<path d="M3 13l.6-3L10.8 2.8a1.4 1.4 0 0 1 2 2L5.6 12z"/><path d="M9.6 4l2 2"/>'),
      usage: s('<path d="M3 13V8M8 13V3M13 13V6"/>'),
      end: s('<path d="M8 2.2v5.2"/><path d="M4.6 4.4a5.2 5.2 0 1 0 6.8 0"/>'),
      artifacts: s('<path d="M8 1.8 13.5 4.8v6.4L8 14.2 2.5 11.2V4.8z"/><path d="M2.7 4.9 8 8l5.3-3.1M8 8v6"/>'),
      remove_msgs: s('<path d="M3 4.5h6M3 8h4M3 11.5h6"/><path d="M10.2 6.7l3.1 3.1M13.3 6.7l-3.1 3.1"/>'),
      context: s('<path d="M2 5.5h12v5H2z"/><path d="M5 5.5v2M8 5.5v3M11 5.5v2"/>'),
      autocompact: s('<path d="M3 3.5h10M3 12.5h10"/><path d="M8 5.2v2.3M6.2 6.4 8 8.2l1.8-1.8M8 10.8V8.5"/>'),
      allowed: s('<path d="M8 1.8 13 3.6v4c0 3-2.2 5-5 6.6-2.8-1.6-5-3.6-5-6.6v-4z"/><path d="M5.8 8l1.7 1.7L10.4 6.4"/>'),
      disallowed: s('<path d="M8 1.8 13 3.6v4c0 3-2.2 5-5 6.6-2.8-1.6-5-3.6-5-6.6v-4z"/><path d="M6 6l4 4M10 6l-4 4"/>'),
      add_dirs: s('<path d="M2 4.5a1 1 0 0 1 1-1h3l1.4 1.6H13a1 1 0 0 1 1 1V12a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1z"/><path d="M8 7.2v3.2M6.4 8.8h3.2"/>'),
      budget: s('<circle cx="8" cy="8" r="5.8"/><path d="M9.6 6.3c-.4-.6-1.1-.8-1.7-.8-1 0-1.7.5-1.7 1.2 0 1.9 3.5.9 3.5 2.8 0 .7-.7 1.2-1.8 1.2-.7 0-1.4-.3-1.8-.9M8 4.2v7.6"/>'),
      continue_at: s('<circle cx="8" cy="8" r="5.8"/><path d="M6.8 5.6 10.6 8l-3.8 2.4z"/>'),
      sound: s('<path d="M2 6h3l4-3v10l-4-3H2zM12 5a5 5 0 0 1 0 6"/>'),
      whisper: s('<rect x="6" y="2" width="4" height="7" rx="2"/><path d="M3.8 7.6a4.2 4.2 0 0 0 8.4 0M8 11.8V14"/>'),
      popout: s('<path d="M9.4 2.3h4.3v4.3"/><path d="M13.7 2.3 8.2 7.8"/><path d="M12.2 9.5v3a1.2 1.2 0 0 1-1.2 1.2H3.5A1.2 1.2 0 0 1 2.3 12.5V5a1.2 1.2 0 0 1 1.2-1.2h3"/>'),
    };
  })(),

  /* An icon's markup is parsed once; every later menu clones the parsed nodes. */
  ICO_NODE: (() => {
    const cache = new Map();
    return (cls, html) => {
      let t = cache.get(html);
      if (!t) { t = document.createElement('template'); t.innerHTML = html; cache.set(html, t); }
      const n = document.createElement('span');
      n.className = cls; n.append(t.content.cloneNode(true));
      return n;
    };
  })(),

  _closeMenu() {
    const S = this._s; if (!S || !S.menu) return;
    clearTimeout(S.acT); S.acT = 0;
    S.menu.remove(); S.menu = null; S.menuVis = []; S.menuRedraw = null; S.menuBack = '';
    if (S.menuOff) document.removeEventListener('pointerdown', S.menuOff, true);
    if (S.menuKeyOff) document.removeEventListener('keydown', S.menuKeyOff);
    S.menuOff = S.menuKeyOff = null;
    if (!S.dead) try { S.ta.focus(); } catch (_) {}
  },

  _cmdItems(d, sub) {
    const S = this._s;
    const set = patch => { this._closeMenu(); this._settings(patch); };
    const cur = (a, b) => a === b ? '●' : '';
    const back = title => ({sec: title, label: '← Back', run: () => this._cmdMenu(sub === 'more' ? '' : S.menuBack || '')});
    const claude = d.provider === 'anthropic';
    const noThink = (d.capabilities || {}).thinkingToggle === false;
    if (sub === 'model') {
      /* Delegate directly to the clean Favorites-first model popover when picked from / menu. */
      const out = [back('Switch model')];
      const all = this._allPickerModels(d), curVal = this._activeModelValue(d);
      all.forEach(m => {
        const on = m.value === curVal;
        out.push({sec: this.PROVIDER_NAME[m.provider] || 'Models', label: this._modelName(m),
          hint: m._away ? 'new chat' : (on ? '●' : ''), cls: on ? 'cur' : '',
          attrs: {'data-model': m.value, ...(m._away ? {'data-new-chat': ''} : {})},
          run: () => m._away ? this._handoffAsk(m) : set({model: m.value})});
      });
      return out;
    }
    if (sub === 'handoff') {
      const m = S.handoffAsk || {}, from = this._provName({value: d.model, provider: d.provider}), to = this._provName(m);
      const SEC = this._modelName(m) + ' · new chat';
      return [{sec: SEC, label: '← Back', run: () => this._cmdMenu('model')},
        {sec: SEC, label: `${to} can't continue a ${from} chat. This opens a new ${to} chat that starts from this one.`,
          cls: 'note', disabled: true, attrs: {'data-handoff-note': ''}, run: () => {}},
        {sec: SEC, label: `Open new ${to} chat`, attrs: {'data-handoff-go': ''}, run: () => this._handoffGo(m)}];
    }
    if (sub === 'effort') {
      const es = [{v: '', l: 'default'}, ...(S.efforts || []).map(e => ({v: e, l: e}))];
      return [back('Effort'), ...es.map(e => ({sec: 'Effort', label: e.l,
        hint: cur(e.v, d.effort || ''), run: () => set({effort: e.v})}))];
    }
    if (sub === 'loop') {
      const now = (d.loop || {}).min || 5, opts = [1, 3, 5, 10, 15, 30, 60];
      const pick = m => ({sec: 'Wake check every', label: m + ' min', hint: cur(m, now), run: () => { this._closeMenu(); this._loopSet({loop_min: m}, 'loop_every'); }});
      return [back('Wake check every'), ...opts.map(pick),
        {sec: 'Wake check every', label: 'Other…', hint: opts.includes(now) ? '' : now + ' min ●',
         run: () => {
           const x = prompt('Wake check every how many minutes? (1 to 1440)', String(now));
           if (x === null) return;
           const m = Number(x);
           if (!Number.isInteger(m) || m < 1 || m > 1440) { WB.toast('Whole minutes, 1 to 1440'); return; }
           this._closeMenu();
           this._loopSet({loop_min: m}, 'loop_every');
         }}];
    }
    if (sub === 'mode') {
      return [back('Permission mode'), ...(S.modes || []).map(m => ({sec: 'Permission mode',
        label: m, hint: cur(m, d.mode), run: () => set({mode: m})}))];
    }
    if (sub === 'project_tag') {
      const g = window.WB && WB.guest;
      const list = g
        ? (g.drive_projects || g.authorized_projects || [])
        : (WB.projects || []).map(p => (typeof p === 'string' ? p : p && p.id)).filter(p => p && p !== 'workspace');
      const curTag = d.project_tag || '';
      const rows = [back('Project tag'), ...list.map(p => ({sec: 'Project tag',
        label: p, hint: cur(p, curTag), cls: p === curTag ? 'cur' : '',
        run: () => set({project_tag: p})}))];
      if (!g && curTag) rows.push({sec: 'Project tag', label: 'Clear project tag', hint: '',
        run: () => set({project_tag: ''})});
      if (rows.length === 1) rows.push({sec: 'Project tag', label: 'No taggable projects available', disabled: true, run: () => {}});
      return rows;
    }
    if (sub === 'context' && d.context_limits) {
      const lim = d.context_limits, pct = lim.percent / 100;
      const stops = [];
      for (let t = lim.default; t < lim.max; t += Math.max(100000, Math.round((lim.max - lim.default) / 4)))
        stops.push(t);
      stops.push(lim.max);
      const now = d.context_window || lim.default;
      return [back('Context size'), ...stops.map(t => ({sec: 'Context size',
        label: WB.fmt.n(Math.floor(t * pct)) + ' tokens' + (t === lim.default ? ' · default' : t === lim.max ? ' · max' : ''),
        hint: cur(t, now), run: () => set({context_window: t === lim.default ? null : t})}))];
    }
    if (sub === 'usage') {
      const t = d.tok || {};
      const line = (label, hint, title) => ({sec: 'Usage', label, hint, title: title || '', disabled: true, run: () => {}});
      const cacheTxt = S.cacheBtn && !S.cacheBtn.hidden ? S.cacheBtn.textContent : '';
      const rows = [back('Context & usage'),
        line('context', WB.fmt.n(d.ctx_used) + ' / ' + WB.fmt.n(d.ctx_window) + (S.ctxBtn && S.ctxBtn.textContent ? ' (' + S.ctxBtn.textContent.replace(' ctx', '') + ')' : '')),
        ...(cacheTxt ? [line('cache ttl', cacheTxt, S.cacheBtn.title || '')] : []),
        line('turns', String(d.turns || 0)),
        line('time', WB.fmt.dur((d.dur_ms || 0) / 1000)),
        line('tokens', WB.fmt.n(t.tok_in) + ' in / ' + WB.fmt.n(t.tok_out) + ' out'),
        line('cache', WB.fmt.n(t.cache_read) + ' read / ' + WB.fmt.n(t.cache_write) + ' write')];
      if (!claude) rows.push(line('reasoning (within output)', WB.fmt.n(t.reasoning_out)));
      rows.push(line('cost', d.cost == null ? '—' : WB.eurText(d.cost, claude ? null : 'other'),
        claude ? 'its share of what the plan really costs' : 'a flat plan: this conversation moved no bill'));
      if (d.rate_limit) {
        const rl = d.rate_limit;
        rows.push(line(String(rl.rateLimitType || 'window').replace(/_/g, '-'),
          (rl.status || '?') + (rl.resetsAt ? ' · resets ' +
            new Date(rl.resetsAt * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : '')));
      }
      rows.push(line('cwd', d.cwd || ''));
      rows.push({sec: 'Context', label: 'Compact context now', hint: '/compact',
        run: () => { this._closeMenu(); this._compact(); }});
      return rows;
    }
    if (sub === 'whisper') {
      const v = S.stt || {}, now = v.keep === false ? v.idle_min : 0;
      const pick = (m, l) => ({sec: 'Unload Whisper after', label: l, hint: cur(m, now),
        run: () => { this._sttSet(m ? {keep: false, idle_min: m} : {keep: true}); this._cmdMenu(S.menuBack || ''); }});
      const opts = [[0, 'never — keep it loaded'], [5, '5 min'], [10, '10 min'], [20, '20 min'], [30, '30 min'],
                    [60, '1 h'], [120, '2 h'], [240, '4 h'], [480, '8 h']];
      const other = now && !opts.some(o => o[0] === now);
      return [back('Unload Whisper after'), ...opts.map(([m, l]) => pick(m, l)),
        {sec: 'Unload Whisper after', label: 'Other…', hint: other ? this._sttMin(now) + ' ●' : '',
         run: () => {
           const x = prompt('Unload Whisper after how many idle minutes? (1 to 1440)', String(v.idle_min || 20));
           if (x === null) return;
           const m = Number(x);
           if (!Number.isInteger(m) || m < 1 || m > 1440) { WB.toast('Whole minutes, 1 to 1440'); return; }
           pick(m, '').run();
         }}];
    }
    const mi = (S.models || []).find(m => m.value === this._activeModelValue(d));
    const modelName = mi ? (mi.displayName || mi.value) : (d.model || 'default');
    const cap = t => t ? t.charAt(0).toUpperCase() + t.slice(1) : '';
    const close = fn => () => { this._closeMenu(); fn(); };
    const list = v => (v || []).join(',');
    /* one-line settings: a prompt, like Rename. Cancel leaves it alone. */
    const ask = (label, key, current, ph) => close(() => {
      const v = prompt(label + (ph ? '\n' + ph : ''), current);
      if (v !== null) this._settings({[key]: v});
    });
    const restart = (d.restart_why || []).length ? '↻ ' + d.restart_why.join(', ') : '';
    /* Voice: the one Whisper worker every pane and the phone share (panes/stt.py), so these are global */
    const v = S.stt, kept = !v || v.keep !== false;
    const envNote = v && v.env ? 'WB_STT_IDLE_S is set on the server and overrides this' : '';
    const C = this.CMD_ICON;
    const modes = this.MODE_ORDER.filter(m => (S.modes || this.MODE_ORDER).includes(m));
    const mseg = el => modes.map(m => {
      const meta = this.MODE_META[m] || {t: m, i: 'bolt'};
      return el('button', {type: 'button', class: 'agent-seg agent-seg-ico' + (m === d.mode ? ' on' : ''), role: 'radio',
        'aria-checked': String(m === d.mode), 'data-mode': m, title: meta.t, 'aria-label': meta.t, html: this.ICON[meta.i] || '',
        onclick: e => { e.stopPropagation(); this._cmdInline('mode', {mode: m}); }});
    });
    const lp = d.loop || {on: false, goal: '', min: 5, state: 'off'}, lnow = lp.min || 5, lmins = [1, 3, 5, 10, 15, 30];
    const lseg = el => (lmins.includes(lnow) ? lmins : [...lmins, lnow].sort((a, b) => a - b)).map(m =>
      el('button', {type: 'button', class: 'agent-seg' + (m === lnow ? ' on' : ''), role: 'radio', 'aria-checked': String(m === lnow),
        'data-loop-min': String(m), onclick: e => { e.stopPropagation(); this._loopSet({loop_min: m}, 'loop_every'); }}, String(m)))
      .concat(this._loopMinBox(lnow));                         // any whole number ("loop should let me input a number of minutes i want")
    const lbtn = el => [['keep', 'Keep going'], ['stop', 'Stop loop']].map(([a, l]) =>
      el('button', {type: 'button', class: 'agent-seg agent-loop-ans', 'data-loop-answer': a,
        onclick: e => { e.stopPropagation(); this._loopSet({loop_answer: a}, 'loop_state'); }}, l));
    const quietN = this._quietCount();
    const vu = window.WBvoice && WBvoice.ui(S.wrap);          // this pane's read-aloud and hands-free switches (static/voice.js)
    const items = [
      // incognito (panes/ghost.py; the owner, 2026-10-10): on starts a ghost chat, off deletes it
      {id: 'ghost', cat: 'Session', label: 'Ghost mode', icon: this.ICON.ghost, toggle: !!d.ghost, cls: 'ghostrow',
        title: d.ghost ? 'on: this chat is not saved and other agents cannot see it · turning it off deletes it'
                       : 'incognito: a new chat that is not saved and that other agents cannot see',
        run: close(() => this._ghostMode(!d.ghost))},
      // binary delegation switch per front-facing pane (The owner: "theres delegation or no delegation for front facing panes and thats it"):
      // ON delegates 1-hop to workers with the scripted loop; OFF does work itself and refuses worker spawns. Hidden on spawned workers.
      {id: 'delegation', pin: 1, sw: 1, counted: 1, cat: 'Model', label: 'Delegation', icon: C.delegation, toggle: !!d.delegation,
        hide: !d.orchestrates,
        title: this.DELEG_TIP,
        run: () => this._cmdInline('delegation', {delegation: !d.delegation})},
      // goal loop (panes/agentloop.py; "a loop for an agent ... a goal field ... force loop with wakes ...
      // how often it should do a wake check"): on = the server wakes this pane with the goal whenever it is idle at a
      // check, never while it works. The state lives on the server (loops.json), so it outlives this tab
      {id: 'loop', pin: 1, sw: 1, counted: 1, cat: 'Model', label: 'Loop', icon: C.loop, toggle: !!lp.on, cls: 'looprow', loop: 1, disabled: !!d.ghost,
        title: d.ghost ? 'a ghost chat cannot loop: nothing is saved to resume' : this.LOOP_TIP,
        run: () => this._loopSet({loop: !lp.on}, 'loop')},
      {id: 'loop_goal', pin: 1, cat: 'Model', label: 'Loop goal', hide: !lp.on, field: true, loop: 1,
        title: 'What the agent keeps working toward. It is sent with every wake. Saved as you type.'},
      {id: 'loop_every', pin: 1, cat: 'Model', label: 'Wake check every…', hide: !lp.on, icon: this.ICON.clock, loop: 1,
        hint: lnow + ' min', ctl: lseg, title: this.LOOP_TIP, run: () => this._cmdMenu('loop')},
      {id: 'loop_state', pin: 1, cat: 'Model', label: this._loopWords(lp), hide: !lp.on, loop: 1, cls: 'loopstate' + (lp.done ? ' done' : ''),
        state: lp.state, ctl: lp.done ? lbtn : null, title: lp.done_text || lp.error || '', run: () => {}},
      {id: 'attach', cat: 'Context', label: 'Attach file…', icon: C.attach, run: close(() => S.picker.click())},
      // a switch like Thinking: on = tool calls hidden, the transcript is just
      // the conversation
      {id: 'focus', cat: 'Context', label: 'Focus mode', icon: C.focus, title: 'hides tool calls', toggle: !S.showTools,
        run: close(() => this._showTools(!S.showTools))},
      // automatic wakes without @user / QUESTION FOR USER: leave no trace; on shows them
      {id: 'quietwakes', cat: 'Context', label: 'Show quiet wakes' + (quietN ? ' (' + quietN + ')' : ''), icon: C.focus,
        toggle: !!S.showQuiet, title: (quietN ? quietN + (S.showQuiet ? ' shown' : ' hidden') + ' · ' : '') +
          'automatic wakes that do not address @user are hidden · on shows them',
        run: close(() => this._showQuiet(!S.showQuiet))},
      // the × moved here from every message ("i dont like the x always appearing, should maybe be in the settings
      // of the agent pane since i do it so rare"); an edit mode, on shows the × and the bar over the composer
      {id: 'remove_msgs', cat: 'Context', label: 'Remove messages', icon: C.remove_msgs, toggle: !!S.removeMode, hide: (d.capabilities || {}).prune === false,
        title: 'on: an × on every message · pick what to take out of the context, Remove forks the session without it',
        run: close(() => this._removeMode(!S.removeMode))},
      {id: 'fork', cat: 'Context', label: 'Fork conversation', icon: C.fork, hint: 'branch from here',
        disabled: !d.session_id || d.running || d.starting,
        run: close(() => this._resume(d.session_id, true, d.provider))},
      {id: 'clear', cat: 'Context', label: 'Clear conversation', icon: C.clear, hint: 'new session',
        run: close(() => this._new())},
      // the agent's CLI on the laptop (panes/_agent/laptophost.py; "run some agents from me and the guest on that laptop too"): a new chat
      // there, or back on the server. Claude chats only; the old chat stays in History on the host it ran on
      {id: 'where', cat: 'Session', label: d.where === 'laptop' ? 'New chat on the server' : 'New chat on laptop', icon: this.ICON.laptop,
        hint: d.where === 'laptop' ? 'runs on this machine' : 'runs on the Windows laptop', hide: d.provider && d.provider !== 'anthropic',
        title: d.where === 'laptop' ? 'this chat runs on the laptop; start the next one here on the server'
                                    : 'start a new chat whose agent runs on the laptop: its own checkout, commits come home as a branch after each turn',
        disabled: !!d.ghost, run: close(() => this._new(d.provider, d.where === 'laptop' ? 'server' : 'laptop'))},
      {id: 'model', pin: 1, cat: 'Model', label: 'Switch model…', icon: C.model, hint: modelName, chip: true,
        run: () => { this._closeMenu(); this._modelPop(); }},
      {id: 'effort', pin: 1, cat: 'Model', label: 'Effort…', hide: !!this._harness(d.model), icon: this.ICON.sliders,
        hint: mi && mi.supportsEffort === false ? 'n/a' : cap(d.effort || d.effort_default || 'default'), eff: true,
        run: () => this._cmdMenu('effort'), disabled: !!(mi && mi.supportsEffort === false),
        title: mi && mi.supportsEffort === false ? (mi.displayName || d.model) + ' does not take an effort level'
          : (d.effort ? '' : 'default from your settings — pick a stop to set it for this session · ') +
            (claude ? 'changing it restarts the session process; the conversation is kept' : 'applies to the next turn')},
      {id: 'mode', val: 1, cat: 'Permissions', label: 'Permission mode…', icon: this.ICON[(this.MODE_META[d.mode] || {}).i] || this.ICON.bypass,
        hint: (this.MODE_META[d.mode] || {}).t || d.mode || '', ctl: mseg,
        run: () => this._cmdMenu('mode')},
      // a switch for every model ("work for all models ... especially for my local"): Claude turns its
      // thinking budget off, the local model gets enable_thinking, Codex and Antigravity have no off level
      {id: 'thinking', pin: 1, sw: 1, counted: 1, cat: 'Model', label: 'Thinking', icon: C.thinking, cls: 'thinkrow',
        toggle: noThink ? true : d.thinking !== false, disabled: noThink,
        title: noThink ? ((d.capabilities || {}).thinkingWhy || 'this model cannot turn thinking off')
          : d.thinking === false ? 'off: the model answers without reasoning first · applies to the next message'
          : 'on: the model reasons before it answers · off answers faster' +
            (claude ? ' · switching restarts the session process, the conversation is kept' : ''),
        run: () => this._cmdInline('thinking', {thinking: d.thinking === false})},
      // off by default: the Artifact tool's instructions add ~18k tokens to
      // every request while it is on
      {id: 'artifacts', cat: 'Context', label: 'Artifacts', icon: C.artifacts, toggle: !!d.artifacts, hide: !claude,
        title: 'lets Claude publish claude.ai artifact pages · adds ~18k tokens to every request while on · ' +
               'switching restarts the session process, the conversation is kept',
        run: () => set({artifacts: !d.artifacts})},
      {id: 'context', val: 1, cat: 'Context', label: 'Context size…', icon: C.context, hide: claude || !d.context_limits,
        hint: d.context_limits ? WB.fmt.n(Math.floor((d.context_window || d.context_limits.default) * d.context_limits.percent / 100)) : '',
        run: () => this._cmdMenu('context')},
      // a slider to any size the model supports ("custom pull it to whatever i want thats supported by
      // model"); auto and off beside it; the range comes from the server (compact.py), disabled with its reason
      {id: 'autocompact', pin: 1, cat: 'Model', label: 'Auto-compact', icon: C.autocompact, slide: true,
        disabled: !(d.compact && d.compact.supported), hint: this._acHint(d), title: this._acTitle(d),
        run: () => {}},
      {id: 'allowed', val: 1, cat: 'Permissions', label: 'Allowed tools…', icon: C.allowed, hide: !claude, hint: list(d.allowed) || 'CLI default',
        title: '--allowedTools · these never prompt',
        run: ask('Allowed tools (comma-separated)', 'allowed', list(d.allowed), 'empty = the CLI default')},
      {id: 'disallowed', val: 1, cat: 'Permissions', label: 'Disallowed tools…', icon: C.disallowed, hide: !claude, hint: list(d.disallowed) || 'none',
        title: '--disallowedTools · these can never run',
        run: ask('Disallowed tools (comma-separated)', 'disallowed', list(d.disallowed), 'e.g. Bash(rm *),WebFetch')},
      {id: 'add_dirs', val: 1, cat: 'Permissions', label: 'Extra directories…', icon: C.add_dirs, hide: !claude, hint: list(d.add_dirs) || 'none',
        title: '--add-dir · checked against the project root',
        run: ask('Extra directories (comma-separated, relative to the project)', 'add_dirs', list(d.add_dirs))},
      {id: 'budget', val: 1, cat: 'Permissions', label: 'Spend cap…', icon: C.budget, hide: !claude, hint: d.budget ? '$' + d.budget : 'none',
        title: '--max-budget-usd for this session process',
        run: ask('Spend cap in USD (empty = none)', 'budget', d.budget || '')},
      {id: 'continue_at', cat: 'Session', label: 'Continue at reset', icon: C.continue_at, toggle: !!d.resume_at,
        disabled: !d.resume_at && !d.limit && !d.resume_watch_supported,
        title: d.resume_at
          ? 'On until you turn it off: sends “continue” after every usage reset or limit. '
            + (d.resume_at.at ? 'Next: ' + new Date(d.resume_at.at * 1000).toLocaleString() + '.'
                              : 'Waiting for the next usage window or limit.')
          : 'Send “continue” just after each usage window reset (or limit this pane hits), until turned off. Works with this tab closed.',
        run: () => this._toggleLimitContinue(!d.resume_at)},
      {id: 'resume', cat: 'Session', label: 'Resume conversation…', icon: C.resume, run: close(() => this._picker())},
      {id: 'rename', cat: 'Session', label: 'Rename session…', icon: C.rename, hint: d.name || '',
        run: close(() => { const n = prompt('Session name', d.name || '');
                           if (n !== null) this._settings({name: n}); })},
      {id: 'project_tag', cat: 'Session', label: 'Project tag…', icon: C.add_dirs,
        hint: d.project_tag || (d.project && d.project !== 'workspace' ? d.project : 'none'),
        hide: !!d.ghost || !!(window.WB && WB.guest && (WB.guest.restricted || WB.guest.peer)),
        title: 'Assign this pane to a project so authorized collaborators on that project can view or drive it',
        run: () => this._cmdMenu('project_tag')},
      {id: 'usage', val: 1, cat: 'Session', label: 'Context & usage…', icon: C.usage,
        hint: restart || this._usageSummary(d),
        title: restart ? 'applies on the next turn: the process restarts with --resume, the conversation is kept' : 'Context, cache TTL, token speed and compact',
        run: () => this._cmdMenu('usage')},
      {id: 'end', cat: 'Session', label: 'End chat', icon: C.end, run: close(() => this._close())},
      // from the head (0 clicks in 31 days on screen in every pane; "minimalise always visible surface")
      {id: 'popout', cat: 'Session', label: 'Pop out', icon: C.popout, hide: !S.popOutSelf || !!S.wrap.closest('.phone-shell'),
        title: 'this pane in its own window', run: close(() => S.popOutSelf())},
      // moved here from the composer row ("read aloud should be somewhere in the model/settings pane in
      // agent panes ... and not in front along with hands free conversation")
      {id: 'voice_read', cat: 'Voice', label: 'Read aloud', icon: C.sound, toggle: !!(vu && vu.auto), hide: !vu,
        disabled: !(vu && vu.can), title: 'speaks each finished reply in this pane · remembered across reloads',
        run: () => { vu.toggleAuto(); if (S.menuRedraw) S.menuRedraw(); }},
      {id: 'voice_loop', cat: 'Voice', label: 'Hands-free', icon: C.loop, toggle: !!(vu && vu.loop), hide: !vu,
        disabled: !(vu && vu.can), title: 'listens, sends what you say, reads the reply, listens again · starts off after a reload',
        run: close(() => vu.toggleLoop())},
      {id: 'whisper', val: 1, cat: 'Voice', label: 'Whisper', icon: C.whisper, hint: this._sttHint(v), title: this._sttTitle(v),
        disabled: !v || v.running || v.loading, run: () => this._sttWarm()},
      // Dictation language (a speaker in another language): a tap cycles English, Second-language, Auto; ptt.js sends it with every
      // clip. English is the small English model with the owner's vocabulary; the others a bigger multilingual one without it.
      {id: 'dictation_lang', val: 1, cat: 'Voice', label: 'Dictation language', icon: C.whisper, hint: this._dictLang().label,
        title: 'the language you dictate in · English uses the fast English model, Second-language and Auto a bigger one that loads on first use · remembered in this browser',
        run: () => { this._dictLangNext(); if (S.menuRedraw) S.menuRedraw(); }},
      {id: 'whisper_keep', cat: 'Voice', label: 'Keep Whisper loaded', icon: C.whisper, toggle: kept, disabled: !v || v.env,
        title: envNote || 'on: never unloads, so a dictation never waits ~10 s for it to load · holds about 1 GB · ' +
               'one worker for every pane and the phone',
        run: () => this._sttSet({keep: !kept})},
      {id: 'whisper_unload', val: 1, cat: 'Voice', label: 'Unload Whisper after…', icon: C.whisper, disabled: !v || v.env, title: envNote,
        hint: !v ? '' : kept ? 'never' : this._sttMin(v.idle_min), run: () => this._cmdMenu('whisper')},
    ].filter(x => !x.hide);
    const laid = this._cmdLayout(items, sub === 'more');
    if (sub !== 'more') return laid;
    /* More, one level down: its rows by section, most used first inside one. Actions and switches are tiles, a row
       whose value matters keeps its full width. */
    const rows = laid.filter(it => it.zone === 'more').map(it => ({...it, sec: it.cat,
      zone: it.ctl ? 'ctl' : it.val ? 'more' : 'tile'}));
    const secs = new Set(['Session', 'Context', 'Permissions', 'Voice', ...rows.map(it => it.sec)]);       // a new item's section still shows
    return [back('More'), ...[...secs].flatMap(s => rows.filter(it => it.sec === s))];
  },

  _usageSummary(d) {
    const S = this._s, parts = [];
    const ctxTxt = S.ctxBtn && S.ctxBtn.textContent ? S.ctxBtn.textContent : (WB.fmt.n(d.ctx_used) + ' ctx');
    if (ctxTxt) parts.push(ctxTxt);
    if (S.cacheBtn && !S.cacheBtn.hidden && S.cacheBtn.textContent) parts.push(S.cacheBtn.textContent);
    const sp = d.speed;
    if (sp && (sp.pf || sp.dec)) parts.push((sp.pf || '–') + '/' + (sp.dec || '–'));
    return parts.join(' · ');
  },

  /* The root's zones from the server's layout (cmdusage.layout): model and effort as rows; the switches and the used
     items as tiles; the loop's rows and auto-compact; the rest under More, except a switch that is on. Without a
     layout (an older server) the flags above and the written order stand. */
  _cmdLayout(items, asMore) {
    const S = this._s, lay = S.menuLay || S.cmdmenu;
    const byId = new Map(items.map(it => [it.id, it]));
    const take = (ids, zone) => ids.map(id => byId.get(id)).filter(Boolean).map(it => { it.zone = zone; byId.delete(it.id); return it; });
    const pinned = lay ? lay.pinned : items.filter(it => it.pin).map(it => it.id);
    const sw = lay && lay.switches || items.filter(it => it.sw).map(it => it.id);
    const below = lay && lay.below || [];
    const top = take(pinned.filter(id => !sw.includes(id) && !below.includes(id)), 'ctl');
    const tiles = [...take(sw, 'tile'), ...take(lay ? lay.main : items.filter(it => !it.pin).map(it => it.id), 'tile')];
    const after = take(below, 'ctl');
    const more = take(lay ? lay.more : [], 'more');
    [...byId.values()].forEach(it => { it.zone = 'more'; more.push(it); });          // an id the server does not know yet
    if (!asMore) {
      more.filter(it => it.toggle && it.id !== 'whisper_keep').forEach(it => {        // Keep Whisper is on by default
        it.zone = 'tile'; more.splice(more.indexOf(it), 1); tiles.push(it); });
      for (const id of ['mode', 'usage']) {                                           // moved out of composer footer (08-12)
        for (const arr of [more, tiles]) {
          const mi = arr.findIndex(it => it.id === id);
          if (mi >= 0) { const [it] = arr.splice(mi, 1); it.zone = 'ctl'; after.push(it); break; }
        }
      }
    }
    // a row whose value matters keeps its full width: under the tiles, so it never splits them
    return [...top, ...tiles.filter(it => !it.val), ...tiles.filter(it => it.val), ...after, ...more];
  },

  /* one click on a menu item, counted by the server (cmdusage.py). Fire and forget: the answer holds the
     new order, which the menu uses from its next opening on, never while it is open. The request leaves after
     the click's own action has sent its request (a microtask later), because both queue for the browser's few
     connections to the server and the action is the one that is waited for. "End session" is sent at once:
     the pane is gone by the time a microtask runs. */
  _cmdUse(id) {
    const S = this._s;
    if (!id || !S || S.dead) return;
    const send = () => {
      if (this._s !== S && id !== 'end') return;
      this._post('/api/agent/cmdmenu', {item: id}).then(r => { if (r && r.cmdmenu && !S.dead) S.cmdmenu = r.cmdmenu; }).catch(() => {});
    };
    if (id === 'end') send(); else queueMicrotask(send);
  },

  /* a control inside a row (an effort stop, a mode icon, a loop minute): applied on the screen at once and
     sent to the server; the answer settles it (or puts the old value back when the server refused), and the
     menu stays open so several can be tuned in one visit. The server can take a while: a change that restarts
     the session process answers late, and the control must not wait for it. */
  async _cmdInline(id, patch) {
    const S = this._s;
    if (!S || S.dead) return;
    const done = this._settings(patch);                        // its request leaves first
    const was = S.snap, mine = was ? {...was, ...patch} : null;
    if (mine) S.snap = mine;
    if (S.menuRedraw) S.menuRedraw();
    if (S.modelPopDraw) S.modelPopDraw();
    this._cmdUse(id);
    await done;
    if (S && !S.dead) {
      if (mine && S.snap === mine) S.snap = was;               // refused or unanswered: the old value stands
      if (S.menuRedraw) S.menuRedraw();
      if (S.modelPopDraw) S.modelPopDraw();
    }
  },

  /* ── Whisper: keep it loaded (The owner, 2026-10-06) ─────────────────────────
     /api/stt/status when the menu opens, /api/stt/settings on a change; the
     server saves it and its reaper reads it on the next pass. */
  _sttMin(m) {
    return !m ? '' : m % 60 ? m + ' min' : m / 60 + ' h';
  },

  _sttHint(v) {
    if (!v) return '…';
    if (v.loading) return 'loading…';
    if (!v.running) return 'not loaded · tap to load';
    return ['loaded', v.mb ? (v.mb / 1024).toFixed(1) + ' GB' : '',
            v.idle != null ? 'idle ' + WB.fmt.dur(v.idle) : ''].filter(Boolean).join(' · ');
  },

  /* Dictation language: wb.ptt.lang in localStorage, read by ptt.js for every clip. */
  _DICT_LANGS: [['en', 'English'], ['hr', 'Second language'], ['auto', 'Auto-detect']],
  _dictLang() {
    let v = 'en';
    try { v = localStorage.getItem('wb.ptt.lang') || 'en'; } catch (_) {}
    const hit = this._DICT_LANGS.find(l => l[0] === v) || this._DICT_LANGS[0];
    return {code: hit[0], label: hit[1]};
  },
  _dictLangNext() {
    const i = this._DICT_LANGS.findIndex(l => l[0] === this._dictLang().code);
    const next = this._DICT_LANGS[(i + 1) % this._DICT_LANGS.length][0];
    try { localStorage.setItem('wb.ptt.lang', next); } catch (_) {}
    if (next !== 'en') WB.post('/api/stt/warm', {lang: next}).catch(() => {});    // load the bigger model now, not on the first clip
  },

  _sttTitle(v) {
    if (!v) return '';
    const where = v.device === 'cuda' ? 'on the GPU' : v.device === 'cpu' ? 'on the CPU' : '';
    const stop = v.stop_after == null ? 'kept loaded'
      : 'unloads after ' + WB.fmt.dur(v.stop_after) + ' idle' +
        (v.running && v.idle != null ? ' (in ' + WB.fmt.dur(Math.max(0, v.stop_after - v.idle)) + ')' : '');
    return [v.running ? 'Whisper ' + where : 'Whisper not loaded: the next dictation waits for it',
            v.load ? 'loads in ' + v.load + ' s' : '', stop].filter(Boolean).join(' · ');
  },

  async _sttFetch(force) {
    const S = this._s;
    if (!force && Date.now() - (S.sttAt || 0) < 2000) return;
    S.sttAt = Date.now();
    let v;
    try { v = await WB.get('/api/stt/status'); } catch (_) { return; }   // offline: the rows stay as they were
    if (S.dead || !v || v.error) return;
    S.stt = v;
    if (S.menuRedraw) S.menuRedraw();
    if (S.modelPopDraw) S.modelPopDraw();
  },

  async _sttSet(patch) {
    const S = this._s;
    S.stt = {...(S.stt || {}), ...patch};            // the toggle flips now; the answer corrects it
    if (S.menuRedraw) S.menuRedraw();
    if (S.modelPopDraw) S.modelPopDraw();
    let r;
    try { r = await WB.post('/api/stt/settings', patch); } catch (e) { WB.toast('Whisper setting: ' + e.message); }
    if (S.dead) return;
    if (r && !r.error) S.stt = r; else await this._sttFetch(true);
    S.sttAt = Date.now();
    if (S.menuRedraw) S.menuRedraw();
    if (S.modelPopDraw) S.modelPopDraw();
  },

  /* "tap to load": the same warm the push-to-talk button sends, then the row
     follows the load while the menu stays open */
  async _sttWarm() {
    const S = this._s;
    if (!S || S.dead || S.sttWarming) return;
    S.sttWarming = true;
    S.stt = {...(S.stt || {}), loading: true};
    if (S.menuRedraw) S.menuRedraw();
    if (S.modelPopDraw) S.modelPopDraw();
    try {
      try { await WB.post('/api/stt/warm', {}); } catch (_) {}   // the polling below says what happened
      const t0 = Date.now();
      while ((S.menu || S.pop) && !S.dead && Date.now() - t0 < 130000) {
        await new Promise(r => setTimeout(r, 1500));
        if (S.dead || (!S.menu && !S.pop)) break;
        await this._sttFetch(true);
        if (!S.stt || S.stt.running || (!S.stt.loading && Date.now() - t0 > 4000)) break;
      }
    } finally { S.sttWarming = false; }
  },

  /* The menu is built once per opening and kept: every row's node is made the first time the row is shown (the
     More rows only when More opens) and the filter, More and a late answer only change which nodes sit in the list
     (reconcile) and rewrite the ones whose words changed. Nothing is parsed or rebuilt per keystroke. */
  _cmdMenu(sub) {
    const S = this._s, el = WB.el;
    if (!S || S.dead) return;
    if (S.menu && sub === undefined) { this._closeMenu(); return; }    // toggle
    this._closePop();
    if (S.menu) { S.menu.remove(); S.menu = null;
                  if (S.menuOff) document.removeEventListener('pointerdown', S.menuOff, true);
                  if (S.menuKeyOff) document.removeEventListener('keydown', S.menuKeyOff);
                  S.menuOff = S.menuKeyOff = null; }
    sub = sub || '';
    if (sub === '' || sub === 'more') S.menuBack = sub;       // a row opened from More goes back to More
    const d = S.snap || S.last || {};
    if (sub === '') S.menuLay = S.cmdmenu;           // the order holds while the menu is open
    let items = this._cmdItems(d, sub);
    const filt = el('input', {type: 'text', class: 'agent-menu-filter',
      placeholder: 'Filter actions…', autocomplete: 'off', spellcheck: 'false'});
    const list = el('div', {class: 'agent-menu-list'});
    // `kbd`: the keys drive the highlight (.sel); the first pointer move hands it to :hover (app.css)
    const menu = el('div', {class: 'agent-menu card kbd' + (sub === 'more' ? ' morelevel' : '')}, filt, list);
    menu.addEventListener('pointermove', e => { if (e.pointerType !== 'touch') menu.classList.remove('kbd'); });
    S.menu = menu; S.menuVis = [];
    let sel = 0;
    const paintSel = () => S.menuVis.forEach((it, i) => { if (it.node) it.node.classList.toggle('sel', i === sel); });
    // the click is counted after the action's own request has been sent: both wait for the same few connections
    const go = it => { if (!it || it.disabled) return; if (!it.counted) this._cmdUse(it.id); if (it.sub) { this._cmdMenu(it.sub); return; } it.run(); };
    const root = sub === '';
    let nMore = items.filter(it => it.zone === 'more').length, filterOn = false;
    const secs = new Map(), empty = el('div', {class: 'faint agent-menu-empty'}, 'No matching actions');
    const sec = t => { let n = secs.get(t); if (!n) { n = el('div', {class: 'agent-menu-sec'}, t); secs.set(t, n); } return n; };
    const moreBtn = el('button', {type: 'button', class: 'agent-menu-more', 'data-cmd-more': '',
      title: 'Everything else, by section', onclick: () => this._cmdMenu('more')},
      'More', el('span', {class: 'faint'}, ''), el('span', {class: 'agent-menu-chev', html: this.ICON.chev}));
    const moreCount = moreBtn.children[0];
    // typing filters at once; this is the way in without a keyboard (a phone)
    const findBtn = el('button', {type: 'button', class: 'agent-menu-more agent-menu-find', 'data-cmd-find': '',
      title: 'Filter every action, or just start typing',
      onclick: () => { filterOn = true; apply(); try { filt.focus(); } catch (_) {} }}, 'Filter');
    const moreRow = el('div', {class: 'agent-menu-morerow'}, moreBtn, findBtn);
    /* what a row shows, as one string: a row whose string is unchanged keeps its node */
    const sig = it => [it.label, it.hint, it.title, it.toggle, it.disabled, it.zone, it.cls, it.fold, JSON.stringify(it.attrs || ''),
      it.icon, it.ctl || it.eff ? [d2().mode, d2().effort, d2().delegation, d2().provider].join() : '',
      it.slide ? [d2().autocompact, d2().model, JSON.stringify(d2().compact || '')].join() : '',
      it.loop ? [(d2().loop || {}).min, (d2().loop || {}).done, it.field ? '' : (d2().loop || {}).state, d2().ghost].join() : ''].join('\u0001');
    const d2 = () => S.snap || S.last || {};
    const nodeOf = it => {
      if (it.node) return it.node;
      if (it.field) { it.sig = sig(it); return (it.node = this._loopField(it, d2)); }     // a sig, or every redraw reads the row as changed and replaces the textarea mid-typing
      const zone = it.zone || 'row';
      const ctl = it.ctl ? el('div', {class: 'agent-segs', role: 'radiogroup', 'aria-label': it.label.replace('…', '')}, ...it.ctl(el)) : null;
      const tile = zone === 'tile' && !it.val;         // an item whose value matters (Whisper's state, a list) keeps its full row
      let right = null;
      const wordEl = it.slide ? el('span', {class: 'agent-menu-hint agent-ac-val'}, it.hint || '') : null;
      if (it.slide) right = this._compactTrack(S.snap || S.last || {}, wordEl);
      else if (it.eff) right = this._effTrack(S.snap || S.last || {}, () => this._cmdUse('effort'), () => S.menuRedraw && S.menuRedraw());
      else if (it.toggle !== undefined) right = el('span', {class: 'agent-menu-toggle' + (it.toggle ? ' on' : '')}, el('span', {class: 'knob'}));
      else if (it.chip) right = el('span', {class: 'agent-chip'}, it.hint || '', el('span', {class: 'agent-chip-chev', html: this.ICON.chev}));
      else if (!tile && !ctl) right = el('span', {class: 'agent-menu-hint'}, it.hint || '');
      // a tile shows an icon and a name: its words go to the tooltip. A control row shows its value in words
      // only where the control cannot (effort: "High"; loop: "5 min")
      const tip = it.title || (tile ? it.label.replace('…', '') + (it.hint ? ' · ' + it.hint : '') : '');
      const word = wordEl || (zone === 'ctl' && (it.eff || it.id === 'loop_every' || it.id === 'mode') && it.hint
        ? el('span', {class: 'agent-menu-hint'}, it.hint) : null);
      it.sig = sig(it);
      return (it.node = el('div', {class: 'agent-menu-item' + (it.disabled ? ' dis' : '') +
          (it.cls ? ' ' + it.cls : '') + (tile ? ' tile' : zone === 'ctl' ? ' ctl' : '') +
          (it.toggle ? ' on' : ''), title: tip, 'data-cmd': it.id || '', ...(it.attrs || {}),
        onpointerenter: () => {                   // the keys carry on from the row under the pointer; two nodes change, not all
          const k = S.menuVis.indexOf(it);
          if (k < 0 || k === sel) return;
          const was = S.menuVis[sel]; sel = k;
          if (was && was.node) was.node.classList.remove('sel');
          it.node.classList.add('sel');
        },
        onclick: () => go(it)},
        el('span', {class: 'agent-menu-label'},
          it.icon ? this.ICO_NODE('agent-menu-ico', it.icon) : null, it.label),
        word, ctl, right));
    };
    /* put exactly `seq` in the list, moving only what is out of place */
    const reconcile = seq => {
      const want = new Set(seq);
      for (let n = list.firstChild; n;) { const nx = n.nextSibling; if (!want.has(n)) n.remove(); n = nx; }
      let cur = list.firstChild;
      for (const n of seq) { if (n === cur) cur = cur.nextSibling; else list.insertBefore(n, cur); }
    };
    const apply = () => {
      const q = filt.value.trim().toLowerCase();
      const hit = it => !q || (it.hay || (it.hay = (it.label + ' ' + (it.hint || '') + ' ' + (it.cat || it.sec || '')).toLowerCase())).includes(q);
      const open = !!q || !root;                           // a search looks in More too
      menu.classList.toggle('nofilter', (root || sub === 'more') && !q && !filterOn);
      // a folded group's rows wait until the filter looks for something; its header goes while it does
      const vis = items.filter(it => hit(it) && (it.zone !== 'more' || open) && (!it.fold || q) && (!it.hd || !q));
      S.menuVis = vis; sel = Math.min(sel, Math.max(0, vis.length - 1));
      const seq = [];
      let lastSec = null, lastZone = null;
      vis.forEach(it => {
        const zone = it.zone || 'row';
        if (root) {
          if (zone !== lastZone) {
            if (zone === 'more') seq.push(sec('More'));
            lastZone = zone;
          }
        } else if (it.sec !== lastSec) { seq.push(sec(it.sec)); lastSec = it.sec; }
        seq.push(nodeOf(it));
      });
      if (root && nMore && !q) {
        seq.push(moreRow);
        if (moreCount.textContent !== String(nMore)) moreCount.textContent = String(nMore);
      }
      if (!vis.length) seq.push(empty);
      reconcile(seq);
      vis.forEach(it => { if (it.sync) it.sync(); });          // the loop goal's text follows the server unless it is being typed
      paintSel();
      // Whisper's state is fetched when a Whisper row is on screen, not at every opening
      if (vis.some(it => it.id && it.id.startsWith('whisper'))) this._sttFetch();
    };
    const coarse = window.matchMedia && matchMedia('(pointer:coarse)').matches;
    // a click that leaves the menu open leaves the keys on it (the rows are not focusable, so focus would drop to the page);
    // a field in a row keeps its cursor, and a touch screen does not get a keyboard
    menu.addEventListener('click', e => {
      if (S.menu !== menu || coarse || e.target.closest('input,textarea,select')) return;
      try { filt.focus({preventScroll: true}); } catch (_) {}
    });
    filt.oninput = () => { sel = 0; apply(); };
    filt.onkeydown = e => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') menu.classList.add('kbd');
      if (e.key === 'ArrowDown') { e.preventDefault(); sel = Math.min(sel + 1, S.menuVis.length - 1); paintSel(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); sel = Math.max(sel - 1, 0); paintSel(); }
      else if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && !filt.value && this._acNudge(S.menuVis[sel], e.key === 'ArrowRight' ? 1 : -1, e.shiftKey)) e.preventDefault();
      else if (e.key === 'Enter') { e.preventDefault(); go(S.menuVis[sel]); }
      else if (e.key === 'Escape') { e.preventDefault(); this._closeMenu(); }
      else if (e.key === 'Backspace' && !filt.value && sub) { e.preventDefault(); this._cmdMenu(sub === 'more' ? '' : S.menuBack || ''); }
    };
    S.menuOff = e => {
      if (menu.contains(e.target) || (S.modelPill && S.modelPill.contains(e.target))) return;
      this._closeMenu();
    };
    S.menuKeyOff = e => {
      if (e.key === 'Escape' && S.menu === menu) { e.preventDefault(); e.stopPropagation(); this._closeMenu(); }
    };
    document.addEventListener('pointerdown', S.menuOff, true);
    document.addEventListener('keydown', S.menuKeyOff);
    /* a late answer (the Whisper rows, a control just set) refreshes in place: the filter and focus stay, a row
       whose words did not change keeps its node, and when nothing visible changed nothing is touched */
    S.menuRedraw = () => {
      if (S.menu !== menu) return;
      const nowd = S.snap || S.last || {};
      const fresh = this._cmdItems(nowd, sub);
      const key = it => it.id || it.sec + '\u0001' + it.label;
      if (fresh.length === items.length && fresh.every((it, i) => key(it) === key(items[i]))) {
        fresh.forEach((it, i) => {
          const old = items[i], keep = old.node, was = old.sig;
          Object.assign(old, it, {node: keep, sig: was, hay: undefined});
          if (keep && was !== sig(old) && !(keep.contains(document.activeElement) && /^(TEXTAREA|INPUT)$/.test(document.activeElement.tagName))) old.node = undefined;      // its words changed: rebuilt on the next apply, never while a text field in it has the cursor
        });
      } else { items = fresh; nMore = items.filter(it => it.zone === 'more').length; }
      apply();
    };
    apply();
    if (sub === 'whisper') this._sttFetch();
    S.dock.firstChild.append(menu);
    window.WBphone?.fitMenu?.(menu);
    // on a touch screen the hidden filter must not call up the keyboard: its Filter button does that
    if (!((root || sub === 'more') && coarse)) setTimeout(() => { if (S.menu === menu && !S.dead) try { filt.focus(); } catch (_) {} }, 0);
  },

  /* ── model / mode popovers (VS Code CC 2026-09) ─────────────────────── */
  _closePop() {
    const S = this._s; if (!S || !S.pop) return;
    clearTimeout(S.acT); S.acT = 0;
    S.pop.remove(); S.pop = null; S.popKind = null; S.modelPopDraw = null;
    if (S.popOff) document.removeEventListener('pointerdown', S.popOff, true);
    if (S.popKeyOff) document.removeEventListener('keydown', S.popKeyOff);
    S.popOff = S.popKeyOff = null;
    if (S.popClean) { try { S.popClean(); } catch (_) {} S.popClean = null; }
  },

  _bindPopOff(pop, anchor) {
    const S = this._s;
    S.popOff = e => { if (!pop.contains(e.target) && !(anchor && anchor.contains(e.target))) this._closePop(); };
    S.popKeyOff = e => { if (e.key === 'Escape' && S.pop === pop) { e.preventDefault(); e.stopPropagation(); this._closePop(); } };
    document.addEventListener('pointerdown', S.popOff, true);
    document.addEventListener('keydown', S.popKeyOff);
  },

  _modelShort(d) {
    /* The pill says the model as the description's first segment ("Fable
       5.1", "Sonnet 5") when that is short, else the display name without
       its parenthetical ("Default"). */
    const S = this._s;
    const h = this._harness(d.model);
    if (h) return 'Qwen · ' + h.short;
    const curVal = this._activeModelValue(d);
    const mi = (S.models || []).find(m => m.value === curVal)
      || (S.models || []).find(m => m.value === d.model);
    if (!mi) {
      const raw = String(d.model || '').replace(/^[a-z]+:/, '').replace(/@.*$/, '');
      if (!raw) return 'default';
      return raw.split('-').map(w => /^gpt$/i.test(w) ? 'GPT' : w ? w[0].toUpperCase() + w.slice(1) : '').join(' ');
    }
    const seg = String(mi.description || '').split(' · ')[0].trim();
    if (seg && seg.length <= 14) return seg;
    return String(mi.displayName || mi.value).replace(/\s*\(.*\)\s*$/, '');
  },

  /* the effort the button shows beside the model: null where the model takes none (a harness, a model without a dial) */
  _effortLabel(d, mi) {
    if (this._harness(d.model) || d.provider === 'local' || (mi && mi.supportsEffort === false)) return null;
    const key = d.effort || d.effort_default || 'high';
    const abbr = {low: 'lo', medium: 'med', high: 'hi', xhigh: 'xhi', max: 'max', ultracode: 'ultra'}[key] || key.slice(0, 3);
    return {key, full: key.charAt(0).toUpperCase() + key.slice(1), abbr: ' ' + abbr};
  },

  /* F / O / S / H — the family of the model that actually answers */
  _modelLetter(d, mi) {
    if (this._harness(d.model)) return 'Q';
    const s = String((mi && (mi.resolvedModel || mi.value)) || d.live_model || d.model || '').toLowerCase();
    for (const [k, l] of [['astra', 'A'], ['sol', 'S'], ['terra', 'T'], ['luna', 'L'], ['fable', 'F'], ['opus', 'O'], ['sonnet', 'S'], ['haiku', 'H']]) if (s.includes(k)) return l;
    if (d.provider === 'openai') return 'G';
    return (s[0] || 'd').toUpperCase();
  },

  _localModeDescription(mode, d) {
    const h = d && this._harness(d.model);
    if (h && h.provider === 'local')        // OpenCode / Pi: their own tools (panes/local_harness.py MODES)
      return mode === 'plan'
        ? (h.id === 'pi' ? 'Read-only tools: read, grep, find, ls.' : "OpenCode's plan agent: reads and runs commands, no edits.")
        : 'Every tool ' + h.label + ' has, nothing asks.';
    return ({plan: 'Read workspace files; no writes or shell commands.',
      manual: 'Ask before each workspace file write; no shell commands.',
      acceptEdits: 'Allow workspace file writes; no shell commands.'})[mode] || 'Workspace file tools only.';
  },

  _cycleMode() {
    const S = this._s, d = S.snap || S.last || {};
    const order = this.MODE_ORDER.filter(m => (S.modes || this.MODE_ORDER).includes(m));
    const i = order.indexOf(d.mode);
    const next = order[(i + 1) % order.length];
    this._cmdUse('mode');
    this._settings({mode: next});
    if (S.pop && S.popKind === 'mode') this._popMenu('mode', true);
  },

  /* the effort stops, one control for the model popover's row and the "/" menu's: used() counts the click
     (cmdusage.py), after() runs once the server has answered */
  _effTrack(d, used, after) {
    const S = this._s, el = WB.el;
    const mi = (S.models || []).find(m => m.value === this._activeModelValue(d));
    const base = (mi && mi.supportedEffortLevels && mi.supportedEffortLevels.length)
      ? mi.supportedEffortLevels : (S.efforts || []).filter(e => e !== 'ultracode');
    const levels = d.provider !== 'anthropic' ? base : [...base.filter(e => e !== 'ultracode'), 'ultracode'];
    const dis = !!(mi && mi.supportsEffort === false);
    const cur = d.effort || d.effort_default || 'high';
    return el('div', {class: 'agent-eff' + (dis ? ' dis' : ''),
      role: 'radiogroup', 'aria-label': 'Effort'},
      ...levels.map(v => el('i', {class: (v === cur ? 'on' : '') + (v === 'ultracode' ? ' ultra' : ''),
        role: 'radio', 'aria-checked': String(v === cur), 'data-effort': v,
        title: v === 'ultracode' ? 'ultracode — xhigh + workflow orchestration (this session)' : v,
        onclick: async e => {
          e.stopPropagation();
          if (dis || !S || S.dead) return;
          const track = e.currentTarget.parentNode, was = S.snap;
          const mark = on => Array.from(track.children).forEach(i => {
            i.classList.toggle('on', i.dataset.effort === on); i.setAttribute('aria-checked', String(i.dataset.effort === on)); });
          mark(v);                                           // the stop moves now; the server's answer settles it
          const mine = was ? {...was, effort: v} : null;
          if (mine) S.snap = mine;
          const done = this._settings({effort: v});
          if (used) used();
          await done;
          if (!S || S.dead) return;
          if (mine && S.snap === mine) { S.snap = was; mark(was.effort || was.effort_default || 'high'); }   // refused
          if (after) after();
        }})));
  },

  /* ── auto-compact slider (The owner, 2026-10-10) ─────────────────────────────────
     The range is the server's (panes/_agent/compact.py, snapshot `compact`): the model's real window, the local
     server's context, or "disabled" with the reason. Moving it updates the number at once; letting go saves it
     (one request); auto and off sit beside it, and a second tap on the lit one hands it back to the default. */
  _acFmt(n) {
    return n >= 1e6 ? +(n / 1e6).toFixed(2) + 'M' : Math.round(n / 1000) + 'k';
  },

  /* what the slider stands on: {mode: 'auto'|'off'|'', n} */
  _acState(d) {
    const cp = d.compact || {}, raw = String(d.autocompact || '');
    if (raw === 'auto' || raw === 'off') return {mode: raw, n: cp.default || cp.max};
    const n = Number(raw);
    return {mode: '', n: n > 0 ? Math.max(cp.min, Math.min(n, cp.max)) : (cp.default || cp.max)};
  },

  _acHint(d) {
    const cp = d.compact || {};
    if (!cp.supported) return 'n/a';
    const s = this._acState(d);
    return s.mode || this._acFmt(s.n);
  },

  _acTitle(d) {
    const cp = d.compact || {};
    if (!cp.supported) return cp.why || 'this model has no compaction setting';
    const s = this._acState(d), raw = String(d.autocompact || '');
    return 'Auto-compact: the conversation is summarised once the context reaches this size (' +
      this._acFmt(cp.min) + ' to ' + this._acFmt(cp.max) + ', ' + WB.fmt.n(cp.max) + ' is this model\'s limit)' +
      (raw ? '' : '\ndefault ' + this._acFmt(cp.default || cp.max) + ' — move the slider to set it for this session') +
      (cp.how ? '\napplies through ' + cp.how : '') +
      '\nauto: the program decides · off: no setting is passed';
  },

  _compactTrack(d, word) {
    const S = this._s, el = WB.el, cp = d.compact || {}, dis = !cp.supported;
    const st = this._acState(d);
    const lo = cp.min || 0, hi = cp.max || 1, step = cp.step || 1000;
    const range = el('input', {type: 'range', class: 'agent-ac-range', min: lo, max: hi, step: 1,
      value: dis ? lo : st.n, 'aria-label': 'Auto-compact threshold in tokens', disabled: dis,
      'aria-valuetext': dis ? 'unavailable' : this._acFmt(st.n)});
    const pill = el('div', {class: 'agent-ac' + (st.mode ? ' off' : '') + (dis ? ' dis' : ''), 'data-ac': st.mode || 'n'}, range);
    const snap = raw => {                        // whole thousands, but the top stop is the model's exact limit
      let v = Math.round(raw / step) * step;
      if (raw >= hi - step / 2) v = hi;
      return Math.max(lo, Math.min(v, hi));
    };
    const show = v => {
      range.value = v; range.setAttribute('aria-valuetext', this._acFmt(v));
      word.textContent = this._acFmt(v); pill.classList.remove('off'); pill.dataset.ac = 'n';
      chips.forEach(c => { c.classList.remove('on'); c.setAttribute('aria-checked', 'false'); });
    };
    const commit = v => this._cmdInline('autocompact', {autocompact: String(v)});
    range.addEventListener('input', () => show(snap(Number(range.value))));
    range.addEventListener('change', () => commit(snap(Number(range.value))));
    for (const ev of ['click', 'pointerdown', 'keydown']) range.addEventListener(ev, e => e.stopPropagation());
    range._nudge = (dir, big) => {               // the arrow keys, driven from the filter box; saved after a pause
      if (dis) return;
      const v = snap(Number(range.value) + dir * (big ? 50000 : 10000));
      show(v); clearTimeout(S.acT); S.acT = setTimeout(() => commit(v), 450);
    };
    const chips = ['auto', 'off'].map(m => el('button', {type: 'button', class: 'agent-seg' + (st.mode === m ? ' on' : ''),
      role: 'radio', 'aria-checked': String(st.mode === m), 'data-ac-mode': m, disabled: dis,
      title: m === 'auto' ? 'auto: the program decides when to compact' : 'off: no compaction setting is passed',
      onclick: e => { e.stopPropagation(); this._cmdInline('autocompact', {autocompact: st.mode === m ? '' : m}); }}, m));
    return el('div', {class: 'agent-ac-wrap'}, pill, el('div', {class: 'agent-segs' + (dis ? ' off' : ''), role: 'radiogroup',
      'aria-label': 'Auto-compact mode'}, ...chips));
  },

  _acNudge(it, dir, big) {
    const r = it && it.slide && it.node && it.node.querySelector('.agent-ac-range');
    if (!r || r.disabled) return false;
    r._nudge(dir, big);
    return true;
  },

  _effRow(d) {
    const S = this._s, el = WB.el, I = this.ICON;
    const mi = (S.models || []).find(m => m.value === this._activeModelValue(d));
    const dis = !!(mi && mi.supportsEffort === false);
    const cur = d.effort || d.effort_default || 'high';
    const cap = t => t.charAt(0).toUpperCase() + t.slice(1);
    const track = this._effTrack(d, () => this._cmdUse('effort'));
    return el('div', {class: 'agent-pop-row agent-pop-eff', title: dis
        ? (mi.displayName || d.model) + ' does not take an effort level'
        : (d.effort ? '' : 'default from your settings — pick a stop to set it for this session')},
      el('span', {class: 'agent-pop-ico', html: I.sliders}),
      el('span', {class: 'agent-pop-t'}, 'Effort ',
        el('span', {class: 'faint'}, dis ? '(n/a)' : '(' + cap(cur) + ')')),
      track);
  },

  /* ── goal loop (panes/agentloop.py) ─────────────────────────────────────────────────────────────
     The switch, the goal and the check interval are settings the server keeps (loops.json); this only
     shows them and sends changes. `_loopSet` applies a change on the screen at once, like `_cmdInline`,
     and puts the old value back when the server refuses it. */
  LOOP_TIP: 'Loop: while on, the server wakes this agent with its goal whenever it is idle at a check (never while it ' +
    'is working or thinking). It survives restarts, a dead process and usage limits. Only switching it off ends it.',

  _loopWords(lp) {
    const at = t => t ? new Date(t * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : '';
    const n = lp.wakes ? ' · ' + lp.wakes + ' wake' + (lp.wakes === 1 ? '' : 's') + ' so far' : '';
    if (lp.done) return 'Done? "' + String(lp.done_text || '').slice(0, 70) + '" — keep going or stop?';
    switch (lp.state) {
      case 'needs-goal': return 'Write a goal to start the loop';
      case 'working': return 'Working: no wake sent' + (lp.next_at ? ' · next check ' + at(lp.next_at) : '') + n;
      case 'limit': return 'Waiting for the usage limit to reset' + (lp.reset ? ' · ' + at(lp.reset) : '') + n;
      case 'error': return 'Last wake failed: ' + String(lp.error || '').slice(0, 80) + (lp.next_at ? ' · retry ' + at(lp.next_at) : '');
      default: return 'Idle: wakes at the next check' + (lp.next_at ? ' · ' + at(lp.next_at) : '') + n;
    }
  },

  _loopSig(d) {
    const l = (d && d.loop) || {};
    return [l.on, l.state, l.done, l.min, l.wakes, l.next_at, l.error, l.goal].join('\u0001');
  },

  async _loopSet(patch, id) {
    const S = this._s;
    if (!S || S.dead) return;
    const map = {loop: 'on', loop_goal: 'goal', loop_min: 'min'};
    const done = this._settings(patch);
    const was = S.snap, lp = {...((was || {}).loop || {})};
    Object.keys(patch).forEach(k => { if (map[k]) lp[map[k]] = patch[k]; });
    if (patch.loop_answer === 'stop') lp.on = false;
    if (patch.loop_answer === 'keep') { lp.done = false; lp.state = 'waiting'; }
    const mine = was ? {...was, loop: lp} : null;
    if (mine) S.snap = mine;
    if (S.menuRedraw) S.menuRedraw();
    if (S.modelPopDraw) S.modelPopDraw();
    // switched on without a goal: the cursor goes to the goal field (again after the answer, which redraws the rows)
    const focusGoal = () => {
      const box = S.menu || S.pop;
      const ta = box && box.querySelector('[data-loop-goal]');
      if (ta && !ta.value && document.activeElement !== ta) { try { ta.focus(); } catch (_) {} }
    };
    if (patch.loop === true && !lp.goal) setTimeout(focusGoal, 0);
    this._cmdUse(id);
    await done;
    if (S && !S.dead) {
      if (mine && S.snap === mine) S.snap = was;               // refused or unanswered: the old value stands (a good answer replaced it)
      if (S.menuRedraw) S.menuRedraw();
      if (S.modelPopDraw) S.modelPopDraw();
      if (patch.loop === true && !lp.goal) focusGoal();
    }
  },

  /* the wake check's own number: 1 to 1440 minutes (panes/agentloop.py clamp_min), set on Enter or when it loses focus */
  _loopMinBox(now) {
    const box = WB.el('input', {type: 'number', class: 'agent-loop-min', min: '1', max: '1440', step: '1', value: String(now),
      'aria-label': 'Wake check every how many minutes', title: 'Any whole number of minutes, 1 to 1440', 'data-loop-min-box': ''});
    const apply = () => {
      const m = Number(box.value);
      if (m === now) return;
      if (!Number.isInteger(m) || m < 1 || m > 1440) { WB.toast('Whole minutes, 1 to 1440'); box.value = String(now); return; }
      this._loopSet({loop_min: m}, 'loop_every');
    };
    box.addEventListener('click', e => e.stopPropagation());
    box.addEventListener('keydown', e => {
      e.stopPropagation();                                      // not the menu's keys, not the composer's
      if (e.key === 'Enter') { e.preventDefault(); apply(); box.blur(); }
      else if (e.key === 'Escape') { e.preventDefault(); box.value = String(now); box.blur(); }
    });
    box.addEventListener('change', apply);
    return box;
  },

  /* the goal's row: a multi-line field, saved as you type (after a pause), on blur and with Ctrl/Cmd+Enter */
  _loopField(it, d2) {
    const S = this._s, el = WB.el;
    const saved = () => (d2().loop || {}).goal || '';
    const ta = el('textarea', {class: 'agent-loop-goal', rows: '3', maxlength: '4000', spellcheck: 'false',
      placeholder: 'Goal: what should this agent keep working toward?', 'aria-label': 'Loop goal', 'data-loop-goal': ''});
    ta.value = saved();
    let timer = null;
    const save = () => {
      clearTimeout(timer); timer = null;
      const v = ta.value.trim();
      if (v !== saved().trim()) this._loopSet({loop_goal: v}, 'loop_goal');
    };
    ta.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(save, 900); });
    ta.addEventListener('blur', save);
    ta.addEventListener('keydown', e => {
      e.stopPropagation();                                      // not the menu's keys, not the composer's
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save(); ta.blur(); }
      else if (e.key === 'Escape') { e.preventDefault(); save(); this._closeMenu(); }
    });
    it.sync = () => { if (document.activeElement !== ta && ta.value !== saved()) ta.value = saved(); };
    return el('div', {class: 'agent-menu-item agent-loop-field ctl', 'data-cmd': it.id, title: it.title}, ta);
  },

  /* Binary Delegation per front-facing pane (panes/delegation.py, panes/homepane.py). */
  DELEG_TIP: 'Delegation ON: this pane stays responsive and delegates work 1-hop to workers (with the scripted verification/review loop). ' +
    'Delegation OFF: direct chat — does the work itself and refuses spawning workers.',

  /* The permission-mode popover (the model's moved into the "/" menu, 2026-10-10: one button). */
  _popMenu(kind, keep) {
    const S = this._s, el = WB.el, I = this.ICON;
    if (!S || S.dead) return;
    if (S.pop && S.popKind === kind && !keep) { this._closePop(); return; }   // toggle
    this._closePop();
    this._closeMenu();
    const d = S.snap || S.last || {};
    const pick = patch => { this._cmdUse('mode'); this._settings(patch); this._closePop(); };
    const pop = el('div', {class: 'agent-pop card right'});
    pop.append(el('div', {class: 'agent-pop-head'}, el('span', {}, 'Modes'),
      el('span', {class: 'agent-pop-kbd phone-hide'}, el('kbd', {}, '⇧'), ' + ', el('kbd', {}, 'tab'), ' to switch')));
    const modes = this.MODE_ORDER.filter(m => (S.modes || this.MODE_ORDER).includes(m));
    modes.forEach(m => {
      const meta = {...(this.MODE_META[m] || {t: m, d: '', i: 'bolt'})};
      if (d.provider === 'local') meta.d = this._localModeDescription(m, d);
      const on = m === d.mode;
      pop.append(el('div', {class: 'agent-pop-row' + (on ? ' sel' : ''), role: 'option',
        'aria-selected': String(on), 'data-mode': m,
        onclick: () => pick({mode: m})},
        el('span', {class: 'agent-pop-ico', html: I[meta.i]}),
        el('div', {class: 'agent-pop-txt'},
          el('div', {class: 'agent-pop-t'}, meta.t),
          el('div', {class: 'agent-pop-d'}, meta.d)),
        on ? el('span', {class: 'agent-pop-chk', html: I.check}) : null));
    });
    pop.append(el('div', {class: 'agent-pop-sep'}), this._effRow(d));
    S.pop = pop; S.popKind = kind;
    this._bindPopOff(pop, S.modePill);
    S.dock.firstChild.append(pop);
    window.WBphone?.fitMenu?.(pop);
  },

  /* ── Wave 4B Favorites-First Model Pill Popover ───────────────────────
     Default view shows ONLY the owner's Starred / Favorite models (persisted in
     localStorage `wb.agent.favModels`, synced across tabs via `storage`).
     1-click `All models` reveals ALL available models across all 4 providers
     (Google, Anthropic, OpenAI, Local) with inline ★/☆ toggling that never
     closes the popover, plus a compact segmented Effort bar (Low | Med | High). */
  FAV_KEY: 'wb.agent.favModels',
  FAV_EDITED_KEY: 'wb.agent.favModelsEdited',
  PROVIDER_NAME: {google: 'Google', anthropic: 'Anthropic', openai: 'OpenAI', local: 'Local'},
  PROVIDER_ORDER: ['google', 'anthropic', 'openai', 'local'],

  _allPickerModels(d) {
    const S = this._s, started = this._started(d);
    const mine = ((S.models && S.models.length) ? this._thisChat(d)
      : (S.fallback || []).map(m => ({value: m, displayName: m, description: ''}))).filter(m => m.value !== 'default');
    const away = started ? this._handoffModels(d) : [];
    const seen = new Set(), out = [];
    const push = (m, isAway) => {
      if (!m || !m.value || seen.has(m.value)) return;
      seen.add(m.value);
      const prov = m.folded || this._harness(m.value) ? 'local' : this._provOf(m);
      out.push({...m, provider: prov, _away: !!isAway});
    };
    mine.forEach(m => push(m, false));
    away.forEach(m => push(m, true));
    return out;
  },

  _defaultFavs(models) {
    const pick = fn => (models.find(m => !m.older && fn(m)) || models.find(fn) || {}).value;
    const vals = [
      pick(m => m.value === 'google:gemini-4-neon' || /gemini-4-neon/i.test(m.value)),
      pick(m => m.provider === 'anthropic' && (/^opus$|\bopus\b/i.test(m.value) || /opus/i.test(m.displayName || ''))),
      pick(m => m.provider === 'anthropic' && (/^sonnet$|\bsonnet\b/i.test(m.value) || /sonnet/i.test(m.displayName || ''))),
      pick(m => m.provider === 'openai' && (/gpt-6-luna|luna/i.test(m.value) || /luna/i.test(m.displayName || ''))),
    ].filter(Boolean);
    return vals.length ? vals : models.slice(0, 4).map(m => m.value);
  },

  _loadFavs(models) {
    try {
      const edited = localStorage.getItem(this.FAV_EDITED_KEY) === '1';
      const raw = localStorage.getItem(this.FAV_KEY);
      if (edited && raw !== null) {
        const arr = JSON.parse(raw);
        if (Array.isArray(arr)) return new Set(arr.map(String));
      }
    } catch (_) {}
    // Never persist auto-defaults before the user stars/unstars: handoff models load async
    // and freezing the initial single-provider list hides Anthropic/OpenAI favorites.
    return new Set(this._defaultFavs(models || []));
  },

  _saveFavs(set) {
    try {
      localStorage.setItem(this.FAV_KEY, JSON.stringify([...set]));
      localStorage.setItem(this.FAV_EDITED_KEY, '1');
    } catch (_) {}
  },

  _toggleFav(val, models) {
    const favs = this._loadFavs(models);
    if (favs.has(val)) favs.delete(val); else favs.add(val);
    this._saveFavs(favs);
    return favs;
  },

  _modelPop(showAll) {
    const S = this._s, el = WB.el;
    if (!S || S.dead) return;
    if (S.pop && S.popKind === 'model' && showAll === undefined) { this._closePop(); return; }
    const wantView = showAll === 'more' ? 'more' : (showAll ? 'all' : 'favs');
    this._closePop();
    this._closeMenu();
    const d = S.snap || S.last || {};
    if (this._started(d)) this._handoffFetch().then(() => {
      if (S.pop && S.popKind === 'model' && S.modelPopDraw) S.modelPopDraw();
    });
    const pop = el('div', {class: 'agent-pop card mp-pop', role: 'dialog', 'aria-label': 'Chat settings'});
    S.pop = pop; S.popKind = 'model'; S.modelPopView = wantView; S.modelPopUsage = false;

    const draw = () => {
      if (S.pop !== pop || S.dead) return;
      if (S.modelPopView === 'more' && pop.contains(document.activeElement) && /^(TEXTAREA|INPUT)$/.test(document.activeElement.tagName)) {
        pop.__pendingDraw = true;
        return;
      }
      pop.__pendingDraw = false;
      const curD = S.snap || S.last || {};
      const models = this._allPickerModels(curD);
      const favs = this._loadFavs(models);
      const curVal = this._activeModelValue(curD);
      const curHarness = this._harness(curD.model);
      const hasExact = models.some(m => m.value === curVal);
      const isCur = m => m.folded ? !!curHarness
        : (m.value === curVal || (!hasExact && !!curD.model && m.value === curD.model));

      const pickModel = m => {
        if (m._away) { this._closePop(); this._handoffAsk(m); return; }
        this._closePop();
        if (m.folded) {
          const h = this._harness(m.value);
          if (h) this._harnessPick(h, curD);
          return;
        }
        this._settings({model: m.value});
      };

      const row = (m, showBadge) => {
        const on = isCur(m), starred = favs.has(m.value);
        const prov = m.provider || this._provOf(m);
        return el('div', {
          class: 'mp-row' + (on ? ' on' : ''),
          role: 'option', 'aria-selected': String(on),
          'data-model': m.value, 'data-provider': prov,
          onclick: () => pickModel(m),
        },
          el('span', {class: 'mp-chk', 'aria-hidden': 'true'}, on ? '✓' : ''),
          el('span', {class: 'mp-name'}, this._modelName(m)),
          m._away ? el('span', {class: 'mp-new'}, 'new chat') : null,
          showBadge ? el('span', {class: 'mp-prov prov-' + prov}, this.PROVIDER_NAME[prov] || prov) : null,
          el('button', {
            type: 'button',
            class: 'mp-star' + (starred ? ' on' : ''),
            'aria-pressed': String(starred),
            'aria-label': starred ? 'Remove from favorites' : 'Add to favorites',
            title: starred ? 'Unstar favorite' : 'Star as favorite',
            onclick: e => {
              e.stopPropagation();
              this._toggleFav(m.value, models);
              draw();
            },
          }, starred ? '★' : '☆'));
      };

      const swBtn = (id, label, iconHtml, on, disabled, title, onClick) => el('button', {
        type: 'button',
        class: 'mp-sw' + (on ? ' on' : '') + (disabled ? ' dis' : ''),
        role: 'switch', 'aria-checked': String(!!on),
        'data-mp-sw': id, disabled: !!disabled, title: title || label,
        onclick: e => { e.stopPropagation(); if (!disabled) onClick(); },
      },
        el('span', {class: 'mp-sw-l'}, this.ICO_NODE('mp-sw-ico', iconHtml), el('span', {}, label)),
        el('span', {class: 'mp-sw-pill', 'aria-hidden': 'true'}));

      if (S.modelPopView === 'more') {
        this._drawMoreView(pop, curD, swBtn, draw);
        window.WBphone?.fitMenu?.(pop);
        return;
      }

      const listNodes = [];
      if (S.modelPopView !== 'all') {
        const favRows = models.filter(m => favs.has(m.value) || isCur(m));
        if (favRows.length) {
          favRows.forEach(m => listNodes.push(row(m, true)));
        } else {
          listNodes.push(el('div', {class: 'mp-empty'}, 'No starred models yet — click All models to star favorites.'));
        }
      } else {
        this.PROVIDER_ORDER.forEach(p => {
          const grp = models.filter(m => (m.provider || this._provOf(m)) === p);
          if (!grp.length) return;
          listNodes.push(el('div', {class: 'mp-sec', 'data-group': p}, this.PROVIDER_NAME[p] || p));
          grp.forEach(m => listNodes.push(row(m, false)));
        });
      }

      // Compact segmented Effort bar (real supported stops; never pushes xhigh on Neon)
      const mi = (S.models || []).find(m => m.value === curVal) || models.find(m => m.value === curVal);
      const effDis = !!(curHarness || curD.provider === 'local' || (mi && mi.supportsEffort === false));
      const curEff = (curD.effort || curD.effort_default || 'high').toLowerCase();
      const levels = (mi && Array.isArray(mi.supportedEffortLevels) && mi.supportedEffortLevels.length)
        ? mi.supportedEffortLevels : (S.efforts || ['low', 'medium', 'high']);
      const effStops = [['low', 'Low'], ['medium', 'Med'], ['high', 'High']];
      if (levels.includes('max')) effStops.push(['max', 'Max']);
      else if (levels.includes('xhigh') && !/gemini-4-neon/i.test(curVal)) effStops.push(['xhigh', 'XHigh']);
      const effBar = el('div', {class: 'mp-eff' + (effDis ? ' dis' : '')},
        el('span', {class: 'mp-eff-l'}, 'Effort'),
        el('div', {class: 'mp-segs', role: 'radiogroup', 'aria-label': 'Effort'},
          ...effStops.map(([v, lbl]) => el('button', {
            type: 'button',
            class: 'mp-seg' + (!effDis && curEff === v ? ' on' : ''),
            role: 'radio', 'aria-checked': String(!effDis && curEff === v),
            'data-effort': v, disabled: effDis,
            onclick: e => {
              e.stopPropagation();
              if (!effDis) this._cmdInline('effort', {effort: v});
            },
          }, lbl))));

      // Core chat switches right up front in the settings pill (Delegation, Focus, Thinking)
      const noThink = (curD.capabilities || {}).thinkingToggle === false;
      const thinkOn = noThink ? true : curD.thinking !== false;

      const swNodes = [];
      if (curD.orchestrates) {
        swNodes.push(swBtn('delegation', 'Delegation', this.CMD_ICON.delegation, !!curD.delegation, false,
          this.DELEG_TIP, () => this._cmdInline('delegation', {delegation: !curD.delegation})));
      }
      swNodes.push(swBtn('focus', 'Focus', this.CMD_ICON.focus, !S.showTools, false,
        'Focus mode: hides tool calls so the transcript shows only the conversation', () => {
          this._showTools(!S.showTools);
          draw();
        }));
      swNodes.push(swBtn('thinking', 'Thinking', this.CMD_ICON.thinking, thinkOn, noThink,
        noThink ? ((curD.capabilities || {}).thinkingWhy || 'This model always keeps thinking on')
          : (thinkOn ? 'Thinking ON — click to answer faster without reasoning' : 'Thinking OFF — click to reason before answering'),
        () => this._cmdInline('thinking', {thinking: curD.thinking === false})));
      const swBar = el('div', {class: 'mp-sws'}, ...swNodes);

      const isAll = S.modelPopView === 'all';
      const head = el('div', {class: 'mp-head'},
        el('span', {class: 'mp-title'}, isAll ? 'All models' : 'Favorites'),
        el('span', {class: 'mp-cnt'}, isAll ? `${models.length}` : `${favs.size} ★`));

      const foot = el('div', {class: 'mp-foot'},
        el('button', {
          type: 'button', class: 'mp-toggle', 'data-mp-toggle': isAll ? 'favs' : 'all',
          onclick: e => { e.stopPropagation(); S.modelPopView = isAll ? 'favs' : 'all'; draw(); },
        }, isAll ? '‹ Favorites' : `All models (${models.length}) ›`),
        el('button', {
          type: 'button', class: 'mp-cmd', 'data-mp-more': '', title: 'More chat settings',
          onclick: e => { e.stopPropagation(); S.modelPopView = 'more'; this._sttFetch(); draw(); },
        }, 'More ›'));

      pop.replaceChildren(head, el('div', {class: 'mp-list'}, ...listNodes), effBar, swBar, foot);
      window.WBphone?.fitMenu?.(pop);
    };

    S.modelPopDraw = draw;
    const onStorage = e => { if (e.key === this.FAV_KEY && S.pop === pop) draw(); };
    window.addEventListener('storage', onStorage);
    S.popClean = () => window.removeEventListener('storage', onStorage);
    this._bindPopOff(pop, S.modelPill);
    S.dock.firstChild.append(pop);
    draw();
  },

  _drawMoreView(pop, d, swBtn, draw) {
    const S = this._s, el = WB.el, C = this.CMD_ICON;
    const claude = d.provider === 'anthropic';
    const close = fn => () => { this._closePop(); fn(); };
    const ctxTxt = this._usageSummary(d) || '0% ctx';
    const head = el('div', {class: 'mp-head'},
      el('button', {type: 'button', class: 'mp-back', onclick: e => { e.stopPropagation(); S.modelPopView = 'favs'; draw(); }}, '‹ Back'),
      el('span', {class: 'mp-title'}, 'Chat settings'),
      el('button', {type: 'button', class: 'mp-ctxchip' + (S.modelPopUsage ? ' on' : ''), title: 'Toggle context & usage details',
        onclick: e => { e.stopPropagation(); S.modelPopUsage = !S.modelPopUsage; draw(); }}, ctxTxt));

    const body = el('div', {class: 'mp-more'});
    if (S.modelPopUsage) {
      const t = d.tok || {};
      const cost = d.cost == null ? '—' : WB.eurText(d.cost, claude ? null : 'other');
      body.append(el('div', {class: 'mp-stats'},
        el('span', {}, `${WB.fmt.n(d.ctx_used)} / ${WB.fmt.n(d.ctx_window)} ctx`),
        el('span', {}, `${d.turns || 0} turns · ${WB.fmt.dur((d.dur_ms || 0) / 1000)}`),
        el('span', {}, `${WB.fmt.n(t.tok_in)} in / ${WB.fmt.n(t.tok_out)} out · ${cost}`)));
    }

    // 1. Permission mode segmented control
    const modes = this.MODE_ORDER.filter(m => (S.modes || this.MODE_ORDER).includes(m));
    const mLbl = {acceptEdits: 'Edit', plan: 'Plan', bypassPermissions: 'Bypass'};
    body.append(el('div', {class: 'mp-kv'},
      el('span', {class: 'mp-eff-l'}, 'Mode'),
      el('div', {class: 'mp-segs', role: 'radiogroup', 'aria-label': 'Permission mode'},
        ...modes.map(m => el('button', {
          type: 'button', class: 'mp-seg' + (m === d.mode ? ' on' : ''),
          role: 'radio', 'aria-checked': String(m === d.mode), 'data-mode': m,
          title: (this.MODE_META[m] || {}).d || m,
          onclick: e => { e.stopPropagation(); this._cmdInline('mode', {mode: m}); },
        }, mLbl[m] || m)))));

    // 2. Auto-compact inline slider (only when supported)
    if (d.compact && d.compact.supported) {
      const valEl = el('span', {class: 'mp-acval'}, this._acHint(d));
      body.append(el('div', {class: 'mp-kv mp-acrow', title: this._acTitle(d)},
        el('span', {class: 'mp-eff-l'}, 'Compact ', valEl),
        this._compactTrack(d, valEl)));
    }

    // 3. Rare toggles (2-col clean grid, zero duplication of main view)
    const lp = d.loop || {on: false, goal: '', min: 5, state: 'off'};
    const quietN = this._quietCount();
    const toggles = [
      swBtn('loop', 'Loop', C.loop, !!lp.on, !!d.ghost, this.LOOP_TIP, () => this._loopSet({loop: !lp.on}, 'loop')),
      swBtn('continue_at', 'Auto-resume', C.continue_at, !!d.resume_at, !d.resume_at && !d.limit && !d.resume_watch_supported,
        'Send "continue" automatically after a usage reset or limit', () => this._toggleLimitContinue(!d.resume_at)),
      swBtn('ghost', 'Ghost mode', this.ICON.ghost, !!d.ghost, false,
        'Incognito chat — not saved and invisible to other agents', close(() => this._ghostMode(!d.ghost))),
    ];
    if ((d.capabilities || {}).prune !== false) {
      toggles.push(swBtn('remove_msgs', 'Remove msgs', C.remove_msgs, !!S.removeMode, false,
        'Show × on messages to prune them from context', close(() => this._removeMode(!S.removeMode))));
    }
    if (quietN || S.showQuiet) {
      toggles.push(swBtn('quietwakes', `Quiet wakes (${quietN})`, C.focus, !!S.showQuiet, false,
        'Show hidden automatic background wakes', () => { this._showQuiet(!S.showQuiet); draw(); }));
    }
    if (claude) {
      toggles.push(swBtn('artifacts', 'Artifacts', C.artifacts, !!d.artifacts, false,
        'Claude artifact pages (~18k extra tokens/turn while on)', () => this._cmdInline('artifacts', {artifacts: !d.artifacts})));
    }
    body.append(el('div', {class: 'mp-swgrid'}, ...toggles));

    // Inline Loop goal + interval when Loop is ON
    if (lp.on) {
      const lnow = lp.min || 5, lmins = [1, 5, 15, 30];
      const ta = el('textarea', {class: 'mp-loopgoal', rows: '2', maxlength: '4000', spellcheck: 'false',
        placeholder: 'Loop goal: what should it keep working toward?', 'data-loop-goal': ''});
      ta.value = lp.goal || '';
      const saveGoal = () => { const v = ta.value.trim(); if (v !== (lp.goal || '').trim()) this._loopSet({loop_goal: v}, 'loop_goal'); };
      ta.addEventListener('click', e => e.stopPropagation());
      ta.addEventListener('blur', () => { saveGoal(); if (pop.__pendingDraw) setTimeout(draw, 0); });
      ta.addEventListener('keydown', e => { e.stopPropagation(); if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); saveGoal(); ta.blur(); } });
      body.append(el('div', {class: 'mp-loopbox'},
        ta,
        el('div', {class: 'mp-kv'},
          el('span', {class: 'mp-eff-l'}, 'Every (min)'),
          el('div', {class: 'mp-segs'},
            ...lmins.map(m => el('button', {type: 'button', class: 'mp-seg' + (m === lnow ? ' on' : ''),
              onclick: e => { e.stopPropagation(); this._loopSet({loop_min: m}, 'loop_every'); }}, String(m))),
            this._loopMinBox(lnow)))));
    }

    // 4. Session actions strip (one clean row of pill buttons)
    const chip = (lbl, fn, opts = {}) => el('button', {
      type: 'button', class: 'mp-act' + (opts.cls ? ' ' + opts.cls : ''), disabled: !!opts.dis, title: opts.title || lbl,
      onclick: e => { e.stopPropagation(); if (!opts.dis) fn(); },
    }, lbl);
    const acts = [
      chip('Fork', close(() => this._resume(d.session_id, true, d.provider)), {dis: !d.session_id || d.running || d.starting, title: 'Branch conversation from here'}),
      chip('Clear', close(() => this._new()), {title: 'Start a fresh session'}),
      chip('Rename', close(() => { const n = prompt('Session name', d.name || ''); if (n !== null) this._settings({name: n}); })),
      chip('Resume', close(() => this._picker()), {title: 'Resume a saved conversation'}),
    ];
    if (S.popOutSelf && !S.wrap.closest('.phone-shell')) acts.push(chip('Pop out', close(() => S.popOutSelf())));
    if (!d.ghost && !(window.WB && WB.guest && (WB.guest.restricted || WB.guest.peer))) {
      const tag = d.project_tag || (d.project && d.project !== 'workspace' ? d.project : '');
      acts.push(chip(tag ? `Tag: ${tag}` : 'Project tag', () => { this._closePop(); this._cmdMenu('project_tag'); }));
    }
    if (claude && !d.ghost) {
      acts.push(chip(d.where === 'laptop' ? 'New on the server' : 'New on laptop',
        close(() => this._new(d.provider, d.where === 'laptop' ? 'server' : 'laptop'))));
    }
    body.append(el('div', {class: 'mp-sec'}, 'Session'), el('div', {class: 'mp-acts'}, ...acts));

    // 5. Voice & dictation
    const vu = window.WBvoice && WBvoice.ui(S.wrap), v = S.stt;
    const dl = this._dictLang();
    body.append(el('div', {class: 'mp-sec'}, 'Voice & Dictation'));
    if (vu) {
      body.append(el('div', {class: 'mp-swgrid'},
        swBtn('voice_read', 'Read aloud', C.sound, !!vu.auto, !vu.can, 'Speak finished replies aloud', () => { vu.toggleAuto(); draw(); }),
        swBtn('voice_loop', 'Hands-free', C.loop, !!vu.loop, !vu.can, 'Listen, send, read reply, repeat', close(() => vu.toggleLoop()))));
    }
    body.append(el('div', {class: 'mp-kv'},
      el('span', {class: 'mp-eff-l'}, 'Dictation'),
      el('div', {class: 'mp-segs', role: 'radiogroup', 'aria-label': 'Dictation language'},
        ...this._DICT_LANGS.map(([code, lbl]) => el('button', {
          type: 'button', class: 'mp-seg' + (dl.code === code ? ' on' : ''),
          role: 'radio', 'aria-checked': String(dl.code === code), title: lbl,
          onclick: e => {
            e.stopPropagation();
            try { localStorage.setItem('wb.ptt.lang', code); } catch (_) {}
            if (code !== 'en') WB.post('/api/stt/warm', {lang: code}).catch(() => {});
            draw();
          },
        }, code === 'en' ? 'EN' : code === 'hr' ? 'HR' : 'Auto'))),
      chip(v && v.running ? 'Whisper ✓' : (v && v.loading ? 'Loading…' : 'Load Whisper'),
        () => this._sttWarm(), {dis: !v || v.running || v.loading, title: this._sttTitle(v)})));

    // 6. Claude-only advanced params (compact pills, only on Anthropic)
    if (claude) {
      const list = a => (a || []).join(', ');
      const ask = (q, k, cur, ph) => close(() => {
        const x = prompt(q + (ph ? ' (' + ph + ')' : ''), cur || '');
        if (x !== null) this._settings({[k]: x});
      });
      body.append(el('div', {class: 'mp-sec'}, 'Claude permissions'),
        el('div', {class: 'mp-acts'},
          chip(d.budget ? `Cap $${d.budget}` : 'Spend cap', ask('Spend cap in USD (empty = none)', 'budget', d.budget || '')),
          chip('Allowed tools', ask('Allowed tools (comma-separated)', 'allowed', list(d.allowed), 'empty = default')),
          chip('Disallowed', ask('Disallowed tools (comma-separated)', 'disallowed', list(d.disallowed))),
          chip('Extra dirs', ask('Extra directories (comma-separated)', 'add_dirs', list(d.add_dirs)))));
    }

    const foot = el('div', {class: 'mp-foot'},
      el('button', {type: 'button', class: 'mp-toggle', onclick: e => { e.stopPropagation(); S.modelPopView = 'favs'; draw(); }}, '‹ Models'),
      el('button', {type: 'button', class: 'mp-cmd mp-danger', onclick: e => { e.stopPropagation(); this._closePop(); this._close(); }}, 'End chat'));
    pop.replaceChildren(head, body, foot);
  },

  _provName(m) {
    const h = this._harness(m.value);
    return h ? h.label : this.PROVIDER_NAME[m.provider || this._provOf(m)] || 'Claude';
  },

  _harness(model) {
    return (this._s.harnesses || []).find(h => h.model === model) || null;
  },

  _harnessDefault(d) {
    if (this._harness(d.model)) return d.model;
    const hs = (this._s.harnesses || []).filter(h => h.available !== false);
    let id = '';
    try { id = localStorage.getItem('wb.agent.harness') || ''; } catch (_) {}
    const h = hs.find(h => h.id === id) || hs.find(h => h.id === 'opencode') || hs[0];
    return h ? h.model : '';
  },

  _foldHarness(ms, d) {
    const out = [];
    let done = false;
    for (const m of ms) {
      if (!this._harness(m.value)) { out.push(m); continue; }
      if (done) continue;
      done = true;
      const v = this._harnessDefault(d);
      const row = ms.find(x => x.value === v) || m;
      out.push(Object.assign({}, row, {displayName: 'Qwen 27B local', description: '', folded: true, provider: 'local'}));
    }
    return out;
  },

  _thisChat(d) {
    const mine = this._harness(d.model), started = this._started(d);
    return this._foldHarness(this._modelList(d).filter(m => this._modelAllowed(m, d)
      && (!started || (mine ? !!this._harness(m.value) : !this._harness(m.value)))), d);
  },

  _harnessPick(h, d) {
    if (!h || h.available === false) return;
    try { localStorage.setItem('wb.agent.harness', h.id); } catch (_) {}
    if (h.model === d.model) return;
    if (this._started(d)) return this._handoffAsk({value: h.model, provider: h.provider, displayName: h.label});
    this._settings({model: h.model});
  },

  /* the names only (2026-09-01): "Fable 5.1", "Sonnet 5" — no blurbs */
  _modelName(m) {
    const seg = String(m.description || '').split(' · ')[0].split(' with ')[0].trim();
    return !m.retired && seg && seg.length <= 24 ? seg : (m.displayName || m.value);
  },

  /* ── a provider switch is a new chat ─────────────────────────────────
     A started chat stays on its provider: Codex cannot continue a Claude
     transcript. Its picker still lists the other providers' models, as
     "new chat" ("show me all convos and then i open the
     convo and i can pick a model"). Picking one says so in one line; its one
     button opens a new chat on that model, its composer holding a pointer to
     this one (panes/_agent/handoff.py), unsent. */
  _handoffModels(d) {
    const S = this._s, own = d.provider || 'anthropic';
    if (!this._started(d) || !S.handoff) return [];
    // a harness chat switches harness on its Harness row; any other chat gets one folded local row
    const mine = this._harness(d.model);
    return this._foldHarness((S.handoff.models || []).filter(m => this._harness(m.value) ? !mine
      : mine || this._provOf(m) !== own), d);
  },

  async _handoffFetch() {
    const S = this._s;
    if (Date.now() - (S.handoffAt || 0) < 3000) return;      // the / menu asks on every keystroke
    S.handoffAt = Date.now();
    const h = await WB.get('/api/agent/handoff', {key: S.key}).catch(() => null);
    if (S.dead || !h || h.error) return;
    const had = (S.handoff && S.handoff.models || []).map(m => m.value).join();
    S.handoff = h;
    if (S.menu && S.menuRedraw && had !== (h.models || []).map(m => m.value).join()) S.menuRedraw();   // the list gains its new-chat rows
  },

  /* another provider's model on a started chat: a confirmation in the menu, then a new chat that starts from this one */
  _handoffAsk(m) {
    this._s.handoffAsk = m;
    this._cmdMenu('handoff');
  },

  async _handoffGo(m) {
    const S = this._s;
    if (S.handoffBusy) return;                // one tap, one chat
    S.handoffBusy = true;
    try { await this._handoffGo1(m); } finally { S.handoffBusy = false; }
  },

  async _handoffGo1(m) {
    const S = this._s;
    // fresh: the Gist lines are whatever this chat ends on now
    const h = await WB.get('/api/agent/handoff', {key: S.key}).catch(() => null);
    if (S.dead) return;
    if (!h || h.error) { WB.toast('handoff: ' + ((h && h.error) || 'no answer')); this._closeMenu(); return; }
    // A key the server has never seen is an empty chat, so its provider can still change.
    const key = 'wb-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    const r = await this._post('/api/agent/settings', {key, model: m.value});
    if (S.dead) return;
    this._closeMenu();
    if (!r || r.error) return;                // _post said why
    try { localStorage.setItem('wb-agent-draft:' + key, h.text); } catch (_) {}
    this._openChat(key);
  },

  /* A new pane on `key`: a new card on the phone, a new cell on the desktop.
     Both go through the pane's adoption (lifecycle.js mount). */
  _openChat(key) {
    if (window.WBphone && document.documentElement.classList.contains('phone-shell'))
      return window.WBphone.newChat(WB.project, key);
    try {
      localStorage.setItem('wb-agent-adopt', JSON.stringify({session: key, project: WB.project,
        ...(WB.solo ? {} : {targetSlot: WB.windowSlot}), at: Date.now()}));
    } catch (_) {}
    if (!WB.addCell('agent')) try { localStorage.removeItem('wb-agent-adopt'); } catch (_) {}
  },
};
