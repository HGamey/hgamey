"""The delivery catalog is built only from registered data: current versions, grouped by game, with limitations,
tiers/channels from specs, a Windows folder from the replica config, and a read example."""
import unittest

import test_core_flow_web_cli  # noqa: F401  (puts harness-ops/node on sys.path)
import dataset_catalog as cat

NAMES = {"com.miHoYo.Yuanshen": "原神"}


def item(rid, game, version="v1", superseded_by=None, frames=10, **extra):
    return {"result_id": rid, "title": rid, "labels": {"game_id": game}, "registered_at": 1,
            "superseded_by": superseded_by,
            "dataset": {"name": "set-" + rid, "version": version, "pairing": "real", "capture_method": "screencap",
                        "frames": frames, "scenes": None, "size_bytes": None, **extra}}


SPECS = {"frames": 12, "tiers": [{"tier": "1194x540", "width": 1194, "height": 540, "label": "540p"}],
         "channels": [{"key": "tonemapped", "label": "成品画面"}], "scenes": {"count": 3},
         "storage": {"size_bytes": 2048, "is_compact": True}}


class DatasetCatalogTests(unittest.TestCase):
    def build(self, items, **kw):
        return cat.build(items, {"a": SPECS}, {"a": ["只有白天"]}, names=NAMES, now=0, **kw)

    def test_only_current_versions_grouped_by_game_with_total(self):
        c = self.build([item("a", "com.miHoYo.Yuanshen"), item("old", "com.miHoYo.Yuanshen", superseded_by="a"),
                        item("b", "pkg.unknown"), item("c", None)])
        self.assertEqual(c["total"], 3)
        self.assertEqual([g["game"] for g in c["games"]], ["pkg.unknown", "原神", cat.UNKNOWN_GAME])
        card = c["games"][1]["datasets"][0]
        self.assertEqual((card["frames"], card["scenes"], card["tiers"], card["channels"], card["limitations"]),
                         (12, 3, ["540p (1194x540)"], ["成品画面"], ["只有白天"]))

    def test_a_dataset_whose_specs_are_missing_keeps_its_card(self):
        c = self.build([item("z", "pkg.x", frames=7)])
        card = c["games"][0]["datasets"][0]
        self.assertEqual((card["frames"], card["tiers"], card["limitations"], card["windows_path"]), (7, [], [], None))

    def test_html_lists_everything_and_escapes(self):
        c = cat.build([item("a", "com.miHoYo.Yuanshen")], {"a": SPECS}, {"a": ["<b>x</b>"]}, names=NAMES, now=0,
                      )
        page = cat.render_html(c)
        self.assertIn("共 <b>1</b> 份", page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertIn("/dash/api/results/a/download", page)
        self.assertIn("read_frame", page)

    def test_game_names_come_from_the_platform_table(self):
        self.assertEqual(cat.game_names().get("com.miHoYo.Yuanshen"), "原神")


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
