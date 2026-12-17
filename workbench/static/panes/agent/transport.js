/* ONE WebSocket for every agent pane of this tab (transport.py _MuxStream). A pane's channel is shaped like an EventSource,
   so a dropped socket is its ordinary stream failure; a path that never upgrades stands down and panes open their own. */
const agentMux = () => ({
  ws: null, subs: new Map(), fails: 0, offUntil: 0, heardAt: 0, worked: false,
  send(o) { if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(o)); },
  open() {
    if (this.ws) return this.ws;
    const ws = this.ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/api/agent/ws');
    ws.born = Date.now();
    ws.onopen = () => this.subs.forEach(c => this.send(c.sub()));
    ws.onmessage = m => {
      const f = JSON.parse(m.data);
      ws.spoke = this.worked = window.__wbStreamOK = true;
      this.fails = 0, this.heardAt = Date.now();
      const c = this.subs.get(f.key);
      if (!c) return;
      c.live = c.live || f.ev === 'hello';          // frames of the subscription before this one are passed over
      if ((c.live || f.ev === 'bye') && c.on[f.ev]) c.on[f.ev]({data: f.data});
    };
    ws.onclose = () => { if (ws === this.ws) this.drop(!ws.spoke); };
    return ws;
  },
  drop(failed) {
    const ws = this.ws;
    this.ws = null;
    if (ws) { ws.onclose = ws.onmessage = ws.onopen = null; ws.close(); }
    if (failed) {
      if (!window.__wbStreamOK && (window.__wbStreamFails = (window.__wbStreamFails || 0) + 1) >= 3) window.__wbStreamSSE = true;
      // one that has worked rides out a restart (the panes' backoff reaches a minute at the sixth try)
      if (++this.fails >= (this.worked ? 6 : 2)) { this.offUntil = Date.now() + 60000; this.fails = 0; }
    }
    const gone = [...this.subs.values()]; this.subs.clear();
    gone.forEach(c => c.es.onerror && c.es.onerror());
  },
  refresh() { if (this.ws && Date.now() - this.ws.born > 2000) this.drop(false); },    // back from sleep: open in name only
  /* null: this pane takes its own stream (stood down, or a second pane on the same chat in this tab). */
  channel(S, project) {
    const key = S.key, c = {on: {}};
    if (!key || Date.now() < this.offUntil || this.subs.has(key)) return null;
    c.sub = () => ({op: 'sub', key, project, since: (S.streamFrom = S.since || 0), viewer: S.viewer});
    c.es = {addEventListener: (name, fn) => { c.on[name] = fn; }, onerror: null, close: () => {
      if (this.subs.get(key) !== c) return;
      this.subs.delete(key);
      // no hello on a silent socket: the socket, not this pane
      if (c.es.failed && this.ws && (!this.ws.spoke || Date.now() - this.heardAt > 16000)) this.drop(!this.ws.spoke);
      else this.send({op: 'unsub', key});
    }};
    this.subs.set(key, c);
    this.open();
    this.send(c.sub());           // still connecting: onopen sends it
    return c.es;
  },
});
const agentTransport = {
  _muxChannel() {
    if (window.__wbStreamSSE || !window.WebSocket || WB.guest) return null;     // a guest's door checks one key per stream
    const tab = window.WB;       // a pane's own `WB` is one per cell (shell/tabs.js paneAPI)
    return (tab.agentWS || (tab.agentWS = agentMux())).channel(this._s, WB.project);
  },

  _streamUrl() {
    const S = this._s;
    return '/api/agent/stream?project=' + encodeURIComponent(WB.project) +
      '&key=' + encodeURIComponent(S.key) +
      '&viewer=' + encodeURIComponent(S.viewer) +
      '&since=' + (S.since || 0);
  },

  _closeStream() {
    const S = this._s;
    if (!S) return;
    clearTimeout(S.helloT); clearTimeout(S.stallT); clearTimeout(S.reT);
    S.helloT = S.stallT = S.reT = null;
    if (S.stream) { try { S.stream.close(); } catch (_) {} }
    S.stream = null;
    S.streamOn = false;
  },

  _restream() {
    const S = this._s;
    if (!S || S.dead) return;
    this._closeStream();
    S.sFails = 0;
    this._openStream();
  },

  /* The held stream. A WebSocket, because a browser keeps six HTTP/1.1 sockets per host across all its tabs and an
     EventSource sits on one for its whole life: with six agent panes open every other request of that browser waited for
     ever, a new pane's first ("add a pane is taking 3 seconds too long"; test/probe_agent_add.py). Same frames
     (panes/_agent/transport.py), shaped like an EventSource for the code above. A path that does not upgrade (a proxy, a
     server not on this code yet) fails fast: three failures with none ever working send this page to the EventSource. */
  _socket(url) {
    if (window.__wbStreamSSE || !window.WebSocket) return new EventSource(url);
    const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + url);
    const on = {};
    let spoke = false, ours = false;
    // a socket this page closed itself (a pane closed or restreamed while it was connecting) says nothing about the path; _streamFail marks the ones that do
    const es = {addEventListener: (name, fn) => { on[name] = fn; }, close: () => { ours = !es.failed; try { ws.close(); } catch (_) {} }, onerror: null};
    ws.onmessage = m => {
      if (!spoke) { spoke = true; window.__wbStreamOK = true; }
      const cut = m.data.indexOf('\n');
      const fn = on[m.data.slice(0, cut)];
      if (fn) fn({data: m.data.slice(cut + 1)});
    };
    ws.onclose = () => {
      if (!spoke && !ours && !window.__wbStreamOK) {
        window.__wbStreamFails = (window.__wbStreamFails || 0) + 1;
        if (window.__wbStreamFails >= 3) window.__wbStreamSSE = true;
      }
      if (es.onerror) es.onerror();
    };
    return es;
  },

  /* Nothing at all for 45s (18s on mobile) — not even the 15s heartbeat — means the socket is
     open in name only. Some proxies hold a dead connection indefinitely. */
  _stall() {
    const S = this._s;
    clearTimeout(S.stallT);
    const ms = document.documentElement.classList.contains('phone-shell') ? 18000 : 45000;
    S.stallT = setTimeout(() => this._streamFail('stalled'), ms);
  },

  _openStream() {
    const S = this._s;
    if (!S || S.dead) return;
    this._closeStream();
    let es;
    S.streamFrom = S.since || 0;             // the cursor in this socket's address (hello)
    try { es = this._muxChannel() || this._socket(this._streamUrl()); }
    catch (_) { this._streamFail('unsupported'); return; }
    S.stream = es;
    // `open` is not proof: a proxy that accepts the socket and then buffers
    // the body fires it and delivers nothing. The first FRAME is the proof.
    S.helloT = setTimeout(() => this._streamFail('no hello'), 6000);
    const on = (name, fn) => es.addEventListener(name, e => {
      if (S.dead || es !== S.stream) return;
      S.lastFrameAt = Date.now();
      this._stall();
      let d = null;
      try { d = typeof e.data === 'string' ? JSON.parse(e.data) : e.data; } catch (_) { return; }
      fn(d);
    });
    on('hello', d => {
      clearTimeout(S.helloT); S.helloT = null;
      clearTimeout(S.pollGuard); S.pollGuard = null;
      S.sFails = 0;
      S.streamOn = true;
      // The new server stream starts with an empty `sent` diff map: any still-active
      // block arrives as `set` before the first `snap`, while a block that finished
      // while disconnected will never receive a `drop`. Keeping the old mirror made
      // `_onSnap` resurrect a stuck "writing…" pill on phone reconnect (30-11).
      S.liveTxt.clear();
      S.liveThink.clear();
      if (this._serverChanged(d.token)) return;    // _reload reopens the stream
      /* A poll that answered while this socket was opening moved the cursor past the one in its address. The server replays from
         the address, so keep ours and let _onEvents pass over what the poll drew: setting it back drew a reply twice on a phone
         back from the background, poll and stream firing together ("thats a duplicate message on my phone ui";
         test/probe_stream_poll_overlap.py). A cursor the server clamped (a different ring) is taken as it says. */
      if (typeof d.since === 'number') S.since = d.since === S.streamFrom ? Math.max(S.since || 0, d.since) : d.since;
      this._stopPoll();                    // the idle request rate goes to 0
    });
    on('ev', d => this._onEvents(d));
    on('d', d => this._onLiveDelta(d));
    on('snap', d => this._onSnap(d));
    on('hb', () => {});
    // Sign-off ledger SSE push retired in v3 Wave 1 (08-12).
    on('bye', d => {
      this._closeStream();
      if (d && d.why === 'session replaced') { this._reload(); return; }
      S.reT = setTimeout(() => this._openStream(), 2000);
    });
    es.onerror = () => { if (es === S.stream) this._streamFail('error'); };
  },

  /* A different token is a different server process. The server restarted
     under this pane: its ring was rebuilt from disk with new indices (and,
     for a host-kept session, the output it missed was replayed into it), so
     this pane's cursor means nothing there. Redraw from the server once. The
     composer and its draft are not touched. */
  _serverChanged(token) {
    const S = this._s;
    if (!token || !S.token || token === S.token) {
      if (token) { S.token = token; WB._agentToken = token; }
      return false;
    }
    const old = S.token;
    S.token = token;
    WB._agentToken = token;
    // a redraw that could not fetch the state is retried on the next contact
    this._reload().catch(() => false)
      .then(ok => { if (!ok && S.token === token) S.token = old; });
    return true;
  },

  /* Two consecutive failures with no `hello` between them is the line: one
     failure is a server restart (the pane must ride that out on the stream,
     catching up through `since`), two is a transport that does not work here.
     The poll loop comes back at the second, and the stream keeps retrying
     underneath it with a backoff — so a phone that loses SSE keeps working,
     and gets the stream back the moment the path allows it. */
  _streamFail(why) {
    const S = this._s;
    if (!S || S.dead) return;
    if (S.stream) S.stream.failed = true;      // no hello in time: the path, not this page, closed it
    this._closeStream();
    S.sFails++;
    if (S.sFails >= 2 && !S.pollOn) {
      this._startPoll();
      if (S.sFails === 2) console.warn('agent: SSE unavailable (' + why +
        '), falling back to polling');
    }
    S.reT = setTimeout(() => this._openStream(),
                       Math.min(1000 * Math.pow(2, S.sFails - 1), 30000));
  },

  /* Ring events, pushed as they land. */
  _onEvents(d) {
    const S = this._s;
    if (S.gen !== null && d.gen !== undefined && d.gen !== S.gen) {
      S.gen = d.gen; this._reload(); return;
    }
    const near = this._nearBottom();
    if ('orchestrates' in d) S.asks = d.orchestrates;
    (d.events || []).forEach(ev => { if (!(ev.i < S.since)) this._render(ev); });   // drawn already (hello)
    if (typeof d.n === 'number') S.since = d.n;
    if (near) S.scroll.scrollTop = S.scroll.scrollHeight;
  },

  /* Append-only live text. The server sends the SUFFIX since its last push,
     so the mirror here is the only place the whole partial exists — which is
     the point: the 4KB tail stopped crossing the wire seven times a second. */
  _onLiveDelta(d) {
    const S = this._s;
    const map = id => (id.charAt(0) === 'k' ? S.liveThink : S.liveTxt);
    const near = this._nearBottom();
    (d.drop || []).forEach(id => map(id).delete(id.slice(2)));
    Object.keys(d.set || {}).forEach(id => map(id).set(id.slice(2), d.set[id]));
    Object.keys(d.append || {}).forEach(id => {
      const m = map(id), k = id.slice(2);
      m.set(k, (m.get(k) || '') + d.append[id]);
    });
    this._syncLive({live: this._plain(S.liveTxt),
                    live_think: this._plain(S.liveThink)});
    if (near) S.scroll.scrollTop = S.scroll.scrollHeight;
  },

  /* The snapshot carries no events and no live text — both have their own
     frame — so they are filled back in from what this pane already holds
     before handing it to the ordinary ingest path. */
  _onSnap(d) {
    const S = this._s;
    if (!d.running && !d.starting) {
      if (!(d.subagents > 0)) { S.liveTxt.clear(); S.liveThink.clear(); }
      else { S.liveTxt.delete(''); S.liveThink.delete(''); }
    } else if (d.activity && (d.activity.phase === 'tool' || d.activity.phase === 'thinking')) {
      S.liveTxt.delete('');
    }
    d.events = [];
    d.live = this._plain(S.liveTxt);
    d.live_think = this._plain(S.liveThink);
    this._ingest(d);
  },

  /* Mobile browsers suspend sockets while a tab is hidden or locked; recover on
     return instead of leaving a stale "writing…" pill until the 45 s stall timer. */
  _onVis(persisted) {
    const S = this._s;
    if (!S || S.dead) return;
    if (document.hidden) { S.hiddenAt = Date.now(); return; }
    const away = S.hiddenAt ? Date.now() - S.hiddenAt : 0;
    S.hiddenAt = 0;
    if (S.pollOn) { this._poll(); return; }
    if (!S.streamOn) {
      if (S.reT || persisted || away > 1500) this._restream();
      return;
    }
    const silent = S.lastFrameAt ? Date.now() - S.lastFrameAt : 0;
    if (persisted || silent > 18000 || away > 1500) { window.WB.agentWS?.refresh(); this._restream(); }
  },

  _plain(m) { const o = {}; m.forEach((v, k) => { o[k] = v; }); return o; },

  _stopPoll() {
    const S = this._s;
    if (!S) return;
    S.pollOn = false;
    S.pollGen++;              // discards any reply already in flight
    clearInterval(S.timer);
    S.timer = null;
  },

  _startPoll() {
    const S = this._s;
    clearInterval(S.timer);
    S.pollOn = true;
    // Always polling while mounted. A background subagent can finish minutes
    // after its turn's result, and its text has to land when it does.
    // Adaptive. A flat 600ms made a running turn arrive in lurches — the
    // CLI emits whole blocks, so a slow poll turns 'streaming' into a
    // paragraph appearing at once — while still costing a request every
    // 600ms with nothing happening. Fast while busy, lazy while idle.
    const beat = () => {
      clearInterval(S.timer);
      const isPhone = document.documentElement.classList.contains('phone-shell');
      const ms = isPhone ? (S.running ? 1500 : 5000) : (S.running ? 140 : 900);
      S.timer = setInterval(() => { if (!document.hidden) this._poll(); }, ms);
      S.beatAt = S.running;
    };
    S.rebeat = () => { if (S.pollOn && S.beatAt !== S.running) beat(); };
    beat();
    this._poll();
  },

  /* The header's name follows the server's within seconds (two of six panes kept the old long names after a
     rename). The stream's snapshot frame carries it, but a pane that missed one (a stalled socket, a busy page) kept the
     old name until a reload. One light read every few seconds, only while the stream is up (without it the poll paints
     it), takes the name and title and nothing else: `lite` skips the snapshot and the events (routes.py _poll). */
  async _nameWatch() {
    const S = this._s;
    if (!S || S.dead || !S.streamOn || S.polling || S.renaming || !S.snap || document.hidden) return;
    const d = await WB.get('/api/agent/poll', {key: S.key, lite: 1, viewer: S.viewer}).catch(() => null);
    if (!d || d.error || S.dead || S.renaming || !S.snap) return;
    if ((d.name || '') === (S.snap.name || '') && (d.title || '') === (S.snap.title || '')) return;
    S.snap.name = d.name; S.snap.title = d.title;
    this._paint(S.snap);
  },

  async _poll() {
    const S = this._s;
    // Several places call this by hand to refresh right after a write. While
    // the stream is healthy it IS the transport, and a poll on the same
    // cursor would deliver — and render — the same events a second time.
    if (S && S.streamOn) return;
    if (S && S.rebeat) S.rebeat();
    if (!S || S.dead || S.polling) return;
    S.polling = true;
    const gen = S.pollGen;
    try {
      const d = await WB.get('/api/agent/poll',
        {key: S.key, since: S.since, viewer: S.viewer});
      // The stream came up while this was in flight: its own frames carry the
      // same cursor, and ingesting both would render those events twice.
      if (!S || S.dead || S.pollGen !== gen || d.error) return;
      this._ingest(d);
    } finally { S.polling = false; }
  },
};
