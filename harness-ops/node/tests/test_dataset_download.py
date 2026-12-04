"""A dataset version downloads from its page: the whole version and its manifest at the top, a frame beside its title,
a tier's original picture and raw file under it, and the technical details folded away. The whole version and a frame
come as a tar laid out from the dataset manifest, so a broken download resumes with Range and If-Range; a raw file
comes on its own. All files here are synthetic."""
import hashlib
import http.client
import io
import json
import tarfile
import unittest
from pathlib import Path

from PIL import Image

import test_core_flow_web_cli as core   # puts the node directory on sys.path

TIERS = [(8, 4), (16, 8)]
CHANNELS = ["tonemapped", "depth"]
CAPTURE, INDEX = "a1a1a1a1a1a1", "b2b2b2b2b2b2"
FRAMES = ["f0001", "f0002"]
NAMES = [f"{CAPTURE[:8]}-{frame}" for frame in FRAMES]


def raw(w, h, seed):
    return bytes((i * 7 + seed) % 256 for i in range(w * h * 4))


def png(size, colour):
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, "PNG")
    return buffer.getvalue()


class DatasetDownloadTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    _browser_page = core.CoreFlowTests._browser_page
    request, cli = core.CoreFlowTests.request, core.CoreFlowTests.cli

    def job(self, jid, files):
        for rel, data in files.items():
            path = Path(self.jobs.path(jid, "out", *rel.split("/")))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["publish"], "started": 1, "exit": 0})

    def register(self):
        """ds-get: two frames at two tiers and two channels; frame 1 also has its originals."""
        self.raws, frames, previews = {}, [], {}
        for n, frame in enumerate(FRAMES):
            tiers = {}
            for i, (w, h) in enumerate(TIERS):
                for c, channel in enumerate(CHANNELS):
                    rel, data = f"capture/{frame}_{channel}_{w}x{h}.raw", raw(w, h, 10 * n + 3 * i + c)
                    self.raws[NAMES[n], f"{w}x{h}", channel] = data
                    tiers.setdefault(f"{w}x{h}", {})[channel] = {
                        "path": f"job:{CAPTURE}:{rel}", "size": [w, h], "format": "R8G8B8A8_UNORM", "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest()}
                    previews[f"frames/{NAMES[n]}/{w}x{h}.{channel}.png"] = png((w, h), (40 * i, 80 * c, 90))
                    if n == 0:
                        previews[f"frames/{NAMES[n]}/{w}x{h}.{channel}.original.png"] = png((w, h), (40 * i, 80 * c, 120))
            frames.append({"frame": frame, "job": CAPTURE, "scene": "meadow", "tiers": tiers})
        self.manifest = json.dumps({"schema": "fixture", "frames": frames}, ensure_ascii=False).encode()
        index = {"schema": "hgamey/dataset-previews@1", "files": list(previews),
                 "frames": [{"key": key, "label": f"草地 · {key}"} for key in NAMES]}
        self.job(CAPTURE, {rel.split(":", 2)[2]: self.raws[name, tier, channel] for name, frame in zip(NAMES, frames)
                           for tier, channels in frame["tiers"].items() for channel, item in channels.items()
                           for rel in [item["path"]]})
        self.job(INDEX, {"index/dataset-manifest.json": self.manifest, "index/previews.json": json.dumps(index).encode(),
                         **{f"index/{rel}": data for rel, data in previews.items()}})
        source = lambda name, path: {"name": name, "kind": "job_output", "job_id": INDEX, "path": path}   # noqa: E731
        self.assertEqual(self.cli("POST", "/results", {"schema": "phonefarm/result@1", "result_id": "ds-get", "title": "合成两档",
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["fixture"], "labels": {"game_id": "genshin"},
            "sources": [source("previews", "index/previews.json"), source("dataset-manifest", "index/dataset-manifest.json")],
            "dataset": {"name": "ds-get", "version": "v1", "pairing": "real", "capture_method": "rerender", "frames": 2,
                        "scenes": 1, "splits": None, "size_bytes": 1000, "location": None}})[0], 201)

    def get(self, query="", headers=None):
        """What a link on the page fetches: the view cookie and nothing else."""
        connection = http.client.HTTPConnection(*self.address, timeout=10)
        connection.request("GET", "/dash/api/results/ds-get/download" + query, headers={"Cookie": self.view_cookie, **(headers or {})})
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, body

    def members(self, body):
        with tarfile.open(fileobj=io.BytesIO(body)) as archive:
            return {m.name: archive.extractfile(m).read() for m in archive.getmembers()}

    def test_the_whole_version_comes_as_one_tar_that_resumes(self):
        self.register()
        status, _, body = self.get("?list=1")
        listing = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(listing["frames"], [{"name": name, "bytes": 2 * (8 * 4 + 16 * 8) * 4} for name in NAMES])
        self.assertEqual((listing["tiers"], listing["files"], listing["filename"]), ({"8x4": CHANNELS, "16x8": CHANNELS}, 8, "ds-get.tar"))

        status, headers, whole = self.get()
        self.assertEqual(status, 200)
        self.assertEqual((headers["content-type"], headers["content-disposition"], headers["accept-ranges"]),
                         ("application/x-tar", 'attachment; filename="ds-get.tar"', "bytes"))
        self.assertEqual(len(whole), listing["archive_bytes"])
        self.assertEqual(int(headers["content-length"]), len(whole))
        files = self.members(whole)
        self.assertEqual(list(files), ["ds-get/dataset-manifest.json"] + [
            path for name in NAMES for path in [f"ds-get/{name}/frame.json"] + [f"ds-get/{name}/{w}x{h}/{c}.raw" for w, h in TIERS for c in CHANNELS]])
        self.assertEqual(files["ds-get/dataset-manifest.json"], self.manifest)
        for (name, tier, channel), data in self.raws.items():
            self.assertEqual(files[f"ds-get/{name}/{tier}/{channel}.raw"], data)
        listed = json.loads(files[f"ds-get/{NAMES[1]}/frame.json"])
        self.assertEqual((listed["name"], listed["frame"], listed["tiers"]["16x8"]["depth"]["file"]), (NAMES[1], "f0002", "16x8/depth.raw"))
        self.assertEqual(listed["tiers"]["16x8"]["depth"]["sha256"], hashlib.sha256(self.raws[NAMES[1], "16x8", "depth"]).hexdigest())

        etag, inside = headers["etag"], whole.index(self.raws[NAMES[1], "16x8", "tonemapped"]) + 5
        for start in (1000, inside):
            status, part_headers, part = self.get(headers={"Range": f"bytes={start}-", "If-Range": etag})
            self.assertEqual((status, part_headers["content-range"], part), (206, f"bytes {start}-{len(whole) - 1}/{len(whole)}", whole[start:]))
        status, _, part = self.get(headers={"Range": f"bytes={inside}-{inside + 9}", "If-Range": etag})
        self.assertEqual((status, part), (206, whole[inside:inside + 10]))
        status, _, again = self.get(headers={"Range": "bytes=1000-", "If-Range": '"another-version"'})
        self.assertEqual((status, again), (200, whole), "a changed version starts over")
        self.assertEqual(self.get(headers={"Range": f"bytes={len(whole)}-"})[0], 416)

    def test_a_frame_comes_as_its_own_tar_and_a_raw_file_on_its_own(self):
        self.register()
        status, headers, body = self.get(f"?frame={NAMES[1]}")
        self.assertEqual((status, headers["content-disposition"]), (200, f'attachment; filename="ds-get-{NAMES[1]}.tar"'))
        files = self.members(body)
        root = f"ds-get-{NAMES[1]}"
        self.assertEqual(list(files), [f"{root}/frame.json"] + [f"{root}/{w}x{h}/{c}.raw" for w, h in TIERS for c in CHANNELS])
        self.assertEqual(files[f"{root}/8x4/depth.raw"], self.raws[NAMES[1], "8x4", "depth"])
        status, part_headers, part = self.get(f"?frame={NAMES[1]}", {"Range": "bytes=700-", "If-Range": headers["etag"]})
        self.assertEqual((status, part), (206, body[700:]))

        status, headers, body = self.get(f"?frame={NAMES[1]}&tier=16x8&channel=depth")
        self.assertEqual((status, headers["content-disposition"], body),
                         (200, f'attachment; filename="{NAMES[1]}_16x8_depth.raw"', self.raws[NAMES[1], "16x8", "depth"]))
        status, _, part = self.get(f"?frame={NAMES[1]}&tier=16x8&channel=depth", {"Range": "bytes=3-9"})
        self.assertEqual((status, part), (206, self.raws[NAMES[1], "16x8", "depth"][3:10]))

        for query, code in (("?frame=a1a1a1a1-f0009", "dataset_frame_not_found"),
                            (f"?frame={NAMES[0]}&tier=16x8&channel=albedo", "dataset_file_not_found")):
            status, _, body = self.get(query)
            self.assertEqual((status, json.loads(body)["code"]), (404, code), query)

    def test_a_file_not_the_size_its_manifest_declares_stops_the_download_before_any_byte(self):
        self.register()
        Path(self.jobs.path(CAPTURE, "out", "capture", "f0002_depth_16x8.raw")).write_bytes(b"short")
        for query in ("", f"?frame={NAMES[1]}", f"?frame={NAMES[1]}&tier=16x8&channel=depth"):
            status, _, body = self.get(query)
            self.assertEqual((status, json.loads(body)["code"]), (409, "dataset_file_changed"), query)
        self.assertEqual(self.get(f"?frame={NAMES[0]}")[0], 200, "the other frame still downloads")

    def test_the_opened_version_leads_with_its_downloads_and_folds_the_technical_details(self):
        self.register()
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1366, "height": 900})
            page.goto("http://%s:%d/dash/datasets" % self.address)
            page.click('tr[data-result="ds-get"]')
            panel = page.locator('tr[data-result="ds-get"] + tr.ds-detail td')
            panel.locator(".ds-get a:has-text('下载全部')").wait_for()
            page.wait_for_function("() => document.querySelectorAll('.ds-pair-tile figcaption a').length === 6 && document.querySelectorAll('.ds-pair-title a').length === 2")
            self.assertEqual(panel.evaluate("td => [...td.children].map(c => c.className)"),
                             ["ds-record", "ds-get", "ds-section ds-pairs", "ds-tech"], "the downloads and previews come first")
            self.assertFalse(panel.locator(".ds-tech").evaluate("d => d.open"))
            for technical in ("ds-get", INDEX, CAPTURE):
                self.assertNotIn(technical, panel.evaluate("td => [...td.children].filter(c => !c.matches('.ds-tech')).map(c => c.innerText).join(' ')"),
                                 "IDs and JSON stay folded")
            links = panel.locator(".ds-get a").evaluate_all("e => e.map(a => [a.textContent, a.getAttribute('download'), a.href])")
            self.assertEqual([link[:2] for link in links], [["下载全部（20.0 KB）", "ds-get.tar"], ["下载清单", "ds-get-dataset-manifest.json"]])
            frames = panel.locator(".ds-pair-frame")
            self.assertEqual(frames.nth(0).locator(".ds-pair-title a").evaluate("a => [a.textContent, a.getAttribute('download')]"),
                             ["下载这一帧（1.3 KB）", f"ds-get-{NAMES[0]}.tar"])
            captions = [frames.nth(n).locator("figcaption").evaluate_all("e => e.map(f => [...f.querySelectorAll('a')].map(a => [a.textContent, a.getAttribute('download')]))")
                        for n in range(2)]
            self.assertEqual(captions[0], [[["原图", f"{NAMES[0]}_{w}x{h}_tonemapped.png"], ["原始文件", f"{NAMES[0]}_{w}x{h}_tonemapped.raw"]] for w, h in TIERS])
            self.assertEqual(captions[1], [[["原始文件", f"{NAMES[1]}_{w}x{h}_tonemapped.raw"]] for w, h in TIERS], "no original, no 原图")

            # The links work as links: the page's cookie and nothing else.
            fetched = {text: page.request.get(href) for text, _, href in links}
            self.assertEqual(fetched["下载清单"].body(), self.manifest)
            self.assertEqual(len(self.members(fetched["下载全部（20.0 KB）"].body())), 1 + 2 * 5)
            raw_href = frames.nth(1).locator("figcaption a:has-text('原始文件')").nth(1).get_attribute("href")
            self.assertEqual(page.request.get("http://%s:%d" % self.address + raw_href if raw_href.startswith("/") else raw_href).body(),
                             self.raws[NAMES[1], "16x8", "tonemapped"])
            frame_href = frames.nth(0).locator(".ds-pair-title a").get_attribute("href")
            self.assertEqual(sorted(self.members(page.request.get("http://%s:%d" % self.address + frame_href if frame_href.startswith("/") else frame_href).body()))[0],
                             f"ds-get-{NAMES[0]}/16x8/depth.raw")

            panel.locator(".ds-tech > summary").click()
            self.assertTrue(panel.locator(".ds-tech .ds-links").is_visible())
            self.assertIn("ds-get", panel.locator(".ds-tech .ds-rid").inner_text())


if __name__ == "__main__":
    unittest.main()
