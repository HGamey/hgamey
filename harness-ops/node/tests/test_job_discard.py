"""Tests for discarding unreferenced finished job outputs: reference guards (including superseded
results and previews.json part jobs), running/lease guards, admin auth & confirmation, audit
records, unreferenced output listing, and /dash/datasets + /dash/jobs UI."""
import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import test_core_flow_web_cli as core   # puts harness-ops/node on sys.path
import dash
import job_discard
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

    def _register_result(self, rid, *, job_id=None, sources=(), supersedes=None, dataset=None):
        payload = {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": rid,
            "job_id": job_id,
            "labels": {"game_id": "com.example.game"},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["synthetic"],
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

        # 4. Discard j_large via /dash/datasets UI (with note & inline confirmation),
        #    verify files deleted, meta.json & log kept, SQLite + marker written, and /dash/jobs renders cleanly!
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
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
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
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
                "INSERT INTO gray_layer_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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


if __name__ == "__main__":
    unittest.main()
