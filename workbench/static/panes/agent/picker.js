/* The chat picker (The owner passed "P2 Peek" on 05-11: the chat itself beside the list, with a reply box). The clock and Ctrl Shift K open it.
   It holds what the old Resume panel held, so nothing he uses gets lost: new, fork and end for this chat; every other live chat;
   the search through old transcripts; star, fork and delete on a past chat; the automated runs, hidden until asked.
   The server's rows carry no project: the picker never says the word (The owner's D1). */
const PK_ICON = {
  chat: '<path d="M2.5 3.5h11v7.5H7l-3 2.5V11H2.5z"/>',
  fork: '<circle cx="4.5" cy="3.5" r="1.5"/><circle cx="11.5" cy="3.5" r="1.5"/><circle cx="8" cy="12.5" r="1.5"/><path d="M4.5 5v1.5c0 1.5 1 2.2 3.5 2.5v2M11.5 5v1.5c0 1.5-1 2.2-3.5 2.5"/>',
  star: '<path d="m8 2 1.8 3.9 4.2.5-3.1 2.9.8 4.2L8 11.4l-3.7 2.1.8-4.2L2 6.4l4.2-.5z"/>',
  del: '<path d="m4 4 8 8M12 4l-8 8"/>',
  find: '<circle cx="7" cy="7" r="4.5"/><path d="m10.5 10.5 3.5 3.5"/>',
  open: '<path d="M6 3H3v10h10v-3M9 3h4v4M13 3 7.5 8.5"/>',
};
const pkIcon = (k, fill) => `<svg viewBox="0 0 16 16" width="14" height="14" fill="${fill ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${PK_ICON[k]}</svg>`;
const PK_RUNNING = 7, PK_RECENT = 30, PK_SEARCH_MS = 300, PK_TREE_MS = 6000, PK_PEEK_MS = 4000;
/* Past this width the list and the chat do not both fit: the list alone, as on the phone. */
const PK_TWO_MIN = 700;
const pkPad = n => String(n).padStart(2, '0');
function pkAgo(t) {
  const s = Date.now() / 1000 - (t || 0), d = new Date((t || 0) * 1000);
  if (!t) return '';
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + 'm';
  if (s < 86400) return Math.round(s / 3600) + 'h';
  if (s < 7 * 86400) return Math.round(s / 86400) + 'd';
  return pkPad(d.getDate()) + '-' + pkPad(d.getMonth() + 1);
}
const PK_DONE = new Set(['ended', 'stopped', 'process']);
/* Every live chat and worker in the Agents page's tree, this chat left out, chats you talk to before their workers. */
function pkLiveRows(roots, self) {
  const out = [], seen = new Set(), S_ = window.WBswarm || {}, WORD = S_.WORD || {}, isGuest = !!(window.WB && WB.guest);
  const walk = (n, depth) => {
    const done = isGuest ? (n.state === 'ended' || n.state === 'process') : (PK_DONE.has(n.state) || n.live === false);
    const skip = n.kind === 'process' || n.kind === 'family' || !n.key || done;
    if (!skip && !seen.has(n.key) && n.key !== self.key && (!self.sid || n.sid !== self.sid)) {
      seen.add(n.key);
      out.push({id: n.key, key: n.owner || n.key, sid: n.sid || '', title: String(n.name || 'untitled').replace(/^worker:\s*/, ''), first: n.step || '',
        at: n.step_at || n.touched || 0, st: n.state, word: n.word || WORD[n.state] || n.state || '', project: n.project, url: n.url, node: n, depth, group: 0, top: n.kind !== 'worker', home: !!n.home});
    }
    (n.kids || []).forEach(k => walk(k, depth + 1));
  };
  (roots || []).forEach(r => walk(r, 0));
  /* Home first (panes/homepane.py: the one chat he talks to as his assistant), then his other chats, then workers, newest first */
  return out.sort((a, b) => (b.home - a.home) || (b.top - a.top) || (b.at - a.at));
}
function pkPastRow(p) {
  const title = p.title || p.first || 'untitled', first = p.snippet || p.first || '';
  /* a chat with no title of its own is titled by its first line: no need to say it twice */
  return {id: p.id, title, first: first.replace(/[?.…\s]+$/, '') === title.replace(/[?.…\s]+$/, '') ? '' : first, at: p.last_typed || p.mtime || 0, st: null, word: pkAgo(p.last_typed || p.mtime),
    group: p.starred ? 1 : 2, starred: !!p.starred, auto: !!p.auto, provider: p.provider || 'anthropic', past: true, snippet: p.snippet || ''};
}
function pkMark(text, words) {
  const s = String(text || ''), lo = s.toLowerCase(), hits = [];
  words.forEach(w => { let i = w ? lo.indexOf(w) : -1; while (i >= 0) { hits.push([i, i + w.length]); i = lo.indexOf(w, i + w.length); } });
  if (!hits.length) return [s];
  hits.sort((a, b) => a[0] - b[0]);
  const out = []; let at = 0;
  hits.forEach(([a, b]) => { if (a < at) return; out.push(s.slice(at, a), WB.el('mark', {}, s.slice(a, b))); at = b; });
  out.push(s.slice(at));
  return out;
}

const agentPicker = {
  /* Fetched on the way to the clock too, so the card opens already full. */
  _pkFetch(force) {
    const S = this._s, now = Date.now();
    if (!force && S.pkAt && now - S.pkAt < PK_TREE_MS) return S.pkLoading || Promise.resolve();
    S.pkAt = now;
    const seq = S.pkSeq = (S.pkSeq || 0) + 1;
    const auto = S.histAuto ? 1 : 0;
    const tree = WB.get('/api/swarm/tree').then(t => { if (!S.dead && S.pkSeq === seq && t && t.roots) S.pkTree = t.roots; }).catch(() => {});
    const past = WB.guest ? Promise.resolve().then(() => { if (!S.dead && S.pkSeq === seq) { S.pkPast = []; S.pkHidden = 0; } })
      : WB.get('/api/agent/chats', {key: S.key, auto}).then(d => { if (!S.dead && S.pkSeq === seq && d && !d.error) { S.pkPast = d.past || []; S.pkHidden = d.past_hidden || 0; } }).catch(() => {});
    return S.pkLoading = Promise.all([tree, past]).then(() => { if (S.pkSeq === seq) S.pkLoading = null; });
  },

  _pickerKeys() {
    const S = this._s;
    const onKey = e => {
      if (S.dead) { window.removeEventListener('keydown', onKey, true); return; }
      if (!(e.ctrlKey || e.metaKey) || e.altKey || String(e.key).toLowerCase() !== 'k') return;
      const me = S.wrap;
      if (!me || !me.offsetParent) return;
      /* Ctrl K stays the bar's search on every page. Pressed with this open, it closes this and goes on to the search */
      if (!e.shiftKey) { if (S.pkClose) S.pkClose(); return; }     // only its own: with two panes, the other's opened one again
      /* several agent cells: the one holding the keys, else the first on the page */
      const a = document.activeElement, there = a && a.closest && a.closest('.agentpane');
      if (there ? !me.contains(a) : [...document.querySelectorAll('.agentpane')].find(p => p.offsetParent) !== me) return;
      e.preventDefault(); e.stopImmediatePropagation();
      this._picker();
    };
    window.addEventListener('keydown', onKey, true);
  },

  _picker() {
    const S = this._s, el = WB.el, pane = this;
    if (S.pkClose) { S.pkClose(); return; }
    document.querySelectorAll('.pk-veil').forEach(v => v.pkClose && v.pkClose());
    const phone = document.documentElement.classList.contains('phone-shell');
    const two = !phone && window.innerWidth >= PK_TWO_MIN;
    const snap = S.snap || S.last || {};
    const self = {key: S.key, sid: snap.session_id || ''};
    let selId = null, sel = null, flat = [], hits = null, seq = 0, timer = 0, moreRun = false, moreRecent = false, peekSeq = 0, peekFor = '', closed = false, shownFor = '';
    const peeks = new Map();

    const input = el('input', {type: 'search', placeholder: 'Find a chat', 'aria-label': 'Find a chat', 'data-hist-search': '', spellcheck: 'false', autocomplete: 'off'});
    const count = el('span', {class: 'n'});
    /* tabindex: a scroller is a tab stop of its own; Tab goes from the search straight to the reply */
    const list = el('div', {class: 'pk-list', role: 'listbox', tabindex: -1});
    const prev = two ? el('div', {class: 'pk-prev'}) : null;
    const reply = two ? el('input', {placeholder: 'Reply without opening it', 'aria-label': 'Reply', 'data-pk-reply': '', spellcheck: 'true', autocomplete: 'off'}) : null;
    const said = two ? el('div', {class: 'pv-said', role: 'status'}) : null;
    const replyBox = two ? el('div', {class: 'pv-r'}, reply, said) : null;

    const openLive = (r, ev) => {
      close();
      if (window.WBswarm) window.WBswarm.View.prototype._openAgent.call({WB}, r.key, r.project || WB.project, r.url, ev);
    };
    const act = (r, ev) => {
      if (!r) return;
      if (!r.past) return openLive(r, ev);
      close();
      this._resume(r.id, false, r.provider);
    };
    const gone = new Set();          // deleted while the search's hits still name it
    const redraw = d => { if (!closed && !S.dead && d && !d.error) { S.pkPast = d.past || []; S.pkHidden = d.past_hidden || 0; paint(); } };
    const auto = () => (S.histAuto ? 1 : 0);
    const star = r => el('button', {class: 'pk-a' + (r.starred ? ' on' : ''), type: 'button', tabindex: -1, title: r.starred ? 'Unstar' : 'Star: keeps it at the top', 'aria-label': r.starred ? 'Unstar' : 'Star',
      html: pkIcon('star', r.starred), onclick: async e => { e.stopPropagation(); redraw(await this._post('/api/agent/star', {id: r.id, on: !r.starred, auto: auto()})); }});
    const fork = r => el('button', {class: 'pk-a', type: 'button', tabindex: -1, title: 'Fork: a new chat from this one, this one left as it is', 'aria-label': 'Fork', html: pkIcon('fork'),
      onclick: e => { e.stopPropagation(); close(); this._resume(r.id, true, r.provider); }});
    const del = r => {
      const b = el('button', {class: 'pk-a', type: 'button', tabindex: -1, title: 'Delete this chat', 'aria-label': 'Delete', html: pkIcon('del'), onclick: async e => {
        e.stopPropagation();
        if (!b.classList.contains('armed')) {
          b.classList.add('armed'); b.textContent = 'delete?';
          setTimeout(() => { if (b.isConnected) { b.classList.remove('armed'); b.innerHTML = pkIcon('del'); } }, 2500);
          return;
        }
        if (b.disabled) return;
        b.disabled = true;
        gone.add(r.id);
        redraw(await this._post('/api/agent/forget', {id: r.id, auto: auto()}));
        if (b.isConnected) { gone.delete(r.id); b.disabled = false; }
      }});
      return b;
    };
    const glyph = r => {
      const g = r.st && window.WBswarm && WBswarm.glyph ? WBswarm.glyph(r.node ? WBswarm.markOf(r.node, r.st) : r.st) : null;
      return g ? el('span', {class: 'pk-g'}, g) : el('span', {class: 'pk-g', html: pkIcon('chat')});
    };
    const rowOf = (r, words) => {
      const me = flat.length;
      flat.push(r);
      return el('div', {class: 'pk-row' + (r.past ? ' agent-histrow' : ''), role: 'option', tabindex: -1, 'aria-selected': 'false', 'data-i': me, 'data-id': r.id,
        ...(r.auto ? {'data-auto': ''} : {}),
        onclick: e => act(r, e),
        onmousemove: () => { if (selId !== r.id && !(reply && (document.activeElement === reply || reply.value))) { select(r); } }},
      glyph(r),
      el('span', {class: 'tt'}, el('span', {class: 't1 agent-histtitle'}, r.home ? el('span', {class: 'pk-home', title: 'Home: your personal assistant pane'}, 'Home') : null, ...pkMark(r.title, words)),
        r.first ? el('span', {class: 't2', ...(r.snippet ? {'data-hist-snippet': ''} : {})}, ...pkMark(r.snippet || r.first, words)) : null),
      el('span', {class: 'wd', 'data-st': r.st || ''}, r.word || ''),
      r.past ? el('span', {class: 'ra'}, fork(r), star(r), del(r)) : null);
    };
    const sec = (name, n) => el('div', {class: 'pk-sec'}, el('b', {}, name), n == null ? '' : ' ' + n);
    const rows = () => {
      const live = pkLiveRows(S.pkTree, self), liveSids = new Set(live.map(r => r.sid).filter(Boolean));
      if (self.sid) liveSids.add(self.sid);
      return {live, past: (S.pkPast || []).map(pkPastRow).filter(r => !liveSids.has(r.id))};
    };
    /* The refresh every few seconds: only when a row really changed, and never under a press or an armed delete: a row swapped between
       the press and the release loses the click. */
    let pressing = false, drawn = '';
    const refresh = () => {
      if (closed || pressing || list.querySelector('.armed')) return;
      const {live, past} = rows();
      if (JSON.stringify([live, past].flat().map(r => [r.id, r.title, r.first, r.word, r.st, r.starred])) !== drawn) paint();
    };
    function paint() {
      if (closed) return;
      const raw = input.value.trim().toLowerCase(), words = raw.split(/\s+/).filter(Boolean);
      const hit = r => words.every(w => (r.title + ' ' + r.first).toLowerCase().includes(w));
      const {live, past} = rows();
      drawn = JSON.stringify([live, past].flat().map(r => [r.id, r.title, r.first, r.word, r.st, r.starred]));
      const running = words.length ? live.filter(hit) : live;
      let older = words.length ? past.filter(hit) : past;
      if (words.length && hits) {
        /* the transcript search answers best first: its order wins, and what only it knows joins the list */
        const known = new Map(older.map(r => [r.id, r]));
        const fromServer = hits.filter(h => !gone.has(h.id)).map(h => Object.assign(known.get(h.id) || {}, pkPastRow(h)));
        const got = new Set(fromServer.map(r => r.id));
        older = fromServer.concat(older.filter(r => !got.has(r.id)));
      }
      const starred = older.filter(r => r.group === 1), recent = older.filter(r => r.group === 2);
      const list_ = [], before = list.scrollTop;
      flat = [];
      if (running.length) {
        list_.push(sec('Running', running.length));
        (words.length || moreRun ? running : running.slice(0, PK_RUNNING)).forEach(r => list_.push(rowOf(r, words)));
        if (!words.length && !moreRun && running.length > PK_RUNNING) list_.push(el('button', {class: 'pk-more', type: 'button', tabindex: -1, onclick: () => { moreRun = true; paint(); }}, (running.length - PK_RUNNING) + ' more running'));
      }
      if (starred.length) { list_.push(sec('Starred', starred.length)); starred.forEach(r => list_.push(rowOf(r, words))); }
      if (recent.length) {
        list_.push(sec('Recent', recent.length));
        (moreRecent ? recent : recent.slice(0, words.length ? 60 : PK_RECENT)).forEach(r => list_.push(rowOf(r, words)));
        const cap = words.length ? 60 : PK_RECENT;
        if (!moreRecent && recent.length > cap) list_.push(el('button', {class: 'pk-more', type: 'button', tabindex: -1, onclick: () => { moreRecent = true; paint(); }}, (recent.length - cap) + ' more'));
      }
      if (!flat.length) {
        const waiting = words.length ? hits === null : !S.pkTree && !S.pkPast;
        list_.push(waiting ? el('div', {class: 'pk-empty'}, el('span', {class: 'spin', role: 'status', 'aria-label': 'Looking'})) : el('div', {class: 'pk-empty', 'data-hist-none': ''}, words.length ? 'No chat has those words.' : 'No chats yet.'));
      }
      const hidden = S.pkHidden || 0;
      if (S.histAuto || hidden) list_.push(el('div', {class: 'pk-auto', 'data-auto-toggle': ''}, el('span', {}, S.histAuto ? 'Automated runs shown' : hidden + ' automated hidden'),
        el('button', {class: 'pk-link', type: 'button', tabindex: -1, onclick: () => { S.histAuto = !S.histAuto; moreRecent = S.histAuto; pane._pkFetch(true).then(paint); }}, S.histAuto ? 'Hide' : 'Show')));
      list.replaceChildren(...list_);
      list.scrollTop = before;
      const total = live.length + past.length;
      count.textContent = words.length ? flat.length + ' of ' + total : String(total);
      const still = flat.find(r => r.id === selId);
      if (still) select(still, true);
      /* the chat being answered stays the one selected, whatever the list does around it */
      else if (!(reply && reply.value)) select(flat[0] || null, true);
      else hl(true);
    }
    const hl = quiet => {
      let on;
      list.querySelectorAll('[data-i]').forEach(b => { const yes = b.dataset.id === selId; b.setAttribute('aria-selected', String(yes)); if (yes) on = b; });
      if (on && !quiet) on.scrollIntoView({block: 'nearest', inline: 'nearest'});
    };
    function select(r, quiet) {
      const changed = !r || r.id !== selId;
      selId = r ? r.id : null; sel = r;
      hl(quiet);
      if (prev && (changed || !prev.childElementCount || shownFor !== (r ? r.id : ''))) preview(r); else if (prev && r) head(r);
    }
    /* ---- the right side ---- */
    const headBox = two ? el('div', {class: 'pv-hd'}) : null, chat = two ? el('div', {class: 'pv-chat', tabindex: -1}) : null, kidsBox = two ? el('div', {class: 'pv-k'}) : null;
    function head(r) {
      const n = r.node, dur = n && n.wall_s && window.WBswarm && WBswarm.dur ? WBswarm.dur(n.wall_s) : '';
      const prov = r.past ? ({openai: 'Codex', google: 'Gemini', local: 'Local'})[r.provider] || 'Claude' : '';
      headBox.replaceChildren(el('div', {class: 'pv-h'}, glyph(r), el('b', {title: r.title}, r.title),
        el('button', {class: 'pk-a', type: 'button', tabindex: -1, title: 'Open it', 'aria-label': 'Open it', html: pkIcon('open'), onclick: e => act(r, e)})),
      el('div', {class: 'pv-m'}, [r.past ? r.word + ' ago' : r.word, prov, n && n.model, dur].filter(Boolean).join(' · ')));
      const kids = n && n.kids ? n.kids.filter(k => k.key && k.kind !== 'process' && k.kind !== 'family' && !PK_DONE.has(k.state)) : [];
      kidsBox.hidden = !kids.length;
      if (kids.length) kidsBox.replaceChildren(...kids.slice(0, 5).map(k => el('button', {class: 'r', type: 'button', tabindex: -1, title: 'Open it',
        onclick: e => openLive({key: k.owner || k.key, project: k.project, url: k.url}, e)},
      el('span', {class: 'pk-g'}, window.WBswarm && WBswarm.glyph ? WBswarm.glyph(WBswarm.markOf(k)) : ''), el('span', {class: 'nm'}, String(k.name || '').replace(/^worker:\s*/, '')),
      el('span', {class: 'st'}, k.holding ? k.word : (window.WBswarm && WBswarm.WORD && WBswarm.WORD[k.state]) || k.state))),
      ...(kids.length > 5 ? [el('div', {class: 'more'}, (kids.length - 5) + ' more')] : []));
    }
    const drawChat = (r, got) => {
      const stick = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 24 || peekFor !== r.id;
      peekFor = r.id;
      const msgs = (got && got.msgs) || [];
      if (got && got.ghost) chat.replaceChildren(el('div', {class: 'pv-e'}, 'A ghost chat shows no words here.'));
      else if (!msgs.length) chat.replaceChildren(r.first ? el('div', {class: 'pv-t'}, r.first) : el('div', {class: 'pv-e'}, got ? 'Nothing said yet.' : ''));
      else chat.replaceChildren(...msgs.map(m => el('div', {class: 'pv-msg', 'data-who': m.who}, el('b', {}, m.who === 'you' ? 'You' : m.who === 'them' ? 'Another agent' : 'Agent'), el('span', {}, m.text))));
      if (stick) chat.scrollTop = chat.scrollHeight;
    };
    const fetchPeek = r => {
      const mine = ++peekSeq, args = r.past ? {sid: r.id} : {key: r.key, ...(r.sid ? {sid: r.sid} : {})};
      WB.get('/api/agent/peek', args).then(got => {
        if (closed || mine !== peekSeq || !sel || sel.id !== r.id) return;
        peeks.set(r.id, got); drawChat(r, got);
      }).catch(() => {});
    };
    let peekTimer = 0;
    function preview(r) {
      shownFor = r ? r.id : '';
      clearTimeout(peekTimer);
      if (!r) { prev.replaceChildren(el('div', {class: 'pv-e'}, 'Nothing selected')); return; }
      if (prev.firstChild !== headBox) prev.replaceChildren(headBox, chat, kidsBox, replyBox);
      head(r);
      reply.placeholder = r.past ? 'Reply: starts it again beside this one' : 'Reply without opening it';
      drawChat(r, peeks.get(r.id));
      /* arrowing through the list must not fire a request per row */
      peekTimer = setTimeout(() => fetchPeek(r), peeks.has(r.id) ? 0 : 90);
    }
    const sendReply = async () => {
      const text = reply.value.trim(), r = sel;
      if (!text || !r || reply.disabled) return;
      reply.disabled = true; said.textContent = 'Sending'; said.dataset.bad = '';
      let key = r.key, bad = '';
      if (r.past) {
        /* a past chat has no pane to answer in: it comes back on one of its own and this pane stays on what it was on */
        key = 'wb-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
        const o = await this._post('/api/agent/resume', {key, session_id: r.id, provider: r.provider});
        if (!o || o.error) bad = (o && o.error) || 'It did not start.';
        else if (o.open_in) key = o.open_in;
      }
      const d = bad ? null : await this._post('/api/agent/send', {key, prompt: text, images: []});
      if (!bad && (!d || d.error)) bad = (d && d.error) || 'It did not go through.';
      if (closed) return;
      reply.disabled = false;
      if (bad) { said.textContent = bad; said.dataset.bad = '1'; reply.focus(); return; }
      reply.value = '';
      said.textContent = 'Sent to ' + r.title;
      chat.append(el('div', {class: 'pv-msg', 'data-who': 'you'}, el('b', {}, 'You'), el('span', {}, text)));
      chat.scrollTop = chat.scrollHeight;
      reply.focus();
      peeks.delete(r.id);
      this._pkFetch(true).then(paint);
    };
    if (two) {
      reply.addEventListener('keydown', e => {
        if (e.isComposing) return;
        if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); sendReply(); }
      });
      reply.addEventListener('input', () => { said.textContent = ''; });
    }
    /* ---- this chat: new, fork, end ---- */
    const foot = el('div', {class: 'pk-keys'},
      phone ? null : el('span', {}, el('kbd', {}, '↑↓'), ' move'), phone ? null : el('span', {}, el('kbd', {}, 'Enter'), ' open'),
      two ? el('span', {}, el('kbd', {}, 'Tab'), ' reply') : null,
      el('span', {class: 'grow'}),
      el('span', {class: 'pk-sid', title: 'This chat'}, String(self.sid).slice(0, 8)),
      el('button', {class: 'pk-link', type: 'button', tabindex: -1, 'data-pk': 'new', onclick: () => { close(); this._new(); }}, 'New'),
      el('button', {class: 'pk-link', type: 'button', tabindex: -1, 'data-pk': 'fork', title: 'Branch this chat; the original keeps its history', onclick: () => { close(); this._resume(self.sid, true, snap.provider); }}, 'Fork'),
      el('button', {class: 'pk-link pk-end', type: 'button', tabindex: -1, 'data-pk': 'end', onclick: () => { close(); this._close(); }}, 'End'));
    const card = el('div', {class: 'pk' + (two ? ' pk-two-up' : ''), role: 'dialog', 'aria-label': 'Chats'},
      el('div', {class: 'pk-in'}, el('span', {class: 'pk-g', html: pkIcon('find')}), input, count,
        phone ? el('button', {class: 'pk-a', type: 'button', 'aria-label': 'Close', html: pkIcon('del'), onclick: () => close()}) : null),
      two ? el('div', {class: 'pk-two'}, list, prev) : list, foot);
    const veil = el('div', {class: 'pk-veil', onpointerdown: e => { if (e.target === veil) close(); }}, card);
    const place = () => {
      if (phone || !S.wrap) return;
      const h = S.wrap.querySelector('.agent-head'), r = h ? h.getBoundingClientRect() : {left: 8, bottom: 44};
      const w = Math.min(980, window.innerWidth - 16);
      const top = Math.max(8, Math.min(Math.round(r.bottom + 4), Math.max(8, window.innerHeight - 232)));
      card.style.width = w + 'px';
      card.style.left = Math.max(8, Math.min(Math.round(r.left), window.innerWidth - w - 8)) + 'px';
      card.style.top = top + 'px';
      card.style.height = Math.max(220, Math.min(560, window.innerHeight - top - 12)) + 'px';
    };
    card.addEventListener('pointerdown', () => { pressing = true; });
    const released = () => { pressing = false; };
    window.addEventListener('pointerup', released, true);
    window.addEventListener('pointercancel', released, true);
    const onKey = e => {
      if (closed) return;
      if (e.key === 'Escape') { e.preventDefault(); e.stopImmediatePropagation(); close(); return; }
      if (e.target === reply) return;
      /* a click on the list took the keys: typing still searches */
      if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey && e.target !== input) input.focus();
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault(); e.stopPropagation();
        const at = flat.findIndex(r => r.id === selId), to = at < 0 ? 0 : Math.max(0, Math.min(flat.length - 1, at + (e.key === 'ArrowDown' ? 1 : -1)));
        if (flat[to]) select(flat[to]);
      } else if (e.key === 'Enter' && e.target === input && !e.isComposing) { e.preventDefault(); e.stopPropagation(); act(sel, e); }
    };
    const stopTick = setInterval(() => {
      if (closed) return;
      if (S.dead || !S.wrap || !S.wrap.isConnected) { close(); return; }
      this._pkFetch().then(refresh);
      if (sel && !sel.past && prev) fetchPeek(sel);
    }, Math.min(PK_TREE_MS, PK_PEEK_MS));
    input.addEventListener('input', () => {
      clearTimeout(timer);
      const q = input.value.trim(), mine = ++seq;
      hits = q ? null : [];
      moreRecent = false;
      selId = null;
      paint(); list.scrollTop = 0;
      if (!q) return;
      timer = setTimeout(() => {
        WB.get('/api/agent/find', {key: S.key, viewer: S.viewer, q, auto: auto()}).then(r => {
          if (closed || mine !== seq) return;
          hits = (r && r.hits) || [];
          selId = null;
          paint();
        }).catch(() => { if (!closed && mine === seq) { hits = []; paint(); } });
      }, PK_SEARCH_MS);
    });
    function close() {
      if (closed) return;
      closed = true;
      clearTimeout(timer); clearTimeout(peekTimer); clearInterval(stopTick);
      window.removeEventListener('keydown', onKey, true);
      window.removeEventListener('resize', place);
      window.removeEventListener('pointerup', released, true);
      window.removeEventListener('pointercancel', released, true);
      veil.remove();
      S.pkClose = null;
      if (S.pkLeave) { const leave = S.pkLeave; S.pkLeave = null; leave(); }
      if (!phone) try { S.ta.focus({preventScroll: true}); } catch (_) {}
    }
    veil.pkClose = close;
    S.pkClose = close;
    window.addEventListener('keydown', onKey, true);
    window.addEventListener('resize', place);
    /* the phone's Back closes it, as it closes every sheet */
    if (phone) try {
      history.pushState({...(history.state || {}), phonePanel: 1}, '', location.href);
      const popped = () => { S.pkLeave = null; close(); };
      window.addEventListener('popstate', popped, {once: true});
      S.pkLeave = () => { window.removeEventListener('popstate', popped); if (history.state && history.state.phonePanel) history.back(); };
    } catch (_) {}
    document.body.append(veil);
    place();
    paint();
    /* the phone keeps its keyboard down until asked */
    if (!phone) input.focus({preventScroll: true});
    this._pkFetch(true).then(refresh);
  },
};
