"""End-to-end tests for platform dataset compaction (orchestrating HGamey/experiments via
job_experiment: export_compact.py + release.py compact-manifest, checkpoint resume, automatic
result registration) and confirmed, audited raw deletion."""
import hashlib
import http.client
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

import test_core_flow_web_cli as core   # puts harness-ops/node on sys.path
from artifact_io import SafeRoot
import dash
from http_server_fixture import start_http_server
from node_service import Jobs, make_handler

TIERS = [(8, 4), (16, 8)]
CAPTURE = "a1a1a1a1a1a1"
INDEX = "b2b2b2b2b2b2"
FRAMES = ["f0001", "f0002"]
NAMES = [f"{CAPTURE[:8]}-{f}" for f in FRAMES]


def git(*args, cwd=None):
    return subprocess.run(
        ["git", "-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def make_rgba_raw(w, h, seed, opaque=True):
    buf = bytearray(w * h * 4)
    for i in range(w * h):
        buf[4 * i] = (i * 5 + seed) % 256
        buf[4 * i + 1] = (i * 11 + seed * 3) % 256
        buf[4 * i + 2] = (i * 17 + seed * 7) % 256
        buf[4 * i + 3] = 255 if opaque else ((i * 13 + seed) % 256)
    return bytes(buf)


def make_mv_raw(w, h, seed):
    """A2R10G10B10_UNORM with non-zero 2-bit A channel (must become 4-channel RGBA EXR)."""
    words = []
    for i in range(w * h):
        r = (509 + ((i + seed) % 7) - 3) & 1023
        g = (509 + ((i * 2 + seed) % 7) - 3) & 1023
        b = 1023 if (i % 5 == 0) else 0
        a = 1 if (i % 3 == 0) else 0
        words.append((a << 30) | (r << 20) | (g << 10) | b)
    return struct.pack(f"<{w * h}I", *words)


def make_depth_raw(w, h, seed):
    words = [((i * 131 + seed * 17) & 0x00FFFFFF) for i in range(w * h)]
    return struct.pack(f"<{w * h}I", *words)


# Minimal experiments fixture mirroring HGamey/experiments dataset/export_compact.py & dataset/release.py
FIXTURE_EXPORT_COMPACT = r'''#!/usr/bin/env python3
import argparse, hashlib, json, shutil, sys
from pathlib import Path
import numpy as np
from PIL import Image
import OpenEXR

def _same(a, b):
    return a.dtype == b.dtype and a.shape == b.shape and a.tobytes() == b.tobytes()

def convert_frame(src_dir, out_root):
    meta = json.loads((src_dir / "frame.json").read_text(encoding="utf-8"))
    name = src_dir.name
    final = out_root / name
    if (final / "frame.json").is_file():
        done = json.loads((final / "frame.json").read_text(encoding="utf-8"))["tiers"]
        wanted = {(t, c): it.get("sha256") for t, chs in meta["tiers"].items() for c, it in chs.items()}
        listed = {(t, c) for t, chs in done.items() for c in chs}
        if listed != set(wanted) or any(done[t][c]["raw"].get("sha256") != sha for (t, c), sha in wanted.items()):
            sys.exit(f"{final}: existing compact output has different raw sha256")
        return False
    partial = out_root / f".{name}.partial"
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir(parents=True)
    entry = {k: v for k, v in meta.items() if k != "tiers"}
    entry["tiers"] = {}
    for tier, chs in meta["tiers"].items():
        for ch, item in chs.items():
            raw = (src_dir / item["file"]).read_bytes()
            if len(raw) != item["bytes"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
                sys.exit(f"{name}/{tier}/{ch}: raw digest mismatch")
            w, h = item["size"]
            if ch in ("tonemapped", "albedo", "ui"):
                arr = np.frombuffer(raw, np.uint8).reshape(h, w, 4)
                if item.get("row_order") != "top_first":
                    arr = arr[::-1]
                pixels = arr[..., :3].copy() if (arr[..., 3] == 255).all() else arr.copy()
                rel = f"{tier}/{ch}.png"
                dst = partial / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                Image.fromarray(pixels).save(dst, compress_level=6)
                with Image.open(dst) as back:
                    if not _same(np.asarray(back), pixels):
                        sys.exit("PNG readback mismatch")
                fmt = "PNG 8 位 RGB" if pixels.shape[2] == 3 else "PNG 8 位 RGBA"
            elif ch == "depth":
                words = np.frombuffer(raw, "<u4").reshape(h, w)
                if (words >> 24).any():
                    sys.exit("depth stencil non-zero")
                dep = ((words & 0x00FFFFFF).astype(np.float64) / float(0x00FFFFFF))[::-1].astype(np.float32)
                rel = f"{tier}/{ch}.exr"
                dst = partial / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                with OpenEXR.File({"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage},
                                  {"Y": np.ascontiguousarray(dep, dtype=np.float32)}) as f:
                    f.write(str(dst))
                with OpenEXR.File(str(dst), separate_channels=True) as f:
                    if not _same(f.channels()["Y"].pixels, np.ascontiguousarray(dep, dtype=np.float32)):
                        sys.exit("depth EXR readback mismatch")
                fmt = "OpenEXR ZIP, Y float32"
            elif ch == "motion_vectors":
                words = np.frombuffer(raw, "<u4").reshape(h, w)[::-1]
                r_c = ((words >> 20) & 1023).astype(np.float64) - 509.0
                g_c = ((words >> 10) & 1023).astype(np.float64) - 509.0
                channels = {
                    "R": (np.sign(r_c) * (r_c / 511.5) ** 2 * w).astype(np.float32),
                    "G": (-np.sign(g_c) * (g_c / 511.5) ** 2 * h).astype(np.float32),
                    "B": ((words & 1023).astype(np.float32) / np.float32(1023)),
                }
                alpha = words >> 30
                if alpha.any():
                    channels["A"] = alpha.astype(np.float32) / np.float32(3)
                rel = f"{tier}/{ch}.exr"
                dst = partial / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                expected = {k: np.ascontiguousarray(v, dtype=np.float32) for k, v in channels.items()}
                with OpenEXR.File({"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage}, dict(expected)) as f:
                    f.write(str(dst))
                with OpenEXR.File(str(dst), separate_channels=True) as f:
                    back = {k: c.pixels for k, c in f.channels().items()}
                    if sorted(back) != sorted(expected) or any(not _same(back[k], expected[k]) for k in expected):
                        sys.exit("mv EXR readback mismatch")
                fmt = f"OpenEXR ZIP, {' '.join(channels)} float32"
            else:
                sys.exit(f"unknown channel {ch}")
            body = dst.read_bytes()
            entry["tiers"].setdefault(tier, {})[ch] = {
                "file": rel, "size": [w, h], "format": fmt, "meaning": ch, "row_order": "top_first",
                "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                "raw": {k: item[k] for k in ("format", "bytes", "sha256", "row_order", "path") if k in item},
            }
    (partial / "frame.json").write_text(json.dumps(entry, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    partial.rename(final)
    return True

ap = argparse.ArgumentParser()
ap.add_argument("inputs", nargs="+")
ap.add_argument("--out", type=Path, required=True)
ap.add_argument("--workers", type=int, default=1)
a = ap.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
for inp in a.inputs:
    p = Path(inp)
    folders = [p] if (p / "frame.json").is_file() else sorted(f.parent for f in p.glob("*/frame.json"))
    for folder in folders:
        convert_frame(folder, a.out)
'''

FIXTURE_RELEASE = r'''#!/usr/bin/env python3
import json, re, subprocess
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve()

def publish_command(directory):
    commit = subprocess.check_output(["git", "-C", str(HERE.parent), "rev-parse", "HEAD"], text=True).strip()
    return f"pf-node --experiment {commit} experiment repro/publish_reports.py --reports {directory}"

def frame_name(entry, number):
    job, frame = entry.get("job"), entry.get("frame")
    if isinstance(job, str) and frame is not None:
        return f"{job[:8]}-{re.sub(r'[^A-Za-z0-9_.-]', '_', str(frame))[:64]}"
    return f"frame-{number:04d}"

def compact_tiers(folder, root):
    meta = json.loads((folder / "frame.json").read_text(encoding="utf-8"))
    at = folder.resolve().relative_to(root)
    tiers = {}
    for tier, members in meta["tiers"].items():
        for ch, item in members.items():
            size = (folder / item["file"]).stat().st_size
            if size != item["bytes"]:
                raise ValueError("size mismatch")
            tiers.setdefault(tier, {})[ch] = {
                "path": f"archive:{(at / item['file']).as_posix()}",
                **{k: item[k] for k in ("bytes", "sha256", "format", "size", "row_order", "meaning", "raw")},
            }
    return meta, tiers

def compact_manifest(args):
    doc = json.loads(args.old.read_text(encoding="utf-8"))
    root = args.root.resolve()
    frames = []
    for number, entry in enumerate(doc["frames"], 1):
        name = frame_name(entry, number)
        folder = root / "frames" / name
        _, tiers = compact_tiers(folder, root)
        old = {(t, c): it.get("raw", it)["sha256"] for t, ms in entry["tiers"].items() for c, it in ms.items()}
        new = {(t, c): it["raw"].get("sha256") for t, ms in tiers.items() for c, it in ms.items()}
        if new != old:
            raise ValueError(f"{name}: raw sha256 mismatch")
        frames.append({**entry, "tiers": tiers})
    counts = Counter(f["scene"] for f in frames)
    doc.update(
        frames=frames,
        jobs=list(dict.fromkeys(f["job"] for f in frames)),
        scenes=list(counts),
        scene_frame_counts=counts,
        size_bytes=sum(a["bytes"] for f in frames for t in f["tiers"].values() for a in t.values()),
        compact={
            "by": "HGamey/experiments dataset/export_compact.py",
            "formats": "PNG / OpenEXR",
            "lossless": "每个文件由 raw 无损转换，读回后和 raw 解码的数组逐位相同",
            "row_order": "top_first",
            "raw_size_bytes": sum(a["raw"]["bytes"] for f in frames for t in f["tiers"].values() for a in t.values()),
        },
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(publish_command(args.out.parent))
'''


def wait_for_job(jobs, jid, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = jobs.status(jid)
        if st.get("state") == "finished":
            return st
        time.sleep(0.1)
    raise AssertionError(f"job {jid} did not finish within {timeout}s: {jobs.status(jid)}")


class DatasetCompactTests(unittest.TestCase):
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
        try:
            import OpenEXR  # noqa: F401
            import numpy  # noqa: F401
        except ImportError as exc:
            if os.environ.get("CI"):
                raise
            self.skipTest(f"OpenEXR/numpy not installed: {exc}")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        exp_src = self.tmp / "experiments-src"
        (exp_src / "dataset").mkdir(parents=True)
        (exp_src / "dataset" / "export_compact.py").write_text(FIXTURE_EXPORT_COMPACT, encoding="utf-8")
        (exp_src / "dataset" / "release.py").write_text(FIXTURE_RELEASE, encoding="utf-8")
        git("init", "-q", "-b", "main", str(exp_src))
        git("add", ".", cwd=exp_src)
        git("commit", "-qm", "compact tools", cwd=exp_src)
        self.exp_commit = git("rev-parse", "HEAD", cwd=exp_src)
        self.exp_remote = self.tmp / "experiments.git"
        git("clone", "-q", "--bare", str(exp_src), str(self.exp_remote))

        root = str(self.tmp / "node")
        self.archive = self.tmp / "dataset-archive"
        self.archive.mkdir(parents=True)
        self.archive_root = SafeRoot(str(self.archive))
        self.addCleanup(self.archive_root.close)
        self.jobs = Jobs(
            root, {"fixture": (sys.executable, root)}, data_dir=root,
            experiment_url=str(self.exp_remote), dataset_archive=self.archive_root,
        )
        self.addCleanup(self.jobs._read_root.close)

        def stop_workers():
            import job_runtime
            self.jobs.dispatch.close()
            for row in self.jobs.dispatch.queue.rows():
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and job_runtime.runner_alive(self.jobs._read_root, row["job_id"]):
                    time.sleep(0.05)

        self.addCleanup(stop_workers)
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
        self.steer_cookie = f"{dash.STEER_COOKIE}={board._cookie_val(core.STEER, b'hgamey-steer-v1')}"

    def _raw_get(self, path, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=30)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def _raw_post(self, path, body, headers=None):
        conn = http.client.HTTPConnection(*self.address, timeout=30)
        try:
            conn.request("POST", path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def _write_job(self, jid, files):
        for rel, data in files.items():
            path = Path(self.jobs.path(jid, "out", *rel.split("/")))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})

    def _register_raw_dataset(self, rid="ds-raw", frame_subset=None, index_jid=INDEX):
        frames_to_use = FRAMES if frame_subset is None else frame_subset
        raw_files = {}
        manifest_frames = []
        for idx, frame in enumerate(frames_to_use):
            tiers = {}
            for ti, (w, h) in enumerate(TIERS):
                tone = make_rgba_raw(w, h, 10 * idx + ti, opaque=True)
                ui = make_rgba_raw(w, h, 20 * idx + ti, opaque=False)
                dep = make_depth_raw(w, h, 30 * idx + ti)
                mv = make_mv_raw(w, h, 40 * idx + ti)
                entries = [
                    ("tonemapped", tone, "R8G8B8A8_UNORM", {}),
                    ("ui", ui, "R8G8B8A8_SRGB(43)", {"row_order": "top_first"}),
                    ("depth", dep, "D24_UNORM_S8_UINT", {}),
                    ("motion_vectors", mv, "A2R10G10B10_UNORM", {}),
                ]
                tiers[f"{w}x{h}"] = {}
                for ch, data, fmt, extra in entries:
                    rel = f"capture/{frame}_{ch}_{w}x{h}.raw"
                    raw_files[rel] = data
                    tiers[f"{w}x{h}"][ch] = {
                        "path": f"job:{CAPTURE}:{rel}", "size": [w, h],
                        "format": fmt, "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        **extra,
                    }
            manifest_frames.append({"frame": frame, "job": CAPTURE, "scene": "meadow", "tiers": tiers})
        self._write_job(CAPTURE, raw_files)
        total_bytes = sum(len(v) for v in raw_files.values())
        manifest_bytes = json.dumps({
            "schema": "hgamey/dataset-manifest@1",
            "dataset": "精简测试集",
            "version": "20261213",
            "game_id": "com.example.game",
            "pairing": "real",
            "scenes": ["meadow"],
            "jobs": [CAPTURE],
            "frames": manifest_frames,
            "size_bytes": total_bytes,
        }, ensure_ascii=False).encode("utf-8")
        self._write_job(index_jid, {f"{rid}-manifest.json": manifest_bytes})
        code, body = self.cli("POST", "/results", {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": "精简测试集原始版",
            "job_id": CAPTURE,
            "labels": {"game_id": "com.example.game", "device": "PhoneX"},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["synthetic"],
            "sources": [{"name": "dataset-manifest", "kind": "job_output", "job_id": index_jid,
                         "path": f"{rid}-manifest.json"}],
            "dataset": {"name": "精简测试集", "version": "20261213", "pairing": "real",
                        "frames": len(manifest_frames), "scenes": 1, "size_bytes": total_bytes},
        })
        self.assertEqual(code, 201, body)
        return raw_files

    def test_compact_job_png_exr_mv_alpha_and_purge(self):
        import OpenEXR
        raw_files = self._register_raw_dataset("ds-raw")

        # Before compacting: purge must be ineligible (409).
        code, status = self.cli("GET", "/results/ds-raw/compact")
        self.assertEqual(code, 200, status)
        self.assertTrue(status["can_compact"])
        self.assertFalse(status["purge"]["eligible"])
        code, err = self.cli("POST", "/results/ds-raw/purge-raw", {"confirm_result_id": "ds-raw"})
        self.assertEqual(code, 409, err)

        # Start compact platform job via API (resolves experiments main automatically).
        code, started = self.cli("POST", "/results/ds-raw/compact", {"workers": 1})
        self.assertEqual(code, 202, started)
        self.assertEqual(started["target_result_id"], "ds-raw-compact")
        self.assertEqual(started["experiment_commit"], self.exp_commit)
        jid = started["job"]["id"]
        done = wait_for_job(self.jobs, jid)
        self.assertEqual(done.get("outcome"), "succeeded", done)
        self.assertIn(self.exp_commit, done.get("argv", []))

        # Verify compact result was automatically registered, records experiment_commit, and supersedes ds-raw.
        code, comp_res = self.cli("GET", "/results/ds-raw-compact")
        self.assertEqual(code, 200, comp_res)
        self.assertEqual(comp_res["supersedes"], ["ds-raw"])
        self.assertTrue(any("逐位回读校验一致" in c for c in comp_res["manifest"]["claims"]))
        self.assertEqual(comp_res["metric_evidence"][0]["status"], "matched_source")

        code, comp_status = self.cli("GET", "/results/ds-raw-compact/compact")
        self.assertEqual(code, 200, comp_status)
        self.assertTrue(comp_status["is_compact"])
        self.assertTrue(comp_status["compact_report"]["bit_exact"])
        self.assertEqual(comp_status["compact_report"]["experiment_commit"], self.exp_commit)
        self.assertEqual(comp_status["compact_report"]["verified_files"], 16)
        self.assertEqual(comp_status["compact_report"]["converted_frames"], 2)
        self.assertEqual(comp_status["compact_report"]["skipped_frames"], 0)
        self.assertEqual(comp_status["compact_report"]["job_id"], jid)

        # Verify downloaded tar contains PNG (RGB/RGBA) and EXR (depth Y + motion_vectors RGBA with 4th channel A!).
        code, _, tar_bytes = self._raw_get("/results/ds-raw-compact/download",
                                           headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 200)
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            names = tf.getnames()
            self.assertIn(f"ds-raw-compact/{NAMES[0]}/8x4/tonemapped.png", names)
            self.assertIn(f"ds-raw-compact/{NAMES[0]}/8x4/ui.png", names)
            self.assertIn(f"ds-raw-compact/{NAMES[0]}/8x4/depth.exr", names)
            self.assertIn(f"ds-raw-compact/{NAMES[0]}/8x4/motion_vectors.exr", names)
            with Image.open(tf.extractfile(f"ds-raw-compact/{NAMES[0]}/8x4/tonemapped.png")) as im:
                self.assertEqual(im.mode, "RGB")
                expected = Image.frombytes("RGBA", (8, 4), raw_files["capture/f0001_tonemapped_8x4.raw"]).transpose(
                    Image.Transpose.FLIP_TOP_BOTTOM).convert("RGB")
                self.assertEqual(im.tobytes(), expected.tobytes())
            with Image.open(tf.extractfile(f"ds-raw-compact/{NAMES[0]}/8x4/ui.png")) as im:
                self.assertEqual(im.mode, "RGBA")
                self.assertEqual(im.tobytes(), raw_files["capture/f0001_ui_8x4.raw"])
            mv_exr_path = self.archive / "frames" / NAMES[0] / "8x4" / "motion_vectors.exr"
            with OpenEXR.File(str(mv_exr_path), separate_channels=True) as exr:
                self.assertEqual(sorted(exr.channels()), ["A", "B", "G", "R"])

        # Register another ACTIVE dataset sharing frame 1 raw files -> frame 1 raw must be protected!
        self._register_raw_dataset("ds-shared", frame_subset=[FRAMES[0]], index_jid="c3c3c3c3c3c3")
        code, plan = self.cli("GET", "/results/ds-raw/purge-raw")
        self.assertEqual(code, 200, plan)
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["compact_result_id"], "ds-raw-compact")
        self.assertEqual(plan["verified_frames"], 2)
        self.assertEqual(plan["protected_files"], 8)
        self.assertEqual(plan["deletable_files"], 8)

        # Confirmation mismatch -> 400.
        code, err = self.cli("POST", "/results/ds-raw/purge-raw", {"confirm_result_id": "wrong-id"})
        self.assertEqual(code, 400, err)

        # Non-admin agent token cannot purge when protected_files > 0 -> 403 admin_required.
        self.jobs.agents.create({"name": "agent-x"})
        agent_tok = self.jobs.agents.issue_token("agent-x")["token"]
        code, _, body = self._raw_post(
            "/results/ds-raw/purge-raw",
            body=json.dumps({"confirm_result_id": "ds-raw"}).encode(),
            headers={"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 403, body)
        err_body = json.loads(body)
        self.assertEqual(err_body.get("code"), "admin_required", err_body)
        self.assertIn("保护", err_body.get("error", ""))

        # Seed an export cache on CAPTURE before purge-raw -> purge-raw must clear stale cache automatically!
        cached_f, _ = self.jobs.out_blob(CAPTURE)
        cached_f.close()
        self.assertEqual(self.jobs.export_cache.inspect(CAPTURE)["count"], 2)

        # Admin confirmed purge deletes only unshared frame 2 raw files and writes an audit record.
        code, record = self.cli("POST", "/results/ds-raw/purge-raw", {"confirm_result_id": "ds-raw"})
        self.assertEqual(code, 200, record)
        self.assertEqual(record["actor"], "admin")
        self.assertEqual(record["deleted_files"], 8)
        self.assertEqual(record["protected_files"], 8)
        self.assertEqual(record["compact_result_id"], "ds-raw-compact")
        self.assertEqual(record["export_cache_cleared_files"], 2)
        self.assertGreater(record["export_cache_cleared_bytes"], 0)
        self.assertEqual(self.jobs.export_cache.inspect(CAPTURE)["count"], 0)
        self.assertTrue(Path(self.jobs.path(CAPTURE, "out", "capture", "f0001_tonemapped_8x4.raw")).is_file())
        self.assertFalse(Path(self.jobs.path(CAPTURE, "out", "capture", "f0002_tonemapped_8x4.raw")).exists())
        code, _, _ = self._raw_get("/results/ds-raw-compact/download",
                                   headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 200)
        code, after = self.cli("GET", "/results/ds-raw/purge-raw")
        self.assertEqual(code, 200, after)
        self.assertFalse(after["eligible"])
        self.assertEqual(len(after["history"]), 1)
        self.assertEqual(after["history"][0]["purge_id"], record["purge_id"])
        self.assertEqual(after["history"][0]["actor"], "admin")

    def test_agent_purge_raw_allowed_when_verified_and_unprotected(self):
        self._register_raw_dataset("ds-agent-raw")
        self.jobs.agents.create({"name": "agent-cleaner"})
        agent_tok = self.jobs.agents.issue_token("agent-cleaner")["token"]
        agent_headers = {"Authorization": f"Bearer {agent_tok}", "Content-Type": "application/json"}

        # Before compacting: eligible is False -> agent gets 409 with clear reason.
        code, _, body = self._raw_post(
            "/results/ds-agent-raw/purge-raw",
            body=json.dumps({"confirm_result_id": "ds-agent-raw"}).encode(),
            headers=agent_headers,
        )
        self.assertEqual(code, 409, body)
        err = json.loads(body)
        self.assertEqual(err.get("code"), "raw_purge_unavailable", err)
        self.assertIn("精简版", err.get("error", ""))

        # Compact and verify bit-exact replacement.
        code, started = self.cli("POST", "/results/ds-agent-raw/compact", {"workers": 1})
        self.assertEqual(code, 202, started)
        self.assertEqual(wait_for_job(self.jobs, started["job"]["id"]).get("outcome"), "succeeded")

        code, plan = self.cli("GET", "/results/ds-agent-raw/purge-raw")
        self.assertEqual(code, 200, plan)
        self.assertTrue(plan["eligible"], plan)
        self.assertEqual(plan["protected_files"], 0)
        self.assertEqual(plan["deletable_files"], 16)

        # discard-output remains strictly admin-only even when agent token is valid.
        code, _, body = self._raw_post(
            f"/jobs/{CAPTURE}/discard-output",
            body=json.dumps({"confirm_job_id": CAPTURE}).encode(),
            headers=agent_headers,
        )
        self.assertEqual(code, 403, body)
        self.assertEqual(json.loads(body).get("code"), "admin_required", body)

        # Confirmation mismatch still returns 400 for agent.
        code, _, body = self._raw_post(
            "/results/ds-agent-raw/purge-raw",
            body=json.dumps({"confirm_result_id": "wrong-id"}).encode(),
            headers=agent_headers,
        )
        self.assertEqual(code, 400, body)

        # Eligible and protected_files == 0 -> agent purge succeeds and audits actor = agent-cleaner.
        code, _, body = self._raw_post(
            "/results/ds-agent-raw/purge-raw",
            body=json.dumps({"confirm_result_id": "ds-agent-raw", "note": "wave cleanup"}).encode(),
            headers=agent_headers,
        )
        self.assertEqual(code, 200, body)
        record = json.loads(body)
        self.assertEqual(record["actor"], "agent-cleaner")
        self.assertEqual(record["deleted_files"], 16)
        self.assertEqual(record["protected_files"], 0)
        self.assertEqual(record["compact_result_id"], "ds-agent-raw-compact")
        self.assertEqual(record["note"], "wave cleanup")
        self.assertFalse(Path(self.jobs.path(CAPTURE, "out", "capture", "f0001_tonemapped_8x4.raw")).exists())
        self.assertFalse(Path(self.jobs.path(CAPTURE, "out", "capture", "f0002_tonemapped_8x4.raw")).exists())

        # Compact archive remains downloadable and audit history records the agent actor.
        code, _, _ = self._raw_get("/results/ds-agent-raw-compact/download",
                                   headers={"Authorization": f"Bearer {core.ADMIN}"})
        self.assertEqual(code, 200)
        code, after = self.cli("GET", "/results/ds-agent-raw/purge-raw")
        self.assertEqual(code, 200, after)
        self.assertFalse(after["eligible"])
        self.assertEqual(len(after["history"]), 1)
        self.assertEqual(after["history"][0]["purge_id"], record["purge_id"])
        self.assertEqual(after["history"][0]["actor"], "agent-cleaner")

        # Subsequent purge attempt by agent now fails with 409 because nothing remains to purge.
        code, _, body = self._raw_post(
            "/results/ds-agent-raw/purge-raw",
            body=json.dumps({"confirm_result_id": "ds-agent-raw"}).encode(),
            headers=agent_headers,
        )
        self.assertEqual(code, 409, body)
        self.assertEqual(json.loads(body).get("code"), "raw_purge_unavailable", body)

    def test_checkpoint_resume_skips_verified_and_rejects_mismatched_sha(self):
        self._register_raw_dataset("ds-resume")
        self._register_raw_dataset("ds-one", frame_subset=[FRAMES[0]], index_jid="d4d4d4d4d4d4")
        code, s1 = self.cli("POST", "/results/ds-one/compact", {"workers": 1})
        self.assertEqual(code, 202, s1)
        self.assertEqual(wait_for_job(self.jobs, s1["job"]["id"]).get("outcome"), "succeeded")

        # Compact ds-resume (2 frames): frame 1 skipped, frame 2 converted.
        code, s2 = self.cli("POST", "/results/ds-resume/compact", {"workers": 1})
        self.assertEqual(code, 202, s2)
        self.assertEqual(wait_for_job(self.jobs, s2["job"]["id"]).get("outcome"), "succeeded")
        code, st2 = self.cli("GET", "/results/ds-resume-compact/compact")
        self.assertEqual(code, 200, st2)
        self.assertEqual(st2["compact_report"]["skipped_frames"], 1)
        self.assertEqual(st2["compact_report"]["converted_frames"], 1)
        self.assertEqual(st2["compact_report"]["verified_files"], 16)

        # Tamper with archived frame 1's recorded raw sha256 -> export_compact rejects and job fails loudly.
        fj = self.archive / "frames" / NAMES[0] / "frame.json"
        meta = json.loads(fj.read_text(encoding="utf-8"))
        meta["tiers"]["8x4"]["tonemapped"]["raw"]["sha256"] = "0" * 64
        fj.write_text(json.dumps(meta), encoding="utf-8")
        self._register_raw_dataset("ds-tamper", frame_subset=[FRAMES[0]], index_jid="e5e5e5e5e5e5")
        code, s3 = self.cli("POST", "/results/ds-tamper/compact", {"workers": 1})
        self.assertEqual(code, 202, s3)
        done3 = wait_for_job(self.jobs, s3["job"]["id"])
        self.assertEqual(done3.get("outcome"), "failed", done3)
        code, _ = self.cli("GET", "/results/ds-tamper-compact")
        self.assertEqual(code, 404)

    def test_datasets_page_compact_and_purge_ui(self):
        self._register_raw_dataset("ds-ui")
        with self._browser_page() as page:
            page.context.add_cookies([{
                "name": self.steer_cookie.split("=", 1)[0],
                "value": self.steer_cookie.split("=", 1)[1],
                "url": "http://%s:%d" % self.address,
            }])
            page.goto(f"http://{self.address[0]}:{self.address[1]}/dash/datasets")
            row = page.locator('tr.ds-version[data-result="ds-ui"]')
            row.wait_for(state="visible", timeout=10000)
            row.click()
            compact_btn = page.locator('tr.ds-version[data-result="ds-ui"] + tr.ds-detail button', has_text="生成精简版")
            compact_btn.wait_for(state="visible", timeout=10000)
            compact_btn.click()

            comp_row = page.locator('tr.ds-version[data-result="ds-ui-compact"]')
            comp_row.wait_for(state="visible", timeout=30000)
            comp_row.click()
            comp_detail = page.locator('tr.ds-version[data-result="ds-ui-compact"] + tr.ds-detail')
            comp_detail.get_by_text("无损精简版 · 逐位校验通过").wait_for(state="visible", timeout=10000)

            raw_row = page.locator('tr.ds-version[data-result="ds-ui"]')
            raw_detail = page.locator('tr.ds-version[data-result="ds-ui"] + tr.ds-detail')
            if raw_detail.is_hidden():
                raw_row.click()
            del_btn = raw_detail.locator("button", has_text="删除原始帧")
            del_btn.wait_for(state="visible", timeout=10000)
            del_btn.click()
            confirm_btn = raw_detail.locator(".ds-purge-confirm button", has_text="确认删除原始帧")
            confirm_btn.wait_for(state="visible", timeout=5000)
            confirm_btn.click()
            raw_detail.get_by_text("原始帧删除记录：").wait_for(state="visible", timeout=10000)
            self.assertFalse(Path(self.jobs.path(CAPTURE, "out", "capture", "f0001_tonemapped_8x4.raw")).exists())

    def test_concurrent_purge_raw_invalidates_inflight_export_cache(self):
        """An in-flight export paused before publish while purge-raw deletes raw frames must deliver
        its open FD cleanly over HTTP 200 without leaving stale pre-purge `.outcache-*` files behind."""
        import io
        import tarfile
        from unittest import mock
        import node_service

        self._register_raw_dataset("ds-race-purge")
        code, started = self.cli("POST", "/results/ds-race-purge/compact", {"workers": 1})
        self.assertEqual(code, 202, started)
        self.assertEqual(wait_for_job(self.jobs, started["job"]["id"]).get("outcome"), "succeeded")

        entered = threading.Event()
        release = threading.Event()
        real_archive = node_service.archive_directory

        def pause_after_archive(directory, output, limits=None, space_fd=None):
            sig = real_archive(directory, output, limits=limits, space_fd=space_fd)
            entered.set()
            release.wait(10)
            return sig

        dl_res = {}

        def _dl():
            conn = http.client.HTTPConnection(*self.address, timeout=15)
            try:
                conn.request("GET", f"/jobs/{CAPTURE}/out", headers={"Authorization": f"Bearer {core.ADMIN}"})
                resp = conn.getresponse()
                dl_res["out"] = (resp.status, resp.read())
            finally:
                conn.close()

        with mock.patch.object(node_service, "archive_directory", side_effect=pause_after_archive):
            t = threading.Thread(target=_dl)
            t.start()
            self.assertTrue(entered.wait(5))
            code, rec = self.cli("POST", "/results/ds-race-purge/purge-raw", {"confirm_result_id": "ds-race-purge"})
            self.assertEqual(code, 200, rec)
            release.set()
            t.join(10)

        self.assertEqual(dl_res["out"][0], 200)
        with tarfile.open(fileobj=io.BytesIO(dl_res["out"][1]), mode="r:gz") as tf:
            self.assertTrue(len(tf.getnames()) > 0)
        self.assertEqual(self.jobs.export_cache.inspect(CAPTURE)["count"], 0)
        self.assertEqual(list(Path(self.jobs.path(CAPTURE)).glob(".outcache-*")), [])


if __name__ == "__main__":
    unittest.main()
