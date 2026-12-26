"""Requirements compliance matrix (要求对照): durable requirement rows, live platform
evidence resolution (datasets, results, jobs, research, games), and direct rerun
triggers with audit history.

Stores rows in the center's `_results/dataset_ops.sqlite3` database alongside
compact/storage/spec state. Contains no hardcoded project-specific prose.
"""
from contextlib import contextmanager
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote, urlencode

import dash_cache
from node_results import ResultError


ITEM_ID_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
JOB_ID_RE = re.compile(r"[0-9a-f]{12}\Z")
VALID_STATUSES = ("met", "in_progress", "research", "unsupported", "blocked")
VALID_EVIDENCE_KINDS = ("dataset", "result", "job", "research", "game")
VALID_RERUN_KINDS = ("job_clone", "job_spec", "compact", "storage", "link")
MAX_ITEMS_BULK = 200
MAX_EVIDENCE_PER_ITEM = 32
MAX_AUTO_RULES = 8
AUTO_SHOWN = 16          # matched datasets listed per row; the rest are counted
CATALOG_TTL = 60.0       # seconds a catalog scan is reused between page loads
# Games whose datasets are our own non-retail validation samples, not something a requester asked for:
# they stay in the delivery catalog but do not count as unlinked.
INTERNAL_GAMES = frozenset({"Megacity"})
RULE_FIELDS = ("game", "tier", "channel", "scene_contains", "name_contains", "text_contains")
MAX_BODY_BYTES = 256 << 10
CLONE_FIELDS = (
    "bin",
    "argv",
    "label",
    "experiment",
    "research_id",
    "direction_id",
    "device_access",
    "device_binding",
    "resources",
    "asset_refs",
    "inputs",
    "execution_policy",
    "time_budget",
    "disk_guard",
    "host_slots",
    "priority",
)


class RequirementError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def _clean_str(value, field, *, max_len, required=False):
    if value is None:
        if required:
            raise RequirementError(400, "invalid_requirement", f"{field} is required")
        return ""
    if not isinstance(value, str):
        raise RequirementError(400, "invalid_requirement", f"{field} must be a string")
    text = value.strip()
    if "\x00" in text:
        raise RequirementError(400, "invalid_requirement", f"{field} contains NUL")
    if required and not text:
        raise RequirementError(400, "invalid_requirement", f"{field} must be nonempty")
    if len(text) > max_len:
        raise RequirementError(400, "invalid_requirement", f"{field} exceeds {max_len} characters")
    return text


def _clean_int(value, field, default=0):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise RequirementError(400, "invalid_requirement", f"{field} must be an integer")
    if not -10000 <= value <= 10000:
        raise RequirementError(400, "invalid_requirement", f"{field} out of range")
    return value


def _validate_dash_href(href):
    text = _clean_str(href, "rerun.href", max_len=256, required=True)
    if not text.startswith("/dash") or text.startswith("//") or "\\" in text or any(ord(c) < 32 for c in text):
        raise RequirementError(400, "invalid_requirement", "rerun.href must be a local /dash path")
    if len(text) > 5 and text[5] not in ("/", "?", "#"):
        raise RequirementError(400, "invalid_requirement", "rerun.href must stay under /dash")
    return text


def _validate_evidence(raw):
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_EVIDENCE_PER_ITEM:
        raise RequirementError(400, "invalid_requirement", f"evidence must be a list of at most {MAX_EVIDENCE_PER_ITEM} entries")
    out = []
    seen = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise RequirementError(400, "invalid_requirement", "each evidence item must be an object")
        kind = entry.get("kind")
        if kind not in VALID_EVIDENCE_KINDS:
            raise RequirementError(400, "invalid_requirement", f"unsupported evidence kind: {kind!r}")
        ref_id = _clean_str(entry.get("id"), "evidence.id", max_len=160, required=True)
        if kind == "job" and not JOB_ID_RE.fullmatch(ref_id):
            raise RequirementError(400, "invalid_requirement", f"invalid job evidence id: {ref_id!r}")
        label = _clean_str(entry.get("label"), "evidence.label", max_len=80, required=False)
        key = (kind, ref_id)
        if key in seen:
            continue
        seen.add(key)
        item = {"kind": kind, "id": ref_id}
        if label:
            item["label"] = label
        out.append(item)
    return out


def _validate_auto_evidence(raw):
    """Rules that pick current datasets out of the delivery catalog. All fields of a rule must match
    (game/channel exactly, the others as substrings); a row's rules are alternatives."""
    if raw is None:
        return None            # key absent: keep what is stored
    if not isinstance(raw, list) or len(raw) > MAX_AUTO_RULES:
        raise RequirementError(400, "invalid_requirement", f"auto_evidence must be a list of at most {MAX_AUTO_RULES} rules")
    out = []
    for rule in raw:
        if not isinstance(rule, dict):
            raise RequirementError(400, "invalid_requirement", "each auto_evidence rule must be an object")
        unknown = set(rule) - set(RULE_FIELDS) - {"kind"}
        if unknown:
            raise RequirementError(400, "invalid_requirement", f"unknown auto_evidence field: {sorted(unknown)[0]}")
        if rule.get("kind", "dataset") != "dataset":
            raise RequirementError(400, "invalid_requirement", "auto_evidence rules only select datasets")
        clean = {"kind": "dataset"}
        for field in RULE_FIELDS:
            if rule.get(field) is not None:
                clean[field] = _clean_str(rule[field], f"auto_evidence.{field}", max_len=80, required=True)
        if len(clean) == 1:
            raise RequirementError(400, "invalid_requirement", "an auto_evidence rule needs at least one condition")
        out.append(clean)
    return out


def rule_matches(rule, card):
    """Does one catalog card satisfy every condition of the rule?"""
    if "game" in rule and card.get("game") != rule["game"]:
        return False
    if "channel" in rule and rule["channel"] not in (card.get("channels") or []):
        return False
    if "tier" in rule and not any(rule["tier"] in t for t in card.get("tiers") or []):
        return False
    if "scene_contains" in rule and not any(rule["scene_contains"] in n for n in card.get("scene_names") or []):
        return False
    if "name_contains" in rule and rule["name_contains"] not in (card.get("name") or ""):
        return False
    if "text_contains" in rule:
        text = " ".join([card.get("name") or "", card.get("purpose") or "", card.get("capture_method") or ""]
                        + list(card.get("limitations") or []))
        if rule["text_contains"] not in text:
            return False
    return True


def catalog_cards(catalog):
    """Current native-at-every-tier cards, with their game name filled in."""
    return [{**d, "game": g["game"]} for g in (catalog.get("native") or {}).get("games") or []
            for d in g.get("datasets") or []]


def auto_evidence(rules, cards):
    """Evidence for one row from its rules: one entry per matching dataset, plus per-rule match counts."""
    matched, counts, seen = [], [], set()
    for rule in rules:
        hits = [c for c in cards if rule_matches(rule, c)]
        counts.append(len(hits))
        for card in hits:
            if card["result_id"] not in seen:
                seen.add(card["result_id"])
                matched.append(card)
    entries = [{
        "kind": "dataset", "id": c["result_id"], "label": c.get("name") or c["result_id"], "auto": True,
        "href": "/dash/datasets#result=" + quote(c["result_id"], safe=""),
        "resolved": {"exists": True, "title": c.get("name"), "dataset_name": c.get("name"),
                     "version": c.get("version"), "frames": c.get("frames"),
                     "tiers": [t.split(" ")[0] for t in c.get("tiers") or []],
                     "channels": c.get("channels") or [], "superseded": False, "is_dataset": True},
    } for c in matched]
    return {"rules": rules, "match_counts": counts, "total": len(entries),
            "items": entries[:AUTO_SHOWN], "more": max(0, len(entries) - AUTO_SHOWN)}, {c["result_id"] for c in matched}


def _validate_rerun(raw):
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, dict):
        raise RequirementError(400, "invalid_requirement", "rerun must be an object or null")
    kind = raw.get("kind")
    if kind not in VALID_RERUN_KINDS:
        raise RequirementError(400, "invalid_requirement", f"unsupported rerun kind: {kind!r}")
    label = _clean_str(raw.get("label"), "rerun.label", max_len=64, required=False)
    out = {"kind": kind}
    if label:
        out["label"] = label
    if kind == "job_clone":
        jid = _clean_str(raw.get("job_id"), "rerun.job_id", max_len=32, required=True)
        if not JOB_ID_RE.fullmatch(jid):
            raise RequirementError(400, "invalid_requirement", f"invalid rerun job_id: {jid!r}")
        out["job_id"] = jid
        overrides = raw.get("overrides")
        if overrides is not None:
            if not isinstance(overrides, dict):
                raise RequirementError(400, "invalid_requirement", "rerun.overrides must be an object")
            if "exe" in overrides or "recovery_for" in overrides:
                raise RequirementError(400, "invalid_requirement", "rerun.overrides cannot set exe or recovery_for")
            out["overrides"] = overrides
    elif kind == "job_spec":
        spec = raw.get("spec")
        if not isinstance(spec, dict) or not isinstance(spec.get("bin"), str) or not spec["bin"].strip():
            raise RequirementError(400, "invalid_requirement", "rerun.spec must be a job spec object with bin")
        if spec.get("exe") or spec.get("recovery_for"):
            raise RequirementError(400, "invalid_requirement", "rerun.spec cannot set exe or recovery_for")
        out["spec"] = spec
    elif kind == "compact":
        rid = _clean_str(raw.get("result_id"), "rerun.result_id", max_len=160, required=True)
        out["result_id"] = rid
        options = raw.get("options")
        if options is not None:
            if not isinstance(options, dict):
                raise RequirementError(400, "invalid_requirement", "rerun.options must be an object")
            out["options"] = options
    elif kind == "storage":
        rid = _clean_str(raw.get("result_id"), "rerun.result_id", max_len=160, required=True)
        tid = _clean_str(raw.get("target_id"), "rerun.target_id", max_len=64, required=True)
        mode = raw.get("mode") or "sync"
        if mode != "sync":
            raise RequirementError(400, "invalid_requirement", "storage rerun only supports mode='sync'")
        out["result_id"] = rid
        out["target_id"] = tid
        out["mode"] = "sync"
    elif kind == "link":
        out["href"] = _validate_dash_href(raw.get("href"))
    return out


def validate_item(raw):
    if not isinstance(raw, dict):
        raise RequirementError(400, "invalid_requirement", "requirement item must be an object")
    item_id = _clean_str(raw.get("id"), "id", max_len=64, required=True)
    if not ITEM_ID_RE.fullmatch(item_id):
        raise RequirementError(400, "invalid_requirement", f"invalid requirement id: {item_id!r}")
    group = _clean_str(raw.get("group"), "group", max_len=80, required=True)
    title = _clean_str(raw.get("title"), "title", max_len=160, required=True)
    status = raw.get("status")
    if status not in VALID_STATUSES:
        raise RequirementError(400, "invalid_requirement", f"status must be one of {', '.join(VALID_STATUSES)}")
    fact = _clean_str(raw.get("fact"), "fact", max_len=160, required=False)
    group_order = _clean_int(raw.get("group_order"), "group_order", 0)
    item_order = _clean_int(raw.get("item_order"), "item_order", 0)
    evidence = _validate_evidence(raw.get("evidence"))
    rerun = _validate_rerun(raw.get("rerun"))
    auto = _validate_auto_evidence(raw.get("auto_evidence"))
    return {
        "auto_evidence": auto,
        "id": item_id,
        "group": group,
        "group_order": group_order,
        "item_order": item_order,
        "title": title,
        "status": status,
        "fact": fact,
        "evidence": evidence,
        "rerun": rerun,
    }


def _successor(value):
    """The result that replaced this one (the latest, when several did), or None."""
    if isinstance(value, (list, tuple)):
        return value[-1] if value else None
    return value or None


def evidence_warnings(status, evidence, auto=None):
    """Checks on a row's resolved evidence, so the page shows where it no longer matches what is delivered.

    no_evidence: marked met, yet nothing it cites exists and no rule selects a dataset for it.
    auto_rule_empty: an evidence rule matches no dataset in the delivery catalog.
    superseded_evidence: marked met on a dataset registration that a newer one has replaced.
    superseded_result: marked met on a plain result that a newer one has replaced.
    Which of the two applies follows the registered object (resolved.is_dataset), not the kind it was cited as.
    """
    found = [ev for ev in evidence if (ev.get("resolved") or {}).get("exists")]
    out = []
    # a catalog that could not be read says nothing about what the rules select: no verdict either way
    unreadable = bool(auto and auto.get("unavailable"))
    if status == "met" and not found and not (auto or {}).get("total") and not unreadable:
        out.append("no_evidence")
    if auto and not unreadable and any(n == 0 for n in auto["match_counts"]):
        out.append("auto_rule_empty")
    if status == "met":
        stale = [ev for ev in found if ev["kind"] in ("dataset", "result") and ev["resolved"].get("superseded")]
        # the registered object decides the type, whichever kind the row cited it under
        if any(ev["resolved"].get("is_dataset") for ev in stale):
            out.append("superseded_evidence")
        if any(not ev["resolved"].get("is_dataset") for ev in stale):
            out.append("superseded_result")
    vetoed = [
        ev for ev in found
        if ev["kind"] in ("dataset", "result")
        and ev["resolved"].get("is_dataset")
        and ev["resolved"].get("audit_status") in ("vetoed", "quarantined")
    ]
    if vetoed:
        out.append("vetoed_evidence")
    stale_signoff = [
        ev for ev in found
        if ev["kind"] in ("dataset", "result")
        and ev["resolved"].get("is_dataset")
        and ev["resolved"].get("audit_status") == "approved"
        and ev["resolved"].get("manifest_matches") is False
    ]
    if stale_signoff:
        out.append("stale_signoff_evidence")
    if status == "met":
        unverified = [
            ev for ev in found
            if ev["kind"] in ("dataset", "result")
            and ev["resolved"].get("is_dataset")
            and ev["resolved"].get("audit_status") in ("pending_redteam", "pending_vlm")
        ]
        if unverified:
            out.append("unverified_redteam_evidence")
    return out


def unlinked_datasets(catalog, cited_ids):
    """Current native-at-every-tier datasets (from the dataset catalog) that no row cites, grouped by game.
    Internal validation samples are counted apart (`internal`) instead of being listed as unlinked."""
    games, total, internal = [], 0, 0
    for group in (catalog.get("native") or {}).get("games") or []:
        rows = [{"result_id": d["result_id"], "name": d.get("name"), "version": d.get("version"),
                 "frames": d.get("frames"), "scene_names": d.get("scene_names") or []}
                for d in group.get("datasets") or [] if d["result_id"] not in cited_ids]
        if group["game"] in INTERNAL_GAMES:
            internal += len(rows)
        elif rows:
            games.append({"game": group["game"], "datasets": rows})
            total += len(rows)
    return {"schema_version": 1, "total": total, "internal": internal, "games": games}


class MeetingRequirements:
    """Durable requirements matrix backed by `_results/dataset_ops.sqlite3`."""

    def __init__(self, jobs, results):
        self.jobs = jobs
        self.results = results
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        self._lock = threading.RLock()
        self.catalog_ttl = CATALOG_TTL
        self._catalog_cache = (0.0, None)
        self._catalog_lock = threading.Lock()
        self._list_cache = dash_cache.SnapshotCache("requirements", self._compute_list_all, ttl_s=60.0)
        self._init_db()

    @contextmanager
    def _ref_commit_lock_ctx(self):
        lock = getattr(self.jobs, "_ref_commit_lock", None)
        if lock is None:
            yield
            return
        with lock:
            yield

    @contextmanager
    def _db(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            yield conn
        finally:
            conn.close()

    def _init_db(self):
        with self._lock, self._db() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS requirements (
                    id TEXT PRIMARY KEY,
                    group_name TEXT NOT NULL,
                    group_order INTEGER NOT NULL DEFAULT 0,
                    item_order INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    fact TEXT NOT NULL DEFAULT '',
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    rerun_json TEXT,
                    updated_at REAL NOT NULL,
                    updated_by TEXT NOT NULL
                )
                """
            )
            if "auto_evidence_json" not in {r["name"] for r in db.execute("PRAGMA table_info(requirements)")}:
                db.execute("ALTER TABLE requirements ADD COLUMN auto_evidence_json TEXT")
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS requirement_runs (
                    run_id TEXT PRIMARY KEY,
                    requirement_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    triggered_at REAL NOT NULL,
                    actor TEXT NOT NULL,
                    source_ref TEXT
                )
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_requirement_runs_req
                ON requirement_runs(requirement_id, triggered_at DESC)
                """
            )

    def _job_live(self, jid):
        try:
            remote = self.jobs.center.remote(jid) if getattr(self.jobs, "center", None) else None
            if remote:
                obs = remote.get("observation") or {}
                spec = (remote.get("request") or {}).get("spec") or {}
                return {
                    "exists": True,
                    "state": obs.get("state") or (obs.get("queue") or {}).get("state") or "queued",
                    "outcome": obs.get("outcome"),
                    "phase": obs.get("phase"),
                    "bin": obs.get("bin") or spec.get("bin"),
                    "label": obs.get("label") or spec.get("label"),
                    "ended": obs.get("ended"),
                }
            meta = self.jobs.status(jid)
            return {
                "exists": True,
                "state": meta.get("state"),
                "outcome": meta.get("outcome"),
                "phase": meta.get("phase"),
                "bin": meta.get("bin"),
                "label": meta.get("label"),
                "ended": meta.get("ended"),
            }
        except (KeyError, FileNotFoundError, OSError, ValueError):
            return {"exists": False}

    def _resolve_evidence(self, entry, specs_cache):
        kind, ref_id = entry["kind"], entry["id"]
        label = entry.get("label") or ""
        if kind == "dataset":
            href = "/dash/datasets#result=" + quote(ref_id, safe="")
            resolved = {"exists": False}
            try:
                rec = self.results.get(ref_id)
                manifest = rec.get("manifest") or {}
                ds = manifest.get("dataset") or {}
                resolved = {
                    "exists": True,
                    "title": manifest.get("title") or ds.get("name") or ref_id,
                    "dataset_name": ds.get("name"),
                    "version": ds.get("version"),
                    "pairing": ds.get("pairing"),
                    "frames": ds.get("frames"),
                    "superseded": bool(rec.get("superseded_by")),
                    "superseded_by": _successor(rec.get("superseded_by")),
                    "is_dataset": bool(manifest.get("dataset")),
                }
                if specs_cache is not None:
                    spec_wrap = specs_cache.get(ref_id)
                    spec = spec_wrap.get("specs") if spec_wrap and spec_wrap.get("has_manifest") else None
                    if spec:
                        if spec.get("frames") is not None:
                            resolved["frames"] = spec["frames"]
                        resolved["tiers"] = [t.get("label") or t.get("tier") for t in (spec.get("tiers") or [])]
                        resolved["channels"] = [c.get("label") or c.get("key") for c in (spec.get("channels") or [])]
                        qc = spec.get("qc") or {}
                        if qc.get("available"):
                            resolved["qc_verdict"] = qc.get("verdict")
                signoff_svc = getattr(self.jobs, "redteam_signoff", None)
                if signoff_svc is not None and resolved.get("is_dataset"):
                    try:
                        so = signoff_svc.get(ref_id, include_history=False)
                        resolved["audit_status"] = so.get("audit_status")
                        resolved["redteam_verdict"] = so.get("verdict")
                        resolved["manifest_matches"] = so.get("manifest_matches")
                    except (ResultError, KeyError, OSError, ValueError):
                        pass
            except (ResultError, KeyError, OSError, ValueError):
                pass
            return {**entry, "label": label or resolved.get("dataset_name") or resolved.get("title") or ref_id,
                    "href": href, "resolved": resolved}
        if kind == "result":
            href = "/dash/results#result=" + quote(ref_id, safe="")
            resolved = {"exists": False}
            try:
                rec = self.results.get(ref_id)
                resolved = {
                    "exists": True,
                    "title": (rec.get("manifest") or {}).get("title") or ref_id,
                    "outcome": (rec.get("manifest") or {}).get("outcome"),
                    "registered_at": rec.get("registered_at"),
                    "superseded": bool(rec.get("superseded_by")),
                    "superseded_by": _successor(rec.get("superseded_by")),
                    "is_dataset": bool((rec.get("manifest") or {}).get("dataset")),
                }
                signoff_svc = getattr(self.jobs, "redteam_signoff", None)
                if signoff_svc is not None and resolved.get("is_dataset"):
                    try:
                        so = signoff_svc.get(ref_id, include_history=False)
                        resolved["audit_status"] = so.get("audit_status")
                        resolved["redteam_verdict"] = so.get("verdict")
                        resolved["manifest_matches"] = so.get("manifest_matches")
                    except (ResultError, KeyError, OSError, ValueError):
                        pass
            except (ResultError, KeyError, OSError, ValueError):
                pass
            return {**entry, "label": label or resolved.get("title") or ref_id, "href": href, "resolved": resolved}
        if kind == "job":
            href = "/dash/jobs#job=" + quote(ref_id, safe="")
            resolved = self._job_live(ref_id)
            return {**entry, "label": label or resolved.get("label") or ref_id, "href": href, "resolved": resolved}
        if kind == "research":
            href = "/dash/research?" + urlencode({"kind": "research", "id": ref_id})
            resolved = {"exists": False}
            research = getattr(self.jobs, "research", None)
            if research is not None:
                try:
                    rec = research.get("research", ref_id)
                    data = rec.get("data") or {}
                    resolved = {
                        "exists": True,
                        "title": data.get("title") or ref_id,
                        "state": rec.get("state") or data.get("state"),
                    }
                except (KeyError, OSError, ValueError):
                    pass
            return {**entry, "label": label or resolved.get("title") or ref_id, "href": href, "resolved": resolved}
        if kind == "game":
            href = "/dash/games"
            resolved = {"exists": False}
            games = getattr(self.jobs, "games", None)
            if games is not None:
                try:
                    catalog = games.list().get("items") or []
                    hit = next((g for g in catalog if g.get("game_id") == ref_id), None)
                    if hit:
                        resolved = {"exists": True, "title": hit.get("title") or ref_id, "game_id": ref_id}
                except (OSError, ValueError, KeyError):
                    pass
            return {**entry, "label": label or resolved.get("title") or ref_id, "href": href, "resolved": resolved}
        return {**entry, "href": "/dash", "resolved": {"exists": False}}

    def _enrich_rerun(self, rerun):
        if not rerun:
            return None
        out = dict(rerun)
        kind = out["kind"]
        if kind == "job_clone":
            out["href"] = "/dash/jobs#job=" + quote(out["job_id"], safe="")
            out["source_job"] = self._job_live(out["job_id"])
            out["can_trigger"] = True
        elif kind == "job_spec":
            out["can_trigger"] = True
        elif kind == "compact":
            out["href"] = "/dash/datasets#result=" + quote(out["result_id"], safe="")
            out["can_trigger"] = getattr(self.jobs, "dataset_compact", None) is not None
        elif kind == "storage":
            out["href"] = "/dash/datasets#result=" + quote(out["result_id"], safe="")
            out["can_trigger"] = getattr(self.jobs, "dataset_storage", None) is not None
        elif kind == "link":
            out["can_trigger"] = False
        return out

    def _enrich_run(self, row):
        if row is None:
            return None
        jid = row["job_id"]
        live = self._job_live(jid)
        return {
            "run_id": row["run_id"],
            "requirement_id": row["requirement_id"],
            "job_id": jid,
            "href": "/dash/jobs#job=" + quote(jid, safe=""),
            "kind": row["kind"],
            "triggered_at": row["triggered_at"],
            "actor": row["actor"],
            "source_ref": row["source_ref"],
            "state": live.get("state"),
            "outcome": live.get("outcome"),
            "phase": live.get("phase"),
        }

    def _row_to_item(self, row, specs_cache, latest_run=None, cards=None):
        evidence_raw = json.loads(row["evidence_json"] or "[]")
        rerun_raw = json.loads(row["rerun_json"]) if row["rerun_json"] else None
        evidence = [self._resolve_evidence(ev, specs_cache) for ev in evidence_raw]
        auto, _ = self._auto_for(row, cards)
        return {
            "id": row["id"],
            "group": row["group_name"],
            "group_order": row["group_order"],
            "item_order": row["item_order"],
            "title": row["title"],
            "status": row["status"],
            "fact": row["fact"] or "",
            "evidence": evidence,
            "auto_evidence": auto,
            "warnings": evidence_warnings(row["status"], evidence, auto),
            "rerun": self._enrich_rerun(rerun_raw),
            "last_run": self._enrich_run(latest_run),
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"],
        }

    def _specs_index(self, rows):
        specs_svc = getattr(self.jobs, "dataset_specs", None)
        if specs_svc is None:
            return None
        needed = set()
        for row in rows:
            for ev in json.loads(row["evidence_json"] or "[]"):
                if ev.get("kind") == "dataset" and ev.get("id"):
                    needed.add(ev["id"])
        if not needed:
            return {}
        out = {}
        for rid in needed:
            try:
                out[rid] = specs_svc.get(rid)
            except (ResultError, KeyError, OSError, ValueError):
                pass
        return out

    def catalog(self):
        """The delivery catalog (what the page's rules select from), reused for a few seconds."""
        import dataset_catalog  # local: the catalog module reads the same services this one is built on
        with self._catalog_lock:
            stamp, value = self._catalog_cache
            if value is not None and time.monotonic() - stamp < self.catalog_ttl:
                return value
            value = dataset_catalog.collect(self.results, getattr(self.jobs, "dataset_specs", None))
            self._catalog_cache = (time.monotonic(), value)
            return value

    def _auto_for(self, row, catalog_cards_):
        rules = json.loads(row["auto_evidence_json"] or "[]")
        if not rules:
            return None, set()
        if catalog_cards_ is None:
            return {"rules": rules, "match_counts": [0] * len(rules), "total": 0, "items": [], "more": 0,
                    "unavailable": True}, set()
        return auto_evidence(rules, catalog_cards_)

    def _cards_if_needed(self, rows):
        if not any(row["auto_evidence_json"] and row["auto_evidence_json"] != "[]" for row in rows):
            return []
        try:
            return catalog_cards(self.catalog())
        except Exception:  # noqa: BLE001 - a catalog failure must not hide the whole matrix
            return None

    def cited_dataset_ids(self, catalog=None):
        with self._db() as db:
            rows = db.execute("SELECT evidence_json, auto_evidence_json FROM requirements").fetchall()
        # a dataset can be cited as kind "dataset" or as a "result" (a dataset is a registered result)
        ids = {ev["id"] for row in rows for ev in json.loads(row["evidence_json"] or "[]")
               if ev.get("kind") in ("dataset", "result") and ev.get("id")}
        if catalog is not None:
            cards = catalog_cards(catalog)
            for row in rows:
                if row["auto_evidence_json"]:
                    ids |= auto_evidence(json.loads(row["auto_evidence_json"]), cards)[1]
        return ids

    def invalidate_cache(self, *, async_refresh=False):
        with self._catalog_lock:
            self._catalog_cache = (0.0, None)
        if async_refresh:
            self._list_cache.invalidate(trigger_async=False)
        else:
            self._list_cache.clear()

    def list(self, *, group=None, status=None, cached=False, refresh=False):
        if cached and group is None and status is None:
            return self._list_cache.get(refresh=refresh, sync_refresh=False)
        if cached:
            base = self._list_cache.get(refresh=refresh, sync_refresh=False)
            items = [it for it in base["items"]
                     if (group is None or it["group"] == group)
                     and (status is None or it["status"] == status)]
            return {**base, "items": items}
        return self._compute_list_all(group=group, status=status)

    def _compute_list_all(self, *, group=None, status=None):
        with self._db() as db:
            rows = db.execute(
                """
                SELECT * FROM requirements
                ORDER BY group_order ASC, group_name ASC, item_order ASC, id ASC
                """
            ).fetchall()
            latest_runs = {}
            for r in db.execute(
                """
                SELECT r.* FROM requirement_runs r
                INNER JOIN (
                    SELECT requirement_id, MAX(triggered_at) AS max_t
                    FROM requirement_runs GROUP BY requirement_id
                ) m ON r.requirement_id = m.requirement_id AND r.triggered_at = m.max_t
                """
            ).fetchall():
                latest_runs[r["requirement_id"]] = r

        specs_cache = self._specs_index(rows)
        cards = self._cards_if_needed(rows)
        all_items = [self._row_to_item(row, specs_cache, latest_runs.get(row["id"]), cards) for row in rows]
        summary = {"total": len(all_items), **{s: 0 for s in VALID_STATUSES}}
        for item in all_items:
            if item["status"] in summary:
                summary[item["status"]] += 1

        filtered = all_items
        if group:
            filtered = [i for i in filtered if i["group"] == group]
        if status:
            if status not in VALID_STATUSES:
                raise RequirementError(400, "invalid_query", f"status must be one of {', '.join(VALID_STATUSES)}")
            filtered = [i for i in filtered if i["status"] == status]

        groups_map = {}
        groups = []
        for item in filtered:
            gname = item["group"]
            if gname not in groups_map:
                grp = {"name": gname, "order": item["group_order"], "items": []}
                groups_map[gname] = grp
                groups.append(grp)
            groups_map[gname]["items"].append(item)

        updated_at = max((i["updated_at"] for i in all_items), default=None)
        return {
            "schema_version": 1,
            "node_id": self.jobs.node_id,
            "updated_at": updated_at,
            "summary": summary,
            "groups": groups,
            "items": filtered,
        }

    def get(self, item_id):
        if not ITEM_ID_RE.fullmatch(item_id or ""):
            raise RequirementError(404, "requirement_not_found", f"no such requirement: {item_id}")
        with self._db() as db:
            row = db.execute("SELECT * FROM requirements WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise RequirementError(404, "requirement_not_found", f"no such requirement: {item_id}")
            run_rows = db.execute(
                """
                SELECT * FROM requirement_runs
                WHERE requirement_id = ?
                ORDER BY triggered_at DESC
                LIMIT 20
                """,
                (item_id,),
            ).fetchall()
        specs_cache = self._specs_index([row])
        item = self._row_to_item(row, specs_cache, run_rows[0] if run_rows else None, self._cards_if_needed([row]))
        item["runs"] = [self._enrich_run(r) for r in run_rows]
        return item

    def upsert(self, payload, *, actor="admin"):
        if not isinstance(payload, dict):
            raise RequirementError(400, "invalid_requirement", "body must be a JSON object")
        replace = bool(payload.get("replace"))
        if "items" in payload:
            raw_items = payload["items"]
            if not isinstance(raw_items, list) or len(raw_items) > MAX_ITEMS_BULK:
                raise RequirementError(400, "invalid_requirement", f"items must be a list of at most {MAX_ITEMS_BULK} entries")
        else:
            if replace:
                raise RequirementError(400, "invalid_requirement", "replace requires an items array")
            raw_items = [payload]

        cleaned = []
        seen_ids = set()
        for raw in raw_items:
            item = validate_item(raw)
            if item["id"] in seen_ids:
                raise RequirementError(400, "invalid_requirement", f"duplicate requirement id: {item['id']}")
            seen_ids.add(item["id"])
            cleaned.append(item)

        now = time.time()
        deleted = 0
        with self._ref_commit_lock_ctx(), self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if replace:
                    existing = [r["id"] for r in db.execute("SELECT id FROM requirements").fetchall()]
                    to_delete = [eid for eid in existing if eid not in seen_ids]
                    for eid in to_delete:
                        db.execute("DELETE FROM requirements WHERE id = ?", (eid,))
                        deleted += 1
                for item in cleaned:
                    db.execute(
                        """
                        INSERT INTO requirements
                            (id, group_name, group_order, item_order, title, status, fact,
                             evidence_json, rerun_json, updated_at, updated_by, auto_evidence_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            group_name=excluded.group_name,
                            group_order=excluded.group_order,
                            item_order=excluded.item_order,
                            title=excluded.title,
                            status=excluded.status,
                            fact=excluded.fact,
                            evidence_json=excluded.evidence_json,
                            rerun_json=excluded.rerun_json,
                            updated_at=excluded.updated_at,
                            updated_by=excluded.updated_by,
                            auto_evidence_json=COALESCE(excluded.auto_evidence_json, requirements.auto_evidence_json)
                        """,
                        (
                            item["id"],
                            item["group"],
                            item["group_order"],
                            item["item_order"],
                            item["title"],
                            item["status"],
                            item["fact"],
                            json.dumps(item["evidence"], ensure_ascii=False, separators=(",", ":")),
                            (json.dumps(item["rerun"], ensure_ascii=False, separators=(",", ":"))
                             if item["rerun"] is not None else None),
                            now,
                            actor,
                            (json.dumps(item["auto_evidence"], ensure_ascii=False, separators=(",", ":"))
                             if item["auto_evidence"] is not None else None),
                        ),
                    )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

        self.invalidate_cache()
        return {
            "updated": len(cleaned),
            "deleted": deleted,
            "items": [self.get(item["id"]) for item in cleaned],
        }

    def delete(self, item_id):
        if not ITEM_ID_RE.fullmatch(item_id or ""):
            raise RequirementError(404, "requirement_not_found", f"no such requirement: {item_id}")
        with self._ref_commit_lock_ctx(), self._lock, self._db() as db:
            cur = db.execute("DELETE FROM requirements WHERE id = ?", (item_id,))
            if cur.rowcount == 0:
                raise RequirementError(404, "requirement_not_found", f"no such requirement: {item_id}")
        self.invalidate_cache()
        return {"deleted": True, "id": item_id}

    def _source_job_spec(self, job_id):
        # 1. Center target record (covers remote jobs & selected-phone jobs)
        center = getattr(self.jobs, "center", None)
        if center is not None and getattr(center, "targets", None) is not None:
            record = center.targets.get(job_id)
            if record and isinstance((record.get("request") or {}).get("spec"), dict):
                return dict(record["request"]["spec"])
        # 2. Local queue row
        queue = getattr(getattr(self.jobs, "dispatch", None), "queue", None)
        if queue is not None:
            row = queue.get(job_id)
            if row and isinstance(row.get("spec"), dict):
                return dict(row["spec"])
        # 3. Fallback to meta.json via status()
        try:
            meta = self.jobs.status(job_id)
        except (KeyError, FileNotFoundError) as exc:
            raise RequirementError(404, "source_job_not_found", f"source job not found: {job_id}") from exc
        return {k: meta[k] for k in CLONE_FIELDS if k in meta and meta[k] is not None}

    def rerun(self, item_id, body=None, *, actor="admin", request_id=None):
        if body is not None and not isinstance(body, dict):
            raise RequirementError(400, "invalid_request", "rerun body must be a JSON object")
        body = body or {}
        with self._db() as db:
            row = db.execute("SELECT * FROM requirements WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise RequirementError(404, "requirement_not_found", f"no such requirement: {item_id}")
        rerun = json.loads(row["rerun_json"]) if row["rerun_json"] else None
        if not rerun:
            raise RequirementError(409, "rerun_not_configured", f"requirement {item_id} has no rerun entry")

        kind = rerun["kind"]
        source_ref = None
        if kind == "link":
            raise RequirementError(409, "rerun_not_triggerable", "link rerun opens a page rather than starting a job")

        if kind == "compact":
            compact_svc = getattr(self.jobs, "dataset_compact", None)
            if compact_svc is None:
                raise RequirementError(503, "compact_unavailable", "dataset compact service is unavailable")
            opts = {**(rerun.get("options") or {}), **(body.get("options") or {})}
            started = compact_svc.start(rerun["result_id"], opts, actor=actor, request_id=request_id)
            jid = (started.get("job") or {}).get("id") or started.get("job_id")
            source_ref = rerun["result_id"]
            job_obj = started
        elif kind == "storage":
            storage_svc = getattr(self.jobs, "dataset_storage", None)
            if storage_svc is None:
                raise RequirementError(503, "storage_unavailable", "dataset storage service is unavailable")
            started = storage_svc.start(
                rerun["result_id"],
                rerun["target_id"],
                "sync",
                actor=actor,
                request_id=request_id,
            )
            jid = (started.get("job") or {}).get("id") or started.get("job_id")
            source_ref = f"{rerun['result_id']}@{rerun['target_id']}"
            job_obj = started
        elif kind == "job_clone":
            src_id = rerun["job_id"]
            base_spec = self._source_job_spec(src_id)
            spec = {k: base_spec[k] for k in CLONE_FIELDS if k in base_spec and base_spec[k] is not None}
            overrides = {**(rerun.get("overrides") or {}), **(body.get("overrides") or {})}
            if "exe" in overrides or "recovery_for" in overrides:
                raise RequirementError(400, "invalid_request", "overrides cannot set exe or recovery_for")
            spec.update(overrides)
            if not spec.get("label"):
                spec["label"] = f"rerun:{item_id}"
            job_obj = self.jobs.start(spec, b"", request_id=request_id)
            jid = job_obj["id"]
            source_ref = src_id
        elif kind == "job_spec":
            spec = dict(rerun["spec"])
            overrides = body.get("overrides") or {}
            if not isinstance(overrides, dict) or "exe" in overrides or "recovery_for" in overrides:
                raise RequirementError(400, "invalid_request", "invalid overrides")
            spec.update(overrides)
            if not spec.get("label"):
                spec["label"] = f"rerun:{item_id}"
            job_obj = self.jobs.start(spec, b"", request_id=request_id)
            jid = job_obj["id"]
            source_ref = spec.get("bin")
        else:
            raise RequirementError(400, "invalid_requirement", f"unsupported rerun kind: {kind}")

        run_id = secrets.token_hex(6)
        now = time.time()
        with self._ref_commit_lock_ctx(), self._lock, self._db() as db:
            db.execute(
                """
                INSERT INTO requirement_runs
                    (run_id, requirement_id, job_id, kind, triggered_at, actor, source_ref)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, item_id, jid, kind, now, actor, source_ref),
            )
            run_row = db.execute("SELECT * FROM requirement_runs WHERE run_id = ?", (run_id,)).fetchone()
        self.invalidate_cache()

        return {
            "requirement_id": item_id,
            "job_id": jid,
            "job_url": "/dash/jobs#job=" + quote(jid, safe=""),
            "job": job_obj,
            "run": self._enrich_run(run_row),
        }
