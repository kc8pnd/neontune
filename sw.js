// NEON●TUNE Service Worker — cache-first for app shell, network-first for API
const CACHE = 'neontune-v6';
const SHELL = [
  '/',
  '/manifest.json',
  '/icon-192.png',
  '/icon-512.png',
];

// Install: pre-cache the app shell
self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE).then(cache => {
      // Cache each URL individually so a single 404 doesn't kill the whole install
      return Promise.allSettled(
        SHELL.map(url =>
          cache.add(url).catch(() => {
            console.warn('SW: failed to cache', url);
          })
        )
      );
    }).then(() => self.skipWaiting())
  );
});

// Activate: clean old caches, take control
self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// Fetch: cache-first for shell + assets, network-first for API/images, network-only for streams
self.addEventListener('fetch', e => {
  // Never intercept non-GET requests (e.g. POST /admin-api/api/delete)
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);

  // neontune-deezer (ARL status, downloads, browse) — always live, never cached
  if (url.pathname.startsWith('/deezer-api/')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // Stream URLs — never cache, always fetch
  if (url.pathname.includes('/rest/stream')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // Navidrome API — stale-while-revalidate (serve cached, update in bg)
  if (url.pathname.includes('/rest/')) {
    e.respondWith(
      caches.open(CACHE).then(cache =>
        cache.match(e.request).then(cached =>
          fetch(e.request).then(net => {
            if (net.ok) cache.put(e.request, net.clone());
            return net;
          }).catch(() => cached || new Response('{"subsonic-response":{"status":"failed","error":{"code":0,"message":"Offline"}}}', { status: 502, headers: { 'Content-Type': 'application/json' } }))
        )
      )
    );
    return;
  }

  // Cover art — cache-first (they rarely change)
  if (url.pathname.includes('/rest/getCoverArt')) {
    e.respondWith(
      caches.open(CACHE).then(cache =>
        cache.match(e.request).then(cached => {
          const fetched = fetch(e.request).then(net => {
            if (net.ok) cache.put(e.request, net.clone());
            return net;
          });
          return cached || fetched;
        })
      )
    );
    return;
  }

  // App shell & static assets — cache-first
  e.respondWith(
    caches.match(e.request).then(cached => cached || fetch(e.request).catch(() => new Response('Offline', { status: 502 })))
  );
});