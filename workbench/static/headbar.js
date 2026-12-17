/* The top bar ("okay its all decided now build the whole thing"): the pages as icons with a word under each, the
   search as a magnifier that opens as you type, the machine as ring chips, the week, and the burn as x%/h in its heat colour.
   What he ruled, on the design page analysis/agent-head-combos: "make the search like literally just a spectacle icon"; words under
   every icon (33); Radar a newspaper, Agent a robot, Apps tools, Ops a gauge; the Agents page keeps its pane and leaves the header
   ("i wanna keep the pane but drop it from the header"), the pill's All agents link opens it.
   WBhead.mount({header, goTo, panes, project, openChat}) builds it once. Numbers: /api/head/now every 5 s while the page shows,
   /api/head/hours when the burn opens. The bar's burn colour is against the pace that lands on 100% at the reset; the
   Claude node in the wires (static/wires.js) is coloured by how hard we run it in absolute terms, and only there (04-11).
   No line here opens a window or touches his Chrome: results open in this Workbench the way the Agents page opens them. */
(function () {
  const HOURS_MS = 300000, FIND_MS = 300, KEPT_MS = 10000, MAX_HITS = 8;
  const PULSE_VIS_MS = 2500, PULSE_HID_MS = 15000, WS_BACKOFF = [1000, 2000, 5000, 15000];
  /* ---- unified tab-level pulse bus (WB.pulse): live WS /api/pulse/ws with silent /api/pulse fallback ---- */
  const P = {last: null, timer: null, busy: false, on: false, ticks: 0, subs: new Set(), tickSubs: new Set(),
    ws: null, reT: null, openT: null, fails: 0, everOk: false, backoff: 0, fallback: typeof WebSocket !== 'function', hidAt: 0};
  function applySnap(d) {
    if (!d || typeof d !== 'object' || d.error) return;
    P.last = d; P.ticks++;
    for (const s of [...P.subs]) {
      const v = d[s.key];
      if (s.seen === undefined) { s.seen = v; if (s.fireInitial) { try { s.fn(d); } catch (_) {} } }
      else if (v !== s.seen) { s.seen = v; try { s.fn(d); } catch (_) {} }
    }
    for (const fn of [...P.tickSubs]) { try { fn(d, P.ticks); } catch (_) {} }
  }
  async function pulseBeat(oneShot) {
    if (P.busy) return;
    if (!oneShot) clearTimeout(P.timer);
    P.busy = true;
    try { const r = await fetch('/api/pulse', {cache: 'no-store', headers: {'X-Workbench': '1'}}); if (r.ok) applySnap(await r.json()); } catch (_) {}
    finally { P.busy = false; if (P.fallback && !oneShot) { clearTimeout(P.timer); P.timer = setTimeout(pulseBeat, document.hidden ? PULSE_HID_MS : PULSE_VIS_MS); } }
  }
  function closeWs(ours) {
    clearTimeout(P.openT); clearTimeout(P.reT); P.openT = P.reT = null;
    const old = P.ws; P.ws = null;
    if (old) { old.__ours = !!ours; old.onmessage = old.onerror = old.onclose = null; try { old.close(); } catch (_) {} }
  }
  function openWs() {
    if (!P.on) return;
    if (P.fallback) { pulseBeat(); return; }
    if (P.ws && (P.ws.readyState === WebSocket.OPEN || P.ws.readyState === WebSocket.CONNECTING)) return;
    clearTimeout(P.reT); clearTimeout(P.openT); P.reT = P.openT = null;
    let ws;
    try { ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/api/pulse/ws'); }
    catch (_) { P.fallback = true; pulseBeat(); return; }
    P.ws = ws;
    let spoke = false, done = false;
    const fail = () => {
      if (done || ws !== P.ws) return;
      done = true; clearTimeout(P.openT); P.openT = P.ws = null; try { ws.close(); } catch (_) {}
      if (!spoke && !ws.__ours && !P.everOk && ++P.fails >= 3) { P.fallback = true; pulseBeat(); return; }
      P.reT = setTimeout(openWs, WS_BACKOFF[Math.min(P.backoff++, WS_BACKOFF.length - 1)]);
    };
    P.openT = setTimeout(fail, 6000);
    ws.onmessage = ev => {
      if (ws !== P.ws) return;
      if (!spoke) { spoke = P.everOk = true; P.fails = P.backoff = 0; clearTimeout(P.openT); clearTimeout(P.timer); P.openT = P.timer = null; }
      try { applySnap(JSON.parse(ev.data)); } catch (_) {}
    };
    ws.onerror = ws.onclose = fail;
  }
  function syncNow(reopen) {
    if (P.fallback) { clearTimeout(P.timer); P.timer = setTimeout(pulseBeat, 150); return; }
    if (reopen) closeWs(true);
    if (!P.ws || P.ws.readyState !== WebSocket.OPEN) { P.backoff = 0; clearTimeout(P.reT); P.reT = null; openWs(); }
  }
  function pulseStart() {
    if (P.on) return;
    P.on = true;
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) { P.hidAt = Date.now(); return; }
      const away = P.hidAt ? Date.now() - P.hidAt : 0; P.hidAt = 0;
      syncNow(away > 2000 && P.ws && P.ws.readyState === WebSocket.OPEN);
    });
    window.addEventListener('online', () => syncNow(false));
    window.addEventListener('pagehide', () => closeWs(true));
    window.addEventListener('pageshow', e => { if (e.persisted) syncNow(true); });
    if (P.fallback) P.timer = setTimeout(pulseBeat, 400); else openWs();
  }
  const pulseApi = {
    on(key, fn, opts) {
      pulseStart();
      const fireInitial = !!(opts && opts.fireInitial), s = {key, fn, fireInitial, seen: (!fireInitial && P.last) ? P.last[key] : undefined};
      P.subs.add(s); if (fireInitial && P.last) { s.seen = P.last[key]; try { fn(P.last); } catch (_) {} }
      return () => P.subs.delete(s);
    },
    onTick(fn) { pulseStart(); P.tickSubs.add(fn); return () => P.tickSubs.delete(fn); },
    last: () => P.last, transport: () => (P.fallback ? 'poll' : 'ws'),
    kick() { pulseStart(); if (P.fallback || (P.ws && P.ws.readyState === WebSocket.OPEN)) pulseBeat(!P.fallback); else syncNow(false); },
  };
  window.WBpulse = pulseApi;
  if (window.WB) window.WB.pulse = pulseApi;
  /* Lucide (ISC): the four he picked, drawn on one 24 grid */
  const NAV_ICON = {
    radar: '<path d="M15 18h-5"/><path d="M18 14h-8"/><path d="M4 22h16a2 2 0 0 0 2-2V4a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2v16a2 2 0 0 1-4 0v-9a2 2 0 0 1 2-2h2"/><rect width="8" height="4" x="10" y="6" rx="1"/>',
    agent: '<path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M2 14h2"/><path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/>',
    swarm: '<circle cx="5" cy="12" r="2.2"/><circle cx="19" cy="5" r="2.2"/><circle cx="19" cy="12" r="2.2"/><circle cx="19" cy="19" r="2.2"/><path d="M7.2 12h9.6M12 12V7a2 2 0 0 1 2-2h2.8M12 12v5a2 2 0 0 0 2 2h2.8"/>',
    runs: '<path d="M4 19V9M10 19V5M16 19v-7M22 19H2"/>',
    apps: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.106-3.105c.32-.322.863-.22.983.218a6 6 0 0 1-8.259 7.057l-7.91 7.91a1 1 0 0 1-2.999-3l7.91-7.91a6 6 0 0 1 7.057-8.259c.438.12.54.662.219.984z"/>',
    ops: '<path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/>',
    other: '<rect width="16" height="16" x="4" y="4" rx="3"/>',
  };
  const svg = inner => `<svg class="hb-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;
  const SEARCH = svg('<circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/>');
  /* The Agents page: its route stays, its button leaves the header. */
  const NOT_IN_NAV = new Set(['swarm']);
  const clamp01 = f => Math.max(0, Math.min(1, f || 0));
  const fracHeat = f => f >= .85 ? 'loss' : f >= .6 ? 'yel' : 'gain';
  /* How hard we run it, in absolute points an hour ("colored by the cumulative hourly spend how hard we're running it and
     not by where it is relative to the point of the week we're at"). From his own meter, 16,152 samples over 450 active hours:
     p50 1, p75 2, p90 4, p95 5, p99 14. Green to 3, red from 8: my call, so red means the top few percent of hours. */
  const hardHeat = b => b >= 8 ? 'loss' : b >= 3 ? 'yel' : 'gain';
  const heatVar = h => 'var(--' + h + ')';
  const hm = h => Math.floor(h) + 'h ' + String(Math.round((h % 1) * 60)).padStart(2, '0');
  /* Days until the weekly limit resets, short ("in how many days the weekly limit is resetting"): 3.9d, then 7h under a day, 42m under an hour */
  const resetText = h => h == null || !Number.isFinite(h) ? '' : h >= 24 ? (h / 24).toFixed(1) + 'd' : h >= 1 ? Math.floor(h) + 'h' : Math.max(1, Math.round(h * 60)) + 'm';
  const burnText = b => (b > 0 && b < 1 ? b.toFixed(1) : (b || 0).toFixed(0)) + '%/h';
  /* The internet line ("I also need a Internet bandwidth thing"): bytes a second, one unit for both directions so the two numbers compare */
  const netUnit = n => { const m = Math.max(n.down || 0, n.up || 0); return m >= 1e6 ? [1e6, 'MB/s', 1] : [1e3, 'kB/s', 0]; };
  const netNum = (b, u) => ((b || 0) / u[0]).toFixed(u[0] === 1e6 && (b || 0) < 1e7 ? 1 : 0);
  const netFrac = n => clamp01(Math.max(n.down || 0, n.up || 0) / (n.ref || 12.5e6));
  const netRate = b => { const v = b || 0, u = v >= 1e6 ? [1e6, 'MB/s', 1] : [1e3, 'kB/s', 0]; return netNum(v, u) + ' ' + u[1]; };
  /* Who is pulling, as the line the tooltip and the wires' node say it: the Slurm job when the process has one */
  const netWho = r => (r.job ? 'job ' + r.job + ' ' : '') + (r.name || '?') + (r.cmd && r.cmd !== r.name ? ' (' + r.cmd.slice(0, 50) + ')' : '');
  const netSay = n => !n ? 'Internet: measuring.' : 'Internet' + (n.iface ? ' on ' + n.iface : '') + ': ' + netRate(n.down) + ' down, ' + netRate(n.up) + ' up, against the busiest five minutes of the last six hours, ' + netRate(n.ref) + '.' +
    (n.top && n.top.length ? ' Pulling now: ' + n.top.map(r => netWho(r) + ' ↓' + netRate(r.down) + ' ↑' + netRate(r.up)).join('; ') + '.' : '');
  const S = {now: null, hours: null, week: null, gemini: null, hooks: null, listeners: new Set(), pop: null, built: false,
    g: {agentsBtns: [], runsBtns: [], drop: null, kind: null, off: null, seq: 0, agents: 0, runs: 0, filter: 'all', expanded: new Set()}};
  const leftH = w => w && w.resets_at ? Math.max(0, (w.resets_at - Date.now() / 1000) / 3600) : null;
  const primaryProvider = () => {
    const bp = S.now && S.now.burn_provider;
    if (bp === 'google' && S.gemini) return 'google';
    if (bp === 'anthropic' && S.week) return 'anthropic';
    if (S.gemini && !S.week) return 'google';
    if (S.week) return 'anthropic';
    if (S.gemini) return 'google';
    return bp || 'google';
  };
  const primaryWeek = () => {
    if (primaryProvider() === 'google' && S.gemini) {
      const src = (!S.gemini.ok && S.gemini.lent && S.gemini.lent.ok) ? S.gemini.lent : S.gemini;
      const wk = src.week;
      if (wk && !wk.rolled && Number.isFinite(wk.used_pct)) return {pct: wk.used_pct, resets_at: wk.resets_at};
      const f = src.five;
      if (f && !f.rolled && Number.isFinite(f.used_pct)) return {pct: f.used_pct, resets_at: f.resets_at};
    }
    return S.week;
  };
  /* Hot means against the pace that lands on exactly 100% at the reset: the % left over the hours left */
  const landNow = () => { const w = primaryWeek(), h = leftH(w); return w && h ? (100 - w.pct) / Math.max(h, .01) : null; };
  const burnHeat = b => { const land = landNow(); if (land == null || land <= 0) return hardHeat(b); const r = b / land; return r > 2 ? 'loss' : r > 1.1 ? 'yel' : 'gain'; };
  const burnSay = () => {
    const b = S.now && Number.isFinite(S.now.burn) ? S.now.burn : 0, prov = primaryProvider(), w = primaryWeek(), land = landNow(), h = leftH(w);
    const label = prov === 'google' ? 'Gemini' : prov === 'openai' ? 'OpenAI' : 'Claude';
    const b5 = prov === 'google' && S.now && Number.isFinite(S.now.burn_5h) ? ` (5h ${burnText(S.now.burn_5h)})` : '';
    if (!w || land == null) return `${label} ${burnText(b)}${b5}`;
    const full = b > 0 ? (100 - w.pct) / b : null;
    return `${label} ${burnText(b)}${b5} is ${land > 0 ? (b / land).toFixed(1) : '0'}× the ${land.toFixed(1)}%/h that lands on 100% at the reset.` +
      (full != null ? ' At this rate the window is full in ' + hm(full) + '; it resets in ' + hm(h) + '.' : ' It resets in ' + hm(h) + '.');
  };
  /* ---- the chips: threads, degrees, watts, gigabytes; a ring per part (27), a level line when the bar gets narrow (22) ---- */
  function parts() {
    const n = S.now;
    if (!n || !n.cpu) return [];
    const th = n.cpu.threads || 1, busy = n.cpu.busy || 0;
    const cpuF = clamp01(busy / th), tempF = n.cpu.temp == null ? 0 : (n.cpu.temp - 40) / 55;
    const out = [{k: 'cpu', w: 'CPU', f: cpuF, vals: [{t: Math.round(busy) + '/' + th}].concat(n.cpu.temp == null ? [] : [{t: Math.round(n.cpu.temp) + '°', f: tempF}])}];
    (n.gpus || []).forEach((g, i) => out.push({k: 'gpu' + i, w: 'GPU ' + (i + 1), f: clamp01((g.w || 0) / (g.limit || 300)), vals: [{t: Math.round(g.w || 0) + ' W'}]}));
    if (n.ram && n.ram.total_gb) out.push({k: 'ram', w: 'RAM', f: clamp01((n.ram.used_gb || 0) / n.ram.total_gb), vals: [{t: Math.round(n.ram.used_gb || 0) + '/' + n.ram.total_gb + ' GB'}]});
    if (n.net) { const u = netUnit(n.net); out.push({k: 'net', w: 'NET', f: netFrac(n.net), vals: [{t: '↓' + netNum(n.net.down, u)}, {t: '↑' + netNum(n.net.up, u) + ' ' + u[1]}]}); }
    return out;
  }
  const machSay = () => {
    const n = S.now;
    if (!n || !n.cpu) return 'The machine';
    const cards = (n.gpus || []).map((g, i) => `GPU ${i + 1} ${Math.round(g.w || 0)} W, ${g.vram_gb != null ? Math.round(g.vram_gb) : '?'} of ${n.vram_gb || '?'} GB.`).join(' ');
    const ram = n.ram ? `Memory ${Math.round(n.ram.used_gb || 0)} of ${n.ram.total_gb || '?'} GB. ` : '';
    return `CPU ${Math.round(n.cpu.busy || 0)} of ${n.cpu.threads || '?'} threads${n.cpu.temp == null ? '' : ' at ' + Math.round(n.cpu.temp) + '°'}. ${cards} ${ram}${n.net ? netSay(n.net) + ' ' : ''}Click for the 6 hours.`;
  };
  const ring = f => `<span class="hb-ring"><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6"/><circle class="a" cx="8" cy="8" r="6" pathLength="100" stroke-dasharray="${(100 * clamp01(f)).toFixed(1)} 100" transform="rotate(-90 8 8)" style="stroke:${heatVar(fracHeat(f))}"/></svg></span>`;
  function chip(p) {
    const e = document.createElement('span');
    e.className = 'hb-chip';
    e.dataset.part = p.k;
    e.innerHTML = ring(p.f) + `<span class="n">${p.w}</span>` +
      p.vals.map(v => `<b${v.f >= .6 ? ` style="color:${heatVar(fracHeat(v.f))}"` : ''}>${v.t}</b>`).join('') +
      `<i class="hb-lv"><i style="width:${(100 * clamp01(p.f)).toFixed(1)}%;background:${heatVar(fracHeat(p.f))}"></i></i>`;
    return e;
  }
  function paintMach() {
    const m = document.getElementById('wbMach'), r = document.getElementById('wbRate');
    if (m && r) {
      const list = parts(), sig = JSON.stringify(list);
      m.hidden = !list.length;
      if (sig !== S.machSig) { S.machSig = sig; m.replaceChildren(...list.map(chip)); }
      m.title = machSay();
      r.hidden = !S.now;
      if (S.now) {
        const t = burnText(S.now.burn);
        if (r.textContent !== t) r.textContent = t;
        r.style.color = heatVar(burnHeat(S.now.burn));
        r.title = burnSay() + ' Click for the 6 hours.';
      }
    }
    paintPhone();
    S.listeners.forEach(fn => { try { fn(S.now); } catch (_) {} });
  }
  /* The phone has no desktop bar: show the active primary provider's quota (Gemini 5h+wk when primary, or Claude wk) and burn.
     For guests (no /api/head/now), show the live meter chip and open the read-only Limits view on tap. */
  function paintPhone() {
    const tools = document.querySelector('.phone-top .phone-tools');
    if (!tools) return;
    const H = _hooks();
    if (!H || !H.el) return;
    const guest = !!(window.WB && WB.guest);
    let b = tools.querySelector('.hb-phone');
    if (!S.now && !S.gemini && !S.week) {
      if (b) b.remove();
      return;
    }
    if (!b) {
      b = H.el('button', {class: 'hb-phone', type: 'button', onclick: e => (guest || !S.hooks) ? H.goTo('quota') : togglePop(e.currentTarget)},
        H.el('span', {class: 'hb-week'}), H.el('span', {class: 'hb-rate'}));
      tools.prepend(b);
    }
    const prov = primaryProvider();
    const rs = resetText(leftH(S.week));
    let t = '';
    if (prov === 'google' && S.gemini) {
      const lentOnly = !S.gemini.ok && S.gemini.lent && S.gemini.lent.ok;
      const src = lentOnly ? S.gemini.lent : S.gemini;
      const f = src.five || {}, wk = src.week || {};
      const fOk = !f.rolled && Number.isFinite(f.used_pct);
      const wOk = !wk.rolled && Number.isFinite(wk.used_pct);
      const parts = [];
      if (fOk) parts.push(Math.round(f.used_pct) + '%');
      if (wOk) parts.push(Math.round(wk.used_pct) + '%');
      const pfx = lentOnly ? 'G⚡' : 'G ';
      t = parts.length ? pfx + parts.join('·') : pfx + '–';
    } else if (S.week) {
      t = Math.round(S.week.pct) + '%' + (rs ? ' ↻' + rs : '');
    }
    if (b.firstChild.textContent !== t) b.firstChild.textContent = t;
    if (S.now) {
      const burnVal = S.now.burn;
      const r = burnVal != null ? burnText(burnVal) : '';
      b.lastChild.hidden = false;
      if (b.lastChild.textContent !== r) b.lastChild.textContent = r;
      b.lastChild.style.color = burnVal != null ? heatVar(burnHeat(burnVal)) : '';
      b.title = burnSay();
    } else {
      b.lastChild.hidden = true;
      b.lastChild.textContent = '';
      b.lastChild.style.color = '';
      b.title = guest
        ? (prov === 'google' && S.gemini
            ? (t ? t + ' · tap to view limits' : 'Limits')
            : S.week ? 'Week ' + Math.round(S.week.pct) + '%' + (rs ? ' · resets in ' + rs : '') + ' · tap to view limits' : 'Limits')
        : burnSay();
    }
  }
  let nowStarted = 0, nowApplied = 0;       // two polls can overlap (the tab coming back + the timer): an older answer landing late must not undo a newer one
  async function pollNow() {
    if (!S.hooks || (window.WB && WB.guest) || document.hidden) return;
    const mine = ++nowStarted;
    try {
      const d = await S.hooks.get('/api/head/now');
      if (mine < nowApplied) { /* a newer poll already landed */ }
      else if (d && !d.error && !d.guest_hidden && d.cpu) { nowApplied = mine; S.now = d; paintMach(); }       // a guest's door answers 403 {guest_hidden} or a stub with no cpu: no machine, not a crash
    } catch (_) {}
  }
  /* ---- the week, in the bar and for anyone else who asks ---- */
  function weekBit(v) {
    const e = document.createElement('span');
    e.className = 'hb-week';
    if (!v || !Number.isFinite(v.pct)) { S.week = null; e.textContent = 'week –'; paintMach(); return e; }
    S.week = v;
    const left = leftH(v), pct = Math.round(v.pct);
    const pace = left == null ? null : Math.round(v.pct - 100 * (1 - left / 168));
    e.append('week ', Object.assign(document.createElement('b'), {textContent: pct + '%'}));
    if (pace != null) {
      const c = document.createElement('span');
      c.className = 'pc';
      if (Math.abs(pace) > 10) c.dataset.off = '1';
      c.textContent = (pace > 0 ? '+' : pace < 0 ? '−' : '±') + Math.abs(pace);
      e.append(c);
    }
    const rs = resetText(left);
    if (rs) e.append(Object.assign(document.createElement('span'), {className: 'rs', textContent: '↻ ' + rs}));
    e.title = 'Week ' + pct + '%' + (pace != null ? ': ' + Math.abs(pace) + (pace >= 0 ? ' points ahead of' : ' points behind') + ' an even burn' : '') +
      (Number.isFinite(v.end_pct) ? ', heading for ' + Math.round(v.end_pct) + '% by the reset' : '') +
      (left != null ? '. Resets in ' + (left >= 24 ? Math.floor(left / 24) + 'd ' + Math.floor(left % 24) + 'h' : hm(left)) + ' (' + new Date(v.resets_at * 1000).toLocaleString('en-GB', {weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false}) + ')' : '');
    paintMach();
    return e;
  }
  function clearGemini() { S.gemini = null; paintMach(); }
  /* ---- Gemini's 5-hour window and week (agy /usage, official): "gemini 5h 7% ↻ 30m · wk 2% ↻ 6.8d" ---- */
  function geminiBit(d) {
    const lent = d && d.lent && d.lent.ok ? d.lent : null;
    const hasOwn = !!(d && d.ok);
    S.gemini = (hasOwn || lent) ? d : null;
    const e = document.createElement('span');
    e.className = 'hb-week hb-gem';
    const pct = x => x == null || !Number.isFinite(x) ? '–' : Math.round(x) + '%';
    const val = x => {
      const b = Object.assign(document.createElement('b'), {textContent: pct(x)});
      if (Number.isFinite(x)) b.style.color = heatVar(fracHeat(x / 100));
      return b;
    };
    const gl = document.createElement('span');
    gl.className = 'gl';
    gl.append('gem', Object.assign(document.createElement('span'), {className: 'gl-ext', textContent: 'ini'}));
    const appendBuckets = (src, withReset) => {
      const five = src.five || {}, week = src.week || {};
      e.append(' 5h ', val(five.used_pct));
      if (withReset) {
        const rs5 = five.rolled ? '' : resetText(leftH(five));
        if (rs5) e.append(Object.assign(document.createElement('span'), {className: 'rs rs-5h', textContent: '↻ ' + rs5}));
      }
      if (src.week) {
        e.append(Object.assign(document.createElement('span'), {className: 'sep', textContent: '·'}), ' wk ', val(week.used_pct));
        if (withReset) {
          const rsw = week.rolled ? '' : resetText(leftH(week));
          if (rsw) e.append(Object.assign(document.createElement('span'), {className: 'rs rs-wk', textContent: '↻ ' + rsw}));
        }
      }
    };
    if (hasOwn) {
      e.append(gl);
      appendBuckets(d, true);
      if (lent) {
        e.append(Object.assign(document.createElement('span'), {className: 'sep', textContent: '|'}),
          Object.assign(document.createElement('span'), {className: 'gl', textContent: 'lent'}));
        appendBuckets(lent, false);
      }
    } else if (lent) {
      e.append(gl, ' (lent)');
      appendBuckets(lent, true);
    }
    const say = (w, x) => w + ' ' + (x.rolled ? 'reset since the last reading' : pct(x.used_pct) + ' used' +
      (x.resets_at ? ', resets ' + new Date(x.resets_at * 1000).toLocaleString('en-GB', {weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false}) : ''));
    const tipParts = [];
    if (hasOwn) {
      tipParts.push('Gemini (' + (d.source || 'agy /usage') + '): ' + [d.five && say('5-hour limit', d.five), d.week && say('weekly limit', d.week)].filter(Boolean).join('; ') +
        (d.age != null ? '. Read ' + Math.round(d.age / 60) + ' min ago' : '') + (d.error ? ' (' + d.error + ')' : ''));
    }
    if (lent) {
      const lLeft = lent.until_ts ? resetText(Math.max(0, (lent.until_ts - Date.now() / 1000) / 3600)) : '';
      tipParts.push('Lent Gemini' + (lLeft ? ' (' + lLeft + ' left)' : '') + ': ' + [lent.five && say('5-hour limit', lent.five), lent.week && say('weekly limit', lent.week)].filter(Boolean).join('; '));
    }
    e.title = tipParts.join(' · ') + (window.WB && WB.guest ? '. Click to view limits' : '. Open Ops › Usage');
    paintMach();
    return e;
  }
  /* ---- the 6 hours behind the bar: one lane per reading on one time axis; the burn carries the landing pace as a dashed line; hover moves every number to that moment ---- */
  const closePop = () => {
    if (!S.pop) return;
    S.pop.remove(); S.pop = null;
    document.removeEventListener('pointerdown', S.popOutside, true);
    document.removeEventListener('keydown', S.popKey);
  };
  function dkLanes(D) {
    const sum = (a, b, i) => ((D[a] && D[a][i]) || 0) + ((D[b] && D[b][i]) || 0);
    const ramGb = D.ram_gb || 0, vram2 = (D.vram_gb || 0) * 2, th = D.threads || 1;
    const ramOf = x => (x || 0) / 100 * ramGb;
    const gb = D.cpu.map((_, i) => sum('v0', 'v1', i));
    const burnLbl = D.burn_provider === 'google' ? 'Gemini burn' : D.burn_provider === 'anthropic' ? 'Claude burn' : 'Burn';
    return [
      {w: burnLbl, v: D.burn || [], max: Math.max(30, ...(D.burn || []).map(x => x || 0)), min: 0, fmt: burnText, col: 'accent', burn: true},
      {w: 'CPU', v: D.cpu, max: 100, min: 0, fmt: x => Math.round((x || 0) / 100 * th) + '/' + th + ' threads', col: 'ink'},
      {w: 'CPU heat', v: D.temp || [], max: 95, min: 40, fmt: x => x == null ? '–' : Math.round(x) + '°', col: 'loss'},
      {w: 'GPU 1', v: D.p0 || [], max: D.watt_max || 300, min: 0, fmt: x => Math.round(x || 0) + ' W', col: 'gain'},
      {w: 'GPU 2', v: D.p1 || [], max: D.watt_max || 300, min: 0, fmt: x => Math.round(x || 0) + ' W', col: 'gain'},
      {w: 'GPU memory', v: gb, max: vram2 || 1, min: 0, fmt: x => Math.round(x || 0) + '/' + (vram2 || '?') + ' GB', col: 'yel'},
      {w: 'Memory', v: D.mem || [], max: 100, min: 0, fmt: x => Math.round(ramOf(x)) + '/' + (ramGb || '?') + ' GB', col: 'ink'},
    ];
  }
  function paintPop(pop, D) {
    const el = S.hooks.el, n = (D.cpu || []).length, last = n - 1;
    if (!n) { pop.replaceChildren(el('p', {class: 'h'}, burnSay()), S.compute || (S.compute = el('div', {class: 'dkc', hidden: true}))); loadCompute(); return; }
    const lanes = dkLanes(D), N = S.now, gpus = (N && N.gpus) || [];
    /* The right column says now: the same figures as the bar, not the last 5-minute mean behind them */
    const liveAt = {'CPU': N && N.cpu && D.threads && N.cpu.busy / D.threads * 100, 'CPU heat': N && N.cpu && N.cpu.temp,
      'GPU 1': gpus[0] && gpus[0].w, 'GPU 2': gpus[1] && gpus[1].w,
      'GPU memory': gpus.length ? gpus.reduce((s, g) => s + (g.vram_gb || 0), 0) : null,
      'Memory': N && N.ram && D.ram_gb && N.ram.used_gb / D.ram_gb * 100};
    lanes.forEach(r => { const lv = r.burn ? (N && N.burn) : liveAt[r.w]; if (lv != null && lv !== false) { r.v = r.v.slice(); r.v[last] = lv; } });
    const weekAt = i => S.week ? S.week.pct - D.burn.slice(i + 1).reduce((s, x) => s + (x || 0) * D.bin / 3600, 0) : null;
    const landAt = i => { const h = leftH(S.week); if (h == null) return null; return (100 - weekAt(i)) / Math.max(h + (last - i) * D.bin / 3600, .01); };
    const heatAt = i => { const l = landAt(i), b = D.burn[i] || 0; if (l == null || l <= 0) return hardHeat(b); const r = b / l; return r > 2 ? 'loss' : r > 1.1 ? 'yel' : 'gain'; };
    const vals = lanes.map(r => el('b', {style: r.burn ? {color: heatVar(heatAt(last))} : {}}, r.fmt(r.v[last])));
    const svgs = lanes.map(r => {
      const span = r.max - r.min || 1;
      const y = x => (24 - clamp01(((x || 0) - r.min) / span) * 22).toFixed(1);
      const line = r.v.map((x, i) => (i ? 'L' : 'M') + i + ' ' + y(x) + 'L' + (i + 1) + ' ' + y(x)).join('');
      const land = r.burn && S.week ? `<path class="land" d="${r.v.map((_, i) => (i ? 'L' : 'M') + i + ' ' + y(landAt(i))).join('')}"/>` : '';
      return `<svg class="dkp-l" viewBox="0 0 ${n} 26" preserveAspectRatio="none" aria-hidden="true"><path d="${line}L${n} 26L0 26Z" style="fill:var(--${r.col});opacity:.16"/><path d="${line}" style="fill:none;stroke:var(--${r.col});stroke-width:1.2;vector-effect:non-scaling-stroke"/>${land}</svg>`;
    });
    const hours = [], spanT = D.to - D.from;
    if (spanT > 0) for (let h = Math.ceil(D.from / 3600) * 3600; h < D.to; h += 3600)
      hours.push(el('span', {style: {left: (h - D.from) / spanT * 100 + '%'}}, new Date(h * 1000).toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'})));
    const cur = el('i', {class: 'dkp-c'}), at = el('b', {}, 'now');
    const grid = el('div', {class: 'dkp-g'}, ...lanes.flatMap((r, i) => [el('span', {class: 'n'}, r.w), el('div', {class: 'w', html: svgs[i]}), vals[i]]));
    const show = i => {
      lanes.forEach((r, k) => { vals[k].textContent = r.fmt(r.v[i]); });
      vals[0].style.color = heatVar(heatAt(i));
      at.textContent = i === last ? 'now' : new Date((D.from + (i + 1) * D.bin) * 1000).toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
    };
    grid.addEventListener('pointermove', ev => {
      const w = grid.querySelector('.w').getBoundingClientRect(), i = Math.floor((ev.clientX - w.left) / w.width * n);
      if (i < 0 || i >= n) return;
      cur.style.left = (ev.clientX - grid.getBoundingClientRect().left) + 'px';
      cur.style.display = 'block';
      show(i);
    });
    grid.addEventListener('pointerleave', () => { cur.style.display = 'none'; show(last); });
    pop.replaceChildren(el('p', {class: 'h'}, burnSay()), el('p', {class: 'at'}, at), el('div', {class: 'dkp-a'}, grid, cur, el('div', {class: 'dkp-x'}, ...hours)),
      S.compute || (S.compute = el('div', {class: 'dkc', hidden: true})));
    loadCompute();
  }
  /* ---- Compute rows (crash audit 24-11 P1.9): where the owner is, CPU mode, GPU power, cards for work. fleetd is their one writer
     (/api/compute/set -> tools/fleetd/broker.py control), each click is a fleetlog row; what a row shows is read back live. ---- */
  const COMPUTE_ROWS = [
    {row: 'where', name: 'Where I am', label: {auto: 'auto', server: 'server', laptop: 'laptop', away: 'away'}},
    {row: 'cpu', name: 'CPU mode', label: {auto: 'auto', full: 'full', noboost: 'no boost', quiet: 'quiet'}},
    {row: 'gpu_power', name: 'GPU power', label: {330: '330 W', 300: '300 W', 250: '250 W'}},
    {row: 'cards', name: 'Cards for work', label: {both: 'both', work: 'not the display card', none: 'none'}},
    {row: 'net', name: 'Agent network', label: {auto: 'auto', off: 'off'}, number: 'MB/s'},
    {row: 'lights', name: 'KB+M lights', label: {on: 'on', off: 'off'}},
  ];
  /* MB/s, as the owner says it (24-11: "I talk in megabytes per second, not in megabits"): 6.25 reads "about 6", 3.5 stays 3.5 */
  const mbs = v => (Math.abs(v - Math.round(v)) < 0.3 && v >= 5 ? 'about ' + Math.round(v) : String(+(+v).toFixed(2))) + ' MB/s';
  const computeNote = d => {
    if (!d || !d.where_now) return 'fleetd has not reported on this server yet.';
    const until = d.pin_until ? ' until ' + new Date(d.pin_until * 1000).toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'}) : '';
    return 'Now ' + (d.where_now || '?') + (d.where === 'auto' ? ' (' + (d.where_why || 'auto') + ')' : ' (pinned' + until + ')') +
      ': agents and jobs share a ' + (d.ceiling_gb || '?') + ' GB ceiling' +
      (d.net_mbs ? ', their Wi-Fi upload is capped at ' + mbs(d.net_mbs) + '.' :
        ', their upload is not capped' + (d.net === 'auto' ? ' (auto caps it at ' + mbs(d.net_auto_mbs || 6.25) + ' while you work from the laptop).' : '.'));
  };
  function paintCompute(d, said) {
    const el = S.hooks.el, box = S.compute;
    if (!box) return;
    if (!d || d.error || d.available === false) { box.hidden = true; return; }
    box.hidden = false;
    const rows = COMPUTE_ROWS.filter(r => r.number || (d.choices && d.choices[r.row] && d.choices[r.row].length)).map(r => el('div', {class: 'dkc-r'}, el('span', {class: 'n'}, r.name),
      el('div', {class: 'dkc-s', role: 'group', 'aria-label': r.name}, ...((d.choices && d.choices[r.row]) || []).filter(v => v in r.label || !r.number).map(v => el('button', {
        type: 'button', class: 'dkc-b' + (String(d[r.row]) === String(v) ? ' on' : ''), 'aria-pressed': String(String(d[r.row]) === String(v)),
        onclick: () => setCompute(r.row, v)}, r.label[v] || v)), ...(r.number ? [numberBox(r, d[r.row])] : []))));
    box.replaceChildren(el('p', {class: 'dkc-h'}, 'Compute'), ...rows, stopButtons(d.stop), el('p', {class: 'dkc-t'}, said || computeNote(d)));
  }
  /* any number (24-11): typed in MB/s, set on Enter or on leaving the box; lit while a number is the row's value */
  function numberBox(r, cur) {
    const el = S.hooks.el, isNum = cur !== undefined && !(cur in r.label);
    const inp = el('input', {type: 'number', min: '0.1', step: '0.1', inputmode: 'decimal', class: 'dkc-n', 'aria-label': r.name + ' in ' + r.number,
      placeholder: 'e.g. 3.5', value: isNum ? String(cur) : ''});
    const send = () => { const v = inp.value.trim(); if (v && v !== String(cur)) setCompute(r.row, v); };
    inp.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); send(); } });
    inp.addEventListener('change', send);
    return el('label', {class: 'dkc-nb' + (isNum ? ' on' : '')}, inp, el('span', {}, r.number));
  }
  /* "a button to like stop gpu work if it's there and like a button to stop all compute work because I'm going to
     sleep". Stop GPU work shows only while GPU work runs (or is held); each turns into Resume, which undoes exactly what it did. */
  function stopButtons(st) {
    const el = S.hooks.el;
    if (!st || st.error) return el('div', {hidden: true});
    const b = (what, text, on) => el('button', {type: 'button', class: 'dkc-x' + (on ? ' held' : ''), 'data-stop': what,
      onclick: () => stopCompute(what)}, text);
    const kids = [];
    if (st.gpu_stopped) kids.push(b('resume_gpu', 'Resume GPU work' + (st.gpu_held ? ' (' + st.gpu_held + ' held)' : ''), true));
    else if (st.gpu_running) kids.push(b('stop_gpu', 'Stop GPU work (' + st.gpu_running + ' running)', false));
    kids.push(st.all_stopped ? b('resume_all', 'Resume compute, I\u2019m awake' + (st.all_held ? ' (' + st.all_held + ' held)' : ''), true)
      : b('stop_all', 'Stop all compute (sleep)', false));
    return el('div', {class: 'dkc-xs'}, ...kids);
  }
  async function stopCompute(what) {
    if (!S.hooks.post) return;
    try {
      const r = await S.hooks.post('/api/compute/stop', {what});
      if (r && r.state && !r.state.error) S.computeState = r.state;
      paintCompute(S.computeState, r && r.said);
    } catch (e) { paintCompute(S.computeState, 'Not done: ' + (e && e.message || e)); }
  }
  async function loadCompute() {
    try { const d = await S.hooks.get('/api/compute/state'); S.computeState = d; paintCompute(d); } catch (_) { paintCompute(null); }
  }
  async function setCompute(row, value) {
    if (!S.hooks.post) return;
    try {
      const r = await S.hooks.post('/api/compute/set', {row, value});
      if (r && r.state) S.computeState = r.state;
      paintCompute(S.computeState, r && r.said);
    } catch (e) { paintCompute(S.computeState, 'Not set: ' + (e && e.message || e)); }
  }
  async function togglePop(anchor) {
    if (S.pop) { closePop(); return; }
    const el = S.hooks.el, top = anchor.getBoundingClientRect().bottom + 5;
    const pop = S.pop = el('div', {class: 'dkp', style: {top: top + 'px'}, 'data-dkp': ''}, el('p', {class: 'h'}, burnSay()));
    document.body.append(pop);
    S.popOutside = e => { if (e.button === 3 || e.button === 4) return; if (!pop.contains(e.target) && !e.target?.closest?.('#wbMach,#wbRate,.hb-phone')) closePop(); };
    S.popKey = e => { if (e.key === 'Escape') closePop(); };
    document.addEventListener('pointerdown', S.popOutside, true);
    document.addEventListener('keydown', S.popKey);
    if (!S.hours || Date.now() - S.hoursAt > HOURS_MS) {
      try {
        const d = await S.hooks.get('/api/head/hours');
        if (d && !d.error) { S.hours = d; S.hoursAt = Date.now(); }
      } catch (_) {}
    }
    if (S.pop === pop && S.hours) paintPop(pop, S.hours);
    else if (S.pop === pop) { pop.append(S.compute || (S.compute = el('div', {class: 'dkc', hidden: true}))); loadCompute(); }
  }
  /* ---- find: only the magnifier at rest; a click gives a short field, the first letter throws it open over the bar, and it folds back when you leave. It finds pages, live chats and workers, runs, and past chats (the picker's own search on the server) ---- */
  const walk = (n, out) => { if (n.kind !== 'process' && n.kind !== 'family' && n.kind !== 'group') out.push(n); (n.kids || []).forEach(k => walk(k, out)); return out; };
  async function liveItems() {
    if (S.kept && Date.now() - S.kept.at < KEPT_MS) return S.kept.items;
    const H = S.hooks, items = [];
    try {
      const t = await H.get('/api/swarm/tree');
      /* every chat and worker the Agents page knows, finished ones too; past chats come from /api/agent/find */
      const seen = new Set();
      (t && t.roots || []).flatMap(r => walk(r, [])).forEach(n => {
        if (!n.name || !n.key || seen.has(n.key)) return;
        seen.add(n.key);
        items.push({w: n.name, k: n.kind === 'worker' ? 'worker' : 'chat', state: n.state, key: n.owner || n.key, project: n.project, url: n.url});
      });
    } catch (_) {}
    try {
      const g = await H.get('/api/runs/glance', {project: 'workspace', sid: '', key: ''});
      if (g && !g.error) [...(g.mine || []), ...(g.other || [])].forEach(r => items.push({w: r.name || r.title || r.run, k: 'run', run: r.run}));
    } catch (_) {}
    S.kept = {at: Date.now(), items};
    return items;
  }
  const uniq = list => { const seen = new Set(); return list.filter(x => { const id = x.k + '|' + x.w; if (!x.w || seen.has(id)) return false; seen.add(id); return true; }); };
  function buildFind() {
    const H = S.hooks, el = H.el;
    const input = el('input', {placeholder: 'Find', spellcheck: 'false', autocomplete: 'off', 'aria-label': 'Find a chat, a run or a page'});
    const res = el('div', {class: 'sx-r', role: 'listbox'}), count = el('span', {class: 'cn'});
    const box = el('div', {class: 'sx-f', html: SEARCH});
    box.append(input, count);
    const wrap = el('div', {class: 'sx', id: 'wbFind', title: 'Find a chat, a run or a page · Ctrl K'}, box, res);
    let sel = 0, hits = [], live = [], past = [], seq = 0, timer = null;
    const pages = () => H.panes().map(p => ({w: p.name || p.title, k: 'page', pane: p.id}));
    const veil = () => document.querySelector('.sx-veil') || document.body.appendChild(el('div', {class: 'sx-veil'}));
    const mark = (w, q) => {
      const at = w.toLowerCase().indexOf(q);
      return at < 0 ? [w] : [w.slice(0, at), el('mark', {}, w.slice(at, at + q.length)), w.slice(at + q.length)];
    };
    const glyph = h => {
      if (h.k === 'page') return el('span', {class: 'g', html: svg(NAV_ICON[h.pane] || NAV_ICON.other)});
      if (h.k === 'run') return el('span', {class: 'g', html: svg('<path d="M4 12h4l2 6 4-12 2 6h4"/>')});
      const n = window.WBswarm && WBswarm.glyph ? WBswarm.glyph(h.state || 'idle') : null;
      return n ? el('span', {class: 'g'}, n) : el('span', {class: 'g'});
    };
    function go(h) {
      input.value = ''; paint(); input.blur();
      if (h.k === 'page') return H.goTo(h.pane);
      if (h.k === 'run') {
        try { localStorage.setItem('wb.runs.focus', JSON.stringify({run: h.run, at: Date.now()})); } catch (_) {}
        return H.goTo('runs');
      }
      if (h.k === 'past') return H.openPast(h);
      return H.openAgent(h.key, h.project, h.url);
    }
    function paint() {
      const q = input.value.trim().toLowerCase(), r = wrap.getBoundingClientRect(), bar = H.header.getBoundingClientRect();
      const match = x => x.w && x.w.toLowerCase().includes(q);
      hits = q ? uniq([...pages().filter(match), ...live.filter(match)])
        .sort((a, b) => a.w.toLowerCase().indexOf(q) - b.w.toLowerCase().indexOf(q)).concat(uniq(past)) : [];
      sel = Math.min(sel, Math.max(0, hits.length - 1));
      wrap.dataset.open = q ? '1' : '';
      const wide = q ? Math.max(180, Math.min(760, bar.right - r.left - 48)) + 'px' : '';
      box.style.width = wide;
      res.style.width = wide;
      count.textContent = q ? hits.length + (hits.length === 1 ? ' hit' : ' hits') : '';
      const v = q ? veil() : document.querySelector('.sx-veil');
      if (v) { v.style.top = bar.bottom + 'px'; v.classList.toggle('on', !!q); }
      res.replaceChildren(...hits.slice(0, MAX_HITS).map((h, n) => el('button', {class: 'row', type: 'button', style: {'--n': n}, 'aria-selected': n === sel ? 'true' : 'false',
        'data-kind': h.k, onpointerdown: e => { e.preventDefault(); go(h); }},
        glyph(h), el('span', {class: 'w', title: h.snippet || h.w}, ...mark(h.w, q)), el('span', {class: 'k'}, h.k === 'past' ? 'chat' : h.k))));
    }
    function findPast(q) {
      clearTimeout(timer);
      const mine = ++seq;
      past = [];
      if (!q || (window.WB && WB.guest)) return;
      timer = setTimeout(async () => {
        let r = null;
        try { r = await H.get('/api/agent/find', {key: 'wb-head-find', q, auto: 0}); } catch (_) {}
        if (mine !== seq || !input.value.trim()) return;
        past = ((r && r.hits) || []).map(p => ({w: p.title || p.first || p.id, k: 'past', id: p.id, provider: p.provider, snippet: p.snippet}));
        paint();
      }, FIND_MS);
    }
    box.addEventListener('pointerdown', e => { if (e.target !== input) { e.preventDefault(); input.focus(); } });
    input.addEventListener('focus', async () => { live = await liveItems(); if (input.value.trim()) paint(); });
    input.addEventListener('input', () => { sel = 0; paint(); findPast(input.value.trim()); });
    input.addEventListener('blur', () => { clearTimeout(timer); input.value = ''; seq++; past = []; paint(); });
    input.addEventListener('keydown', e => {
      e.stopPropagation();
      if (e.key === 'Escape') { input.value = ''; paint(); input.blur(); }
      else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        sel = Math.max(0, Math.min(Math.min(hits.length, MAX_HITS) - 1, sel + (e.key === 'ArrowDown' ? 1 : -1)));
        [...res.children].forEach((c, n) => c.setAttribute('aria-selected', n === sel ? 'true' : 'false'));
      } else if (e.key === 'Enter' && hits[sel]) { e.preventDefault(); go(hits[sel]); }
    });
    window.addEventListener('keydown', e => {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'k' && wrap.offsetParent) { e.preventDefault(); input.focus(); }
    });
    return wrap;
  }
  /* ---- the nav ---- */
  function navButton(p, onclick) {
    const _el = (S.hooks && S.hooks.el) || (window.WB && WB.el);
    const b = _el('button', {class: 'hb-nav', 'data-pane': p.id, title: (p.hint || p.title) + ' · shift+click to pop out', 'aria-label': p.title, onclick,
      html: svg(NAV_ICON[p.id] || NAV_ICON.other)});   // icons alone, full size, the name on hover ("i dont want text just make it icons but full size")
    return b;
  }
  /* ---- global agents & runs pills + dropdowns in the top header (desktop & mobile) ---- */
  function _hooks() {
    return S.hooks || (window.WB ? {el: WB.el, get: WB.get, post: WB.post, header: document.querySelector('header'), goTo: p => WB.goTo && WB.goTo(p)} : null);
  }
  const _dur = s => s == null ? '' : s < 90 ? Math.round(s) + 's' : s < 5400 ? Math.round(s / 60) + 'm'
    : s < 172800 ? (s / 3600).toFixed(1) + 'h' : Math.round(s / 86400) + 'd';
  function makeGlobalPill(kind, mobile) {
    const H = _hooks(), el = H.el;
    const isAg = kind === 'agents';
    const b = el('button', {
      type: 'button',
      id: isAg ? (mobile ? 'wbAgentsMob' : 'wbAgents') : (mobile ? 'wbRunsMob' : 'wbRuns'),
      class: 'hb-pill hb-' + kind + (mobile ? ' hb-mob' : '') + ' zero',
      'aria-expanded': 'false', 'aria-haspopup': 'dialog',
      title: isAg ? 'Fleet activity (local, cloud & queued)' : 'Global active runs',
      onclick: e => toggleGlobalDrop(kind, e.currentTarget),
    },
      el('span', {class: 'hb-pic', html: svg(isAg ? NAV_ICON.swarm : NAV_ICON.runs)}),
      el('b', {}, '0'),
      el('span', {class: 'wd'}, kind),
      isAg ? el('span', {class: 'hb-sub hb-sub-cloud', hidden: true}) : null,
      isAg ? el('span', {class: 'hb-sub hb-sub-q', hidden: true}) : null,
      isAg ? el('span', {class: 'hb-sub hb-sub-slow', hidden: true}) : null);
    (isAg ? S.g.agentsBtns : S.g.runsBtns).push(b);
    return b;
  }
  function paintGlobalCounts(d) {
    if (!d) return;
    const ac = Number(d.agents_count) || 0, rc = Number(d.runs_count) || 0;
    const qc = Number(d.agents_queued) || 0, cc = Number(d.agents_cloud) || 0, sx = Number(d.agents_slowdown) || 1;
    S.g.agents = ac; S.g.runs = rc;
    S.g.agentsBtns = S.g.agentsBtns.filter(b => b.isConnected);
    S.g.runsBtns = S.g.runsBtns.filter(b => b.isConnected);
    const localC = Math.max(0, ac - cc);
    const tipParts = [];
    if (localC) tipParts.push(`${localC} local`);
    if (cc) tipParts.push(`${cc} cloud`);
    if (qc) tipParts.push(`${qc} queued`);
    if (sx >= 1.2) tipParts.push(`~${sx.toFixed(1)}× tool slowdown`);
    const agTip = (ac || qc || sx >= 1.2) ? `Fleet: ${tipParts.join(' · ')} — click for live overview` : 'No agents working right now';
    for (const b of S.g.agentsBtns) {
      b.classList.toggle('zero', ac === 0 && qc === 0 && sx < 1.2);
      const num = b.querySelector('b'), wd = b.querySelector('.wd');
      if (num && num.textContent !== String(ac)) num.textContent = String(ac);
      if (wd) wd.textContent = ac > 0 ? 'active' : (qc > 0 ? 'queued' : 'agents');
      const ce = b.querySelector('.hb-sub-cloud'), qe = b.querySelector('.hb-sub-q'), se = b.querySelector('.hb-sub-slow');
      if (ce) { ce.hidden = !cc; ce.textContent = cc ? `☁${cc}` : ''; }
      if (qe) { qe.hidden = !qc; qe.textContent = qc ? `+${qc}q` : ''; }
      if (se) { se.hidden = sx < 1.2; se.textContent = sx >= 1.2 ? `${sx.toFixed(1)}×` : ''; se.classList.toggle('hot', sx >= 1.8); }
      b.title = agTip;
    }
    for (const b of S.g.runsBtns) {
      b.classList.toggle('zero', rc === 0);
      const num = b.querySelector('b'), wd = b.querySelector('.wd');
      if (num && num.textContent !== String(rc)) num.textContent = String(rc);
      if (wd) wd.textContent = rc === 1 ? 'run' : 'runs';
      b.title = rc ? `${rc} active ${rc === 1 ? 'run' : 'runs'} — click to view` : 'No active runs right now';
    }
  }
  function ensureGlobalPulse() {
    if (S.g.sub || (window.WB && WB.guest)) return;
    S.g.sub = true;
    pulseApi.on('agents_count', paintGlobalCounts, {fireInitial: true});
    pulseApi.on('agents_queued', paintGlobalCounts, {fireInitial: false});
    pulseApi.on('agents_cloud', paintGlobalCounts, {fireInitial: false});
    pulseApi.on('agents_slowdown', paintGlobalCounts, {fireInitial: false});
    pulseApi.on('runs_count', paintGlobalCounts, {fireInitial: true});
  }
  let phoneGmAt = 0;
  function mountPhonePills(tools) {
    if (!tools) return;
    if (!(window.WB && WB.guest)) {
      ensureGlobalPulse();
      if (pulseApi.last()) paintGlobalCounts(pulseApi.last());
    }
    if (!S.gemini) {
      try { const c = JSON.parse(localStorage.getItem('wb.gemini.bars') || 'null'); if (c && c.d) S.gemini = c.d; } catch (_) {}
    }
    paintPhone();
    const H = _hooks();
    if (H && H.get && Date.now() - phoneGmAt > 120000) {
      phoneGmAt = Date.now();
      H.get('/api/gemini_usage/bar', null, {quiet: true}).then(d => {
        if (d && (d.ok || (d.lent && d.lent.ok))) { S.gemini = d; paintPhone(); }
      }).catch(() => {});
    }
  }
  function closeGlobalDrop() {
    const G = S.g;
    if (!G.drop) return;
    if (G.off) { G.off(); G.off = null; }
    G.seq++;
    G.drop.remove(); G.drop = null; G.kind = null;
    for (const b of [...G.agentsBtns, ...G.runsBtns]) b.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', G.outside, true);
    document.removeEventListener('keydown', G.key);
  }
  function placeGlobalDrop(drop, anchor) {
    const r = anchor.getBoundingClientRect();
    drop.style.top = Math.max(40, r.bottom + 5) + 'px';
    if (innerWidth <= 760) {
      drop.style.left = '8px';
      drop.style.right = '8px';
    } else {
      drop.style.right = '';
      const w = drop.offsetWidth || 440;
      drop.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + 'px';
    }
  }
  async function renderGlobalAgents(drop, anchor) {
    const H = _hooks(), el = H.el, G = S.g, my = ++G.seq;
    let data = null;
    try { data = await H.get('/api/agents/global'); } catch (_) {}
    if (G.drop !== drop || my !== G.seq) return;
    const openAll = () => { closeGlobalDrop(); H.goTo('swarm'); };
    const openChat = row => {
      if (row.synthetic) return;
      if (!row.url && row.ext_url) { window.open(row.ext_url, '_blank', 'noopener'); return; }
      closeGlobalDrop();
      if ((row.lane === 'local' || row.parent_key) && H.openAgent) return H.openAgent(row.lane === 'local' ? row.key : row.parent_key, row.project, row.url);
      if (window.WBphone && document.documentElement.classList.contains('phone-shell')) {
        if (!WBphone.goTo(row.parent_key || row.key)) WB.goTo('agent', row.project || WB.project);
        return;
      }
      if (row.url) location.hash = row.url.replace(/^\/?#/, ''); else H.goTo('agent');
    };
    const cancelRow = async (row, btn) => {
      btn.disabled = true; btn.textContent = '…';
      try { const r = await H.post('/api/agents/cancel', {kind: row.cancel_kind || 'worker', id: row.cancel_id || row.key, key: row.key}); if (r && r.ok === false) window.WB?.toast?.(`Cancel failed: ${r.error || 'refused'}`); pulseApi.kick(); } catch (e) { window.WB?.toast?.(`Cancel failed: ${e.message || e}`); }
      if (G.drop === drop) renderGlobalAgents(drop, anchor);
    };
    const c = (data && data.counts) || {}, groups = (data && data.groups) || [], solo = (data && data.standalone) || [], idle = (data && data.idle) || [];
    const filter = G.filter === 'active' ? 'active' : 'all', totalPanes = c.total_panes || (groups.length + solo.length + idle.length);
    const chips = [c.working && el('span', {class: 'ga-chip st-active'}, `${c.working} active`),
      c.cloud_running && el('span', {class: 'ga-chip st-cloud'}, `☁ ${c.cloud_running} cloud`),
      c.laptop_running && el('span', {class: 'ga-chip st-laptop'}, `${c.laptop_running} laptop`),
      c.queued && el('span', {class: 'ga-chip st-queued'}, `${c.queued} queued`),
      c.idle_panes && el('span', {class: 'ga-chip st-idle'}, `${c.idle_panes} idle`)].filter(Boolean);
    const setFilter = f => { if (G.filter !== f) { G.filter = f; paint(); } };
    const tabs = el('div', {class: 'ga-tabs', role: 'tablist'},
      el('button', {type: 'button', class: 'ga-tab' + (filter === 'all' ? ' on' : ''), role: 'tab', 'aria-selected': String(filter === 'all'), onclick: () => setFilter('all')}, `All (${totalPanes})`),
      el('button', {type: 'button', class: 'ga-tab' + (filter === 'active' ? ' on' : ''), role: 'tab', 'aria-selected': String(filter === 'active'), onclick: () => setFilter('active')}, `Active (${groups.length + solo.length})`));
    const head = el('div', {class: 'hb-drop-h ga-head'}, el('b', {}, 'Fleet'), chips.length ? el('div', {class: 'ga-chips'}, ...chips) : null, tabs,
      el('span', {class: 'grow'}), el('button', {type: 'button', class: 'hb-drop-link', onclick: openAll}, 'Full page ›'));
    const provs = (data && data.providers) || [];
    const ld = data && data.load;
    const loadBar = ld ? (() => {
      const sx = Number(ld.slowdown_x || 1), st = ld.status || 'ok';
      const bits = [ld.cpu_wait_pct != null ? `CPU wait ${ld.cpu_wait_pct}%` : '', ld.io_wait_pct >= 2 ? `IO wait ${ld.io_wait_pct}%` : '',
        ld.mem_wait_pct >= 1 ? `RAM stall ${ld.mem_wait_pct}%` : '',
        ld.ram_total_gb ? `RAM ${ld.ram_used_gb ?? '?'}/${ld.ram_total_gb} GB` : '',
        ld.agent_procs != null ? `${ld.agent_procs} agent procs (${ld.agent_rss_gb ?? 0} GB)` : '',
        ld.load1 != null ? `load ${ld.load1}/${ld.ncpu || '?'}` : ''].filter(Boolean);
      return el('div', {class: 'ga-load st-' + st, title: 'Measured host contention slowing local tool calls (Linux CPU/RAM/IO PSI)'},
        el('i', {class: 'ga-ldot', 'aria-hidden': 'true'}),
        el('b', {}, sx >= 1.2 ? `Tool calls ~${sx.toFixed(1)}× slower` : 'Tool speed 1.0× (smooth)'),
        el('span', {}, bits.join(' · ')));
    })() : null;
    const provBar = (provs.length || loadBar) ? el('div', {class: 'ga-provs'}, ...provs.map(p => {
      const pct = p.pct_5h != null && p.pct_week != null ? `5h ${Math.round(p.pct_5h)}% · wk ${Math.round(p.pct_week)}%` : p.pct_used != null ? `${Math.round(p.pct_used)}%` : (p.status || '–');
      return el('button', {type: 'button', class: 'ga-prov st-' + (p.status || 'healthy'),
        title: `${p.label || ''}${p.reset_in ? ' · resets ' + p.reset_in : ''}${p.burn_rate ? ' · ' + p.burn_rate : ''} — open Usage`,
        onclick: () => { closeGlobalDrop(); H.goTo('quota'); }}, el('i', {class: 'ga-pdot', 'aria-hidden': 'true'}), el('span', {}, p.label || ''), el('b', {}, pct));
    }), loadBar) : null;
    const laneTag = r => r.lane === 'cloud' ? el('span', {class: 'ga-lane lane-cloud'}, r.finished ? (r.word || 'done').toUpperCase() : 'CLOUD')
      : r.lane === 'queued' ? el('span', {class: 'ga-lane lane-queued'}, `QUEUED${r.queue_pos ? ' #' + r.queue_pos : ''}`)
      : r.lane === 'laptop' ? el('span', {class: 'ga-lane lane-laptop'}, 'LAPTOP')
      : r.finished ? el('span', {class: 'ga-lane lane-done'}, (r.state || 'done').toUpperCase())
      : (r.is_worker ? el('span', {class: 'ga-lane lane-local'}, 'LOCAL') : null);
    const chokeBadge = ch => {
      if (!ch || !ch.gear) return null;
      const g = ch.gear[0].toUpperCase() + ch.gear.slice(1);
      const spent = Number(ch.spent_pct || 0).toFixed(1), soft = Math.round(Number(ch.soft_pct || 12)), hard = Math.round(Number(ch.hard_pct || 18));
      const tip = `Project choke (${g}): ${spent}% / ${soft}% soft (${hard}% hard) · the owner 5h ${Math.round(ch.owner_5h || 0)}% / wk ${Math.round(ch.owner_wk || 0)}% (reserve ${Math.round(ch.owner_reserve_pct || 25)}%)`
        + (ch.ringfence_scarce ? ' · scarce ring-fenced' : '')
        + (ch.spill_to_account ? ` · spill→${ch.spill_to_account} ${ch.spill_available ? 'ready' : 'full'}` : '')
        + (ch.reason ? ` · ${ch.reason}` : '');
      const cap = ch.model_cap ? ` · ${ch.model_cap}` : '', mw = ch.max_workers != null ? ` · ${ch.max_workers}w` : '';
      return el('span', {class: 'ga-choke gear-' + ch.gear, title: tip}, `Choke: ${g} · ${spent}/${soft}%${cap}${mw}`);
    };
    const rowEl = (r, isSub) => {
      const st = r.state || 'idle';
      const extBtn = r.ext_url ? el('a', {class: 'ga-ext', href: r.ext_url, target: '_blank', rel: 'noopener', title: 'Open live Claude Cloud session', onclick: e => e.stopPropagation()}, '↗') : null;
      const stopBtn = r.cancel_kind ? el('button', {type: 'button', class: 'ga-stop',
        title: r.cancel_kind === 'queued' ? 'Cancel queued worker' : (r.cancel_kind === 'cloud' ? 'Dismiss cloud run' : 'Stop worker'),
        onclick: e => { e.stopPropagation(); cancelRow(r, e.currentTarget); }}, r.cancel_kind === 'worker' ? 'Stop' : 'Cancel') : null;
      return el('div', {
        class: 'ga-row' + (isSub ? ' ga-wrow' : '') + (r.finished ? ' ga-done' : '') + (r.synthetic ? ' ga-syn' : ''),
        role: r.synthetic ? null : 'button', tabindex: r.synthetic ? null : '0', 'data-agent-key': r.key,
        onclick: r.synthetic ? null : () => openChat(r),
        onkeydown: r.synthetic ? null : e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openChat(r); } },
      },
        el('i', {class: 'ga-dot st-' + st, 'aria-hidden': 'true'}),
        el('div', {class: 'ga-main'},
          el('div', {class: 'ga-top'},
            el('span', {class: 'ga-name'}, r.name || r.key), laneTag(r),
            r.model_label ? el('span', {class: 'ga-badge prov-' + (r.provider || 'generic')}, r.model_label) : null,
            r.pct_week >= 0.1 ? el('span', {class: 'ga-wk', title: `Agent weekly spend: ${r.pct_week.toFixed(1)}% of weekly meter`}, r.pct_week.toFixed(1) + '% wk') : null,
            !isSub ? chokeBadge(r.choke) : null,
            r.elapsed_s ? el('span', {class: 'ga-dur'}, _dur(r.elapsed_s)) : null),
          r.step ? el('div', {class: 'ga-step'}, r.step) : null), extBtn, stopBtn);
    };
    const pastDrawer = (ownerKey, list, labelWord) => {
      if (!list || !list.length) return null;
      const open = G.expanded.has(ownerKey);
      const toggle = el('button', {type: 'button', class: 'ga-more' + (open ? ' open' : ''),
        onclick: e => { e.stopPropagation(); if (G.expanded.has(ownerKey)) G.expanded.delete(ownerKey); else G.expanded.add(ownerKey); paint(); }},
        `${open ? '▾' : '▸'} ${list.length} ${labelWord}`);
      return el('div', {class: 'ga-past'}, toggle, open ? el('div', {class: 'ga-past-list'}, ...list.map(w => rowEl(w, true))) : null);
    };
    const paint = () => {
      if (G.drop !== drop) return;
      const f = G.filter === 'active' ? 'active' : 'all';
      tabs.children[0].classList.toggle('on', f === 'all');
      tabs.children[0].setAttribute('aria-selected', String(f === 'all'));
      tabs.children[1].classList.toggle('on', f === 'active');
      tabs.children[1].setAttribute('aria-selected', String(f === 'active'));
      const sections = [], grpCards = [];
      for (const g of groups) {
        const sm = g.summary || {};
        const tally = [sm.local ? `${sm.local} local` : '', sm.cloud ? `${sm.cloud} cloud` : '', sm.laptop ? `${sm.laptop} laptop` : '',
          sm.queued ? `${sm.queued} queued` : '', sm.done ? `${sm.done} done` : ''].filter(Boolean);
        const cardHead = el('div', {
          class: 'ga-card-h' + (g.synthetic ? ' ga-syn' : ''), role: g.synthetic ? null : 'button', tabindex: g.synthetic ? null : '0', 'data-agent-key': g.key,
          onclick: g.synthetic ? null : () => openChat(g),
          onkeydown: g.synthetic ? null : e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openChat(g); } },
        },
          el('i', {class: 'ga-dot st-' + (g.state || 'child'), 'aria-hidden': 'true'}),
          el('span', {class: 'ga-name'}, g.name || g.key),
          g.project && g.project !== 'workspace' ? el('span', {class: 'ga-proj'}, g.project) : null,
          g.dept_pct_week >= 0.1 ? el('span', {class: 'ga-wk ga-wk-dept', title: `Dept weekly: ${g.dept_pct_week.toFixed(1)}% (self ${(g.pct_week || 0).toFixed(1)}% + workers ${(g.kids_pct_week || 0).toFixed(1)}%)`}, g.dept_pct_week.toFixed(1) + '% wk') : null,
          chokeBadge(g.choke),
          tally.length ? el('span', {class: 'ga-tally'}, tally.join(' · ')) : null,
          g.model_label ? el('span', {class: 'ga-badge prov-' + (g.provider || 'generic')}, g.model_label) : null);
        grpCards.push(el('div', {class: 'ga-card'}, cardHead, ...(g.workers || []).map(w => rowEl(w, true)),
          f === 'all' ? pastDrawer(g.key, g.past_workers, 'finished') : null));
      }
      if (grpCards.length) sections.push(el('div', {class: 'ga-grid'}, ...grpCards));
      if (solo.length) {
        sections.push(el('div', {class: 'ga-sec'}, el('div', {class: 'ga-sec-t'}, 'Active chats'),
          el('div', {class: 'ga-grid'}, ...solo.map(s => el('div', {class: 'ga-solo-wrap'}, rowEl(s, false), f === 'all' ? pastDrawer(s.key, s.past_workers, 'finished') : null)))));
      }
      if (f === 'all' && idle.length) {
        sections.push(el('div', {class: 'ga-sec'}, el('div', {class: 'ga-sec-t'}, `Idle & resting (${idle.length})`),
          el('div', {class: 'ga-grid'}, ...idle.map(p => el('div', {class: 'ga-card ga-idle-card'}, rowEl(p, false), pastDrawer(p.key, p.past_workers, p.past_workers && p.past_workers.length === 1 ? 'worker' : 'workers'))))));
      }
      const parts = [c.local_working ? `${c.local_working} local` : '', c.cloud_running ? `${c.cloud_running} cloud` : '',
        c.laptop_running ? `${c.laptop_running} laptop` : '', c.queued ? `${c.queued} queued` : '',
        c.idle_panes ? `${c.idle_panes} idle` : '', c.past_workers ? `${c.past_workers} finished (24h)` : '',
        c.background_runs ? `${c.background_runs} ${c.background_runs === 1 ? 'run' : 'runs'}` : ''].filter(Boolean);
      const body = sections.length ? el('div', {class: 'ga-list'}, ...sections)
        : el('div', {class: 'hb-drop-empty'}, c.idle_panes ? `No active agents (${c.idle_panes} idle — switch to All).` : 'No agents found.');
      const foot = parts.length ? el('div', {class: 'ga-foot'}, parts.join(' · ')) : null;
      drop.replaceChildren(...[head, provBar, body, foot].filter(Boolean));
      placeGlobalDrop(drop, anchor);
    };
    paint();
  }
  function globalRunRow(r) {
    const H = _hooks(), el = H.el;
    const live = r.kind === 'live';
    const frac = r.total > 0 ? Math.max(0, Math.min(1, (r.done || 0) / r.total)) : null;
    const counted = live && r.state === 'running' && frac != null && r.done > 0;
    const st = r.kind === 'lost' || r.kind === 'exited' ? 'lost'
      : live ? ({running: 'run', reporting: 'run', queued: 'queued'}[r.state] || 'stale')
        : ({success: 'ok', failure: 'fail', cancelled: 'stop'}[r.outcome] || 'unknown');
    const glyph = {run: '●', queued: '○', stale: '!', lost: '✕', ok: '✓', fail: '✕', stop: '■', unknown: '?'}[st];
    let right = st === 'run'
      ? (counted ? Math.floor(frac * 100) + '%' + (r.eta_s != null ? ' · ' + _dur(r.eta_s) + ' left' : '') : (r.elapsed_s != null ? _dur(r.elapsed_s) + ' in' : ''))
      : st === 'queued' ? 'queued'
      : st === 'stale' ? (r.age != null ? 'silent ' + _dur(r.age) : 'silent')
      : (r.age != null ? _dur(r.age) + ' ago' : '');
    const row = el('div', {class: 'agent-run st-' + st, role: 'button', tabindex: '0',
      onclick: () => row.classList.toggle('open'),
      onkeydown: e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); row.click(); } }},
      el('span', {class: 'agent-run-g'}, glyph),
      el('span', {class: 'agent-run-t'}, r.name || r.title || r.run),
      r.project ? el('span', {class: 'agent-run-p'}, r.project) : null,
      el('span', {class: 'agent-run-r'}, right));
    if (st === 'run') {
      const fill = el('i');
      if (counted) fill.style.width = (100 * frac).toFixed(1) + '%';
      else row.classList.add('busy');
      row.append(el('span', {class: 'agent-run-bar'}, fill));
    }
    row.append(el('div', {class: 'agent-run-more'},
      r.detail ? el('div', {}, r.detail) : null,
      r.purpose ? el('div', {class: 'faint'}, r.purpose) : null,
      el('div', {class: 'mono faint'}, [r.ident, r.run, r.slurm_job ? 'slurm ' + r.slurm_job : ''].filter(Boolean).join(' · '))));
    return row;
  }
  async function renderGlobalRuns(drop, anchor) {
    const H = _hooks(), el = H.el, G = S.g, my = ++G.seq;
    let d = null;
    try { d = await H.get('/api/runs/glance', {project: 'workspace', sid: '', key: ''}); } catch (_) {}
    if (G.drop !== drop || my !== G.seq) return;
    const openAll = () => { closeGlobalDrop(); H.goTo('runs'); };
    const seen = new Set(), rows = [];
    for (const r of [...((d && d.mine) || []), ...((d && d.other) || [])]) {
      const k = r.run + '|' + (r.attempt_id || '');
      if (seen.has(k)) continue;
      seen.add(k);
      rows.push(r);
    }
    const c = (d && d.counts) || {};
    const note = [c.running ? c.running + ' running' : '', c.queued ? c.queued + ' queued' : ''].filter(Boolean).join(' · ');
    const head = el('div', {class: 'hb-drop-h'},
      el('b', {}, 'Runs'),
      note ? el('span', {class: 'hb-drop-note'}, note) : null,
      el('span', {class: 'grow'}),
      el('button', {type: 'button', class: 'hb-drop-link', onclick: openAll}, 'All runs ›'));
    const body = rows.length
      ? el('div', {class: 'hb-drop-list'}, ...rows.map(globalRunRow))
      : el('div', {class: 'hb-drop-empty'}, 'No active runs right now.');
    drop.replaceChildren(head, body);
    placeGlobalDrop(drop, anchor);
  }
  function toggleGlobalDrop(kind, anchor) {
    const G = S.g, H = _hooks();
    if (!H) return;
    if (G.drop && G.kind === kind) { closeGlobalDrop(); return; }
    closeGlobalDrop();
    closePop();
    const drop = G.drop = H.el('div', {class: 'hb-drop hb-drop-' + kind, role: 'dialog',
      'aria-label': kind === 'agents' ? 'Global agents' : 'Global runs'},
      H.el('div', {class: 'hb-drop-empty'}, 'Loading…'));
    G.kind = kind;
    anchor.setAttribute('aria-expanded', 'true');
    document.body.append(drop);
    placeGlobalDrop(drop, anchor);
    G.outside = e => {
      if (e.button === 3 || e.button === 4) return;
      if (!drop.contains(e.target) && !e.target?.closest?.('#wbAgents,#wbRuns,#wbAgentsMob,#wbRunsMob')) closeGlobalDrop();
    };
    G.key = e => { if (e.key === 'Escape') closeGlobalDrop(); };
    document.addEventListener('pointerdown', G.outside, true);
    document.addEventListener('keydown', G.key);
    const refresh = () => kind === 'agents' ? renderGlobalAgents(drop, anchor) : renderGlobalRuns(drop, anchor);
    G.off = pulseApi.on(kind === 'agents' ? 'agents_rev' : 'runs_rev', refresh);
    refresh();
  }
  /* hooks: el, get, header, goTo(pane), panes(), openAgent(key, project, url), openPast({id, provider}) */
  function mount(hooks) {
    if (S.built) return;
    S.built = true;
    S.hooks = hooks;
    const el = hooks.el, h = hooks.header;
    h.append(buildFind());
    if (!(window.WB && WB.guest)) {
      h.append(makeGlobalPill('agents', false), makeGlobalPill('runs', false));
      ensureGlobalPulse();
    }
    if (window.WBcallrec && !(window.WB && WB.guest) && window.WB?.hasRoute?.('/api/callrec/state') !== false) WBcallrec.mount(hooks);          // the call recorder's button, directly left of the machine chips (static/callrec.js; the owner-only)
    h.append(el('button', {class: 'hb-mach', id: 'wbMach', type: 'button', hidden: true, onclick: e => togglePop(e.currentTarget)}));
    h.append(el('button', {class: 'hb-rate', id: 'wbRate', type: 'button', hidden: true, onclick: e => togglePop(e.currentTarget)}));
    if (!(window.WB && WB.guest)) {
      pollNow();
      setInterval(() => { if (!document.hidden) pollNow(); }, 5000);
      document.addEventListener('visibilitychange', () => { if (!document.hidden) pollNow(); });
    }
  }
  /* Everything the wires want from the bar, so the two can never disagree */
  window.WBhead = {mount, mountPhonePills, makeGlobalPill, toggleGlobalDrop, closeGlobalDrop, navButton, weekBit, geminiBit, clearGemini, NOT_IN_NAV, fracHeat, hardHeat, heatVar, burnText, resetText, clamp01, netFrac, netSay, netRate, netWho,
    onNow(fn) { S.listeners.add(fn); return () => S.listeners.delete(fn); }, now: () => S.now, week: () => S.week, leftH};
})();
