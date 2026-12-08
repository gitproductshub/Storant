/*
 * Storant service worker: keeps the app shell available offline so billing opens without internet.
 * - Navigations: network first, fall back to the cached index.html.
 * - Hashed static bundles (/_expo/static/*) and icons: cache first (they never change once built).
 * - API calls (/api/*, /health) are never cached — offline bills go through the app's own outbox.
 */
// v2: v1 could store a host's 404 page as the app shell; the new name drops that cache on update.
const CACHE = 'storant-v2';
const SHELL = ['/', '/index.html', '/manifest.json', '/storant-light-192.png', '/storant-light-512.png'];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/') || url.pathname === '/health') return;

  if (request.mode === 'navigate') {
    // The web build is a single-page app: every route (/home, /pos, …) is the same index.html.
    // Only a good page replaces the cached shell; if the host answers 404/5xx for a deep link
    // (e.g. reopening the installed app on /home), show the cached shell instead of the error page.
    const shell = () => caches.match('/index.html').then((r) => r || caches.match('/'));
    event.respondWith(
      fetch(request)
        .then((response) => {
          const html = (response.headers.get('content-type') || '').includes('text/html');
          if (response.ok && html && !response.redirected) {
            const copy = response.clone();
            caches.open(CACHE).then((cache) => cache.put('/index.html', copy));
            return response;
          }
          if (!response.ok) return shell().then((cached) => cached || response);
          return response;
        })
        .catch(() => shell()),
    );
    return;
  }

  if (url.pathname.startsWith('/_expo/static/') || url.pathname.startsWith('/assets/') || /\.(png|ico|ttf|woff2?)$/.test(url.pathname)) {
    event.respondWith(
      caches.match(request).then((cached) => cached || fetch(request).then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(request, copy));
        }
        return response;
      })),
    );
  }
});
