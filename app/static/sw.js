/* Service worker: lets the app OPEN with no signal (the metro). It caches only the app shell.
   Trip data is NOT cached here: app.js keeps the last good /api/state itself, and /api/* and /files/*
   always go to the network, so a locked or signed-out device can never be shown cached data by this worker.

   - navigation ("/"): network first, 4 s timeout, then the cached copy. Stale-while-revalidate would show a
     new deploy only on the second launch and make a working deploy look like it failed.
   - /static/*: cache first (URLs carry ?v=<hash>, so a changed file is a new URL).
   - skipWaiting + clients.claim: a new worker takes over at once; old caches are deleted on activate.
   - passkey gate (hgn-gate, 2026-12-10): a signed-out device gets a redirect to /_hgn/login (or a 401).
     /sw itself stays reachable without a session (gate.public_paths), so an old worker can update;
     so do signed /files/ links (gate.public_prefixes), which the origin checks itself.
     That answer is passed through, never replaced by the cached shell, and never cached. Caches named
     "tc-shell-*" come from the worker before the gate: finding one reloads open pages once, so a page
     stuck on the old PIN-only code moves to the login page.
   __V__ is replaced by the server with the static-files hash, so every deploy gets a new cache name. */
var V = "__V__";
var SHELL = "tc-shell2-" + V;
var PRECACHE = ["/", "/static/app.css?v=" + V, "/static/app.js?v=" + V,
  "/static/apple-touch-icon.png?v=" + V, "/static/icon-192.png", "/static/icon-512.png"];

self.addEventListener("install", function (e) {
  e.waitUntil(
    caches.open(SHELL).then(function (c) {
      return Promise.all(PRECACHE.map(function (u) {
        // a missing optional file must not fail the whole install
        return fetch(u, { cache: "reload" }).then(function (r) { if (r.ok && !r.redirected) return c.put(u, r); }).catch(function () {});
      }));
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (e) {
  e.waitUntil(
    caches.keys().then(function (ks) {
      var legacy = ks.some(function (k) { return k.indexOf("tc-shell-") === 0; });
      return Promise.all(ks.filter(function (k) {
        return (k.indexOf("tc-shell-") === 0 || k.indexOf("tc-shell2-") === 0) && k !== SHELL;
      }).map(function (k) { return caches.delete(k); })).then(function () { return legacy; });
    }).then(function (legacy) {
      return self.clients.claim().then(function () {
        if (!legacy) return;
        return self.clients.matchAll({ type: "window" }).then(function (cs) {
          cs.forEach(function (c) {
            if (c.navigate) c.navigate(c.url).catch(function () {});
          });
        });
      });
    })
  );
});

function timeout(ms) { return new Promise(function (_, rej) { setTimeout(function () { rej(new Error("timeout")); }, ms); }); }

self.addEventListener("fetch", function (e) {
  var req = e.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  var p = url.pathname;

  if (req.mode === "navigate" && p === "/") {
    e.respondWith(
      Promise.race([fetch(req), timeout(4000)]).then(function (r) {
        if (r && r.ok && !r.redirected) {
          var copy = r.clone();
          caches.open(SHELL).then(function (c) { c.put("/", copy); });
          return r;
        }
        // the gate's redirect to its login page (or a 401/403): show it, not the cached shell
        if (r && (r.type === "opaqueredirect" || r.redirected || r.status === 401 || r.status === 403)) return r;
        return caches.match("/").then(function (m) { return m || r; });
      }).catch(function () {
        return caches.match("/").then(function (m) { return m || Response.error(); });
      })
    );
    return;
  }

  if (p.indexOf("/static/") === 0) {
    e.respondWith(
      caches.match(req).then(function (m) {
        if (m) return m;
        return fetch(req).then(function (r) {
          if (r && r.ok && !r.redirected) { var copy = r.clone(); caches.open(SHELL).then(function (c) { c.put(req, copy); }); }
          return r;
        });
      })
    );
  }
  // everything else (/api/*, /files/*, manifest): untouched, straight to the network
});
