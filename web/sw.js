// Only the public app shell is available offline. Never cache RPCs or messages.
const version = "codex-shell-3.18.0";
const files = [
  "/",
  "/style.css",
  "/markdown-it.min.js",
  "/purify.min.js",
  "/cjk.min.js",
  "/katex.min.js",
  "/rich.js",
  "/app.js",
  "/horizon.png",
  "/icon-192.png",
  "/icon-512.png",
];
self.addEventListener("install", (e) =>
  e.waitUntil(
    caches
      .open(version)
      .then((c) => c.addAll(files))
      .then(() => self.skipWaiting()),
  ),
);
self.addEventListener("activate", (e) =>
  e.waitUntil(
    (async () => {
      for (const key of await caches.keys())
        if (key.startsWith("codex-shell-") && key !== version)
          await caches.delete(key);
      await self.clients.claim();
    })(),
  ),
);
self.addEventListener("fetch", (e) => {
  const u = new URL(e.request.url);
  if (
    u.origin !== location.origin ||
    e.request.method !== "GET" ||
    !files.includes(u.pathname) ||
    u.search
  )
    return;
  e.respondWith(
    fetch(e.request, { signal: AbortSignal.timeout(5500) }).catch(() =>
      caches.match(e.request),
    ),
  );
});
