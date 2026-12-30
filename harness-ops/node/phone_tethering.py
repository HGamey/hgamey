"""Phone reverse tethering (gnirehtet) observation, relay control, and leased per-phone jobs.

Status observation (`GET /tethering`) and center relay startup (`POST /tethering/relay/start`)
run directly without touching phone leases. Per-phone enable / disable actions run as
`bin=phone_tethering` platform jobs with `device_access="write"` and per-phone resource
reservation (+ `devlock` on nodes where configured) so toggling reverse tethering queues
behind active jobs on that phone and is recorded in `/dash/jobs` and `tethering_audit`.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote
import xml.etree.ElementTree as ET

from device_registry import DeviceRegistry, RegistryError

DEFAULT_SERVICE = "gnirehtet-relay.service"
DEFAULT_PORT = 31416
CLIENT_PACKAGE = "com.genymobile.gnirehtet"
OPLUS_ELSA_CONFIG_PATH = "/data/oplus/os/bpm/sys_elsa_config_list.xml"
PACKAGE_RE = re.compile(r"(?=.{1,256}\Z)[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+\Z")
SERIAL_RE = re.compile(r"[A-Za-z0-9._:@-]{1,128}\Z")
INET_RE = re.compile(r"\binet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+)")
PROBE_TIMEOUT_S = 3.0
ACTION_TIMEOUT_S = 15.0
PHONEFARM_INSTALL_TIMEOUT_S = 300.0
CACHE_TTL_S = 2.0
ACTIVE_JOB_STATES = ("preparing", "queued", "claimed", "blocked")
VALID_ACTIONS = {"enable", "disable"}


class TetheringError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def _default_gnirehtet_bin(explicit=None):
    candidates = [
        explicit,
        os.environ.get("GNIREHTET_BIN"),
        shutil.which("gnirehtet"),
        os.path.expanduser("~/gnirehtet/gnirehtet"),
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.abspath(path)
    return None


def _default_gnirehtet_apk(bin_path):
    env_apk = os.environ.get("GNIREHTET_APK")
    candidates = [env_apk]
    if bin_path:
        candidates.append(os.path.join(os.path.dirname(bin_path), "gnirehtet.apk"))
    candidates.append(os.path.expanduser("~/gnirehtet/gnirehtet.apk"))
    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return None


def _run_cmd(argv, *, cwd=None, env=None, timeout=PROBE_TIMEOUT_S):
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )
        out = (proc.stdout or b"").decode("utf-8")
        err = (proc.stderr or b"").decode("utf-8", errors="replace")
        return proc.returncode, out, err
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        return -1, "", str(exc)


def _port_listening(port, host="127.0.0.1", timeout=0.25):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def parse_adb_devices(output):
    """Return set of online adb device serials from `adb devices` output."""
    online = set()
    for line in (output or "").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            online.add(parts[0])
    return online


def parse_reverse_list(output, port=DEFAULT_PORT):
    """Return True if localabstract:gnirehtet -> tcp:<port> is present."""
    target = f"tcp:{int(port)}"
    for line in (output or "").splitlines():
        parts = line.split()
        if "localabstract:gnirehtet" in parts and target in parts:
            return True
    return False


def parse_tun0_output(returncode, output):
    """Return (present: bool, cidr: str | None) from `ip -o addr show dev tun0`."""
    if returncode != 0:
        return False, None
    m = INET_RE.search(output or "")
    if m:
        return True, m.group(1)
    if "tun0" in (output or "") and "UP" in (output or ""):
        return True, None
    return False, None


def parse_deviceidle_whitelist(output, package=CLIENT_PACKAGE):
    """Return True if `package` appears in `dumpsys deviceidle whitelist` output."""
    for line in (output or "").splitlines():
        if package in [tok.strip() for tok in line.split(",")]:
            return True
    return False


def parse_appops_allow(output, op_name):
    """Return True if `cmd appops get <pkg> <op>` shows `<op>: allow`."""
    return bool(re.search(rf"\b{re.escape(op_name)}\s*:\s*allow\b", output or "", re.IGNORECASE))


def parse_standby_bucket(returncode, output):
    """Return (active_or_exempt: bool, bucket_label: str | None) from `am get-standby-bucket <pkg>`."""
    if returncode != 0:
        return False, None
    tokens = (output or "").strip().split()
    if not tokens:
        return False, None
    raw = tokens[-1].strip()
    low = raw.lower()
    if low in ("exempted", "active"):
        return True, low
    if raw.isdigit():
        val = int(raw)
        if val <= 5:
            return True, f"exempted({val})"
        if val <= 10:
            return True, f"active({val})"
        return False, raw
    return False, raw


def parse_package_uid(returncode, output, package=CLIENT_PACKAGE):
    """Extract numeric ASCII Android UID from `pm list packages -U <pkg>` output."""
    if returncode != 0 or not isinstance(package, str) or not PACKAGE_RE.fullmatch(package):
        return None
    pat = re.compile(rf"^package:{re.escape(package)}\s+uid:(\S+)\s*$")
    ascii_digits = re.compile(r"[0-9]+\Z")
    for line in (output or "").splitlines():
        m = pat.match(line.strip())
        if not m:
            continue
        parts = m.group(1).split(",")
        if parts and all(part and ascii_digits.fullmatch(part) for part in parts):
            return parts[0]
    return None


def _needs_su_fallback(returncode, stdout, stderr):
    """True when an adb shell command failed due to explicit Android permission / SecurityException."""
    combined = f"{stderr or ''}\n{stdout or ''}".lower()
    if any(
        tok in combined
        for tok in (
            "securityexception",
            "permission denial",
            "does not have android.permission.",
        )
    ):
        return True
    if "neither user " in combined and " has android.permission." in combined:
        return True
    if returncode == 0:
        return False
    return any(tok in combined for tok in ("permission denied", "operation not permitted"))


def _run_shell_with_su_fallback(adb_bin, serial, shell_tokens, *, devlock_bin, owner, runner):
    """Run `[adb, -s, serial, 'shell', *quoted_tokens]` under devlock; on SecurityException / permission denial,
    retry once via `su -c <single-quoted cmd>` (gracefully returns the fallback result without raising)."""
    quoted_tokens = [shlex.quote(tok) for tok in shell_tokens]
    direct_argv = [adb_bin, "-s", serial, "shell", *quoted_tokens]
    rc, out, err = runner(_with_devlock(direct_argv, devlock_bin, owner, serial), timeout=PROBE_TIMEOUT_S)
    if not _needs_su_fallback(rc, out, err):
        return rc, out, err, False
    inner = " ".join(quoted_tokens)
    su_argv = [adb_bin, "-s", serial, "shell", f"su -c {shlex.quote(inner)}"]
    rc_su, out_su, err_su = runner(_with_devlock(su_argv, devlock_bin, owner, serial), timeout=PROBE_TIMEOUT_S)
    return rc_su, out_su, err_su, True


def _unfreeze_client_cgroup(adb_bin, serial, *, devlock_bin, owner, runner, package=CLIENT_PACKAGE):
    """Detect and unfreeze UID-level cgroup freezer (`/sys/fs/cgroup/uid_<uid>/cgroup.freeze == 1`, e.g. ColorOS 15)
    via `su -c`. Gracefully no-ops on non-root devices or kernels without that file."""
    if not isinstance(package, str) or not PACKAGE_RE.fullmatch(package):
        return {"checked": False, "uid": None, "was_frozen": False, "unfrozen": False}
    rc_uid, out_uid, _ = runner(
        _with_devlock([adb_bin, "-s", serial, "shell", "pm", "list", "packages", "-U", package], devlock_bin, owner, serial),
        timeout=PROBE_TIMEOUT_S,
    )
    uid = parse_package_uid(rc_uid, out_uid, package)
    if not uid:
        return {"checked": False, "uid": None, "was_frozen": False, "unfrozen": False}
    freeze_path = f"/sys/fs/cgroup/uid_{uid}/cgroup.freeze"
    rc_rd, out_rd, _, _ = _run_shell_with_su_fallback(
        adb_bin, serial, ["cat", freeze_path], devlock_bin=devlock_bin, owner=owner, runner=runner
    )
    if rc_rd != 0:
        return {"checked": False, "uid": uid, "was_frozen": False, "unfrozen": False}
    val = (out_rd or "").strip()
    if val == "0":
        return {"checked": True, "uid": uid, "was_frozen": False, "unfrozen": False}
    if val != "1":
        return {"checked": False, "uid": uid, "was_frozen": False, "unfrozen": False}
    rc_wr, out_wr, err_wr = runner(
        _with_devlock(
            [adb_bin, "-s", serial, "shell", f"su -c {shlex.quote(f'echo 0 > {freeze_path}')}"],
            devlock_bin, owner, serial,
        ),
        timeout=PROBE_TIMEOUT_S,
    )
    if rc_wr != 0:
        msg = (err_wr or out_wr or f"exit {rc_wr}").strip()
        print(f"[warn] unfreeze {freeze_path} failed (exit {rc_wr}): {msg}", flush=True)
        return {"checked": True, "uid": uid, "was_frozen": True, "unfrozen": False}
    print(f"[info] unfroze cgroup {freeze_path}", flush=True)
    return {"checked": True, "uid": uid, "was_frozen": True, "unfrozen": True}


def _upsert_oplus_hans_whitelist_xml(xml_text, package=CLIENT_PACKAGE):
    """Ensure `<whitePkg name="<package>" category="100"/>` is a direct child of `<filter-conf>`
    in ColorOS `sys_elsa_config_list.xml`. Validates both input and output with `ET.fromstring`.
    Returns `(new_xml_or_None, status)` where status is one of `"already_exempt"`, `"added"`,
    `"updated"`, `"invalid_package"`, or `"invalid_xml"`."""
    if not isinstance(package, str) or not PACKAGE_RE.fullmatch(package):
        return None, "invalid_package"
    if not isinstance(xml_text, str) or not xml_text.strip():
        return None, "invalid_xml"
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None, "invalid_xml"
    if root.tag != "filter-conf":
        return None, "invalid_xml"

    direct_white_pkgs = [child for child in root if child.tag == "whitePkg"]
    for child in direct_white_pkgs:
        if child.attrib.get("name") == package and child.attrib.get("category") == "100":
            return None, "already_exempt"
    has_direct_pkg = any(child.attrib.get("name") == package for child in direct_white_pkgs)

    comment_spans = [
        (c.start(), c.end()) for c in re.finditer(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>", xml_text, re.DOTALL)
    ]

    def _in_comment(pos):
        return any(s <= pos < e for s, e in comment_spans)

    attrs_src = r"""(?:"[^"]*"|'[^']*'|[^>"'])*"""
    root_open = next(
        (m for m in re.finditer(rf"<filter-conf\b({attrs_src})>", xml_text) if not _in_comment(m.start())),
        None,
    )
    root_closes = [
        m for m in re.finditer(r"</filter-conf\s*>", xml_text) if not _in_comment(m.start())
    ]
    if not root_open or not root_closes:
        return None, "invalid_xml"
    root_open_end = root_open.end()
    root_close_start = root_closes[-1].start()
    if root_close_start < root_open_end:
        return None, "invalid_xml"

    tag_re = re.compile(rf"<whitePkg\b({attrs_src}?)(/?)>")
    name_re = re.compile(r"""\bname\s*=\s*(?:"([^"]*)"|'([^']*)')""")
    cat_re = re.compile(r"""\bcategory\s*=\s*(?:"([^"]*)"|'([^']*)')""")

    def _verify_candidate(candidate_xml):
        try:
            root_after = ET.fromstring(candidate_xml)
        except ET.ParseError:
            return False
        if root_after.tag != "filter-conf":
            return False
        pkg_children = [
            c for c in root_after if c.tag == "whitePkg" and c.attrib.get("name") == package
        ]
        return len(pkg_children) == 1 and pkg_children[0].attrib.get("category") == "100"

    first_white_pos = None
    for m in tag_re.finditer(xml_text, root_open_end, root_close_start):
        if _in_comment(m.start()):
            continue
        if first_white_pos is None:
            first_white_pos = m.start()
        if not has_direct_pkg:
            continue
        attrs = m.group(1)
        nm = name_re.search(attrs)
        if not nm:
            continue
        pkg_val = nm.group(1) if nm.group(1) is not None else nm.group(2)
        if pkg_val != package:
            continue
        cm = cat_re.search(attrs)
        if cm:
            cat_val = cm.group(1) if cm.group(1) is not None else cm.group(2)
            if cat_val == "100":
                continue
            new_attrs = cat_re.sub('category="100"', attrs, count=1)
        else:
            new_attrs = attrs.rstrip() + ' category="100"'
        new_tag = f"<whitePkg{new_attrs}{m.group(2)}>"
        candidate = xml_text[:m.start()] + new_tag + xml_text[m.end():]
        if _verify_candidate(candidate):
            return candidate, "updated"

    # Never append a duplicate <whitePkg> if ET.fromstring() already found a direct child for package.
    if has_direct_pkg:
        return None, "unmatched_existing"

    def _insert_before(anchor_pos, default_indent):
        line_start = xml_text.rfind("\n", root_open_end, anchor_pos)
        if line_start >= root_open_end and xml_text[line_start + 1 : anchor_pos].strip() == "":
            indent = xml_text[line_start + 1 : anchor_pos] or default_indent
            insert_at = line_start + 1
            nl = "\r\n" if "\r\n" in xml_text else "\n"
            entry = f'{indent}<whitePkg name="{package}" category="100"/>{nl}'
        else:
            insert_at = anchor_pos
            entry = f'<whitePkg name="{package}" category="100"/>'
        return xml_text[:insert_at] + entry + xml_text[insert_at:]

    if first_white_pos is not None:
        candidate = _insert_before(first_white_pos, "    ")
        if _verify_candidate(candidate):
            return candidate, "added"
    candidate = _insert_before(root_close_start, "    ")
    if _verify_candidate(candidate):
        return candidate, "added"
    return None, "invalid_xml"


def _build_oplus_hans_write_cmd(
    target_path, dev_tmp, dev_bak, dev_lock, expected_bytes, orig_sha256, expected_sha256
):
    """Build POSIX shell script for flock-serialized, SHA-256 verified, backup-and-rollback
    in-place XML update. Never truncates target on rollback unless `dev_bak` is verified intact,
    and only deletes `dev_bak` after verifying target SHA-256 matches `expected_sha256` or `orig_sha256`."""
    qtgt = shlex.quote(target_path)
    qtmp = shlex.quote(dev_tmp)
    qbak = shlex.quote(dev_bak)
    qlck = shlex.quote(dev_lock)
    return (
        "( "
        "if ! flock -x -n 9; then exit 22; fi; "
        'h() { set -- $(sha256sum "$1" 2>/dev/null); printf "%s" "$1"; }; '
        f"if [ ! -f {qtgt} ] || [ -L {qtgt} ]; then rm -f {qtmp} {qlck}; exit 11; fi; "
        f'sz=$(wc -c < {qtmp} 2>/dev/null | tr -d "[:space:]"); '
        f'if [ "$sz" != "{int(expected_bytes)}" ] || [ "$(h {qtmp})" != "{expected_sha256}" ]; then rm -f {qtmp} {qlck}; exit 12; fi; '
        f'if [ "$(h {qtgt})" != "{orig_sha256}" ]; then rm -f {qtmp} {qlck}; exit 15; fi; '
        f'if ! cp {qtgt} {qbak} || [ "$(h {qbak})" != "{orig_sha256}" ]; then rm -f {qtmp} {qbak} {qlck}; exit 13; fi; '
        f'if cat {qtmp} > {qtgt} && [ "$(h {qtgt})" = "{expected_sha256}" ]; then rm -f {qtmp} {qbak} {qlck}; exit 0; fi; '
        f'if [ -f {qbak} ] && [ "$(h {qbak})" = "{orig_sha256}" ] && cat {qbak} > {qtgt} 2>/dev/null && [ "$(h {qtgt})" = "{orig_sha256}" ]; then rm -f {qtmp} {qbak} {qlck}; exit 14; fi; '
        f"rm -f {qtmp} {qlck}; "
        f"exit 16 "
        f") 9>>{qlck}"
    )


def _build_oplus_hans_cleanup_cmd(target_path, dev_tmp, dev_bak, dev_lock, orig_sha256, expected_sha256):
    """Build POSIX shell script to acquire exclusive flock before inspecting/recovering target.
    Exits 22 without touching target or backup if the writer process is still active.
    Only deletes `dev_bak` once `target_path` is SHA-256 verified intact."""
    qtgt = shlex.quote(target_path)
    qtmp = shlex.quote(dev_tmp)
    qbak = shlex.quote(dev_bak)
    qlck = shlex.quote(dev_lock)
    return (
        "( "
        "if ! flock -x -n 9; then exit 22; fi; "
        'h() { set -- $(sha256sum "$1" 2>/dev/null); printf "%s" "$1"; }; '
        f"rm -f {qtmp}; "
        f"if [ ! -e {qbak} ]; then rm -f {qlck}; exit 0; fi; "
        f"th=$(h {qtgt}); "
        f'if [ "$th" = "{expected_sha256}" ] || [ "$th" = "{orig_sha256}" ]; then rm -f {qbak} {qlck}; exit 0; fi; '
        f'if [ -f {qbak} ] && [ "$(h {qbak})" = "{orig_sha256}" ]; then '
        f'if cat {qbak} > {qtgt} 2>/dev/null && [ "$(h {qtgt})" = "{orig_sha256}" ]; then rm -f {qbak} {qlck}; exit 0; fi; '
        f"rm -f {qlck}; exit 20; fi; "
        f"rm -f {qlck}; exit 21 "
        f") 9>>{qlck}"
    )


def _ensure_oplus_hans_whitelist(
    adb_bin,
    serial,
    *,
    devlock_bin,
    owner,
    runner,
    package=CLIENT_PACKAGE,
    target_path=OPLUS_ELSA_CONFIG_PATH,
):
    """On ColorOS / Oplus devices with Hans freezer enabled (`sys.hans.enable == true`),
    ensure `package` has a `category="100"` (forcewhite) entry in `sys_elsa_config_list.xml`
    via a flock-serialized, SHA-256 verified backup-and-rollback in-place write (`cat tmp > target`)
    so inode/SELinux context are preserved and `OplusHansManager`'s FileObserver hot-reloads and
    removes the UID from its freezer state machine. Gracefully no-ops on non-Oplus, non-root, or I/O error."""
    if not isinstance(package, str) or not PACKAGE_RE.fullmatch(package):
        return {"applicable": False, "exempt": False, "updated": False}
    result = {"applicable": True, "exempt": False, "updated": False}
    local_tmp = None
    remote_staged = False
    write_attempted = False
    write_succeeded = False
    orig_sha256 = ""
    expected_sha256 = ""
    token = f"{os.getpid()}-{secrets.token_hex(6)}"
    dev_tmp = f"/data/local/tmp/pf-elsa-{token}.xml"
    dev_bak = f"/data/local/tmp/pf-elsa-{token}.bak"
    dev_lock = f"/data/local/tmp/pf-elsa-{token}.lck"
    try:
        rc_prop, out_prop, _ = runner(
            _with_devlock([adb_bin, "-s", serial, "shell", "getprop", "sys.hans.enable"], devlock_bin, owner, serial),
            timeout=PROBE_TIMEOUT_S,
        )
        if rc_prop != 0 or (out_prop or "").strip().lower() not in ("true", "1"):
            return {"applicable": False, "exempt": False, "updated": False}
        rc_rd, out_rd, _ = runner(
            _with_devlock(
                [adb_bin, "-s", serial, "shell", f"su -c {shlex.quote(f'cat {shlex.quote(target_path)}')}"],
                devlock_bin, owner, serial,
            ),
            timeout=ACTION_TIMEOUT_S,
        )
        if rc_rd != 0 or not (out_rd or "").strip():
            return result
        new_xml, status = _upsert_oplus_hans_whitelist_xml(out_rd, package=package)
        if status == "already_exempt":
            result["exempt"] = True
            return result
        if new_xml is None:
            print(f"[warn] skipping Hans whitelist update: unexpected {target_path} format ({status})", flush=True)
            return result

        orig_sha256 = hashlib.sha256(out_rd.encode("utf-8")).hexdigest()
        new_bytes = new_xml.encode("utf-8")
        expected_sha256 = hashlib.sha256(new_bytes).hexdigest()
        fd, local_tmp = tempfile.mkstemp(prefix="pf-elsa-", suffix=".xml")
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(new_bytes)

        remote_staged = True
        rc_push, out_push, err_push = runner(
            _with_devlock([adb_bin, "-s", serial, "push", local_tmp, dev_tmp], devlock_bin, owner, serial),
            timeout=ACTION_TIMEOUT_S,
        )
        if rc_push != 0:
            msg = (err_push or out_push or f"exit {rc_push}").strip()
            print(f"[warn] push Hans whitelist staging file failed (exit {rc_push}): {msg}", flush=True)
        else:
            write_attempted = True
            write_cmd = _build_oplus_hans_write_cmd(
                target_path, dev_tmp, dev_bak, dev_lock, len(new_bytes), orig_sha256, expected_sha256
            )
            rc_wr, out_wr, err_wr = runner(
                _with_devlock(
                    [adb_bin, "-s", serial, "shell", f"su -c {shlex.quote(write_cmd)}"],
                    devlock_bin, owner, serial,
                ),
                timeout=ACTION_TIMEOUT_S,
            )
            if rc_wr != 0:
                msg = (err_wr or out_wr or f"exit {rc_wr}").strip()
                print(f"[warn] update {target_path} failed (exit {rc_wr}): {msg}", flush=True)
            else:
                write_succeeded = True
                result["exempt"] = True
                result["updated"] = True
                print(f"[info] updated {target_path} ({status} {package} category=100)", flush=True)
    except (OSError, UnicodeError) as exc:
        print(f"[warn] Hans whitelist update skipped due to I/O or decode error: {exc}", flush=True)
    finally:
        if local_tmp:
            try:
                os.unlink(local_tmp)
            except OSError:
                pass
        if remote_staged and not write_succeeded:
            if not write_attempted:
                # Write never started -> dev_bak was never created; only remove disposable dev_tmp.
                try:
                    runner(
                        _with_devlock([adb_bin, "-s", serial, "shell", "rm", "-f", dev_tmp], devlock_bin, owner, serial),
                        timeout=PROBE_TIMEOUT_S,
                    )
                except (OSError, UnicodeError):
                    pass
            else:
                cleanup_cmd = _build_oplus_hans_cleanup_cmd(
                    target_path, dev_tmp, dev_bak, dev_lock, orig_sha256, expected_sha256
                )
                try:
                    rc_rm, _, _ = runner(
                        _with_devlock(
                            [adb_bin, "-s", serial, "shell", f"su -c {shlex.quote(cleanup_cmd)}"],
                            devlock_bin, owner, serial,
                        ),
                        timeout=ACTION_TIMEOUT_S,
                    )
                    if rc_rm == 20:
                        result["backup_status"] = "preserved"
                        result["backup_preserved"] = dev_bak
                        print(
                            f"[warn] Hans whitelist rollback incomplete; verified backup_preserved={dev_bak}",
                            flush=True,
                        )
                    elif rc_rm == 22:
                        result["backup_status"] = "unknown"
                        result["backup_candidate"] = dev_bak
                        print(
                            f"[warn] Hans whitelist writer still active after timeout; state unknown, backup_candidate={dev_bak}",
                            flush=True,
                        )
                    elif rc_rm != 0:
                        result["backup_status"] = "unknown"
                        result["backup_candidate"] = dev_bak
                        print(
                            f"[warn] Hans whitelist cleanup/verification failed (rc={rc_rm}); state unknown, backup_candidate={dev_bak}",
                            flush=True,
                        )
                except (OSError, UnicodeError):
                    result["backup_status"] = "unknown"
                    result["backup_candidate"] = dev_bak
                    print(
                        f"[warn] Hans whitelist cleanup errored; state unknown, backup_candidate={dev_bak}",
                        flush=True,
                    )
    return result


def validate_tethering_argv(argv):
    """Strict validation of user/spec-supplied argv for `bin=phone_tethering` jobs.

    Host paths (`--data-root`, `--adb`, `--gnirehtet-bin`, `--service`, `--port`)
    are injected only by the node in `Jobs._prepare`, never accepted from argv.
    """
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ValueError("phone_tethering argv must be a list of strings")
    allowed_flags = {"--action", "--serial", "--report", "--actor"}
    seen = {}
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag not in allowed_flags or i + 1 >= len(argv):
            raise ValueError(f"unsupported phone_tethering argument: {flag!r}")
        if flag in seen:
            raise ValueError(f"duplicate phone_tethering argument: {flag}")
        seen[flag] = argv[i + 1]
        i += 2
    action = seen.get("--action")
    if action not in VALID_ACTIONS:
        raise ValueError("phone_tethering --action must be enable or disable")
    serial = seen.get("--serial") or ""
    if not SERIAL_RE.fullmatch(serial):
        raise ValueError(f"invalid phone_tethering --serial: {serial!r}")
    report = seen.get("--report")
    if report is not None and (not report.startswith("@out/") or ".." in report or "\x00" in report):
        raise ValueError("phone_tethering --report must be under @out/")
    actor = seen.get("--actor")
    if actor is not None and (not actor or len(actor) > 80 or "\x00" in actor):
        raise ValueError("invalid phone_tethering --actor")
    return seen


def _init_audit_db(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tethering_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at REAL NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                serial TEXT,
                ok INTEGER NOT NULL,
                detail TEXT
            )
            """
        )
    finally:
        conn.close()


def record_audit(db_path, actor, action, serial, ok, detail=""):
    _init_audit_db(db_path)
    conn = sqlite3.connect(db_path, timeout=15, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute(
            """
            INSERT INTO tethering_audit (at, actor, action, serial, ok, detail)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (time.time(), actor or "admin", action, serial, 1 if ok else 0, (detail or "")[:400]),
        )
    finally:
        conn.close()


def _systemctl_state(service_name, runner=_run_cmd):
    rc, out, err = runner(
        ["systemctl", "--user", "is-active", service_name],
        timeout=PROBE_TIMEOUT_S,
    )
    state = (out or "").strip().splitlines()
    if state:
        word = state[0].strip()
        if word in ("active", "activating", "reloading", "inactive", "deactivating", "failed"):
            return word
    low = (err or out or "").lower()
    if "could not be found" in low or "not-found" in low or rc == 4:
        return "not_found"
    return "unavailable"


def _probe_relay(service_name, port, explicit_bin=None, *, runner=_run_cmd, port_probe=_port_listening):
    bin_path = _default_gnirehtet_bin(explicit_bin)
    apk_path = _default_gnirehtet_apk(bin_path)
    service_state = _systemctl_state(service_name, runner=runner)
    listening = bool(port_probe(port))
    running = bool(service_state == "active" or listening)
    return {
        "service": service_name,
        "service_state": service_state,
        "port": int(port),
        "port_listening": listening,
        "running": running,
        "bin_available": bool(bin_path),
        "apk_available": bool(apk_path),
        "can_start": bool(service_state not in ("unavailable", "not_found")),
    }


def _probe_phone(adb_bin, serial, port, relay_running, *, runner=_run_cmd):
    rc_rev, out_rev, _ = runner([adb_bin, "-s", serial, "reverse", "--list"], timeout=PROBE_TIMEOUT_S)
    reverse_ok = parse_reverse_list(out_rev, port) if rc_rev == 0 else False

    rc_tun, out_tun, _ = runner(
        [adb_bin, "-s", serial, "shell", "ip", "-o", "addr", "show", "dev", "tun0"],
        timeout=PROBE_TIMEOUT_S,
    )
    tun0_ok, tun0_ip = parse_tun0_output(rc_tun, out_tun)

    rc_pkg, out_pkg, _ = runner(
        [adb_bin, "-s", serial, "shell", "pm", "path", CLIENT_PACKAGE],
        timeout=PROBE_TIMEOUT_S,
    )
    apk_installed = rc_pkg == 0 and any(line.startswith("package:") for line in (out_pkg or "").splitlines())

    if apk_installed:
        rc_wl, out_wl, _ = runner(
            [adb_bin, "-s", serial, "shell", "dumpsys", "deviceidle", "whitelist"],
            timeout=PROBE_TIMEOUT_S,
        )
        deviceidle_whitelisted = rc_wl == 0 and parse_deviceidle_whitelist(out_wl, CLIENT_PACKAGE)

        rc_ra, out_ra, _ = runner(
            [adb_bin, "-s", serial, "shell", "cmd", "appops", "get", CLIENT_PACKAGE, "RUN_ANY_IN_BACKGROUND"],
            timeout=PROBE_TIMEOUT_S,
        )
        run_any_bg = rc_ra == 0 and parse_appops_allow(out_ra, "RUN_ANY_IN_BACKGROUND")

        rc_rb, out_rb, _ = runner(
            [adb_bin, "-s", serial, "shell", "cmd", "appops", "get", CLIENT_PACKAGE, "RUN_IN_BACKGROUND"],
            timeout=PROBE_TIMEOUT_S,
        )
        run_bg = rc_rb == 0 and parse_appops_allow(out_rb, "RUN_IN_BACKGROUND")

        rc_sb, out_sb, _ = runner(
            [adb_bin, "-s", serial, "shell", "am", "get-standby-bucket", CLIENT_PACKAGE],
            timeout=PROBE_TIMEOUT_S,
        )
        standby_active, standby_bucket = parse_standby_bucket(rc_sb, out_sb)
    else:
        deviceidle_whitelisted = False
        run_any_bg = False
        run_bg = False
        standby_active = False
        standby_bucket = None

    background_exempt = bool(deviceidle_whitelisted and run_any_bg and run_bg and standby_active)

    active = bool(relay_running and reverse_ok and tun0_ok)
    if active:
        state = "active"
    elif reverse_ok or tun0_ok:
        state = "partial"
    else:
        state = "off"
    return {
        "adb_connected": True,
        "reverse": reverse_ok,
        "tun0": tun0_ok,
        "tun0_ip": tun0_ip,
        "apk_installed": apk_installed,
        "background_exempt": background_exempt,
        "background_exemption": {
            "exempt": background_exempt,
            "deviceidle_whitelist": deviceidle_whitelisted,
            "run_any_in_background": run_any_bg,
            "run_in_background": run_bg,
            "standby_active": standby_active,
            "standby_bucket": standby_bucket,
        },
        "active": active,
        "state": state,
    }


def _start_relay_impl(service_name, port, db_path, *, actor="admin", explicit_bin=None,
                      runner=_run_cmd, port_probe=_port_listening):
    before = _probe_relay(service_name, port, explicit_bin, runner=runner, port_probe=port_probe)
    if before["running"]:
        return {"ok": True, "already_running": True, "relay": before}
    if not before["can_start"]:
        record_audit(db_path, actor, "relay_start", None, False, f"service_state={before['service_state']}")
        raise TetheringError(503, "relay_unavailable", f"systemd 用户服务 {service_name} 不可用（{before['service_state']}）")
    rc, out, err = runner(["systemctl", "--user", "start", service_name], timeout=ACTION_TIMEOUT_S)
    if rc != 0:
        msg = (err or out or f"exit {rc}").strip()
        record_audit(db_path, actor, "relay_start", None, False, msg)
        raise TetheringError(503, "relay_start_failed", f"启动 {service_name} 失败：{msg}")
    deadline = time.monotonic() + 2.5
    relay = _probe_relay(service_name, port, explicit_bin, runner=runner, port_probe=port_probe)
    while not relay["running"] and time.monotonic() < deadline:
        time.sleep(0.2)
        relay = _probe_relay(service_name, port, explicit_bin, runner=runner, port_probe=port_probe)
    record_audit(db_path, actor, "relay_start", None, relay["running"],
                 f"state={relay['service_state']} port={relay['port_listening']}")
    if not relay["running"]:
        raise TetheringError(503, "relay_not_listening", f"{service_name} 启动后仍未就绪")
    return {"ok": True, "already_running": False, "relay": relay}


def _aapt2_bin():
    explicit = os.environ.get("AAPT2_BIN")
    if explicit:
        return explicit if (os.path.isabs(explicit) and os.path.isfile(explicit) and os.access(explicit, os.X_OK)) else None
    found = shutil.which("aapt2")
    return os.path.abspath(found) if found else None


def _inspect_apk_badging(apk_path, runner=_run_cmd):
    aapt2 = _aapt2_bin()
    if not aapt2:
        raise TetheringError(503, "aapt2_unavailable", "安装 APK 需要 aapt2（与 phonefarm game-deploy 共用，请配置 AAPT2_BIN 或 PATH）")
    rc, out, err = runner([aapt2, "dump", "badging", apk_path], timeout=15.0)
    if rc != 0:
        msg = (err or out or f"exit {rc}").strip()
        raise TetheringError(500, "apk_metadata_failed", f"解析 gnirehtet.apk 失败：{msg}")
    pkg_line = next((line for line in (out or "").splitlines() if line.startswith("package:")), "")
    m_name = re.search(r"name='([^']+)'", pkg_line)
    m_code = re.search(r"versionCode='(\d+)'", pkg_line)
    if not m_name or not m_code:
        raise TetheringError(500, "apk_metadata_failed", "无法从 gnirehtet.apk 读取包名和 versionCode")
    pkg, vcode = m_name.group(1), int(m_code.group(1))
    if pkg != CLIENT_PACKAGE or vcode <= 0:
        raise TetheringError(500, "apk_metadata_mismatch", f"gnirehtet.apk 包名或版本不符：{pkg} ({vcode})")
    return pkg, vcode


def _file_sha256_and_size(path):
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _install_client_apk(
    serial,
    apk_path,
    *,
    phonefarm_bin,
    phonefarm_cwd,
    node_id,
    out_dir,
    db_path,
    actor,
    runner=_run_cmd,
):
    """Install gnirehtet.apk via phonefarm's existing `game-deploy` (`game-install-request@1`)
    flow so root su / Magisk fallback, ColorOS & HONOR confirmation waits (120s), and clean
    session abandonment are reused rather than running bare `adb install`."""
    if not phonefarm_bin or not os.path.isfile(phonefarm_bin):
        record_audit(db_path, actor, "enable", serial, False, "phonefarm binary unavailable for apk install")
        raise TetheringError(503, "phonefarm_unavailable", "节点未配置 phonefarm 可执行文件，无法复用平台安装流程装 APK")
    if not apk_path or not os.path.isfile(apk_path):
        record_audit(db_path, actor, "enable", serial, False, "client apk missing")
        raise TetheringError(503, "apk_unavailable", f"手机未安装 {CLIENT_PACKAGE} 且节点未找到 gnirehtet.apk")

    real_apk = os.path.realpath(apk_path)
    stage_dir = os.path.abspath(out_dir or tempfile.mkdtemp(prefix="pf-tether-apk-"))
    os.makedirs(stage_dir, exist_ok=True)
    # phonefarm source_file requires O_NOFOLLOW + regular file + nlink == 1
    st = os.stat(real_apk)
    if st.st_nlink != 1:
        staged_apk = os.path.join(stage_dir, "gnirehtet.apk")
        shutil.copyfile(real_apk, staged_apk)
    else:
        staged_apk = real_apk

    pkg, version_code = _inspect_apk_badging(staged_apk, runner=runner)
    apk_sha256, apk_size = _file_sha256_and_size(staged_apk)

    req_path = os.path.join(stage_dir, "apk-install-request.json")
    install_out = os.path.join(stage_dir, "apk-install")
    request_doc = {
        "schema": "phonefarm/game-install-request@1",
        "node_id": node_id or "local",
        "game_id": "gnirehtet",
        "version": f"v{version_code}",
        "serial": serial,
        "mode": "apply",
        "recipe": {
            "schema": "phonefarm/game-install-recipe@1",
            "package": pkg,
            "version_code": version_code,
            "apk_sha256": apk_sha256,
            "apk_asset_name": "gnirehtet.apk",
        },
        "assets": [
            {
                "name": "gnirehtet.apk",
                "path": staged_apk,
                "sha256": apk_sha256,
                "size": apk_size,
            }
        ],
    }
    with open(req_path, "w", encoding="utf-8") as fh:
        json.dump(request_doc, fh, ensure_ascii=False, indent=2)

    pf_env = {k: v for k, v in os.environ.items() if not k.startswith("PF_JOB_") and k != "DEVLOCK_LABEL"}
    cmd = [
        phonefarm_bin,
        "game-deploy",
        "--request", req_path,
        "--serial", serial,
        "--out", install_out,
        "--json",
    ]
    rc, out, err = runner(
        cmd,
        cwd=phonefarm_cwd or os.path.dirname(phonefarm_bin),
        env=pf_env,
        timeout=PHONEFARM_INSTALL_TIMEOUT_S,
    )
    if rc != 0:
        detail = ""
        report_file = os.path.join(install_out, "report.json")
        try:
            with open(report_file, encoding="utf-8") as fh:
                rep = json.load(fh)
            detail = rep.get("error") or ""
        except (OSError, ValueError):
            pass
        if not detail:
            try:
                parsed = json.loads(out or "{}")
                detail = parsed.get("error") or ""
            except ValueError:
                pass
        if not detail:
            detail = (err or out or f"exit {rc}").strip()
        record_audit(db_path, actor, "enable", serial, False, f"phonefarm install failed (rc={rc}): {detail}")
        raise TetheringError(500, "apk_install_failed", f"通过 phonefarm 安装 gnirehtet APK 失败（退出码 {rc}）：{detail}")


def _with_devlock(argv, devlock_bin, owner, serial):
    if devlock_bin and os.path.isfile(devlock_bin) and owner:
        return [devlock_bin, "run", owner, "--serial", serial, "--", *argv]
    return argv


def _execute_phone_action(action, serial, *, adb_bin, gnirehtet_bin, service_name, port, db_path,
                          actor="admin", phonefarm_bin=None, phonefarm_cwd=None, node_id=None,
                          out_dir=None, devlock_bin=None, owner=None,
                          runner=_run_cmd, port_probe=_port_listening):
    if not adb_bin:
        record_audit(db_path, actor, action, serial, False, "adb unavailable")
        raise TetheringError(503, "adb_unavailable", "adb is not configured on this node")
    rc, out, err = runner([adb_bin, "devices"], timeout=PROBE_TIMEOUT_S)
    if rc != 0:
        msg = (err or out or f"exit {rc}").strip()
        record_audit(db_path, actor, action, serial, False, f"adb devices failed: {msg}")
        raise TetheringError(503, "adb_failed", f"adb devices failed: {msg}")
    if serial not in parse_adb_devices(out):
        record_audit(db_path, actor, action, serial, False, "phone offline")
        raise TetheringError(404, "phone_offline", f"手机 {serial} 当前不在线")

    bin_path = _default_gnirehtet_bin(gnirehtet_bin)
    apk_path = _default_gnirehtet_apk(bin_path)
    env = os.environ.copy()
    env["ADB"] = adb_bin
    if apk_path:
        env["GNIREHTET_APK"] = apk_path

    if action == "enable":
        if not bin_path:
            record_audit(db_path, actor, "enable", serial, False, "gnirehtet binary not found")
            raise TetheringError(503, "gnirehtet_unavailable", "节点上未找到 gnirehtet 可执行文件")
        relay = _probe_relay(service_name, port, bin_path, runner=runner, port_probe=port_probe)
        if not relay["running"]:
            relay = _start_relay_impl(
                service_name, port, db_path, actor=actor, explicit_bin=bin_path,
                runner=runner, port_probe=port_probe,
            )["relay"]

        rc_pkg, out_pkg, _ = runner([adb_bin, "-s", serial, "shell", "pm", "path", CLIENT_PACKAGE], timeout=PROBE_TIMEOUT_S)
        if rc_pkg != 0 or not any(line.startswith("package:") for line in (out_pkg or "").splitlines()):
            _install_client_apk(
                serial,
                apk_path,
                phonefarm_bin=phonefarm_bin,
                phonefarm_cwd=phonefarm_cwd,
                node_id=node_id,
                out_dir=out_dir,
                db_path=db_path,
                actor=actor,
                runner=runner,
            )

        # Pre-grant ACTIVATE_VPN and exempt gnirehtet from Doze / background restrictions /
        # App Standby so first-time enable does not stall on VPN consent and Android/ColorOS
        # does not kill or freeze gnirehtet between runs. Fall back to `su -c` when uid 2000
        # lacks MANAGE_APP_OPS_MODES (e.g. ColorOS 15).
        prep_cmds = [
            ("appops ACTIVATE_VPN", ["appops", "set", CLIENT_PACKAGE, "ACTIVATE_VPN", "allow"]),
            ("deviceidle whitelist", ["dumpsys", "deviceidle", "whitelist", f"+{CLIENT_PACKAGE}"]),
            ("appops RUN_ANY_IN_BACKGROUND", ["cmd", "appops", "set", CLIENT_PACKAGE, "RUN_ANY_IN_BACKGROUND", "allow"]),
            ("appops RUN_IN_BACKGROUND", ["cmd", "appops", "set", CLIENT_PACKAGE, "RUN_IN_BACKGROUND", "allow"]),
            ("standby bucket active", ["am", "set-standby-bucket", CLIENT_PACKAGE, "active"]),
        ]
        for desc, shell_tokens in prep_cmds:
            rc_prep, out_prep, err_prep, used_su = _run_shell_with_su_fallback(
                adb_bin, serial, shell_tokens, devlock_bin=devlock_bin, owner=owner, runner=runner
            )
            if rc_prep != 0:
                msg = (err_prep or out_prep or f"exit {rc_prep}").strip()
                suffix = " (after su fallback)" if used_su else ""
                print(f"[warn] {desc} failed{suffix} (exit {rc_prep}): {msg}", flush=True)

        hans_res = _ensure_oplus_hans_whitelist(
            adb_bin, serial, devlock_bin=devlock_bin, owner=owner, runner=runner
        )

        cmd = [bin_path, "start"]
        if int(port) != DEFAULT_PORT:
            cmd += ["-p", str(int(port))]
        cmd.append(serial)
        rc, out, err = runner(
            _with_devlock(cmd, devlock_bin, owner, serial),
            cwd=os.path.dirname(bin_path),
            env=env,
            timeout=ACTION_TIMEOUT_S,
        )
        if rc != 0:
            msg = (err or out or f"exit {rc}").strip()
            record_audit(db_path, actor, "enable", serial, False, msg)
            raise TetheringError(500, "tethering_enable_failed", f"开启反向网络共享失败：{msg}")

        cgroup_res = _unfreeze_client_cgroup(
            adb_bin, serial, devlock_bin=devlock_bin, owner=owner, runner=runner
        )

        deadline = time.monotonic() + 3.0
        probed = _probe_phone(adb_bin, serial, port, relay["running"], runner=runner)
        while not probed["active"] and time.monotonic() < deadline:
            time.sleep(0.3)
            probed = _probe_phone(adb_bin, serial, port, relay["running"], runner=runner)

        note = "" if probed["active"] else "已发起启动，如首次开启请在手机屏幕确认 VPN 授权"
        audit_detail = f"state={probed['state']} tun0={probed['tun0_ip']} bg_exempt={probed['background_exempt']}"
        if hans_res.get("updated"):
            audit_detail += " hans_whitelist=updated"
        if cgroup_res.get("unfrozen"):
            audit_detail += f" unfrozen_uid={cgroup_res['uid']}"
        record_audit(db_path, actor, "enable", serial, True, audit_detail)
        return {
            "ok": True,
            "action": "enable",
            "serial": serial,
            "relay": relay,
            "phone": {"serial": serial, "online": True, **probed},
            "note": note,
        }

    # action == "disable"
    warnings = []
    if bin_path:
        rc, out, err = runner(
            _with_devlock([bin_path, "stop", serial], devlock_bin, owner, serial),
            cwd=os.path.dirname(bin_path),
            env=env,
            timeout=ACTION_TIMEOUT_S,
        )
        if rc != 0:
            warnings.append((err or out or f"stop exit {rc}").strip())
    runner(
        _with_devlock([adb_bin, "-s", serial, "reverse", "--remove", "localabstract:gnirehtet"], devlock_bin, owner, serial),
        timeout=PROBE_TIMEOUT_S,
    )
    relay = _probe_relay(service_name, port, bin_path, runner=runner, port_probe=port_probe)
    probed = _probe_phone(adb_bin, serial, port, relay["running"], runner=runner)
    record_audit(db_path, actor, "disable", serial, not probed["active"], "; ".join(warnings))
    return {
        "ok": True,
        "action": "disable",
        "serial": serial,
        "relay": relay,
        "phone": {"serial": serial, "online": True, **probed},
        "warnings": warnings,
    }


class PhoneTethering:
    """Observes reverse tethering directly and submits leased platform jobs for per-phone changes."""

    def __init__(
        self,
        jobs,
        fleet=None,
        *,
        gnirehtet_bin=None,
        service_name=DEFAULT_SERVICE,
        port=DEFAULT_PORT,
        runner=None,
        port_probe=None,
    ):
        self.jobs = jobs
        self.fleet = fleet
        self._explicit_bin = gnirehtet_bin
        self.service_name = service_name or DEFAULT_SERVICE
        self.port = int(port or DEFAULT_PORT)
        self._run = runner or _run_cmd
        self._port_probe = port_probe or _port_listening
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        self._lock = threading.RLock()
        self._cache = None
        self._cache_at = 0.0

    def adb_bin(self):
        entry = self.jobs.bins.get("adb")
        if not entry:
            return None
        exe = entry[0] if isinstance(entry, (tuple, list)) else entry
        if not exe:
            return None
        if os.path.isabs(exe):
            return exe if os.path.isfile(exe) else None
        return shutil.which(exe)

    def gnirehtet_bin(self):
        return _default_gnirehtet_bin(self._explicit_bin)

    def relay_status(self):
        return _probe_relay(
            self.service_name,
            self.port,
            self._explicit_bin,
            runner=self._run,
            port_probe=self._port_probe,
        )

    def _known_local_phones(self):
        snapshot = {}
        if self.fleet is not None:
            try:
                snapshot = self.fleet.snapshot() or {}
            except Exception:
                snapshot = {}
        devices = snapshot.get("devices") or []
        reg_by_alias = {}
        if self.jobs.bins.get("phonefarm"):
            try:
                reg = DeviceRegistry(self.jobs, self.jobs.node_id).read()
                for d in reg.get("devices") or []:
                    if not d.get("enabled", True):
                        continue
                    for alias in d.get("aliases") or []:
                        reg_by_alias[alias] = d
            except RegistryError:
                pass
        by_serial = {}
        for d in devices:
            serial = d.get("serial")
            if not serial:
                continue
            if d.get("transport") and d.get("transport") != "adb":
                continue
            reg = reg_by_alias.get(serial)
            model = " ".join(x for x in (d.get("brand"), d.get("model")) if x) or None
            by_serial[serial] = {
                "serial": serial,
                "device_id": reg.get("device_id") if reg else None,
                "label": (reg.get("label") if reg else None) or model or serial,
                "model": model,
                "online": bool(d.get("online")),
            }
        return by_serial

    def _active_jobs_by_serial(self):
        queue = getattr(getattr(self.jobs, "dispatch", None), "queue", None)
        if queue is None:
            return {}
        active = {}
        try:
            rows = queue.rows(ACTIVE_JOB_STATES)
        except (OSError, ValueError, sqlite3.Error):
            return {}
        for row in rows:
            spec = row.get("spec") or {}
            if spec.get("bin") != "phone_tethering":
                continue
            argv = spec.get("argv") or []
            try:
                parsed = validate_tethering_argv(argv)
            except ValueError:
                continue
            serial = parsed["--serial"]
            active[serial] = {
                "job_id": row["job_id"],
                "job_url": "/dash/jobs#job=" + quote(row["job_id"], safe=""),
                "action": parsed["--action"],
                "state": row["state"],
            }
        return active

    def status(self, *, refresh=False):
        adb_bin = self.adb_bin()
        if not adb_bin and not self._explicit_bin:
            return {
                "schema_version": 1,
                "node_id": self.jobs.node_id,
                "available": False,
                "relay": None,
                "phones": [],
                "checked_at": time.time(),
            }
        with self._lock:
            now = time.time()
            if not refresh and self._cache is not None and (now - self._cache_at) < CACHE_TTL_S:
                return self._cache

        relay = self.relay_status()
        local_map = self._known_local_phones()
        active_jobs = self._active_jobs_by_serial()
        adb_online = set()
        if adb_bin:
            rc, out, _ = self._run([adb_bin, "devices"], timeout=PROBE_TIMEOUT_S)
            if rc == 0:
                adb_online = parse_adb_devices(out)

        for serial in sorted(adb_online):
            if serial not in local_map:
                local_map[serial] = {
                    "serial": serial,
                    "device_id": None,
                    "label": serial,
                    "model": None,
                    "online": True,
                }

        phones = []
        for serial in sorted(local_map):
            info = local_map[serial]
            aj = active_jobs.get(serial)
            if adb_bin and serial in adb_online:
                probed = _probe_phone(adb_bin, serial, self.port, relay["running"], runner=self._run)
                phones.append({**info, "online": True, **probed, "active_job": aj})
            else:
                phones.append({
                    **info,
                    "adb_connected": False,
                    "reverse": None,
                    "tun0": None,
                    "tun0_ip": None,
                    "apk_installed": None,
                    "background_exempt": None,
                    "background_exemption": None,
                    "active": False,
                    "state": "offline",
                    "active_job": aj,
                })

        result = {
            "schema_version": 1,
            "node_id": self.jobs.node_id,
            "available": True,
            "relay": relay,
            "phones": phones,
            "checked_at": time.time(),
        }
        with self._lock:
            self._cache = result
            self._cache_at = result["checked_at"]
        return result

    def _invalidate_cache(self):
        with self._lock:
            self._cache = None
            self._cache_at = 0.0

    def start_relay(self, *, actor="admin"):
        res = _start_relay_impl(
            self.service_name,
            self.port,
            self.db_path,
            actor=actor,
            explicit_bin=self._explicit_bin,
            runner=self._run,
            port_probe=self._port_probe,
        )
        self._invalidate_cache()
        return res

    def _validate_target_phone(self, serial):
        if not isinstance(serial, str) or not SERIAL_RE.fullmatch(serial):
            raise TetheringError(400, "invalid_serial", f"invalid phone serial: {serial!r}")
        adb_bin = self.adb_bin()
        if not adb_bin:
            raise TetheringError(503, "adb_unavailable", "adb is not configured on this node")
        rc, out, err = self._run([adb_bin, "devices"], timeout=PROBE_TIMEOUT_S)
        if rc != 0:
            raise TetheringError(503, "adb_failed", f"adb devices failed: {(err or out).strip()}")
        if serial not in parse_adb_devices(out):
            raise TetheringError(404, "phone_offline", f"手机 {serial} 当前不在线")
        local_map = self._known_local_phones()
        label = (local_map.get(serial) or {}).get("label") or serial
        return label

    def start_action(self, serial, action, *, actor="admin", request_id=None):
        """Enqueue a `device_access=write` platform job for enabling or disabling reverse tethering."""
        if action not in VALID_ACTIONS:
            raise TetheringError(400, "invalid_action", f"unsupported tethering action: {action!r}")
        label_name = self._validate_target_phone(serial)
        if action == "enable" and not self.gnirehtet_bin():
            raise TetheringError(503, "gnirehtet_unavailable", "节点上未找到 gnirehtet 可执行文件")

        verb = "开启" if action == "enable" else "关闭"
        spec = {
            "bin": "phone_tethering",
            "argv": [
                "--action", action,
                "--serial", serial,
                "--report", "@out/tethering-report.json",
                "--actor", actor or "admin",
            ],
            "device_access": "write",
            "resources": [f"device:{serial}"],
            "label": f"{verb}经中心上网：{label_name}",
        }
        job = self.jobs.start(spec, b"", request_id=request_id)
        self._invalidate_cache()
        jid = job["id"]
        return {
            "ok": True,
            "accepted": True,
            "action": action,
            "serial": serial,
            "job_id": jid,
            "job_url": "/dash/jobs#job=" + quote(jid, safe=""),
            "state": (job.get("queue") or {}).get("state") or job.get("state") or "queued",
            "job": job,
        }

    def enable(self, serial, *, actor="admin", request_id=None):
        return self.start_action(serial, "enable", actor=actor, request_id=request_id)

    def disable(self, serial, *, actor="admin", request_id=None):
        return self.start_action(serial, "disable", actor=actor, request_id=request_id)


def main(argv=None):
    ap = argparse.ArgumentParser(description="HGamey phone reverse-tethering job worker")
    ap.add_argument("--action", required=True, choices=sorted(VALID_ACTIONS))
    ap.add_argument("--serial", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--actor", default="admin")
    ap.add_argument("--data-root", required=True)
    ap.add_argument("--node-id", default="local")
    ap.add_argument("--adb", default="")
    ap.add_argument("--gnirehtet-bin", default="")
    ap.add_argument("--phonefarm", default="")
    ap.add_argument("--phonefarm-cwd", default="")
    ap.add_argument("--devlock", default="")
    ap.add_argument("--owner", default="")
    ap.add_argument("--service", default=DEFAULT_SERVICE)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args(argv)

    db_path = os.path.join(args.data_root, "_results", "dataset_ops.sqlite3")
    adb_bin = args.adb or os.environ.get("ADB_BIN") or shutil.which("adb")
    gnirehtet_bin = args.gnirehtet_bin or None
    out_dir = os.path.dirname(os.path.abspath(args.report))

    try:
        result = _execute_phone_action(
            args.action,
            args.serial,
            adb_bin=adb_bin,
            gnirehtet_bin=gnirehtet_bin,
            service_name=args.service,
            port=args.port,
            db_path=db_path,
            actor=args.actor,
            phonefarm_bin=args.phonefarm or None,
            phonefarm_cwd=args.phonefarm_cwd or None,
            node_id=args.node_id,
            out_dir=out_dir,
            devlock_bin=args.devlock or None,
            owner=args.owner or None,
        )
    except TetheringError as exc:
        report = {"ok": False, "action": args.action, "serial": args.serial, "code": exc.code, "error": str(exc)}
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print(f"ERROR [{exc.code}]: {exc}", file=sys.stderr, flush=True)
        return 1

    os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
    with open(args.report, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    phone = result.get("phone") or {}
    print(
        f"tethering {args.action} {args.serial}: state={phone.get('state')} "
        f"reverse={phone.get('reverse')} tun0={phone.get('tun0')} ip={phone.get('tun0_ip')}",
        flush=True,
    )
    if result.get("note"):
        print(result["note"], flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
