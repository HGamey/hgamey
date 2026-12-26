"""Manage center disk space for finished job outputs (`_jobs/<id>/out`) and legacy unreferenced
archive trees: cold-storage offload with per-file verification and restore, purged-capture leftover
offload with source-file protection, batch actions, strict fail-closed reference/lease guards,
and durable per-item audit logging."""
import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from urllib.parse import quote

from artifact_io import RefCommitLock, SafeRoot, relative_path
import dash_cache
import dataset_storage
import job_runtime
import node_lease

JOB_ID_RE = re.compile(r"[0-9a-f]{12}\Z")
JOB_OWNER_RE = re.compile(r"^job-([0-9a-f]{12})(?:\Z|[^0-9a-f])")
JOB_REF_RE = re.compile(r"job:([0-9a-f]{12}):")
ARCHIVE_PATH_REF_RE = re.compile(r"archive:([^\s\"']+)")
FREE_JOB_ID_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-f]{12})(?![0-9a-fA-F])")
ATTACHMENT_META_RE = re.compile(r"([0-9a-f]{32})\.json\Z")
ARCHIVE_TREE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
PLAN_ID_RE = re.compile(r"[0-9a-f]{12,24}\Z")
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
OFFLOAD_SCHEMA = "hgamey/job-output-offload@1"
ARCHIVE_DISCARD_SCHEMA = "hgamey/archive-tree-discard@1"
MANIFEST_READ_LIMIT = 128 << 20
ATTACHMENT_READ_LIMIT = 16 << 20
ACTIVE_QUEUE_STATES = {"preparing", "queued", "claimed", "blocked"}
VALID_CLEANUP_CATEGORIES = {"all", "unreferenced_job", "purged_capture_leftover", "offloaded_job", "legacy_archive"}
VALID_DISCARD_SCOPES = {"center", "cold", "all"}
VALID_OFFLOAD_MODES = {"offload-batch", "restore"}
MAX_BATCH_ITEMS = 500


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


def _lstat_or_none(path):
    """Return `os.lstat(path)` if present, `None` ONLY on explicit `FileNotFoundError`,
    and re-raise all other `OSError` (e.g. EIO, EACCES, ESTALE) so IO faults are never mistaken for absence."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _lstat_at_or_none(name, dir_fd):
    """Return `os.lstat(name, dir_fd=dir_fd)` if present, `None` ONLY on explicit `FileNotFoundError`,
    and re-raise all other `OSError` (e.g. EIO, EACCES, ESTALE)."""
    try:
        return os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None


def _rmtree_at(name, dir_fd):
    """Delete the directory `name` below `dir_fd` without following symlinks.

    Replaces `shutil.rmtree(name, dir_fd=dir_fd)`: that parameter exists only on Python >= 3.11, the
    center runs 3.10. Every step is relative to an fd (`O_NOFOLLOW`, `dir_fd=`), a symlink is unlinked
    and never entered, and a directory swapped between lstat and open is refused."""
    st = os.lstat(name, dir_fd=dir_fd)
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, "not a real directory (symlink or file)", name)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=dir_fd)
    try:
        if not os.path.samestat(st, os.fstat(fd)):
            raise OSError(errno.EBUSY, "directory replaced while deleting", name)
        _rmtree_children(fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dir_fd)


def _rmtree_children(fd):
    with os.scandir(fd) as it:
        entries = [(e.name, e.is_dir(follow_symlinks=False)) for e in it]
    for child, is_dir in entries:
        if is_dir:
            cst = os.lstat(child, dir_fd=fd)
            cfd = os.open(child, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=fd)
            try:
                if not os.path.samestat(cst, os.fstat(cfd)):
                    raise OSError(errno.EBUSY, "directory replaced while deleting", child)
                _rmtree_children(cfd)
            finally:
                os.close(cfd)
            os.rmdir(child, dir_fd=fd)
        else:
            os.unlink(child, dir_fd=fd)


def _open_cold_jobs_root_fd(cold_base_path, target_name):
    """Open `<cold_base_path>/job-outputs` as an `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` fd and
    return `(root_fd, f'{st.st_dev}:{st.st_ino}')` derived directly from `os.fstat(root_fd)`.
    Caller MUST close `root_fd`."""
    base_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    dir_flags = base_flags | os.O_NOFOLLOW
    try:
        base_fd = os.open(str(cold_base_path), base_flags)
    except FileNotFoundError as exc:
        raise DiscardError(
            409, "cold_copy_missing",
            f"冷存储 {target_name} 根目录不可访问（冷存储可能未挂载），拒绝标记为已丢弃，已保留原迁移与取回记录",
        ) from exc
    except NotADirectoryError as exc:
        raise DiscardError(
            409, "invalid_cold_dir",
            f"冷存储 {target_name} 根目录不是普通目录，拒绝删除",
        ) from exc
    try:
        try:
            root_fd = os.open("job-outputs", dir_flags, dir_fd=base_fd)
        except FileNotFoundError as exc:
            raise DiscardError(
                409, "cold_copy_missing",
                f"冷存储 {target_name} 上未找到 job-outputs 目录（冷存储可能未挂载），拒绝标记为已丢弃，已保留原迁移与取回记录",
            ) from exc
        except OSError as exc:
            if getattr(exc, "errno", None) in (errno.ELOOP, errno.ENOTDIR):
                raise DiscardError(
                    409, "invalid_cold_dir",
                    f"冷存储 {target_name} 的 job-outputs 是符号链接或非目录，拒绝删除",
                ) from exc
            raise
    finally:
        os.close(base_fd)
    try:
        st_root = os.fstat(root_fd)
        if not stat.S_ISDIR(st_root.st_mode):
            raise DiscardError(
                409, "invalid_cold_dir",
                f"冷存储 {target_name} 的 job-outputs 不是普通目录，拒绝删除",
            )
        return root_fd, f"{st_root.st_dev}:{st_root.st_ino}"
    except BaseException:
        os.close(root_fd)
        raise


def _validate_cold_job_subdir_at(root_fd, jid, target_name, *, require_content):
    """Validate `jid` (and its optional `out` subdir) strictly relative to an already-verified
    `job-outputs` directory fd (`root_fd`). Returns `lstat` result or `None` if absent."""
    st_dir = _lstat_at_or_none(jid, root_fd)
    if st_dir is None:
        return None
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        raise DiscardError(
            409, "invalid_cold_dir",
            f"冷存储 {target_name} 副本目录 {jid} 是符号链接或非目录，拒绝删除",
        )
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        job_fd = os.open(jid, dir_flags, dir_fd=root_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if getattr(exc, "errno", None) in (errno.ELOOP, errno.ENOTDIR):
            raise DiscardError(
                409, "invalid_cold_dir",
                f"冷存储 {target_name} 副本目录 {jid} 是符号链接或非目录，拒绝删除",
            ) from exc
        raise
    try:
        st_out = _lstat_at_or_none("out", job_fd)
        if st_out is not None:
            if stat.S_ISLNK(st_out.st_mode) or not stat.S_ISDIR(st_out.st_mode):
                raise DiscardError(
                    409, "invalid_cold_dir",
                    f"冷存储 {target_name} 副本路径 {jid}/out 是符号链接或非目录，拒绝删除",
                )
        elif _lstat_at_or_none("offload-meta.json", job_fd) is None and require_content:
            raise DiscardError(
                409, "cold_copy_missing",
                f"冷存储 {target_name} 副本目录 job-outputs/{jid} 不完整（缺少 out 与 offload-meta.json），拒绝标记为已丢弃",
            )
    finally:
        os.close(job_fd)
    return st_dir


def _measure_dir_strict_at(root_fd, name):
    """Non-symlink-following walk strictly relative to an open `root_fd`, returning
    `(total_bytes, file_count, exact, first_error)`."""
    total_bytes = 0
    file_count = 0
    exact = True
    first_error = None
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        top_fd = os.open(name, dir_flags, dir_fd=root_fd)
    except OSError as exc:
        return 0, 0, False, str(exc)
    stack = [top_fd]
    try:
        while stack:
            cur_fd = stack.pop()
            try:
                with os.scandir(cur_fd) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError as exc:
                            exact = False
                            if first_error is None:
                                first_error = str(exc)
                            continue
                        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                            try:
                                sub_fd = os.open(entry.name, dir_flags, dir_fd=cur_fd)
                                stack.append(sub_fd)
                            except OSError as exc:
                                exact = False
                                if first_error is None:
                                    first_error = str(exc)
                        elif stat.S_ISREG(st.st_mode):
                            total_bytes += st.st_size
                            file_count += 1
            except OSError as exc:
                exact = False
                if first_error is None:
                    first_error = str(exc)
            finally:
                os.close(cur_fd)
    finally:
        for leftover_fd in stack:
            try:
                os.close(leftover_fd)
            except OSError:
                pass
    return total_bytes, file_count, exact, first_error


def _cold_dir_identity(path):
    """Return `(real_path, dev_ino_or_None)` identifying a physical directory."""
    raw = str(path)
    real = os.path.realpath(raw)
    try:
        st = os.stat(raw)
        dev_ino = (st.st_dev, st.st_ino)
    except OSError:
        dev_ino = None
    return real, dev_ino


def _cold_storage_identities(path, jid=None):
    """Return `(real_paths_set, dev_inos_set)` for a cold target's root, `job-outputs/`, and
    optional `job-outputs/<jid>/` so targets sharing either their root OR their `job-outputs`
    subtree (via symlink or bind mount) are detected as aliases."""
    reals = set()
    dev_inos = set()
    candidates = [Path(path), Path(path) / "job-outputs"]
    if jid:
        candidates.append(Path(path) / "job-outputs" / jid)
    for idx, p in enumerate(candidates):
        if idx == 0:
            real, di = _cold_dir_identity(p)
            reals.add(real)
            if di is not None:
                dev_inos.add(di)
        else:
            # Include existing (or symlinked) job-outputs / job-outputs/<jid> paths.
            try:
                if _lstat_or_none(p) is None:
                    continue
            except OSError:
                continue
            real, di = _cold_dir_identity(p)
            reals.add(real)
            if di is not None:
                dev_inos.add(di)
    return reals, dev_inos


def _equivalent_cold_target_ids(target, all_targets, jid=None):
    """Return sorted list of configured directory-cold target IDs (always including `target['id']`)
    that resolve to the same physical directory as `target` at root, `job-outputs/`, or `job-outputs/<jid>`."""
    tid = target["id"]
    path = target.get("_path") or target.get("path")
    if not path:
        return [tid]
    reals_a, dis_a = _cold_storage_identities(path, jid=jid)
    found = {tid}
    for other in all_targets or ():
        oid = other.get("id")
        if not oid or oid == tid:
            continue
        if other.get("role") != "cold" or other.get("kind") != "directory":
            continue
        opath = other.get("_path") or other.get("path")
        if not opath:
            continue
        reals_b, dis_b = _cold_storage_identities(opath, jid=jid)
        if (reals_a & reals_b) or (dis_a & dis_b):
            found.add(oid)
    return sorted(found)


def _validate_cold_offload_layout(target, jid):
    """Ensure the cold target's `job-outputs/`, `job-outputs/<jid>/`, and `job-outputs/<jid>/out/`
    (whichever already exist) are real non-symlink directories strictly inside the target root —
    matching discard's strict structure check so offload can never follow a symlinked `job-outputs`."""
    tpath = target.get("_path") or target.get("path")
    tname = target.get("name") or target.get("id")
    cold_base = Path(tpath).resolve()
    cold_jobs_root = Path(tpath) / "job-outputs"
    st_root = _lstat_or_none(cold_jobs_root)
    if st_root is None:
        return
    if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        raise DiscardError(409, "invalid_cold_dir", f"冷存储 {tname} 的 job-outputs 是符号链接或非目录，拒绝迁入")
    if cold_jobs_root.resolve().parent != cold_base:
        raise DiscardError(409, "invalid_cold_dir", f"冷存储 {tname} 的 job-outputs 目录越界，拒绝迁入")
    cold_job_dir = cold_jobs_root / jid
    st_dir = _lstat_or_none(cold_job_dir)
    if st_dir is None:
        return
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        raise DiscardError(409, "invalid_cold_dir", f"冷存储 {tname} 副本目录 {jid} 是符号链接或非目录，拒绝迁入")
    if cold_job_dir.resolve().parent != cold_jobs_root.resolve():
        raise DiscardError(409, "invalid_cold_dir", f"冷存储 {tname} 副本目录 {jid} 越界，拒绝迁入")
    cold_out = cold_job_dir / "out"
    st_out = _lstat_or_none(cold_out)
    if st_out is None:
        return
    if stat.S_ISLNK(st_out.st_mode) or not stat.S_ISDIR(st_out.st_mode):
        raise DiscardError(409, "invalid_cold_dir", f"冷存储 {tname} 副本路径 {jid}/out 是符号链接或非目录，拒绝迁入")
    if cold_out.resolve().parent != cold_job_dir.resolve():
        raise DiscardError(409, "invalid_cold_dir", f"冷存储 {tname} 副本路径 {jid}/out 越界，拒绝迁入")


def _dir_size_and_files(path):
    """Fast non-symlink-following walk returning `(total_bytes, file_count)` under `path`."""
    total_bytes, file_count, _, _ = _measure_dir_strict(path)
    return total_bytes, file_count


def _measure_dir_strict(path):
    """Non-symlink-following walk returning `(total_bytes, file_count, exact, first_error)`.
    `exact` is False if any directory listing or stat encountered an OSError."""
    total_bytes = 0
    file_count = 0
    exact = True
    first_error = None
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        exact = False
                        if first_error is None:
                            first_error = str(exc)
                        continue
                    mode = st.st_mode
                    if stat.S_ISREG(mode):
                        file_count += 1
                        total_bytes += st.st_size
                    elif stat.S_ISDIR(mode):
                        stack.append(entry.path)
        except OSError as exc:
            exact = False
            if first_error is None:
                first_error = str(exc)
    return total_bytes, file_count, exact, first_error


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


def _validate_archive_tree_name(name):
    if not isinstance(name, str) or not ARCHIVE_TREE_RE.fullmatch(name) or name in (".", "..", "frames"):
        raise ValueError("invalid archive tree name")
    return name


def _parse_ended_before(value):
    """Parse optional `ended_before` filter: epoch float/int or `YYYY-MM-DD` (UTC midnight end of previous day / start of that day)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            if len(text) == 10:
                dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                return dt.timestamp()
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError as exc:
            raise ValueError(f"invalid ended_before timestamp or date: {value!r}") from exc
    raise ValueError("ended_before must be a date (YYYY-MM-DD) or unix timestamp")


def _normalize_rel_path(rel):
    """Normalize a POSIX path relative to a job's `out/` directory using the exact component
    semantics of `artifact_io.open_relative`. Preserves spaces and valid filename punctuation;
    rejects empty strings, NUL bytes, absolute paths, and `..` traversal components."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    if os.path.isabs(rel) or rel.startswith("/"):
        return None
    raw_parts = rel.split("/")
    if ".." in raw_parts:
        return None
    parts = [p for p in raw_parts if p not in ("", ".")]
    if not parts:
        return None
    norm = "/".join(parts)
    try:
        return relative_path(norm)
    except ValueError:
        return None


def _parse_structured_job_path(value):
    """Parse an exact structured `job:<12hex>:<rel_path>` reference without truncating on spaces
    or filename punctuation. Returns `(job_id, normalized_rel_path)` or `(None, None)` if malformed."""
    if not isinstance(value, str) or not value.startswith("job:"):
        return None, None
    parts = value.split(":", 2)
    if len(parts) != 3:
        return None, None
    _, jid, raw_rel = parts
    if not JOB_ID_RE.fullmatch(jid):
        return None, None
    if JOB_REF_RE.search(raw_rel):
        return None, None
    rel = _normalize_rel_path(raw_rel)
    if not rel:
        return None, None
    return jid, rel


def _connect_sqlite_ro(db_path, timeout=10):
    """Open an existing SQLite database strictly read-only without ever creating an empty file."""
    abs_path = os.path.abspath(db_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"SQLite 数据库文件缺失：{abs_path}")
    uri = "file:" + quote(abs_path, safe="/") + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=timeout)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=10000")
    return db


def _is_protected_rel(rel, protected_set):
    """True if `rel` matches an exact protected file path or sits inside a protected directory prefix."""
    if not protected_set:
        return False
    if rel in protected_set:
        return True
    for pref in protected_set:
        if rel.startswith(pref + "/"):
            return True
    return False


def _walk_regular_files(root_path):
    """Yield `(rel_posix, full_path, stat_result)` for regular non-symlink files under `root_path`."""
    root_str = str(root_path)
    prefix_len = len(root_str.rstrip("/")) + 1
    stack = [root_str]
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
                    if stat.S_ISDIR(mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(mode):
                        rel = entry.path[prefix_len:].replace(os.sep, "/")
                        yield rel, entry.path, st
        except OSError:
            continue


def _prune_empty_dirs(root_path):
    """Remove empty subdirectories strictly below `root_path`, never removing `root_path` itself."""
    root = Path(root_path)
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        p = Path(dirpath)
        if p == root:
            continue
        try:
            if not any(os.scandir(p)):
                p.rmdir()
        except OSError:
            pass


def _sha256_file(path, expected_bytes):
    h = hashlib.sha256()
    seen = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            seen += len(chunk)
    if seen != expected_bytes:
        raise OSError(f"file byte count changed while hashing ({seen} != {expected_bytes})")
    return h.hexdigest()


def _copy_file_atomic(src_path, dst_path, expected_bytes, *, skip_if_present=True, expected_sha256=None, rel_label=None):
    """Stream `src_path` to `dst_path` atomically while computing SHA-256 in a single read pass.
    Never re-reads `dst_path`. If `expected_sha256` is given and differs, refuses to commit and raises DiscardError."""
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if skip_if_present and expected_sha256 is None:
        if dst.is_file() and not dst.is_symlink() and dst.stat().st_size == expected_bytes:
            return _sha256_file(src_path, expected_bytes)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    copied = 0
    h = hashlib.sha256()
    try:
        with open(src_path, "rb") as src_fh, open(tmp, "wb") as dst_fh:
            while True:
                chunk = src_fh.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                dst_fh.write(chunk)
                copied += len(chunk)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        if copied != expected_bytes:
            raise OSError(f"copied byte count mismatch ({copied} != {expected_bytes})")
        digest = h.hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            label = rel_label or str(dst.name)
            raise DiscardError(
                500, "restore_verify_failed",
                f"冷存储副本校验失败（SHA-256 不一致）：{label}（期望 {expected_sha256[:12]}，实际 {digest[:12]}）",
            )
        os.replace(tmp, dst)
        return digest
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _measure_leftover_strict(out_dir, protected_set):
    """Non-symlink-following walk of `out_dir` separating protected paths from non-protected leftovers.
    Returns `(leftover_bytes, leftover_files, leftover_non_reg, protected_files, protected_bytes, exact, first_error)`."""
    leftover_bytes = 0
    leftover_files = 0
    leftover_non_reg = 0
    protected_files = 0
    protected_bytes = 0
    exact = True
    first_error = None
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        top_fd = os.open(str(out_dir), dir_flags)
    except OSError as exc:
        return 0, 0, 0, 0, 0, False, str(exc)
    stack = [(top_fd, "")]
    try:
        while stack:
            cur_fd, rel_prefix = stack.pop()
            try:
                with os.scandir(cur_fd) as it:
                    for entry in it:
                        name = entry.name
                        rel = f"{rel_prefix}/{name}" if rel_prefix else name
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError as exc:
                            exact = False
                            if first_error is None:
                                first_error = str(exc)
                            continue
                        is_prot = _is_protected_rel(rel, protected_set)
                        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                            try:
                                sub_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                                stack.append((sub_fd, rel))
                            except OSError as exc:
                                exact = False
                                if first_error is None:
                                    first_error = str(exc)
                        elif stat.S_ISREG(st.st_mode):
                            if is_prot:
                                protected_files += 1
                                protected_bytes += st.st_size
                            else:
                                leftover_files += 1
                                leftover_bytes += st.st_size
                        elif not is_prot:
                            leftover_non_reg += 1
            except OSError as exc:
                exact = False
                if first_error is None:
                    first_error = str(exc)
            finally:
                os.close(cur_fd)
    finally:
        for rem_fd, _ in stack:
            try:
                os.close(rem_fd)
            except OSError:
                pass
    return leftover_bytes, leftover_files, leftover_non_reg, protected_files, protected_bytes, exact, first_error


def _delete_leftover_children(fd, rel_prefix, protected_set):
    """Delete ONLY non-protected entries under an open directory fd without following symlinks,
    pruning empty subdirectories while preserving all protected paths and their ancestor dirs."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    with os.scandir(fd) as it:
        entries = list(it)
    for entry in entries:
        name = entry.name
        rel = f"{rel_prefix}/{name}" if rel_prefix else name
        if _is_protected_rel(rel, protected_set):
            continue
        st = os.lstat(name, dir_fd=fd)
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            cfd = os.open(name, dir_flags, dir_fd=fd)
            try:
                if not os.path.samestat(st, os.fstat(cfd)):
                    raise OSError(errno.EBUSY, "directory replaced while deleting", rel)
                _delete_leftover_children(cfd, rel, protected_set)
                with os.scandir(cfd) as sub_it:
                    is_empty = next(sub_it, None) is None
            finally:
                os.close(cfd)
            if is_empty:
                os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)


def _delete_leftover_tree(out_dir, protected_set):
    """Remove all non-protected leftover files/symlinks and empty subdirs under `out_dir`,
    preserving `out_dir` itself and every file/dir matched by `protected_set`."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    st = os.lstat(str(out_dir))
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, "not a real directory", str(out_dir))
    fd = os.open(str(out_dir), dir_flags)
    try:
        if not os.path.samestat(st, os.fstat(fd)):
            raise OSError(errno.EBUSY, "output directory replaced while deleting", str(out_dir))
        _delete_leftover_children(fd, "", protected_set)
    finally:
        os.close(fd)


def _cold_copy_conflicts_with_refs_at(root_fd, jid, protected_set, raw_rel_paths):
    """Walk `<jid>/out` strictly relative to an already-verified `job-outputs` directory fd (`root_fd`)
    without following symlinks, checking whether ANY present file or directory matches current
    `protected_set` or `raw_rel_paths`.
    Returns `(conflicting_rel_or_None, io_error_or_None)` (fail-closed on any IO/symlink error)."""
    if not protected_set and not raw_rel_paths:
        return None, None
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        job_fd = os.open(jid, dir_flags, dir_fd=root_fd)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, str(exc)
    try:
        try:
            out_fd = os.open("out", dir_flags, dir_fd=job_fd)
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            return None, str(exc)
    finally:
        os.close(job_fd)
    stack = [(out_fd, "")]
    try:
        while stack:
            cur_fd, rel_prefix = stack.pop()
            try:
                with os.scandir(cur_fd) as it:
                    entries = list(it)
            except OSError as exc:
                os.close(cur_fd)
                return None, str(exc)
            try:
                for entry in entries:
                    name = entry.name
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    if _is_protected_rel(rel, protected_set) or rel in raw_rel_paths:
                        return rel, None
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        return None, str(exc)
                    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                        try:
                            sub_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                        except OSError as exc:
                            return None, str(exc)
                        stack.append((sub_fd, rel))
                    elif stat.S_ISLNK(st.st_mode):
                        prefix = rel + "/"
                        if any(p.startswith(prefix) for p in protected_set) or any(
                            p.startswith(prefix) for p in raw_rel_paths
                        ):
                            return rel, None
            finally:
                os.close(cur_fd)
    finally:
        for rem_fd, _ in stack:
            try:
                os.close(rem_fd)
            except OSError:
                pass
    return None, None


def _collect_unclassified_job_refs(obj, out_set):
    """Recursively collect every 12-hex job ID referenced via `job:<id>:` inside `obj`."""
    if isinstance(obj, str):
        if "job:" in obj:
            for jid in JOB_REF_RE.findall(obj):
                out_set.add(jid)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and "job:" in k:
                for jid in JOB_REF_RE.findall(k):
                    out_set.add(jid)
            _collect_unclassified_job_refs(v, out_set)
    elif isinstance(obj, list):
        for item in obj:
            _collect_unclassified_job_refs(item, out_set)


def _extract_manifest_details(raw_bytes, source_name, *, source_job_id=None, source_path=None):
    """Strictly parse a dataset-manifest or previews JSON document.
    Returns `(job_ids, dataset_raw_file_refs, preview_file_refs, archive_top_dirs,
              compact_prov_refs, manifest_frame_jobs, manifest_clean, whole_protected_jobs,
              manifest_protected_files, unclassified_ref_jobs)`."""
    text = raw_bytes.decode("utf-8")
    doc = json.loads(text)
    if not isinstance(doc, dict):
        raise ValueError(f"{source_name} JSON 根节点不是对象")
    found = set(JOB_REF_RE.findall(text))
    raw_file_refs = set()
    compact_prov_refs = set()
    preview_file_refs = set()
    archive_tops = set()
    manifest_frame_jobs = set()
    whole_protected_jobs = set()
    manifest_protected_files = set()
    unclassified_ref_jobs = set()
    manifest_clean = True

    def _record_manifest_protected(val):
        nonlocal manifest_clean
        if isinstance(val, str) and val.startswith("job:"):
            ref_jid, rel = _parse_structured_job_path(val)
            if ref_jid and rel:
                manifest_protected_files.add((ref_jid, rel))
                found.add(ref_jid)
            else:
                manifest_clean = False
                _collect_unclassified_job_refs(val, unclassified_ref_jobs)
        else:
            before = len(unclassified_ref_jobs)
            _collect_unclassified_job_refs(val, unclassified_ref_jobs)
            if len(unclassified_ref_jobs) > before:
                manifest_clean = False

    jobs_list = doc.get("jobs")
    if isinstance(jobs_list, list):
        for jid in jobs_list:
            if isinstance(jid, str) and JOB_ID_RE.fullmatch(jid):
                found.add(jid)
                manifest_frame_jobs.add(jid)
            else:
                _collect_unclassified_job_refs(jid, unclassified_ref_jobs)
    else:
        _collect_unclassified_job_refs(jobs_list, unclassified_ref_jobs)

    is_previews = source_name == "previews" or (
        isinstance(doc.get("files"), list) and "frames" not in doc
    )
    if is_previews:
        src_valid = isinstance(source_job_id, str) and bool(JOB_ID_RE.fullmatch(source_job_id))
        base_dir = posixpath.dirname(_normalize_rel_path(source_path) or "") if source_path else ""
        files_val = doc.get("files")
        if files_val is not None and not isinstance(files_val, list):
            manifest_clean = False
            if src_valid:
                whole_protected_jobs.add(source_job_id)
            _collect_unclassified_job_refs(files_val, unclassified_ref_jobs)
            files_iter = ()
        else:
            files_iter = files_val or ()
        for item in files_iter:
            if not isinstance(item, str):
                manifest_clean = False
                if src_valid:
                    whole_protected_jobs.add(source_job_id)
                _collect_unclassified_job_refs(item, unclassified_ref_jobs)
                continue
            if item.startswith("job:"):
                ref_jid, rel = _parse_structured_job_path(item)
                if ref_jid and rel:
                    preview_file_refs.add((ref_jid, rel))
                    found.add(ref_jid)
                else:
                    manifest_clean = False
                    if src_valid:
                        whole_protected_jobs.add(source_job_id)
                    _collect_unclassified_job_refs(item, unclassified_ref_jobs)
            else:
                _collect_unclassified_job_refs(item, unclassified_ref_jobs)
                if src_valid:
                    joined = posixpath.join(base_dir, item) if base_dir else item
                    rel = _normalize_rel_path(joined)
                    if rel:
                        preview_file_refs.add((source_job_id, rel))
                    else:
                        manifest_clean = False
                        whole_protected_jobs.add(source_job_id)
        for k, v in doc.items():
            if k != "files":
                _collect_unclassified_job_refs(v, unclassified_ref_jobs)
    else:
        if not isinstance(doc.get("frames"), list):
            manifest_clean = False
        timing = doc.get("timing")
        if isinstance(timing, dict):
            for tk, tv in timing.items():
                if tk == "source":
                    if isinstance(tv, list):
                        for elem in tv:
                            _record_manifest_protected(elem)
                    else:
                        _record_manifest_protected(tv)
                else:
                    _collect_unclassified_job_refs(tv, unclassified_ref_jobs)
        elif timing is not None:
            _collect_unclassified_job_refs(timing, unclassified_ref_jobs)

        for key in ("frames", "excluded_frames"):
            items = doc.get(key)
            if items is None:
                continue
            if not isinstance(items, list):
                manifest_clean = False
                _collect_unclassified_job_refs(items, unclassified_ref_jobs)
                continue
            for item in items:
                if not isinstance(item, dict):
                    manifest_clean = False
                    _collect_unclassified_job_refs(item, unclassified_ref_jobs)
                    continue
                jid = item.get("job")
                if isinstance(jid, str) and JOB_ID_RE.fullmatch(jid):
                    found.add(jid)
                    manifest_frame_jobs.add(jid)
                for fk, fv in item.items():
                    if fk == "tiers":
                        if not isinstance(fv, dict):
                            manifest_clean = False
                            _collect_unclassified_job_refs(fv, unclassified_ref_jobs)
                            continue
                        for channels in fv.values():
                            if not isinstance(channels, dict):
                                manifest_clean = False
                                _collect_unclassified_job_refs(channels, unclassified_ref_jobs)
                                continue
                            for ch_meta in channels.values():
                                if not isinstance(ch_meta, dict):
                                    manifest_clean = False
                                    _collect_unclassified_job_refs(ch_meta, unclassified_ref_jobs)
                                    continue
                                p = ch_meta.get("path")
                                p_is_archive = isinstance(p, str) and p.startswith("archive:")
                                if isinstance(p, str) and p.startswith("job:"):
                                    ref_jid, rel = _parse_structured_job_path(p)
                                    if ref_jid and rel:
                                        raw_file_refs.add((ref_jid, rel))
                                        found.add(ref_jid)
                                        manifest_frame_jobs.add(ref_jid)
                                    else:
                                        manifest_clean = False
                                        _collect_unclassified_job_refs(p, unclassified_ref_jobs)
                                elif p_is_archive:
                                    arch_rel = p[len("archive:"):].lstrip("/")
                                    top = arch_rel.split("/", 1)[0]
                                    if top:
                                        archive_tops.add(top)
                                    _collect_unclassified_job_refs(p, unclassified_ref_jobs)
                                else:
                                    _collect_unclassified_job_refs(p, unclassified_ref_jobs)
                                for mk, mv in ch_meta.items():
                                    if mk == "path":
                                        continue
                                    if mk == "raw" and p_is_archive and isinstance(mv, dict):
                                        rp = mv.get("path")
                                        if isinstance(rp, str) and rp.startswith("job:"):
                                            ref_jid, rel = _parse_structured_job_path(rp)
                                            if ref_jid and rel:
                                                compact_prov_refs.add((ref_jid, rel))
                                                found.add(ref_jid)
                                                manifest_frame_jobs.add(ref_jid)
                                            else:
                                                manifest_clean = False
                                                _collect_unclassified_job_refs(rp, unclassified_ref_jobs)
                                        else:
                                            _collect_unclassified_job_refs(rp, unclassified_ref_jobs)
                                        for rk, rv in mv.items():
                                            if rk != "path":
                                                _collect_unclassified_job_refs(rv, unclassified_ref_jobs)
                                    else:
                                        _collect_unclassified_job_refs(mv, unclassified_ref_jobs)
                    elif fk == "qc" and isinstance(fv, dict):
                        for qk, qv in fv.items():
                            if qk == "source":
                                _record_manifest_protected(qv)
                            else:
                                _collect_unclassified_job_refs(qv, unclassified_ref_jobs)
                    else:
                        _collect_unclassified_job_refs(fv, unclassified_ref_jobs)

        for k, v in doc.items():
            if k not in ("frames", "excluded_frames", "timing", "jobs"):
                _collect_unclassified_job_refs(v, unclassified_ref_jobs)

    for m in ARCHIVE_PATH_REF_RE.finditer(text):
        top = m.group(1).lstrip("/").split("/", 1)[0]
        if top:
            archive_tops.add(top)

    return (
        frozenset(found),
        frozenset(raw_file_refs),
        frozenset(preview_file_refs),
        frozenset(archive_tops),
        frozenset(compact_prov_refs),
        frozenset(manifest_frame_jobs),
        manifest_clean,
        frozenset(whole_protected_jobs),
        frozenset(manifest_protected_files),
        frozenset(unclassified_ref_jobs),
    )


def _extract_manifest_job_refs(raw_bytes, source_name):
    """Strictly parse a dataset-manifest or previews JSON document and extract all referenced 12-hex job IDs.
    Raises ValueError/UnicodeDecodeError if the file cannot be decoded or parsed as a JSON object."""
    return _extract_manifest_details(raw_bytes, source_name)[0]


def _init_ops_tables(db_path):
    db = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    try:
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS job_output_discards (
            discard_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            at REAL NOT NULL,
            actor TEXT NOT NULL,
            deleted_files INTEGER NOT NULL,
            deleted_bytes INTEGER NOT NULL,
            note TEXT,
            cold_target_id TEXT,
            cold_target_name TEXT,
            cold_deleted_files INTEGER NOT NULL DEFAULT 0,
            cold_deleted_bytes INTEGER NOT NULL DEFAULT 0,
            scope TEXT,
            status TEXT NOT NULL DEFAULT 'completed',
            planned_files INTEGER NOT NULL DEFAULT 0,
            planned_bytes INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            cold_root_identity TEXT,
            mode TEXT,
            protected_files INTEGER NOT NULL DEFAULT 0
        )""")
        disc_cols = {r[1] for r in db.execute("PRAGMA table_info(job_output_discards)").fetchall()}
        for col, ddl in (
            ("cold_target_id", "TEXT"),
            ("cold_target_name", "TEXT"),
            ("cold_deleted_files", "INTEGER NOT NULL DEFAULT 0"),
            ("cold_deleted_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("scope", "TEXT"),
            ("status", "TEXT NOT NULL DEFAULT 'completed'"),
            ("planned_files", "INTEGER NOT NULL DEFAULT 0"),
            ("planned_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("error", "TEXT"),
            ("cold_root_identity", "TEXT"),
            ("mode", "TEXT"),
            ("protected_files", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in disc_cols:
                db.execute(f"ALTER TABLE job_output_discards ADD COLUMN {col} {ddl}")
        db.execute("CREATE INDEX IF NOT EXISTS job_output_discards_by_job ON job_output_discards(job_id, at DESC)")
        db.execute("""CREATE TABLE IF NOT EXISTS job_output_offloads (
            offload_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            at REAL NOT NULL,
            actor TEXT NOT NULL,
            target_id TEXT NOT NULL,
            target_name TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            mode TEXT NOT NULL,
            offloaded_files INTEGER NOT NULL,
            offloaded_bytes INTEGER NOT NULL,
            protected_files INTEGER NOT NULL DEFAULT 0,
            worker_job_id TEXT,
            note TEXT
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS job_output_offloads_by_job ON job_output_offloads(job_id, at DESC)")
        db.execute("""CREATE TABLE IF NOT EXISTS archive_tree_discards (
            discard_id TEXT PRIMARY KEY,
            tree_name TEXT NOT NULL,
            at REAL NOT NULL,
            actor TEXT NOT NULL,
            deleted_files INTEGER NOT NULL,
            apparent_bytes INTEGER NOT NULL,
            reclaimable_bytes INTEGER NOT NULL,
            note TEXT
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS archive_tree_discards_by_at ON archive_tree_discards(at DESC)")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


class JobDiscard:
    """Center/node service for listing unreferenced job outputs and discarding them safely."""

    def __init__(self, jobs, results):
        self.jobs = jobs
        self.results = results
        self._guard = threading.Lock()
        self._op_lock = threading.Lock()
        self._in_flight_discards = set()
        self._ref_cache = {}   # (rid, source_name, src_jid, path, mtime_ns, size) -> details tuple
        self._attachment_ref_cache = {}  # (att_id, mtime_ns, size) -> frozenset(job_ids)
        self._size_cache = {}  # (jid, ended, out_mtime_ns) -> (out_bytes, out_files)
        self._legacy_archive_cache = None  # (cache_key, items)
        self._unreferenced_caches = {}  # query_key -> SnapshotCache
        self._retired_caches = []
        self._closed = False
        root = SafeRoot(jobs.data_root)
        try:
            root.mkdir("_results")
        finally:
            root.close()
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        _init_ops_tables(self.db_path)
        with self._db() as db:
            rows = db.execute("SELECT * FROM job_output_discards ORDER BY at ASC").fetchall()
            offload_rows = db.execute("SELECT * FROM job_output_offloads ORDER BY at ASC").fetchall()
        self._discarded_by_id = {r["job_id"]: self._row_to_record(r) for r in rows}
        self._offload_cache = (self._db_stat_key(), self._build_active_offloads(offload_rows))

    @classmethod
    def for_worker(cls, data_root, jobs_dir):
        """Build a lightweight read-only reference analyzer for the `job_offload` worker subprocess
        reusing the exact same fail-closed reference & leftover classification methods as the server.
        Caller MUST call `close()` when done to release the `SafeRoot` fd."""
        inst = cls.__new__(cls)
        safe_jobs = SafeRoot(jobs_dir)

        class _WorkerArtifacts:
            @staticmethod
            def open_output(src_jid, src_path):
                clean_jid = _validate_job_id(src_jid)
                clean_rel = relative_path(src_path)
                return safe_jobs.open_file(f"{clean_jid}/out/{clean_rel}")

        class _WorkerCenter:
            artifacts = _WorkerArtifacts()

        class _WorkerJobs:
            pass

        wjobs = _WorkerJobs()
        wjobs.data_root = data_root
        wjobs.dir = jobs_dir
        wjobs.center = _WorkerCenter()
        # Center nodes always initialize NodeResearch; treat missing/inaccessible research DB as unknown.
        wjobs.research = True
        wjobs._ref_commit_lock = RefCommitLock(data_root)

        results_db_path = os.path.join(data_root, "_results", "index.sqlite3")

        class _WorkerResults:
            path = results_db_path
            db_path = results_db_path

            @staticmethod
            @contextmanager
            def _db():
                db = _connect_sqlite_ro(results_db_path)
                try:
                    yield db
                finally:
                    db.close()

        inst.jobs = wjobs
        inst.results = _WorkerResults()
        inst.db_path = os.path.join(data_root, "_results", "dataset_ops.sqlite3")
        inst._read_only_db = True
        inst._guard = threading.Lock()
        inst._ref_cache = {}
        inst._attachment_ref_cache = {}
        inst._worker_safe_root = safe_jobs
        return inst

    def alive_threads(self) -> list[threading.Thread]:
        guard = getattr(self, "_guard", None)
        cache_map = getattr(self, "_unreferenced_caches", None)
        retired = getattr(self, "_retired_caches", None)
        caches = []
        if guard is not None:
            with guard:
                if cache_map is not None:
                    caches.extend(cache_map.values())
                if retired is not None:
                    caches.extend(retired)
        else:
            if cache_map is not None:
                caches.extend(cache_map.values())
            if retired is not None:
                caches.extend(retired)
        out = []
        for c in caches:
            out.extend(c.alive_threads())
        return out

    def close(self, *, timeout: float | None = 2.0) -> bool:
        """Stop all active and evicted caches and wait up to `timeout` seconds (None = wait indefinitely).

        Retains tracking of any still-alive cache threads in `_retired_caches` on timeout and returns
        False so callers can detect incomplete shutdown and re-wait later.
        """
        guard = getattr(self, "_guard", None)
        cache_map = getattr(self, "_unreferenced_caches", None)
        retired = getattr(self, "_retired_caches", None)
        caches = []
        if guard is not None:
            with guard:
                self._closed = True
                if cache_map is not None:
                    caches.extend(cache_map.values())
                    cache_map.clear()
                if retired is not None:
                    caches.extend(retired)
                    self._retired_caches = list(caches)
        else:
            self._closed = True
            if cache_map is not None:
                caches.extend(cache_map.values())
                cache_map.clear()
            if retired is not None:
                caches.extend(retired)
                self._retired_caches = list(caches)
        for c in caches:
            c.stop()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        all_done = True
        still_alive = []
        for c in caches:
            rem = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not c.close(timeout=rem):
                all_done = False
                still_alive.append(c)
        if retired is not None:
            if guard is not None:
                with guard:
                    self._retired_caches = still_alive
            else:
                self._retired_caches = still_alive
        sr = getattr(self, "_worker_safe_root", None)
        if sr is not None:
            sr.close()
            self._worker_safe_root = None
        return all_done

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
        if not write and getattr(self, "_read_only_db", False):
            db = _connect_sqlite_ro(self.db_path)
            try:
                yield db
            finally:
                db.close()
            return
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
        keys = row.keys()
        cold_tid = row["cold_target_id"] if "cold_target_id" in keys else None
        cold_tname = row["cold_target_name"] if "cold_target_name" in keys else None
        cold_files = int(row["cold_deleted_files"] or 0) if "cold_deleted_files" in keys else 0
        cold_bytes = int(row["cold_deleted_bytes"] or 0) if "cold_deleted_bytes" in keys else 0
        deleted_files = int(row["deleted_files"] or 0)
        deleted_bytes = int(row["deleted_bytes"] or 0)
        raw_scope = row["scope"] if "scope" in keys else None
        if raw_scope in VALID_DISCARD_SCOPES:
            rec_scope = raw_scope
        elif cold_tid and deleted_bytes == cold_bytes and deleted_files == cold_files:
            rec_scope = "cold"
        else:
            rec_scope = "center"
        status = (row["status"] if "status" in keys and row["status"] else "completed")
        planned_files = int(row["planned_files"] or 0) if "planned_files" in keys else 0
        planned_bytes = int(row["planned_bytes"] or 0) if "planned_bytes" in keys else 0
        if status == "completed" and planned_files == 0 and deleted_files > 0:
            planned_files = deleted_files
        if status == "completed" and planned_bytes == 0 and deleted_bytes > 0:
            planned_bytes = deleted_bytes
        rec_mode = (row["mode"] if "mode" in keys and row["mode"] else "full")
        prot_files = int(row["protected_files"] or 0) if "protected_files" in keys else 0
        return {
            "discard_id": row["discard_id"],
            "job_id": row["job_id"],
            "scope": rec_scope,
            "mode": rec_mode,
            "protected_files": prot_files,
            "status": status,
            "at": row["at"],
            "actor": row["actor"],
            "deleted_files": deleted_files,
            "deleted_bytes": deleted_bytes,
            "planned_files": planned_files,
            "planned_bytes": planned_bytes,
            "note": row["note"],
            "error": row["error"] if "error" in keys else None,
            "cold_root_identity": row["cold_root_identity"] if "cold_root_identity" in keys else None,
            "cold_target_id": cold_tid,
            "cold_target_name": cold_tname,
            "cold_deleted_files": cold_files,
            "cold_deleted_bytes": cold_bytes,
        }

    def _load_latest_discard_from_db(self, jid):
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM job_output_discards WHERE job_id=? ORDER BY at DESC LIMIT 1",
                (jid,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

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
                    cold_tid = doc.get("cold_target_id")
                    cold_files = int(doc.get("cold_deleted_files") or 0)
                    cold_bytes = int(doc.get("cold_deleted_bytes") or 0)
                    del_files = int(doc.get("deleted_files") or 0)
                    del_bytes = int(doc.get("deleted_bytes") or 0)
                    rec_scope = doc.get("scope")
                    if rec_scope not in VALID_DISCARD_SCOPES:
                        rec_scope = "cold" if (cold_tid and del_bytes == cold_bytes and del_files == cold_files) else "center"
                    rec = {
                        "discard_id": doc.get("discard_id"),
                        "job_id": jid,
                        "scope": rec_scope,
                        "mode": doc.get("mode") or "full",
                        "protected_files": int(doc.get("protected_files") or 0),
                        "status": doc.get("status") or "completed",
                        "at": doc.get("at"),
                        "actor": doc.get("actor"),
                        "deleted_files": del_files,
                        "deleted_bytes": del_bytes,
                        "planned_files": int(doc.get("planned_files") or del_files),
                        "planned_bytes": int(doc.get("planned_bytes") or del_bytes),
                        "note": doc.get("note"),
                        "error": doc.get("error"),
                        "cold_target_id": cold_tid,
                        "cold_target_name": doc.get("cold_target_name"),
                        "cold_deleted_files": cold_files,
                        "cold_deleted_bytes": cold_bytes,
                    }
                    with self._guard:
                        self._discarded_by_id[jid] = rec
                    return dict(rec)
            except (OSError, ValueError, TypeError):
                pass
        return None

    @staticmethod
    def _offload_row_to_record(row):
        return {
            "offload_id": row["offload_id"],
            "job_id": row["job_id"],
            "at": row["at"],
            "actor": row["actor"],
            "target_id": row["target_id"],
            "target_name": row["target_name"],
            "rel_path": row["rel_path"],
            "mode": row["mode"],
            "offloaded_files": row["offloaded_files"],
            "offloaded_bytes": row["offloaded_bytes"],
            "protected_files": row["protected_files"],
            "worker_job_id": row["worker_job_id"],
            "note": row["note"],
        }

    @staticmethod
    def _archive_discard_row_to_record(row):
        return {
            "discard_id": row["discard_id"],
            "tree_name": row["tree_name"],
            "at": row["at"],
            "actor": row["actor"],
            "deleted_files": row["deleted_files"],
            "apparent_bytes": row["apparent_bytes"],
            "reclaimable_bytes": row["reclaimable_bytes"],
            "note": row["note"],
        }

    def _cold_targets(self):
        storage = getattr(self.jobs, "dataset_storage", None)
        if storage is None:
            return []
        out = []
        for t in getattr(storage, "_targets", ()):
            if t.get("role") == "cold" and t.get("kind") == "directory":
                avail, reason = dataset_storage._target_availability(t)
                space = storage.probe_space(t, fresh=False)
                out.append({
                    "id": t["id"],
                    "name": t["name"],
                    "role": t["role"],
                    "kind": t["kind"],
                    "min_free_bytes": int(t.get("min_free_bytes", dataset_storage.DEFAULT_MIN_FREE_BYTES)),
                    "space": space,
                    "available": avail,
                    "unavailable_reason": reason,
                    "_path": t["path"],
                    "_target": t,
                })
        return out

    def _resolve_cold_target(self, target_id=None):
        colds = self._cold_targets()
        if not colds:
            raise DiscardError(409, "cold_target_unconfigured", "中心未配置目录型冷存储目标，无法迁移作业输出")
        if target_id is None or target_id == "":
            if len(colds) == 1:
                chosen = colds[0]
            else:
                raise DiscardError(400, "target_id_required", "中心配置了多个冷存储目标，请显式指定 target_id")
        else:
            if not isinstance(target_id, str) or not dataset_storage.TARGET_ID.fullmatch(target_id):
                raise ValueError("invalid target_id")
            chosen = next((c for c in colds if c["id"] == target_id), None)
            if chosen is None:
                raise DiscardError(404, "cold_target_not_found", f"未找到目录型冷存储目标：{target_id}")
        if not chosen["available"]:
            raise DiscardError(
                409, "cold_target_unavailable",
                chosen["unavailable_reason"] or f"冷存储目标 {chosen['name']} 当前不可用",
            )
        return chosen

    def _db_stat_key(self):
        try:
            st = os.stat(self.db_path)
            base = (st.st_mtime_ns, st.st_size)
        except OSError:
            base = None
        wal_path = self.db_path + "-wal"
        try:
            wst = os.stat(wal_path)
            wal = (wst.st_mtime_ns, wst.st_size)
        except OSError:
            wal = None
        return (base, wal)

    @classmethod
    def _build_active_offloads(cls, rows):
        active = {}
        known = set()
        for r in rows:
            jid = r["job_id"]
            known.add(jid)
            mode = r["mode"]
            if mode in ("restored", "discarded"):
                cur = active.get(jid)
                if cur is not None and cur["target_id"] == r["target_id"]:
                    active.pop(jid, None)
            elif mode in ("discard_pending", "discard_failed", "discard_unverified"):
                cur = active.get(jid)
                if cur is not None and cur["target_id"] == r["target_id"]:
                    updated = dict(cur)
                    updated["discard_status"] = (
                        "unverified_deleted" if mode == "discard_unverified"
                        else ("partial_failed" if mode == "discard_failed" else "in_progress")
                    )
                    updated["discard_id"] = r["worker_job_id"]
                    active[jid] = updated
            else:
                active[jid] = cls._offload_row_to_record(r)
        return active, frozenset(known)

    def _active_offloads_state(self):
        stat_key = self._db_stat_key()
        with self._guard:
            if self._offload_cache is not None and self._offload_cache[0] == stat_key:
                return self._offload_cache[1]
        try:
            with self._db() as db:
                rows = db.execute("SELECT * FROM job_output_offloads ORDER BY at ASC").fetchall()
            state = self._build_active_offloads(rows)
            with self._guard:
                self._offload_cache = (self._db_stat_key(), state)
            return state
        except sqlite3.Error:
            with self._guard:
                return self._offload_cache[1] if self._offload_cache is not None else ({}, frozenset())

    def _active_offloads_map(self):
        return self._active_offloads_state()[0]

    def latest_offload(self, jid):
        """Return active cold-storage offload record for `jid` (O(1) cached by DB stat; None if restored/discarded)."""
        if not isinstance(jid, str) or not JOB_ID_RE.fullmatch(jid):
            return None
        active_map, known_jids = self._active_offloads_state()
        cached = active_map.get(jid)
        rec = dict(cached) if cached is not None else None
        if rec is None and jid not in known_jids:
            marker = Path(self.jobs.dir) / jid / "output_offloaded.json"
            if marker.is_file() and not marker.is_symlink():
                try:
                    doc = json.loads(marker.read_text(encoding="utf-8"))
                    if isinstance(doc, dict) and doc.get("job_id") == jid and doc.get("mode") not in ("restored", "discarded"):
                        rec = {
                            "offload_id": doc.get("offload_id"),
                            "job_id": jid,
                            "at": doc.get("at"),
                            "actor": doc.get("actor"),
                            "target_id": doc.get("target_id"),
                            "target_name": doc.get("target_name") or doc.get("target_id"),
                            "rel_path": doc.get("rel_path") or f"job-outputs/{jid}/out",
                            "mode": doc.get("mode") or "full",
                            "offloaded_files": int(doc.get("offloaded_files") or 0),
                            "offloaded_bytes": int(doc.get("offloaded_bytes") or 0),
                            "protected_files": int(doc.get("protected_files") or 0),
                            "worker_job_id": doc.get("worker_job_id"),
                            "note": doc.get("note"),
                        }
                except (OSError, ValueError, TypeError):
                    return None
        if rec is None:
            return None
        expected_rel = f"job-outputs/{jid}/out"
        valid_rel = rec.get("rel_path") == expected_rel
        discard_in_flight = rec.get("discard_status") in ("in_progress", "partial_failed", "unverified_deleted")
        can_restore = False
        cold = next((c for c in self._cold_targets() if c["id"] == rec["target_id"]), None)
        if not discard_in_flight and valid_rel and cold is not None and cold["available"]:
            dst = Path(cold["_path"]) / expected_rel
            if dst.is_dir() and not dst.is_symlink():
                can_restore = True
        rec["can_restore"] = can_restore
        rec["can_discard"] = bool(valid_rel and cold is not None and cold["available"])
        return rec

    def _recent_discards(self, limit=20):
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM job_output_discards ORDER BY at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def _read_manifest_source_details(self, rid, src_name, src_jid, src_path):
        """Return `((job_ids, raw_file_refs, preview_file_refs, archive_tops,
                     compact_prov_refs, manifest_frame_jobs, manifest_clean, whole_protected_jobs,
                     manifest_protected_files, unclassified_ref_jobs),
                    error_reason_or_None)`. Never silently returns empty on error."""
        empty = (
            frozenset(), frozenset(), frozenset(), frozenset(), frozenset(),
            frozenset(), False, frozenset(), frozenset(), frozenset(),
        )
        try:
            with self.jobs.center.artifacts.open_output(src_jid, src_path) as stream:
                st = os.fstat(stream.fileno())
                if st.st_size > MANIFEST_READ_LIMIT:
                    return empty, f"来源 {src_name} 超过读取上限（{st.st_size} > {MANIFEST_READ_LIMIT} 字节）"
                cache_key = (rid, src_name, src_jid, src_path, st.st_mtime_ns, st.st_size)
                with self._guard:
                    cached = self._ref_cache.get(cache_key)
                if cached is not None:
                    return cached, None
                raw = stream.read(MANIFEST_READ_LIMIT + 1)
                if len(raw) > MANIFEST_READ_LIMIT:
                    return empty, f"来源 {src_name} 实际读取超过上限（>{MANIFEST_READ_LIMIT} 字节）"
        except FileNotFoundError:
            return empty, f"来源 {src_name} 文件缺失（{src_jid}:{src_path}）"
        except (OSError, ValueError) as exc:
            return empty, f"来源 {src_name} 无法读取：{exc}"
        try:
            details = _extract_manifest_details(raw, src_name, source_job_id=src_jid, source_path=src_path)
        except (UnicodeDecodeError, ValueError) as exc:
            return empty, f"来源 {src_name} 解析失败：{exc}"
        with self._guard:
            if len(self._ref_cache) >= 2048:
                self._ref_cache.clear()
            self._ref_cache[cache_key] = details
        return details, None

    def _read_manifest_source_refs(self, rid, src_name, src_jid, src_path):
        """Return `(frozenset_of_job_ids, error_reason_or_None)`. Never silently return empty on error."""
        details, err = self._read_manifest_source_details(rid, src_name, src_jid, src_path)
        return details[0], err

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

    def _collect_result_refs(self, add_ref, add_unknown, *, detail_out=None):
        if self.results is None:
            return
        rpath = getattr(self.results, "path", None) or getattr(self.results, "db_path", None)
        if rpath and not os.path.isfile(rpath):
            add_unknown(
                kind="result", ref_id="results", source="results-db",
                reason=f"结果数据库缺失或不可访问：{rpath}",
            )
            return
        try:
            with self.results._db() as db:
                rows = db.execute("SELECT result_id, job_id, manifest FROM results").fetchall()
                sup_rows = db.execute("SELECT DISTINCT superseded_id FROM supersessions").fetchall()
        except (sqlite3.Error, OSError) as exc:
            add_unknown(kind="result", ref_id="results", source="results-db", reason=f"结果数据库无法读取：{exc}")
            return

        if detail_out is not None:
            detail_out["superseded_ids"].update(r["superseded_id"] for r in sup_rows)

        for row in rows:
            rid = row["result_id"]
            if row["job_id"]:
                add_ref(row["job_id"], kind="result", ref_id=rid, reason="结果产出作业")
            manifest_raw = row["manifest"] or ""
            if isinstance(manifest_raw, str):
                for match_jid in JOB_REF_RE.findall(manifest_raw):
                    add_ref(match_jid, kind="result", ref_id=rid, reason="结果记录引用")
                if detail_out is not None:
                    for m in ARCHIVE_PATH_REF_RE.finditer(manifest_raw):
                        top = m.group(1).lstrip("/").split("/", 1)[0]
                        if top:
                            detail_out["archive_top_refs"].add(top)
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
            if detail_out is not None:
                for dk, dv in doc.items():
                    if dk != "sources":
                        _collect_unclassified_job_refs(dv, detail_out["unclassified_ref_jobs"])
            is_dataset = bool(doc.get("dataset"))
            has_valid_dm = False
            bad_dm = False
            for src in doc.get("sources") or []:
                if not isinstance(src, dict) or src.get("kind") != "job_output":
                    if detail_out is not None:
                        _collect_unclassified_job_refs(src, detail_out["unclassified_ref_jobs"])
                    continue
                if detail_out is not None:
                    for sk, sv in src.items():
                        if sk not in ("job_id", "path"):
                            _collect_unclassified_job_refs(sv, detail_out["unclassified_ref_jobs"])
                src_jid = src.get("job_id")
                src_name = str(src.get("name") or "job_output")
                src_path = str(src.get("path") or "")
                if src_jid:
                    add_ref(src_jid, kind="result", ref_id=rid, reason=f"结果来源 {src_name}")
                    if detail_out is not None and JOB_ID_RE.fullmatch(str(src_jid)):
                        norm = _normalize_rel_path(src_path) if src_path else None
                        if norm:
                            detail_out["protected_out_files"].setdefault(src_jid, set()).add(norm)
                        else:
                            detail_out["whole_source_protected_jobs"].add(src_jid)
                is_dm_source = src_name == "dataset-manifest" or src_path.endswith("dataset-manifest.json")
                is_pv_source = src_name == "previews" or src_path.endswith("previews.json")
                if src_jid and src_path and (is_dm_source or is_pv_source):
                    details, err = self._read_manifest_source_details(rid, src_name, src_jid, src_path)
                    if err is not None:
                        if is_dm_source:
                            bad_dm = True
                        add_unknown(
                            kind="result", ref_id=rid, source=src_name,
                            job_id=src_jid, path=src_path, reason=err,
                        )
                    else:
                        (
                            found_refs,
                            raw_file_refs,
                            preview_file_refs,
                            archive_tops,
                            compact_prov_refs,
                            frame_jobs,
                            manifest_clean,
                            whole_prot,
                            manifest_prot_files,
                            unclassified_jids,
                        ) = details
                        for ref_jid in found_refs:
                            add_ref(ref_jid, kind="result", ref_id=rid, reason=f"清单 {src_name} 引用")
                        if detail_out is not None:
                            detail_out["archive_top_refs"].update(archive_tops)
                            detail_out["whole_source_protected_jobs"].update(whole_prot)
                            detail_out["unclassified_ref_jobs"].update(unclassified_jids)
                            for ref_jid, rel in raw_file_refs:
                                detail_out["dataset_raw_files"].setdefault(ref_jid, {}).setdefault(rid, set()).add(rel)
                            for ref_jid, rel in compact_prov_refs:
                                detail_out["compact_prov_files"].setdefault(ref_jid, {}).setdefault(rid, set()).add(rel)
                            for ref_jid, rel in preview_file_refs:
                                detail_out["protected_out_files"].setdefault(ref_jid, set()).add(rel)
                            for ref_jid, rel in manifest_prot_files:
                                detail_out["protected_out_files"].setdefault(ref_jid, set()).add(rel)
                            if is_dm_source and not is_pv_source:
                                detail_out["manifest_frame_jobs"].setdefault(rid, set()).update(frame_jobs)
                                if manifest_clean:
                                    has_valid_dm = True
                                else:
                                    bad_dm = True
            if detail_out is not None and is_dataset and has_valid_dm and not bad_dm:
                detail_out["manifest_dataset_rids"].add(rid)

    def _collect_gray_layer_refs(self, add_ref, add_unknown):
        if not os.path.isfile(self.db_path):
            add_unknown(
                kind="gray_layer", ref_id="gray_layer_versions", source="dataset_ops.sqlite3",
                reason=f"灰层版本数据库缺失或不可访问：{self.db_path}",
            )
            return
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
        if not os.path.isfile(self.db_path):
            add_unknown(
                kind="requirement", ref_id="requirements", source="dataset_ops.sqlite3",
                reason=f"要求对照数据库缺失或不可访问：{self.db_path}",
            )
            return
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
                db = _connect_sqlite_ro(rdb_path)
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

    def _analyze_references(self):
        """Return `(refs_by_job, unknown_references, detail)` across ALL platform reference sources."""
        refs = {}
        unknown = []
        detail = {
            "superseded_ids": set(),
            "dataset_raw_files": {},        # jid -> {rid -> set[rel_path]} (direct job: paths)
            "compact_prov_files": {},       # jid -> {rid -> set[rel_path]} (archive: entries' raw.path provenance)
            "manifest_dataset_rids": set(), # dataset result_ids with clean parsed dataset-manifest
            "manifest_frame_jobs": {},      # rid -> set[jid] appearing as frame/job sources in dataset-manifest
            "protected_out_files": {},      # jid -> set[rel_path]
            "whole_source_protected_jobs": set(),  # jids referenced with whole-dir or invalid source path
            "unclassified_ref_jobs": set(),        # jids referenced by unclassified text/fields in manifests
            "archive_top_refs": set(),      # top-level archive dir names referenced by any manifest
        }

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

        self._collect_result_refs(add_ref, add_unknown, detail_out=detail)
        self._collect_gray_layer_refs(add_ref, add_unknown)
        self._collect_requirement_refs(add_ref, add_unknown)
        self._collect_research_refs(add_ref, add_unknown)
        return refs, unknown, detail

    def _referenced_jobs(self):
        """Return `(refs_by_job, unknown_references)` across ALL platform reference sources:
        registered results (including superseded versions), gray-layer versions, research
        revisions/notes/attachments/operations, and meeting requirements.
        Any unreadable/corrupted/over-limit source is recorded in `unknown_references` so discard fails closed."""
        refs, unknown, _ = self._analyze_references()
        return refs, unknown

    def _read_lease_snapshot(self, *, refresh=False):
        """Return `(authoritative, holder_jobs, holder_lease_ids)` from live host leases.

        `authoritative` is True only when `phonefarm lease status` returned a valid non-unknown
        snapshot with no error; callers must fail closed on active receipts when `authoritative` is False."""
        holders = set()
        lease_ids = set()
        try:
            snap = self.jobs.leases.snapshot(refresh=refresh)
        except Exception:
            return False, holders, lease_ids
        if not isinstance(snap, dict):
            return False, holders, lease_ids
        entries = snap.get("entries")
        authoritative = (
            snap.get("status") in ("clear", "held", "blocked")
            and not snap.get("error")
            and isinstance(entries, list)
        )
        for entry in (entries if isinstance(entries, list) else ()):
            if not isinstance(entry, dict):
                continue
            lid = entry.get("lease_id")
            if isinstance(lid, str) and lid:
                lease_ids.add(lid)
            for key in ("job_id", "owner", "holder", "label"):
                val = entry.get(key)
                if not isinstance(val, str):
                    continue
                if JOB_ID_RE.fullmatch(val):
                    holders.add(val)
                else:
                    m = JOB_OWNER_RE.match(val)
                    if m:
                        holders.add(m.group(1))
        return authoritative, holders, lease_ids

    def _lease_holder_jobs(self, *, refresh=False):
        _, holders, _ = self._read_lease_snapshot(refresh=refresh)
        return holders

    def _is_remote_job(self, jid, *, status=None):
        """Return True if `jid` executed on (or cannot be confirmed local to) another node.

        Fail-closed when center routing marks `jid` remote, when `status` or `meta.json` names a
        different `execution_node_id`, or when an existing `meta.json` cannot be read cleanly."""
        local_node_id = getattr(self.jobs, "node_id", None)
        center = getattr(self.jobs, "center", None)
        if center is not None:
            try:
                if center.remote(jid):
                    return True
            except Exception:
                return True
        if isinstance(status, dict):
            exec_nid = status.get("execution_node_id")
            if exec_nid and local_node_id and exec_nid != local_node_id:
                return True
        meta_path = os.path.join(self.jobs.dir, jid, "meta.json")
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
        except FileNotFoundError:
            meta = None
        except (OSError, ValueError):
            return True
        if isinstance(meta, dict):
            exec_nid = meta.get("execution_node_id")
            if exec_nid and local_node_id and exec_nid != local_node_id:
                return True
        elif meta is not None:
            return True
        return False

    def _blocking_lease_reason(self, jid, *, refresh=False, lease_state=None, status=None):
        """Return a human-readable block reason if `jid` still holds or retains a lease, else None.

        Static `out/lease-receipts/*.json` files with `state == "active"` are left behind if the
        host crashes or reboots mid-job; once a center-local job is confirmed finished and the live
        center host lease table is authoritatively readable without `jid` or that `lease_id`, a
        stale `"active"` receipt does not block discard. Remote-node jobs, explicit `"retained"`
        receipts, and unreadable/unknown host lease snapshots remain fail-closed."""
        if lease_state is None:
            lease_state = self._read_lease_snapshot(refresh=refresh)
        authoritative, holders, holder_lease_ids = lease_state
        if jid in holders:
            return "作业当前持有宿主设备租约，不能丢弃输出"
        receipts = node_lease.job_lease_receipts(self.jobs._read_root, jid)
        for entry in receipts.get("entries") or []:
            st = entry.get("state")
            lid = entry.get("lease_id")
            if st == "retained":
                return f"作业仍持有或保留设备租约（{lid or st}），不能丢弃输出"
            if st == "active":
                if self._is_remote_job(jid, status=status):
                    return f"远端执行节点作业存在未关闭设备租约回执（{lid or st}），中心不以本机租约表放行，不能丢弃输出"
                if not authoritative:
                    return f"无法确认宿主设备租约状态，作业存在未关闭租约回执（{lid or st}），不能丢弃输出"
                if lid and lid in holder_lease_ids:
                    return f"作业仍持有宿主设备租约（{lid}），不能丢弃输出"
        return None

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

        lease_block = self._blocking_lease_reason(jid, refresh=True, status=status)
        if lease_block is not None:
            raise DiscardError(409, "job_holds_lease", lease_block)

    def _cold_copies_to_discard(self, jid):
        """Return list of `(target_id, rel_path, active_offload_or_None)` for every cold target
        that still has a non-discarded cold copy recorded for `jid` (including active offloads,
        previously restored jobs with lingering cold copies, and partially-failed cold discards)."""
        entries_by_tid = {}
        with self._db() as db:
            rows = db.execute(
                "SELECT target_id, rel_path, mode FROM job_output_offloads WHERE job_id=? ORDER BY at ASC",
                (jid,),
            ).fetchall()
        for r in rows:
            tid = r["target_id"]
            if r["mode"] == "discarded":
                entries_by_tid.pop(tid, None)
            else:
                entries_by_tid[tid] = r["rel_path"]
        active = self.latest_offload(jid)
        if active is not None:
            entries_by_tid[active["target_id"]] = active["rel_path"]
        return [
            (tid, rel, active if (active and active["target_id"] == tid) else None)
            for tid, rel in entries_by_tid.items()
        ]

    def _equiv_target_ids_for_id(self, tid, jid=None):
        colds = self._cold_targets()
        chosen = next((c for c in colds if c["id"] == tid), None)
        if chosen is None:
            return [tid]
        return _equivalent_cold_target_ids(chosen, colds, jid=jid)

    def _find_incomplete_cold_discard(self, jid, tid):
        """Return `(discard_record, offload_record_or_None)` for an in-progress, partially-failed, or
        unverified-deleted cold discard of `(jid, tid)` that has NOT been superseded by a newer offload
        on `tid` or any target ID aliasing the same physical storage directory."""
        equiv_tids = self._equiv_target_ids_for_id(tid, jid=jid)
        placeholders = ",".join("?" for _ in equiv_tids)
        with self._db() as db:
            disc_row = db.execute(
                """SELECT * FROM job_output_discards
                   WHERE job_id=? AND cold_target_id=? AND status IN ('in_progress', 'partial_failed', 'unverified_deleted')
                   ORDER BY at DESC LIMIT 1""",
                (jid, tid),
            ).fetchone()
            if disc_row is None:
                return None
            off_row = db.execute(
                """SELECT rowid AS _rowid, * FROM job_output_offloads
                   WHERE job_id=? AND target_id=? AND worker_job_id=?
                     AND mode IN ('discard_pending', 'discard_failed', 'discard_unverified')
                   ORDER BY rowid DESC LIMIT 1""",
                (jid, tid, disc_row["discard_id"]),
            ).fetchone()
            if off_row is None:
                off_row = db.execute(
                    """SELECT rowid AS _rowid, * FROM job_output_offloads
                       WHERE job_id=? AND target_id=?
                         AND mode IN ('discard_pending', 'discard_failed', 'discard_unverified')
                       ORDER BY rowid DESC LIMIT 1""",
                    (jid, tid),
                ).fetchone()
            if off_row is not None:
                newer = db.execute(
                    f"""SELECT target_id FROM job_output_offloads
                        WHERE job_id=? AND target_id IN ({placeholders})
                          AND mode IN ('full', 'leftover') AND rowid > ?
                        LIMIT 1""",
                    (jid, *equiv_tids, off_row["_rowid"]),
                ).fetchone()
            else:
                newer = db.execute(
                    f"""SELECT target_id FROM job_output_offloads
                        WHERE job_id=? AND target_id IN ({placeholders})
                          AND mode IN ('full', 'leftover') AND at > ?
                        LIMIT 1""",
                    (jid, *equiv_tids, disc_row["at"]),
                ).fetchone()
            if newer is not None:
                raise DiscardError(
                    409, "cold_discard_superseded",
                    f"作业 {jid} 在冷存储 {tid} 的未完成删除记录（{disc_row['discard_id']}）之后"
                    f"同物理目录（{newer['target_id']}）又发生了新的迁入，拒绝跨版本继续删除",
                )
        return (
            self._row_to_record(disc_row),
            self._offload_row_to_record(off_row) if off_row is not None else None,
        )

    def _require_no_pending_cold_discard(self, jid, target):
        """Fail closed if `(jid, target)` has an invalid/symlinked `job-outputs` structure, OR if
        `target` (or ANY configured cold target aliasing the same physical storage directory) has an
        unfinished cold discard or another non-discarded copy under a different target ID."""
        _validate_cold_offload_layout(target, jid)
        equiv_tids = _equivalent_cold_target_ids(target, self._cold_targets(), jid=jid)
        placeholders = ",".join("?" for _ in equiv_tids)
        with self._db() as db:
            row = db.execute(
                f"""SELECT discard_id, status, cold_target_id FROM job_output_discards
                    WHERE job_id=? AND cold_target_id IN ({placeholders})
                      AND status IN ('in_progress', 'partial_failed', 'unverified_deleted')
                    ORDER BY at DESC LIMIT 1""",
                (jid, *equiv_tids),
            ).fetchone()
        if row is not None:
            raise DiscardError(
                409, "cold_discard_pending",
                f"作业 {jid} 在冷存储「{target['name']}」（同物理目录目标 {row['cold_target_id']}）"
                f"存在未完成的冷副本删除记录（{row['discard_id']}，状态 {row['status']}），"
                "请先完成该目标的冷副本清理，或改迁至独立的冷存储目标",
                extra={"discard_id": row["discard_id"], "cold_target_id": row["cold_target_id"]},
            )
        other_aliases = [
            tid for tid, _, _ in self._cold_copies_to_discard(jid)
            if tid != target["id"] and tid in equiv_tids
        ]
        if other_aliases:
            raise DiscardError(
                409, "cold_target_alias_conflict",
                f"作业 {jid} 在指向同一物理目录的另一冷存储目标（{', '.join(other_aliases)}）下已有未丢弃副本，"
                f"拒绝将其作为独立目标重复迁入「{target['name']}」",
                extra={"alias_target_ids": other_aliases},
            )

    def _find_incomplete_center_discard(self, jid):
        with self._db() as db:
            row = db.execute(
                """SELECT * FROM job_output_discards
                   WHERE job_id=? AND cold_target_id IS NULL AND status IN ('in_progress', 'partial_failed')
                   ORDER BY at DESC LIMIT 1""",
                (jid,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def _had_discarded_cold_copy(self, jid, target_id=None):
        with self._db() as db:
            if target_id is not None:
                row = db.execute(
                    "SELECT 1 FROM job_output_offloads WHERE job_id=? AND target_id=? AND mode='discarded' LIMIT 1",
                    (jid, target_id),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT 1 FROM job_output_offloads WHERE job_id=? AND mode='discarded' LIMIT 1",
                    (jid,),
                ).fetchone()
        return row is not None

    def _cold_copy_origin_modes(self, jid):
        """Return `{target_id: 'full' | 'leftover'}` recording the original offload mode for each
        currently non-discarded cold copy of `jid`."""
        modes_by_tid = {}
        with self._db() as db:
            rows = db.execute(
                "SELECT target_id, mode FROM job_output_offloads WHERE job_id=? ORDER BY at ASC",
                (jid,),
            ).fetchall()
        for r in rows:
            tid = r["target_id"]
            m = r["mode"]
            if m == "discarded":
                modes_by_tid.pop(tid, None)
            elif m in ("full", "leftover"):
                modes_by_tid[tid] = m
            elif tid not in modes_by_tid:
                modes_by_tid[tid] = "full"
        active = self.latest_offload(jid)
        if active is not None and active["target_id"] not in modes_by_tid:
            am = active.get("mode")
            modes_by_tid[active["target_id"]] = am if am in ("full", "leftover") else "full"
        return modes_by_tid

    def _validate_cold_copies_for_discard(
        self,
        jid,
        target_id=None,
        *,
        allow_already_discarded=False,
        leftover_only=False,
        protected_set=(),
        raw_rel_paths=(),
    ):
        """Resolve and strictly validate the confirmed cold-storage copy for `jid` BEFORE any deletion.
        - If `target_id` is given, only that cold target is matched (fails closed if absent/already discarded).
        - If `target_id` is omitted and `jid` has copies on multiple cold targets, fails closed with
          `409 multiple_cold_copies` so no unconfirmed copy can be deleted.
        - If `leftover_only` is True, only cold copies originating from a `leftover` offload are allowed,
          AND every file currently present inside the cold copy is checked against current `protected_set`
          and `raw_rel_paths` (fail-closed `409 job_referenced` if a later-registered source lives on cold!).
        - Fails closed if the target is unconfigured/unmounted, if `job-outputs/` or `job-outputs/<jid>`
          is missing (including an empty unmounted mountpoint), or if any path is a symlink or escapes root."""
        if target_id is not None:
            if not isinstance(target_id, str) or not dataset_storage.TARGET_ID.fullmatch(target_id):
                raise ValueError("invalid target_id")
        all_copies = self._cold_copies_to_discard(jid)
        origin_modes = self._cold_copy_origin_modes(jid) if leftover_only else {}
        copies = list(all_copies)
        if target_id is not None:
            copies = [c for c in copies if c[0] == target_id]
            if not copies:
                if allow_already_discarded and self._had_discarded_cold_copy(jid, target_id=target_id):
                    return []
                if self._had_discarded_cold_copy(jid, target_id=target_id):
                    raise DiscardError(409, "already_discarded", f"作业 {jid} 在冷存储 {target_id} 的副本已经丢弃")
                raise DiscardError(409, "not_offloaded", f"作业 {jid} 在冷存储 {target_id} 上没有可丢弃的副本")
        elif len(copies) > 1:
            names = {c["id"]: c["name"] for c in self._cold_targets()}
            labels = "、".join(f"{names.get(tid, tid)}({tid})" for tid, _, _ in copies)
            raise DiscardError(
                409, "multiple_cold_copies",
                f"作业 {jid} 在多个冷存储目标上存在副本（{labels}），请显式指定 target_id 逐个确认删除",
                extra={"cold_targets": [tid for tid, _, _ in copies]},
            )

        expected_rel = f"job-outputs/{jid}/out"
        colds_all = self._cold_targets()
        plan = []
        for tid, rel_path, active in copies:
            incomplete = self._find_incomplete_cold_discard(jid, tid)
            if leftover_only:
                omode = origin_modes.get(tid)
                if omode != "leftover" and not (incomplete is not None and incomplete[0].get("mode") == "leftover"):
                    raise DiscardError(
                        409, "job_referenced",
                        f"作业 {jid} 在冷存储 {tid} 上的副本不是非引用采集残留（mode={omode or 'unknown'}），受引用保护拒绝丢弃",
                    )
            if rel_path != expected_rel:
                raise DiscardError(
                    409, "invalid_cold_dir",
                    f"作业 {jid} 的冷存储路径记录异常（{rel_path!r}），拒绝删除",
                )
            target = self._resolve_cold_target(tid)
            equiv_tids = _equivalent_cold_target_ids(target, colds_all, jid=jid)
            other_aliases = [otid for otid, _, _ in all_copies if otid != tid and otid in equiv_tids]
            if other_aliases:
                raise DiscardError(
                    409, "cold_target_alias_conflict",
                    f"冷存储目标 {tid} 与 {', '.join(other_aliases)} 指向同一物理目录且均持有该作业未丢弃记录，"
                    "拒绝按别名目标直接删除共用目录",
                    extra={"alias_target_ids": other_aliases},
                )
            cold_jobs_root = Path(target["_path"]) / "job-outputs"
            cold_job_dir = cold_jobs_root / jid
            root_fd, root_identity = _open_cold_jobs_root_fd(target["_path"], target["name"])
            try:
                if incomplete is not None:
                    prev_disc = incomplete[0]
                    prev_status = prev_disc.get("status")
                    prev_root_id = prev_disc.get("cold_root_identity")
                    if not prev_root_id or prev_root_id != root_identity:
                        raise DiscardError(
                            409,
                            "cold_volume_mismatch",
                            f"冷存储 {target['name']} 当前挂载的 job-outputs 目录身份与未完成删除记录（{prev_disc['discard_id']}，"
                            f"状态 {prev_status}）不一致（疑似已换卷或卸载），拒绝续删或结清审计并保留原记录",
                            extra={"discard_id": prev_disc["discard_id"], "status": prev_status},
                        )
                if incomplete is not None and incomplete[0].get("status") == "unverified_deleted":
                    # `shutil.rmtree` already finished cleanly on this EXACT mounted `job-outputs/`
                    # volume (`prev_root_id == root_identity`). Retrying `unverified_deleted` is
                    # STRICTLY a verification/finalization pass and MUST NEVER recursively delete
                    # any directory that appears at `job-outputs/<jid>`.
                    if _lstat_at_or_none(jid, root_fd) is not None:
                        raise DiscardError(
                            409,
                            "cold_copy_reappeared",
                            f"冷存储 {target['name']} 未核验删除记录（{incomplete[0]['discard_id']}）对应的副本目录"
                            f" job-outputs/{jid} 再次出现，拒绝再次递归删除并保留原记录",
                            extra={"discard_id": incomplete[0]["discard_id"], "status": "unverified_deleted"},
                        )
                else:
                    st_dir = _validate_cold_job_subdir_at(
                        root_fd, jid, target["name"], require_content=(incomplete is None)
                    )
                    if st_dir is None:
                        raise DiscardError(
                            409, "cold_copy_missing",
                            f"冷存储 {target['name']} 上未找到副本目录 job-outputs/{jid}（冷存储可能未挂载或副本已缺失），拒绝标记为已丢弃，已保留原迁移与取回记录",
                        )
                    if leftover_only:
                        conflict_rel, conflict_err = _cold_copy_conflicts_with_refs_at(
                            root_fd, jid, protected_set, raw_rel_paths
                        )
                        if conflict_err is not None:
                            raise DiscardError(
                                503, "discard_storage_error",
                                f"核验冷存储「{target['name']}」残留副本引用保护时发生 IO 错误，拒绝丢弃：{conflict_err}",
                            )
                        if conflict_rel is not None:
                            raise DiscardError(
                                409, "job_referenced",
                                f"作业 {jid} 在冷存储「{target['name']}」的副本包含当前受引用文件（{conflict_rel}），拒绝丢弃",
                            )
            finally:
                os.close(root_fd)
            plan.append((target, rel_path, cold_jobs_root, cold_job_dir, active, incomplete, root_identity))
        return plan

    @staticmethod
    def _resolve_discard_scope(scope):
        if scope is None:
            # Always default to center-only when scope is omitted so legacy callers never
            # implicitly destroy cold-storage copies; deleting cold copies requires explicit confirmation.
            return "center"
        if not isinstance(scope, str) or scope not in VALID_DISCARD_SCOPES:
            raise ValueError("scope must be 'center', 'cold', or 'all'")
        return scope

    def _recheck_cold_discard_refs_at(self, jid, out_dir, root_fd, target, *, incomplete=None):
        """Re-fetch live platform references AFTER cold inventory and BEFORE entering deletion,
        verifying that neither a newly registered reference nor any file inside `root_fd/<jid>/out`
        conflicts with current protected/raw paths. Returns effective cold discard mode (`'full'` or `'leftover'`)."""
        fresh_refs_map, fresh_unknown, fresh_detail = self._analyze_references()
        self._raise_if_unknown_refs(fresh_unknown, f"丢弃作业 {jid} 的冷存储副本")
        fresh_refs = fresh_refs_map.get(jid)
        if not fresh_refs:
            return "full"
        fresh_leftover = self._check_purged_leftover_refs(jid, str(out_dir), fresh_refs_map, fresh_detail)
        if fresh_leftover is None:
            sample = self._format_ref_error(fresh_refs)
            raise DiscardError(
                409, "job_referenced",
                f"删除前复核发现作业 {jid} 已被平台记录引用，拒绝丢弃冷存储副本：{sample}",
                extra={"references": fresh_refs[:20]},
            )
        origin_modes = self._cold_copy_origin_modes(jid)
        omode = origin_modes.get(target["id"])
        if omode != "leftover" and not (incomplete is not None and incomplete[0].get("mode") == "leftover"):
            raise DiscardError(
                409, "job_referenced",
                f"删除前复核发现作业 {jid} 已被平台记录引用，且冷存储「{target['name']}」副本不是非引用采集残留（mode={omode or 'unknown'}），拒绝丢弃",
                extra={"references": fresh_refs[:20]},
            )
        conflict_rel, conflict_err = _cold_copy_conflicts_with_refs_at(
            root_fd, jid, fresh_leftover["protected_set"], fresh_leftover["raw_rel_paths"]
        )
        if conflict_err is not None:
            raise DiscardError(
                503, "discard_storage_error",
                f"删除前复核冷存储「{target['name']}」残留副本引用保护失败：{conflict_err}",
            )
        if conflict_rel is not None:
            raise DiscardError(
                409, "job_referenced",
                f"删除前复核发现作业 {jid} 在冷存储「{target['name']}」的副本包含当前受引用文件（{conflict_rel}），拒绝丢弃",
                extra={"references": fresh_refs[:20], "path": conflict_rel},
            )
        return "leftover"

    def _recheck_center_discard_refs(self, jid, out_dir):
        """Re-fetch live platform references AFTER center inventory and BEFORE entering deletion.
        Returns `(leftover_mode, protected_set)` or raises `DiscardError(409)` fail-closed."""
        fresh_refs_map, fresh_unknown, fresh_detail = self._analyze_references()
        self._raise_if_unknown_refs(fresh_unknown, f"丢弃作业 {jid}")
        fresh_refs = fresh_refs_map.get(jid)
        if not fresh_refs:
            return False, set()
        fresh_leftover = self._check_purged_leftover_refs(jid, str(out_dir), fresh_refs_map, fresh_detail)
        if fresh_leftover is None:
            sample = self._format_ref_error(fresh_refs)
            raise DiscardError(
                409, "job_referenced",
                f"删除前复核发现作业 {jid} 已被平台记录引用，不能丢弃输出：{sample}",
                extra={"references": fresh_refs[:20]},
            )
        return True, set(fresh_leftover["protected_set"])

    def discard(self, jid, confirm_job_id, *, note=None, actor="admin", scope=None, target_id=None):
        jid = _validate_job_id(jid)
        cleaned_note = _validate_note(note)
        eff_scope = self._resolve_discard_scope(scope)
        if target_id is not None:
            if eff_scope == "center":
                raise ValueError("target_id is only supported when scope is 'cold' or 'all'")
            if not isinstance(target_id, str) or not dataset_storage.TARGET_ID.fullmatch(target_id):
                raise ValueError("invalid target_id")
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

        with self._op_lock:
            if jid in self._in_flight_discards:
                raise DiscardError(409, "discard_in_progress", f"作业 {jid} 正在丢弃输出，请勿重复提交")
            _, busy_jids = self._active_offload_jobs()
            if jid in busy_jids:
                raise DiscardError(409, "offload_in_progress", f"作业 {jid} 正在执行冷存储迁移或取回，不能丢弃")
            self._in_flight_discards.add(jid)

        cold_deleted_files = 0
        cold_deleted_bytes = 0
        cold_planned_files = 0
        cold_planned_bytes = 0
        try:
            # 1. Refuse if running, queued, blocked, syncing, or holding any lease.
            self._check_active_or_leased(jid)

            # 2. Refuse if ANY reference source is unknown (fail-closed!), or if referenced by
            #    research/requirement/gray-layer/non-dataset/active-raw records. Only purged-capture
            #    leftovers (with all manifested raw files already purged and protected sources intact)
            #    may proceed in `leftover` mode.
            refs_map, unknown_refs, detail = self._analyze_references()
            self._raise_if_unknown_refs(unknown_refs, f"丢弃作业 {jid}")
            refs = refs_map.get(jid)
            out_dir = job_dir / "out"
            leftover_mode = False
            protected_set = set()
            raw_rel_paths = set()
            protected_files_count = 0
            if refs:
                leftover_refs = self._check_purged_leftover_refs(jid, str(out_dir), refs_map, detail)
                if leftover_refs is None:
                    sample = self._format_ref_error(refs)
                    raise DiscardError(
                        409, "job_referenced",
                        f"该作业仍被平台记录引用，不能丢弃输出：{sample}",
                        extra={"references": refs[:20]},
                    )
                leftover_mode = True
                protected_set = set(leftover_refs["protected_set"])
                raw_rel_paths = set(leftover_refs["raw_rel_paths"])
            discard_mode = "leftover" if leftover_mode else "full"

            # 3. Pre-validate confirmed deletion scope and targets BEFORE touching disk.
            active_offload = self.latest_offload(jid)
            want_cold = eff_scope in ("cold", "all")
            want_center = eff_scope in ("center", "all")

            already = self.latest_discard(jid)
            incomplete_center = self._find_incomplete_center_discard(jid)
            out_st = _lstat_or_none(out_dir)
            out_exists = out_st is not None
            center_entries = []
            leftover_center_bytes = 0
            leftover_center_files = 0
            leftover_center_non_reg = 0
            if out_exists:
                if stat.S_ISLNK(out_st.st_mode) or not stat.S_ISDIR(out_st.st_mode):
                    if want_center:
                        raise DiscardError(409, "invalid_out_dir", "作业输出路径不是普通目录，拒绝删除")
                elif out_dir.resolve().parent != job_dir.resolve():
                    if want_center:
                        raise DiscardError(409, "invalid_out_dir", "作业输出目录越界，拒绝删除")
                elif leftover_mode:
                    (
                        leftover_center_bytes,
                        leftover_center_files,
                        leftover_center_non_reg,
                        protected_files_count,
                        _,
                        l_exact,
                        l_err,
                    ) = _measure_leftover_strict(out_dir, protected_set)
                    if not l_exact and want_center:
                        raise DiscardError(
                            503, "discard_storage_error",
                            f"删除前盘点中心采集残留目录失败，拒绝删除：{l_err}",
                        )
                else:
                    center_entries = list(os.scandir(out_dir))

            has_center_deletable = (
                (leftover_center_files > 0 or leftover_center_non_reg > 0)
                if leftover_mode else bool(center_entries)
            )

            if eff_scope == "center" and active_offload is not None and not has_center_deletable and incomplete_center is None:
                raise DiscardError(
                    409, "output_offloaded",
                    f"作业 {jid} 的输出已迁至冷存储「{active_offload['target_name']}」，中心目录无可丢弃内容；"
                    "如需删除冷存储副本请显式确认 scope='cold' 与 target_id",
                )

            cold_plan = (
                self._validate_cold_copies_for_discard(
                    jid,
                    target_id=target_id,
                    allow_already_discarded=(eff_scope == "all" and (has_center_deletable or incomplete_center is not None)),
                    leftover_only=leftover_mode,
                    protected_set=protected_set,
                    raw_rel_paths=raw_rel_paths,
                )
                if want_cold else []
            )
            if eff_scope == "cold" and not cold_plan:
                if self._had_discarded_cold_copy(jid, target_id=target_id):
                    raise DiscardError(409, "already_discarded", "该作业的冷存储副本已经丢弃")
                raise DiscardError(409, "not_offloaded", f"作业 {jid} 当前没有冷存储副本可丢弃")
            if (
                eff_scope == "center"
                and not has_center_deletable
                and incomplete_center is None
                and already is not None
                and already.get("status") == "completed"
            ):
                raise DiscardError(409, "already_discarded", "该作业的中心输出已经丢弃")
            if (
                eff_scope == "all"
                and not has_center_deletable
                and incomplete_center is None
                and not cold_plan
                and already is not None
                and already.get("status") == "completed"
            ):
                raise DiscardError(409, "already_discarded", "该作业的输出已经丢弃")
            if (
                leftover_mode
                and not has_center_deletable
                and incomplete_center is None
                and not cold_plan
            ):
                raise DiscardError(409, "nothing_to_discard", f"作业 {jid} 中心目录已没有可丢弃的非引用采集残留")

            actor_name = actor or "admin"
            primary_cold_id = None
            primary_cold_name = None
            cold_discard_ids = []

            # 4. Delete validated cold-storage copies FIRST.
            #    BEFORE deleting the first byte, persist an `in_progress` / `discard_pending` intent
            #    with the full planned byte/file count in BOTH SQLite audit tables. If deletion fails
            #    partway (e.g. EIO), update BOTH tables to `partial_failed` / `discard_failed` with
            #    the bytes already removed so nothing disappears unaudited and retrying resumes the
            #    exact same audit record and planned totals.
            for target, rel_path, cold_jobs_root, cold_job_dir, active, incomplete, root_identity in cold_plan:
                start_now = time.time()
                # Bind EVERY filesystem operation (identity check, inventory, pre-check, recursive
                # delete, post-check, and error measurement) to a SINGLE open `job-outputs` dir fd
                # so replacing/remounting the target path mid-request can NEVER redirect `rmtree`
                # or `lstat` onto another volume's backup directory!
                root_fd, cur_root_id = _open_cold_jobs_root_fd(target["_path"], target["name"])
                try:
                    if incomplete is not None and incomplete[0].get("status") == "unverified_deleted":
                        # Verification-only path for a previously completed `shutil.rmtree` whose post-delete
                        # probe hit transient IO error. NEVER downgrade to `in_progress`/`partial_failed`,
                        # NEVER rebind `cold_root_identity`, and NEVER call `shutil.rmtree` on this path!
                        prev_disc, prev_off = incomplete
                        cold_did = prev_disc["discard_id"]
                        locked_root_id = prev_disc.get("cold_root_identity")
                        c_planned_files = int(prev_disc.get("planned_files") or 0)
                        c_planned_bytes = int(prev_disc.get("planned_bytes") or 0)
                        eff_note = cleaned_note if cleaned_note is not None else prev_disc.get("note")
                        offload_did = prev_off["offload_id"] if prev_off is not None else None
                        if not locked_root_id or cur_root_id != locked_root_id:
                            raise DiscardError(
                                409,
                                "cold_volume_mismatch",
                                f"冷存储 {target['name']} 当前挂载的 job-outputs 目录身份与未核验删除记录（{cold_did}）不一致，拒绝结清审计并保留原记录",
                                extra={"discard_id": cold_did, "status": "unverified_deleted"},
                            )
                        try:
                            cur_st_dir = _lstat_at_or_none(jid, root_fd)
                            if cur_st_dir is not None:
                                raise DiscardError(
                                    409,
                                    "cold_copy_reappeared",
                                    f"冷存储 {target['name']} 未核验删除记录（{cold_did}）对应的副本目录 job-outputs/{jid} 再次出现，拒绝再次递归删除并保留原记录",
                                    extra={"discard_id": cold_did, "status": "unverified_deleted"},
                                )
                        except OSError as exc:
                            fail_now = time.time()
                            err_msg = str(exc)
                            off_fail_note = (f"{eff_note} | " if eff_note else "") + f"unverified_deleted: {err_msg}"
                            with self._db(True) as db:
                                db.execute(
                                    """UPDATE job_output_discards
                                       SET at=?, actor=?, deleted_files=?, deleted_bytes=?,
                                           cold_deleted_files=?, cold_deleted_bytes=?,
                                           status='unverified_deleted', error=?
                                       WHERE discard_id=?""",
                                    (
                                        fail_now, actor_name, c_planned_files, c_planned_bytes,
                                        c_planned_files, c_planned_bytes, err_msg, cold_did,
                                    ),
                                )
                                if offload_did is not None:
                                    db.execute(
                                        """UPDATE job_output_offloads
                                           SET at=?, actor=?, mode='discard_unverified', note=?
                                           WHERE offload_id=?""",
                                        (fail_now, actor_name, off_fail_note[:1000], offload_did),
                                    )
                            latest_rec = self._load_latest_discard_from_db(jid)
                            with self._guard:
                                self._offload_cache = None
                                if latest_rec is not None:
                                    self._discarded_by_id[jid] = latest_rec
                            raise DiscardError(
                                503,
                                "discard_storage_error",
                                f"核验冷存储「{target['name']}」已删除副本时发生 IO 错误（保留原审计 {cold_did}，"
                                f"状态 unverified_deleted，原卷身份不变，恢复后可原样重试结清）：{err_msg}",
                                extra={
                                    "discard_id": cold_did,
                                    "status": "unverified_deleted",
                                    "scope": "cold",
                                    "cold_target_id": target["id"],
                                    "cold_target_name": target["name"],
                                    "planned_files": c_planned_files,
                                    "planned_bytes": c_planned_bytes,
                                    "deleted_files": c_planned_files,
                                    "deleted_bytes": c_planned_bytes,
                                    "cold_deleted_files": c_planned_files,
                                    "cold_deleted_bytes": c_planned_bytes,
                                },
                            ) from exc
                    else:
                        if incomplete is not None:
                            prev_disc, prev_off = incomplete
                            cold_did = prev_disc["discard_id"]
                            locked_root_id = prev_disc.get("cold_root_identity")
                            c_planned_files = int(prev_disc.get("planned_files") or 0)
                            c_planned_bytes = int(prev_disc.get("planned_bytes") or 0)
                            prev_gone_files = int(prev_disc.get("cold_deleted_files") or 0)
                            prev_gone_bytes = int(prev_disc.get("cold_deleted_bytes") or 0)
                            eff_note = cleaned_note if cleaned_note is not None else prev_disc.get("note")
                            if not locked_root_id or cur_root_id != locked_root_id:
                                raise DiscardError(
                                    409,
                                    "cold_volume_mismatch",
                                    f"冷存储 {target['name']} 当前挂载的 job-outputs 目录身份与未完成删除记录（{cold_did}）不一致，拒绝续删并保留原记录",
                                    extra={"discard_id": cold_did, "status": prev_disc.get("status")},
                                )
                            if _validate_cold_job_subdir_at(root_fd, jid, target["name"], require_content=False) is None:
                                raise DiscardError(
                                    409,
                                    "cold_copy_missing",
                                    f"冷存储 {target['name']} 上未找到副本目录 job-outputs/{jid}，拒绝标记为已丢弃并保留原记录",
                                )
                        else:
                            if cur_root_id != root_identity:
                                raise DiscardError(
                                    409,
                                    "cold_volume_mismatch",
                                    f"冷存储 {target['name']} 在删除前目录身份发生变化（疑似换卷或卸载），拒绝删除并保留原迁移记录",
                                )
                            locked_root_id = cur_root_id
                            if _validate_cold_job_subdir_at(root_fd, jid, target["name"], require_content=True) is None:
                                raise DiscardError(
                                    409,
                                    "cold_copy_missing",
                                    f"冷存储 {target['name']} 上未找到副本目录 job-outputs/{jid}，拒绝标记为已丢弃并保留原迁移与取回记录",
                                )
                            # Run cold inventory OUTSIDE `_ref_commit_lock`; re-fetch live references and
                            # re-check cold conflicts AFTER inventory, INSIDE `_ref_commit_lock`, right
                            # before persisting `in_progress` and calling `_rmtree_at`.
                            c_planned_bytes, c_planned_files, inv_exact, inv_err = _measure_dir_strict_at(root_fd, jid)
                            if not inv_exact:
                                raise DiscardError(
                                    503, "discard_storage_error",
                                    f"删除前盘点冷存储「{target['name']}」副本目录失败，拒绝删除并保留原迁移记录：{inv_err}",
                                )
                            prev_gone_files, prev_gone_bytes = 0, 0
                            eff_note = cleaned_note
                            cold_did = "jd-" + secrets.token_hex(6)
                            offload_did = "jd-" + secrets.token_hex(6)

                        rmtree_ok = False
                        delete_exc = None
                        with self._ref_commit_lock_ctx():
                            cold_discard_mode = self._recheck_cold_discard_refs_at(
                                jid, out_dir, root_fd, target, incomplete=incomplete
                            )
                            if cold_discard_mode == "leftover":
                                discard_mode = "leftover"
                            if incomplete is not None:
                                with self._db(True) as db:
                                    db.execute(
                                        """UPDATE job_output_discards
                                           SET at=?, actor=?, note=?, status='in_progress', error=NULL
                                           WHERE discard_id=?""",
                                        (start_now, actor_name, eff_note, cold_did),
                                    )
                                    if prev_off is not None:
                                        offload_did = prev_off["offload_id"]
                                        db.execute(
                                            """UPDATE job_output_offloads
                                               SET at=?, actor=?, mode='discard_pending', note=?
                                               WHERE offload_id=?""",
                                            (start_now, actor_name, eff_note, offload_did),
                                        )
                                    else:
                                        offload_did = "jd-" + secrets.token_hex(6)
                                        db.execute(
                                            """INSERT INTO job_output_offloads
                                               (offload_id, job_id, at, actor, target_id, target_name, rel_path, mode,
                                                offloaded_files, offloaded_bytes, protected_files, worker_job_id, note)
                                               VALUES (?, ?, ?, ?, ?, ?, ?, 'discard_pending', ?, ?, 0, ?, ?)""",
                                            (
                                                offload_did, jid, start_now, actor_name,
                                                target["id"], target["name"], rel_path,
                                                c_planned_files, c_planned_bytes, cold_did, eff_note,
                                            ),
                                        )
                            else:
                                with self._db(True) as db:
                                    db.execute(
                                        """INSERT INTO job_output_discards
                                           (discard_id, job_id, at, actor, deleted_files, deleted_bytes, note,
                                            cold_target_id, cold_target_name, cold_deleted_files, cold_deleted_bytes,
                                            scope, status, planned_files, planned_bytes, error, cold_root_identity,
                                            mode, protected_files)
                                           VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, 0, 0, 'cold', 'in_progress', ?, ?, NULL, ?, ?, ?)""",
                                        (
                                            cold_did, jid, start_now, actor_name, eff_note,
                                            target["id"], target["name"], c_planned_files, c_planned_bytes,
                                            locked_root_id, cold_discard_mode, protected_files_count,
                                        ),
                                    )
                                    db.execute(
                                        """INSERT INTO job_output_offloads
                                           (offload_id, job_id, at, actor, target_id, target_name, rel_path, mode,
                                            offloaded_files, offloaded_bytes, protected_files, worker_job_id, note)
                                           VALUES (?, ?, ?, ?, ?, ?, ?, 'discard_pending', ?, ?, 0, ?, ?)""",
                                        (
                                            offload_did, jid, start_now, actor_name,
                                            target["id"], target["name"], rel_path,
                                            c_planned_files, c_planned_bytes, cold_did, eff_note,
                                        ),
                                    )
                            with self._guard:
                                self._offload_cache = None

                            try:
                                pre_st = _lstat_at_or_none(jid, root_fd)
                                if pre_st is None:
                                    raise FileNotFoundError(str(cold_job_dir))
                                _rmtree_at(jid, dir_fd=root_fd)
                                rmtree_ok = True
                                if _lstat_at_or_none(jid, root_fd) is not None:
                                    rmtree_ok = False
                                    raise OSError(f"删除后冷存储 {target['name']} 副本目录 {jid} 仍然存在")
                            except OSError as exc:
                                delete_exc = exc

                        if delete_exc is not None:
                            fail_now = time.time()
                            if rmtree_ok:
                                # `_rmtree_at(jid, dir_fd=root_fd)` already finished cleanly on the
                                # verified volume; ONLY the post-delete `lstat` encountered a transient
                                # IO error. Persist `unverified_deleted` bound to `locked_root_id`.
                                fail_status = "unverified_deleted"
                                fail_off_mode = "discard_unverified"
                                gone_bytes = c_planned_bytes
                                gone_files = c_planned_files
                            else:
                                fail_status = "partial_failed"
                                fail_off_mode = "discard_failed"
                                if isinstance(delete_exc, FileNotFoundError) and str(delete_exc) == str(cold_job_dir):
                                    gone_bytes = prev_gone_bytes
                                    gone_files = prev_gone_files
                                else:
                                    try:
                                        still_st = _lstat_at_or_none(jid, root_fd)
                                    except OSError:
                                        still_st = "unknown"
                                    if still_st is None:
                                        gone_bytes = c_planned_bytes
                                        gone_files = c_planned_files
                                    elif still_st == "unknown":
                                        gone_bytes = prev_gone_bytes
                                        gone_files = prev_gone_files
                                    else:
                                        rem_bytes, rem_files, exact, _ = _measure_dir_strict_at(root_fd, jid)
                                        if exact:
                                            gone_bytes = max(prev_gone_bytes, min(c_planned_bytes, c_planned_bytes - rem_bytes))
                                            gone_files = max(prev_gone_files, min(c_planned_files, c_planned_files - rem_files))
                                        else:
                                            gone_bytes = prev_gone_bytes
                                            gone_files = prev_gone_files
                            err_msg = str(delete_exc)
                            off_fail_note = (f"{eff_note} | " if eff_note else "") + f"{fail_status}: {err_msg}"
                            with self._db(True) as db:
                                db.execute(
                                    """UPDATE job_output_discards
                                       SET at=?, actor=?, deleted_files=?, deleted_bytes=?,
                                           cold_deleted_files=?, cold_deleted_bytes=?,
                                           status=?, error=?
                                       WHERE discard_id=?""",
                                    (
                                        fail_now, actor_name, gone_files, gone_bytes,
                                        gone_files, gone_bytes, fail_status, err_msg, cold_did,
                                    ),
                                )
                                db.execute(
                                    """UPDATE job_output_offloads
                                       SET at=?, actor=?, mode=?, note=?
                                       WHERE offload_id=?""",
                                    (fail_now, actor_name, fail_off_mode, off_fail_note[:1000], offload_did),
                                )
                            cold_deleted_files += gone_files
                            cold_deleted_bytes += gone_bytes
                            latest_rec = self._load_latest_discard_from_db(jid)
                            with self._guard:
                                self._offload_cache = None
                                if latest_rec is not None:
                                    self._discarded_by_id[jid] = latest_rec
                            raise DiscardError(
                                503,
                                "discard_storage_error",
                                f"删除冷存储「{target['name']}」副本时发生 IO 错误（已持久化审计 {cold_did}，"
                                f"状态 {fail_status}，已删 {gone_bytes} / 计划 {c_planned_bytes} 字节，可原样重试继续完成）：{err_msg}",
                                extra={
                                    "discard_id": cold_did,
                                    "status": fail_status,
                                    "scope": "cold",
                                    "cold_target_id": target["id"],
                                    "cold_target_name": target["name"],
                                    "planned_files": c_planned_files,
                                    "planned_bytes": c_planned_bytes,
                                    "deleted_files": gone_files,
                                    "deleted_bytes": gone_bytes,
                                    "cold_deleted_files": gone_files,
                                    "cold_deleted_bytes": gone_bytes,
                                },
                            ) from delete_exc
                finally:
                    os.close(root_fd)

                cold_now = time.time()
                with self._db(True) as db:
                    db.execute(
                        """UPDATE job_output_discards
                           SET at=?, actor=?, deleted_files=?, deleted_bytes=?, note=?,
                               cold_deleted_files=?, cold_deleted_bytes=?,
                               status='completed', error=NULL
                           WHERE discard_id=?""",
                        (
                            cold_now, actor_name, c_planned_files, c_planned_bytes, eff_note,
                            c_planned_files, c_planned_bytes, cold_did,
                        ),
                    )
                    if offload_did is not None:
                        db.execute(
                            """UPDATE job_output_offloads
                               SET at=?, actor=?, mode='discarded', offloaded_files=?, offloaded_bytes=?, note=?
                               WHERE offload_id=?""",
                            (cold_now, actor_name, c_planned_files, c_planned_bytes, eff_note, offload_did),
                        )
                    else:
                        db.execute(
                            """INSERT INTO job_output_offloads
                               (offload_id, job_id, at, actor, target_id, target_name, rel_path, mode,
                                offloaded_files, offloaded_bytes, protected_files, worker_job_id, note)
                               VALUES (?, ?, ?, ?, ?, ?, ?, 'discarded', ?, ?, 0, ?, ?)""",
                            (
                                "jd-" + secrets.token_hex(6), jid, cold_now, actor_name,
                                target["id"], target["name"], rel_path,
                                c_planned_files, c_planned_bytes, cold_did, eff_note,
                            ),
                        )
                if active is not None:
                    try:
                        os.unlink(job_dir / "output_offloaded.json")
                    except FileNotFoundError:
                        pass
                cold_deleted_files += c_planned_files
                cold_deleted_bytes += c_planned_bytes
                cold_planned_files += c_planned_files
                cold_planned_bytes += c_planned_bytes
                cold_discard_ids.append((cold_did, cold_now))
                if active is not None or primary_cold_id is None:
                    primary_cold_id = target["id"]
                    primary_cold_name = target["name"]
                latest_rec = self._load_latest_discard_from_db(jid)
                with self._guard:
                    self._offload_cache = None
                    if latest_rec is not None:
                        self._discarded_by_id[jid] = latest_rec

            # 5. Wipe center `_jobs/<jid>/out/` (or ONLY non-protected leftover files in `leftover` mode)
            #    when scope includes center (`center` or `all`), keeping `out/` as a dir and preserving
            #    meta.json, logs, and (in leftover mode) all protected result-source files.
            center_deleted_files = 0
            center_deleted_bytes = 0
            center_planned_files = 0
            center_planned_bytes = 0
            if want_center:
                if has_center_deletable or incomplete_center is not None or not cold_discard_ids:
                    c_start = time.time()
                    if incomplete_center is not None:
                        center_did = incomplete_center["discard_id"]
                        center_planned_files = int(incomplete_center.get("planned_files") or 0)
                        center_planned_bytes = int(incomplete_center.get("planned_bytes") or 0)
                        c_prev_files = int(incomplete_center.get("deleted_files") or 0)
                        c_prev_bytes = int(incomplete_center.get("deleted_bytes") or 0)
                        c_note = cleaned_note if cleaned_note is not None else incomplete_center.get("note")
                    else:
                        if out_exists:
                            if leftover_mode:
                                center_planned_bytes = leftover_center_bytes
                                center_planned_files = leftover_center_files
                            else:
                                center_planned_bytes, center_planned_files, c_exact, c_inv_err = _measure_dir_strict(out_dir)
                                if not c_exact:
                                    raise DiscardError(
                                        503, "discard_storage_error",
                                        f"删除前盘点中心输出目录失败，拒绝删除：{c_inv_err}",
                                    )
                        else:
                            center_planned_bytes, center_planned_files = 0, 0
                        c_prev_files, c_prev_bytes = 0, 0
                        c_note = cleaned_note
                        center_did = "jd-" + secrets.token_hex(6)

                    skip_center = False
                    center_delete_exc = None
                    with self._ref_commit_lock_ctx():
                        fresh_leftover_mode, fresh_protected_set = self._recheck_center_discard_refs(jid, out_dir)
                        if fresh_leftover_mode and (not leftover_mode or fresh_protected_set != protected_set):
                            leftover_mode = True
                            discard_mode = "leftover"
                            protected_set = fresh_protected_set
                            if out_exists:
                                (
                                    l_bytes, l_files, l_non_reg, l_prot_files, _, l_exact, l_err,
                                ) = _measure_leftover_strict(out_dir, protected_set)
                                if not l_exact:
                                    raise DiscardError(
                                        503, "discard_storage_error",
                                        f"删除前复核盘点中心采集残留目录失败，拒绝删除：{l_err}",
                                    )
                                protected_files_count = l_prot_files
                                if incomplete_center is None:
                                    center_planned_bytes = l_bytes
                                    center_planned_files = l_files
                                if l_files == 0 and l_non_reg == 0 and incomplete_center is None:
                                    if not cold_discard_ids:
                                        raise DiscardError(
                                            409, "nothing_to_discard",
                                            f"作业 {jid} 中心目录已没有可丢弃的非引用采集残留",
                                        )
                                    skip_center = True

                        if not skip_center:
                            if incomplete_center is not None:
                                with self._db(True) as db:
                                    db.execute(
                                        """UPDATE job_output_discards
                                           SET at=?, actor=?, note=?, status='in_progress', error=NULL
                                           WHERE discard_id=?""",
                                        (c_start, actor_name, c_note, center_did),
                                    )
                            else:
                                with self._db(True) as db:
                                    db.execute(
                                        """INSERT INTO job_output_discards
                                           (discard_id, job_id, at, actor, deleted_files, deleted_bytes, note,
                                            cold_target_id, cold_target_name, cold_deleted_files, cold_deleted_bytes,
                                            scope, status, planned_files, planned_bytes, error, mode, protected_files)
                                           VALUES (?, ?, ?, ?, 0, 0, ?, NULL, NULL, 0, 0, 'center', 'in_progress', ?, ?, NULL, ?, ?)""",
                                        (
                                            center_did, jid, c_start, actor_name, c_note,
                                            center_planned_files, center_planned_bytes, discard_mode, protected_files_count,
                                        ),
                                    )

                            try:
                                if out_exists:
                                    if leftover_mode:
                                        _delete_leftover_tree(out_dir, protected_set)
                                    else:
                                        for entry in list(os.scandir(out_dir)):
                                            p = Path(entry.path)
                                            est = os.lstat(p)
                                            if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
                                                shutil.rmtree(p)
                                            else:
                                                os.unlink(p)
                                else:
                                    out_dir.mkdir(mode=0o700, exist_ok=True)
                            except OSError as exc:
                                center_delete_exc = exc

                    if skip_center:
                        last_did, last_at = cold_discard_ids[-1]
                    elif center_delete_exc is not None:
                        c_fail = time.time()
                        if out_exists:
                            if leftover_mode:
                                rem_b, rem_f, _, _, _, exact, _ = _measure_leftover_strict(out_dir, protected_set)
                            else:
                                rem_b, rem_f, exact, _ = _measure_dir_strict(out_dir)
                            if exact:
                                c_gone_b = max(c_prev_bytes, min(center_planned_bytes, center_planned_bytes - rem_b))
                                c_gone_f = max(c_prev_files, min(center_planned_files, center_planned_files - rem_f))
                            else:
                                c_gone_b, c_gone_f = c_prev_bytes, c_prev_files
                        else:
                            c_gone_b, c_gone_f = center_planned_bytes, center_planned_files
                        err_msg = str(center_delete_exc)
                        with self._db(True) as db:
                            db.execute(
                                """UPDATE job_output_discards
                                   SET at=?, actor=?, deleted_files=?, deleted_bytes=?,
                                       status='partial_failed', error=?
                                   WHERE discard_id=?""",
                                (c_fail, actor_name, c_gone_f, c_gone_b, err_msg, center_did),
                            )
                        latest_rec = self._load_latest_discard_from_db(jid)
                        with self._guard:
                            if latest_rec is not None:
                                self._discarded_by_id[jid] = latest_rec
                        raise DiscardError(
                            503,
                            "discard_storage_error",
                            f"删除中心输出目录时发生 IO 错误（已持久化部分删除审计 {center_did}，"
                            f"已删 {c_gone_b} / 计划 {center_planned_bytes} 字节，可重试继续完成）：{err_msg}",
                            extra={
                                "discard_id": center_did,
                                "status": "partial_failed",
                                "scope": "center",
                                "mode": discard_mode,
                                "protected_files": protected_files_count,
                                "planned_files": center_planned_files,
                                "planned_bytes": center_planned_bytes,
                                "deleted_files": c_gone_f,
                                "deleted_bytes": c_gone_b,
                            },
                        ) from center_delete_exc
                    else:
                        center_now = time.time()
                        center_deleted_files = center_planned_files
                        center_deleted_bytes = center_planned_bytes
                        with self._db(True) as db:
                            db.execute(
                                """UPDATE job_output_discards
                                   SET at=?, actor=?, deleted_files=?, deleted_bytes=?, note=?,
                                       status='completed', error=NULL
                                   WHERE discard_id=?""",
                                (center_now, actor_name, center_deleted_files, center_deleted_bytes, c_note, center_did),
                            )
                        last_did, last_at = center_did, center_now
                else:
                    last_did, last_at = cold_discard_ids[-1]
            else:
                last_did, last_at = cold_discard_ids[-1]

            deleted_files = center_deleted_files + cold_deleted_files
            deleted_bytes = center_deleted_bytes + cold_deleted_bytes
            planned_files = center_planned_files + cold_planned_files
            planned_bytes = center_planned_bytes + cold_planned_bytes
            record = {
                "schema": DISCARD_SCHEMA,
                "discard_id": last_did,
                "job_id": jid,
                "scope": eff_scope,
                "mode": discard_mode,
                "protected_files": protected_files_count,
                "status": "completed",
                "at": last_at,
                "actor": actor_name,
                "deleted_files": deleted_files,
                "deleted_bytes": deleted_bytes,
                "planned_files": planned_files,
                "planned_bytes": planned_bytes,
                "center_deleted_files": center_deleted_files,
                "center_deleted_bytes": center_deleted_bytes,
                "cold_target_id": primary_cold_id,
                "cold_target_name": primary_cold_name,
                "cold_deleted_files": cold_deleted_files,
                "cold_deleted_bytes": cold_deleted_bytes,
                "note": cleaned_note,
                "error": None,
            }

            # Write marker next to meta.json only when center `out/` has no remaining files
            # (so `scope="cold"` on a restored job OR `leftover` discard preserving protected source files
            # does not falsely claim center `out/` is completely discarded).
            remaining_center = False
            if out_exists:
                try:
                    with os.scandir(out_dir) as it:
                        remaining_center = next(it, None) is not None
                except OSError:
                    remaining_center = True
            if not remaining_center:
                _write_json_atomic(job_dir / "output_discarded.json", record)
            if want_center or not remaining_center:
                export_cache = getattr(self.jobs, "export_cache", None)
                if export_cache is not None:
                    export_cache.clear_job_best_effort(jid)

            latest_rec = self._load_latest_discard_from_db(jid)
            with self._guard:
                if latest_rec is not None:
                    self._discarded_by_id[jid] = latest_rec
                self._offload_cache = None
                for k in [k for k in self._size_cache if k[0] == jid]:
                    self._size_cache.pop(k, None)
        finally:
            with self._op_lock:
                self._in_flight_discards.discard(jid)
            if cold_deleted_bytes > 0:
                storage = getattr(self.jobs, "dataset_storage", None)
                if storage is not None:
                    storage.invalidate_space_cache()

                    def _catch_up():
                        try:
                            storage.retry_deferred_auto_sync()
                        except Exception:  # noqa: BLE001
                            pass

                    threading.Thread(target=_catch_up, daemon=True, name="cold-discard-autosync").start()

        self.invalidate_unreferenced_cache(trigger_async=True, wait_s=0.3)
        return {
            "schema_version": 1,
            **{k: v for k, v in record.items() if k != "schema"},
        }

    def _check_purged_leftover_refs(self, jid, out_path, refs, detail):
        """Return `{"datasets": [...], "protected_set": set(...), "raw_rel_paths": set(...)}` if `jid`
        is strictly eligible as a purged-capture leftover job (ONLY referenced by clean dataset-manifest
        results where it appears as a frame/job source, zero research/requirement/gray-layer/non-dataset/
        active-raw/unclassified references, and ZERO manifested raw files remaining on center disk),
        else None (fail-closed)."""
        raw_by_rid = detail["dataset_raw_files"].get(jid) or {}
        prov_by_rid = detail["compact_prov_files"].get(jid) or {}
        if not raw_by_rid and not prov_by_rid:
            return None
        if jid in detail["whole_source_protected_jobs"]:
            return None
        if jid in detail["unclassified_ref_jobs"]:
            return None
        superseded_ids = detail["superseded_ids"]
        for rid in raw_by_rid:
            if rid not in superseded_ids:
                return None
        manifest_dataset_rids = detail["manifest_dataset_rids"]
        manifest_frame_jobs = detail["manifest_frame_jobs"]
        for r in refs.get(jid) or ():
            if r.get("kind") != "result":
                return None
            rid = r.get("id")
            if rid not in manifest_dataset_rids:
                return None
            if jid not in (manifest_frame_jobs.get(rid) or ()):
                return None
        raw_rel_paths = set()
        for dmap in (raw_by_rid, prov_by_rid):
            for rels in dmap.values():
                raw_rel_paths.update(rels)
        # Confirm ZERO manifested raw files (direct OR compact raw.path provenance) remain on center disk.
        if out_path:
            try:
                out_st = _lstat_or_none(out_path)
            except OSError:
                return None
            if out_st is not None:
                if stat.S_ISLNK(out_st.st_mode) or not stat.S_ISDIR(out_st.st_mode):
                    return None
                for rel in raw_rel_paths:
                    parts = rel.split("/")
                    cur = out_path
                    for idx, part in enumerate(parts):
                        cur = os.path.join(cur, part)
                        try:
                            st = _lstat_or_none(cur)
                        except OSError:
                            return None
                        if st is None:
                            break
                        if stat.S_ISLNK(st.st_mode):
                            return None
                        if idx == len(parts) - 1:
                            return None
                        if not stat.S_ISDIR(st.st_mode):
                            break
        return {
            "datasets": sorted(raw_by_rid.keys() | prov_by_rid.keys()),
            "protected_set": set(detail["protected_out_files"].get(jid) or ()),
            "raw_rel_paths": raw_rel_paths,
        }

    def _classify_purged_leftover(self, jid, out_path, refs, detail):
        """Return leftover metadata dict if `jid` is a purged capture job with non-referenced leftover files
        in `out/`, else None. Strictly fail-closed on research/requirement/gray-layer/non-dataset/active-raw
        references, remaining raw files, or directory walk IO errors."""
        eligible = self._check_purged_leftover_refs(jid, out_path, refs, detail)
        if eligible is None:
            return None
        protected_set = eligible["protected_set"]
        (
            leftover_bytes,
            leftover_files,
            _,
            protected_files,
            protected_bytes,
            exact,
            _,
        ) = _measure_leftover_strict(out_path, protected_set)
        if not exact or leftover_files == 0 or leftover_bytes == 0:
            return None
        return {
            "datasets": eligible["datasets"],
            "protected_paths": sorted(protected_set),
            "protected_files": protected_files,
            "protected_bytes": protected_bytes,
            "leftover_files": leftover_files,
            "leftover_bytes": leftover_bytes,
        }

    def _scan_legacy_archive_trees(self, archive_top_refs, *, force=False):
        """Scan top-level directories under `--dataset-archive` other than `frames/` that are NOT
        referenced by any registered dataset manifest. Computes apparent bytes vs true reclaimable bytes
        after accounting for hardlinks shared with `frames/`."""
        if self.jobs.dataset_archive is None:
            return []
        arch_root = Path(self.jobs.dataset_archive.path)
        if not arch_root.is_dir():
            return []
        try:
            top_entries = []
            with os.scandir(arch_root) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or name == "frames":
                        continue
                    if not ARCHIVE_TREE_RE.fullmatch(name):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISDIR(st.st_mode):
                        continue
                    if name in archive_top_refs:
                        continue
                    top_entries.append((name, entry.path, st.st_mtime_ns))
        except OSError:
            return []
        if not top_entries:
            return []

        top_entries.sort()
        cache_key = (tuple((n, m) for n, _, m in top_entries), tuple(sorted(archive_top_refs)), int(time.monotonic() // 60))
        with self._guard:
            if not force and self._legacy_archive_cache is not None and self._legacy_archive_cache[0] == cache_key:
                return [dict(x) for x in self._legacy_archive_cache[1]]

        frames_inodes = set()
        frames_dir = arch_root / "frames"
        if frames_dir.is_dir() and not frames_dir.is_symlink():
            for _, _, st in _walk_regular_files(frames_dir):
                frames_inodes.add((st.st_dev, st.st_ino))

        items = []
        for name, full_path, mtime_ns in top_entries:
            inode_size = {}
            inode_nlink = {}
            inode_local_links = {}
            file_count = 0
            for _, _, st in _walk_regular_files(full_path):
                file_count += 1
                key = (st.st_dev, st.st_ino)
                inode_size[key] = st.st_size
                inode_nlink[key] = st.st_nlink
                inode_local_links[key] = inode_local_links.get(key, 0) + 1
            apparent_bytes = sum(inode_size.values())
            reclaimable_bytes = 0
            reclaimable_files = 0
            shared_with_frames_bytes = 0
            for key, sz in inode_size.items():
                if key in frames_inodes:
                    shared_with_frames_bytes += sz
                elif inode_nlink[key] <= inode_local_links[key]:
                    reclaimable_bytes += sz
                    reclaimable_files += 1
            items.append({
                "item_id": f"archive:{name}",
                "tree_name": name,
                "category": "legacy_archive",
                "files": file_count,
                "out_files": file_count,
                "apparent_bytes": apparent_bytes,
                "reclaimable_bytes": reclaimable_bytes,
                "reclaimable_files": reclaimable_files,
                "shared_with_frames_bytes": shared_with_frames_bytes,
                "out_bytes": reclaimable_bytes,
                "mtime": mtime_ns / 1e9,
                "can_offload": False,
                "can_discard": True,
            })

        with self._guard:
            self._legacy_archive_cache = (cache_key, items)
        return [dict(x) for x in items]

    def _active_offload_jobs(self):
        """Return currently active `job_offload` jobs and the set of target job_ids they are processing."""
        queue = self.jobs.dispatch.queue
        active_list = []
        busy_jids = set()
        with queue._transaction() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw_row in rows:
            row = queue._row(raw_row)
            if row["state"] not in ACTIVE_QUEUE_STATES:
                continue
            spec = row.get("spec") or {}
            if spec.get("bin") != "job_offload":
                continue
            argv = spec.get("argv") or []
            mode = _argv_value(argv, "--mode")
            target_id = _argv_value(argv, "--target-id")
            plan_id = _argv_value(argv, "--plan")
            plan_jids = []
            if plan_id and PLAN_ID_RE.fullmatch(plan_id):
                plan_path = Path(self.jobs.data_root) / "_results" / "offload_plans" / f"{plan_id}.json"
                try:
                    doc = json.loads(plan_path.read_text(encoding="utf-8"))
                    plan_jids = [j["job_id"] for j in doc.get("jobs") or [] if isinstance(j, dict) and j.get("job_id")]
                except (OSError, ValueError):
                    pass
            busy_jids.update(plan_jids)
            active_list.append({
                "job_id": row["job_id"],
                "queue_state": row["state"],
                "mode": mode,
                "target_id": target_id,
                "label": spec.get("label"),
                "count": len(plan_jids),
                "target_job_ids": plan_jids,
                "started": row.get("submitted_at"),
            })
        return active_list, busy_jids

    def _format_ref_error(self, refs):
        def _fmt(r):
            kind = r.get("kind")
            rid = r.get("id") or r.get("result_id") or ""
            prefix = {
                "result": f"结果 {rid}",
                "gray_layer": f"灰层版本 {rid}",
                "research": f"研究 {rid}",
                "requirement": f"要求对照 {rid}",
            }.get(kind, rid)
            return f"{prefix}（{r['reason']}）"
        sample = "、".join(_fmt(r) for r in refs[:5])
        if len(refs) > 5:
            sample += f" 等共 {len(refs)} 项"
        return sample

    def _raise_if_unknown_refs(self, unknown_refs, action_label):
        if not unknown_refs:
            return
        sample = "、".join(f"{u['result_id']}（{u['reason']}）" for u in unknown_refs[:5])
        if len(unknown_refs) > 5:
            sample += f" 等共 {len(unknown_refs)} 项"
        raise DiscardError(
            409, "references_unknown",
            f"存在引用未知的平台记录，无法排除引用关系，拒绝{action_label}：{sample}",
            extra={"unknown_references": unknown_refs[:50]},
        )

    def _write_offload_plan(self, payload):
        plans_dir = Path(self.jobs.data_root) / "_results" / "offload_plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan_id = secrets.token_hex(8)
        plan_path = plans_dir / f"{plan_id}.json"
        fd, tmp_name = tempfile.mkstemp(prefix=".plan.", dir=str(plans_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp_name, plan_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return plan_id

    def _prepare_job_for_offload(self, jid, refs_map, detail, busy_jids):
        jid = _validate_job_id(jid)
        if jid in busy_jids:
            raise DiscardError(409, "offload_in_progress", f"作业 {jid} 已有迁移或恢复作业正在执行中")
        jobs_root = Path(self.jobs.dir).resolve()
        job_dir = Path(self.jobs.dir) / jid
        if not job_dir.is_dir() or job_dir.is_symlink():
            raise DiscardError(404, "job_not_found", f"未找到作业目录 {jid}")
        if job_dir.resolve().parent != jobs_root:
            raise DiscardError(400, "invalid_job_dir", "非法作业目录")
        self._check_active_or_leased(jid)
        out_dir = job_dir / "out"
        if not out_dir.exists() or os.path.islink(out_dir) or not out_dir.is_dir():
            raise DiscardError(409, "nothing_to_offload", f"作业 {jid} 没有可迁移的输出目录")
        if out_dir.resolve().parent != job_dir.resolve():
            raise DiscardError(409, "invalid_out_dir", "作业输出目录越界，拒绝迁移")

        refs = refs_map.get(jid)
        if not refs:
            out_bytes, out_files = _dir_size_and_files(str(out_dir))
            if out_files == 0:
                raise DiscardError(409, "nothing_to_offload", f"作业 {jid} 输出目录为空，无可迁移文件")
            return {
                "job_id": jid,
                "mode": "full",
                "protected_paths": [],
                "apparent_bytes": out_bytes,
                "reclaimable_bytes": out_bytes,
                "files": out_files,
            }

        leftover = self._classify_purged_leftover(jid, str(out_dir), refs_map, detail)
        if leftover is not None:
            return {
                "job_id": jid,
                "mode": "leftover",
                "protected_paths": leftover["protected_paths"],
                "apparent_bytes": leftover["leftover_bytes"],
                "reclaimable_bytes": leftover["leftover_bytes"],
                "files": leftover["leftover_files"],
            }

        sample = self._format_ref_error(refs)
        raise DiscardError(
            409, "job_referenced",
            f"作业 {jid} 仍被平台记录引用，不能迁走输出：{sample}",
            extra={"references": refs[:20]},
        )

    def start_offload(self, jid, confirm_job_id, *, target_id=None, note=None, actor="admin", request_id=None):
        jid = _validate_job_id(jid)
        cleaned_note = _validate_note(note)
        if confirm_job_id != jid:
            raise DiscardError(
                400, "confirmation_required",
                "迁移作业输出到冷存储必须显式确认 confirm_job_id 且与路径作业 ID 一致",
            )
        target = self._resolve_cold_target(target_id)
        storage = self.jobs.dataset_storage
        refs_map, unknown_refs, detail = self._analyze_references()
        self._raise_if_unknown_refs(unknown_refs, "迁到冷存储")

        with storage._space_lock:
            with self._op_lock:
                if jid in self._in_flight_discards:
                    raise DiscardError(409, "discard_in_progress", f"作业 {jid} 正在丢弃输出，不能迁移")
                self._require_no_pending_cold_discard(jid, target)
                _, busy_jids = self._active_offload_jobs()
                entry = self._prepare_job_for_offload(jid, refs_map, detail, busy_jids)
                _, _, _, _, _, _, estimated_bytes = _inventory_offload_entry(entry, target["_target"], self.jobs.dir)
                try:
                    _, _, required_bytes = storage.ensure_target_space_for_write_locked(target["_target"], estimated_bytes)
                except dataset_storage.ResultError as exc:
                    raise DiscardError(exc.status, exc.code, str(exc), extra=exc.extra) from exc

                plan_id = self._write_offload_plan({
                    "schema": OFFLOAD_SCHEMA,
                    "mode": "offload-batch",
                    "target_id": target["id"],
                    "target_name": target["name"],
                    "actor": actor or "admin",
                    "note": cleaned_note,
                    "jobs": [entry],
                })
                verb = "迁走采集残留" if entry["mode"] == "leftover" else "迁移作业输出"
                disk_key = storage.disk_resource_key(target["_target"])
                spec = {
                    "bin": "job_offload",
                    "argv": ["--mode", "offload-batch", "--target-id", target["id"], "--plan", plan_id, "--out", "@out"],
                    "label": f"{verb}：{jid} → {target['name']}",
                    "device_access": "none",
                    "resources": [f"job-offload:{jid}", f"storage-write:{disk_key}"],
                    **({"actor_id": actor} if actor else {}),
                }
                job = self.jobs.start(spec, b"", request_id=request_id)
                if job.get("state") != "finished":
                    storage.record_space_reservation(job["id"], target["id"], required_bytes)
        self.invalidate_unreferenced_cache(trigger_async=True, wait_s=0.3)
        return {
            "schema_version": 1,
            "job_id": jid,
            "mode": entry["mode"],
            "target_id": target["id"],
            "target_name": target["name"],
            "apparent_bytes": entry["apparent_bytes"],
            "reclaimable_bytes": entry["reclaimable_bytes"],
            "files": entry["files"],
            "job": job,
        }

    def start_restore(self, jid, confirm_job_id, *, actor="admin", request_id=None):
        jid = _validate_job_id(jid)
        if confirm_job_id != jid:
            raise DiscardError(
                400, "confirmation_required",
                "从冷存储取回作业输出必须显式确认 confirm_job_id 且与路径作业 ID 一致",
            )
        with self._op_lock:
            if jid in self._in_flight_discards:
                raise DiscardError(409, "discard_in_progress", f"作业 {jid} 正在丢弃输出，无法取回")
            _, busy_jids = self._active_offload_jobs()
            if jid in busy_jids:
                raise DiscardError(409, "offload_in_progress", f"作业 {jid} 已有迁移或恢复作业正在执行中")
            offload = self.latest_offload(jid)
            if offload is None:
                raise DiscardError(409, "not_offloaded", f"作业 {jid} 当前没有迁到冷存储的输出记录")
            if offload.get("discard_status") in ("in_progress", "partial_failed", "unverified_deleted"):
                raise DiscardError(
                    409, "cold_discard_in_progress",
                    f"作业 {jid} 在冷存储「{offload['target_name']}」的副本已开始丢弃或部分删除，无法取回",
                )
            target = self._resolve_cold_target(offload["target_id"])
            cold_out = Path(target["_path"]) / offload["rel_path"]
            if not cold_out.is_dir() or cold_out.is_symlink():
                raise DiscardError(
                    409, "cold_copy_missing",
                    f"冷存储 {target['name']} 上未找到路径 {offload['rel_path']}，无法取回",
                )
            plan_id = self._write_offload_plan({
                "schema": OFFLOAD_SCHEMA,
                "mode": "restore",
                "target_id": target["id"],
                "target_name": target["name"],
                "actor": actor or "admin",
                "jobs": [{
                    "job_id": jid,
                    "rel_path": offload["rel_path"],
                    "mode": offload["mode"],
                }],
            })
            spec = {
                "bin": "job_offload",
                "argv": ["--mode", "restore", "--target-id", target["id"], "--plan", plan_id, "--out", "@out"],
                "label": f"从{target['name']}取回作业输出：{jid}",
                "device_access": "none",
                "resources": [f"job-offload:{jid}"],
                **({"actor_id": actor} if actor else {}),
            }
            job = self.jobs.start(spec, b"", request_id=request_id)
        self.invalidate_unreferenced_cache(trigger_async=True, wait_s=0.3)
        return {
            "schema_version": 1,
            "job_id": jid,
            "target_id": target["id"],
            "target_name": target["name"],
            "rel_path": offload["rel_path"],
            "job": job,
        }

    def discard_archive_tree(self, tree_name, confirm_tree_name, *, note=None, actor="admin"):
        tree_name = _validate_archive_tree_name(tree_name)
        cleaned_note = _validate_note(note)
        if confirm_tree_name != tree_name:
            raise DiscardError(
                400, "confirmation_required",
                "丢弃未引用归档目录必须显式确认 confirm_tree_name 且与目录名一致",
            )
        if self.jobs.dataset_archive is None:
            raise DiscardError(409, "archive_unconfigured", "中心未配置 --dataset-archive")
        _, unknown_refs, detail = self._analyze_references()
        self._raise_if_unknown_refs(unknown_refs, "丢弃遗留归档目录")
        if tree_name in detail["archive_top_refs"]:
            raise DiscardError(
                409, "archive_tree_referenced",
                f"归档目录 {tree_name} 仍被已登记数据集清单引用，拒绝丢弃",
            )

        arch_root = Path(self.jobs.dataset_archive.path).resolve()
        target = Path(self.jobs.dataset_archive.path) / tree_name
        try:
            st = os.lstat(target)
        except FileNotFoundError as exc:
            raise DiscardError(404, "archive_tree_not_found", f"未找到归档目录：{tree_name}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise DiscardError(409, "invalid_archive_tree", "目标路径是符号链接或非目录，拒绝删除")
        if target.resolve().parent != arch_root:
            raise DiscardError(409, "invalid_archive_tree", "目标归档目录越界，拒绝删除")

        scanned = self._scan_legacy_archive_trees(detail["archive_top_refs"], force=True)
        entry = next((x for x in scanned if x["tree_name"] == tree_name), None)
        if entry is None:
            raise DiscardError(409, "archive_tree_unavailable", f"归档目录 {tree_name} 当前不可丢弃")

        with self._ref_commit_lock_ctx():
            _, fresh_unknown, fresh_detail = self._analyze_references()
            self._raise_if_unknown_refs(fresh_unknown, "丢弃遗留归档目录")
            if tree_name in fresh_detail["archive_top_refs"]:
                raise DiscardError(
                    409, "archive_tree_referenced",
                    f"归档目录 {tree_name} 仍被已登记数据集清单引用，拒绝丢弃",
                )
            shutil.rmtree(target)
        if _lstat_or_none(target) is not None:
            raise DiscardError(500, "archive_tree_delete_failed", f"删除后归档目录 {tree_name} 仍然存在")

        now = time.time()
        discard_id = "ad-" + secrets.token_hex(6)
        record = {
            "discard_id": discard_id,
            "tree_name": tree_name,
            "at": now,
            "actor": actor or "admin",
            "deleted_files": entry["files"],
            "apparent_bytes": entry["apparent_bytes"],
            "reclaimable_bytes": entry["reclaimable_bytes"],
            "note": cleaned_note,
        }
        with self._db(True) as db:
            db.execute(
                """INSERT INTO archive_tree_discards
                   (discard_id, tree_name, at, actor, deleted_files, apparent_bytes, reclaimable_bytes, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    discard_id, tree_name, now, record["actor"],
                    record["deleted_files"], record["apparent_bytes"], record["reclaimable_bytes"], cleaned_note,
                ),
            )
        with self._guard:
            self._legacy_archive_cache = None
        self.invalidate_unreferenced_cache(trigger_async=True, wait_s=0.3)
        return {"schema_version": 1, **record}

    def batch_cleanup(
        self,
        action,
        *,
        job_ids=None,
        archive_trees=None,
        cold_copies=None,
        target_id=None,
        confirm_count=None,
        note=None,
        scope=None,
        actor="admin",
        request_id=None,
    ):
        if action not in ("offload", "discard"):
            raise ValueError("action must be 'offload' or 'discard'")
        if scope is not None:
            if action != "discard":
                raise ValueError("scope is only supported when action='discard'")
            if not isinstance(scope, str) or scope not in VALID_DISCARD_SCOPES:
                raise ValueError("scope must be 'center', 'cold', or 'all'")
        if cold_copies is not None and action != "discard":
            raise ValueError("cold_copies is only supported when action='discard'")
        cleaned_note = _validate_note(note)
        jids = []
        for j in (job_ids or []):
            clean = _validate_job_id(j)
            if clean not in jids:
                jids.append(clean)
        trees = []
        for t in (archive_trees or []):
            clean = _validate_archive_tree_name(t)
            if clean not in trees:
                trees.append(clean)
        cold_pairs = []
        if cold_copies is not None:
            if not isinstance(cold_copies, list):
                raise ValueError("cold_copies must be a list of {job_id, target_id} objects")
            for entry in cold_copies:
                if not isinstance(entry, dict):
                    raise ValueError("cold_copies items must be objects")
                unknown = set(entry) - {"job_id", "target_id"}
                if unknown:
                    raise ValueError("unsupported cold_copies field(s): " + ", ".join(sorted(unknown)))
                cj = _validate_job_id(entry.get("job_id"))
                ct = entry.get("target_id")
                if not isinstance(ct, str) or not dataset_storage.TARGET_ID.fullmatch(ct):
                    raise ValueError("cold_copies target_id is invalid")
                pair = (cj, ct)
                if pair not in cold_pairs:
                    cold_pairs.append(pair)
            if cold_pairs and scope not in ("cold", "all"):
                raise ValueError("cold_copies requires scope='cold' or scope='all'")
        if cold_pairs and jids:
            overlap = set(jids) & {cj for cj, _ in cold_pairs}
            if overlap:
                raise ValueError("cannot specify the same job_id in both job_ids and cold_copies")
        total_items = len(jids) + len(trees) + len(cold_pairs)
        if total_items == 0:
            raise ValueError("must select at least one job_id, cold_copy, or archive_tree")
        if total_items > MAX_BATCH_ITEMS:
            raise ValueError(f"batch exceeds maximum of {MAX_BATCH_ITEMS} items")
        if confirm_count != total_items:
            raise DiscardError(
                400, "confirmation_required",
                f"批量操作必须显式确认 confirm_count={total_items}",
            )

        refs_map, unknown_refs, detail = self._analyze_references()
        self._raise_if_unknown_refs(unknown_refs, "批量迁到冷存储" if action == "offload" else "批量丢弃")

        if action == "offload":
            if trees:
                raise DiscardError(
                    409, "archive_tree_cannot_offload",
                    "遗留归档硬链接树不支持迁到冷存储，请单独或批量丢弃",
                )
            target = self._resolve_cold_target(target_id)
            storage = self.jobs.dataset_storage
            with storage._space_lock:
                with self._op_lock:
                    for jid in jids:
                        if jid in self._in_flight_discards:
                            raise DiscardError(409, "discard_in_progress", f"作业 {jid} 正在丢弃输出，不能迁移")
                        self._require_no_pending_cold_discard(jid, target)
                    _, busy_jids = self._active_offload_jobs()
                    entries = [self._prepare_job_for_offload(jid, refs_map, detail, busy_jids) for jid in jids]
                    total_apparent = sum(e["apparent_bytes"] for e in entries)
                    total_reclaimable = sum(e["reclaimable_bytes"] for e in entries)
                    total_files = sum(e["files"] for e in entries)
                    total_estimated = sum(
                        _inventory_offload_entry(e, target["_target"], self.jobs.dir)[6] for e in entries
                    )
                    try:
                        _, _, total_required = storage.ensure_target_space_for_write_locked(
                            target["_target"], total_estimated
                        )
                    except dataset_storage.ResultError as exc:
                        raise DiscardError(exc.status, exc.code, str(exc), extra=exc.extra) from exc
                    plan_id = self._write_offload_plan({
                        "schema": OFFLOAD_SCHEMA,
                        "mode": "offload-batch",
                        "target_id": target["id"],
                        "target_name": target["name"],
                        "actor": actor or "admin",
                        "note": cleaned_note,
                        "jobs": entries,
                    })
                    disk_key = storage.disk_resource_key(target["_target"])
                    spec = {
                        "bin": "job_offload",
                        "argv": ["--mode", "offload-batch", "--target-id", target["id"], "--plan", plan_id, "--out", "@out"],
                        "label": f"批量迁冷存储（{len(entries)} 个作业）→ {target['name']}",
                        "device_access": "none",
                        "resources": [f"storage-write:{disk_key}"] + [f"job-offload:{e['job_id']}" for e in entries[:31]],
                        **({"actor_id": actor} if actor else {}),
                    }
                    job = self.jobs.start(spec, b"", request_id=request_id)
                    if job.get("state") != "finished":
                        storage.record_space_reservation(job["id"], target["id"], total_required)
            self.invalidate_unreferenced_cache(trigger_async=True, wait_s=0.3)
            return {
                "schema_version": 1,
                "action": "offload",
                "count": len(entries),
                "target_id": target["id"],
                "target_name": target["name"],
                "files": total_files,
                "apparent_bytes": total_apparent,
                "reclaimable_bytes": total_reclaimable,
                "job_ids": [e["job_id"] for e in entries],
                "job": job,
            }

        # Batch discard: pre-validate ALL selected items (including confirmed cold targets) before deleting anything!
        eff_scope = self._resolve_discard_scope(scope)
        if eff_scope == "center" and target_id is not None:
            raise ValueError("target_id is only supported when scope is 'cold' or 'all'")
        if target_id is not None and (not isinstance(target_id, str) or not dataset_storage.TARGET_ID.fullmatch(target_id)):
            raise ValueError("invalid target_id")
        discard_items = [(jid, target_id) for jid in jids] + list(cold_pairs)

        with self._op_lock:
            _, busy_jids = self._active_offload_jobs()
            for jid, _ in discard_items:
                if jid in self._in_flight_discards:
                    raise DiscardError(409, "discard_in_progress", f"作业 {jid} 正在丢弃输出，请勿重复提交")
                if jid in busy_jids:
                    raise DiscardError(409, "offload_in_progress", f"作业 {jid} 正在执行冷存储迁移或取回，不能丢弃")
        for jid, item_tid in discard_items:
            self._check_active_or_leased(jid)
            out_dir = Path(self.jobs.dir) / jid / "out"
            refs = refs_map.get(jid)
            leftover_mode = False
            protected_set = set()
            raw_rel_paths = set()
            if refs:
                leftover_refs = self._check_purged_leftover_refs(jid, str(out_dir), refs_map, detail)
                if leftover_refs is None:
                    sample = self._format_ref_error(refs)
                    raise DiscardError(
                        409, "job_referenced",
                        f"作业 {jid} 仍被平台记录引用，不能丢弃：{sample}",
                        extra={"job_id": jid, "references": refs[:20]},
                    )
                leftover_mode = True
                protected_set = set(leftover_refs["protected_set"])
                raw_rel_paths = set(leftover_refs["raw_rel_paths"])
            want_cold = eff_scope in ("cold", "all")
            want_center = eff_scope in ("center", "all")
            has_center_files = False
            ost = _lstat_or_none(out_dir)
            if ost is not None:
                if stat.S_ISLNK(ost.st_mode) or not stat.S_ISDIR(ost.st_mode):
                    if want_center:
                        raise DiscardError(409, "invalid_out_dir", f"作业 {jid} 输出路径不是普通目录，拒绝删除")
                elif leftover_mode:
                    _, l_files, l_non_reg, _, _, l_exact, l_err = _measure_leftover_strict(out_dir, protected_set)
                    if not l_exact and want_center:
                        raise DiscardError(
                            503, "discard_storage_error",
                            f"删除前盘点作业 {jid} 中心采集残留目录失败，拒绝删除：{l_err}",
                        )
                    has_center_files = (l_files > 0 or l_non_reg > 0)
                else:
                    with os.scandir(out_dir) as it:
                        has_center_files = next(it, None) is not None
            active_off = self.latest_offload(jid)
            inc_center = self._find_incomplete_center_discard(jid)
            if eff_scope == "center" and active_off is not None and not has_center_files and inc_center is None:
                raise DiscardError(
                    409, "output_offloaded",
                    f"作业 {jid} 输出已迁至冷存储「{active_off['target_name']}」，中心目录无可丢弃内容；请明确使用 scope='cold' 与 target_id",
                )
            cold_plan = (
                self._validate_cold_copies_for_discard(
                    jid,
                    target_id=item_tid,
                    allow_already_discarded=(eff_scope == "all" and (has_center_files or inc_center is not None)),
                    leftover_only=leftover_mode,
                    protected_set=protected_set,
                    raw_rel_paths=raw_rel_paths,
                )
                if want_cold else []
            )
            if eff_scope == "cold" and not cold_plan:
                if self._had_discarded_cold_copy(jid, target_id=item_tid):
                    raise DiscardError(409, "already_discarded", f"作业 {jid} 的冷存储副本已经丢弃")
                raise DiscardError(409, "not_offloaded", f"作业 {jid} 当前没有冷存储副本可丢弃")
            already = self.latest_discard(jid)
            if (
                eff_scope == "center"
                and not has_center_files
                and inc_center is None
                and already is not None
                and already.get("status") == "completed"
            ):
                raise DiscardError(409, "already_discarded", f"作业 {jid} 的中心输出已经丢弃")
            if (
                eff_scope == "all"
                and not has_center_files
                and inc_center is None
                and not cold_plan
                and already is not None
                and already.get("status") == "completed"
            ):
                raise DiscardError(409, "already_discarded", f"作业 {jid} 的输出已经丢弃")
            if (
                leftover_mode
                and not has_center_files
                and inc_center is None
                and not cold_plan
            ):
                raise DiscardError(409, "nothing_to_discard", f"作业 {jid} 中心目录已没有可丢弃的非引用采集残留")
        for tree in trees:
            if tree in detail["archive_top_refs"]:
                raise DiscardError(
                    409, "archive_tree_referenced",
                    f"归档目录 {tree} 仍被已登记数据集清单引用，不能丢弃",
                )

        job_records = []
        tree_records = []
        for jid, item_tid in discard_items:
            job_records.append(
                self.discard(jid, jid, note=cleaned_note, actor=actor, scope=eff_scope, target_id=item_tid)
            )
        for tree in trees:
            tree_records.append(self.discard_archive_tree(tree, tree, note=cleaned_note, actor=actor))

        total_deleted_files = (
            sum(r["deleted_files"] for r in job_records) + sum(r["deleted_files"] for r in tree_records)
        )
        total_apparent = (
            sum(r["deleted_bytes"] for r in job_records) + sum(r["apparent_bytes"] for r in tree_records)
        )
        total_reclaimable = (
            sum(r["deleted_bytes"] for r in job_records) + sum(r["reclaimable_bytes"] for r in tree_records)
        )
        return {
            "schema_version": 1,
            "action": "discard",
            "count": len(job_records) + len(tree_records),
            "deleted_files": total_deleted_files,
            "apparent_bytes": total_apparent,
            "reclaimable_bytes": total_reclaimable,
            "cold_deleted_files": sum(r.get("cold_deleted_files", 0) for r in job_records),
            "cold_deleted_bytes": sum(r.get("cold_deleted_bytes", 0) for r in job_records),
            "job_records": job_records,
            "archive_records": tree_records,
        }

    def invalidate_unreferenced_cache(self, *, trigger_async=False, wait_s=0.0):
        with self._guard:
            caches = list(self._unreferenced_caches.values())
        for c in caches:
            c.invalidate(trigger_async=trigger_async, wait_s=wait_s)

    def list_unreferenced(self, *, min_bytes=0, limit=100, include_empty=False, category="all",
                          ended_before=None, cached=False, refresh=False):
        if type(min_bytes) is not int or min_bytes < 0:
            raise ValueError("min_bytes must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        if category not in VALID_CLEANUP_CATEGORIES:
            raise ValueError(f"category must be one of {sorted(VALID_CLEANUP_CATEGORIES)}")
        _parse_ended_before(ended_before)
        if cached:
            key = (min_bytes, limit, bool(include_empty), category, ended_before)
            evicted = []
            with self._guard:
                if getattr(self, "_closed", False):
                    snap = None
                else:
                    snap = self._unreferenced_caches.get(key)
                    if snap is None:
                        if len(self._unreferenced_caches) >= 16:
                            evicted = list(self._unreferenced_caches.values())
                            self._unreferenced_caches.clear()
                            for old in evicted:
                                old.stop()
                            self._retired_caches = [
                                c for c in self._retired_caches if c.has_active_threads()
                            ] + evicted
                        snap = dash_cache.SnapshotCache(
                            f"unref-{category}",
                            lambda: self._compute_list_unreferenced(
                                min_bytes=min_bytes, limit=limit, include_empty=include_empty,
                                category=category, ended_before=ended_before,
                            ),
                            ttl_s=90.0,
                        )
                        self._unreferenced_caches[key] = snap
            if snap is not None:
                return snap.get(refresh=refresh, sync_refresh=False)
        return self._compute_list_unreferenced(
            min_bytes=min_bytes, limit=limit, include_empty=include_empty,
            category=category, ended_before=ended_before,
        )

    def _compute_list_unreferenced(self, *, min_bytes=0, limit=100, include_empty=False, category="all", ended_before=None):
        ended_before_ts = _parse_ended_before(ended_before)

        refs, unknown_refs, detail = self._analyze_references()
        lease_state = self._read_lease_snapshot(refresh=True)
        lease_holders = lease_state[1]
        active_offload_jobs, busy_offload_jids = self._active_offload_jobs()
        raw_cold_targets = self._cold_targets()
        cold_by_id = {c["id"]: c for c in raw_cold_targets}
        cold_targets = [
            {k: v for k, v in c.items() if not k.startswith("_")}
            for c in raw_cold_targets
        ]
        cold_avail_by_id = {c["id"]: bool(c["available"]) for c in cold_targets}
        has_cold = any(c["available"] for c in cold_targets)
        active_offloads, known_offload_jids = self._active_offloads_state()

        with self._db() as db:
            disc_rows = db.execute(
                "SELECT job_id FROM job_output_discards WHERE status='completed'"
            ).fetchall()
            incomplete_cold_rows = db.execute(
                """SELECT * FROM job_output_discards
                   WHERE status IN ('in_progress', 'partial_failed', 'unverified_deleted') AND cold_target_id IS NOT NULL
                   ORDER BY at ASC"""
            ).fetchall()
            recent_rows = db.execute(
                "SELECT * FROM job_output_discards ORDER BY at DESC LIMIT 20"
            ).fetchall()
            offload_rows = db.execute(
                "SELECT * FROM job_output_offloads ORDER BY at DESC LIMIT 30"
            ).fetchall()
            all_offload_asc = db.execute(
                "SELECT * FROM job_output_offloads ORDER BY at ASC"
            ).fetchall()
            arch_disc_rows = db.execute(
                "SELECT * FROM archive_tree_discards ORDER BY at DESC LIMIT 20"
            ).fetchall()
        incomplete_cold_by_pair = {
            (r["job_id"], r["cold_target_id"]): self._row_to_record(r)
            for r in incomplete_cold_rows
        }
        cold_copies_by_jid = {}
        cold_origin_modes_by_jid = {}
        for r in all_offload_asc:
            j = r["job_id"]
            tid = r["target_id"]
            mode = r["mode"]
            if mode == "discarded":
                by_t = cold_copies_by_jid.get(j)
                if by_t is not None:
                    by_t.pop(tid, None)
                    if not by_t:
                        cold_copies_by_jid.pop(j, None)
                om = cold_origin_modes_by_jid.get(j)
                if om is not None:
                    om.pop(tid, None)
                    if not om:
                        cold_origin_modes_by_jid.pop(j, None)
            elif mode in ("discard_pending", "discard_failed", "discard_unverified"):
                by_t = cold_copies_by_jid.setdefault(j, {})
                prev = dict(by_t.get(tid) or self._offload_row_to_record(r))
                prev["discard_status"] = (
                    "unverified_deleted" if mode == "discard_unverified"
                    else ("partial_failed" if mode == "discard_failed" else "in_progress")
                )
                prev["discard_id"] = r["worker_job_id"]
                by_t[tid] = prev
            else:
                if mode in ("full", "leftover"):
                    cold_origin_modes_by_jid.setdefault(j, {})[tid] = mode
                cold_copies_by_jid.setdefault(j, {})[tid] = self._offload_row_to_record(r)
        discarded_ids = {r["job_id"] for r in disc_rows}
        recent_discards = [self._row_to_record(r) for r in recent_rows]
        recent_offloads = [self._offload_row_to_record(r) for r in offload_rows]
        recent_archive_discards = [self._archive_discard_row_to_record(r) for r in arch_disc_rows]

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
        purged_leftovers = []
        offloaded_jobs = []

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
            if jid in lease_holders or jid in busy_offload_jids or jid in self._in_flight_discards:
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

            out_path = os.path.join(entry.path, "out")
            ost = None
            try:
                ost = os.lstat(out_path)
            except OSError:
                ost = None
            has_valid_out = ost is not None and stat.S_ISDIR(ost.st_mode) and not stat.S_ISLNK(ost.st_mode)

            # Check active/retained lease receipts cross-checked against live host leases.
            if self._blocking_lease_reason(jid, lease_state=lease_state) is not None:
                active_count += 1
                continue

            job_ts = meta_ended or meta_started
            if jid in refs:
                referenced_count += 1
                leftover_eligible = self._check_purged_leftover_refs(jid, out_path, refs, detail)
                if leftover_eligible is not None:
                    if has_valid_out:
                        leftover = self._classify_purged_leftover(jid, out_path, refs, detail)
                        if leftover is not None:
                            lbytes = leftover["leftover_bytes"]
                            if lbytes >= min_bytes and (ended_before_ts is None or (job_ts is not None and job_ts < ended_before_ts)):
                                purged_leftovers.append({
                                    "item_id": f"job:{jid}",
                                    "job_id": jid,
                                    "category": "purged_capture_leftover",
                                    "bin": meta_bin,
                                    "label": meta_label,
                                    "outcome": meta_outcome,
                                    "started": meta_started,
                                    "ended": meta_ended,
                                    "out_bytes": lbytes,
                                    "out_files": leftover["leftover_files"],
                                    "apparent_bytes": lbytes,
                                    "reclaimable_bytes": lbytes,
                                    "protected_files": leftover["protected_files"],
                                    "protected_bytes": leftover["protected_bytes"],
                                    "datasets": leftover["datasets"],
                                    "can_offload": has_cold,
                                    "can_discard": True,
                                })
                    # Also expose eligible cold copies created by `mode="leftover"` offloads (never `mode="full"`!).
                    off = active_offloads.get(jid)
                    job_cold_map = dict(cold_copies_by_jid.get(jid) or {})
                    origin_modes = cold_origin_modes_by_jid.get(jid) or {}
                    if off is not None and off.get("target_id") and off["target_id"] not in job_cold_map:
                        job_cold_map[off["target_id"]] = off
                    for tid, copy_rec in job_cold_map.items():
                        inc = incomplete_cold_by_pair.get((jid, tid))
                        omode = origin_modes.get(tid) or copy_rec.get("mode")
                        if omode != "leftover" and not (inc is not None and inc.get("mode") == "leftover"):
                            continue
                        cold_avail = cold_avail_by_id.get(tid, False)
                        # Fail-closed check: never list a cold leftover copy whose files now overlap
                        # current protected_set or raw_rel_paths (e.g., later registered as a result source).
                        if cold_avail and (inc is None or inc.get("status") != "unverified_deleted"):
                            ct_cfg = cold_by_id.get(tid)
                            if ct_cfg is None:
                                continue
                            try:
                                c_root_fd, _ = _open_cold_jobs_root_fd(ct_cfg["_path"], ct_cfg["name"])
                            except (OSError, DiscardError):
                                continue
                            try:
                                conflict_rel, conflict_err = _cold_copy_conflicts_with_refs_at(
                                    c_root_fd, jid, leftover_eligible["protected_set"], leftover_eligible["raw_rel_paths"]
                                )
                            finally:
                                os.close(c_root_fd)
                            if conflict_rel is not None or conflict_err is not None:
                                continue
                        is_active_target = (off is not None and off.get("target_id") == tid)
                        c_bytes = int(copy_rec.get("offloaded_bytes") or 0)
                        c_files = int(copy_rec.get("offloaded_files") or 0)
                        if (include_empty or c_files > 0 or c_bytes > 0 or inc is not None) and c_bytes >= min_bytes:
                            if ended_before_ts is None or (job_ts is not None and job_ts < ended_before_ts):
                                c_state = (
                                    "active" if is_active_target
                                    else ("historical_copy" if off is not None else "restored_lingering")
                                )
                                offloaded_jobs.append({
                                    "item_id": f"cold:{jid}:{tid}",
                                    "job_id": jid,
                                    "category": "offloaded_job",
                                    "cold_state": c_state,
                                    "offload_mode": "leftover",
                                    "discard_status": inc["status"] if inc else copy_rec.get("discard_status"),
                                    "discard_id": inc["discard_id"] if inc else copy_rec.get("discard_id"),
                                    "discard_error": inc["error"] if inc else None,
                                    "discard_deleted_bytes": inc["cold_deleted_bytes"] if inc else 0,
                                    "discard_planned_bytes": inc["planned_bytes"] if inc else c_bytes,
                                    "bin": meta_bin,
                                    "label": meta_label,
                                    "outcome": meta_outcome,
                                    "started": meta_started,
                                    "ended": meta_ended,
                                    "offloaded_at": copy_rec.get("at"),
                                    "out_bytes": c_bytes,
                                    "out_files": c_files,
                                    "apparent_bytes": c_bytes,
                                    "reclaimable_bytes": c_bytes,
                                    "cold_target_id": tid,
                                    "cold_target_name": copy_rec.get("target_name") or tid,
                                    "cold_rel_path": copy_rec.get("rel_path") or f"job-outputs/{jid}/out",
                                    "cold_available": cold_avail,
                                    "can_offload": False,
                                    "can_discard": cold_avail,
                                })
                continue

            # Check ALL non-discarded cold copies for unreferenced jobs (one row per `(job_id, target_id)`
            # so confirmation and deletion target(s) always match 1-to-1, even across multiple cold targets).
            off = active_offloads.get(jid)
            if off is None and jid not in known_offload_jids:
                marker_path = os.path.join(entry.path, "output_offloaded.json")
                if os.path.isfile(marker_path) and not os.path.islink(marker_path):
                    try:
                        with open(marker_path, encoding="utf-8") as fh:
                            mdoc = json.load(fh)
                        if isinstance(mdoc, dict) and mdoc.get("job_id") == jid and mdoc.get("mode") not in ("restored", "discarded"):
                            off = {
                                "target_id": mdoc.get("target_id"),
                                "target_name": mdoc.get("target_name") or mdoc.get("target_id"),
                                "rel_path": mdoc.get("rel_path") or f"job-outputs/{jid}/out",
                                "mode": mdoc.get("mode") or "full",
                                "offloaded_files": int(mdoc.get("offloaded_files") or 0),
                                "offloaded_bytes": int(mdoc.get("offloaded_bytes") or 0),
                                "at": mdoc.get("at"),
                            }
                    except (OSError, ValueError, TypeError):
                        off = None

            job_cold_map = dict(cold_copies_by_jid.get(jid) or {})
            if off is not None and off.get("target_id") and off["target_id"] not in job_cold_map:
                job_cold_map[off["target_id"]] = off

            for tid, copy_rec in job_cold_map.items():
                is_active_target = (off is not None and off.get("target_id") == tid)
                c_bytes = int(copy_rec.get("offloaded_bytes") or 0)
                c_files = int(copy_rec.get("offloaded_files") or 0)
                inc = incomplete_cold_by_pair.get((jid, tid))
                if (include_empty or c_files > 0 or c_bytes > 0 or inc is not None) and c_bytes >= min_bytes:
                    if ended_before_ts is None or (job_ts is not None and job_ts < ended_before_ts):
                        cold_avail = cold_avail_by_id.get(tid, False)
                        c_state = (
                            "active" if is_active_target
                            else ("historical_copy" if off is not None else "restored_lingering")
                        )
                        offloaded_jobs.append({
                            "item_id": f"cold:{jid}:{tid}",
                            "job_id": jid,
                            "category": "offloaded_job",
                            "cold_state": c_state,
                            "discard_status": inc["status"] if inc else copy_rec.get("discard_status"),
                            "discard_id": inc["discard_id"] if inc else copy_rec.get("discard_id"),
                            "discard_error": inc["error"] if inc else None,
                            "discard_deleted_bytes": inc["cold_deleted_bytes"] if inc else 0,
                            "discard_planned_bytes": inc["planned_bytes"] if inc else c_bytes,
                            "bin": meta_bin,
                            "label": meta_label,
                            "outcome": meta_outcome,
                            "started": meta_started,
                            "ended": meta_ended,
                            "offloaded_at": copy_rec.get("at"),
                            "out_bytes": c_bytes,
                            "out_files": c_files,
                            "apparent_bytes": c_bytes,
                            "reclaimable_bytes": c_bytes,
                            "cold_target_id": tid,
                            "cold_target_name": copy_rec.get("target_name") or tid,
                            "cold_rel_path": copy_rec.get("rel_path") or f"job-outputs/{jid}/out",
                            "cold_available": cold_avail,
                            "can_offload": False,
                            "can_discard": cold_avail,
                        })

            if off is not None:
                continue

            lingering_list = [
                {
                    "target_id": tid,
                    "target_name": copy_rec.get("target_name") or tid,
                    "rel_path": copy_rec.get("rel_path") or f"job-outputs/{jid}/out",
                }
                for tid, copy_rec in job_cold_map.items()
            ]
            primary_lingering = lingering_list[-1] if lingering_list else None

            if not has_valid_out:
                if jid in discarded_ids:
                    discarded_count += 1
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
            if ended_before_ts is not None and (job_ts is None or job_ts >= ended_before_ts):
                continue

            candidates.append({
                "item_id": f"job:{jid}",
                "job_id": jid,
                "category": "unreferenced_job",
                "bin": meta_bin,
                "label": meta_label,
                "outcome": meta_outcome,
                "started": meta_started,
                "ended": meta_ended,
                "out_bytes": out_bytes,
                "out_files": out_files,
                "apparent_bytes": out_bytes,
                "reclaimable_bytes": out_bytes,
                "has_cold_copy": primary_lingering is not None,
                "cold_target_id": primary_lingering["target_id"] if primary_lingering else None,
                "cold_target_name": primary_lingering["target_name"] if primary_lingering else None,
                "cold_targets": lingering_list,
                "can_offload": has_cold,
                "can_discard": True,
            })

        legacy_archives = []
        for item in self._scan_legacy_archive_trees(detail["archive_top_refs"]):
            if item["reclaimable_bytes"] < min_bytes and item["apparent_bytes"] < min_bytes:
                continue
            if ended_before_ts is not None and (item.get("mtime") is None or item["mtime"] >= ended_before_ts):
                continue
            legacy_archives.append(item)

        candidates.sort(key=lambda item: (-item["out_bytes"], -(item["ended"] or item["started"] or 0), item["job_id"]))
        purged_leftovers.sort(key=lambda item: (-item["reclaimable_bytes"], -(item["ended"] or item["started"] or 0), item["job_id"]))
        offloaded_jobs.sort(
            key=lambda item: (
                -item["reclaimable_bytes"],
                -(item["ended"] or item["started"] or 0),
                item["job_id"],
                item.get("cold_target_id") or "",
            )
        )
        legacy_archives.sort(key=lambda item: (-item["reclaimable_bytes"], -item["apparent_bytes"], item["tree_name"]))

        if category == "unreferenced_job":
            combined = list(candidates)
        elif category == "purged_capture_leftover":
            combined = list(purged_leftovers)
        elif category == "offloaded_job":
            combined = list(offloaded_jobs)
        elif category == "legacy_archive":
            combined = list(legacy_archives)
        else:
            combined = list(candidates) + list(purged_leftovers) + list(legacy_archives)
            combined.sort(key=lambda it: (-it["reclaimable_bytes"], -it["apparent_bytes"], it["item_id"]))

        total_bytes = sum(c["out_bytes"] for c in candidates)
        offloaded_bytes = sum(x["reclaimable_bytes"] for x in offloaded_jobs)
        summary = {
            "unreferenced_job": {
                "count": len(candidates),
                "apparent_bytes": total_bytes,
                "reclaimable_bytes": total_bytes,
            },
            "purged_capture_leftover": {
                "count": len(purged_leftovers),
                "apparent_bytes": sum(x["apparent_bytes"] for x in purged_leftovers),
                "reclaimable_bytes": sum(x["reclaimable_bytes"] for x in purged_leftovers),
            },
            "offloaded_job": {
                "count": len(offloaded_jobs),
                "apparent_bytes": offloaded_bytes,
                "reclaimable_bytes": offloaded_bytes,
            },
            "legacy_archive": {
                "count": len(legacy_archives),
                "apparent_bytes": sum(x["apparent_bytes"] for x in legacy_archives),
                "reclaimable_bytes": sum(x["reclaimable_bytes"] for x in legacy_archives),
            },
            "total": {
                "count": len(candidates) + len(purged_leftovers) + len(legacy_archives),
                "apparent_bytes": (
                    total_bytes
                    + sum(x["apparent_bytes"] for x in purged_leftovers)
                    + sum(x["apparent_bytes"] for x in legacy_archives)
                ),
                "reclaimable_bytes": (
                    total_bytes
                    + sum(x["reclaimable_bytes"] for x in purged_leftovers)
                    + sum(x["reclaimable_bytes"] for x in legacy_archives)
                ),
            },
        }
        return {
            "schema_version": 1,
            "category": category,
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
            "purged_leftover_items": purged_leftovers[:limit],
            "offloaded_job_items": offloaded_jobs[:limit],
            "legacy_archive_items": legacy_archives,
            "cleanup_items": combined[:limit],
            "cleanup_count": len(combined),
            "cold_targets": cold_targets,
            "summary": summary,
            "active_offload_jobs": active_offload_jobs,
            "recent_discards": recent_discards,
            "recent_offloads": recent_offloads,
            "recent_archive_discards": recent_archive_discards,
        }


# ── Worker helpers for background `job_offload` platform jobs ──

def _argv_value(argv, flag):
    for i, v in enumerate(argv):
        if v == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def validate_offload_argv(argv):
    if not isinstance(argv, list) or len(argv) != 8:
        raise ValueError("job_offload requires exact internal arguments")
    if (
        argv[0] != "--mode"
        or argv[2] != "--target-id"
        or argv[4] != "--plan"
        or argv[6] != "--out"
        or argv[7] != "@out"
    ):
        raise ValueError("invalid job_offload arguments")
    if argv[1] not in VALID_OFFLOAD_MODES:
        raise ValueError("job_offload mode must be offload-batch or restore")
    if not dataset_storage.TARGET_ID.fullmatch(argv[3]):
        raise ValueError("invalid job_offload target_id")
    if not PLAN_ID_RE.fullmatch(argv[5]):
        raise ValueError("invalid job_offload plan_id")


def _write_json_atomic(path, obj):
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dst)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _inventory_offload_entry(entry, target, jobs_dir):
    jid = _validate_job_id(entry["job_id"])
    mode = entry.get("mode") or "full"
    protected_set = set(entry.get("protected_paths") or ())
    job_dir = Path(jobs_dir) / jid
    out_dir = job_dir / "out"
    if not out_dir.is_dir() or out_dir.is_symlink():
        raise DiscardError(409, "invalid_out_dir", f"作业 {jid} 输出目录不存在或非法")
    dst_base = Path(target["path"])
    dst_out = dst_base / "job-outputs" / jid / "out"
    to_copy = []
    protected_files = 0
    estimated_bytes = 0
    for rel, full_path, st in _walk_regular_files(out_dir):
        if mode == "leftover" and _is_protected_rel(rel, protected_set):
            protected_files += 1
            continue
        to_copy.append((rel, full_path, st.st_size))
        dst_file = dst_out / rel
        try:
            already = dst_file.is_file() and not dst_file.is_symlink() and dst_file.stat().st_size == st.st_size
        except OSError:
            already = False
        if not already:
            estimated_bytes += st.st_size
    if to_copy:
        meta_est = len(to_copy) * 160 + 4096
        meta_src = job_dir / "meta.json"
        try:
            if meta_src.is_file() and not meta_src.is_symlink():
                meta_est += meta_src.stat().st_size
        except OSError:
            pass
        estimated_bytes += meta_est
    return jid, mode, job_dir, out_dir, to_copy, protected_files, estimated_bytes


def _revalidate_offload_entry_live(ref_checker, entry, jobs_dir, *, planned_copy_rels=None):
    """Re-verify `entry` against CURRENT live platform references (results, gray layers, requirements,
    research revisions/notes/operations/attachments) right before copying and right before removing center files.
    Returns updated `(mode, protected_paths)` or raises `DiscardError(409)` fail-closed."""
    jid = _validate_job_id(entry["job_id"])
    out_dir = Path(jobs_dir) / jid / "out"
    refs_map, unknown_refs, detail = ref_checker._analyze_references()
    ref_checker._raise_if_unknown_refs(unknown_refs, f"迁移作业 {jid} 到冷存储")
    refs = refs_map.get(jid)
    existing_prot = set(entry.get("protected_paths") or ())
    if not refs:
        mode = entry.get("mode") or "full"
        return mode, sorted(existing_prot)
    leftover_refs = ref_checker._check_purged_leftover_refs(jid, str(out_dir), refs_map, detail)
    if leftover_refs is None:
        sample = ref_checker._format_ref_error(refs)
        raise DiscardError(
            409, "job_referenced",
            f"迁移前复核发现作业 {jid} 已被平台记录引用，中止迁移并保留中心文件：{sample}",
            extra={"job_id": jid, "references": refs[:20]},
        )
    fresh_prot = existing_prot | set(leftover_refs["protected_set"])
    fresh_raws = set(leftover_refs["raw_rel_paths"])
    if planned_copy_rels is not None:
        for rel in planned_copy_rels:
            if _is_protected_rel(rel, fresh_prot) or rel in fresh_raws:
                raise DiscardError(
                    409, "job_referenced",
                    f"迁移前复核发现文件 {rel} 已被新增平台引用保护，中止删除中心文件",
                    extra={"job_id": jid, "path": rel},
                )
    return "leftover", sorted(fresh_prot)


def _offload_one_job(
    entry, target, jobs_dir, db_path, actor, note, worker_job_id, all_targets=None, ref_checker=None
):
    if ref_checker is not None:
        live_mode, live_prot = _revalidate_offload_entry_live(ref_checker, entry, jobs_dir)
        entry = {**entry, "mode": live_mode, "protected_paths": live_prot}
    jid, mode, job_dir, out_dir, to_copy, protected_files, estimated_bytes = _inventory_offload_entry(
        entry, target, jobs_dir
    )
    if not to_copy:
        raise DiscardError(409, "nothing_to_offload", f"作业 {jid} 没有可迁移的文件")

    # Guard against symlinked/escaping `job-outputs` AND TOCTOU re-offload into a target (or
    # physical-directory alias) that has an unfinished cold discard or another non-discarded copy.
    _validate_cold_offload_layout(target, jid)
    equiv_tids = _equivalent_cold_target_ids(target, all_targets or [target], jid=jid)
    placeholders = ",".join("?" for _ in equiv_tids)
    chk_db = sqlite3.connect(db_path, timeout=10)
    try:
        pending_row = chk_db.execute(
            f"""SELECT discard_id, status, cold_target_id FROM job_output_discards
                WHERE job_id=? AND cold_target_id IN ({placeholders})
                  AND status IN ('in_progress', 'partial_failed', 'unverified_deleted')
                ORDER BY at DESC LIMIT 1""",
            (jid, *equiv_tids),
        ).fetchone()
        off_rows = chk_db.execute(
            f"""SELECT target_id, mode FROM job_output_offloads
                WHERE job_id=? AND target_id IN ({placeholders})
                ORDER BY at ASC""",
            (jid, *equiv_tids),
        ).fetchall()
    finally:
        chk_db.close()
    if pending_row is not None:
        raise DiscardError(
            409, "cold_discard_pending",
            f"作业 {jid} 在冷存储「{target['name']}」（同物理目录目标 {pending_row[2]}）存在未完成的冷副本删除记录（{pending_row[0]}），拒绝迁入",
        )
    non_discarded_aliases = set()
    for otid, omode in off_rows:
        if omode == "discarded":
            non_discarded_aliases.discard(otid)
        elif otid != target["id"]:
            non_discarded_aliases.add(otid)
    if non_discarded_aliases:
        raise DiscardError(
            409, "cold_target_alias_conflict",
            f"作业 {jid} 在指向同一物理目录的另一冷存储目标（{', '.join(sorted(non_discarded_aliases))}）下已有未丢弃副本，拒绝重复迁入",
        )

    try:
        dataset_storage.check_target_space(target, estimated_bytes)
    except dataset_storage.TargetSpaceError as exc:
        raise DiscardError(409, "target_space_insufficient", str(exc), extra=exc.details) from exc

    rel_path = f"job-outputs/{jid}/out"
    dst_root = Path(target["path"]) / "job-outputs" / jid
    dst_root_existed_before = _lstat_or_none(dst_root) is not None
    dst_out = dst_root / "out"
    dst_out.mkdir(parents=True, exist_ok=True)

    # 2. Copy all files atomically to cold storage, hashing source bytes in the same read pass.
    file_checksums = {}
    for rel, full_path, expected_bytes in to_copy:
        digest = _copy_file_atomic(full_path, dst_out / rel, expected_bytes, skip_if_present=True)
        file_checksums[rel] = {"bytes": expected_bytes, "sha256": digest}

    # 3. Independent size verification pass (no re-read of cold storage).
    verified_bytes = 0
    for rel, _, expected_bytes in to_copy:
        dst_file = dst_out / rel
        try:
            dst_st = os.lstat(dst_file)
        except FileNotFoundError as exc:
            raise DiscardError(500, "offload_verify_failed", f"冷存储核对失败：作业 {jid} 缺失文件 {rel}") from exc
        if stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISREG(dst_st.st_mode) or dst_st.st_size != expected_bytes:
            raise DiscardError(
                500, "offload_verify_failed",
                f"冷存储核对失败：作业 {jid} 文件 {rel} 大小不符（{dst_st.st_size} != {expected_bytes}）",
            )
        verified_bytes += expected_bytes

    # 3.5–5. Hold cross-process `RefCommitLock` across final live reference re-verification,
    #        cold metadata publication, center unlink, center marker, and SQLite offload commit so no
    #        concurrent registration (results/research/requirements/gray-layers) can commit a new
    #        reference between the final check and center file removal.
    ref_lock_ctx = ref_checker._ref_commit_lock_ctx() if ref_checker is not None else nullcontext()
    with ref_lock_ctx:
        if ref_checker is not None:
            try:
                _revalidate_offload_entry_live(
                    ref_checker, entry, jobs_dir, planned_copy_rels=[rel for rel, _, _ in to_copy]
                )
            except DiscardError:
                if not dst_root_existed_before:
                    try:
                        st_rm = _lstat_or_none(dst_root)
                        if st_rm is not None and stat.S_ISDIR(st_rm.st_mode) and not stat.S_ISLNK(st_rm.st_mode):
                            shutil.rmtree(dst_root)
                    except OSError:
                        pass
                raise

        now = time.time()
        offload_id = "jo-" + secrets.token_hex(6)
        record = {
            "schema": OFFLOAD_SCHEMA,
            "offload_id": offload_id,
            "job_id": jid,
            "at": now,
            "actor": actor or "admin",
            "target_id": target["id"],
            "target_name": target["name"],
            "rel_path": rel_path,
            "mode": mode,
            "offloaded_files": len(to_copy),
            "offloaded_bytes": verified_bytes,
            "protected_files": protected_files,
            "worker_job_id": worker_job_id,
            "note": note,
            "files": file_checksums,
        }
        meta_src = job_dir / "meta.json"
        cold_meta = dict(record)
        if meta_src.is_file() and not meta_src.is_symlink():
            try:
                cold_meta["job_meta"] = json.loads(meta_src.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        _write_json_atomic(dst_root / "offload-meta.json", cold_meta)

        # 4. Verification passed -> now remove ONLY the verified files from center `_jobs/<jid>/out/`.
        for rel, full_path, expected_bytes in to_copy:
            try:
                cur_st = os.lstat(full_path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(cur_st.st_mode) and not stat.S_ISLNK(cur_st.st_mode) and cur_st.st_size == expected_bytes:
                os.unlink(full_path)
        _prune_empty_dirs(out_dir)

        # 5. Write center marker (with authoritative per-file sha256) + per-job SQLite audit row.
        _write_json_atomic(job_dir / "output_offloaded.json", record)
        db = sqlite3.connect(db_path, timeout=10, isolation_level=None)
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO job_output_offloads
                   (offload_id, job_id, at, actor, target_id, target_name, rel_path, mode,
                    offloaded_files, offloaded_bytes, protected_files, worker_job_id, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    offload_id, jid, now, record["actor"], target["id"], target["name"],
                    rel_path, mode, record["offloaded_files"], record["offloaded_bytes"],
                    protected_files, worker_job_id, note,
                ),
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
    return {k: v for k, v in record.items() if k not in ("schema", "files")}


def _load_expected_offload_files(job_dir, cold_root):
    """Load recorded `{rel: {bytes, sha256}}` manifest from center marker first (authoritative),
    falling back to cold storage's offload-meta.json. Returns None for legacy records without checksums."""
    for path in (Path(job_dir) / "output_offloaded.json", Path(cold_root) / "offload-meta.json"):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        files = doc.get("files") if isinstance(doc, dict) else None
        if isinstance(files, dict) and files:
            return files
    return None


def _restore_one_job(entry, target, jobs_dir, db_path, actor, worker_job_id):
    jid = _validate_job_id(entry["job_id"])
    rel_path = entry.get("rel_path") or f"job-outputs/{jid}/out"
    cold_out = Path(target["path"]) / rel_path
    if not cold_out.is_dir() or cold_out.is_symlink():
        raise DiscardError(409, "cold_copy_missing", f"冷存储未找到 {rel_path}")
    job_dir = Path(jobs_dir) / jid
    out_dir = job_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)

    cold_files = {rel: (full_path, st.st_size) for rel, full_path, st in _walk_regular_files(cold_out)}
    if not cold_files:
        raise DiscardError(409, "cold_copy_empty", f"冷存储路径 {rel_path} 下没有文件")

    expected_files = _load_expected_offload_files(job_dir, cold_out.parent)
    if expected_files is not None:
        # Verify completeness and declared byte sizes before streaming back, then verify SHA-256 during copy.
        plan = []
        for rel, meta in sorted(expected_files.items()):
            norm = _normalize_rel_path(rel)
            if not norm or not isinstance(meta, dict):
                raise DiscardError(500, "restore_verify_failed", f"迁移校验记录格式无效：{rel!r}")
            exp_bytes = meta.get("bytes")
            exp_sha = meta.get("sha256")
            if type(exp_bytes) is not int or exp_bytes < 0 or not isinstance(exp_sha, str) or len(exp_sha) != 64:
                raise DiscardError(500, "restore_verify_failed", f"迁移校验记录缺少有效的 bytes/sha256：{rel}")
            found = cold_files.get(norm)
            if found is None:
                raise DiscardError(500, "restore_verify_failed", f"冷存储副本缺失文件：{norm}")
            full_path, actual_size = found
            if actual_size != exp_bytes:
                raise DiscardError(
                    500, "restore_verify_failed",
                    f"冷存储副本文件大小不符：{norm}（实际 {actual_size} != 期望 {exp_bytes}）",
                )
            plan.append((norm, full_path, exp_bytes, exp_sha))

        restored_bytes = 0
        for rel, full_path, expected_bytes, expected_sha in plan:
            _copy_file_atomic(
                full_path, out_dir / rel, expected_bytes,
                skip_if_present=False, expected_sha256=expected_sha, rel_label=rel,
            )
            restored_bytes += expected_bytes
        restored_count = len(plan)
        sha_verified = True
    else:
        to_restore = [(rel, full_path, sz) for rel, (full_path, sz) in sorted(cold_files.items())]
        for rel, full_path, expected_bytes in to_restore:
            _copy_file_atomic(full_path, out_dir / rel, expected_bytes, skip_if_present=False)
        restored_bytes = 0
        for rel, _, expected_bytes in to_restore:
            dst_file = out_dir / rel
            dst_st = os.lstat(dst_file)
            if stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISREG(dst_st.st_mode) or dst_st.st_size != expected_bytes:
                raise DiscardError(500, "restore_verify_failed", f"取回核对失败：{rel} 大小不符")
            restored_bytes += expected_bytes
        restored_count = len(to_restore)
        sha_verified = False

    marker = job_dir / "output_offloaded.json"
    if marker.exists():
        os.unlink(marker)

    now = time.time()
    offload_id = "jr-" + secrets.token_hex(6)
    db = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    try:
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO job_output_offloads
               (offload_id, job_id, at, actor, target_id, target_name, rel_path, mode,
                offloaded_files, offloaded_bytes, protected_files, worker_job_id, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'restored', ?, ?, 0, ?, NULL)""",
            (
                offload_id, jid, now, actor or "admin", target["id"], target["name"],
                rel_path, restored_count, restored_bytes, worker_job_id,
            ),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
    return {
        "offload_id": offload_id,
        "job_id": jid,
        "target_id": target["id"],
        "target_name": target["name"],
        "rel_path": rel_path,
        "mode": "restored",
        "restored_files": restored_count,
        "restored_bytes": restored_bytes,
        "sha256_verified": sha_verified,
    }


def run_offload_worker(mode, target_id, plan_id, out_dir, data_root, jobs_dir, storage_config_path, worker_job_id):
    try:
        os.nice(10)
    except OSError:
        pass
    db_path = os.path.join(data_root, "_results", "dataset_ops.sqlite3")
    if mode == "offload-batch" and not os.path.isfile(db_path):
        raise DiscardError(
            409, "references_unknown",
            f"平台操作数据库缺失，无法核验灰层与要求对照引用，中止迁移：{db_path}",
        )
    _init_ops_tables(db_path)
    targets = {t["id"]: t for t in dataset_storage.load_storage_config(storage_config_path)}
    target = targets.get(target_id)
    if target is None or target.get("role") != "cold" or target.get("kind") != "directory":
        raise DiscardError(404, "cold_target_not_found", f"未找到目录型冷存储目标：{target_id}")
    avail, reason = dataset_storage._target_availability(target)
    if not avail:
        raise DiscardError(409, "cold_target_unavailable", reason or f"冷存储目标 {target['name']} 当前不可用")

    plan_path = Path(data_root) / "_results" / "offload_plans" / f"{plan_id}.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    actor = plan.get("actor") or "admin"
    note = plan.get("note")
    entries = plan.get("jobs") or []

    results_list = []
    if mode == "offload-batch":
        ref_checker = JobDiscard.for_worker(data_root, jobs_dir)
        try:
            # Re-verify ALL entries against current live references before copying ANY job
            # (catches research notes, results, requirements, or gray layers registered while queued).
            live_entries = []
            total_estimated = 0
            for entry in entries:
                live_mode, live_prot = _revalidate_offload_entry_live(ref_checker, entry, jobs_dir)
                live_entry = {**entry, "mode": live_mode, "protected_paths": live_prot}
                _, _, _, _, _, _, est = _inventory_offload_entry(live_entry, target, jobs_dir)
                total_estimated += est
                live_entries.append(live_entry)
            try:
                dataset_storage.check_target_space(target, total_estimated)
            except dataset_storage.TargetSpaceError as exc:
                raise DiscardError(409, "target_space_insufficient", str(exc), extra=exc.details) from exc
            print(f"开始批量迁移 {len(live_entries)} 个作业输出到冷存储 {target['name']} ({target_id})", flush=True)
            all_target_list = list(targets.values())
            for idx, entry in enumerate(live_entries, 1):
                rec = _offload_one_job(
                    entry, target, jobs_dir, db_path, actor, note, worker_job_id,
                    all_targets=all_target_list, ref_checker=ref_checker,
                )
                results_list.append(rec)
                print(
                    f"[{idx}/{len(live_entries)}] 已迁移并核对 {rec['job_id']} ({rec['mode']}): "
                    f"{rec['offloaded_files']} 文件 / {rec['offloaded_bytes']} B"
                    + (f"（保留受引用文件 {rec['protected_files']} 个）" if rec["protected_files"] else ""),
                    flush=True,
                )
        finally:
            ref_checker.close()
    elif mode == "restore":
        for idx, entry in enumerate(entries, 1):
            rec = _restore_one_job(entry, target, jobs_dir, db_path, actor, worker_job_id)
            results_list.append(rec)
            print(
                f"[{idx}/{len(entries)}] 已从 {target['name']} 取回 {rec['job_id']}: "
                f"{rec['restored_files']} 文件 / {rec['restored_bytes']} B",
                flush=True,
            )
    else:
        raise ValueError(f"unsupported mode: {mode}")

    report = {
        "schema": OFFLOAD_SCHEMA,
        "mode": mode,
        "target_id": target_id,
        "target_name": target["name"],
        "worker_job_id": worker_job_id,
        "count": len(results_list),
        "records": results_list,
    }
    _write_json_atomic(Path(out_dir) / "offload-report.json", report)
    return report


def _main(argv=None):
    ap = argparse.ArgumentParser(description="Center worker: offload or restore job outputs with cold storage")
    ap.add_argument("--mode", choices=sorted(VALID_OFFLOAD_MODES), required=True)
    ap.add_argument("--target-id", required=True)
    ap.add_argument("--plan", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    data_root = os.environ["HG_DATA_ROOT"]
    jobs_dir = os.environ["HG_JOBS_DIR"]
    storage_config_path = os.environ.get("HG_DATASET_STORAGE_CONFIG")
    if not storage_config_path:
        sys.exit("HG_DATASET_STORAGE_CONFIG is not set")
    worker_job_id = Path(args.out).resolve().parent.name
    try:
        run_offload_worker(
            args.mode, args.target_id, args.plan, args.out,
            data_root, jobs_dir, storage_config_path, worker_job_id,
        )
    except DiscardError as exc:
        print(f"迁移失败（{exc.code}）：{exc.message}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    _main()
