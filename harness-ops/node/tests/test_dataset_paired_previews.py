"""A multi-tier dataset whose pictures are named <frame>/<W>x<H>.<channel>[.detail].<ext> opens on the 数据集 page as
frames: each frame's tiers side by side, one channel at a time, whole or as one detail region in each tier's own pixels.
The pictures may be registered sources or listed in a previews.json index, beside it or as job:<job>:<path>. Pictures
named otherwise keep the plain grid. All pictures here are synthetic."""
import io
import json
import unittest
from pathlib import Path

from PIL import Image

import test_core_flow_web_cli as core   # puts the node directory on sys.path

TIERS = [(160, 72), (240, 108), (320, 144)]
DETAIL = {160: (8, 6), 240: (12, 9), 320: (16, 12)}
CHANNELS = ["tonemapped", "depth"]


def png(size, colour):
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, "PNG")
    return buffer.getvalue()


def pictures(key, prefix=""):
    files = {}
    for i, (w, h) in enumerate(TIERS):
        for j, channel in enumerate(CHANNELS):
            files[f"{prefix}frames/{key}/{w}x{h}.{channel}.png"] = png((w, h), (40 + 80 * i, 120 * j, 90))
            files[f"{prefix}frames/{key}/{w}x{h}.{channel}.detail.png"] = png(DETAIL[w], (40 + 80 * i, 120 * j, 200))
    return files


class DatasetPairedPreviewTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    _browser_page = core.CoreFlowTests._browser_page
    request, cli, web = core.CoreFlowTests.request, core.CoreFlowTests.cli, core.CoreFlowTests.web

    def job(self, jid, files):
        for rel, raw in files.items():
            path = Path(self.jobs.path(jid, "out", *rel.split("/")))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["publish"], "started": 1, "exit": 0})

    def dataset(self, rid, name, sources):
        self.assertEqual(self.cli("POST", "/results", {"schema": "phonefarm/result@1", "result_id": rid, "title": rid,
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["fixture"], "labels": {}, "sources": sources,
            "dataset": {"name": name, "version": "v1", "pairing": "real", "capture_method": "rerender", "frames": 5,
                        "scenes": 2, "splits": None, "size_bytes": 1000, "location": None}})[0], 201)

    def register_datasets(self):
        out = lambda name, jid, path: {"name": name, "kind": "job_output", "job_id": jid, "path": path}   # noqa: E731
        beside = {}
        for key in ("f1", "f2", "f3"):
            beside.update(pictures(key, "previews/"))
        elsewhere = {}
        for key in ("f4", "f5"):
            elsewhere.update(pictures(key))
        files = [name[len("previews/"):] for name in beside] + [f"job:e2e2e2e2e2e2:{name}" for name in elsewhere]
        index = {"schema": "hgamey/dataset-previews@1", "tiers": [f"{w}x{h}" for w, h in TIERS], "channels": CHANNELS,
                 "frames": [{"key": key, "label": f"{'forest' if key < 'f4' else 'sea'} · {key}", "detail": [0.25, 0.25, 0.5, 0.5]}
                            for key in ("f1", "f2", "f3", "f4", "f5")], "files": files}
        self.job("d1d1d1d1d1d1", {**beside, "previews/previews.json": json.dumps(index).encode()})
        self.job("e2e2e2e2e2e2", elsewhere)
        self.dataset("ds-paired", "multires", [out("previews", "d1d1d1d1d1d1", "previews/previews.json")])
        named = {f"shots/{key}/{w}x{h}.tonemapped.png": png((w, h), (10 * i, 50, 50))
                 for key in ("g1", "g2") for i, (w, h) in enumerate(TIERS[:2])}
        self.job("a4a4a4a4a4a4", {**named, "shots/frame_0001.png": png((20, 10), (5, 5, 5))})
        self.dataset("ds-named", "named-tiers", [out(f"s{i}", "a4a4a4a4a4a4", rel) for i, rel in enumerate(named)])
        self.dataset("ds-flat", "plain-frames", [out("frame", "a4a4a4a4a4a4", "shots/frame_0001.png")])

    def test_display_planes_only_use_one_approved_frame_and_thumbnail_urls(self):
        self.register_datasets()
        leaf = {"result_id": "ds-paired", "status_bucket": "approved", "manifest_matches": True,
                "os_label": "Android", "game_name": "示例", "standard_channels": {},
                "channel_contract": {"met": True, "profile_zh": "前向渲染", "missing_notes_complete": False}}
        tree = {"standard_channels": [], "tree": [{"games": [{"modalities": [{"datasets": [leaf]}]}]}]}
        with self._browser_page() as page:
            def summary(route):
                value = route.fetch().json()
                value["redteam"]["approved"] = 1
                route.fulfill(json=value)
            page.route("**/api/summary", summary)
            page.route("**/api/datasets/tree", lambda route: route.fulfill(json=tree))
            page.goto("http://%s:%d/dash/command" % self.address)
            page.wait_for_function("() => document.querySelectorAll('.plane img').length === 2", timeout=6000)
            images = page.locator(".plane img").evaluate_all("nodes => nodes.map(img=>img.src)")
            self.assertEqual(len(images), 2)
            self.assertTrue(all("thumb=1" in url and "%2Ff1%2F" in url and "detail" not in url for url in images))
            self.assertNotIn("示意", page.inner_text("#channel-note"))
            page.click('[data-channel="3"]')
            self.assertIn("清单示意", page.inner_text("#channel-note"))
            page.keyboard.press("3")
            self.assertIn("1 / 1 套达标", page.inner_text("#title"))
            self.assertIn("前向渲染 1/1 套达标", page.inner_text("#lead"))
            self.assertIn("1 套未记录缺失原因", page.inner_text("#lead"))
            # Named pictures use registered result URLs. Convert only available sources
            # to the thumbnail API, and never fetch a full image into the display stack.
            leaf["result_id"] = "ds-named"
            page.goto("http://%s:%d/dash/showcase" % self.address)
            page.wait_for_selector(".plane img", timeout=6000)
            images = page.locator(".plane img").evaluate_all("nodes => nodes.map(img=>img.src)")
            self.assertEqual(len(images), 1)
            self.assertIn("thumb=1", images[0])
            self.assertIn("%2Fg1%2F", images[0])

    def test_a_multi_tier_dataset_opens_as_frames_with_tiers_side_by_side(self):
        self.register_datasets()
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1400, "height": 1000})
            page.goto("http://%s:%d/dash/datasets?status=all" % self.address)
            page.click('.ds-version[data-result="ds-paired"] .ds-open')
            frames = page.locator('.ds-pairs .ds-pair-frame')
            frames.nth(3).wait_for()
            loaded = "() => [...document.querySelectorAll('.ds-pairs .ds-pair-frame img')].length === %d && [...document.querySelectorAll('.ds-pairs .ds-pair-frame img')].every(i => i.complete && i.naturalWidth > 0)"
            page.wait_for_function(loaded % 12)
            self.assertEqual(page.locator(".ds-pairs h4").all_text_contents(), ["forest · f1", "forest · f2", "forest · f3", "sea · f4"])
            first = frames.nth(0)
            self.assertEqual(first.locator("figcaption").all_text_contents(), ["72p160×72", "108p240×108", "144p320×144"])
            self.assertTrue(first.locator("figcaption span").nth(1).is_visible(), "a tier's size is not a folded technical detail")
            self.assertEqual(first.locator("img").evaluate_all("e => e.map(i => i.naturalWidth)"), [160, 240, 320])
            self.assertEqual(first.locator("img").evaluate_all("e => e.map(i => i.alt)"),
                             [f"previews/frames/f1/{w}x{h}.tonemapped.png" for w, h in TIERS])
            self.assertEqual(frames.nth(3).locator("img").evaluate_all("e => e.map(i => i.alt)"),
                             [f"frames/f4/{w}x{h}.tonemapped.png" for w, h in TIERS], "a job: entry reads from its own job")
            self.assertEqual(first.locator(".ds-pair-box").count(), 3)
            self.assertTrue(first.locator(".ds-pair-row").evaluate(
                "row => new Set([...row.children].map(c => Math.round(c.getBoundingClientRect().top))).size === 1"), "tiers side by side")

            self.assertEqual(page.locator(".ds-pairs .ds-pair-choice").nth(0).locator("button").all_text_contents(), ["成片", "深度"])
            page.click('.ds-pairs .ds-pair-choice button:has-text("深度")')
            page.wait_for_function("() => [...document.querySelectorAll('.ds-pair-frame')][0].querySelectorAll('img[alt$=\".depth.png\"]').length === 3")
            page.click('.ds-pairs .ds-pair-choice button:has-text("细节")')
            page.wait_for_function("() => [...document.querySelectorAll('.ds-pair-frame')][0].querySelectorAll('img[alt$=\".depth.detail.png\"]').length === 3")
            page.wait_for_function(loaded % 12)
            self.assertEqual(first.locator("img").evaluate_all("e => e.map(i => i.naturalWidth)"), [8, 12, 16])
            self.assertEqual(first.locator("img").evaluate_all("e => e.map(i => getComputedStyle(i).imageRendering)"), ["pixelated"] * 3)
            page.wait_for_function("() => document.querySelector('.ds-pair-frame figcaption span:last-child').textContent === '8×6'")
            self.assertEqual(first.locator(".ds-pair-box").count(), 0)
            first.locator(".ds-pair-shot").nth(2).click()
            page.wait_for_selector("#zoom[open]")
            self.assertIn("ds-pixels", page.get_attribute("#zoom img", "class"))
            page.click("#zoom")
            page.wait_for_function("() => !document.querySelector('#zoom').open && !document.querySelector('#zoom img').classList.contains('ds-pixels')")

            page.click('.ds-pairs button:has-text("再看 1 帧")')
            frames.nth(4).wait_for()
            page.wait_for_function(loaded % 15)
            self.assertEqual(frames.nth(4).locator("img").evaluate_all("e => e.map(i => i.alt)"),
                             [f"frames/f5/{w}x{h}.depth.detail.png" for w, h in TIERS], "new frames follow the chosen view")

            page.keyboard.press("Escape")
            page.click('.ds-version[data-result="ds-named"] .ds-open')
            named = page.locator('#ds-drawer:has(.ds-pairs h3:text("逐帧预览 · 2 帧"))')
            named.wait_for()
            self.assertEqual(named.locator(".ds-pair-choice").count(), 0, "one channel and no details: nothing to choose")
            self.assertEqual(named.locator(".ds-pair-frame").nth(0).locator("figcaption").all_text_contents(), ["72p160×72", "108p240×108"])

            page.keyboard.press("Escape")
            page.click('.ds-version[data-result="ds-flat"] .ds-open')
            page.wait_for_selector(".ds-previews .ds-preview img")
            flat = page.locator('#ds-drawer:has(.ds-previews)')
            self.assertEqual(flat.locator(".ds-pairs").count(), 0)

    def test_the_sample_under_its_name_pairs_the_first_frames_smallest_and_largest_tier(self):
        self.register_datasets()
        code, value = self.web("GET", "/datasets/samples")
        self.assertEqual(code, 200, value)
        sample = value["items"]["ds-paired"]
        self.assertEqual([s["label"] for s in sample], ["72p", "144p"])
        self.assertIn("previews%2Fframes%2Ff1%2F160x72.tonemapped.detail.png", sample[0]["url"])
        self.assertIn("previews%2Fframes%2Ff1%2F320x144.tonemapped.detail.png", sample[1]["url"])


if __name__ == "__main__":
    unittest.main()
