"""Phone reverse tethering (gnirehtet) observation and control for local phones.

Detects center-side user systemd relay service status (and listening port),
per-phone adb reverse + tun0 interface + client APK presence, and provides
audited enable / disable / relay-start actions without embedding host-specific
paths or device serials in the repository.
"""
from contextlib import contextmanager
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time

from device_registry import DeviceRegistry, RegistryError

DEFAULT_SERVICE = "gnirehtet-relay.service"
DEFAULT_PORT = 31416
CLIENT_PACKAGE = "com.genymobile.gnirehtet"
SERIAL_RE = re.compile(r"[A-Za-z0-9._:@-]{1,128}\Z")
INET_RE = re.compile(r"\binet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+)")
PROBE_TIMEOUT_S = 3.0
ACTION_TIMEOUT_S = 15.0
CACHE_TTL_S = 2.0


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


class PhoneTethering:
    """Observes and controls reverse tethering (gnirehtet) on the local host."""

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
        self._db_ready = False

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

    def _record_audit(self, actor, action, serial, ok, detail=""):
        with self._lock:
            if not self._db_ready:
                self._init_db()
                self._db_ready = True
            with self._db() as db:
                db.execute(
                    """
                    INSERT INTO tethering_audit (at, actor, action, serial, ok, detail)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (time.time(), actor or "admin", action, serial, 1 if ok else 0, (detail or "")[:400]),
                )

    def _adb_bin(self):
        entry = self.jobs.bins.get("adb")
        if not entry:
            return None
        exe = entry[0] if isinstance(entry, (tuple, list)) else entry
        if not exe:
            return None
        if os.path.isabs(exe):
            return exe if os.path.isfile(exe) else None
        return shutil.which(exe)

    def _gnirehtet_bin(self):
        return _default_gnirehtet_bin(self._explicit_bin)

    def _gnirehtet_apk(self, bin_path):
        return _default_gnirehtet_apk(bin_path)

    def _gnirehtet_env(self, adb_bin, apk_path):
        env = os.environ.copy()
        if adb_bin:
            env["ADB"] = adb_bin
        if apk_path:
            env["GNIREHTET_APK"] = apk_path
        return env

    def _systemctl_state(self):
        rc, out, err = self._run(
            ["systemctl", "--user", "is-active", self.service_name],
            timeout=PROBE_TIMEOUT_S,
        )
        state = (out or "").strip().splitlines()
        if state:
            word = state[0].strip()
            if word in ("active", "activating", "reloading", "inactive", "deactivating", "failed"):
                return word
        low = (err or out or "").lower()
        if "could not be found" in low or "not-found" in low:
            return "not_found"
        if rc == 4:
            return "not_found"
        return "unavailable"

    def relay_status(self):
        bin_path = self._gnirehtet_bin()
        apk_path = self._gnirehtet_apk(bin_path)
        service_state = self._systemctl_state()
        listening = bool(self._port_probe(self.port))
        running = bool(service_state == "active" or listening)
        return {
            "service": self.service_name,
            "service_state": service_state,
            "port": self.port,
            "port_listening": listening,
            "running": running,
            "bin_available": bool(bin_path),
            "apk_available": bool(apk_path),
            "can_start": bool(service_state not in ("unavailable", "not_found")),
        }

    def _known_local_phones(self):
        """Read cached fleet snapshot + local device registry without probing devices."""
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

    def _probe_phone(self, adb_bin, serial, relay_running):
        rc_rev, out_rev, _ = self._run([adb_bin, "-s", serial, "reverse", "--list"], timeout=PROBE_TIMEOUT_S)
        reverse_ok = parse_reverse_list(out_rev, self.port) if rc_rev == 0 else False

        rc_tun, out_tun, _ = self._run(
            [adb_bin, "-s", serial, "shell", "ip", "-o", "addr", "show", "dev", "tun0"],
            timeout=PROBE_TIMEOUT_S,
        )
        tun0_ok, tun0_ip = parse_tun0_output(rc_tun, out_tun)

        rc_pkg, out_pkg, _ = self._run(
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

    def status(self, *, refresh=False):
        adb_bin = self._adb_bin()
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
        adb_online = set()
        if adb_bin:
            rc, out, _ = self._run([adb_bin, "devices"], timeout=PROBE_TIMEOUT_S)
            if rc == 0:
                adb_online = parse_adb_devices(out)

        # Include any adb-connected phone even if fleet snapshot hasn't refreshed yet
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
            if adb_bin and serial in adb_online:
                probed = self._probe_phone(adb_bin, serial, relay["running"])
                phones.append({**info, "online": True, **probed})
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
        before = self.relay_status()
        if before["running"]:
            self._invalidate_cache()
            return {"ok": True, "already_running": True, "relay": before}
        if not before["can_start"]:
            self._record_audit(actor, "relay_start", None, False, f"service_state={before['service_state']}")
            raise TetheringError(503, "relay_unavailable", f"systemd 用户服务 {self.service_name} 不可用（{before['service_state']}）")
        rc, out, err = self._run(
            ["systemctl", "--user", "start", self.service_name],
            timeout=ACTION_TIMEOUT_S,
        )
        if rc != 0:
            msg = (err or out or f"exit {rc}").strip()
            self._record_audit(actor, "relay_start", None, False, msg)
            raise TetheringError(503, "relay_start_failed", f"启动 {self.service_name} 失败：{msg}")
        deadline = time.monotonic() + 2.5
        relay = self.relay_status()
        while not relay["running"] and time.monotonic() < deadline:
            time.sleep(0.2)
            relay = self.relay_status()
        self._invalidate_cache()
        self._record_audit(actor, "relay_start", None, relay["running"], f"state={relay['service_state']} port={relay['port_listening']}")
        if not relay["running"]:
            raise TetheringError(503, "relay_not_listening", f"{self.service_name} 启动后仍未就绪")
        return {"ok": True, "already_running": False, "relay": relay}

    def _validate_serial(self, serial):
        if not isinstance(serial, str) or not SERIAL_RE.fullmatch(serial):
            raise TetheringError(400, "invalid_serial", f"invalid phone serial: {serial!r}")
        adb_bin = self._adb_bin()
        if not adb_bin:
            raise TetheringError(503, "adb_unavailable", "adb is not configured on this node")
        rc, out, err = self._run([adb_bin, "devices"], timeout=PROBE_TIMEOUT_S)
        if rc != 0:
            raise TetheringError(503, "adb_failed", f"adb devices failed: {(err or out).strip()}")
        online = parse_adb_devices(out)
        if serial not in online:
            raise TetheringError(404, "phone_offline", f"手机 {serial} 当前不在线")
        return adb_bin

    def enable(self, serial, *, actor="admin"):
        adb_bin = self._validate_serial(serial)
        bin_path = self._gnirehtet_bin()
        if not bin_path:
            self._record_audit(actor, "enable", serial, False, "gnirehtet binary not found")
            raise TetheringError(503, "gnirehtet_unavailable", "节点上未找到 gnirehtet 可执行文件")
        apk_path = self._gnirehtet_apk(bin_path)

        relay = self.relay_status()
        if not relay["running"]:
            relay = self.start_relay(actor=actor)["relay"]

        env = self._gnirehtet_env(adb_bin, apk_path)
        cwd = os.path.dirname(bin_path)

        # Install client APK if missing and apk file is present alongside binary
        rc_pkg, out_pkg, _ = self._run([adb_bin, "-s", serial, "shell", "pm", "path", CLIENT_PACKAGE], timeout=PROBE_TIMEOUT_S)
        if rc_pkg != 0 or not any(line.startswith("package:") for line in (out_pkg or "").splitlines()):
            if not apk_path:
                self._record_audit(actor, "enable", serial, False, "client apk missing")
                raise TetheringError(503, "apk_unavailable", f"手机未安装 {CLIENT_PACKAGE} 且节点未找到 gnirehtet.apk")
            rc_inst, out_inst, err_inst = self._run(
                [adb_bin, "-s", serial, "install", "-r", apk_path],
                timeout=30.0,
            )
            if rc_inst != 0:
                msg = (err_inst or out_inst or f"exit {rc_inst}").strip()
                self._record_audit(actor, "enable", serial, False, f"install failed: {msg}")
                raise TetheringError(500, "apk_install_failed", f"安装 gnirehtet APK 失败：{msg}")

        cmd = [bin_path, "start"]
        if self.port != DEFAULT_PORT:
            cmd += ["-p", str(self.port)]
        cmd.append(serial)
        rc, out, err = self._run(cmd, cwd=cwd, env=env, timeout=ACTION_TIMEOUT_S)
        if rc != 0:
            msg = (err or out or f"exit {rc}").strip()
            self._record_audit(actor, "enable", serial, False, msg)
            raise TetheringError(500, "tethering_enable_failed", f"开启反向网络共享失败：{msg}")

        # Poll briefly for tun0 to come up
        deadline = time.monotonic() + 3.0
        probed = self._probe_phone(adb_bin, serial, relay["running"])
        while not probed["active"] and time.monotonic() < deadline:
            time.sleep(0.3)
            probed = self._probe_phone(adb_bin, serial, relay["running"])

        self._invalidate_cache()
        note = "" if probed["active"] else "已发起启动，如首次开启请在手机屏幕确认 VPN 授权"
        self._record_audit(actor, "enable", serial, True, f"state={probed['state']} tun0={probed['tun0_ip']}")
        return {
            "ok": True,
            "serial": serial,
            "relay": relay,
            "phone": {"serial": serial, "online": True, **probed},
            "note": note,
        }

    def disable(self, serial, *, actor="admin"):
        adb_bin = self._validate_serial(serial)
        bin_path = self._gnirehtet_bin()
        apk_path = self._gnirehtet_apk(bin_path)
        errors = []

        if bin_path:
            env = self._gnirehtet_env(adb_bin, apk_path)
            rc, out, err = self._run(
                [bin_path, "stop", serial],
                cwd=os.path.dirname(bin_path),
                env=env,
                timeout=ACTION_TIMEOUT_S,
            )
            if rc != 0:
                errors.append((err or out or f"stop exit {rc}").strip())

        # Ensure adb reverse rule is removed even if stop failed or binary wasn't found
        self._run([adb_bin, "-s", serial, "reverse", "--remove", "localabstract:gnirehtet"], timeout=PROBE_TIMEOUT_S)

        relay = self.relay_status()
        probed = self._probe_phone(adb_bin, serial, relay["running"])
        self._invalidate_cache()
        self._record_audit(actor, "disable", serial, not probed["active"], "; ".join(errors))
        return {
            "ok": True,
            "serial": serial,
            "relay": relay,
            "phone": {"serial": serial, "online": True, **probed},
            "warnings": errors,
        }
