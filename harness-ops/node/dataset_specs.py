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
CACHE_VERSION = 9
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


def _norm_str_list(val):
    """Safely extract unique non-empty strings from a list/tuple/str, ignoring malformed types."""
    out = []
    seen = set()
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance(val, (list, tuple)):
        for item in val:
            if isinstance(item, str):
                s = item.strip()
                if s and s not in seen:
                    seen.add(s)
                    out.append(s)
    return out


def _safe_nonneg_int(val, default=0):
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, int):
        return val if val >= 0 else default
    if isinstance(val, float) and math.isfinite(val) and val >= 0:
        return int(val)
    if isinstance(val, str):
        try:
            n = int(val.strip())
            return n if n >= 0 else default
        except ValueError:
            return default
    return default


def _resolve_top_level_frame_notes(extra, frames, keys):
    """Resolve optional top-level `frame_annotations` / `quality_flags` entries across all rows using
    order-invariant two-pass exclusive claiming:
      Pass 1: claim exact unique `name`, then exact unique `job:frame` across the entire manifest.
      Pass 2: only among unclaimed keys and unmatched rows, match positional `frame-XXXX` (for rows
              without a conflicting explicit `name`) and globally unique bare `frame`/`f<frame>`.
    """
    n = len(frames)
    if isinstance(extra, list):
        return [extra[i] if i < len(extra) else None for i in range(n)]
    if not isinstance(extra, dict) or not extra:
        return [None] * n

    key_counts = Counter(keys)
    names = [
        f.get("name") if (isinstance(f.get("name"), str) and f.get("name")) else None
        for f in frames
    ]
    name_counts = Counter(nm for nm in names if nm)
    scoped_keys = [
        f"{f.get('job')}:{k}" if (isinstance(f.get("job"), str) and f.get("job")) else None
        for f, k in zip(frames, keys)
    ]
    scoped_counts = Counter(sc for sc in scoped_keys if sc)

    matched = [None] * n
    claimed_keys = set()

    # Pass 1a: exact unique `name`
    for i, nm in enumerate(names):
        if nm and name_counts[nm] == 1 and nm in extra and nm not in claimed_keys:
            matched[i] = extra[nm]
            claimed_keys.add(nm)

    # Pass 1b: exact unique `job:frame`
    for i, sc in enumerate(scoped_keys):
        if matched[i] is None and sc and scoped_counts[sc] == 1 and sc in extra and sc not in claimed_keys:
            matched[i] = extra[sc]
            claimed_keys.add(sc)

    # Pass 2a: unclaimed positional `frame-XXXX` (only when row has no conflicting explicit `name`)
    pos_candidates = {}
    for i in range(n):
        if matched[i] is not None:
            continue
        canonical = f"frame-{i + 1:04d}"
        if names[i] is not None and names[i] != canonical:
            continue
        if canonical in extra and canonical not in claimed_keys:
            pos_candidates.setdefault(canonical, []).append(i)
    for cand_key, idxs in pos_candidates.items():
        if len(idxs) == 1:
            matched[idxs[0]] = extra[cand_key]
            claimed_keys.add(cand_key)

    # Pass 2b: unclaimed globally unique bare `frame` / `f<frame>`
    bare_candidates = {}
    for i, key in enumerate(keys):
        if matched[i] is not None or key_counts[key] != 1:
            continue
        cand_key = None
        if key in extra and key not in claimed_keys:
            cand_key = key
        elif ("f" + key) in extra and ("f" + key) not in claimed_keys:
            cand_key = "f" + key
        if cand_key is not None:
            bare_candidates.setdefault(cand_key, []).append(i)
    for cand_key, idxs in bare_candidates.items():
        if len(idxs) == 1:
            matched[idxs[0]] = extra[cand_key]
            claimed_keys.add(cand_key)

    return matched


def _assign_frame_output_keys(frames, keys):
    """Assign globally collision-free per-row frame output identifiers shared by `frame_annotations`
    and `quality_annotations.flagged_frames_sample`.

    1. Explicit `name` values are reserved first across all rows (preserving exact download/manifest
       keys; duplicate explicit names get deterministic `#row<n>` suffixes).
    2. Unnamed rows receive their natural key (`<job>:<frame>` on multi-job collisions, `frame-XXXX`
       on duplicate jobless frame numbers, or bare `<frame>` otherwise), with a deterministic
       `#row<n>` disambiguator if that key collides with an already-reserved key.
    """
    n = len(frames)
    counts = Counter(keys)
    names = [
        f.get("name") if (isinstance(f.get("name"), str) and f.get("name")) else None
        for f in frames
    ]
    name_counts = Counter(nm for nm in names if nm)

    out = [None] * n
    used = set()

    # Pass 1a: reserve unique explicit names verbatim
    for i, nm in enumerate(names):
        if nm and name_counts[nm] == 1 and nm not in used:
            out[i] = nm
            used.add(nm)

    # Pass 1b: disambiguate duplicate explicit names deterministically
    for i, nm in enumerate(names):
        if nm and out[i] is None:
            cand = f"{nm}#row{i + 1}"
            suffix = 2
            while cand in used:
                cand = f"{nm}#row{i + 1}-{suffix}"
                suffix += 1
            out[i] = cand
            used.add(cand)

    # Pass 2: assign natural keys to unnamed rows without colliding with any reserved key
    for i, (frame, key) in enumerate(zip(frames, keys)):
        if out[i] is not None:
            continue
        job = frame.get("job")
        if isinstance(job, str) and job and counts[key] > 1:
            base = f"{job}:{key}"
        elif counts[key] > 1:
            base = f"frame-{i + 1:04d}"
        else:
            base = key
        cand = base
        if cand in used:
            cand = f"{base}#row{i + 1}"
            suffix = 2
            while cand in used:
                cand = f"{base}#row{i + 1}-{suffix}"
                suffix += 1
        out[i] = cand
        used.add(cand)

    return out


def _extract_quality_annotations(manifest_doc, frames):
    """Extract structured `hgamey/quality-annotations@1` dataset & per-frame summary.

    Merges inline per-frame fields strictly by row index and resolves top-level
    `frame_annotations` / `quality_flags` via order-invariant two-pass exclusive claiming so
    duplicate jobless frame numbers and reverse-ordered explicit names never cross-contaminate.
    Preserves explicit dataset-level `flagged_frames: 0` even when dataset-level `passed` is `False`.
    """
    top_qa = manifest_doc.get("quality_annotations")
    has_top = isinstance(top_qa, dict)
    ds_level = top_qa.get("dataset") if (has_top and isinstance(top_qa.get("dataset"), dict)) else (top_qa if has_top else {})
    extra = manifest_doc.get("frame_annotations") or manifest_doc.get("quality_flags")

    keys = [str(frame.get("frame", i + 1)) for i, frame in enumerate(frames)]
    resolved_notes = _resolve_top_level_frame_notes(extra, frames, keys)
    output_keys = _assign_frame_output_keys(frames, keys)

    annotated_frames = 0
    passed_frames = 0
    flagged_frames = 0
    flags_counts = Counter()
    failed_gates_counts = Counter()
    flagged_sample = []

    for entry, note, out_key in zip(frames, resolved_notes, output_keys):
        q_pass = entry.get("quality_pass")
        q_flags = _norm_str_list(entry.get("quality_flags"))
        q_gates = _norm_str_list(entry.get("quality_failed_gates"))
        raw_reason = entry.get("quality_reason_zh")
        q_reason = raw_reason.strip() if isinstance(raw_reason, str) and raw_reason.strip() else ""

        note_dict = note if isinstance(note, dict) else ({"quality_flags": note} if note is not None else {})
        note_pass = note_dict.get("quality_pass")
        note_flags = list(dict.fromkeys(
            _norm_str_list(note_dict.get("quality_flags")) + _norm_str_list(note_dict.get("flags"))
        ))
        note_gates = list(dict.fromkeys(
            _norm_str_list(note_dict.get("quality_failed_gates")) + _norm_str_list(note_dict.get("failed_gates"))
        ))
        note_reasons = list(dict.fromkeys(
            _norm_str_list(note_dict.get("quality_reason_zh")) + _norm_str_list(note_dict.get("reason_zh"))
        ))
        note_reason = "、".join(note_reasons)

        merged_flags = list(dict.fromkeys(q_flags + note_flags))
        merged_gates = list(dict.fromkeys(q_gates + note_gates))
        merged_reason = q_reason or note_reason

        has_signal = (
            (q_pass is not None) or (note_pass is not None)
            or bool(merged_flags or merged_gates or merged_reason)
        )
        if not has_signal:
            continue

        annotated_frames += 1
        is_flagged = (q_pass is False) or (note_pass is False) or bool(merged_flags or merged_gates or merged_reason)
        if not is_flagged:
            passed_frames += 1
        else:
            flagged_frames += 1
            for fl in merged_flags:
                flags_counts[fl] += 1
            for gt in merged_gates:
                failed_gates_counts[gt] += 1
            if len(flagged_sample) < 20:
                flagged_sample.append({
                    "frame": out_key,
                    "flags": merged_flags[:8],
                    "failed_gates": merged_gates[:8],
                    "reason_zh": merged_reason[:120],
                })

    # Reflect legacy dataset-level tags/flags/failed_gates when no per-frame entries were annotated.
    top_flags = _norm_str_list(ds_level.get("flags") if isinstance(ds_level, dict) else None)
    top_tags = _norm_str_list(ds_level.get("tags") if isinstance(ds_level, dict) else None)
    top_gates = _norm_str_list(ds_level.get("failed_gates") if isinstance(ds_level, dict) else None)
    if annotated_frames == 0 and has_top:
        for fl in dict.fromkeys(top_flags + top_tags):
            flags_counts[fl] += 1
        for gt in top_gates:
            failed_gates_counts[gt] += 1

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

    ds_passed = ds_level.get("passed") if (isinstance(ds_level, dict) and isinstance(ds_level.get("passed"), bool)) else None
    ds_verdict = ds_level.get("verdict") if (isinstance(ds_level, dict) and isinstance(ds_level.get("verdict"), str)) else None
    ds_summary = ds_level.get("summary_zh") if (isinstance(ds_level, dict) and isinstance(ds_level.get("summary_zh"), str)) else None
    ds_passed_frames = _safe_nonneg_int(ds_level.get("passed_frames") if isinstance(ds_level, dict) else 0)
    ds_flagged_frames = _safe_nonneg_int(ds_level.get("flagged_frames") if isinstance(ds_level, dict) else 0)

    return {
        "available": True,
        "schema": top_qa.get("schema") if (has_top and isinstance(top_qa.get("schema"), str)) else None,
        "policy": top_qa.get("policy") if (has_top and isinstance(top_qa.get("policy"), str)) else "annotate_no_drop",
        "passed": ds_passed,
        "verdict": ds_verdict,
        "summary_zh": ds_summary,
        "total_frames": len(frames),
        "annotated_frames": annotated_frames,
        "passed_frames": passed_frames if annotated_frames else ds_passed_frames,
        "flagged_frames": flagged_frames if annotated_frames else ds_flagged_frames,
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
    resolved_notes = _resolve_top_level_frame_notes(extra, frames, keys)
    output_keys = _assign_frame_output_keys(frames, keys)

    def labels(*values):
        result = {}
        for value in values:
            for word in value if isinstance(value, list) else [value]:
                if isinstance(word, str) and word.strip():
                    result[word.strip()] = None
        return list(result)

    for frame, note, out_key in zip(frames, resolved_notes, output_keys):
        data = note if isinstance(note, dict) else {"quality_flags": note}
        tags = labels(frame.get("quality_flags"), data.get("quality_flags"), data.get("flags"))
        gates = labels(frame.get("quality_failed_gates"), data.get("quality_failed_gates"), data.get("failed_gates"))
        reason = labels(frame.get("quality_reason_zh"), data.get("quality_reason_zh"), data.get("reason_zh"))
        if tags or gates or reason or frame.get("quality_pass") is False or data.get("quality_pass") is False:
            flags.append({"frame": out_key,
                          "flags": tags, "gates": gates, "reason": "、".join(reason)})
    return flags


def compute_specs(manifest_doc, qc_doc=None):
    """Compute full dataset specs purely from manifest JSON and optional release-qc JSON."""
    if not isinstance(manifest_doc, dict) or not isinstance(manifest_doc.get("frames"), list):
        raise ValueError("dataset manifest has no frames list")
    frames = [f for f in manifest_doc["frames"] if isinstance(f, dict)]

    tier_sizes = {}
    channel_info = {}
    std_frame_counts = {ch: 0 for ch in STANDARD_8_CHANNELS}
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
        frame_std_channels = set()
        for tier_name, channels in tiers.items():
            if not isinstance(channels, dict):
                continue
            for ch_name, item in channels.items():
                if not isinstance(item, dict):
                    continue
                total_files += 1
                b = item.get("bytes")
                if isinstance(b, int) and not isinstance(b, bool) and b >= 0:
                    total_bytes += b
                rb = (item.get("raw") or {}).get("bytes") if isinstance(item.get("raw"), dict) else None
                raw_bytes += rb if (isinstance(rb, int) and not isinstance(rb, bool) and rb >= 0) else (
                    b if (isinstance(b, int) and not isinstance(b, bool) and b >= 0) else 0
                )
                path = item.get("path") if isinstance(item.get("path"), str) else ""
                if path.startswith("archive:"):
                    archive_files += 1
                elif path.startswith("job:"):
                    job_files += 1

                if tier_name not in tier_sizes:
                    sz = item.get("size")
                    if isinstance(sz, list) and len(sz) == 2 and all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in sz):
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
                std_key, _, _ = _base_standard_channel(ch_name)
                if std_key is not None:
                    frame_std_channels.add(std_key)
        for ch_name in frame_channels:
            channel_info[ch_name]["frames"] += 1
        for std_key in frame_std_channels:
            std_frame_counts[std_key] += 1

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
            slot["frames"] = std_frame_counts[std_key]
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
    missing_channels = {}
    invalid_missing_channels = []
    if isinstance(raw_missing, dict):
        for k, v in raw_missing.items():
            if not isinstance(k, str) or not k.strip():
                continue
            key_clean = k.strip()
            if isinstance(v, str) and v.strip():
                missing_channels[key_clean] = v.strip()
            else:
                invalid_missing_channels.append(key_clean)
    # Keep `missing_channels` strictly faithful to explicit manifest declarations (zero backend fabrication).
    # Expose purely observational hints separately so UI copy never impersonates a manifest-declared reason.
    missing_channel_hints = {}
    has_gbuffer = all(standard_channels[c]["present"] for c in ("albedo", "normal", "material"))
    has_dyn_mask = "dynamic_mask" in channel_info
    has_legacy_ui = "ui" in channel_info
    if has_dyn_mask and not has_gbuffer:
        for ch in ("motion_vectors", "albedo", "normal", "material"):
            if not standard_channels[ch]["present"] and ch not in missing_channels:
                missing_channel_hints[ch] = "未见 G-Buffer 通道（清单含动体掩码）"
    if standard_channels["tonemapped"]["present"] and standard_channels["depth"]["present"] and has_gbuffer:
        if not standard_channels["lit_hdr"]["present"] and "lit_hdr" not in missing_channels:
            missing_channel_hints["lit_hdr"] = "清单未列线性光照通道"
    if (standard_channels["tonemapped"]["present"] and standard_channels["depth"]["present"]
            and (has_gbuffer or has_dyn_mask)
            and not standard_channels["ui_layer"]["present"] and not has_legacy_ui
            and "ui_layer" not in missing_channels):
        missing_channel_hints["ui_layer"] = "清单未列独立透明界面层"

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
    frame_annotations = _annotations(manifest_doc, frames)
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
        "invalid_missing_channels": invalid_missing_channels,
        "missing_channel_hints": missing_channel_hints,
        "frame_annotations": frame_annotations,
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
        self._mem_by_rid = {}
        self._no_manifest = set()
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

    def _cache_mem(self, rid, manifest_sha, qc_sha, specs):
        with self._guard:
            if len(self._mem) >= 512:
                self._mem.clear()
            if len(self._mem_by_rid) >= 2048:
                self._mem_by_rid.clear()
            self._mem[(rid, CACHE_VERSION, manifest_sha, qc_sha)] = specs
            self._mem_by_rid[rid] = (CACHE_VERSION, specs)
            self._no_manifest.discard(rid)

    def get(self, rid):
        rid = identifier(rid)
        rmani = self.results.manifest(rid)  # ensures 404 for unknown result_id
        sources = rmani.get("sources") if isinstance(rmani, dict) else None
        source_names = {s.get("name") for s in (sources or []) if isinstance(s, dict)}
        if MANIFEST_SOURCE not in source_names:
            with self._guard:
                if len(self._no_manifest) >= 2048:
                    self._no_manifest.clear()
                self._no_manifest.add(rid)
            return {"schema_version": 1, "result_id": rid, "has_manifest": False, "specs": None}
        manifest_sha = self._source_digest(rid, MANIFEST_SOURCE, MANIFEST_LIMIT)
        if manifest_sha is None:
            return {"schema_version": 1, "result_id": rid, "has_manifest": False, "specs": None}
        qc_sha = self._source_digest(rid, QC_SOURCE, QC_LIMIT) if QC_SOURCE in source_names else None
        key = (rid, CACHE_VERSION, manifest_sha, qc_sha)
        with self._guard:
            cached = self._mem.get(key)
        if cached is not None:
            with self._guard:
                self._mem_by_rid[rid] = (CACHE_VERSION, cached)
            return {"schema_version": 1, "result_id": rid, "has_manifest": True, "specs": cached}

        with self._db() as db:
            row = db.execute(
                "SELECT specs_json FROM dataset_specs_cache WHERE result_id=? AND cache_version=? AND manifest_sha256=? AND qc_sha256 IS ?",
                (rid, CACHE_VERSION, manifest_sha, qc_sha),
            ).fetchone()
        if row is not None:
            specs = json.loads(row["specs_json"])
            self._cache_mem(rid, manifest_sha, qc_sha, specs)
            return {"schema_version": 1, "result_id": rid, "has_manifest": True, "specs": specs}

        manifest_doc, m_sha = self._read_json_source(rid, MANIFEST_SOURCE, MANIFEST_LIMIT)
        if manifest_doc is None:
            return {"schema_version": 1, "result_id": rid, "has_manifest": False, "specs": None}
        qc_doc, q_sha = self._read_json_source(rid, QC_SOURCE, QC_LIMIT) if QC_SOURCE in source_names else (None, None)
        try:
            specs = compute_specs(manifest_doc, qc_doc)
        except (ValueError, TypeError, KeyError):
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
        self._cache_mem(rid, m_sha, q_sha, specs)
        return {"schema_version": 1, "result_id": rid, "has_manifest": True, "specs": specs}

    def all_datasets(self, result_ids=None):
        """Return computed specs for all registered datasets, reusing hot in-memory & SQLite cache
        with zero per-dataset DB/disk source opens once cached (results are immutable once registered)."""
        if result_ids is None:
            rids, cursor = [], None
            while True:
                query = {"datasets": ["1"], "limit": ["100"]}
                if cursor:
                    query["cursor"] = [cursor]
                page = self.results.list(query)
                for item in page["items"]:
                    rids.append(item["result_id"])
                cursor = page.get("next_cursor")
                if not cursor:
                    break
        else:
            rids = list(dict.fromkeys(result_ids))

        items = {}
        missing = []
        with self._guard:
            for rid in rids:
                hit = self._mem_by_rid.get(rid)
                if hit is not None and hit[0] == CACHE_VERSION:
                    items[rid] = hit[1]
                elif rid not in self._no_manifest:
                    missing.append(rid)

        if missing:
            still_missing = []
            # Batch-load cached v4 rows from SQLite in chunks (registered results are immutable).
            cached_rows = {}
            with self._db() as db:
                for start in range(0, len(missing), 400):
                    chunk = missing[start:start + 400]
                    ph = ",".join("?" for _ in chunk)
                    rows = db.execute(
                        f"SELECT result_id, manifest_sha256, qc_sha256, specs_json "
                        f"FROM dataset_specs_cache WHERE cache_version=? AND result_id IN ({ph})",
                        (CACHE_VERSION, *chunk),
                    ).fetchall()
                    for row in rows:
                        cached_rows[row["result_id"]] = row
            for rid in missing:
                row = cached_rows.get(rid)
                if row is not None:
                    try:
                        specs = json.loads(row["specs_json"])
                        self._cache_mem(rid, row["manifest_sha256"], row["qc_sha256"], specs)
                        items[rid] = specs
                        continue
                    except ValueError:
                        pass
                still_missing.append(rid)

            for rid in still_missing:
                try:
                    res = self.get(rid)
                    if res["has_manifest"] and res["specs"] is not None:
                        items[rid] = res["specs"]
                except (ResultError, OSError, ValueError, TypeError, KeyError):
                    continue

        return {"schema_version": 1, "items": items}
