const agentStreaming = {
  /* Live streaming: the server keeps the partial block, we mirror it. When the
     block closes the CLI sends the finished text and the server drops the
     partial, so the same words never render twice. */
  _syncLive(d) {
    const S = this._s, el = WB.el;
    if (!S || S.dead) return;
    const want = new Map();
    Object.entries(d.live || {}).forEach(([k, v]) => want.set('t:' + k, {k, v, think: false}));
    // Top-level live thinking (Claude `k:`) renders inside the unified inline thinking pill (status.js),
    // keeping one calm pulsing pill that expands on tap and works in Focus mode without duplicating cues.
    S.liveThinkText = (d.live_think && d.live_think['']) ? String(d.live_think['']) : '';
    Object.entries(d.live_think || {}).forEach(([k, v]) => { if (k) want.set('k:' + k, {k, v, think: true}); });
    for (const [id, node] of S.lives)
      if (!want.has(id)) {
        // The finished text event for this block may be one frame behind the
        // drop. Hold the node briefly so _render can adopt it in place; pair rAF
        // with a timer because rAF pauses while a mobile tab is hidden.
        S.lives.delete(id);
        const prev = S.orphans.get(id);
        if (prev && prev !== node) {
          if (prev.__raf) { cancelAnimationFrame(prev.__raf); prev.__raf = 0; }
          prev.remove();
        }
        S.orphans.set(id, node);
        let raf = 0, tm = 0;
        const drop = () => {
          if (raf) { cancelAnimationFrame(raf); raf = 0; }
          if (tm) { clearTimeout(tm); tm = 0; }
          if (S.orphans.get(id) === node) {
            S.orphans.delete(id);
            if (node.__raf) { cancelAnimationFrame(node.__raf); node.__raf = 0; }
            node.remove();
          }
        };
        raf = requestAnimationFrame(drop);
        tm = setTimeout(drop, 250);
      }
    // Belt and braces: a live pill nothing tracks any more can never finish.
    const tracked = new Set([...S.lives.values(), ...S.orphans.values()]);
    if (S.feed) S.feed.querySelectorAll('.live-folded').forEach(n => { if (!tracked.has(n)) n.remove(); });
    for (const [id, {k, v, think}] of want) {
      let node = S.lives.get(id);
      if (!node) {
        // The live node must be VISUALLY IDENTICAL to the finished one,
        // markdown included. It used to hold raw text and then be replaced
        // by a formatted block when the turn closed, so every answer
        // arrived as unreadable source and reflowed a second later:
        // "it comes in raw and then it gets formatted in a second or two
        // making it impossible to read as it comes out".
        node = el('div', {class: think ? 'focus-machinery live-thinking' : 'md wide chat',
          style: {fontSize: think ? '12px' : '',
          whiteSpace: think ? 'pre-wrap' : '',
          padding: think ? '1px 2px' : '',
          fontFamily: think ? 'var(--mono)' : '',
          color: think ? 'var(--faint)' : 'var(--ink)'}});
        // A streaming reply shows as one "writing…" pill, not a wall of text
        // scrolling past: it folds to its Gist when it lands (// "I'm seeing the long output first, and it's kind of distracting").
        // Clicking the pill (the node itself, not its text) shows it live.
        if (!think) {
          node.classList.add('live-folded');
          node.onclick = e => { if (e.target === node) node.classList.toggle('live-open'); };
        }
        S.lives.set(id, node);
        this._host(k || null).append(node);
      }
      if (node.__src === v) continue;
      window.WBact?.streaming(S.key);
      this._liveUpdate(node, v, think);
      // automatic wakes stay hidden while streaming until they address the owner (transcript.js _wakeLoud)
      if (!think && !k) {
        const turn = S.turn;
        const auto = !!((turn && turn.auto) || (d && d.quiet && !(turn && turn.typed)));
        const pureQuiet = /^\s*\[quiet\]\s*$/i.test(v || '');
        node.classList.toggle('quiet-wake', !(turn && (turn.typed || turn.loud)) && (pureQuiet || (auto && !(this._wakeLoud && this._wakeLoud(v)))));
      }
    }
    if (this._syncThinkPill) this._syncThinkPill();
    if (this._emitState) this._emitState();
  },

  /* ── streaming renderer ──────────────────────────────────────────────
     A live block is a run of FROZEN paragraphs and one TAIL. Deltas go to the
     tail. When a paragraph boundary lands — a blank line outside a code
     fence, the line that opens a fence, or the line that closes one — the
     completed prefix is parsed to markdown ONCE and frozen; it never reflows
     again. Only the tail (the current paragraph) is re-rendered, at most once
     per animation frame, so a long answer costs one parse per paragraph
     instead of one whole-message parse every poll. While a fence is open the
     tail is shown as code, so code never flashes as prose. This is what the
     VS Code extension does. Thinking is plain text appended to one text node. */
  _liveUpdate(node, v, think) {
    if (think) {
      if (!node.__tn || !v.startsWith(node.__src || '')) {
        node.textContent = '';
        node.__tn = document.createTextNode(v);
        node.append(node.__tn);
      } else if (v.length > node.__src.length) {
        node.__tn.appendData(v.slice(node.__src.length));
      }
      node.__src = v;
      return;
    }
    if (!node.__tail || !v.startsWith(node.__src || '')) {
      node.textContent = '';                 // first delta, or restarted block
      node.__frozen = 0;
      node.__tail = WB.el('div', {class: 'live-tail'});
      node.append(node.__tail);
    }
    node.__src = v;
    node.dataset.words = Math.max(1, Math.round(v.length / 6));
    const b = this._liveBoundary(v, node.__frozen);
    if (b.at > node.__frozen) {
      const chunk = v.slice(node.__frozen, b.at);
      if (chunk.trim()) {
        node.insertBefore(WB.el('div', {class: 'live-frozen', html: WB.md(chunk, {files: true})}),
                          node.__tail);
        this._s.parses++;
      }
      node.__frozen = b.at;
    }
    node.__fence = b.fence;
    if (node.__raf) return;
    node.__raf = requestAnimationFrame(() => {
      node.__raf = 0;
      if (!this._s || this._s.dead || !node.__tail) return;
      this._liveTail(node);
    });
  },

  _liveTail(node) {
    const tail = node.__tail; if (!tail) return;
    const t = node.__src.slice(node.__frozen);
    if (!t.trim()) { tail.textContent = ''; tail.__pre = null; return; }
    if (node.__fence) {
      const body = t.replace(/^[^\n]*\n?/, '');      // drop the ``` line
      if (!tail.__pre) {
        tail.textContent = '';
        tail.__pre = WB.el('pre', {}, WB.el('code', {}));
        tail.append(tail.__pre);
      }
      tail.__pre.firstChild.textContent = body;
      return;
    }
    tail.__pre = null;
    tail.innerHTML = WB.md(t, {files: true});
    this._s.parses++;
  },

  /* The furthest point >= `from` at which everything before is a finished
     block; `fence` says whether the text after it is inside an open fence.
     `from` is always a line start, because every boundary is one. */
  _liveBoundary(v, from) {
    let at = from, fence = false, pos = from;
    const n = v.length;
    while (pos < n) {
      const nl = v.indexOf('\n', pos);
      const done = nl >= 0, end = done ? nl : n;
      const line = v.slice(pos, end);
      if (/^\s*```/.test(line)) {
        if (!fence) { fence = true; at = pos; }          // opening: freeze the prose before it
        else { fence = false; if (done) at = nl + 1; }   // closing: freeze through it
      } else if (!fence && done && /^\s*$/.test(line)) {
        at = nl + 1;
      }
      if (!done) break;
      pos = nl + 1;
    }
    return {at, fence};
  },

  /* The block is complete: freeze whatever is still in the tail, once. */
  /* A finished reply that ends in a **Gist:** line shows only that line; the
     rest is one click away and is in the transcript as written (The owner,
     2026-10-01: "i only care about the gist, the rest can be expandable on
     click ... by default hidden"). Streaming text stays whole: the gist comes
     last, so the fold happens when the message is final.
     `earlier` are the turn's previous text rows ("I'll check X", tools, then
     the answer): they hide behind the same button, one pill per turn (The owner,
     2026-10-04: "you said the other text not in a pill"). They are hidden in
     place with a class, so opening shows them where they were, between the
     tool rows. Returns true when the node folded. */
  _gist(node, text, earlier) {
    const m = [...text.matchAll(/^[ \t]*(?:\*\*Gist(?::\*\*|\*\*:)|Gist:)/gm)].pop();
    const rows = (earlier || []).filter(r => r.isConnected);
    const before = m ? text.slice(0, m.index).trim() : '';
    if (!m) return false;
    const el = WB.el;
    /* A gist alone looks like any other gist with nothing to open: the bar, no word "Gist:", no click ("when theres no extra
       details you shouldve formatted the same but no details but u shouldnt write gist there"). */
    if (!before && !rows.length) {
      if (node.__raf) { cancelAnimationFrame(node.__raf); node.__raf = 0; }
      node.textContent = '';
      node.__tail = null; node.__src = text; node.__frozen = text.length;
      node.classList.add('gist-fold');
      node.append(el('div', {class: 'gist-line', html: WB.md(text.slice(m.index + m[0].length).trim(), {files: true})}));
      this._s.parses++;
      return true;
    }
    /* An opened reply stays open through a reload, a remount and a later page of history (workbench/CLAUDE.md "A switched
       setting stays switched"); it was the most clicked control of the console, 352 clicks in two weeks (usage, 19-10 to 02-11). */
    const mem = this._autoKey(text);
    let open = this._foldHas(mem);
    const gistSrc = text.slice(m.index + m[0].length).trim();
    const pre = before ? el('div', {class: 'gist-pre', hidden: !open,
      html: WB.md(text.slice(0, m.index), {files: true})}) : null;
    /* The gist itself is the switch ("remove the yellow button and make it expand on click on that text"). A link in it
       stays a link and selected text stays selected. */
    let figs = null;
    const btn = el('div', {class: 'gist-line gist-more', role: 'button', tabindex: '0', 'aria-expanded': String(open),
      html: WB.md(gistSrc, {files: true}),   // the highlight says it is the gist; the word goes
      onkeydown: e => { if (e.key === 'Enter' && e.target === btn) { e.preventDefault(); btn.click(); } },
      onclick: e => {
        if (btn.__plain || e.target.closest('a,button,img') || String(getSelection() || '')) return;
        e.stopPropagation();
        /* The turn's earlier texts open ABOVE the button: left alone they pushed it, and the answer under it, behind the
           composer. The button stays under the pointer and the answer opens right below it. */
        const was = btn.getBoundingClientRect().top;
        open = !open;
        if (pre) pre.hidden = !open;
        if (figs) figs.hidden = open;
        rows.forEach(r => r.classList.toggle('gist-hid', !open));
        btn.setAttribute('aria-expanded', String(open));
        this._foldSet(mem, open);
        this._holdOpen(node, btn, was, open);
      }});
    /* The figures stay in view under the Gist while the details are folded ("theres
       immediately an image in the chat"); opening the details shows them in place instead.
       Deduplicate against any image already rendered inside the Gist line itself (08-12). */
    const figsOf = withRows => {
      const seen = new Set();
      btn.querySelectorAll('img').forEach(i => { const k = i.getAttribute('src') || i.dataset.src; if (k) seen.add(k); });
      if (WB.mdFigures) {
        const g = document.createElement('template');
        g.innerHTML = WB.mdFigures(gistSrc);
        [...g.content.children].forEach(n => { const k = n.getAttribute('src') || n.dataset.src; if (k) seen.add(k); });
      }
      const extra = withRows ? rows.map(r => r.__src && WB.mdFigures ? WB.mdFigures(r.__src)
        : [...r.querySelectorAll('img.wbfig')].map(i => i.outerHTML).join('')).join('') : '';
      return this._figsOf(before ? text.slice(0, m.index) : '', seen, extra);
    };
    figs = figsOf(true);
    if (figs) figs.hidden = open;
    if (!open) rows.forEach(r => r.classList.add('gist-hid'));
    // A later text in the same turn means this was not the last word after
    // all: give the earlier blocks back and fold only this one, as before.
    node.__unfold = () => {
      rows.forEach(r => r.classList.remove('gist-hid'));
      rows.length = 0;
      if (figs) { const f = figsOf(false); if (f) f.hidden = figs.hidden; figs.replaceWith(...(f ? [f] : [])); figs = f; }
      if (!pre) {                                        // nothing left to open: plain text again
        btn.__plain = true; btn.classList.remove('gist-more'); ['role', 'tabindex', 'aria-expanded'].forEach(a => btn.removeAttribute(a));
        node.classList.remove('gist-fold');
      }
    };
    if (node.__raf) { cancelAnimationFrame(node.__raf); node.__raf = 0; }
    node.textContent = '';
    node.__tail = null; node.__src = text; node.__frozen = text.length;
    node.classList.add('gist-fold');
    node.append(btn, ...(pre ? [pre] : []), ...(figs ? [figs] : []));
    this._s.parses++;
    return true;
  },

  /* The switch stays under the pointer and what it opens comes right below it. Low on the page the text would open as three lines above the composer: then, and only then, it comes up to
     show what fits. */
  _holdOpen(node, btn, was, open) {
    const sc = this._s && this._s.scroll;
    const at = Date.now(), S = this._s;
    let anchor = was;
    if (open && sc) {
      const box = S.ta && S.ta.closest('.agent-composer');
      const r = sc.getBoundingClientRect(), floor = box ? box.getBoundingClientRect().top - 10 : r.bottom;
      const need = node.getBoundingClientRect().bottom - btn.getBoundingClientRect().top, room = floor - was;
      if (need > room && room < r.height * .45) anchor = Math.max(r.top + 8, floor - Math.min(need, r.height * .7));
    }
    // lazy rows above take their real height over the next frames; a hand on the page ends it
    const hold = n => {
      if (!S || S.dead || !sc || !btn.isConnected || (S.handAt || 0) > at) return;
      sc.scrollTop += btn.getBoundingClientRect().top - anchor;
      if (n) requestAnimationFrame(() => hold(n - 1));
    };
    hold(10);
  },

  /* The figures of a folded text, which stay in view while it is folded ("theres immediately an image in the chat"). */
  _figsOf(src, seen, extra) {
    const html = (src && WB.mdFigures ? WB.mdFigures(src) : '') + (extra || '');
    if (!html) return null;
    const t = document.createElement('template');
    seen = seen || new Set();
    t.innerHTML = html;
    [...t.content.children].forEach(n => {
      const k = n.getAttribute('src') || n.dataset.src;
      if (seen.has(k)) n.remove(); else seen.add(k);
    });
    return t.content.children.length ? WB.el('div', {class: 'md wide gist-figs'}, t.content) : null;
  },

  /* A finished reply of a pane he talks to that asks with the marker (WB.question.split): each question gets its place in the message, its line and the text above it folded under the line
     the way a gist folds. static/question.js puts the live card in that place and the line steps aside; answered, the line is what stays. What follows the last marker stays as it would
     (`folded`: _gist has drawn it). Streaming text stays whole, as with a gist. */
  _asks(node, said, folded) {
    const el = WB.el;
    if (!folded) {
      if (node.__raf) { cancelAnimationFrame(node.__raf); node.__raf = 0; }
      node.textContent = '';
      node.__tail = null;
      if (said.rest) node.append(el('div', {html: WB.md(said.rest, {files: true})}));
    }
    node.__src = said.text; node.__frozen = said.text.length;
    node.classList.add('gist-fold');
    node.prepend(...said.asks.map(a => {
      const mem = WB.question.memKey(a.q, a.why);
      let open = !!a.why && this._foldHas(mem);
      const pre = a.why ? el('div', {class: 'gist-pre', hidden: !open, html: WB.md(a.why, {files: true})}) : null;
      const figs = a.why ? this._figsOf(a.why) : null;
      if (figs) figs.hidden = open;
      const line = el('div', {class: 'gist-line qc-line' + (pre ? ' gist-more' : ''), ...(pre ? {role: 'button', tabindex: '0', 'aria-expanded': String(open)} : {}),
        html: WB.md(a.line, {files: true})});
      if (pre) {
        line.onkeydown = e => { if (e.key === 'Enter' && e.target === line) { e.preventDefault(); line.click(); } };
        line.onclick = e => {
          if (e.target.closest('a,button,img') || String(getSelection() || '')) return;
          e.stopPropagation();
          const was = line.getBoundingClientRect().top;
          open = line.getAttribute('aria-expanded') !== 'true';    // the card behind it may have changed it (question.js syncLine)
          pre.hidden = !open;
          if (figs) figs.hidden = open;
          line.setAttribute('aria-expanded', String(open));
          this._foldSet(mem, open);
          this._holdOpen(node, line, was, open);
        };
      }
      return el('div', {class: 'qc-ask', 'data-qc': a.q}, line, ...(pre ? [pre] : []), ...(figs ? [figs] : []));
    }));
    this._s.parses++;
  },

  _liveFinish(node, text) {
    node.classList.remove('live-folded', 'live-open', 'quiet-wake'); node.onclick = null;
    if (node.__raf) { cancelAnimationFrame(node.__raf); node.__raf = 0; }
    if (!node.__tail || !text.startsWith(node.__src || '')) {
      node.textContent = ''; node.__frozen = 0; node.__tail = null;
    }
    const rest = text.slice(node.__frozen || 0);
    if (node.__tail) { node.__tail.remove(); node.__tail = null; }
    if (rest.trim()) {
      node.append(WB.el('div', {class: 'live-frozen', html: WB.md(rest, {files: true})}));
      this._s.parses++;
    }
    node.__src = text; node.__frozen = text.length;
  },

  /* One quiet line closing the turn. The per-turn cost is a delta: the CLI
     reports total_cost_usd cumulatively for the life of the process. */
  _resultLine(ev) {
    const el = WB.el;
    const bits = [WB.fmt.dur((ev.duration_ms || 0) / 1000)];
    const tok = (ev.tok_in || 0) + (ev.tok_out || 0) +
      (ev.provider !== 'anthropic' ? (ev.cache_read || 0) + (ev.cache_write || 0) : 0);
    if (tok) bits.push(WB.fmt.n(tok) + ' tok');
    if (ev.cost != null) bits.push(WB.eurText(ev.cost, ev.provider));
    if (ev.denials) bits.push(ev.denials + ' denied');
    const n = el('div', {class: 'faint', style: {fontSize: '10px',
      padding: '2px 2px 7px', fontFamily: 'var(--mono)'},
      title: 'model     ' + (ev.model || '—') + '\n' +
             'steps     ' + (ev.num_turns || 0) + '\n' +
             'in / out  ' + WB.fmt.n(ev.tok_in) + ' / ' + WB.fmt.n(ev.tok_out) + '\n' +
             'cache     ' + WB.fmt.n(ev.cache_read) + ' read / ' +
                            WB.fmt.n(ev.cache_write) + ' write\n' +
             'context   ' + WB.fmt.n(ev.ctx_used) + ' / ' + WB.fmt.n(ev.ctx_window) + '\n' +
             (ev.provider !== 'anthropic' ? 'account allowance: Ops > Usage\n' :
              'session   ' + WB.eurText(ev.session_cost || 0, ev.provider) +
              '  (its share of the plan)\n') +
             'stopped   ' + (ev.stop_reason || '—')},
      bits.join('  ·  ') + (ev.interrupted ? '  ·  interrupted' : ''));
    if (ev.is_error && !ev.interrupted) {
      n.style.color = 'var(--loss)';
      if (ev.text) return el('div', {}, n,
        el('div', {class: 'faint', style: {fontSize: '10.5px', padding: '0 2px 7px',
          color: 'var(--loss)'}}, ev.text));
    }
    return n;
  },
};
