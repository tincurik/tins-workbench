/* Board — a host (VISION.md §4 pattern): one strip of tabs, one sub-pane at a
   time. The Board tab itself is the agent's live surface (STUDY.md §5): the
   one thing the agent put there — a page, a figure, a sandboxed HTML
   simulation, or markdown (a rehearsal item on the table) — and a strip of
   what has been on it. The Book is its tab. Rehearsal happens in the chat
   (STUDY.md §5.4; panes/rehearse.py is the queue), so there is no tab for it.
   WB.goTo('book'|'playbook') lands here (app.js HOST). State comes from /api/board/state, which
   the pane polls while the tab is open, so a CLI call lands within 1.5 s. On the phone this host has only
   Book and Courses: the Board tab is desktop only (03-11) and phone.js shows what an agent put up. */
WB.registerPane('board', {
  full: true,
  TABS: [['board', 'Board', 'what the agent is showing'],
         ['book', 'Book', 'the linked book'],
         ['courses', 'Courses', 'progress, units, and the material of each unit']],
         // Time archived here 2026-10-04 (The owner: "useless"); it lives at the bottom of Ops › Usage.
  async mount(root, ctx) {
    const el = WB.el, key = 'wb.board.tab';
    let cur = null; try { cur = localStorage.getItem(key); } catch (_) {}
    const phone = document.documentElement.classList.contains('phone-shell');
    const tabs = phone ? this.TABS.filter(t => t[0] !== 'board') : this.TABS;
    // on the phone the Board itself, or an agent's channel by URL, is that chat (phone.js offBoard)
    if (phone && (cur === 'board' || !cur || /[?&]ch=/.test(location.hash))) { setTimeout(() => window.WBphone && WBphone.offBoard()); return; }
    if (!tabs.some(t => t[0] === cur)) cur = tabs[0][0];
    root.classList.add('wb-host');
    const strip = el('div', {class: 'wb-tabs', role: 'tablist'});
    const host = el('div', {class: 'wb-tabhost'});
    root.append(strip, host);
    const btns = new Map();
    tabs.forEach(([id, label, hint]) => {
      const b = el('button', {class: 'wb-tab', role: 'tab', title: hint || label,
        onclick: () => show(id)}, label);
      btns.set(id, b); strip.append(b);
    });
    const soundKey = 'wb.study.sound';
    let soundOn = true;
    try { soundOn = localStorage.getItem(soundKey) !== '0'; } catch (_) {}
    const soundBtn = el('button', {
      class: 'wb-tab study-sound-btn',
      type: 'button',
      'aria-pressed': String(soundOn),
      title: 'Study sound cue on correct answer (click to toggle)',
      onclick: () => {
        soundOn = !soundOn;
        soundBtn.setAttribute('aria-pressed', String(soundOn));
        soundBtn.textContent = soundOn ? '🔔' : '🔕';
        try { localStorage.setItem(soundKey, soundOn ? '1' : '0'); } catch (_) {}
        if (soundOn && WB.cueAudio) WB.cueAudio(true);
      }
    }, soundOn ? '🔔' : '🔕');
    strip.append(soundBtn);
    let sub = null, gen = 0, timer = null, off = null, onVis = null, zoom = null, seen = -1;
    /* One Board per agent (panes/board.py). A Board linked to an agent, either
       way the link runs, shows that agent's channel. Otherwise it is bound to its
       project: it shows the newest of the channels of the agents on its project
       ("every board already has a project selected, so we can also
       make it project bound"). It never shows the shared board, where every
       agent's writes meet; a project with no agent shows an empty Board. */
    let curCh = '';
    const linked = () => {
      const t = WB.cell && WB.cell.follows;
      if (t && t.agentKey) return t.agentKey;
      const f = ((WB.cell && WB.cell.followers) || []).find(x => x.agentKey);
      return f ? f.agentKey : '';
    };
    const chans = () => {
      try {                                      // #<project>/board?ch=<key>: one agent's Board by URL
        const qi = location.hash.indexOf('?');
        const q = new URLSearchParams(qi < 0 ? '' : location.hash.slice(qi + 1)).get('ch');
        /* The route drops ?ch= when the cell goes to another pane and back, so the cell keeps the channel it was
           opened on (a switched setting stays switched; probe_user_journey.py, 25-10). */
        const mk = 'wb.board.ch:' + ((WB.cell && WB.cell.key) || '');
        if (q && /^[A-Za-z0-9_-]{1,80}$/.test(q)) { try { sessionStorage.setItem(mk, q); } catch (_) {} return [q]; }
        const kept = sessionStorage.getItem(mk);
        if (kept) return [kept];
      } catch (_) {}
      const k = linked();
      return k ? [k] : ((WB.cell && WB.cell.projectAgents) || []);
    };
    const chan = () => curCh;
    const newest = st => (st && st.now && st.now.at) || (st && st.history && st.history[0] && st.history[0].at) || '';
    const stop = () => { if (timer) { clearInterval(timer); timer = null; }
                         if (off) { off(); off = null; }
                         if (onVis) { document.removeEventListener('visibilitychange', onVis); onVis = null; }
                         if (zoom) { zoom.destroy(); zoom = null; } seen = -1; };

    /* ── the live surface ── */
    const surface = async () => {
      const g = gen;                             // another tab or a close moves gen on: this surface's late answers stop there
      const view = el('div', {class: 'board-view md'});
      const hist = el('div', {class: 'board-strip'});
      host.append(view, hist);
      /* Double-click anything on the board → the whole monitor (the
         Fullscreen API, not an in-window overlay); again or Esc → back.
         The view element itself goes full screen, so a new item the agent
         puts up meanwhile lands there too. A figure's zoom surface eats the
         raw dblclick, so it gets the same toggle through its option. */
      const full = () => {
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
        else if (view.requestFullscreen) view.requestFullscreen().catch(() => {});
      };
      view.addEventListener('dblclick', e => {
        if (e.target.closest('a, button, input, textarea, .zoomwrap')) return;
        full();
      });
      view.addEventListener('fullscreenchange', () =>
        requestAnimationFrame(() => { if (zoom) zoom.fit(); }));
      const fileUrl = (ref, v) => '/api/board/file?rel=' + encodeURIComponent(ref) + '&v=' + (v || 0);
      let renderSeq = 0;
      const render = async st => {
        const rSeq = ++renderSeq;
        const now = st.now;
        let pageRes = null;
        if (now && now.kind === 'page') {
          try { pageRes = await WB.get('/api/book/page', {slug: now.ref}); }
          catch (e) { pageRes = {error: (e && e.message) || 'could not load page'}; }
          if (g !== gen || rSeq !== renderSeq) return;
        }
        if (zoom) { zoom.destroy(); zoom = null; }
        WB.clear(view); WB.clear(hist);
        if (!now) view.append(el('div', {class: 'empty muted board-quiet'}, 'nothing on the board'));
        else if (now.kind === 'page') {
          if (!pageRes || pageRes.error) view.append(el('div', {class: 'warn'}, (pageRes && pageRes.error) || 'could not load page'));
          else view.append(el('div', {html: WB.md(pageRes.md || '')}));
        } else if (now.kind === 'md') {
          view.append(el('div', {html: WB.md(now.text || '')}));
        } else if (now.kind === 'figure') {
          // The board version rides on the URL: a figure re-put under the same
          // name must not come from the browser cache ("the
          // board didn't refresh ... because it's the same name").
          const img = el('img', {src: fileUrl(now.ref, st.v),
                                 alt: now.title || '', class: 'board-img'});
          view.append(img);
          zoom = WB.zoomable(img, {dblclick: full});
        } else if (now.kind === 'html') {
          view.append(el('iframe', {class: 'board-frame', sandbox: 'allow-scripts',
            src: fileUrl(now.ref, st.v), title: now.title || ''}));
        }
        if (now && now.by && (now.by.title || now.by.key))
          view.append(el('div', {class: 'board-by faint mono', title: now.by.key || ''},
            `by ${now.by.title || 'an agent'}`));
        if (now && now.sent)                       // a person's show: who and from which device (sender.py), in his colour
          view.append(el('div', {class: 'board-by faint mono', title: `shown by ${now.sent.name || ''} from ${now.sent.dev || ''}`},
            el('span', {style: {display: 'inline-block', width: '6px', height: '6px', borderRadius: '50%', marginRight: '5px', background: `var(--who-${now.sent.c})`}}),
            `${now.sent.name || ''} · ${now.sent.dev || ''}`));
        (st.history || []).forEach(h => hist.append(el('button', {class: 'chip board-chip',
          'aria-selected': String(!!now && h.kind === now.kind && h.ref === now.ref && (h.text || '') === (now.text || '')),
          title: [h.kind, h.at].filter(Boolean).join(' · '),
          onclick: () => WB.post('/api/board/show', {...h, ch: chan()}).catch(() => {})}, h.title || h.ref || '')));
      };
      view.onclick = e => {                       // a wikilink in a shown page turns the board's page
        const a = e.target.closest('a'); if (!a) return;
        const h = a.getAttribute('href') || '';
        if (h.startsWith('#wiki:')) { e.preventDefault();
          let ref = h.slice(6); try { ref = decodeURIComponent(ref); } catch (_) {}
          WB.post('/api/board/show', {kind: 'page', ref, ch: chan()}).catch(() => {}); }
      };
      let issued = 0, applied = 0;                // an answer older than one already drawn is dropped, never drawn over it
      const tick = async () => {
        if (WB.pollCue) WB.pollCue();
        const n = ++issued;
        const list = chans();
        let ch = '', st = {v: 0, now: null, history: []};
        for (const c of list) {                    // the channel drawn on last wins
          let s;
          try { s = await WB.get('/api/board/state', {ch: c}); } catch (_) { continue; }
          if (g !== gen) return;
          if (s && !s.error && (!ch || newest(s) > newest(st))) { ch = c; st = s; }
        }
        if (g !== gen || n < applied) return;
        applied = n;
        curCh = ch;
        const mark = ch + ':' + st.v;
        if (mark === seen) return;
        seen = mark;
        await render(st);
      };
      await tick();
      if (g === gen) {
        const pulse = window.WBpulse || (window.WB && WB.pulse), visTick = () => { if (!document.hidden) tick(); };
        if (pulse) { off = pulse.on('board_rev', visTick); onVis = visTick; document.addEventListener('visibilitychange', onVis); }
        else timer = setInterval(visTick, 1500);
      }
    };

    const show = async id => {
      const g = ++gen;
      stop();
      if (sub) { sub.unmount(); sub = null; }
      WB.clear(host);
      btns.forEach((b, k) => b.setAttribute('aria-selected', String(k === id)));
      try { localStorage.setItem(key, id); } catch (_) {}
      if (id === 'board') { await surface(); return; }
      const r = el('div', {class: 'wb-subroot'});
      host.append(r);
      const s = await WB.subpane(id, r);
      if (g !== gen) { s.unmount(); return; }      // a faster click won
      sub = s;
    };
    this._sub = () => sub;
    this._stop = () => { gen++; stop(); };     // the shell closes a pane mid-mount too (app.js unmountCell)
    await show(cur);
  },
  unmount() {
    if (this._stop) this._stop();
    const s = this._sub && this._sub(); if (s) s.unmount(); this._sub = null; this._stop = null;
  },
  onTheme() { const s = this._sub && this._sub(); if (s && s.impl && s.impl.onTheme) s.impl.onTheme(); },
});
