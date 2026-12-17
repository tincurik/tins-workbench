const agentSessions = {
  /* ── talking to the server ─────────────────────────────────────────── */
  /* Reads go through WB. Writes do not: they carry the token that proves the
     request came from this page and not from a site the user happens to have
     open. WB.post has no way to add it. */
  async _post(path, body) {
    const S = this._s;
    if (S.booting) await S.booting;      // a pane just added: the token comes with its state (lifecycle.js)
    if (!S.token && S.dead) return {error: 'the pane closed before it could send'};
    const u = path + '?project=' + encodeURIComponent(WB.project) +
              '&key=' + encodeURIComponent(S.key);
    const fire = async () => {
      const r = await fetch(u, {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-Workbench': '1', ...(body && body.mid ? {'X-WB-Aid': body.mid} : {})},
        body: JSON.stringify(Object.assign({key: S.key, token: S.token}, body || {}))});
      return {r, j: await r.json().catch(() => ({error: 'bad JSON from ' + path}))};
    };
    let out;
    try { out = await fire(); }
    catch (e) { WB.toast('agent: ' + e.message); return {error: e.message}; }
    // A 403 here means the token is stale, which happens every time the server
    // restarts under a mounted pane. That is not the user's problem: fetch the
    // new token and send the same write again, once.
    if (out.r.status === 403 && !S.dead) {
      const st = await WB.get('/api/agent/state', {key: S.key, viewer: S.viewer, history: 0}).catch(() => null);
      if (S.dead) return {error: 'the pane closed before it could send'};
      if (st && st.token && st.token !== S.token) {
        this._serverChanged(st.token);       // also redraws from the new server
        try { out = await fire(); }
        catch (e) { WB.toast('agent: ' + e.message); return {error: e.message}; }
      }
    }
    const j = out.j;
    if (j && j.error) { WB.toast(j.error); console.error(path, j); }
    return j;
  },

  /* The cell bar's follow pick: when this agent follows a Reader pane, every
     message carries the page being read (server: /api/agent/bridge). Any
     other target, or none, switches it off. */
  async onFollow(t) {
    const S = this._s; if (!S || S.dead) return;
    const want = S.follow = t || null;
    const on = !!(want && want.pane === 'reader');
    if (S.bridgeOn !== on) {
      S.bridgeOn = on;
      const d = await this._post('/api/agent/bridge', {target: S.key, on});
      if (d && d.error) S.bridgeOn = !on;
    }
    if (S.dead || S.follow !== want) return;
    // following a Board: every message says what is on it (STUDY.md §5)
    const bon = !!(want && want.pane === 'board');
    if (S.boardOn !== bon) {
      S.boardOn = bon;
      const d = await this._post('/api/agent/bridge', {target: S.key, on: bon, what: 'board'});
      if (d && d.error) S.boardOn = !bon;
    }
    if (S.dead || S.follow !== want) return;
    if (want && want.pane === 'figures')
      await this._post('/api/agent/bridge', {target: S.key, on: true, what: want.pane});
    clearInterval(S.surfaceT); S.surfaceT = null;
    if (S.dead || S.follow !== want) return; // closed or retargeted while a write was on its way
    if (want && ['reader', 'figures'].includes(want.pane)) {
      let busy = false;                    // a slow link: one poll at a time, so commands replay in order
      const tick = async () => {
        if (S.dead || !S.follow || busy) return;
        busy = true;
        let d; try { d = await WB.get('/api/agent/surface', {key: S.key, since: S.surfaceSeq}); } catch (_) { return; } finally { busy = false; }
        if (S.dead || !S.follow) return;
        const c = d && d.command;
        if (!c || c.pane !== S.follow.pane) return;
        S.surfaceSeq = Number(c.seq || S.surfaceSeq);
        WB.bus.emit('surface:' + c.pane, {...c, target: S.follow.index});
      };
      S.surfaceT = setInterval(tick, 800); tick();
    }
  },

  /* The header name becomes a text field in place; Enter or leaving the
     field saves, Escape puts the old name back. An emptied name falls back
     to the CLI's own title for the conversation. */
  _rename() {
    const S = this._s;
    if (!S || S.dead || S.renaming) return;
    const cur = S.titleEl.textContent === 'New session' ? '' : S.titleEl.textContent;
    const inp = WB.el('input', {class: 'agent-rename', value: cur,
      placeholder: 'name this session', 'aria-label': 'Session name',
      maxlength: 60, style: {fontSize: '13px', fontWeight: 600, color: 'var(--ink)',
        minWidth: 0, flex: '0 1 200px', maxWidth: '200px', padding: '1px 5px',   // the name's own slot (app.css .agent-title)
        border: '1px solid var(--line)', borderRadius: '4px', background: 'var(--sunk)',
        font: 'inherit', outline: 'none'}});
    let done = false;
    const finish = save => {
      if (done) return;
      done = true;
      S.renaming = false;
      inp.replaceWith(S.titleEl);
      const name = inp.value.trim();
      if (save && !S.dead && name !== cur) {
        S.titleEl.textContent = name || 'New session';
        this._settings({name});
      }
    };
    inp.onkeydown = e => {
      if (e.key === 'Enter') { e.preventDefault(); finish(true); }
      else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    };
    inp.onblur = () => finish(true);
    S.renaming = true;
    S.titleEl.replaceWith(inp);
    inp.focus(); inp.select();
  },

  async _settings(patch) {
    const S = this._s;
    if (!S || S.dead) return;
    const provider = S.snap && S.snap.provider;
    const d = await this._post('/api/agent/settings', patch);
    if (S.dead) return;
    if (d && !d.error) {
      if (provider && d.provider !== provider) {
        await this._reload();
        if (S.dead) return;
      } else {
        this._remember(d); this._paint(d);
      }
      if (S.pop) {
        if (S.popKind === 'model') { if (S.modelPopDraw) S.modelPopDraw(); }
        else this._popMenu(S.popKind, true);
      }
      if (S.menuRedraw) S.menuRedraw();           // the open "/" menu shows what the server now says
    }
  },

  async _answer(id, behavior, always, message = '') {
    const d = await this._post('/api/agent/permission', {id, behavior, always, message});
    if (this._s.dead) return !!(d && !d.error);
    if (d && !d.error) this._paint(d);
    this._poll();
    return !!(d && !d.error);
  },

  _closePanel() {
    const S = this._s; if (!S || !S.panel) return;
    S.panel.hidden = true; S.panelKind = null;
    const phone = document.documentElement.classList.contains('phone-shell');
    if (S.panelLeave) { const leave = S.panelLeave; S.panelLeave = null; leave(); }
    // on the phone focus would pop the keyboard over whatever the panel just opened
    if (!phone && !S.dead) try { S.ta.focus(); } catch (_) {}
  },

  _provOf(m) {
    return m.provider || (String(m.value).startsWith('openai:') ? 'openai'
      : String(m.value).startsWith('google:') ? 'google' : String(m.value).startsWith('local:') ? 'local' : 'anthropic');
  },

  // A chat with rows can no longer change provider; one without can.
  _started(d) {
    return !!(d.turns || d.running || d.starting || this._s.rows.length);
  },

  _modelAllowed(m, d) {
    // Which models exist is the server's call (workbench/models.allow.json);
    // the page only keeps a started chat on its own provider. The others
    // still show, as a new chat (menus.js _handoffRows).
    return !this._started(d) || this._provOf(m) === (d.provider || 'anthropic');
  },

  _activeModelValue(d) {
    if (!d || !d.model) return '';
    if (d.model === 'google:gemini-4-neon' && d.gemini_account)
      return 'google:gemini-4-neon@' + d.gemini_account;
    return d.model;
  },

  _modelList(d) {
    // A chat's own model always stays in its menu, marked, even once the
    // allowlist drops it; a current server already sends that row.
    const ms = this._s.models || [], cur = this._activeModelValue(d);
    if (!ms.length || !cur || ms.some(m => m.value === cur)) return ms;
    return [...ms, {value: d.model, displayName: d.model + ' (retired)', description: '',
                    retired: true, provider: d.provider}];
  },

  _remember(d) {
    const S = this._s;
    if (Object.prototype.hasOwnProperty.call(d, 'cli_missing')) {     // only the server's explicit answer (panes/_agent/clicheck.py)
      S.cli = d.cli_missing !== true;
      if (S.ta) S.ta.disabled = !S.cli;
      if (S.sendBtn) this._paintSend();
      if (S.clipBtn) S.clipBtn.disabled = !S.cli || d.provider === 'local';
      if (S.cliWarn) S.cliWarn.hidden = !!S.cli;
    }
    if (d.past) S.past = d.past;
    if (d.sessions) S.sessions = d.sessions;
    if (d.agents && d.agents.length) S.agents = d.agents;
    if (d.tools && d.tools.length) S.tools_list = d.tools;
    if (d.models && d.models.length) S.models = d.models;
    if (d.harnesses) S.harnesses = d.harnesses;
    if (d.cmdmenu) S.cmdmenu = d.cmdmenu;                // the "/" menu's order (menus.js _cmdLayout)
    if (d.fallback_models) S.fallback = d.fallback_models;
    if (d.modes) S.modes = d.modes;
    if (d.efforts) S.efforts = d.efforts;
    if (d.account && d.account.email) S.account = d.account;
  },

  /* ── session lifecycle ─────────────────────────────────────────────── */
  _wipe() {
    const S = this._s;
    S.since = 0; S.tools.clear(); S.perms.clear(); S.lives.clear();
    S.orphans.clear(); S.liveTxt.clear(); S.liveThink.clear();
    S.units.clear(); S.stage.clear();
    if (S.compacts) S.compacts.clear();
    this._replyBackOff(); S.replyCount = null; S.rows = []; S.trimmed = 0; S.trimmedEvs = []; S.logMore = false; S.logOff = null; S.oldestEv = null; S.trimNote = null; S.olderPad = null; S.turn = null; S.clock = null; S.older = null; S._olderAuto = 0;
    this._paintStage();                         // an edit mode that is on stays on over a new transcript
    WB.clear(S.feed);
    S.empty = WB.el('div', {class: 'faint', style: {padding: '22px 4px',
      fontSize: '14px', textAlign: 'center'}}, 'New session. Nothing yet.');
    S.feed.append(S.empty);
    S.panel.hidden = true; S.panelKind = null;
    S.titleEl.textContent = 'New session';
  },

  /* where: 'laptop' starts the new chat with its CLI on the owner's laptop (panes/_agent/laptophost.py), 'server' moves it back; undefined keeps the host. */
  async _new(provider, where) {
    /* A guest on a pane of the owner's: a new chat is a new pane of his own, never a reset of the owner's ("the guest cant open pane from deepchat"). */
    if (this._s.notYours) return this._openChat('wb-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36));
    const S = this._s, cur = S.snap || S.last || {};
    const turns = Number(cur.turns || 0) || (S.rows || []).filter(r => r && r.kind === 'user').length;
    if (!provider && !where && this._started(cur) && turns >= 3 &&
        !confirm(`Start a new chat in this pane?\n\nThis session has ${turns} turns. Your current chat stays saved in History, and this pane resets to a new session.`)) {
      return;
    }
    const body = provider ? {provider} : {};
    if (where === 'laptop') body.where = 'laptop';
    else if (where === 'server') body.where = '';
    const d = await this._post('/api/agent/new', body);
    if (S.dead || !d || d.error) return;
    this._wipe(); this._remember(d); this._paint(d);
    this._restream();
  },

  /* Ghost mode (panes/ghost.py; "basically like incognito mode"). On starts a new
     ghost chat; the chat it replaces stays saved in History. Off deletes the ghost chat and starts a
     saved one: what was said while it was on is never kept. */
  async _ghostMode(on) {
    const S = this._s, d = S.snap || S.last || {}, had = this._started(d);
    if (!on && had &&
        !confirm('Turn ghost mode off?\n\nThis ghost chat is deleted for good and a new, saved chat starts.')) return;
    const r = await this._post('/api/agent/new', {ghost: !!on, provider: d.provider || ''});
    if (S.dead || !r || r.error) return;
    this._wipe(); this._remember(r); this._paint(r);
    this._restream();
    WB.toast(on ? 'ghost mode on · this chat is not saved' + (had ? ' · the last one is in History' : '')
                : 'ghost mode off · the ghost chat was deleted');
  },

  _ghostInfo() {
    if (confirm('Ghost mode is on.\n\nThis chat is not saved, and other agents cannot see it. ' +
                'It is deleted when you turn ghost mode off, start a new chat or end it, ' +
                'or after 12 hours with no tab showing it.\n\nTurn ghost mode off now?')) this._ghostMode(false);
  },

  async _resume(sid, fork, provider) {
    if (!sid) return;
    const d = await this._post('/api/agent/resume',
      {session_id: sid, fork: !!fork, provider: provider || ''});
    if (this._s.dead || !d || d.error) return;
    if (d && d.open_in) return this._showOpen(d);
    this._wipe(); this._remember(d); this._paint(d);
    this._restream();
    this._s.handoffAt = 0; this._handoffFetch();   // the picker's "new chat" rows, before it opens
    WB.toast((fork ? 'forked ' : 'resumed ') + String(sid).slice(0, 8));
  },

  /* The conversation is already open in another pane ("it should put me in that pane and not give an
     error"): bring that pane forward. Its cell may be in this window (WB.showAgent), the phone's deck, or nowhere
     here (another tab or window); then this pane adopts the key the way Ops > Agents does. */
  _showOpen(d) {
    this._closePanel();
    if (window.WBphone && WBphone.goTo && WBphone.goTo(d.open_in)) return;
    if (WB.showAgent(d.open_in)) { WB.toast('already open · ' + (d.name || 'that pane')); return; }
    try { localStorage.setItem('wb-agent-adopt', JSON.stringify({session: d.open_in, project: d.project || WB.project,
      targetSlot: WB.windowSlot, at: Date.now()})); } catch (_) {}
    WB.goTo('agent', d.project || WB.project);
  },

  async _close() {
    const closedKey = this._s.key;
    const d = await this._post('/api/agent/close', {});
    if (this._s.dead || !d || d.error) return;
    this._wipe(); WB.toast('session ended');
    if (document.documentElement.classList.contains('phone-shell') && window.WBphone && WBphone.onClosed) {
      WBphone.onClosed(closedKey);
      return;
    }
    await this._reload();
  },
};
