"""Tests for manifest-computed dataset specifications (tiers, channels, frames, scenes,
contiguous segments, timestamps/intervals, QC verdict & native sharpness ratios) and /dash/datasets UI."""
import hashlib
import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import test_core_flow_web_cli as core   # puts harness-ops/node on sys.path
import dash
import dataset_specs
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler

CAPTURE = "a1a1a1a1a1a1"
INDEX = "b2b2b2b2b2b2"


def _frame_entry(frame_num, scene, tiers_spec, *, job=CAPTURE, segment="b00", present_ns=None, interval_ns=None, qc=None):
    tiers = {}
    for tier_name, (w, h), channels in tiers_spec:
        tiers[tier_name] = {}
        for ch, ext, fmt, sz in channels:
            tiers[tier_name][ch] = {
                "path": f"archive:frames/{job[:8]}-{frame_num}/{tier_name}/{ch}{ext}",
                "size": [w, h],
                "format": fmt,
                "bytes": sz,
                "sha256": hashlib.sha256(f"{frame_num}-{tier_name}-{ch}".encode()).hexdigest(),
                "raw": {"bytes": sz * 4},
            }
    entry = {"job": job, "frame": frame_num, "scene": scene, "segment": segment, "tiers": tiers}
    if present_ns is not None:
        entry["present_ns"] = present_ns
    if interval_ns is not None:
        entry["interval_ns"] = interval_ns
    if qc is not None:
        entry["qc"] = qc
    return entry


class FrameEvidenceTests(unittest.TestCase):
    def test_same_frame_number_across_jobs_cannot_inherit_ambiguous_tags(self):
        specs = dataset_specs.compute_specs({
            "frames": [{"frame": 1, "job": "a", "quality_flags": []},
                       {"frame": 1, "job": "b", "quality_flags": None},
                       {"frame": 2, "job": "b", "quality_flags": ["blur"]}],
            "frame_annotations": {"1": ["ambiguous"], "a:1": {"flags": ["wall"], "failed_gates": ["G-RT9"]},
                                  "f2": {"flags": ["blur", "UI"], "reason_zh": "画面模糊"}},
            "missing_channels": {" ": "invalid", " ui_layer ": " 仅采三维 ", "depth": 1},
        })
        self.assertEqual(specs["missing_channels"], {"ui_layer": "仅采三维"})
        self.assertEqual(specs["frame_annotations"], [
            {"frame": "a:1", "flags": ["wall"], "gates": ["G-RT9"], "reason": ""},
            {"frame": "2", "flags": ["blur", "UI"], "gates": [], "reason": "画面模糊"},
        ])


class DatasetSpecsUnitTests(unittest.TestCase):
    def test_sequence_with_gap_all_6_channels_timing_and_release_qc(self):
        all_ch = [
            ("tonemapped", ".png", "PNG 8 位 RGB", 100),
            ("lit_hdr", ".exr", "OpenEXR ZIP, R G B half", 200),
            ("albedo", ".png", "PNG 8 位 RGBA", 110),
            ("depth", ".exr", "OpenEXR ZIP, Y float32", 180),
            ("motion_vectors", ".exr", "OpenEXR ZIP, R G B A float32", 220),
            ("ui", ".png", "PNG 8 位 RGBA", 120),
        ]
        tiers_spec = [
            ("1194x540", (1194, 540), all_ch),
            ("2388x1080", (2388, 1080), all_ch),
            ("3184x1440", (3184, 1440), all_ch),
        ]
        # Two contiguous runs: (100, 101, 102) and (105, 106).
        frames = [
            _frame_entry(100, "草地", tiers_spec, present_ns=1_000_000_000, interval_ns=100_000_000),
            _frame_entry(101, "草地", tiers_spec, present_ns=1_120_000_000, interval_ns=120_000_000),
            _frame_entry(102, "草地", tiers_spec, present_ns=1_260_000_000, interval_ns=140_000_000),
            _frame_entry(105, "海滩", tiers_spec, present_ns=1_760_000_000, interval_ns=500_000_000),
            _frame_entry(106, "海滩", tiers_spec, present_ns=1_890_000_000, interval_ns=130_000_000),
        ]
        manifest = {"schema": "hgamey/dataset-manifest@1", "timing": {"unit": "ns"}, "frames": frames}
        qc_doc = {
            "frames": [
                {"job": CAPTURE, "frame": 100, "keep": True, "fence_ok": True, "native_history": True,
                 "native_lap_ratio": {"tonemapped": 10.0, "lit_hdr": 9.5}},
                {"job": CAPTURE, "frame": 101, "keep": True, "fence_ok": True, "native_history": False,
                 "native_lap_ratio": {"tonemapped": 12.0, "lit_hdr": 11.5}},
                {"job": CAPTURE, "frame": 102, "keep": True, "fence_ok": True, "native_history": False,
                 "native_lap_ratio": {"tonemapped": 14.0, "lit_hdr": 13.5}},
                {"job": CAPTURE, "frame": 103, "keep": False, "reasons": ["tone_check diagnostic"]},
                {"job": CAPTURE, "frame": 104, "keep": False, "reasons": ["near_duplicate of a1a1 f102: mean diff 6.2 < 12"]},
                {"job": CAPTURE, "frame": 105, "keep": True, "fence_ok": True, "native_history": False,
                 "native_lap_ratio": {"tonemapped": 16.0, "lit_hdr": 15.0}},
                {"job": CAPTURE, "frame": 106, "keep": True, "fence_ok": True, "native_history": False,
                 "native_lap_ratio": {"tonemapped": 18.0, "lit_hdr": 17.0}},
            ],
            "kept": 5,
        }
        specs = dataset_specs.compute_specs(manifest, qc_doc)
        self.assertEqual([t["label"] for t in specs["tiers"]], ["540p", "1080p", "1440p"])
        self.assertEqual([c["label"] for c in specs["channels"]], ["彩色", "HDR", "本色", "深度", "运动矢量", "界面"])
        self.assertEqual(specs["frames"], 5)
        self.assertEqual(specs["scenes"]["count"], 2)
        self.assertEqual(specs["scenes"]["counts"], {"草地": 3, "海滩": 2})
        self.assertEqual(specs["segments"]["contiguous_runs"], 2)
        self.assertEqual(specs["segments"]["longest_run"], 3)
        self.assertEqual(specs["segments"]["frame_contiguous_runs"], 2)
        self.assertEqual(specs["segments"]["frame_longest_run"], 3)
        self.assertEqual(specs["segments"]["max_gap_s"], 0.5)
        self.assertEqual(specs["segments"]["time_gap_breaks"], 0)
        self.assertTrue(specs["segments"]["is_sequence"])
        self.assertTrue(specs["timing"]["present"])
        self.assertEqual(specs["timing"]["frames_with_timestamp"], 5)
        self.assertEqual(specs["timing"]["interval_ms"]["median"], 130.0)
        self.assertEqual(specs["timing"]["interval_ms"]["max"], 500.0)
        self.assertTrue(specs["storage"]["is_compact"])
        self.assertTrue(specs["qc"]["available"])
        self.assertEqual(specs["qc"]["verdict"], "passed")
        self.assertEqual((specs["qc"]["kept"], specs["qc"]["evaluated"], specs["qc"]["rejected"]), (5, 7, 2))
        self.assertEqual(specs["qc"]["native_history_kept"], 1)
        self.assertEqual(specs["qc"]["rejected_reasons"], {"tone_check diagnostic": 1, "near_duplicate": 1})
        self.assertEqual(specs["qc"]["native_lap_ratio"]["tonemapped"]["median"], 14.0)

    def test_discrete_batch_no_timing_and_qc_warn(self):
        ch = [("tonemapped", ".raw", "R8G8B8A8_UNORM", 512), ("depth", ".raw", "D24_UNORM_S8_UINT", 512)]
        tiers_spec = [("1592x720", (1592, 720), ch)]
        frames = [
            _frame_entry(10, "森林", tiers_spec, segment="b00", qc={"keep": True, "fence_ok": True, "unreplayed": 0}),
            _frame_entry(42, "岩壁", tiers_spec, segment="b01", qc={"keep": True, "fence_ok": False, "unreplayed": 2}),
        ]
        specs = dataset_specs.compute_specs({"frames": frames})
        self.assertFalse(specs["segments"]["is_sequence"])
        self.assertEqual(specs["segments"]["longest_run"], 1)
        self.assertEqual(specs["segments"]["contiguous_runs"], 2)
        self.assertFalse(specs["timing"]["present"])
        self.assertTrue(specs["qc"]["available"])
        self.assertEqual(specs["qc"]["source"], "manifest-frames")
        self.assertEqual(specs["qc"]["verdict"], "warn")
        self.assertEqual(specs["qc"]["fence_failed"], 1)
        self.assertEqual(specs["qc"]["unreplayed_kept"], 1)

    def test_time_gap_over_half_second_splits_contiguous_run_while_keeping_frame_run(self):
        ch = [("tonemapped", ".png", "PNG 8 位 RGB", 100)]
        tiers_spec = [("1194x540", (1194, 540), ch)]
        ms = 1_000_000
        # 5 consecutive frames: 100->101 (+500ms, stays connected), 101->102 (+600ms, splits!),
        # 102->103 (+16ms), 103->104 (+16ms).
        frames = [
            _frame_entry(100, "夜晚", tiers_spec, present_ns=1_000 * ms, interval_ns=16 * ms),
            _frame_entry(101, "夜晚", tiers_spec, present_ns=1_500 * ms, interval_ns=500 * ms),
            _frame_entry(102, "夜晚", tiers_spec, present_ns=2_100 * ms, interval_ns=600 * ms),
            _frame_entry(103, "夜晚", tiers_spec, present_ns=2_116 * ms, interval_ns=16 * ms),
            _frame_entry(104, "夜晚", tiers_spec, present_ns=2_132 * ms, interval_ns=16 * ms),
        ]
        specs = dataset_specs.compute_specs({"frames": frames, "timing": {"unit": "ns"}})
        seg = specs["segments"]
        self.assertTrue(seg["is_sequence"])
        self.assertEqual(seg["max_gap_s"], 0.5)
        self.assertEqual(seg["contiguous_runs"], 2)
        self.assertEqual(seg["longest_run"], 3)
        self.assertEqual(seg["time_gap_breaks"], 1)
        self.assertEqual(seg["frame_contiguous_runs"], 1)
        self.assertEqual(seg["frame_longest_run"], 5)


class DatasetSpecsApiAndUiTests(unittest.TestCase):
    cli = core.CoreFlowTests.cli
    _browser_page = core.CoreFlowTests._browser_page

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=60)
        try:
            conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        root = str(self.tmp / "node")
        self.jobs = Jobs(root, {"fixture": (sys.executable, root)}, data_dir=root)
        self.addCleanup(self.jobs._read_root.close)
        self.jobs.dispatch.start = lambda: None
        self.jobs.leases.snapshot = lambda **kw: {"status": "clear", "error": None}
        board = dash.Dash.__new__(dash.Dash)
        board._pass = lambda: core.VIEW
        board._steer_pass = lambda: core.STEER
        board.job_service = self.jobs
        board.last_view, board.wake, board.monitor = 0, threading.Event(), core.NoDevices()
        board.showcase_dir = str(self.tmp / "showcase")
        self.board = board
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(core.NoDevices(), self.jobs, core.ADMIN, board))
        thread = start_http_server(server)

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.addCleanup(stop)
        self.address = server.server_address
        self.node_id = self.jobs.games.node_id
        self.view_cookie = f"{dash.COOKIE}={board._cookie_val(core.VIEW)}"

    def _register_dataset(self, rid, name, manifest_doc, qc_doc=None, *, declared_frames=None, declared_scenes=None, index_jid=INDEX):
        out_dir = Path(self.jobs.path(index_jid, "out"))
        out_dir.mkdir(parents=True, exist_ok=True)
        sources = []
        if manifest_doc is not None:
            (out_dir / f"{rid}-manifest.json").write_text(json.dumps(manifest_doc, ensure_ascii=False), encoding="utf-8")
            sources.append({"name": "dataset-manifest", "kind": "job_output", "job_id": index_jid,
                            "path": f"{rid}-manifest.json"})
        if qc_doc is not None:
            (out_dir / f"{rid}-qc.json").write_text(json.dumps(qc_doc, ensure_ascii=False), encoding="utf-8")
            sources.append({"name": "release-qc", "kind": "job_output", "job_id": index_jid,
                            "path": f"{rid}-qc.json"})
        self.jobs._write_meta(index_jid, {"id": index_jid, "bin": "custom", "argv": ["pub"], "started": 1, "exit": 0})
        code, body = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1", "result_id": rid, "title": name,
            "job_id": index_jid, "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"}, "limitations": ["synthetic"],
            "sources": sources,
            "dataset": {
                "name": name, "version": "20261213", "pairing": "real",
                "frames": declared_frames, "scenes": declared_scenes, "size_bytes": 1024,
            },
        })
        self.assertEqual(code, 201, body)

    def test_api_and_ui_compute_specs_from_manifest_not_hand_filled(self):
        all_ch = [
            ("tonemapped", ".png", "PNG 8 位 RGB", 100),
            ("lit_hdr", ".exr", "OpenEXR ZIP, R G B half", 200),
            ("albedo", ".png", "PNG 8 位 RGBA", 110),
            ("depth", ".exr", "OpenEXR ZIP, Y float32", 180),
            ("motion_vectors", ".exr", "OpenEXR ZIP, R G B A float32", 220),
            ("ui", ".png", "PNG 8 位 RGBA", 120),
        ]
        tiers = [("1194x540", (1194, 540), all_ch), ("3184x1440", (3184, 1440), all_ch)]
        seq_frames = [
            _frame_entry(1, "新手区", tiers, present_ns=1_000_000_000, interval_ns=120_000_000),
            _frame_entry(2, "新手区", tiers, present_ns=1_120_000_000, interval_ns=120_000_000),
            _frame_entry(3, "海滩", tiers, present_ns=1_250_000_000, interval_ns=130_000_000),
        ]
        qc_doc = {
            "frames": [
                {"job": CAPTURE, "frame": 1, "keep": True, "fence_ok": True, "native_lap_ratio": {"tonemapped": 11.5}},
                {"job": CAPTURE, "frame": 2, "keep": True, "fence_ok": True, "native_lap_ratio": {"tonemapped": 12.5}},
                {"job": CAPTURE, "frame": 3, "keep": True, "fence_ok": True, "native_lap_ratio": {"tonemapped": 13.5}},
                {"job": CAPTURE, "frame": 4, "keep": False, "reasons": ["tone_check diagnostic"]},
            ],
            "kept": 3,
        }
        # Deliberately pass null hand-filled frames/scenes to prove values come from the manifest!
        self._register_dataset("ds-seq", "连拍规格集", {"frames": seq_frames, "timing": {"unit": "ns"}},
                               qc_doc=qc_doc, declared_frames=None, declared_scenes=None)
        paused_frames = [
            _frame_entry(10, "夜晚", tiers, present_ns=1_000_000_000, interval_ns=16_000_000),
            _frame_entry(11, "夜晚", tiers, present_ns=1_016_000_000, interval_ns=16_000_000),
            _frame_entry(12, "夜晚", tiers, present_ns=1_716_000_000, interval_ns=700_000_000),
            _frame_entry(13, "夜晚", tiers, present_ns=1_732_000_000, interval_ns=16_000_000),
        ]
        self._register_dataset("ds-paused", "含停顿连拍", {"frames": paused_frames, "timing": {"unit": "ns"}},
                               declared_frames=None, declared_scenes=None, index_jid="d4d4d4d4d4d4")
        self._register_dataset("ds-nomani", "无清单集", None, declared_frames=99, declared_scenes=5, index_jid="c3c3c3c3c3c3")

        # Single-result specs API + bulk specs API.
        code, single = self.cli("GET", "/results/ds-seq/specs")
        self.assertEqual(code, 200, single)
        self.assertTrue(single["has_manifest"])
        self.assertEqual(single["specs"]["frames"], 3)
        self.assertEqual(single["specs"]["scenes"]["count"], 2)
        self.assertEqual(single["specs"]["segments"]["contiguous_runs"], 1)
        self.assertEqual(single["specs"]["segments"]["longest_run"], 3)
        self.assertEqual(single["specs"]["segments"]["frame_contiguous_runs"], 1)
        self.assertEqual(single["specs"]["segments"]["frame_longest_run"], 3)
        self.assertTrue(single["specs"]["timing"]["present"])
        self.assertEqual(single["specs"]["qc"]["verdict"], "passed")

        code, paused_single = self.cli("GET", "/results/ds-paused/specs")
        self.assertEqual(code, 200, paused_single)
        self.assertEqual(paused_single["specs"]["segments"]["contiguous_runs"], 2)
        self.assertEqual(paused_single["specs"]["segments"]["longest_run"], 2)
        self.assertEqual(paused_single["specs"]["segments"]["frame_contiguous_runs"], 1)
        self.assertEqual(paused_single["specs"]["segments"]["frame_longest_run"], 4)
        self.assertEqual(paused_single["specs"]["segments"]["time_gap_breaks"], 1)

        code, nomani = self.cli("GET", "/results/ds-nomani/specs")
        self.assertEqual(code, 200, nomani)
        self.assertFalse(nomani["has_manifest"])
        self.assertIsNone(nomani["specs"])

        code, bulk = self.cli("GET", "/datasets/specs")
        self.assertEqual(code, 200, bulk)
        self.assertIn("ds-seq", bulk["items"])
        self.assertNotIn("ds-nomani", bulk["items"])

        # Browser UI renders computed specs both on the version row and inside the expanded panel.
        with self._browser_page() as page:
            page.set_viewport_size({"width": 1400, "height": 900})
            page.add_init_script("localStorage.setItem('hgamey-tech', '1')")
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets?status=all")
            row = page.locator('.ds-version[data-result="ds-seq"]')
            row.locator(".ds-row-specs").wait_for(state="visible", timeout=10000)
            row_summary = row.locator(".ds-row-specs").inner_text()
            self.assertIn("540p/1440p", row_summary)
            self.assertIn("彩色/HDR/本色/深度/运动矢量/界面", row_summary)
            self.assertIn("1 连续段", row_summary)
            self.assertIn("含时间戳", row_summary)
            self.assertIn("QC 通过 (3/4)", row_summary)
            # Manifest-computed frames (3) & scenes (2) populate the table columns even though hand-filled was null.
            self.assertEqual(row.locator(".ds-frames").inner_text(), "3 帧")
            self.assertEqual(row.locator(".ds-scenes").inner_text(), "2 个场景")

            row.locator(".ds-open").click()
            page.click("#downloads-tab")
            detail = page.locator('#ds-drawer[data-result="ds-seq"] .ds-specs-grid')
            detail.wait_for(state="visible", timeout=10000)
            spec_text = detail.inner_text()
            for expected in ("540p (1194x540)", "1440p (3184x1440)", "彩色 [PNG]", "HDR [EXR]", "运动矢量 [EXR]",
                             "界面 [PNG]", "3 帧", "新手区 2", "海滩 1", "1 段（最长连续 3 帧，间隔 ≤ 0.5 s）",
                             "仅按帧号连续：1 段（最长 3 帧）",
                             "间隔中位 120 ms", "QC 通过", "保留 3 / 4 帧", "剔除 1 帧", "原生清晰度比"):
                self.assertIn(expected, spec_text)

            # Paused sequence displays <=0.5 s segments by default on the row and both definitions in detail.
            paused_row = page.locator('.ds-version[data-result="ds-paused"]')
            paused_row.locator(".ds-row-specs").wait_for(state="visible", timeout=10000)
            self.assertIn("2 连续段", paused_row.locator(".ds-row-specs").inner_text())
            page.keyboard.press("Escape")
            paused_row.locator(".ds-open").click()
            page.click("#downloads-tab")
            paused_detail = page.locator('#ds-drawer[data-result="ds-paused"] .ds-specs-grid')
            paused_detail.wait_for(state="visible", timeout=10000)
            paused_text = paused_detail.inner_text()
            self.assertIn("2 段（最长连续 2 帧，间隔 ≤ 0.5 s）", paused_text)
            self.assertIn("仅按帧号连续：1 段（最长 4 帧）", paused_text)


if __name__ == "__main__":
    unittest.main()
