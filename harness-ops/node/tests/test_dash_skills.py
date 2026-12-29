"""The simulator is read-only. Jobs use the selected phone and the center's exact recipe."""
import collections
import unittest
from unittest import mock

import test_all_phones as fleet
import test_core_flow_web_cli as core
import skills_gates


class SkillPageTests(unittest.TestCase):
    setUp = fleet.AllPhonesTests.setUp
    fixture = fleet.AllPhonesTests.fixture
    _browser_page = fleet.AllPhonesTests._browser_page
    request = fleet.AllPhonesTests.request
    cli = fleet.AllPhonesTests.cli
    web = core.CoreFlowTests.web

    def test_skill_and_gate_use_the_same_server_percentage_at_rounding_boundary(self):
        self.fixture()
        data = self.web("GET", "/skills-gates", steer=False)[1]
        for skill in data["skills"]:
            skill["telemetry"] = {"gate_pass": 1, "gate_fail": 15,
                                  "gate_pass_rate": 0.0625, "gate_pass_pct": 6.2}
        data["gates"][0]["stats"] = {"pass": 1, "fail": 15, "skip": 0, "evaluated": 16,
                                     "pass_rate": 0.0625, "pass_pct": 6.2}
        with self._browser_page() as page:
            page.route("**/api/skills-gates?*", lambda route: route.fulfill(json=data))
            page.goto("http://%s:%d/dash/skills" % self.address)
            page.wait_for_selector("#matched .skill-branch")
            self.assertIn("关联门禁通过率 6.2%", page.text_content("#matched"))
            self.assertIn("6.2% 通过 · 1/16", page.text_content("#gate-list"))
            for skill in data["skills"]:
                skill["telemetry"] = {"gate_pass": 1, "gate_fail": 3, "gate_pass_rate": 0.25}
            page.reload()
            page.wait_for_selector("#matched .skill-branch")
            self.assertIn("关联门禁通过率 25.0%", page.text_content("#matched"))

    def test_simulation_and_human_only_recipe_with_receipt(self):
        self.fixture()
        report = fleet.snapshot("office", "Linux", "95f55e5c72ae", "RM1", "REDMAGIC", "NX809J", "Android 16")
        report["fleet"]["devices"][0]["installed_games"] = ["com.miHoYo.Yuanshen", "com.hottagames.yh.laohu"]
        self.jobs.directory.report(fleet.BLUE, report)
        self.board.fails = collections.defaultdict(list)
        self.board._lan_plain = True
        errors, sent = [], []
        self.assertEqual(self.web("POST", "/research-state/research/guidance",
                                  core.CoreFlowTests.write("guidance-fixture", {"title": "采集", "objective": "动态画面"}))[0], 201)
        data = self.web("GET", "/skills-gates", steer=False)[1]
        self.assertGreaterEqual(sum(len(s["review_points"]) for s in data["skills"]), 20)

        # Exercise the real template and matching service for two local mirror states.
        supported = set()
        mirror = mock.patch.object(skills_gates.SkillsGatesService, "_experiments_snapshot",
                                   return_value=("a" * 40, True, {"dataset/gi_replay.py"}, supported))
        mirror.start()
        self.addCleanup(mirror.stop)

        def send(route):
            sent.append(route.request.post_data_json)
            route.fulfill(json={"id": "abc123abcdef", "capture_mode": "human_only",
                                "controls": {"pause_supported": True}})

        with self._browser_page() as page:
            page.set_default_timeout(8000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/jobs/abc123abcdef/pause", lambda route: route.fulfill(
                json={"job_id": "abc123abcdef", "paused": True, "state": "queued"}))
            page.route("**/jobs/abc123abcdef/resume", lambda route: route.fulfill(
                json={"job_id": "abc123abcdef", "paused": False, "state": "queued"}))
            page.route("**/api/gray-layers", lambda route: route.fulfill(
                json={"items": [{"layer_id": "test-vulkan", "api": "vulkan", "blob_present": True}]}))
            page.route("**/api/jobs", send)
            reads = []
            page.on("request", lambda req: reads.append(req.url) if "/api/skills-gates" in req.url else None)
            page.goto("http://%s:%d/dash/skills" % self.address)
            page.wait_for_selector("#matched .skill-branch")
            page.wait_for_selector("#routes path", state="attached")
            self.assertEqual(page.locator("#matched .skill-branch").count(), page.locator("#routes path").count())
            self.assertIn("交付必检 · 三签锁", page.inner_text("#gate-list .always"))
            self.assertEqual(page.inner_text("#gate-list").count("硬门禁 · 强制启用"), 3)
            for name in ("空间围栏", "8通道标注"):
                self.assertIn(name, page.inner_text("#gate-list"))
            self.assertNotRegex(page.inner_text("#rules") + page.inner_text("#cycle"), r"#(143|144|258)\b")
            self.assertNotIn("人工", page.inner_text("#matched"))
            self.assertNotIn("调优", page.inner_text("#matched"))
            self.assertNotIn("真人", page.inner_text("#matched"))
            page.click('label:has(input[value="mode:human-only"])')
            page.wait_for_selector('#matched summary:has-text("真人")')
            self.assertGreaterEqual(page.locator("#gate-list article").count(), 13)
            page.click('label:has(input[value="game:yh"])')
            page.wait_for_selector('#match-status:has-text("异环")')
            self.assertNotIn("原神", page.inner_text("#matched"))
            self.assertEqual(len(reads), 1)
            self.assertNotIn("离线", page.inner_text("#device"))
            page.wait_for_selector('#device option:nth-child(2)', state='attached')
            page.select_option("#device", fleet.BLUE + "/RM1")
            self.assertTrue(page.locator('#recipe option[value="roco-android-gles-ue4"]').evaluate("option => option.disabled"))
            page.select_option("#recipe", "yh-vulkan-ue5")
            manual = page.locator("input[value=human_only]")
            self.assertTrue(manual.is_disabled())
            page.select_option("#recipe", "gi-android-vulkan")
            self.assertTrue(manual.is_disabled())
            self.assertIn("可能自动点击", page.inner_text("#mode-note"))
            supported.add("dataset/gi_replay.py")
            page.reload()
            page.wait_for_selector('#device option:nth-child(2)', state='attached')
            page.select_option("#device", fleet.BLUE + "/RM1")
            page.select_option("#recipe", "gi-android-vulkan")
            manual.check()
            page.select_option("#layer", "test-vulkan")
            page.fill("#scene", "郊外")
            page.wait_for_selector("#plan strong")
            self.assertTrue(page.is_disabled("#launch"))
            page.fill("#password", core.STEER)
            page.click("#access-action")
            page.wait_for_selector("#launch:enabled")
            self.assertFalse(sent)
            page.click("#launch")
            page.wait_for_selector("#pause:enabled")
            self.assertEqual(len(sent), 1)
            spec = sent[0]
            self.assertEqual(spec["capture_mode"], "human_only")
            self.assertEqual(spec["device_ref"], fleet.BLUE + "/RM1")
            self.assertEqual(spec["experiment"]["commit"], "a" * 40)
            self.assertIn("mode:human-only", spec["skill_tags"])
            self.assertIn("--human-play", spec["argv"])
            self.assertIn("--manual-entry", spec["argv"])
            self.assertNotIn("--burst-pan", spec["argv"])
            self.assertIn("@serial", spec["argv"])
            self.assertTrue(page.is_disabled("#launch"))
            page.click("#pause")
            page.wait_for_selector('#job-state:has-text("已暂停排队")')
            page.click("#resume")
            page.wait_for_selector('#job-state:has-text("已恢复排队")')
            page.click("#guidance summary")
            page.select_option("#research", "guidance")
            page.fill("#note", "先检查低视差片段")
            page.click("#send-note")
            page.wait_for_selector('#note-state:has-text("留言已记录")')
            notes = self.web("GET", "/research-state/note?research_id=guidance&limit=10")[1]
            self.assertEqual(notes["items"][0]["text"], "先检查低视差片段")
            self.assertEqual(errors, [])
