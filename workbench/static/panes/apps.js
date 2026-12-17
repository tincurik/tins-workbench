/* Apps — tools that run beside the Workbench and open inside it (panes/apps.py; "it needs to be like an app
   here in workbench that i can open right in the workbench"). A card per app with its live state and Start / Stop;
   Open fills the pane with the app in a frame (its own origin: http on loopback at the desk, https on the tailnet from
   the laptop and phone). The open app is remembered per browser (wb.apps.open); a starting app opens by itself once
   it is ready.
   Workbench panes live here too since 28-10 (The owner: "flow should be in apps", "reader/figures/diss/board should just go to
   apps", light/dark mode "should be in apps/settings"): a card each, Open puts it in this pane, "+ pane" beside it; and a
   Settings card with the theme.
   Dashboards are tiles too since 02-11 (The owner: "click the app and just get a new Chrome tab with that tool"): a plain link
   to a page on this origin, so one click is a new tab in any browser with no prompt. The list is TOOLS in panes/apps.py. */
WB.registerPane('apps', {
  full: true,
  async mount(root) {
    this._dead = false;
    const el = WB.el, okey = 'wb.apps.open';
    root.classList.add('col');
    root.style.overflow = 'hidden';
    let apps = [], tools = [], reports = [], open = null, framed = null, listed = '';
    try { open = localStorage.getItem(okey); } catch (_) {}
    const body = el('div', {style: {flex: '1 1 auto', minHeight: 0, display: 'flex', flexDirection: 'column'}});
    root.append(body);
    const urlOf = a => (location.protocol === 'https:' ? a.remote : a.local);
    const dot = st => el('span', {style: {display: 'inline-block', width: '8px', height: '8px', borderRadius: '50%', flex: '0 0 auto',
      background: st === 'running' ? 'var(--gain)' : st === 'starting' ? 'var(--accent)' : 'var(--faint)'}});
    const words = a => (a.state === 'running' ? 'running' : a.state === 'starting' ? (a.detail ? 'starting · ' + a.detail : 'starting') : 'stopped');
    const act = async (a, what) => {
      const r = await WB.post('/api/apps/' + what, {id: a.id}).catch(() => null);
      if (this._dead || !r || r.error) return;
      await refresh();
    };
    const buttons = a => [
      a.state === 'stopped' && el('button', {class: 'mini', title: a.uses, onclick: () => act(a, 'start')}, 'Start'),
      a.state !== 'stopped' && el('button', {class: 'mini', onclick: () => act(a, 'stop')}, 'Stop'),
    ].filter(Boolean);

    /* Icon tiles, not word cards ("make the apps have cool icons not word slop"): an icon and a name; the
       description is the tooltip. Click the tile to open it here, the corner + opens it beside this pane. */
    const svg = body => '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + '</svg>';
    const ICON = {
      reader: '<path d="M12 6.5c-2-1.6-5-2-8-1.5v13c3-.5 6-.1 8 1.5 2-1.6 5-2 8-1.5V5c-3-.5-6-.1-8 1.5z"/><path d="M12 6.5V19.5"/>',
      figures: '<path d="M4 20h16"/><rect x="5.5" y="11" width="3" height="6.5" rx=".6"/><rect x="10.5" y="6.5" width="3" height="11" rx=".6"/><rect x="15.5" y="13.5" width="3" height="4" rx=".6"/>',
      board: '<rect x="3.5" y="4" width="17" height="11" rx="1.5"/><path d="M12 15v3.5M8 21l4-2.5 4 2.5"/><path d="M7 11.5l3-3 2.5 2 4-4"/>',
      settings: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2.2"/><circle cx="9" cy="17" r="2.2"/><path d="M4 12h5M13 12h7"/><circle cx="11" cy="12" r="2.2"/>',
      app: '<path d="M9.5 4.5a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 1.5 4.5 3 3 0 0 0 3.5 2.5 2.5 2.5 0 0 0 2.5-1.5V6a2 2 0 0 0-2.5-1.5z"/><path d="M14.5 4.5a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-1.5 4.5 3 3 0 0 1-3.5 2.5A2.5 2.5 0 0 1 12 18V6a2 2 0 0 1 2.5-1.5z"/><path d="M9 10.5h1.5M13.5 13.5H15"/>',
      sun: '<circle cx="12" cy="12" r="3.6"/><path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M5.6 18.4L7 17M17 7l1.4-1.4"/>',
      moon: '<path d="M19.5 14.5A8 8 0 0 1 9.5 4.5a8 8 0 1 0 10 10z"/>',
      page: '<path d="M6.5 3.5h11a1 1 0 0 1 1 1v15a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1z"/><path d="M9 8.5h6M9 12h6M9 15.5h3.5"/>',
    };
    const PANES = [['reader', 'Reader', 'Books and papers, with the agent reading along', 32],
                   ['figures', 'Figures', "A project's figures, newest first", 205],
                   ['board', 'Board', 'What an agent is showing you; the Book behind it', 160]];
    const glyph = (icon, hue) => el('span', {class: 'apps-glyph', style: '--h:' + hue, html: svg(ICON[icon])});
    /* Rack (03-11, of the design he passed: "that looks good"): you know a tool by its face, a real shot of it where
       there is one, its hue on the edge; the reports beside it as a timeline, newest first. The shots are static/apps/. */
    const SHOT = new Set(['hackathons', 'competitions', 'paper-review', 'api-credits', 'croatia-rig', 'system-map']);
    const face = (id, g) => el('span', {class: 'apps-face'}, SHOT.has(id) ? el('img', {src: '/static/apps/' + id + '.jpg', alt: '', loading: 'lazy'}) : g);
    const words2 = what => el('span', {class: 'apps-what'}, what);
    const head = (name, extra) => el('span', {class: 'apps-namerow'}, el('i'), el('span', {class: 'apps-name'}, name), extra || '');
    const tile = (id, name, what, hue) => el('div', {class: 'apps-tile', style: '--h:' + hue},
      el('button', {class: 'apps-open', 'data-open': id, title: what, 'aria-label': 'Open ' + name, onclick: () => WB.goTo(id)},
        face(id, glyph(id, hue)), head(name), words2(what)),
      el('button', {class: 'apps-side', title: 'Open ' + name + ' beside this pane', 'aria-label': name + ' beside this pane',
        onclick: () => WB.addCell(id)}, '+'));
    const settings = () => {
      const t = WB.theme;
      return el('div', {class: 'apps-tile', style: '--h:220'},
        el('div', {class: 'apps-open', title: 'Settings'}, face('settings', glyph('settings', 220)), head('Settings'),
          el('span', {class: 'apps-theme'}, ...[['dark', 'moon'], ['light', 'sun']].map(([v, ic]) =>
            el('button', {class: 'mini', 'aria-pressed': String(t === v), 'data-theme-set': v, title: v + ' theme',
              'aria-label': v + ' theme', html: svg(ICON[ic]), onclick: () => WB.setTheme(v)})))));
    };
    const appTile = a => el('div', {class: 'apps-tile', style: '--h:330', title: [a.what, a.uses].filter(Boolean).join('\n')},
      el('button', {class: 'apps-open', 'data-app': a.id, 'aria-label': (a.state === 'running' ? 'Open ' : 'Start ') + a.name,
        onclick: () => (a.state === 'stopped' ? act(a, 'start') : show(a.id))},
        face(a.id, glyph('app', 330)), head(a.name), el('span', {class: 'apps-state'}, dot(a.state), words(a))),
      a.state !== 'stopped' && el('button', {class: 'apps-side', title: 'Stop ' + a.name, 'aria-label': 'Stop ' + a.name,
        onclick: () => act(a, 'stop')}, '■'));
    const toolTile = t => el('div', {class: 'apps-tile', style: '--h:' + t.hue},
      el('a', {class: 'apps-open', 'data-tool': t.id, href: t.url, target: '_blank', rel: 'noopener',
        title: t.what + '\nOpens in a new tab', 'aria-label': 'Open ' + t.name + ' in a new tab'},
        face(t.id, el('span', {class: 'apps-glyph', style: '--h:' + t.hue, html: svg(t.icon || ICON.page)})), head(t.name), words2(t.what)),
      el('span', {class: 'apps-tabmark', 'aria-hidden': 'true'}, '↗'));
    const grid = () => {
      framed = null;
      // one grid, no Workbench / Apps split ("i dont like the wb-apps split they are all apps")
      body.replaceChildren(el('div', {class: 'apps-rack'}, el('div', {class: 'apps-grid'},
        ...PANES.filter(([id]) => id !== 'board' || !document.documentElement.classList.contains('phone-shell')).map(([id, name, what, hue]) => tile(id, name, what, hue)),
        ...apps.map(appTile),
        ...tools.map(toolTile),
        settings()),
        reports.length ? el('div', {class: 'apps-reports'}, el('h2', {}, 'Reports'), ...reports.slice(0, 14).map(r =>
          el('a', {class: 'apps-rp', href: '/api/board/file?rel=' + encodeURIComponent(r.path).replace(/%2F/g, '/'), target: '_blank', rel: 'noopener', title: r.what || ''},
            el('b', {}, r.title), el('small', {}, r.date ? r.date.slice(8, 10) + '-' + r.date.slice(5, 7) : '')))) : ''));
    };

    const frameView = a => {
      const bar = el('div', {style: {display: 'flex', alignItems: 'center', gap: '8px', padding: '6px 10px',
        borderBottom: '1px solid var(--line)', flex: '0 0 auto', flexWrap: 'wrap'}},
        el('button', {class: 'mini', 'aria-label': 'all apps', onclick: () => show(null)}, '‹ Apps'),
        dot(a.state), el('b', {class: 'mono'}, a.name),
        el('span', {class: 'faint', style: {fontSize: '11px'}}, words(a)),
        el('span', {style: {marginLeft: 'auto', display: 'flex', gap: '6px', alignItems: 'center'}},
          ...buttons(a),
          a.state === 'running' && el('a', {class: 'faint', style: {fontSize: '11px'}, href: urlOf(a), target: '_blank',
            rel: 'noopener'}, 'open in a tab ↗')));
      let main;
      if (a.state === 'running') {
        main = el('iframe', {src: urlOf(a), title: a.name, allow: 'clipboard-write',
          style: {flex: '1 1 auto', width: '100%', minHeight: 0, border: '0', background: 'var(--bg)'}});
        framed = a.id;
      } else {
        framed = null;
        main = el('div', {class: 'faint', style: {padding: '24px', fontSize: '13px'}},
          a.state === 'starting' ? 'Starting: ' + (a.detail || 'loading') + '. It opens here by itself when it is ready.'
            : 'Stopped. Start loads it on the GPUs (' + (a.uses || '') + ').');
      }
      body.replaceChildren(bar, main);
    };

    const paint = () => {
      const a = apps.find(x => x.id === open);
      if (!a) return grid();
      if (framed === a.id && a.state === 'running') {          // keep the live frame; only the bar's words change
        const w = body.querySelector('.faint'); if (w) w.textContent = words(a);
        return;
      }
      frameView(a);
    };
    const show = id => {
      open = id; framed = null;
      try { id ? localStorage.setItem(okey, id) : localStorage.removeItem(okey); } catch (_) {}
      paint();
    };
    const refresh = async () => {
      const [d, rp] = await Promise.all([WB.get('/api/apps/list').catch(() => null), WB.get('/api/reports/list').catch(() => null)]);
      if (this._dead) return;
      if (rp && rp.reports) reports = rp.reports;
      if (d && !d.error) {
        apps = d.apps || []; tools = d.tools || [];
        // nothing changed: leave the tiles in place, or a poll that lands between press and release eats the click
        const now = JSON.stringify([d, reports]);
        const active = open && apps.some(x => x.id === open);
        if (now === listed && !active && body.firstChild) return;
        listed = now;
      } else if (framed) return;               // keep an open app's frame through a failed poll
      paint();                                 // the Workbench cards show even when the apps list does not answer
      scheduleStarting();
    };
    this._onTheme = () => { if (!framed) grid(); };
    const scheduleStarting = () => {
      clearTimeout(this._startT); this._startT = null;
      if (!this._dead && this._offs && this._offs.length && apps.some(a => a.state === 'starting'))
        this._startT = setTimeout(() => { if (!this._dead && !document.hidden) refresh(); }, 10000);
    };
    await refresh();
    if (this._dead) return;                  // closed while the first list was out (app.js unmountCell)
    const pulse = window.WBpulse || (window.WB && WB.pulse);
    if (pulse) {
      this._onVis = () => { if (!document.hidden && !this._dead) refresh(); };
      document.addEventListener('visibilitychange', this._onVis);
      this._offs = [pulse.on('apps_rev', this._onVis), pulse.on('runs_rev', () => { if (apps.some(a => a.state === 'starting')) this._onVis(); })];
      scheduleStarting();
    } else this._timer = setInterval(() => { if (!document.hidden) refresh(); }, 5000);
  },
  onTheme() { if (this._onTheme) this._onTheme(); },
  unmount() {
    this._dead = true; clearInterval(this._timer); clearTimeout(this._startT);
    this._timer = this._startT = this._onTheme = null;
    (this._offs || []).forEach(f => f()); this._offs = [];
    if (this._onVis) { document.removeEventListener('visibilitychange', this._onVis); this._onVis = null; }
  },
});
