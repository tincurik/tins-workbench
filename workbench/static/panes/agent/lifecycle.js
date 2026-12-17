const agentLifecycle = {
  full: true,

  /* 14px line icons, currentColor, so they inherit the token they sit on. */
  ICON: {
    history: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"><path d="M2.5 8a5.5 5.5 0 1 0 1.7-4"/><path d="M2 2.5V6h3.5"/><path d="M8 5.2V8l2 1.4"/></svg>',
    bell: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M4 11V7a4 4 0 0 1 8 0v4l1 1.5H3zM6.6 14.2a1.6 1.6 0 0 0 2.8 0"/></svg>',
    runs: '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 19V9M10 19V5M16 19v-7M22 19H2"/></svg>',
    plus: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M8 3.2v9.6M3.2 8h9.6"/></svg>',
    more: '<svg viewBox="0 0 16 16" width="14" height="14" fill="currentColor"><circle cx="3.2" cy="8" r="1.25"/><circle cx="8" cy="8" r="1.25"/><circle cx="12.8" cy="8" r="1.25"/></svg>',
    send: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M8 12.5V3.6M4.2 7.4 8 3.5l3.8 3.9"/></svg>',
    stop: '<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor"><rect x="4.5" y="4.5" width="7" height="7" rx="1.2"/></svg>',
    close: '<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M4.4 4.4l7.2 7.2M11.6 4.4l-7.2 7.2"/></svg>',
    // permission modes + effort (VS Code CC's menu icons, redrawn at 14px)
    hand: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M5.2 8.6V3.9a1 1 0 0 1 2 0V7M7.2 7V2.9a1 1 0 0 1 2 0V7M9.2 7V3.6a1 1 0 0 1 2 0v3.6M11.2 7.3V5.5a1 1 0 0 1 2 0v4.2c0 2.4-1.9 4.3-4.3 4.3H8.2c-1.3 0-2.4-.6-3.2-1.6L2.7 9.4a1 1 0 0 1 1.6-1.2l.9 1.1"/></svg>',
    code: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5M9.3 2.8 6.7 13.2"/></svg>',
    plan: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2.5" width="12" height="11" rx="1.5"/><path d="M5 6h6M5 8.5h6M5 11h3.5"/></svg>',
    bolt: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M9 1.8 3.5 9h4L7 14.2 12.5 7h-4z"/></svg>',
    bypass: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 12.5c3-7 6-7 11-4"/><path d="M11 6.5 13.8 8.3 12.9 11.3"/><path d="M2.5 3.5c3 2.5 5 4.5 6 7"/></svg>',
    mute: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6v4h2.5L9 13V3L5.5 6z"/><path d="M11 6.5l3 3M14 6.5l-3 3"/></svg>',
    sliders: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"><path d="M4 2.5v11M8 2.5v11M12 2.5v11"/><path d="M2.5 6h3M6.5 10h3M10.5 5h3"/></svg>',
    clock: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"><circle cx="8" cy="8" r="5.8"/><path d="M8 4.8V8l2.2 1.4"/></svg>',
    check: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 8.5 6.5 12 13 4.5"/></svg>',
    chev: '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3.5 10.5 8 6 12.5"/></svg>',
    laptop: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"><rect x="3" y="3.2" width="10" height="7" rx="1"/><path d="M1.5 12.6h13"/></svg>',
    // ghost mode (panes/ghost.py): a little sheet ghost, wavy hem, two eyes
    ghost: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"><path d="M3.3 13.6V7.2a4.7 4.7 0 0 1 9.4 0v6.4l-1.55-1.25-1.6 1.25L8 12.35 6.45 13.6 4.85 12.35z"/><circle cx="6.3" cy="7.3" r=".95" fill="currentColor" stroke="none"/><circle cx="9.7" cy="7.3" r=".95" fill="currentColor" stroke="none"/></svg>',
  },

  /* VS Code CC's permission modes, in its order and with its words. The keys
     are the CLI's --permission-mode values; dontAsk is the CLI's extra. */
  MODE_META: {
    manual: {t: 'Manual', s: 'Manual', i: 'hand',
      d: 'Claude will ask for approval before making each edit'},
    acceptEdits: {t: 'Edit automatically', s: 'Edit auto', i: 'code',
      d: 'Claude will edit your selected text or the whole file'},
    plan: {t: 'Plan', s: 'Plan', i: 'plan',
      d: 'Claude will explore the code and present a plan before editing'},
    auto: {t: 'Auto', s: 'Auto', i: 'bolt',
      d: 'Claude will approve actions that pass a safety check and pause for anything risky'},
    bypassPermissions: {t: 'Bypass permissions', s: 'Bypass', i: 'bypass',
      d: 'Claude will not ask for approval before running potentially dangerous commands'},
    dontAsk: {t: "Don't ask", s: "Don't ask", i: 'mute',
      d: 'Claude will skip anything that would need approval instead of asking'},
  },

  MODE_ORDER: ['manual', 'acceptEdits', 'plan', 'auto', 'bypassPermissions', 'dontAsk'],

  async mount(root, ctx) {
    const el = WB.el, I = this.ICON;
    const cell = (ctx && typeof ctx.cell === 'number') ? ctx.cell : 0;
    // One session per (window, project, cell), remembered — so a reload
    // reattaches to the same conversation, two cells showing this pane are two
    // sessions, and so is the same cell index in another WINDOW. The window
    // slot is the shell's (WB.agentKey): localStorage is per origin, so
    // without it a second window's cell 0 was this window's cell 0 and the two
    // panes were one conversation with two mouths (user, 2026-09-09).
    // The fallback is for one case only: a window still running the shell it
    // loaded before this change, fetching this pane's source fresh. It keeps
    // the old name until that window reloads, instead of throwing on mount.
    const kk = WB.agentKey ? WB.agentKey(WB.project, (ctx && ctx.cellKey) || cell)
                           : 'wb-agent-key:' + WB.project + ':' + cell;
    let key = null;
    // A popped-out Agent carries its binding in its scoped solo URL as well
    // as the one-shot handoff. The URL survives the popup's own refresh;
    // without it that refresh could turn the copied conversation empty.
    try {
      const qi = location.hash.indexOf('?');
      const q = new URLSearchParams(qi < 0 ? '' : location.hash.slice(qi + 1));
      if (q.get('solo') === '1' && q.get('agent') &&
          (!q.get('k') || q.get('k') === WB.windowKey)) key = q.get('agent');
    } catch (_) {}
    // Adoption. Ops > Agents parks a key here when you click a live session,
    // and so does popping an agent cell out into its own window: the cell then
    // shows THAT conversation instead of minting its own. This is how a phone
    // opens what the desktop is running — the session key is the only name a
    // conversation has that both browsers can say, since the map above lives in
    // localStorage and localStorage is per origin. It EXPIRES: a key parked for
    // a window that never opened must not be picked up minutes later by an
    // unrelated cell that was meant to be fresh.
    try {
      const raw = localStorage.getItem('wb-agent-adopt');
      if (raw) {
        let want = null;
        try { want = JSON.parse(raw); } catch (_) {}
        const fresh = want && want.session && Date.now() - Number(want.at || 0) < 20000;
        const forProject = fresh && want.project === WB.project;
        const forWindow = !want.targetWindowKey || want.targetWindowKey === WB.windowKey;
        const forSlot = !want.targetSlot || want.targetSlot === WB.windowSlot;
        // A handoff belongs to one destination. In particular, refreshing an
        // unrelated project must not steal an AutoHaplo session that is waiting
        // for its own pane/window to mount.
        if (forProject && forWindow && forSlot) {
          key = want.session;
          localStorage.removeItem('wb-agent-adopt');
        } else if (!fresh) localStorage.removeItem('wb-agent-adopt');
        // Remove the pre-scoped handoff metadata left by older builds. Legacy
        // values are deliberately not adopted: they are the source of the
        // cross-project refresh race fixed here.
        localStorage.removeItem('wb-agent-adopt-at');
      }
    } catch (_) {}
    if (!key) { try { key = localStorage.getItem(kk); } catch (_) {} }
    const minted = !key;                       // a new conversation: nothing on the server to wait for
    if (!key) key = 'wb-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    try { localStorage.setItem(kk, key); } catch (_) {}
    if (WB.cell && WB.cell.bindAgent) WB.cell.bindAgent(key);

    const S = this._s = {
      key, token: null, since: 0, running: false, timer: null, polling: false,
      dead: false, cli: null, tools: new Map(), perms: new Map(),
      lives: new Map(), models: [], nPerm: 0, views: 1, panel: null,
      units: new Map(), stage: new Set(), gen: null, rows: [],
      compacts: new Map(),                  // compact row -> its summary slot
      // push transport (SSE); the poll loop is the fallback, not the default
      stream: null, streamOn: false, pollOn: false, sFails: 0, pollGen: 0,
      liveTxt: new Map(), liveThink: new Map(),
      parses: 0, orphans: new Map(),        // streaming renderer bookkeeping
      bridgeOn: false,                      // following a reader pane
      boardOn: false,                       // following a Board pane
      surfaceSeq: 0, surfaceT: null, follow: null,
      viewer: WB.windowId + ':' + cell + ':' + Math.random().toString(36).slice(2, 6),
    };

    /* A pane just added draws in the click's own frame, the box ready for typing, and its state comes in behind it
       ("add a pane is taking 3 seconds too long"; test/probe_agent_add.py). It has no transcript to wait for,
       only the session's settings, drawn from the last new pane's until the answer lands. Whatever is written before
       that waits in _post (S.booting). The phone keeps its own flow, and so does a chat that exists: it has rows to show. */
    const early = minted && !document.documentElement.classList.contains('phone-shell') ? this._bootState() : null;
    let st = early;
    if (!early) {
      // this chat's last rows from the previous visit while its transcript loads (transcript.js _ghost)
      root.append(this._ghost(key) || el('div', {class: 'empty'}, el('span', {class: 'spin'})));
      st = await WB.get('/api/agent/state', {key, viewer: S.viewer, history: 0});
      if (S.dead) return;
      WB.clear(root);
      if (st.disabled) return this._disabled(root, st);
    }

    S.cli = this._cliOk(st);
    S.token = st.token; if (st.token) WB._agentToken = st.token;
    S.notYours = !!st.not_yours;                // a guest on a pane of the owner's (guest_policy.filter_response): its + and New chat open a pane of his own
    S.showTools = localStorage.getItem('wb.agent.tools') !== 'off';
    try { S.showQuiet = localStorage.getItem(this.SHOW_QUIET) === '1'; } catch (_) { S.showQuiet = false; }

    const wrap = el('div', {class: 'agentpane', style: {display: 'flex',
      flexDirection: 'column', height: '100%', minHeight: 0, padding: '4px 10px 0',
      gap: '4px', maxWidth: '1100px', margin: '0 auto', width: '100%'}});
    root.append(wrap);

    /* ── header: the session's name, and three quiet affordances ───────── */
    const iconBtn = (glyph, title, fn) => el('button', {
      class: 'mini', title, 'aria-label': title, html: glyph,
      style: {padding: '3px 6px', lineHeight: 0, borderColor: 'transparent',
        background: 'none', flex: '0 0 auto'},
      onclick: fn});

    // click the name to rename the session (2026-09-01). Its width is fixed in app.css (.agent-title, 29-10)
    const titleEl = el('div', {class: 'agent-title', title: 'click to rename',
      role: 'button', tabindex: 0, style: {fontSize: '13px', fontWeight: 600,
      color: 'var(--ink)', overflow: 'hidden', cursor: 'text',
      textOverflow: 'ellipsis', whiteSpace: 'nowrap'},
      onclick: () => this._rename(),
      onkeydown: e => { if (e.key === 'Enter') { e.preventDefault(); this._rename(); } }},
      'New session');

    // ghost mode is on: a ghost before the name, always, so it is never forgotten (status.js _paint)
    const ghostEl = el('button', {class: 'agent-ghostbadge', type: 'button', hidden: true, html: I.ghost,
      'aria-label': 'Ghost mode on', title: 'Ghost mode: this chat is not saved and other agents cannot see it',
      onclick: () => this._ghostInfo()});
    // this chat's CLI runs on the laptop (status.js _paint): a small tag before the name
    const laptopEl = el('span', {class: 'agent-laptopbadge', hidden: true, title: 'This chat runs on the Windows laptop: its own checkout, commits come home as a branch after each turn'}, 'laptop');
    /* The head is this chat's node on its tree (03-11, Top 3 Node: "more aggregated i like that the sign off pills and the agents";
       "the 3 connected pills looks cool"): the chat as a card, a wire out of it, one pill for each thing under it. The project selector is gone
       ("if an agent or its worker needs project context they can go and get it naturally i dont wanna be the selctor"), so is the money. */
    S.cardState = el('span', {class: 'agent-cardstate', 'aria-hidden': 'true'});
    S.cardModel = el('span', {class: 'agent-cardmodel'});
    S.cardStep = el('div', {class: 'agent-cardstep'});
    S.card = el('div', {class: 'agent-card', 'data-state': 'idle'}, S.cardState,
      el('div', {class: 'agent-cardtext'}, el('div', {class: 'agent-cardl1'}, ghostEl, laptopEl, titleEl, S.cardModel), S.cardStep));
    /* the aria-label is how the phone's "Resume a past chat" finds it (phone.js) */
    const histBtn = iconBtn(I.history, 'Resume a past session', () => this._picker());
    histBtn.title = 'Chats · Ctrl Shift K';
    histBtn.addEventListener('pointerenter', () => this._pkFetch());
    this._pickerKeys();
    const endBtn = iconBtn(this.CMD_ICON.end, 'End chat', () => this._close());
    endBtn.classList.add('agent-endbtn');
    endBtn.title = 'End chat';
    const head = el('div', {class: 'row agent-head', style: {gap: '6px', flexWrap: 'nowrap',
      flex: '0 0 auto', minWidth: 0}},
      S.card,
      el('span', {class: 'grow'}),
      histBtn,
      iconBtn(I.plus, 'New session', () => this._new()),
      endBtn);
    wrap.append(head);
    // one header: the cell's bar (cost, pop out, close) joins this row on the desktop (app.js MERGED, 28-10)
    if (WB.cell && WB.cell.dock) WB.cell.dock(head);

    /* Yes / No for a vault grant or an action approval this pane asked (static/grantcard.js): only his click on Yes grants, never his typing. */
    if (WB.grantcard) {
      S.grants = WB.grantcard.mount({pane: S.key});
      wrap.append(S.grants.node);
    }
    /* The top bar's search opened a past chat (static/headbar.js): this new pane takes it, once */
    try {
      const want = JSON.parse(localStorage.getItem('wb-agent-resume') || 'null');
      if (want && Date.now() - (want.at || 0) < 20000 && (!want.slot || want.slot === WB.windowSlot)) {
        localStorage.removeItem('wb-agent-resume');
        setTimeout(() => { if (!S.dead) this._resume(want.sid, false, want.provider); }, 400);
      }
    } catch (_) {}
    // the ⋯ is gone (2026-09-01) and so is the Settings panel (2026-09-07):
    // every setting is a row or submenu of the / menu

    /* One panel slot for both menus: only ever one is open. */
    const panel = el('div', {class: 'card agent-panel', hidden: true,
      style: {flex: '0 0 auto', padding: '10px 12px', maxHeight: '48%',
        overflow: 'auto'}});
    wrap.append(panel);

    /* Drawn only when the server says cli_missing (panes/_agent/clicheck.py): a missing field (a filter, a proxy, an older
       server) is never "not found" ("fix this claude cli not found bs once and for all"). It names what is missing
       and what happens next, and goes away by itself when the server finds the CLI again (_cliWatch). */
    const cliWarn = d => {
      S.cliWarn = el('div', {class: 'warn agent-cli-warn'},
        el('div', {style: {fontWeight: 650, marginBottom: '4px'}},
          (d.provider === 'openai' ? 'Codex' : d.provider === 'google' ? 'Antigravity' : 'Claude') + ' CLI not found — this pane cannot run an agent.'),
        d.cli_why ? el('div', {style: {marginBottom: '4px'}}, d.cli_why) : null,
        (d.cli_tried || []).length ? el('div', {class: 'mono', style: {fontSize: '11px'}},
          'checked: ' + d.cli_tried.join('   ·   ')) : null);
      this._cliWatch();
      return S.cliWarn;
    };
    if (!S.cli) wrap.append(cliWarn(st));

    /* ── transcript: a flat list, no cards ── */
    const feed = el('div', {class: 'col agent-feed'});
    /* The right padding is the scrollbar's gutter: the slider gets the edge,
       the transcript and the composer both stop 13px short of it. Inline,
       because an inline padding is what used to be here and it beat the
       stylesheet. */
    const scroll = el('div', {class: 'scroll', style: {flex: '1 1 auto',
      minHeight: 0, padding: '2px 13px 0 1px'}}, feed);
    /* The composer FLOATS over the transcript (VS Code CC): the feed scrolls
       underneath it behind a 150px gradient, and the feed's bottom padding
       tracks the composer's height so the last message is never covered. */
    const stage = el('div', {class: 'agent-stage', style: {position: 'relative',
      flex: '1 1 auto', minHeight: 0, display: 'flex', flexDirection: 'column'}},
      scroll);
    wrap.append(stage);
    const empty = el('div', {class: 'faint agent-empty', style: {padding: '22px 4px',
      fontSize: '14px', textAlign: 'center'}},
      el('div', {}, 'Nothing yet. Ask it something.'),
      el('div', {class: 'mono agent-empty-cwd', style: {fontSize: '11.5px', marginTop: '4px',
        wordBreak: 'break-all', opacity: .8}}, st.cwd || ''));
    feed.append(empty);

    /* ── composer: one rounded box, a toolbar beneath ── */
    const ta = el('textarea', {rows: 2, placeholder: 'Ask the agent…',
      spellcheck: 'false', autocorrect: 'off', autocapitalize: 'off',
      style: {resize: 'none', border: 0, background: 'none', padding: '10px 14px 4px',
        width: '100%', fontSize: '15px', lineHeight: '1.55', outline: 'none',
        minHeight: '44px', maxHeight: '200px', overflowY: 'auto', color: 'var(--ink)'},
      oninput: e => { const t = e.target;
                      if (t.scrollHeight > t.clientHeight || (t._lastLen && t.value.length < t._lastLen)) {
                        t.style.height = 'auto';
                        t.style.height = Math.min(t.scrollHeight, 200) + 'px';
                      }
                      t._lastLen = t.value.length;
                      // only what the USER typed is a draft — see _saveDraft
                      this._paintSend();
                      this._s.typed = true;
                      clearTimeout(this._s.draftT);
                      this._s.draftT = setTimeout(() => this._saveDraft(), 400); },
      onkeydown: e => {
        /* Enter sends; Shift+Enter is a newline. Ctrl/Cmd+Enter still sends so
           the old habit works. `isComposing` is the IME guard: mid-composition,
           Enter is committing a candidate, not finishing a message. */
        if (e.key === '/' && !e.target.value && !e.ctrlKey && !e.metaKey && !e.altKey) {
          e.preventDefault(); this._cmdMenu(''); return;
        }
        if (e.key === 'Escape' && this._s.menu) { this._closeMenu(); return; }
        if (e.key === 'Escape' && this._s.pop) { this._closePop(); return; }
        if (e.key === 'Escape' && this._s.panel && !this._s.panel.hidden) { this._closePanel(); return; }
        if (e.key === 'Tab' && e.shiftKey) { e.preventDefault(); this._cycleMode(); return; }
        if (e.key !== 'Enter' || e.shiftKey || e.altKey) return;
        if (e.isComposing || e.keyCode === 229) return;
        e.preventDefault();
        this._send();
      }});
    if (!S.cli) ta.disabled = true;

    /* Two pills, as in VS Code CC (2026-09): the MODEL on the left of the toolbar, the PERMISSION MODE on the
       right beside send. The mode pill opens a popover. The model pill is the one button for the model AND the
       commands ("one button ... an indicator what im using"): it shows the model and its effort
       and opens the "/" menu, which carries everything the model popover had (menus.js). */
    const modelPill = el('button', {class: 'mini agent-pill agent-pill-model', 'aria-label': 'Select model and effort',
      title: 'Models & effort — click to pick, or type / for commands',
      onclick: () => this._modelPop()},
      el('span', {class: 'full'}, el('span', {class: 'nm'}, 'default'), el('span', {class: 'eff'})),
      el('span', {class: 'abbr'}, el('span', {class: 'nm'}, 'D'), el('span', {class: 'eff'})));
    const modePill = el('button', {class: 'mini agent-pill agent-pill-mode danger',
      title: 'Permission mode — click to switch, Shift+Tab to cycle',
      onclick: () => this._popMenu('mode')},
      el('span', {class: 'agent-pill-ico', html: I.bypass}), el('span', {}, 'Bypass'));

    const usageEl = el('button', {class: 'mini mono agent-usage', style: {fontSize: '12px',
      padding: '2px 7px', borderColor: 'transparent', background: 'none',
      color: 'var(--dim)', flex: '0 1 auto', minWidth: 0},
      title: 'Usage — tokens, cache, cost',
      onclick: () => this._cmdMenu('usage')}, '');
    /* context: how full the window is; click = /compact (the CLI folds the
       conversation into a summary and keeps going in the same session) */
    const ctxBtn = el('button', {class: 'mini mono agent-ctx', style: {fontSize: '12px',
      padding: '2px 7px', borderColor: 'transparent', background: 'none',
      color: 'var(--dim)', flex: '0 0 auto'},
      title: 'Context used — click to compact',
      onclick: () => this._compact()}, '');

    /* Prompt cache. Warm means the next turn re-reads this conversation out
       of the cache instead of paying to send all of it again, and the window
       is short enough that knowing how much of it is left changes whether you
       go and make coffee first. Orange while it lasts, blue once it is gone. */
    const cacheBtn = el('button', {class: 'mini mono agent-cache',
      style: {fontSize: '12px', padding: '2px 7px', borderColor: 'transparent',
        background: 'none', color: 'var(--dim)', flex: '0 0 auto'},
      onclick: () => this._cmdMenu('usage')}, '');

    const sendBtn = el('button', {class: 'mini agent-send', title: 'Send  (Enter)',
      'aria-label': 'Send', html: I.send,
      style: {width: '26px', height: '26px', borderRadius: '5px', padding: 0,
        display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
        background: '#c6613f', borderColor: '#c6613f',    // CC clay + ivory
        color: '#faf9f5', flex: '0 0 auto'},
      onclick: () => this._sendOrStop()});
    if (!S.cli) sendBtn.disabled = true;

    // Never shown: the send button doubles as interrupt (composer.js _paintSend). Kept so old callers find it
    // (the phone's + sheet "Stop the agent"); it stops the way Stop does, arming first with subagents alive.
    const stopBtn = el('button', {class: 'mini', title: 'Interrupt this turn',
      'aria-label': 'Interrupt', html: I.stop,
      style: {display: 'none', width: '26px', height: '26px', borderRadius: '5px',
        padding: 0, alignItems: 'center', justifyContent: 'center',
        color: 'var(--loss)', borderColor: 'var(--loss)', flex: '0 0 auto'},
      onclick: () => this._stopTap()});

    const busyDot = el('span', {style: {display: 'none', alignItems: 'center',
      gap: '5px', minWidth: 0}},
      el('span', {class: 'spin', style: {width: '11px', height: '11px',
        borderWidth: '2px'}, title: 'running'}),
      // the word is gone (2026-09-01); the wheel carries the state in its title
      el('span', {style: {display: 'none'}}, 'running'));
    const busyLabel = busyDot.lastChild;

    // agent-waitpill: the phone composer row shows it (phone.css); .agent-wait is the waiting row's
    const waitPill = el('button', {class: 'mini agent-waitpill', style: {display: 'none',
      fontSize: '10.5px', padding: '2px 8px', borderColor: 'var(--accent)',
      color: 'var(--accent)', fontWeight: 650, flex: '0 0 auto'},
      onclick: () => this._jumpToPerm()}, '');

    /* Queued prompts wait HERE, not in the transcript. Putting them straight
       into the conversation placed them above the answer to the turn still
       running, so a prompt and its reply stopped being adjacent and the
       whole thing read out of order. They move into the transcript when the
       server actually dispatches them. */
    const queueTray = el('div', {style: {display: 'none', padding: '0 7px 4px',
      display: 'none'}});

    /* The + is an ATTACH — which is what a + beside a composer means in every
       chat the user knows. It used to start a NEW SESSION from here, throwing
       a conversation away on the click that should have opened a file picker.
       New session lives in the header, the only place that reads as
       session-level. Pasting is the fast path; this is for the file on disk. */
    /* Hidden by opacity, NOT by display:none. A display:none input is not
       rendered, and Safari on iOS refuses to open a picker for an element that
       is not in the layout — so `+` did nothing at all on a phone while working
       perfectly in every desktop browser and in headless Chromium, which is why
       no probe here ever caught it (user, 2026-09-06: "screenshots dont work on
       phone from the + for some reason"). It stays one pixel, transparent and
       untappable; the button in front of it is what is clicked. */
    const picker = el('input', {type: 'file', accept: 'image/*', multiple: true,
      tabIndex: -1, 'aria-hidden': 'true',
      style: {position: 'absolute', opacity: 0, width: '1px', height: '1px',
        padding: 0, margin: 0, border: 0, pointerEvents: 'none'},
      onchange: e => { this._attach(e.target.files); e.target.value = ''; }});
    const clipBtn = el('button', {class: 'mini', html: I.plus,
      title: 'Attach an image — or just paste a screenshot',
      'aria-label': 'Attach an image',
      style: {width: '26px', height: '26px', borderRadius: '5px', padding: 0,
        display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
        background: 'none', borderColor: 'transparent', color: 'var(--dim)',
        flex: '0 0 auto'},
      onclick: () => picker.click()});
    if (!S.cli) clipBtn.disabled = true;

    /* Ring when this chat finishes a turn. The bell belongs to the chat (03-11, D4): it was kept per cell, so closing a pane
       moved every bell after it onto another chat. The sound is synthesised, not a file, so nothing has to ship or load. */
    try {                                        // an old per-cell choice goes to the chat in that cell now, once
      const old = 'wb.agent.ping:' + (ctx && ctx.cell != null ? ctx.cell : 0);
      if (localStorage.getItem(old) === '1' && localStorage.getItem(this._bellKey()) === null) localStorage.setItem(this._bellKey(), '1');
      localStorage.removeItem(old);
    } catch (_) {}
    S.pingBtn = el('button', {class: 'mini agent-ping', type: 'button', 'aria-pressed': 'false', html: I.bell,
      'aria-label': 'Ring when this chat finishes a turn', title: 'Ring when this chat finishes a turn',
      onclick: () => this._bellStep()});
    S.accessBtn = el('button', {class: 'mini agent-access', type: 'button', 'data-scope': 'personal',
      'aria-label': 'Pane access: Personal', title: 'Personal — only you can see this chat',
      onclick: e => { e.stopPropagation(); this._toggleAccessPop(); }},
      el('span', {class: 'aa-ic', 'aria-hidden': 'true'}),
      el('span', {class: 'aa-txt'}, 'Personal'));
    if (window.WB && WB.guest) S.accessBtn.hidden = true;
    histBtn.before(S.accessBtn, S.pingBtn);
    this._paintBell();
    this._paintAccess(null);

    this._missedBuild();                     // the missed pill beside ctx (missed.js); its twin and list go in the dock
    S.wkPill = el('span', {class: 'faint mono', style: {fontSize: '11px', whiteSpace: 'nowrap'}, hidden: true});
    const bar = el('div', {class: 'row agent-foot', 'data-wb-toolbar': '', style: {gap: '6px',   // wrap rule lives in app.css
      padding: '5px', minWidth: 0, borderTop: '.5px solid var(--line)'}},
      clipBtn, picker, modelPill, waitPill, busyDot,
      el('span', {class: 'grow'}),
      // usageEl is BUILT but not docked: it still carries the long usage
      // tooltip, which now hangs off the cell's bar note instead
      S.wkPill, ctxBtn, S.missedBtn, cacheBtn, modePill, stopBtn, sendBtn);

    /* Staging bar: pruning is a fork, so it is reversible — but it still
       rewrites what the model can see, so it is staged and confirmed rather
       than firing on a stray click. */
    const stageLabel = el('span', {style: {fontSize: '11px', minWidth: 0,
      overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap'}}, '');
    const stageBar = el('div', {class: 'row',
      style: {display: 'none', gap: '6px', flexWrap: 'nowrap', flex: '0 0 auto', minWidth: 0,
        padding: '5px 9px', marginBottom: '5px', borderRadius: '9px',
        border: '1px solid var(--accent)', background: 'var(--sunk)'}},
      stageLabel, el('span', {class: 'grow'}),
      el('button', {class: 'mini', style: {flex: '0 0 auto'},
        onclick: () => this._clearStage()}, 'Cancel'),
      el('button', {class: 'mini', style: {flex: '0 0 auto', fontWeight: 650,
        background: 'var(--accent)', borderColor: 'var(--accent)',
        color: 'var(--panel)'},
        title: 'Writes a forked session without these entries and continues ' +
               'there. The original session is left untouched.',
        onclick: () => this._prune()}, 'Remove'));

    /* Attached images sit INSIDE the composer box, above the text, because
       that is what they are attached to — this message, not the pane. */
    const shotStrip = el('div', {class: 'row', style: {display: 'none', gap: '6px',
      flexWrap: 'wrap', padding: '8px 9px 0'}});

    const box = el('div', {class: 'agent-composer', style: {flex: '0 0 auto',
      border: '1px solid var(--line)', borderRadius: '8px', background: 'var(--panel)'}},
      shotStrip, ta, bar);            // shadow + focus ring live in app.css
    /* A question this pane asked him, as one card in its message, as Claude Code and Codex draw a prompt (static/question.js): a click is his reply here. */
    const qSlot = el('div', {class: 'qc-open', hidden: true});
    S.questions = WB.question ? WB.question.mount({pane: S.key, feed: () => S.feed, slot: qSlot, fold: {has: k => this._foldHas(k), set: (k, on) => this._foldSet(k, on),
      hold: (n, b, was, open) => this._holdOpen(n, b, was, open), figs: src => this._figsOf(src)}, reply: (it, box) => this._replyCard(it, box), showing: ids => { this._replyCardsUp(ids); this._needQuestions(ids); }}) : null;
    const dock = el('div', {class: 'agent-dock'},
      el('div', {class: 'agent-dockin'}, S.missedPop, S.missedTwin, stageBar, queueTray, qSlot, box));
    const scrim = el('div', {class: 'agent-scrim'});
    stage.append(scrim, dock);
    // the feed's bottom padding follows the composer, whatever it grows to —
    // and so does the scrim, or the transcript shows above a tall composer.
    // Batch inside rAF and diff height so ResizeObserver never feeds back into itself.
    S._dockH = -1; S._dockRaf = 0; S._feedRaf = 0;
    const syncDock = () => {
      S._dockRaf = 0;
      if (S.dead) return;
      const h = dock.offsetHeight;
      if (h === S._dockH) return;
      S._dockH = h;
      scroll.style.paddingBottom = (h + 24) + 'px';
      scrim.style.height = (h + 70) + 'px';
    };
    S.dockRO = new ResizeObserver(() => {
      if (!S._dockRaf) S._dockRaf = requestAnimationFrame(syncDock);
    });
    S.dockRO.observe(dock);
    // A width change reflows the transcript taller or shorter without any
    // scroll event, so a pinned-to-bottom view ended up mid-history: opening a
    // second pane beside this one "scrolled it up" (The owner, 2026-10-01). If it
    // was pinned, stay pinned (rAF-batched so it never re-enters ResizeObserver).
    S.feedRO = new ResizeObserver(() => {
      if (S._feedRaf || !S.stick || S.held || S.restore || S.dead || this._handOn()) return;
      S._feedRaf = requestAnimationFrame(() => {
        S._feedRaf = 0;
        if (!S.stick || S.held || S.restore || S.dead || this._handOn()) return;
        const target = scroll.scrollHeight - scroll.clientHeight;
        if (target - scroll.scrollTop > 2) scroll.scrollTop = scroll.scrollHeight;
      });
    });
    S.feedRO.observe(scroll);
    S.feedRO.observe(feed);
    // Images and graphs in replies go fullscreen on double-click; a click
    // anywhere (or Esc) brings them back (The owner's todo, 2026-10-01).
    feed.addEventListener('dblclick', e => {
      const img = e.target.closest && e.target.closest('img');
      if (!img || !feed.contains(img)) return;
      e.preventDefault();
      window.getSelection && window.getSelection().removeAllRanges();
      this._zoom(img.currentSrc || img.src, img.alt);
    });
    // on the phone (or any touch screen) one tap on a figure in a reply opens it; a figure inside a link stays a link
    feed.addEventListener('click', e => {
      const img = e.target.closest && e.target.closest('.md img');
      if (!img || !feed.contains(img) || img.closest('a')) return;
      if (!document.documentElement.classList.contains('phone-shell') && !matchMedia('(pointer:coarse)').matches) return;
      e.preventDefault();
      this._zoom(img.currentSrc || img.src, img.alt);
    });
    this._scrimColor(root, wrap);
    // the ground changes colour with the theme; the scrim must follow it
    S.themeMO = new MutationObserver(() => this._scrimColor(root, wrap));
    S.themeMO.observe(document.documentElement, {attributes: true, attributeFilter: ['data-theme']});
    S.themeMQ = matchMedia('(prefers-color-scheme: dark)');
    S.onTheme = () => this._scrimColor(root, wrap);
    try { S.themeMQ.addEventListener('change', S.onTheme); } catch (_) {}

    /* Where the user was reading. Switching this cell to another pane and back
       is a full unmount and remount, so without this every trip to the figures
       tab threw them to the bottom of the transcript. Stick-to-bottom is the
       default and stays the default — the position is only restored when they
       had deliberately scrolled away from the end. */
    S.cacheT = setInterval(() => this._paintCache(), 15000);

    S.stick = true;
    S.restore = null;
    try {
      const was = JSON.parse(localStorage.getItem(this._scrollKey()) || 'null');
      if (was && !was.stick && was.top > 0) {
        S.stick = false; S.restore = was;
        feed.classList.add('settling');   // real heights until we have landed
      }
    } catch (_) {}
    S.restoreTries = 0;
    /* Their hand on the transcript (`_handOn`): it stops the restore and the
       follow mode at once, before the scroll it causes arrives. */
    const hand = e => {
      if (e.type === 'keydown') {
        const t = e.target;
        if (!/^(Arrow(Up|Down)|Page(Up|Down)|Home|End| )$/.test(e.key)) return;
        if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
        if (!root.isConnected || !root.contains(t) && t !== document.body) return;
      }
      const now = S.handAt = Date.now();
      // which way the hand means to go: only a scroll it sends up holds the view; the
      // browser's own anchoring (a tool row above folding) also moves scrollTop up
      if (e.type === 'wheel' && e.deltaY < 0) { S.upAt = now; S._olderAuto = 0; }
      else if (e.type === 'keydown' && /^(ArrowUp|PageUp|Home)$/.test(e.key)) { S.upAt = now; S._olderAuto = 0; }
      else if (e.type === 'keydown' && e.key === ' ' && e.shiftKey) { S.upAt = now; S._olderAuto = 0; }
      else if (e.type === 'touchstart') {
        const y = e.touches[0] ? e.touches[0].clientY : 0;
        S.touching = true; S.touchY = S.touchMinY = y; S.touchAt = now;
      } else if (e.type === 'touchmove' && e.touches[0]) {
        const y = e.touches[0].clientY;
        S.touchAt = now;
        if (S.touchMinY == null || y < S.touchMinY) S.touchMinY = y;
        if (y > S.touchMinY + 2) {
          S.upAt = now; S._olderAuto = 0;                 // finger drags the page down (even in small steps)
          if (scroll.scrollTop <= 2 && y > S.touchMinY + 12) this._olderNear(true);
        }
        S.touchY = y;
      } else if (e.type === 'pointerdown' && e.pointerType === 'mouse') S.pressing = true;
      this._dropRestore();
    };
    const lift = () => { const now = Date.now(); S.touching = false; S.handAt = now; S.touchAt = now; };
    ['wheel', 'touchstart', 'touchmove', 'pointerdown'].forEach(k =>
      scroll.addEventListener(k, hand, {passive: true}));
    ['touchend', 'touchcancel'].forEach(k => scroll.addEventListener(k, lift, {passive: true}));
    S.onUp = () => { S.pressing = false; };
    window.addEventListener('pointerup', S.onUp, true);
    S.onKey = hand;
    window.addEventListener('keydown', hand, {capture: true, passive: true});
    this._dismissals(root);
    S.held = false;
    S.lastTop = scroll.scrollTop;
    scroll.addEventListener('scroll', () => {
      const top = scroll.scrollTop, gap = scroll.scrollHeight - scroll.clientHeight - top;
      const up = top < S.lastTop - 1;
      S.lastTop = top;
      if (S.restore) {                    // the restore's own scroll, not theirs
        S.stick = gap <= 80;
        return;
      }
      const now = Date.now();
      const touchHold = gap > 8 && (S.touching || now - (S.touchAt || 0) < 1500);
      if (up && (S.pressing || now - (S.upAt || 0) < 1200 || touchHold)) { S.held = true; S.stick = false; S._olderAuto = 0; }
      else if (gap <= 8) { S.held = false; S.stick = true; }
      else if (gap > 80) { S.stick = false; if (up) S._olderAuto = 0; }
      this._olderNear();                  // older history loads as the top comes near
      clearTimeout(S.scrollT);
      S.scrollT = setTimeout(() => this._saveScroll(), 250);
    }, {passive: true});
    /* A reload never unmounts anything, so without this the only thing on
       disk is whatever the debounce last managed to write. */
    S.onHide = () => {
      this._saveScroll();
      if (S.tailT) { clearTimeout(S.tailT); this._saveTail(); }   // only a save still pending
    };
    window.addEventListener('pagehide', S.onHide);
    S.onVis = () => this._onVis(false);
    S.onShow = e => { if (e && e.persisted) this._onVis(true); };
    document.addEventListener('visibilitychange', S.onVis);
    window.addEventListener('pageshow', S.onShow);

    if (!S.showTools) scroll.classList.add('notools');   // restore the choice
    if (S.showQuiet) scroll.classList.add('showquiet');
    Object.assign(S, {stageBar, stageLabel, feed, scroll, ta, sendBtn, stopBtn,
      busyDot, busyLabel, shots: [], shotStrip, box, clipBtn, wrap, root, dock,
      picker,
      popOutSelf: ctx && ctx.popOutSelf, waitPill, usageEl, ctxBtn, cacheBtn, modePill, modelPill, titleEl, panel, empty, queueTray,
      ghostEl, laptopEl});

    /* Paste is the whole point of this feature: a screenshot is already on the
       clipboard, and describing a UI defect in a paragraph is the alternative.
       preventDefault only when an image really came, so pasting text, or a
       path, or a file that is not an image, behaves exactly as before. */
    ta.addEventListener('paste', e => {
      const f = this._imageFiles(e.clipboardData);
      if (!f.length) return;
      e.preventDefault();
      this._attach(f);
    });

    this._removeModeRead();                    // an edit mode left on stays on

    /* Drop lands anywhere on the pane, not on the 40px composer: dragging a
       file at a small target is the fiddliest gesture in a GUI. */
    const lit = on => { box.style.borderColor = on ? 'var(--accent)' : 'var(--line)'; };
    ['dragenter', 'dragover'].forEach(k => root.addEventListener(k, e => {
      if (!this._hasFiles(e.dataTransfer)) return;
      e.preventDefault();
      try { e.dataTransfer.dropEffect = 'copy'; } catch (_) {}
      lit(true);
    }));
    ['dragleave', 'dragend'].forEach(k => root.addEventListener(k, e => {
      if (e.relatedTarget && root.contains(e.relatedTarget)) return;
      lit(false);
    }));
    root.addEventListener('drop', e => {
      if (!this._hasFiles(e.dataTransfer)) return;
      e.preventDefault();
      lit(false);
      this._attach(this._imageFiles(e.dataTransfer));
    });

    // What the user was typing when they clicked away. Restored BEFORE the
    // first ingest, so a live event that wants the composer still finds it
    // occupied and leaves the draft alone.
    try {
      const d = localStorage.getItem(this._draftKey());
      if (d) { ta.value = d; ta.style.height = 'auto';
               ta.style.height = Math.min(ta.scrollHeight, 200) + 'px'; }
    } catch (_) {}
    this._loadShots();
    this._replyRestore();
    // the phone's camera and attach menu hand their files over here (phone.js, phone_camera.js)
    wrap.addEventListener('wb:attach', e => this._attach(e.detail.files));
    /* A figure that will not load says so and offers a retry, instead of the browser's broken-image mark ("the image u just sent errored and i dont see it"). Capture: an image's error event does not bubble. */
    feed.addEventListener('error', e => {
      const img = e.target;
      if (!img || img.tagName !== 'IMG' || img.closest('.wb-imgfail')) return;
      const src = img.getAttribute('src') || '', alt = img.alt || '';
      const box = WB.el('span', {class: 'wb-imgfail', role: 'status'},
        WB.el('span', {}, 'Image did not load' + (alt ? ': ' + alt : '')),
        WB.el('button', {class: 'mini', type: 'button', onclick: ev => {
          ev.stopPropagation();
          const again = img.cloneNode();
          again.src = src + (src.includes('?') ? '&' : '?') + 'r=' + Date.now();
          box.replaceWith(again);
        }}, 'Retry'));
      img.replaceWith(box);
    }, true);

    window.WBvoice?.attach(wrap);
    const begin = d => {
      this._remember(d);
      this._paint(d);
      this._ingest(d);
      // Stream first, poll only if it does not come up. Starting both would
      // race them onto the same cursor and render some events twice; starting
      // the poll first and stopping it on `hello` would spend a request on
      // every mount for nothing. 1.5s is a long time for a localhost socket
      // and short enough that a blocked SSE path is not a visible hang.
      this._openStream();
      // following a reader cell = the reading bridge (see app.js tellFollow)
      this.onFollow(WB.cell && WB.cell.follows);
      S.pollGuard = setTimeout(() => {
        if (!S.dead && !S.streamOn) this._startPoll();
      }, 1500);
    };
    if (!early) begin(st);
    else {
      this._remember(st);
      this._paint(st);
      S.booting = new Promise(done => { S.bootEnd = done; });
      this._bootFetch().then(d => {
        if (!d || S.dead) return;
        if (d.disabled) { WB.clear(root); this._disabled(root, d); return; }
        S.token = d.token; if (d.token) WB._agentToken = d.token;
        S.cli = this._cliOk(d);
        if (!S.cli) panel.after(cliWarn(d));
        if (d.cwd) { const c = wrap.querySelector('.agent-empty-cwd'); if (c) c.textContent = d.cwd; }
        begin(d);
        this._bootKeep(d);
      }).finally(() => { S.booting = null; S.bootEnd(); });
    }
    S.nameOff = window.WB && WB.pulse ? WB.pulse.on('agents_rev', () => this._nameWatch()) : null;
    // Heap watchdog. The tab, not the machine, is what ran out of memory on
    // 2026-08-31; the conversation lives on the server, so a remount is the
    // whole cure and costs one cold mount. Say so before Chrome does.
    S.heapT = setInterval(() => {
      const m = performance.memory; if (!m) return;
      const mb = m.usedJSHeapSize / 1048576;
      if (mb > 500 && Date.now() - (S.heapWarned || 0) > 600000) {
        S.heapWarned = Date.now();
        WB.toast('agent pane: this tab holds ' + mb.toFixed(0) +
          ' MB of JS heap — reload to remount; the conversation is on the server', 15000);
      }
    }, 60000);
    if (!matchMedia('(pointer:coarse)').matches)
      setTimeout(() => { try { ta.focus(); } catch (_) {} }, 30);
  },

  /* Remote mode without --remote-agent. The server refuses every route of
     this pane, so drawing the console would give a prompt box that 403s on
     send. Say what is off and how to turn it on instead, and stop — no
     polling, no session, nothing to look broken. */
  _disabled(root, st) {
    const el = WB.el;
    root.append(el('div', {style: {padding: '18px', maxWidth: '520px'}},
      el('div', {class: 'warn'},
        el('div', {style: {fontWeight: 650, marginBottom: '4px'}},
          'Agent is off in remote mode.'),
        el('div', {style: {fontSize: '12px', marginBottom: '6px'}}, st.disabled),
        el('div', {style: {fontSize: '12px'}},
          'It runs agents with permissions bypassed, so a remote caller ' +
          'who got hold of the token would be running code on that machine. ' +
          'It needs its own switch:'),
        el('div', {class: 'mono', style: {fontSize: '11px', marginTop: '6px'}},
          'python workbench/server.py --remote --remote-agent'))));
  },

  /* Can this pane run its agent? Only an explicit cli_missing from the server says no. */
  _cliOk(d) { return !d || d.cli_missing !== true; },
  /* While the warning shows, the state is read again every 5 s; _remember hides it once the server finds the CLI. */
  _cliWatch() {
    const S = this._s;
    if (S.cliTimer) return;
    S.cliTimer = setInterval(async () => {
      if (S.dead || S.cli) { clearInterval(S.cliTimer); S.cliTimer = null; return; }
      try { this._remember(await WB.get('/api/agent/state', {key: S.key, viewer: S.viewer, history: 0})); } catch (_) {}
    }, 5000);
  },

  /* What a new pane's first frame draws: the last new pane's settings in this project, kept in the browser. Never the
     token: writes wait for the real one. No copy yet (the first new pane ever here) is the session's defaults (Neon High). */
  _bootKey() { return 'wb.agent.boot.v2:' + WB.project; },
  _bootState() {
    let d = null;
    try { d = JSON.parse(localStorage.getItem(this._bootKey()) || 'null'); } catch (_) {}
    if (d && (d.model === 'google:gemini-3.8-flash' || d.model === 'gemini-3.8-flash')) d = null;
    const h = WB.host || {}, dm = h.default_model || 'google:gemini-4-neon';     // host config default_model / agent.default_mode
    return Object.assign(
      {mode: (h.agent_mode || 'acceptEdits'), model: dm, provider: dm.split(':')[0], effort: 'high', effort_default: 'high'},
      d,
      {cli: true, events: [], early: true}
    );
  },
  _bootKeep(d) {
    if (d.turns || (d.events && d.events.length) || d.cli_missing === true || d.ghost) return;     // only a new pane's settings
    const {token, events, base, key, title, name, views, viewers, created, n, gen, ...keep} = d;
    try { localStorage.setItem(this._bootKey(), JSON.stringify(keep)); } catch (_) {}
  },
  /* The state behind the first frame. A server that is restarting or a browser out of sockets is a wait, never a lost pane. */
  async _bootFetch() {
    const S = this._s;
    for (let wait = 500; !S.dead; wait = Math.min(wait * 2, 5000)) {
      try {
        const d = await WB.get('/api/agent/state', {key: S.key, viewer: S.viewer, history: 0});
        if (d && (d.token || d.disabled)) return d;
      } catch (_) {}
      await new Promise(done => setTimeout(done, wait));
    }
    return null;
  },

  /* The caret in the composer now, for a pane opened by a click: what he types next is already his. */
  focusNow() {
    const S = this._s;
    if (S && S.ta && !S.ta.disabled && !matchMedia('(pointer:coarse)').matches) S.ta.focus({preventScroll: true});
    return !!(S && S.ta);
  },

  /* Shown again after its cell showed another pane (app.js parkCell): the DOM, the stream and the scroll stayed; a
     chat that was following its end catches up with what arrived while hidden. */
  resume() {
    const S = this._s;
    if (!S || S.dead) return;
    if (S.stick && !S.held && S.scroll) S.scroll.scrollTop = S.scroll.scrollHeight;
    if (!matchMedia('(pointer:coarse)').matches) { try { S.ta.focus({preventScroll: true}); } catch (_) {} }
  },

  /* Keys and presses that belong to the pane but land outside its boxes.
     Typing with the focus on nothing or on a button goes to the composer: the owner reads a reply with `details` and answers, and the
     console counted 271 clicks on the box in two weeks (usage, 19-10 to 02-11) because those keys went nowhere. Space stays with
     the button or the page; the sent "/" opens the same menu the box opens.
     Esc and a press outside close the panel and Runs (user test Q1-1, Q1-2): the × says "Close (Esc)", but Esc only reached it
     from the composer, while the focus sits on the button that opened it. */
  _dismissals(root) {
    const S = this._s;
    S.onPaneKey = e => {
      if (S.dead || !root.isConnected || !root.offsetParent) return;
      const on = document.querySelector('.wbcell.active');   // marked only when there are several
      if (on && !on.contains(root)) return;
      const t = e.target;
      if (e.key === 'Escape') {
        if (S.panel && !S.panel.hidden) { this._closePanel(); return; }
        return;
      }
      if (e.key.length !== 1 || e.key === ' ' || e.ctrlKey || e.metaKey || e.altKey || e.isComposing || e.defaultPrevented) return;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      if (t !== document.body && !root.contains(t)) return;
      if (document.querySelector('.wb-lightbox') || !S.ta || S.ta.disabled) return;
      if (e.key === '/' && !S.ta.value) { e.preventDefault(); S.ta.focus(); this._cmdMenu(''); return; }
      S.ta.focus();
    };
    S.onPanePress = e => {
      const t = e.target;
      if (S.dead || !t || !t.closest) return;
      if (S.panel && !S.panel.hidden && !S.panel.contains(t) && !t.closest('button')) {
        S.panel.hidden = true; S.panelKind = null;   // not _closePanel: the press has somewhere to go, focus stays out of it
      }
    };
    document.addEventListener('keydown', S.onPaneKey);
    document.addEventListener('pointerdown', S.onPanePress, true);
  },

  unmount() {
    const S = this._s;
    if (!S) return;
    window.WBvoice?.detach(S.wrap);
    this._saveDraft();
    clearTimeout(S.scrollT);
    this._saveScroll();
    clearTimeout(S.tailT);
    this._saveTail();
    if (S.onHide) window.removeEventListener('pagehide', S.onHide);
    if (S.onVis) document.removeEventListener('visibilitychange', S.onVis);
    if (S.onShow) window.removeEventListener('pageshow', S.onShow);
    this._missedGone();
    if (S.onKey) window.removeEventListener('keydown', S.onKey, {capture: true});
    if (S.onPaneKey) document.removeEventListener('keydown', S.onPaneKey);
    if (S.onPanePress) document.removeEventListener('pointerdown', S.onPanePress, true);
    if (S.onUp) window.removeEventListener('pointerup', S.onUp, true);
    S.dead = true;
    if (S.bootEnd) S.bootEnd();             // a write waiting for the state gives up, and its text goes to the draft (_send)
    this._stopPoll();
    this._closeStream();
    clearTimeout(S.pollGuard);
    clearTimeout(S.stickT);
    clearTimeout(S.restoreT);
    clearInterval(S.cacheT);
    if (S.nameOff) { S.nameOff(); S.nameOff = null; }
    if (S.grants) { S.grants.stop(); S.grants = null; }
    if (S.questions) { S.questions.stop(); S.questions = null; }
    clearInterval(S.vibeT);
    clearInterval(S.waitT);
    clearInterval(S.heapT);
    clearInterval(S.surfaceT);
    clearInterval(S.cliTimer); S.cliTimer = null;
    if (S._dockRaf) { cancelAnimationFrame(S._dockRaf); S._dockRaf = 0; }
    if (S._feedRaf) { cancelAnimationFrame(S._feedRaf); S._feedRaf = 0; }
    if (S.olderT) { cancelAnimationFrame(S.olderT); S.olderT = 0; }
    if (S.dockRO) { try { S.dockRO.disconnect(); } catch (_) {} }
    if (S.feedRO) { try { S.feedRO.disconnect(); } catch (_) {} }
    this._closeMenu();
    this._closePop();                         // its capture listener on the document held the dead pane
    if (S._accessPop) { S._accessPop.__close ? S._accessPop.__close() : S._accessPop.remove(); S._accessPop = null; }
    if (S.diffBox) { try { S.diffBox.close(); } catch (_) {} S.diffBox.remove(); S.diffBox = null; }
    if (S.pkClose) S.pkClose();
    if (this._lsetupClose) this._lsetupClose();
    if (S.themeMO) { try { S.themeMO.disconnect(); } catch (_) {} }
    if (S.themeMQ) { try { S.themeMQ.removeEventListener('change', S.onTheme); } catch (_) {} }
    // The process deliberately OUTLIVES the pane, so a reload or a layout
    // change reattaches instead of losing the turn. The server reaps a session
    // nobody has polled for 45 minutes, and kills every child at exit.
    try {
      fetch('/api/agent/touch?project=' + encodeURIComponent(WB.project), {
        method: 'POST', keepalive: true,
        headers: {'Content-Type': 'application/json', 'X-Workbench': '1'},
        body: JSON.stringify({key: S.key})}).catch(() => {});
    } catch (_) {}
  },

  /* What changed in this chat's checkout (panes/checkpoints.py): read on a click, never polled. */
  async _diffDrawer(scope = 'turn') {
    const S = this._s, el = WB.el;
    if (!S.diffBox?.isConnected) {
      const made = S.diffBox = el('dialog', {class: 'agent-diffbox', 'aria-label': 'Changes', onclose: () => made.remove(), style: {width: 'min(920px, 94vw)', maxHeight: '86vh', padding: '10px 12px', border: '1px solid var(--line)', borderRadius: '10px', background: 'var(--panel)', color: 'var(--ink)'}});
      document.body.append(made); made.showModal();
    }
    const box = S.diffBox, body = el('div', {style: {fontSize: '12px', marginTop: '8px'}}, el('span', {class: 'spin'}));
    const tab = (id, label) => el('button', {class: 'mini', type: 'button', 'aria-pressed': String(id === scope), style: {borderColor: id === scope ? 'var(--accent)' : 'var(--line)'}, onclick: () => this._diffDrawer(id)}, label);
    WB.clear(box).append(el('div', {class: 'row', style: {gap: '6px'}}, tab('turn', 'Last turn'), tab('uncommitted', 'Uncommitted'), tab('branch', 'Branch'),
      el('span', {class: 'grow'}), el('button', {class: 'mini', type: 'button', onclick: () => box.close()}, 'Close')), body);
    const d = await WB.get('/api/agent/checkpoint/diff', {key: S.key, scope}).catch(e => ({error: String(e)}));
    if (!body.isConnected) return;                       // closed, or another tab was picked meanwhile
    WB.clear(body);  if (d.error || d.note) { body.append(el('div', {class: 'faint'}, d.error || d.note)); return; }
    const tone = l => /^(diff |index |\+\+\+|---)/.test(l) ? 'var(--faint)' : l[0] === '+' ? 'var(--gain)' : l[0] === '-' ? 'var(--loss)' : l[0] === '@' ? 'var(--b)' : 'inherit';
    body.append(el('div', {class: 'faint'}, d.files.length + ' files in ' + d.repo + (scope === 'turn' ? ' since turn ' + d.turn + ' began, whoever changed them' : '') + (d.truncated ? ' · patch cut short' : '')),
      el('div', {class: 'mono', style: {margin: '6px 0', overflowWrap: 'anywhere'}}, d.files.map(f => el('div', {}, f.path + ' ', el('span', {class: 'up'}, '+' + (f.add ?? '?')), ' ', el('span', {class: 'dn'}, '−' + (f.del ?? '?'))))),
      el('pre', {class: 'mono', style: {margin: 0, fontSize: '11.5px', overflowX: 'auto'}}, d.patch.split('\n').map(l => el('span', {style: {color: tone(l)}}, l + '\n'))));
  },
};
