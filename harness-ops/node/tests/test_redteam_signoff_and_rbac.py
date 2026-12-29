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


class RejectionSummaryTests(unittest.TestCase):
    def test_one_sentence_preserves_evidence_and_uses_specific_defect_before_gate(self):
        for note, keyword in (
            ("UE4 DitherTemporalAA screen-door", "棋盘格"), ("diamond / texel blocking", "阴影"),
            ("baked Lv. NPC UI icon", "文字"), ("cross-set duplicate, 3D pose recapture", "跨集重复"),
            ("low-parallax near_dup=80% stalled", "重复帧"), ("clipped-in-rock", "贴岩"),
            ("swimming", "游泳"), ("label mismatch", "标注"), ("motion blur", "模糊"),
        ):
            with self.subTest(note=note):
                evidence = note + "; replaced by newer capture"
                info = {"audit_status": "quarantined", "gate_verdicts": {"G-RT9": "FAIL"}, "note": evidence}
                reason = dataset_catalog.rejection_fields(info)["reject_reason"]
                self.assertIn(keyword, reason)
                self.assertTrue(reason.endswith("（已由洁净新版替代）"))
                self.assertTrue(15 <= len(reason) <= 38)
                self.assertEqual(info["note"], evidence)
        note = "近处的树枝挡住了镜头，人物无法辨认"
        self.assertEqual(dataset_catalog.rejection_fields({"audit_status": "vetoed", "note": note + "。后附记录"})["reject_reason"], note)

    def test_gate_only_and_unsigned(self):
        self.assertEqual(dataset_catalog.rejection_fields({"audit_status": "pending_redteam", "manifest_matches": False}),
                         {"failed_gates": []})
        for n, word in enumerate(("透明", "深度", "渲染", "阴影", "重复帧", "跨集", "分类", "视差", "遮挡", "时间"), 1):
            info = {"audit_status": "vetoed", "gate_verdicts": {f"G-RT{n}": "FAIL"}}
            self.assertIn(word, dataset_catalog.rejection_fields(info)["reject_reason"])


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
        self.other_delivery_dir = self.tmp / "server-10t-delivery"
        self.other_delivery_dir.mkdir(parents=True)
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
                    "id": "server-10t-delivery", "name": "10T交付目录", "role": "other", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "dataset_tar", "path": str(self.other_delivery_dir),
                    "min_free_bytes": 0,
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

        # 2. Capture-job actor in manifest.jobs[] cannot self-signoff even when ANOTHER actor registered the dataset!
        cap_jid = "555555555555"
        Path(self.jobs.path(cap_jid)).mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta(cap_jid, {"id": cap_jid, "bin": "phonefarm", "argv": ["cap"], "actor_id": "redteam-1", "started": 1, "exit": 0})
        frame = "frame_000020"
        name = f"{cap_jid[:8]}-{frame}"
        png = _make_png((50, 60, 70))
        arch_rel = f"frames/{name}/4x4/tonemapped.png"
        full = self.archive / arch_rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(png)
        sha_png = hashlib.sha256(png).hexdigest()
        (self.archive / "frames" / name / "frame.json").write_text(
            json.dumps({"name": name, "frame": frame, "job": cap_jid, "scene": "city",
                        "tiers": {"4x4": {"tonemapped": {"file": "4x4/tonemapped.png", "size": [4, 4],
                                                         "format": "PNG 8 位 RGB", "bytes": len(png), "sha256": sha_png}}}}),
            encoding="utf-8",
        )
        m_bytes = json.dumps({
            "schema": "hgamey/dataset-manifest@1", "dataset": "capture-owner", "version": "20261225",
            "game_id": "com.example.game", "pairing": "real", "scenes": ["city"], "jobs": [cap_jid],
            "frames": [{"frame": frame, "job": cap_jid, "scene": "city", "tiers": {
                "4x4": {"tonemapped": {"path": f"archive:{arch_rel}", "size": [4, 4],
                                       "format": "PNG 8 位 RGB", "bytes": len(png), "sha256": sha_png}}
            }}], "size_bytes": len(png),
        }).encode("utf-8")
        idx_cap = "444444444444"
        mp = Path(self.jobs.path(idx_cap, "out", "ds-cap-owner-manifest.json"))
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_bytes(m_bytes)
        self.jobs._write_meta(idx_cap, {"id": idx_cap, "bin": "custom", "argv": ["pub"], "actor_id": "blue-producer", "started": 1, "exit": 0})
        code, _ = self.req("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-cap-owner", "title": "capture-owner",
            "job_id": idx_cap, "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": idx_cap, "path": "ds-cap-owner-manifest.json"}],
            "dataset": {"name": "capture-owner", "version": "20261225", "pairing": "real", "frames": 1, "scenes": 1, "size_bytes": len(png)},
        }, token=self.tokens["blue-producer"])
        self.assertEqual(code, 201)
        code, err = self.req("POST", "/results/ds-cap-owner/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
            "audit_git_commit": "abcdef1", "gate_verdicts": {"G-RT1": "PASS"},
        }, token=self.tokens["redteam-1"])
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

        # 5. PASS with FAIL, INCOMPLETE, PENDING_VLM, or unknown gate verdicts MUST be rejected with 400 (strict allowlist)!
        for bad_val in ("FAIL", "INCOMPLETE", "PENDING_VLM", "WARN", "UNKNOWN_STATE"):
            code, err = self.req("POST", "/results/ds-sod-1/redteam-signoff", {
                "verdict": "PASS", "manifest_sha256": manifest_sha,
                "audit_git_commit": "abcdef1", "gate_verdicts": {"G-RT1": "PASS", "G-RT4": bad_val},
            }, token=self.tokens["redteam-1"])
            self.assertEqual(code, 400, (bad_val, err))
            self.assertEqual(err["code"], "inconsistent_gate_verdicts")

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

        # Sync to BOTH office-win (role=replica) AND server-10t-delivery (role=other) blocked with 409 dataset_vetoed!
        for tid in ("office-win", "server-10t-delivery"):
            code, err = self.req("POST", "/results/ds-veto-1/storage/sync",
                                 {"target_id": tid}, token=self.tokens["delivery-op"])
            self.assertEqual(code, 409, (tid, err))
            self.assertEqual(err["code"], "dataset_vetoed")

        # Worker-side VETO TOCTOU guard: BOTH sync AND move to delivery targets MUST abort fail-closed!
        import dataset_storage
        for bad_mode in ("sync", "move"):
            # API-level storage/move to role=other MUST also be blocked (even for admin)!
            if bad_mode == "move":
                code, err = self.req("POST", "/results/ds-veto-1/storage/move",
                                     {"target_id": "server-10t-delivery", "confirm_result_id": "ds-veto-1"},
                                     token=core.ADMIN)
                self.assertEqual(code, 409, err)
                self.assertEqual(err["code"], "dataset_vetoed")
            with self.assertRaises(dataset_storage.StorageError):
                dataset_storage.run_storage_job(
                    "ds-veto-1", "server-10t-delivery", bad_mode,
                    str(self.tmp / f"toctou-out-{bad_mode}"), self.jobs.data_root, self.jobs.dir,
                    str(self.archive), str(self.config_path), self.node_id,
                    f"99990000000{1 if bad_mode == 'sync' else 2}", "admin",
                )
        self.assertFalse((self.other_delivery_dir / "ds-veto-1").exists())

        # VETO cannot be silently overwritten with plain PASS (requires explicit override_veto=True + note)!
        code, err = self.req("POST", "/results/ds-veto-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT1": "PASS"},
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "veto_override_required")
        # Explicit override_veto=True without note still blocked (409)
        code, err = self.req("POST", "/results/ds-veto-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT1": "PASS"},
            "override_veto": True,
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 409, err)
        # Explicit override_veto=True + explanatory note succeeds and preserves prior VETO in audit history!
        code, ov = self.req("POST", "/results/ds-veto-1/redteam-signoff", {
            "verdict": "PASS", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT1": "PASS"},
            "override_veto": True, "note": "re-verified after audit bugfix",
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 200, ov)
        self.assertEqual(ov["audit_status"], "approved")
        self.assertEqual([h["verdict"] for h in ov["history"]], ["PASS", "VETO"])
        # Re-VETO so subsequent catalog/requirement assertions stay vetoed
        code, _ = self.req("POST", "/results/ds-veto-1/redteam-signoff", {
            "verdict": "VETO", "manifest_sha256": manifest_sha,
            "audit_git_commit": "7358677", "gate_verdicts": {"G-RT5": "FAIL"},
            "note": "re-vetoed for catalog check",
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 200)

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

        # delivery_admin CANNOT call storage/move or storage/delete (strictly admin/dashboard only)!
        code, err = self.req("POST", "/results/ds-rbac-1/storage/move",
                             {"target_id": "server-10t", "confirm_result_id": "ds-rbac-1"},
                             token=self.tokens["delivery-op"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "admin_required")
        code, err = self.req("POST", "/results/ds-rbac-1/storage/delete",
                             {"target_id": "office-win", "confirm_result_id": "ds-rbac-1"},
                             token=self.tokens["delivery-op"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "admin_required")

        # redteam CANNOT register results, supersede, compact, or purge-raw!
        code, err = self.req("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": "ds-red-blocked", "title": "x",
            "job_id": INDEX, "origin": {"evidence_origin": "synthetic"}, "limitations": [],
        }, token=self.tokens["redteam-1"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")
        for path, body in (
            ("/results/ds-rbac-1/supersedes", {"supersedes": ["ds-other"]}),
            ("/results/ds-rbac-1/compact", {}),
            ("/results/ds-rbac-1/purge-raw", {"confirm_result_id": "ds-rbac-1"}),
        ):
            code, err = self.req("POST", path, body, token=self.tokens["redteam-1"])
            self.assertEqual(code, 403, (path, err))
            self.assertEqual(err["code"], "role_forbidden")

        # POST /requirements/<id>/rerun with kind=storage -> delivery target enforces RBAC (blocks producer & redteam, allows delivery_admin)!
        code, _ = self.req("POST", "/requirements", {
            "id": "req-rerun-storage", "group": "g", "title": "t", "status": "met", "fact": "f",
            "rerun": {"kind": "storage", "result_id": "ds-rbac-1", "target_id": "server-10t-delivery"},
        }, token=self.tokens["delivery-op"])
        self.assertEqual(code, 200)
        for bad_role in ("blue-producer", "redteam-1", "viewer-ro"):
            code, err = self.req("POST", "/requirements/req-rerun-storage/rerun", {}, token=self.tokens[bad_role])
            self.assertEqual(code, 403, (bad_role, err))
            self.assertEqual(err["code"], "role_forbidden")
        code, rerun_ok = self.req("POST", "/requirements/req-rerun-storage/rerun", {}, token=self.tokens["delivery-op"])
        self.assertEqual(code, 202, rerun_ok)
        self.assertTrue(rerun_ok.get("job_id"))

        # Self-escalation via POST /agents/<self> trying to set role='delivery_admin' OR rename to 'redteam-1' MUST return 403!
        self.jobs.agents.create({"name": "late-producer", "role": "producer"})
        late_tok = self.jobs.agents.issue_token("late-producer")["token"]
        code, late_me = self.req("GET", "/agents/late-producer", token=late_tok)
        self.assertEqual(code, 200)
        # Exact Squad E PoC: producer tries to rename itself to 'redteam-1' to hijack redteam role & self-signoff!
        code, err = self.req("POST", "/agents/late-producer", {
            "revision": late_me["revision"], "name": "redteam-1",
        }, token=late_tok)
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")
        code, who_late = self.req("GET", "/whoami", token=late_tok)
        self.assertEqual((code, who_late["agent"], who_late["role"]), (200, "late-producer", "producer"))

        # Even admin renaming an agent to an already-existing name MUST be rejected with 409 (unique name invariant)!
        code, err = self.req("POST", "/agents/late-producer", {
            "revision": late_me["revision"], "name": "redteam-1",
        }, token=core.ADMIN)
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "agent_error")

        code, me = self.req("GET", "/agents/blue-producer", token=self.tokens["blue-producer"])
        self.assertEqual(code, 200)
        code, err = self.req("POST", "/agents/blue-producer", {
            "revision": me["revision"], "role": "delivery_admin",
        }, token=self.tokens["blue-producer"])
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "role_forbidden")
        # Updating own note without name/role/enabled still works
        code, updated = self.req("POST", "/agents/blue-producer", {
            "revision": me["revision"], "note": "updated note",
        }, token=self.tokens["blue-producer"])
        self.assertEqual(code, 200, updated)
        self.assertEqual(updated["role"], "producer")

        # storage/move on pending_redteam dataset to delivery target (role=other) MUST be blocked even for admin!
        self._register_dataset("ds-pending-move", token=late_tok, index_jid="666666666666")
        code, err = self.req("POST", "/results/ds-pending-move/storage/move", {
            "target_id": "server-10t-delivery", "confirm_result_id": "ds-pending-move",
        }, token=core.ADMIN)
        self.assertEqual(code, 403, err)
        self.assertEqual(err["code"], "redteam_signoff_required")


if __name__ == "__main__":
    unittest.main()
