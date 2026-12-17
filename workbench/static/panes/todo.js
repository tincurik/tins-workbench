/* Todo — the handoff surface between the user and an orchestrating session.
 *
 * ONE list, not two panes: an idea the user just dumped is a row in `inbox`,
 * and the SAME row — never a different one — grows an agent, a stage rail
 * and a token count once someone starts building it. Submitting has to be
 * frictionless (one box, Enter sends) because the whole feature fails if the
 * user has to think before dropping an idea in; reading it back has to be
 * equally cheap from a script, which is what workbench/panes/todo.py's
 * `main()` is for — this file is only the human side.
 *
 * The pane never picks a status for a fresh idea (`inbox` always). Status
 * itself is ONE control per card — a small chip coloured/glyphed by the
 * current status, a click away from the other four — not five buttons
 * fighting the title for the row. It never lets a human click through the
 * fine-grained `stage` rail — that is written by whatever agent is working
 * the item, and is drawn here as a read-only strip so a glance shows
 * queued/building/verifying/landed/committed without it being mistaken for
 * a control.
 *
 * CONCURRENCY: every item carries a `version`. An edit sends the version it
 * was drawn from; the server bumps it on every write and refuses (with the
 * fresh item handed back) a write that names a stale one. WB.post already
 * toasts the server's error text, so the only extra work here is refreshing
 * the stale row from what the server returns instead of leaving it wrong.
 *
 * No timers survive unmount but one setInterval, cleared there. No zoom
 * surfaces are created. Colours are all `var(--token)` strings so a theme
 * flip needs no special handling — the default remount-on-theme-change
 * behaviour is enough, so this pane does not implement onTheme.
 *
 * SCROLL INVARIANT — read before changing drawList, the poll, or the list
 * layout. This pane redraws by EMPTYING its scroll container and refilling it
 * (drawList -> WB.clear(listEl) -> re-append), and a 5s timer calls that on
 * its own. Emptying a scroll container drops its scrollHeight to 0, so the
 * browser clamps scrollTop to 0; refilling does NOT restore it. Any redraw
 * that fires while the user sits scrolled down therefore yanks them back to
 * the top. This has been reintroduced more than once by agents touching
 * unrelated things (the recency sort that put newest on top made it obvious
 * again). drawList() defends against it by capturing scrollParent(listEl)'s
 * scrollTop before the rebuild and restoring it after — do NOT remove that,
 * and if you add another path that empties listEl (or move the poll to a
 * shorter interval), wrap it the same way. A full diff-and-swap that never
 * empties the container would remove the hazard entirely, but the
 * capture/restore is the cheap guard that must stay until then.
 */
(() => {

const STATUSES = ['inbox', 'next', 'doing', 'done', 'dropped'];
const STATUS_LABEL = {inbox: 'Inbox', next: 'Next', doing: 'Doing',
  done: 'Done', dropped: 'Dropped'};
const isRadar = it => Array.isArray(it.tags) && it.tags.includes('radar')
  || /starred\s*\(radar\)|^radar:/i.test(it.wanted || '');
const STAGE_ORDER = ['queued', 'building', 'verifying', 'landed', 'committed'];
const STAGE_LABEL = {queued: 'Queued', building: 'Building',
  verifying: 'Verifying', landed: 'Landed', committed: 'Committed'};
// The poll waits this long after the last keystroke anywhere in the pane.
const TYPING_QUIET_MS = 4000;
// The header counts, in order: the flag key from /api/todo/list and its words.
const FLAG_KINDS = [
  ['needs_sentence', n => n + (n === 1 ? ' needs' : ' need') + ' a sentence'],
  ['built', n => n + ' built'],
  ['maybe_built', n => n + ' maybe built']];

// This workspace's own repo (see CLAUDE.md). A copy of the workbench running
// against a different clone would want to change this one constant.
const GITHUB_REPO = 'https://github.com/<owner>/workbench';

const CAPS = {fontSize: '9.5px', fontWeight: 700, letterSpacing: '.09em',
  textTransform: 'uppercase'};
const ELLIPSIS = {overflow: 'hidden', textOverflow: 'ellipsis',
  whiteSpace: 'nowrap', minWidth: 0};

function durAgo(s) {
  if (s === null || s === undefined || !isFinite(s)) return '';
  s = Math.max(0, s);
  if (s < 60) return Math.round(s) + 's ago';
  if (s < 3600) return Math.round(s / 60) + 'm ago';
  if (s < 86400) return Math.round(s / 3600) + 'h ago';
  return Math.round(s / 86400) + 'd ago';
}

function ageStr(iso) {
  if (!iso) return '';
  const t = Date.parse(String(iso).replace(' ', 'T'));
  if (!isFinite(t)) return '';
  const s = Math.max(0, (Date.now() - t) / 1000);
  return s < 5 ? 'just now' : durAgo(s);
}

function copyText(text, label) {
  if (navigator.clipboard) navigator.clipboard.writeText(text).catch(() => {});
  WB.toast((label || 'text') + ' copied');
}

/* The scrollable ancestor of a node (the cell body, wherever the console puts
   the overflow). drawList() rebuilds the whole list by emptying listEl and
   refilling it; emptying it collapses the scroll height to 0, so the browser
   clamps scrollTop to 0, and the 5s poll's rebuild would then dump a
   scrolled-down user back at the top on every tick. We capture this element's
   scrollTop before the rebuild and restore it after. */
function scrollParent(node) {
  let n = node && node.parentElement;
  while (n && n !== document.body) {
    const oy = getComputedStyle(n).overflowY;
    if (oy === 'auto' || oy === 'scroll') return n;
    n = n.parentElement;
  }
  return null;
}

/* Hand this item to an agent: mark the issue as in progress (`doing`) on the
 * Todo queue and flip this cell to an Agent pane with the issue already in the
 * composer, unsent, so the user reads it and hits Enter themselves. The Agent
 * pane rebuilds its composer from localStorage['wb-agent-draft:' + key] on mount
 * (see agent.js), and resolves `key` from WB.agentKey(project, cell) — the very
 * key this cell's agent uses. So we seed that key (minting one if the cell has
 * never held an agent) and seed the draft under it, then switch the pane. Whether
 * the cell already has a running conversation or gets a fresh one, the text lands
 * in its box.
 *
 * The draft LEADS with a short brief telling the agent this is a Todo item and
 * how to close it out — the one-line CLI that marks it done, run from the
 * workspace root — so a task worked in an agent pane comes back off the queue
 * on its own instead of the user having to remember to click ✓. The task text
 * (title, then body) follows. Everything stays unsent; the user reads the
 * brief and the task and decides when to press Enter.
 *
 * Agents often stop before that CLI step, so the brief also asks for the id in
 * every commit subject. A commit that names it puts "Built: <sha> <subject>"
 * on the card (panes/_todo_flags.py `built`), and the user closes it with one
 * tap (2026-10-06, unit todo-loop). */
function agentBrief(it) {
  const id = it.id;
  const project = it.project || 'workspace';
  const proj = project === 'workspace' ? '' : ' --project ' + project;
  const tag = '(todo ' + id + ')';
  return 'This is a task from the Workbench Todo queue (id ' + id +
    ', project ' + project + '). End the subject of every commit for this ' +
    'task with ' + tag + ', e.g. "Reader: swipe between pages ' + tag +
    '"; the Todo card then shows the commit. Work it to completion, and once it is ' +
    'genuinely done and verified, mark it complete by running from the ' +
    'workspace root:\n' +
    '    python workbench/panes/todo.py' + proj + ' done ' + id +
    ' --note "<one line on what you did>"\n' +
    'Do not mark it done until it actually works. The task:';
}
async function openInAgent(it) {
  if (it && it.status !== 'doing') {
    try {
      const r = await WB.post('/api/todo/status', {
        id: it.id,
        v: it.version,
        status: 'doing',
        ledger: it.project || 'workspace',
      });
      if (r && r.item) Object.assign(it, r.item);
    } catch (_) {}
    it.status = 'doing';
    if (!it.stage) it.stage = 'queued';
  }
  // Match Agent.mount's ctx.cellKey; indices change when neighboring cells close.
  const cell = (WB.cell && WB.cell.key) ||
    ((WB.cell && typeof WB.cell.index === 'number') ? WB.cell.index : 0);
  const kk = WB.agentKey(WB.project, cell);
  let key = null;
  try { key = localStorage.getItem(kk); } catch (_) {}
  if (!key) {
    key = 'wb-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    try { localStorage.setItem(kk, key); } catch (_) {}
  }
  const task = it.title + (it.body ? '\n\n' + it.body : '');
  const text = agentBrief(it) + '\n\n' + task;
  try { localStorage.setItem('wb-agent-draft:' + key, text); } catch (_) {}
  WB.goTo('agent');
}

/* A commit sha cannot be opened in an editor — it names no file — so this
 * reuses the two actions the artifacts pane already uses for its own
 * un-openable-locally links: copy, and an explicit external link the user
 * clicks themselves. */
function shaChips(sha) {
  return WB.el('span', {class: 'row', style: {gap: '4px', flexWrap: 'nowrap'}},
    WB.el('button', {class: 'chip', style: {cursor: 'pointer'},
      title: 'click: copy the full sha\n' + sha,
      onclick: () => copyText(sha, 'commit sha')}, sha.slice(0, 10)),
    WB.el('a', {href: GITHUB_REPO + '/commit/' + encodeURIComponent(sha),
      target: '_blank', rel: 'noopener noreferrer', class: 'mini',
      style: {fontSize: '9.5px', padding: '1px 6px', textDecoration: 'none'},
      title: 'open this commit on github.com — a private repo; opens if ' +
             'you are signed in there'},
      'GitHub ↗'));
}

WB.registerPane('todo', {

  async mount(root, ctx) {
    const el = WB.el;
    const S = this._S = {items: [], counts: {}, pricingNote: '', ui: new Map(),
      // 'doing' is in the default view because this pane is also the
      // build tracker — hiding in-flight work is the one thing it must
      // not do. With four items building, the old default showed
      // "Nothing matches that."
      active: new Set(['inbox', 'next', 'doing']), showDropped: false, showRadar: false, q: '',
      flagCounts: {}, flagOnly: null, timer: null, typedAt: 0, dead: false};
    // The status buttons persist (workbench/CLAUDE.md "A switched setting stays switched").
    const FILTERS_KEY = 'wb.todo.filters';
    try {
      const f = JSON.parse(localStorage.getItem(FILTERS_KEY) || 'null');
      if (f && Array.isArray(f.active)) {
        S.active = new Set(f.active); S.showDropped = !!f.showDropped; S.showRadar = !!f.showRadar;
      }
    } catch (_) {}
    const keepFilters = () => {
      try { localStorage.setItem(FILTERS_KEY, JSON.stringify({active: [...S.active], showDropped: S.showDropped, showRadar: S.showRadar})); }
      catch (_) {}
    };

    root.append(el('div', {class: 'empty'}, el('span', {class: 'spin'})));
    const first = await WB.get('/api/todo/list').catch(e => ({error: (e && e.message) || 'could not load todos'}));
    WB.clear(root);
    if (S.dead) return;
    if (!first || first.error) { root.append(el('div', {class: 'warn'}, (first && first.error) || 'could not load todos')); return; }

    /* ── composer: one box, always visible, keeps focus after submit ── */
    const ta = el('textarea', {rows: 2, 'data-wb': 'composer',
      placeholder: document.documentElement.classList.contains('phone-shell')
        ? 'Dump an idea… first line is the title.'
        : 'Dump an idea… first line is the title. Enter adds it, Shift+Enter for a new line.',
      style: {width: '100%', resize: 'none', border: 0, background: 'none',
        fontSize: '13px', padding: '2px', outline: 'none', minHeight: '38px',
        maxHeight: '170px', overflowY: 'auto'}});
    const autoGrow = () => { ta.style.height = 'auto';
      ta.style.height = Math.min(ta.scrollHeight, 170) + 'px'; };
    ta.addEventListener('input', autoGrow);
    ta.addEventListener('keydown', e => {
      if (e.key !== 'Enter' || e.shiftKey) return;
      if (e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      /* Push to talk lands here (todo muwnvxrz8mm, static/ptt.js): when no chat is on screen, or the box has the focus and the
         pointer is over this pane. His todo asked for transcription, so the words wait in the box to be read and his own Enter
         adds them; ptt.js's Enter is the script's, not his. */
      if (!e.isTrusted) { ta.focus(); return; }
      submit();
    });
    root.addEventListener('pointerenter', () => ta.setAttribute('data-ptt', ''));
    root.addEventListener('pointerleave', () => ta.removeAttribute('data-ptt'));   // heading for the chat beside it: dictation goes there
    const addBtn = el('button', {class: 'mini', 'data-wb': 'add',
      style: {fontWeight: 600, background: 'var(--accent)',
        borderColor: 'var(--accent)', color: '#fff'},
      onclick: () => submit()}, 'Add');
    const composer = el('div', {'data-ptt-pane': '', style: {border: '1px solid var(--line)',
      borderRadius: '10px', background: 'var(--panel)', padding: '8px 10px',
      marginBottom: '10px'}},
      ta,
      el('div', {class: 'row', style: {justifyContent: 'flex-end', marginTop: '5px'}},
        el('span', {class: 'faint phone-hide', style: {fontSize: '10px', marginRight: 'auto'}},
          'Enter to add · Shift+Enter for a new line'),
        addBtn));
    root.append(composer);

    async function submit() {
      const raw = ta.value.replace(/^\n+/, '').replace(/\s+$/, '');
      if (!raw.trim()) return;
      const nl = raw.indexOf('\n');
      const title = (nl === -1 ? raw : raw.slice(0, nl)).trim();
      const body = nl === -1 ? '' : raw.slice(nl + 1).trim();
      if (!title) return;
      ta.value = ''; autoGrow();
      // typed here = the owner's own: stamped (panes/todo.py `wanted`; only stamped rows are listed)
      const d = new Date(), dm = String(d.getDate()).padStart(2, '0') + '-' + String(d.getMonth() + 1).padStart(2, '0');
      const r = await WB.post('/api/todo/add', {title, body, wanted: 'The owner, typed in the todo box ' + dm}).catch(() => null);
      if (S.dead) return;
      if (r && !r.error) await refresh();
      else if (!ta.value.trim()) { ta.value = raw; autoGrow(); }   // not saved: the idea goes back in the box, not lost
      if (!S.dead) ta.focus({preventScroll: true});
    }

    /* ── segmented status control + filter ── */
    const segRow = el('div', {class: 'row todo-segs', style: {gap: '6px'}});
    const flagLine = el('div', {class: 'row', 'data-wb': 'flag-counts',
      style: {gap: '6px', marginTop: '7px', flexWrap: 'wrap'}});
    const showLine = el('div', {class: 'row', 'data-wb': 'flag-showing',
      style: {gap: '8px', marginTop: '7px', display: 'none'}});
    const filterBox = el('input', {type: 'search', class: 'grow', 'data-wb': 'filter',
      style: {minWidth: '150px'},
      placeholder: 'filter title, body, area, tags…'});
    root.append(el('div', {class: 'card pad', style: {marginBottom: '10px',
      padding: '9px 11px'}},
      segRow, flagLine, showLine,
      el('div', {class: 'row', style: {marginTop: '8px'}}, filterBox)));
    filterBox.addEventListener('input', () => {
      S.q = filterBox.value.trim().toLowerCase(); drawList();
    });

    const listEl = el('div');
    root.append(listEl);

    /* ── data plumbing ── */
    // Newest data wins (bughunt Q2-32, 01-11): a poll GET that started before an action and resolved after the action's
    // own refresh re-applied the old list, so the item flipped back. Every apply and every refresh takes a generation; a
    // refresh whose generation is no longer the newest drops its answer.
    let _gen = 0;
    function apply(d) {
      _gen++;
      S.items = d.items || [];
      S.counts = d.counts || {};
      S.pricingNote = d.pricing_note || '';
      S.flagCounts = d.flag_counts || {};
      drawList();
    }
    /* A poll with nothing new redraws nothing, once a minute at most for the ages on the rows: the rebuild took away text he
       was selecting, the hover under the pointer and any scroll still moving (todo mvwjwzjl6b2 "bug scrolling todo pane"). */
    async function refresh(poll) {
      const g = ++_gen;
      const d = await WB.get('/api/todo/list').catch(() => null);
      if (S.dead || g !== _gen) return;
      if (!d || d.error) return;
      const sig = JSON.stringify(d);
      if (poll && sig === S.sig && Date.now() - S.drawnAt < 60000) return;
      S.sig = sig; S.drawnAt = Date.now();
      apply(d);
    }

    function drawSegs() {
      // A count that reaches zero (the last one marked done) drops its filter
      // before anything below reads it.
      if (S.flagOnly && !S.flagCounts[S.flagOnly]) S.flagOnly = null;
      const radarCount = S.items.filter(it => it.status === 'inbox' && isRadar(it)).length;
      const cleanCounts = {...S.counts, inbox: Math.max(0, (S.counts.inbox || 0) - radarCount)};
      // A flag or Radar filter replaces the status filter (see visible).
      const flagged = !!S.flagOnly;
      const inRadar = !flagged && S.showRadar;
      const dim = (flagged || inRadar) ? {opacity: .45} : {};
      const flagTitle = 'A filter is on. Tap to see the list by status.';
      WB.clear(segRow);
      STATUSES.slice(0, 4).forEach(s => {
        segRow.append(el('button', {class: 'mini', style: dim,
          'aria-pressed': String(!flagged && !inRadar && S.active.has(s)),
          title: (flagged || inRadar) ? flagTitle : '',
          onclick: () => {
            if (flagged || inRadar) { S.flagOnly = null; S.showRadar = false; S.active.add(s); }
            else S.active.has(s) ? S.active.delete(s) : S.active.add(s);
            keepFilters();
            drawList();
          }},
          STATUS_LABEL[s],
          el('span', {class: 'mono', style: {marginLeft: '6px', opacity: .72,
            fontSize: '10px'}}, cleanCounts[s] || 0)));
      });
      if (radarCount > 0 || S.showRadar) {
        segRow.append(el('button', {class: 'mini', 'data-wb': 'todo-radar',
          style: flagged ? {opacity: .45} : {},
          'aria-pressed': String(inRadar),
          title: 'Radar-starred bookmarks (kept separate from Inbox)',
          onclick: () => {
            S.flagOnly = null;
            S.showRadar = !S.showRadar;
            keepFilters();
            drawList();
          }},
          'Radar',
          el('span', {class: 'mono', style: {marginLeft: '6px', opacity: .72,
            fontSize: '10px'}}, radarCount)));
      }
      segRow.append(el('button', {class: 'mini',
        style: {marginLeft: 'auto', opacity: (flagged || inRadar) ? .45 : .8},
        'aria-pressed': String(!flagged && !inRadar && S.showDropped),
        title: (flagged || inRadar) ? flagTitle : 'dropped items are hidden by default',
        onclick: () => {
          if (flagged || inRadar) { S.flagOnly = null; S.showRadar = false; S.showDropped = true; }
          else S.showDropped = !S.showDropped;
          keepFilters();
          drawList();
        }},
        'Dropped',
        el('span', {class: 'mono', style: {marginLeft: '6px', opacity: .72,
          fontSize: '10px'}}, S.counts.dropped || 0)));
      // How many open ideas are not ready for an agent yet, how many a
      // commit names, and how many look already built. Each count is a
      // toggle: tap shows only those cards, tap again shows the list.
      // Hidden when all are zero. While one is on, a line under it says so
      // and its ✕ brings the list back.
      WB.clear(flagLine);
      for (const [k, label] of FLAG_KINDS) {
        const n = S.flagCounts[k] || 0;
        if (!n) continue;
        const on = S.flagOnly === k;
        flagLine.append(el('button', {class: 'mini', 'data-wb': 'flag-filter-' + k,
          'aria-pressed': String(on),
          title: on ? 'Show the whole list again' : 'Show only these cards',
          onclick: () => { S.flagOnly = on ? null : k; drawList(); }}, label(n)));
      }
      flagLine.style.display = flagLine.childNodes.length ? '' : 'none';
      WB.clear(showLine);
      if (flagged) {
        const label = FLAG_KINDS.find(f => f[0] === S.flagOnly)[1];
        showLine.append(
          el('span', {class: 'muted', style: {fontSize: '11.5px'}},
            'Showing only: ' + label(S.flagCounts[S.flagOnly])),
          el('button', {class: 'mini', 'data-wb': 'flag-clear',
            'aria-label': 'Show the whole list', title: 'Show the whole list',
            onclick: () => { S.flagOnly = null; drawList(); }}, '✕'));
      }
      showLine.style.display = flagged ? '' : 'none';
    }

    function visible() {
      const q = S.q, only = S.flagOnly;
      return S.items.filter(it => {
        // A flag filter replaces the status filter: flags sit only on open
        // items, and a doing item with a Built flag must not hide behind it.
        if (only) { if (!(it.flags && it.flags[only])) return false; }
        else if (S.showRadar) { if (!(it.status === 'inbox' && isRadar(it))) return false; }
        else if (it.status === 'dropped') { if (!S.showDropped) return false; }
        else if (it.status === 'inbox' && isRadar(it)) return false;
        else if (!S.active.has(it.status)) return false;
        if (!q) return true;
        const hay = [it.title, it.body, it.area, ...(it.tags || [])]
          .join(' ').toLowerCase();
        return hay.includes(q);
      });
    }

    /* Status is ONE control now, not five. A chip shows the current status as
       colour + glyph — readable at a glance without reading the word — and a
       click opens a one-row picker with the other four; picking one of them,
       clicking the chip again, or the next poll's redraw all close it. Fill
       (not just colour) is reserved for 'doing': the one status that should
       visibly jump off a card among otherwise-quiet ones. Done and dropped
       stay unfilled and use the sanctioned status pair (--gain/--loss) so a
       column of finished items reads as a calm record, not a wall of colour. */
    const STATUS_META = {
      inbox:   {glyph: '○', color: 'var(--faint)'},
      next:    {glyph: '◆', color: 'var(--dim)'},
      doing:   {glyph: '●', color: 'var(--accent)', fill: true},
      done:    {glyph: '✓', color: 'var(--gain)'},
      dropped: {glyph: '✕', color: 'var(--loss)'},
    };

    function statusChip(it, rs, redraw) {
      const m = STATUS_META[it.status] || STATUS_META.inbox;
      return el('button', {class: 'tag', 'data-wb': 'status-chip',
          style: {cursor: 'pointer', flex: '0 0 auto',
          background: m.fill ? m.color : 'transparent',
          color: m.fill ? '#fff' : m.color, borderColor: m.color},
        'aria-pressed': String(!!rs.statusOpen),
        title: 'click to change status',
        onclick: () => { rs.statusOpen = !rs.statusOpen; redraw(); }},
        // one string, not two child nodes: adjacent text-node children of a
        // flex box collapse into a single anonymous box, so gap would not
        // have put any space between a bare glyph and the label.
        m.glyph + ' ' + (STATUS_LABEL[it.status] || it.status));
    }

    function statusPicker(it, rs, redraw) {
      return el('div', {class: 'row',
        style: {gap: '4px', marginTop: '6px', flexWrap: 'wrap'}},
        ...STATUSES.map(s => {
          const m = STATUS_META[s];
          return el('button', {class: 'mini',
            style: {fontSize: '10px', padding: '2px 8px'},
            'aria-pressed': String(it.status === s),
            onclick: async () => {
              rs.statusOpen = false;
              if (it.status === s) { redraw(); return; }
              const r = await WB.post('/api/todo/status',
                {id: it.id, v: it.version, status: s}).catch(() => null);
              if (S.dead) return;
              if (r && !r.error) await refresh();
              else { if (r && r.item) Object.assign(it, r.item); redraw(); }
            }}, m.glyph + ' ' + STATUS_LABEL[s]);
        }));
    }

    /* One-click status shortcuts for the two "close it out" moves the status
       picker used to be the only way to reach: ✓ marks it done, ✕ archives it
       (the 'dropped' bucket — hidden by default, shown behind the Dropped
       toggle). Same endpoint and same colours as the picker; the current
       status shows filled so it reads as a toggle, and clicking the status it
       already has is a no-op rather than a needless write. */
    function quickStatus(it, rs, redraw, s, glyph, label) {
      const m = STATUS_META[s];
      const on = it.status === s;
      return el('button', {class: 'mini', 'data-wb': 'todo-' + s,
        'aria-pressed': String(on), 'aria-label': label + ': ' + it.title,
        style: {flex: '0 0 auto', padding: '2px 8px', lineHeight: 1.5,
          background: on ? m.color : 'transparent',
          color: on ? '#fff' : m.color, borderColor: m.color},
        title: label,
        onclick: async () => {
          if (it.status === s) return;
          const r = await WB.post('/api/todo/status',
            {id: it.id, v: it.version, status: s}).catch(() => null);
          if (S.dead) return;
          if (r && !r.error) await refresh();
          else { if (r && r.item) Object.assign(it, r.item); redraw(); }
        }}, glyph);
    }

    function stageRail(it) {
      const idx = STAGE_ORDER.indexOf(it.stage);
      return el('div', {class: 'row', style: {gap: '4px', marginTop: '6px'},
        'data-wb': 'stage-rail', 'data-stage': it.stage || '',
        title: 'set by whichever agent is working this item, not clicked here'},
        ...STAGE_ORDER.map((s, i) => {
          const on = i === idx, past = idx >= 0 && i < idx;
          return el('span', {class: 'tag', style: {
            background: on ? 'var(--accent)' : (past ? 'var(--sunk)' : 'transparent'),
            color: on ? '#fff' : (past ? 'var(--dim)' : 'var(--faint)'),
            borderColor: on ? 'var(--accent)' : 'var(--line)'}}, STAGE_LABEL[s]);
        }));
    }

    function agentsBlock(it) {
      const u = it.usage || {};
      const wrap = el('div', {style: {marginTop: '6px', padding: '6px 8px',
        background: 'var(--sunk)', borderRadius: '7px'}});
      wrap.append(el('div', {class: 'row', style: {gap: '7px'}},
        el('span', {class: 'chip', title: 'total output tokens across every ' +
          'agent linked to this item — the honest measure of how much ' +
          'work happened'}, WB.fmt.n(u.tok_out || 0) + ' out'),
        el('span', {class: 'chip', title: 'assistant turns, summed across agents'},
          (u.turns || 0) + ' turns'),
        el('span', {class: 'chip', style: {opacity: .85},
          title: 'cache-read tokens — by far the largest raw number, but ' +
                 'the cheapest per token, so it is kept out of the headline'},
          WB.fmt.n(u.cache_read || 0) + ' cache-read'),
        // The honesty this used to need a whole paragraph above the list for
        // now rides as a tooltip on the one figure it actually explains.
        el('span', {class: 'chip',
          title: S.pricingNote || 'a relative share across token types, not a bill'},
          '≈' + (u.weighted || 0).toFixed(2) + ' weighted')));
      (it.agents || []).forEach(a => {
        const au = a.usage || {};
        const live = au.maybe_running === true && !a.ended;
        const note = a.ended ? 'ended ' + ageStr(a.ended)
          : au.found === false ? (au.note || 'no transcript found for this agent yet')
          : au.age_s != null ? 'last wrote ' + durAgo(au.age_s)
          : (au.note || '');
        wrap.append(el('div', {class: 'row',
          style: {gap: '6px', marginTop: '5px', flexWrap: 'nowrap'}},
          live ? el('span', {title: note, style: {width: '6px', height: '6px',
            borderRadius: '50%', background: 'var(--gain)', flex: '0 0 auto'}}) : null,
          el('button', {class: 'chip', style: {cursor: 'pointer', flex: '0 0 auto'},
            title: 'click: copy the full agent id\n' + (a.agent_id || ''),
            onclick: () => copyText(a.agent_id || '', 'agent id')},
            (a.agent_id || '?').slice(0, 10)),
          a.model ? el('span', {class: 'faint', style: {fontSize: '10px',
            flex: '0 0 auto'}}, a.model) : null,
          el('span', {class: 'faint', style: {fontSize: '10px', ...ELLIPSIS},
            title: note}, note)));
      });
      return wrap;
    }

    /* Log is the point of the pane, but an empty one is not information — it
       is exactly the noise this pass exists to remove. With entries it is a
       normal bordered counter, as findable as every other control here. With
       none it shrinks to a borderless, faint sliver: still one click from
       logging the first thing (nothing else in this pane can), but it never
       sits on a card that has nothing to report and says so anyway. */
    function logControl(it, rs, redraw) {
      const n = (it.log || []).length;
      return el('button', {class: n ? 'mini' : null, 'data-wb': 'log-toggle',
        style: n ? {fontSize: '10px', padding: '2px 8px', flex: '0 0 auto'}
                 : {fontSize: '10px', padding: '2px 3px', border: 0, flex: '0 0 auto',
                    background: 'none', color: 'var(--faint)', cursor: 'pointer'},
        'aria-pressed': String(!!rs.logOpen),
        title: n ? 'what was done, and the commit it landed in' : 'log what happened',
        onclick: () => { rs.logOpen = !rs.logOpen; rs.noteFocus = rs.logOpen; redraw(); }},
        n ? (n + (n === 1 ? ' note' : ' notes')) : '+ note');
    }

    function logPanel(it, rs, redraw) {
      const log = it.log || [];
      const box = el('div', {style: {marginTop: '6px', display: 'flex',
        flexDirection: 'column', gap: '7px'}});
      if (!log.length)
        box.append(el('div', {class: 'faint', style: {fontSize: '11px'}},
          'Nothing logged yet — this is where "what was done" shows up.'));
      log.forEach(l => {
        box.append(el('div', {style: {fontSize: '11.5px', lineHeight: 1.45}},
          el('div', {class: 'row', style: {gap: '6px', flexWrap: 'nowrap'}},
            el('span', {class: 'faint mono', style: {fontSize: '10px',
              flex: '0 0 auto'}}, ageStr(l.when)),
            l.commit ? shaChips(l.commit) : null),
          l.note ? el('div', {class: 'muted', style: {marginTop: '2px',
            whiteSpace: 'pre-wrap', wordBreak: 'break-word'}}, l.note) : null));
      });

      const noteIn = el('textarea', {rows: '2',
        placeholder: 'log what happened…'});
      if (rs.noteFocus) {                      // the click that opened it means to write: the keys go here
        rs.noteFocus = false;
        requestAnimationFrame(() => { if (!S.dead && noteIn.isConnected) try { noteIn.focus({preventScroll: true}); } catch (_) {} });
      }
      const commitIn = el('input', {type: 'text', placeholder: 'commit sha (optional)'});
      const status = el('span', {class: 'faint mono', style: {fontSize: '10px'}});
      const save = async () => {
        const note = noteIn.value.trim(), commit = commitIn.value.trim();
        if (!note && !commit) return;
        const r = await WB.post('/api/todo/note',
          {id: it.id, v: it.version, note, commit}).catch(() => null);
        if (S.dead) return;
        if (!r || r.error) {
          status.textContent = (r && r.error) || 'could not save note';
          if (r && r.item) Object.assign(it, r.item);
          return;
        }
        rs.logOpen = true;
        await refresh();
      };
      box.append(el('div', {class: 'col', style: {gap: '5px', marginTop: '2px'}},
        noteIn, el('div', {class: 'row', style: {gap: '6px'}},
          commitIn,
          el('button', {class: 'mini', 'data-wb': 'log-add-note',
            style: {flex: '0 0 auto'}, onclick: save},
            'Add note'),
          status)));
      return box;
    }

    function editForm(it, rs, redraw) {
      const titleIn = el('input', {type: 'text', maxlength: '200'});
      titleIn.value = it.title;
      const bodyIn = el('textarea', {rows: '3',
        placeholder: '(optional) more detail…'});
      bodyIn.value = it.body || '';
      const areaIn = el('input', {type: 'text',
        placeholder: 'area — which pane or subsystem'});
      areaIn.value = it.area || '';
      const tagsIn = el('input', {type: 'text',
        placeholder: 'tags, comma separated'});
      tagsIn.value = (it.tags || []).join(', ');
      const status = el('span', {class: 'faint mono', style: {fontSize: '10px'}});

      const save = async () => {
        const r = await WB.post('/api/todo/edit', {id: it.id, v: it.version,
          title: titleIn.value, body: bodyIn.value, area: areaIn.value,
          tags: tagsIn.value}).catch(() => null);
        if (S.dead) return;
        if (!r || r.error) {
          status.textContent = (r && r.error) || 'could not save';
          if (r && r.item) Object.assign(it, r.item);
          return;
        }
        if (r.item) Object.assign(it, r.item);
        rs.editing = false;
        await refresh();
      };
      const wrap = el('div', {style: {display: 'flex', flexDirection: 'column',
        gap: '6px'}},
        titleIn, bodyIn,
        el('div', {class: 'row', style: {gap: '6px'}}, areaIn, tagsIn),
        el('div', {class: 'row', style: {gap: '6px', marginTop: '2px'}},
          el('button', {class: 'mini', 'data-wb': 'edit-save', style: {fontWeight: 600,
            background: 'var(--accent)', borderColor: 'var(--accent)', color: '#fff'},
            onclick: save}, 'Save'),
          el('button', {class: 'mini', 'data-wb': 'edit-cancel',
            onclick: () => { rs.editing = false; redraw(); }}, 'Cancel'),
          status));
      const first = rs.focusBody ? bodyIn : titleIn;
      rs.focusBody = false;
      setTimeout(() => { if (!S.dead && first.isConnected) try { first.focus({preventScroll: true}); } catch (_) {} }, 0);
      return wrap;
    }

    /* Flags (computed by the server on every list, never stored): an idea
       too short for an agent to pick up, a commit that names the idea's id,
       and a commit that looks like it already built the idea. Each is one tap. Nothing here changes an item
       unless the owner taps: Mark done goes through the ordinary status route with
       the commit in the log, Not it stores that commit on the item so the
       flag skips it from then on. */
    function flagRow(it, rs, redraw) {
      const f = it.flags || {};
      const out = [];
      if (f.needs_sentence)
        out.push(el('button', {class: 'tag', 'data-wb': 'flag-sentence',
          style: {cursor: 'pointer', color: 'var(--accent)', borderColor: 'var(--accent)',
            borderStyle: 'dashed', background: 'transparent'},
          title: 'One or two words and no body: an agent cannot build this ' +
                 'without asking. Tap to add a sentence.',
          onclick: () => { rs.editing = true; rs.focusBody = true; redraw(); }},
          '✎ Needs a sentence'));
      // Built (a commit names the id) and Maybe built (shared rare title
      // words) are one box: the label, the commit, Mark done, and a dismiss
      // that stores the sha in not_built. An item has at most one of them.
      const idHit = !!f.built;
      const mb = f.built || f.maybe_built;
      if (mb) {
        const post = async (route, body) => {
          const r = await WB.post(route, Object.assign({id: it.id, v: it.version,
            ledger: it.project || 'workspace'}, body)).catch(() => null);
          if (S.dead) return;
          if (r && !r.error) await refresh();
          else { if (r && r.item) Object.assign(it, r.item); redraw(); }
        };
        out.push(el('div', {'data-wb': idHit ? 'flag-built-id' : 'flag-built',
          style: {display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '6px',
            padding: '5px 8px', borderRadius: '7px', background: 'var(--sunk)',
            borderLeft: idHit ? '3px solid var(--gain)' : '',
            minWidth: 0, flex: '1 1 auto'}},
          el('span', {class: idHit ? '' : 'faint', style: {...CAPS, flex: '0 0 auto',
            color: idHit ? 'var(--gain)' : ''}}, idHit ? 'Built' : 'Maybe built'),
          el('span', {class: 'row', style: {gap: '6px', flexWrap: 'nowrap', minWidth: 0,
              flex: '1 1 180px'},
            title: mb.subject + '\n' + mb.date + ' · matched ' + mb.why},
            el('span', {class: 'mono', style: {fontSize: '10.5px', flex: '0 0 auto'}},
              mb.short),
            el('span', {style: {fontSize: '12px', ...ELLIPSIS}}, mb.subject)),
          el('span', {class: 'row', style: {gap: '6px', marginLeft: 'auto',
              flexWrap: 'nowrap'}},
            el('button', {class: 'mini', 'data-wb': 'flag-built-done',
              style: {color: 'var(--gain)', borderColor: 'var(--gain)'},
              title: 'Mark this item done, with ' + mb.short + ' in its log',
              onclick: () => post('/api/todo/status', {status: 'done', commit: mb.sha,
                note: 'Built in ' + mb.short + ' "' + mb.subject + '" (' + mb.date +
                      '). Marked done from the ' + (idHit ? 'built' : 'maybe-built') +
                      ' flag, matched ' + mb.why + '.'})},
              '✓ Mark done'),
            el('button', {class: 'mini', 'data-wb': 'flag-built-notit',
              title: idHit ? 'Not finished with this commit; show the next one that names the id'
                           : 'This commit did not build it; stop suggesting it for this item',
              onclick: () => post('/api/todo/not-built', {commit: mb.sha})},
              idHit ? 'Not yet' : 'Not it'))));
      }
      if (!out.length) return null;
      return el('div', {class: 'row', 'data-wb': 'flags',
        style: {gap: '6px', marginTop: '6px', flexWrap: 'wrap'}}, ...out);
    }

    function itemBody(it, rs, redraw) {
      if (rs.editing) return [editForm(it, rs, redraw)];

      const nodes = [];

      /* Header: the title leads, at 13.5px bold, then status (glance-readable
         colour + glyph) and the age. The list is ordered most-recent-first
         within each status now (2026-09-10), so the old manual up/down rank
         buttons are gone — recency is the order, nothing to nudge. */
      nodes.push(el('div', {class: 'row',
        style: {gap: '6px', flexWrap: 'nowrap', alignItems: 'flex-start'}},
        el('div', {class: 'grow', 'data-wb': 'title-edit',
          style: {minWidth: 0, cursor: 'pointer',
          fontWeight: 650, fontSize: '13.5px', lineHeight: 1.35,
          wordBreak: 'break-word'},
          title: 'click to edit',
          onclick: () => { rs.editing = true; redraw(); }}, it.title),
        statusChip(it, rs, redraw),
        el('span', {class: 'faint mono', style: {fontSize: '10px',
          flex: '0 0 auto', whiteSpace: 'nowrap'}}, ageStr(it.created) + (it.sent ? ' · ' + [it.sent.name, it.sent.dev].filter(Boolean).join(' ') : ''))));
      if (rs.statusOpen) nodes.push(statusPicker(it, rs, redraw));
      const flags = flagRow(it, rs, redraw);
      if (flags) nodes.push(flags);

      if (it.body)
        nodes.push(el('div', {class: 'muted', 'data-wb': 'body-edit',
          style: {fontSize: '12px',
          lineHeight: 1.5, marginTop: '4px', whiteSpace: 'pre-wrap',
          wordBreak: 'break-word', cursor: 'pointer'},
          title: 'click to edit',
          onclick: () => { rs.editing = true; redraw(); }}, it.body));

      /* One thin meta row: area/tags/liveness on the left, the log control
         (findable when it has something, near-invisible when it doesn't) on
         the right. This is the only row an item with no body, no agent and
         no log ever grows beyond the header — which is the whole point. */
      const tagCluster = [];
      if (it.area) tagCluster.push(el('span', {class: 'tag'}, it.area));
      (it.tags || []).forEach(t => tagCluster.push(el('span', {class: 'chip'}, t)));
      if (it.maybe_running)
        tagCluster.push(el('span', {class: 'chip', style: {color: 'var(--gain)'},
          title: 'inferred from a transcript that wrote in the last 2 minutes ' +
                 '— not a confirmed running process'}, '● maybe running'));
      nodes.push(el('div', {class: 'row', style: {gap: '5px', marginTop: '6px',
          justifyContent: 'space-between', flexWrap: 'wrap'}},
        el('div', {class: 'row', style: {gap: '5px', flexWrap: 'wrap', minWidth: 0}},
          ...tagCluster),
        el('div', {class: 'row', style: {gap: '6px', flexWrap: 'wrap',
            justifyContent: 'flex-end'}},
          logControl(it, rs, redraw),
          quickStatus(it, rs, redraw, 'done', '✓', 'Mark done'),
          // ✕ archives (status 'dropped', hidden by default) — the only
          // "remove it from view" move now. There is deliberately no hard
          // Delete button: archive is reversible (flip it back from the
          // Dropped view), a permanent delete is not, and the CLI still has
          // /api/todo/delete for the rare real removal. Removed 2026-09-10.
          quickStatus(it, rs, redraw, 'dropped', '✕', 'Archive'),
          // Styled like the composer Add / edit Save buttons (accent fill):
          // the Agent hand-off is the primary action on a card, so it reads
          // as the one filled button among the quiet outline controls.
          el('button', {class: 'mini', 'data-wb': 'todo-agent',
            style: {fontWeight: 600, background: 'var(--accent)',
              borderColor: 'var(--accent)', color: '#fff'},
            title: 'Open this item in an Agent pane — the text lands in the ' +
                   'composer unsent, ready for you to read and send',
            'aria-label': 'Open in agent: ' + it.title,
            onclick: () => openInAgent(it)}, 'Agent'))));

      if (it.status === 'doing') nodes.push(stageRail(it));
      if (it.agents && it.agents.length) nodes.push(agentsBlock(it));
      if (rs.logOpen) nodes.push(logPanel(it, rs, redraw));
      return nodes;
    }

    function itemRow(it) {
      const card = el('div', {class: 'card', 'data-tid': it.id, style: {padding: '8px 11px',
        marginBottom: '6px', overflow: 'hidden'}});
      // Disclosure state is keyed by item id and lives in S, NOT in this
      // closure. Held here it was recreated on every draw, and the 5s poll
      // redraws — so an open status picker closed itself after a mean 2.5s
      // and the user's next click landed on the card body underneath,
      // opening the editor instead of setting the status.
      const rs = S.ui.get(it.id) ||
        {editing: false, logOpen: false, statusOpen: false};
      S.ui.set(it.id, rs);
      const redraw = () => { WB.clear(card); card.append(...itemBody(it, rs, redraw)); };
      redraw();
      return card;
    }

    function groupHead(status) {
      return el('div', {class: 'faint',
        style: {...CAPS, padding: '10px 2px 5px'}}, STATUS_LABEL[status] || status);
    }

    let _sc = null;
    function drawList() {
      // Preserve the user's scroll position: emptying listEl clamps the
      // scroll container to the top, and the 5s poll calls drawList, so
      // without this a scrolled-down user is yanked back up every 5s.
      // The scroll parent is cached: it never changes for a mounted pane
      // and getComputedStyle is not free.
      const sc = _sc || (_sc = scrollParent(listEl));
      const top = sc ? sc.scrollTop : 0;
      // Keep the ROW under the reader, not the pixel offset (bughunt Q2-15, 01-11): the list is newest first, so an
      // item added above the viewport pushed every row down one and the 5s redraw put a different row in view.
      const anchor = sc && top > 0 ? topCard(sc) : null;
      drawSegs();
      WB.clear(listEl);
      const vis = visible();
      if (!vis.length) {
        listEl.append(el('div', {class: 'empty'},
          S.items.length ? 'Nothing matches that.'
                         : 'Nothing yet — dump an idea above.'));
        if (sc) sc.scrollTop = top;
        return;
      }
      let last = null;
      vis.forEach(it => {
        if (it.status !== last) { listEl.append(groupHead(it.status)); last = it.status; }
        listEl.append(itemRow(it));
      });
      // Clamp: if items were removed, the old scrollTop may exceed the new
      // scrollHeight and the browser would show a blank gap at the bottom.
      if (sc) sc.scrollTop = Math.min(top, Math.max(0, sc.scrollHeight - sc.clientHeight));
      const again = anchor && [...listEl.querySelectorAll('[data-tid]')].find(c => c.dataset.tid === anchor.id);
      if (again) sc.scrollTop += again.getBoundingClientRect().top - sc.getBoundingClientRect().top - anchor.off;
    }

    // The first card whose bottom is below the scroll box's top edge, and its offset from that edge.
    function topCard(sc) {
      const edge = sc.getBoundingClientRect().top;
      for (const c of listEl.querySelectorAll('[data-tid]')) {
        const r = c.getBoundingClientRect();
        if (r.bottom > edge) return {id: c.dataset.tid, off: r.top - edge};
      }
      return null;
    }

    apply(first);
    root.addEventListener('input', () => { S.typedAt = Date.now(); });

    /* Poll for what an agent is doing to it — tokens ticking up, a stage
       moving — but never while the user is mid-keystroke anywhere in this
       pane. The redraw empties only listEl; the composer and the filter box
       sit outside it and keep their text. So focus alone is no reason to
       skip: the composer takes focus on mount, and skipping on focus left an
       idle open pane frozen (2026-10-06). Skip while the composer holds a
       draft, while the user typed in the last few seconds, and while focus is
       inside a card (its editors live in listEl and a redraw would drop them).
       This timer is the thing that makes the scroll invariant (see the file
       header) load-bearing: it calls refresh -> drawList unprompted, so if
       drawList ever stops preserving scrollTop, a reader scrolled down gets
       thrown to the top every 5s. Keep drawList's capture/restore intact. */
    // the page's chosen box for dictation only while no agent pane is on screen to take it (ptt.js own())
    const claim = () => ta.toggleAttribute('data-ptt-default',
      ![...document.querySelectorAll('.agentpane')].some(p => !p.closest('.parked') && p.getBoundingClientRect().width));
    claim();
    const safeRefresh = () => {
      if (S.dead || document.hidden) return;
      claim();
      if (ta.value.trim() || Date.now() - S.typedAt < TYPING_QUIET_MS) return;
      const a = document.activeElement;
      if (a && listEl.contains(a) && (a.tagName === 'TEXTAREA' || a.tagName === 'INPUT'))
        return;
      // A button is not an INPUT, so the guard above never covered an open
      // picker or editor. Redrawing under one moves the target mid-gesture.
      for (const rs of S.ui.values())
        if (rs.statusOpen || rs.editing || rs.logOpen) return;
      if (WB.selecting(listEl)) return;       // he is copying from a row
      refresh(true);
    };
    const pulse = window.WBpulse || (window.WB && WB.pulse);
    S.off = pulse ? pulse.on('todo_rev', safeRefresh) : null;
    S.onVis = pulse ? () => { if (!document.hidden) safeRefresh(); } : null;
    if (S.onVis) document.addEventListener('visibilitychange', S.onVis);
    S.timer = pulse ? null : setInterval(safeRefresh, 5000);

    S.focusT = setTimeout(() => { if (!S.dead && ta.isConnected) try { ta.focus({preventScroll: true}); } catch (_) {} }, 30);
  },

  unmount() {
    const S = this._S;
    if (S) {
      S.dead = true; clearInterval(S.timer); clearTimeout(S.focusT); S.timer = S.focusT = null;
      if (S.off) S.off();
      if (S.onVis) document.removeEventListener('visibilitychange', S.onVis);
    }
    this._S = null;
  },
});

})();
