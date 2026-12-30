"""Tests for W6-DASH-SLIM PR-2: 4-Tab minimal nav, 3s overview KPIs (#258 live truth + active/retired fleet),
datasets #258 badges + filters + raw/superseded folding, refreshed Tuesday /dash/meeting/ handbook + ?thumb=1,
and production perf fixes (job_targets null-observation bypass & live space overlay)."""
import concurrent.futures
import http.client
import io
import json
import os
import threading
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

    def _reg_ds(self, jid, rid, *, game_id="com.miHoYo.Yuanshen", frames=30, supersedes=None, device="REDMAGIC"):
        body = {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": rid,
            "job_id": jid,
            "labels": {"game_id": game_id, "device": device},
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

    def _drain_caches(self):
        ds = getattr(self.jobs, "dataset_storage", None)
        if ds is not None:
            ds.close(timeout=5.0)
        if hasattr(self.board, "close"):
            self.board.close(timeout=5.0)
        else:
            sc = getattr(self.board, "_summary_cache", None)
            if sc is not None and hasattr(sc, "close"):
                sc.close(timeout=5.0)

    def test_disconnected_hosts_last_phone_snapshot_does_not_inflate_the_online_total(self):
        from test_all_phones import AllPhonesTests
        from fleet_fixture_helpers import CHENGDU
        AllPhonesTests.fixture(self)
        self.board.monitor = self.jobs.fleet
        self.board.monitor.snapshot.return_value["lock"] = {"status": "free"}
        try:
            fh = self.web("GET", "/summary")[1]["fleet_health"]
            self.assertTrue(any(d["node_id"] == CHENGDU and d["online"] for d in fh["devices"]))
            self.assertEqual(fh["online_devices"], 2, fh)
        finally:
            self._drain_caches()

    def test_blitz_home_discloses_alerts_storage_and_active_counts_and_retries_reads_only(self):
        summary = {"redteam": {"approved": 0, "vetoed": 9, "vetoed_active": 2, "vetoed_superseded": 7},
                   "fleet_health": {"online_devices": 1, "total_devices": 1, "busy_devices": 1,
                                    "devices": [{"node_id": "node", "serial": "one", "market_name": "Alpha",
                                                 "display_model": "Alpha (Phone · GPU A)", "gpu": "GPU A"}],
                                    "busy_device_refs": ["node/one"],
                                    "busy_device_entries": [{"node_id": "node", "ref": "node/one", "serial": "serial",
                                                             "job_id": "dca123abdf12", "label": "核验深度与动体"}],
                                    "alerts": [{"detail": "需要检查设备供电和采样记录" * 6 + "尾部信息"},
                                               {"serial": "TESTSERIAL000002", "device_id": "HONOR",
                                                "detail": "已登记设备 HONOR (TESTSERIAL000002) 离线"}]},
                   "storage": {"disks": [{"name": "中心", "id": "center", "free_bytes": 1024}]}}
        home = {"tasks": [], "now": 123, "slots": [], "agents": [], "questions": [], "reviews": [],
                "elsewhere": [{"name": "测试节点", "connected": True, "phones": [
                    {"serial": "one", "ref": "node/one", "connected": True, "model": "Phone", "idle": True}]}],
                "task_counts": {"active_chains": 3, "delivered_chains": 19, "delivered_tasks": 35}}
        attempts = []

        def flaky(route):
            attempts.append(route.request.method)
            if len(attempts) == 1:
                route.fulfill(status=503)
            else:
                route.fulfill(json=summary)

        with self._browser_page() as page:
            page.route("**/api/summary", flaky)
            page.route("**/api/home", lambda route: route.fulfill(json=home))
            page.goto("http://%s:%d/dash" % self.address)
            page.wait_for_selector("#kpi-fleet-sub summary")
            self.assertEqual(attempts, ["GET", "GET"])
            self.assertIn("VETO 2", page.inner_text("#kpi-redteam-sub"))
            self.assertIn("19 条主线 · 35 份报告", page.inner_text("#reports-count"))
            self.assertIn("使用中", page.inner_text(".phone-card"))
            self.assertIn("核验深度与动体", page.inner_text(".phone-card"))
            self.assertEqual(page.inner_text(".phone-card .name"), "Alpha (Phone · GPU A)")
            self.assertEqual(page.locator(".phone-card .hardware").count(), 0)
            page.click("#kpi-fleet-sub summary")
            self.assertIn("尾部信息", page.inner_text("#kpi-fleet-sub"))
            self.assertIn("HONOR", page.inner_text("#kpi-fleet-sub"))
            self.assertNotIn("TESTSERIAL", page.inner_text("#kpi-fleet-sub"))
            page.click("#disk-open")
            self.assertIn("1.0 KB", page.inner_text("#storage-space"))
            page.keyboard.press("Escape")
            page.route("**/api/not-sent", flaky)
            attempts.clear()
            status = page.evaluate("async () => (await HGTarget.fetch('/dash/api/not-sent',{method:'POST'})).status")
            self.assertEqual(status, 503)
            self.assertEqual(attempts, ["POST"])
        self._drain_caches()

    def test_home_keeps_all_delivery_groups_and_separates_unacknowledged_jobs(self):
        leaves = [{"result_id": f"set-{i}", "status_bucket": "approved", "manifest_matches": True,
                   "os_label": "Android", "game_name": f"测试游戏 {i}"} for i in range(5)]
        tree = {"tree": [{"games": [{"modalities": [{"datasets": leaves}]}]}]}
        home = {"now": 1234, "steer": False, "questions": [], "reviews": [], "slots": [], "agents": [],
                "tasks": [{"id": "task-a", "state": "active", "updated_at": 1200,
                           "jobs": [{"state": "unknown", "phase": "submission_unknown", "label": "待核查记录"}]}]}

        def summary(route):
            data = route.fetch().json()
            data["redteam"]["approved"] = len(leaves)
            data["recent_jobs"] = [{"state": "running", "phase": "submission_unknown"}]
            route.fulfill(json=data)

        with self._browser_page() as page:
            page.route("**/api/summary", summary)
            page.route("**/api/home", lambda route: route.fulfill(json=home))
            page.route("**/api/datasets/tree", lambda route: route.fulfill(json=tree))
            page.route("**/api/datasets/samples", lambda route: route.fulfill(json={"items": {}}))
            page.goto("http://%s:%d/dash" % self.address)
            page.wait_for_selector("#delivery-groups a")
            self.assertEqual(page.locator("#delivery-groups b").all_text_contents(), ["1 套"] * 5)
            self.assertIn("暂无活跃作业", page.inner_text("#kpi-jobs-val"))
            self.assertIn("只读预览", page.get_attribute("#new-btn", "title"))
            self.assertTrue(page.is_disabled("#new-btn"))
            page.wait_for_selector(".submission-history")
            self.assertFalse(page.is_visible(".submission-history .run"))
            page.click(".submission-history summary")
            self.assertIn("等待那台电脑受理", page.inner_text(".submission-history"))
        self._drain_caches()

    def test_catalog_lazy_samples_long_purpose_and_read_only_tabs(self):
        """Long copy stays above the viewer. Tabs reuse the catalog and images load near the viewport."""
        from test_dataset_download import png
        jid = "c71000000001"
        root = Path(self.jobs.path(jid, "out"))
        root.mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})
        (root / "preview.png").write_bytes(png((210, 94), (15, 40, 72)))
        (root / "dataset-manifest.json").write_text(json.dumps({"frames": []}))
        copy = ("纯血鸿蒙 7.1 GLES 原神枫丹陆地连续帧采集，沿水道从石桥走向花园，记录半透明水面、树叶和远坡阴影。"
                "同一条路线保持相机高度不变，逐帧对照台阶边缘的阴影过渡和掠射角下的深度精度。已保留角色转身、移步时的全屏运动矢量，"
                "便于按地面纹理与远景轮廓复核深度翻转后的重投影。近景重点查看树梢、衣摆及草叶，远景检查桥栏和树冠是否出现细碎闪烁。"
                "逐档检查同一帧的边缘、透明界面和角色前景边界，比较角色静止和运动时的实际效果。")
        register = self.cli

        def with_copy(method, path, body):
            body["dataset"]["purpose"] = copy
            return register(method, path, body)

        with mock.patch.object(self, "cli", side_effect=with_copy):
            for i in range(10):
                self._reg_ds(jid, f"fixture-burst-{i}-compact", device="OpenHarmony 7.1 GLES")
        urls = []
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1440, "height": 900})
            page.on("request", lambda req: urls.append(req.url))
            page.goto("http://%s:%d/dash/datasets?status=pending" % self.address, wait_until="networkidle")
            page.wait_for_selector(".ds-sample img", state="attached")
            self.assertGreater(page.locator(".ds-sample img[src]").count(), 0)
            self.assertLess(page.locator(".ds-sample img[src]").count(), 10)
            self.assertTrue(any("thumb=1" in u for u in urls))
            page.click('.ds-overview')
            for status in ("approved", "vetoed", "archived", "pending"):
                page.click(f'[data-filter-status="{status}"]')
            self.assertEqual(page.locator(".ds-sample img").count(), 0)
            self.assertFalse(any("/api/results?" in u for u in urls))
            for name in ("tree", "samples", "specs", "storage"):
                self.assertEqual(sum("/api/datasets/" + name in u for u in urls), 1, name)
            page.click('.coverage-cell[aria-label^="纯血鸿蒙 7.1 原神"]')
            page.wait_for_selector(".ds-sample img[src]")
            self.assertEqual(page.locator(".ds-sample img").first.get_attribute("loading"), "lazy")
            self.assertEqual(page.locator(".ds-sample img").first.get_attribute("decoding"), "async")
            page.locator('.ds-open').first.click()
            for width in (1440, 390):
                page.set_viewport_size({"width": width, "height": 900})
                page.wait_for_selector(".ds-version:visible")
                lines, gap = page.locator(".ds-purpose:visible").first.evaluate("""e => [
                    e.offsetHeight / parseFloat(getComputedStyle(e).lineHeight),
                    e.nextElementSibling.getBoundingClientRect().top - e.getBoundingClientRect().bottom]""")
                self.assertGreaterEqual(lines, 3.9)
                self.assertGreaterEqual(gap, 8)
                self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
        self._drain_caches()


    def test_catalog_all_branches_annotations_and_pixel_comparison(self):
        """Walk an empty branch and a tagged, mixed-resolution frame through the real download handler."""
        from test_dataset_download import png
        jid, rid = "a71100000001", "fixture-hm71-gles-burst-compact"
        root = Path(self.jobs.path(jid, "out"))
        root.mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})
        (root / "preview.png").write_bytes(png((120, 54), (20, 30, 40)))
        tiers = {}
        for w, h in ((1204, 540), (3212, 1440)):
            data = png((w, h), (10, 20, 30))
            (root / f"{h}.png").write_bytes(data)
            tiers[f"{w}x{h}"] = {"tonemapped": {"path": f"job:{jid}:{h}.png", "bytes": len(data), "size": [w, h]}}
        doc = {"missing_channels": {"ui_layer": "只采三维场景"}, "frames": [
            {"job": jid, "name": "scene-1816", "frame": 1816, "tiers": tiers, "quality_pass": False,
             "quality_failed_gates": ["G-RT9"], "quality_flags": ["occlusion"], "quality_reason_zh": "前景遮挡"},
            {"job": jid, "frame": 1817, "tiers": {}, "quality_pass": True}]}
        (root / "dataset-manifest.json").write_text(json.dumps(doc))
        self._reg_ds(jid, rid, frames=2, device="OpenHarmony 7.1 GLES")
        base = "http://%s:%d" % self.address
        requests = []
        try:
            with self._browser_page() as page:
                lists = []
                page.on("request", lambda req: lists.append(req.url) if "/download?list=1" in req.url else None)
                page.on("request", lambda req: requests.append(req.url) if "/download?frame=" in req.url else None)
                page.goto(base + "/dash/results")
                self.assertEqual(page.url, base + "/dash/datasets")
                page.wait_for_selector(".level-os")
                self.assertTrue(page.locator('[data-filter-status=approved]').get_attribute("aria-pressed") == "true")
                self.assertIsNone(page.evaluate("""() => HGCatalog.channel({channels:[{key:"ui"}]}, "ui_layer")"""))
                self.assertIn("未列该通道", page.evaluate("""() => HGCatalog.reason({channels:[]}, "ui_layer",
                    {os:"纯血鸿蒙 7.1",api:"GLES"})"""))
                self.assertNotIn("B", page.evaluate("""() => HGCatalog.explain("motion_vectors",{game:"原神"})"""))
                self.assertIn("B=1", page.evaluate("""() => HGCatalog.explain("motion_vectors",{game:"异环"})"""))
                self.assertEqual(page.locator(".ds-version").count(), 0)
                self.assertEqual(page.locator(".level-os").count(), 3)
                self.assertGreaterEqual(page.locator(".level-game").count(), 12)
                self.assertEqual(page.locator(".level-type").count(), 7)
                self.assertEqual(page.locator("#datasets details").count(), 0)
                page.click('.ds-overview')
                page.click('.coverage-cell[aria-label^="纯血鸿蒙 7.1 PUBG"]')
                self.assertIn("尚无此组合", page.locator(".branch-note:visible").first.inner_text())
                page.click('[data-filter-status=pending]')
                page.click('[data-system="纯血鸿蒙 7.1"] [data-game="原神"]')
                notes = page.locator(".channel-track i")
                self.assertIn("线性光照 lit_hdr", notes.nth(1).get_attribute("title"))
                page.wait_for_selector('.channel-track i[title*="全帧齐全"]')
                page.click("button.ds-open")
                page.click("#channels-tab")
                page.wait_for_selector(".frame-notes")
                self.assertIn("1/2 帧带标签", page.inner_text(".frame-notes"))
                self.assertIn("scene-1816 前景遮挡", page.inner_text(".frame-notes"))
                self.assertIn("只采三维场景", page.inner_text(".channel-list"))
                self.assertEqual(page.locator(".channel-list > div").count(), 8)
                self.assertEqual(requests, [])
                page.evaluate("Object.defineProperty(window,'devicePixelRatio',{get:()=>2})")
                page.click("#images-tab")
                page.locator(".originals button").first.click()
                page.wait_for_selector("#zoom-toggle:enabled")
                self.assertTrue(page.eval_on_selector("#zoom img", "i=>i.width <= i.parentNode.clientWidth && i.height <= i.parentNode.clientHeight"))
                page.click("#zoom-toggle")
                page.wait_for_selector("#zoom img.ds-original")
                self.assertIn("3212 × 1440", page.inner_text("#zoom-status"))
                self.assertEqual(page.locator("#zoom img").evaluate("i => i.offsetWidth"), 1606)
                page.click("#zoom-compare")
                page.wait_for_selector(".pixel-stage > div:nth-child(2) img")
                page.click('[data-zoom="4"]')
                self.assertEqual(page.locator("#zoom img").evaluate_all("a=>a.map(i=>i.offsetWidth)"), [6424, 6424])
                page.locator(".pixel-stage > div").first.evaluate("e=>e.scrollTo(480,720)")
                page.wait_for_function("() => document.querySelector('.pixel-stage > div:last-child').scrollTop === 720")
                self.assertEqual(page.locator(".pixel-stage > div").last.evaluate("e=>e.scrollLeft"), 480)
                self.assertEqual(len(requests), 2)
                self.assertTrue(all("thumb" not in url and "channel=tonemapped" in url and "inline=1" in url for url in requests))
                page.keyboard.press("Escape")
                page.wait_for_selector("#zoom", state="hidden")
                # A reopened original reuses both the listing and decoded image.
                page.locator(".originals button").first.click()
                page.wait_for_selector("#zoom-toggle:enabled")
                self.assertIn("3212 × 1440", page.inner_text("#zoom-status"))
                self.assertEqual(len(lists), 1)
                self.assertEqual(len(requests), 2)
                page.click("#zoom-compare")
                page.wait_for_selector(".pixel-stage > div:nth-child(2) img")
                self.assertEqual(len(requests), 2, "both decoded originals are reused")
                page.keyboard.press("Escape")
                page.reload()
                page.locator(".originals button").first.click()
                page.wait_for_selector("#zoom-compare:visible")
                self.assertEqual(len(requests), 3)
                # The headers arrived, but the first comparison body was interrupted.
                page.evaluate("""() => {
                    const blob = Response.prototype.blob;
                    Response.prototype.blob = function() {
                        if (this.url.includes('inline=1')) {
                            Response.prototype.blob = blob;
                            return Promise.reject(new TypeError('stream interrupted'));
                        }
                        return blob.call(this);
                    };
                }""")
                page.click("#zoom-compare")
                page.wait_for_selector(".pixel-stage > div:nth-child(2) img")
                self.assertEqual(len(requests), 5)
                page.keyboard.press("Escape")
        finally:
            self._drain_caches()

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
                "gate_verdicts": {"G-RT1": "PASS", "G-RT4": "FAIL", "G-RT7": "SKIP", "G-RT9": "FAIL"},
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
        veto = by_id["gi-set2-compact"]
        self.assertEqual(veto["failed_gates"], ["G-RT4", "G-RT9"])
        self.assertEqual(veto["signoff_note"], "wall clip")
        self.assertIn("贴墙", veto["reject_reason"])
        for rid in ("gi-set1-compact", "gi-set3-compact"):
            self.assertEqual(by_id[rid]["failed_gates"], [])
            self.assertNotIn("reject_reason", by_id[rid])
        self.assertEqual(self.request("GET", "/dash/api/datasets")[0], 401)
        with mock.patch.object(self.jobs.redteam_signoff, "get", side_effect=AssertionError("per-row signoff read")):
            code, data = self.web("GET", "/datasets?datasets=0", steer=False)
        self.assertEqual(code, 200)
        self.assertEqual(data["items"], rlist["items"])
        path = "/datasets/tree?include_raw=1&include_superseded=1&include_catalog=1"
        self.assertEqual(self.request("GET", "/dash/api" + path)[0], 401)
        self.assertNotIn("catalog", self.web("GET", "/datasets/tree", steer=False)[1])
        with mock.patch.object(self.jobs.redteam_signoff, "status_summary_map",
                               wraps=self.jobs.redteam_signoff.status_summary_map) as batch:
            code, snapshot = self.web("GET", path, steer=False)
        self.assertEqual(code, 200)
        self.assertEqual(batch.call_count, 1)
        self.assertEqual(snapshot["catalog"], [{k: v for k, v in row.items() if k != "provenance"}
                                               for row in rlist["items"]])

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
            card = page.locator("#kpi-redteam").bounding_box()
            page.mouse.click(card["x"] + 24, card["y"] + 55)
            page.wait_for_url(base + "/dash/datasets*")
            page.wait_for_selector('.ds-version[data-result="gi-set1-compact"] .ds-rt-badge')
            self.assertIn("已三签可交付", page.text_content('.ds-version[data-result="gi-set1-compact"] .ds-rt-badge'))
            self.assertEqual(page.locator('.ds-version[data-audit=vetoed]').count(), 0)
            page.click('button[data-filter-status="all"]')
            self.assertIn("带问题标签", page.text_content('.ds-version[data-result="gi-set2-compact"] .ds-rt-badge'))
            self.assertEqual("待红队签审", page.text_content('.ds-version[data-result="gi-set3-compact"] .ds-rt-badge'))
            reason = page.locator(".ds-version .ds-reason:visible")
            self.assertEqual(reason.count(), 1)
            self.assertEqual(reason.inner_text(), "不行原因（G-RT4 · G-RT9）：" + veto["reject_reason"])
            self.assertFalse(page.is_visible("#ds-drawer"))

            self.assertIn("SHA-256 一致", page.inner_text('.ds-version[data-result="gi-set1-compact"]'))
            page.keyboard.press("/")
            self.assertTrue(page.evaluate("document.activeElement.id === 'ds-search'"))
            page.keyboard.type("gi-set1")
            self.assertEqual(page.inner_text("#ds-count"), "显示 1 项")
            self.assertEqual(reason.count(), 0)
            page.fill("#ds-search", "贴墙")
            self.assertEqual(page.inner_text("#ds-count"), "显示 1 项")
            self.assertTrue(page.is_visible('.ds-version[data-result="gi-set2-compact"]'))
            self.assertEqual(reason.count(), 1)
            page.keyboard.press("Escape")
            self.assertEqual(page.input_value("#ds-search"), "")

            # Raw versions stay in archive or explicit all. Engineer controls may fold them.
            page.click('.shell-mode')
            page.locator('.ds-filter-check:has-text("显示原始 raw") input').uncheck()
            self.assertEqual(page.locator('.ds-version[data-result="gi-raw-capture-1"]').count(), 0)
            # Clicking approved filter shows only approved rows
            page.click('button[data-filter-status="approved"]')
            self.assertEqual(page.locator('.ds-version[data-result="gi-set1-compact"]').count(), 1)
            self.assertEqual(page.locator('.ds-version[data-result="gi-set2-compact"]').count(), 0)
            # Clicking vetoed filter shows only vetoed row
            page.click('button[data-filter-status="vetoed"]')
            self.assertEqual(page.locator('.ds-version[data-result="gi-set2-compact"]').count(), 1)
            self.assertEqual(page.locator('.ds-version[data-result="gi-set1-compact"]').count(), 0)
            # Switching back to all + toggling show raw reveals gi-raw-capture-1
            page.click('button[data-filter-status="all"]')
            page.locator('.ds-filter-check:has-text("显示原始 raw") input').check()
            self.assertEqual(page.locator('.ds-version[data-result="gi-raw-capture-1"]').count(), 1)

            # Expanding detail drawer displays #258 redteam signoff row
            page.click('.ds-version[data-result="gi-set2-compact"] .ds-open')
            page.click("#downloads-tab")
            detail = page.locator('#ds-drawer .ds-rt-detail')
            detail.wait_for(state="visible", timeout=10000)
            self.assertIn("wall clip", detail.text_content())
            self.assertEqual(reason.count(), 1)
            self.assertIn(veto["reject_reason"], detail.locator(".ds-reason").inner_text())
            self.assertIn("签审人 redteam-1", detail.inner_text())
            self.assertIn("manifest_sha256 一致", detail.inner_text())
            detail.get_by_text("门禁版本", exact=False).wait_for()
            self.assertEqual(detail.locator(".ds-reason").inner_text(), "不行原因（G-RT4 · G-RT9）：" + veto["reject_reason"])
            page.keyboard.press("Escape")
            page.fill("#ds-search", "gi-set1")
            self.assertFalse(detail.is_visible())
            self.assertEqual(reason.count(), 0)
            page.goto(base + "/dash/datasets?status=vetoed")
            page.wait_for_selector('button[data-filter-status="vetoed"][aria-pressed="true"]')
            self.assertEqual(page.locator(".ds-version").count(), 1)
            page.wait_for_load_state("networkidle")

            self.assertEqual(errors, [], f"unexpected page errors: {errors}")
        self._drain_caches()

    def test_tuesday_meeting_page_live_truth_handbook_and_thumbnail_resizing(self):
        # Set up meeting_dir WITHOUT MEETING.html (tests built-in fallback) + two PNGs for ?thumb=1 and navigation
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
        (mdir / "08-RedTeam-Audit-20261224" / "12_hm71_chinju_csm4_shadow_2x.png").write_bytes(png_bytes)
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

        # Verify /dash/meeting/ in real browser: back link, live KPI truth, 4 defenses, 14 defect rows, search filter
        base = "http://%s:%d" % self.address
        errors = []
        with self._browser_page() as page:
            page.on("pageerror", lambda err: errors.append(str(err)))
            self.assertEqual(page.goto(base + "/dash/meeting/").status, 200)
            page.wait_for_function("() => document.getElementById('m-kpi-approved').textContent.includes('套')")
            self.assertEqual(page.get_attribute("a.m-back", "href"), "/dash")
            self.assertEqual(page.locator("#m-defect-table tbody tr").count(), 14)
            self.assertIn("G-RT11", page.text_content("#sec-extend"))
            self.assertFalse(page.is_visible("#m-cli-cmds"))
            self.assertFalse(page.is_visible("#m-defect-table th:nth-child(3)"))
            page.check("#m-versions")
            self.assertTrue(page.is_visible("#m-defect-table th:nth-child(3)"))
            self.assertIn("632043c", page.text_content("#m-defect-table"))

            self.assertIn("20/20", page.text_content("#m-defect-table"))
            for selector in ("#sec-defenses tbody tr:first-child", "#m-defect-table tbody tr:nth-child(14)"):
                row = page.text_content(selector)
                self.assertIn("internal#44@4511322", row)
                self.assertIn("gles-ohos-4511322", row)
                self.assertIn("非默认金丝雀灰层", row)
            self.assertIn("待签审", page.inner_text(".m-kpi-grid"))
            page.click("#m-present")
            self.assertEqual(page.get_attribute("#m-present", "aria-pressed"), "true")
            self.assertEqual(page.eval_on_selector("#m-defect-table tbody tr:last-child td", "c=>getComputedStyle(c).whiteSpace"), "nowrap")
            self.assertEqual(page.locator(".m-topbar .m-pages a").count(), 4)
            page.click("#m-theme")
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).colorScheme"), "dark")
            with page.expect_request("**/dash/api/summary?refresh=1"):
                page.click("#m-refresh")
            page.click('.m-stage[data-layer="打包导出"]')
            self.assertEqual(page.inner_text("#m-count"), "显示 3 / 14 项")
            page.fill("#m-defect-search", "TBDR")
            self.assertIn("G-Buffer", page.inner_text("#m-defect-table"))
            page.click('#m-tags [data-layer="阴影渲染"]')
            self.assertTrue(page.is_visible("#m-empty"))
            page.click("#m-reset")
            self.assertEqual(page.inner_text("#m-count"), "显示 14 / 14 项")
            page.click('.m-stage[data-layer="平台强锁"]')
            page.click("#m-clear")
            # Keyword search after clearing the stage filter
            page.fill("#m-defect-search", "G-RT9")
            visible_rows = page.locator("#m-defect-table tbody tr:not([hidden])").count()
            self.assertEqual(visible_rows, 1)

            # Gallery card must unhide automatically (no hidden + loading="lazy" deadlock) and lightbox opens 1:1 original
            page.wait_for_selector("#m-gallery-card:not([hidden]) .m-shot img", timeout=10000)
            page.wait_for_function("document.querySelectorAll('#m-gallery .m-shot:not([hidden])').length === 2")
            page.locator("#m-gallery .m-shot").first.click()
            page.wait_for_selector("#m-lb.open")
            lb_src = page.get_attribute("#m-lb-img", "src")
            self.assertTrue(lb_src.endswith("/dash/meeting/08-RedTeam-Audit-20261224/08_hm71_shadow_csm_4way_2x.png"), lb_src)
            self.assertNotIn("thumb=1", lb_src)
            page.keyboard.press("ArrowRight")
            self.assertEqual(page.inner_text("#m-index"), "2 / 2")
            self.assertIn("12_hm71", page.get_attribute("#m-lb-img", "src"))
            page.keyboard.press("ArrowLeft")
            self.assertEqual(page.inner_text("#m-index"), "1 / 2")
            page.click("#m-zoom")
            self.assertEqual(page.inner_text("#m-zoom"), "适应屏幕")
            self.assertEqual(page.locator("#m-lb-img").evaluate("img => img.offsetWidth"), 1600)
            page.keyboard.press("Escape")
            page.wait_for_selector("#m-lb", state="hidden")
            page.click("#m-present")

            # 390x844 mobile viewport must have zero horizontal overflow
            page.set_viewport_size({"width": 390, "height": 844})
            overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            self.assertLessEqual(overflow, 0, f"expected 0 horizontal overflow at 390x844, got {overflow}px")
            page.wait_for_load_state("networkidle")
            self.assertEqual(errors, [], f"unexpected page errors on /dash/meeting/: {errors}")
        self._drain_caches()

    def test_meeting_thumb_single_flight_no_disk_read_on_hot_hit_and_etag_invalidation(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")

        mdir = self.tmp / "meeting-thumb-cache"
        (mdir / "img").mkdir(parents=True)

        def make_png(size, color):
            im = Image.new("RGB", size, color)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()

        target = mdir / "img" / "sample.png"
        target.write_bytes(make_png((1600, 900), (220, 30, 30)))
        tall = mdir / "img" / "tall.png"
        tall.write_bytes(make_png((960, 4096), (30, 180, 60)))
        self.board.meeting_dir = str(mdir)

        def fetch(method, path, headers=None):
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                hdrs = {"Cookie": self.view_cookie, **(headers or {})}
                conn.request(method, path, headers=hdrs)
                resp = conn.getresponse()
                return resp.status, dict(resp.getheaders()), resp.read()
            finally:
                conn.close()

        # 1) 8 concurrent cold GETs for the same image decode EXACTLY ONCE (single-flight)
        orig_open = Image.open
        decode_calls = {"n": 0}
        decode_lock = threading.Lock()

        def slow_open(*args, **kwargs):
            with decode_lock:
                decode_calls["n"] += 1
            time.sleep(0.05)
            return orig_open(*args, **kwargs)

        url = "/dash/meeting/img/sample.png?thumb=1"
        with mock.patch.object(Image, "open", side_effect=slow_open):
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futs = [pool.submit(fetch, "GET", url) for _ in range(8)]
                results = [f.result() for f in futs]
        self.assertEqual(decode_calls["n"], 1, f"expected single-flight decode == 1, got {decode_calls['n']}")
        for status, hdrs, body in results:
            self.assertEqual(status, 200)
            self.assertTrue(body.startswith(b"\xff\xd8\xff"))
            self.assertEqual(hdrs.get("Cache-Control"), "private, no-cache")
            self.assertTrue(hdrs.get("ETag"))
        etag1 = results[0][1]["ETag"]

        # 2) Hot GET, hot HEAD, and If-None-Match 304 must NEVER read source bytes from disk via os.fdopen
        with mock.patch.object(dash.os, "fdopen", side_effect=AssertionError("disk read on hot cache hit / 304!")):
            st_get, hdr_get, body_get = fetch("GET", url)
            self.assertEqual(st_get, 200)
            self.assertEqual(body_get, results[0][2])
            self.assertEqual(hdr_get.get("ETag"), etag1)

            st_head, hdr_head, body_head = fetch("HEAD", url)
            self.assertEqual(st_head, 200)
            self.assertEqual(body_head, b"")
            self.assertEqual(int(hdr_head["Content-Length"]), len(body_get))

            st_304, hdr_304, body_304 = fetch("GET", url, headers={"If-None-Match": etag1})
            self.assertEqual(st_304, 304)
            self.assertEqual(body_304, b"")
            self.assertEqual(hdr_304.get("ETag"), etag1)

        # 3) Replacing source PNG immediately changes ETag and returns updated blue pixels (not stale red)
        new_png = make_png((1600, 900), (20, 40, 230))
        target.write_bytes(new_png)
        st_prev = target.stat()
        os.utime(target, ns=(st_prev.st_atime_ns, st_prev.st_mtime_ns + 1_000_000_000))
        st_new, hdr_new, body_new = fetch("GET", url, headers={"If-None-Match": etag1})
        self.assertEqual(st_new, 200)
        self.assertNotEqual(hdr_new.get("ETag"), etag1)
        with Image.open(io.BytesIO(body_new)) as im_new:
            r, g, b = im_new.getpixel((im_new.width // 2, im_new.height // 2))
            self.assertGreater(b, 180)
            self.assertLess(r, 80)

        # 3b) Same-length PNG replaced via os.replace with preserved mtime_ns must STILL invalidate ETag & LRU cache
        # (st_ino / st_ctime_ns change even when mtime_ns and st_size are identical).
        etag2 = hdr_new["ETag"]
        st_before_rep = target.stat()
        # Craft a same-length green PNG (pad trailing PNG comment/padding bytes after IEND or compress identically)
        raw_green = make_png((1600, 900), (20, 210, 40))
        if len(raw_green) < len(new_png):
            raw_green = raw_green + b"\x00" * (len(new_png) - len(raw_green))
        elif len(raw_green) > len(new_png):
            # Pad new_png first and re-fetch so both files have identical size
            padded_blue = new_png + b"\x00" * (len(raw_green) - len(new_png))
            target.write_bytes(padded_blue)
            st_before_rep = target.stat()
            _, hdr_b2, _ = fetch("GET", url)
            etag2 = hdr_b2["ETag"]
        tmp_rep = target.with_suffix(".tmp.png")
        tmp_rep.write_bytes(raw_green)
        os.utime(tmp_rep, ns=(st_before_rep.st_atime_ns, st_before_rep.st_mtime_ns))
        os.replace(tmp_rep, target)
        self.assertEqual(target.stat().st_size, st_before_rep.st_size)
        self.assertEqual(target.stat().st_mtime_ns, st_before_rep.st_mtime_ns)
        st_rep, hdr_rep, body_rep = fetch("GET", url, headers={"If-None-Match": etag2})
        self.assertEqual(st_rep, 200, "same-size + preserved-mtime os.replace must NOT return stale 304")
        self.assertNotEqual(hdr_rep.get("ETag"), etag2)
        with Image.open(io.BytesIO(body_rep)) as im_rep:
            r, g, b = im_rep.getpixel((im_rep.width // 2, im_rep.height // 2))
            self.assertGreater(g, 160)
            self.assertLess(b, 80)

        # 4) Tall 960x4096 PNG must shrink BOTH width and height to <= 960
        st_tall, _, body_tall = fetch("GET", "/dash/meeting/img/tall.png?thumb=1")
        self.assertEqual(st_tall, 200)
        with Image.open(io.BytesIO(body_tall)) as im_tall:
            self.assertLessEqual(im_tall.width, 960)
            self.assertLessEqual(im_tall.height, 960)

    def test_results_datasets_signoff_summary_zero_n_plus_1_and_live_manifest_drift(self):
        jid = "abababababab"
        out = Path(self.jobs.path(jid, "out"))
        out.mkdir(parents=True, exist_ok=True)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})
        (out / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        # Register 16 signed datasets across DISTINCT source job_ids (no metric SHA) + 1 unsigned dataset
        rids = [f"gi-batch-{i:02d}-compact" for i in range(16)]
        manifest_paths = {}
        for i, rid in enumerate(rids):
            src_jid = f"ab{i:010x}"
            src_out = Path(self.jobs.path(src_jid, "out"))
            src_out.mkdir(parents=True, exist_ok=True)
            self.jobs._write_meta(src_jid, {"id": src_jid, "bin": "custom", "argv": ["capture"], "started": 1 + i, "exit": 0})
            (src_out / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            mpath = src_out / "dataset-manifest.json"
            mpath.write_text(json.dumps({"frames": [i]}), encoding="utf-8")
            manifest_paths[rid] = mpath
            body = {
                "schema": "phonefarm/result@1",
                "result_id": rid,
                "title": rid,
                "job_id": src_jid,
                "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC"},
                "origin": {"evidence_origin": "synthetic"},
                "limitations": ["fixture"],
                "sources": [
                    {"name": "preview.png", "kind": "job_output", "job_id": src_jid, "path": "preview.png"},
                    {"name": "dataset-manifest", "kind": "job_output", "job_id": src_jid, "path": "dataset-manifest.json"},
                ],
                "dataset": {"name": rid, "version": "compact", "pairing": "real", "frames": 30},
            }
            code, res = self.cli("POST", "/results", body)
            self.assertEqual(code, 201, res)
            self.jobs.redteam_signoff.signoff(
                rid,
                {
                    "verdict": "PASS",
                    "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, rid),
                    "audit_git_commit": "2fa5cb4",
                    "gate_verdicts": {"G-RT1": "PASS"},
                    "note": "ok",
                },
                signer_actor="redteam-1",
            )
        (out / "dataset-manifest.json").write_text(json.dumps({"frames": [99]}), encoding="utf-8")
        self._reg_ds(jid, "gi-unsigned-compact", frames=15)

        # Verify ZERO per-row results._row() AND ZERO per-row targets.get() calls (O(1) single get_many)
        # across 16 distinct-job signed datasets!
        orig_get_many = self.jobs.center.targets.get_many
        get_many_calls = {"n": 0}

        def spy_get_many(jids):
            get_many_calls["n"] += 1
            return orig_get_many(jids)

        with mock.patch.object(
            self.jobs.results, "_row",
            side_effect=AssertionError("per-row results._row N+1 query detected in status_summary_map!"),
        ), mock.patch.object(
            self.jobs.center.targets, "get",
            side_effect=AssertionError("per-row job_targets.get N+1 query detected in status_summary_map!"),
        ), mock.patch.object(
            self.jobs.center.targets, "get_many", side_effect=spy_get_many,
        ):
            code, rlist = self.cli("GET", "/results?datasets=1")
        self.assertEqual(code, 200)
        self.assertEqual(get_many_calls["n"], 1, f"expected single batched targets.get_many, got {get_many_calls['n']}")
        by_id = {it["result_id"]: it for it in rlist["items"]}
        self.assertIsNotNone(by_id["gi-batch-00-compact"]["signed_at"])
        self.assertTrue(by_id["gi-batch-00-compact"]["manifest_matches"])
        self.assertIsNone(by_id["gi-unsigned-compact"]["signed_at"])

        # Mutate manifest-00 on disk after signoff -> BOTH list and detail must immediately detect drift!
        drifted_file = manifest_paths["gi-batch-00-compact"]
        drifted_file.write_text(json.dumps({"frames": [0, 9999]}), encoding="utf-8")
        st_now = drifted_file.stat()
        os.utime(drifted_file, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 2_000_000_000))

        code, rlist2 = self.cli("GET", "/results?datasets=1")
        self.assertEqual(code, 200)
        by_id2 = {it["result_id"]: it for it in rlist2["items"]}
        code_d, detail = self.cli("GET", "/results/gi-batch-00-compact/redteam-signoff")
        self.assertEqual(code_d, 200)
        self.assertFalse(detail["manifest_matches"])
        self.assertFalse(by_id2["gi-batch-00-compact"]["manifest_matches"])
        self.assertTrue(by_id2["gi-batch-01-compact"]["manifest_matches"])

        # /dash/datasets must show 🔴 摘要漂移 for the drifted dataset
        self.board.goals = mock.Mock(list=lambda: [], harness_support=lambda: {"ok": False, "error": None})
        self.board.shot_dir = str(self.tmp / "screens")
        self.board.jobs_dir = str(self.jobs.dir)
        self.board.monitor.history = lambda: []
        base = "http://%s:%d" % self.address
        try:
            with self._browser_page() as page:
                page.goto(base + "/dash/datasets?status=all")
                page.wait_for_selector("#ds-search")
                page.fill("#ds-search", "gi-batch")
                page.wait_for_selector('.ds-version[data-result="gi-batch-00-compact"] .ds-rt-badge')
                self.assertIn("摘要漂移", page.text_content('.ds-version[data-result="gi-batch-00-compact"] .ds-rt-badge'))
                self.assertIn("不行原因（摘要漂移）", page.inner_text(".ds-reason"))
                self.assertIn("SHA-256", page.inner_text(".ds-reason"))
                self.assertIn("已三签可交付", page.text_content('.ds-version[data-result="gi-batch-01-compact"] .ds-rt-badge'))
                page.wait_for_load_state("networkidle")
        finally:
            self._drain_caches()

    def test_status_summary_map_remote_final_false_zero_targets_get_n_plus_1(self):
        # Synthetic remote jobs with collected receipt `final=False`:
        # 1) 1 / 8 / 16 newly-finished sources on first read: O(1) constant SQLite SELECTs & connections,
        #    0 targets.get, 0 targets.update (persist=False), and per-call (job_id, rel) deduplication;
        # 2) Remote-only manifest replacement on final=False immediately flips list manifest_matches to False;
        # 3) Deleting ONLY the local center file while keeping its receipt triggers ensure_file to re-fetch it;
        # 4) Local center tampering immediately flips list manifest_matches to False.
        import hashlib as _hashlib
        import sqlite3 as _sqlite3

        remote_node = "c" * 32
        targets = self.jobs.center.targets
        artifacts = self.jobs.center.artifacts
        rids = []
        distinct_jids = []
        remote_contents = {}
        for i in range(16):
            rjid = f"cc{i:010x}"
            distinct_jids.append(rjid)
            targets.reserve({
                "id": rjid,
                "request_id": f"rem-nf-{i}",
                "fingerprint": f"fp-rem-nf-{i}",
                "execution_node_id": remote_node,
                "request": {"spec": {"bin": "custom", "argv": ["capture"], "label": f"rem-{i}"}},
                "submitted_at": 100.0 + i,
                "sent_at": 100.0 + i,
                "stop": None,
                "device_selection": None,
                "observation": {
                    "id": rjid, "bin": "custom", "argv": ["capture"], "label": f"rem-{i}",
                    "started": 100.0 + i, "state": "running", "phase": "running", "exit": None,
                    "queue": {"state": "claimed", "resources": []},
                },
            })
            out = Path(self.jobs.path(rjid, "out"))
            out.mkdir(parents=True, exist_ok=True)
            manifest_bytes = json.dumps({"frames": [i]}).encode("utf-8")
            remote_contents[rjid] = manifest_bytes
            (out / "dataset-manifest.json").write_bytes(manifest_bytes)
            (out / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            key = _hashlib.sha256(b"dataset-manifest.json").hexdigest()
            col_dir = Path(self.jobs.path(rjid, ".collected"))
            col_dir.mkdir(parents=True, exist_ok=True)
            (col_dir / f"{key}.json").write_text(json.dumps({
                "path": "dataset-manifest.json",
                "size": len(manifest_bytes),
                "sha256": _hashlib.sha256(manifest_bytes).hexdigest(),
                "received_bytes": len(manifest_bytes),
                "complete": True,
                "final": False,
                "error": None,
            }), encoding="utf-8")
            for suffix in (("a", "b") if i == 0 else ("a",)):
                rid = f"gi-rem-{i:02d}-{suffix}-compact"
                rids.append(rid)
                with mock.patch.object(artifacts, "ensure_file", return_value=None):
                    self._reg_ds(rjid, rid, frames=20)
                    self.jobs.redteam_signoff.signoff(
                        rid,
                        {
                            "verdict": "PASS",
                            "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, rid),
                            "audit_git_commit": "2fa5cb4",
                            "gate_verdicts": {"G-RT1": "PASS"},
                            "note": "remote final=False ok",
                        },
                        signer_actor="redteam-1",
                    )

        def fake_rpc(record, method, path, *args, **kwargs):
            rjid = record["id"]
            if path.endswith("/source"):
                return {"status": 200, "body": json.dumps({
                    "job": {"state": "finished"}, "completion_problem": None, "log_size": 0,
                }).encode()}
            raw = remote_contents[rjid]
            sha = _hashlib.sha256(raw).hexdigest()
            if "&meta=1" in path:
                return {"status": 200, "body": json.dumps({
                    "size": len(raw), "sha256": sha, "etag": f'"{sha[:8]}"',
                }).encode()}
            return {"status": 206, "body": raw, "headers": {}}

        def count_sqlite_ops(subset_rids):
            conns = {"n": 0}
            selects = {"n": 0}
            orig_connect = _sqlite3.connect

            def wrapped_connect(*args, **kwargs):
                conns["n"] += 1
                c = orig_connect(*args, **kwargs)

                def trace(sql):
                    if sql.lstrip().upper().startswith("SELECT"):
                        selects["n"] += 1

                c.set_trace_callback(trace)
                return c

            with mock.patch.object(_sqlite3, "connect", side_effect=wrapped_connect), \
                 mock.patch.object(targets, "get", side_effect=AssertionError("targets.get N+1!")), \
                 mock.patch.object(targets, "update", side_effect=AssertionError("targets.update on read-only list!")), \
                 mock.patch.object(self.jobs.center, "rpc", side_effect=fake_rpc):
                res = self.jobs.redteam_signoff.status_summary_map(subset_rids)
            return conns["n"], selects["n"], res

        # 1) Transition all 16 remote jobs to finished -> first read for 1, 8, 16+1 sources has O(1) SQLite ops!
        for i, rjid in enumerate(distinct_jids):
            targets.update(rjid, observation={
                "id": rjid, "bin": "custom", "argv": ["capture"], "label": f"rem-{i}",
                "started": 100.0 + i, "ended": 200.0 + i, "state": "finished", "phase": "finished", "exit": 0,
                "queue": {"state": "done", "resources": []},
            })
        c1, s1, res1 = count_sqlite_ops(rids[:1])
        c8, s8, res8 = count_sqlite_ops(rids[:9])
        c16, s16, res16 = count_sqlite_ops(rids)
        self.assertEqual((c1, s1), (c8, s8), f"expected O(1) SQLite ops for 1 vs 8 sources, got {(c1, s1)} vs {(c8, s8)}")
        self.assertEqual((c1, s1), (c16, s16), f"expected O(1) SQLite ops for 1 vs 16 sources, got {(c1, s1)} vs {(c16, s16)}")
        for rid in rids:
            self.assertTrue(res16[rid]["manifest_matches"], rid)

        # Verify shared-source deduplication: gi-rem-00-a & gi-rem-00-b invoke ensure_file only ONCE
        orig_ensure = artifacts.ensure_file
        ensure_calls = []

        def spy_ensure(jid, path, *args, **kwargs):
            ensure_calls.append((jid, path))
            return orig_ensure(jid, path, *args, **kwargs)

        with mock.patch.object(artifacts, "ensure_file", side_effect=spy_ensure), \
             mock.patch.object(self.jobs.center, "rpc", side_effect=fake_rpc):
            self.jobs.redteam_signoff.status_summary_map(["gi-rem-00-a-compact", "gi-rem-00-b-compact"])
        self.assertEqual(len(ensure_calls), 1, f"expected shared (jid, rel) ensure_file deduplicated to 1, got {ensure_calls}")

        # 2) Remote-ONLY manifest replacement while final=False -> list IMMEDIATELY returns manifest_matches=False!
        remote_contents[distinct_jids[2]] = json.dumps({"frames": [2, 99999]}).encode("utf-8")
        with mock.patch.object(targets, "get", side_effect=AssertionError("targets.get called on remote drift!")), \
             mock.patch.object(targets, "update", side_effect=AssertionError("targets.update called on remote drift!")), \
             mock.patch.object(self.jobs.center, "rpc", side_effect=fake_rpc):
            res_drift = self.jobs.redteam_signoff.status_summary_map(["gi-rem-02-a-compact", "gi-rem-03-a-compact"])
        self.assertFalse(res_drift["gi-rem-02-a-compact"]["manifest_matches"], "remote-only manifest change must flip list to False")
        self.assertTrue(res_drift["gi-rem-03-a-compact"]["manifest_matches"])

        # 3) Deleting ONLY the local center file while keeping its receipt (complete=True, same sha) -> ensure_file MUST re-fetch!
        missing_file = Path(self.jobs.path(distinct_jids[1], "out")) / "dataset-manifest.json"
        missing_file.unlink()
        with mock.patch.object(targets, "get", side_effect=AssertionError("targets.get called on missing-file re-fetch!")), \
             mock.patch.object(targets, "update", side_effect=AssertionError("targets.update called on missing-file re-fetch!")), \
             mock.patch.object(self.jobs.center, "rpc", side_effect=fake_rpc):
            self.jobs.redteam_signoff.status_summary_map(["gi-rem-01-a-compact"])
        self.assertTrue(missing_file.is_file(), "ensure_file must re-fetch missing center file even when receipt has matching sha")
        self.assertEqual(missing_file.read_bytes(), remote_contents[distinct_jids[1]])

        # 4) Center-only tampering on final=False -> list STILL immediately returns manifest_matches=False!
        tampered = Path(self.jobs.path(distinct_jids[0], "out")) / "dataset-manifest.json"
        tampered.write_bytes(b'{"frames":[999]}')
        st_t = tampered.stat()
        os.utime(tampered, ns=(st_t.st_atime_ns, st_t.st_mtime_ns + 2_000_000_000))
        with mock.patch.object(targets, "get", side_effect=AssertionError("targets.get called on center drift!")), \
             mock.patch.object(self.jobs.center, "rpc", side_effect=fake_rpc):
            res_center = self.jobs.redteam_signoff.status_summary_map(["gi-rem-00-a-compact", "gi-rem-00-b-compact"])
        self.assertFalse(res_center["gi-rem-00-a-compact"]["manifest_matches"])
        self.assertFalse(res_center["gi-rem-00-b-compact"]["manifest_matches"])

    def test_list_jobs_tied_timestamp_targets_bounded_and_complete_pagination(self):
        # 350 remote targets sharing the EXACT same submitted_at + 1 running remote target.
        # Page 1 must NOT scan all 350 tied rows, and full cursor pagination must return all 351 unique IDs.
        targets = self.jobs.center.targets
        tied_t = time.time() + 2000.0
        remote_node = "d" * 32
        expected_ids = set()
        for i in range(350):
            jid = f"dd{i:010x}"
            expected_ids.add(jid)
            targets.reserve({
                "id": jid,
                "request_id": f"tied-{i}",
                "fingerprint": f"fp-tied-{i}",
                "execution_node_id": remote_node,
                "request": {"spec": {"bin": "fixture", "argv": [], "label": f"tied-{i}"}},
                "submitted_at": tied_t,
                "sent_at": None,
                "stop": None,
                "device_selection": None,
                "observation": None,
            })
        run_jid = "df0000000001"
        expected_ids.add(run_jid)
        targets.reserve({
            "id": run_jid,
            "request_id": "tied-running",
            "fingerprint": "fp-tied-running",
            "execution_node_id": remote_node,
            "request": {"spec": {"bin": "fixture", "argv": [], "label": "tied-running"}},
            "submitted_at": tied_t - 5000.0,
            "sent_at": tied_t - 5000.0,
            "stop": None,
            "device_selection": None,
            "observation": {
                "id": run_jid, "bin": "fixture", "argv": [], "label": "tied-running",
                "started": tied_t + 10.0, "state": "running", "phase": "running", "exit": None,
                "queue": {"state": "claimed", "resources": []},
            },
        })
        reader = node_read.NodeRead(self.jobs, self.jobs.data_root, str(Path(dash.__file__).resolve().parent))
        orig_status = self.jobs._status
        p1_calls = []

        def spy(jid, *args, **kwargs):
            p1_calls.append(jid)
            return orig_status(jid, *args, **kwargs)

        with mock.patch.object(self.jobs, "_status", side_effect=spy):
            p1 = reader.list_jobs({"limit": ["30"]})
        self.assertEqual(len(p1["items"]), 30)
        self.assertEqual(p1["items"][0]["id"], run_jid)
        self.assertLessEqual(len(p1_calls), 120, f"tied-timestamp page 1 scanned too many rows: {len(p1_calls)}")

        # Paginate all the way to the end -> zero drops, zero duplicates
        seen = []
        cursor = None
        while True:
            q = {"limit": ["50"]}
            if cursor:
                q["cursor"] = [cursor]
            page = reader.list_jobs(q)
            seen.extend(it["id"] for it in page["items"])
            cursor = page.get("next_cursor")
            if not cursor:
                break
        self.assertEqual(len(seen), len(set(seen)), "duplicate job IDs across tied-timestamp pages")
        self.assertTrue(expected_ids.issubset(set(seen)), f"missing IDs: {expected_ids - set(seen)}")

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
        # Seed 3 deferred_space auto-sync rows to ensure cached live-space overlay preserves deferred_auto_sync_count
        with ds._db(write=True) as db:
            for idx in range(3):
                db.execute(
                    "INSERT INTO dataset_storage_auto_sync (result_id, target_id, status, error, at) VALUES (?, ?, 'deferred_space', 'low disk', ?)",
                    (f"ds-def-{idx}", "ov-ssh", time.time()),
                )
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
            self.assertEqual(first["targets"][0]["deferred_auto_sync_count"], 3)
            self.assertEqual(second["targets"][0]["deferred_auto_sync_count"], 3)
        finally:
            ds.close()

    def test_home_summary_paints_independently_before_slow_home_api(self):
        self.board.goals = mock.Mock(list=lambda: [], harness_support=lambda: {"ok": False, "error": None})
        self.board.shot_dir = str(self.tmp / "screens")
        self.board.jobs_dir = str(self.jobs.dir)
        self.board.monitor.history = lambda: []
        if getattr(self.board, "_summary_cache", None) is not None:
            self.board._summary_cache.clear()

        home_held = []
        summary_hits = {"n": 0}
        base = "http://%s:%d" % self.address
        try:
            with self._browser_page() as page:
                # Instrument setTimeout(15000) to verify zero duplicate 15s timers across visibility toggles
                page.add_init_script("""(() => {
                    window.__timers15k = 0;
                    const origSet = window.setTimeout;
                    const origClear = window.clearTimeout;
                    const active = new Set();
                    window.setTimeout = function(fn, ms, ...args) {
                        const id = origSet.call(window, function() { active.delete(id); return fn(); }, ms, ...args);
                        if (ms === 15000) { active.add(id); window.__timers15k = active.size; }
                        return id;
                    };
                    window.clearTimeout = function(id) {
                        active.delete(id);
                        window.__timers15k = active.size;
                        return origClear.call(window, id);
                    };
                    window.__active15k = () => active.size;
                })();""")

                def count_summary(route):
                    summary_hits["n"] += 1
                    route.continue_()

                # Hold /dash/api/home in-flight so it CANNOT resolve before we assert KPI paint!
                def hold_home(route):
                    home_held.append(route)

                page.route("**/dash/api/summary*", count_summary)
                page.route("**/dash/api/home", hold_home)
                page.goto(base + "/dash")
                # Top 4 KPI cards must paint immediately from /dash/api/summary even while /dash/api/home is pending
                page.wait_for_selector("#kpi-redteam-val .ov-ok", timeout=5000)
                self.assertTrue(home_held, "expected /dash/api/home to still be in-flight when summary KPIs painted")
                self.assertIn("已三签", page.text_content("#kpi-redteam-val"))
                self.assertIn("在线", page.text_content("#kpi-fleet-val"))
                self.assertEqual(summary_hits["n"], 1)

                # Simulate 2 foreground returns while /dash/api/home is STILL stalled:
                # clear KPI sentinel before dispatch, await response + renderSummary DOM paint + microtask flush
                # so summaryPolling is guaranteed cleared before the next trigger (0% CI flake).
                for expected_hits in (2, 3):
                    page.evaluate("() => { document.getElementById('kpi-redteam-val').textContent = ''; }")
                    with page.expect_response(lambda r: "/dash/api/summary" in r.url and r.status == 200, timeout=5000):
                        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
                    page.wait_for_selector("#kpi-redteam-val .ov-ok", timeout=5000)
                    page.evaluate("() => new Promise(r => setTimeout(r, 0))")
                    self.assertEqual(summary_hits["n"], expected_hits, "visibilitychange must refresh /summary while /home is pending")

                # Now fulfill /dash/api/home and confirm progressive completion + exactly 1 active 15s timer
                for route in home_held:
                    route.fulfill(json={
                        "now": time.time(), "steer": False, "questions": [], "reviews": [],
                        "tasks": [], "slots": [], "fleet_age_s": 0, "elsewhere": [], "agents": [],
                    })
                page.wait_for_selector("#live.ok", timeout=5000)
                page.wait_for_load_state("networkidle")
                self.assertEqual(page.evaluate("() => window.__active15k()"), 1, "expected exactly 1 active 15s timer (no timer leak)")
        finally:
            self._drain_caches()

    def test_summary_includes_local_remote_devices_and_live_truth_meeting_status(self):
        mdir = self.tmp / "meeting-live-flag"
        mdir.mkdir(parents=True)
        (mdir / "MEETING.html").write_text("<!doctype html><html><body>live</body></html>", encoding="utf-8")
        (mdir / "meeting-status.json").write_text(json.dumps({"live_truth": True}), encoding="utf-8")
        self.board.meeting_dir = str(mdir)
        self.board.goals = mock.Mock(list=lambda: [], harness_support=lambda: {"ok": False, "error": None})
        self.board.shot_dir = str(self.tmp / "screens")
        self.board.jobs_dir = str(self.jobs.dir)
        self.board.monitor.history = lambda: []
        # Simulate cold restart: local FleetState has NOT sampled USB devices yet (devices=[]),
        # while node_remote.Remote.devices() takes 350ms to probe 2 live local USB devices.
        self.board.monitor.snapshot = lambda: {
            "devices": [], "lock": {"status": "free"}, "age_s": None, "error": None,
        }
        probe_done = threading.Event()

        def slow_devices():
            time.sleep(0.35)
            probe_done.set()
            return {
                "devices": [
                    {"serial": "USBDEV001", "transport": "adb", "state": "device"},
                    {"serial": "USBDEV002", "transport": "hdc", "state": "device"},
                ]
            }

        # Attach a REAL SnapshotCache (production path, not Dash.__new__ uncached fallback)
        import dash_cache
        self.board._summary_cache = dash_cache.SnapshotCache("dash_summary", self.board._build_summary, ttl_s=30.0)
        self.board.remote = mock.Mock(devices=slow_devices)
        try:
            # 1) Cold /summary must NOT block on 350ms slow remote.devices() (<200ms)
            t0 = time.perf_counter()
            code, summary_cold = self.web("GET", "/summary")
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(code, 200)
            self.assertLess(dt_ms, 200.0, f"cold /summary blocked on slow remote.devices(): {dt_ms:.1f}ms")
            self.assertEqual(summary_cold["meeting"]["status"], "live", summary_cold["meeting"])

            # 2) Once single-flight background probe completes, sc.clear() evicts the cold snapshot so the
            #    VERY NEXT /summary immediately returns 2/2 (NOT stale 0->0->2 SWR!)
            self.assertTrue(probe_done.wait(timeout=3.0), "background remote.devices() probe did not finish")
            for _ in range(50):
                if getattr(self.board, "_remote_dev_cache", None) is not None and not getattr(self.board, "_remote_dev_inflight", True):
                    break
                time.sleep(0.01)
            t1 = time.perf_counter()
            code2, summary_warm = self.web("GET", "/summary")
            dt2_ms = (time.perf_counter() - t1) * 1000.0
            self.assertEqual(code2, 200)
            self.assertLess(dt2_ms, 200.0)
            fh = summary_warm["fleet_health"]
            self.assertEqual(fh["online_devices"], 2, fh)
            self.assertEqual(fh["total_devices"], 2, fh)

            # 3) Late worker finishing after close() must NOT mutate SnapshotCache generation
            gate = threading.Event()
            started = threading.Event()

            def late_devices():
                started.set()
                gate.wait(timeout=2.0)
                return {"devices": [{"serial": "USBDEV999", "transport": "adb", "state": "device"}]}

            self.board.remote = mock.Mock(devices=late_devices)
            self.board._remote_dev_cache = None
            self.board._local_remote_nonblocking(ttl_s=0.0)
            self.assertTrue(started.wait(timeout=2.0))
            gen_before = self.board._summary_cache._generation
            # Close with short timeout so close() marks _remote_dev_closed=True while late_devices is still blocked
            self.board.close(timeout=0.05)
            gen_after_close = self.board._summary_cache._generation
            gate.set()
            time.sleep(0.05)
            self.assertEqual(self.board._summary_cache._generation, gen_after_close, "late worker after close() must NOT call sc.clear()")
            self.assertEqual(gen_after_close, gen_before)
        finally:
            self._drain_caches()


if __name__ == "__main__":
    unittest.main()
