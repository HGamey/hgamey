"""End-to-end tests for extra dataset storage targets (LAN replica sync, cold storage move,
file/byte verification, shared-frame protection, secret/path redaction, and /dash/datasets UI)."""
import hashlib
import http.client
import io
import json
import os
import shutil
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

            # auto_sync allowed on role=replica with sync, rejected on role=cold or non-bool.
            auto_cfg = tmp / "auto.json"
            auto_cfg.write_text(json.dumps({
                "schema": "hgamey/dataset-storage@1",
                "targets": [{
                    "id": "auto-rep", "name": "自动副本", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(local_dir), "auto_sync": True,
                }],
            }), encoding="utf-8")
            loaded = dataset_storage.load_storage_config(str(auto_cfg))
            self.assertTrue(loaded[0]["auto_sync"])
            self.assertTrue(dataset_storage.public_target(loaded[0])["auto_sync"])

            bad_cold = tmp / "bad-cold.json"
            bad_cold.write_text(json.dumps({
                "schema": "hgamey/dataset-storage@1",
                "targets": [{
                    "id": "cold-bad", "name": "冷存储", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(local_dir), "auto_sync": True,
                }],
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                dataset_storage.load_storage_config(str(bad_cold))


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

    def _register_compact_dataset(self, rid="ds-compact", frame_subset=None, index_jid=INDEX, *, version="20261213", supersedes=None):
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
            "dataset": "存储测试集", "version": version, "game_id": "com.example.game",
            "pairing": "real", "scenes": ["meadow"], "jobs": [CAPTURE],
            "frames": manifest_frames, "size_bytes": total_bytes,
        }, ensure_ascii=False).encode("utf-8")
        mp = Path(self.jobs.path(index_jid, "out", f"{rid}-manifest.json"))
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_bytes(manifest_bytes)
        self.jobs._write_meta(index_jid, {"id": index_jid, "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
        payload = {
            "schema": "phonefarm/result@1", "result_id": rid, "title": "存储测试集",
            "job_id": index_jid, "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": index_jid,
                         "path": f"{rid}-manifest.json"}],
            "dataset": {"name": "存储测试集", "version": version, "pairing": "real",
                        "frames": len(manifest_frames), "scenes": 1, "size_bytes": total_bytes},
        }
        if supersedes:
            payload["supersedes"] = supersedes
        code, body = self.cli("POST", "/results", payload)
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

            # SSH delete removes ONLY the requested version dir, leaves sibling untouched, is idempotent,
            # and refuses symlinks.
            sibling = remote_dir / "ds-ssh-keep"
            sibling.mkdir(parents=True, exist_ok=True)
            (sibling / "dataset-manifest.json").write_text("{}", encoding="utf-8")

            del_res = dataset_storage._delete_ssh_tar("ds-ssh-real", target)
            self.assertTrue(del_res["verified"])
            self.assertFalse(del_res["already_absent"])
            self.assertEqual(del_res["removed_files"], res["expected_files"] + 1)  # +1 for pre-existing README.md
            self.assertGreater(del_res["removed_bytes"], res["expected_bytes"])
            self.assertFalse((remote_dir / "ds-ssh-real").exists())
            self.assertTrue((sibling / "dataset-manifest.json").is_file(), "sibling version must stay untouched")

            # Deleting an already-absent directory succeeds idempotently.
            absent_res = dataset_storage._delete_ssh_tar("ds-ssh-real", target)
            self.assertTrue(absent_res["verified"])
            self.assertTrue(absent_res["already_absent"])
            self.assertEqual(absent_res["removed_files"], 0)

            # Symlink placed at target version path must be refused.
            outside = self.tmp / "outside_dir"
            outside.mkdir()
            (outside / "keep.txt").write_text("important", encoding="utf-8")
            os.symlink(outside, remote_dir / "ds-ssh-link")
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage._delete_ssh_tar("ds-ssh-link", target)
            self.assertTrue((outside / "keep.txt").is_file())

            # Failing ssh on delete reports exit code and stderr tail.
            with mock.patch.dict(os.environ, {"FAKE_SSH_FAIL": "1"}):
                with self.assertRaises(dataset_storage.StorageError) as ctx:
                    dataset_storage._delete_ssh_tar("ds-ssh-keep", target)
                self.assertIn("255", str(ctx.exception))
                self.assertIn("Permission denied", str(ctx.exception))

        # PowerShell SSH delete encodes safe script targeting only <remote_dir>\<rid> and parses DELETED/ABSENT.
        ps_target = {
            **target,
            "remote_dir": "C:/Datasets/HGamey",
            "verify_shell": "powershell",
        }
        captured_cmds = []

        def fake_ps_run(cmd, **_kw):
            captured_cmds.append(cmd)
            out = "DELETED\t12\t4096\r\n" if len(captured_cmds) == 1 else "ABSENT\r\n"
            return mock.Mock(returncode=0, stdout=out, stderr="")

        with mock.patch.object(dataset_storage.subprocess, "run", side_effect=fake_ps_run):
            ps_del = dataset_storage._delete_ssh_tar("ds-win-v1", ps_target)
            ps_abs = dataset_storage._delete_ssh_tar("ds-win-v1", ps_target)
        self.assertEqual((ps_del["removed_files"], ps_del["removed_bytes"], ps_del["already_absent"]), (12, 4096, False))
        self.assertTrue(ps_abs["already_absent"])
        import base64
        encoded_part = captured_cmds[0][-1].split("-EncodedCommand ", 1)[1]
        ps_text = base64.b64decode(encoded_part).decode("utf-16-le")
        self.assertIn("C:\\Datasets\\HGamey", ps_text)
        self.assertIn("Join-Path $base 'ds-win-v1'", ps_text)
        self.assertIn("ReparsePoint", ps_text)
        self.assertIn("GetDirectoryName", ps_text)

    def test_directory_delete_guards_isolation_audit_and_superseded_replica_ui(self):
        self._register_compact_dataset("ds-v1", version="20261213", index_jid="d1d1d1d1d1d1")
        self._register_compact_dataset("ds-v2", version="20261214", index_jid="d2d2d2d2d2d2", supersedes="ds-v1")

        # Sync both versions to lan-replica (dataset_tar directory target).
        for rid in ("ds-v1", "ds-v2"):
            code, start = self.cli("POST", f"/results/{rid}/storage/sync", {"target_id": "lan-replica"})
            self.assertEqual(code, 202, start)
            done = wait_for_job(self.jobs, start["job"]["id"])
            self.assertEqual(done.get("outcome"), "succeeded", done)
        self.assertTrue((self.replica_dir / "ds-v1" / "dataset-manifest.json").is_file())
        self.assertTrue((self.replica_dir / "ds-v2" / "dataset-manifest.json").is_file())

        # Guards: missing confirmation (400), non-admin agent (403), archive_frames target (409).
        code, _ = self.cli("POST", "/results/ds-v1/storage/delete", {"target_id": "lan-replica"})
        self.assertEqual(code, 400)
        code, _ = self.cli("POST", "/results/ds-v1/storage/delete",
                           {"target_id": "cold-share", "confirm_result_id": "ds-v1"})
        self.assertEqual(code, 409)
        self.jobs.agents.create({"name": "agent-del"})
        agent_tok = self.jobs.agents.issue_token("agent-del")["token"]
        code, _, body = self._raw_post(
            "/results/ds-v1/storage/delete",
            body=json.dumps({"target_id": "lan-replica", "confirm_result_id": "ds-v1"}).encode(),
            headers={"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 403, body)

        # Symlink guard on directory delete helper.
        outside = self.tmp / "sym_outside"
        outside.mkdir()
        (outside / "safe.txt").write_text("keep", encoding="utf-8")
        os.symlink(outside, self.replica_dir / "ds-sym")
        with self.assertRaises(dataset_storage.StorageError):
            dataset_storage._delete_directory_dataset_tar(
                "ds-sym", {"path": str(self.replica_dir), "layout": "dataset_tar"}
            )
        self.assertTrue((outside / "safe.txt").is_file())
        (self.replica_dir / "ds-sym").unlink()

        # Bulk /datasets/storage reports both synced replicas with can_delete=True.
        code, bulk = self.cli("GET", "/datasets/storage")
        self.assertEqual(code, 200, bulk)
        self.assertIn("ds-v1", bulk["items"])
        self.assertIn("ds-v2", bulk["items"])
        self.assertTrue(bulk["items"]["ds-v1"][0]["can_delete"])

        # Playwright UI: stale-replica banner lists superseded ds-v1 (not active ds-v2),
        # row tag highlights it, inline confirm deletes ONLY ds-v1, leaves ds-v2 intact, and logs history.
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")

            banner = page.locator("#ds-stale-replicas")
            banner.wait_for(state="visible", timeout=10000)
            banner_text = banner.inner_text()
            self.assertIn("ds-v1", banner_text)
            self.assertIn("局域网副本", banner_text)
            self.assertNotIn("ds-v2\n", banner_text)

            v1_row = page.locator('tr.ds-version[data-result="ds-v1"]')
            v1_row.locator(".ds-stale-tag", has_text="仍在 局域网副本").wait_for(state="visible", timeout=10000)

            # Delete superseded ds-v1 from the top banner with explicit confirmation.
            banner.locator("button", has_text="从局域网副本删除").click()
            confirm = banner.locator(".ds-stale-confirm button", has_text="确认从局域网副本删除")
            confirm.wait_for(state="visible", timeout=5000)
            confirm.click()
            banner.wait_for(state="detached", timeout=30000)

            # Only ds-v1's directory was removed; ds-v2 and center archive stay untouched!
            self.assertFalse((self.replica_dir / "ds-v1").exists())
            self.assertTrue((self.replica_dir / "ds-v2" / "dataset-manifest.json").is_file())
            self.assertTrue((self.archive / "frames" / NAMES[0] / "8x4" / "tonemapped.png").is_file())

            # Expanded ds-v1 storage panel shows deleted state and audit history.
            v1_row.click()
            v1_detail = page.locator('tr.ds-version[data-result="ds-v1"] + tr.ds-detail')
            v1_detail.get_by_text("局域网副本 · 已从目标删除").wait_for(state="visible", timeout=10000)
            v1_detail.locator(".ds-storage-history").wait_for(state="visible", timeout=10000)
            self.assertIn("删除 @ 局域网副本", v1_detail.locator(".ds-storage-history").inner_text())

            # Expanded ds-v2 panel also supports deleting from replica with inline confirmation.
            v2_row = page.locator('tr.ds-version[data-result="ds-v2"]')
            v2_row.click()
            v2_detail = page.locator('tr.ds-version[data-result="ds-v2"] + tr.ds-detail')
            v2_detail.locator("button", has_text="从局域网副本删除").wait_for(state="visible", timeout=10000)
            v2_detail.locator("button", has_text="从局域网副本删除").click()
            v2_detail.locator(".ds-delete-confirm button", has_text="确认从局域网副本删除").click()
            v2_detail.get_by_text("局域网副本 · 已从目标删除").wait_for(state="visible", timeout=30000)
            self.assertFalse((self.replica_dir / "ds-v2").exists())

        # API audit record check: ds-v1 has both delete and sync ops recorded, and delete works even when center is absent.
        code, st = self.cli("GET", "/results/ds-v1/storage")
        self.assertEqual(code, 200, st)
        rep = next(t for t in st["targets"] if t["id"] == "lan-replica")
        self.assertEqual(rep["status"], "deleted")
        self.assertEqual(rep["removed_target_files"], 7)
        self.assertGreater(rep["removed_target_bytes"], 0)
        self.assertEqual([h["mode"] for h in st["history"][:2]], ["delete", "sync"])

        # Remove center archive files and confirm idempotent delete still succeeds without center files.
        for f in NAMES:
            p = self.archive / "frames" / f
            if p.exists():
                import shutil
                shutil.rmtree(p)
        code, again = self.cli("POST", "/results/ds-v1/storage/delete",
                               {"target_id": "lan-replica", "confirm_result_id": "ds-v1"})
        self.assertEqual(code, 202, again)
        done_again = wait_for_job(self.jobs, again["job"]["id"])
        self.assertEqual(done_again.get("outcome"), "succeeded", done_again)

    def test_move_protects_other_superseded_versions_and_completes_partial_move_with_dedup_accounting(self):
        # Reproduce multi-version superseded chain:
        #   ds-old-a (superseded by ds-old-b): [F0, F1]
        #   ds-old-b (superseded by ds-active): [F0, F1]
        #   ds-active (active): [F0] only -> F1 is referenced ONLY by superseded ds-old-a + ds-old-b.
        b_both = self._register_compact_dataset(
            "ds-old-a", version="20261211", frame_subset=FRAMES, index_jid="a1a1a1a1a1a1",
        )
        self._register_compact_dataset(
            "ds-old-b", version="20261212", frame_subset=FRAMES, index_jid="b2b2b2b2b2b2",
            supersedes=["ds-old-a"],
        )
        b_f0 = self._register_compact_dataset(
            "ds-active", version="20261214", frame_subset=[FRAMES[0]], index_jid="c3c3c3c3c3c3",
            supersedes=["ds-old-b"],
        )
        b_f1 = b_both - b_f0
        self.assertGreater(b_f0, 0)
        self.assertGreater(b_f1, 0)

        # 1. Deduplicated accounting before any move:
        #    apparent_sum = F0*3 + F1*2, but real unique archive total is ONLY F0 + F1!
        code, bulk = self.cli("GET", "/datasets/storage")
        self.assertEqual(code, 200, bulk)
        arch = bulk["center_summary"]["archive"]
        self.assertEqual(arch["unique_present_bytes"], b_both)
        self.assertEqual(arch["unique_present_files"], 4)
        self.assertEqual(arch["active_unique_present_bytes"], b_f0)
        self.assertEqual(arch["superseded_only_present_bytes"], b_f1)
        self.assertEqual(arch["apparent_sum_present_bytes"], b_both * 2 + b_f0)
        self.assertEqual(arch["active_versions"], 1)
        self.assertEqual(arch["superseded_versions"], 2)

        c_act = bulk["center_by_result"]["ds-active"]
        self.assertEqual(c_act["present_bytes"], b_f0)
        self.assertEqual(c_act["apparent_present_bytes"], b_f0)
        self.assertEqual(c_act["exclusive_active_bytes"], b_f0)
        self.assertEqual(c_act["exclusive_bytes"], 0)  # shared with ds-old-a & ds-old-b
        self.assertEqual(c_act["superseded_only_bytes"], 0)

        for old_rid in ("ds-old-a", "ds-old-b"):
            c_old = bulk["center_by_result"][old_rid]
            self.assertEqual(c_old["present_bytes"], b_both)
            self.assertEqual(c_old["exclusive_bytes"], 0)
            self.assertEqual(c_old["exclusive_active_bytes"], 0)
            self.assertEqual(c_old["superseded_only_bytes"], b_f1)
            self.assertEqual(c_old["shared_present_bytes"], b_both)

        # 2. Move ds-old-a to cold-share: MUST protect F1 because ds-old-b is NOT yet moved on cold-share!
        code, m1 = self.cli("POST", "/results/ds-old-a/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-old-a"})
        self.assertEqual(code, 202, m1)
        self.assertEqual(wait_for_job(self.jobs, m1["job"]["id"]).get("outcome"), "succeeded")

        # F1 MUST remain on center, so ds-old-b stays 100% present (no partial regression)!
        self.assertTrue((self.archive / "frames" / NAMES[1] / "8x4" / "tonemapped.png").is_file())
        code, st_a = self.cli("GET", "/results/ds-old-a/storage")
        cold_a = next(t for t in st_a["targets"] if t["id"] == "cold-share")
        self.assertEqual(cold_a["status"], "moved")
        self.assertTrue(cold_a["verified"])
        self.assertEqual(cold_a["removed_source_files"], 0)
        self.assertEqual(cold_a["protected_files"], 4)

        code, st_b = self.cli("GET", "/results/ds-old-b/storage")
        self.assertEqual(st_b["center"]["status"], "present")
        self.assertEqual(st_b["center"]["present_files"], 4)

        # 3. Now move ds-old-b to cold-share: ds-old-a is already verified as moved on cold-share,
        #    so F0 stays protected (for ds-active) and F1 is NOW cleanly removed from center!
        code, m2 = self.cli("POST", "/results/ds-old-b/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-old-b"})
        self.assertEqual(code, 202, m2)
        self.assertEqual(wait_for_job(self.jobs, m2["job"]["id"]).get("outcome"), "succeeded")

        self.assertTrue((self.archive / "frames" / NAMES[0] / "8x4" / "tonemapped.png").is_file())
        self.assertFalse((self.archive / "frames" / NAMES[1]).exists())
        code, st_b2 = self.cli("GET", "/results/ds-old-b/storage")
        cold_b = next(t for t in st_b2["targets"] if t["id"] == "cold-share")
        self.assertEqual(cold_b["status"], "moved")
        self.assertTrue(cold_b["verified"])
        self.assertEqual(cold_b["removed_source_files"], 2)
        self.assertEqual(cold_b["protected_files"], 2)

        # Deduplicated summary reflects F1 removed from center: unique_present_bytes == F0, superseded_only == 0.
        code, bulk2 = self.cli("GET", "/datasets/storage")
        arch2 = bulk2["center_summary"]["archive"]
        self.assertEqual(arch2["unique_present_bytes"], b_f0)
        self.assertEqual(arch2["superseded_only_present_bytes"], 0)

        # 4. Partial-move completion recovery: register a superseded version whose F1 is missing on center
        #    but already verified in cold-share (with custom metadata in cold-share's frame.json).
        cold_fj = self.cold_dir / "frames" / NAMES[1] / "frame.json"
        fj_data = json.loads(cold_fj.read_text(encoding="utf-8"))
        fj_data["preserved_marker"] = "keep-original-raw-sha"
        cold_fj.write_text(json.dumps(fj_data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

        self._register_compact_dataset(
            "ds-partial-legacy", version="20261210", frame_subset=FRAMES, index_jid="d4d4d4d4d4d4",
            supersedes=["ds-old-a"],
        )
        # Simulate F1 having been removed from center archive (already present in cold-share).
        shutil.rmtree(self.archive / "frames" / NAMES[1])
        # Re-supersede ds-partial-legacy so it's a superseded version with partial center presence.
        code, sup_resp = self.cli("POST", "/results/ds-active/supersedes", {"supersedes": ["ds-partial-legacy"]})
        self.assertEqual(code, 200, sup_resp)

        code, st_p = self.cli("GET", "/results/ds-partial-legacy/storage")
        self.assertEqual(code, 200, st_p)
        self.assertEqual(st_p["center"]["status"], "partial")
        self.assertEqual(st_p["center"]["present_files"], 2)
        self.assertEqual(st_p["center"]["expected_files"], 4)
        cold_p = next(t for t in st_p["targets"] if t["id"] == "cold-share")
        self.assertTrue(cold_p["can_move"])
        self.assertEqual(cold_p["move_already_on_target_files"], 2)

        # Completing move succeeds and preserves the original frame.json on cold-share!
        code, mp = self.cli("POST", "/results/ds-partial-legacy/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-partial-legacy"})
        self.assertEqual(code, 202, mp)
        self.assertEqual(wait_for_job(self.jobs, mp["job"]["id"]).get("outcome"), "succeeded")
        self.assertEqual(json.loads(cold_fj.read_text(encoding="utf-8")).get("preserved_marker"), "keep-original-raw-sha")
        code, st_p2 = self.cli("GET", "/results/ds-partial-legacy/storage")
        cold_p2 = next(t for t in st_p2["targets"] if t["id"] == "cold-share")
        self.assertEqual(cold_p2["status"], "moved")
        self.assertTrue(cold_p2["verified"])
        self.assertEqual(cold_p2["actual_files"], 6)

        # 5. If a file is missing from BOTH center and cold-share, move MUST still be refused (409).
        (self.cold_dir / "frames" / NAMES[1] / "8x4" / "tonemapped.png").unlink()
        code, st_missing = self.cli("GET", "/results/ds-partial-legacy/storage")
        cold_missing = next(t for t in st_missing["targets"] if t["id"] == "cold-share")
        self.assertFalse(cold_missing["can_move"])
        code, err = self.cli("POST", "/results/ds-partial-legacy/storage/move",
                             {"target_id": "cold-share", "confirm_result_id": "ds-partial-legacy"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err.get("code"), "dataset_source_incomplete")

    def test_move_fails_closed_when_another_compact_manifest_is_missing(self):
        # 1. Register ds-move-src ([F0, F1]), another compact version ds-other-compact ([F1]),
        #    and a legacy non-compact dataset ds-legacy-raw with NO dataset-manifest source.
        self._register_compact_dataset("ds-move-src", version="20261211", frame_subset=FRAMES, index_jid="a1a1a1a1a1a1")
        other_idx = "b2b2b2b2b2b2"
        self._register_compact_dataset("ds-other-compact", version="20261212", frame_subset=[FRAMES[1]],
                                       index_jid=other_idx)

        leg_jid = "c3c3c3c3c3c3"
        leg_out = Path(self.jobs.dir) / leg_jid / "out"
        leg_out.mkdir(parents=True, exist_ok=True)
        (leg_out / "report.json").write_text('{"ok": true}\n', encoding="utf-8")
        self.jobs._write_meta(leg_jid, {"id": leg_jid, "bin": "fixture", "argv": [], "started": 1.0,
                                        "ended": 2.0, "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0})
        code, leg_res = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-legacy-raw", "title": "早期原始集",
            "job_id": leg_jid, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "dataset": {"name": "早期原始集", "version": "20261113", "pairing": "real"},
            "sources": [{"kind": "job_output", "name": "report", "job_id": leg_jid, "path": "report.json"}],
        })
        self.assertEqual(code, 201, leg_res)

        # Moving ds-move-src succeeds: ds-legacy-raw (non-compact, no manifest) does NOT block archive moves,
        # while ds-other-compact's F1 stays protected and only unshared F0 is removed.
        code, m1 = self.cli("POST", "/results/ds-move-src/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-move-src"})
        self.assertEqual(code, 202, m1)
        done1 = wait_for_job(self.jobs, m1["job"]["id"])
        self.assertEqual(done1.get("outcome"), "succeeded", done1)
        self.assertFalse((self.archive / "frames" / NAMES[0]).exists())
        self.assertTrue((self.archive / "frames" / NAMES[1] / "8x4" / "tonemapped.png").is_file())

        # 2. Register ds-second-compact ([F1]), then remove ds-other-compact's manifest on disk:
        #    moving ds-second-compact MUST fail closed and MUST NOT unlink F1 from center archive!
        self._register_compact_dataset("ds-second-compact", version="20261213", frame_subset=[FRAMES[1]],
                                       index_jid="e5e5e5e5e5e5")
        other_man_path = Path(self.jobs.path(other_idx, "out", "ds-other-compact-manifest.json"))
        other_man_path.unlink()

        code, m2 = self.cli("POST", "/results/ds-second-compact/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-second-compact"})
        self.assertEqual(code, 202, m2)
        done2 = wait_for_job(self.jobs, m2["job"]["id"])
        self.assertEqual(done2.get("outcome"), "failed", done2)
        self.assertTrue((self.archive / "frames" / NAMES[1] / "8x4" / "tonemapped.png").is_file())
        code, st2 = self.cli("GET", "/results/ds-second-compact/storage")
        cold2 = next(t for t in st2["targets"] if t["id"] == "cold-share")
        self.assertEqual(cold2["status"], "failed")
        self.assertIn("ds-other-compact", cold2["error"] or "")
        self.assertIn("拒绝清理中心源文件", cold2["error"] or "")

        # 3. Compact dataset registered WITHOUT any dataset-manifest source -> also fails closed!
        bad_jid = "d4d4d4d4d4d4"
        bad_out = Path(self.jobs.dir) / bad_jid / "out"
        bad_out.mkdir(parents=True, exist_ok=True)
        (bad_out / "compact-report.json").write_text('{"ok": true}\n', encoding="utf-8")
        self.jobs._write_meta(bad_jid, {"id": bad_jid, "bin": "fixture", "argv": [], "started": 1.0,
                                        "ended": 2.0, "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0})
        code, bad_res = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-missing-man-compact", "title": "缺清单精简版",
            "job_id": bad_jid, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "dataset": {"name": "缺清单集", "version": "20261214-compact", "pairing": "real"},
            "sources": [{"kind": "job_output", "name": "compact-report", "job_id": bad_jid, "path": "compact-report.json"}],
        })
        self.assertEqual(code, 201, bad_res)

        with self.assertRaises(dataset_storage.StorageError) as ctx:
            dataset_storage._protected_source_items(
                self.jobs.results, "ds-other-compact",
                db_path=self.jobs.dataset_storage.db_path, target_id="cold-share",
            )
        self.assertIn("ds-missing-man-compact", str(ctx.exception))
        self.assertIn("拒绝清理中心源文件", str(ctx.exception))

    def test_datasets_page_shows_dedup_summary_exclusive_sizes_and_partial_move_ui(self):
        self._register_compact_dataset("ds-ui-old", version="20261211", frame_subset=FRAMES, index_jid="e5e5e5e5e5e5")
        self._register_compact_dataset("ds-ui-new", version="20261214", frame_subset=[FRAMES[0]],
                                       index_jid="f6f6f6f6f6f6", supersedes=["ds-ui-old"])
        # Simulate ds-ui-old already having F1 in cold-share and missing from center (partial).
        f1_src = self.archive / "frames" / NAMES[1]
        f1_cold = self.cold_dir / "frames" / NAMES[1]
        shutil.copytree(f1_src, f1_cold)
        shutil.rmtree(f1_src)

        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")

            summary = page.locator("#ds-center-summary")
            summary.wait_for(state="visible", timeout=10000)
            stext = summary.inner_text()
            self.assertIn("中心归档真实占用（去重）", stext)
            self.assertIn("表观累加", stext)

            new_row = page.locator('tr.ds-version[data-result="ds-ui-new"]')
            new_row.wait_for(state="visible", timeout=10000)
            new_row.locator(".ds-size-primary", has_text="独占").wait_for(state="visible", timeout=10000)
            new_row.locator(".ds-size-apparent", has_text="表观").wait_for(state="visible", timeout=10000)

            old_row = page.locator('tr.ds-version[data-result="ds-ui-old"]')
            old_row.click()
            old_detail = page.locator('tr.ds-version[data-result="ds-ui-old"] + tr.ds-detail')
            old_detail.get_by_text("表观").wait_for(state="visible", timeout=10000)
            move_btn = old_detail.locator("button", has_text="补完挪动到冷存储")
            move_btn.wait_for(state="visible", timeout=10000)
            move_btn.click()
            old_detail.locator(".ds-move-confirm button", has_text="确认挪动到冷存储").click()
            old_detail.get_by_text("冷存储 · 已挪动并核对").wait_for(state="visible", timeout=30000)


class DatasetAutoSyncTests(unittest.TestCase):
    cli = core.CoreFlowTests.cli
    _browser_page = core.CoreFlowTests._browser_page
    request = DatasetStorageTests.request
    _register_compact_dataset = DatasetStorageTests._register_compact_dataset
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.archive = self.tmp / "dataset-archive"
        self.archive.mkdir(parents=True)
        self.auto_replica_dir = self.tmp / "auto-replica"
        self.auto_replica_dir.mkdir(parents=True)
        self.manual_replica_dir = self.tmp / "manual-replica"
        self.manual_replica_dir.mkdir(parents=True)
        self.cold_dir = self.tmp / "cold-storage"
        self.cold_dir.mkdir(parents=True)
        self.config_path = self.tmp / "storage.json"
        self.config_path.write_text(json.dumps({
            "schema": "hgamey/dataset-storage@1",
            "targets": [
                {
                    "id": "auto-replica", "name": "自动副本", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(self.auto_replica_dir),
                    "auto_sync": True,
                },
                {
                    "id": "manual-replica", "name": "手动副本", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(self.manual_replica_dir),
                    "auto_sync": False,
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

    def test_auto_sync_triggers_on_verified_archive_and_never_duplicates(self):
        self._register_compact_dataset("ds-auto-1", version="20261214")
        # Wait for the auto-started job on auto-replica
        code, st = self.cli("GET", "/results/ds-auto-1/storage")
        self.assertEqual(code, 200, st)
        by_tid = {t["id"]: t for t in st["targets"]}
        self.assertIsNotNone(by_tid["auto-replica"]["job_id"], by_tid["auto-replica"])
        self.assertEqual(by_tid["auto-replica"]["actor"], "auto")
        self.assertIsNone(by_tid["manual-replica"]["job_id"])
        self.assertEqual(by_tid["manual-replica"]["status"], "none")
        self.assertIsNone(by_tid["cold-share"]["job_id"])
        self.assertEqual(by_tid["cold-share"]["status"], "none")

        jid = by_tid["auto-replica"]["job_id"]
        done = wait_for_job(self.jobs, jid)
        self.assertEqual(done.get("outcome"), "succeeded", done)
        self.assertEqual(done.get("actor_id"), "auto")

        code, st2 = self.cli("GET", "/results/ds-auto-1/storage")
        self.assertEqual(code, 200, st2)
        auto_t = next(t for t in st2["targets"] if t["id"] == "auto-replica")
        self.assertEqual(auto_t["status"], "synced")
        self.assertTrue(auto_t["verified"])
        self.assertEqual(auto_t["actor"], "auto")
        self.assertEqual(st2["history"][0]["actor"], "auto")
        self.assertEqual(st2["history"][0]["job_id"], jid)
        self.assertTrue((self.auto_replica_dir / "ds-auto-1" / "dataset-manifest.json").is_file())
        self.assertFalse((self.manual_replica_dir / "ds-auto-1").exists())

        # Re-invoking maybe_auto_sync for the same version must NOT start another job.
        again = self.jobs.dataset_storage.maybe_auto_sync("ds-auto-1")
        self.assertEqual(again, [])
        jobs_for = self.jobs.dataset_storage._storage_jobs_for("ds-auto-1")
        self.assertEqual(len(jobs_for), 1)

        # Playwright UI shows auto-synced state and actor=auto in history.
        with self._browser_page() as page:
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
            row = page.locator('tr.ds-version[data-result="ds-auto-1"]')
            row.wait_for(state="visible", timeout=10000)
            row.click()
            detail = page.locator('tr.ds-version[data-result="ds-auto-1"] + tr.ds-detail')
            detail.get_by_text("自动副本 · 已自动同步并核对").wait_for(state="visible", timeout=10000)
            hist_text = detail.locator(".ds-storage-history").inner_text()
            self.assertIn("auto 同步 @ 自动副本", hist_text)

    def test_auto_sync_skips_unverified_raw_and_superseded(self):
        # 1. Unverified center archive (missing one archive file) -> must NOT auto-sync.
        name = NAMES[0]
        arch_rel = f"frames/{name}/8x4/tonemapped.png"
        png = make_png_bytes(8, 4, (10, 20, 30))
        sha = hashlib.sha256(png).hexdigest()
        manifest_bytes = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "未校验集", "version": "20261214", "game_id": "com.example.game",
            "pairing": "real", "scenes": ["meadow"], "jobs": [CAPTURE],
            "frames": [{
                "frame": FRAMES[0], "job": CAPTURE, "scene": "meadow",
                "tiers": {"8x4": {"tonemapped": {
                    "path": f"archive:{arch_rel}", "size": [8, 4], "format": "PNG",
                    "bytes": len(png), "sha256": sha,
                }}},
            }],
            "size_bytes": len(png),
        }).encode("utf-8")
        j_unv = "c3c3c3c3c3c3"
        jdir = Path(self.jobs.dir) / j_unv
        (jdir / "out").mkdir(parents=True, exist_ok=True)
        (jdir / "out" / "dataset-manifest.json").write_bytes(manifest_bytes)
        self.jobs._write_meta(j_unv, {"id": j_unv, "bin": "fixture", "argv": [], "started": 1.0,
                                      "ended": 2.0, "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0})
        code, res = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-unverified", "title": "未校验版本",
            "job_id": j_unv, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "dataset": {"name": "未校验集", "version": "20261214", "pairing": "real"},
            "sources": [{"kind": "job_output", "name": "dataset-manifest", "job_id": j_unv,
                         "path": "dataset-manifest.json"}],
        })
        self.assertEqual(code, 201, res)
        self.assertEqual(self.jobs.dataset_storage._storage_jobs_for("ds-unverified"), [])

        # 2. Raw job_output dataset (verified on center, NOT archive) -> must NOT auto-sync.
        j_raw = "d4d4d4d4d4d4"
        raw_out = Path(self.jobs.dir) / j_raw / "out"
        (raw_out / "frames").mkdir(parents=True, exist_ok=True)
        (raw_out / "frames" / "f0001.png").write_bytes(png)
        raw_manifest = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "原始集", "version": "20261214", "game_id": "com.example.game",
            "pairing": "real", "scenes": ["meadow"], "jobs": [j_raw],
            "frames": [{
                "frame": "f0001", "job": j_raw, "scene": "meadow",
                "tiers": {"8x4": {"tonemapped": {
                    "path": f"job:{j_raw}:frames/f0001.png", "size": [8, 4], "format": "PNG",
                    "bytes": len(png), "sha256": sha,
                }}},
            }],
            "size_bytes": len(png),
        }).encode("utf-8")
        (raw_out / "dataset-manifest.json").write_bytes(raw_manifest)
        self.jobs._write_meta(j_raw, {"id": j_raw, "bin": "fixture", "argv": [], "started": 1.0,
                                      "ended": 2.0, "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0})
        code, res = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-raw-only", "title": "原始版本",
            "job_id": j_raw, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "dataset": {"name": "原始集", "version": "20261214", "pairing": "real"},
            "sources": [{"kind": "job_output", "name": "dataset-manifest", "job_id": j_raw,
                         "path": "dataset-manifest.json"}],
        })
        self.assertEqual(code, 201, res)
        self.assertEqual(self.jobs.dataset_storage._storage_jobs_for("ds-raw-only"), [])

        # 3. Superseded version -> must NOT auto-sync when maybe_auto_sync runs on it.
        #    Disable auto_sync temporarily while registering old+new, then re-enable and invoke maybe_auto_sync(old).
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        self._register_compact_dataset("ds-sup-old", version="20261210", index_jid="e5e5e5e5e5e5")
        self._register_compact_dataset("ds-sup-new", version="20261214", index_jid="f6f6f6f6f6f6", supersedes=["ds-sup-old"])
        self.jobs.dataset_storage._targets[0]["auto_sync"] = True
        self.assertEqual(self.jobs.dataset_storage.maybe_auto_sync("ds-sup-old"), [])
        self.assertEqual(self.jobs.dataset_storage._storage_jobs_for("ds-sup-old"), [])

    def test_auto_sync_failure_visible_on_page_and_no_silent_retry_plus_compact_hook(self):
        # Remove target directory so auto-sync fails immediately when triggered.
        self.auto_replica_dir.rmdir()
        self._register_compact_dataset("ds-auto-fail", version="20261214", index_jid="a7a7a7a7a7a7")

        code, st = self.cli("GET", "/results/ds-auto-fail/storage")
        self.assertEqual(code, 200, st)
        auto_t = next(t for t in st["targets"] if t["id"] == "auto-replica")
        self.assertEqual(auto_t["status"], "failed")
        self.assertEqual(auto_t["actor"], "auto")
        self.assertIn("未挂载或不可写", auto_t["error"] or "")

        # Recreate directory and call maybe_auto_sync again: MUST NOT silently retry!
        self.auto_replica_dir.mkdir(parents=True)
        self.assertEqual(self.jobs.dataset_storage.maybe_auto_sync("ds-auto-fail"), [])
        self.assertEqual(self.jobs.dataset_storage._storage_jobs_for("ds-auto-fail"), [])

        # Verify failure reason is shown directly on /dash/datasets row and expanded panel.
        with self._browser_page() as page:
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
            row = page.locator('tr.ds-version[data-result="ds-auto-fail"]')
            row.wait_for(state="visible", timeout=10000)
            row.locator(".ds-autosync-tag", has_text="自动同步失败 · 自动副本").wait_for(state="visible", timeout=10000)
            row.click()
            detail = page.locator('tr.ds-version[data-result="ds-auto-fail"] + tr.ds-detail')
            detail.get_by_text("自动副本 · 自动同步失败").wait_for(state="visible", timeout=10000)
            self.assertIn("未挂载或不可写", detail.inner_text())

        # Verify dataset_compact completion hook triggers auto-sync asynchronously without deadlocking.
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        self._register_compact_dataset("ds-from-compact", version="20261215", index_jid="b8b8b8b8b8b8")
        self.jobs.dataset_storage._targets[0]["auto_sync"] = True
        cmp_jid = "c9c9c9c9c9c9"
        cmp_out = Path(self.jobs.dir) / cmp_jid / "out"
        cmp_out.mkdir(parents=True, exist_ok=True)
        (cmp_out / "compact-report.json").write_text(
            json.dumps({"target_result_id": "ds-from-compact"}), encoding="utf-8"
        )
        self.jobs.dispatch._schedule_compact_auto_sync({
            "job_id": cmp_jid,
            "spec": {"bin": "dataset_compact", "argv": []},
        })
        deadline = time.monotonic() + 15.0
        auto_jid = None
        while time.monotonic() < deadline:
            jobs_for = self.jobs.dataset_storage._storage_jobs_for("ds-from-compact")
            if jobs_for:
                auto_jid = jobs_for[0]["job_id"]
                break
            time.sleep(0.05)
        self.assertIsNotNone(auto_jid, "compact completion hook did not trigger auto-sync")
        done = wait_for_job(self.jobs, auto_jid)
        self.assertEqual(done.get("outcome"), "succeeded", done)
        self.assertEqual(done.get("actor_id"), "auto")


if __name__ == "__main__":
    unittest.main()
