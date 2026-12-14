"""Discard unreferenced finished job outputs (`_jobs/<id>/out`) with strict reference/lease guards,
durable audit logging, and a size-sorted listing of unreferenced job outputs."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import threading
import time

from artifact_io import SafeRoot
import job_runtime
import node_lease

JOB_ID_RE = re.compile(r"[0-9a-f]{12}\Z")
JOB_REF_RE = re.compile(r"job:([0-9a-f]{12}):")
FREE_JOB_ID_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-f]{12})(?![0-9a-fA-F])")
ATTACHMENT_META_RE = re.compile(r"([0-9a-f]{32})\.json\Z")
_NON_JOB_ID_PREFIXES = frozenset({"n", "jd", "op", "req", "d", "f", "r"})
_TEXT_ATTACHMENT_TYPES = frozenset({"application/json", "text/plain", "image/svg+xml"})
_RESEARCH_KIND_LABELS = {
    "research": "研究",
    "direction": "方向",
    "request": "请求",
    "feedback": "反馈",
    "note": "留言",
}
DISCARD_SCHEMA = "hgamey/job-output-discard@1"
MANIFEST_READ_LIMIT = 128 << 20
ATTACHMENT_READ_LIMIT = 16 << 20
ACTIVE_QUEUE_STATES = {"preparing", "queued", "claimed", "blocked"}


class DiscardError(Exception):
    def __init__(self, status, code, message, extra=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}

    @property
    def payload(self):
        return {"code": self.code, "error": self.message, **self.extra}


def _validate_job_id(jid):
    if not isinstance(jid, str) or not JOB_ID_RE.fullmatch(jid):
        raise ValueError("job_id must be a 12-character lowercase hex string")
    return jid


def _validate_note(note):
    if note is None:
        return None
    if not isinstance(note, str) or "\x00" in note or len(note) > 1000:
        raise ValueError("note must be a string up to 1000 characters")
    cleaned = note.strip()
    return cleaned or None


def _dir_size_and_files(path):
    """Fast non-symlink-following walk returning `(total_bytes, file_count)` under `path`."""
    total_bytes = 0
    file_count = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    mode = st.st_mode
                    if stat.S_ISREG(mode):
                        file_count += 1
                        total_bytes += st.st_size
                    elif stat.S_ISDIR(mode):
                        stack.append(entry.path)
        except OSError:
            continue
    return total_bytes, file_count


def _extract_text_job_ids(text):
    """Extract 12-hex job IDs from structured strings or prose (including `job:<id>:` and bare IDs),
    skipping prefixed non-job platform IDs such as `n-<12hex>`, `jd-<12hex>`, `op-<12hex>`."""
    if not isinstance(text, str) or not text:
        return set()
    found = set(JOB_REF_RE.findall(text))
    for match in FREE_JOB_ID_RE.finditer(text):
        start = match.start()
        if start >= 2 and text[start - 1] == "-":
            p = start - 2
            while p > 0 and text[p - 1].isalpha():
                p -= 1
            prefix = text[p:start - 1].lower()
            if prefix in _NON_JOB_ID_PREFIXES and (p == 0 or text[p - 1] not in ("_", "-") and not text[p - 1].isalnum()):
                continue
        found.add(match.group(1))
    return found


def _extract_manifest_job_refs(raw_bytes, source_name):
    """Strictly parse a dataset-manifest or previews JSON document and extract all referenced 12-hex job IDs.
    Raises ValueError/UnicodeDecodeError if the file cannot be decoded or parsed as a JSON object."""
    text = raw_bytes.decode("utf-8")
    doc = json.loads(text)
    if not isinstance(doc, dict):
        raise ValueError(f"{source_name} JSON 根节点不是对象")
    found = set(JOB_REF_RE.findall(text))
    jobs_list = doc.get("jobs")
    if isinstance(jobs_list, list):
        for jid in jobs_list:
            if isinstance(jid, str) and JOB_ID_RE.fullmatch(jid):
                found.add(jid)
    for key in ("frames", "excluded_frames"):
        items = doc.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    jid = item.get("job")
                    if isinstance(jid, str) and JOB_ID_RE.fullmatch(jid):
                        found.add(jid)
    return frozenset(found)


class JobDiscard:
    """Center/node service for listing unreferenced job outputs and discarding them safely."""

    def __init__(self, jobs, results):
        self.jobs = jobs
        self.results = results
        self._guard = threading.Lock()
        self._ref_cache = {}   # (rid, source_name, src_jid, path, mtime_ns, size) -> frozenset(job_ids)
        self._attachment_ref_cache = {}  # (att_id, mtime_ns, size) -> frozenset(job_ids)
        self._size_cache = {}  # (jid, ended, out_mtime_ns) -> (out_bytes, out_files)
        root = SafeRoot(jobs.data_root)
        try:
            root.mkdir("_results")
        finally:
            root.close()
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        with self._db(True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS job_output_discards (
                discard_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                at REAL NOT NULL,
                actor TEXT NOT NULL,
                deleted_files INTEGER NOT NULL,
                deleted_bytes INTEGER NOT NULL,
                note TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS job_output_discards_by_job ON job_output_discards(job_id, at DESC)")
            rows = db.execute("SELECT * FROM job_output_discards ORDER BY at ASC").fetchall()
        self._discarded_by_id = {r["job_id"]: self._row_to_record(r) for r in rows}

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

    @staticmethod
    def _row_to_record(row):
        return {
            "discard_id": row["discard_id"],
            "job_id": row["job_id"],
            "at": row["at"],
            "actor": row["actor"],
            "deleted_files": row["deleted_files"],
            "deleted_bytes": row["deleted_bytes"],
            "note": row["note"],
        }

    def latest_discard(self, jid):
        """Return latest discard audit record for `jid` (O(1) memory cache backed by SQLite & marker file)."""
        if not isinstance(jid, str) or not JOB_ID_RE.fullmatch(jid):
            return None
        with self._guard:
            cached = self._discarded_by_id.get(jid)
        if cached is not None:
            return dict(cached)
        marker = Path(self.jobs.dir) / jid / "output_discarded.json"
        if marker.is_file() and not marker.is_symlink():
            try:
                doc = json.loads(marker.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and doc.get("job_id") == jid:
                    rec = {
                        "discard_id": doc.get("discard_id"),
                        "job_id": jid,
                        "at": doc.get("at"),
                        "actor": doc.get("actor"),
                        "deleted_files": int(doc.get("deleted_files") or 0),
                        "deleted_bytes": int(doc.get("deleted_bytes") or 0),
                        "note": doc.get("note"),
                    }
                    with self._guard:
                        self._discarded_by_id[jid] = rec
                    return dict(rec)
            except (OSError, ValueError, TypeError):
                pass
        return None

    def _recent_discards(self, limit=20):
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM job_output_discards ORDER BY at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def _read_manifest_source_refs(self, rid, src_name, src_jid, src_path):
        """Return `(frozenset_of_job_ids, error_reason_or_None)`. Never silently return empty on error."""
        try:
            with self.jobs.center.artifacts.open_output(src_jid, src_path) as stream:
                st = os.fstat(stream.fileno())
                if st.st_size > MANIFEST_READ_LIMIT:
                    return frozenset(), f"来源 {src_name} 超过读取上限（{st.st_size} > {MANIFEST_READ_LIMIT} 字节）"
                cache_key = (rid, src_name, src_jid, src_path, st.st_mtime_ns, st.st_size)
                with self._guard:
                    cached = self._ref_cache.get(cache_key)
                if cached is not None:
                    return cached, None
                raw = stream.read(MANIFEST_READ_LIMIT + 1)
                if len(raw) > MANIFEST_READ_LIMIT:
                    return frozenset(), f"来源 {src_name} 实际读取超过上限（>{MANIFEST_READ_LIMIT} 字节）"
        except FileNotFoundError:
            return frozenset(), f"来源 {src_name} 文件缺失（{src_jid}:{src_path}）"
        except (OSError, ValueError) as exc:
            return frozenset(), f"来源 {src_name} 无法读取：{exc}"
        try:
            refs = _extract_manifest_job_refs(raw, src_name)
        except (UnicodeDecodeError, ValueError) as exc:
            return frozenset(), f"来源 {src_name} 解析失败：{exc}"
        with self._guard:
            if len(self._ref_cache) >= 2048:
                self._ref_cache.clear()
            self._ref_cache[cache_key] = refs
        return refs, None

    def _read_text_attachment_refs(self, att_id, payload_path, filename):
        """Return `(frozenset_of_job_ids, error_reason_or_None)` for a text-based research attachment."""
        try:
            st = os.stat(payload_path)
            if not stat.S_ISREG(st.st_mode):
                return frozenset(), f"附件 {filename} 不是普通文件"
            if st.st_size > ATTACHMENT_READ_LIMIT:
                return frozenset(), f"附件 {filename} 超过读取上限（{st.st_size} > {ATTACHMENT_READ_LIMIT} 字节）"
            cache_key = (att_id, st.st_mtime_ns, st.st_size)
            with self._guard:
                cached = self._attachment_ref_cache.get(cache_key)
            if cached is not None:
                return cached, None
            with open(payload_path, "rb") as fh:
                raw = fh.read(ATTACHMENT_READ_LIMIT + 1)
            if len(raw) > ATTACHMENT_READ_LIMIT:
                return frozenset(), f"附件 {filename} 实际读取超过上限（>{ATTACHMENT_READ_LIMIT} 字节）"
            text = raw.decode("utf-8")
        except FileNotFoundError:
            return frozenset(), f"附件内容文件缺失（{filename}）"
        except (OSError, UnicodeDecodeError) as exc:
            return frozenset(), f"附件 {filename} 无法读取或解码：{exc}"
        refs = frozenset(_extract_text_job_ids(text))
        with self._guard:
            if len(self._attachment_ref_cache) >= 2048:
                self._attachment_ref_cache.clear()
            self._attachment_ref_cache[cache_key] = refs
        return refs, None

    def _collect_result_refs(self, add_ref, add_unknown):
        if self.results is None:
            return
        try:
            with self.results._db() as db:
                rows = db.execute("SELECT result_id, job_id, manifest FROM results").fetchall()
        except (sqlite3.Error, OSError) as exc:
            add_unknown(kind="result", ref_id="results", source="results-db", reason=f"结果数据库无法读取：{exc}")
            return

        for row in rows:
            rid = row["result_id"]
            if row["job_id"]:
                add_ref(row["job_id"], kind="result", ref_id=rid, reason="结果产出作业")
            manifest_raw = row["manifest"] or ""
            if isinstance(manifest_raw, str):
                for match_jid in JOB_REF_RE.findall(manifest_raw):
                    add_ref(match_jid, kind="result", ref_id=rid, reason="结果记录引用")
            try:
                doc = json.loads(manifest_raw)
                if not isinstance(doc, dict):
                    raise ValueError("结果记录根节点不是对象")
            except (ValueError, TypeError) as exc:
                add_unknown(
                    kind="result", ref_id=rid, source="result-manifest",
                    job_id=row["job_id"], path=None, reason=f"结果记录 JSON 解析失败：{exc}",
                )
                continue
            if doc.get("job_id"):
                add_ref(doc["job_id"], kind="result", ref_id=rid, reason="结果产出作业")
            for src in doc.get("sources") or []:
                if not isinstance(src, dict) or src.get("kind") != "job_output":
                    continue
                src_jid = src.get("job_id")
                src_name = str(src.get("name") or "job_output")
                src_path = str(src.get("path") or "")
                if src_jid:
                    add_ref(src_jid, kind="result", ref_id=rid, reason=f"结果来源 {src_name}")
                if src_jid and src_path and (
                    src_name in ("dataset-manifest", "previews")
                    or src_path.endswith(("dataset-manifest.json", "previews.json"))
                ):
                    found_refs, err = self._read_manifest_source_refs(rid, src_name, src_jid, src_path)
                    if err is not None:
                        add_unknown(
                            kind="result", ref_id=rid, source=src_name,
                            job_id=src_jid, path=src_path, reason=err,
                        )
                    else:
                        for ref_jid in found_refs:
                            add_ref(ref_jid, kind="result", ref_id=rid, reason=f"清单 {src_name} 引用")

    def _collect_gray_layer_refs(self, add_ref, add_unknown):
        try:
            with self._db() as db:
                has_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gray_layer_versions'"
                ).fetchone()
                if not has_table:
                    return
                rows = db.execute(
                    "SELECT layer_id, evidence_jobs_json, note FROM gray_layer_versions"
                ).fetchall()
        except (sqlite3.Error, OSError) as exc:
            add_unknown(
                kind="gray_layer", ref_id="gray_layer_versions", source="dataset_ops.sqlite3",
                reason=f"灰层版本表无法读取：{exc}",
            )
            return

        for row in rows:
            lid = row["layer_id"]
            raw_ev = row["evidence_jobs_json"]
            try:
                ev_list = json.loads(raw_ev if raw_ev is not None else "[]")
                if not isinstance(ev_list, list):
                    raise ValueError("evidence_jobs_json 不是数组")
                for item in ev_list:
                    if not isinstance(item, str) or not JOB_ID_RE.fullmatch(item.strip()):
                        raise ValueError(f"非法的灰层证据作业 ID：{item!r}")
                    add_ref(item.strip(), kind="gray_layer", ref_id=lid, reason="灰层回归证据")
            except (ValueError, TypeError) as exc:
                add_unknown(
                    kind="gray_layer", ref_id=lid, source="gray_layer_versions",
                    reason=f"灰层版本 {lid} 证据字段解析失败：{exc}",
                )
            for jid in _extract_text_job_ids(row["note"] or ""):
                add_ref(jid, kind="gray_layer", ref_id=lid, reason="灰层说明引用")

    def _collect_requirement_refs(self, add_ref, add_unknown):
        try:
            with self._db() as db:
                tables = {
                    r[0] for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('requirements', 'requirement_runs')"
                    ).fetchall()
                }
                req_rows = (
                    db.execute("SELECT id, title, fact, evidence_json, rerun_json FROM requirements").fetchall()
                    if "requirements" in tables else []
                )
                run_rows = (
                    db.execute("SELECT run_id, requirement_id, job_id, kind FROM requirement_runs").fetchall()
                    if "requirement_runs" in tables else []
                )
        except (sqlite3.Error, OSError) as exc:
            add_unknown(
                kind="requirement", ref_id="requirements", source="dataset_ops.sqlite3",
                reason=f"要求对照表无法读取：{exc}",
            )
            return

        for row in req_rows:
            req_id = row["id"]
            title = (row["title"] or "").strip()
            try:
                ev_list = json.loads(row["evidence_json"] or "[]")
                if not isinstance(ev_list, list):
                    raise ValueError("evidence_json 不是数组")
                for item in ev_list:
                    if not isinstance(item, dict):
                        raise ValueError("evidence 项不是对象")
                    if item.get("kind") == "job":
                        jid = item.get("id")
                        if not isinstance(jid, str) or not JOB_ID_RE.fullmatch(jid):
                            raise ValueError(f"非法的作业证据 ID：{jid!r}")
                        lbl = (item.get("label") or title or req_id).strip()
                        add_ref(jid, kind="requirement", ref_id=req_id, reason=f"要求对照证据（{lbl}）")
            except (ValueError, TypeError) as exc:
                add_unknown(
                    kind="requirement", ref_id=req_id, source="requirements",
                    reason=f"要求对照 {req_id} 证据字段解析失败：{exc}",
                )

            rerun_raw = row["rerun_json"]
            if rerun_raw:
                try:
                    rerun = json.loads(rerun_raw)
                    if not isinstance(rerun, dict):
                        raise ValueError("rerun_json 不是对象")
                    if rerun.get("job_id"):
                        add_ref(rerun["job_id"], kind="requirement", ref_id=req_id, reason="要求对照重跑模板作业")
                except (ValueError, TypeError) as exc:
                    add_unknown(
                        kind="requirement", ref_id=req_id, source="requirements-rerun",
                        reason=f"要求对照 {req_id} 重跑配置解析失败：{exc}",
                    )
                for jid in _extract_text_job_ids(rerun_raw):
                    add_ref(jid, kind="requirement", ref_id=req_id, reason="要求对照重跑配置引用")

            for jid in _extract_text_job_ids(row["fact"] or ""):
                add_ref(jid, kind="requirement", ref_id=req_id, reason="要求对照事实引用")

        for row in run_rows:
            add_ref(
                row["job_id"], kind="requirement", ref_id=row["requirement_id"],
                reason=f"要求对照触发作业（{row['kind']}）",
            )

    def _collect_research_refs(self, add_ref, add_unknown):
        research_dir = os.path.join(self.jobs.data_root, "_research")
        rdb_path = os.path.join(research_dir, "state.sqlite3")
        att_dir = os.path.join(research_dir, "attachments")
        referenced_attachments = {}  # att_id -> owner_label

        if os.path.exists(rdb_path) or getattr(self.jobs, "research", None) is not None:
            try:
                db = sqlite3.connect(rdb_path, timeout=10)
                db.row_factory = sqlite3.Row
                try:
                    rev_rows = db.execute(
                        "SELECT kind, id, revision, research_id, data, bindings, observations FROM revisions"
                    ).fetchall()
                    op_rows = db.execute("SELECT id, request, receipt FROM operations").fetchall()
                finally:
                    db.close()
            except (sqlite3.Error, OSError) as exc:
                add_unknown(
                    kind="research", ref_id="state.sqlite3", source="research-db",
                    reason=f"研究数据库无法读取：{exc}",
                )
                rev_rows = []
                op_rows = []

            for row in rev_rows:
                rkind = row["kind"] or "unknown"
                oid = row["id"] or ""
                rev = row["revision"]
                ref_id = f"{rkind}:{oid}"
                klabel = _RESEARCH_KIND_LABELS.get(rkind, rkind)
                data_raw = row["data"] or ""
                try:
                    doc = json.loads(data_raw)
                    if not isinstance(doc, dict):
                        raise ValueError("研究记录 data 根节点不是对象")
                except (ValueError, TypeError) as exc:
                    add_unknown(
                        kind="research", ref_id=f"{ref_id}@r{rev}", source="research-revision",
                        reason=f"研究{klabel} {oid} r{rev} JSON 解析失败：{exc}",
                    )
                    doc = None

                if doc is not None:
                    for ref in doc.get("evidence_refs") or []:
                        if not isinstance(ref, dict):
                            continue
                        if ref.get("kind") == "job" and ref.get("job_id"):
                            add_ref(ref["job_id"], kind="research", ref_id=ref_id, reason=f"研究{klabel}证据引用")
                        elif ref.get("kind") == "attachment" and isinstance(ref.get("attachment_id"), str):
                            referenced_attachments.setdefault(ref["attachment_id"], f"{ref_id}@r{rev}")
                    based_on = doc.get("based_on")
                    if isinstance(based_on, dict) and based_on.get("job_id"):
                        add_ref(based_on["job_id"], kind="research", ref_id=ref_id, reason=f"研究{klabel} based_on 引用")

                for jid in _extract_text_job_ids(data_raw):
                    add_ref(jid, kind="research", ref_id=ref_id, reason=f"研究{klabel}内容引用")

                for col_name in ("bindings", "observations"):
                    col_raw = row[col_name]
                    if not col_raw:
                        continue
                    try:
                        json.loads(col_raw)
                    except (ValueError, TypeError) as exc:
                        add_unknown(
                            kind="research", ref_id=f"{ref_id}@r{rev}", source=f"research-{col_name}",
                            reason=f"研究{klabel} {oid} r{rev} {col_name} 解析失败：{exc}",
                        )
                    for jid in _extract_text_job_ids(col_raw):
                        add_ref(jid, kind="research", ref_id=ref_id, reason=f"研究{klabel} {col_name} 引用")

            for row in op_rows:
                op_id = row["id"] or ""
                op_ref_id = f"operation:{op_id}"
                for col_name in ("request", "receipt"):
                    raw = row[col_name]
                    if not raw:
                        continue
                    try:
                        json.loads(raw)
                    except (ValueError, TypeError) as exc:
                        add_unknown(
                            kind="research", ref_id=op_ref_id, source=f"research-operation-{col_name}",
                            reason=f"研究操作 {op_id} {col_name} 解析失败：{exc}",
                        )
                    for jid in _extract_text_job_ids(raw):
                        add_ref(jid, kind="research", ref_id=op_ref_id, reason="研究操作记录引用")

        if os.path.exists(att_dir) or referenced_attachments:
            if not os.path.isdir(att_dir):
                add_unknown(
                    kind="research", ref_id="attachments", source="research-attachments",
                    reason="研究附件目录缺失或不可访问",
                )
                return
            seen_att_ids = set()
            try:
                entries = list(os.scandir(att_dir))
            except OSError as exc:
                add_unknown(
                    kind="research", ref_id="attachments", source="research-attachments",
                    reason=f"研究附件目录无法扫描：{exc}",
                )
                return
            for entry in entries:
                match = ATTACHMENT_META_RE.fullmatch(entry.name)
                if not match:
                    continue
                att_id = match.group(1)
                seen_att_ids.add(att_id)
                att_ref_id = f"attachment:{att_id}"
                try:
                    with open(entry.path, encoding="utf-8") as fh:
                        meta = json.load(fh)
                    if not isinstance(meta, dict):
                        raise ValueError("附件元数据不是对象")
                except (OSError, ValueError) as exc:
                    add_unknown(
                        kind="research", ref_id=att_ref_id, source="research-attachment",
                        reason=f"研究附件元数据 {att_id}.json 无法读取或解析：{exc}",
                    )
                    continue
                filename = str(meta.get("filename") or att_id)
                ctype = str(meta.get("content_type") or "")
                for jid in _extract_text_job_ids(filename):
                    add_ref(jid, kind="research", ref_id=att_ref_id, reason=f"研究附件文件名（{filename}）")
                if ctype in _TEXT_ATTACHMENT_TYPES:
                    payload_path = os.path.join(att_dir, att_id)
                    att_refs, err = self._read_text_attachment_refs(att_id, payload_path, filename)
                    if err is not None:
                        add_unknown(
                            kind="research", ref_id=att_ref_id, source="research-attachment",
                            reason=err,
                        )
                    else:
                        for jid in att_refs:
                            add_ref(jid, kind="research", ref_id=att_ref_id, reason=f"研究附件内容（{filename}）")
            for missing_id, owner in sorted(referenced_attachments.items()):
                if missing_id not in seen_att_ids:
                    add_unknown(
                        kind="research", ref_id=f"attachment:{missing_id}", source="research-attachment",
                        reason=f"被 {owner} 引用的研究附件元数据缺失",
                    )

    def _referenced_jobs(self):
        """Return `(refs_by_job, unknown_references)` across ALL platform reference sources:
        registered results (including superseded versions), gray-layer versions, research
        revisions/notes/attachments/operations, and meeting requirements.
        Any unreadable/corrupted/over-limit source is recorded in `unknown_references` so discard fails closed."""
        refs = {}
        unknown = []

        def add_ref(jid, *, kind, ref_id, reason):
            if not isinstance(jid, str) or not JOB_ID_RE.fullmatch(jid):
                return
            items = refs.setdefault(jid, [])
            entry = {"kind": kind, "id": ref_id, "reason": reason}
            if kind == "result":
                entry["result_id"] = ref_id
            if entry not in items:
                items.append(entry)

        def add_unknown(*, kind, ref_id, source, reason, job_id=None, path=None):
            unknown.append({
                "kind": kind,
                "id": ref_id,
                "result_id": ref_id if kind == "result" else f"{kind}:{ref_id}",
                "source": source,
                "job_id": job_id,
                "path": path,
                "reason": reason,
            })

        self._collect_result_refs(add_ref, add_unknown)
        self._collect_gray_layer_refs(add_ref, add_unknown)
        self._collect_requirement_refs(add_ref, add_unknown)
        self._collect_research_refs(add_ref, add_unknown)
        return refs, unknown

    def _lease_holder_jobs(self, *, refresh=False):
        holders = set()
        try:
            snap = self.jobs.leases.snapshot(refresh=refresh)
        except Exception:
            return holders
        for entry in (snap or {}).get("entries") or []:
            if not isinstance(entry, dict):
                continue
            for key in ("job_id", "owner", "holder"):
                val = entry.get(key)
                if isinstance(val, str) and JOB_ID_RE.fullmatch(val):
                    holders.add(val)
        return holders

    def _check_active_or_leased(self, jid):
        """Raise DiscardError(409) if `jid` is active, queued, blocked, syncing, or holds a lease."""
        row = self.jobs.dispatch.queue.get(jid)
        if row is not None and row["state"] != "done":
            raise DiscardError(
                409, "job_active",
                f"作业仍处于队列状态 {row['state']}（运行、排队或保留资源占用），不能丢弃输出",
            )
        try:
            if job_runtime.runner_alive(self.jobs._read_root, jid):
                raise DiscardError(409, "job_running", "作业进程仍在运行，不能丢弃输出")
        except (OSError, ValueError):
            pass

        try:
            status = self.jobs.status(jid)
        except (KeyError, FileNotFoundError):
            if not (Path(self.jobs.dir) / jid).is_dir():
                raise DiscardError(404, "job_not_found", f"未找到作业 {jid}")
            status = None

        if isinstance(status, dict):
            if status.get("state") != "finished":
                raise DiscardError(
                    409, "job_running",
                    f"作业尚未结束（当前状态：{status.get('state')}），不能丢弃输出",
                )
            if (status.get("execution") or {}).get("worker_alive") is True:
                raise DiscardError(409, "job_running", "作业 worker 仍在运行，不能丢弃输出")
            sync_st = (status.get("artifacts_sync") or {}).get("status")
            if sync_st in ("pending", "copying"):
                raise DiscardError(409, "job_syncing", "作业输出仍在同步中，不能丢弃输出")

        receipts = node_lease.job_lease_receipts(self.jobs._read_root, jid)
        for entry in receipts.get("entries") or []:
            if entry.get("state") in ("active", "retained"):
                raise DiscardError(
                    409, "job_holds_lease",
                    f"作业仍持有或保留设备租约（{entry.get('lease_id') or entry.get('state')}），不能丢弃输出",
                )

        if jid in self._lease_holder_jobs(refresh=True):
            raise DiscardError(409, "job_holds_lease", "作业当前持有宿主设备租约，不能丢弃输出")

    def discard(self, jid, confirm_job_id, *, note=None, actor="admin"):
        jid = _validate_job_id(jid)
        cleaned_note = _validate_note(note)
        if confirm_job_id != jid:
            raise DiscardError(
                400, "confirmation_required",
                "丢弃作业输出必须显式确认 confirm_job_id 且与路径作业 ID 一致",
            )

        jobs_root = Path(self.jobs.dir).resolve()
        job_dir = Path(self.jobs.dir) / jid
        if not job_dir.is_dir() or job_dir.is_symlink():
            raise DiscardError(404, "job_not_found", f"未找到作业目录 {jid}")
        if job_dir.resolve().parent != jobs_root:
            raise DiscardError(400, "invalid_job_dir", "非法作业目录")

        # 1. Refuse if running, queued, blocked, syncing, or holding any lease.
        self._check_active_or_leased(jid)

        # 2. Refuse if referenced by ANY registered result, gray-layer version, research record,
        #    or requirement evidence, OR if ANY reference source is unknown (fail-closed!).
        refs_map, unknown_refs = self._referenced_jobs()
        refs = refs_map.get(jid)
        if refs:
            def _fmt_ref(r):
                kind = r.get("kind")
                rid = r.get("id") or r.get("result_id") or ""
                prefix = {
                    "result": f"结果 {rid}",
                    "gray_layer": f"灰层版本 {rid}",
                    "research": f"研究 {rid}",
                    "requirement": f"要求对照 {rid}",
                }.get(kind, rid)
                return f"{prefix}（{r['reason']}）"
            sample = "、".join(_fmt_ref(r) for r in refs[:5])
            if len(refs) > 5:
                sample += f" 等共 {len(refs)} 项"
            raise DiscardError(
                409, "job_referenced",
                f"该作业仍被平台记录引用，不能丢弃输出：{sample}",
                extra={"references": refs[:20]},
            )
        if unknown_refs:
            sample = "、".join(f"{u['result_id']}（{u['reason']}）" for u in unknown_refs[:5])
            if len(unknown_refs) > 5:
                sample += f" 等共 {len(unknown_refs)} 项"
            raise DiscardError(
                409, "references_unknown",
                f"存在引用未知的平台记录，无法排除其引用了作业 {jid}，拒绝丢弃：{sample}",
                extra={"unknown_references": unknown_refs[:50]},
            )

        # 3. Validate and wipe contents of `_jobs/<jid>/out/` (keep `out/` as an empty dir,
        #    and keep meta.json / runner.log / etc. outside `out/` intact).
        out_dir = job_dir / "out"
        already = self.latest_discard(jid)
        if out_dir.exists() or os.path.lexists(out_dir):
            st = os.lstat(out_dir)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise DiscardError(409, "invalid_out_dir", "作业输出路径不是普通目录，拒绝删除")
            if out_dir.resolve().parent != job_dir.resolve():
                raise DiscardError(409, "invalid_out_dir", "作业输出目录越界，拒绝删除")
            entries = list(os.scandir(out_dir))
            if not entries and already is not None:
                raise DiscardError(409, "already_discarded", "该作业的输出已经丢弃")
            deleted_bytes, deleted_files = _dir_size_and_files(str(out_dir))
            for entry in entries:
                p = Path(entry.path)
                est = os.lstat(p)
                if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
                    shutil.rmtree(p)
                else:
                    os.unlink(p)
        else:
            if already is not None:
                raise DiscardError(409, "already_discarded", "该作业的输出已经丢弃")
            deleted_bytes, deleted_files = 0, 0
            out_dir.mkdir(mode=0o700, exist_ok=True)

        now = time.time()
        discard_id = "jd-" + secrets.token_hex(6)
        record = {
            "schema": DISCARD_SCHEMA,
            "discard_id": discard_id,
            "job_id": jid,
            "at": now,
            "actor": actor or "admin",
            "deleted_files": deleted_files,
            "deleted_bytes": deleted_bytes,
            "note": cleaned_note,
        }

        with self._db(True) as db:
            db.execute(
                """INSERT INTO job_output_discards (discard_id, job_id, at, actor, deleted_files, deleted_bytes, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (discard_id, jid, now, record["actor"], deleted_files, deleted_bytes, cleaned_note),
            )

        # Write small marker file next to meta.json so the job directory itself documents why out/ is empty.
        marker = job_dir / "output_discarded.json"
        payload = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".output_discarded.", dir=str(job_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, marker)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        with self._guard:
            self._discarded_by_id[jid] = {k: v for k, v in record.items() if k != "schema"}
            for k in [k for k in self._size_cache if k[0] == jid]:
                self._size_cache.pop(k, None)

        return {
            "schema_version": 1,
            **{k: v for k, v in record.items() if k != "schema"},
        }

    def list_unreferenced(self, *, min_bytes=0, limit=100, include_empty=False):
        if type(min_bytes) is not int or min_bytes < 0:
            raise ValueError("min_bytes must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")

        refs, unknown_refs = self._referenced_jobs()
        lease_holders = self._lease_holder_jobs(refresh=False)

        with self._db() as db:
            disc_rows = db.execute("SELECT job_id FROM job_output_discards").fetchall()
            recent_rows = db.execute(
                "SELECT * FROM job_output_discards ORDER BY at DESC LIMIT 20"
            ).fetchall()
        discarded_ids = {r["job_id"] for r in disc_rows}
        recent_discards = [self._row_to_record(r) for r in recent_rows]

        queue = self.jobs.dispatch.queue
        queue_by_id = {}
        with queue._transaction() as db:
            qrows = db.execute("SELECT * FROM jobs").fetchall()
        for raw_row in qrows:
            row = queue._row(raw_row)
            queue_by_id[row["job_id"]] = row

        scanned_jobs = 0
        referenced_count = 0
        active_count = 0
        discarded_count = 0
        candidates = []

        try:
            entries = list(os.scandir(self.jobs.dir))
        except OSError:
            entries = []

        for entry in entries:
            jid = entry.name
            if not JOB_ID_RE.fullmatch(jid):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            scanned_jobs += 1

            qrow = queue_by_id.get(jid)
            if qrow is not None and qrow["state"] != "done":
                active_count += 1
                continue
            if jid in lease_holders:
                active_count += 1
                continue

            # Read lightweight meta from queue projection first, fallback to meta.json.
            meta_bin = None
            meta_label = None
            meta_outcome = None
            meta_started = None
            meta_ended = None
            meta_state = None
            if qrow is not None:
                spec = qrow.get("spec") or {}
                proj = qrow.get("status_projection") or {}
                meta_bin = spec.get("bin")
                meta_label = spec.get("label")
                meta_outcome = proj.get("outcome")
                meta_started = qrow.get("submitted_at")
                meta_ended = proj.get("ended")
                meta_state = proj.get("state") or "finished"
            meta_path = os.path.join(entry.path, "meta.json")
            if meta_ended is None or meta_bin is None or qrow is None:
                try:
                    with open(meta_path, encoding="utf-8") as fh:
                        m = json.load(fh)
                    if isinstance(m, dict):
                        meta_bin = meta_bin or m.get("bin")
                        meta_label = meta_label if meta_label is not None else m.get("label")
                        meta_outcome = meta_outcome or m.get("outcome")
                        meta_started = meta_started if meta_started is not None else m.get("started")
                        meta_ended = meta_ended if meta_ended is not None else m.get("ended")
                        meta_state = m.get("state") or meta_state
                except (OSError, ValueError):
                    pass

            if meta_state not in (None, "finished"):
                active_count += 1
                continue

            if jid in refs:
                referenced_count += 1
                continue

            out_path = os.path.join(entry.path, "out")
            try:
                ost = os.lstat(out_path)
            except OSError:
                if jid in discarded_ids:
                    discarded_count += 1
                continue
            if not stat.S_ISDIR(ost.st_mode) or stat.S_ISLNK(ost.st_mode):
                continue

            # Check if job holds an active/retained lease receipt without opening non-existent dirs.
            receipts = node_lease.job_lease_receipts(self.jobs._read_root, jid)
            if any(e.get("state") in ("active", "retained") for e in (receipts.get("entries") or [])):
                active_count += 1
                continue

            # If already discarded and empty, count as discarded and skip.
            if jid in discarded_ids:
                try:
                    with os.scandir(out_path) as it:
                        has_any = next(it, None) is not None
                except OSError:
                    has_any = False
                if not has_any:
                    discarded_count += 1
                    continue

            cache_key = (jid, meta_ended, ost.st_mtime_ns)
            with self._guard:
                cached_size = self._size_cache.get(cache_key)
            if cached_size is not None:
                out_bytes, out_files = cached_size
            else:
                out_bytes, out_files = _dir_size_and_files(out_path)
                with self._guard:
                    if len(self._size_cache) >= 8192:
                        self._size_cache.clear()
                    self._size_cache[cache_key] = (out_bytes, out_files)

            if not include_empty and out_files == 0:
                continue
            if out_bytes < min_bytes:
                continue

            candidates.append({
                "job_id": jid,
                "bin": meta_bin,
                "label": meta_label,
                "outcome": meta_outcome,
                "started": meta_started,
                "ended": meta_ended,
                "out_bytes": out_bytes,
                "out_files": out_files,
            })

        candidates.sort(key=lambda item: (-item["out_bytes"], -(item["ended"] or item["started"] or 0), item["job_id"]))
        total_bytes = sum(c["out_bytes"] for c in candidates)
        return {
            "schema_version": 1,
            "scanned_jobs": scanned_jobs,
            "referenced_jobs": referenced_count,
            "active_jobs": active_count,
            "discarded_jobs": discarded_count,
            "unknown_reference_count": len(unknown_refs),
            "unknown_references": unknown_refs,
            "discard_blocked": len(unknown_refs) > 0,
            "unreferenced_count": len(candidates),
            "unreferenced_total_bytes": total_bytes,
            "items": candidates[:limit],
            "recent_discards": recent_discards,
        }
