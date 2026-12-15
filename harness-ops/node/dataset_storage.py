"""Extra dataset storage targets (LAN replicas, cold storage), sync/move platform jobs,
and durable per-version location and file/byte verification records.

Target addresses, filesystem paths and SSH/share credentials live ONLY in the center's
local configuration file (`--dataset-storage-config`) and are never checked into the
repository, echoed in public API responses, or placed in job argv.
"""
from contextlib import contextmanager
import argparse
import base64
import errno
import hashlib
import io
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
DEFAULT_MIN_FREE_BYTES = 60 << 30  # 60 GiB (displayed as 60.0 GB)
MAX_SAFE_INT = (1 << 53) - 1
SPACE_PROBE_TIMEOUT_S = 15
SPACE_CACHE_TTL_S = 30.0
AUTO_SYNC_RETRY_INTERVAL_S = 180.0
DEFAULT_ALLOC_BLOCK_BYTES = 4096
MID_TRANSFER_CHECK_BYTES = 32 << 20
MID_TRANSFER_CHECK_INTERVAL_S = 2.0
SSH_FIRST_CHECK_BYTES = 512 << 10
SSH_TRANSFER_CHECK_BYTES = 64 << 20
SSH_TRANSFER_CHECK_INTERVAL_S = 10.0


class StorageError(Exception):
    pass


class TargetSpaceError(StorageError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.code = "target_space_insufficient"
        self.details = dict(details or {})


_REMOTE_SPACE_ERROR_MARKERS = (
    "no space left on device",
    "not enough space",
    "disk quota exceeded",
    "disk full",
    "insufficient disk space",
    "enospc",
)


def _is_space_oserror(exc):
    if not isinstance(exc, OSError):
        return False
    err_no = getattr(exc, "errno", None)
    if err_no in (errno.ENOSPC, getattr(errno, "EDQUOT", None)):
        return True
    winerr = getattr(exc, "winerror", None)
    if winerr in (39, 112):
        return True
    return False


def _is_remote_space_error_text(text):
    low = (text or "").lower()
    return any(marker in low for marker in _REMOTE_SPACE_ERROR_MARKERS)


def _target_space_error_from_oserror(target, exc, required_bytes=0):
    """Convert a target-write ENOSPC/EDQUOT OSError into TargetSpaceError with live probe details."""
    min_free = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
    probe = probe_target_space(target)
    free_b = probe.get("free_bytes") if probe.get("ok") else None
    details = {
        "target_id": target["id"],
        "target_name": target["name"],
        "free_bytes": free_b,
        "required_bytes": int(max(0, required_bytes)),
        "min_free_bytes": min_free,
        "probe_ok": bool(probe.get("ok")),
        "errno": getattr(exc, "errno", None),
    }
    if free_b is not None:
        msg = (
            f"目标 {target['name']} 写入时空间不足："
            f"剩余 {_human_bytes(free_b)}，需要 {_human_bytes(required_bytes)}，保底 {_human_bytes(min_free)}"
        )
    else:
        reason = getattr(exc, "strerror", None) or "No space left on device"
        msg = f"目标 {target['name']} 写入时磁盘空间不足（保底 {_human_bytes(min_free)}）：{reason}"
    return TargetSpaceError(msg, details=details)


def _target_space_error_from_remote_text(target, detail_text, required_bytes=0):
    """Convert a remote tar/promote out-of-space failure into TargetSpaceError with live probe details."""
    min_free = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
    probe = probe_target_space(target)
    free_b = probe.get("free_bytes") if probe.get("ok") else None
    details = {
        "target_id": target["id"],
        "target_name": target["name"],
        "free_bytes": free_b,
        "required_bytes": int(max(0, required_bytes)),
        "min_free_bytes": min_free,
        "probe_ok": bool(probe.get("ok")),
    }
    if free_b is not None:
        msg = (
            f"目标 {target['name']} 远端写入时空间不足："
            f"剩余 {_human_bytes(free_b)}，需要 {_human_bytes(required_bytes)}，保底 {_human_bytes(min_free)}"
        )
    else:
        tail = (detail_text or "No space left on device").strip()[:200]
        msg = f"目标 {target['name']} 远端写入时磁盘空间不足（保底 {_human_bytes(min_free)}）：{tail}"
    return TargetSpaceError(msg, details=details)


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
        raw_min_free = entry.get("min_free_bytes")
        if raw_min_free is None:
            min_free_bytes = DEFAULT_MIN_FREE_BYTES
        else:
            if type(raw_min_free) is not int or not 0 <= raw_min_free <= MAX_SAFE_INT:
                raise ValueError(f"storage target {tid}: min_free_bytes must be a non-negative integer")
            min_free_bytes = raw_min_free
        raw_disk_group = entry.get("disk_group")
        if raw_disk_group is None:
            disk_group = None
        else:
            if not isinstance(raw_disk_group, str) or not TARGET_ID.fullmatch(raw_disk_group):
                raise ValueError(f"storage target {tid}: invalid disk_group {raw_disk_group!r}")
            disk_group = raw_disk_group

        normalized = {
            "id": tid,
            "name": name.strip(),
            "role": role,
            "kind": kind,
            "modes": modes,
            "layout": layout,
            "auto_sync": auto_sync,
            "min_free_bytes": min_free_bytes,
            "disk_group": disk_group,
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


def public_target(target, *, space=None):
    """Sanitized target description safe for API responses and web UI (never exposes paths/hosts/keys)."""
    available, reason = _target_availability(target)
    out = {
        "id": target["id"],
        "name": target["name"],
        "role": target["role"],
        "kind": target["kind"],
        "layout": target["layout"],
        "modes": list(target["modes"]),
        "auto_sync": bool(target.get("auto_sync")),
        "min_free_bytes": int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES)),
        "can_delete": target["layout"] == "dataset_tar",
        "available": available,
        "unavailable_reason": reason,
    }
    if space is not None:
        out["space"] = dict(space)
    return out


def _parse_remote_space_output(stdout):
    """Parse `FREE<TAB><free_bytes><TAB><total_bytes>` returned by remote space probe."""
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        raise StorageError("远端剩余空间未返回输出")
    last = lines[-1]
    parts = last.split("\t")
    if len(parts) == 3 and parts[0] == "FREE" and parts[1].isdigit() and parts[2].isdigit():
        return int(parts[1]), int(parts[2])
    raise StorageError("远端剩余空间返回格式无效")


def probe_target_space(target, *, timeout=SPACE_PROBE_TIMEOUT_S):
    """Probe target free/total disk bytes. Always fails closed (ok=False, below_floor=True) on any error,
    and never leaks internal hostnames, IPs, credentials, or filesystem paths in error text."""
    min_free = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
    checked_at = time.time()

    def _fail(msg):
        return {
            "ok": False,
            "free_bytes": None,
            "total_bytes": None,
            "min_free_bytes": min_free,
            "below_floor": True,
            "checked_at": checked_at,
            "error": msg,
        }

    available, reason = _target_availability(target)
    if not available:
        return _fail(reason or "存储目标当前不可用")

    kind = target["kind"]
    if kind == "directory":
        try:
            st = os.statvfs(target["path"])
        except OSError as exc:
            err_name = exc.strerror or type(exc).__name__
            return _fail(f"无法读取存储目录剩余空间（{err_name}）")
        block_size = st.f_frsize or st.f_bsize
        if block_size <= 0 or st.f_bavail < 0 or st.f_blocks < 0:
            return _fail("存储目录返回无效的磁盘空间信息")
        free_bytes = int(st.f_bavail) * int(block_size)
        total_bytes = int(st.f_blocks) * int(block_size)
        return {
            "ok": True,
            "free_bytes": free_bytes,
            "total_bytes": total_bytes,
            "min_free_bytes": min_free,
            "below_floor": free_bytes < min_free,
            "checked_at": checked_at,
            "error": None,
        }

    if kind == "ssh_tar":
        ssh_cmd = _ssh_base_cmd(target)
        remote_dir = target["remote_dir"]
        if target["verify_shell"] == "powershell":
            win_base = remote_dir.replace("/", "\\").rstrip("\\")
            if re.fullmatch(r"[A-Za-z]:", win_base):
                win_base += "\\"
            win_base = win_base.replace("'", "''")
            ps_script = (
                "$ErrorActionPreference = 'Stop'; "
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                f"$r = (Resolve-Path -LiteralPath '{win_base}').ProviderPath; "
                "$root = [IO.Path]::GetPathRoot($r); "
                "if (-not $root) { throw 'cannot resolve drive root' } "
                "$d = New-Object System.IO.DriveInfo $root; "
                "[Console]::Out.WriteLine(\"FREE`t$($d.AvailableFreeSpace)`t$($d.TotalSize)\")"
            )
            encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
            space_cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
        else:
            py_space = (
                "import os, sys\n"
                "p = sys.argv[1]\n"
                "if not os.path.isdir(p):\n"
                "    sys.exit('remote_dir is not a directory')\n"
                "st = os.statvfs(p)\n"
                "bs = st.f_frsize or st.f_bsize\n"
                "if bs <= 0 or st.f_bavail < 0 or st.f_blocks < 0:\n"
                "    sys.exit('invalid statvfs values')\n"
                "print(f'FREE\\t{st.f_bavail * bs}\\t{st.f_blocks * bs}')\n"
            )
            space_cmd = f"python3 -c {shlex.quote(py_space)} {shlex.quote(remote_dir)}"
        try:
            proc = subprocess.run(
                [*ssh_cmd, space_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return _fail("SSH 探测目标剩余空间超时")
        except OSError:
            return _fail("无法启动 SSH 探测目标剩余空间")
        if proc.returncode != 0:
            return _fail(f"SSH 探测目标剩余空间失败（退出码 {proc.returncode}）")
        try:
            free_bytes, total_bytes = _parse_remote_space_output(proc.stdout)
        except StorageError as exc:
            return _fail(str(exc))
        return {
            "ok": True,
            "free_bytes": free_bytes,
            "total_bytes": total_bytes,
            "min_free_bytes": min_free,
            "below_floor": free_bytes < min_free,
            "checked_at": checked_at,
            "error": None,
        }

    return _fail("不支持的存储目标类型")


def check_target_space(target, required_bytes, *, reserved_bytes=0, timeout=SPACE_PROBE_TIMEOUT_S, probe=None):
    """Fail-closed target free-space guard. Raises TargetSpaceError whenever free space cannot be
    verified or `free_bytes - reserved_bytes - required_bytes < min_free_bytes`."""
    required = max(0, int(required_bytes))
    reserved = max(0, int(reserved_bytes))
    min_free = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
    if probe is None:
        probe = probe_target_space(target, timeout=timeout)
    free_bytes = probe.get("free_bytes")
    ok = bool(probe.get("ok")) and free_bytes is not None
    projected = (free_bytes - reserved - required) if ok else None
    details = {
        "target_id": target["id"],
        "target_name": target["name"],
        "free_bytes": free_bytes,
        "total_bytes": probe.get("total_bytes"),
        "required_bytes": required,
        "reserved_bytes": reserved,
        "min_free_bytes": min_free,
        "projected_free_bytes": projected,
        "probe_error": probe.get("error"),
    }
    if not ok:
        reason = probe.get("error") or "探测失败"
        raise TargetSpaceError(
            f"存储目标 {target['name']} 无法探测剩余空间（{reason}），按空间不足拒绝写入："
            f"剩余 未知，需要 {_human_bytes(required)}，保底 {_human_bytes(min_free)}",
            details=details,
        )
    if projected < min_free:
        res_note = f"（含在途预留 {_human_bytes(reserved)}）" if reserved > 0 else ""
        after_note = (
            "写完后将耗尽空间且低于保底"
            if projected < 0
            else f"写完后预计剩余 {_human_bytes(projected)}，低于保底"
        )
        raise TargetSpaceError(
            f"存储目标 {target['name']} 空间不足：剩余 {_human_bytes(free_bytes)}，"
            f"需要 {_human_bytes(required)}{res_note}，"
            f"保底 {_human_bytes(min_free)}（{after_note}）",
            details=details,
        )
    return probe


def _target_block_size(target):
    """Filesystem allocation block size (>= 4 KiB) for conservative disk usage estimation."""
    if target.get("kind") == "directory":
        try:
            st = os.statvfs(target["path"])
            bs = st.f_frsize or st.f_bsize
            if bs and bs > 0:
                return max(DEFAULT_ALLOC_BLOCK_BYTES, int(bs))
        except OSError:
            pass
    return DEFAULT_ALLOC_BLOCK_BYTES


def _allocated_bytes(size, block_size=DEFAULT_ALLOC_BLOCK_BYTES):
    """Round a file size up to the target filesystem's allocation block size."""
    sz = max(0, int(size))
    if sz == 0:
        return 0
    bs = max(DEFAULT_ALLOC_BLOCK_BYTES, int(block_size))
    return ((sz + bs - 1) // bs) * bs


def _count_missing_dirs(base_dir, rel_paths):
    """Count distinct directory levels under `base_dir` needed for `rel_paths` that do not exist yet."""
    seen = set()
    missing = 0
    base_p = Path(base_dir)
    if not base_p.exists():
        seen.add("")
        missing += 1
    for rel in rel_paths:
        parts = rel.split("/")[:-1]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}" if cur else part
            if cur in seen:
                continue
            seen.add(cur)
            if not (base_p / cur).exists():
                missing += 1
    return missing


class MidTransferSpaceGuard:
    """Fail-closed per-file and pre-chunk statvfs guard during directory transfers so concurrent
    external writes or filesystem allocation overhead cannot push a target below `min_free_bytes`."""

    def __init__(self, target, remaining_bytes, *, initial_probe=None):
        self.target = target
        self.block_size = _target_block_size(target)
        self.min_free_bytes = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
        self.remaining_bytes = max(0, int(remaining_bytes))
        self.in_file_written = 0
        self.since_chunk_check = 0
        self.last_check = time.monotonic()
        self._last_headroom = None
        if initial_probe and initial_probe.get("ok") and initial_probe.get("free_bytes") is not None:
            self._last_headroom = max(0, int(initial_probe["free_bytes"]) - self.min_free_bytes)

    def _update_headroom(self, probe):
        if probe and probe.get("ok") and probe.get("free_bytes") is not None:
            self._last_headroom = max(0, int(probe["free_bytes"]) - self.min_free_bytes)

    def before_write(self, file_bytes):
        if self.target.get("kind") != "directory":
            return
        file_alloc = _allocated_bytes(file_bytes, self.block_size)
        probe = check_target_space(self.target, max(self.remaining_bytes, file_alloc))
        self._update_headroom(probe)
        self.in_file_written = 0
        self.since_chunk_check = 0
        self.last_check = time.monotonic()

    def before_chunk(self, chunk_bytes):
        """Check BEFORE writing `chunk_bytes` so a large file cannot write past `min_free_bytes`."""
        if self.target.get("kind") != "directory":
            return
        chunk_bytes = max(0, int(chunk_bytes))
        now = time.monotonic()
        budget_window = MID_TRANSFER_CHECK_BYTES
        if self._last_headroom is not None:
            budget_window = min(budget_window, max(self.block_size, self._last_headroom // 2))
        if (
            self.since_chunk_check + chunk_bytes <= budget_window
            and (now - self.last_check) < MID_TRANSFER_CHECK_INTERVAL_S
        ):
            return
        chunk_alloc = _allocated_bytes(chunk_bytes, self.block_size)
        rem = max(chunk_alloc, self.remaining_bytes - self.in_file_written)
        probe = check_target_space(self.target, rem)
        self._update_headroom(probe)
        self.since_chunk_check = 0
        self.last_check = now

    def note_chunk_written(self, chunk_bytes):
        chunk_bytes = max(0, int(chunk_bytes))
        self.in_file_written += chunk_bytes
        self.since_chunk_check += chunk_bytes
        if self._last_headroom is not None:
            self._last_headroom = max(0, self._last_headroom - chunk_bytes)

    def note_written(self, file_bytes):
        file_alloc = _allocated_bytes(file_bytes, self.block_size)
        self.remaining_bytes = max(0, self.remaining_bytes - file_alloc)
        self.in_file_written = 0
        self.since_chunk_check = 0


def _estimate_required_bytes(ds, target, archive_root=None):
    """Estimate allocated disk bytes (including block rounding & new directory blocks) that will be
    written to `target` for dataset `ds`."""
    if target["kind"] == "ssh_tar":
        expected = _expected_dataset_tar_map(ds)
        bs = DEFAULT_ALLOC_BLOCK_BYTES
        file_alloc = sum(_allocated_bytes(sz, bs) for sz in expected.values())
        # Count `<rid>` plus every distinct subdirectory level unpacked under `<remote_dir>/<rid>`.
        dirs = {""}
        for rel in expected:
            parts = rel.split("/")[:-1]
            cur = ""
            for part in parts:
                cur = f"{cur}/{part}" if cur else part
                dirs.add(cur)
        return file_alloc + len(dirs) * bs
    if target["kind"] == "directory" and target["layout"] == "dataset_tar":
        expected = _expected_dataset_tar_map(ds)
        bs = _target_block_size(target)
        dst_root = Path(target["path"]) / ds.rid
        needed = 0
        rels_to_write = []
        for rel, sz in expected.items():
            p = dst_root / rel
            try:
                if p.is_file() and not p.is_symlink() and p.stat().st_size == sz:
                    continue
            except OSError:
                pass
            needed += _allocated_bytes(sz, bs)
            rels_to_write.append(rel)
        if rels_to_write:
            needed += _count_missing_dirs(dst_root, rels_to_write) * bs
        return needed
    if target["kind"] == "directory" and target["layout"] == "archive_frames":
        bs = _target_block_size(target)
        dst_base = Path(target["path"])
        dst_frames = dst_base / "frames"
        needed = 0
        rels_to_write = []
        for name, (entry, files) in ds.frames.items():
            folder = dst_frames / name
            for f in files:
                p = folder / f["file"]
                try:
                    if p.is_file() and not p.is_symlink() and p.stat().st_size == f["bytes"]:
                        continue
                except OSError:
                    pass
                needed += _allocated_bytes(int(f["bytes"]), bs)
                rels_to_write.append(f"frames/{name}/{f['file']}")
            dst_fj = folder / "frame.json"
            try:
                has_fj = dst_fj.is_file() and not dst_fj.is_symlink() and dst_fj.stat().st_size > 0
            except OSError:
                has_fj = False
            if not has_fj:
                src_fj = Path(archive_root) / "frames" / name / "frame.json" if archive_root else None
                try:
                    if src_fj is not None and src_fj.is_file():
                        fj_len = src_fj.stat().st_size
                    else:
                        listed = json.loads(json.dumps(entry))
                        for f in files:
                            listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
                        fj_len = len((json.dumps({"dataset": ds.rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
                except OSError:
                    fj_len = bs
                needed += _allocated_bytes(fj_len, bs)
                rels_to_write.append(f"frames/{name}/frame.json")
        frames_txt_len = len(("\n".join(ds.frames.keys()) + "\n").encode("utf-8"))
        dst_ftxt = dst_base / "datasets" / ds.rid / "frames.txt"
        try:
            has_ftxt = dst_ftxt.is_file() and not dst_ftxt.is_symlink() and dst_ftxt.stat().st_size == frames_txt_len
        except OSError:
            has_ftxt = False
        if not has_ftxt:
            needed += _allocated_bytes(frames_txt_len, bs)
            rels_to_write.append(f"datasets/{ds.rid}/frames.txt")
        if rels_to_write:
            needed += _count_missing_dirs(dst_base, rels_to_write) * bs
        return needed
    return _allocated_bytes(_expected_counts(ds)["data_bytes"])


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
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (result_id, target_id)
        )""")
        auto_cols = {row["name"] for row in db.execute("PRAGMA table_info(dataset_storage_auto_sync)").fetchall()}
        if "attempts" not in auto_cols:
            db.execute("ALTER TABLE dataset_storage_auto_sync ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        db.execute("""CREATE TABLE IF NOT EXISTS dataset_storage_reservations (
            job_id TEXT PRIMARY KEY,
            target_id TEXT NOT NULL,
            required_bytes INTEGER NOT NULL,
            created_at REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS dataset_storage_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS dataset_storage_pending_txns (
            staging_name TEXT PRIMARY KEY,
            target_id TEXT NOT NULL,
            result_id TEXT NOT NULL,
            job_id TEXT,
            actor TEXT NOT NULL DEFAULT 'admin',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            last_error TEXT
        )""")
        db.execute(
            "CREATE INDEX IF NOT EXISTS dataset_storage_pending_txns_by_target "
            "ON dataset_storage_pending_txns(target_id, created_at ASC)"
        )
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


def _record_storage_result(db_path, record, *, insert_op=True):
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
        if insert_op:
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

def _copy_stream(
    src,
    dst_path,
    expected_bytes,
    *,
    space_guard=None,
    created_files=None,
    replaced_files=None,
    backup_nonce=None,
):
    dst_path = Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_name(f".{dst_path.name}.tmp.{os.getpid()}")
    written = 0
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                if space_guard is not None:
                    space_guard.before_chunk(len(chunk))
                out.write(chunk)
                written += len(chunk)
                if space_guard is not None:
                    space_guard.note_chunk_written(len(chunk))
        if written != expected_bytes:
            raise StorageError(f"{dst_path.name}: 写入 {written} 字节，预期 {expected_bytes} 字节")
        existed = os.path.lexists(dst_path)
        if existed and replaced_files is not None and backup_nonce:
            bak = dst_path.with_name(f".{dst_path.name}.hg-bak.{backup_nonce}")
            os.replace(dst_path, bak)
            try:
                os.replace(tmp, dst_path)
            except BaseException:
                try:
                    os.replace(bak, dst_path)
                except OSError:
                    pass
                raise
            replaced_files.append((dst_path, bak))
        else:
            os.replace(tmp, dst_path)
            if not existed and created_files is not None:
                created_files.append(dst_path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_bytes_atomic(
    dst_path,
    data,
    *,
    space_guard=None,
    created_files=None,
    replaced_files=None,
    backup_nonce=None,
):
    _copy_stream(
        io.BytesIO(data),
        Path(dst_path),
        len(data),
        space_guard=space_guard,
        created_files=created_files,
        replaced_files=replaced_files,
        backup_nonce=backup_nonce,
    )


def _copy_file_atomic_simple(
    src_path,
    dst_path,
    *,
    space_guard=None,
    created_files=None,
    replaced_files=None,
    backup_nonce=None,
):
    sz = Path(src_path).stat().st_size
    with open(src_path, "rb") as src:
        _copy_stream(
            src,
            Path(dst_path),
            sz,
            space_guard=space_guard,
            created_files=created_files,
            replaced_files=replaced_files,
            backup_nonce=backup_nonce,
        )


def _commit_replaced_backups(replaced_files):
    """Delete per-run backup files only after verification and final space check pass."""
    for _, bak in reversed(replaced_files or ()):
        try:
            Path(bak).unlink(missing_ok=True)
        except OSError:
            pass


def _rollback_created_paths(created_files, created_dirs, replaced_files=None):
    """Best-effort rollback of a failed transfer: restore overwritten original files from their
    per-run backups (atomically reclaiming replacement bytes), remove newly created files, and
    remove newly created empty directories."""
    for dst, bak in reversed(replaced_files or ()):
        try:
            if os.path.lexists(bak):
                os.replace(bak, dst)
        except OSError:
            pass
    for p in reversed(created_files or ()):
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass
    for d in reversed(created_dirs or ()):
        try:
            Path(d).rmdir()
        except OSError:
            pass


def _mkdir_tracked(path, created_dirs):
    p = Path(path)
    missing = []
    cur = p
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for d in reversed(missing):
        d.mkdir(exist_ok=True)
        created_dirs.append(d)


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


def _sync_directory_dataset_tar(ds, target, *, space_guard=None):
    """Copy full dataset version into `<target.path>/<rid>/` matching dataset_download layout and verify."""
    expected = _expected_dataset_tar_map(ds)
    dst_root = Path(target["path"]) / ds.rid
    created_files = []
    created_dirs = []
    replaced_files = []
    backup_nonce = secrets.token_hex(6)
    try:
        _mkdir_tracked(dst_root, created_dirs)
        dm_path = dst_root / "dataset-manifest.json"
        if space_guard is not None:
            space_guard.before_write(len(ds.manifest))
        _write_bytes_atomic(
            dm_path, ds.manifest, space_guard=space_guard,
            created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
        )
        if space_guard is not None:
            space_guard.note_written(len(ds.manifest))
        for idx, (name, (entry, files)) in enumerate(ds.frames.items(), 1):
            folder = dst_root / name
            _mkdir_tracked(folder, created_dirs)
            listed = json.loads(json.dumps(entry))
            for f in files:
                listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
                dst_file = folder / f["file"]
                if dst_file.is_file() and not dst_file.is_symlink() and dst_file.stat().st_size == f["bytes"]:
                    continue
                _mkdir_tracked(dst_file.parent, created_dirs)
                if space_guard is not None:
                    space_guard.before_write(f["bytes"])
                with ds.open(f) as stream:
                    _copy_stream(
                        stream, dst_file, f["bytes"], space_guard=space_guard,
                        created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
                    )
                if space_guard is not None:
                    space_guard.note_written(f["bytes"])
            fj_text = json.dumps({"dataset": ds.rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n"
            fj_bytes = fj_text.encode("utf-8")
            fj_path = folder / "frame.json"
            if space_guard is not None:
                space_guard.before_write(len(fj_bytes))
            _write_bytes_atomic(
                fj_path, fj_bytes, space_guard=space_guard,
                created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
            )
            if space_guard is not None:
                space_guard.note_written(len(fj_bytes))
            if idx % 50 == 0 or idx == len(ds.frames):
                print(f"[{idx}/{len(ds.frames)}] 已同步 {name}", flush=True)

        # Independent per-file verification pass: match every manifest path & size, record extras without failing.
        actual = {}
        for root_dir, _, filenames in os.walk(dst_root):
            for fn in filenames:
                p = Path(root_dir) / fn
                if p.name.startswith(".") and (".tmp." in p.name or ".hg-bak." in p.name):
                    continue
                if p.is_symlink() or not p.is_file():
                    continue
                rel = p.relative_to(dst_root).as_posix()
                actual[rel] = p.stat().st_size
        res = _compare_manifest_files(expected, actual)
        if not res["verified"]:
            _rollback_created_paths(created_files, created_dirs, replaced_files)
            return res
        if space_guard is not None:
            check_target_space(target, 0)
        _commit_replaced_backups(replaced_files)
        return res
    except TargetSpaceError:
        _rollback_created_paths(created_files, created_dirs, replaced_files)
        raise
    except OSError as exc:
        if _is_space_oserror(exc):
            _rollback_created_paths(created_files, created_dirs, replaced_files)
            rem = space_guard.remaining_bytes if space_guard is not None else 0
            raise _target_space_error_from_oserror(target, exc, rem) from exc
        _rollback_created_paths(created_files, created_dirs, replaced_files)
        raise
    except BaseException:
        _rollback_created_paths(created_files, created_dirs, replaced_files)
        raise


def _sync_directory_archive_frames(ds, target, archive_root, *, space_guard=None):
    """Copy frames into `<target.path>/frames/<frame>/` + `<target.path>/datasets/<rid>/frames.txt` and verify."""
    counts = _expected_counts(ds)
    dst_base = Path(target["path"])
    dst_frames = dst_base / "frames"
    created_files = []
    created_dirs = []
    replaced_files = []
    backup_nonce = secrets.token_hex(6)
    try:
        _mkdir_tracked(dst_frames, created_dirs)
        for idx, (name, (entry, files)) in enumerate(ds.frames.items(), 1):
            folder = dst_frames / name
            _mkdir_tracked(folder, created_dirs)
            listed = json.loads(json.dumps(entry))
            for f in files:
                listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
                dst_file = folder / f["file"]
                if dst_file.is_file() and not dst_file.is_symlink() and dst_file.stat().st_size == f["bytes"]:
                    continue
                _mkdir_tracked(dst_file.parent, created_dirs)
                if space_guard is not None:
                    space_guard.before_write(f["bytes"])
                with ds.open(f) as stream:
                    _copy_stream(
                        stream, dst_file, f["bytes"], space_guard=space_guard,
                        created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
                    )
                if space_guard is not None:
                    space_guard.note_written(f["bytes"])
            # Preserve original archive frame.json if present; if already moved off center, keep valid destination frame.json.
            src_fj = Path(archive_root) / "frames" / name / "frame.json" if archive_root else None
            dst_fj = folder / "frame.json"
            if src_fj is not None and src_fj.is_file():
                fj_sz = src_fj.stat().st_size
                if space_guard is not None:
                    space_guard.before_write(fj_sz)
                _copy_file_atomic_simple(
                    src_fj, dst_fj, space_guard=space_guard,
                    created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
                )
                if space_guard is not None:
                    space_guard.note_written(fj_sz)
            elif not (dst_fj.is_file() and not dst_fj.is_symlink() and dst_fj.stat().st_size > 0):
                fj_bytes = (
                    json.dumps({"dataset": ds.rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n"
                ).encode("utf-8")
                if space_guard is not None:
                    space_guard.before_write(len(fj_bytes))
                _write_bytes_atomic(
                    dst_fj, fj_bytes, space_guard=space_guard,
                    created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
                )
                if space_guard is not None:
                    space_guard.note_written(len(fj_bytes))
            if idx % 50 == 0 or idx == len(ds.frames):
                print(f"[{idx}/{len(ds.frames)}] 已写入 {name}", flush=True)

        ds_dir = dst_base / "datasets" / ds.rid
        _mkdir_tracked(ds_dir, created_dirs)
        ftxt_path = ds_dir / "frames.txt"
        ftxt_bytes = ("\n".join(ds.frames.keys()) + "\n").encode("utf-8")
        if space_guard is not None:
            space_guard.before_write(len(ftxt_bytes))
        _write_bytes_atomic(
            ftxt_path, ftxt_bytes, space_guard=space_guard,
            created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
        )
        if space_guard is not None:
            space_guard.note_written(len(ftxt_bytes))
        if archive_root:
            src_readme = Path(archive_root) / "frames" / "README.md"
            dst_readme = dst_base / "README.md"
            if src_readme.is_file() and not dst_readme.exists():
                if space_guard is not None:
                    space_guard.before_write(src_readme.stat().st_size)
                _copy_file_atomic_simple(
                    src_readme, dst_readme, space_guard=space_guard,
                    created_files=created_files, replaced_files=replaced_files, backup_nonce=backup_nonce,
                )
                if space_guard is not None:
                    space_guard.note_written(src_readme.stat().st_size)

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
        res = {
            "expected_files": counts["archive_frame_files"],
            "actual_files": actual_files,
            "expected_bytes": counts["data_bytes"],
            "actual_bytes": actual_bytes,
            "verified": verified,
        }
        if not verified:
            _rollback_created_paths(created_files, created_dirs, replaced_files)
            return res
        if space_guard is not None:
            check_target_space(target, 0)
        _commit_replaced_backups(replaced_files)
        return res
    except TargetSpaceError:
        _rollback_created_paths(created_files, created_dirs, replaced_files)
        raise
    except OSError as exc:
        if _is_space_oserror(exc):
            _rollback_created_paths(created_files, created_dirs, replaced_files)
            rem = space_guard.remaining_bytes if space_guard is not None else 0
            raise _target_space_error_from_oserror(target, exc, rem) from exc
        _rollback_created_paths(created_files, created_dirs, replaced_files)
        raise
    except BaseException:
        _rollback_created_paths(created_files, created_dirs, replaced_files)
        raise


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


def _disk_component_for_list(all_targets, target):
    """Return sorted target IDs sharing the same physical disk as `target` via transitive closure
    of identical `disk_group` and identical directory `st_dev`."""
    items = list(all_targets)
    by_id = {t["id"]: t for t in items}
    if target["id"] not in by_id:
        by_id[target["id"]] = target
        items.append(target)

    dev_by_id = {}
    for t in items:
        if t.get("kind") == "directory":
            try:
                dev_by_id[t["id"]] = os.stat(t["path"]).st_dev
            except OSError:
                dev_by_id[t["id"]] = None
        else:
            dev_by_id[t["id"]] = None

    visited = {target["id"]}
    frontier = [target["id"]]
    while frontier:
        cur_id = frontier.pop()
        cur = by_id[cur_id]
        cur_dg = cur.get("disk_group")
        cur_dev = dev_by_id.get(cur_id)
        for other in items:
            oid = other["id"]
            if oid in visited:
                continue
            same_dg = bool(cur_dg and other.get("disk_group") == cur_dg)
            same_dev = (cur_dev is not None and dev_by_id.get(oid) == cur_dev)
            if same_dg or same_dev:
                visited.add(oid)
                frontier.append(oid)
    return sorted(visited)


def _record_pending_ssh_txn(db_path, staging_name, target_id, result_id, job_id, actor="admin"):
    if not db_path:
        return
    now = time.time()
    with _db_tx(db_path, write=True) as db:
        db.execute(
            """INSERT INTO dataset_storage_pending_txns
               (staging_name, target_id, result_id, job_id, actor, created_at, updated_at, last_error)
               VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
               ON CONFLICT(staging_name) DO UPDATE SET
                   target_id=excluded.target_id, result_id=excluded.result_id,
                   job_id=excluded.job_id, actor=excluded.actor, updated_at=excluded.updated_at""",
            (staging_name, target_id, result_id, job_id, actor or "admin", now, now),
        )


def _touch_pending_ssh_txn(db_path, staging_name, last_error):
    if not db_path:
        return
    try:
        with _db_tx(db_path, write=True) as db:
            db.execute(
                "UPDATE dataset_storage_pending_txns SET updated_at=?, last_error=? WHERE staging_name=?",
                (time.time(), str(last_error or "")[:500], staging_name),
            )
    except sqlite3.Error:
        pass


def _clear_pending_ssh_txn(db_path, staging_name):
    if not db_path:
        return
    try:
        with _db_tx(db_path, write=True) as db:
            db.execute("DELETE FROM dataset_storage_pending_txns WHERE staging_name=?", (staging_name,))
    except sqlite3.Error:
        pass


def _list_pending_ssh_txns(db_path, target_ids=None):
    if not db_path:
        return []
    try:
        with _db_tx(db_path, write=False) as db:
            if target_ids is None:
                rows = db.execute(
                    "SELECT * FROM dataset_storage_pending_txns ORDER BY created_at ASC"
                ).fetchall()
            else:
                tids = [t for t in target_ids if t]
                if not tids:
                    return []
                ph = ",".join("?" for _ in tids)
                rows = db.execute(
                    f"SELECT * FROM dataset_storage_pending_txns WHERE target_id IN ({ph}) ORDER BY created_at ASC",
                    tuple(tids),
                ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def _has_pending_ssh_txn_for_job(db_path, job_id):
    if not db_path or not job_id:
        return False
    try:
        with _db_tx(db_path, write=False) as db:
            row = db.execute(
                "SELECT 1 FROM dataset_storage_pending_txns WHERE job_id=? LIMIT 1",
                (job_id,),
            ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _active_queue_job_ids(jobs_dir):
    """Best-effort read-only lookup of currently active job IDs from `<jobs_dir>/.queue.sqlite3`."""
    if not jobs_dir:
        return set()
    qpath = os.path.join(str(jobs_dir), ".queue.sqlite3")
    if not os.path.isfile(qpath):
        return set()
    try:
        conn = sqlite3.connect(f"file:{qpath}?mode=ro", uri=True, timeout=5)
        try:
            ph = ",".join("?" for _ in ACTIVE_STATES)
            rows = conn.execute(
                f"SELECT job_id FROM jobs WHERE state IN ({ph})",
                tuple(ACTIVE_STATES),
            ).fetchall()
            return {r[0] for r in rows if r and r[0]}
        finally:
            conn.close()
    except sqlite3.Error:
        return set()


def _recover_pending_ssh_txns(db_path, targets_by_id, target_ids, *, active_job_ids=(), exclude_job_id=None):
    """Roll back any unresolved remote SSH transactions on `target_ids` whose owning job is no
    longer active. Returns `(recovered_count, failed_rows)`. Caller must guarantee volume mutual
    exclusion (either scheduler `storage-write` lock or center `_space_lock` with no active writer)."""
    rows = _list_pending_ssh_txns(db_path, target_ids)
    if not rows:
        return 0, []
    active_set = set(active_job_ids or ())
    if exclude_job_id:
        active_set.add(exclude_job_id)
    recovered = 0
    failed = []
    for row in rows:
        owner_jid = row.get("job_id")
        if owner_jid and owner_jid in active_set:
            continue
        tid = row["target_id"]
        t = targets_by_id.get(tid)
        if t is None or t.get("kind") != "ssh_tar":
            continue
        ok = _rollback_ssh_txn(row["staging_name"], row["result_id"], t)
        if ok:
            _clear_pending_ssh_txn(db_path, row["staging_name"])
            recovered += 1
            try:
                with _db_tx(db_path, write=True) as db:
                    db.execute(
                        "UPDATE dataset_storage_locations SET status='failed', "
                        "error='已自动回滚未确认的远端暂存事务，可重新同步', updated_at=? "
                        "WHERE result_id=? AND target_id=? AND status='recovery_pending'",
                        (time.time(), row["result_id"], tid),
                    )
            except sqlite3.Error:
                pass
        else:
            _touch_pending_ssh_txn(db_path, row["staging_name"], "恢复回滚时仍无法连接远端目标")
            failed.append(row)
    return recovered, failed


def _cleanup_ssh_staging_dir(staging_name, target):
    """Best-effort removal of an exclusive remote staging directory after an aborted/failed transfer.
    Retries briefly so remote `tar` has time to release file handles (especially on Windows).
    Returns True if removal/absence was confirmed, False if all retries failed."""
    for attempt in range(3):
        try:
            _delete_ssh_tar(staging_name, target)
            return True
        except (StorageError, OSError, ValueError):
            if attempt < 2:
                time.sleep(0.3)
    return False


def _prepare_ssh_staging_dir(staging_name, target):
    """Create `<remote_dir>/<staging_name>` on Windows PowerShell targets before streaming tar."""
    clean_stg = _safe_version_dirname(staging_name)
    ssh_cmd = _ssh_base_cmd(target)
    remote_dir = target["remote_dir"]
    win_base = remote_dir.replace("/", "\\").rstrip("\\")
    if re.fullmatch(r"[A-Za-z]:", win_base):
        win_base += "\\"
    win_base = win_base.replace("'", "''")
    ps_stg = clean_stg.replace("'", "''")
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        f"$base = (Resolve-Path -LiteralPath '{win_base}').ProviderPath.TrimEnd('\\'); "
        f"$stg = Join-Path $base '{ps_stg}'; "
        "New-Item -ItemType Directory -Path $stg -Force | Out-Null"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    mk_cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
    proc = subprocess.run([*ssh_cmd, mk_cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = _format_stdio_tail((proc.stderr or "").encode(), (proc.stdout or "").encode())
        detail = f"退出码 {proc.returncode}" + (f"；stderr：{tail}" if tail else "")
        raise StorageError(f"远端创建暂存目录失败（{detail}）")


def _safe_rel_path(rel):
    """Validate a clean POSIX relative path inside a version directory (no traversal/separators/control chars)."""
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel or "\r" in rel or "\n" in rel:
        return None
    if rel.startswith("/") or rel.endswith("/"):
        return None
    parts = rel.split("/")
    for seg in parts:
        if not seg or seg in (".", "..") or ":" in seg:
            return None
    return rel


def _parse_txn_json_line(stdout, prefix):
    """Extract `<prefix>{...}` JSON emitted by remote SSH transaction helpers."""
    for line in reversed((stdout or "").splitlines()):
        text = line.strip()
        if text.startswith(prefix):
            try:
                doc = json.loads(text[len(prefix):])
            except ValueError:
                return None
            if not isinstance(doc, dict):
                return None
            def _norm_list(val):
                if isinstance(val, str):
                    val = [val]
                return [p for p in (val or []) if _safe_rel_path(p)]
            return {
                "state": str(doc.get("state") or ""),
                "rid": str(doc.get("rid") or ""),
                "created_root": bool(doc.get("created_root")),
                "created_files": _norm_list(doc.get("created_files")),
                "created_dirs": _norm_list(doc.get("created_dirs")),
                "replaced_files": _norm_list(doc.get("replaced_files")),
            }
    return None


def _list_ssh_dir_inventory(remote_dir, sub_segments, target):
    """List every regular file (size<TAB>rel_path) under `<remote_dir>/<sub_segments...>` over SSH."""
    clean_segs = [_safe_version_dirname(seg) for seg in sub_segments]
    ssh_cmd = _ssh_base_cmd(target)
    if target["verify_shell"] == "powershell":
        win_base = remote_dir.replace("/", "\\").rstrip("\\")
        if re.fullmatch(r"[A-Za-z]:", win_base):
            win_base += "\\"
        win_dir = (win_base.rstrip("\\") + "\\" + "\\".join(clean_segs)).replace("'", "''")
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
        remote_target = remote_dir.rstrip("/") + "/" + "/".join(clean_segs)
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
    check = subprocess.run([*ssh_cmd, verify_cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if check.returncode != 0:
        tail = _format_stdio_tail((check.stderr or "").encode(), (check.stdout or "").encode())
        detail = f"退出码 {check.returncode}" + (f"；stderr：{tail}" if tail else "")
        raise StorageError(f"远端核对失败（{detail}）")
    return _parse_remote_inventory(check.stdout)


def _read_ssh_txn_state(staging_name, target):
    """Query durable remote `<remote_dir>/<staging_name>/txn.json` so a lost SSH promote receipt
    can still be verified and either finalized or cleanly rolled back."""
    clean_stg = _safe_version_dirname(staging_name)
    ssh_cmd = _ssh_base_cmd(target)
    remote_dir = target["remote_dir"]
    if target["verify_shell"] == "powershell":
        win_base = remote_dir.replace("/", "\\").rstrip("\\")
        if re.fullmatch(r"[A-Za-z]:", win_base):
            win_base += "\\"
        win_base = win_base.replace("'", "''")
        ps_stg = clean_stg.replace("'", "''")
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"$base = (Resolve-Path -LiteralPath '{win_base}').ProviderPath.TrimEnd('\\'); "
            f"$txn = Join-Path (Join-Path $base '{ps_stg}') 'txn.json'; "
            "if (-not (Test-Path -LiteralPath $txn -PathType Leaf)) { [Console]::Out.WriteLine('HG_TXN_ABSENT'); exit 0 } "
            "$raw = [System.IO.File]::ReadAllText($txn, [System.Text.Encoding]::UTF8).Trim(); "
            "[Console]::Out.WriteLine('HG_TXN_JSON:' + $raw)"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
    else:
        py_read = (
            "import os, sys\n"
            "base = os.path.realpath(sys.argv[1])\n"
            "txn = os.path.join(base, sys.argv[2], 'txn.json')\n"
            "if not os.path.isfile(txn) or os.path.islink(txn):\n"
            "    print('HG_TXN_ABSENT', flush=True)\n"
            "    sys.exit(0)\n"
            "with open(txn, encoding='utf-8') as fh:\n"
            "    print('HG_TXN_JSON:' + fh.read().strip(), flush=True)\n"
        )
        cmd = f"python3 -c {shlex.quote(py_read)} {shlex.quote(remote_dir)} {shlex.quote(clean_stg)}"
    for attempt in range(3):
        try:
            proc = subprocess.run([*ssh_cmd, cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if proc.returncode == 0:
                if "HG_TXN_ABSENT" in (proc.stdout or ""):
                    return {"state": "absent"}
                parsed = _parse_txn_json_line(proc.stdout, "HG_TXN_JSON:")
                if parsed is not None:
                    return parsed
        except OSError:
            pass
        if attempt < 2:
            time.sleep(0.3)
    return None


def _rollback_ssh_txn(staging_name, rid, target):
    """Idempotent remote rollback driven directly by `<remote_dir>/<staging_name>/txn.json`:
    restores any overwritten pre-existing files from `<staging_name>/backup/`, removes newly
    created files and empty dirs (or removes `<rid>` if created by this run), and deletes
    `<staging_name>`."""
    clean_stg = _safe_version_dirname(staging_name)
    clean_rid = _safe_version_dirname(rid)
    ssh_cmd = _ssh_base_cmd(target)
    remote_dir = target["remote_dir"]
    if target["verify_shell"] == "powershell":
        win_base = remote_dir.replace("/", "\\").rstrip("\\")
        if re.fullmatch(r"[A-Za-z]:", win_base):
            win_base += "\\"
        win_base = win_base.replace("'", "''")
        ps_stg = clean_stg.replace("'", "''")
        ps_rid = clean_rid.replace("'", "''")
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"$base = (Resolve-Path -LiteralPath '{win_base}').ProviderPath.TrimEnd('\\'); "
            f"$stg = Join-Path $base '{ps_stg}'; "
            f"$dst = Join-Path $base '{ps_rid}'; "
            "if (-not (Test-Path -LiteralPath $stg)) { exit 0 } "
            "$si = Get-Item -LiteralPath $stg -Force; "
            "if ($si.Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 1 } "
            "$txn = Join-Path $stg 'txn.json'; "
            "$bakRoot = Join-Path $stg 'backup'; "
            "if (Test-Path -LiteralPath $txn -PathType Leaf) { "
            "  $doc = [System.IO.File]::ReadAllText($txn, [System.Text.Encoding]::UTF8) | ConvertFrom-Json; "
            "  if ($doc.created_root) { "
            f"    $stgSrc = Join-Path $stg '{ps_rid}'; "
            "    if ((-not (Test-Path -LiteralPath $stgSrc)) -and (Test-Path -LiteralPath $dst)) { "
            "      $di = Get-Item -LiteralPath $dst -Force; "
            "      if (-not ($di.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $di.PSIsContainer) { "
            "        Remove-Item -LiteralPath $dst -Recurse -Force "
            "      } "
            "    } "
            "  } elseif (Test-Path -LiteralPath $dst) { "
            "    $di = Get-Item -LiteralPath $dst -Force; "
            "    if (-not ($di.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $di.PSIsContainer) { "
            "      $dstFull = (Resolve-Path -LiteralPath $dst).ProviderPath.TrimEnd('\\'); "
            "      $rep = @($doc.replaced_files); "
            "      for ($i = $rep.Count - 1; $i -ge 0; $i--) { "
            "        $rel = [string]$rep[$i]; if (-not $rel) { continue } "
            "        $bp = Join-Path $bakRoot ($rel.Replace('/', '\\')); "
            "        $fp = Join-Path $dstFull ($rel.Replace('/', '\\')); "
            "        if (Test-Path -LiteralPath $bp -PathType Leaf) { "
            "          $par = Split-Path -Path $fp -Parent; "
            "          if (-not (Test-Path -LiteralPath $par)) { New-Item -ItemType Directory -Path $par -Force | Out-Null } "
            "          Move-Item -LiteralPath $bp -Destination $fp -Force "
            "        } "
            "      } "
            "      $files = @($doc.created_files); "
            "      for ($i = $files.Count - 1; $i -ge 0; $i--) { "
            "        $rel = [string]$files[$i]; if (-not $rel) { continue } "
            "        $fp = Join-Path $dstFull ($rel.Replace('/', '\\')); "
            "        if (Test-Path -LiteralPath $fp -PathType Leaf) { "
            "          $fi = Get-Item -LiteralPath $fp -Force; "
            "          if (-not ($fi.Attributes -band [IO.FileAttributes]::ReparsePoint)) { "
            "            try { Remove-Item -LiteralPath $fp -Force } catch {} "
            "          } "
            "        } "
            "      } "
            "      $dirs = @($doc.created_dirs); "
            "      for ($i = $dirs.Count - 1; $i -ge 0; $i--) { "
            "        $rel = [string]$dirs[$i]; if (-not $rel) { continue } "
            "        $dp = Join-Path $dstFull ($rel.Replace('/', '\\')); "
            "        if (Test-Path -LiteralPath $dp -PathType Container) { "
            "          $dd = Get-Item -LiteralPath $dp -Force; "
            "          if (-not ($dd.Attributes -band [IO.FileAttributes]::ReparsePoint)) { "
            "            if (@(Get-ChildItem -LiteralPath $dp -Force).Count -eq 0) { "
            "              try { Remove-Item -LiteralPath $dp -Force } catch {} "
            "            } "
            "          } "
            "        } "
            "      } "
            "    } "
            "  } "
            "} "
            "Remove-Item -LiteralPath $stg -Recurse -Force"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        rb_cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
    else:
        py_rollback = (
            "import json, os, shutil, stat, sys\n"
            "base = os.path.realpath(sys.argv[1])\n"
            "stg = os.path.join(base, sys.argv[2])\n"
            "dst = os.path.join(base, sys.argv[3])\n"
            "if not os.path.lexists(stg): sys.exit(0)\n"
            "sst = os.lstat(stg)\n"
            "if stat.S_ISLNK(sst.st_mode) or not stat.S_ISDIR(sst.st_mode): sys.exit(1)\n"
            "txn = os.path.join(stg, 'txn.json')\n"
            "bak_root = os.path.join(stg, 'backup')\n"
            "if os.path.isfile(txn) and not os.path.islink(txn):\n"
            "    with open(txn, encoding='utf-8') as fh:\n"
            "        doc = json.load(fh)\n"
            "    if doc.get('created_root'):\n"
            "        stg_src = os.path.join(stg, sys.argv[3])\n"
            "        if (not os.path.lexists(stg_src)) and os.path.lexists(dst):\n"
            "            dst_st = os.lstat(dst)\n"
            "            if not stat.S_ISLNK(dst_st.st_mode) and stat.S_ISDIR(dst_st.st_mode) and os.path.dirname(os.path.realpath(dst)) == base:\n"
            "                shutil.rmtree(dst)\n"
            "    elif os.path.lexists(dst):\n"
            "        dst_st = os.lstat(dst)\n"
            "        if not stat.S_ISLNK(dst_st.st_mode) and stat.S_ISDIR(dst_st.st_mode) and os.path.dirname(os.path.realpath(dst)) == base:\n"
            "            dst_real = os.path.realpath(dst)\n"
            "            def safe_join(root, rel):\n"
            "                parts = rel.split('/')\n"
            "                if not parts or any(p in ('', '.', '..') or '\\\\' in p for p in parts): return None\n"
            "                p = os.path.join(root, *parts)\n"
            "                par = os.path.realpath(os.path.dirname(p))\n"
            "                if par != root and not par.startswith(root + os.sep): return None\n"
            "                return p\n"
            "            for rel in reversed(doc.get('replaced_files') or []):\n"
            "                bp = safe_join(bak_root, rel) if os.path.isdir(bak_root) else None\n"
            "                fp = safe_join(dst_real, rel)\n"
            "                if bp and fp and os.path.isfile(bp) and not os.path.islink(bp):\n"
            "                    os.makedirs(os.path.dirname(fp), exist_ok=True)\n"
            "                    os.replace(bp, fp)\n"
            "            for rel in reversed(doc.get('created_files') or []):\n"
            "                fp = safe_join(dst_real, rel)\n"
            "                if not fp: continue\n"
            "                try:\n"
            "                    fst = os.lstat(fp)\n"
            "                    if stat.S_ISREG(fst.st_mode) and not stat.S_ISLNK(fst.st_mode):\n"
            "                        os.unlink(fp)\n"
            "                except OSError:\n"
            "                    pass\n"
            "            for rel in reversed(doc.get('created_dirs') or []):\n"
            "                dp = safe_join(dst_real, rel)\n"
            "                if not dp: continue\n"
            "                try:\n"
            "                    dd = os.lstat(dp)\n"
            "                    if stat.S_ISDIR(dd.st_mode) and not stat.S_ISLNK(dd.st_mode):\n"
            "                        os.rmdir(dp)\n"
            "                except OSError:\n"
            "                    pass\n"
            "shutil.rmtree(stg)\n"
        )
        rb_cmd = (
            f"python3 -c {shlex.quote(py_rollback)} "
            f"{shlex.quote(remote_dir)} {shlex.quote(clean_stg)} {shlex.quote(clean_rid)}"
        )
    for attempt in range(3):
        try:
            proc = subprocess.run([*ssh_cmd, rb_cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if proc.returncode == 0:
                return True
        except OSError:
            pass
        if attempt < 2:
            time.sleep(0.3)
    return False


def _promote_ssh_staging_dir(staging_name, rid, target, *, required_bytes=0):
    """Move verified staged files from `<remote_dir>/<staging_name>/<rid>` into `<remote_dir>/<rid>`,
    backing up any overwritten pre-existing files into `<staging_name>/backup/` and recording the
    durable transaction journal `<staging_name>/txn.json`. Does NOT delete `<staging_name>` yet so
    rollback remains possible even if the SSH response is lost or final space check fails."""
    clean_stg = _safe_version_dirname(staging_name)
    clean_rid = _safe_version_dirname(rid)
    ssh_cmd = _ssh_base_cmd(target)
    remote_dir = target["remote_dir"]
    if target["verify_shell"] == "powershell":
        win_base = remote_dir.replace("/", "\\").rstrip("\\")
        if re.fullmatch(r"[A-Za-z]:", win_base):
            win_base += "\\"
        win_base = win_base.replace("'", "''")
        ps_stg = clean_stg.replace("'", "''")
        ps_rid = clean_rid.replace("'", "''")
        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$utf8 = New-Object System.Text.UTF8Encoding($false); "
            f"$base = (Resolve-Path -LiteralPath '{win_base}').ProviderPath.TrimEnd('\\'); "
            f"$stg = Join-Path $base '{ps_stg}'; "
            f"$src = Join-Path $stg '{ps_rid}'; "
            f"$dst = Join-Path $base '{ps_rid}'; "
            "$txn = Join-Path $stg 'txn.json'; "
            "$txnTmp = Join-Path $stg 'txn.json.tmp'; "
            "$bakRoot = Join-Path $stg 'backup'; "
            "if (-not (Test-Path -LiteralPath $src -PathType Container)) { throw 'staged version dir missing' } "
            "$createdRoot = $false; "
            "$createdFiles = New-Object System.Collections.Generic.List[string]; "
            "$createdDirs = New-Object System.Collections.Generic.List[string]; "
            "$replacedFiles = New-Object System.Collections.Generic.List[string]; "
            "function Write-Txn([string]$st) { "
            "  $obj = @{ schema = 'hgamey/ssh-sync-txn@1'; rid = '" + ps_rid + "'; state = $st; "
            "    created_root = $createdRoot; created_files = $createdFiles.ToArray(); "
            "    created_dirs = $createdDirs.ToArray(); replaced_files = $replacedFiles.ToArray() }; "
            "  $txt = $obj | ConvertTo-Json -Compress -Depth 4; "
            "  [System.IO.File]::WriteAllText($txnTmp, $txt, $utf8); "
            "  Move-Item -LiteralPath $txnTmp -Destination $txn -Force; "
            "  return $txt "
            "} "
            "try { "
            "  if (-not (Test-Path -LiteralPath $dst)) { "
            "    $createdRoot = $true; "
            "    $null = Write-Txn 'creating_root'; "
            "    Move-Item -LiteralPath $src -Destination $dst; "
            "    $payload = Write-Txn 'promoted' "
            "  } else { "
            "    $di = Get-Item -LiteralPath $dst -Force; "
            "    if ($di.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'refusing reparse point destination' } "
            "    if (-not $di.PSIsContainer) { throw 'destination is not a directory' } "
            "    $dstFull = (Resolve-Path -LiteralPath $dst).ProviderPath.TrimEnd('\\'); "
            "    $srcFull = (Resolve-Path -LiteralPath $src).ProviderPath.TrimEnd('\\'); "
            "    $seenDirs = New-Object 'System.Collections.Generic.HashSet[string]'; "
            "    $items = @(Get-ChildItem -LiteralPath $srcFull -Recurse -File -Force); "
            "    foreach ($it in $items) { "
            "      $relWin = $it.FullName.Substring($srcFull.Length + 1); "
            "      $relPosix = $relWin.Replace('\\', '/'); "
            "      $out = Join-Path $dstFull $relWin; "
            "      $par = Split-Path -Path $out -Parent; "
            "      $missing = New-Object System.Collections.Generic.List[string]; "
            "      $cur = $par; "
            "      while ($cur.Length -gt $dstFull.Length -and -not (Test-Path -LiteralPath $cur)) { "
            "        $missing.Add($cur); $cur = Split-Path -Path $cur -Parent "
            "      } "
            "      for ($i = $missing.Count - 1; $i -ge 0; $i--) { "
            "        $dRel = $missing[$i].Substring($dstFull.Length + 1).Replace('\\', '/'); "
            "        if ($seenDirs.Add($dRel)) { $createdDirs.Add($dRel) } "
            "      } "
            "      if (Test-Path -LiteralPath $out) { "
            "        $oi = Get-Item -LiteralPath $out -Force; "
            "        if (($oi.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $oi.PSIsContainer) { throw 'refusing non-file destination overwrite' } "
            "        $replacedFiles.Add($relPosix) "
            "      } else { $createdFiles.Add($relPosix) } "
            "    } "
            "    $null = Write-Txn 'promoting'; "
            "    foreach ($dRel in $createdDirs) { "
            "      New-Item -ItemType Directory -Path (Join-Path $dstFull ($dRel.Replace('/', '\\'))) -Force | Out-Null "
            "    } "
            "    foreach ($rel in $replacedFiles) { "
            "      $rw = $rel.Replace('/', '\\'); "
            "      $srcF = Join-Path $srcFull $rw; $dstF = Join-Path $dstFull $rw; $bakF = Join-Path $bakRoot $rw; "
            "      $bakPar = Split-Path -Path $bakF -Parent; "
            "      if (-not (Test-Path -LiteralPath $bakPar)) { New-Item -ItemType Directory -Path $bakPar -Force | Out-Null } "
            "      Move-Item -LiteralPath $dstF -Destination $bakF -Force; "
            "      Move-Item -LiteralPath $srcF -Destination $dstF -Force "
            "    } "
            "    foreach ($rel in $createdFiles) { "
            "      $rw = $rel.Replace('/', '\\'); "
            "      Move-Item -LiteralPath (Join-Path $srcFull $rw) -Destination (Join-Path $dstFull $rw) -Force "
            "    } "
            "    if (Test-Path -LiteralPath $src) { Remove-Item -LiteralPath $src -Recurse -Force } "
            "    $payload = Write-Txn 'promoted' "
            "  } "
            "} catch { "
            "  if ($createdRoot -and (-not (Test-Path -LiteralPath $src)) -and (Test-Path -LiteralPath $dst)) { "
            "    try { Remove-Item -LiteralPath $dst -Recurse -Force } catch {} "
            "  } elseif ((-not $createdRoot) -and (Test-Path -LiteralPath $dst)) { "
            "    for ($i = $replacedFiles.Count - 1; $i -ge 0; $i--) { "
            "      $rw = $replacedFiles[$i].Replace('/', '\\'); "
            "      $bp = Join-Path $bakRoot $rw; $fp = Join-Path $dst $rw; "
            "      try { if (Test-Path -LiteralPath $bp -PathType Leaf) { Move-Item -LiteralPath $bp -Destination $fp -Force } } catch {} "
            "    } "
            "    for ($i = $createdFiles.Count - 1; $i -ge 0; $i--) { "
            "      $fp = Join-Path $dst ($createdFiles[$i].Replace('/', '\\')); "
            "      try { if (Test-Path -LiteralPath $fp -PathType Leaf) { Remove-Item -LiteralPath $fp -Force } } catch {} "
            "    } "
            "    for ($i = $createdDirs.Count - 1; $i -ge 0; $i--) { "
            "      $dp = Join-Path $dst ($createdDirs[$i].Replace('/', '\\')); "
            "      try { if ((Test-Path -LiteralPath $dp -PathType Container) -and @(Get-ChildItem -LiteralPath $dp -Force).Count -eq 0) { Remove-Item -LiteralPath $dp -Force } } catch {} "
            "    } "
            "  } "
            "  throw "
            "} "
            "[Console]::Out.WriteLine('HG_PROMOTE_JSON:' + $payload)"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        promote_cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
    else:
        py_promote = (
            "import json, os, shutil, stat, sys\n"
            "base = os.path.realpath(sys.argv[1])\n"
            "stg_name, rid = sys.argv[2], sys.argv[3]\n"
            "stg = os.path.join(base, stg_name)\n"
            "src = os.path.join(stg, rid)\n"
            "dst = os.path.join(base, rid)\n"
            "txn = os.path.join(stg, 'txn.json')\n"
            "txn_tmp = os.path.join(stg, 'txn.json.tmp')\n"
            "bak_root = os.path.join(stg, 'backup')\n"
            "if not os.path.isdir(src) or os.path.islink(src):\n"
            "    sys.exit('staged version dir missing')\n"
            "created_root = False\n"
            "created_files = []\n"
            "created_dirs = []\n"
            "replaced_files = []\n"
            "def write_txn(st):\n"
            "    payload = json.dumps({\n"
            "        'schema': 'hgamey/ssh-sync-txn@1', 'rid': rid, 'state': st,\n"
            "        'created_root': created_root, 'created_files': created_files,\n"
            "        'created_dirs': created_dirs, 'replaced_files': replaced_files,\n"
            "    }, separators=(',', ':'))\n"
            "    with open(txn_tmp, 'w', encoding='utf-8') as fh:\n"
            "        fh.write(payload)\n"
            "        fh.flush()\n"
            "        os.fsync(fh.fileno())\n"
            "    os.replace(txn_tmp, txn)\n"
            "    return payload\n"
            "try:\n"
            "    if not os.path.lexists(dst):\n"
            "        created_root = True\n"
            "        write_txn('creating_root')\n"
            "        os.rename(src, dst)\n"
            "        payload = write_txn('promoted')\n"
            "    else:\n"
            "        st = os.lstat(dst)\n"
            "        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):\n"
            "            sys.exit('destination version path is not a directory')\n"
            "        if os.path.dirname(os.path.realpath(dst)) != base:\n"
            "            sys.exit('destination escapes remote_dir')\n"
            "        seen_dirs = set()\n"
            "        for r, _, files in os.walk(src):\n"
            "            rel_r = os.path.relpath(r, src)\n"
            "            dst_r = dst if rel_r == '.' else os.path.join(dst, rel_r)\n"
            "            missing = []\n"
            "            cur = dst_r\n"
            "            while cur != dst and not os.path.lexists(cur):\n"
            "                missing.append(cur)\n"
            "                parent = os.path.dirname(cur)\n"
            "                if parent == cur:\n"
            "                    break\n"
            "                cur = parent\n"
            "            for d in reversed(missing):\n"
            "                d_rel = os.path.relpath(d, dst).replace(os.sep, '/')\n"
            "                if d_rel not in seen_dirs:\n"
            "                    seen_dirs.add(d_rel)\n"
            "                    created_dirs.append(d_rel)\n"
            "            for f in sorted(files):\n"
            "                dst_f = os.path.join(dst_r, f)\n"
            "                rel_f = os.path.relpath(dst_f, dst).replace(os.sep, '/')\n"
            "                if os.path.lexists(dst_f):\n"
            "                    fst = os.lstat(dst_f)\n"
            "                    if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):\n"
            "                        sys.exit('refusing non-file destination overwrite')\n"
            "                    replaced_files.append(rel_f)\n"
            "                else:\n"
            "                    created_files.append(rel_f)\n"
            "        write_txn('promoting')\n"
            "        for d_rel in created_dirs:\n"
            "            os.makedirs(os.path.join(dst, *d_rel.split('/')), exist_ok=True)\n"
            "        for rel_f in replaced_files:\n"
            "            parts = rel_f.split('/')\n"
            "            src_f = os.path.join(src, *parts)\n"
            "            dst_f = os.path.join(dst, *parts)\n"
            "            bak_f = os.path.join(bak_root, *parts)\n"
            "            os.makedirs(os.path.dirname(bak_f), exist_ok=True)\n"
            "            os.replace(dst_f, bak_f)\n"
            "            os.replace(src_f, dst_f)\n"
            "        for rel_f in created_files:\n"
            "            parts = rel_f.split('/')\n"
            "            os.replace(os.path.join(src, *parts), os.path.join(dst, *parts))\n"
            "        shutil.rmtree(src, ignore_errors=True)\n"
            "        payload = write_txn('promoted')\n"
            "except BaseException:\n"
            "    if created_root and (not os.path.lexists(src)) and os.path.isdir(dst) and not os.path.islink(dst):\n"
            "        shutil.rmtree(dst, ignore_errors=True)\n"
            "    elif not created_root:\n"
            "        for rel in reversed(replaced_files):\n"
            "            try:\n"
            "                bp = os.path.join(bak_root, *rel.split('/'))\n"
            "                fp = os.path.join(dst, *rel.split('/'))\n"
            "                if os.path.isfile(bp) and not os.path.islink(bp):\n"
            "                    os.replace(bp, fp)\n"
            "            except OSError:\n"
            "                pass\n"
            "        for rel in reversed(created_files):\n"
            "            try:\n"
            "                os.unlink(os.path.join(dst, *rel.split('/')))\n"
            "            except OSError:\n"
            "                pass\n"
            "        for rel in reversed(created_dirs):\n"
            "            try:\n"
            "                os.rmdir(os.path.join(dst, *rel.split('/')))\n"
            "            except OSError:\n"
            "                pass\n"
            "    raise\n"
            "print('HG_PROMOTE_JSON:' + payload, flush=True)\n"
        )
        promote_cmd = (
            f"python3 -c {shlex.quote(py_promote)} "
            f"{shlex.quote(remote_dir)} {shlex.quote(clean_stg)} {shlex.quote(clean_rid)}"
        )
    proc = subprocess.run([*ssh_cmd, promote_cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    promoted_info = _parse_txn_json_line(proc.stdout, "HG_PROMOTE_JSON:")
    if proc.returncode != 0:
        tail = _format_stdio_tail((proc.stderr or "").encode(), (proc.stdout or "").encode())
        if _is_remote_space_error_text(tail):
            return promoted_info, _target_space_error_from_remote_text(target, tail, required_bytes)
        detail = f"退出码 {proc.returncode}" + (f"；stderr：{tail}" if tail else "")
        return promoted_info, StorageError(f"远端提交暂存目录失败（{detail}）")
    if promoted_info is None:
        return None, StorageError("远端提交暂存目录成功但未返回回滚清单")
    return promoted_info, None


def _sync_ssh_tar(ds, target, *, initial_probe=None, db_path=None, job_id=None, actor="admin"):
    """Stream dataset tar over SSH into an exclusive per-run transaction dir under `remote_dir`,
    verify manifest & target free-space floor inside staging before promoting, persist a durable
    remote transaction journal + center pending-txn ledger until final confirmation, and roll
    back completely (including after interrupted first-time rename, lost SSH promote receipts,
    or prolonged disconnect via subsequent recovery) on any failure or space breach."""
    archive = dataset_download.Archive(ds, None)
    archive.check()
    expected = _expected_dataset_tar_map(ds)
    total_alloc = _estimate_required_bytes(ds, target)
    min_free = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
    ssh_cmd = _ssh_base_cmd(target)
    remote_dir = target["remote_dir"]
    staging_name = _safe_version_dirname(f".hg-stage-{secrets.token_hex(8)}")
    staged_dir_posix = remote_dir.rstrip("/") + "/" + staging_name

    # Persist center-side pending txn ledger BEFORE creating remote staging so a prolonged
    # disconnect past the rollback retry window can always be recovered on reconnect/retry.
    _record_pending_ssh_txn(db_path, staging_name, target["id"], ds.rid, job_id, actor)

    txn_closed = False
    try:
        if target["verify_shell"] == "powershell":
            _prepare_ssh_staging_dir(staging_name, target)
            # Windows OpenSSH tar accepts forward slashes in -C path.
            unpack_cmd = f'tar -xf - -C "{staged_dir_posix}"'
        else:
            unpack_cmd = f"mkdir -p {shlex.quote(staged_dir_posix)} && tar -xf - -C {shlex.quote(staged_dir_posix)}"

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
        space_err = None
        try:
            sent = 0
            since_check = 0
            last_check = time.monotonic()
            max_check = max(1, int(SSH_TRANSFER_CHECK_BYTES))
            next_check_bytes = min(max_check, max(1, int(SSH_FIRST_CHECK_BYTES)))
            if initial_probe and initial_probe.get("ok") and initial_probe.get("free_bytes") is not None:
                init_budget = max(0, int(initial_probe["free_bytes"]) - min_free)
                next_check_bytes = min(next_check_bytes, max(65536, init_budget // 2))
            while sent < archive.size:
                step = min(1 << 20, max(1, next_check_bytes - since_check), archive.size - sent)
                end = sent + step
                archive.write(proc.stdin, sent, end)
                sent = end
                since_check += step
                if sent < archive.size and (
                    since_check >= next_check_bytes
                    or (time.monotonic() - last_check) >= SSH_TRANSFER_CHECK_INTERVAL_S
                ):
                    proc.stdin.flush()
                    rem_ratio = (archive.size - sent) / archive.size if archive.size > 0 else 0.0
                    rem_est = max(archive.size - sent, int(total_alloc * rem_ratio))
                    probe = check_target_space(target, rem_est)
                    avail_budget = max(0, int(probe["free_bytes"]) - min_free)
                    next_check_bytes = min(max_check, max(65536, avail_budget // 2))
                    since_check = 0
                    last_check = time.monotonic()
        except TargetSpaceError as exc:
            space_err = exc
        except (BrokenPipeError, OSError) as exc:
            write_err = exc
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
        if space_err is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:  # noqa: BLE001
                    pass
            t_out.join(timeout=5)
            t_err.join(timeout=5)
            raise space_err
        proc.wait()
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        err_tail = _format_stdio_tail(err_buf[0] if err_buf else b"", out_buf[0] if out_buf else b"")
        if proc.returncode != 0 or write_err is not None:
            if _is_space_oserror(write_err) or _is_remote_space_error_text(err_tail):
                if _cleanup_ssh_staging_dir(staging_name, target):
                    _clear_pending_ssh_txn(db_path, staging_name)
                else:
                    _touch_pending_ssh_txn(db_path, staging_name, err_tail or str(write_err))
                txn_closed = True
                raise _target_space_error_from_remote_text(target, err_tail or str(write_err), total_alloc)
            detail = f"退出码 {proc.returncode}"
            if write_err is not None and proc.returncode == 0:
                detail += f"（写入中断：{write_err}）"
            if err_tail:
                detail += f"；stderr：{err_tail}"
            raise StorageError(f"远端解包失败（{detail}）")

        # 1. Verify every manifest file inside staging BEFORE modifying `<remote_dir>/<rid>`.
        staged_actual = _list_ssh_dir_inventory(remote_dir, [staging_name, ds.rid], target)
        staged_res = _compare_manifest_files(expected, staged_actual)
        if not staged_res["verified"]:
            if _cleanup_ssh_staging_dir(staging_name, target):
                _clear_pending_ssh_txn(db_path, staging_name)
            else:
                _touch_pending_ssh_txn(db_path, staging_name, "staged manifest mismatch cleanup failed")
            txn_closed = True
            return staged_res

        # 2. Post-unpack space check while still in staging so a breach never touches `<rid>`.
        check_target_space(target, 0)

        # 3. Promote staging into `<remote_dir>/<rid>` while keeping `<staging_name>/txn.json`
        #    and `<staging_name>/backup/` on the remote host until final verification succeeds.
        _, promote_err = _promote_ssh_staging_dir(
            staging_name, ds.rid, target, required_bytes=total_alloc
        )
        if promote_err is not None:
            # Receipt may have been lost AFTER the remote promote finished: query remote txn.json.
            txn_state = _read_ssh_txn_state(staging_name, target)
            if txn_state is None or txn_state.get("state") != "promoted":
                raise promote_err

        # 4. Independent verification of `<remote_dir>/<rid>` (also captures any pre-existing extra files).
        actual = _list_ssh_dir_inventory(remote_dir, [ds.rid], target)
        result = _compare_manifest_files(expected, actual)
        if not result["verified"]:
            if _rollback_ssh_txn(staging_name, ds.rid, target):
                _clear_pending_ssh_txn(db_path, staging_name)
            else:
                _touch_pending_ssh_txn(db_path, staging_name, "post-promote verify mismatch rollback failed")
            txn_closed = True
            return result

        # 5. Final space floor check inside the rollback boundary before finalizing the transaction.
        check_target_space(target, 0)

        # 6. Finalize: remove `<staging_name>` (including `txn.json` and `backup/`) and clear ledger.
        if not _cleanup_ssh_staging_dir(staging_name, target):
            raise StorageError("远端清理本轮事务目录失败，待恢复重试")
        _clear_pending_ssh_txn(db_path, staging_name)
        txn_closed = True
        return result
    except BaseException as exc:
        if not txn_closed:
            if _rollback_ssh_txn(staging_name, ds.rid, target):
                _clear_pending_ssh_txn(db_path, staging_name)
            else:
                _touch_pending_ssh_txn(db_path, staging_name, str(exc)[:500])
        raise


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

        same_disk_ids = _disk_component_for_list(list(targets.values()), target)
        active_qids = _active_queue_job_ids(jobs_dir)
        rec_n, rec_fail = _recover_pending_ssh_txns(
            db_path, targets, same_disk_ids, active_job_ids=active_qids, exclude_job_id=job_id
        )
        if rec_n:
            print(f"启动前已自动回滚同卷 {rec_n} 个未确认的远端暂存事务", flush=True)
        if rec_fail:
            raise StorageError(
                f"目标 {target['name']} 同卷存在 {len(rec_fail)} 个未恢复的远端暂存事务，"
                f"当前无法连接完成回滚，拒绝开始新写入"
            )

        ds = dataset_download.Dataset(results, rid)
        required_bytes = _estimate_required_bytes(ds, target, archive_root)
        initial_probe = check_target_space(target, required_bytes)
        space_guard = MidTransferSpaceGuard(target, required_bytes, initial_probe=initial_probe)
        print(
            f"存储任务 {job_id}: {mode} {rid} -> {target['name']} ({target_id}, {target['kind']}/{target['layout']}) "
            f"| {len(ds.frames)} 帧 | 预计写入 {_human_bytes(required_bytes)}",
            flush=True,
        )
        if target["kind"] == "directory":
            if target["layout"] == "archive_frames":
                res = _sync_directory_archive_frames(ds, target, archive_root, space_guard=space_guard)
            else:
                res = _sync_directory_dataset_tar(ds, target, space_guard=space_guard)
        elif target["kind"] == "ssh_tar":
            res = _sync_ssh_tar(
                ds, target, initial_probe=initial_probe,
                db_path=db_path, job_id=job_id, actor=actor,
            )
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
        if mode == "sync":
            with _db_tx(db_path, write=True) as db:
                db.execute(
                    "UPDATE dataset_storage_auto_sync SET status='synced', job_id=?, error=NULL, at=? "
                    "WHERE result_id=? AND target_id=? AND status IN ('deferred_space', 'deferred_recovery', 'starting', 'started')",
                    (job_id, now, rid, target_id),
                )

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
        has_pending = _has_pending_ssh_txn_for_job(db_path, job_id)
        is_recovery_block = isinstance(exc, StorageError) and "未恢复的远端暂存事务" in str(exc)
        if has_pending or (is_recovery_block and actor == "auto" and mode == "sync" and target.get("auto_sync")):
            now = time.time()
            err_text = str(exc)[:500]
            _record_storage_result(db_path, {
                "result_id": rid, "target_id": target_id, "target_name": target["name"],
                "target_role": target["role"], "status": "recovery_pending", "mode": mode, "verified": False,
                "verified_at": None, "actual_files": None, "expected_files": None,
                "actual_bytes": None, "expected_bytes": None, "job_id": job_id,
                "removed_source_files": 0, "removed_source_bytes": 0, "protected_files": 0,
                "error": err_text, "updated_at": now, "actor": actor,
            })
            if actor == "auto" and mode == "sync" and target.get("auto_sync"):
                with _db_tx(db_path, write=True) as db:
                    db.execute(
                        """INSERT INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error, attempts)
                           VALUES (?, ?, ?, 'deferred_recovery', ?, ?, 1)
                           ON CONFLICT(result_id, target_id) DO UPDATE SET
                               at=excluded.at, status='deferred_recovery', job_id=excluded.job_id, error=excluded.error""",
                        (rid, target_id, now, job_id, err_text),
                    )
        elif isinstance(exc, TargetSpaceError) and actor == "auto" and mode == "sync" and target.get("auto_sync"):
            now = time.time()
            err_text = str(exc)[:500]
            _record_storage_result(db_path, {
                "result_id": rid, "target_id": target_id, "target_name": target["name"],
                "target_role": target["role"], "status": "deferred_space", "mode": mode, "verified": False,
                "verified_at": None, "actual_files": None, "expected_files": None,
                "actual_bytes": None, "expected_bytes": None, "job_id": job_id,
                "removed_source_files": 0, "removed_source_bytes": 0, "protected_files": 0,
                "error": err_text, "updated_at": now, "actor": actor,
            })
            with _db_tx(db_path, write=True) as db:
                db.execute(
                    """INSERT INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error, attempts)
                       VALUES (?, ?, ?, 'deferred_space', ?, ?, 1)
                       ON CONFLICT(result_id, target_id) DO UPDATE SET
                           at=excluded.at, status='deferred_space', job_id=excluded.job_id, error=excluded.error""",
                    (rid, target_id, now, job_id, err_text),
                )
        elif not isinstance(exc, StorageError) or "核对不一致" not in str(exc):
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
    def __init__(self, jobs, results, config_path=None, *, auto_sync_retry_interval_s=AUTO_SYNC_RETRY_INTERVAL_S):
        self.jobs = jobs
        self.results = results
        self.config_path = config_path
        self._targets = load_storage_config(config_path) if config_path else []
        self._by_id = {t["id"]: t for t in self._targets}
        self.db_path = _open_ops_db(jobs.data_root)
        self._disk_salt = self._load_or_create_disk_salt()
        self._dedup_lock = threading.Lock()
        self._dedup_cache = None
        self._space_lock = threading.Lock()
        self._space_cache_lock = threading.Lock()
        self._space_cache = {}  # target_id -> (monotonic_ts, space_dict)
        self._auto_sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._retry_interval_s = float(auto_sync_retry_interval_s or 0)
        self._retry_thread = None
        if self._targets and self._retry_interval_s > 0:
            self._retry_thread = threading.Thread(
                target=self._auto_sync_retry_loop, daemon=True, name="dataset-autosync-retry"
            )
            self._retry_thread.start()

    def close(self):
        self._stop_event.set()
        t = self._retry_thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _auto_sync_retry_loop(self):
        while not self._stop_event.wait(self._retry_interval_s):
            try:
                if self._has_deferred_auto_sync():
                    self.retry_deferred_auto_sync()
            except Exception:  # noqa: BLE001
                pass

    def _has_deferred_auto_sync(self):
        try:
            with self._db() as db:
                row = db.execute(
                    "SELECT 1 FROM dataset_storage_auto_sync WHERE status IN ('deferred_space', 'deferred_recovery', 'starting') LIMIT 1"
                ).fetchone()
                if row is not None:
                    return True
                pt = db.execute("SELECT 1 FROM dataset_storage_pending_txns LIMIT 1").fetchone()
            return pt is not None
        except sqlite3.Error:
            return False

    def invalidate_space_cache(self, target_id=None):
        with self._space_cache_lock:
            if target_id is None:
                self._space_cache.clear()
            else:
                self._space_cache.pop(target_id, None)

    def probe_space(self, target, *, fresh=False, timeout=SPACE_PROBE_TIMEOUT_S):
        tid = target["id"]
        now_mono = time.monotonic()
        if not fresh:
            with self._space_cache_lock:
                cached = self._space_cache.get(tid)
                if cached is not None and (now_mono - cached[0]) < SPACE_CACHE_TTL_S:
                    res = dict(cached[1])
                    min_free = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
                    res["min_free_bytes"] = min_free
                    res["below_floor"] = (not res["ok"]) or (res["free_bytes"] is None) or (res["free_bytes"] < min_free)
                    return res
        probed = probe_target_space(target, timeout=timeout)
        with self._space_cache_lock:
            self._space_cache[tid] = (time.monotonic(), dict(probed))
        return probed

    def _load_or_create_disk_salt(self):
        with self._db(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO dataset_storage_meta (key, value) VALUES ('disk_resource_salt', ?)",
                (secrets.token_hex(16),),
            )
            row = db.execute(
                "SELECT value FROM dataset_storage_meta WHERE key='disk_resource_salt'"
            ).fetchone()
        return row["value"]

    def _disk_component_for(self, target):
        """Return the sorted list of configured target IDs sharing the same physical disk as `target`
        via transitive closure of identical `disk_group` and identical directory `st_dev`.
        Used identically by BOTH in-flight space reservations and scheduler mutual-exclusion locks."""
        return _disk_component_for_list(self._targets, target)

    def disk_resource_key(self, target):
        """Opaque, stable scheduling key for mutual exclusion across targets sharing a disk.
        Derived from `_disk_component_for(target)` so scheduling locks and space reservations
        always merge identical volumes and never expose raw `disk_group` names or `st_dev`."""
        members = self._disk_component_for(target)
        raw_key = "component:" + ",".join(members)
        digest = hashlib.sha256(f"{self._disk_salt}:{raw_key}".encode("utf-8")).hexdigest()[:16]
        return f"disk-{digest}"

    def _same_disk_target_ids(self, target):
        return set(self._disk_component_for(target))

    def record_space_reservation(self, job_id, target_id, required_bytes):
        with self._db(write=True) as db:
            db.execute(
                """INSERT INTO dataset_storage_reservations (job_id, target_id, required_bytes, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(job_id) DO UPDATE SET
                       target_id=excluded.target_id, required_bytes=excluded.required_bytes,
                       created_at=excluded.created_at""",
                (job_id, target_id, max(0, int(required_bytes)), time.time()),
            )

    def release_space_reservation(self, job_id):
        if not job_id:
            return
        try:
            with self._db(write=True) as db:
                db.execute("DELETE FROM dataset_storage_reservations WHERE job_id=?", (job_id,))
        except sqlite3.Error:
            pass

    def _active_reserved_bytes_locked(self, target):
        """Sum estimated write bytes of all active storage/offload jobs targeting the same disk.
        Caller must hold `self._space_lock`."""
        same_disk_ids = self._same_disk_target_ids(target)
        active_rows = []
        active_ids = set()
        queue = self.jobs.dispatch.queue
        with queue._transaction() as db:
            qrows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw_row in qrows:
            row = queue._row(raw_row)
            if row["state"] not in ACTIVE_STATES:
                continue
            spec = row.get("spec") or {}
            if spec.get("bin") in ("dataset_storage", "job_offload"):
                active_ids.add(row["job_id"])
                active_rows.append(row)

        saved_by_jid = {}
        with self._db(write=True) as db:
            res_rows = db.execute("SELECT job_id, target_id, required_bytes FROM dataset_storage_reservations").fetchall()
            stale = [r["job_id"] for r in res_rows if r["job_id"] not in active_ids]
            if stale:
                db.executemany("DELETE FROM dataset_storage_reservations WHERE job_id=?", [(j,) for j in stale])
            for r in res_rows:
                if r["job_id"] in active_ids:
                    saved_by_jid[r["job_id"]] = (r["target_id"], int(r["required_bytes"]))

        total = 0
        for jid, (tid, req_b) in saved_by_jid.items():
            if tid in same_disk_ids:
                total += max(0, req_b)

        # Fallback for active jobs submitted prior to upgrade (no reservation row yet).
        arch_root = self.jobs.dataset_archive.path if self.jobs.dataset_archive else None
        for row in active_rows:
            jid = row["job_id"]
            if jid in saved_by_jid:
                continue
            spec = row.get("spec") or {}
            argv = spec.get("argv") or []
            bin_name = spec.get("bin")
            tid = self._arg(argv, "--target-id")
            mode = self._arg(argv, "--mode")
            if tid not in same_disk_ids:
                continue
            if bin_name == "dataset_storage" and mode in ("sync", "move"):
                j_rid = self._arg(argv, "--result-id")
                t_obj = self._by_id.get(tid)
                if j_rid and t_obj is not None:
                    try:
                        ds = dataset_download.Dataset(self.results, j_rid)
                        total += _estimate_required_bytes(ds, t_obj, arch_root)
                    except (ResultError, OSError):
                        pass
            elif bin_name == "job_offload" and mode == "offload-batch":
                plan_id = self._arg(argv, "--plan")
                if plan_id and re.fullmatch(r"[0-9a-f]{16}", plan_id):
                    plan_path = Path(self.jobs.data_root) / "_results" / "offload_plans" / f"{plan_id}.json"
                    try:
                        doc = json.loads(plan_path.read_text(encoding="utf-8"))
                        total += sum(
                            max(0, int(j.get("reclaimable_bytes") or 0))
                            for j in (doc.get("jobs") or []) if isinstance(j, dict)
                        )
                    except (OSError, ValueError):
                        pass
        return total

    def _active_storage_and_offload_jobs(self):
        """Return `(active_job_ids, active_disk_resources)` across currently active queue rows."""
        active_ids = set()
        active_disk_res = set()
        queue = self.jobs.dispatch.queue
        with queue._transaction() as db:
            qrows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw_row in qrows:
            row = queue._row(raw_row)
            if row["state"] not in ACTIVE_STATES:
                continue
            spec = row.get("spec") or {}
            if spec.get("bin") in ("dataset_storage", "job_offload"):
                active_ids.add(row["job_id"])
            for r in row.get("resources") or ():
                if isinstance(r, str) and r.startswith("storage-write:"):
                    active_disk_res.add(r)
        return active_ids, active_disk_res

    def _recover_pending_txns_for_target_locked(self, target):
        """Recover orphaned remote SSH transactions on `target`'s disk component under volume mutual
        exclusion BEFORE probing free space for a new write. Caller must hold `self._space_lock`."""
        same_disk_ids = self._same_disk_target_ids(target)
        pending = _list_pending_ssh_txns(self.db_path, same_disk_ids)
        if not pending:
            return 0, []
        active_ids, active_disk_res = self._active_storage_and_offload_jobs()
        orphaned = [row for row in pending if not (row.get("job_id") and row["job_id"] in active_ids)]
        if not orphaned:
            return 0, []
        disk_res = f"storage-write:{self.disk_resource_key(target)}"
        if disk_res in active_disk_res:
            raise ResultError(
                409, "target_recovery_pending",
                f"目标 {target['name']} 同卷存在 {len(orphaned)} 个待恢复暂存事务且当前有写入作业进行中，请稍后重试",
            )
        recovered, failed = _recover_pending_ssh_txns(
            self.db_path, self._by_id, same_disk_ids, active_job_ids=active_ids
        )
        if recovered > 0:
            self.invalidate_space_cache()
        return recovered, failed

    def ensure_target_space_for_write_locked(self, target, required_bytes):
        """Recover any orphaned remote transactions on the volume FIRST, then run a fresh fail-closed
        space check including in-flight reservations. Caller must hold `self._space_lock`."""
        _, rec_fail = self._recover_pending_txns_for_target_locked(target)
        if rec_fail:
            raise ResultError(
                409, "target_recovery_pending",
                f"目标 {target['name']} 同卷存在 {len(rec_fail)} 个未恢复的远端暂存事务，当前无法连接完成回滚，拒绝开始新写入",
            )
        reserved = self._active_reserved_bytes_locked(target)
        probe = self.probe_space(target, fresh=True)
        try:
            check_target_space(target, required_bytes, reserved_bytes=reserved, probe=probe)
        except TargetSpaceError as exc:
            raise ResultError(409, "target_space_insufficient", str(exc), extra=exc.details) from exc
        return probe, reserved

    def targets(self, *, refresh=False):
        return [public_target(t, space=self.probe_space(t, fresh=refresh)) for t in self._targets]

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

    def status(self, rid, *, refresh=False):
        rid = identifier(rid)
        self.results.manifest(rid)  # ensures 404 if unknown
        is_sup = self._is_superseded(rid)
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
            auto_rows = db.execute(
                "SELECT * FROM dataset_storage_auto_sync WHERE result_id=?", (rid,)
            ).fetchall()

        saved_by_target = {r["target_id"]: dict(r) for r in loc_rows}
        auto_by_target = {r["target_id"]: dict(r) for r in auto_rows}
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
            space = self.probe_space(t, fresh=refresh)
            pub = public_target(t, space=space)
            tid = t["id"]
            seen_ids.add(tid)
            saved = saved_by_target.get(tid)
            auto_rec = auto_by_target.get(tid)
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
            saved_status = saved["status"] if saved else None
            if saved_status is None and auto_rec and auto_rec["status"] in ("deferred_space", "deferred_recovery") and not is_sup:
                saved_status = auto_rec["status"]
            if saved_status in ("deferred_space", "deferred_recovery") and is_sup:
                saved_status = "skipped_superseded"
            effective_status = "running" if active else (saved_status or "none")
            effective_actor = (
                active["actor"] if active
                else ("auto" if effective_status in ("deferred_space", "deferred_recovery") else latest_actor_by_target.get(tid))
            )
            effective_error = (
                saved["error"] if (saved and saved.get("error"))
                else (auto_rec["error"] if (auto_rec and effective_status in ("deferred_space", "deferred_recovery")) else None)
            )
            merged.append({
                **pub,
                "status": effective_status,
                "mode": active["mode"] if active else (saved["mode"] if saved else ("sync" if effective_status in ("deferred_space", "deferred_recovery") else None)),
                "actor": effective_actor,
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
                "error": effective_error,
                "updated_at": saved["updated_at"] if saved else (auto_rec["at"] if auto_rec else None),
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

    def all_datasets(self, *, refresh=False):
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
            deferred_rows = db.execute(
                "SELECT result_id, target_id, at, status, error FROM dataset_storage_auto_sync "
                "WHERE status IN ('deferred_space', 'deferred_recovery')"
            ).fetchall()

        with self.results._db() as rdb:
            superseded_ids = {r[0] for r in rdb.execute("SELECT DISTINCT superseded_id FROM supersessions").fetchall()}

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

        pub_by_id = {t["id"]: public_target(t, space=self.probe_space(t, fresh=refresh)) for t in self._targets}
        deferred_counts = {t["id"]: 0 for t in self._targets}
        items = {}
        seen = set()
        synced_pairs = set()
        for r in rows:
            rid = r["result_id"]
            tid = r["target_id"]
            seen.add((rid, tid))
            if r["status"] == "synced" and r["verified"]:
                synced_pairs.add((rid, tid))
            pub = pub_by_id.get(tid)
            active = active_map.get((rid, tid))
            eff_status = "running" if active else r["status"]
            if eff_status in ("deferred_space", "deferred_recovery") and rid in superseded_ids:
                eff_status = "skipped_superseded"
            if eff_status in ("deferred_space", "deferred_recovery") and tid in deferred_counts:
                deferred_counts[tid] += 1
            eff_actor = (
                active["actor"] if active
                else ("auto" if eff_status in ("deferred_space", "deferred_recovery") else op_actors.get((rid, tid)))
            )
            items.setdefault(rid, []).append({
                "id": tid,
                "name": pub["name"] if pub else r["target_name"],
                "role": pub["role"] if pub else r["target_role"],
                "kind": pub["kind"] if pub else "unconfigured",
                "layout": pub["layout"] if pub else None,
                "auto_sync": pub["auto_sync"] if pub else False,
                "min_free_bytes": pub["min_free_bytes"] if pub else None,
                "can_delete": pub["can_delete"] if pub else False,
                "available": pub["available"] if pub else False,
                "unavailable_reason": pub["unavailable_reason"] if pub else "该存储目标已不在当前中心配置中",
                "status": eff_status,
                "mode": active["mode"] if active else r["mode"],
                "actor": eff_actor,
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

        for dr in deferred_rows:
            rid = dr["result_id"]
            tid = dr["target_id"]
            if (rid, tid) in seen or (rid, tid) in synced_pairs or rid in superseded_ids:
                continue
            pub = pub_by_id.get(tid)
            if pub is None:
                continue
            active = active_map.get((rid, tid))
            seen.add((rid, tid))
            dstatus = dr["status"] if dr["status"] in ("deferred_space", "deferred_recovery") else "deferred_space"
            eff_status = "running" if active else dstatus
            if eff_status in ("deferred_space", "deferred_recovery"):
                deferred_counts[tid] = deferred_counts.get(tid, 0) + 1
            items.setdefault(rid, []).append({
                "id": tid,
                "name": pub["name"],
                "role": pub["role"],
                "kind": pub["kind"],
                "layout": pub["layout"],
                "auto_sync": pub["auto_sync"],
                "min_free_bytes": pub["min_free_bytes"],
                "can_delete": pub["can_delete"],
                "available": pub["available"],
                "unavailable_reason": pub["unavailable_reason"],
                "status": eff_status,
                "mode": active["mode"] if active else "sync",
                "actor": active["actor"] if active else "auto",
                "verified": False,
                "verified_at": None,
                "actual_files": None,
                "expected_files": None,
                "actual_bytes": None,
                "expected_bytes": None,
                "removed_target_files": 0,
                "removed_target_bytes": 0,
                "job_id": active["job_id"] if active else None,
                "error": dr["error"],
                "updated_at": dr["at"],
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
                "min_free_bytes": pub["min_free_bytes"],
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

        targets_out = []
        for tid, pub in pub_by_id.items():
            t_entry = dict(pub)
            t_entry["deferred_auto_sync_count"] = deferred_counts.get(tid, 0)
            targets_out.append(t_entry)

        dedup = self._dedup_accounting()
        return {
            "schema_version": 1,
            "targets": targets_out,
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

    def _attempt_auto_sync_one(self, rid, target, *, is_retry=False):
        tid = target["id"]
        with self._auto_sync_lock:
            if self._is_superseded(rid):
                if is_retry:
                    with self._db(write=True) as db:
                        db.execute(
                            "UPDATE dataset_storage_auto_sync SET status='skipped_superseded', error=NULL, at=? "
                            "WHERE result_id=? AND target_id=? AND status IN ('deferred_space', 'deferred_recovery')",
                            (time.time(), rid, tid),
                        )
                        db.execute(
                            "UPDATE dataset_storage_locations SET status='skipped_superseded', error=NULL, updated_at=? "
                            "WHERE result_id=? AND target_id=? AND status IN ('deferred_space', 'deferred_recovery', 'recovery_pending')",
                            (time.time(), rid, tid),
                        )
                return None

            try:
                src_manifest = self.results.manifest(rid)
            except ResultError:
                return None
            if not src_manifest.get("dataset"):
                return None
            try:
                ds = dataset_download.Dataset(self.results, rid)
            except ResultError:
                return None
            center = self._center_presence(ds)
            if center["kind"] != "archive" or not center["verified"]:
                return None

            with self._db(write=True) as db:
                loc = db.execute(
                    "SELECT status, verified FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                    (rid, tid),
                ).fetchone()
                if loc and loc["status"] == "synced" and loc["verified"]:
                    if is_retry:
                        db.execute(
                            "UPDATE dataset_storage_auto_sync SET status='synced', error=NULL, at=? "
                            "WHERE result_id=? AND target_id=? AND status IN ('deferred_space', 'deferred_recovery')",
                            (time.time(), rid, tid),
                        )
                    return None
                existing = db.execute(
                    "SELECT status, attempts FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                    (rid, tid),
                ).fetchone()
                now = time.time()
                if not is_retry:
                    if existing is not None:
                        return None
                    attempt = 1
                    was_deferred = False
                    prev_deferred_status = "deferred_space"
                    db.execute(
                        "INSERT INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error, attempts) "
                        "VALUES (?, ?, ?, 'starting', NULL, NULL, ?)",
                        (rid, tid, now, attempt),
                    )
                else:
                    if existing is None or existing["status"] not in ("deferred_space", "deferred_recovery"):
                        return None
                    attempt = int(existing["attempts"] or 0) + 1
                    was_deferred = True
                    prev_deferred_status = existing["status"]
                    cur = db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='starting', job_id=NULL, attempts=?, at=? "
                        "WHERE result_id=? AND target_id=? AND status IN ('deferred_space', 'deferred_recovery')",
                        (attempt, now, rid, tid),
                    )
                    if cur.rowcount != 1:
                        return None

            req_id = f"auto-sync:{rid}:{tid}" if attempt <= 1 else f"auto-sync:{rid}:{tid}:r{attempt}"
            try:
                started = self.start(rid, tid, "sync", actor="auto", request_id=req_id)
                jid = started["job"]["id"]
                with self._db(write=True) as db:
                    cur = db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='started', job_id=?, error=NULL, at=? "
                        "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=? AND job_id IS NULL",
                        (jid, time.time(), rid, tid, attempt),
                    )
                    if cur.rowcount == 0:
                        row = db.execute(
                            "SELECT status, job_id, error FROM dataset_storage_auto_sync WHERE result_id=? AND target_id=?",
                            (rid, tid),
                        ).fetchone()
                        return {
                            "result_id": rid,
                            "target_id": tid,
                            "status": row["status"] if row else "started",
                            "job_id": (row["job_id"] if (row and row["job_id"]) else jid),
                            "error": row["error"] if row else None,
                        }
                return {"result_id": rid, "target_id": tid, "status": "started", "job_id": jid, "error": None}
            except Exception as exc:  # noqa: BLE001
                err_text = str(exc)[:500]
                now = time.time()
                if isinstance(exc, ResultError) and exc.code == "target_recovery_pending":
                    with self._db(write=True) as db:
                        db.execute(
                            "UPDATE dataset_storage_auto_sync SET status='deferred_recovery', job_id=NULL, error=?, at=? "
                            "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=?",
                            (err_text, now, rid, tid, attempt),
                        )
                    _record_storage_result(
                        self.db_path,
                        {
                            "result_id": rid, "target_id": tid, "target_name": target["name"],
                            "target_role": target["role"], "status": "recovery_pending", "mode": "sync",
                            "verified": False, "verified_at": None,
                            "actual_files": None, "expected_files": None,
                            "actual_bytes": None, "expected_bytes": None,
                            "job_id": "", "removed_source_files": 0, "removed_source_bytes": 0,
                            "protected_files": 0, "error": err_text, "updated_at": now,
                            "actor": "auto",
                        },
                        insert_op=not was_deferred,
                    )
                    return {
                        "result_id": rid, "target_id": tid, "status": "deferred_recovery",
                        "job_id": None, "error": err_text, "probe_failed": True,
                    }

                if isinstance(exc, ResultError) and exc.code == "target_space_insufficient":
                    with self._db(write=True) as db:
                        db.execute(
                            "UPDATE dataset_storage_auto_sync SET status='deferred_space', job_id=NULL, error=?, at=? "
                            "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=?",
                            (err_text, now, rid, tid, attempt),
                        )
                    _record_storage_result(
                        self.db_path,
                        {
                            "result_id": rid, "target_id": tid, "target_name": target["name"],
                            "target_role": target["role"], "status": "deferred_space", "mode": "sync",
                            "verified": False, "verified_at": None,
                            "actual_files": None, "expected_files": None,
                            "actual_bytes": None, "expected_bytes": None,
                            "job_id": "", "removed_source_files": 0, "removed_source_bytes": 0,
                            "protected_files": 0, "error": err_text, "updated_at": now,
                            "actor": "auto",
                        },
                        insert_op=not was_deferred,
                    )
                    probe_failed = (exc.extra or {}).get("free_bytes") is None
                    return {
                        "result_id": rid, "target_id": tid, "status": "deferred_space",
                        "job_id": None, "error": err_text, "probe_failed": probe_failed,
                    }

                if isinstance(exc, ResultError) and exc.code == "storage_job_running":
                    if is_retry:
                        with self._db(write=True) as db:
                            db.execute(
                                "UPDATE dataset_storage_auto_sync SET status=?, at=? "
                                "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=?",
                                (prev_deferred_status, now, rid, tid, attempt),
                            )
                        return {"result_id": rid, "target_id": tid, "status": prev_deferred_status, "job_id": None, "error": err_text}
                    with self._db(write=True) as db:
                        db.execute(
                            "UPDATE dataset_storage_auto_sync SET status='skipped_active', error=?, at=? "
                            "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=?",
                            (err_text, now, rid, tid, attempt),
                        )
                    return {"result_id": rid, "target_id": tid, "status": "skipped_active", "job_id": None, "error": err_text}

                if is_retry and was_deferred and isinstance(exc, ResultError) and exc.code == "storage_target_unavailable":
                    with self._db(write=True) as db:
                        db.execute(
                            "UPDATE dataset_storage_auto_sync SET status=?, error=?, at=? "
                            "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=?",
                            (prev_deferred_status, err_text, now, rid, tid, attempt),
                        )
                    _record_storage_result(
                        self.db_path,
                        {
                            "result_id": rid, "target_id": tid, "target_name": target["name"],
                            "target_role": target["role"], "status": ("recovery_pending" if prev_deferred_status == "deferred_recovery" else "deferred_space"), "mode": "sync",
                            "verified": False, "verified_at": None,
                            "actual_files": None, "expected_files": None,
                            "actual_bytes": None, "expected_bytes": None,
                            "job_id": "", "removed_source_files": 0, "removed_source_bytes": 0,
                            "protected_files": 0, "error": err_text, "updated_at": now,
                            "actor": "auto",
                        },
                        insert_op=False,
                    )
                    return {"result_id": rid, "target_id": tid, "status": prev_deferred_status, "job_id": None, "error": err_text, "probe_failed": True}

                with self._db(write=True) as db:
                    db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='failed', error=?, at=? "
                        "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=?",
                        (err_text, now, rid, tid, attempt),
                    )
                _record_storage_result(self.db_path, {
                    "result_id": rid, "target_id": tid, "target_name": target["name"],
                    "target_role": target["role"], "status": "failed", "mode": "sync",
                    "verified": False, "verified_at": None,
                    "actual_files": None, "expected_files": None,
                    "actual_bytes": None, "expected_bytes": None,
                    "job_id": "", "removed_source_files": 0, "removed_source_bytes": 0,
                    "protected_files": 0, "error": err_text, "updated_at": now,
                    "actor": "auto",
                })
                return {"result_id": rid, "target_id": tid, "status": "failed", "job_id": None, "error": err_text}

    def maybe_auto_sync(self, rid):
        """Automatically start sync jobs (actor='auto') to `role='replica'` targets with `auto_sync=True`
        once a non-superseded dataset version is verified in the center archive (`center.kind == 'archive'`
        and `center.verified is True`). Space-floor rejections are persisted as `deferred_space` so they
        catch up automatically once target free space recovers; other failures are recorded and not
        silently retried."""
        rid = identifier(rid)
        auto_targets = [
            t for t in self._targets
            if t["role"] == "replica" and t.get("auto_sync") and "sync" in t["modes"]
        ]
        if not auto_targets:
            return []
        outcomes = []
        for target in auto_targets:
            res = self._attempt_auto_sync_one(rid, target, is_retry=False)
            if res is not None:
                outcomes.append(res)
        return outcomes

    def _reconcile_orphaned_auto_sync(self):
        """Recover any `starting` row left behind by a crash between DB insert and job submission."""
        cutoff = time.time() - 60.0
        with self._db() as db:
            rows = db.execute(
                "SELECT result_id, target_id, at FROM dataset_storage_auto_sync "
                "WHERE status='starting' AND job_id IS NULL AND at < ?",
                (cutoff,),
            ).fetchall()
        for r in rows:
            rid, tid = r["result_id"], r["target_id"]
            existing_jobs = [
                j for j in self._storage_jobs_for(rid)
                if j["target_id"] == tid and j["mode"] == "sync"
            ]
            active_sync = next((j for j in existing_jobs if j["queue_state"] in ACTIVE_STATES), None)
            with self._db(write=True) as db:
                loc = db.execute(
                    "SELECT status, verified FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                    (rid, tid),
                ).fetchone()
                if loc and loc["status"] == "synced" and loc["verified"]:
                    db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='synced', error=NULL "
                        "WHERE result_id=? AND target_id=? AND status='starting' AND job_id IS NULL",
                        (rid, tid),
                    )
                elif active_sync is not None:
                    db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='started', job_id=? "
                        "WHERE result_id=? AND target_id=? AND status='starting' AND job_id IS NULL",
                        (active_sync["job_id"], rid, tid),
                    )
                else:
                    db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='deferred_space' "
                        "WHERE result_id=? AND target_id=? AND status='starting' AND job_id IS NULL",
                        (rid, tid),
                    )

    def recover_pending_txns(self, target_id=None):
        """Recover orphaned remote SSH transactions across configured targets under volume mutual
        exclusion. Returns total number of recovered transactions."""
        pending = _list_pending_ssh_txns(self.db_path, [target_id] if target_id is not None else None)
        if not pending:
            return 0
        seen_components = set()
        total_recovered = 0
        for row in pending:
            t = self._by_id.get(row["target_id"])
            if t is None:
                continue
            comp = tuple(self._disk_component_for(t))
            if comp in seen_components:
                continue
            seen_components.add(comp)
            with self._space_lock:
                try:
                    rec_n, _ = self._recover_pending_txns_for_target_locked(t)
                    total_recovered += rec_n
                except ResultError:
                    pass
        return total_recovered

    def retry_deferred_auto_sync(self, target_id=None):
        """Recover any orphaned remote transactions FIRST, then retry auto-sync datasets previously
        deferred due to insufficient target free space or pending transaction recovery."""
        self.recover_pending_txns(target_id=target_id)
        self._reconcile_orphaned_auto_sync()
        with self._db() as db:
            if target_id is not None:
                rows = db.execute(
                    "SELECT result_id, target_id FROM dataset_storage_auto_sync "
                    "WHERE status IN ('deferred_space', 'deferred_recovery') AND target_id=? ORDER BY at ASC",
                    (target_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT result_id, target_id FROM dataset_storage_auto_sync "
                    "WHERE status IN ('deferred_space', 'deferred_recovery') ORDER BY at ASC"
                ).fetchall()
        outcomes = []
        probe_failed_targets = set()
        for r in rows:
            rid, tid = r["result_id"], r["target_id"]
            if tid in probe_failed_targets:
                continue
            target = self._by_id.get(tid)
            if target is None or target["role"] != "replica" or not target.get("auto_sync") or "sync" not in target["modes"]:
                continue
            res = self._attempt_auto_sync_one(rid, target, is_retry=True)
            if res is not None:
                outcomes.append(res)
                if res.get("probe_failed"):
                    probe_failed_targets.add(tid)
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
        ds = None
        arch_root = self.jobs.dataset_archive.path if self.jobs.dataset_archive else None
        if mode != "delete":
            ds = dataset_download.Dataset(self.results, rid)
            center = self._center_presence(ds)
            if center["status"] != "present":
                can_complete_move = False
                if mode == "move" and target["kind"] == "directory" and target["layout"] == "archive_frames":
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

        if mode == "delete":
            active = [
                j for j in self._storage_jobs_for(rid)
                if j["target_id"] == target_id and j["queue_state"] in ACTIVE_STATES
            ]
            if active:
                raise ResultError(409, "storage_job_running", f"该版本到 {target['name']} 已有存储作业进行中：{active[0]['job_id']}")
            label = f"从{target['name']}删除数据集：{rid}"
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
        else:
            with self._space_lock:
                active = [
                    j for j in self._storage_jobs_for(rid)
                    if j["target_id"] == target_id and j["queue_state"] in ACTIVE_STATES
                ]
                if active:
                    raise ResultError(409, "storage_job_running", f"该版本到 {target['name']} 已有存储作业进行中：{active[0]['job_id']}")
                required_bytes = _estimate_required_bytes(ds, target, arch_root)
                self.ensure_target_space_for_write_locked(target, required_bytes)
                verb = "挪动" if mode == "move" else "同步"
                label = f"{verb}数据集：{rid} → {target['name']}"
                argv = ["--result-id", rid, "--target-id", target_id, "--mode", mode, "--out", "@out"]
                disk_key = self.disk_resource_key(target)
                spec = {
                    "bin": "dataset_storage",
                    "argv": argv,
                    "label": label,
                    "device_access": "none",
                    "resources": [f"dataset-storage:{rid}:{target_id}", f"storage-write:{disk_key}"],
                    **({"actor_id": actor} if actor else {}),
                }
                job = self.jobs.start(spec, b"", request_id=request_id)
                if job.get("state") != "finished":
                    self.record_space_reservation(job["id"], target_id, required_bytes)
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
