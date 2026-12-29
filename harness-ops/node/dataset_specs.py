"""Compute dataset version specifications directly from `dataset-manifest.json` and `release-qc.json`.

Nothing here is hand-filled: resolution tiers, channels (彩色/HDR/本色/深度/运动矢量/界面),
frame count, scene count, contiguous segment count, timestamp/frame-interval presence,
and QC verdict (kept/rejected counts, rejection reasons, native sharpness ratio) are all
derived from the registered manifest and QC documents, cached by their content SHA-256 digests.
"""
from collections import Counter
from contextlib import contextmanager
import json
import math
import os
import re
import sqlite3
import threading
import time

from artifact_io import SafeRoot
from node_results import ResultError, identifier

MANIFEST_SOURCE = "dataset-manifest"
QC_SOURCE = "release-qc"
MANIFEST_LIMIT = 64 << 20
QC_LIMIT = 32 << 20
CACHE_VERSION = 4
DEFAULT_SEGMENT_MAX_GAP_S = 0.5

STANDARD_8_CHANNELS = (
    "tonemapped",
    "lit_hdr",
    "depth",
    "motion_vectors",
    "albedo",
    "normal",
    "material",
    "ui_layer",
)
CHANNEL_ORDER = (
    "tonemapped",
    "lit_hdr",
    "albedo",
    "depth",
    "motion_vectors",
    "ui",
    "normal",
    "material",
    "ui_layer",
    "dynamic_mask",
)
CHANNEL_LABELS = {
    "tonemapped": "彩色",
    "lit_hdr": "HDR",
    "albedo": "本色",
    "normal": "法线",
    "material": "材质",
    "depth": "深度",
    "motion_vectors": "运动矢量",
    "ui": "界面",
    "ui_layer": "独立透明 UI",
    "dynamic_mask": "75 骨动体掩码",
}
CHANNEL_NOTES_ZH = {
    "tonemapped": "无 HUD 纯 3D 成品色，防黑块纯 RGB",
    "lit_hdr": "色调映射前线性高动态光照缓冲",
    "depth": "统一 Reverse-Z 深度，近亮远暗天空为 0",
    "motion_vectors": "屏幕空间运动矢量，异环B=1标动体",
    "albedo": "物体漫反射本色，Alpha 拆独立灰度图",
    "normal": "表面朝向法线，支持高精度光照重建",
    "material": "粗糙度/皮肤/头发 ID，Alpha 拆灰度图",
    "ui_layer": "黑白底解算的独立透明 HUD 叠加层",
    "ui": "3D 画面叠加界面后的最终合成图",
    "dynamic_mask": "UE4 75 骨蒙皮动态角色实例掩码",
}
_STEREO_PREFIX_RE = re.compile(r"^(?:left|right)_(.+)\Z")


def _base_standard_channel(ch_name):
    """Map a manifest channel key to `(standard_channel_or_None, is_stereo, is_sidecar)`."""
    name = str(ch_name or "").strip()
    is_stereo = False
    m = _STEREO_PREFIX_RE.fullmatch(name)
    if m:
        is_stereo = True
        name = m.group(1)
    if name.endswith("_alpha"):
        return None, is_stereo, True
    if name == "mv":
        return "motion_vectors", is_stereo, False
    if name in STANDARD_8_CHANNELS:
        return name, is_stereo, False
    return None, is_stereo, False


def _extract_quality_annotations(manifest_doc, frames):
    """Extract structured `hgamey/quality-annotations@1` dataset & per-frame summary."""
    top_qa = manifest_doc.get("quality_annotations")
    has_top = isinstance(top_qa, dict)
    ds_level = top_qa.get("dataset") if (has_top and isinstance(top_qa.get("dataset"), dict)) else (top_qa if has_top else {})
    annotated_frames = 0
    passed_frames = 0
    flagged_frames = 0
    flags_counts = Counter()
    failed_gates_counts = Counter()
    flagged_sample = []

    for idx, entry in enumerate(frames):
        q_pass = entry.get("quality_pass")
        q_flags = entry.get("quality_flags")
        q_gates = entry.get("quality_failed_gates")
        q_reason = entry.get("quality_reason_zh")
        if q_pass is None and not q_flags and not q_gates and not q_reason:
            continue
        annotated_frames += 1
        is_ok = (q_pass is not False) and not q_flags and not q_gates
        if is_ok:
            passed_frames += 1
        else:
            flagged_frames += 1
            for fl in (q_flags if isinstance(q_flags, list) else []):
                if isinstance(fl, str) and fl.strip():
                    flags_counts[fl.strip()] += 1
            for gt in (q_gates if isinstance(q_gates, list) else []):
                if isinstance(gt, str) and gt.strip():
                    failed_gates_counts[gt.strip()] += 1
            if len(flagged_sample) < 20:
                job = entry.get("job")
                frame_val = entry.get("frame")
                fname = f"{job[:8]}-{frame_val}" if isinstance(job, str) and frame_val is not None else f"frame-{idx + 1:04d}"
                flagged_sample.append({
                    "frame": fname,
                    "flags": [str(f) for f in (q_flags or []) if str(f).strip()][:8],
                    "failed_gates": [str(g) for g in (q_gates or []) if str(g).strip()][:8],
                    "reason_zh": str(q_reason or "").strip()[:120],
                })

    available = bool(has_top or annotated_frames > 0)
    if not available:
        return {
            "available": False,
            "schema": None,
            "policy": None,
            "passed": None,
            "verdict": None,
            "summary_zh": None,
            "total_frames": len(frames),
            "annotated_frames": 0,
            "passed_frames": 0,
            "flagged_frames": 0,
            "flags_counts": {},
            "failed_gates_counts": {},
            "flagged_frames_sample": [],
        }

    return {
        "available": True,
        "schema": top_qa.get("schema") if has_top else None,
        "policy": top_qa.get("policy") if has_top else "annotate_no_drop",
        "passed": ds_level.get("passed") if isinstance(ds_level, dict) else None,
        "verdict": ds_level.get("verdict") if isinstance(ds_level, dict) else None,
        "summary_zh": ds_level.get("summary_zh") if isinstance(ds_level, dict) else None,
        "total_frames": len(frames),
        "annotated_frames": annotated_frames,
        "passed_frames": passed_frames if annotated_frames else int(ds_level.get("passed_frames") or 0),
        "flagged_frames": flagged_frames if annotated_frames else int(ds_level.get("flagged_frames") or 0),
        "flags_counts": dict(flags_counts.most_common(16)),
        "failed_gates_counts": dict(failed_gates_counts.most_common(16)),
        "flagged_frames_sample": flagged_sample,
    }
TIER_RE = re.compile(r"(\d+)x(\d+)\Z")
FRAME_INT_RE = re.compile(r"(?:f)?(\d+)\Z", re.I)


def _percentile(sorted_vals, pct):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(k)
    hi = min(len(sorted_vals) - 1, math.ceil(k))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def _frame_number(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        m = FRAME_INT_RE.fullmatch(value.strip())
        if m:
            return int(m.group(1))
    return None


def _normalize_reason(reason):
    text = str(reason or "").strip()
    if not text:
        return "unknown"
    if text.startswith("near_duplicate"):
        return "near_duplicate"
    if text.startswith("excluded:"):
        return "excluded"
    if "unreplayed lighting draw" in text:
        return "unreplayed lighting draws"
    return text[:80]


def _entry_timestamp_ns(entry):
    for key in ("present_ns", "timestamp_ns", "t_ns"):
        val = entry.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def _entry_interval_ns(entry):
    for key in ("interval_ns", "dt_ns"):
        val = entry.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _compute_segments(frames, max_gap_s=DEFAULT_SEGMENT_MAX_GAP_S):
    """Compute contiguous frame runs from manifest frames under both definitions:
    - `contiguous_runs` / `longest_run`: frame-number contiguous AND adjacent time delta <= max_gap_s
      (default 0.5 s; external/report definition, falls back to frame continuity when no timestamps exist).
    - `frame_contiguous_runs` / `frame_longest_run`: frame-number continuity only.
    """
    max_gap_ns = int(round(float(max_gap_s) * 1_000_000_000)) if max_gap_s is not None and float(max_gap_s) > 0 else None
    if not frames:
        return {
            "contiguous_runs": 0,
            "longest_run": 0,
            "max_gap_s": float(max_gap_s) if max_gap_s is not None else None,
            "time_gap_breaks": 0,
            "frame_contiguous_runs": 0,
            "frame_longest_run": 0,
            "distinct_segments": 0,
            "is_sequence": False,
        }

    distinct_segs = set()
    by_job_num = {}
    non_numeric = []
    for idx, entry in enumerate(frames):
        job = entry.get("job") or ""
        seg = entry.get("segment")
        if seg is not None:
            distinct_segs.add((job, str(seg)))
        num = _frame_number(entry.get("frame"))
        if num is not None:
            job_map = by_job_num.setdefault(job, {})
            if num not in job_map:
                job_map[num] = entry
        else:
            non_numeric.append((job, str(seg) if seg is not None else f"#{idx}"))

    frame_run_lengths = []
    time_run_lengths = []
    time_gap_breaks = 0
    for job_map in by_job_num.values():
        ordered = sorted(job_map.items(), key=lambda kv: kv[0])
        if not ordered:
            continue
        cur_frame = 1
        cur_time = 1
        for (prev_num, prev_entry), (nxt_num, nxt_entry) in zip(ordered, ordered[1:]):
            if nxt_num == prev_num + 1:
                cur_frame += 1
                time_ok = True
                if max_gap_ns is not None:
                    prev_ts = _entry_timestamp_ns(prev_entry)
                    nxt_ts = _entry_timestamp_ns(nxt_entry)
                    if prev_ts is not None and nxt_ts is not None:
                        gap_ns = nxt_ts - prev_ts
                    else:
                        gap_ns = _entry_interval_ns(nxt_entry)
                    if gap_ns is not None and (gap_ns < 0 or gap_ns > max_gap_ns):
                        time_ok = False
                        time_gap_breaks += 1
                if time_ok:
                    cur_time += 1
                else:
                    time_run_lengths.append(cur_time)
                    cur_time = 1
            else:
                frame_run_lengths.append(cur_frame)
                cur_frame = 1
                time_run_lengths.append(cur_time)
                cur_time = 1
        frame_run_lengths.append(cur_frame)
        time_run_lengths.append(cur_time)

    if non_numeric:
        counts = Counter(non_numeric)
        frame_run_lengths.extend(counts.values())
        time_run_lengths.extend(counts.values())

    frame_longest = max(frame_run_lengths) if frame_run_lengths else 0
    time_longest = max(time_run_lengths) if time_run_lengths else 0
    return {
        "contiguous_runs": len(time_run_lengths),
        "longest_run": time_longest,
        "max_gap_s": float(max_gap_s) if max_gap_s is not None else None,
        "time_gap_breaks": time_gap_breaks,
        "frame_contiguous_runs": len(frame_run_lengths),
        "frame_longest_run": frame_longest,
        "distinct_segments": len(distinct_segs),
        "is_sequence": frame_longest > 1 or time_longest > 1,
    }


def _compute_timing(manifest_doc, frames):
    ts_frames = 0
    interval_frames = 0
    engine_dt_frames = 0
    intervals_ms = []
    for entry in frames:
        if entry.get("present_ns") is not None or entry.get("timestamp_ns") is not None or entry.get("t_ns") is not None:
            ts_frames += 1
        dt_ns = entry.get("interval_ns")
        if dt_ns is None:
            dt_ns = entry.get("dt_ns")
        if isinstance(dt_ns, (int, float)) and not isinstance(dt_ns, bool) and dt_ns >= 0:
            interval_frames += 1
            if dt_ns > 0:
                intervals_ms.append(float(dt_ns) / 1e6)
        if any(entry.get(k) is not None for k in ("engine_dt", "engine_dt_s", "engine_dt_ms", "delta_time")):
            engine_dt_frames += 1

    has_timing = bool(ts_frames or interval_frames or isinstance(manifest_doc.get("timing"), dict))
    interval_summary = None
    if intervals_ms:
        intervals_ms.sort()
        interval_summary = {
            "median": round(_percentile(intervals_ms, 50), 2),
            "p95": round(_percentile(intervals_ms, 95), 2),
            "max": round(intervals_ms[-1], 2),
        }
    return {
        "present": has_timing,
        "frames_with_timestamp": ts_frames,
        "frames_with_interval": interval_frames,
        "has_engine_dt": engine_dt_frames > 0,
        "frames_with_engine_dt": engine_dt_frames,
        "interval_ms": interval_summary,
    }


def _compute_qc(frames, qc_doc):
    records = None
    source = None
    if isinstance(qc_doc, dict) and isinstance(qc_doc.get("frames"), list):
        records = [r for r in qc_doc["frames"] if isinstance(r, dict)]
        source = QC_SOURCE
    else:
        embedded = [entry["qc"] for entry in frames if isinstance(entry.get("qc"), dict)]
        if embedded:
            records = embedded
            source = "manifest-frames"

    if not records:
        return {
            "available": False,
            "source": None,
            "evaluated": 0,
            "kept": 0,
            "rejected": 0,
            "verdict": "none",
            "fence_failed": 0,
            "native_history_kept": 0,
            "unreplayed_kept": 0,
            "rejected_reasons": {},
            "native_lap_ratio": {},
        }

    kept_records = [r for r in records if r.get("keep", True)]
    rejected_records = [r for r in records if not r.get("keep", True)]
    rejected_reasons = Counter()
    for r in rejected_records:
        reasons = r.get("reasons") or []
        if not reasons:
            rejected_reasons["rejected"] += 1
        else:
            for item in reasons:
                rejected_reasons[_normalize_reason(item)] += 1

    fence_failed = sum(1 for r in kept_records if r.get("fence_ok") is False)
    native_history_kept = sum(1 for r in kept_records if r.get("native_history"))
    unreplayed_kept = sum(1 for r in kept_records if (r.get("unreplayed") or 0) > 0)

    # Aggregate native sharpness ratio (Laplacian variance ratio) over kept frames.
    lap_values = {}
    for r in kept_records:
        ratios = r.get("native_lap_ratio")
        if not isinstance(ratios, dict):
            continue
        for ch, val in ratios.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                lap_values.setdefault(ch, []).append(float(val))
    native_lap_ratio = {}
    for ch in sorted(lap_values, key=lambda c: (CHANNEL_ORDER.index(c) if c in CHANNEL_ORDER else 99, c)):
        vals = sorted(lap_values[ch])
        native_lap_ratio[ch] = {
            "label": CHANNEL_LABELS.get(ch, ch),
            "min": round(vals[0], 2),
            "median": round(_percentile(vals, 50), 2),
            "max": round(vals[-1], 2),
            "count": len(vals),
        }

    verdict = "passed" if (len(kept_records) > 0 and fence_failed == 0 and unreplayed_kept == 0) else "warn"
    top_reasons = dict(rejected_reasons.most_common(12))
    return {
        "available": True,
        "source": source,
        "evaluated": len(records),
        "kept": len(kept_records),
        "rejected": len(rejected_records),
        "verdict": verdict,
        "fence_failed": fence_failed,
        "native_history_kept": native_history_kept,
        "unreplayed_kept": unreplayed_kept,
        "rejected_reasons": top_reasons,
        "native_lap_ratio": native_lap_ratio,
    }


def _annotations(doc, frames):
    """Keep frame order and only surface labelled frames. Old manifests can omit all these fields."""
    flags = []
    extra = doc.get("frame_annotations") or doc.get("quality_flags") or {}
    keys = [str(frame.get("frame", i + 1)) for i, frame in enumerate(frames)]
    counts = Counter(keys)

    def labels(*values):
        result = {}
        for value in values:
            for word in value if isinstance(value, list) else [value]:
                if isinstance(word, str) and word.strip():
                    result[word.strip()] = None
        return list(result)

    for i, (frame, key) in enumerate(zip(frames, keys)):
        job = frame.get("job")
        scoped = f"{job}:{key}" if job else None
        if isinstance(extra, dict):
            note = extra.get(scoped)
            # A bare frame number cannot identify a job in a combined capture.
            if note is None and counts[key] == 1:
                note = extra.get(key, extra.get("f" + key))
        else:
            note = extra[i] if isinstance(extra, list) and i < len(extra) else None
        data = note if isinstance(note, dict) else {"quality_flags": note}
        tags = labels(frame.get("quality_flags"), data.get("quality_flags"), data.get("flags"))
        gates = labels(frame.get("quality_failed_gates"), data.get("quality_failed_gates"), data.get("failed_gates"))
        reason = labels(frame.get("quality_reason_zh"), data.get("quality_reason_zh"), data.get("reason_zh"))
        if tags or gates or reason or frame.get("quality_pass") is False or data.get("quality_pass") is False:
            flags.append({"frame": scoped if scoped and counts[key] > 1 else key,
                          "flags": tags, "gates": gates, "reason": "、".join(reason)})
    return flags


def compute_specs(manifest_doc, qc_doc=None):
    """Compute full dataset specs purely from manifest JSON and optional release-qc JSON."""
    if not isinstance(manifest_doc, dict) or not isinstance(manifest_doc.get("frames"), list):
        raise ValueError("dataset manifest has no frames list")
    frames = [f for f in manifest_doc["frames"] if isinstance(f, dict)]

    tier_sizes = {}
    channel_info = {}
    scene_counts = Counter()
    total_files = 0
    total_bytes = 0
    raw_bytes = 0
    job_files = 0
    archive_files = 0

    for entry in frames:
        scene = entry.get("scene")
        if isinstance(scene, str) and scene.strip():
            scene_counts[scene.strip()] += 1
        tiers = entry.get("tiers") or {}
        if not isinstance(tiers, dict):
            continue
        frame_channels = set()
        for tier_name, channels in tiers.items():
            if not isinstance(channels, dict):
                continue
            for ch_name, item in channels.items():
                if not isinstance(item, dict):
                    continue
                total_files += 1
                b = item.get("bytes")
                if isinstance(b, int) and b >= 0:
                    total_bytes += b
                rb = (item.get("raw") or {}).get("bytes") if isinstance(item.get("raw"), dict) else None
                raw_bytes += rb if isinstance(rb, int) and rb >= 0 else (b if isinstance(b, int) and b >= 0 else 0)
                path = item.get("path") or ""
                if path.startswith("archive:"):
                    archive_files += 1
                elif path.startswith("job:"):
                    job_files += 1

                if tier_name not in tier_sizes:
                    sz = item.get("size")
                    if isinstance(sz, list) and len(sz) == 2 and all(isinstance(v, int) and v > 0 for v in sz):
                        tier_sizes[tier_name] = (sz[0], sz[1])
                    else:
                        m = TIER_RE.fullmatch(str(tier_name))
                        if m:
                            tier_sizes[tier_name] = (int(m.group(1)), int(m.group(2)))

                info = channel_info.setdefault(ch_name, {"formats": set(), "extensions": set(), "frames": 0})
                if isinstance(item.get("format"), str) and item["format"]:
                    info["formats"].add(item["format"])
                ext = os.path.splitext(path)[1].lower()
                if ext:
                    info["extensions"].add(ext)
                frame_channels.add(ch_name)
        for ch_name in frame_channels:
            channel_info[ch_name]["frames"] += 1

    tiers_out = [
        {"tier": name, "width": w, "height": h, "label": f"{h}p"}
        for name, (w, h) in sorted(tier_sizes.items(), key=lambda kv: (kv[1][1], kv[1][0], kv[0]))
    ]
    ordered_channels = sorted(
        channel_info,
        key=lambda c: (CHANNEL_ORDER.index(c) if c in CHANNEL_ORDER else 99, c),
    )
    channels_out = [
        {
            "key": ch,
            "label": CHANNEL_LABELS.get(ch, ch),
            "note_zh": CHANNEL_NOTES_ZH.get(ch, ""),
            "formats": sorted(channel_info[ch]["formats"]),
            "extensions": sorted(channel_info[ch]["extensions"]),
            "frames": channel_info[ch]["frames"],
        }
        for ch in ordered_channels
    ]

    # Standard 8-channel baseline coverage + `experiments#144` missing_channels & quality_annotations.
    std_present = {ch: {"present": False, "frames": 0, "aliases": []} for ch in STANDARD_8_CHANNELS}
    is_stereo = False
    has_rgb_sidecar = False
    extra_channels = []
    for ch_name, cinfo in channel_info.items():
        std_key, ch_stereo, ch_sidecar = _base_standard_channel(ch_name)
        if ch_stereo:
            is_stereo = True
        if ch_sidecar:
            has_rgb_sidecar = True
            if ch_name not in extra_channels:
                extra_channels.append(ch_name)
        elif std_key is not None:
            slot = std_present[std_key]
            slot["present"] = True
            slot["frames"] = max(slot["frames"], int(cinfo["frames"]))
            if ch_name not in slot["aliases"]:
                slot["aliases"].append(ch_name)
        else:
            if ch_name not in extra_channels:
                extra_channels.append(ch_name)

    total_frames = len(frames)
    standard_channels = {}
    for ch in STANDARD_8_CHANNELS:
        ch_frames = std_present[ch]["frames"]
        is_present = std_present[ch]["present"]
        all_frames = bool(is_present and total_frames > 0 and ch_frames >= total_frames)
        cov_state = "full" if all_frames else ("partial" if is_present else "missing")
        standard_channels[ch] = {
            "present": is_present,
            "all_frames": all_frames,
            "coverage_state": cov_state,
            "frames": ch_frames,
            "total_frames": total_frames,
            "aliases": sorted(std_present[ch]["aliases"]),
            "label": CHANNEL_LABELS.get(ch, ch),
            "note_zh": CHANNEL_NOTES_ZH.get(ch, ""),
        }
    missing_std = [ch for ch in STANDARD_8_CHANNELS if not standard_channels[ch]["present"]]
    partial_std = [ch for ch in STANDARD_8_CHANNELS if standard_channels[ch]["coverage_state"] == "partial"]
    raw_missing = manifest_doc.get("missing_channels")
    missing_channels = (
        {k.strip(): v.strip() for k, v in raw_missing.items()
         if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()}
        if isinstance(raw_missing, dict) else {}
    )

    standard_coverage = {
        "present": len(STANDARD_8_CHANNELS) - len(missing_std),
        "full": sum(1 for ch in STANDARD_8_CHANNELS if standard_channels[ch]["coverage_state"] == "full"),
        "partial": partial_std,
        "total": len(STANDARD_8_CHANNELS),
        "missing": missing_std,
        "is_stereo": is_stereo,
        "has_rgb_sidecar": has_rgb_sidecar,
        "extra_channels": sorted(extra_channels),
    }
    quality_annotations = _extract_quality_annotations(manifest_doc, frames)

    qc_out = _compute_qc(frames, qc_doc)
    computed_from = [MANIFEST_SOURCE]
    if qc_out["source"] == QC_SOURCE:
        computed_from.append(QC_SOURCE)

    return {
        "computed_from": computed_from,
        "frames": len(frames),
        "tiers": tiers_out,
        "channels": channels_out,
        "standard_channels": standard_channels,
        "standard_coverage": standard_coverage,
        "missing_channels": missing_channels,
        "frame_annotations": _annotations(manifest_doc, frames),
        "quality_annotations": quality_annotations,
        "scenes": {"count": len(scene_counts), "counts": dict(scene_counts.most_common(32))},
        "segments": _compute_segments(frames),
        "timing": _compute_timing(manifest_doc, frames),
        "storage": {
            "files": total_files,
            "size_bytes": total_bytes,
            "raw_size_bytes": raw_bytes if archive_files else total_bytes,
            "is_compact": archive_files > 0 and job_files == 0,
        },
        "qc": qc_out,
    }


class DatasetSpecs:
    """Digest-cached specification calculator for registered datasets on the center."""

    def __init__(self, jobs, results):
        self.jobs = jobs
        self.results = results
        self._guard = threading.Lock()
        self._mem = {}
        root = SafeRoot(jobs.data_root)
        try:
            root.mkdir("_results")
        finally:
            root.close()
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        with self._db(True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS dataset_specs_cache (
                result_id TEXT PRIMARY KEY,
                cache_version INTEGER NOT NULL,
                manifest_sha256 TEXT NOT NULL,
                qc_sha256 TEXT,
                specs_json TEXT NOT NULL,
                computed_at REAL NOT NULL
            )""")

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

    def _read_json_source(self, rid, source_name, limit):
        try:
            stream, info = self.results.source(rid, source_name)
        except (ResultError, OSError, ValueError):
            return None, None
        with stream:
            if info["size"] > limit:
                return None, None
            raw = stream.read()
        try:
            return json.loads(raw.decode("utf-8")), info["sha256"]
        except (ValueError, UnicodeError):
            return None, None

    def _source_digest(self, rid, source_name, limit):
        """Read a source's sha256 without parsing JSON when checking cache validity."""
        try:
            stream, info = self.results.source(rid, source_name)
        except (ResultError, OSError, ValueError):
            return None
        with stream:
            if info["size"] > limit:
                return None
            return info["sha256"]

    def get(self, rid):
        rid = identifier(rid)
        self.results.manifest(rid)  # ensures 404 for unknown result_id
        manifest_sha = self._source_digest(rid, MANIFEST_SOURCE, MANIFEST_LIMIT)
        if manifest_sha is None:
            return {"schema_version": 1, "result_id": rid, "has_manifest": False, "specs": None}
        qc_sha = self._source_digest(rid, QC_SOURCE, QC_LIMIT)
        key = (rid, CACHE_VERSION, manifest_sha, qc_sha)
        with self._guard:
            cached = self._mem.get(key)
        if cached is not None:
            return {"schema_version": 1, "result_id": rid, "has_manifest": True, "specs": cached}

        with self._db() as db:
            row = db.execute(
                "SELECT specs_json FROM dataset_specs_cache WHERE result_id=? AND cache_version=? AND manifest_sha256=? AND qc_sha256 IS ?",
                (rid, CACHE_VERSION, manifest_sha, qc_sha),
            ).fetchone()
        if row is not None:
            specs = json.loads(row["specs_json"])
            with self._guard:
                if len(self._mem) >= 512:
                    self._mem.clear()
                self._mem[key] = specs
            return {"schema_version": 1, "result_id": rid, "has_manifest": True, "specs": specs}

        manifest_doc, m_sha = self._read_json_source(rid, MANIFEST_SOURCE, MANIFEST_LIMIT)
        if manifest_doc is None:
            return {"schema_version": 1, "result_id": rid, "has_manifest": False, "specs": None}
        qc_doc, q_sha = self._read_json_source(rid, QC_SOURCE, QC_LIMIT)
        try:
            specs = compute_specs(manifest_doc, qc_doc)
        except ValueError:
            return {"schema_version": 1, "result_id": rid, "has_manifest": False, "specs": None}

        encoded = json.dumps(specs, ensure_ascii=False, separators=(",", ":"))
        with self._db(True) as db:
            db.execute(
                """INSERT INTO dataset_specs_cache (result_id, cache_version, manifest_sha256, qc_sha256, specs_json, computed_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(result_id) DO UPDATE SET
                       cache_version=excluded.cache_version,
                       manifest_sha256=excluded.manifest_sha256,
                       qc_sha256=excluded.qc_sha256,
                       specs_json=excluded.specs_json,
                       computed_at=excluded.computed_at""",
                (rid, CACHE_VERSION, m_sha, q_sha, encoded, time.time()),
            )
        with self._guard:
            if len(self._mem) >= 512:
                self._mem.clear()
            self._mem[(rid, CACHE_VERSION, m_sha, q_sha)] = specs
        return {"schema_version": 1, "result_id": rid, "has_manifest": True, "specs": specs}

    def all_datasets(self):
        items, cursor = {}, None
        while True:
            query = {"datasets": ["1"], "limit": ["100"]}
            if cursor:
                query["cursor"] = [cursor]
            page = self.results.list(query)
            for item in page["items"]:
                rid = item["result_id"]
                try:
                    res = self.get(rid)
                    if res["has_manifest"] and res["specs"] is not None:
                        items[rid] = res["specs"]
                except (ResultError, OSError, ValueError):
                    continue
            cursor = page.get("next_cursor")
            if not cursor:
                return {"schema_version": 1, "items": items}
