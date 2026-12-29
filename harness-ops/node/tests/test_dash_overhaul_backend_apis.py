"""Tests for Frontend Overhaul Backend Atomic APIs:
1. 4-level Complete Tree (`GET /dash/api/datasets/tree`) + granular OS taxonomy + 8-channel baseline
   + `experiments#144` `missing_channels` & `quality_annotations` summary (zero N+1);
2. True lossless native 1440p/540p inline image serving (`GET/HEAD /dash/api/results/<rid>/download?...&inline=1`)
   with exact PNG IHDR dimensions headers and fail-closed 415 on non-image files;
3. Independent Skills & Gates endpoint (`GET /dash/api/skills-gates`) with SKILL.md YAML frontmatter discovery,
   selective tag-based injection simulation (`?tags=...`), live SQLite gate telemetry, and governance model;
4. Backward-compatible `capture_mode` (`auto` | `human_only`) and `skill_tags` on job submission (`POST /dash/api/jobs`
   and `POST /jobs`) persisted in spec/meta and exported to `PF_CAPTURE_MODE` / `PF_SKILL_TAGS`.
"""
import gzip
import http.client
import io
import json
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

import dataset_download  # noqa: E402
import dataset_specs  # noqa: E402
import dataset_tree  # noqa: E402
import redteam_signoff  # noqa: E402
import skills_gates  # noqa: E402


def _make_png(width, height, rgb=(30, 120, 200)):
    """Build a tiny valid lossless PNG with arbitrary IHDR `width x height` (1-row solid compressed)."""
    def _chunk(ctype, payload):
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # Build compressed scanlines (filter byte 0 + RGB*width per row) using fast zlib streaming
    comp = zlib.compressobj(level=1)
    row = b"\x00" + bytes(rgb) * width
    chunks = [comp.compress(row) for _ in range(height)]
    chunks.append(comp.flush())
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", b"".join(chunks)) + _chunk(b"IEND", b"")


class DashOverhaulBackendAPIsTests(unittest.TestCase):
    setUp = core.CoreFlowTests.setUp
    request = core.CoreFlowTests.request
    web = core.CoreFlowTests.web
    cli = core.CoreFlowTests.cli

    def _drain_caches(self):
        ds = getattr(self.jobs, "dataset_storage", None)
        if ds is not None:
            ds.close(timeout=5.0)
        if hasattr(self.board, "close"):
            self.board.close(timeout=5.0)

    def _register_dataset(
        self,
        jid,
        rid,
        *,
        game_id="com.miHoYo.Yuanshen",
        device="REDMAGIC NX809J",
        manifest_doc=None,
        png_files=None,
        extra_files=None,
    ):
        out = Path(self.jobs.path(jid, "out"))
        out.mkdir(parents=True, exist_ok=True)
        for rel, data in (png_files or {}).items():
            p = out / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        for rel, data in (extra_files or {}).items():
            p = out / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        (out / "dataset-manifest.json").write_text(json.dumps(manifest_doc, ensure_ascii=False), encoding="utf-8")
        body = {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": rid,
            "job_id": jid,
            "labels": {"game_id": game_id, "device": device},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["fixture"],
            "sources": [
                {"name": "dataset-manifest", "kind": "job_output", "job_id": jid, "path": "dataset-manifest.json"},
            ],
            "dataset": {
                "name": rid,
                "version": "compact",
                "pairing": "real",
                "frames": len(manifest_doc.get("frames") or []),
            },
        }
        code, res = self.cli("POST", "/results", body)
        self.assertEqual(code, 201, res)

    def test_os_taxonomy_granularity(self):
        cases = [
            ("HUAWEI Mate 70 Pro (OpenHarmony 7.1)", {}, "openharmony-7.1", "纯血鸿蒙 7.1 (OpenHarmony 7.1)"),
            ("HUAWEI LMR-AL10", {"transport": "hdc"}, "openharmony-7.1", "纯血鸿蒙 7.1 (OpenHarmony 7.1)"),
            ("HUAWEI LMR-AL00", {"os_str": "Android 12 (SDK 31)", "brand": "HUAWEI"}, "harmonyos-4.3", "鸿蒙 4.3 (HarmonyOS 4.3)"),
            ("REDMAGIC NX809J", {"os_str": "Android 16 (SDK 36)", "brand": "REDMAGIC"}, "android", "Android"),
            ("ONEPLUS PLC110", {"os_str": "Android 15 (SDK 35)", "brand": "OnePlus"}, "android", "Android"),
            ("OnePlus PKG110", {"os_str": "Android 16 (SDK 36)", "brand": "OnePlus"}, "android", "Android"),
            ("HONOR AAP-AN00", {}, "android", "Android"),
        ]
        for label, kw, expected_key, expected_label in cases:
            with self.subTest(label=label):
                got = dataset_tree.classify_os(label, **kw)
                self.assertEqual(got["os_key"], expected_key)
                self.assertEqual(got["os_label"], expected_label)
        # Android device detail preserves specific OS string while merging under unified `android` key.
        self.assertEqual(
            dataset_tree.classify_os("ONEPLUS PLC110", os_str="Android 15 (SDK 35)", brand="OnePlus")["os_detail"],
            "Android 15 (SDK 35)",
        )
        # Desktop Linux branch is omitted when no real desktop datasets exist, and kept when one exists.
        no_ds_desktop = dataset_tree.build_dataset_tree(
            [], {}, {}, fleet_devices=[{"model": "NVIDIA RTX 4090 Linux", "state": "device"}],
        )
        self.assertNotIn("desktop-linux", [n["os_key"] for n in no_ds_desktop["tree"]])
        with_ds_desktop = dataset_tree.build_dataset_tree(
            [{"result_id": "gi-linux-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "NVIDIA RTX 4090 Linux"},
              "dataset": {"name": "gi-linux", "frames": 2}}],
            {}, {},
        )
        self.assertIn("desktop-linux", [n["os_key"] for n in with_ds_desktop["tree"]])
        # Multiple Android vendor phones merge into ONE `android` node while keeping per-device model/OS details.
        merged = dataset_tree.build_dataset_tree(
            [
                {"result_id": "gi-rm-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                 "dataset": {"name": "gi-rm", "frames": 10}},
                {"result_id": "roco-op-compact", "labels": {"game_id": "com.tencent.nrc", "device": "ONEPLUS PLC110"},
                 "dataset": {"name": "roco-op", "frames": 8}},
            ],
            {}, {},
            fleet_devices=[
                {"model": "REDMAGIC NX809J", "os": "Android 16 (SDK 36)", "state": "device"},
                {"model": "ONEPLUS PLC110", "os": "Android 15 (SDK 35)", "state": "device"},
                {"model": "HONOR AAP-AN00", "os": "Android 15", "state": "offline"},
            ],
        )
        self.assertEqual([n["os_key"] for n in merged["tree"]], ["android"])
        android_node = merged["tree"][0]
        self.assertEqual(android_node["os_label"], "Android")
        self.assertEqual(android_node["os_detail"], "Android")
        self.assertEqual(len(android_node["devices"]), 3)
        self.assertEqual({d["model"] for d in android_node["devices"]}, {"REDMAGIC NX809J", "ONEPLUS PLC110", "HONOR AAP-AN00"})
        self.assertEqual({d["os"] for d in android_node["devices"]}, {"Android 16 (SDK 36)", "Android 15 (SDK 35)", "Android 15"})

    def test_dataset_tree_eight_channels_annotations_and_true_1440p_inline(self):
        try:
            png_1440 = _make_png(3184, 1440)
            png_540 = _make_png(1194, 540)
            exr_dummy = b"\x76\x2f\x31\x01" + b"\x00" * 64

            jid1 = "a1a1a1a1a1a1"
            manifest1 = {
                "missing_channels": {
                    "ui_layer": "本批纯 3D 拍照态采集，无独立叠加界面",
                },
                "quality_annotations": {
                    "schema": "hgamey/quality-annotations@1",
                    "policy": "annotate_no_drop",
                    "dataset": {
                        "passed": True,
                        "verdict": "PASS_WITH_FLAGS",
                        "summary_zh": "第 2 帧右下角轻微草叶掠镜，已打标保留连续性",
                    },
                },
                "frames": [
                    {
                        "job": jid1,
                        "frame": "0001",
                        "quality_pass": True,
                        "quality_flags": [],
                        "tiers": {
                            "1194x540": {
                                "tonemapped": {"path": f"job:{jid1}:f1_540_tone.png", "bytes": len(png_540), "size": [1194, 540]},
                                "depth": {"path": f"job:{jid1}:f1_540_depth.exr", "bytes": len(exr_dummy), "size": [1194, 540]},
                            },
                            "3184x1440": {
                                "tonemapped": {"path": f"job:{jid1}:f1_1440_tone.png", "bytes": len(png_1440), "size": [3184, 1440]},
                                "lit_hdr": {"path": f"job:{jid1}:f1_1440_lit.exr", "bytes": len(exr_dummy), "size": [3184, 1440]},
                                "depth": {"path": f"job:{jid1}:f1_1440_depth.exr", "bytes": len(exr_dummy), "size": [3184, 1440]},
                                "motion_vectors": {"path": f"job:{jid1}:f1_1440_mv.exr", "bytes": len(exr_dummy), "size": [3184, 1440]},
                                "albedo": {"path": f"job:{jid1}:f1_1440_albedo.png", "bytes": len(png_540), "size": [3184, 1440]},
                                "albedo_alpha": {"path": f"job:{jid1}:f1_1440_albedo_alpha.png", "bytes": len(png_540), "size": [3184, 1440]},
                                "normal": {"path": f"job:{jid1}:f1_1440_normal.png", "bytes": len(png_540), "size": [3184, 1440]},
                                "material": {"path": f"job:{jid1}:f1_1440_mat.png", "bytes": len(png_540), "size": [3184, 1440]},
                            },
                        },
                    },
                    {
                        "job": jid1,
                        "frame": "0002",
                        "quality_pass": False,
                        "quality_flags": ["translucent_occluder"],
                        "quality_failed_gates": ["G-RT9"],
                        "quality_reason_zh": "单帧右下角灌木短暂掠过，主体清晰",
                        "tiers": {
                            "3184x1440": {
                                "tonemapped": {"path": f"job:{jid1}:f1_1440_tone.png", "bytes": len(png_1440), "size": [3184, 1440]},
                            },
                        },
                    },
                ],
            }
            self._register_dataset(
                jid1,
                "gi-hm71-gles-burst-demo-compact",
                game_id="com.miHoYo.Yuanshen",
                device="HUAWEI Mate 70 Pro (OpenHarmony 7.1)",
                manifest_doc=manifest1,
                png_files={
                    "f1_540_tone.png": png_540,
                    "f1_1440_tone.png": png_1440,
                    "f1_1440_albedo.png": png_540,
                    "f1_1440_albedo_alpha.png": png_540,
                    "f1_1440_normal.png": png_540,
                    "f1_1440_mat.png": png_540,
                },
                extra_files={
                    "f1_540_depth.exr": exr_dummy,
                    "f1_1440_lit.exr": exr_dummy,
                    "f1_1440_depth.exr": exr_dummy,
                    "f1_1440_mv.exr": exr_dummy,
                },
            )
            self.jobs.redteam_signoff.signoff(
                "gi-hm71-gles-burst-demo-compact",
                {
                    "verdict": "PASS",
                    "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, "gi-hm71-gles-burst-demo-compact"),
                    "audit_git_commit": "f7345de",
                    "gate_verdicts": {"G-RT1": "PASS", "G-RT2": "PASS", "G-RT4": "PASS"},
                    "note": "clean hm71",
                },
                signer_actor="redteam-1",
            )

            jid2 = "b2b2b2b2b2b2"
            manifest2 = {
                "missing_channels": {
                    "albedo": "UE4 Forward 管线无 G-Buffer",
                    "normal": "UE4 Forward 管线无 G-Buffer",
                    "material": "UE4 Forward 管线无 G-Buffer",
                    "motion_vectors": "UE4 Forward 管线无速度缓冲，改配 75 骨 dynamic_mask",
                },
                "frames": [
                    {
                        "job": jid2,
                        "frame": "0001",
                        "tiers": {
                            "3168x1440": {
                                "tonemapped": {"path": f"job:{jid2}:r_tone.png", "bytes": len(png_540), "size": [3168, 1440]},
                                "lit_hdr": {"path": f"job:{jid2}:r_lit.exr", "bytes": len(exr_dummy)},
                                "depth": {"path": f"job:{jid2}:r_depth.exr", "bytes": len(exr_dummy)},
                                "ui_layer": {"path": f"job:{jid2}:r_ui.png", "bytes": len(png_540)},
                                "dynamic_mask": {"path": f"job:{jid2}:r_mask.png", "bytes": len(png_540)},
                            },
                        },
                    },
                ],
            }
            self._register_dataset(
                jid2,
                "roco-gles-burst-demo-compact",
                game_id="com.tencent.nrc",
                device="ONEPLUS PLC110",
                manifest_doc=manifest2,
                png_files={"r_tone.png": png_540, "r_ui.png": png_540, "r_mask.png": png_540},
                extra_files={"r_lit.exr": exr_dummy, "r_depth.exr": exr_dummy},
            )

            # 1. Auth gate on /dash/api/datasets/tree
            self.assertEqual(self.request("GET", "/dash/api/datasets/tree")[0], 401)

            # 2. Zero N+1 on redteam_signoff.get() while fetching complete tree
            with mock.patch.object(self.jobs.redteam_signoff, "get", side_effect=AssertionError("N+1 signoff.get")):
                code, tree = self.web("GET", "/datasets/tree", steer=False)
            self.assertEqual(code, 200, tree)
            self.assertEqual(len(tree["standard_channels"]), 8)
            os_map = {n["os_key"]: n for n in tree["tree"]}
            self.assertIn("openharmony-7.1", os_map)
            self.assertIn("android", os_map)

            # OpenHarmony 7.1 -> 原神 has 1 dataset (7/8 channels + explained missing ui_layer + flagged frame 2)
            oh_games = {g["game_key"]: g for g in os_map["openharmony-7.1"]["games"]}
            self.assertIn("genshin", oh_games)
            gi_leaf = oh_games["genshin"]["modalities"][0]["datasets"][0]
            self.assertEqual(gi_leaf["os_family"], "openharmony")
            self.assertIn("OpenHarmony 7.1", gi_leaf["os_detail"])
            self.assertEqual(gi_leaf["standard_coverage"]["present"], 7)
            # Frame 2 only has tonemapped, so tonemapped is full while albedo is partial (partial != full!).
            self.assertEqual(gi_leaf["standard_channels"]["tonemapped"]["coverage_state"], "full")
            self.assertEqual(gi_leaf["standard_channels"]["albedo"]["coverage_state"], "partial")
            self.assertEqual(gi_leaf["standard_channels"]["ui_layer"]["coverage_state"], "missing")
            self.assertEqual(gi_leaf["standard_coverage"]["full"], 1)
            self.assertIn("albedo", gi_leaf["standard_coverage"]["partial"])
            self.assertEqual(gi_leaf["standard_coverage"]["missing"], ["ui_layer"])
            self.assertTrue(gi_leaf["standard_coverage"]["has_rgb_sidecar"])
            self.assertEqual(gi_leaf["missing_channels"]["ui_layer"], "本批纯 3D 拍照态采集，无独立叠加界面")
            self.assertTrue(gi_leaf["quality_annotations"]["available"])
            self.assertEqual(gi_leaf["quality_annotations"]["flagged_frames"], 1)
            self.assertEqual(gi_leaf["quality_annotations"]["flagged_frames_sample"][0]["failed_gates"], ["G-RT9"])

            # Complete tree: OpenHarmony 7.1 -> 洛克王国 empty branch has factual empty_reason_code & missing_reason_zh!
            self.assertIn("roco", oh_games)
            self.assertEqual(oh_games["roco"]["rollup"]["status_summary"], "empty")
            self.assertEqual(oh_games["roco"]["empty_reason_code"], "no_registered_dataset")
            self.assertTrue(oh_games["roco"]["missing_reason_zh"])

            # Unified Android -> 洛克王国 shows 4/8 + dynamic_mask + explained missing channels
            cos_games = {g["game_key"]: g for g in os_map["android"]["games"]}
            roco_leaf = cos_games["roco"]["modalities"][0]["datasets"][0]
            self.assertEqual(roco_leaf["standard_coverage"]["present"], 4)
            self.assertIn("dynamic_mask", roco_leaf["standard_coverage"]["extra_channels"])
            self.assertIn("UE4 Forward", roco_leaf["missing_channels"]["motion_vectors"])

            # 3. True lossless 1440p & 540p inline image serving + exact dimensions + #264 per-frame png + fail-closed 415
            self.assertEqual(dataset_specs.CACHE_VERSION, 9)
            self.assertEqual(dataset_specs.CHANNEL_NOTES_ZH["motion_vectors"], "屏幕空间运动矢量，异环B=1标动体")
            # Legacy composited `ui` must NOT count as independent transparent `ui_layer`!
            legacy_ui_specs = dataset_specs.compute_specs({
                "frames": [{"frame": "1", "tiers": {"64x64": {"tonemapped": {"path": "job:aaaaaaaaaaaa:t.png", "bytes": 10}, "ui": {"path": "job:aaaaaaaaaaaa:u.png", "bytes": 10}}}}]
            })
            self.assertFalse(legacy_ui_specs["standard_channels"]["ui_layer"]["present"])
            self.assertIn("ui", legacy_ui_specs["standard_coverage"]["extra_channels"])
            self.assertIn("frame_annotations", legacy_ui_specs)

            code, listing = self.web("GET", "/results/gi-hm71-gles-burst-demo-compact/download?list=1", steer=False)
            self.assertEqual(code, 200, listing)
            self.assertIn("png", listing)
            self.assertEqual(listing["tier_sizes"]["3184x1440"], {"width": 3184, "height": 1440})
            self.assertEqual(listing["tier_sizes"]["1194x540"], {"width": 1194, "height": 540})
            self.assertIn("tonemapped", listing["inline_channels"]["3184x1440"])
            self.assertNotIn("depth", listing["inline_channels"]["3184x1440"])

            frame_name = listing["frames"][0]["name"]
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                auth_cookie = self._dash_view_cookie()
                url_1440 = f"/dash/api/results/gi-hm71-gles-burst-demo-compact/download?frame={frame_name}&tier=3184x1440&channel=tonemapped&inline=1"
                conn.request("GET", url_1440, headers={"Cookie": auth_cookie})
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Type"), "image/png")
                self.assertEqual(resp.getheader("Content-Disposition"), "inline")
                self.assertEqual(resp.getheader("X-Image-Width"), "3184")
                self.assertEqual(resp.getheader("X-Image-Height"), "1440")
                self.assertIn("sandbox", resp.getheader("Content-Security-Policy") or "")
                self.assertEqual(body, png_1440)

                # HEAD on inline PNG also returns exact dimensions without body
                conn.request("HEAD", url_1440, headers={"Cookie": auth_cookie})
                hresp = conn.getresponse()
                hbody = hresp.read()
                self.assertEqual(hresp.status, 200)
                self.assertEqual(hbody, b"")
                self.assertEqual(hresp.getheader("X-Image-Width"), "3184")
                self.assertEqual(hresp.getheader("X-Image-Height"), "1440")

                # Fail closed 415 on non-raster EXR channel with inline=1
                url_exr = f"/dash/api/results/gi-hm71-gles-burst-demo-compact/download?frame={frame_name}&tier=3184x1440&channel=depth&inline=1"
                conn.request("GET", url_exr, headers={"Cookie": auth_cookie})
                eresp = conn.getresponse()
                ebody = json.loads(eresp.read())
                self.assertEqual(eresp.status, 415)
                self.assertEqual(ebody["code"], "unsupported_inline_media")
            finally:
                conn.close()
        finally:
            self._drain_caches()

    def _dash_view_cookie(self):
        return f"hg_dash={self.board._cookie_val(self.board._pass())}"

    def test_skills_gates_discovery_simulation_and_job_capture_mode(self):
        try:
            # 1. Auth gate on /dash/api/skills-gates
            self.assertEqual(self.request("GET", "/dash/api/skills-gates")[0], 401)

            # 2. Record one VETO + one PASS signoff so SQLite gate telemetry is non-zero
            jid = "c3c3c3c3c3c3"
            png_small = _make_png(64, 64)
            manifest = {"frames": [{"job": jid, "frame": "1", "tiers": {"64x64": {"tonemapped": {"path": f"job:{jid}:t.png", "bytes": len(png_small)}}}}]}
            self._register_dataset(jid, "gi-gate-telemetry-compact", manifest_doc=manifest, png_files={"t.png": png_small})
            self.jobs.redteam_signoff.signoff(
                "gi-gate-telemetry-compact",
                {
                    "verdict": "VETO",
                    "manifest_sha256": redteam_signoff.compute_manifest_sha256(self.jobs.results, "gi-gate-telemetry-compact"),
                    "audit_git_commit": "f7345de",
                    "gate_verdicts": {"G-RT1": "PASS", "G-RT9": "FAIL"},
                    "note": "wall clip",
                },
                signer_actor="redteam-1",
            )

            # 3. Submit a human_only job with skill_tags via /dash/api/jobs (native Web scheduler!)
            code, bad_cm = self.web("POST", "/jobs", {
                "bin": "fixture", "argv": ["ok"], "capture_mode": "telepathy",
            })
            self.assertEqual(code, 400, bad_cm)

            code, bad_tags = self.web("POST", "/jobs", {
                "bin": "fixture", "argv": ["ok"], "skill_tags": ["INVALID TAG!"],
            })
            self.assertEqual(code, 400, bad_tags)

            code, started = self.web("POST", "/jobs", {
                "bin": "fixture",
                "argv": ["ok"],
                "label": "human-mode-smoke",
                "capture_mode": "human_only",
                "skill_tags": ["mode:human-only", "game:gi", "mode:human-only"],
            })
            self.assertEqual(code, 200, started)
            new_jid = started["id"]
            self.assertEqual(started["capture_mode"], "human_only")
            self.assertEqual(started["skill_tags"], ["game:gi", "mode:human-only"])

            # Wait briefly for job to complete and verify persisted meta + launch.json shared_env
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                _, st = self.cli("GET", f"/jobs/{new_jid}")
                if st.get("state") == "finished":
                    break
                time.sleep(0.05)
            _, st = self.cli("GET", f"/jobs/{new_jid}")
            self.assertEqual(st.get("capture_mode"), "human_only")
            self.assertEqual(st.get("skill_tags"), ["game:gi", "mode:human-only"])
            launch_path = Path(self.jobs.path(new_jid)) / "launch.json"
            if launch_path.exists():
                launch_doc = json.loads(launch_path.read_text(encoding="utf-8"))
                self.assertEqual((launch_doc.get("shared_env") or {}).get("PF_CAPTURE_MODE"), "human_only")
                self.assertEqual((launch_doc.get("shared_env") or {}).get("PF_SKILL_TAGS"), "game:gi,mode:human-only")

            # 4. Query /dash/api/skills-gates with selective tag simulation
            code, sg = self.web("GET", "/skills-gates?tags=game:gi,os:openharmony-7.1,api:gles", steer=False)
            self.assertEqual(code, 200, sg)
            skill_names = {s["name"] for s in sg["skills"]}
            self.assertEqual(len(sg["skills"]), 14)
            self.assertEqual(sg["counts"]["platform_capabilities"] + sg["counts"]["pluggable_skills"], 14)
            for s in sg["skills"]:
                self.assertIn(s["asset_kind"], ("platform_capability", "pluggable_skill"))
                self.assertTrue(s["summary_20zh"], s["name"])
                self.assertTrue(s["tags"], s["name"])
            for expected_skill in (
                "dataset-annotate-no-drop-audit",
                "gi-android-vulkan-capture",
                "gi-ohos-gles-csm4-capture",
                "human-driven-capture",
                "roco-android-gles-ue4-capture",
                "yh-vulkan-ue5-capture",
                "game-frame-capture",
                "phonefarm",
                "game_opt_loop",
            ):
                self.assertIn(expected_skill, skill_names)

            # Verify selective injection matches HM7.1 GI + universal audit, and explains unmatched skills!
            matched_names = {s["name"] for s in sg["simulation"]["matched_skills"]}
            unmatched_by_name = {s["name"]: s for s in sg["simulation"]["unmatched_skills"]}
            self.assertIn("gi-ohos-gles-csm4-capture", matched_names)
            self.assertIn("dataset-annotate-no-drop-audit", matched_names)
            self.assertNotIn("yh-vulkan-ue5-capture", matched_names)
            self.assertNotIn("roco-android-gles-ue4-capture", matched_names)
            self.assertNotIn("gi-android-vulkan-capture", matched_names)
            self.assertIn("yh-vulkan-ue5-capture", unmatched_by_name)
            self.assertIn("游戏", unmatched_by_name["yh-vulkan-ue5-capture"]["skip_reason_zh"])
            self.assertIn("异环", unmatched_by_name["yh-vulkan-ue5-capture"]["skip_reason_zh"])
            self.assertIn("G-RT1", sg["simulation"]["activated_gates"])

            # Verify live SQLite gate telemetry (un-evaluated gates return pass_rate=None, never fake 0/1!)
            gates_by_id = {g["id"]: g for g in sg["gates"]}
            self.assertEqual(gates_by_id["G-RT1"]["stats"]["pass"], 1)
            self.assertEqual(gates_by_id["G-RT9"]["stats"]["fail"], 1)
            self.assertIsNone(gates_by_id["G-RT8"]["stats"]["pass_rate"])
            self.assertIn("REDTEAM_SIGNOFF_HARD_LOCK", gates_by_id)
            self.assertGreaterEqual(sg["capture_modes"]["recent_job_counts"].get("human_only", 0), 1)
            self.assertEqual(len(sg["governance"]["lifecycle"]), 4)

            # 5. Verify capture_recipes truth source & dynamic `--manual-entry` mirror inspection + human_only guardrails!
            recipes_by_id = {r["recipe_id"]: r for r in sg["capture_recipes"]}
            self.assertEqual(set(recipes_by_id), {"gi-android-vulkan", "gi-ohos-gles-csm4", "yh-vulkan-ue5", "roco-android-gles-ue4"})
            # Without a synced experiments mirror, human_only_supported MUST be False (never fake available!).
            self.assertFalse(recipes_by_id["gi-android-vulkan"]["human_only_supported"])
            self.assertNotIn("human_only", recipes_by_id["gi-android-vulkan"]["argv_templates"])
            self.assertFalse(recipes_by_id["yh-vulkan-ue5"]["human_only_supported"])
            self.assertTrue(recipes_by_id["yh-vulkan-ue5"]["human_only_unavailable_reason_zh"])

            # Test real bare mirror toggle: old gi_replay.py (no --manual-entry) -> False; upgraded -> True!
            with tempfile.TemporaryDirectory() as td:
                work = Path(td) / "work"
                mirror = Path(td) / "experiments.git"
                work.mkdir()
                (work / "dataset").mkdir()
                subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
                subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=work, check=True)
                subprocess.run(["git", "config", "user.name", "CI"], cwd=work, check=True)
                (work / "dataset" / "gi_replay.py").write_text("# old version with --human-play only\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=work, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "old"], cwd=work, check=True)
                subprocess.run(["git", "init", "--bare", "-q", str(mirror)], check=True)
                subprocess.run(["git", "--git-dir", str(mirror), "fetch", "-q", str(work), "refs/heads/main:refs/experiments/heads/main"], check=True)

                svc_probe = skills_gates.SkillsGatesService(
                    jobs=type("J", (), {"experiment_mirror": str(mirror), "dispatch": None})(),
                    redteam_signoff=None,
                )
                snap_old = svc_probe.snapshot()
                gi_old = {r["recipe_id"]: r for r in snap_old["capture_recipes"]}["gi-android-vulkan"]
                self.assertTrue(gi_old["available"])
                self.assertFalse(gi_old["human_only_supported"])
                self.assertIn("--manual-entry", gi_old["human_only_unavailable_reason_zh"])
                self.assertNotIn("human_only", gi_old["argv_templates"])

                # Upgrade mirror commit to declare --human-play and --manual-entry in code (not comments!)
                (work / "dataset" / "gi_replay.py").write_text(
                    "import argparse\np = argparse.ArgumentParser()\n"
                    "p.add_argument('--human-play', action='store_true')\n"
                    "p.add_argument('--manual-entry', action='store_true')\n",
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "."], cwd=work, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "manual-entry"], cwd=work, check=True)
                subprocess.run(["git", "--git-dir", str(mirror), "fetch", "-q", str(work), "refs/heads/main:refs/experiments/heads/main"], check=True)
                svc_probe._exp_cache = None
                snap_new = svc_probe.snapshot()
                gi_new = {r["recipe_id"]: r for r in snap_new["capture_recipes"]}["gi-android-vulkan"]
                self.assertTrue(gi_new["human_only_supported"])
                self.assertIn("--manual-entry", gi_new["argv_templates"]["human_only"])
                self.assertIn("--human-play", gi_new["argv_templates"]["human_only"])

            # Direct unit check on server-side zero-AI-input enforcement (requires BOTH --human-play AND --manual-entry!)
            with self.assertRaises(ValueError):
                skills_gates.validate_human_only_command("adb", ["shell", "input", "tap", "100", "200"])
            with self.assertRaises(ValueError):
                skills_gates.validate_human_only_command("phonefarm", ["swipe", "0", "0", "1", "1"])
            with self.assertRaises(ValueError):
                skills_gates.validate_human_only_command("experiment", ["dataset/gi_replay.py", "SER", "--burst", "30", "--burst-pan", "0.2"])
            with self.assertRaises(ValueError):
                skills_gates.validate_human_only_command("experiment", ["dataset/yh_replay.py", "--frames", "10"])
            with self.assertRaises(ValueError):
                skills_gates.validate_human_only_command("experiment", ["dataset/gi_replay.py", "SER", "--so", "@layer", "--human-play"])
            # Valid human_only experiment command with BOTH --human-play AND --manual-entry passes cleanly
            skills_gates.validate_human_only_command(
                "experiment",
                ["dataset/gi_replay.py", "SER", "--so", "@layer", "--human-play", "--manual-entry", "--play-seconds", "600", "--interval", "12"],
            )
        finally:
            self._drain_caches()

    def test_r1_p1_superseded_partial_channels_alias_union_malformed_and_legacy_annotations(self):
        """Regression tests for R1 P1-1, P1-2, P1-3 and P2-5/P2-6."""
        try:
            png_ok = _make_png(64, 64)
            exr_dummy = b"\x76\x2f\x31\x01" + b"\x00" * 32

            # P1-2: mv + motion_vectors across different frames must union to 2/2 (full),
            # while albedo only on frame 1 must stay partial at leaf, modality, and game levels.
            jid_a = "d1d1d1d1d1d1"
            manifest_a = {
                "missing_channels": {
                    "albedo": "第 2 帧 albedo 丢失",
                },
                "frames": [
                    {
                        "job": jid_a, "frame": "1",
                        "tiers": {
                            "64x64": {
                                "tonemapped": {"path": f"job:{jid_a}:t.png", "bytes": len(png_ok)},
                                "mv": {"path": f"job:{jid_a}:mv.exr", "bytes": len(exr_dummy)},
                                "albedo": {"path": f"job:{jid_a}:a.png", "bytes": len(png_ok)},
                            }
                        },
                    },
                    {
                        "job": jid_a, "frame": "2",
                        "tiers": {
                            "64x64": {
                                "tonemapped": {"path": f"job:{jid_a}:t.png", "bytes": len(png_ok)},
                                "motion_vectors": {"path": f"job:{jid_a}:mv.exr", "bytes": len(exr_dummy)},
                            }
                        },
                    },
                ],
            }
            self._register_dataset(
                jid_a, "gi-v1-compact",
                game_id="com.miHoYo.Yuanshen", device="REDMAGIC NX809J",
                manifest_doc=manifest_a,
                png_files={"t.png": png_ok, "a.png": png_ok},
                extra_files={"mv.exr": exr_dummy},
            )

            # Register v2 that supersedes v1 (P1-1: default tree must exclude v1!).
            jid_b = "d2d2d2d2d2d2"
            manifest_b = {
                "missing_channels": {"albedo": "第 2 帧 albedo 丢失"},
                "frame_annotations": {
                    "1": {"flags": ["wall_clip"], "failed_gates": ["G-RT9"], "reason_zh": "贴墙"},
                },
                "frames": [
                    {
                        "job": jid_b, "frame": "1",
                        "tiers": {
                            "64x64": {
                                "tonemapped": {"path": f"job:{jid_b}:t.png", "bytes": len(png_ok)},
                                "mv": {"path": f"job:{jid_b}:mv.exr", "bytes": len(exr_dummy)},
                                "albedo": {"path": f"job:{jid_b}:a.png", "bytes": len(png_ok)},
                            }
                        },
                    },
                    {
                        "job": jid_b, "frame": "2",
                        "tiers": {
                            "64x64": {
                                "tonemapped": {"path": f"job:{jid_b}:t.png", "bytes": len(png_ok)},
                                "motion_vectors": {"path": f"job:{jid_b}:mv.exr", "bytes": len(exr_dummy)},
                            }
                        },
                    },
                ],
            }
            self._register_dataset(
                jid_b, "gi-v2-compact",
                game_id="com.miHoYo.Yuanshen", device="REDMAGIC NX809J",
                manifest_doc=manifest_b,
                png_files={"t.png": png_ok, "a.png": png_ok},
                extra_files={"mv.exr": exr_dummy},
            )
            code, sup = self.cli("POST", "/results/gi-v2-compact/supersedes", {"supersedes": ["gi-v1-compact"]})
            self.assertEqual(code, 200, sup)

            # P1-3: Register a dataset with malformed boolean quality_flags alongside healthy datasets.
            jid_bad = "d3d3d3d3d3d3"
            manifest_bad = {
                "frames": [
                    {
                        "job": jid_bad, "frame": "1",
                        "quality_pass": False,
                        "quality_flags": True,
                        "quality_failed_gates": 12345,
                        "quality_reason_zh": {"bad": 1},
                        "tiers": {
                            "64x64": {"tonemapped": {"path": f"job:{jid_bad}:t.png", "bytes": len(png_ok)}},
                        },
                    },
                ],
            }
            self._register_dataset(
                jid_bad, "gi-malformed-flags-compact",
                game_id="com.miHoYo.Yuanshen", device="HUAWEI LMR-AL00 (HarmonyOS 4.3)",
                manifest_doc=manifest_bad,
                png_files={"t.png": png_ok},
            )

            # P2-6: Pending raw dataset for 原神 on OpenHarmony 7.1 while compact exists on another OS.
            jid_raw = "d4d4d4d4d4d4"
            manifest_raw = {
                "frames": [
                    {
                        "job": jid_raw, "frame": "1",
                        "tiers": {
                            "64x64": {"tonemapped": {"path": f"job:{jid_raw}:t.png", "bytes": len(png_ok)}},
                        },
                    },
                ],
            }
            self._register_dataset(
                jid_raw, "gi-hm71-raw-pending",
                game_id="com.miHoYo.Yuanshen", device="HUAWEI Mate 70 Pro (OpenHarmony 7.1)",
                manifest_doc=manifest_raw,
                png_files={"t.png": png_ok},
            )
            # Also register a compact roco dataset on HM 7.1 so HM 7.1 branch is present in default tree.
            jid_rc = "d5d5d5d5d5d5"
            self._register_dataset(
                jid_rc, "roco-hm71-compact",
                game_id="com.tencent.nrc", device="HUAWEI Mate 70 Pro (OpenHarmony 7.1)",
                manifest_doc={
                    "frames": [{"job": jid_rc, "frame": "1", "tiers": {"64x64": {"tonemapped": {"path": f"job:{jid_rc}:t.png", "bytes": len(png_ok)}}}}]
                },
                png_files={"t.png": png_ok},
            )

            # Both /datasets/specs and /datasets/tree MUST return 200 without crashing on malformed flags!
            code, all_sp = self.cli("GET", "/datasets/specs")
            self.assertEqual(code, 200, all_sp)
            self.assertIn("gi-malformed-flags-compact", all_sp["items"])
            self.assertEqual(all_sp["items"]["gi-malformed-flags-compact"]["quality_annotations"]["flagged_frames"], 1)
            # Alias union check: mv + motion_vectors = 2/2 full!
            mv_ch = all_sp["items"]["gi-v2-compact"]["standard_channels"]["motion_vectors"]
            self.assertEqual(mv_ch["frames"], 2)
            self.assertTrue(mv_ch["all_frames"])
            self.assertEqual(mv_ch["coverage_state"], "full")
            # Legacy #264 top-level frame_annotations reflected in quality_annotations!
            v2_qa = all_sp["items"]["gi-v2-compact"]["quality_annotations"]
            self.assertTrue(v2_qa["available"])
            self.assertEqual(v2_qa["flagged_frames"], 1)
            self.assertEqual(v2_qa["failed_gates_counts"], {"G-RT9": 1})

            # Warm tree check (P1-1, P1-2, P1-3, P2-6)
            code, tree_def = self.web("GET", "/datasets/tree", steer=False)
            self.assertEqual(code, 200, tree_def)
            os_map = {n["os_key"]: n for n in tree_def["tree"]}
            rm_games = {g["game_key"]: g for g in os_map["android"]["games"]}
            rm_gi = rm_games["genshin"]
            # P1-1: v1 is superseded_by v2 -> default tree must only have v2 (total_sets=1, frames=2)
            rm_rids = [ds["result_id"] for m in rm_gi["modalities"] for ds in m["datasets"]]
            self.assertEqual(rm_rids, ["gi-v2-compact"])
            self.assertEqual(rm_gi["rollup"]["total_sets"], 1)
            self.assertEqual(rm_gi["rollup"]["total_frames"], 2)
            # P1-3: legacy frame_annotations counted in flagged_sets
            self.assertEqual(rm_gi["rollup"]["flagged_sets"], 1)
            # P1-2: albedo is partial (not complete!) at both modality and game level, and preserves missing reason
            game_albedo = {c["channel"]: c for c in rm_gi["channels"]}["albedo"]
            mod_albedo = {c["channel"]: c for c in rm_gi["modalities"][0]["channels"]}["albedo"]
            self.assertEqual(game_albedo["status"], "partial")
            self.assertEqual(mod_albedo["status"], "partial")
            self.assertIn("第 2 帧 albedo 丢失", game_albedo["missing_reasons"])
            self.assertIn("第 2 帧 albedo 丢失", mod_albedo["missing_reasons"])
            # Meanwhile motion_vectors (mv + motion_vectors union) is complete!
            game_mv = {c["channel"]: c for c in rm_gi["channels"]}["motion_vectors"]
            self.assertEqual(game_mv["status"], "complete")

            # include_superseded=1 brings v1 back!
            code, tree_sup = self.web("GET", "/datasets/tree?include_superseded=1", steer=False)
            self.assertEqual(code, 200, tree_sup)
            rm_gi_sup = {g["game_key"]: g for g in {n["os_key"]: n for n in tree_sup["tree"]}["android"]["games"]}["genshin"]
            rm_rids_sup = sorted(ds["result_id"] for m in rm_gi_sup["modalities"] for ds in m["datasets"])
            self.assertEqual(rm_rids_sup, ["gi-v1-compact", "gi-v2-compact"])
            self.assertEqual(rm_gi_sup["rollup"]["total_sets"], 2)

            # P2-6: HM 7.1 -> genshin has pending raw filtered out, MUST report filtered_raw_only (not no_registered_dataset!)
            hm_games = {g["game_key"]: g for g in os_map["openharmony-7.1"]["games"]}
            self.assertEqual(hm_games["genshin"]["empty_reason_code"], "filtered_raw_only")
            self.assertIn("include_raw=1", hm_games["genshin"]["missing_reason_zh"])
            # Unknown device state must report device_state_unknown (not device_offline!)
            unknown_tree = dataset_tree.build_dataset_tree(
                [],
                {},
                {},
                fleet_devices=[{"model": "HONOR AAP-AN00", "state": "mystery"}],
            )
            self.assertIsNone(unknown_tree["tree"][0]["devices"][0]["online"])
            code_u, reason_u = dataset_tree._empty_branch_reason(unknown_tree["tree"][0], "原神")
            self.assertEqual(code_u, "device_state_unknown")
            self.assertIn("未知", reason_u)

            # P2-5: Hot cache GET /datasets/tree must do ZERO per-dataset _row / source / _open_source and only 1 results.list!
            orig_list = self.jobs.results.list
            orig_row = self.jobs.results._row
            orig_source = self.jobs.results.source
            orig_open = self.jobs.results._open_source
            counts = {"list": 0, "row": 0, "source": 0, "open": 0}

            def _c_list(*a, **kw):
                counts["list"] += 1
                return orig_list(*a, **kw)

            def _c_row(*a, **kw):
                counts["row"] += 1
                return orig_row(*a, **kw)

            def _c_source(*a, **kw):
                counts["source"] += 1
                return orig_source(*a, **kw)

            def _c_open(*a, **kw):
                counts["open"] += 1
                return orig_open(*a, **kw)

            with (
                mock.patch.object(self.jobs.results, "list", side_effect=_c_list),
                mock.patch.object(self.jobs.results, "_row", side_effect=_c_row),
                mock.patch.object(self.jobs.results, "source", side_effect=_c_source),
                mock.patch.object(self.jobs.results, "_open_source", side_effect=_c_open),
            ):
                code, warm_tree = self.web("GET", "/datasets/tree", steer=False)
            self.assertEqual(code, 200, warm_tree)
            self.assertEqual(counts["list"], 1, counts)
            self.assertEqual(counts["row"], 0, counts)
            self.assertEqual(counts["source"], 0, counts)
            self.assertEqual(counts["open"], 0, counts)
        finally:
            self._drain_caches()

    def test_r1_p1_human_only_hardening_and_p2_mirror_png_quote(self):
        """Regression tests for R1 P1-4, P2-7, P2-8, P2-9, P2-10."""
        try:
            # P1-4: adb anti-bypass & read-only query allowlist
            blocked_adb = [
                ["shell", "/system/bin/monkey -p com.example 1"],
                ["shell", "/system/bin/input tap 1 2"],
                ["shell", "sendevent /dev/input/event0 1 2 3"],
                ["shell", "/vendor/bin/sendevent /dev/input/event0 1 2 3"],
                ["shell", "uinput /tmp/foo"],
                ["shell", "dd if=/tmp/ev of=/dev/input/event0"],
                ["shell", "cat /tmp/ev > /dev/uinput"],
                ["shell", "dumpsys battery; /system/bin/input tap 1 2"],
                ["shell", "sh -c 'input tap 1 2'"],
                ["-s", "SER", "shell", "monkey -p pkg 1"],
            ]
            for argv in blocked_adb:
                with self.subTest(blocked_adb=argv):
                    with self.assertRaises(ValueError):
                        skills_gates.validate_human_only_command("adb", argv)

            # Read-only adb queries MUST pass (no false positive on `dumpsys input`!)
            for argv in (
                ["shell", "dumpsys input"],
                ["shell", "dumpsys", "input"],
                ["-s", "SER", "shell", "dumpsys", "input"],
                ["shell", "sh -c 'dumpsys input'"],
                ["shell", "getprop", "ro.build.version.release"],
            ):
                with self.subTest(allowed_adb=argv):
                    skills_gates.validate_human_only_command("adb", argv)

            # P1-4: phonefarm leading global options cannot bypass subcommand check
            for argv in (
                ["--serial", "SER", "tap", "1", "2"],
                ["-s", "SER", "swipe", "1", "2", "3", "4"],
                ["--timeout", "30", "--serial=SER", "key", "HOME"],
                ["--serial", "SER", "shell", "/system/bin/input tap 1 2"],
            ):
                with self.subTest(blocked_pf=argv):
                    with self.assertRaises(ValueError):
                        skills_gates.validate_human_only_command("phonefarm", argv)
            skills_gates.validate_human_only_command("phonefarm", ["--serial", "SER", "status"])

            # P1-4: experiment forbidden flags, backslash normalization, unsupported recipes & auto-nav scripts
            blocked_exp = [
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--zoom-in", "1"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--roam"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--roam-far"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--revive"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--move", "run"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--move=orbit"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--burst-battle"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--burst", "10"],
                ["dataset\\gi_replay.py", "SER", "--human-play"],
                ["dataset/yh_replay.py", "SER", "--human-play", "--manual-entry"],
                ["dataset/roco_replay.py", "SER", "--human-play", "--manual-entry"],
                ["dataset/gi_gles_replay.py", "SER", "--human-play", "--manual-entry"],
                ["dataset/gi_enter.py", "SER"],
                ["dataset/gi_nav.py", "SER"],
            ]
            for argv in blocked_exp:
                with self.subTest(blocked_exp=argv):
                    with self.assertRaises(ValueError):
                        skills_gates.validate_human_only_command("experiment", argv)

            # Allowed experiment commands (including `--move none` / `--move=static` and backslash path with both flags)
            for argv in (
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--move", "none"],
                ["dataset/gi_replay.py", "SER", "--human-play", "--manual-entry", "--move=static"],
                ["dataset\\gi_replay.py", "SER", "--human-play", "--manual-entry"],
            ):
                with self.subTest(allowed_exp=argv):
                    skills_gates.validate_human_only_command("experiment", argv)

            # P2-7: bare mirror edge cases (empty dataset/, comment-only flags, invalid UTF-8 bytes)
            with tempfile.TemporaryDirectory() as td:
                work = Path(td) / "work"
                mirror = Path(td) / "experiments.git"
                work.mkdir()
                subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
                subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=work, check=True)
                subprocess.run(["git", "config", "user.name", "CI"], cwd=work, check=True)
                (work / "README.md").write_text("empty dataset dir\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=work, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "no-dataset"], cwd=work, check=True)
                subprocess.run(["git", "init", "--bare", "-q", str(mirror)], check=True)
                subprocess.run(["git", "--git-dir", str(mirror), "fetch", "-q", str(work), "refs/heads/main:refs/experiments/heads/main"], check=True)

                svc = skills_gates.SkillsGatesService(
                    jobs=type("J", (), {"experiment_mirror": str(mirror), "dispatch": None})(),
                    redteam_signoff=None,
                )
                snap_empty = svc.snapshot()
                for rec in snap_empty["capture_recipes"]:
                    self.assertFalse(rec["available"], rec["recipe_id"])
                    self.assertFalse(rec["human_only_supported"], rec["recipe_id"])

                # Comment-only mention of --human-play and --manual-entry MUST NOT enable human_only!
                (work / "dataset").mkdir()
                (work / "dataset" / "gi_replay.py").write_text(
                    "# TODO: add --human-play and --manual-entry later\nprint('ok')\n",
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "."], cwd=work, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "comment-only"], cwd=work, check=True)
                subprocess.run(["git", "--git-dir", str(mirror), "fetch", "-q", str(work), "refs/heads/main:refs/experiments/heads/main"], check=True)
                svc._exp_cache = None
                gi_comment = {r["recipe_id"]: r for r in svc.snapshot()["capture_recipes"]}["gi-android-vulkan"]
                self.assertTrue(gi_comment["available"])
                self.assertFalse(gi_comment["human_only_supported"])

                # Non-UTF-8 bytes in gi_replay.py must not raise UnicodeDecodeError and fail-closed to False.
                (work / "dataset" / "gi_replay.py").write_bytes(b"\xff\xfe\x80 # --human-play --manual-entry\n")
                subprocess.run(["git", "add", "."], cwd=work, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "bad-utf8"], cwd=work, check=True)
                subprocess.run(["git", "--git-dir", str(mirror), "fetch", "-q", str(work), "refs/heads/main:refs/experiments/heads/main"], check=True)
                svc._exp_cache = None
                gi_badutf8 = {r["recipe_id"]: r for r in svc.snapshot()["capture_recipes"]}["gi-android-vulkan"]
                self.assertTrue(gi_badutf8["available"])
                self.assertFalse(gi_badutf8["human_only_supported"])

            # P2-8: strict 33-byte PNG IHDR validation & no fake manifest size fallback on broken PNG
            import io
            self.assertIsNone(dataset_download.read_png_dimensions(io.BytesIO(b"broken")))
            # Truncated 24-byte header (missing IHDR fields + CRC)
            self.assertIsNone(dataset_download.read_png_dimensions(io.BytesIO(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\x00\x01\x00\x00\x00\x01\x00")))
            # Length-0 IHDR chunk
            self.assertIsNone(dataset_download.read_png_dimensions(io.BytesIO(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00IHDR" + b"\x00" * 17)))
            # Valid PNG returns exact (w, h)
            self.assertEqual(dataset_download.read_png_dimensions(io.BytesIO(_make_png(320, 240))), (320, 240))

            # Broken PNG served via ?inline=1 must omit X-Image-Width/X-Image-Height even if manifest declares [999, 888]!
            jid_brk = "e1e1e1e1e1e1"
            broken_bytes = b"broken"
            self._register_dataset(
                jid_brk, "gi-broken-png-compact",
                manifest_doc={
                    "frames": [{
                        "job": jid_brk, "frame": "1",
                        "tiers": {"64x64": {"tonemapped": {"path": f"job:{jid_brk}:b.png", "bytes": len(broken_bytes), "size": [999, 888]}}},
                    }]
                },
                png_files={"b.png": broken_bytes},
            )
            code, lst = self.web("GET", "/results/gi-broken-png-compact/download?list=1", steer=False)
            self.assertEqual(code, 200, lst)
            # P2-9: native_preview_url_template quotes result_id
            self.assertIn("/dash/api/results/gi-broken-png-compact/download?", lst["native_preview_url_template"])
            fname = lst["frames"][0]["name"]
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                conn.request(
                    "GET",
                    f"/dash/api/results/gi-broken-png-compact/download?frame={fname}&tier=64x64&channel=tonemapped&inline=1",
                    headers={"Cookie": self._dash_view_cookie()},
                )
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), broken_bytes)
                self.assertIsNone(resp.getheader("X-Image-Width"))
                self.assertIsNone(resp.getheader("X-Image-Height"))
            finally:
                conn.close()

            # P2-10: human-driven-capture SKILL.md example includes --manual-entry
            skill_md = (Path(__file__).resolve().parents[2] / "skills" / "human-driven-capture" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("--human-play --manual-entry", skill_md)
        finally:
            self._drain_caches()

    def test_r2_p1_cmd_input_eval_jobless_dup_frames_and_p2_strict_ast_combined_filter(self):
        """Regression tests for R2 P1-1, P1-2 and P2-3, P2-4, P2-5, P2-6."""
        try:
            # R2 P1-1: cmd input / eval / newline separation blocked; cmd power sleep & dumpsys input allowed
            for binname, argv in (
                ("adb", ["shell", "cmd", "input", "tap", "1", "2"]),
                ("adb", ["shell", "/system/bin/cmd", "input", "keyevent", "26"]),
                ("adb", ["shell", "dumpsys battery\ncmd input tap 1 2"]),
                ("adb", ["shell", "eval 'input tap 1 2'"]),
                ("adb", ["shell", "eval 'cmd input tap 1 2'"]),
                ("phonefarm", ["--serial", "TEST", "shell", "cmd input tap 1 2"]),
                ("phonefarm", ["--serial", "TEST", "shell", "dumpsys battery\neval 'input tap 1 2'"]),
            ):
                with self.subTest(blocked=(binname, argv)):
                    with self.assertRaises(ValueError):
                        skills_gates.validate_human_only_command(binname, argv)

            for binname, argv in (
                ("adb", ["shell", "cmd", "power", "sleep"]),
                ("adb", ["shell", "dumpsys", "input"]),
                ("adb", ["shell", "eval 'dumpsys input'"]),
                ("phonefarm", ["--serial", "TEST", "shell", "cmd power sleep"]),
            ):
                with self.subTest(allowed=(binname, argv)):
                    skills_gates.validate_human_only_command(binname, argv)

            # R2 P1-2: two jobless frames with same frame number (both row orders) must NOT cross-contaminate
            f_fail = {"frame": 7, "quality_pass": False, "quality_flags": ["wall_clip"], "tiers": {}}
            f_pass = {"frame": 7, "quality_pass": True, "tiers": {}}
            for order_name, pair in (("fail_first", [f_fail, f_pass]), ("pass_first", [f_pass, f_fail])):
                with self.subTest(order=order_name):
                    sp = dataset_specs.compute_specs({"frames": pair})
                    qa = sp["quality_annotations"]
                    self.assertEqual(qa["annotated_frames"], 2)
                    self.assertEqual(qa["passed_frames"], 1)
                    self.assertEqual(qa["flagged_frames"], 1)
                    self.assertEqual(qa["flags_counts"], {"wall_clip": 1})

            # Exact `name` matches while ambiguous bare `"7"` is ignored on jobless duplicate frame numbers
            sp_named = dataset_specs.compute_specs({
                "frame_annotations": {
                    "seg1/0007": {"flags": ["blur"]},
                    "7": {"flags": ["ambiguous_must_ignore"]},
                },
                "frames": [
                    {"name": "seg1/0007", "frame": 7, "tiers": {}},
                    {"name": "seg2/0007", "frame": 7, "quality_pass": True, "tiers": {}},
                ],
            })
            self.assertEqual(sp_named["quality_annotations"]["flagged_frames"], 1)
            self.assertEqual(sp_named["quality_annotations"]["passed_frames"], 1)
            self.assertEqual(sp_named["quality_annotations"]["flags_counts"], {"blur": 1})

            # R3 P1: order-invariant two-pass exclusive claiming for explicit `frame-0001`/`frame-0002` names
            # under BOTH `frame_annotations` and `quality_flags` top-level keys, forward and reversed order!
            f_n1 = {"name": "frame-0001", "frame": 7, "tiers": {}}
            f_n2 = {"name": "frame-0002", "frame": 7, "quality_pass": True, "tiers": {}}
            for top_key in ("frame_annotations", "quality_flags"):
                for order_name, pair in (("forward", [f_n1, f_n2]), ("reversed", [f_n2, f_n1])):
                    with self.subTest(top_key=top_key, order=order_name):
                        sp_ord = dataset_specs.compute_specs({
                            top_key: {"frame-0001": {"flags": ["blur"]}},
                            "frames": pair,
                        })
                        qa_ord = sp_ord["quality_annotations"]
                        self.assertEqual(qa_ord["passed_frames"], 1)
                        self.assertEqual(qa_ord["flagged_frames"], 1)
                        self.assertEqual(qa_ord["flags_counts"], {"blur": 1})
                        self.assertEqual(len(sp_ord["frame_annotations"]), 1)
                        self.assertEqual(sp_ord["frame_annotations"][0]["frame"], "frame-0001")

            # R4 P1: collision-free shared output keys when unnamed row's positional/bare key collides with explicit `name`
            row_a = {"name": "frame-0001", "frame": 7, "tiers": {}}
            row_b = {"frame": 7, "quality_pass": False, "quality_flags": ["wall_clip"], "tiers": {}}
            for order_name, pair in (("forward", [row_a, row_b]), ("reversed", [row_b, row_a])):
                with self.subTest(collision_case="frame-0001", order=order_name):
                    sp_col = dataset_specs.compute_specs({
                        "frame_annotations": {"frame-0001": {"flags": ["blur"]}},
                        "frames": pair,
                    })
                    fa_keys = [e["frame"] for e in sp_col["frame_annotations"]]
                    sample_keys = [e["frame"] for e in sp_col["quality_annotations"]["flagged_frames_sample"]]
                    self.assertEqual(len(fa_keys), 2)
                    self.assertEqual(len(set(fa_keys)), 2, fa_keys)
                    self.assertEqual(fa_keys, sample_keys)
                    self.assertIn("frame-0001", fa_keys)

            # Explicit name="7" vs unnamed bare frame=7 claiming "7" and "f7" (both orders!)
            row_n7 = {"name": "7", "frame": 1, "tiers": {}}
            row_b7 = {"frame": 7, "tiers": {}}
            for order_name, pair in (("forward", [row_n7, row_b7]), ("reversed", [row_b7, row_n7])):
                with self.subTest(collision_case="bare-7", order=order_name):
                    sp_7 = dataset_specs.compute_specs({
                        "frame_annotations": {"7": {"flags": ["blur"]}, "f7": {"flags": ["wall_clip"]}},
                        "frames": pair,
                    })
                    fa_keys = [e["frame"] for e in sp_7["frame_annotations"]]
                    sample_keys = [e["frame"] for e in sp_7["quality_annotations"]["flagged_frames_sample"]]
                    self.assertEqual(len(fa_keys), 2)
                    self.assertEqual(len(set(fa_keys)), 2, fa_keys)
                    self.assertEqual(fa_keys, sample_keys)
                    self.assertIn("7", fa_keys)

            # R2 P2-3: dataset-level passed=False with explicit flagged_frames=0 must NOT fabricate per-frame flags
            sp_ds_fail = dataset_specs.compute_specs({
                "quality_annotations": {
                    "dataset": {
                        "passed": False,
                        "failed_gates": ["G-RT6"],
                        "passed_frames": 2,
                        "flagged_frames": 0,
                    }
                },
                "frames": [{"frame": 1, "tiers": {}}, {"frame": 2, "tiers": {}}],
            })
            qa_ds = sp_ds_fail["quality_annotations"]
            self.assertFalse(qa_ds["passed"])
            self.assertEqual(qa_ds["passed_frames"], 2)
            self.assertEqual(qa_ds["flagged_frames"], 0)
            self.assertEqual(qa_ds["failed_gates_counts"], {"G-RT6": 1})
            # Tree rollup still flags the dataset (flagged_sets=1) without fabricating per-frame defects
            t_ds_fail = dataset_tree.build_dataset_tree(
                [{"result_id": "gi-ds-fail-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"}, "dataset": {"name": "ds", "frames": 2}}],
                {"gi-ds-fail-compact": sp_ds_fail},
                {"gi-ds-fail-compact": {"audit_status": "approved", "manifest_matches": True}},
            )
            self.assertEqual(t_ds_fail["summary"]["flagged_sets"], 1)

            # R2 P2-4: strict UTF-8 & ast.parse fail-closed on invalid UTF-8 bytes or SyntaxError
            with tempfile.TemporaryDirectory() as td:
                work = Path(td) / "work"
                mirror = Path(td) / "experiments.git"
                (work / "dataset").mkdir(parents=True)
                subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
                subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=work, check=True)
                subprocess.run(["git", "config", "user.name", "CI"], cwd=work, check=True)
                subprocess.run(["git", "init", "--bare", "-q", str(mirror)], check=True)
                svc = skills_gates.SkillsGatesService(
                    jobs=type("J", (), {"experiment_mirror": str(mirror), "dispatch": None})(),
                    redteam_signoff=None,
                )

                # Case A: real add_argument calls preceded by invalid UTF-8 byte in comment -> fail closed!
                (work / "dataset" / "gi_replay.py").write_bytes(
                    b"# \xff invalid utf8 comment\n"
                    b"import argparse\np = argparse.ArgumentParser()\n"
                    b"p.add_argument('--human-play', action='store_true')\n"
                    b"p.add_argument('--manual-entry', action='store_true')\n"
                )
                subprocess.run(["git", "add", "."], cwd=work, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "bad-utf8-with-args"], cwd=work, check=True)
                subprocess.run(["git", "--git-dir", str(mirror), "fetch", "-q", str(work), "refs/heads/main:refs/experiments/heads/main"], check=True)
                gi_u = {r["recipe_id"]: r for r in svc.snapshot()["capture_recipes"]}["gi-android-vulkan"]
                self.assertTrue(gi_u["available"])
                self.assertFalse(gi_u["human_only_supported"])

                # Case B: real add_argument calls + SyntaxError (unclosed paren) -> fail closed!
                (work / "dataset" / "gi_replay.py").write_text(
                    "import argparse\np = argparse.ArgumentParser()\n"
                    "p.add_argument('--human-play', action='store_true')\n"
                    "p.add_argument('--manual-entry', action='store_true')\n"
                    "broken(\n",
                    encoding="utf-8",
                )
                subprocess.run(["git", "add", "."], cwd=work, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "syntax-error"], cwd=work, check=True)
                subprocess.run(["git", "--git-dir", str(mirror), "fetch", "-q", str(work), "refs/heads/main:refs/experiments/heads/main"], check=True)
                svc._exp_cache = None
                gi_s = {r["recipe_id"]: r for r in svc.snapshot()["capture_recipes"]}["gi-android-vulkan"]
                self.assertTrue(gi_s["available"])
                self.assertFalse(gi_s["human_only_supported"])

            # R2 P2-5: empty branch filtered by BOTH superseded AND raw mentions both query flags
            t_combo = dataset_tree.build_dataset_tree(
                [
                    {"result_id": "gi-rm-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"}, "dataset": {"name": "a", "frames": 1}},
                    {"result_id": "gi-hm-raw-old", "superseded_by": "gi-hm-raw-new", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "HUAWEI Mate 70 Pro (OpenHarmony 7.1)"}, "dataset": {"name": "b", "frames": 1}},
                ],
                {},
                {},
                fleet_devices=[{"model": "HUAWEI LMR-AL10", "transport": "hdc", "online": True}],
            )
            hm_node = {n["os_key"]: n for n in t_combo["tree"]}["openharmony-7.1"]
            hm_gi = {g["game_key"]: g for g in hm_node["games"]}["genshin"]
            self.assertEqual(hm_gi["empty_reason_code"], "filtered_superseded_and_raw")
            self.assertIn("include_superseded=1", hm_gi["missing_reason_zh"])
            self.assertIn("include_raw=1", hm_gi["missing_reason_zh"])

            # R2 P2-6: stale v4 SQLite cache row is bypassed by CACHE_VERSION=5 and recomputed cleanly
            jid_v5 = "f1f1f1f1f1f1"
            png_ok = _make_png(64, 64)
            exr_dummy = b"\x76\x2f\x31\x01" + b"\x00" * 16
            self._register_dataset(
                jid_v5, "gi-v4-stale-compact",
                manifest_doc={
                    "frames": [
                        {"job": jid_v5, "frame": "1", "tiers": {"64x64": {"tonemapped": {"path": f"job:{jid_v5}:t.png", "bytes": len(png_ok)}, "mv": {"path": f"job:{jid_v5}:mv.exr", "bytes": len(exr_dummy)}}}},
                        {"job": jid_v5, "frame": "2", "tiers": {"64x64": {"tonemapped": {"path": f"job:{jid_v5}:t.png", "bytes": len(png_ok)}, "motion_vectors": {"path": f"job:{jid_v5}:mv.exr", "bytes": len(exr_dummy)}}}},
                    ]
                },
                png_files={"t.png": png_ok},
                extra_files={"mv.exr": exr_dummy},
            )
            # Inject a stale v4 row with wrong mv frame count=1 into SQLite, clear mem cache, and verify recompute!
            with self.jobs.dataset_specs._db(True) as db:
                db.execute(
                    "INSERT OR REPLACE INTO dataset_specs_cache (result_id, cache_version, manifest_sha256, qc_sha256, specs_json, computed_at) VALUES (?, ?, ?, ?, ?, ?)",
                    ("gi-v4-stale-compact", 4, "stale-sha", None, json.dumps({"frames": 2, "standard_channels": {"motion_vectors": {"frames": 1}}}), time.time()),
                )
            with self.jobs.dataset_specs._guard:
                self.jobs.dataset_specs._mem.clear()
                self.jobs.dataset_specs._mem_by_rid.clear()
            reloaded = self.jobs.dataset_specs.all_datasets(result_ids=["gi-v4-stale-compact"])["items"]["gi-v4-stale-compact"]
            self.assertEqual(reloaded["standard_channels"]["motion_vectors"]["frames"], 2)
        finally:
            self._drain_caches()

    def test_skills_scan_resolves_symlinked_release_layout(self):
        """Production center symlinks `harness-ops -> releases/<rel>/harness-ops`, while `phonefarm`
        and `game_opt_loop` live alongside `releases/` (or in configured `jobs.bins` cwds).
        Verifies: real symlink layout (all 14 real skills), independent `jobs.bins` cwd,
        independent `--data-dir` not shadowing sibling `phonefarm/skills`, and realpath dedup."""
        import os
        import shutil

        repo = Path(__file__).resolve().parents[3]
        with tempfile.TemporaryDirectory() as td:
            center = Path(td) / "center"
            rel = center / "releases" / "20261229T000000-deadbeef"
            shutil.copytree(repo / "harness-ops" / "skills", rel / "harness-ops" / "skills")
            shutil.copytree(repo / "phonefarm" / "skills", center / "phonefarm" / "skills")
            shutil.copytree(repo / "game_opt_loop" / "skills", center / "game_opt_loop" / "skills")
            # Real relative symlink matching ThinkCentre deployment (`harness-ops -> releases/<rel>/harness-ops`)
            os.symlink("releases/20261229T000000-deadbeef/harness-ops", center / "harness-ops")
            resolved_release_root = Path(os.path.realpath(center / "harness-ops")).parent

            # 1. Standard symlinked release layout recovers all 14 real skills without duplicates
            fake_jobs = type("J", (), {
                "root": str(center / "phonefarm"),
                "data_root": str(center / "phonefarm"),
                "bins": {
                    "phonefarm": ("/bin/true", str(center / "phonefarm")),
                    "game_opt_loop": ("/bin/true", str(center / "game_opt_loop")),
                },
                "experiment_mirror": None,
                "dispatch": None,
            })()
            svc = skills_gates.SkillsGatesService(jobs=fake_jobs, repo_root=str(resolved_release_root))
            got = svc.snapshot()["skills"]
            self.assertEqual(len(got), 14)
            self.assertEqual(len({s["name"] for s in got}), 14)

            # 2. Independent `--data-dir` (`center/runtime`) with its own `skills/` must NOT shadow sibling `center/phonefarm/skills`
            runtime_dir = center / "runtime"
            (runtime_dir / "skills" / "runtime-sample").mkdir(parents=True)
            (runtime_dir / "skills" / "runtime-sample" / "SKILL.md").write_text(
                "---\nname: runtime-sample\nlayer: platform\nsummary_20zh: 不应遮蔽\ntags: [stage:capture]\n---\n",
                encoding="utf-8",
            )
            fake_jobs_datadir = type("J", (), {
                "data_root": str(runtime_dir),
                "bins": {},
                "experiment_mirror": None,
                "dispatch": None,
            })()
            svc_dd = skills_gates.SkillsGatesService(jobs=fake_jobs_datadir, repo_root=str(resolved_release_root))
            got_dd = svc_dd.snapshot()["skills"]
            dd_names = {s["name"] for s in got_dd}
            self.assertEqual(len(got_dd), 14)
            self.assertNotIn("runtime-sample", dd_names)
            self.assertIn("phonefarm", dd_names)
            self.assertIn("game_opt_loop", dd_names)

            # 3. Standalone non-sibling `jobs.bins` cwd (unreachable via sibling lookup) is resolved cleanly
            isolated_gol = Path(td) / "external_opt"
            shutil.copytree(repo / "game_opt_loop" / "skills", isolated_gol / "skills")
            isolated_pf = Path(td) / "external_pf"
            shutil.copytree(repo / "phonefarm" / "skills", isolated_pf / "skills")
            fake_jobs_bins_only = type("J", (), {
                "data_root": str(Path(td) / "empty_runtime"),
                "bins": {
                    "phonefarm": ("/bin/true", str(isolated_pf)),
                    "game_opt_loop": ("/bin/true", str(isolated_gol)),
                },
                "experiment_mirror": None,
                "dispatch": None,
            })()
            svc_bins = skills_gates.SkillsGatesService(jobs=fake_jobs_bins_only, repo_root=str(resolved_release_root))
            got_bins = svc_bins.snapshot()["skills"]
            self.assertEqual(len(got_bins), 14)
            self.assertEqual(len({s["name"] for s in got_bins}), 14)

            # 4. Shared physical directory via symlink across two component entries deduplicates cleanly (cold & warm)
            shared_tools = Path(td) / "shared_tools"
            shutil.copytree(repo / "phonefarm" / "skills", shared_tools / "skills")
            shutil.copytree(repo / "game_opt_loop" / "skills" / "game_opt_loop", shared_tools / "skills" / "game_opt_loop")
            shared_link = Path(td) / "shared_tools_link"
            os.symlink(str(shared_tools), str(shared_link))
            fake_jobs_shared = type("J", (), {
                "data_root": str(Path(td) / "empty_runtime"),
                "bins": {
                    "phonefarm": ("/bin/true", str(shared_tools)),
                    "game_opt_loop": ("/bin/true", str(shared_link)),
                },
                "experiment_mirror": None,
                "dispatch": None,
            })()
            svc_shared = skills_gates.SkillsGatesService(jobs=fake_jobs_shared, repo_root=str(resolved_release_root))
            for _run in ("cold", "warm"):
                snap = svc_shared.snapshot(selected_tags=["stage:capture", "os:android"])
                self.assertEqual(len(snap["skills"]), 14, _run)
                self.assertEqual(len({s["name"] for s in snap["skills"]}), 14, _run)
                matched_pf = [m for m in snap["simulation"]["matched_skills"] if m["name"] == "phonefarm"]
                self.assertEqual(len(matched_pf), 1, _run)

    def test_http_gzip_negotiation_static_cache_and_mark_svg_versioning(self):
        """HTTP Gzip negotiation across JSON/HTML/JS/CSS, HEAD parity, q=0 opt-out, static gzip cache & mark.svg."""
        import dash as dash_mod

        auth_cookie = self._dash_view_cookie()

        def raw_req(method, path, headers=None):
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                conn.request(method, path, headers=headers or {})
                resp = conn.getresponse()
                body = resp.read()
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hdrs, body
            finally:
                conn.close()

        # 1. JSON API: without Accept-Encoding -> raw uncompressed bytes (backwards-compatible)
        st_raw, hdr_raw, body_raw = raw_req("GET", "/dash/api/skills-gates", {"Cookie": auth_cookie})
        self.assertEqual(st_raw, 200)
        self.assertNotIn("content-encoding", hdr_raw)
        self.assertIn("accept-encoding", hdr_raw.get("vary", "").lower())
        parsed_raw = json.loads(body_raw.decode("utf-8"))
        self.assertGreaterEqual(len(body_raw), 512)

        # 2. JSON API: with Accept-Encoding: gzip -> gzipped, smaller, Vary: Accept-Encoding, exact decompression
        st_gz, hdr_gz, body_gz = raw_req("GET", "/dash/api/skills-gates", {
            "Cookie": auth_cookie, "Accept-Encoding": "br, gzip;q=0.9",
        })
        self.assertEqual(st_gz, 200)
        self.assertEqual(hdr_gz.get("content-encoding"), "gzip")
        self.assertIn("accept-encoding", hdr_gz.get("vary", "").lower())
        self.assertLess(len(body_gz), len(body_raw))
        self.assertEqual(int(hdr_gz["content-length"]), len(body_gz))
        parsed_gz = json.loads(gzip.decompress(body_gz).decode("utf-8"))
        self.assertEqual(
            {k: v for k, v in parsed_gz.items() if k != "generated_at"},
            {k: v for k, v in parsed_raw.items() if k != "generated_at"},
        )

        # 3. gzip;q=0 explicitly refuses gzip
        st_q0, hdr_q0, body_q0 = raw_req("GET", "/dash/api/skills-gates", {
            "Cookie": auth_cookie, "Accept-Encoding": "gzip;q=0, br",
        })
        self.assertEqual(st_q0, 200)
        self.assertNotIn("content-encoding", hdr_q0)
        parsed_q0 = json.loads(body_q0.decode("utf-8"))
        self.assertEqual(
            {k: v for k, v in parsed_q0.items() if k != "generated_at"},
            {k: v for k, v in parsed_raw.items() if k != "generated_at"},
        )

        # 4. HEAD parity: sends Content-Encoding: gzip + compressed Content-Length, empty body
        st_head, hdr_head, body_head = raw_req("HEAD", "/dash/api/skills-gates", {
            "Cookie": auth_cookie, "Accept-Encoding": "gzip",
        })
        self.assertEqual(st_head, 200)
        self.assertEqual(hdr_head.get("content-encoding"), "gzip")
        self.assertGreater(int(hdr_head["content-length"]), 0)
        self.assertLess(int(hdr_head["content-length"]), len(body_raw))
        self.assertEqual(body_head, b"")

        # 5. Small payload (<512B, e.g. /health) is NOT gzipped
        st_sm, hdr_sm, body_sm = raw_req("GET", "/health", {"Accept-Encoding": "gzip"})
        self.assertEqual(st_sm, 200)
        self.assertNotIn("content-encoding", hdr_sm)
        self.assertLess(len(body_sm), 512)

        # 6. HTML page gzip + versioned mark.svg link (?v=<MARK_VERSION>)
        st_html, hdr_html, body_html = raw_req("GET", "/dash/datasets", {
            "Cookie": auth_cookie, "Accept-Encoding": "gzip",
        })
        self.assertEqual(st_html, 200)
        self.assertEqual(hdr_html.get("content-encoding"), "gzip")
        html_text = gzip.decompress(body_html).decode("utf-8")
        self.assertIn(f"/dash/static/mark.svg?v={dash_mod.MARK_VERSION}", html_text)

        # 7. Versioned static JS uses pre-compressed static gzip cache + immutable Cache-Control
        js_ver = dash_mod._asset_version("datasets.js")
        self.assertTrue(js_ver)
        st_js, hdr_js, body_js = raw_req("GET", f"/dash/static/datasets.js?v={js_ver}", {
            "Cookie": auth_cookie, "Accept-Encoding": "gzip",
        })
        self.assertEqual(st_js, 200)
        self.assertEqual(hdr_js.get("content-encoding"), "gzip")
        self.assertEqual(hdr_js.get("cache-control"), "private, max-age=31536000, immutable")
        self.assertIn("accept-encoding", hdr_js.get("vary", "").lower())
        self.assertIn("HGCatalog", gzip.decompress(body_js).decode("utf-8"))
        # Second hot hit reuses cached gzip bytes without invoking gzip.compress again
        with mock.patch("dash.gzip.compress", side_effect=AssertionError("expected static gzip cache hit")), \
                mock.patch("node_service.gzip.compress", side_effect=AssertionError("should not re-compress")):
            st_js2, hdr_js2, body_js2 = raw_req("GET", f"/dash/static/datasets.js?v={js_ver}", {
                "Cookie": auth_cookie, "Accept-Encoding": "gzip",
            })
        self.assertEqual(st_js2, 200)
        self.assertEqual(hdr_js2.get("content-encoding"), "gzip")
        self.assertEqual(body_js2, body_js)

        # 8. mark.svg supports ?v=<hash> ASSET_CACHE + ETag + 304 Not Modified (RFC 9110 §8.6 omits Content-Length on 304)
        st_m, hdr_m, body_m = raw_req("GET", f"/dash/static/mark.svg?v={dash_mod.MARK_VERSION}")
        self.assertEqual(st_m, 200)
        self.assertEqual(hdr_m.get("cache-control"), "private, max-age=31536000, immutable")
        self.assertEqual(hdr_m.get("etag"), f'"{dash_mod.MARK_VERSION}"')
        self.assertEqual(body_m, dash_mod.DASH_MARK)
        st_m304, hdr_m304, body_m304 = raw_req("GET", f"/dash/static/mark.svg?v={dash_mod.MARK_VERSION}", {
            "If-None-Match": hdr_m["etag"],
        })
        self.assertEqual(st_m304, 304)
        self.assertNotIn("content-length", hdr_m304)
        self.assertEqual(body_m304, b"")

        # 9. Range requests skip gzip on both dynamic JSON and pre-compressed static JS; malformed q=inf/nan rejected
        st_rj, hdr_rj, body_rj = raw_req("GET", "/dash/api/skills-gates", {
            "Cookie": auth_cookie, "Accept-Encoding": "gzip", "Range": "bytes=0-1023",
        })
        self.assertEqual(st_rj, 200)
        self.assertNotIn("content-encoding", hdr_rj)
        self.assertGreaterEqual(len(body_rj), 512)
        st_rs, hdr_rs, body_rs = raw_req("GET", f"/dash/static/datasets.js?v={js_ver}", {
            "Cookie": auth_cookie, "Accept-Encoding": "gzip", "Range": "bytes=0-1023",
        })
        self.assertEqual(st_rs, 200)
        self.assertNotIn("content-encoding", hdr_rs)
        self.assertIn("HGCatalog", body_rs.decode("utf-8"))
        st_inf, hdr_inf, _ = raw_req("GET", "/dash/api/skills-gates", {
            "Cookie": auth_cookie, "Accept-Encoding": "gzip;q=inf",
        })
        self.assertEqual(st_inf, 200)
        self.assertNotIn("content-encoding", hdr_inf)

    def test_sample_thumbnails_etag_304_cache_and_lossless_inline_untouched(self):
        """Sample URLs carry thumb=1, ?thumb=1 sends 480px JPEG + ETag + 304 + max-age=300, while ?inline=1 stays lossless."""
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is required for thumbnail compression verification")

        # Create an opaque 1600x900 RGBA PNG (common game/Android capture format) + a translucent RGBA PNG
        buf_opaque = io.BytesIO()
        Image.new("RGBA", (1600, 900), (60, 120, 200, 255)).save(buf_opaque, "PNG")
        opaque_rgba_png = buf_opaque.getvalue()
        buf_alpha = io.BytesIO()
        Image.new("RGBA", (1000, 500), (60, 120, 200, 128)).save(buf_alpha, "PNG")
        translucent_png = buf_alpha.getvalue()

        jid = "e1e1e1e1e1e1"
        out = Path(self.jobs.path(jid, "out"))
        out.mkdir(parents=True, exist_ok=True)
        (out / "preview_hr.png").write_bytes(opaque_rgba_png)
        (out / "ui_alpha.png").write_bytes(translucent_png)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})
        aid = "9" * 32
        self.jobs.research.upload_attachment(aid, "sheet.png", "image/png", opaque_rgba_png)

        self.assertEqual(self.cli("POST", "/results", {
            "schema": "phonefarm/result@1",
            "result_id": "gi-thumb-cache-test-compact",
            "title": "gi-thumb-cache-test-compact",
            "job_id": jid,
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["fixture"],
            "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
            "sources": [
                {"name": "preview_hr.png", "kind": "job_output", "job_id": jid, "path": "preview_hr.png"},
            ],
            "dataset": {"name": "gi-thumb-cache", "version": "compact", "pairing": "real", "frames": 1},
        })[0], 201)
        self.assertEqual(self.cli("POST", "/results", {
            "schema": "phonefarm/result@1",
            "result_id": "gi-thumb-att-test-compact",
            "title": "gi-thumb-att-test-compact",
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["fixture"],
            "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
            "sources": [
                {"name": "sheet.png", "kind": "attachment", "attachment_id": aid, "filename": "sheet.png", "local_path": "qa/sheet.png"},
            ],
            "dataset": {"name": "gi-thumb-att", "version": "compact", "pairing": "real", "frames": 1},
        })[0], 201)

        # 1. /dash/api/datasets/samples appends thumb=1 to both job_output and attachment URLs
        code, sm = self.web("GET", "/datasets/samples", steer=False)
        self.assertEqual(code, 200, sm)
        job_sample_url = sm["items"]["gi-thumb-cache-test-compact"][0]["url"]
        att_sample_url = sm["items"]["gi-thumb-att-test-compact"][0]["url"]
        self.assertIn("thumb=1", job_sample_url)
        self.assertIn("thumb=1", att_sample_url)

        auth_cookie = self._dash_view_cookie()

        def raw_req(path, headers=None):
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                hdrs = {"Cookie": auth_cookie, "X-Expected-Node-ID": self.node_id, **(headers or {})}
                conn.request("GET", path, headers=hdrs)
                resp = conn.getresponse()
                body = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
            finally:
                conn.close()

        # 2. Job output ?thumb=1: opaque RGBA -> 480px JPEG, Cache-Control: private, max-age=300, ETag, not gzipped
        st, hdrs, body = raw_req(job_sample_url, {"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "image/jpeg")
        self.assertEqual(hdrs.get("cache-control"), "private, max-age=300")
        self.assertNotIn("content-encoding", hdrs)
        self.assertTrue(hdrs.get("etag"))
        self.assertEqual(Image.open(io.BytesIO(body)).size, (480, 270))

        # 3. If-None-Match -> 304 Not Modified (no Content-Length per RFC 9110 §8.6), taking precedence over Range (§14.2)
        st304, hdrs304, body304 = raw_req(job_sample_url, {"If-None-Match": hdrs["etag"]})
        self.assertEqual(st304, 304)
        self.assertNotIn("content-length", hdrs304)
        self.assertEqual(body304, b"")
        self.assertEqual(hdrs304.get("etag"), hdrs["etag"])
        self.assertEqual(hdrs304.get("cache-control"), "private, max-age=300")
        for rng in ("bytes=2-15", "bytes=999999-1000010"):
            st_rng304, hdrs_rng304, body_rng304 = raw_req(job_sample_url, {
                "If-None-Match": hdrs["etag"], "Range": rng,
            })
            self.assertEqual(st_rng304, 304, rng)
            self.assertNotIn("content-length", hdrs_rng304, rng)
            self.assertEqual(body_rng304, b"", rng)

        # 3b. Small WebP (<=480px, no resize needed) still gets image/webp + max-age=300 + ETag + 304
        buf_webp = io.BytesIO()
        Image.new("RGB", (60, 25), (10, 180, 90)).save(buf_webp, "WEBP")
        small_webp = buf_webp.getvalue()
        (out / "tiny.webp").write_bytes(small_webp)
        webp_url = f"/dash/api/jobs/{jid}/out?path=tiny.webp&thumb=1"
        st_w, hdrs_w, body_w = raw_req(webp_url)
        self.assertEqual(st_w, 200)
        self.assertEqual(hdrs_w.get("content-type"), "image/webp")
        self.assertEqual(hdrs_w.get("cache-control"), "private, max-age=300")
        self.assertEqual(body_w, small_webp)
        st_w304, hdrs_w304, body_w304 = raw_req(webp_url, {"If-None-Match": hdrs_w["etag"]})
        self.assertEqual(st_w304, 304)
        self.assertNotIn("content-length", hdrs_w304)
        self.assertEqual(body_w304, b"")

        # 4. Translucent RGBA PNG stays PNG (preserves transparency) with max-age=300
        st_a, hdrs_a, body_a = raw_req(f"/dash/api/jobs/{jid}/out?path=ui_alpha.png&thumb=1")
        self.assertEqual(st_a, 200)
        self.assertEqual(hdrs_a.get("content-type"), "image/png")
        self.assertEqual(hdrs_a.get("cache-control"), "private, max-age=300")
        self.assertEqual(Image.open(io.BytesIO(body_a)).mode, "RGBA")

        # 5. Attachment ?thumb=1 -> 480px JPEG + ETag + 304 + max-age=300
        st_at, hdrs_at, body_at = raw_req(att_sample_url)
        self.assertEqual(st_at, 200)
        self.assertEqual(hdrs_at.get("content-type"), "image/jpeg")
        self.assertEqual(hdrs_at.get("cache-control"), "private, max-age=300")
        self.assertEqual(Image.open(io.BytesIO(body_at)).size, (480, 270))
        st_at304, _, body_at304 = raw_req(att_sample_url, {"If-None-Match": hdrs_at["etag"]})
        self.assertEqual(st_at304, 304)
        self.assertEqual(body_at304, b"")

        # 6. Original download without ?thumb=1 stays lossless PNG with Cache-Control: no-store
        st_orig, hdrs_orig, body_orig = raw_req(f"/dash/api/jobs/{jid}/out?path=preview_hr.png")
        self.assertEqual(st_orig, 200)
        self.assertEqual(hdrs_orig.get("content-type"), "image/png")
        self.assertEqual(hdrs_orig.get("cache-control"), "no-store")
        self.assertEqual(body_orig, opaque_rgba_png)

    def test_startup_fleet_warmup_nonblocking_and_modality_difference_summary(self):
        """Cold-start async fleet warmup is non-blocking, skips clean nodes & slow leases; modality summary is consistent."""
        import node_fleet
        import node_service

        # 1a. Clean node with zero known local devices does NOT invoke warmup_once at startup (preserves node_launch contract)
        warm_calls = []
        clean_fleet = type("F", (), {
            "_last_seen": {},
            "warmup_once": lambda self: (warm_calls.append("clean") or True),
        })()
        self.assertFalse(node_service._warmup_fleet_async(clean_fleet))
        self.assertEqual(warm_calls, [])

        # 1b. Node with previously seen devices invokes warmup_once; errors are swallowed safely
        known_fleet = type("F", (), {
            "_last_seen": {"DEV1": 1700000000.0},
            "warmup_once": lambda self: (warm_calls.append("known") or True),
        })()
        self.assertTrue(node_service._warmup_fleet_async(known_fleet))
        self.assertEqual(warm_calls, ["known"])
        self.assertFalse(node_service._warmup_fleet_async(None))
        logs = []
        broken = type("B", (), {
            "_last_seen": {"DEV1": 1700000000.0},
            "warmup_once": lambda self: (_ for _ in ()).throw(RuntimeError("boom")),
        })()
        self.assertFalse(node_service._warmup_fleet_async(broken, log_fn=logs.append))
        self.assertTrue(any("boom" in msg for msg in logs))

        # 1c. Real FleetState.warmup_once() returns immediately even with slow lease reader & never calls cleaner
        slow_leases = mock.Mock()
        slow_leases.bins = {"phonefarm": ("/bin/true", str(self.tmp))}
        slow_leases.env = {}
        slow_leases.snapshot.side_effect = AssertionError("warmup_once must not call leases.snapshot synchronously or in warmup")
        fs = node_fleet.FleetState(str(self.tmp), None, str(self.tmp / "shots"), lease_state=slow_leases)
        fs.cleaner = mock.Mock()
        fs.cleaner.run.side_effect = AssertionError("warmup_once must not invoke cleaner")
        done_ev = threading.Event()
        sample_payload = {"schema": "phonefarm/fleet@1", "observation": "sampled",
                          "devices": [{"serial": "DEV1", "online": True, "state": "device"}], "notes": []}

        def fake_sample(command, cwd, env):
            self.assertNotIn("--screenshot-dir", command)
            done_ev.set()
            return sample_payload, None, None

        try:
            with mock.patch.object(node_fleet.FleetState, "_sample", staticmethod(fake_sample)):
                t0 = time.monotonic()
                self.assertTrue(fs.warmup_once())
                self.assertLess(time.monotonic() - t0, 0.2)
                self.assertTrue(done_ev.wait(timeout=3.0))
                deadline = time.monotonic() + 3.0
                while fs._sampled_at is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertIsNotNone(fs._sampled_at)
                self.assertEqual(fs._fleet["devices"][0]["serial"], "DEV1")
                # Second call is a no-op once warmed
                self.assertFalse(fs.warmup_once())
            slow_leases.snapshot.assert_not_called()
            fs.cleaner.run.assert_not_called()
        finally:
            fs.close()

        # 2. Multi-set modality builds a 100% factual difference summary from real dataset names, frames, and devices
        tree_multi = dataset_tree.build_dataset_tree(
            [
                {"result_id": "gi-hm71-burst-a-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "HUAWEI Mate 70 Pro (OpenHarmony 7.1)"},
                 "dataset": {"name": "纯血鸿蒙 7.1 GLES 原神璃月层岩巨渊地表 CSM 4096² 精简集", "frames": 19}},
                {"result_id": "gi-hm71-burst-b-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "HUAWEI Mate 70 Pro (OpenHarmony 7.1)"},
                 "dataset": {"name": "纯血鸿蒙 7.1 GLES 原神稻妻镇守之森 CSM 4096² 精简集", "frames": 23}},
                {"result_id": "gi-hm71-burst-c-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "HUAWEI Mate 70 Pro (OpenHarmony 7.1)"},
                 "dataset": {"name": "纯血鸿蒙 7.1 GLES 原神龙脊雪山 CSM 4096² 精简集", "frames": 15}},
                {"result_id": "gi-hm71-stereo-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "HUAWEI Mate 70 Pro (OpenHarmony 7.1)"},
                 "dataset": {"name": "纯血鸿蒙 7.1 GLES 原神立体双目示例", "frames": 10}},
            ],
            {},
            {
                "gi-hm71-burst-a-compact": {"audit_status": "approved", "manifest_matches": True},
                "gi-hm71-burst-b-compact": {"audit_status": "approved", "manifest_matches": True},
                "gi-hm71-burst-c-compact": {"audit_status": "approved", "manifest_matches": True},
            },
        )
        oh_games = {g["game_key"]: g for g in tree_multi["tree"][0]["games"]}
        mods = {m["modality_key"]: m for m in oh_games["genshin"]["modalities"]}
        burst_mod = mods["burst"]
        self.assertEqual(burst_mod["variants_summary"]["total_sets"], 3)
        self.assertEqual(burst_mod["variants_summary"]["frames_min"], 15)
        self.assertEqual(burst_mod["variants_summary"]["frames_max"], 23)
        self.assertIn("璃月层岩巨渊地表", burst_mod["difference_summary_zh"])
        self.assertIn("稻妻镇守之森", burst_mod["difference_summary_zh"])
        self.assertIn("15–23 帧", burst_mod["difference_summary_zh"])
        # Single-set modality has no multi-set difference summary (None)
        self.assertIsNone(mods["stereo"]["difference_summary_zh"])

        # 3. Mixed 1 approved + 1 pending stays consistent with total_sets=2 (never says "共 1 个独立批次")
        tree_mixed = dataset_tree.build_dataset_tree(
            [
                {"result_id": "gi-rm-burst-1-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                 "dataset": {"name": "原神蒙德广场连拍", "frames": 12}},
                {"result_id": "gi-rm-burst-2-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                 "dataset": {"name": "原神稻妻海岸连拍", "frames": 39}},
            ],
            {},
            {"gi-rm-burst-1-compact": {"audit_status": "approved", "manifest_matches": True}},
        )
        mixed_mod = tree_mixed["tree"][0]["games"][0]["modalities"][0]
        self.assertEqual(mixed_mod["variants_summary"]["total_sets"], 2)
        self.assertEqual(mixed_mod["variants_summary"]["frames_min"], 12)
        self.assertEqual(mixed_mod["variants_summary"]["frames_max"], 39)
        self.assertNotIn("共 1 个", mixed_mod["difference_summary_zh"])
        self.assertIn("12–39 帧", mixed_mod["difference_summary_zh"])
        self.assertIn("其中已三签 1/2 套", mixed_mod["difference_summary_zh"])

        # 4. Batch-only names never falsely assert distinct scenes; identical names fall back to factual stats
        tree_batch = dataset_tree.build_dataset_tree(
            [
                {"result_id": "ds-gen-1-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                 "dataset": {"name": "原神蒙德 batch 0", "frames": 10}},
                {"result_id": "ds-gen-2-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                 "dataset": {"name": "原神蒙德 batch 1", "frames": 20}},
            ],
            {}, {},
        )
        batch_mod = tree_batch["tree"][0]["games"][0]["modalities"][0]
        self.assertEqual(batch_mod["modality_key"], "general")
        self.assertIn("共 2 个批次", batch_mod["difference_summary_zh"])
        self.assertNotIn("不同场景", batch_mod["difference_summary_zh"])
        self.assertIn("10–20 帧", batch_mod["difference_summary_zh"])
        # Verify datasets.js aligns `general` modality key ("通用场景集" -> "通用场景")
        datasets_js = (Path(__file__).resolve().parents[1] / "dash_static" / "datasets.js").read_text(encoding="utf-8")
        self.assertIn("type.modality_key === 'general' ? '通用场景' : type.modality_label", datasets_js)

        tree_same = dataset_tree.build_dataset_tree(
            [
                {"result_id": "ds-burst-1-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                 "dataset": {"name": "原神测试集", "frames": 10}},
                {"result_id": "ds-burst-2-compact", "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                 "dataset": {"name": "原神测试集", "frames": 20}},
            ],
            {}, {},
        )
        same_mod = tree_same["tree"][0]["games"][0]["modalities"][0]
        self.assertIn("10–20 帧", same_mod["difference_summary_zh"])
        self.assertNotIn("含 ", same_mod["difference_summary_zh"])

    def test_blind_audit_blitz_performance_caching_truth_and_chinese_labels(self):
        """Regression tests for Blind-Audit Backend Blitz:
        1. dataset_compact._compact_jobs_for SQL filter skips unrelated jobs;
        2. /dash/api/datasets/samples memory cache avoids rescanning on warm tab switches;
        3. /dash/api/command default 7-day window + job_stats + ?all=1 opt-in + versioned command-*.js ES imports;
        4. ?inline=1 lossless 1440p private max-age=86400 + 304, JSON source gzip + ETag + 304;
        5. Ghost busy_devices excluded, G-RT6 pass_pct=94.5 (no double-rounding), task_counts & superseded_count;
        6. Honest inferred missing_channels, Chinese skip_reason_zh, and public model/GPU metadata."""
        import dash as dash_mod
        import dash_command
        import fleet_health

        auth_cookie = self._dash_view_cookie()

        def raw_req(path, headers=None):
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                hdrs = {"Cookie": auth_cookie, "X-Expected-Node-ID": self.node_id, **(headers or {})}
                conn.request("GET", path, headers=hdrs)
                resp = conn.getresponse()
                body = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
            finally:
                conn.close()

        # 1. Versioned ES imports in command.js & static fast-path shell.js/shell.css
        st_cmdjs, hdr_cmdjs, body_cmdjs = raw_req(
            f"/dash/static/command.js?v={dash_mod._asset_version('command.js')}",
            {"Accept-Encoding": "gzip"},
        )
        self.assertEqual(st_cmdjs, 200)
        self.assertEqual(hdr_cmdjs.get("content-encoding"), "gzip")
        cmdjs_text = gzip.decompress(body_cmdjs).decode("utf-8")
        util_ver = dash_mod._asset_version("command-util.js")
        self.assertIn(f"./command-util.js?v={util_ver}", cmdjs_text)
        # Fast-path shell.js does not wake background sampling
        self.board.last_view = 0
        self.board.wake.clear()
        st_sh, _, _ = raw_req("/dash/static/shell.js")
        self.assertEqual(st_sh, 200)
        self.assertEqual(self.board.last_view, 0)
        self.assertFalse(self.board.wake.is_set())

        # 2. /dash/api/command default 7-day window + job_stats + ?all=1 opt-in
        now_ts = time.time()
        old_jid, new_jid = "111111111111", "222222222222"
        for jid, ts, phone_write in ((old_jid, now_ts - 30 * 86400, True), (new_jid, now_ts - 3600, False)):
            out_dir = Path(self.jobs.path(jid, "out"))
            out_dir.mkdir(parents=True, exist_ok=True)
            self.jobs._write_meta(jid, {
                "id": jid, "bin": "custom", "argv": ["run"], "actor_id": "tester",
                "research_id": "sr-blitz", "started": ts, "ended": ts + 10, "exit": 0,
                "state": "finished", "phase": "finished", "outcome": "succeeded",
                "device_access": "write" if phone_write else "none",
            })
        self.assertEqual(self.web("POST", "/research-state/research/sr-blitz", core.CoreFlowTests.write(
            "create-sr-blitz", {"title": "Blitz 测试", "objective": "窗口验证"}))[0], 201)
        code_def, cmd_def = self.web("GET", "/command", steer=False)
        self.assertEqual(code_def, 200, cmd_def)
        def_ids = {j["id"] for j in cmd_def["jobs"]}
        self.assertIn(new_jid, def_ids)
        self.assertNotIn(old_jid, def_ids)
        self.assertGreaterEqual(cmd_def["job_stats"]["total_jobs"], 2)
        self.assertGreaterEqual(cmd_def["job_stats"]["phone_jobs"], 1)
        self.assertEqual(cmd_def["job_stats"]["by_research"].get("sr-blitz"), 2)
        self.assertTrue(cmd_def["job_stats"]["truncated"])
        self.assertEqual(cmd_def["job_stats"]["window_days"], 7)
        code_all, cmd_all = self.web("GET", "/command?all=1", steer=False)
        self.assertEqual(code_all, 200, cmd_all)
        all_ids = {j["id"] for j in cmd_all["jobs"]}
        self.assertIn(old_jid, all_ids)
        self.assertIn(new_jid, all_ids)
        self.assertFalse(cmd_all["job_stats"]["truncated"])
        # Invalid days queries -> strict 400 (empty, 0, negative, >365, duplicate, non-int)
        for bad_q in ("days=abc", "days=", "days=0", "days=-1", "days=366", "days=1&days=2"):
            self.assertEqual(self.web("GET", f"/command?{bad_q}", steer=False)[0], 400, bad_q)

        # 3. /dash/api/datasets/samples memory cache + ?inline=1 max-age=86400 + 304 + JSON source gzip/304
        png_1440 = _make_png(3184, 1440)
        jid_ds = "333333333333"
        manifest_doc = {
            "notes_pad": "x" * 900,  # ensure dataset-manifest.json exceeds _GZIP_MIN_BYTES (512 B)
            "frames": [{
                "job": jid_ds, "frame": "1",
                "tiers": {
                    "3184x1440": {
                        "tonemapped": {"path": f"job:{jid_ds}:t.png", "bytes": len(png_1440), "size": [3184, 1440]},
                        "depth": {"path": f"job:{jid_ds}:d.exr", "bytes": 16},
                        "albedo": {"path": f"job:{jid_ds}:a.png", "bytes": len(png_1440)},
                        "normal": {"path": f"job:{jid_ds}:n.png", "bytes": len(png_1440)},
                        "material": {"path": f"job:{jid_ds}:m.png", "bytes": len(png_1440)},
                    },
                },
            }],
        }
        self._register_dataset(
            jid_ds, "gi-blitz-inferred-compact",
            game_id="com.miHoYo.Yuanshen", device="HUAWEI LMR-AL10",
            manifest_doc=manifest_doc,
            png_files={"t.png": png_1440, "a.png": png_1440, "n.png": png_1440, "m.png": png_1440},
            extra_files={"d.exr": b"\x76\x2f\x31\x01" + b"\x00" * 12},
        )
        # Explicit missing_channels stays empty (zero backend fabrication); hints live separately
        sp = self.web("GET", "/datasets/specs", steer=False)[1]["items"]["gi-blitz-inferred-compact"]
        self.assertEqual(sp["missing_channels"], {})
        self.assertIn("lit_hdr", sp["missing_channel_hints"])
        self.assertIn("ui_layer", sp["missing_channel_hints"])
        # Warm /datasets/samples uses real SQLite dataset_version_stamps() and caches cleanly
        stamps_live = self.jobs.results.dataset_version_stamps()
        self.assertIn("gi-blitz-inferred-compact", stamps_live)
        self.assertIsNotNone(stamps_live["gi-blitz-inferred-compact"][1])
        self.assertEqual(self.web("GET", "/datasets/samples", steer=False)[0], 200)
        with mock.patch("dataset_samples.samples", side_effect=AssertionError("expected samples cache hit")):
            self.assertEqual(self.web("GET", "/datasets/samples", steer=False)[0], 200)
        # Changing dataset_version_stamps() invalidates the cache on the very next read
        with mock.patch.object(self.jobs.results, "dataset_version_stamps",
                               return_value={"gi-blitz-inferred-compact": (now_ts, "changed-digest")}), \
                mock.patch("dataset_samples.samples", return_value=[]) as mocked_samples:
            self.assertEqual(self.web("GET", "/datasets/samples", steer=False)[0], 200)
            self.assertGreaterEqual(mocked_samples.call_count, 1)
        # ?inline=1 lossless 1440p gets private, max-age=86400 + ETag + 304 (without Content-Length)
        f0 = self.web("GET", "/results/gi-blitz-inferred-compact/download?list=1", steer=False)[1]["frames"][0]["name"]
        in_url = f"/dash/api/results/gi-blitz-inferred-compact/download?frame={f0}&tier=3184x1440&channel=tonemapped&inline=1"
        st_in, hin, bin_body = raw_req(in_url)
        self.assertEqual(st_in, 200)
        self.assertEqual(hin.get("cache-control"), "private, max-age=86400")
        self.assertEqual(bin_body, png_1440)
        st_in304, hin304, bin304 = raw_req(in_url, {"If-None-Match": hin["etag"]})
        self.assertEqual(st_in304, 304)
        self.assertNotIn("content-length", hin304)
        self.assertEqual(bin304, b"")
        # File-backed JSON source: distinct weak gzip ETag vs strong identity ETag (RFC 9110 §8.8.3.3 & §15.4.5)
        src_url = "/dash/api/results/gi-blitz-inferred-compact/sources/dataset-manifest"
        st_gz, h_gz, b_gz = raw_req(src_url, {"Accept-Encoding": "gzip"})
        self.assertEqual(st_gz, 200)
        self.assertEqual(h_gz.get("content-encoding"), "gzip")
        self.assertEqual(h_gz.get("cache-control"), "private, max-age=3600")
        self.assertIn("accept-encoding", (h_gz.get("vary") or "").lower())
        self.assertTrue((h_gz.get("etag") or "").startswith('W/"'))
        self.assertIn("frames", json.loads(gzip.decompress(b_gz).decode("utf-8")))
        st_id, h_id, b_id = raw_req(src_url, {"Accept-Encoding": "identity"})
        self.assertEqual(st_id, 200)
        self.assertNotIn("content-encoding", h_id)
        self.assertIn("accept-encoding", (h_id.get("vary") or "").lower())
        self.assertTrue((h_id.get("etag") or "").startswith('"'))
        self.assertNotEqual(h_gz["etag"], h_id["etag"])
        # Cross-encoding If-Range with gzip ETag + identity Range MUST return full 200 raw JSON with JSON headers & Vary (GET + HEAD)!
        for method in ("GET", "HEAD"):
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                conn.request(method, src_url, headers={
                    "Cookie": auth_cookie, "X-Expected-Node-ID": self.node_id,
                    "Accept-Encoding": "identity", "If-Range": h_gz["etag"], "Range": "bytes=1-18",
                })
                resp = conn.getresponse()
                b_xr = resp.read()
                h_xr = {k.lower(): v for k, v in resp.getheaders()}
                self.assertEqual(resp.status, 200, method)
                self.assertIn("application/json", h_xr.get("content-type") or "", method)
                self.assertIn("accept-encoding", (h_xr.get("vary") or "").lower(), method)
                self.assertEqual(h_xr.get("cache-control"), "private, max-age=3600", method)
                self.assertEqual(h_xr.get("etag"), h_id["etag"], method)
                self.assertEqual(b_xr, b"" if method == "HEAD" else b_id, method)
            finally:
                conn.close()
        # Same-encoding gzip 304 retains Vary: Accept-Encoding and omits Content-Length
        st_gz304, h_gz304, b_gz304 = raw_req(src_url, {"Accept-Encoding": "gzip", "If-None-Match": h_gz["etag"]})
        self.assertEqual(st_gz304, 304)
        self.assertIn("accept-encoding", (h_gz304.get("vary") or "").lower())
        self.assertNotIn("content-length", h_gz304)
        self.assertEqual(b_gz304, b"")
        # Same-encoding identity 304 with Range evaluates If-None-Match first & retains Vary: Accept-Encoding
        st_j304, h_j304, b_j304 = raw_req(src_url, {
            "Accept-Encoding": "identity", "If-None-Match": h_id["etag"], "Range": "bytes=0-15",
        })
        self.assertEqual(st_j304, 304)
        self.assertIn("accept-encoding", (h_j304.get("vary") or "").lower())
        self.assertNotIn("content-length", h_j304)
        self.assertEqual(b_j304, b"")

        # 3b. dataset_compact._compact_jobs_for SQL LIKE pre-filter (safe against `_` wildcards & unrelated jobs)
        import dataset_compact
        qdb = self.jobs.dispatch.queue
        with qdb._transaction() as db:
            db.execute(
                "INSERT INTO jobs(sequence, job_id, request_id, fingerprint, spec, resources, submitted_at, state) "
                "VALUES (?, ?, ?, ?, ?, '[]', ?, 'done')",
                (999901, "aaaaaaaaaaaa", "req-aaa", "fp-aaa",
                 json.dumps({"bin": "custom", "argv": ["other_x_rid"]}), now_ts),
            )
            db.execute(
                "INSERT INTO jobs(sequence, job_id, request_id, fingerprint, spec, resources, submitted_at, state) "
                "VALUES (?, ?, ?, ?, ?, '[]', ?, 'done')",
                (999902, "bbbbbbbbbbbb", "req-bbb", "fp-bbb", json.dumps({
                    "bin": "dataset_compact",
                    "argv": ["--source-result", "ds_a_b", "--target-result", "ds_a_b-compact"],
                }), now_ts),
            )
            db.execute(
                "INSERT INTO jobs(sequence, job_id, request_id, fingerprint, spec, resources, submitted_at, state) "
                "VALUES (?, ?, ?, ?, ?, '[]', ?, 'done')",
                (999903, "cccccccccccc", "req-ccc", "fp-ccc", json.dumps({
                    "bin": "dataset_compact",
                    "argv": ["--source-result", "dsXaXb", "--target-result", "dsXaXb-compact"],
                }), now_ts),
            )
        dc_svc = self.jobs.dataset_compact or dataset_compact.DatasetCompact(self.jobs, self.jobs.results)
        matched_dc = dc_svc._compact_jobs_for("ds_a_b")
        self.assertEqual([item["job_id"] for item in matched_dc], ["bbbbbbbbbbbb"])

        # 3c. Ghost claimed target rows on disconnected/unknown nodes are excluded from _remote_holders() and busy_devices
        fake_ghost = {
            "id": "dddddddddddd",
            "execution_node_id": "dead-ghost-node-999",
            "device_selection": {"ref": "dead-ghost-node-999/GHOSTSERIAL"},
            "observation": {"queue": {"state": "claimed"}, "state": "running", "label": "ghost-job"},
            "request": {"spec": {"actor_id": "old", "research_id": None}},
        }
        with mock.patch.object(self.jobs.center.targets, "active_rows", return_value=[fake_ghost]):
            self.assertEqual(self.board._remote_holders(), {})
            code_sum_g, sum_g = self.web("GET", "/summary?refresh=1", steer=False)
            self.assertEqual(code_sum_g, 200)
            self.assertEqual(sum_g["fleet_health"]["busy_devices"], 0)
            self.assertEqual(sum_g["fleet_health"]["busy_device_refs"], [])

        # 3d. job_selection.phones() retired flag aligns 100% with fleet_health 3-day threshold
        import job_selection
        ph_rows = job_selection.phones(
            "node-remote-1", "remote-host",
            {
                "fleet": {
                    "stale": False,
                    "devices": [
                        {"serial": "ONLINE1", "model": "NX809J", "online": True},
                        {"serial": "hdc:simA", "model": "LMR-AL10", "online": False},
                        {"serial": "OWNSEEN1", "model": "NX809J", "online": False, "last_seen_at": now_ts - 4 * 86400},
                        {"serial": "MERGED1", "model": "NX809J", "online": False, "last_seen_at": now_ts - 4 * 86400},
                        {"serial": "OBS_NOTS", "model": None, "online": False},
                    ],
                    "last_seen": {
                        "ONLINE1": now_ts - 5, "OLD1": now_ts - 10 * 86400,
                        "simA": now_ts - 4 * 86400, "MERGED1": now_ts - 60,
                    },
                },
                "queue": {
                    "items": [],
                    "lease": {
                        "device_scopes": {
                            "registry_revision": 1,
                            "global": {"status": "clear"},
                            "devices": [
                                {"device_id": "dev-online", "aliases": ["ONLINE1"], "status": "clear"},
                                {"device_id": "dev-never", "aliases": ["NEVER1"], "status": "clear"},
                                {"device_id": "dev-old", "aliases": ["OLD1"], "status": "clear"},
                            ],
                        },
                    },
                },
            },
            connected=True,
        )
        by_s = {p["serial"]: p for p in ph_rows}
        self.assertFalse(by_s["ONLINE1"]["retired"])
        self.assertEqual(by_s["ONLINE1"]["market_name"], "REDMAGIC 11 Pro")
        # Registered device with NO historical last_seen cannot be proven >3d offline -> retired=False
        self.assertFalse(by_s["NEVER1"]["retired"])
        self.assertTrue(by_s["OLD1"]["retired"])
        self.assertTrue(by_s["hdc:simA"]["retired"])
        self.assertTrue(by_s["OWNSEEN1"]["retired"])
        self.assertFalse(by_s["MERGED1"]["retired"])
        self.assertFalse(by_s["OBS_NOTS"]["retired"])
        # fleet_health agrees 100% with job_selection.phones on MERGED1 (last_seen_at=4d vs fleet.last_seen=60s)
        fh_merged = fleet_health.evaluate(
            local_node_id="node-local",
            local_node_name="local",
            local_fleet={
                "stale": False,
                "devices": [{"serial": "MERGED1", "model": "NX809J", "online": False, "last_seen_at": now_ts - 4 * 86400}],
                "last_seen": {"MERGED1": now_ts - 60},
            },
            remote_nodes=[{
                "node_id": "node-remote-1", "name": "remote-host",
                "connection": {"status": "ready", "last_seen_at": now_ts},
                "snapshot": {
                    "at": now_ts,
                    "fleet": {
                        "stale": False,
                        "devices": [{"serial": "MERGED1", "model": "NX809J", "online": False, "last_seen_at": now_ts - 4 * 86400}],
                        "last_seen": {"MERGED1": now_ts - 60},
                    },
                },
            }],
            now=now_ts,
        )
        self.assertEqual(fh_merged["retired_devices"], [])
        self.assertEqual(len(fh_merged["devices"]), 2)

        # 3e. Cross-transport multi-alias parity (`USB-B` 4d + `USB-B-wifi` 3h, both with devices=[offline] and devices=[])
        #     AND >7d missing-window decoupling (`devices=[]` + `USB-B` 8d -> retired in /phones, /summary, AND _elsewhere!)
        for variant_devs in (
            [{"serial": "USB-B", "model": "NX809J", "online": False}],
            [],
        ):
            rem_snap_dual = {
                "at": now_ts,
                "fleet": {
                    "stale": False,
                    "devices": variant_devs,
                    "last_seen": {"USB-B": now_ts - 4 * 86400, "USB-B-wifi": now_ts - 3 * 3600},
                },
                "queue": {
                    "items": [],
                    "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                        {"device_id": "dual-phone", "aliases": ["USB-B", "USB-B-wifi"], "status": "clear"},
                    ]}},
                },
            }
            ph_dual = job_selection.phones("node-dual", "dual-host", rem_snap_dual, connected=True)
            self.assertEqual(len(ph_dual), 1)
            self.assertFalse(ph_dual[0]["retired"])
            fh_dual = fleet_health.evaluate(
                local_node_id="node-local", local_node_name="local", local_fleet={"stale": False, "devices": []},
                remote_nodes=[{"node_id": "node-dual", "name": "dual-host",
                               "connection": {"status": "ready", "last_seen_at": now_ts}, "snapshot": rem_snap_dual}],
                now=now_ts,
            )
            self.assertEqual(fh_dual["retired_devices"], [])
            with mock.patch.object(self.jobs.directory, "list", return_value=[{
                "node_id": "node-dual", "name": "dual-host",
                "connection": {"status": "ready"}, "snapshot": rem_snap_dual,
            }]):
                ew_dual = self.board._elsewhere()
            self.assertFalse(ew_dual[0]["phones"][0]["retired"])

        # >7d unobserved device (`devices=[]` + `USB-B` 8d ago): retired in /phones, /summary (retired_devices), and _elsewhere!
        rem_snap_8d = {
            "at": now_ts,
            "fleet": {"stale": False, "devices": [], "last_seen": {"USB-B": now_ts - 8 * 86400}},
            "queue": {
                "items": [],
                "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                    {"device_id": "old-phone-8d", "aliases": ["USB-B"], "status": "clear"},
                ]}},
            },
        }
        ph_8d = job_selection.phones("node-8d", "host-8d", rem_snap_8d, connected=True)
        self.assertEqual(len(ph_8d), 1)
        self.assertTrue(ph_8d[0]["retired"])
        fh_8d = fleet_health.evaluate(
            local_node_id="node-local", local_node_name="local", local_fleet={"stale": False, "devices": []},
            remote_nodes=[{"node_id": "node-8d", "name": "host-8d",
                           "connection": {"status": "ready", "last_seen_at": now_ts}, "snapshot": rem_snap_8d}],
            now=now_ts,
        )
        self.assertEqual([d["serial"] for d in fh_8d["retired_devices"]], ["USB-B"])
        self.assertEqual(fh_8d["alerts"], [])
        with mock.patch.object(self.jobs.directory, "list", return_value=[{
            "node_id": "node-8d", "name": "host-8d",
            "connection": {"status": "ready"}, "snapshot": rem_snap_8d,
        }]):
            ew_8d = self.board._elsewhere()
        self.assertTrue(ew_8d[0]["phones"][0]["retired"])

        # 3f. R5 entity-first grouping & order-independence across /phones, _elsewhere, and fleet_health:
        # (a) devices=[] + last_seen={USB-B: 8d, USB-B-wifi: 4d} -> EXACTLY 1 retired (at 4d), NEVER 2!
        snap_both_ret = {
            "at": now_ts,
            "fleet": {"stale": False, "devices": [],
                      "last_seen": {"USB-B": now_ts - 8 * 86400, "USB-B-wifi": now_ts - 4 * 86400}},
            "queue": {"items": [], "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                {"device_id": "dual-ret", "aliases": ["USB-B", "USB-B-wifi"], "status": "clear"},
            ]}}},
        }
        ph_both_ret = job_selection.phones("node-r5", "host-r5", snap_both_ret, connected=True)
        self.assertEqual(len(ph_both_ret), 1)
        self.assertTrue(ph_both_ret[0]["retired"])
        self.assertAlmostEqual(ph_both_ret[0]["last_seen"], now_ts - 4 * 86400, delta=1.0)
        fh_both_ret = fleet_health.evaluate(
            local_node_id="node-local", local_node_name="local", local_fleet={"stale": False, "devices": []},
            remote_nodes=[{"node_id": "node-r5", "name": "host-r5",
                           "connection": {"status": "ready", "last_seen_at": now_ts}, "snapshot": snap_both_ret}],
            now=now_ts,
        )
        self.assertEqual(len(fh_both_ret["retired_devices"]), 1)
        self.assertAlmostEqual(fh_both_ret["retired_devices"][0]["last_seen_at"], now_ts - 4 * 86400, delta=1.0)
        self.assertEqual(fh_both_ret["alerts"], [])
        with mock.patch.object(self.jobs.directory, "list", return_value=[{
            "node_id": "node-r5", "name": "host-r5", "connection": {"status": "ready"}, "snapshot": snap_both_ret,
        }]):
            ew_both_ret = self.board._elsewhere()
        self.assertEqual(len(ew_both_ret[0]["phones"]), 1)
        self.assertTrue(ew_both_ret[0]["phones"][0]["retired"])

        # (b) devices=[] + last_seen={USB-B: 4d, USB-B-wifi: 3h} -> 0 retired and AT MOST 1 device_offline alert (NEVER 2)!
        snap_one_alert = {
            "at": now_ts,
            "fleet": {"stale": False, "devices": [],
                      "last_seen": {"USB-B": now_ts - 4 * 86400, "USB-B-wifi": now_ts - 3 * 3600}},
            "queue": {"items": [], "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                {"device_id": "dual-alert", "aliases": ["USB-B", "USB-B-wifi"], "status": "clear"},
            ]}}},
        }
        fh_one_alert = fleet_health.evaluate(
            local_node_id="node-local", local_node_name="local", local_fleet={"stale": False, "devices": []},
            remote_nodes=[{"node_id": "node-r5", "name": "host-r5",
                           "connection": {"status": "ready", "last_seen_at": now_ts}, "snapshot": snap_one_alert}],
            now=now_ts,
        )
        self.assertEqual(fh_one_alert["retired_devices"], [])
        off_alerts = [a for a in fh_one_alert["alerts"] if a["kind"] == "device_offline"]
        self.assertEqual(len(off_alerts), 1)
        self.assertAlmostEqual(off_alerts[0]["last_seen_at"], now_ts - 3 * 3600, delta=1.0)

        # (c) Order-independence with last_seen={} across BOTH [A, B] and [B, A]:
        row_a = {"serial": "USB-B", "model": "NX809J", "online": False, "last_seen_at": now_ts - 4 * 86400}
        row_b_off = {"serial": "USB-B-wifi", "model": "NX809J", "online": False, "last_seen_at": now_ts - 3 * 3600}
        row_b_on = {"serial": "USB-B-wifi", "model": "NX809J", "online": True, "last_seen_at": now_ts}
        for order in ([row_a, row_b_off], [row_b_off, row_a]):
            snap_ord = {
                "at": now_ts,
                "fleet": {"stale": False, "devices": order, "last_seen": {}},
                "queue": {"items": [], "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                    {"device_id": "dual-ord", "aliases": ["USB-B", "USB-B-wifi"], "status": "clear"},
                ]}}},
            }
            ph_o = job_selection.phones("node-ord", "host-ord", snap_ord, connected=True)
            self.assertEqual(len(ph_o), 1)
            self.assertFalse(ph_o[0]["retired"])
            self.assertAlmostEqual(ph_o[0]["last_seen"], now_ts - 3 * 3600, delta=1.0)
            fh_o = fleet_health.evaluate(
                local_node_id="node-local", local_node_name="local", local_fleet={"stale": False, "devices": []},
                remote_nodes=[{"node_id": "node-ord", "name": "host-ord",
                               "connection": {"status": "ready", "last_seen_at": now_ts}, "snapshot": snap_ord}],
                now=now_ts,
            )
            self.assertEqual(fh_o["retired_devices"], [])
            self.assertEqual(len(fh_o["devices"]), 1)
            self.assertFalse(fh_o["devices"][0]["online"])
            with mock.patch.object(self.jobs.directory, "list", return_value=[{
                "node_id": "node-ord", "name": "host-ord", "connection": {"status": "ready"}, "snapshot": snap_ord,
            }]):
                ew_o = self.board._elsewhere()
            self.assertFalse(ew_o[0]["phones"][0]["retired"])
            self.assertAlmostEqual(ew_o[0]["phones"][0]["last_seen"], now_ts - 3 * 3600, delta=1.0)

        for order in ([row_a, row_b_on], [row_b_on, row_a]):
            snap_on = {
                "at": now_ts,
                "fleet": {"stale": False, "devices": order, "last_seen": {}},
                "queue": {"items": [], "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                    {"device_id": "dual-on", "aliases": ["USB-B", "USB-B-wifi"], "status": "clear"},
                ]}}},
            }
            ph_on = job_selection.phones("node-on", "host-on", snap_on, connected=True)
            self.assertEqual(len(ph_on), 1)
            self.assertTrue(ph_on[0]["online"])
            self.assertFalse(ph_on[0]["retired"])
            fh_on = fleet_health.evaluate(
                local_node_id="node-local", local_node_name="local", local_fleet={"stale": False, "devices": []},
                remote_nodes=[{"node_id": "node-on", "name": "host-on",
                               "connection": {"status": "ready", "last_seen_at": now_ts}, "snapshot": snap_on}],
                now=now_ts,
            )
            self.assertEqual(fh_on["retired_devices"], [])
            self.assertEqual(len(fh_on["devices"]), 1)
            self.assertTrue(fh_on["devices"][0]["online"])
            with mock.patch.object(self.jobs.directory, "list", return_value=[{
                "node_id": "node-on", "name": "host-on", "connection": {"status": "ready"}, "snapshot": snap_on,
            }]):
                ew_on = self.board._elsewhere()
            self.assertTrue(ew_on[0]["phones"][0]["connected"])
            self.assertFalse(ew_on[0]["phones"][0]["retired"])

        # 3g. R6: Local Dash.home() entity grouping across all 3 multi-alias combos (both orders) +
        #     same-source normalize_serial collision ["USB-B", "hdc:USB-B"] (both orders).
        local_reg_dual = {"devices": [{"device_id": "phone", "aliases": ["USB-B", "USB-B-wifi"]}]}
        local_queue_dual = {"items": [], "lease": {"device_scopes": {
            "registry_revision": 1, "global": {"status": "clear"},
            "devices": [{"device_id": "phone", "aliases": ["USB-B", "USB-B-wifi"], "status": "clear"}],
        }}}
        loc_4d = {"serial": "USB-B", "model": "NX809J", "online": False, "last_seen_at": now_ts - 4 * 86400}
        loc_on = {"serial": "USB-B-wifi", "model": "NX809J", "online": True, "last_seen_at": now_ts}
        loc_3h = {"serial": "USB-B-wifi", "model": "NX809J", "online": False, "last_seen_at": now_ts - 3 * 3600}
        loc_8d = {"serial": "USB-B-wifi", "model": "NX809J", "online": False, "last_seen_at": now_ts - 8 * 86400}
        from types import SimpleNamespace
        fake_goals = SimpleNamespace(list=lambda: [], harness_support=lambda: False)
        for pair, exp_online, exp_retired, exp_active_cards in (
            ((loc_4d, loc_on), True, False, 1),
            ((loc_4d, loc_3h), False, False, 1),
            ((loc_4d, loc_8d), False, True, 0),
        ):
            for order in ([pair[0], pair[1]], [pair[1], pair[0]]):
                snap_loc = {"devices": order, "last_seen": {}, "stale": False, "lock": {"status": "free", "lease": local_queue_dual["lease"]}}
                with mock.patch.object(self.board, "goals", getattr(self.board, "goals", fake_goals), create=True), \
                        mock.patch.object(self.board, "shot_dir", getattr(self.board, "shot_dir", self.jobs.dir), create=True), \
                        mock.patch.object(self.board.monitor, "snapshot", return_value=snap_loc), \
                        mock.patch.object(self.jobs.fleet, "snapshot", return_value=snap_loc), \
                        mock.patch.object(self.jobs.dispatch, "snapshot", return_value=local_queue_dual), \
                        mock.patch("device_registry.DeviceRegistry.read", return_value=local_reg_dual):
                    c_h, h_doc = self.web("GET", "/home", steer=False)
                    c_s, s_doc = self.web("GET", "/summary?refresh=1", steer=False)
                    c_p, p_doc = self.web("GET", "/phones", steer=False)
                self.assertEqual((c_h, c_s, c_p), (200, 200, 200))
                non_null_slots = [sl for sl in h_doc["slots"] if sl is not None]
                self.assertEqual(len(non_null_slots), 1)
                self.assertIs(bool(non_null_slots[0]["online"]), exp_online)
                self.assertIs(non_null_slots[0]["retired"], exp_retired)
                active_home_cards = [sl for sl in non_null_slots if not sl["retired"]]
                self.assertEqual(len(active_home_cards), exp_active_cards)
                self.assertEqual(len(p_doc["items"]), 1)
                self.assertIs(p_doc["items"][0]["online"], exp_online)
                self.assertIs(p_doc["items"][0]["retired"], exp_retired)
                self.assertEqual(s_doc["fleet_health"]["online_devices"], 1 if exp_online else 0)
                self.assertEqual(s_doc["fleet_health"]["retired_devices_count"], 1 if exp_retired else 0)
                if exp_retired:
                    self.assertEqual(non_null_slots[0]["serial"], s_doc["fleet_health"]["retired_devices"][0]["serial"])

        # Same-source normalize_serial collision: ["USB-B", "hdc:USB-B"] in BOTH [a, b] and [b, a] order!
        col_reg = {"devices": [{"device_id": "hdc-phone", "aliases": ["USB-B", "hdc:USB-B"]}]}
        col_queue = {"items": [], "lease": {"device_scopes": {
            "registry_revision": 1, "global": {"status": "clear"},
            "devices": [{"device_id": "hdc-phone", "aliases": ["USB-B", "hdc:USB-B"], "status": "clear"}],
        }}}
        col_a = {"serial": "USB-B", "model": "LMR-AL10", "online": False, "last_seen_at": now_ts - 4 * 86400}
        col_b_on = {"serial": "hdc:USB-B", "model": "LMR-AL10", "online": True, "last_seen_at": now_ts}
        col_b_3h = {"serial": "hdc:USB-B", "model": "LMR-AL10", "online": False, "last_seen_at": now_ts - 3 * 3600}
        for b_row, exp_on, exp_alerts in ((col_b_on, True, 0), (col_b_3h, False, 1)):
            for order in ([col_a, b_row], [b_row, col_a]):
                snap_col = {"at": now_ts, "devices": order, "last_seen": {}, "stale": False,
                            "lock": {"status": "free", "lease": col_queue["lease"]}}
                # Direct fleet_health check (local + remote)
                fh_col = fleet_health.evaluate(
                    local_node_id="node-local", local_node_name="local",
                    local_fleet={"stale": False, "devices": order, "last_seen": {}},
                    local_scopes_devices=col_queue["lease"]["device_scopes"]["devices"],
                    now=now_ts,
                )
                self.assertEqual(sum(1 for d in fh_col["devices"] if d["online"]), 1 if exp_on else 0)
                self.assertEqual(fh_col["retired_devices"], [])
                self.assertEqual(len([a for a in fh_col["alerts"] if a["kind"] == "device_offline"]), exp_alerts)
                # Remote /phones + _elsewhere + local /home + /summary all agree
                rem_snap_col = {"at": now_ts, "fleet": {"stale": False, "devices": order, "last_seen": {}}, "queue": col_queue}
                ph_col = job_selection.phones("node-col", "host-col", rem_snap_col, connected=True)
                self.assertEqual(len(ph_col), 1)
                self.assertIs(ph_col[0]["online"], exp_on)
                self.assertFalse(ph_col[0]["retired"])
                with mock.patch.object(self.board, "goals", getattr(self.board, "goals", fake_goals), create=True), \
                        mock.patch.object(self.board, "shot_dir", getattr(self.board, "shot_dir", self.jobs.dir), create=True), \
                        mock.patch.object(self.board.monitor, "snapshot", return_value=snap_col), \
                        mock.patch.object(self.jobs.fleet, "snapshot", return_value=snap_col), \
                        mock.patch.object(self.jobs.dispatch, "snapshot", return_value=col_queue), \
                        mock.patch.object(self.jobs.directory, "list", return_value=[{
                            "node_id": "node-col", "name": "host-col", "connection": {"status": "ready"}, "snapshot": rem_snap_col,
                        }]), \
                        mock.patch("device_registry.DeviceRegistry.read", return_value=col_reg):
                    _, h_col = self.web("GET", "/home", steer=False)
                non_null_c = [sl for sl in h_col["slots"] if sl is not None]
                self.assertEqual(len(non_null_c), 1)
                self.assertIs(bool(non_null_c[0]["online"]), exp_on)
                self.assertFalse(non_null_c[0]["retired"])
                self.assertIs(h_col["elsewhere"][0]["phones"][0]["connected"], exp_on)
                self.assertFalse(h_col["elsewhere"][0]["phones"][0]["retired"])

        # 4. G-RT6 no double-rounding (52/55 -> pass_pct == 94.5, NOT 94.6!) & Chinese skip_reason_zh
        svc = skills_gates.SkillsGatesService(jobs=self.jobs)
        with mock.patch.object(svc, "_gate_telemetry", return_value=(
            {"G-RT6": {"pass": 52, "fail": 3, "skip": 0, "other": 0}},
            {"approved": 60, "vetoed": 23, "total_audits": 180},
        )):
            snap = svc.snapshot(selected_tags=["game:gi", "os:android", "api:vulkan", "stage:capture"])
        grt6 = [g for g in snap["gates"] if g["id"] == "G-RT6"][0]
        self.assertEqual(grt6["stats"]["pass_pct"], 94.5)
        self.assertAlmostEqual(grt6["stats"]["pass_rate"], 52 / 55, places=5)
        unmatched_reasons = " ".join(u["skip_reason_zh"] for u in snap["simulation"]["unmatched_skills"])
        self.assertIn("洛克王国", unmatched_reasons)
        self.assertIn("纯血鸿蒙 7.1", unmatched_reasons)
        for leaked in ("game 不匹配", "stage 不匹配", "research", "remote-ops", "optimize", "diagnose"):
            self.assertNotIn(leaked, unmatched_reasons)

        # 5. Public device model -> market name + SoC/GPU catalog (official Huawei codes + word boundaries)
        hw_pro_plus = fleet_health.describe_device_model("HUAWEI LMR-AL10")
        self.assertEqual(hw_pro_plus["market_name"], "HUAWEI Pura 80 Pro+")
        self.assertEqual(hw_pro_plus["gpu"], "Maleoon 920")
        hw_ultra = fleet_health.describe_device_model("HUAWEI LMU-AL10")
        self.assertEqual(hw_ultra["market_name"], "HUAWEI Pura 80 Ultra")
        self.assertEqual(fleet_health.describe_device_model("XLMR-AL100"), {})
        self.assertEqual(fleet_health.describe_device_model("MYNX809J2"), {})
        hw_rm = fleet_health.describe_device_model("NX809J")
        self.assertEqual(hw_rm["market_name"], "REDMAGIC 11 Pro")
        self.assertEqual(hw_rm["gpu"], "Adreno 840")
        code_sum, summary = self.web("GET", "/summary?refresh=1", steer=False)
        self.assertEqual(code_sum, 200, summary)
        self.assertIn("superseded_count", summary["redteam"])
        self.assertIn("vetoed_active", summary["redteam"])
        self.assertIn("vetoed_superseded", summary["redteam"])
        self.assertIn("busy_device_refs", summary["fleet_health"])
        self.assertIn("busy_device_entries", summary["fleet_health"])
        self.assertIn("task_counts", summary)
        self.assertGreaterEqual(summary["task_counts"]["active_chains"], 1)

        # 5b. superseded_count includes superseded vetoed sets too (approved 1/2 + vetoed 1/2 -> superseded_count=2)
        fake_rt_items = [
            {"result_id": "r-app-1", "dataset": {"frames": 10}, "superseded_by": None},
            {"result_id": "r-app-old", "dataset": {"frames": 10}, "superseded_by": "r-app-1"},
            {"result_id": "r-veto-1", "dataset": {"frames": 10}, "superseded_by": None},
            {"result_id": "r-veto-old", "dataset": {"frames": 10}, "superseded_by": "r-app-1"},
        ]
        fake_rt_smap = {
            "r-app-1": {"audit_status": "approved"},
            "r-app-old": {"audit_status": "approved"},
            "r-veto-1": {"audit_status": "vetoed"},
            "r-veto-old": {"audit_status": "vetoed"},
        }
        with mock.patch.object(self.jobs.results, "list", return_value={"items": fake_rt_items, "next_cursor": None}), \
                mock.patch.object(self.jobs.redteam_signoff, "status_summary_map", return_value=fake_rt_smap):
            code_ss, sum_ss = self.web("GET", "/summary?refresh=1", steer=False)
        self.assertEqual(code_ss, 200, sum_ss)
        self.assertEqual(sum_ss["redteam"]["vetoed"], 2)
        self.assertEqual(sum_ss["redteam"]["vetoed_active"], 1)
        self.assertEqual(sum_ss["redteam"]["vetoed_superseded"], 1)
        self.assertEqual(sum_ss["redteam"]["superseded_count"], 2)

        # 6. Strict `channel_contract` on /dash/api/datasets/tree leaves & rollups (zero fabrication)
        def _std_full(present_keys):
            return {
                ch: {"present": ch in present_keys, "coverage_state": "full" if ch in present_keys else "missing",
                     "frames": 10 if ch in present_keys else 0, "total_frames": 10}
                for ch in dataset_tree.STANDARD_8_CHANNELS
            }

        cc_gi_ok = dataset_tree._evaluate_channel_contract(
            "genshin",
            _std_full({"tonemapped", "depth", "motion_vectors", "albedo", "normal", "material"}),
            {"extra_channels": []},
            {"lit_hdr": "本管线精简采集未导出线性光照", "ui_layer": "本批纯 3D 场景无独立界面层"},
            10,
        )
        self.assertTrue(cc_gi_ok["met"])
        self.assertEqual(cc_gi_ok["required"], ["tonemapped", "depth", "motion_vectors", "albedo", "normal", "material"])
        # P1-1 counterexample: dynamic_mask with missing G-Buffer MUST NOT downgrade genshin/yh or promote unknown!
        for bad_game, exp_met in (("genshin", False), ("yh", False), ("unknown_game", None)):
            spec_dm = dataset_specs.compute_specs({
                "frames": [{"frame": "0", "tiers": {"1080p": {
                    "tonemapped": {"path": "t.png", "bytes": 10},
                    "lit_hdr": {"path": "l.exr", "bytes": 10},
                    "depth": {"path": "d.exr", "bytes": 10},
                    "dynamic_mask": {"path": "dm.png", "bytes": 10},
                }}}],
            })
            self.assertEqual(spec_dm["missing_channels"], {})
            tree_dm = dataset_tree.build_dataset_tree(
                result_items=[{
                    "result_id": f"{bad_game}-dm-compact",
                    "dataset": {"name": bad_game, "version": "compact", "frames": 1},
                    "labels": {"game_id": {"genshin": "com.miHoYo.Yuanshen", "yh": "异环"}.get(bad_game, "com.example.unk"),
                               "device": "REDMAGIC NX809J"},
                }],
                specs_by_id={f"{bad_game}-dm-compact": spec_dm},
                signoff_map={},
                game_names_map={"com.miHoYo.Yuanshen": "原神", "异环": "异环"},
            )
            lf_dm = tree_dm["tree"][0]["games"][0]["modalities"][0]["datasets"][0]
            self.assertIs(lf_dm["channel_contract"]["met"], exp_met, bad_game)
            self.assertEqual(tree_dm["summary"]["contract_met_sets"], 0, bad_game)
            self.assertEqual(tree_dm["summary"]["contract_evaluated_sets"], 0 if exp_met is None else 1, bad_game)
        # Missing a required channel (motion_vectors) MUST yield met=False even when missing_channels text exists!
        cc_gi_missing_req = dataset_tree._evaluate_channel_contract(
            "genshin",
            _std_full({"tonemapped", "depth", "albedo", "normal", "material"}),
            {"extra_channels": []},
            {"motion_vectors": "未导出", "lit_hdr": "本管线未导出", "ui_layer": "纯 3D 无 HUD"},
            10,
        )
        self.assertFalse(cc_gi_missing_req["met"])
        # Legacy omitted optional channel (pre-#144) meets core contract (`met=True`) while transparently flagging
        # `missing_notes_complete=False`; explicit placeholder/defect entries STILL yield `met=False`;
        # genuine technical explanations containing "未提供" / "不提供" yield `met=True, missing_notes_complete=True`!
        reason_cases = [
            ("", True, False),
            ("—", False, False),
            ("。", False, False),
            ("a", False, False),
            ("无", False, False),
            ("未提供", False, False),
            ("未记录", False, False),
            ("缺少原因", False, False),
            ("待定", False, False),
            ("未说明", False, False),
            ("N/A", False, False),
            ("unknown", False, False),
            ("待补充", False, False),
            ("原因待补录", False, False),
            ("丢失", False, False),
            ("文件丢失", False, False),
            ("导出文件缺失，无法读回", False, False),
            ("UI 通道缺失", False, False),
            ("管线未提供独立界面层，UI 已合成到成片", True, True),
            ("管线不提供独立界面层，UI 已合成到成片", True, True),
        ]
        for ui_reason, expected_met, expected_notes_complete in reason_cases:
            spec_ph = dataset_specs.compute_specs({
                "missing_channels": {
                    "lit_hdr": "本管线精简采集未导出线性光照",
                    **({"ui_layer": ui_reason} if ui_reason else {}),
                },
                "frames": [{"frame": "0", "tiers": {"1080p": {
                    "tonemapped": {"path": "t.png", "bytes": 10},
                    "depth": {"path": "d.exr", "bytes": 10},
                    "motion_vectors": {"path": "mv.exr", "bytes": 10},
                    "albedo": {"path": "a.png", "bytes": 10},
                    "normal": {"path": "n.png", "bytes": 10},
                    "material": {"path": "m.png", "bytes": 10},
                }}}],
            })
            tree_ph = dataset_tree.build_dataset_tree(
                result_items=[{
                    "result_id": "gi-ph-compact",
                    "dataset": {"name": "原神测试", "version": "compact", "frames": 1},
                    "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"},
                }],
                specs_by_id={"gi-ph-compact": spec_ph},
                signoff_map={},
                game_names_map={"com.miHoYo.Yuanshen": "原神"},
            )
            lf_ph = tree_ph["tree"][0]["games"][0]["modalities"][0]["datasets"][0]
            self.assertIs(lf_ph["channel_contract"]["met"], expected_met, repr(ui_reason))
            self.assertIs(lf_ph["channel_contract"]["missing_notes_complete"], expected_notes_complete, repr(ui_reason))
            self.assertEqual(tree_ph["summary"]["contract_met_sets"], 1 if expected_met else 0, repr(ui_reason))
            self.assertEqual(tree_ph["summary"]["notes_complete_sets"], 1 if expected_notes_complete else 0, repr(ui_reason))
            self.assertEqual(tree_ph["summary"]["contract_evaluated_sets"], 1, repr(ui_reason))
        # UE4 Forward (roco) 3 core channels -> met=True when non-required channels explicitly explained
        cc_roco = dataset_tree._evaluate_channel_contract(
            "roco",
            _std_full({"tonemapped", "lit_hdr", "depth"}),
            {"extra_channels": ["dynamic_mask"]},
            {
                "motion_vectors": "前向渲染管线无 G-Buffer，改配动体掩码",
                "albedo": "前向渲染管线无 G-Buffer，改配动体掩码",
                "normal": "前向渲染管线无 G-Buffer，改配动体掩码",
                "material": "前向渲染管线无 G-Buffer，改配动体掩码",
                "ui_layer": "本批纯 3D 场景无独立界面层",
            },
            20,
        )
        self.assertTrue(cc_roco["met"])
        self.assertEqual(cc_roco["required"], ["tonemapped", "lit_hdr", "depth"])
        # UE5 Deferred (yh) 7 core channels -> met=True
        cc_yh = dataset_tree._evaluate_channel_contract(
            "yh",
            _std_full({"tonemapped", "lit_hdr", "depth", "motion_vectors", "albedo", "normal", "material"}),
            {"extra_channels": []},
            {"ui_layer": "本批纯 3D 场景无独立界面层"},
            15,
        )
        self.assertTrue(cc_yh["met"])
        self.assertEqual(len(cc_yh["required"]), 7)
        # Unknown pipeline -> met=None, required=[]
        cc_unk = dataset_tree._evaluate_channel_contract("custom_app", _std_full({"tonemapped"}), {}, {}, 5)
        self.assertIsNone(cc_unk["met"])
        self.assertEqual(cc_unk["required"], [])
        self.assertEqual(cc_unk["profile_zh"], "管线待核")
        # Live /dash/api/datasets/tree exposes leaf channel_contract and rollup/summary counters
        code_tr, tree_doc = self.web("GET", "/datasets/tree?include_raw=1", steer=False)
        self.assertEqual(code_tr, 200, tree_doc)
        self.assertIn("contract_met_sets", tree_doc["summary"])
        self.assertIn("contract_evaluated_sets", tree_doc["summary"])
        self.assertIn("notes_complete_sets", tree_doc["summary"])
        blitz_leaves = [
            lf for osn in tree_doc["tree"] for gn in osn["games"] for mn in gn["modalities"] for lf in mn["datasets"]
            if lf["result_id"] == "gi-blitz-inferred-compact"
        ]
        self.assertEqual(len(blitz_leaves), 1)
        # gi-blitz-inferred-compact had 5 channels (missing motion_vectors) -> strictly met=False!
        self.assertFalse(blitz_leaves[0]["channel_contract"]["met"])

        # 7. Canonical `busy_device_refs` & `busy_device_entries` deduplicate aliases, match exact `/phones` refs,
        #    exclude disappeared devices on ready remote nodes, and fail closed when directory.list() raises OSError.
        fake_reg = {"devices": [
            {"device_id": "RM11Pro", "serial": "LOCALSER1", "aliases": ["LOCALSER1", "LOCALALIAS2"]},
            {"device_id": "HMReg", "serial": "simA", "aliases": ["simA"]},
        ]}
        fake_fh = {
            "ok": True,
            "nodes": [
                {"node_id": self.node_id, "name": "local", "local": True, "status": "ready"},
                {"node_id": "remote-node-1", "name": "remote-1", "local": False, "status": "ready"},
            ],
            "devices": [
                {"node_id": self.node_id, "serial": "LOCALSER1", "online": True},
                {"node_id": self.node_id, "serial": "LOCALALIAS2", "online": True},
                {"node_id": self.node_id, "serial": "hdc:simA", "online": True},
                {"node_id": "remote-node-1", "serial": "REMSER1", "online": True},
            ],
            "retired_nodes": [], "retired_devices": [], "alerts": [],
        }
        fake_remote_nodes = [{
            "node_id": "remote-node-1", "name": "remote-1",
            "connection": {"status": "ready"},
            "snapshot": {
                "fleet": {"stale": False, "devices": [{"serial": "REMSER1", "model": "LMU-AL10", "online": True}]},
                "queue": {"items": [], "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                    {"device_id": "HM71-Pura80Ultra", "aliases": ["REMSER1"], "status": "clear"},
                ]}}},
            },
        }]
        fake_pw = {
            "now": now_ts,
            "local": {
                "LOCALSER1": {"job_id": "222222222222", "label": "capture-gi"},
                "LOCALALIAS2": {"job_id": "222222222222", "label": "capture-gi"},
                "hdc:simA": {"job_id": "444444444444", "label": "capture-hdc"},
            },
            "remote": {
                "remote-node-1/HM71-Pura80Ultra": {"job_id": "333333333333", "label": "capture-hm71"},
                "remote-node-1/old-device": {"job_id": "555555555555", "label": "stale-device"},
            },
        }
        fake_local_queue = {
            "items": [],
            "lease": {"device_scopes": {"registry_revision": 1, "global": {"status": "clear"}, "devices": [
                {"device_id": "RM11Pro", "aliases": ["LOCALSER1", "LOCALALIAS2"], "status": "clear"},
                {"device_id": "HMReg", "aliases": ["simA"], "status": "clear"},
            ]}},
        }
        with mock.patch("dash.fleet_health.evaluate", return_value=fake_fh), \
                mock.patch.object(self.board, "_phone_work", return_value=fake_pw), \
                mock.patch.object(self.jobs.dispatch, "snapshot", return_value=fake_local_queue), \
                mock.patch.object(self.jobs.directory, "list", return_value=fake_remote_nodes), \
                mock.patch("device_registry.DeviceRegistry.read", return_value=fake_reg):
            code_sb, sum_busy = self.web("GET", "/summary?refresh=1", steer=False)
        self.assertEqual(code_sb, 200, sum_busy)
        expected_local_ref = f"{self.node_id}/RM11Pro"
        expected_hdc_ref = f"{self.node_id}/hdc%3AsimA"
        expected_remote_ref = "remote-node-1/HM71-Pura80Ultra"
        self.assertEqual(sum_busy["fleet_health"]["busy_devices"], 3)
        self.assertEqual(sum_busy["fleet_health"]["busy_device_refs"],
                         [expected_local_ref, expected_hdc_ref, expected_remote_ref])
        entries_by_ref = {e["ref"]: e for e in sum_busy["fleet_health"]["busy_device_entries"]}
        self.assertEqual(entries_by_ref[expected_local_ref]["device_id"], "RM11Pro")
        self.assertTrue(entries_by_ref[expected_local_ref]["local"])
        self.assertEqual(entries_by_ref[expected_hdc_ref]["device_id"], "hdc:simA")
        self.assertEqual(entries_by_ref[expected_remote_ref]["device_id"], "HM71-Pura80Ultra")
        self.assertEqual(entries_by_ref[expected_remote_ref]["serial"], "REMSER1")
        self.assertFalse(entries_by_ref[expected_remote_ref]["local"])
        # When lease is unknown (no device_scopes), summary busy_device_refs matches `/phones` fallback `/simA` (NOT `/sim-A`)
        fake_fh_unk = {
            "ok": True,
            "nodes": [{"node_id": self.node_id, "name": "local", "local": True, "status": "ready"}],
            "devices": [{"node_id": self.node_id, "serial": "simA", "online": True}],
            "retired_nodes": [], "retired_devices": [], "alerts": [],
        }
        fake_pw_unk = {"now": now_ts, "local": {"simA": {"job_id": "666666666666", "label": "unknown-lease"}}, "remote": {}}
        with mock.patch("dash.fleet_health.evaluate", return_value=fake_fh_unk), \
                mock.patch.object(self.board, "_phone_work", return_value=fake_pw_unk), \
                mock.patch.object(self.jobs.dispatch, "snapshot", return_value={"items": [], "lease": {"status": "unknown"}}), \
                mock.patch("device_registry.DeviceRegistry.read", return_value={"devices": [{"device_id": "sim-A", "aliases": ["simA"]}]}):
            code_su, sum_unk = self.web("GET", "/summary?refresh=1", steer=False)
        self.assertEqual(code_su, 200, sum_unk)
        self.assertEqual(sum_unk["fleet_health"]["busy_device_refs"], [f"{self.node_id}/simA"])
        # Fail-closed when directory.list() raises OSError
        with mock.patch.object(self.jobs.directory, "list", side_effect=OSError("dir unavailable")), \
                mock.patch.object(self.jobs.center.targets, "active_rows", return_value=[fake_ghost]):
            self.assertEqual(self.board._remote_holders(), {})

    def test_r2_closure_blitz_p0_p1_p2(self):
        """R2 blind-audit closure:
        1. P0-2 `channel_contract.met` vs `missing_notes_complete` + rollup `notes_complete_sets` (zero fabrication);
        2. P0-3 `/dash/api/jobs?state=running` SQL pushdown skips `done` remote targets + SQLite indexes present;
        3. P1-1/P1-4 ETag/304/Vary on `/datasets/tree`, `/datasets/specs`, `/datasets/samples`, `download?list=1`,
           and immutable `/results/<rid>/sources/<img_src>` (keeping formal non-inline download `no-store`);
        4. P1-1 local `FleetState` gentle metadata-only keep-alive (never observe=True, never touches cold nodes);
        5. P1-2 `/dash/api/command` archived zombie question filter + `phones[]` online/status/display_model;
        6. P1-2 `/dash/api/nodes` `retired: bool` matching `fleet_health` 3-day threshold;
        7. P1-7 `summary.storage.disks` shared-filesystem deduplication;
        8. P2-4 `fleet_health` Chinese duration formatting (`format_duration_zh` & alerts).
        """
        import gzip
        import http.client
        import sqlite3
        import time
        from unittest import mock

        import dash
        import dash_command
        import dataset_specs
        import dataset_tree
        import fleet_health

        now_ts = time.time()

        auth_cookie = self._dash_view_cookie()

        def raw_req(path, extra_headers=None, method="GET"):
            hdrs = {"Cookie": auth_cookie, "X-Expected-Node-ID": self.node_id}
            if extra_headers:
                hdrs.update(extra_headers)
            conn = http.client.HTTPConnection(*self.address, timeout=10)
            try:
                conn.request(method, path, headers=hdrs)
                resp = conn.getresponse()
                body = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
            finally:
                conn.close()

        # ── 1. P0-2: channel_contract.met vs missing_notes_complete (zero fabrication) ──
        def _std_full(present_keys, partial_keys=()):
            out = {}
            for ch in dataset_tree.STANDARD_8_CHANNELS:
                if ch in present_keys:
                    out[ch] = {"present": True, "coverage_state": "full", "frames": 10, "total_frames": 10}
                elif ch in partial_keys:
                    out[ch] = {"present": True, "coverage_state": "partial", "frames": 5, "total_frames": 10}
                else:
                    out[ch] = {"present": False, "coverage_state": "missing", "frames": 0, "total_frames": 10}
            return out

        # Pre-#144 legacy Unity 6-core full with missing_channels={} -> met=True, missing_notes_complete=False
        cc_legacy_gi = dataset_tree._evaluate_channel_contract(
            "genshin", _std_full({"tonemapped", "depth", "motion_vectors", "albedo", "normal", "material"}), {}, {}, 10
        )
        self.assertTrue(cc_legacy_gi["met"])
        self.assertFalse(cc_legacy_gi["missing_notes_complete"])
        # Early UE5 4-channel multires set (missing G-Buffer) -> HONESTLY met=False, missing_notes_complete=False
        cc_yh_4ch = dataset_tree._evaluate_channel_contract(
            "yh", _std_full({"tonemapped", "lit_hdr", "depth", "motion_vectors"}), {}, {}, 120
        )
        self.assertFalse(cc_yh_4ch["met"])
        self.assertFalse(cc_yh_4ch["missing_notes_complete"])
        # UE5 7-core full legacy (no ui_layer note) -> met=True, missing_notes_complete=False
        cc_yh_7ch = dataset_tree._evaluate_channel_contract(
            "yh", _std_full({"tonemapped", "lit_hdr", "depth", "motion_vectors", "albedo", "normal", "material"}), {}, {}, 10
        )
        self.assertTrue(cc_yh_7ch["met"])
        self.assertFalse(cc_yh_7ch["missing_notes_complete"])
        # Partial optional channel STILL fails met=False even if all core required channels are full!
        cc_partial_opt = dataset_tree._evaluate_channel_contract(
            "genshin",
            _std_full({"tonemapped", "depth", "motion_vectors", "albedo", "normal", "material"}, partial_keys=("ui_layer",)),
            {}, {}, 10,
        )
        self.assertFalse(cc_partial_opt["met"])
        self.assertFalse(cc_partial_opt["missing_notes_complete"])
        # Explicit empty/placeholder missing_channels entry STILL fails met=False (both via helper AND full specs->tree pipeline!)
        cc_explicit_empty = dataset_tree._evaluate_channel_contract(
            "genshin",
            _std_full({"tonemapped", "depth", "motion_vectors", "albedo", "normal", "material"}),
            {}, {"lit_hdr": "", "ui_layer": "纯 3D 无 HUD"}, 10,
        )
        self.assertFalse(cc_explicit_empty["met"])
        self.assertFalse(cc_explicit_empty["missing_notes_complete"])
        # End-to-end dataset_specs -> dataset_tree: explicit empty "" AND defect claim on PRESENT channel MUST fail met=False!
        spec_empty_str = dataset_specs.compute_specs({
            "missing_channels": {"lit_hdr": "", "ui_layer": "纯 3D 无 HUD"},
            "frames": [{"frame": "0", "tiers": {"1080p": {
                "tonemapped": {"path": "t.png", "bytes": 10}, "depth": {"path": "d.exr", "bytes": 10},
                "motion_vectors": {"path": "mv.exr", "bytes": 10}, "albedo": {"path": "a.png", "bytes": 10},
                "normal": {"path": "n.png", "bytes": 10}, "material": {"path": "m.png", "bytes": 10},
            }}}],
        })
        self.assertIn("lit_hdr", spec_empty_str["invalid_missing_channels"])
        tree_empty_str = dataset_tree.build_dataset_tree(
            result_items=[{"result_id": "gi-empty-mc-compact", "dataset": {"name": "gi", "version": "compact", "frames": 1},
                           "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"}}],
            specs_by_id={"gi-empty-mc-compact": spec_empty_str}, signoff_map={},
            game_names_map={"com.miHoYo.Yuanshen": "原神"},
        )
        self.assertFalse(tree_empty_str["tree"][0]["games"][0]["modalities"][0]["datasets"][0]["channel_contract"]["met"])
        self.assertEqual(tree_empty_str["summary"]["contract_met_sets"], 0)
        for bad_mc in ({"depth": "深度文件丢失"}, {"ui_layer": "导出失败"}):
            spec_8ch_bad = dataset_specs.compute_specs({
                "missing_channels": bad_mc,
                "frames": [{"frame": "0", "tiers": {"1080p": {
                    ch: {"path": f"{ch}.png", "bytes": 10} for ch in dataset_tree.STANDARD_8_CHANNELS
                }}}],
            })
            tree_8ch_bad = dataset_tree.build_dataset_tree(
                result_items=[{"result_id": "gi-8ch-bad-compact", "dataset": {"name": "gi", "version": "compact", "frames": 1},
                               "labels": {"game_id": "com.miHoYo.Yuanshen", "device": "REDMAGIC NX809J"}}],
                specs_by_id={"gi-8ch-bad-compact": spec_8ch_bad}, signoff_map={},
                game_names_map={"com.miHoYo.Yuanshen": "原神"},
            )
            lf_bad = tree_8ch_bad["tree"][0]["games"][0]["modalities"][0]["datasets"][0]
            self.assertFalse(lf_bad["channel_contract"]["met"], bad_mc)
            self.assertFalse(lf_bad["channel_contract"]["missing_notes_complete"], bad_mc)
            self.assertEqual(tree_8ch_bad["summary"]["contract_met_sets"], 0, bad_mc)
            self.assertEqual(tree_8ch_bad["summary"]["notes_complete_sets"], 0, bad_mc)
        # #144+ complete notes -> met=True, missing_notes_complete=True
        cc_144_full = dataset_tree._evaluate_channel_contract(
            "roco",
            _std_full({"tonemapped", "lit_hdr", "depth"}),
            {},
            {
                "motion_vectors": "前向管线无延迟运动矢量缓冲",
                "albedo": "前向管线无独立本色缓冲",
                "normal": "前向管线无独立法线缓冲",
                "material": "前向管线无独立材质缓冲",
                "ui_layer": "纯 3D 场景无独立透明界面层",
            },
            10,
        )
        self.assertTrue(cc_144_full["met"])
        self.assertTrue(cc_144_full["missing_notes_complete"])

        # ── 2. P0-3: SQLite indexes & `/dash/api/jobs?state=running` pushdown skips done remote targets ──
        import job_targets as job_targets_mod
        with sqlite3.connect(self.jobs.dispatch.queue.path) as qdb:
            idx_names = {r[0] for r in qdb.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("idx_jobs_state_seq", idx_names)
        self.assertIn("idx_jobs_state_sort", idx_names)
        self.assertIn("idx_job_targets_obs_state_v2", idx_names)
        # Upgrade path from legacy R1 non-COALESCE `idx_job_targets_obs_state` -> `idx_job_targets_obs_state_v2`
        with sqlite3.connect(self.jobs.dispatch.queue.path) as qdb:
            qdb.execute("DROP INDEX IF EXISTS idx_job_targets_obs_state_v2")
            qdb.execute(
                "CREATE INDEX idx_job_targets_obs_state "
                "ON job_targets(json_extract(value, '$.observation.queue.state'), job_id DESC)"
            )
            qdb.commit()
        job_targets_mod.JobTargets(self.jobs.dispatch.queue)
        with sqlite3.connect(self.jobs.dispatch.queue.path) as qdb:
            upgraded_idx = {r[0] for r in qdb.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertNotIn("idx_job_targets_obs_state", upgraded_idx)
        self.assertIn("idx_job_targets_obs_state_v2", upgraded_idx)

        targets_store = self.jobs.center.targets
        done_jid = "a10000000001"
        run_jid = "a10000000002"
        unobs_jid = "a10000000003"
        targets_store.reserve({
            "id": done_jid, "request_id": "req-r2-done", "fingerprint": "fp-r2-done",
            "execution_node_id": "remote-node-r2", "submitted_at": now_ts - 100,
            "request": {"spec": {"bin": "experiment", "argv": ["a.py"], "label": "r2-done"}},
            "observation": {"id": done_jid, "state": "finished", "started": now_ts - 90, "queue": {"state": "done"}},
        })
        targets_store.reserve({
            "id": run_jid, "request_id": "req-r2-run", "fingerprint": "fp-r2-run",
            "execution_node_id": "remote-node-r2", "submitted_at": now_ts - 50,
            "request": {"spec": {"bin": "experiment", "argv": ["b.py"], "label": "r2-run"}},
            "observation": {"id": run_jid, "state": "running", "started": now_ts - 40, "queue": {"state": "claimed"}},
        })
        targets_store.reserve({
            "id": unobs_jid, "request_id": "req-r2-unobs", "fingerprint": "fp-r2-unobs",
            "execution_node_id": "remote-node-r2", "submitted_at": now_ts - 20,
            "request": {"spec": {"bin": "experiment", "argv": ["c.py"], "label": "r2-unobs"}},
            "observation": None,
        })
        # SQL pushdown on JobTargets.list_recent(states=...) skips `done` while preserving `claimed` & `observation=None`
        active_t = targets_store.list_recent(50, 0, states=("preparing", "queued", "claimed", "blocked", "unknown"))
        active_t_ids = {r["id"] for r in active_t}
        self.assertIn(run_jid, active_t_ids)
        self.assertIn(unobs_jid, active_t_ids)
        self.assertNotIn(done_jid, active_t_ids)
        done_t = targets_store.list_recent(50, 0, states=("done",))
        done_t_ids = {r["id"] for r in done_t}
        self.assertIn(done_jid, done_t_ids)
        self.assertNotIn(run_jid, done_t_ids)
        # Verify EXPLAIN QUERY PLAN for `running` uses indexed SEARCH (NOT SCAN!) and preserves unsent cancelled jobs on `finished`
        with sqlite3.connect(self.jobs.dispatch.queue.path) as qdb:
            plan_rows = qdb.execute(
                "EXPLAIN QUERY PLAN SELECT value FROM job_targets "
                "WHERE COALESCE(json_extract(value, '$.observation.queue.state'), '') "
                "IN ('preparing', 'queued', 'claimed', 'blocked', 'unknown', '') "
                "ORDER BY COALESCE(json_extract(value, '$.observation.started'), "
                "CASE WHEN json_extract(value, '$.observation') IS NULL "
                "THEN json_extract(value, '$.submitted_at') ELSE 0 END, 0) DESC, job_id DESC LIMIT 200 OFFSET 0"
            ).fetchall()
            plan_txt = " ".join(str(r[-1]) for r in plan_rows)
            self.assertIn("SEARCH job_targets USING INDEX idx_job_targets_obs_state_v2", plan_txt)
            self.assertNotIn("SCAN job_targets", plan_txt)
        # Remote unsent cancelled target (observation=None, sent_at=None, stop=cancel) MUST appear in ?state=finished
        canc_jid = "a10000000004"
        targets_store.reserve({
            "id": canc_jid, "request_id": "req-r2-canc", "fingerprint": "fp-r2-canc",
            "execution_node_id": "remote-node-r2", "submitted_at": now_ts - 15, "sent_at": None,
            "stop": {"action": "cancel", "at": now_ts - 10, "reason": "user"},
            "device_selection": {"serial": "remote-phone"},
            "request": {"spec": {"bin": "experiment", "argv": ["d.py"], "label": "r2-canc"}},
            "observation": None,
        })
        code_fin, fin_jobs = self.web("GET", "/jobs?state=finished&outcome=cancelled&limit=50", steer=False)
        self.assertEqual(code_fin, 200, fin_jobs)
        self.assertIn(canc_jid, {j["id"] for j in fin_jobs["items"]})

        # ── 3. P1-1 / P1-4: ETag + 304 + Vary on tree / specs / samples / download?list=1 / image source ──
        jid_img = "444444444444"
        png_bytes = _make_png(16, 16)
        manifest_doc = {
            "notes_pad": "x" * 700,
            "frames": [{
                "job": jid_img, "frame": "1",
                "tiers": {
                    "1184x540": {"tonemapped": {"path": f"job:{jid_img}:540.png", "bytes": len(png_bytes)}},
                    "3156x1440": {"tonemapped": {"path": f"job:{jid_img}:1440.png", "bytes": len(png_bytes)}},
                },
            }],
        }
        rid_r2 = "yh-r2-cache-compact"
        self._register_dataset(
            jid_img, rid_r2,
            game_id="异环", device="REDMAGIC NX809J",
            manifest_doc=manifest_doc,
            png_files={"540.png": png_bytes, "1440.png": png_bytes},
        )
        for path, exp_cc in (
            ("/dash/api/datasets/tree?include_raw=1", "private, no-cache"),
            ("/dash/api/datasets/specs", "private, no-cache"),
            ("/dash/api/datasets/samples", "private, no-cache"),
            (f"/dash/api/results/{rid_r2}/download?list=1", "private, max-age=300"),
        ):
            st1, h1, b1 = raw_req(path, {"Accept-Encoding": "gzip"})
            self.assertEqual(st1, 200, path)
            self.assertEqual(h1.get("cache-control"), exp_cc, path)
            self.assertIn("accept-encoding", (h1.get("vary") or "").lower(), path)
            etag1 = h1.get("etag")
            self.assertTrue(etag1, f"missing ETag on {path}")
            raw_b1 = gzip.decompress(b1) if h1.get("content-encoding") == "gzip" else b1
            json.loads(raw_b1.decode("utf-8"))
            st304, h304, b304 = raw_req(path, {"Accept-Encoding": "gzip", "If-None-Match": etag1})
            self.assertEqual(st304, 304, path)
            self.assertEqual(b304, b"", path)
            self.assertNotIn("content-length", h304, path)
            self.assertIn("accept-encoding", (h304.get("vary") or "").lower(), path)

        # Immutable image source under `/results/<rid>/sources/<name>` gets max-age=300 + ETag + 304
        jid_src = "444444444445"
        src_jpg = b"\xff\xd8\xff\xe0" + b"\x11" * 128 + b"\xff\xd9"
        out_dir_src = Path(self.jobs.path(jid_src, "out"))
        out_dir_src.mkdir(parents=True, exist_ok=True)
        (out_dir_src / "frame0.jpg").write_bytes(src_jpg)
        code_reg, res_reg = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1",
            "result_id": "r2-img-source-test",
            "title": "r2-img-source-test",
            "job_id": jid_src,
            "labels": {"game_id": "异环", "device": "REDMAGIC NX809J"},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["fixture"],
            "sources": [{"name": "frame0", "kind": "job_output", "job_id": jid_src, "path": "frame0.jpg"}],
        })
        self.assertEqual(code_reg, 201, res_reg)
        st_img_src, h_img_src, b_img_src = raw_req("/dash/api/results/r2-img-source-test/sources/frame0")
        self.assertEqual(st_img_src, 200)
        self.assertEqual(b_img_src, src_jpg)
        self.assertEqual(h_img_src.get("cache-control"), "private, max-age=300")
        self.assertTrue(h_img_src.get("etag"))
        st_img_304, h_img_304, b_img_304 = raw_req(
            "/dash/api/results/r2-img-source-test/sources/frame0",
            {"If-None-Match": h_img_src["etag"]},
        )
        self.assertEqual(st_img_304, 304)
        self.assertEqual(b_img_304, b"")
        self.assertNotIn("content-length", h_img_304)
        # RFC 9110 §14.2: If-None-Match takes precedence over Range on immutable image sources -> 304 (not 206)
        st_img_rng304, h_img_rng304, b_img_rng304 = raw_req(
            "/dash/api/results/r2-img-source-test/sources/frame0",
            {"If-None-Match": h_img_src["etag"], "Range": "bytes=0-15"},
        )
        self.assertEqual(st_img_rng304, 304)
        self.assertEqual(b_img_rng304, b"")
        self.assertNotIn("content-length", h_img_rng304)
        # If-Range mismatch on immutable image source falls back to full 200 WITH image/jpeg + private max-age=300 + ETag
        st_img_ifr, h_img_ifr, b_img_ifr = raw_req(
            "/dash/api/results/r2-img-source-test/sources/frame0",
            {"If-Range": '"stale-etag"', "Range": "bytes=0-15"},
        )
        self.assertEqual(st_img_ifr, 200)
        self.assertEqual(b_img_ifr, src_jpg)
        self.assertEqual(h_img_ifr.get("content-type"), "image/jpeg")
        self.assertEqual(h_img_ifr.get("cache-control"), "private, max-age=300")
        self.assertEqual(h_img_ifr.get("etag"), h_img_src["etag"])

        # Formal non-inline download STILL stays `Cache-Control: no-store`
        f0 = self.web("GET", f"/results/{rid_r2}/download?list=1", steer=False)[1]["frames"][0]["name"]
        st_dl, h_dl, b_dl = raw_req(f"/dash/api/results/{rid_r2}/download?frame={f0}&tier=1184x540&channel=tonemapped")
        self.assertEqual(st_dl, 200)
        self.assertEqual(b_dl, png_bytes)
        self.assertEqual(h_dl.get("cache-control"), "no-store")
        # Expired 600s SWR on /datasets/samples returns immediately AND actually recomputes in background (not no-op)
        with self.board._samples_cache_lock:
            sig_s, _, out_s, err_s = self.board._samples_snapshot
            self.board._samples_snapshot = (sig_s, time.monotonic() - (dash.SAMPLES_CACHE_TTL_S + 5.0), out_s, err_s)
        recomp_ev = threading.Event()

        def _fake_samples(_js, _rid):
            recomp_ev.set()
            return []

        with mock.patch("dataset_samples.samples", side_effect=_fake_samples):
            st_swr, _, _ = raw_req("/dash/api/datasets/samples")
            self.assertEqual(st_swr, 200)
            self.assertTrue(recomp_ev.wait(timeout=3.0), "expired SWR background refresh must actually recompute")
        # Wait for single-flight background thread to settle before continuing
        for _ in range(50):
            if not getattr(self.board, "_samples_bg_inflight", False):
                break
            time.sleep(0.02)
        # Concurrent refresh generation guard: slower earlier refresh MUST NOT overwrite newer refresh's cached result
        gate_old = threading.Event()
        started_old = threading.Event()
        call_n = [0]

        def _racy_samples(_js, rid):
            if rid != rid_r2:
                return []
            call_n[0] += 1
            if call_n[0] == 1:
                started_old.set()
                gate_old.wait(timeout=3.0)
                return [{"label": "old-stale"}]
            return [{"label": "new-fresh"}]

        with mock.patch("dataset_samples.samples", side_effect=_racy_samples):
            t_old = threading.Thread(target=lambda: raw_req("/dash/api/datasets/samples?refresh=1"))
            t_old.start()
            self.assertTrue(started_old.wait(timeout=3.0))
            st_new, _, b_new = raw_req("/dash/api/datasets/samples?refresh=1")
            self.assertEqual(st_new, 200)
            self.assertEqual(json.loads(b_new)["items"][rid_r2], [{"label": "new-fresh"}])
            gate_old.set()
            t_old.join(timeout=3.0)
        st_after, _, b_after = raw_req("/dash/api/datasets/samples")
        self.assertEqual(st_after, 200)
        self.assertEqual(json.loads(b_after)["items"][rid_r2], [{"label": "new-fresh"}])

        # Registry write invalidation generation guard: stale concurrent read MUST NOT resurrect old registry after write
        reg_started = threading.Event()
        reg_release = threading.Event()
        reg_calls = [0]

        def _racy_reg_read(_self):
            reg_calls[0] += 1
            if reg_calls[0] == 1:
                reg_started.set()
                reg_release.wait(timeout=3.0)
                return {"devices": [{"device_id": "old-dev"}]}
            return {"devices": [{"device_id": "new-dev"}]}

        self.board.invalidate_registry_cache()
        with mock.patch("device_registry.DeviceRegistry.read", new=_racy_reg_read):
            t_reg_old = threading.Thread(target=lambda: self.board._local_registry_cached(ttl_s=60.0))
            t_reg_old.start()
            self.assertTrue(reg_started.wait(timeout=3.0))
            self.board.invalidate_registry_cache()
            fresh_reg = self.board._local_registry_cached(ttl_s=60.0)
            self.assertEqual(fresh_reg, {"devices": [{"device_id": "new-dev"}]})
            reg_release.set()
            t_reg_old.join(timeout=3.0)
            cached_reg = self.board._local_registry_cached(ttl_s=60.0)
            self.assertEqual(cached_reg, {"devices": [{"device_id": "new-dev"}]})

        # ── 4. P1-1/P1-4: `_keep_fleet_fresh` uses memory-only timestamps (0 leases calls, 0 cleaner.run calls!) ──
        import node_fleet
        slow_leases = mock.MagicMock()
        slow_leases.bins = {"phonefarm": ("/bin/true", "/tmp")}
        slow_leases.env = {}
        slow_leases.snapshot.side_effect = AssertionError("keep_fleet_fresh must NEVER call leases.snapshot()")
        fs_base = Path(self.jobs.data_root)
        fs_meta = node_fleet.FleetState(str(fs_base / "pf"), None, str(fs_base / "shots"), lease_state=slow_leases)
        fs_meta.cleaner = mock.MagicMock()
        fs_meta.cleaner.run.side_effect = AssertionError("keep_fleet_fresh must NEVER call cleaner.run()")
        self.addCleanup(fs_meta.close)
        orig_mon = self.board.monitor
        try:
            # Cold node with no known devices -> zero probes
            self.board.monitor = fs_meta
            self.board._keep_fleet_fresh()
            slow_leases.snapshot.assert_not_called()
            # Fresh sampled node -> GET /dash MUST NOT call leases.snapshot()
            fs_meta._sampled_at = time.time()
            fs_meta._last_seen = {"SER1": fs_meta._sampled_at}
            st_dash, _, _ = raw_req("/dash")
            self.assertEqual(st_dash, 200)
            slow_leases.snapshot.assert_not_called()
            # Stale sampled node -> refreshes metadata ONLY, zero leases.snapshot(), zero cleaner.run()!
            probe_ev = threading.Event()

            def _fake_sample(*_a, **_kw):
                probe_ev.set()
                return ({"devices": [{"serial": "SER1", "online": True}]}, None, None)

            fs_meta._sampled_at = time.time() - 200.0
            with mock.patch.object(fs_meta, "_sample", side_effect=_fake_sample):
                self.board._keep_fleet_fresh()
                self.assertTrue(probe_ev.wait(timeout=3.0))
            slow_leases.snapshot.assert_not_called()
            fs_meta.cleaner.run.assert_not_called()
        finally:
            self.board.monitor = orig_mon

        # Concurrent FleetState race isolation: stale keep-alive MUST NEVER overwrite or prematurely wake regular request()!
        # Subcase A: regular finishes BEFORE stale meta -> stale meta discarded (no offline regression, no history append)
        reg_leases_a = mock.MagicMock()
        reg_leases_a.bins = {"phonefarm": ("/bin/true", "/tmp")}
        reg_leases_a.env = {}
        reg_leases_a.reclaimed = None
        reg_leases_a.snapshot.return_value = {"status": "clear", "error": None, "entries": []}
        fs_race_a = node_fleet.FleetState(str(fs_base / "pf_a"), None, str(fs_base / "shots_a"), lease_state=reg_leases_a)
        self.addCleanup(fs_race_a.close)
        meta_a_started = threading.Event()
        meta_a_release = threading.Event()
        sample_a_n = [0]

        def _sample_race_a(*_a, **_kw):
            sample_a_n[0] += 1
            if sample_a_n[0] == 1:
                meta_a_started.set()
                meta_a_release.wait(timeout=3.0)
                return ({"devices": [{"serial": "RACE1", "online": False}]}, None, None)
            return ({"devices": [{"serial": "RACE1", "online": True}]}, None, None)

        with mock.patch.object(fs_race_a, "_sample", side_effect=_sample_race_a):
            self.assertTrue(fs_race_a.refresh_metadata_async(min_age_s=0.0))
            self.assertTrue(meta_a_started.wait(timeout=3.0))
            snap_reg = fs_race_a.request(wait=3.0, observe=False)
            self.assertEqual(snap_reg["devices"][0]["online"], True)
            hist_before = len(fs_race_a.history())
            ts_before = snap_reg["sampled_at"]
            meta_a_release.set()
            for _ in range(50):
                if not getattr(fs_race_a, "_meta_refreshing", False):
                    break
                time.sleep(0.01)
            snap_after = fs_race_a.snapshot()
            self.assertEqual(snap_after["devices"][0]["online"], True)
            self.assertEqual(snap_after["sampled_at"], ts_before)
            self.assertEqual(len(fs_race_a.history()), hist_before)

        # Subcase B: stale meta finishes BEFORE regular -> MUST NOT prematurely wake request(wait) with offline result!
        fs_race_b = node_fleet.FleetState(str(fs_base / "pf_b"), None, str(fs_base / "shots_b"), lease_state=reg_leases_a)
        self.addCleanup(fs_race_b.close)
        meta_b_started = threading.Event()
        meta_b_release = threading.Event()
        reg_b_started = threading.Event()
        reg_b_release = threading.Event()
        sample_b_n = [0]

        def _sample_race_b(*_a, **_kw):
            sample_b_n[0] += 1
            if sample_b_n[0] == 1:
                meta_b_started.set()
                meta_b_release.wait(timeout=3.0)
                return ({"devices": [{"serial": "RACE2", "online": False}]}, None, None)
            reg_b_started.set()
            reg_b_release.wait(timeout=3.0)
            return ({"devices": [{"serial": "RACE2", "online": True}]}, None, None)

        req_b_done = threading.Event()
        req_b_res = {}

        def _call_req_b():
            req_b_res["snap"] = fs_race_b.request(wait=3.0, observe=False)
            req_b_done.set()

        with mock.patch.object(fs_race_b, "_sample", side_effect=_sample_race_b):
            self.assertTrue(fs_race_b.refresh_metadata_async(min_age_s=0.0))
            self.assertTrue(meta_b_started.wait(timeout=3.0))
            t_req_b = threading.Thread(target=_call_req_b, daemon=True)
            t_req_b.start()
            self.assertTrue(reg_b_started.wait(timeout=3.0))
            # Let stale meta finish while regular sample is still in flight
            meta_b_release.set()
            for _ in range(50):
                if not getattr(fs_race_b, "_meta_refreshing", False):
                    break
                time.sleep(0.01)
            self.assertFalse(req_b_done.is_set(), "stale meta must NOT prematurely wake regular request(wait)")
            reg_b_release.set()
            self.assertTrue(req_b_done.wait(timeout=3.0))
            self.assertEqual(req_b_res["snap"]["devices"][0]["online"], True)

        # ── 5. P1-2: `/dash/api/command` archived zombie question filter + phones[] online/status/display_model ──
        fake_agents = [
            {"name": "active-agent", "enabled": True, "tags": []},
            {"name": "retired-agent", "enabled": False, "tags": []},
        ]
        fake_notes = [
            {
                "id": "n-old-zombie", "research_id": "r-1", "actor_label": "retired-agent",
                "updated_at": now_ts - 40 * 86400, "ask": True, "question_unanswered": True, "text": "旧僵尸提问",
            },
            {
                "id": "n-live-q", "research_id": "r-1", "actor_label": "active-agent",
                "updated_at": now_ts - 60, "ask": True, "question_unanswered": True, "text": "当前有效提问",
            },
        ]
        fake_fleet_cmd = mock.MagicMock()
        fake_fleet_cmd.snapshot.return_value = {
            "sampled_at": now_ts,
            "devices": [
                {"serial": "SER-OK", "brand": "OnePlus", "model": "PLC110", "state": "device", "online": True},
                {"serial": "SER-UNAUTH", "brand": None, "model": None, "state": "unauthorized", "online": False},
            ],
        }
        cm = dash_command.CommandModel(self.jobs, fake_fleet_cmd, ttl=0.01)
        with mock.patch.object(cm, "_every", side_effect=lambda kind: fake_notes if kind == "note" else []), \
                mock.patch.object(self.jobs.agents, "list", return_value=fake_agents):
            cmd_snap = cm.get(all_jobs=False, days=7)
        self.assertEqual(cmd_snap["archived_questions_count"], 1)
        notes_by_id = {n["id"]: n for n in cmd_snap["notes"]}
        self.assertFalse(notes_by_id["n-old-zombie"]["open"])
        self.assertTrue(notes_by_id["n-old-zombie"]["archived"])
        self.assertTrue(notes_by_id["n-live-q"]["open"])
        self.assertFalse(notes_by_id["n-live-q"]["archived"])
        phones_by_s = {p["serial"]: p for p in cmd_snap["phones"]}
        self.assertTrue(phones_by_s["SER-OK"]["online"])
        self.assertEqual(phones_by_s["SER-OK"]["status"], "online")
        self.assertEqual(phones_by_s["SER-OK"]["market_name"], "OnePlus Ace 5 Ultra")
        self.assertIn("OnePlus Ace 5 Ultra", phones_by_s["SER-OK"]["display_model"])
        self.assertFalse(phones_by_s["SER-UNAUTH"]["online"])
        self.assertEqual(phones_by_s["SER-UNAUTH"]["status"], "offline")

        # ── 6. P1-2: `/dash/api/nodes` attaches `retired: bool` matching fleet_health 3-day threshold ──
        old_node_entry = {
            "node_id": "11111111111111111111111111111111", "name": "retired-box",
            "last_seen_at": now_ts - 10 * 86400, "snapshot": {"at": now_ts - 10 * 86400},
        }
        fresh_node_entry = {
            "node_id": "22222222222222222222222222222222", "name": "fresh-box",
            "last_seen_at": now_ts - 10, "snapshot": {"at": now_ts - 10},
        }
        pub_old = self.jobs.directory._public(old_node_entry)
        pub_fresh = self.jobs.directory._public(fresh_node_entry)
        self.assertTrue(pub_old["retired"])
        self.assertFalse(pub_fresh["retired"])

        # ── 7. P1-7/P2-4: `storage.disks` merges same `disk_group`/same `ssh.destination`, NEVER merges distinct groups/hosts/unknown ──
        deduped = dash.Dash._dedup_storage_disks([
            ({"id": "server-10t", "name": "10T 共享盘（冷存储）", "role": "cold",
              "ok": True, "pending": False, "total_bytes": 10_995_116_277_760, "free_bytes": 10_059_423_494_144,
              "used_pct": 8.5, "below_floor": False}, None, "user@host-a", "grp-10t"),
            ({"id": "server-10t-delivery", "name": "10T 共享盘（交付目录）", "role": "delivery",
              "ok": True, "pending": False, "total_bytes": 10_995_116_277_760, "free_bytes": 10_059_423_494_144,
              "used_pct": 8.5, "below_floor": False}, None, "user@host-a", "grp-10t"),
            ({"id": "server-10t-other-host", "name": "另一台主机 10T 盘", "role": "replica",
              "ok": True, "pending": False, "total_bytes": 10_995_116_277_760, "free_bytes": 10_059_423_494_144,
              "used_pct": 8.5, "below_floor": False}, None, "user@host-b", "grp-other"),
            ({"id": "unknown-disk-1", "name": "未知标识盘 A", "role": "cold",
              "ok": True, "pending": False, "total_bytes": 2_000_000_000_000, "free_bytes": 1_500_000_000_000,
              "used_pct": 25.0, "below_floor": False}, None, "", None),
            ({"id": "unknown-disk-2", "name": "未知标识盘 B", "role": "replica",
              "ok": True, "pending": False, "total_bytes": 2_000_000_000_000, "free_bytes": 1_500_000_000_000,
              "used_pct": 25.0, "below_floor": False}, None, "", None),
        ])
        self.assertEqual(len(deduped), 4)
        self.assertEqual(deduped[0]["name"], "10T 共享盘（冷存储 / 交付目录）")
        self.assertEqual(deduped[0]["merged_ids"], ["server-10t", "server-10t-delivery"])
        self.assertEqual(deduped[1]["id"], "server-10t-other-host")
        self.assertEqual(deduped[2]["id"], "unknown-disk-1")
        self.assertEqual(deduped[3]["id"], "unknown-disk-2")
        # Transitive grouping (order-independent): A(st_dev=42, dg="g"), B(st_dev=42, dg=None), C(ssh, dg="g") -> 1 group!
        # Same host with different explicit disk_groups ("g1" vs "g2") stays strictly separate.
        item_a = ({"id": "A", "name": "10T 共享盘（冷存储）", "role": "cold", "ok": True, "pending": False,
                   "total_bytes": 10_000_000_000_000, "free_bytes": 8_000_000_000_000, "used_pct": 20.0, "below_floor": False},
                  42, "", "g")
        item_b = ({"id": "B", "name": "10T 共享盘（本地挂载）", "role": "replica", "ok": True, "pending": False,
                   "total_bytes": 10_000_000_000_000, "free_bytes": 7_990_000_000_000, "used_pct": 20.1, "below_floor": False},
                  42, "", None)
        item_c = ({"id": "C", "name": "10T 共享盘（交付目录）", "role": "delivery", "ok": True, "pending": False,
                   "total_bytes": 10_000_000_000_000, "free_bytes": 8_000_000_000_000, "used_pct": 20.0, "below_floor": False},
                  None, "user@host-a", "g")
        item_d = ({"id": "D", "name": "10T 独立盘（其他分组）", "role": "replica", "ok": True, "pending": False,
                   "total_bytes": 10_000_000_000_000, "free_bytes": 8_000_000_000_000, "used_pct": 20.0, "below_floor": False},
                  None, "user@host-a", "g-other")
        for order in ([item_a, item_b, item_c, item_d], [item_c, item_b, item_a, item_d], [item_b, item_c, item_a, item_d]):
            tr = dash.Dash._dedup_storage_disks(order)
            self.assertEqual(len(tr), 2)
            grp_sets = [set(d.get("merged_ids") or [d["id"]]) for d in tr]
            self.assertIn({"A", "B", "C"}, grp_sets)
            self.assertIn({"D"}, grp_sets)
        # All 6 permutations of 3 SSH targets (500 / 504 / 508 GiB on 1000 GiB -> 0.5% drift = 5 GiB) must merge into 1 group!
        import itertools
        gib = 1 << 30
        ssh_chain = [
            ({"id": "S1", "name": "共享盘（冷）", "role": "cold", "ok": True, "pending": False,
              "total_bytes": 1000 * gib, "free_bytes": 500 * gib, "used_pct": 50.0, "below_floor": False},
             None, "user@host-z", None),
            ({"id": "S2", "name": "共享盘（交）", "role": "delivery", "ok": True, "pending": False,
              "total_bytes": 1000 * gib, "free_bytes": 504 * gib, "used_pct": 49.6, "below_floor": False},
             None, "user@host-z", None),
            ({"id": "S3", "name": "共享盘（备）", "role": "replica", "ok": True, "pending": False,
              "total_bytes": 1000 * gib, "free_bytes": 508 * gib, "used_pct": 49.2, "below_floor": False},
             None, "user@host-z", None),
        ]
        for perm in itertools.permutations(ssh_chain):
            tr_p = dash.Dash._dedup_storage_disks(list(perm))
            self.assertEqual(len(tr_p), 1, [x[0]["id"] for x in perm])
            self.assertEqual(set(tr_p[0]["merged_ids"]), {"S1", "S2", "S3"})

        # ── 8. P2-4: `fleet_health` human-readable Chinese durations in alerts ──
        self.assertEqual(fleet_health.format_duration_zh(45), "45 秒")
        self.assertEqual(fleet_health.format_duration_zh(286), "4 分 46 秒")
        self.assertEqual(fleet_health.format_duration_zh(35558), "9.9 小时")
        self.assertEqual(fleet_health.format_duration_zh(172800), "2 天")
        fh_zh = fleet_health.evaluate(
            local_node_id="local-n", local_node_name="center-host",
            local_fleet={"stale": True, "age_s": 286.0, "devices": [], "last_seen": {"VANISHED1": now_ts - 35558}},
            remote_nodes=[{
                "node_id": "rem-n-12345678", "name": "remote-box",
                "connection": {"status": "disconnected", "last_seen_at": now_ts - 7200},
                "snapshot": {"at": now_ts - 7200, "fleet": {"devices": []}},
            }],
            now=now_ts,
        )
        details = "\n".join(a["detail"] for a in fh_zh["alerts"])
        self.assertIn("快照已过期", details)
        self.assertIn("4 分 46 秒", details)
        self.assertIn("9.9 小时前", details)
        self.assertIn("失联 2 小时", details)
        self.assertNotIn("stale（滞后", details)
        self.assertNotIn("35558s", details)


if __name__ == "__main__":
    unittest.main()
