"""Tests for W6-DASH-SLIM PR-2: 4-Tab minimal nav, 3s overview KPIs (#258 live truth + active/retired fleet),
datasets #258 badges + filters + raw/superseded folding, refreshed Tuesday /dash/meeting/ handbook + ?thumb=1,
and production perf fixes (job_targets null-observation bypass & live space overlay)."""
import io
import json
import time
import unittest
from pathlib import Path
from unittest import mock

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

import dash  # noqa: E402
import dataset_storage  # noqa: E402
import node_read  # noqa: E402
import redteam_signoff  # noqa: E402


class DashSlimPR2Tests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    _browser_page = core.CoreFlowTests._browser_page
    request = core.CoreFlowTests.request
    web = core.CoreFlowTests.web
    cli = core.CoreFlowTests.cli
    write = core.CoreFlowTests.write

    def _reg_ds(self, jid, rid, *, game_id="com.miHoYo.Yuanshen", frames=30, supersedes=None):
        body = {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": rid,
            "job_id": jid,
            "labels": {"game_id": game_id, "device": "REDMAGIC"},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["fixture"],
            "sources": [
                {"name": "preview.png", "kind": "job_output", "job_id": jid, "path": "preview.png"},
                {"name": "dataset-manifest", "kind": "job_output", "job_id": jid, "path": "dataset-manifest.json"},
            ],
            "dataset": {"name": rid, "version": "compact" if "-compact" in rid else "raw", "pairing": "real", "frames": frames},
        }
        if supersedes:
            body["supersedes"] = supersedes
        code, res = self.cli("POST", "/results", body)
        self.assertEqual(code, 201, res)

    def test_four_tabs_overview_kpis_and_datasets_redteam_badges_and_filters(self):
        jid = "cdcdcdcdcdcd"
        out = Path(self.jobs.path(jid, "out"))
        out.mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})
        (out / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (out / "dataset-manifest.json").write_text(json.dumps({"frames": []}), encoding="utf-8")

        # Register 5 compact sets + 1 raw set (triggers default raw folding) + 1 superseded
        for rid in (
            "gi-set1-compact", "gi-set2-compact", "gi-set3-compact",
            "yh-set1-compact", "roco-set1-compact",
        ):
            gid = "com.miHoYo.Yuanshen" if rid.startswith("gi-") else ("com.hotta.yh" if rid.startswith("yh-") else "com.roco")
            self._reg_ds(jid, rid, game_id=gid, frames=50)
        self._reg_ds(jid, "gi-raw-capture-1", game_id="com.miHoYo.Yuanshen", frames=20)
        self._reg_ds(jid, "gi-old-compact", game_id="com.miHoYo.Yuanshen", frames=10)
        self._reg_ds(jid, "gi-new-compact", game_id="com.miHoYo.Yuanshen", frames=60, supersedes="gi-old-compact")

        # Sign gi-set1-compact + gi-new-compact PASS; veto gi-set2-compact
        for rid in ("gi-set1-compact", "gi-new-compact"):
            self.jobs.redteam_signoff.signoff(
                rid,
                {
                    "verdict": "PASS",
                    "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, rid),
                    "audit_git_commit": "2fa5cb4",
                    "gate_verdicts": {"G-RT1": "PASS", "G-RT9": "PASS"},
                    "note": "verified",
                },
                signer_actor="redteam-1",
            )
        self.jobs.redteam_signoff.signoff(
            "gi-set2-compact",
            {
                "verdict": "VETO",
                "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, "gi-set2-compact"),
                "audit_git_commit": "2fa5cb4",
                "gate_verdicts": {"G-RT9": "FAIL"},
                "note": "wall clip",
            },
            signer_actor="redteam-1",
        )
        self.board.goals = mock.Mock(list=lambda: [], harness_support=lambda: {"ok": False, "error": None})
        self.board.shot_dir = str(self.tmp / "screens")
        self.board.jobs_dir = str(self.jobs.dir)
        self.board.monitor.history = lambda: []
        if getattr(self.board, "_summary_cache", None) is not None:
            self.board._summary_cache.clear()

        # Verify /results?datasets=1 enriches audit_status without N+1
        code, rlist = self.cli("GET", "/results?datasets=1")
        self.assertEqual(code, 200)
        by_id = {it["result_id"]: it for it in rlist["items"]}
        self.assertEqual(by_id["gi-set1-compact"]["audit_status"], "approved")
        self.assertEqual(by_id["gi-set2-compact"]["audit_status"], "vetoed")
        self.assertEqual(by_id["gi-set3-compact"]["audit_status"], "pending_redteam")

        base = "http://%s:%d" % self.address
        errors = []
        with self._browser_page() as page:
            page.on("pageerror", lambda err: errors.append(str(err)))

            # 1) /dash 4-Tab nav + 3-second KPI cards reflect live #258 counts
            page.goto(base + "/dash")
            page.wait_for_selector("#kpi-redteam-val .ov-ok")
            self.assertEqual(
                page.eval_on_selector_all(".shell-tabs .shell-tab", "e => e.map(a => a.textContent)"),
                ["总览", "手机", "数据", "任务"],
            )
            self.assertIn("2 套已三签", page.text_content("#kpi-redteam-val"))
            self.assertIn("VETO 1", page.text_content("#kpi-redteam-sub"))
            self.assertNotIn("/dash/tour", page.content())

            # 2) /dash/datasets shows #258 badges, folds raw by default, and filters by status
            page.goto(base + "/dash/datasets")
            page.wait_for_selector('tr.ds-version[data-result="gi-set1-compact"] .ds-rt-badge')
            self.assertIn("已三签可交付", page.text_content('tr.ds-version[data-result="gi-set1-compact"] .ds-rt-badge'))
            self.assertIn("已拦截 VETO", page.text_content('tr.ds-version[data-result="gi-set2-compact"] .ds-rt-badge'))
            self.assertIn("待红队签审", page.text_content('tr.ds-version[data-result="gi-set3-compact"] .ds-rt-badge'))

            # Raw capture is folded by default when >=5 compact sets exist
            self.assertEqual(page.locator('tr.ds-version[data-result="gi-raw-capture-1"]').count(), 0)
            # Clicking approved filter shows only approved rows
            page.click('button[data-filter-status="approved"]')
            self.assertEqual(page.locator('tr.ds-version[data-result="gi-set1-compact"]').count(), 1)
            self.assertEqual(page.locator('tr.ds-version[data-result="gi-set2-compact"]').count(), 0)
            # Clicking vetoed filter shows only vetoed row
            page.click('button[data-filter-status="vetoed"]')
            self.assertEqual(page.locator('tr.ds-version[data-result="gi-set2-compact"]').count(), 1)
            self.assertEqual(page.locator('tr.ds-version[data-result="gi-set1-compact"]').count(), 0)
            # Switching back to all + toggling show raw reveals gi-raw-capture-1
            page.click('button[data-filter-status="all"]')
            page.locator('.ds-filter-check:has-text("显示原始 raw") input').check()
            self.assertEqual(page.locator('tr.ds-version[data-result="gi-raw-capture-1"]').count(), 1)

            # Expanding detail drawer displays #258 redteam signoff row
            page.click('tr.ds-version[data-result="gi-set2-compact"]')
            detail = page.locator('tr.ds-version[data-result="gi-set2-compact"] + tr.ds-detail .ds-rt-detail')
            detail.wait_for(state="visible", timeout=10000)
            self.assertIn("wall clip", detail.text_content())

            self.assertEqual(errors, [], f"unexpected page errors: {errors}")

    def test_tuesday_meeting_page_live_truth_handbook_and_thumbnail_resizing(self):
        # Set up meeting_dir WITHOUT MEETING.html (tests built-in fallback) + one real PNG image for ?thumb=1
        mdir = self.tmp / "meeting-live"
        (mdir / "08-RedTeam-Audit-20261224").mkdir(parents=True)
        try:
            from PIL import Image
            im = Image.new("RGB", (1600, 900), (40, 120, 200))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            has_pil = True
        except ImportError:
            png_bytes = b"\x89PNG\r\n\x1a\nfake"
            has_pil = False
        (mdir / "08-RedTeam-Audit-20261224" / "08_hm71_shadow_csm_4way_2x.png").write_bytes(png_bytes)
        self.board.meeting_dir = str(mdir)
        self.board.goals = mock.Mock(list=lambda: [], harness_support=lambda: {"ok": False, "error": None})
        self.board.shot_dir = str(self.tmp / "screens")
        self.board.jobs_dir = str(self.jobs.dir)
        self.board.monitor.history = lambda: []
        if getattr(self.board, "_summary_cache", None) is not None:
            self.board._summary_cache.clear()

        # Verify ?thumb=1 serves lightweight JPEG thumbnail when Pillow is installed
        import http.client
        conn = http.client.HTTPConnection(*self.address, timeout=10)
        try:
            conn.request("GET", "/dash/meeting/08-RedTeam-Audit-20261224/08_hm71_shadow_csm_4way_2x.png?thumb=1",
                         headers={"Cookie": self.view_cookie})
            resp = conn.getresponse()
            code, body = resp.status, resp.read()
        finally:
            conn.close()
        self.assertEqual(code, 200)
        if has_pil:
            self.assertTrue(body.startswith(b"\xff\xd8\xff"), "expected JPEG thumbnail bytes for ?thumb=1")

        # Verify summary reports meeting.status == "live" (no drift warning)
        code_s, summary = self.web("GET", "/summary")
        self.assertEqual(code_s, 200)
        self.assertEqual(summary["meeting"]["status"], "live")

        # Verify /dash/meeting/ in real browser: back link, live KPI truth, 4 defenses, 10 defect rows, search filter
        base = "http://%s:%d" % self.address
        errors = []
        with self._browser_page() as page:
            page.on("pageerror", lambda err: errors.append(str(err)))
            self.assertEqual(page.goto(base + "/dash/meeting/").status, 200)
            page.wait_for_function("() => document.getElementById('m-kpi-approved').textContent.includes('套')")
            self.assertEqual(page.get_attribute("a.m-back", "href"), "/dash")
            self.assertEqual(page.locator("#m-defect-table tbody tr").count(), 10)
            self.assertIn("G-RT11", page.text_content("#sec-extend"))
            self.assertIn("632043c", page.text_content("#m-defect-table"))

            # Filter 10-row defect table by keyword
            page.fill("#m-defect-search", "G-RT9")
            visible_rows = page.locator("#m-defect-table tbody tr:not([hidden])").count()
            self.assertEqual(visible_rows, 1)
            self.assertEqual(errors, [], f"unexpected page errors on /dash/meeting/: {errors}")

    def test_list_jobs_skips_historical_null_observation_targets(self):
        # Production ThinkCentre has 3,158 historical job_targets with observation=None;
        # list_jobs(limit=30) must NOT evaluate all of them.
        targets = self.jobs.center.targets
        base_t = time.time() + 1000.0
        remote_node = "e" * 32
        for i in range(400):
            jid = f"ee{i:010x}"
            targets.reserve({
                "id": jid,
                "request_id": f"null-obs-{i}",
                "fingerprint": f"fp-null-{i}",
                "execution_node_id": remote_node,
                "request": {"spec": {"bin": "fixture", "argv": [], "label": f"hist-{i}"}},
                "submitted_at": base_t + i,
                "sent_at": None,
                "stop": None,
                "device_selection": None,
                "observation": None,
            })
        reader = node_read.NodeRead(self.jobs, self.jobs.data_root, str(Path(dash.__file__).resolve().parent))
        orig_status = self.jobs._status
        calls = []

        def spy(jid, *args, **kwargs):
            calls.append(jid)
            return orig_status(jid, *args, **kwargs)

        with mock.patch.object(self.jobs, "_status", side_effect=spy):
            res = reader.list_jobs({"limit": ["30"]})
        self.assertEqual(len(res["items"]), 30)
        self.assertLessEqual(len(calls), 120, f"expected bounded _status calls (<=120), got {len(calls)}")

    def test_all_datasets_live_space_overlay_never_discards_cold_build(self):
        cfg_path = self.tmp / "storage-overlay.json"
        cfg_path.write_text(json.dumps({
            "schema": dataset_storage.SCHEMA,
            "targets": [{
                "id": "ov-ssh", "name": "Overlay SSH", "kind": "ssh_tar", "role": "replica",
                "layout": "dataset_tar", "ssh": {"destination": "example@127.0.0.1"},
                "remote_dir": "/tmp/ov",
            }],
        }), encoding="utf-8")
        ds = dataset_storage.DatasetStorage(self.jobs, self.jobs.results, config_path=str(cfg_path))
        build_calls = {"n": 0}
        orig_compute = ds._compute_all_datasets

        def counted_compute(*args, **kwargs):
            build_calls["n"] += 1
            res = orig_compute(*args, **kwargs)
            # Wait for async space probe to complete during first cold build
            for _ in range(100):
                if ds._space_cache.get("ov-ssh") is not None:
                    break
                time.sleep(0.01)
            return res

        try:
            with mock.patch.object(
                dataset_storage, "probe_target_space",
                return_value={"ok": True, "free_bytes": 777, "total_bytes": 1000, "error": None},
            ), mock.patch.object(ds, "_compute_all_datasets", side_effect=counted_compute):
                first = ds.all_datasets(cached=True)
                second = ds.all_datasets(cached=True)
            self.assertEqual(build_calls["n"], 1, "cold build must commit and NOT be discarded by async space completion")
            self.assertEqual(first["targets"][0]["space"]["free_bytes"], 777)
            self.assertEqual(second["targets"][0]["space"]["free_bytes"], 777)
        finally:
            ds.close()


if __name__ == "__main__":
    unittest.main()
