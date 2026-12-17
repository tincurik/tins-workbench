/* Voice is per visible agent pane. History is silent; only newly completed
   turns are read automatically. Recording and playback never run together. */
(() => {
  const states = new WeakMap();
  let owner = null, speech = null, speechEpoch = 0;
  const synth = window.speechSynthesis;
  const canSpeak = !!synth && !!window.SpeechSynthesisUtterance;
  // Kokoro on this machine first (panes/tts.py; a human-sounding voice). The browser's own voice
  // takes over when the service fails, and Kokoro is tried again five minutes later.
  const player = window.Audio ? new Audio() : null;
  const SILENT = 'data:audio/wav;base64,UklGRjQAAABXQVZFZm10IBAAAAABAAEAwF0AAIC7AAACABAAZGF0YRAAAAAAAAAAAAAAAAAAAAAAAAAA';
  let kokoroDownAt = 0;
  const kokoroUp = () => !!player && Date.now() - kokoroDownAt > 300000;
  const canRead = !!player || canSpeak;
  const icons = {
    mic: '<rect x="6" y="2" width="4" height="8" rx="2"/><path d="M3.5 7.5a4.5 4.5 0 0 0 9 0M8 12v2M5 14h6"/>',
    sound: '<path d="M2 6h3l4-3v10l-4-3H2zM12 5a5 5 0 0 1 0 6"/>',
    loop: '<path d="M3 5a5.5 5.5 0 0 1 10 2M13 2v5H8M13 11a5.5 5.5 0 0 1-10-2M3 14V9h5"/>',
    stop: '<path d="M3.5 3.5l9 9M12.5 3.5l-9 9"/>',
    pocket: '<rect x="4.5" y="1.5" width="7" height="13" rx="1.5"/><path d="M7 12h2"/>',
  };
  const icon = name => '<svg viewBox="0 0 16 16" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">' + icons[name] + '</svg>';
  const visible = s => s.pane.isConnected && s.pane.getBoundingClientRect().width > 0 && !document.hidden;
  const gist = text => {
    const m = [...text.matchAll(/^[ \t]*(?:\*\*Gist(?::\*\*|\*\*:)|Gist:)[ \t]*/gm)].pop();
    return m ? text.slice(m.index + m[0].length).trim() : text;
  };
  function plain(text) {
    const node = document.createElement('div');
    node.innerHTML = WB.md(text);
    node.querySelectorAll('.wb-copy').forEach(e => e.remove());
    node.querySelectorAll('p,li,div,br,h1,h2,h3').forEach(e => e.append(' '));
    return node.textContent.replace(/\s+/g, ' ').trim();
  }
  // The controls share the composer's bottom row, so idle notices fade instead of holding space.
  const FADE = new Set(['Ready', 'Voice stopped', 'Read aloud off', 'Voice paused', 'Recording cancelled']);
  function status(s, text) {
    clearTimeout(s.statusTimer);
    s.status.textContent = text === 'Ready' ? '' : text;
    if (FADE.has(text)) s.statusTimer = setTimeout(() => { s.status.textContent = ''; }, 4000);
  }
  function paint(s) {
    s.autoBtn.setAttribute('aria-pressed', String(s.auto));
    s.loopBtn.setAttribute('aria-pressed', String(s.loop));
    s.mic.setAttribute('aria-pressed', String(s.recording));
    s.mic.setAttribute('aria-label', s.recording ? 'Send recording' : 'Dictate and send');
    s.mic.disabled = s.busy;
    s.cancel.hidden = !(s.recording || s.busy || s.loop || (speech && speech.owner === s));
    // "Read reply" under each answer only while this chat's voice is on (clutter otherwise).
    s.pane.classList.toggle('voice-on', s.auto || s.loop);
  }
  function silence() {
    speechEpoch++;
    clearTimeout(speech?.timer);
    const prev = speech?.owner;
    speech = null;
    if (canSpeak) synth.cancel();
    if (player) { player.onended = player.onerror = null; player.pause(); }
    if (prev) { if (/^Reading/.test(prev.status?.textContent)) status(prev, 'Ready'); paint(prev); }   // user test Q2-3
  }
  // Only the Stop button passes `drop`: clips still transcribing go too. Any other stop ends the recording and
  // lets them land (his dictations were "getting cancelled and not transcribing").
  function stop(s, text = 'Voice stopped', drop = false) {
    s.loop = false; s.auto = false; s.recording = false; s.busy = false; s.pending = '';
    if (owner === s) { WBptt.release(drop); silence(); }
    status(s, text); paint(s);
  }
  function choose(s) {
    if (owner && owner !== s) { stop(owner); owner.auto = false; paint(owner); }
    owner = s;
  }
  function speak(s, text, done = () => {}) {
    silence();
    if (!canRead) { stop(s, 'Read aloud unavailable in this browser'); return; }
    if (!visible(s)) { stop(s); return; }
    WBptt.cancel();
    s.recording = false;
    const words = plain(text);
    if (!words) { done(); return; }
    if (kokoroUp()) {
      // Played once inside the tap that started reading, so later plays are allowed on phones too.
      player.src = SILENT; player.play().catch(() => {});
      speakKokoro(s, words, done);
    } else speakBrowser(s, words, done);
  }
  /* Sentences packed to ~300 characters, the first kept short (~95 chars, splitting a long unpunctuated first
     sentence on a clause/comma/space) so speech starts in under half a second. Each chunk is made while the one
     before it plays. Pocket mode (static/pocket.js) packs its replies the same way. */
  function pack(words) {
    const chunks = [];
    for (const p of words.match(/[^.!?;:]+[.!?;:]*\s*|\S+\s*/g) || [words]) {
      if (!chunks.length && p.length > 110) {
        let rest = p;
        const cut = rest.slice(0, 95);
        const comma = cut.lastIndexOf(', '), sp = cut.lastIndexOf(' ');
        const at = comma >= 35 ? comma + 2 : (sp >= 35 ? sp + 1 : 95);
        chunks.push(rest.slice(0, at));
        rest = rest.slice(at);
        if (rest.trim()) chunks.push(rest);
        continue;
      }
      const last = chunks.length - 1, cap = last === 0 ? 95 : 300;
      if (last >= 0 && (chunks[last] + p).length <= cap) chunks[last] += p; else chunks.push(p);
    }
    return chunks;
  }
  function speakKokoro(s, words, done) {
    const chunks = pack(words);
    const token = speechEpoch;
    speech = {owner: s, utterance: null, timer: null};
    status(s, 'Reading'); paint(s);
    const make = t => WB.post('/api/tts/speak', {text: t.trim()}).catch(() => null);
    let cur = chunks.shift(), next = make(cur);
    async function play() {
      const r = await next;
      if (token !== speechEpoch) return;
      if (!visible(s)) { silence(); return; }
      if (!r || !r.wav) {                  // service down: the browser's voice reads the rest
        kokoroDownAt = Date.now();
        speech = null;
        if (canSpeak) speakBrowser(s, [cur, ...chunks].join(' '), done);
        else stop(s, 'Voice unavailable: ' + ((r && r.error) || 'no response'));
        return;
      }
      const after = chunks.length ? chunks.shift() : null;
      next = after ? make(after) : null;
      player.onended = () => {
        if (token !== speechEpoch) return;
        if (after) { cur = after; play(); } else { player.onended = player.onerror = null; speech = null; status(s, 'Ready'); paint(s); done(); }
      };
      player.onerror = () => { if (token === speechEpoch) stop(s, 'Audio failed. Tap Read gist to retry.'); };
      player.src = 'data:audio/wav;base64,' + r.wav;
      try { await player.play(); } catch (_) { if (token === speechEpoch) stop(s, 'Audio blocked. Tap Read gist to retry.'); }
    }
    play();
  }
  function speakBrowser(s, words, done) {
    if (!canSpeak) { stop(s, 'Read aloud unavailable in this browser'); return; }
    // Small utterances avoid long-text stalls and allow immediate cancellation.
    const chunks = words.match(/.{1,220}(?:\s|$)|\S{1,220}/g) || [words];
    const token = speechEpoch;
    speech = {owner: s, utterance: null, timer: null};
    status(s, 'Reading'); paint(s);
    function next() {
      if (token !== speechEpoch) return;
      if (!visible(s)) { silence(); return; }
      if (!chunks.length) {
        speech = null; status(s, 'Ready'); paint(s); done(); return;
      }
      const u = new SpeechSynthesisUtterance(chunks.shift().trim());
      const voices = synth.getVoices();
      u.voice = voices.find(v => v.localService && v.lang.startsWith('en')) ||
        voices.find(v => v.localService) || null;
      u.lang = u.voice?.lang || document.documentElement.lang || 'en';
      speech.utterance = u;              // retain until onend (including on iOS)
      const failed = () => { if (token === speechEpoch) stop(s, 'Audio blocked. Tap Read gist to retry.'); };
      speech.timer = setTimeout(failed, 15000);
      u.onstart = () => {
        if (token !== speechEpoch) return;
        clearTimeout(speech.timer); speech.timer = setTimeout(failed, 60000);
      };
      u.onend = () => {
        if (token !== speechEpoch) return;
        clearTimeout(speech.timer); next();
      };
      u.onerror = failed;
      try { synth.speak(u); } catch (_) { failed(); }
    }
    next();
  }
  async function listen(s, handsFree = false) {
    if (!visible(s) || WBptt.busy) return;
    choose(s); silence();
    await WBptt.start({handsFree, pane: s.pane});
  }
  /* Read aloud and hands-free: buttons in the phone's composer (its ＋ sheet presses them), rows in the desktop
     agent's "/" menu (Voice section) through WBvoice.ui. "read aloud should be somewhere in the
     model/settings pane in agent panes". Read aloud is remembered; hands-free opens the mic, so it starts off. */
  const PREF = 'wb.agent.readAloud';
  const wantAuto = () => { try { return localStorage.getItem(PREF) === '1'; } catch (_) { return false; } };
  function toggleAuto(s) {
    choose(s); s.auto = !s.auto; s.enabledAt = Date.now() / 1000; s.pending = '';
    try { localStorage.setItem(PREF, s.auto ? '1' : '0'); } catch (_) {}
    if (s.auto && kokoroUp()) WB.post('/api/tts/warm', {}).catch(() => {});
    if (s.auto) speak(s, 'Voice on'); else stop(s, 'Read aloud off');
    paint(s);
  }
  function toggleLoop(s) {
    choose(s);
    if (s.loop) { stop(s); return; }
    s.loop = true; s.auto = true; s.enabledAt = Date.now() / 1000;
    // No spoken prompt (The owner, 2026-10-04): straight to listening. Phones only allow playback that a tap started,
    // so the tap plays silence on both voices to unlock the replies that come later.
    if (player) { player.src = SILENT; player.play().catch(() => {}); }
    if (canSpeak) { const u = new SpeechSynthesisUtterance(' '); u.volume = 0; try { synth.speak(u); } catch (_) {} }
    listen(s, true);
    paint(s);
  }
  function attach(pane) {
    if (states.has(pane)) return;
    const button = (name, label, fn) => WB.el('button', {class: 'voice-' + name,
      type: 'button', title: label, 'aria-label': label, onclick: fn, html: icon(name)});
    const s = {pane, auto: false, loop: false, recording: false, busy: false,
      pending: '', seen: new Set(), enabledAt: 0};
    states.set(pane, s);
    if (matchMedia('(pointer:fine)').matches && wantAuto()) {
      s.auto = true; s.enabledAt = Date.now() / 1000;
      if (kokoroUp()) WB.post('/api/tts/warm', {}).catch(() => {});
    }
    const onPhone = () => document.documentElement.classList.contains('phone-shell');
    s.mic = button('mic', 'Hold to dictate', () => {
      if (onPhone()) return;
      if (s.recording) WBptt.stop(); else listen(s);
    });
    // Phone: true push-to-talk tracked on window (iOS WebKit drops element pointer capture when finger drags off),
    // with a large floating X cancel target over the chat pane so dragging up/left cancels without swiping the chat.
    let heldAt = 0, hold = false, suppressClick = false, pid = null, x0 = 0, y0 = 0, inCancel = false;
    const xOrb = WB.el('div', {class: 'phone-ptt-cancel', hidden: true, 'aria-hidden': 'true'},
      WB.el('span', {class: 'phone-ptt-x'}, '✕'),
      WB.el('span', {class: 'phone-ptt-xlbl'}, 'Slide here to cancel'));
    pane.append(xOrb);
    const setCancelHot = hot => {
      if (hot === inCancel) return;
      inCancel = hot;
      xOrb.classList.toggle('hot', hot);
      s.mic.classList.toggle('ptt-cancel-hot', hot);
      const lbl = xOrb.querySelector('.phone-ptt-xlbl');
      if (lbl) lbl.textContent = hot ? 'Release to cancel' : 'Slide here to cancel';
      if (hot && navigator.vibrate) try { navigator.vibrate(14); } catch (_) {}
    };
    const trackPt = (cx, cy) => {
      if (!hold || !onPhone()) return;
      const r = xOrb.getBoundingClientRect();
      const hitOrb = r.width > 0 && cx >= r.left - 36 && cx <= r.right + 36 && cy >= r.top - 36 && cy <= r.bottom + 36;
      setCancelHot(hitOrb || (x0 - cx > 90) || (y0 - cy > 70));
    };
    const onWinMove = e => {
      if (!hold) return;
      if (e.touches) {
        if (onPhone()) e.preventDefault();
        const t = e.touches[0]; if (t) trackPt(t.clientX, t.clientY);
        return;
      }
      if (pid != null && e.pointerId !== pid) return;
      trackPt(e.clientX, e.clientY);
    };
    const winEvs = () => [['pointermove', onWinMove, true], ['pointerup', onWinUp, true], ['pointercancel', onWinCancel, true],
      ['touchmove', onWinMove, {capture: true, passive: false}], ['touchend', onWinUp, true], ['touchcancel', onWinCancel, true]];
    const detachWin = () => winEvs().forEach(a => window.removeEventListener(...a));
    const endHold = cancelled => {
      if (!hold) return;
      const wasCancel = inCancel;
      hold = false; pid = null;
      detachWin();
      s.mic.classList.remove('ptt-held', 'ptt-cancel-hot');
      xOrb.hidden = true; xOrb.classList.remove('hot'); inCancel = false;
      const dur = performance.now() - heldAt;
      if (onPhone()) {
        if (wasCancel) { WBptt.cancel(false, 'slide-x'); WB.toast('Cancelled', 1200); }
        else if (!cancelled || dur > 400) WBptt.stop();
        else WBptt.cancel(false, 'touch-cancel');
      } else if (cancelled) {
        stop(s, 'Recording cancelled');
      } else if (dur > 350) {
        WBptt.stop();
      }
    };
    const onWinUp = e => {
      if (!hold) return;
      if (e.type === 'pointerup' && pid != null && e.pointerId !== pid) return;
      if (e.type === 'touchend' && e.touches && e.touches.length > 0) return;
      endHold(false);
    };
    const onWinCancel = e => {
      if (!hold) return;
      if (e.type === 'pointercancel' && pid != null && e.pointerId !== pid) return;
      endHold(true);
    };
    const beginHold = (e, cx, cy, pointerId) => {
      if (s.busy || hold) return;
      if (onPhone()) e.preventDefault();
      if (s.recording) { WBptt.stop(); return; }
      heldAt = performance.now(); hold = true; suppressClick = true; pid = pointerId;
      x0 = cx; y0 = cy; inCancel = false;
      s.mic.classList.add('ptt-held');
      if (onPhone()) {
        xOrb.hidden = false; xOrb.classList.remove('hot');
        const lbl = xOrb.querySelector('.phone-ptt-xlbl');
        if (lbl) lbl.textContent = 'Slide here to cancel';
      }
      winEvs().forEach(a => window.addEventListener(...a));
      listen(s);
    };
    s.cleanup = () => { clearTimeout(s.statusTimer); if (hold) endHold(true); };
    s.mic.addEventListener('contextmenu', e => e.preventDefault());
    s.mic.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      beginHold(e, e.clientX, e.clientY, e.pointerId);
    });
    s.mic.addEventListener('touchstart', e => {
      if (!onPhone() || hold) return;
      const t = e.touches[0]; if (t) beginHold(e, t.clientX, t.clientY, null);
    }, {passive: false});
    s.mic.addEventListener('click', e => {
      if (suppressClick) { suppressClick = false; e.stopImmediatePropagation(); e.preventDefault(); }
    }, true);
    s.autoBtn = button('sound', 'Read new replies aloud', () => toggleAuto(s));
    s.loopBtn = button('loop', 'Hands-free conversation', () => toggleLoop(s));
    s.autoBtn.disabled = s.loopBtn.disabled = !canRead;
    s.cancel = button('stop', 'Stop voice', () => stop(s, 'Voice stopped', true));
    s.status = WB.el('span', {class: 'voice-status', role: 'status', 'aria-live': 'polite'}, '');
    s.mic.title = 'Dictate and send: tap to start and stop, or hold and release';
    // Desktop has push-to-talk (the red dot), so no mic button there (The owner, 2026-10-04); phones keep it.
    const fine = matchMedia('(pointer:fine)').matches;
    // Phones get walk mode beside hands-free (static/walk.js): speech to speech with the Workbench, screen black or on.
    const pocket = !fine && window.WBwalk ? [button('pocket', 'Walk mode', () => WBwalk.open())] : [];
    // Desktop keeps only the status and Stop here; the two switches are rows in the "/" menu (WBvoice.ui).
    const bar = WB.el('div', {class: 'voice-bar'}, ...(fine ? [] : [s.mic, s.autoBtn, s.loopBtn]), ...pocket,
      s.status, s.cancel);
    // Desktop: in the composer's bottom row, not a row of its own (The owner: the box got too tall).
    // Phone keeps its own row: four 44 px targets plus a status line don't fit beside the pills.
    const spacer = fine && pane.querySelector('.agent-foot > .grow');
    if (spacer) spacer.before(bar); else pane.querySelector('textarea')?.after(bar);
    paint(s);
    sizes.observe(pane);
  }
  function reply(pane, node, text) {
    const summary = gist(text);
    const read = full => {
      const s = states.get(pane);
      if (!s) return;
      // Read-aloud stays on: these buttons show only while it is, so "Read full reply" must outlive "Read gist".
      const auto = s.auto;
      choose(s); stop(s); s.auto = auto; speak(s, full ? text : summary);
    };
    const bar = WB.el('div', {class: 'voice-reply'}, WB.el('button', {
      type: 'button', disabled: !canRead, onclick: () => read(false)},
      summary === text ? 'Read reply' : 'Read gist'));
    if (summary !== text) bar.append(WB.el('button', {
      type: 'button', disabled: !canRead, onclick: () => read(true)}, 'Read full reply'));
    node.append(bar);
  }
  function event(pane, ev, auto = false) {
    const s = states.get(pane);
    if (!s || ev.parent) return;
    const key = [ev.i, ev.kind, ev.t].join(':');
    if (s.seen.has(key)) return;
    s.seen.add(key);
    if (s.seen.size > 1000) s.seen.delete(s.seen.values().next().value);
    // the note push to talk leaves is over once the turn ends, read-aloud on or off (user test E-1: it stayed for good)
    if (['result', 'error', 'stopped'].includes(ev.kind) && s.status?.textContent === 'Waiting for reply') status(s, 'Ready');
    if (!s.auto || !visible(s) || (ev.t && ev.t < s.enabledAt)) return;
    if (ev.kind === 'user') {
      s.pending = ''; s.autoTurn = !!auto;
      if (s.auto && typeof kokoroUp === 'function' && kokoroUp() && typeof WB !== 'undefined') WB.post('/api/tts/warm', {}).catch(() => {});
    }
    if (ev.kind === 'text') s.pending = ev.text || '';
    if (ev.kind === 'error' || ev.kind === 'stopped') stop(s, 'Turn stopped');
    if (ev.kind !== 'result') return;
    const text = s.pending; s.pending = '';
    // A hidden quiet wake (transcript.js _wakeLoud): nothing to say, and the mic stays as it was (bughunt Q2-77).
    if (s.autoTurn && !ev.is_error && (/^\s*\[quiet\]\s*$/i.test(text) || !/(?:^|[^\w@])@user\b|\bQUESTION FOR USER\s*:/i.test(text.replace(/^ {0,3}(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^ {0,3}\1[^\n]*$|$)|`[^`\n]*`/gm, '')))) return;
    if (!text) { if (s.loop) stop(s, 'No reply to read. Tap mic to continue.'); return; }
    speak(s, gist(text), () => { if (s.loop) listen(s, true); });
  }
  window.addEventListener('wb:ptt', e => {
    const {pane, state, text} = e.detail, s = states.get(pane);
    if (!s) return;
    if (state === 'starting') {
      // Mouse/keyboard PTT bypasses listen(). Adopt its pane without calling
      // release(): the recording was just created by ptt.js.
      if (owner && owner !== s) {
        owner.loop = false; owner.auto = false; owner.pending = '';
        status(owner, 'Voice paused'); paint(owner);
      }
      owner = s; silence();
    }
    s.recording = state === 'recording' || state === 'starting';
    s.busy = state === 'transcribing';
    if (state === 'error') s.loop = false;
    status(s, state === 'sent' ? 'Waiting for reply' : text || 'Ready'); paint(s);
  });
  // Pocket mode owns speech while it is on and keeps going with the page hidden (static/pocket.js).
  const pocketOn = () => !!window.WBpocket?.state.on;
  /* Leaving the page or the pane stops read-aloud and hands-free. Push-to-talk keeps to its own button and its
     clips in flight still land (WBptt.pause). This used to stop() with the Stop button's drop, so any alt-tab
     after a mouse dictation threw away the clip still transcribing. */
  function pause(why = 'voice') {
    if (!owner || pocketOn()) return;
    const s = owner, on = s.auto || s.loop || speech?.owner === s;
    s.loop = false; s.auto = false; s.pending = '';
    WBptt.pause(why); silence();
    if (on) status(s, 'Voice paused');
    paint(s);
  }
  function pauseIfHidden() { if (owner && !pocketOn() && !visible(owner)) pause('pane-hidden'); }
  window.addEventListener('pagehide', () => pause('pagehide'));
  window.addEventListener('blur', () => pause('blur'));
  document.addEventListener('visibilitychange', () => { if (document.hidden) pause('hidden'); });
  // A stacked pane can be hidden without unmounting it.
  const observer = new MutationObserver(pauseIfHidden);
  const mainEl = document.getElementById('main');
  if (mainEl) observer.observe(mainEl, {subtree: true, attributes: true, attributeFilter: ['class']});
  // Responsive CSS can hide the owner without changing any classes. Observe
  // actual pane sizes so both width and pointer media queries are covered.
  const sizes = new ResizeObserver(pauseIfHidden);
  window.WBvoice = {attach, reply, event, pause, pack, plain,
  // the menu's view of a pane's voice: the two switches and whether they can work here
  ui(pane) {
    const s = states.get(pane);
    return s && {auto: s.auto, loop: s.loop, can: canRead, toggleAuto: () => toggleAuto(s), toggleLoop: () => toggleLoop(s)};
  }, failed(pane, message) {
    const s = states.get(pane);
    if (s && owner === s) stop(s, 'Message not sent: ' + message);
  }, detach(pane) {
    // a pane unmounted before its first paint has no wrap yet (seen on a slow host)
    if (pane instanceof Element) sizes.unobserve(pane);
    // and stops being the owner: pauseIfHidden would find it gone on every class change in #main and silence() the next chat's reading
    const s = states.get(pane); if (s) { stop(s); if (s.cleanup) s.cleanup(); states.delete(pane); if (owner === s) owner = null; }
  }};
})();
