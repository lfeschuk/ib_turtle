'use strict';
// Caches only the app shell so it opens offline. API responses are never cached.
const CACHE = 'gapshort-v11';
const SHELL = ['/', '/app.js', '/app.css', '/manifest.webmanifest', '/icon.svg', '/icon-192.png', '/icon-512.png'];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))));
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin || url.pathname.startsWith('/api/')) {
    return; // straight to the network
  }
  event.respondWith(
    fetch(event.request)
      .then((res) => {
        if (res.ok && SHELL.includes(url.pathname)) {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(event.request, copy));
        }
        return res;
      })
      .catch(() => caches.match(event.request))
  );
});

self.addEventListener('push', (event) => {
  let payload = {};
  if (event.data) {
    try {
      payload = event.data.json();
    } catch (_) {
      try {
        payload = { body: event.data.text() };
      } catch (__) {
        payload = {};
      }
    }
  }
  const title = (typeof payload.title === 'string' && payload.title.trim())
    ? payload.title.slice(0, 160) : 'Trading Control';
  const body = typeof payload.body === 'string' ? payload.body.slice(0, 1500) : '';
  const high = payload.priority === 'high' || payload.priority === 'urgent';
  const targetUrl = (typeof payload.url === 'string' && payload.url.startsWith('/') && !payload.url.startsWith('//'))
    ? payload.url : '/';
  const opts = {
    body,
    icon: '/icon-192.png',
    badge: '/icon-192.png',
    renotify: true,
    requireInteraction: high,
    data: { url: targetUrl },
  };
  if (typeof payload.tag === 'string' && payload.tag.trim()) {
    opts.tag = payload.tag.trim().slice(0, 64);
  }
  event.waitUntil(self.registration.showNotification(title, opts));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const rawUrl = (event.notification.data && typeof event.notification.data.url === 'string')
    ? event.notification.data.url : '/';
  const targetPath = (rawUrl.startsWith('/') && !rawUrl.startsWith('//')) ? rawUrl : '/';
  const targetUrl = new URL(targetPath, self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((list) => {
      for (const client of list) {
        if (client.url.startsWith(self.location.origin) && 'focus' in client) {
          return client.focus();
        }
      }
      if (self.clients.openWindow) return self.clients.openWindow(targetUrl);
      return undefined;
    })
  );
});
