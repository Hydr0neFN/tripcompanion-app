**English** · [繁體中文](README.zh-TW.md)

# tripcompanion

A phone-first trip timeline in the shape of Deutsche Bahn Navigator's *Travel Companion*, for one traveller: the event happening **now** stays open at a fixed anchor line, its neighbours collapse above and below, and the clock follows the **trip's** timezone, not the device's.

## At a glance

| Aspect | Detail |
|---|---|
| Problem | Mid-trip, you need to know which event is happening now, in the trip's timezone, with its booking code and ticket one tap away. |
| What I built | An anchored timeline: the current card is locked open at a fixed line, its neighbours collapse above and below, and a swipe moves one card. |
| Demo data | 58 fictional events across 19 days and 3 timezones, dated well away from any real trip. |
| Stack | FastAPI, SQLite, vanilla JS. No build step, no framework, no bundler — clone it, set a PIN, run it. |

## How it works

```
phone browser
  │  GET /  — lock screen until the PIN is entered
  ▼
FastAPI app.main  ──►  SQLite data/tripcompanion.db
  │                      events / attachments / meta
  ├─ GET  /api/state     events ordered by absolute instant
  ├─ POST /api/events    PIN cookie, 30-day session
  └─ GET  /files/<random>  PIN cookie or signed URL
```

The server stores each event as naive local time plus an IANA zone and orders by absolute instant. The browser
polls `/api/state` and advances the timeline on the trip's timezone. One shared PIN unlocks viewing and editing
on a device for 30 days; edits from other devices arrive on the next poll or when the tab returns to the foreground.

## What it does

* **Anchored timeline.** One card is always locked at the anchor line (header + 64 px) and expanded.
  A slow swipe advances one card; a fling coasts several and eases into place. Tap any collapsed card
  to bring it to the anchor.
* **Trip clock, not device clock.** The timeline advances on the server's trip-timezone clock, refreshed
  on load, every 30 s, and on `visibilitychange`. A phone set to the wrong timezone still shows the
  right "now". A floating button returns to it from anywhere in the list.
* **Per-event timezones.** Each event stores naive local time plus an IANA zone; ordering is by absolute
  instant. A return leg crossing three zones lands in the right order, and cards outside the trip's home
  zone are badged so a departure time is never misread as local.
* **Cards carry what you need mid-trip:** ⚠ warnings pinned to the top, start/end times, title, city, a
  location that opens Google Maps, booking codes rendered large, and ticket attachments (PDF/JPG/PNG)
  as open buttons.
* **Collapsed hints.** `hint` holds practical tips that stay folded until tapped: blank-line-separated
  blocks, each block's first line is the teaser and the rest opens on tap. `warning` stays for the things
  that break the trip (dates, closing times, last entry) and is always open.
* **Tomorrow preview.** Once a day's last event is over and focus moves to the next day's first stop, that
  card lists what to prepare tonight (each event's `eve` field) and the next day's other warnings. "Today/tomorrow"
  is judged in the event's own timezone, so a red-eye after midnight in another zone is not "tomorrow".
* **Date rail** down the right edge: one cell per day, tinted cells showing how much of the trip has
  elapsed *by the clock*, a dot on today, an accent bar on the day being viewed. Tap a cell to jump to
  that day's first event.
* **Overview.** The 總覽 button in the header opens a sheet with one compact row per event (time, icon,
  title) under day headers, and a gold line at the current time. Tap a row to jump to that card.
* **One shared PIN, phone-style.** The site opens on a lock-screen keypad; one PIN unlocks the trip on that
  device for 30 days. The header has no edit toggle since 2026-12-13: itinerary edits go through the API
  (`/api/events`, `/api/night_prep`, attachments). Other devices pick up changes within 30 s, or
  immediately when brought back to the foreground.

## The scroll interaction

Worth reading before changing anything. Each rule below was arrived at by shipping the opposite and watching it fail.

> **Rule 0 — no card's layout height may change while a scroll is in progress.**
> That includes a scroll the page itself started.

Changing an item's height mid-scroll makes snap coordinates drift under the deceleration trajectory, so the
browser miscalculates where it is stopping: jitter while scrolling, bouncing at layout seams, then flings that stop
short of the card they should reach. This is not a quirk of this codebase — it is why no mature implementation does
it. DB Navigator (`RecyclerView` + a `LinearSnapHelper` subclass), Apple Wallet
(`targetContentOffset(forProposedContentOffset:withScrollingVelocity:)` + `CATransform3D`), Apple/Google Maps transit
step cards (`PagerSnapHelper`), iOS `UIPickerView` (fixed `rowHeight` plus an X-axis 3D rotation), Embla, keen-slider
and Swiper (virtual transforms over a static snap-point array) all keep item heights fixed, animate only
`transform`/`opacity`, and defer real expansion to scroll-end. Everything below follows from that.

1. **The anchor geometry must be constant.** Header text is `white-space: nowrap`; a wrapped second line makes
   it taller, moves the anchor, and leaves an `IntersectionObserver` built with the old value watching a different
   line than alignment uses — they disagree by exactly one card. Rebuild it when the anchor moves, not only on viewport resize.
2. **Focus and expansion are separate.** An `IntersectionObserver` on a 4 px band at the anchor decides
   focus, with zero measurement per frame. `.focusview` changes only opacity, border and shadow — paint,
   never layout. Type sizes and margins are identical focused or not. **No `transform: scale` on a snap
   target**: the snap area is the *transformed* border box, so scaling reintroduces the drift.
3. **Expansion happens only at rest.** `.settled` is what actually expands, and only `settle()` adds it.
   Rest is detected via `scrollend`; on browsers without it (iOS < 17.4) a 110 ms timer re-arms until the
   position stops changing **and** no finger is down — a held finger is stationary too. Never call
   `scrollTo`/`scrollBy` during momentum; WebKit kills the inertia outright.
4. **Compensate the swap in the same frame.** The outgoing card collapses instantly (removing `.settled`
   removes its transition with it), the incoming one animates open, and the focused card's top is restored
   in the same frame, so nothing appears to jump. `.timeline` carries `padding-top: 50dvh` so this
   compensation still has room near the top of the list.
5. **Snap is `proximity`, not `mandatory`.** `mandatory` requires the resting position to be a snap point,
   so with snap points every few hundred pixels the browser corrects the fling target the instant the
   finger lifts and momentum never runs. `proximity` lets the fling coast its own curve; the cost is that
   it can rest between two cards.
6. **`settle()` glides into the anchor** — the fix for the cost of rule 5. `lockTarget()` picks the card by
   comparing the current focus against its immediate neighbours only; the answer can only be one of those,
   so nothing scans the list.
7. **Touch always wins.** `touchstart` cancels any in-flight programmatic scroll and clears every lock;
   `settle()` refuses to run while a finger is down. Without it the glide from swipe *n* drags the view back
   during swipe *n+1*: momentum will not build and the page snaps back to the previous landing. **Rules 5,
   6 and 7 are one package — keep all three or none.** A glide without touch-yield fights the user;
   touch-yield without a glide forces `mandatory` back, which costs the coast.
8. **A programmatic smooth scroll is also "a scroll in progress".** Jumps (back-to-now, date rail) share one
   path, and it needs five guards — each fixing a different cause of the same symptom, *lands exactly one
   card late, never early*:
   * disable snapping for the flight (`scroll-snap-type: none`, restored on arrival and again if the
     user interrupts) — `proximity` applies to programmatic scrolls too and re-targets the landing;
   * expand the target **instantly**, or an animated expand keeps changing layout mid-flight and the
     target computed at t=0 is already stale;
   * verify arrival before ending the jump — the compensation `scrollTo({behavior:"auto"})` issued a few
     lines earlier fires its *own* `scrollend`, which otherwise ends the flight before it starts;
   * re-pin state on arrival and release the lock late, because `IntersectionObserver` callbacks queue
     during the flight and land the instant the lock clears, overwriting focus with a neighbour;
   * make the neighbour comparison **symmetric**. Comparing only forward makes the error
     one-directional: once focus is nudged on, it can never come back. A one-directional error is the
     tell that something upstream is corrupting state, not that the arithmetic is slightly off.
9. **Day labels live inside cards** (`.day-tag`). A standalone separator left a ~76 px run with no snap
   target, which is where day-boundary bouncing came from. `.add-here` likewise needs `scroll-snap-align`.
10. **Expand duration is logarithmic in content height:** `140 + 55·ln(1 + Δh/80)`, clamped to 150–320 ms.
    Linear scaling makes short cards flash and tall cards drag; the log curve pulls both ends into the same
    rhythm. Content fades in over a fixed 180 ms — only the *length* should track height.

## Build / run

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt      # Windows: .venv/Scripts/python

.venv/bin/python selfcheck.py                            # must print SELFCHECK: PASS
TRIPCOMPANION_PIN=1234 .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8101 --reload
```

Open <http://127.0.0.1:8101/>.

### Configuration

Environment variables only — nothing about a specific trip is hardcoded.

| Variable | Default | Meaning |
|---|---|---|
| `TRIPCOMPANION_PIN` | **none — the app refuses to start without it, and rejects the template value `CHANGEME`** | Shared PIN — unlocks viewing and editing. Digits-only (4–8) gets the keypad; anything else a text field. Changing it signs every device out. |
| `TRIPCOMPANION_TITLE` | `旅程夥伴` | Name shown in the header and browser tab |
| `TRIPCOMPANION_TZ` | `Europe/Madrid` | The trip's timezone; the whole timeline is pinned to it. Any IANA zone works — the editor's zone list is built from this plus whatever zones the data already uses, and the header clock is labelled from it. |
| `TRIPCOMPANION_GATE_KEY_FILE` | **unset** (feature off) | Path to a file whose first line (stripped) is the hex HMAC-SHA256 key used to verify `X-HGN-Gate` headers from `hgn-gate`. |
| `TRIPCOMPANION_GATE_KEY` | **unset** (feature off) | Inline hex HMAC key (used when `TRIPCOMPANION_GATE_KEY_FILE` is unset/empty). |
| `TC_LIVE` | `1` | `0` turns off all background polling (Renfe delays, weather, warnings). Tests and `selfcheck.py` run with `0`. |
| `TC_WEATHER_PLACES` | `data/weather_places.json` | Local file listing the place for each date (see *Live data*). Missing file = no weather. |

### Live data

With `TC_LIVE=1` one background thread polls public feeds and adds a `live` block to `/api/state`.

- **Train delays** — events whose service number looks like a Renfe train (`AVE 02151`, `Avant 08292`, `Intercity 00437`) are matched to the Renfe GTFS-RT feed by 5-digit number and local start date. Polled every 60 s while a matched train is between 2 h before its start and 30 min after its end, else every 5 min. Shown as a badge (on time / late / early) that hides after 10 min without an update.
- **Weather** — Open-Meteo forecast, hourly, per place and date. **Warnings** — MeteoAlarm Atom feed, every 30 min, for today and tomorrow only, yellow or higher. Both come from `weather_places.json` (not in git, because it reveals the route): `{"YYYY-MM-DD": {"name": "...", "lat": 0.0, "lon": 0.0, "meteoalarm": "area text"}}`. See `weather_places.example.json`. `meteoalarm` is matched as a case-insensitive substring of the warning area; leave it empty for no warnings.
- Network errors keep the last value and never show an error. Standard library only.

Credits: Renfe (train delays), Open-Meteo (weather), MeteoAlarm (warnings).

### Passkey gate (`hgn-gate`)

When an authenticating reverse proxy (`hgn-gate`) sits in front of the app, set `TRIPCOMPANION_GATE_KEY_FILE`
(path to a file holding the hex HMAC key on its first line) or `TRIPCOMPANION_GATE_KEY`. Requests carrying
a valid `X-HGN-Gate: v1.<ts>.trip.<b64url_label>.<hex_hmac>` header (within ±300 s, signed with HMAC-SHA256
over `v1.<ts>.trip.<b64url_label>`) are treated as unlocked editors without setting or requiring `tc_session`;
the UI displays the label and a `登出` button posting to `/_hgn/logout`. Missing, invalid, or unconfigured
headers are ignored and fall back to the PIN flow. An API call that gets the gate's 401 `login_required`
sends the page to `/_hgn/login`.

### Time travel

Add `?debug_now=<ISO>` to any URL and both server and client treat that as the current moment (no offset
means the trip timezone). The server honors it only when `TC_DEBUG_NOW=1` is set in its environment (default off). This is how the timeline logic gets exercised without waiting for the trip:

```
/?debug_now=2027-06-11T11:40      # mid train journey
/?debug_now=2027-06-16T11:30      # an errand before everything closes
/?debug_now=2027-06-19T14:30      # a layover, in a different timezone
/?debug_now=2027-12-26T11:40      # mid train journey
/?debug_now=2027-12-31T11:30      # an errand before everything closes
/?debug_now=2028-01-03T14:30      # a layover, in a different timezone
```

### Your own itinerary

`app/seed.py` ships a **fictional** 58-event demo across 19 days and three timezones, dated well away
from any real trip. Two ways to use your own:

1. edit `app/seed.py`; or
2. drop an `app/seed_local.py` beside it with the same `EVENTS` list and `seed()` function. It overrides
   `seed.py` when present and is **gitignored** — so real bookings never reach a commit.

`sample-itinerary.html` shows the source format and which fields map where. The database lives at
`data/tripcompanion.db` and seeds itself only when the events table is empty; delete `data/` to reseed.

`selfcheck.py` asserts **generic invariants** — monotonic ordering, no backwards jump at a timezone seam,
valid categories and zones, every day of the main run covered, no absurdly long events — so it keeps
working after the itinerary is replaced. It imports `app/schema.py` rather than `app/main.py`, so
validating data does not pull in the web stack.

## Deploying

```bash
tar -czf app.tar.gz app requirements.txt selfcheck.py README.md README.zh-TW.md deploy
scp app.tar.gz your-host:/root/tripcompanion/
ssh your-host 'cd /root/tripcompanion && tar -xzf app.tar.gz && rm app.tar.gz \
  && python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt'
ssh your-host 'cp /root/tripcompanion/deploy/tripcompanion.service /etc/systemd/system/ \
  && systemctl daemon-reload && systemctl enable --now tripcompanion'
```

The in-app ticket viewer renders PDF pages with `pdfinfo` and `pdftoppm`, so the host needs
`poppler-utils` (`apt install poppler-utils`).

Before the first start, once: create the service user, fix permissions, and put the PIN in a root-only
file — not the unit, whose `Environment=` lines any local user can read via `systemctl show`:

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin tripcompanion
cd /root/tripcompanion && mkdir -p data && chmod -R go+rX,go-w .
chown -R tripcompanion:tripcompanion data && chmod 700 data
printf 'TRIPCOMPANION_PIN=%s\n' 'your-pin' | install -m 600 /dev/stdin /etc/tripcompanion.env
```

The app rejects a missing PIN or the template value `CHANGEME` at startup. The unit runs as the
unprivileged `tripcompanion` user with no capabilities, a read-only OS, and `/root` + `/home` behind an
empty tmpfs: only the app directory is mapped back (read-only) and only `data/` is writable, so an
exploit cannot read other services' secrets on a shared box. After a redeploy, re-run the
`chmod -R go+rX,go-w .` line so the service user can read the new code. It binds `127.0.0.1:8101` with
`--proxy-headers --forwarded-allow-ips 127.0.0.1`, so only a proxy in front can reach it. **Run a single
worker** — sessions and rate-limit counters live in process memory, so `--workers 2` would desynchronise
both. `data/` is not in the tarball, so redeploying never touches itinerary data or uploaded tickets.

### Exposing it

The app does not touch tunnel configuration. With Cloudflare Tunnel, add a public hostname pointing at
`127.0.0.1:8101`.

> **Everything needs the PIN, ticket files included.** `/api/state` answers 401 until the device is
> unlocked, and the page title stays generic until then. `/files/<random>` opens with the PIN cookie
> *or* the short-lived signature the file links in `/api/state` carry (`?e=<expiry>&s=<hmac>`): iOS
> home-screen apps can open links in a browser context that does not share their cookies, so the cookie
> alone would break tickets there. Links expire after 1–2 days and die when the PIN changes, so a leaked
> or history URL stops working. Still put an access policy in front of the hostname before uploading
> passport scans or visas.

The session cookie is `<expiry>.<HMAC>`, keyed by a random `data/session.key` mixed with the PIN: it
survives restarts and redeploys, and changing the PIN invalidates every device at once. The shared PIN is
short and numeric by design; it is not meant to stand alone on the open internet. Treat the access policy
as the real boundary. Rate limiting uses a 10-minute sliding window: 10 failures per IP, with a much higher
global backstop of 400, so one attacker cannot lock every editor out by burning the shared counter.

## MCP connector

TripCompanion can expose a read-only MCP server (plus `propose_change`) in the same process for
claude.ai custom connectors. Family members authenticate through OAuth 2.1 with PKCE (S256) using
single-use setup codes minted by the owner; direct edits remain owner-only and non-owners submit
edit proposals.

### Environment variables

- `TRIPCOMPANION_OWNER_LABELS`: comma-separated `X-HGN-Gate` labels allowed to edit directly,
  approve/reject proposals, and manage MCP setup codes/grants. Valid PIN cookie sessions are always
  treated as owner. When unset or empty, every authenticated user has owner privileges (a warning
  is logged at startup).
- `TRIPCOMPANION_MCP_HOST`: public hostname serving `/mcp` and OAuth endpoints (for example
  `trip-mcp.example.com`). When unset, all MCP and OAuth routes return 404.
- `TRIPCOMPANION_PUBLIC_HOST`: main web app hostname used for `card_url` links returned by MCP tools
  (default: `trip.hydr0negnetwork.de`).

### Setup-code flow

1. On the main host, an owner calls `POST /api/mcp/setup-code` with `{"person": "媽媽"}` to mint an
   8-character single-use setup code (15-minute expiry, stored hashed in `data/mcpoauth.json`, max 5
   live codes).
2. The family member adds `https://<TRIPCOMPANION_MCP_HOST>/mcp` as a custom connector in claude.ai.
3. claude.ai discovers RFC 9728/8414 metadata, registers via `/oauth/register`, and opens
   `/oauth/authorize`, where the user enters the setup code and clicks Allow.
4. Tokens are hashed on disk in `data/mcpoauth.json` (`tca_` access tokens: 1 hour; `tcr_` refresh
   tokens: 90 days sliding, not rotated). Owners inspect and revoke grants via `GET /api/mcp/grants`
   and `DELETE /api/mcp/grants/{id}`.

### Security boundary

The MCP hostname is exposed without the passkey gate, so host isolation middleware enforces a strict
split: on `TRIPCOMPANION_MCP_HOST`, only `/mcp`, `/.well-known/oauth-*`, `/oauth/register`,
`/oauth/authorize`, and `/oauth/token` are served, and `X-HGN-Gate` and PIN cookies are ignored.
On any other host, those MCP/OAuth paths return 404.

## Repo layout

```
app/main.py        FastAPI: /api/state, event CRUD, PIN auth, uploads, /files/<random>
app/schema.py      category whitelist + timezone validation/labels, shared with selfcheck
app/db.py          SQLite schema (events / attachments / meta)
app/live.py        background pollers: Renfe delays, Open-Meteo, MeteoAlarm
app/seed.py        fictional demo itinerary; app/seed_local.py wins when present
app/static/app.js  anchor logic, rendering, polling, editing UI
app/static/app.css dark, large-type styling
app/templates/index.html
selfcheck.py       generic invariants over the seed data
deploy/tripcompanion.service
```

## Limits and open items

With `proximity`, "one slow swipe = exactly one card" is a browser heuristic plus the glide rather than a
guarantee; coasting was chosen over the guarantee, and tightening it again costs the coast, so the two are
mutually exclusive. Not done yet, worth considering: CSS scroll-driven animations (`animation-timeline:
view()`) would move the focus highlight entirely to the compositor and replace the observer, and CSS
Scroll Snap 2's `scrollsnapchange` / `scrollsnapchanging` would replace rest detection. Both need testing
on the actual target iOS version — do not trust a support table alone.

## License

MIT — see [LICENSE](LICENSE).
