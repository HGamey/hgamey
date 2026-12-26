"""Tests for restart-safe deployment:
1. deploy.py automatically installs a KillMode=process systemd drop-in and runs daemon-reload
   before stopping services whose KillMode is not already 'process' (and leaves compliant units untouched).
2. job_runtime._worker_command pins the realpath of job_runtime.py across symlink release flips.
3. End-to-end node_launch + node_service SIGTERM restart preserves:
   - an actively running job (survives stop, symlink release switch, and new service re-attaches & finalizes);
   - an in-flight `preparing` job (SIGTERM drains intake cleanly so it commits as `queued`, not `failed`,
     and runs to completion after the new service starts).
"""
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


NODE = Path(__file__).resolve().parents[1]
REPO = NODE.parents[1]
if str(NODE) not in sys.path:
    sys.path.insert(0, str(NODE))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import deploy
import job_runtime


TOKEN = "restart-preserves-jobs-test-credential-not-prod"


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class KillModeDropinTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="killmode-test-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()

    def test_missing_killmode_writes_dropin_and_reloads_once(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if "show" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="LoadState=loaded\nKillMode=control-group\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        config = {
            "stop": [["systemctl", "--user", "stop", "hgamey-hub.service", "hgamey-node-b.service"]],
        }
        updated = deploy.ensure_systemd_killmode(config, home=self.home, runner=fake_run)
        self.assertEqual([u["unit"] for u in updated], ["hgamey-hub.service", "hgamey-node-b.service"])
        for unit in ("hgamey-hub.service", "hgamey-node-b.service"):
            dropin = self.home / ".config/systemd/user" / f"{unit}.d" / deploy.KILLMODE_DROPIN_NAME
            self.assertTrue(dropin.is_file(), dropin)
            text = dropin.read_text(encoding="utf-8")
            self.assertIn("[Service]", text)
            self.assertIn("KillMode=process", text)
        reloads = [c for c in calls if "daemon-reload" in c]
        self.assertEqual(reloads, [["systemctl", "--user", "daemon-reload"]])

    def test_existing_killmode_process_does_nothing(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if "show" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="LoadState=loaded\nKillMode=process\n", stderr="")
            raise AssertionError(f"unexpected call: {argv}")

        config = {
            "stop": [["systemctl", "--user", "stop", "hgamey-center.service"]],
        }
        updated = deploy.ensure_systemd_killmode(config, home=self.home, runner=fake_run)
        self.assertEqual(updated, [])
        self.assertFalse((self.home / ".config/systemd/user").exists())
        self.assertEqual(len(calls), 1)
        self.assertIn("show", calls[0])

    def test_mixed_units_only_patches_non_process_unit(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if "show" in argv:
                unit = argv[-1]
                mode = "process" if unit == "ok.service" else "mixed"
                return subprocess.CompletedProcess(argv, 0, stdout=f"LoadState=loaded\nKillMode={mode}\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        config = {"stop": [["systemctl", "--user", "stop", "ok.service", "legacy"]]}
        updated = deploy.ensure_systemd_killmode(config, home=self.home, runner=fake_run)
        self.assertEqual([u["unit"] for u in updated], ["legacy.service"])
        self.assertFalse((self.home / ".config/systemd/user/ok.service.d").exists())
        self.assertTrue((self.home / ".config/systemd/user/legacy.service.d" / deploy.KILLMODE_DROPIN_NAME).is_file())
        self.assertEqual([c for c in calls if "daemon-reload" in c], [["systemctl", "--user", "daemon-reload"]])

    def test_not_found_unit_does_not_write_dropin(self):
        def fake_run(argv, **kwargs):
            if "show" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="LoadState=not-found\nKillMode=control-group\n", stderr="")
            raise AssertionError(f"unexpected call: {argv}")

        config = {"stop": [["systemctl", "--user", "stop", "missing.service"]]}
        updated = deploy.ensure_systemd_killmode(config, home=self.home, runner=fake_run)
        self.assertEqual(updated, [])
        self.assertFalse((self.home / ".config/systemd/user").exists())

    def test_non_systemd_stop_is_noop(self):
        config = {"stop": [["sudo", "-n", "/bin/launchctl", "bootout", "system/com.hgamey.node"]]}
        updated = deploy.ensure_systemd_killmode(config, home=self.home, runner=lambda *a, **k: self.fail("should not run"))
        self.assertEqual(updated, [])

    def test_worker_command_uses_realpath_across_release_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            rel_a = root / "releases/rev-a/node"
            rel_a.mkdir(parents=True)
            real_rt = rel_a / "job_runtime.py"
            real_rt.write_text("# stub\n", encoding="utf-8")
            link = root / "harness-ops"
            link.symlink_to(root / "releases/rev-a")
            sym_rt = str(link / "node/job_runtime.py")
            with patch.object(job_runtime, "__file__", sym_rt):
                cmd = job_runtime._worker_command("/tmp/job", 7)
            self.assertEqual(cmd[1], str(real_rt))
            self.assertNotIn("harness-ops", cmd[1])


FAKE_PHONEFARM = r"""
import json, os, pathlib, sys, time
args = sys.argv[1:]
if args[:1] == ["runtime-info"]:
    print(json.dumps({
        "schema": "phonefarm/runtime-identity@1",
        "program": "phonefarm",
        "package_version": "fixture",
        "build": {"source_revision": "a" * 40, "source_dirty": False, "target": "fixture", "profile": "test"},
        "supported_protocols": [],
    }))
    sys.exit(0)
if args[:1] == ["lease"]:
    print(json.dumps({"schema_version": 1, "status": "clear", "entries": []}))
    sys.exit(0)
if args[:1] == ["serve"]:
    # Exit cleanly when parent closes stdin.
    sys.stdin.read()
    sys.exit(0)
if args[:1] == ["wait-flag"]:
    started = pathlib.Path(args[1])
    release = pathlib.Path(args[2])
    out = pathlib.Path(os.environ["PF_JOB_OUT"])
    started.write_text(str(os.getpid()), encoding="utf-8")
    deadline = time.monotonic() + 30
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    (out / "result.txt").write_text(f"survived-pid={os.getpid()}\n", encoding="utf-8")
    print("completed-ok", flush=True)
    sys.exit(0)
if args[:1] == ["quick"]:
    out = pathlib.Path(os.environ["PF_JOB_OUT"])
    (out / "quick.txt").write_text("prepared-then-ran\n", encoding="utf-8")
    print("quick-ok", flush=True)
    sys.exit(0)
if args[:1] == ["count"]:
    out = pathlib.Path(os.environ["PF_JOB_OUT"])
    with (out / "runs.log").open("a", encoding="utf-8") as fh:
        fh.write(f"run:{os.getpid()}\n")
    print("count-ok", flush=True)
    sys.exit(0)
sys.exit(2)
"""


class EndToEndRestartSurvivalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="restart-survival-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.config_dir = self.root / "config"
        self.data = self.root / "data"
        self.pf_dir = self.root / "phonefarm"
        self.gol_dir = self.root / "game_opt_loop"
        for d in (self.home, self.config_dir, self.data, self.pf_dir, self.gol_dir):
            d.mkdir(parents=True)

        # Fake phonefarm + game_opt_loop executables
        pf = self.pf_dir / "phonefarm"
        pf.write_text("#!" + sys.executable + "\n" + FAKE_PHONEFARM, encoding="utf-8")
        pf.chmod(0o755)
        gol = self.gol_dir / "game_opt_loop"
        gol.write_text(
            "#!" + sys.executable + "\n"
            "import json, sys\n"
            "if sys.argv[1:2] == ['runtime-info']:\n"
            "    print(json.dumps({'schema':'phonefarm/runtime-identity@1','program':'game_opt_loop',"
            "'package_version':'fixture','build':{'source_revision':'a'*40,'source_dirty':False,"
            "'target':'fixture','profile':'test'},'supported_protocols':[]}))\n"
            "    sys.exit(0)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        gol.chmod(0o755)

        self.token_file = self.config_dir / "node.token"
        self.token_file.write_text(TOKEN + "\n", encoding="utf-8")
        self.port = _free_port()
        self.launch_cfg = self.config_dir / "launch.json"
        self.launch_cfg.write_text(json.dumps({
            "schema": "hgamey/node-launch@1",
            "node_token_file": str(self.token_file),
            "service_args": [
                "--phonefarm", str(self.pf_dir),
                "--game-opt-loop", str(self.gol_dir),
                "--data-dir", str(self.data),
                "--host", "127.0.0.1",
                "--port", str(self.port),
            ],
        }), encoding="utf-8")

        self.env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "HG_CONFIG_DIR": str(self.config_dir),
            "HG_NODE_PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=3)

    def _copy_release(self, dest_dir: Path, revision: str):
        node_dir = dest_dir / "node"
        node_dir.mkdir(parents=True, exist_ok=True)
        for src in NODE.glob("*.py"):
            shutil.copyfile(src, node_dir / src.name)
        shutil.copyfile(NODE / "run_node.sh", node_dir / "run_node.sh")
        (node_dir / "run_node.sh").chmod(0o755)
        (node_dir / "runtime-build.json").write_text(json.dumps({
            "schema": "hgamey/source-build@1",
            "repository": "HGamey/hgamey",
            "revision": revision,
            "dirty": False,
        }), encoding="utf-8")
        return node_dir

    def _start_launcher(self, cursor: Path, tag: str):
        log = self.root / f"launcher-{tag}.log"
        fh = log.open("wb")
        self.addCleanup(fh.close)
        proc = subprocess.Popen(
            ["/bin/sh", str(cursor / "node/run_node.sh"), "--no-tunnel",
             "--workdir", str(self.root / "work"), "--config", str(self.launch_cfg)],
            cwd=str(self.root),
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.procs.append(proc)
        return proc, log

    def _call(self, method, path, body=b"", headers=None, timeout=15):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        hdrs = {"Authorization": f"Bearer {TOKEN}", **(headers or {})}
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, raw
        finally:
            conn.close()

    def _wait_ready(self, proc, log, *, expected_revision=None):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.assertIsNone(proc.poll(), log.read_text(errors="replace")[-3000:])
            try:
                st, raw = self._call("GET", "/node", timeout=2)
                if st == 200:
                    info = json.loads(raw)
                    rev = (info.get("service") or {}).get("runtime", {}).get("build", {}).get("revision")
                    if expected_revision is None or rev == expected_revision:
                        return info
            except OSError:
                pass
            time.sleep(0.1)
        self.fail("service did not become ready:\n" + log.read_text(errors="replace")[-3000:])

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def test_running_job_survives_service_restart_and_release_flip(self):
        rev1, rev2 = "1" * 40, "2" * 40
        r1 = self.root / "releases/rev-1"
        r2 = self.root / "releases/rev-2"
        self._copy_release(r1, rev1)
        self._copy_release(r2, rev2)
        cursor = self.root / "harness-ops"
        cursor.symlink_to(r1)

        proc1, log1 = self._start_launcher(cursor, "v1")
        node1 = self._wait_ready(proc1, log1, expected_revision=rev1)
        nid = node1["node_id"]

        started_flag = self.root / "job-started.flag"
        release_flag = self.root / "job-release.flag"
        spec = {
            "bin": "phonefarm",
            "argv": ["wait-flag", str(started_flag), str(release_flag)],
            "label": "survive-restart-test",
            "device_access": "none",
        }
        st, raw = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec), "X-Expected-Node-ID": nid})
        self.assertEqual(st, 200, raw)
        jid = json.loads(raw)["id"]

        # Wait until child process is running
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not started_flag.exists():
            time.sleep(0.05)
        self.assertTrue(started_flag.exists(), "job child did not start")
        child_pid = int(started_flag.read_text().strip())

        # Flip symlink to rev-2 and stop launcher 1 (simulating systemd KillMode=process stop)
        tmp_link = self.root / ".harness-ops.new"
        tmp_link.symlink_to(r2)
        os.replace(tmp_link, cursor)

        proc1.terminate()
        self.assertEqual(proc1.wait(timeout=15), 128 + signal.SIGTERM)

        # While service is completely stopped, the job's child process is STILL ALIVE!
        self.assertTrue(self._pid_alive(child_pid), "running job child died during service stop!")

        # Start launcher 2 on rev-2
        proc2, log2 = self._start_launcher(cursor, "v2")
        self._wait_ready(proc2, log2, expected_revision=rev2)

        # New service observes the surviving running job cleanly
        st, raw = self._call("GET", f"/jobs/{jid}", headers={"X-Expected-Node-ID": nid})
        self.assertEqual(st, 200)
        mid = json.loads(raw)
        self.assertEqual(mid["state"], "running", mid)
        self.assertTrue((mid.get("execution") or {}).get("worker_alive"), mid)

        # Allow the job to finish; new service must finalize it as succeeded with exit=0 and intact output!
        release_flag.write_text("go\n", encoding="utf-8")
        deadline = time.monotonic() + 15
        final = None
        while time.monotonic() < deadline:
            st, raw = self._call("GET", f"/jobs/{jid}", headers={"X-Expected-Node-ID": nid})
            final = json.loads(raw)
            if final["state"] == "finished" and (final.get("queue") or {}).get("state") == "done":
                break
            time.sleep(0.1)
        self.assertIsNotNone(final)
        self.assertEqual(final["phase"], "finished", final)
        self.assertEqual(final["outcome"], "succeeded", final)
        self.assertEqual(final["exit"], 0, final)
        self.assertFalse(final.get("lost"), final)
        st, out_bytes = self._call("GET", f"/jobs/{jid}/out?path=result.txt", headers={"X-Expected-Node-ID": nid})
        self.assertEqual(st, 200)
        self.assertEqual(out_bytes.decode("utf-8"), f"survived-pid={child_pid}\n")

    def test_preparing_job_drains_cleanly_on_sigterm_and_runs_after_restart(self):
        rev1 = "3" * 40
        r1 = self.root / "releases/rev-prep"
        node_dir = self._copy_release(r1, rev1)
        prep_entered = self.root / "prep-entered.flag"
        # Wrap job_preparation.prepare so it signals entry and takes 1.2s — long enough for SIGTERM to hit mid-prepare!
        prep_file = node_dir / "job_preparation.py"
        prep_file.write_text(
            prep_file.read_text(encoding="utf-8")
            + f"\n_orig_prepare = prepare\n"
            + f"def prepare(*args, **kwargs):\n"
            + f"    import pathlib, time\n"
            + f"    pathlib.Path({str(prep_entered)!r}).write_text('in-prep')\n"
            + f"    time.sleep(1.2)\n"
            + f"    return _orig_prepare(*args, **kwargs)\n",
            encoding="utf-8",
        )
        cursor = self.root / "harness-ops-prep"
        cursor.symlink_to(r1)

        proc1, log1 = self._start_launcher(cursor, "prep1")
        node1 = self._wait_ready(proc1, log1, expected_revision=rev1)
        nid = node1["node_id"]

        result = {}

        def submit_worker():
            spec = {"bin": "phonefarm", "argv": ["quick"], "label": "prep-drain-test", "device_access": "none"}
            try:
                st, raw = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec), "X-Expected-Node-ID": nid}, timeout=20)
                result["status"] = st
                result["body"] = json.loads(raw)
            except Exception as exc:
                result["error"] = repr(exc)

        t = threading.Thread(target=submit_worker)
        t.start()

        # Wait until _prepare is actively running, then SIGTERM the launcher!
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not prep_entered.exists():
            time.sleep(0.02)
        self.assertTrue(prep_entered.exists(), "POST /jobs did not enter _prepare")

        proc1.terminate()
        self.assertEqual(proc1.wait(timeout=15), 128 + signal.SIGTERM)
        t.join(timeout=10)

        self._assert_service_exited_cleanly(log1)
        self.assertNotIn("error", result, result)
        self.assertEqual(result.get("status"), 200, result)
        jid = result["body"]["id"]

        # Restart launcher; the drained job must NOT be failed ("input preparation was interrupted") — it runs and succeeds!
        proc2, log2 = self._start_launcher(cursor, "prep2")
        self._wait_ready(proc2, log2, expected_revision=rev1)

        deadline = time.monotonic() + 15
        final = None
        while time.monotonic() < deadline:
            st, raw = self._call("GET", f"/jobs/{jid}", headers={"X-Expected-Node-ID": nid})
            final = json.loads(raw)
            if final["state"] == "finished" and (final.get("queue") or {}).get("state") == "done":
                break
            time.sleep(0.1)
        self.assertEqual(final["outcome"], "succeeded", final)
        self.assertEqual(final["exit"], 0, final)
        st, out_bytes = self._call("GET", f"/jobs/{jid}/out?path=quick.txt", headers={"X-Expected-Node-ID": nid})
        self.assertEqual(st, 200)
        self.assertEqual(out_bytes.decode("utf-8"), "prepared-then-ran\n")

    def test_sigterm_flushes_in_flight_response_without_waiting_on_idle_keepalive(self):
        rev1 = "4" * 40
        r1 = self.root / "releases/rev-flush"
        node_dir = self._copy_release(r1, rev1)
        prep_entered = self.root / "flush-prep-entered.flag"
        prep_file = node_dir / "job_preparation.py"
        prep_file.write_text(
            prep_file.read_text(encoding="utf-8")
            + f"\n_orig_prepare = prepare\n"
            + f"def prepare(*args, **kwargs):\n"
            + f"    import pathlib, time\n"
            + f"    pathlib.Path({str(prep_entered)!r}).write_text('in-prep')\n"
            + f"    time.sleep(0.3)\n"
            + f"    return _orig_prepare(*args, **kwargs)\n",
            encoding="utf-8",
        )
        # Delay between sending HTTP headers and writing the JSON body so main()'s
        # drain_intake() wakes up before the HTTP handler finishes writing its reply.
        ns_file = node_dir / "node_service.py"
        ns_src = ns_file.read_text(encoding="utf-8")
        needle = 'self.end_headers()\n            if not getattr(self, "_head_only", False):\n                self.wfile.write(data)'
        self.assertIn(needle, ns_src)
        ns_file.write_text(
            ns_src.replace(
                needle,
                'self.end_headers()\n            if self.command == "POST" and self.path.startswith("/jobs"): time.sleep(0.25)\n            if not getattr(self, "_head_only", False):\n                self.wfile.write(data)',
                1,
            ),
            encoding="utf-8",
        )
        cursor = self.root / "harness-ops-flush"
        cursor.symlink_to(r1)

        proc1, log1 = self._start_launcher(cursor, "flush1")
        node1 = self._wait_ready(proc1, log1, expected_revision=rev1)
        nid = node1["node_id"]

        # Hold an idle HTTP/1.1 keep-alive connection open to verify shutdown does not
        # block on idle sockets for the full 5s request-drain timeout.
        idle = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            idle.request("GET", "/health", headers={"Connection": "keep-alive"})
            resp = idle.getresponse()
            self.assertEqual(resp.status, 200)
            resp.read()

            result = {}

            def submit_worker():
                spec = {"bin": "phonefarm", "argv": ["quick"], "label": "flush-test", "device_access": "none"}
                try:
                    st, raw = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec), "X-Expected-Node-ID": nid}, timeout=20)
                    result["status"] = st
                    result["body"] = json.loads(raw)
                except Exception as exc:
                    result["error"] = repr(exc)

            t = threading.Thread(target=submit_worker)
            t.start()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not prep_entered.exists():
                time.sleep(0.02)
            self.assertTrue(prep_entered.exists(), "POST /jobs did not enter _prepare")

            t0 = time.monotonic()
            proc1.terminate()
            rc = proc1.wait(timeout=15)
            elapsed = time.monotonic() - t0
            t.join(timeout=10)

            self.assertEqual(rc, 128 + signal.SIGTERM)
            self._assert_service_exited_cleanly(log1)
            self.assertNotIn("error", result, result)
            self.assertEqual(result.get("status"), 200, result)
            self.assertIn("id", result.get("body") or {}, result)
            # Should finish shortly after 0.3s prepare + 0.25s flush, nowhere near the 5s drain cap.
            self.assertLess(elapsed, 4.0, f"shutdown waited too long ({elapsed:.2f}s), likely blocked on idle keep-alive")
        finally:
            idle.close()

    def _assert_service_exited_cleanly(self, log_path):
        text = log_path.read_text(encoding="utf-8", errors="replace")
        self.assertRegex(
            text,
            r"node-launch: service stopped pid=\d+ rc=0\b",
            f"service child did not exit cleanly (rc=0) before launcher SIGKILL:\n{text[-1500:]}",
        )

    def test_shutdown_budget_coordination_and_overlong_prepare_exits_cleanly(self):
        import node_launch
        import node_service

        # Production constants must leave room for accept-loop stop, intake drain,
        # response flush, and teardown before node_launch escalates to SIGKILL.
        self.assertGreaterEqual(
            node_service.SHUTDOWN_BUDGET_S,
            node_service.INTAKE_DRAIN_CAP_S + node_service.RESPONSE_FLUSH_CAP_S + 0.5,
        )
        self.assertGreaterEqual(
            node_launch.STOP_SECONDS,
            node_service.SHUTDOWN_BUDGET_S + 4.0,
        )

        # Case 1: Near-cap prepare + near-cap response flush with scaled budgets ->
        # client receives 200 + job ID AND launcher records service child rc=0 (not -9).
        rev1 = "5" * 40
        r1 = self.root / "releases/rev-budget"
        node_dir = self._copy_release(r1, rev1)
        prep_entered = self.root / "budget-prep-entered.flag"
        prep_file = node_dir / "job_preparation.py"
        prep_file.write_text(
            prep_file.read_text(encoding="utf-8")
            + f"\n_orig_prepare = prepare\n"
            + f"def prepare(*args, **kwargs):\n"
            + f"    import pathlib, time\n"
            + f"    pathlib.Path({str(prep_entered)!r}).write_text('in-prep')\n"
            + f"    time.sleep(0.85)\n"
            + f"    return _orig_prepare(*args, **kwargs)\n",
            encoding="utf-8",
        )
        nl_file = node_dir / "node_launch.py"
        nl_file.write_text(
            nl_file.read_text(encoding="utf-8").replace("STOP_SECONDS = 36", "STOP_SECONDS = 3.0", 1),
            encoding="utf-8",
        )
        ns_file = node_dir / "node_service.py"
        ns_src = ns_file.read_text(encoding="utf-8")
        ns_src = ns_src.replace("SHUTDOWN_BUDGET_S = 31.0", "SHUTDOWN_BUDGET_S = 2.0", 1)
        ns_src = ns_src.replace("INTAKE_DRAIN_CAP_S = 25.0", "INTAKE_DRAIN_CAP_S = 1.0", 1)
        ns_src = ns_src.replace("RESPONSE_FLUSH_CAP_S = 5.0", "RESPONSE_FLUSH_CAP_S = 0.5", 1)
        needle = 'self.end_headers()\n            if not getattr(self, "_head_only", False):\n                self.wfile.write(data)'
        self.assertIn(needle, ns_src)
        ns_src = ns_src.replace(
            needle,
            'self.end_headers()\n            if self.command == "POST" and self.path.startswith("/jobs"): time.sleep(0.35)\n            if not getattr(self, "_head_only", False):\n                self.wfile.write(data)',
            1,
        )
        ns_file.write_text(ns_src, encoding="utf-8")
        cursor = self.root / "harness-ops-budget"
        cursor.symlink_to(r1)

        proc1, log1 = self._start_launcher(cursor, "budget1")
        node1 = self._wait_ready(proc1, log1, expected_revision=rev1)
        nid = node1["node_id"]
        result = {}

        def submit_worker():
            spec = {"bin": "phonefarm", "argv": ["quick"], "label": "budget-fit", "device_access": "none"}
            try:
                st, raw = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec), "X-Expected-Node-ID": nid}, timeout=15)
                result["status"] = st
                result["body"] = json.loads(raw)
            except Exception as exc:
                result["error"] = repr(exc)

        t = threading.Thread(target=submit_worker)
        t.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not prep_entered.exists():
            time.sleep(0.02)
        self.assertTrue(prep_entered.exists())

        proc1.terminate()
        self.assertEqual(proc1.wait(timeout=15), 128 + signal.SIGTERM)
        t.join(timeout=10)
        self._assert_service_exited_cleanly(log1)
        self.assertNotIn("error", result, result)
        self.assertEqual(result.get("status"), 200, result)
        self.assertIn("id", result.get("body") or {}, result)

        # Case 2: Overlong prepare (5s > INTAKE_DRAIN_CAP_S=1.0s) times out intake cleanly
        # without adding RESPONSE_FLUSH_CAP_S and exits rc=0 before STOP_SECONDS=3.0s.
        prep_entered2 = self.root / "budget-overlong-entered.flag"
        prep_file.write_text(
            prep_file.read_text(encoding="utf-8").replace(str(prep_entered), str(prep_entered2)).replace("time.sleep(0.85)", "time.sleep(5.0)"),
            encoding="utf-8",
        )
        proc2, log2 = self._start_launcher(cursor, "budget2")
        node2 = self._wait_ready(proc2, log2, expected_revision=rev1)
        nid2 = node2["node_id"]
        def submit_overlong():
            try:
                self._call(
                    "POST", "/jobs", b"",
                    {"X-Job": json.dumps({"bin": "phonefarm", "argv": ["quick"], "label": "overlong", "device_access": "none"}),
                     "X-Expected-Node-ID": nid2},
                    timeout=15,
                )
            except Exception:
                pass

        t2 = threading.Thread(target=submit_overlong, daemon=True)
        t2.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not prep_entered2.exists():
            time.sleep(0.02)
        self.assertTrue(prep_entered2.exists())

        t0 = time.monotonic()
        proc2.terminate()
        self.assertEqual(proc2.wait(timeout=15), 128 + signal.SIGTERM)
        elapsed2 = time.monotonic() - t0
        self._assert_service_exited_cleanly(log2)
        self.assertLess(elapsed2, 2.5, f"overlong prepare shutdown took {elapsed2:.2f}s (expected clean exit ~1s)")

    def test_sigterm_during_worker_launch_handoff_preserves_job_without_replay(self):
        rev1 = "6" * 40
        r1 = self.root / "releases/rev-handoff"
        node_dir = self._copy_release(r1, rev1)
        handoff_entered = self.root / "handoff-entered.flag"

        # Inject a 3.0s pause right after launch.json is published and before Popen runs:
        # this exceeds any short close() cap (like 2s) while staying well inside the
        # remaining shutdown budget when no prepare is stuck.
        jr_file = node_dir / "job_runtime.py"
        jr_src = jr_file.read_text(encoding="utf-8")
        needle = 'log_fd = _open_file(store, jid + "/log", os.O_WRONLY | os.O_CREAT | os.O_APPEND)'
        self.assertIn(needle, jr_src)
        jr_file.write_text(
            jr_src.replace(
                needle,
                f"import pathlib as _p; _p.Path({str(handoff_entered)!r}).write_text(jid); time.sleep(3.0)\n        " + needle,
                1,
            ),
            encoding="utf-8",
        )
        cursor = self.root / "harness-ops-handoff"
        cursor.symlink_to(r1)

        proc1, log1 = self._start_launcher(cursor, "handoff1")
        node1 = self._wait_ready(proc1, log1, expected_revision=rev1)
        nid = node1["node_id"]

        spec = {"bin": "phonefarm", "argv": ["count"], "label": "handoff-test", "device_access": "none"}
        st, raw = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec), "X-Expected-Node-ID": nid}, timeout=15)
        self.assertEqual(st, 200, raw)
        jid = json.loads(raw)["id"]

        # Wait until dispatcher has written launch.json and is paused right before Popen.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not handoff_entered.exists():
            time.sleep(0.02)
        self.assertTrue(handoff_entered.exists(), "dispatcher did not enter launch.json -> Popen handoff window")

        # Send SIGTERM mid-handoff: service must let the in-flight launch handoff complete
        # and exit cleanly (rc=0), rather than killing the daemon dispatcher thread early.
        proc1.terminate()
        self.assertEqual(proc1.wait(timeout=20), 128 + signal.SIGTERM)
        self._assert_service_exited_cleanly(log1)

        # Restart launcher; the job must complete once as done/succeeded with intact output.
        proc2, log2 = self._start_launcher(cursor, "handoff2")
        self._wait_ready(proc2, log2, expected_revision=rev1)

        deadline = time.monotonic() + 15
        final = None
        while time.monotonic() < deadline:
            st, raw = self._call("GET", f"/jobs/{jid}", headers={"X-Expected-Node-ID": nid})
            final = json.loads(raw)
            if final["state"] == "finished" and (final.get("queue") or {}).get("state") == "done":
                break
            time.sleep(0.1)
        self.assertIsNotNone(final)
        self.assertEqual(final["outcome"], "succeeded", final)
        self.assertEqual(final["exit"], 0, final)
        self.assertFalse(final.get("lost"), final)
        st, out_bytes = self._call("GET", f"/jobs/{jid}/out?path=runs.log", headers={"X-Expected-Node-ID": nid})
        self.assertEqual(st, 200)
        lines = [line for line in out_bytes.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"expected job to execute exactly once, got: {lines!r}")

    def test_sigterm_while_submit_waits_for_worker_launch_handoff_preserves_both_jobs(self):
        rev1 = "7" * 40
        r1 = self.root / "releases/rev-handoff-contended"
        node_dir = self._copy_release(r1, rev1)
        handoff_entered = self.root / "contended-handoff-entered.flag"
        submit_b_waiting = self.root / "contended-submit-b-waiting.flag"

        # Scaled budgets mirroring production (27s launch handoff > 25s intake cap,
        # while well inside 31s service / 36s launcher budget).
        nl_file = node_dir / "node_launch.py"
        nl_file.write_text(
            nl_file.read_text(encoding="utf-8").replace("STOP_SECONDS = 36", "STOP_SECONDS = 6.0", 1),
            encoding="utf-8",
        )
        ns_file = node_dir / "node_service.py"
        ns_src = ns_file.read_text(encoding="utf-8")
        ns_src = ns_src.replace("SHUTDOWN_BUDGET_S = 31.0", "SHUTDOWN_BUDGET_S = 4.0", 1)
        ns_src = ns_src.replace("INTAKE_DRAIN_CAP_S = 25.0", "INTAKE_DRAIN_CAP_S = 1.0", 1)
        ns_src = ns_src.replace("RESPONSE_FLUSH_CAP_S = 5.0", "RESPONSE_FLUSH_CAP_S = 0.5", 1)
        ns_file.write_text(ns_src, encoding="utf-8")

        # Pause job A for 1.8s (> INTAKE_DRAIN_CAP_S=1.0s) after writing launch.json,
        # before Popen creates the worker.
        jr_file = node_dir / "job_runtime.py"
        jr_src = jr_file.read_text(encoding="utf-8")
        needle = 'log_fd = _open_file(store, jid + "/log", os.O_WRONLY | os.O_CREAT | os.O_APPEND)'
        self.assertIn(needle, jr_src)
        jr_file.write_text(
            jr_src.replace(
                needle,
                f"import pathlib as _p\n"
                f"        if not _p.Path({str(handoff_entered)!r}).exists():\n"
                f"            _p.Path({str(handoff_entered)!r}).write_text(jid)\n"
                f"            time.sleep(1.8)\n"
                f"        " + needle,
                1,
            ),
            encoding="utf-8",
        )

        # Signal right before submit B blocks on file_lock(self.intake_path).
        jd_file = node_dir / "job_dispatch.py"
        jd_src = jd_file.read_text(encoding="utf-8")
        jd_needle = "        try:\n            with file_lock(self.intake_path):"
        self.assertIn(jd_needle, jd_src)
        jd_file.write_text(
            jd_src.replace(
                jd_needle,
                f"        try:\n"
                f"            if spec.get('label') == 'contended-b':\n"
                f"                import pathlib as _p; _p.Path({str(submit_b_waiting)!r}).write_text('waiting')\n"
                f"            with file_lock(self.intake_path):",
                1,
            ),
            encoding="utf-8",
        )

        cursor = self.root / "harness-ops-contended"
        cursor.symlink_to(r1)

        proc1, log1 = self._start_launcher(cursor, "contended1")
        node1 = self._wait_ready(proc1, log1, expected_revision=rev1)
        nid = node1["node_id"]

        # Submit job A and wait until dispatcher holds intake.lock inside launch.json -> Popen.
        spec_a = {"bin": "phonefarm", "argv": ["count"], "label": "contended-a", "device_access": "none"}
        st, raw = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec_a), "X-Expected-Node-ID": nid}, timeout=15)
        self.assertEqual(st, 200, raw)
        jid_a = json.loads(raw)["id"]

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not handoff_entered.exists():
            time.sleep(0.02)
        self.assertTrue(handoff_entered.exists(), "job A did not enter launch handoff")

        # Submit job B concurrently so it blocks on intake.lock behind job A's launch.
        res_b = {}

        def submit_b():
            spec_b = {"bin": "phonefarm", "argv": ["quick"], "label": "contended-b", "device_access": "none"}
            try:
                s, r = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec_b), "X-Expected-Node-ID": nid}, timeout=15)
                res_b["status"] = s
                res_b["body"] = json.loads(r)
            except Exception as exc:
                res_b["error"] = repr(exc)

        tb = threading.Thread(target=submit_b)
        tb.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not submit_b_waiting.exists():
            time.sleep(0.02)
        self.assertTrue(submit_b_waiting.exists(), "job B did not queue behind intake.lock")
        time.sleep(0.05)

        # Send SIGTERM while A is mid-launch (> INTAKE_DRAIN_CAP_S) and B is waiting on intake.lock.
        proc1.terminate()
        self.assertEqual(proc1.wait(timeout=20), 128 + signal.SIGTERM)
        tb.join(timeout=10)

        self._assert_service_exited_cleanly(log1)
        self.assertNotIn("error", res_b, res_b)
        self.assertEqual(res_b.get("status"), 200, res_b)
        jid_b = res_b["body"]["id"]

        # Restart launcher; job A must succeed once with intact output, and job B must also succeed.
        proc2, log2 = self._start_launcher(cursor, "contended2")
        self._wait_ready(proc2, log2, expected_revision=rev1)

        for jid in (jid_a, jid_b):
            deadline = time.monotonic() + 15
            final = None
            while time.monotonic() < deadline:
                st, raw = self._call("GET", f"/jobs/{jid}", headers={"X-Expected-Node-ID": nid})
                final = json.loads(raw)
                if final["state"] == "finished" and (final.get("queue") or {}).get("state") == "done":
                    break
                time.sleep(0.1)
            self.assertIsNotNone(final)
            self.assertEqual(final["outcome"], "succeeded", (jid, final))
            self.assertEqual(final["exit"], 0, (jid, final))
            self.assertFalse(final.get("lost"), (jid, final))

        st, out_a = self._call("GET", f"/jobs/{jid_a}/out?path=runs.log", headers={"X-Expected-Node-ID": nid})
        self.assertEqual(st, 200)
        lines_a = [line for line in out_a.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines_a), 1, f"expected job A to execute exactly once, got: {lines_a!r}")
        st, out_b = self._call("GET", f"/jobs/{jid_b}/out?path=quick.txt", headers={"X-Expected-Node-ID": nid})
        self.assertEqual(st, 200)
        self.assertEqual(out_b.decode("utf-8"), "prepared-then-ran\n")

    def test_sigterm_dispatcher_waiting_for_prepare_does_not_start_launch_after_close(self):
        rev1 = "8" * 40
        r1 = self.root / "releases/rev-close-race"
        node_dir = self._copy_release(r1, rev1)
        prep_b_entered = self.root / "close-race-prep-b.flag"
        dispatch_waiting_lock = self.root / "close-race-dispatch-waiting.flag"
        a_launch_attempted = self.root / "close-race-a-launch.flag"

        nl_file = node_dir / "node_launch.py"
        nl_file.write_text(
            nl_file.read_text(encoding="utf-8").replace("STOP_SECONDS = 36", "STOP_SECONDS = 5.0", 1),
            encoding="utf-8",
        )
        ns_file = node_dir / "node_service.py"
        ns_src = ns_file.read_text(encoding="utf-8")
        ns_src = ns_src.replace("SHUTDOWN_BUDGET_S = 31.0", "SHUTDOWN_BUDGET_S = 2.5", 1)
        ns_src = ns_src.replace("INTAKE_DRAIN_CAP_S = 25.0", "INTAKE_DRAIN_CAP_S = 1.0", 1)
        ns_src = ns_src.replace("RESPONSE_FLUSH_CAP_S = 5.0", "RESPONSE_FLUSH_CAP_S = 0.5", 1)
        ns_file.write_text(ns_src, encoding="utf-8")

        # Hold intake.lock inside job B's intake section for 1.2s (just past INTAKE_DRAIN_CAP_S=1.0s)
        # so B releases intake.lock right AFTER begin_close() sets _closed.
        jd_file = node_dir / "job_dispatch.py"
        jd_src = jd_file.read_text(encoding="utf-8")
        submit_needle = "        try:\n            with file_lock(self.intake_path):"
        self.assertIn(submit_needle, jd_src)
        jd_src = jd_src.replace(
            submit_needle,
            f"        try:\n"
            f"            with file_lock(self.intake_path):\n"
            f"                if spec.get('label') == 'slow-b':\n"
            f"                    import pathlib as _p; _p.Path({str(prep_b_entered)!r}).write_text('b-in-intake')\n"
            f"                    time.sleep(1.2)",
            1,
        )

        # Make job A's launch() block on intake.lock only once job B holds intake.lock,
        # and signal right before launch(A) enters file_lock(self.intake_path).
        jd_needle = "    def launch(self, row):\n        with file_lock(self.intake_path):"
        self.assertIn(jd_needle, jd_src)
        jd_file.write_text(
            jd_src.replace(
                jd_needle,
                f"    def launch(self, row):\n"
                f"        import pathlib as _p\n"
                f"        if (row.get('spec') or {{}}).get('label') == 'queued-a' and not _p.Path({str(dispatch_waiting_lock)!r}).exists():\n"
                f"            _dl = time.monotonic() + 10\n"
                f"            while not _p.Path({str(prep_b_entered)!r}).exists() and time.monotonic() < _dl:\n"
                f"                time.sleep(0.01)\n"
                f"            _p.Path({str(dispatch_waiting_lock)!r}).write_text(row['job_id'])\n"
                f"        with file_lock(self.intake_path):",
                1,
            ),
            encoding="utf-8",
        )

        # If job A erroneously entered job_runtime.launch() during shutdown, delay 1.5s
        # between launch.json and Popen (which would strand it on exit) and record a flag.
        jr_file = node_dir / "job_runtime.py"
        jr_src = jr_file.read_text(encoding="utf-8")
        jr_needle = 'log_fd = _open_file(store, jid + "/log", os.O_WRONLY | os.O_CREAT | os.O_APPEND)'
        self.assertIn(jr_needle, jr_src)
        jr_file.write_text(
            jr_src.replace(
                jr_needle,
                f"import pathlib as _p\n"
                f"        if _p.Path({str(prep_b_entered)!r}).exists() and not _p.Path({str(a_launch_attempted)!r}).exists():\n"
                f"            _p.Path({str(a_launch_attempted)!r}).write_text(jid)\n"
                f"            time.sleep(1.5)\n"
                f"        " + jr_needle,
                1,
            ),
            encoding="utf-8",
        )

        cursor = self.root / "harness-ops-close-race"
        cursor.symlink_to(r1)

        proc1, log1 = self._start_launcher(cursor, "closerace1")
        node1 = self._wait_ready(proc1, log1, expected_revision=rev1)
        nid = node1["node_id"]

        # Submit job A (accepted, dispatcher claims it and waits for B to hold intake.lock).
        spec_a = {"bin": "phonefarm", "argv": ["count"], "label": "queued-a", "device_access": "none"}
        st, raw = self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec_a), "X-Expected-Node-ID": nid}, timeout=15)
        self.assertEqual(st, 200, raw)
        jid_a = json.loads(raw)["id"]

        # Submit job B so B enters prepare (holding intake.lock for 1.2s) and dispatcher blocks on intake.lock.
        def submit_b():
            try:
                spec_b = {"bin": "phonefarm", "argv": ["quick"], "label": "slow-b", "device_access": "none"}
                self._call("POST", "/jobs", b"", {"X-Job": json.dumps(spec_b), "X-Expected-Node-ID": nid}, timeout=15)
            except Exception:
                pass

        tb = threading.Thread(target=submit_b, daemon=True)
        tb.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not dispatch_waiting_lock.exists():
            time.sleep(0.02)
        self.assertTrue(dispatch_waiting_lock.exists(), "dispatcher did not block on intake.lock behind B")
        time.sleep(0.05)

        # Send SIGTERM: drain_intake times out at 1.0s -> begin_close() sets _closed ->
        # at 1.2s B releases intake.lock -> dispatcher must NOT start launch(A) after _closed!
        proc1.terminate()
        self.assertEqual(proc1.wait(timeout=15), 128 + signal.SIGTERM)
        self._assert_service_exited_cleanly(log1)
        self.assertFalse(
            (self.data / "jobs" / jid_a / "launch.json").exists(),
            "job A wrote launch.json after dispatcher close was already signaled",
        )
        self.assertFalse(a_launch_attempted.exists(), "job A entered job_runtime.launch() after close")

        # Clean up prep_b_entered so restart launches job A normally without injected delay.
        prep_b_entered.unlink(missing_ok=True)
        proc2, log2 = self._start_launcher(cursor, "closerace2")
        self._wait_ready(proc2, log2, expected_revision=rev1)

        deadline = time.monotonic() + 15
        final = None
        while time.monotonic() < deadline:
            st, raw = self._call("GET", f"/jobs/{jid_a}", headers={"X-Expected-Node-ID": nid})
            final = json.loads(raw)
            if final["state"] == "finished" and (final.get("queue") or {}).get("state") == "done":
                break
            time.sleep(0.1)
        self.assertIsNotNone(final)
        self.assertEqual(final["outcome"], "succeeded", final)
        self.assertEqual(final["exit"], 0, final)
        self.assertFalse(final.get("lost"), final)
        st, out_a = self._call("GET", f"/jobs/{jid_a}/out?path=runs.log", headers={"X-Expected-Node-ID": nid})
        self.assertEqual(st, 200)
        lines_a = [line for line in out_a.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines_a), 1, f"expected job A to execute exactly once, got: {lines_a!r}")


if __name__ == "__main__":
    unittest.main()
