# -*- coding: utf-8 -*-
"""Tests for app/live.py (train delays, weather, warnings). No network: the fetch layer is mocked.

Fixtures in tests/fixtures/ are trimmed copies of the real feeds (2026-12-17)."""
import datetime
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

os.environ["TC_LIVE"] = "0"
os.environ.setdefault("TRIPCOMPANION_PIN", "1234")

from app import live

FIX = pathlib.Path(__file__).resolve().parent / "tests" / "fixtures"
MADRID = ZoneInfo("Europe/Madrid")


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def ev(eid, service_no="", day="2026-12-17", start=1797500000, end=1797510000, cat="transport", leg=""):
    return {"id": eid, "category": cat, "leg": leg, "service_no": service_no, "day_key": day,
            "start_ts": start, "end_ts": end}


class RenfeMapping(unittest.TestCase):
    def test_service_numbers(self):
        self.assertEqual(live.renfe_number("Avant 08292"), "08292")
        self.assertEqual(live.renfe_number("AVE 03063"), "03063")
        self.assertEqual(live.renfe_number("avlo 2137"), "02137")
        self.assertEqual(live.renfe_number("Alvia 04021"), "04021")
        self.assertEqual(live.renfe_number("Intercity 00190"), "00190")
        for other in ("", "TK1852", "IRYO 6123", "Avant", "Alvia"):
            self.assertIsNone(live.renfe_number(other), other)

    def test_map_events(self):
        events = [ev(1, "Avant 08292"), ev(2, "TK1852"), ev(3, "AVE 03063", leg="arrive"),
                  ev(4, "AVE 03063", cat="sight"), ev(5, "AVE 03063", leg="depart", day="2026-12-27")]
        self.assertEqual(live.map_events(events), {1: ("08292", "2026-12-17"), 5: ("03063", "2026-12-27")})


class FeedParsing(unittest.TestCase):
    def setUp(self):
        self.delays, self.ts = live.parse_trip_updates(json.loads(fixture("renfe_trip_updates.json")))

    def test_keys_and_delays(self):
        self.assertEqual(self.ts, 1797520872)
        self.assertEqual(self.delays[("02137", "2026-12-17")], 1500)
        self.assertEqual(self.delays[("02151", "2026-12-17")], 720)
        self.assertEqual(self.delays[("00437", "2026-12-17")], -360)
        self.assertEqual(self.delays[("05951", "2026-12-16")], 720)

    def test_variants_collapse_to_one_train(self):
        self.assertEqual(self.delays[("01460", "2026-12-17")], 600)      # three trip ids in the real feed
        self.assertEqual(len(self.delays), 5)

    def test_cancelled_and_added_trips_have_no_value(self):
        self.assertNotIn(("05092", "2026-12-16"), self.delays)
        self.assertFalse(any(k[0].startswith("SPEC") for k in self.delays))

    def test_event_matches_feed_on_number_and_date(self):
        key = live.map_events([ev(7, "AVLO 02137")])[7]
        self.assertIn(key, self.delays)
        self.assertNotIn(live.map_events([ev(7, "AVLO 02137", day="2026-12-18")])[7], self.delays)

    def test_garbage_is_survivable(self):
        self.assertEqual(live.parse_trip_updates({}), ({}, 0))
        self.assertEqual(live.parse_trip_updates({"entity": [{"tripUpdate": {"trip": {"tripId": "x"}}}]}), ({}, 0))


class DelayStatus(unittest.TestCase):
    def test_status(self):
        self.assertEqual(live.delay_status(0), "ontime")
        self.assertEqual(live.delay_status(1), "ontime")
        self.assertEqual(live.delay_status(-1), "ontime")
        self.assertEqual(live.delay_status(2), "late")
        self.assertEqual(live.delay_status(-2), "early")

    def test_value(self):
        self.assertEqual(live.train_value(600, 5), {"delay_min": 10, "updated_ts": 5, "status": "late"})
        self.assertEqual(live.train_value(-360, 5)["status"], "early")
        self.assertEqual(live.train_value(-360, 5)["delay_min"], -6)
        self.assertEqual(live.train_value(60, 5)["status"], "ontime")


class Poller(unittest.TestCase):
    def setUp(self):
        live.reset()
        self.start = 1797520872 + 3600          # departs in one hour of feed time
        self.events = [ev(1, "AVLO 02137", start=self.start, end=self.start + 7200)]

    def test_window(self):
        e = self.events
        self.assertFalse(live.trains_active(e, self.start - 7200 - 1))
        self.assertTrue(live.trains_active(e, self.start - 7200))
        self.assertTrue(live.trains_active(e, self.start + 7200 + 1800))
        self.assertFalse(live.trains_active(e, self.start + 7200 + 1801))
        self.assertFalse(live.trains_active([ev(2, "TK1852", start=self.start)], self.start))

    def test_idle_does_not_fetch(self):
        with patch.object(live, "fetch", side_effect=AssertionError("must not fetch")):
            self.assertEqual(live.poll_trains(self.events, self.start - 86400), live.TRAIN_IDLE_S)

    def test_poll_fills_state_and_keeps_last_value_on_error(self):
        body = fixture("renfe_trip_updates.json").encode()
        with patch.object(live, "fetch", return_value=body):
            self.assertEqual(live.poll_trains(self.events, self.start - 600), live.TRAIN_POLL_S)
        self.assertEqual(live.snapshot()["trains"], {"1": {"delay_min": 25, "updated_ts": 1797520872, "status": "late"}})
        with patch.object(live, "fetch", side_effect=OSError("down")):
            self.assertEqual(live.poll_trains(self.events, self.start - 600), live.TRAIN_POLL_S)
        self.assertEqual(live.snapshot()["trains"]["1"]["delay_min"], 25)
        with patch.object(live, "fetch", return_value=b"not json"):
            live.poll_trains(self.events, self.start - 600)
        self.assertIn("1", live.snapshot()["trains"])

    def test_deleted_event_is_dropped(self):
        body = fixture("renfe_trip_updates.json").encode()
        with patch.object(live, "fetch", return_value=body):
            live.poll_trains(self.events, self.start - 600)
            live.poll_trains([ev(9, "AVE 02151", start=self.start, end=self.start + 3600)], self.start - 600)
        self.assertEqual(list(live.snapshot()["trains"]), ["9"])

    def test_disabled_poller_starts_nothing(self):
        with patch.dict(os.environ, {"TC_LIVE": "0"}):
            self.assertFalse(live.enabled())
            self.assertFalse(live.start(lambda: [], MADRID))
            self.assertIsNone(live._thread)

    def test_enabled_poller_starts_and_stops_cleanly(self):
        with patch.dict(os.environ, {"TC_LIVE": "1"}), \
                patch.object(live, "fetch", side_effect=AssertionError("no network in tests")), \
                patch.dict(os.environ, {"TC_WEATHER_PLACES": str(FIX / "does-not-exist.json")}):
            self.assertTrue(live.start(lambda: [], MADRID))
            self.assertTrue(live._thread.is_alive())
            live.stop()
            self.assertIsNone(live._thread)


class Weather(unittest.TestCase):
    def test_openmeteo_parse(self):
        days = live.parse_openmeteo(json.loads(fixture("openmeteo_madrid.json")))
        self.assertEqual(len(days), 16)
        self.assertEqual(days["2026-12-17"], {"code": 63, "tmax": 11.1, "tmin": 5.5, "pop": 100})
        self.assertEqual(days["2026-12-20"]["code"], 3)

    def test_openmeteo_missing_values(self):
        doc = {"daily": {"time": ["a", "b", "c"], "weather_code": [1, None, 2],
                         "temperature_2m_max": [5, 6, 7], "temperature_2m_min": [1, 2, 3],
                         "precipitation_probability_max": [None, 5, 9]}}
        self.assertEqual(live.parse_openmeteo(doc), {"a": {"code": 1, "tmax": 5.0, "tmin": 1.0, "pop": 0},
                                                     "c": {"code": 2, "tmax": 7.0, "tmin": 3.0, "pop": 9}})
        self.assertEqual(live.parse_openmeteo({}), {})

    def test_places_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = pathlib.Path(tmp) / "p.json"
            f.write_text(json.dumps({
                "2026-12-20": {"name": "A", "lat": 1, "lon": 2, "meteoalarm": "Madrid"},
                "2026-12-21": {"name": "B", "lat": "x", "lon": 2},
                "bad-date": {"name": "C", "lat": 1, "lon": 2},
                "2026-12-22": {"name": "D", "lat": 3, "lon": 4}}), encoding="utf-8")
            with patch.dict(os.environ, {"TC_WEATHER_PLACES": str(f)}):
                self.assertEqual(live.load_places(), {
                    "2026-12-20": {"name": "A", "lat": 1.0, "lon": 2.0, "meteoalarm": "Madrid"},
                    "2026-12-22": {"name": "D", "lat": 3.0, "lon": 4.0, "meteoalarm": ""}})
            with patch.dict(os.environ, {"TC_WEATHER_PLACES": str(f) + ".missing"}):
                self.assertEqual(live.load_places(), {})

    def test_example_file_is_valid(self):
        with patch.dict(os.environ, {"TC_WEATHER_PLACES": str(pathlib.Path(__file__).parent / "weather_places.example.json")}):
            self.assertEqual(len(live.load_places()), 2)

    def test_poll_weather_stores_only_wanted_dates(self):
        live.reset()
        places = {"2026-12-18": {"name": "Alpha", "lat": 40.4, "lon": -3.7, "meteoalarm": ""},
                  "2026-12-19": {"name": "Alpha", "lat": 40.4, "lon": -3.7, "meteoalarm": ""},
                  "2027-03-01": {"name": "Far", "lat": 1.0, "lon": 1.0, "meteoalarm": ""}}
        urls = []

        def fake(url):
            urls.append(url)
            return fixture("openmeteo_madrid.json").encode()
        with patch.object(live, "load_places", return_value=places), patch.object(live, "fetch", fake):
            nxt = live.poll_weather(datetime.date(2026, 12, 17))
        self.assertEqual(nxt, live.WEATHER_POLL_S)
        self.assertEqual(len(urls), 1)                    # one request per distinct coordinate; far date skipped
        days = live.snapshot()["weather"]["days"]
        self.assertEqual(sorted(days), ["2026-12-18", "2026-12-19"])
        self.assertEqual({k: days["2026-12-18"][k] for k in ("place", "code", "tmax", "tmin", "pop")},
                         {"place": "Alpha", "code": 61, "tmax": 10.3, "tmin": 6.0, "pop": 93})
        self.assertIn("updated_ts", days["2026-12-18"])
        with patch.object(live, "load_places", return_value=places), patch.object(live, "fetch", side_effect=OSError("x")):
            self.assertEqual(live.poll_weather(datetime.date(2026, 12, 17)), live.RETRY_S)
        self.assertEqual(sorted(live.snapshot()["weather"]["days"]), ["2026-12-18", "2026-12-19"])


class Alarms(unittest.TestCase):
    def setUp(self):
        self.entries = live.parse_meteoalarm(fixture("meteoalarm_spain.xml"))

    def test_parse(self):
        self.assertEqual(len(self.entries), 10)
        self.assertEqual({e["level"] for e in self.entries}, {"yellow", "orange"})
        madrid = [e for e in self.entries if e["area"] == "Sierra de Madrid"][0]
        self.assertEqual(madrid["title"], "Yellow Snow-ice Warning issued for Spain - Sierra de Madrid")
        self.assertEqual(madrid["onset"], datetime.datetime(2026, 12, 17, 23, 0, tzinfo=datetime.timezone.utc))

    def test_area_and_date_filter(self):
        got = live.warnings_for_date(self.entries, "2026-12-17", "barcelona", MADRID)
        self.assertEqual(sorted(w["title"].rsplit(" - ", 1)[1] for w in got), ["Litoral de Barcelona", "Prelitoral de Barcelona"])
        self.assertEqual(got[0]["level"], "yellow")
        self.assertEqual(sorted(got[0]), ["expires", "level", "onset", "title"])
        self.assertEqual(live.warnings_for_date(self.entries, "2026-12-18", "Barcelona", MADRID), [])

    def test_window_is_local_time(self):
        # 23:00Z on 12-17 is midnight in Madrid: the Sierra de Madrid warning belongs to 12-18, not 12-17
        self.assertEqual(live.warnings_for_date(self.entries, "2026-12-17", "Madrid", MADRID), [])
        self.assertEqual(len(live.warnings_for_date(self.entries, "2026-12-18", "Madrid", MADRID)), 1)

    def test_worst_first_and_dedupe(self):
        got = live.warnings_for_date(self.entries + self.entries, "2026-12-18", "Coruña", MADRID)
        self.assertEqual([w["level"] for w in got], ["orange", "yellow"])   # worst first; doubled input deduplicated

    def test_accent_and_case_insensitive_and_empty_match(self):
        self.assertEqual(len(live.warnings_for_date(self.entries, "2026-12-18", "a coruna", MADRID)), 2)
        self.assertEqual(live.warnings_for_date(self.entries, "2026-12-18", "", MADRID), [])

    def test_no_warning_outside_window(self):
        self.assertEqual(live.warnings_for_date(self.entries, "2026-12-20", "Madrid", MADRID), [])

    def test_poll_alarms(self):
        live.reset()
        places = {"2026-12-17": {"name": "x", "lat": 1, "lon": 1, "meteoalarm": "Barcelona"},
                  "2026-12-18": {"name": "x", "lat": 1, "lon": 1, "meteoalarm": "Madrid"},
                  "2026-12-19": {"name": "x", "lat": 1, "lon": 1, "meteoalarm": "Madrid"},     # too far ahead
                  }
        with patch.object(live, "load_places", return_value=places), \
                patch.object(live, "fetch", return_value=fixture("meteoalarm_spain.xml").encode()):
            self.assertEqual(live.poll_alarms(datetime.date(2026, 12, 17), MADRID), live.ALARM_POLL_S)
        w = live.snapshot()["weather"]["warnings"]
        self.assertEqual(sorted(w), ["2026-12-17", "2026-12-18"])
        with patch.object(live, "load_places", return_value=places), patch.object(live, "fetch", side_effect=OSError("x")):
            live.poll_alarms(datetime.date(2026, 12, 17), MADRID)
        self.assertEqual(sorted(live.snapshot()["weather"]["warnings"]), ["2026-12-17", "2026-12-18"])   # kept


class StateEndpoint(unittest.TestCase):
    def test_state_has_live_block(self):
        from fastapi.testclient import TestClient
        from app import db, main
        tmp = tempfile.TemporaryDirectory()
        orig = (db.DATA_DIR, db.DB_PATH, db.ATTACH_DIR)
        db.DATA_DIR = pathlib.Path(tmp.name) / "data"
        db.DB_PATH = db.DATA_DIR / "tripcompanion.db"
        db.ATTACH_DIR = db.DATA_DIR / "attachments"
        pin, pin_len = main.EDIT_PIN, main.PIN_LEN
        main.EDIT_PIN, main.PIN_LEN = "1234", 4
        live.reset()
        try:
            with TestClient(main.app) as c:
                self.assertEqual(c.post("/api/auth", json={"pin": "1234"}).status_code, 200)
                d = c.get("/api/state").json()
                self.assertEqual(d["live"], {"trains": {}, "weather": {"days": {}, "warnings": {}}})
                self.assertIsNone(live._thread)           # TC_LIVE=0: nothing running
        finally:
            main.EDIT_PIN, main.PIN_LEN = pin, pin_len
            db.DATA_DIR, db.DB_PATH, db.ATTACH_DIR = orig
            try:
                tmp.cleanup()
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
