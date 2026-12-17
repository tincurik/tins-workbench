/* Runs — what is happening, and what happened.
 *
 * One pane for one lifecycle. A run reports progress (a status card), it may
 * stall, it finishes, dashboard/progress.py appends a line with the SAME run
 * id to registry/runs.jsonl, and later you answer it with a verdict. The old
 * split ("Live" vs "Runs") cut that in half and overlapped on the confusing
 * part, so nobody could say which pane held which. Here the join is drawn:
 * every live card can jump to its ledger row and back, and a row whose run is
 * alive right now says so.
 *
 * Two update paths, deliberately unequal:
 *   · /api/runs/state — 2s poll, cheap, ephemeral. It patches text in place
 *     and reconciles the Now grid; it NEVER rebuilds the ledger list.
 *   · /api/runs/list  — the ledger, fetched on demand and re-fetched only when
 *     the poll reports the file's stamp moved (a run finished, or a verdict
 *     was appended).
 *
 * Scroll discipline: this pane repaints twice a second and is meant to sit
 * open on a second monitor. append() on a node that is already a child
 * detaches and re-inserts it, which defeats the browser's scroll anchoring and
 * yanks the reader's position back up. So: nodes are keyed and moved only when
 * their position is genuinely wrong, textContent is written only when it
 * actually differs, and the one path that does rebuild the list restores
 * scrollTop on the .paneview around it.
 */
WB.registerPane('runs', (() => {
  const el = WB.el;
  const C = k => WB.css(k);
  // A receipt link is written by an agent into a local card: only http(s) or a path on this server becomes an href, never javascript: / data:.
  const safeHref = u => (typeof u === 'string' && /^(https?:\/\/|\/(?![\/\\]))/i.test(u.trim())) ? u.trim() : null;
  const S = {
    timer: null, dead: false, inflight: false, flash: null,
    live: null,            // last /api/runs/state
    data: null,            // last /api/runs/list
    stamp: null,           // ledger stamp the list was fetched at
    f: {q: '', verdict: 'any', day: '', since: '', until: '', sort: 'recent',
        fresh: false, unrecorded: false, limit: 150},
    editing: null, draft: {},
    ui: null,
    cards: new Map(),      // key -> live card node (inside an opened rail row)
    rails: new Map(),      // key -> rail row
    rows: new Map(),       // run id -> ledger row node
    openCats: new Set(),   // past-run categories the reader opened (kept across repaints)
    openRows: new Set(),   // phone: past runs opened to their full row
    phone: false, mq: null, onMq: null,
    focus: null,           // {run, tries}: a card another pane asked for (takeFocus)
  };
  // Past runs and the categories opened in it persist (workbench/CLAUDE.md "A switched setting stays switched";
  // test/probe_user_journey.py found them shut again after a reload or a pane switch, 24-10).
  try { S.elseOpen = localStorage.getItem('wb.runs.phoneElse') === '1'; } catch (_) {}
  const FOLDS_KEY = 'wb.runs.folds';
  try {
    const f = JSON.parse(localStorage.getItem(FOLDS_KEY) || 'null');
    if (f) { S.pastOpen = !!f.past; S.openCats = new Set(f.cats || []); }
  } catch (_) {}
  const keepFolds = () => {
    if (filterSummary()) return;           // a filter opens everything for its own view; that is not the owner's choice
    try { localStorage.setItem(FOLDS_KEY, JSON.stringify({past: !!S.pastOpen, cats: [...S.openCats]})); } catch (_) {}
  };

  const PHONE_Q = '(max-width:760px), (pointer:coarse) and (max-width:1080px)';
  // Pane-owned phone CSS: app.css and phone.css belong to other work.
  const PHONE_CSS = `
@media (max-width:760px),(pointer:coarse) and (max-width:1080px){
  .runs-phone .rph-card{display:flex;flex-direction:column;gap:6px}
  .rph-headrow{display:flex;align-items:flex-start;gap:8px}
  .rph-title{flex:1;min-width:0;font-weight:650;font-size:15px;line-height:1.35}
  .rph-track{height:12px;border-radius:6px;background:var(--sunk);border:1px solid var(--hair);
    overflow:hidden;margin:6px 0 2px}
  .rph-fill{height:100%;width:0;border-radius:6px;transition:width 1.2s ease}
  .rph-nums{font-size:13.5px;font-weight:600}
  .rph-detail{font-size:13.5px;color:var(--dim);overflow-wrap:anywhere}
  .rph-foot{display:flex;justify-content:flex-end;margin-top:4px}
  .rph-meta{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
  .runs-phone .rph-tap{display:inline-flex;align-items:center;justify-content:center;
    min-height:44px;min-width:44px;padding:0 12px;font-size:13px}
  .paneview .rph-hide{flex:0 0 44px;width:44px;height:44px;min-height:44px;padding:0;margin:-10px -8px 0 0;
    background:none;border:0;color:var(--faint);font-size:22px;line-height:1}
  .paneview .runs-stop.rph-stop{min-height:48px;height:48px;min-width:104px;padding:0 18px;
    font-size:15px;font-weight:650;line-height:1;border-radius:8px;
    color:var(--loss);background:none;border:1px solid var(--loss)}
  .paneview .runs-stop.rph-stop.armed{color:#fff;background:var(--loss)}
  .rph-row{border-top:1px solid var(--hair)}
  .rph-row:first-child{border-top:0}
  .paneview .rph-line{display:flex;align-items:center;gap:10px;width:100%;min-height:48px;
    padding:0 4px;margin:0;background:none;border:0;border-radius:0;text-align:left;
    color:var(--ink);font:inherit;font-size:14px}
  .rph-dot{flex:0 0 10px;height:10px;border-radius:50%}
  .rph-name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .paneview .rph-age{flex:0 0 auto;color:var(--faint);font-size:12.5px !important}
  .rph-host{flex:0 1 auto;min-width:0;max-width:38%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
    color:var(--dim);font-size:12.5px;padding:1px 7px;border:1px solid var(--hair);border-radius:9px}
  .runs-phone .rph-more{padding:0 4px 12px 24px!important;border-top:0!important}
  .runs-phone .rph-more[hidden]{display:none}
  .runs-phone .rph-chatdone{margin:0 0 10px}
  .runs-phone .rph-none{padding:6px 4px 10px;font-size:13.5px;color:var(--faint)}
  .paneview .rph-else{display:flex;align-items:center;gap:10px;width:100%;min-height:48px;margin:4px 0 8px;padding:0 4px;
    background:none;border:0;border-top:1px solid var(--hair);border-radius:0;color:var(--faint);font:inherit;
    font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;text-align:left}
  .runs-phone .rph-elsen{font-size:13px;font-weight:400;letter-spacing:0;text-transform:none;color:var(--dim)}
  .runs-phone .rph-else[aria-expanded=true] .rph-chev{transform:rotate(180deg)}
}
`;

  /* ── formatting ── */
  const setText = (n, v) => {
    v = (v === null || v === undefined) ? '' : String(v);
    if (n.textContent !== v) n.textContent = v;
  };
  const show = (n, on) => { const v = on ? '' : 'none';
    if (n.style.display !== v) n.style.display = v; };
  const esc = t => String(t == null ? '' : t)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const fmtAge = s => {
    if (s == null || !isFinite(s)) return '';
    s = Math.max(0, s);
    return s < 90 ? Math.round(s) + 's ago'
      : s < 5400 ? Math.round(s / 60) + 'm ago'
        : s < 172800 ? Math.round(s / 3600) + 'h ago'
          : Math.round(s / 86400) + 'd ago';
  };
  const shortRun = id => {
    id = String(id || '');
    const p = (WB.project || '') + '-';
    return id.startsWith(p) ? id.slice(p.length) : id;
  };
  const num = v => (v === null || v === undefined || !isFinite(v)) ? '—'
    : (Math.abs(Number(v) - Math.round(v)) < 1e-9 ? WB.fmt.n(Math.round(v)) : Number(v).toFixed(2));

  const runKey = r => JSON.stringify([r.remote_host_id || '', r.run, r.attempt_id || '']);
  const stateLabel = r => ({success: '✓ SUCCEEDED', failure: '✕ FAILED',
    cancelled: '■ CANCELLED', unknown: 'FINISHED · OUTCOME UNKNOWN',
    finished_unknown: 'FINISHED · OUTCOME UNKNOWN', exited: 'PROCESS EXITED',
    stale: '⚠ HEARTBEAT STALE', unverified: 'PROCESS UNVERIFIED',
    disconnected: 'DISCONNECTED', reporting: 'REMOTE REPORTING', queued: '○ QUEUED',
    running: 'RUNNING'}[r.state || r.outcome] || 'OUTCOME UNKNOWN');
  const stateColor = r => r.outcome === 'success' ? C('--gain')
    : r.outcome === 'failure' || r.state === 'exited' ? C('--loss')
      : ['running', 'reporting'].includes(r.state) ? C('--b') : C('--faint');

  /* percent: wall-time based when we have a total estimate, because unit
     counts lie across stages and checkpoints while elapsed time does not.
     Identical to the 8377 dashboard's rule, on purpose. */
  const pctOf = r =>
    r.outcome === 'success' ? 100
      : r.est_total_s > 0 ? Math.min(99, Math.round(100 * r.elapsed_s / r.est_total_s))
        : Math.min(99, Math.round(100 * (r.done || 0) / (r.total || 1)));

  const timingOf = r => {
    if (r.remote_host_id) return 'received';
    if (r.finished) return 'took ' + WB.fmt.dur(r.elapsed_s);
    if (r.est_total_s !== null && r.est_total_s !== undefined)
      return WB.fmt.dur(r.elapsed_s) + ' of ~' + WB.fmt.dur(r.est_total_s) +
        (r.eta_s !== null && r.eta_s !== undefined
          ? ' · ' + WB.fmt.dur(r.eta_s) + ' left' : '');
    return r.elapsed_s > 0 ? WB.fmt.dur(r.elapsed_s) + ' in' : '';
  };

  /* ── the join, made clickable in both directions ── */
  function flash(node, ms) {
    clearTimeout(S.flash);
    node.style.outline = '2px solid ' + C('--accent');
    node.style.outlineOffset = '2px';
    S.flash = setTimeout(() => {
      node.style.outline = ''; node.style.outlineOffset = '';
    }, ms || 1400);
  }
  function jumpTo(n, missMsg, ms) {
    if (!n) return WB.toast(missMsg);
    // past runs sit in collapsed sections: open every one around the target first
    for (let p = n.parentElement; p; p = p.parentElement) if (p.tagName === 'DETAILS') p.open = true;
    n.scrollIntoView({block: 'center', behavior: 'smooth'});
    flash(n, ms);
  }
  // a live run lives in the Now rail (S.rails) or legacy card map (S.cards)
  const nowCard = run => S.rails.get('a:' + run) || S.rails.get('e:' + run) || S.cards.get('a:' + run) || S.cards.get('e:' + run);

  /* One card asked for from another pane (2026-10-06; Ops › Agents "run ↗"
     landed on the top of Runs). The caller parks {run, at} under FOCUS_KEY
     and goes to Runs; the pane takes it once, at mount, and jumps to that
     run: the live card first, else its ledger row. A card not painted yet is
     tried again on the next few polls before saying so. */
  const FOCUS_KEY = 'wb.runs.focus';
  function takeFocus() {
    try {
      const f = JSON.parse(localStorage.getItem(FOCUS_KEY) || 'null');
      localStorage.removeItem(FOCUS_KEY);
      if (f && f.run && Date.now() - (f.at || 0) < 60000) S.focus = {run: String(f.run), tries: 0};
    } catch (_) {}
  }
  function findRun(run) {
    for (const m of [S.rails, S.cards, S.rows])
      for (const [k, n] of m) {
        const i = k.indexOf('[');
        if (i < 0) continue;
        try { if (JSON.parse(k.slice(i))[1] === run) return n; } catch (_) {}
      }
    return null;
  }
  function applyFocus() {
    if (!S.focus) return;
    const n = findRun(S.focus.run);
    if (!n && ++S.focus.tries <= 3) return;
    if (n && n._open) n._open();
    const run = S.focus.run;
    S.focus = null;
    // longer than a jump inside the pane: the phone's smooth scroll eats ~1 s of it
    jumpTo(n, 'run ' + run + ' is not shown here', 2600);
  }
  async function hideRun(card) {
    const r = await WB.post('/api/runs/hide', {run: card.run,
      attempt_id: card.attempt_id, remote_host_id: card.remote_host_id}).catch(() => null);
    if (S.dead || !r || r.error) return;
    S.stamp = null;                // force the ledger to refetch
    await refresh();
  }

  /* Stop: ends the process this run reported itself from. Two clicks, never
     one — it ends somebody's work, and the pane will not infer that from a
     stray click (DESIGN.md 4: the destructive action must be deliberate).
     Every long run here is checkpointed by convention, so a stop costs one
     stage (user, 2026-09-05: "i need to be able to stop runs from lab/runs").
     `say` is the button's words at rest, armed and acting; the phone card
     uses bigger ones on a bigger button. */
  function stopButton(r, cls, say) {
    const [rest, sure, acting] = say || ['stop', 'sure?', 'stopping'];
    let armed = false, armT = null;
    const stop = el('button', {class: cls, title: 'stop this run',
      onclick: async e => {
        e.stopPropagation();
        if (!armed) {
          armed = true; stop.textContent = sure; stop.classList.add('armed');
          clearTimeout(armT);
          armT = setTimeout(() => { armed = false; stop.textContent = rest;
                                    stop.classList.remove('armed'); }, 4000);
          return;
        }
        clearTimeout(armT); armed = false;
        stop.textContent = acting; stop.disabled = true;
        const res = await WB.post('/api/runs/stop', {run: r.run, attempt_id: r.attempt_id,
          remote_host_id: r.remote_host_id}).catch(() => null);
        stop.textContent = rest; stop.classList.remove('armed');
        stop.disabled = false;
        if (res && res.ok) WB.toast('stopped ' + r.run);
      }}, rest);
    return stop;
  }

  /* ── Rail (03-11, passed it): one line per run, a train on a track: where it is and what is left. Silent ones turn amber.
       A row opens to the run's card, with its stop and remove buttons, in place. Rows are patched, never rebuilt. ── */
  const RAIL_KEY = 'wb.runs.railOpen';
  const railOpen = (() => { try { return new Set(JSON.parse(localStorage.getItem(RAIL_KEY) || '[]')); } catch (_) { return new Set(); } })();
  const railState = r => (r.state === 'exited' || r.state === 'failed' ? 'dead' : r.state === 'stale' || r.heartbeat === 'stale' || r.stalled ? 'stale' : r.state === 'queued' ? 'queued' : 'running');
  const RAIL_ORDER = {running: 0, stale: 1, queued: 2, dead: 3};
  const RAIL_MARK = {running: 'working', stale: 'stalled', queued: 'child', dead: 'dead'};
  const railPct = r => (r.total > 1 ? Math.min(100, 100 * (r.done || 0) / r.total) : 0);
  const swDur = s => (window.WBswarm && s != null ? WBswarm.dur(s) : '');
  function buildRail(r, pre) {
    const key = pre + runKey(r), cardPre = 'rl' + (S.railSeq = (S.railSeq || 0) + 1) + ':', nm = el('div'), sm = el('small'), done = el('div', {class: 'done'}), eng = el('div', {class: 'eng'}),
      pc = el('span'), left = el('small'), det = el('div', {class: 'rlDet'});
    let cur = r, mark = '';
    const sync = () => {
      const open = railOpen.has(runKey(cur));
      node.classList.toggle('open', open); head.setAttribute('aria-expanded', String(open));
      syncCards(det, open ? [cur] : [], cardPre);
    };
    const flip = () => { const k = runKey(cur); railOpen.has(k) ? railOpen.delete(k) : railOpen.add(k); try { localStorage.setItem(RAIL_KEY, JSON.stringify([...railOpen].slice(-40))); } catch (_) {} sync(); };
    const head = el('div', {class: 'rlHead', role: 'button', tabindex: '0', onclick: flip, onkeydown: e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); flip(); } }},
      el('div', {class: 'nm'}, nm, sm), el('div', {class: 'tk'}, done, eng, el('div', {class: 'goal'})), el('div', {class: 'e'}, pc, left));
    const node = el('div', {class: 'rlTr'}, head, det);
    node._open = () => { if (!railOpen.has(runKey(cur))) flip(); };
    node._upd = x => {
      cur = x;
      const st = railState(x), pct = railPct(x);
      node.dataset.st = st;
      setText(nm, x.title || x.name || x.run);
      setText(sm, (x.detail && x.detail[0] !== '{' ? x.detail : '') || x.purpose || x.run);
      head.title = [x.purpose, x.reason].filter(Boolean).join('\n');
      done.style.width = pct + '%'; eng.style.left = Math.max(1, pct) + '%';
      if (mark !== st) {
        mark = st;
        const g = window.WBswarm && WBswarm.glyph ? WBswarm.glyph(RAIL_MARK[st]) : null;
        if (g) eng.replaceChildren(g); else eng.replaceChildren();
      }
      setText(pc, x.total > 1 ? Math.round(pct) + '%' : '');
      setText(left, x.eta_s != null ? swDur(x.eta_s) + ' left' : st === 'queued' ? 'queued' : st === 'dead' ? 'stopped' : swDur(x.elapsed_s));
      sync();
    };
    node._gone = () => syncCards(det, [], cardPre);
    node._upd(r);
    S.rails.set(key, node);
    return node;
  }
  function syncRail(wrap, list, pre) {
    const rows = list.slice().sort((a, b) => RAIL_ORDER[railState(a)] - RAIL_ORDER[railState(b)] || railPct(b) - railPct(a)), seen = new Set();
    rows.forEach((r, i) => {
      const key = pre + runKey(r); seen.add(key);
      let n = S.rails.get(key);
      if (n) n._upd(r); else n = buildRail(r, pre);
      if (wrap.children[i] !== n) wrap.insertBefore(n, wrap.children[i] || null);
    });
    [...S.rails.keys()].forEach(k => { if (k.startsWith(pre) && !seen.has(k)) { const n = S.rails.get(k); n._gone(); n.remove(); S.rails.delete(k); } });
  }
  /* The counts, and the last 80 finished runs as one strip. */
  function paintRailHead(act) {
    const u = S.ui, c = {running: 0, stale: 0, queued: 0}; act.forEach(r => { const st = railState(r); if (st in c) c[st]++; });
    const bits = [['running', 'running'], ['stale', 'silent'], ['queued', 'queued']];
    if (!u.railN) {
      u.railN = {}; u.railCounts.replaceChildren(...bits.map(([k, w]) => { const b = el('b'); u.railN[k] = b; return el('span', {}, window.WBswarm && WBswarm.glyph ? WBswarm.glyph(RAIL_MARK[k]) : '', b, ' ' + w); }));
    }
    bits.forEach(([k]) => setText(u.railN[k], String(c[k])));
    const past = ((S.data && S.data.runs) || []).slice(0, 80).reverse(), sig = past.map(r => r.outcome === 'failure' ? 'f' : r.outcome === 'success' ? 's' : 'o').join('');
    if (u.railSig !== sig) { u.railSig = sig; u.railHist.replaceChildren(...[...sig].map(x => el('i', {class: x}))); }
  }

  /* ── one live run card, built once and patched in place ── */
  function buildCard(r) {
    if (S.phone) return phoneCard(r);
    const node = el('div', {class: 'card pad'});
    const title = el('div', {style: {fontWeight: 650, fontSize: '13.5px',
      letterSpacing: '-.01em', lineHeight: 1.35}});
    const tag = el('span', {class: 'tag'});
    // x: drop this run from the pane (and its status card, if it is stalled
    // or finished — a card still updating is a real process and stays)
    const hide = el('button', {class: 'mini', title: 'remove this run from the pane',
      style: {padding: '0 5px', lineHeight: 1.2, borderColor: 'transparent',
        background: 'none', color: C('--faint')},
      onclick: async e => { e.stopPropagation(); await hideRun(r); }}, '×');
    const stop = stopButton(r, 'mini runs-stop');
    node.append(el('div', {class: 'row', style: {justifyContent: 'space-between',
      alignItems: 'flex-start', gap: '10px'}},
      el('div', {class: 'grow', style: {minWidth: 0}}, title),
      el('div', {class: 'row', style: {gap: '7px', flexWrap: 'nowrap'}}, tag, stop, hide)));

    // the run id is a button: it is the join key, so it is the way across
    const rid = el('button', {class: 'chip mono', style: {cursor: 'pointer'},
      onclick: () => jumpTo(S.rows.get(runKey(r)),
        'not in the ledger yet — a run is recorded when it finishes')});
    const proj = el('span', {class: 'chip'});
    const units = el('span', {class: 'chip'});
    node.append(el('div', {class: 'row', style: {gap: '6px', marginTop: '3px'}},
      rid, proj, units));
    const rhref = safeHref(r.receipt_url);
    if (rhref) node.append(el('a', {class: 'chip', href: rhref,
      target: '_blank', rel: 'noopener', title: 'cached progress and artifact references'}, 'receipt'));

    const fill = el('div', {style: {height: '100%', width: '0%', borderRadius: '4px',
      transition: 'width 1.2s ease'}});
    node.append(el('div', {style: {height: '8px', borderRadius: '4px',
      background: C('--sunk'), border: '1px solid ' + C('--hair'),
      overflow: 'hidden', margin: '11px 0 6px'}}, fill));

    const pctEl = el('span', {style: {fontWeight: 650}});
    const timeEl = el('span', {class: 'faint'});
    node.append(el('div', {class: 'row mono', style: {gap: '8px',
      fontSize: '11px', justifyContent: 'space-between'}}, pctEl, timeEl));

    const purpose = el('div', {class: 'muted', style: {fontSize: '12px',
      fontStyle: 'italic', margin: '7px 0 0'}});
    const detail = el('div', {style: {fontSize: '12px', marginTop: '4px',
      minHeight: '1.1em'}});
    node.append(purpose, detail);

    node._upd = r2 => {
      const pct = pctOf(r2);
      setText(title, r2.name || r2.title || r2.run);
      title.title = [r2.title || r2.run, r2.run].filter((x, i, a) => x && a.indexOf(x) === i).join('\n');
      fill.style.width = pct + '%';
      fill.style.background = stateColor(r2);
      setText(pctEl, pct + '%');
      setText(timeEl, [timingOf(r2), fmtAge(r2.age)].filter(Boolean).join(' · '));

      // only a live run that reported a pid can be stopped from here
      show(stop, !r2.remote_host_id && !r2.finished && r2.pid != null);
      stop.title = r2.pid != null ? 'stop this run (pid ' + r2.pid + ')' : '';
      setText(tag, stateLabel(r2));
      tag.style.color = stateColor(r2);
      tag.title = r2.reason || '';

      setText(rid, r2.run);
      rid.title = 'find ' + r2.run + ' in the ledger below';
      setText(proj, [r2.remote_host_id, r2.project || 'unfiled'].filter(Boolean).join(' · '));
      setText(units, num(r2.done) + ' / ' + num(r2.total));

      setText(purpose, r2.purpose || '');
      show(purpose, !!r2.purpose);

      setText(detail, [r2.reason, r2.detail].filter(Boolean).join(' · '));
      detail.className = 'muted';
    };
    node._upd(r);
    return node;
  }

  /* ── the phone card (PHONE.md §3.3): title, a thick bar, the numbers in
       plain words, the detail line, and Stop where the thumb is. A run from
       another host keeps its host chip and receipt link, as on the desktop,
       and × drops it from the pane: a disconnected host's card never ends by
       itself. No ledger jump — that stays on the desktop. ── */
  function phoneCard(r) {
    const title = el('div', {class: 'rph-title'});
    const tag = el('span', {class: 'tag'});
    const hide = el('button', {class: 'rph-hide', title: 'remove this run from the pane',
      onclick: async e => { e.stopPropagation(); await hideRun(r); }}, '×');
    const host = el('span', {class: 'chip'});
    const meta = el('div', {class: 'rph-meta'}, host);
    const rhref = safeHref(r.receipt_url);
    if (rhref) meta.append(el('a', {class: 'chip rph-tap', href: rhref,
      target: '_blank', rel: 'noopener', title: 'cached progress and artifact references'}, 'receipt'));
    const fill = el('div', {class: 'rph-fill'});
    const nums = el('div', {class: 'rph-nums mono'});
    const detail = el('div', {class: 'rph-detail'});
    const stop = stopButton(r, 'runs-stop rph-stop', ['Stop', 'Sure? Tap again', 'Stopping…']);
    const node = el('div', {class: 'card pad rph-card'},
      el('div', {class: 'rph-headrow'}, title, tag, hide), meta,
      el('div', {class: 'rph-track'}, fill), nums, detail,
      el('div', {class: 'rph-foot'}, stop));
    node._upd = r2 => {
      const pct = pctOf(r2);
      setText(title, r2.name || r2.title || r2.run);
      fill.style.width = pct + '%';
      fill.style.background = stateColor(r2);
      const left = r2.finished ? 'took ' + WB.fmt.dur(r2.elapsed_s)
        : r2.eta_s !== null && r2.eta_s !== undefined ? '~' + WB.fmt.dur(r2.eta_s) + ' left' : '';
      setText(nums, [r2.total ? num(r2.done) + ' / ' + num(r2.total) : '', pct + '%', left]
        .filter(Boolean).join(' · '));
      setText(detail, [r2.reason, r2.detail].filter(Boolean).join(' · '));
      show(detail, !!(r2.reason || r2.detail));
      setText(tag, stateLabel(r2));
      tag.style.color = stateColor(r2);
      setText(host, r2.remote_host_id || '');
      show(host, !!r2.remote_host_id);
      show(meta, !!(r2.remote_host_id || rhref));
      show(stop, !r2.remote_host_id && !r2.finished && r2.pid != null);
    };
    node._upd(r);
    return node;
  }

  /* One past run on the phone: a 48 px line (outcome dot, name, the host of a
     remote run, age) that opens to what the desktop row says, minus its buttons. */
  // a host whose clock runs ahead would read "-40s ago"; it is "0s ago"
  // Ledger ts may carry an offset (new rows); shown in this viewer's local time.
  const tsLocal = ts => { const t = Date.parse(ts || ''); if (isNaN(t)) return (ts || '').slice(5, 16).replace('T', ' ');
    const d = new Date(t), p = n => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`; };
  const ageOfRow = r => { const t = Date.parse(r.ts); return isNaN(t) ? '' : fmtAge(Math.max(0, (Date.now() - t) / 1000)); };
  function phoneRow(r, max) {
    const k = runKey(r);
    const more = runRow(r, true, max, true);
    more.classList.add('rph-more');
    const row = el('div', {class: 'rph-row'});
    const line = el('button', {class: 'rph-line', title: [r.title, r.run].filter((x, i, a) => x && a.indexOf(x) === i).join('\n'),
      onclick: () => {
        const open = !S.openRows.has(k);
        if (open) S.openRows.add(k); else S.openRows.delete(k);
        paint(open);
      }},
      el('span', {class: 'rph-dot', style: {background: stateColor(r)}}),
      el('span', {class: 'rph-name'}, r.name || r.title || shortRun(r.run)),
      r.remote_host_id ? el('span', {class: 'rph-host'}, r.remote_host_id) : null,
      el('span', {class: 'rph-age'}, ageOfRow(r)));
    const paint = open => {
      more.hidden = !open;
      row.classList.toggle('open', open);
      line.setAttribute('aria-expanded', String(open));
    };
    row.append(line, more);
    paint(S.openRows.has(k));
    row._live = more._live;
    return row;
  }

  /* ── keyed reconcile: reuse nodes, move only what is out of place ──
     append() on an existing child detaches and re-inserts it. Doing that for
     every card on every 2s poll made 1560 DOM mutations in 9s and destroyed
     the reader's scroll position. With a stable order this makes zero. */
  function syncCards(wrap, list, pre) {
    const seen = new Set();
    let ref = wrap.firstChild;
    list.forEach(r => {
      const key = pre + runKey(r);
      seen.add(key);
      let n = S.cards.get(key);
      if (!n) { n = buildCard(r); S.cards.set(key, n); }
      else n._upd(r);
      if (n === ref) ref = ref.nextSibling;      // already where it belongs
      else wrap.insertBefore(n, ref);            // move only this one
    });
    [...S.cards.keys()].forEach(k => {
      if (k.startsWith(pre) && !seen.has(k)) {
        const n = S.cards.get(k);
        if (n.parentNode) n.parentNode.removeChild(n);
        S.cards.delete(k);
      }
    });
  }

  /* ── activity: runs per day, one axis, hover title on every mark, and a
       day picker — clicking a bar filters the ledger to that day ── */
  function chartSVG(days, sel) {
    const n = days.length;
    if (!n) return {html: '', pitch: 0};
    const pitch = n <= 10 ? 28 : n <= 20 ? 20 : n <= 45 ? 13 : n <= 120 ? 8 : 4;
    const gap = pitch >= 13 ? 4 : pitch >= 8 ? 2 : 1;
    const bw = Math.max(2, pitch - gap);
    // labels anchor to the DATA extent, not the canvas, so the right-hand date
    // sits under the last bar however narrow the series is
    const H = 54, pad = 16, dataW = n * pitch, W = Math.max(150, dataW);
    const mx = Math.max(1, ...days.map(d => d.n));
    const bar = C('--b'), hair = C('--hair'), line = C('--line'),
          faint = C('--faint'), acc = C('--accent');
    let s = `<svg viewBox="0 0 ${W} ${H + pad}" width="${W}" height="${H + pad}" ` +
            `role="img" aria-label="runs per day">`;
    s += `<line x1="0" y1="${H + .5}" x2="${W}" y2="${H + .5}" stroke="${line}"/>`;
    days.forEach((d, i) => {
      const x = (i * pitch + gap / 2).toFixed(1);
      const on = d.day === sel;
      const ttl = `<title>${esc(d.day)} · ${d.n || 'no'} run${d.n === 1 ? '' : 's'}` +
        ` — click to filter</title>`;
      if (d.n > 0) {
        // 3px floor, against a 1px empty stub: one run and no runs must not be
        // the same two pixels distinguished only by hue
        const h = Math.max(3, Math.round(d.n / mx * (H - 6)));
        s += `<rect x="${x}" y="${H - h}" width="${bw}" height="${h}" rx="1.5" ` +
             `fill="${on ? acc : bar}">${ttl}</rect>`;
      } else {
        s += `<rect x="${x}" y="${H - 1}" width="${bw}" height="1" ` +
             `fill="${on ? acc : hair}">${ttl}</rect>`;
      }
    });
    const fnt = 'font-size="9" font-family="ui-monospace,monospace"';
    s += `<text x="0" y="${H + 12}" ${fnt} fill="${faint}">${esc(days[0].day)}</text>`;
    if (n > 1 && dataW >= 130)
      s += `<text x="${dataW}" y="${H + 12}" ${fnt} fill="${faint}" ` +
           `text-anchor="end">${esc(days[n - 1].day)}</text>`;
    return {html: s + '</svg>', pitch};
  }

  /* ── a run's duration as one thin mark, on the page's common scale.
       This is the old history strip, laid along the ledger instead of beside
       it: same one-axis comparison, but attached to the run it describes. ── */
  function durMark(sec, max, muted) {
    const W = 84, H = 5;
    const w = (sec === null || sec === undefined) ? 0
      : Math.max(3, W * Math.min(1, sec / (max || 1)));   // never a bare dot
    return el('span', {style: {flex: '0 0 auto', lineHeight: 0, display: 'block'},
      html: `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">` +
        `<rect x="0" y="${(H - 1) / 2}" width="${W}" height="1" fill="${C('--hair')}">` +
        `<title>${esc(sec === null || sec === undefined ? 'no duration recorded'
          : 'took ' + WB.fmt.dur(sec))}</title></rect>` +
        (w ? `<rect x="0" y="0" width="${w}" height="${H}" rx="1.5" ` +
             `fill="${muted ? C('--faint') : C('--b')}">` +
             `<title>took ${esc(WB.fmt.dur(sec))}</title></rect>` : '') +
        '</svg>'});
  }

  /* ── one ledger row ── */
  function runRow(r, first, max, slim) {
    const row = el('div', {style: {padding: '9px 0',
      borderTop: first ? '0' : '1px solid ' + C('--hair')}});
    const cardOnly = r.source === 'card-only';
    const remote = !!r.remote_host_id;

    const liveBadge = el('button', {class: 'tag', style: {cursor: 'pointer',
      display: 'none', background: 'none'},
      onclick: () => { const n = nowCard(runKey(r)); if (n && n._open) n._open(); jumpTo(n, 'no longer running'); }});

    const head = el('div', {class: 'row', style: {gap: '8px'}},
      el('span', {class: 'mono faint', style: {fontSize: '11px', width: '76px'}},
        tsLocal(r.ts) || '—'),
      el('span', {class: 'mono', style: {fontWeight: 600}}, shortRun(r.run)),
      durMark(r.seconds, max, cardOnly),
      el('span', {class: 'faint mono', style: {fontSize: '11px'}},
        WB.fmt.dur(r.seconds)));
    head.append(el('span', {class: 'tag', style: {color: stateColor(r)},
      title: r.reason || ''}, stateLabel(r)));
    if (remote) head.append(el('span', {class: 'chip'}, r.remote_host_id));
    if (r.reason) head.append(el('span', {class: 'faint',
      style: {fontSize: '11px'}}, r.reason));
    if (r.script && !remote && !slim)
      head.append(el('button', {class: 'chip', title: 'open ' + r.script + ' in VS Code',
        style: {cursor: 'pointer'}, onclick: () => WB.openInEditor(r.script)}, r.script));
    if (r.sha)
      head.append(el('span', {class: 'chip',
        title: r.dirty ? 'working tree was dirty' : 'clean tree'},
        r.sha + (r.dirty ? ' ✳' : '')));
    if (r.argv && r.argv.length)
      head.append(el('span', {class: 'chip', title: 'argv'}, r.argv.join(' ')));
    if (cardOnly)
      head.append(el('span', {class: 'chip', style: {color: C('--dim')},
        title: 'this run left a status card but no line in the ledger — ' +
               'nothing to attach a verdict to'}, 'not recorded'));
    // the phone row keeps the words and the remote links, and drops the buttons (hide, verdict, artifacts)
    if (slim) head.append(el('span', {class: 'grow'}));
    else head.append(el('span', {class: 'grow'}), liveBadge,
      el('button', {class: 'mini', title: 'remove this run from the ledger view',
        style: {padding: '0 5px', lineHeight: 1.2, borderColor: 'transparent',
          background: 'none', color: C('--faint')},
        onclick: () => hideRun(r)}, '×'));
    row.append(head);

    if ((r.name || r.title) && (r.name || r.title) !== r.purpose)
      row.append(el('div', {title: r.title || '', style: {fontSize: '12.5px', marginTop: '2px'}}, r.name || r.title));
    if (r.purpose)
      row.append(el('div', {class: 'muted', style: {fontSize: '12px'}}, 'Q: ' + r.purpose));
    row.append(el('div', {class: r.verdict ? 'up' : 'faint',
      style: {fontSize: '12px', fontStyle: r.verdict ? 'normal' : 'italic'}},
      r.verdict ? 'A: ' + r.verdict : 'no verdict recorded'));
    const arts = r.artifacts || [];
    const rhref = remote ? safeHref(r.receipt_url) : null;
    if (slim) {
      // a remote run's receipt and artifact references are links, and they work on the phone
      const rLinks = arts.filter(a => a.remote && safeHref(a.receipt_url)).map(a =>
        el('a', {class: 'chip rph-tap', href: safeHref(a.receipt_url), target: '_blank', rel: 'noopener',
          title: a.path + ' · remote reference; contents remain on host'}, a.name));
      if (rhref || rLinks.length) row.append(el('div', {class: 'rph-meta', style: {marginTop: '6px'}},
        rhref ? el('a', {class: 'chip rph-tap', href: rhref, target: '_blank', rel: 'noopener'}, 'receipt') : null,
        ...rLinks));
      row._live = liveBadge; return row;
    }

    const foot = el('div', {class: 'row', style: {gap: '5px', marginTop: '6px'}});
    if (rhref) foot.append(el('a', {class: 'chip', href: rhref,
      target: '_blank', rel: 'noopener'}, 'receipt'));
    arts.forEach(a => {
      if (a.remote) {
        const ah = safeHref(a.receipt_url);
        foot.append(ah
          ? el('a', {class: 'chip', href: ah, target: '_blank', rel: 'noopener',
              title: a.path + ' · remote reference; contents remain on host'}, a.name)
          : el('span', {class: 'chip', title: a.path}, a.name));
      } else {
        foot.append(el('button',
          {class: 'chip', style: {cursor: 'pointer', opacity: a.exists ? '1' : '.5'},
           title: a.exists ? 'open ' + a.path + ' in VS Code' : a.path + ' — missing on disk',
           onclick: () => WB.openInEditor(a.path)}, a.name));
      }
    });
    if (r.n_artifacts > arts.length)
      foot.append(el('span', {class: 'chip faint'},
        '+' + (r.n_artifacts - arts.length) + ' more'));

    const open = S.editing === runKey(r);
    if (remote)
      foot.append(el('span', {class: 'faint', title: 'record verdicts on the source host'}, 'remote receipt'));
    else if (cardOnly)
      foot.append(el('button', {class: 'mini', disabled: true,
        style: {opacity: '.45', cursor: 'not-allowed'},
        title: 'a verdict refines a ledger record; this run has none'},
        'no ledger record'));
    else
      foot.append(el('button', {class: 'mini', 'aria-pressed': open ? 'true' : null,
        onclick: () => { S.editing = open ? null : runKey(r); paintList(); }},
        r.verdict ? 'revise verdict' : 'record verdict'));
    row.append(foot);

    if (open && !cardOnly && !remote) {
      const ta = el('textarea', {rows: 3, placeholder: 'What did this run answer?',
        style: {marginTop: '7px', fontSize: '12px'}});
      ta.value = S.draft[runKey(r)] !== undefined ? S.draft[runKey(r)] : (r.verdict || '');
      ta.addEventListener('input', () => { S.draft[runKey(r)] = ta.value; });
      let saving = false;           // the ledger only appends: a double click or a second ctrl+enter wrote the verdict twice
      const save = async () => {
        const text = ta.value.trim();
        if (!text) return WB.toast('verdict is empty');
        if (saving) return;
        saving = true;
        const res = await WB.post('/api/runs/verdict', {run: r.run, attempt_id: r.attempt_id, verdict: text})
          .catch(() => null).finally(() => { saving = false; });
        if (!res || res.error) return;
        delete S.draft[runKey(r)];
        S.editing = null;
        WB.toast('verdict appended to the ledger');
        await refresh();
      };
      ta.addEventListener('keydown', e => {
        if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save(); }
      });
      row.append(ta);
      row.append(el('div', {class: 'row', style: {marginTop: '6px'}},
        el('button', {class: 'mini', onclick: save}, 'append to ledger'),
        el('button', {class: 'mini',
          onclick: () => { S.editing = null; paintList(); }}, 'cancel'),
        el('span', {class: 'faint', style: {fontSize: '11px'}},
          'appends {ts, run, verdict} — nothing is rewritten · ctrl+enter')));
    }

    row._live = liveBadge;
    return row;
  }

  /* ── the ledger list. Rebuilt only on a fetch (filter change, verdict,
       or the ledger file actually moving) — never on the 2s poll — and the
       scroller is restored around it so a run finishing under your cursor
       does not throw you back to the top. ── */
  function paintList() {
    const d = S.data, u = S.ui;
    if (!d || !u) return;
    const sc = u.root.closest('.paneview');
    const keep = sc ? sc.scrollTop : 0;
    const box = u.list;
    WB.clear(box);
    S.rows = new Map();

    const base = d.matched === d.total
      ? `${d.total} run${d.total === 1 ? '' : 's'}`
      : `${d.matched} of ${d.total} match`;
    setText(u.count, d.shown < d.matched ? `${d.shown} shown · ${base}` : base);

    if (S.phone && d.runs.length) {
      // the 20 newest, one line each; the ledger head and filters stay on the desktop
      d.runs.slice(0, 20).forEach(r => {
        const row = phoneRow(r, d.max_seconds);
        S.rows.set(runKey(r), row);
        box.append(row);
      });
    } else if (!d.runs.length) {
      box.append(el('div', {class: 'empty'},
        d.total ? 'No run matches that filter.'
          : 'Nothing recorded here yet. A run records itself: ' +
            'report(..., finished=True) appends one line to ' + d.ledger + '.'));
    } else if (d.sort === 'longest') {
      // duration order is a flat list; day headings would lie about grouping
      const card = el('div', {class: 'card pad'});
      d.runs.forEach(r => {
        const row = runRow(r, card.childElementCount === 0, d.max_seconds);
        S.rows.set(runKey(r), row);
        card.append(row);
      });
      box.append(el('div', {class: 'row', style: {gap: '8px', margin: '4px 0 6px'}},
        el('span', {class: 'faint', style: {fontSize: '11px'}},
          'longest first · bars scale to ' + WB.fmt.dur(d.max_seconds))), card);
    } else {
      /* By category, each collapsed until opened (The owner, 2026-10-04). The category is the run id's first
         word after the project name (kolak, tabpfn, briefing ...); one-run categories pool as "other".
         Categories are ordered by their latest run; an active filter opens them all. */
      const cat = r => shortRun(r.run).split(/[-_.]/)[0] || 'other';
      const groups = new Map();
      d.runs.forEach(r => { const k = cat(r); if (!groups.has(k)) groups.set(k, []); groups.get(k).push(r); });
      const other = [];
      groups.forEach((rs, k) => { if (rs.length < 2) { other.push(...rs); groups.delete(k); } });
      if (other.length) groups.set('other', other);
      const filtered = !!filterSummary();
      groups.forEach((rs, k) => {
        const det = el('details', {class: 'runs-cat', style: {margin: '6px 0'}});
        det.open = filtered || S.openCats.has(k);
        det.addEventListener('toggle', () => {
          if (filterSummary()) return;
          if (det.open) S.openCats.add(k); else S.openCats.delete(k);
          keepFolds();
        });
        det.append(el('summary', {class: 'row', style: {gap: '8px', cursor: 'pointer', padding: '4px 0'}},
          el('span', {style: {fontWeight: 650, fontSize: '12.5px'}}, k),
          el('span', {class: 'chip'}, rs.length + ' run' + (rs.length === 1 ? '' : 's')),
          el('span', {class: 'faint', style: {fontSize: '11px'}}, 'last ' + (rs[0].day || '—'))));
        const card = el('div', {class: 'card pad'});
        rs.forEach(r => {
          const row = runRow(r, card.childElementCount === 0, d.max_seconds);
          S.rows.set(runKey(r), row);
          card.append(row);
        });
        det.append(card);
        box.append(det);
      });
    }

    if (d.matched > d.shown && !S.phone)
      box.append(el('div', {class: 'row', style: {marginTop: '12px',
        justifyContent: 'center'}},
        el('button', {class: 'mini', onclick: () => { S.f.limit += 150; refresh(); }},
          `show ${Math.min(150, d.matched - d.shown)} older`)));

    overlay();                       // the rows are new; re-apply live state
    if (sc && sc.scrollTop !== keep) sc.scrollTop = keep;
  }

  /* ── ledger header: the record in four numbers, plus the activity strip ── */
  function paintLedgerHead() {
    const d = S.data, u = S.ui;
    if (!d || !u) return;
    const days = d.days || [], noV = (d.total || 0) - (d.with_verdict || 0);
    WB.clear(u.lhead);
    u.lhead.append(el('div', {class: 'row', style: {justifyContent: 'space-between'}},
      el('div', {class: 'row', style: {gap: '7px'}},
        el('span', {style: {fontSize: '19px', fontWeight: 650, letterSpacing: '-.02em'}},
          WB.fmt.n(d.total)),
        el('span', {class: 'faint'}, 'runs recorded in ' + (d.project || 'workspace')),
        d.first ? el('span', {class: 'chip'},
          d.first === d.last ? d.first : `${d.first} → ${d.last}`) : null,
        el('span', {class: 'chip'},
          `${days.length} day${days.length === 1 ? '' : 's'}`),
        el('span', {class: 'chip'}, `peak ${d.max_day || 0}/day`),
        // the chart window is capped server-side; say so rather than letting
        // the strip quietly disagree with the range above it
        days.length && days[0].day !== d.first
          ? el('span', {class: 'chip faint', title: 'activity strip is windowed'},
              `chart from ${days[0].day}`) : null),
      el('div', {class: 'row', style: {gap: '6px'}},
        el('span', {class: 'tag', style: {color: C('--gain')}},
          `${d.with_verdict || 0} ANSWERED`),
        el('span', {class: 'tag', style: {color: C('--faint')}}, `${noV} OPEN`),
        el('button', {class: 'mini', title: 'open ' + d.ledger + ' in VS Code',
          onclick: () => WB.openInEditor(d.ledger)}, 'ledger'))));

    const {html, pitch} = chartSVG(days, S.f.day);
    const strip = el('div', {class: 'scroll', style: {marginTop: '10px',
      cursor: pitch ? 'pointer' : 'default'}, html});
    if (pitch) {
      strip.title = 'click a day to filter the ledger to it';
      strip.addEventListener('click', ev => {
        const svg = strip.querySelector('svg');
        if (!svg) return;
        // map click -> day through the same pitch the bars were drawn on;
        // reading it off the geometry avoids one listener per bar
        const box = svg.getBoundingClientRect();
        const scale = box.width / (svg.viewBox.baseVal.width || box.width);
        const i = Math.floor((ev.clientX - box.left) / (pitch * scale));
        const hit = days[i];
        if (!hit) return;
        S.f.day = S.f.day === hit.day ? '' : hit.day;
        S.f.limit = 150;
        refresh();
      });
    }
    u.lhead.append(strip);
  }

  /* ── remote host notices & past-runs counter (patched in place) ── */
  function paintTop() {
    const u = S.ui, L = S.live, d = S.data;
    if (!u) return;
    const offline = ((L && L.remote_hosts) || []).filter(h => !h.connected);
    setText(u.cDisconnect, offline.length ? 'disconnected: ' + offline.map(h => h.host_id).join(', ') : '');
    u.cDisconnect.title = offline.map(h => h.error || 'no recent successful pull').join('\n');
    show(u.cDisconnect, offline.length > 0);
    const skipped = ((L && L.remote_hosts) || []).reduce((n, h) => n + (h.skipped_legacy || 0), 0);
    setText(u.cLegacy, skipped + ' legacy cards skipped');
    u.cLegacy.title = 'Remote cards without sequence numbers need the updated progress reporter';
    show(u.cLegacy, skipped > 0);
    show(u.remoteNotice, offline.length > 0 || skipped > 0);
    if (d) setText(u.pastCount, WB.fmt.n(d.total) + ' in ' + (d.project || 'workspace'));
  }

  /* ── Now: everything alive, this project's first ── */
  function paintNow() {
    const u = S.ui, L = S.live;
    if (!u || !L) return;
    // Current runs are the whole machine's, one grid ("current runs should be
    // general"); each card's project chip says whose it is. This project's come first.
    // A dead run shows for an hour so the death is seen, then leaves "current" (its record stays under Past runs).
    const gone = r => (r.state === 'exited' || (r.stalled && r.process_state !== 'alive')) && r.age > 3600;
    const act = (L.active || []).filter(r => !gone(r)).sort((a, b) => (b.home ? 1 : 0) - (a.home ? 1 : 0));
    paintRailHead(act);
    if (S.phone && chatSid()) return paintChat(act);
    show(u.mineWrap, act.length > 0);
    syncRail(u.mineWrap, act, 'a:');
    show(u.elseWrap, false);

    show(u.nowEmpty, act.length === 0);
    if (!act.length) {
      const last = (L.recent || [])[0];
      setText(u.nowEmptyA, 'Nothing is running right now.');
      setText(u.nowEmptyB, last
        ? `last: ${last.title || last.run} · ${stateLabel(last)} · ${fmtAge(last.age)}`
        : `${(L.counts || {}).today || 0} finished in the last 24h`);
    }
  }

  /* ── phone: the chat the phone was last on, first (runs "need to be tied to the appropriate panes").
       Its running and queued runs as cards (its workers' too), a failed one for an hour as a line, then every other
       live run folded under Elsewhere: the desktop dropdown's order (agent/runs.js). Completed runs are not listed
       ("i dont really wanna see all the completed runs its noise"). The chat in front writes its session
       id and pane key to wb.runs.chatSid/chatKey; which runs are its is the server's /api/runs/glance answer, which
       follows children.json up from a worker to its parent. */
  const chatSid = () => { try { return localStorage.getItem('wb.runs.chatSid') || ''; } catch (_) { return ''; } };
  const chatKey = () => { try { return localStorage.getItem('wb.runs.chatKey') || ''; } catch (_) { return ''; } };
  async function fetchChat() {
    if (!S.phone || !chatSid()) return;
    try {
      const g = await WB.get('/api/runs/glance', {sid: chatSid(), key: chatKey()});
      if (g && !g.error) S.chatGlance = g;
    } catch (_) {}
  }
  function paintChat(act) {
    const u = S.ui, g = S.chatGlance || {mine: []}, gMine = g.mine || [];
    const own = new Set(gMine.map(r => JSON.stringify([r.run, r.attempt_id || ''])));
    const ofChat = r => own.has(JSON.stringify([r.run, r.attempt_id || '']));
    const mine = act.filter(ofChat), other = act.filter(r => !ofChat(r));
    const done = gMine.filter(r => r.kind === 'done');
    setText(u.nowHead, 'This chat');
    show(u.nowEmpty, false);
    show(u.mineWrap, mine.length > 0);
    syncRail(u.mineWrap, mine, 'a:');
    const sig = JSON.stringify(done.map(r => [r.run, r.state, Math.floor((r.age || 0) / 60)])) + '|' + mine.length;
    if (sig !== S.chatSig) {
      S.chatSig = sig;
      WB.clear(u.chatDone);
      if (!mine.length && !done.length) u.chatDone.append(el('div', {class: 'rph-none'}, 'Nothing running from this chat.'));
      done.forEach(r => u.chatDone.append(el('div', {class: 'rph-row'},
        el('div', {class: 'rph-line', title: [r.run, r.reason].filter(Boolean).join(' · ')},
          el('span', {class: 'rph-dot', style: {background: r.state === 'exited' ? C('--loss') : stateColor(r)}}),
          el('span', {class: 'rph-name'}, r.name || r.title || shortRun(r.run)),
          el('span', {class: 'rph-age'}, 'failed · ' + fmtAge(r.age))))));
    }
    show(u.chatDone, true);
    const on = other.filter(r => r.state === 'running' || r.state === 'reporting').length;
    setText(u.elseNote, [on ? on + ' running' : '', other.length - on ? (other.length - on) + ' queued or silent' : '']
      .filter(Boolean).join(' · '));
    show(u.elseFold, other.length > 0);
    u.elseFold.setAttribute('aria-expanded', String(!!S.elseOpen));
    show(u.elseWrap, other.length > 0 && !!S.elseOpen);
    syncRail(u.elseWrap, S.elseOpen ? other : [], 'e:');
  }

  /* ── live state, overlaid on the permanent record. This is the whole
       argument for one pane: the row you will answer later is the row that
       says "running now" while you watch it. ── */
  function overlay() {
    const L = S.live;
    if (!L) return;
    const act = new Map((L.active || []).map(r => [runKey(r), r]));
    const rec = new Map((L.recent || []).map(r => [runKey(r), r]));
    S.rows.forEach((row, run) => {
      const b = row._live;
      const a = act.get(run), f = rec.get(run);
      if (a) {
        setText(b, stateLabel(a) + (a.state === 'running' ? ' · ' + pctOf(a) + '%' : ''));
        b.style.color = stateColor(a);
        b.title = a.reason || 'jump to its card in Now';
        b.disabled = false;
        show(b, true);
      } else if (f) {
        setText(b, stateLabel(f) + ' · ' + fmtAge(f.age));
        b.style.color = stateColor(f);
        b.title = 'still on the live board (cards drop off after a day)';
        b.disabled = true;
        show(b, true);
      } else {
        show(b, false);
      }
    });
  }

  /* ── the state indicator ──
     Every filter this pane can hold — free text, verdict, day/range, sort,
     "today", "not recorded" — now arrives only by sentence (the ask bar) or
     by clicking a day on the activity strip below. With the chips that used
     to show each one gone, this single chip is the receipt: what is applied,
     in a few words, clearable in one click. It sets nothing itself, so it is
     a state indicator, not a filter control (DESIGN.md §4). */
  function filterSummary() {
    const f = S.f, bits = [];
    if (f.q) bits.push('"' + f.q + '"');
    if (f.verdict === 'no') bits.push('unanswered');
    else if (f.verdict === 'yes') bits.push('answered');
    if (f.day) bits.push(f.day);
    else if (f.since || f.until)
      bits.push(f.since && f.until ? f.since + ' → ' + f.until
        : f.since ? 'since ' + f.since : 'until ' + f.until);
    if (f.fresh) bits.push('today');
    if (f.unrecorded) bits.push('not recorded');
    if (f.sort === 'longest') bits.push('longest first');
    return bits.join(' · ');
  }

  function syncFacets() {
    const u = S.ui;
    if (!u) return;
    const summary = filterSummary();
    setText(u.stateChip, summary ? summary + '  ✕' : '');
    u.stateChip.title = summary ? 'clear filters — ' + summary : '';
    show(u.stateChip, !!summary);
  }

  async function refresh() {
    const mine = S.listSeq = (S.listSeq || 0) + 1;     // a slower answer to an older filter never paints over a newer one
    const d = await WB.get('/api/runs/list',
      {q: S.f.q, verdict: S.f.verdict, day: S.f.day, since: S.f.since,
       until: S.f.until, sort: S.f.sort,
       fresh: S.f.fresh ? 1 : 0, unrecorded: S.f.unrecorded ? 1 : 0,
       limit: S.f.limit}).catch(() => null);
    if (S.dead || mine !== S.listSeq || !d || d.error) return;
    S.data = d;
    S.stamp = d.stamp;
    paintTop();
    paintLedgerHead();
    syncFacets();
    paintList();
  }

  function clockTick() {
    if (S.dead || document.hidden || !S.live) return;
    let live = false;
    for (const r of (S.live.active || [])) {
      if (r.state !== 'running' && r.state !== 'reporting') continue;
      live = true;
      if (typeof r.elapsed_s === 'number') r.elapsed_s += 2;
      if (typeof r.age === 'number') r.age += 2;
      if (typeof r.eta_s === 'number' && r.eta_s > 0) r.eta_s = Math.max(0, r.eta_s - 2);
    }
    if (live) paintNow();
  }

  async function tick() {
    if (S.dead || S.inflight) return;
    S.inflight = true;
    try {
      const [L] = await Promise.all([WB.get('/api/runs/state').catch(() => null), fetchChat()]);
      if (S.dead || !L || L.error) return;
      S.live = L;
      paintTop();
      paintNow();
      overlay();
      applyFocus();
      // The ledger is re-read only when the file actually moved: a run
      // finished, or a verdict landed (from here, from pg.py, from anywhere).
      //
      // The project check is not paranoia. The shell reuses a mounted cell
      // whose (pane, cell-project) pair did not move, so changing the WINDOW's
      // project through the hash (#geoai/runs -> #workspace/runs) switches
      // which project WB.get talks to without ever remounting this pane. The
      // state route echoes the project it answered for; when that disagrees
      // with the ledger we are holding, the ledger is somebody else's.
      const moved = !S.data || S.data.project !== L.project;
      if (moved || (L.ledger && L.ledger.stamp !== S.stamp)) {
        if (moved) { S.editing = null; S.f.day = ''; S.f.since = '';
                     S.f.until = ''; S.f.limit = 150; }
        await refresh();
      }
    } finally { S.inflight = false; }
  }

  /* ── frame, built once ── */
  function skeleton(root) {
    const u = {root};
    u.cDisconnect = el('span', {class: 'tag'});
    u.cLegacy = el('span', {class: 'tag'});
    u.nowHead = el('h2', {}, 'Now');
    u.remoteNotice = el('div', {class: 'row', style: {gap: '6px', marginBottom: '8px'}},
      u.cDisconnect, u.cLegacy);
    u.railCounts = el('div', {class: 'rlCounts'}); u.railHist = el('div', {class: 'rlHist', title: 'Last 80 runs: green finished, red failed, grey stopped'});
    u.railHead = el('div', {class: 'rlHd'}, u.railCounts, u.railHist);
    u.mineWrap = el('div', {class: 'rlList'});
    u.elseWrap = el('div', {class: 'rlList'});
    u.nowEmptyA = el('div', {style: {fontSize: '14px', color: C('--dim')}});
    u.nowEmptyB = el('div', {class: 'faint', style: {marginTop: '6px', fontSize: '12px'}});
    u.nowEmpty = el('div', {class: 'card', style: {marginBottom: '14px'}},
      el('div', {class: 'empty'}, u.nowEmptyA, u.nowEmptyB));

    const ledHead = el('h2', {style: {display: 'inline'}}, 'Past runs');
    u.lhead = el('div', {class: 'card pad', style: {marginBottom: '10px'}});

    // The search box, the answered/unanswered segment, the "today" toggle,
    // the sort toggle and the "not recorded" filter are gone — a sentence to
    // the ask bar sets every one of them (see applyAsk below), and 100+ runs
    // is exactly the scale nobody scans chips at. What is left is the one
    // thing a sentence cannot BE: the receipt of what is currently applied,
    // and a one-click way to clear it.
    u.stateChip = el('button', {class: 'mini', style: {display: 'none'},
      onclick: () => {
        S.f = {q: '', verdict: 'any', day: '', since: '', until: '',
               sort: 'recent', fresh: false, unrecorded: false, limit: 150};
        syncFacets(); refresh();
      }});
    u.count = el('span', {class: 'faint', style: {fontSize: '11px'}});
    // NO justifyContent here. The state chip is display:none while idle, so
    // space-between put the count hard left with no chip and hard right with
    // one — the same number teleporting 1305px at 1500px on every filter and
    // clear. DESIGN.md 7: keep the same information in the same place.
    const bar = el('div', {class: 'row',
      style: {marginBottom: '4px', gap: '8px'}},
      u.stateChip, u.count);

    u.list = el('div');
    // 2026-10-04: past runs are this project's, folded shut until opened (The owner).
    u.pastCount = el('span', {class: 'chip'});
    const past = el('details', {class: 'runs-past'},
      el('summary', {class: 'row', style: {gap: '8px', cursor: 'pointer'}},
        ledHead, u.pastCount), u.lhead, bar, u.list);
    if (S.phone) { u.lhead.style.display = 'none'; bar.style.display = 'none'; }
    past.open = !!S.pastOpen || !!filterSummary();
    past.addEventListener('toggle', () => {
      if (filterSummary()) return;
      S.pastOpen = past.open;
      keepFolds();
    });
    u.past = past;
    // phone, a chat known: its finished runs, then the rest of the machine folded (paintChat)
    u.chatDone = el('div', {class: 'rph-chatdone', style: {display: 'none'}});
    u.elseNote = el('span', {class: 'rph-elsen'});
    u.elseFold = el('button', {class: 'rph-else', type: 'button', style: {display: 'none'},
      onclick: () => {
        S.elseOpen = !S.elseOpen;
        try { localStorage.setItem('wb.runs.phoneElse', S.elseOpen ? '1' : '0'); } catch (_) {}
        paintNow();
      }}, el('span', {}, 'Elsewhere'), u.elseNote, el('span', {class: 'grow'}), el('span', {class: 'rph-chev'}, '▾'));
    if (S.phone) root.append(u.nowHead, u.remoteNotice, u.railHead, u.mineWrap, u.chatDone, u.nowEmpty, u.elseFold, u.elseWrap, past);
    else root.append(u.nowHead, u.remoteNotice, u.railHead, u.mineWrap, u.nowEmpty, past);
    return u;
  }

  return {
    /* Reachable by sentence — PANE_CONTRACT.md § "Reachable by sentence".
       Called from mount() with whatever the ask bar parked for this pane, or
       null on an ordinary mount. It only writes S.f: it runs BEFORE the first
       fetch, so the pane's opening request is already the filtered one and
       there is no second round trip and no flash of the unfiltered ledger. */
    applyAsk(f) {
      if (!f) return;
      if (f.status)
        S.f.verdict = {answered: 'yes', unanswered: 'no', any: 'any'}[f.status] || 'any';
      if (f.q) S.f.q = f.q;
      if (f.day) S.f.day = f.day;
      if (f.since) S.f.since = f.since;
      if (f.until) S.f.until = f.until;
      if (f.sort) S.f.sort = f.sort;
      if (f.live) S.f.fresh = true;
      if (f.unrecorded) S.f.unrecorded = true;
    },

    async mount(root) {
      root.classList.add('runs-pane');
      /* The phone gets its own cards and rows (PHONE.md §3.3). Crossing the
         query remounts, so the pane is always the one built for its screen. */
      S.mq = matchMedia(PHONE_Q);
      S.phone = S.mq.matches;
      S.onMq = () => { if (S.mq.matches !== S.phone) WB.goTo('runs'); };
      S.mq.addEventListener('change', S.onMq);
      if (S.phone) {
        root.classList.add('runs-phone');
        if (!document.getElementById('wb-runs-phone-css'))
          document.head.append(el('style', {id: 'wb-runs-phone-css', html: PHONE_CSS}));
      }
      const ask = WB.askTake('runs');
      this.applyAsk(ask);
      S.dead = false; S.inflight = false; S.live = null; S.data = null;
      S.stamp = null; S.cards = new Map(); S.rails = new Map(); S.rows = new Map(); S.editing = null; S.chatSig = null;
      root.append(el('div', {class: 'empty'}, el('span', {class: 'spin'})));
      const [L, d] = await Promise.all([
        WB.get('/api/runs/state').catch(e => ({error: (e && e.message) || 'no response'})),
        WB.get('/api/runs/list', {q: S.f.q, verdict: S.f.verdict, day: S.f.day,
          since: S.f.since, until: S.f.until,
          sort: S.f.sort, fresh: S.f.fresh ? 1 : 0,
          unrecorded: S.f.unrecorded ? 1 : 0, limit: S.f.limit}).catch(e => ({error: (e && e.message) || 'no response'}))]);
      if (S.dead) return;
      WB.clear(root);
      if (!L || L.error) {
        root.append(el('div', {class: 'warn'},
          'run state unavailable: ' + ((L && L.error) || 'no response')));
        return;
      }
      S.ui = skeleton(root);
      S.live = L;
      await fetchChat();
      if (S.dead) return;
      if (d && !d.error) { S.data = d; S.stamp = d.stamp; }
      paintTop(); paintNow();
      if (S.data) { paintLedgerHead(); syncFacets(); paintList(); }
      else S.ui.list.append(el('div', {class: 'warn'}, 'ledger unavailable'));
      takeFocus(); applyFocus();
      // only the pane the ask actually targeted gets to refine the line
      if (ask) WB.askSaid(S.data ? S.data.matched + ' of ' + S.data.total + ' runs' : '');
      const pulse = window.WBpulse || (window.WB && WB.pulse);
      S.onVis = () => { if (!document.hidden && !S.dead) tick(); };
      document.addEventListener('visibilitychange', S.onVis);
      S.off = pulse ? pulse.on('runs_rev', S.onVis) : null;
      S.clock = pulse ? setInterval(clockTick, 2000) : null;
      S.timer = pulse ? null : setInterval(S.onVis, 2000);
    },

    unmount() {
      S.dead = true;
      if (S.mq) S.mq.removeEventListener('change', S.onMq);
      if (S.onVis) document.removeEventListener('visibilitychange', S.onVis);
      if (S.off) S.off();
      clearInterval(S.clock); clearInterval(S.timer); clearTimeout(S.flash);
      S.onVis = S.off = S.clock = S.timer = S.flash = S.ui = S.mq = S.onMq = null;
      S.cards = new Map(); S.rails = new Map(); S.rows = new Map();
    },

    onTheme() {
      // every colour was read through WB.css() at build time, so the cards,
      // the marks and the strip have to be rebuilt from the data we hold
      if (!S.ui) return;
      S.cards = new Map(); S.rails = new Map(); S.chatSig = null;
      WB.clear(S.ui.mineWrap); WB.clear(S.ui.elseWrap);
      paintTop(); paintNow();
      if (S.data) { paintLedgerHead(); syncFacets(); paintList(); }
    },
  };
})());
