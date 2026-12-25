"""Tests for platform-enforced red-team signoff gate, separation of duties,
least-privilege agent RBAC, and /requirements + dataset_catalog VETO integration."""
import hashlib
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

from artifact_io import SafeRoot
import dash
import dataset_catalog
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler
import redteam_signoff


CAPTURE = "111111111111"
INDEX = "222222222222"


def _make_png(color=(10, 20, 30)):
    import struct, zlib
    w, h = 4, 4
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class RedTeamSignoffAndRBACTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.archive = self.tmp / "dataset-archive"
        self.archive.mkdir(parents=True)
        self.replica_dir = self.tmp / "office-win"
        self.replica_dir.mkdir(parents=True)
        self.cold_dir = self.tmp / "server-10t"
        self.cold_dir.mkdir(parents=True)
        self.config_path = self.tmp / "storage.json"
        self.config_path.write_text(json.dumps({
            "schema": "hgamey/dataset-storage@1",
            "targets": [
                {
                    "id": "office-win", "name": "交付副本", "role": "replica", "kind": "directory",
                    "modes": ["sync"], "layout": "dataset_tar", "path": str(self.replica_dir),
                    "min_free_bytes": 0, "auto_sync": True,
                },
                {
                    "id": "server-10t", "name": "冷存储", "role": "cold", "kind": "directory",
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

        # Create 4 role-scoped agent tokens
        self.tokens = {}
        for name, role in (
            ("blue-producer", "producer"),
            ("redteam-1", "redteam"),
            ("delivery-op", "delivery_admin"),
            ("viewer-ro", "readonly"),
        ):
            self.jobs.agents.create({"name": name, "role": role})
            self.tokens[name] = self.jobs.agents.issue_token(name)["token"]

    def req(self, method, path, body=None, *, token=None, expected_node=True):
        tok = core.ADMIN if token is None else token
        headers = {"Authorization": f"Bearer {tok}"}
        if expected_node:
            headers["X-Expected-Node-ID"] = self.node_id
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        conn = http.client.HTTPConnection(*self.address, timeout=30)
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
        finally:
            conn.close()

    def _wait_job(self, jid, timeout=30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.jobs.status(jid)
            if st.get("state") == "finished":
                return st
            time.sleep(0.05)
        self.fail(f"job {jid} timed out")

    def _register_dataset(self, rid, *, token=None, index_jid=INDEX, compact_source=None):
        frame = "frame_000010"
        name = f"{CAPTURE[:8]}-{frame}"
        png = _make_png()
        rel = f"4x4/tonemapped.png"
        arch_rel = f"frames/{name}/{rel}"
        full = self.archive / arch_rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(png)
        sha = hashlib.sha256(png).hexdigest()
        (self.archive / "frames" / name / "frame.json").write_text(
            json.dumps({"name": name, "frame": frame, "job": CAPTURE, "scene": "city",
                        "tiers": {"4x4": {"tonemapped": {"file": rel, "size": [4, 4],
                                                         "format": "PNG 8 位 RGB", "bytes": len(png), "sha256": sha}}}}),
            encoding="utf-8",
        )
        manifest_doc = {
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "门禁测试集", "version": "20261225", "game_id": "com.example.game",
            "pairing": "real", "scenes": ["city"], "jobs": [CAPTURE],
            "frames": [{"frame": frame, "job": CAPTURE, "scene": "city", "tiers": {
                "4x4": {"tonemapped": {"path": f"archive:{arch_rel}", "size": [4, 4],
                                       "format": "PNG 8 位 RGB", "bytes": len(png), "sha256": sha}}
            }}],
            "size_bytes": len(png),
        }
        if compact_source:
            manifest_doc["compact"] = {"source_result_id": compact_source}
        manifest_bytes = json.dumps(manifest_doc, ensure_ascii=False).encode("utf-8")
        mp = Path(self.jobs.path(index_jid, "out", f"{rid}-manifest.json"))
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_bytes(manifest_bytes)
        self.jobs._write_meta(index_jid, {"id": index_jid, "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
        payload = {
            "schema": "phonefarm/result@1", "result_id": rid, "title": "门禁测试集",
            "job_id": index_jid, "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": index_jid,
                         "path": f"{rid}-manifest.json"}],
            "dataset": {"name": "门禁测试集", "version": "20261225", "pairing": "real",
                        "frames": 1, "scenes": 1, "size_bytes": len(png)},
        }
        code, body = self.req("POST", "/results", payload, token=token)
        self.assertEqual(code, 201, body)
        return body, hashlib.sha256(manifest_bytes).hexdigest()

    def test_pending_redteam_blocks_auto_sync_and_replica_sync_but_allows_cold(self):
        reg, manifest_sha = self._register_dataset("ds-gate-1", token=self.tokens["blue-producer"])
        self.assertEqual(reg.get("audit_status"), "pending_redteam")

        # Auto-sync to office-win (role=replica) MUST NOT have fired while pending_redteam!
        code, st = self.req("GET", "/results/ds-gate-1/storage")
        self.assertEqual(code, 200, st)
        win = next(t for t in st["targets"] if t["id"] == "office-win")
        self.assertEqual(win["status"], "none")
        self.assertEqual(st["redteam_signoff"]["audit_status"], "pending_redteam")
        self.assertEqual(st["redteam_signoff"]["current_manifest_sha256"], manifest_sha)
        self.assertIn("blue-producer", st["redteam_signoff"]["producer_actors"])

        # Manual sync to office-win even by delivery_admin or admin MUST fail closed with 403!
        for tok in (core.ADMIN, self.tokens["delivery-op"]):
            code, err = self.req("POST", "/results/ds-gate-1/storage/sync", {"target_id": "office-win"}, token=tok)
            self.assertEqual(code, 403, err)
            self.assertEqual(err["code"], "redteam_signoff_required")

        # Cold backup (server-10t) IS allowed for producer even while pending_redteam!
        code, cold = self.req("POST", "/results/ds-gate-1/storage/sync",
                              {"target_id": "server-10t"}, token=self.tokens["blue-producer"])
        self.assertEqual(code, 202, cold)
        done = self._wait_job(cold["job"]["id"])
        self.assertEqual(done["outcome"], "succeeded", done)

    def test_separation_of_duties_manifest_binding_and_unlock_on_pass(self):
        _, manifest_sha = self._register_dataset("ds-sod-1", token=self.tokens["blue-producer"])
        # Compact child inherits producer_actor from parent even if registered by admin!
        _, child_sha = self._register_dataset("ds-sod-child", token=core.ADMIN, index_jid="333333333333",
                                              compact_source="ds-sod-1")

        # 1. Producer cannot call redteam-signoff (403 role_forbidden).
        code, err = self.req("POST", "/results/ds-sod-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": manifest_sha,
            "audit_git_commit": "abcdef1", "gate_verdicts": {"G-RT1": "PASS"},
        }, token=self.tokens["blue-producer"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")

        # 2. Even if an actor has redteam role, self-signoff on a dataset they produced is forbidden!
        self.jobs.agents.create({"name": "red-self", "role": "redteam"})
        red_self_tok = self.jobs.agents.issue_token("red-self")["token"]
        _, self_sha = self._register_dataset("ds-self-produced", token=red_self_tok, index_jid="444444444444")
        code, err = self.req("POST", "/results/ds-self-produced/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": self_sha,
            "audit_git_commit": "abcdef1", "gate_verdicts": {"G-RT1": "PASS"},
        }, token=red_self_tok)
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "self_signoff_forbidden")

        # 3. Admin cannot self-signoff compact child it registered (even via parent chain).
        code, err = self.req("POST", "/results/ds-sod-child/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": child_sha,
            "audit_git_commit": "abcdef1", "gate_verdicts": {"G-RT1": "PASS"},
        }, token=core.ADMIN)
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "self_signoff_forbidden")

        # 4. Wrong manifest_sha256 is rejected with 409.
        code, err = self.req("POST", "/results/ds-sod-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": "0" * 64,
            "audit_git_commit": "abcdef1", "gate_verdicts": {"G-RT1": "PASS"},
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "manifest_sha256_mismatch")

        # 5. PASS with any FAIL gate verdict is rejected with 400.
        code, err = self.req("POST", "/results/ds-sod-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": manifest_sha,
            "audit_git_commit": "abcdef1", "gate_verdicts": {"G-RT1": "PASS", "G-RT4": "FAIL"},
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 400, err)

        # 6. Independent redteam-1 PASS succeeds and triggers auto-sync / unlocks office-win!
        code, signed = self.req("POST", "/results/ds-sod-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT1": "PASS", "G-RT8": "PASS"},
            "note": "independent blind audit pass",
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 200, signed)
        self.assertEqual(signed["audit_status"], "approved")
        self.assertTrue(signed["manifest_matches"])
        self.assertEqual(signed["signer_actor"], "redteam-1")
        self.assertEqual(len(signed["history"]), 1)

        # Wait for post-signoff auto-sync job (if started) to complete, or trigger manual sync via delivery_admin.
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            code, st = self.req("GET", "/results/ds-sod-1/storage")
            win = next(t for t in st["targets"] if t["id"] == "office-win")
            if win["status"] == "synced" and win["verified"]:
                break
            time.sleep(0.1)
        self.assertEqual(win["status"], "synced", win)
        self.assertTrue(win["verified"])

    def test_veto_blocks_replica_warns_requirements_and_hides_from_catalog(self):
        _, manifest_sha = self._register_dataset("ds-veto-1", token=self.tokens["blue-producer"])
        # Create a requirement referencing ds-veto-1 (using delivery_admin token)
        code, _ = self.req("POST", "/requirements", {
            "id": "req-veto-test", "group": "质量门禁", "title": "测试需求",
            "status": "met", "fact": "测试",
            "evidence": [{"kind": "dataset", "id": "ds-veto-1"}],
        }, token=self.tokens["delivery-op"])
        self.assertEqual(code, 200)

        # Redteam vetoes the dataset
        code, vetoed = self.req("POST", "/results/ds-veto-1/redteam-signoff", {
            "verdict": "VETO", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT5": "FAIL"},
            "note": "high static duplication",
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 200, vetoed)
        self.assertEqual(vetoed["audit_status"], "vetoed")

        # Sync to office-win is blocked with 409 dataset_vetoed
        code, err = self.req("POST", "/results/ds-veto-1/storage/sync",
                             {"target_id": "office-win"}, token=self.tokens["delivery-op"])
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "dataset_vetoed")

        # GET /requirements emits vetoed_evidence warning!
        code, req_item = self.req("GET", "/requirements/req-veto-test")
        self.assertEqual(code, 200, req_item)
        warnings = req_item.get("warnings") or []
        self.assertIn("vetoed_evidence", warnings)
        ev = req_item["evidence"][0]
        self.assertEqual((ev.get("resolved") or {}).get("audit_status"), "vetoed")

        # dataset_catalog.collect excludes vetoed datasets from catalog & auto_evidence!
        cat = dataset_catalog.collect(self.jobs.results, self.jobs.dataset_specs)
        all_rids = [
            it["result_id"]
            for sec in ("native", "history")
            for g in cat[sec]["games"]
            for it in g["items"]
        ]
        self.assertNotIn("ds-veto-1", all_rids)

    def test_token_rbac_matrix_and_no_self_role_escalation(self):
        _, manifest_sha = self._register_dataset("ds-rbac-1", token=self.tokens["blue-producer"])
        code, _ = self.req("POST", "/results/ds-rbac-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT1": "PASS"},
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 200)

        # producer CANNOT push to office-win (replica) even after PASS!
        code, err = self.req("POST", "/results/ds-rbac-1/storage/sync",
                             {"target_id": "office-win"}, token=self.tokens["blue-producer"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")

        # producer CANNOT modify or delete /requirements!
        code, err = self.req("POST", "/requirements", {
            "id": "req-prod-forbid", "group": "g", "title": "t", "status": "met", "fact": "f",
        }, token=self.tokens["blue-producer"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")

        # redteam CANNOT modify /requirements or push to office-win!
        code, err = self.req("POST", "/requirements", {
            "id": "req-red-forbid", "group": "g", "title": "t", "status": "met", "fact": "f",
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 403, err)
        code, err = self.req("POST", "/results/ds-rbac-1/storage/sync",
                             {"target_id": "office-win"}, token=self.tokens["redteam-1"])
        self.assertEqual(code, 403, err)

        # delivery_admin CAN write /requirements, DELETE /requirements, and sync to office-win,
        # but CANNOT signoff as redteam!
        code, _ = self.req("POST", "/requirements", {
            "id": "req-deliv-ok", "group": "g", "title": "t", "status": "met", "fact": "f",
        }, token=self.tokens["delivery-op"])
        self.assertEqual(code, 200)
        code, err = self.req("DELETE", "/requirements/req-deliv-ok", token=self.tokens["blue-producer"])
        self.assertEqual(code, 403, err)
        code, _ = self.req("DELETE", "/requirements/req-deliv-ok", token=self.tokens["delivery-op"])
        self.assertEqual(code, 200)
        code, err = self.req("POST", "/results/ds-rbac-1/redteam-signoff", {
            "verdict": "VETO", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT1": "FAIL"},
        }, token=self.tokens["delivery-op"])
        self.assertEqual(code, 403, err)

        # readonly agent CAN read /whoami and /results, CANNOT write anything!
        code, who = self.req("GET", "/whoami", token=self.tokens["viewer-ro"])
        self.assertEqual(code, 200, who)
        self.assertEqual(who["role"], "readonly")
        code, err = self.req("POST", "/requirements", {
            "id": "req-ro-forbid", "group": "g", "title": "t", "status": "met", "fact": "f",
        }, token=self.tokens["viewer-ro"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")

        # Self-escalation via POST /agents/<self> trying to set role='delivery_admin' MUST return 403!
        code, me = self.req("GET", "/agents/blue-producer", token=self.tokens["blue-producer"])
        self.assertEqual(code, 200)
        code, err = self.req("POST", "/agents/blue-producer", {
            "revision": me["revision"], "role": "delivery_admin",
        }, token=self.tokens["blue-producer"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")
        # Updating own note without role/enabled still works
        code, updated = self.req("POST", "/agents/blue-producer", {
            "revision": me["revision"], "note": "updated note",
        }, token=self.tokens["blue-producer"])
        self.assertEqual(code, 200, updated)
        self.assertEqual(updated["role"], "producer")


if __name__ == "__main__":
    unittest.main()
