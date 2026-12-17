/* Walk Mode (panes/walk.py): speech to speech with the Workbench through headphones ("put my headphones on and walk
   around the city ... orchestrate stuff in my workbench just talking").

   The phone is a microphone and a loudspeaker; the walk lives on the server.
     mic ─► worklet: 16 kHz s16le, 40 ms frames ─► WebSocket /api/walk/ws (the 8390 door, its cookie) ─► the model
     model audio 24 kHz s16le ◄─ same socket ─► worklet player (a ring that "flush" empties at once: barge-in)
   A dropped socket reconnects to the same walk (?walk=<id>), so a Wi-Fi to 5G switch costs a second, not the conversation.
   With the screen on the walk is certain; the Pocket button blacks it and locks touch (hold 1 s to leave), which is the way to
   keep the mic in a pocket: Chrome on Android 15 stops a web page's mic soon after the screen locks (crbug 374374232,
   PHONE.md §1.1). If that happens anyway the page says so, and the walk resumes when the phone wakes. */
(() => {
  const H = {'Content-Type': 'application/json', 'X-Workbench': '1'};
  const FRAME = 640;                            // 40 ms at 16 kHz
  const GATE_IDLE = 0.0055;                     // ~180 int16 (-45 dBFS): catches soft phone/headset speech while silencing idle hiss
  const GATE_IDLE_MAX = 0.013;                  // adaptive wind/traffic ceiling so steady outdoor noise stays muted without dropping speech
  const GATE_SPEAK = 0.018;                     // ~590 int16 (-35 dBFS): higher floor while AI speaks stops faint bleed causing false barge-in
  const GATE_PREROLL = 0.003;                   // ~98 int16: frames above hiss floor buffered (2 frames = 80 ms) so consonant onsets are never clipped
  const PREROLL_FRAMES = 2;
  const GATE_HANG_MS = 900;                     // hold gate open across natural intra-sentence pauses so phrases stay whole
  const SILENCE_FRAME = new ArrayBuffer(FRAME * 2);
  const store = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (_) {} return null; };
  const $ = (sel, root) => (root || document).querySelector(sel);
  const el = (tag, attrs, kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'text') n.textContent = v; else if (k === 'html') n.innerHTML = v;
      else if (k.startsWith('on')) n.addEventListener(k.slice(2), v); else if (v !== false && v != null) n.setAttribute(k, v === true ? '' : v);
    }
    for (const c of kids || []) if (c) n.append(c);
    return n;
  };
  const svg = d => `<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
  const ICON = {
    mic: svg('<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>'),
    micOff: svg('<path d="M3 3l18 18M9 9v2a3 3 0 0 0 5.1 2.1M15 9.3V6a3 3 0 0 0-5.7-1.3M19 11a7 7 0 0 1-1.1 3.7M5 11a7 7 0 0 0 10.9 5.8M12 18v3"/>'),
    pocket: svg('<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>'),
    end: svg('<path d="M5 5l14 14M19 5L5 19"/>'),
    chev: svg('<path d="M6 9l6 6 6-6"/>'),
  };

  const S = {on: false, ended: false, walk: store('wb.walk.id') || '', state: 'off', muted: false, provider: store('wb.walk.provider') || 'gemini',
    brain: store('wb.walk.brain') || '', brainTitle: '', brainModel: '', label: 'Gemini Live', free: true, providers: [], brains: [], lines: [], partial: {tin: '', ai: ''},
    level: 0, play: 0, buffered: 0, started: 0, lat: null, err: '', micAt: 0, micLost: false,
    audioSuspended: false, audioStalled: false, playAt: 0, audioRxAt: 0, pocket: false, retry: 0, token: ''};
  let ws = null, ac = null, mic = null, cap = null, player = null, srcNode = null, wakeLock = null, keep = null, keepSrc = '';
  let root = null, raf = 0, clockT = 0, watchT = 0, retryT = 0, holdT = 0, endT = 0, gateUntil = 0, connGen = 0, resuming = false;
  let noiseFloor = 0, preRoll = [];

  /* ── network ── */
  async function token() {
    const r = await fetch('/api/agent/state?history=0&project=workspace', {headers: {'X-Workbench': '1'}});
    if (r.status === 401) window.dispatchEvent(new Event('wb:auth-required'));
    return (await r.json()).token || '';
  }
  async function post(path, body) {
    const r = await fetch(path, {method: 'POST', headers: H, body: JSON.stringify(body)});
    if (r.status === 401) window.dispatchEvent(new Event('wb:auth-required'));
    return {status: r.status, body: await r.json().catch(() => ({}))};
  }
  function device() {
    let d = store('wb.walk.device');
    if (!d || !/^[A-Za-z0-9_.:-]{4,80}$/.test(d)) {
      d = 'walk-' + (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2));
      store('wb.walk.device', d);
    }
    return d;
  }
  async function ticket() {
    if (!S.token) S.token = await token();
    let r = await post('/api/walk/ticket', {token: S.token, device: device()});
    if (r.status === 403) { S.token = await token(); r = await post('/api/walk/ticket', {token: S.token, device: device()}); }
    if (!r.body.ticket) throw new Error(r.body.error || 'walk refused (' + r.status + ')');
    return r.body;
  }
  function currentChat() {
    try { const d = WB.diag(), c = d.cells[d.active]; return (c && c.agentKey) || ''; } catch (_) { return ''; }
  }
  async function connect() {
    clearTimeout(retryT);
    if (!S.on || S.ended) return;
    const gen = ++connGen;
    let t;
    try { t = await ticket(); } catch (e) { if (gen !== connGen) return; S.err = String(e.message || e); paint(); return retry(); }
    // a later connect (a wake while this ticket was on its way) or End took over: a second socket would be a second walk
    if (gen !== connGen || !S.on || S.ended) return;
    S.providers = t.providers || []; S.brains = t.brains || [];
    const keys = S.brains.map(b => b.key);
    // his own pick stays; else an open Gemini 4 Neon chat (the server lists them first), else the chat in front, else the latest
    if (!keys.includes(S.brain)) S.brain = (S.brains.find(b => b.neon) || {}).key || (keys.includes(currentChat()) ? currentChat() : (keys[0] || ''));
    if (t.walk && !S.walk) S.walk = t.walk;     // a walk this phone left running (a reload): pick it up
    const q = new URLSearchParams({ticket: t.ticket, provider: S.provider, brain: S.brain});
    if (S.walk) q.set('walk', S.walk);
    if (ws) { try { ws.close(); } catch (_) {} ws = null; }
    const sock = ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/api/walk/ws?' + q);
    sock.binaryType = 'arraybuffer';
    sock.onopen = () => { S.retry = 0; S.err = ''; paint(); };
    sock.onmessage = e => {
      if (typeof e.data !== 'string') {
        S.audioRxAt = Date.now();
        if (ac && ac.state !== 'running') { ac.resume().catch(() => {}); syncAudioState(); }
        if (player) player.port.postMessage(e.data, [e.data]);
        return;
      }
      let m; try { m = JSON.parse(e.data); } catch (_) { return; }
      onMsg(m);
    };
    sock.onclose = () => { if (ws === sock) { ws = null; if (S.on && !S.ended) { S.state = 'reconnecting'; paint(); retry(); } } };
  }
  function retry() {
    if (!S.on || S.ended) return;
    clearTimeout(retryT);
    const ms = Math.min(5000, 400 * 2 ** S.retry++);
    retryT = setTimeout(connect, ms);
  }
  const send = obj => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); };

  /* ── messages from the walk ── */
  function onMsg(m) {
    switch (m.t) {
      case 'state':
        S.walk = m.walk; store('wb.walk.id', m.walk);
        S.state = m.state; S.label = m.label; S.provider = m.provider; S.brain = m.brain || S.brain; S.brainTitle = m.brain_title || ''; S.brainModel = m.brain_model || '';
        S.muted = !!m.muted; S.started = (m.started || Date.now() / 1000) * 1000;
        S.lines = (m.lines || []).slice(); S.free = !!(S.providers.find(p => p.name === m.provider) || {}).free;
        if (m.error) S.err = m.error;
        break;
      case 'state_only': if (!S.fatal) S.state = m.state; break;
      case 'heard': case 'said': {
        const who = m.t === 'heard' ? 'tin' : 'ai';
        if (!m.final) { S.partial[who] = m.text; break; }
        S.partial[who] = '';
        let at = S.lines.length;
        if (who === 'tin') while (at > 0 && S.lines[at - 1].who === 'tool') at--;
        S.lines.splice(at, 0, {who, text: m.text, cut: m.cut});
        break;
      }
      case 'interrupted': if (player) player.port.postMessage('flush'); S.play = 0; S.buffered = 0; break;
      case 'tool': {
        const id = m.name + ':' + (m.phase === 'run' ? Date.now() : '');
        if (m.phase === 'run') { S.lines.push({who: 'tool', name: m.name, label: m.label + '…', phase: 'run', id}); }
        else {
          const open = [...S.lines].reverse().find(l => l.who === 'tool' && l.name === m.name && l.phase === 'run');
          if (open) Object.assign(open, {label: m.label, phase: m.phase}); else S.lines.push({who: 'tool', name: m.name, label: m.label, phase: m.phase});
        }
        break;
      }
      case 'whisper': S.lines.push({who: 'wb', text: m.text}); break;
      case 'latency': S.lat = m.ms; break;
      case 'muted': S.muted = !!m.on; break;
      case 'brain': S.brain = m.key; S.brainTitle = m.title; S.brainModel = m.model || ''; store('wb.walk.brain', m.key); break;
      case 'error': S.err = m.error; if (m.fatal) { S.state = 'error'; S.fatal = true; } break;
      case 'recap':                             // the walk ended on its own (the voice service gave up): keep the reason on screen, End shows it
        if (!S.ended && S.fatal) { S.recap = m.recap; stopLocal(); break; }
        showRecap(m.recap); return;
      default: return;
    }
    if (S.lines.length > 200) S.lines.splice(0, S.lines.length - 200);
    paint();
  }

  /* ── audio ── */
  const CAP = `registerProcessor('walk-cap', class extends AudioWorkletProcessor {
    constructor() { super(); this.ratio = sampleRate / 16000; this.pos = 0; this.sum = 0; this.cnt = 0; this.buf = new Int16Array(${FRAME}); this.n = 0; }
    process(inputs) {
      const c = inputs[0] && inputs[0][0];
      if (!c) return true;
      for (let i = 0; i < c.length; i++) {
        this.sum += c[i]; this.cnt++; this.pos++;
        if (this.pos >= this.ratio) {
          this.pos -= this.ratio;
          const v = Math.max(-1, Math.min(1, this.sum / this.cnt)); this.sum = 0; this.cnt = 0;
          this.buf[this.n++] = v * 32767;
          if (this.n === ${FRAME}) { this.port.postMessage(this.buf.buffer, [this.buf.buffer]); this.buf = new Int16Array(${FRAME}); this.n = 0; }
        }
      }
      return true;
    } });`;
  const PLAY = `registerProcessor('walk-play', class extends AudioWorkletProcessor {
    constructor() {
      super(); this.q = []; this.cur = null; this.p = 0; this.rem = null; this.step = 24000 / sampleRate; this.t = 0; this.ss = 0; this.k = 0;
      this.port.onmessage = e => {
        if (e.data === 'flush') { this.q = []; this.cur = null; this.p = 0; this.rem = null; return; }
        let bytes = new Uint8Array(e.data);
        if (!bytes.length) return;
        if (this.rem !== null) {
          const merged = new Uint8Array(bytes.length + 1);
          merged[0] = this.rem; merged.set(bytes, 1);
          bytes = merged; this.rem = null;
        }
        if (bytes.length & 1) {
          this.rem = bytes[bytes.length - 1];
          bytes = bytes.subarray(0, bytes.length - 1);
        }
        if (bytes.length >= 2) this.q.push(new Int16Array(bytes.buffer, bytes.byteOffset, bytes.length >> 1));
      };
    }
    process(_, outs) {
      const o = outs[0][0];
      for (let k = 0; k < o.length; k++) {
        while (this.cur && this.p >= this.cur.length) { this.p -= this.cur.length; this.cur = this.q.shift() || null; }
        if (!this.cur) { this.cur = this.q.shift() || null; this.p = 0; if (!this.cur) { o[k] = 0; continue; } }
        const i = this.p | 0, a = this.cur[i], b = i + 1 < this.cur.length ? this.cur[i + 1] : a;
        const v = (a + (b - a) * (this.p - i)) / 32768; o[k] = v; this.ss += v * v; this.k++; this.p += this.step;
      }
      for (let c = 1; c < outs[0].length; c++) outs[0][c].set(o);
      this.t += o.length;
      if (this.t >= sampleRate / 15) {
        let left = this.cur ? this.cur.length - this.p : 0; for (const x of this.q) left += x.length;
        this.port.postMessage({lvl: this.k ? Math.sqrt(this.ss / this.k) : 0, ms: left / 24}); this.t = 0; this.ss = 0; this.k = 0;
      }
      return true;
    } });`;
  const blobUrl = code => URL.createObjectURL(new Blob([code], {type: 'text/javascript'}));
  function syncAudioState() {
    const blocked = !!(S.on && !S.ended && ac && (ac.state !== 'running' || S.audioStalled));
    if (blocked !== S.audioSuspended) { S.audioSuspended = blocked; paint(); }
  }
  function ensureContext() {
    if (ac && ac.state !== 'closed') return;
    ac = new AudioContext({latencyHint: 'interactive'});
    ac.onstatechange = () => {
      if (!S.on || S.ended || !ac) return;
      if (ac.state !== 'running') { S.audioSuspended = true; ac.resume().catch(() => {}); paint(); }
      else { S.audioStalled = false; syncAudioState(); }
    };
    if (ac.state !== 'running') ac.resume().catch(() => {});
  }
  async function mountWorklets() {
    if (player || !ac) return;
    const ctx = ac, pu = blobUrl(PLAY), cu = blobUrl(CAP);
    try { await ctx.audioWorklet.addModule(pu); await ctx.audioWorklet.addModule(cu); }
    finally { URL.revokeObjectURL(pu); URL.revokeObjectURL(cu); }
    if (!S.on || S.ended || ac !== ctx) return;
    player = new AudioWorkletNode(ctx, 'walk-play', {numberOfInputs: 0, outputChannelCount: [2]});
    player.port.onmessage = e => {
      S.play = e.data.lvl; S.buffered = e.data.ms; S.playAt = Date.now();
      if (S.audioStalled) { S.audioStalled = false; syncAudioState(); }
    };
    player.connect(ctx.destination);
    S.playAt = Date.now();
  }
  function attachMic() {
    if (srcNode) try { srcNode.disconnect(); } catch (_) {}
    if (!cap) {
      cap = new AudioWorkletNode(ac, 'walk-cap');
      const z = ac.createGain(); z.gain.value = 0; cap.connect(z); z.connect(ac.destination);     // a worklet runs only when it reaches the output
      cap.port.onmessage = e => {
        const pcm = new Int16Array(e.data);
        let s = 0; for (let i = 0; i < pcm.length; i += 4) s += pcm[i] * pcm[i];
        const rms = Math.sqrt(s / (pcm.length / 4)) / 32768;
        const now = Date.now();
        S.level = rms; S.micAt = now; S.micLost = false;
        if (ws && ws.readyState === 1 && !S.muted) {
          const speaking = S.buffered > 60 || S.play > 0.01;
          const adaptiveIdle = Math.min(GATE_IDLE_MAX, Math.max(GATE_IDLE, noiseFloor * 2.5));
          const thresh = speaking ? GATE_SPEAK : adaptiveIdle;
          const wasOpen = now <= gateUntil;
          if (rms >= thresh) {
            if (!wasOpen && preRoll.length) {
              for (const prev of preRoll) ws.send(prev);
              preRoll = [];
            }
            gateUntil = now + GATE_HANG_MS;
          } else if (!wasOpen && !speaking) {
            noiseFloor = noiseFloor ? noiseFloor * 0.98 + rms * 0.02 : Math.min(rms, GATE_IDLE / 3);
            if (rms >= GATE_PREROLL) {
              preRoll.push(e.data);
              if (preRoll.length > PREROLL_FRAMES) preRoll.shift();
            } else {
              preRoll = [];
            }
          }
          ws.send(now <= gateUntil ? e.data : SILENCE_FRAME);
        }
      };
    }
    srcNode = ac.createMediaStreamSource(mic); srcNode.connect(cap);
    S.micAt = Date.now(); S.micLost = false;
  }
  async function audioUp() {
    ensureContext();
    if (ac.state !== 'running') await ac.resume().catch(() => {});
    if (!S.on || S.ended || !ac) return;
    await mountWorklets();
    if (!S.on || S.ended || !ac) return;
    await micUp();
    // Android Chrome switches to MODE_IN_COMMUNICATION when getUserMedia({echoCancellation:true}) resolves,
    // which can suspend an AudioContext created before the await. Always resume after micUp().
    if (ac && ac.state !== 'running') await ac.resume().catch(() => {});
    syncAudioState();
  }
  async function micUp() {
    if (!S.on || S.ended || !ac) return;
    if (mic && mic.getAudioTracks().some(t => t.readyState === 'live')) { attachMic(); return; }
    const s = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1}});
    if (!S.on || S.ended || !ac) { s.getTracks().forEach(t => t.stop()); return; }
    if (mic) mic.getTracks().forEach(t => t.stop());
    mic = s;
    mic.getAudioTracks().forEach(t => { t.onended = () => { S.micLost = true; paint(); }; });
    attachMic();
  }
  function closeAudioNodes() {
    if (srcNode) try { srcNode.disconnect(); } catch (_) {}
    if (player) { player.port.onmessage = null; try { player.port.postMessage('flush'); } catch (_) {} try { player.disconnect(); } catch (_) {} }
    if (cap) { cap.port.onmessage = null; try { cap.disconnect(); } catch (_) {} }
    srcNode = player = cap = null;
    if (ac) { ac.onstatechange = null; const old = ac; ac = null; if (old.state !== 'closed') old.close().catch(() => {}); }
  }
  async function resumeAudio() {
    if (!S.on || S.ended || resuming) return;
    resuming = true;
    try {
      if (keep && keep.paused) keep.play().catch(() => {});
      if (!ac || ac.state === 'closed' || S.audioStalled) {
        closeAudioNodes(); S.audioStalled = false;
        ensureContext(); await mountWorklets();
        if (!S.on || S.ended || !ac) return;
        if (mic && mic.getAudioTracks().some(t => t.readyState === 'live')) attachMic();
        else await micUp();
      }
      if (ac && ac.state !== 'running') await ac.resume().catch(() => {});
      S.audioStalled = false; syncAudioState(); paint();
    } finally { resuming = false; }
  }
  function audioDown() {
    if (mic) mic.getTracks().forEach(t => t.stop());
    mic = null; closeAudioNodes();
    gateUntil = 0; noiseFloor = 0; preRoll = [];
    S.audioSuspended = false; S.audioStalled = false; S.play = 0; S.buffered = 0;
  }

  /* ── staying alive: wake lock, a quiet keep-alive loop for the media session, lock-screen and headset buttons ── */
  function keepAlive() {
    if (!keepSrc) {
      const n = 8000 * 10, b = new ArrayBuffer(44 + n * 2), v = new DataView(b);
      const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
      w(0, 'RIFF'); v.setUint32(4, 36 + n * 2, true); w(8, 'WAVEfmt '); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
      v.setUint32(24, 8000, true); v.setUint32(28, 16000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true); w(36, 'data'); v.setUint32(40, n * 2, true);
      for (let i = 0; i < n; i++) v.setInt16(44 + i * 2, Math.round(33 * Math.sin(2 * Math.PI * 15 * i / 8000)), true);    // -60 dBFS, under hearing, over Chrome's "audible" bar
      keepSrc = URL.createObjectURL(new Blob([b], {type: 'audio/wav'}));
    }
    return keepSrc;
  }
  async function lockOn() {
    try {
      if (!navigator.wakeLock || (wakeLock && !wakeLock.released)) return;
      const l = await navigator.wakeLock.request('screen');
      if (!S.on || S.ended) l.release().catch(() => {}); else wakeLock = l;   // the walk stopped while the lock was asked for
    } catch (_) { wakeLock = null; }
  }
  function media(on) {
    const ms = navigator.mediaSession;
    if (!ms) return;
    const acts = {pause: () => mute(true), play: () => mute(false), stop: () => end()};
    for (const [a, f] of Object.entries(acts)) try { ms.setActionHandler(a, on ? f : null); } catch (_) {}
    if (!on) { ms.metadata = null; ms.playbackState = 'none'; return; }
    if (window.MediaMetadata) ms.metadata = new MediaMetadata({title: 'Walk · ' + (S.brainTitle || 'Workbench'), artist: word(), album: 'Workbench'});
    ms.playbackState = S.muted ? 'paused' : 'playing';
  }
  function wake() {                             // back from hidden, a network change: everything that may have died comes back
    if (!S.on || S.ended) return;
    if (ac && ac.state !== 'running') ac.resume().then(syncAudioState).catch(() => {});
    if (keep && keep.paused) keep.play().catch(() => {});
    if (!document.hidden) lockOn();
    if (S.micLost || !mic || !mic.getAudioTracks().some(t => t.readyState === 'live')) {
      micUp().then(() => (ac && ac.state !== 'running' ? ac.resume().catch(() => {}) : null)).then(() => { syncAudioState(); paint(); }).catch(() => {});
    }
    if (!ws) { S.retry = 0; connect(); }
  }
  function watch() {                            // a mic that stops delivering or a suspended/stalled audio context is said out loud on screen
    if (!S.on || S.ended) return;
    const now = Date.now();
    if (S.micAt && now - S.micAt > 3000 && !S.micLost) { S.micLost = true; paint(); }
    if (ac && ac.state !== 'running') {
      ac.resume().catch(() => {});
      if (!S.audioSuspended) { S.audioSuspended = true; paint(); }
    } else if (ac && player && S.audioRxAt && now - S.audioRxAt < 5000 && S.playAt && now - S.playAt > 2500) {
      if (!S.audioStalled) { S.audioStalled = true; syncAudioState(); }
    }
  }

  /* ── controls ── */
  async function open() {
    if (S.on) { root.hidden = false; return; }
    build();
    clearTimeout(endT);                         // the last walk's no-recap fallback must not end this one
    Object.assign(S, {on: true, ended: false, state: 'connecting', err: '', lines: [], partial: {tin: '', ai: ''}, lat: null, retry: 0, recap: null, fatal: false,
      audioSuspended: false, audioStalled: false, playAt: 0, audioRxAt: 0});
    root.hidden = false; $('.walk-recap', root).hidden = true;
    paint();
    ensureContext();                            // create & unlock AudioContext synchronously inside the tap before any await
    lockOn();
    try { await audioUp(); } catch (e) {
      // no mic: nothing stays held (the audio, the screen), End closes, and the next open asks for the mic again
      S.on = false; audioDown();
      if (wakeLock) { wakeLock.release().catch(() => {}); wakeLock = null; }
      S.err = 'Microphone: ' + (e.message || e.name); S.state = 'error'; paint(); return;
    }
    if (!S.on || S.ended) { audioDown(); return; }
    keep = keep || new Audio(); keep.src = keepAlive(); keep.loop = true; keep.play().catch(() => {});
    media(true);
    connect();
    clearInterval(clockT); clockT = setInterval(() => { if (!document.hidden) paint(); }, 1000);
    clearInterval(watchT); watchT = setInterval(watch, 1000);
    cancelAnimationFrame(raf); raf = requestAnimationFrame(frame);
  }
  function mute(on) {
    S.muted = on === undefined ? !S.muted : !!on;
    if (S.muted) { gateUntil = 0; preRoll = []; }
    send({t: 'mute', on: S.muted});
    paint(); media(true);
  }
  function end() {
    if (S.recap) { const r = S.recap; S.recap = null; S.ended = true; return showRecap(r); }
    if (!S.on) return root && close();       // a walk that never started (no mic): End closes it
    send({t: 'end'});
    S.ended = true;
    stopLocal();
    endT = setTimeout(() => { if (!$('.walk-recap', root).dataset.id) showRecap(null); }, 4000);   // no recap from the walk: show what we have
  }
  function stopLocal() {
    S.on = false;
    clearInterval(clockT); clearInterval(watchT); clearTimeout(retryT); clearTimeout(holdT); cancelAnimationFrame(raf);
    audioDown();
    if (keep) { keep.pause(); keep.removeAttribute('src'); keep.load(); }
    if (wakeLock) { wakeLock.release().catch(() => {}); wakeLock = null; }
    media(false);
    pocket(false);
    store('wb.walk.id', '');
    S.walk = '';
    paint();
  }
  function close() {
    if (S.on) return;
    root.hidden = true;
    if (ws) try { ws.close(); } catch (_) {}
    ws = null;
  }
  function pocket(on) {
    S.pocket = !!on;
    const layer = $('.walk-pocket', root);
    if (!layer) return;
    layer.hidden = !S.pocket;
    if (S.pocket) { lockOn(); if (root.requestFullscreen && !document.fullscreenElement) root.requestFullscreen({navigationUI: 'hide'}).catch(() => {}); }
    else if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  }
  function holdStart(e) {
    e.preventDefault(); clearTimeout(holdT);
    const ring = $('.walk-pocket-hold', root); ring.classList.add('on');
    holdT = setTimeout(() => { ring.classList.remove('on'); pocket(false); }, 1000);
  }
  function holdEnd(e) { e.preventDefault(); clearTimeout(holdT); $('.walk-pocket-hold', root).classList.remove('on'); }

  function sheet(title, rows) {
    const wrap = el('div', {class: 'walk-sheetwrap', onclick: e => { if (e.target === wrap) wrap.remove(); }}, [
      el('div', {class: 'walk-sheet'}, [el('h3', {text: title}), ...rows])]);
    root.append(wrap);
    return wrap;
  }
  function pickBrain() {
    const w = sheet('Brain and Commander', S.brains.length ? S.brains.map(b => el('button', {class: 'walk-opt' + (b.key === S.brain ? ' on' : ''), type: 'button',
      onclick: () => { S.brain = b.key; S.brainTitle = b.title; S.brainModel = b.model_label || ''; store('wb.walk.brain', b.key); send({t: 'brain', key: b.key}); w.remove(); paint(); }},
      [el('span', {text: b.title}), el('small', {text: [b.model_label, b.project, b.busy ? 'working' : ''].filter(Boolean).join(' · ')})])) : [el('p', {class: 'walk-dim', text: 'No chat of yours is open.'})]);
  }
  function pickProvider() {
    const w = sheet('Voice', S.providers.map(p => el('button', {class: 'walk-opt' + (p.name === S.provider ? ' on' : ''), type: 'button', disabled: !p.ok,
      onclick: () => { if (p.name === S.provider) return w.remove(); store('wb.walk.provider', p.name); S.provider = p.name; w.remove(); restart(); }},
      [el('span', {text: p.label}), el('small', {text: p.ok ? p.model + (p.free ? ' · free' : '') : p.why})])));
  }
  function restart() { send({t: 'end'}); S.walk = ''; store('wb.walk.id', ''); if (ws) try { ws.close(); } catch (_) {} ws = null; S.lines = []; connect(); }

  /* ── drawing ── */
  function word() {
    if (S.ended) return 'Ended';
    if (S.state === 'error') return 'Stopped';
    if (S.micLost) return 'Mic lost: wake the phone';
    if (S.audioSuspended) return 'Audio paused';
    if (S.state === 'connecting') return 'Connecting';
    if (S.state === 'reconnecting' || (S.on && !ws)) return 'Reconnecting';
    if (S.muted) return 'Muted';
    if (S.buffered > 60 || S.play > 0.01) return 'Speaking';
    if ([...S.lines].reverse().find(l => l.who === 'tool')?.phase === 'run') return 'Working';
    return 'Listening';
  }
  function mode() {
    const w = word();
    return {Speaking: 'speak', Working: 'work', Muted: 'mute', Listening: 'listen', Connecting: 'wait', Reconnecting: 'wait', Stopped: 'err', Ended: 'wait'}[w] || 'err';
  }
  function frame() {
    if (!root || root.hidden) return;
    const orb = $('.walk-orb', root), m = mode();
    const lvl = m === 'speak' ? S.play * 4 : (m === 'listen' ? S.level * 6 : 0);
    orb.style.setProperty('--lvl', Math.min(1, lvl).toFixed(3));
    raf = requestAnimationFrame(frame);
  }
  const mmss = s => { s = Math.max(0, Number(s) || 0); return `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`; };
  function line(l) {
    if (l.who === 'tool') return el('div', {class: 'walk-pill ' + (l.phase || '')}, [el('span', {text: (l.phase === 'ok' ? '✓ ' : l.phase === 'run' ? '' : l.phase === 'gate' ? '⚠ ' : '✕ ') + l.label})]);
    return el('div', {class: 'walk-line ' + l.who + (l.cut ? ' cut' : '')}, [l.who === 'wb' ? el('b', {text: 'Workbench '}) : null, el('span', {text: l.text})]);
  }
  function paint() {
    if (!root) return;
    const m = mode();
    root.dataset.mode = m;
    $('.walk-word', root).textContent = word();
    $('.walk-sub', root).textContent = S.err ? S.err : (S.lat != null ? `${S.lat} ms` : '');
    $('.walk-sub', root).classList.toggle('err', !!S.err);
    $('.walk-audio-warn', root).hidden = !S.audioSuspended;
    $('.walk-prov', root).textContent = (S.label || 'Gemini Live') + (S.free ? ' · free' : '');
    const br = S.brains.find(b => b.key === S.brain) || {}, bm = (S.brainModel || br.model_label || '').replace(/^Gemini [\d.]+ /, '');   // 'Neon', 'Flash': the header is narrow
    $('.walk-brain span', root).textContent = (S.brainTitle || br.title || 'no chat') + (bm ? ' · ' + bm : '');
    $('.walk-time', root).textContent = S.on && S.started ? mmss(Date.now() / 1000 - S.started / 1000) : '';
    const mb = $('.walk-mute', root);
    mb.innerHTML = S.muted ? ICON.micOff : ICON.mic; mb.append(el('span', {text: S.muted ? 'Unmute' : 'Mute'}));
    mb.setAttribute('aria-pressed', S.muted ? 'true' : 'false');
    const t = $('.walk-talk', root), atEnd = t.scrollHeight - t.scrollTop - t.clientHeight < 40;
    t.replaceChildren(...[...S.lines.slice(-40).map(line),
      S.partial.tin ? el('div', {class: 'walk-line tin live'}, [el('span', {text: S.partial.tin})]) : null,
      S.partial.ai ? el('div', {class: 'walk-line ai live'}, [el('span', {text: S.partial.ai})]) : null].filter(Boolean));
    if (!S.lines.length && !S.partial.tin && !S.partial.ai)
      t.append(el('p', {class: 'walk-hint', text: 'Just talk. Questions go to your brain chat, tasks to its Commander; what runs, the antenna and todos answer here.'}));
    if (atEnd) t.scrollTop = t.scrollHeight;
    $('.walk-pocket-word', root).textContent = word();
    $('.walk-pocket', root).dataset.mode = m;
    if (S.on) media(true);
  }
  function showRecap(r) {
    const box = $('.walk-recap', root);
    box.dataset.id = r ? r.id : 'local';
    box.hidden = false;
    S.on = false; S.ended = true;
    const tools = (r && r.tools) || [], notes = (r && r.notes) || [], sent = (r && r.sent) || [], ups = (r && r.updates) || [];
    const eur = v => !Number.isFinite(v) ? '€0' : v < 0.01 ? 'under €0.01' : '€' + v.toFixed(2);
    const cost = r && r.cost ? (r.cost.free_tier ? `€0 on the free key (${eur(r.cost.paid_eur)} at the paid rate)` : eur(r.cost.eur)) : '';
    const long = m => !Number.isFinite(m) ? '' : m < 1 ? `${Math.max(1, Math.round(m * 60))} s` : `${Math.round(m)} min`;
    const sec = (title, items) => items.length ? el('section', {}, [el('h4', {text: title}), ...items]) : null;
    box.replaceChildren(el('div', {class: 'walk-recap-in'}, [
      el('h2', {text: r && Number.isFinite(r.minutes) ? `${long(r.minutes)} walk` : 'Walk ended'}),
      el('p', {class: 'walk-dim', text: r ? [r.label, r.date, cost, r.latency_p50_ms != null ? `replies in ${r.latency_p50_ms} ms (median)` : ''].filter(Boolean).join(' · ') : 'The recap did not arrive; the walk is saved on the server.'}),
      sec('Sent to ' + (r && r.brain || 'your chat'), sent.map(x => el('div', {class: 'walk-row'}, [el('span', {text: (x.what === 'ask' ? 'Asked: ' : 'To Commander: ') + x.about})]))),
      sec('Heard back', ups.map(x => el('div', {class: 'walk-row'}, [el('span', {text: x.text})]))),
      sec('Kept', notes.map(x => el('div', {class: 'walk-row'}, [el('small', {text: x.kind}), el('span', {text: x.text})]))),
      sec('Tools', tools.length ? [el('div', {class: 'walk-pills'}, tools.map(x => el('span', {class: 'walk-pill ' + (x.ok ? 'ok' : 'fail'), text: (x.ok ? '✓ ' : '✕ ') + x.label})))] : []),
      el('button', {class: 'walk-done', type: 'button', text: 'Done', onclick: () => { box.hidden = true; delete box.dataset.id; close(); }}),
    ]));
    paint();
  }

  function build() {
    if (root) return;
    root = el('div', {class: 'walk', hidden: true, role: 'dialog', 'aria-label': 'Walk mode'}, [
      el('header', {class: 'walk-head'}, [
        el('button', {class: 'walk-prov', type: 'button', onclick: pickProvider, 'aria-label': 'Voice provider'}),
        el('button', {class: 'walk-brain', type: 'button', onclick: pickBrain, 'aria-label': 'Chat that gets the work'}, [el('span'), el('i', {html: ICON.chev})]),
        el('span', {class: 'walk-time'}),
      ]),
      el('div', {class: 'walk-stage'}, [
        el('button', {class: 'walk-orb', type: 'button', 'aria-label': 'Mute or unmute', onclick: () => (S.audioSuspended ? resumeAudio() : mute())}, [el('i')]),
        el('div', {class: 'walk-word'}), el('div', {class: 'walk-sub'}),
        el('button', {class: 'walk-audio-warn', type: 'button', hidden: true, onclick: () => resumeAudio(), text: 'Sound paused — tap to enable audio'}),
      ]),
      el('div', {class: 'walk-talk', 'aria-live': 'polite'}),
      el('footer', {class: 'walk-ctl'}, [
        el('button', {class: 'walk-mute', type: 'button', onclick: () => mute()}),
        el('button', {class: 'walk-pocketbtn rec', type: 'button', onclick: () => pocket(true), html: ICON.pocket}, [el('span', {text: 'Pocket'})]),
        el('button', {class: 'walk-end', type: 'button', onclick: end, html: ICON.end}, [el('span', {text: 'End'})]),
      ]),
      el('div', {class: 'walk-pocket', hidden: true, onpointerdown: holdStart, onpointerup: holdEnd, onpointercancel: holdEnd, oncontextmenu: e => e.preventDefault()}, [
        el('div', {class: 'walk-pocket-hold'}), el('div', {class: 'walk-pocket-word'}), el('div', {class: 'walk-pocket-tip', text: 'Hold to unlock'})]),
      el('div', {class: 'walk-recap', hidden: true}),
    ]);
    document.body.append(root);
    document.addEventListener('visibilitychange', wake);
    window.addEventListener('online', wake);
    window.addEventListener('pageshow', wake);
    window.addEventListener('pagehide', () => { if (S.on) { send({t: 'end'}); stopLocal(); } if (ws) { try { ws.close(); } catch (_) {} ws = null; } });
  }

  window.WBwalk = {open, end, mute, resumeAudio, state: S};
})();
