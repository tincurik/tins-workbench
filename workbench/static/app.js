/* Workbench shell entry — thin facade & window.WB wiring over static/shell/{dom,api,layout,tabs}.js. */
const WB = (() => {
  'use strict';

  const S = window.__WBshell;
  const {
    LS, state, el, $, $$, css, clear, selecting, fmt, ago, ICON, themeIcon, themeNow, applyTheme, cycleTheme,
    menu, ZOOMS, zoomable, md, mdFigures, fileLinks,
    WINID, WINSLOT, agentKey, onPhone, http, get, post, fetchBoot, signoff,
    adoptAgent, expectedAgentKey, closeAgentSession,
    eurOf, eurText, billEur, send, bus,
    cueAudio, cueVisual, handleCue, pollCue,
    prefetch, staleCheck, LIVE, liveCheck, liveApply,
    cellProject, activeCell, setProject, setCellProject, mount,
    MAXCELLS, sizesNow, addCell, closeCell, moveCell,
    windowsList, popOut, reopenWindows, askScreens, screens, setZoom, zoomKey, soloWiring,
    paneState, registerPane, goTo, showPane, showAgent, applyRoute,
    TABS, tabName, tabFlush, tabAdopt, tabsBoot, tabsAPI, keys, launchTab,
  } = S;

  let toastT;
  function toast(msg, ms) {
    window.WBact?.act('toast', {text: String(msg).slice(0, 300)});
    const t = $('#toast'); if (!t) return;
    t.textContent = String(msg).slice(0, 240); t.classList.add('on');
    clearTimeout(toastT); toastT = setTimeout(() => t.classList.remove('on'), ms || 2800);
  }
  S.toast = toast;

  /* ── header plan meters (Claude, Gemini, OpenAI) ── */
  const VERDICT = {room: '#2a78d6', track: '#0ca30c', over: '#ec835a', hard: '#d03b3b', early: 'var(--faint)'};
  const VERDICT_WORD = {room: 'have room', track: 'on track', over: 'slow down', hard: 'way over', early: 'too early to tell'};
  const BARS_KEY = 'wb.quota.bars', GEMINI_BARS_KEY = 'wb.gemini.bars', BARS_MAX_AGE = 12 * 3600;
  const METERS = {claude: null, gemini: null, openai: null}, BAR_T = {};
  let barsFails = 0, geminiBarsFails = 0;
  const rearmBar = (k, fn, ms) => { clearTimeout(BAR_T[k]); BAR_T[k] = setTimeout(fn, ms); };
  async function pollBar(k, sel, loadFn, applyFn) {
    clearTimeout(BAR_T[k]);
    if (!$(sel)) return;
    let d = null;
    try { d = await loadFn(); } catch (_) {}
    rearmBar(k, () => pollBar(k, sel, loadFn, applyFn), applyFn(d, {fromPage: false}) || 60000);
  }

  function emitMeter(provider, data, fromPage) {
    METERS[provider] = data;
    try { window.dispatchEvent(new CustomEvent('wb:meters', {detail: {provider, data, source: fromPage ? 'page' : 'header'}})); } catch (_) {}
  }

  function compactUsageBar(label, v) {
    const known = v && Number.isFinite(v.pct), weekly = label.includes('weekly');
    const windowS = v?.window_s || (weekly ? 604800 : 18000);
    const left = v?.resets_at ? Math.max(0, v.resets_at - Date.now() / 1000) : null;
    let status = v?.status, endPct = v?.end_pct;
    if (known && !status) {
      const elapsed = Math.max(windowS - left, 0.000001);
      endPct = left == null ? v.pct : v.pct * (1 + left / elapsed);
      status = left == null ? (v.pct === 0 ? 'room' : 'early')
        : elapsed < Math.max(1800, windowS * 0.06) ? 'early'
        : endPct < 85 ? 'room' : endPct < 115 ? 'track' : endPct < 150 ? 'over' : 'hard';
    }
    const colour = known ? VERDICT[status] || 'var(--faint)' : 'var(--faint)';
    const detail = known && status ? ' · ' + (VERDICT_WORD[status] || status) +
      (endPct == null ? '' : ' · ' + Math.round(endPct * 10) / 10 + '% by reset') : '';
    const pace = known && left != null && left < windowS ? Math.round(v.pct - 100 * (1 - left / windowS)) : null;
    const paceTxt = pace == null ? '' : pace > 0 ? '+' + pace : pace < 0 ? '\u2212' + -pace : '\u00b10';
    const paceWord = pace == null ? '' : ' · ' + (pace > 0 ? pace + ' ahead of an even burn' : pace < 0 ? -pace + ' behind an even burn' : 'on an even burn');
    const remaining = left != null ? (left / (weekly ? 86400 : 3600)).toFixed(1) + (weekly ? 'd' : 'h') : '—';
    const title = label + (known ? ': ' + v.pct + '% used' : ': reading unavailable') +
      (v?.resets_at ? ' · resets ' + new Date(v.resets_at * 1000).toLocaleString() : '') + detail + paceWord +
      (v?.note ? ' · ' + v.note : '');
    return el('span', {class: 'qb', title, role: 'meter', 'aria-label': label,
      'aria-valuemin': 0, 'aria-valuemax': 100, 'aria-valuenow': known ? v.pct : null,
      'aria-valuetext': known ? v.pct + '% used' : 'reading unavailable'},
      el('span', {class: 'qb-l'}, ({'Claude session': 'session', 'Claude weekly Fable': 'week Fable',
        'Claude weekly all models': 'week', 'OpenAI weekly': 'week OAI'})[label] || label),
      el('span', {class: 'qb-p mono', style: {color: colour}}, known ? Math.round(v.pct) + '%' : '—'),
      paceTxt ? el('span', {class: 'qb-pace mono', style: {color: colour}}, paceTxt) : null,
      el('span', {class: 'qb-n mono'}, remaining));
  }

  function quotaRoll(d, nowS) {
    if (!d || !d.simple) return d;
    const rollWin = v => {
      if (!v || !v.resets_at || v.resets_at > nowS) return v;
      return {...v, pct: null, resets_at: null, start: null, elapsed_h: null, left_h: null, rate: null,
        end_pct: null, ratio: null, status: 'unknown', runout_at: null, ended_at: v.resets_at, ended_pct: v.pct};
    };
    const V = d.simple;
    return {...d, simple: {session: rollWin(V.session), week: rollWin(V.week), scoped: (V.scoped || []).map(rollWin)}};
  }
  function openaiRoll(d, nowS) {
    if (!d || !Array.isArray(d.windows)) return d;
    return {...d, windows: d.windows.map(v => (v && v.resets_at && v.resets_at <= nowS) ? {...v, pct: null, rolled: true} : v)};
  }
  function geminiBarFromState(g, nowS) {
    const q = g && g.ok && g.quota ? g.quota : null;
    if (!q) return null;
    if (!q.ok) return {ok: false, error: q.error, busy: !!q.busy};
    const groups = q.groups || [];
    const grp = groups.find(x => /^gemini/i.test(x.name || '')) || groups[0] || null;
    const out = {ok: !!grp, stale: !!q.stale, age: q.age, error: q.error, busy: !!q.busy, t: q.t,
      group: grp && grp.name, source: 'agy /usage'};
    for (const b of (grp && grp.buckets) || []) {
      const k = b.window === '5h' ? 'five' : b.window === 'weekly' ? 'week' : null;
      if (!k) continue;
      const rolled = !!(b.rolled || (b.resets_at && b.resets_at <= nowS));
      out[k] = {used_pct: rolled ? null : b.used_pct, resets_at: b.resets_at, rolled};
    }
    return out;
  }
  function geminiRoll(d, nowS) {
    const rollObj = src => {
      const o = {...src};
      for (const k of ['five', 'week']) {
        if (o[k] && o[k].resets_at && o[k].resets_at <= nowS) o[k] = {...o[k], used_pct: null, rolled: true};
      }
      return o;
    };
    const out = rollObj(d);
    if (out.lent && typeof out.lent === 'object') out.lent = rollObj(out.lent);
    return out;
  }

  function applyOpenaiBars(d, opts = {}) {
    const host = $('#openaiBars');
    if (!host) return;
    const curT = Number(METERS.openai?.at || 0), inT = Number(d?.at || 0);
    if (!opts.fromPage && curT > 0 && inT > 0 && inT < curT) return;
    const rolled = d ? openaiRoll(d, Date.now() / 1000) : null;
    if (rolled) {
      clear(host);
      host.classList.toggle('stale', !!rolled.stale);
      const week = (rolled.windows || []).find(v => v?.id?.startsWith('codex:') && v.window_s === 604800 && !v.rolled);
      host.hidden = !week;
      if (week) host.append(compactUsageBar('OpenAI weekly', week));
      host.title = rolled.error || (state.guest ? 'Limits — click to view weekly limits' : 'Usage — open Ops › Usage');
      emitMeter('openai', rolled, !!opts.fromPage);
    } else {
      host.hidden = !host.childNodes.length;
      host.classList.add('stale');
      host.title = 'OpenAI meter unavailable; retrying';
    }
    host.onclick = () => goTo('quota');
    if (opts.fromPage) rearmBar('openai', openaiBars, 60000);
  }
  const openaiBars = () => pollBar('openai', '#openaiBars', () => http('/api/openai_bridge/usage', {quiet: true}), applyOpenaiBars);

  function applyGeminiBars(d, opts = {}) {
    const host = $('#geminiBars');
    if (!host) return 60000;
    const nowS = Date.now() / 1000;
    let stale = false;
    const answered = !!(d && (d.ok || (d.lent && d.lent.ok)));
    const cleared = !!(d && !answered && (d.empty || (d.scope === 'own' && !d.error)));
    const curT = Number(METERS.gemini?.t || METERS.gemini?.lent?.t || 0), inT = Number(d?.t || d?.lent?.t || 0);
    const lentDropped = !!(METERS.gemini?.lent?.ok && d && d.scope === 'own' && !(d.lent && d.lent.ok));
    if (!opts.fromPage && !cleared && !lentDropped && curT > 0 && inT > 0 && inT < curT) return 60000;
    if (answered) {
      d = geminiRoll(d, nowS);
      geminiBarsFails = 0;
      LS.put(GEMINI_BARS_KEY, {at: nowS, d});
    } else if (cleared) {
      geminiBarsFails = 0;
      LS.del(GEMINI_BARS_KEY);
      clear(host); host.classList.remove('stale'); host.hidden = true;
      if (window.WBhead && WBhead.clearGemini) WBhead.clearGemini();
      emitMeter('gemini', d, !!opts.fromPage);
      if (opts.fromPage) rearmBar('gemini', geminiBars, 60000);
      return 60000;
    } else {
      const c = LS.json(GEMINI_BARS_KEY, null);
      if (c && c.d && nowS - c.at < BARS_MAX_AGE) {
        let cached = c.d;
        if (d && d.scope === 'own' && !d.lent && cached.lent) {
          const {lent: _drop, ...rest} = cached;
          cached = rest;
          if (cached.ok) LS.put(GEMINI_BARS_KEY, {at: c.at, d: cached}); else LS.del(GEMINI_BARS_KEY);
        }
        if (cached.ok || (cached.lent && cached.lent.ok)) {
          d = geminiRoll({...cached, age: (cached.age || 0) + Math.round(nowS - c.at), error: (d && d.error) || cached.error}, nowS);
          stale = true;
        } else if (d && d.scope === 'own' && !d.lent) {
          clear(host); host.classList.remove('stale'); host.hidden = true;
          if (window.WBhead && WBhead.clearGemini) WBhead.clearGemini();
          emitMeter('gemini', d, !!opts.fromPage);
        }
      }
    }
    const show = !!(d && (d.ok || (d.lent && d.lent.ok)));
    if (show && window.WBhead && WBhead.geminiBit) {
      host.replaceChildren(WBhead.geminiBit(d));
      host.classList.toggle('stale', stale || !!(d.ok ? d.stale : d.lent && d.lent.stale));
      host.hidden = false;
      emitMeter('gemini', stale ? {...d, stale: true} : d, !!opts.fromPage);
    } else host.hidden = !host.childNodes.length;
    host.onclick = () => goTo('quota');
    const nextMs = !answered ? Math.min(180000, 60000 * ++geminiBarsFails) : 60000;
    if (opts.fromPage) rearmBar('gemini', geminiBars, nextMs);
    return nextMs;
  }
  const geminiBars = () => pollBar('gemini', '#geminiBars', () => http('/api/gemini_usage/bar', {quiet: true}), applyGeminiBars);

  function applyQuotaBars(d, opts = {}) {
    const host = $('#quotaBars');
    if (!host) return 60000;
    const curT = Number(METERS.claude?.limits?.fetched || 0), inT = Number(d?.limits?.fetched || 0);
    if (!opts.fromPage && curT > 0 && inT > 0 && inT < curT) return 60000;
    const nowS = Date.now() / 1000;
    if (d) d = quotaRoll(d, nowS);
    let V = d && d.simple, stale = false;
    const srvStale = d?.limits?.stale && d.limits.fetched ? d.limits.fetched : 0, srvNote = d?.limits?.stale || '';
    const answered = !!(V && (V.session || V.week || (V.scoped || []).length));
    const pending = !!(d && (d.pending || (d.limits && d.limits.pending)));
    const ps = d && d.provider_status;
    const staleAge = srvStale ? (nowS - srvStale) : 0;
    const isPaused = !!(
      (ps && ps.show_in_header === false) ||
      (!ps && srvStale && staleAge > 6 * 3600) ||
      (!ps && d && d.limits && d.limits.error && !answered)
    );
    if (isPaused) {
      clear(host); host.hidden = true; host.classList.remove('stale');
      if (window.WBhead && WBhead.weekBit) WBhead.weekBit(null);
      emitMeter('claude', {now: (d && d.now) || nowS, limits: d && d.limits, simple: V || {}, pending: false,
        paused: true, provider_status: ps || {status: 'paused', show_in_header: false, reason: (d && d.limits && (d.limits.stale || d.limits.error)) || 'paused'}}, !!opts.fromPage);
      if (opts.fromPage) rearmBar('claude', quotaBars, 300000);
      return 300000;
    }
    if (answered) {
      barsFails = 0;
      LS.put(BARS_KEY, {at: nowS, d: {now: d.now || nowS, limits: d.limits, simple: d.simple, provider_status: ps}});
    } else {
      const c = LS.json(BARS_KEY, null);
      if (c && c.d && nowS - c.at < BARS_MAX_AGE) { d = quotaRoll(c.d, nowS); V = d.simple; stale = c.at; }
    }
    V = V || {};
    clear(host);
    host.append(window.WBhead ? WBhead.weekBit(V.week) : compactUsageBar('Claude weekly all models', V.week));
    host.hidden = false;
    stale = stale || srvStale;
    host.classList.toggle('stale', !!stale);
    host.title = stale
      ? 'last reading ' + Math.round((nowS - stale) / 60) + ' min ago — the meter is not answering right now' + (srvStale && srvNote ? ' (' + srvNote + ')' : '')
      : (state.guest ? 'Limits — click to view weekly limits' : 'usage — open Ops › Usage');
    host.onclick = () => goTo('quota');
    if (answered || (d && d.limits)) emitMeter('claude', {now: (d && d.now) || nowS, limits: d && d.limits, simple: V, pending, paused: false, provider_status: ps}, !!opts.fromPage);
    const nextMs = stale || !answered ? Math.min(180000, 60000 * ++barsFails) : 60000;
    if (opts.fromPage) rearmBar('claude', quotaBars, nextMs);
    return nextMs;
  }
  const quotaBars = () => pollBar('claude', '#quotaBars', () => get('/api/quota/bars'), applyQuotaBars);

  /* ── desktop header & chrome sync ── */
  function syncChrome() {
    const cur = activeCell();
    if (!cur) return;
    $$('#nav button').forEach(b => b.setAttribute('aria-selected', String(b.dataset.pane === cur.pane)));
    const more = $('#nav .phone-more');
    if (more) {
      const opt = !$(`#nav .phone-destination[data-pane="${cur.pane}"]`) &&
        more.querySelector(`option[value="${cur.pane}"]`);
      more.options[0].textContent = opt ? opt.textContent : 'More';
      more.classList.toggle('on', !!opt);
    }
    const ab = $('#addBtn');
    if (ab) ab.disabled = state.cells.length >= MAXCELLS;
    document.title = state.solo
      ? `${(state.panes.find(p => p.id === cur.pane) || {}).title || cur.pane} · ${cellProject(cur)}`
      : tabName() || 'Workbench · ' + cellProject(cur);
    window.dispatchEvent(new CustomEvent('wb:chrome', {detail: {pane: cur.pane, project: cellProject(cur)}}));
  }
  S.syncChrome = syncChrome;

  let headerBuilt = false, desktopHeaderBuilt = false;
  function mountDesktopHeader() {
    if (desktopHeaderBuilt || onPhone()) return;
    desktopHeaderBuilt = true;
    quotaBars(); geminiBars(); openaiBars();
    if (window.WBhead) WBhead.mount({
      el, get, post, header: $('header'), goTo: pane => goTo(pane), panes: () => state.panes,
      openAgent: (key, project, url) => {
        if (matchMedia('(max-width:640px)').matches && window.WBphone && WBphone.goTo && WBphone.goTo(key)) return;
        if (showAgent(key)) return;
        adoptAgent(key, project);
        if (!addCell('agent', project)) { LS.del('wb-agent-adopt'); if (url) window.open(url, '_blank', 'noopener'); }
      },
      openPast: h => {
        LS.put('wb-agent-resume', {sid: h.id, provider: h.provider || '', slot: WINSLOT, at: Date.now()});
        addCell('agent') || goTo('agent');
      },
    });
  }
  function buildHeader() {
    if (headerBuilt) { mountDesktopHeader(); return syncChrome(); }
    headerBuilt = true;
    mountDesktopHeader();
    const nav = $('#nav');
    const navPanes = state.guest
      ? state.panes.filter(p => (!p.hideFromNav || p.id === 'runs') && (p.id === 'swarm' || !(window.WBhead && WBhead.NOT_IN_NAV.has(p.id))))
      : state.panes.filter(p => !p.hideFromNav && !(window.WBhead && WBhead.NOT_IN_NAV.has(p.id)));
    navPanes.forEach(p => {
      const onclick = e => e.shiftKey ? popOut(p.id, cellProject(activeCell())) : mount(p.id);
      nav.append(desktopHeaderBuilt && window.WBhead ? WBhead.navButton(p, onclick)
        : el('button', {'data-pane': p.id, title: (p.hint || p.title) + ' · shift+click to pop out', onclick}, p.title));
    });
    ['agents', 'runs', 'todo'].forEach(id => nav.append(el('button', {
      class: 'phone-destination', 'data-pane': id,
      onclick: () => mount(id)}, {agents: 'Chats', runs: 'Runs', todo: 'Todo'}[id])));
    const more = el('select', {class: 'phone-more', 'aria-label': 'More panes',
      onchange: e => { if (e.target.value) mount(e.target.value); e.target.value = ''; }},
      el('option', {value: ''}, 'More'));
    state.panes.filter(p => !p.hideFromNav && p.id !== 'agent').forEach(p =>
      more.append(el('option', {value: p.id}, p.title)));
    nav.append(more);

    const anchor = $('#shell > header .brand');
    if (anchor && !$('#wtabs')) anchor.after(el('div', {id: 'wtabs', role: 'group', 'aria-label': 'Workbench tab'}));
    if (window.WBtabsUI) WBtabsUI.strip();

    const T = $('#themeBtn');
    T.classList.add('themeBtn');
    T.innerHTML = themeIcon(themeNow());
    T.setAttribute('aria-label', 'theme: ' + themeNow());
    T.onclick = cycleTheme;
    T.hidden = true; T.style.display = 'none';

    const bar = T.parentNode;
    (window.WBhead ? bar : nav).append(el('button', {class: 'icon', id: 'addBtn',
      title: 'add a pane to this window  (Ctrl+\\)', 'aria-label': 'add a pane',
      html: ICON.add, onclick: () => addCell()}));
    if (window.WBletters) bar.insertBefore(Object.assign(WBletters.button('icon lt-btn'), {id: 'lettersBtn'}), T);
  }
  S.buildHeader = buildHeader;

  /* ── boot ── */
  async function boot() {
    const phone = matchMedia('(max-width:760px), (pointer:coarse) and (max-width:1080px)').matches;
    if (phone) prefetch('agent');
    const b = await fetchBoot();
    if (!b) return;
    state.projects = b.projects;
    state.archived = b.archived || [];
    state.panes = b.panes;
    state.guest = b.guest || null;
    state.host = b.host || {};
    state.routes = Array.isArray(b.routes) ? new Set(b.routes) : null;

    if (!phone) await Promise.all(b.panes.map(async p => {
      const t = await prefetch(p.module || p.id);
      if (t != null) state.src[p.id] = t;
    }));

    document.documentElement.setAttribute('data-theme', themeNow());
    state.booted = true;
    const tabbed = await tabsBoot(phone && new URLSearchParams(location.search).get('desktop') !== '1');
    if (tabbed === 'away') return;
    applyRoute(false);
    if (tabbed === 'adopt') tabAdopt();
    else if (TABS.id && !TABS.sig) setTimeout(() => tabFlush(false), 800);

    const z = Number(LS.get(zoomKey(), '1'));
    if (z && z !== 1 && isFinite(z)) setZoom(z, true);
    buildHeader();
    if (state.solo) soloWiring(); else send({t: 'hello'});
    keys();
    launchTab();
    syncChrome();
    window.addEventListener('focus', staleCheck);
    setInterval(staleCheck, 60000);
    liveCheck();
    if (window.WBpulse) window.WBpulse.on('autoreload_rev', liveCheck); else setInterval(liveCheck, 3000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden && !window.WBpulse) liveCheck(); });
    window.addEventListener('blur', () => { if (LIVE.held.size) liveApply(); });
  }

  /* ── public WB API ── */
  const PUB = {
    el, $, $$, css, clear, selecting, get, post, toast, zoomable, md, mdFigures, fmt, ago, LS,
    eurOf, eurText, billEur, paneState, files: fileLinks, signoff,
    onPhone, adoptAgent, expectedAgentKey, closeAgentSession,
    registerPane, mount, setProject, boot, bus,
    cueAudio, cueVisual, handleCue, pollCue,
    askTake: () => null, askSaid: () => {},
    setTheme: t => applyTheme(t), cycleTheme,
    get theme() { return themeNow(); },
    openInEditor(path) { return this.post('/api/open', {path}).then(r => { if (r && !r.error) toast(r.msg || 'opened'); }).catch(() => {}); },
    popOut, screens, askScreens, setZoom, reopenWindows,
    addCell, closeCell, moveCell, goTo, setCellProject,
    showPane, showAgent,
    windows: windowsList,
    get windowId() { return WINID; },
    get windowSlot() { return WINSLOT; },
    get windowKey() { return state.winKey || null; },
    agentKey,
    tabs: tabsAPI,
    menu,
    meters: {
      get() {
        const nowS = Date.now() / 1000;
        let claude = METERS.claude ? quotaRoll(METERS.claude, nowS) : null;
        if (!claude) {
          const c = LS.json(BARS_KEY, null);
          if (c && c.d && nowS - c.at < BARS_MAX_AGE) claude = quotaRoll(c.d, nowS);
        }
        let gemini = METERS.gemini ? geminiRoll(METERS.gemini, nowS) : null;
        if (!gemini) {
          const c = LS.json(GEMINI_BARS_KEY, null);
          if (c && c.d && nowS - c.at < BARS_MAX_AGE) gemini = geminiRoll({...c.d, age: (c.d.age || 0) + Math.round(nowS - c.at)}, nowS);
        }
        const openai = METERS.openai ? openaiRoll(METERS.openai, nowS) : null;
        return {claude, gemini, openai};
      },
      syncClaude(d) { if (d) applyQuotaBars(d, {fromPage: true}); },
      syncGemini(g) {
        if (!g) return;
        const b = g.quota ? geminiBarFromState(g, Date.now() / 1000) : g;
        if (b) applyGeminiBars(b, {fromPage: true});
      },
      syncOpenai(d) { if (d) applyOpenaiBars(d, {fromPage: true}); },
    },
    get solo() { return state.solo; },
    get pinned() { return state.pinned; },
    get project() { return cellProject(activeCell()); },
    get live() { return LIVE.data; },
    get projects() { return state.projects; },
    get panes() { return state.panes; },
    get host() { return state.host || {}; },
    /* a route or pane this server mounted (/api/boot); true until boot says, so nothing is hidden on a guess */
    hasRoute: path => !state.routes || state.routes.has(path),
    hasPane: id => !state.panes || state.panes.some(p => p.id === id),
    get archived() { return state.archived; },
    get guest() { return state.guest; },
    projectMeta() { return [...state.projects, ...state.archived].find(p => p.id === this.project) || {}; },
    diag() {
      return {
        window: WINID, solo: state.solo, pinned: state.pinned, layout: 'row',
        project: cellProject(activeCell()), zoom: state.zoom, mounts: state.mounts,
        order: state.cells.map(c => c.pane), active: state.active,
        zoomers: ZOOMS.size, sizes: sizesNow().slice(),
        cells: state.cells.map(c => ({pane: c.pane, project: c.project, uid: c.uid,
          shown: cellProject(c), mounts: c.mounts, get w() { return c.view.clientWidth; },
          agentKey: c.agentKey || null})),
      };
    },
  };
  if (window.WBpulse) PUB.pulse = window.WBpulse;
  S.PUB = PUB;
  return PUB;
})();
window.WB = WB;
