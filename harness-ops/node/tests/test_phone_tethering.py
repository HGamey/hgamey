"""Tests for phone reverse tethering (phone_tethering.py, /tethering API, and /dash/fleet UI)."""
import collections
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

import dash
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler
import phone_tethering


class TetheringParserTests(unittest.TestCase):
    def test_parsers(self):
        adb_out = "List of devices attached\nSER01\tdevice\nSER02\toffline\nSER03\tunauthorized\n"
        self.assertEqual(phone_tethering.parse_adb_devices(adb_out), {"SER01"})

        rev_out = "UsbFfs localabstract:gnirehtet tcp:31416\n"
        self.assertTrue(phone_tethering.parse_reverse_list(rev_out, 31416))
        self.assertFalse(phone_tethering.parse_reverse_list(rev_out, 31417))
        self.assertFalse(phone_tethering.parse_reverse_list("", 31416))

        tun_out = "28: tun0    inet 10.0.0.2/32 scope global tun0\\       valid_lft forever preferred_lft forever\n"
        self.assertEqual(phone_tethering.parse_tun0_output(0, tun_out), (True, "10.0.0.2/32"))
        self.assertEqual(phone_tethering.parse_tun0_output(1, 'Device "tun0" does not exist.'), (False, None))


class _FakeFleet:
    def __init__(self, devices):
        self._devices = devices

    def snapshot(self):
        return {"stale": False, "sampled_at": 1700000000.0, "devices": self._devices, "lock": {"status": "free"}}

    def request(self, *a, **kw):
        return self.snapshot()


class PhoneTetheringApiAndUiTests(unittest.TestCase):
    _browser_page = core.CoreFlowTests._browser_page

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=60)
        try:
            hdrs = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")

        # Dummy executable files for adb, gnirehtet, and gnirehtet.apk
        self.fake_adb = self.tmp / "adb"
        self.fake_adb.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_adb.chmod(self.fake_adb.stat().st_mode | stat.S_IXUSR)

        gdir = self.tmp / "gnirehtet"
        gdir.mkdir()
        self.fake_gnir = gdir / "gnirehtet"
        self.fake_gnir.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_gnir.chmod(self.fake_gnir.stat().st_mode | stat.S_IXUSR)
        self.fake_apk = gdir / "gnirehtet.apk"
        self.fake_apk.write_bytes(b"PK\x03\x04fake-apk")

        self.state = {
            "service_active": False,
            "port_listening": False,
            "online_adb": {"PH1"},
            "apk_installed": {"PH1": True},
            "reverse": set(),
            "tun0": {},
            "commands": [],
        }

        def fake_runner(argv, *, cwd=None, env=None, timeout=3.0):
            self.state["commands"].append(list(argv))
            if argv[:3] == ["systemctl", "--user", "is-active"]:
                return (0, "active\n", "") if self.state["service_active"] else (3, "inactive\n", "")
            if argv[:3] == ["systemctl", "--user", "start"]:
                self.state["service_active"] = True
                self.state["port_listening"] = True
                return 0, "", ""
            if argv[0] == str(self.fake_adb):
                if argv[1:] == ["devices"]:
                    lines = ["List of devices attached"] + [f"{s}\tdevice" for s in sorted(self.state["online_adb"])]
                    return 0, "\n".join(lines) + "\n", ""
                if len(argv) >= 4 and argv[1] == "-s":
                    serial = argv[2]
                    rest = argv[3:]
                    if rest == ["reverse", "--list"]:
                        out = "UsbFfs localabstract:gnirehtet tcp:31416\n" if serial in self.state["reverse"] else ""
                        return 0, out, ""
                    if rest == ["reverse", "--remove", "localabstract:gnirehtet"]:
                        self.state["reverse"].discard(serial)
                        return 0, "", ""
                    if rest[:4] == ["shell", "ip", "-o", "addr"]:
                        ip = self.state["tun0"].get(serial)
                        if ip:
                            return 0, f"28: tun0    inet {ip} scope global tun0\n", ""
                        return 1, "", 'Device "tun0" does not exist.\n'
                    if rest[:3] == ["shell", "pm", "path"]:
                        if self.state["apk_installed"].get(serial):
                            return 0, "package:/data/app/com.genymobile.gnirehtet/base.apk\n", ""
                        return 1, "", ""
                    if rest[:2] == ["install", "-r"]:
                        self.state["apk_installed"][serial] = True
                        return 0, "Success\n", ""
            if argv[0] == str(self.fake_gnir):
                if argv[1] == "start":
                    serial = argv[-1]
                    self.state["reverse"].add(serial)
                    self.state["tun0"][serial] = "10.0.0.2/32"
                    return 0, "Starting client\n", ""
                if argv[1] == "stop":
                    serial = argv[-1]
                    self.state["tun0"].pop(serial, None)
                    return 0, "Stopping client\n", ""
            return 1, "", f"unexpected cmd: {argv}"

        self.fleet = _FakeFleet([
            {"serial": "PH1", "transport": "adb", "online": True, "brand": "TestPhone", "model": "Model1", "os": "Android 15"},
            {"serial": "PH2", "transport": "adb", "online": False, "brand": "TestPhone", "model": "Model2", "os": "Android 15"},
        ])
        self.jobs = Jobs(
            root,
            {"fixture": (sys.executable, root), "adb": (str(self.fake_adb), root)},
            data_dir=root,
            gnirehtet_bin=str(self.fake_gnir),
        )
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.dispatch.start = lambda: None
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}
        self.jobs.tethering = phone_tethering.PhoneTethering(
            self.jobs,
            self.fleet,
            gnirehtet_bin=str(self.fake_gnir),
            runner=fake_runner,
            port_probe=lambda port: self.state["port_listening"],
        )

        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: core.VIEW
        board._steer_pass = lambda: core.STEER
        board._lan_plain = True
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), self.fleet
        board.showcase_dir = str(self.tmp / "showcase")
        board.fails = collections.defaultdict(list)
        self.board = board

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(core.NoDevices(), self.jobs, core.ADMIN, board, fleet=self.fleet))
        thread = start_http_server(server)

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.addCleanup(stop)
        self.address = server.server_address
        self.admin_headers = {"Authorization": f"Bearer {core.ADMIN}"}
        self.view_cookie = f"{dash.COOKIE}={board._cookie_val(core.VIEW)}"

    def test_api_status_enable_disable_auto_install_and_audit(self):
        # Unauthenticated write rejected
        code, _ = self.request("POST", "/tethering/phones/PH1/enable", {})
        self.assertEqual(code, 401)

        # Initial status: relay down, PH1 off, PH2 offline
        code, st = self.request("GET", "/tethering", headers=self.admin_headers)
        self.assertEqual(code, 200, st)
        self.assertTrue(st["available"])
        self.assertFalse(st["relay"]["running"])
        self.assertTrue(st["relay"]["bin_available"])
        self.assertTrue(st["relay"]["apk_available"])
        by_serial = {p["serial"]: p for p in st["phones"]}
        self.assertEqual(by_serial["PH1"]["state"], "off")
        self.assertFalse(by_serial["PH1"]["reverse"])
        self.assertFalse(by_serial["PH1"]["tun0"])
        self.assertEqual(by_serial["PH2"]["state"], "offline")

        # Enable PH1 when APK is missing -> auto-starts relay, installs APK, starts gnirehtet
        self.state["apk_installed"]["PH1"] = False
        code, res = self.request("POST", "/tethering/phones/PH1/enable", {}, self.admin_headers)
        self.assertEqual(code, 200, res)
        self.assertTrue(res["relay"]["running"])
        self.assertTrue(res["phone"]["active"])
        self.assertTrue(res["phone"]["reverse"])
        self.assertTrue(res["phone"]["tun0"])
        self.assertEqual(res["phone"]["tun0_ip"], "10.0.0.2/32")
        self.assertTrue(any(cmd[3:5] == ["install", "-r"] for cmd in self.state["commands"]))

        # Disable PH1 -> stops client and removes reverse rule
        code, res = self.request("POST", "/tethering/phones/PH1/disable", {}, self.admin_headers)
        self.assertEqual(code, 200, res)
        self.assertFalse(res["phone"]["active"])
        self.assertFalse(res["phone"]["reverse"])
        self.assertFalse(res["phone"]["tun0"])
        self.assertEqual(res["phone"]["state"], "off")

        # Offline phone returns 404; invalid serial returns 400
        code, _ = self.request("POST", "/tethering/phones/PH2/enable", {}, self.admin_headers)
        self.assertEqual(code, 404)
        code, _ = self.request("POST", "/tethering/phones/bad%20serial/enable", {}, self.admin_headers)
        self.assertEqual(code, 400)

        # Verify audit records persisted
        with sqlite3.connect(self.jobs.tethering.db_path) as db:
            actions = [r[0] for r in db.execute("SELECT action FROM tethering_audit ORDER BY id").fetchall()]
        self.assertEqual(actions, ["relay_start", "enable", "disable"])

    def test_fleet_page_shows_tethering_and_toggles_with_steer_unlock(self):
        base = f"http://{self.address[0]}:{self.address[1]}"
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1280, "height": 900})
            self.assertEqual(page.goto(base + "/dash/fleet").status, 200)
            page.wait_for_selector('#tethering-list li[data-serial="PH1"]')

            # Relay is initially down, Start Relay button visible
            self.assertIn("relay 未运行", page.text_content("#tethering-relay"))
            self.assertTrue(page.is_visible("#tethering-relay-start"))

            # Click Enable on PH1 -> prompts steer unlock -> unlocks and enables
            page.click('#tethering-list li[data-serial="PH1"] button.tether-enable')
            page.wait_for_selector("form.tether-unlock input")
            page.fill("form.tether-unlock input", core.STEER)
            page.click('form.tether-unlock button[type="submit"]')
            page.wait_for_selector('#tethering-list li[data-serial="PH1"][data-state="active"]')

            row_text = page.locator('#tethering-list li[data-serial="PH1"]').inner_text()
            self.assertIn("已开启", row_text)
            self.assertIn("reverse：已建立", row_text)
            self.assertIn("tun0：10.0.0.2/32", row_text)
            self.assertIn("relay 运行中", page.text_content("#tethering-relay"))

            # Click Disable on PH1 -> returns to off
            page.click('#tethering-list li[data-serial="PH1"] button.tether-disable')
            page.wait_for_selector('#tethering-list li[data-serial="PH1"][data-state="off"]')

            # Zero horizontal overflow at mobile width 390px
            page.set_viewport_size({"width": 390, "height": 844})
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"), 0)


if __name__ == "__main__":
    unittest.main()
