/* GPU queue quiet hours ("turn the clock on and off with a button easily"; server
   panes/gpuq.py, CLI tools/gpuq/gpuq.py). They live on this machine's card in Ops > Machines, on the phone and on the
   desktop, with words on them; never in a header ("also gpu guard and the little clock thing dont belong in the header"):
     pause/play  queue running <-> paused (queued jobs wait, running jobs go on); amber while paused
     clock       the queue follows the owner's sleep state (tools/sleep.py) on <-> off; solid while on
   Both show their state in the icon and say it, and what a click does, in the tooltip. The state is server-side
   (~/.local/state/gpuq/quiet.json), so it survives reloads and restarts and is the same on every device and in the
   CLI. A host without Slurm reports available=false and the buttons stay hidden.
   A third button (shield) opens the GPU guard sheet: both cards' temperature/power/fan, the watchdog's ladder state,
   whether phone alerts are set up, a two-tap "Stop GPU work now" (panes/gpuq.py /api/gpuq/stop) and "Resume queue".
   Exposes window.WBgpuq.buttons(cls, words), release(group) when its pane goes (the last one stops the poll), openGuard(). */
(() => {
  const POLL_MS = 10000;
  const svg = d => '<svg class="wbi" viewBox="0 0 16 16" fill="none" stroke="currentColor" ' +
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" ' +
    'focusable="false">' + d + '</svg>';
  const ICON = {
    pause: svg('<path d="M5.6 3.6v8.8M10.4 3.6v8.8"/>'),
    play: svg('<path d="M5.2 3.4v9.2l7-4.6z"/>'),
    clock: svg('<circle cx="8" cy="8" r="5.8"/><path d="M8 4.7V8l2.3 1.5"/>'),
    guard: svg('<path d="M8 2l4.8 1.8v3.6c0 3-2 5.2-4.8 6.6-2.8-1.4-4.8-3.6-4.8-6.6V3.8z"/>'),
  };
  const S = {st: null, groups: new Set(), timer: null, busy: false, gen: 0};
  const el = (...a) => WB.el(...a);

  function paint() {
    const st = S.st;
    // nothing new since the last paint: leave the header alone (a repaint every poll is layout work for no change)
    const key = JSON.stringify([st && st.available, st && st.paused, st && st.why, st && st.running, st && st.pending, st && st.gpu, st && st.asleep, st && st.watchdog]) + S.groups.size;
    if (key === S.key) return;
    S.key = key;
    S.groups.forEach(g => {
      g.hidden = !st || !st.available;
      if (g.hidden) return;
      const [p, c, sh] = g.children;
      const say = (b, icon, word) => { b.innerHTML = icon; if (g.dataset.words) b.append(el('span', {}, word)); };
      const wd = st.watchdog || {};
      const lad = (wd.ladder && wd.ladder.state) || 'ok';
      say(sh, ICON.guard, 'GPU guard · ' + (wd.running === false ? 'NOT RUNNING' : lad === 'ok' ? 'watching' : 'ESCALATED (' + lad + ')'));
      sh.classList.toggle('gq-trip', lad !== 'ok' || (wd.active_alerts || []).length > 0 || wd.running === false);
      sh.title = 'GPU guard: watchdog ' + (wd.running === false ? 'NOT RUNNING' : lad === 'ok' ? 'watching' : 'ESCALATED (' + lad + ')') +
        '. Click for temperatures and the stop-GPU-work button.';
      sh.setAttribute('aria-label', 'GPU guard');
      const stops = !!st.asleep && st.gpu === 'stop';
      say(p, st.paused ? ICON.play : ICON.pause, st.paused ? 'Queue paused · resume' : 'Queue running · pause');
      p.classList.toggle('gq-paused', !!st.paused);
      p.setAttribute('aria-pressed', String(!!st.paused));
      const jobs = `${st.running || 0} running, ${st.pending || 0} waiting`;
      p.title = st.paused
        ? `GPU queue paused (${st.why || 'by hand'}; ${jobs}). Click to resume.`
        : `GPU queue running (${jobs}). Click to pause: queued jobs wait, running ones go on.`;
      p.setAttribute('aria-label', st.paused ? 'GPU queue paused, resume' : 'GPU queue running, pause');
      say(c, ICON.clock, !st.asleep ? 'The owner awake · queue runs' : stops ? 'Tonight GPU stop · let it run' : 'Tonight GPU run · stop it');
      c.disabled = !st.asleep;      // awake there is no night to choose for
      c.classList.toggle('gq-on', stops);
      c.setAttribute('aria-pressed', String(stops));
      c.title = !st.asleep
        ? 'The owner is awake: the GPU queue runs. Each night he says at bedtime whether GPU jobs stop or go on.'
        : stops
          ? `The owner is asleep and tonight's GPU choice is STOP: the queue is paused. Click to let GPU jobs run tonight.`
          : `The owner is asleep and tonight's GPU choice is RUN: GPU jobs go on. Click to stop GPU jobs tonight.`;
      c.setAttribute('aria-label', !st.asleep ? 'The owner is awake' : 'Tonight GPU ' + (stops ? 'stop, let it run' : 'run, stop it'));
    });
  }

  // a poll that left before a click and came back after it holds the old state: it must not draw over the click
  async function load() {
    const gen = S.gen;
    if (WB.hasRoute?.('/api/gpuq/guard') === false) return;      // no panes/gpuq.py in this build: the buttons stay hidden
    const r = await WB.get('/api/gpuq/guard').catch(() => null);
    if (r && !r.error && !S.busy && gen === S.gen) { S.st = r; paint(); }
  }
  async function send(route, body) {
    S.busy = true; S.gen++;
    try {
      const r = await WB.post(route, body);
      if (r && !r.error) S.st = Object.assign({}, S.st, r);
    } catch (_) { WB.toast('GPU queue request failed'); } finally { S.busy = false; S.gen++; }
    paint();
  }
  const togglePause = () => send('/api/gpuq/pause', {paused: !(S.st && S.st.paused)});
  const toggleClock = () => (S.st && S.st.asleep) ? send('/api/gpuq/clock', {gpu: S.st.gpu === 'stop' ? 'run' : 'stop'}) : Promise.resolve();

  // ── the GPU guard sheet: state of both cards and the watchdog, the kill switch, resume ──────────────────
  // "Stop GPU work now" = pause the queue + cancel its GPU jobs + stop every other GPU compute process (the model
  // server on :8080 stays). It needs a second tap within 4 s, not a confirm() dialog: works the same on a phone.
  const G = {sheet: null, arm: 0, msg: ''};
  const line = (k, v, cls) => el('div', {class: 'gq-row' + (cls ? ' ' + cls : '')}, el('span', {class: 'gq-k'}, k), el('span', {}, v));

  const NOISE_MODES = [['auto', 'Auto', 'Follow calls & bedtime'], ['quiet', 'Quiet', 'CPU boost off'],
    ['sleep', 'Full quiet', 'CPU 2 GHz + low fans + pause GPU queue'], ['full', 'Full', 'Full CPU boost']];
  function paintSheet() {
    if (!G.sheet) return;
    const st = S.st || {}, wd = st.watchdog || {}, lad = wd.ladder || {}, ns = st.noise || {};
    const rpm = Object.entries(ns.rpm || {}).map(([k, v]) => `${k} ${v} rpm`).join(', ');
    const modeRow = el('div', {class: 'gq-row'}, el('span', {class: 'gq-k'}, 'CPU & fans'),
      el('div', {class: 'gq-modes'}, ...NOISE_MODES.map(([m, label, tip]) =>
        el('button', {class: 'gq-m' + ((ns.mode || 'auto') === m ? ' on' : ''), title: tip,
          'data-gq-noise': m, onclick: () => setNoise(m)}, label))));
    const body = G.sheet.querySelector('.gq-body');
    body.replaceChildren(
      line('Queue', st.paused ? `PAUSED (${st.why || 'by hand'}), ${st.running || 0} running, ${st.pending || 0} waiting`
        : `running, ${st.running || 0} running, ${st.pending || 0} waiting`, st.paused ? 'gq-warn' : ''),
      modeRow,
      line('Watchdog', wd.running === false ? 'NOT RUNNING (no automatic protection)' : 'watching' + (wd.age_s != null ? ` (${wd.age_s}s ago)` : '') +
        (lad.state && lad.state !== 'ok' ? `, ESCALATED: ${lad.state}${lad.since ? ' since ' + lad.since : ''}` : ', ladder idle'),
        wd.running === false || (lad.state && lad.state !== 'ok') ? 'gq-bad' : ''),
      ...(wd.gpus || []).map(g => line(`GPU${g.i}${g.slot ? ' ' + g.slot : ''}`,
        g.temp == null ? 'no answer' : `${g.temp} °C, ${g.power ?? '–'} W of ${g.limit ?? '–'}, fan ${g.fan ?? '–'}%` +
          ((g.thr_names || []).length ? ', ' + g.thr_names.join('+') : ''))),
      wd.cpu && wd.cpu.temp != null ? line('CPU', `${wd.cpu.temp} °C${wd.cpu.crit != null ? ` (limit ${wd.cpu.crit})` : ''}${ns.mhz_max ? `, ${ns.mhz_max} MHz` : ''}`) : '',
      rpm ? line('Fans', rpm) : '',
      line('Phone alerts', st.phone ? 'on' : 'NOT SET UP', st.phone ? '' : 'gq-warn'),
      st.dry ? line('Mode', 'dry run: the stop button only records', 'gq-warn') : '',
      G.msg ? el('div', {class: 'gq-msg'}, G.msg) : '');
    const stop = G.sheet.querySelector('[data-gq-act=stop]');
    stop.textContent = G.arm > Date.now() ? 'Tap again to stop all GPU work' : 'Stop GPU work now';
    stop.classList.toggle('gq-armed', G.arm > Date.now());
    G.sheet.querySelector('[data-gq-act=resume]').textContent = st.paused ? 'Resume queue' : 'Queue is running';
    G.sheet.querySelector('[data-gq-act=resume]').disabled = !st.paused;
  }

  async function setNoise(mode) {
    const payload = mode === 'sleep' ? {mode, pause_gpu: true} : {mode};
    const r = await WB.post('/api/gpuq/noise', payload).catch(() => null);
    if (r && !r.error) { S.st = Object.assign({}, S.st, r); G.msg = `CPU & fans set to ${mode === 'sleep' ? 'Full quiet (GPU queue paused)' : mode}.`; }
    else G.msg = 'Could not update CPU/fan mode.';
    paint(); paintSheet();
  }

  async function guardAct(act) {
    if (act === 'stop') {
      if (G.arm < Date.now()) { G.arm = Date.now() + 4000; paintSheet(); clearTimeout(G.armT); G.armT = setTimeout(paintSheet, 4100); return; }
      G.arm = 0; G.msg = 'Stopping…'; paintSheet();
      const r = await WB.post('/api/gpuq/stop', {}).catch(() => null);
      G.msg = r && r.results ? 'Done: ' + r.results.join(' | ') : 'The stop request failed.';
      if (r && !r.error) S.st = r;
    } else if (act === 'resume') {
      const r = await WB.post('/api/gpuq/pause', {paused: false}).catch(() => null);
      G.msg = r && !r.error ? 'Queue resumed.' : 'Resume failed.';
      await load();
    }
    paint(); paintSheet();
  }

  function openGuard() {
    if (G.sheet) { closeGuard(); return; }
    G.msg = ''; G.arm = 0;
    G.sheet = el('div', {class: 'gq-sheet', role: 'dialog', 'aria-label': 'GPU guard'},
      el('div', {class: 'gq-card'},
        el('div', {class: 'gq-title'}, el('b', {}, 'GPU guard'),
          el('button', {class: 'gq-close', onclick: closeGuard, 'aria-label': 'Close'}, '×')),
        el('div', {class: 'gq-body'}),
        el('div', {class: 'gq-acts'},
          el('button', {class: 'gq-stop', 'data-gq-act': 'stop', onclick: () => guardAct('stop')}),
          el('button', {class: 'gq-resume', 'data-gq-act': 'resume', onclick: () => guardAct('resume')}))));
    G.sheet.addEventListener('click', e => { if (e.target === G.sheet) closeGuard(); });
    G.onKey = e => { if (e.key === 'Escape') closeGuard(); };
    document.addEventListener('keydown', G.onKey);
    document.body.append(G.sheet);
    load().then(paintSheet); paintSheet();
    G.timer = setInterval(() => { if (!document.hidden) load().then(paintSheet); }, 5000);
  }
  function closeGuard() {
    clearInterval(G.timer); G.timer = null; clearTimeout(G.armT); G.armT = null;
    if (G.onKey) { document.removeEventListener('keydown', G.onKey); G.onKey = null; }
    if (G.sheet) G.sheet.remove();
    G.sheet = null;
  }

  function buttons(cls, words) {
    const g = el('span', {class: 'gq-group', hidden: true, 'data-words': words ? '1' : null},
      el('button', {class: (cls || 'icon') + ' gq-btn', 'data-gq': 'pause', onclick: togglePause}),
      el('button', {class: (cls || 'icon') + ' gq-btn', 'data-gq': 'clock', onclick: toggleClock}),
      el('button', {class: (cls || 'icon') + ' gq-btn', 'data-gq': 'guard', onclick: openGuard}));
    S.groups.add(g);
    paint();
    if (!S.timer) {
      S.timer = setInterval(() => { if (!document.hidden) load(); }, POLL_MS);
      load();
    }
    return g;
  }
  function release(g) {
    S.groups.delete(g);
    S.key = null;                 // the next group starts hidden: it has to be painted even with nothing new
    if (!S.groups.size) { clearInterval(S.timer); S.timer = null; }
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden && S.timer) load(); });
  window.WBgpuq = {buttons, release, openGuard};
})();
