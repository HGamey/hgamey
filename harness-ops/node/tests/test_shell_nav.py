"""The top bar keeps four minimal tabs: 总览 (/dash), 手机 (/dash/fleet), 数据 (/dash/datasets), 任务 (/dash/jobs).
Secondary delivery/research pages and engineering tools sit under 更多, with retired dead pages removed."""
import unittest

import test_core_flow_web_cli as core   # puts the node directory on sys.path

TABS = ["总览", "手机", "数据", "任务"]


class ShellNavTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    _browser_page = core.CoreFlowTests._browser_page
    request, cli = core.CoreFlowTests.request, core.CoreFlowTests.cli

    def menu(self, page):
        return page.eval_on_selector_all("#shell-more-menu li", """items => {
            const groups = {}; let group = null;
            for (const item of items) { if (item.classList.contains('shell-menu-label')) groups[group = item.textContent] = []; else groups[group].push(item.textContent); }
            return groups; }""")

    def test_four_tabs_and_the_rest_under_more(self):
        base = "http://%s:%d" % self.address
        with self._browser_page() as page:
            for width in (1280, 390):
                page.set_viewport_size({"width": width, "height": 800})
                page.goto(base + "/dash/fleet")
                page.wait_for_selector(".shell-tabs .shell-tab")
                self.assertEqual(page.eval_on_selector_all(".shell-tabs .shell-tab", "e => e.map(a => a.textContent)"), TABS, width)
                groups = self.menu(page)
                self.assertEqual(groups["交付与研究"][:2], ["复盘汇报", "要求对照"], width)
                self.assertIn("环境诊断", groups["工具"], width)
            for path, tab_key in (("/dash/jobs", "jobs"), ("/dash/datasets", "datasets"), ("/dash/fleet", "device")):
                self.assertEqual(page.goto(base + path).status, 200)
                page.wait_for_selector(f'.shell-tabs [data-tab="{tab_key}"][aria-current="page"]')
                self.assertIsNone(page.get_attribute(".shell-more-btn", "aria-current"))
            for path, name in (("/dash/requirements", "要求对照"), ("/dash/research", "研究与报告")):
                self.assertEqual(page.goto(base + path).status, 200)
                page.wait_for_selector(".shell-more-btn")
                self.assertEqual((page.text_content(".shell-more-btn"), page.get_attribute(".shell-more-btn", "aria-current")), (name, "page"))
                self.assertEqual(page.get_attribute(f'#shell-more-menu a:text-is("{name}")', "aria-current"), "page")
                self.assertEqual(page.eval_on_selector_all(".shell-tabs [aria-current]", "e => e.length"), 0)


if __name__ == "__main__":
    unittest.main()
