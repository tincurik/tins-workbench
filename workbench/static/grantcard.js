/* Yes / No in the asking pane's chat for a vault grant or an action approval ("a click yes/no in chat"; an agent must not be able to take his
   writing for an accept). The card appears under the sign-off ledger of the pane that asked, with two buttons. Only a click on Yes grants; nothing typed or
   spoken reaches this code or the server's answer (panes/grant.py).

   The click is a form posted into a hidden frame, like Unfinished (static/unfinished.js): a browser marks only a form navigation that a person's gesture started
   with Sec-Fetch-User, and a script on this page cannot make one without the gesture, so the server can tell his click from a script's fetch. The body travels as one
   text/plain field whose name and value join into JSON. Phone: the same form, buttons 44 px tall.

   WB.grantcard.mount({pane}) -> {node, stop()}; pane = the asking pane's key (letters carry it as `key`). */
(function () {
  const POLL_MS = 3000, ANSWER_MS = 120000, PENDING = '/api/agent/grant/pending', CLICK = '/api/agent/grant/click';
  const HUMAN_KINDS = new Set(['vault', 'action']); // hard UI allowlist: never render library/plumbing/stranger popups
  /* This page's own id: the poll tells the server which card this page is showing, and a click from a phone is taken only from a page that was (panes/grant.py, "Phone"). */
  const PAGE = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : Math.random().toString(36).slice(2) + Date.now().toString(36);

  /* The token held by static/signoff.js for a short while, primed while a card is up, so the form goes inside his click; the server mints one per process, so a page-lifetime
     token refused him after every self-restart ("again errror"). ANSWER_MS: over venue wifi an answer took 33 s (28-11). */
  const click = (letter, choice) => WB.signoff.withToken(token => formPost(CLICK, {token, letter, choice, page: PAGE}));

  /* Also the door of static/question.js. */
  function formPost(action, body) {
    return new Promise(resolve => {
      const frame = document.createElement('iframe'), form = document.createElement('form'), field = document.createElement('input');
      let settled = false;
      const done = answer => { if (settled) return; settled = true; clearTimeout(late); frame.onload = frame.onerror = null; frame.remove(); form.remove(); resolve(answer); };
      const late = setTimeout(() => done({error: 'not saved'}), ANSWER_MS);
      frame.name = 'gc-' + Math.random().toString(36).slice(2);
      frame.hidden = true;
      form.hidden = true; form.method = 'POST'; form.action = action; form.target = frame.name; form.enctype = 'text/plain';
      field.type = 'hidden';
      field.name = JSON.stringify(body).slice(0, -1) + ',"_":"';
      field.value = '"}';
      form.append(field);
      document.body.append(frame, form);
      frame.onerror = () => done({error: 'not saved'});
      frame.onload = () => {
        const page = frame.contentDocument;
        if (!page || page.location.href === 'about:blank') return;
        try { done(JSON.parse(page.body.textContent)); } catch (_) { done({error: 'not saved'}); }
      };
      form.submit();
    });
  }

  function mount(opts) {
    const el = WB.el;
    const node = el('div', {class: 'grantcard-stack', hidden: true, 'data-grantcard': opts.pane || ''});
    if (window.WB && WB.guest) return {node, refresh() {}, stop() {}};
    node.addEventListener('pointerdown', () => WB.signoff.prime());
    const L = {sig: null, dead: false, busy: new Set(), gen: 0};

    function card(it) {
      /* One slim row, small Yes and No at its right. The fields come first and are never cut (they wrap); only the rest of a vault line (who, the reason) is cut with an
         ellipsis, the whole of it the tooltip. A command is never cut: it wraps. */
      const away = it.pane_key && it.pane_key !== opts.pane ? (it.pane || it.pane_key) + ': ' : '';
      const who = it.who || 'Agent', mins = it.minutes ?? '?', why = it.why || '', cmd = it.command || '';
      const full = away + (it.kind === 'vault'
        ? who + ' asks to read ' + ((Array.isArray(it.fields) && it.fields.join(', ')) || 'a vault field') + ' once (' + mins + ' min): ' + why
        : who + ' asks to run once (' + mins + ' min): ' + cmd);
      const q = it.kind === 'vault'
        ? el('span', {class: 'gc-q gc-vq', title: full}, away ? el('i', {class: 'gc-away'}, away) : '', el('b', {class: 'gc-f'}, (Array.isArray(it.fields) && it.fields.join(', ')) || 'a vault field'),
             el('span', {class: 'gc-r'}, '\u00b7 ' + who + ' asks to read once \u00b7 ' + why))
        : el('span', {class: 'gc-q', title: full}, away ? el('i', {class: 'gc-away'}, away) : '', el('b', {}, who), ' asks to run once \u00b7 ', el('code', {}, cmd));
      const msg = el('span', {class: 'gc-msg', role: 'status'});
      const yes = el('button', {type: 'button', class: 'gc-yes'}, 'Yes'), no = el('button', {type: 'button', class: 'gc-no'}, 'No');
      const answer = async choice => {
        if (L.busy.has(it.id)) return;
        L.busy.add(it.id);
        yes.disabled = no.disabled = true;
        const r = await click(it.id, choice).catch(() => ({error: 'not saved: the Workbench did not answer'}));
        L.busy.delete(it.id);
        if (L.dead) return;
        if (r && r.ok) { WB.toast(choice === 'yes' ? 'Allowed, once.' : 'Refused.'); L.gen++; L.sig = null; refresh(); return; }
        msg.textContent = (r && r.error) || 'not saved';
        msg.title = msg.textContent;
        yes.disabled = no.disabled = false;
        if (r && r.stale) { L.gen++; L.sig = null; refresh(); }
      };
      yes.onclick = () => answer('yes');
      no.onclick = () => answer('no');
      return el('div', {class: 'grantcard' + (it.kind === 'vault' ? '' : ' gc-whole'), role: 'group', 'aria-label': it.kind === 'vault' ? 'Vault grant request' : 'Action approval request', 'data-letter': it.id},
        q, msg, el('span', {class: 'gc-acts'}, yes, no));
    }

    async function refresh() {
      if (L.dead || !opts.pane) return;
      let r;
      const gen = L.gen;                                   // a look sent before a click was answered still lists that card: drop it
      try { r = await WB.get(PENDING, {key: opts.pane, page: PAGE}); } catch (_) { return; }
      if (L.dead || gen !== L.gen) return;
      // Defense in depth: only HUMAN_KINDS (vault, action) may ever render in the owner's chat (panes/grant.py also enforces this).
      const items = ((r && r.items) || []).concat((r && r.elsewhere) || []).filter(it => it && HUMAN_KINDS.has(it.kind)), sig = JSON.stringify(items.map(i => i.id));
      if (items.length) WB.signoff.prime();
      if (sig === L.sig) return;
      L.sig = sig;
      node.textContent = '';
      for (const it of items) node.append(card(it));
      node.hidden = !items.length;
    }

    const pulse = window.WBpulse || (window.WB && WB.pulse);
    const off = pulse ? pulse.on('grants_rev', refresh) : null;
    const t = off ? null : setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);
    refresh();
    return {node, refresh, stop() { L.dead = true; if (off) off(); if (t) clearInterval(t); node.textContent = ''; node.hidden = true; }};
  }

  window.WB = window.WB || {};
  WB.grantcard = {mount, formPost};
})();
