"""Admission gate on a nearly full center disk: collection pauses, space-freeing jobs and retries still work."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import center_disk_gate
import test_node_games as fixture


class CenterDiskGateTests(unittest.TestCase):
    def test_unit_exempt_and_off(self):
        huge = 1 << 60
        center_disk_gate.check({"bin": "dataset_storage"}, huge, ["/"])      # exempt
        center_disk_gate.check({"bin": "phonefarm"}, 0, ["/"])                 # gate off
        center_disk_gate.check({"bin": "phonefarm"}, huge, [None, "/nonexistent-dir"])  # nothing to measure
        with self.assertRaises(center_disk_gate.CenterDiskLow) as ctx:
            center_disk_gate.check({"bin": "phonefarm"}, huge, ["/"])
        self.assertEqual(ctx.exception.payload["code"], "center_disk_low")

    def test_http_refuses_new_job_then_accepts_when_space_returns_and_keeps_retry(self):
        env = fixture.GameFlowTests()
        env.setUp()
        self.addCleanup(env.tearDown)
        env.jobs.dispatch.start = lambda: None
        env.jobs.bins["fixture"] = (sys.executable, str(env.root))
        pin = {"X-Expected-Node-ID": env.jobs.node_id}
        spec = {"bin": "fixture", "argv": ["-c", "pass"], "resources": []}

        def submit(key):
            return env.call("POST", "/jobs", None, headers={**pin, "X-Request-ID": key, "X-Job": json.dumps(spec)})

        env.jobs.admit_min_free_bytes = 1 << 60
        code, body = submit("gate-1")
        self.assertEqual(code, 507, body)
        self.assertEqual(body["code"], "center_disk_low")
        self.assertIsNone(env.jobs.dispatch.queue.by_request(env.jobs.dispatch.request_key("gate-1")))
        env.jobs.admit_min_free_bytes = 0
        code, body = submit("gate-1")
        self.assertEqual(code, 200, body)
        # A retry of the accepted request is idempotent even if the disk has since filled.
        env.jobs.admit_min_free_bytes = 1 << 60
        code, again = submit("gate-1")
        self.assertEqual(code, 200, again)


if __name__ == "__main__":
    unittest.main()
