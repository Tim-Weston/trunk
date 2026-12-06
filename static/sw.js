/* Trunk service worker — shell offline, media cached, API never cached. */
const SHELL = 'trunk-shell-v39';
const OFFLINE = 'trunk-offline-v1';
const API = 'trunk-api-v1';          // read-only GETs kept so the deck works with no signal
const SHELL_URLS = ['/', '/manifest.webmanifest', '/icon.svg',
                    '/icon-192.png', '/icon-512.png', '/icon-180.png'];

/* Shown only when there is no network AND no cached shell: an honest page with a retry,
   instead of the browser's "site can't be reached" dead end. */
const DEAD_PAGE = `<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trunk — no connection</title>
<style>
 body{margin:0;min-height:100vh;display:grid;place-items:center;background:#faf7f2;
      font:16px/1.5 -apple-system,system-ui,sans-serif;color:#2c2a25;padding:24px}
 .c{max-width:30rem;background:#fff;border:1px solid #e8e2d6;border-radius:14px;padding:22px}
 h1{font-size:1.1rem;margin:0 0 10px}
 p{margin:0 0 14px;color:#5c574d}
 button{font:inherit;padding:10px 16px;border-radius:9px;border:1px solid #d9d2c3;background:#fff;cursor:pointer}
</style>
<div class=c>
<h1>Trunk can't reach the server</h1>
<p>Nothing is wrong with the app — this device just has no route to it right now, and no
offline copy was saved yet.</p>
<p>Check that this device is on the same network or VPN as the server, then tap Try
again.</p>
<button onclick="location.reload()">Try again</button>
</div>`;

self.addEventListener('install', e => {
  // addAll is all-or-nothing: one icon that 404s would leave '/' uncached, and the app then
  // has no offline copy at all. Cache them one at a time, root first.
  e.waitUntil((async () => {
    const c = await caches.open(SHELL);
    for (const u of SHELL_URLS) { try { await c.add(u); } catch (err) {} }
  })());
  self.skipWaiting();
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(
        keys.filter(k => k !== SHELL && k !== OFFLINE && k !== API && k.indexOf('trunk-shell') === 0).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const u = new URL(req.url);

  if (u.origin !== location.origin) return;          // no third parties, ever

  // Items and books kept on this device: try the server, fall back to the copy.
  if (/^\/(book|api\/book|api\/items)\//.test(u.pathname)) {
    e.respondWith((async () => {
      try { return await fetch(req); } catch (err) {}
      const hit = await (await caches.open(OFFLINE)).match(req);
      return hit || new Response('offline, and this item was not saved',
                                 {status: 503, headers: {'Content-Type': 'text/plain'}});
    })());
    return;
  }

  // Read-only API: fresh when we can, the last answer when we cannot. Writes are
  // queued by the page, never retried here.
  if (/^\/api\/(bootstrap|deck|words|cards|items|sources|prefs|favourites|health)/.test(u.pathname)) {
    e.respondWith((async () => {
      try {
        const res = await fetch(req);
        if (res.ok) {
          const copy = res.clone();
          caches.open(API).then(c => c.put(req, copy));
        }
        return res;
      } catch (err) {
        const hit = await (await caches.open(API)).match(req);
        return hit || new Response(JSON.stringify({offline: true, error: 'no cached answer'}),
                                   {status: 503, headers: {'Content-Type': 'application/json'}});
      }
    })());
    return;
  }
  if (u.pathname.startsWith('/api/')) return;        // everything else stays live

  // Thai/English clips and pictograms never change once generated
  if (/^\/(audio|img|tts)\//.test(u.pathname)) {   // card clips are named by their text: never stale
    e.respondWith(
      caches.match(req).then(hit => hit || fetch(req).then(res => {
        if (res.ok) { const copy = res.clone(); caches.open(SHELL).then(c => c.put(req, copy)); }
        return res;
      }))
    );
    return;
  }

  // navigation: network first, shell from cache when offline
  if (req.mode === 'navigate') {
    e.respondWith((async () => {
      try {
        const fresh = await fetch(req);
        // Self-heal: the browser may evict the shell cache under storage pressure, and the
        // worker only fills it at install time. Refill the root and anything missing, so an
        // evicted cache costs one online open instead of leaving no offline copy at all.
        // Only the root may be stored under '/', or any deep link would become the "home".
        const atRoot = new URL(req.url).pathname === '/';
        if (fresh && fresh.ok && atRoot) {
          const c = await caches.open(SHELL);
          c.put('/', fresh.clone()).catch(() => {});
          for (const u of SHELL_URLS) {
            if (u === '/') continue;
            c.match(u).then(hit => {
              if (hit) return;
              fetch(u).then(r => { if (r.ok) c.put(u, r.clone()).catch(() => {}); }).catch(() => {});
            }).catch(() => {});
          }
        }
        return fresh;
      } catch (err) {}
      const hit = await caches.match('/');
      if (hit) return hit;
      // No network and nothing cached: this page beats the browser's own, because it says
      // what actually happened and offers a retry instead of "site can't be reached".
      return new Response(DEAD_PAGE, {status: 200, headers: {'Content-Type': 'text/html; charset=utf-8'}});
    })());
    return;
  }
});

/* A nudge arriving while the app is closed. Payload is our own JSON. */
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = {title: 'Trunk', body: e.data && e.data.text()}; }
  e.waitUntil(self.registration.showNotification(d.title || 'Trunk', {
    body: d.body || 'Something is waiting in Trunk.',
    tag: d.tag || 'trunk-daily',
    icon: '/icon-192.png',
    badge: '/icon-32.png',
    data: {url: d.url || '/#thai'},
    renotify: false,
  }));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || '/#thai';
  e.waitUntil((async () => {
    const all = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
    for (const c of all) {
      if (c.url.indexOf(location.origin) === 0) { c.navigate(url); return c.focus(); }
    }
    return self.clients.openWindow(url);
  })());
});
