"""Tests for phone reverse tethering: status observation, direct relay start,
leased per-phone enable/disable platform jobs (device_access=write queueing),
audit persistence, and /dash/fleet UI."""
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
import time
import unittest
from unittest import mock

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

import dash
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler
import phone_tethering


FAKE_TOOL_SCRIPT = """#!{python}
import fcntl, json, os, sys

state_path = {state_path!r}
tool = {tool!r}

def update(fn):
    lock_path = state_path + ".lock"
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        rc, out, err = fn(st)
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        return rc, out, err

argv = sys.argv[1:]

def handle(st):
    st["commands"].append([tool, *argv])
    if tool == "systemctl":
        if argv[:2] == ["--user", "is-active"]:
            return (0, "active\\n", "") if st["service_active"] else (3, "inactive\\n", "")
        if argv[:2] == ["--user", "start"]:
            st["service_active"] = True
            return 0, "", ""
    elif tool == "adb":
        if argv == ["devices"]:
            lines = ["List of devices attached"] + [f"{{s}}\\tdevice" for s in sorted(st["online_adb"])]
            return 0, "\\n".join(lines) + "\\n", ""
        if len(argv) >= 3 and argv[0] == "-s":
            serial = argv[1]
            rest = argv[2:]
            if rest == ["reverse", "--list"]:
                out = f"UsbFfs localabstract:gnirehtet tcp:{{st['port']}}\\n" if serial in st["reverse"] else ""
                return 0, out, ""
            if rest == ["reverse", "--remove", "localabstract:gnirehtet"]:
                if serial in st["reverse"]:
                    st["reverse"].remove(serial)
                return 0, "", ""
            if rest[:4] == ["shell", "ip", "-o", "addr"]:
                ip = st["tun0"].get(serial)
                if ip:
                    return 0, f"28: tun0    inet {{ip}} scope global tun0\\n", ""
                return 1, "", 'Device "tun0" does not exist.\\n'
            if rest[:3] == ["shell", "pm", "path"]:
                if st["apk_installed"].get(serial):
                    return 0, "package:/data/app/com.genymobile.gnirehtet/base.apk\\n", ""
                return 1, "", ""
            if rest == ["shell", "appops", "set", "com.genymobile.gnirehtet", "ACTIVATE_VPN", "allow"]:
                st.setdefault("vpn_allowed", {{}})[serial] = True
                return 0, "", ""
            if rest == ["shell", "dumpsys", "deviceidle", "whitelist", "+com.genymobile.gnirehtet"]:
                st.setdefault("deviceidle_whitelist", {{}})[serial] = True
                return 0, "Added: com.genymobile.gnirehtet\\n", ""
            if rest == ["shell", "dumpsys", "deviceidle", "whitelist"]:
                lines = ["system-excidle,com.android.providers.downloads,10042"]
                if st.get("deviceidle_whitelist", {{}}).get(serial):
                    lines.append("user,com.genymobile.gnirehtet,10345")
                return 0, "\\n".join(lines) + "\\n", ""
            if rest[:5] == ["shell", "cmd", "appops", "set", "com.genymobile.gnirehtet"] and len(rest) == 7 and rest[6] == "allow":
                st.setdefault("bg_ops", {{}}).setdefault(serial, {{}})[rest[5]] = "allow"
                return 0, "", ""
            if rest[:5] == ["shell", "cmd", "appops", "get", "com.genymobile.gnirehtet"] and len(rest) == 6:
                op = rest[5]
                mode = st.get("bg_ops", {{}}).get(serial, {{}}).get(op)
                if mode:
                    return 0, f"Uid mode: {{op}}: {{mode}}\\n", ""
                return 0, "No operations.\\n", ""
            if rest == ["shell", "am", "set-standby-bucket", "com.genymobile.gnirehtet", "active"]:
                st.setdefault("standby_bucket", {{}})[serial] = "10"
                return 0, "", ""
            if rest == ["shell", "am", "get-standby-bucket", "com.genymobile.gnirehtet"]:
                return 0, st.get("standby_bucket", {{}}).get(serial, "30") + "\\n", ""
            if rest[:2] == ["install", "-r"]:
                return 1, "", "bare adb install must not be called\\n"
    elif tool == "aapt2":
        if argv[:2] == ["dump", "badging"]:
            return 0, "package: name='com.genymobile.gnirehtet' versionCode='7' versionName='2.5'\\n", ""
    elif tool == "phonefarm":
        if argv[:1] == ["game-deploy"] and "--request" in argv:
            req_path = argv[argv.index("--request") + 1]
            out_dir = argv[argv.index("--out") + 1]
            serial = argv[argv.index("--serial") + 1]
            with open(req_path, encoding="utf-8") as rf:
                req = json.load(rf)
            st["install_requests"].append(req)
            os.makedirs(out_dir, exist_ok=True)
            if st.get("phonefarm_install_fail"):
                rep = {{"schema": "phonefarm/game-installation@1", "error": st["phonefarm_install_fail"]}}
                with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as of:
                    json.dump(rep, of)
                return 2, json.dumps(rep), ""
            st["apk_installed"][serial] = True
            rep = {{"schema": "phonefarm/game-installation@1", "installed": {{"status": "verified", "method": "package_installer"}}}}
            with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as of:
                json.dump(rep, of)
            return 0, json.dumps(rep), ""
    elif tool == "devlock":
        if argv[:1] == ["run"] and "--" in argv:
            st["devlock_calls"].append(list(argv))
            return 0, "", ""
    elif tool == "gnirehtet":
        if argv and argv[0] == "start":
            serial = argv[-1]
            if serial not in st["reverse"]:
                st["reverse"].append(serial)
            if st.get("vpn_allowed", {{}}).get(serial):
                st["tun0"][serial] = "10.0.0.2/32"
            return 0, "Starting client\\n", ""
        if argv and argv[0] == "stop":
            serial = argv[-1]
            st["tun0"].pop(serial, None)
            return 0, "Stopping client\\n", ""
    return 1, "", f"unexpected {{tool}} {{argv}}\\n"

if tool == "devlock" and argv[:1] == ["run"] and "--" in argv:
    update(handle)
    import subprocess
    inner = argv[argv.index("--") + 1:]
    proc = subprocess.run(inner)
    sys.exit(proc.returncode)

rc, out, err = update(handle)
if out:
    sys.stdout.write(out)
if err:
    sys.stderr.write(err)
sys.exit(rc)
"""


class TetheringParserTests(unittest.TestCase):
    def test_parsers_and_argv_validation(self):
        adb_out = "List of devices attached\nSER01\tdevice\nSER02\toffline\nSER03\tunauthorized\n"
        self.assertEqual(phone_tethering.parse_adb_devices(adb_out), {"SER01"})

        rev_out = "UsbFfs localabstract:gnirehtet tcp:31416\n"
        self.assertTrue(phone_tethering.parse_reverse_list(rev_out, 31416))
        self.assertFalse(phone_tethering.parse_reverse_list(rev_out, 31417))
        self.assertFalse(phone_tethering.parse_reverse_list("", 31416))

        tun_out = "28: tun0    inet 10.0.0.2/32 scope global tun0\\       valid_lft forever preferred_lft forever\n"
        self.assertEqual(phone_tethering.parse_tun0_output(0, tun_out), (True, "10.0.0.2/32"))
        self.assertEqual(phone_tethering.parse_tun0_output(1, 'Device "tun0" does not exist.'), (False, None))

        wl_out = "system-excidle,com.android.providers.downloads,10042\nuser,com.genymobile.gnirehtet,10345\n"
        self.assertTrue(phone_tethering.parse_deviceidle_whitelist(wl_out))
        self.assertFalse(phone_tethering.parse_deviceidle_whitelist("system-excidle,com.other.app,10001\n"))
        self.assertTrue(phone_tethering.parse_appops_allow("Uid mode: RUN_ANY_IN_BACKGROUND: allow\n", "RUN_ANY_IN_BACKGROUND"))
        self.assertFalse(phone_tethering.parse_appops_allow("No operations.\n", "RUN_ANY_IN_BACKGROUND"))
        self.assertFalse(phone_tethering.parse_appops_allow("RUN_IN_BACKGROUND: ignore\n", "RUN_IN_BACKGROUND"))
        self.assertEqual(phone_tethering.parse_standby_bucket(0, "5\n"), (True, "exempted(5)"))
        self.assertEqual(phone_tethering.parse_standby_bucket(0, "10\n"), (True, "active(10)"))
        self.assertEqual(phone_tethering.parse_standby_bucket(0, "active\n"), (True, "active"))
        self.assertEqual(phone_tethering.parse_standby_bucket(0, "30\n"), (False, "30"))
        self.assertEqual(phone_tethering.parse_standby_bucket(1, ""), (False, None))

        good = phone_tethering.validate_tethering_argv(
            ["--action", "enable", "--serial", "PH1", "--report", "@out/r.json", "--actor", "admin"]
        )
        self.assertEqual(good["--serial"], "PH1")
        for bad in (
            ["--action", "enable", "--serial", "PH1", "--adb", "/evil"],
            ["--action", "enable", "--serial", "PH1", "--gnirehtet-bin", "/evil"],
            ["--action", "enable", "--serial", "PH1", "--data-root", "/tmp"],
            ["--action", "bogus", "--serial", "PH1"],
            ["--action", "enable", "--serial", "bad serial"],
            ["--action", "enable", "--serial", "PH1", "--report", "/etc/passwd"],
        ):
            with self.assertRaises(ValueError):
                phone_tethering.validate_tethering_argv(bad)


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

    def _read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _write_state(self, st):
        self.state_path.write_text(json.dumps(st), encoding="utf-8")

    def _wait_job(self, jid, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code, st = self.request("GET", f"/jobs/{jid}", headers=self.admin_headers)
            if code == 200 and st.get("state") == "finished":
                return st
            time.sleep(0.1)
        self.fail(f"job {jid} did not finish within {timeout}s")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")

        self.state_path = self.tmp / "state.json"
        self._write_state({
            "service_active": False,
            "port": 31416,
            "online_adb": ["PH1"],
            "apk_installed": {"PH1": True},
            "reverse": [],
            "tun0": {},
            "commands": [],
            "install_requests": [],
            "devlock_calls": [],
            "phonefarm_install_fail": None,
        })

        fakebin = self.tmp / "fakebin"
        fakebin.mkdir()
        gdir = self.tmp / "gnirehtet"
        gdir.mkdir()

        def make_tool(path, tool):
            path.write_text(
                FAKE_TOOL_SCRIPT.format(python=sys.executable, state_path=str(self.state_path), tool=tool),
                encoding="utf-8",
            )
            path.chmod(path.stat().st_mode | stat.S_IXUSR)

        self.fake_adb = fakebin / "adb"
        self.fake_systemctl = fakebin / "systemctl"
        self.fake_aapt2 = fakebin / "aapt2"
        self.fake_phonefarm = fakebin / "phonefarm"
        self.fake_devlock = fakebin / "devlock"
        self.fake_gnir = gdir / "gnirehtet"
        make_tool(self.fake_adb, "adb")
        make_tool(self.fake_systemctl, "systemctl")
        make_tool(self.fake_aapt2, "aapt2")
        make_tool(self.fake_phonefarm, "phonefarm")
        make_tool(self.fake_devlock, "devlock")
        make_tool(self.fake_gnir, "gnirehtet")
        (gdir / "gnirehtet.apk").write_bytes(b"PK\x03\x04fake-apk")

        patch_path = mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"})
        patch_path.start()
        self.addCleanup(patch_path.stop)

        self.fleet = _FakeFleet([
            {"serial": "PH1", "transport": "adb", "online": True, "brand": "TestPhone", "model": "Model1", "os": "Android 15"},
            {"serial": "PH2", "transport": "adb", "online": False, "brand": "TestPhone", "model": "Model2", "os": "Android 15"},
        ])
        self.jobs = Jobs(
            root,
            {
                "fixture": (sys.executable, root),
                "adb": (str(self.fake_adb), root),
                "phonefarm": (str(self.fake_phonefarm), root),
                "devlock": (str(self.fake_devlock), root),
            },
            data_dir=root,
            max_running=2,
            gnirehtet_bin=str(self.fake_gnir),
        )
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}

        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: core.VIEW
        board._steer_pass = lambda: core.STEER
        board._lan_plain = True
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), self.fleet
        board.showcase_dir = str(self.tmp / "showcase")
        board.fails = collections.defaultdict(list)
        self.board = board

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(core.NoDevices(), self.jobs, core.ADMIN, board, fleet=self.fleet),
        )
        thread = start_http_server(server)

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
            self.jobs.dispatch.close()
        self.addCleanup(stop)
        self.address = server.server_address
        self.admin_headers = {"Authorization": f"Bearer {core.ADMIN}"}
        self.view_cookie = f"{dash.COOKIE}={board._cookie_val(core.VIEW)}"

    def test_leased_enable_disable_jobs_queue_behind_active_phone_job(self):
        # Unauthenticated write rejected
        code, _ = self.request("POST", "/tethering/phones/PH1/enable", {})
        self.assertEqual(code, 401)

        # Initial status: relay down, PH1 off, PH2 offline
        code, st = self.request("GET", "/tethering?refresh=1", headers=self.admin_headers)
        self.assertEqual(code, 200, st)
        self.assertTrue(st["available"])
        self.assertFalse(st["relay"]["running"])
        by_serial = {p["serial"]: p for p in st["phones"]}
        self.assertEqual(by_serial["PH1"]["state"], "off")
        self.assertFalse(by_serial["PH1"]["background_exempt"])
        self.assertEqual(by_serial["PH2"]["state"], "offline")
        self.assertIsNone(by_serial["PH2"]["background_exempt"])

        # Enable PH1 when APK is missing -> enqueues device_access=write job (202)
        s = self._read_state()
        s["apk_installed"]["PH1"] = False
        self._write_state(s)

        code, en = self.request("POST", "/tethering/phones/PH1/enable", {}, self.admin_headers)
        self.assertEqual(code, 202, en)
        self.assertEqual(en["job"]["bin"], "phone_tethering")
        self.assertEqual(en["job"]["device_access"], "write")
        self.assertIn("device:PH1", en["job"]["resources"])
        done_en = self._wait_job(en["job_id"])
        self.assertEqual(done_en["outcome"], "succeeded", done_en)

        code, st = self.request("GET", "/tethering?refresh=1", headers=self.admin_headers)
        self.assertTrue(st["relay"]["running"])
        ph1 = next(p for p in st["phones"] if p["serial"] == "PH1")
        self.assertTrue(ph1["active"])
        self.assertTrue(ph1["reverse"])
        self.assertEqual(ph1["tun0_ip"], "10.0.0.2/32")
        self.assertTrue(ph1["background_exempt"])
        self.assertEqual(
            ph1["background_exemption"],
            {
                "exempt": True,
                "deviceidle_whitelist": True,
                "run_any_in_background": True,
                "run_in_background": True,
                "standby_active": True,
                "standby_bucket": "active(10)",
            },
        )
        st_now = self._read_state()
        # APK installation reused phonefarm game-deploy (game-install-request@1), NOT bare adb install.
        self.assertFalse(any(cmd[:1] == ["adb"] and cmd[3:5] == ["install", "-r"] for cmd in st_now["commands"]))
        self.assertEqual(len(st_now["install_requests"]), 1)
        ireq = st_now["install_requests"][0]
        self.assertEqual(ireq["schema"], "phonefarm/game-install-request@1")
        self.assertEqual(ireq["recipe"]["package"], "com.genymobile.gnirehtet")
        self.assertEqual(ireq["recipe"]["version_code"], 7)
        self.assertEqual(ireq["assets"][0]["size"], len(b"PK\x03\x04fake-apk"))
        # ACTIVATE_VPN + all 4 background-exemption commands ran under devlock before gnirehtet start.
        cmds = st_now["commands"]
        start_idx = next(
            (i for i, c in enumerate(cmds) if c[:2] == ["gnirehtet", "start"] and c[-1] == "PH1"),
            None,
        )
        self.assertIsNotNone(start_idx, cmds)
        for expected_cmd in (
            ["adb", "-s", "PH1", "shell", "appops", "set", "com.genymobile.gnirehtet", "ACTIVATE_VPN", "allow"],
            ["adb", "-s", "PH1", "shell", "dumpsys", "deviceidle", "whitelist", "+com.genymobile.gnirehtet"],
            ["adb", "-s", "PH1", "shell", "cmd", "appops", "set", "com.genymobile.gnirehtet", "RUN_ANY_IN_BACKGROUND", "allow"],
            ["adb", "-s", "PH1", "shell", "cmd", "appops", "set", "com.genymobile.gnirehtet", "RUN_IN_BACKGROUND", "allow"],
            ["adb", "-s", "PH1", "shell", "am", "set-standby-bucket", "com.genymobile.gnirehtet", "active"],
        ):
            idx = next((i for i, c in enumerate(cmds) if c == expected_cmd), None)
            self.assertIsNotNone(idx, (expected_cmd, cmds))
            self.assertLess(idx, start_idx)
        # devlock wrapped prep commands and gnirehtet start (after phonefarm released its own lease).
        self.assertTrue(any("--serial" in dc and "PH1" in dc for dc in st_now["devlock_calls"]))

        # Now start a blocking capture job holding PH1 (device_access=write, resources=[device:PH1])
        gate = self.tmp / "release.gate"
        capture_code = f"import os, time\nwhile not os.path.exists({str(gate)!r}): time.sleep(0.05)\nprint('capture-done')\n"
        cap_spec = {
            "bin": "fixture",
            "argv": ["-c", capture_code],
            "label": "capture-on-ph1",
            "device_access": "write",
            "resources": ["device:PH1"],
        }
        code, cap_job = self.request("POST", "/jobs", None, {**self.admin_headers, "X-Job": json.dumps(cap_spec)})
        self.assertEqual(code, 200, cap_job)

        # Wait until capture job is actively running (claimed)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            _, cst = self.request("GET", f"/jobs/{cap_job['id']}", headers=self.admin_headers)
            if (cst.get("queue") or {}).get("state") == "claimed":
                break
            time.sleep(0.05)

        # Request disable on PH1 while capture is running -> MUST queue, MUST NOT cut network mid-capture!
        code, dis = self.request("POST", "/tethering/phones/PH1/disable", {}, self.admin_headers)
        self.assertEqual(code, 202, dis)
        dis_jid = dis["job_id"]
        time.sleep(0.4)

        _, dis_mid = self.request("GET", f"/jobs/{dis_jid}", headers=self.admin_headers)
        self.assertEqual((dis_mid.get("queue") or {}).get("state"), "queued", dis_mid)
        _, st_mid = self.request("GET", "/tethering?refresh=1", headers=self.admin_headers)
        ph1_mid = next(p for p in st_mid["phones"] if p["serial"] == "PH1")
        self.assertTrue(ph1_mid["active"], "tethering must stay active while capture job holds PH1")
        self.assertEqual(ph1_mid["active_job"]["job_id"], dis_jid)
        self.assertEqual(ph1_mid["active_job"]["state"], "queued")

        # Release capture job -> queued disable job runs next and cleanly disables PH1
        gate.write_text("go", encoding="utf-8")
        self.assertEqual(self._wait_job(cap_job["id"])["outcome"], "succeeded")
        self.assertEqual(self._wait_job(dis_jid)["outcome"], "succeeded")

        _, st_after = self.request("GET", "/tethering?refresh=1", headers=self.admin_headers)
        ph1_after = next(p for p in st_after["phones"] if p["serial"] == "PH1")
        self.assertFalse(ph1_after["active"])
        self.assertFalse(ph1_after["reverse"])
        self.assertFalse(ph1_after["tun0"])
        self.assertIsNone(ph1_after["active_job"])

        # Offline phone returns 404; invalid serial returns 400
        self.assertEqual(self.request("POST", "/tethering/phones/PH2/enable", {}, self.admin_headers)[0], 404)
        self.assertEqual(self.request("POST", "/tethering/phones/bad%20serial/enable", {}, self.admin_headers)[0], 400)

        # Verify audit records persisted by the worker jobs
        with sqlite3.connect(self.jobs.tethering.db_path) as db:
            actions = [r[0] for r in db.execute("SELECT action FROM tethering_audit ORDER BY id").fetchall()]
        self.assertEqual(actions, ["relay_start", "enable", "disable"])

        # When phonefarm install fails (e.g. confirmation timeout), job fails with phonefarm report error.
        s = self._read_state()
        s["apk_installed"]["PH1"] = False
        s["phonefarm_install_fail"] = "no answer within 120 s; the waiting commit was abandoned"
        self._write_state(s)
        code, fail_en = self.request("POST", "/tethering/phones/PH1/enable", {}, self.admin_headers)
        self.assertEqual(code, 202, fail_en)
        done_fail = self._wait_job(fail_en["job_id"])
        self.assertEqual(done_fail["outcome"], "failed")
        rep_path = Path(self.jobs.path(fail_en["job_id"], "out", "tethering-report.json"))
        rep = json.loads(rep_path.read_text(encoding="utf-8"))
        self.assertEqual(rep["code"], "apk_install_failed")
        self.assertIn("no answer within 120 s", rep["error"])

    def test_fleet_page_submits_leased_jobs_and_updates_status(self):
        base = f"http://{self.address[0]}:{self.address[1]}"
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1280, "height": 900})
            self.assertEqual(page.goto(base + "/dash/fleet").status, 200)
            page.click("#host-tools > summary")
            page.wait_for_selector('#tethering-list li[data-serial="PH1"]')

            # Relay is initially down, Start Relay button works directly after unlock; PH1 shows 后台豁免：未豁免
            self.assertIn("relay 未运行", page.text_content("#tethering-relay"))
            self.assertTrue(page.is_visible("#tethering-relay-start"))
            self.assertIn("后台豁免：未豁免", page.locator('#tethering-list li[data-serial="PH1"]').inner_text())

            # Click Enable on PH1 -> prompts steer unlock -> unlocks, submits leased job, polls until active
            page.click('#tethering-list li[data-serial="PH1"] button.tether-enable')
            page.wait_for_selector("form.tether-unlock input")
            page.fill("form.tether-unlock input", core.STEER)
            page.click('form.tether-unlock button[type="submit"]')
            page.wait_for_selector("#tethering-message a.tether-job-link")
            href = page.get_attribute("#tethering-message a.tether-job-link", "href")
            self.assertIn("/dash/jobs", href)
            self.assertIn("#job=", href)

            page.wait_for_selector('#tethering-list li[data-serial="PH1"][data-state="active"]', timeout=15000)
            row_text = page.locator('#tethering-list li[data-serial="PH1"]').inner_text()
            self.assertIn("已开启", row_text)
            self.assertIn("reverse：已建立", row_text)
            self.assertIn("tun0：10.0.0.2/32", row_text)
            self.assertIn("后台豁免：已豁免", row_text)
            self.assertIn("relay 运行中", page.text_content("#tethering-relay"))

            # Click Disable on PH1 -> submits leased job and returns to off
            page.click('#tethering-list li[data-serial="PH1"] button.tether-disable')
            page.wait_for_selector('#tethering-list li[data-serial="PH1"][data-state="off"]', timeout=15000)

            # Zero horizontal overflow at mobile width 390px
            page.set_viewport_size({"width": 390, "height": 844})
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"), 0)


if __name__ == "__main__":
    unittest.main()
