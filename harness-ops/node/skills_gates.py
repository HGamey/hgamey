"""Read-only registry for platform Skills and Quality Gates (`GET /dash/api/skills-gates`).

Scans checked-in `SKILL.md` assets across:
  - `harness-ops/skills/*/SKILL.md`
  - `phonefarm/skills/*/SKILL.md`
  - `game_opt_loop/skills/*/SKILL.md`

Parses YAML frontmatter (pure stdlib, bounded file size, mtime-cached), aggregates live SQLite
red-team gate pass/fail/skip telemetry (zero N+1) and recent job `skill_tags` usage, and supports
server-verified tag-based Skill injection simulation (`?tags=game:gi,os:openharmony-7.1`).
"""
from __future__ import annotations

from collections import Counter
import json
import os
import re
import sqlite3
import threading
import time

MAX_SKILL_BYTES = 128 << 10
SKILL_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,63}$")

SKILL_SCAN_SUBDIRS = (
    ("harness-ops/skills", "platform"),
    ("phonefarm/skills", "device-harness"),
    ("game_opt_loop/skills", "optimizer"),
)

# Authoritative registry of active quality gates & platform hard locks.
GATES_REGISTRY = (
    {"id": "G-RT1", "name_zh": "通道封装与防黑块", "category": "redteam", "enforcement": "annotate_no_drop",
     "summary_20zh": "纯RGB+灰度sidecar防黑块，UI独立透明"},
    {"id": "G-RT2", "name_zh": "深度规范与数值完整", "category": "redteam", "enforcement": "annotate_no_drop",
     "summary_20zh": "全库统一Reverse-Z，零NaN/Inf与越界"},
    {"id": "G-RT3", "name_zh": "渲染遥测与灰层闭环", "category": "redteam", "enforcement": "hard_gate",
     "summary_20zh": "无TAA历史泄漏、零GL错误且还原ok"},
    {"id": "G-RT4", "name_zh": "真原生1440p与阴影锐度", "category": "redteam", "enforcement": "annotate_no_drop",
     "summary_20zh": "1440p相对540p清晰度与CSM阴影真增益"},
    {"id": "G-RT5", "name_zh": "时序视差与防重复灌水", "category": "redteam", "enforcement": "annotate_no_drop",
     "summary_20zh": "相邻帧有真实运动视差，杜绝静止重复"},
    {"id": "G-RT6", "name_zh": "跨集去重与场景覆盖", "category": "redteam", "enforcement": "hard_gate",
     "summary_20zh": "与全库已交付集零同景重拍撞车"},
    {"id": "G-RT7", "name_zh": "标实一致与视觉复核", "category": "redteam", "enforcement": "hard_gate",
     "summary_20zh": "场景描述、训练/样本分桶与实拍完全一致"},
    {"id": "G-RT8", "name_zh": "双目立体真视差校验", "category": "redteam", "enforcement": "annotate_no_drop",
     "summary_20zh": "0.00ms左右眼真位姿偏移，拒绝伪立体"},
    {"id": "G-RT9", "name_zh": "构图遮挡与伪影防线", "category": "redteam", "enforcement": "annotate_no_drop",
     "summary_20zh": "零贴墙穿模、1px棋盘格淡出、糊帧过曝"},
    {"id": "G-RT10", "name_zh": "连续段与时间单调性", "category": "redteam", "enforcement": "annotate_no_drop",
     "summary_20zh": "禁中间挖洞与孤段，引擎时间严格递增"},
    {"id": "SPATIAL_FENCE", "name_zh": "#143 3D空间邻近围栏", "category": "platform_rule", "enforcement": "hard_gate",
     "summary_20zh": "同游戏3D相机坐标围栏拦截同点复采"},
    {"id": "CHANNEL_BASELINE", "name_zh": "#144 8通道与非破坏标注", "category": "platform_rule", "enforcement": "annotate_no_drop",
     "summary_20zh": "对标8通道，缺项必写原因，门禁只标不删"},
    {"id": "REDTEAM_SIGNOFF_HARD_LOCK", "name_zh": "#258 三红队签审交付硬锁", "category": "platform_lock", "enforcement": "hard_gate",
     "summary_20zh": "未获独立红队PASS+SHA一致禁止推交付盘"},
)

# Explicit governance & lifecycle model exposed to the Skills & Gates view.
GOVERNANCE_MODEL = {
    "priority_rule": "源头采集根治 > 非破坏性逐帧/整组标注 > 剔除（仅存储吃紧时先清重复/冗余raw）",
    "lifecycle": [
        {"stage": "explore", "title_zh": "如何探索总结",
         "detail_zh": "从真机探针、排障实证与红队抓漏提炼成功路径、避坑红线与校验指标，沉淀为带标签的 SKILL.md。"},
        {"stage": "evolve", "title_zh": "如何修改演进",
         "detail_zh": "纯文本 Git 版本受控，随新缺陷或新口径定向修订、双审生效、可追溯回滚；确定性硬规则持续下沉到代码门禁与 CI 单测。"},
        {"stage": "reuse", "title_zh": "如何分层复用",
         "detail_zh": "按「通用规范 → 引擎/图形 API → 具体游戏/机型」打标签分层继承，新机新游自动复用 80%–90% 公共 Skill。"},
        {"stage": "boundary", "title_zh": "平台能力边界",
         "detail_zh": "注册表、标签路由、按需注入、版本与任务引用审计是平台原子能力；具体 Skill 内容是可插拔业务资产，外部团队可按标准接入。"},
    ],
    "bad_skill_feedback": {
        "title_zh": "坏 Skill 发现与自动纠偏闭环",
        "steps_zh": [
            "按任务记录的 skill_tags 与关联数据集的门禁命中/通过/异常标签率实时聚合统计；",
            "当某组标签或门禁高频失败时，红队复核反向归因到对应 Skill 版本；",
            "定向修订 SKILL.md 并把确定性约束下沉进代码门禁与单测，旧版本留痕降级或停用。",
        ],
    },
}

_FALLBACK_SKILL_META = {
    "game-frame-capture": {
        "layer": "platform",
        "summary_20zh": "真机同帧多分辨率原生配对采集主流程",
        "tags": ["stage:capture", "scope:all-games", "baseline:8ch"],
        "gates": ["G-RT1", "G-RT2", "G-RT3", "G-RT4", "G-RT10"],
    },
    "hgamey-quickstart": {
        "layer": "universal",
        "summary_20zh": "外部团队首次接入平台真机与看板指南",
        "tags": ["stage:onboarding", "scope:platform"],
        "gates": [],
    },
    "hgamey-remote": {
        "layer": "platform",
        "summary_20zh": "远程授权设备会话、操控与诊断协议",
        "tags": ["stage:remote-ops", "os:android", "scope:platform"],
        "gates": [],
    },
    "hgamey-research": {
        "layer": "universal",
        "summary_20zh": "研究目标认领、方向协作与交付汇报规范",
        "tags": ["stage:research", "scope:platform"],
        "gates": ["REDTEAM_SIGNOFF_HARD_LOCK"],
    },
    "phonefarm": {
        "layer": "platform",
        "summary_20zh": "手机集群锁、真机测量与灰层执行底座",
        "tags": ["stage:capture", "os:android", "os:openharmony-7.1", "scope:platform"],
        "gates": ["G-RT3"],
    },
    "phonefarm-cts": {
        "layer": "platform",
        "summary_20zh": "Android/OpenHarmony 无人值守兼容性批测",
        "tags": ["stage:cts", "os:android", "os:openharmony-7.1"],
        "gates": [],
    },
    "a2oh-diagnose": {
        "layer": "engine-api",
        "summary_20zh": "A2OH 桥接崩溃包与系统调用缺口定位",
        "tags": ["stage:diagnose", "os:openharmony-7.1"],
        "gates": [],
    },
    "game_opt_loop": {
        "layer": "platform",
        "summary_20zh": "单机游戏帧率、GPU 与功耗闭环调优",
        "tags": ["stage:optimize", "os:android", "os:openharmony-7.1"],
        "gates": [],
    },
}


def _strip_quotes(val):
    s = val.strip()
    if len(s) >= 2 and ((s[0] == s[-1] == '"') or (s[0] == s[-1] == "'")):
        return s[1:-1]
    return s


def _parse_inline_list(val):
    inner = val.strip()[1:-1].strip()
    if not inner:
        return []
    return [_strip_quotes(part) for part in inner.split(",") if _strip_quotes(part)]


def parse_skill_markdown(text):
    """Parse YAML frontmatter and top-level headings from a SKILL.md without external YAML deps."""
    front = {}
    body = text
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            fm_lines = lines[1:end_idx]
            body = "\n".join(lines[end_idx + 1:])
            i = 0
            while i < len(fm_lines):
                raw = fm_lines[i]
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    i += 1
                    continue
                if ":" not in raw or raw.startswith(" "):
                    i += 1
                    continue
                key, _, rest = raw.partition(":")
                key = key.strip()
                rest = rest.strip()
                if rest in (">", "|", ">-", "|-"):
                    buf = []
                    i += 1
                    while i < len(fm_lines) and (fm_lines[i].startswith(" ") or fm_lines[i].startswith("\t") or not fm_lines[i].strip()):
                        if fm_lines[i].strip():
                            buf.append(fm_lines[i].strip())
                        i += 1
                    front[key] = (" " if rest.startswith(">") else "\n").join(buf)
                    continue
                if rest == "":
                    # Could be block list (`- item`) or nested map (`  subkey: val`).
                    items = []
                    submap = {}
                    i += 1
                    while i < len(fm_lines):
                        nxt = fm_lines[i]
                        if not nxt.strip():
                            i += 1
                            continue
                        if not (nxt.startswith(" ") or nxt.startswith("\t")):
                            break
                        s_nxt = nxt.strip()
                        if s_nxt.startswith("- "):
                            items.append(_strip_quotes(s_nxt[2:]))
                        elif ":" in s_nxt:
                            sk, _, sv = s_nxt.partition(":")
                            submap[sk.strip()] = _strip_quotes(sv)
                        i += 1
                    front[key] = items if items else submap
                    continue
                if rest.startswith("[") and rest.endswith("]"):
                    front[key] = _parse_inline_list(rest)
                else:
                    front[key] = _strip_quotes(rest)
                i += 1

    headings = []
    for line in body.splitlines():
        m = re.match(r"^#{1,2}\s+(.+?)\s*$", line)
        if m:
            headings.append(m.group(1).strip())
            if len(headings) >= 12:
                break
    return front, headings


def _discover_repo_root():
    # harness-ops/node/skills_gates.py -> repo root is two levels up
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(here, "..", ".."))


def _short_summary(text, limit=24):
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    first = re.split(r"[。！？.!?]", s, maxsplit=1)[0].strip()
    if len(first) <= limit:
        return first
    return first[: limit - 1].rstrip("，、 ") + "…"


class SkillsGatesService:
    """Cached reader for repository `SKILL.md` assets + live SQLite gate & skill_tags telemetry."""

    def __init__(self, jobs=None, redteam_signoff=None, *, repo_root=None):
        self.jobs = jobs
        self.redteam_signoff = redteam_signoff
        self.repo_root = os.path.abspath(repo_root) if repo_root else _discover_repo_root()
        self._lock = threading.Lock()
        self._skill_cache = {}  # abs_path -> (mtime_ns, size, parsed_dict)

    def _scan_skills(self):
        skills = []
        seen_paths = set()
        for rel_dir, default_layer in SKILL_SCAN_SUBDIRS:
            abs_dir = os.path.join(self.repo_root, rel_dir)
            if not os.path.isdir(abs_dir):
                continue
            try:
                entries = sorted(os.listdir(abs_dir))
            except OSError:
                continue
            for entry in entries:
                skill_file = os.path.join(abs_dir, entry, "SKILL.md")
                if not os.path.isfile(skill_file):
                    continue
                seen_paths.add(skill_file)
                try:
                    st = os.stat(skill_file)
                except OSError:
                    continue
                if st.st_size > MAX_SKILL_BYTES:
                    continue
                with self._lock:
                    cached = self._skill_cache.get(skill_file)
                if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    skills.append(dict(cached[2]))
                    continue
                try:
                    with open(skill_file, "r", encoding="utf-8") as fh:
                        raw = fh.read(MAX_SKILL_BYTES + 1)
                except (OSError, UnicodeError):
                    continue
                if len(raw.encode("utf-8")) > MAX_SKILL_BYTES:
                    continue
                front, headings = parse_skill_markdown(raw)
                name = str(front.get("name") or entry).strip()
                fb = _FALLBACK_SKILL_META.get(name) or {}
                meta = front.get("metadata") if isinstance(front.get("metadata"), dict) else {}
                version = str(front.get("version") or meta.get("version") or "1.0.0").strip()
                layer = str(front.get("layer") or fb.get("layer") or default_layer).strip()
                raw_tags = front.get("tags")
                if isinstance(raw_tags, list) and raw_tags:
                    tags = sorted({str(t).strip().lower() for t in raw_tags if str(t).strip()})
                else:
                    tags = sorted(set(fb.get("tags") or []))
                raw_gates = front.get("gates")
                if isinstance(raw_gates, list) and raw_gates:
                    gates = [str(g).strip() for g in raw_gates if str(g).strip()]
                else:
                    gates = list(fb.get("gates") or [])
                desc = str(front.get("description") or "").strip()
                summary = str(front.get("summary_20zh") or fb.get("summary_20zh") or _short_summary(desc, 22)).strip()
                asset_kind = (
                    "pluggable_skill"
                    if layer in ("game", "game-platform", "engine-api")
                    else "platform_capability"
                )
                parsed = {
                    "name": name,
                    "version": version,
                    "layer": layer,
                    "asset_kind": asset_kind,
                    "summary_20zh": summary,
                    "description": desc,
                    "tags": tags,
                    "gates": gates,
                    "source_path": f"{rel_dir}/{entry}/SKILL.md",
                    "headings": headings,
                    "char_count": len(raw),
                    "updated_at": round(st.st_mtime, 1),
                }
                with self._lock:
                    self._skill_cache[skill_file] = (st.st_mtime_ns, st.st_size, parsed)
                skills.append(dict(parsed))

        with self._lock:
            stale_keys = [k for k in self._skill_cache if k not in seen_paths]
            for k in stale_keys:
                self._skill_cache.pop(k, None)

        layer_order = {"universal": 0, "mode": 1, "platform": 2, "engine-api": 3, "game": 4, "game-platform": 5}
        skills.sort(key=lambda s: (layer_order.get(s["layer"], 99), s["name"]))
        return skills

    def _gate_telemetry(self):
        """Aggregate live red-team gate pass/fail/skip counts from SQLite in one lightweight pass."""
        per_gate = {g["id"]: {"pass": 0, "fail": 0, "skip": 0, "other": 0} for g in GATES_REGISTRY}
        summary = {"approved": 0, "vetoed": 0, "pending_redteam": 0, "total_audits": 0}
        rt = self.redteam_signoff
        if rt is None or not getattr(rt, "db_path", None) or not os.path.isfile(rt.db_path):
            return per_gate, summary

        db = None
        try:
            db = sqlite3.connect(rt.db_path, timeout=3)
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT audit_status, gate_verdicts_json FROM dataset_redteam_signoffs"
            ).fetchall()
            for row in rows:
                st = str(row["audit_status"] or "")
                if st == "approved":
                    summary["approved"] += 1
                elif st in ("vetoed", "quarantined"):
                    summary["vetoed"] += 1
                else:
                    summary["pending_redteam"] += 1
                try:
                    gv = json.loads(row["gate_verdicts_json"] or "{}")
                except ValueError:
                    gv = {}
                if isinstance(gv, dict):
                    for gid, val in gv.items():
                        bucket = per_gate.setdefault(gid, {"pass": 0, "fail": 0, "skip": 0, "other": 0})
                        v = str(val or "").strip().upper()
                        if v in ("PASS", "OK"):
                            bucket["pass"] += 1
                        elif v in ("FAIL", "VETO", "ERROR", "REJECT"):
                            bucket["fail"] += 1
                        elif v in ("SKIP", "N/A", "NOT_APPLICABLE"):
                            bucket["skip"] += 1
                        else:
                            bucket["other"] += 1
            hist = db.execute("SELECT COUNT(*) FROM dataset_redteam_signoff_history").fetchone()
            summary["total_audits"] = int(hist[0]) if hist else 0
        except sqlite3.Error:
            pass
        finally:
            if db is not None:
                db.close()
        return per_gate, summary

    def _job_skill_tag_telemetry(self, max_scan=200):
        """Aggregate recent jobs that explicitly tagged `skill_tags` / `capture_mode` (indexed SQL scan)."""
        tag_stats = {}
        mode_counts = Counter()
        jobs = self.jobs
        q = getattr(getattr(jobs, "dispatch", None), "queue", None)
        db_path = getattr(q, "path", None)
        if not db_path or not os.path.isfile(db_path):
            return tag_stats, dict(mode_counts)

        db = None
        try:
            db = sqlite3.connect(db_path, timeout=3)
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """SELECT spec, state, status_projection FROM jobs
                   WHERE json_extract(spec, '$.capture_mode') IS NOT NULL
                      OR json_extract(spec, '$.skill_tags') IS NOT NULL
                   ORDER BY sequence DESC LIMIT ?""",
                (int(max_scan),),
            ).fetchall()
        except sqlite3.Error:
            return tag_stats, dict(mode_counts)
        finally:
            if db is not None:
                db.close()

        for row in rows:
            try:
                spec = json.loads(row["spec"] or "{}")
            except ValueError:
                continue
            if not isinstance(spec, dict):
                continue
            cm = spec.get("capture_mode")
            if isinstance(cm, str) and cm:
                mode_counts[cm] += 1
            stags = spec.get("skill_tags")
            if not isinstance(stags, list) or not stags:
                continue
            proj = {}
            try:
                proj = json.loads(row["status_projection"] or "{}") if row["status_projection"] else {}
            except ValueError:
                proj = {}
            outcome = (proj.get("outcome") if isinstance(proj, dict) else None) or row["state"] or "unknown"
            for tag in stags:
                if not isinstance(tag, str) or not tag:
                    continue
                entry = tag_stats.setdefault(tag, {"jobs": 0, "succeeded": 0, "failed": 0})
                entry["jobs"] += 1
                if outcome == "succeeded":
                    entry["succeeded"] += 1
                elif outcome in ("failed", "timed_out"):
                    entry["failed"] += 1
        return tag_stats, dict(mode_counts)

    @staticmethod
    def match_skills(skills, selected_tags):
        """Tag-based selective injection returning `(matched, unmatched, activated_gates)`."""
        wanted = {t.strip().lower() for t in (selected_tags or []) if t and t.strip()}
        if not wanted:
            return [], [], []

        wanted_by_ns = {}
        for tag in wanted:
            if ":" in tag:
                ns, _, val = tag.partition(":")
                wanted_by_ns.setdefault(ns, set()).add(val)

        matched = []
        unmatched = []
        activated_gates = []
        seen_gates = set()
        for sk in skills:
            stags = set(sk.get("tags") or [])
            if not stags:
                unmatched.append({
                    "name": sk["name"],
                    "layer": sk["layer"],
                    "asset_kind": sk.get("asset_kind"),
                    "skip_reason_zh": "未声明标签",
                })
                continue
            sk_by_ns = {}
            for tag in stags:
                if ":" in tag:
                    ns, _, val = tag.partition(":")
                    sk_by_ns.setdefault(ns, set()).add(val)
            conflict_reason = None
            for ns in ("game", "os", "api", "engine", "mode"):
                if ns in wanted_by_ns and ns in sk_by_ns and not (wanted_by_ns[ns] & sk_by_ns[ns]):
                    w_str = "/".join(sorted(wanted_by_ns[ns]))
                    s_str = "/".join(sorted(sk_by_ns[ns]))
                    conflict_reason = f"{ns} 不匹配（已选 {w_str}，该项限定 {s_str}）"
                    break
            if conflict_reason:
                unmatched.append({
                    "name": sk["name"],
                    "layer": sk["layer"],
                    "asset_kind": sk.get("asset_kind"),
                    "skip_reason_zh": conflict_reason,
                })
                continue
            overlap = sorted(wanted & stags)
            if not overlap and not (sk.get("layer") == "universal" and "scope:all-games" in stags):
                unmatched.append({
                    "name": sk["name"],
                    "layer": sk["layer"],
                    "asset_kind": sk.get("asset_kind"),
                    "skip_reason_zh": "未命中当前条件标签",
                })
                continue
            matched.append({
                "name": sk["name"],
                "layer": sk["layer"],
                "asset_kind": sk.get("asset_kind"),
                "version": sk["version"],
                "summary_20zh": sk["summary_20zh"],
                "matched_tags": overlap or ["scope:all-games"],
                "gates": sk.get("gates") or [],
            })
            for g in sk.get("gates") or []:
                if g not in seen_gates:
                    seen_gates.add(g)
                    activated_gates.append(g)
        return matched, unmatched, activated_gates

    def snapshot(self, *, selected_tags=None):
        skills = self._scan_skills()
        per_gate, rt_summary = self._gate_telemetry()
        tag_stats, mode_counts = self._job_skill_tag_telemetry()

        # Enrich gates with live SQLite pass/fail/skip telemetry.
        gates_out = []
        for g in GATES_REGISTRY:
            st = per_gate.get(g["id"]) or {"pass": 0, "fail": 0, "skip": 0, "other": 0}
            evaluated = st["pass"] + st["fail"]
            pass_rate = round(st["pass"] / evaluated, 4) if evaluated > 0 else None
            gates_out.append({
                **g,
                "stats": {
                    "pass": st["pass"],
                    "fail": st["fail"],
                    "skip": st["skip"],
                    "evaluated": evaluated,
                    "pass_rate": pass_rate,
                },
            })

        # Enrich skills with live gate effectiveness & job tag usage telemetry.
        all_tags_grouped = {}
        for sk in skills:
            for tag in sk["tags"]:
                ns, sep, _ = tag.partition(":")
                group = ns if sep else "other"
                all_tags_grouped.setdefault(group, set()).add(tag)
            g_pass = sum((per_gate.get(gid) or {}).get("pass", 0) for gid in sk["gates"])
            g_fail = sum((per_gate.get(gid) or {}).get("fail", 0) for gid in sk["gates"])
            g_eval = g_pass + g_fail
            job_hits = sum((tag_stats.get(t) or {}).get("jobs", 0) for t in sk["tags"])
            job_fail = sum((tag_stats.get(t) or {}).get("failed", 0) for t in sk["tags"])
            sk["telemetry"] = {
                "gate_pass": g_pass,
                "gate_fail": g_fail,
                "gate_pass_rate": round(g_pass / g_eval, 4) if g_eval > 0 else None,
                "recent_job_hits": job_hits,
                "recent_job_failures": job_fail,
            }

        grouped_tags = {k: sorted(v) for k, v in sorted(all_tags_grouped.items())}
        sim_tags = [t.strip().lower() for t in (selected_tags or []) if t and t.strip()]
        matched_skills, unmatched_skills, activated_gates = (
            self.match_skills(skills, sim_tags) if sim_tags else ([], [], [])
        )

        return {
            "schema_version": 1,
            "generated_at": time.time(),
            "counts": {
                "skills": len(skills),
                "platform_capabilities": sum(1 for s in skills if s.get("asset_kind") == "platform_capability"),
                "pluggable_skills": sum(1 for s in skills if s.get("asset_kind") == "pluggable_skill"),
                "gates": len(gates_out),
                "approved_datasets": rt_summary["approved"],
                "vetoed_datasets": rt_summary["vetoed"],
                "total_audits": rt_summary["total_audits"],
            },
            "capture_modes": {
                "supported": [
                    {"mode": "auto", "label_zh": "全自动采集", "note_zh": "AI 按标签 Skill 自动操作并截帧"},
                    {"mode": "human_only", "label_zh": "人工操作 · AI 仅采集", "note_zh": "真人游玩运镜，平台零点击仅静默截帧"},
                ],
                "recent_job_counts": mode_counts,
            },
            "tags_by_group": grouped_tags,
            "skills": skills,
            "gates": gates_out,
            "simulation": {
                "selected_tags": sim_tags,
                "matched_skills": matched_skills,
                "unmatched_skills": unmatched_skills,
                "activated_gates": activated_gates,
            },
            "governance": GOVERNANCE_MODEL,
        }
