/* The reply line (The owner's Pass on "Reply line only", 03-11, analysis/answer-threads-pick): a reply to something older carries his words
   above it; a reply to the message just before carries nothing. The server pairs them (panes/_agent/replyline.py). No hover
   highlight on other messages ("im really against the single message highlighting"). */
const REPLY_ICON = '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M5 3 2 6l3 3M2 6h6a4 4 0 0 1 4 4v1"/></svg>';
const agentReplyLine = {
  _replySpan(m) { return m < 60 ? Math.max(1, Math.round(m)) + ' min' : m < 600 ? (m / 60).toFixed(1).replace('.0', '') + ' h' : Math.round(m / 60) + ' h'; },

  _replyHhmm(t) {
    const d = new Date(typeof t === 'number' ? t * 1000 : t);
    return isNaN(d) ? '' : String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
  },

  /* His message's row, if it is on the page: older ones are trimmed or on a page not loaded yet. */
  _replyFind(row) {
    const S = this._s;
    if (!row) return null;
    for (const u of S.units.values()) if (u.row === row && u.wrap && u.wrap.isConnected) return u.wrap;
    const r = (S.rows || []).find(x => x.row === row && x.node.isConnected);
    return r ? r.node : null;
  },

  _replyGo(target) {
    const S = this._s;
    if (!S || S.dead || !target || !target.isConnected) return;
    S.held = true; S.stick = false;              // streaming must not pull the view back while he reads it
    const go = () => { if (!S.dead && target.isConnected) try { target.scrollIntoView({block: 'center'}); } catch (_) {} };
    go();
    requestAnimationFrame(() => { go(); requestAnimationFrame(go); });   // lazy rows above take their real height first
    if (S.feed) S.feed.querySelectorAll('.reply-flash').forEach(e => e.classList.remove('reply-flash'));   // one lit at a time
    void target.offsetWidth; target.classList.add('reply-flash');
    target.addEventListener('animationend', () => target.classList.remove('reply-flash'), {once: true});
  },

  /* To his message, once lit, with a way back; not on the page: his words open under the line, a second press closes them. */
  _replyJump(stub, r, answer, back = '↓ Back to the answer') {
    const S = this._s, target = this._replyFind(r.row);
    if (!target || !target.getClientRects().length) {          // a row folded away has no place to go to
      const open = stub.nextElementSibling;
      if (open && open.classList.contains('reply-quote')) { open.remove(); return; }
      stub.after(WB.el('div', {class: 'reply-quote'}, r.text || ''));
      return;
    }
    this._replyGo(target);
    this._replyBackOff();
    const host = S.scroll && S.scroll.parentElement && S.scroll.parentElement.querySelector('.agent-dock');   // above the composer, however tall it grows
    if (!host) return;
    S.replyBack = WB.el('button', {type: 'button', class: 'reply-back', onclick: () => {
      this._replyBackOff();
      this._replyGo(answer);
    }}, back);
    host.append(S.replyBack);
    const box = S.scroll, pill = S.replyBack, watch = () => {       // he came back by hand, or the answer left the page: nothing to go back to
      if (S.dead) { this._replyBackOff(); return; }
      const a = answer.isConnected && answer.getBoundingClientRect(), v = box.getBoundingClientRect();
      if (!a || (a.top < v.bottom && a.bottom > v.top)) this._replyBackOff();
    };
    S.replyBackT = setTimeout(() => {                               // after the jump's own scrolls (_replyGo, two frames)
      S.replyBackT = 0;
      if (S.dead || S.replyBack !== pill) return;
      S.replyBackWatch = () => box.removeEventListener('scroll', watch);
      box.addEventListener('scroll', watch, {passive: true});
    }, 150);
  },

  /* The way back goes when it is used, when he scrolls back to the answer, when he sends a message and with the chat itself. */
  _replyBackOff() {
    const S = this._s;
    clearTimeout(S.replyBackT); S.replyBackT = 0;
    if (S.replyBack) S.replyBack.remove();
    if (S.replyBackWatch) S.replyBackWatch();
    S.replyBack = S.replyBackWatch = null;
  },

  _replyStub(r, ev, node, to) {
    const el = WB.el;
    const stub = el('button', {type: 'button', class: 'reply-line', title: to ? 'Jump to that message' : 'Jump to your message',
      html: REPLY_ICON,
      onclick: e => { e.stopPropagation(); this._replyJump(stub, r, node, to ? '↓ Back to your reply' : undefined); }});
    const sent = r.sent || ev.t, gap = typeof r.t === 'number' && typeof sent === 'number' ? this._replySpan((sent - r.t) / 60) + ' ago' : '';   // the reply's own time: a resumed pane stamps ev.t with the resume
    const tail = [r.more ? 'and ' + r.more + ' more' : '', gap].filter(Boolean).join(' · ');
    const words = r.text || '';
    stub.append(el('span', {}, r.at ? '… ' + words.slice(r.at) : words), ...(tail ? [el('b', {}, tail)] : []));   // the part of his message this answers; opened, the whole of it
    return stub;
  },

  /* Under his message when more than one reply answers it: how many, and a press goes to the last. */
  _replyChip(row) {
    const S = this._s, c = (S.replyCount || {})[row], at = c && c.n > 1 && this._replyFind(row);
    if (!at) return;
    const text = c.n + ' answers' + (c.t ? ', last ' + this._replyHhmm(c.t) : '');
    let chip = at.querySelector(':scope > .reply-chip');
    if (!chip) { chip = WB.el('button', {type: 'button', class: 'reply-chip', onclick: e => {
      e.stopPropagation();
      const last = (S.replyCount[row] || {}).node;
      if (last && last.isConnected) this._replyGo(last);
    }}); at.append(chip); }
    chip.textContent = text;
  },

  /* A page just landed above: its messages can hold a chip now, which their answers on and off that page counted while it was off-document. */
  _replyChips(rows) {
    for (const r of rows) if (r.row) this._replyChip(r.row);
  },

  /* A text of a reply landed. The line sits on the row that stays in view: a Gist folds the turn's earlier texts away. */
  _replyLine(turn, node, ev, folded) {
    const S = this._s, r = ev.reply;
    if (!r || !turn || turn.quiet) return;
    if (r.row) {
      const c = (S.replyCount ||= {})[r.row] ||= {n: 0, t: null, node: null, seen: new Set()};
      const again = ev.row && c.seen.has(ev.row);   // a resumed or compacted chat writes its old rows into the transcript again, under the same id
      if (ev.row) c.seen.add(ev.row);
      if (turn.answers !== r.row) { turn.answers = r.row; if (!again) c.n++; }
      if (!S.paging || !c.node || !c.node.isConnected) { c.node = node; c.t = r.sent || ev.t || c.t; }   // an older page brings earlier answers: one already on screen stays the last
      this._replyChip(r.row);
    }
    if (!r.late) return;
    if (turn.stub && !folded && turn.stubRow === r.row) return;
    if (turn.stub) turn.stub.remove();
    turn.stub = this._replyStub(r, ev, node);
    turn.stubRow = r.row;
    node.prepend(turn.stub);
  },

  /* His reply to a message of the agent's (The owner's Pass, 04-11, analysis/his-message-designs: "at the foot of the opened message", same on both widths).
     Reply sits at the foot and only an opened message shows it: a click on the green line already opens it. A message with nothing to open opens only this row; that
     is remembered like an opened message. My call: a message with no Gist works the same way, or the agent's plain words could not be replied to. */
  _replyFoot(node, ev) {
    if (ev.parent || !ev.text || ev.model === '<synthetic>') return;
    const mem = 'reply-foot:' + this._autoKey(ev.text), S = this._s;
    node.__replyEv = ev;                         // a question card in this message replies by it (`_replyCard`)
    S.replyAddr ??= new URLSearchParams(location.search).get('reply') || '';   // /?reply=<row> names the message that shows its Reply: a test copy opens on one
    node.append(WB.el('button', {type: 'button', class: 'reply-foot', html: REPLY_ICON + 'Reply', onclick: e => {
      e.stopPropagation();
      this._replyArm(node, ev);
    }}));
    if (this._foldHas(mem) || (ev.row && ev.row === S.replyAddr)) node.classList.add('reply-open');
    node.addEventListener('click', e => {
      if (node.querySelector(':scope > .gist-more') || e.target.closest('a,button,img,pre,code,input,textarea,summary,.question,.msg-ts') || String(getSelection() || '')) return;
      this._foldSet(mem, node.classList.toggle('reply-open'));
    });
  },

  /* Reply pressed: the pill over the composer says what his next message answers, × takes it back. */
  _replyArm(node, ev) {
    const S = this._s;
    if (!S || S.dead) return;
    const c = (node.querySelector(':scope > .gist-line') || node.querySelector(':scope > .qc-ask > .qc-line') || node).cloneNode(true);
    c.querySelectorAll('.reply-line,.reply-quote,.reply-foot,.msg-ts').forEach(n => n.remove());
    const sent = (ev.reply && ev.reply.sent) || ev.t;       // a resumed pane stamps ev.t with the resume
    this._replySet({row: ev.row || '', text: c.textContent.replace(/\s+/g, ' ').trim().slice(0, 160), t: typeof sent === 'number' ? Math.round(sent) : null});
    if (S.ta) S.ta.focus();
  },

  /* Reply on a question card, always in sight: a card fills its message, so the foot above could not show ("i cant reply to the yes nos in chat"). The id ties his words to that question (panes/question.py). */
  _replyCard(it, box) {
    const S = this._s;
    if (!S || S.dead) return;
    const msg = box.closest('.md.chat'), ev = (msg && msg.__replyEv) || {}, sent = (ev.reply && ev.reply.sent) || ev.t;
    this._replySet({question: it.id, row: ev.row || '', text: String(it.text).slice(0, 160), t: typeof sent === 'number' ? Math.round(sent) : null});
    if (S.ta) S.ta.focus();
  },

  /* The card he armed a reply on went (a click, a later question, another device): the pill goes with it. */
  _replyCardsUp(ids) {
    const armed = ((this._s || {}).replyTo || {}).question;
    if (armed && !ids.includes(armed)) this._replySet(null);
  },

  _replyKey() { return 'wb-agent-replyto:' + this._s.key; },

  /* Armed stays armed over a reload, like the words he is typing under it (workbench/CLAUDE.md "A switched setting stays switched"). */
  _replySet(r) {
    const S = this._s;
    S.replyTo = r || null;
    try { if (r) localStorage.setItem(this._replyKey(), JSON.stringify(r)); else localStorage.removeItem(this._replyKey()); } catch (_) {}
    this._replyPaint();
  },

  _replyRestore() {
    let r = null;
    try { r = JSON.parse(localStorage.getItem(this._replyKey()) || 'null'); } catch (_) {}
    if (r && r.text) { this._s.replyTo = r; this._replyPaint(); }
  },

  _replyPaint() {
    const S = this._s, el = WB.el;
    if (S.replyPill) S.replyPill.remove();
    S.replyPill = null;
    const host = S.replyTo && S.box && S.box.parentElement, sc = S.scroll;
    if (!host) return;
    this._replyBackOff();                                   // one pill over the composer at a time
    const low = sc && sc.scrollHeight - sc.scrollTop - sc.clientHeight < 60;
    S.replyPill = el('div', {class: 'reply-armed', html: REPLY_ICON},
      el('span', {}, 'Reply to: ' + S.replyTo.text),
      el('button', {type: 'button', title: 'Not a reply after all', 'aria-label': 'Cancel the reply', onclick: () => this._replySet(null)}, '×'));
    host.insertBefore(S.replyPill, S.box);                  // in the dock's flow: the feed keeps room for it (lifecycle.js dockRO), so it covers no message
    if (low) requestAnimationFrame(() => requestAnimationFrame(() => { if (!S.dead && sc.isConnected && !S.held && !this._handOn()) sc.scrollTop = sc.scrollHeight; }));
  },

  /* The line over his message: the agent's words, a press goes to that message (`_replyJump`; off the page, the words open under the line). */
  _replyTo(his, ev) {
    [...(ev.reply_to || [])].reverse().forEach(r => {
      const stub = this._replyStub(r, ev, his, true);
      his.prepend(stub);
    });
  },
};
