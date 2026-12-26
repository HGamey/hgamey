"""Platform-enforced red-team signoff registry and delivery replica gate.

Enforces hard separation of duties (signer_actor != producer_actor) and fails closed
for replica delivery targets (e.g. office-win) until an independent red-team signer
records a PASS verdict bound to the dataset's exact manifest SHA-256.
"""
from contextlib import contextmanager
import hashlib
import json
import os
import re
import sqlite3
import threading
import time

from artifact_io import SafeRoot, describe_file, matches_persisted_stamp, stamp
from node_results import ResultError, encoded, identifier

SCHEMA_VERSION = 1
VALID_VERDICTS = ("PASS", "VETO", "PENDING_VLM")
VERDICT_TO_STATUS = {
    "PASS": "approved",
    "VETO": "vetoed",
    "PENDING_VLM": "pending_vlm",
}
DEFAULT_AUDIT_STATUS = "pending_redteam"
PASS_ALLOWED_GATE_VALUES = frozenset({"PASS", "OK", "SKIP", "N/A", "NOT_APPLICABLE"})
BLOCKING_GATE_VALUES = frozenset({"FAIL", "VETO", "ERROR", "REJECT", "INCOMPLETE", "PENDING_VLM"})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
GATE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
GATE_VAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/ -]{0,63}$")


def _live_manifest_sha_from_row(results, man, obs_list, *, prefetched_targets=None, source_cache=None):
    """Compute live dataset-manifest SHA-256 directly from an already-fetched `(manifest, observations)` row.

    Matches `compute_manifest_sha256` + `results.source(rid, "dataset-manifest")` semantics (including
    live `os.fstat` stamp drift detection and `jobs._sha_cache` reuse) with ZERO per-row SQLite queries
    when `prefetched_targets` is supplied (batch-loaded via `job_targets.get_many`).
    For remote `job_output` rows, opens the already-landed center file directly first (avoiding redundant
    `ensure_file` / `targets.get` lookups on `final=False` or newly-finished remote jobs) and only falls
    back to `ensure_file(..., record=rec)` when the local file is absent.
    Returns `None` when the underlying file is missing, changed after registration, or unreadable.
    """
    if not isinstance(man, dict):
        return None
    sources = man.get("sources")
    pair = None
    if isinstance(sources, list) and isinstance(obs_list, list):
        pair = next(
            ((s, o) for s, o in zip(sources, obs_list) if isinstance(s, dict) and s.get("name") == "dataset-manifest"),
            None,
        )
    if pair is None:
        return hashlib.sha256(encoded(man).encode("utf-8")).hexdigest()
    source, obs = pair
    if not isinstance(obs, dict):
        return None
    kind = source.get("kind")
    if kind == "imported_json":
        return obs.get("sha256")
    if kind not in {"job_output", "attachment"} or not obs.get("stamp"):
        return None
    cache_key = None
    if source_cache is not None:
        locator = (source.get("job_id"), source.get("path")) if kind == "job_output" else (source.get("attachment_id"),)
        cache_key = (kind, locator, tuple(obs["stamp"]), obs.get("sha256"))
        if cache_key in source_cache:
            return source_cache[cache_key]
    res_sha = None
    try:
        if kind == "job_output" and prefetched_targets is not None:
            center = results.jobs.center
            jid = source["job_id"]
            path = source["path"]
            rel_out = jid + "/out/" + path
            try:
                stream = center.artifacts.store.open_file(rel_out)
            except FileNotFoundError:
                rec = prefetched_targets.get(jid)
                if rec and rec.get("execution_node_id") != center.local.node_id:
                    center.artifacts.ensure_file(jid, path, record=rec)
                    stream = center.artifacts.store.open_file(rel_out)
                else:
                    raise
        else:
            stream = results._open_source(source)
        with stream:
            before = stamp(os.fstat(stream.fileno()))
            if matches_persisted_stamp(before, obs["stamp"]):
                info = describe_file(stream, results.jobs._sha_cache, results.jobs._out_guard)
                if stream.artifact_stamp == before and (not obs.get("sha256") or info["sha256"] == obs["sha256"]):
                    res_sha = info["sha256"]
    except (OSError, ValueError, ResultError):
        res_sha = None
    if source_cache is not None and cache_key is not None:
        source_cache[cache_key] = res_sha
    return res_sha


def compute_manifest_sha256(results, rid):
    """Compute canonical SHA-256 for a registered dataset result.

    Uses the exact bytes of the registered `dataset-manifest` job output when present
    (matching offline audit tools' `dataset-manifest.json` hash), falling back to the
    canonical encoded result manifest JSON when no `dataset-manifest` source exists.
    """
    rid = identifier(rid)
    try:
        stream, _ = results.source(rid, "dataset-manifest")
    except ResultError as err:
        if err.code != "source_not_found":
            raise
        raw = encoded(results.manifest(rid)).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
    digest = hashlib.sha256()
    with stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _job_actor(jobs, jid, *, jobs_dir=None):
    if not jid:
        return None
    if jobs is not None:
        try:
            dispatch = getattr(jobs, "dispatch", None)
            queue = getattr(dispatch, "queue", None)
            row = queue.get(jid) if queue is not None else None
            if row and isinstance(row.get("spec"), dict) and row["spec"].get("actor_id"):
                return str(row["spec"]["actor_id"]).strip() or None
        except Exception:  # noqa: BLE001
            pass
        try:
            center = getattr(jobs, "center", None)
            target = center.targets.get(jid) if center is not None else None
            spec = ((target or {}).get("request") or {}).get("spec") or {}
            if spec.get("actor_id"):
                return str(spec["actor_id"]).strip() or None
        except Exception:  # noqa: BLE001
            pass
        if jobs_dir is None:
            jobs_dir = getattr(jobs, "dir", None)
    if jobs_dir:
        meta_path = os.path.join(jobs_dir, str(jid), "meta.json")
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            if isinstance(meta, dict):
                act = meta.get("actor_id") or ((meta.get("spec") or {}).get("actor_id") if isinstance(meta.get("spec"), dict) else None)
                if isinstance(act, str) and act.strip():
                    return act.strip()
        except (OSError, ValueError):
            pass
    return None


def _read_dataset_manifest_doc(results, rid):
    try:
        stream, info = results.source(rid, "dataset-manifest")
    except ResultError:
        return None
    with stream:
        if info.get("size", 0) > (64 << 20):
            return None
        try:
            doc = json.loads(stream.read().decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
    return doc if isinstance(doc, dict) else None


def _source_compact_parent(results, rid, *, doc=None):
    if doc is None:
        doc = _read_dataset_manifest_doc(results, rid)
    if not isinstance(doc, dict):
        return None
    compact = doc.get("compact")
    src_rid = compact.get("source_result_id") if isinstance(compact, dict) else None
    return src_rid if isinstance(src_rid, str) and src_rid.strip() else None


def _manifest_job_ids(doc):
    """Extract all capture/source job IDs declared inside a dataset-manifest.json."""
    if not isinstance(doc, dict):
        return []
    out = []
    seen = set()

    def add(val):
        if isinstance(val, str):
            clean = val.strip()
            if clean and clean not in seen:
                seen.add(clean)
                out.append(clean)

    for jid in doc.get("jobs") or []:
        add(jid)
    for frame in doc.get("frames") or []:
        if isinstance(frame, dict):
            add(frame.get("job"))
    return out


def collect_producer_actors(results, rid, *, jobs=None, jobs_dir=None, extra_actors=()):
    """Collect all producer actors across result provenance, capture jobs, and full compact parent chain."""
    rid = identifier(rid)
    seen = []

    def add(actor):
        if isinstance(actor, str):
            clean = actor.strip()
            if clean and clean not in ("auto",) and clean not in seen:
                seen.append(clean)

    for act in extra_actors:
        add(act)

    cur = rid
    visited = set()
    for _ in range(64):
        if not cur or cur in visited:
            break
        visited.add(cur)
        try:
            rrow = results._row(cur)
        except ResultError:
            break
        try:
            prov = json.loads(rrow["provenance"] or "{}")
        except ValueError:
            prov = {}
        add(prov.get("registered_by"))
        add(_job_actor(jobs, rrow["job_id"], jobs_dir=jobs_dir))
        doc = _read_dataset_manifest_doc(results, cur)
        for cap_jid in _manifest_job_ids(doc):
            add(_job_actor(jobs, cap_jid, jobs_dir=jobs_dir))
        cur = _source_compact_parent(results, cur, doc=doc)
    return seen


def verify_delivery_db(db_path, results, rid, *, jobs_dir=None):
    """Fail-closed worker-side check directly against `dataset_ops.sqlite3` before writing a delivery target.

    Prevents TOCTOU races where a dataset is VETOed or mutated between sync enqueue and worker write.
    """
    rid = identifier(rid)
    src_manifest = results.manifest(rid)
    if not src_manifest.get("dataset"):
        return False, "not_a_dataset", "该结果不是数据集", {}
    if not os.path.isfile(db_path):
        return False, "redteam_signoff_required", "中心红队签字库不存在，拒绝写入交付目标", {}
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        has_tbl = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dataset_redteam_signoffs'"
        ).fetchone()
        if not has_tbl:
            return False, "redteam_signoff_required", "中心红队签字表未初始化，拒绝写入交付目标", {}
        row = db.execute(
            "SELECT * FROM dataset_redteam_signoffs WHERE result_id=?", (rid,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        return (
            False,
            "redteam_signoff_required",
            f"红队硬闸拦截（Worker复核）：数据集 {rid} 缺少独立红队签字 PASS，禁止写入交付目标",
            {},
        )
    status = row["audit_status"]
    verdict = row["verdict"]
    rec = dict(row)
    if status == "vetoed" or verdict == "VETO":
        return False, "dataset_vetoed", f"红队硬闸拦截（Worker复核）：数据集 {rid} 已被红队 VETO，中止写入交付目标", rec
    if status != "approved" or verdict != "PASS":
        return (
            False,
            "redteam_signoff_required",
            f"红队硬闸拦截（Worker复核）：数据集 {rid} 当前状态为 {status}，禁止写入交付目标",
            rec,
        )
    live_sha = compute_manifest_sha256(results, rid)
    if not row["manifest_sha256"] or row["manifest_sha256"] != live_sha:
        return (
            False,
            "manifest_sha256_mismatch",
            f"红队硬闸拦截（Worker复核）：数据集 {rid} 清单 SHA-256 与签字摘要不匹配，中止写入交付目标",
            rec,
        )
    signer = (row["signer_actor"] or "").strip()
    producers = collect_producer_actors(
        results, rid, jobs_dir=jobs_dir, extra_actors=([row["producer_actor"]] if row["producer_actor"] else ())
    )
    if not signer or signer == "auto" or signer in producers:
        return (
            False,
            "self_signoff_forbidden",
            f"产审分离硬锁拦截（Worker复核）：签字人 {signer!r} 与生产者冲突，中止写入交付目标",
            rec,
        )
    return True, None, None, rec


class RedTeamSignoff:
    """Durable red-team signoff and audit log backed by `_results/dataset_ops.sqlite3`."""

    def __init__(self, jobs, results):
        self.jobs = jobs
        self.results = results
        self._lock = threading.RLock()
        root = SafeRoot(jobs.data_root)
        try:
            root.mkdir("_results")
        finally:
            root.close()
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        with self._db(True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS dataset_redteam_signoffs (
                result_id TEXT PRIMARY KEY,
                audit_status TEXT NOT NULL,
                verdict TEXT,
                signer_actor TEXT,
                producer_actor TEXT,
                manifest_sha256 TEXT,
                audit_git_commit TEXT,
                gate_verdicts_json TEXT,
                note TEXT,
                updated_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS dataset_redteam_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                result_id TEXT NOT NULL,
                verdict TEXT NOT NULL,
                audit_status TEXT NOT NULL,
                signer_actor TEXT NOT NULL,
                producer_actor TEXT,
                manifest_sha256 TEXT NOT NULL,
                audit_git_commit TEXT NOT NULL,
                gate_verdicts_json TEXT NOT NULL,
                note TEXT,
                at REAL NOT NULL
            )""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS dataset_redteam_audit_by_result "
                "ON dataset_redteam_audit_log(result_id, id DESC)"
            )

    @contextmanager
    def _ref_commit_lock_ctx(self):
        lock = getattr(self.jobs, "_ref_commit_lock", None)
        if lock is None:
            yield
            return
        with lock:
            yield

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

    def producer_actors(self, rid):
        """Return ordered list of all known producer actors for `rid` (capture jobs + full compact chain)."""
        rid = identifier(rid)
        extra = []
        with self._db() as db:
            row = db.execute(
                "SELECT producer_actor FROM dataset_redteam_signoffs WHERE result_id=?", (rid,)
            ).fetchone()
            if row and row["producer_actor"]:
                extra.append(row["producer_actor"])
        return collect_producer_actors(self.results, rid, jobs=self.jobs, extra_actors=extra)

    def on_dataset_registered(self, rid, *, producer_actor=None):
        """Record initial `pending_redteam` state when a dataset result is registered."""
        rid = identifier(rid)
        try:
            manifest_doc = self.results.manifest(rid)
        except ResultError:
            return None
        if not manifest_doc.get("dataset"):
            return None
        producer = (producer_actor or "").strip() or None
        if producer is None:
            producers = self.producer_actors(rid)
            producer = producers[0] if producers else None
        now = time.time()
        with self._lock, self._db(True) as db:
            existing = db.execute(
                "SELECT result_id, producer_actor FROM dataset_redteam_signoffs WHERE result_id=?",
                (rid,),
            ).fetchone()
            if existing is None:
                db.execute(
                    """INSERT INTO dataset_redteam_signoffs
                       (result_id, audit_status, verdict, signer_actor, producer_actor,
                        manifest_sha256, audit_git_commit, gate_verdicts_json, note, updated_at)
                       VALUES (?, ?, NULL, NULL, ?, NULL, NULL, NULL, NULL, ?)""",
                    (rid, DEFAULT_AUDIT_STATUS, producer, now),
                )
            elif not existing["producer_actor"] and producer:
                db.execute(
                    "UPDATE dataset_redteam_signoffs SET producer_actor=? WHERE result_id=?",
                    (producer, rid),
                )
        return self.get(rid)

    def signoff(self, rid, payload, *, signer_actor):
        """Record an independent red-team signoff verdict for a registered dataset."""
        rid = identifier(rid)
        if not isinstance(signer_actor, str) or not signer_actor.strip() or signer_actor.strip() == "auto":
            raise ResultError(403, "invalid_signer", "红队签字人身份无效")
        signer = signer_actor.strip()
        if not isinstance(payload, dict):
            raise ValueError("redteam signoff request must be a JSON object")
        allowed = {"verdict", "manifest_sha256", "audit_git_commit", "gate_verdicts", "note", "override_veto"}
        unknown = set(payload) - allowed
        if unknown:
            raise ValueError("unsupported redteam signoff field(s): " + ", ".join(sorted(unknown)))
        override_veto = payload.get("override_veto", False)
        if not isinstance(override_veto, bool):
            raise ValueError("override_veto must be a boolean")

        verdict = payload.get("verdict")
        if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
            raise ValueError(f"verdict must be one of {', '.join(VALID_VERDICTS)}")

        req_sha = payload.get("manifest_sha256")
        if not isinstance(req_sha, str) or not SHA256_RE.fullmatch(req_sha.strip().lower()):
            raise ValueError("manifest_sha256 must be a 64-character lowercase hex SHA-256 digest")
        req_sha = req_sha.strip().lower()

        git_commit = payload.get("audit_git_commit")
        if not isinstance(git_commit, str) or not COMMIT_RE.fullmatch(git_commit.strip().lower()):
            raise ValueError("audit_git_commit must be a 7-40 character lowercase hex git commit SHA")
        git_commit = git_commit.strip().lower()

        gate_verdicts = payload.get("gate_verdicts")
        if not isinstance(gate_verdicts, dict) or not gate_verdicts or len(gate_verdicts) > 64:
            raise ValueError("gate_verdicts must be a non-empty object of at most 64 gate verdicts")
        clean_gates = {}
        for k, v in gate_verdicts.items():
            if not isinstance(k, str) or not GATE_KEY_RE.fullmatch(k.strip()):
                raise ValueError(f"invalid gate name: {k!r}")
            if not isinstance(v, str) or not GATE_VAL_RE.fullmatch(v.strip()):
                raise ValueError(f"invalid gate verdict for {k}: {v!r}")
            clean_gates[k.strip()] = v.strip()
        if verdict == "PASS":
            non_pass_gates = [
                f"{k}={v}" for k, v in clean_gates.items() if v.upper() not in PASS_ALLOWED_GATE_VALUES
            ]
            if non_pass_gates:
                raise ResultError(
                    400,
                    "inconsistent_gate_verdicts",
                    "verdict=PASS 仅允许全门禁为 PASS/OK/SKIP/N/A，已拦截：" + ", ".join(sorted(non_pass_gates)),
                )

        note = payload.get("note")
        if note is not None:
            if not isinstance(note, str) or len(note) > 2000 or "\x00" in note:
                raise ValueError("note must be a string of at most 2000 characters")
            note = note.strip() or None

        src_manifest = self.results.manifest(rid)
        if not src_manifest.get("dataset"):
            raise ResultError(409, "not_a_dataset", "该结果不是数据集，不能进行红队签字")

        producers = self.producer_actors(rid)
        if signer in producers:
            raise ResultError(
                403,
                "self_signoff_forbidden",
                f"产审分离硬锁：数据生产者 {signer} 禁止签发自己的红队放行结论",
            )
        primary_producer = producers[0] if producers else None

        actual_sha = compute_manifest_sha256(self.results, rid)
        if req_sha != actual_sha:
            raise ResultError(
                409,
                "manifest_sha256_mismatch",
                f"提交的 manifest_sha256 ({req_sha[:12]}) 与中心当前清单摘要 ({actual_sha[:12]}) 不一致",
                extra={"expected_manifest_sha256": actual_sha, "provided_manifest_sha256": req_sha},
            )

        audit_status = VERDICT_TO_STATUS[verdict]
        now = time.time()
        gates_json = json.dumps(clean_gates, ensure_ascii=False, sort_keys=True)
        with self._ref_commit_lock_ctx(), self._lock, self._db(True) as db:
            prev = db.execute(
                "SELECT audit_status, verdict, signer_actor FROM dataset_redteam_signoffs WHERE result_id=?",
                (rid,),
            ).fetchone()
            if prev is not None and prev["audit_status"] == "vetoed" and verdict != "VETO":
                if not override_veto or not note:
                    raise ResultError(
                        409,
                        "veto_override_required",
                        f"数据集 {rid} 已被 {prev['signer_actor'] or 'redteam'} VETO，不可静默覆写为 {verdict}；"
                        "如需推翻须显式传 override_veto=true 并填写非空 note 说明新证据",
                    )
                note = f"[override_veto prev_signer={prev['signer_actor'] or 'unknown'}] {note}"
            db.execute(
                """INSERT INTO dataset_redteam_signoffs
                   (result_id, audit_status, verdict, signer_actor, producer_actor,
                    manifest_sha256, audit_git_commit, gate_verdicts_json, note, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(result_id) DO UPDATE SET
                     audit_status=excluded.audit_status,
                     verdict=excluded.verdict,
                     signer_actor=excluded.signer_actor,
                     producer_actor=COALESCE(dataset_redteam_signoffs.producer_actor, excluded.producer_actor),
                     manifest_sha256=excluded.manifest_sha256,
                     audit_git_commit=excluded.audit_git_commit,
                     gate_verdicts_json=excluded.gate_verdicts_json,
                     note=excluded.note,
                     updated_at=excluded.updated_at""",
                (rid, audit_status, verdict, signer, primary_producer, actual_sha, git_commit, gates_json, note, now),
            )
            db.execute(
                """INSERT INTO dataset_redteam_audit_log
                   (result_id, verdict, audit_status, signer_actor, producer_actor,
                    manifest_sha256, audit_git_commit, gate_verdicts_json, note, at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (rid, verdict, audit_status, signer, primary_producer, actual_sha, git_commit, gates_json, note, now),
            )
        return self.get(rid)

    def get(self, rid, *, include_history=True):
        """Read current red-team signoff record and live manifest match status for `rid`."""
        rid = identifier(rid)
        src_manifest = self.results.manifest(rid)
        is_dataset = bool(src_manifest.get("dataset"))
        current_sha = None
        if is_dataset:
            try:
                current_sha = compute_manifest_sha256(self.results, rid)
            except (ResultError, OSError, ValueError):
                current_sha = None
        producers = self.producer_actors(rid) if is_dataset else []
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM dataset_redteam_signoffs WHERE result_id=?", (rid,)
            ).fetchone()
            hist_rows = (
                db.execute(
                    "SELECT * FROM dataset_redteam_audit_log WHERE result_id=? ORDER BY id DESC LIMIT 50",
                    (rid,),
                ).fetchall()
                if include_history
                else []
            )
        if row is None:
            out = {
                "schema_version": SCHEMA_VERSION,
                "result_id": rid,
                "is_dataset": is_dataset,
                "audit_status": DEFAULT_AUDIT_STATUS if is_dataset else None,
                "verdict": None,
                "signer_actor": None,
                "producer_actor": producers[0] if producers else None,
                "producer_actors": producers,
                "manifest_sha256": None,
                "current_manifest_sha256": current_sha,
                "manifest_matches": False,
                "audit_git_commit": None,
                "gate_verdicts": {},
                "note": None,
                "updated_at": None,
            }
        else:
            stored_sha = row["manifest_sha256"]
            matches = bool(stored_sha and current_sha and stored_sha == current_sha)
            out = {
                "schema_version": SCHEMA_VERSION,
                "result_id": rid,
                "is_dataset": is_dataset,
                "audit_status": row["audit_status"],
                "verdict": row["verdict"],
                "signer_actor": row["signer_actor"],
                "producer_actor": row["producer_actor"] or (producers[0] if producers else None),
                "producer_actors": producers,
                "manifest_sha256": stored_sha,
                "current_manifest_sha256": current_sha,
                "manifest_matches": matches,
                "audit_git_commit": row["audit_git_commit"],
                "gate_verdicts": json.loads(row["gate_verdicts_json"] or "{}"),
                "note": row["note"],
                "updated_at": row["updated_at"],
            }
        if include_history:
            out["history"] = [
                {
                    "id": h["id"],
                    "verdict": h["verdict"],
                    "audit_status": h["audit_status"],
                    "signer_actor": h["signer_actor"],
                    "producer_actor": h["producer_actor"],
                    "manifest_sha256": h["manifest_sha256"],
                    "audit_git_commit": h["audit_git_commit"],
                    "gate_verdicts": json.loads(h["gate_verdicts_json"] or "{}"),
                    "note": h["note"],
                    "at": h["at"],
                }
                for h in hist_rows
            ]
        return out

    def status_summary_map(self, rids=None):
        """Lightweight DB-only map of `{result_id: {audit_status, verdict, signer_actor, manifest_sha256, manifest_matches, audit_git_commit, gate_verdicts, note, updated_at}}`."""
        with self._db() as db:
            if rids is not None:
                clean = [r for r in rids if isinstance(r, str) and r]
                if not clean:
                    return {}
                rows = []
                for idx in range(0, len(clean), 500):
                    chunk = clean[idx:idx + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows.extend(
                        db.execute(
                            f"SELECT result_id, audit_status, verdict, signer_actor, manifest_sha256, "
                            f"audit_git_commit, gate_verdicts_json, note, updated_at "
                            f"FROM dataset_redteam_signoffs WHERE result_id IN ({placeholders})",
                            chunk,
                        ).fetchall()
                    )
            else:
                rows = db.execute(
                    "SELECT result_id, audit_status, verdict, signer_actor, manifest_sha256, "
                    "audit_git_commit, gate_verdicts_json, note, updated_at "
                    "FROM dataset_redteam_signoffs"
                ).fetchall()
        # Batch-load `(manifest, observations)` and deduplicated source `job_targets` in <=500-var chunks
        # (O(1) SQLite queries total, ZERO per-row `results._row()` or `targets.get()` N+1) and verify
        # live dataset-manifest file stamps against disk via `_live_manifest_sha_from_row`.
        parsed_rows = {}
        source_job_ids = []
        if rows and self.results is not None:
            want = [r["result_id"] for r in rows if r["manifest_sha256"]]
            try:
                with self.results._db() as rdb:
                    for idx in range(0, len(want), 500):
                        chunk = want[idx:idx + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        for rr in rdb.execute(
                            f"SELECT result_id, manifest, observations FROM results WHERE result_id IN ({placeholders})",
                            chunk,
                        ).fetchall():
                            man = json.loads(rr["manifest"] or "{}")
                            obs_list = json.loads(rr["observations"] or "[]")
                            parsed_rows[rr["result_id"]] = (man, obs_list)
                            sources = man.get("sources") if isinstance(man, dict) else None
                            if isinstance(sources, list):
                                for src in sources:
                                    if (isinstance(src, dict) and src.get("name") == "dataset-manifest"
                                            and src.get("kind") == "job_output" and src.get("job_id")):
                                        source_job_ids.append(src["job_id"])
                                        break
            except (OSError, ValueError, sqlite3.Error):
                pass
        prefetched_targets = None
        if source_job_ids and self.results is not None:
            center = getattr(getattr(self.results, "jobs", None), "center", None)
            targets_store = getattr(center, "targets", None)
            if targets_store is not None and hasattr(targets_store, "get_many"):
                try:
                    prefetched_targets = targets_store.get_many(source_job_ids)
                except (OSError, ValueError, sqlite3.Error):
                    prefetched_targets = None
        out = {}
        source_cache = {}
        for r in rows:
            rid = r["result_id"]
            signed_sha = r["manifest_sha256"]
            cur_sha = None
            if signed_sha and self.results is not None and rid in parsed_rows:
                try:
                    man, obs_list = parsed_rows[rid]
                    cur_sha = _live_manifest_sha_from_row(
                        self.results,
                        man,
                        obs_list,
                        prefetched_targets=prefetched_targets,
                        source_cache=source_cache,
                    )
                except (OSError, ValueError):
                    cur_sha = None
            matches = bool(signed_sha and cur_sha and signed_sha == cur_sha)
            try:
                gates = json.loads(r["gate_verdicts_json"] or "{}")
            except ValueError:
                gates = {}
            out[rid] = {
                "audit_status": r["audit_status"],
                "verdict": r["verdict"],
                "signer_actor": r["signer_actor"],
                "manifest_sha256": signed_sha,
                "manifest_matches": matches,
                "audit_git_commit": r["audit_git_commit"],
                "gate_verdicts": gates if isinstance(gates, dict) else {},
                "note": r["note"],
                "updated_at": r["updated_at"],
                "signed_at": r["updated_at"] if r["verdict"] else None,
            }
        return out

    def check_replica_allowed(self, rid):
        """Fail-closed gate for replica delivery targets (e.g. office-win).

        Returns (allowed: bool, code: str | None, reason: str | None, record: dict).
        """
        rec = self.get(rid, include_history=False)
        if not rec["is_dataset"]:
            return False, "not_a_dataset", "该结果不是数据集", rec
        status = rec["audit_status"]
        if status == "vetoed":
            return False, "dataset_vetoed", "该数据集已被红队 VETO 否决，禁止同步至交付副本", rec
        if status != "approved" or rec["verdict"] != "PASS":
            return (
                False,
                "redteam_signoff_required",
                f"红队硬闸拦截：数据集 {rid} 当前状态为 {status}，必须经独立红队签字 PASS 后才允许同步至交付副本",
                rec,
            )
        if not rec["manifest_matches"]:
            return (
                False,
                "manifest_sha256_mismatch",
                f"红队硬闸拦截：数据集 {rid} 清单 SHA-256 与红队签字摘要不匹配（或清单不可读），禁止同步至交付副本",
                rec,
            )
        signer = rec.get("signer_actor")
        if not signer or signer in (rec.get("producer_actors") or []):
            return (
                False,
                "self_signoff_forbidden",
                f"产审分离硬锁拦截：签字人 {signer!r} 与数据生产者冲突，禁止同步至交付副本",
                rec,
            )
        return True, None, None, rec
