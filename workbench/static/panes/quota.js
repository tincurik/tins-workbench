/* Usage & Provider Health pane (Wave 4B overhaul: 2,502 -> ~280 LOC).
   Clean, fast, provider-agnostic cards rendered dynamically from GET /api/providers/health
   with 1-click Test Ping, Heal / Reset, Refresh, and Stuck Session recovery. */
WB.registerPane('quota', {
  full: false,

  STATUS_META: {
    healthy: {label: 'Healthy', cls: 'st-healthy'},
    stale: {label: 'Stale', cls: 'st-stale'},
    timeout: {label: 'Timeout', cls: 'st-timeout'},
    auth_needed: {label: 'Auth Needed', cls: 'st-auth'},
    offline: {label: 'Offline', cls: 'st-offline'},
    not_installed: {label: 'Not installed', cls: 'st-offline'},
  },

  async mount(root) {
    const el = WB.el;
    this._root = root;
    this._dead = false;
    this._data = null;
    this._gen = 0;
    this._healT = null;
    this._guest = !!(window.WB && WB.guest);
    this._busy = {};
    this._notes = {};
    root.classList.add('quota', 'uph');

    this._updated = el('span', {class: 'uph-updated'}, '');
    this._refreshAllBtn = el('button', {
      type: 'button', class: 'uph-btn uph-btn-ghost',
      onclick: () => this._load(true),
    }, 'Refresh');
    const head = el('div', {class: 'uph-head'},
      el('div', {class: 'uph-title-wrap'},
        el('h2', {class: 'uph-title'}, this._guest ? 'Limits' : 'Usage & Provider Health'),
        this._updated),
      this._refreshAllBtn);

    this._grid = el('div', {class: 'uph-grid', role: 'list', 'aria-label': 'Providers'});
    this._stuckBox = el('section', {class: 'uph-stuck', hidden: true});
    this._deskBox = this._guest ? null : this._buildDesk();
    root.replaceChildren(...[head, this._grid, this._stuckBox, this._deskBox].filter(Boolean));

    this._vis = () => { if (!document.hidden && !this._dead) this._load(false); };
    document.addEventListener('visibilitychange', this._vis);
    const pulse = !this._guest && (window.WBpulse || (window.WB && WB.pulse));
    this._lastAgents = pulse && pulse.last() ? Number(pulse.last().agents_count) || 0 : 0; this._lastLoadAt = 0;
    this._off = pulse ? pulse.on('agents_rev', d => {
      const cur = Number(d && d.agents_count) || 0, done = cur < this._lastAgents; this._lastAgents = cur;
      if (done && !document.hidden && !this._dead && Date.now() - this._lastLoadAt > 5000) this._load(false);
    }) : null;
    this._timer = setInterval(this._vis, 60000);
    await this._load(false);
  },

  unmount() { this._dead = true; clearInterval(this._timer); clearTimeout(this._healT); if (this._off) this._off(); if (this._vis) document.removeEventListener('visibilitychange', this._vis); },

  _barColor(pct) {
    if (pct == null || !isFinite(pct)) return 'var(--faint)';
    return pct >= 85 ? 'var(--loss)' : pct >= 60 ? 'var(--yel)' : 'var(--gain)';
  },

  _dur(s) {
    const n = Math.max(0, Math.round(+s || 0));
    return n < 90 ? n + 's' : n < 5400 ? Math.round(n / 60) + 'm' : (n / 3600).toFixed(1) + 'h';
  },

  async _load(refresh) {
    if (this._dead) return;
    const g = ++this._gen;
    this._lastLoadAt = Date.now();
    this._refreshAllBtn.disabled = true;
    try {
      if (this._guest) return await this._loadGuest(g);
      if (refresh) {
        await Promise.allSettled([
          WB.get('/api/quota/bars', {refresh: 1}, {quiet: true}),
          WB.get('/api/gemini_usage/bar', {refresh: 1}, {quiet: true}),
          WB.get('/api/openai_bridge/usage', {refresh: 1}, {quiet: true}),
        ]);
        if (this._dead || g !== this._gen) return;
      }
      const d = await WB.get('/api/providers/health', null, {quiet: true});
      if (this._dead || g !== this._gen) return;
      if (!d || d.error) {
        if (!this._data) this._grid.replaceChildren(WB.el('div', {class: 'warn'}, (d && d.error) || 'Could not load provider health.'));
        return;
      }
      this._data = d;
      this._paint();
    } catch (e) {
      if (!this._dead && g === this._gen && !this._data)
        this._grid.replaceChildren(WB.el('div', {class: 'warn'}, (e && e.message) || 'Could not load provider health.'));
    } finally {
      if (!this._dead && g === this._gen) this._refreshAllBtn.disabled = false;
    }
  },

  async _loadGuest(gen) {
    const [cl, gm, oa] = await Promise.allSettled([
      WB.get('/api/quota/bars', null, {quiet: true}),
      WB.get('/api/gemini_usage/bar', null, {quiet: true}),
      WB.get('/api/openai_bridge/usage', null, {quiet: true}),
    ]);
    if (this._dead || (gen != null && gen !== this._gen)) return;
    const provs = [];
    const g = gm.status === 'fulfilled' ? gm.value : null;
    if (g && (g.ok || (g.lent && g.lent.ok))) {
      const src = g.ok ? g : g.lent;
      const f = src.five || {}, w = src.week || {};
      provs.push({
        provider: 'google', label: 'Gemini', status: src.stale ? 'stale' : 'healthy', plan: 'Quota',
        pct_used: f.used_pct != null ? f.used_pct : w.used_pct,
        pct_5h: f.used_pct, pct_week: w.used_pct,
        reset_5h_at: f.resets_at || null, reset_week_at: w.resets_at || null,
        reset_at: f.resets_at || w.resets_at || null, reset_in: '', burn_rate: '', last_error: '',
      });
    }
    const c = cl.status === 'fulfilled' ? cl.value : null;
    if (c && c.simple && c.simple.week) {
      const ss = c.simple.session || {}, wk = c.simple.week || {};
      provs.push({
        provider: 'anthropic', label: 'Claude', status: c.stale ? 'stale' : 'healthy', plan: 'Quota',
        pct_used: wk.pct, pct_5h: ss.pct != null ? ss.pct : null,
        pct_week: wk.pct,
        reset_5h_at: ss.resets_at || null, reset_week_at: wk.resets_at || null,
        reset_at: wk.resets_at || ss.resets_at || null, reset_in: '', burn_rate: '', last_error: '',
      });
    }
    const o = oa.status === 'fulfilled' ? oa.value : null;
    const ow = o && Array.isArray(o.windows) ? o.windows : [];
    if (ow.length) {
      provs.push({
        provider: 'openai', label: 'Codex', status: o.stale ? 'stale' : 'healthy', plan: 'Quota',
        pct_used: ow[0].pct, pct_5h: null, pct_week: null,
        reset_at: ow[0].resets_at || null, reset_in: '', burn_rate: '', last_error: '',
      });
    }
    this._data = {now: Date.now() / 1000, providers: provs, stuck_sessions: []};
    this._paint();
  },

  _setNote(key, msg, ok) {
    this._notes[key] = {msg, ok, at: Date.now()};
    this._paint();
  },

  async _ping(name) {
    if (this._busy[name]) return;
    this._busy[name] = 'ping';
    this._paint();
    try {
      const r = await WB.post(`/api/providers/${encodeURIComponent(name)}/ping`, {});
      if (this._dead) return;
      if (r && r.health && this._data && Array.isArray(this._data.providers)) {
        const i = this._data.providers.findIndex(p => p.provider === name);
        if (i >= 0) this._data.providers[i] = r.health;
      }
      const txt = r && r.ok
        ? `✓ Healthy (${r.latency_ms || 0} ms)`
        : `✕ ${(r && r.error) || 'Ping failed'}`;
      this._setNote(name, txt, !!(r && r.ok));
    } catch (e) {
      if (!this._dead) this._setNote(name, '✕ ' + (e && e.message || 'Ping error'), false);
    } finally {
      delete this._busy[name];
      if (!this._dead) this._paint();
    }
  },

  async _heal(name) {
    if (this._busy[name]) return;
    this._busy[name] = 'heal';
    this._paint();
    try {
      const r = await WB.post(`/api/providers/${encodeURIComponent(name)}/heal`, {});
      if (this._dead) return;
      if (r && r.health && this._data && Array.isArray(this._data.providers)) {
        const i = this._data.providers.findIndex(p => p.provider === name);
        if (i >= 0) this._data.providers[i] = r.health;
      }
      const detail = (r && Array.isArray(r.actions) && r.actions.length) ? r.actions.join(' · ') : 'reset complete';
      this._setNote(name, (r && r.ok ? '✓ Healed: ' : '✕ ') + detail, !!(r && r.ok));
      clearTimeout(this._healT);
      this._healT = setTimeout(() => { if (!this._dead) this._load(false); }, 1500);
    } catch (e) {
      if (!this._dead) this._setNote(name, '✕ ' + (e && e.message || 'Heal failed'), false);
    } finally {
      delete this._busy[name];
      if (!this._dead) this._paint();
    }
  },

  async _refreshOne(name) {
    if (this._busy[name]) return;
    this._busy[name] = 'refresh';
    this._paint();
    try {
      await this._load(true);
      if (!this._dead) this._setNote(name, '✓ Refreshed', true);
    } finally {
      delete this._busy[name];
      if (!this._dead) this._paint();
    }
  },

  async _healSession(s) {
    const k = 'sess:' + s.key;
    if (this._busy[k]) return;
    this._busy[k] = true;
    this._paint();
    try {
      const r = await WB.post(`/api/providers/session/${encodeURIComponent(s.key)}/heal`, {key: s.key});
      if (this._dead) return;
      if (r && r.ok) WB.toast(`Healed ${s.name || s.key}`);
      await this._load(false);
    } catch (e) {
      if (!this._dead) WB.toast('Heal failed: ' + (e && e.message || e));
    } finally {
      delete this._busy[k];
      if (!this._dead) this._paint();
    }
  },

  _fmtReset(rel, at) {
    const nAt = at != null && isFinite(Number(at)) && Number(at) > 0 ? Number(at) : null;
    let cd = rel || '';
    if (!cd && nAt) {
      const h = Math.max(0, (nAt - Date.now() / 1000) / 3600);
      cd = h >= 24 ? (h / 24).toFixed(1) + 'd' : h >= 1 ? h.toFixed(1) + 'h' : Math.max(1, Math.round(h * 60)) + 'm';
    }
    if (!nAt) return cd || '';
    const d = new Date(nAt * 1000);
    const pad = n => String(n).padStart(2, '0');
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    const diffH = (nAt - Date.now() / 1000) / 3600;
    const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
    const when = diffH < 24 ? hm : diffH < 168 ? `${days[d.getDay()]} ${hm}` : `${pad(d.getDate())}-${pad(d.getMonth() + 1)}`;
    return cd ? `${cd} (${when})` : when;
  },

  _card(p) {
    const el = WB.el;
    const st = this.STATUS_META[p.status] || this.STATUS_META.offline;
    const busy = this._busy[p.provider];
    const pct = p.pct_used != null && isFinite(p.pct_used) ? Math.max(0, Math.min(100, Number(p.pct_used))) : null;
    const f5 = p.pct_5h != null && isFinite(Number(p.pct_5h)), fw = p.pct_week != null && isFinite(Number(p.pct_week));
    const pctLabel = f5 && fw
      ? `${Math.round(Number(p.pct_5h))}% 5h · ${Math.round(Number(p.pct_week))}% wk`
      : pct != null ? `${Math.round(pct)}%` : '—';
    const note = this._notes[p.provider];
    const showNote = note && (Date.now() - note.at < 30000);

    const r5 = this._fmtReset(p.reset_5h, p.reset_5h_at);
    const rw = this._fmtReset(p.reset_week, p.reset_week_at);
    const rSingle = this._fmtReset(p.reset_in, p.reset_at);
    const resetLines = [];
    if (r5 && rw) {
      resetLines.push(el('span', {class: 'uph-reset-item'}, el('em', {}, '5h '), r5));
      resetLines.push(el('span', {class: 'uph-reset-item'}, el('em', {}, 'wk '), rw));
    } else if (r5 || rw || rSingle) {
      resetLines.push(el('span', {class: 'uph-reset-item'}, r5 || rw || rSingle));
    } else {
      resetLines.push(el('span', {class: 'uph-reset-item'}, '—'));
    }

    const metrics = el('div', {class: 'uph-metrics'},
      el('div', {class: 'uph-stat'},
        el('span', {class: 'uph-k'}, 'Used'),
        el('b', {class: 'uph-v'}, pctLabel)),
      el('div', {class: 'uph-stat'},
        el('span', {class: 'uph-k'}, 'Burn rate'),
        el('b', {class: 'uph-v'}, p.burn_rate || '—')),
      el('div', {class: 'uph-stat uph-stat-resets'},
        el('span', {class: 'uph-k'}, 'Resets'),
        el('div', {class: 'uph-resets'}, ...resetLines)));

    const bar = el('div', {class: 'uph-bar', role: 'progressbar',
      'aria-valuenow': pct != null ? String(Math.round(pct)) : '0', 'aria-valuemin': '0', 'aria-valuemax': '100'},
      el('i', {style: {width: (pct != null ? pct : 0) + '%', background: this._barColor(pct)}}));

    const acts = this._guest ? null : el('div', {class: 'uph-acts'},
      el('button', {
        type: 'button', class: 'uph-btn', disabled: !!busy, 'data-act': 'ping',
        onclick: () => this._ping(p.provider),
      }, busy === 'ping' ? 'Pinging…' : 'Test Ping'),
      el('button', {
        type: 'button', class: 'uph-btn uph-btn-heal', disabled: !!busy, 'data-act': 'heal',
        onclick: () => this._heal(p.provider),
      }, busy === 'heal' ? 'Healing…' : 'Heal / Reset'),
      el('button', {
        type: 'button', class: 'uph-btn uph-btn-ghost', disabled: !!busy, 'data-act': 'refresh',
        onclick: () => this._refreshOne(p.provider),
      }, busy === 'refresh' ? '…' : 'Refresh'));

    return el('article', {class: 'uph-card ' + st.cls, role: 'listitem', 'data-provider': p.provider},
      el('div', {class: 'uph-card-h'},
        el('div', {class: 'uph-card-id'},
          el('strong', {class: 'uph-name'}, p.label || p.provider),
          p.plan && p.plan !== p.label ? el('span', {class: 'uph-plan'}, p.plan) : null),
        el('span', {class: 'uph-pill ' + st.cls}, el('i', {'aria-hidden': 'true'}), st.label)),
      bar,
      metrics,
      p.last_error ? el('div', {class: 'uph-err', title: p.last_error, ...(p.status === 'not_installed'      // an install line, not an error
        ? {style: {background: 'none', borderColor: 'var(--line)', color: 'var(--dim)'}} : {})}, p.last_error) : null,
      showNote ? el('div', {class: 'uph-note ' + (note.ok ? 'ok' : 'bad')}, note.msg) : null,
      acts);
  },

  _buildDesk() {
    const el = WB.el;
    this._lightsHint = el('span', {class: 'uph-k'}, '');
    const mk = (st, lbl) => el('button', {
      type: 'button', class: 'uph-btn uph-btn-ghost uph-desk-btn', 'data-lights': st,
      onclick: () => this._setLights(st),
    }, lbl);
    this._lightsBtns = [mk('on', 'On'), mk('off', 'Off')];
    return el('div', {class: 'uph-desk', 'aria-label': 'Desk controls'},
      el('span', {class: 'uph-desk-l'}, 'KB+M Lights', this._lightsHint),
      el('div', {class: 'uph-desk-acts'}, ...this._lightsBtns));
  },

  async _setLights(state) {
    if (this._dead) return;
    this._lightsBtns.forEach(b => { b.disabled = true; b.classList.toggle('on', b.dataset.lights === state); });
    this._lightsHint.textContent = state === 'off' ? 'Turning off…' : 'Turning on…';
    try {
      const r = await WB.post('/api/desk/lights', {state}, {quiet: true});
      if (!this._dead) this._lightsHint.textContent = r && r.ok ? (state === 'off' ? 'Off' : 'On') : (r && r.error || 'Failed');
    } catch (e) {
      if (!this._dead) this._lightsHint.textContent = e && e.message || 'Failed';
    } finally {
      if (!this._dead) this._lightsBtns.forEach(b => { b.disabled = false; });
    }
  },

  _paint() {
    const el = WB.el, d = this._data || {providers: [], stuck_sessions: []};
    if (d.now) {
      this._updated.textContent = 'Updated ' + new Date(d.now * 1000).toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit', second: '2-digit'});
    }
    const provs = d.providers || [];
    this._grid.replaceChildren(...(provs.length
      ? provs.map(p => this._card(p))
      : [el('div', {class: 'uph-empty'}, 'No providers configured.')]));

    const stuck = this._guest ? [] : (d.stuck_sessions || []);
    this._stuckBox.hidden = !stuck.length;
    if (stuck.length) {
      this._stuckBox.replaceChildren(
        el('div', {class: 'uph-stuck-h'},
          el('strong', {}, `Stuck / Timed-Out Sessions (${stuck.length})`),
          el('span', {class: 'uph-k'}, '1-click recover without terminal')),
        el('div', {class: 'uph-stuck-list'}, ...stuck.map(s => {
          const busy = !!this._busy['sess:' + s.key];
          return el('div', {class: 'uph-stuck-row', 'data-session-key': s.key},
            el('div', {class: 'uph-stuck-main'},
              el('div', {class: 'uph-stuck-top'},
                el('strong', {}, s.name || s.key),
                el('span', {class: 'uph-plan'}, s.provider_label || s.provider || ''),
                s.elapsed_s ? el('span', {class: 'uph-k'}, this._dur(s.elapsed_s)) : null),
              el('div', {class: 'uph-err'}, s.error || 'timed out')),
            el('div', {class: 'uph-stuck-acts'},
              el('button', {
                type: 'button', class: 'uph-btn uph-btn-ghost',
                onclick: () => { if (s.url) location.hash = s.url.replace(/^\/?#/, ''); },
              }, 'Open'),
              el('button', {
                type: 'button', class: 'uph-btn uph-btn-heal', disabled: busy,
                onclick: () => this._healSession(s),
              }, busy ? 'Healing…' : 'Heal Session')));
        })));
    } else {
      this._stuckBox.replaceChildren();
    }
  },
});
