const agentTools = {
  /* Focus mode hides tool rows completely and restores them when turned off. */
  _runsSoon() {
    const S = this._s;
    if (!S || S.dead || S.runsT) return;
    S.runsT = requestAnimationFrame(() => { S.runsT = 0; this._syncRuns(); });
  },

  _syncRuns() {
    const S = this._s;
    if (!S || S.dead || !S.feed) return;
    if (!S.showTools) {
      [].forEach.call(S.feed.querySelectorAll('.toolrow'), n => n.classList.add('tr-hide'));
      return;
    }
    [].forEach.call(S.feed.querySelectorAll('.tr-hide'), n => n.classList.remove('tr-hide'));
  },

  _toolRow(ev) {
    const el = WB.el, S = this._s;
    const r = this._row({name: ev.name, summary: ev.summary, tool: true, mem: ev.id ? 't:' + ev.id : null,
      dot: 'var(--dim)',
      sub: ev.diff ? this._diffSub(ev.diff) : null});
    r.dot.classList.add('cc-wait');            // blinks until the result lands
    // the chip over a collapsed run reads these: which tool is in flight, and
    // how many of the run's calls came back an error
    r.outer.dataset.tool = ev.name || 'tool';
    r.outer.classList.add('tr-run');
    if (ev.agent)
      r.line.append(el('span', {class: 'mono', style: {color: 'var(--a)',
        fontSize: '10px', marginLeft: '7px'}}, ev.agent));
    if (ev.diff) r.detail.append(this._diffBox(ev.diff));
    r.detail.append(this._inset('IN', ev.input || '{}'));

    // A subagent's output lands here, indented under its own Task call.
    const kids = el('div', {class: 'col', style: {display: 'none', gap: '2px',
      marginTop: '3px', paddingLeft: '9px',
      borderLeft: '1px solid var(--line)'}});
    r.body.append(kids);
    if (ev.id) S.tools.set(ev.id, {row: r.outer, detail: r.detail, dot: r.dot,
                                   kids, mark: r.dot});
    return r.outer;
  },

  _diffSub(d) {
    const n = (v, w) => v + ' ' + w + (v === 1 ? '' : 's');
    if (d.created) return 'New file, ' + n(d.add, 'line');
    const bits = [];
    if (d.add) bits.push('Added ' + n(d.add, 'line'));
    if (d.del) bits.push((bits.length ? 'removed ' : 'Removed ') + n(d.del, 'line'));
    return bits.join(', ') || 'No change';
  },

  _toolResult(ev, host) {
    const S = this._s, t = S.tools.get(ev.id);
    if (t) {
      for (const diff of ev.diffs || []) t.detail.append(this._diffBox(diff));
      t.detail.append(this._inset('OUT', ev.text || '(no output)',
                                  ev.is_error ? 'err' : ''));
      t.dot.classList.remove('cc-wait');
      t.dot.style.background = ev.is_error ? '#c74e39' : '#74c991';   // CC outcome dots
      if (ev.is_error) t.detail.hidden = false;
      t.row.classList.remove('tr-run');
      if (ev.is_error) t.row.classList.add('tr-err');
      if (!this._s.showTools) this._runsSoon();      // the chip's counts moved
    } else {
      const orphan = WB.el('div', {class: 'toolrow'});
      for (const diff of ev.diffs || []) orphan.append(this._diffBox(diff));
      orphan.append(this._inset('OUT', ev.text || '(no output)',
                                ev.is_error ? 'err' : ''));
      host.append(orphan);
      if (!S.showTools) this._runsSoon();
    }
  },

  /* A real diff: line-number gutter, removed on a muted --loss wash, added on
     a muted --gain wash. Low alpha, so a big edit does not become a colour
     field — and never a third hue. */
  _diffBox(diff) {
    const el = WB.el;
    const num = v => el('span', {style: {flex: '0 0 26px', textAlign: 'right',
      color: 'var(--faint)', opacity: .75, userSelect: 'none',
      paddingRight: '7px'}}, v == null ? '' : String(v));
    const line = l => {
      const add = l.op === '+', del = l.op === '-', hunk = l.op === '@';
      return el('div', {style: {display: 'flex', whiteSpace: 'pre',
        background: add ? 'color-mix(in oklab,var(--gain) 11%,transparent)'
                  : del ? 'color-mix(in oklab,var(--loss) 11%,transparent)'
                  : 'transparent',
        color: hunk ? 'var(--faint)'
             : add ? 'var(--gain)' : del ? 'var(--loss)' : 'var(--dim)'}},
        num(hunk ? '' : l.o), num(hunk ? '' : l.n),
        el('span', {style: {flex: '0 0 10px', opacity: .8}},
          add ? '+' : del ? '−' : ''),
        el('span', {style: {minWidth: 0}}, l.text));
    };
    const head = el('div', {class: 'row', style: {gap: '6px', marginBottom: '3px',
      flexWrap: 'nowrap', minWidth: 0}},
      el('span', {class: 'mono', style: {fontSize: '10px', color: 'var(--faint)',
        minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis',
        whiteSpace: 'nowrap', direction: 'rtl', textAlign: 'left'},
        title: diff.path}, diff.rel || diff.path));
    return el('div', {style: {marginTop: '4px'}}, head,
      el('div', {class: 'scroll mono', style: {fontSize: '12px', lineHeight: 1.5,
        maxHeight: '300px', background: 'var(--sunk)', borderRadius: '6px',
        padding: '5px 0'}}, ...(diff.lines || []).map(line)));
  },

  /* The permission prompt. It is a question that blocks the agent, so unlike
     every other row it keeps a border — but an accent rail, not a shout. */
  _questionCard(ev) {
    const el = WB.el, fields = [];
    const form = el('form', {class: 'agent-question', style: {padding: '8px 10px',
      margin: '5px 0', borderLeft: '2px solid var(--b)', background: 'var(--sunk)'}});
    for (const q of ev.questions || []) {
      const group = el('fieldset', {style: {border: 0, padding: 0, margin: '0 0 8px', minWidth: 0}},
        el('legend', {style: {fontWeight: 600}}, q.question));
      const radios = [];
      for (const option of q.options || []) {
        const radio = el('input', {type: 'radio', name: ev.id + ':' + q.id, value: option.label});
        radios.push(radio);
        group.append(el('label', {class: 'agent-qopt', style: {display: 'block', marginTop: '5px'}}, radio,
          el('span', {class: 'agent-qopt-t'}, ' ' + option.label,
            option.description ? el('span', {class: 'faint'}, ' — ' + option.description) : null)));
      }
      const text = el('input', {type: q.isSecret ? 'password' : 'text',
        'aria-label': q.question + ' — your answer', placeholder: 'Your answer',
        style: {width: '100%', marginTop: '6px'},
        oninput: () => radios.forEach(r => { r.checked = false; })});
      radios.forEach(r => { r.onchange = () => { text.value = ''; }; });
      group.append(text);
      fields.push({q, radios, text});
      form.append(group);
    }
    const submit = el('button', {type: 'submit', class: 'mini'}, 'Send answers');
    const skip = el('button', {type: 'button', class: 'mini'}, 'Skip');
    const lock = async (...args) => {
      submit.disabled = skip.disabled = true;
      let ok = false;                                  // sent: the card goes away by itself, a second click must not post again
      try { ok = await this._answer(ev.id, ...args); }
      finally { if (!ok) submit.disabled = skip.disabled = false; }
    };
    form.onsubmit = async e => {
      e.preventDefault();
      if (submit.disabled) return;
      const answers = {};
      for (const {q, radios, text} of fields) {
        const value = text.value.trim() || radios.find(r => r.checked)?.value;
        if (!value) { text.focus(); return; }
        answers[q.id] = [value];
      }
      await lock('allow', false, JSON.stringify(answers));
    };
    skip.onclick = () => { if (!skip.disabled) lock('deny', false); };
    form.append(el('div', {class: 'row agent-q-btns', style: {gap: '8px'}}, submit, skip));
    return form;
  },

  _permCard(ev) {
    const el = WB.el;
    const detail = el('div', {hidden: true});
    if (ev.diff) detail.append(this._diffBox(ev.diff));
    detail.append(this._inset('IN', ev.input || '{}'));
    const btns = [];
    const answer = async (...a) => {                   // sent: the card goes away by itself, a second click must not post again
      btns.forEach(b => { b.disabled = true; });
      let ok = false;
      try { ok = await this._answer(ev.id, ...a); }
      finally { if (!ok) btns.forEach(b => { b.disabled = false; }); }
    };
    const btn = (label, style, fn) => {
      const b = el('button', {class: 'mini',
        style: Object.assign({fontSize: '11px', padding: '3px 10px'}, style),
        onclick: fn}, label);
      btns.push(b);
      return b;
    };
    return el('div', {class: 'agent-perm', style: {borderLeft: '2px solid var(--accent)',
      background: 'var(--sunk)', borderRadius: '0 7px 7px 0',
      padding: '7px 10px', margin: '5px 0'}},
      el('div', {class: 'row agent-perm-head', style: {gap: '7px', flexWrap: 'nowrap',
        minWidth: 0, cursor: 'pointer'},
        onclick: e => { if (!e.target.closest('button')) detail.hidden = !detail.hidden; }},
        el('span', {style: {width: '5px', height: '5px', borderRadius: '50%',
          background: 'var(--accent)', flex: '0 0 auto'}}),
        el('span', {style: {fontWeight: 600, fontSize: '14px', flex: '0 0 auto'}},
          ev.tool),
        el('span', {class: 'mono agent-perm-sum', style: {fontSize: '12.5px', color: 'var(--dim)',
          minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis',
          whiteSpace: 'nowrap'}, title: ev.summary}, ev.summary || '')),
      ev.description ? el('div', {class: 'muted agent-perm-why', style: {fontSize: '13px',
        marginTop: '3px'}}, ev.description) : null,
      detail,
      el('div', {class: 'row agent-perm-btns', style: {gap: '5px', marginTop: '7px'}},
        btn('Approve', {background: 'var(--gain)', borderColor: 'var(--gain)',
          color: 'var(--panel)', fontWeight: 650},
          () => answer('allow', false)),
        ev.allow_session === false ? null : btn('Always', {}, () => answer('allow', true)),
        btn('Deny', {color: 'var(--loss)', borderColor: 'var(--loss)'},
          () => answer('deny', false)),
        ev.why ? el('span', {class: 'faint agent-perm-gate', style: {fontSize: '9.5px'}},
          'gated by ' + ev.why) : null));
  },

  _syncPerms(perms) {
    const S = this._s;
    const n = perms.length;
    if (n === S.nPerm) return;
    S.nPerm = n;
    S.waitPill.style.display = n ? 'inline-block' : 'none';
    S.waitPill.toggleAttribute('data-waiting', !!n);   // the phone row hides every other foot control
    S.waitPill.textContent = n === 1 ? '1 waiting' : n + ' waiting';
  },

  _jumpToPerm() {
    const first = this._s.perms.values().next().value;
    if (first) try { first.scrollIntoView({block: 'center'}); } catch (_) {}
  },
};
