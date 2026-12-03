"""On the 数据集 page a frame's four tiers sit side by side inside the table's own box at the usual computer widths
(1366 to 1920), whole and as details, with nothing to scroll sideways; where the box is narrow, two to a row. A game reads
by its common name, not by the title the center registered for one install of it, and the short game ID genshin reads
原神. All pictures here are synthetic."""
import io
import json
import re
import unittest
from pathlib import Path

from PIL import Image

import test_core_flow_web_cli as core   # puts the node directory on sys.path

TIERS = [(221, 100), (295, 133), (442, 200), (589, 266)]
# What the center registered for one prepared install of the game: its title is not the game's name.
PILOT = {"game_id": "gi-pilot", "title": "原神 4.0.0 国服官方安卓包（私服试点）", "revision": 1,
         "manifest": {"title": "原神 4.0.0 国服官方安卓包（私服试点）", "application": {"package": "com.miHoYo.Yuanshen"}}}
# Every tile of the first frame inside the box the table scrolls in, and the tops they sit at.
PLACED = """() => {
  const box = document.querySelector('.ds-scroll'), outer = box.getBoundingClientRect();
  const tiles = [...document.querySelector('.ds-pair-frame .ds-pair-row').children].map(t => t.getBoundingClientRect());
  return {inside: tiles.every(t => t.left >= outer.left && t.right <= outer.right - 1), scrolled: box.scrollLeft,
          tops: tiles.map(t => Math.round(t.top)), widths: tiles.map(t => Math.round(t.width))};
}"""


def png(size, colour):
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, "PNG")
    return buffer.getvalue()


class DatasetPairsFitTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    _browser_page = core.CoreFlowTests._browser_page
    request, cli = core.CoreFlowTests.request, core.CoreFlowTests.cli

    def register(self, rid, labels, sources=()):
        self.assertEqual(self.cli("POST", "/results", {"schema": "phonefarm/result@1", "result_id": rid, "title": rid,
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["fixture"], "labels": labels, "sources": list(sources),
            "dataset": {"name": rid, "version": "v1", "pairing": "real", "capture_method": "rerender", "frames": 66,
                        "scenes": 4, "splits": None, "size_bytes": 1000, "location": None}})[0], 201)

    def paired(self):
        files = {}
        for i, (w, h) in enumerate(TIERS):
            for key in ("f1", "f2"):
                files[f"previews/{key}/{w}x{h}.tonemapped.png"] = png((w, h), (40 + 60 * i, 140, 90))
                files[f"previews/{key}/{w}x{h}.tonemapped.detail.png"] = png((w // 10, h // 10), (40 + 60 * i, 140, 200))
        index = {"schema": "hgamey/dataset-previews@1", "files": [name[len("previews/"):] for name in files],
                 "frames": [{"key": key, "label": key, "detail": [0.4, 0.3, 0.1, 0.1]} for key in ("f1", "f2")]}
        files["previews/previews.json"] = json.dumps(index).encode()
        for rel, raw in files.items():
            path = Path(self.jobs.path("f1f1f1f1f1f1", "out", *rel.split("/")))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        self.jobs._write_meta("f1f1f1f1f1f1", {"id": "f1f1f1f1f1f1", "bin": "custom", "argv": ["publish"], "started": 1, "exit": 0})
        self.register("ds-four", {"game_id": "com.miHoYo.Yuanshen", "game_version": "7.2.0"},
                      [{"name": "previews", "kind": "job_output", "job_id": "f1f1f1f1f1f1", "path": "previews/previews.json"}])

    def test_four_tiers_fit_the_table_box_whole_and_as_details_and_fold_to_two_where_narrow(self):
        self.paired()
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1366, "height": 900})
            page.goto("http://%s:%d/dash/datasets" % self.address)
            page.click('tr[data-result="ds-four"]')
            loaded = "() => [...document.querySelectorAll('.ds-pairs .ds-pair-frame img')].length === 8 && [...document.querySelectorAll('.ds-pairs .ds-pair-frame img')].every(i => i.complete && i.naturalWidth > 0)"
            page.wait_for_function(loaded)
            for view in ("整幅", "细节"):
                if view == "细节":
                    page.click('.ds-pairs .ds-pair-choice button:has-text("细节")')
                    page.wait_for_function("() => document.querySelectorAll('.ds-pairs img.ds-pixels').length === 8")
                    page.wait_for_function(loaded)
                for width in (1366, 1600, 1920):
                    page.set_viewport_size({"width": width, "height": 900})
                    placed = page.evaluate(PLACED)
                    self.assertTrue(placed["inside"], (view, width, placed))
                    self.assertEqual((len(set(placed["tops"])), placed["scrolled"]), (1, 0), (view, width, placed))
                    self.assertGreater(min(placed["widths"]), 260, (view, width, placed))
                page.set_viewport_size({"width": 760, "height": 900})
                placed = page.evaluate(PLACED)
                self.assertTrue(placed["inside"], (view, placed))
                self.assertEqual(sorted(placed["tops"]).count(min(placed["tops"])), 2, (view, placed))
                self.assertEqual(len(set(placed["tops"])), 2, (view, placed))
                page.set_viewport_size({"width": 1366, "height": 900})

    def test_a_game_reads_by_its_common_name_not_by_a_registered_installs_title(self):
        self.register("ds-retail", {"game_id": "com.miHoYo.Yuanshen", "game_version": "7.2.0"})
        self.register("ds-sequence", {"game_id": "genshin"})
        with self._browser_page() as page:
            page.route(re.compile(r".*/dash/api/games(\?.*)?$"), lambda route: route.fulfill(json={"schema_version": 1, "items": [PILOT]}))
            page.set_viewport_size({"width": 1400, "height": 900})
            page.goto("http://%s:%d/dash/datasets" % self.address)
            page.wait_for_selector('tr[data-result="ds-sequence"]')
            self.assertEqual(page.inner_text('tr[data-result="ds-retail"] td:nth-child(3)'), "原神")
            self.assertEqual(page.inner_text('tr[data-result="ds-sequence"] td:nth-child(3)'), "原神")
            self.assertNotIn("私服", page.inner_text("main"))
            self.assertEqual(page.locator(".ds-purpose").all_text_contents(), ["原神画面，真实配对，66 帧"] * 2)


if __name__ == "__main__":
    unittest.main()
