"""Four-level Complete Tree projection for `/dash/api/datasets/tree`.

Hierarchy (top to bottom):
  1. OS / Platform (distinguishing OpenHarmony 7.1, HarmonyOS 4.3, and Android OS flavors/versions)
  2. Game (human-readable name from `dataset_catalog.game_names()`)
  3. Dataset Modality / Type (stereo, no-MSAA, character/skin, combat VFX, burst sequence, general)
  4. 8 Standard Channels (tonemapped / lit_hdr / depth / motion_vectors / albedo / normal / material / ui_layer)

All classification is derived purely from generic device/dataset metadata and digest-cached specs;
no private dataset IDs, serial numbers, or credentials are hardcoded here.
"""
from __future__ import annotations

import os
import re

import dataset_catalog
import dataset_specs
import fleet_health

STANDARD_8_CHANNELS = dataset_specs.STANDARD_8_CHANNELS
CHANNEL_LABELS = dataset_specs.CHANNEL_LABELS
CHANNEL_NOTES_ZH = dataset_specs.CHANNEL_NOTES_ZH

# Plain-language <=20-char notes for common games (keyed by canonical display name).
GAME_NOTES_ZH = {
    "原神": "Unity 延迟渲染，支持多档与 8 通道基准",
    "异环": "UE5 延迟/TBDR，含皮肤材质 ID 与 MV 动体掩码",
    "洛克王国": "UE4 前向管线，无 G-Buffer，改配 75 骨动体掩码",
    "Megacity": "Unity 高密度城市场景压测载体",
    "终末地": "Unity 3D 动作场景样本",
}

MODALITY_META = {
    "stereo": ("双目立体", "同帧 0.00ms 左右眼双视角配对"),
    "no_msaa": ("1× 无 MSAA", "关闭多重采样抗锯齿的对比专项集"),
    "character_skin": ("角色与皮肤特写", "聚焦皮肤/眼球/头发材质 ID 细节"),
    "combat_vfx": ("战斗特效", "高速动作与技能特效，验证无残影"),
    "burst": ("连续帧连拍", "单向运镜长连续序列，保持时序完整"),
    "general": ("通用场景集", "标准多档场景采集与质检样本"),
}

OS_NOTES_ZH = {
    "openharmony-7.1": "纯血鸿蒙 GLES 3.2，深度已统一 Reverse-Z",
    "harmonyos-4.3": "鸿蒙 4.3 显式延迟，支持 Vulkan 多通道",
    "android": "Android 通用采集管线（Vulkan / GLES 多通道，机型与版本见明细）",
    "desktop-linux": "桌面 Linux GPU 参照验证环境",
}

_ANDROID_VER_RE = re.compile(r"android\s*(\d+)", re.I)


def classify_os(device_label="", *, os_str=None, brand=None, model=None, platform=None, transport=None):
    """Classify a device or dataset's `labels.device` into pipeline-distinct OS buckets."""
    dev = str(device_label or "").strip()
    os_text = str(os_str or "").strip()
    brand_text = str(brand or "").strip()
    model_text = str(model or "").strip()
    plat = str(platform or "").strip().lower()
    trans = str(transport or "").strip().lower()
    blob = " ".join(p for p in (dev, os_text, brand_text, model_text, plat) if p)
    low = blob.lower()

    if trans == "hdc" or "openharmony" in low or "hm71" in low or "hm 7.1" in low or "lmr-al10" in low or "mate 70" in low:
        key, label, detail, family = "openharmony-7.1", "纯血鸿蒙 7.1 (OpenHarmony 7.1)", "纯血鸿蒙 7.1 (OpenHarmony 7.1)", "openharmony"
    elif "harmonyos 4.3" in low or "hm43" in low or "hm 4.3" in low or "lmr-al00" in low or "lmr_al00" in low or ("huawei" in low and "android 12" in low):
        key, label, detail, family = "harmonyos-4.3", "鸿蒙 4.3 (HarmonyOS 4.3)", "鸿蒙 4.3 (HarmonyOS 4.3)", "harmonyos"
    elif "rtx " in low or "nvidia" in low or "linux" in low:
        key, label, detail, family = "desktop-linux", "Linux 桌面 GPU", "Linux 桌面 GPU", "desktop"
    else:
        m_ver = _ANDROID_VER_RE.search(blob)
        ver = m_ver.group(1) if m_ver else ""
        key, label, family = "android", "Android", "android"
        detail = os_text or (f"Android {ver}" if ver else "Android")

    return {
        "os_key": key,
        "os_label": label,
        "os_detail": detail,
        "os_family": family,
        "note_zh": OS_NOTES_ZH.get(key, "真机多档采集平台"),
    }


def classify_modality(item, specs):
    """Derive dataset modality purely from specs and generic metadata keywords."""
    rid = str(item.get("result_id") or "").lower()
    ds = item.get("dataset") or {}
    text = " ".join(
        str(ds.get(k) or "") for k in ("name", "purpose", "capture_method")
    ).lower() + " " + rid
    cov = (specs or {}).get("standard_coverage") or {}
    if cov.get("is_stereo") or "stereo" in rid or "双目" in text or "立体" in text:
        key = "stereo"
    elif "nomsaa" in rid or "no-msaa" in rid or "无 msaa" in text or "无msaa" in text or "1x" in rid:
        key = "no_msaa"
    elif "charmenu" in rid or "skin" in rid or "皮肤" in text or "角色菜单" in text:
        key = "character_skin"
    elif "combat" in rid or "battle" in rid or "vfx" in rid or "战斗" in text:
        key = "combat_vfx"
    elif ((specs or {}).get("segments") or {}).get("is_sequence") or "burst" in rid or "连拍" in text:
        key = "burst"
    else:
        key = "general"
    label, note = MODALITY_META[key]
    return {"modality_key": key, "modality_label": label, "note_zh": note}


def _normalize_game(game_id, names_map):
    raw = str(game_id or "").strip()
    if not raw:
        return "unknown", "未标注游戏", "暂未标注具体游戏标识"
    display = names_map.get(raw) or names_map.get(raw.lower()) or raw
    # Collapse alias game_ids sharing the same canonical display name (e.g. genshin & com.miHoYo.Yuanshen -> 原神)
    key = {
        "原神": "genshin",
        "异环": "yh",
        "洛克王国": "roco",
        "Megacity": "megacity",
        "终末地": "endfield",
        "星穹铁道": "hkrpg",
        "绝区零": "zzz",
        "王者荣耀": "sgame",
        "和平精英": "pubgm",
    }.get(display, re.sub(r"[^a-z0-9_.-]+", "_", raw.lower()).strip("_") or "other")
    return key, display, GAME_NOTES_ZH.get(display, "商业游戏多档实机数据")


def _status_bucket(audit_status, manifest_matches):
    raw = str(audit_status or "pending_redteam").strip() or "pending_redteam"
    if raw == "approved" and manifest_matches is False:
        return "stale"
    if raw in ("vetoed", "quarantined"):
        return "vetoed"
    if raw == "approved":
        return "approved"
    if raw == "pending_vlm":
        return "pending_vlm"
    return "pending_redteam"


def _leaf_channel_state(ch_info):
    if not isinstance(ch_info, dict):
        return "missing"
    cov = ch_info.get("coverage_state")
    if cov in ("full", "partial", "missing"):
        return cov
    if ch_info.get("all_frames") is True:
        return "full"
    if ch_info.get("present"):
        tf = ch_info.get("total_frames")
        fr = ch_info.get("frames")
        if isinstance(tf, int) and not isinstance(tf, bool) and tf > 0 and isinstance(fr, int) and not isinstance(fr, bool):
            return "full" if fr >= tf else "partial"
        return "full"
    return "missing"


_NON_WORD_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_EDGE_PUNCT_RE = re.compile(r"^[\s\W_]+|[\s\W_]+$", re.UNICODE)
_PLACEHOLDER_EXACT_RE = re.compile(
    r"^(?:无|暂无|待定|待核|待补充|待补录|原因待补录|未知|原因未知|原因不明|无原因|无说明|未说明|未提供|未记录"
    r"|缺少原因|缺失原因|原因缺失|缺原因|未提供原因|未记录原因|未说明原因|原因未提供|原因未记录|原因未说明"
    r"|n/?a|none|null|unknown|todo|tbd|missing|not\s+provided|no\s+reason)$",
    re.I | re.UNICODE,
)
_DEFECT_MISSING_RE = re.compile(
    r"(?:原因待补录|待补录|待补充|待定|待核|缺少原因|缺失原因|原因缺失|缺原因|原因未知|原因不明|无原因|无说明"
    r"|未提供原因|未记录原因|未说明原因|原因未提供|原因未记录|原因未说明"
    r"|缺失|丢失|损坏|丢帧|黑屏|失败|错误|异常|截断|崩溃|漏导|漏采"
    r"|\bn/?a\b|\bnone\b|\bnull\b|\bunknown\b|\btodo\b|\btbd\b|\bmissing\b|\blost\b|\bdrop(?:ped)?\b"
    r"|defect|corrupt|broken|error|failed)",
    re.I,
)


def _is_valid_missing_reason(reason):
    """True only when a manifest-declared missing-channel reason is a substantive technical explanation."""
    txt = str(reason or "").strip()
    if not txt:
        return False
    core = _EDGE_PUNCT_RE.sub("", txt)
    if not core or _PLACEHOLDER_EXACT_RE.match(core):
        return False
    if len(_NON_WORD_RE.sub("", core)) < 2:
        return False
    if _DEFECT_MISSING_RE.search(txt):
        return False
    return True


def _evaluate_channel_contract(game_key, std_ch, std_cov, missing_ch, frames, *, invalid_missing_ch=None):
    """Strictly evaluate core channel compliance vs `#144` optional-channel note completeness (zero fabrication).

    Returns `{"met": True | False | None, "required": [...], "profile_zh": "...", "missing_notes_complete": True | False | None}`.
    - Known game pipelines are matched strictly by `game_key` (`genshin` / `yh` / `roco`) and can NEVER
      be downgraded by auxiliary channels like `dynamic_mask`.
    - Unknown game pipelines always stay `{"met": None, "required": [], "profile_zh": "管线待核", "missing_notes_complete": None}`.
    - `met` is `True` only when `frames > 0`, every required core channel has `coverage_state == "full"`,
      no non-required standard channel is `"partial"` (half-present frames), and any explicitly declared
      entry in `missing_channels` carries a substantive non-placeholder, non-defect explanation.
      Legacy pre-`#144` manifests with `missing_channels == {}` are not penalized on `met` when all core
      required channels are `full`, and are transparently distinguished via `missing_notes_complete = False`.
    - `missing_notes_complete` is `True` only when every missing non-required standard channel carries an
      explicit, substantive explanation in `missing_channels`.
    """
    if game_key == "genshin":
        required = ["tonemapped", "depth", "motion_vectors", "albedo", "normal", "material"]
        profile_zh = "Unity 延迟渲染 · 6 核心通道"
    elif game_key == "yh":
        required = ["tonemapped", "lit_hdr", "depth", "motion_vectors", "albedo", "normal", "material"]
        profile_zh = "UE5 延迟渲染 Vulkan · 7 核心通道"
    elif game_key == "roco":
        required = ["tonemapped", "lit_hdr", "depth"]
        profile_zh = "UE4 前向渲染 · 3 核心通道"
    else:
        return {"met": None, "required": [], "profile_zh": "管线待核", "missing_notes_complete": None}

    req_set = set(required)
    missing_map = missing_ch if isinstance(missing_ch, dict) else {}
    # Validate EVERY explicitly declared `missing_channels` entry first — regardless of whether the channel
    # is present, required, or optional — so explicit empty/placeholder/defect claims always fail `met`.
    has_invalid_explicit_note = bool(invalid_missing_ch) or any(
        not _is_valid_missing_reason(v) for v in missing_map.values()
    )
    notes_complete = not has_invalid_explicit_note
    has_partial_optional = False
    for ch in STANDARD_8_CHANNELS:
        if ch in req_set:
            continue
        st = _leaf_channel_state((std_ch or {}).get(ch))
        if st == "full":
            continue
        if st == "partial":
            has_partial_optional = True
            notes_complete = False
            continue
        if ch not in missing_map or not _is_valid_missing_reason(missing_map.get(ch)):
            notes_complete = False

    if int(frames or 0) <= 0:
        return {"met": False, "required": required, "profile_zh": profile_zh, "missing_notes_complete": False}

    for ch in required:
        if _leaf_channel_state((std_ch or {}).get(ch)) != "full":
            return {"met": False, "required": required, "profile_zh": profile_zh, "missing_notes_complete": False}

    if has_partial_optional or has_invalid_explicit_note:
        return {"met": False, "required": required, "profile_zh": profile_zh, "missing_notes_complete": False}

    return {
        "met": True,
        "required": required,
        "profile_zh": profile_zh,
        "missing_notes_complete": notes_complete,
    }


def _rollup_empty():
    return {
        "total_sets": 0,
        "approved_sets": 0,
        "flagged_sets": 0,
        "vetoed_sets": 0,
        "pending_sets": 0,
        "total_frames": 0,
        "approved_frames": 0,
        "contract_met_sets": 0,
        "contract_evaluated_sets": 0,
        "notes_complete_sets": 0,
        "channel_present_sets": {ch: 0 for ch in STANDARD_8_CHANNELS},
        "channel_full_sets": {ch: 0 for ch in STANDARD_8_CHANNELS},
        "channel_partial_sets": {ch: 0 for ch in STANDARD_8_CHANNELS},
    }


def _add_leaf_to_rollup(rollup, leaf):
    rollup["total_sets"] += 1
    rollup["total_frames"] += int(leaf.get("frames") or 0)
    st = leaf["status_bucket"]
    if st == "approved":
        rollup["approved_sets"] += 1
        rollup["approved_frames"] += int(leaf.get("frames") or 0)
    elif st in ("vetoed", "stale"):
        rollup["vetoed_sets"] += 1
    else:
        rollup["pending_sets"] += 1
    cc = leaf.get("channel_contract") or {}
    if cc.get("met") is not None:
        rollup["contract_evaluated_sets"] += 1
        if cc.get("met") is True:
            rollup["contract_met_sets"] += 1
        if cc.get("missing_notes_complete") is True:
            rollup["notes_complete_sets"] += 1
    qa = leaf.get("quality_annotations") or {}
    has_qa_issue = (
        int(qa.get("flagged_frames") or 0) > 0
        or qa.get("passed") is False
        or bool(qa.get("failed_gates_counts"))
        or bool(qa.get("flags_counts"))
    )
    if has_qa_issue or st in ("vetoed", "stale"):
        rollup["flagged_sets"] += 1
    std = leaf.get("standard_channels") or {}
    for ch in STANDARD_8_CHANNELS:
        ch_state = _leaf_channel_state(std.get(ch))
        if ch_state == "full":
            rollup["channel_present_sets"][ch] += 1
            rollup["channel_full_sets"][ch] += 1
        elif ch_state == "partial":
            rollup["channel_present_sets"][ch] += 1
            rollup["channel_partial_sets"][ch] += 1


def _finalize_rollup(rollup):
    total = rollup["total_sets"]
    if total == 0:
        state = "empty"
    elif rollup["approved_sets"] > 0 and rollup["vetoed_sets"] == 0 and rollup["flagged_sets"] == 0:
        state = "complete"
    elif rollup["approved_sets"] > 0:
        state = "partial"
    else:
        state = "flagged"
    covered_ch = sum(1 for ch in STANDARD_8_CHANNELS if rollup["channel_present_sets"][ch] > 0)
    full_ch = sum(1 for ch in STANDARD_8_CHANNELS if total > 0 and rollup["channel_full_sets"][ch] == total)
    return {
        **rollup,
        "standard_channels_covered": covered_ch,
        "standard_channels_full": full_ch,
        "standard_channels_total": len(STANDARD_8_CHANNELS),
        "status_summary": state,
    }


_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_LEAD_OS_API_RE = re.compile(
    r"^(?:纯血鸿蒙\s*7\.1|OpenHarmony\s*7\.1|鸿蒙\s*4\.3|HarmonyOS\s*4\.3|Android\s*\d*|GLES(?:\s*3\.2)?|Vulkan|VK)[\s·:：/-]*",
    re.I,
)
_TRAIL_BOILERPLATE_RE = re.compile(
    r"\s*(?:CSM\s*4096.*|\d+\s*帧.*|\d+\s*通道.*|四档.*|4\s*档.*|连续.*|摇镜.*|自由跑动.*|无缝.*|高多样性.*|精简集.*|配对集.*|v\d+\b.*)$",
    re.I,
)


def _extract_scene_snippet(name, game_name=""):
    """Extract a concise factual scene phrase directly from a dataset's registered `name`."""
    s = str(name or "").strip()
    if not s:
        return ""
    s = _PAREN_RE.sub("", s).strip()
    for _ in range(3):
        prev = s
        s = _LEAD_OS_API_RE.sub("", s).strip()
        if game_name:
            s = re.sub(r"^" + re.escape(game_name) + r"(?:：世界|[:：\s·/-]*)", "", s).strip()
        if s == prev:
            break
    s = _TRAIL_BOILERPLATE_RE.sub("", s).strip(" ·-—:：、，,")
    if len(s) > 14:
        for sep in ("与", "、", "，"):
            head = s.split(sep, 1)[0].strip()
            if 4 <= len(head) <= 14:
                s = head
                break
    if len(s) > 16:
        s = s[:15] + "…"
    return s


def _strip_group_prefix(snippets):
    """Strip a shared leading prefix common to >=3 distinct snippets (e.g. a shared city/zone prefix)."""
    if len(snippets) < 3:
        return snippets
    prefix = os.path.commonprefix(snippets).strip()
    if len(prefix) < 2 or any(len(sn) - len(prefix) < 3 for sn in snippets):
        return snippets
    # Only strip when prefix ends cleanly (non-ASCII char or space/separator) so English words aren't sliced mid-word.
    if prefix[-1].isascii() and prefix[-1].isalnum():
        return snippets
    trimmed = [sn[len(prefix):].lstrip(" ·-—:：") for sn in snippets]
    return trimmed if all(len(t) >= 2 for t in trimmed) else snippets


_BATCH_SUFFIX_RE = re.compile(
    r"(?:[\s·_#-]+(?:batch|run|part|set|pass|trial|wave|iter|round|v)\s*\d+|[\s·_#-]+\d+)\Z",
    re.I,
)


def _names_differ_only_by_batch(snippets):
    """True when distinct snippets collapse to the same base label once batch/version numbers are stripped."""
    if len(snippets) < 2:
        return True
    bases = {(_BATCH_SUFFIX_RE.sub("", sn).strip(" ·-—:：_") or sn).lower() for sn in snippets}
    return len(bases) <= 1


def _build_variants_summary(leaves, game_name=""):
    """Build a purely factual summary explaining what differs across multiple sets in one modality."""
    total = len(leaves)
    if total == 0:
        return None
    approved = [lf for lf in leaves if lf.get("status_bucket") == "approved"]
    # Always compute counts and ranges over the full modality cohort (never mix total_sets with a 1-set subset);
    # order approved sets first so representative examples highlight approved deliveries first.
    ordered = approved + [lf for lf in leaves if lf.get("status_bucket") != "approved"]
    raw_snips = []
    seen_snips = set()
    for lf in ordered:
        sn = _extract_scene_snippet(lf.get("name"), game_name)
        if sn and sn not in seen_snips:
            seen_snips.add(sn)
            raw_snips.append(sn)
    snips = _strip_group_prefix(raw_snips)
    frames_vals = [int(lf.get("frames") or 0) for lf in ordered if int(lf.get("frames") or 0) > 0]
    fmin = min(frames_vals) if frames_vals else 0
    fmax = max(frames_vals) if frames_vals else 0
    devices = sorted({str(lf.get("device") or "").strip() for lf in ordered if str(lf.get("device") or "").strip()})
    ch_counts = sorted({
        int((lf.get("standard_coverage") or {}).get("present") or 0)
        for lf in ordered
        if lf.get("standard_coverage") is not None
    })

    diff_zh = None
    if total >= 2:
        parts = []
        distinct_topics = len(snips) >= 2 and not _names_differ_only_by_batch(snips)
        if distinct_topics:
            sample_txt = "、".join(snips[:3])
            more = " 等" if len(snips) > 3 else ""
            if len(ch_counts) > 1 or len(devices) > 1:
                parts.append(f"含 {sample_txt}{more}，涵盖不同条目与配置")
            else:
                parts.append(f"含 {sample_txt}{more}（共 {total} 套）")
        elif len(snips) >= 2:
            sample_txt = "、".join(snips[:3])
            suffix = " 等" if len(snips) > 3 else ""
            parts.append(f"共 {total} 个批次（{sample_txt}{suffix}）")
        elif len(ch_counts) > 1:
            parts.append(f"共 {total} 套，通道数涵盖 {'/'.join(str(c) for c in ch_counts)} 通道")
        elif len(devices) > 1:
            parts.append(f"共 {total} 套，覆盖 {len(devices)} 类机型")
        else:
            parts.append(f"共 {total} 个独立批次")
        if fmin and fmax:
            parts.append(f"单套 {fmin}–{fmax} 帧" if fmin != fmax else f"单套 {fmin} 帧")
        if len(devices) > 1 and (distinct_topics or len(snips) >= 2):
            parts.append(f"覆盖 {len(devices)} 类机型")
        if 0 < len(approved) < total:
            parts.append(f"其中已三签 {len(approved)}/{total} 套")
        diff_zh = " · ".join(parts)

    return {
        "total_sets": total,
        "approved_sets": len(approved),
        "distinct_scenes_sample": snips[:5],
        "frames_min": fmin,
        "frames_max": fmax,
        "distinct_devices": devices,
        "channel_counts": ch_counts,
        "difference_summary_zh": diff_zh,
    }


def _channel_nodes_from_leaves(leaves):
    out = []
    total = len(leaves)
    for ch in STANDARD_8_CHANNELS:
        present_sets = 0
        full_sets = 0
        partial_sets = 0
        reasons = []
        seen_reasons = set()
        for leaf in leaves:
            ch_info = (leaf.get("standard_channels") or {}).get(ch) or {}
            cov = _leaf_channel_state(ch_info)
            if cov == "full":
                present_sets += 1
                full_sets += 1
            elif cov == "partial":
                present_sets += 1
                partial_sets += 1
                r = (leaf.get("missing_channels") or {}).get(ch)
                if not r:
                    fr = ch_info.get("frames")
                    tf = ch_info.get("total_frames") or leaf.get("frames")
                    if isinstance(fr, int) and isinstance(tf, int) and tf > 0:
                        r = f"仅 {fr}/{tf} 帧包含该通道"
                if r and r not in seen_reasons:
                    seen_reasons.add(r)
                    reasons.append(r)
            else:
                r = (leaf.get("missing_channels") or {}).get(ch)
                if r and r not in seen_reasons:
                    seen_reasons.add(r)
                    reasons.append(r)
        if total == 0:
            state = "empty"
        elif full_sets == total:
            state = "complete"
        elif present_sets > 0:
            state = "partial"
        else:
            state = "missing"
        out.append({
            "channel": ch,
            "label": CHANNEL_LABELS.get(ch, ch),
            "note_zh": CHANNEL_NOTES_ZH.get(ch, ""),
            "status": state,
            "present_sets": present_sets,
            "full_sets": full_sets,
            "partial_sets": partial_sets,
            "total_sets": total,
            "missing_reasons": reasons[:3],
        })
    return out


def _empty_branch_reason(os_entry, game_name, filtered_counts=None):
    """Factual empty-branch explanation grounded strictly in live registry/fleet facts (no guessing)."""
    fc = filtered_counts or {}
    if fc.get("raw_only", 0) > 0:
        n = fc["raw_only"]
        return (
            "filtered_raw_only",
            f"中心库已登记 {n} 套该系统「{game_name}」待审原始集，当前默认视图已筛除（传 include_raw=1 可查看）",
        )
    if fc.get("superseded_only", 0) > 0:
        n = fc["superseded_only"]
        return (
            "filtered_superseded_only",
            f"中心库仅有 {n} 套该系统「{game_name}」已被替代的历史版本，默认视图已筛除（传 include_superseded=1 可查看）",
        )
    if fc.get("superseded_and_raw", 0) > 0:
        n = fc["superseded_and_raw"]
        return (
            "filtered_superseded_and_raw",
            f"中心库仅有 {n} 套该系统「{game_name}」已被替代的待审原始集，默认视图已筛除（需同时传 include_superseded=1 与 include_raw=1 可查看）",
        )
    devices = os_entry.get("devices") or []
    online = [d for d in devices if d.get("online") is True]
    offline = [d for d in devices if d.get("online") is False]
    unknown = [d for d in devices if d.get("online") is None]
    if online:
        return "no_registered_dataset", f"中心库未登记该系统「{game_name}」数据集（当前在线真机 {len(online)} 台）"
    if offline:
        return "device_offline", f"中心库未登记该系统「{game_name}」数据集（已登记真机当前离线或未授权）"
    if unknown:
        return "device_state_unknown", f"中心库未登记该系统「{game_name}」数据集（已登记真机在线状态未知）"
    return "no_registered_dataset", f"中心库未登记该系统「{game_name}」数据集"


def build_dataset_tree(
    result_items,
    specs_by_id,
    signoff_map,
    *,
    fleet_devices=None,
    game_names_map=None,
    include_superseded=False,
    include_raw=False,
):
    """Build the 4-level Complete Tree (`OS -> Game -> Modality -> 8 Standard Channels`)."""
    names_map = game_names_map if game_names_map is not None else dataset_catalog.game_names()
    specs_map = specs_by_id or {}
    smap = signoff_map or {}

    # 1. Index live fleet devices by OS bucket (without leaking internal tokens/IPs).
    os_registry = {}
    for dev in fleet_devices or []:
        obs = dev.get("observation") or {}
        info = classify_os(
            dev.get("model") or obs.get("model") or "",
            os_str=dev.get("os") or obs.get("os"),
            brand=obs.get("brand"),
            model=dev.get("model") or obs.get("model"),
            platform=dev.get("platform") or obs.get("platform"),
            transport=dev.get("transport") or obs.get("transport"),
        )
        bucket = os_registry.setdefault(info["os_key"], {**info, "os_detail": info["os_label"], "devices": []})
        raw_online = dev.get("online")
        raw_state = str(dev.get("state") or "").strip().lower()
        if raw_online is not None:
            online_flag = bool(raw_online)
        elif raw_state == "device":
            online_flag = True
        elif raw_state in ("offline", "unauthorized", "disconnected", "missing", "absent"):
            online_flag = False
        else:
            online_flag = None
        mdl_str = dev.get("model") or obs.get("model") or "未知机型"
        hw = fleet_health.describe_device_model(mdl_str)
        bucket["devices"].append({
            "model": mdl_str,
            **({"market_name": hw["market_name"], "soc": hw["soc"], "gpu": hw["gpu"],
                "display_model": hw["display_model"]} if hw else {}),
            "brand": obs.get("brand"),
            "os": dev.get("os") or obs.get("os") or info["os_label"],
            "transport": dev.get("transport") or obs.get("transport") or "adb",
            "online": online_flag,
            "state": dev.get("state") or "unknown",
        })

    # 2. Enrich dataset leaves and attach to OS / Game / Modality buckets.
    leaves_by_path = {}  # (os_key, game_key, mod_key) -> [leaf]
    games_catalog = {}   # game_key -> {game_key, game_name, note_zh, total_sets}
    device_os_lookup = {}
    for dev in fleet_devices or []:
        obs = dev.get("observation") or {}
        mdl = str(dev.get("model") or obs.get("model") or "").strip().lower()
        if mdl:
            device_os_lookup[mdl] = classify_os(
                mdl,
                os_str=dev.get("os") or obs.get("os"),
                brand=obs.get("brand"),
                model=mdl,
                platform=dev.get("platform") or obs.get("platform"),
                transport=dev.get("transport") or obs.get("transport"),
            )

    all_leaves = []
    filtered_by_os_game = {}  # (os_key, game_key) -> {"raw_only": int, "superseded": int}
    for item in result_items or []:
        if not item.get("dataset"):
            continue
        rid = item["result_id"]
        specs = specs_map.get(rid) or {}
        labels = item.get("labels") or {}
        dev_label = labels.get("device") or ""
        os_info = None
        dl_low = dev_label.lower()
        for mdl_key, matched in device_os_lookup.items():
            if mdl_key and mdl_key in dl_low:
                os_info = matched
                break
        if os_info is None:
            os_info = classify_os(dev_label)
        game_key, game_name, game_note = _normalize_game(labels.get("game_id"), names_map)

        is_superseded = bool(item.get("superseded_by") or item.get("superseded"))
        is_compact = bool((specs.get("storage") or {}).get("is_compact")) or rid.endswith("-compact")
        s_raw = (smap.get(rid) or {}).get("audit_status") or item.get("audit_status")
        filtered_by_sup = (not include_superseded) and is_superseded
        # Keep non-compact items only if they are explicitly approved or vetoed so nothing disappears silently.
        filtered_by_raw = (not include_raw) and (not is_compact) and (s_raw not in ("approved", "vetoed", "quarantined"))
        if filtered_by_sup or filtered_by_raw:
            fc = filtered_by_os_game.setdefault(
                (os_info["os_key"], game_key),
                {"raw_only": 0, "superseded_only": 0, "superseded_and_raw": 0},
            )
            if filtered_by_sup and filtered_by_raw:
                fc["superseded_and_raw"] += 1
            elif filtered_by_raw:
                fc["raw_only"] += 1
            else:
                fc["superseded_only"] += 1
            continue

        os_registry.setdefault(os_info["os_key"], {**os_info, "os_detail": os_info["os_label"], "devices": []})

        gcat = games_catalog.setdefault(game_key, {
            "game_key": game_key, "game_name": game_name, "note_zh": game_note, "total_sets": 0,
        })
        gcat["total_sets"] += 1

        mod_info = classify_modality(item, specs)
        sinfo = smap.get(rid) or {}
        audit_status = sinfo.get("audit_status") or item.get("audit_status") or "pending_redteam"
        manifest_matches = sinfo.get("manifest_matches") if "manifest_matches" in sinfo else item.get("manifest_matches")
        rej = dataset_catalog.rejection_fields({
            "audit_status": audit_status,
            "manifest_matches": manifest_matches,
            "gate_verdicts": sinfo.get("gate_verdicts") or {},
            "note": sinfo.get("note") or item.get("signoff_note"),
        })
        ds = item.get("dataset") or {}
        frames = int(specs.get("frames") or ds.get("frames") or 0)
        size_bytes = int(((specs.get("storage") or {}).get("size_bytes")) or ds.get("size_bytes") or 0)

        std_ch = specs.get("standard_channels") or {
            ch: {"present": False, "frames": 0, "aliases": [], "label": CHANNEL_LABELS.get(ch, ch), "note_zh": CHANNEL_NOTES_ZH.get(ch, "")}
            for ch in STANDARD_8_CHANNELS
        }
        std_cov = specs.get("standard_coverage") or {
            "present": sum(1 for ch in STANDARD_8_CHANNELS if (std_ch.get(ch) or {}).get("present")),
            "total": len(STANDARD_8_CHANNELS),
            "missing": [ch for ch in STANDARD_8_CHANNELS if not (std_ch.get(ch) or {}).get("present")],
            "is_stereo": False,
            "has_rgb_sidecar": False,
            "extra_channels": [],
        }
        missing_ch = specs.get("missing_channels") or {}
        invalid_missing_ch = specs.get("invalid_missing_channels") or []
        qa = specs.get("quality_annotations") or {"available": False, "flagged_frames": 0}

        hw_leaf = fleet_health.describe_device_model(dev_label)
        channel_contract = _evaluate_channel_contract(
            game_key, std_ch, std_cov, missing_ch, frames, invalid_missing_ch=invalid_missing_ch
        )
        leaf = {
            "result_id": rid,
            "name": ds.get("name") or rid,
            "version": ds.get("version"),
            "purpose": ds.get("purpose"),
            "device": dev_label or None,
            **({"market_name": hw_leaf["market_name"], "soc": hw_leaf["soc"], "gpu": hw_leaf["gpu"],
                "display_model": hw_leaf["display_model"]} if hw_leaf else {}),
            "os_key": os_info["os_key"],
            "os_label": os_info["os_label"],
            "os_detail": os_info["os_detail"],
            "os_family": os_info["os_family"],
            "game_key": game_key,
            "game_name": game_name,
            "modality_key": mod_info["modality_key"],
            "modality_label": mod_info["modality_label"],
            "audit_status": audit_status,
            "status_bucket": _status_bucket(audit_status, manifest_matches),
            "manifest_matches": manifest_matches,
            "failed_gates": rej.get("failed_gates") or [],
            **({"reject_reason": rej["reject_reason"]} if "reject_reason" in rej else {}),
            "frames": frames,
            "size_bytes": size_bytes,
            "is_compact": is_compact,
            "tiers": specs.get("tiers") or [],
            "standard_channels": std_ch,
            "standard_coverage": std_cov,
            "channel_contract": channel_contract,
            "missing_channels": missing_ch,
            "quality_annotations": qa,
            "native_preview_list_url": f"/dash/api/results/{rid}/download?list=1",
        }
        leaves_by_path.setdefault((os_info["os_key"], game_key, mod_info["modality_key"]), []).append(leaf)
        all_leaves.append(leaf)

    # 3. Choose primary games included in the Complete Tree across all active OS branches
    # (games with >= 1 dataset, prioritizing the most populated games first).
    ordered_games = sorted(games_catalog.values(), key=lambda g: (-g["total_sets"], g["game_name"]))
    primary_game_keys = [g["game_key"] for g in ordered_games if g["total_sets"] >= 2] or [g["game_key"] for g in ordered_games]

    # 4. Assemble the 4-level Complete Tree: OS -> Game -> Modality -> 8 Standard Channels.
    os_nodes = []
    global_rollup = _rollup_empty()
    for leaf in all_leaves:
        _add_leaf_to_rollup(global_rollup, leaf)

    # Order OS buckets by distinct capture pipelines: OpenHarmony 7.1 -> HarmonyOS 4.3 -> Android -> Desktop.
    os_order = {
        "openharmony-7.1": 0,
        "harmonyos-4.3": 1,
        "android": 2,
        "desktop-linux": 3,
    }
    for os_key in sorted(os_registry, key=lambda k: (os_order.get(k, 99), k)):
        os_entry = os_registry[os_key]
        os_rollup = _rollup_empty()
        game_nodes = []

        # Include all primary games plus any game that has actual datasets on this OS.
        os_game_keys = list(primary_game_keys)
        for (ok, gk, _mk) in leaves_by_path:
            if ok == os_key and gk not in os_game_keys:
                os_game_keys.append(gk)

        for gk in os_game_keys:
            gcat = games_catalog.get(gk)
            if not gcat:
                continue
            game_rollup = _rollup_empty()
            mod_nodes = []
            game_leaves = []

            present_mods = [mk for (ok, g2, mk) in leaves_by_path if ok == os_key and g2 == gk]
            mod_order = list(MODALITY_META.keys())
            for mk in sorted(present_mods, key=lambda m: (mod_order.index(m) if m in mod_order else 99, m)):
                m_leaves = sorted(
                    leaves_by_path[(os_key, gk, mk)],
                    key=lambda x: (0 if x["status_bucket"] == "approved" else 1 if x["status_bucket"] == "pending_redteam" else 2, x["result_id"]),
                )
                mod_rollup = _rollup_empty()
                for lf in m_leaves:
                    _add_leaf_to_rollup(mod_rollup, lf)
                    _add_leaf_to_rollup(game_rollup, lf)
                    _add_leaf_to_rollup(os_rollup, lf)
                game_leaves.extend(m_leaves)
                mlabel, mnote = MODALITY_META[mk]
                vsum = _build_variants_summary(m_leaves, gcat["game_name"])
                mod_nodes.append({
                    "modality_key": mk,
                    "modality_label": mlabel,
                    "note_zh": mnote,
                    "difference_summary_zh": (vsum or {}).get("difference_summary_zh"),
                    "variants_summary": vsum,
                    "rollup": _finalize_rollup(mod_rollup),
                    "channels": _channel_nodes_from_leaves(m_leaves),
                    "datasets": m_leaves,
                })

            empty_code, missing_reason = (
                (None, None)
                if game_leaves
                else _empty_branch_reason(os_entry, gcat["game_name"], filtered_by_os_game.get((os_key, gk)))
            )
            game_nodes.append({
                "game_key": gk,
                "game_name": gcat["game_name"],
                "note_zh": gcat["note_zh"],
                "rollup": _finalize_rollup(game_rollup),
                "empty_reason_code": empty_code,
                "missing_reason_zh": missing_reason,
                "channels": _channel_nodes_from_leaves(game_leaves),
                "modalities": mod_nodes,
            })

        # Only keep desktop-linux branch when real desktop datasets are present.
        if os_key == "desktop-linux" and os_rollup["total_sets"] == 0:
            continue

        os_nodes.append({
            "os_key": os_entry["os_key"],
            "os_label": os_entry["os_label"],
            "os_detail": os_entry.get("os_detail") or os_entry["os_label"],
            "os_family": os_entry["os_family"],
            "note_zh": os_entry["note_zh"],
            "devices": os_entry["devices"],
            "rollup": _finalize_rollup(os_rollup),
            "games": game_nodes,
        })

    return {
        "schema_version": 1,
        "standard_channels": [
            {"channel": ch, "label": CHANNEL_LABELS.get(ch, ch), "note_zh": CHANNEL_NOTES_ZH.get(ch, "")}
            for ch in STANDARD_8_CHANNELS
        ],
        "summary": _finalize_rollup(global_rollup),
        "tree": os_nodes,
    }
