"""The node fixture (GameFlowTests) tears down only after the job workers it launched have exited. A launched job runs in
a detached worker that outlives the dispatcher; one still writing into its job directory raced the directory's deletion
(Directory not empty on a busy machine) and outlived the test."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

import test_node_games as fixture

# Keeps making files under its job's out directory, recreating it if it goes, for at most 20 s.
WRITER = """
import os, sys, time
open(sys.argv[1], "w").write(str(os.getpid()))
out, n, end = os.path.join(os.environ["PF_JOB_OUT"], "burst"), 0, time.time() + 20
while time.time() < end:
    try:
        os.makedirs(out, exist_ok=True)
        open(os.path.join(out, str(n)), "w").close()
        n += 1
    except OSError:
        pass
"""


class FixtureTeardownTests(unittest.TestCase):
    def test_a_job_still_writing_at_teardown_has_stopped_before_its_directory_is_deleted(self):
        env = fixture.GameFlowTests()
        env.setUp()
        env.jobs.bins["fixture"] = (sys.executable, str(env.root))
        env.jobs.programs.refresh()
        outside = tempfile.TemporaryDirectory()   # the node's own directory is what teardown deletes
        self.addCleanup(outside.cleanup)
        pidfile = Path(outside.name) / "writer.pid"
        spec = {"bin": "fixture", "argv": ["-c", WRITER, str(pidfile)], "device_access": "none", "label": "writer"}
        code, job = env.call("POST", "/jobs", headers={"X-Expected-Node-ID": env.jobs.node_id, "X-Request-ID": "writer",
                                                       "X-Job": json.dumps(spec)})
        self.assertEqual(code, 200, job)
        deadline = time.monotonic() + 30
        while not (pidfile.exists() and pidfile.read_text()):
            self.assertLess(time.monotonic(), deadline, "the writer job never started")
            time.sleep(0.05)
        pid = int(pidfile.read_text())

        env.tearDown()
        self.assertFalse(env.root.exists())
        with self.assertRaises(ProcessLookupError, msg="the job's command outlived the test"):
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
