"use strict";
/* Keeps the agent page on the phone so it opens with no signal. Only the page's own files are kept; the API is never cached
   here (the page keeps the last ballot and any unsent entry itself, in localStorage). */
const NAME = "kt-agent-v1";
const SHELL = ["/agent.html", "/agent.js", "/brand.js", "/style.css", "/icon.svg", "/manifest.json"];
self.addEventListener("install", e => { e.waitUntil(caches.open(NAME).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== NAME).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== location.origin || !SHELL.includes(u.pathname)) return;
  e.respondWith(fetch(e.request).then(r => {                      // online: always the newest, and refresh the copy
    if (r.ok) { const copy = r.clone(); caches.open(NAME).then(c => c.put(e.request, copy)); }
    return r;
  }).catch(() => caches.match(e.request)));                       // offline: the copy on the phone
});
