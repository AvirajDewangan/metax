// metax service worker: app works offline with the last edition it saw.
// Bump VERSION whenever index.html, icons or the manifest change.
const VERSION = 'metax-v1';
const SHELL = ['./', './index.html', './manifest.webmanifest', './icons/icon-192.png', './icons/icon-512.png', './icons/apple-touch-icon.png', './icons/favicon-32.png'];
const IMG_CACHE = 'metax-img', IMG_MAX = 80;

self.addEventListener('install', e => {
  e.waitUntil(caches.open(VERSION).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== VERSION && k !== IMG_CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});

async function networkFirst(req, cacheName) {
  const cache = await caches.open(cacheName);
  try {
    const res = await fetch(req);
    if (res.ok) cache.put(req, res.clone());
    return res;
  } catch (err) {
    const hit = await cache.match(req, { ignoreSearch: true });
    if (hit) return hit;
    throw err;
  }
}

async function trimImages() {
  const cache = await caches.open(IMG_CACHE);
  const keys = await cache.keys();
  for (let i = 0; i < keys.length - IMG_MAX; i++) await cache.delete(keys[i]);
}

async function imageCacheFirst(req) {
  const cache = await caches.open(IMG_CACHE);
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  // Cross-site images come back opaque; cache them anyway so offline cards keep their pictures.
  if (res.ok || res.type === 'opaque') { cache.put(req, res.clone()); trimImages(); }
  return res;
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  if (url.origin === location.origin) {
    if (url.pathname.endsWith('/data/news.json')) { e.respondWith(networkFirst(req, VERSION)); return; }
    if (req.mode === 'navigate') { e.respondWith(networkFirst(new Request('./index.html'), VERSION).catch(() => caches.match('./'))); return; }
    e.respondWith(caches.match(req, { ignoreSearch: true }).then(hit => hit || networkFirst(req, VERSION)));
    return;
  }
  if (url.hostname.endsWith('fonts.googleapis.com') || url.hostname.endsWith('fonts.gstatic.com')) {
    e.respondWith(caches.open(VERSION).then(async c => (await c.match(req)) || fetch(req).then(res => { c.put(req, res.clone()); return res; })));
    return;
  }
  if (req.destination === 'image') e.respondWith(imageCacheFirst(req).catch(() => Response.error()));
});
