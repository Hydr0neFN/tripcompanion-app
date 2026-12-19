# -*- coding: utf-8 -*-
"""Tests for host isolation, OAuth 2.1 setup-code flow, and MCP tools."""
import base64
import hashlib
import json
import os
import pathlib
import secrets
import tempfile
import time
import unittest
import urllib.parse

os.environ.setdefault("TRIPCOMPANION_PIN", "1234")
os.environ.setdefault("TC_LIVE", "0")

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import db, live, main, mcp, mcpoauth
from test_gate import make_gate_header

MCP_HOST = "trip-mcp.test.local"
MAIN_HOST = "trip.test.local"
PUBLIC_HOST = "trip.example.test"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"

EXPECTED_INSTRUCTIONS = (
    "你是這個家庭西班牙旅行（2026-12-20 至 2027-01-04）的助手，資料來自「旅程夥伴」。\n"
    "- 一律用繁體中文（台灣用語）回答，簡短、先講結論。\n"
    "- 時間一律用當地時間，並說明是哪個時區。\n"
    "- trip_context 的位置是依行程推估，不是 GPS；不確定時先問對方現在在哪。\n"
    "- 推薦行程以外的地方（餐廳、景點、店家）時，先用網路搜尋確認今天的營業時間，12/24、12/25、12/26、12/31、1/1、1/6 特別注意；不要推薦會耽誤下一個固定行程（next_fixed）的安排。\n"
    "- 每個推薦的地點都附 Google Maps 連結：https://www.google.com/maps/dir/?api=1&destination=<地址或店名＋城市，URL 編碼>\n"
    "- 票券：給卡片連結（card_url），並說明「打開旅程夥伴，找 <日期> <時間>「<標題>」那張卡片」。\n"
    "- 不能直接改行程。使用者要改時用 propose_change 送出建議，並告訴對方要等管理者核准。"
)


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class McpTests(unittest.TestCase):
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
            for k in (
                "TRIPCOMPANION_GATE_KEY",
                "TRIPCOMPANION_OWNER_LABELS",
                "TRIPCOMPANION_MCP_HOST",
                "TRIPCOMPANION_PUBLIC_HOST",
            )
        }
        self.key_hex = "fedcba9876543210" * 4
        os.environ["TRIPCOMPANION_GATE_KEY"] = self.key_hex
        os.environ["TRIPCOMPANION_OWNER_LABELS"] = "Owner"
        os.environ["TRIPCOMPANION_MCP_HOST"] = MCP_HOST
        os.environ["TRIPCOMPANION_PUBLIC_HOST"] = PUBLIC_HOST
        self.owner_hdr = {"Host": MAIN_HOST, "X-HGN-Gate": make_gate_header(self.key_hex, label="Owner")}
        self.mom_hdr = {"Host": MAIN_HOST, "X-HGN-Gate": make_gate_header(self.key_hex, label="媽媽")}
        self.client.cookies.clear()
        live.reset()
        main._register_throttle.clear()
        main._authz_fail_throttle.clear()
        main._token_throttle.clear()
        main.oauth.reset_memory()
        if (db.DATA_DIR / "mcpoauth.json").exists():
            (db.DATA_DIR / "mcpoauth.json").unlink()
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

    def _register_client(self, redirect_uri: str = CALLBACK, name: str = "Claude"):
        return self.client.post(
            "/oauth/register",
            headers={"Host": MCP_HOST},
            json={"client_name": name, "redirect_uris": [redirect_uri]},
        )

    def _full_oauth_flow(self, person: str = "媽媽") -> dict:
        reg = self._register_client()
        self.assertEqual(reg.status_code, 201)
        client_id = reg.json()["client_id"]

        sc = self.client.post("/api/mcp/setup-code", headers=self.owner_hdr, json={"person": person})
        self.assertEqual(sc.status_code, 200)
        setup_code = sc.json()["code"]

        verifier, challenge = _pkce_pair()
        authz_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz123",
            "resource": f"https://{MCP_HOST}/mcp",
        }
        post_r = self.client.post(
            "/oauth/authorize",
            headers={"Host": MCP_HOST},
            data={**authz_params, "code": setup_code},
            follow_redirects=False,
        )
        self.assertEqual(post_r.status_code, 303)
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(post_r.headers["location"]).query)
        self.assertEqual(qs["state"], ["xyz123"])
        self.assertEqual(qs["iss"], [f"https://{MCP_HOST}"])
        auth_code = qs["code"][0]

        tok = self.client.post(
            "/oauth/token",
            headers={"Host": MCP_HOST},
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "client_id": client_id,
                "redirect_uri": CALLBACK,
                "code_verifier": verifier,
                "resource": f"https://{MCP_HOST}/mcp",
            },
        )
        self.assertEqual(tok.status_code, 200)
        return {"client_id": client_id, **tok.json()}

    def _mcp_call(self, token: str, payload: dict):
        return self.client.post(
            "/mcp",
            headers={"Host": MCP_HOST, "Authorization": f"Bearer {token}"},
            json=payload,
        )

    def test_host_isolation(self):
        # MCP host rejects all non-MCP routes even with valid gate header / cookie
        pin_login = self.client.post("/api/auth", headers={"Host": MAIN_HOST}, json={"pin": main.EDIT_PIN})
        self.assertEqual(pin_login.status_code, 200)
        mcp_hdrs = {
            "Host": f"{MCP_HOST}:443",
            "X-HGN-Gate": make_gate_header(self.key_hex, label="Owner"),
        }
        for path in ("/", "/api/state", "/files/x", "/api/auth", "/api/proposals",
                     "/api/mcp/grants", "/api/mcp/setup-code", "/healthz", "/static/app.js"):
            r = self.client.get(path, headers=mcp_hdrs)
            self.assertEqual(r.status_code, 404, msg=f"Expected 404 on MCP host for {path}, got {r.status_code}")

        # Gate header and PIN cookie do not authenticate /mcp
        r = self.client.post("/mcp", headers=mcp_hdrs, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(r.status_code, 401)
        self.assertIn(
            f'resource_metadata="https://{MCP_HOST}/.well-known/oauth-protected-resource/mcp"',
            r.headers.get("www-authenticate", ""),
        )

        # Main host rejects MCP/OAuth routes
        for path in ("/mcp", "/oauth/token", "/oauth/register", "/oauth/authorize",
                     "/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server"):
            r = self.client.get(path, headers={"Host": MAIN_HOST})
            self.assertEqual(r.status_code, 404, msg=f"Expected 404 on main host for {path}")
            r = self.client.post(path, headers={"Host": MAIN_HOST})
            self.assertEqual(r.status_code, 404, msg=f"Expected 404 on main host POST {path}")

        # MCP_HOST unset -> MCP routes 404 everywhere
        os.environ.pop("TRIPCOMPANION_MCP_HOST", None)
        for path in ("/mcp", "/oauth/token", "/.well-known/oauth-protected-resource/mcp"):
            self.assertEqual(self.client.get(path, headers={"Host": MCP_HOST}).status_code, 404)
            self.assertEqual(self.client.post(path, headers={"Host": MCP_HOST}).status_code, 404)
        self.assertEqual(
            self.client.post("/api/mcp/setup-code", headers=self.owner_hdr, json={"person": "媽媽"}).status_code,
            404,
        )

    def test_oauth_flow_errors_refresh_and_revoke(self):
        # Discovery
        prm = self.client.get("/.well-known/oauth-protected-resource/mcp", headers={"Host": MCP_HOST})
        self.assertEqual(prm.status_code, 200)
        self.assertEqual(prm.json()["resource"], f"https://{MCP_HOST}/mcp")
        self.assertEqual(prm.json()["scopes_supported"], ["trip"])

        asm = self.client.get("/.well-known/oauth-authorization-server", headers={"Host": MCP_HOST})
        self.assertEqual(asm.status_code, 200)
        self.assertEqual(asm.json()["issuer"], f"https://{MCP_HOST}")
        self.assertEqual(asm.json()["code_challenge_methods_supported"], ["S256"])

        # DCR reject bad redirect, allow Claude callback & loopback
        self.assertEqual(self._register_client("https://evil.example/cb").status_code, 400)
        self.assertEqual(self._register_client("http://127.0.0.1:4321/cb").status_code, 201)
        reg = self._register_client(CALLBACK)
        self.assertEqual(reg.status_code, 201)
        client_id = reg.json()["client_id"]

        # Setup code: non-owner -> 403
        self.assertEqual(
            self.client.post("/api/mcp/setup-code", headers=self.mom_hdr, json={"person": "媽媽"}).status_code,
            403,
        )
        sc = self.client.post("/api/mcp/setup-code", headers=self.owner_hdr, json={"person": "媽媽"})
        self.assertEqual(sc.status_code, 200)
        setup_code = sc.json()["code"]
        self.assertEqual(len(setup_code), 8)
        self.assertEqual(sc.json()["mcp_url"], f"https://{MCP_HOST}/mcp")
        # Plaintext setup code must NOT be stored on disk
        raw_store = (db.DATA_DIR / "mcpoauth.json").read_text(encoding="utf-8")
        self.assertNotIn(setup_code, raw_store)

        # GET authorize renders zh-TW consent page
        verifier, challenge = _pkce_pair()
        authz_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s1",
            "resource": f"https://{MCP_HOST}/mcp",
        }
        page = self.client.get("/oauth/authorize", headers={"Host": MCP_HOST}, params=authz_params)
        self.assertEqual(page.status_code, 200)
        self.assertIn("授權 Claude 讀取旅程夥伴（唯讀＋可送出修改建議）", page.text)
        self.assertIn("允許", page.text)

        # Wrong setup code -> 400 + zh-TW error
        bad = self.client.post(
            "/oauth/authorize", headers={"Host": MCP_HOST},
            data={**authz_params, "code": "ZZZZZZZZ"},
            follow_redirects=False,
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("連線碼錯誤或已過期", bad.text)

        # Expired setup code -> 400 + zh-TW error
        store_path = db.DATA_DIR / "mcpoauth.json"
        data = json.loads(store_path.read_text(encoding="utf-8"))
        data["setup_codes"][0]["exp"] = time.time() - 10
        store_path.write_text(json.dumps(data), encoding="utf-8")
        main.oauth.reset_memory()
        exp_r = self.client.post(
            "/oauth/authorize", headers={"Host": MCP_HOST},
            data={**authz_params, "code": setup_code},
            follow_redirects=False,
        )
        self.assertEqual(exp_r.status_code, 400)
        self.assertIn("連線碼錯誤或已過期", exp_r.text)

        # Good setup code -> issue auth code, reject wrong PKCE verifier
        sc2 = self.client.post("/api/mcp/setup-code", headers=self.owner_hdr, json={"person": "媽媽"}).json()["code"]
        ok_authz = self.client.post(
            "/oauth/authorize", headers={"Host": MCP_HOST},
            data={**authz_params, "code": sc2},
            follow_redirects=False,
        )
        self.assertEqual(ok_authz.status_code, 303)
        auth_code = urllib.parse.parse_qs(urllib.parse.urlsplit(ok_authz.headers["location"]).query)["code"][0]

        # Wrong verifier rejected
        bad_tok = self.client.post(
            "/oauth/token", headers={"Host": MCP_HOST},
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "client_id": client_id,
                "redirect_uri": CALLBACK,
                "code_verifier": "w" * 50,
            },
        )
        self.assertEqual(bad_tok.status_code, 400)

        # Full good flow -> tokens, refresh, grants list, revoke
        tok = self._full_oauth_flow(person="媽媽")
        self.assertTrue(tok["access_token"].startswith("tca_"))
        self.assertTrue(tok["refresh_token"].startswith("tcr_"))
        self.assertEqual(tok["scope"], "trip")

        # Refresh keeps refresh_token and mints new access_token
        ref = self.client.post(
            "/oauth/token", headers={"Host": MCP_HOST},
            data={
                "grant_type": "refresh_token",
                "refresh_token": tok["refresh_token"],
                "client_id": tok["client_id"],
                "resource": f"https://{MCP_HOST}/mcp",
            },
        )
        self.assertEqual(ref.status_code, 200)
        self.assertTrue(ref.json()["access_token"].startswith("tca_"))
        self.assertEqual(ref.json()["refresh_token"], tok["refresh_token"])
        access = ref.json()["access_token"]

        # GET /mcp and DELETE /mcp -> 405
        self.assertEqual(self.client.get("/mcp", headers={"Host": MCP_HOST}).status_code, 405)
        self.assertEqual(self.client.delete("/mcp", headers={"Host": MCP_HOST}).status_code, 405)

        # Grant list & revoke
        grants = self.client.get("/api/mcp/grants", headers=self.owner_hdr)
        self.assertEqual(grants.status_code, 200)
        self.assertEqual(len(grants.json()), 1)
        gid = grants.json()[0]["id"]
        self.assertEqual(grants.json()[0]["person"], "媽媽")
        self.assertIn("last_used", grants.json()[0])

        self.assertEqual(self.client.delete(f"/api/mcp/grants/{gid}", headers=self.owner_hdr).status_code, 200)
        r = self._mcp_call(access, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(r.status_code, 401)

    def test_mcp_protocol_and_all_tools(self):
        tok = self._full_oauth_flow(person="媽媽")
        access = tok["access_token"]

        # initialize
        init_r = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        self.assertEqual(init_r.status_code, 200)
        res = init_r.json()["result"]
        self.assertEqual(res["serverInfo"]["name"], "tripcompanion")
        self.assertEqual(res["instructions"], EXPECTED_INSTRUCTIONS)

        # notification -> 202 no body
        notif = self._mcp_call(access, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(notif.status_code, 202)
        self.assertEqual(notif.content, b"")

        # tools/list -> 7 tools
        tl = self._mcp_call(access, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(tl.status_code, 200)
        tools = tl.json()["result"]["tools"]
        self.assertEqual(len(tools), 7)
        self.assertEqual(
            {t["name"] for t in tools},
            {"trip_context", "day_plan", "event_details", "search", "live_status", "preparation", "propose_change"},
        )

        # Fetch seed events from web API to pick real dates/events (works with seed.py or seed_local.py)
        state = self.client.get("/api/state", headers=self.owner_hdr).json()
        ev_with_code = next(e for e in state["events"] if e.get("code"))
        sight_ev = next(e for e in state["events"] if e["category"] == "sight" and e.get("end_at"))
        train_ev = next(
            (e for e in state["events"] if e["category"] == "transport" and live.renfe_number(e.get("service_no", ""))),
            None,
        )

        # 1. trip_context
        tc_r = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "trip_context", "arguments": {"at": sight_ev["start_at"]}},
        })
        self.assertEqual(tc_r.status_code, 200)
        tc = tc_r.json()["result"]["structuredContent"]
        self.assertEqual(tc_r.json()["result"]["isError"], False)
        self.assertEqual(json.loads(tc_r.json()["result"]["content"][0]["text"]), tc)
        self.assertIn("as_of", tc)
        self.assertIn("timezone", tc)
        self.assertIn("guidance", tc)
        self.assertEqual(tc["location_estimate"]["source"], "itinerary_estimate")
        self.assertEqual(tc["location_estimate"]["confidence"], "high")
        self.assertNotIn("code", tc["current"])
        self.assertIn("maps_url", tc["current"])
        self.assertEqual(tc["current"]["card_url"], f"https://{PUBLIC_HOST}/#ev={sight_ev['id']}")
        self.assertNotIn(ev_with_code["code"], tc_r.text)

        # 2. day_plan (valid date + out-of-trip date)
        dp_r = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "day_plan", "arguments": {"date": ev_with_code["day_key"]}},
        })
        dp = dp_r.json()["result"]["structuredContent"]
        self.assertTrue(len(dp["events"]) >= 1)
        for ev in dp["events"]:
            self.assertNotIn("code", ev)
            self.assertIn("maps_url", ev)
            self.assertIn("card_url", ev)
        self.assertNotIn(ev_with_code["code"], dp_r.text)

        dp_out = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "day_plan", "arguments": {"date": "2020-01-01"}},
        }).json()["result"]["structuredContent"]
        self.assertEqual(dp_out["events"], [])
        self.assertIn(ev_with_code["day_key"], dp_out["valid_dates"])

        # 3. event_details (contains code; no attachment file URL)
        ed = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "event_details", "arguments": {"event_id": ev_with_code["id"]}},
        }).json()["result"]["structuredContent"]
        self.assertEqual(ed["event"]["code"], ev_with_code["code"])
        for att in ed["event"]["attachments"]:
            self.assertEqual(list(att.keys()), ["name"])

        # 4. search (no code leaked)
        sr_r = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "search", "arguments": {"query": ev_with_code["title"][:4]}},
        })
        sr = sr_r.json()["result"]["structuredContent"]
        self.assertGreaterEqual(len(sr["hits"]), 1)
        self.assertNotIn(ev_with_code["code"], sr_r.text)

        # 5. live_status (missing feed -> unavailable, never "no delay")
        ls_date = train_ev["day_key"] if train_ev else ev_with_code["day_key"]
        ls = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "live_status", "arguments": {"date": ls_date}},
        }).json()["result"]["structuredContent"]
        self.assertEqual(ls["weather"]["status"], "unavailable")
        self.assertEqual(ls["warnings"]["status"], "unavailable")
        if train_ev:
            self.assertEqual(ls["trains_feed_status"], "unavailable")
            self.assertTrue(all(t["status"] == "unavailable" for t in ls["trains"]))

        # 6. preparation
        pr = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "preparation", "arguments": {"date": ev_with_code["day_key"]}},
        }).json()["result"]["structuredContent"]
        self.assertIn("items", pr)

        # 7. propose_change -> creates pending proposal with author "Claude（媽媽）"
        pc = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {
                "name": "propose_change",
                "arguments": {
                    "action": "update",
                    "event_id": sight_ev["id"],
                    "fields": {"notes": "改約下午三點"},
                    "reason": "想睡晚一點",
                },
            },
        }).json()["result"]["structuredContent"]
        self.assertEqual(pc["status"], "pending")
        self.assertEqual(pc["message"], "已送出，等管理者核准")

        proposals = self.client.get("/api/proposals?status=pending", headers=self.owner_hdr).json()
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["author"], "Claude（媽媽）")
        self.assertEqual(proposals[0]["source"], "mcp")

    def test_host_isolation_trailing_dot(self):
        os.environ["TRIPCOMPANION_MCP_HOST"] = "trip-mcp.hydr0negnetwork.de"
        for host in ("trip-mcp.hydr0negnetwork.de.", "trip-mcp.hydr0negnetwork.de.:443"):
            for path in ("/api/auth", "/api/state"):
                r = self.client.get(path, headers={"Host": host})
                self.assertEqual(r.status_code, 404, msg=f"Expected 404 for {host} {path}, got {r.status_code}")
        self.assertEqual(main._strip_host_port("[::1.].:443"), "::1")

    def test_propose_change_non_string_field_and_http_exception(self):
        tok = self._full_oauth_flow(person="媽媽")
        access = tok["access_token"]

        # MCP propose_change with non-string field value -> isError (not 500)
        resp = self._mcp_call(access, {
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {
                "name": "propose_change",
                "arguments": {
                    "action": "create",
                    "fields": {"title": "搭高鐵", "start_at": "2026-12-23T10:00", "service_no": 3063},
                },
            },
        })
        self.assertEqual(resp.status_code, 200)
        res = resp.json()["result"]
        self.assertTrue(res["isError"])
        self.assertIn("欄位值必須是文字", res["content"][0]["text"])

        # REST POST /api/proposals with non-string field value -> 400
        http_r = self.client.post(
            "/api/proposals", headers=self.mom_hdr,
            json={
                "action": "create",
                "fields": {"title": "搭高鐵", "start_at": "2026-12-23T10:00", "service_no": 3063},
            },
        )
        self.assertEqual(http_r.status_code, 400)
        self.assertEqual(http_r.json(), {"error": "欄位值必須是文字"})

        # tools/call wrapper turns HTTPException from shared helper into isError
        def _boom(**kwargs):
            raise HTTPException(status_code=400, detail="helper http error")

        srv = mcp.Server(
            build_state=main.build_state,
            create_proposal=_boom,
            public_host_fn=main.public_host,
            trip_tz=main.TRIP_TZ,
            trip_tz_name=main.TRIP_TZ_NAME,
        )
        out = srv.handle({
            "jsonrpc": "2.0", "id": 12, "method": "tools/call",
            "params": {"name": "propose_change", "arguments": {"action": "create", "fields": {}}},
        }, "媽媽")
        self.assertTrue(out["result"]["isError"])
        self.assertEqual(out["result"]["content"][0]["text"], "helper http error")


if __name__ == "__main__":
    unittest.main()
