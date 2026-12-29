"""One demand-driven device sampler shared by the node API and dashboard."""
import collections
import json
import os
import subprocess
import threading
import time
from node_lease import LeaseState, storage_root
from phone_cleanup import Cleaner

VIEW_IDLE_S = 90
FLEET_EVERY_FREE_S = 30
FLEET_EVERY_HELD_S = 60
FREE_GRACE_S = 0
SHOT_EVERY_S = 60
STALE_AFTER_S = 90


def read_lock(directory):
    """Read historical events only; static owner and queue files are retired."""
    out = dict(status="unknown", held_by=None, since=None, heartbeat_age_s=None,
               stale=False, queue=[], recent=[], free_for_s=None, error="current PF lock status unavailable")
    try:
        with open(os.path.join(directory, "devlock.log"), "rb") as f:
            offset = max(0, f.seek(0, 2) - 4096)
            f.seek(offset)
            lines = f.read().decode(errors="replace").splitlines()
        events = []
        for line in lines[1:] if offset else lines:
            parts = line.split()
            if len(parts) >= 4 and parts[2] in ("acquire", "release", "steal"):
                label = parts[4] if parts[2:4] == ["steal", "by"] and len(parts) > 4 else parts[3]
                events.append(dict(at=f"{parts[0]} {parts[1]}", action=parts[2], label=label))
        out["recent"] = events[::-1][:12]
    except (OSError, ValueError):
        pass
    return out


def idle(lock, serial):
    """Nothing holds this phone: no job, no remote control session, no global lease. Unknown reads as held."""
    lease = lock.get("lease") or {}
    scopes = lease.get("device_scopes")
    if not scopes:
        return lease.get("status") == "clear"
    device = next((entry for entry in scopes.get("devices", []) if serial in (entry.get("device_id"), *entry.get("aliases", []))), None)
    return (scopes.get("global") or {}).get("status") == "clear" and (device is None and lease.get("status") == "clear"
                                                                      or device is not None and device.get("status") == "clear")


class FleetState:
    def __init__(self, phonefarm_root, lock_dir, shot_dir, *, lease_state=None, cleanup_log=None, seen_log=None):
        self.root, self.lock_dir, self.shot_dir = phonefarm_root, lock_dir, shot_dir
        self.leases = lease_state
        if lock_dir is None and self.leases is None:
            self.leases = LeaseState({"phonefarm": (os.path.join(phonefarm_root, "phonefarm"), phonefarm_root)})
        # Leftover processes on idle phones are stopped as the phones are sampled (phone_cleanup).
        adb = (self.leases.bins.get("adb") or (None,))[0] if cleanup_log and self.leases is not None else None
        self.cleaner = Cleaner(adb, cleanup_log, self.leases.env) if adb else None
        self._condition = threading.Condition()
        self._thread = None
        self._warmup_started = False
        self._closed = False
        self._active_until = self._shots_until = self._next_at = 0.0
        self._attempt = 0
        self._regular_gen = 0
        self._fleet = None
        self._sampled_at = None
        self._attempted_at = None
        self._error = self._deferred = None
        self._refreshing = False
        self._meta_refreshing = False
        self._history = collections.deque(maxlen=720)
        self._device_history = {}
        # When each phone was last online in a sample (serial: epoch seconds), kept across restarts in seen_log.
        self._seen_log = seen_log
        try:
            with open(seen_log) as f:
                self._last_seen = {serial: at for serial, at in json.load(f).items() if isinstance(at, (int, float))}
        except (TypeError, OSError, ValueError, AttributeError):
            self._last_seen = {}

    def warmup_once(self):
        """One-shot non-blocking metadata-only startup probe (never blocks on leases, never screenshots/cleans)."""
        with self._condition:
            if self._closed or self._sampled_at is not None or self._warmup_started:
                return False
            self._warmup_started = True
            t = threading.Thread(target=self._run_warmup_once, daemon=True, name="node-fleet-warmup")
            t.start()
            return True

    def _run_warmup_once(self):
        fleet, error, deferred = None, None, None
        try:
            executable, cwd = (self.leases.bins["phonefarm"] if self.leases else
                               (os.path.join(self.root, "phonefarm"), self.root))
            configured = self.leases.env if self.leases and self.leases.env is not None else os.environ
            env = {k: v for k, v in configured.items() if k not in {"DEVLOCK_LABEL", "DEVLOCK_INSTANCE_ID"}}
            command = [executable, "fleet", "--json"]
            if self.leases is None:
                command += ["--lock-dir", self.lock_dir]
            fleet, error, deferred = self._sample(command, cwd, env)
        except (KeyError, subprocess.SubprocessError, OSError, ValueError) as e:
            error = f"fleet 预热失败: {type(e).__name__} {str(e)[:200]}"
        with self._condition:
            if self._closed or self._sampled_at is not None:
                return
            if fleet is not None:
                self._fleet, self._sampled_at = fleet, time.time()
                self._attempted_at = self._sampled_at
                self._record(fleet)
                self._saw(fleet)
            elif error is not None or deferred is not None:
                self._attempted_at = time.time()
                self._error, self._deferred = error, deferred
            self._attempt += 1
            self._condition.notify_all()

    def metadata_age_s(self):
        """Return cached sample age in seconds from memory only (never calls leases.snapshot)."""
        with self._condition:
            if self._sampled_at is None:
                return None
            return max(0.0, time.time() - self._sampled_at)

    def refresh_metadata_async(self, *, min_age_s=45.0):
        """Single-flight non-blocking metadata-only probe when cached sample is missing or >= min_age_s old.
        Never calls leases.snapshot(), never captures screenshots, never runs phone_cleanup, and never
        overwrites or wakes a concurrent regular `request()` sample."""
        with self._condition:
            if self._closed or self._refreshing or getattr(self, "_meta_refreshing", False):
                return False
            if self._sampled_at is not None and (time.time() - self._sampled_at) < float(min_age_s):
                return False
            self._meta_refreshing = True
            start_gen = self._regular_gen
            t = threading.Thread(
                target=self._run_meta_refresh, args=(start_gen,), daemon=True, name="node-fleet-meta"
            )
            t.start()
            return True

    def _run_meta_refresh(self, start_gen):
        fleet, error, deferred = None, None, None
        try:
            executable, cwd = (self.leases.bins["phonefarm"] if self.leases else
                               (os.path.join(self.root, "phonefarm"), self.root))
            configured = self.leases.env if self.leases and self.leases.env is not None else os.environ
            env = {k: v for k, v in configured.items() if k not in {"DEVLOCK_LABEL", "DEVLOCK_INSTANCE_ID"}}
            command = [executable, "fleet", "--json"]
            if self.leases is None:
                command += ["--lock-dir", self.lock_dir]
            fleet, error, deferred = self._sample(command, cwd, env)
        except (KeyError, subprocess.SubprocessError, OSError, ValueError) as e:
            error = f"fleet 采样失败: {type(e).__name__} {str(e)[:200]}"
        with self._condition:
            self._meta_refreshing = False
            # Never overwrite a newer/concurrent regular sample and never increment _attempt or wake request(wait).
            if self._closed or self._refreshing or self._regular_gen != start_gen:
                return
            if fleet is not None:
                self._fleet, self._sampled_at = fleet, time.time()
                self._attempted_at = self._sampled_at
                self._error, self._deferred = None, None
                self._record(fleet)
                self._saw(fleet)
            elif error is not None or deferred is not None:
                self._attempted_at = time.time()
                self._error, self._deferred = error, deferred

    def request(self, wait=0, *, observe=False):
        """Activate bounded sampling. Metadata requests never enable screenshots."""
        with self._condition:
            if self._closed:
                return self._snapshot()
            now = time.monotonic()
            self._active_until = now + VIEW_IDLE_S
            if observe:
                self._shots_until = now + VIEW_IDLE_S
            if self._refreshing or now >= self._next_at:
                self._regular_gen += 1
            attempt = self._attempt
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="node-fleet")
                self._thread.start()
            self._condition.notify_all()
            if wait and (self._refreshing or now >= self._next_at):
                self._condition.wait_for(lambda: self._attempt != attempt or self._closed, timeout=wait)
            return self._snapshot()

    def snapshot(self):
        """Read cached state without activating the device sampler."""
        with self._condition:
            return self._snapshot()

    def _snapshot(self):
        now = time.time()
        age = max(0, now - self._sampled_at) if self._sampled_at is not None else None
        devices = self._fleet["devices"] if self._fleet is not None else None
        if devices is not None and self.cleaner is not None:
            devices = [{**device, "cleanups": cleanups} if (cleanups := self.cleaner.recent(device.get("serial"))) else device
                       for device in devices]
        return dict(schema_version=1, now=now, lock=self._read_lock(),
                    devices=devices,
                    notes=self._fleet.get("notes", []) if self._fleet is not None else [],
                    sampled_at=self._sampled_at, attempted_at=self._attempted_at, age_s=age, last_seen=dict(self._last_seen),
                    stale=age is None or age > STALE_AFTER_S, refreshing=self._refreshing,
                    error=self._error, deferred=self._deferred,
                    reclaimed=self.leases.reclaimed if self.leases is not None else None,
                    policy=dict(fleet_every_free_s=FLEET_EVERY_FREE_S,
                                fleet_every_held_s=FLEET_EVERY_HELD_S,
                                free_grace_s=FREE_GRACE_S, stale_after_s=STALE_AFTER_S))

    def _read_lock(self):
        if self.leases is None:
            return read_lock(self.lock_dir)
        lease = self.leases.snapshot(refresh=True)
        lock = dict(status="unknown", held_by=None, since=None, heartbeat_age_s=None,
                    stale=False, queue=[], recent=[], free_for_s=None, error=lease.get("error"), lease=lease)
        # Existing logs remain history; they never decide current occupancy.
        try:
            lock["recent"] = read_lock(storage_root(lease))["recent"]
        except ValueError:
            pass
        if lease["status"] == "clear":
            lock.update(status="free", error=None)
        elif lease["status"] == "held":
            owner = next(iter(lease.get("entries", [])), {})
            lock.update(status="held", held_by=owner.get("label"), since=owner.get("since"))
        return lock

    def history(self):
        with self._condition:
            return list(self._history)

    def device_history(self, serial=None):
        """Per-device telemetry history across all phones on this node (not just the first online phone)."""
        with self._condition:
            if serial is not None:
                return list(self._device_history.get(serial, ()))
            return {s: list(dq) for s, dq in self._device_history.items()}

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def _run(self):
        while True:
            with self._condition:
                now = time.monotonic()
                while not self._closed and (now >= self._active_until or now < self._next_at):
                    self._condition.wait(None if now >= self._active_until else self._next_at - now)
                    now = time.monotonic()
                if self._closed:
                    return
                self._attempted_at = time.time()
                self._regular_gen += 1
                self._refreshing, self._deferred = True, None
            fleet, error, deferred, lock = None, None, None, dict(status="unknown")
            try:
                lock = self._read_lock()
                # PF tries each device independently; one busy phone must not
                # disable screenshots of every idle phone.
                screenshots = time.monotonic() < self._shots_until
                executable, cwd = (self.leases.bins["phonefarm"] if self.leases else
                                   (os.path.join(self.root, "phonefarm"), self.root))
                configured = self.leases.env if self.leases and self.leases.env is not None else os.environ
                env = {k: v for k, v in configured.items() if k not in {"DEVLOCK_LABEL", "DEVLOCK_INSTANCE_ID"}}
                command = [executable, "fleet", "--json"]
                if self.leases is None:
                    command += ["--lock-dir", self.lock_dir]
                if screenshots:
                    command += ["--screenshot-dir", self.shot_dir, "--screenshot-every", str(SHOT_EVERY_S)]
                fleet, error, deferred = self._sample(command, cwd, env)
                if fleet is not None and self.cleaner is not None and any(d.get("online") for d in fleet["devices"]):
                    current = self._read_lock()   # who holds what now, not before the sample
                    self.cleaner.run(fleet["devices"], lambda serial: idle(current, serial))
                if error is not None:
                    # One phone whose transport stalls (e.g. a wedged hdc server) makes PF abandon the
                    # whole observation. Retry each registered phone on its own so the healthy ones stay
                    # fresh; the stalled one is simply absent and reads as offline, never as sampled.
                    fleet = self._sample_each(command, cwd, env, lock)
                    if fleet is not None:
                        error = fleet.pop("partial")
            except (KeyError, subprocess.SubprocessError, OSError, ValueError) as e:
                # 缺 phonefarm 可执行文件这类配置问题不许杀死采样线程：线程一死，
                # ?devices=1 的处理线程会把整份快照答成 503，节点从此传不上观测。
                error = f"fleet 采样失败: {type(e).__name__} {str(e)[:200]}"
            with self._condition:
                if fleet is not None:
                    self._fleet, self._sampled_at = fleet, time.time()
                    self._record(fleet)
                    self._saw(fleet)
                self._error, self._deferred, self._refreshing = error, deferred, False
                interval = FLEET_EVERY_HELD_S if lock.get("status") == "held" else FLEET_EVERY_FREE_S
                self._next_at = time.monotonic() + (5 if deferred else interval)
                self._attempt += 1
                self._condition.notify_all()

    @staticmethod
    def _sample(command, cwd, env):
        """Run one PF fleet observation. Returns (fleet, error, deferred); exactly one is set."""
        try:
            # The PF supervisor bounds and cleans up its own observation group.
            result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, start_new_session=True,
                                    timeout=40, stdin=subprocess.DEVNULL, check=False)
            value = json.loads(result.stdout)
            if not isinstance(value, dict) or value.get("schema") != "phonefarm/fleet@1":
                raise ValueError("incompatible fleet schema")
            observation = value.get("observation", "sampled")
            if result.returncode == 3 and observation in ("deferred", "error"):
                reason = value.get("reason")
                if value.get("devices", "missing") is not None or not isinstance(reason, str) or not reason.strip():
                    raise ValueError("deferred/error fleet response requires a reason and null devices")
                if observation == "deferred":
                    return None, None, reason
                return None, f"fleet 采样失败: {reason}", None
            if result.returncode not in (0, 1) or observation != "sampled":
                raise ValueError(f"unexpected fleet observation/exit: {observation}/{result.returncode}")
            if not isinstance(value.get("devices"), list):
                raise ValueError("fleet response must contain a devices array")
            if (result.returncode == 1) != (not value["devices"]):
                raise ValueError("fleet exit code does not match its device count")
            for device in value["devices"]:
                if not isinstance(device, dict):
                    raise ValueError("fleet devices must be objects")
                for field in ("battery", "thermal"):
                    if device.get(field) is not None and not isinstance(device[field], dict):
                        raise ValueError(f"fleet device {field} must be an object or null")
            if value.get("lock") is not None and not isinstance(value["lock"], dict):
                raise ValueError("fleet lock must be an object or null")
            return value, None, None
        except (subprocess.SubprocessError, OSError, ValueError) as e:
            return None, f"fleet 采样失败: {type(e).__name__} {str(e)[:200]}", None

    def _sample_each(self, command, cwd, env, lock):
        """Per-phone fallback after a whole-fleet failure; None when no phone could be sampled alone."""
        scopes = ((lock.get("lease") or {}).get("device_scopes") or {}).get("devices") or []
        serials = [d["aliases"][0] for d in scopes if d.get("aliases")]
        if len(serials) < 2:
            return None  # Nothing to isolate: a lone phone's failure is the whole failure.
        results = {}

        def one(serial):
            results[serial] = self._sample(command + ["--serial", serial], cwd, env)

        threads = [threading.Thread(target=one, args=(serial,), daemon=True) for serial in serials]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(45)
        devices, failed, merged = [], [], None
        for serial in serials:
            fleet, error, deferred = results.get(serial, (None, "fleet 采样失败: no result", None))
            if fleet is None:
                failed.append(f"{serial}: {(error or deferred or '').removeprefix('fleet 采样失败: ')[:160]}")
                continue
            merged = merged or fleet
            devices.extend(fleet["devices"])
        if merged is None:
            return None
        notes = list(merged.get("notes", []))
        if failed:
            notes.append("整轮采样失败后逐台重采；未采到: " + "; ".join(failed))
        return {**merged, "devices": devices, "notes": notes,
                "partial": ("部分手机采样失败: " + "; ".join(failed)) if failed else None}

    def _saw(self, fleet):
        self._last_seen.update({d["serial"]: int(self._sampled_at) for d in fleet["devices"] if d.get("online") and d.get("serial")})
        if self._seen_log is None:
            return
        try:
            os.makedirs(os.path.dirname(self._seen_log), exist_ok=True)
            with open(self._seen_log + ".tmp", "w") as f:
                json.dump(self._last_seen, f)
            os.replace(self._seen_log + ".tmp", self._seen_log)
        except OSError:
            pass   # Only the record across restarts is lost; this run still knows.

    def _record(self, fleet):
        now_t = int(self._sampled_at if self._sampled_at is not None else time.time())
        held = bool((fleet.get("lock") or {}).get("held_by"))
        per_dev = {}
        first_online = None
        for dev in fleet.get("devices") or []:
            if not isinstance(dev, dict):
                continue
            serial = dev.get("serial")
            online = bool(dev.get("online"))
            battery, thermal = dev.get("battery") or {}, dev.get("thermal") or {}
            sample = dict(
                t=now_t,
                serial=serial,
                online=online,
                soc=thermal.get("soc_max_c"),
                gpu=thermal.get("gpu_c"),
                bat=battery.get("level_pct"),
                bat_c=battery.get("temp_c"),
                charging=battery.get("charging") if "charging" in battery else battery.get("plugged"),
                held=held,
            )
            if serial:
                dq = self._device_history.get(serial)
                if dq is None:
                    dq = collections.deque(maxlen=720)
                    self._device_history[serial] = dq
                dq.append(sample)
                per_dev[serial] = {
                    "online": online,
                    "bat": sample["bat"],
                    "bat_c": sample["bat_c"],
                    "soc": sample["soc"],
                    "gpu": sample["gpu"],
                    "charging": sample["charging"],
                }
            if online and first_online is None:
                first_online = sample
        if first_online is not None:
            self._history.append(dict(
                t=now_t,
                soc=first_online["soc"],
                gpu=first_online["gpu"],
                bat=first_online["bat"],
                bat_c=first_online["bat_c"],
                held=held,
                devices=per_dev,
            ))
