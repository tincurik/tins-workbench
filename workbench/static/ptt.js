/* Push-to-talk: hold a mouse side button, talk, release — the words go into the
   selected agent pane and are sent.

   The selected pane is the one outlined (.wbcell.active); with a single cell
   it is that cell. Audio is recorded here, transcribed by the local Whisper
   worker behind /api/stt/transcribe (panes/stt.py), and never leaves the
   machine. Mouse button 4 is the browser's Back button; Back is switched off
   in Workbench altogether (static/noback.js).

   Taps under MIN_MS are ignored (a stray click is not a prompt). Esc while
   holding, or releasing with the mouse on the red X at the composer's right
   edge, cancels. Leaving the window does not (see the blur listener). Each
   clip's outcome goes to the server's ptt.jsonl (note()). */
(() => {
  const MIN_MS = 400;
  /* No auto-cutoff while held ("just make it not timeout"); 0 = unlimited, api.limitMs > 0 overrides for tests. */
  const LIMIT_MS = 0;
  /* 2 s, not 15 min (14-11 22:05): Chrome gives the mic to one tab, and Seawarden kept it 15 min after a clip. */
  const STREAM_KEEP_MS = 2_000;
  // A mic that took longer than this to give its first sound was waking (Bluetooth headset): a tick says it is ready.
  const READY_TICK_MS = 250;
  // MouseEvent.button: 3 = back, 4 = forward. Either side button: the user's
  // "mb4" arrives as 4 (2026-10-01, read off a temporary event log)
  const SIDE = b => b === 3 || b === 4;
  const H = {'Content-Type': 'application/json', 'X-Workbench': '1'};
  /* A dictation holds hot reloads (a hot reload cut his dictation off). While this page records
     or transcribes it beats /api/stt/hold, and the server's self-restart waits (autoreload.py _held; it lets go
     60 s after the last beat, so a closed tab cannot hold it). app.js holds its own page reloads and pane remounts
     on WBptt.dictating. */
  /* `talk` (button down, recording) is what hides the dictation from Discord: the server mutes Discord's capture streams while a
     page says talk and unmutes when it says not (panes/_callmute.py; push-to-mute for the call). */
  const HOLD_BEAT_MS = 15_000;
  const PAGE = Math.random().toString(36).slice(2);
  /* keepalive only while the page goes away. The owner's Workbench tab rejected every keepalive fetch from 11-13 21:06:45
     on ("Failed to fetch" in under 10 ms, 1604 times in the action log; plain fetches from the same tab went through),
     so no hold and no note of his reached the server: his "No speech heard" tries of 14-11 21:00-21:05 left no line. */
  let leaving = false;
  let holding = false, beatT = null;
  function holdReloads() {
    const on = !!(rec || flights.size);
    clearTimeout(beatT);
    if (on) beatT = setTimeout(holdReloads, HOLD_BEAT_MS);
    if (!on && !holding) return;
    holding = on;
    fetch('/api/stt/hold', {method: 'POST', headers: H, keepalive: leaving,
                            body: JSON.stringify({id: PAGE, on, talk: !!rec})}).catch(() => {});
  }
  /* Chrome hands a microphone to one tab at a time (the server 14-11, Chrome 155, TONOR and Default alike): while one tab
     holds a device, a second tab's stream on it is live and unmuted but exact digital zeros, 20 of 20 reads, until the
     first lets go; it then hears within 15-26 ms. A second Chrome process, or a second stream in the same page, hears
     fine. This page kept its mic STREAM_KEEP_MS after a clip, so dictating in Seawarden starved the Workbench and the
     other way round ("its no specech heard definitely bugging"); a Meet tab starves both ("When
     I'm on a Google Meet call my push to talk for the Workbench stops working"). Each press therefore asks the other
     pages of this origin to let an idle kept mic go (take), and a wired mic still all zeros after STARVED_MS moves to
     the loudest other input (starved()). */
  /* MOVES: a door that looked clean for PROBE_MS can starve after (14-11, both live pages and a tab on Default: the move
     went to TONOR clean, then 19 of 19 reads were zeros), so a clip may move once more; the door it left may be free by then. */
  const DICT_DOWN_MS = 60000, STARVED_MS = 500, GAPS = 2, MOVES = 2, DICT_GAPS = 4, DICT_ZEROS = 4, DICT_SHARE = .25;
  let chan = null;
  try { chan = new BroadcastChannel('wb-ptt'); } catch (_) {}
  const take = () => { try { if (chan) chan.postMessage({take: PAGE}); } catch (_) {} };
  if (chan) chan.onmessage = e => {
    if (e.data && e.data.take && e.data.take !== PAGE && !rec && !micOpening && stream) closeMic();
  };

  let stream = null, streamT = null, micOpening = null;
  let rec = null;                    // {mr, chunks, t0, pane, cancelled}
  // Transcriptions in flight. Talking again while one transcribes is normal ("now I can't talk
  // more. That was possible before"), so there can be several; `order` makes them send in the order spoken.
  let epoch = 0, order = Promise.resolve();
  const flights = new Set();
  const announce = (t, state, text = '') => window.dispatchEvent(new CustomEvent('wb:ptt', {
    detail: {pane: t && t.pane, state, text}}));
  /* What became of each clip, and why, in <checkout>/.workbench/logs/ptt.jsonl (panes/stt.py note). The owner asked
     which of his dictations got cancelled (2026-10-06) and nothing had kept them. No words are sent. */
  const note = (what, why = '', extra = {}) => fetch('/api/stt/note', {method: 'POST', headers: H, keepalive: leaving,
    body: JSON.stringify({what, why, ...extra})}).catch(() => {});
  // A clip still live (held or transcribing), for the 'left' notes: leaving the window or pane while one was.
  const live = () => rec || flights.size ? {how: rec ? rec.how : 'clip', phase: rec ? 'recording' : 'transcribing',
                                            flights: flights.size} : null;
  // Where the focus went: another window (which one no page can see, nor the server from session 0) or a frame
  // inside this page.
  function focusName() {
    if (!document.hasFocus()) return 'another window';
    const a = document.activeElement;
    return a && a.tagName === 'IFRAME' ? ('frame ' + (a.title || a.getAttribute('src') || '')).slice(0, 80) : 'this page';
  }

  /* The indicator is a circle in the agent pane's own footer, right after
     the blue running wheel (user, 2026-10-01): red while listening (it
     swells with the voice), a grey wheel while transcribing, amber with a
     few words for a hint or a failure. It replaced a floating label whose
     display:flex beat the hidden attribute, so it never went away. */
  const style = document.createElement('style');
  style.textContent = `
    .ptt-ind{display:none;align-items:center;gap:5px;flex:0 0 auto;min-width:0;
      font-size:10.5px;color:var(--muted,#9aa0a6);white-space:nowrap}
    .ptt-ind .ptt-c{width:11px;height:11px;border-radius:50%;box-sizing:border-box;flex:0 0 auto}
    .ptt-ind[data-s=rec] .ptt-c{background:#e5484d}
    .ptt-ind[data-s=wake] .ptt-c{border:2px solid #e5484d}
    .ptt-ind[data-s=busy] .ptt-c{border:2px solid rgba(154,160,166,.3);border-top-color:#9aa0a6;
      animation:pttspin .8s linear infinite}
    .ptt-ind[data-s=err] .ptt-c{background:#d9822b}
    .ptt-ind .ptt-t{overflow:hidden;text-overflow:ellipsis}
    @keyframes pttspin{to{transform:rotate(360deg)}}
    .agentpane.ptt-rec textarea{box-shadow:inset 0 0 0 2px #e5484d;border-radius:8px}
    [data-ptt-pane].ptt-rec [data-ptt]{box-shadow:inset 0 0 0 2px #e5484d}
    .agentpane.ptt-rec.ptt-wake textarea,[data-ptt-pane].ptt-rec.ptt-wake [data-ptt]{
      box-shadow:inset 0 0 0 2px rgba(229,72,77,.35)}
    .ptt-x{display:none;position:absolute;right:6px;width:28px;z-index:5;
      align-items:center;justify-content:center;border-radius:7px;cursor:pointer;
      font-size:15px;line-height:1;color:#e5484d;background:rgba(229,72,77,.12);
      transition:background 80ms,color 80ms}
    .ptt-x.hot{background:#e5484d;color:#fff}
    .agentpane.ptt-rec .agent-composer{position:relative}
    .agentpane.ptt-rec .ptt-x{display:flex}
    .jtpane.ptt-rec .jt-comp{position:relative;box-shadow:0 0 0 2px #e5484d}
    .jtpane.ptt-rec.ptt-wake .jt-comp{box-shadow:0 0 0 2px rgba(229,72,77,.35)}
    .jtpane.ptt-rec .ptt-x{display:flex}`;
  document.head.append(style);
  const TITLE = {wake: 'mic waking', rec: 'listening', busy: 'transcribing', err: ''};

  /* A box that takes dictation itself (data-ptt; a letter's reply box, static/letters.js) wins over the agent
     pane while it has the focus, or while it is its page's chosen box (data-ptt-default). The words land there
     and its own Enter handler sends them (The owner, 2026-10-07). Its [data-ptt-pane] ancestor carries the indicator. */
  function own() {
    const a = document.activeElement;
    const ta = a && a.matches && a.matches('[data-ptt]') ? a : document.querySelector('[data-ptt-default]');
    if (!ta || !ta.isConnected || ta.disabled || !ta.getBoundingClientRect().width) return null;
    return {pane: ta.closest('[data-ptt-pane]') || ta.parentElement, ta};
  }

  function target(pane) {
    // Voice loops retain their owning conversation even if another visible
    // cell is selected. An unavailable owner must never fall back to that cell.
    if (pane) {
      const ta = pane.isConnected && pane.getBoundingClientRect().width > 0
        && taOf(pane);
      return ta ? {pane, ta} : null;
    }
    const mine = own();
    if (mine) return mine;
    const cells = [...document.querySelectorAll('.wbcell')];
    const cell = document.querySelector('.wbcell.active')
      || (cells.length === 1 ? cells[0] : null);
    // a parked agent (app.js parkCell) is hidden in its cell: it never takes dictation
    // a joint project's chat (static/panes/joint.js, .jtpane) takes dictation like an agent's: it counts while its box is on screen
    const shown = n => [...n.querySelectorAll('.agentpane, .jtpane')].filter(p => !p.closest('.parked')
      && (!p.classList.contains('jtpane') || (taOf(p) && taOf(p).getBoundingClientRect().width > 0)));
    // Active cell with no chat in it (Todo, Files): the chat under the pointer, or the only one on screen
    const under = !cell || shown(cell).length ? null : document.elementFromPoint(mx, my)?.closest('.wbcell');
    const scope = under && shown(under).length ? under : cell && shown(cell).length ? cell
      : shown(document).length === 1 ? document : cell;
    pane = scope && shown(scope)[0];
    const ta = pane && taOf(pane);
    return ta ? {pane, ta} : null;
  }
  // the chat box of a pane: the joint pane's own (.jt-ta) before any other textarea
  const taOf = p => p.querySelector('.jt-ta') || p.querySelector('textarea');
  // the box the cancel X is drawn in: the agent's composer, the joint pane's
  const composerOf = n => n.closest('.agent-composer, .jt-comp');

  function ind(pane) {
    let e = pane.querySelector('.ptt-ind');
    if (!e) {
      e = document.createElement('span');
      e.className = 'ptt-ind';
      e.innerHTML = '<span class="ptt-c"></span><span class="ptt-t"></span>';
      const wheel = pane.querySelector('.agent-foot .spin'), jfoot = pane.querySelector('.jt-cfoot .jt-grow');
      if (wheel) wheel.parentElement.after(e);
      else if (jfoot) jfoot.before(e);
      else (pane.querySelector('.agent-foot') || pane).prepend(e);
    }
    return e;
  }
  /* show() returns a token; clear(t, tok) only clears what that call showed,
     so a late transcription never wipes a newer recording's circle. */
  let seq = 0;
  function show(t, state, text = '', ms = 0) {
    if (!t) { if (text && window.WB && WB.toast) WB.toast(text); return 0; }
    const e = ind(t.pane), tok = ++seq;
    e.dataset.s = state; e.dataset.tok = tok;
    e.lastChild.textContent = text;
    e.title = text || TITLE[state] || '';
    e.firstChild.style.transform = '';
    e.style.display = 'inline-flex';
    if (ms) setTimeout(() => clear(t, tok), ms);
    return tok;
  }
  function clear(t, tok) {
    const e = t && t.pane.querySelector('.ptt-ind');
    if (e && (!tok || e.dataset.tok === String(tok))) e.style.display = 'none';
  }

  /* The cancel zone: a red X over the composer's right edge, shown only
     while recording (user, 2026-10-03: "I realize mid-sentence I don't
     actually want to say that"). Release with the mouse on it and nothing
     is transcribed or sent; a click on it cancels the toggle modes too. */
  let mx = -1, my = -1;
  function xzone(pane) {
    const box = pane.querySelector('.agent-composer, .jt-comp');
    if (!box) return null;
    let x = box.querySelector(':scope > .ptt-x');
    if (!x) {
      x = document.createElement('div');
      x.className = 'ptt-x'; x.textContent = '✕';
      x.title = 'release here to cancel';
      x.addEventListener('mousedown', e => {
        if (e.button !== 0 || !rec) return;
        e.preventDefault(); e.stopPropagation(); cancel();
      });
      box.append(x);
      // An image pasted while he talks grows the strip above the text box: the X follows the box (placeX).
      if (window.ResizeObserver) {
        const ro = new ResizeObserver(() => {
          if (!box.isConnected) { ro.disconnect(); return; }
          if (rec && rec.t.pane.contains(box) && rec.t.ta) placeX(x, box, rec.t.ta);
        });
        ro.observe(box);
      }
    }
    return x;
  }
  /* The X spans the text box, measured from the composer it is drawn in. It used to take the box's offsetTop, read
     before the composer was positioned, so from .agent-dockin: everything stacked above the composer (a queued
     prompt, a question card, the missed pill) pushed it that much lower, onto the send button ("the X
     button to cancel the transcription is overlapping the send message button, it like drifts down"). */
  function xspan(box, ta) {
    const b = box.getBoundingClientRect(), a = ta.getBoundingClientRect();
    return {top: a.top - b.top - box.clientTop, height: a.height};
  }
  function placeX(x, box, ta, at = xspan(box, ta)) {
    x.style.top = Math.round(at.top + 5) + 'px';
    x.style.height = Math.max(20, Math.round(at.height - 10)) + 'px';
  }
  function overX(r) {
    const x = r && r.t.pane.querySelector('.ptt-x');
    if (!x || !x.offsetWidth) return false;
    const b = x.getBoundingClientRect();
    return mx >= b.left && mx <= b.right && my >= b.top && my <= b.bottom;
  }
  window.addEventListener('mousemove', e => {
    mx = e.clientX; my = e.clientY;
    missed(e);
    if (rec) { const x = rec.t.pane.querySelector('.ptt-x'); if (x) x.classList.toggle('hot', overX(rec)); }
  }, true);

  /* Never the headphones' mic: opening a Bluetooth headset's mic flips it
     to hands-free mode and the music turns to mush (user, 2026-10-01). The
     laptop's built-in array is preferred, any non-headset input next, and the
     system default only when the browser hides labels (no permission yet). */
  const HEADSET = /headset|hands-?free|bluetooth|airpods|buds|soundcore|liberty/i;
  const BUILTIN = /microphone array|realtek|internal|built-?in/i;
  /* Dictation's own source, opened before anything else when it exists: on the server "TONOR clean dictation", a second copy of
     the TONOR clean filter that no other app or tab opens (~/.config/pipewire/tonor-clean-ptt.conf). Chrome hands a source
     to one tab at a time, so with a tab on Default (= TONOR clean) a press on Default read 18-28 of 90 reads as zeros and
     moved to the raw TONOR; this source read 0 of 90 beside the same tab (17-11). "I want the clean toner, not the raw". */
  const DICTATION = /\bdictation\b/i;
  /* Every named input is a headset (server: the earbuds are its only mic), so the system default is one too.
     Linux Chrome names the default nothing or "Default", and the label test alone cannot see it. */
  let onlyHeadsets = false;
  /* The pick is kept until a device changes or an open fails: enumerateDevices took 124-214 ms of each press that opens the
     mic (rig, 03-11), most of the wait for a wired mic, and it scans every audio and video device each time. */
  let picked;
  /* A dictation source a press had to move off is not opened again for dictDownMs: the next presses go where that one went,
     so each does not pay the late start of a source that stays dead. Then `picked` is forgotten and the source is tried again. */
  let dictDownUntil = 0;
  // null = no constraint, i.e. the system default
  async function pickMic() {
    if (picked !== undefined && dictDownUntil && performance.now() > dictDownUntil) { dictDownUntil = 0; picked = undefined; }
    if (picked !== undefined) return picked;
    const id = await chooseMic();
    if (labelled) picked = id;               // before permission the labels are empty: ask again next time
    return id;
  }
  let labelled = false;
  async function chooseMic(skipDictation = false) {
    try {
      const all = (await navigator.mediaDevices.enumerateDevices())
        .filter(d => d.kind === 'audioinput' && d.label);
      labelled = all.length > 0;
      const alias = d => d.deviceId === 'default' || d.deviceId === 'communications';
      const real = all.filter(d => !alias(d) && !HEADSET.test(d.label));
      onlyHeadsets = !real.length && all.some(d => !alias(d));
      const own = skipDictation ? null : real.find(d => DICTATION.test(d.label));
      if (own) return own.deviceId;
      const builtin = real.find(d => BUILTIN.test(d.label));
      if (builtin) return builtin.deviceId;
      const def = all.find(d => d.deviceId === 'default');
      if (!def || !HEADSET.test(def.label)) return null;
      return real.length ? real[0].deviceId : null;
    } catch (_) { return null; }
  }
  /* An open that fails is tried again (2026-10-12). the server's earbuds are its only mic; in music mode the source is
     WirePlumber's bluez_input stand-in, and opening it flips them to headset mode. The owner's first press after they
     reconnected (11:34) failed outright at 12:01:41 (the headset link came up at 12:01:42 and was dropped again),
     "No microphone", with no note; the same open worked minutes later. So an open that throws, hands back a dead
     track or hangs is retried with a fresh pick, MIC_TRIES times MIC_RETRY_MS apart, while the press lasts. A
     refused permission ends it at once; a device that has gone falls back to the system default. */
  const MIC_TRIES = 4, MIC_RETRY_MS = 700, MIC_OPEN_MS = 6000;
  const FINAL = /^(NotAllowedError|SecurityError)$/, GONE = /^(NotFoundError|OverconstrainedError)$/;
  /* Push-to-talk asks for no echo cancellation ("when i start push to talk in the workbench my music cuts
     for half a second"). Measured on the server with Chrome 155, real ALC1220 and TONOR: echoCancellation true makes Chrome move
     all of its playback onto a new mixed output stream about 0.2 s after the press, a dropout at the swap and another
     after the mic closes (3 of 3 presses); false leaves the playing stream alone (0 of 3). Hands-free keeps it: there the
     mic is open while a reply plays out loud. A kept stream asked for the other way is not reused (mic()). */
  function openMic(id, aec) {
    return new Promise((res, rej) => {
      let late = false;
      const t = setTimeout(() => { late = true; rej(new DOMException('mic did not open', 'TimeoutError')); },
                           api.micOpenMs || MIC_OPEN_MS);
      navigator.mediaDevices.getUserMedia({audio: {channelCount: 1,
        echoCancellation: aec, noiseSuppression: true, autoGainControl: true,
        ...(id ? {deviceId: {exact: id}} : {})}}).then(s => {
        clearTimeout(t);
        const tr = s.getAudioTracks()[0];
        if (late || !tr || tr.readyState !== 'live') {
          s.getTracks().forEach(x => x.stop());
          if (!late) rej(new DOMException('mic track ended as it opened', 'NotReadableError'));
          return;
        }
        res(s);
      }, e => { clearTimeout(t); if (!late) rej(e); });
    });
  }
  async function mic() {
    clearTimeout(streamT);
    const aec = !!(rec && rec.handsFree);
    if (stream && stream.aec !== aec) closeMic();
    if (!stream || !stream.active) {
      if (!micOpening) micOpening = (async () => {
        let err = null, n = 0;
        while (++n <= MIC_TRIES) {
          if (n > 1) {
            await new Promise(res => setTimeout(res, MIC_RETRY_MS));
            if (!rec || rec.cancelled) { n--; break; }       // the press ended: stop trying
            ind(rec.t.pane).title = 'mic waking · try ' + n;
          }
          const id = err && GONE.test(err.name) ? null : await pickMic();
          try {
            const s = await openMic(id, aec);
            s.aec = aec;
            const tr = s.getAudioTracks()[0];
            s.headset = HEADSET.test((tr && tr.label) || '') || (!id && onlyHeadsets);
            s.tries = n;
            return s;
          } catch (e) {
            err = e;
            picked = undefined;
            if (FINAL.test(e.name)) break;
          }
        }
        err.tries = Math.min(n, MIC_TRIES);
        throw err;
      })();
      try { stream = await micOpening; } finally { micOpening = null; }
    }
    return stream;
  }
  // A kept mic from before a device change (earbuds connected or gone) is not reused: the next press picks again.
  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener)
    navigator.mediaDevices.addEventListener('devicechange', () => { picked = undefined; if (!rec && !micOpening) closeMic(); });
  function releaseMicLater() {
    if (stream && stream.headset) { closeMic(); return; }
    clearTimeout(streamT);
    streamT = setTimeout(() => { if (stream && !rec) { stream.getTracks().forEach(t => t.stop());
                                                       stream = null; } }, STREAM_KEEP_MS);
  }

  async function start(options = {}) {
    if (rec) return;
    const t = target(options.pane);
    if (!t) { show(null, 'err', 'No agent pane selected'); return; }
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      const hint = !window.isSecureContext ? 'Microphone needs the HTTPS phone link from Ops' : 'Recording unavailable in this browser';
      show(t, 'err', hint, 5000); announce(t, 'error', hint); return;
    }
    const r = rec = {chunks: [], t0: performance.now(), pressed: performance.now(), t, cancelled: false, mr: null,
      handsFree: !!options.handsFree, how: options.how || 'tap', epoch};
    // iOS/WebKit requires creating and resuming AudioContext synchronously inside the tap gesture, before await getUserMedia().
    ensureAudioContext();
    take();
    holdReloads();
    announce(t, 'starting', 'Allow microphone');
    // A stopped worker takes its last load time (~10 s) to come back; the wheel says so instead of looking lost
    // (The owner's 20:37 and 21:04 dictations on 2026-10-06 each waited 8.4 s on one with nothing said).
    fetch('/api/stt/warm', {method: 'POST', headers: H, body: '{}'}).then(res => res.json())
      .then(j => { if (j.cold) r.wake = r.t0 + 1000 * (j.load || 10); }).catch(() => {});
    if (r.handsFree) fetch('/api/turn/warm', {method: 'POST', headers: H, body: '{}'}).catch(() => {});
    // Read before anything below dirties the page: these two reads after it forced a full layout inside the press.
    const box = composerOf(t.ta), span = box && xspan(box, t.ta);
    // A hollow dot and a faint ring until the mic gives its first sound (meter()): a Bluetooth headset is silent
    // for about half a second while it switches to headset mode, and words said before that are not recorded.
    show(t, 'wake');
    t.pane.classList.add('ptt-rec', 'ptt-wake');
    const x = xzone(t.pane);
    if (x && span) {             // inside the text box, not over the toolbar
      placeX(x, box, t.ta, span);
      requestAnimationFrame(() => { if (rec === r) x.classList.toggle('hot', overX(r)); });
    }
    try {
      await capture(r);
    } catch (e) {
      if (rec !== r) return;
      micFailed(r, e);
    }
  }

  // The mic for recording r, and its recorder and meter. Run again by the track's `ended` when the mic dies before
  // its first sound (a headset dropping its link while it switches): nothing was heard yet, so nothing is lost.
  async function capture(r, pre = null) {
    const s = pre ? pre.st : await mic();
    if (rec !== r || r.cancelled) {
      if (!rec) { s.getTracks().forEach(track => track.stop()); stream = null; }
      return;
    }
    if (s.tries) { r.tries = (r.tries || 0) + s.tries; s.tries = 0; }      // 0: a kept stream, opened before
    r.headset = s.headset;
    const mime = recMime();
    const mr = pre && pre.mr ? pre.mr : new MediaRecorder(s, mime ? {mimeType: mime} : {});
    r.mr = mr;
    const chunks = r.chunks = pre && pre.mr ? pre.chunks : [];
    mr.ondataavailable = e => { if (e.data && e.data.size) chunks.push(e.data); };
    if (mr.state === 'inactive') mr.start();
    if (!pre) r.t0 = performance.now();
    const tr = s.getAudioTracks()[0];
    r.mic = ((tr && tr.label) || 'microphone').replace(/\s*\([0-9a-f]{4}:[0-9a-f]{4}\)$/i, '');
    ind(r.t.pane).title = 'listening · ' + r.mic;
    if (tr) {
      const onEnded = () => {     // the system took the mic away; a page's own stop() fires none
        if (rec !== r || r.mr !== mr || r.stopping) return;
        if (r.live || r.reopened) { stop('mic-ended'); return; }
        r.reopened = true;
        mr.ondataavailable = mr.onstop = null;
        try { mr.stop(); } catch (_) {}
        if (r.unmeter) r.unmeter();
        clearTimeout(r.limit);
        r.mr = null;
        closeMic();
        capture(r).catch(e => { if (rec === r) micFailed(r, e); });
      };
      tr.addEventListener('ended', onEnded, {once: true});
      r.untrack = () => tr.removeEventListener('ended', onEnded);
    }
    meter(s, r, pre);
    if (rec !== r) return;
    if (r.handsFree) turnFeed(s, r);
    announce(r.t, 'recording', 'Listening');
    const limit = api.limitMs != null ? api.limitMs : LIMIT_MS;
    r.limit = limit > 0 ? setTimeout(() => stop('limit'), limit) : null;
  }

  // A mic that would not open, after its retries. Noted with the browser's reason: the 12:01 failure left no trace.
  function micFailed(r, e) {
    const name = (e && e.name) || 'Error';
    note('failed', ('mic ' + name + ': ' + ((e && e.message) || '')).trim(),
         {how: r.how, held: Math.round(performance.now() - r.pressed), tries: (e && e.tries) || r.tries || 1});
    finish();
    const hint = name === 'NotAllowedError' ? 'Microphone blocked'
      : name === 'NotFoundError' ? 'No microphone' : 'Mic did not open · press again';
    show(r.t, 'err', hint, 3000); announce(r.t, 'error', hint);
  }

  /* Live level: the dot swells with the voice, so a mic that hears nothing
     is visible while holding, not after. The loudest moment is kept: a clip
     that never rose above the noise floor is not sent to Whisper at all —
     given silence, Whisper recites its vocabulary hint (2026-10-01: the
     user's first real clip came back "Workbench, PLS, MSC,"). */
  let actx = null;
  const isIOS = /iPhone|iPad|iPod/i.test(navigator.userAgent || '')
    || (/Macintosh/i.test(navigator.userAgent || '') && (navigator.maxTouchPoints || 0) > 1);
  const isMobile = isIOS || /Android|Mobile/i.test(navigator.userAgent || '')
    || !!(window.matchMedia && matchMedia('(pointer: coarse)').matches);
  function ensureAudioContext() {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    if (!actx || actx.state === 'closed') {
      tapReady = null;
      if (isIOS) actx = new AC();
      else {
        try { actx = new AC({sinkId: {type: 'none'}}); }
        catch (_) { actx = new AC(); }
      }
    }
    if (actx.state === 'suspended') { try { actx.resume().catch(() => {}); } catch (_) {} }
    return actx;
  }
  const SILENT_RMS = 0.006;
  /* The meter reads 15 times a second, not every display frame, and the dot steps without a CSS transition: a frame on every
     vsync for as long as he talks is GPU work on a card he shares with GPU jobs ("everything kind of lags"). */
  const METER_MS = 66;
  /* A dead mic is stopped, not recorded to the end: the owner's phone gave exact zeros for 109 s and 16 s while he talked (20-11 18:47-18:49,
     ptt.jsonl 'starved / no other mic' at 0.7 s, then 'silent / all zeros' 1637 of 1637 reads), and only his release said "No speech heard".
     Once nothing is left to move to (MOVES used, or a headset past its wake) and the reads are still zeros after DEAD_MS, deadMic()
     stops it and says so in the box. A guest on a call keeps talking: his words come from the call at release (callVoice). */
  const DEAD_MS = 1000, HEADSET_DEAD_MS = 2500;
  const DEAD_TEXT = 'Mic is silent: another app has it. Nothing recorded.';
  // The mic's first sound: the dot fills, and r.lead (ms since the press) goes into the note. A waking Bluetooth
  // headset gives exact zeros until it is up (2026-10-09: ~1 s in the owner's clips, ~0.5 s with tools/bt_fastswitch.py).
  function awake(r, heard = true) {
    if (r.live) return;
    r.live = true;
    if (heard) r.lead = Math.round(performance.now() - r.pressed);
    // Only a Bluetooth mic loses the start of what is said while it wakes, so only it ticks. A wired mic took 234-300 ms
    // that night, either side of the line: an unexplained beep on 2 of his 3 presses ("I hear a weird sound").
    if (r.headset && r.lead > READY_TICK_MS) readyTick();
    r.t.pane.classList.remove('ptt-wake');
    const e = r.t.pane.querySelector('.ptt-ind');
    if (e && e.dataset.s === 'wake') { e.dataset.s = 'rec'; e.title = TITLE.rec; }
  }
  // A soft 60 ms tick in the headphones once a waking mic hears: the earbuds' first half second is not recorded,
  // and the owner dictates without looking at the dot.
  // Its own short-lived context: the meter's has no output. 'playback' keeps the tick from pulling the music's graph to a
  // shorter quantum; closed when the tick ends, so no output stream stays open.
  function readyTick() {
    try {
      const c = new AudioContext({latencyHint: 'playback'});
      let closed = false;
      const close = () => { if (!closed) { closed = true; clearTimeout(ft); c.close().catch(() => {}); } };
      const ft = setTimeout(close, 500);
      if (c.state === 'suspended') c.resume().catch(close);
      const o = c.createOscillator(), g = c.createGain(), t = c.currentTime;
      o.frequency.value = 1320;
      g.gain.setValueAtTime(0, t);
      g.gain.linearRampToValueAtTime(.3, t + .005);
      g.gain.exponentialRampToValueAtTime(.001, t + .06);
      o.connect(g); g.connect(c.destination); o.onended = close;
      o.start(t); o.stop(t + .07);
      api.readyTicks++;
    } catch (_) {}
  }
  // pre: a probe's own source and analyser (starved()), reused: a second source on the same track read half zeros (14-11)
  function meter(s, r, pre = null) {
    try {
      // No output device on desktop Chrome; omit unsupported sinkId on iOS/WebKit (handled by ensureAudioContext).
      actx = ensureAudioContext();
      if (!actx) throw new Error('no AudioContext');
      const src = pre && pre.src ? pre.src : actx.createMediaStreamSource(s), an = pre && pre.an ? pre.an : actx.createAnalyser();
      if (!pre || !pre.an) { an.fftSize = 1024; src.connect(an); }
      const buf = new Float32Array(an.fftSize);
      // One meter per recording: a move or reopen starts a new one, and the old loop (reading the closed stream's zeros
      // into r.zeros and r.gaps) stops.
      const own = r.meters = (r.meters || 0) + 1, m0 = performance.now();
      let meterT = 0;
      r.peak = 0; r.ticks = 0; r.zeros = 0; r.gaps = 0; r.unmeter = () => { clearTimeout(meterT); try { src.disconnect(); } catch (_) {} };
      const tick = () => {
        if (rec !== r || r.meters !== own) return;
        an.getFloatTimeDomainData(buf);
        let sum = 0; for (const v of buf) sum += v * v;
        const rms = Math.sqrt(sum / buf.length);
        if (rms > 0) awake(r); else { r.zeros++; if (r.live) r.gaps++; }
        r.peak = Math.max(r.peak, rms); r.ticks++;
        // A wired mic gives its first sound within ~70 ms. Mostly exact zeros after STARVED_MS is another tab holding it:
        // the starved stream lets an odd non-zero read through (2 of 38 on the server), so a share, not the first sound.
        // A Bluetooth headset waking is all zeros for up to ~1.2 s and keeps its own path.
        /* A live wired mic never reads exact zero once it has sounded (0 of 360 reads, single tab, 14-11). A starved one
           is often only partly starved: runs of zeros between real reads (2 tabs on one source: 4-48 of 60 reads), and
           the clip it records is chopped. GAPS such reads move it as surely as all zeros after STARVED_MS. */
        /* The dictation source (DICTATION) is opened by this page alone (Seawarden skips it, hearingMic), so 2-3 zero reads on
           it are filter-chain hiccups, not a holder (the server 17-11 21:04 and 21:56: 2 zeros in 13-22 reads moved it to the raw
           TONOR). A second tab that does hold it reads 4-48 zeros in 60: it moves at DICT_GAPS gaps, or DICT_ZEROS zeros that
           are DICT_SHARE of the reads after STARVED_MS. Every other source keeps the GAPS rule. */
        const dead = performance.now() - m0 > STARVED_MS && r.zeros >= .8 * r.ticks;
        const dictBad = r.gaps >= DICT_GAPS || performance.now() - m0 > STARVED_MS && r.zeros >= DICT_ZEROS && r.zeros >= DICT_SHARE * r.ticks;
        // Desktop Linux PipeWire multi-tab contention probe: skip on mobile/coarse devices where CoreAudio/Android
        // has a single virtual mic and a 400-800 ms warm-up is normal (caused 71.4% iOS PTT failures).
        if (!isMobile && !r.headset && !r.probing && (r.moves || 0) < MOVES
            && (DICTATION.test(r.mic || '') ? dictBad : r.gaps >= GAPS || dead))
          starved(r, s, an).catch(() => {});
        // nothing but zeros (an odd read let through), no sound in any of it, and nowhere left to move: the mic is someone else's
        const quiet = performance.now() - m0;
        if (!r.deadMic && !r.probing && r.ticks >= 3 && r.zeros >= r.ticks - 1 && r.peak < SILENT_RMS
            && (r.headset ? quiet > HEADSET_DEAD_MS : quiet > DEAD_MS && (r.moves || 0) >= MOVES)) {
          r.deadMic = true;
          deadMic(r).catch(() => {});
        }
        if (r.handsFree) {
          const now = performance.now();
          if (rms > .018) { r.heard = true; r.lastVoice = now; }
          // While the turn service listens (turnFeed) it decides the ending; this loudness rule is its fallback.
          if (!r.turn && r.heard && now - r.lastVoice > 1400 && now - r.t0 > 800) { stop('quiet'); return; }
          if (!r.heard && !r.heardTurn && now - r.t0 > 15000) {
            cancel(false, 'no-speech'); announce(r.t, 'error', 'No speech heard. Tap mic to try again.'); return;
          }
        }
        ind(r.t.pane).firstChild.style.transform = 'scale(' + (1 + Math.min(.8, rms * 12)) + ')';
        r.lvl = (r.lvl || 0) * .42 + Math.min(1, rms * 14) * .58;
        r.t.pane.style.setProperty('--ptt-lvl', r.lvl.toFixed(3));
        meterT = setTimeout(tick, METER_MS);
      };
      meterT = setTimeout(tick, METER_MS);
    } catch (_) {
      r.peak = null; awake(r, false);
      if (r.handsFree) { cancel(false, 'no-meter'); announce(r.t, 'error', 'Hands-free unavailable. Use the mic button.'); }
    }
  }

  /* The mic this recording opened is held by another tab (all zeros, see STARVED_MS). Our other pages are asked again
     (a page still on an older ptt.js does not listen to take), then every other input that is not a headset is opened
     at once for PROBE_MS and the recording moves to the loudest that hears; only zeros were recorded so far, so nothing
     said is lost by switching. A Meet tab on Default leaves the TONOR's raw input free (TONOR clean and Default are the
     same device to Chrome). Noted either way, with what was seen. */
  // A probe records from its open, so a longer listen loses no words; 400 ms let a held door look clean (14-11).
  const PROBE_MS = 700, CHECK_MS = 400, PROBE_OPEN_MS = 800, PROBE_READ_MS = 40;
  const PLAIN = /^(audio|device|mono|stereo|analog|digital|controller|input|microphone|default|usb|array)$/;
  const words = label => String(label).toLowerCase().split(/[^a-z0-9]+/).filter(w => w.length >= 4 && !PLAIN.test(w));
  function quickMic(id, aec) {                      // a device that has not opened in PROBE_OPEN_MS is skipped
    return new Promise(res => {
      let done = false;
      const t = setTimeout(() => { done = true; res(null); }, PROBE_OPEN_MS);
      openMic(id, aec).then(st => {
        if (done) { st.getTracks().forEach(x => x.stop()); return; }
        clearTimeout(t); done = true; res(st);
      }, () => { if (!done) { clearTimeout(t); done = true; res(null); } });
    });
  }
  /* Reads each probe {an} every PROBE_READ_MS for ms. A fresh open gives a few zeros and a pop before it runs (14-11:
     [0, 151.9, 21, 7, 3.3, ...] on the Ryzen line-in), so each probe is judged from its first sound: `sounded` reads
     after it, `gaps` zero reads after it, and `peak` from the third read after it (the pop left out). */
  async function listen(list, ms) {
    const buf = new Float32Array(1024), N = Math.max(3, Math.round(ms / PROBE_READ_MS));
    for (const p of list) Object.assign(p, {peak: 0, hits: 0, sounded: 0, gaps: 0});
    for (let n = 0; n < N; n++) {
      await new Promise(res => setTimeout(res, PROBE_READ_MS));
      for (const p of list) {
        p.an.getFloatTimeDomainData(buf);
        let sum = 0; for (const v of buf) sum += v * v;
        const rms = Math.sqrt(sum / buf.length);
        if (rms > 0) p.hits++;
        if (p.hits) { p.sounded++; if (!rms) p.gaps++; if (p.sounded > 2) p.peak = Math.max(p.peak, rms); }
      }
    }
  }
  const hears = p => p.sounded >= 3 && !p.gaps;
  /* Opens every other input that is not a headset (and not `from`), listens to them beside `cur` and returns the one to
     move to, or null. Only the same microphone's other door may take over: an input that gave zeros or gaps too is the
     held device under another name (TONOR clean = Default), and one sharing a word with it or with the mic in use is
     its other door (TONOR TC30); moving to a stranger input (the Ryzen line-in hears hiss) made every press after
     silent (14-11 22:03). Each probe records from its open (`mr`), so what is said while probing is kept. */
  async function probeKin(cur, from, label, aec, record) {
    let all = [];
    try {
      all = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'audioinput' && d.label
        && d.deviceId !== 'default' && d.deviceId !== 'communications' && d.deviceId !== from && !HEADSET.test(d.label));
    } catch (_) {}
    actx = ensureAudioContext();
    if (!actx) return {best: null, freed: false, tried: 0, seen: []};
    const probes = (await Promise.all(all.map(async d => {
      const st = await quickMic(d.deviceId, aec);
      if (!st) return null;
      try {
        const src = actx.createMediaStreamSource(st), an = actx.createAnalyser();
        an.fftSize = 1024; src.connect(an);
        const p = {d, st, src, an, chunks: [], mr: null};
        if (record) {
          p.mr = new MediaRecorder(st, recMime() ? {mimeType: recMime()} : {});
          p.mr.ondataavailable = e => { if (e.data && e.data.size) p.chunks.push(e.data); };
          p.mr.start(); p.t0 = performance.now();
        }
        return p;
      } catch (_) { st.getTracks().forEach(x => x.stop()); return null; }
    }))).filter(Boolean);
    await listen(cur ? [cur, ...probes] : probes, PROBE_MS);
    /* Default names no device (Linux Chrome labels it "Default"): then the mic with two doors is taken for it (a filter source
       made the default over its own raw input: TONOR clean and TONOR TC30), so a word two inputs share counts as dead too. */
    const dead = new Set([label || '', ...probes.filter(p => !hears(p)).map(p => p.d.label)].flatMap(words));
    if (!words(label || '').length || !all.some(d => d.label === label)) {      // not one of the named inputs: Default
      const seen = new Map();
      for (const p of probes) for (const w of new Set(words(p.d.label))) seen.set(w, (seen.get(w) || 0) + 1);
      for (const [w, n] of seen) if (n > 1) dead.add(w);
    }
    const kin = p => words(p.d.label).some(w => dead.has(w));
    // A clean door (the EQ'd filter source) before the raw one, then the loudest ("I want the clean toner, not the raw").
    const clean = p => /\bclean\b/i.test(p.d.label) ? 1 : 0;
    const best = probes.filter(p => hears(p) && kin(p)).sort((a, b) => clean(b) - clean(a) || b.peak - a.peak)[0] || null;
    const freed = cur && hears(cur);
    for (const p of probes) {
      if (p !== best || !record) try { p.src.disconnect(); } catch (_) {}
      if (p !== best) {
        if (p.mr) { p.mr.ondataavailable = null; try { p.mr.stop(); } catch (_) {} }
        p.st.getTracks().forEach(x => x.stop());
      }
    }
    // A kin door that hears wins even when the held one seems freed: a partly starved mic can look clean for 400 ms.
    return {best, freed, tried: probes.length,
            seen: probes.map(p => p.d.label.slice(0, 24) + ':' + p.sounded + '/' + p.gaps).join(' ')};
  }
  const PRE_TICKS = 3;                     // ~200 ms of sound before a move: kept (starved())
  /* A clip that moved: each door's part decoded at 16 kHz, its overlap with the next part cut, joined into one WAV.
     Anything that will not decode sends the last part alone, as before the parts were kept. */
  async function joined(r, last) {
    const ctx = new OfflineAudioContext(1, 1, 16000);
    const pcm = async b => {
      const a = await ctx.decodeAudioData(await b.arrayBuffer()), n = a.numberOfChannels, x = new Float32Array(a.length);
      for (let c = 0; c < n; c++) { const d = a.getChannelData(c); for (let i = 0; i < x.length; i++) x[i] += d[i] / n; }
      return x;
    };
    const parts = [];
    for (const p of await Promise.all(r.pres)) {
      const x = await pcm(p.blob);
      parts.push(x.subarray(0, Math.max(0, x.length - Math.round(p.cut * 16))));
    }
    parts.push(await pcm(last));
    const n = parts.reduce((a, x) => a + x.length, 0), out = new Int16Array(n);
    let o = 0;
    for (const x of parts) for (let i = 0; i < x.length; i++) out[o++] = Math.max(-1, Math.min(1, x[i])) * 0x7fff;
    const kept = Math.round((n - parts[parts.length - 1].length) / 16);
    const buf = new ArrayBuffer(44 + n * 2), v = new DataView(buf);
    const str = (at, t) => { for (let i = 0; i < t.length; i++) v.setUint8(at + i, t.charCodeAt(i)); };
    str(0, 'RIFF'); v.setUint32(4, 36 + n * 2, true); str(8, 'WAVE'); str(12, 'fmt ');
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true); v.setUint32(24, 16000, true);
    v.setUint32(28, 32000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true); str(36, 'data');
    v.setUint32(40, n * 2, true); new Int16Array(buf, 44).set(out);
    return {blob: new Blob([buf], {type: 'audio/wav'}), kept};
  }
  const recMime = () => ['audio/webm;codecs=opus', 'audio/mp4', 'audio/webm'].find(m => MediaRecorder.isTypeSupported(m)) || '';
  /* Whether this page may wait on the call when its mic is dead (/api/stt/callvoice {probe}: only a guest's door says yes).
     Asked once per page; an answer that does not come counts as no, so a dead mic is never left recording. */
  let guestP = null;
  const callGuest = () => guestP = guestP || fetch('/api/stt/callvoice', {method: 'POST', headers: H, body: JSON.stringify({probe: true})})
    .then(res => res.ok ? res.json() : {}).then(j => !!j.guest).catch(() => false);
  // The mic of recording r reads only zeros with nowhere to move (meter, DEAD_MS): stop it, keep the box as it was, say why there.
  async function deadMic(r) {
    const guest = await callGuest();
    if (rec !== r || r.stopping || r.cancelled) return;
    if (guest) { announce(r.t, 'recording', 'Phone mic is on the call · keep talking, your voice comes from the call'); return; }
    note('silent', 'dead mic', {how: r.how, held: Math.round(performance.now() - r.pressed), mic: r.mic || undefined,
                                zeros: r.zeros, ticks: r.ticks, move: r.moves || undefined});
    cancel(false, 'dead-mic');
    if (!rec) closeMic();                         // a dead mic is not kept for the next press
    show(r.t, 'err', 'mic silent · ' + (r.mic || 'microphone'), 8000);
    announce(r.t, 'error', DEAD_TEXT);
  }

  /* The mic this recording opened is held by another tab (all zeros or gaps, see GAPS). Our other pages are asked again
     (take; a page of another origin, Seawarden on :8960, cannot hear it), then the recording moves to the same mic's
     other door (probeKin), which this page then opens first on its next presses (`picked`) until a device changes.
     Noted either way, with what was seen. */
  async function starved(r, s, an0) {
    r.probing = true;
    take();
    const tr = s.getAudioTracks()[0], from = (tr && tr.getSettings && tr.getSettings().deviceId) || '';
    const info = {how: r.how, mic: r.mic, held: Math.round(performance.now() - r.pressed), zeros: r.zeros, ticks: r.ticks,
                  gaps: r.gaps, trigger: r.gaps >= (DICTATION.test(r.mic || '') ? DICT_GAPS : GAPS) ? 'gaps' : 'zeros', track: tr ? (tr.muted ? 'muted' : tr.readyState) : 'none', ctx: actx ? actx.state : 'none'};
    const aec = !!r.handsFree;
    const res = await probeKin({an: an0}, from, r.mic, aec, true);
    let best = res.best;
    const why = rec !== r || r.stopping ? 'released' : best ? 'moved' : res.freed ? 'freed' : 'no other mic';
    if (why !== 'moved' && best) {
      try { best.src.disconnect(); } catch (_) {}
      if (best.mr) { best.mr.ondataavailable = null; try { best.mr.stop(); } catch (_) {} }
      best.st.getTracks().forEach(x => x.stop()); best = null;
    }
    note('starved', why, {...info, tried: res.tried, seen: res.seen, to: best ? best.d.label.slice(0, 60) : undefined,
                          move: (r.moves || 0) + 1});
    r.probing = false;
    r.moves = best ? (r.moves || 0) + 1 : MOVES;            // nothing better: stay, and stop looking for this clip
    if (!best) return;
    // the next press opens the door that hears, not the held one; the dictation source is left for dictDownMs only (// "I want the clean toner, not the raw"): then it is tried again
    picked = best.d.deviceId;
    dictDownUntil = DICTATION.test(r.mic || '') ? performance.now() + (api.dictDownMs ?? DICT_DOWN_MS) : 0;
    /* The clip goes on from the probe's recorder, which ran from its open. What the held door recorded before is kept
       when the meter heard sound in it (PRE_TICKS): a partly starved door hears for a while first, and dropping it lost
       the start of what was said (1817 ms held, 23 of 26 reads sound, 1.9 s of a 4.7 s clip gone).
       `cut`: the part it recorded after the probe opened, which the probe has too. All zeros is dropped as before. */
    const mr = r.mr;
    if (mr && mr.state !== 'inactive' && info.ticks - info.zeros >= PRE_TICKS && best.t0) {
      const ch = r.chunks, type = mr.mimeType || 'audio/webm', cut = performance.now() - best.t0;
      r.pres = r.pres || [];
      r.pres.push(new Promise(res => {
        const fin = () => { clearTimeout(t); res({blob: new Blob(ch, {type}), cut}); };
        const t = setTimeout(fin, 2000);
        mr.onstop = fin;
      }));
      try { mr.stop(); } catch (_) {}
    } else if (mr) { mr.ondataavailable = mr.onstop = null; try { mr.stop(); } catch (_) {} }
    if (r.unmeter) r.unmeter();
    clearTimeout(r.limit);
    r.mr = null;
    closeMic();
    Object.assign(best.st, {aec, headset: false, tries: 0, moved: true});
    stream = best.st;
    r.moved = best.d.label.slice(0, 60);
    capture(r, best).catch(e => { if (rec === r) micFailed(r, e); });
  }

  /* A mic for a page's own voice mode (Seawarden's mic button and hands-free, globe/chat.js), checked like a press:
     opened on this page's pick, listened to for PROBE_MS, and moved to the same mic's other door when another tab
     holds it. Resolves to a MediaStream the caller owns and stops. */
  async function hearingMic(opts = {}) {
    const aec = opts.echoCancellation !== false;
    take();
    // A page's voice mode (Seawarden) leaves the dictation source to the push-to-talk: a second tab on it starved both (blind review 17-11).
    let id = opts.dictation ? await pickMic() : await chooseMic(true);
    let s;
    try { s = await openMic(id, aec); } catch (e) { if (!id) throw e; picked = undefined; id = null; s = await openMic(null, aec); }
    let src = null;
    try {
      actx = ensureAudioContext();
      if (!actx) return s;
      src = actx.createMediaStreamSource(s);
      const an = actx.createAnalyser(); an.fftSize = 1024; src.connect(an);
      const cur = {an};
      await listen([cur], CHECK_MS);
      const tr = s.getAudioTracks()[0], from = (tr && tr.getSettings && tr.getSettings().deviceId) || '';
      const onDict = DICTATION.test((tr && tr.label) || '');          // the dictation source: gaps, not a single zero
      if ((onDict ? cur.sounded >= 3 && cur.gaps < DICT_GAPS : hears(cur)) || actx.state !== 'running') return s;
      const res = await probeKin(cur, from, tr && tr.label, aec, false);
      note('starved', res.best ? 'moved' : res.freed ? 'freed' : 'no other mic',
           {how: opts.how || 'page', mic: tr && tr.label, gaps: cur.gaps, sounded: cur.sounded, tried: res.tried, seen: res.seen,
            to: res.best ? res.best.d.label.slice(0, 60) : undefined});
      if (!res.best) return s;
      picked = res.best.d.deviceId;
      dictDownUntil = onDict ? performance.now() + (api.dictDownMs ?? DICT_DOWN_MS) : 0;
      s.getTracks().forEach(x => x.stop());
      return res.best.st;
    } catch (e) { s.getTracks().forEach(x => x.stop()); throw e; }   // the caller never got the stream: nobody else can release the mic
    finally { try { if (src) src.disconnect(); } catch (_) {} }
  }

  /* Hands-free turn-taking ("so it doesn't interrupt me when I'm speaking"). While hands-free
     listens, the mic goes in 0.2 s pieces of 16 kHz PCM to /api/turn/feed (panes/turn.py: Silero VAD plus Smart Turn,
     which hears from intonation whether a pause ends the sentence), and the turn ends when it says so. Any failure
     hands the ending back to the loudness rule in meter(). */
  const TURN_MS = 200;
  /* process() returning true keeps the node alive and called ~375 times a second for good, connected or not: the owner posts
     to its port when the mic goes (turnFeed's unmeter, pocket.js closeMic), and the next false lets it go. */
  const TAP = "registerProcessor('wb-tap', class extends AudioWorkletProcessor {" +
    " constructor() { super(); this.port.onmessage = () => { this.off = true; }; }" +
    " process(i) { if (this.off) return false; const c = i[0] && i[0][0]; if (c) this.port.postMessage(c.slice(0)); return true; } });";
  let tapReady = null;
  function int16(chunks, ratio) {             // the browser's rate (usually 48 kHz) down to 16 kHz
    const n = chunks.reduce((a, c) => a + c.length, 0), all = new Float32Array(n);
    let o = 0; for (const c of chunks) { all.set(c, o); o += c.length; }
    const m = Math.floor(n / ratio), out = new Int16Array(m);
    for (let i = 0; i < m; i++) {             // average each window: a cheap low-pass before dropping samples
      const a = Math.floor(i * ratio), b = Math.max(a + 1, Math.floor((i + 1) * ratio));
      let sum = 0; for (let j = a; j < b; j++) sum += all[j];
      out[i] = Math.max(-1, Math.min(1, sum / (b - a))) * 32767;
    }
    return out;
  }
  function b64(view) {
    const bytes = new Uint8Array(view.buffer, view.byteOffset, view.byteLength);
    let bin = ''; for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return btoa(bin);
  }
  const pcm16 = (chunks, ratio) => b64(int16(chunks, ratio));
  async function turnFeed(s, r) {
    if (!actx || !actx.audioWorklet || !window.AudioWorkletNode) return;
    try {
      if (!tapReady) {
        const u = URL.createObjectURL(new Blob([TAP], {type: 'text/javascript'}));
        tapReady = actx.audioWorklet.addModule(u).finally(() => URL.revokeObjectURL(u));
      }
      await tapReady;
    } catch (_) { tapReady = null; return; }
    if (rec !== r || r.stopping) return;
    const src = actx.createMediaStreamSource(s), tap = new AudioWorkletNode(actx, 'wb-tap');
    const mute = actx.createGain(); mute.gain.value = 0;    // a worklet runs only when it reaches the output
    src.connect(tap); tap.connect(mute); mute.connect(actx.destination);
    let feedT = 0;
    const unmeter = r.unmeter;
    r.unmeter = () => { clearTimeout(feedT); if (unmeter) unmeter(); tap.port.onmessage = null; tap.port.postMessage(0); try { src.disconnect(); tap.disconnect(); mute.disconnect(); } catch (_) {} };
    const parts = [], sid = Math.random().toString(36).slice(2), ratio = actx.sampleRate / 16000;
    tap.port.onmessage = e => parts.push(e.data);
    r.turn = true;
    let first = true;
    const giveUp = () => { r.turn = false; r.lastVoice = performance.now(); };
    const tick = async () => {
      if (rec !== r || r.stopping) return;
      if (parts.length) {
        try {
          const res = await fetch('/api/turn/feed', {method: 'POST', headers: H,
            body: JSON.stringify({sid, reset: first, pcm: pcm16(parts.splice(0), ratio)})});
          first = false;
          const out = res.ok ? await res.json() : {error: res.status};
          if (rec !== r) return;
          if (out.error) { giveUp(); return; }
          if (out.heard) r.heardTurn = true;
          if (out.done) { stop('turn'); return; }
        } catch (_) { if (rec === r) giveUp(); return; }
      }
      feedT = setTimeout(tick, TURN_MS);
    };
    feedT = setTimeout(tick, TURN_MS);
  }

  function finish() {
    const close = rec && rec.closeMic;
    if (rec) clearTimeout(rec.limit);
    if (rec && rec.untrack) rec.untrack();
    if (rec && rec.unmeter) rec.unmeter();
    if (rec) { rec.t.pane.classList.remove('ptt-rec', 'ptt-wake'); rec.t.pane.style.removeProperty('--ptt-lvl'); }
    rec = null;
    keyToggle = false;
    backToggle = false;
    if (close || (stream && stream.moved)) closeMic(); else releaseMicLater();
    queueMicrotask(holdReloads);                  // after stop() has filed the clip it is sending, if any
  }
  function closeMic() {
    clearTimeout(streamT);
    if (stream) stream.getTracks().forEach(t => t.stop());
    stream = null;
  }

  // Cancels the recording. A transcription already in flight is kept unless `drop` (the voice Stop button):
  // blur and Escape used to discard it too, so alt-tabbing while it transcribed lost the message.
  function cancel(drop = false, why = drop ? 'stop' : 'voice') {
    if (drop) {
      epoch++;
      for (const f of flights) {
        f.controller.abort(); clear(f.t, f.tok); announce(f.t, 'cancelled'); note('dropped', why, f.info);
      }
      flights.clear();
      queueMicrotask(holdReloads);
    }
    if (!rec) return;
    const r0 = rec.t;
    rec.cancelled = true;
    const mr = rec.mr;
    const stopping = rec.stopping;
    note('cancelled', why, {how: rec.how, held: Math.round(performance.now() - rec.t0), mic: !!mr, lead: rec.lead});
    finish();
    if (mr && mr.state !== 'inactive') { if (!stopping) mr.onstop = null; mr.stop(); }
    clear(r0);
    announce(r0, 'cancelled');
  }

  /* `why`: what ended the recording when it was not the release (limit, blur, missed, hidden, turn, quiet); it goes
     into the 'sent' note, so a clip cut short says what cut it. */
  async function stop(why = '') {
    if (!rec || rec.stopping) return;             // a second release while this one finishes
    const r = rec;
    if (!why && overX(r)) { cancel(false, 'x'); show(r.t, 'err', 'cancelled', 1500); return; }
    if (!r.mr) {                                  // released before the mic opened: nothing was recorded
      const long = performance.now() - r.t0 >= MIN_MS;
      cancel(false, long ? 'mic-opening' : 'too-short');
      if (long) show(r.t, 'err', 'mic was still opening · nothing recorded', 3000);
      return;
    }
    if (performance.now() - r.t0 < MIN_MS) { cancel(false, 'too-short'); return; }
    r.stopping = true;
    const tUp = performance.now();                // release: the wait starts here
    const mr = r.mr;
    const done = new Promise(res => {
      const fin = () => { clearTimeout(t); mr.onstop = null; res(); };
      const t = setTimeout(fin, mr.state === 'inactive' ? 300 : 2000);
      mr.onstop = fin;
      if (mr.state !== 'inactive') { try { mr.stop(); } catch (_) { fin(); } }
    });
    await done;
    if (rec === r) finish();
    if (r.cancelled || r.epoch !== epoch) return;
    // peak: the meter's loudest moment (RMS x 1000; SILENT_RMS is 6) and the mic it came from, so an 'empty' clip
    // says whether the mic gave sound without a voice in it (11-10 15:16: two clips, voice 0, cause unseen).
    const info = {how: r.how, clip: Math.round(tUp - r.t0), away: r.away || undefined, lead: r.lead,
                  peak: r.peak != null ? Math.round(r.peak * 1000) : undefined, mic: r.mic || undefined,
                  tries: r.tries > 1 ? r.tries : undefined, to: r.moved, zeros: r.zeros || undefined,
                  ticks: r.ticks || undefined, gaps: r.gaps || undefined};
    let callOut = null;                           // the words, when the call gave them instead of the mic (callVoice)
    if (r.peak != null && r.ticks > 2 && r.peak < SILENT_RMS) {    // only if the meter ran
      // nothing but exact zeros: the device gave no signal at all (held by another tab or app), not a quiet room
      const held = r.zeros >= r.ticks;
      const tr = r.mr.stream && r.mr.stream.getAudioTracks()[0];
      if (held) {
        callOut = await callVoice(r, tUp, info);
        if (r.cancelled || r.epoch !== epoch) return;
      }
      if (!callOut) {
      show(r.t, 'err', (held ? 'mic held by another tab or app · ' : 'mic heard nothing · ') + (r.mic || 'microphone'), 3500);
      announce(r.t, 'error', held ? DEAD_TEXT : 'No speech heard');
      if (!rec) closeMic();                       // a kept mic that heard nothing is not reused: the next press opens anew
      note('silent', held ? 'all zeros' : 'quiet', {...info, track: tr ? (tr.muted ? 'muted' : tr.readyState) : undefined,
                                                   ctx: actx ? actx.state : undefined});
      return;
      }
    }
    let blob = null;
    if (!callOut) {
      blob = new Blob(r.chunks, {type: mr.mimeType || 'audio/webm'});
      if (r.pres) {
        try { const j = await joined(r, blob); blob = j.blob; info.kept = j.kept; } catch (e) { info.kept = 'failed: ' + e.name; }
        if (r.cancelled || r.epoch !== epoch) return;
      }
    }
    const tok = show(r.t, 'busy', r.wake > performance.now() ? 'waking Whisper' : '');
    const flight = {controller: new AbortController(), t: r.t, tok, info};
    flights.add(flight);
    const timeout = setTimeout(() => flight.controller.abort(), 300_000);
    const before = order;
    let sent;
    order = new Promise(res => { sent = res; });
    announce(r.t, 'transcribing', 'Transcribing');
    try {
      let out = callOut;
      if (!out) {
      const b64 = await new Promise((res, rej) => {
        const fr = new FileReader();
        fr.onload = () => res(String(fr.result).split(',')[1] || '');
        fr.onerror = rej; fr.readAsDataURL(blob);
      });
      if (r.epoch !== epoch) return;
      /* A server that went away mid-request (a restart that could not wait) loses nothing: the clip is still
         here and goes again once it is back, inside the same 5 min timeout. */
      let response;
      for (;;) {
        try {
          response = await fetch('/api/stt/transcribe', {method: 'POST', headers: H,
            signal: flight.controller.signal, body: JSON.stringify({audio: b64, mime: blob.type, lang: lang()})});
          if (response.status !== 502 && response.status !== 503) break;
        } catch (e) {
          if (e.name === 'AbortError') throw e;
        }
        if (r.epoch !== epoch) return;
        info.resent = (info.resent || 0) + 1;
        await new Promise(res => setTimeout(res, 1000));
      }
      if (response.status === 401) window.dispatchEvent(new Event('wb:auth-required'));
      if (!response.ok) throw new Error(response.status === 401 ? 'Phone access expired' : 'Transcription unavailable');
      out = await response.json();
      }
      if (r.epoch !== epoch) { clear(r.t, tok); return; }
      if (out.error) throw new Error(out.error);
      const text = (out.text || '').trim();
      Object.assign(info, heard(out));
      if (!text) {
        show(r.t, 'err', 'heard nothing', 2000); announce(r.t, 'error', 'No speech heard');
        note('empty', why, info); return;
      }
      await before;                               // an earlier clip still transcribing goes first
      if (r.epoch !== epoch) { clear(r.t, tok); return; }
      const ta = r.t.ta;
      if (!ta.isConnected || ta.disabled) {
        show(null, 'err', 'Agent pane unavailable'); announce(r.t, 'error', 'Agent pane unavailable');
        note('failed', 'pane unavailable', info); return;
      }
      const draft = ta.value.trim();
      ta.value = draft ? draft + ' ' + text : text;
      remember(ta.value.trim(), performance.now() - tUp, tUp - r.t0);
      ta.dispatchEvent(new Event('input', {bubbles: true}));
      ta.dataset.wbPtt = String(Date.now());      // the composer keeps his scroll place for a dictated send (panes/agent/composer.js)
      ta.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', bubbles: true, cancelable: true}));
      clear(r.t, tok);
      if (why === 'limit') {                      // sent, but the owner may still have been talking
        const ms = api.limitMs != null ? api.limitMs : LIMIT_MS;
        show(r.t, 'err', 'stopped at the ' + (ms >= 60000 ? Math.round(ms / 60000) + ' min' : Math.round(ms / 1000) + ' s')
             + ' limit', 5000);
      }
      announce(r.t, 'sent', text);
      if (callOut && window.WB && WB.toast) WB.toast('Sent from the call audio: your phone mic is on the call');
      note('sent', why, {...info, ms: Math.round(performance.now() - tUp), chars: text.length,
                         src: callOut ? 'call' : 'phone', pieces: callOut ? callOut.pieces : undefined});
    } catch (e) {
      if (r.epoch !== epoch) { clear(r.t, tok); return; }
      const message = e.name === 'AbortError' ? 'Transcription timed out. Try again.'
        : 'Speech failed: ' + String(e.message || e).slice(0, 60);
      show(r.t, 'err', message, 4000); announce(r.t, 'error', message); note('failed', message, info);
    } finally {
      clearTimeout(timeout);
      flights.delete(flight);
      holdReloads();
      sent();
    }
  }

  /* The phone's mic is held by a call (iOS gives it to the call app: all zeros, 22:59 on 17-11 three taps in a row). A guest on that call is also
     on the server's speakers, so the server cuts his press..release from the call audio and keeps only his voice (panes/_stt_call.py). held_ms is
     the hold, since_ms the time since release: the page's clock never meets the server's. null = no call to take it from; the caller then shows
     the old "mic held" message. */
  async function callVoice(r, tUp, info) {
    const tok = show(r.t, 'busy', 'phone mic is on the call · taking your voice from the call');
    try {
      const res = await fetch('/api/stt/callvoice', {method: 'POST', headers: H,
        body: JSON.stringify({held_ms: Math.round(tUp - r.t0), since_ms: Math.round(performance.now() - tUp), lang: lang()})});
      const out = res.ok ? await res.json() : {error: 'status ' + res.status};
      clear(r.t, tok);
      if (out.error || !(out.text || '').trim()) { info.src = ('call: ' + (out.error || 'no words')).slice(0, 80); return null; }
      return out;
    } catch (e) {
      clear(r.t, tok);
      info.src = 'call: ' + String(e.name || e).slice(0, 60);
      return null;
    }
  }

  /* Where the words stopped against where the speech did, from the worker (_stt_worker.py), in ms for the note:
     audio = the clip's length, words = where the last transcribed word ended, voice = where the voice detector last
     heard speech, tail = the worker re-read speech Whisper had skipped. words far short of voice is a dropped tail
     (2026-10-07 10:48: 11.8 s of speech came back as its first 7 s). */
  function heard(out) {
    const ms = v => typeof v === 'number' ? Math.round(v * 1000) : undefined;
    return {audio: ms(out.audio), words: ms(out.words), voice: ms(out.voice), tail: out.tail || undefined,
            lang: out.lang || lang(), device: out.device || undefined};
  }

  /* How long the words took, shown beside the sent message (user,
     2026-10-01). Kept per browser in localStorage, keyed by the exact prompt;
     agent.js looks it up when it draws a user message, so it survives a
     reload. ms runs from release to text in the composer. */
  const TIMES = 'wb.ptt.times';
  /* the language dictated in (the / menu, Voice): en, hr or auto; the server takes anything else as en */
  const lang = () => { try { return localStorage.getItem('wb.ptt.lang') || 'en'; } catch (e) { return 'en'; } };
  function remember(prompt, ms, clip) {
    if (!prompt) return;
    try {
      const all = JSON.parse(localStorage.getItem(TIMES) || '[]');
      all.push({t: prompt, ms: Math.round(ms), clip: Math.round(clip), at: Date.now()});
      localStorage.setItem(TIMES, JSON.stringify(all.slice(-200)));
    } catch (_) {}
  }

  // Capture phase: mouse side buttons, BrowserBack key, Escape cancel, missed release, and bare wb:back toggle.
  const KEY = 'BrowserBack';
  let keyAt = 0, keyToggle = false, lastDirect = 0, backToggle = false;
  const direct = () => { lastDirect = performance.now(); };
  const missed = e => { if (rec && rec.away && rec.how === 'mouse' && !(e.buttons & 24)) stop('missed'); };
  window.addEventListener('mousedown', e => {
    missed(e);
    if (!SIDE(e.button)) return;
    direct(); e.preventDefault(); e.stopPropagation();
    start({how: 'mouse'});
  }, true);
  window.addEventListener('mouseup', e => {
    if (!SIDE(e.button)) return;
    direct(); e.preventDefault(); e.stopPropagation();      // Back itself is off: static/noback.js
    stop();
  }, true);
  window.addEventListener('auxclick', e => { if (SIDE(e.button)) e.preventDefault(); }, true);
  window.addEventListener('keydown', e => {
    if (e.key === 'Escape' && rec) { cancel(false, 'escape'); return; }
    if (e.key !== KEY) return;
    direct(); e.preventDefault(); e.stopPropagation();
    if (e.repeat) return;
    if (rec && keyToggle) { keyToggle = false; stop(); return; }
    keyAt = performance.now();
    start({how: 'key'});
  }, true);
  window.addEventListener('keyup', e => {
    if (e.key !== KEY) return;
    direct(); e.preventDefault(); e.stopPropagation();
    if (!rec || keyToggle) return;
    if (performance.now() - keyAt < 250) { keyToggle = true; show(rec.t, 'rec', 'press again to send'); return; }
    stop();
  }, true);
  window.addEventListener('wb:back', () => {
    if (performance.now() - lastDirect < 1500) return;
    if (rec && backToggle) { backToggle = false; stop(); return; }
    if (rec) return;
    backToggle = true;
    start({how: 'back'}).then(() => { if (rec) show(rec.t, 'rec', 'press again to send'); else backToggle = false; });
  });

  window.addEventListener('blur', () => {
    if (window.WBpocket?.state.on) return;
    const info = live();                          // the focus lands after this event: read it a tick later
    if (info) setTimeout(() => note('left', 'blur', {...info, focus: focusName()}), 0);
    if (!rec) { closeMic(); return; }            // an idle kept mic goes with the focus: the other page gets it
    if (rec.handsFree) cancel(false, 'blur');
    else if (rec.how === 'key' && !keyToggle) stop('blur');
    else rec.away = true;
  });

  function release(drop = false, why = drop ? 'stop' : 'voice') { cancel(drop, why); closeMic(); }
  // The page going away takes its transcriptions with it: noted, then the recording is cancelled.
  window.addEventListener('pagehide', () => {
    leaving = true;
    for (const f of flights) note('dropped', 'pagehide', f.info);
    release(false, 'pagehide');
  });
  // A hidden page (another tab, minimised, or fully covered: Chrome counts that as hidden) cannot see the
  // release either: what was said is sent and the mic closes after it. Hands-free stops as before.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden || window.WBpocket?.state.on) return;
    const info = live();
    if (info) note('left', 'hidden', info);
    if (rec && !rec.handsFree && rec.mr) { rec.closeMic = true; stop('hidden'); }
    else release(false, 'hidden');
  });
  // voice.js pause (its page or pane left; `why` blur, hidden, pagehide or pane-hidden): hands-free stops and the
  // mic closes at once; a push-to-talk hold keeps to the blur rules above. Clips in flight land either way.
  const pause = (why = 'voice') => {
    const info = live();
    if (info && why === 'pane-hidden') note('left', why, info);   // the window events note themselves above
    if (!rec || rec.handsFree) release(false, why);
  };
  // Shared with pocket mode: the worklet tap, 16 kHz conversion, the headset rule and the silence floor.
  // limitMs: null = LIMIT_MS (0 = no cutoff), micOpenMs: null = MIC_OPEN_MS; a probe sets short ones. readyTicks: ticks played (readyTick), for the probe. start(),
  // stop() and readyTick() read `api` only after this line has run.
  const api = window.WBptt = {start, stop, cancel, release, pause, target, pickMic, hearingMic, TAP, int16, b64, HEADSET,
    SILENT_RMS, limitMs: null, micOpenMs: null, dictDownMs: null, readyTicks: 0, get recording() { return !!rec; }, get busy() { return flights.size > 0; },
    get dictating() { return !!(rec || flights.size); }};
})();
