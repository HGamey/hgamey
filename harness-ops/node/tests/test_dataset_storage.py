"""End-to-end tests for extra dataset storage targets (LAN replica sync, cold storage move,
file/byte verification, shared-frame protection, secret/path redaction, and /dash/datasets UI)."""
import hashlib
import http.client
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

import test_core_flow_web_cli as core   # puts harness-ops/node on sys.path
from artifact_io import SafeRoot
import dash
import dataset_storage
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler

TIERS = [(8, 4), (16, 8)]
CAPTURE = "a1a1a1a1a1a1"
INDEX = "b2b2b2b2b2b2"
FRAMES = ["f0001", "f0002"]
NAMES = [f"{CAPTURE[:8]}-{f}" for f in FRAMES]


def make_png_bytes(w, h, color):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def wait_for_job(jobs, jid, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = jobs.status(jid)
        if st.get("state") == "finished":
            return st
        time.sleep(0.1)
    raise AssertionError(f"job {jid} did not finish within {timeout}s: {jobs.status(jid)}")


class DatasetStorageConfigUnitTests(unittest.TestCase):
    def test_config_validation_and_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            local_dir = tmp / "replica"
            local_dir.mkdir()
            fake_key = tmp / "id_dummy_key"
            fake_key.write_text("not-a-real-key")
            cfg_path = tmp / "storage.json"
            cfg_path.write_text(json.dumps({
                "schema": "hgamey/dataset-storage@1",
                "targets": [
                    {
                        "id": "lan-win", "name": "局域网副本", "role": "replica", "kind": "ssh_tar",
                        "modes": ["sync"],
                        "ssh": {"destination": "user@198.51.100.10", "identity_file": str(fake_key), "port": 2222},
                        "remote_dir": "D:/Datasets", "verify_shell": "powershell",
                    },
                    {
                        "id": "cold-nas", "name": "冷存储", "role": "cold", "kind": "directory",
                        "modes": ["sync", "move"], "layout": "archive_frames", "path": str(local_dir),
                    },
                ],
            }), encoding="utf-8")
            targets = dataset_storage.load_storage_config(str(cfg_path))
            self.assertEqual([t["id"] for t in targets], ["lan-win", "cold-nas"])
            public_json = json.dumps([dataset_storage.public_target(t) for t in targets])
            # Private addresses, paths and key paths must NEVER appear in public target output.
            for secret in ("198.51.100.10", "user@", str(fake_key), "D:/Datasets", str(local_dir)):
                self.assertNotIn(secret, public_json)

            # Reject bad remote_dir containing shell metacharacters.
            bad_cfg = tmp / "bad.json"
            bad_cfg.write_text(json.dumps({
                "schema": "hgamey/dataset-storage@1",
                "targets": [{
                    "id": "bad", "name": "坏配置", "kind": "ssh_tar",
                    "ssh": {"destination": "user@host"}, "remote_dir": "/tmp;rm -rf /",
                }],
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                dataset_storage.load_storage_config(str(bad_cfg))


class DatasetStorageTests(unittest.TestCase):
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

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.archive = self.tmp / "dataset-archive"
        self.archive.mkdir(parents=True)
        self.replica_dir = self.tmp / "lan-replica"
        self.replica_dir.mkdir(parents=True)
        self.cold_dir = self.tmp / "cold-storage"
        self.cold_dir.mkdir(parents=True)
        self.config_path = self.tmp / "storage.json"
        self.config_path.write_text(json.dumps({
            "schema": "hgamey/dataset-storage@1",
            "targets": [
                {
                    "id": "lan-replica", "name": "局域网副本", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(self.replica_dir),
                },
                {
                    "id": "cold-share", "name": "冷存储", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(self.cold_dir),
                },
            ],
        }), encoding="utf-8")

        self.archive_root = SafeRoot(str(self.archive))
        self.addCleanup(self.archive_root.close)
        self.jobs = Jobs(
            root, {"fixture": (sys.executable, root)}, data_dir=root,
            dataset_archive=self.archive_root, dataset_storage_config=str(self.config_path),
        )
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

    def _register_compact_dataset(self, rid="ds-compact", frame_subset=None, index_jid=INDEX):
        frames_to_use = FRAMES if frame_subset is None else frame_subset
        manifest_frames = []
        total_bytes = 0
        for idx, frame in enumerate(frames_to_use):
            name = f"{CAPTURE[:8]}-{frame}"
            tiers = {}
            frame_json_tiers = {}
            for ti, (w, h) in enumerate(TIERS):
                png_data = make_png_bytes(w, h, (20 * idx + 10, 40 * ti + 20, 90))
                rel_in_frame = f"{w}x{h}/tonemapped.png"
                arch_rel = f"frames/{name}/{rel_in_frame}"
                full = self.archive / arch_rel
                full.parent.mkdir(parents=True, exist_ok=True)
                full.write_bytes(png_data)
                sha = hashlib.sha256(png_data).hexdigest()
                total_bytes += len(png_data)
                tiers[f"{w}x{h}"] = {
                    "tonemapped": {
                        "path": f"archive:{arch_rel}", "size": [w, h], "format": "PNG 8 位 RGB",
                        "bytes": len(png_data), "sha256": sha,
                    }
                }
                frame_json_tiers[f"{w}x{h}"] = {
                    "tonemapped": {
                        "file": rel_in_frame, "size": [w, h], "format": "PNG 8 位 RGB",
                        "bytes": len(png_data), "sha256": sha,
                    }
                }
            (self.archive / "frames" / name / "frame.json").write_text(
                json.dumps({"name": name, "frame": frame, "job": CAPTURE, "scene": "meadow", "tiers": frame_json_tiers}),
                encoding="utf-8",
            )
            manifest_frames.append({"frame": frame, "job": CAPTURE, "scene": "meadow", "tiers": tiers})

        manifest_bytes = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "存储测试集", "version": "20261213", "game_id": "com.example.game",
            "pairing": "real", "scenes": ["meadow"], "jobs": [CAPTURE],
            "frames": manifest_frames, "size_bytes": total_bytes,
        }, ensure_ascii=False).encode("utf-8")
        mp = Path(self.jobs.path(index_jid, "out", f"{rid}-manifest.json"))
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_bytes(manifest_bytes)
        self.jobs._write_meta(index_jid, {"id": index_jid, "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
        code, body = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": rid, "title": "存储测试集",
            "job_id": index_jid, "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": index_jid,
                         "path": f"{rid}-manifest.json"}],
            "dataset": {"name": "存储测试集", "version": "20261213", "pairing": "real",
                        "frames": len(manifest_frames), "scenes": 1, "size_bytes": total_bytes},
        })
        self.assertEqual(code, 201, body)
        return total_bytes

    def test_sync_replica_and_move_cold_with_shared_frame_protection(self):
        total_bytes = self._register_compact_dataset("ds-compact")

        # 1. Public targets endpoint hides filesystem paths.
        code, tlist = self.cli("GET", "/dataset-storage/targets")
        self.assertEqual(code, 200, tlist)
        self.assertEqual([t["id"] for t in tlist["targets"]], ["lan-replica", "cold-share"])
        self.assertNotIn(str(self.replica_dir), json.dumps(tlist))
        self.assertNotIn(str(self.cold_dir), json.dumps(tlist))

        # 2. Sync to LAN replica target (dataset_tar layout) and verify exact counts & bytes.
        code, sync_start = self.cli("POST", "/results/ds-compact/storage/sync", {"target_id": "lan-replica"})
        self.assertEqual(code, 202, sync_start)
        sync_jid = sync_start["job"]["id"]
        done = wait_for_job(self.jobs, sync_jid)
        self.assertEqual(done.get("outcome"), "succeeded", done)
        # Job argv must never contain filesystem paths.
        self.assertNotIn(str(self.replica_dir), json.dumps(done.get("argv", [])))

        code, st = self.cli("GET", "/results/ds-compact/storage")
        self.assertEqual(code, 200, st)
        self.assertEqual(st["center"]["status"], "present")
        rep = next(t for t in st["targets"] if t["id"] == "lan-replica")
        self.assertEqual(rep["status"], "synced")
        self.assertTrue(rep["verified"])
        self.assertEqual(rep["actual_files"], 7)   # 4 data files + 2 frame.json + 1 dataset-manifest.json
        self.assertEqual(rep["expected_files"], 7)
        self.assertEqual(rep["actual_bytes"], total_bytes)
        self.assertEqual(rep["expected_bytes"], total_bytes)
        self.assertEqual(rep["job_id"], sync_jid)
        self.assertTrue((self.replica_dir / "ds-compact" / "dataset-manifest.json").is_file())
        self.assertTrue((self.replica_dir / "ds-compact" / NAMES[0] / "8x4" / "tonemapped.png").is_file())

        # 3. Move guard checks: unsupported mode on sync-only target (409), missing confirmation (400), non-admin agent (403).
        code, _ = self.cli("POST", "/results/ds-compact/storage/move",
                           {"target_id": "lan-replica", "confirm_result_id": "ds-compact"})
        self.assertEqual(code, 409)
        code, _ = self.cli("POST", "/results/ds-compact/storage/move", {"target_id": "cold-share"})
        self.assertEqual(code, 400)
        self.jobs.agents.create({"name": "agent-s"})
        agent_tok = self.jobs.agents.issue_token("agent-s")["token"]
        code, _, body = self._raw_post(
            "/results/ds-compact/storage/move",
            body=json.dumps({"target_id": "cold-share", "confirm_result_id": "ds-compact"}).encode(),
            headers={"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 403, body)

        # 4. Register another active dataset sharing frame 1 -> moving ds-compact to cold must keep frame 1 on center!
        self._register_compact_dataset("ds-active-share", frame_subset=[FRAMES[0]], index_jid="c3c3c3c3c3c3")
        code, move_start = self.cli("POST", "/results/ds-compact/storage/move",
                                    {"target_id": "cold-share", "confirm_result_id": "ds-compact"})
        self.assertEqual(code, 202, move_start)
        move_jid = move_start["job"]["id"]
        done_move = wait_for_job(self.jobs, move_jid)
        self.assertEqual(done_move.get("outcome"), "succeeded", done_move)

        # Cold storage has BOTH frames verified; center kept shared frame 1 and removed unshared frame 2!
        self.assertTrue((self.cold_dir / "frames" / NAMES[0] / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "frames" / NAMES[1] / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "datasets" / "ds-compact" / "frames.txt").is_file())
        self.assertTrue((self.archive / "frames" / NAMES[0] / "8x4" / "tonemapped.png").is_file())
        self.assertFalse((self.archive / "frames" / NAMES[1]).exists())

        code, after = self.cli("GET", "/results/ds-compact/storage")
        self.assertEqual(code, 200, after)
        self.assertEqual(after["center"]["status"], "partial")
        self.assertEqual(after["center"]["present_files"], 2)
        cold = next(t for t in after["targets"] if t["id"] == "cold-share")
        self.assertEqual(cold["status"], "moved")
        self.assertTrue(cold["verified"])
        self.assertEqual(cold["actual_files"], 6)   # 4 data files + 2 frame.json
        self.assertEqual(cold["actual_bytes"], total_bytes)
        self.assertEqual(cold["removed_source_files"], 2)
        self.assertEqual(cold["protected_files"], 2)
        self.assertEqual(len(after["history"]), 2)

        # 5. After moving to cold storage (frame 2 removed from center archive), BOTH whole-version
        #    and single-frame downloads still succeed via cold storage archive_frames fallback!
        expected_f2 = (self.cold_dir / "frames" / NAMES[1] / "8x4" / "tonemapped.png").read_bytes()
        code, _, whole_tar = self._raw_get("/results/ds-compact/download",
                                           headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 200)
        with tarfile.open(fileobj=io.BytesIO(whole_tar), mode="r:") as tf:
            names = tf.getnames()
            self.assertIn(f"ds-compact/{NAMES[0]}/8x4/tonemapped.png", names)
            self.assertIn(f"ds-compact/{NAMES[1]}/8x4/tonemapped.png", names)
            self.assertEqual(tf.extractfile(f"ds-compact/{NAMES[1]}/8x4/tonemapped.png").read(), expected_f2)

        code, _, frame_tar = self._raw_get(f"/results/ds-compact/download?frame={NAMES[1]}",
                                           headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 200)
        with tarfile.open(fileobj=io.BytesIO(frame_tar), mode="r:") as tf:
            self.assertEqual(tf.extractfile(f"ds-compact-{NAMES[1]}/8x4/tonemapped.png").read(), expected_f2)

        code, _, one_file = self._raw_get(
            f"/results/ds-compact/download?frame={NAMES[1]}&tier=8x4&channel=tonemapped",
            headers={"Authorization": f"Bearer {core.ADMIN}"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(one_file, expected_f2)

        # Symlink placed inside cold fallback target must still be refused (SafeRoot O_NOFOLLOW).
        moved_file = self.cold_dir / "frames" / NAMES[1] / "8x4" / "tonemapped.png"
        real_copy = self.tmp / "outside.png"
        real_copy.write_bytes(expected_f2)
        moved_file.unlink()
        os.symlink(real_copy, moved_file)
        code, _, _ = self._raw_get(f"/results/ds-compact/download?frame={NAMES[1]}",
                                   headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 400)

    def test_datasets_page_storage_sync_and_move_ui(self):
        self._register_compact_dataset("ds-store-ui")
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
            row = page.locator('tr.ds-version[data-result="ds-store-ui"]')
            row.wait_for(state="visible", timeout=10000)
            row.click()
            detail = page.locator('tr.ds-version[data-result="ds-store-ui"] + tr.ds-detail')

            # Sync to 局域网副本 via UI button and wait for verified tag.
            sync_btn = detail.locator("button", has_text="同步到局域网副本")
            sync_btn.wait_for(state="visible", timeout=10000)
            sync_btn.click()
            detail.get_by_text("局域网副本 · 已同步并核对").wait_for(state="visible", timeout=30000)

            # Move to 冷存储 via UI button -> inline confirmation -> verified moved tag & center absent.
            move_btn = detail.locator("button", has_text="挪动到冷存储")
            move_btn.wait_for(state="visible", timeout=10000)
            move_btn.click()
            confirm_btn = detail.locator(".ds-move-confirm button", has_text="确认挪动到冷存储")
            confirm_btn.wait_for(state="visible", timeout=5000)
            confirm_btn.click()
            detail.get_by_text("冷存储 · 已挪动并核对").wait_for(state="visible", timeout=30000)
            detail.get_by_text("中心存档 · 已挪走 / 不在盘").wait_for(state="visible", timeout=10000)
            self.assertFalse((self.archive / "frames" / NAMES[0]).exists())

    def test_ssh_tar_real_popen_streams_without_closed_file_or_stderr_deadlock_and_reports_error_tail(self):
        self._register_compact_dataset("ds-ssh-real")
        ds = dataset_storage.dataset_download.Dataset(self.jobs.results, "ds-ssh-real")
        remote_dir = self.tmp / "ssh_dest"
        fakebin = self.tmp / "fake_ssh_bin"
        fakebin.mkdir()

        # Fake `ssh` executable run via real subprocess.Popen: emits >100 KiB of stderr
        # noise while executing the remote shell command against stdin so any missing
        # stderr draining would deadlock and any closed-stdin flush bug would raise.
        fake_ssh = fakebin / "ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys\n"
            "remote_cmd = sys.argv[-1]\n"
            "if os.environ.get('FAKE_SSH_FAIL') == '1':\n"
            "    sys.stderr.write('ssh: connect to host example.invalid: Permission denied (publickey)\\n')\n"
            "    sys.stderr.flush()\n"
            "    sys.exit(255)\n"
            "if 'tar -xf -' in remote_cmd:\n"
            "    # Emit >100 KiB to stderr before/during reading stdin to exercise pipe draining.\n"
            "    sys.stderr.write(('W' * 1023 + '\\n') * 120)\n"
            "    sys.stderr.flush()\n"
            "rc = subprocess.run(['sh', '-c', remote_cmd], stdin=sys.stdin).returncode\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)

        target = {
            "id": "ssh-local",
            "name": "测试 SSH 副本",
            "role": "replica",
            "kind": "ssh_tar",
            "layout": "dataset_tar",
            "remote_dir": str(remote_dir),
            "verify_shell": "posix",
            "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
        }
        # Pre-existing extra file (like a manual README.md) in the remote dataset dir must be
        # recorded in extra_files and MUST NOT fail verification.
        (remote_dir / "ds-ssh-real").mkdir(parents=True, exist_ok=True)
        (remote_dir / "ds-ssh-real" / "README.md").write_bytes(b"R" * 2468)

        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}):
            res = dataset_storage._sync_ssh_tar(ds, target)
            self.assertTrue(res["verified"], res)
            self.assertEqual(res["actual_files"], res["expected_files"])
            self.assertEqual(res["actual_bytes"], res["expected_bytes"])
            self.assertEqual(res["extra_files_count"], 1)
            self.assertEqual(res["extra_files"], [{"path": "README.md", "bytes": 2468}])
            self.assertTrue((remote_dir / "ds-ssh-real" / NAMES[0] / "8x4" / "tonemapped.png").is_file())

            # Missing or size-mismatched manifest file MUST fail verification.
            expected = dataset_storage._expected_dataset_tar_map(ds)
            actual = dict(expected)
            actual["README.md"] = 2468
            actual[f"{NAMES[0]}/8x4/tonemapped.png"] += 1
            actual.pop(f"{NAMES[1]}/8x4/tonemapped.png")
            bad = dataset_storage._compare_manifest_files(expected, actual)
            self.assertFalse(bad["verified"])
            self.assertEqual(bad["missing_count"], 1)
            self.assertEqual(bad["size_mismatch_count"], 1)
            self.assertEqual(bad["extra_files_count"], 1)

            # Remote inventory parser normalizes Windows backslashes and CRLF.
            parsed = dataset_storage._parse_remote_inventory(
                "2468\tREADME.md\r\n128\tframe_000001\\8x4\\tonemapped.png\r\n"
            )
            self.assertEqual(parsed, {"README.md": 2468, "frame_000001/8x4/tonemapped.png": 128})

            # Failing ssh reports BOTH exit code 255 and stderr tail.
            with mock.patch.dict(os.environ, {"FAKE_SSH_FAIL": "1"}):
                with self.assertRaises(dataset_storage.StorageError) as ctx:
                    dataset_storage._sync_ssh_tar(ds, target)
                self.assertIn("255", str(ctx.exception))
                self.assertIn("Permission denied", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
