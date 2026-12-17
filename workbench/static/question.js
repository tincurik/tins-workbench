/* The card of a question a pane puts to the owner (panes/question.py; "the question should be bundled with the yes no kinda like cc codex permissions work ... and then i can expand
   the question like i would expand a gist"). One box, as a Claude Code or Codex prompt: the QUESTION line is its title, Yes and No stand beside it, the default marked, x to drop it, and
   the text the pane wrote above that line opens inside the box from the title, the way a gist line opens. That text is not loose in the chat: `split` takes it out of the message when it
   renders (streaming.js `_asks`), and the card takes the place of the question's line there. A click is his reply in that pane. An answered card is gone, his answer stands as his own line
   in the flow and the message shows the question's line again, marked with what he answered, its text one click away, nothing pinned ("why are these past decisions now cluttering my view"). A text he had open in the card stays open in
   that line (one fold memory, `memKey`); the message is never removed ("I still want to be able to read it in chat maybe. Even though I've made a decision"). The server picks
   what shows, and it keeps the state, so a reload, a restart and the phone all read the same.
   Every open question has its card, under its own message however many later ones came ("why can we only have one question at a time? What the fuck?"). A chip above the composer
   counts them ("2 open questions") and lists them; a row scrolls to its card, and a card whose message is not on the page stands in the list itself, so none is out of reach.

   WB.question.split(text) -> {asks: [{q, line, why}], rest, text} | null, as asked_in in panes/question.py reads it.
   WB.question.mount({pane, feed: () => the chat feed, slot: the element the open-questions chip goes in, fold: the pane's fold memory, reply(it, box): Reply pressed, showing(ids): the cards up now}) -> {refresh(), stop()}; the click goes through the form
   door of static/grantcard.js. The default is filled and named; the agent's recommendation is a red ring on its button ("i want the recommendation indicated on the buttons themselves not in text like that like a
   red outline around the recommended action"). Only a recommendation no button carries reads as a line. Reply makes his next message a reply on the card. */
(function () {
  const POLL_MS = 3000, PENDING = '/api/agent/question/pending', CLICK = '/api/agent/question/click';
  const send = (id, choice) => WB.signoff.withToken(token => WB.grantcard.formPost(CLICK, {token, id, choice}));
  const plain = s => String(s || '').replace(/[\s*_`]+/g, '').toLowerCase();
  const FENCE = /^[ \t]*```[\s\S]*?^[ \t]*```[ \t]*$/gm;
  /* QUESTION FOR USER:, QUESTION FOR USER: or QUESTION FOR <host config owner_name>: (panes/_agent/mention.py OWNER_RE) */
  const WHO = () => 'OWNER_KEY|USER' + String((window.WB && WB.host && WB.host.owner_name) || '').trim().split(/\s+/)[0].replace(/[^\w-]/g, '').replace(/^.+$/, '|$&');
  const MARK = () => new RegExp('^[ \\t>*_-]*QUESTION FOR (?:' + WHO() + ')\\s*:\\s*(\\S.*)$', 'gim');
  /* The fold memory of one question's text, the same in its card and in its line, so a card read open is an answered line left open ("when I press yes or no on a spec like this it
     completely disappears ... I still want to be able to read it in chat"). */
  const memKey = (q, why) => 'ask.' + plain(q).slice(0, 60) + '|' + String(why || '').length + ':' + plain(why).slice(0, 40);
  /* The card and its line are one text: opening or closing it in the card does the same in the line standing behind it. */
  function syncLine(ask, open) {
    const line = ask && ask.querySelector(':scope > .qc-line.gist-more');
    if (!line) return;
    line.setAttribute('aria-expanded', String(open));
    ask.querySelectorAll(':scope > .gist-pre').forEach(n => { n.hidden = !open; });
    ask.querySelectorAll(':scope > .gist-figs').forEach(n => { n.hidden = open; });
  }
  const trim = s => String(s || '').replace(/^[*_`\s]+|[*_`\s]+$/g, '');
  const ADVICE = /[\s;,.]*\bRECOMMEND(?:S|ED)?\s*:\s*(.*?)(?=[\s;,.]*\bDEFAULT\s*:|$)/i;
  const REPLY_ICON = '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M5 3 2 6l3 3M2 6h6a4 4 0 0 1 4 4v1"/></svg>';

  function split(text) {
    const src = String(text || '');
    if (!new RegExp('QUESTION FOR (?:' + WHO() + ')', 'i').test(src)) return null;
    const mask = src.replace(FENCE, m => m.replace(/[^\n]/g, ' ')), asks = [];
    let at = 0;
    for (const m of mask.matchAll(MARK())) {
      const adv = ADVICE.exec(m[1]), bare = adv ? m[1].slice(0, adv.index) + m[1].slice(adv.index + adv[0].length) : m[1];
      const said = /^(.*?)(?:[\s;,.]*\bDEFAULT\s*:\s*(.*))?$/i.exec(bare);
      const q = trim(said[1]), d = trim(said[2]), r = adv ? trim(adv[1]) : '', tail = [r && 'recommend: ' + r, d && 'default: ' + d].filter(Boolean).join('; ');
      asks.push({q, why: src.slice(at, m.index).trim(), line: 'Question: ' + q + (tail ? ' (' + tail + ')' : '')});
      at = m.index + m[0].length;
    }
    return asks.length ? {asks, rest: src.slice(at).trim(), text: src} : null;
  }

  const LS = 'wb.agent.openQuestions';
  function lsGet() { try { return localStorage.getItem(LS) === '1'; } catch (_) { return false; } }
  function lsSet(on) { try { localStorage.setItem(LS, on ? '1' : '0'); } catch (_) {} }

  function mount(opts) {
    if (window.WB && WB.guest) return {refresh() {}, stop() {}};
    const el = WB.el, fold = opts.fold;
    const L = {sig: null, dead: false, asked: 0, took: 0, busy: new Set(), rows: new Map(), items: [], answered: [], listOpen: lsGet()};
    /* A re-render of the feed (a reconnect, a reload's history) drops the cards: back at once, not a poll later, so no button goes from under his finger. */
    const watch = new MutationObserver(() => place(L.items));

    function card(it) {
      const msg = el('span', {class: 'qc-msg', role: 'status'}), acts = el('span', {class: 'qc-acts', onpointerdown: () => WB.signoff.prime()});
      const answer = async choice => {
        if (L.busy.has(it.id)) return;
        L.busy.add(it.id);
        acts.querySelectorAll('button').forEach(b => { b.disabled = true; });
        const r = await send(it.id, choice).catch(() => ({error: 'not saved: the Workbench did not answer'}));     // liveToken gives up after DOWN_MS
        L.busy.delete(it.id);
        if (L.dead) return;
        if (r && r.ok) { L.sig = null; refresh(); return; }
        msg.textContent = (r && r.error) || 'not saved';
        acts.querySelectorAll('button').forEach(b => { b.disabled = false; });
        if (r && r.stale) { L.sig = null; refresh(); }
      };
      const optsList = it.options || [], qText = it.text || '';
      acts.replaceChildren(
        ...optsList.map(o => el('button', {type: 'button', class: 'qc-opt' + (o.default ? ' qc-def' : '') + (o.recommend ? ' qc-rcm' : ''), ...(o.recommend ? {title: 'Recommended', 'aria-label': o.label + (o.default ? ' (default)' : '') + ', recommended'} : {}), onclick: () => answer(o.label)}, o.default ? o.label + ' (default)' : o.label)),
        ...(opts.reply ? [el('button', {type: 'button', class: 'qc-opt qc-reply', title: 'Reply in words', 'aria-label': 'Reply in words', html: REPLY_ICON + '<span>Reply</span>', onclick: () => opts.reply(it, box)})] : []),
        el('button', {type: 'button', class: 'qc-opt qc-x', title: 'Drop this question', 'aria-label': 'Drop this question', onclick: () => answer('dismiss')}, '×'));
      /* The title is the switch, as a gist line is: a link stays a link, selected text stays selected, Enter works, and the state outlives a reload. With nothing above the question it is only a title. */
      const why = it.why || '', mem = memKey(qText, why);
      let open = !!why && !!fold && fold.has(mem);
      const pre = why ? el('div', {class: 'md wide gist-pre qc-why', hidden: !open, html: WB.md(why, {files: true})}) : null;
      const figs = why && fold ? fold.figs(why) : null;
      if (figs) { figs.classList.add('qc-figs'); figs.hidden = open; }
      const head = el('div', {class: 'qc-q gist-line' + (why ? ' gist-more' : ''), ...(why ? {role: 'button', tabindex: '0', 'aria-expanded': String(open)} : {})}, qText);
      const box = el('div', {class: 'question gist-fold', role: 'group', 'aria-label': 'Answer to: ' + qText, 'data-question-id': it.id},
        head, msg, acts, it.recommend && !optsList.some(o => o.recommend) ? el('span', {class: 'qc-rec'}, el('b', {}, 'Recommends: '), it.recommend) : '', it.note ? el('span', {class: 'qc-note'}, 'Default: ' + it.note) : '', ...(pre ? [pre] : []), ...(figs ? [figs] : []));
      if (why) {
        head.onkeydown = e => { if (e.key === 'Enter' && e.target === head) { e.preventDefault(); head.click(); } };
        head.onclick = e => {
          if (e.target.closest('a,button,img') || String(getSelection() || '')) return;
          e.stopPropagation();
          const was = head.getBoundingClientRect().top;
          open = !open;
          pre.hidden = !open;
          if (figs) figs.hidden = open;
          head.setAttribute('aria-expanded', String(open));
          if (fold) { fold.set(mem, open); fold.hold(box, head, was, open); }
          const row = L.rows.get(it.id);
          if (row) syncLine(row.ask, open);
        };
      }
      return box;
    }

    /* The place of the question in the message that asks, the newest that holds its words; else, while that message is still being written, the message itself. */
    function placeOf(it, feed) {
      const want = plain(it.text).slice(0, 60), all = feed.querySelectorAll('.md.chat');
      for (let i = all.length - 1; i >= 0; i--) {
        const ask = [...all[i].querySelectorAll(':scope > .qc-ask')].find(a => plain(a.dataset.qc).includes(want));
        if (ask) return {ask};
        if (plain(all[i].textContent).includes(want)) return {at: all[i]};
      }
      return {};
    }

    function vacate(row) {
      if (row.ask) row.ask.classList.remove('qc-live');
      row.ask = null;
    }

    /* What he answered stays on the message that asked: its line says the answer and the text above it opens as before. A card still up, or a dropped one, marks nothing. */
    function mark(feed) {
      for (const a of L.answered) {
        const want = plain(a.text).slice(0, 60);
        const ask = [...feed.querySelectorAll('.md.chat > .qc-ask:not([data-answer]):not(.qc-live)')].find(x => plain(x.dataset.qc).includes(want));
        if (!ask) continue;
        const word = a.via === 'replied' ? 'Replied' : String(a.choice).slice(0, 40), line = ask.querySelector(':scope > .qc-line');
        ask.dataset.answer = word;
        if (line) line.dataset.answer = word;    // the css reads attr() on the line, the element the mark is drawn on
      }
    }

    function place(items) {
      const feed = opts.feed && opts.feed();
      if (!feed) return;
      if (feed !== L.feed) { watch.disconnect(); watch.observe(feed, {childList: true}); L.feed = feed; }
      L.orphans = [];
      const under = new Map(), chats = feed.querySelectorAll('.md.chat'), newest = chats[chats.length - 1];
      const moved = newest !== L.newest;      // a newer message may ask the same words again
      L.newest = newest;
      for (const it of items) {
        const row = L.rows.get(it.id);
        if (!row) continue;
        const first = !row.node.isConnected;
        if (moved || first || !row.ask || !row.ask.isConnected) {
          const got = placeOf(it, feed);
          if (got.ask !== row.ask) vacate(row);
          row.ask = got.ask || null; row.at = got.at || null;
        }
        if (row.ask) {
          row.ask.classList.add('qc-live');
          if (row.node.parentElement !== row.ask) row.ask.append(row.node);
        } else if (row.at) {
          const had = under.get(row.at), before = had || row.at;
          if (before.nextElementSibling !== row.node) before.after(row.node);
          under.set(row.at, row.node);
        } else { L.orphans.push(row.node); continue; }    // no message on the page to sit in: it stands in the list, never lost
        if (first && (row.ask ? row.ask.closest('.md.chat') : row.at) === newest) setTimeout(() => { if (!L.dead && row.node.isConnected) try { row.node.scrollIntoView({block: 'nearest'}); } catch (_) {} }, 20);
      }
      mark(feed);
      list();
    }

    /* The chip: scoped strictly to THIS pane's own open questions (never spams other panes).
       A single inline card already sits in the thread; show the composer chip only for 2+ own questions or off-page orphans. */
    function list() {
      const slot = opts.slot;
      if (!slot) { for (const n of L.orphans) n.remove(); return; }
      const items = L.items, n = items.length, showChip = n > 1 || L.orphans.length > 0;
      slot.hidden = !showChip;
      if (!showChip) { slot.replaceChildren(); return; }
      const chip = el('button', {type: 'button', class: 'qc-chip', 'aria-expanded': String(L.listOpen), title: 'Open questions in this pane', onclick: () => { L.listOpen = !L.listOpen; lsSet(L.listOpen); list(); }},
        el('b', {}, String(n)), ' open question' + (n === 1 ? '' : 's'));
      const rows = L.listOpen ? el('ul', {class: 'qc-rows'},
        ...items.map(it => el('li', {}, el('button', {type: 'button', class: 'qc-row', title: 'Show this question', onclick: () => go(it)}, it.text)))) : '';
      const lost = L.orphans.length ? el('div', {class: 'qc-lost'}, ...L.orphans) : '';
      slot.replaceChildren(chip, ...(rows ? [rows] : []), ...(lost ? [lost] : []));
    }

    function go(it) {
      const row = L.rows.get(it.id), node = row && row.node;
      if (!node || !node.isConnected) return;
      try { node.scrollIntoView({block: 'center', behavior: 'smooth'}); } catch (_) {}
      clearTimeout(node._ft);
      node.classList.remove('qc-flash'); void node.offsetWidth; node.classList.add('qc-flash');
      node._ft = setTimeout(() => node.classList.remove('qc-flash'), 1600);
    }

    async function refresh() {
      if (L.dead || !opts.pane) return;
      const n = ++L.asked;
      let r;
      try { r = await WB.get(PENDING, {key: opts.pane}); } catch (_) { return; }
      if (L.dead || n < L.took) return;      // a slower poll answering after a newer one (or after stop) would put an answered card back
      L.took = n;
      /* Strictly one pane, one question: never mirror other panes' questions into this pane's footer. */
      const own = (r && r.items) || [], sig = own.map(i => i.id).join();
      if (sig !== L.sig) {
        L.sig = sig;
        const rows = new Map();
        for (const it of own) rows.set(it.id, L.rows.get(it.id) || {node: card(it)});
        for (const [id, row] of L.rows) if (!rows.has(id)) { row.node.remove(); vacate(row); }
        L.rows = rows;
      }
      L.items = own; L.answered = (r && r.answered) || [];
      if (opts.showing) opts.showing(own.map(i => i.id));
      if (own.length) WB.signoff.prime();     // the token in hand before his click (shell/api.js)
      place(own);    /* every poll: the message may land after the card */
    }

    const pulse = window.WBpulse || (window.WB && WB.pulse);
    const off = pulse ? pulse.on('questions_rev', refresh) : null;
    const t = off ? null : setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);
    refresh();
    return {refresh, stop() { L.dead = true; if (off) off(); if (t) clearInterval(t); watch.disconnect(); for (const [, row] of L.rows) { row.node.remove(); vacate(row); } if (opts.slot) { opts.slot.replaceChildren(); opts.slot.hidden = true; } }};
  }

  window.WB = window.WB || {};
  WB.question = {mount, split, memKey};
})();
