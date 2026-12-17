const agentTranscript = {
  _scrollKey() { return 'wb-agent-scroll:' + this._s.key; },

  _saveScroll() {
    const S = this._s;
    if (!S || !S.scroll || S.dead) return;
    const top = S.scroll.scrollTop;
    if (S.stick) {
      try { localStorage.setItem(this._scrollKey(), JSON.stringify({top: Math.round(top),
        h: Math.round(S.scroll.scrollHeight), unit: null, off: 0, stick: true})); } catch (_) {}
      return;
    }
    const view = S.scroll.getBoundingClientRect().top;
    let unit = null, off = 0;
    for (const r of S.rows) {
      if (!r.node.isConnected) continue;
      const b = r.node.getBoundingClientRect();
      if (!b.height) continue;
      if (b.top - view > 4) break;
      unit = r.unit; off = Math.round(b.top - view);
    }
    try {
      localStorage.setItem(this._scrollKey(), JSON.stringify(
        {top: Math.round(top), h: Math.round(S.scroll.scrollHeight),
         unit, off, stick: !!S.stick}));
    } catch (_) {}
  },

  /* Following the bottom is a MODE, not a measurement. It is on while the
     view sits at the end of the transcript, it is turned on by sending a
     message — you always want to see what you just asked, wherever you had
     scrolled to — and the user turns it off by scrolling up (2026-09-01). */
  _nearBottom() {
    const S = this._s, s = S.scroll;
    if (S.held || this._handOn()) return false;
    if (S.stick) return true;
    return s.scrollTop + s.clientHeight >= s.scrollHeight - 80;
  },

  /* The user's hand is on the transcript: a finger down, or a wheel, scroll
     key or scrollbar grab in the last 700 ms. Nothing moves the view under
     it, and a scroll up it makes holds the view where it went (`S.held`)
     until they come back to the very end. Without this a small scroll up
     stayed inside the 80 px follow zone and the next streamed line pulled it
     back ("i cant scroll for like 5 seconds it keeps pulling it
     back"). */
  _handOn() {
    const S = this._s;
    return !!S.touching || Date.now() - (S.handAt || 0) < 700;
  },

  /* Stop putting them back where they were: they have taken over. */
  _dropRestore() {
    const S = this._s;
    if (!S.restore) return;
    S.restore = null;
    clearTimeout(S.restoreT);
    if (S.feed) S.feed.classList.remove('settling');
  },

  _toBottom() {
    const S = this._s;
    if (!S || !S.scroll) return;
    S.stick = true;
    S.held = false;
    this._dropRestore();                 // sending overrides where they were
    this._saveScroll();
    // now, after this frame's layout, and after the composer has finished
    // shrinking back to one row — all three, or a tall draft leaves a gap
    const go = () => { if (S.scroll && !S.dead) S.scroll.scrollTop = S.scroll.scrollHeight; };
    go();
    requestAnimationFrame(go);
    clearTimeout(S.stickT);
    S.stickT = setTimeout(go, 80);
  },

  /* ── event stream → DOM ────────────────────────────────────────────── */
  _ingest(d) {
    const S = this._s;
    if (!S || S.dead) return;
    this._remember(d);
    // the transcript was replaced under us (a prune, in this or another view)
    if (S.gen !== null && d.gen !== undefined && d.gen !== S.gen) {
      S.gen = d.gen; this._reload(); return;
    }
    if (S.gen === null && d.gen !== undefined) S.gen = d.gen;
    if (this._serverChanged(d.token)) return;              // server restarted
    const near = this._nearBottom();
    if ('orchestrates' in d) S.asks = d.orchestrates;
    if ('log_more' in d) { S.logMore = !!d.log_more; S.logOff = null; }
    const initEvs = this._tail(d.events || []);
    if (initEvs.length && !S.oldestEv) {
      const e0 = initEvs.find(e => e && e.t != null);
      if (e0) S.oldestEv = {t: e0.t, i: e0.i};
    }
    initEvs.forEach(ev => this._render(ev));
    if ((S.trimmed || S.logMore) && !S.trimNote) this._trimSay();
    if (d.events && d.events.length) {
      clearTimeout(S.tailT);
      S.tailT = setTimeout(() => { S.tailT = null; this._saveTail(); }, 2000);
    }
    if (typeof d.n === 'number') S.since = d.n;
    this._syncPerms(d.perms || []);
    this._syncQueue(d.pending || []);
    // Keep the delta mirror level with whatever the snapshot path just said,
    // so handing the pane back and forth between poll and stream never loses
    // or duplicates a half-written paragraph.
    S.liveTxt = new Map(Object.entries(d.live || {}));
    S.liveThink = new Map(Object.entries(d.live_think || {}));
    this._syncLive(d);
    this._paint(d);
    if (S.restore) this._restoreScroll();
    else if (near) S.scroll.scrollTop = S.scroll.scrollHeight;
    if (S.older || S.trimmed || S.logMore) this._trimSay();
    if (S.trimNote && !S.olderT)
      S.olderT = requestAnimationFrame(() => { S.olderT = 0; this._olderNear(); });
  },

  /* Cached tail in localStorage for instant paint before live transcript arrives. */
  _saveTail() {
    const S = this._s;
    if (!S || S.dead || !S.feed || !S.key) return;
    if (S.snap && S.snap.ghost) {          // a ghost chat leaves no copy in the browser either
      try {
        const all = JSON.parse(localStorage.getItem('wb-agent-tail') || '{}');
        if (all[S.key]) { delete all[S.key]; localStorage.setItem('wb-agent-tail', JSON.stringify(all)); }
      } catch (_) {}
      return;
    }
    let html = '';
    for (let i = S.rows.length - 1, n = 0, seen = 0; i >= 0 && n < 12 && seen < 400; i--, seen++) {
      const node = S.rows[i].node;
      if (!node.isConnected) continue;
      // Focus mode, a folded reply: its own display, whether or not the pane is on screen now
      if (getComputedStyle(node).display === 'none') continue;
      const c = node.cloneNode(true);
      c.querySelectorAll('img[src^="blob:"]').forEach(x => x.remove());
      if (html.length + c.outerHTML.length > 40000) break;
      html = c.outerHTML + html;
      n++;
    }
    try {
      const all = JSON.parse(localStorage.getItem('wb-agent-tail') || '{}');
      delete all[S.key];
      if (html) all[S.key] = {at: Date.now(), html};
      const keep = Object.keys(all).sort((a, b) => all[b].at - all[a].at).slice(0, 8);
      localStorage.setItem('wb-agent-tail', JSON.stringify(Object.fromEntries(keep.map(k => [k, all[k]]))));
    } catch (_) {}
  },
  _ghost(key) {
    let t = null;
    try { t = JSON.parse(localStorage.getItem('wb-agent-tail') || '{}')[key]; } catch (_) {}
    if (!t || !t.html) return null;
    const el = WB.el;
    // the pane's own skeleton (lifecycle.js mount), so the rows wear the feed's styles; `settling`
    // gives every row its real height, so the end of the feed is where the scroll lands
    let notools = false, showquiet = false;
    try { notools = localStorage.getItem('wb.agent.tools') === 'off'; } catch (_) {}   // lifecycle.js mount
    try { showquiet = localStorage.getItem(this.SHOW_QUIET) === '1'; } catch (_) {}
    const scroll = el('div', {class: 'scroll' + (notools ? ' notools' : '') + (showquiet ? ' showquiet' : ''), style: {flex: '1 1 auto', minHeight: 0,
      padding: '2px 13px 0 1px'}}, el('div', {class: 'col agent-feed settling', html: t.html}));
    const ghost = el('div', {class: 'agentpane agent-ghost', 'aria-busy': 'true', style: {display: 'flex',
      flexDirection: 'column', height: '100%', minHeight: 0, padding: '8px 10px 0', maxWidth: '1100px',
      margin: '0 auto', width: '100%', pointerEvents: 'none'}},
      el('div', {class: 'agent-stage', style: {position: 'relative', flex: '1 1 auto', minHeight: 0,
        display: 'flex', flexDirection: 'column'}}, scroll));
    requestAnimationFrame(() => { scroll.scrollTop = scroll.scrollHeight; });
    return ghost;
  },

  /* Put the reader back where they were. The backlog arrives in one snapshot
     but settles over the next few frames, so this keeps re-applying until the
     transcript is at least as tall as it was when they left — and gives up
     after a second rather than fighting a transcript that got shorter. */
  _restoreScroll() {
    const S = this._s, r = S.restore;
    if (!r || !S.scroll) return;
    const now = Date.now();
    if (!r.began) r.began = now;
    /* `settling` is on, so every row reports its true height and the sums
       below are arithmetic rather than guesswork. Prefer the anchor row —
       it survives the server trimming old events off the top of the ring —
       and fall back to the raw offset when that row is gone. */
    const hit = r.unit == null ? null
      : S.rows.find(x => x.unit === r.unit && x.node.isConnected);
    // it may since have been folded into a collapsed tool chip: no geometry,
    // no anchor
    const row = hit && hit.node.getBoundingClientRect().height ? hit : null;
    if (row) {
      const view = S.scroll.getBoundingClientRect().top;
      const d = (row.node.getBoundingClientRect().top - view) - (r.off || 0);
      if (Math.abs(d) > 1) S.scroll.scrollTop += d;
      r.settled = Math.abs(d) <= 1 ? (r.settled || 0) + 1 : 0;
    } else if (r.top) {
      S.scroll.scrollTop = Math.min(r.top, S.scroll.scrollHeight);
      r.settled = S.scroll.scrollHeight >= (r.h || 0) - 4
        ? (r.settled || 0) + 1 : 0;
    }
    // Landed once it has held still twice; the deadline is a backstop for a
    // transcript that never arrives, not the plan.
    if (r.settled >= 2 || now - r.began > 10000) {
      S.restore = null;
      if (S.feed) S.feed.classList.remove('settling');
      S.stick = S.scroll.scrollTop + S.scroll.clientHeight >=
        S.scroll.scrollHeight - 80;
      return;
    }
    clearTimeout(S.restoreT);
    S.restoreT = setTimeout(() => { if (!S.dead) this._restoreScroll(); }, 110);
  },

  /* Where an event belongs: nested under the Task call that spawned it, or in
     the main feed. This is the whole subagent story. */
  _host(parent) {
    const S = this._s;
    if (parent && S.tools.has(parent)) {
      const t = S.tools.get(parent);
      t.kids.style.display = '';
      return t.kids;
    }
    return S.feed;
  },

  /* THE primitive: a dot, a name, a muted summary. Everything in the transcript
     that is not prose is one of these, so the eye can run down the names. */
  _row(opts) {
    const el = WB.el;
    // tool rows take their dot geometry from the timeline CSS (.row.toolrow)
    const dot = el('span', {style: opts.tool ? {borderRadius: '50%',
      background: opts.dot || 'var(--faint)'} : {width: '5px', height: '5px',
      flex: '0 0 auto', borderRadius: '50%', marginTop: '6px',
      background: opts.dot || 'var(--faint)'}});
    const line = el('div', {style: {fontSize: '13.5px', lineHeight: 1.45,
      minWidth: 0, whiteSpace: 'nowrap', overflow: 'hidden',
      display: 'flex', alignItems: 'baseline'}},
      el('span', {style: {fontWeight: 600, color: 'var(--ink)', flex: '0 0 auto'}}, opts.name),
      opts.summary ? el('span', {class: 'mono',
        title: opts.summary,
        // shrinks with its row down to the ellipsis; 52ch only caps a wide one, never past the row
        style: {color: 'var(--dim)', fontSize: '12.5px', marginLeft: '7px',
          overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
          flex: '0 1 auto', minWidth: 0, maxWidth: 'min(52ch, 100%)'}},
        opts.summary) : null);
    const body = el('div', {style: {minWidth: 0, flex: '1 1 auto'}}, line);
    if (opts.sub) body.append(el('div', {class: 'faint',
      style: {fontSize: '12px', marginTop: '1px'}}, opts.sub));
    const detail = el('div', {hidden: true, style: {marginTop: '5px'}});
    body.append(detail);
    const outer = el('div', {class: 'row' + (opts.tool ? ' toolrow' : ''), style: {gap: '8px',
      alignItems: 'flex-start', flexWrap: 'nowrap', padding: opts.tool ? '' : '2px 2px',
      minWidth: 0, cursor: opts.fold === false ? 'default' : 'pointer',
      borderRadius: '5px'},
      onclick: opts.fold === false ? null : e => {
        if (e.target.closest('button, a')) return;
        detail.hidden = !detail.hidden;
        if (opts.mem) this._foldSet(opts.mem, !detail.hidden);
        if (!detail.hidden) this._reveal(outer);
      }}, dot, body);
    if (opts.mem && this._foldHas(opts.mem)) detail.hidden = false;
    return {outer, detail, dot, line, body};
  },

  /* A row just opened near the bottom would show its output behind the composer: bring it up by what is hidden,
     never past the row's own top. Only on his click, so a row that does fit moves nothing. */
  _reveal(row) {
    const sc = row.closest('.scroll'), box = this._s.ta && this._s.ta.closest('.agent-composer');
    if (!sc) return;
    const floor = box ? box.getBoundingClientRect().top - 10 : sc.getBoundingClientRect().bottom;
    const r = row.getBoundingClientRect();
    const hidden = r.bottom - floor, room = r.top - sc.getBoundingClientRect().top - 8;
    if (hidden > 0 && room > 0) sc.scrollTop += Math.min(hidden, room);
  },

  _inset(label, text, tone) {
    const el = WB.el, CAP = 16384;
    text = text == null ? '' : String(text);
    // A 2MB tool result is one event; it must not be 2MB of DOM text. The
    // rest stays in this closure and lands only when asked for.
    const big = text.length > CAP;
    const pre = el('pre', {style: {whiteSpace: 'pre-wrap', fontFamily: 'var(--mono)',
        fontSize: '12.5px', margin: 0, padding: '6px 9px', borderRadius: '6px',
        maxHeight: '300px', overflow: 'auto', minWidth: 0,
        background: 'var(--sunk)', border: 0,
        color: tone === 'err' ? 'var(--loss)' : 'var(--dim)'}},
      big ? text.slice(0, CAP) : text);
    let body = pre;
    if (big) {
      const more = el('button', {class: 'mini', style: {marginTop: '3px',
        fontSize: '10px', color: 'var(--dim)'},
        onclick: () => { pre.textContent = text; more.remove(); }},
        'show all · ' + WB.fmt.bytes(text.length));
      body = el('div', {style: {flex: '1 1 auto', minWidth: 0}}, pre, more);
    } else pre.style.flex = '1 1 auto';
    return el('div', {class: 'row', style: {gap: '7px', alignItems: 'flex-start',
      flexWrap: 'nowrap', marginTop: '4px', minWidth: 0}},
      el('span', {class: 'faint', style: {fontSize: '8.5px', letterSpacing: '.08em',
        flex: '0 0 18px', paddingTop: '5px'}}, label),
      body);
  },

  _sentShots(ev) {
    const el = WB.el;
    if (ev.shots && ev.shots.length) {
      return el('div', {class: 'row', style: {gap: '6px', flexWrap: 'wrap',
        marginTop: ev.text ? '7px' : 0}},
        ev.shots.map(s => el('img', {src: s.url, alt: s.name || 'image',
          title: (s.name || 'image') + (s.w ? '  ' + s.w + '×' + s.h : ''),
          style: {height: '94px', width: 'auto', maxWidth: '100%',
            objectFit: 'cover', borderRadius: '7px', display: 'block',
            border: '1px solid var(--line)', cursor: 'zoom-in'},
          onclick: () => this._zoom(s.url, s.name)})),
        ev.shots_n ? el('span', {class: 'faint', style: {fontSize: '10.5px', alignSelf: 'flex-end'}},
          '+' + ev.shots_n + ' no longer on disk') : null);
    }
    if (ev.shots_n) {
      return el('div', {class: 'faint', style: {fontSize: '10.5px',
        marginTop: ev.text ? '5px' : 0}},
        ev.shots_n === 1 ? '1 image' : ev.shots_n + ' images');
    }
    return null;
  },

  /* Recent live event check by timestamp age. */
  _fresh(ev) {
    return ev.t ? (Date.now() / 1000 - ev.t) < 90 : false;
  },

  /* Keep the live DOM bounded (300 rows desktop, 80 phone) while preserving older history via /api/agent/replay. */
  _trim() {
    const S = this._s, MAX = document.documentElement.classList.contains('phone-shell') ? 80 : 300;
    if (S.rows.length <= MAX) return;
    if (S.paging || !S.stick || S.held) return;
    let cut = Math.max(0, S.rows.length - 5 * MAX);
    for (let i = S.rows.length - 1, n = 0; i >= cut; i--) {
      const node = S.rows[i].node;
      if (this._quietHidden(node)) continue;
      if (!S.showTools && (node.classList.contains('toolrow') || node.classList.contains('focus-machinery'))) continue;
      if (++n > MAX) { cut = i + 1; break; }
    }
    if (!cut) return;
    const drop = S.rows.splice(0, cut);
    for (const r of drop) {
      if (r.unit !== undefined) S.units.delete(r.unit);
      if (r.tool) S.tools.delete(r.tool);
      if (r.node && r.node.parentNode) r.node.remove();
    }
    S.trimmed = (S.trimmed || 0) + drop.length;
    S.logMore = true; S.logOff = null;
    if (S.rows.length && S.rows[0].t != null) S.oldestEv = {t: S.rows[0].t, i: S.rows[0].unit};
    if (S.older) {
      S.older.more = true;
      if (S.older.n != null) S.older.n += drop.filter(r => r.node.matches('.kind-user, .kind-text')).length;
    }
    this._trimSay();
  },

  _trimSay() {
    const S = this._s, o = S.older || {}, can = this._olderCan() && !o.lost;
    const want = can ? (o.more !== false || S.logMore || (S.trimmedEvs && S.trimmedEvs.length > 0))
      && (o.more || S.logMore || S.trimmed > 0) : S.trimmed > 0;
    if (!want) {
      if (S.trimNote) { S.trimNote.remove(); S.trimNote = null; }
      if (S.olderPad) { S.olderPad.remove(); S.olderPad = null; }
      return;
    }
    if (!S.trimNote) {
      S.trimNote = WB.el('button', {type: 'button', class: 'agent-older',
        style: {display: 'block', width: '100%', textAlign: 'center', fontSize: '12px', fontWeight: 550,
          padding: '7px 10px', margin: '4px 0 8px', borderRadius: '8px', border: '1px solid var(--line)',
          background: 'var(--sunk)', color: 'var(--dim)', cursor: 'pointer'},
        onclick: () => this._older(true)});
      S.feed.prepend(S.trimNote);
    }
    const n = o.n;
    if (can && n > 0 && S.older === o && !(o.used > 0)) {
      let a = Infinity, b = -Infinity, m = 0;
      for (const r of S.rows) {
        const x = r.node.getBoundingClientRect();
        if (x.height) { a = Math.min(a, x.top); b = Math.max(b, x.bottom); }
        if (r.node.matches('.kind-user, .kind-text')) m++;
      }
      if (m && b > a) { o.px = b - a; o.used = m; }
    }
    const pad = can && n > 0 && o.more !== false && o.used > 0
      ? Math.min(4e6, Math.round(n * o.px / o.used)) : 0;
    if (pad && !S.olderPad) {
      S.olderPad = WB.el('div', {class: 'agent-older-pad', 'aria-hidden': 'true'},
        WB.el('div', {class: 'faint', style: {position: 'sticky', top: 0, fontSize: '10.5px', padding: '2px 3px'}},
          'loading earlier messages…'));
      S.trimNote.before(S.olderPad);
    }
    if (S.olderPad) {
      if (pad) S.olderPad.style.height = pad + 'px';
      else { S.olderPad.remove(); S.olderPad = null; }
    }
    S.trimNote.disabled = !can || !!o.busy;
    S.trimNote.style.cursor = can ? 'pointer' : 'default';
    const localMore = (S.trimmedEvs && S.trimmedEvs.length) || 0;
    const count = n ? ` (${n})` : (localMore ? ` (${S.trimmed})` : '');
    S.trimNote.textContent = !can ? S.trimmed + ' earlier rows not shown'
      : o.busy ? 'Loading earlier messages…'
      : o.err ? 'Earlier messages failed to load — click to retry'
      : '↑ Load earlier messages' + count;
  },

  _olderCan() {
    const S = this._s, d = S.snap || {};
    if (S.trimmedEvs && S.trimmedEvs.length) return true;
    if (S.logMore) return true;
    return !!(d.session_id && (S.older && S.older.more !== false));
  },

  _olderNear(force) {
    const S = this._s;
    if (!S || S.dead || S.restore || !S.trimNote || !S.scroll) return;
    if (document.documentElement.classList.contains('phone-shell')) {
      if (S.older && S.older.busy) return;
      const sc = S.scroll;
      const underfilled = sc.scrollHeight <= sc.clientHeight + 120;
      const margin = Math.min(280, Math.max(120, sc.clientHeight * 0.4));
      const nearTop = S.trimNote.getBoundingClientRect().bottom > sc.getBoundingClientRect().top - margin;
      const userUp = !S.stick || !!S.held;
      if (!force && !underfilled && !(userUp && nearTop)) return;
      if (!force && (S._olderAuto || 0) >= 4) return;
      S._olderAuto = (S._olderAuto || 0) + 1;
      this._older(false);
      return;
    }
    if (S.trimNote.getBoundingClientRect().bottom > S.scroll.getBoundingClientRect().top - S.scroll.clientHeight)
      this._older();
  },

  _olderMoreSoon(addedH) {
    const S = this._s;
    if (!S || S.dead || !S.trimNote || !S.scroll || S.olderT) return;
    const isPhone = document.documentElement.classList.contains('phone-shell');
    const underfilled = S.scroll.scrollHeight <= S.scroll.clientHeight + 120;
    if (isPhone && !underfilled && addedH >= 40) return;
    S.olderT = requestAnimationFrame(() => { S.olderT = 0; this._olderNear(); });
  },

  async _older(tap) {
    const S = this._s;
    if (!S || S.dead || !this._olderCan()) return;
    if (tap) S._olderAuto = 0;
    if (S.trimmedEvs && S.trimmedEvs.length) {
      const chunk = document.documentElement.classList.contains('phone-shell') ? 60 : 180;
      let start = Math.max(0, S.trimmedEvs.length - chunk);
      while (start > 0 && S.trimmedEvs[start].kind !== 'user') start--;
      const take = S.trimmedEvs.splice(start);
      S.trimmed = Math.max(0, (S.trimmed || 0) - take.length);
      if (take.length) {
        const e0 = take.find(e => e && e.t != null);
        if (e0) S.oldestEv = {t: e0.t, i: e0.i};
      }
      const addedH = this._prepend(take);
      this._trimSay();
      this._olderMoreSoon(addedH);
      return;
    }
    const o = S.older || (S.older = {});
    if (o.busy || (o.err && !tap)) return;
    const key = S.key, gen = S.gen;
    if (S.logMore) {
      const q = S.logOff != null ? {log_before: S.logOff}
        : (S.oldestEv && S.oldestEv.t != null ? {before_t: S.oldestEv.t, ...(S.oldestEv.i != null ? {before_i: S.oldestEv.i} : {})}
          : (!S.rows.length ? {before_t: Math.floor(Date.now() / 1000) + 86400} : null));
      if (!q) { S.logMore = false; this._trimSay(); return; }
      o.busy = true; o.err = false; this._trimSay();
      let d = null;
      try { d = await WB.get('/api/agent/replay', {key, limit: 180, ...q}); } catch (_) {}
      o.busy = false;
      if (S.dead || S.key !== key || S.gen !== gen || S.older !== o) return;
      if (!d || d.error) { o.err = true; this._trimSay(); return; }
      S.logOff = d.log_off != null ? d.log_off : 0;
      S.logMore = !!d.more;
      o.pages = (o.pages || 0) + 1;
      let addedH = 0;
      if (d.events && d.events.length) {
        const e0 = d.events.find(e => e && e.t != null);
        if (e0) S.oldestEv = {t: e0.t, i: e0.i};
        addedH = this._prepend(d.events);
      }
      this._trimSay();
      this._olderMoreSoon(addedH);
      return;
    }
    if (o.more === false || o.lost) return;
    let q = null;
    for (const r of S.rows) {
      if (r.off != null) { q = {before: r.off}; break; }
      const row = r.row || (S.units.get(r.unit) || {}).row;
      if (row) { q = {row}; break; }
    }
    if (!q) { o.lost = true; this._trimSay(); return; }
    o.busy = true; o.err = false; this._trimSay();
    let d = null;
    try { d = await WB.get('/api/agent/replay', {key, ...q}); } catch (_) {}
    o.busy = false;
    if (S.dead || S.key !== key || S.gen !== gen || S.older !== o) return;
    if (!d || d.error) { o.err = true; this._trimSay(); return; }
    if (o.n > 0 && d.earlier >= 0 && d.events && d.events.length) o.take = Math.max(0, o.n - d.earlier);
    o.n = d.earlier; o.more = !!d.more;
    o.pages = (o.pages || 0) + 1;
    let addedH = 0;
    if (d.events && d.events.length) addedH = this._prepend(d.events);
    this._trimSay();
    this._olderMoreSoon(addedH);
  },

  /* Build page off-document and prepend above oldest row while preserving scroll position. */
  _prepend(evs) {
    const S = this._s, t0 = performance.now();
    const keep = {feed: S.feed, rows: S.rows, turn: S.turn, lives: S.lives, orphans: S.orphans,
                  empty: S.empty};
    const box = document.createElement('div');
    Object.assign(S, {feed: box, rows: [], turn: null, lives: new Map(), orphans: new Map(),
                      empty: null, paging: true});
    let rows;
    try { evs.forEach(ev => this._render(ev)); }
    finally { rows = S.rows; Object.assign(S, keep); S.paging = false; }
    const view = S.scroll.getBoundingClientRect().top, prevH = S.scroll.scrollHeight;
    let anchor = null, top = 0;
    for (const r of S.rows) {
      if (!r.node.isConnected) continue;
      const b = r.node.getBoundingClientRect();
      if (b.height && b.bottom > view) { anchor = r.node; top = b.top; break; }
    }
    const frag = document.createDocumentFragment();
    while (box.firstChild) frag.append(box.firstChild);
    S.feed.insertBefore(frag, S.trimNote ? S.trimNote.nextSibling : S.feed.firstChild);
    S.rows = rows.concat(S.rows);
    this._replyChips(rows);
    if (!S.showTools) this._syncRuns();   // hide the new tool rows before measuring
    const o = S.older;
    if (o && o.take) {                    // the room this page took, for the pad's height per message
      let a = Infinity, b = -Infinity;
      for (const r of rows) {
        const x = r.node.getBoundingClientRect();
        if (x.height) { a = Math.min(a, x.top); b = Math.max(b, x.bottom); }
      }
      if (b > a) { o.px = (o.px || 0) + b - a; o.used = (o.used || 0) + o.take; }
      o.take = 0;
    }
    this._trimSay();                      // the last page takes the "earlier" row away: before measuring
    const addedH = Math.max(0, S.scroll.scrollHeight - prevH);
    if (anchor) S.scroll.scrollTop += anchor.getBoundingClientRect().top - top;
    else if (S.stick && !S.held && !this._handOn()) S.scroll.scrollTop = S.scroll.scrollHeight;
    else if (addedH) S.scroll.scrollTop += addedH;
    S.lastTop = S.scroll.scrollTop;
    S.feed.dataset.prependMs = Math.round(performance.now() - t0);   // build + layout, for the probe
    return addedH;
  },

  _keepRow(ev) {
    const el = WB.el, lines = ev.lines || [], drift = ev.drift || [], n = lines.length, m = drift.length;
    const pins = ev.pins || [], p = pins.length;     // The owner's role/ownership sentences (keeps.pins)
    const list = el('ul', {class: 'cmp-keep-list', hidden: true},
      ...pins.map(g => el('li', {class: 'cmp-keep-pin', html: WB.md(g)})),
      ...lines.map(g => el('li', {html: WB.md(g)})),
      ...drift.map(g => el('li', {class: 'cmp-keep-drift', html: WB.md(g)})));
    const said = [p ? `${p} pinned role${p === 1 ? '' : 's'}` : '',
                  n ? `${n} earlier conclusion${n === 1 ? '' : 's'}` : '',
                  m ? `${m} summary line${m === 1 ? '' : 's'}` : ''].filter(Boolean).join(' + ');
    const chev = el('span', {class: 'trun-chev'}, '▸');
    const btn = el('button', {class: 'cmp-keep', 'aria-expanded': 'false',
      title: 'The summary dropped these conclusions, so they went into the next message.',
      onclick: e => {
        e.stopPropagation();
        list.hidden = !list.hidden;
        chev.textContent = list.hidden ? '▸' : '▾';
        btn.setAttribute('aria-expanded', String(!list.hidden));
      }}, chev, el('span', {}, `kept ${said}`));
    return el('div', {class: 'cmp-keep-box'}, btn, list);
  },

  /* Automatic wakes hide by default unless they address the owner (@user, QUESTION FOR USER:) or error. */
  SHOW_QUIET: 'wb.agent.showQuiet',
  QUIET_RE: /(?:^|\s)\[quiet\]\s*$/i,
  QUIET_LOUD_RE: /(?:^|[^\w@])@user\b|\bQUESTION FOR USER\s*:/i,
  QUIET_KINDS: new Set(['text', 'thinking', 'tool', 'permission_done', 'plan', 'result']),

  _wakeLoud(text) {
    const raw = String(text || '').trim();
    if (!raw || /^\s*\[quiet\]\s*$/i.test(raw)) return false;
    return this.QUIET_LOUD_RE.test(raw.replace(/^ {0,3}(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^ {0,3}\1[^\n]*$|$)|`[^`\n]*`/gm, ''));
  },

  _quietTurn(turn, on) {
    if (!!turn.quiet === on) return;
    turn.quiet = on;
    for (const n of turn.all || []) n.classList.toggle('quiet-wake', on);
  },

  _quietHidden(n) {
    return !this._s.showQuiet && !!n && n.classList.contains('quiet-wake');
  },

  /* how many quiet wakes the feed holds (the menu's hint) */
  _quietCount() {
    const S = this._s;
    return new Set((S.rows || []).filter(r => r.node && r.node.classList.contains('quiet-wake'))
      .map(r => r.node.__qturn)).size;
  },

  /* indices of the events _render would hide as quiet wakes, by the same rule, for _tail's count */
  _quietSet(evs) {
    const out = new Set();
    let turn = {idx: [], typed: false, auto: false, quiet: false, loud: false};
    const close = () => { if (turn.quiet) turn.idx.forEach(i => out.add(i)); };
    evs.forEach((ev, i) => {
      if (ev.parent) return;
      const auto = this._autoOf(ev);
      if (ev.kind === 'user') { close(); turn = {idx: [], typed: !auto, auto: !!auto, quiet: !!auto, loud: false}; }
      if (auto && !turn.typed) { turn.auto = true; if (!turn.loud) turn.quiet = true; }
      if (auto || this.QUIET_KINDS.has(ev.kind)) turn.idx.push(i);
      if (ev.kind === 'text' && ev.text && !turn.typed) {
        if (turn.auto) { if (this._wakeLoud(ev.text)) turn.loud = true; turn.quiet = !turn.loud; }
        else if (/^\s*\[quiet\]\s*$/i.test(ev.text)) out.add(i);
      }
      if (ev.kind === 'error' || (ev.kind === 'result' && ev.is_error)) turn.quiet = !(turn.loud = true);
      if (ev.kind === 'result') { close(); turn = {idx: [], typed: false, auto: false, quiet: false, loud: false}; }
    });
    close();
    return out;
  },

  _showQuiet(on) {
    const S = this._s;
    S.showQuiet = !!on;
    try { localStorage.setItem(this.SHOW_QUIET, on ? '1' : '0'); } catch (_) {}
    if (S.scroll) S.scroll.classList.toggle('showquiet', !!on);
  },

  /* ── the report's chat shows here too ("they should be synced") ──
     A page comment wakes its pane with a [quiet] turn, and the agent answers through `annotate.py reply`, so the whole
     exchange hid as a quiet wake. His words and the answer are in the transcript: draw those two, the rest stays hidden
     as it was. The other way round is panes/report_sync.py. */
  _reportAsks(ev) {
    if (ev.kind !== 'user' || !(ev.unseen || ev.shown)) return [];   // the server's mark: a message of his that quotes a wake stays his
    const s = String(ev.text || '');
    const heads = [...s.matchAll(/^\[page comment\] the owner asks you something on (.+?): he wants an answer \(thread t[0-9a-f]{8}\)\./gm)];
    return heads.map((m, i) => {
      const part = s.slice(m.index, i + 1 < heads.length ? heads[i + 1].index : s.length);
      const end = part.lastIndexOf('\n\nAnswer him in the thread:');
      const body = end < 0 ? part : part.slice(0, end);
      const plain = body.lastIndexOf('\nHis message: ');
      if (plain >= 0) return {rel: m[1], words: body.slice(plain + 14)};
      const framed = /source="a report page">>>\n([\s\S]*?)\n[^\n]* id=\S+>>>\s*$/.exec(body);   // a page's own control, or words the server cannot vouch for: annotate._said
      return framed ? {rel: m[1], words: framed[1]} : null;
    }).filter(Boolean);
  },

  _reportReply(ev) {
    if (ev.kind !== 'tool' || ev.name !== 'Bash') return null;
    let cmd = '';
    try { cmd = JSON.parse(ev.input).command || ''; }
    catch (_) { cmd = String(ev.input || '').replace(/\\n/g, '\n').replace(/\\"/g, '"'); }   // a long answer's input is cut (agentstream._pretty): show what there is
    const m = /annotate\.py["']?\s+reply\s+--doc\s+(\S+)\s+--thread\s+t[0-9a-f]{8}\s*(?:<<-?\s*['"]?(\w+)['"]?\n([\s\S]*?)(?:\n\2(?:\n|"|$)|$)|--text\s+(['"])([\s\S]*?)\4)/.exec(cmd);
    if (!m) return null;
    let rel = m[1];
    try { rel = decodeURIComponent(rel); } catch (_) {}
    const text = (m[3] !== undefined ? m[3] : m[5] || '').trim();
    return text ? {rel, reply: text} : null;
  },

  _reportRow(a) {
    const el = WB.el;
    const name = a.rel.replace(/\/index\.html?$/, '').split('/').pop();
    const head = el('a', {class: 'report-said-where', href: '/api/board/file?rel=' + encodeURIComponent(a.rel), target: '_blank', rel: 'noopener'}, 'in the report chat: ' + name);
    return a.reply === undefined
      ? el('div', {class: 'agent-user report-said'}, head, el('div', {}, a.words))
      : el('div', {class: 'report-said'}, head, el('div', {class: 'md wide chat', html: WB.md(a.reply, {files: true})}));
  },

  /* ── automatic turns fold to one line ("collapse the delegation tasks they are
     too long") ──
     Only what the server or the CLI injected, by its own marker: a wake's receipt (the notice
     completion_outbox.expose puts, `completion_id`), the wake prompt as a replayed transcript has
     it ("[Completion <id>]", completion_outbox.wake), and a background-task notice from the CLI
     ("<task-notification>", "[SYSTEM NOTIFICATION"). A message the owner typed never matches. The line
     is the worker's Gist (else its first sentence) or the check-up's head; a click opens the
     whole text, and an opened one stays open across reloads (wb.agent.autoOpen). */
  AUTO_OPEN: 'wb.agent.autoOpen',

  _whoChip(ev) {
    // "The owner · PC", "The owner · phone", "the guest · phone": who sent the message and from which device (server: sender.py); a message nobody labelled (older rows, a pane's own) shows none
    const el = WB.el, all = ev.who_all || (ev.who ? [ev.who] : []);
    if (!all.length) return null;
    return el('span', {class: 'who-chip', title: 'sent by ' + all.map(w => w.name + ' from ' + w.dev).join(', ')},
      all.map((w, i) => el('span', {}, (i ? ' + ' : '') + w.name, el('span', {class: 'who-dev'}, ' · ' + w.dev))));
  },

  /* Lowkey timestamp next to a human or agent message: HH:MM today, dd-mm HH:MM on an earlier day;
     full dd-mm HH:MM:SS on hover. Legacy rows with no valid `t` omit the element cleanly. */
  _msgTs(ev, role) {
    const raw = role === 'agent' && ev.reply && typeof ev.reply.sent === 'number' && Number.isFinite(ev.reply.sent) && ev.reply.sent > 0
      ? ev.reply.sent : ev.t;
    if (typeof raw !== 'number' || !Number.isFinite(raw) || raw <= 0) return null;
    const d = new Date(raw * 1000);
    if (isNaN(d.getTime())) return null;
    const p2 = n => String(n).padStart(2, '0');
    const dd = p2(d.getDate()), mm = p2(d.getMonth() + 1);
    const hh = p2(d.getHours()), mi = p2(d.getMinutes()), ss = p2(d.getSeconds());
    const now = new Date();
    const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
    const label = sameDay ? `${hh}:${mi}` : `${dd}-${mm} ${hh}:${mi}`;
    const title = `${dd}-${mm} ${hh}:${mi}:${ss}`;
    return WB.el('time', {class: 'msg-ts' + (role ? ' msg-ts-' + role : ''), datetime: d.toISOString(), title}, label);
  },

  /* An automatic row's line, or null for a message of his. The server's mark decides (panes/prompt_from.py): `unseen` draws no row at all,
     and his words are never folded, whatever they quote ("im seeing the worker messages to you in this pane and i shouldnt be tbh"). */
  _autoOf(ev) {
    if (ev.kind !== 'user' && ev.kind !== 'notice') return null;
    if (ev.unseen) return 'hidden';
    return ev.by === 'tin' || ev.by === 'relay' ? null : this._autoLine(ev);
  },

  _autoLine(ev) {
    const s = String(ev.text || '').trim();
    const task = /^(?:<system-reminder>\s*)?(?:\[SYSTEM NOTIFICATION[^\]\n]*\][\s\S]*?)?<task-notification>/.test(s)
      || s.startsWith('[SYSTEM NOTIFICATION');
    if (task) {
      const sum = /<summary>([\s\S]*?)<\/summary>/.exec(s), st = /<status>([^<]*)<\/status>/.exec(s);
      return sum ? 'Background task: ' + sum[1].trim() : 'Background task' + (st ? ' ' + st[1].trim() : '');
    }
    // a goal-loop wake (panes/agentloop.py prompt_of): one line, the goal's first words
    const lw = /^\[Loop\] Goal: ([^\n]*)/.exec(s);
    if (lw) { const g = lw[1].replace(/\s+/g, ' ').trim(); return 'Loop wake: ' + (g.length > 90 ? g.slice(0, 90) + '…' : g); }
    const wake = /^\[Completion [^\]\n]*\]/.test(s);
    if (!wake && !(ev.kind === 'notice' && ev.completion_id)) return null;
    const body = s.replace(/^\[Completion [^\]\n]*\]\s*/, '').replace(/\s*\(Quiet turn:[\s\S]*$/, '');
    const head = /^\[Delegation check-up\] (\d+ workers? running)(.*)/.exec(body);
    if (head) return 'Check-up: ' + head[1] + (/past its estimate/.test(head[2]) ? ' · one past its estimate' : '');
    const said = {'stopped and reports': 'reported', 'hit a usage limit': 'hit a usage limit',
                  'died during its work': 'died'};
    const workers = [...body.matchAll(/^Worker "([^"\n]+)" (stopped and reports|hit a usage limit|has shown no progress for \d+ min|died during its work)[^\n]*\n+([\s\S]*?)(?=\n+---\n+|(?![\s\S]))/gm)];
    if (workers.length) {
      const [, name, verb, text] = workers[0];
      const what = said[verb] || verb.replace('has shown no progress for', 'stalled');
      const more = workers.length > 1 ? ' (+' + (workers.length - 1) + ' more)' : '';
      return name + ' ' + what + more + ': ' + this._autoGist(text.replace(/\n?Worker pane: [\s\S]*$/, ''));
    }
    const letter = /^the owner (answered|dismissed) your letter[^\n]*?(?::\n([\s\S]*))?$/.exec(body);
    if (letter) return 'Letter ' + letter[1] + (letter[2] ? ': ' + this._autoGist(letter[2]) : '');
    return (wake ? 'Automatic: ' : '') + this._autoGist(body);
  },

  /* a report's Gist line, else its first sentence; plain text, one line */
  _autoGist(text) {
    const t = String(text || '').trim();
    const g = /(?:^|\n)\s*(?:\*\*)?Gist:(?:\*\*)?\s*([^\n]+)/i.exec(t);
    const line = g ? g[1] : (/^[\s\S]*?[.!?](?=\s|$)/.exec(t.split(/\n\s*\n/)[0]) || [t.split('\n')[0]])[0];
    return line.replace(/\*\*|`/g, '').replace(/\s+/g, ' ').trim() || '(no message)';
  },

  _autoKey(text) {
    let h = 5381;
    const s = String(text || '');
    for (let i = 0; i < s.length; i++) h = (h * 33 + s.charCodeAt(i)) | 0;
    return (h >>> 0).toString(36) + '.' + s.length;
  },

  /* What this browser has opened in a feed: a reply's details, a tool call. One list across panes, newest last, by content
     hash or tool id, so a row knows it whether it came from the pane's log or a replayed page. */
  FOLD_OPEN: 'wb.agent.foldOpen',
  _foldKeys() {
    try { return JSON.parse(localStorage.getItem(this.FOLD_OPEN) || '[]'); } catch (_) { return []; }
  },
  _foldHas(key) { return this._foldKeys().includes(key); },
  _foldSet(key, on) {
    const keys = this._foldKeys().filter(k => k !== key);
    if (on) keys.push(key);
    try { localStorage.setItem(this.FOLD_OPEN, JSON.stringify(keys.slice(-400))); } catch (_) {}
  },

  _autoOpened() {
    try { return JSON.parse(localStorage.getItem(this.AUTO_OPEN) || '[]'); } catch (_) { return []; }
  },

  _autoRow(ev, line) {
    const el = WB.el, key = this._autoKey(ev.text), open = this._autoOpened().includes(key);
    const chev = el('span', {class: 'trun-chev'}, open ? '▾' : '▸');
    const full = el('div', {class: 'agent-auto-full', hidden: !open}, ev.text);
    // a worker's report stays plain text, but the figures it names show under it, as in a reply
    const figs = WB.mdFigures ? WB.mdFigures(ev.text) : '';
    if (figs) full.append(el('div', {class: 'md wide agent-auto-figs', html: figs}));
    const btn = el('button', {type: 'button', class: 'agent-auto-head', 'aria-expanded': String(open),
      title: 'An automatic turn, not a message from you. Click for the whole text.',
      onclick: e => {
        e.stopPropagation();
        full.hidden = !full.hidden;
        chev.textContent = full.hidden ? '▸' : '▾';
        btn.setAttribute('aria-expanded', String(!full.hidden));
        const keys = this._autoOpened().filter(k => k !== key);
        if (!full.hidden) keys.push(key);
        try { localStorage.setItem(this.AUTO_OPEN, JSON.stringify(keys.slice(-200))); } catch (_) {}
      }}, chev, el('span', {class: 'agent-auto-line'}, ev.who ? ev.who.name + ' · ' + ev.who.dev + ': ' : '', line));      // a Discord relay says who spoke (sender.py)
    // kept an .agent-user row on a user event: turn splitting and the probes see a turn start there
    return el('div', {class: 'agent-auto' + (ev.kind === 'user' ? ' agent-user' : '')}, btn, full);
  },

  /* A cold mount is handed up to 400 events and _trim keeps 120 rows of them. Building and parsing the
     rest only to drop them was half a second of a phone's first chat (4x CPU). So an
     empty feed starts at the turn whose rows survive the cap; the rows skipped are counted in the trim
     note as if they had been trimmed. The same 120 rows end up on screen: _trim still cuts the excess of
     the first turn kept. A skipped tool's results and children are skipped with it. */
  _tail(evs) {
    const S = this._s, isPhone = document.documentElement.classList.contains('phone-shell');
    const MAX = isPhone ? 50 : 300;
    if (S.rows.length || evs.length <= MAX) return evs;
    // the kinds _render puts in the feed as a row of their own
    const ROWS = new Set(['user', 'text', 'thinking', 'tool', 'permission', 'permission_done', 'plan',
                          'result', 'stopped', 'compact', 'restored', 'notice', 'stderr', 'error', 'limit']);
    const row = ev => !ev.parent && !ev.unseen && ROWS.has(ev.kind) && !(ev.ephemeral && !this._fresh(ev));
    const hiddenTool = ev => !S.showTools && (['tool', 'thinking', 'plan', 'result', 'compact', 'compact_text',
      'compact_keep', 'restored', 'notice', 'stderr'].includes(ev.kind) || (ev.kind === 'permission_done' && !ev.question));
    const quiet = S.showQuiet ? new Set() : this._quietSet(evs);   // hidden: not counted, as in _trim
    let cut = 0;
    for (let i = evs.length - 1, n = 0, raw = 0; i >= 0; i--) {
      if (row(evs[i]) && !quiet.has(i)) {
        if (++raw > 5 * MAX || (!hiddenTool(evs[i]) && ++n > MAX)) { cut = i + 1; break; }
      }
    }
    while (cut > 0 && evs[cut].kind !== 'user') cut--;   // a whole turn: its fold and Gist as before
    if (!cut) return evs;
    const head = evs.slice(0, cut);
    S.trimmedEvs = head;
    const gone = new Set(head.filter(ev => ev.kind === 'tool' && ev.id).map(ev => ev.id));
    S.trimmed = (S.trimmed || 0) + head.filter(row).length;
    return evs.slice(cut).filter(ev => !(ev.parent && gone.has(ev.parent)) &&
                                       !(ev.kind === 'tool_result' && gone.has(ev.id)));
  },

  /* Every stop says who did it and what died with it ("very alarming that you didn't get a
     ping back when it was stopped"). The server stamps `stop` with by / why / subagents; older events keep
     their own text. */
  _stopReceipt(ev) {
    const el = WB.el, st = ev.stop || {}, n = st.subagents || 0;
    let text = ev.text;
    if (st.by) {
      const at = new Date((st.requested_at || ev.t || Date.now() / 1000) * 1000);
      text = (st.by === 'you' ? 'stopped by you' + (st.why ? ' ' + st.why : '') : 'stopped by the server' + (st.why ? ': ' + st.why : '')) +
        ' · ' + at.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false}) +
        (n ? ' · ' + n + (n === 1 ? ' subagent' : ' subagents') + ' ended' +
          ((st.subagent_names || []).length ? ': ' + st.subagent_names.join(', ') : '') : '');
    }
    return el('div', {class: 'agent-stop-receipt', style: {display: 'flex', alignItems: 'center', gap: '7px',
      fontSize: '12.5px', padding: '3px 2px', color: 'var(--dim)'}},
      el('span', {style: {flex: '0 0 auto', width: '7px', height: '7px', borderRadius: '1.5px',
        background: 'var(--loss)'}}), text);
  },

  /* An exit nobody asked for ("sessionprocess died??"): the code and the one stderr line that
     says why, then one tap to resume. The full record (stderr tail, what the session was doing, any other
     process on the same session id) is a line in .workbench/logs/agent-exits.jsonl; panes/_agent/deaths.py. */
  _deathRow(ev) {
    const el = WB.el;
    const go = el('button', {class: 'mini agent-death-resume', style: {flex: '0 0 auto', padding: '2px 9px'},
      title: 'Start the session process again on this conversation (--resume)',
      onclick: async () => {
        go.disabled = true;
        const d = await this._post('/api/agent/revive', {});
        if (this._s.dead) return;
        if (!d || d.error) { go.disabled = false; return; }
        go.textContent = d.started ? 'resumed' : 'running';
        this._paint(d);
      }}, 'resume');
    return el('div', {class: 'agent-death', style: {display: 'flex', alignItems: 'center', gap: '7px',
      fontSize: '12.5px', padding: '3px 2px', color: 'var(--dim)'}},
      el('span', {style: {flex: '0 0 auto', width: '7px', height: '7px', borderRadius: '50%',
        background: 'var(--loss)'}}),
      // wraps rather than truncates: on the phone the reason is the point
      el('span', {style: {flex: '1 1 auto', minWidth: 0, overflowWrap: 'anywhere'}}, ev.text),
      go);
  },

  /* agy cuts a turn that outlives its --print-timeout (30 min), keeps what it wrote and exits 0
     (deaths.turn_limit). Not a death: the row names the limit and sends "continue" in one tap; a draft
     in the composer is kept, with "continue" put above it. */
  _limitRow(ev) {
    const el = WB.el, S = this._s;
    const go = el('button', {class: 'mini agent-limit-continue', style: {flex: '0 0 auto', padding: '2px 9px'},
      title: 'Send "continue": the next turn picks up where this one stopped',
      onclick: async () => {
        if (S.dead || !S.ta) return;
        if (S.ta.value.trim()) { S.ta.value = 'continue\n\n' + S.ta.value; S.ta.focus(); return; }
        S.ta.value = 'continue';
        go.disabled = true;
        const ok = await this._send();
        if (S.dead) return;
        if (ok) go.textContent = 'sent';
        else go.disabled = false;
      }}, 'continue');
    return el('div', {class: 'agent-limit', style: {display: 'flex', alignItems: 'center', gap: '7px',
      fontSize: '12.5px', padding: '3px 2px', color: 'var(--dim)'}},
      el('span', {style: {flex: '0 0 auto', width: '7px', height: '7px', borderRadius: '50%',
        background: 'var(--a)'}}),
      el('span', {style: {flex: '1 1 auto', minWidth: 0, overflowWrap: 'anywhere'}}, ev.text),
      go);
  },

  /* The CLI's own filler after an interrupt: a `<synthetic>` "No response requested." Each priority send that cut a
     turn to deliver the owner's message drew one; the chat showed it as the reply to his message (25-10, e81228d2:3151-3164:
     he read it as the answer to "and you didnt provide that" and sent "?"). The server keeps it: delegation reads it
     as [quiet]. */
  _filler(ev) {
    return ev.kind === 'text' && ev.model === '<synthetic>' && /^\s*No response requested\.?\s*$/.test(ev.text || '');
  },

  _render(ev) {
    if (this._filler(ev)) return;
    const el = WB.el, S = this._s;
    window.WBvoice?.event(S.wrap, ev, ev.kind === 'user' && this._autoOf(ev));
    window.WBact?.drawn(ev, S.key);
    // by its own definition an ephemeral event is a note about THIS mount
    if (ev.ephemeral && !this._fresh(ev)) return;
    // Logs before 2026-10-06 carry a "Stop acknowledged; waiting for foreground exit." row that stood above
    // the receipt after the stop was over; the receipt says it all.
    if (ev.kind === 'notice' && ev.stop && ev.stop.state === 'acknowledged') return;
    this._clock(ev);                     // open tool and text gaps, for the waiting row (status.js)
    if (S.empty && S.empty.parentNode) { S.empty.remove(); S.empty = null; }
    const host = this._host(ev.parent);
    // a message sent or a turn closed: the next texts belong to a new turn; the result row is the old one's
    const prev = S.turn;
    if (host === S.feed && (ev.kind === 'user' || ev.kind === 'result'))
      S.turn = {rows: [], texts: [], fold: null};
    const auto = this._autoOf(ev);
    const put = (n, report) => {         // `report`: a row of the report's chat, which stays when a quiet turn hides around it
      if (!n) return;
      if (!report && host === S.feed && (auto || this.QUIET_KINDS.has(ev.kind))) {
        const turn = ev.kind === 'result' ? prev : (S.turn ||= {rows: [], texts: [], fold: null});
        if (turn) {
          (turn.all ||= []).push(n);
          n.__qturn = turn;
          n.classList.toggle('quiet-wake', !!turn.quiet);
        }
      }
      // 'stopped' is not machinery: who stopped a turn stays visible with tools hidden
      if (['thinking', 'plan', 'result', 'compact', 'compact_text', 'compact_keep',
           'restored', 'notice', 'stderr'].includes(ev.kind) ||
          (ev.kind === 'permission_done' && !ev.question))
        n.classList.add('focus-machinery');
      host.append(n);
      // Only top-level rows are tracked and trimmed. A node nested under a
      // Task goes with its parent row when that row goes.
      if (host === S.feed) {
        // Offscreen rows are skipped by layout and paint; the browser keeps
        // the last rendered height so scrolling does not jump.
        // Lazy layout, as a class rather than inline, so the whole feed can
        // be made honest for a moment while a reading position is restored —
        // see `_restoreScroll`. An unpainted row is 40px tall as far as the
        // scroll container is concerned, and no position can be computed
        // against a transcript that is lying about its height.
        n.classList.add('lazyrow');
        n.classList.add(report ? 'kind-report' : 'kind-' + ev.kind);
        if (ev.kind === 'result' && (ev.is_error || ev.interrupted)) n.classList.add('keep');
        S.rows.push({node: n, unit: ev.i, t: ev.t,
                     tool: !report && ev.kind === 'tool' ? (ev.id || null) : null,
                     off: ev.off, row: ev.row});
        this._trim();
        // the vibe line is always the last thing in the feed
        if (S.vibe && S.vibe.parentNode === S.feed) S.feed.append(S.vibe);
        if (!S.showTools) this._runsSoon();   // regroup once per frame, not per row
      }
    };
    if (host === S.feed && auto) { const t = S.turn ||= {rows: [], texts: [], fold: null}; if (!t.typed) { t.auto = true; if (!t.loud) this._quietTurn(t, true); } }
    const asks = host === S.feed ? this._reportAsks(ev) : [];
    if (ev.unseen) {                     // not his: no row, but for what he wrote on a report. Its turn is open, unmarked as typed, so an automatic wake hides unless it addresses the owner
      asks.forEach(a => put(this._reportRow(a), true));
      return;
    }

    if (auto) {
      put(this._removable(this._autoRow(ev, auto), ev));

    } else if (ev.kind === 'user') {
      if (host === S.feed) S.turn.typed = true;      // The owner's own words: this turn is never a quiet wake
      if (host === S.feed && !S.paging && !(S.replyBack && S.replyBack.dataset.wb === 'sent-below')) this._replyBackOff();   // and his next message ends the way back to a reply; an older page landing does not, nor the dictated message the pill points to
      const who = this._whoChip(ev), ts = this._msgTs(ev, 'user');
      const meta = (who || ts) ? el('div', {class: 'agent-user-meta'}, who, ts) : null;
      const his = el('div', {class: 'agent-user'}, meta, this._pttTag(ev.text), ev.shown || ev.text || null, this._sentShots(ev));   // his yellow line: app.css
      if (ev.who) his.dataset.who = String(ev.who.c);       // the sender's colour (sender.py)
      this._replyTo(his, ev);
      put(this._removable(his, ev));
      if (ev.row) this._replyChip(ev.row);           // an older page brings a message its replies already counted
      asks.forEach(a => put(this._reportRow(a), true));     // a page's question this message joined

    } else if (ev.kind === 'text') {
      // The finished text is usually already standing in the feed as the
      // live block. Freeze that in place instead of parsing the whole message
      // again and swapping nodes — the swap was the visible reflow.
      const parentKey = ev.parent || '';
      const lid = 't:' + parentKey;
      // The ORPHAN first: it is the older block, and this finished text is
      // its. Preferring the live node put block 1's text into block 2's node
      // and left block 1 on the page as a "writing…" pill forever (The owner,
      // 2026-10-01: "all of the pills say writing … its a bug").
      const orphan = S.orphans.get(lid), ln = orphan || S.lives.get(lid);
      // Strip stray trailing [quiet] protocol tag from substantive replies (keeps pure [quiet] wakes intact).
      const rawTxt = ev.text || '';
      const stripped = rawTxt && this.QUIET_RE.test(rawTxt) ? rawTxt.replace(this.QUIET_RE, '').trimEnd() : rawTxt;
      const showTxt = stripped || rawTxt;
      let node;
      if (ln && showTxt) {
        this._liveFinish(ln, showTxt);
        if (ln === orphan) S.orphans.delete(lid);
        else { S.lives.delete(lid); S.liveTxt.delete(parentKey); }
        node = ln;
      } else {
        node = el('div', {class: 'md wide chat', html: WB.md(showTxt, {files: true})});
        S.parses++;
      }
      // One turn, one pill: the turn's earlier top-level texts fold under
      // this one's Gist. Replayed history has no tools and no result event,
      // so the fold is decided here, when the text lands, not at `result`.
      const turn = host === S.feed && rawTxt ? (S.turn ||= {rows: [], texts: [], fold: null}) : null;
      if (turn && turn.fold) { turn.fold.__unfold(); turn.fold = null; }
      const said = S.asks && showTxt && !ev.parent && ev.model !== '<synthetic>' && WB.question ? WB.question.split(showTxt) : null;
      const folded = showTxt && this._gist(node, said ? said.rest : showTxt, turn ? turn.rows : null);
      if (said) this._asks(node, said, folded);
      if (!ev.parent && ev.text && ev.model !== '<synthetic>') {
        const ts = this._msgTs(ev, 'agent');
        if (ts) {
          const old = node.querySelector(':scope > .msg-ts');
          if (old) old.remove();
          node.append(ts);
        }
      }
      this._replyFoot(node, ev);
      // automatic wakes hide by default unless they address the owner (@user, QUESTION FOR USER:) or error
      const pureQuiet = /^\s*\[quiet\]\s*$/i.test(rawTxt);
      if (turn && turn.auto && !turn.typed) { if (this._wakeLoud(ev.text)) turn.loud = true; this._quietTurn(turn, !turn.loud); }
      if (ev.text && !(turn && turn.quiet) && !(turn && !turn.typed && pureQuiet)) window.WBvoice?.reply(S.wrap, node, folded && turn && turn.rows.length
        ? [...turn.texts, ev.text].join('\n\n') : ev.text);
      const row = this._removable(node, ev);
      put(row);
      if (turn && !turn.typed && pureQuiet) row.classList.add('quiet-wake');
      if (turn) {
        if (folded && turn.rows.length) turn.fold = node;
        turn.rows.push(row); turn.texts.push(ev.text);
        this._replyLine(turn, node, ev, folded);
      }

    } else if (ev.kind === 'thinking') {
      const r = this._row({name: 'Thinking', dot: 'var(--faint)', mem: ev.text ? this._autoKey(ev.text) : null});
      r.line.firstChild.style.color = 'var(--dim)';
      r.line.firstChild.style.fontWeight = '500';
      r.detail.append(this._inset('', ev.text));
      put(this._removable(r.outer, ev));

    } else if (ev.kind === 'tool') {
      put(this._removable(this._toolRow(ev), ev));
      const said = host === S.feed && this._reportReply(ev);
      if (said) put(this._reportRow(said), true);

    } else if (ev.kind === 'tool_result') {
      this._toolResult(ev, host);

    } else if (ev.kind === 'permission') {
      const old = S.perms.get(ev.id);
      if (old) old.remove();
      const card = ev.questions ? this._questionCard(ev) : this._permCard(ev);
      S.perms.set(ev.id, card);
      put(card);
      setTimeout(() => { if (!S.dead && card.isConnected) try { card.scrollIntoView({block: 'nearest'}); } catch (_) {} }, 20);

    } else if (ev.kind === 'permission_done') {
      const c = S.perms.get(ev.id);
      if (c) { c.remove(); S.perms.delete(ev.id); }
      put(el('div', {class: 'row' + (ev.question ? '' : ' toolrow'), style: {gap: '8px', fontSize: '10.5px',
        padding: '1px 2px', color: 'var(--faint)'}},
        el('span', {style: {width: '5px', height: '5px', borderRadius: '50%',
          background: ev.behavior === 'allow' ? 'var(--gain)' : 'var(--loss)'}}),
        (ev.cancelled ? 'request expired after reconnect' : ev.question ? (ev.behavior === 'allow' ? 'answered' : 'skipped') :
          (ev.behavior === 'allow' ? 'allowed ' : 'denied ') + (ev.tool || 'request')) +
        (ev.always ? ' · always, this session' : '')));

    } else if (ev.kind === 'plan') {
      const latest = host.querySelector('.agent-turn-plan');
      if (latest) latest.remove();
      put(el('div', {class: 'agent-turn-plan', style: {fontSize: '13px', color: 'var(--dim)'}},
        ...(ev.steps || []).map(step => el('div', {},
          (step.status === 'completed' ? '✓ ' : step.status === 'inProgress' ? '→ ' : '· ') + step.step))));
    } else if (ev.kind === 'result') {
      if (!ev.parent && !S.paging) this._clearTopLive();
      if (host === S.feed && prev && ev.is_error) { prev.loud = true; this._quietTurn(prev, false); }
      put(this._resultLine(ev));

    } else if (ev.kind === 'stopped') {
      if (!ev.parent && !S.paging) this._clearTopLive();
      put(this._stopReceipt(ev));

    } else if (ev.kind === 'patch') {
      const u = S.units.get(ev.target);         // the id arrived after the render
      if (u) { u.row = ev.row; u.x.hidden = false; }

    } else if (ev.kind === 'proc') {
      /* implementation detail — it stays in the on-disk log for diagnosis, but
         "session process started" is not something the conversation needs */

    } else if (ev.kind === 'compact') {
      /* Everything above this line is a summary now. Say where the seam is —
         otherwise the transcript reads as continuous when it is not and the
         context number appears to drop for no reason — and say it in the two
         numbers that answer "what just happened": what was dropped and what
         is still there. The summary itself runs to thousands of words, so it
         opens on a click and stays shut the rest of the time. */
      const bit = n => (n == null ? '?' : this._kmt(n));
      const off = (ev.pre != null && ev.post != null) ? ev.pre - ev.post : null;
      const rule = () => el('div', {style: {flex: '1 1 auto', height: '1px',
        background: 'var(--line)'}});
      const chev = el('span', {class: 'trun-chev'}, '▸');
      const detail = el('div', {hidden: true, style: {margin: '1px 0 7px'}});
      const head = el('button', {class: 'cmp-head',
        title: 'Show the summary everything above was folded into.\n'
          + (ev.trigger === 'auto'
            ? 'Automatic — the context reached the auto-compact window.'
            : 'You asked for it.'),
        onclick: () => { detail.hidden = !detail.hidden;
                         chev.textContent = detail.hidden ? '▸' : '▾'; }},
        rule(), chev,
        el('span', {}, 'Compacted' + (off == null ? '' :
          ', ' + bit(off) + ' offloaded, ' + bit(ev.post) + ' still in')),
        rule());
      put(el('div', {}, head, detail));
      if (ev.id) S.compacts.set(ev.id, detail);

    } else if (ev.kind === 'compact_text') {
      const slot = S.compacts.get(ev.id);
      if (slot) slot.append(this._inset('', ev.text));

    } else if (ev.kind === 'compact_keep') {
      // under its compact row, between the seam and the summary; Codex has no row
      const slot = S.compacts.get(ev.id), row = this._keepRow(ev);
      if (slot && slot.parentNode) slot.parentNode.insertBefore(row, slot);
      else put(row);

    } else if (ev.kind === 'death') {
      if (!ev.parent && !S.paging) this._clearTopLive();
      put(this._deathRow(ev));

    } else if (ev.kind === 'limit') {
      if (!ev.parent && !S.paging) this._clearTopLive();
      put(this._limitRow(ev));

    } else if (ev.kind === 'restored' || ev.kind === 'notice') {
      // the resume notice says how much is above the replayed page
      if (ev.earlier != null && !(S.older && S.older.pages)) {
        S.older = {n: ev.earlier, more: ev.more !== undefined ? !!ev.more : ev.earlier > 0};
        this._trimSay();
      }
      put(el('div', {class: 'faint', style: {fontSize: '10px', padding: '1px 2px',
        whiteSpace: 'pre-wrap', opacity: .85},
        title: (ev.argv || []).join(' ')}, ev.text));

    } else if (ev.kind === 'stderr' || ev.kind === 'error') {
      if (ev.kind === 'error') {
        if (host === S.feed && S.turn) { S.turn.loud = true; this._quietTurn(S.turn, false); }
        const r = this._row({name: 'Error', dot: 'var(--loss)',
          summary: String(ev.text).slice(0, 90)});
        r.line.firstChild.style.color = 'var(--loss)';
        r.detail.append(this._inset('', ev.text, 'err'));
        put(r.outer);
        // A message the CLI never received goes straight back where the user
        // can resend it, rather than being lost to the scrollback — but only
        // as it HAPPENS. This event is the server's restore notice, which is
        // ephemeral and therefore lives in the ring for the life of the
        // process; replaying it on every cold mount re-stuffed the composer
        // with the same old message every time the user came back to the pane.
        // The text is still on screen in the error row either way.
        if (ev.unsent && S.ta && this._fresh(ev) && !S.ta.value.trim()) {
          S.ta.value = ev.unsent;
        }
      } else {
        put(el('div', {class: 'faint mono', style: {fontSize: '10px',
          padding: '1px 2px', whiteSpace: 'pre-wrap'}}, ev.text));
      }
    }
  },

  /* ── removing things from the context ──────────────────────────────
     Every unit the server could identify carries `row`: the uuid of its line
     in the CLI's own transcript. That is the only id that maps a thing on
     screen to a line on disk, and pruning is a rewrite of that file, so a unit
     without one simply has no × — it cannot be targeted honestly.

     An edit mode from the / menu ("i dont like the x always appearing, should maybe be in the settings of
     the agent pane since i do it so rare"): the × exists on every unit but shows only while `Remove messages` is on, where it
     stands at rest with nothing to hover for. Per pane, it stays on across a reload; Cancel and Remove end it. */
  REMOVE_MODE: 'wb.agent.removeMode:',

  _removable(node, ev) {
    if (!ev || ev.i === undefined) return node;
    const S = this._s, el = WB.el;
    if ((S.snap || S.last || {}).capabilities?.prune === false) return node;
    const x = el('button', {class: 'mini agent-rm', title: 'Remove from context',
      'aria-label': 'Remove from context', html: this.ICON.close,
      onclick: e => { const u = S.units.get(ev.i);
        e.stopPropagation(); if (u && u.row) this._stage(u.row); }});
    x.hidden = !ev.row;                         // no transcript row: no ×
    /* The wrapper inherits `toolrow`, or hiding tool calls leaves holes.
       `display:none` on the INNER row collapses it to zero height, but this
       wrapper stays a child of a flex column with a gap — so every hidden
       call still claims its share of that gap. Measured on a real transcript:
       165 of 230 rows went to zero height and the space between what was left
       grew to 52px, 36px, 20px where runs of tool calls had been. */
    const wrap = el('div', {class: node.classList &&
        node.classList.contains('toolrow') ? 'toolrow' : null,
      style: {position: 'relative'}}, node, x);
    S.units.set(ev.i, {wrap, x, row: ev.row || null,
                       chars: (ev.text || ev.input || '').length});
    return wrap;
  },

  _removeModeRead() {
    const S = this._s;
    try { S.removeMode = localStorage.getItem(this.REMOVE_MODE + S.key) === '1'; } catch (_) { S.removeMode = false; }
    this._paintStage();
  },

  _removeMode(on) {
    const S = this._s;
    S.removeMode = !!on;
    try {
      if (on) localStorage.setItem(this.REMOVE_MODE + S.key, '1');
      else localStorage.removeItem(this.REMOVE_MODE + S.key);
    } catch (_) {}
    if (!on) S.stage.clear();
    this._paintStage();
  },

  _stage(row) {
    const S = this._s;
    if (S.stage.has(row)) S.stage.delete(row); else S.stage.add(row);
    this._paintStage();
  },

  _clearStage() { this._removeMode(false); },

  _paintStage() {
    const S = this._s;
    let chars = 0;
    for (const u of S.units.values()) {
      const on = !!u.row && S.stage.has(u.row);
      const row = u.wrap.firstElementChild;     // the × stays clear: it is how a staged row comes back
      row.style.opacity = on ? '.4' : '';
      row.style.textDecoration = on ? 'line-through' : '';
      u.x.classList.toggle('on', on);
      if (on) chars += u.chars || 0;
    }
    const n = S.stage.size;
    if (S.scroll) S.scroll.classList.toggle('agent-removing', !!S.removeMode);
    if (!S.stageBar) return;
    S.stageBar.style.display = S.removeMode || n ? 'flex' : 'none';
    S.stageBar.lastElementChild.disabled = !n;
    S.stageBar.lastElementChild.style.opacity = n ? '' : '.45';
    // chars/4 is the usual rough token ratio; it is labelled ~ because it is a
    // guess, and claiming an exact saving we cannot measure would be a lie
    S.stageLabel.textContent = !n ? 'Pick × on what to remove' : n + (n === 1 ? ' entry' : ' entries') +
      (chars ? '  ·  ~' + WB.fmt.n(Math.round(chars / 4)) + ' tokens' : '');
    S.stageLabel.title = 'Removing writes a forked session without these ' +
      'entries and continues there. Token figure is an estimate from text ' +
      'length, not a measurement.';
  },

  async _prune() {
    const S = this._s;
    const rows = [...S.stage];
    if (!rows.length || S.pruning) return;      // a double tap on Remove forked the chat twice
    S.pruning = true;
    let d;
    try { d = await this._post('/api/agent/prune', {rows}); } finally { S.pruning = false; }
    if (S.dead || !d || d.error) return;
    this._removeMode(false);
    WB.toast('removed ' + (d.stats ? d.stats.dropped : rows.length) +
             ' · forked to ' + String(d.session_id || '').slice(0, 8));
    await this._reload();
  },

  /* The transcript was REPLACED, not appended to, so the incremental cursor is
     meaningless. Two views on one session both land here and agree. */
  async _reload() {
    const S = this._s;
    const seq = S.reloadSeq = (S.reloadSeq || 0) + 1;
    let st;
    try { st = await WB.get('/api/agent/state', {key: S.key, viewer: S.viewer, history: 0}); } catch (_) { return false; }
    if (S.dead || !st || st.error) return false;
    if (S.reloadSeq !== seq) return true;
    this._wipe();
    S.gen = st.gen;
    this._remember(st);
    this._ingest(st);
    // A poll sent before this redraw carries the old cursor; its reply would
    // render the rows since then a second time (seen after a server restart).
    S.pollGen++;
    // The cursor moved backwards under the stream (the transcript was
    // REPLACED, not appended to), so its own `since` is meaningless now.
    this._restream();
    return true;
  },

  _clearTopLive() {
    const S = this._s;
    if (!S) return;
    S.liveTxt.delete('');
    S.liveThink.delete('');
    for (const id of ['t:', 'k:']) {
      for (const m of [S.lives, S.orphans]) {
        const n = m.get(id);
        if (n) {
          m.delete(id);
          if (n.__raf) { cancelAnimationFrame(n.__raf); n.__raf = 0; }
          n.remove();
        }
      }
    }
  },

  _showTools(on) {
    const S = this._s;
    S.showTools = !!on;
    try { localStorage.setItem('wb.agent.tools', on ? 'on' : 'off'); } catch (_) {}
    if (S.scroll) S.scroll.classList.toggle('notools', !on);
    this._syncRuns();
  },
};
