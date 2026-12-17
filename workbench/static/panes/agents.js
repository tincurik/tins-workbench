/* Agents (no longer an Ops tab, the owner passed it 03-11; #workspace/agents still opens it for drop and the machine-wide stop) — the live agents. One row per session the server holds: state dot,
   where it runs, what it was last doing, model, context, cost. Refreshes
   every 3s while mounted. Visual first: the dot and the bar carry the state;
   the words are what the agent is doing. */
WB.registerPane('agents', {
  full: false,
  async mount(root) {
    this._dead = false; this._gen = 0; this._cards = null; this._othersSig = null;
    const el = WB.el;
    this._root = root;
    const head = el('div', {class: 'row', style: {gap: '10px', alignItems: 'baseline',
      marginBottom: '10px'}},
      el('div', {style: {fontSize: '15px', fontWeight: 600}}, 'Agents'),
      el('span', {class: 'faint', id: 'opsSum', style: {fontSize: '12px'}}, ''),
      el('span', {class: 'grow'}));
    const list = el('div', {class: 'col', style: {gap: '6px'}});
    this._peers = el('div', {class: 'row', style: {gap: '8px', marginBottom: '8px'}, hidden: true});
    // One quiet line: what the model allowlist keeps out of every picker.
    this._hidden = el('div', {class: 'faint mono', 'data-models-hidden': '',
      style: {fontSize: '10.5px', marginBottom: '8px', overflow: 'hidden',
              textOverflow: 'ellipsis', whiteSpace: 'nowrap'}, hidden: true});
    // Other agent processes: every claude / codex / agy CLI on the machine this server does not host.
    this._oth = el('div', {class: 'col ops-others', style: {gap: '6px', marginTop: '16px'}});
    root.append(head, this._peers, this._hidden, list, this._oth);
    this._list = list; this._sum = head.querySelector('#opsSum');
    const tick = async () => {
      if (this._dead) return;
      const g = ++this._gen;
      try {
        const d = await WB.get('/api/ops/agents');
        if (this._dead || g !== this._gen || !d || d.error || WB.selecting(root)) return;
        this._draw(d);
      } catch (e) { console.error(e); }
    };
    await tick();
    if (this._dead) return;
    const pulse = window.WBpulse || (window.WB && WB.pulse);
    this._onVis = () => { if (!document.hidden && !this._dead) tick(); };
    document.addEventListener('visibilitychange', this._onVis);
    this._off = pulse ? pulse.on('agents_rev', this._onVis) : null;
    this._t = this._off ? null : setInterval(this._onVis, 3000);
  },
  unmount() { this._dead = true; clearInterval(this._t); clearTimeout(this._armT); if (this._off) this._off(); if (this._onVis) document.removeEventListener('visibilitychange', this._onVis); },

  _draw(d) {
    const el = WB.el, list = this._list;
    const peers = (d.host && d.host.peers) || [];
    WB.clear(this._peers);
    this._peers.hidden = !peers.length;
    peers.forEach(peer => {
      if (!peer || !/^https?:\/\//.test(peer.url || '')) return;
      this._peers.append(el('a', {href: peer.url + '/#workspace/agent',
        target: '_blank', rel: 'noopener noreferrer', class: 'mini',
        title: 'Open ' + (peer.name || peer.url) + ' Workbench; sign in on that host'}, (peer.name || peer.url) + ' ↗'));
    });
    if (d.token) this._token = d.token;
    const mh = d.models_hidden || {};
    this._hidden.hidden = !(mh.count || mh.error);
    this._hidden.textContent = mh.error ? 'model allowlist: ' + mh.error
      : `${mh.count} model${mh.count === 1 ? '' : 's'} hidden by the allowlist: ` +
        (mh.models || []).map(m => m.name).join(', ');
    this._hidden.title = (mh.models || []).map(m => `${m.provider} · ${m.value}`).join('\n') +
      '\nadd an id to ' + (mh.file || 'workbench/models.allow.json') + ' to offer it';
    // A card is rebuilt only when its row changed beyond the clocks (elapsed, idle): a button under the pointer is
    // never replaced by a beat with nothing new (probe_user_journey.py shift check, 25-10).
    const prevCards = this._cards || new Map(), nextCards = new Map(), nodes = [];
    // A pane mounted with nothing asked leaves a 0-turn session; on the phone's Chats they were 23 of 24 rows
    // (audit 2026-10-04). Hidden unless running; the summary line still counts every session.
    const rows = (d.agents || []).filter(r => r.turns > 0 || r.running).sort((a, b) =>
      (b.running - a.running) || (b.alive - a.alive) || (b.touched || 0) - (a.touched || 0));
    const live = rows.filter(r => r.alive).length, run = rows.filter(r => r.running).length;
    const all = (d.agents || []).length;
    this._sum.textContent = all
      ? `${run} running · ${live} warm · ${all} sessions${all > rows.length ? ` (${all - rows.length} empty hidden)` : ''} · ${d.machine || ''}`
      : (d.disabled ? 'agents are disabled on this server' : 'no sessions on ' + (d.machine || 'this machine'));
    const ago = s => s < 60 ? s + 's' : Math.round(s / 60) < 60 ? Math.round(s / 60) + 'm' : Math.round(s / 3600) + 'h';
    const whatOf = r => r.running
      ? (r.last_kind === 'tool' ? r.last_text : 'thinking…') + (r.elapsed ? '  · ' + WB.fmt.dur(r.elapsed) : '')
      : r.signoff ? r.signoff : r.alive ? 'idle ' + ago(r.idle_s || 0) : 'stopped';
    rows.forEach(r => {
      const sig = JSON.stringify({...r, elapsed: 0, idle_s: 0}), old = prevCards.get(r.key);
      if (old && old.sig === sig && old.node.isConnected !== false) {
        const w = old.node.querySelector('.agents-what'); if (w) w.textContent = whatOf(r);
        nextCards.set(r.key, old); nodes.push(old.node); return;
      }
      const color = r.running ? '#74c991' : r.alive ? 'var(--dim)' : 'var(--faint)';
      const dot = el('span', {class: r.running ? 'cc-wait' : '', style: {width: '8px', height: '8px',
        borderRadius: '50%', background: color, flex: '0 0 auto', marginTop: '6px'}});
      const compactWin = Number(r.autocompact_effective) || 0;
      const ctxWin = compactWin > 0 ? Math.min(compactWin, r.ctx_window || compactWin) : r.ctx_window;
      const pct = ctxWin ? Math.min(100, Math.round(100 * (r.ctx_used || 0) / ctxWin)) : 0;
      const denominator = compactWin > 0 ? 'autocompact limit' : 'model window';
      const bar = el('div', {title: `context ${WB.fmt.n(r.ctx_used)} / ${WB.fmt.n(ctxWin)} (${denominator})`,
        style: {height: '3px', borderRadius: '2px', background: 'var(--sunk)', marginTop: '6px',
          overflow: 'hidden'}},
        el('div', {style: {width: pct + '%', height: '100%',
          background: pct > 80 ? 'var(--loss)' : pct > 50 ? 'var(--a)' : 'var(--gain)'}}));
      const title = r.name || r.title || '(untitled)';
      /* The name other sessions use to message this one. It appeared nowhere in
         the console before, so a cross-session message read as an unknown
         process (2026-09-05). Shown as a chip so a peer name always resolves to
         a row you can see. */
      const peer = r.peer ? el('span', {class: 'chip', style: {flex: '0 0 auto'},
        title: 'other sessions message this one as "' + r.peer + '"'}, r.peer) : null;
      /* Held by an agent host (keeper.py): a server restart, a code change to
         server.py included, leaves this turn running. A live row without it
         runs straight under the server and ends with it. */
      const kept = r.keeper ? el('span', {class: 'chip agents-kept', style: {flex: '0 0 auto'},
        title: 'kept: an agent host holds this session, so it survives a server restart'}, 'kept') : null;
      const what = whatOf(r);
      // x: drop this session from the server (never one mid-turn)
      const drop = r.running ? null : el('button', {class: 'mini agents-drop', title: 'drop this session',
        style: {padding: '0 5px', lineHeight: 1.2, borderColor: 'transparent',
          background: 'none', color: 'var(--faint)', flex: '0 0 auto'},
        onclick: async e => { e.stopPropagation();
          try {
            const x = await WB.post('/api/ops/drop', {key: r.key, token: this._token});
            if (!this._dead && x && !x.error) this._draw(x);
          } catch (_) { WB.toast('drop failed'); } }}, '×');
      const card = el('div', {class: 'card', style: {padding: '9px 12px', display: 'flex',
        gap: '10px', alignItems: 'flex-start', cursor: 'pointer'},
        title: 'open THIS conversation in the agent pane',
        // The key, not just the project: without it the click landed on
        // whatever session that cell happened to hold, which on a phone —
        // different origin, different localStorage — is never the one you
        // tapped. Parking it is what makes the phone a second view of a
        // running conversation rather than the start of a rival one.
        onclick: () => { try { localStorage.setItem('wb-agent-adopt', JSON.stringify({
            session: r.key, project: r.project, targetSlot: WB.windowSlot, at: Date.now()
          })); } catch (_) {}
          WB.goTo('agent', r.project); }},
        dot,
        el('div', {style: {flex: '1 1 auto', minWidth: 0}},
          el('div', {class: 'row agents-head', style: {gap: '8px', flexWrap: 'nowrap', minWidth: 0}},
            el('span', {class: 'agents-title', style: {fontWeight: 600, minWidth: 0, overflow: 'hidden',
              textOverflow: 'ellipsis', whiteSpace: 'nowrap'}}, title),
            el('span', {class: 'mono faint', style: {fontSize: '10.5px', flex: '0 0 auto'}}, r.project),
            peer || '',
            kept || '',
            el('span', {class: 'grow'}),
            el('span', {class: 'mono faint', style: {fontSize: '10.5px', flex: '0 0 auto'}},
              [r.model, r.mode === 'bypassPermissions' ? 'no prompts' : r.mode].filter(Boolean).join(' · '))),
          el('div', {class: 'faint agents-what', style: {fontSize: '12px', marginTop: '2px', overflow: 'hidden',
            textOverflow: 'ellipsis', whiteSpace: 'nowrap'}}, what),
          bar,
          el('div', {class: 'row mono faint', style: {gap: '12px', fontSize: '10.5px', marginTop: '5px'}},
            el('span', {}, (r.turns || 0) + ' turns'),
            el('span', {}, (r.n_tools || 0) + ' tools'),
            el('span', {}, pct + '% ctx'),
            el('span', {title: 'Its share of the meter, in real money at this window\'s rate'},
              r.cost == null ? 'unpriced' : WB.eurText(r.cost, r.provider)),
            r.queued ? el('span', {style: {color: 'var(--a)'}}, r.queued + ' queued') : null)),
        drop);
      nextCards.set(r.key, {sig, node: card}); nodes.push(card);
    });
    this._cards = nextCards;
    if (nodes.length !== list.children.length || nodes.some((n, i) => list.children[i] !== n)) list.replaceChildren(...nodes);
    this._others(d.others);
  },

  /* Other agent processes (2026-10-05; "I cant see it in ops/agents ?").
     Every agent CLI on the machine this server does not host: a `claude -p` worker, a
     `codex exec`, a burn, another Workbench's sessions, a terminal. panes/_workers.py scans
     on a background thread; /api/ops/agents carries its last result as `others`. Stop arms
     on the first tap and acts on the second; the arm survives the 3 s redraw. */
  _others(o) {
    const el = WB.el, box = this._oth;
    if (!box) return;
    /* The rows' clocks (age, cpu, rss) change every beat; the buttons must not be replaced under a pointer, so the
       box is rebuilt only when the set of processes, their summary or the armed stop changes, and the clocks are
       patched in place (probe_user_journey.py shift check, 25-10). */
    const mb = b => b >= 2 ** 30 ? (b / 2 ** 30).toFixed(1) + ' GB' : Math.round(b / 2 ** 20) + ' MB';
    const armedNow = this._armedPid && this._armedPid.until > Date.now() ? this._armedPid.pid : 0;
    const sig = JSON.stringify([o && o.counts, o && o.error, o && o.rows == null,
      ((o && o.rows) || []).map(r => [r.pid, r.started, r.kind, r.stoppable, r.label, r.model, r.effort, r.via, r.run && r.run.run]),
      armedNow]);
    if (sig === this._othersSig && box.childNodes.length) {
      this._lastOthers = o;
      ((o && o.rows) || []).forEach(r => {
        const c = box.querySelector('.ops-worker[data-pid="' + r.pid + '"]'); if (!c) return;
        const set = (f, v) => { const n = c.querySelector('[data-f="' + f + '"]'); if (n) n.textContent = v; };
        set('age', WB.fmt.dur(r.age_s)); set('cpu', r.cpu == null ? '–%' : r.cpu + '%'); set('rss', mb(r.rss || 0));
      });
      return;
    }
    this._othersSig = sig;
    WB.clear(box);
    const n = (o && o.counts) || {};
    const sum = !o ? '' : o.rows == null ? (o.error ? 'scan failed: ' + o.error : 'scanning…')
      : `${n.here || 0} hosted · ${n.headless || 0} headless · ${n.elsewhere || 0} elsewhere` +
        (n.terminal ? ` · ${n.terminal} in terminals` : '');
    box.append(el('div', {class: 'row', style: {gap: '10px', alignItems: 'baseline', flexWrap: 'wrap'}},
      el('div', {style: {fontSize: '13px', fontWeight: 600}}, 'Other agent processes'),
      el('span', {class: 'faint ops-others-sum', style: {fontSize: '12px'},
        title: o && o.scan_ms != null ? `machine scan ${o.scan_ms} ms${o.age_s != null ? ', ' + o.age_s + 's ago' : ''}` : ''}, sum)));
    const rows = (o && o.rows) || [];
    if (o && o.rows && !rows.length) box.append(el('div', {class: 'faint', style: {fontSize: '12px'}},
      'none: every agent process on this machine is a session above'));
    const color = {headless: 'var(--a)', elsewhere: 'var(--dim)', terminal: 'var(--faint)'};
    const armed = this._armedPid && this._armedPid.until > Date.now() ? this._armedPid : null;
    rows.forEach(r => {
      const isArmed = armed && armed.pid === r.pid;
      const stop = !r.stoppable ? null : el('button', {class: 'mini ops-wstop' + (isArmed ? ' armed' : ''),
        title: `stop pid ${r.pid} and the ${Math.max(0, (r.members || 1) - 1)} process(es) under it`,
        style: {flex: '0 0 auto', alignSelf: 'center'},
        onclick: async e => {
          e.stopPropagation();
          const btn = e.currentTarget, a = this._armedPid;
          if (!(a && a.pid === r.pid && a.until > Date.now())) {
            this._armedPid = {pid: r.pid, until: Date.now() + 4000};
            btn.textContent = 'stop? sure'; btn.classList.add('armed');
            clearTimeout(this._armT);
            this._armT = setTimeout(() => { this._armedPid = null; this._others(this._lastOthers); }, 4000);
            return;
          }
          this._armedPid = null; clearTimeout(this._armT);
          btn.disabled = true; btn.textContent = 'stopping…';
          const reset = () => { if (btn.isConnected) { btn.disabled = false; btn.textContent = 'stop'; btn.classList.remove('armed'); } };
          try {
            const x = await WB.post('/api/ops/workers/stop', {token: this._token, pid: r.pid, started: r.started});
            WB.toast((x && (x.message || x.error)) || 'stop failed', 6000);
            if (!x || x.error) reset();
          } catch (_) { WB.toast('stop failed', 6000); reset(); }
        }}, isArmed ? 'stop? sure' : 'stop');
      const where = r.kind === 'elsewhere' ? 'Workbench ' + (r.where || '')
        : r.via_kind === 'here' ? 'a session here' : r.via ? 'agent pid ' + r.via : (r.launcher || '?');
      const model = [(r.model || '').replace(/^claude-/, ''), r.effort].filter(Boolean).join(' · ');
      const run = r.run ? el('a', {href: '#', title: 'run card: ' + r.run.title, style: {color: 'var(--a)'},
        onclick: e => { e.preventDefault(); e.stopPropagation();
          // runs.js takeFocus(): Runs opens scrolled to this card, flashed
          try { localStorage.setItem('wb.runs.focus', JSON.stringify({run: r.run.run, at: Date.now()})); } catch (_) {}
          WB.goTo('runs'); }}, 'run ↗') : null;
      box.append(el('div', {class: 'card ops-worker', 'data-pid': r.pid, 'data-kind': r.kind,
        style: {padding: '8px 12px', display: 'flex', gap: '10px', alignItems: 'flex-start'}},
        el('span', {title: r.kind, style: {width: '8px', height: '8px', borderRadius: '50%', flex: '0 0 auto',
          marginTop: '6px', background: color[r.kind] || 'var(--faint)'}}),
        el('div', {style: {flex: '1 1 auto', minWidth: 0}},
          el('div', {class: 'row', style: {gap: '8px', flexWrap: 'nowrap', minWidth: 0}},
            el('span', {class: 'chip', style: {flex: '0 0 auto'}, title: r.provider + (r.how ? ' ' + r.how : '')},
              {anthropic: 'claude', openai: 'codex', google: 'agy'}[r.provider] || r.provider),
            el('span', {style: {fontWeight: 600, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis',
              whiteSpace: 'nowrap'}, title: r.label + (r.sid ? '\nsession ' + r.sid : '')}, r.label),
            el('span', {class: 'grow'}),
            model ? el('span', {class: 'mono faint', style: {fontSize: '10.5px', flex: '0 1 auto', minWidth: 0,
              overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap'}}, model) : null),
          el('div', {class: 'row mono faint', style: {gap: '4px 12px', fontSize: '10.5px', marginTop: '4px',
            flexWrap: 'wrap'}},
            el('span', {title: r.kind}, where),
            r.unit && r.unit !== r.label ? el('span', {title: r.cwd}, r.unit) : null,
            el('span', {title: 'running for', 'data-f': 'age'}, WB.fmt.dur(r.age_s)),
            el('span', {title: 'CPU, share of the whole machine, the process and everything under it', 'data-f': 'cpu'},
              r.cpu == null ? '–%' : r.cpu + '%'),
            el('span', {title: `memory of ${r.members || 1} process(es)`, 'data-f': 'rss'}, mb(r.rss || 0)),
            el('span', {title: 'process id'}, 'pid ' + r.pid),
            run)),
        stop));
    });
    this._lastOthers = o;
  },
});
