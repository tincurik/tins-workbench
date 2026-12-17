/* Joint projects, where the owner already looks ("same as a chat pane"; the pane itself is static/panes/joint.js).
   Three small things, none with a poll of its own (the numbers ride /api/head/now through WBhead.onNow):
   - a pill in the header, only while something is new: amber when a question waits for him, else the accent; a click opens the project that needs him most;
   - a caret beside "add a pane": the menu of what to add (an agent chat, a joint project that exists, "Start a joint project"), the + itself still adds an agent chat;
   - on the phone, a Joint tile in More with the count, and a dot on the More tab.
   Project names reach the page as text. */
(function () {
  const S = {data: null, pill: null, caret: null, menu: null};
  const phone = () => document.documentElement.classList.contains('phone-shell');
  const h = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const ls = {set(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (_) {} }};
  const CSS = `
header > #wbJoint{order:4;margin-left:8px}
.jtp-pill{appearance:none;display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 10px 0 8px;border:1px solid color-mix(in srgb,var(--accent) 45%,var(--line));border-radius:13px;background:none;color:var(--ink);font:12.5px/1 var(--ui);cursor:pointer;white-space:nowrap;flex:0 0 auto}
.jtp-pill[hidden]{display:none}
.jtp-pill:hover{background:color-mix(in srgb,var(--accent) 12%,transparent)}
.jtp-pill[data-ask="1"]{border-color:var(--yel)}
.jtp-pill b{font:600 11.5px var(--mono);color:var(--accent)}.jtp-pill[data-ask="1"] b{color:var(--yel)}
.jtp-pill svg{width:14px;height:14px;color:var(--dim)}
.phone-tools > #wbJoint{margin-right:6px;padding:0 8px 0 6px}.phone-tools > #wbJoint .jtp-t{display:none}
@keyframes jtp-pop{from{transform:scale(.8);opacity:0}to{transform:none;opacity:1}}
.jtp-pill.arrive{animation:jtp-pop .3s cubic-bezier(.22,.8,.3,1)}
@media (prefers-reduced-motion:reduce){.jtp-pill.arrive{animation:none}}
header > #addJoint{order:9;width:16px;min-width:16px;height:26px;padding:0;margin-left:-3px}
#addJoint svg{width:9px;height:9px}
.jtp-menu{position:fixed;z-index:210;min-width:240px;max-width:min(320px,92vw);background:var(--panel);border:1px solid var(--line);border-radius:10px;box-shadow:0 18px 44px rgb(0 0 0/.42);padding:5px;font:13px/1.3 var(--ui);color:var(--ink)}
.jtp-menu[hidden]{display:none}
.jtp-menu button{appearance:none;display:flex;align-items:center;gap:9px;width:100%;text-align:left;background:none;border:0;border-radius:6px;padding:7px 9px;color:var(--ink);font:inherit;cursor:pointer}
.jtp-menu button:hover{background:var(--sunk)}
.jtp-menu hr{border:0;border-top:1px solid var(--hair);margin:4px 2px}
.jtp-menu .cap{padding:4px 9px 2px;font:10.5px var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--faint)}
.jtp-menu .n{margin-left:auto;font:600 10.5px var(--mono);color:var(--accent)}.jtp-menu .n[data-ask="1"]{color:var(--yel)}
.jtp-menu .dim{color:var(--dim)}
.phone-tile .jtp-n{position:absolute;top:6px;right:8px;font:600 10.5px var(--mono);color:var(--panel);background:var(--accent);border-radius:9px;padding:1px 6px}
.phone-tile .jtp-n[data-ask="1"]{background:var(--yel)}
.phone-tile{position:relative}
`;
  const ICON = {
    chat: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 3.5h11v7h-6L4.5 13v-2.5h-2z"/></svg>',
    joint: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true"><path d="M2 3.2h8v5H6.2L4 10.4V8.2H2zM7 10.2h4.8l1.9 1.9v-1.9H14v-5"/></svg>',
    plus: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>',
    caret: '<svg viewBox="0 0 10 10" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 3.5 5 6.5 8 3.5"/></svg>',
  };
  const svg = s => { const t = document.createElement('span'); t.style.display = 'inline-flex'; t.innerHTML = s; return t; };   // fixed strings above

  const rows = () => {
    const P = S.data && S.data.projects || {};
    return Object.keys(P).map(name => ({name, ...P[name]})).sort((a, b) => ((b.ask || 0) - (a.ask || 0)) || ((b.unread || 0) - (a.unread || 0)) || a.name.localeCompare(b.name));
  };

  /* open a joint project in a pane: the one already on screen if there is one, else a new cell (the phone: its own page) */
  function open(name) {
    ls.set('wb.joint.want', name || null);
    const there = WB.showPane && WB.showPane('joint');
    if (there) window.dispatchEvent(new CustomEvent('wb:joint-open', {detail: {name: name || null}}));
    else if (phone()) WB.goTo('joint');
    else WB.addCell('joint');
    close();
  }

  function build() {
    if (S.pill) return;
    document.head.append(Object.assign(h('style'), {id: 'jtp-css', textContent: CSS}));
    const p = h('button', 'jtp-pill'); p.id = 'wbJoint'; p.type = 'button'; p.hidden = true;
    p.addEventListener('click', e => { e.stopPropagation(); const r = rows().find(x => x.ask || x.unread) || rows()[0]; open(r && r.name); });
    S.pill = p;
    const m = h('div', 'jtp-menu'); m.hidden = true; m.setAttribute('role', 'menu'); document.body.append(m); S.menu = m;
    document.addEventListener('pointerdown', e => { if (!m.hidden && !e.target?.closest?.('.jtp-menu,#addJoint')) close(); }, true);
    document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
  }
  const close = () => { if (S.menu) S.menu.hidden = true; };

  function mount() {
    const p = S.pill, header = document.querySelector('#shell > header'), tools = document.querySelector('.phone-top .phone-tools');
    if (phone() && tools) { if (p.parentNode !== tools) tools.prepend(p); }
    else if (header) { const g = document.getElementById('wbGoals'); if (p.parentNode !== header || (g && p.nextSibling !== g)) header.insertBefore(p, g || document.getElementById('wbMach') || null); }
    // the caret beside "add a pane" (desktop; the phone hides this header)
    const add = document.getElementById('addBtn');
    if (add && S.caret && !S.caret.isConnected) S.caret = null;     // the header was rebuilt and took the caret with it: draw it again now, not on the next onNow
    if (add && !phone() && !S.caret) {
      const c = h('button', 'icon'); c.id = 'addJoint'; c.type = 'button'; c.title = 'add a joint project or other pane'; c.setAttribute('aria-label', 'more panes'); c.setAttribute('aria-haspopup', 'menu');
      c.append(svg(ICON.caret)); c.addEventListener('click', e => { e.stopPropagation(); menu(c); });
      add.after(c); S.caret = c;
    }
  }

  function menu(anchor) {
    const m = S.menu;
    if (!m.hidden) return close();
    const item = (icon, label, fn, n, ask) => { const b = h('button'); b.type = 'button'; b.setAttribute('role', 'menuitem'); b.append(svg(icon), h('span', '', label)); if (n) { const c = h('span', 'n', String(n)); if (ask) c.dataset.ask = '1'; b.append(c); } b.addEventListener('click', fn); return b; };
    const ps = rows();
    m.replaceChildren(
      item(ICON.chat, 'Agent chat', () => { close(); WB.addCell('agent'); }),
      h('hr'),
      h('div', 'cap', 'Joint projects'),
      ...ps.map(p => item(ICON.joint, p.name, () => open(p.name), p.ask || p.unread, !!p.ask)),
      item(ICON.plus, 'Start a joint project…', () => { open('*new'); }),
      item(ICON.joint, 'Join one you were invited to…', () => { open('*join'); }));
    m.hidden = false;
    const r = anchor.getBoundingClientRect();
    m.style.top = r.bottom + 6 + 'px';
    m.style.left = Math.max(8, Math.min(r.left - 40, innerWidth - m.offsetWidth - 8)) + 'px';
  }

  function paint() {
    const D = S.data, p = S.pill;
    if (!D || !p) return;
    const n = D.unread | 0, ask = D.ask | 0, was = p.hidden;
    p.hidden = !(n || ask);
    p.dataset.ask = ask ? '1' : '0';
    p.replaceChildren(svg(ICON.joint), h('b', '', String(ask || n)), h('span', 'jtp-t', ask ? (ask === 1 ? 'question for you' : 'questions for you') : 'new in joint'));
    p.title = ask ? ask + (ask === 1 ? ' question waits for you in a joint project' : ' questions wait for you in joint projects') : n + ' new in joint projects';
    if (was && !p.hidden) { p.classList.remove('arrive'); void p.offsetWidth; p.classList.add('arrive'); }
    // the phone: a dot on More
    const more = document.querySelector('.phone-nav [data-tab="more"]');
    if (more) {
      let b = more.querySelector('.phone-badge');
      if (!b) { b = h('b', 'phone-badge'); more.append(b); }
      b.hidden = !(n || ask); b.textContent = ask || n ? String(ask || n) : '';
    }
    document.querySelectorAll('.phone-tile.phone-joint').forEach(t => {
      let c = t.querySelector('.jtp-n');
      if (!(n || ask)) { if (c) c.remove(); return; }
      if (!c) { c = h('span', 'jtp-n'); t.append(c); }
      c.textContent = String(ask || n); c.dataset.ask = ask ? '1' : '0';
    });
  }

  function take(D) { S.data = D; build(); mount(); paint(); }
  /* the pane told us it was read: drop the count at once */
  function read(name) {
    const P = S.data && S.data.projects && S.data.projects[name];
    if (!P) return;
    S.data.unread = Math.max(0, (S.data.unread | 0) - (P.unread | 0)); P.unread = 0; paint();
  }

  function start(tries = 0) {
    if (!window.WBhead || !WBhead.onNow || !window.WB) { if (tries < 150) setTimeout(() => start(tries + 1), 200); return; }
    build();
    WBhead.onNow(n => { if (n && n.joint) take(n.joint); });
    const n = WBhead.now && WBhead.now(); if (n && n.joint) take(n.joint);
    new MutationObserver(() => {
      if (!S.pill) return;
      const needMount = !S.pill.isConnected || (!phone() && document.getElementById('addBtn') && !(S.caret && S.caret.isConnected));
      if (needMount || phone()) { mount(); paint(); }
    }).observe(document.body, {childList: true});   // the phone bar and a rebuilt header appear late
  }
  window.WBjoint = {open, read, state: () => S.data, rows};
  start();
})();
