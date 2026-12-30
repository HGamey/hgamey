"""On the 数据集 page a frame's four tiers sit side by side inside the table's own box at the usual computer widths
(1366 to 1920), with nothing to scroll sideways. Whole, each tier is as wide as its own pixels at one scale, so a bigger
tier reads bigger, and where the box is narrow they fold onto more lines at one scale still; as details they are four
equal tiles, two to a row where narrow. A whole tier opens at its original size when the index lists one. A game reads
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
  const box = document.querySelector('#ds-drawer'), outer = box.getBoundingClientRect();
  const tiles = [...document.querySelector('.ds-pair-frame .ds-pair-row').children].map(t => t.getBoundingClientRect());
  return {inside: tiles.every(t => t.left >= outer.left && t.right <= outer.right - 1), scrolled: box.scrollLeft,
          tops: tiles.map(t => Math.round(t.top)), widths: tiles.map(t => t.width)};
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

    def paired(self, preview_width=None, originals=(), detail_label=None):
        """Frames f1 and f2 at every tier, whole and as a detail; whole pictures at the tier's size or, like the
        center's previews, all at one smaller width; frames in originals also at their original size."""
        files = {}
        for i, (w, h) in enumerate(TIERS):
            for key in ("f1", "f2"):
                whole = (preview_width, round(preview_width * h / w)) if preview_width else (w, h)
                files[f"previews/{key}/{w}x{h}.tonemapped.png"] = png(whole, (40 + 60 * i, 140, 90))
                files[f"previews/{key}/{w}x{h}.tonemapped.detail.png"] = png((w // 10, h // 10), (40 + 60 * i, 140, 200))
                if key in originals:
                    files[f"previews/{key}/{w}x{h}.tonemapped.original.png"] = png((w, h), (40 + 60 * i, 160, 90))
        index = {"schema": "hgamey/dataset-previews@1", "files": [name[len("previews/"):] for name in files],
                 "frames": [{"key": key, "label": key, "detail": [0.4, 0.3, 0.1, 0.1]} for key in ("f1", "f2")]}
        if detail_label:
            index["detail"] = {"format": "png", "label": detail_label}
        files["previews/previews.json"] = json.dumps(index).encode()
        for rel, raw in files.items():
            path = Path(self.jobs.path("f1f1f1f1f1f1", "out", *rel.split("/")))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        self.jobs._write_meta("f1f1f1f1f1f1", {"id": "f1f1f1f1f1f1", "bin": "custom", "argv": ["publish"], "started": 1, "exit": 0})
        self.register("ds-four", {"game_id": "com.miHoYo.Yuanshen", "game_version": "7.2.0"},
                      [{"name": "previews", "kind": "job_output", "job_id": "f1f1f1f1f1f1", "path": "previews/previews.json"}])

    def test_four_tiers_fit_the_table_box_whole_at_their_own_widths_and_as_equal_details(self):
        self.paired()
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1366, "height": 900})
            page.goto("http://%s:%d/dash/datasets?status=all" % self.address)
            page.click('.ds-version[data-result="ds-four"] .ds-open')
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
                    if view == "整幅":
                        self.assert_one_scale(placed["widths"], (view, width, placed))
                        self.assertGreater(sum(placed["widths"]), 750, (view, width, placed))
                    else:
                        self.assertGreater(min(placed["widths"]), 180, (view, width, placed))
                page.set_viewport_size({"width": 760, "height": 900})
                placed = page.evaluate(PLACED)
                self.assertTrue(placed["inside"], (view, placed))
                if view == "整幅":
                    self.assertGreater(len(set(placed["tops"])), 1, (view, placed))
                    self.assert_one_scale(placed["widths"], (view, placed))
                else:
                    self.assertEqual(sorted(placed["tops"]).count(min(placed["tops"])), 2, (view, placed))
                    self.assertEqual(len(set(placed["tops"])), 2, (view, placed))
                page.set_viewport_size({"width": 1366, "height": 900})

    def assert_one_scale(self, widths, context):
        scales = [shown / w for shown, (w, _) in zip(widths, TIERS)]
        self.assertLess(max(scales) / min(scales), 1.01, context)

    def test_a_whole_tier_opens_at_its_original_size_one_picture_pixel_to_a_screen_pixel(self):
        self.paired(preview_width=120, originals=("f1",))
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1366, "height": 900})
            page.goto("http://%s:%d/dash/datasets?status=all" % self.address)
            page.click('.ds-version[data-result="ds-four"] .ds-open')
            page.wait_for_function("() => [...document.querySelectorAll('.ds-pairs .ds-pair-frame img')].length === 8 && [...document.querySelectorAll('.ds-pairs .ds-pair-frame img')].every(i => i.complete && i.naturalWidth > 0)")
            frames = page.locator(".ds-pairs .ds-pair-frame")
            self.assertEqual(page.locator(".ds-pairs h3").text_content(), "逐帧预览 · 2 帧")
            self.assertEqual(frames.nth(0).locator("figcaption").evaluate_all("e => e.map(f => [...f.querySelectorAll('span')].map(s => s.textContent).join(''))"),
                             [f"{h}p{w}×{h}" for w, h in TIERS], "originals add no tiers")
            self.assertEqual(page.locator(".ds-pairs .ds-pair-choice button").all_text_contents(), ["整幅", "细节"],
                             "originals add no channel")
            self.assertEqual(frames.nth(0).locator("img").evaluate_all("e => e.map(i => i.naturalWidth)"), [120] * 4,
                             "the page shows previews; an original is read only when opened")
            page.set_viewport_size({"width": 500, "height": 400})
            frames.nth(0).locator(".ds-pair-shot").nth(3).click()
            page.click("#zoom-toggle")
            page.wait_for_selector("#zoom[open] img.ds-original")
            shown = page.evaluate("""() => { const d = document.querySelector('#zoom .pixel-stage > div'), i = d.querySelector('img');
                return {alt: i.alt, natural: i.naturalWidth, width: i.getBoundingClientRect().width, scrolls: d.scrollWidth > d.clientWidth,
                        loading: i.classList.contains('ds-loading')}; }""")
            self.assertEqual(shown, {"alt": "previews/f1/589x266.tonemapped.original.png", "natural": 589, "width": 589,
                                     "scrolls": True, "loading": False})
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#zoom').open && !document.querySelector('#zoom img').className && !document.querySelector('#zoom img').style.width")
            frames.nth(1).locator(".ds-pair-shot").nth(3).click()
            page.wait_for_selector("#zoom[open]")
            self.assertEqual(page.evaluate("() => [document.querySelector('#zoom img').alt, document.querySelector('#zoom img').className]"),
                             ["previews/f2/589x266.tonemapped.png", ""], "without an original the preview opens")

    def test_the_details_say_how_their_region_was_chosen_when_the_index_does(self):
        self.paired(detail_label="各档差别最大的区域")
        with self._browser_page() as page:
            page.goto("http://%s:%d/dash/datasets?status=all" % self.address)
            page.click('.ds-version[data-result="ds-four"] .ds-open')
            page.wait_for_selector(".ds-pairs .ds-pair-frame img")
            self.assertFalse(page.is_visible(".ds-pair-note"), "整幅 shows no detail label")
            page.click('.ds-pairs .ds-pair-choice button:has-text("细节")')
            self.assertEqual(page.inner_text(".ds-pair-note"), "各档差别最大的区域")
            page.click('.ds-pairs .ds-pair-choice button:has-text("整幅")')
            self.assertFalse(page.is_visible(".ds-pair-note"))

    def test_a_game_reads_by_its_common_name_not_by_a_registered_installs_title(self):
        self.register("ds-retail", {"game_id": "com.miHoYo.Yuanshen", "game_version": "7.2.0"})
        self.register("ds-sequence", {"game_id": "genshin"})
        with self._browser_page() as page:
            page.route(re.compile(r".*/dash/api/games(\?.*)?$"), lambda route: route.fulfill(json={"schema_version": 1, "items": [PILOT]}))
            page.set_viewport_size({"width": 1400, "height": 900})
            page.goto("http://%s:%d/dash/datasets?status=all" % self.address)
            page.wait_for_selector('.ds-version[data-result="ds-sequence"]')
            self.assertEqual(page.locator(".ds-banner h2").inner_text(), "原神")
            self.assertNotIn("私服", page.inner_text("main"))
            for rid in ("ds-retail", "ds-sequence"):
                page.click(f'[data-result="{rid}"] .ds-open')
                self.assertEqual(page.locator(".ds-purpose").inner_text(), "原神画面，真实配对，66 帧")
                page.keyboard.press("Escape")


if __name__ == "__main__":
    unittest.main()
