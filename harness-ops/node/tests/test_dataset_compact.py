"""End-to-end tests for platform dataset compaction (lossless PNG/EXR conversion, bit-exact readback
verification, checkpoint resume, automatic result registration) and confirmed, audited raw deletion."""
import hashlib
import http.client
import io
import json
import os
import struct
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

import test_core_flow_web_cli as core   # puts harness-ops/node on sys.path
from artifact_io import SafeRoot
import dash
import dataset_compact
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler

TIERS = [(8, 4), (16, 8)]
CAPTURE = "a1a1a1a1a1a1"
INDEX = "b2b2b2b2b2b2"
FRAMES = ["f0001", "f0002"]
NAMES = [f"{CAPTURE[:8]}-{f}" for f in FRAMES]


def make_rgba_raw(w, h, seed, opaque=True):
    buf = bytearray(w * h * 4)
    for i in range(w * h):
        buf[4 * i] = (i * 5 + seed) % 256
        buf[4 * i + 1] = (i * 11 + seed * 3) % 256
        buf[4 * i + 2] = (i * 17 + seed * 7) % 256
        buf[4 * i + 3] = 255 if opaque else ((i * 13 + seed) % 256)
    return bytes(buf)


def wait_for_job(jobs, jid, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = jobs.status(jid)
        if st.get("state") == "finished":
            return st
        time.sleep(0.1)
    raise AssertionError(f"job {jid} did not finish within {timeout}s: {jobs.status(jid)}")


class DatasetCompactUnitTests(unittest.TestCase):
    def test_exr_decoders_and_non_zero_guard(self):
        if dataset_compact.np is None:
            self.skipTest("numpy not installed")
        np = dataset_compact.np
        # Depth stencil non-zero must fail loudly (cannot be lossless).
        bad_depth = struct.pack("<4I", 0x01000001, 0, 0, 0)
        with self.assertRaises(dataset_compact.CompactError):
            dataset_compact._decode_depth(bad_depth, 2, 2)
        # Depth stencil zero succeeds and flips rows top-first.
        good_depth = struct.pack("<4I", 0x00FFFFFF, 0x00000000, 0x00800000, 0x00000001)
        arr = dataset_compact._decode_depth(good_depth, 2, 2)
        self.assertEqual(arr.shape, (2, 2))
        self.assertAlmostEqual(float(arr[1, 0]), 1.0, places=6)
        self.assertAlmostEqual(float(arr[1, 1]), 0.0, places=6)
        # Motion vectors 2-bit alpha non-zero must fail loudly.
        bad_mv = struct.pack("<4I", (1 << 30), 0, 0, 0)
        with self.assertRaises(dataset_compact.CompactError):
            dataset_compact._decode_mv(bad_mv, 2, 2)
        # Lit HDR decode returns finite float32 (H, W, 3).
        good_lit = struct.pack("<4I", 0, 0x3C0 | (0x3C0 << 11) | (0x1E0 << 22), 0, 0)
        lit = dataset_compact._decode_lit(good_lit, 2, 2)
        self.assertEqual(lit.shape, (2, 2, 3))
        self.assertEqual(lit.dtype, np.float32)

    def test_exr_roundtrip_if_openexr_installed(self):
        if dataset_compact.np is None or dataset_compact.OpenEXR is None:
            self.skipTest("OpenEXR/numpy not installed")
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            raw_depth = struct.pack("<4I", 0x00FFFFFF, 0x00800000, 0x00400000, 0x00000000)
            item = {"size": [2, 2], "format": "D24_UNORM_S8_UINT", "bytes": len(raw_depth),
                    "sha256": hashlib.sha256(raw_depth).hexdigest(), "path": "job:a1a1a1a1a1a1:d.raw"}
            rec = dataset_compact.export_channel_file("depth", item, raw_depth, folder, "2x2")
            self.assertEqual(rec["file"], "2x2/depth.exr")
            self.assertTrue((folder / rec["file"]).is_file())


class DatasetCompactTests(unittest.TestCase):
    cli = core.CoreFlowTests.cli
    _browser_page = core.CoreFlowTests._browser_page

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=60)
        try:
            conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.archive = self.tmp / "dataset-archive"
        self.archive.mkdir(parents=True)
        self.archive_root = SafeRoot(str(self.archive))
        self.addCleanup(self.archive_root.close)
        self.jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root, dataset_archive=self.archive_root)
        self.addCleanup(self.jobs._read_root.close)

        def stop_workers():
            import job_runtime
            self.jobs.dispatch.close()
            for row in self.jobs.dispatch.queue.rows():
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and job_runtime.runner_alive(self.jobs._read_root, row["job_id"]):
                    time.sleep(0.05)

        self.addCleanup(stop_workers)
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}
        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: core.VIEW
        board._steer_pass = lambda: core.STEER
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), core.NoDevices()
        board.showcase_dir = str(self.tmp / "showcase")
        self.board = board
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(core.NoDevices(), self.jobs, core.ADMIN, board))
        thread = start_http_server(server)

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.addCleanup(stop)
        self.address = server.server_address
        self.node_id = self.jobs.games.node_id
        self.view_cookie = f"{dash.COOKIE}={board._cookie_val(core.VIEW)}"
        self.steer_cookie = f"{dash.STEER_COOKIE}={board._cookie_val(core.STEER, b'hgamey-steer-v1')}"

    def _raw_get(self, path, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=30)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def _raw_post(self, path, body, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=30)
        try:
            conn.request("POST", path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def _write_job(self, jid, files):
        for rel, data in files.items():
            path = Path(self.jobs.path(jid, "out", *rel.split("/")))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})

    def _register_raw_dataset(self, rid="ds-raw", frame_subset=None, index_jid=INDEX):
        frames_to_use = FRAMES if frame_subset is None else frame_subset
        raw_files = {}
        manifest_frames = []
        for idx, frame in enumerate(frames_to_use):
            tiers = {}
            for ti, (w, h) in enumerate(TIERS):
                tone = make_rgba_raw(w, h, 10 * idx + ti, opaque=True)
                ui = make_rgba_raw(w, h, 20 * idx + ti, opaque=False)
                tone_rel = f"capture/{frame}_tonemapped_{w}x{h}.raw"
                ui_rel = f"capture/{frame}_ui_{w}x{h}.raw"
                raw_files[tone_rel] = tone
                raw_files[ui_rel] = ui
                tiers[f"{w}x{h}"] = {
                    "tonemapped": {
                        "path": f"job:{CAPTURE}:{tone_rel}", "size": [w, h],
                        "format": "R8G8B8A8_UNORM", "bytes": len(tone),
                        "sha256": hashlib.sha256(tone).hexdigest(),
                    },
                    "ui": {
                        "path": f"job:{CAPTURE}:{ui_rel}", "size": [w, h],
                        "format": "R8G8B8A8_SRGB(43)", "bytes": len(ui),
                        "sha256": hashlib.sha256(ui).hexdigest(),
                        "row_order": "top_first",
                    },
                }
            manifest_frames.append({"frame": frame, "job": CAPTURE, "scene": "meadow", "tiers": tiers})
        self._write_job(CAPTURE, raw_files)
        total_bytes = sum(len(v) for v in raw_files.values())
        manifest_bytes = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "精简测试集",
            "version": "20261213",
            "game_id": "com.example.game",
            "pairing": "real",
            "scenes": ["meadow"],
            "jobs": [CAPTURE],
            "frames": manifest_frames,
            "size_bytes": total_bytes,
        }, ensure_ascii=False).encode("utf-8")
        self._write_job(index_jid, {f"{rid}-manifest.json": manifest_bytes})
        code, body = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": "精简测试集原始版",
            "job_id": CAPTURE,
            "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": index_jid,
                         "path": f"{rid}-manifest.json"}],
            "dataset": {"name": "精简测试集", "version": "20261213", "pairing": "real",
                        "frames": len(manifest_frames), "scenes": 1, "size_bytes": total_bytes},
        })
        self.assertEqual(code, 201, body)
        return raw_files

    def test_compact_job_verify_resume_and_purge(self):
        raw_files = self._register_raw_dataset("ds-raw")

        # Before compacting: purge must be ineligible (409).
        code, status = self.cli("GET", "/results/ds-raw/compact")
        self.assertEqual(code, 200, status)
        self.assertTrue(status["can_compact"])
        self.assertFalse(status["purge"]["eligible"])
        code, err = self.cli("POST", "/results/ds-raw/purge-raw", {"confirm_result_id": "ds-raw"})
        self.assertEqual(code, 409, err)

        # Start compact platform job via API.
        code, started = self.cli("POST", "/results/ds-raw/compact", {"workers": 1})
        self.assertEqual(code, 202, started)
        self.assertEqual(started["target_result_id"], "ds-raw-compact")
        jid = started["job"]["id"]
        done = wait_for_job(self.jobs, jid)
        self.assertEqual(done.get("outcome"), "succeeded", done)

        # Verify compact result was automatically registered and supersedes ds-raw.
        code, comp_res = self.cli("GET", "/results/ds-raw-compact")
        self.assertEqual(code, 200, comp_res)
        self.assertEqual(comp_res["supersedes"], ["ds-raw"])
        self.assertTrue(any("逐位回读校验一致" in c for c in comp_res["manifest"]["claims"]))
        self.assertEqual(comp_res["metric_evidence"][0]["status"], "matched_source")

        # Verify compact status endpoint reports bit-exact verification summary.
        code, comp_status = self.cli("GET", "/results/ds-raw-compact/compact")
        self.assertEqual(code, 200, comp_status)
        self.assertTrue(comp_status["is_compact"])
        self.assertTrue(comp_status["compact_report"]["bit_exact"])
        self.assertEqual(comp_status["compact_report"]["verified_files"], 8)
        self.assertEqual(comp_status["compact_report"]["converted_frames"], 2)
        self.assertEqual(comp_status["compact_report"]["skipped_frames"], 0)
        self.assertEqual(comp_status["compact_report"]["job_id"], jid)

        # Verify compact download serves real PNG files with exact decoded pixel bytes.
        code, _, tar_bytes = self._raw_get("/results/ds-raw-compact/download",
                                           headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 200)
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            names = tf.getnames()
            self.assertIn(f"ds-raw-compact/{NAMES[0]}/8x4/tonemapped.png", names)
            self.assertIn(f"ds-raw-compact/{NAMES[0]}/8x4/ui.png", names)
            with Image.open(tf.extractfile(f"ds-raw-compact/{NAMES[0]}/8x4/tonemapped.png")) as im:
                self.assertEqual(im.mode, "RGB")   # opaque alpha dropped
                expected = Image.frombytes("RGBA", (8, 4), raw_files["capture/f0001_tonemapped_8x4.raw"]).transpose(
                    Image.Transpose.FLIP_TOP_BOTTOM).convert("RGB")
                self.assertEqual(im.tobytes(), expected.tobytes())
            with Image.open(tf.extractfile(f"ds-raw-compact/{NAMES[0]}/8x4/ui.png")) as im:
                self.assertEqual(im.mode, "RGBA")  # non-opaque alpha preserved, top_first preserved
                self.assertEqual(im.tobytes(), raw_files["capture/f0001_ui_8x4.raw"])

        # Register another ACTIVE dataset sharing frame 1 raw files -> frame 1 raw must be protected!
        self._register_raw_dataset("ds-shared", frame_subset=[FRAMES[0]], index_jid="c3c3c3c3c3c3")

        # Check purge plan: frame 1 (4 files) protected, frame 2 (4 files) deletable.
        code, plan = self.cli("GET", "/results/ds-raw/purge-raw")
        self.assertEqual(code, 200, plan)
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["compact_result_id"], "ds-raw-compact")
        self.assertEqual(plan["verified_frames"], 2)
        self.assertEqual(plan["protected_files"], 4)
        self.assertEqual(plan["deletable_files"], 4)

        # Confirmation mismatch must fail (400).
        code, err = self.cli("POST", "/results/ds-raw/purge-raw", {"confirm_result_id": "wrong-id"})
        self.assertEqual(code, 400, err)

        # Non-admin agent token must be rejected for purge-raw (403).
        self.jobs.agents.create({"name": "agent-x"})
        agent_tok = self.jobs.agents.issue_token("agent-x")["token"]
        code, _, body = self._raw_post(
            "/results/ds-raw/purge-raw",
            body=json.dumps({"confirm_result_id": "ds-raw"}).encode(),
            headers={"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 403, body)

        # Admin confirmed purge deletes only unshared frame 2 raw files and writes an audit record.
        code, record = self.cli("POST", "/results/ds-raw/purge-raw", {"confirm_result_id": "ds-raw"})
        self.assertEqual(code, 200, record)
        self.assertEqual(record["deleted_files"], 4)
        self.assertEqual(record["protected_files"], 4)
        self.assertEqual(record["compact_result_id"], "ds-raw-compact")
        self.assertEqual(record["actor"], "admin")
        # Frame 1 raw still exists on disk; frame 2 raw was deleted.
        self.assertTrue(Path(self.jobs.path(CAPTURE, "out", "capture", "f0001_tonemapped_8x4.raw")).is_file())
        self.assertFalse(Path(self.jobs.path(CAPTURE, "out", "capture", "f0002_tonemapped_8x4.raw")).exists())
        # Compact download still works after raw deletion!
        code, _, _ = self._raw_get("/results/ds-raw-compact/download",
                                   headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 200)
        # Audit history persists and second purge reports ineligible.
        code, after = self.cli("GET", "/results/ds-raw/purge-raw")
        self.assertEqual(code, 200, after)
        self.assertFalse(after["eligible"])
        self.assertEqual(len(after["history"]), 1)
        self.assertEqual(after["history"][0]["purge_id"], record["purge_id"])

    def test_checkpoint_resume_skips_verified_and_rejects_mismatched_sha(self):
        self._register_raw_dataset("ds-resume")
        # First run compact on a 1-frame dataset so frame 1 lands in archive.
        self._register_raw_dataset("ds-one", frame_subset=[FRAMES[0]], index_jid="d4d4d4d4d4d4")
        code, s1 = self.cli("POST", "/results/ds-one/compact", {"workers": 1})
        self.assertEqual(code, 202, s1)
        self.assertEqual(wait_for_job(self.jobs, s1["job"]["id"]).get("outcome"), "succeeded")

        # Now compact ds-resume (2 frames): frame 1 must be skipped, frame 2 converted.
        code, s2 = self.cli("POST", "/results/ds-resume/compact", {"workers": 1})
        self.assertEqual(code, 202, s2)
        self.assertEqual(wait_for_job(self.jobs, s2["job"]["id"]).get("outcome"), "succeeded")
        code, st2 = self.cli("GET", "/results/ds-resume-compact/compact")
        self.assertEqual(code, 200, st2)
        self.assertEqual(st2["compact_report"]["skipped_frames"], 1)
        self.assertEqual(st2["compact_report"]["converted_frames"], 1)
        self.assertEqual(st2["compact_report"]["verified_files"], 8)

        # Tamper with archived frame 1's recorded raw sha256 -> compacting another dataset referencing frame 1 fails loudly.
        fj = self.archive / "frames" / NAMES[0] / "frame.json"
        meta = json.loads(fj.read_text(encoding="utf-8"))
        meta["tiers"]["8x4"]["tonemapped"]["raw"]["sha256"] = "0" * 64
        fj.write_text(json.dumps(meta), encoding="utf-8")
        self._register_raw_dataset("ds-tamper", frame_subset=[FRAMES[0]], index_jid="e5e5e5e5e5e5")
        code, s3 = self.cli("POST", "/results/ds-tamper/compact", {"workers": 1})
        self.assertEqual(code, 202, s3)
        done3 = wait_for_job(self.jobs, s3["job"]["id"])
        self.assertEqual(done3.get("outcome"), "failed", done3)
        code, _ = self.cli("GET", "/results/ds-tamper-compact")
        self.assertEqual(code, 404)

    def test_datasets_page_compact_and_purge_ui(self):
        self._register_raw_dataset("ds-ui")
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
            # Expand raw version row -> sees 生成精简版 button.
            row = page.locator('tr.ds-version[data-result="ds-ui"]')
            row.wait_for(state="visible", timeout=10000)
            row.click()
            compact_btn = page.locator('tr.ds-version[data-result="ds-ui"] + tr.ds-detail button', has_text="生成精简版")
            compact_btn.wait_for(state="visible", timeout=10000)
            compact_btn.click()

            # Wait until compact version appears in the table.
            comp_row = page.locator('tr.ds-version[data-result="ds-ui-compact"]')
            comp_row.wait_for(state="visible", timeout=30000)
            comp_row.click()
            comp_detail = page.locator('tr.ds-version[data-result="ds-ui-compact"] + tr.ds-detail')
            comp_detail.get_by_text("无损精简版 · 逐位校验通过").wait_for(state="visible", timeout=10000)

            # Re-open raw version (now superseded) -> click 删除原始帧 -> confirm -> see audit record.
            raw_row = page.locator('tr.ds-version[data-result="ds-ui"]')
            raw_detail = page.locator('tr.ds-version[data-result="ds-ui"] + tr.ds-detail')
            if raw_detail.is_hidden():
                raw_row.click()
            del_btn = raw_detail.locator("button", has_text="删除原始帧")
            del_btn.wait_for(state="visible", timeout=10000)
            del_btn.click()
            confirm_btn = raw_detail.locator(".ds-purge-confirm button", has_text="确认删除原始帧")
            confirm_btn.wait_for(state="visible", timeout=5000)
            confirm_btn.click()
            raw_detail.get_by_text("原始帧删除记录：").wait_for(state="visible", timeout=10000)
            self.assertFalse(Path(self.jobs.path(CAPTURE, "out", "capture", "f0001_tonemapped_8x4.raw")).exists())


if __name__ == "__main__":
    unittest.main()
