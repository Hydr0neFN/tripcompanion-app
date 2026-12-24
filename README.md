**English** · [繁體中文](README.zh-TW.md)

# tripcompanion

Mid-trip, on a platform, you want one answer: what is happening now, and what do I need for it? This is a self-hosted phone page that opens on the current event, with its booking code and tickets one tap away, and reads the clock in the **trip's** timezone whatever the phone says. The layout borrows from Deutsche Bahn Navigator's *Travel Companion*.

<p>
<img src="docs/img/timeline.png" width="260" alt="Timeline on a phone: the running train is open with 1 h 17 min left, a warning, the station and a booking code; a date rail runs down the right edge">
<img src="docs/img/overview.png" width="260" alt="Overview sheet: today's events in order, the train drawn as departure and arrival, a gold line marking 11:40, later days folded">
<img src="docs/img/phrases.png" width="260" alt="Spanish sheet: the current place in large type, the next stop with show-the-driver and navigate buttons, and phrases for catching a train">
</p>

Screenshots are from the built-in demo trip: invented bookings, `ABC123` and all. The interface is in Traditional Chinese.

## What is on the screen

- **The timeline** scrolls like any page. The current event starts open and says how long is left. Tap any card to open or close it in place.
- **A card** holds what you need on the spot: warnings (visible even when the card is closed), start and end times, a Google Maps link, the booking code in large type, and ticket files.
- **Bottom bar:** 現在 (back to now, gold when you have scrolled away), 總覽 (overview), 導航 (directions to the current event), 住宿 (tonight's address, big enough to show a driver), 西文 (Spanish).
- **Date rail** on the right: one cell per day, shaded once it has passed, 現 for today.
- **Overview** draws transport like a navigation app, folds past days, and can carry guide sections for lodging, food, local rules, budget and open items.
- **西文** follows the timeline: the current place, the next stop, and phrases for arriving, being there and leaving. Outside Spain it stays shut.
- **Evenings:** after the day's last event, the next morning's card lists what to prepare tonight.
- **Tickets** open in an in-app viewer with back and download buttons. Name a file `<short name> <MM-DD> <details>.pdf`, such as `ALL 12-26 return tickets.pdf`, and the button shows just the short name (up to 6 characters).

Every event stores local time plus an IANA zone, and the order comes from the absolute instant, so a flight home across three zones sorts correctly.

With no signal the app still opens and shows the last itinerary it fetched. Ticket files need a connection.

## Who gets in

```mermaid
flowchart LR
  G["passkey gate"] -->|signed header| A["tripcompanion"]
  I["invite link<br/>(Tailscale Funnel)"] -->|label| A
  P["PIN API"] -->|cookie| A
  C["claude.ai connector"] -->|"read, propose"| A
```

**The web page has no PIN screen.** It was removed on 2026-12-17; my install had been behind a passkey gate since 2026-12-10. A browser now signs in through that gate (a reverse proxy that adds a signed `X-HGN-Gate` header) or through an [invite link](deploy/funnel.md). A PIN is still required at startup and still works over the API, which is how the local quick start below gets you in.

Owners edit directly. Everyone else can only file a suggestion, which an owner approves or rejects. Set `TRIPCOMPANION_OWNER_LABELS` to say who the owners are; if it is empty, everyone who signs in through the gate or PIN is one. Family members can also ask Claude about the trip through [a connector](docs/mcp.md) that can read the trip and file suggestions, but cannot edit it.

## Run it

```bash
git clone https://github.com/Hydr0neFN/tripcompanion-app && cd tripcompanion-app
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt  # Windows: .venv\Scripts\python
.venv/bin/python selfcheck.py                            # ends with SELFCHECK: PASS
TRIPCOMPANION_PIN=1234 TC_DEBUG_NOW=1 .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8101
```

Open <http://127.0.0.1:8101/?debug_now=2027-12-26T11:40>. Without a gate you will land on a "Not Found" page. In that tab's developer console, sign in once with the PIN:

```js
fetch('/api/auth', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{"pin":"1234"}'})
  .then(() => location = '/?debug_now=2027-12-26T11:40')
```

`debug_now` pretends it is that moment (trip time unless you give an offset), so you can walk through a trip that has not happened. The server ignores it unless `TC_DEBUG_NOW=1`. In the demo, try `2027-12-26T11:40` (on a train), `2027-12-31T11:30` (errands on New Year's Eve) and `2028-01-03T14:30` (a layover in Istanbul).

## Your own trip

`app/seed.py` holds a fictional demo: 58 events across 3 timezones. Either edit it, or put an `app/seed_local.py` beside it with the same `EVENTS` list and `seed()` function. That file takes priority and is gitignored, so real bookings never reach a commit. `sample-itinerary.html` shows the source format.

The database (`data/tripcompanion.db`) is seeded only when it is empty; delete `data/` to reseed. `selfcheck.py` checks rules that any itinerary should pass (time never runs backwards at a timezone change, zones and categories are valid, no event lasts over 24 hours), so it stays useful after you replace the data.

## Live data

With `TC_LIVE=1` (the default) a background thread polls public feeds:

- **Renfe train delays** for events whose service number looks like `AVE 02151`: every 60 s from 2 h before departure to 30 min after arrival. A delay older than 10 minutes is not shown.
- **Weather** from Open-Meteo, hourly.
- **Weather warnings** from MeteoAlarm, every 30 minutes, for today and tomorrow, yellow or higher.

Weather and warnings need `data/weather_places.json`, one place per date, in the shape of [weather_places.example.json](weather_places.example.json). It stays out of git because it gives away the route. A failed request keeps the last value and shows no error.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TRIPCOMPANION_PIN` | none; startup fails without it or with `CHANGEME` | Shared secret for the PIN API. Changing it signs every device out. |
| `TRIPCOMPANION_TITLE` | `旅程夥伴` | Name in the header and browser tab |
| `TRIPCOMPANION_TZ` | `Europe/Madrid` | The trip's timezone |
| `TRIPCOMPANION_OWNER_LABELS` | empty | Comma-separated gate or invite labels that may edit |
| `TRIPCOMPANION_GATE_KEY_FILE`, `TRIPCOMPANION_GATE_KEY` | unset | HMAC key for the gate header ([format](docs/deploy.md#passkey-gate)) |
| `TRIPCOMPANION_MCP_HOST` | unset (connector off) | Hostname that serves the connector |
| `TRIPCOMPANION_PUBLIC_HOST` | set in `app/main.py`; override it | Hostname used in the connector's card links |
| `TC_LIVE` | `1` | `0` turns off all polling |
| `TC_WEATHER_PLACES` | `data/weather_places.json` | Where the place list lives |
| `TC_RENFE_URL` | Renfe's GTFS-RT feed | Point at a relay if your network cannot reach Renfe |
| `TC_DEBUG_NOW` | off | `1` enables `?debug_now=` |

Hosting it (systemd, tunnel, gate, invite links) is in [docs/deploy.md](docs/deploy.md).

## Why scrolling does so little

The first version locked one card to an anchor line and opened it for you. A short swipe sprang back to where it started, and the page kept moving after every release. All of that was removed on 2026-12-21: scrolling now belongs to the browser, and cards change height only when you tap or jump. The rules the code has to keep are in [docs/scroll.md](docs/scroll.md).

## Limits

- Scrolling was tried with emulated touch in Chromium and with desktop WebKit. No automated test runs on a real iPhone.
- Run one worker. Rate-limit counters live in process memory.
- The Python tests (`test_*.py`) need `pip install -r requirements-dev.txt`; run them with `python -m unittest` on Linux or macOS.

## License

MIT, see [LICENSE](LICENSE). Live data: Renfe, Open-Meteo, MeteoAlarm.
