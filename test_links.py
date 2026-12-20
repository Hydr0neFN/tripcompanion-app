# -*- coding: utf-8 -*-
"""Tests for the funnel entrance: invite links, and nothing else signs in there."""
import os
import time
import unittest

os.environ.setdefault("TRIPCOMPANION_PIN", "1234")

from fastapi.testclient import TestClient

from app import links, main
import test_gate
from test_gate import make_gate_header

L = "/_link"


class LinkEntranceTests(unittest.TestCase):
    setUpClass = classmethod(test_gate.GateAuthTests.setUpClass.__func__)
    tearDownClass = classmethod(test_gate.GateAuthTests.tearDownClass.__func__)

    def setUp(self):
        test_gate.GateAuthTests.setUp(self)
        os.environ["TRIPCOMPANION_OWNER_LABELS"] = "Chrome,Safari"
        os.environ["TRIPCOMPANION_MCP_HOST"] = "trip-mcp.example.test"

    def tearDown(self):
        os.environ.pop("TRIPCOMPANION_OWNER_LABELS", None)
        os.environ.pop("TRIPCOMPANION_MCP_HOST", None)
        test_gate.GateAuthTests.tearDown(self)

    def join(self, label="Safari"):
        link_id, token = links.add(label)
        r = self.client.post(L + "/api/join", json={"token": token})
        self.assertEqual(r.status_code, 200, r.text)
        return link_id, token

    def test_signed_out(self):
        self.assertEqual(self.client.get(L + "/api/state").status_code, 401)
        self.assertEqual(self.client.get(L + "/healthz").status_code, 200)
        self.assertIn('data-link="1"', self.client.get(L + "/").text)
        self.assertNotIn('data-link="1"', self.client.get("/").text)

    def test_owner_and_guest_links(self):
        self.join("Safari")
        self.assertEqual(self.client.get(L + "/api/state").status_code, 200)
        self.assertTrue(self.client.get(L + "/api/auth").json()["owner"])
        self.client.cookies.clear()
        self.join("family")
        auth = self.client.get(L + "/api/auth").json()
        self.assertEqual((auth["authed"], auth["owner"], auth["user"]), (True, False, "family"))

    def test_no_owner_list_means_no_owner_invite(self):
        os.environ.pop("TRIPCOMPANION_OWNER_LABELS")
        self.join("Safari")
        self.assertFalse(self.client.get(L + "/api/auth").json()["owner"])

    def test_pin_is_refused(self):
        for headers in ({}, {"host": "trip.hydr0negnetwork.de"}, {"host": "trip-mcp.example.test"}):
            r = self.client.post(L + "/api/auth", json={"pin": "1234"}, headers=headers)
            self.assertEqual(r.status_code, 404)
        r = self.client.post("/api/auth", json={"pin": "1234"}, headers={"tailscale-funnel-request": "?1"})
        self.assertEqual(r.status_code, 404)

    def test_pin_cookie_and_gate_header_do_not_sign_in(self):
        self.assertEqual(self.client.post("/api/auth", json={"pin": "1234"}).status_code, 200)
        self.assertEqual(self.client.get("/api/state").status_code, 200)
        self.assertEqual(self.client.get(L + "/api/state").status_code, 401)
        self.client.cookies.clear()
        hdr = {"x-hgn-gate": make_gate_header(self.key_hex, label="Safari")}
        self.assertEqual(self.client.get(L + "/api/state", headers=hdr).status_code, 401)

    def test_no_mcp_even_with_spoofed_host(self):
        hdr = {"host": "trip-mcp.example.test"}
        self.assertEqual(self.client.post(L + "/mcp", json={}, headers=hdr).status_code, 404)
        r = self.client.get(L + "/.well-known/oauth-authorization-server", headers=hdr)
        self.assertEqual(r.status_code, 404)

    def test_bad_revoked_expired_and_forged(self):
        self.assertEqual(self.client.post(L + "/api/join", json={"token": "nope"}).status_code, 403)
        _, token = links.add("Safari")
        self.assertEqual(self.client.post("/api/join", json={"token": token}).status_code, 404)
        _, old = links.add("Safari", days=-1)
        self.assertEqual(self.client.post(L + "/api/join", json={"token": old}).status_code, 403)
        link_id, _ = self.join()
        self.assertTrue(links.revoke(link_id))
        self.assertEqual(self.client.get(L + "/api/state").status_code, 401)
        for forged in ("a.b.c", "%d.%s.00" % (time.time() + 99, link_id), "1.2"):
            self.client.cookies.clear()
            self.client.cookies.set(main.LINK_COOKIE, forged)
            self.assertEqual(self.client.get(L + "/api/state").status_code, 401)

    def test_logout(self):
        self.join()
        self.client.post(L + "/api/auth/logout")
        self.assertEqual(self.client.get(L + "/api/state").status_code, 401)

    def test_only_the_hash_is_stored(self):
        _, token = links.add("Safari")
        self.assertNotIn(token, links._path().read_text())


if __name__ == "__main__":
    unittest.main()
