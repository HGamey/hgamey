"""The 结构 page: the center, the computers that joined it, their phones and the agents, drawn by network zone from the
same APIs the other pages read. Cards and zones can be moved; only what is running is marked as running."""
import http.client
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import test_core_flow_web_cli as core
import node_agents
from fleet_fixture_helpers import BLUE, CHENGDU, setup_multi_node_fixture, snapshot


class StructurePageTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    _browser_page = core.CoreFlowTests._browser_page
    request = core.CoreFlowTests.request
    cli = core.CoreFlowTests.cli

    fixture = setup_multi_node_fixture

    def open(self, page, width):
        self.jobs.fleet.snapshot.return_value["lock"] = {"status": "free"}
        # The diagnostics section on /fleet reads a local snapshot as well.
        page.route("**/dash/api/fleet?*", lambda route: route.fulfill(json=core.NoDevices().snapshot()))
        def running(route):   # the fixture's job by agent-a, shown as running on the blue computer's phone
            response = route.fetch()
            listed = response.json()
            for job in listed["items"]:
                if job["id"] == self.jid:
                    job.update(state="running", phase="running", execution_node_id=BLUE, queue={"state": "claimed"},
                               device_binding={"schema": "phonefarm/device-binding@1", "registry_revision": 1, "device_id": "RM1", "serial": "RM1"})
            route.fulfill(response=response, json=listed)
        page.route("**/dash/api/jobs?*", running)
        page.set_viewport_size({"width": width, "height": 900})
        self.assertEqual(page.goto("http://%s:%d/dash/structure" % self.address).status, 200)
        page.wait_for_selector(".st-card")

    def boxes(self, page, selector):
        return page.eval_on_selector_all(selector, """items => Object.fromEntries(items.map(item => {
            const r = item.getBoundingClientRect();
            return [item.dataset.id || item.dataset.zone || item.getAttribute('class'), [r.left, r.top, r.right, r.bottom]];
        }))""")

    def test_first_paint_uses_one_snapshot_and_separates_retired_nodes(self):
        self.fixture()
        requests = []

        def retired(route):
            data = route.fetch().json()
            for entry in data["items"]:
                entry["retired"] = entry["node_id"] == CHENGDU
            route.fulfill(json=data)

        with self._browser_page() as page:
            page.on("request", lambda r: requests.append(urlsplit(r.url)))
            page.route("**/api/nodes", retired)
            self.open(page, 1440)
            page.wait_for_selector("#refresh-fleet:enabled")
            for path in ("/nodes", "/node/devices", "/fleet"):
                self.assertEqual(sum(r.path == "/dash/api" + path for r in requests), 1, path)
            query = next(parse_qs(r.query) for r in requests if r.path == "/dash/api/fleet")
            self.assertEqual(query.get("cached"), ["1"])
            self.assertNotIn("wait", query)
            self.assertIn("1 台", page.inner_text("#retired-nodes summary"))
            self.assertEqual(page.locator(f'.st-node[data-id="n:{CHENGDU}"]').count(), 0)
            self.assertIn("2 个节点", page.inner_text("#facts"))
            self.assertIn("只读预览", page.inner_text("#fleet-access-note"))

    def test_temporary_read_failure_keeps_devices_and_retries_the_missing_data(self):
        self.fixture()
        with self._browser_page() as page:
            page.route("**/api/phone-work", lambda r: r.fulfill(status=500, json={"error": "Failed to fetch"}))
            self.open(page, 1440)
            notice = page.locator("#all-phones-message")
            self.assertIn("手机占用", notice.inner_text())
            self.assertNotIn("Failed to fetch", notice.inner_text())
            self.assertTrue(page.is_visible(".st-phone"))
            page.click("[data-layout-choice=list]")
            self.assertIn("占用待核实", page.inner_text("#all-phones-list"))
            page.unroute("**/api/phone-work")
            notice.locator("button").click()
            notice.wait_for(state="hidden")
            self.assertTrue(page.is_enabled("#refresh-fleet"))

    def test_fleet_map_assets_do_not_wake_background_sampling(self):
        for name in ("structure.js", "structure.css", "fleet-phones.js", "phone-state.js", "game-names.js"):
            with self.subTest(name=name):
                connection = http.client.HTTPConnection(*self.address, timeout=10)
                try:
                    connection.request("GET", "/dash/static/" + name, headers={"Cookie": self.view_cookie})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.read())
                finally:
                    connection.close()
                self.assertEqual(self.board.last_view, 0)
                self.assertFalse(self.board.wake.is_set())

    def test_cards_sit_in_their_zones_and_only_running_things_are_marked(self):
        self.fixture()
        with self._browser_page() as page:
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            self.open(page, 1280)
            self.assertEqual(page.get_attribute('.shell-tab[data-tab="device"]', "aria-current"), "page")
            # The Chengdu computer is offline, and so are its phone and the center's HUAWEI (not in its reading).
            self.assertEqual(page.text_content("#facts"), "3 个节点（1 个离线） · 4 台手机（2 台离线） · 2 个 Agent · 3 个网络区域 · 1 个作业在运行")
            # The center's zone comes first (here the one without a tag); 公网 is a zone of its own, not a city's.
            labels = page.eval_on_selector_all(".st-zone-label", "items => items.map(item => item.textContent)")
            self.assertEqual(labels, ["未分区1 个节点 · 2 台手机", "成都公网1 个节点 · 1 台手机", "公网1 个 Agent",
                                      "华为蓝区1 个节点 · 1 台手机 · 1 个 Agent"])
            center = "n:" + self.node_id
            # The disabled registration is not drawn.
            members = {"未分区": [center, f"p:{self.node_id}/HONOR", f"p:{self.node_id}/HUAWEI"], "成都公网": ["n:" + CHENGDU, f"p:{CHENGDU}/OP1"],
                       "公网": ["a:agent-b"], "华为蓝区": ["n:" + BLUE, f"p:{BLUE}/RM1", "a:agent-a"]}
            cards, zones = self.boxes(page, ".st-card"), self.boxes(page, ".st-zone")
            self.assertEqual(sorted(cards), sorted(sum(members.values(), [])))
            for name, ids in members.items():
                zone = zones[name]
                for card in ids:
                    x1, y1, x2, y2 = cards[card]
                    self.assertTrue(zone[0] < x1 and zone[1] < y1 and x2 < zone[2] and y2 < zone[3], (name, card, cards[card], zone))
            self.assertFalse(any(self.overlap(a, b) for a in cards.values() for b in cards.values() if a is not b))
            # Zones never overlap; a zone of agents alone takes the free agent column beside the center's zone.
            self.assertFalse(any(self.overlap(a, b) for a in zones.values() for b in zones.values() if a is not b))
            self.assertEqual(zones["公网"][1], zones["未分区"][1])

            classes = dict(page.eval_on_selector_all(".st-card", "cs => cs.map(c => [c.dataset.id, c.className])"))
            running = {card for card, name in classes.items() if "is-running" in name}
            self.assertEqual(running, {"a:agent-a", "n:" + BLUE, f"p:{BLUE}/RM1"})
            self.assertEqual({card for card, name in classes.items() if "is-off" in name}, {"n:" + CHENGDU, f"p:{CHENGDU}/OP1", f"p:{self.node_id}/HUAWEI"})
            self.assertEqual(page.eval_on_selector_all(".st-link.is-running", "ls => ls.length"), 3)
            self.assertEqual(page.eval_on_selector_all(".st-packet", "ps => ps.length"), 3)
            self.assertEqual(page.eval_on_selector_all(".st-link.is-off", "ls => ls.length"), 3)
            self.assertIn("从节点", page.text_content(f'[data-id="n:{BLUE}"]'))
            self.assertIn("thinkcentre", page.text_content(f'[data-id="n:{BLUE}"]'))
            self.assertIn("离线 · 最后在线", page.text_content(f'[data-id="n:{CHENGDU}"]'))
            self.assertIn("主节点", page.text_content(f'[data-id="{center}"]'))
            self.assertEqual(page.text_content(f'[data-id="p:{BLUE}/RM1"] .st-line'), "Android 16 · root · adb")
            self.assertEqual(page.text_content('[data-id="a:agent-a"] .st-line'), "glm · 运行 1 个作业")
            # Online is what the center sees. A computer whose link is down has offline phones, whatever its own last
            # snapshot said. On a linked computer the newest reading decides: a phone in it is shown as usual, with the
            # reading's age when it is old; a phone not in it is offline.
            note = lambda card: page.eval_on_selector(f'[data-id="{card}"]', "c => c.querySelector('.st-note')?.textContent || ''")
            self.assertEqual(note(f"p:{CHENGDU}/OP1"), "离线")
            self.assertEqual(note(f"p:{self.node_id}/HONOR"), "读数 5 小时前")
            self.assertEqual(page.text_content(f'[data-id="p:{self.node_id}/HONOR"] .st-line'), "Android 16 · 无 root · adb")
            self.assertEqual(note(f"p:{self.node_id}/HUAWEI"), "离线")
            self.assertEqual(page.text_content(f'[data-id="p:{self.node_id}/HUAWEI"] .st-line'), "暂无读数")
            self.assertEqual(note(f"p:{BLUE}/RM1"), "")
            self.assertEqual(errors, [])

    def test_a_moved_card_or_zone_stays_where_it_was_put_until_relaid(self):
        self.fixture()
        with self._browser_page() as page:
            self.open(page, 1280)
            card = f'[data-id="n:{BLUE}"]'
            trunk = "#links-busy path.is-trunk"
            before, path = self.boxes(page, ".st-card")["n:" + BLUE], page.get_attribute(trunk, "d")
            self.assertTrue(page.is_disabled("#relayout"))
            page.mouse.move(before[0] + 40, before[1] + 20)
            page.mouse.down()
            page.mouse.move(before[0] + 100, before[1] + 60, steps=4)
            page.mouse.move(before[0] + 160, before[1] + 100, steps=4)
            page.mouse.up()
            after = self.boxes(page, ".st-card")["n:" + BLUE]
            self.assertAlmostEqual(after[0] - before[0], 120, delta=1.5)
            self.assertAlmostEqual(after[1] - before[1], 80, delta=1.5)
            self.assertNotEqual(page.get_attribute(trunk, "d"), path)
            zone = self.boxes(page, ".st-zone")["华为蓝区"]
            self.assertTrue(zone[0] < after[0] and after[2] < zone[2] and after[3] < zone[3])   # the zone follows its card
            self.assertTrue(page.is_enabled("#relayout"))

            page.reload()
            page.wait_for_selector(card)
            kept = self.boxes(page, ".st-card")["n:" + BLUE]
            self.assertEqual([round(v) for v in kept], [round(v) for v in after])

            # A focused card moves with the arrow keys; Shift moves it further.
            page.focus(card)
            page.keyboard.press("ArrowLeft")
            page.keyboard.press("Shift+ArrowUp")
            scale = page.evaluate("() => document.getElementById('world').getBoundingClientRect().width / document.getElementById('world').offsetWidth")
            keyed = self.boxes(page, ".st-card")["n:" + BLUE]
            self.assertAlmostEqual(keyed[0] - kept[0], -8 * scale, delta=1)
            self.assertAlmostEqual(keyed[1] - kept[1], -40 * scale, delta=1)

            # Dragging a zone's label moves everything in it together.
            label = self.boxes(page, ".st-zone-label")["成都公网"]
            members = [f"n:{CHENGDU}", f"p:{CHENGDU}/OP1"]
            start = self.boxes(page, ".st-card")
            page.mouse.move(label[0] + 10, label[1] + 8)
            page.mouse.down()
            page.mouse.move(label[0] - 20, label[1] + 38, steps=5)
            page.mouse.up()
            moved = self.boxes(page, ".st-card")
            for member in members:
                self.assertAlmostEqual(moved[member][0] - start[member][0], -30, delta=1.5)
                self.assertAlmostEqual(moved[member][1] - start[member][1], 30, delta=1.5)
            self.assertEqual(moved["a:agent-b"], start["a:agent-b"])

            page.click("#relayout")
            self.assertEqual([round(v) for v in self.boxes(page, ".st-card")["n:" + BLUE]], [round(v) for v in before])
            self.assertTrue(page.is_disabled("#relayout"))
            page.reload()
            page.wait_for_selector(card)
            self.assertEqual([round(v) for v in self.boxes(page, ".st-card")["n:" + BLUE]], [round(v) for v in before])

    def test_games_and_schedule_link_survive_view_changes_and_archived_agents_fold(self):
        self.fixture()
        report = snapshot("thinkcentre", "Linux", "95f55e5c72ae", "RM1", "REDMAGIC", "NX809J", "Android 16")
        report["fleet"]["devices"][0]["installed_games"] = ["com.miHoYo.Yuanshen", "com.hottagames.yh.laohu"]
        self.jobs.directory.report(BLUE, report)
        with mock.patch.object(node_agents.time, "time", return_value=time.time() - 4 * 86400):
            self.assertEqual(self.cli("POST", "/agents", {"name": "idle-agent"})[0], 201)
        with self._browser_page() as page:
            self.open(page, 1440)
            self.assertEqual(urlsplit(page.url).path, "/dash/fleet")
            archive = '[data-id="a:idle-agent"]'
            self.assertEqual(page.locator(archive).count(), 0)
            page.click("#archived-agents")
            page.wait_for_selector(archive)
            page.click("#archived-agents")
            page.wait_for_selector(archive, state="detached")
            page.click("[data-layout-choice=list]")
            self.assertEqual(page.locator(".phone-list .phone-row").count(), 4)
            page.click("[data-layout-choice=tree]")
            self.assertEqual(page.get_attribute("[data-layout-choice=tree]", "aria-pressed"), "true")
            card = f'[data-id="p:{BLUE}/RM1"]'
            self.assertIn("已装 · 原神、异环", page.inner_text(card))
            self.assertEqual(page.locator(".st-phone:is(.is-off,.is-old) .phone-use a").count(), 0)
            link = card + " .phone-use a"
            page.focus(link)
            page.keyboard.press("ArrowDown")
            self.assertTrue(page.is_disabled("#relayout"))
            page.emulate_media(reduced_motion="reduce")
            self.assertTrue(page.locator(".st-packet").first.is_hidden())
            page.click(link)
            page.wait_for_url("**/dash/skills?**#schedule")
            query = parse_qs(urlsplit(page.url).query)
            self.assertEqual(query["phone"], [BLUE + "/RM1"])
            self.assertEqual(query["expected_node_id"], [self.node_id])

    def test_on_a_phone_every_card_fits_the_screen_without_overlap(self):
        """390 wide, and 250 (narrower than the narrow layout itself, which then scales down)."""
        self.fixture()
        with self._browser_page() as page:
            errors = []
            page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
            for width in (390, 250):
                self.open(page, width)
                self.assertEqual(page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"), 0)
                stage = page.eval_on_selector("#stage", "s => { const b = s.getBoundingClientRect(); return [b.left, b.top, b.right, b.bottom]; }")
                cards = self.boxes(page, ".st-card")
                for card, (x1, y1, x2, y2) in cards.items():
                    self.assertTrue(stage[0] < x1 and x2 < stage[2] and stage[1] < y1 and y2 < stage[3], (width, card, stage))
                self.assertFalse(any(self.overlap(a, b) for a in cards.values() for b in cards.values() if a is not b))
                # Zones are stacked, each holding its own cards: top to bottom, the order of the zone labels.
                tops = [cards[card][1] for card in ("n:" + self.node_id, "n:" + CHENGDU, "n:" + BLUE)]
                self.assertEqual(tops, sorted(tops))
                page.unroute("**/dash/api/jobs?*")
            # A window resized to nothing (as a full-page screenshot does for a moment) draws nothing invalid.
            page.set_viewport_size({"width": 1, "height": 900})
            page.wait_for_timeout(200)
            page.set_viewport_size({"width": 390, "height": 900})
            page.wait_for_timeout(200)
            self.assertEqual(errors, [])

    @staticmethod
    def overlap(a, b):
        return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


if __name__ == "__main__":
    unittest.main()
