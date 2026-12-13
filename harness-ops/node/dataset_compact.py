"""Lossless dataset compaction (raw -> PNG / OpenEXR with bit-exact readback verification),
automatic compact result registration, and confirmed, audited raw frame deletion.

As a center job (`bin="dataset_compact"`), this module runs in a detached Python worker
without `-I` so center-installed numpy, Pillow and OpenEXR are available. Each frame is
written atomically into `<dataset-archive>/frames/<frame>/` via `.<frame>.partial` and
verified bit-for-bit before renaming; re-running skips frames already converted from the
same raw digests (checkpoint resume).
"""
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

from PIL import Image

from artifact_io import SafeRoot, relative_path
import dataset_download
from node_results import NodeResults, ResultError, identifier, manifest as validate_result_manifest

try:
    import numpy as np
except ImportError:
    np = None

try:
    import OpenEXR
except ImportError:
    OpenEXR = None


RGBA8_CHANNELS = ("tonemapped", "albedo", "ui")
EXR_CHANNEL_NAMES = ("lit_hdr", "depth", "motion_vectors")
FORMATS = {
    "tonemapped": "R8G8B8A8_",
    "albedo": "R8G8B8A8_",
    "ui": "R8G8B8A8_",
    "lit_hdr": "B10G11R11_UFLOAT",
    "depth": "D24_UNORM_S8_UINT",
    "motion_vectors": "A2R10G10B10_UNORM",
}
WHAT = {
    "tonemapped": "成品画面 (tonemap 之后)",
    "albedo": "物体本色, sRGB 编码的值",
    "ui": "带界面的画面",
}
PNG_LEVEL = 6
JOB_REF = re.compile(r"job:([0-9a-f]{12}):(.+)\Z")
ARCHIVE_REF = re.compile(r"archive:(.+)\Z")
ACTIVE_STATES = ("preparing", "queued", "claimed", "blocked")

README = """\
# 多分辨率帧（无损精简版）

由平台数据集精简作业（`dataset_compact`）从原始 raw 无损转成 PNG / OpenEXR。每个文件写出后都读回并与 raw
解码结果逐位比较，完全一致。

    <帧>/frame.json                 这一帧的元数据；tiers 下每个文件记录格式、尺寸、数值含义、行序与原 raw 的 sha256
    <帧>/<宽>x<高>/<通道>.png|.exr   每档一个目录

所有图像均为从上往下的行序（第 0 行在画面最上方，x 向右，y 向下）。
"""


class CompactError(Exception):
    pass


# ── Lossless decoding, encoding and bit-exact readback verification ──

def _decode_lit(raw, w, h):
    u = np.frombuffer(raw, dtype="<u4").reshape(h, w)

    def f11(x):
        x = x.astype(np.uint32)
        exp = (x >> 6) & 0x1F
        man = x & 0x3F
        out = np.zeros(x.shape, np.float64)
        norm = exp > 0
        out[norm] = (1.0 + man[norm] / 64.0) * np.exp2(exp[norm].astype(np.float64) - 15.0)
        sub = (exp == 0) & (man > 0)
        out[sub] = (man[sub] / 64.0) * np.exp2(-14.0)
        return out

    def f10(x):
        x = x.astype(np.uint32)
        exp = (x >> 5) & 0x1F
        man = x & 0x1F
        out = np.zeros(x.shape, np.float64)
        norm = exp > 0
        out[norm] = (1.0 + man[norm] / 32.0) * np.exp2(exp[norm].astype(np.float64) - 15.0)
        sub = (exp == 0) & (man > 0)
        out[sub] = (man[sub] / 32.0) * np.exp2(-14.0)
        return out

    return np.stack([f11(u & 0x7FF), f11((u >> 11) & 0x7FF), f10((u >> 22) & 0x3FF)], -1)[::-1].astype(np.float32)


def _decode_depth(raw, w, h):
    words = np.frombuffer(raw, dtype="<u4").reshape(h, w)
    stencil = words >> 24
    if stencil.any():
        raise CompactError(f"depth stencil 不全为 0（{int(np.count_nonzero(stencil))} 个像素），不能无损转换")
    return ((words & 0x00FFFFFF).astype(np.float64) / float(0x00FFFFFF))[::-1].astype(np.float32)


def _decode_mv(raw, w, h):
    words = np.frombuffer(raw, dtype="<u4").reshape(h, w)[::-1]
    if (words >> 30).any():
        raise CompactError("motion_vectors 的 2 位 A 分量不全为 0，不能无损转换")
    uv = np.empty((h, w, 2), dtype=np.float64)
    for k, shift in enumerate((20, 10)):
        c = ((words >> shift) & 1023).astype(np.float64) - 509.0
        uv[..., k] = np.sign(c) * (c / 511.5) ** 2
    rx = (uv[..., 0] * w).astype(np.float32)
    ry = (-uv[..., 1] * h).astype(np.float32)
    rb = ((words & 1023).astype(np.float32) / np.float32(1023))
    return rx, ry, rb


def _check_raw_header(channel, item, data):
    size = item.get("size")
    if not isinstance(size, list) or len(size) != 2 or not all(isinstance(v, int) and v > 0 for v in size):
        raise CompactError(f"{channel}: 无效的尺寸 {size!r}")
    w, h = size
    fmt = item.get("format", "")
    prefix = FORMATS.get(channel)
    if prefix is None or not fmt.startswith(prefix):
        raise CompactError(f"不支持的通道或格式: {channel} {fmt!r}")
    if len(data) != w * h * 4:
        raise CompactError(f"{channel}: {len(data)} 字节，{w}x{h} 应为 {w * h * 4}")
    if "bytes" in item and len(data) != item["bytes"]:
        raise CompactError(f"{channel}: {len(data)} 字节，清单声明 {item['bytes']}")
    if item.get("sha256") and hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise CompactError(f"{channel}: sha256 与清单不一致")
    return w, h


def _write_png_verified(channel, item, data, dst):
    w, h = _check_raw_header(channel, item, data)
    img = Image.frombytes("RGBA", (w, h), data)
    if item.get("row_order") != "top_first":
        img = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    a_min, _ = img.getchannel("A").getextrema()
    if a_min == 255:
        out_img = img.convert("RGB")
        fmt, meaning = "PNG 8 位 RGB", f"{WHAT[channel]}; 值是 raw 的 R G B 字节原样。raw 的 alpha 全是 255, 没存"
    else:
        out_img = img
        fmt, meaning = "PNG 8 位 RGBA", f"{WHAT[channel]}; 值是 raw 的 R G B A 字节原样"
    expected_bytes = out_img.tobytes()
    expected_mode = out_img.mode
    dst.parent.mkdir(parents=True, exist_ok=True)
    out_img.save(dst, format="PNG", compress_level=PNG_LEVEL)
    with Image.open(dst) as back:
        if back.mode != expected_mode or back.size != (w, h) or back.tobytes() != expected_bytes:
            raise CompactError(f"{dst.name}: PNG 回读校验与原 raw 解码不一致")
    return fmt, meaning


def _write_exr_verified(channel, item, data, dst):
    if np is None:
        raise CompactError(f"通道 {channel} 需要 numpy 才能转 EXR")
    if OpenEXR is None:
        raise CompactError(f"通道 {channel} 需要 OpenEXR 才能写 EXR")
    w, h = _check_raw_header(channel, item, data)
    if channel == "lit_hdr":
        lit = _decode_lit(data, w, h)
        with np.errstate(over="ignore"):
            exact = np.array_equal(lit.astype(np.float16).astype(np.float32).view(np.uint32), lit.view(np.uint32))
        dtype = np.float16 if exact else np.float32
        kind = "half" if exact else "float32 (有 half 表示不了的值)"
        expected = {c: np.ascontiguousarray(lit[..., k], dtype=np.float32) for k, c in enumerate("RGB")}
        fmt = f"OpenEXR ZIP, R G B {kind}"
        meaning = "光照, 线性 RGB, 没有 tonemap; B10G11R11_UFLOAT 的原值"
    elif channel == "depth":
        dep = _decode_depth(data, w, h)
        dtype = np.float32
        expected = {"Y": np.ascontiguousarray(dep, dtype=np.float32)}
        fmt = "OpenEXR ZIP, Y float32"
        meaning = "深度, D24 的低 24 位除以 2^24−1, 0–1, reverse-Z: 越近越大, 0 是远平面 (天空)。raw 的 stencil 全是 0, 没存"
    elif channel == "motion_vectors":
        rx, ry, rb = _decode_mv(data, w, h)
        dtype = np.float32
        expected = {
            "R": np.ascontiguousarray(rx, dtype=np.float32),
            "G": np.ascontiguousarray(ry, dtype=np.float32),
            "B": np.ascontiguousarray(rb, dtype=np.float32),
        }
        fmt = "OpenEXR ZIP, R G B float32"
        meaning = (
            "运动矢量。R、G: 本档像素的位移, 屏幕坐标 (x 向右, y 向下), 像素 (x, y) 在上一帧的位置是 (x − R, y − G)。"
            "B: raw 的 10 位 B 分量 / 1023 (实拍只有 0 和 1, 1 落在角色、怪物这类会动的物体上)"
        )
    else:
        raise CompactError(f"不支持的 EXR 通道: {channel}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    stored = {name: np.ascontiguousarray(arr, dtype=dtype) for name, arr in expected.items()}
    with OpenEXR.File({"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage}, stored) as f:
        f.write(str(dst))
    with OpenEXR.File(str(dst), separate_channels=True) as f:
        back = {name: c.pixels for name, c in f.channels().items()}
    if sorted(back) != sorted(expected):
        raise CompactError(f"{dst.name}: EXR 回读通道集合不一致")
    for name, exp in expected.items():
        got = back[name]
        if got.dtype != dtype or got.shape != exp.shape or np.ascontiguousarray(got, dtype=np.float32).tobytes() != exp.tobytes():
            raise CompactError(f"{dst.name}: EXR 通道 {name} 回读校验与原 raw 解码不一致")
    return fmt, meaning


def export_channel_file(channel, item, data, folder, tier):
    if channel in RGBA8_CHANNELS:
        rel = PurePosixPath(tier) / f"{channel}.png"
        fmt, meaning = _write_png_verified(channel, item, data, folder / rel)
    elif channel in EXR_CHANNEL_NAMES:
        rel = PurePosixPath(tier) / f"{channel}.exr"
        fmt, meaning = _write_exr_verified(channel, item, data, folder / rel)
    else:
        raise CompactError(f"不认识的通道 {channel}")
    body = (folder / rel).read_bytes()
    raw_meta = {k: item[k] for k in ("format", "bytes", "sha256", "row_order", "path") if k in item}
    return {
        "file": rel.as_posix(),
        "size": list(item["size"]),
        "format": fmt,
        "meaning": meaning,
        "row_order": "top_first",
        "bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "raw": raw_meta,
    }


def frame_name(entry, number):
    job, frame = entry.get("job"), entry.get("frame")
    if isinstance(job, str) and frame is not None:
        return f"{job[:8]}-{dataset_download.safe(frame)}"
    return f"frame-{number:04d}"


def _resolve_raw_path(job_id, rel, jobs_dir, history_dirs):
    clean = relative_path(rel)
    for root in (jobs_dir, *history_dirs):
        candidate = Path(root) / job_id / "out" / clean
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    raise CompactError(f"找不到原始文件 job:{job_id}:{clean}")


def _verify_existing_frame(frames_root, name, entry):
    """If <frames_root>/<name>/frame.json already exists, verify its raw digests and output files match.
    Returns parsed frame.json when reusable, None when not yet converted, or raises CompactError on mismatch."""
    folder = Path(frames_root) / name
    meta_path = folder / "frame.json"
    if not meta_path.is_file():
        return None
    try:
        existing = json.loads(meta_path.read_text(encoding="utf-8"))
        done_tiers = existing["tiers"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CompactError(f"{name}: 已有精简帧 frame.json 损坏（{exc}）") from None
    wanted = {}
    for tier, channels in entry["tiers"].items():
        for channel, item in channels.items():
            raw_info = item.get("raw", item)
            wanted[(tier, channel)] = (raw_info.get("sha256"), raw_info.get("bytes"))
    listed = {(t, c) for t, chs in done_tiers.items() for c in chs}
    if listed != set(wanted):
        raise CompactError(f"{name}: 已有精简帧的档位/通道与当前清单不一致")
    for (tier, channel), (want_sha, want_bytes) in wanted.items():
        rec = done_tiers[tier][channel]
        raw_rec = rec.get("raw") or {}
        if want_sha and raw_rec.get("sha256") != want_sha:
            raise CompactError(f"{name}: 已有精简帧 {tier}/{channel} 的原 raw sha256 与当前清单不同，拒绝复用")
        if want_bytes is not None and raw_rec.get("bytes") != want_bytes:
            raise CompactError(f"{name}: 已有精简帧 {tier}/{channel} 的原 raw 字节数与当前清单不同，拒绝复用")
        out_rel = relative_path(rec["file"])
        out_file = folder / out_rel
        if not out_file.is_file() or out_file.stat().st_size != rec.get("bytes"):
            raise CompactError(f"{name}: 已有精简帧缺少或损坏了输出文件 {out_rel}")
    return existing


def _convert_one_frame(task):
    """Subprocess worker: convert one frame atomically into <frames_root>/<name>/."""
    name, entry, raw_paths, frames_root, source_rid = task
    final = Path(frames_root) / name
    partial = final.with_name(f".{name}.partial.{os.getpid()}")
    start = time.monotonic()
    try:
        if partial.exists():
            shutil.rmtree(partial)
        partial.mkdir(parents=True)
        out_entry = {k: v for k, v in entry.items() if k != "tiers"}
        out_entry["dataset"] = source_rid
        out_entry["name"] = name
        out_entry["export"] = {
            "by": "HGamey dataset_compact",
            "row_order": "top_first",
            "lossless": "每个文件读回后与 raw 解码结果逐位相同",
        }
        out_entry["tiers"] = {}
        stats = {}
        for tier, channels in entry["tiers"].items():
            for channel, item in channels.items():
                data = Path(raw_paths[(tier, channel)]).read_bytes()
                rec = export_channel_file(channel, item, data, partial, tier)
                out_entry["tiers"].setdefault(tier, {})[channel] = rec
                ch_stat = stats.setdefault(channel, [0, 0, 0])
                ch_stat[0] += len(data)
                ch_stat[1] += rec["bytes"]
                ch_stat[2] += 1
                del data
        (partial / "frame.json").write_text(
            json.dumps(out_entry, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
        try:
            partial.rename(final)
        except OSError:
            # Another process may have completed the exact same frame; verify before accepting.
            shutil.rmtree(partial, ignore_errors=True)
            if _verify_existing_frame(frames_root, name, entry) is None:
                raise
    except Exception as exc:
        shutil.rmtree(partial, ignore_errors=True)
        raise CompactError(f"{name}: {exc}") from None
    return name, stats, time.monotonic() - start


def _compact_tiers_from_frame_json(folder, archive_root):
    meta = json.loads((folder / "frame.json").read_text(encoding="utf-8"))
    at = folder.resolve().relative_to(Path(archive_root).resolve())
    tiers = {}
    for tier, members in meta["tiers"].items():
        for channel, item in members.items():
            out_rel = relative_path(item["file"])
            out_file = folder / out_rel
            size = out_file.stat().st_size
            if size != item["bytes"]:
                raise CompactError(f"{out_file}: {size} 字节，frame.json 记录 {item['bytes']}")
            tiers.setdefault(tier, {})[channel] = {
                "path": f"archive:{(at / out_rel).as_posix()}",
                **{k: item[k] for k in ("bytes", "sha256", "format", "size", "row_order", "meaning", "raw") if k in item},
            }
    return tiers


def default_compact_result_id(rid):
    if len(rid) + len("-compact") <= 64:
        return f"{rid}-compact"
    return f"{rid[:56]}-compact"


def _human_bytes(n):
    if n is None:
        return "0 B"
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}" if val < 100 else f"{val:.0f} {unit}"
        val /= 1024.0
    return f"{n} B"


# ── Worker minimal local adapter for NodeResults registration ──

class _WorkerArtifacts:
    def __init__(self, jobs_dir, history_dirs):
        self.root = SafeRoot(jobs_dir)
        self.history = [SafeRoot(h) for h in history_dirs if os.path.isdir(h)]

    def close(self):
        self.root.close()
        for h in self.history:
            h.close()

    def require_job(self, jid):
        if not re.fullmatch(r"[0-9a-f]{12}", jid or ""):
            raise ValueError(f"invalid job id {jid!r}")
        for store in (self.root, *self.history):
            try:
                os.close(store.open_fd(jid, directory=True))
                return
            except FileNotFoundError:
                continue
        raise FileNotFoundError(jid)

    def open_output(self, jid, path):
        rel = relative_path(path)
        for store in (self.root, *self.history):
            try:
                return store.open_file(f"{jid}/out/{rel}")
            except FileNotFoundError:
                continue
        raise FileNotFoundError(f"{jid}/out/{rel}")


class _WorkerCenter:
    def __init__(self, artifacts):
        self.artifacts = artifacts

    @staticmethod
    def remote(_jid):
        return None


class _WorkerJobs:
    def __init__(self, data_root, jobs_dir, history_dirs, archive_root):
        self.data_root = data_root
        self.dir = jobs_dir
        self._out_guard = threading.Lock()
        self._sha_cache = {}
        self.dataset_archive = SafeRoot(archive_root)
        self.center = _WorkerCenter(_WorkerArtifacts(jobs_dir, history_dirs))

    def close(self):
        self.dataset_archive.close()
        self.center.artifacts.close()

    def status(self, jid):
        for store in (self.center.artifacts.root, *self.center.artifacts.history):
            try:
                return store.read_json(f"{jid}/meta.json")
            except FileNotFoundError:
                continue
        raise KeyError(jid)


def _build_compact_result_manifest(source_manifest, compact_manifest_doc, report, compact_job_id, target_rid, supersede):
    """Build the phonefarm/result@1 document for the newly created compact dataset version."""
    ratio = report["ratio"]
    claim = (
        f"无损精简版（作业 {compact_job_id}，源自 {source_manifest['result_id']}）："
        f"共 {report['total_frames']} 帧（新转 {report['converted_frames']}、跳过已校验 {report['skipped_frames']}），"
        f"{report['verified_files']} 个文件全部逐位回读校验一致；"
        f"精简后 {_human_bytes(report['compact_bytes'])}（原 raw {_human_bytes(report['raw_bytes'])}，{ratio:.2f}×）。"
    )
    sources = []
    for src in source_manifest.get("sources") or []:
        if src.get("kind") == "imported_json":
            continue
        if src.get("name") in ("dataset-manifest", "compact-report"):
            continue
        sources.append(dict(src))
    sources.append({"name": "dataset-manifest", "kind": "job_output", "job_id": compact_job_id, "path": "dataset-manifest.json"})
    if len(sources) < 64:
        sources.append({"name": "compact-report", "kind": "job_output", "job_id": compact_job_id, "path": "compact-report.json"})
    source_names = {s["name"] for s in sources}

    metrics = []
    for m in source_manifest.get("metrics") or []:
        ref = m.get("source")
        if ref is not None and (ref.get("name") not in source_names or ref.get("name") == "dataset-manifest"):
            continue
        metrics.append(dict(m))
    if "compact-report" in source_names:
        compact_metrics = [
            {"name": "compact_verified_files", "value": report["verified_files"], "unit": "files",
             "scope": "unknown", "method": "measured", "source": {"name": "compact-report", "pointer": "/verified_files"}},
            {"name": "compact_size_bytes", "value": report["compact_bytes"], "unit": "bytes",
             "scope": "unknown", "method": "measured", "source": {"name": "compact-report", "pointer": "/compact_bytes"}},
            {"name": "compact_raw_size_bytes", "value": report["raw_bytes"], "unit": "bytes",
             "scope": "unknown", "method": "measured", "source": {"name": "compact-report", "pointer": "/raw_bytes"}},
            {"name": "compact_ratio", "value": report["ratio"], "unit": "ratio",
             "scope": "unknown", "method": "derived", "source": {"name": "compact-report", "pointer": "/ratio"}},
        ]
        for cm in compact_metrics:
            if len(metrics) < 256:
                metrics.append(cm)

    dataset = dict(source_manifest["dataset"])
    dataset["size_bytes"] = compact_manifest_doc["size_bytes"]
    dataset["frames"] = len(compact_manifest_doc["frames"])
    if isinstance(compact_manifest_doc.get("scenes"), list):
        dataset["scenes"] = len(compact_manifest_doc["scenes"])
    dataset["location"] = (
        f"精简存档 frames/（见 dataset-manifest.json 的 archive: 路径和 sha256，由作业 {compact_job_id} 无损转换并逐位校验）"
    )

    claims = [claim, *(source_manifest.get("claims") or [])][:64]
    doc = {
        "schema": "phonefarm/result@1",
        "result_id": target_rid,
        "title": source_manifest["title"],
        "job_id": compact_job_id,
        "labels": dict(source_manifest.get("labels") or {}),
        "origin": dict(source_manifest.get("origin") or {}),
        "outcome": source_manifest.get("outcome", "unknown"),
        "source_outcome": source_manifest.get("source_outcome"),
        "sources": sources,
        "metrics": metrics,
        "claims": claims,
        "limitations": list(source_manifest.get("limitations") or []),
        "dataset": dataset,
    }
    if supersede:
        doc["supersedes"] = source_manifest["result_id"]
    validate_result_manifest(doc)
    return doc


def run_compact_job(source_rid, target_rid, workers, supersede, out_dir,
                    data_root, jobs_dir, archive_root, node_id, job_id, history_dirs=()):
    """Execute the full compact job: convert + bit-exact verify + write manifest & report + register result."""
    try:
        os.nice(10)
    except OSError:
        pass
    start_all = time.monotonic()
    worker_jobs = _WorkerJobs(data_root, jobs_dir, history_dirs, archive_root)
    try:
        results = NodeResults(worker_jobs, node_id)
        source_manifest = results.manifest(source_rid)
        if not source_manifest.get("dataset"):
            raise CompactError(f"{source_rid}: 不是数据集结果")
        ds = dataset_download.Dataset(results, source_rid)
        manifest_doc = json.loads(ds.manifest.decode("utf-8"))
        frames_root = Path(archive_root) / "frames"
        frames_root.mkdir(parents=True, exist_ok=True)
        readme_path = frames_root / "README.md"
        if not readme_path.exists():
            readme_path.write_text(README, encoding="utf-8")

        todo = []
        skipped_frames = 0
        already_archived = 0
        frame_names = []
        channel_totals = {}

        for number, entry in enumerate(manifest_doc["frames"], 1):
            name = frame_name(entry, number)
            frame_names.append(name)
            has_job_file = any(
                JOB_REF.match(item.get("path", ""))
                for channels in entry["tiers"].values()
                for item in channels.values()
            )
            if not has_job_file:
                # Frame already points to archive: files; verify existence and size.
                for tier, channels in entry["tiers"].items():
                    for channel, item in channels.items():
                        m = ARCHIVE_REF.match(item["path"])
                        if not m:
                            raise CompactError(f"{name}/{tier}/{channel}: 无法识别的路径 {item['path']!r}")
                        rel = relative_path(m.group(1))
                        archived = Path(archive_root) / rel
                        if not archived.is_file() or archived.stat().st_size != item["bytes"]:
                            raise CompactError(f"{name}/{tier}/{channel}: 存档文件缺失或大小不符")
                        raw_bytes = (item.get("raw") or {}).get("bytes", item["bytes"])
                        ch_stat = channel_totals.setdefault(channel, [0, 0, 0])
                        ch_stat[0] += raw_bytes
                        ch_stat[1] += item["bytes"]
                        ch_stat[2] += 1
                already_archived += 1
                skipped_frames += 1
                continue

            existing = _verify_existing_frame(frames_root, name, entry)
            if existing is not None:
                for tier, channels in existing["tiers"].items():
                    for channel, rec in channels.items():
                        raw_bytes = (rec.get("raw") or {}).get("bytes", rec["bytes"])
                        ch_stat = channel_totals.setdefault(channel, [0, 0, 0])
                        ch_stat[0] += raw_bytes
                        ch_stat[1] += rec["bytes"]
                        ch_stat[2] += 1
                skipped_frames += 1
                continue

            raw_paths = {}
            for tier, channels in entry["tiers"].items():
                for channel, item in channels.items():
                    m = JOB_REF.match(item["path"])
                    if not m:
                        raise CompactError(f"{name}/{tier}/{channel}: 混合帧暂不支持非 job: 路径 {item['path']!r}")
                    raw_paths[(tier, channel)] = str(_resolve_raw_path(m.group(1), m.group(2), jobs_dir, history_dirs))
            todo.append((name, entry, raw_paths, str(frames_root), source_rid))

        total_frames = len(manifest_doc["frames"])
        print(
            f"精简任务 {job_id}: {source_rid} -> {target_rid} | 共 {total_frames} 帧，"
            f"跳过已校验 {skipped_frames} 帧，待转 {len(todo)} 帧，并发 {workers}",
            flush=True,
        )

        converted_frames = 0
        if todo:
            if workers <= 1 or len(todo) == 1:
                gen = (_convert_one_frame(task) for task in todo)
                for idx, (name, stats, secs) in enumerate(gen, 1):
                    converted_frames += 1
                    r_b = sum(v[0] for v in stats.values())
                    c_b = sum(v[1] for v in stats.values())
                    for ch, (rb, cb, cnt) in stats.items():
                        t = channel_totals.setdefault(ch, [0, 0, 0])
                        t[0] += rb
                        t[1] += cb
                        t[2] += cnt
                    print(
                        f"[{idx}/{len(todo)}] {name}: {_human_bytes(r_b)} -> {_human_bytes(c_b)} "
                        f"({r_b / max(c_b, 1):.2f}x), {secs:.1f}s [逐位校验通过]",
                        flush=True,
                    )
            else:
                with ProcessPoolExecutor(max_workers=workers) as pool:
                    futures = {pool.submit(_convert_one_frame, task): task[0] for task in todo}
                    try:
                        for idx, future in enumerate(as_completed(futures), 1):
                            name, stats, secs = future.result()
                            converted_frames += 1
                            r_b = sum(v[0] for v in stats.values())
                            c_b = sum(v[1] for v in stats.values())
                            for ch, (rb, cb, cnt) in stats.items():
                                t = channel_totals.setdefault(ch, [0, 0, 0])
                                t[0] += rb
                                t[1] += cb
                                t[2] += cnt
                            print(
                                f"[{idx}/{len(todo)}] {name}: {_human_bytes(r_b)} -> {_human_bytes(c_b)} "
                                f"({r_b / max(c_b, 1):.2f}x), {secs:.1f}s [逐位校验通过]",
                                flush=True,
                            )
                    finally:
                        pool.shutdown(cancel_futures=True)

        # Assemble compact dataset-manifest.json verifying every frame directory and output file size.
        new_frames = []
        raw_total = 0
        compact_total = 0
        verified_files = 0
        formats_seen = {}
        for number, (entry, name) in enumerate(zip(manifest_doc["frames"], frame_names), 1):
            has_job_file = any(
                JOB_REF.match(item.get("path", ""))
                for channels in entry["tiers"].values()
                for item in channels.values()
            )
            if has_job_file:
                tiers = _compact_tiers_from_frame_json(frames_root / name, archive_root)
                old_sha = {(t, c): item.get("raw", item).get("sha256") for t, chs in entry["tiers"].items() for c, item in chs.items()}
                new_sha = {(t, c): (item.get("raw") or {}).get("sha256") for t, chs in tiers.items() for c, item in chs.items()}
                if any(want and new_sha.get(k) != want for k, want in old_sha.items()):
                    raise CompactError(f"{name}: 最终清单校验 raw sha256 不匹配")
                new_frames.append({**entry, "tiers": tiers})
            else:
                tiers = entry["tiers"]
                new_frames.append(entry)
            for members in tiers.values():
                for ch, item in members.items():
                    compact_total += item["bytes"]
                    raw_total += (item.get("raw") or {}).get("bytes", item["bytes"])
                    verified_files += 1
                    if item.get("format"):
                        formats_seen[ch] = item["format"]

        duration_s = round(time.monotonic() - start_all, 3)
        ratio = round(raw_total / compact_total, 4) if compact_total else 1.0
        new_manifest = dict(manifest_doc)
        new_manifest["frames"] = new_frames
        new_manifest["size_bytes"] = compact_total
        if formats_seen:
            new_manifest["channels"] = {**new_manifest.get("channels", {}), **formats_seen}
        new_manifest["compact"] = {
            "by": "HGamey dataset_compact",
            "job_id": job_id,
            "source_result_id": source_rid,
            "formats": "PNG / OpenEXR",
            "lossless": "每个文件由 raw 无损转换，读回后与 raw 解码结果逐位相同",
            "row_order": "top_first",
            "bit_exact": True,
            "total_frames": total_frames,
            "converted_frames": converted_frames,
            "skipped_frames": skipped_frames,
            "verified_files": verified_files,
            "raw_size_bytes": raw_total,
            "compact_size_bytes": compact_total,
            "ratio": ratio,
            "files": "frames 里每个文件记转换后的格式、数值含义、字节数和 sha256，原 raw 的格式、字节数、sha256、位置记在 raw 里",
        }

        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        (out_path / "dataset-manifest.json").write_text(
            json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        report = {
            "schema": "hgamey/dataset-compact-report@1",
            "job_id": job_id,
            "source_result_id": source_rid,
            "target_result_id": target_rid,
            "bit_exact": True,
            "total_frames": total_frames,
            "converted_frames": converted_frames,
            "skipped_frames": skipped_frames,
            "already_archived_frames": already_archived,
            "verified_files": verified_files,
            "raw_bytes": raw_total,
            "compact_bytes": compact_total,
            "ratio": ratio,
            "channels": {
                ch: {
                    "raw_bytes": vals[0],
                    "compact_bytes": vals[1],
                    "files": vals[2],
                    "ratio": round(vals[0] / vals[1], 4) if vals[1] else 1.0,
                    "format": formats_seen.get(ch),
                }
                for ch, vals in sorted(channel_totals.items())
            },
            "duration_s": duration_s,
            "completed_at": time.time(),
        }
        (out_path / "compact-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        result_doc = _build_compact_result_manifest(
            source_manifest, new_manifest, report, job_id, target_rid, supersede
        )
        (out_path / "result.json").write_text(
            json.dumps(result_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        results.register(result_doc)
        print(
            f"完成并已登记精简版 {target_rid}：{_human_bytes(raw_total)} -> {_human_bytes(compact_total)} "
            f"({ratio:.2f}x)，逐位校验 {verified_files} 个文件，耗时 {duration_s:.1f}s",
            flush=True,
        )
        return report
    finally:
        worker_jobs.close()


# ── Center-side coordination, raw purge planner & audit log ──

class DatasetCompact:
    """Center service for launching dataset compaction jobs and performing confirmed, audited raw deletion."""

    def __init__(self, jobs, results):
        self.jobs = jobs
        self.results = results
        self._purge_lock = threading.Lock()
        root = SafeRoot(jobs.data_root)
        try:
            root.mkdir("_results")
        finally:
            root.close()
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        with self._db(True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS raw_purges (
                purge_id TEXT PRIMARY KEY,
                result_id TEXT NOT NULL,
                compact_result_id TEXT NOT NULL,
                at REAL NOT NULL,
                actor TEXT NOT NULL,
                deleted_files INTEGER NOT NULL,
                deleted_bytes INTEGER NOT NULL,
                protected_files INTEGER NOT NULL,
                skipped_files INTEGER NOT NULL,
                job_ids TEXT NOT NULL,
                note TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS raw_purges_by_result ON raw_purges(result_id, at DESC)")

    @contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _compact_jobs_for(self, rid):
        """Compact jobs whose source or target result is `rid`, newest first."""
        out = []
        queue = self.jobs.dispatch.queue
        with queue._transaction() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw_row in rows:
            row = queue._row(raw_row)
            spec = row["spec"]
            if spec.get("bin") != "dataset_compact":
                continue
            argv = spec.get("argv") or []
            src = self._arg_value(argv, "--source-result")
            dst = self._arg_value(argv, "--target-result")
            if src != rid and dst != rid:
                continue
            proj = row.get("status_projection") or {}
            out.append({
                "job_id": row["job_id"],
                "queue_state": row["state"],
                "state": proj.get("state") or ("finished" if row["state"] == "done" else "running"),
                "outcome": proj.get("outcome"),
                "source_result_id": src,
                "target_result_id": dst,
                "started": row["submitted_at"],
                "ended": proj.get("ended"),
                "note": proj.get("note"),
            })
        return out

    @staticmethod
    def _arg_value(argv, flag):
        for i, item in enumerate(argv):
            if item == flag and i + 1 < len(argv):
                return argv[i + 1]
        return None

    def _read_compact_report(self, rid, manifest_meta=None):
        """Read compact verification conclusion from a result's compact-report source or dataset-manifest.compact."""
        try:
            stream, info = self.results.source(rid, "compact-report")
            with stream:
                if info["size"] <= 2 << 20:
                    data = json.loads(stream.read().decode("utf-8"))
                    if isinstance(data, dict):
                        return data
        except (ResultError, OSError, ValueError):
            pass
        if isinstance(manifest_meta, dict) and isinstance(manifest_meta.get("compact"), dict):
            c = manifest_meta["compact"]
            return {
                "schema": "manifest-compact",
                "job_id": c.get("job_id"),
                "source_result_id": c.get("source_result_id"),
                "bit_exact": bool(c.get("bit_exact", True)),
                "total_frames": c.get("total_frames") or len(manifest_meta.get("frames") or []),
                "converted_frames": c.get("converted_frames"),
                "skipped_frames": c.get("skipped_frames"),
                "verified_files": c.get("verified_files"),
                "raw_bytes": c.get("raw_size_bytes"),
                "compact_bytes": c.get("compact_size_bytes") or manifest_meta.get("size_bytes"),
                "ratio": c.get("ratio") or (
                    round(c["raw_size_bytes"] / manifest_meta["size_bytes"], 4)
                    if c.get("raw_size_bytes") and manifest_meta.get("size_bytes") else None
                ),
                "lossless": c.get("lossless"),
            }
        return None

    def purge_history(self, rid):
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM raw_purges WHERE result_id=? ORDER BY at DESC", (rid,)
            ).fetchall()
        return [
            {
                "purge_id": r["purge_id"],
                "result_id": r["result_id"],
                "compact_result_id": r["compact_result_id"],
                "at": r["at"],
                "actor": r["actor"],
                "deleted_files": r["deleted_files"],
                "deleted_bytes": r["deleted_bytes"],
                "protected_files": r["protected_files"],
                "skipped_files": r["skipped_files"],
                "job_ids": json.loads(r["job_ids"]),
                "note": r["note"],
            }
            for r in rows
        ]

    def _all_datasets(self):
        items, cursor = [], None
        while True:
            query = {"datasets": ["1"], "limit": ["100"]}
            if cursor:
                query["cursor"] = [cursor]
            page = self.results.list(query)
            items.extend(page["items"])
            cursor = page.get("next_cursor")
            if not cursor:
                return items

    def _verify_compact_replacement(self, src_ds, compact_rid):
        """Verify `compact_rid` is an archive-backed compact dataset covering every frame of `src_ds`
        with matching raw sha256/bytes and existing compact files on disk at declared size."""
        if self.jobs.dataset_archive is None:
            return False, "中心未配置 --dataset-archive"
        try:
            comp_ds = dataset_download.Dataset(self.results, compact_rid)
        except ResultError:
            return False, f"精简版 {compact_rid} 缺少有效的 dataset-manifest"
        comp_doc = json.loads(comp_ds.manifest.decode("utf-8"))
        # Must be archive-backed (no job: files for frames of src_ds)
        archive_root = Path(self.jobs.dataset_archive.path)
        verified_frames = 0
        for name, (src_entry, src_files) in src_ds.frames.items():
            if name not in comp_ds.frames:
                return False, f"精简版 {compact_rid} 缺少帧 {name}"
            comp_entry, comp_files = comp_ds.frames[name]
            comp_by_key = {(f["tier"], f["channel"]): (f, comp_entry["tiers"][f["tier"]][f["channel"]]) for f in comp_files}
            for sf in src_files:
                key = (sf["tier"], sf["channel"])
                if key not in comp_by_key:
                    return False, f"精简版 {compact_rid} 缺少 {name}/{sf['tier']}/{sf['channel']}"
                cf, comp_item = comp_by_key[key]
                if cf["job"] is not None:
                    return False, f"精简版 {compact_rid} 的 {name}/{sf['tier']}/{sf['channel']} 仍指向原始作业文件"
                src_item = src_entry["tiers"][sf["tier"]][sf["channel"]]
                raw_rec = comp_item.get("raw") or {}
                if src_item.get("sha256") and raw_rec.get("sha256") != src_item["sha256"]:
                    return False, f"精简版 {compact_rid} 的 {name}/{sf['tier']}/{sf['channel']} 原 raw sha256 不一致"
                if raw_rec.get("bytes") is not None and raw_rec["bytes"] != sf["bytes"]:
                    return False, f"精简版 {compact_rid} 的 {name}/{sf['tier']}/{sf['channel']} 原 raw 字节数不一致"
                archived_file = archive_root / cf["path"]
                if not archived_file.is_file() or archived_file.is_symlink() or archived_file.stat().st_size != cf["bytes"]:
                    return False, f"精简存档文件缺失或大小不符：{cf['path']}"
            verified_frames += 1
        has_compact_meta = isinstance(comp_doc.get("compact"), dict) or any(
            s.get("name") == "compact-report" for s in (self.results.manifest(compact_rid).get("sources") or [])
        )
        if not has_compact_meta:
            # Also check frame.json in archive for each frame when manifest lacks compact block
            for name in src_ds.frames:
                if not (archive_root / "frames" / name / "frame.json").is_file():
                    return False, f"精简版 {compact_rid} 缺少校验记录"
        return True, verified_frames

    def _find_verified_compact(self, rid, src_ds, requested_compact_rid=None):
        """Find a verified compact result replacing `rid`. Returns (compact_rid, verified_frames, reason)."""
        candidates = []
        if requested_compact_rid:
            candidates.append(identifier(requested_compact_rid))
        else:
            rec = self.results.get(rid)
            for sup in rec.get("superseded_by") or []:
                if sup not in candidates:
                    candidates.append(sup)
            default_id = default_compact_result_id(rid)
            if default_id not in candidates:
                candidates.append(default_id)
            for job in self._compact_jobs_for(rid):
                dst = job.get("target_result_id")
                if dst and dst != rid and dst not in candidates:
                    candidates.append(dst)
        last_reason = "尚未找到替代它的精简版"
        for cid in candidates:
            try:
                self.results.manifest(cid)
            except ResultError:
                continue
            ok, info = self._verify_compact_replacement(src_ds, cid)
            if ok:
                return cid, info, None
            last_reason = info
        return None, 0, last_reason

    def _protected_job_files(self, exclude_rid):
        """All (job_id, rel_path) raw files referenced by any OTHER active (not superseded) registered dataset."""
        protected = set()
        for item in self._all_datasets():
            other = item["result_id"]
            if other == exclude_rid or item.get("superseded_by"):
                continue
            try:
                ds = dataset_download.Dataset(self.results, other)
            except ResultError:
                continue
            for _, files in ds.frames.values():
                for f in files:
                    if f["job"] is not None:
                        protected.add((f["job"], f["path"]))
        return protected

    def purge_plan(self, rid, compact_result_id=None):
        rid = identifier(rid)
        history = self.purge_history(rid)
        base = {
            "result_id": rid,
            "eligible": False,
            "reason": None,
            "compact_result_id": None,
            "verified_frames": 0,
            "total_frames": 0,
            "deletable_files": 0,
            "deletable_bytes": 0,
            "protected_files": 0,
            "already_missing_files": 0,
            "history": history,
        }
        try:
            src_manifest = self.results.manifest(rid)
        except ResultError:
            raise
        if not src_manifest.get("dataset"):
            base["reason"] = "该结果不是数据集"
            return base, []
        try:
            src_ds = dataset_download.Dataset(self.results, rid)
        except ResultError:
            base["reason"] = "该版本没有有效的 dataset-manifest"
            return base, []
        base["total_frames"] = len(src_ds.frames)
        raw_items = {}
        for _, files in src_ds.frames.values():
            for f in files:
                if f["job"] is not None:
                    raw_items[(f["job"], f["path"])] = f["bytes"]
        if not raw_items:
            base["reason"] = "该版本没有指向作业输出的原始帧"
            return base, []

        comp_rid, verified_frames, reason = self._find_verified_compact(rid, src_ds, compact_result_id)
        if comp_rid is None:
            base["reason"] = reason
            return base, []
        base["compact_result_id"] = comp_rid
        base["verified_frames"] = verified_frames

        protected = self._protected_job_files(rid)
        deletable = []
        protected_count = 0
        missing_count = 0
        jobs_root = Path(self.jobs.dir).resolve()
        for (jid, rel), declared_bytes in sorted(raw_items.items()):
            if (jid, rel) in protected:
                protected_count += 1
                continue
            try:
                target = Path(self.jobs.path(jid, "out", *rel.split("/")))
            except (KeyError, ValueError):
                missing_count += 1
                continue
            try:
                st = os.lstat(target)
            except FileNotFoundError:
                missing_count += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                missing_count += 1
                continue
            # Ensure resolved parent stays inside active jobs_dir (never touch history roots)
            if jobs_root not in target.resolve().parents:
                missing_count += 1
                continue
            deletable.append({"job_id": jid, "rel": rel, "path": target, "bytes": declared_bytes})

        base["deletable_files"] = len(deletable)
        base["deletable_bytes"] = sum(d["bytes"] for d in deletable)
        base["protected_files"] = protected_count
        base["already_missing_files"] = missing_count
        if not deletable:
            base["reason"] = (
                "原始帧已被其他未替代数据集引用，全部受保护保留"
                if protected_count
                else "中心磁盘上已没有可删除的原始帧文件"
            )
            return base, []
        base["eligible"] = True
        return base, deletable

    def purge_raw(self, rid, confirm_result_id, *, compact_result_id=None, actor="admin", note=None):
        rid = identifier(rid)
        if confirm_result_id != rid:
            raise ResultError(400, "confirmation_required", "删除原始帧必须显式确认 confirm_result_id 与版本 ID 一致")
        if note is not None:
            if not isinstance(note, str) or len(note) > 512 or "\x00" in note:
                raise ResultError(400, "invalid_note", "备注必须是 512 字以内的字符串")
            note = note.strip() or None
        with self._purge_lock:
            plan, deletable = self.purge_plan(rid, compact_result_id=compact_result_id)
            if not plan["eligible"]:
                raise ResultError(409, "raw_purge_unavailable", plan["reason"] or "当前不能删除该版本的原始帧")
            deleted_files = 0
            deleted_bytes = 0
            skipped_files = 0
            touched_jobs = set()
            for item in deletable:
                path = item["path"]
                try:
                    st = os.lstat(path)
                except FileNotFoundError:
                    skipped_files += 1
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size != item["bytes"]:
                    skipped_files += 1
                    continue
                os.unlink(path)
                deleted_files += 1
                deleted_bytes += item["bytes"]
                touched_jobs.add(item["job_id"])
            record = {
                "purge_id": "rp-" + secrets.token_hex(6),
                "result_id": rid,
                "compact_result_id": plan["compact_result_id"],
                "at": time.time(),
                "actor": actor,
                "deleted_files": deleted_files,
                "deleted_bytes": deleted_bytes,
                "protected_files": plan["protected_files"],
                "skipped_files": skipped_files,
                "job_ids": sorted(touched_jobs),
                "note": note,
            }
            with self._db(True) as db:
                db.execute(
                    """INSERT INTO raw_purges
                       (purge_id, result_id, compact_result_id, at, actor, deleted_files, deleted_bytes,
                        protected_files, skipped_files, job_ids, note)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record["purge_id"], record["result_id"], record["compact_result_id"], record["at"],
                        record["actor"], record["deleted_files"], record["deleted_bytes"],
                        record["protected_files"], record["skipped_files"], json.dumps(record["job_ids"]),
                        record["note"],
                    ),
                )
            return record

    def status(self, rid):
        rid = identifier(rid)
        src_manifest = self.results.manifest(rid)
        archive_configured = self.jobs.dataset_archive is not None
        jobs_list = self._compact_jobs_for(rid)
        active_job = next((j for j in jobs_list if j["queue_state"] in ACTIVE_STATES), None)

        has_manifest = False
        is_compact = False
        has_job_files = False
        manifest_doc = None
        try:
            ds = dataset_download.Dataset(self.results, rid)
            has_manifest = True
            manifest_doc = json.loads(ds.manifest.decode("utf-8"))
            has_job_files = any(f["job"] is not None for _, files in ds.frames.values() for f in files)
            has_archive_files = any(f["job"] is None for _, files in ds.frames.values() for f in files)
            is_compact = has_archive_files and not has_job_files
        except ResultError:
            pass

        compact_report = self._read_compact_report(rid, manifest_doc) if (is_compact or any(
            s.get("name") == "compact-report" for s in (src_manifest.get("sources") or [])
        )) else None

        purge, _ = self.purge_plan(rid) if (has_manifest and has_job_files) else (
            {"result_id": rid, "eligible": False, "reason": None, "compact_result_id": None,
             "verified_frames": 0, "total_frames": len((manifest_doc or {}).get("frames") or []),
             "deletable_files": 0, "deletable_bytes": 0, "protected_files": 0,
             "already_missing_files": 0, "history": self.purge_history(rid)},
            [],
        )

        suggested_id = default_compact_result_id(rid)
        compact_result_id = purge.get("compact_result_id")
        if compact_result_id is None:
            for j in jobs_list:
                if j.get("source_result_id") == rid and j.get("target_result_id"):
                    try:
                        self.results.manifest(j["target_result_id"])
                        compact_result_id = j["target_result_id"]
                        break
                    except ResultError:
                        pass

        can_compact = bool(
            archive_configured and has_manifest and has_job_files and active_job is None and compact_result_id is None
        )
        resumable = bool(
            can_compact and any(j.get("source_result_id") == rid and j["queue_state"] == "done" for j in jobs_list)
        )
        return {
            "schema_version": 1,
            "result_id": rid,
            "archive_configured": archive_configured,
            "has_manifest": has_manifest,
            "is_compact": is_compact,
            "can_compact": can_compact,
            "resumable": resumable,
            "default_target_result_id": suggested_id,
            "compact_result_id": compact_result_id,
            "active_job": active_job,
            "compact_report": compact_report,
            "jobs": jobs_list[:10],
            "purge": purge,
        }

    def start(self, rid, options=None, *, actor=None, request_id=None):
        rid = identifier(rid)
        options = options or {}
        if not isinstance(options, dict):
            raise ValueError("compact request must be a JSON object")
        unknown = set(options) - {"result_id", "workers", "supersede"}
        if unknown:
            raise ValueError("unsupported compact option(s): " + ", ".join(sorted(unknown)))
        if self.jobs.dataset_archive is None:
            raise ResultError(409, "dataset_archive_unset", "中心未配置 --dataset-archive，不能生成精简版")
        src_manifest = self.results.manifest(rid)
        if not src_manifest.get("dataset"):
            raise ResultError(409, "not_a_dataset", "该结果不是数据集")
        ds = dataset_download.Dataset(self.results, rid)
        has_job_files = any(f["job"] is not None for _, files in ds.frames.values() for f in files)
        if not has_job_files:
            raise ResultError(409, "already_compact", "该版本已经是精简版，没有可转换的原始帧")

        target_rid = identifier(options["result_id"]) if options.get("result_id") else default_compact_result_id(rid)
        if target_rid == rid:
            raise ValueError("target result_id must differ from the source result_id")
        try:
            self.results.manifest(target_rid)
            raise ResultError(409, "result_exists", f"精简版结果 {target_rid} 已经存在")
        except ResultError as err:
            if err.code != "result_not_found":
                raise

        active = [j for j in self._compact_jobs_for(rid) if j["queue_state"] in ACTIVE_STATES]
        if active:
            raise ResultError(409, "compact_already_running", f"该版本已有精简作业正在进行：{active[0]['job_id']}")

        workers = options.get("workers")
        if workers is None:
            workers = min(6, max(1, os.cpu_count() or 1))
        if type(workers) is not int or not 1 <= workers <= 16:
            raise ValueError("workers must be an integer between 1 and 16")
        supersede = options.get("supersede", True)
        if type(supersede) is not bool:
            raise ValueError("supersede must be a boolean")

        argv = [
            "--source-result", rid,
            "--target-result", target_rid,
            "--workers", str(workers),
            "--out", "@out",
            "--supersede" if supersede else "--no-supersede",
        ]
        spec = {
            "bin": "dataset_compact",
            "argv": argv,
            "label": f"生成精简版：{rid} → {target_rid}",
            "device_access": "none",
            "resources": [f"dataset-compact:{rid}"],
            **({"actor_id": actor} if actor else {}),
        }
        # Attach research/direction only if they still exist on this center.
        labels = src_manifest.get("labels") or {}
        research_store = getattr(self.jobs, "research", None)
        if research_store is not None and labels.get("research_id"):
            try:
                research_store.get("research", labels["research_id"])
                spec["research_id"] = labels["research_id"]
                if labels.get("direction_id"):
                    if research_store.get("direction", labels["direction_id"])["research_id"] == labels["research_id"]:
                        spec["direction_id"] = labels["direction_id"]
            except ValueError:
                pass

        job = self.jobs.start(spec, b"", request_id=request_id)
        return {
            "schema_version": 1,
            "source_result_id": rid,
            "target_result_id": target_rid,
            "job": job,
        }


def validate_compact_argv(argv):
    """Validate argv for built-in bin `dataset_compact` so arbitrary scripts/paths cannot be executed."""
    if not isinstance(argv, list) or len(argv) != 9:
        raise ValueError("dataset_compact requires exact internal arguments")
    if (
        argv[0] != "--source-result"
        or argv[2] != "--target-result"
        or argv[4] != "--workers"
        or argv[6] != "--out"
        or argv[7] != "@out"
        or argv[8] not in ("--supersede", "--no-supersede")
    ):
        raise ValueError("invalid dataset_compact arguments")
    identifier(argv[1])
    identifier(argv[3])
    if not re.fullmatch(r"[0-9]{1,2}", argv[5]) or not 1 <= int(argv[5]) <= 16:
        raise ValueError("dataset_compact workers must be 1..16")


def _main(argv=None):
    ap = argparse.ArgumentParser(description="Center worker: lossless dataset compaction and result registration")
    ap.add_argument("--source-result", required=True)
    ap.add_argument("--target-result", required=True)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--out", required=True)
    ap.add_argument("--supersede", action="store_true", default=True)
    ap.add_argument("--no-supersede", dest="supersede", action="store_false")
    args = ap.parse_args(argv)

    data_root = os.environ.get("HG_DATA_ROOT")
    jobs_dir = os.environ.get("HG_JOBS_DIR")
    archive_root = os.environ.get("HG_DATASET_ARCHIVE")
    node_id = os.environ.get("PF_NODE_ID")
    job_id = os.environ.get("PF_JOB_ID")
    if not all((data_root, jobs_dir, archive_root, node_id, job_id)):
        sys.exit("dataset_compact: missing required node environment variables")
    history_raw = os.environ.get("HG_HISTORY_ROOTS")
    history_dirs = json.loads(history_raw) if history_raw else []
    try:
        run_compact_job(
            args.source_result,
            args.target_result,
            args.workers,
            args.supersede,
            args.out,
            data_root,
            jobs_dir,
            archive_root,
            node_id,
            job_id,
            history_dirs=history_dirs,
        )
    except (CompactError, ResultError, OSError, ValueError) as exc:
        sys.exit(f"dataset_compact: {exc}")


if __name__ == "__main__":
    _main()
