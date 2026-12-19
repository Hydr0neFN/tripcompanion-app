# -*- coding: utf-8 -*-
"""Live data for the timeline: Renfe train delays, Open-Meteo forecast, MeteoAlarm warnings.

One background thread polls three public feeds and keeps the last good value in memory;
/api/state hands a copy to the phone. Nothing here may block a request or crash the app:
every network or parse error is logged on one line and the previous value stays.

TC_LIVE=0 turns all polling off (tests, selfcheck, offline work).

Sources (all free, no key):
  * Renfe GTFS-RT trip updates (JSON, CC BY 4.0, refreshed about every 30 s)
  * Open-Meteo forecast API (non-commercial, credit required)
  * MeteoAlarm Spain legacy Atom feed (CC BY 4.0 equivalent, credit required)
"""
import datetime
import json
import logging
import os
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import db

log = logging.getLogger("tripcompanion.live")

# The Renfe host drops connections from some regions; TC_RENFE_URL points the poller at a relay that serves the same JSON.
RENFE_URL = os.environ.get("TC_RENFE_URL") or "https://gtfsrt.renfe.com/trip_updates_LD.json"
OPENMETEO_URL = "https://api.open-meteo.com/v1/forecast"
METEOALARM_URL = "https://feeds.meteoalarm.org/feeds/meteoalarm-legacy-atom-spain"

HTTP_TIMEOUT = 10
MAX_BODY = 4 * 1024 * 1024
TRAIN_POLL_S = 60            # while a mapped train is inside its window
TRAIN_IDLE_S = 300           # otherwise: only look again whether a window has opened
TRAIN_LEAD_S = 2 * 3600      # window opens this long before departure ...
TRAIN_TAIL_S = 30 * 60       # ... and closes this long after arrival
DEFAULT_DUR = 90 * 60        # same default as the front end for an event without an end time
WEATHER_POLL_S = 3600
ALARM_POLL_S = 1800
RETRY_S = 600                # after a failed weather fetch / when there is nothing to do yet
FORECAST_DAYS = 16           # Open-Meteo horizon

# --------------------------------------------------------------------- Renfe

# "Avant 08292", "AVE 03063", "AVLO 06201", "Intercity 00190", "Alvia 04021" ...
RENFE_RE = re.compile(r"\b(?:ave|avant|avlo|alvia|intercity|euromed|regional|renfe|md|ld)\b\W*(\d{3,5})\b", re.I)
# Feed trip ids are <5-digit train number><1 variant digit><service date>, e.g. 0829212026-12-17.
# The variants are legs of one train and carry the same delay.
TRIP_ID_RE = re.compile(r"(\d{5})\d(\d{4}-\d\d-\d\d)")


def renfe_number(service_no: str) -> str | None:
    """'Avant 08292' -> '08292'; anything that is not a Renfe service -> None."""
    m = RENFE_RE.search(service_no or "")
    return m.group(1).zfill(5) if m else None


def map_events(events: list[dict]) -> dict[int, tuple[str, str]]:
    """event id -> (train number, local date) for every event the Renfe feed can describe.
    A leg='arrive' row is only the arrival half of a journey, so it is skipped."""
    out = {}
    for e in events:
        if e.get("category") == "transport" and e.get("leg") != "arrive":
            num = renfe_number(e.get("service_no", ""))
            if num:
                out[e["id"]] = (num, e["day_key"])
    return out


def parse_trip_updates(doc: dict) -> tuple[dict[tuple[str, str], int], int]:
    """GTFS-RT JSON -> ({(train number, date): delay seconds}, feed timestamp).
    Cancelled or added trips carry no delay and are left out."""
    out: dict[tuple[str, str], int] = {}
    for ent in doc.get("entity") or []:
        tu = ent.get("tripUpdate") or {}
        m = TRIP_ID_RE.fullmatch(str((tu.get("trip") or {}).get("tripId") or ""))
        if not m or tu.get("delay") is None:
            continue
        try:
            d = int(tu["delay"])
        except (TypeError, ValueError):
            continue
        key = (m.group(1), m.group(2))
        out[key] = max(out.get(key, d), d)       # variants should agree; if not, show the worse one
    try:
        ts = int((doc.get("header") or {}).get("timestamp") or 0)
    except (TypeError, ValueError):
        ts = 0
    return out, ts


def delay_status(delay_min: int) -> str:
    """Within a minute either way counts as on time."""
    if delay_min >= 2:
        return "late"
    if delay_min <= -2:
        return "early"
    return "ontime"


def train_value(delay_sec: int, ts: int) -> dict:
    m = int(round(delay_sec / 60))
    return {"delay_min": m, "updated_ts": ts, "status": delay_status(m)}


def train_window(e: dict) -> tuple[int, int]:
    end = e["end_ts"] if e.get("end_ts") is not None else e["start_ts"] + DEFAULT_DUR
    return e["start_ts"] - TRAIN_LEAD_S, end + TRAIN_TAIL_S


def trains_active(events: list[dict], now: float) -> bool:
    mapped = map_events(events)
    for e in events:
        if e["id"] in mapped:
            lo, hi = train_window(e)
            if lo <= now <= hi:
                return True
    return False


# ------------------------------------------------------------------- weather

def load_places() -> dict[str, dict]:
    """{date: {name, lat, lon, meteoalarm}} from the local file; missing or broken file -> {}."""
    path = os.environ.get("TC_WEATHER_PLACES") or str(db.DATA_DIR / "weather_places.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for day, p in (raw.items() if isinstance(raw, dict) else []):
        try:
            datetime.date.fromisoformat(day)
            out[day] = {"name": str(p["name"]), "lat": float(p["lat"]), "lon": float(p["lon"]),
                        "meteoalarm": str(p.get("meteoalarm") or "")}
        except (TypeError, KeyError, ValueError, AttributeError):
            continue
    return out


def openmeteo_url(lat: float, lon: float) -> str:
    return OPENMETEO_URL + "?" + urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": FORECAST_DAYS,
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
    }, safe=",")


def parse_openmeteo(doc: dict) -> dict[str, dict]:
    """Open-Meteo daily block -> {date: {code, tmax, tmin, pop}}. A day without a code or
    temperatures is dropped; a missing rain chance counts as 0."""
    d = doc.get("daily") or {}
    out = {}
    for i, day in enumerate(d.get("time") or []):
        try:
            code = d["weather_code"][i]
            tmax, tmin = d["temperature_2m_max"][i], d["temperature_2m_min"][i]
            pop = d["precipitation_probability_max"][i]
        except (KeyError, IndexError, TypeError):
            continue
        if code is None or tmax is None or tmin is None:
            continue
        out[day] = {"code": int(code), "tmax": float(tmax), "tmin": float(tmin), "pop": int(pop or 0)}
    return out


# --------------------------------------------------------------- MeteoAlarm

_NS = {"a": "http://www.w3.org/2005/Atom", "c": "urn:oasis:names:tc:emergency:cap:1.2"}
_LEVELS = {"yellow": 1, "orange": 2, "red": 3}
_SEVERITY = {"moderate": "yellow", "severe": "orange", "extreme": "red"}


def _fold(s: str) -> str:
    """Lower case, accents removed: 'Málaga' and 'malaga' are the same area."""
    return "".join(c for c in unicodedata.normalize("NFKD", s.casefold()) if not unicodedata.combining(c))


def _dt(s: str | None) -> datetime.datetime | None:
    try:
        d = datetime.datetime.fromisoformat((s or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)


def parse_meteoalarm(text: str) -> list[dict]:
    """Atom feed -> one dict per entry at yellow level or above:
    {area, level, title, onset (aware dt), expires (aware dt)}."""
    out = []
    root = ET.fromstring(text)
    for en in root.findall("a:entry", _NS):
        def txt(path):
            n = en.find(path, _NS)
            return (n.text or "").strip() if n is not None and n.text else ""
        title = txt("a:title")
        first = title.split(" ", 1)[0].lower()
        level = first if first in _LEVELS else _SEVERITY.get(txt("c:severity").lower())
        onset, expires = _dt(txt("c:onset")), _dt(txt("c:expires"))
        if level not in _LEVELS or not onset or not expires or txt("c:status") not in ("", "Actual"):
            continue
        out.append({"area": txt("c:areaDesc"), "level": level, "title": title,
                    "onset": onset, "expires": expires})
    return out


def warnings_for_date(entries: list[dict], day: str, match: str, tz) -> list[dict]:
    """Warnings whose area contains `match` and whose window overlaps the local date `day`,
    worst first. Output carries ISO strings, ready for JSON."""
    if not match:
        return []
    d0 = datetime.datetime.combine(datetime.date.fromisoformat(day), datetime.time.min, tzinfo=tz)
    d1 = d0 + datetime.timedelta(days=1)
    key, seen, hits = _fold(match), set(), []
    for w in entries:
        if key in _fold(w["area"]) and w["onset"] < d1 and w["expires"] > d0:
            sig = (w["title"], w["onset"], w["expires"])
            if sig not in seen:
                seen.add(sig)
                hits.append(w)
    hits.sort(key=lambda w: (-_LEVELS[w["level"]], w["onset"]))
    return [{"level": w["level"], "title": w["title"], "onset": w["onset"].isoformat(),
             "expires": w["expires"].isoformat()} for w in hits]


# ----------------------------------------------------------- shared state

_lock = threading.Lock()
_trains: dict[int, dict] = {}
_days: dict[str, dict] = {}
_warnings: dict[str, list] = {}
_alarms_ts: int = 0
_alarms_dates: set[str] = set()


def snapshot() -> dict:
    """The 'live' block of /api/state."""
    with _lock:
        return {"trains": {str(k): dict(v) for k, v in _trains.items()},
                "weather": {"days": {k: dict(v) for k, v in _days.items()},
                            "warnings": {k: [dict(w) for w in v] for k, v in _warnings.items()}}}


def alarms_meta() -> tuple[int, set[str]]:
    """Last successful MeteoAlarm poll timestamp and covered dates."""
    with _lock:
        return _alarms_ts, set(_alarms_dates)


def reset() -> None:
    global _alarms_ts
    with _lock:
        _trains.clear()
        _days.clear()
        _warnings.clear()
        _alarms_ts = 0
        _alarms_dates.clear()


# ----------------------------------------------------------------- poller

def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "tripcompanion/1.0"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return r.read(MAX_BODY)


def poll_trains(events: list[dict], now: float) -> int:
    """Seconds until the next call."""
    mapped = map_events(events)
    if not trains_active(events, now):
        return TRAIN_IDLE_S
    try:
        delays, ts = parse_trip_updates(json.loads(fetch(RENFE_URL)))
    except Exception as ex:                       # network, HTTP, JSON: keep the last value
        log.warning("renfe poll failed: %s", ex)
        return TRAIN_POLL_S
    ts = ts or int(now)
    with _lock:
        for eid, key in mapped.items():
            if key in delays:
                _trains[eid] = train_value(delays[key], ts)
        for eid in [k for k in _trains if k not in mapped]:
            del _trains[eid]
    return TRAIN_POLL_S


def poll_weather(today: datetime.date) -> int:
    last = today + datetime.timedelta(days=FORECAST_DAYS - 1)
    want = {d: p for d, p in load_places().items() if today <= datetime.date.fromisoformat(d) <= last}
    if not want:
        with _lock:
            _days.clear()
        return RETRY_S
    by_coord: dict[tuple[float, float], list[str]] = {}
    for d, p in want.items():
        by_coord.setdefault((p["lat"], p["lon"]), []).append(d)
    ok = True
    for (lat, lon), dates in by_coord.items():
        try:
            fc = parse_openmeteo(json.loads(fetch(openmeteo_url(lat, lon))))
        except Exception as ex:
            log.warning("open-meteo poll failed: %s", ex)
            ok = False
            continue
        now = int(time.time())
        with _lock:
            for d in dates:
                if d in fc:
                    _days[d] = {"place": want[d]["name"], **fc[d], "updated_ts": now}
    with _lock:
        for d in [k for k in _days if k not in want]:
            del _days[d]
    return WEATHER_POLL_S if ok else RETRY_S


def poll_alarms(today: datetime.date, tz) -> int:
    dates = {}
    for d, p in load_places().items():
        if p["meteoalarm"] and datetime.date.fromisoformat(d) in (today, today + datetime.timedelta(days=1)):
            dates[d] = p["meteoalarm"]
    if not dates:
        with _lock:
            _warnings.clear()
        return RETRY_S
    try:
        entries = parse_meteoalarm(fetch(METEOALARM_URL).decode("utf-8"))
    except Exception as ex:
        log.warning("meteoalarm poll failed: %s", ex)
        return 300
    found = {d: w for d, m in dates.items() if (w := warnings_for_date(entries, d, m, tz))}
    global _alarms_ts
    with _lock:
        _warnings.clear()
        _warnings.update(found)
        _alarms_ts = int(time.time())
        _alarms_dates.clear()
        _alarms_dates.update(dates.keys())
    return ALARM_POLL_S


_stop = threading.Event()
_thread: threading.Thread | None = None


def enabled() -> bool:
    return os.environ.get("TC_LIVE", "1") == "1"


def _run(get_events, tz) -> None:
    due = {"trains": 0.0, "weather": 0.0, "alarms": 0.0}
    while not _stop.is_set():
        now = time.time()
        today = datetime.datetime.now(tz).date()
        for name, fn in (("trains", lambda: poll_trains(get_events(), now)),
                         ("weather", lambda: poll_weather(today)),
                         ("alarms", lambda: poll_alarms(today, tz))):
            if due[name] <= now:
                try:
                    due[name] = time.time() + fn()
                except Exception as ex:              # never let the loop die
                    log.warning("live %s step failed: %s", name, ex)
                    due[name] = time.time() + RETRY_S
        _stop.wait(max(1.0, min(60.0, min(due.values()) - time.time())))


def start(get_events, tz) -> bool:
    """Start the poller thread. get_events() -> list of event dicts (as in /api/state)."""
    global _thread
    if not enabled():
        return False
    if _thread is not None and _thread.is_alive():
        return True
    _stop.clear()
    _thread = threading.Thread(target=_run, args=(get_events, tz), name="tc-live", daemon=True)
    _thread.start()
    return True


def stop() -> None:
    global _thread
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=2)
        _thread = None
