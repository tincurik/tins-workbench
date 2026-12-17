/* Workbench tabs: the selector right of Home and the "which tab?" chooser (panes/tabs.py; the binding
   and the saving live in static/app.js, WB.tabs). "right next to the home button on
   the top header, right of it, we add like a tab thing. So this Workbench is this tab and it
   preserves the state".

   Selector: one button names the Workbench tab this Chrome tab shows; its menu sets which saved tab
   that is (Chrome's own tabs are how the owner moves between them), renames it or closes it, which only
   archives it: the chooser lists closed tabs and reopens them, and no agent conversation is touched.
   Every open tab in the menu, the chooser and the phone's switcher has a little x that closes it in
   place, no confirm ("like a little x, I can just close them up"). + opens the chooser in a
   new Chrome tab. A window that is not a tab (opened by a link to a pane) reads "Not a saved tab" and
   its menu offers to keep it as one. A page still showing a tab closed elsewhere says so and can reopen it.

   Chooser: a page opened with no tab in its address (the desktop link, a typed URL) shows the saved
   tabs, most recently used first, each with a glance at its panes and chats, plus + New tab. One click
   (or its number key) opens it. The phone has its own switcher in More (static/phone.js). */
(() => {
  'use strict';
  const el = (...a) => WB.el(...a);
  const T = () => WB.tabs;
  const PLUS = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M8 3.2v9.6M3.2 8h9.6"/></svg>';
  const CLOSED_KEY = 'wb.tabs.closedOpen';     // the chooser's "Closed tabs" group, open or not

  const paneTitle = id => ((WB.panes || []).find(p => p.id === id) || {}).title || id;
  function ago(t) {
    const s = Math.max(0, Date.now() / 1000 - (t || 0));
    return s < 60 ? 'just now' : s < 3600 ? Math.round(s / 60) + ' min ago'
      : s < 86400 ? Math.round(s / 3600) + ' h ago' : Math.round(s / 86400) + ' d ago';
  }
  // one line per tab: what is in it, the panes in their order, a chat by its name
  function glance(t) {
    const cells = (t.layout && t.layout.cells) || [];
    return cells.map(c => c.pane === 'agent' ? (c.title || 'new chat') : paneTitle(c.pane));
  }
  const glanceText = t => glance(t).join(' · ') || 'empty';
  const open = () => (T().list || []).filter(t => !t.archived);
  const X = '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M4.3 4.3 11.7 11.7M11.7 4.3 4.3 11.7"/></svg>';
  /* The x on a row of open tabs. It only archives (Closed tabs reopens it); `after` runs once the server
     has it. On the tab this page shows, WB.tabs.close sends the page to the chooser instead. */
  function closeX(t, after) {
    return el('button', {class: 'wtab-x', type: 'button', html: X, 'aria-label': 'Close tab ' + (t.name || 'tab'),
      title: 'close this tab; it stays under Closed tabs',
      onclick: async e => {
        e.stopPropagation();
        const b = e.currentTarget;
        b.disabled = true;
        const ok = await T().close(t.id).catch(() => { WB.toast('could not close that tab'); return false; });
        if (ok) after(b); else b.disabled = false;
      }});
  }

  /* ── the selector ──────────────────────────────────────────────────── */
  /* Not a strip of tabs to click between: Chrome's own tabs do that ("I don't need
     them to be selectable like this. I already have the Chrome tabs for doing that"). One button names
     the Workbench tab this Chrome tab shows; its menu sets which one that is, renames it or closes it.
     + opens the chooser in a new Chrome tab: an old tab or a new one, and no tab until he picks. */
  const CHEV = '<svg viewBox="0 0 16 16" width="10" height="10" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 6.5 8 10l3.5-3.5"/></svg>';
  const CHECK = '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m3.5 8.5 3 3 6-7"/></svg>';
  let editing = null;
  function strip() {
    const host = document.getElementById('wtabs');
    if (!host || !T() || WB.solo) return;
    if (editing) return;                            // a rename in progress keeps its input
    const cur = T().id, t = open().find(x => x.id === cur) || (T().list || []).find(x => x.id === cur);
    const gone = !!(t && t.archived);               // closed from another Chrome tab: this desk stays, and says so
    const name = cur ? (t ? (t.name || 'Untitled') + (gone ? ' (closed)' : '') : '…') : 'Not a saved tab';
    const sel = el('button', {class: 'wtab-sel' + (cur && !gone ? '' : ' wtab-free'), 'data-menu': 'wtabs',
      'aria-haspopup': 'menu', 'aria-label': 'Workbench tab: ' + name,
      title: cur ? 'This Chrome tab shows Workbench tab "' + name + '"' + (t ? ' — ' + glanceText(t) : '') +
        '\nclick to set which saved tab it shows, rename or close it'
        : 'This window is not a saved Workbench tab — click to keep it as one or show a saved tab',
      onclick: () => tabMenu(sel)},
      el('span', {class: 'wtab-n'}, name), el('span', {class: 'wtab-chev', html: CHEV}));
    host.replaceChildren(sel, el('button', {class: 'wtab-add', 'aria-label': 'Open a Workbench tab',
      title: 'open a Workbench tab in a new Chrome tab: an old one or a new one', html: PLUS,
      onclick: () => T().openChooser()}));
  }
  function rename(btn, t) {
    const name = btn.querySelector('.wtab-n');
    if (!name) return;
    const inp = el('input', {class: 'wtab-in', value: t.name || '', maxlength: 40, 'aria-label': 'Tab name', spellcheck: 'false'});
    editing = t.id;
    let done = false;
    const finish = async keep => {
      if (done) return;
      done = true; editing = null;
      const v = inp.value.trim();
      if (keep && v && v !== t.name) await T().rename(t.id, v).catch(() => false);
      strip();
    };
    inp.addEventListener('keydown', e => {
      e.stopPropagation();
      if (e.key === 'Enter') { e.preventDefault(); finish(true); }
      else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    });
    inp.addEventListener('blur', () => finish(true));
    inp.addEventListener('click', e => e.stopPropagation());
    name.replaceWith(inp);
    inp.focus(); inp.select();
  }
  function tabMenu(btn) {
    const cur = T().id, me = open().find(x => x.id === cur);
    const closedHere = cur && !me && (T().list || []).some(x => x.id === cur && x.archived);
    const tabs = open();                            // in the order they were made: each keeps its place
    // the x takes its row away and the menu stays; the last one leaves the same line an empty list shows
    const gone = b => {
      if (!m.isConnected) return;
      b.closest('.wbmrow')?.remove();
      if (m.querySelector('.wbmrow')) return;
      m.querySelector('.wbmhead')?.after(el('button', {class: 'wbmitem', disabled: true},
        el('span', {class: 'wbmg'}), el('span', {class: 'grow'}, 'No saved tabs yet')));
    };
    const safe = (p, msg) => Promise.resolve(p).catch(() => WB.toast(msg));
    const m = WB.menu(btn, [
      {head: 'This Chrome tab shows'},
      ...tabs.map(t => ({label: t.name || 'Untitled', on: t.id === cur, glyph: t.id === cur ? CHECK : '',
        hint: glanceText(t), side: closeX(t, gone), run: () => { if (t.id !== cur) safe(T().open(t.id), 'could not open that tab'); }})),
      tabs.length ? null : {label: 'No saved tabs yet', disabled: true},
      '-',
      cur ? null : {label: 'Keep this window as a tab', run: () => safe(T().keep(), 'could not save this tab')},
      closedHere ? {label: 'Reopen this tab', run: () => safe(T().reopen(cur), 'could not reopen that tab')} : null,
      me ? {label: 'Rename this tab', run: () => rename(btn, me)} : null,
      me ? {label: 'Close this tab', hint: 'kept, reopen later', run: () => safe(T().close(cur), 'could not close that tab')} : null,
    ]);
    if (!m) return;
    m.classList.add('wtab-menu');
    // the selector is at the left edge: hang the menu from its left, not its right
    const r = btn.getBoundingClientRect();
    m.style.right = 'auto';
    m.style.left = Math.max(6, Math.min(r.left, window.innerWidth - m.offsetWidth - 6)) + 'px';
  }
  window.addEventListener('wb:tabs', strip);

  /* ── the chooser ───────────────────────────────────────────────────── */
  function go(id) {
    try { sessionStorage.setItem('wb-wtab', id); } catch (_) {}
    location.replace('/?wt=' + encodeURIComponent(id));
  }
  function choose(list) {
    return new Promise(resolve => {
      const now = () => T().list || list;
      let live = [], picked = false;
      const pick = id => { if (picked) return; picked = true; box.classList.add('wtc-going'); resolve(true); go(id); };
      const fresh = () => pick(T().newId());
      const main = t => el('span', {class: 'wtc-main'},
        el('span', {class: 'wtc-name'}, t.name || 'Untitled'),
        el('span', {class: 'wtc-glance'}, ...glance(t).map(g => el('span', {class: 'wtc-cell'}, g))));
      const row = (t, i) => el('div', {class: 'wtc-line'},
        el('button', {class: 'wtc-row', 'data-tab': t.id, onclick: () => pick(t.id)},
          el('span', {class: 'wtc-k'}, i < 9 ? String(i + 1) : ''), main(t),
          el('span', {class: 'wtc-age'}, ago(t.used))),
        closeX(t, () => paint(i)));
      const listBox = el('div', {class: 'wtc-list'});
      const closedBox = el('div', {class: 'wtc-closedbox'});
      const closedView = closed => {
        const shown = WB.LS.get(CLOSED_KEY, '') === '1';
        const rows = el('div', {class: 'wtc-closed', hidden: !shown},
          ...closed.map(t => el('div', {class: 'wtc-row wtc-old', 'data-tab': t.id},
            el('span', {class: 'wtc-k'}), main(t),
            el('button', {class: 'mini wtc-reopen', onclick: async () => {
              const ok = await T().reopen(t.id).catch(() => { WB.toast('could not reopen that tab'); return false; });
              if (ok) pick(t.id);        // a failed reopen keeps the chooser (the toast says why)
            }}, 'Reopen'))));
        const more = el('button', {class: 'wtc-more', 'aria-expanded': String(shown), onclick: () => {
          const on = rows.hidden;
          rows.hidden = !on;
          more.setAttribute('aria-expanded', String(on));
          WB.LS.set(CLOSED_KEY, on ? '1' : '0');
        }}, `Closed tabs (${closed.length})`);
        return closed.length ? [more, rows] : [];
      };
      const newRow = el('button', {class: 'wtc-row wtc-new', onclick: fresh},
        el('span', {class: 'wtc-k', html: PLUS}), el('span', {class: 'wtc-main'},
          el('span', {class: 'wtc-name'}, 'New tab')), el('span', {class: 'wtc-age'}, 'N'));
      // drawn again after an x, or when another Chrome tab moves the list; `at`: the row an x took away
      let drawn = '';
      function paint(at) {
        const all = now(), sig = JSON.stringify(all.map(t => [t.id, !!t.archived, t.name]));
        if (sig !== drawn) {
          drawn = sig;
          live = all.filter(t => !t.archived).sort((a, b) => (b.used || 0) - (a.used || 0));
          const closed = all.filter(t => t.archived).sort((a, b) => (b.archived || 0) - (a.archived || 0));
          listBox.replaceChildren(...live.map(row),
            ...(live.length ? [] : [el('div', {class: 'wtc-none'}, 'No open tabs.')]));
          closedBox.replaceChildren(...closedView(closed));
        }
        if (at !== undefined) (listBox.querySelectorAll('.wtc-row')[at] || newRow).focus();
      }
      const box = el('div', {class: 'wtc', role: 'dialog', 'aria-label': 'Which tab?'},
        el('div', {class: 'wtc-card'},
          el('div', {class: 'wtc-h'}, 'Which tab?'), listBox, newRow, closedBox));
      paint();
      document.body.append(box);
      window.addEventListener('wb:tabs', function moved() {
        if (!box.isConnected) return window.removeEventListener('wb:tabs', moved);
        paint();
      });
      const spin = document.querySelector('#main > .empty');
      if (spin) spin.hidden = true;
      const first = box.querySelector('.wtc-row');
      if (first) first.focus();
      document.addEventListener('keydown', function key(e) {
        if (!box.isConnected) return document.removeEventListener('keydown', key);
        if (e.ctrlKey || e.metaKey || e.altKey || (e.target.matches && e.target.matches('input,textarea'))) return;
        if (/^[1-9]$/.test(e.key) && live[+e.key - 1]) { e.preventDefault(); pick(live[+e.key - 1].id); }
        else if (e.key === 'n' || e.key === 'N') { e.preventDefault(); fresh(); }
      });
    });
  }

  window.WBtabsUI = {strip, choose, glance: glanceText, ago, closeX};
})();
