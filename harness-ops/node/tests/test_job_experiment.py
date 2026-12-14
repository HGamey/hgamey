"""A job with bin `experiment` runs a script of the experiments repository at a pinned commit.

The repository is a local bare one. The node fetches the commit into its mirror, unpacks it into the
job's input directory and runs the entry with the node's program paths in its environment. Jobs are
submitted with the real pf-node CLI. No devices; harmless host workers only.
"""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

NODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(NODE))
from node_fleet import FleetState  # noqa: E402
from node_service import Jobs, make_handler  # noqa: E402

ADMIN = "experiment-fixture-admin-token-0123456789"
PROBE = """import json, os, sys
keys = ("PF_EXPERIMENT_COMMIT", "PHONEFARM_BIN", "PF_ROOT", "GAME_OPT_LOOP_BIN", "DEVLOCK_LABEL", "PF_JOB_RESEARCH",
        "HG_DATA_ROOT", "HG_JOBS_DIR", "HG_DATASET_ARCHIVE")
value = {"cwd": os.getcwd(), "argv": sys.argv[1:], **{key: os.environ.get(key) for key in keys}}
open(os.path.join(os.environ["PF_JOB_OUT"], "probe.json"), "w").write(json.dumps(value))
print("probe ok")
"""


def git(*args, cwd=None):
    return subprocess.run(["git", "-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class ExperimentJobTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        source = self.tmp / "experiments"
        (source / "probe").mkdir(parents=True)
        (source / "probe" / "run.py").write_text(PROBE)
        (source / "probe" / "run.sh").write_text('echo "sh $1" > "$PF_JOB_OUT/sh.txt"\n')
        git("init", "-q", "-b", "main", str(source))
        git("add", ".", cwd=source)
        git("commit", "-qm", "probe", cwd=source)
        self.commit = git("rev-parse", "HEAD", cwd=source)
        self.remote = self.tmp / "experiments.git"
        git("clone", "-q", "--bare", str(source), str(self.remote))
        root = str(self.tmp / "node")
        bins = {"experiment": (sys.executable, root),
                "phonefarm": ("/opt/fixture/phonefarm/phonefarm", "/opt/fixture/phonefarm"),
                "game_opt_loop": ("/opt/fixture/gol/game_opt_loop", "/opt/fixture/gol")}
        self.archive_dir = self.tmp / "dataset-archive"
        self.archive_dir.mkdir()
        from artifact_io import SafeRoot
        self.archive_root = SafeRoot(str(self.archive_dir))
        self.addCleanup(self.archive_root.close)
        self.jobs = Jobs(root, bins, experiment_url=str(self.remote), dataset_archive=self.archive_root)
        lease = patch.object(self.jobs.leases, "snapshot", return_value={
            "schema_version": 1, "status": "clear", "entries": [], "error": None})
        lease.start()
        self.addCleanup(lease.stop)
        fleet = FleetState(root, str(self.tmp / "locks"), str(self.tmp / "shots"))
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(None, self.jobs, ADMIN, fleet=fleet))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
            if self.jobs.dispatch.thread:
                self.jobs.dispatch.thread.join(timeout=10)
            for close in (self.jobs.games.close, self.jobs.directory.close, fleet.close, self.jobs._read_root.close):
                close()
        self.addCleanup(stop)
        self.address = server.server_address
        self.node_id = self.jobs.games.node_id

    def call(self, method, path, body=None):
        connection = http.client.HTTPConnection(*self.address, timeout=10)
        headers = {"Authorization": f"Bearer {ADMIN}", "X-Expected-Node-ID": self.node_id}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, None if body is None else json.dumps(body).encode(), headers)
        response = connection.getresponse()
        raw = response.read()
        connection.close()
        return response.status, json.loads(raw) if raw else None

    def pf(self, *args, client_env=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("PF_")}
        env.update(PF_NODE_URL="http://%s:%d" % self.address, PF_NODE_TOKEN=ADMIN, PF_NODE_ID=self.node_id)
        env.update(client_env or {})
        done = subprocess.run([sys.executable, str(NODE / "pf-node"), *args], env=env, capture_output=True,
                              text=True, timeout=120, cwd=self.tmp)
        return done.returncode, done.stdout.strip(), done.stderr

    def finished(self, jid):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            value = self.jobs.status(jid)
            if value["state"] == "finished":
                return value
            time.sleep(.05)
        self.fail(f"experiment job did not finish: {self.jobs.status(jid)}")

    def test_pinned_commit_runs_with_the_node_programs_and_the_research(self):
        identity = self.call("GET", "/node")[1]
        self.assertIn("jobs.experiment-v1", identity["capabilities"])
        self.assertEqual(identity["execution"]["experiments"], {"url": str(self.remote)})
        write = {"schema": "phonefarm/research-write@1", "operation_id": "exp-task", "base_revision": None,
                 "data": {"title": "超分 A/B", "objective": "验证实验任务"}, "actor_label": None, "reason": None}
        self.assertEqual(self.call("POST", "/research-state/research/sr-ab", write)[0], 201)

        code, jid, err = self.pf("--experiment", "main", "--research", "sr-ab", "--device-access", "none", "--detach",
                                 "experiment", "probe/run.py", "--rounds", "2")
        self.assertEqual(code, 0, err)
        status = self.finished(jid)
        self.assertEqual((status["exit"], status["experiment"], status["research_id"]),
                         (0, {"commit": self.commit}, "sr-ab"), status)
        probe = json.loads(Path(self.jobs.path(jid, "out", "probe.json")).read_text())
        self.assertEqual(probe, {
            "cwd": os.path.realpath(self.jobs.path(jid, "in", "experiment")), "argv": ["--rounds", "2"],
            "PF_EXPERIMENT_COMMIT": self.commit, "PHONEFARM_BIN": "/opt/fixture/phonefarm/phonefarm",
            "PF_ROOT": "/opt/fixture/phonefarm", "GAME_OPT_LOOP_BIN": "/opt/fixture/gol/game_opt_loop",
            "DEVLOCK_LABEL": f"job-{jid}", "PF_JOB_RESEARCH": "sr-ab",
            "HG_DATA_ROOT": self.jobs.data_root, "HG_JOBS_DIR": self.jobs.dir,
            "HG_DATASET_ARCHIVE": self.archive_root.path})

        # A second job reuses the mirror; a shell entry runs under bash.
        code, jid, err = self.pf("--experiment", self.commit, "--device-access", "none", "--detach",
                                 "experiment", "probe/run.sh", "hello")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.finished(jid)["exit"], 0)
        self.assertEqual(Path(self.jobs.path(jid, "out", "sh.txt")).read_text(), "sh hello\n")

    def test_missing_research_and_runtime_are_reminders_not_rejections(self):
        code, jid, err = self.pf("--experiment", "main", "--device-access", "none", "--detach",
                                 "experiment", "probe/run.py")
        self.assertEqual(code, 0, err)
        self.assertTrue(jid)
        self.assertIn("提醒：这条运行没有 --research，任务页看不到；没有 --max-runtime-seconds，卡住不会自动停", err)

        write = {"schema": "phonefarm/research-write@1", "operation_id": "exp-reminders",
                 "base_revision": None, "data": {"title": "提醒回归", "objective": "验证漏参提醒"},
                 "actor_label": None, "reason": None}
        self.assertEqual(self.call("POST", "/research-state/research/sr-reminders", write)[0], 201)
        code, jid, err = self.pf("--experiment", "main", "--research", "sr-reminders",
                                 "--max-runtime-seconds", "60", "--device-access", "none", "--detach",
                                 "experiment", "probe/run.py")
        self.assertEqual(code, 0, err)
        self.assertTrue(jid)
        self.assertNotIn("提醒：这条运行", err)

    def test_specs_outside_the_contract_are_refused(self):
        base = {"bin": "experiment", "argv": ["probe/run.py"], "device_access": "none", "experiment": {"commit": self.commit}}
        for change in ({"experiment": None}, {"argv": ["../escape.py"]}, {"argv": ["/tmp/escape.py"]},
                       {"argv": ["probe/run.txt"]}, {"experiment": {"commit": self.commit[:12]}},
                       {"experiment": {"commit": self.commit, "repo": "elsewhere"}}, {"exe": "@in/x"}):
            spec = {key: value for key, value in {**base, **change}.items() if value is not None}
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.jobs.start(spec, b"")
        with self.assertRaises(ValueError):
            self.jobs.start({"bin": "phonefarm", "argv": ["x"], "device_access": "none", "experiment": {"commit": self.commit}}, b"")
        self.assertNotEqual(self.pf("--experiment", "main", "--device-access", "none", "--detach", "phonefarm", "x")[0], 0)
        self.assertNotEqual(self.pf("--device-access", "none", "--detach", "experiment", "probe/run.py")[0], 0)
        code, _, err = self.pf("--experiment", "no-such-branch", "--device-access", "none", "--detach", "experiment", "probe/run.py")
        self.assertNotEqual(code, 0)
        self.assertIn("no-such-branch", err)

    def test_a_commit_the_repository_lacks_fails_preparation_visibly(self):
        missing = "0" * 40
        job = self.jobs.start({"bin": "experiment", "argv": ["probe/run.py"], "device_access": "none",
                               "experiment": {"commit": missing}}, b"")
        status = self.finished(job["job"]["id"] if "job" in job else job["id"])
        self.assertNotEqual(status["exit"], 0)
        self.assertEqual(status["outcome"], "failed", status)

    def test_only_commits_a_branch_or_tag_reaches_run(self):
        source = self.tmp / "experiments"
        git("checkout", "-qb", "ext/team/topic", cwd=source)
        (source / "probe" / "step.txt").write_text("one\n")
        git("add", ".", cwd=source)
        git("commit", "-qm", "step one", cwd=source)
        inner = git("rev-parse", "HEAD", cwd=source)  # on the branch, not its tip
        (source / "probe" / "step.txt").write_text("two\n")
        git("commit", "-qam", "step two", cwd=source)
        tip = git("rev-parse", "HEAD", cwd=source)
        git("checkout", "-q", "--detach", "main", cwd=source)
        (source / "probe" / "tagged.txt").write_text("tag\n")
        git("add", ".", cwd=source)
        git("commit", "-qm", "tag only", cwd=source)
        tagged = git("rev-parse", "HEAD", cwd=source)
        git("tag", "-a", "-m", "release", "v1", cwd=source)
        git("checkout", "-q", "--detach", "main", cwd=source)
        (source / "probe" / "run.py").write_text("open('/dev/null').write('fork')\n")
        git("commit", "-qam", "fork commit", cwd=source)
        fork = git("rev-parse", "HEAD", cwd=source)
        git("checkout", "-q", "main", cwd=source)
        # The remote holds the fork commit the way GitHub does: as a pull request ref, not a branch or tag.
        git("push", "-q", str(self.remote), "ext/team/topic", "v1", f"{fork}:refs/pull/1/head", cwd=source)

        for ref, commit in (("ext/team/topic", tip), (inner, inner), ("v1", tagged), (tagged, tagged)):
            with self.subTest(ref=ref):
                code, jid, err = self.pf("--experiment", ref, "--device-access", "none", "--detach",
                                         "experiment", "probe/run.py")
                self.assertEqual(code, 0, err)
                status = self.finished(jid)
                self.assertEqual((status["exit"], status["experiment"]), (0, {"commit": commit}), status)

        for commit in (fork, "0123456789abcdef0123456789abcdef01234567"):
            with self.subTest(commit=commit):
                code, _, err = self.pf("--experiment", commit, "--device-access", "none", "--detach",
                                       "experiment", "probe/run.py")
                self.assertNotEqual(code, 0)
                self.assertIn(f"实验提交 {commit} 不在实验仓库", err)
                self.assertIn("未提交", err)

        # A client that skips the check still cannot run it, even with the object already in the node's mirror.
        git("-C", self.jobs.experiment_mirror, "fetch", "-q", str(self.remote), "refs/pull/1/head")
        job = self.jobs.start({"bin": "experiment", "argv": ["probe/run.py"], "device_access": "none",
                               "experiment": {"commit": fork}}, b"")
        jid = job["job"]["id"] if "job" in job else job["id"]
        status = self.finished(jid)
        self.assertEqual(status["outcome"], "failed", status)
        self.assertFalse(os.path.exists(self.jobs.path(jid, "in", "experiment")))
        self.assertIn(f"实验提交 {fork} 不在实验仓库", json.dumps(status, ensure_ascii=False))

    def test_a_client_without_fcntl_submits_a_non_tip_commit(self):
        source = self.tmp / "experiments"
        git("checkout", "-qb", "ext/team/topic", cwd=source)
        (source / "probe" / "step.txt").write_text("inner\n")
        git("add", ".", cwd=source)
        git("commit", "-qm", "inner", cwd=source)
        inner = git("rev-parse", "HEAD", cwd=source)
        (source / "probe" / "step.txt").write_text("tip\n")
        git("commit", "-qam", "tip", cwd=source)
        git("push", "-q", str(self.remote), "ext/team/topic", cwd=source)

        # Only the CLI lacks fcntl; the node still uses its real materialize lock.
        blocked = self.tmp / "without-fcntl"
        blocked.mkdir()
        (blocked / "sitecustomize.py").write_text('import sys\nsys.modules["fcntl"] = None\n')
        code, jid, err = self.pf("--experiment", inner, "--device-access", "none", "--detach",
                                 "experiment", "probe/run.py", client_env={"PYTHONPATH": str(blocked)})
        self.assertEqual(code, 0, err)
        status = self.finished(jid)
        self.assertEqual((status["exit"], status["experiment"]), (0, {"commit": inner}), status)
        self.assertEqual(Path(self.jobs.path(jid, "in", "experiment", "probe", "step.txt")).read_text(),
                         "inner\n")
        probe = json.loads(Path(self.jobs.path(jid, "out", "probe.json")).read_text())
        self.assertEqual(probe["PF_EXPERIMENT_COMMIT"], inner)

    def test_a_shallow_mirror_from_older_nodes_is_rebuilt(self):
        mirror = self.jobs.experiment_mirror
        os.makedirs(os.path.dirname(mirror))
        git("init", "--bare", "-q", mirror)
        git("-C", mirror, "fetch", "-q", "--depth=1", f"file://{self.remote}", self.commit)
        code, jid, err = self.pf("--experiment", self.commit, "--device-access", "none", "--detach",
                                 "experiment", "probe/run.py")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.finished(jid)["exit"], 0)
        self.assertEqual(git("-C", mirror, "rev-parse", "--is-shallow-repository"), "false")

    def test_a_commit_the_mirror_knows_lists_the_files_it_changed_without_fetching(self):
        """GET /experiments/commits answers from the node's mirror: full id, author, subject and changed files, for
        full or short ids. An id it does not know is left out (nothing is fetched); a malformed one is refused."""
        import job_experiment
        source = self.tmp / "experiments"
        (source / "probe" / "run.py").write_text(PROBE + "# changed\n")
        git("mv", "probe/run.sh", "probe/run2.sh", cwd=source)
        (source / "doom").mkdir()
        (source / "doom" / "realtime.txt").write_text("engine\n")
        git("add", ".", cwd=source)
        git("commit", "-qm", "ship the engine", cwd=source)
        second = git("rev-parse", "HEAD", cwd=source)
        git("push", "-q", str(self.remote), "main", cwd=source)
        job_experiment.fetch_refs(self.jobs.experiment_mirror, str(self.remote))
        status, found = self.call("GET", f"/experiments/commits?rev={second[:7]}&rev={self.commit}&rev=deadbee")
        self.assertEqual(status, 200, found)
        self.assertEqual([(item["rev"], item["commit"], item["subject"], item["author"]) for item in found["items"]],
                         [(second[:7], second, "ship the engine", "fixture"), (self.commit, self.commit, "probe", "fixture")])
        self.assertEqual(found["items"][0]["files"], [{"status": "A", "path": "doom/realtime.txt"}, {"status": "M", "path": "probe/run.py"},
                                                      {"status": "R", "path": "probe/run2.sh", "from": "probe/run.sh"}])
        self.assertEqual(found["items"][1]["files"], [{"status": "A", "path": "probe/run.py"}, {"status": "A", "path": "probe/run.sh"}])
        self.assertIsNone(found["items"][0]["url"], "a repository that is not on GitHub has no page")
        self.assertEqual(job_experiment.commits(self.jobs.experiment_mirror, "https://github.com/HGamey/experiments.git", [second])[0]["url"],
                         f"https://github.com/HGamey/experiments/commit/{second}")
        for bad in ("rev=XYZ1234", "rev=abc", "", "rev=" + "a" * 41):
            self.assertEqual(self.call("GET", "/experiments/commits?" + bad)[0], 400, bad)


    def test_a_commit_the_mirror_already_reaches_runs_without_asking_the_repository(self):
        """The mirror is also filled from outside: a bundle of the repository's refs, laid out as the node lays them.
        A commit one of its branches or tags reaches runs without asking the repository (a slow link would hold the
        job for a timeout first). A commit the mirror lacks is still fetched; one that cannot be fetched fails as before."""
        import job_experiment
        mirror, bundle = self.jobs.experiment_mirror, self.tmp / "refs.bundle"
        git("-C", str(self.remote), "bundle", "create", "-q", str(bundle), "--branches", "--tags")
        os.makedirs(os.path.dirname(mirror))
        git("init", "--bare", "-q", mirror)
        git("-C", mirror, "fetch", "-q", "--prune", str(bundle), *job_experiment.REFSPECS)
        source, fetched, real = self.tmp / "experiments", [], job_experiment.fetch_refs

        def run(commit):
            job = self.jobs.start({"bin": "experiment", "argv": ["probe/run.py"], "device_access": "none",
                                   "experiment": {"commit": commit}}, b"")
            return self.finished(job["job"]["id"] if "job" in job else job["id"])

        def commit(text):
            (source / "probe" / "step.txt").write_text(text)
            git("add", ".", cwd=source)
            git("commit", "-qm", text, cwd=source)
            git("push", "-q", str(self.remote), "main", cwd=source)
            return git("rev-parse", "HEAD", cwd=source)

        def counted(mirror, url, **options):
            fetched.append(url)
            return real(mirror, url, **options)

        with patch.object(job_experiment, "fetch_refs", counted):
            self.assertEqual(run(self.commit)["exit"], 0)
            self.assertEqual(fetched, [], "the mirror already reached it")

            pushed = commit("pushed after the bundle\n")
            status = run(pushed)
            self.assertEqual((status["exit"], status["experiment"]), (0, {"commit": pushed}), status)
            self.assertEqual(fetched, [str(self.remote)])

            unreached = commit("not yet in the mirror\n")
            with patch.object(self.jobs, "experiment_url", str(self.tmp / "unreachable.git")), \
                    patch.object(job_experiment, "OUTSIDE_SYNC_WAIT_S", 0):
                status = run(unreached)
                self.assertEqual(status["outcome"], "failed", status)
                self.assertIn(f"实验提交 {unreached} 不在实验仓库", json.dumps(status, ensure_ascii=False))
                self.assertEqual(run(pushed)["exit"], 0, "what the mirror reaches still runs while the repository is away")
            self.assertEqual(fetched, [str(self.remote), str(self.tmp / "unreachable.git")])

    def test_with_the_repository_away_a_job_waits_for_the_outside_sync_to_bring_its_commit(self):
        """The outside sync takes the same mirror lock. A job whose fetch fails lets go of the lock and keeps looking
        until the sync has brought the commit, then runs it."""
        import fcntl
        import job_experiment
        mirror, bundle, source = self.jobs.experiment_mirror, self.tmp / "refs.bundle", self.tmp / "experiments"
        os.makedirs(os.path.dirname(mirror))
        git("init", "--bare", "-q", mirror)
        (source / "probe" / "step.txt").write_text("pushed while the repository is away\n")
        git("add", ".", cwd=source)
        git("commit", "-qm", "late", cwd=source)
        git("push", "-q", str(self.remote), "main", cwd=source)
        late = git("rev-parse", "HEAD", cwd=source)
        git("-C", str(self.remote), "bundle", "create", "-q", str(bundle), "--branches", "--tags")

        def outside_sync():
            time.sleep(1.5)
            with open(mirror + ".lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                git("-C", mirror, "fetch", "-q", "--prune", str(bundle), *job_experiment.REFSPECS)

        sync = threading.Thread(target=outside_sync)
        with patch.object(self.jobs, "experiment_url", str(self.tmp / "unreachable.git")), \
                patch.object(job_experiment, "OUTSIDE_SYNC_WAIT_S", 30), patch.object(job_experiment, "OUTSIDE_SYNC_POLL_S", 0.2):
            sync.start()
            job = self.jobs.start({"bin": "experiment", "argv": ["probe/run.py"], "device_access": "none",
                                   "experiment": {"commit": late}}, b"")
            status = self.finished(job["job"]["id"] if "job" in job else job["id"])
        sync.join()
        self.assertEqual((status["exit"], status["experiment"]), (0, {"commit": late}), status)


if __name__ == "__main__":
    unittest.main()
