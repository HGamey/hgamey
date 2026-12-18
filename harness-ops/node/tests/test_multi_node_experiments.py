"""Remote execution nodes fetch verified experiment commit archives from center without touching GitHub."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

import test_multi_node_jobs as job_fixture
import job_experiment
from node_connector import exchange


def _git(*args, cwd=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


class MultiNodeExperimentTests(unittest.TestCase):
    def setUp(self):
        self.flow = job_fixture.MultiNodeJobTests()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.center, self.worker = self.flow.center, self.flow.worker
        self.worker.jobs.connection = self.flow.config
        self.worker.jobs.bins["experiment"] = (sys.executable, str(self.worker.root))
        self.center.jobs.bins["experiment"] = (sys.executable, str(self.center.root))

        self.repo_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.repo_tmp.cleanup)
        self.remote = Path(self.repo_tmp.name) / "remote.git"
        work = Path(self.repo_tmp.name) / "work"
        _git("init", "--bare", "-q", str(self.remote))
        _git("init", "-q", str(work))
        _git("config", "user.name", "Test", cwd=work)
        _git("config", "user.email", "test@example.invalid", cwd=work)
        (work / "probe").mkdir()
        (work / "probe" / "run.py").write_text(
            "import json, os, pathlib, sys\n"
            "out = pathlib.Path(os.environ['PF_JOB_OUT'])\n"
            "payload = {'argv': sys.argv[1:], 'data': (pathlib.Path(__file__).with_name('data.txt')).read_text()}\n"
            "(out / 'result.json').write_text(json.dumps(payload))\n"
            "print('EXPERIMENT_OK')\n",
            encoding="utf-8",
        )
        (work / "probe" / "data.txt").write_text("payload-" + ("x" * 600), encoding="utf-8")
        (work / "probe" / "run.sh").write_text("#!/bin/sh\necho SH_OK\n", encoding="utf-8")
        os.chmod(work / "probe" / "run.sh", 0o755)
        _git("add", ".", cwd=work)
        _git("commit", "-q", "-m", "initial experiment", cwd=work)
        _git("branch", "-M", "main", cwd=work)
        _git("remote", "add", "origin", str(self.remote), cwd=work)
        _git("push", "-q", "origin", "main", cwd=work)
        self.commit = _git("rev-parse", "HEAD", cwd=work).stdout.strip()

        # Also create an unreachable commit pushed only under refs/pull/9/head (never on a branch/tag).
        (work / "probe" / "data.txt").write_text("unreached", encoding="utf-8")
        _git("add", ".", cwd=work)
        _git("commit", "-q", "-m", "pr only", cwd=work)
        self.unreached = _git("rev-parse", "HEAD", cwd=work).stdout.strip()
        _git("push", "-q", "origin", f"{self.unreached}:refs/pull/9/head", cwd=work)

        self.center.jobs.experiment_url = str(self.remote)
        # Worker must NEVER need direct access to the git remote.
        self.worker.jobs.experiment_url = "http://127.0.0.1:1/unreachable.git"
        self.connector = self.flow.start_worker()

    def _wait_done(self, jid, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code, status = self.center.call("GET", "/jobs/" + jid, token=self.flow.agent)
            self.assertEqual(code, 200, status)
            if status["queue"]["state"] == "done":
                return status
            time.sleep(0.05)
        self.fail(f"job {jid} did not finish within {timeout}s")

    def test_worker_fetches_chunked_experiment_archive_from_center_and_caches_per_commit(self):
        spec = {
            "bin": "experiment",
            "argv": ["probe/run.py", "--tag", "first"],
            "device_access": "none",
            "experiment": {"commit": self.commit},
            "execution_node_id": self.worker.jobs.node_id,
        }
        # Force multi-chunk transfer over /node-connect/experiments/<jid>/<commit>.
        with patch.object(job_experiment, "WORKER_CHUNK_BYTES", 128):
            code, submitted = self.flow.submit(spec, "exp-remote-1")
        self.assertEqual(code, 200, submitted)
        done = self._wait_done(submitted["id"])
        self.assertEqual((done["outcome"], done["exit"]), ("succeeded", 0), done)
        self.assertFalse(os.path.exists(self.worker.jobs.experiment_mirror))

        # Verify worker cached the archive and metadata matching center's archive.
        _, worker_archive, worker_meta = job_experiment._archive_cache_paths(self.worker.jobs.data_root, self.commit)
        self.assertTrue(os.path.isfile(worker_archive))
        self.assertTrue(os.path.isfile(worker_meta))
        meta = json.loads(Path(worker_meta).read_text(encoding="utf-8"))
        self.assertEqual(meta["commit"], self.commit)
        self.assertTrue(job_experiment._verify_archive_file(worker_archive, meta["sha256"], meta["size"]))

        # Verify unpacked script output and executable bit on probe/run.sh.
        out_json = Path(self.worker.jobs.path(submitted["id"], "out", "result.json"))
        self.assertEqual(json.loads(out_json.read_text())["argv"], ["--tag", "first"])
        unpacked_sh = Path(self.worker.jobs.path(submitted["id"], "in", "experiment", "probe", "run.sh"))
        self.assertTrue(bool(os.stat(unpacked_sh).st_mode & 0o111))

        # Second job with the same commit must hit local cache without contacting center.
        with patch.object(
            job_experiment, "_fetch_archive_from_center", side_effect=AssertionError("expected local commit cache hit")
        ):
            code, second = self.flow.submit(spec, "exp-remote-2")
        self.assertEqual(code, 200, second)
        done2 = self._wait_done(second["id"])
        self.assertEqual((done2["outcome"], done2["exit"]), ("succeeded", 0), done2)

        # Corrupt the cached archive; third job must detect mismatch, re-fetch from center, and succeed.
        raw = bytearray(Path(worker_archive).read_bytes())
        raw[-1] ^= 0xFF
        Path(worker_archive).write_bytes(bytes(raw))
        with patch.object(job_experiment, "WORKER_CHUNK_BYTES", 256):
            code, third = self.flow.submit(spec, "exp-remote-3")
        self.assertEqual(code, 200, third)
        done3 = self._wait_done(third["id"])
        self.assertEqual((done3["outcome"], done3["exit"]), ("succeeded", 0), done3)
        self.assertTrue(job_experiment._verify_archive_file(worker_archive, meta["sha256"], meta["size"]))

    def test_worker_retries_transient_5xx_and_enforces_route_boundaries_and_reachability(self):
        # 1. Transient 503 on first archive request is retried and succeeds.
        from node_connector import _ConnectionPool
        real_exchange = _ConnectionPool.exchange
        failed_once = {"done": False}

        def flaky_exchange(pool_self, method, path, *args, **kwargs):
            if "/node-connect/experiments/" in path and "offset=" in path and not failed_once["done"]:
                failed_once["done"] = True
                return {"status": 503, "headers": {}, "body": b'{"error":"transient"}'}
            return real_exchange(pool_self, method, path, *args, **kwargs)

        spec = {
            "bin": "experiment",
            "argv": ["probe/run.py"],
            "device_access": "none",
            "experiment": {"commit": self.commit},
            "execution_node_id": self.worker.jobs.node_id,
        }
        with patch.object(_ConnectionPool, "exchange", flaky_exchange), \
                patch.object(job_experiment, "WORKER_FETCH_BACKOFF_S", 0.01), \
                patch.object(job_experiment, "WORKER_CHUNK_BYTES", 256):
            code, submitted = self.flow.submit(spec, "exp-retry-5xx")
        self.assertEqual(code, 200, submitted)
        done = self._wait_done(submitted["id"])
        self.assertEqual((done["outcome"], done["exit"]), ("succeeded", 0), done)
        self.assertTrue(failed_once["done"])

        # 2. Route authorization checks on /node-connect/experiments/<jid>/<commit>.
        worker_headers = {
            "Authorization": "Bearer " + self.flow.config["token"],
            "X-Expected-Node-ID": self.flow.config["center_id"],
        }
        unauth = exchange(self.center.url, "GET", f"/node-connect/experiments/{submitted['id']}/{self.commit}?meta=1")
        self.assertEqual(unauth["status"], 401)
        wrong_commit = exchange(
            self.center.url,
            "GET",
            f"/node-connect/experiments/{submitted['id']}/{'0' * 40}?meta=1",
            headers=worker_headers,
        )
        self.assertEqual(wrong_commit["status"], 404)
        wrong_job = exchange(
            self.center.url,
            "GET",
            f"/node-connect/experiments/deadbeefcafe/{self.commit}?meta=1",
            headers=worker_headers,
        )
        self.assertEqual(wrong_job["status"], 404)

        # 3. Unreachable commit is refused by center and fails preparation cleanly on worker.
        bad_spec = {
            "bin": "experiment",
            "argv": ["probe/run.py"],
            "device_access": "none",
            "experiment": {"commit": self.unreached},
            "execution_node_id": self.worker.jobs.node_id,
        }
        with patch.object(job_experiment, "OUTSIDE_SYNC_WAIT_S", 0):
            code, bad = self.flow.submit(bad_spec, "exp-unreachable")
        self.assertEqual(code, 200, bad)
        bad_done = self._wait_done(bad["id"])
        self.assertEqual(bad_done["outcome"], "failed", bad_done)
        self.assertIn("不在实验仓库", bad_done.get("note") or "")
        self.assertFalse(os.path.exists(self.worker.jobs.path(bad["id"], "in", "experiment")))

    def test_extract_archive_rejects_traversal_and_escaping_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Archive with parent traversal.
            bad_trav = Path(tmp) / "trav.tar.gz"
            with tarfile.open(bad_trav, "w:gz") as tar:
                info = tarfile.TarInfo("../escape.txt")
                data = b"nope"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            dest1 = Path(tmp) / "out1"
            with self.assertRaises(ValueError):
                job_experiment._extract_archive(str(bad_trav), str(dest1))
            self.assertFalse(dest1.exists())

            # Archive with escaping symlink.
            bad_sym = Path(tmp) / "sym.tar.gz"
            with tarfile.open(bad_sym, "w:gz") as tar:
                info = tarfile.TarInfo("sub/link")
                info.type = tarfile.SYMTYPE
                info.linkname = "../../outside"
                tar.addfile(info)
            dest2 = Path(tmp) / "out2"
            with self.assertRaises(ValueError):
                job_experiment._extract_archive(str(bad_sym), str(dest2))
            self.assertFalse(dest2.exists())


if __name__ == "__main__":
    unittest.main()
