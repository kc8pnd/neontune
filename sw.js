// NEON●TUNE Service Worker — network-first for the HTML shell, cache-first for
// static assets, stale-while-revalidate for the Subsonic API.
// Bump VERSION on every deploy (keep it equal to NEONTUNE_BUILD in index.html).
// Even if a bump is forgotten, index.html is network-first, so deploys still land.
const VERSION = '37';
const CACHE = 'neontune-' + VERSION;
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

// Fetch: network-first for HTML/navigations, cache-first for static assets,
// SWR for the Subsonic API, network-only for streams, /deezer-api/, /jamendo-api/, /essentia-api/,
// /fp-api/, /neon-api/ (incl. the Processing view's /neon-api/processing) and /core/
self.addEventListener('fetch', e => {
  // Never intercept non-GET requests (e.g. POST /admin-api/api/delete)
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);

  // neontune-deezer (ARL status, downloads, browse) — always live, never cached
  if (url.pathname.startsWith('/deezer-api/')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // neontune-jamendo (Quick list, audio proxy, waveforms) — always live, never cached
  // here: the sidecar keeps everything on disk, and audio needs Range requests intact
  if (url.pathname.startsWith('/jamendo-api/')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // neontune-essentia (analysis sidecar status) — always live, never cached
  if (url.pathname.startsWith('/essentia-api/')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // neontune-fp-gate (quarantine, waveforms, index status) — always live, never cached here
  // (waveform replies still carry their own HTTP Cache-Control for the browser cache)
  if (url.pathname.startsWith('/fp-api/')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // The server's own JSON API (profile, avatar, and /neon-api/processing: the admin Processing
  // view's live coverage + progress, which must never be served stale) — always live, never cached
  if (url.pathname.startsWith('/neon-api/')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // Neon-Core admin UI (proxied at /core/) — network-only, never cache
  if (url.pathname.startsWith('/core/')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // Stream URLs — never cache, always fetch
  if (url.pathname.includes('/rest/stream')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // Subsonic API — stale-while-revalidate (serve cached, update in bg)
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

  // HTML shell / navigations — network-first, so a deploy is visible on the next
  // load. The fresh copy refreshes the cache; the cache is only the offline fallback.
  const isHtml = e.request.mode === 'navigate'
    || url.pathname === '/'
    || url.pathname.endsWith('.html')
    || (e.request.headers.get('Accept') || '').includes('text/html');
  if (isHtml) {
    e.respondWith(
      fetch(e.request).then(net => {
        if (net.ok && url.origin === self.location.origin) {
          const copy = net.clone();
          caches.open(CACHE).then(cache => cache.put(e.request, copy));
        }
        return net;
      }).catch(() =>
        caches.match(e.request)
          .then(cached => cached || caches.match('/'))
          .then(cached => cached || new Response('Offline', { status: 502 }))
      )
    );
    return;
  }

  // Static assets (icons, manifest) — cache-first; never the HTML shell
  e.respondWith(
    caches.match(e.request).then(cached => cached || fetch(e.request).catch(() => new Response('Offline', { status: 502 })))
  );
});