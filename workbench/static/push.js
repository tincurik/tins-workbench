/* Push notifications on the phone (The owner, 2026-10-09; server panes/push.py, service worker static/sw.js).
   Registers the service worker on every load, keeps this device's subscription in step with the server, tells the
   server while this page is on screen (so it does not buzz about what the owner is looking at), and opens what a tapped
   notification points at. The only human step is "Enable notifications" in More › Notifications (phone.js) and
   Chrome's "Allow". Exposes window.WBpush: state(), enable(), disable(), test(), panel(), open(url).

   A notification's url is one of: /?chat=<agent key>&project=<id>, /?friend=<id> (chat.js), /?letters=1, /?pane=<id>, /?tab=<id>. A warm page is
   told by the worker (message 'wb-open'); a cold launch reads the same parameters once the first pane is up
   ('wb:chrome') and drops them. */
(() => {
  const S = {reg: null, sub: null, cfg: null, busy: '', msg: '', panels: new Set(), beat: null};
  const PRESENCE_MS = 20000;
  const supported = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  const ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const standalone = matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
  const el = (...a) => WB.el(...a);
  const key64 = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));

  async function config() {
    const r = await WB.get('/api/push/config', null, {quiet: true}).catch(() => null);
    if (r && r.available === false) S.off = r.error;      // no `cryptography` on this server: push reads as unsupported, not broken
    if (r && !r.error) S.cfg = r;
    return S.cfg;
  }
  async function register() {
    if (!supported || !window.isSecureContext) return null;
    try {
      S.reg = await navigator.serviceWorker.register('/sw.js', {scope: '/'});
      await navigator.serviceWorker.ready;
      S.sub = await S.reg.pushManager.getSubscription();
    } catch (e) { S.msg = 'Service worker: ' + (e.message || e); }
    return S.reg;
  }
  function state() {
    if (!supported || S.off) return ios && !standalone && !S.off ? 'ios-install' : 'unsupported';
    if (!window.isSecureContext) return 'insecure';
    if (Notification.permission === 'denied') return 'blocked';
    if (S.sub && Notification.permission === 'granted') return 'on';
    return 'off';
  }
  // This device's subscription, handed to the server; also run on load so a server that lost it learns it again.
  async function sync() {
    if (!S.sub) return;
    const label = /iPhone|iPad/.test(navigator.userAgent) ? 'iPhone' : /Android/.test(navigator.userAgent) ? 'Android phone' : 'browser';
    const r = await WB.post('/api/push/subscribe', {subscription: S.sub.toJSON(), label, ua: navigator.userAgent});
    if (r && r.error) throw new Error(r.error);
  }
  async function enable() {
    S.busy = 'enable'; S.msg = ''; repaint();
    try {
      if (!S.reg) await register();
      if (!S.reg) throw new Error(S.msg || WHY[state()] || 'Could not register service worker.');
      const perm = await Notification.requestPermission();
      if (perm !== 'granted') throw new Error(perm === 'denied' ? 'Notifications are blocked for this site in Chrome\'s site settings.' : 'Not allowed.');
      const cfg = await config();
      if (!cfg || !cfg.vapid) throw new Error('The Workbench did not answer. Try again.');
      S.sub = await S.reg.pushManager.getSubscription() ||
        await S.reg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: key64(cfg.vapid)});
      await sync();
      await config();
      beat();
      S.msg = 'On. Tap "Send test" to see one.';
    } catch (e) { S.sub = null; S.msg = e.message || String(e); }        // off until the server has it: Enable stays there to try again
    S.busy = ''; repaint();
  }
  async function disable() {
    S.busy = 'disable'; repaint();
    try {
      if (S.sub) { const ep = S.sub.endpoint; await S.sub.unsubscribe(); await WB.post('/api/push/unsubscribe', {endpoint: ep}); }
      S.sub = null; beat(); await config(); S.msg = 'Off on this phone.';   // beat(): no subscription, so the presence ping stops
    } catch (e) { S.msg = e.message || String(e); }
    S.busy = ''; repaint();
  }
  async function test() {
    S.busy = 'test'; S.msg = ''; repaint();
    const r = await WB.post('/api/push/test', {endpoint: S.sub && S.sub.endpoint}).catch(e => ({error: String(e)}));
    S.msg = r && r.ok ? 'Sent. It should arrive in a few seconds.' :
      'Not sent: ' + ((r && (r.error || (r.result && (r.result.status + (r.result.why ? ' (' + r.result.why + ')' : ''))))) || 'no answer');
    await config();
    S.busy = ''; repaint();
  }
  async function setting(patch) {
    const r = await WB.post('/api/push/settings', patch).catch(() => null);
    if (r && r.settings && S.cfg) S.cfg.settings = r.settings;
    repaint();
  }

  /* While this page is on screen the phone is being looked at: the server skips its normal pushes for this device. */
  function beat() {
    clearInterval(S.beat); S.beat = null;
    if (!S.sub || document.visibilityState !== 'visible') return;
    const ping = () => WB.post('/api/push/presence', {endpoint: S.sub && S.sub.endpoint, visible: true}).catch(() => {});
    ping(); S.beat = setInterval(ping, PRESENCE_MS);
  }
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden' && S.sub) {
      fetch('/api/push/presence', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json', 'X-Workbench': '1'},
        body: JSON.stringify({endpoint: S.sub.endpoint, visible: false})}).catch(() => {});
    }
    beat();
  });
  window.addEventListener('pagehide', () => { clearInterval(S.beat); S.beat = null; });

  /* ── what a tap opens ── */
  function open(url) {
    let u;
    try { u = new URL(url, location.href); } catch (_) { return false; }
    const q = u.searchParams;
    if (q.get('chat')) {
      const key = q.get('chat'), project = q.get('project') || WB.project;
      if (window.WBphone && WBphone.goTo(key)) return true;
      try { localStorage.setItem('wb-agent-adopt', JSON.stringify({session: key, project, targetSlot: WB.windowSlot, at: Date.now()})); } catch (_) {}
      WB.goTo('agent', project);
      return true;
    }
    if (q.get('friend')) { if (!window.WBchat) return false; WBchat.open(true, q.get('friend')); return true; }
    if (q.get('letters')) {
      const b = document.querySelector('[data-menu="letters"]');
      if (b && !document.querySelector('.lt-menu')) b.click();
      return !!b;
    }
    if (q.get('pane')) { WB.goTo(q.get('pane')); return true; }
    return false;
  }
  function launched() {
    const q = new URLSearchParams(location.search);
    if (!(q.get('chat') || q.get('letters') || q.get('pane'))) return;
    const url = location.href;
    for (const k of ['chat', 'project', 'letters', 'pane']) q.delete(k);
    history.replaceState(history.state, '', location.pathname + (q.toString() ? '?' + q : '') + location.hash);
    setTimeout(() => open(url), 150);
  }
  window.addEventListener('wb:chrome', launched, {once: true});
  if (supported) navigator.serviceWorker.addEventListener('message', e => {
    const d = e.data || {};
    if (d.type === 'wb-open') open(d.url);
    if (d.type === 'wb-push') {
      (window.__wbPushLog = window.__wbPushLog || []).push({title: d.title, body: d.body, tag: d.tag, url: d.url});
      window.dispatchEvent(new CustomEvent('wb:push', {detail: d}));
      if (S.busy === '' && /test/i.test(d.title)) { S.msg = 'Received on this phone.'; repaint(); }
    }
  });

  /* ── the panel (phone More › Notifications; also usable on a desktop page) ── */
  const WHY = {
    unsupported: 'This browser cannot receive push notifications.',
    insecure: 'Push needs the https address (the Tailscale one), not plain http.',
    // an installed app has no address bar to find a lock icon in
    blocked: matchMedia('(display-mode: standalone)').matches
      ? 'Blocked. Hold the app icon on the home screen › App info › Permissions › Notifications › Allow.'
      : 'Blocked. In Chrome: the lock icon next to the address › Permissions › Notifications › Allow.',
    'ios-install': 'On iPhone: Share › Add to Home Screen, then open Workbench from the new icon and come back here.',
  };
  const SOURCE_LABEL = {agent: 'Agent replies to me (@user)', permission: 'An agent waiting for my approval',
                        letter: 'New letters', gpu: 'GPU alerts (always on, loud)', other: 'Radar tips, watcher pages that need me',
                        ops: 'Agent-facing alerts (watcher checks about agents, job failures; Ops has them)'};
  function panel() {
    S.panels.forEach(p => { if (!p.isConnected) S.panels.delete(p); });
    const root = el('div', {class: 'pn-panel'});
    S.panels.add(root);
    paint(root);
    config().then(() => { if (root.isConnected) paint(root); else S.panels.delete(root); });
    return root;
  }
  function repaint() { S.panels.forEach(p => { if (p.isConnected) paint(p); else S.panels.delete(p); }); }
  function paint(root) {
    const st = state(), cfg = S.cfg || {}, set = cfg.settings || {}, srcs = set.sources || {};
    const row = (...k) => el('div', {class: 'pn-row'}, ...k);
    const btn = (label, fn, cls, busy) => el('button', {class: 'pn-btn ' + (cls || ''), disabled: !!S.busy || undefined, onclick: fn},
      S.busy === busy ? '…' : label);
    const out = [];
    out.push(el('div', {class: 'pn-state pn-' + st}, st === 'on' ? 'On for this phone' : WHY[st] || 'Off for this phone'));
    if (st === 'off') out.push(btn('Enable notifications', enable, 'pn-main', 'enable'));
    if (st === 'on') out.push(row(btn('Send test', test, '', 'test'), btn('Turn off here', disable, 'pn-quiet', 'disable')));
    if (S.msg) out.push(el('div', {class: 'pn-msg'}, S.msg));
    if (st === 'on' || st === 'off') {
      out.push(el('div', {class: 'pn-h'}, 'Tell me about'));
      for (const k of Object.keys(SOURCE_LABEL)) {
        if (k === 'gpu') { out.push(el('div', {class: 'pn-src pn-fixed'}, SOURCE_LABEL[k])); continue; }
        out.push(el('label', {class: 'pn-src'},
          el('input', {type: 'checkbox', checked: srcs[k] !== false || undefined,
            onchange: e => setting({sources: {[k]: e.target.checked}})}), el('span', {}, SOURCE_LABEL[k])));
      }
      const q = set.quiet || {};
      out.push(el('div', {class: 'pn-h'}, 'Quiet hours (GPU alerts ignore them)'));
      out.push(row(
        el('label', {class: 'pn-src'}, el('input', {type: 'checkbox', checked: q.on || undefined,
          onchange: e => setting({quiet: {on: e.target.checked}})}), el('span', {}, 'On')),
        el('span', {}, 'from when you say you are going to bed to when you say you are awake: ' +
          (cfg.quiet_now ? 'asleep now' : 'awake now'))));
      if (cfg.held) out.push(el('div', {class: 'pn-msg'}, cfg.held + ' held until quiet hours end.'));
    }
    const recent = (cfg.log || []).slice(-5).reverse();
    if (recent.length) {
      out.push(el('div', {class: 'pn-h'}, 'Recent'));
      for (const r of recent) {
        const rs = String(r.status || 'unknown');
        out.push(el('div', {class: 'pn-log'}, el('span', {class: 'pn-ls pn-s-' + rs}, rs.replace('_', ' ')), ' ', r.title || ''));
      }
    }
    root.replaceChildren(...out);
  }

  window.WBpush = {state, enable, disable, test, panel, open, get sub() { return S.sub; }, get ready() { return S.ready; }};
  S.ready = (async () => {
    await register();
    if (S.sub && Notification.permission === 'granted') { await sync().catch(() => {}); beat(); }
    else if (S.sub) S.sub = null;
  })();
})();
