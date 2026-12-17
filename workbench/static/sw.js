/* The Workbench service worker: web push only (panes/push.py). It caches nothing and has no fetch handler, so it
   can never serve a stale page. Served from /sw.js (server.py) so its scope is the whole app.

   push               show the notification (Android and iOS both require one per push), tell open pages
   notificationclick  focus an open Workbench page and ask it to open `url` (push.js), else open a new window
   pushsubscriptionchange  the browser rotated the subscription: make a new one and hand it to the server */
'use strict';

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

const HDR = {'Content-Type': 'application/json', 'X-Workbench': '1'};
const windows = () => self.clients.matchAll({type: 'window', includeUncontrolled: true});

self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = {body: e.data ? e.data.text() : ''}; }
  const title = d.title || 'Workbench';
  const opts = {
    body: d.body || '', icon: '/static/icon-192.png', tag: d.tag || undefined, renotify: !!d.tag,
    data: {url: d.url || '/', t: d.t || 0}, requireInteraction: !!(d.urgent || d.sticky),
    vibrate: d.urgent ? [400, 150, 400, 150, 400] : [120],
  };
  e.waitUntil((async () => {
    await self.registration.showNotification(title, opts);
    for (const c of await windows()) c.postMessage({type: 'wb-push', title, body: opts.body, tag: d.tag || '', url: opts.data.url});
  })());
});

async function click(url) {
  // the Workbench itself, not a report or a file it opened in another tab (same origin, no push.js to hear 'wb-open')
  const mine = (await windows()).filter(c => { try { const u = new URL(c.url); return u.origin === self.location.origin && (u.pathname === '/' || u.pathname === '/index.html'); } catch (_) { return false; } });
  if (!mine.length) return self.clients.openWindow(url);
  const c = mine.find(w => w.visibilityState === 'visible') || mine[0];
  c.postMessage({type: 'wb-open', url});
  try { await c.focus(); } catch (_) {}
}
self.wbClick = click;                                  // the probe calls it: a notification tap cannot be scripted
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(click((e.notification.data && e.notification.data.url) || '/'));
});

self.addEventListener('pushsubscriptionchange', e => {
  e.waitUntil((async () => {
    const cfg = await (await fetch('/api/push/config', {headers: {'X-Workbench': '1'}})).json();
    if (!cfg || !cfg.vapid) return;
    const b64 = cfg.vapid.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - cfg.vapid.length % 4) % 4);
    const key = Uint8Array.from(atob(b64), ch => ch.charCodeAt(0));
    const sub = await self.registration.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: key});
    await fetch('/api/push/subscribe', {method: 'POST', headers: HDR,
      body: JSON.stringify({subscription: sub.toJSON(), label: 'phone', ua: ''})});
  })());
});
