"""Persistent job worker. Only this process signals the child it actually spawned."""
from contextlib import contextmanager
import argparse
import errno
import fcntl
import os
import signal
import stat
import subprocess
import sys
import time
import traceback
import uuid

from artifact_io import SafeRoot
from job_policy import require_policy, requested_policy
from job_budget import RunBudget, RunDiskGuard, normalize as normalize_budget, normalize_disk_guard
from runtime_identity import read_program_report, runtime_snapshot


class AlreadyLaunchedError(ValueError):
    """Raised when a job already has a live worker or an existing launch.json record."""


def _open_file(store, rel, flags):
    parent, name = store._parent(rel)
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("job runtime files must be regular files")
    if store.json_owner is not None and os.fstat(fd).st_uid != store.json_owner[0]:
        os.close(fd)
        raise ValueError("job runtime record belongs to another identity")
    return fd


def _worker_command(job_dir, lock_fd):
    return [sys.executable, os.path.realpath(__file__), "--job-dir", job_dir,
            "--lock-fd", str(lock_fd)]



SHARED_ENV = ("PF_APPROVAL_PUBKEY", "PF_APPROVAL_DECISION_DIR", "PF_APPROVAL_POLICY",
              "DEVLOCK_DIR", "PHONEFARM_STATE_DIR", "PF_OCR_DEPS",
              "PF_GRAY_LAYER_SO", "PF_GLES_LAYER_SO", "PF_GRAY_LAYER_API",
              "PF_GRAY_LAYER_ID", "PF_GRAY_LAYER_COMMIT", "PF_GRAY_LAYER_SHA256",
              "PF_CAPTURE_MODE", "PF_SKILL_TAGS")

def _acquire_runner_lock(store, jid, *, create_atomic=False, retry_seconds=0.05):
    """Acquire exclusive worker ownership of jid/runner.lock.

    When creating a fresh lock for launch(), acquire LOCK_EX on a private temp
    file before hard-linking it to runner.lock so concurrent runner_alive()
    probes never see an unlocked runner.lock. When runner.lock already exists,
    retry briefly over transient LOCK_SH status probes while still failing fast
    against a real live worker.
    """
    if create_atomic:
        parent, name = store._parent(jid + "/runner.lock")
        tmp = f".runner.lock.{uuid.uuid4().hex}.tmp"
        fd = None
        linked = False
        try:
            fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=parent)
            if store.json_owner is not None and os.fstat(fd).st_uid != store.json_owner[0]:
                raise ValueError("job runtime record belongs to another identity")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                os.link(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
                linked = True
            except FileExistsError:
                pass
            except OSError as error:
                if error.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV):
                    raise
            if linked:
                result, fd = fd, None
                return result
        finally:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
            os.close(parent)
    lock_fd = _open_file(store, jid + "/runner.lock", os.O_RDWR | os.O_CREAT)
    deadline = time.monotonic() + max(0.0, retry_seconds)
    try:
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock_fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise AlreadyLaunchedError("job already has a live worker") from None
                time.sleep(0.002)
    except BaseException:
        os.close(lock_fd)
        raise


def launch(store, jid, job_dir, command, cwd, env, execution_policy=None, contained_config=None,
           privileged_entry=None, service_at_launch=None, time_budget=None, disk_guard=None, app_snapshot=None):
    """Hand an already-held flock to a detached worker; never unlock its shared fd."""
    job_dir = os.path.abspath(job_dir)
    if os.path.basename(job_dir) != jid:
        raise ValueError("job directory does not match its ID")
    if contained_config is not None and privileged_entry is not None:
        raise ValueError("choose an administrator configuration or installed worker entry")
    if (contained_config is not None or privileged_entry is not None) and execution_policy != "contained":
        raise ValueError("privileged workers only execute the contained policy")
    if disk_guard is not None:
        disk_guard = normalize_disk_guard(disk_guard)
        if privileged_entry is not None:
            from worker_config import require_capability
            require_capability(privileged_entry, "jobs.disk-guard-v1")
    lock_fd = _acquire_runner_lock(store, jid, create_atomic=True)
    try:
        launch_spec = {"command": command, "cwd": os.fspath(cwd)}
        # 独立用户(contained)的固定环境只放行这几项: 审批签发(公钥、决定目录、策略)、共享设备锁与状态目录、
        # 认字引擎目录。都不是秘密。
        shared_env = {k: env[k] for k in SHARED_ENV if k in (env or {})}
        if shared_env:
            launch_spec["shared_env"] = shared_env
        if app_snapshot is not None:
            launch_spec['app_snapshot'] = app_snapshot
        if service_at_launch is not None:
            launch_spec["service_at_launch"] = service_at_launch
        if execution_policy is not None:
            launch_spec["execution_policy"] = execution_policy
        if time_budget is not None:
            launch_spec["time_budget"] = normalize_budget(time_budget)
        if disk_guard is not None:
            launch_spec["disk_guard"] = disk_guard
        if not store.publish_json_once(jid + "/launch.json", launch_spec):
            raise AlreadyLaunchedError("job was already launched; create a new job instead of replaying it")
        log_fd = _open_file(store, jid + "/log", os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        os.close(log_fd)  # Make the raw log readable before the worker starts.
        diag_fd = _open_file(store, jid + "/runner.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            worker_command = _worker_command(job_dir, lock_fd)
            if privileged_entry is not None:
                from job_privileged import worker_command as installed_command
                worker_command = installed_command(privileged_entry, jid, lock_fd)
            elif contained_config is not None:
                worker_command += ["--contained-config", os.path.abspath(contained_config)]
            return subprocess.Popen(worker_command, env=env,
                                    stdin=subprocess.DEVNULL, stdout=diag_fd, stderr=subprocess.STDOUT,
                                    pass_fds=(lock_fd,), start_new_session=True)
        finally:
            os.close(diag_fd)
    finally:
        # flock belongs to the shared open file description passed to the worker.
        # LOCK_UN here would release the worker's lock as well.
        os.close(lock_fd)


def launch_reconcile(store, jid, privileged_entry, force=False):
    """Hand the original job lock to a fixed helper, without replaying launch.json."""
    from job_privileged import worker_command
    lock_fd = _acquire_runner_lock(store, jid, create_atomic=False)
    try:
        meta = store.read_json(jid + "/meta.json")
        if meta.get("phase") not in {"finished", "interrupted"}:
            meta.update(state="finished", phase="interrupted", outcome="interrupted", exit=-1, lost=True,
                        note="worker ownership lost; child termination and device recovery are unknown",
                        recovery={"status": "required", "reason": "worker disappeared without a terminal receipt"})
        execution = meta["execution"]
        if execution.get("reconciliation"):
            execution.setdefault("reconciliation_history", []).append(execution["reconciliation"])
        operation = {"state": "requested", "force": force, "requested_at": time.time(), "error": None}
        execution["reconciliation"] = operation
        store.write_json(jid + "/meta.json", meta)
        try:
            diag_fd = _open_file(store, jid + "/runner.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            try:
                return subprocess.Popen(
                    worker_command(privileged_entry, jid, lock_fd, "reconcile-force" if force else "reconcile"),
                    env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, stdin=subprocess.DEVNULL,
                    stdout=diag_fd, stderr=subprocess.STDOUT, pass_fds=(lock_fd,), start_new_session=True)
            finally:
                os.close(diag_fd)
        except (OSError, ValueError) as error:
            operation.update(state="failed", finished_at=time.time(), error=f"{type(error).__name__}: {error}")
            store.write_json(jid + "/meta.json", meta)
            raise
    finally:
        # The fixed helper inherits this open description, including its flock.
        os.close(lock_fd)


@contextmanager
def runner_lock(store, jid):
    """Exclude a worker while committing its stable result; never wait for it."""
    fd = _open_file(store, jid + "/runner.lock", os.O_RDWR | os.O_CREAT)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def runner_alive(store, jid):
    """A held worker lock is authoritative; a saved PID is only diagnostic."""
    try:
        fd = store.open_fd(jid + "/runner.lock", directory=False)
    except FileNotFoundError:
        return False
    try:
        try:
            # Shared probe: conflicts with a live worker/finalizer LOCK_EX without
            # colliding with other concurrent status readers.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def read_cancel(store, jid):
    """Read durable intent without changing it; escalation is monotonic."""
    try:
        request = store.read_json(jid + "/cancel.json")
    except FileNotFoundError:
        return None
    try:
        force = store.read_json(jid + "/cancel.force.json")
    except FileNotFoundError:
        return request
    return {**request, "mode": "escalate",
            **({"escalation_source": force["source"]} if "source" in force else {})}


def _cancellation(request, meta):
    prior = meta.get("cancel") or {}
    signals = prior.get("signals", [])
    status = "signaled" if signals else "not_applied" if meta.get("state") == "finished" else "requested"
    return {**request, "status": status, "signals": signals}


def request_cancel(store, jid, force=False, source=None):
    """Publish idempotent intent; services never signal a PID read from job files."""
    meta = store.read_json(jid + "/meta.json")
    origin = {"source": source} if source is not None else {}
    store.publish_json_once(jid + "/cancel.json", {"mode": "graceful", "requested_at": time.time(), **origin})
    if force:
        store.publish_json_once(jid + "/cancel.force.json", {"requested_at": time.time(), **origin})
    return _cancellation(read_cancel(store, jid), meta)


class OwnerStop:
    """Live owner's intent survives failure to save its management records."""
    def __init__(self, store, jid, meta):
        self.store, self.jid, self.meta = store, jid, meta
        self.request = None
        self.causes = []
        self.errors = None
        self.pending_intent = self.dirty = False
        self.pending_source = None
        self.next_io = 0.0

    def _merge(self, request):
        if (not isinstance(request, dict) or request.get("mode") not in ("graceful", "escalate")
                or not isinstance(request.get("requested_at"), (int, float))):
            raise ValueError("invalid cancellation record")
        value = {k: request[k] for k in ("mode", "requested_at", "source", "escalation_source") if k in request}
        if self.request is not None:
            old = self.request
            value = dict(old if old["requested_at"] <= value["requested_at"] else value)
            if old["mode"] == "escalate" or request["mode"] == "escalate":
                value["mode"] = "escalate"
                if request.get("escalation_source"):
                    value["escalation_source"] = request["escalation_source"]
        self.request = value
        self._apply()

    def _apply(self):
        if self.request is not None:
            cancellation = _cancellation(self.request, self.meta)
            if self.meta.get("cancel") != cancellation:
                self.meta["cancel"] = cancellation
                self.meta["phase"] = "cancelling"
                self.dirty = True
        if self.causes or self.errors is not None:
            self.meta["execution"]["stop_intent"] = {
                "schema": "phonefarm/job-stop-intent@1",
                "requested_at": self.request["requested_at"], "mode": self.request["mode"],
                "causes": list(self.causes), "record_errors": self.errors}

    def _latch(self, source, force):
        if not self.pending_intent:
            self.pending_source = source
        if source not in self.causes:
            self.causes.append(source)
        request = {"mode": "escalate" if force else "graceful",
                   "requested_at": time.time(), "source": source}
        if force and (self.request is None or self.request["mode"] != "escalate"):
            request["escalation_source"] = source
        self._merge(request)
        self.pending_intent = self.dirty = True

    def failed(self, error):
        now = time.time()
        if self.errors is None:
            self.errors = {"first_at": now, "count": 0}
        self.errors.update(last_at=now, count=self.errors["count"] + 1,
                           errno=getattr(error, "errno", None),
                           message=(type(error).__name__ + ": " + str(error))[:512])
        if self.request is None:
            self._latch("owner_record_error", True)
        self._apply()
        self.dirty = True
        self.next_io = time.monotonic() + 1.0

    def request_cancel(self, store, jid, force=False, source=None):
        self._latch(source or "execution_deadline", force)
        self.flush()

    def poll(self):
        if time.monotonic() < self.next_io:
            return self.request
        try:
            request = read_cancel(self.store, self.jid)
            if request:
                self._merge(request)
        except (OSError, ValueError) as error:
            self.failed(error)
            return self.request
        self.flush()
        return self.request

    def observe_program(self):
        if time.monotonic() < self.next_io:
            return
        try:
            if _program_identity(self.store, self.jid, self.meta):
                self.save()
        except (OSError, ValueError) as error:
            self.failed(error)

    def save(self):
        self.dirty = True
        self.flush()

    def flush(self):
        if not self.dirty or time.monotonic() < self.next_io:
            return
        try:
            if self.pending_intent:
                recorded = request_cancel(self.store, self.jid, force=self.request["mode"] == "escalate",
                                          source=self.pending_source)
                self._merge(recorded)
                self.pending_intent = False
            self._apply()
            self.store.write_json(self.jid + "/meta.json", self.meta)
        except (OSError, ValueError) as error:
            self.failed(error)
        else:
            self.dirty = False
            self.next_io = 0.0

    @property
    def interrupted(self):
        return bool({"owner_record_error", "disk_observation_failed"}.intersection(self.causes))


def _group_completion(pgid, snapshot=None):
    """Read live group members; a dispatch pass can share one lazy ps snapshot."""
    snapshot = {} if snapshot is None else snapshot
    if not snapshot:
        try:
            result = subprocess.run(['ps', '-axo', 'pgid=,stat='], capture_output=True, text=True, check=True)
            members = [line.split() for line in result.stdout.splitlines()]
            snapshot.update(live={int(group) for group, state in members if not state.startswith('Z')}, error=None)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            snapshot.update(live=set(), error=f'{type(exc).__name__}: {exc}')
        snapshot['checked_at'] = time.time()
    error = 'original process group was not recorded' if pgid is None else snapshot['error']
    status = 'unknown' if error else 'present' if pgid in snapshot['live'] else 'absent'
    return {'scope': 'original_process_group', 'status': status, 'pgid': pgid,
            'checked_at': snapshot['checked_at'], 'error': error}


def terminate_group(pgid, grace=1.0):
    """Finish a recorded task group, including children left after its leader exited."""
    if not isinstance(pgid, int) or pgid <= 1:
        return []  # A job that never launched has no process group to stop.
    signals = []
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        signals.append({"name": sig.name, "at": time.time()})
        if sig == signal.SIGTERM:
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                if _group_completion(pgid)['status'] == 'absent':
                    return signals
                time.sleep(0.025)
    return signals


def _program_identity(store, jid, meta, final=False):
    execution = meta["execution"]
    previous = execution.get("program_identity") or {}
    if previous.get("state") in {"reported", "unknown"}:
        return False
    pid = execution.get("child_pid")
    if pid is None:
        value = {"state": "unknown" if final else "pending", "source": "program_self_report",
                 "record": None, "reason": "command did not start" if final else None}
    else:
        value = read_program_report(store, jid, pid, final=final)
    if value == previous:
        return False
    execution["program_identity"] = value
    return True


def _finish(store, jid, meta, outcome, recovery, returncode=None, error=None):
    _program_identity(store, jid, meta, final=True)
    meta.update(state="finished", phase="interrupted" if outcome == "interrupted" else "finished",
                outcome=outcome, recovery=recovery, ended=time.time(),
                exit=None if returncode is None else returncode if returncode >= 0 else 128 - returncode)
    meta["execution"]["returncode"] = returncode
    if error:
        meta["error"] = error
    if returncode is not None:
        # JSON integers are also the legacy plain-integer exitcode format.
        store.write_json(jid + "/exitcode", meta["exit"])
    if "cancel" in meta and not meta["cancel"]["signals"]:
        meta["cancel"]["status"] = "not_applied"
    store.write_json(jid + "/meta.json", meta)


def _worker(job_dir, lock_fd, escalation_delays=(15.0, 15.0), contained_config=None,
            record_owner=None, _store=None):
    """Delay injection is for direct unit calls, never exposed in CLI or environment."""
    os.set_inheritable(lock_fd, False)
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    store = _store if _store is not None else SafeRoot(os.path.dirname(job_dir), json_owner=record_owner)
    jid = os.path.basename(job_dir)
    disk = None
    try:
        # Do not carry an HTTP launcher's ignored signal dispositions into the child.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        meta = store.read_json(jid + "/meta.json")
        spec = store.read_json(jid + "/launch.json")
        meta.update(pid=os.getpid(), state="running", phase="starting")
        meta["execution"].update(child_pid=None, returncode=None,
                                 service_at_launch=spec.get("service_at_launch"),
                                 worker_identity=runtime_snapshot(__file__))
        budget = RunBudget(store, jid, meta, spec)
        disk = RunDiskGuard(store, jid, meta, spec)
        _program_identity(store, jid, meta)
        meta["execution"]["owned_process_group"] = {
            "scope": "original_process_group", "status": "not_started", "pgid": None,
            "checked_at": None, "error": None}
        store.write_json(jid + "/meta.json", meta)
        if spec.get('app_snapshot') is not None:
            from job_apps import capture
            meta['app_snapshot'] = capture(spec['app_snapshot'])
            store.write_json(jid + '/meta.json', meta)
        request = read_cancel(store, jid)
        if request:
            meta["cancel"] = _cancellation(request, meta)
            _finish(store, jid, meta, "cancelled", {"status": "not_needed", "reason": "cancelled before command started"})
            return 0
        if contained_config is not None:
            if requested_policy(spec) != "contained":
                _finish(store, jid, meta, "failed", {"status": "not_needed", "reason": "command did not start"},
                        error="privileged workers only execute the contained policy")
                return 1
            # Administrator-only worker entry. Public admission remains unavailable
            # until a production privilege and cross-UID artifact boundary exists.
            from job_cgroup import run
            return run(store, jid, job_dir, meta, spec, contained_config, escalation_delays, budget, disk)
        try:
            policy = require_policy(spec)
        except ValueError as error:
            _finish(store, jid, meta, "failed", {"status": "not_needed", "reason": "command did not start"},
                    error=f"execution policy unavailable: {error}")
            return 1
        log_fd = _open_file(store, jid + "/log", os.O_WRONLY | os.O_APPEND)
        try:
            try:
                disk.prepare(log_fd)
                child = subprocess.Popen(spec["command"], cwd=spec["cwd"],
                                         env=dict(os.environ, PF_JOB_ID=jid,
                                                  PF_RUNTIME_REPORT=os.path.join(job_dir, "out", ".program-runtime.json")),
                                         stdin=subprocess.DEVNULL, stdout=log_fd, stderr=subprocess.STDOUT,
                                         start_new_session=True, close_fds=True)
                budget.start()
                disk.start()
            except (OSError, ValueError) as e:
                print(f"child could not start: {type(e).__name__}: {e}", flush=True)
                _finish(store, jid, meta, "failed", {"status": "not_needed", "reason": "command did not start"},
                        error=f"{type(e).__name__}: {e}")
                return 1
        finally:
            os.close(log_fd)
        meta["phase"] = "running"
        meta["execution"]["child_pid"] = child.pid
        # Record the backend actually used by this successful Popen call, not the requested capability.
        meta["execution"]["process_management"] = {
            "policy": policy, "backend": "posix_process_group", "completion_scope": "original_process_group",
            "detached_descendants": "unverified"}
        meta["execution"]["owned_process_group"].update(status="pending", pgid=child.pid)
        owner = OwnerStop(store, jid, meta)
        owner.poll()
        owner.save()
        last_signal_at = None
        while True:
            returncode = child.poll()
            if returncode is not None:
                owner.poll()
                group = _group_completion(child.pid)
                cleanup = terminate_group(child.pid) if group["status"] == "present" or owner.request and group["status"] != "absent" else []
                if owner.request:
                    meta["cancel"]["signals"].extend(cleanup)
                elif cleanup:
                    meta["execution"]["cleanup_signals"] = cleanup
                budget.finish()
                disk.finish()
                signals = (meta.get("cancel") or {}).get("signals", [])
                outcome = "interrupted" if owner.interrupted else "cancelled" if signals else "succeeded" if returncode == 0 else "failed"
                escalated = bool(cleanup) or any(s["name"] in ("SIGTERM", "SIGKILL") for s in signals)
                recovery = {"status": "required" if escalated else "not_reported",
                            "reason": "command received TERM/KILL" if escalated else "command did not report device recovery"}
                group = _group_completion(child.pid)
                meta["execution"]["owned_process_group"] = group
                if cleanup and not owner.request:
                    outcome = "interrupted"
                if group["status"] != "absent":
                    outcome = "interrupted"
                    recovery = {"status": "required", "reason":
                                "direct command exited; original process group is " + group["status"]}
                _finish(store, jid, meta, outcome, recovery, returncode)
                return 0
            owner.poll()
            owner.observe_program()
            budget.check(owner.request_cancel)
            disk.check(owner.request_cancel)
            request = owner.request
            if request:
                signals = meta["cancel"]["signals"]
                sig = None
                if not signals:
                    sig = signal.SIGINT
                else:
                    delay = escalation_delays[0] if len(signals) == 1 else escalation_delays[1]
                    if len(signals) < 3 and time.monotonic() - last_signal_at >= delay:
                        sig = signal.SIGTERM if len(signals) == 1 else signal.SIGKILL
                if sig is not None:
                    try:
                        # child is our live Popen, with its own session/process group.
                        os.killpg(child.pid, sig)
                    except ProcessLookupError:
                        continue  # Child exited between poll and signal; reap it next.
                    last_signal_at = time.monotonic()
                    signals.append({"name": sig.name, "at": time.time()})
                    meta["cancel"]["status"] = "signaled"
                    owner.save()
            time.sleep(0.05)
    finally:
        if disk is not None:
            disk.close()
        store.close()
        os.close(lock_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-dir", required=True)
    parser.add_argument("--lock-fd", required=True, type=int)
    parser.add_argument("--contained-config", help="administrator-owned Linux worker configuration; not a node option")
    args = parser.parse_args()
    try:
        return _worker(args.job_dir, args.lock_fd, contained_config=args.contained_config)
    except BaseException:
        # No fabricated result or replay: the service detects a lost flock and
        # reports interrupted/recovery required. Diagnostics never enter child log.
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
