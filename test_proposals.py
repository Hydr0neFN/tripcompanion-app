# -*- coding: utf-8 -*-
"""Tests for owner-only direct edits and edit proposals."""
import os
import pathlib
import tempfile
import unittest

os.environ.setdefault("TRIPCOMPANION_PIN", "1234")
os.environ.setdefault("TC_LIVE", "0")

from fastapi.testclient import TestClient

from app import db, main
from test_gate import make_gate_header


class ProposalsTests(unittest.TestCase):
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
            for k in ("TRIPCOMPANION_GATE_KEY", "TRIPCOMPANION_OWNER_LABELS", "TRIPCOMPANION_MCP_HOST")
        }
        self.key_hex = "abcdef0123456789" * 4
        os.environ["TRIPCOMPANION_GATE_KEY"] = self.key_hex
        os.environ["TRIPCOMPANION_OWNER_LABELS"] = "Owner"
        os.environ.pop("TRIPCOMPANION_MCP_HOST", None)
        self.client.cookies.clear()
        self.owner_hdr = {"X-HGN-Gate": make_gate_header(self.key_hex, label="Owner")}
        self.mom_hdr = {"X-HGN-Gate": make_gate_header(self.key_hex, label="媽媽")}
        self.dad_hdr = {"X-HGN-Gate": make_gate_header(self.key_hex, label="爸爸")}

        con = db.connect()
        try:
            con.execute("DELETE FROM proposals")
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _first_event(self) -> dict:
        r = self.client.get("/api/state", headers=self.owner_hdr)
        self.assertEqual(r.status_code, 200)
        return r.json()["events"][0]

    def _event_payload(self, ev: dict, **overrides) -> dict:
        base = {
            "title": ev["title"],
            "category": ev["category"],
            "start_at": ev["start_at"],
            "end_at": ev["end_at"],
            "tz": ev["tz"],
            "city": ev["city"],
            "location": ev["location"],
            "code": ev["code"],
            "warning": ev["warning"],
            "notes": ev["notes"],
        }
        base.update(overrides)
        return base

    def test_owner_permissions_and_unset_env(self):
        ev = self._first_event()
        payload = self._event_payload(ev, title="Changed by non-owner")

        # /api/auth owner flag
        self.assertFalse(self.client.get("/api/auth", headers=self.mom_hdr).json()["owner"])
        self.assertTrue(self.client.get("/api/auth", headers=self.owner_hdr).json()["owner"])

        # Non-owner direct writes -> 403
        r = self.client.put(f"/api/events/{ev['id']}", headers=self.mom_hdr, json=payload)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json(), {"error": "只有行程管理者可以直接修改，請用「建議修改」"})

        r = self.client.post("/api/events", headers=self.mom_hdr, json=payload)
        self.assertEqual(r.status_code, 403)
        r = self.client.delete(f"/api/events/{ev['id']}", headers=self.mom_hdr)
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/events/reorder", headers=self.mom_hdr, json={"ids": [1, 2]})
        self.assertEqual(r.status_code, 403)
        r = self.client.post(
            "/api/night_prep", headers=self.mom_hdr,
            json={"target_date": "2026-12-20", "title": "收護照"},
        )
        self.assertEqual(r.status_code, 403)

        # Unauthed -> 401
        self.assertEqual(self.client.put(f"/api/events/{ev['id']}", json=payload).status_code, 401)

        # Owner PUT -> 200
        new_title = ev["title"] + " (ok)"
        r = self.client.put(
            f"/api/events/{ev['id']}", headers=self.owner_hdr,
            json=self._event_payload(ev, title=new_title),
        )
        self.assertEqual(r.status_code, 200)
        # Restore title
        self.client.put(
            f"/api/events/{ev['id']}", headers=self.owner_hdr,
            json=self._event_payload(ev, title=ev["title"]),
        )

        # Owner creates night_prep; non-owner can toggle done, cannot edit/delete
        pr = self.client.post(
            "/api/night_prep", headers=self.owner_hdr,
            json={"target_date": "2026-12-20", "title": "充行動電源"},
        )
        self.assertEqual(pr.status_code, 200)
        prep_id = pr.json()["id"]
        self.assertEqual(
            self.client.put(f"/api/night_prep/{prep_id}/done", headers=self.mom_hdr, json={"done": True}).status_code,
            200,
        )
        self.assertEqual(
            self.client.put(
                f"/api/night_prep/{prep_id}", headers=self.mom_hdr,
                json={"target_date": "2026-12-20", "title": "改名"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f"/api/night_prep/{prep_id}", headers=self.mom_hdr).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f"/api/night_prep/{prep_id}", headers=self.owner_hdr).status_code,
            200,
        )

        # Owner labels unset -> everyone authed is owner
        os.environ.pop("TRIPCOMPANION_OWNER_LABELS", None)
        self.assertTrue(self.client.get("/api/auth", headers=self.mom_hdr).json()["owner"])
        r = self.client.put(
            f"/api/events/{ev['id']}", headers=self.mom_hdr,
            json=self._event_payload(ev, title=ev["title"]),
        )
        self.assertEqual(r.status_code, 200)

    def test_guide_sections_owner_only_upsert_delete(self):
        body = {"grp": "Group A", "title": "Section A", "position": 2, "body": "## Sub\n- one\n= k | v | n"}
        # Unauthed -> 401, non-owner -> 403
        self.assertEqual(self.client.put("/api/guide/sec-a", json=body).status_code, 401)
        self.assertEqual(self.client.put("/api/guide/sec-a", headers=self.mom_hdr, json=body).status_code, 403)
        self.assertEqual(self.client.delete("/api/guide/sec-a", headers=self.mom_hdr).status_code, 403)
        self.assertEqual(self.client.get("/api/state", headers=self.owner_hdr).json()["guide"], [])

        rev0 = self.client.get("/api/state", headers=self.owner_hdr).json()["rev"]
        self.assertEqual(self.client.put("/api/guide/sec-a", headers=self.owner_hdr, json=body).status_code, 200)
        self.assertEqual(
            self.client.put("/api/guide/sec-b", headers=self.owner_hdr, json={**body, "title": "Section B", "position": 1}).status_code,
            200,
        )
        st = self.client.get("/api/state", headers=self.mom_hdr).json()
        self.assertEqual(st["rev"], rev0 + 2)
        self.assertEqual([g["key"] for g in st["guide"]], ["sec-b", "sec-a"])      # ordered by position
        self.assertEqual(st["guide"][1]["body"], body["body"])

        # Upsert replaces, does not duplicate
        self.assertEqual(
            self.client.put("/api/guide/sec-a", headers=self.owner_hdr, json={**body, "title": "Renamed", "position": 5}).status_code,
            200,
        )
        st = self.client.get("/api/state", headers=self.owner_hdr).json()
        self.assertEqual([(g["key"], g["title"]) for g in st["guide"]], [("sec-b", "Section B"), ("sec-a", "Renamed")])

        # Validation
        self.assertEqual(self.client.put("/api/guide/sec-a", headers=self.owner_hdr, json={**body, "title": " "}).status_code, 400)
        self.assertEqual(self.client.put("/api/guide/bad key", headers=self.owner_hdr, json=body).status_code, 400)
        self.assertEqual(self.client.put("/api/guide/sec-a", headers=self.owner_hdr, json={**body, "position": "x"}).status_code, 400)

        # Delete
        rev1 = st["rev"]
        self.assertEqual(self.client.delete("/api/guide/sec-a", headers=self.owner_hdr).status_code, 200)
        self.assertEqual(self.client.delete("/api/guide/sec-a", headers=self.owner_hdr).status_code, 404)
        self.assertEqual(self.client.delete("/api/guide/sec-b", headers=self.owner_hdr).status_code, 200)
        st = self.client.get("/api/state", headers=self.owner_hdr).json()
        self.assertEqual(st["guide"], [])
        self.assertEqual(st["rev"], rev1 + 2)

    def test_proposal_lifecycle_and_visibility(self):
        ev = self._first_event()
        old_title = ev["title"]

        # Create proposal (update) by mom
        r = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "update", "event_id": ev["id"], "fields": {"title": "媽媽建議的標題"}, "reason": "更好懂"},
        )
        self.assertEqual(r.status_code, 201)
        pid = r.json()["id"]

        # Create proposal by dad
        r_dad = self.client.post(
            "/api/proposals", headers=self.dad_hdr,
            json={"action": "create", "fields": {"title": "爸爸加的咖啡", "start_at": "2026-12-23T16:00"}, "reason": "休息"},
        )
        self.assertEqual(r_dad.status_code, 201)
        pid_dad = r_dad.json()["id"]

        # Visibility: non-owner sees only own
        mom_list = self.client.get("/api/proposals?status=pending", headers=self.mom_hdr).json()
        self.assertEqual([p["id"] for p in mom_list], [pid])
        self.assertEqual(mom_list[0]["author"], "媽媽")
        self.assertEqual(mom_list[0]["source"], "web")
        self.assertEqual(mom_list[0]["before"], {"title": old_title})
        self.assertEqual(mom_list[0]["fields"], {"title": "媽媽建議的標題"})
        self.assertEqual(mom_list[0]["event_title"], old_title)

        # Owner sees all
        owner_list = self.client.get("/api/proposals?status=pending", headers=self.owner_hdr).json()
        self.assertEqual({p["id"] for p in owner_list}, {pid, pid_dad})

        # /api/state pending_proposals only for owner
        owner_state = self.client.get("/api/state", headers=self.owner_hdr).json()
        mom_state = self.client.get("/api/state", headers=self.mom_hdr).json()
        self.assertEqual(owner_state.get("pending_proposals"), 2)
        self.assertNotIn("pending_proposals", mom_state)
        rev_before = owner_state["rev"]

        # Non-owner cannot approve/reject
        self.assertEqual(self.client.post(f"/api/proposals/{pid}/approve", headers=self.mom_hdr).status_code, 403)
        self.assertEqual(self.client.post(f"/api/proposals/{pid}/reject", headers=self.mom_hdr).status_code, 403)

        # Owner approves mom's update proposal
        app_r = self.client.post(f"/api/proposals/{pid}/approve", headers=self.owner_hdr)
        self.assertEqual(app_r.status_code, 200)
        self.assertEqual(app_r.json(), {"ok": True, "event_id": ev["id"]})

        after_state = self.client.get("/api/state", headers=self.owner_hdr).json()
        self.assertGreater(after_state["rev"], rev_before)
        updated_ev = next(e for e in after_state["events"] if e["id"] == ev["id"])
        self.assertEqual(updated_ev["title"], "媽媽建議的標題")

        # Restore title
        self.client.put(
            f"/api/events/{ev['id']}", headers=self.owner_hdr,
            json=self._event_payload(ev, title=old_title),
        )

        # Double approve -> 409
        self.assertEqual(self.client.post(f"/api/proposals/{pid}/approve", headers=self.owner_hdr).status_code, 409)
        # Reject already-approved -> 409
        self.assertEqual(self.client.post(f"/api/proposals/{pid}/reject", headers=self.owner_hdr).status_code, 409)

        # Reject dad's proposal
        rej_r = self.client.post(
            f"/api/proposals/{pid_dad}/reject", headers=self.owner_hdr, json={"note": "這天排滿了"}
        )
        self.assertEqual(rej_r.status_code, 200)
        all_list = self.client.get("/api/proposals?status=all", headers=self.owner_hdr).json()
        dad_item = next(p for p in all_list if p["id"] == pid_dad)
        self.assertEqual(dad_item["status"], "rejected")
        self.assertEqual(dad_item["note"], "這天排滿了")

    def test_proposal_validation_and_deleted_event_conflict(self):
        # Invalid fields -> 400
        r = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "create", "fields": {"title": "", "start_at": "2026-12-23T10:00"}},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "標題不能空白")

        # Unknown event -> 404
        r = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "update", "event_id": 999999, "fields": {"title": "x"}},
        )
        self.assertEqual(r.status_code, 404)

        # Reason > 500 chars -> 400
        r = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "create", "fields": {"title": "Test", "start_at": "2026-12-23T10:00"}, "reason": "a" * 501},
        )
        self.assertEqual(r.status_code, 400)

        # Create temp event, propose update + delete, delete event directly, approve -> 409
        ce = self.client.post(
            "/api/events", headers=self.owner_hdr,
            json={"title": "Temp event", "start_at": "2026-12-23T12:00"},
        )
        self.assertEqual(ce.status_code, 200)
        temp_id = ce.json()["id"]

        p_upd = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "update", "event_id": temp_id, "fields": {"title": "New temp"}},
        ).json()["id"]
        p_del = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "delete", "event_id": temp_id},
        ).json()["id"]

        self.assertEqual(self.client.delete(f"/api/events/{temp_id}", headers=self.owner_hdr).status_code, 200)
        self.assertEqual(self.client.post(f"/api/proposals/{p_upd}/approve", headers=self.owner_hdr).status_code, 409)
        self.assertEqual(self.client.post(f"/api/proposals/{p_del}/approve", headers=self.owner_hdr).status_code, 409)

        # Both remain pending
        pending = self.client.get("/api/proposals?status=pending", headers=self.owner_hdr).json()
        self.assertEqual({p["id"] for p in pending}, {p_upd, p_del})

    def test_owner_gate_label_beats_pin_cookie(self):
        os.environ["TRIPCOMPANION_OWNER_LABELS"] = "Chrome,Safari"
        os.environ["TRIPCOMPANION_MCP_HOST"] = "trip-mcp.hydr0negnetwork.de"
        chrome_hdr = {"X-HGN-Gate": make_gate_header(self.key_hex, label="Chrome")}
        mom_hdr = {"X-HGN-Gate": make_gate_header(self.key_hex, label="Mom")}

        ev = self._first_event()
        payload = self._event_payload(ev)

        # Acquire a valid PIN cookie
        login = self.client.post("/api/auth", json={"pin": main.EDIT_PIN})
        self.assertEqual(login.status_code, 200)

        # Gate label "Mom" + valid PIN cookie -> 403
        self.assertEqual(self.client.put(f"/api/events/{ev['id']}", headers=mom_hdr, json=payload).status_code, 403)
        self.assertEqual(
            self.client.post("/api/mcp/setup-code", headers=mom_hdr, json={"person": "Mom"}).status_code,
            403,
        )

        # Gate label "Chrome" + valid PIN cookie -> allowed
        self.assertEqual(self.client.put(f"/api/events/{ev['id']}", headers=chrome_hdr, json=payload).status_code, 200)
        self.assertEqual(
            self.client.post("/api/mcp/setup-code", headers=chrome_hdr, json={"person": "Chrome"}).status_code,
            200,
        )

        # No gate header + valid PIN cookie -> allowed
        self.assertEqual(self.client.put(f"/api/events/{ev['id']}", json=payload).status_code, 200)
        self.assertEqual(
            self.client.post("/api/mcp/setup-code", json={"person": "PIN"}).status_code,
            200,
        )

    def test_double_approve_create_inserts_once(self):
        before_count = len(self.client.get("/api/state", headers=self.owner_hdr).json()["events"])
        r = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "create", "fields": {"title": "Unique once event", "start_at": "2026-12-23T15:00"}},
        )
        self.assertEqual(r.status_code, 201)
        pid = r.json()["id"]

        r1 = self.client.post(f"/api/proposals/{pid}/approve", headers=self.owner_hdr)
        r2 = self.client.post(f"/api/proposals/{pid}/approve", headers=self.owner_hdr)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 409)
        self.assertIn("已經處理過了", r2.json()["error"])

        after_count = len(self.client.get("/api/state", headers=self.owner_hdr).json()["events"])
        self.assertEqual(after_count, before_count + 1)

        # Cleanup created event
        self.client.delete(f"/api/events/{r1.json()['event_id']}", headers=self.owner_hdr)

        # Reject twice -> second 409
        pr = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={"action": "create", "fields": {"title": "Reject twice", "start_at": "2026-12-23T17:00"}},
        )
        self.assertEqual(pr.status_code, 201)
        pid2 = pr.json()["id"]
        self.assertEqual(self.client.post(f"/api/proposals/{pid2}/reject", headers=self.owner_hdr).status_code, 200)
        rj2 = self.client.post(f"/api/proposals/{pid2}/reject", headers=self.owner_hdr)
        self.assertEqual(rj2.status_code, 409)
        self.assertIn("已經處理過了", rj2.json()["error"])


if __name__ == "__main__":
    unittest.main()
