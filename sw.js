/* Gea — service worker.
   Caches the shell so the app opens offline and can update itself in place.
   Never caches API responses: a stale system stat or a stale Android frame is
   worse than an error, and a cached 401 would look like a broken login. */

const CACHE = 'gea-shell-v1';
const SHELL = [
  './',
  './index.html',
  './manifest.webmanifest',
  './icon-192.png',
  './icon-512.png',
  './icon-maskable-512.png',
];

self.addEventListener('install', (e) => {
  // Deliberately NO skipWaiting(): a new worker must wait until the user taps
  // "Reload". Skipping it would swap the app under someone mid-sentence, and
  // with no waiting worker the update banner would never have anything to show.
  e.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(SHELL))
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

// the page asks for this when the user taps "Reload"
self.addEventListener('message', (e) => {
  if (e.data && e.data.type === 'SKIP_WAITING') self.skipWaiting();
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);

  // never serve API responses from cache
  if (url.pathname.startsWith('/api/') || url.pathname.includes('/api/')) {
    e.respondWith(fetch(e.request).catch(() =>
      new Response(JSON.stringify({ error: 'offline' }),
        { status: 503, headers: { 'Content-Type': 'application/json' } })
    ));
    return;
  }

  // cross-origin (model providers, the agent on another host) goes to the network
  if (url.origin !== self.location.origin) return;

  // the shell: cache first, refresh in the background
  e.respondWith(
    caches.match(e.request).then((hit) => {
      const net = fetch(e.request).then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(e.request, copy));
        }
        return res;
      }).catch(() => hit);
      return hit || net;
    })
  );
});
