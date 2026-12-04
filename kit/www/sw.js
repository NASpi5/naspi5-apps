/* Kit service worker: keeps the page itself on the phone so the installed app opens with no connection.
   The data isn't cached here: the page saves the last state and any unsent changes in localStorage.
   VERSION is a hash of the page, written at build time, so a changed page installs a new worker,
   which swaps the cache and makes open pages reload once they're idle. */
const VERSION = "kit-6a7932668c3e";
const SHELL = ["./", "icon.svg", "manifest.webmanifest", "roboto-flex.woff2",
               "apple-touch-icon.png", "icon-192.png", "icon-512.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION)
    .then((c) => c.addAll(SHELL.map((u) => new Request(u, { cache: "reload" }))))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k.startsWith("kit-") && k !== VERSION).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/api/")) return;
  if (req.mode === "navigate") {  // the page, from the phone first: opens instantly, online or not
    e.respondWith(caches.open(VERSION).then((c) => c.match("./")).then((hit) => hit || fetch(req)));
    return;
  }
  e.respondWith(caches.open(VERSION).then((c) => c.match(req, { ignoreSearch: true })).then((hit) => hit || fetch(req)));
});
