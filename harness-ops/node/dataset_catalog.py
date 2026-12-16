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


def _card(item, specs, limitations, win_root):
    rid = item["result_id"]
    d = item.get("dataset") or {}
    specs = specs or {}
    tiers = [t["label"] + f" ({t['width']}x{t['height']})" for t in specs.get("tiers") or []]
    channels = [c["label"] for c in specs.get("channels") or []]
    scenes = (specs.get("scenes") or {}).get("count", d.get("scenes"))
    labels = item.get("labels") or {}
    win_dir = windows_path(win_root, rid)
    return {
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
        "platform_path": f"平台「数据集」页打开该版本下载；整版 tar：/dash/api/results/{rid}/download",
        "read_example": read_example(rid, win_dir),
        "registered_at": item.get("registered_at"),
    }


def build(result_items, specs_by_id, limitations_by_id, win_root=None, names=None, now=None):
    """result_items: list items of results.list(datasets=1) (all pages). Only versions nobody replaced are current."""
    names = game_names() if names is None else names
    cards = [_card(i, specs_by_id.get(i["result_id"]), limitations_by_id.get(i["result_id"]), win_root)
             for i in result_items if i.get("dataset") and not i.get("superseded_by")]
    groups = {}
    for c in cards:
        c["game"] = names.get(c["game_id"]) or c["game_id"] or UNKNOWN_GAME
        groups.setdefault(c["game"], []).append(c)
    ordered = []
    for game in sorted(groups, key=lambda g: (g == UNKNOWN_GAME, -len(groups[g]), g)):
        ordered.append({"game": game, "count": len(groups[game]),
                        "datasets": sorted(groups[game], key=lambda c: (c["name"], str(c["version"]), c["result_id"]))})
    return {"schema_version": 1, "generated_at": time.time() if now is None else now, "total": len(cards),
            "windows_root": (win_root or "").replace("/", "\\").rstrip("\\") or None, "games": ordered}


def _e(value):
    return html.escape("—" if value is None or value == "" else str(value))


def render_html(catalog):
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(catalog["generated_at"]))
    out = ["<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>HGamey 数据集总目录</title>"
           "<style>body{font:14px/1.5 system-ui,'Microsoft YaHei',sans-serif;max-width:1000px;margin:24px auto;padding:0 16px;color:#222}"
           "h2{margin-top:32px;border-bottom:1px solid #ccc}.card{border:1px solid #ddd;border-radius:6px;padding:10px 14px;margin:12px 0}"
           ".card h3{margin:0 0 6px}.k{color:#666}pre{background:#f5f5f5;padding:8px;overflow:auto;font-size:12px}"
           "table{border-collapse:collapse}td{padding:2px 12px 2px 0;vertical-align:top}</style></head><body>",
           f"<h1>HGamey 数据集总目录</h1><p>现行数据集共 <b>{catalog['total']}</b> 份，{len(catalog['games'])} 个游戏分组；"
           f"生成于 {html.escape(stamp)}，由平台登记信息自动生成。被取代的旧版本不在此列。</p><ul>"]
    for n, g in enumerate(catalog["games"]):
        out.append(f"<li><a href=\"#g-{n}\">{_e(g['game'])}</a>：{g['count']} 份</li>")
    out.append("</ul>")
    for n, g in enumerate(catalog["games"]):
        out.append(f"<h2 id=\"g-{n}\">{_e(g['game'])}（{g['count']}）</h2>")
        for c in g["datasets"]:
            lim = "".join(f"<li>{_e(x)}</li>" for x in c["limitations"][:6]) or "<li>未登记</li>"
            more = f"<li>…另有 {len(c['limitations']) - 6} 条，见平台结果页</li>" if len(c["limitations"]) > 6 else ""
            rows = [("场景", "、".join(c["scene_names"]) or c.get("purpose") or c["capture_method"]), ("配对", c["pairing_text"]),
                    ("帧数", _frames_text(c["frames"])), ("场景数", _frames_text(c["scenes"])),
                    ("档位", "、".join(c["tiers"]) or "无逐帧清单，档位未知"), ("通道", "、".join(c["channels"]) or "无逐帧清单，通道未知"),
                    ("大小", _size_text(c["size_bytes"])), ("路径", c["windows_path"] or c["platform_path"])]
            table = "".join(f"<tr><td class=\"k\">{k}</td><td>{_e(v)}</td></tr>" for k, v in rows)
            out.append(f"<div class=\"card\"><h3>{_e(c['name'])} <span class=\"k\">版本 {_e(c['version'])} · {_e(c['result_id'])}</span></h3>"
                       f"<table>{table}</table><p class=\"k\">局限</p><ul>{lim}{more}</ul>"
                       f"<details><summary>怎么读</summary><pre>{html.escape(c['read_example'])}</pre></details></div>")
    out.append("</body></html>")
    return "".join(out)


def collect(results, specs_svc, win_root=None, names=None):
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
    specs, limits = {}, {}
    for it in items:
        if it.get("superseded_by") or not it.get("dataset"):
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
    return build(items, specs, limits, win_root=win_root, names=names)


if __name__ == "__main__":
    print(json.dumps(game_names(), ensure_ascii=False))
