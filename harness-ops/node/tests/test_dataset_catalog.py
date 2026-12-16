"""The delivery catalog is built only from registered data: current versions in two sections (native at every tier, and
history with a reason), grouped by game, with limitations, tiers/channels from specs, and a read example."""
import unittest

import test_core_flow_web_cli  # noqa: F401  (puts harness-ops/node on sys.path)
import dataset_catalog as cat

NAMES = {"com.miHoYo.Yuanshen": "原神"}


def item(rid, game, version="v1", superseded_by=None, frames=10, pairing="real", **extra):
    return {"result_id": rid, "title": rid, "labels": {"game_id": game}, "registered_at": 1,
            "superseded_by": superseded_by,
            "dataset": {"name": "set-" + rid, "version": version, "pairing": pairing, "capture_method": "screencap",
                        "frames": frames, "scenes": None, "size_bytes": None, **extra}}


def specs(tiers=2, frames=12):
    return {"frames": frames, "tiers": [{"tier": f"t{i}", "width": 100 * (i + 1), "height": 50 * (i + 1), "label": f"{50 * (i + 1)}p"}
                                        for i in range(tiers)],
            "channels": [{"key": "tonemapped", "label": "成品画面"}], "scenes": {"count": 3, "counts": {"草地": 8, "海边": 4}},
            "storage": {"size_bytes": 2048, "is_compact": True}}


class DatasetCatalogTests(unittest.TestCase):
    def build(self, items, specs_by_id=None, limits=None):
        return cat.build(items, specs_by_id or {}, limits or {}, names=NAMES, now=0)

    def reasons(self, catalog):
        return {d["result_id"]: d["history_reason"] for g in catalog["history"]["games"] for d in g["datasets"]}

    def test_native_needs_a_manifest_and_two_tiers_and_everything_else_is_history_with_a_reason(self):
        c = self.build(
            [item("good", "com.miHoYo.Yuanshen"), item("one-tier", "g"), item("one-frame", "g"), item("no-manifest", "g"),
             item("sim", "g", pairing="simulated"), item("mixed", "g", pairing="mixed"), item("mixed-no-words", "g", pairing="mixed"),
             item("old", "g", superseded_by="good")],
            {"good": specs(3, 10), "one-tier": specs(1), "one-frame": specs(2, 1), "sim": specs(3), "mixed": specs(3),
             "mixed-no-words": None, "old": specs(2)},
            {"mixed": ["低档是合成(hr_downsampled)"]})
        self.assertEqual((c["total"], c["native"]["total"], c["native"]["frames"], c["history"]["total"]), (6 + 1, 1, 10, 6))
        reasons = self.reasons(c)
        self.assertNotIn("old", reasons)
        self.assertIn("只有 1 档", reasons["one-tier"])
        self.assertIn("只有 1 档或只有 1 帧", reasons["one-frame"])
        self.assertIn("无逐帧清单", reasons["no-manifest"])
        self.assertIn("模拟配对", reasons["sim"])
        self.assertIn("低档不是原生", reasons["mixed"])
        self.assertIn("无逐帧清单", reasons["mixed-no-words"])

    def test_cards_carry_specs_scenes_limitations_and_game_name(self):
        c = self.build([item("a", "com.miHoYo.Yuanshen")], {"a": specs(2)}, {"a": ["只有白天"]})
        g = c["native"]["games"][0]
        card = g["datasets"][0]
        self.assertEqual((g["game"], g["frames"]), ("原神", 12))
        self.assertEqual((card["frames"], card["scenes"], card["tiers"], card["channels"], card["limitations"], card["scene_names"]),
                         (12, 3, ["50p (100x50)", "100p (200x100)"], ["成品画面"], ["只有白天"], ["草地", "海边"]))

    def test_html_has_two_sections_escapes_and_says_to_resume_downloads(self):
        c = self.build([item("a", "com.miHoYo.Yuanshen"), item("sim", "g", pairing="simulated")],
                       {"a": specs(2)}, {"a": ["<b>x</b>"]})
        page = cat.render_html(c)
        self.assertIn("逐档原生 1 份", page)
        self.assertIn("历史与早期（1 份）", page)
        self.assertLess(page.index("现行 · 逐档原生"), page.index("历史与早期（"))
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertIn("curl -C -", page)
        self.assertIn("read_frame", page)
        self.assertIn("不要当作逐档原生数据使用", page)

    def test_game_names_come_from_the_platform_table(self):
        names = cat.game_names()
        self.assertEqual((names.get("com.miHoYo.Yuanshen"), names.get("com.hottagames.yh.laohu"), names.get("com.tencent.nrc")),
                         ("原神", "异环", "洛克王国"))


class DownloadLogTests(unittest.TestCase):
    def test_rows_summary_and_a_broken_log_never_raises(self):
        import tempfile
        import download_log
        with tempfile.TemporaryDirectory() as root:
            log = download_log.DownloadLog(root)
            log.record("r1", "version", "dashboard", {"CF-Connecting-IP": "1.2.3.4", "User-Agent": "ua"}, size=10)
            log.record("r1", "version", "dashboard", {}, range_start=5, size=10)
            log.record("r1", "file", "neon-gi", {}, frame="f", tier="t", channel="c")
            s = log.summary()
            self.assertEqual((s["downloads_started"], s["by_caller"]), (2, {"dashboard": 1, "neon-gi": 1}))
            self.assertIn("1.2.3.4", s["recent"][-1]["client_hint"])
            log.path = root + "/missing/x.sqlite3"
            log.record("r1", "version", "admin")   # must not raise


if __name__ == "__main__":
    unittest.main()
