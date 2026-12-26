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
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from artifact_io import RefCommitLock, SafeRoot, open_child, relative_path
import dash_cache
import dataset_download
import redteam_signoff
from node_results import NodeResults, ResultError, identifier

DELIVERY_GATED_ROLES = frozenset({"replica", "other"})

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
SPACE_CACHE_TTL_S = 60.0
_PROBE_CTX = threading.local()


def _pgid_alive(pgid: int) -> bool:
    if os.name == "nt" or not pgid or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_process_group(pgid: int, popen=None, *, grace_s: float = 0.3, kill_wait_s: float = 0.5) -> bool:
    """Terminate and verify death of the entire managed POSIX process group (reaping leader if present).

    Returns True iff the process group (and popen leader) is confirmed exited.
    """
    if os.name == "nt":
        if popen is None:
            return True
        if popen.poll() is None:
            try:
                popen.terminate()
                popen.wait(timeout=max(0.05, grace_s))
            except (OSError, subprocess.TimeoutExpired):
                try:
                    popen.kill()
                    popen.wait(timeout=max(0.05, kill_wait_s))
                except (OSError, subprocess.TimeoutExpired):
                    pass
        return popen.poll() is not None

    if popen is not None:
        popen.poll()
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass

    term_deadline = time.monotonic() + max(0.0, float(grace_s))
    while True:
        if popen is not None:
            popen.poll()
        if not _pgid_alive(pgid):
            break
        if time.monotonic() >= term_deadline:
            break
        time.sleep(0.02)

    if _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
        kill_deadline = time.monotonic() + max(0.0, float(kill_wait_s))
        while True:
            if popen is not None:
                popen.poll()
            if not _pgid_alive(pgid):
                break
            if time.monotonic() >= kill_deadline:
                break
            time.sleep(0.02)

    if popen is not None:
        for pipe in (popen.stdout, popen.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        if popen.poll() is None:
            try:
                popen.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
    return (not _pgid_alive(pgid)) and (popen is None or popen.poll() is not None)
AUTO_SYNC_RETRY_INTERVAL_S = 180.0
SPACE_MARGIN_NUM = 11
SPACE_MARGIN_DEN = 10


class StorageError(Exception):
    pass


class TargetSpaceError(StorageError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.code = "target_space_insufficient"
        self.details = dict(details or {})


def apply_space_margin(estimated_bytes):
    """Apply the 10% pre-start safety margin (`ceil(estimated_bytes * 1.1)`) with exact integer math."""
    est = max(0, int(estimated_bytes))
    return (est * SPACE_MARGIN_NUM + SPACE_MARGIN_DEN - 1) // SPACE_MARGIN_DEN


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
        adopt_from, windows_dir = entry.get("adopt_from"), entry.get("windows_dir")
        if (adopt_from is None) != (windows_dir is None):
            raise ValueError(f"storage target {tid}: adopt_from and windows_dir go together")
        if adopt_from is not None:
            if role != "cold" or kind != "directory" or layout != "archive_frames":
                raise ValueError(f"storage target {tid}: adopt_from needs a cold directory archive_frames target")
            if not isinstance(adopt_from, str) or not TARGET_ID.fullmatch(adopt_from):
                raise ValueError(f"storage target {tid}: invalid adopt_from")
            if (not isinstance(windows_dir, str) or not re.fullmatch(r"[A-Za-z]:[/\\][^\"'`$;\r\n\x00]+", windows_dir)):
                raise ValueError(f"storage target {tid}: windows_dir must be a drive path like C:/Shares/x")
            normalized["adopt_from"] = adopt_from
            normalized["windows_dir"] = windows_dir.rstrip("/\\")
        targets.append(normalized)
    by_id = {t["id"]: t for t in targets}
    for t in targets:
        src = by_id.get(t.get("adopt_from")) if t.get("adopt_from") else None
        if t.get("adopt_from"):
            if (src is None or src["kind"] != "ssh_tar" or src["role"] != "replica"
                    or src["verify_shell"] not in VALID_VERIFY_SHELLS):
                raise ValueError(f"storage target {t['id']}: adopt_from must name an ssh_tar replica target")
            if src["verify_shell"] == "powershell" and src["remote_dir"][:2].lower() != t["windows_dir"][:2].lower():
                raise ValueError(f"storage target {t['id']}: adopt needs the replica and windows_dir on the same drive")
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


def _is_cold_archive_delete_target(target):
    """True when `target` is a local cold `archive_frames` target eligible for guarded per-version deletion."""
    return (
        isinstance(target, dict)
        and target.get("role") == "cold"
        and target.get("kind") == "directory"
        and target.get("layout") == "archive_frames"
    )


def _target_supports_delete(target):
    return target.get("layout") == "dataset_tar" or _is_cold_archive_delete_target(target)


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
        "can_delete": _target_supports_delete(target),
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
        stop_event = getattr(_PROBE_CTX, "stop_event", None)
        if stop_event is None:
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
            returncode, stdout = proc.returncode, proc.stdout
        else:
            if stop_event.is_set():
                return _fail("存储空间探测已取消")
            try:
                popen = subprocess.Popen(
                    [*ssh_cmd, space_cmd],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=(os.name != "nt"),
                )
            except OSError:
                return _fail("无法启动 SSH 探测目标剩余空间")
            pgid = popen.pid if os.name != "nt" else None
            pgid_tracker = getattr(_PROBE_CTX, "pgid_tracker", None)
            if pgid is not None and pgid_tracker is not None:
                pgid_lock, pgid_set = pgid_tracker
                with pgid_lock:
                    pgid_set.add(pgid)
            deadline = time.monotonic() + max(0.05, float(timeout))
            stdout = ""
            cancelled = False
            timed_out = False
            try:
                while True:
                    if stop_event.is_set():
                        cancelled = True
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        timed_out = True
                        break
                    try:
                        stdout, _ = popen.communicate(timeout=min(0.05, rem))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if pgid is not None:
                    if cancelled or timed_out or popen.poll() is None or _pgid_alive(pgid):
                        gone = _terminate_process_group(pgid, popen, grace_s=0.3, kill_wait_s=0.5)
                    else:
                        gone = True
                    if gone and pgid_tracker is not None:
                        pgid_lock, pgid_set = pgid_tracker
                        with pgid_lock:
                            pgid_set.discard(pgid)
                elif popen.poll() is None:
                    _terminate_process_group(0, popen, grace_s=0.3, kill_wait_s=0.5)
            if cancelled:
                return _fail("存储空间探测已取消")
            if timed_out:
                return _fail("SSH 探测目标剩余空间超时")
            returncode = popen.returncode
        if returncode != 0:
            return _fail(f"SSH 探测目标剩余空间失败（退出码 {returncode}）")
        try:
            free_bytes, total_bytes = _parse_remote_space_output(stdout)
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


def check_target_space(target, estimated_bytes, *, reserved_bytes=0, timeout=SPACE_PROBE_TIMEOUT_S, probe=None):
    """Fail-closed pre-start target free-space guard.
    Applies the unified 10% safety margin (`required = ceil(estimated_bytes * 1.1)`) and raises
    TargetSpaceError whenever free space cannot be verified or
    `free_bytes - reserved_bytes - required < min_free_bytes`."""
    estimated = max(0, int(estimated_bytes))
    required = apply_space_margin(estimated)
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
        "estimated_bytes": estimated,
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


def _estimate_write_bytes(ds, target, archive_root=None):
    """Estimate plain bytes expected to be written to `target` for dataset `ds` before the 10% margin."""
    if target["kind"] == "ssh_tar":
        return sum(_expected_dataset_tar_map(ds).values())
    if target["kind"] == "directory" and target["layout"] == "dataset_tar":
        expected = _expected_dataset_tar_map(ds)
        dst_root = Path(target["path"]) / ds.rid
        needed = 0
        for rel, sz in expected.items():
            p = dst_root / rel
            try:
                if p.is_file() and not p.is_symlink() and p.stat().st_size == sz:
                    continue
            except OSError:
                pass
            needed += sz
        return needed
    if target["kind"] == "directory" and target["layout"] == "archive_frames":
        dst_base = Path(target["path"])
        dst_frames = dst_base / "frames"
        needed = 0
        for name, (entry, files) in ds.frames.items():
            folder = dst_frames / name
            for f in files:
                p = dst_base / _archive_frames_rel(name, f)
                try:
                    if p.is_file() and not p.is_symlink() and p.stat().st_size == f["bytes"]:
                        continue
                except OSError:
                    pass
                needed += int(f["bytes"])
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
                        fj_len = len(
                            (json.dumps({"dataset": ds.rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n")
                            .encode("utf-8")
                        )
                except OSError:
                    fj_len = 0
                needed += fj_len
        frames_txt_len = len(("\n".join(ds.frames.keys()) + "\n").encode("utf-8"))
        dst_ftxt = dst_base / "datasets" / ds.rid / "frames.txt"
        try:
            has_ftxt = dst_ftxt.is_file() and not dst_ftxt.is_symlink() and dst_ftxt.stat().st_size == frames_txt_len
        except OSError:
            has_ftxt = False
        if not has_ftxt:
            needed += frames_txt_len
        return needed
    return _expected_counts(ds)["data_bytes"]


def _archive_frames_rel(name, f):
    """Relative path under a `directory + archive_frames` target for manifest file `f`.

    Standard compact archive files already carry `frames/<name>/<tier>/<channel>.<ext>`, while
    repacked archive files carry non-colliding `repack/<target_rid>/frames/<name>/<tier>/<channel>.<ext>`
    so both `open_archive_fallback(f['path'])` and cold-storage protection match exact paths.
    """
    if f["job"] is None:
        return relative_path(f["path"])
    return f"frames/{name}/{f['file']}"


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
        db.execute("""CREATE TABLE IF NOT EXISTS dataset_storage_cold_delete_grants (
            job_id TEXT PRIMARY KEY,
            result_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            created_at REAL NOT NULL,
            guarded_replacements_json TEXT
        )""")
        grant_cols = {row["name"] for row in db.execute("PRAGMA table_info(dataset_storage_cold_delete_grants)").fetchall()}
        if "guarded_replacements_json" not in grant_cols:
            db.execute("ALTER TABLE dataset_storage_cold_delete_grants ADD COLUMN guarded_replacements_json TEXT")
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
        if record.get("status") in ("deleted", "synced", "moved") and record.get("verified"):
            db.execute(
                "DELETE FROM dataset_storage_meta WHERE key=?",
                (_cold_resume_key(record["result_id"], record["target_id"]),),
            )
            if record.get("status") == "deleted" and record.get("job_id"):
                db.execute(
                    "DELETE FROM dataset_storage_cold_delete_grants WHERE job_id=?",
                    (record["job_id"],),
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


class _WorkerArchiveFallback:
    """Minimal read-only archive fallback over configured `directory + archive_frames` targets."""

    def __init__(self, target_paths):
        self._paths = [p for p in target_paths if p and os.path.isdir(p)]

    def has_archive_fallback(self):
        return bool(self._paths)

    def open_archive_fallback(self, rel):
        clean = relative_path(rel)
        for base in self._paths:
            try:
                root = SafeRoot(base)
            except OSError:
                continue
            try:
                return root.open_file(clean)
            except FileNotFoundError:
                continue
            finally:
                root.close()
        raise FileNotFoundError(clean)


class _WorkerJobs:
    def __init__(self, data_root, jobs_dir, history_dirs, archive_root, targets=None):
        self.data_root = data_root
        self.dir = jobs_dir
        self._out_guard = threading.Lock()
        self._sha_cache = {}
        self.dataset_archive = SafeRoot(archive_root) if archive_root else None
        self.center = _WorkerCenter(_WorkerArtifacts(jobs_dir, history_dirs))
        fallback_paths = [
            t["path"]
            for t in (targets or ())
            if t.get("kind") == "directory" and t.get("layout") == "archive_frames" and t.get("path")
        ]
        self.dataset_storage = _WorkerArchiveFallback(fallback_paths) if fallback_paths else None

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
        has_custom_rel = False
        for f in files:
            listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
            rel = _archive_frames_rel(name, f)
            if rel != f"frames/{name}/{f['file']}":
                has_custom_rel = True
            dst_file = dst_base / rel
            if dst_file.is_file() and not dst_file.is_symlink() and dst_file.stat().st_size == f["bytes"]:
                continue
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            with ds.open(f) as stream:
                _copy_stream(stream, dst_file, f["bytes"])
        # Preserve original archive frame.json if present (and no repacked custom paths in this frame);
        # otherwise write fresh frame.json from the dataset manifest so updated metadata is reflected.
        src_fj = Path(archive_root) / "frames" / name / "frame.json" if (archive_root and not has_custom_rel) else None
        dst_fj = folder / "frame.json"
        if src_fj is not None and src_fj.is_file():
            shutil.copyfile(src_fj, dst_fj)
        elif has_custom_rel or not (dst_fj.is_file() and not dst_fj.is_symlink() and dst_fj.stat().st_size > 0):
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

    # Independent verification pass: check every expected frame & file under dst_base.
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
            p = dst_base / _archive_frames_rel(name, f)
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


ADOPT_BATCH = 200
_FRAME_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def _adopt_remote_cmd(replica, cold, rid):
    """Remote command that renames `<replica>/<rid>/<frame>` to `<cold windows_dir>/frames/<frame>` for the frame
    names read from stdin, one per line. Prints MOVED/DEDUP/SKIP/MISMATCH lines. Same volume: a rename, no bytes copied."""
    if replica["verify_shell"] == "powershell":
        base = replica["remote_dir"].replace("/", "\\").rstrip("\\").replace("'", "''")
        cold_root = cold["windows_dir"].replace("/", "\\").rstrip("\\").replace("'", "''")
        ps_rid = rid.replace("'", "''")
        script = (
            "$ErrorActionPreference = 'Stop'; "
            "function Plain($p) { $i = Get-Item -LiteralPath $p -Force; "
            "if ($i.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw ('reparse point: ' + $p) }; $i }; "
            "function Chain($p) { $q = $p; while ($q) { $null = Plain $q; $q = Split-Path -LiteralPath $q -Parent } }; "
            "function Stat($p) { $f = 0; $b = [int64]0; "
            "Get-ChildItem -LiteralPath $p -Recurse -Force | ForEach-Object { "
            "if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw ('reparse point inside: ' + $_.FullName) }; "
            "if (-not $_.PSIsContainer) { $f += 1; $b += $_.Length } }; "
            "\"$f/$b\" }; "
            f"$rep = (Resolve-Path -LiteralPath '{base}').Path.TrimEnd('\\'); "
            f"$cold = (Resolve-Path -LiteralPath '{cold_root}').Path.TrimEnd('\\'); "
            "if ((Split-Path -Qualifier $rep) -ne (Split-Path -Qualifier $cold)) { throw 'replica and cold are on different drives' }; "
            # No symlink, junction or mount point anywhere above either side: a rename inside one volume or nothing.
            "Chain $rep; Chain $cold; "
            f"$ver = Join-Path $rep '{ps_rid}'; "
            "$frames = Join-Path $cold 'frames'; "
            "New-Item -ItemType Directory -Force -Path $frames | Out-Null; Chain $frames; "
            "foreach ($n in ([Console]::In.ReadToEnd() -split \"`n\")) { $n = $n.Trim(); if ($n -eq '') { continue }; "
            "if ($n -notmatch '^[A-Za-z0-9_.-]+$') { throw ('bad frame name ' + $n) }; "
            "$src = Join-Path $ver $n; $dst = Join-Path $frames $n; "
            "if (-not (Test-Path -LiteralPath $src)) { [Console]::Out.WriteLine(\"SKIP`t$n`tno-replica-frame\"); continue }; "
            "$si = Plain $src; if (-not $si.PSIsContainer) { throw ('not a directory: ' + $n) }; "
            "$null = Stat $src; "
            "if (-not (Test-Path -LiteralPath $dst)) { Move-Item -LiteralPath $src -Destination $dst; "
            "[Console]::Out.WriteLine(\"MOVED`t$n\"); continue }; "
            "$null = Plain $dst; if ((Stat $src) -eq (Stat $dst)) { Remove-Item -LiteralPath $src -Recurse -Force; "
            "[Console]::Out.WriteLine(\"DEDUP`t$n\") } else { [Console]::Out.WriteLine(\"MISMATCH`t$n\") } }"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"
    py = (
        "import os, shutil, stat, sys\n"
        "rep, cold, rid = sys.argv[1:4]\n"
        "ver = os.path.join(rep, rid); frames = os.path.join(cold, 'frames')\n"
        "os.makedirs(frames, exist_ok=True)\n"
        "if os.stat(ver).st_dev != os.stat(frames).st_dev: sys.exit('replica and cold are on different volumes')\n"
        "def plain(p):\n"
        "    st = os.lstat(p)\n"
        "    if stat.S_ISLNK(st.st_mode): sys.exit('symlink: ' + p)\n"
        "    return st\n"
        "def stat_tree(p):\n"
        "    f = b = 0\n"
        "    dev = os.lstat(p).st_dev\n"
        "    for r, ds, fs in os.walk(p):\n"
        "        for x in ds + fs:\n"
        "            st = os.lstat(os.path.join(r, x))\n"
        "            if stat.S_ISLNK(st.st_mode) or st.st_dev != dev: sys.exit('link or mount point inside: ' + os.path.join(r, x))\n"
        "            if stat.S_ISREG(st.st_mode): f += 1; b += st.st_size\n"
        "    return f, b\n"
        "import re\n"
        "for n in sys.stdin.read().split('\\n'):\n"
        "    n = n.strip()\n"
        "    if not n: continue\n"
        "    if not re.fullmatch(r'[A-Za-z0-9_.-]+', n): sys.exit('bad frame name ' + n)\n"
        "    src, dst = os.path.join(ver, n), os.path.join(frames, n)\n"
        "    if not os.path.lexists(src): print('SKIP\\t' + n + '\\tno-replica-frame'); continue\n"
        "    if not stat.S_ISDIR(plain(src).st_mode): sys.exit('not a directory: ' + n)\n"
        "    stat_tree(src)\n"
        "    if not os.path.lexists(dst):\n"
        "        os.rename(src, dst); print('MOVED\\t' + n); continue\n"
        "    plain(dst)\n"
        "    if stat_tree(src) == stat_tree(dst): shutil.rmtree(src); print('DEDUP\\t' + n)\n"
        "    else: print('MISMATCH\\t' + n)\n"
    )
    return (f"python3 -c {shlex.quote(py)} {shlex.quote(replica['remote_dir'])} "
            f"{shlex.quote(cold['windows_dir'])} {shlex.quote(rid)}")


def _adopt_replica_frames(ds, cold, replica, db_path):
    """Before copying a version to cold: frames the replica already holds on the same volume are renamed into cold.

    Only when the replica's record for this version is synced and verified. A frame whose cold copy exists but
    differs is left alone (the copy step then fills it). Any ssh/command failure aborts the job: renames are per
    frame, so what already moved stays whole and the center copy is untouched."""
    with _db_tx(db_path, write=False) as db:
        row = db.execute("SELECT status, verified FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                         (ds.rid, replica["id"])).fetchone()
    if row is None or row["status"] != "synced" or not row["verified"]:
        print(f"同卷收编：{replica['name']} 上没有该版本的已核对副本，直接从中心拷贝", flush=True)
        return {"moved": 0, "dedup": 0, "mismatch": 0, "skipped": 0}
    has_custom_rel = any(
        _archive_frames_rel(name, f) != f"frames/{name}/{f['file']}"
        for name, (_, files) in ds.frames.items()
        for f in files
    )
    if has_custom_rel:
        print("同卷收编：该版本包含重打包非标准路径（repack/），跳过改名收编并直接按清单拷贝", flush=True)
        return {"moved": 0, "dedup": 0, "mismatch": 0, "skipped": len(ds.frames)}
    names = list(ds.frames)
    for n in names:
        if not _FRAME_NAME.fullmatch(n):
            raise StorageError("帧名含非法字符，拒绝同卷收编")
    counts = {"moved": 0, "dedup": 0, "mismatch": 0, "skipped": 0}
    cmd = _adopt_remote_cmd(replica, cold, _safe_version_dirname(ds.rid))
    for i in range(0, len(names), ADOPT_BATCH):
        batch = names[i:i + ADOPT_BATCH]
        proc = subprocess.run([*_ssh_base_cmd(replica), cmd], input="\n".join(batch) + "\n",
                              capture_output=True, text=True)
        if proc.returncode != 0:
            tail = _format_stdio_tail((proc.stderr or "").encode(), (proc.stdout or "").encode())
            raise StorageError(f"同卷收编失败（退出码 {proc.returncode}{'；' + tail if tail else ''}）")
        seen = set()
        for line in proc.stdout.splitlines():
            kind, _, rest = line.partition("\t")
            name = rest.split("\t")[0]
            key = {"MOVED": "moved", "DEDUP": "dedup", "MISMATCH": "mismatch", "SKIP": "skipped"}.get(kind)
            if key is None or name not in batch or name in seen:
                raise StorageError(f"同卷收编返回了无法识别的输出：{line[:80]}")
            seen.add(name)
            counts[key] += 1
        if seen != set(batch):
            raise StorageError("同卷收编没有逐帧回报，拒绝继续")
        print(f"同卷收编 [{min(i + ADOPT_BATCH, len(names))}/{len(names)}]", flush=True)
    print(f"同卷收编完成：改名 {counts['moved']}、与冷存储重复已去重 {counts['dedup']}、"
          f"不一致跳过 {counts['mismatch']}、副本没有 {counts['skipped']}", flush=True)
    return counts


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


def _verified_cold_deleted_results(db_path):
    """Result IDs that already have a verified `deleted` record on a `role='cold'` target."""
    if not db_path:
        return set()
    with _db_tx(db_path, write=False) as db:
        rows = db.execute(
            "SELECT DISTINCT result_id FROM dataset_storage_locations "
            "WHERE target_role='cold' AND status='deleted' AND verified=1"
        ).fetchall()
    return {r["result_id"] for r in rows}


def _retired_superseded_replacements_map(results, db_path):
    """Map each superseded dataset that already has a verified cold-storage deletion record
    to its validated set of terminal replacement result IDs. Fails closed (omits any entry whose
    supersession chain is missing, cyclic, or non-dataset)."""
    cold_deleted = _verified_cold_deleted_results(db_path)
    if not cold_deleted:
        return {}
    out = {}
    for cand in cold_deleted:
        is_sup, replacements, sup_code, _ = _terminal_replacements(results, cand)
        if is_sup and sup_code is None and replacements:
            out[cand] = set(replacements)
    return out


def _retired_superseded_exempt_for(retired_map, exclude_rid, moved_on_target):
    """Superseded cold-deleted datasets whose every terminal replacement is either `exclude_rid`
    (being moved now) or already verified-moved onto the destination target."""
    if not retired_map:
        return set()
    covered = set(moved_on_target)
    if exclude_rid:
        covered.add(exclude_rid)
    return {
        cand for cand, reps in retired_map.items()
        if cand != exclude_rid and reps and reps.issubset(covered)
    }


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
    superseded versions) that has NOT yet been verified as moved onto `target_id` and is NOT a
    formally retired (superseded + verified cold-deleted) predecessor whose terminal replacements
    are all covered by `exclude_rid` or `moved_on_target`.
    Fails closed (raises StorageError) whenever another dataset's local dataset-manifest is missing
    or unreadable, or a compact/archive dataset lacks a local dataset-manifest."""
    moved_on_target = _verified_moved_results(db_path, target_id)
    retired_map = _retired_superseded_replacements_map(results, db_path)
    retired_exempt = _retired_superseded_exempt_for(retired_map, exclude_rid, moved_on_target)
    protected = set()
    cursor = None
    while True:
        query = {"datasets": ["1"], "limit": ["100"]}
        if cursor:
            query["cursor"] = [cursor]
        page = results.list(query)
        for item in page["items"]:
            other = item["result_id"]
            if other == exclude_rid or other in moved_on_target or other in retired_exempt:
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
    dst_base = Path(target["path"])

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
            tpath = dst_base / _archive_frames_rel(name, f)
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


def _remove_moved_sources(ds, results, jobs_dir, archive_root, *, db_path=None, target_id=None, stats=None):
    """After verified move, remove center source files of `ds` not referenced by any other un-moved dataset.

    Returns `(removed_files, freed_bytes, protected_files)` where `freed_bytes` counts ONLY files whose
    `st_nlink` was 1 right before unlink (so disk blocks were actually released on center, not kept pinned
    by another hardlink such as a legacy `datasets/` tree). When `stats` dict is provided, it is populated
    with `unlinked_files`, `unlinked_bytes`, `freed_files`, `freed_bytes`, `still_linked_files`, and
    `still_linked_bytes`.
    """
    protected = _protected_source_items(results, ds.rid, db_path=db_path, target_id=target_id)
    removed_files = 0
    unlinked_bytes = 0
    freed_files = 0
    freed_bytes = 0
    still_linked_inodes = {}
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
            ino_key = (st.st_dev, st.st_ino)
            was_last_link = st.st_nlink <= 1
            os.unlink(target)
            removed_files += 1
            unlinked_bytes += f["bytes"]
            if was_last_link:
                still_linked_inodes.pop(ino_key, None)
                freed_files += 1
                freed_bytes += f["bytes"]
            else:
                still_linked_inodes[ino_key] = f["bytes"]
        if frame_had_archive and not frame_had_protected:
            touched_archive_frames.add(name)

    # Clean up archive frame.json and empty dirs for fully moved archive frames (and empty repack subdirs).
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
        repack_dir = arch_root / "repack" / ds.rid
        if repack_dir.is_dir():
            remaining_repack = [p for p in repack_dir.rglob("*") if p.is_file()]
            if not remaining_repack:
                shutil.rmtree(repack_dir, ignore_errors=True)

    still_linked_files = len(still_linked_inodes)
    still_linked_bytes = sum(still_linked_inodes.values())
    if stats is not None:
        stats.update({
            "unlinked_files": removed_files,
            "unlinked_bytes": unlinked_bytes,
            "freed_files": freed_files,
            "freed_bytes": freed_bytes,
            "still_linked_files": still_linked_files,
            "still_linked_bytes": still_linked_bytes,
        })
    return removed_files, freed_bytes, protected_files


@contextmanager
def _defer_sigint(*, reraise=True):
    """Defer SIGINT during brief critical unlink/SQLite sections so resume & audit writes complete cleanly.
    If `reraise=True` (default) and SIGINT arrived inside the block, raises KeyboardInterrupt upon exit."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    prev = signal.getsignal(signal.SIGINT)
    if prev == signal.SIG_IGN:
        yield
        return
    received = [False]

    def _handler(signum, frame):
        received[0] = True

    signal.signal(signal.SIGINT, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, prev)
    if reraise and received[0]:
        raise KeyboardInterrupt("收到取消信号")


class _ColdDeletePartialError(StorageError):
    """Raised when cold-target deletion fails after removing zero or more files."""
    def __init__(self, message, *, removed_files=0, removed_bytes=0, protected_files=0, marker_mutated=False):
        super().__init__(message)
        self.removed_files = int(removed_files)
        self.removed_bytes = int(removed_bytes)
        self.protected_files = int(protected_files)
        self.marker_mutated = bool(marker_mutated)


class _ColdDeleteCancelled(KeyboardInterrupt):
    """Raised when cold-target deletion is cancelled via SIGINT/KeyboardInterrupt after persisting resume state."""
    def __init__(self, message, *, removed_files=0, removed_bytes=0, protected_files=0, marker_mutated=False):
        super().__init__(message)
        self.removed_files = int(removed_files)
        self.removed_bytes = int(removed_bytes)
        self.protected_files = int(protected_files)
        self.marker_mutated = bool(marker_mutated)


ADMIN_ACTORS = ("admin", "dashboard")


def _record_cold_delete_grant(db_path, job_id, rid, target_id, actor, *, guarded_replacements=None):
    """Persist an admin-confirmed authorization grant and its guarded replacement IDs for a cold delete job."""
    guards_json = (
        json.dumps(sorted(set(guarded_replacements)), ensure_ascii=False)
        if guarded_replacements is not None
        else None
    )
    with _db_tx(db_path, write=True) as db:
        db.execute(
            """INSERT OR REPLACE INTO dataset_storage_cold_delete_grants
               (job_id, result_id, target_id, actor, created_at, guarded_replacements_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (job_id, rid, target_id, actor, time.time(), guards_json),
        )


def _held_cold_delete_guards(jobs_dir, db_path, job_id, rid, target_id, actor):
    """Verify `job_id` has an exact matching admin-confirmed cold delete grant AND return the set of
    replacement result IDs actually guarded by this job's queue resources (fail-closed: returns None if invalid)."""
    if not job_id or actor not in ADMIN_ACTORS:
        return None
    with _db_tx(db_path, write=False) as db:
        try:
            row = db.execute(
                "SELECT guarded_replacements_json FROM dataset_storage_cold_delete_grants "
                "WHERE job_id=? AND result_id=? AND target_id=? AND actor=?",
                (job_id, rid, target_id, actor),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    if row is None:
        return None

    grant_guards = None
    raw_g = row["guarded_replacements_json"]
    if raw_g is not None:
        try:
            parsed = json.loads(raw_g)
            if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
                return None
            grant_guards = set(parsed)
        except ValueError:
            return None

    qpath = os.path.join(str(jobs_dir), ".queue.sqlite3")
    if not os.path.isfile(qpath):
        raise StorageError("无法读取中心作业队列数据库，无法核对冷存储删除持有的保护资源")
    uri = Path(qpath).resolve().as_uri() + "?mode=ro"
    try:
        qdb = sqlite3.connect(uri, uri=True, timeout=5)
        qdb.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise StorageError(f"无法打开中心作业队列数据库（{exc}），拒绝清理冷存储") from exc
    try:
        qrow = qdb.execute("SELECT state, spec, resources FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    except sqlite3.Error as exc:
        raise StorageError(f"无法读取作业 {job_id} 的队列资源记录（{exc}），拒绝清理冷存储") from exc
    finally:
        qdb.close()

    if qrow is None or qrow["state"] != "claimed":
        return None
    try:
        spec = json.loads(qrow["spec"]) if isinstance(qrow["spec"], str) else None
        res_list = json.loads(qrow["resources"]) if isinstance(qrow["resources"], str) else None
    except ValueError:
        return None
    expected_argv = ["--result-id", rid, "--target-id", target_id, "--mode", "delete", "--out", "@out"]
    if (
        not isinstance(spec, dict)
        or spec.get("bin") != "dataset_storage"
        or spec.get("argv") != expected_argv
        or (spec.get("actor_id") or "admin") != actor
    ):
        return None
    if not isinstance(res_list, list):
        return None
    if f"dataset-storage:{rid}:{target_id}" not in res_list:
        return None
    if not any(isinstance(r, str) and r.startswith("storage-write:") for r in res_list):
        return None
    queue_guards = {
        r[len("dataset-storage-guard:"):]
        for r in res_list
        if isinstance(r, str) and r.startswith("dataset-storage-guard:")
    }
    effective_guards = (queue_guards & grant_guards) if grant_guards is not None else queue_guards
    # Every cold-to-cold handoff guard must ALSO hold its per-version and delete-lock queue resources
    # on the destination cold target so no concurrent sync/move/delete can mutate the handoff copy.
    for g in list(effective_guards):
        if g.startswith("handoff:"):
            dst_tid = g[len("handoff:"):]
            if (
                not dst_tid
                or f"dataset-storage:{rid}:{dst_tid}" not in res_list
                or f"cold-delete-lock:{dst_tid}" not in res_list
            ):
                effective_guards.discard(g)
    return effective_guards


def _consume_cold_delete_grant(db_path, job_id):
    if not job_id:
        return
    with _db_tx(db_path, write=True) as db:
        db.execute("DELETE FROM dataset_storage_cold_delete_grants WHERE job_id=?", (job_id,))


def _cold_resume_key(rid, target_id):
    return f"cold_delete_resume:{rid}:{target_id}"


def _save_cold_delete_resume(db_path, rid, target_id, payload):
    with _db_tx(db_path, write=True) as db:
        db.execute(
            "INSERT OR REPLACE INTO dataset_storage_meta (key, value) VALUES (?, ?)",
            (_cold_resume_key(rid, target_id), json.dumps(payload, ensure_ascii=False)),
        )


def _load_cold_delete_resume(db_path, rid, target_id):
    with _db_tx(db_path, write=False) as db:
        row = db.execute(
            "SELECT value FROM dataset_storage_meta WHERE key=?",
            (_cold_resume_key(rid, target_id),),
        ).fetchone()
    if not row:
        return None
    try:
        doc = json.loads(row["value"])
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _record_storage_op_only(db_path, record):
    """Insert an audit row into dataset_storage_ops without mutating dataset_storage_locations."""
    rt_files = int(record.get("removed_target_files") or 0)
    rt_bytes = int(record.get("removed_target_bytes") or 0)
    with _db_tx(db_path, write=True) as db:
        db.execute(
            """INSERT INTO dataset_storage_ops (
                   op_id, result_id, target_id, target_name, mode, at, actor, job_id, status, verified,
                   actual_files, expected_files, actual_bytes, expected_bytes,
                   removed_source_files, removed_source_bytes, protected_files,
                   removed_target_files, removed_target_bytes, error
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                secrets.token_hex(8), record["result_id"], record["target_id"], record["target_name"],
                record["mode"], record["updated_at"], record.get("actor") or "admin",
                record.get("job_id") or "", record["status"], 1 if record["verified"] else 0,
                record["actual_files"], record["expected_files"], record["actual_bytes"], record["expected_bytes"],
                record["removed_source_files"], record["removed_source_bytes"], record["protected_files"],
                rt_files, rt_bytes, record["error"],
            ),
        )


def _safe_component(name, label="路径段"):
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or "\x00" in name or name in (".", ".."):
        raise StorageError(f"非法的{label}：{name!r}")
    return name


def _open_dir_nofollow(parent_fd, name):
    """Open child directory `name` under `parent_fd` with O_NOFOLLOW and verify inode stability (Python 3.10 safe)."""
    _safe_component(name, "目录名")
    st = os.lstat(name, dir_fd=parent_fd)
    if not stat.S_ISDIR(st.st_mode):
        raise StorageError(f"路径 {name} 不是普通目录（发现符号链接或非常规文件），拒绝继续")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        if not os.path.samestat(st, os.fstat(fd)):
            raise StorageError(f"目录 {name} 在打开期间被替换，拒绝继续")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_cold_target_root(target_path, target_name):
    """Open configured cold target directory and return `(root_fd, root_stat)`."""
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(target_path), flags)
    except OSError as exc:
        raise StorageError(f"冷存储目标 {target_name} 根目录不可访问（{exc.strerror or exc}）") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise StorageError(f"冷存储目标 {target_name} 根路径不是目录")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _verify_cold_root_unchanged(target_path, root_stat, target_name):
    try:
        cur = os.stat(str(target_path))
    except OSError as exc:
        raise StorageError(f"冷存储目标 {target_name} 根目录状态不可读（{exc.strerror or exc}）") from exc
    if not os.path.samestat(root_stat, cur):
        raise StorageError(f"冷存储目标 {target_name} 根目录在操作期间被替换或重新挂载，拒绝继续")


def _cold_frames_txt_present(target_path, rid):
    """Return True if `<target_path>/datasets/<rid>/frames.txt` exists as a regular non-symlink file.
    Raises StorageError if any component along the path is a symlink or unexpected file type."""
    _safe_component(rid, "版本 ID")
    root_fd = None
    ds_fd = None
    rid_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
        try:
            root_fd = os.open(str(target_path), flags)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StorageError(f"无法检查冷存储目录：{exc.strerror or exc}") from exc
        try:
            ds_fd = _open_dir_nofollow(root_fd, "datasets")
        except FileNotFoundError:
            return False
        try:
            rid_fd = _open_dir_nofollow(ds_fd, rid)
        except FileNotFoundError:
            return False
        try:
            st = os.lstat("frames.txt", dir_fd=rid_fd)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(st.st_mode):
            raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 不是普通文件，拒绝继续")
        return True
    finally:
        for fd in (rid_fd, ds_fd, root_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _storage_arg(argv, flag):
    for i, v in enumerate(argv or ()):
        if v == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def _active_storage_jobs_from_queue(jobs_dir, *, exclude_job_id=None):
    """Read active dataset_storage jobs directly from `<jobs_dir>/.queue.sqlite3` (read-only, fail-closed)."""
    qpath = os.path.join(str(jobs_dir), ".queue.sqlite3")
    if not os.path.isfile(qpath):
        raise StorageError("无法读取中心作业队列数据库，为防并发冲突拒绝清理冷存储")
    uri = Path(qpath).resolve().as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5)
        db.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise StorageError(f"无法打开中心作业队列数据库（{exc}），拒绝清理冷存储") from exc
    try:
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        rows = db.execute(
            f"SELECT job_id, state, spec FROM jobs WHERE state IN ({placeholders})",
            ACTIVE_STATES,
        ).fetchall()
    except sqlite3.Error as exc:
        raise StorageError(f"无法读取中心作业队列（{exc}），拒绝清理冷存储") from exc
    finally:
        db.close()

    out = []
    for row in rows:
        jid = row["job_id"]
        if exclude_job_id is not None and jid == exclude_job_id:
            continue
        try:
            spec = json.loads(row["spec"]) if isinstance(row["spec"], str) else {}
        except ValueError as exc:
            raise StorageError(f"作业队列记录 {jid} 无法解析，拒绝清理冷存储") from exc
        if spec.get("bin") != "dataset_storage":
            continue
        argv = spec.get("argv") or []
        out.append({
            "job_id": jid,
            "queue_state": row["state"],
            "result_id": _storage_arg(argv, "--result-id"),
            "target_id": _storage_arg(argv, "--target-id"),
            "mode": _storage_arg(argv, "--mode"),
        })
    return out


def _required_replica_targets(targets):
    """Return required `role='replica'` targets that replacement versions must be synced+verified on.
    Prefers `auto_sync=True` replica targets when any are configured; otherwise requires all replica targets."""
    replicas = [t for t in (targets or ()) if t.get("role") == "replica"]
    auto_replicas = [t for t in replicas if t.get("auto_sync")]
    return auto_replicas or replicas


def _terminal_replacements(results, rid):
    """Walk the supersession DAG forward from `rid` using 3-color DFS.
    Returns `(is_superseded, terminal_ids, err_code, err_msg)`. Fails closed on cycles or missing results."""
    with results._db() as db:
        rows = db.execute(
            "SELECT result_id, superseded_id FROM supersessions ORDER BY added_at, result_id"
        ).fetchall()
    sup_by = {}
    for new_id, old_id in rows:
        lst = sup_by.setdefault(old_id, [])
        if new_id not in lst:
            lst.append(new_id)

    direct = sup_by.get(rid) or []
    if not direct:
        return False, [], "cold_delete_not_superseded", "该版本尚未被新版本取代，不能从冷存储删除"

    # 3-color DFS: 0=unvisited, 1=visiting (on stack), 2=done. Setting rid=1 catches cycles back to rid.
    # Every intermediate and terminal node on every reachable path MUST be a registered dataset.
    color = {rid: 1}
    terminals = set()
    cycle_found = [False]
    missing = [None]
    non_dataset = [None]

    def dfs(node):
        if cycle_found[0] or missing[0] is not None or non_dataset[0] is not None:
            return
        st = color.get(node, 0)
        if st == 1:
            cycle_found[0] = True
            return
        if st == 2:
            return
        try:
            node_manifest = results.manifest(node)
        except ResultError:
            missing[0] = node
            return
        if not node_manifest.get("dataset"):
            non_dataset[0] = node
            return
        color[node] = 1
        nxts = sup_by.get(node) or []
        if not nxts:
            terminals.add(node)
        else:
            for nxt in nxts:
                dfs(nxt)
        color[node] = 2

    for nxt in direct:
        dfs(nxt)

    if cycle_found[0]:
        return True, [], "cold_delete_replacement_invalid", "取代链存在循环，无法确认有效替代版本"
    if missing[0] is not None:
        return True, [], "cold_delete_replacement_invalid", f"取代链中的替代版本 {missing[0]} 不存在，无法确认替代关系"
    if non_dataset[0] is not None:
        return True, [], "cold_delete_replacement_invalid", f"取代链中的节点 {non_dataset[0]} 不是数据集，无法确认有效替代关系"
    if not terminals:
        return True, [], "cold_delete_replacement_invalid", "未能找到最终生效的替代版本"
    return True, sorted(terminals), None, None


def _verify_replica_live(ds, target, *, ssh_timeout_s=30):
    """Actively verify that `ds` is currently present and size-verified on replica `target`.
    Returns `(ok, detail_message)`. Always fails closed on missing files, symlinks, size mismatches,
    or probe/SSH errors, and never leaks internal paths, hostnames, or credentials."""
    available, reason = _target_availability(target)
    if not available:
        return False, reason or f"副本目标 {target['name']} 当前不可用"

    rid = ds.rid
    kind = target["kind"]
    layout = target["layout"]

    if kind == "directory":
        if layout == "dataset_tar":
            expected = _expected_dataset_tar_map(ds)
            if not expected:
                return False, f"替代版本 {rid} 清单为空"
            safe_root = None
            try:
                safe_root = SafeRoot(target["path"])
                for rel, exp_size in expected.items():
                    try:
                        stream = safe_root.open_file(f"{rid}/{rel}")
                    except (FileNotFoundError, OSError, ValueError):
                        return False, f"替代版本 {rid} 在副本 {target['name']} 上缺少或无法读取文件（如 {rel}）"
                    try:
                        actual_size = os.fstat(stream.fileno()).st_size
                    finally:
                        stream.close()
                    if actual_size != exp_size:
                        return False, f"替代版本 {rid} 在副本 {target['name']} 上文件大小不符（{rel}）"
                return True, None
            except (OSError, ValueError):
                return False, f"无法读取副本 {target['name']} 目录以核对替代版本 {rid}"
            finally:
                if safe_root is not None:
                    safe_root.close()

        if layout == "archive_frames":
            root_fd = None
            try:
                root_fd, _ = _open_cold_target_root(target["path"], target["name"])
                _read_cold_frames_txt_verified(root_fd, rid, ds)
                frames_fd = _open_dir_nofollow(root_fd, "frames")
                try:
                    for name, (_, files) in ds.frames.items():
                        _safe_component(name, "帧目录名")
                        frame_fd = _open_dir_nofollow(frames_fd, name)
                        try:
                            fj_st = os.lstat("frame.json", dir_fd=frame_fd)
                            if not stat.S_ISREG(fj_st.st_mode) or fj_st.st_size <= 0:
                                return False, f"替代版本 {rid} 在副本 {target['name']} 上缺少有效 frame.json"
                            for f in files:
                                _check_cold_rel_matches(root_fd, _archive_frames_rel(name, f), f["bytes"])
                        finally:
                            os.close(frame_fd)
                finally:
                    os.close(frames_fd)
                return True, None
            except (FileNotFoundError, StorageError, OSError, ValueError):
                return False, f"替代版本 {rid} 在副本 {target['name']} 上未通过当前在盘核对"
            finally:
                if root_fd is not None:
                    os.close(root_fd)

        return False, f"副本目标 {target['name']} 布局 {layout} 不支持在线核对"

    if kind == "ssh_tar":
        expected = _expected_dataset_tar_map(ds)
        if not expected:
            return False, f"替代版本 {rid} 清单为空"
        clean_rid = _safe_version_dirname(rid)
        ssh_cmd = _ssh_base_cmd(target)
        remote_dir = target["remote_dir"]
        if target["verify_shell"] == "powershell":
            win_dir = (remote_dir.replace("/", "\\").rstrip("\\") + "\\" + clean_rid).replace("'", "''")
            ps_script = (
                "$ErrorActionPreference = 'Stop'; "
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                f"$item = Get-Item -LiteralPath '{win_dir}' -Force; "
                "if (-not $item.PSIsContainer -or $item.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) { exit 3 }; "
                "$r = $item.FullName.TrimEnd('\\'); "
                "$q = [System.Collections.Generic.Queue[string]]::new(); $q.Enqueue($r); "
                "while ($q.Count -gt 0) { "
                "$d = $q.Dequeue(); "
                "Get-ChildItem -LiteralPath $d -Force | ForEach-Object { "
                "if ($_.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) { return }; "
                "if ($_.PSIsContainer) { $q.Enqueue($_.FullName) } "
                "else { $rel = $_.FullName.Substring($r.Length + 1).Replace('\\', '/'); "
                "[Console]::Out.WriteLine(\"$($_.Length)`t$rel\") } } }"
            )
            encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
            verify_cmd = f"powershell -NoProfile -EncodedCommand {encoded}"
        else:
            remote_target = remote_dir.rstrip("/") + "/" + clean_rid
            py_verify = (
                "import os, sys; root=sys.argv[1]\n"
                "if os.path.islink(root) or not os.path.isdir(root): sys.exit(3)\n"
                "for r, ds, fs in os.walk(root, followlinks=False):\n"
                " ds[:] = [d for d in ds if not os.path.islink(os.path.join(r, d))]\n"
                " for f in fs:\n"
                "  p=os.path.join(r, f)\n"
                "  if os.path.islink(p) or not os.path.isfile(p): continue\n"
                "  rel=os.path.relpath(p, root).replace(os.sep, '/')\n"
                "  print(f'{os.path.getsize(p)}\\t{rel}')\n"
            )
            verify_cmd = f"python3 -c {shlex.quote(py_verify)} {shlex.quote(remote_target)}"
        try:
            check = subprocess.run(
                [*ssh_cmd, verify_cmd],
                capture_output=True, text=True, timeout=ssh_timeout_s,
            )
        except subprocess.TimeoutExpired:
            return False, f"在线核对副本 {target['name']} 上的替代版本 {rid} 超时，为防误删拒绝清理冷存储"
        except OSError:
            return False, f"无法连接副本 {target['name']} 核对替代版本 {rid}，为防误删拒绝清理冷存储"
        if check.returncode != 0:
            return False, f"替代版本 {rid} 在副本 {target['name']} 上不存在或无法完成在线核对（退出码 {check.returncode}）"
        try:
            actual = _parse_remote_inventory(check.stdout)
        except StorageError:
            return False, f"副本 {target['name']} 在线核对返回格式异常，拒绝清理冷存储"
        res = _compare_manifest_files(expected, actual)
        if not res["verified"]:
            return False, (
                f"替代版本 {rid} 在副本 {target['name']} 上文件不完整"
                f"（匹配 {res['actual_files']}/{res['expected_files']}，缺失 {res['missing_count']}，大小不符 {res['size_mismatch_count']}）"
            )
        return True, None

    return False, f"不支持在线核对副本类型 {kind}"


def _read_cold_frames_txt_verified(root_fd, rid, ds):
    """Verify `<root>/datasets/<rid>/frames.txt` exists as a regular non-symlink file whose frame list matches `ds.frames`.
    Returns `marker_stat` (`os.stat_result`) or raises StorageError."""
    _safe_component(rid, "版本 ID")
    ds_fd = None
    rid_fd = None
    try:
        try:
            ds_fd = _open_dir_nofollow(root_fd, "datasets")
            rid_fd = _open_dir_nofollow(ds_fd, rid)
            st = os.lstat("frames.txt", dir_fd=rid_fd)
        except FileNotFoundError as exc:
            raise StorageError(
                f"冷存储目标上未找到版本 {rid} 的登记文件 datasets/{rid}/frames.txt（可能冷盘未挂载或卷不匹配），拒绝继续"
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 不是普通文件，拒绝继续")
        if st.st_size > (16 << 20):
            raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 超过 16 MiB，拒绝继续")
        ff = os.open("frames.txt", os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=rid_fd)
        with os.fdopen(ff, "rb") as fh:
            mst = os.fstat(fh.fileno())
            if not os.path.samestat(st, mst):
                raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 在读取期间被替换，拒绝继续")
            raw = fh.read()
        try:
            marker_frames = {ln.strip() for ln in raw.decode("utf-8").splitlines() if ln.strip()}
        except UnicodeDecodeError as exc:
            raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 无法按 UTF-8 解析，拒绝继续") from exc
        if marker_frames != set(ds.frames.keys()):
            raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 的帧集合与版本清单不一致，拒绝继续")
        return mst
    finally:
        if rid_fd is not None:
            os.close(rid_fd)
        if ds_fd is not None:
            os.close(ds_fd)


def _check_cold_rel_matches(root_fd, rel, expected_bytes):
    """Verify `<root>/<rel>` exists as a regular non-symlink with exact `expected_bytes` (step-by-step nofollow)."""
    clean = relative_path(rel)
    parts = clean.split("/")
    if len(parts) < 2:
        raise StorageError(f"非法的冷存储文件路径：{rel!r}")
    for seg in parts:
        _safe_component(seg, "冷存储路径段")
    opened = []
    cur_fd = root_fd
    try:
        try:
            for seg in parts[:-1]:
                nxt = _open_dir_nofollow(cur_fd, seg)
                opened.append(nxt)
                cur_fd = nxt
            st = os.lstat(parts[-1], dir_fd=cur_fd)
        except FileNotFoundError as exc:
            raise StorageError(
                f"冷存储卷缺少预期文件 {clean}（可能冷盘未挂载或卷内容不一致），拒绝继续"
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            raise StorageError(
                f"冷存储路径 {clean} 不是普通文件（符号链接或特殊文件），拒绝继续"
            )
        if st.st_size != expected_bytes:
            raise StorageError(
                f"冷存储文件 {clean} 大小不符"
                f"（实际 {st.st_size} B，清单声明 {expected_bytes} B），拒绝继续"
            )
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _stat_cold_rel_exists(root_fd, rel):
    """True if `<root>/<rel>` still exists via nofollow traversal; False on FileNotFoundError."""
    clean = relative_path(rel)
    parts = clean.split("/")
    opened = []
    cur_fd = root_fd
    try:
        for seg in parts[:-1]:
            nxt = _open_dir_nofollow(cur_fd, seg)
            opened.append(nxt)
            cur_fd = nxt
        os.lstat(parts[-1], dir_fd=cur_fd)
        return True
    except FileNotFoundError:
        return False
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _check_cold_file_matches(frames_fd, name, rel_in_frame, expected_bytes):
    """Verify `<frames>/<name>/<tier>/<file>` exists as regular non-symlink with exact `expected_bytes`."""
    _safe_component(name, "帧目录名")
    parts = rel_in_frame.split("/")
    if len(parts) != 2:
        raise StorageError(f"非法的冷存储帧文件路径：{rel_in_frame!r}")
    tier, filename = _safe_component(parts[0], "档位目录名"), _safe_component(parts[1], "文件名")
    frame_fd = None
    tier_fd = None
    try:
        try:
            frame_fd = _open_dir_nofollow(frames_fd, name)
            tier_fd = _open_dir_nofollow(frame_fd, tier)
            st = os.lstat(filename, dir_fd=tier_fd)
        except FileNotFoundError as exc:
            raise StorageError(
                f"冷存储卷缺少预期文件 frames/{name}/{tier}/{filename}（可能冷盘未挂载或卷内容不一致），拒绝继续"
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            raise StorageError(
                f"冷存储路径 frames/{name}/{tier}/{filename} 不是普通文件（符号链接或特殊文件），拒绝继续"
            )
        if st.st_size != expected_bytes:
            raise StorageError(
                f"冷存储文件 frames/{name}/{tier}/{filename} 大小不符"
                f"（实际 {st.st_size} B，清单声明 {expected_bytes} B），拒绝继续"
            )
    finally:
        if tier_fd is not None:
            os.close(tier_fd)
        if frame_fd is not None:
            os.close(frame_fd)


def _verify_cold_version_on_disk(root_fd, root_stat, db_path, target, rid, ds, cold_loc):
    """Verify the mounted cold volume actually holds version `rid` (distinguishing a genuine copy,
    same-volume partial-delete resume, or same-volume pending-audit finalization from an unmounted /
    swapped empty mountpoint). Raises StorageError fail-closed on any mismatch."""
    try:
        frames_fd = _open_dir_nofollow(root_fd, "frames")
    except FileNotFoundError as exc:
        raise StorageError(
            f"冷存储目标 {target['name']} 缺少 frames 目录（可能冷盘未挂载或挂载点为空），拒绝标记已删除"
        ) from exc
    try:
        frames_stat = os.fstat(frames_fd)
        resume_meta = _load_cold_delete_resume(db_path, rid, target["id"])
        resume_phase = (resume_meta or {}).get("phase")
        already_deleted = bool(cold_loc and cold_loc.get("status") == "deleted" and cold_loc.get("verified"))

        # Pending final audit / marker-removal checkpoint on this exact volume (e.g. final SQLite write failed
        # after frames.txt was already removed, or process died right around marker unlink).
        if not already_deleted and resume_meta and resume_phase in ("removing_marker", "finalize_audit"):
            if (
                resume_meta.get("root_dev") != root_stat.st_dev
                or resume_meta.get("root_ino") != root_stat.st_ino
                or resume_meta.get("frames_dev") != frames_stat.st_dev
                or resume_meta.get("frames_ino") != frames_stat.st_ino
            ):
                raise StorageError(
                    f"冷存储目标 {target['name']} 的卷或 frames 目录身份与待补记删除状态不一致（可能冷盘已掉挂载或换卷），拒绝继续"
                )
            try:
                marker_stat = _read_cold_frames_txt_verified(root_fd, rid, ds)
            except StorageError as exc:
                if "未找到版本" not in str(exc):
                    raise
                # Marker already removed on this verified volume -> finalize-only resume!
                return {
                    "marker_stat": None,
                    "frames_stat": frames_stat,
                    "is_resume": True,
                    "finalize_only": True,
                    "resume_meta": resume_meta,
                }
            # If we already recorded finalize_audit (marker was already removed), its reappearance is unexpected.
            if resume_phase == "finalize_audit":
                raise StorageError(
                    f"冷存储登记文件 datasets/{rid}/frames.txt 在待补记状态下重新出现，拒绝继续"
                )
            # Marker still exists in removing_marker phase -> verify exact marker inode before continuing.
            if (
                resume_meta.get("marker_dev") != marker_stat.st_dev
                or resume_meta.get("marker_ino") != marker_stat.st_ino
            ):
                raise StorageError(
                    f"冷存储登记文件 datasets/{rid}/frames.txt 身份与中断前不一致，拒绝继续"
                )
            return {
                "marker_stat": marker_stat,
                "frames_stat": frames_stat,
                "is_resume": True,
                "finalize_only": False,
                "resume_meta": resume_meta,
            }

        marker_stat = _read_cold_frames_txt_verified(root_fd, rid, ds)
        has_active_deleting_resume = bool(
            not already_deleted
            and resume_meta
            and resume_phase in (None, "deleting_files")
        )
        is_resume = bool(
            (cold_loc and cold_loc.get("status") == "failed" and cold_loc.get("mode") == "delete")
            or has_active_deleting_resume
        )
        if is_resume:
            if not resume_meta:
                raise StorageError(
                    f"冷存储版本 {rid} 缺少中断续删的卷身份记录，无法确认是否在同一冷盘上，拒绝继续"
                )
            if (
                resume_meta.get("root_dev") != root_stat.st_dev
                or resume_meta.get("root_ino") != root_stat.st_ino
                or resume_meta.get("marker_dev") != marker_stat.st_dev
                or resume_meta.get("marker_ino") != marker_stat.st_ino
                or (
                    resume_meta.get("frames_dev") is not None
                    and (
                        resume_meta.get("frames_dev") != frames_stat.st_dev
                        or resume_meta.get("frames_ino") != frames_stat.st_ino
                    )
                )
            ):
                raise StorageError(
                    f"冷存储目标 {target['name']} 的卷或登记文件身份与中断前不一致（可能冷盘已掉挂载或换卷），拒绝继续"
                )
            remaining = resume_meta.get("remaining_files")
            if not isinstance(remaining, list):
                raise StorageError(f"冷存储版本 {rid} 的续删状态损坏，拒绝继续")
            by_rel = {}
            for name, (_, files) in ds.frames.items():
                for f in files:
                    rel = _archive_frames_rel(name, f)
                    by_rel[rel] = f["bytes"]
            for rel in remaining:
                exp_bytes = by_rel.get(rel)
                if exp_bytes is None:
                    raise StorageError(f"冷存储版本 {rid} 的续删清单包含未知路径 {rel}，拒绝继续")
                _check_cold_rel_matches(root_fd, rel, exp_bytes)
            return {
                "marker_stat": marker_stat,
                "frames_stat": frames_stat,
                "is_resume": True,
                "finalize_only": False,
                "resume_meta": resume_meta,
            }

        if cold_loc and cold_loc.get("status") in ("synced", "moved") and bool(cold_loc.get("verified")):
            # Fresh verified copy on cold: EVERY declared file must exist on the mounted volume.
            for name, (_, files) in ds.frames.items():
                for f in files:
                    _check_cold_rel_matches(root_fd, _archive_frames_rel(name, f), f["bytes"])
            return {
                "marker_stat": marker_stat,
                "frames_stat": frames_stat,
                "is_resume": False,
                "finalize_only": False,
                "resume_meta": None,
            }

        # Untracked on-disk copy (datasets/<rid>/frames.txt present) or prior failed sync/move:
        # require at least one manifest file actually present on this volume (never an empty frames/ stub).
        found_any = False
        for name, (_, files) in ds.frames.items():
            for f in files:
                try:
                    _check_cold_rel_matches(root_fd, _archive_frames_rel(name, f), f["bytes"])
                    found_any = True
                    break
                except StorageError as exc:
                    if "缺少预期文件" in str(exc):
                        continue
                    raise
            if found_any:
                break
        if not found_any:
            raise StorageError(
                f"冷存储目标 {target['name']} 上未找到版本 {rid} 的任何帧文件（可能冷盘未挂载或卷不匹配），拒绝标记已删除"
            )
        return {
            "marker_stat": marker_stat,
            "frames_stat": frames_stat,
            "is_resume": False,
            "finalize_only": False,
            "resume_meta": None,
        }
    finally:
        os.close(frames_fd)


def _center_presence_strict(ds, jobs_dir, archive_root):
    """Strict on-disk center verification via SafeRoot (O_NOFOLLOW + S_ISREG + exact bytes, NEVER cold fallback)."""
    expected_files = 0
    expected_bytes = 0
    present_files = 0
    present_bytes = 0
    arch_safe = SafeRoot(archive_root) if (archive_root and os.path.isdir(archive_root)) else None
    jobs_safe = SafeRoot(jobs_dir) if (jobs_dir and os.path.isdir(jobs_dir)) else None
    try:
        for _, files in ds.frames.values():
            for f in files:
                expected_files += 1
                expected_bytes += f["bytes"]
                try:
                    if f["job"] is None:
                        if arch_safe is None:
                            continue
                        stream = arch_safe.open_file(f["path"])
                    else:
                        if jobs_safe is None:
                            continue
                        stream = jobs_safe.open_file(f"{f['job']}/out/{f['path']}")
                except (FileNotFoundError, OSError, ValueError):
                    continue
                try:
                    if os.fstat(stream.fileno()).st_size == f["bytes"]:
                        present_files += 1
                        present_bytes += f["bytes"]
                finally:
                    stream.close()
    finally:
        if arch_safe is not None:
            arch_safe.close()
        if jobs_safe is not None:
            jobs_safe.close()

    if expected_files == 0:
        status = "absent"
    elif present_files == expected_files and present_bytes == expected_bytes:
        status = "present"
    elif present_files > 0:
        status = "partial"
    else:
        status = "absent"
    return {
        "status": status,
        "verified": status == "present",
        "present_files": present_files,
        "expected_files": expected_files,
        "present_bytes": present_bytes,
        "expected_bytes": expected_bytes,
    }


def _center_archive_files_complete_strict(ds, archive_root):
    """Return `(has_archive_files, all_present_on_center)` using SafeRoot (O_NOFOLLOW + S_ISREG + exact size)."""
    archive_items = []
    for _, files in ds.frames.values():
        for f in files:
            if f["job"] is None:
                archive_items.append(f)
    if not archive_items:
        return False, True
    if not archive_root or not os.path.isdir(archive_root):
        return True, False
    arch_safe = None
    try:
        arch_safe = SafeRoot(archive_root)
    except OSError:
        return True, False
    try:
        for f in archive_items:
            try:
                stream = arch_safe.open_file(f["path"])
            except (FileNotFoundError, OSError, ValueError):
                return True, False
            try:
                if os.fstat(stream.fileno()).st_size != f["bytes"]:
                    return True, False
            finally:
                stream.close()
        return True, True
    finally:
        arch_safe.close()


def _find_verified_handoff_cold_target(
    db_path, targets, source_target, rid, ds, active_jobs, *,
    locations_by_pair=None, strict_disk=True, verify_live=False, dedup_per_dataset=None,
):
    """Return another disjoint `role='cold', kind='directory', layout='archive_frames'` target that
    holds a verified copy of `rid` (and passes live on-disk verification when `verify_live=True`)
    with no conflicting active storage job on that destination target. Always fails closed."""
    if not targets or not _is_cold_archive_delete_target(source_target):
        return None
    source_id = source_target["id"]
    source_disk_members = set(_disk_component_for_list(targets, source_target))
    try:
        source_dev = os.stat(source_target["path"]).st_dev
    except OSError:
        return None

    def _get_loc(result_id, target_id):
        if locations_by_pair is not None:
            return locations_by_pair.get((result_id, target_id))
        with _db_tx(db_path, write=False) as db:
            row = db.execute(
                "SELECT * FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                (result_id, target_id),
            ).fetchone()
        return dict(row) if row else None

    counts = _expected_counts(ds) if ds is not None else None
    if counts is not None and counts["data_files"] <= 0:
        return None

    for dst in targets:
        dst_id = dst["id"]
        if dst_id == source_id or not _is_cold_archive_delete_target(dst):
            continue
        if dst_id in source_disk_members:
            continue
        available, _ = _target_availability(dst)
        if not available:
            continue
        try:
            dst_dev = os.stat(dst["path"]).st_dev
        except OSError:
            continue
        if dst_dev == source_dev:
            continue
        # Fail closed if ANY delete job is active on `dst` (could unlink shared frames)
        # or if ANY storage job is active for `(rid, dst_id)`.
        if any(
            (aj.get("target_id") == dst_id and aj.get("mode") == "delete")
            or (aj.get("result_id") == rid and aj.get("target_id") == dst_id)
            for aj in (active_jobs or ())
        ):
            continue
        dloc = _get_loc(rid, dst_id)
        if not dloc or dloc.get("status") not in ("synced", "moved") or not bool(dloc.get("verified")):
            continue
        if counts is not None:
            if (
                dloc.get("actual_files") != counts["archive_frame_files"]
                or dloc.get("expected_files") != counts["archive_frame_files"]
                or dloc.get("actual_bytes") != counts["data_bytes"]
                or dloc.get("expected_bytes") != counts["data_bytes"]
            ):
                continue
        else:
            if (
                dloc.get("expected_files") is None
                or dloc.get("actual_files") != dloc.get("expected_files")
                or dloc.get("actual_bytes") != dloc.get("expected_bytes")
            ):
                continue
            entry = (dedup_per_dataset or {}).get(rid)
            if entry is not None and dloc.get("expected_bytes") != entry.get("expected_bytes"):
                continue
        if verify_live:
            if ds is None:
                continue
            live_ok, _ = _verify_replica_live(ds, dst)
            if not live_ok:
                continue
        return dst
    return None


def _evaluate_cold_delete_preconditions(
    results, db_path, targets, target, rid, jobs_dir, archive_root, *,
    active_jobs=None, exclude_job_id=None, dedup_per_dataset=None, strict_disk=True,
    locations_by_pair=None, verify_cold_disk=False, verify_replica_live=False,
    verify_replica_live_local_only=False, ssh_timeout_s=30, root_fd=None, root_stat=None,
):
    """Evaluate ALL fail-closed preconditions for deleting dataset version `rid` from cold `archive_frames` target.
    Returns dict with keys: eligible, code, reason, replacements, required_replicas, handoff_cold_target, cold_disk_state."""
    def _deny(code, reason, replacements=()):
        return {
            "eligible": False,
            "code": code,
            "reason": reason,
            "replacements": list(replacements),
            "required_replicas": [],
            "handoff_cold_target": None,
            "cold_disk_state": None,
        }

    if not _is_cold_archive_delete_target(target):
        return _deny("storage_delete_unsupported", f"存储目标 {target['name']} 不支持冷存储按版本删除")
    available, unavail_reason = _target_availability(target)
    if not available:
        return _deny("storage_target_unavailable", unavail_reason or f"存储目标 {target['name']} 当前不可用")

    try:
        src_manifest = results.manifest(rid)
    except ResultError as exc:
        return _deny(exc.code, str(exc))
    if not src_manifest.get("dataset"):
        return _deny("not_a_dataset", "该结果不是数据集")

    ds = None
    if strict_disk or verify_cold_disk:
        try:
            ds = dataset_download.Dataset(results, rid)
            counts = _expected_counts(ds)
        except (ResultError, OSError, ValueError) as exc:
            return _deny("cold_delete_manifest_unreadable", f"无法读取待删版本 {rid} 的数据集清单：{exc}")
        if counts["data_files"] <= 0:
            return _deny("cold_delete_manifest_unreadable", f"待删版本 {rid} 的数据集清单没有有效数据文件")

    def _get_loc(result_id, target_id):
        if locations_by_pair is not None:
            return locations_by_pair.get((result_id, target_id))
        with _db_tx(db_path, write=False) as db:
            row = db.execute(
                "SELECT * FROM dataset_storage_locations WHERE result_id=? AND target_id=?",
                (result_id, target_id),
            ).fetchone()
        return dict(row) if row else None

    cold_loc = _get_loc(rid, target["id"])
    already_deleted = bool(cold_loc and cold_loc.get("status") == "deleted" and cold_loc.get("verified"))
    loc_present = bool(cold_loc and cold_loc["status"] in ("synced", "moved", "failed"))
    if strict_disk or not loc_present:
        try:
            disk_present = _cold_frames_txt_present(target["path"], rid)
        except StorageError as exc:
            return _deny("cold_delete_target_invalid", str(exc))
    else:
        disk_present = False
    resume_pending = False
    if not (loc_present or disk_present) and not already_deleted:
        rm = _load_cold_delete_resume(db_path, rid, target["id"])
        if rm and rm.get("phase") in ("removing_marker", "finalize_audit"):
            resume_pending = True
    if not (loc_present or disk_present or resume_pending):
        return _deny("cold_delete_not_present", f"版本 {rid} 当前不在冷存储目标 {target['name']} 上")

    cold_disk_state = None
    if verify_cold_disk:
        own_root = root_fd is None
        cur_root_fd, cur_root_stat = root_fd, root_stat
        try:
            if own_root:
                cur_root_fd, cur_root_stat = _open_cold_target_root(target["path"], target["name"])
            cold_disk_state = _verify_cold_version_on_disk(
                cur_root_fd, cur_root_stat, db_path, target, rid, ds, cold_loc
            )
        except StorageError as exc:
            return _deny("cold_delete_target_unverified", str(exc))
        finally:
            if own_root and cur_root_fd is not None:
                os.close(cur_root_fd)

    if active_jobs is None:
        try:
            active_jobs = _active_storage_jobs_from_queue(jobs_dir, exclude_job_id=exclude_job_id)
        except StorageError as exc:
            return _deny("cold_delete_queue_unreadable", str(exc))

    def _try_handoff_or_deny(code, reason, reps=()):
        # Corrupt/cyclic supersession metadata must never fall through to handoff.
        if code != "cold_delete_replacement_invalid":
            handoff_dst = _find_verified_handoff_cold_target(
                db_path, targets, target, rid, ds, active_jobs,
                locations_by_pair=locations_by_pair,
                strict_disk=strict_disk,
                verify_live=(verify_replica_live or verify_replica_live_local_only),
                dedup_per_dataset=dedup_per_dataset,
            )
            if handoff_dst is not None:
                return {
                    "eligible": True,
                    "code": None,
                    "reason": None,
                    "replacements": [],
                    "required_replicas": [],
                    "handoff_cold_target": handoff_dst["id"],
                    "cold_disk_state": cold_disk_state,
                }
        return _deny(code, reason, reps)

    is_sup, replacements, sup_code, sup_err = _terminal_replacements(results, rid)
    if not is_sup or sup_code is not None:
        return _try_handoff_or_deny(
            sup_code or "cold_delete_not_superseded",
            sup_err or "该版本尚未被新版本取代",
        )

    required_replicas = _required_replica_targets(targets)
    if not required_replicas:
        return _try_handoff_or_deny(
            "cold_delete_no_replica_target",
            "中心未配置任何副本目标（role=replica），无法确认替代版本已有独立副本，拒绝删除冷存储",
            replacements,
        )

    for rep in replacements:
        try:
            rep_manifest = results.manifest(rep)
        except ResultError as exc:
            return _deny("cold_delete_replacement_invalid", f"无法读取替代版本 {rep}：{exc}", replacements)
        if not rep_manifest.get("dataset"):
            return _deny("cold_delete_replacement_invalid", f"替代结果 {rep} 不是数据集", replacements)

        rep_ds = None
        if strict_disk:
            try:
                rep_ds = dataset_download.Dataset(results, rep)
                rep_counts = _expected_counts(rep_ds)
            except (ResultError, OSError, ValueError) as exc:
                return _deny("cold_delete_replacement_invalid", f"无法读取替代版本 {rep} 的清单：{exc}", replacements)
            if rep_counts["data_files"] <= 0:
                return _deny("cold_delete_replacement_invalid", f"替代版本 {rep} 没有有效数据文件", replacements)
            center_state = _center_presence_strict(rep_ds, jobs_dir, archive_root)
            if not center_state["verified"]:
                return _try_handoff_or_deny(
                    "cold_delete_replacement_unverified_center",
                    f"替代版本 {rep} 在中心未完成在盘校验（当前 {center_state['present_files']}/{center_state['expected_files']}）",
                    replacements,
                )
            rep_expected_bytes = rep_counts["data_bytes"]
        else:
            entry = (dedup_per_dataset or {}).get(rep)
            if (
                not entry
                or entry.get("status") != "present"
                or (entry.get("expected_files") or 0) <= 0
                or entry.get("present_files") != entry.get("expected_files")
                or entry.get("present_bytes") != entry.get("expected_bytes")
            ):
                return _try_handoff_or_deny(
                    "cold_delete_replacement_unverified_center",
                    f"替代版本 {rep} 在中心未完成在盘校验",
                    replacements,
                )
            rep_counts = None
            rep_expected_bytes = entry["expected_bytes"]

        # Fail closed if replacement is currently being moved off center.
        for aj in active_jobs:
            if aj.get("result_id") == rep and aj.get("mode") == "move":
                return _try_handoff_or_deny(
                    "cold_delete_replacement_replica_busy",
                    f"替代版本 {rep} 正在执行挪动作业 {aj.get('job_id') or ''}，暂不能删除冷存储旧版",
                    replacements,
                )

        for rt in required_replicas:
            for aj in active_jobs:
                if aj.get("result_id") == rep and aj.get("target_id") == rt["id"] and aj.get("mode") == "delete":
                    return _try_handoff_or_deny(
                        "cold_delete_replacement_replica_busy",
                        f"替代版本 {rep} 正在从副本 {rt['name']} 删除（作业 {aj.get('job_id') or ''}），暂不能删除冷存储旧版",
                        replacements,
                    )
            rloc = _get_loc(rep, rt["id"])
            if not rloc or rloc.get("status") != "synced" or not bool(rloc.get("verified")):
                return _try_handoff_or_deny(
                    "cold_delete_replacement_unverified_replica",
                    f"替代版本 {rep} 在副本 {rt['name']} 尚未完成同步核对（当前状态：{(rloc or {}).get('status') or 'none'}）",
                    replacements,
                )
            if rep_counts is not None:
                exp_files = rep_counts["total_files"] if rt["layout"] == "dataset_tar" else rep_counts["archive_frame_files"]
                if (
                    rloc.get("actual_files") != exp_files
                    or rloc.get("expected_files") != exp_files
                    or rloc.get("actual_bytes") != rep_expected_bytes
                    or rloc.get("expected_bytes") != rep_expected_bytes
                ):
                    return _try_handoff_or_deny(
                        "cold_delete_replacement_unverified_replica",
                        f"替代版本 {rep} 在副本 {rt['name']} 的核对记录与当前清单不一致，拒绝删除冷存储",
                        replacements,
                    )
            else:
                if (
                    rloc.get("expected_files") is None
                    or rloc.get("actual_files") != rloc.get("expected_files")
                    or rloc.get("actual_bytes") != rloc.get("expected_bytes")
                    or rloc.get("expected_bytes") != rep_expected_bytes
                ):
                    return _try_handoff_or_deny(
                        "cold_delete_replacement_unverified_replica",
                        f"替代版本 {rep} 在副本 {rt['name']} 的核对记录与当前清单不一致",
                        replacements,
                    )
            should_live_check = verify_replica_live or (verify_replica_live_local_only and rt["kind"] == "directory")
            if should_live_check:
                if rep_ds is None:
                    try:
                        rep_ds = dataset_download.Dataset(results, rep)
                    except (ResultError, OSError, ValueError) as exc:
                        return _deny("cold_delete_replacement_invalid", f"无法读取替代版本 {rep} 的清单：{exc}", replacements)
                live_ok, live_err = _verify_replica_live(rep_ds, rt, ssh_timeout_s=ssh_timeout_s)
                if not live_ok:
                    return _try_handoff_or_deny(
                        "cold_delete_replacement_unverified_replica",
                        live_err or f"替代版本 {rep} 在副本 {rt['name']} 上未通过当前在盘核对",
                        replacements,
                    )

    return {
        "eligible": True,
        "code": None,
        "reason": None,
        "replacements": replacements,
        "required_replicas": [rt["id"] for rt in required_replicas],
        "handoff_cold_target": None,
        "cold_disk_state": cold_disk_state,
    }


def _cold_delete_generation(results, db_path, jobs_dir, *, exclude_job_id=None):
    """Cheap consistency stamp across results, supersessions, storage DB, raw_purges, and active storage jobs."""
    with results._db() as rdb:
        r_cnt, r_seq = rdb.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM results").fetchone()
        s_cnt = rdb.execute("SELECT COUNT(*) FROM supersessions").fetchone()[0]
    with _db_tx(db_path, write=False) as db:
        op_cnt, op_at = db.execute(
            "SELECT COUNT(*), COALESCE(MAX(at), 0) FROM dataset_storage_ops"
        ).fetchone()
        loc_cnt, loc_at = db.execute(
            "SELECT COUNT(*), COALESCE(MAX(updated_at), 0) FROM dataset_storage_locations"
        ).fetchone()
        try:
            rp_cnt = db.execute("SELECT COUNT(*) FROM raw_purges").fetchone()[0]
        except sqlite3.OperationalError:
            rp_cnt = 0
    active = _active_storage_jobs_from_queue(jobs_dir, exclude_job_id=exclude_job_id)
    active_key = tuple(sorted((j["job_id"], j["result_id"], j["target_id"], j["mode"]) for j in active))
    return (r_cnt, r_seq, s_cnt, op_cnt, op_at, loc_cnt, loc_at, rp_cnt, active_key)


def _protected_cold_items(
    results, db_path, target, exclude_rid, jobs_dir, archive_root, *,
    active_jobs, root_fd, targets=(), handoff_cold_target=None,
):
    """Compute `(protected_rel_paths, protected_frames)` on cold target `target` (`archive_frames`).
    Fail-closed on any unreadable manifest/result, symlink under `datasets/`, or unreadable unknown `frames.txt`.

    Protects files referenced by:
    1. Any other registered dataset with a non-deleted presence on `target` (SQLite status != deleted/none/skipped,
       or on-disk `datasets/<other>/`, or an active storage job on `target`) — including other superseded versions;
    2. Any other registered dataset with `archive:` files not completely present/verified on center disk
       (which could fall back to `target` via `open_archive_fallback`), unless it is already superseded and
       verified-deleted on `target` with no on-disk `datasets/<other>/` and no active job;
    3. Any unregistered directory under `<target>/datasets/<unknown>/` via its `frames.txt` (fails closed if missing/unreadable).
    """
    tid = target["id"]
    with _db_tx(db_path, write=False) as db:
        loc_rows = db.execute(
            "SELECT result_id, status, verified FROM dataset_storage_locations WHERE target_id=?",
            (tid,),
        ).fetchall()
    loc_by_rid = {r["result_id"]: dict(r) for r in loc_rows}

    with results._db() as rdb:
        superseded_ids = {r[0] for r in rdb.execute("SELECT DISTINCT superseded_id FROM supersessions").fetchall()}

    active_on_target = {
        j["result_id"] for j in (active_jobs or ())
        if j.get("target_id") == tid and j.get("result_id") and j.get("result_id") != exclude_rid
    }

    disk_dataset_ids = set()
    datasets_fd = None
    try:
        try:
            datasets_fd = _open_dir_nofollow(root_fd, "datasets")
        except FileNotFoundError:
            datasets_fd = None
        if datasets_fd is not None:
            with os.scandir(datasets_fd) as it:
                entries = list(it)
            for ent in entries:
                ename = ent.name
                try:
                    est = os.lstat(ename, dir_fd=datasets_fd)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(est.st_mode):
                    raise StorageError(f"冷存储 datasets/{ename} 是符号链接，为防误删拒绝清理")
                if stat.S_ISDIR(est.st_mode):
                    if ename != exclude_rid:
                        disk_dataset_ids.add(ename)
                elif not stat.S_ISREG(est.st_mode):
                    raise StorageError(f"冷存储 datasets/{ename} 是非常规条目，拒绝清理")

        protected_rel_paths = set()
        protected_frames = set()
        registered_datasets = set()
        cursor = None
        while True:
            query = {"datasets": ["1"], "limit": ["100"]}
            if cursor:
                query["cursor"] = [cursor]
            page = results.list(query)
            for item in page["items"]:
                other = item["result_id"]
                registered_datasets.add(other)
                if other == exclude_rid:
                    continue
                loc = loc_by_rid.get(other)
                on_disk = other in disk_dataset_ids
                has_active = other in active_on_target
                loc_deleted = bool(loc and loc["status"] == "deleted" and loc["verified"])
                loc_present = bool(loc and loc["status"] not in ("deleted", "none", "skipped_superseded"))
                present_on_target = loc_present or on_disk or has_active

                if not present_on_target and loc_deleted and other in superseded_ids:
                    continue

                try:
                    res_manifest = results.manifest(other)
                except ResultError as exc:
                    if exc.code == "result_not_found" and not present_on_target:
                        continue
                    raise StorageError(
                        f"无法读取已登记数据集 {other} 的结果记录（{exc}），为防误删共享文件拒绝清理冷存储"
                    ) from exc

                sources = res_manifest.get("sources") or []
                dm_src = next(
                    (s for s in sources if isinstance(s, dict) and s.get("name") == dataset_download.SOURCE),
                    None,
                )
                if dm_src is None or dm_src.get("kind") == "external_reference":
                    if present_on_target or _is_compact_result_manifest(other, res_manifest):
                        raise StorageError(
                            f"数据集 {other} 缺少可读的本地 dataset-manifest，为防误删冷存储共享文件拒绝清理"
                        )
                    continue

                try:
                    other_ds = dataset_download.Dataset(results, other)
                except (ResultError, OSError, ValueError) as exc:
                    raise StorageError(
                        f"无法读取已登记数据集 {other} 的清单（{exc}），为防误删冷存储共享文件拒绝清理"
                    ) from exc

                if present_on_target:
                    for name, (_, files) in other_ds.frames.items():
                        for f in files:
                            protected_rel_paths.add(_archive_frames_rel(name, f))
                else:
                    has_arch, center_ok = _center_archive_files_complete_strict(other_ds, archive_root)
                    if has_arch and not center_ok:
                        other_handoff = None
                        if handoff_cold_target:
                            handoff_candidates = [t for t in (targets or ()) if t["id"] == handoff_cold_target]
                            other_handoff = _find_verified_handoff_cold_target(
                                db_path, handoff_candidates, target, other, other_ds, active_jobs,
                                strict_disk=True, verify_live=True,
                            )
                        if other_handoff is None:
                            for name, (_, files) in other_ds.frames.items():
                                for f in files:
                                    if f["job"] is None:
                                        protected_rel_paths.add(_archive_frames_rel(name, f))

            cursor = page.get("next_cursor")
            if not cursor:
                break

        # Protect frames referenced by any unregistered/orphan `datasets/<unknown>/frames.txt` on disk (fail-closed!).
        if datasets_fd is not None:
            unknown_dirs = sorted(disk_dataset_ids - registered_datasets)
            for udir in unknown_dirs:
                ufd = None
                try:
                    ufd = _open_dir_nofollow(datasets_fd, udir)
                    st = os.lstat("frames.txt", dir_fd=ufd)
                    if not stat.S_ISREG(st.st_mode):
                        raise StorageError(f"冷存储未登记目录 datasets/{udir}/frames.txt 不是普通文件，拒绝清理")
                    if st.st_size > (16 << 20):
                        raise StorageError(f"冷存储未登记目录 datasets/{udir}/frames.txt 超过 16 MiB，拒绝清理")
                    ff = os.open("frames.txt", os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=ufd)
                    with os.fdopen(ff, "rb") as fh:
                        raw = fh.read()
                    text = raw.decode("utf-8")
                    for line in text.splitlines():
                        fn = line.strip()
                        if fn:
                            _safe_component(fn, "帧目录名")
                            protected_frames.add(fn)
                except FileNotFoundError as exc:
                    raise StorageError(
                        f"冷存储存在未登记目录 datasets/{udir} 且缺少 frames.txt，无法确认引用范围，拒绝清理"
                    ) from exc
                except (OSError, UnicodeDecodeError) as exc:
                    raise StorageError(
                        f"无法读取冷存储目录 datasets/{udir}/frames.txt（{exc}），为防误删拒绝清理"
                    ) from exc
                finally:
                    if ufd is not None:
                        os.close(ufd)

        return protected_rel_paths, protected_frames
    finally:
        if datasets_fd is not None:
            os.close(datasets_fd)


def _remove_cold_frames_txt(root_fd, rid):
    """Remove `<root>/datasets/<rid>/frames.txt` and empty `<root>/datasets/<rid>` via dir_fd (O_NOFOLLOW)."""
    _safe_component(rid, "版本 ID")
    removed = False
    ds_fd = None
    rid_fd = None
    try:
        try:
            ds_fd = _open_dir_nofollow(root_fd, "datasets")
        except FileNotFoundError:
            return False
        try:
            rid_fd = _open_dir_nofollow(ds_fd, rid)
        except FileNotFoundError:
            return False
        try:
            st = os.lstat("frames.txt", dir_fd=rid_fd)
            if not stat.S_ISREG(st.st_mode):
                raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 不是普通文件，拒绝删除")
            os.unlink("frames.txt", dir_fd=rid_fd)
            removed = True
        except FileNotFoundError:
            pass
        os.close(rid_fd)
        rid_fd = None
        try:
            os.rmdir(rid, dir_fd=ds_fd)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                raise
        return removed
    finally:
        if rid_fd is not None:
            os.close(rid_fd)
        if ds_fd is not None:
            os.close(ds_fd)


def _prune_empty_cold_frame_dir(frames_fd, name):
    """Remove `frame.json` and `<name>/` under `frames_fd` ONLY if no other entries remain in `<name>/`."""
    frame_fd = None
    try:
        try:
            frame_fd = _open_dir_nofollow(frames_fd, name)
        except FileNotFoundError:
            return
        with os.scandir(frame_fd) as it:
            entries = [e.name for e in it]
        if not entries:
            os.close(frame_fd)
            frame_fd = None
            try:
                os.rmdir(name, dir_fd=frames_fd)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                    raise
            return
        if entries == ["frame.json"]:
            st = os.lstat("frame.json", dir_fd=frame_fd)
            if stat.S_ISREG(st.st_mode):
                os.unlink("frame.json", dir_fd=frame_fd)
                os.close(frame_fd)
                frame_fd = None
                try:
                    os.rmdir(name, dir_fd=frames_fd)
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                        raise
    finally:
        if frame_fd is not None:
            os.close(frame_fd)


def _delete_directory_cold_archive_frames(
    ds, target, results, db_path, targets, data_root, jobs_dir, archive_root, job_id, actor, start_all, *,
    held_guards,
):
    """Fail-closed, FD-safe, Python 3.10-compatible deletion of a superseded dataset version on a cold
    `archive_frames` target. Coordinates with RefCommitLock per frame so concurrent registrations,
    supersessions, or replica deletions can never cause a TOCTOU data loss."""
    if held_guards is None:
        raise StorageError("冷存储删除任务缺少有效队列保护资源，拒绝执行")
    held_guards = set(held_guards)
    rid = ds.rid
    target_id = target["id"]
    ref_lock = RefCommitLock(data_root)
    root_fd, root_stat = _open_cold_target_root(target["path"], target["name"])
    frames_fd = None
    removed_files = 0
    removed_bytes = 0
    protected_files = 0
    final_removed_files = 0
    final_removed_bytes = 0
    final_protected_files = 0
    marker_stat = None
    frames_stat = None
    finalize_only = False
    resume_meta = None
    prior_remaining_set = None
    marker_mutated = False
    unlinked_rels = set()
    already_absent_rels = set()
    protected_rel_paths = set()
    protected_frames = set()
    in_flight_item = None  # (name, tier, filename, rel, expected_bytes) during os.unlink

    def _require_guarded_state(cur_pre, context_msg):
        expected = set(cur_pre["replacements"])
        if cur_pre.get("handoff_cold_target"):
            expected.add(f"handoff:{cur_pre['handoff_cold_target']}")
        unguarded = sorted(expected - held_guards)
        if unguarded:
            raise StorageError(
                f"{context_msg}（替代或交接保护已变更为 {', '.join(unguarded)}，"
                "当前作业未持有新保护目标的队列保护资源，请重新提交冷存储删除）"
            )

    try:
        # 1. Live-verify ALL preconditions and protected items OUTSIDE RefCommitLock so slow
        #    SMB/CIFS/SSH per-file scans never block /results, /gray-layers, or /discard-output.
        #    Then hold RefCommitLock only briefly (<10 ms) to verify root identity and that the
        #    generation stamp has not changed since before the outer scan started.
        pre = None
        for _ in range(5):
            _verify_cold_root_unchanged(target["path"], root_stat, target["name"])
            gen_outer = _cold_delete_generation(results, db_path, jobs_dir, exclude_job_id=job_id)
            active_jobs_outer = _active_storage_jobs_from_queue(jobs_dir, exclude_job_id=job_id)
            pre_live = _evaluate_cold_delete_preconditions(
                results, db_path, targets, target, rid, jobs_dir, archive_root,
                active_jobs=active_jobs_outer, exclude_job_id=job_id, strict_disk=True,
                verify_cold_disk=True, verify_replica_live=True, ssh_timeout_s=120,
                root_fd=root_fd, root_stat=root_stat,
            )
            if not pre_live["eligible"]:
                raise StorageError(pre_live["reason"] or "冷存储删除前提不满足，拒绝删除")
            _require_guarded_state(pre_live, "冷存储删除前替代版本已变更")
            disk_state_outer = pre_live.get("cold_disk_state") or {}
            if disk_state_outer.get("finalize_only"):
                prot_rel_outer, prot_frames_outer = set(), set()
            else:
                prot_rel_outer, prot_frames_outer = _protected_cold_items(
                    results, db_path, target, rid, jobs_dir, archive_root,
                    active_jobs=active_jobs_outer, root_fd=root_fd, targets=targets,
                    handoff_cold_target=pre_live.get("handoff_cold_target"),
                )

            with ref_lock:
                _verify_cold_root_unchanged(target["path"], root_stat, target["name"])
                cur_gen = _cold_delete_generation(results, db_path, jobs_dir, exclude_job_id=job_id)
                if cur_gen == gen_outer:
                    pre = pre_live
                    marker_stat = disk_state_outer.get("marker_stat")
                    frames_stat = disk_state_outer.get("frames_stat")
                    finalize_only = bool(disk_state_outer.get("finalize_only"))
                    resume_meta = disk_state_outer.get("resume_meta")
                    if resume_meta and isinstance(resume_meta.get("remaining_files"), list):
                        prior_remaining_set = set(resume_meta["remaining_files"])
                    protected_rel_paths = prot_rel_outer
                    protected_frames = prot_frames_outer
                    gen = cur_gen
                    break
        else:
            raise StorageError("冷存储删除前替代关系连续变动，无法稳定核验副本，请重试")

        try:
            frames_fd = _open_dir_nofollow(root_fd, "frames")
        except FileNotFoundError as exc:
            raise StorageError(f"冷存储目标 {target['name']} 缺少 frames 目录，拒绝继续") from exc
        if frames_stat is not None and not os.path.samestat(frames_stat, os.fstat(frames_fd)):
            raise StorageError(f"冷存储目标 {target['name']} 的 frames 目录身份发生变化，拒绝继续")
        if frames_stat is None:
            frames_stat = os.fstat(frames_fd)

        # 2. Frame-by-frame deletion, holding RefCommitLock only briefly per frame.
        #    Whenever the generation stamp changes, release RefCommitLock before running any
        #    precondition or protected-item disk scans, then re-verify the generation under lock.
        has_ssh_replica = any(
            t["kind"] == "ssh_tar" and t["id"] in set(pre["required_replicas"])
            for t in targets
        )
        if not finalize_only:
            for name, (_, files) in ds.frames.items():
                _safe_component(name, "帧目录名")
                for _attempt in range(5):
                    need_refresh = False
                    with ref_lock:
                        _verify_cold_root_unchanged(target["path"], root_stat, target["name"])
                        cur_gen = _cold_delete_generation(results, db_path, jobs_dir, exclude_job_id=job_id)
                        if cur_gen != gen:
                            need_refresh = True
                        else:
                            frame_had_protected = name in protected_frames
                            touched_frame = False
                            absent_in_frame = False
                            for f in files:
                                rel = _archive_frames_rel(name, f)
                                if rel in protected_rel_paths or name in protected_frames:
                                    protected_files += 1
                                    frame_had_protected = True
                                    continue
                                parts = rel.split("/")
                                if len(parts) < 2:
                                    raise StorageError(f"非法的冷存储文件路径：{rel!r}")
                                for seg in parts:
                                    _safe_component(seg, "冷存储路径段")
                                filename = parts[-1]
                                dir_chain = []
                                cur_fd = root_fd
                                missing_parent = False
                                try:
                                    for seg in parts[:-1]:
                                        try:
                                            nxt = _open_dir_nofollow(cur_fd, seg)
                                        except FileNotFoundError:
                                            missing_parent = True
                                            break
                                        dir_chain.append((cur_fd, seg, nxt))
                                        cur_fd = nxt
                                    if missing_parent:
                                        already_absent_rels.add(rel)
                                        if parts[0] == "frames":
                                            absent_in_frame = True
                                        continue
                                    try:
                                        st = os.lstat(filename, dir_fd=cur_fd)
                                    except FileNotFoundError:
                                        already_absent_rels.add(rel)
                                        if parts[0] == "frames":
                                            absent_in_frame = True
                                        continue
                                    if not stat.S_ISREG(st.st_mode):
                                        raise StorageError(
                                            f"冷存储路径 {rel} 不是普通文件（符号链接或特殊文件），拒绝删除"
                                        )
                                    if st.st_size != f["bytes"]:
                                        raise StorageError(
                                            f"冷存储文件 {rel} 大小不符"
                                            f"（实际 {st.st_size} B，清单声明 {f['bytes']} B），拒绝删除"
                                        )
                                    in_flight_item = (rel, f["bytes"])
                                    os.unlink(filename, dir_fd=cur_fd)
                                    with _defer_sigint():
                                        unlinked_rels.add(rel)
                                        removed_files += 1
                                        removed_bytes += f["bytes"]
                                        if parts[0] == "frames":
                                            touched_frame = True
                                        in_flight_item = None
                                finally:
                                    # Close opened dir fds from deepest outward and prune empty leaf dirs (never top-level frames/ or repack/).
                                    for idx_d in range(len(dir_chain) - 1, -1, -1):
                                        p_fd, seg, child_fd = dir_chain[idx_d]
                                        os.close(child_fd)
                                        if idx_d >= 1 and (parts[0] != "frames" or idx_d >= 2):
                                            try:
                                                os.rmdir(seg, dir_fd=p_fd)
                                            except OSError as exc:
                                                if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                                                    raise

                            if (touched_frame or absent_in_frame) and not frame_had_protected and name not in protected_frames:
                                _prune_empty_cold_frame_dir(frames_fd, name)
                            break

                    if need_refresh:
                        _verify_cold_root_unchanged(target["path"], root_stat, target["name"])
                        gen_refresh = _cold_delete_generation(results, db_path, jobs_dir, exclude_job_id=job_id)
                        active_jobs = _active_storage_jobs_from_queue(jobs_dir, exclude_job_id=job_id)
                        prev_reps = pre["replacements"]
                        pre_next = _evaluate_cold_delete_preconditions(
                            results, db_path, targets, target, rid, jobs_dir, archive_root,
                            active_jobs=active_jobs, exclude_job_id=job_id, strict_disk=True,
                            verify_cold_disk=False, verify_replica_live_local_only=True,
                        )
                        if not pre_next["eligible"]:
                            raise StorageError(f"删除中途前提变化，已停止：{pre_next['reason']}")
                        _require_guarded_state(pre_next, "删除中途替代版本已变更")
                        if has_ssh_replica and pre_next["replacements"] != prev_reps:
                            raise StorageError("删除中途替代版本发生变化，需重新在线核对远端副本后继续")
                        prot_rel_next, prot_frames_next = _protected_cold_items(
                            results, db_path, target, rid, jobs_dir, archive_root,
                            active_jobs=active_jobs, root_fd=root_fd, targets=targets,
                            handoff_cold_target=pre_next.get("handoff_cold_target"),
                        )
                        pre = pre_next
                        protected_rel_paths = prot_rel_next
                        protected_frames = prot_frames_next
                        gen = gen_refresh
                else:
                    raise StorageError("删除中途状态连续变动，无法稳定核验，请重试")

        # 3. Finalize: persist write-ahead checkpoint, remove datasets/<rid>/frames.txt (unless already removed
        #    on this verified volume), and atomically record deleted status + audit + cleanup under RefCommitLock.
        record = None
        for _attempt in range(5):
            need_refresh = False
            with ref_lock:
                _verify_cold_root_unchanged(target["path"], root_stat, target["name"])
                cur_frames_fd = _open_dir_nofollow(root_fd, "frames")
                try:
                    if not os.path.samestat(frames_stat, os.fstat(cur_frames_fd)):
                        raise StorageError(f"冷存储目标 {target['name']} 的 frames 目录身份发生变化，拒绝继续")
                finally:
                    os.close(cur_frames_fd)
                cur_gen = _cold_delete_generation(results, db_path, jobs_dir, exclude_job_id=job_id)
                if cur_gen != gen:
                    need_refresh = True
                else:
                    resume_phase = (resume_meta or {}).get("phase")
                    carry_prior = bool(
                        finalize_only
                        or (removed_files == 0 and resume_meta and resume_phase in ("removing_marker", "finalize_audit"))
                    )
                    if carry_prior and resume_meta:
                        final_removed_files = int(resume_meta.get("removed_files") or 0)
                        final_removed_bytes = int(resume_meta.get("removed_bytes") or 0)
                        final_protected_files = int(resume_meta.get("protected_files") or 0)
                    else:
                        final_removed_files = removed_files
                        final_removed_bytes = removed_bytes
                        final_protected_files = protected_files

                    with _defer_sigint(reraise=False):
                        if finalize_only:
                            try:
                                _read_cold_frames_txt_verified(root_fd, rid, ds)
                            except StorageError as exc:
                                if "未找到版本" not in str(exc):
                                    raise
                            else:
                                raise StorageError(
                                    f"冷存储登记文件 datasets/{rid}/frames.txt 在补记审计前重新出现，拒绝直接标记已删除"
                                )
                            marker_mutated = True
                        else:
                            _save_cold_delete_resume(db_path, rid, target_id, {
                                "phase": "removing_marker",
                                "root_dev": root_stat.st_dev,
                                "root_ino": root_stat.st_ino,
                                "frames_dev": frames_stat.st_dev,
                                "frames_ino": frames_stat.st_ino,
                                "marker_dev": marker_stat.st_dev if marker_stat is not None else None,
                                "marker_ino": marker_stat.st_ino if marker_stat is not None else None,
                                "remaining_files": [],
                                "removed_files": final_removed_files,
                                "removed_bytes": final_removed_bytes,
                                "protected_files": final_protected_files,
                                "updated_at": time.time(),
                            })
                            removed_marker = _remove_cold_frames_txt(root_fd, rid)
                            if not removed_marker:
                                raise StorageError(f"冷存储登记文件 datasets/{rid}/frames.txt 在完成前意外消失，拒绝标记已删除")
                            marker_mutated = True

                        now = time.time()
                        record = {
                            "result_id": rid, "target_id": target_id, "target_name": target["name"],
                            "target_role": target["role"], "status": "deleted", "mode": "delete", "verified": True,
                            "verified_at": now, "actual_files": 0, "expected_files": 0,
                            "actual_bytes": 0, "expected_bytes": 0,
                            "job_id": job_id, "removed_source_files": 0, "removed_source_bytes": 0,
                            "protected_files": final_protected_files,
                            "removed_target_files": final_removed_files,
                            "removed_target_bytes": final_removed_bytes,
                            "error": None, "updated_at": now, "actor": actor,
                        }
                        _record_storage_result(db_path, record)
                    break

            if need_refresh:
                _verify_cold_root_unchanged(target["path"], root_stat, target["name"])
                gen_refresh = _cold_delete_generation(results, db_path, jobs_dir, exclude_job_id=job_id)
                active_jobs = _active_storage_jobs_from_queue(jobs_dir, exclude_job_id=job_id)
                prev_reps = pre["replacements"]
                pre_next = _evaluate_cold_delete_preconditions(
                    results, db_path, targets, target, rid, jobs_dir, archive_root,
                    active_jobs=active_jobs, exclude_job_id=job_id, strict_disk=True,
                    verify_cold_disk=False, verify_replica_live_local_only=True,
                )
                if not pre_next["eligible"]:
                    raise StorageError(f"解除冷存储登记前前提变化，已停止：{pre_next['reason']}")
                _require_guarded_state(pre_next, "解除冷存储登记前替代版本已变更")
                if has_ssh_replica and pre_next["replacements"] != prev_reps:
                    raise StorageError("解除冷存储登记前替代版本发生变化，需重新在线核对远端副本后继续")
                pre = pre_next
                gen = gen_refresh
        else:
            raise StorageError("解除冷存储登记前状态连续变动，无法稳定核验，请重试")

        duration_s = round(time.monotonic() - start_all, 3)
        return {
            "record": record,
            "removed_files": final_removed_files,
            "removed_bytes": final_removed_bytes,
            "protected_files": final_protected_files,
            "already_absent": False,
            "replacements": pre["replacements"],
            "required_replicas": pre["required_replicas"],
            "handoff_cold_target": pre.get("handoff_cold_target"),
            "duration_s": duration_s,
        }
    except BaseException as exc:
        if not isinstance(exc, (Exception, KeyboardInterrupt)):
            raise
        with _defer_sigint(reraise=False):
            # Reconcile any unlink interrupted right after the syscall succeeded (or inside a hook).
            if in_flight_item is not None and root_fd is not None:
                in_rel, in_bytes = in_flight_item
                if in_rel not in unlinked_rels:
                    try:
                        if not _stat_cold_rel_exists(root_fd, in_rel):
                            unlinked_rels.add(in_rel)
                            removed_files += 1
                            removed_bytes += in_bytes
                    except (OSError, StorageError):
                        pass
                in_flight_item = None
            rep_removed_f = final_removed_files if marker_mutated else removed_files
            rep_removed_b = final_removed_bytes if marker_mutated else removed_bytes
            rep_prot_f = final_protected_files if marker_mutated else protected_files
            if marker_mutated and frames_stat is not None:
                try:
                    _save_cold_delete_resume(db_path, rid, target_id, {
                        "phase": "finalize_audit",
                        "root_dev": root_stat.st_dev,
                        "root_ino": root_stat.st_ino,
                        "frames_dev": frames_stat.st_dev,
                        "frames_ino": frames_stat.st_ino,
                        "marker_dev": None,
                        "marker_ino": None,
                        "remaining_files": [],
                        "removed_files": rep_removed_f,
                        "removed_bytes": rep_removed_b,
                        "protected_files": rep_prot_f,
                        "updated_at": time.time(),
                    })
                except sqlite3.Error:
                    pass
            elif removed_files > 0 and marker_stat is not None:
                remaining = []
                for name, (_, files) in ds.frames.items():
                    if name in protected_frames:
                        continue
                    for f in files:
                        rel = _archive_frames_rel(name, f)
                        if rel in unlinked_rels or rel in already_absent_rels or rel in protected_rel_paths:
                            continue
                        if prior_remaining_set is not None and rel not in prior_remaining_set:
                            continue
                        remaining.append(rel)
                try:
                    _save_cold_delete_resume(db_path, rid, target_id, {
                        "phase": "deleting_files",
                        "root_dev": root_stat.st_dev,
                        "root_ino": root_stat.st_ino,
                        "frames_dev": frames_stat.st_dev if frames_stat is not None else None,
                        "frames_ino": frames_stat.st_ino if frames_stat is not None else None,
                        "marker_dev": marker_stat.st_dev,
                        "marker_ino": marker_stat.st_ino,
                        "remaining_files": remaining,
                        "removed_files": removed_files,
                        "removed_bytes": removed_bytes,
                        "protected_files": protected_files,
                        "updated_at": time.time(),
                    })
                except sqlite3.Error:
                    pass
        if isinstance(exc, KeyboardInterrupt):
            msg = (
                f"冷存储删除已取消（已删除 {rep_removed_f} 个文件，可同卷重试续删）"
                if rep_removed_f > 0
                else "冷存储删除已取消（未删除任何文件）"
            )
            raise _ColdDeleteCancelled(
                msg,
                removed_files=rep_removed_f,
                removed_bytes=rep_removed_b,
                protected_files=rep_prot_f,
                marker_mutated=marker_mutated,
            ) from exc
        raise _ColdDeletePartialError(
            str(exc),
            removed_files=rep_removed_f,
            removed_bytes=rep_removed_b,
            protected_files=rep_prot_f,
            marker_mutated=marker_mutated,
        ) from exc
    finally:
        if frames_fd is not None:
            os.close(frames_fd)
        os.close(root_fd)


def run_storage_job(rid, target_id, mode, out_dir, data_root, jobs_dir, archive_root,
                    storage_config_path, node_id, job_id, actor, history_dirs=()):
    """Execute a sync, move, or delete storage platform job and persist verification/audit results."""
    try:
        os.nice(10)
    except OSError:
        pass
    start_all = time.monotonic()
    targets_list = load_storage_config(storage_config_path)
    targets = {t["id"]: t for t in targets_list}
    target = targets.get(target_id)
    if target is None:
        raise StorageError(f"未找到存储目标 {target_id}")
    is_cold_delete = mode == "delete" and _is_cold_archive_delete_target(target)
    if mode == "delete":
        if not _target_supports_delete(target):
            raise StorageError(f"存储目标 {target['name']} 使用 {target['layout']} 布局，不支持按版本删除")
    elif mode not in target["modes"]:
        raise StorageError(f"存储目标 {target['name']} 不支持 {mode} 模式")

    if is_cold_delete:
        # Fail closed if results/ops DBs are temporarily missing rather than initializing empty databases.
        results_db_path = os.path.join(data_root, "_results", "index.sqlite3")
        ops_db_path = os.path.join(data_root, "_results", "dataset_ops.sqlite3")
        if not os.path.isfile(results_db_path) or not os.path.isfile(ops_db_path):
            raise StorageError("中心结果或存储数据库缺失，为防误删拒绝清理冷存储")
    db_path = _open_ops_db(data_root)

    worker_jobs = _WorkerJobs(data_root, jobs_dir, history_dirs, archive_root, targets=targets_list)
    result_committed = False
    try:
        results = NodeResults(worker_jobs, node_id)
        if mode == "delete":
            if is_cold_delete:
                held_guards = _held_cold_delete_guards(jobs_dir, db_path, job_id, rid, target_id, actor)
                if held_guards is None:
                    raise StorageError("冷存储删除任务缺少管理员确认授权记录或有效队列保护资源，拒绝执行")
                print(
                    f"存储任务 {job_id}: delete {rid} @ {target['name']} ({target_id}, cold/{target['layout']})",
                    flush=True,
                )
                ds = dataset_download.Dataset(results, rid)
                res = _delete_directory_cold_archive_frames(
                    ds, target, results, db_path, targets_list,
                    data_root, jobs_dir, archive_root, job_id, actor, start_all,
                    held_guards=held_guards,
                )
                result_committed = True
                record = res["record"]
                report = {
                    "schema": "hgamey/dataset-storage-report@1",
                    **{k: v for k, v in record.items() if k != "actor"},
                    "already_absent": bool(res.get("already_absent")),
                    "replacements": res["replacements"],
                    "required_replicas": res["required_replicas"],
                    "handoff_cold_target": res.get("handoff_cold_target"),
                    "duration_s": res["duration_s"],
                }
                out_path = Path(out_dir)
                out_path.mkdir(parents=True, exist_ok=True)
                (out_path / "storage-report.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                print(
                    f"完成从冷存储 {target['name']} 删除 {rid}：已删除 {res['removed_files']} 个文件"
                    f"（释放 {_human_bytes(res['removed_bytes'])}），保留共享 {res['protected_files']} 个，"
                    f"耗时 {res['duration_s']:.1f}s",
                    flush=True,
                )
                return report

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
            result_committed = True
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
        if mode == "move" and target.get("adopt_from"):
            rep_cfg = targets.get(target["adopt_from"])
            if rep_cfg is not None:
                _adopt_replica_frames(ds, target, rep_cfg, db_path)
        estimated_bytes = _estimate_write_bytes(ds, target, archive_root)
        required_bytes = apply_space_margin(estimated_bytes)
        check_target_space(target, estimated_bytes)
        if mode in ("sync", "move") and target["role"] in DELIVERY_GATED_ROLES:
            allowed, _code, reason, _rec = redteam_signoff.verify_delivery_db(
                db_path, results, rid, jobs_dir=jobs_dir
            )
            if not allowed:
                err = reason or "红队硬闸拦截（Worker复核）：该数据集未通过独立红队签字或已被 VETO，中止写入交付目标"
                now = time.time()
                _record_storage_result(db_path, {
                    "result_id": rid, "target_id": target_id, "target_name": target["name"],
                    "target_role": target["role"], "status": "failed", "mode": mode, "verified": False,
                    "verified_at": None, "actual_files": None, "expected_files": None,
                    "actual_bytes": None, "expected_bytes": None, "job_id": job_id,
                    "removed_source_files": 0, "removed_source_bytes": 0, "protected_files": 0,
                    "error": err, "updated_at": now, "actor": actor,
                })
                result_committed = True
                raise StorageError(err)
        print(
            f"存储任务 {job_id}: {mode} {rid} -> {target['name']} ({target_id}, {target['kind']}/{target['layout']}) "
            f"| {len(ds.frames)} 帧 | 预计写入 {_human_bytes(estimated_bytes)}（含余量 {_human_bytes(required_bytes)}）",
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
        rm_stats = {}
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
            result_committed = True
            raise StorageError(err)

        if res.get("extra_files_count"):
            sample = ", ".join(f"{e['path']}({e['bytes']}B)" for e in res["extra_files"][:10])
            print(f"目标目录存在 {res['extra_files_count']} 个额外文件（已记入报告，不计为失败）：{sample}", flush=True)

        # Post-transfer VETO re-check before committing verified=True or unlinking center sources on move.
        if mode in ("sync", "move") and target["role"] in DELIVERY_GATED_ROLES:
            post_ok, _post_code, post_reason, _post_rec = redteam_signoff.verify_delivery_db(
                db_path, results, rid, jobs_dir=jobs_dir
            )
            if not post_ok:
                err = post_reason or "红队硬闸拦截（写入后终检）：传输期间数据集签字失效或被 VETO，拒绝确认落盘"
                record = {
                    "result_id": rid, "target_id": target_id, "target_name": target["name"],
                    "target_role": target["role"], "status": "failed", "mode": mode, "verified": False,
                    "verified_at": None, "actual_files": res["actual_files"], "expected_files": res["expected_files"],
                    "actual_bytes": res["actual_bytes"], "expected_bytes": res["expected_bytes"],
                    "job_id": job_id, "removed_source_files": 0, "removed_source_bytes": 0,
                    "protected_files": 0, "error": err, "updated_at": time.time(), "actor": actor,
                }
                _record_storage_result(db_path, record)
                result_committed = True
                raise StorageError(err)

        if mode == "move":
            removed_files, removed_bytes, protected_files = _remove_moved_sources(
                ds, results, jobs_dir, archive_root, db_path=db_path, target_id=target_id, stats=rm_stats
            )
            still_f = rm_stats.get("still_linked_files", 0)
            still_b = rm_stats.get("still_linked_bytes", 0)
            if still_f:
                print(
                    f"挪动校验通过，已取消链接中心源文件 {removed_files} 个"
                    f"（实际释放 {_human_bytes(removed_bytes)}；另有 {still_f} 个 / {_human_bytes(still_b)} "
                    f"仍被中心其他硬链接占用，需清理对应硬链接后才释放磁盘空间），"
                    f"保留共享文件 {protected_files} 个",
                    flush=True,
                )
            else:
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
        result_committed = True
        if mode == "sync":
            with _db_tx(db_path, write=True) as db:
                db.execute(
                    "UPDATE dataset_storage_auto_sync SET status='synced', job_id=?, error=NULL, at=? "
                    "WHERE result_id=? AND target_id=? AND status IN ('deferred_space', 'starting', 'started')",
                    (job_id, now, rid, target_id),
                )

        report = {
            "schema": "hgamey/dataset-storage-report@1",
            **{k: v for k, v in record.items() if k != "actor"},
            "unlinked_source_bytes": rm_stats.get("unlinked_bytes", removed_bytes),
            "freed_source_files": rm_stats.get("freed_files", removed_files),
            "still_linked_files": rm_stats.get("still_linked_files", 0),
            "still_linked_bytes": rm_stats.get("still_linked_bytes", 0),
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
    except BaseException as exc:
        if not isinstance(exc, (Exception, KeyboardInterrupt)):
            raise
        if result_committed:
            raise
        if isinstance(exc, KeyboardInterrupt) and not is_cold_delete:
            raise
        if isinstance(exc, TargetSpaceError) and actor == "auto" and mode == "sync" and target.get("auto_sync"):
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
        elif is_cold_delete:
            with _defer_sigint(reraise=False):
                now = time.time()
                is_partial = isinstance(exc, (_ColdDeletePartialError, _ColdDeleteCancelled))
                removed_f = exc.removed_files if is_partial else 0
                removed_b = exc.removed_bytes if is_partial else 0
                prot_f = exc.protected_files if is_partial else 0
                marker_mutated = exc.marker_mutated if is_partial else False
                err_msg = str(exc) or ("冷存储删除已取消" if isinstance(exc, KeyboardInterrupt) else type(exc).__name__)
                fail_record = {
                    "result_id": rid, "target_id": target_id, "target_name": target["name"],
                    "target_role": target["role"], "status": "failed", "mode": mode, "verified": False,
                    "verified_at": None, "actual_files": None, "expected_files": None,
                    "actual_bytes": None, "expected_bytes": None, "job_id": job_id,
                    "removed_source_files": 0, "removed_source_bytes": 0, "protected_files": prot_f,
                    "removed_target_files": removed_f, "removed_target_bytes": removed_b,
                    "error": err_msg[:500], "updated_at": now, "actor": actor,
                }
                try:
                    if removed_f > 0 or marker_mutated:
                        _record_storage_result(db_path, fail_record)
                    else:
                        _record_storage_op_only(db_path, fail_record)
                except sqlite3.Error:
                    pass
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
        self._space_gen = {}    # target_id -> int monotonic version
        self._space_global_gen = 0
        self._space_refreshing = {}  # target_id -> Thread
        self._space_threads = set()
        self._space_pgids = set()
        self._all_datasets_cache = dash_cache.SnapshotCache(
            "datasets_storage",
            lambda: self._compute_all_datasets(refresh=False, nonblocking_space=True),
            ttl_s=60.0,
        )
        self._auto_sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._retry_interval_s = float(auto_sync_retry_interval_s or 0)
        self._retry_thread = None
        if self._targets and self._retry_interval_s > 0:
            self._retry_thread = threading.Thread(
                target=self._auto_sync_retry_loop, daemon=True, name="dataset-autosync-retry"
            )
            self._retry_thread.start()

    def alive_threads(self) -> list[threading.Thread]:
        out = list(self._all_datasets_cache.alive_threads())
        rt = self._retry_thread
        if rt is not None and rt.is_alive():
            out.append(rt)
        with self._space_cache_lock:
            out.extend(t for t in self._space_threads if t.is_alive())
        return out

    def alive_pgids(self) -> list[int]:
        with self._space_cache_lock:
            dead = [p for p in self._space_pgids if not _pgid_alive(p)]
            for p in dead:
                self._space_pgids.discard(p)
            return sorted(self._space_pgids)

    def close(self, *, timeout: float | None = 2.0) -> bool:
        """Stop background retry/space probes and wait up to `timeout` seconds (None = wait indefinitely).

        Returns True only when all tracked threads AND managed probe process groups have exited, or
        False when timed out (still-alive threads/pgids remain tracked in `alive_threads()` / `alive_pgids()`).
        """
        self._stop_event.set()
        self._all_datasets_cache.stop()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        cur = threading.current_thread()
        rem = None if deadline is None else max(0.0, deadline - time.monotonic())
        self._all_datasets_cache.close(timeout=rem)
        t = self._retry_thread
        if t is not None and t.is_alive() and t is not cur:
            rem = None if deadline is None else max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)
        with self._space_cache_lock:
            space_threads = [st for st in self._space_threads if st.is_alive()]
        for st in space_threads:
            if st is not cur and st.is_alive():
                rem = None if deadline is None else max(0.0, deadline - time.monotonic())
                st.join(timeout=rem)
        for pgid in self.alive_pgids():
            rem = 0.5 if deadline is None else max(0.0, deadline - time.monotonic())
            if rem <= 0:
                break
            if _terminate_process_group(pgid, grace_s=min(0.2, rem * 0.4), kill_wait_s=min(0.3, rem * 0.6)):
                with self._space_cache_lock:
                    self._space_pgids.discard(pgid)
        return (not any(th is not cur for th in self.alive_threads())) and (not self.alive_pgids())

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
                    "SELECT 1 FROM dataset_storage_auto_sync WHERE status IN ('deferred_space', 'starting') LIMIT 1"
                ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _space_token_locked(self, tid):
        return (self._space_global_gen, self._space_gen.get(tid, 0))

    def _bump_space_gen_locked(self, tid):
        nxt = self._space_gen.get(tid, 0) + 1
        self._space_gen[tid] = nxt
        return (self._space_global_gen, nxt)

    def invalidate_space_cache(self, target_id=None, *, wait_s=0.3):
        with self._space_cache_lock:
            if target_id is None:
                self._space_global_gen += 1
                self._space_cache.clear()
                self._space_refreshing.clear()
            else:
                self._space_gen[target_id] = self._space_gen.get(target_id, 0) + 1
                self._space_cache.pop(target_id, None)
                self._space_refreshing.pop(target_id, None)
        self._all_datasets_cache.invalidate(trigger_async=True, wait_s=wait_s)

    def _start_space_refresh_locked(self, target, timeout):
        tid = target["id"]
        if self._stop_event.is_set() or tid in self._space_refreshing:
            return
        probe_token = self._bump_space_gen_locked(tid)
        t = threading.Thread(
            target=self._refresh_space_async, args=(target, timeout, probe_token),
            daemon=True, name=f"space-{tid[:12]}",
        )
        self._space_refreshing[tid] = t
        self._space_threads.add(t)
        t.start()

    def probe_space_nonblocking(self, target, *, timeout=SPACE_PROBE_TIMEOUT_S):
        """Return cached space immediately for GET views; trigger async SSH probe without blocking request."""
        tid = target["id"]
        now_mono = time.monotonic()
        min_free = int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES))
        with self._space_cache_lock:
            cached = self._space_cache.get(tid)
            if cached is not None:
                res = dict(cached[1])
                res["min_free_bytes"] = min_free
                res["below_floor"] = (not res["ok"]) or (res["free_bytes"] is None) or (res["free_bytes"] < min_free)
                if (now_mono - cached[0]) >= SPACE_CACHE_TTL_S:
                    self._start_space_refresh_locked(target, timeout)
                return res
        if target.get("kind") == "ssh_tar":
            with self._space_cache_lock:
                self._start_space_refresh_locked(target, timeout)
            return {
                "ok": True,
                "pending": True,
                "free_bytes": None,
                "total_bytes": None,
                "min_free_bytes": min_free,
                "below_floor": False,
                "error": None,
            }
        return self.probe_space(target, fresh=False, timeout=timeout)

    def _refresh_space_async(self, target, timeout, probe_token):
        tid = target["id"]
        me = threading.current_thread()
        try:
            self._probe_space_inner(
                target, fresh=True, timeout=timeout, expected_token=probe_token,
            )
        except Exception:  # noqa: BLE001
            pass
        finally:
            with self._space_cache_lock:
                if self._space_refreshing.get(tid) is me:
                    self._space_refreshing.pop(tid, None)
                self._space_threads.discard(me)

    def _probe_space_inner(self, target, *, fresh=False, timeout=SPACE_PROBE_TIMEOUT_S, expected_token=None):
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
                    return res, False
        with self._space_cache_lock:
            if expected_token is not None:
                if self._stop_event.is_set() or self._space_token_locked(tid) != expected_token:
                    return {
                        "ok": False, "free_bytes": None, "total_bytes": None,
                        "min_free_bytes": int(target.get("min_free_bytes", DEFAULT_MIN_FREE_BYTES)),
                        "below_floor": True, "error": "superseded",
                    }, False
                probe_token = expected_token
            else:
                probe_token = self._bump_space_gen_locked(tid)
        prev_stop = getattr(_PROBE_CTX, "stop_event", None)
        prev_tracker = getattr(_PROBE_CTX, "pgid_tracker", None)
        _PROBE_CTX.stop_event = self._stop_event
        _PROBE_CTX.pgid_tracker = (self._space_cache_lock, self._space_pgids)
        try:
            probed = probe_target_space(target, timeout=timeout)
        finally:
            _PROBE_CTX.stop_event = prev_stop
            _PROBE_CTX.pgid_tracker = prev_tracker
        committed = False
        with self._space_cache_lock:
            if not self._stop_event.is_set() and self._space_token_locked(tid) == probe_token:
                self._space_cache[tid] = (time.monotonic(), dict(probed))
                committed = True
        return probed, committed

    def probe_space(self, target, *, fresh=False, timeout=SPACE_PROBE_TIMEOUT_S):
        probed, _ = self._probe_space_inner(target, fresh=fresh, timeout=timeout)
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
                        total += apply_space_margin(_estimate_write_bytes(ds, t_obj, arch_root))
                    except (ResultError, OSError):
                        pass
            elif bin_name == "job_offload" and mode == "offload-batch":
                plan_id = self._arg(argv, "--plan")
                if plan_id and re.fullmatch(r"[0-9a-f]{16}", plan_id):
                    plan_path = Path(self.jobs.data_root) / "_results" / "offload_plans" / f"{plan_id}.json"
                    try:
                        doc = json.loads(plan_path.read_text(encoding="utf-8"))
                        raw_sum = sum(
                            max(0, int(j.get("reclaimable_bytes") or 0))
                            for j in (doc.get("jobs") or []) if isinstance(j, dict)
                        )
                        total += apply_space_margin(raw_sum)
                    except (OSError, ValueError):
                        pass
        return total

    def ensure_target_space_for_write_locked(self, target, estimated_bytes):
        """Run a fresh fail-closed pre-start space check (with 10% margin and in-flight reservations).
        Caller must hold `self._space_lock`. Returns `(probe, reserved_bytes, required_bytes)`."""
        reserved = self._active_reserved_bytes_locked(target)
        probe = self.probe_space(target, fresh=True)
        try:
            check_target_space(target, estimated_bytes, reserved_bytes=reserved, probe=probe)
        except TargetSpaceError as exc:
            raise ResultError(409, "target_space_insufficient", str(exc), extra=exc.details) from exc
        return probe, reserved, apply_space_margin(estimated_bytes)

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

    def _dedup_accounting_full(self, *, force=False):
        """Compute deduplicated center disk accounting (inode + hardlink aware) across all registered datasets.

        Returns `(public_result, index)` where `index` carries internal path/inode maps used by
        `estimate_move_release()` so move planning shares the exact same scan without extra disk I/O.
        """
        key = self._dedup_cache_key()
        with self._dedup_lock:
            if not force and self._dedup_cache is not None and self._dedup_cache[0] == key:
                return self._dedup_cache[1], self._dedup_cache[2]

        jobs_root = Path(self.jobs.dir)
        arch_root = Path(self.jobs.dataset_archive.path) if self.jobs.dataset_archive else None

        refs_all = {}          # (job_or_none, path) -> set[rid]
        refs_active = {}       # (job_or_none, path) -> set[rid]
        file_meta = {}         # (job_or_none, path) -> (bytes, (dev, ino), nlink) if present on center else None
        inode_refs_all = {}    # (dev, ino) -> set[rid]
        inode_refs_active = {} # (dev, ino) -> set[rid]
        inode_info = {}        # (dev, ino) -> (bytes, nlink)
        inode_kinds = {}       # (dev, ino) -> set["archive"|"job_output"]
        ds_entries = {}        # rid -> {...}
        unreadable_datasets = []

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
                    res_manifest = self.results.manifest(rid)
                except ResultError as exc:
                    if exc.code != "result_not_found":
                        unreadable_datasets.append((rid, str(exc)))
                    continue
                sources = res_manifest.get("sources") or []
                dm_src = next(
                    (s for s in sources if isinstance(s, dict) and s.get("name") == dataset_download.SOURCE),
                    None,
                )
                if dm_src is None or dm_src.get("kind") == "external_reference":
                    if _is_compact_result_manifest(rid, res_manifest):
                        unreadable_datasets.append((rid, "缺少可读的本地 dataset-manifest"))
                    else:
                        for src in sources:
                            if isinstance(src, dict) and src.get("kind") == "job_output" and src.get("job_id") and src.get("path"):
                                try:
                                    refs_all.setdefault((src["job_id"], relative_path(src["path"])), set()).add(rid)
                                except ValueError:
                                    pass
                    continue
                try:
                    ds = dataset_download.Dataset(self.results, rid)
                except (ResultError, OSError) as exc:
                    unreadable_datasets.append((rid, str(exc)))
                    continue
                exp_files = 0
                exp_bytes = 0
                has_job = False
                has_arch = False
                present_keys = []
                all_keys = []
                for _, files in ds.frames.values():
                    for f in files:
                        exp_files += 1
                        exp_bytes += f["bytes"]
                        fkey = (f["job"], f["path"])
                        all_keys.append((fkey, f["bytes"]))
                        if f["job"] is None:
                            has_arch = True
                        else:
                            has_job = True
                        refs_all.setdefault(fkey, set()).add(rid)
                        if not is_sup:
                            refs_active.setdefault(fkey, set()).add(rid)
                        if fkey not in file_meta:
                            if f["job"] is None:
                                p = (arch_root / f["path"]) if arch_root else None
                            else:
                                p = jobs_root / f["job"] / "out" / f["path"]
                            meta = None
                            if p is not None:
                                try:
                                    st = os.lstat(p)
                                    if stat.S_ISREG(st.st_mode) and st.st_size == f["bytes"]:
                                        meta = (f["bytes"], (st.st_dev, st.st_ino), int(st.st_nlink))
                                except OSError:
                                    meta = None
                            file_meta[fkey] = meta
                        meta = file_meta[fkey]
                        if meta is not None:
                            sz, ino, nlink = meta
                            present_keys.append((fkey, sz))
                            inode_info[ino] = (sz, nlink)
                            inode_refs_all.setdefault(ino, set()).add(rid)
                            if not is_sup:
                                inode_refs_active.setdefault(ino, set()).add(rid)
                            inode_kinds.setdefault(ino, set()).add("archive" if f["job"] is None else "job_output")
                kind = "archive" if (has_arch and not has_job) else "mixed" if (has_arch and has_job) else "job_output"
                ds_entries[rid] = {
                    "superseded": is_sup,
                    "kind": kind,
                    "expected_files": exp_files,
                    "expected_bytes": exp_bytes,
                    "present_keys": present_keys,
                    "all_keys": all_keys,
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

        for ino, (sz, _nlink) in inode_info.items():
            is_act = bool(inode_refs_active.get(ino))
            kinds = inode_kinds.get(ino, ())
            buckets = [sum_total]
            if "archive" in kinds:
                buckets.append(sum_arch)
            if "job_output" in kinds:
                buckets.append(sum_job)
            for b in buckets:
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

            # Group this dataset's present paths by inode so hardlinks (including external
            # hardlinks outside registered manifests such as legacy `datasets/` trees) are
            # accounted for accurately.
            rid_inodes = {}  # ino -> [sz, nlink, set[fkey], file_count]
            for fkey, sz in pkeys:
                _, ino, nlink = file_meta[fkey]
                rec = rid_inodes.get(ino)
                if rec is None:
                    rid_inodes[ino] = [sz, nlink, {fkey}, 1]
                else:
                    rec[2].add(fkey)
                    rec[3] += 1

            excl_files = 0
            excl_bytes = 0
            excl_act_files = 0
            excl_act_bytes = 0
            sup_only_files = 0
            sup_only_bytes = 0
            pinned_hl_files = 0
            pinned_hl_bytes = 0
            for ino, (sz, nlink, fkey_set, fcount) in rid_inodes.items():
                own_links = len(fkey_set)
                external_hl = nlink > own_links
                if external_hl:
                    pinned_hl_files += fcount
                    pinned_hl_bytes += sz
                if len(inode_refs_all.get(ino, ())) == 1 and not external_hl:
                    excl_files += fcount
                    excl_bytes += sz
                act_set = inode_refs_active.get(ino)
                if not act_set:
                    sup_only_files += fcount
                    sup_only_bytes += sz
                elif (not is_sup) and len(act_set) == 1 and not external_hl:
                    excl_act_files += fcount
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
                "pinned_hardlink_files": pinned_hl_files,
                "pinned_hardlink_bytes": pinned_hl_bytes,
                "shared_present_bytes": max(0, pres_bytes - excl_bytes),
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
        index = {
            "refs_all": refs_all,
            "file_meta": file_meta,
            "ds_entries": ds_entries,
            "unreadable_datasets": unreadable_datasets,
        }
        with self._dedup_lock:
            self._dedup_cache = (key, result, index)
        return result, index

    def _dedup_accounting(self, *, force=False):
        """Compute deduplicated center disk accounting across all registered datasets (cached)."""
        result, _ = self._dedup_accounting_full(force=force)
        return result

    def estimate_move_release(self, target_id, *, refresh=False):
        """Estimate the TRUE center disk bytes freed by moving each dataset to `target_id`.

        Matches `_remove_moved_sources` + OS unlink semantics:
        - Any file referenced by ANOTHER registered dataset (including superseded versions) that is NOT
          verified as `moved` on `target_id` is protected and will not be unlinked.
        - Any unprotected file whose `st_nlink` exceeds the number of distinct paths in `rid` that will
          be unlinked remains pinned on center disk by another hardlink (e.g. a legacy `datasets/` tree)
          and frees 0 bytes.
        - Fails closed if another un-moved dataset's local `dataset-manifest` is unreadable.
        """
        _, idx = self._dedup_accounting_full(force=refresh)
        target = self._by_id.get(target_id)
        is_archive_frames = bool(target and target.get("layout") == "archive_frames")
        moved_on_target = _verified_moved_results(self.db_path, target_id)
        retired_map = _retired_superseded_replacements_map(self.results, self.db_path)

        unreadable_unmoved = [(rid, err) for rid, err in idx["unreadable_datasets"] if rid not in moved_on_target]
        if unreadable_unmoved:
            sample = "; ".join(f"{rid}: {err}" for rid, err in unreadable_unmoved[:3])
            raise ResultError(
                409,
                "offload_plan_unreadable_manifest",
                f"存在无法读取本地清单的未迁移数据集，无法准确评估释放空间：{sample}",
            )

        refs_all = idx["refs_all"]
        file_meta = idx["file_meta"]
        out = {}
        for rid, info in idx["ds_entries"].items():
            retired_exempt = _retired_superseded_exempt_for(retired_map, rid, moved_on_target)
            blocking = set()
            protected_files = 0
            protected_inodes = {}
            unprotected_inodes = {}  # ino -> [sz, nlink, set[fkey], file_count]

            for fkey, sz in info["present_keys"]:
                other_unmoved = [
                    o for o in refs_all.get(fkey, ())
                    if o != rid and o not in moved_on_target and o not in retired_exempt
                ]
                meta = file_meta.get(fkey)
                if meta is None:
                    continue
                _, ino, nlink = meta
                if other_unmoved:
                    protected_files += 1
                    protected_inodes[ino] = sz
                    blocking.update(other_unmoved)
                    continue
                rec = unprotected_inodes.get(ino)
                if rec is None:
                    unprotected_inodes[ino] = [sz, nlink, {fkey}, 1]
                else:
                    rec[2].add(fkey)
                    rec[3] += 1

            release_files = 0
            release_bytes = 0
            pinned_hl_files = 0
            pinned_hl_bytes = 0
            for ino, (sz, nlink, fkey_set, fcount) in unprotected_inodes.items():
                if nlink <= len(fkey_set):
                    release_files += fcount
                    release_bytes += sz
                else:
                    pinned_hl_files += fcount
                    pinned_hl_bytes += sz

            cold_write_upper = 0
            seen_cold_fkeys = set()
            for fkey, sz in info["all_keys"]:
                if fkey in seen_cold_fkeys:
                    continue
                seen_cold_fkeys.add(fkey)
                if is_archive_frames and fkey[0] is None:
                    if any(o in moved_on_target for o in refs_all.get(fkey, ())):
                        continue
                cold_write_upper += sz

            out[rid] = {
                "release_files": release_files,
                "release_bytes": release_bytes,
                "protected_files": protected_files,
                "protected_bytes": sum(protected_inodes.values()),
                "blocking_datasets": sorted(blocking),
                "pinned_hardlink_files": pinned_hl_files,
                "pinned_hardlink_bytes": pinned_hl_bytes,
                "cold_write_upper_bytes": cold_write_upper,
            }
        return out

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
            dedup = self._dedup_accounting(force=refresh)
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
                    "pinned_hardlink_files": entry["pinned_hardlink_files"],
                    "pinned_hardlink_bytes": entry["pinned_hardlink_bytes"],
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
        sync_readable = None
        if ds is not None and center is not None:
            sync_readable = (center["status"] == "present") or self._all_files_readable_with_fallback(ds)
        for t in self._targets:
            space = self.probe_space(t, fresh=refresh)
            pub = public_target(t, space=space)
            tid = t["id"]
            seen_ids.add(tid)
            saved = saved_by_target.get(tid)
            auto_rec = auto_by_target.get(tid)
            active = active_by_target.get(tid)
            can_sync = bool(
                ds is not None
                and sync_readable
                and pub["available"]
                and "sync" in pub["modes"]
            )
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
            if saved_status is None and auto_rec and auto_rec["status"] == "deferred_space" and not is_sup:
                saved_status = "deferred_space"
            if saved_status == "deferred_space" and is_sup:
                saved_status = "skipped_superseded"
            effective_status = "running" if active else (saved_status or "none")
            effective_actor = (
                active["actor"] if active
                else ("auto" if effective_status == "deferred_space" else latest_actor_by_target.get(tid))
            )
            effective_error = (
                saved["error"] if (saved and saved.get("error"))
                else (auto_rec["error"] if (auto_rec and effective_status == "deferred_space") else None)
            )
            entry_can_delete = pub["can_delete"]
            delete_eligible = pub["can_delete"]
            delete_blocked_reason = None
            delete_replacements = []
            if _is_cold_archive_delete_target(t):
                present_on_cold = saved_status in ("synced", "moved", "failed")
                if not present_on_cold and pub["available"]:
                    try:
                        present_on_cold = _cold_frames_txt_present(t["path"], rid)
                    except StorageError:
                        present_on_cold = True
                if not present_on_cold and saved_status != "deleted":
                    rm = _load_cold_delete_resume(self.db_path, rid, t["id"])
                    if rm and rm.get("phase") in ("removing_marker", "finalize_audit"):
                        present_on_cold = True
                if present_on_cold and effective_status != "running":
                    pre = _evaluate_cold_delete_preconditions(
                        self.results, self.db_path, self._targets, t, rid, self.jobs.dir, arch_root,
                        strict_disk=True, verify_cold_disk=True, verify_replica_live_local_only=True,
                    )
                    entry_can_delete = bool(pre["eligible"])
                    delete_eligible = bool(pre["eligible"])
                    delete_blocked_reason = pre["reason"]
                    delete_replacements = pre["replacements"]
                else:
                    entry_can_delete = False
                    delete_eligible = False
            merged.append({
                **pub,
                "can_delete": entry_can_delete,
                "delete_eligible": delete_eligible,
                "delete_blocked_reason": delete_blocked_reason,
                "delete_replacements": delete_replacements,
                "status": effective_status,
                "mode": active["mode"] if active else (saved["mode"] if saved else ("sync" if effective_status == "deferred_space" else None)),
                "actor": effective_actor,
                "can_sync": can_sync,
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
        out = {
            "schema_version": 1,
            "result_id": rid,
            "has_manifest": has_manifest,
            "expected": expected,
            "center": center,
            "targets": merged,
            "history": history,
        }
        signoff_svc = getattr(self.jobs, "redteam_signoff", None)
        if signoff_svc is not None:
            try:
                out["redteam_signoff"] = signoff_svc.get(rid)
            except ResultError:
                out["redteam_signoff"] = None
        return out

    def all_datasets(self, *, refresh=False, cached=False):
        """Summary of per-version external storage states.

        When `cached=True` (dashboard GETs), serves from materialized SnapshotCache (<5ms) without blocking
        on synchronous SSH probes and overlays the live nonblocking space snapshot (<0.1ms) so space probe
        completions reflect immediately without invalidating/discarding the heavy dedup scan.
        """
        if cached:
            snap = self._all_datasets_cache.get(refresh=refresh, sync_refresh=False)
            if isinstance(snap, dict):
                snap_by_id = {
                    t["id"]: t for t in (snap.get("targets") or [])
                    if isinstance(t, dict) and t.get("id")
                }
                live_targets = []
                for t in self._targets:
                    pub = public_target(t, space=self.probe_space_nonblocking(t))
                    prev = snap_by_id.get(t["id"])
                    pub["deferred_auto_sync_count"] = (
                        prev.get("deferred_auto_sync_count", 0) if prev is not None else 0
                    )
                    live_targets.append(pub)
                return {**snap, "targets": live_targets}
            return snap
        return self._compute_all_datasets(refresh=refresh, nonblocking_space=False)

    def _compute_all_datasets(self, *, refresh=False, nonblocking_space=False):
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
                "WHERE status='deferred_space'"
            ).fetchall()

        with self.results._db() as rdb:
            superseded_ids = {r[0] for r in rdb.execute("SELECT DISTINCT superseded_id FROM supersessions").fetchall()}

        active_map = {}
        active_list = []
        queue = self.jobs.dispatch.queue
        state_slots = ",".join("?" for _ in ACTIVE_STATES)
        with queue._transaction() as db:
            qrows = db.execute(
                f"SELECT * FROM jobs WHERE state IN ({state_slots}) ORDER BY sequence DESC",
                tuple(ACTIVE_STATES),
            ).fetchall()
        for raw_row in qrows:
            row = queue._row(raw_row)
            spec = row["spec"]
            if spec.get("bin") != "dataset_storage":
                continue
            argv = spec.get("argv") or []
            j_rid = self._arg(argv, "--result-id")
            j_tid = self._arg(argv, "--target-id")
            j_mode = self._arg(argv, "--mode")
            active_list.append({
                "job_id": row["job_id"],
                "queue_state": row["state"],
                "result_id": j_rid,
                "target_id": j_tid,
                "mode": j_mode,
            })
            if j_rid and j_tid and (j_rid, j_tid) not in active_map:
                active_map[(j_rid, j_tid)] = {
                    "job_id": row["job_id"],
                    "mode": j_mode,
                    "actor": spec.get("actor_id"),
                    "queue_state": row["state"],
                }

        dedup = self._dedup_accounting(force=refresh)
        arch_root = self.jobs.dataset_archive.path if self.jobs.dataset_archive else None
        locations_by_pair = {(r["result_id"], r["target_id"]): dict(r) for r in rows}
        if nonblocking_space:
            pub_by_id = {t["id"]: public_target(t, space=self.probe_space_nonblocking(t)) for t in self._targets}
        else:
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
            t_cfg = self._by_id.get(tid)
            active = active_map.get((rid, tid))
            eff_status = "running" if active else r["status"]
            if eff_status == "deferred_space" and rid in superseded_ids:
                eff_status = "skipped_superseded"
            if eff_status == "deferred_space" and tid in deferred_counts:
                deferred_counts[tid] += 1
            eff_actor = (
                active["actor"] if active
                else ("auto" if eff_status == "deferred_space" else op_actors.get((rid, tid)))
            )
            entry_can_delete = pub["can_delete"] if pub else False
            delete_eligible = entry_can_delete
            delete_blocked_reason = None
            delete_replacements = []
            if t_cfg is not None and _is_cold_archive_delete_target(t_cfg):
                if r["status"] in ("synced", "moved", "failed") and eff_status != "running":
                    pre = _evaluate_cold_delete_preconditions(
                        self.results, self.db_path, self._targets, t_cfg, rid, self.jobs.dir, arch_root,
                        active_jobs=active_list, dedup_per_dataset=dedup["per_dataset"],
                        strict_disk=False, locations_by_pair=locations_by_pair,
                    )
                    entry_can_delete = bool(pre["eligible"])
                    delete_eligible = bool(pre["eligible"])
                    delete_blocked_reason = pre["reason"]
                    delete_replacements = pre["replacements"]
                else:
                    entry_can_delete = False
                    delete_eligible = False
            items.setdefault(rid, []).append({
                "id": tid,
                "name": pub["name"] if pub else r["target_name"],
                "role": pub["role"] if pub else r["target_role"],
                "kind": pub["kind"] if pub else "unconfigured",
                "layout": pub["layout"] if pub else None,
                "auto_sync": pub["auto_sync"] if pub else False,
                "min_free_bytes": pub["min_free_bytes"] if pub else None,
                "can_delete": entry_can_delete,
                "delete_eligible": delete_eligible,
                "delete_blocked_reason": delete_blocked_reason,
                "delete_replacements": delete_replacements,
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
                "protected_files": r["protected_files"],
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
            eff_status = "running" if active else "deferred_space"
            if eff_status == "deferred_space":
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
                            "WHERE result_id=? AND target_id=? AND status='deferred_space'",
                            (time.time(), rid, tid),
                        )
                        db.execute(
                            "UPDATE dataset_storage_locations SET status='skipped_superseded', error=NULL, updated_at=? "
                            "WHERE result_id=? AND target_id=? AND status='deferred_space'",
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
            if center["kind"] != "archive" or not (center["verified"] or self._all_files_readable_with_fallback(ds)):
                return None

            signoff_svc = getattr(self.jobs, "redteam_signoff", None)
            if signoff_svc is not None and target["role"] in DELIVERY_GATED_ROLES:
                allowed, code, reason, _ = signoff_svc.check_replica_allowed(rid)
                if not allowed:
                    if is_retry and code == "dataset_vetoed":
                        with self._db(write=True) as db:
                            db.execute(
                                "UPDATE dataset_storage_auto_sync SET status='skipped_vetoed', error=?, at=? "
                                "WHERE result_id=? AND target_id=? AND status='deferred_space'",
                                (reason, time.time(), rid, tid),
                            )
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
                            "WHERE result_id=? AND target_id=? AND status='deferred_space'",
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
                    db.execute(
                        "INSERT INTO dataset_storage_auto_sync (result_id, target_id, at, status, job_id, error, attempts) "
                        "VALUES (?, ?, ?, 'starting', NULL, NULL, ?)",
                        (rid, tid, now, attempt),
                    )
                else:
                    if existing is None or existing["status"] != "deferred_space":
                        return None
                    attempt = int(existing["attempts"] or 0) + 1
                    was_deferred = True
                    cur = db.execute(
                        "UPDATE dataset_storage_auto_sync SET status='starting', job_id=NULL, attempts=?, at=? "
                        "WHERE result_id=? AND target_id=? AND status='deferred_space'",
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
                                "UPDATE dataset_storage_auto_sync SET status='deferred_space', at=? "
                                "WHERE result_id=? AND target_id=? AND status='starting' AND attempts=?",
                                (now, rid, tid, attempt),
                            )
                        return {"result_id": rid, "target_id": tid, "status": "deferred_space", "job_id": None, "error": err_text}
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
                            "UPDATE dataset_storage_auto_sync SET status='deferred_space', error=?, at=? "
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
                        insert_op=False,
                    )
                    return {"result_id": rid, "target_id": tid, "status": "deferred_space", "job_id": None, "error": err_text, "probe_failed": True}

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
        catch up automatically on future auto-sync triggers, storage completions, or periodic sweeps."""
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
                if not res.get("probe_failed"):
                    self.retry_deferred_auto_sync(target_id=target["id"], exclude_result_id=rid)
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

    def retry_deferred_auto_sync(self, target_id=None, *, exclude_result_id=None):
        """Retry auto-sync datasets previously deferred due to insufficient target free space."""
        if self._stop_event.is_set():
            return []
        self._reconcile_orphaned_auto_sync()
        with self._db() as db:
            if target_id is not None:
                rows = db.execute(
                    "SELECT result_id, target_id FROM dataset_storage_auto_sync "
                    "WHERE status='deferred_space' AND target_id=? ORDER BY at ASC",
                    (target_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT result_id, target_id FROM dataset_storage_auto_sync "
                    "WHERE status='deferred_space' ORDER BY at ASC"
                ).fetchall()
        outcomes = []
        probe_failed_targets = set()
        for r in rows:
            rid, tid = r["result_id"], r["target_id"]
            if exclude_result_id is not None and rid == exclude_result_id:
                continue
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

    def _all_files_readable_with_fallback(self, ds):
        """True when every manifest file of `ds` opens with exact declared byte size via center or cold fallback."""
        if not self.has_archive_fallback():
            return False
        try:
            for _, files in ds.frames.values():
                for f in files:
                    with ds.open(f):
                        pass
            return True
        except (FileNotFoundError, ResultError, OSError, ValueError):
            return False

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
            if not _target_supports_delete(target):
                raise ResultError(
                    409, "storage_delete_unsupported",
                    f"存储目标 {target['name']} 使用 {target['layout']} 布局，不支持按版本删除",
                )
        elif mode not in target["modes"]:
            raise ResultError(409, "storage_mode_unsupported", f"存储目标 {target['name']} 不支持 {mode}")
        available, reason = _target_availability(target)
        if not available:
            raise ResultError(409, "storage_target_unavailable", reason or f"存储目标 {target['name']} 当前不可用")

        src_manifest = self.results.manifest(rid)
        if not src_manifest.get("dataset"):
            raise ResultError(409, "not_a_dataset", "该结果不是数据集")
        if mode in ("sync", "move") and target["role"] in DELIVERY_GATED_ROLES:
            signoff_svc = getattr(self.jobs, "redteam_signoff", None)
            if signoff_svc is not None:
                allowed, code, reason, rec = signoff_svc.check_replica_allowed(rid)
                if not allowed:
                    status_code = 403 if code in ("redteam_signoff_required", "self_signoff_forbidden") else 409
                    raise ResultError(
                        status_code,
                        code or "redteam_signoff_required",
                        reason or "该数据集尚未获得独立红队签字 PASS，禁止同步至交付副本",
                        extra={"audit_status": rec.get("audit_status"), "verdict": rec.get("verdict")},
                    )
        ds = None
        arch_root = self.jobs.dataset_archive.path if self.jobs.dataset_archive else None
        if mode != "delete":
            ds = dataset_download.Dataset(self.results, rid)
            center = self._center_presence(ds)
            if center["status"] != "present":
                can_complete_move = False
                if mode == "sync" and self._all_files_readable_with_fallback(ds):
                    can_complete_move = True
                elif mode == "move" and target["kind"] == "directory" and target["layout"] == "archive_frames":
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
            is_cold_del = _is_cold_archive_delete_target(target)
            cold_job_id = None
            admit_cb = None
            if is_cold_del:
                if actor not in ADMIN_ACTORS:
                    raise ResultError(403, "admin_required", "冷存储删除需要管理员权限")
                pre = _evaluate_cold_delete_preconditions(
                    self.results, self.db_path, self._targets, target, rid, self.jobs.dir, arch_root,
                    strict_disk=True, verify_cold_disk=True, verify_replica_live=True, ssh_timeout_s=25,
                )
                if not pre["eligible"]:
                    raise ResultError(
                        409, pre["code"] or "cold_delete_blocked",
                        pre["reason"] or "冷存储删除前提不满足，拒绝删除",
                    )
                handoff_tid = pre.get("handoff_cold_target")
                disk_key = self.disk_resource_key(target)
                resources = [
                    f"dataset-storage:{rid}:{target_id}",
                    f"storage-write:{disk_key}",
                    f"cold-delete-lock:{target_id}",
                ]
                guarded_reps = list(pre["replacements"])
                if handoff_tid:
                    resources.append(f"dataset-storage:{rid}:{handoff_tid}")
                    resources.append(f"cold-delete-lock:{handoff_tid}")
                    resources.append(f"dataset-storage-guard:handoff:{handoff_tid}")
                    guarded_reps.append(f"handoff:{handoff_tid}")
                else:
                    resources.extend(f"dataset-storage-guard:{rep}" for rep in pre["replacements"])
                cold_job_id = secrets.token_hex(6)
                admit_cb = lambda: _record_cold_delete_grant(
                    self.db_path, cold_job_id, rid, target_id, actor,
                    guarded_replacements=guarded_reps,
                )
            else:
                resources = [f"dataset-storage:{rid}:{target_id}", f"dataset-storage-guard:{rid}"]
            label = f"从{target['name']}删除数据集：{rid}"
            argv = ["--result-id", rid, "--target-id", target_id, "--mode", mode, "--out", "@out"]
            spec = {
                "bin": "dataset_storage",
                "argv": argv,
                "label": label,
                "device_access": "none",
                "resources": resources,
                **({"actor_id": actor} if actor else {}),
            }
            try:
                job = self.jobs.start(
                    spec, b"", request_id=request_id, admit=admit_cb, internal=True, job_id=cold_job_id
                )
            except BaseException:
                if is_cold_del and cold_job_id:
                    try:
                        _consume_cold_delete_grant(self.db_path, cold_job_id)
                    except sqlite3.Error:
                        pass
                raise
        else:
            with self._space_lock:
                active = [
                    j for j in self._storage_jobs_for(rid)
                    if j["target_id"] == target_id and j["queue_state"] in ACTIVE_STATES
                ]
                if active:
                    raise ResultError(409, "storage_job_running", f"该版本到 {target['name']} 已有存储作业进行中：{active[0]['job_id']}")
                estimated_bytes = _estimate_write_bytes(ds, target, arch_root)
                _, _, required_bytes = self.ensure_target_space_for_write_locked(target, estimated_bytes)
                verb = "挪动" if mode == "move" else "同步"
                label = f"{verb}数据集：{rid} → {target['name']}"
                argv = ["--result-id", rid, "--target-id", target_id, "--mode", mode, "--out", "@out"]
                disk_key = self.disk_resource_key(target)
                resources = [f"dataset-storage:{rid}:{target_id}", f"storage-write:{disk_key}"]
                if mode == "move":
                    resources.append(f"dataset-storage-guard:{rid}")
                spec = {
                    "bin": "dataset_storage",
                    "argv": argv,
                    "label": label,
                    "device_access": "none",
                    "resources": resources,
                    **({"actor_id": actor} if actor else {}),
                }
                job = self.jobs.start(spec, b"", request_id=request_id, internal=True)
                if job.get("state") != "finished":
                    self.record_space_reservation(job["id"], target_id, required_bytes)
        self._all_datasets_cache.invalidate(trigger_async=True, wait_s=0.25)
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
    except KeyboardInterrupt:
        try:
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGINT)
        except OSError:
            pass
        sys.exit(130)
    except (StorageError, ResultError, OSError, ValueError) as exc:
        sys.exit(f"dataset_storage: {exc}")


if __name__ == "__main__":
    _main()
