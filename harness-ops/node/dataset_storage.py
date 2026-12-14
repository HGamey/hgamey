"""Extra dataset storage targets (LAN replicas, cold storage), sync/move platform jobs,
and durable per-version location and file/byte verification records.

Target addresses, filesystem paths and SSH/share credentials live ONLY in the center's
local configuration file (`--dataset-storage-config`) and are never checked into the
repository, echoed in public API responses, or placed in job argv.
"""
from contextlib import contextmanager
import argparse
import base64
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from artifact_io import SafeRoot, relative_path
import dataset_download
from node_results import NodeResults, ResultError, identifier

SCHEMA = "hgamey/dataset-storage@1"
MAX_CONFIG_BYTES = 64 << 10
TARGET_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
ACTIVE_STATES = ("preparing", "queued", "claimed", "blocked")
VALID_ROLES = {"replica", "cold", "archive", "other"}
VALID_KINDS = {"directory", "ssh_tar"}
VALID_MODES = {"sync", "move"}
VALID_JOB_MODES = {"sync", "move", "delete"}
VALID_LAYOUTS = {"dataset_tar", "archive_frames"}
VALID_VERIFY_SHELLS = {"powershell", "posix"}


class StorageError(Exception):
    pass


def load_storage_config(path):
    """Load and validate the center-local storage targets JSON file (or empty list if omitted)."""
    if not path:
        return []
    if not os.path.isabs(path):
        raise ValueError("dataset storage config must be an absolute path")
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("dataset storage config must be a regular file")
    if st.st_size > MAX_CONFIG_BYTES:
        raise ValueError("dataset storage config exceeds 64 KiB")
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ValueError(f"dataset storage config requires schema {SCHEMA}")
    raw_targets = doc.get("targets")
    if not isinstance(raw_targets, list) or len(raw_targets) > 32:
        raise ValueError("dataset storage config targets must be a list of at most 32 entries")
    seen = set()
    targets = []
    for entry in raw_targets:
        if not isinstance(entry, dict):
            raise ValueError("each storage target must be an object")
        tid = entry.get("id")
        if not isinstance(tid, str) or not TARGET_ID.fullmatch(tid):
            raise ValueError(f"invalid storage target id: {tid!r}")
        if tid in seen:
            raise ValueError(f"duplicate storage target id: {tid!r}")
        seen.add(tid)
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or "\x00" in name:
            raise ValueError(f"storage target {tid}: invalid name")
        role = entry.get("role") or "replica"
        if role not in VALID_ROLES:
            raise ValueError(f"storage target {tid}: unsupported role {role!r}")
        kind = entry.get("kind")
        if kind not in VALID_KINDS:
            raise ValueError(f"storage target {tid}: unsupported kind {kind!r}")
        modes = entry.get("modes")
        if modes is None:
            modes = ["sync", "move"] if role == "cold" else ["sync"]
        if not isinstance(modes, list) or not modes or any(m not in VALID_MODES for m in modes):
            raise ValueError(f"storage target {tid}: modes must be non-empty subset of sync/move")
        modes = list(dict.fromkeys(modes))
        layout = entry.get("layout") or ("archive_frames" if role == "cold" else "dataset_tar")
        if layout not in VALID_LAYOUTS:
            raise ValueError(f"storage target {tid}: unsupported layout {layout!r}")
        if kind == "ssh_tar" and layout != "dataset_tar":
            raise ValueError(f"storage target {tid}: ssh_tar only supports dataset_tar layout")
        auto_sync = entry.get("auto_sync", False)
        if not isinstance(auto_sync, bool):
            raise ValueError(f"storage target {tid}: auto_sync must be a boolean")
        if auto_sync and (role != "replica" or "sync" not in modes):
            raise ValueError(f"storage target {tid}: auto_sync requires role='replica' and 'sync' in modes")

        normalized = {
            "id": tid,
            "name": name.strip(),
            "role": role,
            "kind": kind,
            "modes": modes,
            "layout": layout,
            "auto_sync": auto_sync,
        }
        if kind == "directory":
            target_path = entry.get("path")
            if not isinstance(target_path, str) or not os.path.isabs(target_path) or "\x00" in target_path:
                raise ValueError(f"storage target {tid}: directory target requires an absolute path")
            normalized["path"] = target_path
        elif kind == "ssh_tar":
            ssh = entry.get("ssh")
            if not isinstance(ssh, dict):
                raise ValueError(f"storage target {tid}: ssh_tar requires ssh object")
            dest = ssh.get("destination")
            if not isinstance(dest, str) or not dest.strip() or any(c.isspace() or ord(c) < 32 for c in dest):
                raise ValueError(f"storage target {tid}: ssh.destination is required")
            identity_file = ssh.get("identity_file")
            if identity_file is not None and (not isinstance(identity_file, str) or not os.path.isabs(identity_file)):
                raise ValueError(f"storage target {tid}: ssh.identity_file must be an absolute path")
            port = ssh.get("port")
            if port is not None and (type(port) is not int or not 1 <= port <= 65535):
                raise ValueError(f"storage target {tid}: ssh.port must be 1..65535")
            extra_args = ssh.get("extra_args") or []
            if not isinstance(extra_args, list) or any(not isinstance(a, str) or "\x00" in a for a in extra_args):
                raise ValueError(f"storage target {tid}: ssh.extra_args must be a string list")
            remote_dir = entry.get("remote_dir")
            if (not isinstance(remote_dir, str) or not remote_dir.strip()
                    or any(c in remote_dir for c in '"\'`$;\r\n\x00')):
                raise ValueError(f"storage target {tid}: invalid remote_dir")
            verify_shell = entry.get("verify_shell") or "posix"
            if verify_shell not in VALID_VERIFY_SHELLS:
                raise ValueError(f"storage target {tid}: unsupported verify_shell {verify_shell!r}")
            normalized["ssh"] = {
                "destination": dest.strip(),
                "identity_file": identity_file,
                "port": port,
                "extra_args": list(extra_args),
            }
            normalized["remote_dir"] = remote_dir.strip()
            normalized["verify_shell"] = verify_shell
        targets.append(normalized)
    return targets


def _target_availability(target):
    """Check whether a configured target is currently usable without revealing paths or credentials."""
    if target["kind"] == "directory":
        p = target["path"]
        if os.path.isdir(p) and os.access(p, os.R_OK | os.W_OK | os.X_OK):
            return True, None
        return False, "存储目录未挂载或不可写"
    if target["kind"] == "ssh_tar":
        if shutil.which("ssh") is None:
            return False, "中心机未找到 ssh 命令"
        key = target["ssh"].get("identity_file")
        if key and not os.path.isfile(key):
            return False, "配置的 SSH 密钥文件不存在"
        return True, None
    return False, "不支持的存储目标类型"


def public_target(target):
    """Sanitized target description safe for API responses and web UI (never exposes paths/hosts/keys)."""
    available, reason = _target_availability(target)
    return {
        "id": target["id"],
        "name": target["name"],
        "role": target["role"],
        "kind": target["kind"],
        "layout": target["layout"],
        "modes": list(target["modes"]),
        "auto_sync": bool(target.get("auto_sync")),
        "can_delete": target["layout"] == "dataset_tar",
        "available": available,
        "unavailable_reason": reason,
    }


def _expected_counts(ds):
    """Expected file counts and data bytes for a dataset version.
    Matches dataset_download.Archive layout: 1 dataset-manifest.json + len(frames) frame.json + data files."""
    data_files = sum(len(files) for _, files in ds.frames.values())
    data_bytes = sum(f["bytes"] for _, files in ds.frames.values() for f in files)
    frame_count = len(ds.frames)
    return {
        "frames": frame_count,
        "data_files": data_files,
        "total_files": data_files + frame_count + 1,
        "archive_frame_files": data_files + frame_count,
        "data_bytes": data_bytes,
    }


def _human_bytes(n):
    if n is None:
        return "0 B"
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}" if val < 100 else f"{val:.0f} {unit}"
        val /= 1024.0
    return f"{n} B"


# ── SQLite persistence (shared _results/dataset_ops.sqlite3) ──

def _open_ops_db(data_root):
    root = SafeRoot(data_root)
    try:
        root.mkdir("_results")
    finally:
        root.close()
    db_path = os.path.join(data_root, "_results", "dataset_ops.sqlite3")
    with _db_tx(db_path, write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS dataset_storage_locations (
            result_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            target_name TEXT NOT NULL,
            target_role TEXT NOT NULL,
            status TEXT NOT NULL,
            mode TEXT NOT NULL,
            verified INTEGER NOT NULL,
            verified_at REAL,
            actual_files INTEGER,
            expected_files INTEGER,
            actual_bytes INTEGER,
            expected_bytes INTEGER,
            job_id TEXT,
            removed_source_files INTEGER NOT NULL DEFAULT 0,
            removed_source_bytes INTEGER NOT NULL DEFAULT 0,
            protected_files INTEGER NOT NULL DEFAULT 0,
            removed_target_files INTEGER NOT NULL DEFAULT 0,
            removed_target_bytes INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            updated_at REAL NOT NULL,
            PRIMARY KEY (result_id, target_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS dataset_storage_ops (
            op_id TEXT PRIMARY KEY,
            result_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            target_name TEXT NOT NULL,
            mode TEXT NOT NULL,
            at REAL NOT NULL,
            actor TEXT NOT NULL,
            job_id TEXT NOT NULL,
            status TEXT NOT NULL,
            verified INTEGER NOT NULL,
            actual_files INTEGER,
            expected_files INTEGER,
            actual_bytes INTEGER,
            expected_bytes INTEGER,
            removed_source_files INTEGER NOT NULL DEFAULT 0,
            removed_source_bytes INTEGER NOT NULL DEFAULT 0,
            protected_files INTEGER NOT NULL DEFAULT 0,
            removed_target_files INTEGER NOT NULL DEFAULT 0,
            removed_target_bytes INTEGER NOT NULL DEFAULT 0,
            error TEXT
        )""")
        for tbl in ("dataset_storage_locations", "dataset_storage_ops"):
            cols = {row["name"] for row in db.execute(f"PRAGMA table_info({tbl})").fetchall()}
            for col in ("removed_target_files", "removed_target_bytes"):
                if col not in cols:
                    db.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        db.execute("CREATE INDEX IF NOT EXISTS dataset_storage_ops_by_result ON dataset_storage_ops(result_id, at DESC)")
        db.execute("""CREATE TABLE IF NOT EXISTS dataset_storage_auto_sync (
            result_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            at REAL NOT NULL,
            status TEXT NOT NULL,
            job_id TEXT,
            error TEXT,
            PRIMARY KEY (result_id, target_id)
        )""")
    return db_path


@contextmanager
def _db_tx(db_path, write=False):
    db = sqlite3.connect(db_path, timeout=10, isolation_level=None)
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


def _record_storage_result(db_path, record):
    rt_files = int(record.get("removed_target_files") or 0)
    rt_bytes = int(record.get("removed_target_bytes") or 0)
    with _db_tx(db_path, write=True) as db:
        db.execute(
            """INSERT INTO dataset_storage_locations (
                   result_id, target_id, target_name, target_role, status, mode, verified, verified_at,
                   actual_files, expected_files, actual_bytes, expected_bytes, job_id,
                   removed_source_files, removed_source_bytes, protected_files,
                   removed_target_files, removed_target_bytes, error, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(result_id, target_id) DO UPDATE SET
                   target_name=excluded.target_name, target_role=excluded.target_role,
                   status=excluded.status, mode=excluded.mode, verified=excluded.verified,
                   verified_at=excluded.verified_at, actual_files=excluded.actual_files,
                   expected_files=excluded.expected_files, actual_bytes=excluded.actual_bytes,
                   expected_bytes=excluded.expected_bytes, job_id=excluded.job_id,
                   removed_source_files=excluded.removed_source_files,
                   removed_source_bytes=excluded.removed_source_bytes,
                   protected_files=excluded.protected_files,
                   removed_target_files=excluded.removed_target_files,
                   removed_target_bytes=excluded.removed_target_bytes,
                   error=excluded.error,
                   updated_at=excluded.updated_at""",
            (
                record["result_id"], record["target_id"], record["target_name"], record["target_role"],
                record["status"], record["mode"], 1 if record["verified"] else 0, record["verified_at"],
                record["actual_files"], record["expected_files"], record["actual_bytes"], record["expected_bytes"],
                record["job_id"], record["removed_source_files"], record["removed_source_bytes"],
                record["protected_files"], rt_files, rt_bytes, record["error"], record["updated_at"],
            ),
        )
        db.execute(
            """INSERT INTO dataset_storage_ops (
                   op_id, result_id, target_id, target_name, mode, at, actor, job_id, status, verified,
                   actual_files, expected_files, actual_bytes, expected_bytes,
                   removed_source_files, removed_source_bytes, protected_files,
                   removed_target_files, removed_target_bytes, error
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "so-" + secrets.token_hex(6), record["result_id"], record["target_id"], record["target_name"],
                record["mode"], record["updated_at"], record["actor"], record["job_id"], record["status"],
                1 if record["verified"] else 0, record["actual_files"], record["expected_files"],
                record["actual_bytes"], record["expected_bytes"], record["removed_source_files"],
                record["removed_source_bytes"], record["protected_files"], rt_files, rt_bytes, record["error"],
            ),
        )


# ── Worker minimal local adapter for NodeResults & Dataset ──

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
        self.dataset_archive = SafeRoot(archive_root) if archive_root else None
        self.center = _WorkerCenter(_WorkerArtifacts(jobs_dir, history_dirs))

    def close(self):
        if self.dataset_archive is not None:
            self.dataset_archive.close()
        self.center.artifacts.close()

    def status(self, jid):
        for store in (self.center.artifacts.root, *self.center.artifacts.history):
            try:
                return store.read_json(f"{jid}/meta.json")
            except FileNotFoundError:
                continue
        raise KeyError(jid)


# ── Transfer & verification backends ──

def _copy_stream(src, dst_path, expected_bytes):
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_name(f".{dst_path.name}.tmp.{os.getpid()}")
    written = 0
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
        if written != expected_bytes:
            raise StorageError(f"{dst_path.name}: 写入 {written} 字节，预期 {expected_bytes} 字节")
        os.replace(tmp, dst_path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _expected_dataset_tar_map(ds):
    """Exact map of `{rel_path: expected_bytes}` for every file packed under `<ds.rid>/`."""
    expected = {"dataset-manifest.json": len(ds.manifest)}
    for name, (entry, files) in ds.frames.items():
        listed = json.loads(json.dumps(entry))
        for f in files:
            listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
        fj_bytes = (
            json.dumps({"dataset": ds.rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n"
        ).encode("utf-8")
        expected[f"{name}/frame.json"] = len(fj_bytes)
        for f in files:
            expected[f"{name}/{f['file']}"] = int(f["bytes"])
    return expected


def _compare_manifest_files(expected, actual):
    """Verify every manifest file exists with exact size; extra destination files are reported, not failed."""
    missing = []
    size_mismatches = []
    matched_files = 0
    matched_data_bytes = 0
    expected_data_bytes = sum(sz for p, sz in expected.items() if not p.endswith(".json"))
    for rel, exp_sz in expected.items():
        if rel not in actual:
            missing.append(rel)
            continue
        act_sz = actual[rel]
        if act_sz == exp_sz:
            matched_files += 1
        else:
            size_mismatches.append({"path": rel, "expected": exp_sz, "actual": act_sz})
        if not rel.endswith(".json"):
            matched_data_bytes += act_sz
    extra_files = [{"path": p, "bytes": actual[p]} for p in sorted(actual) if p not in expected]
    verified = len(missing) == 0 and len(size_mismatches) == 0
    return {
        "expected_files": len(expected),
        "actual_files": matched_files,
        "expected_bytes": expected_data_bytes,
        "actual_bytes": matched_data_bytes,
        "verified": verified,
        "missing_count": len(missing),
        "missing_files": missing[:50],
        "size_mismatch_count": len(size_mismatches),
        "size_mismatches": size_mismatches[:50],
        "extra_files_count": len(extra_files),
        "extra_files": extra_files[:50],
    }


def _parse_remote_inventory(stdout):
    """Parse `size<TAB>rel_path` lines returned by remote verification."""
    actual = {}
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip("\r\n")
        if not line.strip():
            continue
        if "\t" not in line:
            raise StorageError(f"远端核对输出格式无效：{line[:120]}")
        sz_str, rel = line.split("\t", 1)
        sz_str = sz_str.strip()
        if not sz_str.isdigit():
            raise StorageError(f"远端核对输出字节数无效：{line[:120]}")
        norm = rel.strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.lstrip("/")
        if norm:
            actual[norm] = int(sz_str)
    return actual


def _sync_directory_dataset_tar(ds, target):
    """Copy full dataset version into `<target.path>/<rid>/` matching dataset_download layout and verify."""
    expected = _expected_dataset_tar_map(ds)
    dst_root = Path(target["path"]) / ds.rid
    dst_root.mkdir(parents=True, exist_ok=True)
    (dst_root / "dataset-manifest.json").write_bytes(ds.manifest)
    for idx, (name, (entry, files)) in enumerate(ds.frames.items(), 1):
        folder = dst_root / name
        folder.mkdir(parents=True, exist_ok=True)
        listed = json.loads(json.dumps(entry))
        for f in files:
            listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
            dst_file = folder / f["file"]
            if dst_file.is_file() and not dst_file.is_symlink() and dst_file.stat().st_size == f["bytes"]:
                continue
            with ds.open(f) as stream:
                _copy_stream(stream, dst_file, f["bytes"])
        (folder / "frame.json").write_text(
            json.dumps({"dataset": ds.rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
        if idx % 50 == 0 or idx == len(ds.frames):
            print(f"[{idx}/{len(ds.frames)}] 已同步 {name}", flush=True)

    # Independent per-file verification pass: match every manifest path & size, record extras without failing.
    actual = {}
    for root_dir, _, filenames in os.walk(dst_root):
        for fn in filenames:
            p = Path(root_dir) / fn
            if p.name.startswith(".") and ".tmp." in p.name:
                continue
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(dst_root).as_posix()
            actual[rel] = p.stat().st_size
    return _compare_manifest_files(expected, actual)


def _sync_directory_archive_frames(ds, target, archive_root):
    """Copy frames into `<target.path>/frames/<frame>/` + `<target.path>/datasets/<rid>/frames.txt` and verify."""
    counts = _expected_counts(ds)
    dst_base = Path(target["path"])
    dst_frames = dst_base / "frames"
    dst_frames.mkdir(parents=True, exist_ok=True)
    for idx, (name, (entry, files)) in enumerate(ds.frames.items(), 1):
        folder = dst_frames / name
        folder.mkdir(parents=True, exist_ok=True)
        listed = json.loads(json.dumps(entry))
        for f in files:
            listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
            dst_file = folder / f["file"]
            if dst_file.is_file() and not dst_file.is_symlink() and dst_file.stat().st_size == f["bytes"]:
                continue
            with ds.open(f) as stream:
                _copy_stream(stream, dst_file, f["bytes"])
        # Preserve original archive frame.json if present; if already moved off center, keep valid destination frame.json.
        src_fj = Path(archive_root) / "frames" / name / "frame.json" if archive_root else None
        dst_fj = folder / "frame.json"
        if src_fj is not None and src_fj.is_file():
            shutil.copyfile(src_fj, dst_fj)
        elif not (dst_fj.is_file() and not dst_fj.is_symlink() and dst_fj.stat().st_size > 0):
            dst_fj.write_text(
                json.dumps({"dataset": ds.rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8",
            )
        if idx % 50 == 0 or idx == len(ds.frames):
            print(f"[{idx}/{len(ds.frames)}] 已写入 {name}", flush=True)

    ds_dir = dst_base / "datasets" / ds.rid
    ds_dir.mkdir(parents=True, exist_ok=True)
    (ds_dir / "frames.txt").write_text("\n".join(ds.frames.keys()) + "\n", encoding="utf-8")
    if archive_root:
        src_readme = Path(archive_root) / "frames" / "README.md"
        if src_readme.is_file() and not (dst_base / "README.md").exists():
            shutil.copyfile(src_readme, dst_base / "README.md")

    # Independent verification pass: check every expected frame & file under dst_frames.
    actual_files = 0
    actual_bytes = 0
    all_match = True
    for name, (_, files) in ds.frames.items():
        folder = dst_frames / name
        fj = folder / "frame.json"
        if fj.is_file():
            actual_files += 1
        else:
            all_match = False
        for f in files:
            p = folder / f["file"]
            if p.is_file() and not p.is_symlink():
                sz = p.stat().st_size
                actual_files += 1
                actual_bytes += sz
                if sz != f["bytes"]:
                    all_match = False
            else:
                all_match = False
    verified = (
        all_match
        and actual_files == counts["archive_frame_files"]
        and actual_bytes == counts["data_bytes"]
    )
    return {
        "expected_files": counts["archive_frame_files"],
        "actual_files": actual_files,
        "expected_bytes": counts["data_bytes"],
        "actual_bytes": actual_bytes,
        "verified": verified,
    }


def _ssh_base_cmd(target):
    ssh = target["ssh"]
    cmd = ["ssh"]
    if ssh.get("identity_file"):
        cmd += ["-i", ssh["identity_file"]]
    if ssh.get("port"):
        cmd += ["-p", str(ssh["port"])]
    cmd += ssh.get("extra_args") or ["-o", "BatchMode=yes"]
    cmd.append(ssh["destination"])
    return cmd


_STDIO_TAIL_BYTES = 16 << 10


def _drain_stream(stream, holder, limit=_STDIO_TAIL_BYTES):
    """Drain a child stdout/stderr pipe to EOF so the child never deadlocks on a full pipe."""
    tail = bytearray()
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            tail.extend(chunk)
            if len(tail) > limit * 2:
                del tail[:-limit]
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass
    if len(tail) > limit:
        del tail[:-limit]
    holder.append(bytes(tail))


def _format_stdio_tail(err_bytes, out_bytes=b"", limit=600):
    text = (err_bytes or b"").decode("utf-8", errors="replace").strip()
    if not text:
        text = (out_bytes or b"").decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    if len(text) > limit:
        text = "..." + text[-limit:]
    return text


def _sync_ssh_tar(ds, target):
    """Stream dataset tar over SSH into `remote_dir` and verify exact file count & data bytes remotely."""
    counts = _expected_counts(ds)
    archive = dataset_download.Archive(ds, None)
    archive.check()
    ssh_cmd = _ssh_base_cmd(target)
    remote_dir = target["remote_dir"]
    if target["verify_shell"] == "powershell":
        # Windows OpenSSH tar accepts forward slashes in -C path.
        unpack_cmd = f'tar -xf - -C "{remote_dir}"'
    else:
        unpack_cmd = f"mkdir -p {shlex.quote(remote_dir)} && tar -xf - -C {shlex.quote(remote_dir)}"
    proc = subprocess.Popen(
        [*ssh_cmd, unpack_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out_buf, err_buf = [], []
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_buf), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_buf), daemon=True)
    t_out.start()
    t_err.start()
    write_err = None
    try:
        archive.write(proc.stdin, 0, archive.size)
    except (BrokenPipeError, OSError) as exc:
        write_err = exc
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
    proc.wait()
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    err_tail = _format_stdio_tail(err_buf[0] if err_buf else b"", out_buf[0] if out_buf else b"")
    if proc.returncode != 0 or write_err is not None:
        detail = f"退出码 {proc.returncode}"
        if write_err is not None and proc.returncode == 0:
            detail += f"（写入中断：{write_err}）"
        if err_tail:
            detail += f"；stderr：{err_tail}"
        raise StorageError(f"远端解包失败（{detail}）")

    # Independent remote verification: list every file (size<TAB>rel_path) under <remote_dir>/<rid>
    # and match every path & size in this version's manifest. Extra files are recorded, not failed.
    expected = _expected_dataset_tar_map(ds)
    if target["verify_shell"] == "powershell":
        win_dir = (remote_dir.replace("/", "\\").rstrip("\\") + "\\" + ds.rid).replace("'", "''")
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"$r = (Resolve-Path -LiteralPath '{win_dir}').Path.TrimEnd('\\'); "
            "Get-ChildItem -LiteralPath $r -Recurse -File | ForEach-Object { "
            "$rel = $_.FullName.Substring($r.Length + 1).Replace('\\', '/'); "
            "[Console]::Out.WriteLine(\"$($_.Length)`t$rel\") }"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        verify_cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
    else:
        remote_target = remote_dir.rstrip("/") + "/" + ds.rid
        py_verify = (
            "import os, sys; root=sys.argv[1]\n"
            "for r,_,fs in os.walk(root):\n"
            " for f in fs:\n"
            "  p=os.path.join(r,f)\n"
            "  if os.path.islink(p) or not os.path.isfile(p): continue\n"
            "  rel=os.path.relpath(p,root).replace(os.sep,'/')\n"
            "  print(f'{os.path.getsize(p)}\\t{rel}')\n"
        )
        verify_cmd = f"python3 -c {shlex.quote(py_verify)} {shlex.quote(remote_target)}"
    check = subprocess.run([*ssh_cmd, verify_cmd], capture_output=True, text=True)
    if check.returncode != 0:
        tail = _format_stdio_tail((check.stderr or "").encode(), (check.stdout or "").encode())
        detail = f"退出码 {check.returncode}" + (f"；stderr：{tail}" if tail else "")
        raise StorageError(f"远端核对失败（{detail}）")
    actual = _parse_remote_inventory(check.stdout)
    return _compare_manifest_files(expected, actual)


def _safe_version_dirname(rid):
    """Validate that `rid` is a single safe directory name (never `.`, `..`, path separators, or shell chars)."""
    clean = identifier(rid)
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or any(c in clean for c in '"\'`$;\r\n\x00')
    ):
        raise StorageError(f"非法的版本目录名：{rid!r}")
    return clean


def _delete_directory_dataset_tar(rid, target):
    """Delete ONLY `<target.path>/<rid>/` on a local directory target without touching sibling versions."""
    clean_rid = _safe_version_dirname(rid)
    base = Path(target["path"]).resolve()
    if not base.is_dir():
        raise StorageError("存储目标根目录不存在")
    dst_root = Path(target["path"]) / clean_rid
    try:
        st = os.lstat(dst_root)
    except FileNotFoundError:
        return {
            "verified": True,
            "already_absent": True,
            "removed_files": 0,
            "removed_bytes": 0,
            "expected_files": 0,
            "actual_files": 0,
            "expected_bytes": 0,
            "actual_bytes": 0,
        }
    if stat.S_ISLNK(st.st_mode):
        raise StorageError("目标版本路径是符号链接，拒绝删除")
    if not stat.S_ISDIR(st.st_mode):
        raise StorageError("目标版本路径不是目录，拒绝删除")
    resolved = dst_root.resolve()
    if resolved == base or resolved.parent != base:
        raise StorageError("目标版本目录越界，拒绝删除")

    removed_files = 0
    removed_bytes = 0
    for root_dir, _, filenames in os.walk(dst_root):
        for fn in filenames:
            p = Path(root_dir) / fn
            try:
                fst = os.lstat(p)
                if stat.S_ISREG(fst.st_mode):
                    removed_files += 1
                    removed_bytes += fst.st_size
            except OSError:
                continue
    shutil.rmtree(dst_root)
    if os.path.lexists(dst_root):
        raise StorageError("删除后目标版本目录仍然存在")
    return {
        "verified": True,
        "already_absent": False,
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
        "expected_files": 0,
        "actual_files": 0,
        "expected_bytes": 0,
        "actual_bytes": 0,
    }


def _parse_remote_delete_output(stdout):
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        raise StorageError("远端删除未返回确认输出")
    last = lines[-1]
    if last == "ABSENT":
        return {"verified": True, "already_absent": True, "removed_files": 0, "removed_bytes": 0}
    parts = last.split("\t")
    if len(parts) == 3 and parts[0] == "DELETED" and parts[1].isdigit() and parts[2].isdigit():
        return {
            "verified": True,
            "already_absent": False,
            "removed_files": int(parts[1]),
            "removed_bytes": int(parts[2]),
        }
    raise StorageError(f"远端删除返回格式无效：{last[:120]}")


def _delete_ssh_tar(rid, target):
    """Delete ONLY `<remote_dir>/<rid>` over SSH (Windows PowerShell or POSIX), never touching sibling dirs."""
    clean_rid = _safe_version_dirname(rid)
    ssh_cmd = _ssh_base_cmd(target)
    remote_dir = target["remote_dir"]
    if target["verify_shell"] == "powershell":
        win_base = remote_dir.replace("/", "\\").rstrip("\\").replace("'", "''")
        ps_rid = clean_rid.replace("'", "''")
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"$base = (Resolve-Path -LiteralPath '{win_base}').Path.TrimEnd('\\'); "
            f"$target = Join-Path $base '{ps_rid}'; "
            "if (-not (Test-Path -LiteralPath $target)) { [Console]::Out.WriteLine('ABSENT'); exit 0 } "
            "$item = Get-Item -LiteralPath $target -Force; "
            "if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'refusing to delete reparse point' } "
            "if (-not $item.PSIsContainer) { throw 'target path is not a directory' } "
            "if ([IO.Path]::GetDirectoryName($item.FullName.TrimEnd('\\')) -ne $base) { throw 'target path escapes remote_dir' } "
            "$files = 0; $bytes = [int64]0; "
            "Get-ChildItem -LiteralPath $item.FullName -Recurse -File -Force | ForEach-Object { $files += 1; $bytes += $_.Length }; "
            "Remove-Item -LiteralPath $item.FullName -Recurse -Force; "
            "if (Test-Path -LiteralPath $item.FullName) { throw 'directory still exists after removal' } "
            "[Console]::Out.WriteLine(\"DELETED`t$files`t$bytes\")"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        del_cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
    else:
        py_del = (
            "import os, shutil, stat, sys\n"
            "base = os.path.realpath(sys.argv[1])\n"
            "rid = sys.argv[2]\n"
            "if not rid or rid in ('.', '..') or '/' in rid or '\\\\' in rid:\n"
            "    sys.exit('invalid version dirname')\n"
            "target = os.path.join(base, rid)\n"
            "if not os.path.lexists(target):\n"
            "    print('ABSENT')\n"
            "    sys.exit(0)\n"
            "st = os.lstat(target)\n"
            "if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):\n"
            "    sys.exit('refusing to delete symlink or non-directory')\n"
            "if os.path.dirname(os.path.realpath(target)) != base:\n"
            "    sys.exit('target path escapes remote_dir')\n"
            "files = 0\n"
            "total = 0\n"
            "for r, _, fs in os.walk(target):\n"
            "    for f in fs:\n"
            "        p = os.path.join(r, f)\n"
            "        try:\n"
            "            pst = os.lstat(p)\n"
            "            if stat.S_ISREG(pst.st_mode):\n"
            "                files += 1\n"
            "                total += pst.st_size\n"
            "        except OSError:\n"
            "            pass\n"
            "shutil.rmtree(target)\n"
            "if os.path.lexists(target):\n"
            "    sys.exit('directory still exists after removal')\n"
            "print(f'DELETED\\t{files}\\t{total}')\n"
        )
        del_cmd = f"python3 -c {shlex.quote(py_del)} {shlex.quote(remote_dir)} {shlex.quote(clean_rid)}"

    proc = subprocess.run([*ssh_cmd, del_cmd], capture_output=True, text=True)
    if proc.returncode != 0:
        tail = _format_stdio_tail((proc.stderr or "").encode(), (proc.stdout or "").encode())
        detail = f"退出码 {proc.returncode}" + (f"；stderr：{tail}" if tail else "")
        raise StorageError(f"远端删除失败（{detail}）")
    parsed = _parse_remote_delete_output(proc.stdout)
    return {
        **parsed,
        "expected_files": 0,
        "actual_files": 0,
        "expected_bytes": 0,
        "actual_bytes": 0,
    }


def _verified_moved_results(db_path, target_id):
    """Result IDs already verified as `moved` on `target_id`."""
    if not db_path or not target_id:
        return set()
    with _db_tx(db_path, write=False) as db:
        rows = db.execute(
            "SELECT result_id FROM dataset_storage_locations "
            "WHERE target_id=? AND status='moved' AND verified=1",
            (target_id,),
        ).fetchall()
    return {r["result_id"] for r in rows}


def _is_compact_result_manifest(rid, res_manifest):
    """True when a registered result's own metadata identifies it as a compact/archive dataset."""
    if isinstance(rid, str) and rid.endswith("-compact"):
        return True
    if not isinstance(res_manifest, dict):
        return False
    for src in res_manifest.get("sources") or []:
        if isinstance(src, dict) and src.get("name") == "compact-report":
            return True
    return "archive:" in json.dumps(res_manifest, ensure_ascii=False)


def _protected_source_items(results, exclude_rid, *, db_path=None, target_id=None):
    """All (job_or_none, rel_path) files referenced by any OTHER registered dataset (including
    superseded versions) that has NOT yet been verified as moved onto `target_id`.
    Fails closed (raises StorageError) whenever another dataset's local dataset-manifest is missing
    or unreadable, or a compact/archive dataset lacks a local dataset-manifest."""
    moved_on_target = _verified_moved_results(db_path, target_id)
    protected = set()
    cursor = None
    while True:
        query = {"datasets": ["1"], "limit": ["100"]}
        if cursor:
            query["cursor"] = [cursor]
        page = results.list(query)
        for item in page["items"]:
            other = item["result_id"]
            if other == exclude_rid or other in moved_on_target:
                continue
            try:
                res_manifest = results.manifest(other)
            except ResultError as exc:
                if exc.code == "result_not_found":
                    continue
                raise StorageError(
                    f"无法读取已登记数据集 {other} 的结果记录（{exc}），为防误删共享文件拒绝清理中心源文件"
                ) from exc
            sources = res_manifest.get("sources") or []
            dm_src = next(
                (s for s in sources if isinstance(s, dict) and s.get("name") == dataset_download.SOURCE),
                None,
            )
            if dm_src is None or dm_src.get("kind") == "external_reference":
                if _is_compact_result_manifest(other, res_manifest):
                    raise StorageError(
                        f"精简版数据集 {other} 缺少可读的本地 dataset-manifest，为防误删归档文件拒绝清理中心源文件"
                    )
                for src in sources:
                    if isinstance(src, dict) and src.get("kind") == "job_output" and src.get("job_id") and src.get("path"):
                        try:
                            protected.add((src["job_id"], relative_path(src["path"])))
                        except ValueError:
                            pass
                continue
            try:
                other_ds = dataset_download.Dataset(results, other)
            except (ResultError, OSError) as exc:
                raise StorageError(
                    f"无法读取已登记数据集 {other} 的清单（{exc}），为防误删共享文件拒绝清理中心源文件"
                ) from exc
            for _, files in other_ds.frames.values():
                for f in files:
                    protected.add((f["job"], f["path"]))
        cursor = page.get("next_cursor")
        if not cursor:
            return protected


def _move_coverage(ds, target, jobs_dir, archive_root):
    """For a `directory + archive_frames` target, check whether every file of `ds` is present either
    on center disk or already size-verified at the destination target."""
    expected_files = 0
    center_present_files = 0
    covered_from_target_files = 0
    missing_both_files = 0
    jobs_root = Path(jobs_dir)
    arch_root = Path(archive_root) if archive_root else None
    dst_frames = Path(target["path"]) / "frames"

    for name, (_, files) in ds.frames.items():
        for f in files:
            expected_files += 1
            if f["job"] is None:
                cpath = (arch_root / f["path"]) if arch_root else None
            else:
                cpath = jobs_root / f["job"] / "out" / f["path"]
            if cpath is not None and cpath.is_file() and not cpath.is_symlink() and cpath.stat().st_size == f["bytes"]:
                center_present_files += 1
                continue
            tpath = dst_frames / name / f["file"]
            if tpath.is_file() and not tpath.is_symlink() and tpath.stat().st_size == f["bytes"]:
                covered_from_target_files += 1
            else:
                missing_both_files += 1

    covered_files = center_present_files + covered_from_target_files
    return {
        "expected_files": expected_files,
        "center_present_files": center_present_files,
        "covered_from_target_files": covered_from_target_files,
        "covered_files": covered_files,
        "missing_both_files": missing_both_files,
        "complete": expected_files > 0 and missing_both_files == 0,
    }


def _remove_moved_sources(ds, results, jobs_dir, archive_root, *, db_path=None, target_id=None):
    """After verified move, remove center source files of `ds` not referenced by any other un-moved dataset."""
    protected = _protected_source_items(results, ds.rid, db_path=db_path, target_id=target_id)
    removed_files = 0
    removed_bytes = 0
    protected_files = 0
    touched_archive_frames = set()
    jobs_root = Path(jobs_dir).resolve()
    arch_root = Path(archive_root).resolve() if archive_root else None

    for name, (_, files) in ds.frames.items():
        frame_had_protected = False
        frame_had_archive = False
        for f in files:
            key = (f["job"], f["path"])
            if key in protected:
                protected_files += 1
                frame_had_protected = True
                continue
            if f["job"] is None:
                frame_had_archive = True
                if arch_root is None:
                    continue
                target = arch_root / f["path"]
                base = arch_root
            else:
                target = jobs_root / f["job"] / "out" / f["path"]
                base = jobs_root
            try:
                st = os.lstat(target)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size != f["bytes"]:
                continue
            if base not in target.resolve().parents:
                continue
            os.unlink(target)
            removed_files += 1
            removed_bytes += f["bytes"]
        if frame_had_archive and not frame_had_protected:
            touched_archive_frames.add(name)

    # Clean up archive frame.json and empty dirs for fully moved archive frames.
    if arch_root is not None:
        for name in touched_archive_frames:
            frame_dir = arch_root / "frames" / name
            if not frame_dir.is_dir():
                continue
            # Remove frame.json only if no non-json data files remain in this frame directory.
            remaining_data = [
                p for p in frame_dir.rglob("*")
                if p.is_file() and p.name != "frame.json"
            ]
            if not remaining_data:
                shutil.rmtree(frame_dir, ignore_errors=True)

    return removed_files, removed_bytes, protected_files


def run_storage_job(rid, target_id, mode, out_dir, data_root, jobs_dir, archive_root,
                    storage_config_path, node_id, job_id, actor, history_dirs=()):
    """Execute a sync, move, or delete storage platform job and persist verification/audit results."""
    try:
        os.nice(10)
    except OSError:
        pass
    start_all = time.monotonic()
    db_path = _open_ops_db(data_root)
    targets = {t["id"]: t for t in load_storage_config(storage_config_path)}
    target = targets.get(target_id)
    if target is None:
        raise StorageError(f"未找到存储目标 {target_id}")
    if mode == "delete":
        if target["layout"] != "dataset_tar":
            raise StorageError(f"存储目标 {target['name']} 使用 {target['layout']} 布局，不支持按版本目录删除")
    elif mode not in target["modes"]:
        raise StorageError(f"存储目标 {target['name']} 不支持 {mode} 模式")

    worker_jobs = _WorkerJobs(data_root, jobs_dir, history_dirs, archive_root)
    try:
        results = NodeResults(worker_jobs, node_id)
        if mode == "delete":
            results.manifest(rid)
            print(
                f"存储任务 {job_id}: delete {rid} @ {target['name']} ({target_id}, {target['kind']}/{target['layout']})",
                flush=True,
            )
            if target["kind"] == "directory":
                res = _delete_directory_dataset_tar(rid, target)
            elif target["kind"] == "ssh_tar":
                res = _delete_ssh_tar(rid, target)
            else:
                raise StorageError(f"不支持的目标类型 {target['kind']}")
            now = time.time()
            duration_s = round(time.monotonic() - start_all, 3)
            record = {
                "result_id": rid, "target_id": target_id, "target_name": target["name"],
                "target_role": target["role"], "status": "deleted", "mode": "delete", "verified": True,
                "verified_at": now, "actual_files": 0, "expected_files": 0,
                "actual_bytes": 0, "expected_bytes": 0,
                "job_id": job_id, "removed_source_files": 0, "removed_source_bytes": 0,
                "protected_files": 0,
                "removed_target_files": res["removed_files"],
                "removed_target_bytes": res["removed_bytes"],
                "error": None, "updated_at": now, "actor": actor,
            }
            _record_storage_result(db_path, record)
            report = {
                "schema": "hgamey/dataset-storage-report@1",
                **{k: v for k, v in record.items() if k != "actor"},
                "already_absent": bool(res.get("already_absent")),
                "duration_s": duration_s,
            }
            out_path = Path(out_dir)
            out_path.mkdir(parents=True, exist_ok=True)
            (out_path / "storage-report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            if res.get("already_absent"):
                print(f"完成从 {target['name']} 删除 {rid}：目标目录已不存在，耗时 {duration_s:.1f}s", flush=True)
            else:
                print(
                    f"完成从 {target['name']} 删除 {rid}：已删除 {res['removed_files']} 个文件"
                    f"（释放 {_human_bytes(res['removed_bytes'])}），耗时 {duration_s:.1f}s",
                    flush=True,
                )
            return report

        ds = dataset_download.Dataset(results, rid)
        print(
            f"存储任务 {job_id}: {mode} {rid} -> {target['name']} ({target_id}, {target['kind']}/{target['layout']}) "
            f"| {len(ds.frames)} 帧",
            flush=True,
        )
        if target["kind"] == "directory":
            if target["layout"] == "archive_frames":
                res = _sync_directory_archive_frames(ds, target, archive_root)
            else:
                res = _sync_directory_dataset_tar(ds, target)
        elif target["kind"] == "ssh_tar":
            res = _sync_ssh_tar(ds, target)
        else:
            raise StorageError(f"不支持的目标类型 {target['kind']}")

        now = time.time()
        removed_files, removed_bytes, protected_files = 0, 0, 0
        if not res["verified"]:
            parts = [
                f"清单核对不一致：匹配 {res['actual_files']}/{res['expected_files']} 文件，"
                f"字节 {res['actual_bytes']}/{res['expected_bytes']}"
            ]
            if res.get("missing_count"):
                parts.append(f"缺失 {res['missing_count']} 个（如 {', '.join(res['missing_files'][:5])}）")
            if res.get("size_mismatch_count"):
                sample = ", ".join(
                    f"{m['path']}({m['actual']}!={m['expected']})" for m in res["size_mismatches"][:5]
                )
                parts.append(f"大小不符 {res['size_mismatch_count']} 个（如 {sample}）")
            err = "；".join(parts)
            record = {
                "result_id": rid, "target_id": target_id, "target_name": target["name"],
                "target_role": target["role"], "status": "failed", "mode": mode, "verified": False,
                "verified_at": None, "actual_files": res["actual_files"], "expected_files": res["expected_files"],
                "actual_bytes": res["actual_bytes"], "expected_bytes": res["expected_bytes"],
                "job_id": job_id, "removed_source_files": 0, "removed_source_bytes": 0,
                "protected_files": 0, "error": err, "updated_at": now, "actor": actor,
            }
            _record_storage_result(db_path, record)
            raise StorageError(err)

        if res.get("extra_files_count"):
            sample = ", ".join(f"{e['path']}({e['bytes']}B)" for e in res["extra_files"][:10])
            print(f"目标目录存在 {res['extra_files_count']} 个额外文件（已记入报告，不计为失败）：{sample}", flush=True)

        if mode == "move":
            removed_files, removed_bytes, protected_files = _remove_moved_sources(
                ds, results, jobs_dir, archive_root, db_path=db_path, target_id=target_id
            )
            print(
                f"挪动校验通过，已清理中心源文件 {removed_files} 个（释放 {_human_bytes(removed_bytes)}），"
                f"保留共享文件 {protected_files} 个",
                flush=True,
            )

        status = "moved" if mode == "move" else "synced"
        duration_s = round(time.monotonic() - start_all, 3)
        record = {
            "result_id": rid, "target_id": target_id, "target_name": target["name"],
            "target_role": target["role"], "status": status, "mode": mode, "verified": True,
            "verified_at": now, "actual_files": res["actual_files"], "expected_files": res["expected_files"],
            "actual_bytes": res["actual_bytes"], "expected_bytes": res["expected_bytes"],
            "job_id": job_id, "removed_source_files": removed_files, "removed_source_bytes": removed_bytes,
            "protected_files": protected_files, "error": None, "updated_at": now, "actor": actor,
        }
        _record_storage_result(db_path, record)

        report = {
            "schema": "hgamey/dataset-storage-report@1",
            **{k: v for k, v in record.items() if k != "actor"},
            "frames": len(ds.frames),
            "duration_s": duration_s,
            "extra_files_count": res.get("extra_files_count", 0),
            "extra_files": res.get("extra_files", []),
        }
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        (out_path / "storage-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(
            f"完成 {mode} 到 {target['name']}：已核对 {res['actual_files']} 个文件 / "
            f"{_human_bytes(res['actual_bytes'])}，耗时 {duration_s:.1f}s",
            flush=True,
        )
        return report
    except Exception as exc:
        if not isinstance(exc, StorageError) or "核对不一致" not in str(exc):
            now = time.time()
            _record_storage_result(db_path, {
                "result_id": rid, "target_id": target_id, "target_name": target["name"],
                "target_role": target["role"], "status": "failed", "mode": mode, "verified": False,
                "verified_at": None, "actual_files": None, "expected_files": None,
                "actual_bytes": None, "expected_bytes": None, "job_id": job_id,
                "removed_source_files": 0, "removed_source_bytes": 0, "protected_files": 0,
                "error": str(exc)[:500], "updated_at": now, "actor": actor,
            })
        raise
    finally:
        worker_jobs.close()


# ── Center service for querying locations and submitting sync/move jobs ──

class DatasetStorage:
    def __init__(self, jobs, results, config_path=None):
        self.jobs = jobs
        self.results = results
        self.config_path = config_path
        self._targets = load_storage_config(config_path) if config_path else []
        self._by_id = {t["id"]: t for t in self._targets}
        self.db_path = _open_ops_db(jobs.data_root)
        self._dedup_lock = threading.Lock()
        self._dedup_cache = None

    def targets(self):
        return [public_target(t) for t in self._targets]

    def has_archive_fallback(self):
        return any(t["kind"] == "directory" and t["layout"] == "archive_frames" for t in self._targets)

    def open_archive_fallback(self, rel):
        """Open `rel` under configured directory+archive_frames targets in config order (SafeRoot, no symlinks)."""
        clean = relative_path(rel)
        for target in self._targets:
            if target["kind"] != "directory" or target["layout"] != "archive_frames":
                continue
            if not os.path.isdir(target["path"]):
                continue
            try:
                root = SafeRoot(target["path"])
            except OSError:
                continue
            try:
                return root.open_file(clean)
            except FileNotFoundError:
                continue
            finally:
                root.close()
        raise FileNotFoundError(clean)

    def _storage_jobs_for(self, rid):
        out = []
        queue = self.jobs.dispatch.queue
        with queue._transaction() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw_row in rows:
            row = queue._row(raw_row)
            spec = row["spec"]
            if spec.get("bin") != "dataset_storage":
                continue
            argv = spec.get("argv") or []
            if self._arg(argv, "--result-id") != rid:
                continue
            proj = row.get("status_projection") or {}
            out.append({
                "job_id": row["job_id"],
                "queue_state": row["state"],
                "state": proj.get("state") or ("finished" if row["state"] == "done" else "running"),
                "outcome": proj.get("outcome"),
                "target_id": self._arg(argv, "--target-id"),
                "mode": self._arg(argv, "--mode"),
                "actor": spec.get("actor_id"),
                "started": row["submitted_at"],
                "ended": proj.get("ended"),
                "note": proj.get("note"),
            })
        return out

    @staticmethod
    def _arg(argv, flag):
        for i, v in enumerate(argv):
            if v == flag and i + 1 < len(argv):
                return argv[i + 1]
        return None

    def _center_presence(self, ds):
        """Check how many files/bytes of `ds` currently exist on center disk at declared size."""
        expected_files = 0
        expected_bytes = 0
        present_files = 0
        present_bytes = 0
        has_job = False
        has_archive = False
        jobs_root = Path(self.jobs.dir)
        arch_root = Path(self.jobs.dataset_archive.path) if self.jobs.dataset_archive else None

        for _, files in ds.frames.values():
            for f in files:
                expected_files += 1
                expected_bytes += f["bytes"]
                if f["job"] is None:
                    has_archive = True
                    p = (arch_root / f["path"]) if arch_root else None
                else:
                    has_job = True
                    p = jobs_root / f["job"] / "out" / f["path"]
                if p is not None and p.is_file() and not p.is_symlink() and p.stat().st_size == f["bytes"]:
                    present_files += 1
                    present_bytes += f["bytes"]

        kind = "archive" if (has_archive and not has_job) else "mixed" if (has_archive and has_job) else "job_output"
        if expected_files == 0:
            status = "absent"
        elif present_files == expected_files and present_bytes == expected_bytes:
            status = "present"
        elif present_files > 0:
            status = "partial"
        else:
            status = "absent"
        return {
            "kind": kind,
            "status": status,
            "present_files": present_files,
            "expected_files": expected_files,
            "present_bytes": present_bytes,
            "apparent_present_bytes": present_bytes,
            "expected_bytes": expected_bytes,
            "verified": status == "present",
        }

    def _dedup_cache_key(self):
        with self.results._db() as rdb:
            r_cnt, r_seq = rdb.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM results").fetchone()
            s_cnt = rdb.execute("SELECT COUNT(*) FROM supersessions").fetchone()[0]
        with self._db() as db:
            op_cnt, op_at = db.execute(
                "SELECT COUNT(*), COALESCE(MAX(at), 0) FROM dataset_storage_ops"
            ).fetchone()
            try:
                rp_cnt, rp_at = db.execute(
                    "SELECT COUNT(*), COALESCE(MAX(at), 0) FROM raw_purges"
                ).fetchone()
            except sqlite3.OperationalError:
                rp_cnt, rp_at = 0, 0
        return (r_cnt, r_seq, s_cnt, op_cnt, op_at, rp_cnt, rp_at, int(time.monotonic() // 30))

    def _dedup_accounting(self, *, force=False):
        """Compute deduplicated center disk accounting across all registered datasets (cached)."""
        key = self._dedup_cache_key()
        with self._dedup_lock:
            if not force and self._dedup_cache is not None and self._dedup_cache[0] == key:
                return self._dedup_cache[1]

        jobs_root = Path(self.jobs.dir)
        arch_root = Path(self.jobs.dataset_archive.path) if self.jobs.dataset_archive else None

        refs_all = {}      # (job_or_none, path) -> set[rid]
        refs_active = {}   # (job_or_none, path) -> set[rid]
        file_present = {}  # (job_or_none, path) -> bytes if present on center disk else None
        ds_entries = {}    # rid -> {"superseded": bool, "kind": str, "expected_files": int, "expected_bytes": int, "present_keys": list[(key, bytes)]}

        cursor = None
        while True:
            query = {"datasets": ["1"], "limit": ["100"]}
            if cursor:
                query["cursor"] = [cursor]
            page = self.results.list(query)
            for item in page["items"]:
                rid = item["result_id"]
                is_sup = bool(item.get("superseded_by"))
                try:
                    ds = dataset_download.Dataset(self.results, rid)
                except ResultError:
                    continue
                exp_files = 0
                exp_bytes = 0
                has_job = False
                has_arch = False
                present_keys = []
                for _, files in ds.frames.values():
                    for f in files:
                        exp_files += 1
                        exp_bytes += f["bytes"]
                        fkey = (f["job"], f["path"])
                        if f["job"] is None:
                            has_arch = True
                        else:
                            has_job = True
                        refs_all.setdefault(fkey, set()).add(rid)
                        if not is_sup:
                            refs_active.setdefault(fkey, set()).add(rid)
                        if fkey not in file_present:
                            if f["job"] is None:
                                p = (arch_root / f["path"]) if arch_root else None
                            else:
                                p = jobs_root / f["job"] / "out" / f["path"]
                            if p is not None and p.is_file() and not p.is_symlink() and p.stat().st_size == f["bytes"]:
                                file_present[fkey] = f["bytes"]
                            else:
                                file_present[fkey] = None
                        if file_present[fkey] is not None:
                            present_keys.append((fkey, f["bytes"]))
                kind = "archive" if (has_arch and not has_job) else "mixed" if (has_arch and has_job) else "job_output"
                ds_entries[rid] = {
                    "superseded": is_sup,
                    "kind": kind,
                    "expected_files": exp_files,
                    "expected_bytes": exp_bytes,
                    "present_keys": present_keys,
                }
            cursor = page.get("next_cursor")
            if not cursor:
                break

        def _bucket():
            return {
                "unique_present_files": 0,
                "unique_present_bytes": 0,
                "active_unique_present_files": 0,
                "active_unique_present_bytes": 0,
                "superseded_only_present_files": 0,
                "superseded_only_present_bytes": 0,
                "apparent_sum_present_bytes": 0,
                "active_versions": 0,
                "superseded_versions": 0,
            }

        sum_arch = _bucket()
        sum_job = _bucket()
        sum_total = _bucket()

        for fkey, sz in file_present.items():
            if sz is None:
                continue
            target_b = sum_arch if fkey[0] is None else sum_job
            is_act = bool(refs_active.get(fkey))
            for b in (target_b, sum_total):
                b["unique_present_files"] += 1
                b["unique_present_bytes"] += sz
                if is_act:
                    b["active_unique_present_files"] += 1
                    b["active_unique_present_bytes"] += sz
                else:
                    b["superseded_only_present_files"] += 1
                    b["superseded_only_present_bytes"] += sz

        per_dataset = {}
        for rid, info in ds_entries.items():
            is_sup = info["superseded"]
            pkeys = info["present_keys"]
            pres_files = len(pkeys)
            pres_bytes = sum(sz for _, sz in pkeys)
            exp_files = info["expected_files"]
            exp_bytes = info["expected_bytes"]
            if exp_files == 0:
                status = "absent"
            elif pres_files == exp_files and pres_bytes == exp_bytes:
                status = "present"
            elif pres_files > 0:
                status = "partial"
            else:
                status = "absent"

            excl_files = 0
            excl_bytes = 0
            excl_act_files = 0
            excl_act_bytes = 0
            sup_only_files = 0
            sup_only_bytes = 0
            for fkey, sz in pkeys:
                if len(refs_all.get(fkey, ())) == 1:
                    excl_files += 1
                    excl_bytes += sz
                act_set = refs_active.get(fkey)
                if not act_set:
                    sup_only_files += 1
                    sup_only_bytes += sz
                elif (not is_sup) and len(act_set) == 1:
                    excl_act_files += 1
                    excl_act_bytes += sz

            per_dataset[rid] = {
                "kind": info["kind"],
                "status": status,
                "superseded": is_sup,
                "present_files": pres_files,
                "expected_files": exp_files,
                "present_bytes": pres_bytes,
                "apparent_present_bytes": pres_bytes,
                "expected_bytes": exp_bytes,
                "exclusive_files": excl_files,
                "exclusive_bytes": excl_bytes,
                "exclusive_active_files": excl_act_files,
                "exclusive_active_bytes": excl_act_bytes,
                "superseded_only_files": sup_only_files,
                "superseded_only_bytes": sup_only_bytes,
                "shared_present_bytes": pres_bytes - excl_bytes,
            }

            if info["kind"] == "archive":
                b = sum_arch
            elif info["kind"] == "job_output":
                b = sum_job
            else:
                b = None
            if b is not None:
                b["apparent_sum_present_bytes"] += pres_bytes
                if is_sup:
                    b["superseded_versions"] += 1
                else:
                    b["active_versions"] += 1
            sum_total["apparent_sum_present_bytes"] += pres_bytes
            if is_sup:
                sum_total["superseded_versions"] += 1
            else:
                sum_total["active_versions"] += 1

        result = {
            "per_dataset": per_dataset,
            "summary": {
                "archive": sum_arch,
                "job_output": sum_job,
                "total": sum_total,
            },
        }
        with self._dedup_lock:
            self._dedup_cache = (key, result)
        return result

    def status(self, rid):
        rid = identifier(rid)
        self.results.manifest(rid)  # ensures 404 if unknown
        try:
            ds = dataset_download.Dataset(self.results, rid)
            has_manifest = True
            expected = _expected_counts(ds)
            center = self._center_presence(ds)
        except ResultError:
            ds = None
            has_manifest = False
            expected = None
            center = None

        if center is not None:
            dedup = self._dedup_accounting()
            entry = dedup["per_dataset"].get(rid)
            if entry is None or entry["present_bytes"] != center["present_bytes"] or entry["present_files"] != center["present_files"]:
                dedup = self._dedup_accounting(force=True)
                entry = dedup["per_dataset"].get(rid)
            if entry is not None:
                center.update({
                    "exclusive_files": entry["exclusive_files"],
                    "exclusive_bytes": entry["exclusive_bytes"],
                    "exclusive_active_files": entry["exclusive_active_files"],
                    "exclusive_active_bytes": entry["exclusive_active_bytes"],
                    "superseded_only_files": entry["superseded_only_files"],
                    "superseded_only_bytes": entry["superseded_only_bytes"],
                    "shared_present_bytes": entry["shared_present_bytes"],
                })

        with self._db() as db:
            loc_rows = db.execute(
                "SELECT * FROM dataset_storage_locations WHERE result_id=? ORDER BY updated_at DESC", (rid,)
            ).fetchall()
            op_rows = db.execute(
                "SELECT * FROM dataset_storage_ops WHERE result_id=? ORDER BY at DESC LIMIT 20", (rid,)
            ).fetchall()

        saved_by_target = {r["target_id"]: dict(r) for r in loc_rows}
        latest_actor_by_target = {}
        for r in op_rows:
            latest_actor_by_target.setdefault(r["target_id"], r["actor"])
        jobs_list = self._storage_jobs_for(rid)
        active_by_target = {}
        for j in jobs_list:
            if j["queue_state"] in ACTIVE_STATES and j["target_id"] not in active_by_target:
                active_by_target[j["target_id"]] = j

        merged = []
        seen_ids = set()
        arch_root = self.jobs.dataset_archive.path if self.jobs.dataset_archive else None
        for t in self._targets:
            pub = public_target(t)
            tid = t["id"]
            seen_ids.add(tid)
            saved = saved_by_target.get(tid)
            active = active_by_target.get(tid)
            can_move = False
            move_already_on_target = 0
            if (
                ds is not None
                and center is not None
                and pub["available"]
                and "move" in pub["modes"]
            ):
                if center["status"] == "present":
                    can_move = True
                elif t["kind"] == "directory" and t["layout"] == "archive_frames":
                    cov = _move_coverage(ds, t, self.jobs.dir, arch_root)
                    if cov["complete"]:
                        can_move = True
                        move_already_on_target = cov["covered_from_target_files"]
            merged.append({
                **pub,
                "status": "running" if active else (saved["status"] if saved else "none"),
                "mode": active["mode"] if active else (saved["mode"] if saved else None),
                "actor": active["actor"] if active else latest_actor_by_target.get(tid),
                "can_move": can_move,
                "move_already_on_target_files": move_already_on_target,
                "verified": bool(saved["verified"]) if saved else False,
                "verified_at": saved["verified_at"] if saved else None,
                "actual_files": saved["actual_files"] if saved else None,
                "expected_files": saved["expected_files"] if saved else None,
                "actual_bytes": saved["actual_bytes"] if saved else None,
                "expected_bytes": saved["expected_bytes"] if saved else None,
                "job_id": active["job_id"] if active else (saved["job_id"] if saved else None),
                "active_job": active,
                "removed_source_files": saved["removed_source_files"] if saved else 0,
                "removed_source_bytes": saved["removed_source_bytes"] if saved else 0,
                "protected_files": saved["protected_files"] if saved else 0,
                "removed_target_files": saved["removed_target_files"] if saved else 0,
                "removed_target_bytes": saved["removed_target_bytes"] if saved else 0,
                "error": saved["error"] if saved else None,
                "updated_at": saved["updated_at"] if saved else None,
            })

        # Keep historical locations for targets no longer present in config.
        for tid, saved in saved_by_target.items():
            if tid in seen_ids:
                continue
            merged.append({
                "id": tid,
                "name": saved["target_name"],
                "role": saved["target_role"],
                "kind": "unconfigured",
                "layout": None,
                "modes": [],
                "can_delete": False,
                "available": False,
                "unavailable_reason": "该存储目标已不在当前中心配置中",
                "status": saved["status"],
                "mode": saved["mode"],
                "verified": bool(saved["verified"]),
                "verified_at": saved["verified_at"],
                "actual_files": saved["actual_files"],
                "expected_files": saved["expected_files"],
                "actual_bytes": saved["actual_bytes"],
                "expected_bytes": saved["expected_bytes"],
                "job_id": saved["job_id"],
                "active_job": None,
                "removed_source_files": saved["removed_source_files"],
                "removed_source_bytes": saved["removed_source_bytes"],
                "protected_files": saved["protected_files"],
                "removed_target_files": saved["removed_target_files"],
                "removed_target_bytes": saved["removed_target_bytes"],
                "error": saved["error"],
                "updated_at": saved["updated_at"],
            })

        history = [
            {
                "op_id": r["op_id"],
                "target_id": r["target_id"],
                "target_name": r["target_name"],
                "mode": r["mode"],
                "at": r["at"],
                "actor": r["actor"],
                "job_id": r["job_id"],
                "status": r["status"],
                "verified": bool(r["verified"]),
                "actual_files": r["actual_files"],
                "expected_files": r["expected_files"],
                "actual_bytes": r["actual_bytes"],
                "expected_bytes": r["expected_bytes"],
                "removed_source_files": r["removed_source_files"],
                "removed_source_bytes": r["removed_source_bytes"],
                "protected_files": r["protected_files"],
                "removed_target_files": r["removed_target_files"],
                "removed_target_bytes": r["removed_target_bytes"],
                "error": r["error"],
            }
            for r in op_rows
        ]
        return {
            "schema_version": 1,
            "result_id": rid,
            "has_manifest": has_manifest,
            "expected": expected,
            "center": center,
            "targets": merged,
            "history": history,
        }

    def all_datasets(self):
        """Fast summary of per-version external storage states (from SQLite + active storage jobs)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM dataset_storage_locations ORDER BY result_id ASC, updated_at DESC"
            ).fetchall()
            op_actors = {}
            for r in db.execute(
                "SELECT result_id, target_id, actor FROM dataset_storage_ops ORDER BY at DESC"
            ).fetchall():
                op_actors.setdefault((r["result_id"], r["target_id"]), r["actor"])

        active_map = {}
        queue = self.jobs.dispatch.queue
        with queue._transaction() as db:
            qrows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw_row in qrows:
            row = queue._row(raw_row)
            if row["state"] not in ACTIVE_STATES:
                continue
            spec = row["spec"]
            if spec.get("bin") != "dataset_storage":
                continue
            argv = spec.get("argv") or []
            j_rid = self._arg(argv, "--result-id")
            j_tid = self._arg(argv, "--target-id")
            j_mode = self._arg(argv, "--mode")
            if j_rid and j_tid and (j_rid, j_tid) not in active_map:
                active_map[(j_rid, j_tid)] = {
                    "job_id": row["job_id"],
                    "mode": j_mode,
                    "actor": spec.get("actor_id"),
                    "queue_state": row["state"],
                }

        pub_by_id = {t["id"]: public_target(t) for t in self._targets}
        items = {}
        seen = set()
        for r in rows:
            rid = r["result_id"]
            tid = r["target_id"]
            seen.add((rid, tid))
            pub = pub_by_id.get(tid)
            active = active_map.get((rid, tid))
            items.setdefault(rid, []).append({
                "id": tid,
                "name": pub["name"] if pub else r["target_name"],
                "role": pub["role"] if pub else r["target_role"],
                "kind": pub["kind"] if pub else "unconfigured",
                "layout": pub["layout"] if pub else None,
                "auto_sync": pub["auto_sync"] if pub else False,
                "can_delete": pub["can_delete"] if pub else False,
                "available": pub["available"] if pub else False,
                "unavailable_reason": pub["unavailable_reason"] if pub else "该存储目标已不在当前中心配置中",
                "status": "running" if active else r["status"],
                "mode": active["mode"] if active else r["mode"],
                "actor": active["actor"] if active else op_actors.get((rid, tid)),
                "verified": bool(r["verified"]),
                "verified_at": r["verified_at"],
                "actual_files": r["actual_files"],
                "expected_files": r["expected_files"],
                "actual_bytes": r["actual_bytes"],
                "expected_bytes": r["expected_bytes"],
                "removed_target_files": r["removed_target_files"],
                "removed_target_bytes": r["removed_target_bytes"],
                "job_id": active["job_id"] if active else r["job_id"],
                "error": r["error"],
                "updated_at": r["updated_at"],
            })

        for (rid, tid), active in active_map.items():
            if (rid, tid) in seen:
                continue
            pub = pub_by_id.get(tid)
            if pub is None:
                continue
            items.setdefault(rid, []).append({
                "id": tid,
                "name": pub["name"],
                "role": pub["role"],
                "kind": pub["kind"],
                "layout": pub["layout"],
                "auto_sync": pub["auto_sync"],
                "can_delete": pub["can_delete"],
                "available": pub["available"],
                "unavailable_reason": pub["unavailable_reason"],
                "status": "running",
                "mode": active["mode"],
                "actor": active["actor"],
                "verified": False,
                "verified_at": None,
                "actual_files": None,
                "expected_files": None,
                "actual_bytes": None,
                "expected_bytes": None,
                "removed_target_files": 0,
                "removed_target_bytes": 0,
                "job_id": active["job_id"],
                "error": None,
                "updated_at": None,
            })

        dedup = self._dedup_accounting()
        return {
            "schema_version": 1,
            "targets": list(pub_by_id.values()),
            "items": items,
            "center_summary": dedup["summary"],
            "center_by_result": dedup["per_dataset"],
        }

    @contextmanager
    def _db(self, write=False):
        with _db_tx(self.db_path, write=write) as db:
            yield db

    def _is_superseded(self, rid):
        with self.results._db() as db:
            row = db.execute(
                "SELECT 1 FROM supersessions WHERE superseded_id = ? LIMIT 1", (rid,)
            ).fetchone()
        return row is not None

    def maybe_auto_sync(self, rid):
        """Automatically start sync jobs (actor='auto') to `role='replica'` targets with `auto_sync=True`
        once a non-superseded dataset version is verified in the center archive (`center.kind == 'archive'`
        and `center.verified is True`). Each `(result_id, target_id)` is attempted at most once; failures
        are recorded for visibility on /dash/datasets and never silently retried."""
        rid = identifier(rid)
        auto_targets = [
            t for t in self._targets
            if t["role"] == "replica" and t.get("auto_sync") and "sync" in t["modes"]
        ]
        if not auto_targets:
            return []
        try:
            src_manifest = self.results.manifest(rid)
        except ResultError:
            return []
        if not src_manifest.get("dataset"):
            return []
        if self._is_superseded(rid):
            return []
        try:
            ds = dataset_download.Dataset(self.results, rid)
        except ResultError:
            return []
        center = self._center_presence(ds)
        if center["kind"] != "archive" or not center["verified"]:
            return []

        outcomes = []
        for target in auto_targets:
            tid = target["id"]
            with self._db(write=True) as db:
                if db.execute(
                    "SELECT 1 FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                    (rid, tid),
                ).fetchone():
                    continue
                loc = db.execute(
                    "SELECT status, verified FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                    (rid, tid),
                ).fetchone()
                if loc and loc["status"] == "synced" and loc["verified"]:
                    continue
                now = time.time()
                db.execute(
                    "INSERT INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error) "
                    "VALUES (?, ?, ?, 'starting', NULL, NULL)",
                    (rid, tid, now),
                )
            try:
                started = self.start(
                    rid, tid, "sync", actor="auto", request_id=f"auto-sync:{rid}:{tid}"
                )
                jid = started["job"]["id"]
                with self._db(write=True) as db:
                    db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='started', job_id=?, error=NULL "
                        "WHERE result_id=? AND target_id=?",
                        (jid, rid, tid),
                    )
                outcomes.append({"target_id": tid, "status": "started", "job_id": jid, "error": None})
            except Exception as exc:  # noqa: BLE001
                err_text = str(exc)[:500]
                is_running = isinstance(exc, ResultError) and exc.code == "storage_job_running"
                rec_status = "skipped_active" if is_running else "failed"
                with self._db(write=True) as db:
                    db.execute(
                        "UPDATE dataset_storage_auto_sync SET status=?, error=? WHERE result_id=? AND target_id=?",
                        (rec_status, err_text, rid, tid),
                    )
                if not is_running:
                    _record_storage_result(self.db_path, {
                        "result_id": rid, "target_id": tid, "target_name": target["name"],
                        "target_role": target["role"], "status": "failed", "mode": "sync",
                        "verified": False, "verified_at": None,
                        "actual_files": None, "expected_files": None,
                        "actual_bytes": None, "expected_bytes": None,
                        "job_id": "", "removed_source_files": 0, "removed_source_bytes": 0,
                        "protected_files": 0, "error": err_text, "updated_at": time.time(),
                        "actor": "auto",
                    })
                outcomes.append({"target_id": tid, "status": rec_status, "job_id": None, "error": err_text})
        return outcomes

    def start(self, rid, target_id, mode, *, confirm_result_id=None, actor="admin", request_id=None):
        rid = identifier(rid)
        if not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id):
            raise ValueError("invalid target_id")
        if mode not in VALID_JOB_MODES:
            raise ValueError("mode must be sync, move, or delete")
        if mode == "move" and confirm_result_id != rid:
            raise ResultError(400, "confirmation_required", "挪动数据会清理中心源文件，必须显式确认 confirm_result_id")
        if mode == "delete" and confirm_result_id != rid:
            raise ResultError(400, "confirmation_required", "从存储目标删除版本目录必须显式确认 confirm_result_id")
        target = self._by_id.get(target_id)
        if target is None:
            raise ResultError(404, "storage_target_not_found", f"中心未配置存储目标 {target_id}")
        if mode == "delete":
            if target["layout"] != "dataset_tar":
                raise ResultError(
                    409, "storage_delete_unsupported",
                    f"存储目标 {target['name']} 使用共享帧目录布局（{target['layout']}），不支持按版本目录删除",
                )
        elif mode not in target["modes"]:
            raise ResultError(409, "storage_mode_unsupported", f"存储目标 {target['name']} 不支持 {mode}")
        available, reason = _target_availability(target)
        if not available:
            raise ResultError(409, "storage_target_unavailable", reason or f"存储目标 {target['name']} 当前不可用")

        src_manifest = self.results.manifest(rid)
        if not src_manifest.get("dataset"):
            raise ResultError(409, "not_a_dataset", "该结果不是数据集")
        if mode != "delete":
            ds = dataset_download.Dataset(self.results, rid)
            center = self._center_presence(ds)
            if center["status"] != "present":
                can_complete_move = False
                if mode == "move" and target["kind"] == "directory" and target["layout"] == "archive_frames":
                    arch_root = self.jobs.dataset_archive.path if self.jobs.dataset_archive else None
                    cov = _move_coverage(ds, target, self.jobs.dir, arch_root)
                    if cov["complete"]:
                        can_complete_move = True
                    else:
                        raise ResultError(
                            409, "dataset_source_incomplete",
                            f"中心磁盘与目标 {target['name']} 合计仍缺少 {cov['missing_both_files']} 个文件"
                            f"（中心在盘 {cov['center_present_files']}/{cov['expected_files']}，"
                            f"目标已有 {cov['covered_from_target_files']} 个），无法挪动",
                        )
                if not can_complete_move:
                    raise ResultError(
                        409, "dataset_source_incomplete",
                        f"中心磁盘缺少该版本的全部文件（当前 {center['present_files']}/{center['expected_files']}），无法{('挪动' if mode == 'move' else '同步')}"
                    )

        active = [
            j for j in self._storage_jobs_for(rid)
            if j["target_id"] == target_id and j["queue_state"] in ACTIVE_STATES
        ]
        if active:
            raise ResultError(409, "storage_job_running", f"该版本到 {target['name']} 已有存储作业进行中：{active[0]['job_id']}")

        if mode == "delete":
            label = f"从{target['name']}删除数据集：{rid}"
        else:
            verb = "挪动" if mode == "move" else "同步"
            label = f"{verb}数据集：{rid} → {target['name']}"
        argv = ["--result-id", rid, "--target-id", target_id, "--mode", mode, "--out", "@out"]
        spec = {
            "bin": "dataset_storage",
            "argv": argv,
            "label": label,
            "device_access": "none",
            "resources": [f"dataset-storage:{rid}:{target_id}"],
            **({"actor_id": actor} if actor else {}),
        }
        job = self.jobs.start(spec, b"", request_id=request_id)
        return {
            "schema_version": 1,
            "result_id": rid,
            "target_id": target_id,
            "target_name": target["name"],
            "mode": mode,
            "job": job,
        }


def validate_storage_argv(argv):
    if not isinstance(argv, list) or len(argv) != 8:
        raise ValueError("dataset_storage requires exact internal arguments")
    if (
        argv[0] != "--result-id"
        or argv[2] != "--target-id"
        or argv[4] != "--mode"
        or argv[6] != "--out"
        or argv[7] != "@out"
    ):
        raise ValueError("invalid dataset_storage arguments")
    identifier(argv[1])
    if not TARGET_ID.fullmatch(argv[3]):
        raise ValueError("invalid dataset_storage target_id")
    if argv[5] not in VALID_JOB_MODES:
        raise ValueError("dataset_storage mode must be sync, move, or delete")


def _main(argv=None):
    ap = argparse.ArgumentParser(description="Center worker: dataset storage sync/move/delete and verification")
    ap.add_argument("--result-id", required=True)
    ap.add_argument("--target-id", required=True)
    ap.add_argument("--mode", choices=("sync", "move", "delete"), required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    data_root = os.environ.get("HG_DATA_ROOT")
    jobs_dir = os.environ.get("HG_JOBS_DIR")
    storage_config = os.environ.get("HG_DATASET_STORAGE_CONFIG")
    node_id = os.environ.get("PF_NODE_ID")
    job_id = os.environ.get("PF_JOB_ID")
    actor = os.environ.get("PF_JOB_ACTOR") or "admin"
    archive_root = os.environ.get("HG_DATASET_ARCHIVE") or None
    if not all((data_root, jobs_dir, storage_config, node_id, job_id)):
        sys.exit("dataset_storage: missing required node environment variables")
    history_raw = os.environ.get("HG_HISTORY_ROOTS")
    history_dirs = json.loads(history_raw) if history_raw else []
    try:
        run_storage_job(
            args.result_id, args.target_id, args.mode, args.out,
            data_root, jobs_dir, archive_root, storage_config,
            node_id, job_id, actor, history_dirs=history_dirs,
        )
    except (StorageError, ResultError, OSError, ValueError) as exc:
        sys.exit(f"dataset_storage: {exc}")


if __name__ == "__main__":
    _main()
