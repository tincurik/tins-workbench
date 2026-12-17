/* The call recorder in the top bar ("make it a button next to cpu left of cpu on the top header" and "so i can see the text
   thats getting transcripted so i can test"). The recording is tools/callrec.py, a user service that records every Google Meet call by
   itself; this is its switch and a window on what it hears. Server side: panes/callrec.py.

   The button sits directly left of the CPU chip: a mic when it waits for a call, a red dot and the call's minutes while it records,
   a struck mic when switched off, a warning when the service is not running. A click opens the panel: the switch, the language the
   transcript is read in, and the live transcript, one line per thing said, tagged the owner or the guest, a few seconds behind.

   Record everything (18-11): a second switch records the room mic and the PC's audio until it is switched off, call or not (a talk in the room, a
   phone call held beside the PC). The phone's own recorder (tools/callrec_phone, an Android app that records with the screen off and the app closed)
   reports here too: its REC shows in the button and the panel, and "Record on this phone" starts it from the phone's browser. The list under the
   transcript is the kept recordings with date and length; a tap reads that recording's transcript. On the phone the panel is a sheet
   (WBcallrec.sheetBody(), phone.js More > This phone > Record).

   The switch lives on the server (control.json: the service reads it every 3 s), so it survives reloads and restarts. The panel's
   open state is kept in localStorage wb.callrec.open. Nothing here touches a microphone: it reads /api/callrec/state. */
(function () {
  const IDLE_MS = 5000, LIVE_MS = 1500, OPEN_KEY = 'wb.callrec.open';
  const H = {'Content-Type': 'application/json', 'X-Workbench': '1'};
  const svg = inner => `<svg class="hb-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;
  const MIC = '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v4"/>';
  const MIC_OFF = MIC + '<path d="M3 3l18 18"/>';
  const WARN = '<path d="M12 3 2 20h20L12 3Z"/><path d="M12 10v4"/><path d="M12 17.5v.01"/>';
  const LANGS = [['auto', 'Auto (hr + en)'], ['hr', 'Hrvatski'], ['en', 'English']];
  const S = {view: null, viewLines: [], st: null, said: null, lines: [], stamp: undefined, open: false, timer: null, tick: null, hooks: null, btn: null, pop: null, recAt: 0, stick: true, gen: 0, writes: 0};

  const mmss = s => { s = Math.max(0, Math.floor(Number(s) || 0)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(s % 60).padStart(2, '0'); };

  /* the button's state: off (switched off), down (the service is not running), rec (recording now), armed (waiting for a call) */
  const stateOf = st => !st ? 'armed' : !st.enabled ? 'off' : !st.daemon ? 'down' : st.recording ? 'rec' : 'armed';
  const secsNow = () => S.st && S.st.recording ? Math.round((Date.now() - S.recAt) / 1000) : 0;
  const tag = st => !st || !st.recording ? 'REC' : st.source === 'phone' ? 'REC phone' : st.mode === 'all' ? 'REC all' : 'REC';
  const say = st => {
    const k = stateOf(st);
    return k === 'off' ? 'Call recording is off: nothing is recorded, even in a call.'
      : k === 'down' ? 'The call recorder service is not running (fleet-callrec.service).'
      : k === 'rec' ? (st.source === 'phone' ? 'Recording on the phone: ' + mmss(secsNow()) + '.'
        : st.mode === 'all' ? 'Recording everything (the room and the PC audio): ' + mmss(secsNow()) + '. Switch it off in the panel.'
        : 'Recording this call: ' + mmss(secsNow()) + '. Both sides, on the server only.')
      : st && st.force ? 'Record everything is on: starting.'
      : 'Waiting for a Google Meet call. It starts and stops by itself.';
  };
  const ANDROID = /Android/i.test(navigator.userAgent);
  const datef = t => { if (!Number.isFinite(t)) return ''; const d = new Date(t * 1000), p = n => String(n).padStart(2, '0'); return p(d.getDate()) + '-' + p(d.getMonth() + 1) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()); };
  const SRC = {pc: 'PC', phone: 'Phone'};

  function paintBtn() {
    const b = S.btn;
    if (!b) return;
    const k = stateOf(S.st);
    b.dataset.state = k;
    const ic = k === 'rec' ? '<span class="hb-recdot" aria-hidden="true"></span>' : svg(k === 'off' ? MIC_OFF : k === 'down' ? WARN : MIC);
    const word = k === 'rec' ? mmss(secsNow()) : k === 'off' ? 'off' : k === 'down' ? 'down' : 'calls';
    const sig = k + '|' + word + '|' + tag(S.st);
    if (b.dataset.sig !== sig) { b.dataset.sig = sig; b.innerHTML = ic + `<span class="n">${k === 'rec' ? tag(S.st) : 'Calls'}</span><b>${k === 'rec' ? word : k === 'armed' ? '' : word}</b>`; }
    b.title = say(S.st) + ' Click for the transcript and the switch.';
    b.setAttribute('aria-expanded', S.open ? 'true' : 'false');
  }

  /* ---- the panel ---- */
  function lineEl(x) {
    const el = S.hooks.el;
    return el('div', {class: 'crp-l', 'data-who': x.who}, el('span', {class: 't'}, mmss(x.t)), el('b', {}, x.who), el('span', {class: 'x'}, x.text));
  }
  function paintPop() {
    const p = S.pop;
    if (!p) return;
    const st = S.st || {}, k = stateOf(S.st), q = sel => p.querySelector(sel), ph = st.phone || {};
    q('.crp-sw').setAttribute('aria-checked', st.enabled === false ? 'false' : 'true');
    q('.crp-sw').dataset.on = st.enabled === false ? '0' : '1';
    q('.crp-t b').textContent = k === 'rec' ? 'Recording · ' + mmss(secsNow()) : k === 'off' ? 'Switched off' : k === 'down' ? 'Service not running' : 'Waiting for a call';
    q('.crp-t span').textContent = k === 'rec' ? (st.source === 'phone' ? 'The phone is recording and sending; a few seconds of transcript behind.' : st.mode === 'all' ? 'The room and the PC audio to disk, a few seconds of transcript behind.' : 'Both sides to disk, a few seconds of transcript behind.')
      : k === 'off' ? 'Nothing is recorded, even in a Meet call.'
      : k === 'down' ? 'fleet-callrec.service is not active on the server.' : 'A Google Meet call starts it and its end stops it; short pauses do not split a call.';
    q('.crp-all').setAttribute('aria-checked', st.force ? 'true' : 'false');
    q('.crp-all').dataset.on = st.force ? '1' : '0';
    q('.crp-all').disabled = st.enabled === false;
    const sel = q('.crp-lang select');
    if (st.lang && sel.value !== st.lang) sel.value = st.lang;
    q('.crp-disk').textContent = Number.isFinite(st.disk_gb) && st.cap_gb != null ? st.disk_gb.toFixed(1) + ' of ' + st.cap_gb + ' GB used, oldest first' : '';
    q('.crp-dot').dataset.state = k;
    // the phone's line and its button
    const pl = q('.crp-phone-t');
    pl.textContent = !ph.seen ? 'Phone app: not installed yet.' + (ph.apk && ANDROID ? ' Tap Install, then open the downloaded file.' : '')
      : ph.recording ? 'Phone: recording ' + mmss(ph.secs) + (ph.bat >= 0 && ph.bat != null ? ' · battery ' + ph.bat + '%' : '') + (ph.queued ? ' · ' + ph.queued + ' waiting to send' : '')
      : ph.last_ago == null ? 'Phone app: connected.'
      : 'Phone app: last heard ' + (ph.last_ago < 90 ? ph.last_ago + ' s' : ph.last_ago < 5400 ? Math.round(ph.last_ago / 60) + ' min' : Math.round(ph.last_ago / 3600) + ' h') + ' ago.';
    const pb = q('.crp-phone-go');
    const install = ANDROID && !ph.seen && ph.apk;            // the app has never talked to us: one tap fetches it, Android asks to install
    pb.hidden = !(ANDROID && (ph.seen || ph.apk));
    pb.textContent = install ? 'Install the phone app' : ph.recording ? 'Stop on this phone' : 'Record on this phone';
    pb.href = install ? '/api/callrec/phone/app.apk' : 'intent://rec/' + (ph.recording ? 'stop' : 'start') + '#Intent;scheme=workbenchrec;package=io.workbench.callrec;end';
    if (install) pb.setAttribute('download', 'callrec.apk'); else pb.removeAttribute('download');
    // the transcript: the live one, or a kept recording the list opened
    const lines = S.view ? S.viewLines : S.lines;
    const log = q('.crp-log');
    const sig = (S.view || 'live') + ':' + (S.view ? '' : S.stamp);
    if (log.dataset.sig !== sig) { log.dataset.sig = sig; log.replaceChildren(); }
    if (log.querySelectorAll('.crp-l').length > lines.length) log.replaceChildren();
    const mine = log.querySelectorAll('.crp-l').length;
    q('.crp-empty').hidden = lines.length > 0;
    q('.crp-back').hidden = !S.view;
    lines.slice(mine).forEach(x => log.append(lineEl(x)));
    if (S.stick && !S.view) log.scrollTop = log.scrollHeight;
    // the kept recordings
    const rl = q('.crp-recs'), recs = st.recs || [];
    const rsig = recs.map(r => r.stamp + r.secs + r.lines).join(',') + '|' + S.view;
    if (rl.dataset.sig !== rsig) {
      rl.dataset.sig = rsig;
      rl.replaceChildren(...recs.slice(0, 8).map(r => S.hooks.el('button', {type: 'button', class: 'crp-r' + (S.view === r.stamp ? ' on' : ''), title: 'Read this transcript',
        onclick: () => viewRec(r.stamp)}, S.hooks.el('span', {class: 'd'}, datef(r.at)), S.hooks.el('span', {class: 's'}, SRC[r.source] || r.source),
        S.hooks.el('span', {class: 'l'}, mmss(r.secs)), S.hooks.el('span', {class: 'n'}, r.lines ? r.lines + ' lines' : 'no text'))));
    }
    q('.crp-rhead').hidden = !recs.length;
  }
  async function viewRec(stamp) {
    S.view = stamp;
    S.viewLines = [];
    paintPop();
    try {
      const d = await S.hooks.get('/api/callrec/transcript', {stamp});
      if (S.view === stamp && d && d.lines) { S.viewLines = d.lines; paintPop(); }
    } catch (_) {}
  }
  function placePop() {
    if (!S.pop || !S.btn || !S.hooks?.header) return;
    const p = S.pop, r = S.btn.getBoundingClientRect(), bar = S.hooks.header.getBoundingClientRect();
    p.style.top = bar.bottom + 4 + 'px';
    p.style.left = Math.max(8, Math.min(r.right - p.offsetWidth, innerWidth - p.offsetWidth - 8)) + 'px';
  }
  /* S.writes moves when a switch is sent and when its answer is in: a poll out across either answers with the state from
     before the click, and drawing it flipped the switch back until the next poll (poll drops it).
     `now` is what the click shows at once; one that did not take goes back to the server's last word and says so. */
  async function post(path, body, now) {
    S.writes++;
    if (S.st) S.st = {...S.st, ...now};
    paintBtn(); paintPop();
    try {
      const r = await fetch(path, {method: 'POST', headers: H, body: JSON.stringify(body)});
      const d = await r.json();
      if (!d || d.error) throw new Error((d && d.error) || 'no answer');
      apply(d);
    } catch (e) {
      S.st = S.said;
      paintBtn(); paintPop();
      WB.toast('Call recording not changed: ' + (e.message || e));
    }
    S.writes++;
  }
  function buildPanel() {
    const el = S.hooks.el;
    const sw = el('button', {class: 'crp-sw', type: 'button', role: 'switch', 'aria-label': 'Record Meet calls', title: 'Call recording on or off',
      onclick: () => { const on = !(S.st && S.st.enabled !== false); post('/api/callrec/toggle', {on}, {enabled: on}); }}, el('i'));
    const all = el('button', {class: 'crp-sw crp-all', type: 'button', role: 'switch', 'aria-label': 'Record everything', title: 'Record the room and the PC audio until switched off',
      onclick: () => { const on = !(S.st && S.st.force); post('/api/callrec/force', {on}, {force: on}); }}, el('i'));
    const lang = el('select', {'aria-label': 'Transcript language', onchange: e => post('/api/callrec/lang', {lang: e.target.value}, {lang: e.target.value})},
      ...LANGS.map(([v, w]) => el('option', {value: v}, w)));
    const log = el('div', {class: 'crp-log', onscroll: e => { const t = e.target; S.stick = t.scrollHeight - t.scrollTop - t.clientHeight < 24; }});
    return el('div', {class: 'crp', role: 'dialog', 'aria-label': 'Call recording'},
      el('div', {class: 'crp-top'}, el('span', {class: 'crp-dot'}), el('div', {class: 'crp-t'}, el('b'), el('span')), sw),
      el('div', {class: 'crp-top crp-row'}, el('div', {class: 'crp-t'}, el('b', {}, 'Record everything'),
        el('span', {}, 'The room mic and the PC audio, until you switch it off. Catches a talk in the room or a phone call on speaker.')), all),
      el('div', {class: 'crp-top crp-row crp-phone'}, el('div', {class: 'crp-t'}, el('b', {}, 'Phone'), el('span', {class: 'crp-phone-t'})),
        el('a', {class: 'crp-phone-go', hidden: true, href: '#'}, 'Record on this phone')),
      el('div', {class: 'crp-meta'}, el('label', {class: 'crp-lang'}, 'Transcript ', lang), el('span', {class: 'crp-disk'})),
      el('button', {class: 'crp-back', type: 'button', hidden: true, onclick: () => { S.view = null; paintPop(); }}, '← back to live'),
      log, el('p', {class: 'crp-empty'}, 'Nothing yet. While something is recorded, each thing said shows here a few seconds after.'),
      el('p', {class: 'crp-rhead', hidden: true}, 'Recordings'), el('div', {class: 'crp-recs'}),
      el('p', {class: 'crp-note'}, 'Audio and text stay on the server, this account only.'));
  }
  function openPop() {
    if (S.pop) return;
    const pop = S.pop = buildPanel();
    document.body.append(pop);
    S.open = true;
    S.stick = true;
    try { localStorage.setItem(OPEN_KEY, '1'); } catch (_) {}
    S.outside = e => { if (!pop.contains(e.target) && !e.target?.closest?.('#wbRec')) closePop(); };
    S.key = e => { if (e.key === 'Escape') closePop(); };
    document.addEventListener('pointerdown', S.outside, true);
    document.addEventListener('keydown', S.key);
    window.addEventListener('resize', S.resize = placePop);
    placePop();
    paintPop();
    paintBtn();
    poll();
  }
  /* the phone's sheet: the same panel, not floating; the page closes it with the sheet, the next poll lets go of it */
  function sheetBody() {
    if (!S.hooks && window.WB) S.hooks = {el: WB.el, get: WB.get, header: document.querySelector('header')};
    if (S.pop && !S.pop.isConnected) S.pop = null;
    if (S.pop) closePop();
    const pop = S.pop = buildPanel();
    pop.classList.add('crp-in');
    S.open = true; S.stick = true;
    paintPop(); poll();
    return pop;
  }
  function closePop() {
    if (!S.pop) return;
    S.pop.remove(); S.pop = null; S.open = false;
    try { localStorage.setItem(OPEN_KEY, '0'); } catch (_) {}
    document.removeEventListener('pointerdown', S.outside, true);
    document.removeEventListener('keydown', S.key);
    window.removeEventListener('resize', S.resize);
    paintBtn();
  }

  /* ---- the numbers ---- */
  function apply(d) {
    S.st = S.said = d;
    if (d.recording) S.recAt = Date.now() - (d.secs || 0) * 1000;
    paintBtn();
    paintPop();
    if (S.pop && !S.pop.classList.contains('crp-in')) placePop();
  }
  /* A poll started while another is in flight (the saved open panel at mount, the phone's sheet, the screen coming back) takes
     over: the older one's answer is dropped and it arms no timer. Both read the same `since`, so both used to append the same
     lines, and each armed its own timer: one more poll chain for good. */
  async function poll() {
    clearTimeout(S.timer);
    if (window.WB && WB.hasRoute?.('/api/callrec/state') === false) return;      // no panes/callrec.py in this build
    const gen = ++S.gen;
    if (!document.hidden) {
      try {
        const since = S.stamp === undefined ? 0 : S.lines.length, writes = S.writes;
        let d = await S.hooks.get('/api/callrec/state', {since});
        if (gen !== S.gen) return;
        const top = d && !d.error && (d.stamp !== S.stamp || d.n < S.lines.length);      // another call, or the server forgot: read it from the top
        if (top && since) d = await S.hooks.get('/api/callrec/state', {since: 0});
        if (gen !== S.gen) return;
        if (d && !d.error && writes === S.writes) {                     // a failed re-read keeps what is drawn; the next poll asks again
          if (top) { S.stamp = d.stamp; S.lines = []; }
          S.lines.push(...(d.lines || []));
          apply(d);
        }
      } catch (_) {}
    }
    // a closed phone sheet is let go here, after the answer: sheetBody() polls before phone.js has put its panel on the page,
    // and letting go of it then left the Record sheet unpainted (its switches and the live transcript never moved)
    if (S.pop && !S.pop.isConnected) { S.pop = null; S.open = false; }
    if (S.open || (S.st && S.st.recording)) S.timer = setTimeout(poll, LIVE_MS);
    else if (!window.WBpulse) S.timer = setTimeout(poll, IDLE_MS);
  }

  function mount(hooks) {
    if (S.btn) return S.btn;
    S.hooks = hooks;
    S.btn = hooks.el('button', {class: 'hb-rec', id: 'wbRec', type: 'button', 'data-state': 'armed', 'aria-haspopup': 'dialog', onclick: () => S.pop ? closePop() : openPop()});
    hooks.header.append(S.btn);
    paintBtn();
    poll();
    if (window.WBpulse) {
      window.WBpulse.on('calls_rev', poll);
      window.WBpulse.on('calls_state', poll);
    }
    S.tick = setInterval(() => { if (!document.hidden && S.st && S.st.recording) { paintBtn(); if (S.pop) paintPop(); } }, 1000);   // the minutes run between polls
    document.addEventListener('visibilitychange', () => { if (!document.hidden && (S.open || (S.st && S.st.recording))) poll(); });
    let was = null;
    try { was = localStorage.getItem(OPEN_KEY); } catch (_) {}
    if (was === '1') openPop();
    return S.btn;
  }
  window.WBcallrec = {mount, sheetBody, stateOf, state: () => S.st, lines: () => S.lines};
})();
