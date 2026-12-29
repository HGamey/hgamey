"""Leader and customer displays read the same authenticated evidence as the dashboard."""
import unittest

import test_core_flow_web_cli as core


class DisplayTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    request = core.CoreFlowTests.request
    web = core.CoreFlowTests.web
    _browser_page = core.CoreFlowTests._browser_page

    def test_command_model_requires_view_and_excludes_old_tours(self):
        for rid in ("review", "tour-abc123"):
            code, _ = self.web("POST", "/research-state/research/" + rid,
                               core.CoreFlowTests.write("create-" + rid, {"title": rid, "objective": "任务地图"}))
            self.assertEqual(code, 201)
        self.assertEqual(self.request("GET", "/dash/api/command", None, {})[0], 401)
        self.assertEqual(self.request("GET", "/dash/api/showcase", None, {})[0], 401)
        code, data = self.web("GET", "/command", steer=False)
        self.assertEqual(code, 200)
        self.assertEqual([r["id"] for r in data["research"]], ["review"])
        self.assertTrue(data["live"])

    def test_readonly_keyboard_and_channel_drill_without_loading_history(self):
        base = "http://%s:%d" % self.address
        errors, requests = [], []
        with self._browser_page() as page:
            page.set_default_timeout(10000)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("request", lambda r: requests.append(r.url))
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(base + "/dash")
            self.assertFalse(any(part in url for url in requests for part in
                                 ("/static/command", "/static/showcase", "/api/command", "/api/showcase")))
            page.goto(base + "/dash/showcase")
            page.wait_for_selector("[data-channel]")
            self.assertEqual(page.locator("[data-channel]").count(), 8)
            self.assertEqual(page.inner_text("#title"), "0 套已三签")
            page.click('[data-channel="2"]')
            self.assertIn("深度", page.inner_text("#channel-note"))
            page.click('[data-channel="3"]')
            self.assertIn("异环", page.inner_text("#channel-note"))
            page.keyboard.press("ArrowRight")
            self.assertTrue(page.url.endswith("#2"))
            page.keyboard.press("ArrowRight")
            self.assertNotIn("0 套全帧齐备", page.inner_text("#title"))
            page.keyboard.press("End")
            self.assertEqual(page.locator(".check-rule").count(), 13)
            self.assertEqual(page.get_attribute("#drill", "href"), "/dash/skills#rules")
            summary_reads = sum("/api/summary" in url for url in requests)
            page.click("#switch")
            page.wait_for_selector("body.command .check-rule")
            self.assertTrue(page.url.endswith("/dash/command#4"))
            self.assertEqual(sum("/api/summary" in url for url in requests), summary_reads)
            page.keyboard.press("Home")
            page.wait_for_selector("body.command [data-channel]")
            self.assertFalse(any("/api/command" in u or "/static/three" in u for u in requests))
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
            self.assertEqual(errors, [])
        self.board.close(timeout=5)
