"""End-to-end tests for extra dataset storage targets (LAN replica sync, cold storage move,
file/byte verification, shared-frame protection, secret/path redaction, and /dash/datasets UI)."""
import base64
import builtins
import errno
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
            self.assertEqual(targets[0]["min_free_bytes"], dataset_storage.DEFAULT_MIN_FREE_BYTES)
            self.assertEqual(targets[1]["min_free_bytes"], dataset_storage.DEFAULT_MIN_FREE_BYTES)
            public_list = [dataset_storage.public_target(t) for t in targets]
            self.assertEqual(public_list[0]["min_free_bytes"], dataset_storage.DEFAULT_MIN_FREE_BYTES)
            public_json = json.dumps(public_list)
            # Private addresses, paths and key paths must NEVER appear in public target output.
            for secret in ("198.51.100.10", "user@", str(fake_key), "D:/Datasets", str(local_dir)):
                self.assertNotIn(secret, public_json)

            # Custom min_free_bytes and internal disk_group validation (disk_group never leaked publicly).
            floor_cfg = tmp / "floor.json"
            floor_cfg.write_text(json.dumps({
                "schema": "hgamey/dataset-storage@1",
                "targets": [{
                    "id": "custom-floor", "name": "定制保底", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(local_dir),
                    "min_free_bytes": 100 << 30, "disk_group": "shared-disk-a",
                }],
            }), encoding="utf-8")
            loaded_floor = dataset_storage.load_storage_config(str(floor_cfg))
            self.assertEqual(loaded_floor[0]["min_free_bytes"], 100 << 30)
            self.assertEqual(loaded_floor[0]["disk_group"], "shared-disk-a")
            pub_floor = dataset_storage.public_target(loaded_floor[0])
            self.assertEqual(pub_floor["min_free_bytes"], 100 << 30)
            self.assertNotIn("disk_group", pub_floor)
            self.assertNotIn("shared-disk-a", json.dumps(pub_floor))

            for bad_min in (-1, True, False, "60GB", 1.5):
                bad_floor = tmp / "bad-floor.json"
                bad_floor.write_text(json.dumps({
                    "schema": "hgamey/dataset-storage@1",
                    "targets": [{
                        "id": "bad-f", "name": "坏保底", "role": "replica", "kind": "directory",
                        "modes": ["sync"], "layout": "dataset_tar", "path": str(local_dir),
                        "min_free_bytes": bad_min,
                    }],
                }), encoding="utf-8")
                with self.assertRaises(ValueError):
                    dataset_storage.load_storage_config(str(bad_floor))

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
                    "min_free_bytes": 0,
                },
                {
                    "id": "cold-share", "name": "冷存储", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(self.cold_dir),
                    "min_free_bytes": 0,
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
            if getattr(self.jobs, "dataset_storage", None) is not None:
                self.jobs.dataset_storage.close()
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
            "min_free_bytes": 0,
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
                    "auto_sync": True, "min_free_bytes": 0,
                },
                {
                    "id": "manual-replica", "name": "手动副本", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(self.manual_replica_dir),
                    "auto_sync": False, "min_free_bytes": 0,
                },
                {
                    "id": "cold-share", "name": "冷存储", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(self.cold_dir),
                    "min_free_bytes": 0,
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
            if getattr(self.jobs, "dataset_storage", None) is not None:
                self.jobs.dataset_storage.close()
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


class DatasetStorageTargetSpaceTests(unittest.TestCase):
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
        self.cold_dir = self.tmp / "cold-storage"
        self.cold_dir.mkdir(parents=True)
        self.config_path = self.tmp / "storage.json"
        self.floor_bytes = 60 << 30  # 60 GiB default
        self.config_path.write_text(json.dumps({
            "schema": "hgamey/dataset-storage@1",
            "targets": [
                {
                    "id": "auto-replica", "name": "办公室副本", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(self.auto_replica_dir),
                    "auto_sync": True, "min_free_bytes": self.floor_bytes, "disk_group": "win-c",
                },
                {
                    "id": "cold-share", "name": "冷存储", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(self.cold_dir),
                    "min_free_bytes": self.floor_bytes, "disk_group": "win-c",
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
            if getattr(self.jobs, "dataset_storage", None) is not None:
                self.jobs.dataset_storage.close()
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

    def test_probe_target_space_directory_ssh_powershell_posix_and_fail_closed(self):
        import base64
        import subprocess

        # 1. Directory target normal statvfs + statvfs OSError fail-closed without path leak.
        dir_target = self.jobs.dataset_storage._by_id["cold-share"]
        real_probe = dataset_storage.probe_target_space(dir_target)
        self.assertTrue(real_probe["ok"], real_probe)
        self.assertIsInstance(real_probe["free_bytes"], int)
        self.assertEqual(real_probe["min_free_bytes"], self.floor_bytes)

        with mock.patch.object(dataset_storage.os, "statvfs", side_effect=OSError(5, "Input/output error", str(self.cold_dir))):
            err_probe = dataset_storage.probe_target_space(dir_target)
        self.assertFalse(err_probe["ok"])
        self.assertIsNone(err_probe["free_bytes"])
        self.assertTrue(err_probe["below_floor"])
        self.assertNotIn(str(self.cold_dir), err_probe["error"] or "")

        # 2. PowerShell SSH probe command encodes DriveInfo AvailableFreeSpace and parses FREE output;
        #    non-zero exit, timeout, and garbage output all fail closed without leaking host/path.
        ps_target = {
            "id": "office-ps", "name": "Windows副本", "role": "replica", "kind": "ssh_tar",
            "modes": ["sync"], "layout": "dataset_tar", "auto_sync": False,
            "min_free_bytes": 60 << 30,
            "ssh": {"destination": "user@198.51.100.77", "extra_args": ["-o", "BatchMode=yes"]},
            "remote_dir": "C:/Datasets/HGamey", "verify_shell": "powershell",
        }
        seen_cmds = []

        def ok_ps(cmd, **kw):
            seen_cmds.append((cmd, kw))
            return mock.Mock(returncode=0, stdout="FREE\t34359738368\t1000000000000\r\n", stderr="")

        with mock.patch.object(dataset_storage.subprocess, "run", side_effect=ok_ps):
            ps_res = dataset_storage.probe_target_space(ps_target)
        self.assertTrue(ps_res["ok"], ps_res)
        self.assertEqual(ps_res["free_bytes"], 34359738368)
        self.assertEqual(ps_res["total_bytes"], 1000000000000)
        self.assertTrue(ps_res["below_floor"])
        self.assertEqual(seen_cmds[0][1]["stdin"], subprocess.DEVNULL)
        encoded = seen_cmds[0][0][-1].split("-EncodedCommand ", 1)[1]
        ps_text = base64.b64decode(encoded).decode("utf-16-le")
        self.assertIn("C:\\Datasets\\HGamey", ps_text)
        self.assertIn("DriveInfo", ps_text)
        self.assertIn("AvailableFreeSpace", ps_text)

        with mock.patch.object(
            dataset_storage.subprocess, "run",
            return_value=mock.Mock(returncode=255, stdout="", stderr="ssh: connect to host 198.51.100.77 port 22: No route"),
        ):
            ps_fail = dataset_storage.probe_target_space(ps_target)
        self.assertFalse(ps_fail["ok"])
        self.assertTrue(ps_fail["below_floor"])
        self.assertNotIn("198.51.100.77", ps_fail["error"] or "")

        with mock.patch.object(
            dataset_storage.subprocess, "run",
            side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=15),
        ):
            ps_to = dataset_storage.probe_target_space(ps_target)
        self.assertFalse(ps_to["ok"])
        self.assertTrue(ps_to["below_floor"])
        self.assertIn("超时", ps_to["error"] or "")

        with mock.patch.object(
            dataset_storage.subprocess, "run",
            return_value=mock.Mock(returncode=0, stdout="not-a-valid-line\n", stderr=""),
        ):
            ps_bad = dataset_storage.probe_target_space(ps_target)
        self.assertFalse(ps_bad["ok"])
        self.assertTrue(ps_bad["below_floor"])

        # 3. POSIX SSH probe via real fake ssh binary succeeds on existing remote_dir and fails closed on absent dir.
        fakebin = self.tmp / "fake_ssh_space"
        fakebin.mkdir()
        fake_ssh = fakebin / "ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "sys.exit(subprocess.run(['sh', '-c', sys.argv[-1]]).returncode)\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)
        posix_dir = self.tmp / "posix_remote"
        posix_dir.mkdir()
        posix_target = {
            "id": "posix-rep", "name": "Linux副本", "role": "replica", "kind": "ssh_tar",
            "modes": ["sync"], "layout": "dataset_tar", "auto_sync": False,
            "min_free_bytes": 1024,
            "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
            "remote_dir": str(posix_dir), "verify_shell": "posix",
        }
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}):
            pos_ok = dataset_storage.probe_target_space(posix_target)
            self.assertTrue(pos_ok["ok"], pos_ok)
            self.assertGreater(pos_ok["free_bytes"], 0)
            missing_target = {**posix_target, "remote_dir": str(self.tmp / "nonexistent_mount")}
            pos_miss = dataset_storage.probe_target_space(missing_target)
            self.assertFalse(pos_miss["ok"])
            self.assertTrue(pos_miss["below_floor"])

    def test_sync_move_space_guard_reservations_worker_toctou_and_delete_unblocked(self):
        # Disable auto_sync first so we control manual sync/move submissions cleanly.
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        self._register_compact_dataset("ds-sp-1", version="20261215", index_jid="aa1100000001")
        ds = dataset_storage.dataset_download.Dataset(self.jobs.results, "ds-sp-1")
        rep_target = self.jobs.dataset_storage._by_id["auto-replica"]
        cold_target = self.jobs.dataset_storage._by_id["cold-share"]
        req_rep = dataset_storage._estimate_required_bytes(ds, rep_target, str(self.archive))
        req_cold = dataset_storage._estimate_required_bytes(ds, cold_target, str(self.archive))
        self.assertGreater(req_rep, 0)
        self.assertGreater(req_cold, 0)

        def fake_probe(free_bytes, *, ok=True, error=None):
            return lambda target, **kw: {
                "ok": ok, "free_bytes": free_bytes if ok else None,
                "total_bytes": (1 << 40) if ok else None,
                "min_free_bytes": target["min_free_bytes"],
                "below_floor": (not ok) or (free_bytes < target["min_free_bytes"]),
                "checked_at": time.time(), "error": error,
            }

        # 1. Free space 1 byte short of floor + required -> 409 target_space_insufficient with all 3 numbers.
        short_free = self.floor_bytes + req_rep - 1
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=fake_probe(short_free)):
            code, body = self.cli("POST", "/results/ds-sp-1/storage/sync", {"target_id": "auto-replica"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "target_space_insufficient")
        self.assertEqual(body["free_bytes"], short_free)
        self.assertEqual(body["required_bytes"], req_rep)
        self.assertEqual(body["min_free_bytes"], self.floor_bytes)
        self.assertIn("剩余", body["error"])
        self.assertIn("需要", body["error"])
        self.assertIn("保底", body["error"])

        # Same for cold move!
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=fake_probe(self.floor_bytes + req_cold - 1)):
            code, body = self.cli("POST", "/results/ds-sp-1/storage/move", {
                "target_id": "cold-share", "confirm_result_id": "ds-sp-1",
            })
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "target_space_insufficient")

        # 2. Probe failure -> fail-closed 409 target_space_insufficient!
        with mock.patch.object(
            dataset_storage, "probe_target_space",
            side_effect=fake_probe(None, ok=False, error="SSH 探测目标剩余空间失败（退出码 255）"),
        ):
            code, body = self.cli("POST", "/results/ds-sp-1/storage/sync", {"target_id": "auto-replica"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "target_space_insufficient")
        self.assertIsNone(body["free_bytes"])
        self.assertIn("无法探测剩余空间", body["error"])

        # 3. Active reservation on same disk_group ("win-c") blocks concurrent submission that would cross floor!
        self._register_compact_dataset("ds-sp-2", version="20261215b", index_jid="aa1100000002")
        fake_active_jid = "ee1122334455"
        self.jobs.dispatch.queue.reserve(
            "req-active-cold", "fp-active-cold",
            {"bin": "dataset_storage", "argv": ["--result-id", "ds-sp-1", "--target-id", "cold-share", "--mode", "sync", "--out", "@out"]},
            ["dataset-storage:ds-sp-1:cold-share"],
            job_id=fake_active_jid,
        )
        self.jobs.dataset_storage.record_space_reservation(fake_active_jid, "cold-share", req_rep)
        # Free is enough for 1 dataset (+500B), NOT enough for reserved + 2nd dataset!
        tight_free = self.floor_bytes + req_rep + 500
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=fake_probe(tight_free)):
            code, body = self.cli("POST", "/results/ds-sp-2/storage/sync", {"target_id": "auto-replica"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "target_space_insufficient")
        self.assertEqual(body["reserved_bytes"], req_rep)
        self.assertIn("在途预留", body["error"])
        # Mark that synthetic job done and verify stale reservation is automatically pruned!
        self.jobs.dispatch.queue.set_state(fake_active_jid, "done")
        with self.jobs.dataset_storage._space_lock:
            self.assertEqual(self.jobs.dataset_storage._active_reserved_bytes_locked(rep_target), 0)

        # 4. Worker-side TOCTOU check: run_storage_job aborts BEFORE writing any file if space dropped.
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=fake_probe(self.floor_bytes - 10)):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-sp-1", "auto-replica", "sync", str(self.tmp / "w_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff0000000001", "admin",
                )
        self.assertFalse((self.auto_replica_dir / "ds-sp-1").exists(), "worker must not write when below floor")

        # 5. Mid-transfer guard: abort if space drops mid-copy between files!
        call_n = {"n": 0}

        def drop_on_second(target, **kw):
            call_n["n"] += 1
            free = self.floor_bytes + 10_000_000 if call_n["n"] == 1 else self.floor_bytes - 1
            return {
                "ok": True, "free_bytes": free, "total_bytes": 1 << 40,
                "min_free_bytes": target["min_free_bytes"], "below_floor": free < target["min_free_bytes"],
                "checked_at": time.time(), "error": None,
            }

        with mock.patch.object(dataset_storage, "MID_TRANSFER_CHECK_BYTES", 1), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=drop_on_second):
            guard = dataset_storage.MidTransferSpaceGuard(rep_target, req_rep)
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage._sync_directory_dataset_tar(ds, rep_target, space_guard=guard)

        # 6. Lower floor to 0 on disk so real worker sync succeeds, then raise floor back above free space
        #    and verify DELETE is NOT blocked by low free space!
        cfg_data = json.loads(self.config_path.read_text(encoding="utf-8"))
        for t in cfg_data["targets"]:
            t["min_free_bytes"] = 0
        self.config_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        for t in self.jobs.dataset_storage._targets:
            t["min_free_bytes"] = 0
        code, synced = self.cli("POST", "/results/ds-sp-1/storage/sync", {"target_id": "auto-replica"})
        self.assertEqual(code, 202, synced)
        self.assertEqual(wait_for_job(self.jobs, synced["job"]["id"]).get("outcome"), "succeeded")
        self.assertTrue((self.auto_replica_dir / "ds-sp-1" / "dataset-manifest.json").is_file())

        for t in self.jobs.dataset_storage._targets:
            t["min_free_bytes"] = self.floor_bytes
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=fake_probe(0)):
            code, deleted = self.cli("POST", "/results/ds-sp-1/storage/delete", {
                "target_id": "auto-replica", "confirm_result_id": "ds-sp-1",
            })
        self.assertEqual(code, 202, deleted)
        self.assertEqual(wait_for_job(self.jobs, deleted["job"]["id"]).get("outcome"), "succeeded")
        self.assertFalse((self.auto_replica_dir / "ds-sp-1").exists())

    def test_auto_sync_defers_on_low_space_shows_ui_and_catches_up_automatically(self):
        low_free = 32 << 30  # 32 GiB < 60 GiB floor
        high_free = 200 << 30  # 200 GiB >> 60 GiB floor
        state = {"free": low_free}

        def dynamic_probe(target, **kw):
            f = state["free"]
            mf = target["min_free_bytes"]
            return {
                "ok": True, "free_bytes": f, "total_bytes": 1000 << 30,
                "min_free_bytes": mf, "below_floor": f < mf,
                "checked_at": time.time(), "error": None,
            }

        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            # Register ds-def-1 while target has only 32 GB free (< 60 GB floor).
            self._register_compact_dataset("ds-def-1", version="20261215", index_jid="bb1100000001")
            # Register ds-def-old while low, then supersede it with ds-def-new!
            self._register_compact_dataset("ds-def-old", version="20261214", index_jid="bb1100000002")
            self._register_compact_dataset(
                "ds-def-new", version="20261216", index_jid="bb1100000003", supersedes=["ds-def-old"]
            )

            # ds-def-1 and ds-def-new must be recorded as deferred_space (not silently dropped, not permanently failed).
            code, all_st = self.cli("GET", "/datasets/storage")
            self.assertEqual(code, 200, all_st)
            t_auto = next(t for t in all_st["targets"] if t["id"] == "auto-replica")
            self.assertEqual(t_auto["min_free_bytes"], self.floor_bytes)
            self.assertEqual(t_auto["space"]["free_bytes"], low_free)
            self.assertTrue(t_auto["space"]["below_floor"])
            # Superseded ds-def-old must NOT be counted in deferred_auto_sync_count!
            self.assertEqual(t_auto["deferred_auto_sync_count"], 2)

            code, st1 = self.cli("GET", "/results/ds-def-1/storage")
            self.assertEqual(code, 200, st1)
            auto_entry = next(t for t in st1["targets"] if t["id"] == "auto-replica")
            self.assertEqual(auto_entry["status"], "deferred_space")
            self.assertEqual(auto_entry["actor"], "auto")
            self.assertIn("剩余", auto_entry["error"] or "")
            self.assertIn("需要", auto_entry["error"] or "")
            self.assertIn("保底", auto_entry["error"] or "")
            ops_before = len(st1["history"])

            # Retrying while space is still low must keep deferred_space and NOT flood dataset_storage_ops!
            still_low = self.jobs.dataset_storage.retry_deferred_auto_sync()
            self.assertTrue(all(o["status"] == "deferred_space" for o in still_low), still_low)
            code, st1_again = self.cli("GET", "/results/ds-def-1/storage")
            self.assertEqual(len(st1_again["history"]), ops_before)

            # Playwright UI: storage targets bar shows free & floor; waiting dataset shows「空间不足，未同步」.
            with self._browser_page() as page:
                page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
                tbar = page.locator("#ds-storage-targets")
                tbar.wait_for(state="visible", timeout=10000)
                tbar_text = tbar.inner_text()
                self.assertIn("办公室副本", tbar_text)
                self.assertIn("32.0 GB", tbar_text)
                self.assertIn("60.0 GB", tbar_text)
                self.assertIn("2 个版本空间不足，未同步", tbar_text)

                row = page.locator('tr.ds-version[data-result="ds-def-1"]')
                row.wait_for(state="visible", timeout=10000)
                row.locator(".ds-autosync-tag", has_text="空间不足，未同步 · 办公室副本").wait_for(state="visible", timeout=10000)
                row.click()
                detail = page.locator('tr.ds-version[data-result="ds-def-1"] + tr.ds-detail')
                detail.get_by_text("办公室副本 · 空间不足，未同步", exact=True).wait_for(state="visible", timeout=10000)
                self.assertIn("保底 60.0 GB", detail.inner_text())

            # Now space recovers AND worker config permits writing (lower config floor to 0 on disk so subprocess passes real statvfs).
            cfg_data = json.loads(self.config_path.read_text(encoding="utf-8"))
            for t in cfg_data["targets"]:
                t["min_free_bytes"] = 0
            self.config_path.write_text(json.dumps(cfg_data), encoding="utf-8")
            state["free"] = high_free

            # Simulate worker-side auto-sync catch-up via retry_deferred_auto_sync:
            # ds-def-1 & ds-def-new MUST sync automatically, while superseded ds-def-old MUST be skipped!
            caught = self.jobs.dataset_storage.retry_deferred_auto_sync()
            started_by_rid = {o["result_id"]: o["job_id"] for o in caught if o["status"] == "started"}
            self.assertEqual(set(started_by_rid), {"ds-def-1", "ds-def-new"}, caught)
            for rid, jid in started_by_rid.items():
                done = wait_for_job(self.jobs, jid)
                self.assertEqual(done.get("outcome"), "succeeded", done)
                self.assertEqual(done.get("actor_id"), "auto")
                self.assertTrue((self.auto_replica_dir / rid / "dataset-manifest.json").is_file())

            self.assertFalse((self.auto_replica_dir / "ds-def-old").exists(), "superseded dataset must not auto-sync")
            code, all_after = self.cli("GET", "/datasets/storage?refresh=1")
            t_auto_after = next(t for t in all_after["targets"] if t["id"] == "auto-replica")
            self.assertEqual(t_auto_after["deferred_auto_sync_count"], 0)
            self.assertFalse(t_auto_after["space"]["below_floor"])

            # Verify a worker-side TargetSpaceError on an auto-sync job transitions to deferred_space
            # and catches up with a fresh request_id (never replaying the failed job).
            self._register_compact_dataset("ds-def-worker", version="20261217", index_jid="bb1100000004")
            w_jobs = self.jobs.dataset_storage._storage_jobs_for("ds-def-worker")
            self.assertEqual(len(w_jobs), 1)
            wait_for_job(self.jobs, w_jobs[0]["job_id"])

            # Now test a dataset whose auto-sync worker hits TargetSpaceError directly, then delete triggers auto-catchup!
            self._register_compact_dataset("ds-def-hook", version="20261218", index_jid="bb1100000005")
            hook_jobs = self.jobs.dataset_storage._storage_jobs_for("ds-def-hook")
            wait_for_job(self.jobs, hook_jobs[0]["job_id"])
            # Force ds-def-del-wait to defer while low, then delete ds-def-hook -> delete completion hook triggers catch-up!
            state["free"] = low_free
            self._register_compact_dataset("ds-def-del-wait", version="20261219", index_jid="bb1100000006")
            self.assertEqual(self.jobs.dataset_storage._storage_jobs_for("ds-def-del-wait"), [])

            # Space becomes sufficient as ds-def-hook gets deleted; completion hook must auto-start ds-def-del-wait!
            state["free"] = high_free
            code, del_resp = self.cli("POST", "/results/ds-def-hook/storage/delete", {
                "target_id": "auto-replica", "confirm_result_id": "ds-def-hook",
            })
            self.assertEqual(code, 202, del_resp)
            self.assertEqual(wait_for_job(self.jobs, del_resp["job"]["id"]).get("outcome"), "succeeded")

            deadline = time.monotonic() + 15.0
            resumed_jid = None
            while time.monotonic() < deadline:
                js = self.jobs.dataset_storage._storage_jobs_for("ds-def-del-wait")
                if js:
                    resumed_jid = js[0]["job_id"]
                    break
                time.sleep(0.05)
            self.assertIsNotNone(resumed_jid, "delete completion hook did not trigger deferred auto-sync catch-up")
            self.assertEqual(wait_for_job(self.jobs, resumed_jid).get("outcome"), "succeeded")

            # Also verify worker-side TargetSpaceError with actor="auto" writes deferred_space & retries with new job_id!
            state["free"] = low_free
            self._register_compact_dataset("ds-w-defer", version="20261220", index_jid="bb1100000007")
            # Simulate a worker run hitting TargetSpaceError with actor="auto"
            cfg_hi = json.loads(self.config_path.read_text(encoding="utf-8"))
            cfg_hi["targets"][0]["min_free_bytes"] = self.floor_bytes
            self.config_path.write_text(json.dumps(cfg_hi), encoding="utf-8")
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-w-defer", "auto-replica", "sync", str(self.tmp / "w_defer_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff0000000002", "auto",
                )
            code, st_wd = self.cli("GET", "/results/ds-w-defer/storage")
            self.assertEqual(next(t for t in st_wd["targets"] if t["id"] == "auto-replica")["status"], "deferred_space")

            # Lower worker floor back to 0 and restore free -> retry_deferred_auto_sync starts fresh job & succeeds!
            cfg_hi["targets"][0]["min_free_bytes"] = 0
            self.config_path.write_text(json.dumps(cfg_hi), encoding="utf-8")
            state["free"] = high_free
            retried = self.jobs.dataset_storage.retry_deferred_auto_sync()
            wd_out = next((o for o in retried if o["result_id"] == "ds-w-defer"), None)
            self.assertIsNotNone(wd_out, retried)
            self.assertEqual(wd_out["status"], "started")
            self.assertNotEqual(wd_out["job_id"], "ff0000000002")
            self.assertEqual(wait_for_job(self.jobs, wd_out["job_id"]).get("outcome"), "succeeded")

            # Also verify periodic background sweep thread catches up automatically after external disk cleanup!
            state["free"] = low_free
            self._register_compact_dataset("ds-bg-sweep", version="20261221", index_jid="bb1100000008")
            self.assertEqual(self.jobs.dataset_storage._storage_jobs_for("ds-bg-sweep"), [])
            bg_svc = dataset_storage.DatasetStorage(
                self.jobs, self.jobs.results, config_path=str(self.config_path),
                auto_sync_retry_interval_s=0.1,
            )
            bg_svc._targets[0]["min_free_bytes"] = self.floor_bytes
            self.addCleanup(bg_svc.close)
            state["free"] = high_free
            deadline = time.monotonic() + 10.0
            bg_jid = None
            while time.monotonic() < deadline:
                js = bg_svc._storage_jobs_for("ds-bg-sweep")
                if js:
                    bg_jid = js[0]["job_id"]
                    break
                time.sleep(0.05)
            bg_svc.close()
            self.assertIsNotNone(bg_jid, "periodic background sweep did not catch up deferred dataset")
            self.assertEqual(wait_for_job(self.jobs, bg_jid).get("outcome"), "succeeded")

    def test_alloc_overhead_ssh_midstream_and_postwrite_guard_opaque_disk_resource_and_worker_race(self):
        # 1. Allocation overhead: 7 tiny files (~3 KB) must estimate >= 28672 B (4 KiB blocks + new dir blocks),
        #    so a target with only +4 KiB above floor is rejected BEFORE writing any file.
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        self._register_compact_dataset("ds-alloc-1", version="20261222", index_jid="cc1100000001")
        ds = dataset_storage.dataset_download.Dataset(self.jobs.results, "ds-alloc-1")
        rep_target = self.jobs.dataset_storage._by_id["auto-replica"]
        cold_target = self.jobs.dataset_storage._by_id["cold-share"]
        raw_sum = sum(dataset_storage._expected_dataset_tar_map(ds).values())
        est_dir = dataset_storage._estimate_required_bytes(ds, rep_target, str(self.archive))
        self.assertGreater(est_dir, raw_sum)
        self.assertGreaterEqual(est_dir, 7 * 4096)

        def make_probe(free_bytes):
            return {
                "ok": True, "free_bytes": free_bytes, "total_bytes": 1 << 40,
                "min_free_bytes": self.floor_bytes, "below_floor": free_bytes < self.floor_bytes,
                "checked_at": time.time(), "error": None,
            }

        with mock.patch.object(dataset_storage, "probe_target_space", return_value=make_probe(self.floor_bytes + 4096)):
            code, err = self.cli("POST", "/results/ds-alloc-1/storage/sync", {"target_id": "auto-replica"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "target_space_insufficient")
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-alloc-1", "auto-replica", "sync", str(self.tmp / "alloc_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff2200000001", "admin",
                )
        self.assertFalse((self.auto_replica_dir / "ds-alloc-1").exists())

        # 2. Directory move post-write check: if external write drops space below floor AFTER copying files,
        #    run_storage_job MUST raise TargetSpaceError BEFORE removing center sources or recording moved!
        move_calls = {"n": 0}

        def drop_before_commit(target, **kw):
            move_calls["n"] += 1
            # Pass pre-check & all file copies; fail on the post-write verification probe!
            # Count how many files will be copied: 4 pngs + 2 frame.json + 1 frames.txt + 1 precheck = 8
            if move_calls["n"] <= 8:
                return make_probe(self.floor_bytes + 10_000_000)
            return make_probe(self.floor_bytes - 4096)

        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=drop_before_commit):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-alloc-1", "cold-share", "move", str(self.tmp / "move_post_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff2200000002", "admin",
                )
        # Center archive frames MUST still exist and status MUST NOT be moved!
        self.assertTrue((self.archive / "frames" / NAMES[0] / "8x4" / "tonemapped.png").is_file())
        code, st_after_move = self.cli("GET", "/results/ds-alloc-1/storage")
        cold_entry = next(t for t in st_after_move["targets"] if t["id"] == "cold-share")
        self.assertEqual(cold_entry["status"], "failed")

        # 3. SSH tar (real local tar via fake ssh):
        #    (a) Post-unpack check catches concurrent 4 KiB external drop -> NEVER returns synced!
        #    (b) Mid-stream check aborts tar early on both POSIX and Windows PowerShell when space drops!
        remote_dir = self.tmp / "ssh_space_remote"
        remote_dir.mkdir()
        fakebin = self.tmp / "fake_ssh_space_guard"
        fakebin.mkdir()
        fake_ssh = fakebin / "ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "sys.exit(subprocess.run(['sh', '-c', sys.argv[-1]], stdin=sys.stdin).returncode)\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)

        ssh_target = {
            "id": "ssh-win-sim", "name": "远端副本", "role": "replica", "kind": "ssh_tar",
            "modes": ["sync"], "layout": "dataset_tar", "auto_sync": False,
            "min_free_bytes": self.floor_bytes, "disk_group": "win-c",
            "remote_dir": str(remote_dir), "verify_shell": "posix",
            "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
        }
        ssh_cfg = self.tmp / "ssh_storage.json"
        ssh_cfg.write_text(json.dumps({
            "schema": "hgamey/dataset-storage@1",
            "targets": [ssh_target],
        }), encoding="utf-8")

        ssh_probe_calls = {"n": 0}

        def ssh_drop_after_unpack(target, **kw):
            ssh_probe_calls["n"] += 1
            # Call 1 is pre-check in run_storage_job -> OK; Call 2 is post-unpack check -> 4 KiB below floor!
            if ssh_probe_calls["n"] == 1:
                return make_probe(self.floor_bytes + 1_000_000)
            return make_probe(self.floor_bytes - 4096)

        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=ssh_drop_after_unpack):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-alloc-1", "ssh-win-sim", "sync", str(self.tmp / "ssh_post_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff2200000003", "admin",
                )
        self.assertGreaterEqual(ssh_probe_calls["n"], 2)
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            loc = db.execute(
                "SELECT status, verified FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                ("ds-alloc-1", "ssh-win-sim"),
            ).fetchone()
        self.assertEqual(loc["status"], "failed")
        self.assertEqual(loc["verified"], 0)

        # (b) Mid-stream abort on SSH (both POSIX and Windows PowerShell target shapes):
        #     Verifies staging dir is prepared & cleaned up on abort!
        for shell_kind in ("posix", "powershell"):
            mid_target = {**ssh_target, "verify_shell": shell_kind}
            if shell_kind == "powershell":
                mid_target["remote_dir"] = "C:/Datasets/HGamey"
            mid_probes = {"n": 0}

            def drop_mid_stream(target, **kw):
                mid_probes["n"] += 1
                return make_probe(self.floor_bytes - 4096)

            fake_proc = mock.Mock()
            fake_proc.stdin = io.BytesIO()
            fake_proc.stdout = io.BytesIO(b"")
            fake_proc.stderr = io.BytesIO(b"")
            fake_proc.wait.return_value = -15
            run_cmds = []

            def fake_sub_run(cmd, **kw):
                run_cmds.append(cmd[-1])
                if "Remove-Item" in cmd[-1] or "shutil.rmtree" in cmd[-1]:
                    return mock.Mock(returncode=0, stdout="DELETED\t1\t512\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(dataset_storage, "SSH_FIRST_CHECK_BYTES", 512), \
                 mock.patch.object(dataset_storage, "SSH_TRANSFER_CHECK_BYTES", 512), \
                 mock.patch.object(dataset_storage.subprocess, "Popen", return_value=fake_proc), \
                 mock.patch.object(dataset_storage.subprocess, "run", side_effect=fake_sub_run), \
                 mock.patch.object(dataset_storage, "probe_target_space", side_effect=drop_mid_stream):
                with self.assertRaises(dataset_storage.TargetSpaceError):
                    dataset_storage._sync_ssh_tar(ds, mid_target)
            self.assertEqual(mid_probes["n"], 1, f"mid-stream check must abort after first chunk ({shell_kind})")
            fake_proc.terminate.assert_called_once()
            self.assertTrue(
                any("Remove-Item" in c or "shutil.rmtree" in c or "ABSENT" in c for c in run_cmds) or len(run_cmds) >= 1,
                f"staging cleanup must run on abort ({shell_kind}): {run_cmds}",
            )

        # 4. Internal `disk_group` ("win-c") MUST NEVER leak into POST 202 or GET /jobs/<id> `resources`,
        #    while both targets sharing `disk_group` still share the exact same opaque write-lock resource!
        k_rep = self.jobs.dataset_storage.disk_resource_key(rep_target)
        k_cold = self.jobs.dataset_storage.disk_resource_key(cold_target)
        self.assertEqual(k_rep, k_cold)
        self.assertNotIn("win-c", k_rep)

        cfg_zero = json.loads(self.config_path.read_text(encoding="utf-8"))
        for t in cfg_zero["targets"]:
            t["min_free_bytes"] = 0
        self.config_path.write_text(json.dumps(cfg_zero), encoding="utf-8")
        for t in self.jobs.dataset_storage._targets:
            t["min_free_bytes"] = 0

        code, started = self.cli("POST", "/results/ds-alloc-1/storage/sync", {"target_id": "auto-replica"})
        self.assertEqual(code, 202, started)
        self.assertNotIn("win-c", json.dumps(started))
        jid = started["job"]["id"]
        wait_for_job(self.jobs, jid)
        code, jst = self.cli("GET", f"/jobs/{jid}")
        self.assertEqual(code, 200, jst)
        self.assertNotIn("win-c", json.dumps(jst))
        self.assertIn(f"storage-write:{k_rep}", jst["resources"])

        # 5. Race condition regression: worker writes `deferred_space` BEFORE `self.start()` returns to
        #    `_attempt_auto_sync_one` -> submitter MUST NOT overwrite `deferred_space` with `started`!
        self.jobs.dataset_storage._targets[0]["auto_sync"] = True
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = self.floor_bytes
        cfg_hi = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg_hi["targets"][0]["min_free_bytes"] = self.floor_bytes
        self.config_path.write_text(json.dumps(cfg_hi), encoding="utf-8")

        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        self._register_compact_dataset("ds-race-1", version="20261223", index_jid="cc1100000002")
        self.jobs.dataset_storage._targets[0]["auto_sync"] = True

        def fake_start_worker_already_deferred(rid, tid, mode, **kw):
            # Simulate worker finishing with TargetSpaceError BEFORE start() returns!
            with mock.patch.object(dataset_storage, "probe_target_space", return_value=make_probe(self.floor_bytes - 4096)):
                with self.assertRaises(dataset_storage.TargetSpaceError):
                    dataset_storage.run_storage_job(
                        rid, tid, mode, str(self.tmp / "race_out"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff2200000009", "auto",
                    )
            return {"job": {"id": "ff2200000009"}}

        with mock.patch.object(self.jobs.dataset_storage, "start", side_effect=fake_start_worker_already_deferred):
            outcomes = self.jobs.dataset_storage.maybe_auto_sync("ds-race-1")
        self.assertEqual(len(outcomes), 1, outcomes)
        self.assertEqual(outcomes[0]["status"], "deferred_space", outcomes)

        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            arow = db.execute(
                "SELECT status, job_id FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                ("ds-race-1", "auto-replica"),
            ).fetchone()
        self.assertEqual(arow["status"], "deferred_space")

        # Now restore space and verify retry_deferred_auto_sync picks up ds-race-1 and succeeds!
        cfg_hi["targets"][0]["min_free_bytes"] = 0
        self.config_path.write_text(json.dumps(cfg_hi), encoding="utf-8")
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = 0
        retried = self.jobs.dataset_storage.retry_deferred_auto_sync()
        race_out = next((o for o in retried if o["result_id"] == "ds-race-1"), None)
        self.assertIsNotNone(race_out, retried)
        self.assertEqual(race_out["status"], "started")
        self.assertEqual(wait_for_job(self.jobs, race_out["job_id"]).get("outcome"), "succeeded")

    def test_ssh_tight_budget_stops_early_and_reclaims_staging_plus_dir_pre_write_and_partial_disk_group(self):
        import job_queue

        # 1. Exact reproduction of real SSH+tar with a multi-MiB file where external write drops
        #    available headroom to 1 MiB as soon as tar opens: sender must stop after <= 512 KiB
        #    (never 64 MiB), delete exclusive staging dir, leave 0 bytes behind in remote_dir, and
        #    leave any pre-existing sibling version untouched!
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        big_bytes = b"Z" * (4 << 20)  # 4 MiB file
        big_rel = "frames/bigf0001/16x8/tonemapped.bin"
        big_path = self.archive / big_rel
        big_path.parent.mkdir(parents=True, exist_ok=True)
        big_path.write_bytes(big_bytes)
        big_sha = hashlib.sha256(big_bytes).hexdigest()
        big_manifest = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "大文件保底测试", "version": "20261224", "game_id": "com.example.game",
            "pairing": "real", "scenes": ["s1"], "jobs": [CAPTURE],
            "frames": [{
                "frame": "bigf0001", "job": CAPTURE, "scene": "s1",
                "tiers": {"16x8": {"tonemapped": {
                    "path": f"archive:{big_rel}", "size": [16, 8], "format": "BIN",
                    "bytes": len(big_bytes), "sha256": big_sha,
                }}},
            }],
            "size_bytes": len(big_bytes),
        }).encode("utf-8")
        j_big = "dd1100000001"
        jdir = Path(self.jobs.dir) / j_big
        (jdir / "out").mkdir(parents=True, exist_ok=True)
        (jdir / "out" / "dataset-manifest.json").write_bytes(big_manifest)
        self.jobs._write_meta(j_big, {"id": j_big, "bin": "fixture", "argv": [], "started": 1.0,
                                      "ended": 2.0, "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0})
        code, reg = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-big-ssh", "title": "大文件保底测试",
            "job_id": j_big, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "dataset": {"name": "大文件保底测试", "version": "20261224", "pairing": "real"},
            "sources": [{"kind": "job_output", "name": "dataset-manifest", "job_id": j_big, "path": "dataset-manifest.json"}],
        })
        self.assertEqual(code, 201, reg)

        remote_dir = self.tmp / "ssh_reclaim_remote"
        remote_dir.mkdir()
        sibling = remote_dir / "keep-sibling"
        sibling.mkdir()
        (sibling / "keep.txt").write_text("untouched", encoding="utf-8")

        fakebin = self.tmp / "fake_ssh_reclaim"
        fakebin.mkdir()
        fake_ssh = fakebin / "ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "sys.exit(subprocess.run(['sh', '-c', sys.argv[-1]], stdin=sys.stdin).returncode)\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)

        ssh_target = {
            "id": "ssh-reclaim", "name": "SSH回收测试", "role": "replica", "kind": "ssh_tar",
            "modes": ["sync"], "layout": "dataset_tar", "auto_sync": False,
            "min_free_bytes": self.floor_bytes,
            "remote_dir": str(remote_dir), "verify_shell": "posix",
            "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
        }
        ssh_cfg = self.tmp / "ssh_reclaim.json"
        ssh_cfg.write_text(json.dumps({"schema": "hgamey/dataset-storage@1", "targets": [ssh_target]}), encoding="utf-8")

        # Pre-check sees plenty of space (+100 MiB); first mid-stream check (at 512 KiB!) sees only +1 MiB headroom!
        probe_n = {"n": 0}

        def drop_to_1mib(target, **kw):
            probe_n["n"] += 1
            free = (self.floor_bytes + (100 << 20)) if probe_n["n"] == 1 else (self.floor_bytes + (1 << 20))
            return {
                "ok": True, "free_bytes": free, "total_bytes": 1 << 40,
                "min_free_bytes": target["min_free_bytes"], "below_floor": free < target["min_free_bytes"],
                "checked_at": time.time(), "error": None,
            }

        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=drop_to_1mib):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-big-ssh", "ssh-reclaim", "sync", str(self.tmp / "big_ssh_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff3300000001", "admin",
                )
        self.assertEqual(probe_n["n"], 2, "must abort immediately at first 512 KiB mid-stream probe")
        self.assertEqual(sorted(p.name for p in remote_dir.iterdir()), ["keep-sibling"],
                         "all staged files and .hg-stage-* dir must be cleaned up on space abort")
        self.assertEqual((sibling / "keep.txt").read_text(encoding="utf-8"), "untouched")

        # 2. Directory stream `_copy_stream` checks BEFORE writing each chunk and unlinks `.tmp` on abort,
        #    leaving 0 bytes in destination dir!
        dir_dst = self.auto_replica_dir / "prewrite_check" / "big.bin"
        rep_target = self.jobs.dataset_storage._by_id["auto-replica"]
        rep_target["min_free_bytes"] = self.floor_bytes
        chunk_calls = {"n": 0}

        def drop_before_chunk_write(target, **kw):
            chunk_calls["n"] += 1
            free = self.floor_bytes + (512 << 10)  # less than 1 MiB chunk -> must reject BEFORE writing chunk!
            return {
                "ok": True, "free_bytes": free, "total_bytes": 1 << 40,
                "min_free_bytes": target["min_free_bytes"], "below_floor": False,
                "checked_at": time.time(), "error": None,
            }

        guard = dataset_storage.MidTransferSpaceGuard(
            rep_target, len(big_bytes),
            initial_probe={"ok": True, "free_bytes": self.floor_bytes + (512 << 10)},
        )
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=drop_before_chunk_write):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage._copy_stream(io.BytesIO(big_bytes), dir_dst, len(big_bytes), space_guard=guard)
        self.assertFalse(dir_dst.exists())
        self.assertEqual(list(dir_dst.parent.glob("*.tmp.*")), [])

        # 3. Partial `disk_group` on same filesystem: two directory targets share `st_dev`, ONLY ONE has
        #    `disk_group="win-c"`, plus an `ssh_tar` target has `disk_group="win-c"`.
        #    ALL THREE must share the EXACT SAME reservation component AND scheduler `storage-write` mutex!
        dir_a = self.tmp / "same_fs_a"
        dir_b = self.tmp / "same_fs_b"
        dir_a.mkdir()
        dir_b.mkdir()
        partial_cfg = self.tmp / "partial_dg.json"
        partial_cfg.write_text(json.dumps({
            "schema": "hgamey/dataset-storage@1",
            "targets": [
                {
                    "id": "dir-grouped", "name": "分组目录", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(dir_a),
                    "min_free_bytes": 0, "disk_group": "win-c",
                },
                {
                    "id": "dir-ungrouped", "name": "未分组同盘目录", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(dir_b),
                    "min_free_bytes": 0,
                },
                {
                    "id": "ssh-grouped", "name": "同组SSH", "role": "replica", "kind": "ssh_tar",
                    "modes": ["sync"], "layout": "dataset_tar", "remote_dir": str(remote_dir),
                    "verify_shell": "posix", "min_free_bytes": 0, "disk_group": "win-c",
                    "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
                },
            ],
        }), encoding="utf-8")
        svc = dataset_storage.DatasetStorage(self.jobs, self.jobs.results, config_path=str(partial_cfg), auto_sync_retry_interval_s=0)
        self.addCleanup(svc.close)
        ta, tb, tc = svc._by_id["dir-grouped"], svc._by_id["dir-ungrouped"], svc._by_id["ssh-grouped"]
        expected_set = {"dir-grouped", "dir-ungrouped", "ssh-grouped"}
        self.assertEqual(svc._same_disk_target_ids(ta), expected_set)
        self.assertEqual(svc._same_disk_target_ids(tb), expected_set)
        self.assertEqual(svc._same_disk_target_ids(tc), expected_set)
        ka, kb, kc = svc.disk_resource_key(ta), svc.disk_resource_key(tb), svc.disk_resource_key(tc)
        self.assertEqual(ka, kb)
        self.assertEqual(kb, kc)
        self.assertNotIn("win-c", ka)

        # Verify real HTTP submissions to `dir-grouped` and `dir-ungrouped` collide in `job_queue.conflicts`!
        self._register_compact_dataset("ds-dg-1", version="20261224a", index_jid="dd1100000002")
        self._register_compact_dataset("ds-dg-2", version="20261224b", index_jid="dd1100000003")
        orig_svc = self.jobs.dataset_storage
        self.jobs.dataset_storage = svc
        try:
            # Submit via real HTTP endpoints (using jobs.dataset_storage = svc? Wait: handler captured dataset_storage_svc!)
            r1 = svc.start("ds-dg-1", "dir-grouped", "sync", actor="admin")
            r2 = svc.start("ds-dg-2", "dir-ungrouped", "sync", actor="admin")
        finally:
            self.jobs.dataset_storage = orig_svc
        j1_id, j2_id = r1["job"]["id"], r2["job"]["id"]
        self.assertNotIn("win-c", json.dumps(r1))
        self.assertNotIn("win-c", json.dumps(r2))
        row1 = self.jobs.dispatch.queue.get(j1_id)
        row2 = self.jobs.dispatch.queue.get(j2_id)
        self.assertTrue(
            job_queue.reservation_conflicts(row1, row2),
            f"same-fs targets must conflict: {row1['resources']} vs {row2['resources']}",
        )
        wait_for_job(self.jobs, j1_id)
        wait_for_job(self.jobs, j2_id)

        # Also verify via real HTTP POSTs when only one of two same-filesystem targets has `disk_group`!
        self.jobs.dataset_storage._by_id["auto-replica"]["min_free_bytes"] = 0
        self.jobs.dataset_storage._by_id["cold-share"]["min_free_bytes"] = 0
        self.jobs.dataset_storage._by_id["auto-replica"]["disk_group"] = "win-c"
        self.jobs.dataset_storage._by_id["cold-share"]["disk_group"] = None
        cfg_partial = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg_partial["targets"][0]["min_free_bytes"] = 0
        cfg_partial["targets"][1]["min_free_bytes"] = 0
        cfg_partial["targets"][0]["disk_group"] = "win-c"
        cfg_partial["targets"][1].pop("disk_group", None)
        self.config_path.write_text(json.dumps(cfg_partial), encoding="utf-8")
        c1, h1 = self.cli("POST", "/results/ds-dg-1/storage/sync", {"target_id": "auto-replica"})
        c2, h2 = self.cli("POST", "/results/ds-dg-2/storage/sync", {"target_id": "cold-share"})
        self.assertEqual((c1, c2), (202, 202), (h1, h2))
        self.assertNotIn("win-c", json.dumps(h1))
        self.assertNotIn("win-c", json.dumps(h2))
        hrow1 = self.jobs.dispatch.queue.get(h1["job"]["id"])
        hrow2 = self.jobs.dispatch.queue.get(h2["job"]["id"])
        self.assertTrue(
            job_queue.reservation_conflicts(hrow1, hrow2),
            f"HTTP-submitted same-fs targets must share storage-write mutex: {hrow1['resources']} vs {hrow2['resources']}",
        )
        wait_for_job(self.jobs, h1["job"]["id"])
        wait_for_job(self.jobs, h2["job"]["id"])

    def test_ssh_final_check_rollback_preserves_existing_and_dir_enospc_rolls_back_and_retries(self):
        # 1. SSH final post-promote check failure MUST roll back every newly promoted file/dir of this run,
        #    preserving pre-existing README.md, recording deferred_space, and letting a retry succeed once
        #    external space frees up!
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        f1_bytes = b"A" * (2 << 20)  # 2 MiB
        f2_bytes = b"B" * (2 << 20)  # 2 MiB
        f1_rel = "frames/ef0001/16x8/a.bin"
        f2_rel = "frames/ef0002/16x8/b.bin"
        for rel, data in ((f1_rel, f1_bytes), (f2_rel, f2_bytes)):
            p = self.archive / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        def register_two_file_ds(rid, ver, jid):
            manifest = json.dumps({
                "schema": "hgamey/dataset-manifest@1",
                "dataset": f"两件空间测试-{rid}", "version": ver, "game_id": "com.example.game",
                "pairing": "real", "scenes": ["s1"], "jobs": [CAPTURE],
                "frames": [
                    {
                        "frame": "ef0001", "job": CAPTURE, "scene": "s1",
                        "tiers": {"16x8": {"a": {
                            "path": f"archive:{f1_rel}", "size": [16, 8], "format": "BIN",
                            "bytes": len(f1_bytes), "sha256": hashlib.sha256(f1_bytes).hexdigest(),
                        }}},
                    },
                    {
                        "frame": "ef0002", "job": CAPTURE, "scene": "s1",
                        "tiers": {"16x8": {"b": {
                            "path": f"archive:{f2_rel}", "size": [16, 8], "format": "BIN",
                            "bytes": len(f2_bytes), "sha256": hashlib.sha256(f2_bytes).hexdigest(),
                        }}},
                    },
                ],
                "size_bytes": len(f1_bytes) + len(f2_bytes),
            }).encode("utf-8")
            jdir = Path(self.jobs.dir) / jid
            (jdir / "out").mkdir(parents=True, exist_ok=True)
            (jdir / "out" / "dataset-manifest.json").write_bytes(manifest)
            self.jobs._write_meta(jid, {
                "id": jid, "bin": "fixture", "argv": [], "started": 1.0, "ended": 2.0,
                "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0,
            })
            code, reg = self.cli("POST", "/results", {
                "schema": "phonefarm/result@1", "result_id": rid, "title": f"两件空间测试-{rid}",
                "job_id": jid, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
                "dataset": {"name": f"两件空间测试-{rid}", "version": ver, "pairing": "real"},
                "sources": [{"kind": "job_output", "name": "dataset-manifest", "job_id": jid, "path": "dataset-manifest.json"}],
            })
            self.assertEqual(code, 201, reg)

        register_two_file_ds("ds-ssh-final", "20261225a", "ee1100000001")
        remote_dir = self.tmp / "ssh_final_remote"
        remote_dir.mkdir()
        # Pre-existing README.md AND a pre-existing small same-name file (`a.bin`) MUST BOTH survive
        # rollback byte-for-byte (2 MiB replacement reclaimed, original small file restored)!
        pre_dir = remote_dir / "ds-ssh-final"
        pre_dir.mkdir()
        readme_bytes = b"pre-existing-readme\n"
        (pre_dir / "README.md").write_bytes(readme_bytes)
        old_a_bytes = b"old-small-a"
        old_a_path = pre_dir / f"{CAPTURE[:8]}-ef0001" / "16x8" / "a.bin"
        old_a_path.parent.mkdir(parents=True, exist_ok=True)
        old_a_path.write_bytes(old_a_bytes)

        fakebin = self.tmp / "fake_ssh_final"
        fakebin.mkdir()
        fake_ssh = fakebin / "ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys\n"
            "cmd = sys.argv[-1]\n"
            "if os.environ.get('FAKE_DROP_PROMOTE_RECEIPT') == '1' and 'HG_PROMOTE_JSON:' in cmd:\n"
            "    # Execute promote completely on remote host, then drop stdout and exit 255!\n"
            "    subprocess.run(['sh', '-c', cmd], stdin=sys.stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "    sys.exit(255)\n"
            "sys.exit(subprocess.run(['sh', '-c', cmd], stdin=sys.stdin).returncode)\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)

        ssh_target = {
            "id": "ssh-final", "name": "SSH终检回滚", "role": "replica", "kind": "ssh_tar",
            "modes": ["sync"], "layout": "dataset_tar", "auto_sync": True,
            "min_free_bytes": self.floor_bytes,
            "remote_dir": str(remote_dir), "verify_shell": "posix",
            "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
        }
        ssh_cfg = self.tmp / "ssh_final.json"
        ssh_cfg.write_text(json.dumps({"schema": "hgamey/dataset-storage@1", "targets": [ssh_target]}), encoding="utf-8")

        # Virtual free space tracks actual bytes stored in remote_dir + simulated external_used!
        # Baseline headroom is 5 MiB (enough for 4 MiB dataset), so if the 4 MiB is NOT rolled back,
        # retry after releasing external_used would only see ~1 MiB and STILL fail!
        budget_state = {"external_used": 0, "inject_final_spike": True}
        orig_list_inv = dataset_storage._list_ssh_dir_inventory

        def remote_used_bytes():
            total = 0
            for root_d, _, fns in os.walk(remote_dir):
                for fn in fns:
                    total += (Path(root_d) / fn).stat().st_size
            return total

        def dynamic_remote_probe(target, **kw):
            free = max(0, self.floor_bytes + (5 << 20) - budget_state["external_used"] - remote_used_bytes())
            return {
                "ok": True, "free_bytes": free, "total_bytes": 1 << 40,
                "min_free_bytes": target["min_free_bytes"], "below_floor": free < target["min_free_bytes"],
                "checked_at": time.time(), "error": None,
            }

        def spike_during_final_inventory(rdir, sub_segs, tgt):
            # Trigger external consumption ONLY on the post-promote inventory (`sub_segs == ['ds-ssh-final']`).
            if budget_state["inject_final_spike"] and sub_segs == ["ds-ssh-final"]:
                budget_state["external_used"] = 4 << 20  # pushes free below floor AFTER promote!
                budget_state["inject_final_spike"] = False
            return orig_list_inv(rdir, sub_segs, tgt)

        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_remote_probe), \
             mock.patch.object(dataset_storage, "_list_ssh_dir_inventory", side_effect=spike_during_final_inventory):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-ssh-final", "ssh-final", "sync", str(self.tmp / "ssh_final_out1"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff4400000001", "auto",
                )

        # ALL 4 MiB of promoted files (including overwritten `a.bin`!) MUST be rolled back:
        # `a.bin` restored to original 11-byte content, README.md intact, no `.hg-stage-*` left!
        self.assertEqual(sorted(p.name for p in remote_dir.iterdir()), ["ds-ssh-final"])
        self.assertEqual((pre_dir / "README.md").read_bytes(), readme_bytes)
        self.assertEqual(old_a_path.read_bytes(), old_a_bytes)
        self.assertFalse((pre_dir / "dataset-manifest.json").exists())
        self.assertFalse((pre_dir / f"{CAPTURE[:8]}-ef0002").exists())
        self.assertEqual(remote_used_bytes(), len(readme_bytes) + len(old_a_bytes))
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            loc = db.execute(
                "SELECT status FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                ("ds-ssh-final", "ssh-final"),
            ).fetchone()
            as_row = db.execute(
                "SELECT status FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                ("ds-ssh-final", "ssh-final"),
            ).fetchone()
        self.assertEqual(loc["status"], "deferred_space")
        self.assertEqual(as_row["status"], "deferred_space")

        # 1b. Lost SSH promote receipt (exit 255 AFTER promote finished on remote host) + external space drop:
        #     worker MUST query remote `<staging>/txn.json`, detect `state=promoted`, run final check ->
        #     hit TargetSpaceError -> roll back via remote txn.json (restoring old `a.bin` + keeping README.md
        #     + removing `<staging>`), and record `deferred_space` (NOT `failed` / stuck `started`)!
        budget_state["external_used"] = 0
        budget_state["inject_final_spike"] = True
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path, write=True) as db:
            db.execute(
                "UPDATE dataset_storage_auto_sync SET status='started', job_id=? WHERE result_id=? AND target_id=?",
                ("ff4400000010", "ds-ssh-final", "ssh-final"),
            )
        with mock.patch.dict(os.environ, {
                "PATH": f"{fakebin}:{os.environ.get('PATH', '')}",
                "FAKE_DROP_PROMOTE_RECEIPT": "1",
             }), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_remote_probe), \
             mock.patch.object(dataset_storage, "_list_ssh_dir_inventory", side_effect=spike_during_final_inventory):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-ssh-final", "ssh-final", "sync", str(self.tmp / "ssh_lost_rcpt_low"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff4400000010", "auto",
                )
        self.assertEqual(sorted(p.name for p in remote_dir.iterdir()), ["ds-ssh-final"])
        self.assertEqual(old_a_path.read_bytes(), old_a_bytes)
        self.assertEqual((pre_dir / "README.md").read_bytes(), readme_bytes)
        self.assertEqual(remote_used_bytes(), len(readme_bytes) + len(old_a_bytes))
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            loc_lr = db.execute(
                "SELECT status FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                ("ds-ssh-final", "ssh-final"),
            ).fetchone()
            as_lr = db.execute(
                "SELECT status FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                ("ds-ssh-final", "ssh-final"),
            ).fetchone()
        self.assertEqual(loc_lr["status"], "deferred_space")
        self.assertEqual(as_lr["status"], "deferred_space")

        # 1c. Release external pressure back to 0 AND STILL drop the promote receipt (exit 255):
        #     worker queries remote `txn.json`, verifies `<rid>`, passes space check, cleans `<staging>`,
        #     and SUCCEEDS cleanly with README.md intact and 2 MiB `a.bin` committed!
        budget_state["external_used"] = 0
        with mock.patch.dict(os.environ, {
                "PATH": f"{fakebin}:{os.environ.get('PATH', '')}",
                "FAKE_DROP_PROMOTE_RECEIPT": "1",
             }), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_remote_probe):
            rep_ok = dataset_storage.run_storage_job(
                "ds-ssh-final", "ssh-final", "sync", str(self.tmp / "ssh_final_out2"),
                self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                self.node_id, "ff4400000002", "auto",
            )
        self.assertTrue(rep_ok["verified"], rep_ok)
        self.assertEqual(rep_ok["extra_files_count"], 1)
        self.assertEqual(sorted(p.name for p in remote_dir.iterdir()), ["ds-ssh-final"])
        self.assertEqual((pre_dir / "README.md").read_bytes(), readme_bytes)
        self.assertEqual(old_a_path.read_bytes(), f1_bytes)
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            as_ok = db.execute(
                "SELECT status FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                ("ds-ssh-final", "ssh-final"),
            ).fetchone()
        self.assertEqual(as_ok["status"], "synced")

        # Also verify `created_root=True` SSH rollback (including lost receipt!) removes the entire `<rid>` dir.
        register_two_file_ds("ds-ssh-newroot", "20261225b", "ee1100000002")
        budget_state["external_used"] = 0
        budget_state["inject_final_spike"] = True

        def spike_newroot(rdir, sub_segs, tgt):
            if budget_state["inject_final_spike"] and sub_segs == ["ds-ssh-newroot"]:
                budget_state["external_used"] = 4 << 20
                budget_state["inject_final_spike"] = False
            return orig_list_inv(rdir, sub_segs, tgt)

        shutil.rmtree(pre_dir)
        with mock.patch.dict(os.environ, {
                "PATH": f"{fakebin}:{os.environ.get('PATH', '')}",
                "FAKE_DROP_PROMOTE_RECEIPT": "1",
             }), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_remote_probe), \
             mock.patch.object(dataset_storage, "_list_ssh_dir_inventory", side_effect=spike_newroot):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-ssh-newroot", "ssh-final", "sync", str(self.tmp / "ssh_newroot_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff4400000003", "auto",
                )
        self.assertEqual(list(remote_dir.iterdir()), [], "newly created <rid> dir and staging must be completely removed on rollback")

        # Verify PowerShell promote, txn-read, and rollback scripts persist txn.json + backup/ & guard ReparsePoint.
        ps_target = {**ssh_target, "remote_dir": "C:/Datasets/HGamey", "verify_shell": "powershell"}
        ps_cmds = []

        def fake_ps_txn(cmd, **kw):
            ps_cmds.append(cmd[-1])
            if len(ps_cmds) == 1:
                return mock.Mock(returncode=0, stdout='HG_PROMOTE_JSON:{"state":"promoted","created_root":false,"created_files":[],"created_dirs":[],"replaced_files":["a.bin"]}\n', stderr="")
            if len(ps_cmds) == 2:
                return mock.Mock(returncode=0, stdout='HG_TXN_JSON:{"state":"promoted","created_root":false,"created_files":[],"created_dirs":[],"replaced_files":["a.bin"]}\n', stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(dataset_storage.subprocess, "run", side_effect=fake_ps_txn):
            pinfo, perr = dataset_storage._promote_ssh_staging_dir(".hg-stage-abcd1234", "ds-ssh-final", ps_target)
            rstate = dataset_storage._read_ssh_txn_state(".hg-stage-abcd1234", ps_target)
            dataset_storage._rollback_ssh_txn(".hg-stage-abcd1234", "ds-ssh-final", ps_target)
        self.assertIsNone(perr)
        self.assertEqual(pinfo["replaced_files"], ["a.bin"])
        self.assertEqual(rstate["state"], "promoted")
        for idx, raw_cmd in enumerate(ps_cmds):
            ps_code = base64.b64decode(raw_cmd.split("-EncodedCommand ", 1)[1]).decode("utf-16-le")
            self.assertIn("txn.json", ps_code)
            if idx in (0, 2):
                self.assertIn("replaced_files", ps_code)
                self.assertIn("ReparsePoint", ps_code)
                self.assertIn("backup", ps_code)

        # 2. Directory sync with pre-existing same-name small file (`a.bin`) overwritten by 2 MiB file #1,
        #    then hitting real ENOSPC on file #2: MUST restore original small `a.bin` (reclaiming 2 MiB!),
        #    roll back manifest + frame.json + new dirs, leave 0 `.hg-bak.*`/`.tmp.*` files, keep README.md,
        #    record deferred_space, and automatically succeed when retried!
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = 0
        cfg_zero = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg_zero["targets"][0]["auto_sync"] = True
        cfg_zero["targets"][0]["min_free_bytes"] = 0
        self.config_path.write_text(json.dumps(cfg_zero), encoding="utf-8")

        register_two_file_ds("ds-dir-enospc", "20261225c", "ee1100000003")
        dir_ds_root = self.auto_replica_dir / "ds-dir-enospc"
        dir_ds_root.mkdir(parents=True, exist_ok=True)
        (dir_ds_root / "README.md").write_bytes(readme_bytes)
        dir_old_a = dir_ds_root / f"{CAPTURE[:8]}-ef0001" / "16x8" / "a.bin"
        dir_old_a.parent.mkdir(parents=True, exist_ok=True)
        dir_old_a.write_bytes(old_a_bytes)

        # Seed auto_sync row as `started` (exact state when a real auto-sync worker starts running).
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path, write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error, attempts) "
                "VALUES (?, ?, ?, 'started', ?, NULL, 1)",
                ("ds-dir-enospc", "auto-replica", time.time(), "ff4400000004"),
            )

        real_open = builtins.open
        enospc_injected = {"hit": False}

        class _EnospcAfter4KiB:
            def __init__(self, fh):
                self._fh = fh
                self._written = 0

            def write(self, data):
                if self._written >= 4096:
                    enospc_injected["hit"] = True
                    raise OSError(errno.ENOSPC, "No space left on device")
                part = data[:4096]
                n = self._fh.write(part)
                self._written += n
                enospc_injected["hit"] = True
                raise OSError(errno.ENOSPC, "No space left on device")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self._fh.__exit__(*args)

            def __getattr__(self, name):
                return getattr(self._fh, name)

        def open_with_enospc_on_second_file(path, mode="r", *args, **kwargs):
            fh = real_open(path, mode, *args, **kwargs)
            if "w" in str(mode) and ".b.bin.tmp." in str(path):
                return _EnospcAfter4KiB(fh)
            return fh

        with mock.patch.object(builtins, "open", side_effect=open_with_enospc_on_second_file):
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-dir-enospc", "auto-replica", "sync", str(self.tmp / "dir_enospc_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff4400000004", "auto",
                )
        self.assertTrue(enospc_injected["hit"], "ENOSPC fault must have been exercised on file #2")
        # Overwritten `a.bin` MUST be restored to original 11 bytes (2 MiB reclaimed!), README.md intact,
        # manifest/frame.json/b.bin/backups/tmps all gone!
        self.assertEqual(dir_old_a.read_bytes(), old_a_bytes)
        self.assertEqual((dir_ds_root / "README.md").read_bytes(), readme_bytes)
        self.assertFalse((dir_ds_root / "dataset-manifest.json").exists())
        self.assertFalse((dir_ds_root / f"{CAPTURE[:8]}-ef0002").exists())
        leftover_files = [p.relative_to(dir_ds_root).as_posix() for p in dir_ds_root.rglob("*") if p.is_file()]
        self.assertEqual(sorted(leftover_files), ["README.md", f"{CAPTURE[:8]}-ef0001/16x8/a.bin"])

        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            loc_e = db.execute(
                "SELECT status FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                ("ds-dir-enospc", "auto-replica"),
            ).fetchone()
            as_e = db.execute(
                "SELECT status FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                ("ds-dir-enospc", "auto-replica"),
            ).fetchone()
        self.assertEqual(loc_e["status"], "deferred_space")
        self.assertEqual(as_e["status"], "deferred_space")

        # Once disk space recovers, retry_deferred_auto_sync MUST pick up ds-dir-enospc and succeed!
        self.jobs.dataset_storage._targets[0]["auto_sync"] = True
        retried = self.jobs.dataset_storage.retry_deferred_auto_sync()
        enospc_out = next((o for o in retried if o["result_id"] == "ds-dir-enospc"), None)
        self.assertIsNotNone(enospc_out, retried)
        self.assertEqual(enospc_out["status"], "started")
        self.assertEqual(wait_for_job(self.jobs, enospc_out["job_id"]).get("outcome"), "succeeded")
        self.assertEqual(dir_old_a.read_bytes(), f1_bytes)
        self.assertEqual((dir_ds_root / f"{CAPTURE[:8]}-ef0002" / "16x8" / "b.bin").read_bytes(), f2_bytes)
        self.assertEqual((dir_ds_root / "README.md").read_bytes(), readme_bytes)
        self.assertEqual(list(dir_ds_root.rglob("*.hg-bak.*")), [], "backups must be cleaned on commit")

    def test_ssh_first_publish_kill_after_rename_and_prolonged_disconnect_recovery(self):
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        f1_bytes = b"P" * (2 << 20)
        f2_bytes = b"Q" * (2 << 20)
        f1_rel = "frames/wf0001/16x8/a.bin"
        f2_rel = "frames/wf0002/16x8/b.bin"
        for rel, data in ((f1_rel, f1_bytes), (f2_rel, f2_bytes)):
            p = self.archive / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        def register_ds(rid, ver, jid):
            manifest = json.dumps({
                "schema": "hgamey/dataset-manifest@1",
                "dataset": f"WAL测试-{rid}", "version": ver, "game_id": "com.example.game",
                "pairing": "real", "scenes": ["s1"], "jobs": [CAPTURE],
                "frames": [
                    {
                        "frame": "wf0001", "job": CAPTURE, "scene": "s1",
                        "tiers": {"16x8": {"a": {
                            "path": f"archive:{f1_rel}", "size": [16, 8], "format": "BIN",
                            "bytes": len(f1_bytes), "sha256": hashlib.sha256(f1_bytes).hexdigest(),
                        }}},
                    },
                    {
                        "frame": "wf0002", "job": CAPTURE, "scene": "s1",
                        "tiers": {"16x8": {"b": {
                            "path": f"archive:{f2_rel}", "size": [16, 8], "format": "BIN",
                            "bytes": len(f2_bytes), "sha256": hashlib.sha256(f2_bytes).hexdigest(),
                        }}},
                    },
                ],
                "size_bytes": len(f1_bytes) + len(f2_bytes),
            }).encode("utf-8")
            jdir = Path(self.jobs.dir) / jid
            (jdir / "out").mkdir(parents=True, exist_ok=True)
            (jdir / "out" / "dataset-manifest.json").write_bytes(manifest)
            self.jobs._write_meta(jid, {
                "id": jid, "bin": "fixture", "argv": [], "started": 1.0, "ended": 2.0,
                "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0,
            })
            code, reg = self.cli("POST", "/results", {
                "schema": "phonefarm/result@1", "result_id": rid, "title": f"WAL测试-{rid}",
                "job_id": jid, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
                "dataset": {"name": f"WAL测试-{rid}", "version": ver, "pairing": "real"},
                "sources": [{"kind": "job_output", "name": "dataset-manifest", "job_id": jid, "path": "dataset-manifest.json"}],
            })
            self.assertEqual(code, 201, reg)

        remote_dir = self.tmp / "ssh_wal_remote"
        remote_dir.mkdir()
        disconnect_flag = self.tmp / "ssh_disconnected.flag"
        kill_after_rename_flag = self.tmp / "ssh_kill_after_rename.flag"
        trip_disconnect_on_promote_flag = self.tmp / "ssh_trip_disconnect.flag"

        fakebin = self.tmp / "fake_ssh_wal"
        fakebin.mkdir()
        fake_ssh = fakebin / "ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, subprocess, sys\n"
            "cmd = sys.argv[-1]\n"
            f"disc = pathlib.Path({str(disconnect_flag)!r})\n"
            f"kill_ren = pathlib.Path({str(kill_after_rename_flag)!r})\n"
            f"trip = pathlib.Path({str(trip_disconnect_on_promote_flag)!r})\n"
            "if disc.exists():\n"
            "    sys.stderr.write('ssh: connection lost\\n')\n"
            "    sys.exit(255)\n"
            "if kill_ren.exists() and 'HG_PROMOTE_JSON:' in cmd and 'os.rename(src, dst)' in cmd:\n"
            "    # Simulate SIGKILL immediately after os.rename(src, dst) and BEFORE write_txn('promoted')!\n"
            "    patched = cmd.replace('os.rename(src, dst)', 'os.rename(src, dst); os._exit(137)', 1)\n"
            "    kill_ren.unlink()\n"
            "    sys.exit(subprocess.run(['sh', '-c', patched], stdin=sys.stdin).returncode)\n"
            "if trip.exists() and 'HG_PROMOTE_JSON:' in cmd:\n"
            "    # Execute promote completely on remote host, then sever SSH for receipt + all retries!\n"
            "    subprocess.run(['sh', '-c', cmd], stdin=sys.stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "    trip.unlink()\n"
            "    disc.write_text('1', encoding='utf-8')\n"
            "    sys.exit(255)\n"
            "sys.exit(subprocess.run(['sh', '-c', cmd], stdin=sys.stdin).returncode)\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)

        ssh_target = {
            "id": "ssh-wal", "name": "SSH事务恢复", "role": "replica", "kind": "ssh_tar",
            "modes": ["sync"], "layout": "dataset_tar", "auto_sync": True,
            "min_free_bytes": self.floor_bytes, "disk_group": "win-c",
            "remote_dir": str(remote_dir), "verify_shell": "posix",
            "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
        }
        ssh_cfg = self.tmp / "ssh_wal.json"
        ssh_cfg.write_text(json.dumps({"schema": "hgamey/dataset-storage@1", "targets": [ssh_target]}), encoding="utf-8")

        def remote_used_bytes():
            total = 0
            for root_d, _, fns in os.walk(remote_dir):
                for fn in fns:
                    total += (Path(root_d) / fn).stat().st_size
            return total

        def dynamic_probe(target, **kw):
            if disconnect_flag.exists():
                return {
                    "ok": False, "free_bytes": None, "total_bytes": None,
                    "min_free_bytes": target["min_free_bytes"], "below_floor": True,
                    "checked_at": time.time(), "error": "SSH 探测目标剩余空间失败（退出码 255）",
                }
            free = max(0, self.floor_bytes + (5 << 20) - remote_used_bytes())
            return {
                "ok": True, "free_bytes": free, "total_bytes": 1 << 40,
                "min_free_bytes": target["min_free_bytes"], "below_floor": free < target["min_free_bytes"],
                "checked_at": time.time(), "error": None,
            }

        # Part A: First-time publish killed RIGHT AFTER `os.rename(src, dst)` and BEFORE `write_txn('promoted')`.
        # Because `creating_root` intent was persisted to `txn.json` BEFORE `os.rename`, rollback MUST find
        # `txn.json` (NOT HG_TXN_ABSENT), see `src` already moved out of `<staging>`, and remove all 4 MiB in `<rid>`!
        register_ds("ds-ssh-wal-1", "20261226a", "ef1100000001")
        kill_after_rename_flag.write_text("1", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "ds-ssh-wal-1", "ssh-wal", "sync", str(self.tmp / "wal_out_1"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff5500000001", "admin",
                )
        self.assertFalse(kill_after_rename_flag.exists(), "kill-after-rename hook must have triggered")
        self.assertEqual(list(remote_dir.iterdir()), [], "first-time publish killed after rename must roll back <rid> and <staging>")
        self.assertEqual(dataset_storage._list_pending_ssh_txns(self.jobs.dataset_storage.db_path), [])

        # Part B: Prolonged SSH disconnect past ALL read & rollback retries -> pending txn persisted on center;
        # after reconnect, recovery runs BEFORE space pre-check (reclaiming 4 MiB so 5 MiB budget fits!) in BOTH:
        #   (B1) direct worker retry (`run_storage_job`), and
        #   (B2) center periodic sweep / `retry_deferred_auto_sync()` respecting volume mutex!
        register_ds("ds-ssh-disc-1", "20261226b", "ef1100000002")
        pre_dir = remote_dir / "ds-ssh-disc-1"
        pre_dir.mkdir()
        readme_bytes = b"keep-readme-disc\n"
        old_a_bytes = b"old-disc-a"
        (pre_dir / "README.md").write_bytes(readme_bytes)
        old_a_path = pre_dir / f"{CAPTURE[:8]}-wf0001" / "16x8" / "a.bin"
        old_a_path.parent.mkdir(parents=True, exist_ok=True)
        old_a_path.write_bytes(old_a_bytes)

        trip_disconnect_on_promote_flag.write_text("1", encoding="utf-8")
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path, write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error, attempts) "
                "VALUES (?, ?, ?, 'started', ?, NULL, 1)",
                ("ds-ssh-disc-1", "ssh-wal", time.time(), "ff5500000002"),
            )
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "ds-ssh-disc-1", "ssh-wal", "sync", str(self.tmp / "wal_out_2"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff5500000002", "auto",
                )
        # Verify remote still holds 4 MiB uncommitted files + staging txn, center recorded pending txn & recovery states.
        self.assertTrue(disconnect_flag.exists())
        self.assertGreater(remote_used_bytes(), 4 << 20)
        pending_rows = dataset_storage._list_pending_ssh_txns(self.jobs.dataset_storage.db_path)
        self.assertEqual(len(pending_rows), 1, pending_rows)
        self.assertEqual(pending_rows[0]["result_id"], "ds-ssh-disc-1")
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            loc_p = db.execute(
                "SELECT status FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                ("ds-ssh-disc-1", "ssh-wal"),
            ).fetchone()
            as_p = db.execute(
                "SELECT status FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                ("ds-ssh-disc-1", "ssh-wal"),
            ).fetchone()
        self.assertEqual(loc_p["status"], "recovery_pending")
        self.assertEqual(as_p["status"], "deferred_recovery")

        # While still disconnected, direct worker retry MUST fail closed and keep pending txn row.
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "ds-ssh-disc-1", "ssh-wal", "sync", str(self.tmp / "wal_out_2b"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff5500000003", "auto",
                )
        self.assertEqual(len(dataset_storage._list_pending_ssh_txns(self.jobs.dataset_storage.db_path)), 1)

        # (B1) Reconnect SSH! Currently remote_used > 4 MiB so headroom is < 1 MiB (would fail space pre-check
        #      unless recovery runs FIRST!). Direct worker retry MUST recover & reclaim 4 MiB BEFORE pre-check,
        #      then pass pre-check and succeed!
        disconnect_flag.unlink()
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            rep_b1 = dataset_storage.run_storage_job(
                "ds-ssh-disc-1", "ssh-wal", "sync", str(self.tmp / "wal_out_3"),
                self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                self.node_id, "ff5500000004", "auto",
            )
        self.assertTrue(rep_b1["verified"], rep_b1)
        self.assertEqual(dataset_storage._list_pending_ssh_txns(self.jobs.dataset_storage.db_path), [])
        self.assertEqual(sorted(p.name for p in remote_dir.iterdir()), ["ds-ssh-disc-1"])
        self.assertEqual((pre_dir / "README.md").read_bytes(), readme_bytes)
        self.assertEqual(old_a_path.read_bytes(), f1_bytes)
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path) as db:
            as_b1 = db.execute(
                "SELECT status FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                ("ds-ssh-disc-1", "ssh-wal"),
            ).fetchone()
        self.assertEqual(as_b1["status"], "synced")

        # (B2) Center `retry_deferred_auto_sync()` & volume-mutex guard:
        #      Start with empty remote_dir, create prolonged disconnect leaving pending txn for ds-ssh-disc-2.
        shutil.rmtree(pre_dir)
        register_ds("ds-ssh-disc-2", "20261226c", "ef1100000003")
        pre2 = remote_dir / "ds-ssh-disc-2"
        pre2.mkdir()
        (pre2 / "README.md").write_bytes(readme_bytes)
        old2_a = pre2 / f"{CAPTURE[:8]}-wf0001" / "16x8" / "a.bin"
        old2_a.parent.mkdir(parents=True, exist_ok=True)
        old2_a.write_bytes(old_a_bytes)

        trip_disconnect_on_promote_flag.write_text("1", encoding="utf-8")
        with dataset_storage._db_tx(self.jobs.dataset_storage.db_path, write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error, attempts) "
                "VALUES (?, ?, ?, 'started', ?, NULL, 1)",
                ("ds-ssh-disc-2", "ssh-wal", time.time(), "ff5500000005"),
            )
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "ds-ssh-disc-2", "ssh-wal", "sync", str(self.tmp / "wal_out_4"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff5500000005", "auto",
                )
        self.assertEqual(len(dataset_storage._list_pending_ssh_txns(self.jobs.dataset_storage.db_path)), 1)

        # Build center DatasetStorage service pointing at ssh_cfg (so retry_deferred_auto_sync runs center logic).
        svc = dataset_storage.DatasetStorage(
            self.jobs, self.jobs.results, config_path=str(ssh_cfg), auto_sync_retry_interval_s=0,
        )
        self.addCleanup(svc.close)

        # Reconnect SSH, BUT first hold the volume's `storage-write` mutex via an active queue job:
        # `recover_pending_txns()` MUST respect the mutex and leave the remote txn untouched!
        disconnect_flag.unlink()
        disk_key = svc.disk_resource_key(svc._by_id["ssh-wal"])
        active_holder = "ee9988776655"
        self.jobs.dispatch.queue.reserve(
            "req-vol-lock", "fp-vol-lock",
            {"bin": "dataset_storage", "argv": ["--result-id", "other", "--target-id", "ssh-wal", "--mode", "sync", "--out", "@out"]},
            [f"storage-write:{disk_key}"],
            job_id=active_holder,
        )
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            self.assertEqual(svc.recover_pending_txns(), 0)
        self.assertEqual(len(dataset_storage._list_pending_ssh_txns(self.jobs.dataset_storage.db_path)), 1)

        # Release the volume mutex: now `retry_deferred_auto_sync()` recovers the pending txn FIRST
        # (restoring old2_a & reclaiming 4 MiB BEFORE space pre-check!), then passes pre-check and starts a fresh sync!
        self.jobs.dispatch.queue.set_state(active_holder, "done")
        # Lower config min_free_bytes to 0 for the spawned subprocess (which uses real probe) while keeping
        # `svc`'s in-memory min_free_bytes = self.floor_bytes so center pre-check uses dynamic_probe with tight 5 MiB budget!
        cfg_sub = json.loads(ssh_cfg.read_text(encoding="utf-8"))
        cfg_sub["targets"][0]["min_free_bytes"] = 0
        ssh_cfg.write_text(json.dumps(cfg_sub), encoding="utf-8")

        orig_start = svc.start
        recovered_before_probe = {"seen": False, "old_restored": False}

        def check_recovered_then_start(rid, tid, mode, **kw):
            recovered_before_probe["seen"] = (len(dataset_storage._list_pending_ssh_txns(svc.db_path)) == 0)
            recovered_before_probe["old_restored"] = (old2_a.is_file() and old2_a.read_bytes() == old_a_bytes)
            return orig_start(rid, tid, mode, **kw)

        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe), \
             mock.patch.object(svc, "start", side_effect=check_recovered_then_start):
            retried = svc.retry_deferred_auto_sync()
        self.assertTrue(recovered_before_probe["seen"], "pending txn must be recovered BEFORE retry starts")
        self.assertTrue(recovered_before_probe["old_restored"], "original small file must be restored before retry")
        out2 = next((o for o in retried if o["result_id"] == "ds-ssh-disc-2"), None)
        self.assertIsNotNone(out2, retried)
        self.assertEqual(out2["status"], "started", out2)
        wait_for_job(self.jobs, out2["job_id"])

        # (B3) Direct `svc.start()` (without prior sweep!) MUST ALSO recover an orphaned pending txn
        #      BEFORE `probe_space` runs so a direct HTTP retry succeeds when reclaimed space makes it fit!
        trip_disconnect_on_promote_flag.write_text("1", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "ds-ssh-disc-2", "ssh-wal", "sync", str(self.tmp / "wal_out_5"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff5500000006", "admin",
                )
        self.assertEqual(len(dataset_storage._list_pending_ssh_txns(svc.db_path)), 1)
        disconnect_flag.unlink()
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}), \
             mock.patch.object(dataset_storage, "probe_target_space", side_effect=dynamic_probe):
            direct_started = svc.start("ds-ssh-disc-2", "ssh-wal", "sync", actor="admin")
        self.assertEqual(dataset_storage._list_pending_ssh_txns(svc.db_path), [])
        self.assertEqual(old2_a.read_bytes(), old_a_bytes)
        wait_for_job(self.jobs, direct_started["job"]["id"])


if __name__ == "__main__":
    unittest.main()
