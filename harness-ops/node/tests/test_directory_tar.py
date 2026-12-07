"""The same job/out entry point supports offset requests without a full compressed cache."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

from test_export_cache import endpoint, Jobs, JID, NODE, TOKEN


class DirectoryTarTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = Jobs(str(self.root / "node"), {}, export_cache_root=str(self.root / "cache"))
        self.addCleanup(self.jobs._read_root.close)
        self.addCleanup(self.jobs.export_cache.close)
        self.out = Path(self.jobs.path(JID, "out"))
        self.out.mkdir(parents=True)
        self.jobs._write_meta(JID, {"id": JID, "bin": "fixture", "started": 1, "exit": 0})
        server = endpoint(self.jobs)
        self.url, self.get = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.path = f"/jobs/{JID}/out?archive=tar"

    def test_ranges_cross_two_gib_with_more_than_4096_entries(self):
        marker = b"across two GiB"
        with (self.out / "a-sparse").open("wb") as sparse:
            sparse.seek((2 << 30) - 4)
            sparse.write(marker)
        small = self.out / "small"
        small.mkdir()
        for n in range(4097):
            (small / str(n)).touch()
        status, headers, prefix = self.get(self.path, {"Range": "bytes=0-8191"})
        self.assertEqual(status, 206)
        self.assertGreater(int(headers["Content-Range"].split("/")[1]), 2 << 30)
        with tarfile.open(fileobj=io.BytesIO(prefix), mode="r:") as tar:
            self.assertTrue(tar.next().isdir())
            first = tar.next()
            self.assertEqual(first.name, "./a-sparse")
            start = first.offset_data + (2 << 30) - 4
        status, tail, data = self.get(self.path, {"Range": f"bytes={start}-{start+len(marker)-1}",
                                                  "If-Range": headers["ETag"]})
        self.assertEqual((status, tail["ETag"], data), (206, headers["ETag"], marker))
        self.assertFalse(list((self.root / "cache").rglob("*.tar.gz")))

    def test_subdirectory_resume_and_changed_etag(self):
        sub = self.out / "nested"
        sub.mkdir()
        (sub / "empty").mkdir()
        name = "data-" + "a" * 110
        payload = bytes(range(256)) * 300
        (sub / name).write_bytes(payload)
        path = self.path + "&path=nested"
        status, _, raw = self.get(path + "&meta=1")
        meta = json.loads(raw)
        self.assertEqual((status, meta["kind"], meta["path"]), (200, "tar", "nested"))
        _, _, whole = self.get(path)
        self.assertEqual((len(whole), hashlib.sha256(whole).hexdigest()), (meta["size"], meta["sha256"]))
        with tarfile.open(fileobj=io.BytesIO(whole), mode="r:") as tar:
            self.assertTrue(tar.getmember("./empty").isdir())
            self.assertEqual(tar.extractfile("./" + name).read(), payload)
        part = self.root / f".pf-node-{JID}-{meta['etag']}.part"
        part.write_bytes(whole[:4097])
        env = {"PATH": os.defpath, "HOME": str(self.root), "NO_PROXY": "*", "LANG": "C.UTF-8",
               "PF_NODE_URL": self.url, "PF_NODE_ID": json.loads(self.get("/node")[2])["node_id"],
               "PF_NODE_TOKEN": TOKEN}
        cli = subprocess.run([sys.executable, str(NODE / "pf-node"), "-o", str(self.root / "download"),
                              "out", JID, "nested"], env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertIn("4097/", cli.stderr)
        self.assertEqual((self.root / "download/nested" / name).read_bytes(), payload)
        self.assertFalse(part.exists())
        (sub / name).write_bytes(b"replacement")
        self.assertEqual(self.get(path + "&offset=4097&etag=" + meta["etag"])[0], 409)
        self.assertEqual(self.get(path, {"Range": "bytes=4097-", "If-Range": meta["etag"]})[0], 200)
        self.assertEqual(self.get(path, {"Range": "bytes=99999999-"})[0], 416)
        self.assertFalse(list((self.root / "cache").rglob("*.tar.gz")))
