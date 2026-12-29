"""Tests for discarding unreferenced finished job outputs: reference guards (including superseded
results and previews.json part jobs), running/lease guards, admin auth & confirmation, audit
records, unreferenced output listing, and /dash/datasets + /dash/jobs UI."""
import hashlib
import http.client
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import ThreadingHTTPServer
from pathlib import Path

import test_core_flow_web_cli as core   # puts harness-ops/node on sys.path
from artifact_io import SafeRoot
import dash
import job_discard
import job_runtime
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler


class JobDiscardTests(unittest.TestCase):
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
        self.jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root)
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.dispatch.start = lambda: None
        self.lease_snapshot = {"status": "clear", "entries": [], "error": None}
        self.jobs.leases.snapshot = lambda **kw: dict(self.lease_snapshot)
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

    def _make_job(self, jid, files, *, state="finished", outcome="succeeded", label=None, bin_name="fixture",
                  ended=1700000100.0, log_text="job ran ok\n", queue_state=None):
        jdir = Path(self.jobs.dir) / jid
        out_dir = jdir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        for rel, data in files.items():
            p = out_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        (jdir / "log").write_text(log_text, encoding="utf-8")
        meta = {
            "id": jid,
            "bin": bin_name,
            "argv": ["--test"],
            "label": label or f"job-{jid[:4]}",
            "started": 1700000000.0,
            "ended": ended if state == "finished" else None,
            "state": state,
            "phase": "finished" if state == "finished" else state,
            "outcome": outcome if state == "finished" else None,
            "exit": 0 if state == "finished" else None,
        }
        self.jobs._write_meta(jid, meta)
        if queue_state is not None:
            q = self.jobs.dispatch.queue
            with q._transaction(write=True) as db:
                db.execute(
                    """INSERT INTO jobs (job_id, request_id, fingerprint, spec, resources, submitted_at, state,
                                         status_projection)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        jid, f"req-{jid}", f"fp-{jid}",
                        json.dumps({"bin": bin_name, "argv": ["--test"], "label": meta["label"]}),
                        "[]",
                        meta["started"], queue_state,
                        json.dumps({"state": state, "outcome": meta["outcome"], "ended": meta["ended"]}),
                    ),
                )
        return jdir

    def _register_result(self, rid, *, job_id=None, sources=(), supersedes=None, dataset=None, limitations=None):
        payload = {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": rid,
            "job_id": job_id,
            "labels": {"game_id": "com.example.game"},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": list(limitations) if limitations is not None else ["synthetic"],
            "sources": list(sources),
        }
        if supersedes:
            payload["supersedes"] = supersedes
        if dataset is not None:
            payload["dataset"] = dataset
        code, body = self.cli("POST", "/results", payload)
        self.assertEqual(code, 201, body)
        return body

    def test_guards_unreferenced_listing_discard_audit_and_ui(self):
        # 1. Referenced jobs (all 4 kinds must be protected from discard and omitted from unreferenced list):
        #    a) Direct producer job of a registered result
        j_prod = "111111111111"
        self._make_job(j_prod, {"report.json": '{"ok": true}'}, label="producer")
        self._register_result(
            "res-prod",
            job_id=j_prod,
            sources=[{"name": "rep", "kind": "job_output", "job_id": j_prod, "path": "report.json"}],
        )

        #    b) Capture job referenced ONLY inside a SUPERSEDED dataset's dataset-manifest.json (job:<id>:)
        #    c) Preview part job referenced ONLY inside previews.json (job:<id>:frames/...)
        j_cap = "222222222222"
        j_part = "333333333333"
        j_index = "444444444444"
        j_new_idx = "555555555555"
        self._make_job(j_cap, {"raw/f001.raw": b"A" * 4096}, label="capture-old")
        self._make_job(j_part, {"frames/22222222-1/p.png": b"P" * 2048}, label="preview-part")
        dm_old = {
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "ds", "version": "v1", "game_id": "com.example.game", "jobs": [j_cap],
            "frames": [{"job": j_cap, "frame": 1, "scene": "s", "tiers": {
                "8x4": {"tonemapped": {"path": f"job:{j_cap}:raw/f001.raw", "bytes": 4096}}
            }}],
        }
        pv_old = {"dataset": "ds", "version": "v1", "frames": [], "files": [f"job:{j_part}:frames/22222222-1/p.png"]}
        self._make_job(j_index, {
            "dataset-manifest.json": json.dumps(dm_old),
            "previews.json": json.dumps(pv_old),
        }, label="old-index")
        self._register_result(
            "ds-v1",
            job_id=j_index,
            sources=[
                {"name": "dataset-manifest", "kind": "job_output", "job_id": j_index, "path": "dataset-manifest.json"},
                {"name": "previews", "kind": "job_output", "job_id": j_index, "path": "previews.json"},
            ],
            dataset={"name": "ds", "version": "v1", "pairing": "real", "frames": 1, "scenes": 1, "size_bytes": 4096},
        )
        # Supersede ds-v1 with ds-v2 (ds-v1 is now superseded, yet j_cap and j_part MUST STILL be protected!)
        self._make_job(j_new_idx, {"dataset-manifest.json": json.dumps({"frames": []})}, label="new-index")
        self._register_result(
            "ds-v2",
            job_id=j_new_idx,
            supersedes="ds-v1",
            sources=[{"name": "dataset-manifest", "kind": "job_output", "job_id": j_new_idx, "path": "dataset-manifest.json"}],
            dataset={"name": "ds", "version": "v2", "pairing": "real", "frames": 0, "scenes": 0, "size_bytes": 0},
        )

        # 2. Active / running / leased jobs (must also be refused and omitted):
        j_running = "666666666666"
        self._make_job(j_running, {"partial.raw": b"R" * 8192}, state="running", queue_state="claimed", label="running-job")
        j_leased_rcpt = "777777777777"
        self._make_job(
            j_leased_rcpt,
            {
                "big.raw": b"L" * 5000,
                "lease-receipts/lease-1.json": json.dumps({
                    "schema": "phonefarm/job-lease@1",
                    "job_id": j_leased_rcpt,
                    "lease_id": "lease-1",
                    "serial": "FAKE0001",
                    "label": "test",
                    "state": "retained",
                    "updated_at": 1700000100.0,
                    "recovery": {"status": "required", "reason": "unrecovered"},
                }),
            },
            label="retained-lease",
        )
        j_live_lease = "888888888888"
        self._make_job(j_live_lease, {"blob.raw": b"H" * 6000}, label="live-lease")
        self.lease_snapshot = {"status": "held", "entries": [{"job_id": j_live_lease, "serial": "FAKE0002"}], "error": None}

        # 3. Two unreferenced finished jobs of different sizes (should appear sorted largest-first):
        j_small = "aaaaaaaaaaaa"
        j_large = "bbbbbbbbbbbb"
        self._make_job(j_small, {"small.bin": b"S" * 1024}, label="small-unreg", ended=1700000200.0)
        self._make_job(
            j_large,
            {"frames/f1.raw": b"X" * 30000, "frames/f2.raw": b"Y" * 20000},
            label="large-bad-capture",
            ended=1700000300.0,
            log_text="capture finished with drowning scene\n",
        )

        # Check unreferenced listing: sorted by size descending, ONLY j_large then j_small!
        code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        self.assertEqual([it["job_id"] for it in listing["items"]], [j_large, j_small])
        self.assertEqual(listing["items"][0]["out_bytes"], 50000)
        self.assertEqual(listing["items"][0]["out_files"], 2)
        self.assertEqual(listing["items"][1]["out_bytes"], 1024)
        self.assertEqual(listing["unreferenced_total_bytes"], 51024)

        # Check all refusal guards:
        # a) Mismatched confirm_job_id -> 400
        code, body = self.cli("POST", f"/jobs/{j_small}/discard-output", {"confirm_job_id": j_large})
        self.assertEqual(code, 400, body)
        self.assertEqual(body["code"], "confirmation_required")
        # b) Missing confirm_job_id -> 400
        code, body = self.cli("POST", f"/jobs/{j_small}/discard-output", {})
        self.assertEqual(code, 400, body)
        # c) Agent token -> 403 admin_required
        self.jobs.agents.create({"name": "agent-d"})
        agent_tok = self.jobs.agents.issue_token("agent-d")["token"]
        code, _, raw = self._raw_post(
            f"/jobs/{j_small}/discard-output",
            body=json.dumps({"confirm_job_id": j_small}).encode(),
            headers={"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 403, raw)
        self.assertEqual(json.loads(raw)["code"], "admin_required")
        # d) Referenced jobs (producer, superseded manifest job:<id>:, previews.json part job) -> 409 job_referenced
        for ref_jid in (j_prod, j_cap, j_part, j_index):
            code, body = self.cli("POST", f"/jobs/{ref_jid}/discard-output", {"confirm_job_id": ref_jid})
            self.assertEqual(code, 409, f"{ref_jid}: {body}")
            self.assertEqual(body["code"], "job_referenced", f"{ref_jid}: {body}")
            self.assertTrue(body.get("references"), body)
        # e) Running job -> 409
        code, body = self.cli("POST", f"/jobs/{j_running}/discard-output", {"confirm_job_id": j_running})
        self.assertEqual(code, 409, body)
        self.assertIn(body["code"], ("job_active", "job_running"))
        # f) Lease-holding jobs (retained receipt + live host lease) -> 409 job_holds_lease
        for lease_jid in (j_leased_rcpt, j_live_lease):
            code, body = self.cli("POST", f"/jobs/{lease_jid}/discard-output", {"confirm_job_id": lease_jid})
            self.assertEqual(code, 409, f"{lease_jid}: {body}")
            self.assertEqual(body["code"], "job_holds_lease", f"{lease_jid}: {body}")
        # g) Unknown job -> 404
        code, body = self.cli("POST", "/jobs/999999999999/discard-output", {"confirm_job_id": "999999999999"})
        self.assertEqual(code, 404, body)

        # Seed a directory export cache on j_large before discard -> discard MUST clear it automatically!
        cached_blob, _ = self.jobs.out_blob(j_large)
        cached_blob.close()
        self.assertEqual(self.jobs.export_cache.inspect(j_large)["count"], 2)

        # 4. Discard j_large via /dash/datasets UI (with note & inline confirmation),
        #    verify files deleted, meta.json & log kept, SQLite + marker written, and /dash/jobs renders cleanly!
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            unref = page.locator("#unreferenced-jobs")
            unref.wait_for(state="visible", timeout=10000)
            row = unref.locator(f'tr[data-job="{j_large}"]')
            row.wait_for(state="visible", timeout=10000)
            row.locator("button", has_text="丢弃").click()

            cbox = unref.locator(f'.ds-discard-confirm[data-job="{j_large}"]')
            cbox.wait_for(state="visible", timeout=5000)
            cbox.locator("input.ds-discard-note").fill("画面异常重采")
            cbox.locator("button", has_text=f"确认丢弃 {j_large}").click()

            # Row disappears from unreferenced table and appears in recent discard audit history.
            row.wait_for(state="detached", timeout=15000)
            hist = unref.locator(".ds-discard-history")
            hist.wait_for(state="visible", timeout=10000)
            hist_text = hist.inner_text()
            self.assertIn(j_large, hist_text)
            self.assertIn("画面异常重采", hist_text)
            self.assertIn("dashboard", hist_text)

            # Files under out/ are gone, out/ itself remains an empty dir, meta.json & log are intact!
            jdir = Path(self.jobs.dir) / j_large
            self.assertTrue((jdir / "meta.json").is_file())
            self.assertTrue((jdir / "log").is_file())
            self.assertTrue((jdir / "output_discarded.json").is_file())
            self.assertTrue((jdir / "out").is_dir())
            self.assertEqual(list((jdir / "out").iterdir()), [])
            self.assertEqual(self.jobs.export_cache.inspect(j_large)["count"], 0,
                             "discard must also clear regenerable .outcache files")

            # Audit row persisted in SQLite.
            with sqlite3.connect(os.path.join(self.jobs.data_root, "_results", "dataset_ops.sqlite3")) as db:
                arow = db.execute(
                    "SELECT job_id, actor, deleted_files, deleted_bytes, note FROM job_output_discards WHERE job_id=?",
                    (j_large,),
                ).fetchone()
            self.assertEqual(arow, (j_large, "dashboard", 2, 50000, "画面异常重采"))

            # /dash/jobs opens the discarded job without error, shows discard notice & keeps original succeeded state & log!
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/jobs#job={j_large}")
            notice = page.locator("#job-discard-notice")
            notice.wait_for(state="visible", timeout=10000)
            notice_text = notice.inner_text()
            self.assertIn("输出已丢弃", notice_text)
            self.assertIn("dashboard", notice_text)
            self.assertIn("画面异常重采", notice_text)
            self.assertIn("KiB", notice_text)
            self.assertNotIn("失败", page.locator("#job-state").inner_text())
            self.assertIn("输出已丢弃", page.locator("#job-info").inner_text())
            art_msg = page.locator("#artifact-message", has_text="输出已丢弃")
            art_msg.wait_for(state="visible", timeout=10000)
            self.assertFalse(art_msg.evaluate("el => el.classList.contains('task-error')"))

        # 5. API checks after discard: GET /jobs/<id> carries output_discard, /artifacts returns 200 empty,
        #    and discarding a second time returns 409 already_discarded.
        code, st = self.cli("GET", f"/jobs/{j_large}")
        self.assertEqual(code, 200, st)
        self.assertEqual(st["state"], "finished")
        self.assertEqual(st["output_discard"]["deleted_bytes"], 50000)
        self.assertEqual(st["output_discard"]["deleted_files"], 2)
        self.assertEqual(st["output_discard"]["note"], "画面异常重采")

        code, arts = self.cli("GET", f"/jobs/{j_large}/artifacts")
        self.assertEqual(code, 200, arts)
        self.assertEqual(arts["items"], [])

        code, again = self.cli("POST", f"/jobs/{j_large}/discard-output", {"confirm_job_id": j_large})
        self.assertEqual(code, 409, again)
        self.assertEqual(again["code"], "already_discarded")

        # Direct admin API discard on j_small also works cleanly.
        code, rec = self.cli("POST", f"/jobs/{j_small}/discard-output",
                             {"confirm_job_id": j_small, "note": "cli cleanup"})
        self.assertEqual(code, 200, rec)
        self.assertEqual((rec["actor"], rec["deleted_files"], rec["deleted_bytes"], rec["note"]),
                         ("admin", 1, 1024, "cli cleanup"))

    def test_fail_closed_on_unknown_references_and_raw_manifest_job_refs(self):
        from unittest import mock

        # 1. Job referenced only inside a result's raw manifest text (e.g. external_reference locator)
        #    must ALSO be treated as referenced via JOB_REF_RE scan of results.manifest!
        j_in_text = "c0c0c0c0c0c0"
        self._make_job(j_in_text, {"artifact.bin": b"T" * 2048}, label="in-manifest-text")
        self._register_result(
            "res-text-ref",
            sources=[{"name": "ext", "kind": "external_reference", "locator": f"job:{j_in_text}:artifact.bin"}],
        )

        # 2. Clean unreferenced candidate job
        j_cand = "d0d0d0d0d0d0"
        self._make_job(j_cand, {"blob.raw": b"B" * 4096}, label="candidate-unreg")

        # 3. Registered dataset whose dataset-manifest.json will be made missing / corrupt / oversized
        j_idx = "e0e0e0e0e0e0"
        manifest_file = Path(self.jobs.dir) / j_idx / "out" / "dataset-manifest.json"
        self._make_job(j_idx, {"dataset-manifest.json": json.dumps({"frames": []})}, label="idx-ok")
        self._register_result(
            "ds-broken",
            job_id=j_idx,
            sources=[{"name": "dataset-manifest", "kind": "job_output", "job_id": j_idx, "path": "dataset-manifest.json"}],
            dataset={"name": "ds-broken", "version": "v1", "pairing": "real", "frames": 0, "scenes": 0, "size_bytes": 0},
        )

        # Baseline: j_in_text is protected, j_cand is listed with discard_blocked=False.
        code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        self.assertEqual([it["job_id"] for it in listing["items"]], [j_cand])
        self.assertFalse(listing["discard_blocked"])
        self.assertEqual(listing["unknown_references"], [])

        code, body = self.cli("POST", f"/jobs/{j_in_text}/discard-output", {"confirm_job_id": j_in_text})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "job_referenced")

        # Case A: Oversized manifest (> MANIFEST_READ_LIMIT) -> unknown reference -> 409 references_unknown!
        manifest_file.write_text(json.dumps({"frames": [], "pad": "x" * 200}), encoding="utf-8")
        with mock.patch.object(job_discard, "MANIFEST_READ_LIMIT", 64):
            code, body = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
            self.assertEqual(code, 409, body)
            self.assertEqual(body["code"], "references_unknown")
            self.assertEqual(body["unknown_references"][0]["result_id"], "ds-broken")
            self.assertIn("超过读取上限", body["unknown_references"][0]["reason"])

        # Case B: Corrupt JSON manifest -> unknown reference -> 409 references_unknown!
        manifest_file.write_text("{not valid json", encoding="utf-8")
        code, body = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "references_unknown")
        self.assertIn("解析失败", body["unknown_references"][0]["reason"])

        # Case C: Missing manifest file -> unknown reference -> 409 references_unknown,
        #         listing shows unknown_references + candidates, and UI disables discard button!
        manifest_file.unlink()
        code, body = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "references_unknown")
        self.assertEqual(body["unknown_references"][0]["result_id"], "ds-broken")
        self.assertIn("缺失", body["unknown_references"][0]["reason"])

        code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        self.assertTrue(listing["discard_blocked"])
        self.assertEqual(listing["unknown_reference_count"], 1)
        self.assertEqual(listing["unknown_references"][0]["result_id"], "ds-broken")
        self.assertEqual([it["job_id"] for it in listing["items"]], [j_cand])

        with self._browser_page() as page:
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            unref = page.locator("#unreferenced-jobs")
            unref.wait_for(state="visible", timeout=10000)
            warn = unref.locator(".ds-unknown-refs")
            warn.wait_for(state="visible", timeout=10000)
            self.assertIn("ds-broken", warn.inner_text())
            row = unref.locator(f'tr[data-job="{j_cand}"]')
            row.wait_for(state="visible", timeout=10000)
            self.assertTrue(row.locator("button", has_text="丢弃").is_disabled())

        # Restoring valid manifest immediately unblocks discard (errors are not cached).
        manifest_file.write_text(json.dumps({"frames": []}), encoding="utf-8")
        code, rec = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 200, rec)
        self.assertEqual(rec["deleted_bytes"], 4096)

    def test_gray_layer_evidence_and_fail_closed(self):
        j_ev = "1111aaaa0001"
        j_note = "1111aaaa0002"
        j_cand = "1111aaaa0003"
        for jid in (j_ev, j_note, j_cand):
            self._make_job(jid, {"data.bin": b"x" * 2048})

        db_path = Path(self.jobs.data_root) / "_results" / "dataset_ops.sqlite3"
        with sqlite3.connect(db_path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS gray_layer_versions (
                    layer_id TEXT PRIMARY KEY,
                    source_commit TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    evidence_jobs_json TEXT NOT NULL DEFAULT '[]',
                    registered_by TEXT NOT NULL,
                    registered_at REAL NOT NULL
                )
            """)
            db.execute(
                "INSERT INTO gray_layer_versions "
                "(layer_id, source_commit, sha256, size_bytes, filename, note, evidence_jobs_json, registered_by, registered_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("layer-v1", "0123abcd", "a" * 64, 4096, "libVkLayer_refknobs.so",
                 f"回归备注提及 {j_note}", json.dumps([j_ev]), "admin", 1700000000.0),
            )
            db.commit()

        code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        self.assertEqual([it["job_id"] for it in listing["items"]], [j_cand])
        self.assertFalse(listing["discard_blocked"])

        code, body = self.cli("POST", f"/jobs/{j_ev}/discard-output", {"confirm_job_id": j_ev})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "job_referenced")
        self.assertIn("灰层版本 layer-v1", body["error"])
        self.assertEqual(body["references"][0]["kind"], "gray_layer")

        code, body = self.cli("POST", f"/jobs/{j_note}/discard-output", {"confirm_job_id": j_note})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "job_referenced")
        self.assertIn("灰层版本 layer-v1", body["error"])

        # Corrupt evidence_jobs_json -> fail-closed blocks discarding unrelated j_cand!
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE gray_layer_versions SET evidence_jobs_json = '{bad' WHERE layer_id = 'layer-v1'")
            db.commit()
        code, body = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "references_unknown")
        self.assertEqual(body["unknown_references"][0]["kind"], "gray_layer")

        # Fix JSON -> j_cand can be discarded.
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE gray_layer_versions SET evidence_jobs_json = ? WHERE layer_id = 'layer-v1'",
                       (json.dumps([j_ev]),))
            db.commit()
        code, rec = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 200, rec)

    def test_requirement_evidence_rerun_runs_and_fail_closed(self):
        j_ev = "2222bbbb0001"
        j_rerun = "2222bbbb0002"
        j_fact = "2222bbbb0003"
        j_run = "2222bbbb0004"
        j_cand = "2222bbbb0005"
        for jid in (j_ev, j_rerun, j_fact, j_run, j_cand):
            self._make_job(jid, {"out.bin": b"r" * 2048})

        code, up = self.cli("POST", "/requirements", {
            "id": "req-check-1",
            "group": "测试分组",
            "title": "验证项",
            "status": "met",
            "fact": f"附带核查 {j_fact}",
            "evidence": [{"kind": "job", "id": j_ev, "label": "主验证作业"}],
            "rerun": {"kind": "job_clone", "job_id": j_rerun, "label": "重跑"},
        })
        self.assertEqual(code, 200, up)

        db_path = Path(self.jobs.data_root) / "_results" / "dataset_ops.sqlite3"
        with sqlite3.connect(db_path) as db:
            db.execute(
                "INSERT INTO requirement_runs (run_id, requirement_id, job_id, kind, triggered_at, actor) VALUES (?, ?, ?, ?, ?, ?)",
                ("rr-001", "req-check-1", j_run, "job_clone", 1700000000.0, "admin"),
            )
            db.commit()

        code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        self.assertEqual([it["job_id"] for it in listing["items"]], [j_cand])
        self.assertFalse(listing["discard_blocked"])

        for protected in (j_ev, j_rerun, j_fact, j_run):
            code, body = self.cli("POST", f"/jobs/{protected}/discard-output", {"confirm_job_id": protected})
            self.assertEqual(code, 409, (protected, body))
            self.assertEqual(body["code"], "job_referenced")
            self.assertIn("要求对照 req-check-1", body["error"])

        # Corrupt evidence_json -> fail-closed blocks discarding unrelated j_cand!
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE requirements SET evidence_json = '[broken' WHERE id = 'req-check-1'")
            db.commit()
        code, body = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "references_unknown")
        self.assertEqual(body["unknown_references"][0]["kind"], "requirement")

    def test_research_notes_based_on_attachments_operations_and_fail_closed(self):
        import hashlib
        j_ev = "3333cccc0001"
        j_note_txt = "3333cccc0002"
        j_based = "3333cccc0003"
        j_att_txt = "3333cccc0004"
        j_att_name = "3333cccc0005"
        j_op = "3333cccc0006"
        j_note_id_collision = "3333cccc0007"
        j_cand = "3333cccc0008"
        for jid in (j_ev, j_note_txt, j_att_txt, j_att_name, j_op, j_note_id_collision, j_cand):
            self._make_job(jid, {"out.bin": b"k" * 2048})
        self._make_job(j_based, {"out.bin": b"k" * 2048}, queue_state="done")
        q = self.jobs.dispatch.queue
        with q._transaction(write=True) as db:
            db.execute(
                "UPDATE jobs SET spec = ? WHERE job_id = ?",
                (json.dumps({"bin": "fixture", "argv": ["--test"], "label": "based",
                             "research_id": "res-ref-test", "direction_id": "dir-base-0"}), j_based),
            )

        # Create research, direction with based_on, note with evidence_refs + prose + text/image attachments, and operation.
        code, res_r = self.cli("POST", "/research-state/research/res-ref-test", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-r-1",
            "base_revision": None,
            "data": {"title": "引用测试研究", "objective": "测试研究引用保护"},
        })
        self.assertEqual(code, 201, res_r)

        code, res_d0 = self.cli("POST", "/research-state/direction/dir-base-0", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-d-0",
            "base_revision": None,
            "data": {"research_id": "res-ref-test", "title": "基础方向", "hypothesis": "基线"},
        })
        self.assertEqual(code, 201, res_d0)

        code, res_d = self.cli("POST", "/research-state/direction/dir-ref-1", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-d-1",
            "base_revision": None,
            "data": {
                "research_id": "res-ref-test",
                "title": "衍生方向",
                "hypothesis": "假设",
                "based_on": {"direction_id": "dir-base-0", "job_id": j_based},
            },
        })
        self.assertEqual(code, 201, res_d)

        # Upload a text attachment mentioning j_att_txt and a PNG attachment whose filename contains j_att_name
        att_txt_id = "a" * 32
        att_txt_raw = f"regression report cites {j_att_txt} ok\n".encode("utf-8")
        att_txt_sha = hashlib.sha256(att_txt_raw).hexdigest()
        att_img_id = "b" * 32
        att_img_raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        att_img_sha = hashlib.sha256(att_img_raw).hexdigest()

        st, _, raw = self._raw_post(
            "/research-attachments",
            att_txt_raw,
            headers={
                "Authorization": f"Bearer {core.ADMIN}",
                "X-Expected-Node-ID": self.node_id,
                "Content-Type": "text/plain",
                "X-Attachment-ID": att_txt_id,
                "X-Filename": "report.txt",
            },
        )
        self.assertEqual(st, 201, raw)
        st, _, raw = self._raw_post(
            "/research-attachments",
            att_img_raw,
            headers={
                "Authorization": f"Bearer {core.ADMIN}",
                "X-Expected-Node-ID": self.node_id,
                "Content-Type": "image/png",
                "X-Attachment-ID": att_img_id,
                "X-Filename": f"preview-{j_att_name}.png",
            },
        )
        self.assertEqual(st, 201, raw)

        # Post a note whose ID is n-<j_note_id_collision> (must NOT falsely block j_note_id_collision!),
        # while referencing j_ev structurally, j_note_txt in prose, and both attachments.
        code, res_n = self.cli("POST", f"/research-state/note/n-{j_note_id_collision}", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-n-1",
            "base_revision": None,
            "data": {
                "research_id": "res-ref-test",
                "text": f"回归完成，详见作业 {j_note_txt}（本留言 ID n-{j_note_id_collision}）",
                "evidence_refs": [
                    {"kind": "job", "node_id": self.node_id, "job_id": j_ev, "path": "out.bin"},
                    {"kind": "attachment", "node_id": self.node_id, "attachment_id": att_txt_id,
                     "filename": "report.txt", "content_type": "text/plain", "sha256": att_txt_sha},
                    {"kind": "attachment", "node_id": self.node_id, "attachment_id": att_img_id,
                     "filename": f"preview-{j_att_name}.png", "content_type": "image/png", "sha256": att_img_sha},
                ],
            },
        })
        self.assertEqual(code, 201, res_n)

        # Also insert an operation row referencing j_op in receipt
        rdb_path = Path(self.jobs.data_root) / "_research" / "state.sqlite3"
        with sqlite3.connect(rdb_path) as db:
            db.execute(
                "INSERT INTO operations (id, request, receipt) VALUES (?, ?, ?)",
                ("op-extra-1", json.dumps({"note": "extra"}), json.dumps({"job_id": j_op})),
            )
            db.commit()

        code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        # j_note_id_collision (only appeared as n-<id>) and j_cand remain discardable candidates!
        self.assertEqual(sorted(it["job_id"] for it in listing["items"]), sorted([j_note_id_collision, j_cand]))
        self.assertFalse(listing["discard_blocked"])

        for protected in (j_ev, j_note_txt, j_based, j_att_txt, j_att_name, j_op):
            code, body = self.cli("POST", f"/jobs/{protected}/discard-output", {"confirm_job_id": protected})
            self.assertEqual(code, 409, (protected, body))
            self.assertEqual(body["code"], "job_referenced")
            self.assertIn("研究 ", body["error"])

        # Missing text attachment payload -> fail-closed blocks discarding unrelated j_cand!
        att_payload = Path(self.jobs.data_root) / "_research" / "attachments" / att_txt_id
        saved_bytes = att_payload.read_bytes()
        att_payload.unlink()
        code, body = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "references_unknown")
        self.assertEqual(body["unknown_references"][0]["kind"], "research")

        # Restore attachment payload -> j_cand becomes discardable again
        att_payload.write_bytes(saved_bytes)
        code, rec = self.cli("POST", f"/jobs/{j_cand}/discard-output", {"confirm_job_id": j_cand})
        self.assertEqual(code, 200, rec)

    def test_concurrent_discard_invalidates_inflight_export_cache_and_clears_preexisting(self):
        """Finding 3: an in-flight directory export paused before replace(), between replace() and
        write_json(), or racing on a sibling subpath while a prior cache exists must deliver its
        open FD over HTTP 200 yet leave ZERO `.outcache-*` files on disk after discard succeeds."""
        import io
        import tarfile
        import node_service

        def _http_get_out(path):
            conn = http.client.HTTPConnection(*self.address, timeout=15)
            try:
                conn.request("GET", path, headers={"Authorization": f"Bearer {core.ADMIN}"})
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        # (a) Paused after archive_directory() and BEFORE replace()
        j_before = "f1f1f1f10001"
        payload_a = os.urandom(16_000)
        self._make_job(j_before, {"data.bin": payload_a}, label="race-before-replace")

        entered_a = threading.Event()
        release_a = threading.Event()
        real_archive = node_service.archive_directory

        def pause_after_archive(directory, output, limits=None, space_fd=None):
            sig = real_archive(directory, output, limits=limits, space_fd=space_fd)
            entered_a.set()
            release_a.wait(10)
            return sig

        res_a = {}

        def _dl_a():
            res_a["out"] = _http_get_out(f"/jobs/{j_before}/out")

        with mock.patch.object(node_service, "archive_directory", side_effect=pause_after_archive):
            t_a = threading.Thread(target=_dl_a)
            t_a.start()
            self.assertTrue(entered_a.wait(5))
            code, rec = self.cli("POST", f"/jobs/{j_before}/discard-output", {"confirm_job_id": j_before})
            self.assertEqual(code, 200, rec)
            release_a.set()
            t_a.join(10)

        self.assertEqual(res_a["out"][0], 200)
        with tarfile.open(fileobj=io.BytesIO(res_a["out"][1]), mode="r:gz") as tf:
            self.assertEqual(tf.extractfile("./data.bin").read(), payload_a)
        self.assertEqual(self.jobs.export_cache.inspect(j_before)["count"], 0)
        self.assertEqual(list((Path(self.jobs.dir) / j_before).glob(".outcache-*")), [])

        # (b) Paused AFTER replace(temporary, cache) and BEFORE/DURING write_json(cache + ".json")
        j_mid = "f1f1f1f10002"
        payload_b = os.urandom(16_000)
        self._make_job(j_mid, {"data.bin": payload_b}, label="race-mid-publish")

        entered_b = threading.Event()
        release_b = threading.Event()
        real_write_json = self.jobs._read_root.write_json

        def pause_on_meta(rel, value):
            if rel.startswith(j_mid + "/.outcache-"):
                entered_b.set()
                release_b.wait(10)
            return real_write_json(rel, value)

        res_b = {}

        def _dl_b():
            res_b["out"] = _http_get_out(f"/jobs/{j_mid}/out")

        with mock.patch.object(self.jobs._read_root, "write_json", side_effect=pause_on_meta):
            t_b = threading.Thread(target=_dl_b)
            t_b.start()
            self.assertTrue(entered_b.wait(5))
            code, rec = self.cli("POST", f"/jobs/{j_mid}/discard-output", {"confirm_job_id": j_mid})
            self.assertEqual(code, 200, rec)
            release_b.set()
            t_b.join(10)

        self.assertEqual(res_b["out"][0], 200)
        with tarfile.open(fileobj=io.BytesIO(res_b["out"][1]), mode="r:gz") as tf:
            self.assertEqual(tf.extractfile("./data.bin").read(), payload_b)
        self.assertEqual(self.jobs.export_cache.inspect(j_mid)["count"], 0)
        self.assertEqual(list((Path(self.jobs.dir) / j_mid).glob(".outcache-*")), [])

        # (c) Pre-existing cached sub1 while sub2 holds export_lock -> discard gets export_busy and
        #     queues pending clear; when sub2 finishes, BOTH sub1 and sub2 caches are gone!
        j_sib = "f1f1f1f10003"
        payload_s1, payload_s2 = os.urandom(8_000), os.urandom(8_000)
        self._make_job(j_sib, {"sub1/a.bin": payload_s1, "sub2/b.bin": payload_s2}, label="race-sibling-busy")
        code_s1, _ = _http_get_out(f"/jobs/{j_sib}/out?path=sub1")
        self.assertEqual(code_s1, 200)
        self.assertEqual(self.jobs.export_cache.inspect(j_sib)["count"], 2)

        entered_c = threading.Event()
        release_c = threading.Event()

        def pause_s2(directory, output, limits=None, space_fd=None):
            sig = real_archive(directory, output, limits=limits, space_fd=space_fd)
            entered_c.set()
            release_c.wait(10)
            return sig

        res_c = {}

        def _dl_c():
            res_c["out"] = _http_get_out(f"/jobs/{j_sib}/out?path=sub2")

        with mock.patch.object(node_service, "archive_directory", side_effect=pause_s2):
            t_c = threading.Thread(target=_dl_c)
            t_c.start()
            self.assertTrue(entered_c.wait(5))
            code, rec = self.cli("POST", f"/jobs/{j_sib}/discard-output", {"confirm_job_id": j_sib})
            self.assertEqual(code, 200, rec)
            release_c.set()
            t_c.join(10)

        self.assertEqual(res_c["out"][0], 200)
        with tarfile.open(fileobj=io.BytesIO(res_c["out"][1]), mode="r:gz") as tf:
            self.assertEqual(tf.extractfile("./b.bin").read(), payload_s2)
        self.assertEqual(self.jobs.export_cache.inspect(j_sib)["count"], 0)
        self.assertEqual(list((Path(self.jobs.dir) / j_sib).glob(".outcache-*")), [])

        # (d) Finding 2 (round 2): old/ is cached, new/ holds export_lock, discard-output gets real
        #     export_busy and pauses RIGHT AFTER inspect(clear=True) raises export_busy while new/
        #     finishes and releases export_lock -> because pending clear was registered BEFORE trying
        #     the lock, new/'s teardown still clears old/ and disk has ZERO cache files!
        j_handoff = "f1f1f1f10004"
        payload_old, payload_new = os.urandom(12_000), os.urandom(12_000)
        self._make_job(j_handoff, {"old/a.bin": payload_old, "new/b.bin": payload_new}, label="race-busy-handoff")
        code_old, _ = _http_get_out(f"/jobs/{j_handoff}/out?path=old")
        self.assertEqual(code_old, 200)
        self.assertEqual(self.jobs.export_cache.inspect(j_handoff)["count"], 2)

        new_entered = threading.Event()
        new_release = threading.Event()
        busy_seen = threading.Event()
        busy_resume = threading.Event()
        real_inspect = self.jobs.export_cache.inspect

        def pause_new(directory, output, limits=None, space_fd=None):
            sig = real_archive(directory, output, limits=limits, space_fd=space_fd)
            new_entered.set()
            new_release.wait(10)
            return sig

        def pause_after_busy(jid, *, clear=False):
            try:
                return real_inspect(jid, clear=clear)
            except Exception:
                if clear and jid == j_handoff and not busy_seen.is_set():
                    busy_seen.set()
                    busy_resume.wait(10)
                raise

        res_d_dl = {}
        res_d_disc = {}

        def _dl_d():
            res_d_dl["out"] = _http_get_out(f"/jobs/{j_handoff}/out?path=new")

        def _disc_d():
            res_d_disc["out"] = self.cli("POST", f"/jobs/{j_handoff}/discard-output", {"confirm_job_id": j_handoff})

        with mock.patch.object(node_service, "archive_directory", side_effect=pause_new), \
             mock.patch.object(self.jobs.export_cache, "inspect", side_effect=pause_after_busy):
            t_dl = threading.Thread(target=_dl_d)
            t_dl.start()
            self.assertTrue(new_entered.wait(5))
            t_disc = threading.Thread(target=_disc_d)
            t_disc.start()
            self.assertTrue(busy_seen.wait(5), "discard-output never hit export_busy")
            # Release the last builder while discard-output is paused right after export_busy!
            new_release.set()
            t_dl.join(10)
            busy_resume.set()
            t_disc.join(10)

        self.assertEqual(res_d_disc["out"][0], 200, res_d_disc["out"])
        self.assertEqual(res_d_dl["out"][0], 200)
        with tarfile.open(fileobj=io.BytesIO(res_d_dl["out"][1]), mode="r:gz") as tf:
            self.assertEqual(tf.extractfile("./b.bin").read(), payload_new)
        self.assertEqual(self.jobs.export_cache.inspect(j_handoff)["count"], 0,
                         "last lock-holder must clear pre-existing old/ cache even if discard pauses after export_busy")
        self.assertEqual(list((Path(self.jobs.dir) / j_handoff).glob(".outcache-*")), [])

        # (e) Finding (round 3): A has both old/ and new/ cached; B triggers LRU eviction of ONLY A/old
        #     (which alone satisfies max_bytes), pausing while holding export_lock(A) during unlink.
        #     Meanwhile discard-output on A returns 200 and registers pending clear. When B finishes
        #     evicting A/old, lock_job(A) MUST drain pending clear so BOTH old/ AND new/ are removed!
        import job_export_cache
        j_ev_a, j_ev_b = "f1f1f1f10005", "f1f1f1f10006"
        p_ev_old, p_ev_new, p_ev_b = os.urandom(12_000), os.urandom(12_000), os.urandom(12_000)
        self._make_job(j_ev_a, {"old/a.bin": p_ev_old, "new/b.bin": p_ev_new}, label="race-evict-a")
        self._make_job(j_ev_b, {"b.bin": p_ev_b}, label="race-evict-b")
        orig_max_bytes = self.jobs.export_cache.max_bytes
        self.addCleanup(setattr, self.jobs.export_cache, "max_bytes", orig_max_bytes)

        self.assertEqual(_http_get_out(f"/jobs/{j_ev_a}/out?path=old")[0], 200)
        old_bytes = self.jobs.export_cache.inspect(j_ev_a)["bytes"]
        self.assertEqual(_http_get_out(f"/jobs/{j_ev_a}/out?path=new")[0], 200)
        both_bytes = self.jobs.export_cache.inspect(j_ev_a)["bytes"]
        # Cap holds ~2.4 units: A/old + A/new fit, adding B exceeds cap, evicting A/old alone satisfies cap!
        self.jobs.export_cache.max_bytes = int(both_bytes + old_bytes * 0.4)

        evict_paused = threading.Event()
        evict_resume = threading.Event()
        real_unlink = job_export_cache.os.unlink

        def pause_evict_unlink(name, *args, **kwargs):
            if not evict_paused.is_set() and str(name).endswith(".tar.gz.json"):
                evict_paused.set()
                evict_resume.wait(10)
            return real_unlink(name, *args, **kwargs)

        res_e_b = {}

        def _dl_e_b():
            res_e_b["out"] = _http_get_out(f"/jobs/{j_ev_b}/out")

        with mock.patch.object(job_export_cache.os, "unlink", side_effect=pause_evict_unlink):
            t_eb = threading.Thread(target=_dl_e_b)
            t_eb.start()
            self.assertTrue(evict_paused.wait(5), "B eviction never paused while holding export_lock(A)")
            code_da, rec_da = self.cli("POST", f"/jobs/{j_ev_a}/discard-output", {"confirm_job_id": j_ev_a})
            self.assertEqual(code_da, 200, rec_da)
            evict_resume.set()
            t_eb.join(10)

        self.assertEqual(res_e_b["out"][0], 200)
        with tarfile.open(fileobj=io.BytesIO(res_e_b["out"][1]), mode="r:gz") as tf:
            self.assertEqual(tf.extractfile("./b.bin").read(), p_ev_b)
        self.assertEqual(self.jobs.export_cache.inspect(j_ev_a)["count"], 0,
                         "eviction holding export_lock(A) must drain pending clear and remove A/new too")
        self.assertEqual(list((Path(self.jobs.dir) / j_ev_a).glob(".outcache-*")), [])
        self.assertFalse(self.jobs.export_cache.has_pending_clear(j_ev_a))
        self.assertEqual(self.jobs.export_cache.inspect(j_ev_b)["count"], 2)


def _wait_for_job(jobs, jid, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = jobs.dispatch.queue.get(jid)
        if row and row["state"] == "done":
            return jobs.status(jid)
        time.sleep(0.05)
    raise AssertionError(f"job {jid} did not finish within {timeout}s")


class RmtreeAtTests(unittest.TestCase):
    """`_rmtree_at` must work on Python 3.10 (no shutil.rmtree(dir_fd=)) and never leave `dir_fd`."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "root")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.root)
        os.makedirs(self.outside)
        Path(self.outside, "keep.txt").write_text("keep")
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)

    def test_deletes_nested_tree_and_unlinks_symlinks_without_following(self):
        job = os.path.join(self.root, "j1")
        os.makedirs(os.path.join(job, "out", "deep"))
        Path(job, "out", "deep", "a.bin").write_bytes(b"x" * 10)
        os.symlink(self.outside, os.path.join(job, "out", "link-dir"))
        os.symlink(os.path.join(self.outside, "keep.txt"), os.path.join(job, "link-file"))
        job_discard._rmtree_at("j1", dir_fd=self.fd)
        self.assertFalse(os.path.lexists(job))
        self.assertEqual(Path(self.outside, "keep.txt").read_text(), "keep")

    def test_refuses_symlink_as_target(self):
        os.symlink(self.outside, os.path.join(self.root, "j2"))
        with self.assertRaises(OSError):
            job_discard._rmtree_at("j2", dir_fd=self.fd)
        self.assertEqual(Path(self.outside, "keep.txt").read_text(), "keep")

    def test_missing_target_raises_filenotfound(self):
        with self.assertRaises(FileNotFoundError):
            job_discard._rmtree_at("nope", dir_fd=self.fd)


class JobColdOffloadAndBatchTests(unittest.TestCase):
    cli = core.CoreFlowTests.cli
    _browser_page = core.CoreFlowTests._browser_page
    request = JobDiscardTests.request
    _raw_post = JobDiscardTests._raw_post
    _make_job = JobDiscardTests._make_job
    _register_result = JobDiscardTests._register_result

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.archive = self.tmp / "dataset-archive"
        (self.archive / "frames").mkdir(parents=True)
        self.cold_dir = self.tmp / "cold-storage"
        self.cold_dir.mkdir(parents=True)
        self.storage_config = self.tmp / "storage.json"
        self.storage_config.write_text(json.dumps({
            "schema": "hgamey/dataset-storage@1",
            "targets": [{
                "id": "cold-share", "name": "冷存储", "role": "cold", "kind": "directory",
                "modes": ["sync", "move"], "layout": "archive_frames", "path": str(self.cold_dir),
                "min_free_bytes": 0,
            }],
        }), encoding="utf-8")

        self.archive_root = SafeRoot(str(self.archive))
        self.addCleanup(self.archive_root.close)
        self.jobs = Jobs(
            root, {"fixture": (sys.executable, root)}, data_dir=root,
            dataset_archive=self.archive_root, dataset_storage_config=str(self.storage_config),
        )
        self.addCleanup(self.jobs._read_root.close)

        def stop_workers():
            if getattr(self.jobs, "dataset_storage", None) is not None:
                self.jobs.dataset_storage.close()
            self.jobs.dispatch.close()
            for row in self.jobs.dispatch.queue.rows():
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and job_runtime.runner_alive(self.jobs._read_root, row["job_id"]):
                    time.sleep(0.05)

        self.addCleanup(stop_workers)
        self.lease_snapshot = {"status": "clear", "entries": [], "error": None}
        self.jobs.leases.snapshot = lambda **kw: dict(self.lease_snapshot)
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

    def test_offload_to_cold_verify_restore_and_jobs_page_ui(self):
        j_off = "111111111111"
        j_ref = "222222222222"
        payload_a = b"A" * 24000
        payload_b = b"B" * 6000
        self._make_job(j_off, {"run/frame.bin": payload_a, "run/note.txt": payload_b}, label="研究产物待迁冷存储")
        self._make_job(j_ref, {"summary.json": b'{"ok":true}'}, label="已登记结果作业")
        self._register_result("res-ref", job_id=j_ref)

        # Agent token must receive 403 on all offload / restore / batch / archive-discard endpoints.
        self.jobs.agents.create({"name": "agent-off"})
        agent_tok = self.jobs.agents.issue_token("agent-off")["token"]
        agent_hdr = {"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"}
        for path, body in (
            (f"/jobs/{j_off}/offload-output", {"confirm_job_id": j_off}),
            (f"/jobs/{j_off}/restore-output", {"confirm_job_id": j_off}),
            ("/jobs/cleanup/batch", {"action": "offload", "job_ids": [j_off], "confirm_count": 1}),
            ("/archive-trees/datasets/discard", {"confirm_tree_name": "datasets"}),
        ):
            code, _, raw = self._raw_post(path, json.dumps(body).encode(), headers=agent_hdr)
            self.assertEqual(code, 403, (path, raw))
            self.assertEqual(json.loads(raw).get("code"), "admin_required")

        # Referenced job cannot be offloaded (409 job_referenced).
        code, err = self.cli("POST", f"/jobs/{j_ref}/offload-output", {"confirm_job_id": j_ref})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "job_referenced")

        # Missing confirmation -> 400.
        code, err = self.cli("POST", f"/jobs/{j_off}/offload-output", {"confirm_job_id": "wrong"})
        self.assertEqual(code, 400, err)

        # Offload j_off to cold-share -> worker copies, verifies, removes center out/, writes audit.
        code, started = self.cli("POST", f"/jobs/{j_off}/offload-output", {
            "confirm_job_id": j_off, "note": "保留研究产物到冷存储",
        })
        self.assertEqual(code, 202, started)
        done = _wait_for_job(self.jobs, started["job"]["id"])
        self.assertEqual(done.get("outcome"), "succeeded", done)

        # Cold copy verified byte-for-byte; center out/ emptied; marker & meta record per-file sha256.
        cold_out = self.cold_dir / "job-outputs" / j_off / "out"
        self.assertEqual((cold_out / "run" / "frame.bin").read_bytes(), payload_a)
        self.assertEqual((cold_out / "run" / "note.txt").read_bytes(), payload_b)
        cold_meta_path = self.cold_dir / "job-outputs" / j_off / "offload-meta.json"
        self.assertTrue(cold_meta_path.is_file())
        jdir = Path(self.jobs.dir) / j_off
        self.assertEqual(list((jdir / "out").iterdir()), [])
        self.assertTrue((jdir / "meta.json").is_file())
        marker_path = jdir / "output_offloaded.json"
        self.assertTrue(marker_path.is_file())
        expected_files = {
            "run/frame.bin": {"bytes": len(payload_a), "sha256": hashlib.sha256(payload_a).hexdigest()},
            "run/note.txt": {"bytes": len(payload_b), "sha256": hashlib.sha256(payload_b).hexdigest()},
        }
        self.assertEqual(json.loads(marker_path.read_text(encoding="utf-8")).get("files"), expected_files)
        self.assertEqual(json.loads(cold_meta_path.read_text(encoding="utf-8")).get("files"), expected_files)

        # GET /jobs/<id> exposes output_offload location & retrieval metadata.
        code, st = self.cli("GET", f"/jobs/{j_off}")
        self.assertEqual(code, 200, st)
        off = st["output_offload"]
        self.assertEqual(off["target_id"], "cold-share")
        self.assertEqual(off["target_name"], "冷存储")
        self.assertEqual(off["rel_path"], f"job-outputs/{j_off}/out")
        self.assertEqual(off["offloaded_files"], 2)
        self.assertEqual(off["offloaded_bytes"], len(payload_a) + len(payload_b))
        self.assertEqual(off["note"], "保留研究产物到冷存储")
        self.assertTrue(off["can_restore"])

        # /dash/jobs shows where output now lives, how to retrieve it, and the restore button.
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/jobs#job={j_off}")
            notice = page.locator("#job-discard-notice")
            notice.wait_for(state="visible", timeout=10000)
            ntext = notice.inner_text()
            self.assertIn("输出已迁至冷存储", ntext)
            self.assertIn("冷存储", ntext)
            self.assertIn(f"job-outputs/{j_off}/out", ntext)
            notice.locator("button", has_text="从冷存储取回").wait_for(state="visible", timeout=5000)
            info_text = page.locator("#job-info").inner_text()
            self.assertIn("输出位置", info_text)
            self.assertIn("取回方式", info_text)

        # Restore back to center -> files restored, marker removed, restored audit row recorded.
        code, r_start = self.cli("POST", f"/jobs/{j_off}/restore-output", {"confirm_job_id": j_off})
        self.assertEqual(code, 202, r_start)
        r_done = _wait_for_job(self.jobs, r_start["job"]["id"])
        self.assertEqual(r_done.get("outcome"), "succeeded", r_done)
        self.assertEqual((jdir / "out" / "run" / "frame.bin").read_bytes(), payload_a)
        self.assertEqual((jdir / "out" / "run" / "note.txt").read_bytes(), payload_b)
        self.assertFalse((jdir / "output_offloaded.json").exists())
        code, st2 = self.cli("GET", f"/jobs/{j_off}")
        self.assertNotIn("output_offload", st2)
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            modes = [r[0] for r in db.execute(
                "SELECT mode FROM job_output_offloads WHERE job_id=? ORDER BY at ASC", (j_off,)
            ).fetchall()]
        self.assertEqual(modes, ["full", "restored"])

    def test_purged_capture_leftover_offload_and_discard_preserve_result_sources(self):
        j_cap = "333333333333"
        j_cap_direct = "333333333334"
        j_man_raw = "444444444444"
        j_man_cmp = "555555555555"
        j_active_cap = "666666666666"
        j_man_act = "777777777777"

        # Two purged capture jobs: manifest raw files `capture/f0001.raw` are ALREADY deleted (purged),
        # `gi_replay/report.json` is referenced by ds-compact's result.sources (must be preserved!),
        # and `gi_replay/burst/extra.raw` + `f1.replay.json` are unreferenced leftovers (~35 KB).
        report_bytes = b'{"frames":1,"ok":true}'
        extra_raw = b"X" * 30000
        replay_json = b'{"step":1}' * 500
        for jid, lbl in ((j_cap, "波1正式采集（已purge-迁冷测）"), (j_cap_direct, "波1正式采集（已purge-直丢测）")):
            self._make_job(jid, {
                "gi_replay/report.json": report_bytes,
                "gi_replay/burst/extra.raw": extra_raw,
                "gi_replay/burst/f1.replay.json": replay_json,
            }, label=lbl)
        raw_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_cap, j_cap_direct],
            "frames": [
                {
                    "frame": "f0001", "job": j_cap,
                    "tiers": {"8x4": {"tonemapped": {"path": f"job:{j_cap}:capture/f0001.raw", "bytes": 128}}},
                },
                {
                    "frame": "f0002", "job": j_cap_direct,
                    "tiers": {"8x4": {"tonemapped": {"path": f"job:{j_cap_direct}:capture/f0002.raw", "bytes": 128}}},
                },
            ],
        }
        self._make_job(j_man_raw, {"dataset-manifest.json": json.dumps(raw_manifest)})
        self._register_result("ds-raw-purged", job_id=j_cap, dataset={"name": "波1", "version": "1", "pairing": "real"},
                              sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_raw,
                                        "path": "dataset-manifest.json"}])
        cmp_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_cap, j_cap_direct],
            "frames": [
                {
                    "frame": "f0001", "job": j_cap,
                    "tiers": {"8x4": {"tonemapped": {"path": "archive:frames/f1/8x4/tonemapped.png", "bytes": 64}}},
                },
                {
                    "frame": "f0002", "job": j_cap_direct,
                    "tiers": {"8x4": {"tonemapped": {"path": "archive:frames/f2/8x4/tonemapped.png", "bytes": 64}}},
                },
            ],
        }
        self._make_job(j_man_cmp, {"dataset-manifest.json": json.dumps(cmp_manifest)})
        self._register_result(
            "ds-compact", job_id=j_man_cmp,
            dataset={"name": "波1", "version": "1-compact", "pairing": "real"},
            supersedes=["ds-raw-purged"],
            sources=[
                {"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_cmp, "path": "dataset-manifest.json"},
                {"kind": "job_output", "name": "job-report-1", "job_id": j_cap, "path": "gi_replay/report.json"},
                {"kind": "job_output", "name": "job-report-2", "job_id": j_cap_direct, "path": "gi_replay/report.json"},
            ],
        )

        # Active (unpurged) capture job: raw file still exists on disk -> must NOT appear as leftover!
        self._make_job(j_active_cap, {"capture/f0001.raw": b"R" * 128, "extra.bin": b"E" * 9000}, label="未purge采集")
        act_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_active_cap],
            "frames": [{
                "frame": "f0001", "job": j_active_cap,
                "tiers": {"8x4": {"tonemapped": {"path": f"job:{j_active_cap}:capture/f0001.raw", "bytes": 128}}},
            }],
        }
        self._make_job(j_man_act, {"dataset-manifest.json": json.dumps(act_manifest)})
        self._register_result("ds-raw-active", job_id=j_active_cap,
                              dataset={"name": "活跃集", "version": "1", "pairing": "real"},
                              sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_act,
                                        "path": "dataset-manifest.json"}])

        # Listing shows j_cap & j_cap_direct in purged_leftover_items (not j_active_cap), with protected_files=1 & can_discard=True.
        code, listing = self.cli("GET", "/jobs/unreferenced-outputs?category=purged_capture_leftover")
        self.assertEqual(code, 200, listing)
        leftovers = listing["purged_leftover_items"]
        self.assertEqual({x["job_id"] for x in leftovers}, {j_cap, j_cap_direct})
        item = next(x for x in leftovers if x["job_id"] == j_cap)
        self.assertEqual(item["category"], "purged_capture_leftover")
        self.assertEqual(item["reclaimable_bytes"], len(extra_raw) + len(replay_json))
        self.assertEqual(item["protected_files"], 1)
        self.assertTrue(item["can_offload"])
        self.assertTrue(item["can_discard"])

        # Active unpurged capture job MUST still be refused (409 job_referenced) on discard AND offload!
        code, err_act = self.cli("POST", f"/jobs/{j_active_cap}/discard-output", {"confirm_job_id": j_active_cap})
        self.assertEqual(code, 409, err_act)
        self.assertEqual(err_act["code"], "job_referenced")

        # 1) Direct center discard of j_cap_direct deletes ONLY leftovers and preserves gi_replay/report.json!
        code, disc_dir = self.cli("POST", f"/jobs/{j_cap_direct}/discard-output", {
            "confirm_job_id": j_cap_direct, "note": "清理已精简拒收残留",
        })
        self.assertEqual(code, 200, disc_dir)
        self.assertEqual(disc_dir["mode"], "leftover")
        self.assertEqual(disc_dir["protected_files"], 1)
        self.assertEqual(disc_dir["deleted_files"], 2)
        self.assertEqual(disc_dir["deleted_bytes"], len(extra_raw) + len(replay_json))
        jdir2 = Path(self.jobs.dir) / j_cap_direct / "out"
        self.assertEqual((jdir2 / "gi_replay" / "report.json").read_bytes(), report_bytes)
        self.assertFalse((jdir2 / "gi_replay" / "burst").exists())
        # Protected file remains on center -> do NOT write output_discarded.json claiming entire out/ is gone.
        self.assertFalse((Path(self.jobs.dir) / j_cap_direct / "output_discarded.json").exists())
        # Repeating center discard returns 409 already_discarded.
        code, err_dup = self.cli("POST", f"/jobs/{j_cap_direct}/discard-output", {"confirm_job_id": j_cap_direct})
        self.assertEqual(code, 409, err_dup)
        self.assertEqual(err_dup["code"], "already_discarded")

        # 2) Offload j_cap -> moves ONLY non-protected leftovers and preserves gi_replay/report.json on center!
        code, started = self.cli("POST", f"/jobs/{j_cap}/offload-output", {"confirm_job_id": j_cap})
        self.assertEqual(code, 202, started)
        self.assertEqual(started["mode"], "leftover")
        done = _wait_for_job(self.jobs, started["job"]["id"])
        self.assertEqual(done.get("outcome"), "succeeded", done)

        jdir = Path(self.jobs.dir) / j_cap / "out"
        self.assertEqual((jdir / "gi_replay" / "report.json").read_bytes(), report_bytes)
        self.assertFalse((jdir / "gi_replay" / "burst" / "extra.raw").exists())
        cold_out = self.cold_dir / "job-outputs" / j_cap / "out"
        self.assertEqual((cold_out / "gi_replay" / "burst" / "extra.raw").read_bytes(), extra_raw)
        self.assertEqual((cold_out / "gi_replay" / "burst" / "f1.replay.json").read_bytes(), replay_json)
        self.assertFalse((cold_out / "gi_replay" / "report.json").exists())

        code, st = self.cli("GET", f"/jobs/{j_cap}")
        self.assertEqual(st["output_offload"]["mode"], "leftover")
        self.assertEqual(st["output_offload"]["protected_files"], 1)
        self.assertEqual(st["output_offload"]["offloaded_files"], 2)
        self.assertTrue(st["output_offload"]["can_discard"])

        # Default scope="center" after offload MUST refuse with output_offloaded (never silently wipe cold!).
        code, err2 = self.cli("POST", f"/jobs/{j_cap}/discard-output", {"confirm_job_id": j_cap})
        self.assertEqual(code, 409, err2)
        self.assertEqual(err2["code"], "output_offloaded")
        self.assertTrue((cold_out / "gi_replay" / "burst" / "extra.raw").is_file())

        # Offloaded leftover copy appears in category=offloaded_job and can be discarded with scope="cold"
        # while preserving center gi_replay/report.json!
        code, off_list = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, off_list)
        self.assertEqual([x["job_id"] for x in off_list["cleanup_items"]], [j_cap])
        self.assertEqual([x["job_id"] for x in off_list["offloaded_job_items"]], [j_cap])
        self.assertEqual(off_list["cleanup_items"][0]["offload_mode"], "leftover")
        self.assertTrue(off_list["cleanup_items"][0]["can_discard"])

        code, cold_disc = self.cli("POST", f"/jobs/{j_cap}/discard-output", {
            "confirm_job_id": j_cap, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 200, cold_disc)
        self.assertEqual(cold_disc["mode"], "leftover")
        self.assertEqual(cold_disc["scope"], "cold")
        self.assertFalse((self.cold_dir / "job-outputs" / j_cap).exists())
        self.assertEqual((jdir / "gi_replay" / "report.json").read_bytes(), report_bytes)

    def test_legacy_archive_hardlink_tree_and_batch_filters_offload_discard_ui(self):
        # Populate frames/ + legacy datasets/ hardlink tree (10 KB hardlinked to frames/ + 2 KB unique orphan).
        frame_file = self.archive / "frames" / "f0001" / "8x4" / "tonemapped.png"
        frame_file.parent.mkdir(parents=True, exist_ok=True)
        frame_bytes = b"F" * 10000
        frame_file.write_bytes(frame_bytes)
        legacy_dir = self.archive / "datasets" / "old-manual-ds" / "f0001" / "8x4"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        os.link(frame_file, legacy_dir / "tonemapped.png")
        (self.archive / "datasets" / "old-manual-ds" / "orphan.bin").write_bytes(b"O" * 2000)

        # Create 3 unreferenced jobs with distinct sizes & completion dates.
        j_old_big = "aaaa11110001"
        j_old_small = "aaaa11110002"
        j_new_big = "aaaa11110003"
        ts_old = 1796083200.0  # 2026-12-01 UTC
        ts_new = 1797206400.0  # 2026-12-14 UTC
        self._make_job(j_old_big, {"big.bin": b"1" * 40000}, ended=ts_old, label="旧大作业")
        self._make_job(j_old_small, {"small.bin": b"2" * 5000}, ended=ts_old, label="旧小作业")
        self._make_job(j_new_big, {"newbig.bin": b"3" * 50000}, ended=ts_new, label="新大作业")

        # 1. Verify legacy archive tree accounting (apparent 12 KB, shared 10 KB, reclaimable 2 KB).
        code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        legacy = listing["legacy_archive_items"]
        self.assertEqual(len(legacy), 1, legacy)
        self.assertEqual(legacy[0]["tree_name"], "datasets")
        self.assertEqual(legacy[0]["apparent_bytes"], 12000)
        self.assertEqual(legacy[0]["shared_with_frames_bytes"], 10000)
        self.assertEqual(legacy[0]["reclaimable_bytes"], 2000)
        self.assertFalse(legacy[0]["can_offload"])
        self.assertTrue(legacy[0]["can_discard"])

        # 2. Filter by min_bytes + ended_before -> selects ONLY j_old_big.
        code, filtered = self.cli(
            "GET", "/jobs/unreferenced-outputs?category=unreferenced_job&min_bytes=10000&ended_before=2026-12-10"
        )
        self.assertEqual(code, 200, filtered)
        self.assertEqual([x["job_id"] for x in filtered["cleanup_items"]], [j_old_big])

        # 3. Batch offload guards & execution (per-job audit rows).
        code, err = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "offload", "job_ids": [j_old_big, j_old_small], "confirm_count": 1,
        })
        self.assertEqual(code, 400, err)
        code, err = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "offload", "job_ids": [j_old_big], "archive_trees": ["datasets"], "confirm_count": 2,
        })
        self.assertEqual(code, 409, err)

        code, boff = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "offload", "job_ids": [j_old_big, j_old_small], "confirm_count": 2, "note": "12月1日前批量归档",
        })
        self.assertEqual(code, 202, boff)
        self.assertEqual(boff["count"], 2)
        self.assertEqual(boff["reclaimable_bytes"], 45000)
        done = _wait_for_job(self.jobs, boff["job"]["id"])
        self.assertEqual(done.get("outcome"), "succeeded", done)
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            rows = db.execute(
                "SELECT job_id, offloaded_bytes, note FROM job_output_offloads ORDER BY job_id ASC"
            ).fetchall()
        self.assertEqual(rows, [(j_old_big, 40000, "12月1日前批量归档"), (j_old_small, 5000, "12月1日前批量归档")])

        # 4. Playwright UI: batch discard j_new_big + legacy archive `datasets/` in one confirmation,
        #    showing count, apparent bytes, and real reclaimable bytes; frames/ stays untouched!
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            unref = page.locator("#unreferenced-jobs")
            unref.wait_for(state="visible", timeout=10000)
            unref.locator(f'tr[data-job="{j_new_big}"] input.ds-cleanup-check').check()
            unref.locator('tr[data-archive-tree="datasets"] input.ds-cleanup-check').check()
            unref.locator("button.ds-batch-discard-btn").click()
            cbox = unref.locator(".ds-batch-confirm")
            cbox.wait_for(state="visible", timeout=5000)
            ctext = cbox.inner_text()
            self.assertIn("共 2 项", ctext)
            self.assertIn("表观", ctext)
            self.assertIn("真实可释放", ctext)
            cbox.locator("input.ds-discard-note").fill("批量清垃圾与旧硬链接树")
            cbox.locator("button", has_text="确认批量丢弃（2 项）").click()
            unref.locator(".ds-discard-history").wait_for(state="visible", timeout=10000)
            htext = unref.locator(".ds-discard-history").inner_text()
            self.assertIn(j_new_big, htext)
            self.assertIn("archive/datasets/", htext)

        # Verify datasets/ deleted, frames/ intact, and individual audit rows exist in both tables!
        self.assertFalse((self.archive / "datasets").exists())
        self.assertEqual(frame_file.read_bytes(), frame_bytes)
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            j_disc = db.execute("SELECT job_id, deleted_bytes FROM job_output_discards").fetchall()
            a_disc = db.execute(
                "SELECT tree_name, apparent_bytes, reclaimable_bytes, note FROM archive_tree_discards"
            ).fetchall()
        self.assertEqual(j_disc, [(j_new_big, 50000)])
        self.assertEqual(a_disc, [("datasets", 12000, 2000, "批量清垃圾与旧硬链接树")])

    def test_restore_detects_corrupted_or_missing_cold_copy_via_sha256(self):
        j_chk = "bbbb22220001"
        data_a = b"A" * 8192
        data_b = b"B" * 4096
        self._make_job(j_chk, {"sub/a.bin": data_a, "sub/b.bin": data_b}, label="冷存储校验测试")

        code, started = self.cli("POST", f"/jobs/{j_chk}/offload-output", {"confirm_job_id": j_chk})
        self.assertEqual(code, 202, started)
        self.assertEqual(_wait_for_job(self.jobs, started["job"]["id"]).get("outcome"), "succeeded")

        cold_out = self.cold_dir / "job-outputs" / j_chk / "out"
        cold_a = cold_out / "sub" / "a.bin"
        cold_b = cold_out / "sub" / "b.bin"
        jdir = Path(self.jobs.dir) / j_chk

        # 1. Silent 1-byte bitflip on cold storage (exact same byte size!) -> restore MUST fail on SHA-256!
        corrupted = bytearray(data_a)
        corrupted[100] ^= 0xFF
        cold_a.write_bytes(bytes(corrupted))
        code, r1 = self.cli("POST", f"/jobs/{j_chk}/restore-output", {"confirm_job_id": j_chk})
        self.assertEqual(code, 202, r1)
        done1 = _wait_for_job(self.jobs, r1["job"]["id"])
        self.assertEqual(done1.get("outcome"), "failed", done1)
        log1 = (Path(self.jobs.dir) / r1["job"]["id"] / "log").read_text(encoding="utf-8", errors="ignore")
        self.assertIn("SHA-256 不一致", log1)
        self.assertIn("sub/a.bin", log1)
        self.assertTrue((jdir / "output_offloaded.json").is_file())
        self.assertFalse((jdir / "out" / "sub" / "a.bin").exists())
        code, st1 = self.cli("GET", f"/jobs/{j_chk}")
        self.assertIn("output_offload", st1)

        # 2. Repair a.bin but remove b.bin on cold storage -> restore MUST fail reporting missing file!
        cold_a.write_bytes(data_a)
        cold_b.unlink()
        code, r2 = self.cli("POST", f"/jobs/{j_chk}/restore-output", {"confirm_job_id": j_chk})
        self.assertEqual(code, 202, r2)
        done2 = _wait_for_job(self.jobs, r2["job"]["id"])
        self.assertEqual(done2.get("outcome"), "failed", done2)
        log2 = (Path(self.jobs.dir) / r2["job"]["id"] / "log").read_text(encoding="utf-8", errors="ignore")
        self.assertIn("缺失文件", log2)
        self.assertIn("sub/b.bin", log2)
        self.assertTrue((jdir / "output_offloaded.json").is_file())

        # 3. Repair b.bin -> restore succeeds with sha256_verified=True!
        cold_b.write_bytes(data_b)
        code, r3 = self.cli("POST", f"/jobs/{j_chk}/restore-output", {"confirm_job_id": j_chk})
        self.assertEqual(code, 202, r3)
        done3 = _wait_for_job(self.jobs, r3["job"]["id"])
        self.assertEqual(done3.get("outcome"), "succeeded", done3)
        rep3 = json.loads((Path(self.jobs.dir) / r3["job"]["id"] / "out" / "offload-report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep3["records"][0]["sha256_verified"])
        self.assertEqual((jdir / "out" / "sub" / "a.bin").read_bytes(), data_a)
        self.assertEqual((jdir / "out" / "sub" / "b.bin").read_bytes(), data_b)
        self.assertFalse((jdir / "output_offloaded.json").exists())

    def test_offload_single_batch_and_worker_enforce_target_min_free_bytes_fail_closed(self):
        import dataset_storage

        j1 = "cccc33330001"
        j2 = "cccc33330002"
        self._make_job(j1, {"a.bin": b"X" * 20000}, label="迁冷空间单条测试")
        self._make_job(j2, {"b.bin": b"Y" * 20000}, label="迁冷空间批量测试")

        floor = 60 << 30
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = floor
        cfg = json.loads(self.storage_config.read_text(encoding="utf-8"))
        cfg["targets"][0]["min_free_bytes"] = floor
        self.storage_config.write_text(json.dumps(cfg), encoding="utf-8")

        def make_probe(free_bytes, *, ok=True, error=None):
            return lambda target, **kw: {
                "ok": ok, "free_bytes": free_bytes if ok else None,
                "total_bytes": (1 << 40) if ok else None,
                "min_free_bytes": target["min_free_bytes"],
                "below_floor": (not ok) or (free_bytes < target["min_free_bytes"]),
                "checked_at": time.time(), "error": error,
            }

        # Compute exact plain byte estimate and 10% safety margin for j1 and j2.
        cold_t = self.jobs.dataset_storage._by_id["cold-share"]
        est1 = job_discard._inventory_offload_entry({"job_id": j1, "mode": "full"}, cold_t, self.jobs.dir)[6]
        est2 = job_discard._inventory_offload_entry({"job_id": j2, "mode": "full"}, cold_t, self.jobs.dir)[6]
        req1 = dataset_storage.apply_space_margin(est1)
        req_batch = dataset_storage.apply_space_margin(est1 + est2)
        self.assertGreaterEqual(est1, 20000)
        self.assertGreater(req1, est1)

        # 1. Single offload rejected 409 target_space_insufficient when free - ceil(est * 1.1) < floor
        #    (even when free - est >= floor, verifying the 10% safety margin!).
        for tight_free in (floor + est1, floor + req1 - 1):
            with mock.patch.object(dataset_storage, "probe_target_space", side_effect=make_probe(tight_free)):
                code, err = self.cli("POST", f"/jobs/{j1}/offload-output", {"confirm_job_id": j1})
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "target_space_insufficient")
            self.assertEqual(err["free_bytes"], tight_free)
            self.assertEqual(err["estimated_bytes"], est1)
            self.assertEqual(err["required_bytes"], req1)
            self.assertEqual(err["min_free_bytes"], floor)
            self.assertIn("剩余", err["error"])
            self.assertIn("需要", err["error"])
            self.assertIn("保底", err["error"])

        # 2. Fail-closed when statvfs probe fails.
        with mock.patch.object(
            dataset_storage, "probe_target_space",
            side_effect=make_probe(None, ok=False, error="无法读取存储目录剩余空间"),
        ):
            code, err = self.cli("POST", f"/jobs/{j1}/offload-output", {"confirm_job_id": j1})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "target_space_insufficient")
        self.assertIsNone(err["free_bytes"])

        # 3. Batch offload rejected when sum of batch * 1.1 exceeds budget even if one job would fit!
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=make_probe(floor + req_batch - 1)):
            code, err = self.cli("POST", "/jobs/cleanup/batch", {
                "action": "offload", "job_ids": [j1, j2], "confirm_count": 2,
            })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "target_space_insufficient")
        self.assertEqual(err["estimated_bytes"], est1 + est2)
        self.assertEqual(err["required_bytes"], req_batch)

        # 4. GET /jobs/unreferenced-outputs exposes cold_targets space & min_free_bytes.
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=make_probe(floor + req1 + 1000)):
            self.jobs.dataset_storage.invalidate_space_cache()
            code, listing = self.cli("GET", "/jobs/unreferenced-outputs")
        self.assertEqual(code, 200, listing)
        ct = listing["cold_targets"][0]
        self.assertEqual(ct["min_free_bytes"], floor)
        self.assertEqual(ct["space"]["free_bytes"], floor + req1 + 1000)
        self.assertFalse(ct["space"]["below_floor"])

        # 5. Worker-side pre-start check enforces the same 10% safety margin and leaves center & cold untouched!
        plan_id = self.jobs.job_discard._write_offload_plan({
            "schema": job_discard.OFFLOAD_SCHEMA,
            "mode": "offload-batch", "target_id": "cold-share", "target_name": "冷存储",
            "actor": "admin", "note": None,
            "jobs": [{"job_id": j1, "mode": "full", "protected_paths": [], "apparent_bytes": 20000, "reclaimable_bytes": 20000, "files": 1}],
        })
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=make_probe(floor + est1)):
            with self.assertRaises(job_discard.DiscardError) as ctx:
                job_discard.run_offload_worker(
                    "offload-batch", "cold-share", plan_id, str(self.tmp / "off_toctou"),
                    self.jobs.data_root, self.jobs.dir, str(self.storage_config), "ff1100000001",
                )
        self.assertEqual(ctx.exception.code, "target_space_insufficient")
        self.assertTrue((Path(self.jobs.dir) / j1 / "out" / "a.bin").is_file(), "center output must remain intact")
        self.assertFalse((self.cold_dir / "job-outputs" / j1).exists(), "nothing written to cold storage")

        # 6. Restore is NOT blocked by cold target min_free_bytes!
        cfg["targets"][0]["min_free_bytes"] = 0
        self.storage_config.write_text(json.dumps(cfg), encoding="utf-8")
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = 0
        code, off_ok = self.cli("POST", f"/jobs/{j1}/offload-output", {"confirm_job_id": j1})
        self.assertEqual(code, 202, off_ok)
        self.assertEqual(_wait_for_job(self.jobs, off_ok["job"]["id"]).get("outcome"), "succeeded")

        cfg["targets"][0]["min_free_bytes"] = floor
        self.storage_config.write_text(json.dumps(cfg), encoding="utf-8")
        self.jobs.dataset_storage._targets[0]["min_free_bytes"] = floor
        with mock.patch.object(dataset_storage, "probe_target_space", side_effect=make_probe(0)):
            code, rst_ok = self.cli("POST", f"/jobs/{j1}/restore-output", {"confirm_job_id": j1})
        self.assertEqual(code, 202, rst_ok)
        self.assertEqual(_wait_for_job(self.jobs, rst_ok["job"]["id"]).get("outcome"), "succeeded")
        self.assertTrue((Path(self.jobs.dir) / j1 / "out" / "a.bin").is_file())

    def test_discard_cold_offloaded_job_outputs_guards_batch_restore_and_ui(self):
        import dataset_storage

        j_single = "dddd44440001"
        j_batch_1 = "dddd44440002"
        j_batch_2 = "dddd44440003"
        j_ref = "dddd44440004"
        j_restored = "dddd44440005"
        j_symlink = "dddd44440006"
        for jid, size_n, lbl in (
            (j_single, 30000, "单条冷副本丢弃测试"),
            (j_batch_1, 20000, "批量冷副本丢弃1"),
            (j_batch_2, 15000, "批量冷副本丢弃2"),
            (j_ref, 12000, "迁出后被引用保护测试"),
            (j_restored, 10000, "取回后再丢弃双端清理测试"),
            (j_symlink, 8000, "冷副本符号链接拒绝测试"),
        ):
            self._make_job(jid, {"sub/data.bin": b"Q" * size_n}, label=lbl)

        # Offload all 6 unreferenced jobs to cold storage.
        code, boff = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "offload",
            "job_ids": [j_single, j_batch_1, j_batch_2, j_ref, j_restored, j_symlink],
            "confirm_count": 6,
            "note": "测试批量迁冷存储",
        })
        self.assertEqual(code, 202, boff)
        self.assertEqual(_wait_for_job(self.jobs, boff["job"]["id"]).get("outcome"), "succeeded")

        # Restore j_restored so center out/ has the files again while cold copy still exists on disk!
        code, rst = self.cli("POST", f"/jobs/{j_restored}/restore-output", {"confirm_job_id": j_restored})
        self.assertEqual(code, 202, rst)
        self.assertEqual(_wait_for_job(self.jobs, rst["job"]["id"]).get("outcome"), "succeeded")
        self.assertTrue((Path(self.jobs.dir) / j_restored / "out" / "sub" / "data.bin").is_file())
        self.assertTrue((self.cold_dir / "job-outputs" / j_restored / "out" / "sub" / "data.bin").is_file())

        # Reference j_ref AFTER offload via a requirement evidence link -> must fail closed on discard!
        code, req_up = self.cli("POST", "/requirements", {
            "id": "req-cold-ref",
            "group": "测试分组",
            "title": "冷副本引用保护",
            "status": "met",
            "fact": f"引用 {j_ref}",
            "evidence": [{"kind": "job", "id": j_ref, "label": "冷副本证据"}],
        })
        self.assertEqual(code, 200, req_up)

        # 1. Non-admin agent token cannot discard an offloaded job -> 403 admin_required.
        self.jobs.agents.create({"name": "agent-cold-disc"})
        agent_tok = self.jobs.agents.issue_token("agent-cold-disc")["token"]
        code, _, raw = self._raw_post(
            f"/jobs/{j_single}/discard-output",
            json.dumps({"confirm_job_id": j_single}).encode(),
            headers={"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 403, raw)
        self.assertEqual(json.loads(raw)["code"], "admin_required")

        # 2. Referenced offloaded job MUST be rejected 409 job_referenced and omitted from offloaded_job listing!
        code, err = self.cli("POST", f"/jobs/{j_ref}/discard-output", {"confirm_job_id": j_ref})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "job_referenced")
        self.assertTrue((self.cold_dir / "job-outputs" / j_ref / "out" / "sub" / "data.bin").is_file())

        # 3. Unknown reference (broken manifest) MUST fail closed 409 references_unknown without touching cold copy!
        j_broken = "dddd44440099"
        self._make_job(j_broken, {"dataset-manifest.json": b"{not-json"}, label="坏清单测试")
        self._register_result(
            "ds-cold-broken", job_id=j_broken,
            sources=[{"name": "dataset-manifest", "kind": "job_output", "job_id": j_broken, "path": "dataset-manifest.json"}],
            dataset={"name": "ds-cold-broken", "version": "v1", "pairing": "real", "frames": 0, "scenes": 0, "size_bytes": 0},
        )
        code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {"confirm_job_id": j_single})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "references_unknown")
        self.assertTrue((self.cold_dir / "job-outputs" / j_single / "out" / "sub" / "data.bin").is_file())
        # Fix the broken manifest so normal tests proceed.
        (Path(self.jobs.dir) / j_broken / "out" / "dataset-manifest.json").write_text(
            json.dumps({"schema": "hgamey/dataset-manifest@1", "frames": []}), encoding="utf-8"
        )

        # 4. Omitted scope on actively offloaded job MUST fail closed (`409 output_offloaded`) so legacy
        #    callers never implicitly delete a cold copy; explicit scope="cold" requires an available mount!
        code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {"confirm_job_id": j_single})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "output_offloaded")
        self.assertTrue((self.cold_dir / "job-outputs" / j_single / "out" / "sub" / "data.bin").is_file())
        code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {
            "confirm_job_id": j_single, "scope": "center",
        })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "output_offloaded")

        # Unmounted/unavailable cold target (both non-existent dir AND empty writable mountpoint dir!)
        # MUST fail closed without clearing offload record or output_offloaded.json!
        with mock.patch.object(dataset_storage, "_target_availability", return_value=(False, "存储目录未挂载或不可写")):
            code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {
                "confirm_job_id": j_single, "scope": "cold", "target_id": "cold-share",
            })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "cold_target_unavailable")
        self.assertTrue((Path(self.jobs.dir) / j_single / "output_offloaded.json").is_file())
        self.assertTrue((self.cold_dir / "job-outputs" / j_single / "out" / "sub" / "data.bin").is_file())

        # Empty writable mountpoint directory (simulating unmounted SMB share on Linux):
        cold_backing = self.tmp / "cold-storage-backing"
        self.cold_dir.rename(cold_backing)
        self.cold_dir.mkdir()
        try:
            code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {
                "confirm_job_id": j_single, "scope": "cold", "target_id": "cold-share",
            })
            self.assertEqual(code, 409, err)
            self.assertEqual(err["code"], "cold_copy_missing")
            self.assertTrue((Path(self.jobs.dir) / j_single / "output_offloaded.json").is_file())
            code, st_unm = self.cli("GET", f"/jobs/{j_single}")
            self.assertEqual(code, 200, st_unm)
            self.assertIsNotNone(st_unm.get("output_offload"))
        finally:
            self.cold_dir.rmdir()
            cold_backing.rename(self.cold_dir)
        # After remount, original cold copy is intact and still restorable/discardable!
        code, st_remount = self.cli("GET", f"/jobs/{j_single}")
        self.assertTrue(st_remount["output_offload"]["can_restore"])
        self.assertTrue(st_remount["output_offload"]["can_discard"])

        # 5. Symlinked cold copy directory MUST fail closed 409 invalid_cold_dir (and abort batch before deleting j_batch_1)!
        outside_dir = self.tmp / "outside_victim"
        outside_dir.mkdir()
        (outside_dir / "keep.txt").write_text("safe", encoding="utf-8")
        sym_cold_dir = self.cold_dir / "job-outputs" / j_symlink
        shutil.rmtree(sym_cold_dir)
        os.symlink(str(outside_dir), str(sym_cold_dir))
        code, err = self.cli("POST", f"/jobs/{j_symlink}/discard-output", {
            "confirm_job_id": j_symlink, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "invalid_cold_dir")
        self.assertTrue((outside_dir / "keep.txt").is_file())
        code, err = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "discard", "scope": "cold",
            "cold_copies": [
                {"job_id": j_batch_1, "target_id": "cold-share"},
                {"job_id": j_symlink, "target_id": "cold-share"},
            ],
            "confirm_count": 2,
        })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "invalid_cold_dir")
        self.assertTrue((self.cold_dir / "job-outputs" / j_batch_1 / "out" / "sub" / "data.bin").is_file())

        # 6. Active restore job on j_single MUST block discard with 409 offload_in_progress!
        fake_restore_jid = "ee9988776655"
        plan_r = self.jobs.job_discard._write_offload_plan({
            "schema": job_discard.OFFLOAD_SCHEMA, "mode": "restore",
            "target_id": "cold-share", "target_name": "冷存储", "actor": "admin",
            "jobs": [{"job_id": j_single, "rel_path": f"job-outputs/{j_single}/out", "mode": "full"}],
        })
        self.jobs.dispatch.queue.reserve(
            "req-active-restore", "fp-active-restore",
            {"bin": "job_offload", "argv": ["--mode", "restore", "--target-id", "cold-share", "--plan", plan_r, "--out", "@out"]},
            [f"job-offload:{j_single}"],
            job_id=fake_restore_jid,
        )
        code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {
            "confirm_job_id": j_single, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "offload_in_progress")
        self.jobs.dispatch.queue.set_state(fake_restore_jid, "done")

        # 7. Listing `category=offloaded_job` shows unreferenced offloaded jobs AND restored jobs with
        #    lingering cold copies (NOT j_ref), while `category=all` keeps center-only summary separated!
        code, listing = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, listing)
        off_by_id = {it["job_id"]: it for it in listing["cleanup_items"]}
        self.assertIn(j_single, off_by_id)
        self.assertIn(j_batch_1, off_by_id)
        self.assertIn(j_batch_2, off_by_id)
        self.assertIn(j_restored, off_by_id)
        self.assertEqual(off_by_id[j_restored]["cold_state"], "restored_lingering")
        self.assertNotIn(j_ref, off_by_id)
        self.assertEqual(listing["summary"]["offloaded_job"]["count"], 5)

        # In default center listing, j_restored appears under unreferenced_job with has_cold_copy=True!
        code, center_list = self.cli("GET", "/jobs/unreferenced-outputs?category=unreferenced_job")
        self.assertEqual(code, 200, center_list)
        r_item = next(it for it in center_list["cleanup_items"] if it["job_id"] == j_restored)
        self.assertTrue(r_item["has_cold_copy"])
        self.assertEqual(r_item["cold_target_id"], "cold-share")

        # 8. Playwright UI on /dash/jobs: discard j_single cold copy via inline confirmation!
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/jobs#job={j_single}")
            notice = page.locator("#job-discard-notice")
            notice.wait_for(state="visible", timeout=10000)
            notice.get_by_role("button", name="丢弃冷存储副本").click()
            cbox = notice.locator(".job-cold-discard-confirm")
            cbox.wait_for(state="visible", timeout=5000)
            cbox.locator("input").fill("审批通过删除冷副本")
            cbox.get_by_role("button", name=f"确认丢弃 {j_single}").click()
            page.locator("#job-discard-notice", has_text="冷存储副本已丢弃").wait_for(state="visible", timeout=10000)
            self.assertIn("含冷存储 冷存储 副本", notice.inner_text())

        self.assertFalse((self.cold_dir / "job-outputs" / j_single).exists())
        self.assertFalse((Path(self.jobs.dir) / j_single / "output_offloaded.json").exists())
        self.assertTrue((Path(self.jobs.dir) / j_single / "output_discarded.json").is_file())
        self.assertTrue((Path(self.jobs.dir) / j_single / "meta.json").is_file())

        # Second discard (both scope="cold" and default scope="center") -> 409 already_discarded; restore -> 409 not_offloaded!
        code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {
            "confirm_job_id": j_single, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "already_discarded")
        code, err = self.cli("POST", f"/jobs/{j_single}/discard-output", {"confirm_job_id": j_single})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "already_discarded")
        code, err = self.cli("POST", f"/jobs/{j_single}/restore-output", {"confirm_job_id": j_single})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "not_offloaded")

        # 9. Batch discard on /dash/datasets `offloaded_job` filter deletes j_batch_1 & j_batch_2 cold copies + writes per-job audit!
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            unref = page.locator("#unreferenced-jobs")
            unref.wait_for(state="visible", timeout=10000)
            unref.locator("#cleanup-category").select_option("offloaded_job")
            unref.locator("form.ds-cleanup-filters button[type=submit]").click()
            unref.locator(f'tr[data-job="{j_batch_1}"] input.ds-cleanup-check').wait_for(state="visible", timeout=10000)
            unref.locator(f'tr[data-job="{j_batch_1}"] input.ds-cleanup-check').check()
            unref.locator(f'tr[data-job="{j_batch_2}"] input.ds-cleanup-check').check()
            unref.locator("button.ds-batch-discard-btn").click()
            cbox = unref.locator(".ds-batch-confirm")
            cbox.wait_for(state="visible", timeout=5000)
            self.assertIn("冷存储作业副本", cbox.inner_text())
            cbox.locator("input.ds-discard-note").fill("批量清理冷副本")
            cbox.locator("button", has_text="确认批量丢弃（2 项）").click()
            unref.locator(".ds-discard-history", has_text=j_batch_1).wait_for(state="visible", timeout=10000)

        self.assertFalse((self.cold_dir / "job-outputs" / j_batch_1).exists())
        self.assertFalse((self.cold_dir / "job-outputs" / j_batch_2).exists())

        # 10. Scope isolation on restored job (j_restored):
        #     (a) Discarding from `/dash/datasets` default (unreferenced_job) view sends scope="center",
        #         explicitly notes the cold copy is preserved, deletes ONLY center out/, and KEEPS the cold copy!
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            unref = page.locator("#unreferenced-jobs")
            unref.wait_for(state="visible", timeout=10000)
            r_row = unref.locator(f'tr[data-job="{j_restored}"]')
            r_row.wait_for(state="visible", timeout=10000)
            r_row.get_by_role("button", name="丢弃").click()
            cbox = unref.locator(f'.ds-discard-confirm[data-job="{j_restored}"]')
            cbox.wait_for(state="visible", timeout=5000)
            self.assertIn("将保留", cbox.inner_text())
            cbox.get_by_role("button", name=f"确认丢弃 {j_restored}").click()
            unref.locator(".ds-discard-history", has_text=j_restored).wait_for(state="visible", timeout=10000)

        self.assertFalse((Path(self.jobs.dir) / j_restored / "out" / "sub" / "data.bin").exists())
        self.assertTrue(
            (self.cold_dir / "job-outputs" / j_restored / "out" / "sub" / "data.bin").is_file(),
            "center-only discard from UI must preserve lingering cold copy",
        )

        #     (b) Now explicitly discard the lingering cold copy with scope="cold" -> deletes cold copy
        #         and triggers deferred auto-sync catch-up!
        retry_called = threading.Event()
        with mock.patch.object(
            self.jobs.dataset_storage, "retry_deferred_auto_sync",
            side_effect=lambda *a, **kw: (retry_called.set(), [])[1],
        ):
            code, r_disc = self.cli("POST", f"/jobs/{j_restored}/discard-output", {
                "confirm_job_id": j_restored, "scope": "cold", "note": "清理已取回作业冷副本",
            })
        self.assertEqual(code, 200, r_disc)
        self.assertTrue(retry_called.wait(timeout=5.0), "cold discard must trigger deferred auto-sync catch-up")
        self.assertEqual(r_disc["scope"], "cold")
        self.assertEqual(r_disc["cold_target_id"], "cold-share")
        self.assertGreaterEqual(r_disc["cold_deleted_bytes"], 10000)
        self.assertEqual(r_disc["center_deleted_bytes"], 0)
        self.assertFalse((self.cold_dir / "job-outputs" / j_restored).exists())

        # 11. Partial failure durability (`scope="all"`): if cold deletion succeeds and subsequent
        #     center `out/` deletion hits EIO (503), the cold deletion audit & byte count MUST ALREADY
        #     be persisted in BOTH SQLite tables, and retrying MUST finish center deletion without
        #     erasing or zeroing out the cold deletion audit!
        import errno
        j_eio = "dddd44440007"
        self._make_job(j_eio, {"data.bin": b"E" * 11000}, label="双端删中心EIO审计测试")
        code, off_eio = self.cli("POST", f"/jobs/{j_eio}/offload-output", {"confirm_job_id": j_eio})
        self.assertEqual(code, 202, off_eio)
        self.assertEqual(_wait_for_job(self.jobs, off_eio["job"]["id"]).get("outcome"), "succeeded")
        code, rst_eio = self.cli("POST", f"/jobs/{j_eio}/restore-output", {"confirm_job_id": j_eio})
        self.assertEqual(code, 202, rst_eio)
        self.assertEqual(_wait_for_job(self.jobs, rst_eio["job"]["id"]).get("outcome"), "succeeded")

        # Default (omitted scope) on restored job preserves cold copy if only center is requested;
        # here we explicitly test `scope="all"` with injected EIO on center `data.bin` unlink!
        real_unlink = os.unlink

        def eio_on_center_data(p, *a, **kw):
            if str(p).endswith(f"/{j_eio}/out/data.bin"):
                raise OSError(errno.EIO, "Input/output error")
            return real_unlink(p, *a, **kw)

        with mock.patch.object(job_discard.os, "unlink", side_effect=eio_on_center_data):
            code, err_eio = self.cli("POST", f"/jobs/{j_eio}/discard-output", {
                "confirm_job_id": j_eio, "scope": "all", "note": "EIO分段持久化测试",
            })
        self.assertEqual(code, 503, err_eio)
        self.assertEqual(err_eio["code"], "discard_storage_error")
        self.assertFalse((self.cold_dir / "job-outputs" / j_eio).exists(), "cold copy was deleted before EIO")
        self.assertTrue((Path(self.jobs.dir) / j_eio / "out" / "data.bin").is_file(), "center file remained due to EIO")

        # Immediately after 503: BOTH SQLite tables MUST already record the real cold deletion,
        # AND the failed center deletion attempt is recorded as `partial_failed`!
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            eio_disc_mid = db.execute(
                "SELECT deleted_bytes, cold_target_id, cold_deleted_bytes, status, planned_bytes "
                "FROM job_output_discards WHERE job_id=? ORDER BY at ASC",
                (j_eio,),
            ).fetchall()
            eio_off_mid = db.execute(
                "SELECT mode, offloaded_bytes FROM job_output_offloads WHERE job_id=? AND mode='discarded'",
                (j_eio,),
            ).fetchall()
        self.assertEqual(len(eio_disc_mid), 2, eio_disc_mid)
        self.assertEqual(eio_disc_mid[0][1], "cold-share")
        self.assertEqual(eio_disc_mid[0][3], "completed")
        self.assertGreaterEqual(eio_disc_mid[0][2], 11000)
        self.assertIsNone(eio_disc_mid[1][1])
        self.assertEqual(eio_disc_mid[1][3], "partial_failed")
        self.assertEqual(eio_disc_mid[1][4], 11000)
        self.assertEqual(len(eio_off_mid), 1, eio_off_mid)
        self.assertGreaterEqual(eio_off_mid[0][1], 11000)

        # Retry after clearing EIO (even with explicit target_id!) -> resumes the partial center row and completes it!
        code, retry_ok = self.cli("POST", f"/jobs/{j_eio}/discard-output", {
            "confirm_job_id": j_eio, "scope": "all", "target_id": "cold-share", "note": "EIO重试完成中心清理",
        })
        self.assertEqual(code, 200, retry_ok)
        self.assertEqual(retry_ok["center_deleted_bytes"], 11000)
        self.assertFalse((Path(self.jobs.dir) / j_eio / "out" / "data.bin").exists())
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            eio_disc_all = db.execute(
                "SELECT deleted_bytes, cold_target_id, cold_deleted_bytes, status "
                "FROM job_output_discards WHERE job_id=? ORDER BY at ASC",
                (j_eio,),
            ).fetchall()
        self.assertEqual(len(eio_disc_all), 2, eio_disc_all)
        self.assertEqual(eio_disc_all[0][1], "cold-share")
        self.assertEqual(eio_disc_all[0][3], "completed")
        self.assertGreaterEqual(eio_disc_all[0][2], 11000)
        self.assertIsNone(eio_disc_all[1][1])
        self.assertEqual(eio_disc_all[1][0], 11000)
        self.assertEqual(eio_disc_all[1][3], "completed")

        # Verify SQLite audit records for all discarded cold copies!
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            cold_disc_rows = db.execute(
                "SELECT job_id, cold_target_id, cold_deleted_bytes FROM job_output_discards "
                "WHERE cold_target_id IS NOT NULL ORDER BY job_id ASC"
            ).fetchall()
            off_disc_rows = db.execute(
                "SELECT job_id, target_id, mode FROM job_output_offloads WHERE mode='discarded' ORDER BY job_id ASC"
            ).fetchall()
        self.assertEqual([r[0] for r in cold_disc_rows], [j_single, j_batch_1, j_batch_2, j_restored, j_eio])
        self.assertTrue(all(r[1] == "cold-share" and r[2] > 0 for r in cold_disc_rows), cold_disc_rows)
        self.assertEqual(off_disc_rows, [
            (j_single, "cold-share", "discarded"),
            (j_batch_1, "cold-share", "discarded"),
            (j_batch_2, "cold-share", "discarded"),
            (j_restored, "cold-share", "discarded"),
            (j_eio, "cold-share", "discarded"),
        ])

    def test_multi_cold_targets_exact_confirmation_and_restored_cold_wording(self):
        # Configure TWO cold targets (cold-a and cold-b) so a single job can hold copies on both.
        cold_b = self.tmp / "cold-storage-b"
        cold_b.mkdir(parents=True)
        cfg = {
            "schema": "hgamey/dataset-storage@1",
            "targets": [
                {
                    "id": "cold-a", "name": "冷库A", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(self.cold_dir),
                    "min_free_bytes": 0,
                },
                {
                    "id": "cold-b", "name": "冷库B", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(cold_b),
                    "min_free_bytes": 0,
                },
            ],
        }
        self.storage_config.write_text(json.dumps(cfg), encoding="utf-8")
        self.jobs.dataset_storage._targets = tuple(cfg["targets"])

        j_multi = "dddd55550001"
        j_restored_wording = "dddd55550002"
        self._make_job(j_multi, {"sub/data.bin": b"M" * 12000}, label="双冷库目标精确确认测试")
        self._make_job(j_restored_wording, {"data.bin": b"R" * 9000}, label="已取回只删冷副本状态文案测试")

        # Offload j_multi to cold-a -> restore -> offload to cold-b: BOTH cold-a and cold-b exist!
        code, o1 = self.cli("POST", f"/jobs/{j_multi}/offload-output", {
            "confirm_job_id": j_multi, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, o1)
        self.assertEqual(_wait_for_job(self.jobs, o1["job"]["id"]).get("outcome"), "succeeded")
        code, r1 = self.cli("POST", f"/jobs/{j_multi}/restore-output", {"confirm_job_id": j_multi})
        self.assertEqual(code, 202, r1)
        self.assertEqual(_wait_for_job(self.jobs, r1["job"]["id"]).get("outcome"), "succeeded")
        code, o2 = self.cli("POST", f"/jobs/{j_multi}/offload-output", {
            "confirm_job_id": j_multi, "target_id": "cold-b",
        })
        self.assertEqual(code, 202, o2)
        self.assertEqual(_wait_for_job(self.jobs, o2["job"]["id"]).get("outcome"), "succeeded")
        self.assertTrue((self.cold_dir / "job-outputs" / j_multi / "out" / "sub" / "data.bin").is_file())
        self.assertTrue((cold_b / "job-outputs" / j_multi / "out" / "sub" / "data.bin").is_file())

        # 1. Omitted scope -> 409 output_offloaded (neither cold copy touched).
        code, err = self.cli("POST", f"/jobs/{j_multi}/discard-output", {"confirm_job_id": j_multi})
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "output_offloaded")

        # 2. scope="cold" WITHOUT target_id when >1 cold copies exist -> 409 multiple_cold_copies!
        code, err = self.cli("POST", f"/jobs/{j_multi}/discard-output", {
            "confirm_job_id": j_multi, "scope": "cold",
        })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "multiple_cold_copies")
        self.assertEqual(sorted(err["cold_targets"]), ["cold-a", "cold-b"])
        code, err = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "discard", "job_ids": [j_multi], "scope": "cold", "confirm_count": 1,
        })
        self.assertEqual(code, 409, err)
        self.assertEqual(err["code"], "multiple_cold_copies")
        self.assertTrue((self.cold_dir / "job-outputs" / j_multi / "out" / "sub" / "data.bin").is_file())
        self.assertTrue((cold_b / "job-outputs" / j_multi / "out" / "sub" / "data.bin").is_file())

        # 3. Listing shows TWO distinct rows (cold-a historical_copy, cold-b active).
        code, listing = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, listing)
        rows = [it for it in listing["cleanup_items"] if it["job_id"] == j_multi]
        self.assertEqual(len(rows), 2, rows)
        by_tid = {it["cold_target_id"]: it for it in rows}
        self.assertEqual(by_tid["cold-a"]["cold_state"], "historical_copy")
        self.assertEqual(by_tid["cold-b"]["cold_state"], "active")
        self.assertEqual(by_tid["cold-a"]["out_bytes"], 12000)
        self.assertEqual(by_tid["cold-b"]["out_bytes"], 12000)

        # 4. Playwright UI on /dash/datasets: confirm and discard ONLY cold-b -> cold-a MUST stay intact!
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            unref = page.locator("#unreferenced-jobs")
            unref.wait_for(state="visible", timeout=10000)
            unref.locator("#cleanup-category").select_option("offloaded_job")
            unref.locator("form.ds-cleanup-filters button[type=submit]").click()
            row_b = unref.locator(f'tr[data-job="{j_multi}"][data-target="cold-b"]')
            row_a = unref.locator(f'tr[data-job="{j_multi}"][data-target="cold-a"]')
            row_b.wait_for(state="visible", timeout=10000)
            row_a.wait_for(state="visible", timeout=10000)
            row_b.get_by_role("button", name="丢弃冷副本").click()
            cbox = unref.locator(f'.ds-discard-confirm[data-job="{j_multi}"][data-target="cold-b"]')
            cbox.wait_for(state="visible", timeout=5000)
            self.assertIn("冷库B", cbox.inner_text())
            self.assertNotIn("冷库A", cbox.inner_text())
            cbox.get_by_role("button", name=f"确认丢弃 {j_multi}").click()
            unref.locator(".ds-discard-history", has_text="冷库B").wait_for(state="visible", timeout=10000)

        self.assertFalse((cold_b / "job-outputs" / j_multi).exists(), "confirmed cold-b copy must be deleted")
        self.assertTrue(
            (self.cold_dir / "job-outputs" / j_multi / "out" / "sub" / "data.bin").is_file(),
            "unconfirmed cold-a copy MUST remain intact!",
        )
        # Now discard cold-a via explicit batch cold_copies!
        code, bres = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "discard", "scope": "cold",
            "cold_copies": [{"job_id": j_multi, "target_id": "cold-a"}],
            "confirm_count": 1,
        })
        self.assertEqual(code, 200, bres)
        self.assertFalse((self.cold_dir / "job-outputs" / j_multi).exists())

        # 5. Restored job discarding ONLY its cold copy keeps center data.bin readable AND labels
        #    the jobs page notice as "冷存储副本已丢弃" (not "输出已丢弃")!
        code, ow = self.cli("POST", f"/jobs/{j_restored_wording}/offload-output", {
            "confirm_job_id": j_restored_wording, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, ow)
        self.assertEqual(_wait_for_job(self.jobs, ow["job"]["id"]).get("outcome"), "succeeded")
        code, rw = self.cli("POST", f"/jobs/{j_restored_wording}/restore-output", {"confirm_job_id": j_restored_wording})
        self.assertEqual(code, 202, rw)
        self.assertEqual(_wait_for_job(self.jobs, rw["job"]["id"]).get("outcome"), "succeeded")
        code, dw = self.cli("POST", f"/jobs/{j_restored_wording}/discard-output", {
            "confirm_job_id": j_restored_wording, "scope": "cold", "target_id": "cold-a",
        })
        self.assertEqual(code, 200, dw)
        self.assertEqual(dw["scope"], "cold")
        self.assertTrue((Path(self.jobs.dir) / j_restored_wording / "out" / "data.bin").is_file())
        conn = http.client.HTTPConnection(*self.address, timeout=15)
        try:
            conn.request("GET", f"/jobs/{j_restored_wording}/out?path=data.bin", headers={"Authorization": f"Bearer {core.ADMIN}"})
            resp = conn.getresponse()
            st_art, raw_art = resp.status, resp.read()
        finally:
            conn.close()
        self.assertEqual(st_art, 200)
        self.assertEqual(raw_art, b"R" * 9000)
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/jobs#job={j_restored_wording}")
            notice = page.locator("#job-discard-notice")
            notice.wait_for(state="visible", timeout=10000)
            ntext = notice.inner_text()
            self.assertIn("冷存储副本已丢弃", ntext)
            self.assertNotIn("输出已丢弃", ntext)

    def test_partial_cold_directory_eio_audits_deleted_bytes_and_resumes_same_record(self):
        import errno
        j_part = "dddd66660001"
        self._make_job(j_part, {"a.bin": b"A" * 24000, "b.bin": b"B" * 8000}, label="冷目录部分删除EIO测试")
        code, off = self.cli("POST", f"/jobs/{j_part}/offload-output", {"confirm_job_id": j_part})
        self.assertEqual(code, 202, off)
        self.assertEqual(_wait_for_job(self.jobs, off["job"]["id"]).get("outcome"), "succeeded")

        cold_job_dir = self.cold_dir / "job-outputs" / j_part
        planned_bytes, planned_files = job_discard._dir_size_and_files(str(cold_job_dir))
        self.assertGreater(planned_bytes, 32000)
        self.assertEqual(planned_files, 3)  # a.bin + b.bin + offload-meta.json

        # Inject EIO mid-rmtree: unlink the 24,000-byte a.bin permanently, then fail on remaining files!
        real_rmtree = job_discard._rmtree_at

        def partial_eio_rmtree(path, *a, **kw):
            if str(path) == j_part and kw.get("dir_fd") is not None:
                (cold_job_dir / "out" / "a.bin").unlink()
                raise OSError(errno.EIO, "Input/output error")
            return real_rmtree(path, *a, **kw)

        with mock.patch.object(job_discard, "_rmtree_at", side_effect=partial_eio_rmtree):
            code, err = self.cli("POST", f"/jobs/{j_part}/discard-output", {
                "confirm_job_id": j_part, "scope": "cold", "target_id": "cold-share", "note": "部分失败审计测试",
            })
        self.assertEqual(code, 503, err)
        self.assertEqual(err["code"], "discard_storage_error")
        self.assertEqual(err["status"], "partial_failed")
        self.assertEqual(err["planned_bytes"], planned_bytes)
        self.assertEqual(err["planned_files"], planned_files)
        self.assertEqual(err["deleted_bytes"], 24000)
        self.assertEqual(err["deleted_files"], 1)
        first_did = err["discard_id"]
        self.assertTrue(first_did)
        self.assertFalse((cold_job_dir / "out" / "a.bin").exists())
        self.assertTrue((cold_job_dir / "out" / "b.bin").is_file())

        # BOTH audit tables MUST already record the planned totals and partial deletion!
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            drows = db.execute(
                "SELECT discard_id, status, planned_files, planned_bytes, deleted_files, deleted_bytes, "
                "cold_deleted_files, cold_deleted_bytes, error FROM job_output_discards WHERE job_id=?",
                (j_part,),
            ).fetchall()
            orows = db.execute(
                "SELECT mode, offloaded_files, offloaded_bytes, worker_job_id "
                "FROM job_output_offloads WHERE job_id=? ORDER BY at ASC",
                (j_part,),
            ).fetchall()
        self.assertEqual(len(drows), 1, drows)
        self.assertEqual(drows[0][:8], (first_did, "partial_failed", planned_files, planned_bytes, 1, 24000, 1, 24000))
        self.assertIn("Input/output error", drows[0][8])
        self.assertEqual(len(orows), 2, orows)
        self.assertEqual(orows[1], ("discard_failed", planned_files, planned_bytes, first_did))

        # Queryable via GET /jobs/<id>, GET /jobs/unreferenced-outputs, and restore is blocked!
        code, st_mid = self.cli("GET", f"/jobs/{j_part}")
        self.assertEqual(code, 200, st_mid)
        self.assertEqual(st_mid["output_discard"]["discard_id"], first_did)
        self.assertEqual(st_mid["output_discard"]["status"], "partial_failed")
        self.assertEqual(st_mid["output_discard"]["deleted_bytes"], 24000)
        self.assertEqual(st_mid["output_discard"]["planned_bytes"], planned_bytes)
        self.assertEqual(st_mid["output_offload"]["discard_status"], "partial_failed")
        self.assertFalse(st_mid["output_offload"]["can_restore"])
        self.assertTrue(st_mid["output_offload"]["can_discard"])

        code, rst_err = self.cli("POST", f"/jobs/{j_part}/restore-output", {"confirm_job_id": j_part})
        self.assertEqual(code, 409, rst_err)
        self.assertEqual(rst_err["code"], "cold_discard_in_progress")

        code, listing = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, listing)
        item = next(it for it in listing["cleanup_items"] if it["job_id"] == j_part)
        self.assertEqual(item["discard_status"], "partial_failed")
        self.assertEqual(item["discard_id"], first_did)
        self.assertEqual(item["discard_deleted_bytes"], 24000)
        self.assertEqual(item["discard_planned_bytes"], planned_bytes)

        # Retry the exact same request after clearing EIO -> resumes first_did and records FULL planned_bytes!
        code, ok = self.cli("POST", f"/jobs/{j_part}/discard-output", {
            "confirm_job_id": j_part, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 200, ok)
        self.assertEqual(ok["discard_id"], first_did)
        self.assertEqual(ok["status"], "completed")
        self.assertEqual(ok["deleted_files"], planned_files)
        self.assertEqual(ok["deleted_bytes"], planned_bytes)
        self.assertEqual(ok["cold_deleted_files"], planned_files)
        self.assertEqual(ok["cold_deleted_bytes"], planned_bytes)
        self.assertEqual(ok["planned_bytes"], planned_bytes)
        self.assertFalse(cold_job_dir.exists())
        self.assertFalse((Path(self.jobs.dir) / j_part / "output_offloaded.json").exists())

        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            drows_end = db.execute(
                "SELECT discard_id, status, planned_bytes, deleted_bytes, cold_deleted_bytes, error "
                "FROM job_output_discards WHERE job_id=?",
                (j_part,),
            ).fetchall()
            orows_end = db.execute(
                "SELECT mode, offloaded_files, offloaded_bytes FROM job_output_offloads WHERE job_id=? ORDER BY at ASC",
                (j_part,),
            ).fetchall()
        self.assertEqual(drows_end, [(first_did, "completed", planned_bytes, planned_bytes, planned_bytes, None)])
        self.assertEqual(orows_end[1], ("discarded", planned_files, planned_bytes))

    def test_cold_discard_inventory_eio_retry_lstat_eio_and_pending_reoffload_guard(self):
        import dataset_storage
        import errno
        cold_b = self.tmp / "cold-storage-b2"
        cold_b.mkdir(parents=True)
        cold_alias = self.tmp / "cold-storage-alias"
        os.symlink(str(self.cold_dir), str(cold_alias))
        cfg = {
            "schema": "hgamey/dataset-storage@1",
            "targets": [
                {
                    "id": "cold-a", "name": "冷库A", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(self.cold_dir),
                    "min_free_bytes": 0,
                },
                {
                    "id": "cold-alias", "name": "冷库A别名", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(cold_alias),
                    "min_free_bytes": 0,
                },
                {
                    "id": "cold-b", "name": "冷库B", "role": "cold", "kind": "directory",
                    "modes": ["sync", "move"], "layout": "archive_frames", "path": str(cold_b),
                    "min_free_bytes": 0,
                },
            ],
        }
        self.storage_config.write_text(json.dumps(cfg), encoding="utf-8")
        loaded_targets = dataset_storage.load_storage_config(str(self.storage_config))
        self.jobs.dataset_storage._targets = tuple(loaded_targets)

        # 1. Inventory scandir EIO BEFORE deletion MUST fail closed 503 without deleting any file or writing 0-byte audit!
        j_inv = "dddd77770001"
        self._make_job(j_inv, {"a.bin": b"A" * 20000, "b.bin": b"B" * 12000}, label="盘点EIO拒删测试")
        code, o_inv = self.cli("POST", f"/jobs/{j_inv}/offload-output", {
            "confirm_job_id": j_inv, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, o_inv)
        self.assertEqual(_wait_for_job(self.jobs, o_inv["job"]["id"]).get("outcome"), "succeeded")

        cold_inv_dir = self.cold_dir / "job-outputs" / j_inv
        cold_inv_ino = cold_inv_dir.stat().st_ino
        real_scandir = job_discard.os.scandir

        def eio_on_cold_scandir(p, *a, **kw):
            if isinstance(p, int):
                try:
                    if os.fstat(p).st_ino == cold_inv_ino:
                        raise OSError(errno.EIO, "Input/output error during inventory")
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        raise
            elif Path(p) == cold_inv_dir:
                raise OSError(errno.EIO, "Input/output error during inventory")
            return real_scandir(p, *a, **kw)

        with mock.patch.object(job_discard.os, "scandir", side_effect=eio_on_cold_scandir):
            code, err = self.cli("POST", f"/jobs/{j_inv}/discard-output", {
                "confirm_job_id": j_inv, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(code, 503, err)
        self.assertEqual(err["code"], "discard_storage_error")
        self.assertTrue((cold_inv_dir / "out" / "a.bin").is_file(), "cold files must remain intact on inventory EIO")
        self.assertTrue((cold_inv_dir / "out" / "b.bin").is_file())
        self.assertTrue((Path(self.jobs.dir) / j_inv / "output_offloaded.json").is_file())
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM job_output_discards WHERE job_id=?", (j_inv,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM job_output_offloads WHERE job_id=? AND mode LIKE 'discard%'",
                    (j_inv,),
                ).fetchone()[0],
                0,
            )

        # 2. Retry lstat EIO on job-outputs/<jid> after partial_failed MUST return 503 and preserve
        #    partial_failed audit, output_offloaded.json, and remaining b.bin (NEVER mark completed!).
        planned_bytes, planned_files = job_discard._dir_size_and_files(str(cold_inv_dir))
        real_rmtree = job_discard._rmtree_at

        def partial_eio_rmtree(path, *a, **kw):
            if str(path) == j_inv and kw.get("dir_fd") is not None:
                (cold_inv_dir / "out" / "a.bin").unlink()
                raise OSError(errno.EIO, "Input/output error")
            return real_rmtree(path, *a, **kw)

        with mock.patch.object(job_discard, "_rmtree_at", side_effect=partial_eio_rmtree):
            code, p_err = self.cli("POST", f"/jobs/{j_inv}/discard-output", {
                "confirm_job_id": j_inv, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(code, 503, p_err)
        first_did = p_err["discard_id"]
        self.assertEqual(p_err["deleted_bytes"], 20000)

        real_lstat = job_discard.os.lstat

        def eio_on_cold_lstat(p, *a, **kw):
            if str(p) == j_inv and kw.get("dir_fd") is not None:
                raise OSError(errno.EIO, "Input/output error on lstat")
            return real_lstat(p, *a, **kw)

        with mock.patch.object(job_discard.os, "lstat", side_effect=eio_on_cold_lstat):
            code, l_err = self.cli("POST", f"/jobs/{j_inv}/discard-output", {
                "confirm_job_id": j_inv, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(code, 503, l_err)
        self.assertEqual(l_err["code"], "discard_storage_error")
        self.assertEqual((cold_inv_dir / "out" / "b.bin").read_bytes(), b"B" * 12000)
        self.assertTrue((Path(self.jobs.dir) / j_inv / "output_offloaded.json").is_file())
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            drow = db.execute(
                "SELECT discard_id, status, deleted_bytes, planned_bytes FROM job_output_discards WHERE job_id=?",
                (j_inv,),
            ).fetchone()
            omode = db.execute(
                "SELECT mode FROM job_output_offloads WHERE job_id=? ORDER BY rowid DESC LIMIT 1",
                (j_inv,),
            ).fetchone()[0]
        self.assertEqual(drow, (first_did, "partial_failed", 20000, planned_bytes))
        self.assertEqual(omode, "discard_failed")

        # 2b. Unmounted volume (empty dummy `job-outputs/`) AND swapped backup volume containing a copy
        #     of the SAME job during retry of `partial_failed` MUST both fail closed `409 cold_volume_mismatch`
        #     without touching the swapped backup, `output_offloaded.json`, or `cold_root_identity`!
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            orig_inv_root_id = db.execute(
                "SELECT cold_root_identity FROM job_output_discards WHERE discard_id=?",
                (first_did,),
            ).fetchone()[0]
        self.assertTrue(orig_inv_root_id)
        cold_backing = self.tmp / "cold-storage-unmounted-backing"
        self.cold_dir.rename(cold_backing)
        (self.cold_dir / "job-outputs").mkdir(parents=True)
        try:
            code, um_err = self.cli("POST", f"/jobs/{j_inv}/discard-output", {
                "confirm_job_id": j_inv, "scope": "cold", "target_id": "cold-a",
            })
            self.assertEqual(code, 409, um_err)
            self.assertEqual(um_err["code"], "cold_volume_mismatch")
            self.assertTrue((Path(self.jobs.dir) / j_inv / "output_offloaded.json").is_file())

            # Now place a backup copy of the SAME job on the swapped volume -> MUST still fail closed!
            swapped_inv_backup = self.cold_dir / "job-outputs" / j_inv / "out" / "backup.bin"
            swapped_inv_backup.parent.mkdir(parents=True)
            swapped_inv_backup.write_bytes(b"BACKUP-INV" * 500)
            (self.cold_dir / "job-outputs" / j_inv / "offload-meta.json").write_text("{}", encoding="utf-8")
            code, sw_err = self.cli("POST", f"/jobs/{j_inv}/discard-output", {
                "confirm_job_id": j_inv, "scope": "cold", "target_id": "cold-a",
            })
            self.assertEqual(code, 409, sw_err)
            self.assertEqual(sw_err["code"], "cold_volume_mismatch")
            self.assertEqual(swapped_inv_backup.read_bytes(), b"BACKUP-INV" * 500, "swapped volume backup must stay intact")
            self.assertTrue((Path(self.jobs.dir) / j_inv / "output_offloaded.json").is_file())

            with sqlite3.connect(self.jobs.job_discard.db_path) as db:
                drow_um = db.execute(
                    "SELECT discard_id, status, deleted_bytes, planned_bytes, cold_root_identity "
                    "FROM job_output_discards WHERE job_id=?",
                    (j_inv,),
                ).fetchone()
                omode_um = db.execute(
                    "SELECT mode FROM job_output_offloads WHERE job_id=? ORDER BY rowid DESC LIMIT 1",
                    (j_inv,),
                ).fetchone()[0]
            self.assertEqual(drow_um, (first_did, "partial_failed", 20000, planned_bytes, orig_inv_root_id))
            self.assertEqual(omode_um, "discard_failed")
        finally:
            shutil.rmtree(self.cold_dir)
            cold_backing.rename(self.cold_dir)
        self.assertEqual((cold_inv_dir / "out" / "b.bin").read_bytes(), b"B" * 12000)

        # After IO & mount recover, retry completes cleanly with full planned_bytes!
        code, fin_ok = self.cli("POST", f"/jobs/{j_inv}/discard-output", {
            "confirm_job_id": j_inv, "scope": "cold", "target_id": "cold-a",
        })
        self.assertEqual(code, 200, fin_ok)
        self.assertEqual(fin_ok["discard_id"], first_did)
        self.assertEqual(fin_ok["deleted_bytes"], planned_bytes)
        self.assertEqual(fin_ok["deleted_files"], planned_files)
        self.assertFalse(cold_inv_dir.exists())

        # 3. Re-offloading into the SAME cold target while a partial_failed cold discard exists MUST
        #    be rejected 409 cold_discard_pending (single, batch, and worker), while offloading to
        #    another cold target (cold-b) remains allowed and untouched by completing cold-a's discard!
        j_reoff = "dddd77770002"
        self._make_job(j_reoff, {"a.bin": b"X" * 16000, "b.bin": b"Y" * 8000}, label="部分删除防重迁测试")
        code, o1 = self.cli("POST", f"/jobs/{j_reoff}/offload-output", {
            "confirm_job_id": j_reoff, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, o1)
        self.assertEqual(_wait_for_job(self.jobs, o1["job"]["id"]).get("outcome"), "succeeded")
        code, r1 = self.cli("POST", f"/jobs/{j_reoff}/restore-output", {"confirm_job_id": j_reoff})
        self.assertEqual(code, 202, r1)
        self.assertEqual(_wait_for_job(self.jobs, r1["job"]["id"]).get("outcome"), "succeeded")

        cold_reoff_a = self.cold_dir / "job-outputs" / j_reoff

        def partial_eio_reoff(path, *a, **kw):
            if str(path) == j_reoff and kw.get("dir_fd") is not None:
                (cold_reoff_a / "out" / "a.bin").unlink()
                raise OSError(errno.EIO, "Input/output error")
            return real_rmtree(path, *a, **kw)

        with mock.patch.object(job_discard, "_rmtree_at", side_effect=partial_eio_reoff):
            code, p_re = self.cli("POST", f"/jobs/{j_reoff}/discard-output", {
                "confirm_job_id": j_reoff, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(code, 503, p_re)

        # Single offload, batch offload, and worker offload to BOTH cold-a AND symlink alias cold-alias
        # are blocked 409 cold_discard_pending!
        for blocked_tid, target_obj in (("cold-a", loaded_targets[0]), ("cold-alias", loaded_targets[1])):
            code, err_s = self.cli("POST", f"/jobs/{j_reoff}/offload-output", {
                "confirm_job_id": j_reoff, "target_id": blocked_tid,
            })
            self.assertEqual(code, 409, (blocked_tid, err_s))
            self.assertEqual(err_s["code"], "cold_discard_pending")
            code, err_b = self.cli("POST", "/jobs/cleanup/batch", {
                "action": "offload", "job_ids": [j_reoff], "target_id": blocked_tid, "confirm_count": 1,
            })
            self.assertEqual(code, 409, (blocked_tid, err_b))
            self.assertEqual(err_b["code"], "cold_discard_pending")
            with self.assertRaises(job_discard.DiscardError) as w_ctx:
                job_discard._offload_one_job(
                    {"job_id": j_reoff, "mode": "full", "protected_paths": []},
                    target_obj, self.jobs.dir, self.jobs.job_discard.db_path,
                    "admin", None, "ff0000000099", all_targets=loaded_targets,
                )
            self.assertEqual(w_ctx.exception.code, "cold_discard_pending")
        self.assertTrue((Path(self.jobs.dir) / j_reoff / "out" / "a.bin").is_file(), "center files untouched")

        # Offloading to a genuinely independent cold target (cold-b) is STILL allowed!
        code, o_b = self.cli("POST", f"/jobs/{j_reoff}/offload-output", {
            "confirm_job_id": j_reoff, "target_id": "cold-b",
        })
        self.assertEqual(code, 202, o_b)
        self.assertEqual(_wait_for_job(self.jobs, o_b["job"]["id"]).get("outcome"), "succeeded")
        self.assertTrue((cold_b / "job-outputs" / j_reoff / "out" / "a.bin").is_file())

        # Completing the pending discard on cold-a cleans ONLY cold-a and leaves cold-b & output_offloaded.json intact!
        code, fin_a = self.cli("POST", f"/jobs/{j_reoff}/discard-output", {
            "confirm_job_id": j_reoff, "scope": "cold", "target_id": "cold-a",
        })
        self.assertEqual(code, 200, fin_a)
        self.assertFalse(cold_reoff_a.exists())
        self.assertTrue((cold_b / "job-outputs" / j_reoff / "out" / "a.bin").is_file())
        self.assertTrue((Path(self.jobs.dir) / j_reoff / "output_offloaded.json").is_file())
        code, st_b = self.cli("GET", f"/jobs/{j_reoff}")
        self.assertEqual(st_b["output_offload"]["target_id"], "cold-b")
        self.assertTrue(st_b["output_offload"]["can_restore"])

        # 4. Even without a pending discard, offloading a restored job to a symlink alias of the SAME
        #    physical directory must be refused (409 cold_target_alias_conflict) instead of treating
        #    one directory as two independent copies, while an independent cold target (cold-b) still works!
        j_alias2 = "dddd77770003"
        self._make_job(j_alias2, {"a.bin": b"Z" * 10000}, label="目录别名拒绝双副本测试")
        code, oa1 = self.cli("POST", f"/jobs/{j_alias2}/offload-output", {
            "confirm_job_id": j_alias2, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, oa1)
        self.assertEqual(_wait_for_job(self.jobs, oa1["job"]["id"]).get("outcome"), "succeeded")
        code, ra1 = self.cli("POST", f"/jobs/{j_alias2}/restore-output", {"confirm_job_id": j_alias2})
        self.assertEqual(code, 202, ra1)
        self.assertEqual(_wait_for_job(self.jobs, ra1["job"]["id"]).get("outcome"), "succeeded")
        code, err_al = self.cli("POST", f"/jobs/{j_alias2}/offload-output", {
            "confirm_job_id": j_alias2, "target_id": "cold-alias",
        })
        self.assertEqual(code, 409, err_al)
        self.assertEqual(err_al["code"], "cold_target_alias_conflict")
        code, ob2 = self.cli("POST", f"/jobs/{j_alias2}/offload-output", {
            "confirm_job_id": j_alias2, "target_id": "cold-b",
        })
        self.assertEqual(code, 202, ob2)
        self.assertEqual(_wait_for_job(self.jobs, ob2["job"]["id"]).get("outcome"), "succeeded")

        # 5. Distinct target root whose `job-outputs/` is symlinked to cold-a's `job-outputs/` MUST be
        #    rejected on offload (single, batch, and worker), leaving center files & cold-a intact!
        cold_shared_root = self.tmp / "cold-storage-distinct-root"
        cold_shared_root.mkdir(parents=True)
        os.symlink(str(self.cold_dir / "job-outputs"), str(cold_shared_root / "job-outputs"))
        cfg["targets"].append({
            "id": "cold-shared-jobs", "name": "共用子目录冷库", "role": "cold", "kind": "directory",
            "modes": ["sync", "move"], "layout": "archive_frames", "path": str(cold_shared_root),
            "min_free_bytes": 0,
        })
        self.storage_config.write_text(json.dumps(cfg), encoding="utf-8")
        loaded_targets = dataset_storage.load_storage_config(str(self.storage_config))
        self.jobs.dataset_storage._targets = tuple(loaded_targets)

        j_sub = "dddd77770004"
        self._make_job(j_sub, {"a.bin": b"S" * 16000, "b.bin": b"T" * 8000}, label="共用job-outputs防重迁测试")
        code, os1 = self.cli("POST", f"/jobs/{j_sub}/offload-output", {
            "confirm_job_id": j_sub, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, os1)
        self.assertEqual(_wait_for_job(self.jobs, os1["job"]["id"]).get("outcome"), "succeeded")
        code, rs1 = self.cli("POST", f"/jobs/{j_sub}/restore-output", {"confirm_job_id": j_sub})
        self.assertEqual(code, 202, rs1)
        self.assertEqual(_wait_for_job(self.jobs, rs1["job"]["id"]).get("outcome"), "succeeded")
        cold_sub_a = self.cold_dir / "job-outputs" / j_sub

        def partial_eio_sub(path, *a, **kw):
            if str(path) == j_sub and kw.get("dir_fd") is not None:
                (cold_sub_a / "out" / "a.bin").unlink()
                raise OSError(errno.EIO, "Input/output error")
            return real_rmtree(path, *a, **kw)

        with mock.patch.object(job_discard, "_rmtree_at", side_effect=partial_eio_sub):
            code, ps_err = self.cli("POST", f"/jobs/{j_sub}/discard-output", {
                "confirm_job_id": j_sub, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(code, 503, ps_err)

        # Single, batch, and worker offload to cold-shared-jobs MUST fail closed (`409 invalid_cold_dir`),
        # and center files stay untouched!
        code, sh_s = self.cli("POST", f"/jobs/{j_sub}/offload-output", {
            "confirm_job_id": j_sub, "target_id": "cold-shared-jobs",
        })
        self.assertEqual(code, 409, sh_s)
        self.assertEqual(sh_s["code"], "invalid_cold_dir")
        code, sh_b = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "offload", "job_ids": [j_sub], "target_id": "cold-shared-jobs", "confirm_count": 1,
        })
        self.assertEqual(code, 409, sh_b)
        self.assertEqual(sh_b["code"], "invalid_cold_dir")
        with self.assertRaises(job_discard.DiscardError) as sh_w:
            job_discard._offload_one_job(
                {"job_id": j_sub, "mode": "full", "protected_paths": []},
                loaded_targets[3], self.jobs.dir, self.jobs.job_discard.db_path,
                "admin", None, "ff0000000100", all_targets=loaded_targets,
            )
        self.assertEqual(sh_w.exception.code, "invalid_cold_dir")
        self.assertTrue((Path(self.jobs.dir) / j_sub / "out" / "a.bin").is_file())
        # Finish cold-a discard cleanly.
        code, fin_sub = self.cli("POST", f"/jobs/{j_sub}/discard-output", {
            "confirm_job_id": j_sub, "scope": "cold", "target_id": "cold-a",
        })
        self.assertEqual(code, 200, fin_sub)

        # 6. Real `shutil.rmtree` succeeds completely, ONLY the post-delete `lstat` hits transient `EIO`:
        #    persists `unverified_deleted` with full deleted_bytes & root identity; dropped mountpoint with
        #    a different dummy `job-outputs/` still fails closed `409 cold_copy_missing`; once the real
        #    volume is back, retrying completes the same `discard_id` AND unblocks re-offload to cold-a!
        j_post = "dddd77770005"
        self._make_job(j_post, {"a.bin": b"P" * 24000, "b.bin": b"Q" * 8000}, label="删后探测短暂EIO可续记测试")
        code, op1 = self.cli("POST", f"/jobs/{j_post}/offload-output", {
            "confirm_job_id": j_post, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, op1)
        self.assertEqual(_wait_for_job(self.jobs, op1["job"]["id"]).get("outcome"), "succeeded")

        cold_post_dir = self.cold_dir / "job-outputs" / j_post
        post_planned_bytes, post_planned_files = job_discard._dir_size_and_files(str(cold_post_dir))

        def eio_only_after_rmtree(p, *a, **kw):
            try:
                return real_lstat(p, *a, **kw)
            except FileNotFoundError:
                if str(p) == j_post and kw.get("dir_fd") is not None:
                    raise OSError(errno.EIO, "Transient EIO on post-delete lstat")
                raise

        with mock.patch.object(job_discard.os, "lstat", side_effect=eio_only_after_rmtree):
            code, pe_err = self.cli("POST", f"/jobs/{j_post}/discard-output", {
                "confirm_job_id": j_post, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(code, 503, pe_err)
        self.assertEqual(pe_err["code"], "discard_storage_error")
        self.assertEqual(pe_err["status"], "unverified_deleted")
        self.assertEqual(pe_err["deleted_bytes"], post_planned_bytes)
        self.assertEqual(pe_err["deleted_files"], post_planned_files)
        post_did = pe_err["discard_id"]
        self.assertFalse(cold_post_dir.exists(), "real rmtree actually removed the directory")
        self.assertTrue((Path(self.jobs.dir) / j_post / "output_offloaded.json").is_file())

        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            orig_post_root_id = db.execute(
                "SELECT cold_root_identity FROM job_output_discards WHERE discard_id=?",
                (post_did,),
            ).fetchone()[0]
        self.assertTrue(orig_post_root_id)

        # 6a. Dropped mountpoint (empty dummy `job-outputs/`) AND swapped volume containing a backup
        #     copy of the SAME job MUST fail closed `409 cold_volume_mismatch` — NEVER rebinding
        #     `cold_root_identity`, NEVER deleting the swapped volume's backup, NEVER unlinking marker!
        cold_post_backing = self.tmp / "cold-post-unmounted"
        self.cold_dir.rename(cold_post_backing)
        (self.cold_dir / "job-outputs").mkdir(parents=True)
        try:
            code, drop_err = self.cli("POST", f"/jobs/{j_post}/discard-output", {
                "confirm_job_id": j_post, "scope": "cold", "target_id": "cold-a",
            })
            self.assertEqual(code, 409, drop_err)
            self.assertEqual(drop_err["code"], "cold_volume_mismatch")
            self.assertTrue((Path(self.jobs.dir) / j_post / "output_offloaded.json").is_file())

            swapped_post_backup = self.cold_dir / "job-outputs" / j_post / "out" / "only_backup.bin"
            swapped_post_backup.parent.mkdir(parents=True)
            swapped_post_backup.write_bytes(b"ONLY-BACKUP" * 1024)
            (self.cold_dir / "job-outputs" / j_post / "offload-meta.json").write_text("{}", encoding="utf-8")
            code, swap_err = self.cli("POST", f"/jobs/{j_post}/discard-output", {
                "confirm_job_id": j_post, "scope": "cold", "target_id": "cold-a",
            })
            self.assertEqual(code, 409, swap_err)
            self.assertEqual(swap_err["code"], "cold_volume_mismatch")
            self.assertEqual(swapped_post_backup.read_bytes(), b"ONLY-BACKUP" * 1024, "swapped volume backup must NOT be deleted")
            self.assertTrue((self.cold_dir / "job-outputs" / j_post / "offload-meta.json").is_file())
            self.assertTrue((Path(self.jobs.dir) / j_post / "output_offloaded.json").is_file())
            with sqlite3.connect(self.jobs.job_discard.db_path) as db:
                drow_sw = db.execute(
                    "SELECT discard_id, status, deleted_bytes, cold_root_identity "
                    "FROM job_output_discards WHERE discard_id=?",
                    (post_did,),
                ).fetchone()
                omode_sw = db.execute(
                    "SELECT mode FROM job_output_offloads WHERE job_id=? ORDER BY rowid DESC LIMIT 1",
                    (j_post,),
                ).fetchone()[0]
            self.assertEqual(drow_sw, (post_did, "unverified_deleted", post_planned_bytes, orig_post_root_id))
            self.assertEqual(omode_sw, "discard_unverified")
        finally:
            shutil.rmtree(self.cold_dir)
            cold_post_backing.rename(self.cold_dir)

        # 6b. Even on the EXACT SAME volume, if `job-outputs/<jid>` unexpectedly reappears while
        #     `unverified_deleted`, retry MUST NOT recursively delete it (`409 cold_copy_reappeared`)!
        reappeared_file = cold_post_dir / "out" / "reappeared.bin"
        reappeared_file.parent.mkdir(parents=True)
        reappeared_file.write_bytes(b"KEEP-ME" * 256)
        try:
            code, reap_err = self.cli("POST", f"/jobs/{j_post}/discard-output", {
                "confirm_job_id": j_post, "scope": "cold", "target_id": "cold-a",
            })
            self.assertEqual(code, 409, reap_err)
            self.assertEqual(reap_err["code"], "cold_copy_reappeared")
            self.assertEqual(reappeared_file.read_bytes(), b"KEEP-ME" * 256, "reappeared dir must NEVER be rmtree'd")
            self.assertTrue((Path(self.jobs.dir) / j_post / "output_offloaded.json").is_file())
            with sqlite3.connect(self.jobs.job_discard.db_path) as db:
                drow_reap = db.execute(
                    "SELECT discard_id, status, deleted_bytes, cold_root_identity "
                    "FROM job_output_discards WHERE discard_id=?",
                    (post_did,),
                ).fetchone()
            self.assertEqual(drow_reap, (post_did, "unverified_deleted", post_planned_bytes, orig_post_root_id))
        finally:
            shutil.rmtree(cold_post_dir)

        # 6c. On the EXACT SAME volume, if pre-check `lstat` confirms absence AND the second `lstat`
        #     in the confirmation path hits a transient `EIO`, `unverified_deleted` + `orig_post_root_id`
        #     MUST be preserved (NEVER downgraded to `in_progress` or `partial_failed`!), so the next
        #     normal retry finalizes `post_did` cleanly and unblocks re-offload!
        import inspect
        probe_counts = {"precheck": 0, "confirm": 0}
        real_lstat_at_or_none = job_discard._lstat_at_or_none

        def eio_on_confirm_lstat(name, dir_fd):
            if str(name) == j_post:
                frame = inspect.currentframe().f_back
                caller = ""
                while frame is not None:
                    if frame.f_code.co_filename.endswith("job_discard.py"):
                        caller = frame.f_code.co_name
                        break
                    frame = frame.f_back
                if caller == "_validate_cold_copies_for_discard":
                    probe_counts["precheck"] += 1
                elif caller == "discard":
                    probe_counts["confirm"] += 1
                    raise OSError(errno.EIO, "Transient EIO on confirmation lstat")
            return real_lstat_at_or_none(name, dir_fd)

        with mock.patch.object(job_discard, "_lstat_at_or_none", side_effect=eio_on_confirm_lstat):
            code, v2_err = self.cli("POST", f"/jobs/{j_post}/discard-output", {
                "confirm_job_id": j_post, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(probe_counts, {"precheck": 1, "confirm": 1}, "must pass precheck absence and hit EIO on confirmation")
        self.assertEqual(code, 503, v2_err)
        self.assertEqual(v2_err["code"], "discard_storage_error")
        self.assertEqual(v2_err["status"], "unverified_deleted")
        self.assertEqual(v2_err["discard_id"], post_did)
        self.assertEqual(v2_err["deleted_bytes"], post_planned_bytes)
        self.assertTrue((Path(self.jobs.dir) / j_post / "output_offloaded.json").is_file())
        with sqlite3.connect(self.jobs.job_discard.db_path) as db:
            drow_v2 = db.execute(
                "SELECT discard_id, status, deleted_bytes, cold_root_identity "
                "FROM job_output_discards WHERE discard_id=?",
                (post_did,),
            ).fetchone()
            omode_v2 = db.execute(
                "SELECT mode FROM job_output_offloads WHERE job_id=? ORDER BY rowid DESC LIMIT 1",
                (j_post,),
            ).fetchone()[0]
        self.assertEqual(drow_v2, (post_did, "unverified_deleted", post_planned_bytes, orig_post_root_id))
        self.assertEqual(omode_v2, "discard_unverified")

        # Once the real volume is online & healthy (same job-outputs dev:ino), retry finalizes post_did cleanly!
        code, post_ok = self.cli("POST", f"/jobs/{j_post}/discard-output", {
            "confirm_job_id": j_post, "scope": "cold", "target_id": "cold-a",
        })
        self.assertEqual(code, 200, post_ok)
        self.assertEqual(post_ok["discard_id"], post_did)
        self.assertEqual(post_ok["status"], "completed")
        self.assertEqual(post_ok["deleted_bytes"], post_planned_bytes)
        self.assertEqual(post_ok["deleted_files"], post_planned_files)
        self.assertFalse((Path(self.jobs.dir) / j_post / "output_offloaded.json").exists())

        # Re-offloading to cold-a is now unblocked!
        (Path(self.jobs.dir) / j_post / "out" / "fresh.bin").write_bytes(b"N" * 4096)
        code, re_ok = self.cli("POST", f"/jobs/{j_post}/offload-output", {
            "confirm_job_id": j_post, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, re_ok)
        self.assertEqual(_wait_for_job(self.jobs, re_ok["job"]["id"]).get("outcome"), "succeeded")

        # 7. Mid-request volume swap AFTER `job-outputs` identity verification & DB audit update and
        #    RIGHT BEFORE `shutil.rmtree`: because deletion is bound to the open `job-outputs` dir_fd,
        #    ONLY the original verified volume's copy is removed and the swapped volume's complete
        #    backup at the mount path remains 100% untouched!
        j_race = "dddd77770006"
        self._make_job(j_race, {"a.bin": b"R" * 24000, "b.bin": b"S" * 8000}, label="删前换卷dir_fd绑定测试")
        code, or1 = self.cli("POST", f"/jobs/{j_race}/offload-output", {
            "confirm_job_id": j_race, "target_id": "cold-a",
        })
        self.assertEqual(code, 202, or1)
        self.assertEqual(_wait_for_job(self.jobs, or1["job"]["id"]).get("outcome"), "succeeded")

        cold_race_dir = self.cold_dir / "job-outputs" / j_race
        race_planned_bytes, race_planned_files = job_discard._dir_size_and_files(str(cold_race_dir))

        def partial_eio_race(path, *a, **kw):
            if str(path) == j_race and kw.get("dir_fd") is not None:
                (cold_race_dir / "out" / "a.bin").unlink()
                raise OSError(errno.EIO, "Input/output error")
            return real_rmtree(path, *a, **kw)

        with mock.patch.object(job_discard, "_rmtree_at", side_effect=partial_eio_race):
            code, race_mid = self.cli("POST", f"/jobs/{j_race}/discard-output", {
                "confirm_job_id": j_race, "scope": "cold", "target_id": "cold-a",
            })
        self.assertEqual(code, 503, race_mid)
        race_did = race_mid["discard_id"]
        self.assertEqual(race_mid["status"], "partial_failed")
        self.assertTrue((cold_race_dir / "out" / "b.bin").is_file())

        # Prepare replacement volume B holding a complete independent backup of `j_race`.
        race_vol_a_moved = self.tmp / "cold-race-vol-a-moved"
        race_vol_b = self.tmp / "cold-race-vol-b"
        vol_b_backup_file = race_vol_b / "job-outputs" / j_race / "out" / "only_backup.bin"
        vol_b_backup_file.parent.mkdir(parents=True)
        vol_b_backup_payload = b"SWAPPED-VOL-B-BACKUP" * 1024
        vol_b_backup_file.write_bytes(vol_b_backup_payload)
        (race_vol_b / "job-outputs" / j_race / "offload-meta.json").write_text('{"vol":"B"}', encoding="utf-8")

        swapped_state = {"done": False}

        def swap_mount_right_before_rmtree(name, dir_fd):
            if str(name) == j_race and not swapped_state["done"]:
                frame = inspect.currentframe().f_back
                caller = ""
                while frame is not None:
                    if frame.f_code.co_filename.endswith("job_discard.py"):
                        caller = frame.f_code.co_name
                        break
                    frame = frame.f_back
                if caller == "discard":
                    # Trigger swap AFTER identity check & DB `in_progress` write, right before `rmtree`!
                    swapped_state["done"] = True
                    self.cold_dir.rename(race_vol_a_moved)
                    race_vol_b.rename(self.cold_dir)
            return real_lstat_at_or_none(name, dir_fd)

        try:
            with mock.patch.object(job_discard, "_lstat_at_or_none", side_effect=swap_mount_right_before_rmtree):
                code, race_ok = self.cli("POST", f"/jobs/{j_race}/discard-output", {
                    "confirm_job_id": j_race, "scope": "cold", "target_id": "cold-a",
                })
            self.assertTrue(swapped_state["done"], "mount swap hook must have fired right before rmtree")
            self.assertEqual(code, 200, race_ok)
            self.assertEqual(race_ok["discard_id"], race_did)
            self.assertEqual(race_ok["status"], "completed")
            self.assertEqual(race_ok["deleted_bytes"], race_planned_bytes)
            self.assertEqual(race_ok["deleted_files"], race_planned_files)
            # Original Volume A's job directory was genuinely deleted via its open root_fd!
            self.assertFalse((race_vol_a_moved / "job-outputs" / j_race).exists())
            # Swapped Volume B's complete backup at `self.cold_dir` MUST remain 100% untouched!
            self.assertEqual(
                (self.cold_dir / "job-outputs" / j_race / "out" / "only_backup.bin").read_bytes(),
                vol_b_backup_payload,
            )
            self.assertEqual(
                (self.cold_dir / "job-outputs" / j_race / "offload-meta.json").read_text(encoding="utf-8"),
                '{"vol":"B"}',
            )
        finally:
            if race_vol_a_moved.exists():
                if self.cold_dir.exists():
                    shutil.rmtree(self.cold_dir)
                race_vol_a_moved.rename(self.cold_dir)
            if race_vol_b.exists():
                shutil.rmtree(race_vol_b)

    def test_compact_provenance_leftover_recognition_batch_discard_and_fail_closed_guards(self):
        # Simulate real 4k/multiscene pattern: active `-compact` dataset has `path: "archive:..."`
        # with `raw.path: "job:<jid>:<rel>"` and NO superseded raw dataset version!
        j_ok_a = "c0de00000001"        # purged compact-provenance leftover (0 protected files + external symlink)
        j_ok_b = "c0de00000002"        # purged compact-provenance leftover (1 protected source + relative preview)
        j_ok_off = "c0de00000003"      # purged leftover offloaded, then later cited by a research note
        j_unpurged = "c0de00000004"    # raw.path in excluded_frames still exists on disk -> MUST block!
        j_rsh = "c0de00000005"         # purged leftover ALSO cited in a research note -> MUST fail-closed!
        j_req = "c0de00000006"         # purged leftover ALSO cited in a requirement -> MUST fail-closed!
        j_gl = "c0de00000007"          # purged leftover ALSO cited in gray_layer_versions -> MUST fail-closed!
        j_nonds = "c0de00000008"       # purged leftover ALSO cited by a non-dataset result -> MUST fail-closed!
        j_freetxt = "c0de00000009"     # purged leftover ALSO mentioned in another dataset's free text -> MUST fail-closed!
        j_emptysrc = "c0de0000000a"    # purged leftover with empty-path job_output source -> MUST fail-closed!
        j_eio = "c0de0000000b"         # purged leftover hitting partial EIO during center discard -> resumes cleanly!
        j_man_cmp = "c0de000000ff"
        j_man_other = "c0de000000fe"

        external_precious = self.tmp / "precious_outside_target.txt"
        external_precious.write_bytes(b"DO-NOT-DELETE-EXTERNAL")

        self._make_job(j_ok_a, {
            "replay/rejected_01.raw": b"A" * 24000,
            "replay/rejected_02.raw": b"B" * 16000,
        }, label="4k-局1-拒收残留")
        os.symlink(external_precious, Path(self.jobs.dir) / j_ok_a / "out" / "replay" / "ext_link")

        prot_report = b'{"batch":"ok"}'
        prot_preview = b"PNG-PREVIEW-BYTES"
        pv_doc = json.dumps({"schema": "hgamey/dataset-previews@1", "files": ["frames/f2/8x4.jpg"]}).encode("utf-8")
        self._make_job(j_ok_b, {
            "gi_replay/report.json": prot_report,
            "pub/previews.json": pv_doc,
            "pub/frames/f2/8x4.jpg": prot_preview,
            "replay/rejected_b.raw": b"C" * 20000,
        }, label="4k-局2-带受保护报告与相对预览")

        self._make_job(j_ok_off, {"replay/rejected_off.raw": b"O" * 18000}, label="4k-局3-迁冷后增研究引用")
        self._make_job(j_unpurged, {
            "capture/excl_f09.raw": b"U" * 4096,
            "replay/extra.raw": b"V" * 18000,
        }, label="未清空excluded_frames原件")
        self._make_job(j_rsh, {"replay/rejected_rsh.raw": b"R" * 32000}, label="兼被研究留言引用")
        self._make_job(j_req, {"replay/rejected_req.raw": b"Q" * 28000}, label="兼被要求对照引用")
        self._make_job(j_gl, {"replay/rejected_gl.raw": b"G" * 26000}, label="兼被灰层版本引用")
        self._make_job(j_nonds, {"replay/rejected_nonds.raw": b"N" * 22000}, label="兼被非数据集结果引用")
        self._make_job(j_freetxt, {"replay/rejected_ft.raw": b"F" * 21000}, label="兼被另一数据集文本提及")
        self._make_job(j_emptysrc, {"replay/rejected_es.raw": b"E" * 19000}, label="源路径为空")
        self._make_job(j_eio, {
            "gi_replay/report.json": prot_report,
            "replay/part_1.raw": b"1" * 12000,
            "replay/part_2.raw": b"2" * 14000,
        }, label="中心残留部分EIO恢复")

        all_cap_jids = [j_ok_a, j_ok_b, j_ok_off, j_rsh, j_req, j_gl, j_nonds, j_freetxt, j_emptysrc, j_eio]
        cmp_frames = [
            {
                "frame": f"f{idx:04d}",
                "job": jid,
                "tiers": {
                    "8x4": {
                        "tonemapped": {
                            "path": f"archive:frames/{jid[:8]}-{idx}/8x4/tonemapped.png",
                            "bytes": 64,
                            "raw": {"path": f"job:{jid}:capture/f{idx:04d}.raw", "bytes": 128},
                        }
                    }
                },
            }
            for idx, jid in enumerate(all_cap_jids, 1)
        ]
        cmp_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": all_cap_jids + [j_unpurged],
            "frames": cmp_frames,
            "excluded_frames": [{
                "frame": "f0009",
                "job": j_unpurged,
                "tiers": {
                    "8x4": {
                        "tonemapped": {
                            "path": f"archive:frames/{j_unpurged[:8]}-9/8x4/tonemapped.png",
                            "bytes": 64,
                            "raw": {"path": f"job:{j_unpurged}:capture/excl_f09.raw", "bytes": 4096},
                        }
                    }
                },
            }],
        }
        self._make_job(j_man_cmp, {"dataset-manifest.json": json.dumps(cmp_manifest)})
        self._register_result(
            "ds-4k-compact-only", job_id=j_man_cmp,
            dataset={"name": "4K精简", "version": "20261214-compact", "pairing": "real"},
            sources=[
                {"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_cmp, "path": "dataset-manifest.json"},
                {"kind": "job_output", "name": "job-report-b", "job_id": j_ok_b, "path": "gi_replay/report.json"},
                {"kind": "job_output", "name": "previews", "job_id": j_ok_b, "path": "pub/previews.json"},
                {"kind": "job_output", "name": "job-report-eio", "job_id": j_eio, "path": "gi_replay/report.json"},
            ],
        )
        # Simulate a legacy/unvalidated DB result row with an empty-path job_output source for j_emptysrc:
        # must fail closed (whole-dir protected).
        with self.jobs.results._db(True) as rdb:
            row = rdb.execute("SELECT manifest FROM results WHERE result_id='ds-4k-compact-only'").fetchone()
            mdoc = json.loads(row["manifest"])
            mdoc["sources"].append({"kind": "job_output", "name": "whole-dir-src", "job_id": j_emptysrc, "path": ""})
            rdb.execute(
                "UPDATE results SET manifest=? WHERE result_id='ds-4k-compact-only'",
                (json.dumps(mdoc, ensure_ascii=False),),
            )

        # Register secondary references that MUST cause fail-closed protection:
        # 1) Research note referencing j_rsh
        code, r_ok = self.cli("POST", "/research-state/research/rsh-leftover-guard", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-lg-r1",
            "base_revision": None,
            "data": {"title": "残留引用保护", "objective": "验证研究留言 fail-closed"},
        })
        self.assertEqual(code, 201, r_ok)
        code, n_ok = self.cli("POST", "/research-state/note/n-leftover-guard", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-lg-n1",
            "base_revision": None,
            "data": {
                "research_id": "rsh-leftover-guard",
                "text": f"波7复核留言：核对采集作业 {j_rsh} 的拒收帧",
                "evidence_refs": [{"kind": "job", "node_id": self.node_id, "job_id": j_rsh}],
            },
        })
        self.assertEqual(code, 201, n_ok)

        # 2) Requirement referencing j_req
        code, req_ok = self.cli("POST", "/requirements", {
            "id": "req-leftover-guard",
            "group": "质检",
            "title": "验证项",
            "status": "met",
            "fact": f"证据来自 {j_req}",
            "evidence": [{"kind": "job", "id": j_req, "label": "采集"}],
        })
        self.assertEqual(code, 200, req_ok)

        # 3) Gray layer referencing j_gl
        db_path = Path(self.jobs.data_root) / "_results" / "dataset_ops.sqlite3"
        with sqlite3.connect(db_path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS gray_layer_versions (
                    layer_id TEXT PRIMARY KEY,
                    source_commit TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    evidence_jobs_json TEXT NOT NULL DEFAULT '[]',
                    registered_by TEXT NOT NULL,
                    registered_at REAL NOT NULL
                )
            """)
            db.execute(
                "INSERT INTO gray_layer_versions "
                "(layer_id, source_commit, sha256, size_bytes, filename, note, evidence_jobs_json, registered_by, registered_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("layer-guard", "deadbeef", "b" * 64, 1024, "libVkLayer_refknobs.so",
                 "回归证据", json.dumps([j_gl]), "admin", 1700000000.0),
            )
            db.commit()

        # 4) Non-dataset result referencing j_nonds
        self._register_result("res-nonds-guard", job_id=j_nonds, dataset=None, sources=[])

        # 5) Another dataset mentioning j_freetxt only in manifest text (NOT in its dataset-manifest frames/jobs)
        other_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_man_other],
            "frames": [{
                "frame": "f0001", "job": j_man_other,
                "tiers": {"8x4": {"tonemapped": {"path": "archive:frames/other-1/8x4/tonemapped.png", "bytes": 32}}},
            }],
        }
        self._make_job(j_man_other, {"dataset-manifest.json": json.dumps(other_manifest)})
        self._register_result(
            "ds-other-mention", job_id=j_man_other,
            dataset={"name": "其他集", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_other,
                      "path": "dataset-manifest.json"}],
            limitations=[f"对比了 job:{j_freetxt}:replay/rejected_ft.raw 的异常帧"],
        )

        # Listing MUST show ONLY the 4 clean compact-provenance leftovers (j_ok_a, j_ok_b, j_ok_off, j_eio)!
        code, listing = self.cli("GET", "/jobs/unreferenced-outputs?category=purged_capture_leftover")
        self.assertEqual(code, 200, listing)
        listed_by_id = {x["job_id"]: x for x in listing["purged_leftover_items"]}
        self.assertEqual(set(listed_by_id), {j_ok_a, j_ok_b, j_ok_off, j_eio})
        self.assertEqual(listed_by_id[j_ok_a]["reclaimable_bytes"], 40000)
        self.assertEqual(listed_by_id[j_ok_a]["protected_files"], 0)
        self.assertEqual(listed_by_id[j_ok_a]["datasets"], ["ds-4k-compact-only"])
        self.assertTrue(listed_by_id[j_ok_a]["can_offload"])
        self.assertTrue(listed_by_id[j_ok_a]["can_discard"])
        # j_ok_b protects report.json + pub/previews.json + pub/frames/f2/8x4.jpg (3 protected files!)
        self.assertEqual(listed_by_id[j_ok_b]["protected_files"], 3)
        self.assertEqual(listed_by_id[j_ok_b]["reclaimable_bytes"], 20000)

        # Every blocked job MUST fail closed (409 job_referenced) on BOTH offload AND discard!
        for blocked_jid in (j_unpurged, j_rsh, j_req, j_gl, j_nonds, j_freetxt, j_emptysrc):
            code, err_d = self.cli("POST", f"/jobs/{blocked_jid}/discard-output", {"confirm_job_id": blocked_jid})
            self.assertEqual(code, 409, (blocked_jid, err_d))
            self.assertEqual(err_d["code"], "job_referenced", (blocked_jid, err_d))
            code, err_o = self.cli("POST", f"/jobs/{blocked_jid}/offload-output", {"confirm_job_id": blocked_jid})
            self.assertEqual(code, 409, (blocked_jid, err_o))
            self.assertEqual(err_o["code"], "job_referenced", (blocked_jid, err_o))

        # Batch discard mixing 1 valid leftover (j_ok_a) + 1 research-referenced job (j_rsh)
        # MUST fail closed BEFORE deleting ANY file from j_ok_a!
        code, batch_err = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "discard", "scope": "center", "job_ids": [j_ok_a, j_rsh], "confirm_count": 2,
        })
        self.assertEqual(code, 409, batch_err)
        self.assertEqual(batch_err["code"], "job_referenced")
        self.assertTrue((Path(self.jobs.dir) / j_ok_a / "out" / "replay" / "rejected_01.raw").is_file())

        # Populate a real export cache entry for j_ok_b via HTTP to verify leftover discard clears it too
        # (even when protected source files remain in out/).
        conn_ec = http.client.HTTPConnection(*self.address, timeout=15)
        try:
            conn_ec.request("GET", f"/jobs/{j_ok_b}/out", headers={"Authorization": f"Bearer {core.ADMIN}"})
            resp_ec = conn_ec.getresponse()
            resp_ec.read()
            self.assertEqual(resp_ec.status, 200)
        finally:
            conn_ec.close()
        self.assertTrue(list((Path(self.jobs.dir) / j_ok_b).glob(".outcache-*.tar.gz")))

        # Batch discard of clean leftovers [j_ok_a, j_ok_b] succeeds:
        # - j_ok_a: all leftover files + symlink removed (external target untouched!), output_discarded.json written.
        # - j_ok_b: ONLY rejected_b.raw removed; report.json, previews.json, and relative preview image preserved!
        code, batch_ok = self.cli("POST", "/jobs/cleanup/batch", {
            "action": "discard", "scope": "center", "job_ids": [j_ok_a, j_ok_b], "confirm_count": 2,
            "note": "批量清理已精简采集残留",
        })
        self.assertEqual(code, 200, batch_ok)
        self.assertEqual(batch_ok["count"], 2)
        self.assertEqual(batch_ok["deleted_files"], 3)
        self.assertEqual(batch_ok["reclaimable_bytes"], 60000)
        self.assertEqual(list((Path(self.jobs.dir) / j_ok_b).glob(".outcache-*.tar.gz")), [])
        self.assertEqual(external_precious.read_bytes(), b"DO-NOT-DELETE-EXTERNAL")
        self.assertEqual(list((Path(self.jobs.dir) / j_ok_a / "out").iterdir()), [])
        self.assertTrue((Path(self.jobs.dir) / j_ok_a / "output_discarded.json").is_file())
        jdir_b = Path(self.jobs.dir) / j_ok_b / "out"
        self.assertFalse((jdir_b / "replay").exists())
        self.assertEqual((jdir_b / "gi_replay" / "report.json").read_bytes(), prot_report)
        self.assertEqual((jdir_b / "pub" / "previews.json").read_bytes(), pv_doc)
        self.assertEqual((jdir_b / "pub" / "frames" / "f2" / "8x4.jpg").read_bytes(), prot_preview)
        self.assertFalse((Path(self.jobs.dir) / j_ok_b / "output_discarded.json").exists())

        # Offload j_ok_off in leftover mode -> appears in offloaded_job -> then cite j_ok_off in a research note
        # -> MUST immediately disappear from offloaded_job and fail-closed on cold discard!
        code, off_start = self.cli("POST", f"/jobs/{j_ok_off}/offload-output", {"confirm_job_id": j_ok_off})
        self.assertEqual(code, 202, off_start)
        done = _wait_for_job(self.jobs, off_start["job"]["id"])
        self.assertEqual(done.get("outcome"), "succeeded", done)
        code, off_list1 = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, off_list1)
        self.assertIn(j_ok_off, [x["job_id"] for x in off_list1["cleanup_items"]])

        code, n_late = self.cli("POST", "/research-state/note/n-late-cite", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-lg-n2",
            "base_revision": None,
            "data": {
                "research_id": "rsh-leftover-guard",
                "text": f"事后引用已迁冷存储残留：需要保留冷副本 {j_ok_off}",
            },
        })
        self.assertEqual(code, 201, n_late)
        code, off_list2 = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, off_list2)
        self.assertNotIn(j_ok_off, [x["job_id"] for x in off_list2["cleanup_items"]])
        code, err_cold_rsh = self.cli("POST", f"/jobs/{j_ok_off}/discard-output", {
            "confirm_job_id": j_ok_off, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 409, err_cold_rsh)
        self.assertEqual(err_cold_rsh["code"], "job_referenced")
        self.assertTrue((self.cold_dir / "job-outputs" / j_ok_off / "out" / "replay" / "rejected_off.raw").is_file())

        # Partial EIO during center leftover discard on j_eio -> persists partial_failed with exact bytes,
        # preserves gi_replay/report.json, and retrying resumes the same discard_id cleanly!
        import errno
        real_unlink = os.unlink
        injected = {"hit": False}

        def fail_on_part2(path, *args, **kwargs):
            if str(path) == "part_2.raw" and not injected["hit"]:
                injected["hit"] = True
                raise OSError(errno.EIO, "simulated center leftover EIO", str(path))
            return real_unlink(path, *args, **kwargs)

        with mock.patch("job_discard.os.unlink", side_effect=fail_on_part2):
            code, eio_err = self.cli("POST", f"/jobs/{j_eio}/discard-output", {"confirm_job_id": j_eio})
        self.assertEqual(code, 503, eio_err)
        self.assertEqual(eio_err["code"], "discard_storage_error")
        self.assertEqual(eio_err["status"], "partial_failed")
        self.assertEqual(eio_err["mode"], "leftover")
        self.assertEqual(eio_err["protected_files"], 1)
        self.assertEqual(eio_err["planned_bytes"], 26000)
        eio_did = eio_err["discard_id"]
        self.assertEqual((Path(self.jobs.dir) / j_eio / "out" / "gi_replay" / "report.json").read_bytes(), prot_report)

        code, eio_ok = self.cli("POST", f"/jobs/{j_eio}/discard-output", {"confirm_job_id": j_eio})
        self.assertEqual(code, 200, eio_ok)
        self.assertEqual(eio_ok["discard_id"], eio_did)
        self.assertEqual(eio_ok["mode"], "leftover")
        self.assertEqual(eio_ok["protected_files"], 1)
        self.assertEqual(eio_ok["deleted_bytes"], 26000)
        self.assertEqual((Path(self.jobs.dir) / j_eio / "out" / "gi_replay" / "report.json").read_bytes(), prot_report)
        self.assertFalse((Path(self.jobs.dir) / j_eio / "out" / "replay").exists())

        # No leftover items remain in purged_capture_leftover!
        code, final_list = self.cli("GET", "/jobs/unreferenced-outputs?category=purged_capture_leftover")
        self.assertEqual(code, 200, final_list)
        self.assertEqual(final_list["purged_leftover_items"], [])

        # A `mode="full"` cold copy on a referenced job MUST NEVER appear in offloaded_job or be discardable!
        full_cold_out = self.cold_dir / "job-outputs" / j_ok_a / "out"
        full_cold_out.mkdir(parents=True, exist_ok=True)
        (full_cold_out / "full_copy.bin").write_bytes(b"FULL-COPY" * 64)
        with sqlite3.connect(db_path) as db:
            db.execute(
                """INSERT INTO job_output_offloads
                   (offload_id, job_id, at, actor, target_id, target_name, rel_path, mode,
                    offloaded_files, offloaded_bytes, protected_files, worker_job_id, note)
                   VALUES ('jo-full-guard', ?, 1700000005.0, 'admin', 'cold-share', '冷存储', ?, 'full',
                           1, 576, 0, NULL, 'synthetic full copy')""",
                (j_ok_a, f"job-outputs/{j_ok_a}/out"),
            )
            db.commit()
        code, full_off_list = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, full_off_list)
        self.assertNotIn(j_ok_a, [x["job_id"] for x in full_off_list["cleanup_items"]])
        code, err_full_cold = self.cli("POST", f"/jobs/{j_ok_a}/discard-output", {
            "confirm_job_id": j_ok_a, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 409, err_full_cold)
        self.assertEqual(err_full_cold["code"], "job_referenced")
        self.assertTrue((full_cold_out / "full_copy.bin").is_file())

    def test_review_regressions_same_dataset_refs_cold_promoted_source_and_queued_offload_race(self):
        """Regression tests for all three review findings:
        1) Same-dataset timing.source & qc.source are protected (never deleted as leftover);
           unclassified job:<id>:<path> text refs in the same dataset's limitations/manifest fail closed.
        2) A leftover file moved to cold and later registered as a result job_output source (cold is the
           only copy) MUST be excluded from offloaded_job and blocked on scope='cold' discard (409).
        3) A research note registered AFTER offload returns 202 and BEFORE the worker starts (or before
           the worker removes center files) MUST abort the worker and preserve all center files."""
        # --- Case 1: Same-dataset timing.source, qc.source, and unclassified limitations job: ref ---
        j_timing_only = "d10000000001"
        j_timing_mix = "d10000000002"
        j_same_lim = "d10000000003"
        j_same_dm_txt = "d10000000004"
        j_man_c1 = "d100000000ff"
        j_man_c1_txt = "d100000000fe"

        idx_csv = b"frame,present_ns\n1,1000000\n"
        qc_json = b'{"frame":1,"ok":true}'
        lim_ev = b"UNIQUE-LIMITATION-EVIDENCE"
        dm_ev = b"UNIQUE-MANIFEST-TEXT-EVIDENCE"
        self._make_job(j_timing_only, {
            "burst/index.csv": idx_csv,
            "replay/b0_replay.json": qc_json,
        }, label="仅剩timing.source与qc.source")
        self._make_job(j_timing_mix, {
            "burst/index.csv": idx_csv,
            "replay/b0_replay.json": qc_json,
            "replay/rejected_extra.raw": b"R" * 16000,
        }, label="含timing.source+qc.source+拒收raw")
        self._make_job(j_same_lim, {
            "evidence/check.bin": lim_ev,
            "replay/rejected.raw": b"L" * 16000,
        }, label="同数据集limitations文本引用")
        self._make_job(j_same_dm_txt, {
            "evidence/dm_note.bin": dm_ev,
            "replay/rejected.raw": b"M" * 16000,
        }, label="同数据集manifest未知字段引用")

        def _cmp_frame(jid, idx, with_qc=False):
            fr = {
                "frame": f"f{idx:04d}",
                "job": jid,
                "tiers": {
                    "8x4": {
                        "tonemapped": {
                            "path": f"archive:frames/{jid[:8]}-{idx}/8x4/tonemapped.png",
                            "bytes": 64,
                            "raw": {"path": f"job:{jid}:capture/f{idx:04d}.raw", "bytes": 128},
                        }
                    }
                },
            }
            if with_qc:
                fr["qc"] = {"keep": True, "source": f"job:{jid}:replay/b0_replay.json"}
            return fr

        c1_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_timing_only, j_timing_mix, j_same_lim],
            "timing": {
                "source": [
                    f"job:{j_timing_only}:burst/index.csv",
                    f"job:{j_timing_mix}:burst/index.csv",
                ],
            },
            "frames": [
                _cmp_frame(j_timing_only, 1, with_qc=True),
                _cmp_frame(j_timing_mix, 2, with_qc=True),
                _cmp_frame(j_same_lim, 3),
            ],
        }
        self._make_job(j_man_c1, {"dataset-manifest.json": json.dumps(c1_manifest)})
        self._register_result(
            "ds-c1-same-dataset", job_id=j_man_c1,
            dataset={"name": "同集引用保护", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_c1,
                      "path": "dataset-manifest.json"}],
            limitations=[f"唯一核查证据见 job:{j_same_lim}:evidence/check.bin"],
        )

        c1_txt_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_same_dm_txt],
            "limitations": [f"额外证据在 job:{j_same_dm_txt}:evidence/dm_note.bin"],
            "frames": [_cmp_frame(j_same_dm_txt, 4)],
        }
        self._make_job(j_man_c1_txt, {"dataset-manifest.json": json.dumps(c1_txt_manifest)})
        self._register_result(
            "ds-c1-manifest-text", job_id=j_man_c1_txt,
            dataset={"name": "清单文本引用保护", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_c1_txt,
                      "path": "dataset-manifest.json"}],
        )

        code, lst1 = self.cli("GET", "/jobs/unreferenced-outputs?category=purged_capture_leftover")
        self.assertEqual(code, 200, lst1)
        by_id1 = {x["job_id"]: x for x in lst1["purged_leftover_items"]}
        # Only j_timing_mix has non-protected leftovers (16000 B), with 2 protected files (index.csv + b0_replay.json).
        self.assertEqual(set(by_id1), {j_timing_mix})
        self.assertEqual(by_id1[j_timing_mix]["reclaimable_bytes"], 16000)
        self.assertEqual(by_id1[j_timing_mix]["protected_files"], 2)

        # j_timing_only has ONLY protected timing.source & qc.source -> discard refuses & preserves both!
        code, err_to = self.cli("POST", f"/jobs/{j_timing_only}/discard-output", {"confirm_job_id": j_timing_only})
        self.assertEqual(code, 409, err_to)
        self.assertEqual(err_to["code"], "nothing_to_discard")
        self.assertEqual((Path(self.jobs.dir) / j_timing_only / "out" / "burst" / "index.csv").read_bytes(), idx_csv)
        self.assertEqual((Path(self.jobs.dir) / j_timing_only / "out" / "replay" / "b0_replay.json").read_bytes(), qc_json)

        # j_same_lim and j_same_dm_txt have unclassified job: text refs in the SAME dataset -> 409 job_referenced!
        for j_uncls in (j_same_lim, j_same_dm_txt):
            code, err_u = self.cli("POST", f"/jobs/{j_uncls}/discard-output", {"confirm_job_id": j_uncls})
            self.assertEqual(code, 409, (j_uncls, err_u))
            self.assertEqual(err_u["code"], "job_referenced")
            code, err_uo = self.cli("POST", f"/jobs/{j_uncls}/offload-output", {"confirm_job_id": j_uncls})
            self.assertEqual(code, 409, (j_uncls, err_uo))
            self.assertEqual(err_uo["code"], "job_referenced")
        self.assertEqual((Path(self.jobs.dir) / j_same_lim / "out" / "evidence" / "check.bin").read_bytes(), lim_ev)
        self.assertEqual((Path(self.jobs.dir) / j_same_dm_txt / "out" / "evidence" / "dm_note.bin").read_bytes(), dm_ev)

        # Discarding j_timing_mix deletes ONLY rejected_extra.raw and preserves timing.source & qc.source!
        code, ok_mix = self.cli("POST", f"/jobs/{j_timing_mix}/discard-output", {"confirm_job_id": j_timing_mix})
        self.assertEqual(code, 200, ok_mix)
        self.assertEqual(ok_mix["deleted_files"], 1)
        self.assertEqual(ok_mix["protected_files"], 2)
        self.assertEqual((Path(self.jobs.dir) / j_timing_mix / "out" / "burst" / "index.csv").read_bytes(), idx_csv)
        self.assertEqual((Path(self.jobs.dir) / j_timing_mix / "out" / "replay" / "b0_replay.json").read_bytes(), qc_json)
        self.assertFalse((Path(self.jobs.dir) / j_timing_mix / "out" / "replay" / "rejected_extra.raw").exists())

        # --- Case 2: Leftover moved to cold, then registered as a dataset job_output source (cold is ONLY copy) ---
        j_cold_src = "d20000000001"
        j_man_c2a = "d200000000fa"
        j_man_c2b = "d200000000fb"
        only_copy_bytes = b"ONLY-COPY-NOW-ON-COLD" * 100
        self._make_job(j_cold_src, {"extra/later_source.bin": only_copy_bytes}, label="冷端后来被登记为来源")
        c2_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_cold_src],
            "frames": [_cmp_frame(j_cold_src, 10)],
        }
        self._make_job(j_man_c2a, {"dataset-manifest.json": json.dumps(c2_manifest)})
        self._register_result(
            "ds-c2-v1", job_id=j_man_c2a,
            dataset={"name": "冷源测试", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_c2a,
                      "path": "dataset-manifest.json"}],
        )
        # Offload leftover to cold -> center file removed, cold holds the ONLY copy.
        code, off2 = self.cli("POST", f"/jobs/{j_cold_src}/offload-output", {"confirm_job_id": j_cold_src})
        self.assertEqual(code, 202, off2)
        done2 = _wait_for_job(self.jobs, off2["job"]["id"])
        self.assertEqual(done2.get("outcome"), "succeeded", done2)
        self.assertFalse((Path(self.jobs.dir) / j_cold_src / "out" / "extra" / "later_source.bin").exists())
        cold_only_file = self.cold_dir / "job-outputs" / j_cold_src / "out" / "extra" / "later_source.bin"
        self.assertEqual(cold_only_file.read_bytes(), only_copy_bytes)

        # Register a second valid dataset version referencing `extra/later_source.bin` as an explicit job_output source!
        self._make_job(j_man_c2b, {"dataset-manifest.json": json.dumps(c2_manifest)})
        self._register_result(
            "ds-c2-v2", job_id=j_man_c2b,
            dataset={"name": "冷源测试", "version": "2", "pairing": "real"},
            supersedes=["ds-c2-v1"],
            sources=[
                {"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_c2b, "path": "dataset-manifest.json"},
                {"kind": "job_output", "name": "extra-evidence", "job_id": j_cold_src, "path": "extra/later_source.bin"},
            ],
        )
        # Listing MUST exclude j_cold_src from offloaded_job, and cold discard MUST refuse with 409 job_referenced!
        code, off_lst2 = self.cli("GET", "/jobs/unreferenced-outputs?category=offloaded_job")
        self.assertEqual(code, 200, off_lst2)
        self.assertNotIn(j_cold_src, [x["job_id"] for x in off_lst2["cleanup_items"]])

        code, err_c2 = self.cli("POST", f"/jobs/{j_cold_src}/discard-output", {
            "confirm_job_id": j_cold_src, "scope": "cold", "target_id": "cold-share",
        })
        self.assertEqual(code, 409, err_c2)
        self.assertEqual(err_c2["code"], "job_referenced")
        self.assertEqual(cold_only_file.read_bytes(), only_copy_bytes)

        # --- Case 3: Research note registered AFTER offload returns 202 and BEFORE worker runs ---
        j_race_single = "d30000000001"
        j_race_batch = "d30000000002"
        j_man_c3 = "d300000000ff"
        race_ev_single = b"QUEUED-RACE-SINGLE-EVIDENCE" * 50
        race_ev_batch = b"QUEUED-RACE-BATCH-EVIDENCE" * 50
        self._make_job(j_race_single, {"replay/evidence_single.raw": race_ev_single}, label="排队竞态单条")
        self._make_job(j_race_batch, {"replay/evidence_batch.raw": race_ev_batch}, label="排队竞态批量")
        c3_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_race_single, j_race_batch],
            "frames": [_cmp_frame(j_race_single, 20), _cmp_frame(j_race_batch, 21)],
        }
        self._make_job(j_man_c3, {"dataset-manifest.json": json.dumps(c3_manifest)})
        self._register_result(
            "ds-c3-race", job_id=j_man_c3,
            dataset={"name": "排队竞态测试", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_c3,
                      "path": "dataset-manifest.json"}],
        )

        # Create research topic upfront.
        code, r3 = self.cli("POST", "/research-state/research/rsh-queued-race", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-qr-r1",
            "base_revision": None,
            "data": {"title": "排队期间新增研究引用", "objective": "验证 worker 复核"},
        })
        self.assertEqual(code, 201, r3)

        # Pause dispatcher launch so 202 returns while job_offload is queued and has NOT started yet!
        gate = threading.Event()
        orig_launch = self.jobs.dispatch._launch

        def gated_launch(row, *args, **kwargs):
            if (row.get("spec") or {}).get("bin") == "job_offload":
                gate.wait(10.0)
            return orig_launch(row, *args, **kwargs)

        with mock.patch.object(self.jobs.dispatch, "_launch", side_effect=gated_launch):
            code, acc_s = self.cli("POST", f"/jobs/{j_race_single}/offload-output", {"confirm_job_id": j_race_single})
            self.assertEqual(code, 202, acc_s)
            code, acc_b = self.cli("POST", "/jobs/cleanup/batch", {
                "action": "offload", "job_ids": [j_race_batch], "confirm_count": 1, "target_id": "cold-share",
            })
            self.assertEqual(code, 202, acc_b)

            # While both workers are queued (not yet started), register research notes citing both jobs!
            code, n3a = self.cli("POST", "/research-state/note/n-qr-single", {
                "schema": "phonefarm/research-write@1",
                "operation_id": "op-qr-n1",
                "base_revision": None,
                "data": {
                    "research_id": "rsh-queued-race",
                    "text": f"新增研究证据引用 {j_race_single}",
                    "evidence_refs": [{"kind": "job", "node_id": self.node_id, "job_id": j_race_single}],
                },
            })
            self.assertEqual(code, 201, n3a)
            code, n3b = self.cli("POST", "/research-state/note/n-qr-batch", {
                "schema": "phonefarm/research-write@1",
                "operation_id": "op-qr-n2",
                "base_revision": None,
                "data": {
                    "research_id": "rsh-queued-race",
                    "text": f"新增研究证据引用 {j_race_batch}",
                    "evidence_refs": [{"kind": "job", "node_id": self.node_id, "job_id": j_race_batch}],
                },
            })
            self.assertEqual(code, 201, n3b)
            gate.set()

            done_s = _wait_for_job(self.jobs, acc_s["job"]["id"])
            done_b = _wait_for_job(self.jobs, acc_b["job"]["id"])

        self.assertEqual(done_s.get("outcome"), "failed", done_s)
        self.assertEqual(done_b.get("outcome"), "failed", done_b)
        # Center evidence files MUST remain completely intact and NOT offloaded!
        self.assertEqual(
            (Path(self.jobs.dir) / j_race_single / "out" / "replay" / "evidence_single.raw").read_bytes(),
            race_ev_single,
        )
        self.assertEqual(
            (Path(self.jobs.dir) / j_race_batch / "out" / "replay" / "evidence_batch.raw").read_bytes(),
            race_ev_batch,
        )
        self.assertFalse((Path(self.jobs.dir) / j_race_single / "output_offloaded.json").exists())
        self.assertFalse((Path(self.jobs.dir) / j_race_batch / "output_offloaded.json").exists())

    def test_review_r2_spaced_paths_worker_missing_db_and_cold_inventory_race(self):
        """Regression tests for round-2 review findings:
        1) Structured `job:` paths containing spaces (`timing.source`, `qc.source`, `raw.path`,
           direct `tiers.*.path`, `previews.json`) are parsed in full without truncation, and
           malformed/unparseable structured refs fail closed.
        2) Production `job_offload` worker treats missing `_results/index.sqlite3` or `_research/state.sqlite3`
           as `references_unknown` (fail-closed) without creating empty 0-byte DB files.
        3) Concurrent HTTP `POST /results` during cold discard inventory (`_measure_dir_strict_at`)
           or center leftover inventory (`_measure_leftover_strict`) is picked up before deletion."""
        # --- Case 1: Spaced paths across timing.source, qc.source, previews.json, raw.path, tiers.*.path ---
        j_sp_unpurged = "e10000000001"
        j_sp_purged = "e10000000002"
        j_sp_direct = "e10000000003"
        j_sp_bad = "e10000000004"
        j_man_e1 = "e100000000f1"
        j_man_e1_dir = "e100000000f2"
        j_man_e1_sup = "e100000000f3"
        j_man_e1_bad = "e100000000f4"

        idx_sp = b"frame,present_ns\n1,1000\n"
        qc_sp = b'{"frame":2,"ok":true}'
        prev_sp = b"JPEG-SPACED-PREVIEW" * 20
        raw_sp = b"RAW-SPACED-BYTES" * 100

        self._make_job(j_sp_unpurged, {
            "take 1/burst/index.csv": idx_sp,
            "take 1/capture/f0001.raw": raw_sp,
            "take 1/replay/rejected.raw": b"X" * 16000,
        }, label="带空格路径-未清原始帧")
        self._make_job(j_sp_purged, {
            "take 1/burst/index.csv": idx_sp,
            "take 1/qc/b0 replay.json": qc_sp,
            "take 1/previews/frame 01.jpg": prev_sp,
            "take 1/replay/rejected.raw": b"Y" * 18000,
        }, label="带空格路径-已清原始帧")
        self._make_job(j_sp_direct, {
            "take 1/raw dir/f0003.raw": raw_sp,
            "take 1/replay/rejected.raw": b"Z" * 14000,
        }, label="带空格路径-直引被取代原始版")
        self._make_job(j_sp_bad, {
            "take 1/replay/rejected.raw": b"B" * 12000,
        }, label="非法路径引用")

        e1_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_sp_unpurged, j_sp_purged],
            "timing": {
                "source": [
                    f"job:{j_sp_unpurged}:take 1/burst/index.csv",
                    f"job:{j_sp_purged}:take 1/burst/index.csv",
                ],
            },
            "frames": [
                {
                    "frame": "f0001", "job": j_sp_unpurged,
                    "tiers": {"8x4": {"tonemapped": {
                        "path": f"archive:frames/{j_sp_unpurged[:8]}-1/8x4/tonemapped.png",
                        "bytes": 64,
                        "raw": {"path": f"job:{j_sp_unpurged}:take 1/capture/f0001.raw", "bytes": len(raw_sp)},
                    }}},
                },
                {
                    "frame": "f0002", "job": j_sp_purged,
                    "qc": {"keep": True, "source": f"job:{j_sp_purged}:take 1/qc/b0 replay.json"},
                    "tiers": {"8x4": {"tonemapped": {
                        "path": f"archive:frames/{j_sp_purged[:8]}-2/8x4/tonemapped.png",
                        "bytes": 64,
                        "raw": {"path": f"job:{j_sp_purged}:take 1/capture/f0002.raw", "bytes": len(raw_sp)},
                    }}},
                },
            ],
        }
        e1_previews = {
            "schema": "hgamey/previews@1",
            "files": [f"job:{j_sp_purged}:take 1/previews/frame 01.jpg"],
        }
        self._make_job(j_man_e1, {
            "dataset-manifest.json": json.dumps(e1_manifest),
            "previews.json": json.dumps(e1_previews),
        })
        self._register_result(
            "ds-r2-spaced", job_id=j_man_e1,
            dataset={"name": "空格路径保护", "version": "1", "pairing": "real"},
            sources=[
                {"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e1, "path": "dataset-manifest.json"},
                {"kind": "job_output", "name": "previews", "job_id": j_man_e1, "path": "previews.json"},
            ],
        )

        # Superseded direct-raw manifest referencing spaced tiers.*.path
        e1_dir_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_sp_direct],
            "frames": [{
                "frame": "f0003", "job": j_sp_direct,
                "tiers": {"8x4": {"tonemapped": {
                    "path": f"job:{j_sp_direct}:take 1/raw dir/f0003.raw",
                    "bytes": len(raw_sp),
                }}},
            }],
        }
        self._make_job(j_man_e1_dir, {"dataset-manifest.json": json.dumps(e1_dir_manifest)})
        self._register_result(
            "ds-r2-spaced-raw-v1", job_id=j_man_e1_dir,
            dataset={"name": "空格直引", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e1_dir,
                      "path": "dataset-manifest.json"}],
        )
        self._make_job(j_man_e1_sup, {"dataset-manifest.json": json.dumps({
            "schema": "hgamey/dataset-manifest@1", "jobs": [], "frames": [],
        })})
        self._register_result(
            "ds-r2-spaced-raw-v2", job_id=j_man_e1_sup,
            dataset={"name": "空格直引", "version": "2", "pairing": "real"},
            supersedes=["ds-r2-spaced-raw-v1"],
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e1_sup,
                      "path": "dataset-manifest.json"}],
        )

        # Unparseable traversal timing.source -> fail closed!
        e1_bad_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_sp_bad],
            "timing": {"source": f"job:{j_sp_bad}:../escape.csv"},
            "frames": [{
                "frame": "f0004", "job": j_sp_bad,
                "tiers": {"8x4": {"tonemapped": {
                    "path": f"archive:frames/{j_sp_bad[:8]}-4/8x4/tonemapped.png",
                    "bytes": 64,
                    "raw": {"path": f"job:{j_sp_bad}:capture/f0004.raw", "bytes": 128},
                }}},
            }],
        }
        self._make_job(j_man_e1_bad, {"dataset-manifest.json": json.dumps(e1_bad_manifest)})
        self._register_result(
            "ds-r2-bad-ref", job_id=j_man_e1_bad,
            dataset={"name": "非法结构化引用", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e1_bad,
                      "path": "dataset-manifest.json"}],
        )

        code, sp_list = self.cli("GET", "/jobs/unreferenced-outputs?category=purged_capture_leftover")
        self.assertEqual(code, 200, sp_list)
        sp_by_id = {x["job_id"]: x for x in sp_list["purged_leftover_items"]}
        self.assertEqual(set(sp_by_id), {j_sp_purged})
        self.assertEqual(sp_by_id[j_sp_purged]["reclaimable_bytes"], 18000)
        self.assertEqual(sp_by_id[j_sp_purged]["protected_files"], 3)

        # Unpurged spaced raw, superseded direct spaced raw, and malformed ref MUST all return 409 job_referenced!
        for j_blk in (j_sp_unpurged, j_sp_direct, j_sp_bad):
            code, err_blk = self.cli("POST", f"/jobs/{j_blk}/discard-output", {"confirm_job_id": j_blk})
            self.assertEqual(code, 409, (j_blk, err_blk))
            self.assertEqual(err_blk["code"], "job_referenced")
        self.assertEqual((Path(self.jobs.dir) / j_sp_unpurged / "out" / "take 1" / "burst" / "index.csv").read_bytes(), idx_sp)
        self.assertEqual((Path(self.jobs.dir) / j_sp_unpurged / "out" / "take 1" / "capture" / "f0001.raw").read_bytes(), raw_sp)
        self.assertEqual((Path(self.jobs.dir) / j_sp_direct / "out" / "take 1" / "raw dir" / "f0003.raw").read_bytes(), raw_sp)

        # Discarding j_sp_purged removes ONLY rejected.raw and keeps all 3 spaced protected files intact!
        code, ok_sp = self.cli("POST", f"/jobs/{j_sp_purged}/discard-output", {"confirm_job_id": j_sp_purged})
        self.assertEqual(code, 200, ok_sp)
        self.assertEqual(ok_sp["deleted_files"], 1)
        self.assertEqual(ok_sp["deleted_bytes"], 18000)
        self.assertEqual(ok_sp["protected_files"], 3)
        self.assertEqual((Path(self.jobs.dir) / j_sp_purged / "out" / "take 1" / "burst" / "index.csv").read_bytes(), idx_sp)
        self.assertEqual((Path(self.jobs.dir) / j_sp_purged / "out" / "take 1" / "qc" / "b0 replay.json").read_bytes(), qc_sp)
        self.assertEqual((Path(self.jobs.dir) / j_sp_purged / "out" / "take 1" / "previews" / "frame 01.jpg").read_bytes(), prev_sp)
        self.assertFalse((Path(self.jobs.dir) / j_sp_purged / "out" / "take 1" / "replay" / "rejected.raw").exists())

        # --- Case 2: Worker fails closed when _results/index.sqlite3 or _research/state.sqlite3 is missing ---
        j_wdb_res = "e20000000001"
        j_wdb_rsh = "e20000000002"
        keep_res = b"KEEP-WHEN-RESULTS-DB-MISSING" * 64
        keep_rsh = b"KEEP-WHEN-RESEARCH-DB-MISSING" * 64
        self._make_job(j_wdb_res, {"evidence/keep.bin": keep_res}, label="结果库缺失保护")
        self._make_job(j_wdb_rsh, {"evidence/keep_rsh.bin": keep_rsh}, label="研究库缺失保护")

        results_db = Path(self.jobs.data_root) / "_results" / "index.sqlite3"
        results_bak = Path(self.jobs.data_root) / "_results" / "index.sqlite3.bak"
        research_db = Path(self.jobs.data_root) / "_research" / "state.sqlite3"
        research_bak = Path(self.jobs.data_root) / "_research" / "state.sqlite3.bak"

        gate2 = threading.Event()
        orig_launch2 = self.jobs.dispatch._launch

        def gated_launch2(row, *args, **kwargs):
            if (row.get("spec") or {}).get("bin") == "job_offload":
                gate2.wait(10.0)
            return orig_launch2(row, *args, **kwargs)

        # 2a: Missing _results/index.sqlite3 after offload enqueued (and after a non-dataset result was registered!)
        with mock.patch.object(self.jobs.dispatch, "_launch", side_effect=gated_launch2):
            code, acc_w1 = self.cli("POST", f"/jobs/{j_wdb_res}/offload-output", {"confirm_job_id": j_wdb_res})
            self.assertEqual(code, 202, acc_w1)
            self._register_result(
                "res-r2-after-enqueue", job_id=j_wdb_res,
                sources=[{"kind": "job_output", "name": "ev", "job_id": j_wdb_res, "path": "evidence/keep.bin"}],
            )
            os.rename(results_db, results_bak)
            try:
                gate2.set()
                done_w1 = _wait_for_job(self.jobs, acc_w1["job"]["id"])
                self.assertEqual(done_w1.get("outcome"), "failed", done_w1)
                self.assertFalse(results_db.exists(), "read-only worker must NEVER create an empty index.sqlite3")
            finally:
                os.rename(results_bak, results_db)
        self.assertEqual((Path(self.jobs.dir) / j_wdb_res / "out" / "evidence" / "keep.bin").read_bytes(), keep_res)
        self.assertFalse((self.cold_dir / "job-outputs" / j_wdb_res).exists())
        self.assertFalse((Path(self.jobs.dir) / j_wdb_res / "output_offloaded.json").exists())

        # 2b: Missing _research/state.sqlite3 after offload enqueued
        gate2.clear()
        with mock.patch.object(self.jobs.dispatch, "_launch", side_effect=gated_launch2):
            code, acc_w2 = self.cli("POST", f"/jobs/{j_wdb_rsh}/offload-output", {"confirm_job_id": j_wdb_rsh})
            self.assertEqual(code, 202, acc_w2)
            os.rename(research_db, research_bak)
            try:
                gate2.set()
                done_w2 = _wait_for_job(self.jobs, acc_w2["job"]["id"])
                self.assertEqual(done_w2.get("outcome"), "failed", done_w2)
                self.assertFalse(research_db.exists(), "read-only worker must NEVER create an empty state.sqlite3")
            finally:
                os.rename(research_bak, research_db)
        self.assertEqual((Path(self.jobs.dir) / j_wdb_rsh / "out" / "evidence" / "keep_rsh.bin").read_bytes(), keep_rsh)
        self.assertFalse((self.cold_dir / "job-outputs" / j_wdb_rsh).exists())
        self.assertFalse((Path(self.jobs.dir) / j_wdb_rsh / "output_offloaded.json").exists())

        # --- Case 3a: Concurrent HTTP POST /results during cold discard inventory (_measure_dir_strict_at) ---
        j_cold_inv = "e30000000001"
        j_man_e3a = "e300000000fa"
        j_man_e3b = "e300000000fb"
        cold_unique_bytes = b"COLD-ONLY-UNIQUE-INVENTORY-RACE" * 128
        self._make_job(j_cold_inv, {"extra/only_cold.bin": cold_unique_bytes}, label="冷删盘点竞态")
        e3_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_cold_inv],
            "frames": [{
                "frame": "f0010", "job": j_cold_inv,
                "tiers": {"8x4": {"tonemapped": {
                    "path": f"archive:frames/{j_cold_inv[:8]}-10/8x4/tonemapped.png",
                    "bytes": 64,
                    "raw": {"path": f"job:{j_cold_inv}:capture/f0010.raw", "bytes": 128},
                }}},
            }],
        }
        self._make_job(j_man_e3a, {"dataset-manifest.json": json.dumps(e3_manifest)})
        self._register_result(
            "ds-r2-e3-v1", job_id=j_man_e3a,
            dataset={"name": "冷盘盘点竞态", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e3a,
                      "path": "dataset-manifest.json"}],
        )
        code, off3 = self.cli("POST", f"/jobs/{j_cold_inv}/offload-output", {"confirm_job_id": j_cold_inv})
        self.assertEqual(code, 202, off3)
        done3 = _wait_for_job(self.jobs, off3["job"]["id"])
        self.assertEqual(done3.get("outcome"), "succeeded", done3)
        cold_unique_path = self.cold_dir / "job-outputs" / j_cold_inv / "out" / "extra" / "only_cold.bin"
        self.assertEqual(cold_unique_path.read_bytes(), cold_unique_bytes)
        self.assertFalse((Path(self.jobs.dir) / j_cold_inv / "out" / "extra" / "only_cold.bin").exists())

        self._make_job(j_man_e3b, {"dataset-manifest.json": json.dumps(e3_manifest)})
        inv_entered = threading.Event()
        inv_resume = threading.Event()
        real_measure_at = job_discard._measure_dir_strict_at

        def paused_measure_at(root_fd, name):
            if name == j_cold_inv and not inv_entered.is_set():
                inv_entered.set()
                inv_resume.wait(10.0)
            return real_measure_at(root_fd, name)

        discard_out = {}

        def run_cold_discard():
            discard_out["res"] = self.cli("POST", f"/jobs/{j_cold_inv}/discard-output", {
                "confirm_job_id": j_cold_inv, "scope": "cold", "target_id": "cold-share",
            })

        with mock.patch.object(job_discard, "_measure_dir_strict_at", side_effect=paused_measure_at):
            t_disc = threading.Thread(target=run_cold_discard)
            t_disc.start()
            self.assertTrue(inv_entered.wait(10.0), "cold discard did not reach _measure_dir_strict_at")
            # Register a new dataset version via real HTTP POST /results citing the cold-only file!
            code, reg_res = self.cli("POST", "/results", {
                "schema": "phonefarm/result@1",
                "result_id": "ds-r2-e3-v2",
                "title": "冷盘盘点期间新增来源",
                "job_id": j_man_e3b,
                "outcome": "gain",
                "supersedes": ["ds-r2-e3-v1"],
                "dataset": {"name": "冷盘盘点竞态", "version": "2", "pairing": "real"},
                "sources": [
                    {"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e3b, "path": "dataset-manifest.json"},
                    {"kind": "job_output", "name": "cold-only-evidence", "job_id": j_cold_inv, "path": "extra/only_cold.bin"},
                ],
            })
            self.assertEqual(code, 201, reg_res)
            inv_resume.set()
            t_disc.join(10.0)

        self.assertFalse(t_disc.is_alive())
        disc_code, disc_body = discard_out["res"]
        self.assertEqual(disc_code, 409, disc_body)
        self.assertEqual(disc_body["code"], "job_referenced")
        self.assertEqual(cold_unique_path.read_bytes(), cold_unique_bytes, "unique cold copy must survive!")
        db_path = Path(self.jobs.data_root) / "_results" / "dataset_ops.sqlite3"
        with sqlite3.connect(db_path) as db:
            rows = db.execute("SELECT * FROM job_output_discards WHERE job_id=?", (j_cold_inv,)).fetchall()
        self.assertEqual(rows, [], "refused cold discard must not leave an audit row")

        # --- Case 3b: Concurrent HTTP POST /results during center leftover inventory (_measure_leftover_strict) ---
        j_ctr_inv = "e30000000002"
        j_man_e3c = "e300000000fc"
        j_man_e3d = "e300000000fd"
        ctr_prot_bytes = b"PROTECTED-MID-CENTER-INVENTORY" * 64
        self._make_job(j_ctr_inv, {
            "extra/become_protected.bin": ctr_prot_bytes,
            "replay/trash.raw": b"T" * 16000,
        }, label="中心盘点竞态")
        e3c_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_ctr_inv],
            "frames": [{
                "frame": "f0020", "job": j_ctr_inv,
                "tiers": {"8x4": {"tonemapped": {
                    "path": f"archive:frames/{j_ctr_inv[:8]}-20/8x4/tonemapped.png",
                    "bytes": 64,
                    "raw": {"path": f"job:{j_ctr_inv}:capture/f0020.raw", "bytes": 128},
                }}},
            }],
        }
        self._make_job(j_man_e3c, {"dataset-manifest.json": json.dumps(e3c_manifest)})
        self._make_job(j_man_e3d, {"dataset-manifest.json": json.dumps(e3c_manifest)})
        self._register_result(
            "ds-r2-e3c-v1", job_id=j_man_e3c,
            dataset={"name": "中心盘点竞态", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e3c,
                      "path": "dataset-manifest.json"}],
        )

        ctr_entered = threading.Event()
        ctr_resume = threading.Event()
        real_measure_left = job_discard._measure_leftover_strict

        def paused_measure_left(out_dir, protected_set):
            if j_ctr_inv in str(out_dir) and not ctr_entered.is_set():
                ctr_entered.set()
                ctr_resume.wait(10.0)
            return real_measure_left(out_dir, protected_set)

        ctr_out = {}

        def run_ctr_discard():
            ctr_out["res"] = self.cli("POST", f"/jobs/{j_ctr_inv}/discard-output", {"confirm_job_id": j_ctr_inv})

        with mock.patch.object(job_discard, "_measure_leftover_strict", side_effect=paused_measure_left):
            t_ctr = threading.Thread(target=run_ctr_discard)
            t_ctr.start()
            self.assertTrue(ctr_entered.wait(10.0))
            code, reg_ctr = self.cli("POST", "/results", {
                "schema": "phonefarm/result@1",
                "result_id": "ds-r2-e3c-v2",
                "title": "中心盘点期间新增来源保护",
                "job_id": j_man_e3d,
                "outcome": "gain",
                "supersedes": ["ds-r2-e3c-v1"],
                "dataset": {"name": "中心盘点竞态", "version": "2", "pairing": "real"},
                "sources": [
                    {"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_e3d, "path": "dataset-manifest.json"},
                    {"kind": "job_output", "name": "new-prot", "job_id": j_ctr_inv, "path": "extra/become_protected.bin"},
                ],
            })
            self.assertEqual(code, 201, reg_ctr)
            ctr_resume.set()
            t_ctr.join(10.0)

        self.assertFalse(t_ctr.is_alive())
        ctr_code, ctr_body = ctr_out["res"]
        self.assertEqual(ctr_code, 200, ctr_body)
        self.assertEqual(ctr_body["deleted_files"], 1)
        self.assertEqual(ctr_body["deleted_bytes"], 16000)
        self.assertEqual(ctr_body["protected_files"], 1)
        self.assertEqual((Path(self.jobs.dir) / j_ctr_inv / "out" / "extra" / "become_protected.bin").read_bytes(), ctr_prot_bytes)
        self.assertFalse((Path(self.jobs.dir) / j_ctr_inv / "out" / "replay" / "trash.raw").exists())

    def test_review_r3_requirement_post_recheck_and_worker_cross_process_ref_lock(self):
        """Regression tests for round-3 review findings:
        1) `POST /requirements` shares `RefCommitLock` with cold discard:
           (a) registering a requirement during cold inventory blocks cold discard (`409 job_referenced`);
           (b) once cold discard passes its locked re-check and pauses immediately before `_rmtree_at`,
               concurrent `POST /requirements` MUST block until deletion completes (never returning 200
               while the cold file is still readable and about to be deleted).
        2) Cross-process `RefCommitLock` (`fcntl.flock`) coordinates the real `job_offload` worker
           subprocess with `POST /research-state/note/...`:
           (a) pausing the separate worker subprocess after its final re-check while writing
               `offload-meta.json` blocks concurrent `POST /research-state/note/...` until center unlink
               completes, after which the note sees the file absent (`404 research_reference_not_found`);
           (b) committing the note during copy (before Step 3.5 lock) causes the worker subprocess to
               reject offload and preserve the center file intact."""
        def _cmp_frame(jid, idx):
            return {
                "frame": f"f{idx:04d}", "job": jid,
                "tiers": {"8x4": {"tonemapped": {
                    "path": f"archive:frames/{jid[:8]}-{idx}/8x4/tonemapped.png",
                    "bytes": 64,
                    "raw": {"path": f"job:{jid}:capture/f{idx:04d}.raw", "bytes": 128},
                }}},
            }

        # --- Case 1a: POST /requirements during cold inventory blocks cold discard ---
        j_req_inv = "f10000000001"
        j_req_lock = "f10000000002"
        j_man_f1 = "f100000000ff"
        req_inv_bytes = b"REQ-INVENTORY-COLD-ONLY" * 64
        req_lock_bytes = b"REQ-LOCK-COLD-ONLY" * 64
        self._make_job(j_req_inv, {"extra/req_only_cold.bin": req_inv_bytes}, label="要求盘点期冷删竞态")
        self._make_job(j_req_lock, {"extra/req_lock_cold.bin": req_lock_bytes}, label="要求复核后冷删竞态")
        f1_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_req_inv, j_req_lock],
            "frames": [_cmp_frame(j_req_inv, 1), _cmp_frame(j_req_lock, 2)],
        }
        self._make_job(j_man_f1, {"dataset-manifest.json": json.dumps(f1_manifest)})
        self._register_result(
            "ds-r3-req", job_id=j_man_f1,
            dataset={"name": "要求竞态", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_f1,
                      "path": "dataset-manifest.json"}],
        )
        for jid in (j_req_inv, j_req_lock):
            code, off = self.cli("POST", f"/jobs/{jid}/offload-output", {"confirm_job_id": jid})
            self.assertEqual(code, 202, off)
            self.assertEqual(_wait_for_job(self.jobs, off["job"]["id"]).get("outcome"), "succeeded")

        cold_inv_file = self.cold_dir / "job-outputs" / j_req_inv / "out" / "extra" / "req_only_cold.bin"
        cold_lock_file = self.cold_dir / "job-outputs" / j_req_lock / "out" / "extra" / "req_lock_cold.bin"
        self.assertEqual(cold_inv_file.read_bytes(), req_inv_bytes)
        self.assertEqual(cold_lock_file.read_bytes(), req_lock_bytes)

        inv_entered = threading.Event()
        inv_resume = threading.Event()
        real_measure_at = job_discard._measure_dir_strict_at

        def paused_measure_at(root_fd, name):
            if name == j_req_inv and not inv_entered.is_set():
                inv_entered.set()
                inv_resume.wait(10.0)
            return real_measure_at(root_fd, name)

        disc1_out = {}

        def run_disc1():
            disc1_out["res"] = self.cli("POST", f"/jobs/{j_req_inv}/discard-output", {
                "confirm_job_id": j_req_inv, "scope": "cold", "target_id": "cold-share",
            })

        with mock.patch.object(job_discard, "_measure_dir_strict_at", side_effect=paused_measure_at):
            t1 = threading.Thread(target=run_disc1)
            t1.start()
            self.assertTrue(inv_entered.wait(10.0))
            code, r_ok = self.cli("POST", "/requirements", {
                "id": "req-r3-inv",
                "group": "测试要求",
                "title": "冷盘盘点期登记要求",
                "status": "met",
                "fact": f"证据来自 {j_req_inv}",
                "evidence": [{"kind": "job", "id": j_req_inv, "label": "冷端唯一文件"}],
            })
            self.assertEqual(code, 200, r_ok)
            inv_resume.set()
            t1.join(10.0)

        self.assertFalse(t1.is_alive())
        self.assertEqual(disc1_out["res"][0], 409, disc1_out["res"])
        self.assertEqual(disc1_out["res"][1]["code"], "job_referenced")
        self.assertEqual(cold_inv_file.read_bytes(), req_inv_bytes, "unique cold copy must survive requirement registration")

        # --- Case 1b: Cold discard passed locked re-check, paused immediately before `_rmtree_at` ---
        pre_rmtree = threading.Event()
        allow_rmtree = threading.Event()
        rmtree_done_ts = {}
        real_rmtree_at = job_discard._rmtree_at

        def paused_rmtree_at(name, *, dir_fd):
            if name == j_req_lock and not pre_rmtree.is_set():
                pre_rmtree.set()
                allow_rmtree.wait(10.0)
            try:
                return real_rmtree_at(name, dir_fd=dir_fd)
            finally:
                if name == j_req_lock:
                    rmtree_done_ts["t"] = time.monotonic()

        disc2_out = {}
        req2_out = {}
        req2_done = threading.Event()

        def run_disc2():
            disc2_out["res"] = self.cli("POST", f"/jobs/{j_req_lock}/discard-output", {
                "confirm_job_id": j_req_lock, "scope": "cold", "target_id": "cold-share",
            })

        def run_req2():
            req2_out["res"] = self.cli("POST", "/requirements", {
                "id": "req-r3-post-recheck",
                "group": "测试要求",
                "title": "冷删复核后登记要求",
                "status": "met",
                "fact": f"证据来自 {j_req_lock}",
                "evidence": [{"kind": "job", "id": j_req_lock, "label": "冷端文件"}],
            })
            req2_out["t"] = time.monotonic()
            req2_out["cold_exists_after"] = cold_lock_file.exists()
            req2_done.set()

        with mock.patch.object(job_discard, "_rmtree_at", side_effect=paused_rmtree_at):
            t_disc2 = threading.Thread(target=run_disc2)
            t_disc2.start()
            self.assertTrue(pre_rmtree.wait(10.0), "cold discard did not reach _rmtree_at")
            # Cold file is still readable right now, and cold discard holds RefCommitLock.
            self.assertTrue(cold_lock_file.is_file())
            t_req2 = threading.Thread(target=run_req2)
            t_req2.start()
            # POST /requirements MUST block on RefCommitLock and NEVER return 200 before _rmtree_at runs!
            self.assertFalse(req2_done.wait(0.4), f"POST /requirements bypassed RefCommitLock: {req2_out}")
            self.assertTrue(t_req2.is_alive())
            allow_rmtree.set()
            t_disc2.join(10.0)
            t_req2.join(10.0)

        self.assertFalse(t_disc2.is_alive())
        self.assertFalse(t_req2.is_alive())
        self.assertEqual(disc2_out["res"][0], 200, disc2_out["res"])
        self.assertEqual(req2_out["res"][0], 200, req2_out["res"])
        self.assertFalse(req2_out["cold_exists_after"], "POST /requirements must only complete after _rmtree_at finished")
        self.assertGreaterEqual(req2_out["t"], rmtree_done_ts["t"])

        # --- Case 2: Cross-process RefCommitLock between real job_offload worker subprocess & POST /research-state ---
        j_xp_after = "f20000000001"
        j_xp_before = "f20000000002"
        j_man_f2 = "f200000000ff"
        xp_after_bytes = b"XP-WORKER-LOCK-AFTER-RECHECK" * 64
        xp_before_bytes = b"XP-WORKER-NOTE-BEFORE-LOCK" * 64
        self._make_job(j_xp_after, {"evidence/xp_center.bin": xp_after_bytes}, label="跨进程worker锁-写meta暂停")
        self._make_job(j_xp_before, {"evidence/xp_center_2.bin": xp_before_bytes}, label="跨进程worker锁-拷贝期新增")
        f2_manifest = {
            "schema": "hgamey/dataset-manifest@1",
            "jobs": [j_xp_after, j_xp_before],
            "frames": [_cmp_frame(j_xp_after, 10), _cmp_frame(j_xp_before, 11)],
        }
        self._make_job(j_man_f2, {"dataset-manifest.json": json.dumps(f2_manifest)})
        self._register_result(
            "ds-r3-xp", job_id=j_man_f2,
            dataset={"name": "跨进程锁测试", "version": "1", "pairing": "real"},
            sources=[{"kind": "job_output", "name": "dataset-manifest", "job_id": j_man_f2,
                      "path": "dataset-manifest.json"}],
        )
        code, r_xp = self.cli("POST", "/research-state/research/rsh-r3-xp", {
            "schema": "phonefarm/research-write@1",
            "operation_id": "op-r3-xp-r1",
            "base_revision": None,
            "data": {"title": "跨进程迁移锁验证", "objective": "验证 worker 与研究写入互斥"},
        })
        self.assertEqual(code, 201, r_xp)

        node_dir = str(Path(job_discard.__file__).resolve().parent)

        # 2a: Separate OS worker subprocess pauses AFTER final re-check while writing `offload-meta.json`.
        #     Concurrent HTTP POST /research-state/note/... citing center file MUST block on flock,
        #     and after worker finishes unlinking center file, note MUST get 404 (NEVER 201 + vanished file!).
        plan_2a = self.jobs.job_discard._write_offload_plan({
            "schema": job_discard.OFFLOAD_SCHEMA,
            "mode": "offload-batch", "target_id": "cold-share", "target_name": "冷存储",
            "actor": "admin", "note": "xp-2a",
            "jobs": [{
                "job_id": j_xp_after, "mode": "leftover", "protected_paths": [],
                "apparent_bytes": len(xp_after_bytes), "reclaimable_bytes": len(xp_after_bytes), "files": 1,
            }],
        })
        ready_2a = self.tmp / "xp_2a.ready"
        go_2a = self.tmp / "xp_2a.go"
        script_2a = (
            "import pathlib, sys, time\n"
            f"sys.path.insert(0, {node_dir!r})\n"
            "import job_discard\n"
            "orig_write = job_discard._write_json_atomic\n"
            f"ready = pathlib.Path({str(ready_2a)!r})\n"
            f"go = pathlib.Path({str(go_2a)!r})\n"
            "def hook_write(path, obj):\n"
            "    if str(path).endswith('offload-meta.json'):\n"
            "        ready.write_text('1')\n"
            "        deadline = time.monotonic() + 15.0\n"
            "        while not go.exists() and time.monotonic() < deadline:\n"
            "            time.sleep(0.02)\n"
            "    return orig_write(path, obj)\n"
            "job_discard._write_json_atomic = hook_write\n"
            "job_discard.run_offload_worker(\n"
            f"    'offload-batch', 'cold-share', {plan_2a!r}, {str(self.tmp / 'xp2a_out')!r},\n"
            f"    {self.jobs.data_root!r}, {self.jobs.dir!r}, {str(self.storage_config)!r}, 'ff3300000001',\n"
            ")\n"
        )
        proc_2a = subprocess.Popen(
            [sys.executable, "-c", script_2a],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready_2a.exists() and time.monotonic() < deadline:
                if proc_2a.poll() is not None:
                    self.fail(f"worker exited early ({proc_2a.returncode}): {proc_2a.communicate()}")
                time.sleep(0.02)
            self.assertTrue(ready_2a.exists(), "worker subprocess did not reach offload-meta.json")
            center_2a = Path(self.jobs.dir) / j_xp_after / "out" / "evidence" / "xp_center.bin"
            self.assertTrue(center_2a.is_file(), "center file still exists while paused before unlink")

            note_2a_out = {}
            note_2a_done = threading.Event()

            def post_note_2a():
                note_2a_out["res"] = self.cli("POST", "/research-state/note/n-r3-xp-after", {
                    "schema": "phonefarm/research-write@1",
                    "operation_id": "op-r3-xp-n2a",
                    "base_revision": None,
                    "data": {
                        "research_id": "rsh-r3-xp",
                        "text": f"尝试引用即将被移走的中心文件 {j_xp_after}",
                        "evidence_refs": [{
                            "kind": "job", "node_id": self.node_id,
                            "job_id": j_xp_after, "path": "evidence/xp_center.bin",
                        }],
                    },
                })
                note_2a_done.set()

            t_n2a = threading.Thread(target=post_note_2a)
            t_n2a.start()
            # Server MUST block on cross-process flock while worker holds RefCommitLock!
            self.assertFalse(note_2a_done.wait(0.4), f"research write bypassed cross-process flock: {note_2a_out}")
            self.assertTrue(t_n2a.is_alive())
            go_2a.write_text("1")
            out_2a, err_2a = proc_2a.communicate(timeout=15)
            t_n2a.join(10.0)
        finally:
            if proc_2a.poll() is None:
                proc_2a.kill()
                proc_2a.wait(5)

        self.assertEqual(proc_2a.returncode, 0, (out_2a, err_2a))
        self.assertFalse(t_n2a.is_alive())
        self.assertEqual(note_2a_out["res"][0], 404, note_2a_out["res"])
        self.assertEqual(note_2a_out["res"][1]["code"], "research_reference_not_found")
        self.assertFalse(center_2a.exists())
        self.assertEqual(
            (self.cold_dir / "job-outputs" / j_xp_after / "out" / "evidence" / "xp_center.bin").read_bytes(),
            xp_after_bytes,
        )

        # 2b: Reverse ordering — separate worker subprocess pauses during copy (BEFORE RefCommitLock).
        #     POST /research-state/note/... commits 201 immediately -> worker resumes -> acquires flock ->
        #     Step 3.5 sees the new research note, aborts offload, cleans cold copy, preserves center file!
        plan_2b = self.jobs.job_discard._write_offload_plan({
            "schema": job_discard.OFFLOAD_SCHEMA,
            "mode": "offload-batch", "target_id": "cold-share", "target_name": "冷存储",
            "actor": "admin", "note": "xp-2b",
            "jobs": [{
                "job_id": j_xp_before, "mode": "leftover", "protected_paths": [],
                "apparent_bytes": len(xp_before_bytes), "reclaimable_bytes": len(xp_before_bytes), "files": 1,
            }],
        })
        ready_2b = self.tmp / "xp_2b.ready"
        go_2b = self.tmp / "xp_2b.go"
        script_2b = (
            "import pathlib, sys, time\n"
            f"sys.path.insert(0, {node_dir!r})\n"
            "import job_discard\n"
            "orig_copy = job_discard._copy_file_atomic\n"
            f"ready = pathlib.Path({str(ready_2b)!r})\n"
            f"go = pathlib.Path({str(go_2b)!r})\n"
            "def hook_copy(*a, **kw):\n"
            "    res = orig_copy(*a, **kw)\n"
            "    ready.write_text('1')\n"
            "    deadline = time.monotonic() + 15.0\n"
            "    while not go.exists() and time.monotonic() < deadline:\n"
            "        time.sleep(0.02)\n"
            "    return res\n"
            "job_discard._copy_file_atomic = hook_copy\n"
            "try:\n"
            "    job_discard.run_offload_worker(\n"
            f"        'offload-batch', 'cold-share', {plan_2b!r}, {str(self.tmp / 'xp2b_out')!r},\n"
            f"        {self.jobs.data_root!r}, {self.jobs.dir!r}, {str(self.storage_config)!r}, 'ff3300000002',\n"
            "    )\n"
            "except job_discard.DiscardError as exc:\n"
            "    print(exc.code, file=sys.stderr)\n"
            "    raise SystemExit(2)\n"
        )
        proc_2b = subprocess.Popen(
            [sys.executable, "-c", script_2b],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready_2b.exists() and time.monotonic() < deadline:
                if proc_2b.poll() is not None:
                    self.fail(f"worker exited early ({proc_2b.returncode}): {proc_2b.communicate()}")
                time.sleep(0.02)
            self.assertTrue(ready_2b.exists(), "worker subprocess did not reach copy hook")
            code, note_2b = self.cli("POST", "/research-state/note/n-r3-xp-before", {
                "schema": "phonefarm/research-write@1",
                "operation_id": "op-r3-xp-n2b",
                "base_revision": None,
                "data": {
                    "research_id": "rsh-r3-xp",
                    "text": f"拷贝期间新增研究证据引用 {j_xp_before}",
                    "evidence_refs": [{
                        "kind": "job", "node_id": self.node_id,
                        "job_id": j_xp_before, "path": "evidence/xp_center_2.bin",
                    }],
                },
            })
            self.assertEqual(code, 201, note_2b)
            go_2b.write_text("1")
            out_2b, err_2b = proc_2b.communicate(timeout=15)
        finally:
            if proc_2b.poll() is None:
                proc_2b.kill()
                proc_2b.wait(5)

        self.assertEqual(proc_2b.returncode, 2, (out_2b, err_2b))
        self.assertIn("job_referenced", err_2b)
        self.assertEqual(
            (Path(self.jobs.dir) / j_xp_before / "out" / "evidence" / "xp_center_2.bin").read_bytes(),
            xp_before_bytes,
        )
        self.assertFalse((self.cold_dir / "job-outputs" / j_xp_before).exists())
        self.assertFalse((Path(self.jobs.dir) / j_xp_before / "output_offloaded.json").exists())

    def test_stale_active_lease_receipt_after_crash_allows_discard_when_host_leases_clear(self):
        """A crashed/rebooted job leaves an `"active"` receipt in `out/lease-receipts/`; once
        finished/reset and absent from an authoritative live host lease snapshot, it must be
        eligible for listing and discard, while unknown snapshots, live matches, and `"retained"`
        receipts stay fail-closed."""
        jid = "fa11deadbeef"
        lease_id = "lease-999999-1797852740734740450"
        self._make_job(
            jid,
            {
                "partial_capture.raw": b"P" * 16384,
                f"lease-receipts/{lease_id}.json": json.dumps({
                    "schema": "phonefarm/job-lease@1",
                    "job_id": jid,
                    "lease_id": lease_id,
                    "serial": "FAKE0099",
                    "label": f"job-{jid}-capture@FAKE0099",
                    "state": "active",
                    "updated_at": 1700000100.0,
                    "recovery": {"status": "not_reported"},
                }),
            },
            state="finished",
            outcome="interrupted",
            queue_state="done",
            label="crashed-active-receipt",
        )

        # 1. Fail-closed when host lease snapshot is unknown / unavailable:
        self.lease_snapshot = {"status": "unknown", "entries": [], "error": "lease status unavailable"}
        code, body = self.cli("POST", f"/jobs/{jid}/discard-output", {"confirm_job_id": jid})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "job_holds_lease", body)

        # 2. Fail-closed when host lease snapshot still lists matching lease_id or job-<jid> owner:
        self.lease_snapshot = {
            "status": "held",
            "entries": [{"lease_id": lease_id, "owner": f"job-{jid}-capture@FAKE0099", "serial": "FAKE0099"}],
            "error": None,
        }
        code, body = self.cli("POST", f"/jobs/{jid}/discard-output", {"confirm_job_id": jid})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "job_holds_lease", body)

        # 3. Allowed when host lease snapshot is authoritative (clear or only another job holds a lease):
        self.lease_snapshot = {
            "status": "held",
            "entries": [{"lease_id": "lease-other", "job_id": "1234567890ab", "serial": "FAKE0002"}],
            "error": None,
        }
        code_ls, ls_body = self.cli("GET", "/jobs/unreferenced-outputs?min_bytes=0")
        self.assertEqual(code_ls, 200, ls_body)
        listed_ids = {item["job_id"] for item in ls_body["items"]}
        self.assertIn(jid, listed_ids, ls_body)

        code_ok, ok_body = self.cli("POST", f"/jobs/{jid}/discard-output", {
            "confirm_job_id": jid,
            "note": "release crashed output after reboot",
        })
        self.assertEqual(code_ok, 200, ok_body)
        self.assertFalse((Path(self.jobs.dir) / jid / "out" / "partial_capture.raw").exists())

        # 4. Explicit `"retained"` receipt MUST remain blocked even when host leases are clear:
        jid_ret = "fb22deadbeef"
        self._make_job(
            jid_ret,
            {
                "partial.raw": b"R" * 4096,
                "lease-receipts/lease-retained-1.json": json.dumps({
                    "schema": "phonefarm/job-lease@1",
                    "job_id": jid_ret,
                    "lease_id": "lease-retained-1",
                    "serial": "FAKE0099",
                    "label": f"job-{jid_ret}",
                    "state": "retained",
                    "updated_at": 1700000100.0,
                    "recovery": {"status": "required", "reason": "needs recovery"},
                }),
            },
            state="finished",
            outcome="failed",
            queue_state="done",
        )
        self.lease_snapshot = {"status": "clear", "entries": [], "error": None}
        code_ret, body_ret = self.cli("POST", f"/jobs/{jid_ret}/discard-output", {"confirm_job_id": jid_ret})
        self.assertEqual(code_ret, 409, body_ret)
        self.assertEqual(body_ret["code"], "job_holds_lease", body_ret)

        # 5. Remote-node jobs with an `"active"` receipt MUST stay fail-closed even when the
        #    center's own local lease table is clear (both via meta execution_node_id and center.remote):
        jid_rem_meta = "fc33deadbeef"
        jdir_rem_meta = self._make_job(
            jid_rem_meta,
            {
                "remote_capture.raw": b"M" * 4096,
                "lease-receipts/lease-remote-1.json": json.dumps({
                    "schema": "phonefarm/job-lease@1",
                    "job_id": jid_rem_meta,
                    "lease_id": "lease-remote-1",
                    "serial": "REMOTE01",
                    "label": f"job-{jid_rem_meta}",
                    "state": "active",
                    "updated_at": 1700000100.0,
                    "recovery": {"status": "not_reported"},
                }),
            },
            state="finished",
            outcome="interrupted",
            queue_state="done",
        )
        meta_rem = json.loads((jdir_rem_meta / "meta.json").read_text(encoding="utf-8"))
        meta_rem["execution_node_id"] = "11111111111111111111111111111111"
        (jdir_rem_meta / "meta.json").write_text(json.dumps(meta_rem), encoding="utf-8")

        jid_rem_route = "fd44deadbeef"
        self._make_job(
            jid_rem_route,
            {
                "remote_capture2.raw": b"N" * 4096,
                "lease-receipts/lease-remote-2.json": json.dumps({
                    "schema": "phonefarm/job-lease@1",
                    "job_id": jid_rem_route,
                    "lease_id": "lease-remote-2",
                    "serial": "REMOTE02",
                    "label": f"job-{jid_rem_route}",
                    "state": "active",
                    "updated_at": 1700000100.0,
                    "recovery": {"status": "not_reported"},
                }),
            },
            state="finished",
            outcome="interrupted",
            queue_state="done",
        )
        orig_remote = self.jobs.center.remote
        orig_status = self.jobs.status
        self.jobs.center.remote = lambda j: (
            {"job_id": j, "execution_node_id": "22222222222222222222222222222222"}
            if j == jid_rem_route else orig_remote(j)
        )
        self.jobs.status = lambda j: (
            {"id": j, "state": "finished", "execution": {"worker_alive": False},
             "execution_node_id": "22222222222222222222222222222222"}
            if j == jid_rem_route else orig_status(j)
        )
        try:
            self.lease_snapshot = {"status": "clear", "entries": [], "error": None}
            code_ls2, ls_body2 = self.cli("GET", "/jobs/unreferenced-outputs?min_bytes=0")
            self.assertEqual(code_ls2, 200, ls_body2)
            listed_ids2 = {item["job_id"] for item in ls_body2["items"]}
            self.assertNotIn(jid_rem_meta, listed_ids2, ls_body2)
            self.assertNotIn(jid_rem_route, listed_ids2, ls_body2)

            for rjid in (jid_rem_meta, jid_rem_route):
                code_r, body_r = self.cli("POST", f"/jobs/{rjid}/discard-output", {"confirm_job_id": rjid})
                self.assertEqual(code_r, 409, f"{rjid}: {body_r}")
                self.assertEqual(body_r["code"], "job_holds_lease", f"{rjid}: {body_r}")
                self.assertTrue((Path(self.jobs.dir) / rjid / "out").is_dir())
        finally:
            self.jobs.center.remote = orig_remote
            self.jobs.status = orig_status


if __name__ == "__main__":
    unittest.main()
