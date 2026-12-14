import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from fastapi.testclient import TestClient
from lupa import LuaRuntime

import db
from ops_cdr_shop_entry import app


ROOT = Path(__file__).resolve().parents[1]
SIP_KEY = "local-test-key"
ADMIN = ("test", "test-password")
RATE_ID = 1


class JitterBufferTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", Path(temp) / "billing.db"))
        self.enterContext(patch.dict(os.environ, {
            "API_SECRET_KEY": SIP_KEY, "ADMIN_USER": ADMIN[0], "ADMIN_PASSWORD": ADMIN[1],
            "TELEGRAM_BOT_TOKEN": "",
        }))
        db.init_db()
        with closing(db.get_conn()) as conn, conn:
            conn.executemany(
                "INSERT INTO clients (id, name, sip_ip, balance_cents) VALUES (?, ?, ?, 100000)",
                [(1, "Test customer", "192.0.2.1"), (2, "Other customer", "192.0.2.2")],
            )
            conn.executemany(
                "INSERT INTO terminators (id, name, gateway_name, destination_name, prefix, cost_rate_cents, "
                "route_mode, audio_asset) VALUES (?, ?, ?, 'Poland', '48', 100, ?, ?)",
                [(1, "Test supplier", "test-gateway", "sip", ""), (2, "Local audio", "", "audio", "test.wav")],
            )
            conn.executemany(
                "INSERT INTO client_rates (id, client_id, terminator_id, client_tech_prefix, prefix, "
                "destination_name, sell_rate_cents, voice_node) VALUES (?, ?, ?, ?, '48', 'Poland', 300, ?)",
                [
                    (RATE_ID, 1, 1, "103", "third"),
                    (2, 1, 1, "104", "third"),
                    (3, 1, 1, "103", "secondary"),
                    (4, 1, 2, "105", "third"),
                    (5, 2, 1, "103", "third"),
                    (6, 1, 1, "103", "primary"),
                ],
            )
        self.http = self.enterContext(TestClient(app))

    def update(self, mode, rate_id=RATE_ID, **fields):
        return self.http.patch(
            f"/api/client-rates/{rate_id}", auth=ADMIN,
            headers={"X-Money-Scale": str(db.MONEY_SCALE)},
            json={"jitter_buffer_mode": mode, **fields},
        )

    def reserve(self, *, number="10348501234567", node="third", ip="192.0.2.1"):
        response = self.http.post("/api/reserve", headers={"X-Api-Key": SIP_KEY}, json={
            "sip_ip": ip, "voice_node": node, "destination": number,
            "call_uuid": f"{ip}-{node}-{number}", "clid": "48500999999",
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_dashboard_saves_modes_for_the_selected_route_only(self):
        dashboard = self.http.get("/", auth=ADMIN)
        self.assertIn('id="crs-jitter-buffer"', dashboard.text)
        self.assertEqual(self.reserve()["jitter_buffer_mode"], "off")
        for mode in ("light", "strong", "off"):
            self.assertEqual(self.update(mode).status_code, 200)
            route = self.reserve()
            self.assertEqual(route["jitter_buffer_mode"], mode)
            self.assertEqual((route["terminator_id"], route["gateway_name"], route["sell_rate_cents"]), (1, "test-gateway", 300))
        self.assertEqual(self.update("strong").status_code, 200)
        data = self.http.get("/api/dashboard-data", auth=ADMIN).json()
        modes = {row["id"]: row["jitter_buffer_mode"] for row in data["client_rates"]}
        self.assertEqual(modes, {1: "strong", 2: "off", 3: "off", 4: "off", 5: "off", 6: "off"})
        self.assertEqual(self.reserve(number="10448501234567")["jitter_buffer_mode"], "off")
        self.assertEqual(self.reserve(ip="192.0.2.2")["jitter_buffer_mode"], "off")

    def test_other_servers_and_ivr_have_no_runtime_preset(self):
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE client_rates SET jitter_buffer_mode = 'strong' WHERE id IN (3, 4, 6)")
        for node in ("secondary", "primary"):
            self.assertEqual(self.reserve(node=node)["jitter_buffer_mode"], "off")
        self.assertEqual(self.reserve(number="10548501234567")["jitter_buffer_mode"], "off")

    def test_patch_rejects_unsupported_modes_and_ineligible_routes(self):
        self.assertEqual(self.update("800:900").status_code, 422)
        for rate in (3, 4, 6):
            self.assertEqual(self.update("light", rate_id=rate).status_code, 400)
        self.assertEqual(self.update("light", voice_node="primary").status_code, 400)
        self.assertEqual(self.update("light", terminator_id=2).status_code, 400)

    def test_legacy_update_can_move_enabled_route_off_third_server(self):
        self.assertEqual(self.update("light").status_code, 200)
        response = self.http.patch(
            "/api/client-rates/1", auth=ADMIN, headers={"X-Money-Scale": str(db.MONEY_SCALE)},
            json={"voice_node": "primary", "client_tech_prefix": "106"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.reserve(number="10648501234567", node="primary")["jitter_buffer_mode"], "off")
        with closing(db.get_conn()) as conn:
            self.assertEqual(conn.execute("SELECT jitter_buffer_mode FROM client_rates WHERE id=1").fetchone()[0], "off")

    def run_lua(self, reserve_result, node="third"):
        actions = []
        lua = LuaRuntime()
        lua.globals().node_file = node
        lua.globals().record = lambda action, value: actions.append((action, value))

        def curl(_, argument):
            endpoint = argument.split(" ", 1)[0].rsplit("/", 1)[1]
            body = json.loads(unquote(argument.rsplit(" post ", 1)[1]))
            if endpoint == "reserve":
                self.assertEqual(body["voice_node"], node)
                result = reserve_result
            else:
                self.assertEqual(endpoint, "finalize")
                result = {"ok": True}
            return json.dumps(
                {"status_code": "200", "body": json.dumps(result), "version": "1"}, separators=(",", ":")
            )

        lua.globals().http = curl
        lua.execute("""
            session = {
              getVariable = function(_, key)
                if key == "destination_number" then return "10348501234567" end
                if key == "uuid" then return "local-jitter-test" end
                return nil
              end,
              execute = function(_, ...) record(...) end,
              ready = function() return true end,
              hangup = function() end,
              answer = function() end,
            }
            freeswitch = {
              API = function() return {execute = function(_, ...) return http(...) end} end,
              consoleLog = function() end,
            }
            io.open = function(path)
              local files = {
                ["/etc/freeswitch/billing_api_key"] = "mock-key",
                ["/etc/freeswitch/voice_node"] = node_file,
                ["/usr/share/freeswitch/sounds/lexico/ivr/test.wav"] = "mock-audio",
              }
              if files[path] then
                return {read = function() return files[path] end, close = function() end}
              end
            end
            os.remove = function() end
        """)
        lua.execute((ROOT / "freeswitch" / "billing.lua").read_text())
        return actions

    def test_lua_applies_profiles_before_same_outbound_bridge(self):
        for mode, value in (("light", "40:120"), ("strong", "60:200")):
            with self.subTest(mode=mode):
                self.assertEqual(self.update(mode).status_code, 200)
                actions = self.run_lua(self.reserve())
                self.assertEqual(actions[-4:], [
                    ("export", "rtp_jitter_buffer_during_bridge=true"),
                    ("export", "jitterbuffer_msec=" + value),
                    ("jitterbuffer", value),
                    ("bridge", "sofia/gateway/test-gateway/48501234567"),
                ])

    def test_lua_ignores_off_invalid_other_node_and_ivr(self):
        route = self.reserve()
        variants = [
            ("third", route),
            ("third", route | {"jitter_buffer_mode": "unexpected"}),
            ("primary", route | {"jitter_buffer_mode": "strong"}),
            ("secondary", route | {"jitter_buffer_mode": "strong"}),
            ("third", route | {"jitter_buffer_mode": "strong", "voice_node": "primary"}),
            ("third", self.reserve(number="10548501234567") | {"jitter_buffer_mode": "strong"}),
        ]
        for local_node, result in variants:
            with self.subTest(node=local_node, result=result["jitter_buffer_mode"]):
                self.assertFalse(any(action in ("export", "jitterbuffer") for action, _ in self.run_lua(result, local_node)))

    def test_existing_routes_get_off_when_column_is_added(self):
        with closing(db.get_conn()) as conn, conn:
            conn.execute("ALTER TABLE client_rates DROP COLUMN jitter_buffer_mode")
        db.init_db()
        self.assertEqual(self.reserve()["jitter_buffer_mode"], "off")
