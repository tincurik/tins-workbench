/* Pocket mode (analysis/burn-2026-10-05/units/phone-design/PHONE.md §1.2–1.5, §1.8): talk to the Workbench
   with the phone in a pocket ("keep going when the phone is shut off so i can walk around with
   it in my pocket and still fully control the workbench").

   The page is a thin microphone and loudspeaker. The pocket session on the server (panes/pocket.py) hears, runs
   voice commands, sends prompts and queues what to say until this page acks it, so a page Chrome froze loses
   nothing. Three tiers: screen on, black and touch-locked (reliable); screen off (replies still play, the mic is
   watched and its loss is spoken); frozen (recovers by itself when the page comes back).

   mic ─► worklet tap (ptt.js TAP) ─► 0.2 s pieces of 16 kHz PCM ─► /api/turn/feed, and a 1 s ring buffer
   turn done ─► WAV clip with the ring's pre-roll ─► /api/pocket/hear
   /api/pocket/next (long-poll) ─► earcon ─► /api/tts/speak chunks ─► <audio> ─► /api/pocket/ack
   keep-alive noise loop in a second <audio> (holds the media session with the screen off); Media Session buttons;
   earcons are oscillator notes; the fixed phrases are fetched at start so they play with the server gone. */
(() => {
  const H = {'Content-Type': 'application/json', 'X-Workbench': '1'};
  const RATE = 16000, PIECE_MS = 200, PRE_S = 1, MAX_TURN_S = 60;
  const LOST_MS = 3000, TICK_MS = 20000, FADE_MS = 10000, HOLD_MS = 1000, RETRY_MS = 5000, BACK_MS = 5000;
  const PHRASES = {mic: 'Microphone lost. Wake the phone to talk.', net: 'Lost the Workbench. Retrying.',
    stt: 'Speech service is down.', back: 'Back.', off: 'Pocket mode off.',
    expired: 'Phone access expired. Pocket mode off.'};
  const SILENT = 'data:audio/wav;base64,UklGRjQAAABXQVZFZm10IBAAAAABAAEAwF0AAIC7AAACABAAZGF0YRAAAAAAAAAAAAAAAAAAAAAAAAAA';
  const synth = window.speechSynthesis && window.SpeechSynthesisUtterance ? window.speechSynthesis : null;
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const store = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (_) {} return null; };

  // `state` is public: voice.js and ptt.js skip their pause-on-hidden handlers while state.on.
  const S = {on: false, opts: null, device: '', token: '', chat: {title: '', n: 0, of: 0}, running: false,
    heard: '', ring: '', word: '', micLost: false, netDown: false, standby: false, barge: true, falseBarges: 0,
    capturing: false, hearing: false, locked: false, fails: 0, seen: 0, back: false};
  const log = {earcons: [], phrases: []};
  let ac = null, tapReady = null, stream = null, nodes = null, wakeLock = null;
  let pollGen = 0, pollCtl = null, rejoinAt = 0, hiddenAt = 0, watchT = 0, tickT = 0, fadeT = 0, holdT = 0;
  const player = new Audio(), keep = new Audio();
  let keepSrc = null;
  const phraseSrc = {};

  /* ── network ── */
  async function post(path, body) {
    const r = await fetch(path, {method: 'POST', headers: H, body: JSON.stringify(body || {})});
    if (r.status === 401) window.dispatchEvent(new Event('wb:auth-required'));
    if (!r.ok) throw new Error(path + ' ' + r.status);
    return r.json();
  }
  // The pocket routes need the agent token; a server restart changes it, so a refusal fetches it once more.
  async function api(path, body) {
    const send = () => post(path, {token: S.token, device: S.device, ...body});
    try { return await send(); } catch (e) {
      if (!/ 403$/.test(e.message)) throw e;
      S.token = await token();
      return send();
    }
  }
  async function token() {
    const r = await fetch('/api/agent/state?history=0&project=' + encodeURIComponent(currentChat().project || 'workspace'),
      {headers: {'X-Workbench': '1'}});
    if (r.status === 401) window.dispatchEvent(new Event('wb:auth-required'));
    if (!r.ok) throw new Error('token ' + r.status);
    return (await r.json()).token || '';
  }
  function device() {
    let d = store('wb.pocket.device');
    if (!d || !/^[A-Za-z0-9_.:-]{4,80}$/.test(d)) {
      d = 'phone-' + (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2));
      store('wb.pocket.device', d);
    }
    return d;
  }
  function currentChat() {
    try {
      const d = WB.diag(), c = d.cells[d.active];
      const pick = c && c.agentKey ? c : d.cells.find(x => x.agentKey);
      return pick ? {key: pick.agentKey, project: pick.shown || pick.project} : {};
    } catch (_) { return {}; }
  }

  /* ── audio helpers ── */
  function wav(int16, rate) {                  // a mono 16-bit PCM WAV file
    const b = new ArrayBuffer(44 + int16.length * 2), v = new DataView(b);
    const str = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
    str(0, 'RIFF'); v.setUint32(4, 36 + int16.length * 2, true); str(8, 'WAVE'); str(12, 'fmt ');
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true); v.setUint32(24, rate, true);
    v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
    str(36, 'data'); v.setUint32(40, int16.length * 2, true);
    new Int16Array(b, 44).set(int16);
    return new Uint8Array(b);
  }
  // 10 s of a 15 Hz sine at about −63 dBFS RMS: above Chrome's audible threshold (power, not pitch), so the media
  // session and timers stay alive with the screen off, and below human hearing. White noise at this level came
  // through earbuds as constant static (01-11). 150 whole cycles, so the loop joins without a click.
  function keepAlive() {
    if (!keepSrc) {
      const x = new Int16Array(8000 * 10);
      for (let i = 0; i < x.length; i++) x[i] = Math.round(33 * Math.sin(2 * Math.PI * 15 * i / 8000));
      keepSrc = URL.createObjectURL(new Blob([wav(x, 8000)], {type: 'audio/wav'}));
    }
    return keepSrc;
  }
  const level = p => { let s = 0; for (const v of p) s += v * v; return p.length ? Math.sqrt(s / p.length) / 32768 : 0; };
  function concat(pieces) {
    const out = new Int16Array(pieces.reduce((a, p) => a + p.length, 0));
    let o = 0; for (const p of pieces) { out.set(p, o); o += p.length; }
    return out;
  }

  /* ── earcons (PHONE.md §1.5): sine notes with 10 ms ramps on one AudioContext; no files, no network ── */
  const NOTES = {
    listening: [[660, .09], [880, .13]], sent: [[440, .07]], command: [[440, .07]],
    working: [[330, .1, .1], [330, .1, .1]], tick: [[330, .04, .03]],
    reply: [[880, .09], [660, .13]], notice: [[1320, .16]], permission: [[660, .08], [880, .08], [1100, .11]],
    error: [[220, .12, .07, 'square'], [220, .12, .07, 'square'], [220, .12, .07, 'square']],
    off: [[880, .09], [660, .09], [440, .15]]};
  function earcon(name) {
    log.earcons.push(name);
    const notes = NOTES[name];
    if (!ac || !notes) return Promise.resolve();
    if (ac.state !== 'running') ac.resume().catch(() => {});
    let t = ac.currentTime + .02, last = null;
    for (const [f, d, g = .2, type = 'sine'] of notes) {
      const o = ac.createOscillator(), v = ac.createGain();
      o.type = type; o.frequency.value = f;
      v.gain.setValueAtTime(0, t); v.gain.linearRampToValueAtTime(g, t + .01);
      v.gain.setValueAtTime(g, t + d - .01); v.gain.linearRampToValueAtTime(0, t + d);
      o.connect(v); v.connect(ac.destination); o.start(t); o.stop(t + d + .01);
      t += d + .04; last = o;
    }
    // The last note's end, not a timer: hidden pages get their timers throttled.
    const ms = (t - ac.currentTime) * 1000;
    return new Promise(res => {
      const id = setTimeout(() => { last.onended = null; res(); }, ms + 500);
      last.onended = () => { clearTimeout(id); res(); };
    });
  }

  /* ── speaking: one queue; a phrase or a command's answer cuts in and the reply resumes after it ── */
  const EARCON = {reply: 'reply', notice: 'notice', permission: 'permission', error: 'error', ack: 'command'};
  let queue = [], cur = null, epoch = 0, wake = null, ttsDownAt = 0;
  let sounding = null;                         // the job whose chunk is in the player; while its next one is fetched, no job's is
  const pending = new Set();                   // ids fetched from the server and not yet acked
  const item = it => ({id: it.id, kind: it.kind, text: it.text || '', urgent: it.kind === 'ack',
    earcon: EARCON[it.kind], i: 0, at: 0, srcs: []});
  const say = text => ({kind: 'say', text, urgent: true, i: 0, at: 0, srcs: []});
  const phrase = name => ({kind: 'phrase', name, text: PHRASES[name], urgent: true, i: 0, at: 0, srcs: [],
    earcon: ['mic', 'net', 'stt'].includes(name) ? 'error' : null});
  function insert(job, front) {
    const firstPlain = queue.findIndex(j => !j.urgent);
    const at = front && job.urgent ? 0 : firstPlain < 0 ? queue.length : job.urgent || front ? firstPlain : queue.length;
    queue.splice(at, 0, job);
  }
  function enqueue(job) {
    insert(job);
    if (job.urgent && cur && !cur.urgent) hold();
    pump();
  }
  // Stop the current job where it is; it goes back to the front of the queue and resumes from there.
  function hold() {
    if (!cur) return null;
    const job = cur;
    cur = null; epoch++;
    // Only a chunk of this job has a position in the player: mid-fetch it still reads where the last chunk ended, and
    // that would seek the next chunk past its words (bughunt Q3-53). Before a resume has loaded it reads 0: keep job.at.
    if (sounding === job && player.currentTime) job.at = player.currentTime;
    sounding = null;
    player.onended = player.onerror = null; player.pause();
    if (synth) synth.cancel();
    if (wake) { const w = wake; wake = null; w(false); }
    insert(job, true);
    return job;
  }
  function drop(job) {
    if (!job) return;
    queue = queue.filter(j => j !== job);
    if (job.id) ack(job);
  }
  function ack(job) {
    pending.delete(job.id);
    api('/api/pocket/ack', {id: job.id}).catch(() => {});
  }
  async function pump() {
    if (!S.on || cur || S.standby || S.capturing || S.hearing || !queue.length) { paint(); return; }
    const job = cur = queue.shift(), token = ++epoch;
    paint();
    if (!job.begun) {
      job.begun = true;
      if (job.earcon) await earcon(job.earcon);
      if (token !== epoch) return;
    }
    const done = await speakJob(job, token);
    if (token !== epoch || !done) return;
    cur = null;
    if (job.id) ack(job);
    if (!queue.length && !S.standby && !S.micLost && !S.netDown) earcon('listening');   // your turn
    pump();
  }
  async function speakJob(job, token) {
    if (job.kind === 'phrase') {
      const src = phraseSrc[job.name];
      if (!job.logged) log.phrases.push({name: job.name, how: src ? 'kokoro' : 'browser', at: Date.now()});
      job.logged = true;
      const r = src ? await play(src, job, token) : 'ok';
      return r === 'refused' || !src ? browserSay(job.text, token) : r === 'ok';
    }
    if (!job.chunks) job.chunks = (window.WBvoice ? WBvoice.pack(job.text) : [job.text]).map(c => c.trim()).filter(Boolean);
    while (job.i < job.chunks.length) {
      if (!job.srcs[job.i]) job.srcs[job.i] = tts(job.chunks[job.i]);
      const src = await job.srcs[job.i];
      if (token !== epoch) return false;
      if (!src) {                              // Kokoro is down: the browser's voice reads the rest
        ttsDownAt = Date.now();
        return browserSay(job.chunks.slice(job.i).join(' '), token);
      }
      const next = job.i + 1;                  // made while this one plays
      if (next < job.chunks.length && !job.srcs[next]) job.srcs[next] = tts(job.chunks[next]);
      const r = await play(src, job, token);
      if (r === 'refused') return browserSay(job.chunks.slice(job.i).join(' '), token);
      if (r !== 'ok') return false;
      job.i++; job.at = 0;
    }
    return true;
  }
  function tts(text) {
    if (Date.now() - ttsDownAt < 300000) return Promise.resolve(null);
    return post('/api/tts/speak', {text}).then(r => r && r.wav ? 'data:audio/wav;base64,' + r.wav : null).catch(() => null);
  }
  // -> 'ok' when it played to the end, 'held' when hold() or stop() cut it, 'refused' when the browser said no.
  function play(src, job, token) {
    return new Promise(res => {
      const end = r => { if (wake !== done) return; wake = null; sounding = null; player.onended = player.onerror = null; res(r); };
      const done = ok => res(ok ? 'ok' : 'held');
      wake = done;
      player.onended = () => end(token === epoch ? 'ok' : 'held');
      player.onerror = () => end(token === epoch ? 'ok' : 'held');   // a broken chunk is skipped, not fatal
      player.src = src;
      sounding = job;
      // token: a seek still waiting when hold() cut this play must not land on the next job's audio
      if (job.at) player.addEventListener('loadedmetadata', () => { if (token !== epoch) return; try { player.currentTime = job.at; } catch (_) {} }, {once: true});
      player.play().catch(e => end(e && e.name === 'AbortError' ? 'held' : 'refused'));
    });
  }
  function browserSay(text, token) {
    if (!synth || !text) return Promise.resolve(true);
    const chunks = text.match(/.{1,220}(?:\s|$)|\S{1,220}/g) || [text];
    return new Promise(res => {
      wake = res;
      const next = () => {
        if (token !== epoch) return;
        if (!chunks.length) { if (wake === res) wake = null; res(true); return; }
        const u = new SpeechSynthesisUtterance(chunks.shift().trim());
        u.onend = next; u.onerror = next;
        try { synth.speak(u); } catch (_) { next(); }
      };
      next();
    });
  }

  /* ── listening: the worklet feeds pieces; the turn service (or the loudness rule) decides the turn ── */
  let frames = [], frameN = 0, feeding = false, sid = '', fresh = true, ring = [], capture = null, voicedRun = 0;
  let lastFrame = 0, turnDownAt = 0;
  const loud = {heard: false, last: 0};
  function newTurn() {
    sid = Math.random().toString(36).slice(2); fresh = true; voicedRun = 0; loud.heard = false;
  }
  function onFrame(e) {
    const f = e.data;
    lastFrame = performance.now();
    let zero = true;
    for (let i = 0; i < f.length; i++) if (f[i] !== 0) { zero = false; break; }
    if (S.micLost && !zero && micLive()) micBack();
    frames.push(f); frameN += f.length;
    // Driven by the worklet's messages rather than a timer, so a throttled hidden page still feeds on time.
    if (!feeding && ac && frameN >= ac.sampleRate * PIECE_MS / 1000) feed();
  }
  async function feed() {
    feeding = true;
    let out = null;
    try {
      const piece = WBptt.int16(frames.splice(0), ac.sampleRate / RATE);
      frameN = 0;
      const rms = level(piece);
      ring.push(piece);
      let n = ring.reduce((a, p) => a + p.length, 0);
      while (ring.length > 3 && n - ring[0].length >= (PRE_S + .6) * RATE) n -= ring.shift().length;
      if (capture) capture.pieces.push(piece);
      if (Date.now() - turnDownAt > 30000) {
        try {
          const r = await fetch('/api/turn/feed', {method: 'POST', headers: H,
            body: JSON.stringify({sid, reset: fresh, pcm: WBptt.b64(piece)})});
          out = r.ok ? await r.json() : {error: r.status};
          fresh = false;
        } catch (_) { out = {error: 'offline'}; }
        if (out.error) { turnDownAt = Date.now(); out = null; }
      }
      if (!out) out = loudness(rms);
    } finally { feeding = false; }
    if (out && S.on && stream) heard(out);
  }
  function loudness(rms) {                     // ptt.js meter(): voice above .018, the turn ends 1.4 s after it
    const now = performance.now();
    if (rms > .018) { loud.heard = true; loud.last = now; }
    const silence = loud.heard ? now - loud.last : 0;
    return {heard: loud.heard, silence, done: loud.heard && silence > 1400};
  }
  // The ring's last second before the newest `extra` pieces, then those pieces: the first word is never clipped.
  function preroll(extra) {
    const out = ring.slice(ring.length - extra);
    let n = 0;
    for (let i = ring.length - extra - 1; i >= 0 && n < PRE_S * RATE; i--) { out.unshift(ring[i]); n += ring[i].length; }
    return out;
  }
  function heard(out) {
    const voiced = !!out.heard && (out.silence == null || out.silence < PIECE_MS);
    voicedRun = voiced ? voicedRun + 1 : 0;
    if (capture) {
      if (out.done || capture.pieces.reduce((a, p) => a + p.length, 0) > MAX_TURN_S * RATE) finishTurn();
      return;
    }
    if (out.done) { newTurn(); return; }       // a turn nobody captured (echo, standby): forget it
    if (S.standby || S.micLost || S.hearing) return;
    if (cur) {                                 // speaking: two voiced pieces in a row interrupt
      if (S.barge && voicedRun >= 2) bargeIn();
      return;
    }
    if (voiced) startCapture(1);
  }
  function startCapture(extra, held = null) {
    capture = {pieces: preroll(extra), held};
    S.capturing = true;
    paint();
  }
  function bargeIn() {
    const job = hold();
    earcon('listening');
    startCapture(Math.min(voicedRun, ring.length), job);
  }
  async function finishTurn() {
    const c = capture;
    capture = null; S.capturing = false; newTurn();
    const peak = Math.max(0, ...c.pieces.map(level));
    if (peak < WBptt.SILENT_RMS) { answered({action: 'ignored'}, c); return; }
    S.hearing = true; paint();
    let out;
    try {
      out = await api('/api/pocket/hear', {audio: WBptt.b64(wav(concat(c.pieces), RATE)), mime: 'audio/wav',
        speaking: !!c.held});
    } catch (_) { out = {action: 'ignored', offline: true}; }
    finally { S.hearing = false; }
    answered(out, c);
  }
  // What the server made of a turn. Anything but "ignored" ends the reply it interrupted.
  function answered(out, c = {}) {
    if (!S.on) return;
    if (out.state) setState(out.state);
    if (out.heard) S.heard = out.heard;
    if (out.error === 'pocket mode is off') { rejoin(); return; }
    if (out.action === 'sent') { drop(c.held); earcon('sent'); if (out.say) enqueue(say(out.say)); }
    else if (out.action === 'command') {
      drop(c.held); earcon('command');
      if (out.cmd === 'off') { stop(); return; }
      if (out.cmd === 'pause') standby();
      if (out.cmd === 'resume') resume();
      if (out.say) enqueue(say(out.say));
    } else {                                   // ignored: nothing transcribed, the service failed, or offline
      if (out.offline) earcon('error');        // the poll says "Lost the Workbench", once
      else if (out.error && out.say === PHRASES.stt) enqueue(phrase('stt'));
      else if (out.error && out.say) { earcon('error'); enqueue(say(out.say)); }
      else if (c.held && ++S.falseBarges >= 2 && S.barge) {
        S.barge = false;                       // echo, not the owner: the headset button still interrupts
        enqueue(say('Voice interrupt off. Use the headset button.'));
      }
    }
    paint(); pump();
  }
  async function command(cmd) {
    try {
      const out = await api('/api/pocket/cmd', {cmd, speaking: !!cur});
      if (out.error) throw new Error(out.error);
      answered({...out, action: 'command', cmd});
    } catch (_) { earcon('error'); }
  }

  /* ── the mic and its watch ── */
  async function micId() {
    if (S.opts.mic !== 'headset') return WBptt.pickMic();
    const all = await navigator.mediaDevices.enumerateDevices().catch(() => []);
    const h = all.find(d => d.kind === 'audioinput' && WBptt.HEADSET.test(d.label)
      && d.deviceId !== 'default' && d.deviceId !== 'communications');
    return h ? h.deviceId : null;
  }
  async function openMic(gen = startGen) {    // gen: the start it belongs to; a stop() then start() while the mic opened makes this one stale
    const id = await micId();
    if (!S.on || gen !== startGen) return;
    const s = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true,
      noiseSuppression: true, autoGainControl: true, ...(id ? {deviceId: {exact: id}} : {})}});
    if (!S.on || gen !== startGen) { s.getTracks().forEach(t => t.stop()); return; }
    closeMic();                                // a start's open and a reopen can both land: the later one replaces the earlier, never joins it
    stream = s;
    const track = s.getAudioTracks()[0];
    track.addEventListener('mute', () => micLost());
    track.addEventListener('unmute', () => { if (S.micLost && micLive()) micBack(); });
    track.addEventListener('ended', () => micLost());
    if (!tapReady) {
      const u = URL.createObjectURL(new Blob([WBptt.TAP], {type: 'text/javascript'}));
      tapReady = ac.audioWorklet.addModule(u).finally(() => URL.revokeObjectURL(u));
    }
    try { await tapReady; } catch (e) { tapReady = null; closeMic(); throw e; }
    if (stream !== s) { s.getTracks().forEach(t => t.stop()); return; }   // stopped (or reopened) while the tap loaded
    const src = ac.createMediaStreamSource(s), tap = new AudioWorkletNode(ac, 'wb-tap'), mute = ac.createGain();
    mute.gain.value = 0;                       // a worklet runs only when it reaches the output
    src.connect(tap); tap.connect(mute); mute.connect(ac.destination);
    tap.port.onmessage = onFrame;
    nodes = {src, tap, mute};
    lastFrame = performance.now(); frames = []; frameN = 0; ring = [];
    newTurn();
  }
  function closeMic() {
    if (nodes) { try { nodes.src.disconnect(); nodes.tap.disconnect(); nodes.mute.disconnect(); } catch (_) {}
                 nodes.tap.port.onmessage = null; nodes.tap.port.postMessage(0); }   // the tap stops (ptt.js TAP)
    nodes = null;
    if (stream) stream.getTracks().forEach(t => t.stop());
    stream = null;
  }
  const micLive = () => { const t = stream && stream.getAudioTracks()[0]; return !!t && t.readyState === 'live' && !t.muted; };
  function micLost() {
    if (!S.on || S.micLost) return;
    S.micLost = true;
    if (capture) { const held = capture.held; capture = null; S.capturing = false; newTurn(); if (held) pump(); }
    enqueue(phrase('mic'));                    // replies keep playing; only listening stopped
    paint();
  }
  function micBack() { S.micLost = false; paint(); earcon('listening'); }
  let reopening = false;
  async function reopenMic() {
    if (reopening) return;
    reopening = true;
    const gen = startGen;
    try { closeMic(); await openMic(gen); if (S.on && gen === startGen && S.micLost) micBack(); }   // a stop() then start() meanwhile: the new session owns its mic
    catch (_) { /* still lost; the next wake tries again */ }
    finally { reopening = false; }
  }
  // Frames stalled for 3 s: the mic is gone. Exact zeros are not loss: noise suppression sends them whenever the owner
  // stops talking (01-11: "mic lost" fired in every pause); a muted or ended track has its own events.
  function watch() {
    if (!S.on || !stream || S.micLost) return;
    if (performance.now() - lastFrame > LOST_MS) micLost();
  }

  /* ── the server queue: one long-poll, from the last acked item after a freeze ── */
  async function poll(gen) {
    while (S.on && gen === pollGen) {
      const ctl = pollCtl = new AbortController();
      try {
        const r = await fetch('/api/pocket/next?device=' + encodeURIComponent(S.device) + '&after=' + S.seen + '&wait=25',
          {headers: {'X-Workbench': '1'}, signal: ctl.signal});
        if (r.status === 401) { window.dispatchEvent(new Event('wb:auth-required')); return; }
        if (!r.ok) throw new Error(String(r.status));
        const j = await r.json();
        if (gen !== pollGen || !S.on) return;
        if (j.error) throw new Error(j.error);
        S.fails = 0;
        if (S.netDown) { S.netDown = false; paint(); earcon('listening'); }
        if (j.state && !j.state.on) { await rejoin(); continue; }
        if (j.state) setState(j.state);
        take(j.items || []);
      } catch (e) {
        if (gen !== pollGen || !S.on) return;
        if (++S.fails === 3) { S.netDown = true; enqueue(phrase('net')); paint(); }
        await sleep(RETRY_MS);
      }
    }
  }
  function take(items) {
    const fresh = items.filter(it => !pending.has(it.id));
    for (const it of items) S.seen = Math.max(S.seen, it.id);
    fresh.forEach(it => pending.add(it.id));
    const jobs = fresh.map(item);
    if (S.back) {                              // back from hidden or frozen: say what waits, newest reply first
      S.back = false;
      const waiting = [...queue.filter(j => j.id), ...jobs];
      if (waiting.length) {
        queue = queue.filter(j => !j.id);
        const newest = waiting.filter(j => j.kind === 'reply').sort((a, b) => b.id - a.id)[0];
        const rest = waiting.filter(j => j !== newest).sort((a, b) => a.id - b.id);
        const r = waiting.filter(j => j.kind === 'reply').length, o = waiting.length - r;
        const words = [r && `${r} ${r === 1 ? 'reply' : 'replies'}`, o && `${o} ${o === 1 ? 'update' : 'updates'}`]
          .filter(Boolean).join(' and ');
        enqueue(phrase('back'));
        enqueue(say(words + ' waiting.'));
        for (const j of newest ? [newest, ...rest] : rest) insert(j);
        pump();
        return;
      }
    }
    for (const j of jobs) enqueue(j);
  }
  // A server restart (or a stop elsewhere) ends the session; with the phone in a pocket nobody can tap, so rejoin.
  async function rejoin() {
    if (Date.now() - rejoinAt < 30000) { await sleep(RETRY_MS); return; }
    rejoinAt = Date.now();
    // A restarted server numbers its items from 1 again: what is queued here is still spoken, never acked.
    for (const j of [cur, ...queue]) if (j && j.id) j.id = null;
    pending.clear();
    try {
      const r = await api('/api/pocket/start', currentChat());
      if (r.state) setState(r.state);
      S.seen = r.cursor || 0;
    } catch (_) { await sleep(RETRY_MS); }
  }
  function floor() { return pending.size ? Math.min(...pending) - 1 : S.seen; }
  function recover(e) {
    if (!S.on) return;
    if (document.hidden) {
      hiddenAt = hiddenAt || Date.now();
      if (e.type === 'visibilitychange') return;
    }
    const away = !document.hidden && hiddenAt ? Date.now() - hiddenAt : 0;
    if (!document.hidden) hiddenAt = 0;
    if (S.opts.screen && !document.hidden) lock();
    if (ac && ac.state !== 'running') ac.resume().catch(() => {});
    if (keep.paused && !S.standby) keep.play().catch(() => {});
    if (S.micLost || !micLive()) reopenMic();
    if (e.type === 'resume' || e.type === 'online' || away > BACK_MS) S.back = true;
    pollGen++;
    if (pollCtl) pollCtl.abort();
    S.seen = floor();
    poll(pollGen);
  }
  function setState(st) {
    const a = st.active, chats = st.chats || [];
    const was = S.running;
    S.chat = {title: (a && a.title) || 'Workbench', of: chats.length,
              n: a ? chats.findIndex(c => c.key === a.key) + 1 : 0};
    S.running = !!(a && a.running);
    if (S.running && !was && !cur && !S.capturing) earcon('working');
    paint();
  }
  function tick() {                            // silence must never mean "dead"
    if (S.on && S.running && !cur && !S.capturing && !S.hearing && !S.standby) earcon('tick');
  }

  /* ── screen: wake lock, fullscreen, Media Session ── */
  async function lock() {
    try {
      if (!navigator.wakeLock || (wakeLock && !wakeLock.released)) return;
      const l = await navigator.wakeLock.request('screen');
      if (!S.on) l.release().catch(() => {}); else wakeLock = l;   // pocket mode stopped while the lock was asked for
    } catch (_) { wakeLock = null; }           // battery saver can refuse; pocket mode goes on without it
  }
  function media() {
    const ms = navigator.mediaSession;
    if (!ms || !window.MediaMetadata) return;
    const title = S.chat.title || 'Workbench';
    if (!ms.metadata || ms.metadata.title !== title || ms.metadata.artist !== S.word)
      ms.metadata = new MediaMetadata({title, artist: S.word, album: 'Workbench pocket mode'});
    ms.playbackState = S.standby ? 'paused' : 'playing';
  }
  /* Standby pauses the keep-alive loop too. Chrome draws the lock-screen button from what actually plays: with
     the loop running, playbackState = 'paused' still showed Pause, so the play handler (Resume) was unreachable. */
  function standby() {
    if (!S.on) return;
    hold(); S.standby = true;
    keep.pause();
    paint();
  }
  async function resume() {
    if (!S.on || !S.standby) return;
    S.standby = false;
    if (keep.paused) keep.play().catch(() => {});
    paint();
    await earcon('listening');                 // your turn, then the held reply goes on where it stopped
    pump();
  }
  const ACTIONS = {
    pause: () => standby(),
    play: () => resume(),
    nexttrack: () => command('next'),
    previoustrack: () => command('previous'),
    stop: () => stop(),
  };
  function handlers(on) {
    const ms = navigator.mediaSession;
    if (!ms) return;
    for (const [a, f] of Object.entries(ACTIONS)) try { ms.setActionHandler(a, on ? f : null); } catch (_) {}
    if (!on) { ms.metadata = null; ms.playbackState = 'none'; }
  }

  /* ── the pocket screen (PHONE.md §1.8): pure black, touch-locked, a ring for the state ── */
  const style = document.createElement('style');
  style.textContent = `
    .pocket-wrap{position:fixed;inset:0;z-index:10001;background:rgba(0,0,0,.5);display:flex;
      align-items:flex-end;justify-content:center}
    .pocket-sheet{box-sizing:border-box;width:100%;max-width:520px;max-height:100%;overflow:auto;
      background:var(--panel);color:var(--ink);border-radius:14px 14px 0 0;font-size:15px;
      padding:18px 18px calc(16px + env(safe-area-inset-bottom));box-shadow:0 -6px 30px rgba(0,0,0,.3)}
    .pocket-sheet h2{margin:0 0 2px;font-size:19px;text-transform:none;letter-spacing:0;color:var(--ink)}
    .pocket-sheet .pocket-sub{margin:0 0 10px;color:var(--dim)}
    .pocket-row{display:flex;align-items:center;gap:14px;min-height:52px;border-top:1px solid var(--hair)}
    .pocket-row .grow{flex:1}
    .pocket-row label{display:inline-flex;align-items:center;gap:8px;min-height:44px}
    .pocket-row input{width:22px;height:22px;margin:0;accent-color:var(--accent)}
    .pocket-go{display:block;width:100%;min-height:52px;margin-top:12px;border:0;border-radius:10px;
      background:#c6613f;color:#faf9f5;font-size:16px;font-weight:600}
    .pocket-note{margin:8px 0 0;color:var(--faint);font-size:13px;text-align:center}
    .pocket-layer{position:fixed;inset:0;z-index:10002;background:#000;color:#555;display:flex;
      flex-direction:column;align-items:center;justify-content:center;gap:20px;touch-action:none;
      user-select:none;-webkit-user-select:none;-webkit-touch-callout:none;font-size:16px}
    .pocket-layer[hidden]{display:none}
    .pocket-ring{width:136px;height:136px;border-radius:50%;box-sizing:border-box;border:8px solid #1d4ed8;
      transition:border-color .3s,opacity 1.2s,box-shadow .3s}
    .pocket-ring[data-s=working]{border-color:#b45309}
    .pocket-ring[data-s=speaking]{border-color:#15803d}
    .pocket-ring[data-s=error]{border-color:#b91c1c}
    .pocket-ring[data-s=standby]{border-color:#3f3f46}
    .pocket-ring.hot{box-shadow:0 0 0 10px rgba(29,78,216,.28)}
    .pocket-chat{color:#777;font-size:17px}
    .pocket-heard{max-width:82%;min-height:1.4em;text-align:center;color:#555;overflow-wrap:anywhere}
    .pocket-hint{position:absolute;bottom:calc(28px + env(safe-area-inset-bottom));color:#3a3a3a;font-size:13px}
    .pocket-chat,.pocket-heard,.pocket-hint{transition:opacity 1.2s}
    .pocket-layer.quiet .pocket-chat,.pocket-layer.quiet .pocket-heard,.pocket-layer.quiet .pocket-hint{opacity:0}
    .pocket-layer.quiet .pocket-ring{opacity:.35}
    .pocket-bar{position:fixed;left:8px;right:8px;top:calc(6px + env(safe-area-inset-top));z-index:10001;
      display:flex;align-items:center;gap:8px;padding:4px 6px 4px 12px;background:var(--panel);color:var(--ink);
      border:1px solid var(--line);border-radius:12px;box-shadow:0 4px 18px rgba(0,0,0,.25);font-size:14px}
    .pocket-bar[hidden]{display:none}
    .pocket-bar .pocket-dot{width:14px;height:14px;border-radius:50%;flex:0 0 14px;background:#1d4ed8}
    .pocket-bar .pocket-dot[data-s=working]{background:#b45309}
    .pocket-bar .pocket-dot[data-s=speaking]{background:#15803d}
    .pocket-bar .pocket-dot[data-s=error]{background:#b91c1c}
    .pocket-bar .pocket-dot[data-s=standby]{background:#71717a}
    .pocket-bar .grow{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .pocket-bar button{min-height:44px;padding:0 12px;border-radius:8px;border:1px solid var(--line);
      background:none;color:var(--ink);font-size:14px}
    .pocket-bar .pocket-stop{border-color:var(--loss);color:var(--loss)}
    .phone-auth{z-index:10003}`;
  document.head.append(style);
  let layer = null, bar = null, sheet = null;
  const ui = {};
  function build() {
    if (layer) return;
    ui.ring = WB.el('div', {class: 'pocket-ring', 'aria-hidden': 'true'});
    ui.chat = WB.el('div', {class: 'pocket-chat'});
    ui.heard = WB.el('div', {class: 'pocket-heard'});
    layer = WB.el('div', {class: 'pocket-layer', role: 'dialog', 'aria-label': 'Pocket mode, locked', hidden: true},
      ui.ring, ui.chat, ui.heard, WB.el('div', {class: 'pocket-hint'}, 'hold 1 s to unlock'));
    // Every touch lands here and goes no further; only a 1-second hold unlocks.
    const swallow = e => { if (e.cancelable) e.preventDefault(); e.stopPropagation(); };
    layer.addEventListener('pointerdown', e => {
      swallow(e); clearTimeout(holdT);
      holdT = setTimeout(() => { S.locked = false; show(); }, HOLD_MS);
    });
    for (const t of ['pointerup', 'pointercancel', 'pointerleave'])
      layer.addEventListener(t, e => { swallow(e); clearTimeout(holdT); });
    for (const t of ['click', 'dblclick', 'contextmenu', 'touchstart', 'touchmove', 'touchend', 'wheel', 'mousedown'])
      layer.addEventListener(t, swallow, {passive: false});
    ui.dot = WB.el('span', {class: 'pocket-dot', 'aria-hidden': 'true'});
    ui.word = WB.el('span', {class: 'grow', role: 'status'});
    ui.pause = WB.el('button', {type: 'button', class: 'pocket-pause', onclick: () => S.standby ? resume() : standby()},
      'Pause');
    bar = WB.el('div', {class: 'pocket-bar', hidden: true}, ui.dot, ui.word, ui.pause,
      WB.el('button', {type: 'button', class: 'pocket-lock', onclick: () => { S.locked = true; show(); }}, 'Lock'),
      WB.el('button', {type: 'button', class: 'pocket-stop', 'aria-label': 'Stop pocket mode', onclick: () => stop()},
        'Stop'));
    document.body.append(layer, bar);
  }
  function show() {
    build();
    layer.hidden = !(S.on && S.locked);
    bar.hidden = !(S.on && !S.locked);
    if (S.on && S.locked) quiet();
  }
  function quiet() {                           // after 10 s without a change only the ring stays, dimmed
    if (!layer) return;
    layer.classList.remove('quiet');
    clearTimeout(fadeT);
    fadeT = setTimeout(() => layer && layer.classList.add('quiet'), FADE_MS);
  }
  function paint() {
    if (!S.on) return;
    const ring = S.micLost || S.netDown ? 'error' : cur ? 'speaking' : S.standby ? 'standby'
      : S.capturing ? 'listening' : S.hearing || S.running ? 'working' : 'listening';
    const word = S.micLost ? 'mic lost' : S.netDown ? 'offline' : ring;
    const chat = S.chat.of > 1 && S.chat.n ? `${S.chat.title} · ${S.chat.n} of ${S.chat.of}` : S.chat.title;
    const heard = S.heard ? '“' + S.heard + '”' : '';
    const changed = ring !== S.ring || word !== S.word || chat !== ui.chat?.textContent || heard !== ui.heard?.textContent;
    S.ring = ring; S.word = word;
    build();
    ui.ring.dataset.s = ring; ui.dot.dataset.s = ring;
    ui.ring.classList.toggle('hot', S.capturing);
    ui.chat.textContent = chat; ui.heard.textContent = heard;
    ui.word.textContent = 'Pocket · ' + word;
    ui.pause.textContent = S.standby ? 'Resume' : 'Pause';
    media();
    if (changed) quiet();
  }

  /* ── the start sheet ── */
  function open() {
    if (S.on) { S.locked = true; show(); return; }
    if (sheet) return;
    const saved = (() => { try { return JSON.parse(store('wb.pocket.opts') || '{}'); } catch (_) { return {}; } })();
    const mic = store('wb.pocket.mic') === 'headset' ? 'headset' : 'phone';
    const radio = (value, label) => WB.el('label', {}, WB.el('input', {type: 'radio', name: 'pocket-mic', value,
      checked: mic === value}), label);
    const toggle = (name, label, on) => WB.el('label', {class: 'pocket-row'}, WB.el('span', {class: 'grow'}, label),
      WB.el('input', {type: 'checkbox', role: 'switch', name, checked: on}));
    const headset = radio('headset', 'Headset');
    const form = WB.el('form', {class: 'pocket-sheet', role: 'dialog', 'aria-label': 'Pocket mode'},
      WB.el('h2', {}, 'Pocket mode'),
      WB.el('p', {class: 'pocket-sub'}, 'Talk with the phone in your pocket.'),
      WB.el('div', {class: 'pocket-row'}, WB.el('span', {class: 'grow'}, 'Mic'), radio('phone', 'Phone'), headset),
      toggle('barge', 'Interrupt by voice', saved.barge !== false),
      toggle('screen', 'Keep screen on (recommended)', saved.screen !== false),
      WB.el('button', {type: 'submit', class: 'pocket-go'}, 'Start pocket mode'),
      WB.el('p', {class: 'pocket-note'}, 'Screen stays on and black. Hold 1 s to unlock.'));
    sheet = WB.el('div', {class: 'pocket-wrap', onclick: e => { if (e.target === sheet) close(); }}, form);
    form.addEventListener('submit', e => {
      e.preventDefault();
      const opts = {mic: form.elements['pocket-mic'].value || 'phone', barge: form.elements.barge.checked,
                    screen: form.elements.screen.checked};
      store('wb.pocket.mic', opts.mic);
      store('wb.pocket.opts', JSON.stringify({barge: opts.barge, screen: opts.screen}));
      close();
      start(opts);                             // still inside the tap
    });
    document.body.append(sheet);
    // Labels show only after mic permission; with labels and no headset among them, Headset is greyed out.
    navigator.mediaDevices?.enumerateDevices().then(all => {
      const ins = all.filter(d => d.kind === 'audioinput' && d.label);
      if (ins.length && !ins.some(d => WBptt.HEADSET.test(d.label))) {
        const input = headset.querySelector('input');
        input.disabled = true; headset.title = 'No headset mic found'; headset.style.opacity = '.45';
        if (input.checked) form.querySelector('input[value=phone]').checked = true;
      }
    }).catch(() => {});
  }
  function close() { if (sheet) sheet.remove(); sheet = null; }

  /* ── on and off ── */
  let startGen = 0;                            // stop() bumps it: a start still waiting on the server knows it was cancelled
  async function start(opts = {}) {
    if (S.on) return;
    const gen = ++startGen;
    const o = {mic: opts.mic === 'headset' ? 'headset' : 'phone', barge: opts.barge !== false, screen: opts.screen !== false};
    // Everything that needs the tap runs before the first await: Chrome on Android lets a page start audio,
    // take the wake lock and go fullscreen only inside a user gesture.
    ac = ac || new AudioContext();
    ac.resume().catch(() => {});
    keep.src = keepAlive(); keep.loop = true; keep.play().catch(() => {});
    player.src = SILENT; player.play().catch(() => {});
    if (synth) { const u = new SpeechSynthesisUtterance(' '); u.volume = 0; try { synth.speak(u); } catch (_) {} }
    if (o.screen) {
      lock();
      const root = document.documentElement;
      if (root.requestFullscreen) root.requestFullscreen({navigationUI: 'hide'}).catch(() => {});
    }
    window.WBvoice?.pause(); window.WBptt?.release(true);   // pocket mode owns speech and the mic now
    Object.assign(S, {on: true, opts: o, barge: o.barge, falseBarges: 0, micLost: false, netDown: false,
      standby: false, capturing: false, hearing: false, locked: true, fails: 0, heard: '', back: false,
      ring: '', word: '', running: false, chat: {title: 'Workbench', n: 0, of: 0}});
    queue = []; cur = null; pending.clear(); capture = null;
    show(); paint();
    S.device = device();
    const chat = currentChat();
    try {
      S.token = await token();
      const r = await api('/api/pocket/start', chat);
      if (gen !== startGen) { api('/api/pocket/stop', {}).catch(() => {}); return; }   // stop() ran while the server was starting it: end that session too, attach nothing
      if (r.error) throw new Error(r.error);
      S.seen = r.cursor || 0;
      if (r.state) setState(r.state);
    } catch (e) {
      // No pocket session on this server (older server): say so and leave. Expired access already said so.
      if (!S.on) return;
      if (synth) try { synth.speak(new SpeechSynthesisUtterance('Pocket mode is not available.')); } catch (_) {}
      stop(true);
      return;
    }
    handlers(true); paint();
    for (const u of ['/api/stt/warm', '/api/turn/warm', '/api/tts/warm']) post(u, {}).catch(() => {});
    phrases();
    try { await openMic(); } catch (_) { if (gen === startGen) micLost(); }
    if (!S.on || gen !== startGen) return;      // stop() then start() while the mic opened: that newer start owns the session
    earcon('listening');
    clearInterval(watchT); watchT = setInterval(watch, 1000);
    clearInterval(tickT); tickT = setInterval(tick, TICK_MS);
    poll(++pollGen);
  }
  async function phrases() {                   // fetched once; they must play when the server is gone
    for (const [name, text] of Object.entries(PHRASES))
      if (!phraseSrc[name]) phraseSrc[name] = await tts(text);
  }
  function stop(quietly = false, why = 'off') {
    if (!S.on) return;
    S.on = false; startGen++;
    api('/api/pocket/stop', {}).catch(() => {});
    pollGen++; if (pollCtl) pollCtl.abort();
    clearInterval(watchT); clearInterval(tickT); clearTimeout(fadeT); clearTimeout(holdT);
    epoch++; queue = []; cur = null; pending.clear(); capture = null; S.capturing = S.hearing = false;
    if (wake) { const w = wake; wake = null; w(false); }
    player.onended = player.onerror = null; player.pause();
    if (synth) synth.cancel();
    closeMic();
    keep.pause(); keep.removeAttribute('src'); keep.load();
    if (wakeLock) { wakeLock.release().catch(() => {}); wakeLock = null; }
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    handlers(false);
    show();
    if (quietly) { if (ac && ac.state === 'running' && typeof ac.suspend === 'function') ac.suspend().catch(() => {}); return; }
    earcon('off').then(() => { if (!S.on && ac && ac.state === 'running' && typeof ac.suspend === 'function') ac.suspend().catch(() => {}); });
    log.phrases.push({name: why, how: phraseSrc[why] ? 'kokoro' : 'browser', at: Date.now()});
    if (phraseSrc[why]) { player.src = phraseSrc[why]; player.play().catch(() => {}); }
    else if (synth) try { synth.speak(new SpeechSynthesisUtterance(PHRASES[why])); } catch (_) {}
  }
  /* A 401 is the phone's access cookie, not an outage: retrying can't fix it, and "Lost the Workbench" sent the owner
     looking for a dead server. Any 401 (the poll, a post, another pane) says so once and ends pocket mode, which
     also takes the black layer off phone.js's "Phone access expired" notice. */
  function expired() { if (S.on) stop(false, 'expired'); }

  document.addEventListener('visibilitychange', recover);
  document.addEventListener('resume', recover);          // Page Lifecycle: back from a freeze
  window.addEventListener('pageshow', recover);
  window.addEventListener('pagehide', () => { if (S.on) stop(true); });
  window.addEventListener('online', recover);
  window.addEventListener('wb:auth-required', expired);

  window.WBpocket = {open, start, stop, state: S,
    // Test hooks (workbench/test/probe_pocket_voice.py): logs, the reply player, the mic, and typed hearing.
    _earcons: log.earcons, _phrases: log.phrases, _player: player, _keep: keep,
    get _stream() { return stream; },
    _hear: body => api('/api/pocket/hear', body).then(out => { answered(out); return out; })};
})();
