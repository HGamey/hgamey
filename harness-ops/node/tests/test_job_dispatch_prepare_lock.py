"""Tests verifying JobDispatch.submit() releases node-wide intake.lock during _prepare()."""
import os
import threading
import time
from unittest import TestCase, mock

import test_node_read as read_fixture


class JobDispatchPrepareLockTests(TestCase):
    setUp = read_fixture.NodeReadTests.setUp
    tearDown = read_fixture.NodeReadTests.tearDown

    def _quick_spec(self, label, serial=None):
        argv = ["count"] if serial is None else ["lease", "--serial", serial, "--", "true"]
        return {
            "bin": "phonefarm",
            "argv": argv,
            "label": label,
            "device_access": "none" if serial is None else "read",
            "resources": [] if serial is None else [f"phone:{serial}"],
        }

    def test_slow_prepare_does_not_block_other_submissions_and_survives_tick(self):
        entered = threading.Event()
        release = threading.Event()
        orig_prepare = self.jobs._prepare

        def gated_prepare(row, body):
            if row["spec"].get("label") == "slow-net-fetch":
                entered.set()
                self.assertTrue(release.wait(timeout=10), "slow prepare gate timed out")
            return orig_prepare(row, body)

        result_a = {}
        err_a = []

        def run_a():
            try:
                result_a["job"] = self.jobs.dispatch.submit(
                    self._quick_spec("slow-net-fetch", serial="dev-a"),
                    b"",
                    "req-slow-a",
                )
            except BaseException as exc:
                err_a.append(exc)

        with mock.patch.object(self.jobs, "_prepare", side_effect=gated_prepare):
            ta = threading.Thread(target=run_a)
            ta.start()
            self.assertTrue(entered.wait(timeout=5), "job A never entered _prepare")

            # While job A is stuck inside _prepare(), tick() must NOT falsely fail job A.
            self.jobs.dispatch.tick()
            self.jobs.dispatch.tick()
            row_a = self.jobs.dispatch.queue.by_request("req-slow-a")
            self.assertIsNotNone(row_a)
            self.assertEqual(row_a["state"], "preparing")
            jid_a = row_a["job_id"]
            self.assertTrue(os.path.exists(self.jobs.dispatch._prepare_lock_path(jid_a)))

            # Meanwhile, an urgent job B on another device must submit immediately without waiting.
            t0 = time.monotonic()
            job_b = self.jobs.dispatch.submit(
                self._quick_spec("urgent-screen-off", serial="dev-b"),
                b"",
                "req-urgent-b",
            )
            elapsed_b = time.monotonic() - t0
            self.assertLess(elapsed_b, 2.0, f"urgent submit B was blocked for {elapsed_b:.2f}s")
            self.assertNotEqual(job_b["id"], jid_a)
            self.assertIn(job_b["state"], {"queued", "running", "finished"})

            # Idempotent retry of job A with the same request_id must also return immediately
            # as preparing instead of blocking behind slow _prepare().
            t1 = time.monotonic()
            retry_a = self.jobs.dispatch.submit(
                self._quick_spec("slow-net-fetch", serial="dev-a"),
                b"",
                "req-slow-a",
            )
            self.assertLess(time.monotonic() - t1, 2.0)
            self.assertEqual(retry_a["id"], jid_a)
            self.assertEqual(retry_a["state"], "preparing")

            # Release job A and confirm clean transition & lockfile cleanup.
            release.set()
            ta.join(timeout=10)
            self.assertFalse(err_a, f"job A raised: {err_a!r}")
            self.assertEqual(result_a["job"]["id"], jid_a)
            self.assertIn(result_a["job"]["state"], {"queued", "running", "finished"})
            self.assertFalse(os.path.exists(self.jobs.dispatch._prepare_lock_path(jid_a)))
            self.assertFalse(os.path.exists(self.jobs.dispatch._prepare_lock_path(job_b["id"])))

    def test_tick_recovers_orphaned_preparing_job_without_live_prepare_lock(self):
        spec = self._quick_spec("crashed-mid-prepare", serial="dev-c")
        row, created = self.jobs.dispatch.queue.reserve(
            "req-orphan-c", "fp-orphan-c", spec, spec["resources"]
        )
        self.assertTrue(created)
        jid = row["job_id"]
        # Simulate a leftover lockfile whose owner process crashed (no flock held).
        lock_path = self.jobs.dispatch._prepare_lock_path(jid)
        with open(lock_path, "wb"):
            pass

        self.jobs.dispatch.tick()
        after = self.jobs.dispatch.queue.get(jid)
        self.assertEqual(after["state"], "done")
        status = self.jobs.status(jid)
        self.assertEqual(status["outcome"], "failed")
        self.assertIn("interrupted", status.get("note", ""))
        self.assertFalse(os.path.exists(lock_path))

    def test_cancel_during_unlocked_prepare_keeps_job_cancelled(self):
        entered = threading.Event()
        release = threading.Event()
        orig_prepare = self.jobs._prepare

        def gated_prepare(row, body):
            if row["spec"].get("label") == "cancel-mid-prepare":
                entered.set()
                self.assertTrue(release.wait(timeout=10))
            return orig_prepare(row, body)

        result = {}
        err = []

        def run_submit():
            try:
                result["job"] = self.jobs.dispatch.submit(
                    self._quick_spec("cancel-mid-prepare", serial="dev-d"),
                    b"",
                    "req-cancel-d",
                )
            except BaseException as exc:
                err.append(exc)

        with mock.patch.object(self.jobs, "_prepare", side_effect=gated_prepare):
            t = threading.Thread(target=run_submit)
            t.start()
            self.assertTrue(entered.wait(timeout=5))

            row = self.jobs.dispatch.queue.by_request("req-cancel-d")
            self.assertIsNotNone(row)
            jid = row["job_id"]
            cancelled = self.jobs.cancel(jid)
            self.assertTrue(cancelled["accepted"])
            self.assertEqual(cancelled["job"]["outcome"], "cancelled")

            release.set()
            t.join(timeout=10)
            self.assertFalse(err, f"submit raised: {err!r}")
            self.assertEqual(result["job"]["outcome"], "cancelled")
            self.assertEqual(self.jobs.dispatch.queue.get(jid)["state"], "done")
            self.assertFalse(os.path.exists(self.jobs.dispatch._prepare_lock_path(jid)))

    def test_prepare_error_fails_job_and_cleans_prepare_lock(self):
        with mock.patch.object(self.jobs, "_prepare", side_effect=ValueError("network timeout")):
            job = self.jobs.dispatch.submit(
                self._quick_spec("prepare-net-fail", serial="dev-e"),
                b"",
                "req-fail-e",
            )
        jid = job["id"]
        self.assertEqual(job["outcome"], "failed")
        self.assertIn("network timeout", job.get("note", ""))
        self.assertEqual(self.jobs.dispatch.queue.get(jid)["state"], "done")
        self.assertFalse(os.path.exists(self.jobs.dispatch._prepare_lock_path(jid)))
