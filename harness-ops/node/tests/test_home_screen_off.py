"""A sleeping phone stays labelled without loading a screenshot on the dashboard."""
import time
import types
import unittest
from unittest import mock

import test_core_flow_web_cli as core   # puts the node directory on sys.path
from test_phone_cleanup_shown import Monitor
from test_phone_warnings import device


class HomeScreenOffTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    _browser_page = core.CoreFlowTests._browser_page

    def test_a_phone_asleep_is_marked_without_a_picture(self):
        phones = [{**device("HN1", "HONOR", "AAP-AN00", 50, 33), "screen_on": False},
                  {**device("RM1", "REDMAGIC", "NX809J", 36, 40), "screen_on": True},
                  {**device("OP1", "OnePlus", "PLC110", 84, None)},
                  {**device("NO1", "OnePlus", "PKG110", 70, 30), "screen_on": False}]
        for serial in ("HN1", "RM1", "OP1"):
            (self.tmp / f"{serial}.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        self.board.monitor, self.board.shot_dir = Monitor(phones), str(self.tmp)
        self.board.goals = types.SimpleNamespace(list=lambda: [], harness_support=lambda: True)
        with self._browser_page() as page, mock.patch.object(self.board, "_elsewhere", return_value=[]):
            page.goto("http://%s:%d/dash" % self.address)
            page.wait_for_selector(".phone-card .phone-detail")
            cards = page.eval_on_selector_all(".phone-card", """cards => cards.map(c => [c.querySelector('.name').textContent,
                !!c.querySelector('img, .thumb'), c.querySelector('.asleep')?.innerText || ''])""")
            self.assertEqual(cards, [["HONOR Win (AAP-AN00 · Adreno 840)", False, "息屏"], ["REDMAGIC 11 Pro (NX809J · Adreno 840)", False, ""], ["OnePlus Ace 5 Ultra (PLC110 · Immortalis-G925)", False, ""],
                                     ["OnePlus Ace 5 (PKG110 · Adreno 750)", False, "息屏"]])


if __name__ == "__main__":
    unittest.main()
