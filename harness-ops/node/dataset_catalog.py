"""Delivery catalog: every current dataset on the center, one card each, grouped by game, built only from registered data.

Sources (nothing here is typed by hand): the result list (`datasets=1`) for game, version, pairing, capture method and the
limitations of the result manifest; dataset_specs for frames, tiers, channels, scenes; the configured replica target for the
platform page and download link. The same catalog renders as JSON (platform) and as one self-contained HTML page
(platform `/datasets/catalog.html`).
"""
import html
import json
import re
import time
from pathlib import Path

PAIRING = {"simulated": "模拟低清配对", "real": "真实配对", "unpaired": "无配对", "mixed": "混合配对（含模拟）"}
UNKNOWN_GAME = "未标注游戏"
_NAMES_JS = Path(__file__).with_name("dash_static") / "game-names.js"


def game_names():
    """The platform's own game-name table (dash_static/game-names.js), the one the dataset page reads in the browser."""
    try:
        text = _NAMES_JS.read_text(encoding="utf-8")
    except OSError:
        return {}
    return {m.group(1) or m.group(2): m.group(3) for m in re.finditer(r"(?:'([^']+)'|\b([A-Za-z_]\w*)\b)\s*:\s*'([^']+)'", text)}


def _frames_text(n):
    return "—" if n is None else f"{n:,}"


def _size_text(n):
    if n is None:
        return "—"
    value, unit = float(n), "B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            break
        value /= 1024
    return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"


def windows_path(win_root, rid):
    """Folder of one version on the Windows replica: <root>\\<result_id> (the tar unpacks under its version name)."""
    return None if not win_root else win_root.replace("/", "\\").rstrip("\\") + "\\" + rid


def read_example(rid, win_dir=None):
    """A short, copy-ready way to read this version; layout facts are those of the dataset tar (dataset_download)."""
    where = win_dir or f"<下载整版 tar 解开后的 {rid} 目录>"
    code = (
        "# 1) 下载：平台「数据集」页打开该版本，下载一帧或整版 tar，解开得到每帧一个目录（frame.json 加 <档>/<通道>.png|.exr）\n"
        "# 2) 环境：pip install numpy Pillow OpenEXR；再 git clone https://github.com/HGamey/experiments，用里面的 dataset/read_frame.py\n"
        "# 3) 命令行：python -I experiments/dataset/read_frame.py <帧目录或解开后的版本目录> --check   # 核对 sha256；不带 --check 打印每档每通道的形状和取值范围\n"
        "# 4) Python：\n"
        "import sys; sys.path.insert(0, r'experiments/dataset')\n"
        "from read_frame import frames\n"
        f"for meta, tiers in frames(r'{where}'):\n"
        "    for tier, channels in tiers.items():      # 如 '1194x540'\n"
        "        for name, array in channels.items():   # tonemapped / lit_hdr / depth ...，行序统一为从上往下\n"
        "            print(meta['name'], tier, name, array.shape, array.dtype)\n"
        "    break\n"
    )
    return code


# Presentation only. A failed gate identifies the check, not necessarily a specific defect.
_GATE_REASONS = {
    "G-RT1": "画面的透明通道或黑块检查未通过",
    "G-RT2": "深度数据的取值或远近方向不符合规范",
    "G-RT3": "渲染记录或采集文件存在异常，无法确认画面可靠",
    "G-RT4": "局部阴影或画面边缘的清晰度不足",
    "G-RT5": "画面连续静止、视差过低或重复帧过多",
    "G-RT6": "与已有交付集的场景高度重合，存在跨集重复采集",
    "G-RT7": "画面内容或训练与样本分类未通过复核",
    "G-RT8": "左右眼画面或深度数据未通过立体视差检查",
    "G-RT9": "画面构图、遮挡、清晰度或曝光检查未通过",
    "G-RT10": "采集片段不连续或画面时间顺序异常",
}
_NOTE_REASONS = (
    (r"checker[ _-]?board|dithertemporalaa|screen[ _-]?door|棋盘格", "近距画面出现棋盘格状的淡出重影"),
    (r"diamond|texel[ _-]?blocking|块状阴影", "远坡或岩壁的阴影出现明显的块状伪影"),
    (r"label[ _-]?mismatch|标实不符", "画面实际内容与标注的场景或用途不符"),
    (r"baked|lv\.|npc|ui[ _-]?icon|名牌", "画面混入游戏内文字、名牌或界面图标"),
    (r"swimming|游泳", "采集时角色进入游泳状态，画面不符合采集要求"),
    (r"wall|boulder|cliff|clipped[ _-]in[ _-]rock|occlusion|贴墙|贴岩|穿模", "镜头贴墙、贴岩或穿模，部分画面被遮挡"),
    (r"recapture|3d[ _-]?pose|cross[ _-]?set[ _-]?dup|跨集重拍", _GATE_REASONS["G-RT6"]),
    (r"low[ _-]?parallax|near[ _-]?dup|stalled", _GATE_REASONS["G-RT5"]),
    (r"blur|模糊", "画面明显模糊，无法辨认场景细节"),
)


def rejection_fields(info):
    """Describe the existing signoff without fetching evidence or changing its verdict."""
    failed = [gate for gate, verdict in (info.get("gate_verdicts") or {}).items() if verdict == "FAIL"]
    fields = {"failed_gates": failed}
    status = info.get("audit_status")
    if status == "stale" or (status == "approved" and not info.get("manifest_matches")):
        fields["reject_reason"] = "当前文件清单与签审时的 SHA-256 摘要不一致，已禁止交付"
    elif status in ("vetoed", "quarantined"):
        note = (info.get("note") or "").strip()
        replaced = re.search(r"(?<!not )\b(?:superseded|replaced by|in favor of)\b", note, re.I)
        suffix = "（已由洁净新版替代）" if replaced else ""
        first = re.split(r"[。！？；;\n]", note[:replaced.start()] if replaced else note, maxsplit=1)[0]
        first = re.sub(r"^(?:不行原因|拒收原因|原因|VETO|G-RT\d+)[:：\s]+", "", first, flags=re.I).strip(" ，,、.")
        # Keep concise Chinese explanations; leave technical logs in the evidence panel.
        if re.match(r"[\u4e00-\u9fff]", first) and len(first) <= 48 and not re.search(r"[a-zA-Z_]{8,}|[<>=]", first):
            reason = first
        else:
            reason = next((text for pattern, text in _NOTE_REASONS if re.search(pattern, note, re.I)), None)
            if not reason:
                reason = next((_GATE_REASONS[g] for g in failed if g in _GATE_REASONS),
                              "该版本未通过质量复核，签审记录未注明具体缺陷")
        if len(reason + suffix) < 15:
            reason += "，该版本不能交付" if len(reason) >= 7 else "，该版本未通过交付前的质量检查"
        limit = 38 - len(suffix)
        if len(reason) > limit:
            reason = reason[:limit - 1].rstrip("，、 ") + "…"
        fields["reject_reason"] = reason + suffix
    return fields


def apply_signoffs(items, summaries):
    """Apply the same batch of evidence to either result pages or the dashboard tree snapshot."""
    for item in items:
        if not item.get("dataset"):
            continue
        info = summaries.get(item["result_id"]) or {}
        item.update(audit_status=info.get("audit_status") or "pending_redteam",
                    verdict=info.get("verdict"), signer_actor=info.get("signer_actor"),
                    manifest_matches=info.get("manifest_matches"), signoff_note=info.get("note"),
                    signed_at=info.get("signed_at"), **rejection_fields(info))


def history_reason(card):
    """Why a dataset is not 'current, native at every tier' (None when it is). The tiers of a native dataset are each rendered
    at their own resolution; a simulated or downsampled low tier looks the same in a file listing but is not, so the rule
    is written here and every newly registered dataset is classified by it."""
    if card["pairing"] == "simulated":
        return "模拟配对：低档由高档降采样合成，不是逐档原生渲染"
    if card["pairing"] == "mixed" and any(k in " ".join(card["limitations"]).lower() for k in ("降采样", "downsampl", "合成")):
        return "混合配对：高档原生，低档是降采样合成，低档不是原生"
    if not card["has_manifest"]:
        return "无逐帧清单：档位和通道无法核对（早期登记、报告或归档）"
    if len(card["tiers"]) < 2 or (card["frames"] or 0) <= 1:
        return "只有 1 档或只有 1 帧：不构成多分辨率配对（验证用）"
    return None


def _card(item, specs, limitations, win_root, signoff=None):
    rid = item["result_id"]
    d = item.get("dataset") or {}
    specs = specs or {}
    tiers = [t["label"] + f" ({t['width']}x{t['height']})" for t in specs.get("tiers") or []]
    channels = [c["label"] for c in specs.get("channels") or []]
    scenes = (specs.get("scenes") or {}).get("count", d.get("scenes"))
    labels = item.get("labels") or {}
    win_dir = windows_path(win_root, rid)
    so = signoff or {}
    card = {
        "result_id": rid,
        "name": d.get("name") or item.get("title") or rid,
        "version": d.get("version"),
        "game_id": labels.get("game_id"),
        "device": labels.get("device"),
        "pairing": d.get("pairing"),
        "pairing_text": PAIRING.get(d.get("pairing"), d.get("pairing")),
        "capture_method": d.get("capture_method"),
        "purpose": d.get("purpose"),
        "frames": specs.get("frames", d.get("frames")),
        "scenes": scenes,
        "has_manifest": bool(specs),
        "scene_names": list(((specs.get("scenes") or {}).get("counts") or {}))[:12],
        "tiers": tiers,
        "channels": channels,
        "size_bytes": (specs.get("storage") or {}).get("size_bytes", d.get("size_bytes")),
        "is_compact": (specs.get("storage") or {}).get("is_compact"),
        "limitations": list(limitations or []),
        "windows_path": win_dir,
        "platform_path": f"平台「数据集」页打开该版本下载；整版 tar：/dash/api/results/{rid}/download（大文件请用 curl -C - 或 aria2c 等能续传的工具）",
        "read_example": read_example(rid, win_dir),
        "registered_at": item.get("registered_at"),
        "audit_status": so.get("audit_status") or "pending_redteam",
        "verdict": so.get("verdict"),
        "signer_actor": so.get("signer_actor"),
        "manifest_sha256": so.get("manifest_sha256"),
        "manifest_matches": so.get("manifest_matches"),
        "audit_git_commit": so.get("audit_git_commit"),
        "gate_verdicts": so.get("gate_verdicts") or {},
        "note": so.get("note"),
    }
    card["history_reason"] = history_reason(card)
    return card


def _group(cards):
    groups = {}
    for c in cards:
        groups.setdefault(c["game"], []).append(c)
    return [{"game": g, "count": len(groups[g]), "frames": sum(c["frames"] or 0 for c in groups[g]),
             "datasets": sorted(groups[g], key=lambda c: (c["name"], str(c["version"]), c["result_id"]))}
            for g in sorted(groups, key=lambda g: (g == UNKNOWN_GAME, -len(groups[g]), g))]


def build(result_items, specs_by_id, limitations_by_id, win_root=None, names=None, now=None,
          signoffs_by_id=None, vetoed_items=None):
    """result_items: list items of results.list(datasets=1) (all pages). Only versions nobody replaced are current.
    Two sections: 'native' (a manifest, at least 2 tiers, not simulated/downsampled) and 'history' (everything else, each card
    carrying history_reason). Optional `vetoed_items` populates a separate 'vetoed' section for leadership inspection."""
    names = game_names() if names is None else names
    signoffs = signoffs_by_id or {}
    cards = [_card(i, specs_by_id.get(i["result_id"]), limitations_by_id.get(i["result_id"]), win_root,
                   signoff=signoffs.get(i["result_id"]))
             for i in result_items if i.get("dataset") and not i.get("superseded_by")]
    for c in cards:
        c["game"] = names.get(c["game_id"]) or c["game_id"] or UNKNOWN_GAME
    native = [c for c in cards if not c["history_reason"]]
    history = [c for c in cards if c["history_reason"]]
    section = lambda cs: {"total": len(cs), "frames": sum(c["frames"] or 0 for c in cs), "games": _group(cs)}  # noqa: E731
    counts = {"approved": 0, "pending_redteam": 0, "pending_vlm": 0, "vetoed": 0}
    for c in cards:
        st = c["audit_status"]
        if st in counts:
            counts[st] += 1
        elif st == "quarantined":
            counts["vetoed"] += 1
    out = {"schema_version": 2, "generated_at": time.time() if now is None else now, "total": len(cards),
           "redteam_counts": counts, "native": section(native), "history": section(history)}
    if vetoed_items is not None:
        vcards = [_card(i, specs_by_id.get(i["result_id"]), limitations_by_id.get(i["result_id"]), win_root,
                        signoff=signoffs.get(i["result_id"]))
                  for i in vetoed_items if i.get("dataset")]
        for c in vcards:
            c["game"] = names.get(c["game_id"]) or c["game_id"] or UNKNOWN_GAME
        counts["vetoed"] = len(vcards)
        out["vetoed"] = section(vcards)
    return out


def _e(value):
    return html.escape("—" if value is None or value == "" else str(value))


RESUME_NOTE = "大文件请用能续传的下载工具（如 curl -C - 或 aria2c）：连接中途断开时，浏览器可能留下残缺的 tar。"


def _cards_html(section, out, prefix):
    for n, g in enumerate(section["games"]):
        out.append(f"<h3 id=\"{prefix}{n}\">{_e(g['game'])}（{g['count']} 份，{g['frames']:,} 帧）</h3>")
        for c in g["datasets"]:
            lim = "".join(f"<li>{_e(x)}</li>" for x in c["limitations"][:6]) or "<li>未登记</li>"
            more = f"<li>…另有 {len(c['limitations']) - 6} 条，见平台结果页</li>" if len(c["limitations"]) > 6 else ""
            rows = [("场景", "、".join(c["scene_names"]) or c.get("purpose") or c["capture_method"]), ("配对", c["pairing_text"]),
                    ("帧数", _frames_text(c["frames"])), ("场景数", _frames_text(c["scenes"])),
                    ("档位", "、".join(c["tiers"]) or "无逐帧清单，档位未知"), ("通道", "、".join(c["channels"]) or "无逐帧清单，通道未知"),
                    ("大小", _size_text(c["size_bytes"])), ("下载", c["platform_path"])]
            table = "".join(f"<tr><td class=\"k\">{k}</td><td>{_e(v)}</td></tr>" for k, v in rows)
            warn = f"<p class=\"warn\">历史/早期：{_e(c['history_reason'])}。不要当作逐档原生数据使用。</p>" if c["history_reason"] else ""
            out.append(f"<div class=\"card{' hist' if c['history_reason'] else ''}\"><h4>{_e(c['name'])} "
                       f"<span class=\"k\">版本 {_e(c['version'])} · {_e(c['result_id'])}</span></h4>{warn}"
                       f"<table>{table}</table><p class=\"k\">局限</p><ul>{lim}{more}</ul>"
                       f"<details><summary>怎么读</summary><pre>{html.escape(c['read_example'])}</pre></details></div>")


def render_html(catalog):
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(catalog["generated_at"]))
    nat, his = catalog["native"], catalog["history"]
    out = ["<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>HGamey 数据集总目录</title>"
           "<style>body{font:14px/1.5 system-ui,'Microsoft YaHei',sans-serif;max-width:1000px;margin:24px auto;padding:0 16px;color:#222}"
           "h2{margin-top:36px;border-bottom:2px solid #888}h3{margin-top:24px;border-bottom:1px solid #ccc}"
           ".card{border:1px solid #ddd;border-radius:6px;padding:10px 14px;margin:12px 0}.card.hist{border-color:#c80;background:#fff8ec}"
           ".warn{color:#a40;font-weight:600}.card h4{margin:0 0 6px;font-size:15px}.k{color:#666;font-weight:400}"
           "pre{background:#f5f5f5;padding:8px;overflow:auto;font-size:12px}table{border-collapse:collapse}"
           "td{padding:2px 12px 2px 0;vertical-align:top}</style></head><body>",
           f"<h1>HGamey 数据集总目录</h1><p>现行数据集共 <b>{catalog['total']}</b> 份：<b>逐档原生 {nat['total']} 份（{nat['frames']:,} 帧）</b>，"
           f"历史与早期 {his['total']} 份。生成于 {html.escape(stamp)}，由平台登记信息自动生成；被取代的旧版本不在此列。</p>"
           f"<p>「逐档原生」指有逐帧清单、至少 2 档、每档按本档分辨率真实渲染。模拟配对、降采样合成低档、无清单的，一律放在后面的「历史与早期」。</p>"
           f"<p class=\"warn\">{RESUME_NOTE}</p>",
           f"<h2>现行 · 逐档原生（{nat['total']} 份，{nat['frames']:,} 帧）</h2><ul>"]
    out += [f"<li><a href=\"#n{n}\">{_e(g['game'])}</a>：{g['count']} 份，{g['frames']:,} 帧</li>" for n, g in enumerate(nat["games"])]
    out.append("</ul>")
    _cards_html(nat, out, "n")
    out.append(f"<h2>历史与早期（{his['total']} 份）</h2><p>以下不是逐档原生数据，每张卡片标明原因。</p>")
    _cards_html(his, out, "h")
    out.append("</body></html>")
    return "".join(out)


def collect(results, specs_svc, win_root=None, names=None, *, include_vetoed=False):
    """Read everything through the services that already exist; a dataset whose details cannot be read keeps its card."""
    items, cursor = [], None
    while True:
        query = {"datasets": ["1"], "limit": ["100"]}
        if cursor:
            query["cursor"] = [cursor]
        page = results.list(query)
        items += page["items"]
        cursor = page.get("next_cursor")
        if not cursor:
            break
    signoff_svc = getattr(getattr(results, "jobs", None), "redteam_signoff", None)
    signoff_map = signoff_svc.status_summary_map() if signoff_svc is not None else {}
    filtered_items, vetoed_items = [], []
    for it in items:
        st = (signoff_map.get(it["result_id"]) or {}).get("audit_status")
        if st in ("vetoed", "quarantined"):
            vetoed_items.append(it)
        else:
            filtered_items.append(it)
    specs, limits = {}, {}
    scan_items = filtered_items + (vetoed_items if include_vetoed else [])
    for it in scan_items:
        if (it.get("superseded_by") and it not in vetoed_items) or not it.get("dataset"):
            continue
        rid = it["result_id"]
        try:
            got = specs_svc.get(rid)
            specs[rid] = got["specs"] if got.get("has_manifest") else None
        except Exception:  # noqa: BLE001 - one unreadable manifest must not hide the other datasets
            specs[rid] = None
        try:
            limits[rid] = (results.get(rid).get("manifest") or {}).get("limitations") or []
        except Exception:  # noqa: BLE001
            limits[rid] = []
    out = build(
        filtered_items, specs, limits, win_root=win_root, names=names,
        signoffs_by_id=signoff_map,
        vetoed_items=vetoed_items if include_vetoed else None,
    )
    if not include_vetoed:
        out["redteam_counts"]["vetoed"] = len(vetoed_items)
    return out


if __name__ == "__main__":
    print(json.dumps(game_names(), ensure_ascii=False))
