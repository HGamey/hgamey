"""End-to-end tests for extra dataset storage targets (LAN replica sync, cold storage move,
file/byte verification, shared-frame protection, secret/path redaction, and /dash/datasets UI)."""
from contextlib import contextmanager
import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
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
import job_runtime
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
            self.assertTrue(public_list[0]["can_delete"])
            self.assertTrue(public_list[1]["can_delete"])
            non_cold_arch = dataset_storage.public_target({
                "id": "arch-ro", "name": "归档", "role": "archive", "kind": "directory",
                "modes": ["sync"], "layout": "archive_frames", "path": str(local_dir),
            })
            self.assertFalse(non_cold_arch["can_delete"])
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

    def _approve_dataset(self, rid, manifest_bytes=None):
        import redteam_signoff
        sha = (
            hashlib.sha256(manifest_bytes).hexdigest()
            if manifest_bytes is not None
            else redteam_signoff.compute_manifest_sha256(self.jobs.results, rid)
        )
        self.jobs.redteam_signoff.signoff(
            rid,
            {
                "verdict": "PASS",
                "manifest_sha256": sha,
                "audit_git_commit": "abcdef1",
                "gate_verdicts": {"G-RT1": "PASS"},
            },
            signer_actor="redteam-fixture",
        )
        if getattr(self.jobs, "dataset_storage", None) is not None:
            self.jobs.dataset_storage.maybe_auto_sync(rid)

    def _register_compact_dataset(self, rid="ds-compact", frame_subset=None, index_jid=INDEX, *, version="20261213", supersedes=None, approve=True):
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
        if approve:
            self._approve_dataset(rid, manifest_bytes)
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

    def test_offload_plan_and_verify_read_after_move(self):
        self._register_compact_dataset("ds-compact")
        # Plan only triggers below the low-water mark; a huge mark triggers, a zero mark does not.
        code, quiet = self.cli("GET", "/datasets/storage/offload-plan?low_gib=0&cold=cold-share")
        self.assertEqual(code, 200, quiet)
        self.assertFalse(quiet["triggered"])
        self.assertEqual(quiet["candidates"], [])
        code, plan = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share&replica=lan-replica")
        self.assertEqual(code, 200, plan)
        self.assertEqual([c["result_id"] for c in plan["candidates"]], ["ds-compact"])
        self.assertFalse(plan["candidates"][0]["replica_copy"])
        # A replica copy is reported so the driver can delete it after the move.
        code, st = self.cli("POST", "/results/ds-compact/storage/sync", {"target_id": "lan-replica"})
        self.assertEqual(code, 202, st)
        wait_for_job(self.jobs, st["job"]["id"])
        code, plan = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share&replica=lan-replica")
        self.assertTrue(plan["candidates"][0]["replica_copy"])
        # Move, then every manifest file still opens (via the cold fallback) with its declared size.
        code, mv = self.cli("POST", "/results/ds-compact/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-compact"})
        self.assertEqual(code, 202, mv)
        self.assertEqual(wait_for_job(self.jobs, mv["job"]["id"]).get("outcome"), "succeeded")
        code, v = self.cli("GET", "/results/ds-compact/storage/verify-read")
        self.assertEqual(code, 200, v)
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["files_checked"], 4)
        # Already on cold: no longer a candidate.
        code, plan = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share")
        self.assertEqual(plan["candidates"], [])
        # Remove one cold file: verify-read must fail closed.
        victim = next(p for p in self.cold_dir.rglob("*") if p.is_file() and p.name == "tonemapped.png")
        victim.unlink()
        code, v = self.cli("GET", "/results/ds-compact/storage/verify-read")
        self.assertFalse(v["ok"])
        self.assertEqual(v["files_failed"], 1)

    def test_auto_offload_policy_moves_then_drops_replica_and_backs_off(self):
        import dataset_offload
        self._register_compact_dataset("ds-compact")
        code, st = self.cli("POST", "/results/ds-compact/storage/sync", {"target_id": "lan-replica"})
        wait_for_job(self.jobs, st["job"]["id"])
        svc = self.jobs.dataset_storage
        # Above the low-water mark and nothing pending: idle, nothing touched.
        quiet = dataset_offload.AutoOffload(svc, low_bytes=0, cold_id="cold-share", replica_id="lan-replica")
        quiet.cleanup_pending = False
        self.assertEqual(quiet.tick()["action"], "idle")
        policy = dataset_offload.AutoOffload(svc, low_bytes=1 << 60, target_bytes=1 << 61,
                                             cold_id="cold-share", replica_id="lan-replica")
        first = policy.tick()
        self.assertEqual((first["action"], first["result_id"]), ("move", "ds-compact"), first)
        self.assertEqual(policy.tick()["action"], "busy")           # one storage job at a time
        deadline = time.time() + 60
        while policy._active() and time.time() < deadline:
            time.sleep(0.2)
        second = policy.tick()                                       # moved + replica copy -> drop the replica copy
        self.assertEqual((second["action"], second["result_id"]), ("delete_replica", "ds-compact"), second)
        while policy._active() and time.time() < deadline:
            time.sleep(0.2)
        code, st = self.cli("GET", "/results/ds-compact/storage")
        by_id = {t["id"]: t for t in st["targets"]}
        self.assertEqual(by_id["cold-share"]["status"], "moved")
        self.assertEqual(by_id["lan-replica"]["status"], "deleted")
        self.assertFalse((self.replica_dir / "ds-compact" / "dataset-manifest.json").exists())
        # Nothing left to do: the dataset is on cold already, so nothing is planned and nothing starts.
        self.assertIn(policy.tick()["action"], ("nothing_to_move", "idle"))

    def test_offload_and_move_account_for_external_hardlinks_in_legacy_datasets_tree(self):
        import dataset_offload
        total_bytes = self._register_compact_dataset("ds-4tier-compact")
        # Simulate a legacy hardlink tree under compact/datasets/<old_rid>/ sharing inodes with frames/.
        legacy_dir = self.archive / "datasets" / "ds-4tier-old"
        linked_files = []
        for src in (self.archive / "frames").rglob("tonemapped.png"):
            rel = src.relative_to(self.archive / "frames")
            dst = legacy_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.link(src, dst)
            linked_files.append(dst)
        self.assertEqual(len(linked_files), 4)

        # Accounting must NOT report external-hardlink-pinned files as exclusive or freeable.
        code, st = self.cli("GET", "/results/ds-4tier-compact/storage?refresh=1")
        self.assertEqual(code, 200, st)
        self.assertEqual(st["center"]["present_bytes"], total_bytes)
        self.assertEqual(st["center"]["exclusive_bytes"], 0)
        self.assertEqual(st["center"]["exclusive_active_bytes"], 0)
        self.assertEqual(st["center"]["pinned_hardlink_files"], 4)
        self.assertEqual(st["center"]["pinned_hardlink_bytes"], total_bytes)

        # Offload plan & AutoOffload must skip a dataset pinned by external hardlinks (0 real bytes freed).
        code, plan = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share&refresh=1")
        self.assertEqual(code, 200, plan)
        self.assertEqual(plan["candidates"], [])
        skip = next(s for s in plan["skipped"] if s["result_id"] == "ds-4tier-compact")
        self.assertIn("hardlinks", skip["reason"])
        self.assertEqual(skip["release_bytes"], 0)
        self.assertEqual(skip["pinned_hardlink_bytes"], total_bytes)

        policy = dataset_offload.AutoOffload(self.jobs.dataset_storage, low_bytes=1 << 60, cold_id="cold-share")
        self.assertEqual(policy.tick()["action"], "nothing_to_move")

        # Even if an admin explicitly runs move, removed_source_bytes must report 0 actually freed
        # (since st_nlink dropped 2->1 and disk blocks stayed pinned by legacy_dir).
        code, mv = self.cli("POST", "/results/ds-4tier-compact/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-4tier-compact"})
        self.assertEqual(code, 202, mv)
        self.assertEqual(wait_for_job(self.jobs, mv["job"]["id"]).get("outcome"), "succeeded")
        code, st_after = self.cli("GET", "/results/ds-4tier-compact/storage?refresh=1")
        cold_t = next(t for t in st_after["targets"] if t["id"] == "cold-share")
        self.assertEqual(cold_t["status"], "moved")
        self.assertEqual(cold_t["removed_source_files"], 4)
        self.assertEqual(cold_t["removed_source_bytes"], 0)
        report = json.loads(Path(self.jobs.path(mv["job"]["id"], "out", "storage-report.json")).read_text(encoding="utf-8"))
        self.assertEqual(report["removed_source_bytes"], 0)
        self.assertEqual(report["unlinked_source_bytes"], total_bytes)
        self.assertEqual(report["freed_source_files"], 0)
        self.assertEqual(report["still_linked_files"], 4)
        self.assertEqual(report["still_linked_bytes"], total_bytes)

        # Once a dataset has no external hardlinks (st_nlink == 1), offload-plan picks it with exact release_bytes.
        shutil.rmtree(legacy_dir)
        b2 = self._register_compact_dataset("ds-clean-compact", index_jid="d4d4d4d4d4d4", version="20261215")
        code, plan2 = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share&refresh=1")
        self.assertEqual(code, 200, plan2)
        self.assertEqual([c["result_id"] for c in plan2["candidates"]], ["ds-clean-compact"])
        self.assertEqual(plan2["candidates"][0]["release_bytes"], b2)

    def test_offload_plan_accounts_for_unmoved_superseded_versions_and_low_release_ratio(self):
        # Reproduce 20261209b-compact (superseded, un-moved) sharing most frames with 20261209b-full-compact.
        def _reg(rid, frame_list, jid, supersedes=None):
            mframes = []
            tot = 0
            for fr in frame_list:
                nm = f"{CAPTURE[:8]}-{fr}"
                tiers = {}
                for w, h in TIERS:
                    rel = f"frames/{nm}/{w}x{h}/tonemapped.png"
                    fp = self.archive / rel
                    if not fp.exists():
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        raw = make_png_bytes(w, h, (5, 10, 15))
                        if fr == FRAMES[0] and (w, h) == TIERS[0]:
                            raw = raw + b"\x00" * 8192
                        fp.write_bytes(raw)
                    data = fp.read_bytes()
                    tot += len(data)
                    tiers[f"{w}x{h}"] = {"tonemapped": {
                        "path": f"archive:{rel}", "size": [w, h], "format": "PNG 8 位 RGB",
                        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                    }}
                mframes.append({"frame": fr, "job": CAPTURE, "scene": "meadow", "tiers": tiers})
            mp = Path(self.jobs.path(jid, "out", f"{rid}-manifest.json"))
            mp.parent.mkdir(parents=True, exist_ok=True)
            mp.write_bytes(json.dumps({
                "schema": "hgamey/dataset-manifest@1", "dataset": "测试集", "version": "20261209",
                "game_id": "com.example.game", "pairing": "real", "scenes": ["meadow"],
                "jobs": [CAPTURE], "frames": mframes, "size_bytes": tot,
            }).encode("utf-8"))
            self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
            payload = {
                "schema": "phonefarm/result@1", "result_id": rid, "title": "测试集", "job_id": jid,
                "labels": {"game_id": "com.example.game", "device": "PhoneX"},
                "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
                "sources": [
                    {"name": "dataset-manifest", "kind": "job_output", "job_id": jid, "path": f"{rid}-manifest.json"},
                ],
                "dataset": {"name": "测试集", "version": "20261209", "pairing": "real",
                            "frames": len(mframes), "scenes": 1, "size_bytes": tot},
            }
            if supersedes:
                payload["supersedes"] = supersedes
            code, res = self.cli("POST", "/results", payload)
            self.assertEqual(code, 201, res)
            return tot

        tot_old = _reg("ds-09b-compact", [FRAMES[0]], "e6e6e6e6e6e6")
        tot_full = _reg("ds-09b-full-compact", FRAMES, "f7f7f7f7f7f7", supersedes=["ds-09b-compact"])
        excl_only = tot_full - tot_old
        self.assertGreater(tot_old, excl_only * 2)

        # While superseded ds-09b-compact is NOT moved to cold-share, moving ds-09b-full-compact would
        # copy tot_full to cold while freeing only excl_only (<50%) on center -> MUST be skipped!
        code, plan = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share&refresh=1")
        self.assertEqual(code, 200, plan)
        self.assertNotIn("ds-09b-full-compact", [c["result_id"] for c in plan["candidates"]])
        skip = next(s for s in plan["skipped"] if s["result_id"] == "ds-09b-full-compact")
        self.assertIn("low center release", skip["reason"])
        self.assertEqual(skip["release_bytes"], excl_only)
        self.assertEqual(skip["protected_bytes"], tot_old)
        self.assertIn("ds-09b-compact", skip["blocking_datasets"])

        # After ds-09b-compact IS moved to cold-share, all shared files are already verified on cold-share
        # and no longer protected -> ds-09b-full-compact becomes a valid candidate freeing tot_full while
        # needing only excl_only new bytes on cold!
        code, mv = self.cli("POST", "/results/ds-09b-compact/storage/move",
                            {"target_id": "cold-share", "confirm_result_id": "ds-09b-compact"})
        self.assertEqual(code, 202, mv)
        self.assertEqual(wait_for_job(self.jobs, mv["job"]["id"]).get("outcome"), "succeeded")

        code, plan2 = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share&refresh=1")
        self.assertEqual(code, 200, plan2)
        cand = next(c for c in plan2["candidates"] if c["result_id"] == "ds-09b-full-compact")
        self.assertEqual(cand["release_bytes"], tot_full)
        self.assertEqual(cand["cold_bytes_upper"], excl_only)

    def test_offload_plan_fails_closed_on_unreadable_unmoved_compact_manifest(self):
        self._register_compact_dataset("ds-good-compact", index_jid="a2a2a2a2a2a2")
        self._register_compact_dataset("ds-broken-compact", index_jid="b3b3b3b3b3b3", version="20261214")
        # Corrupt the second compact dataset's local manifest.
        Path(self.jobs.path("b3b3b3b3b3b3", "out", "ds-broken-compact-manifest.json")).write_text("{bad", encoding="utf-8")
        code, res = self.cli("GET", "/datasets/storage/offload-plan?low_gib=100000000&cold=cold-share&refresh=1")
        self.assertEqual(code, 409, res)
        self.assertEqual(res["code"], "offload_plan_unreadable_manifest")

    def test_adopt_renames_replica_frames_into_cold_on_the_same_volume(self):
        self._register_compact_dataset("ds-adopt")
        ds = dataset_storage.dataset_download.Dataset(self.jobs.results, "ds-adopt")
        remote_dir, cold_root = self.tmp / "adopt_replica", self.tmp / "adopt_cold"
        cold_root.mkdir()
        fakebin = self.tmp / "adopt_ssh_bin"
        fakebin.mkdir()
        fake_ssh = fakebin / "ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\nimport os, subprocess, sys\n"
            "if os.environ.get('FAKE_SSH_FAIL') == '1':\n    sys.exit(255)\n"
            "sys.exit(subprocess.run(['sh', '-c', sys.argv[-1]], stdin=sys.stdin).returncode)\n", encoding="utf-8")
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)
        replica = {"id": "rep", "name": "副本", "role": "replica", "kind": "ssh_tar", "layout": "dataset_tar",
                   "min_free_bytes": 0, "remote_dir": str(remote_dir), "verify_shell": "posix",
                   "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]}}
        cold = {"id": "cold", "name": "冷", "windows_dir": str(cold_root)}
        synced = mock.MagicMock()
        synced.__enter__.return_value.execute.return_value.fetchone.return_value = {"status": "synced", "verified": 1}
        absent = mock.MagicMock()
        absent.__enter__.return_value.execute.return_value.fetchone.return_value = None
        with mock.patch.dict(os.environ, {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}):
            self.assertTrue(dataset_storage._sync_ssh_tar(ds, replica)["verified"])
            before = (remote_dir / "ds-adopt" / NAMES[0] / "8x4" / "tonemapped.png").read_bytes()
            # No verified replica record: nothing is touched.
            with mock.patch.object(dataset_storage, "_db_tx", return_value=absent):
                self.assertEqual(dataset_storage._adopt_replica_frames(ds, cold, replica, "x")["moved"], 0)
            self.assertTrue((remote_dir / "ds-adopt" / NAMES[0]).is_dir())
            # A cold frame that already exists but differs is left alone (the copy step fills it); a missing one is renamed.
            (cold_root / "frames" / NAMES[1]).mkdir(parents=True)
            (cold_root / "frames" / NAMES[1] / "partial.bin").write_bytes(b"x")
            with mock.patch.object(dataset_storage, "_db_tx", return_value=synced):
                counts = dataset_storage._adopt_replica_frames(ds, cold, replica, "x")
            self.assertEqual((counts["moved"], counts["mismatch"]), (1, 1), counts)
            self.assertFalse((remote_dir / "ds-adopt" / NAMES[0]).exists())
            self.assertEqual((cold_root / "frames" / NAMES[0] / "8x4" / "tonemapped.png").read_bytes(), before)
            self.assertTrue((remote_dir / "ds-adopt" / NAMES[1] / "8x4" / "tonemapped.png").is_file())
            # Second pass: the renamed frame is gone from the replica (skipped), the mismatch stays a mismatch.
            with mock.patch.object(dataset_storage, "_db_tx", return_value=synced):
                again = dataset_storage._adopt_replica_frames(ds, cold, replica, "x")
            self.assertEqual((again["moved"], again["skipped"], again["mismatch"]), (0, 1, 1), again)
            # An identical cold copy is de-duplicated: the replica's copy goes, nothing is copied.
            shutil.rmtree(cold_root / "frames" / NAMES[1])
            shutil.copytree(remote_dir / "ds-adopt" / NAMES[1], cold_root / "frames" / NAMES[1])
            with mock.patch.object(dataset_storage, "_db_tx", return_value=synced):
                dup = dataset_storage._adopt_replica_frames(ds, cold, replica, "x")
            self.assertEqual(dup["dedup"], 1, dup)
            self.assertFalse((remote_dir / "ds-adopt" / NAMES[1]).exists())
            # A symlink anywhere inside a frame is refused, not followed.
            (remote_dir / "ds-adopt" / NAMES[0]).mkdir(parents=True, exist_ok=True)
            os.symlink(str(self.tmp), str(remote_dir / "ds-adopt" / NAMES[0] / "inner-link"))
            with mock.patch.object(dataset_storage, "_db_tx", return_value=synced):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage._adopt_replica_frames(ds, cold, replica, "x")
            self.assertTrue((remote_dir / "ds-adopt" / NAMES[0] / "inner-link").is_symlink())
            # ssh failure aborts instead of silently falling back to a copy.
            with mock.patch.dict(os.environ, {"FAKE_SSH_FAIL": "1"}), mock.patch.object(dataset_storage, "_db_tx", return_value=synced):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage._adopt_replica_frames(ds, cold, replica, "x")

    def test_adopt_config_validation(self):
        base = [
            {"id": "rep", "name": "r", "role": "replica", "kind": "ssh_tar", "modes": ["sync"],
             "ssh": {"destination": "u@h"}, "remote_dir": "C:/HGamey-datasets", "verify_shell": "powershell"},
            {"id": "cold", "name": "c", "role": "cold", "kind": "directory", "layout": "archive_frames",
             "path": str(self.tmp), "adopt_from": "rep", "windows_dir": "C:/Shares/thinkcentre/compact-cold"},
        ]

        def load(targets):
            cfg = self.tmp / "adopt-cfg.json"
            cfg.write_text(json.dumps({"schema": "hgamey/dataset-storage@1", "targets": targets}), encoding="utf-8")
            return dataset_storage.load_storage_config(str(cfg))

        loaded = {t["id"]: t for t in load(base)}
        self.assertEqual(loaded["cold"]["adopt_from"], "rep")
        public = dataset_storage.public_target(loaded["cold"])
        self.assertNotIn("windows_dir", json.dumps(public))
        self.assertNotIn("Shares", json.dumps(public))
        for bad in ({"windows_dir": None}, {"adopt_from": "nope"}, {"windows_dir": "D:/other"}, {"windows_dir": "rel/path"}):
            t = [dict(base[0]), {k: v for k, v in {**base[1], **bad}.items() if v is not None}]
            with self.assertRaises(ValueError, msg=bad):
                load(t)

    def test_datasets_page_storage_sync_and_move_ui(self):
        self._register_compact_dataset("ds-store-ui")
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            row = page.locator('.ds-version[data-result="ds-store-ui"]')
            row.wait_for(state="visible", timeout=10000)
            row.locator(".ds-open").click()
            page.click("#downloads-tab")
            detail = page.locator('#ds-drawer[data-result="ds-store-ui"]')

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
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")

            banner = page.locator("#ds-stale-replicas")
            banner.wait_for(state="visible", timeout=10000)
            banner_text = banner.inner_text()
            self.assertIn("ds-v1", banner_text)
            self.assertIn("局域网副本", banner_text)
            self.assertNotIn("ds-v2\n", banner_text)

            v1_row = page.locator('.ds-version[data-result="ds-v1"]')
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
            v1_row.locator(".ds-open").click()
            page.click("#downloads-tab")
            v1_detail = page.locator('#ds-drawer[data-result="ds-v1"]')
            v1_detail.get_by_text("局域网副本 · 已从目标删除").wait_for(state="visible", timeout=10000)
            v1_detail.locator(".ds-storage-history").wait_for(state="visible", timeout=10000)
            self.assertIn("删除 @ 局域网副本", v1_detail.locator(".ds-storage-history").inner_text())

            # Expanded ds-v2 panel also supports deleting from replica with inline confirmation.
            v2_row = page.locator('.ds-version[data-result="ds-v2"]')
            page.keyboard.press("Escape")
            v2_row.locator(".ds-open").click()
            page.click("#downloads-tab")
            v2_detail = page.locator('#ds-drawer[data-result="ds-v2"]')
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
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")

            summary = page.locator("#ds-center-summary")
            summary.wait_for(state="visible", timeout=10000)
            stext = summary.inner_text()
            self.assertIn("中心归档真实占用（去重）", stext)
            self.assertIn("表观累加", stext)

            new_row = page.locator('.ds-version[data-result="ds-ui-new"]')
            new_row.wait_for(state="visible", timeout=10000)
            new_row.locator(".ds-size-primary", has_text="独占").wait_for(state="visible", timeout=10000)
            new_row.locator(".ds-size-apparent", has_text="表观").wait_for(state="visible", timeout=10000)

            old_row = page.locator('.ds-version[data-result="ds-ui-old"]')
            old_row.locator(".ds-open").click()
            page.click("#downloads-tab")
            old_detail = page.locator('#ds-drawer[data-result="ds-ui-old"]')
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
    _approve_dataset = DatasetStorageTests._approve_dataset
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
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            row = page.locator('.ds-version[data-result="ds-auto-1"]')
            row.wait_for(state="visible", timeout=10000)
            row.locator(".ds-open").click()
            page.click("#downloads-tab")
            detail = page.locator('#ds-drawer[data-result="ds-auto-1"]')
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
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            row = page.locator('.ds-version[data-result="ds-auto-fail"]')
            row.wait_for(state="visible", timeout=10000)
            row.locator(".ds-autosync-tag", has_text="自动同步失败 · 自动副本").wait_for(state="visible", timeout=10000)
            row.locator(".ds-open").click()
            page.click("#downloads-tab")
            detail = page.locator('#ds-drawer[data-result="ds-auto-fail"]')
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
    _approve_dataset = DatasetStorageTests._approve_dataset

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
        est_rep = dataset_storage._estimate_write_bytes(ds, rep_target, str(self.archive))
        req_rep = dataset_storage.apply_space_margin(est_rep)
        est_cold = dataset_storage._estimate_write_bytes(ds, cold_target, str(self.archive))
        req_cold = dataset_storage.apply_space_margin(est_cold)
        self.assertGreater(est_rep, 0)
        self.assertGreater(req_rep, est_rep)
        self.assertGreater(est_cold, 0)
        self.assertGreater(req_cold, est_cold)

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
        self.assertEqual(body["estimated_bytes"], est_rep)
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

        # 5. Lower floor to 0 on disk so real worker sync succeeds, then raise floor back above free space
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
                page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
                page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
                tbar = page.locator("#ds-storage-targets")
                tbar.wait_for(state="visible", timeout=10000)
                tbar_text = tbar.inner_text()
                self.assertIn("办公室副本", tbar_text)
                self.assertIn("32.0 GB", tbar_text)
                self.assertIn("60.0 GB", tbar_text)
                self.assertIn("2 个版本空间不足，未同步", tbar_text)

                row = page.locator('.ds-version[data-result="ds-def-1"]')
                row.wait_for(state="visible", timeout=10000)
                row.locator(".ds-autosync-tag", has_text="空间不足，未同步 · 办公室副本").wait_for(state="visible", timeout=10000)
                row.locator(".ds-open").click()
                page.click("#downloads-tab")
                detail = page.locator('#ds-drawer[data-result="ds-def-1"]')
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

            # Also verify registering a NEW dataset after external space recovery triggers catch-up
            # of an earlier deferred_space dataset immediately via maybe_auto_sync!
            state["free"] = low_free
            self._register_compact_dataset("ds-wait-for-new", version="20261221a", index_jid="bb1100000009")
            self.assertEqual(self.jobs.dataset_storage._storage_jobs_for("ds-wait-for-new"), [])
            state["free"] = high_free
            self._register_compact_dataset("ds-new-triggers-old", version="20261221b", index_jid="bb110000000a")
            wait_jobs = self.jobs.dataset_storage._storage_jobs_for("ds-wait-for-new")
            new_jobs = self.jobs.dataset_storage._storage_jobs_for("ds-new-triggers-old")
            self.assertEqual(len(wait_jobs), 1, "new dataset auto-sync must catch up earlier deferred_space")
            self.assertEqual(len(new_jobs), 1)
            self.assertEqual(wait_for_job(self.jobs, wait_jobs[0]["job_id"]).get("outcome"), "succeeded")
            self.assertEqual(wait_for_job(self.jobs, new_jobs[0]["job_id"]).get("outcome"), "succeeded")

    def test_ten_percent_margin_opaque_disk_resource_partial_disk_group_and_autosync_worker_race(self):
        import job_queue

        # 1. Exact unified 10% safety margin (`ceil(estimated_bytes * 1.1)`):
        #    For an 8 MiB payload, `ceil(8 MiB * 1.1) == 9,227,469` B; a target with only
        #    8,798,208 B above floor MUST be rejected BEFORE writing any file on BOTH center
        #    API and worker entry (directory + ssh_tar), while exact `floor + required` succeeds!
        self.assertEqual(dataset_storage.apply_space_margin(8 << 20), 9_227_469)
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False

        big_bytes = b"Z" * (8 << 20)  # 8 MiB
        big_rel = "frames/ef0001/16x8/payload.bin"
        big_path = self.archive / big_rel
        big_path.parent.mkdir(parents=True, exist_ok=True)
        big_path.write_bytes(big_bytes)
        big_manifest = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "十成余量测试", "version": "20261222", "game_id": "com.example.game",
            "pairing": "real", "scenes": ["s1"], "jobs": [CAPTURE],
            "frames": [{
                "frame": "ef0001", "job": CAPTURE, "scene": "s1",
                "tiers": {"16x8": {"payload": {
                    "path": f"archive:{big_rel}", "size": [16, 8], "format": "BIN",
                    "bytes": len(big_bytes), "sha256": hashlib.sha256(big_bytes).hexdigest(),
                }}},
            }],
            "size_bytes": len(big_bytes),
        }).encode("utf-8")
        j_big = "cc1100000001"
        jdir = Path(self.jobs.dir) / j_big
        (jdir / "out").mkdir(parents=True, exist_ok=True)
        (jdir / "out" / "dataset-manifest.json").write_bytes(big_manifest)
        self.jobs._write_meta(j_big, {
            "id": j_big, "bin": "fixture", "argv": [], "started": 1.0, "ended": 2.0,
            "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0,
        })
        code, reg = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-margin-8m", "title": "十成余量测试",
            "job_id": j_big, "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "dataset": {"name": "十成余量测试", "version": "20261222", "pairing": "real"},
            "sources": [{"kind": "job_output", "name": "dataset-manifest", "job_id": j_big, "path": "dataset-manifest.json"}],
        })
        self.assertEqual(code, 201, reg)
        self._approve_dataset("ds-margin-8m", big_manifest)

        ds = dataset_storage.dataset_download.Dataset(self.jobs.results, "ds-margin-8m")
        rep_target = self.jobs.dataset_storage._by_id["auto-replica"]
        cold_target = self.jobs.dataset_storage._by_id["cold-share"]
        est_8m = dataset_storage._estimate_write_bytes(ds, rep_target, str(self.archive))
        req_8m = dataset_storage.apply_space_margin(est_8m)
        self.assertGreater(est_8m, 8 << 20)
        self.assertGreaterEqual(req_8m, 9_227_469)

        def make_probe(free_bytes):
            return {
                "ok": True, "free_bytes": free_bytes, "total_bytes": 1 << 40,
                "min_free_bytes": self.floor_bytes, "below_floor": free_bytes < self.floor_bytes,
                "checked_at": time.time(), "error": None,
            }

        # Exact headroom from review (8,798,208 B above floor): rejected at both center & worker!
        with mock.patch.object(dataset_storage, "probe_target_space", return_value=make_probe(self.floor_bytes + 8_798_208)):
            code, err = self.cli("POST", "/results/ds-margin-8m/storage/sync", {"target_id": "auto-replica"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "target_space_insufficient")
            self.assertEqual(err["estimated_bytes"], est_8m)
            self.assertEqual(err["required_bytes"], req_8m)
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-margin-8m", "auto-replica", "sync", str(self.tmp / "margin_reject_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff2200000001", "admin",
                )
        self.assertFalse((self.auto_replica_dir / "ds-margin-8m").exists(), "rejected worker must write nothing")

        # Exact boundary (`floor + req_8m`) succeeds in worker!
        with mock.patch.object(dataset_storage, "probe_target_space", return_value=make_probe(self.floor_bytes + req_8m)):
            rep_ok = dataset_storage.run_storage_job(
                "ds-margin-8m", "auto-replica", "sync", str(self.tmp / "margin_pass_out"),
                self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                self.node_id, "ff2200000002", "admin",
            )
        self.assertTrue(rep_ok["verified"], rep_ok)

        # SSH target applies the exact same 10% margin formula before invoking ssh!
        ssh_target = {
            "id": "ssh-margin", "name": "远端副本", "role": "replica", "kind": "ssh_tar",
            "modes": ["sync"], "layout": "dataset_tar", "auto_sync": False,
            "min_free_bytes": self.floor_bytes, "disk_group": "win-c",
            "remote_dir": "/tmp/unused", "verify_shell": "posix",
            "ssh": {"destination": "user@example.invalid", "extra_args": ["-o", "BatchMode=yes"]},
        }
        ssh_cfg = self.tmp / "ssh_margin.json"
        ssh_cfg.write_text(json.dumps({"schema": "hgamey/dataset-storage@1", "targets": [ssh_target]}), encoding="utf-8")
        with mock.patch.object(dataset_storage, "probe_target_space", return_value=make_probe(self.floor_bytes + 8_798_208)),              mock.patch.object(dataset_storage.subprocess, "Popen") as mock_popen:
            with self.assertRaises(dataset_storage.TargetSpaceError):
                dataset_storage.run_storage_job(
                    "ds-margin-8m", "ssh-margin", "sync", str(self.tmp / "ssh_margin_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(ssh_cfg),
                    self.node_id, "ff2200000003", "admin",
                )
        mock_popen.assert_not_called()

        # 2. Internal `disk_group` ("win-c") MUST NEVER leak into POST 202 or GET /jobs/<id> `resources`,
        #    and partial `disk_group` across same-filesystem targets still merges into one opaque mutex!
        k_rep = self.jobs.dataset_storage.disk_resource_key(rep_target)
        k_cold = self.jobs.dataset_storage.disk_resource_key(cold_target)
        self.assertEqual(k_rep, k_cold)
        self.assertNotIn("win-c", k_rep)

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
                    "modes": ["sync"], "layout": "dataset_tar", "remote_dir": "/tmp/unused",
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

        # Verify HTTP submissions with partial disk_group collide in scheduler and never leak "win-c"!
        self._register_compact_dataset("ds-dg-1", version="20261224a", index_jid="dd1100000002")
        self._register_compact_dataset("ds-dg-2", version="20261224b", index_jid="dd1100000003")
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
        self.assertTrue(job_queue.reservation_conflicts(hrow1, hrow2))
        wait_for_job(self.jobs, h1["job"]["id"])
        wait_for_job(self.jobs, h2["job"]["id"])
        code, jst = self.cli("GET", f"/jobs/{h1['job']['id']}")
        self.assertEqual(code, 200, jst)
        self.assertNotIn("win-c", json.dumps(jst))

        # 3. Auto-sync worker-vs-submitter race: worker records `deferred_space` BEFORE `start()`
        #    returns -> submitter MUST NOT overwrite `deferred_space` with `started`!
        self.jobs.dataset_storage._targets[0]["auto_sync"] = False
        self._register_compact_dataset("ds-race-1", version="20261225", index_jid="cc1100000002")
        self.jobs.dataset_storage._targets[0]["auto_sync"] = True
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = self.floor_bytes
        cfg_hi = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg_hi["targets"][0]["min_free_bytes"] = self.floor_bytes
        self.config_path.write_text(json.dumps(cfg_hi), encoding="utf-8")

        def fake_start_worker_already_deferred(rid, tid, mode, **kw):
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

        cfg_hi["targets"][0]["min_free_bytes"] = 0
        self.config_path.write_text(json.dumps(cfg_hi), encoding="utf-8")
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = 0
        retried = self.jobs.dataset_storage.retry_deferred_auto_sync()
        race_out = next((o for o in retried if o["result_id"] == "ds-race-1"), None)
        self.assertIsNotNone(race_out, retried)
        self.assertEqual(race_out["status"], "started")
        self.assertEqual(wait_for_job(self.jobs, race_out["job_id"]).get("outcome"), "succeeded")


class DatasetColdSupersededDeleteTests(unittest.TestCase):
    """End-to-end fail-closed tests for deleting superseded dataset versions from cold `archive_frames` targets."""
    cli = DatasetStorageTests.cli
    _browser_page = DatasetStorageTests._browser_page
    request = DatasetStorageTests.request
    _raw_get = DatasetStorageTests._raw_get
    _raw_post = DatasetStorageTests._raw_post
    _approve_dataset = DatasetStorageTests._approve_dataset
    setUp = DatasetStorageTests.setUp

    def _register_shared_frame_dataset(self, rid, frames, *, index_jid, version="20261213", supersedes=None):
        """Register a compact archive dataset where each frame name always gets identical deterministic bytes."""
        manifest_frames = []
        total_bytes = 0
        for frame in frames:
            name = f"{CAPTURE[:8]}-{frame}"
            seed = sum(ord(ch) for ch in frame) % 200
            tiers = {}
            frame_json_tiers = {}
            for ti, (w, h) in enumerate(TIERS):
                rel_in_frame = f"{w}x{h}/tonemapped.png"
                arch_rel = f"frames/{name}/{rel_in_frame}"
                full = self.archive / arch_rel
                if full.is_file():
                    png_data = full.read_bytes()
                else:
                    png_data = make_png_bytes(w, h, (seed + 10, (40 * ti + 20) % 250, (seed * 3 + 50) % 250))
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
            fj = self.archive / "frames" / name / "frame.json"
            if not fj.is_file():
                fj.write_text(
                    json.dumps({"name": name, "frame": frame, "job": CAPTURE, "scene": "meadow", "tiers": frame_json_tiers}),
                    encoding="utf-8",
                )
            manifest_frames.append({"frame": frame, "job": CAPTURE, "scene": "meadow", "tiers": tiers})

        manifest_bytes = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "冷存测试集", "version": version, "game_id": "com.example.game",
            "pairing": "real", "scenes": ["meadow"], "jobs": [CAPTURE],
            "frames": manifest_frames, "size_bytes": total_bytes,
        }, ensure_ascii=False).encode("utf-8")
        mp = Path(self.jobs.path(index_jid, "out", f"{rid}-manifest.json"))
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_bytes(manifest_bytes)
        self.jobs._write_meta(index_jid, {"id": index_jid, "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
        payload = {
            "schema": "phonefarm/result@1", "result_id": rid, "title": "冷存测试集",
            "job_id": index_jid, "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": index_jid,
                         "path": f"{rid}-manifest.json"}],
            "dataset": {"name": "冷存测试集", "version": version, "pairing": "real",
                        "frames": len(manifest_frames), "scenes": 1, "size_bytes": total_bytes},
        }
        if supersedes:
            payload["supersedes"] = supersedes
        code, body = self.cli("POST", "/results", payload)
        self.assertEqual(code, 201, body)
        self._approve_dataset(rid, manifest_bytes)
        return total_bytes

    def _run_storage(self, rid, mode, target_id, *, confirm=False):
        body = {"target_id": target_id}
        if confirm:
            body["confirm_result_id"] = rid
        code, resp = self.cli("POST", f"/results/{rid}/storage/{mode}", body)
        self.assertEqual(code, 202, resp)
        done = wait_for_job(self.jobs, resp["job"]["id"])
        self.assertEqual(done.get("outcome"), "succeeded", done)
        return done

    @contextmanager
    def _claimed_cold_delete_job(self, rid, target_id, job_id, *, guarded_replacements, actor="admin", extra_resources=()):
        """Reserve and claim a real queue row + runner.lock + admin grant for direct worker tests."""
        target = self.jobs.dataset_storage._by_id[target_id]
        disk_key = self.jobs.dataset_storage.disk_resource_key(target)
        resources = sorted(set(
            [f"dataset-storage:{rid}:{target_id}", f"storage-write:{disk_key}"]
            + [f"dataset-storage-guard:{rep}" for rep in guarded_replacements]
            + list(extra_resources)
        ))
        spec = {
            "bin": "dataset_storage",
            "argv": ["--result-id", rid, "--target-id", target_id, "--mode", "delete", "--out", "@out"],
            "label": f"从{target['name']}删除数据集：{rid}",
            "device_access": "none",
            "resources": resources,
            "actor_id": actor,
        }
        row, created = self.jobs.dispatch.queue.reserve(
            f"test-cold-{job_id}", f"fp-{job_id}", spec, resources, job_id=job_id
        )
        self.assertTrue(created)
        self.jobs._read_root.mkdir(job_id)
        self.jobs._read_root.mkdir(job_id + "/in")
        self.jobs._read_root.mkdir(job_id + "/out")
        base = self.jobs.dispatch.base_meta(row)
        base.update(state="running", phase="running", pid=os.getpid())
        self.jobs._write_meta(job_id, base)
        lock_fd = job_runtime._acquire_runner_lock(self.jobs._read_root, job_id, create_atomic=True)
        try:
            self.jobs._read_root.publish_json_once(
                job_id + "/launch.json", {"command": ["dataset_storage"], "cwd": str(self.jobs.dir)}
            )
            self.jobs.dispatch.queue.set_state(job_id, "claimed")
            dataset_storage._record_cold_delete_grant(
                self.jobs.dataset_storage.db_path, job_id, rid, target_id, actor,
                guarded_replacements=guarded_replacements,
            )
            yield job_id
        finally:
            os.close(lock_fd)
            try:
                meta = self.jobs._read_meta(job_id)
                meta.update(state="finished", phase="finished", outcome="succeeded", exit=0)
                self.jobs._write_meta(job_id, meta)
            except (OSError, ValueError):
                pass
            self.jobs.dispatch.queue.set_state(
                job_id, "done",
                host_capacity_release={"at": time.time(), "basis": "original_process_group_completed"},
            )
            dataset_storage._consume_cold_delete_grant(self.jobs.dataset_storage.db_path, job_id)

    def test_cold_delete_preconditions_fail_closed_and_chain_shared_protection(self):
        # Chain: v1 [f0001, f0002] -> v2 [f0001, f0002, f0003] -> v3 [f0001, f0003] (active on center + replica)
        # Plus v_keep [f0001] synced to cold-share (must protect f0001 on cold when v1 & v2 are deleted!).
        # Plus v_active [f0004] moved to cold-share (not superseded -> must NEVER be deletable!).
        self._register_shared_frame_dataset("cd-v1", ["f0001", "f0002"], index_jid="111100000001", version="20261210")
        self._register_shared_frame_dataset("cd-v2", ["f0001", "f0002", "f0003"], index_jid="111100000002", version="20261212", supersedes=["cd-v1"])
        self._register_shared_frame_dataset("cd-v3", ["f0001", "f0003"], index_jid="111100000003", version="20261214", supersedes=["cd-v2"])
        self._register_shared_frame_dataset("cd-keep", ["f0001"], index_jid="111100000004", version="20261215")
        self._register_shared_frame_dataset("cd-active", ["f0004"], index_jid="111100000005", version="20261216")

        # Move v1, v2, active to cold-share; sync v_keep to cold-share.
        self._run_storage("cd-v1", "move", "cold-share", confirm=True)
        self._run_storage("cd-v2", "move", "cold-share", confirm=True)
        self._run_storage("cd-keep", "sync", "cold-share")
        self._run_storage("cd-active", "move", "cold-share", confirm=True)

        # Target-level /dataset-storage/targets exposes can_delete=True for cold-share.
        code, tlist = self.cli("GET", "/dataset-storage/targets")
        self.assertEqual(code, 200, tlist)
        cold_pub = next(t for t in tlist["targets"] if t["id"] == "cold-share")
        self.assertTrue(cold_pub["can_delete"])

        # 1. Fail-closed: non-admin agent -> 403; missing confirm -> 400; not on cold -> 409; not superseded -> 409.
        self.jobs.agents.create({"name": "cold-agent"})
        agent_tok = self.jobs.agents.issue_token("cold-agent")["token"]
        code, _, body = self._raw_post(
            "/results/cd-v1/storage/delete",
            body=json.dumps({"target_id": "cold-share", "confirm_result_id": "cd-v1"}).encode(),
            headers={"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 403, body)

        code, err = self.cli("POST", "/results/cd-v1/storage/delete", {"target_id": "cold-share"})
        self.assertEqual(code, 400, err)

        code, err = self.cli("POST", "/results/cd-v3/storage/delete",
                             {"target_id": "cold-share", "confirm_result_id": "cd-v3"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_delete_not_present")

        code, err = self.cli("POST", "/results/cd-active/storage/delete",
                             {"target_id": "cold-share", "confirm_result_id": "cd-active"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_delete_not_superseded")

        # 2. Fail-closed: cd-v3 (terminal replacement of cd-v1 & cd-v2) NOT YET synced to lan-replica -> 409!
        for rid in ("cd-v1", "cd-v2"):
            code, err = self.cli("POST", f"/results/{rid}/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": rid})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_replacement_unverified_replica")
            code, st = self.cli("GET", f"/results/{rid}/storage")
            self.assertEqual(code, 200, st)
            ct = next(t for t in st["targets"] if t["id"] == "cold-share")
            self.assertFalse(ct["can_delete"])
            self.assertIn("cd-v3", ct["delete_blocked_reason"] or "")

        # 3. Sync cd-v3 to lan-replica (verified!), then tamper 1 center file of cd-v3 -> 409 unverified center!
        self._run_storage("cd-v3", "sync", "lan-replica")
        f3_center = self.archive / "frames" / f"{CAPTURE[:8]}-f0003" / "8x4" / "tonemapped.png"
        saved_f3 = f3_center.read_bytes()
        f3_center.unlink()
        try:
            code, err = self.cli("POST", "/results/cd-v2/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "cd-v2"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_replacement_unverified_center")
        finally:
            f3_center.write_bytes(saved_f3)

        # 4. Fail-closed: multi-branch supersession requires ALL terminal replacements verified on center + replica.
        self._register_shared_frame_dataset("mb-old", ["f0005"], index_jid="111100000010", version="20261210")
        self._register_shared_frame_dataset("mb-a", ["f0005"], index_jid="111100000011", version="20261214a", supersedes=["mb-old"])
        self._register_shared_frame_dataset("mb-b", ["f0005"], index_jid="111100000012", version="20261214b", supersedes=["mb-old"])
        self._run_storage("mb-old", "move", "cold-share", confirm=True)
        self._run_storage("mb-a", "sync", "lan-replica")
        code, err = self.cli("POST", "/results/mb-old/storage/delete",
                             {"target_id": "cold-share", "confirm_result_id": "mb-old"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_delete_replacement_unverified_replica")
        self.assertIn("mb-b", err["error"])
        self._run_storage("mb-b", "sync", "lan-replica")
        self._run_storage("mb-old", "delete", "cold-share", confirm=True)
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0005").exists())
        self.assertTrue((self.archive / "frames" / f"{CAPTURE[:8]}-f0005" / "8x4" / "tonemapped.png").is_file())

        # 5. Fail-closed: supersession cycle rejected cleanly.
        self._register_shared_frame_dataset("cyc-a", ["f0006"], index_jid="111100000013", version="20261210")
        self._register_shared_frame_dataset("cyc-b", ["f0006"], index_jid="111100000014", version="20261211", supersedes=["cyc-a"])
        self._run_storage("cyc-a", "move", "cold-share", confirm=True)
        with self.jobs.results._db(True) as rdb:
            rdb.execute("INSERT OR IGNORE INTO supersessions VALUES (?,?,?)", ("cyc-a", "cyc-b", time.time()))
        code, err = self.cli("POST", "/results/cyc-a/storage/delete",
                             {"target_id": "cold-share", "confirm_result_id": "cyc-a"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_delete_replacement_invalid")
        with self.jobs.results._db(True) as rdb:
            rdb.execute("DELETE FROM supersessions WHERE result_id='cyc-a' AND superseded_id='cyc-b'")

        # 6. Fail-closed: when NO role="replica" target exists, cold delete is rejected.
        orig_targets = list(self.jobs.dataset_storage._targets)
        self.jobs.dataset_storage._targets = [t for t in orig_targets if t["role"] != "replica"]
        try:
            code, err = self.cli("POST", "/results/cd-v1/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "cd-v1"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_no_replica_target")
        finally:
            self.jobs.dataset_storage._targets = orig_targets

        # 6b. Fail-closed: non-cold archive_frames target (role="archive") returns 409 storage_delete_unsupported.
        arch_target = {
            "id": "arch-shared", "name": "共享归档", "role": "archive", "kind": "directory",
            "modes": ["sync"], "layout": "archive_frames", "path": str(self.cold_dir),
            "min_free_bytes": 0, "auto_sync": False,
        }
        self.jobs.dataset_storage._by_id["arch-shared"] = arch_target
        try:
            code, err = self.cli("POST", "/results/cd-v1/storage/delete",
                                 {"target_id": "arch-shared", "confirm_result_id": "cd-v1"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "storage_delete_unsupported")
        finally:
            self.jobs.dataset_storage._by_id.pop("arch-shared", None)

        # 7. Delete cd-v1 first: cd-v2 is STILL on cold-share -> ALL 4 files of cd-v1 MUST be protected!
        self._run_storage("cd-v1", "delete", "cold-share", confirm=True)
        self.assertFalse((self.cold_dir / "datasets" / "cd-v1").exists())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0001" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0002" / "8x4" / "tonemapped.png").is_file())
        code, st1 = self.cli("GET", "/results/cd-v1/storage")
        self.assertEqual(code, 200, st1)
        ct1 = next(t for t in st1["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct1["status"], "deleted")
        self.assertEqual(ct1["removed_target_files"], 0)
        self.assertEqual(ct1["protected_files"], 4)
        self.assertEqual(st1["history"][0]["mode"], "delete")
        self.assertEqual(st1["history"][0]["protected_files"], 4)

        # 8. Delete cd-v2 next: cd-v1 is deleted, cd-v3 is on center+replica (not cold), cd-keep holds f0001 on cold!
        #    -> f0002 and f0003 MUST be deleted from cold (including frame.json/empty dirs),
        #       while f0001 MUST remain intact on cold for cd-keep, and cd-v3 remains 100% intact on center + replica!
        self._run_storage("cd-v2", "delete", "cold-share", confirm=True)
        self.assertFalse((self.cold_dir / "datasets" / "cd-v2").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0002").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0003").exists())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0001" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0001" / "frame.json").is_file())
        code, st2 = self.cli("GET", "/results/cd-v2/storage")
        self.assertEqual(code, 200, st2)
        ct2 = next(t for t in st2["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct2["status"], "deleted")
        self.assertEqual(ct2["removed_target_files"], 4)
        self.assertGreater(ct2["removed_target_bytes"], 0)
        self.assertEqual(ct2["protected_files"], 2)
        # Verify cd-v3 still downloads cleanly from center!
        dl_code, _, dl_bytes = self._raw_get("/results/cd-v3/download", headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(dl_code, 200)
        self.assertGreater(len(dl_bytes), 0)

        # 9. Center-missing archive fallback protection: active dataset `fb-active` (NOT on cold, missing f0007 on center)
        #    MUST protect f0007 on cold when superseded `fb-old` ([f0007, f0008]) is deleted!
        self._register_shared_frame_dataset("fb-old", ["f0007", "f0008"], index_jid="111100000020", version="20261210")
        self._register_shared_frame_dataset("fb-rep", ["f0008"], index_jid="111100000021", version="20261214", supersedes=["fb-old"])
        self._register_shared_frame_dataset("fb-active", ["f0007"], index_jid="111100000022", version="20261215")
        self._run_storage("fb-old", "move", "cold-share", confirm=True)
        self._run_storage("fb-rep", "sync", "lan-replica")
        # Remove f0007 from center archive so fb-active depends on cold-share via open_archive_fallback!
        shutil.rmtree(self.archive / "frames" / f"{CAPTURE[:8]}-f0007")
        self._run_storage("fb-old", "delete", "cold-share", confirm=True)
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0008").exists())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0007" / "8x4" / "tonemapped.png").is_file())
        dl_fb, _, fb_tar = self._raw_get("/results/fb-active/download", headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(dl_fb, 200)
        self.assertGreater(len(fb_tar), 0)

    def test_cold_delete_fail_closed_manifest_unreadable_symlinks_unknown_dir_and_wrong_size(self):
        self._register_shared_frame_dataset("fc-old", ["f0010", "f0011"], index_jid="222200000001", version="20261210")
        self._register_shared_frame_dataset("fc-new", ["f0010"], index_jid="222200000002", version="20261214", supersedes=["fc-old"])
        self._register_shared_frame_dataset("fc-other", ["f0012"], index_jid="222200000003", version="20261215")
        self._run_storage("fc-old", "move", "cold-share", confirm=True)
        self._run_storage("fc-new", "sync", "lan-replica")

        f10_cold = self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0010" / "8x4" / "tonemapped.png"
        f11_cold = self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0011" / "8x4" / "tonemapped.png"
        saved_f10 = f10_cold.read_bytes()

        # 1. Unregistered directory under <cold>/datasets/mystery without frames.txt -> fails closed!
        mystery = self.cold_dir / "datasets" / "mystery-untracked"
        mystery.mkdir(parents=True)
        code, start = self.cli("POST", "/results/fc-old/storage/delete",
                               {"target_id": "cold-share", "confirm_result_id": "fc-old"})
        self.assertEqual(code, 202, start)
        done = wait_for_job(self.jobs, start["job"]["id"])
        self.assertEqual(done.get("outcome"), "failed", done)
        self.assertTrue(f10_cold.is_file())
        self.assertTrue(f11_cold.is_file())
        mystery.rmdir()

        # 2. Wrong-size file on cold -> fails closed at BOTH submit (409) and worker without unlinking!
        f10_cold.write_bytes(saved_f10 + b"corrupt")
        try:
            code, err = self.cli("POST", "/results/fc-old/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "fc-old"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_target_unverified")
            with self._claimed_cold_delete_job("fc-old", "cold-share", "ff2200000010", guarded_replacements=["fc-new"]):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage.run_storage_job(
                        "fc-old", "cold-share", "delete", str(self.tmp / "bad_size_out"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff2200000010", "admin",
                    )
            self.assertEqual(f10_cold.read_bytes(), saved_f10 + b"corrupt")
        finally:
            f10_cold.write_bytes(saved_f10)

        # 3. Symlink on cold -> fails closed at BOTH submit (409) and worker, NEVER touches target outside cold!
        outside = self.tmp / "outside_target.png"
        outside.write_bytes(saved_f10)
        f10_cold.unlink()
        os.symlink(outside, f10_cold)
        try:
            code, err = self.cli("POST", "/results/fc-old/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "fc-old"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_target_unverified")
            with self._claimed_cold_delete_job("fc-old", "cold-share", "ff2200000011", guarded_replacements=["fc-new"]):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage.run_storage_job(
                        "fc-old", "cold-share", "delete", str(self.tmp / "sym_out"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff2200000011", "admin",
                    )
            self.assertTrue(outside.is_file())
            self.assertTrue(f10_cold.is_symlink())
        finally:
            f10_cold.unlink()
            f10_cold.write_bytes(saved_f10)

        # 4. Unregistered directory WITH valid frames.txt listing f0010 -> protects f0010, deletes ONLY f0011!
        mystery.mkdir(parents=True)
        (mystery / "frames.txt").write_text(f"{CAPTURE[:8]}-f0010\n", encoding="utf-8")
        self._run_storage("fc-old", "delete", "cold-share", confirm=True)
        self.assertTrue(f10_cold.is_file())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0011").exists())
        shutil.rmtree(mystery)

        # 5. Another compact dataset's manifest is unreadable -> worker MUST fail closed with 0 files deleted
        #    and MUST keep the candidate's verified moved location intact!
        self._register_shared_frame_dataset("fc-old-2", ["f0013", "f0014"], index_jid="222200000004", version="20261210")
        self._register_shared_frame_dataset("fc-new-2", ["f0013"], index_jid="222200000005", version="20261214", supersedes=["fc-old-2"])
        self._run_storage("fc-old-2", "move", "cold-share", confirm=True)
        self._run_storage("fc-new-2", "sync", "lan-replica")
        f13_cold = self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0013" / "8x4" / "tonemapped.png"
        f14_cold = self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0014" / "8x4" / "tonemapped.png"
        other_mf = Path(self.jobs.path("222200000003", "out", "fc-other-manifest.json"))
        other_mf.unlink()
        code, start = self.cli("POST", "/results/fc-old-2/storage/delete",
                               {"target_id": "cold-share", "confirm_result_id": "fc-old-2"})
        self.assertEqual(code, 202, start)
        done = wait_for_job(self.jobs, start["job"]["id"])
        self.assertEqual(done.get("outcome"), "failed", done)
        self.assertTrue(f13_cold.is_file())
        self.assertTrue(f14_cold.is_file())
        code, st = self.cli("GET", "/results/fc-old-2/storage")
        ct = next(t for t in st["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct["status"], "moved")
        self.assertTrue(ct["verified"])
        self.assertEqual(st["history"][0]["mode"], "delete")
        self.assertEqual(st["history"][0]["status"], "failed")

    def test_cold_delete_worker_toctou_races_partial_eio_resume_and_low_space_unblock(self):
        # A. Worker-side TOCTOU: replica deleted between start() and worker run -> worker fails closed, 0 files deleted!
        self._register_shared_frame_dataset("rc-old", ["f0020", "f0021"], index_jid="333300000001", version="20261210")
        self._register_shared_frame_dataset("rc-new", ["f0020"], index_jid="333300000002", version="20261214", supersedes=["rc-old"])
        self._run_storage("rc-old", "move", "cold-share", confirm=True)
        self._run_storage("rc-new", "sync", "lan-replica")
        # Now delete rc-new from lan-replica, then invoke run_storage_job directly (simulating post-submit TOCTOU).
        self._run_storage("rc-new", "delete", "lan-replica", confirm=True)
        with self._claimed_cold_delete_job("rc-old", "cold-share", "aa3300000001", guarded_replacements=["rc-new"]):
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "rc-old", "cold-share", "delete", str(self.tmp / "toctou_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "aa3300000001", "admin",
                )
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0020" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0021" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "datasets" / "rc-old" / "frames.txt").is_file())

        # B. Mid-delete concurrent POST /results registering a new dataset relying on cold fallback for f0021!
        self._run_storage("rc-new", "sync", "lan-replica")
        # Prepare f0021 to be absent from center (it already was moved off center by rc-old move!),
        # and inject a concurrent HTTP registration of `rc-late` referencing f0021 right after f0020 is deleted!
        f21_bytes = (self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0021" / "8x4" / "tonemapped.png").stat().st_size
        f21_bytes2 = (self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0021" / "16x8" / "tonemapped.png").stat().st_size
        late_manifest = json.dumps({
            "schema": "hgamey/dataset-manifest@1", "dataset": "并发登记", "version": "20261216",
            "game_id": "com.example.game", "pairing": "real", "scenes": ["meadow"], "jobs": [CAPTURE],
            "frames": [{
                "frame": "f0021", "job": CAPTURE, "scene": "meadow",
                "tiers": {
                    "8x4": {"tonemapped": {"path": f"archive:frames/{CAPTURE[:8]}-f0021/8x4/tonemapped.png", "size": [8, 4], "bytes": f21_bytes, "sha256": "0" * 64}},
                    "16x8": {"tonemapped": {"path": f"archive:frames/{CAPTURE[:8]}-f0021/16x8/tonemapped.png", "size": [16, 8], "bytes": f21_bytes2, "sha256": "0" * 64}},
                },
            }],
            "size_bytes": f21_bytes + f21_bytes2,
        }).encode("utf-8")
        late_mp = Path(self.jobs.path("333300000003", "out", "rc-late-manifest.json"))
        late_mp.parent.mkdir(parents=True, exist_ok=True)
        late_mp.write_bytes(late_manifest)
        self.jobs._write_meta("333300000003", {"id": "333300000003", "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
        late_payload = {
            "schema": "phonefarm/result@1", "result_id": "rc-late", "title": "并发登记",
            "job_id": "333300000003", "labels": {"game_id": "com.example.game"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": "333300000003", "path": "rc-late-manifest.json"}],
            "dataset": {"name": "并发登记", "version": "20261216", "pairing": "real", "frames": 1, "scenes": 1, "size_bytes": f21_bytes + f21_bytes2},
        }
        orig_safe_comp = dataset_storage._safe_component
        registered_late = [False]

        def safe_comp_then_register(name, label="路径段"):
            if name == f"{CAPTURE[:8]}-f0021" and label == "帧目录名" and not registered_late[0]:
                # Runs right before frame 2 acquires RefCommitLock: commit a real HTTP POST /results!
                registered_late[0] = True
                reg_code, reg_body = self.cli("POST", "/results", late_payload)
                self.assertEqual(reg_code, 201, reg_body)
            return orig_safe_comp(name, label=label)

        with self._claimed_cold_delete_job("rc-old", "cold-share", "aa3300000002", guarded_replacements=["rc-new"]):
            with mock.patch.object(dataset_storage, "_safe_component", side_effect=safe_comp_then_register):
                rep = dataset_storage.run_storage_job(
                    "rc-old", "cold-share", "delete", str(self.tmp / "race_reg_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "aa3300000002", "admin",
                )
        self.assertTrue(registered_late[0])
        self.assertEqual(rep["removed_target_files"], 2)  # f0020 deleted
        self.assertEqual(rep["protected_files"], 2)       # f0021 dynamically protected!
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0020").exists())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0021" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0021" / "16x8" / "tonemapped.png").is_file())

        # C. Partial EIO mid-delete -> preserves datasets/<rid>/frames.txt, logs partial removed count, retry succeeds!
        self._register_shared_frame_dataset("eio-old", ["f0030", "f0031"], index_jid="333300000010", version="20261210")
        self._register_shared_frame_dataset("eio-new", ["f0030"], index_jid="333300000011", version="20261214", supersedes=["eio-old"])
        self._run_storage("eio-old", "move", "cold-share", confirm=True)
        self._run_storage("eio-new", "sync", "lan-replica")

        orig_unlink = os.unlink
        unlink_hits = [0]

        def flaky_unlink(path, *, dir_fd=None):
            if dir_fd is not None and path == "tonemapped.png":
                unlink_hits[0] += 1
                if unlink_hits[0] == 3:
                    raise OSError(errno.EIO, "simulated cold share I/O error")
            return orig_unlink(path, dir_fd=dir_fd)

        with self._claimed_cold_delete_job("eio-old", "cold-share", "aa3300000003", guarded_replacements=["eio-new"]):
            with mock.patch("dataset_storage.os.unlink", side_effect=flaky_unlink):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage.run_storage_job(
                        "eio-old", "cold-share", "delete", str(self.tmp / "eio_out1"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "aa3300000003", "admin",
                    )
        # Partial progress persisted, frames.txt still intact!
        self.assertTrue((self.cold_dir / "datasets" / "eio-old" / "frames.txt").is_file())
        code, st_mid = self.cli("GET", "/results/eio-old/storage")
        ct_mid = next(t for t in st_mid["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_mid["status"], "failed")
        self.assertEqual(ct_mid["mode"], "delete")
        self.assertEqual(ct_mid["removed_target_files"], 2)
        self.assertTrue(ct_mid["can_delete"])

        # D. Low-space unblock: even when target free_bytes == 0 < 60 GiB floor, retry cold delete SUCCEEDS!
        self.jobs.dataset_storage._by_id["cold-share"]["min_free_bytes"] = 60 << 30
        zero_probe = lambda target, **kw: {
            "ok": True, "free_bytes": 0, "total_bytes": 500 << 30,
            "min_free_bytes": target["min_free_bytes"], "below_floor": True,
            "checked_at": time.time(), "error": None,
        }
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=zero_probe):
            done_eio = self._run_storage("eio-old", "delete", "cold-share", confirm=True)
        self.assertIn("dataset-storage-guard:eio-new", done_eio.get("resources") or [])
        self.assertTrue(any(r.startswith("storage-write:disk-") for r in (done_eio.get("resources") or [])))
        self.assertFalse((self.cold_dir / "datasets" / "eio-old").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0030").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0031").exists())
        code, st_done = self.cli("GET", "/results/eio-old/storage")
        ct_done = next(t for t in st_done["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_done["status"], "deleted")
        self.assertEqual(ct_done["removed_target_files"], 2)  # remaining 2 files cleaned on resume

    def test_cold_delete_dashboard_ui_blocked_and_eligible_flow(self):
        self._register_shared_frame_dataset("ui-cold-old", ["f0040", "f0041"], index_jid="444400000001", version="20261210")
        self._register_shared_frame_dataset("ui-cold-new", ["f0040"], index_jid="444400000002", version="20261214", supersedes=["ui-cold-old"])
        self._run_storage("ui-cold-old", "move", "cold-share", confirm=True)

        # 1. Before ui-cold-new is synced to lan-replica: no stale banner, expanded card shows blocked reason & no delete btn.
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            page.locator('.ds-version[data-result="ui-cold-old"]').wait_for(state="visible", timeout=10000)
            # Wait for /datasets/storage to finish rendering #ds-storage-targets.
            page.locator("#ds-storage-targets").wait_for(state="visible", timeout=10000)
            self.assertEqual(page.locator("#ds-stale-replicas").count(), 0)

            old_row = page.locator('.ds-version[data-result="ui-cold-old"]')
            old_row.locator(".ds-open").click()
            page.click("#downloads-tab")
            old_detail = page.locator('#ds-drawer[data-result="ui-cold-old"]')
            old_detail.locator(".ds-cold-delete-blocked").wait_for(state="visible", timeout=10000)
            self.assertIn("ui-cold-new", old_detail.locator(".ds-cold-delete-blocked").inner_text())
            self.assertEqual(old_detail.locator("button", has_text="从冷存储删除").count(), 0)

            page.keyboard.press("Escape")
            # 2. Sync ui-cold-new to lan-replica -> reload page -> cold stale banner & delete button appear!
            self._run_storage("ui-cold-new", "sync", "lan-replica")
            page.reload()
            banner = page.locator("#ds-stale-replicas")
            banner.wait_for(state="visible", timeout=10000)
            self.assertIn("ui-cold-old", banner.inner_text())
            self.assertIn("冷存储", banner.inner_text())

            banner.locator("button", has_text="从冷存储删除").click()
            confirm_box = banner.locator(".ds-stale-confirm")
            confirm_box.wait_for(state="visible", timeout=5000)
            self.assertIn("共享的文件会自动保留", confirm_box.inner_text())
            confirm_box.locator("button", has_text="确认从冷存储删除").click()
            banner.wait_for(state="detached", timeout=30000)

            self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0040").exists())
            self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0041").exists())
            self.assertTrue((self.archive / "frames" / f"{CAPTURE[:8]}-f0040" / "8x4" / "tonemapped.png").is_file())

            # Expanded panel reflects deleted state + audit history.
            old_row = page.locator('.ds-version[data-result="ui-cold-old"]')
            old_row.locator(".ds-open").click()
            page.click("#downloads-tab")
            old_detail = page.locator('#ds-drawer[data-result="ui-cold-old"]')
            old_detail.get_by_text("冷存储 · 已从目标删除").wait_for(state="visible", timeout=10000)
            old_detail.locator(".ds-storage-history").wait_for(state="visible", timeout=10000)
            self.assertIn("删除 @ 冷存储", old_detail.locator(".ds-storage-history").inner_text())

    def test_cold_delete_review_regressions_live_replica_unmounted_cold_generic_jobs_and_non_dataset_mid(self):
        # 1. Live replica verification: removing replacement dir on replica while keeping SQLite synced row
        #    MUST block cold delete at BOTH submit (409) and worker, keeping cold files intact!
        self._register_shared_frame_dataset("rv-old", ["f0050", "f0051"], index_jid="555500000001", version="20261210")
        self._register_shared_frame_dataset("rv-new", ["f0050"], index_jid="555500000002", version="20261214", supersedes=["rv-old"])
        self._run_storage("rv-old", "move", "cold-share", confirm=True)
        self._run_storage("rv-new", "sync", "lan-replica")
        shutil.rmtree(self.replica_dir / "rv-new")
        code, err = self.cli("POST", "/results/rv-old/storage/delete",
                             {"target_id": "cold-share", "confirm_result_id": "rv-old"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_delete_replacement_unverified_replica")
        with self._claimed_cold_delete_job("rv-old", "cold-share", "ff5500000001", guarded_replacements=["rv-new"]):
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "rv-old", "cold-share", "delete", str(self.tmp / "rv_rep_lost"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff5500000001", "admin",
                )
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0051" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "datasets" / "rv-old" / "frames.txt").is_file())

        # Also verify ssh_tar live verification helper (POSIX & PowerShell: ok, missing file, non-zero exit, timeout).
        rep_ds = dataset_storage.dataset_download.Dataset(self.jobs.results, "rv-new")
        expected_map = dataset_storage._expected_dataset_tar_map(rep_ds)
        valid_stdout = "".join(f"{sz}\t{rel}\n" for rel, sz in expected_map.items())
        for shell_kind in ("posix", "powershell"):
            ssh_t = {
                "id": "ssh-rep", "name": "远端副本", "role": "replica", "kind": "ssh_tar",
                "layout": "dataset_tar", "modes": ["sync"], "verify_shell": shell_kind,
                "remote_dir": "D:/Datasets" if shell_kind == "powershell" else "/srv/datasets",
                "ssh": {"destination": "user@198.51.100.20"},
            }
            with mock.patch.object(dataset_storage, "_target_availability", return_value=(True, None)):
                with mock.patch.object(dataset_storage.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=valid_stdout, stderr="")):
                    ok, msg = dataset_storage._verify_replica_live(rep_ds, ssh_t)
                    self.assertTrue(ok, msg)
                with mock.patch.object(dataset_storage.subprocess, "run", return_value=mock.Mock(returncode=3, stdout="", stderr="missing")):
                    ok, msg = dataset_storage._verify_replica_live(rep_ds, ssh_t)
                    self.assertFalse(ok)
                    self.assertNotIn("198.51.100.20", msg or "")
                partial_stdout = "\n".join(valid_stdout.splitlines()[1:]) + "\n"
                with mock.patch.object(dataset_storage.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=partial_stdout, stderr="")):
                    ok, _ = dataset_storage._verify_replica_live(rep_ds, ssh_t)
                    self.assertFalse(ok)
                with mock.patch.object(dataset_storage.subprocess, "run", side_effect=dataset_storage.subprocess.TimeoutExpired("ssh", 5)):
                    ok, msg = dataset_storage._verify_replica_live(rep_ds, ssh_t)
                    self.assertFalse(ok)
                    self.assertIn("超时", msg or "")

        # Restore rv-new on lan-replica for the remaining tests.
        self._run_storage("rv-new", "sync", "lan-replica")

        # 2. Unmounted / empty cold mountpoint MUST NEVER be marked `deleted, verified=true`!
        real_cold_backup = self.tmp / "cold-real-backup"
        self.cold_dir.rename(real_cold_backup)
        self.cold_dir.mkdir()
        try:
            code, err = self.cli("POST", "/results/rv-old/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "rv-old"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_target_unverified")
            with self._claimed_cold_delete_job("rv-old", "cold-share", "ff5500000002", guarded_replacements=["rv-new"]):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage.run_storage_job(
                        "rv-old", "cold-share", "delete", str(self.tmp / "rv_unmounted"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff5500000002", "admin",
                    )
            code, st = self.cli("GET", "/results/rv-old/storage")
            ct = next(t for t in st["targets"] if t["id"] == "cold-share")
            self.assertEqual(ct["status"], "moved")
            self.assertTrue(ct["verified"])
            self.assertFalse(ct["can_delete"])
        finally:
            shutil.rmtree(self.cold_dir)
            real_cold_backup.rename(self.cold_dir)

        # Partial EIO resume also refuses if cold volume is swapped (even with a fake copied frames.txt + empty frames/).
        orig_unlink = os.unlink
        hits = [0]

        def eio_on_third(path, *, dir_fd=None):
            if dir_fd is not None and path == "tonemapped.png":
                hits[0] += 1
                if hits[0] == 3:
                    raise OSError(errno.EIO, "simulated EIO")
            return orig_unlink(path, dir_fd=dir_fd)

        with self._claimed_cold_delete_job("rv-old", "cold-share", "ff5500000003", guarded_replacements=["rv-new"]):
            with mock.patch("dataset_storage.os.unlink", side_effect=eio_on_third):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage.run_storage_job(
                        "rv-old", "cold-share", "delete", str(self.tmp / "rv_eio"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff5500000003", "admin",
                    )
        saved_marker = (self.cold_dir / "datasets" / "rv-old" / "frames.txt").read_bytes()
        self.cold_dir.rename(real_cold_backup)
        self.cold_dir.mkdir()
        (self.cold_dir / "frames").mkdir()
        (self.cold_dir / "datasets" / "rv-old").mkdir(parents=True)
        (self.cold_dir / "datasets" / "rv-old" / "frames.txt").write_bytes(saved_marker)
        try:
            code, err = self.cli("POST", "/results/rv-old/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "rv-old"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_target_unverified")
            code, st = self.cli("GET", "/results/rv-old/storage")
            ct = next(t for t in st["targets"] if t["id"] == "cold-share")
            self.assertEqual(ct["status"], "failed")
        finally:
            shutil.rmtree(self.cold_dir)
            real_cold_backup.rename(self.cold_dir)
        # Once original volume is back, resume finishes cleanly!
        self._run_storage("rv-old", "delete", "cold-share", confirm=True)
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0051").exists())

        # 3. Generic job submission endpoints & ungranted worker MUST reject dataset_storage!
        self._register_shared_frame_dataset("gj-old", ["f0052"], index_jid="555500000010", version="20261210")
        self._register_shared_frame_dataset("gj-new", ["f0052"], index_jid="555500000011", version="20261214", supersedes=["gj-old"])
        self._run_storage("gj-old", "move", "cold-share", confirm=True)
        self._run_storage("gj-new", "sync", "lan-replica")

        forged_spec = {
            "bin": "dataset_storage",
            "argv": ["--result-id", "gj-old", "--target-id", "cold-share", "--mode", "delete", "--out", "@out"],
            "device_access": "none",
        }
        self.jobs.agents.create({"name": "unpriv-agent"})
        agent_tok = self.jobs.agents.issue_token("unpriv-agent")["token"]
        # POST /jobs with agent token -> 403
        c_ag, _, b_ag = self._raw_post(
            "/jobs", body=b"",
            headers={"Authorization": f"Bearer {agent_tok}", "X-Job": json.dumps(forged_spec)},
        )
        self.assertEqual(c_ag, 403, b_ag)
        self.assertEqual(json.loads(b_ag)["code"], "internal_bin_forbidden")
        # POST /jobs with admin token (bypassing confirmation) -> 403
        c_ad, _, b_ad = self._raw_post(
            "/jobs", body=b"",
            headers={"Authorization": f"Bearer {core.ADMIN}", "X-Job": json.dumps(forged_spec)},
        )
        self.assertEqual(c_ad, 403, b_ad)
        self.assertEqual(json.loads(b_ad)["code"], "internal_bin_forbidden")
        # POST /dash/api/jobs with view + steer cookies -> 403
        c_dash, _, b_dash = self._raw_post(
            "/dash/api/jobs", body=json.dumps(forged_spec).encode(),
            headers={
                "Cookie": f"{self.view_cookie}; {self.steer_cookie}",
                "X-HG": "1",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(c_dash, 403, b_dash)
        self.assertEqual(json.loads(b_dash)["code"], "internal_bin_forbidden")
        # Direct Jobs.start without internal=True -> ValueError
        with self.assertRaises(ValueError):
            self.jobs.start(forged_spec, b"")
        # Direct worker run_storage_job without admin grant row -> StorageError, files untouched!
        with self.assertRaises(dataset_storage.StorageError):
            dataset_storage.run_storage_job(
                "gj-old", "cold-share", "delete", str(self.tmp / "ungranted_out"),
                self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                self.node_id, "ff5500000099", "admin",
            )
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0052" / "8x4" / "tonemapped.png").is_file())

        # 4. Non-dataset intermediate node in supersession chain (old_ds -> plain_result -> synced_ds) MUST be rejected!
        self._register_shared_frame_dataset("nd-old", ["f0053", "f0054"], index_jid="555500000020", version="20261210")
        self._run_storage("nd-old", "move", "cold-share", confirm=True)
        # Register a plain non-dataset measurement result superseding nd-old.
        Path(self.jobs.path("555500000021", "out")).mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta("555500000021", {"id": "555500000021", "bin": "custom", "argv": ["eval"], "started": 1, "exit": 0})
        code, mid_res = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "nd-plain-mid", "title": "普通测量结果",
            "job_id": "555500000021", "labels": {"game_id": "com.example.game"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": [], "supersedes": ["nd-old"],
        })
        self.assertEqual(code, 201, mid_res)
        # Register a real dataset superseding nd-plain-mid, and sync it to lan-replica!
        self._register_shared_frame_dataset("nd-new", ["f0053"], index_jid="555500000022", version="20261214", supersedes=["nd-plain-mid"])
        self._run_storage("nd-new", "sync", "lan-replica")
        # Attempting to delete nd-old MUST fail closed because intermediate node nd-plain-mid is not a dataset!
        code, err = self.cli("POST", "/results/nd-old/storage/delete",
                             {"target_id": "cold-share", "confirm_result_id": "nd-old"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_delete_replacement_invalid")
        self.assertIn("nd-plain-mid", err["error"])
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0054" / "8x4" / "tonemapped.png").is_file())

    def test_cold_delete_round2_regressions_guard_change_sigint_cancel_and_final_audit_error(self):
        # 1. Replacement supersession changes after queueing -> worker holds only old guard (g2-rep-a),
        #    MUST fail closed before deleting any frame; re-submit acquires new guard (g2-rep-b) and succeeds.
        self._register_shared_frame_dataset("g2-old", ["f0060", "f0061"], index_jid="666600000001", version="20261210")
        self._register_shared_frame_dataset("g2-rep-a", ["f0060"], index_jid="666600000002", version="20261212", supersedes=["g2-old"])
        self._run_storage("g2-old", "move", "cold-share", confirm=True)
        self._run_storage("g2-rep-a", "sync", "lan-replica")

        ready_flag = self.tmp / "blocker_ready"
        release_flag = self.tmp / "blocker_release"
        blocker_code = "\n".join([
            "import pathlib, time",
            f"pathlib.Path({str(ready_flag)!r}).write_text('1', encoding='utf-8')",
            "deadline = time.monotonic() + 30.0",
            f"while not pathlib.Path({str(release_flag)!r}).exists() and time.monotonic() < deadline:",
            "    time.sleep(0.05)",
        ])
        blocker_spec = {
            "bin": "fixture",
            "argv": ["-c", blocker_code],
            "device_access": "none",
            "resources": ["dataset-storage-guard:g2-rep-a"],
        }
        code_blk, _, body_blk = self._raw_post(
            "/jobs", body=b"",
            headers={"Authorization": f"Bearer {core.ADMIN}", "X-Job": json.dumps(blocker_spec)},
        )
        self.assertEqual(code_blk, 200, body_blk)
        blocker_jid = json.loads(body_blk)["id"]
        deadline = time.monotonic() + 10.0
        while not ready_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready_flag.exists(), "blocker job failed to start")

        try:
            code, start = self.cli("POST", "/results/g2-old/storage/delete",
                                   {"target_id": "cold-share", "confirm_result_id": "g2-old"})
            self.assertEqual(code, 202, start)
            del_jid = start["job"]["id"]
            self.assertIn("dataset-storage-guard:g2-rep-a", start["job"].get("resources") or [])
            self.assertNotIn("dataset-storage-guard:g2-rep-b", start["job"].get("resources") or [])

            # While cold delete is queued holding ONLY guard(g2-rep-a), register g2-rep-b superseding g2-rep-a and sync it!
            self._register_shared_frame_dataset(
                "g2-rep-b", ["f0060"], index_jid="666600000003", version="20261214", supersedes=["g2-rep-a"]
            )
            self._run_storage("g2-rep-b", "sync", "lan-replica")
        finally:
            release_flag.write_text("go", encoding="utf-8")

        wait_for_job(self.jobs, blocker_jid)
        done_unguarded = wait_for_job(self.jobs, del_jid)
        self.assertEqual(done_unguarded.get("outcome"), "failed", done_unguarded)
        # ZERO frames deleted and cold moved state preserved!
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0060" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0061" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "datasets" / "g2-old" / "frames.txt").is_file())
        code, st_u = self.cli("GET", "/results/g2-old/storage")
        ct_u = next(t for t in st_u["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_u["status"], "moved")
        self.assertTrue(ct_u["verified"])
        # Re-submitting acquires dataset-storage-guard:g2-rep-b and completes cleanly!
        done_guarded = self._run_storage("g2-old", "delete", "cold-share", confirm=True)
        self.assertIn("dataset-storage-guard:g2-rep-b", done_guarded.get("resources") or [])
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0061").exists())

        # Mid-delete supersession change (between frame 1 and frame 2) also stops before frame 2!
        self._register_shared_frame_dataset("g2m-old", ["f0062", "f0063"], index_jid="666600000004", version="20261210")
        self._register_shared_frame_dataset("g2m-rep-a", ["f0062"], index_jid="666600000005", version="20261212", supersedes=["g2m-old"])
        self._run_storage("g2m-old", "move", "cold-share", confirm=True)
        self._run_storage("g2m-rep-a", "sync", "lan-replica")
        self._register_shared_frame_dataset("g2m-rep-b", ["f0062"], index_jid="666600000006", version="20261214")
        self._run_storage("g2m-rep-b", "sync", "lan-replica")
        orig_sc = dataset_storage._safe_component
        switched = [False]

        def supersede_before_frame2(name, label="路径段"):
            if (
                name == f"{CAPTURE[:8]}-f0063"
                and label == "帧目录名"
                and not (self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0062").exists()
                and not switched[0]
            ):
                switched[0] = True
                sc_code, sc_body = self.cli("POST", "/results/g2m-rep-b/supersedes", {"supersedes": ["g2m-rep-a"]})
                self.assertEqual(sc_code, 200, sc_body)
            return orig_sc(name, label=label)

        with self._claimed_cold_delete_job("g2m-old", "cold-share", "ff6600000001", guarded_replacements=["g2m-rep-a"]):
            with mock.patch.object(dataset_storage, "_safe_component", side_effect=supersede_before_frame2):
                with self.assertRaises(dataset_storage.StorageError) as ctx_g2m:
                    dataset_storage.run_storage_job(
                        "g2m-old", "cold-share", "delete", str(self.tmp / "g2m_out"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff6600000001", "admin",
                    )
        self.assertIn("g2m-rep-b", str(ctx_g2m.exception))
        self.assertIn("队列保护资源", str(ctx_g2m.exception))
        self.assertTrue(switched[0])
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0062").exists())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0063" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "datasets" / "g2m-old" / "frames.txt").is_file())
        done_g2m = self._run_storage("g2m-old", "delete", "cold-share", confirm=True)
        self.assertIn("dataset-storage-guard:g2m-rep-b", done_g2m.get("resources") or [])
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0063").exists())

        # 2. Real subprocess SIGINT after deleting frame 1 -> exits -SIGINT (cancelled), persists partial
        #    progress + same-volume resume state, and HTTP retry finishes cleanly!
        self._register_shared_frame_dataset("sig-old", ["f0070", "f0071"], index_jid="666600000010", version="20261210")
        self._register_shared_frame_dataset("sig-new", ["f0070"], index_jid="666600000011", version="20261214", supersedes=["sig-old"])
        self._run_storage("sig-old", "move", "cold-share", confirm=True)
        self._run_storage("sig-new", "sync", "lan-replica")

        sig_ready = self.tmp / "sigint_ready"
        node_dir = str(Path(dataset_storage.__file__).resolve().parent)
        sig_script = "\n".join([
            "import os, pathlib, sys, time",
            f"sys.path.insert(0, {node_dir!r})",
            "import dataset_storage",
            "orig_unlink = os.unlink",
            "hits = [0]",
            "def hook_unlink(path, *, dir_fd=None):",
            "    res = orig_unlink(path, dir_fd=dir_fd)",
            "    if dir_fd is not None and path == 'tonemapped.png':",
            "        hits[0] += 1",
            "        if hits[0] == 2:",
            f"            pathlib.Path({str(sig_ready)!r}).write_text('ready', encoding='utf-8')",
            "            time.sleep(30)",
            "    return res",
            "dataset_storage.os.unlink = hook_unlink",
            f"dataset_storage._main(['--result-id', 'sig-old', '--target-id', 'cold-share', '--mode', 'delete', '--out', {str(self.tmp / 'sig_out')!r}])",
        ])
        env = {
            **os.environ,
            "HG_DATA_ROOT": str(self.jobs.data_root),
            "HG_JOBS_DIR": str(self.jobs.dir),
            "HG_DATASET_ARCHIVE": str(self.archive),
            "HG_DATASET_STORAGE_CONFIG": str(self.config_path),
            "PF_NODE_ID": self.node_id,
            "PF_JOB_ID": "ff6600000010",
            "PF_JOB_ACTOR": "admin",
        }
        with self._claimed_cold_delete_job("sig-old", "cold-share", "ff6600000010", guarded_replacements=["sig-new"]):
            proc = subprocess.Popen([sys.executable, "-c", sig_script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 15.0
                while not sig_ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(sig_ready.exists(), f"worker never reached frame 1 pause: rc={proc.poll()} err={proc.stderr.read() if proc.poll() is not None else ''}")
                proc.send_signal(signal.SIGINT)
                stdout, stderr = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        self.assertEqual(proc.returncode, -signal.SIGINT, f"expected -SIGINT, got {proc.returncode}: {stdout} {stderr}")
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0070" / "8x4" / "tonemapped.png").exists())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0071" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "datasets" / "sig-old" / "frames.txt").is_file())
        code, st_sig = self.cli("GET", "/results/sig-old/storage")
        ct_sig = next(t for t in st_sig["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_sig["status"], "failed")
        self.assertEqual(ct_sig["mode"], "delete")
        self.assertEqual(ct_sig["removed_target_files"], 2)
        self.assertTrue(ct_sig["can_delete"])
        # Normal HTTP retry resumes and completes cleanly!
        self._run_storage("sig-old", "delete", "cold-share", confirm=True)
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0070").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0071").exists())
        self.assertFalse((self.cold_dir / "datasets" / "sig-old").exists())
        code, st_sig_done = self.cli("GET", "/results/sig-old/storage")
        ct_sig_done = next(t for t in st_sig_done["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_sig_done["status"], "deleted")
        self.assertTrue(ct_sig_done["verified"])

        # 3. SQLite error on final `deleted` audit write AFTER all files + frames.txt are removed ->
        #    swapped/empty mountpoint STILL fails closed (409), while same-volume HTTP retry settles cleanly!
        self._register_shared_frame_dataset("fa-old", ["f0080", "f0081"], index_jid="666600000020", version="20261210")
        self._register_shared_frame_dataset("fa-new", ["f0080"], index_jid="666600000021", version="20261214", supersedes=["fa-old"])
        self._run_storage("fa-old", "move", "cold-share", confirm=True)
        self._run_storage("fa-new", "sync", "lan-replica")

        orig_record = dataset_storage._record_storage_result
        failed_once = [False]

        def fail_deleted_once(db_path, record, *, insert_op=True):
            if record.get("status") == "deleted" and not failed_once[0]:
                failed_once[0] = True
                raise sqlite3.OperationalError("simulated final audit write error")
            return orig_record(db_path, record, insert_op=insert_op)

        with self._claimed_cold_delete_job("fa-old", "cold-share", "ff6600000020", guarded_replacements=["fa-new"]):
            with mock.patch.object(dataset_storage, "_record_storage_result", side_effect=fail_deleted_once):
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage.run_storage_job(
                        "fa-old", "cold-share", "delete", str(self.tmp / "fa_out1"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff6600000020", "admin",
                    )
        self.assertTrue(failed_once[0])
        self.assertFalse((self.cold_dir / "datasets" / "fa-old" / "frames.txt").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0080").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0081").exists())
        rm = dataset_storage._load_cold_delete_resume(self.jobs.dataset_storage.db_path, "fa-old", "cold-share")
        self.assertIsNotNone(rm)
        self.assertEqual(rm["phase"], "finalize_audit")

        # Swapped empty cold dir (both without frames/ and with a fresh empty frames/) MUST STILL return 409!
        cold_backup = self.tmp / "cold-fa-backup"
        self.cold_dir.rename(cold_backup)
        self.cold_dir.mkdir()
        try:
            code, err = self.cli("POST", "/results/fa-old/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "fa-old"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_target_unverified")

            (self.cold_dir / "frames").mkdir()
            code, err = self.cli("POST", "/results/fa-old/storage/delete",
                                 {"target_id": "cold-share", "confirm_result_id": "fa-old"})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_delete_target_unverified")
        finally:
            shutil.rmtree(self.cold_dir)
            cold_backup.rename(self.cold_dir)

        # Same volume is back -> GET shows can_delete=True and HTTP retry settles cleanly to deleted, verified=True!
        code, st_fa_pre = self.cli("GET", "/results/fa-old/storage")
        ct_fa_pre = next(t for t in st_fa_pre["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_fa_pre["status"], "failed")
        self.assertTrue(ct_fa_pre["can_delete"])

        self._run_storage("fa-old", "delete", "cold-share", confirm=True)
        code, st_fa_done = self.cli("GET", "/results/fa-old/storage")
        ct_fa_done = next(t for t in st_fa_done["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_fa_done["status"], "deleted")
        self.assertTrue(ct_fa_done["verified"])
        self.assertEqual(ct_fa_done["removed_target_files"], 4)
        self.assertGreater(ct_fa_done["removed_target_bytes"], 0)
        self.assertIsNone(dataset_storage._load_cold_delete_resume(self.jobs.dataset_storage.db_path, "fa-old", "cold-share"))

        # Also verify persistent SQLite failure after removing_marker checkpoint (when BOTH final audit AND
        # cleanup error writes fail): write-ahead removing_marker still lets same-volume retry settle cleanly!
        self._register_shared_frame_dataset("fa2-old", ["f0082"], index_jid="666600000022", version="20261210")
        self._register_shared_frame_dataset("fa2-new", ["f0082"], index_jid="666600000023", version="20261214", supersedes=["fa2-old"])
        self._run_storage("fa2-old", "move", "cold-share", confirm=True)
        self._run_storage("fa2-new", "sync", "lan-replica")
        orig_save = dataset_storage._save_cold_delete_resume

        def fail_finalize_save(db_path, rid, target_id, payload):
            if payload.get("phase") == "finalize_audit":
                raise sqlite3.OperationalError("sqlite still down")
            return orig_save(db_path, rid, target_id, payload)

        def fail_all_record(db_path, record, *, insert_op=True):
            raise sqlite3.OperationalError("sqlite still down")

        with self._claimed_cold_delete_job("fa2-old", "cold-share", "ff6600000021", guarded_replacements=["fa2-new"]):
            with mock.patch.object(dataset_storage, "_save_cold_delete_resume", side_effect=fail_finalize_save):
                with mock.patch.object(dataset_storage, "_record_storage_result", side_effect=fail_all_record):
                    with self.assertRaises(dataset_storage.StorageError):
                        dataset_storage.run_storage_job(
                            "fa2-old", "cold-share", "delete", str(self.tmp / "fa2_out1"),
                            self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                            self.node_id, "ff6600000021", "admin",
                        )
        rm2 = dataset_storage._load_cold_delete_resume(self.jobs.dataset_storage.db_path, "fa2-old", "cold-share")
        self.assertIsNotNone(rm2)
        self.assertEqual(rm2["phase"], "removing_marker")
        self._run_storage("fa2-old", "delete", "cold-share", confirm=True)
        code, st_fa2 = self.cli("GET", "/results/fa2-old/storage")
        ct_fa2 = next(t for t in st_fa2["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_fa2["status"], "deleted")
        self.assertTrue(ct_fa2["verified"])
        self.assertEqual(ct_fa2["removed_target_files"], 2)

    def test_cold_delete_round3_regressions_missing_queue_row_and_report_enospc(self):
        # 1. Grant WITHOUT a claimed queue row (or with only a queued/non-claimed row) MUST fail closed
        #    before deleting a single file; real claimed queue row blocks concurrent HTTP replica delete!
        self._register_shared_frame_dataset("nq-old", ["f0090", "f0091"], index_jid="777700000001", version="20261210")
        self._register_shared_frame_dataset("nq-new", ["f0090"], index_jid="777700000002", version="20261214", supersedes=["nq-old"])
        self._run_storage("nq-old", "move", "cold-share", confirm=True)
        self._run_storage("nq-new", "sync", "lan-replica")

        # 1a. Grant row only (no row in .queue.sqlite3) -> refuses!
        dataset_storage._record_cold_delete_grant(
            self.jobs.dataset_storage.db_path, "ff7700000001", "nq-old", "cold-share", "admin",
            guarded_replacements=["nq-new"],
        )
        try:
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "nq-old", "cold-share", "delete", str(self.tmp / "nq_no_row"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff7700000001", "admin",
                )
        finally:
            dataset_storage._consume_cold_delete_grant(self.jobs.dataset_storage.db_path, "ff7700000001")
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0090" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0091" / "8x4" / "tonemapped.png").is_file())
        self.assertTrue((self.cold_dir / "datasets" / "nq-old" / "frames.txt").is_file())

        # 1b. Queue row exists but is NOT claimed (state='queued') -> refuses!
        target = self.jobs.dataset_storage._by_id["cold-share"]
        disk_key = self.jobs.dataset_storage.disk_resource_key(target)
        q_resources = [
            "dataset-storage:nq-old:cold-share",
            f"storage-write:{disk_key}",
            "dataset-storage-guard:nq-new",
        ]
        q_spec = {
            "bin": "dataset_storage",
            "argv": ["--result-id", "nq-old", "--target-id", "cold-share", "--mode", "delete", "--out", "@out"],
            "device_access": "none",
            "resources": q_resources,
            "actor_id": "admin",
        }
        self.jobs.dispatch.queue.reserve("test-nq-queued", "fp-nq-queued", q_spec, q_resources, job_id="ff7700000002")
        self.jobs.dispatch.queue.set_state("ff7700000002", "queued")
        dataset_storage._record_cold_delete_grant(
            self.jobs.dataset_storage.db_path, "ff7700000002", "nq-old", "cold-share", "admin",
            guarded_replacements=["nq-new"],
        )
        try:
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "nq-old", "cold-share", "delete", str(self.tmp / "nq_queued_row"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff7700000002", "admin",
                )
        finally:
            self.jobs.dispatch.queue.set_state(
                "ff7700000002", "done", host_capacity_release={"at": time.time(), "basis": "not_started"}
            )
            dataset_storage._consume_cold_delete_grant(self.jobs.dataset_storage.db_path, "ff7700000002")
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0091" / "8x4" / "tonemapped.png").is_file())

        # 1c. With a real claimed queue row holding dataset-storage-guard:nq-new, a concurrent HTTP
        #     replica delete on nq-new is held in `queued` state until the cold delete completes!
        rep_del_jid = None
        with self._claimed_cold_delete_job("nq-old", "cold-share", "ff7700000003", guarded_replacements=["nq-new"]):
            code_rd, resp_rd = self.cli(
                "POST", "/results/nq-new/storage/delete",
                {"target_id": "lan-replica", "confirm_result_id": "nq-new"},
            )
            self.assertEqual(code_rd, 202, resp_rd)
            rep_del_jid = resp_rd["job"]["id"]
            # Give dispatcher time to try claiming: replica delete MUST stay queued while guard is held!
            time.sleep(0.4)
            q_rep = self.jobs.dispatch.queue.get(rep_del_jid)
            self.assertEqual(q_rep["state"], "queued", q_rep)
            self.assertTrue((self.replica_dir / "nq-new").is_dir())
            # And our cold delete also fails closed when a replacement replica delete is queued!
            with self.assertRaises(dataset_storage.StorageError) as ctx_busy:
                dataset_storage.run_storage_job(
                    "nq-old", "cold-share", "delete", str(self.tmp / "nq_claimed_out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                    self.node_id, "ff7700000003", "admin",
                )
            self.assertIn("nq-new", str(ctx_busy.exception))
            self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0091" / "8x4" / "tonemapped.png").is_file())
        # Once claimed cold delete releases guard, the queued replica delete runs and succeeds while nq-old stays intact!
        done_rd = wait_for_job(self.jobs, rep_del_jid)
        self.assertEqual(done_rd.get("outcome"), "succeeded", done_rd)
        self.assertTrue((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0091" / "8x4" / "tonemapped.png").is_file())

        # 2. Post-commit storage-report.json ENOSPC MUST keep committed `deleted/verified` status and counts,
        #    and MUST NOT overwrite location to `failed` or append a 0-count failed audit row!
        self._register_shared_frame_dataset("rp-old", ["f0092", "f0093"], index_jid="777700000010", version="20261210")
        self._register_shared_frame_dataset("rp-new", ["f0092"], index_jid="777700000011", version="20261214", supersedes=["rp-old"])
        self._run_storage("rp-old", "move", "cold-share", confirm=True)
        self._run_storage("rp-new", "sync", "lan-replica")

        orig_write_text = Path.write_text

        def enospc_on_report(path_obj, data, *args, **kwargs):
            if path_obj.name == "storage-report.json":
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_write_text(path_obj, data, *args, **kwargs)

        with self._claimed_cold_delete_job("rp-old", "cold-share", "ff7700000010", guarded_replacements=["rp-new"]):
            with mock.patch.object(Path, "write_text", autospec=True, side_effect=enospc_on_report):
                with self.assertRaises(OSError) as ctx_enospc:
                    dataset_storage.run_storage_job(
                        "rp-old", "cold-share", "delete", str(self.tmp / "rp_enospc_out"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive), str(self.config_path),
                        self.node_id, "ff7700000010", "admin",
                    )
        self.assertEqual(ctx_enospc.exception.errno, errno.ENOSPC)
        self.assertFalse((self.cold_dir / "datasets" / "rp-old").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0092").exists())
        self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f0093").exists())
        code, st_rp = self.cli("GET", "/results/rp-old/storage")
        self.assertEqual(code, 200, st_rp)
        ct_rp = next(t for t in st_rp["targets"] if t["id"] == "cold-share")
        self.assertEqual(ct_rp["status"], "deleted")
        self.assertTrue(ct_rp["verified"])
        self.assertEqual(ct_rp["removed_target_files"], 4)
        self.assertGreater(ct_rp["removed_target_bytes"], 0)
        self.assertIsNone(ct_rp["error"])
        # Audit history latest entry MUST be the committed `deleted` op (no bogus 0-count failed row)!
        self.assertEqual(st_rp["history"][0]["mode"], "delete")
        self.assertEqual(st_rp["history"][0]["status"], "deleted")
        self.assertEqual(st_rp["history"][0]["removed_target_files"], 4)
        self.assertIsNone(dataset_storage._load_cold_delete_resume(self.jobs.dataset_storage.db_path, "rp-old", "cold-share"))

    def test_repacked_version_protects_shared_exr_on_center_move_and_cold_delete(self):
        """When an active repacked version (`*-v2`) shares `archive:frames/...` EXR channels with a
        superseded old compact version and stores only its rewritten `tonemapped.png` under
        `archive:repack/<v2>/frames/...`, moving or deleting the superseded old version on center OR
        cold storage MUST protect every shared EXR while cleanly removing old broken tonemapped PNGs."""

        def register_repack_pair(old_rid, new_rid, frame_tag, idx_old, idx_new, *, old_on_cold_only=False):
            name = f"{CAPTURE[:8]}-{frame_tag}"
            base_old = self.cold_dir if old_on_cold_only else self.archive
            old_tiers = {}
            new_tiers = {}
            old_total = 0
            new_total = 0
            for tname in ("8x4", "16x8"):
                old_tm_rel = f"frames/{name}/{tname}/tonemapped.png"
                new_tm_rel = f"repack/{new_rid}/frames/{name}/{tname}/tonemapped.png"
                exr_rel = f"frames/{name}/{tname}/lit_hdr.exr"

                old_tm_data = f"old-rgba-a0-{old_rid}-{tname}".encode()
                new_tm_data = f"new-rgb-{new_rid}-{tname}".encode()
                exr_data = f"shared-exr-{frame_tag}-{tname}".encode()

                p_old_tm = base_old / old_tm_rel
                p_old_tm.parent.mkdir(parents=True, exist_ok=True)
                p_old_tm.write_bytes(old_tm_data)

                p_exr = base_old / exr_rel
                p_exr.write_bytes(exr_data)

                p_new_tm = self.archive / new_tm_rel
                p_new_tm.parent.mkdir(parents=True, exist_ok=True)
                p_new_tm.write_bytes(new_tm_data)

                old_total += len(old_tm_data) + len(exr_data)
                new_total += len(new_tm_data) + len(exr_data)
                old_tiers[tname] = {
                    "tonemapped": {"path": f"archive:{old_tm_rel}", "bytes": len(old_tm_data),
                                   "sha256": hashlib.sha256(old_tm_data).hexdigest(), "format": "PNG 8 位 RGBA"},
                    "lit_hdr": {"path": f"archive:{exr_rel}", "bytes": len(exr_data),
                                "sha256": hashlib.sha256(exr_data).hexdigest(), "format": "OpenEXR ZIP"},
                }
                new_tiers[tname] = {
                    "tonemapped": {"path": f"archive:{new_tm_rel}", "bytes": len(new_tm_data),
                                   "sha256": hashlib.sha256(new_tm_data).hexdigest(), "format": "PNG 8 位 RGB",
                                   "alpha_omitted_constant": 0},
                    "lit_hdr": {"path": f"archive:{exr_rel}", "bytes": len(exr_data),
                                "sha256": hashlib.sha256(exr_data).hexdigest(), "format": "OpenEXR ZIP"},
                }

            for rid, idx_jid, tiers_doc, total, sup in [
                (old_rid, idx_old, old_tiers, old_total, None),
                (new_rid, idx_new, new_tiers, new_total, old_rid),
            ]:
                m_doc = {
                    "schema": "hgamey/dataset-manifest@1",
                    "dataset": rid,
                    "version": "20261216",
                    "game_id": "com.example.game",
                    "pairing": "real",
                    "scenes": ["lake"],
                    "frames": [{"job": CAPTURE, "frame": frame_tag, "scene": "lake", "tiers": tiers_doc}],
                    "size_bytes": total,
                }
                jdir = Path(self.jobs.dir) / idx_jid
                (jdir / "out").mkdir(parents=True, exist_ok=True)
                (jdir / "meta.json").write_text(json.dumps({"id": idx_jid, "state": "finished", "outcome": "succeeded"}))
                (jdir / "out" / "dataset-manifest.json").write_text(json.dumps(m_doc, indent=2))
                res = {
                    "schema": "phonefarm/result@1",
                    "result_id": rid,
                    "title": rid,
                    "job_id": idx_jid,
                    "labels": {"game_id": "com.example.game", "game_version": "1.0", "device": "TEST"},
                    "origin": {"observed_at": 1797321940},
                    "outcome": "unknown",
                    "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": idx_jid, "path": "dataset-manifest.json"}],
                    "metrics": [],
                    "claims": [rid],
                    "limitations": [],
                    "dataset": {"name": rid, "version": "20261216", "pairing": "real", "purpose": "test",
                                "frames": 1, "scenes": 1, "size_bytes": total},
                }
                if sup:
                    res["supersedes"] = sup
                code, reg = self.cli("POST", f"/results?expected_node_id={self.node_id}", res)
                self.assertEqual(code, 201, reg)
                self._approve_dataset(rid)
            return name

        # --- Guardrail A & B: both rk-old & rk-v2 start on center ---
        name_a = register_repack_pair("rk-old", "rk-v2", "f8001", "888800000001", "888800000002")
        # Move rk-old to cold while rk-v2 is still on center:
        # old tonemapped.png is removed from center, shared lit_hdr.exr MUST stay on center!
        self._run_storage("rk-old", "move", "cold-share", confirm=True)
        for tname in ("8x4", "16x8"):
            self.assertFalse((self.archive / "frames" / name_a / tname / "tonemapped.png").exists())
            self.assertTrue((self.archive / "frames" / name_a / tname / "lit_hdr.exr").is_file())
            self.assertTrue((self.archive / "repack" / "rk-v2" / "frames" / name_a / tname / "tonemapped.png").is_file())
        code, vr = self.cli("GET", "/results/rk-v2/storage/verify-read")
        self.assertEqual(code, 200, vr)
        self.assertTrue(vr["ok"], vr)

        # Sync rk-v2 to lan-replica AND to cold-share (keeping rk-v2 on center so cold-delete preconditions pass),
        # then delete superseded rk-old from cold: old tonemapped.png removed, shared EXR & rk-v2 repack PNG protected!
        self._run_storage("rk-v2", "sync", "lan-replica")
        self._run_storage("rk-v2", "sync", "cold-share")
        self._run_storage("rk-old", "delete", "cold-share", confirm=True)
        for tname in ("8x4", "16x8"):
            self.assertFalse((self.cold_dir / "frames" / name_a / tname / "tonemapped.png").exists())
            self.assertTrue((self.cold_dir / "frames" / name_a / tname / "lit_hdr.exr").is_file())
            self.assertTrue((self.cold_dir / "repack" / "rk-v2" / "frames" / name_a / tname / "tonemapped.png").is_file())

        # Now move rk-v2 itself off center to cold-share: its exclusive repack/ files are removed from center
        # and verify-read succeeds cleanly from cold-share!
        self._run_storage("rk-v2", "move", "cold-share", confirm=True)
        for tname in ("8x4", "16x8"):
            self.assertFalse((self.archive / "repack" / "rk-v2" / "frames" / name_a / tname / "tonemapped.png").exists())
            self.assertTrue((self.cold_dir / "repack" / "rk-v2" / "frames" / name_a / tname / "tonemapped.png").is_file())
            self.assertTrue((self.cold_dir / "frames" / name_a / tname / "lit_hdr.exr").is_file())
        code, vr2 = self.cli("GET", "/results/rk-v2/storage/verify-read")
        self.assertEqual(code, 200, vr2)
        self.assertTrue(vr2["ok"], vr2)

        # --- Guardrail C: cold delete of rk2-old while another dataset (rk2-fallback-v2, NOT present on cold)
        #     relies on cold EXRs via open_archive_fallback (center_ok=False) ---
        name_b = register_repack_pair("rk2-old", "rk2-fallback-v2", "f8002", "888800000003", "888800000004")
        # Separate complete replacement for rk2-old on center + lan-replica so cold delete precondition passes
        self._register_shared_frame_dataset("rk2-rep", ["f8099"], index_jid="888800000005", version="20261217", supersedes=["rk2-old"])
        self._run_storage("rk2-old", "move", "cold-share", confirm=True)
        # Simulate center EXRs already absent for rk2-fallback-v2 (like cold-moved novice-lake repacked into v2):
        for tname in ("8x4", "16x8"):
            (self.archive / "frames" / name_b / tname / "lit_hdr.exr").unlink()
        self._run_storage("rk2-rep", "sync", "lan-replica")
        # Also remove rk2-fallback-v2's supersedes link? No: cold delete checks ALL direct replacements of rk2-old;
        # so verify cold-delete FAILS CLOSED while rk2-fallback-v2 is incomplete on center!
        code_blocked, resp_blocked = self.cli(
            "POST", "/results/rk2-old/storage/delete",
            {"target_id": "cold-share", "confirm_result_id": "rk2-old"},
        )
        self.assertEqual(code_blocked, 409, resp_blocked)
        self.assertEqual(resp_blocked["code"], "cold_delete_replacement_unverified_center")
        # Directly verify _protected_cold_items protects shared EXRs (not old tonemapped.png) for rk2-fallback-v2:
        root_fd, _ = dataset_storage._open_cold_target_root(str(self.cold_dir), "cold-share")
        try:
            prot_rels, _ = dataset_storage._protected_cold_items(
                self.jobs.dataset_storage.results, self.jobs.dataset_storage.db_path,
                next(t for t in self.jobs.dataset_storage._targets if t["id"] == "cold-share"),
                "rk2-old", self.jobs.dir, str(self.archive), active_jobs=[], root_fd=root_fd,
            )
        finally:
            os.close(root_fd)
        for tname in ("8x4", "16x8"):
            self.assertIn(f"frames/{name_b}/{tname}/lit_hdr.exr", prot_rels)
            self.assertNotIn(f"frames/{name_b}/{tname}/tonemapped.png", prot_rels)
        code, vr4 = self.cli("GET", "/results/rk2-fallback-v2/storage/verify-read")
        self.assertEqual(code, 200, vr4)
        self.assertTrue(vr4["ok"], vr4)

        # --- Guardrail D: syncing cold-backed rk2-fallback-v2 (center=partial, EXRs only on cold)
        #     to lan-replica succeeds transparently via archive fallback, and fails closed if a cold file is missing ---
        code_st, st_fb = self.cli("GET", "/results/rk2-fallback-v2/storage")
        self.assertEqual(code_st, 200, st_fb)
        self.assertEqual(st_fb["center"]["status"], "partial")
        rep_entry = next(t for t in st_fb["targets"] if t["id"] == "lan-replica")
        self.assertTrue(rep_entry["can_sync"], rep_entry)
        self._run_storage("rk2-fallback-v2", "sync", "lan-replica")
        for tname in ("8x4", "16x8"):
            self.assertTrue((self.replica_dir / "rk2-fallback-v2" / name_b / tname / "tonemapped.png").is_file())
            self.assertTrue((self.replica_dir / "rk2-fallback-v2" / name_b / tname / "lit_hdr.exr").is_file())
        # Remove one cold EXR and verify sync fails closed with 409 dataset_source_incomplete:
        missing_exr = self.cold_dir / "frames" / name_b / "8x4" / "lit_hdr.exr"
        saved_bytes = missing_exr.read_bytes()
        try:
            missing_exr.unlink()
            code_fail, resp_fail = self.cli("POST", "/results/rk2-fallback-v2/storage/sync", {"target_id": "lan-replica"})
            self.assertEqual(code_fail, 409, resp_fail)
            self.assertEqual(resp_fail["code"], "dataset_source_incomplete")
        finally:
            missing_exr.write_bytes(saved_bytes)

    def test_move_unlocks_frames_from_retired_cold_deleted_superseded_predecessors(self):
        # Add a second cold target `cold-new` so we can verify moving a current dataset to a new cold target
        # is NOT deadlocked by superseded predecessors that were already verified-deleted on `cold-share`.
        cold_new_dir = self.tmp / "cold-new"
        cold_new_dir.mkdir(parents=True)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["targets"].append({
            "id": "cold-new", "name": "新冷存储", "role": "cold", "kind": "directory",
            "modes": ["sync", "move"], "layout": "archive_frames", "path": str(cold_new_dir),
            "disk_group": "cold-new-disk", "min_free_bytes": 0,
        })
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.jobs.dataset_storage._targets = dataset_storage.load_storage_config(str(self.config_path))
        self.jobs.dataset_storage._by_id = {t["id"]: t for t in self.jobs.dataset_storage._targets}

        # Linear supersession chain: ret-v1 -> ret-v2 -> ret-cur sharing frame f9101.
        self._register_shared_frame_dataset("ret-v1", ["f9101", "f9102"], index_jid="910000000001", version="20261210")
        self._register_shared_frame_dataset("ret-v2", ["f9101", "f9103"], index_jid="910000000002", version="20261212", supersedes=["ret-v1"])
        self._register_shared_frame_dataset("ret-cur", ["f9101"], index_jid="910000000003", version="20261214", supersedes=["ret-v2"])

        # Before ret-v1/ret-v2 are cold-deleted, moving ret-cur to cold-new MUST protect f9101 (fail-closed).
        est_before = self.jobs.dataset_storage.estimate_move_release("cold-new", refresh=True)["ret-cur"]
        self.assertEqual(est_before["release_bytes"], 0, est_before)
        self.assertEqual(est_before["blocking_datasets"], ["ret-v1", "ret-v2"])

        # Mark ONLY ret-v1 as verified cold-deleted on cold-share; ret-v2 is NOT cold-deleted yet -> still blocked by ret-v2!
        now = time.time()
        dataset_storage._record_storage_result(self.jobs.dataset_storage.db_path, {
            "result_id": "ret-v1", "target_id": "cold-share", "target_name": "冷存储",
            "target_role": "cold", "status": "deleted", "mode": "delete", "verified": True,
            "verified_at": now, "actual_files": 0, "expected_files": 0, "actual_bytes": 0, "expected_bytes": 0,
            "job_id": "910000000091", "removed_source_files": 0, "removed_source_bytes": 0,
            "protected_files": 0, "removed_target_files": 1, "removed_target_bytes": 1,
            "error": None, "updated_at": now, "actor": "admin",
        })
        est_half = self.jobs.dataset_storage.estimate_move_release("cold-new", refresh=True)["ret-cur"]
        self.assertEqual(est_half["release_bytes"], 0, est_half)
        self.assertEqual(est_half["blocking_datasets"], ["ret-v2"])

        # Unverified cold delete (verified=0) on ret-v2 must STILL fail closed!
        dataset_storage._record_storage_result(self.jobs.dataset_storage.db_path, {
            "result_id": "ret-v2", "target_id": "cold-share", "target_name": "冷存储",
            "target_role": "cold", "status": "deleted", "mode": "delete", "verified": False,
            "verified_at": None, "actual_files": 0, "expected_files": 0, "actual_bytes": 0, "expected_bytes": 0,
            "job_id": "910000000092", "removed_source_files": 0, "removed_source_bytes": 0,
            "protected_files": 0, "removed_target_files": 0, "removed_target_bytes": 0,
            "error": "interrupted", "updated_at": now, "actor": "admin",
        })
        est_unver = self.jobs.dataset_storage.estimate_move_release("cold-new", refresh=True)["ret-cur"]
        self.assertEqual(est_unver["release_bytes"], 0, est_unver)
        self.assertEqual(est_unver["blocking_datasets"], ["ret-v2"])

        # Now mark ret-v2 as verified cold-deleted as well (and remove its culled unique frame f9103 so ret-v2 is partial,
        # matching real center state where ret-v2 can never be moved to cold-new).
        dataset_storage._record_storage_result(self.jobs.dataset_storage.db_path, {
            "result_id": "ret-v2", "target_id": "cold-share", "target_name": "冷存储",
            "target_role": "cold", "status": "deleted", "mode": "delete", "verified": True,
            "verified_at": now, "actual_files": 0, "expected_files": 0, "actual_bytes": 0, "expected_bytes": 0,
            "job_id": "910000000093", "removed_source_files": 0, "removed_source_bytes": 0,
            "protected_files": 0, "removed_target_files": 1, "removed_target_bytes": 1,
            "error": None, "updated_at": now, "actor": "admin",
        })
        shutil.rmtree(self.archive / "frames" / f"{CAPTURE[:8]}-f9103")

        # Both estimate_move_release AND actual move to cold-new now unlock ret-cur and free 100% of f9101 on center!
        est_unlocked = self.jobs.dataset_storage.estimate_move_release("cold-new", refresh=True)["ret-cur"]
        self.assertGreater(est_unlocked["release_bytes"], 0, est_unlocked)
        self.assertEqual(est_unlocked["blocking_datasets"], [], est_unlocked)

        done = self._run_storage("ret-cur", "move", "cold-new", confirm=True)
        rep = json.loads((Path(self.jobs.dir) / done["id"] / "out" / "storage-report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["protected_files"], 0, rep)
        self.assertEqual(rep["removed_source_bytes"], est_unlocked["release_bytes"], rep)
        self.assertFalse((self.archive / "frames" / f"{CAPTURE[:8]}-f9101").exists())
        code, vr = self.cli("GET", "/results/ret-cur/storage/verify-read")
        self.assertEqual(code, 200, vr)
        self.assertTrue(vr["ok"], vr)

        # Branching supersession guardrail: ret-br-old (verified cold-deleted) -> ret-br-a AND ret-br-b sharing f9104.
        # Moving ret-br-a while ret-br-b is still un-moved MUST fail closed and protect f9104!
        self._register_shared_frame_dataset("ret-br-old", ["f9104"], index_jid="910000000004", version="20261210")
        self._register_shared_frame_dataset("ret-br-a", ["f9104"], index_jid="910000000005", version="20261214", supersedes=["ret-br-old"])
        self._register_shared_frame_dataset("ret-br-b", ["f9104"], index_jid="910000000006", version="20261214b", supersedes=["ret-br-old"])
        dataset_storage._record_storage_result(self.jobs.dataset_storage.db_path, {
            "result_id": "ret-br-old", "target_id": "cold-share", "target_name": "冷存储",
            "target_role": "cold", "status": "deleted", "mode": "delete", "verified": True,
            "verified_at": now, "actual_files": 0, "expected_files": 0, "actual_bytes": 0, "expected_bytes": 0,
            "job_id": "910000000094", "removed_source_files": 0, "removed_source_bytes": 0,
            "protected_files": 0, "removed_target_files": 1, "removed_target_bytes": 1,
            "error": None, "updated_at": now, "actor": "admin",
        })
        est_br_a = self.jobs.dataset_storage.estimate_move_release("cold-new", refresh=True)["ret-br-a"]
        self.assertEqual(est_br_a["release_bytes"], 0, est_br_a)
        self.assertIn("ret-br-b", est_br_a["blocking_datasets"])
        self.assertIn("ret-br-old", est_br_a["blocking_datasets"])
        self._run_storage("ret-br-a", "move", "cold-new", confirm=True)
        self.assertTrue((self.archive / "frames" / f"{CAPTURE[:8]}-f9104").is_dir())
        # Moving ret-br-b now covers both terminal replacements -> f9104 is cleanly released!
        done_b = self._run_storage("ret-br-b", "move", "cold-new", confirm=True)
        rep_b = json.loads((Path(self.jobs.dir) / done_b["id"] / "out" / "storage-report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_b["protected_files"], 0, rep_b)
        self.assertGreater(rep_b["removed_source_bytes"], 0, rep_b)
        self.assertFalse((self.archive / "frames" / f"{CAPTURE[:8]}-f9104").exists())

    def test_cold_to_cold_handoff_delete_fail_closed_and_shared_frame_protection(self):
        # Configure two cold directory/archive_frames targets with distinct disk_groups.
        cold_new_dir = self.tmp / "cold-new-handoff"
        cold_new_dir.mkdir(parents=True)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        for t in cfg["targets"]:
            if t["id"] == "cold-share":
                t["disk_group"] = "old-cold-disk"
        cfg["targets"].insert(0, {
            "id": "cold-new", "name": "10T 新冷存储", "role": "cold", "kind": "directory",
            "modes": ["sync", "move"], "layout": "archive_frames", "path": str(cold_new_dir),
            "disk_group": "new-cold-disk", "min_free_bytes": 0,
        })
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.jobs.dataset_storage._targets = dataset_storage.load_storage_config(str(self.config_path))
        self.jobs.dataset_storage._by_id = {t["id"]: t for t in self.jobs.dataset_storage._targets}

        real_stat = os.stat
        cold_new_str = str(cold_new_dir)

        def fake_disjoint_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if isinstance(path, (str, os.PathLike)) and str(path).startswith(cold_new_str):
                # Distinct st_dev simulating a separate mounted volume/SMB share for cold-new.
                return os.stat_result((
                    st.st_mode, st.st_ino, st.st_dev + 99999, st.st_nlink,
                    st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                ))
            return st

        # 1. Non-superseded current dataset moved to cold-share (no replica copy!).
        self._register_shared_frame_dataset("hh-cur", ["f9201"], index_jid="920000000001", version="20261215")
        self._run_storage("hh-cur", "move", "cold-share", confirm=True)
        self.assertFalse((self.archive / "frames" / f"{CAPTURE[:8]}-f9201").exists())

        # Before syncing to cold-new, deleting from cold-share MUST fail closed (cold_delete_not_superseded).
        code, err = self.cli("POST", "/results/hh-cur/storage/delete", {"target_id": "cold-share", "confirm_result_id": "hh-cur"})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_delete_not_superseded")

        # Sync hh-cur from cold-share -> cold-new via archive fallback.
        self._run_storage("hh-cur", "sync", "cold-new")
        self.assertTrue((cold_new_dir / "datasets" / "hh-cur" / "frames.txt").is_file())

        # 2. Same physical st_dev (unpatched os.stat -> both tempdirs on same FS) MUST fail closed even with distinct disk_group!
        code_same_dev, err_same_dev = self.cli(
            "POST", "/results/hh-cur/storage/delete", {"target_id": "cold-share", "confirm_result_id": "hh-cur"}
        )
        self.assertEqual(code_same_dev, 409, err_same_dev)
        self.assertEqual(err_same_dev["code"], "cold_delete_not_superseded")

        # 3. With disjoint st_dev, test fail-closed fault injections BEFORE allowing delete:
        cold_new_file = next((cold_new_dir / "frames" / f"{CAPTURE[:8]}-f9201").rglob("*.png"))
        saved_png = cold_new_file.read_bytes()
        with mock.patch.object(dataset_storage.os, "stat", side_effect=fake_disjoint_stat):
            # 3a. Same disk_group must fail closed even when st_dev differs!
            orig_dg = self.jobs.dataset_storage._by_id["cold-new"]["disk_group"]
            try:
                self.jobs.dataset_storage._by_id["cold-new"]["disk_group"] = "old-cold-disk"
                code_dg, err_dg = self.cli(
                    "POST", "/results/hh-cur/storage/delete", {"target_id": "cold-share", "confirm_result_id": "hh-cur"}
                )
                self.assertEqual(code_dg, 409, err_dg)
            finally:
                self.jobs.dataset_storage._by_id["cold-new"]["disk_group"] = orig_dg

            # 3b. Missing file on cold-new (stale SQLite verified=1) -> live check fails closed!
            cold_new_file.unlink()
            try:
                code_miss, err_miss = self.cli(
                    "POST", "/results/hh-cur/storage/delete", {"target_id": "cold-share", "confirm_result_id": "hh-cur"}
                )
                self.assertEqual(code_miss, 409, err_miss)
            finally:
                cold_new_file.write_bytes(saved_png)

            # 3c. Symlink on cold-new -> live check fails closed!
            symlink_target = self.tmp / "outside_png.bin"
            symlink_target.write_bytes(saved_png)
            cold_new_file.unlink()
            os.symlink(symlink_target, cold_new_file)
            try:
                code_sym, err_sym = self.cli(
                    "POST", "/results/hh-cur/storage/delete", {"target_id": "cold-share", "confirm_result_id": "hh-cur"}
                )
                self.assertEqual(code_sym, 409, err_sym)
            finally:
                cold_new_file.unlink()
                cold_new_file.write_bytes(saved_png)

            # 3d. Active delete job on cold-new -> fails closed!
            pre_busy = dataset_storage._evaluate_cold_delete_preconditions(
                self.jobs.results, self.jobs.dataset_storage.db_path, self.jobs.dataset_storage._targets,
                self.jobs.dataset_storage._by_id["cold-share"], "hh-cur", self.jobs.dir, str(self.archive),
                active_jobs=[{"job_id": "deadbeef0001", "result_id": "other-ds", "target_id": "cold-new", "mode": "delete"}],
                strict_disk=True, verify_cold_disk=True, verify_replica_live=True,
            )
            self.assertFalse(pre_busy["eligible"], pre_busy)

            # 3e. Forged queue row missing cold-delete-lock:cold-new -> _held_cold_delete_guards strips handoff guard and worker aborts!
            with self._claimed_cold_delete_job(
                "hh-cur", "cold-share", "920000000081",
                guarded_replacements=["handoff:cold-new"],
                extra_resources=["dataset-storage:hh-cur:cold-new"],  # missing cold-delete-lock:cold-new!
            ) as forged_jid:
                with self.assertRaises(dataset_storage.StorageError):
                    dataset_storage.run_storage_job(
                        "hh-cur", "cold-share", "delete",
                        str(Path(self.jobs.dir) / forged_jid / "out"),
                        self.jobs.data_root, self.jobs.dir, str(self.archive),
                        str(self.config_path), self.jobs.node_id, forged_jid, "admin",
                    )
            self.assertTrue((self.cold_dir / "datasets" / "hh-cur" / "frames.txt").is_file())

            # 4. Positive handoff delete: status() reports eligible, worker with proper queue locks deletes cold-share cleanly!
            code_st, st_doc = self.cli("GET", "/results/hh-cur/storage")
            self.assertEqual(code_st, 200, st_doc)
            cs_entry = next(t for t in st_doc["targets"] if t["id"] == "cold-share")
            self.assertTrue(cs_entry["delete_eligible"], cs_entry)

            with self._claimed_cold_delete_job(
                "hh-cur", "cold-share", "920000000082",
                guarded_replacements=["handoff:cold-new"],
                extra_resources=[
                    "cold-delete-lock:cold-share",
                    "cold-delete-lock:cold-new",
                    "dataset-storage:hh-cur:cold-new",
                ],
            ) as jid_ok:
                rep_ok = dataset_storage.run_storage_job(
                    "hh-cur", "cold-share", "delete",
                    str(Path(self.jobs.dir) / jid_ok / "out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive),
                    str(self.config_path), self.jobs.node_id, jid_ok, "admin",
                )
            self.assertEqual(rep_ok["status"], "deleted", rep_ok)
            self.assertEqual(rep_ok["handoff_cold_target"], "cold-new", rep_ok)
            self.assertGreater(rep_ok["removed_target_files"], 0, rep_ok)
            self.assertFalse((self.cold_dir / "datasets" / "hh-cur" / "frames.txt").exists())
            self.assertFalse((self.cold_dir / "frames" / f"{CAPTURE[:8]}-f9201").exists())

            # Dataset stays 100% readable via cold-new fallback, and deleting from cold-new is DENIED (never lose last copy)!
            code_vr, vr_ok = self.cli("GET", "/results/hh-cur/storage/verify-read")
            self.assertEqual(code_vr, 200, vr_ok)
            self.assertTrue(vr_ok["ok"], vr_ok)
            code_last, err_last = self.cli(
                "POST", "/results/hh-cur/storage/delete", {"target_id": "cold-new", "confirm_result_id": "hh-cur"}
            )
            self.assertEqual(code_last, 409, err_last)
            self.assertEqual(err_last["code"], "cold_delete_not_superseded")

            # 5. Shared-frame protection with a partial replacement (hh-old -> hh-v2):
            #    hh-old is on cold-share, hh-v2 is partial on center (repack PNG on center, shared EXR on cold-share).
            #    Sync ONLY hh-old to cold-new -> deleting hh-old from cold-share MUST keep shared EXR on cold-share!
            exr_bytes = b"EXR-HANDOFF-SHARED" * 16
            png_old = b"PNG-OLD-RGBA-A0" * 8
            png_new = b"PNG-NEW-RGB-ONLY" * 8
            f9202 = f"{CAPTURE[:8]}-f9202"
            for rel, payload in (
                (f"frames/{f9202}/8x4/lit_hdr.exr", exr_bytes),
                (f"frames/{f9202}/8x4/tonemapped.png", png_old),
                (f"repack/hh-v2/frames/{f9202}/8x4/tonemapped.png", png_new),
            ):
                p = self.archive / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(payload)
            (self.archive / "frames" / f9202 / "frame.json").write_text('{"frame":"f9202"}\n', encoding="utf-8")

            def _reg_one(rid, png_rel, png_data, jid_str, supersedes=None):
                doc = {
                    "schema": "hgamey/dataset-manifest@1", "dataset": rid, "version": "20261222",
                    "game_id": "com.example.game", "pairing": "real", "scenes": ["s1"], "jobs": [CAPTURE],
                    "frames": [{"frame": "f9202", "job": CAPTURE, "scene": "s1", "tiers": {"8x4": {
                        "lit_hdr": {"path": f"archive:frames/{f9202}/8x4/lit_hdr.exr", "size": [8, 4], "format": "EXR",
                                    "bytes": len(exr_bytes), "sha256": hashlib.sha256(exr_bytes).hexdigest()},
                        "tonemapped": {"path": f"archive:{png_rel}", "size": [8, 4], "format": "PNG",
                                       "bytes": len(png_data), "sha256": hashlib.sha256(png_data).hexdigest()},
                    }}}],
                    "size_bytes": len(exr_bytes) + len(png_data),
                }
                jdir = Path(self.jobs.dir) / jid_str
                (jdir / "out").mkdir(parents=True, exist_ok=True)
                (jdir / "out" / "dataset-manifest.json").write_text(json.dumps(doc), encoding="utf-8")
                self.jobs._write_meta(jid_str, {
                    "id": jid_str, "bin": "fixture", "argv": [], "started": 1.0, "ended": 2.0,
                    "state": "finished", "phase": "finished", "outcome": "succeeded", "exit": 0,
                })
                payload_req = {
                    "schema": "phonefarm/result@1", "result_id": rid, "title": rid, "job_id": jid_str,
                    "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
                    "dataset": {"name": rid, "version": "20261222", "pairing": "real"},
                    "sources": [{"kind": "job_output", "name": "dataset-manifest", "job_id": jid_str, "path": "dataset-manifest.json"}],
                }
                if supersedes:
                    payload_req["supersedes"] = supersedes
                c_r, r_r = self.cli("POST", "/results", payload_req)
                self.assertEqual(c_r, 201, r_r)

            _reg_one("hh-old", f"frames/{f9202}/8x4/tonemapped.png", png_old, "920000000002")
            _reg_one("hh-v2", f"repack/hh-v2/frames/{f9202}/8x4/tonemapped.png", png_new, "920000000003", supersedes=["hh-old"])
            self._run_storage("hh-old", "move", "cold-share", confirm=True)
            # Remove center EXR so hh-v2 is partial (depends on cold fallback for EXR).
            (self.archive / "frames" / f9202 / "8x4" / "lit_hdr.exr").unlink()
            self._run_storage("hh-old", "sync", "cold-new")

            # Before hh-v2 is synced to cold-new, _protected_cold_items MUST protect shared EXR on cold-share!
            root_fd, _ = dataset_storage._open_cold_target_root(str(self.cold_dir), "cold-share")
            try:
                prot_before, _ = dataset_storage._protected_cold_items(
                    self.jobs.results, self.jobs.dataset_storage.db_path,
                    self.jobs.dataset_storage._by_id["cold-share"], "hh-old",
                    self.jobs.dir, str(self.archive), active_jobs=[], root_fd=root_fd,
                    targets=self.jobs.dataset_storage._targets,
                    handoff_cold_target="cold-new",
                )
            finally:
                os.close(root_fd)
            self.assertIn(f"frames/{f9202}/8x4/lit_hdr.exr", prot_before)
            self.assertNotIn(f"frames/{f9202}/8x4/tonemapped.png", prot_before)

            # Now sync hh-v2 to cold-new too -> without handoff_cold_target it stays fail-closed,
            # while with locked handoff_cold_target="cold-new" it unlocks the shared EXR!
            self._run_storage("hh-v2", "sync", "cold-new")
            root_fd, _ = dataset_storage._open_cold_target_root(str(self.cold_dir), "cold-share")
            try:
                prot_no_lock, _ = dataset_storage._protected_cold_items(
                    self.jobs.results, self.jobs.dataset_storage.db_path,
                    self.jobs.dataset_storage._by_id["cold-share"], "hh-old",
                    self.jobs.dir, str(self.archive), active_jobs=[], root_fd=root_fd,
                    targets=self.jobs.dataset_storage._targets,
                )
                prot_after, _ = dataset_storage._protected_cold_items(
                    self.jobs.results, self.jobs.dataset_storage.db_path,
                    self.jobs.dataset_storage._by_id["cold-share"], "hh-old",
                    self.jobs.dir, str(self.archive), active_jobs=[], root_fd=root_fd,
                    targets=self.jobs.dataset_storage._targets,
                    handoff_cold_target="cold-new",
                )
            finally:
                os.close(root_fd)
            self.assertIn(f"frames/{f9202}/8x4/lit_hdr.exr", prot_no_lock)
            self.assertNotIn(f"frames/{f9202}/8x4/lit_hdr.exr", prot_after)

            with self._claimed_cold_delete_job(
                "hh-old", "cold-share", "920000000083",
                guarded_replacements=["handoff:cold-new"],
                extra_resources=[
                    "cold-delete-lock:cold-share",
                    "cold-delete-lock:cold-new",
                    "dataset-storage:hh-old:cold-new",
                ],
            ) as jid_old:
                rep_old = dataset_storage.run_storage_job(
                    "hh-old", "cold-share", "delete",
                    str(Path(self.jobs.dir) / jid_old / "out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive),
                    str(self.config_path), self.jobs.node_id, jid_old, "admin",
                )
            self.assertEqual(rep_old["status"], "deleted", rep_old)
            self.assertEqual(rep_old["protected_files"], 0, rep_old)
            self.assertFalse((self.cold_dir / "frames" / f9202).exists())
            code_v2, vr_v2 = self.cli("GET", "/results/hh-v2/storage/verify-read")
            self.assertEqual(code_v2, 200, vr_v2)
            self.assertTrue(vr_v2["ok"], vr_v2)

    def test_cold_delete_never_holds_ref_commit_lock_during_disk_or_protected_scans(self):
        """Regression test: slow precondition disk verification and `_protected_cold_items` scans
        MUST execute outside `RefCommitLock` (both on initial verification and on mid-delete /
        pre-finalize generation refreshes) so concurrent `/results`, `/gray-layers`, and
        `/jobs/.../discard-output` requests are never starved by SMB/CIFS per-file stats."""
        import fcntl

        lock_path = Path(self.jobs.data_root) / "_results" / ".ref_commit.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.touch(exist_ok=True)

        def _assert_ref_lock_free(where):
            fd = os.open(str(lock_path), os.O_RDWR)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise AssertionError(f"RefCommitLock was held during slow scan in {where}") from exc
                finally:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                os.close(fd)

        self._register_shared_frame_dataset("rl-old", ["f9301", "f9302"], index_jid="930000000001", version="20261210")
        self._register_shared_frame_dataset("rl-new", ["f9301"], index_jid="930000000002", version="20261214", supersedes=["rl-old"])
        self._run_storage("rl-old", "move", "cold-share", confirm=True)
        self._run_storage("rl-new", "sync", "lan-replica")

        orig_eval = dataset_storage._evaluate_cold_delete_preconditions
        orig_prot = dataset_storage._protected_cold_items
        orig_gen = dataset_storage._cold_delete_generation
        eval_calls = []
        prot_calls = []
        mid_injected = [False]
        fin_injected = [False]

        def spy_eval(*args, **kwargs):
            _assert_ref_lock_free("_evaluate_cold_delete_preconditions")
            eval_calls.append((kwargs.get("verify_cold_disk"), kwargs.get("verify_replica_live"), kwargs.get("verify_replica_live_local_only")))
            return orig_eval(*args, **kwargs)

        def spy_prot(*args, **kwargs):
            _assert_ref_lock_free("_protected_cold_items")
            prot_calls.append(True)
            return orig_prot(*args, **kwargs)

        # Force generation bumps: once right before frame 2 (mid-loop refresh) and once right before finalize!
        gen_count = [0]

        def spy_gen(*args, **kwargs):
            val = orig_gen(*args, **kwargs)
            gen_count[0] += 1
            # Call 1 = outer initial, Call 2 = under lock initial, Call 3 = frame 1 under lock,
            # Call 4 = frame 2 under lock -> register rl-extra so frame 2 must refresh outside lock & protect f9302!
            if gen_count[0] == 4 and not mid_injected[0]:
                mid_injected[0] = True
                return (*val, "synthetic-mid-bump")
            # Also force one finalize generation refresh right after frame 2 finishes.
            if gen_count[0] == 7 and not fin_injected[0]:
                fin_injected[0] = True
                return (*val, "synthetic-fin-bump")
            return val

        with self._claimed_cold_delete_job("rl-old", "cold-share", "930000000081", guarded_replacements=["rl-new"]) as jid:
            with (
                mock.patch.object(dataset_storage, "_evaluate_cold_delete_preconditions", side_effect=spy_eval),
                mock.patch.object(dataset_storage, "_protected_cold_items", side_effect=spy_prot),
                mock.patch.object(dataset_storage, "_cold_delete_generation", side_effect=spy_gen),
            ):
                rep = dataset_storage.run_storage_job(
                    "rl-old", "cold-share", "delete",
                    str(Path(self.jobs.dir) / jid / "out"),
                    self.jobs.data_root, self.jobs.dir, str(self.archive),
                    str(self.config_path), self.jobs.node_id, jid, "admin",
                )

        self.assertEqual(rep["status"], "deleted", rep)
        self.assertTrue(mid_injected[0], "mid-loop refresh branch was not exercised")
        self.assertTrue(fin_injected[0], "finalize refresh branch was not exercised")
        # Expect 3 _evaluate calls (initial + mid-loop + finalize) and 2 _protected calls (initial + mid-loop), ALL outside RefCommitLock!
        self.assertGreaterEqual(len(eval_calls), 3, eval_calls)
        self.assertGreaterEqual(len(prot_calls), 2, prot_calls)


if __name__ == "__main__":
    unittest.main()
