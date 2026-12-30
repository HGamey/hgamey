"""Tests for phone reverse tethering: status observation, direct relay start,
leased per-phone enable/disable platform jobs (device_access=write queueing),
audit persistence, and /dash/fleet UI."""
import collections
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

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

        self.assertEqual(
            phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:10347\n"),
            "10347",
        )
        self.assertEqual(
            phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:10347,99910347\n"),
            "10347",
        )
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.other.pkg uid:10001\n"))
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:10347;rm\n"))
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:bad;rm\n"))
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:10347,,99910347\n"))
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:10347,99910347,\n"))
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:,10347\n"))
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:\uff11\uff10\uff13\uff14\uff17\n"))
        self.assertIsNone(phone_tethering.parse_package_uid(0, "package:com.genymobile.gnirehtet uid:10347\n", package="bad;pkg"))
        self.assertIsNone(phone_tethering.parse_package_uid(1, "package:com.genymobile.gnirehtet uid:10347\n"))

    def test_coloros_security_exception_su_fallback_and_cgroup_unfreeze(self):
        """ColorOS 15 hardening:
        1. `SecurityException: MANAGE_APP_OPS_MODES` (and rc=0 Permission Denial) falls back to `su -c '...'`;
        2. Non-permission failures do NOT needlessly invoke `su -c`;
        3. Frozen `/sys/fs/cgroup/uid_<uid>/cgroup.freeze == 1` is detected and unfrozen to `0` via `su -c`;
        4. Non-root or missing cgroup file degrades gracefully without failing enable."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "audit.sqlite3")
            fake_bin = os.path.join(tmp, "gnirehtet")
            Path(fake_bin).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_bin, 0o755)

            state = {
                "appops": {},
                "deviceidle": False,
                "cgroup_frozen": "1",
                "elsa_xml": (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    "<filter-conf>\n"
                    '    <whitePkg name="com.coloros.soundrecorder" category="100"/>\n'
                    "</filter-conf>\n"
                ),
                "pushed": {},
                "commands": [],
            }

            def fake_runner(argv, **_kw):
                state["commands"].append(list(argv))
                if argv[:2] == ["systemctl", "--user"]:
                    return 0, "active\n", ""
                if argv == ["adb", "devices"]:
                    return 0, "List of devices attached\nPH-COLOROS\tdevice\n", ""
                if argv[:1] == [fake_bin] and argv[1] == "start":
                    return 0, "started\n", ""
                if argv[:3] == ["adb", "-s", "PH-COLOROS"]:
                    rest = argv[3:]
                    if rest == ["reverse", "--list"]:
                        return 0, "UsbFfs localabstract:gnirehtet tcp:31416\n", ""
                    if rest[:4] == ["shell", "ip", "-o", "addr"]:
                        return 0, "28: tun0 inet 10.0.0.2/32 scope global tun0\n", ""
                    if rest[:3] == ["shell", "pm", "path"]:
                        return 0, "package:/data/app/com.genymobile.gnirehtet/base.apk\n", ""
                    if rest == ["shell", "pm", "list", "packages", "-U", "com.genymobile.gnirehtet"]:
                        return 0, "package:com.genymobile.gnirehtet uid:10347\n", ""
                    if rest == ["shell", "getprop", "sys.hans.enable"]:
                        return 0, "true\n", ""
                    if len(rest) == 3 and rest[0] == "push":
                        state["pushed"][rest[2]] = Path(rest[1]).read_text(encoding="utf-8")
                        return 0, "1 file pushed\n", ""
                    # Direct uid-2000 appops, deviceidle & cgroup read fail with permission errors
                    if rest[:3] == ["shell", "appops", "set"] or rest[:4] == ["shell", "cmd", "appops", "set"]:
                        return 255, "", "java.lang.SecurityException: uid 2000 does not have android.permission.MANAGE_APP_OPS_MODES."
                    if rest == ["shell", "dumpsys", "deviceidle", "whitelist", "+com.genymobile.gnirehtet"]:
                        return 0, "", "java.lang.SecurityException: Permission Denial"
                    if rest == ["shell", "am", "set-standby-bucket", "com.genymobile.gnirehtet", "active"]:
                        return 0, "", ""
                    if rest == ["shell", "cat", "/sys/fs/cgroup/uid_10347/cgroup.freeze"]:
                        return 1, "", "cat: /sys/fs/cgroup/uid_10347/cgroup.freeze: Permission denied"
                    # su -c fallback succeeds cleanly
                    if len(rest) == 2 and rest[0] == "shell" and rest[1].startswith("su -c "):
                        inner = rest[1]
                        if f"cat {phone_tethering.OPLUS_ELSA_CONFIG_PATH}" in inner:
                            return 0, state["elsa_xml"], ""
                        if f"> {phone_tethering.OPLUS_ELSA_CONFIG_PATH}" in inner:
                            m_tmp = re.search(r"(/data/local/tmp/pf-elsa-[^\s'\";]+)", inner)
                            assert m_tmp and m_tmp.group(1) in state["pushed"]
                            state["elsa_xml"] = state["pushed"].pop(m_tmp.group(1))
                            return 0, "", ""
                        if "RUN_ANY_IN_BACKGROUND" in inner:
                            state["appops"]["RUN_ANY_IN_BACKGROUND"] = "allow"
                            return 0, "", ""
                        if "RUN_IN_BACKGROUND" in inner:
                            state["appops"]["RUN_IN_BACKGROUND"] = "allow"
                            return 0, "", ""
                        if "ACTIVATE_VPN" in inner:
                            state["appops"]["ACTIVATE_VPN"] = "allow"
                            return 0, "", ""
                        if "deviceidle" in inner and "whitelist" in inner:
                            state["deviceidle"] = True
                            return 0, "Added: com.genymobile.gnirehtet\n", ""
                        if "cat /sys/fs/cgroup/uid_10347/cgroup.freeze" in inner:
                            return 0, state["cgroup_frozen"] + "\n", ""
                        if "echo 0 > /sys/fs/cgroup/uid_10347/cgroup.freeze" in inner:
                            state["cgroup_frozen"] = "0"
                            return 0, "", ""
                        return 0, "", ""
                    # Probe queries
                    if rest == ["shell", "dumpsys", "deviceidle", "whitelist"]:
                        return 0, ("user,com.genymobile.gnirehtet,10347\n" if state["deviceidle"] else ""), ""
                    if rest[:5] == ["shell", "cmd", "appops", "get", "com.genymobile.gnirehtet"]:
                        op = rest[5]
                        mode = state["appops"].get(op)
                        return 0, (f"{op}: {mode}\n" if mode else "No operations.\n"), ""
                    if rest == ["shell", "am", "get-standby-bucket", "com.genymobile.gnirehtet"]:
                        return 0, "5\n", ""
                return 1, "", f"unexpected {argv}"

            res = phone_tethering._execute_phone_action(
                "enable", "PH-COLOROS",
                adb_bin="adb", gnirehtet_bin=fake_bin,
                service_name="gnirehtet-relay.service", port=31416,
                db_path=db_path, actor="test",
                runner=fake_runner, port_probe=lambda _p: True,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["phone"]["active"])
            self.assertTrue(res["phone"]["background_exempt"])
            self.assertEqual(state["cgroup_frozen"], "0")
            self.assertIn('<whitePkg name="com.genymobile.gnirehtet" category="100"/>', state["elsa_xml"])
            self.assertEqual(state["pushed"], {})
            self.assertEqual(state["appops"].get("RUN_ANY_IN_BACKGROUND"), "allow")
            self.assertEqual(state["appops"].get("RUN_IN_BACKGROUND"), "allow")
            self.assertEqual(state["appops"].get("ACTIVATE_VPN"), "allow")
            self.assertTrue(state["deviceidle"])
            with sqlite3.connect(db_path) as db:
                detail = db.execute("SELECT detail FROM tethering_audit ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.assertIn("hans_whitelist=updated", detail)
            self.assertIn("unfrozen_uid=10347", detail)

            # Second run is idempotent: already_exempt -> zero push / zero write
            before_cmds = len(state["commands"])
            res2 = phone_tethering._ensure_oplus_hans_whitelist(
                "adb", "PH-COLOROS", devlock_bin=None, owner=None, runner=fake_runner
            )
            self.assertEqual(res2, {"applicable": True, "exempt": True, "updated": False})
            self.assertEqual(len(state["commands"]) - before_cmds, 2)

            # Non-Oplus device (sys.hans.enable empty): never invokes su
            non_oplus_calls = []

            def non_oplus_runner(argv, **_kw):
                non_oplus_calls.append(list(argv))
                return 0, "\n", ""

            self.assertEqual(
                phone_tethering._ensure_oplus_hans_whitelist(
                    "adb", "PH-AOSP", devlock_bin=None, owner=None, runner=non_oplus_runner
                ),
                {"applicable": False, "exempt": False, "updated": False},
            )
            self.assertEqual(len(non_oplus_calls), 1)

            # XML upsert helper edge cases:
            # 1. Single-line valid XML inserts inside <filter-conf>, not before root
            one_line, st_one = phone_tethering._upsert_oplus_hans_whitelist_xml(
                '<filter-conf><whitePkg name="other" category="1"/></filter-conf>'
            )
            self.assertEqual(st_one, "added")
            root_one = ET.fromstring(one_line)
            self.assertEqual(root_one.tag, "filter-conf")
            self.assertTrue(
                any(
                    c.tag == "whitePkg"
                    and c.attrib.get("name") == phone_tethering.CLIENT_PACKAGE
                    and c.attrib.get("category") == "100"
                    for c in root_one
                )
            )
            # 2. Trailing comment containing </filter-conf> with no existing <whitePkg>
            trail_c, st_tc = phone_tethering._upsert_oplus_hans_whitelist_xml(
                "<filter-conf>\n    <version>1</version>\n</filter-conf>\n<!-- </filter-conf> -->\n"
            )
            self.assertEqual(st_tc, "added")
            root_tc = ET.fromstring(trail_c)
            self.assertEqual(root_tc.tag, "filter-conf")
            self.assertTrue(
                any(c.tag == "whitePkg" and c.attrib.get("name") == phone_tethering.CLIENT_PACKAGE for c in root_tc)
            )
            # 3. Nested <whitePkg> is not treated as direct child; direct child is added cleanly
            nested_xml, st_ne = phone_tethering._upsert_oplus_hans_whitelist_xml(
                '<filter-conf><section><whitePkg name="com.genymobile.gnirehtet" category="001"/></section></filter-conf>'
            )
            self.assertEqual(st_ne, "added")
            root_ne = ET.fromstring(nested_xml)
            self.assertTrue(
                any(
                    c.tag == "whitePkg"
                    and c.attrib.get("name") == phone_tethering.CLIENT_PACKAGE
                    and c.attrib.get("category") == "100"
                    for c in root_ne
                )
            )
            # 4. Upgrade category="001" -> "100", ignore commented-out tag
            upgraded, st_up = phone_tethering._upsert_oplus_hans_whitelist_xml(
                '<filter-conf>\n    <!-- <whitePkg name="com.genymobile.gnirehtet" category="100"/> -->\n'
                '    <whitePkg name="com.genymobile.gnirehtet" category="001"/>\n</filter-conf>\n'
            )
            self.assertEqual(st_up, "updated")
            self.assertIn('\n    <whitePkg name="com.genymobile.gnirehtet" category="100"/>\n', upgraded)
            comment_only, st_co = phone_tethering._upsert_oplus_hans_whitelist_xml(
                '<filter-conf>\n    <!-- <whitePkg name="com.genymobile.gnirehtet" category="100"/> -->\n'
                '    <whitePkg name="com.other.app" category="100"/>\n</filter-conf>\n'
            )
            self.assertEqual(st_co, "added")
            self.assertIn('\n    <whitePkg name="com.genymobile.gnirehtet" category="100"/>\n    <whitePkg name="com.other.app"', comment_only)
            # 5. Quoted '>' inside attributes updates existing tag in-place (no duplicate);
            #    numeric character entity in package name fails closed instead of adding duplicate
            quoted_gt, st_gt = phone_tethering._upsert_oplus_hans_whitelist_xml(
                '<filter-conf><whitePkg note="A > B" name="com.genymobile.gnirehtet" category="1"/></filter-conf>'
            )
            self.assertEqual(st_gt, "updated")
            root_gt = ET.fromstring(quoted_gt)
            gt_matches = [
                c for c in root_gt if c.tag == "whitePkg" and c.attrib.get("name") == phone_tethering.CLIENT_PACKAGE
            ]
            self.assertEqual(len(gt_matches), 1)
            self.assertEqual(gt_matches[0].attrib.get("category"), "100")
            self.assertEqual(gt_matches[0].attrib.get("note"), "A > B")
            self.assertEqual(
                phone_tethering._upsert_oplus_hans_whitelist_xml(
                    '<filter-conf><whitePkg name="com&#46;genymobile&#46;gnirehtet" category="1"/></filter-conf>'
                ),
                (None, "unmatched_existing"),
            )
            # 6. Reject malformed / truncated / double-root XML & invalid Android Application IDs
            for bad_xml in (
                "not xml",
                "<filter-conf><section></filter-conf>",
                "<filter-conf></filter-conf><broken",
                "<other-root></other-root>",
                "WARNING: su noise\n<filter-conf></filter-conf>",
            ):
                self.assertEqual(phone_tethering._upsert_oplus_hans_whitelist_xml(bad_xml), (None, "invalid_xml"))
            for bad_pkg in ("", 'com.bad"pkg', "com.bad;rm", "com.bad pkg", "com..demo", "...", "123", "com.123.app", "single"):
                self.assertEqual(
                    phone_tethering._upsert_oplus_hans_whitelist_xml("<filter-conf></filter-conf>", package=bad_pkg),
                    (None, "invalid_package"),
                )

            # Non-permission failures & success text MUST NOT invoke su fallback
            for rc_in, out_in, err_in in (
                (1, "", "Unknown operation"),
                (2, "", "Error: option is not allowed in this mode"),
                (0, "MANAGE_APP_OPS_MODES: granted\n", ""),
            ):
                calls = []

                def _np_runner(argv, **_kw):
                    calls.append(list(argv))
                    return rc_in, out_in, err_in

                rc_np, _, _, used_su = phone_tethering._run_shell_with_su_fallback(
                    "adb", "PH-X", ["cmd", "appops", "set", phone_tethering.CLIENT_PACKAGE, "RUN_IN_BACKGROUND", "allow"],
                    devlock_bin=None, owner=None, runner=_np_runner,
                )
                self.assertEqual(rc_np, rc_in)
                self.assertFalse(used_su)
                self.assertEqual(len(calls), 1)

            # Direct argv symmetrically shlex-quotes tokens containing spaces/metacharacters
            sym_calls = []

            def _sym_runner(argv, **_kw):
                sym_calls.append(list(argv))
                return 0, "ok\n", ""

            phone_tethering._run_shell_with_su_fallback(
                "adb", "PH-X", ["echo", "hello world;id"], devlock_bin=None, owner=None, runner=_sym_runner
            )
            self.assertEqual(sym_calls, [["adb", "-s", "PH-X", "shell", "echo", "'hello world;id'"]])

            # Multi-line dirty cgroup.freeze value ("1\n0\n") is rejected without write attempt
            dirty_cg_calls = []

            def dirty_cg_runner(argv, **_kw):
                dirty_cg_calls.append(list(argv))
                if "packages" in argv:
                    return 0, "package:com.genymobile.gnirehtet uid:10347\n", ""
                return 0, "1\n0\n", ""

            cg_dirty = phone_tethering._unfreeze_client_cgroup(
                "adb", "PH-DIRTY", devlock_bin=None, owner=None, runner=dirty_cg_runner
            )
            self.assertEqual(cg_dirty, {"checked": False, "uid": "10347", "was_frozen": False, "unfrozen": False})
            self.assertEqual(len(dirty_cg_calls), 2)

            # _run_cmd decodes UTF-8 safely under LC_ALL=C and returns rc=-1 on invalid UTF-8 bytes
            rc_utf8, out_utf8, _ = phone_tethering._run_cmd(
                [sys.executable, "-c", 'import sys; sys.stdout.buffer.write("<!-- 中文注释 -->\\n".encode("utf-8"))'],
                env={**os.environ, "LC_ALL": "C"},
            )
            self.assertEqual(rc_utf8, 0)
            self.assertIn("中文注释", out_utf8)
            rc_bad_utf8, out_bad_utf8, _ = phone_tethering._run_cmd(
                [sys.executable, "-c", 'import sys; sys.stdout.buffer.write(b"\\xff\\xfe<filter-conf/>")'],
            )
            self.assertEqual(rc_bad_utf8, -1)
            self.assertEqual(out_bad_utf8, "")

            # Missing cgroup file (e.g. older kernel) does NOT invoke su fallback
            missing_cg_calls = []

            def missing_cg_runner(argv, **_kw):
                missing_cg_calls.append(list(argv))
                if "packages" in argv:
                    return 0, "package:com.genymobile.gnirehtet uid:10347\n", ""
                return 1, "", "cat: /sys/fs/cgroup/uid_10347/cgroup.freeze: No such file or directory"

            cg_missing = phone_tethering._unfreeze_client_cgroup(
                "adb", "PH-OLDKERNEL", devlock_bin=None, owner=None, runner=missing_cg_runner
            )
            self.assertEqual(cg_missing, {"checked": False, "uid": "10347", "was_frozen": False, "unfrozen": False})
            self.assertEqual(len(missing_cg_calls), 2)

            # Non-root device with permission-denied cgroup.freeze degrades gracefully (no exception, no write attempt)
            non_root_calls = []

            def non_root_runner(argv, **_kw):
                non_root_calls.append(list(argv))
                if "packages" in argv:
                    return 0, "package:com.genymobile.gnirehtet uid:10347\n", ""
                if argv[-2:] == ["cat", "/sys/fs/cgroup/uid_10347/cgroup.freeze"]:
                    return 1, "", "Permission denied"
                return 127, "", "su: inaccessible or not found"

            cg_nr = phone_tethering._unfreeze_client_cgroup(
                "adb", "PH-NOROOT", devlock_bin=None, owner=None, runner=non_root_runner
            )
            self.assertEqual(cg_nr, {"checked": False, "uid": "10347", "was_frozen": False, "unfrozen": False})
            self.assertEqual(len(non_root_calls), 3)

    def test_oplus_hans_whitelist_real_file_faults_and_rollback(self):
        """Real filesystem + POSIX sh tests for `_ensure_oplus_hans_whitelist`:
        - Normal update preserves inode, updates XML cleanly, cleans temp/backup, uses ACTION_TIMEOUT_S;
        - Empty (0B), truncated (12B), and same-length corrupted (flipped first byte / 100->101) staging
          files are rejected by SHA-256 before truncating target;
        - Source read failure & partial 7B write failure roll back to exact 69B original;
        - Mid-write timeout after 7B written recovers exact 69B original via `finally` without blindly deleting `.bak`;
        - Double failure (7B write fails AND rollback fails) preserves intact 69B `.bak` and reports `backup_preserved`;
        - Symlink target is rejected untouched; pre-start write timeout still cleans remote staging files;
        - Host ENOSPC during staging write leaves no host temp file and does not crash `enable`."""
        orig_xml = (
            '<filter-conf>\n    <whitePkg name="com.other" category="1"/>\n</filter-conf>\n'
        )
        orig_bytes = orig_xml.encode("utf-8")

        def run_scenario(mode):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                dev_tmp_dir = tmp_path / "dev_tmp"
                dev_tmp_dir.mkdir()
                real_target = tmp_path / "sys_elsa_config_list.xml"
                real_target.write_bytes(orig_bytes)
                orig_inode = real_target.stat().st_ino
                target_arg = str(real_target)
                if mode == "symlink":
                    link_path = tmp_path / "sys_elsa_link.xml"
                    os.symlink(real_target, link_path)
                    target_arg = str(link_path)

                shim_dir = tmp_path / "shim_bin"
                shim_dir.mkdir()
                real_cat = shutil.which("cat")
                if mode in ("read_error", "partial_7b", "mid_write_timeout", "double_fail_rollback"):
                    flag_file = tmp_path / "cat_fail_once.flag"
                    flag_file.write_text("1", encoding="utf-8")
                    cat_shim = shim_dir / "cat"
                    if mode == "read_error":
                        cat_shim.write_text(
                            f"#!/bin/sh\n"
                            f'case "$1" in\n'
                            f"  {dev_tmp_dir}/pf-elsa-*.xml)\n"
                            f"    if [ -f {shlex.quote(str(flag_file))} ]; then\n"
                            f"      rm -f {shlex.quote(str(flag_file))}\n"
                            f'      echo "cat: read error" >&2\n'
                            f"      exit 1\n"
                            f"    fi;;\n"
                            f"esac\n"
                            f'exec {shlex.quote(real_cat)} "$@"\n',
                            encoding="utf-8",
                        )
                    elif mode == "partial_7b":
                        cat_shim.write_text(
                            f"#!/bin/sh\n"
                            f'case "$1" in\n'
                            f"  {dev_tmp_dir}/pf-elsa-*.xml)\n"
                            f"    if [ -f {shlex.quote(str(flag_file))} ]; then\n"
                            f"      rm -f {shlex.quote(str(flag_file))}\n"
                            f'      head -c 7 "$1"\n'
                            f"      exit 1\n"
                            f"    fi;;\n"
                            f"esac\n"
                            f'exec {shlex.quote(real_cat)} "$@"\n',
                            encoding="utf-8",
                        )
                    elif mode == "mid_write_timeout":
                        # Write 7 bytes then block until subprocess timeout kills it
                        cat_shim.write_text(
                            f"#!/bin/sh\n"
                            f'case "$1" in\n'
                            f"  {dev_tmp_dir}/pf-elsa-*.xml)\n"
                            f"    if [ -f {shlex.quote(str(flag_file))} ]; then\n"
                            f"      rm -f {shlex.quote(str(flag_file))}\n"
                            f'      head -c 7 "$1"\n'
                            f"      sleep 30\n"
                            f"      exit 1\n"
                            f"    fi;;\n"
                            f"esac\n"
                            f'exec {shlex.quote(real_cat)} "$@"\n',
                            encoding="utf-8",
                        )
                    else:  # double_fail_rollback: both write from .xml AND rollback from .bak fail
                        cat_shim.write_text(
                            f"#!/bin/sh\n"
                            f'case "$1" in\n'
                            f"  {dev_tmp_dir}/pf-elsa-*.xml)\n"
                            f'    head -c 7 "$1"\n'
                            f"    exit 1;;\n"
                            f"  {dev_tmp_dir}/pf-elsa-*.bak)\n"
                            f'    echo "cat: rollback ENOSPC" >&2\n'
                            f"    exit 1;;\n"
                            f"esac\n"
                            f'exec {shlex.quote(real_cat)} "$@"\n',
                            encoding="utf-8",
                        )
                    os.chmod(cat_shim, 0o755)

                timeouts = []
                mid_timeout_snapshot = {}

                def map_dev_path(p):
                    return p.replace("/data/local/tmp/", f"{dev_tmp_dir}/")

                def real_sh_runner(argv, **kw):
                    timeouts.append((argv, kw.get("timeout")))
                    rest = argv[3:] if argv[:3] == ["adb", "-s", "PH-FAULT"] else argv
                    if rest == ["shell", "getprop", "sys.hans.enable"]:
                        return 0, "true\n", ""
                    if len(rest) == 3 and rest[0] == "push":
                        src = Path(rest[1]).read_bytes()
                        dst = Path(map_dev_path(rest[2]))
                        if mode == "empty_tmp":
                            dst.write_bytes(b"")
                        elif mode == "short_12b":
                            dst.write_bytes(src[:12])
                        elif mode == "flip_first_byte":
                            dst.write_bytes(b"X" + src[1:])
                        elif mode == "tamper_101":
                            tampered = src.replace(b'category="100"', b'category="101"', 1)
                            assert len(tampered) == len(src)
                            dst.write_bytes(tampered)
                        else:
                            dst.write_bytes(src)
                        return 0, "pushed\n", ""
                    if len(rest) == 2 and rest[0] == "shell" and rest[1].startswith("su -c "):
                        inner = shlex.split(rest[1])[2]
                        mapped = map_dev_path(inner)
                        is_write_cmd = "cp " in mapped and "sha256sum" in mapped
                        is_cleanup_cmd = "if [ ! -e " in mapped and "sha256sum" in mapped
                        if mode == "write_timeout" and is_write_cmd:
                            return -1, "", "timed out"
                        env = dict(os.environ)
                        if mode in ("read_error", "partial_7b", "mid_write_timeout", "double_fail_rollback") and (
                            is_write_cmd or (mode == "double_fail_rollback" and is_cleanup_cmd)
                        ):
                            env["PATH"] = f"{shim_dir}:{env.get('PATH', '')}"
                        proc = subprocess.Popen(
                            ["/bin/sh", "-c", mapped],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            encoding="utf-8",
                            env=env,
                            start_new_session=True,
                        )
                        try:
                            out_p, err_p = proc.communicate(
                                timeout=(0.4 if mode == "mid_write_timeout" and is_write_cmd else 10.0)
                            )
                            return proc.returncode, out_p, err_p
                        except subprocess.TimeoutExpired as exc:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except OSError:
                                proc.kill()
                            proc.communicate()
                            mid_timeout_snapshot["target_bytes"] = real_target.read_bytes()
                            mid_timeout_snapshot["bak_files"] = {
                                p.name: p.read_bytes() for p in dev_tmp_dir.glob("*.bak")
                            }
                            return -1, "", str(exc)
                    if rest[:2] == ["shell", "rm"]:
                        for p in rest[3:]:
                            try:
                                os.unlink(map_dev_path(p))
                            except OSError:
                                pass
                        return 0, "", ""
                    return 1, "", f"unexpected {argv}"

                res = phone_tethering._ensure_oplus_hans_whitelist(
                    "adb",
                    "PH-FAULT",
                    devlock_bin=None,
                    owner=None,
                    runner=real_sh_runner,
                    target_path=target_arg,
                )
                leftover = {p.name: p.read_bytes() for p in dev_tmp_dir.iterdir()}
                return res, real_target.read_bytes(), real_target.stat().st_ino, orig_inode, leftover, timeouts, mid_timeout_snapshot

        # 1. Happy path: updated, inode preserved, exact XML valid, temp/backup cleaned, ACTION_TIMEOUT_S used
        res_ok, data_ok, ino_ok, orig_ino, leftover_ok, timeouts_ok, _ = run_scenario("ok")
        self.assertEqual(res_ok, {"applicable": True, "exempt": True, "updated": True})
        self.assertEqual(ino_ok, orig_ino)
        self.assertEqual(leftover_ok, {})
        root_ok = ET.fromstring(data_ok.decode("utf-8"))
        self.assertTrue(
            any(c.tag == "whitePkg" and c.attrib.get("name") == phone_tethering.CLIENT_PACKAGE and c.attrib.get("category") == "100" for c in root_ok)
        )
        su_timeouts = [t for a, t in timeouts_ok if len(a) >= 5 and a[4].startswith("su -c ")]
        self.assertTrue(su_timeouts and all(t == phone_tethering.ACTION_TIMEOUT_S for t in su_timeouts))

        # 2. All recoverable/rejected fault modes preserve/recover exact 69B original & inode and clean staging files
        for fault_mode in (
            "empty_tmp",
            "short_12b",
            "flip_first_byte",
            "tamper_101",
            "read_error",
            "partial_7b",
            "mid_write_timeout",
            "symlink",
            "write_timeout",
        ):
            res_f, data_f, ino_f, orig_ino_f, leftover_f, _, mid_snap = run_scenario(fault_mode)
            self.assertEqual(res_f, {"applicable": True, "exempt": False, "updated": False}, fault_mode)
            self.assertEqual(data_f, orig_bytes, fault_mode)
            self.assertEqual(ino_f, orig_ino_f, fault_mode)
            self.assertEqual(leftover_f, {}, fault_mode)
            if fault_mode == "mid_write_timeout":
                self.assertEqual(len(mid_snap["target_bytes"]), 7)
                self.assertEqual(list(mid_snap["bak_files"].values()), [orig_bytes])

        # 3. Double failure (7B partial write AND rollback both fail): disposable .xml deleted, intact 69B .bak PRESERVED
        res_df, _data_df, ino_df, orig_ino_df, leftover_df, _, _ = run_scenario("double_fail_rollback")
        self.assertFalse(res_df["updated"])
        self.assertEqual(res_df.get("backup_status"), "preserved")
        self.assertIn("backup_preserved", res_df)
        self.assertTrue(res_df["backup_preserved"].endswith(".bak"))
        self.assertEqual(ino_df, orig_ino_df)
        bak_name = os.path.basename(res_df["backup_preserved"])
        self.assertEqual(list(leftover_df.keys()), [bak_name])
        self.assertEqual(leftover_df[bak_name], orig_bytes)

        # 4. Host timeout while remote writer is STILL active, then late writer fails:
        #    flock prevents cleanup from racing or deleting .bak; late writer safely restores exact 69B original
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dev_tmp_dir = tmp_path / "dev_tmp"
            dev_tmp_dir.mkdir()
            real_target = tmp_path / "sys_elsa_config_list.xml"
            real_target.write_bytes(orig_bytes)
            orig_inode = real_target.stat().st_ino
            started_flag = tmp_path / "writer_at_7b.flag"
            release_flag = tmp_path / "release_writer.flag"
            shim_dir = tmp_path / "shim_bin"
            shim_dir.mkdir()
            real_cat = shutil.which("cat")
            cat_shim = shim_dir / "cat"
            cat_shim.write_text(
                f"#!/bin/sh\n"
                f'case "$1" in\n'
                f"  {dev_tmp_dir}/pf-elsa-*.xml)\n"
                f'    head -c 7 "$1"\n'
                f"    touch {shlex.quote(str(started_flag))}\n"
                f"    i=0\n"
                f"    while [ ! -f {shlex.quote(str(release_flag))} ] && [ $i -lt 100 ]; do\n"
                f"      sleep 0.05\n"
                f"      i=$((i + 1))\n"
                f"    done\n"
                f"    exit 1;;\n"
                f"esac\n"
                f'exec {shlex.quote(real_cat)} "$@"\n',
                encoding="utf-8",
            )
            os.chmod(cat_shim, 0o755)
            live_writer = []

            def map_p(p):
                return p.replace("/data/local/tmp/", f"{dev_tmp_dir}/")

            def late_writer_runner(argv, **_kw):
                rest = argv[3:] if argv[:3] == ["adb", "-s", "PH-LATE"] else argv
                if rest == ["shell", "getprop", "sys.hans.enable"]:
                    return 0, "true\n", ""
                if len(rest) == 3 and rest[0] == "push":
                    Path(map_p(rest[2])).write_bytes(Path(rest[1]).read_bytes())
                    return 0, "pushed\n", ""
                if len(rest) == 2 and rest[0] == "shell" and rest[1].startswith("su -c "):
                    inner = shlex.split(rest[1])[2]
                    mapped = map_p(inner)
                    is_write = "cp " in mapped and "sha256sum" in mapped
                    env = dict(os.environ)
                    if is_write:
                        env["PATH"] = f"{shim_dir}:{env.get('PATH', '')}"
                        proc = subprocess.Popen(
                            ["/bin/sh", "-c", mapped],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            env=env,
                        )
                        live_writer.append(proc)
                        deadline = time.monotonic() + 5.0
                        while not started_flag.exists() and time.monotonic() < deadline:
                            time.sleep(0.02)
                        # Simulate host timeout while remote writer stays alive
                        return -1, "", "host timed out while remote writer still running"
                    rc, out, err = phone_tethering._run_cmd(["/bin/sh", "-c", mapped], env=env, timeout=10.0)
                    return rc, out, err
                return 1, "", f"unexpected {argv}"

            try:
                res_late = phone_tethering._ensure_oplus_hans_whitelist(
                    "adb",
                    "PH-LATE",
                    devlock_bin=None,
                    owner=None,
                    runner=late_writer_runner,
                    target_path=str(real_target),
                )
                self.assertFalse(res_late["updated"])
                self.assertEqual(res_late.get("backup_status"), "unknown")
                self.assertNotIn("backup_preserved", res_late)
                self.assertIn("backup_candidate", res_late)
                # Writer is still running and intact 69B backup was NOT deleted
                self.assertEqual(len(live_writer), 1)
                self.assertIsNone(live_writer[0].poll())
                bak_files = list(dev_tmp_dir.glob("*.bak"))
                self.assertEqual(len(bak_files), 1)
                self.assertEqual(bak_files[0].read_bytes(), orig_bytes)
                # Release the late writer so it fails and performs its own rollback
                release_flag.write_text("go\n", encoding="utf-8")
                live_writer[0].communicate(timeout=5.0)
                self.assertEqual(live_writer[0].returncode, 14)
                self.assertEqual(real_target.read_bytes(), orig_bytes)
                self.assertEqual(real_target.stat().st_ino, orig_inode)
                self.assertEqual(list(dev_tmp_dir.iterdir()), [])
            finally:
                release_flag.write_text("go\n", encoding="utf-8")
                for p in live_writer:
                    if p.poll() is None:
                        p.kill()
                    p.communicate()

        # 5. Push failure + cleanup rejected MUST NOT report backup_preserved (backup was never created);
        #    write rejected + cleanup rejected reports backup_status="unknown" + backup_candidate (not backup_preserved)
        def push_fail_runner(argv, **_kw):
            rest = argv[3:]
            if rest == ["shell", "getprop", "sys.hans.enable"]:
                return 0, "true\n", ""
            if rest[0] == "shell" and rest[1].startswith("su -c ") and "cat " in rest[1]:
                return 0, orig_xml, ""
            if rest[0] == "push":
                return 1, "", "push denied"
            return 1, "", "rm denied"

        res_pf = phone_tethering._ensure_oplus_hans_whitelist(
            "adb", "PH-PF", devlock_bin=None, owner=None, runner=push_fail_runner
        )
        self.assertEqual(res_pf, {"applicable": True, "exempt": False, "updated": False})

        def write_and_cleanup_rejected_runner(argv, **_kw):
            rest = argv[3:]
            if rest == ["shell", "getprop", "sys.hans.enable"]:
                return 0, "true\n", ""
            if rest[0] == "shell" and rest[1].startswith("su -c ") and "cat " in rest[1] and "flock" not in rest[1]:
                return 0, orig_xml, ""
            if rest[0] == "push":
                return 0, "pushed\n", ""
            return 126, "", "su rejected"

        res_wcr = phone_tethering._ensure_oplus_hans_whitelist(
            "adb", "PH-WCR", devlock_bin=None, owner=None, runner=write_and_cleanup_rejected_runner
        )
        self.assertFalse(res_wcr["updated"])
        self.assertEqual(res_wcr.get("backup_status"), "unknown")
        self.assertIn("backup_candidate", res_wcr)
        self.assertNotIn("backup_preserved", res_wcr)

        # 6. 72-byte CRLF XML end-to-end through real `_run_cmd`: preserves exact raw bytes for SHA-256 and updates cleanly
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dev_tmp_dir = tmp_path / "dev_tmp"
            dev_tmp_dir.mkdir()
            crlf_bytes = orig_bytes.replace(b"\n", b"\r\n")
            self.assertEqual(len(crlf_bytes), len(orig_bytes) + 3)
            crlf_target = tmp_path / "sys_elsa_crlf.xml"
            crlf_target.write_bytes(crlf_bytes)
            orig_inode = crlf_target.stat().st_ino

            def crlf_real_run_cmd_runner(argv, **kw):
                rest = argv[3:] if argv[:3] == ["adb", "-s", "PH-CRLF"] else argv
                if rest == ["shell", "getprop", "sys.hans.enable"]:
                    return 0, "true\n", ""
                if len(rest) == 3 and rest[0] == "push":
                    dst = Path(rest[2].replace("/data/local/tmp/", f"{dev_tmp_dir}/"))
                    dst.write_bytes(Path(rest[1]).read_bytes())
                    return 0, "pushed\n", ""
                if len(rest) == 2 and rest[0] == "shell" and rest[1].startswith("su -c "):
                    inner = shlex.split(rest[1])[2].replace("/data/local/tmp/", f"{dev_tmp_dir}/")
                    return phone_tethering._run_cmd(["/bin/sh", "-c", inner], timeout=kw.get("timeout", 10.0))
                return 1, "", f"unexpected {argv}"

            res_crlf = phone_tethering._ensure_oplus_hans_whitelist(
                "adb",
                "PH-CRLF",
                devlock_bin=None,
                owner=None,
                runner=crlf_real_run_cmd_runner,
                target_path=str(crlf_target),
            )
            self.assertEqual(res_crlf, {"applicable": True, "exempt": True, "updated": True})
            self.assertEqual(crlf_target.stat().st_ino, orig_inode)
            updated_crlf = crlf_target.read_bytes()
            self.assertIn(b"\r\n", updated_crlf)
            root_crlf = ET.fromstring(updated_crlf.decode("utf-8"))
            self.assertTrue(
                any(
                    c.tag == "whitePkg"
                    and c.attrib.get("name") == phone_tethering.CLIENT_PACKAGE
                    and c.attrib.get("category") == "100"
                    for c in root_crlf
                )
            )
            self.assertEqual(list(dev_tmp_dir.iterdir()), [])

        # 3. Host ENOSPC during staging write: cleans host temp file and does not raise
        with tempfile.TemporaryDirectory() as tmp:
            created = []
            real_mkstemp = tempfile.mkstemp

            def tracked_mkstemp(*args, **kwargs):
                kwargs["dir"] = tmp
                fd, path = real_mkstemp(*args, **kwargs)
                created.append(path)
                return fd, path

            class _FullFile:
                def __init__(self, fd):
                    self._fd = fd

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    os.close(self._fd)
                    return False

                def write(self, _data):
                    raise OSError(28, "No space left on device")

            def enospc_runner(argv, **_kw):
                rest = argv[3:]
                if rest == ["shell", "getprop", "sys.hans.enable"]:
                    return 0, "true\n", ""
                if rest[0] == "shell" and rest[1].startswith("su -c "):
                    return 0, orig_xml, ""
                return 1, "", "should not reach push"

            with mock.patch.object(phone_tethering.tempfile, "mkstemp", side_effect=tracked_mkstemp), \
                 mock.patch.object(phone_tethering.os, "fdopen", side_effect=lambda fd, *_a, **_kw: _FullFile(fd)):
                res_enospc = phone_tethering._ensure_oplus_hans_whitelist(
                    "adb", "PH-ENOSPC", devlock_bin=None, owner=None, runner=enospc_runner
                )
            self.assertEqual(res_enospc, {"applicable": True, "exempt": False, "updated": False})
            self.assertEqual(len(created), 1)
            self.assertFalse(os.path.exists(created[0]))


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

            # No write can be started until explicitly unlocked.
            self.assertTrue(page.is_disabled("#tethering-relay-start"))
            self.assertTrue(page.is_disabled('#tethering-list li[data-serial="PH1"] button.tether-enable'))
            page.click("#tethering-access")
            page.fill("#steer-password", core.STEER)
            page.click("#unlock-submit")
            page.click('#tethering-list li[data-serial="PH1"] button.tether-enable')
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
