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
import http.client
import json
import struct
import subprocess
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

import test_core_flow_web_cli as core  # puts harness-ops/node on sys.path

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
            ("HUAWEI Mate 70 Pro (OpenHarmony 7.1)", {}, "openharmony-7.1"),
            ("HUAWEI LMR-AL10", {"transport": "hdc"}, "openharmony-7.1"),
            ("HUAWEI LMR-AL00", {"os_str": "Android 12 (SDK 31)", "brand": "HUAWEI"}, "harmonyos-4.3"),
            ("REDMAGIC NX809J", {"os_str": "Android 16 (SDK 36)", "brand": "REDMAGIC"}, "android-16-redmagic"),
            ("ONEPLUS PLC110", {"os_str": "Android 15 (SDK 35)", "brand": "OnePlus"}, "android-15-coloros"),
            ("OnePlus PKG110", {"os_str": "Android 16 (SDK 36)", "brand": "OnePlus"}, "android-16-coloros"),
            ("HONOR AAP-AN00", {}, "android-magicos"),
        ]
        for label, kw, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(dataset_tree.classify_os(label, **kw)["os_key"], expected)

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
            self.assertIn("android-15-coloros", os_map)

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

            # ColorOS 15 -> 洛克王国 shows 4/8 + dynamic_mask + explained missing channels
            cos_games = {g["game_key"]: g for g in os_map["android-15-coloros"]["games"]}
            roco_leaf = cos_games["roco"]["modalities"][0]["datasets"][0]
            self.assertEqual(roco_leaf["standard_coverage"]["present"], 4)
            self.assertIn("dynamic_mask", roco_leaf["standard_coverage"]["extra_channels"])
            self.assertIn("UE4 Forward", roco_leaf["missing_channels"]["motion_vectors"])

            # 3. True lossless 1440p & 540p inline image serving + exact dimensions + #264 per-frame png + fail-closed 415
            self.assertEqual(dataset_specs.CACHE_VERSION, 4)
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
            self.assertIn("game", unmatched_by_name["yh-vulkan-ue5-capture"]["skip_reason_zh"])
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

                # Upgrade mirror commit to include --manual-entry
                (work / "dataset" / "gi_replay.py").write_text("# new version with --human-play and --manual-entry\n", encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
