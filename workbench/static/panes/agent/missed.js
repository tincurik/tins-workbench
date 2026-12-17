/* The missed pill (The owner's Pass on the sketch, 08-11, analysis/unreacted-strip; todo mw3j9udac2f: "an indicator on the chatbox along with ctx decode
   speed etc that says the number of missed things and when clicked it expands and briefly shows what was missed and then i can react from there or
   click it and it brings me to its location in the chat").

   The count is the server's (panes/_agent/missed.py, `d.missed` of every snapshot), so a reload and the phone show what the desktop does. Nothing
   shows at zero. One pill in the foot beside ctx; the phone's composer has no foot, so a twin floats above it. A press opens the list: how long each
   has waited and its first line; a line goes to its message (paging older ones in when it is far back) and a tick clears one by hand. The list is a
   menu, so it closes on a jump, a press elsewhere and Escape, and is not kept over a reload. */
const MISSED_TICK = '<svg viewBox="0 0 18 18" aria-hidden="true"><path d="M3.8 9.4 7.4 13l6.8-7.8" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const agentMissed = {
  /* The pill, its phone twin and the list, made once at mount (lifecycle.js). The pill goes in the foot, the twin and the list in the dock. */
  _missedBuild() {
    const S = this._s, el = WB.el;
    const mk = cls => el('button', {type: 'button', class: 'agent-missed ' + cls, hidden: true, 'aria-haspopup': 'true', 'aria-expanded': 'false',
      onclick: e => { e.stopPropagation(); this._missedToggle(); }});
    S.missedBtn = mk('agent-missed-foot');
    S.missedTwin = mk('agent-missed-twin');
    S.missedPop = el('div', {class: 'agent-missed-pop', hidden: true, role: 'dialog', 'aria-label': 'Messages you have not reacted to'});
    S.missedPop.addEventListener('click', e => e.stopPropagation());
    S.missedOff = e => { if (S.missedOpen && !e.target.closest('.agent-missed,.agent-missed-pop')) this._missedClose(); };
    S.missedKey = e => { if (e.key === 'Escape' && S.missedOpen) this._missedClose(); };
    document.addEventListener('click', S.missedOff);
    document.addEventListener('keydown', S.missedKey);
    return S;
  },

  _missedGone() {
    const S = this._s;
    if (S.missedOff) document.removeEventListener('click', S.missedOff);
    if (S.missedKey) document.removeEventListener('keydown', S.missedKey);
  },

  _missedAge(t) {
    const m = typeof t === 'number' ? Math.max(0, (Date.now() / 1000 - t) / 60) : null;
    return m == null ? '' : m < 1 ? 'now' : this._replySpan(m);
  },

  /* A snapshot arrived: the count, and the list when it is open. */
  _paintMissed(d) {
    const S = this._s;
    if (!S || S.dead || !S.missedBtn) return;
    const list = Array.isArray(d && d.missed) ? d.missed : [];
    const sig = list.map(m => m.id).join(',');
    const changed = sig !== S.missedSig;
    S.missedSig = sig; S.missed = list;
    const n = list.length;
    for (const b of [S.missedBtn, S.missedTwin]) {
      b.hidden = !n;
      b.textContent = n + ' missed';
      b.title = n + (n === 1 ? ' message' : ' messages') + " waiting on you that you have not reacted to. Click to see them.";
      b.setAttribute('aria-expanded', String(!!S.missedOpen && !!n));
    }
    if (!n) { this._missedClose(); return; }
    if (S.missedOpen && changed && !S.missedLeaving) this._missedList();
  },

  _missedToggle() {
    const S = this._s;
    if (S.missedOpen) { this._missedClose(); return; }
    if (!(S.missed || []).length) return;
    S.missedOpen = true;
    for (const b of [S.missedBtn, S.missedTwin]) b.setAttribute('aria-expanded', 'true');
    this._missedList();
    S.missedPop.hidden = false;
  },

  _missedClose() {
    const S = this._s;
    if (!S) return;
    S.missedOpen = false;
    if (S.missedPop) S.missedPop.hidden = true;
    for (const b of [S.missedBtn, S.missedTwin]) if (b) b.setAttribute('aria-expanded', 'false');
  },

  _missedList() {
    const S = this._s, el = WB.el, pop = S.missedPop, keep = pop.scrollTop;
    pop.textContent = '';
    pop.append(el('div', {class: 'am-head'}, "You haven't reacted to these"));
    for (const m of S.missed || []) {
      pop.append(el('div', {class: 'am-row', 'data-id': m.id},
        el('button', {type: 'button', class: 'am-go', title: 'Go to this message', onclick: () => this._missedGo(m.id)},
          el('i', {}, this._missedAge(m.t)), el('span', {}, m.text || '(no words)')),
        el('button', {type: 'button', class: 'am-ok', 'aria-label': 'Reacted: clear this one', title: 'Reacted: clear this one', html: MISSED_TICK,
          onclick: () => this._missedTick(m.id)})));
    }
    pop.scrollTop = keep;
  },

  /* To the message, once lit. A far one is paged in from the transcript first (the same pages scrolling up reads). A message folded under a later one of its
     turn goes to the nearest row on screen after it. */
  async _missedGo(id) {
    const S = this._s;
    this._missedClose();
    let at = this._missedAt(id), tries = 0;
    if (!at) WB.toast('Finding that message…');
    while (!at && tries++ < 60 && this._olderCan() && !(S.older || {}).lost && (S.older || {}).more !== false) {
      const before = S.rows.length;
      await this._older(true);
      at = this._missedAt(id);
      if (!at && S.rows.length === before && !(S.older || {}).busy) break;
    }
    if (!at) { WB.toast('That message is no longer in this chat.'); return; }
    this._replyGo(at);
  },

  /* The node to land on: the message's row, or when its row is folded away, the next visible row. */
  _missedAt(id) {
    const S = this._s, hit = this._replyFind(id);
    if (!hit) return null;
    if (hit.getClientRects().length) return hit;
    let n = hit.nextElementSibling;
    while (n && !n.getClientRects().length) n = n.nextElementSibling;
    return n || hit.previousElementSibling;
  },

  async _missedTick(id) {
    const S = this._s, row = S.missedPop.querySelector('.am-row[data-id="' + id + '"]');
    S.missedLeaving = true;
    if (row) row.classList.add('leave');
    setTimeout(() => {
      S.missedLeaving = false;
      S.missed = (S.missed || []).filter(m => m.id !== id);
      this._paintMissed({missed: S.missed});
      if (S.missedOpen && S.missed.length) this._missedList();      // a snapshot that came meanwhile moved the signature on: the row that left is not drawn again
    }, 210);
    const r = await this._post('/api/agent/missed/clear', {id});
    if (r && r.error) WB.toast('Could not clear it: ' + r.error);
  },
};
