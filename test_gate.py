# -*- coding: utf-8 -*-
"""Tests for X-HGN-Gate header verification and fallback PIN flow."""
import base64
import hashlib
import hmac
import os
import pathlib
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("TRIPCOMPANION_PIN", "1234")

try:
    import python_multipart  # noqa: F401
    HAS_MULTIPART = True
except ImportError:
    HAS_MULTIPART = False
    import fastapi.dependencies.utils as _fdu
    _orig_ensure_mp = _fdu.ensure_multipart_is_installed
    _fdu.ensure_multipart_is_installed = lambda: None

from fastapi.testclient import TestClient

from app import db, main

if not HAS_MULTIPART:
    _fdu.ensure_multipart_is_installed = _orig_ensure_mp


def make_gate_header(
    key_hex: str,
    label: str | bytes = "Alice",
    ts: int | None = None,
    site: str = "trip",
    ver: str = "v1",
    b64_override: str | None = None,
    sig_override: str | None = None,
) -> str:
    if ts is None:
        ts = int(time.time())
    if b64_override is not None:
        b64_label = b64_override
    else:
        raw = label.encode("utf-8") if isinstance(label, str) else label
        b64_label = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    payload = f"{ver}.{ts}.{site}.{b64_label}"
    sig = sig_override if sig_override is not None else hmac.new(
        bytes.fromhex(key_hex), payload.encode("ascii"), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


class GateAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp_path = pathlib.Path(cls._tmp.name)
        cls._orig_paths = (db.DATA_DIR, db.DB_PATH, db.ATTACH_DIR)
        db.DATA_DIR = tmp_path / "data"
        db.DB_PATH = db.DATA_DIR / "tripcompanion.db"
        db.ATTACH_DIR = db.DATA_DIR / "attachments"

        cls._orig_pin = main.EDIT_PIN
        cls._orig_pin_len = main.PIN_LEN
        if not main.EDIT_PIN or main.EDIT_PIN == "CHANGEME":
            main.EDIT_PIN = "1234"
            main.PIN_LEN = 4

        cls._cm = TestClient(main.app)
        cls.client = cls._cm.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._cm.__exit__(None, None, None)
        main.EDIT_PIN = cls._orig_pin
        main.PIN_LEN = cls._orig_pin_len
        db.DATA_DIR, db.DB_PATH, db.ATTACH_DIR = cls._orig_paths
        cls._tmp.cleanup()

    def setUp(self):
        self._saved_env = {
            k: os.environ.get(k)
            for k in ("TRIPCOMPANION_GATE_KEY", "TRIPCOMPANION_GATE_KEY_FILE")
        }
        self.key_hex = "0123456789abcdef" * 4
        os.environ["TRIPCOMPANION_GATE_KEY"] = self.key_hex
        os.environ.pop("TRIPCOMPANION_GATE_KEY_FILE", None)
        self.client.cookies.clear()
        main._PIN_FAILS.clear()
        main._GLOBAL_FAILS.clear()

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_valid_header_unlocks_without_cookie(self):
        hdr = make_gate_header(self.key_hex, label="媽媽")
        r = self.client.get("/api/auth", headers={"X-HGN-Gate": hdr})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"authed": True, "gate": True, "user": "媽媽", "pin_len": 4, "owner": True})
        self.assertNotIn("tc_session", r.headers.get("set-cookie", ""))

        r = self.client.get("/api/state", headers={"X-HGN-Gate": hdr})
        self.assertEqual(r.status_code, 200)
        self.assertGreater(len(r.json()["events"]), 0)
        self.assertNotIn("tc_session", r.headers.get("set-cookie", ""))
        event_id = r.json()["events"][0]["id"]

        r = self.client.post(
            "/api/night_prep",
            headers={"X-HGN-Gate": hdr},
            json={"target_date": "2027-12-20", "title": "收護照"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("tc_session", r.headers.get("set-cookie", ""))

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        if HAS_MULTIPART:
            up = self.client.post(
                f"/api/events/{event_id}/attachments",
                headers={"X-HGN-Gate": hdr},
                files={"file": ("ticket.png", png_bytes, "image/png")},
            )
            self.assertEqual(up.status_code, 200)
            stored_url = up.json()["url"].split("?", 1)[0]
        else:
            stored_name = "0123456789abcdef0123456789abcdef.png"
            (db.ATTACH_DIR / stored_name).write_bytes(png_bytes)
            con = db.connect()
            try:
                con.execute(
                    "INSERT INTO attachments(event_id, stored_name, orig_name, mime, size) "
                    "VALUES(?,?,?,?,?)",
                    (event_id, stored_name, "ticket.png", "image/png", len(png_bytes)),
                )
                con.commit()
            finally:
                con.close()
            stored_url = f"/files/{stored_name}"

        dl = self.client.get(stored_url, headers={"X-HGN-Gate": hdr})
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.content, png_bytes)

        unauth_dl = self.client.get(stored_url)
        self.assertEqual(unauth_dl.status_code, 401)

        # Index HTML renders; the header no longer carries a gate user name or logout button
        idx = self.client.get("/", headers={"X-HGN-Gate": hdr})
        self.assertEqual(idx.status_code, 200)
        self.assertNotIn("gateLogout", idx.text)

    def test_valid_header_with_key_file(self):
        os.environ.pop("TRIPCOMPANION_GATE_KEY", None)
        key_file = pathlib.Path(self._tmp.name) / "gate.key"
        key_file.write_text(f"  {self.key_hex}  \nignored second line\n", encoding="utf-8")
        os.environ["TRIPCOMPANION_GATE_KEY_FILE"] = str(key_file)

        hdr = make_gate_header(self.key_hex, label="Bob")
        r = self.client.get("/api/auth", headers={"X-HGN-Gate": hdr})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["authed"])
        self.assertTrue(r.json()["gate"])
        self.assertEqual(r.json()["user"], "Bob")

    def test_shared_gate_vector(self):
        os.environ["TRIPCOMPANION_GATE_KEY"] = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
        payload = "v1.1800000000.trip.QWxpY2U"
        sig = "610123629ace863e5413ff77f33263abe332110ac0b794b2baf41db01b017654"
        with patch.object(main.time, "time", return_value=1800000000):
            r = self.client.get("/api/auth", headers={"X-HGN-Gate": f"{payload}.{sig}"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"authed": True, "gate": True, "user": "Alice", "pin_len": main.PIN_LEN, "owner": True})

    def test_non_ascii_header_fields_fall_back_to_pin(self):
        now = 1800000000
        hdr = make_gate_header(self.key_hex, ts=now)
        bad_ts = hdr.replace(f".{now}.", ".\xb2.", 1)
        bad_sig = hdr[:-1] + "\xb2"
        with patch.object(main.time, "time", return_value=now):
            for field, bad_hdr in (("timestamp", bad_ts), ("signature", bad_sig)):
                with self.subTest(field=field):
                    r = self.client.get("/api/state", headers=[(b"X-HGN-Gate", bad_hdr.encode("latin-1"))])
                    self.assertEqual(r.status_code, 401)

    def test_wrong_hmac_ignored(self):
        hdr = make_gate_header(self.key_hex, sig_override="0" * 64)
        self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": hdr}).json()["authed"])
        self.assertEqual(self.client.get("/api/state", headers={"X-HGN-Gate": hdr}).status_code, 401)

    def test_wrong_site_ignored(self):
        hdr = make_gate_header(self.key_hex, site="home")
        self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": hdr}).json()["authed"])
        self.assertEqual(self.client.get("/api/state", headers={"X-HGN-Gate": hdr}).status_code, 401)

    def test_timestamp_window(self):
        now = 1_750_000_000.0
        with patch.object(main.time, "time", return_value=now):
            old_hdr = make_gate_header(self.key_hex, ts=int(now) - 301)
            self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": old_hdr}).json()["authed"])
            self.assertEqual(self.client.get("/api/state", headers={"X-HGN-Gate": old_hdr}).status_code, 401)

            fut_hdr = make_gate_header(self.key_hex, ts=int(now) + 301)
            self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": fut_hdr}).json()["authed"])
            self.assertEqual(self.client.get("/api/state", headers={"X-HGN-Gate": fut_hdr}).status_code, 401)

            edge_hdr = make_gate_header(self.key_hex, ts=int(now) - 300)
            self.assertTrue(self.client.get("/api/auth", headers={"X-HGN-Gate": edge_hdr}).json()["authed"])

    def test_bad_base64_and_overlong_label_ignored(self):
        for bad in ("!!!", "QWxpY2U=", "a", "__8"):
            hdr = make_gate_header(self.key_hex, b64_override=bad)
            self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": hdr}).json()["authed"])
            self.assertEqual(self.client.get("/api/state", headers={"X-HGN-Gate": hdr}).status_code, 401)

        too_long = make_gate_header(self.key_hex, label="x" * 41)
        self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": too_long}).json()["authed"])

        max_ok = make_gate_header(self.key_hex, label="x" * 40)
        self.assertTrue(self.client.get("/api/auth", headers={"X-HGN-Gate": max_ok}).json()["authed"])

    def test_missing_key_ignores_header(self):
        hdr = make_gate_header(self.key_hex, label="Alice")
        os.environ.pop("TRIPCOMPANION_GATE_KEY", None)
        self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": hdr}).json()["authed"])
        self.assertEqual(self.client.get("/api/state", headers={"X-HGN-Gate": hdr}).status_code, 401)

        os.environ["TRIPCOMPANION_GATE_KEY"] = ""
        self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": hdr}).json()["authed"])

        os.environ["TRIPCOMPANION_GATE_KEY_FILE"] = str(pathlib.Path(self._tmp.name) / "missing.key")
        self.assertFalse(self.client.get("/api/auth", headers={"X-HGN-Gate": hdr}).json()["authed"])

    def test_pin_flow_and_fallback_when_header_invalid(self):
        bad_pin = self.client.post("/api/auth", json={"pin": "0000"})
        self.assertEqual(bad_pin.status_code, 401)

        ok_pin = self.client.post("/api/auth", json={"pin": main.EDIT_PIN})
        self.assertEqual(ok_pin.status_code, 200)
        self.assertIn("tc_session=", ok_pin.headers.get("set-cookie", ""))

        r = self.client.get("/api/auth")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"authed": True, "pin_len": main.PIN_LEN, "owner": True})

        bad_hdr = make_gate_header(self.key_hex, sig_override="f" * 64)
        r = self.client.get("/api/auth", headers={"X-HGN-Gate": bad_hdr})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"authed": True, "pin_len": main.PIN_LEN, "owner": True})
        self.assertEqual(self.client.get("/api/state", headers={"X-HGN-Gate": bad_hdr}).status_code, 200)

        # Valid gate header + existing near-expiry tc_session must NOT renew/set tc_session
        self.client.cookies.clear()
        near_exp = str(int(time.time()) + 60)
        self.client.cookies.set(main.COOKIE, f"{near_exp}.{main._sign(near_exp)}")
        good_hdr = make_gate_header(self.key_hex, label="Alice")
        r = self.client.get("/api/state", headers={"X-HGN-Gate": good_hdr})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("tc_session", r.headers.get("set-cookie", ""))

        # Re-login via PIN and verify logout clears tc_session
        self.client.cookies.clear()
        self.assertEqual(self.client.post("/api/auth", json={"pin": main.EDIT_PIN}).status_code, 200)
        self.assertEqual(self.client.get("/api/state").status_code, 200)
        out = self.client.post("/api/auth/logout")
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.client.get("/api/state").status_code, 401)


if __name__ == "__main__":
    unittest.main()
