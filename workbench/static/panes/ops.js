/* Ops — a host for the machine's own state: Usage (plan meters, forecasts,
   cost breakdown), Machines and Todo (the standing queue, and the box to add to it — user, 2026-09-05:
   "a todo subpage on my ops where i can see standing todos and i can easily
   add new todos myself"). The tab is remembered per browser;
   WB.goTo('quota' | 'hours' | 'todo') lands here. No Agents tab (The owner passed it, 03-11: the Agents page replaced it, 0.1% of
   his time last week); its restart, phone and clear buttons sit on this strip, the pane itself stays at #workspace/agents. */
WB.registerPane('ops', {
  full: false,
  TABS: [['quota', 'Usage', 'plan meters, when they run out, where the tokens went'],
         ['machines', 'Machines', 'every computer: temperatures, power, load, what is running'],
         // Maintenance and Time archived 2026-10-04 (The owner: "useless"); Time now sits at the bottom of Usage.
         // Restore by putting back ['maintenance', 'Maintenance', ...] / ['hours', 'Time', ...].
         // Recap archived 2026-09-14 (user: "lets archive the recap pane"); still at #recap
         ['todo', 'Todo', 'standing todos — add one here, an agent picks it up later']],
  // Watch, Log, Errors and Externals off ("i dont care about ops/ watch,log,errors,externals"); their code
  // below stays. Restore one by putting its row back:
  //   ['watch', 'Watch', 'the watcher: every invariant, green / amber / red, and what it fixed'],
  //   ['log', 'Log', 'who used the GPUs, models, network and Slurm, and when — one row each'],
  //   ['errors', 'Errors', 'server errors, newest first — from .workbench/logs/errors.jsonl'],
  //   ['externals', 'Externals', 'pages outside the panes: burn reports and the like'],
  // Externals ("put the link to it in ops/externals"): pages that live outside the
  // panes, served from the workspace. One row each: [title, url, what it is]. Rendered here, not a pane.
  EXTERNALS: [['Burn reports', '/api/board/file?rel=analysis/burns.html',
               'every burn: the pain points it worked on, what fixed them, what each fix really cost']],
  externals(root) {
    const el = WB.el;
    root.append(el('div', {class: 'ops-ext'}, ...this.EXTERNALS.map(([title, href, what]) =>
      el('a', {class: 'card', href, target: '_blank', rel: 'noopener'},
        el('b', {}, title + ' ↗'), el('span', {class: 'muted'}, what)))));
    return {unmount() { WB.clear(root); }};
  },
  async mount(root, ctx) {
    this._dead = false;
    const el = WB.el, key = 'wb.ops.tab';
    let cur = null; try { cur = localStorage.getItem(key); } catch (_) {}
    if (!this.TABS.some(t => t[0] === cur)) cur = this.TABS[0][0];
    root.classList.add('wb-host');
    const strip = el('div', {class: 'wb-tabs', role: 'tablist'});
    const host = el('div', {class: 'wb-tabhost'});
    const qrBox = el('div', {class: 'card ops-phone', hidden: true, style: {padding: '12px', margin: '10px 0 0', flex: '0 0 auto'}});
    this._qrBox = qrBox;
    root.append(strip, qrBox, host);
    const btns = new Map();
    this.TABS.forEach(([id, label, hint]) => {
      const b = el('button', {class: 'wb-tab', role: 'tab', title: hint || label,
        onclick: () => show(id)}, label);
      btns.set(id, b); strip.append(b);
    });
    // Auto-reload (workbench/autoreload.py): on/off and the last change it
    // landed. The shell polls /api/autoreload and fires `wb:autoreload`.
    // The runs dashboard and the maintenance worker restart themselves too
    // (tools/selfreload.py); each gets the same line after the server's.
    // On a phone the three lines sit under the tabs, one row each (app.css).
    strip.append(this._tools(qrBox));
    const live = el('span', {class: 'ops-live'});
    const daemons = el('span', {class: 'ops-daemons'});
    strip.append(el('div', {class: 'ops-status'}, live, daemons));
    const last = l => l ? ` · ${new Date(l.at * 1000).toLocaleTimeString([], {hour12: false})} ${l.kind} ` +
      `${l.outcome === 'ok' ? '✓' : '✗'} ${(l.files || []).map(f => f.split('/').pop()).join(', ')}` : '';
    const tip = l => `${l.kind} ${l.outcome}: ${(l.files || []).join(', ')}\n${l.detail || ''}` +
      (l.ms != null ? ` (${l.ms} ms)` : '');
    let paintSeen = '';
    const paint = d => {
      if (!d) return;
      // The shell re-sends the same snapshot every beat: paint only a change, and never under a held selection
      // (a text selection in the strip was dropped each beat; probe_user_journey.py, 25-10).
      const sig = JSON.stringify(d);
      if (sig === paintSeen || WB.selecting(strip)) return;
      paintSeen = sig;
      const l = d.last;
      // a daemon's notice rides in d.notice too; its own line turns red, not this one
      const mine = d.notice && !d.notice.daemon;
      const s = !d.on ? 'off' : d.waiting ? 'wait' : (mine || (l && l.outcome !== 'ok')) ? 'bad' : 'on';
      WB.clear(live);
      live.dataset.s = s;
      live.append(el('i'), d.on ? 'auto-reload on' : 'Auto-reload: off',
        d.waiting ? ` · restart waits: ${d.waiting.why}` : '', last(l));
      live.title = l ? tip(l) : 'no change applied since this server started';
      WB.clear(daemons);
      (d.daemons || []).forEach(x => {
        const xl = x.last, name = x.name === 'maintenance' ? 'worker' : x.name;
        // gone with a restart begun: its launcher is starting the new code
        const moving = !x.running && x.handing;
        const xs = moving ? 'wait' : !x.on || !x.running ? 'off' : x.notice ? 'bad' : x.waiting ? 'wait'
          : (xl && xl.outcome !== 'ok') ? 'bad' : 'on';
        daemons.append(el('span', {class: 'ops-live ops-daemon', 'data-s': xs, 'data-daemon': x.name,
          title: `${x.label}, pid ${x.pid}` + (!x.running ? ' (not running)' : '') + (xl ? '\n' + tip(xl) : '')},
          el('i'), moving ? `${name} restarting` : !x.running ? `${name} not running` : x.on ? name : `${name} off`,
          x.running && x.waiting ? ` · restart ${x.waiting.why}` : '', x.running ? last(xl) : ''));
      });
    };
    const onLive = e => paint(e.detail);
    window.addEventListener('wb:autoreload', onLive);
    this._live = () => window.removeEventListener('wb:autoreload', onLive);
    paint(WB.live);
    let sub = null, gen = 0, shown = null;
    /* Each tab keeps its place: going to Usage and back put Todo at the top ("bug scrolling todo pane", 31-10). A hand on the
       pane ends the wait for late content, so this can never pull him back (24-10).
       The places of the tabs not showing live in localStorage: a mount is a new instance of this pane, so a map on it was gone
       after another pane or a reload (blind review, 08-11). The tab showing has no entry: the shell's keepScroll holds its place. */
    const placesKey = 'wb.ops.tops.' + ((ctx && ctx.project) || '');
    let tops = {};
    try { tops = JSON.parse(localStorage.getItem(placesKey)) || {}; } catch (_) {}
    const backTo = (want, g) => {
      clearTimeout(this._backT);
      if (!want) return;
      let hand = false, n = 0;
      const stop = () => { hand = true; clearTimeout(this._backT); };
      ['wheel', 'touchstart', 'pointerdown'].forEach(k => host.addEventListener(k, stop, {once: true, passive: true}));
      const put = () => {
        if (hand || g !== gen || this._dead) return;
        if (host.scrollHeight >= want + host.clientHeight - 4) { host.scrollTop = want; return; }
        if (++n < 40) this._backT = setTimeout(put, 120);
      };
      this._backT = setTimeout(put);       // a mount on this tab (More > Todo): the shell's keepScroll then plays the tab it last saw; this tab's place wins
    };
    const show = async id => {
      const g = ++gen; clearTimeout(this._backT);
      if (shown) tops[shown] = host.scrollTop;
      const want = tops[id] || 0;
      delete tops[id];
      try { localStorage.setItem(placesKey, JSON.stringify(tops)); } catch (_) {}
      shown = id;
      if (sub) { sub.unmount(); sub = null; }
      WB.clear(host);
      btns.forEach((b, k) => b.setAttribute('aria-selected', String(k === id)));
      try { localStorage.setItem(key, id); } catch (_) {}
      const r = el('div', {class: 'wb-subroot'});
      host.append(r);
      let s;
      try {
        s = id === 'errors' ? this._errors(r) : id === 'log' ? this._log(r) : id === 'watch' ? this._watch(r) : id === 'externals' ? this.externals(r) : await WB.subpane(id, r);
      } catch (e) {
        if (g === gen && !this._dead) r.append(el('div', {class: 'faint'}, 'Could not load tab: ' + (e?.message || e)));
        return;
      }
      if (g !== gen || this._dead) { s && s.unmount(); return; }      // a faster click won, or the pane closed while it loaded
      sub = s;
      backTo(want, g);
    };
    this._sub = () => sub;
    await show(cur);
  },
  /* The buttons of the old Agents tab (user, 2026-09-07: "i need a server restart button somewhere in ops"; the phone link as a QR).
     Each asks for the token at its click: the server mints one per process. */
  _tools(qrBox) {
    const el = WB.el, token = async () => (await WB.get('/api/agent/state')).token;
    const sweep = el('button', {class: 'mini', title: 'drop every session whose process is gone', style: {flex: '0 0 auto'},
      onclick: async () => { try { const r = await WB.post('/api/ops/sweep', {token: await token()});
        if (r && !r.error) WB.toast((r.dropped || []).length + ' dropped'); } catch (_) { WB.toast('clear stopped failed'); } }},
      'clear stopped');
    /* Armed on the first click, acts on the second, like the stop button in Runs. It runs handover.py --all: every session
       comes back, the ones mid-turn are woken. This page reconnects by itself. */
    let armed = false;
    const resetRestart = () => { armed = false; restart.textContent = 'restart server'; restart.classList.remove('armed'); restart.disabled = false; };
    const restart = el('button', {class: 'mini ops-restart', title: 'restart the workbench server — every session is kept and resumed',
      style: {flex: '0 0 auto'},
      onclick: async () => {
        if (!armed) {
          armed = true; restart.textContent = 'restart? sure'; restart.classList.add('armed');
          clearTimeout(this._armT); this._armT = setTimeout(resetRestart, 4000);
          return;
        }
        clearTimeout(this._armT); armed = false;
        restart.textContent = 'restarting…'; restart.disabled = true;
        let r = null;
        try { r = await WB.post('/api/ops/restart', {token: await token(), port: location.port || 80}); } catch (_) {}
        if (!r || r.error) { resetRestart(); WB.toast((r && r.error) || 'restart failed'); return; }
        WB.toast(`restarting — ${r.sessions} session(s) kept, ${r.mid_turn} mid-turn will be woken`, 8000);
        clearTimeout(this._resetT); this._resetT = setTimeout(resetRestart, 30000);
      }}, 'restart server');
    /* The phone link as a QR. It carries the shared secret, so it is not on screen until asked for and it goes away again:
       hidden on a second click, when the pane is left, and after two minutes. */
    const phone = el('button', {class: 'mini ops-phone-btn', title: 'show the phone link as a QR code — it carries the shared secret',
      style: {flex: '0 0 auto'}, onclick: () => this._phone(qrBox, phone, token)}, 'phone');
    /* The session list left Ops with the Agents tab; dropping one session and stopping another CLI's process still live there. goTo would send 'agents' to the Agents page, so this is a real link to its address. */
    const sessions = el('a', {class: 'mini ops-sessions', href: '/#workspace/agents?solo=1', target: '_blank', rel: 'noopener', title: 'every session on the server: drop one, stop another CLI\'s process',
      style: {flex: '0 0 auto', display: 'inline-flex', alignItems: 'center', textDecoration: 'none', color: 'inherit'}}, 'sessions');
    restart.hidden = (WB.host || {}).can_restart === false;      // the route only restarts on Windows (handover.py)
    return el('div', {class: 'ops-tools'}, phone, sessions, restart, sweep);
  },
  /* Fetch the link and draw it. Nothing is cached in the page: leaving the pane clears it, so the secret is not sitting in a detached node. */
  async _phone(box, btn, token) {
    clearTimeout(this._qrT); clearTimeout(this._backT); clearTimeout(this._armT); clearTimeout(this._resetT);
    if (!box.hidden) { WB.clear(box); box.hidden = true; btn.classList.remove('on'); return; }
    const el = WB.el;
    let d = null;
    try { d = await WB.post('/api/ops/phone', {token: await token()}); } catch (_) {}
    if (this._dead || !box.hidden) return;   // the pane closed, or a second click drew it, while the link was on its way
    if (!d || d.error) { WB.toast((d && d.error) || 'could not build the link'); return; }
    WB.clear(box);
    box.hidden = false; btn.classList.add('on');
    const qr = el('div', {style: {background: '#fff', padding: '8px', borderRadius: '6px', lineHeight: 0, flex: '0 0 auto'}});
    if (d.svg) qr.innerHTML = d.svg; else qr.textContent = d.note || '';
    const url = el('div', {class: 'mono', style: {fontSize: '11px', wordBreak: 'break-all', userSelect: 'all', color: 'var(--dim)'}}, d.url);
    const copy = el('button', {class: 'mini', style: {marginTop: '6px', flex: '0 0 auto'},
      onclick: async () => { try { await navigator.clipboard.writeText(d.url);
        WB.toast('link copied'); } catch (_) { WB.toast('could not copy'); } }}, 'copy link');
    // the server sends the cookie's real lifetime (remote_access.COOKIE_MAX_AGE), in seconds
    const cookieLife = sec => {
      const d = Math.round(sec / 86400);
      if (!(d > 0)) return 'The cookie lasts a while; scan again when the phone asks.';
      const n = d % 365 === 0 ? [d / 365, 'year'] : d % 7 === 0 ? [d / 7, 'week'] : [d, 'day'];
      return 'The cookie lasts ' + (n[0] === 1 ? 'a ' + n[1] : n[0] + ' ' + n[1] + 's') + '; scan again after that.';
    };
    box.append(el('div', {class: 'row', style: {gap: '14px', alignItems: 'flex-start'}},
      qr,
      el('div', {class: 'col grow', style: {gap: '4px', minWidth: 0}},
        el('div', {style: {fontWeight: 600, fontSize: '13px'}}, 'Scan this on the phone'),
        el('div', {class: 'faint', style: {fontSize: '11.5px', lineHeight: 1.5}},
          'The secret is swapped for a cookie the moment it arrives, so it leaves the address bar. ' + cookieLife(d.cookie_s) +
          (d.tls ? '' : ' THERE IS NO TLS on this door.')),
        url, copy)));
    // two minutes is long enough to scan and short enough not to leave a secret facing the room
    this._qrT = setTimeout(() => { WB.clear(box); box.hidden = true; btn.classList.remove('on'); }, 120000);
  },
  /* Ops > Watch (22-10-2026, tools/watcher). Glance and know: one headline, one tile per invariant, worst
     first. A tile that is not green lists what is wrong; a tile the watcher fixed says what it did. Tap a tile
     for its owner, cadence and fix. Reads /api/ops/watcher (the watcher's view.json) every 10 s. */
  _watch(root) {
    const el = WB.el;
    let t = null, dead = false;
    const TONE = {ok: 'ok', info: 'info', warn: 'wait', page: 'bad', error: 'bad'};
    const hm = s => new Date(s * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false});
    const ago = s => { const m = Math.round((Date.now() / 1000 - s) / 60);
      return m < 1 ? 'now' : m < 60 ? m + ' min' : m < 1440 ? Math.round(m / 60) + ' h' : Math.round(m / 1440) + ' d'; };
    const head = el('div', {class: 'wt-head'});
    const grid = el('div', {class: 'wt-grid'});
    root.append(head, grid);
    let open = new Set();
    try { open = new Set(JSON.parse(localStorage.getItem('wb.ops.watch.open') || '[]')); } catch (_) {}
    const keep = () => { try { localStorage.setItem('wb.ops.watch.open', JSON.stringify([...open])); } catch (_) {} };
    const draw = d => {
      const rows = (d && d.rows) || [];
      const bad = rows.filter(r => r.status && r.status !== 'ok' && r.status !== 'info');
      const day = Date.now() / 1000 - 86400;
      const fixes = rows.filter(r => r.last_fix && r.last_fix.at > day);
      WB.clear(head); WB.clear(grid);
      const tone = d && d.stale ? 'bad' : bad.some(r => r.status === 'page' || r.status === 'error') ? 'bad'
        : bad.length ? 'wait' : 'ok';
      head.dataset.tone = tone;
      head.append(el('i', {class: 'wt-dot', 'data-tone': tone}),
        el('b', {}, d && d.missing ? 'watcher has not run' : d && d.stale ? 'watcher stopped'
          : bad.length ? `${bad.length} need a look` : 'all clear'),
        el('span', {class: 'faint'}, (d && d.last_tick ? `checked ${hm(d.last_tick)}` : '') +
          (fixes.length ? ` · ${fixes.length} fixed today` : '')));
      rows.forEach(r => {
        const s = r.status || 'none', isOpen = open.has(r.name);
        const tile = el('div', {class: 'wt-tile', 'data-tone': TONE[s] || 'none', 'data-name': r.name,
          'data-open': String(isOpen), title: `${r.owner} · every ${Math.round(r.every / 60) || 1} min`,
          onclick: () => { isOpen ? open.delete(r.name) : open.add(r.name); keep(); draw(d); }},
          el('div', {class: 'wt-top'}, el('i', {class: 'wt-dot', 'data-tone': TONE[s] || 'none'}),
            el('span', {class: 'wt-t'}, r.title),
            (r.issues || []).length > 1 ? el('b', {class: 'wt-n'}, String(r.issues.length)) : null));
        if (s !== 'ok' && s !== 'none' && (s !== 'info' || isOpen))
          (r.issues || []).slice(0, isOpen ? 20 : 3).forEach(i => tile.append(el('div', {class: 'wt-i'}, i.text)));
        if (r.error) tile.append(el('div', {class: 'wt-i wt-err'}, 'check failed: ' + r.error.split('\n')[0]));
        if (r.last_fix && (isOpen || r.last_fix.at > day))
          tile.append(el('div', {class: 'wt-fix'}, `fixed ${ago(r.last_fix.at)} ago: ` +
            (r.last_fix.items || []).map(x => x.did).join('; ')));
        if (isOpen) tile.append(el('div', {class: 'wt-meta faint'},
          `${r.owner} · every ${Math.round(r.every / 60) || 1} min · ${r.severity}` +
          (r.fix ? ` · auto-fix: ${r.fix}` : ' · no auto-fix') +
          (r.last_ok ? ` · last green ${hm(r.last_ok)}` : '')));
        grid.append(tile);
      });
    };
    const tick = async () => {
      if (dead) return;
      if (!document.hidden) { try { const d = await WB.get('/api/ops/watcher'); if (!dead) draw(d); } catch (e) { console.error(e); } }
      if (!dead) t = setTimeout(tick, 10000);
    };
    tick();
    return {impl: null, unmount() { dead = true; clearTimeout(t); }};
  },
  /* Ops > Log (23-10-2026, tools/fleetlog.py). Who used which resource and when: GPU, model calls, network, Slurm,
     unit runs. Filters (resource, window, service) persist in localStorage wb.ops.log.*. Reads /api/ops/fleetlog. */
  _log(root) {
    const el = WB.el;
    let t = null, dead = false, gen = 0;
    const ls = (k, d) => { try { return localStorage.getItem('wb.ops.log.' + k) || d; } catch (_) { return d; } };
    const save = (k, v) => { try { localStorage.setItem('wb.ops.log.' + k, v); } catch (_) {} };
    const RES = [['', 'all'], ['gpu', 'GPU'], ['llm', 'model'], ['net', 'network'], ['slurm', 'Slurm'], ['unit', 'units'], ['mem', 'memory']];
    const SINCE = [['30m', '30 min'], ['2h', '2 h'], ['12h', '12 h'], ['48h', '2 days']];
    const st = {resource: ls('resource', ''), since: ls('since', '2h'), service: ls('service', '')};
    const bar = el('div', {class: 'ops-log-bar'});
    const list = el('div', {class: 'ops-log'});
    const foot = el('div', {class: 'faint ops-errs-foot'});
    root.append(bar, list, foot);
    const sel = (k, opts) => el('select', {'aria-label': k, onchange: e => { st[k] = e.target.value; save(k, st[k]); load(); }},
      ...opts.map(([v, l]) => el('option', {value: v, selected: v === st[k]}, l)));
    const svc = el('input', {type: 'text', placeholder: 'service', value: st.service, size: 12,
      onchange: e => { st.service = e.target.value.trim(); save('service', st.service); load(); }});
    bar.append(sel('resource', RES), sel('since', SINCE), svc);
    const when = s => new Date(s * 1000).toLocaleTimeString([], {hour12: false});
    const day = s => new Date(s * 1000).toLocaleDateString([], {day: 'numeric', month: 'short'});
    const draw = d => {
      const rows = ((d && d.rows) || []).slice().reverse();
      WB.clear(list);
      if (d && d.error) list.append(el('div', {class: 'ops-err-fix', 'data-tone': 'bad'}, 'fleetlog: ' + d.error));
      if (!rows.length) list.append(el('div', {class: 'faint ops-errs-none'}, 'Nothing logged in this window.'));
      rows.forEach(r => {
        const ts = r.ts || r.end || 0, bad = r.outcome && r.outcome !== 'ok';
        const tok = r.tokens_in || r.tokens_out ? ` ${r.tokens_in || 0}/${r.tokens_out || 0} tok` : '';
        const sec = typeof r.seconds === 'number' && r.seconds >= 1 ? ` ${Math.round(r.seconds)}s` : '';
        list.append(el('div', {class: 'ops-log-row', 'data-bad': String(!!bad), title: r.detail || ''},
          el('span', {class: 'ops-err-t'}, day(ts) + ' ' + when(ts)),
          el('b', {class: 'ops-log-svc'}, r.service || '?'),
          el('span', {class: 'ops-log-ev'}, [r.event, r.target].filter(Boolean).join(' · ') + tok + sec + (r.n ? ' ×' + r.n : '')),
          el('span', {class: 'faint ops-log-who'}, '← ' + (r.who || '?'))));
      });
      foot.textContent = `${rows.length} rows · ${d && d.seconds != null ? d.seconds + ' s' : ''}`;
    };
    const load = async () => {
      const g = ++gen;
      clearTimeout(t);
      const qs = {since: st.since};           // WB.get adds '?project=': a '?' in the path sent 'since=..?project=..'
      if (st.resource) qs.resource = st.resource;
      if (st.service) qs.service = st.service;
      // hidden: no fetch, but the beat goes on (it used to stop for good the first time the window was hidden)
      if (!document.hidden) try { const d = await WB.get('/api/ops/fleetlog', qs); if (!dead && g === gen) draw(d); } catch (e) { console.error(e); }
      if (!dead && g === gen) t = setTimeout(load, 15000);
    };
    load();
    return {impl: null, unmount() { dead = true; clearTimeout(t); }};
  },
  /* Ops > Errors (2026-10-05). Every unhandled server exception, recorded by
     workbench/errlog.py with its route and frames; identical ones within a
     minute are one row with a count. Tap a row for frames. A record, not an
     alarm: since 2026-10-06 a new kind of error starts the fixer
     (panes/_fixwatch.py, tools/fixer.py) and each row says what it did. */
  _errors(root) {
    const el = WB.el;
    let t = null, dead = false;
    const FIX = {
      fixing: ['fixer is on it', 'busy'], live: ['fixed · live', 'ok'],
      not_a_bug: ['fixer: not a bug', 'ok'], waiting_limit: ['fixer waits for usage', 'wait'],
      could_not_fix: ['fixer could not fix it', 'bad'], check_failed: ['fixer’s fix failed its checks', 'bad'],
      conflict: ['fixer’s fix clashed with newer code', 'bad'], not_landed: ['fixed · not landed', 'wait'],
      awaiting_pass: ['fixed · waits for the owner’s Pass', 'wait'], review_failed: ['fixer’s fix failed its blind review', 'bad'],
      timeout: ['fixer ran out of time', 'bad'], error: ['fixer failed', 'bad'],
      stopped: ['fixer stopped · tries again later', 'wait']};
    const fixLine = f => {
      if (!f) return null;
      const [label, tone] = FIX[f.status] || ['fixer: ' + f.status, 'wait'];
      const more = f.status === 'live' && f.commit ? ` (${f.commit})` : '';
      return el('div', {class: 'ops-err-fix', 'data-tone': tone, title: f.summary || ''},
        label + more + (f.summary ? ' — ' + f.summary : ''));
    };
    const when = s => {
      const d = new Date(s * 1000), today = d.toDateString() === new Date().toDateString();
      return today ? d.toLocaleTimeString([], {hour12: false})
        : d.toLocaleDateString([], {month: 'short', day: 'numeric'}) + ' ' +
          d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false});
    };
    const list = el('div', {class: 'ops-errs'});
    const foot = el('div', {class: 'faint ops-errs-foot'});
    root.append(list, foot);
    const draw = d => {
      const rows = (d && d.errors) || [];
      if (WB.selecting(list)) return;                 // a frame he is copying: the next beat draws
      const was = new Set([...list.querySelectorAll('details[open]')].map(n => n.dataset.k));   // a row he opened stays open
      WB.clear(list);
      if (!rows.length) list.append(el('div', {class: 'faint ops-errs-none'}, 'No server errors recorded.'));
      rows.forEach(g => list.append(el('details', {class: 'ops-err', 'data-k': g.where + '|' + g.type + '|' + g.first, open: was.has(g.where + '|' + g.type + '|' + g.first)},
        el('summary', {},
          el('i', {class: 'ops-err-dot', 'data-tone': g.fixer ? (FIX[g.fixer.status] || [0, 'wait'])[1] : 'bad'}),
          el('span', {class: 'ops-err-t'}, when(g.last)),
          el('span', {class: 'ops-err-w'}, g.where),
          g.count > 1 ? el('b', {class: 'ops-err-n'}, '×' + g.count) : null,
          el('span', {class: 'ops-err-m'}, `${g.type}: ${g.message}`),
          fixLine(g.fixer)),
        el('pre', {class: 'ops-err-f'}, (g.frames || []).map(f =>
          `${f.file}:${f.line} in ${f.fn}${f.code ? '\n    ' + f.code : ''}`).join('\n') +
          (g.count > 1 ? `\n\nfirst ${when(g.first)} · last ${when(g.last)}` : '')))));
      foot.textContent = d && d.log ? 'full tracebacks: ' + d.log +
        (d.fixer === false ? ' · the fixer runs only on the live checkout' : '') : '';
    };
    const tick = async () => {
      if (dead) return;
      if (!document.hidden) { try { const d = await WB.get('/api/ops/errors'); if (!dead) draw(d); } catch (e) { console.error(e); } }
      if (!dead) t = setTimeout(tick, 5000);
    };
    tick();
    return {impl: null, unmount() { dead = true; clearTimeout(t); }};
  },
  unmount() {
    this._dead = true;
    const s = this._sub && this._sub(); if (s) s.unmount(); this._sub = null;
    if (this._live) this._live();
    clearTimeout(this._qrT); clearTimeout(this._backT); clearTimeout(this._armT); clearTimeout(this._resetT);
    if (this._qrBox) { WB.clear(this._qrBox); this._qrBox.hidden = true; }
  },
  onTheme() { const s = this._sub && this._sub(); if (s && s.impl && s.impl.onTheme) s.impl.onTheme(); },
});
