"""A folder given to pf-node goes up in one job as long as its files fit the node's entry limit: each file is one tar
entry, not two (a file time with a fraction of a second used to add a PAX header to every file)."""
import unittest
from pathlib import Path

import test_core_flow_web_cli as core   # puts the node directory on sys.path


class UploadManyFilesTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    request, cli, pf = core.CoreFlowTests.request, core.CoreFlowTests.cli, core.CoreFlowTests.pf

    def test_a_folder_of_four_thousand_files_goes_up_in_one_job(self):
        folder = self.tmp / "pictures"
        folder.mkdir()
        for i in range(4000):
            (folder / f"{i:04d}.png").write_bytes(b"x")
        self.assertEqual(self.cli("POST", "/agents", {"name": "agent-a"})[0], 201)
        token = self.cli("POST", "/agents/agent-a/token", {})[1]["token"]
        code, out, err = self.pf(token, "--detach", "fixture", "-c", "import os, sys; print(len(os.listdir(sys.argv[1])))", str(folder))
        self.assertEqual(code, 0, err)
        job = self.cli("GET", "/jobs/" + out.strip())[1]
        self.assertEqual((job["phase"], job["input_preparation"]["status"]), ("queued", "ready"), job.get("input_preparation"))
        self.assertEqual(len(list(Path(self.jobs.path(job["id"], "in", "0", "pictures")).iterdir())), 4000)


if __name__ == "__main__":
    unittest.main()
