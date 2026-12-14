"""Phone reverse tethering (gnirehtet) observation, relay control, and leased per-phone jobs.

Status observation (`GET /tethering`) and center relay startup (`POST /tethering/relay/start`)
run directly without touching phone leases. Per-phone enable / disable actions run as
`bin=phone_tethering` platform jobs with `device_access="write"` and per-phone resource
reservation (+ `devlock` on nodes where configured) so toggling reverse tethering queues
behind active jobs on that phone and is recorded in `/dash/jobs` and `tethering_audit`.
"""
import argparse
from contextlib import contextmanager
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import quote

from device_registry import DeviceRegistry, RegistryError

DEFAULT_SERVICE = "gnirehtet-relay.service"
DEFAULT_PORT = 31416
CLIENT_PACKAGE = "com.genymobile.gnirehtet"
SERIAL_RE = re.compile(r"[A-Za-z0-9._:@-]{1,128}\Z")
INET_RE = re.compile(r"\binet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+)")
PROBE_TIMEOUT_S = 3.0
ACTION_TIMEOUT_S = 15.0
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
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as exc:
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


def _execute_phone_action(action, serial, *, adb_bin, gnirehtet_bin, service_name, port, db_path,
                          actor="admin", runner=_run_cmd, port_probe=_port_listening):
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
            if not apk_path:
                record_audit(db_path, actor, "enable", serial, False, "client apk missing")
                raise TetheringError(503, "apk_unavailable", f"手机未安装 {CLIENT_PACKAGE} 且节点未找到 gnirehtet.apk")
            rc_inst, out_inst, err_inst = runner([adb_bin, "-s", serial, "install", "-r", apk_path], timeout=30.0)
            if rc_inst != 0:
                msg = (err_inst or out_inst or f"exit {rc_inst}").strip()
                record_audit(db_path, actor, "enable", serial, False, f"install failed: {msg}")
                raise TetheringError(500, "apk_install_failed", f"安装 gnirehtet APK 失败：{msg}")

        cmd = [bin_path, "start"]
        if int(port) != DEFAULT_PORT:
            cmd += ["-p", str(int(port))]
        cmd.append(serial)
        rc, out, err = runner(cmd, cwd=os.path.dirname(bin_path), env=env, timeout=ACTION_TIMEOUT_S)
        if rc != 0:
            msg = (err or out or f"exit {rc}").strip()
            record_audit(db_path, actor, "enable", serial, False, msg)
            raise TetheringError(500, "tethering_enable_failed", f"开启反向网络共享失败：{msg}")

        deadline = time.monotonic() + 3.0
        probed = _probe_phone(adb_bin, serial, port, relay["running"], runner=runner)
        while not probed["active"] and time.monotonic() < deadline:
            time.sleep(0.3)
            probed = _probe_phone(adb_bin, serial, port, relay["running"], runner=runner)

        note = "" if probed["active"] else "已发起启动，如首次开启请在手机屏幕确认 VPN 授权"
        record_audit(db_path, actor, "enable", serial, True, f"state={probed['state']} tun0={probed['tun0_ip']}")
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
        rc, out, err = runner([bin_path, "stop", serial], cwd=os.path.dirname(bin_path), env=env, timeout=ACTION_TIMEOUT_S)
        if rc != 0:
            warnings.append((err or out or f"stop exit {rc}").strip())
    runner([adb_bin, "-s", serial, "reverse", "--remove", "localabstract:gnirehtet"], timeout=PROBE_TIMEOUT_S)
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
    ap.add_argument("--adb", default="")
    ap.add_argument("--gnirehtet-bin", default="")
    ap.add_argument("--service", default=DEFAULT_SERVICE)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args(argv)

    db_path = os.path.join(args.data_root, "_results", "dataset_ops.sqlite3")
    adb_bin = args.adb or os.environ.get("ADB_BIN") or shutil.which("adb")
    gnirehtet_bin = args.gnirehtet_bin or None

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
