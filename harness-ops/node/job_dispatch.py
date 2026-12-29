"""Node-local durable admission and dispatch around independently owned workers."""
from contextlib import contextmanager
import approval_sign
import job_approvals
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import tarfile
import time
import uuid

from job_queue import JobQueue, RequestConflict, blocking_owners, job_priority
from device_scope import scope, lease_problem, lease_holders, same_binding, canonical_resources
from job_policy import require_policy, request_facts
from node_lease import device_access, prepare_receipt_directory
from node_session import recovery_source_out, SessionError
import gray_layers
import job_runtime
import job_apps
import job_budget
import job_capacity
import job_events


ADB_RECORDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "adb-record")


def contained_job(jobs, spec):
    """phonefarm 作业是否交给固定 worker 跑在独立作业用户下: 节点开了 --contained-phonefarm 且装了 worker。"""
    return bool(getattr(jobs, "contained_phonefarm", False) and getattr(jobs, "worker_entry", None)
                and spec.get("bin") == "phonefarm")


def record_adb(env, adb, path):
    """A job's `adb` is first found in tools/adb-record: each call is written to `path` (its device record), then the
    node's real adb runs unchanged. Without a real adb on the job's PATH nothing changes."""
    search = os.pathsep.join(part for part in (env.get("PATH") or "").split(os.pathsep) if os.path.abspath(part or ".") != ADB_RECORDER)
    real = adb if os.path.isabs(adb) and os.access(adb, os.X_OK) else shutil.which(adb, path=search)
    if not real or os.path.dirname(os.path.abspath(real)) == ADB_RECORDER:
        return
    env.update(PF_REAL_ADB=os.path.abspath(real), PF_ADB_RECORD=path, PF_ADB_RECORD_PYTHON=sys.executable,
               PATH=os.pathsep.join(filter(None, [ADB_RECORDER, search])))


def request_fingerprint(spec, body):
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    digest.update(b"\0")
    digest.update(body)
    return digest.hexdigest()


@contextmanager
def file_lock(path, blocking=True):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


class ServiceDraining(Exception):
    """Raised when intake is already draining for a graceful service restart."""
    status = 503
    code = "service_restarting"


class JobDispatch:
    def __init__(self, jobs, max_running, host_capacity=None):
        self.jobs = jobs
        self.max_running = max_running
        self.queue = JobQueue(os.path.join(jobs.dir, ".queue.sqlite3"), default_cpu=max_running,
                              host_capacity=host_capacity)
        self.intake_path = os.path.join(jobs.dir, ".intake.lock")
        self.dispatch_path = os.path.join(jobs.dir, ".dispatcher.lock")
        self.guard = threading.Lock()
        self._intake_cond = threading.Condition()
        self._intake_active = 0
        self._draining = False
        self._launching = False
        self.thread = None
        self._closed = threading.Event()

    def is_launching(self):
        with self.guard:
            return self._launching

    def begin_close(self):
        """Atomically stop starting new launch handoffs and report whether one is already active."""
        with self.guard:
            self._closed.set()
            return self._launching

    def drain_intake(self, timeout=25.0):
        """Stop accepting new local submissions and wait for in-flight `_prepare` calls to commit."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._intake_cond:
            self._draining = True
            while self._intake_active > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._intake_cond.wait(timeout=remaining)
            return True

    @staticmethod
    def request_key(value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
            raise ValueError("request ID must be 1-128 letters, digits, dots, underscores, colons or hyphens")
        return value

    @staticmethod
    def base_meta(row):
        spec, jid = row["spec"], row["job_id"]
        name = spec["bin"]
        return {"id": jid, "bin": name, "argv": spec.get("argv", []), "label": spec.get("label"),
                **({"actor_id": spec["actor_id"]} if "actor_id" in spec else {}),
                **({"research_id": spec["research_id"]} if "research_id" in spec else {}),
                **({"direction_id": spec["direction_id"]} if "direction_id" in spec else {}),
                **({"experiment": dict(spec["experiment"])} if "experiment" in spec else {}),
                **({"gray_layer": dict(spec["gray_layer"])} if "gray_layer" in spec else {}),
                **({"capture_mode": spec["capture_mode"]} if "capture_mode" in spec else {}),
                **({"skill_tags": list(spec["skill_tags"])} if "skill_tags" in spec else {}),
                **request_facts(spec),
                "request_id": row["request_id"], "started": row["submitted_at"],
                "device_access": device_access(spec), "recovery_for": spec.get("recovery_for"),
                "resources": list(row["resources"]),
                **({"device_binding": spec["device_binding"]} if "device_binding" in spec else {}),
                **({"time_budget": dict(spec["time_budget"])} if "time_budget" in spec else {}),
                **({"disk_guard": dict(spec["disk_guard"])} if "disk_guard" in spec else {}),
                **({"host_slots": dict(spec["host_slots"])} if "host_slots" in spec else {}),
                **({"priority": spec["priority"]} if "priority" in spec else {}),
                "state": "running", "phase": "preparing", "execution": {"kind": "supervised-v1",
                    **({"time_budget": job_budget.initial(spec["time_budget"])} if "time_budget" in spec else {}),
                    **({"disk_guard": job_budget.initial_disk_guard(spec["disk_guard"])} if "disk_guard" in spec else {})},
                "lock_label": None if name == "devlock" else f"job-{jid}",
                "lock_mode": "management" if name == "devlock" else "devlock_run" if name in {"adb", "fetch_apk"} else "internal_or_helper",
                "recovery": {"status": "not_needed", "reason": "command has not started"}}

    def _prepare_lock_path(self, jid):
        return os.path.join(self.jobs.dir, f".prepare-{jid}.lock")

    def _acquire_prepare_lock(self, jid):
        fd = os.open(self._prepare_lock_path(jid), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _release_prepare_lock(self, jid, fd, *, unlink=False):
        try:
            if unlink:
                try:
                    os.unlink(self._prepare_lock_path(jid))
                except OSError:
                    pass
        finally:
            os.close(fd)

    def submit(self, spec, body, request_id, *, job_id=None, admit=None):
        key = self.request_key(uuid.uuid4().hex if request_id is None else request_id)
        with self._intake_cond:
            if self._draining:
                raise ServiceDraining("node service is restarting; retry with the same request_id")
            self._intake_active += 1
        prep_fd = None
        jid = None
        try:
            with file_lock(self.intake_path):
                prior = self.queue.by_request(key)
                if prior and prior["spec"].get("device_binding") and same_binding(
                        prior["spec"]["device_binding"], spec.get("device_binding")):
                    # Replay hashes the original metadata; retiring lock fields
                    # must not turn an unchanged saved request into new content.
                    saved = prior["spec"]["device_binding"]
                    resources = spec["resources"]
                    if canonical_resources(resources, saved) == prior["resources"]:
                        resources = prior["spec"]["resources"]
                    spec = {**spec, "device_binding": saved, "resources": resources}
                if prior and gray_layers.same_frozen_spec(
                        prior["spec"].get("gray_layer"),
                        spec.get("gray_layer"),
                        store=getattr(self.jobs, "gray_layers", None),
                        jobs=self.jobs,
                        jid=prior["job_id"]):
                    # Replay hashes the original metadata; a legacy 6-field GLES record
                    # stored before the api field existed must still match on retry.
                    spec = {**spec, "gray_layer": prior["spec"]["gray_layer"]}
                fingerprint = request_fingerprint(spec, body)
                if admit is not None and not prior:
                    admit()
                if spec.get("recovery_for") and not prior:
                    parent = self.queue.get(spec["recovery_for"])
                    if not parent or parent["state"] not in {"blocked", "done"}:
                        raise RequestConflict("recovery_for must name a finished job")
                row, created = self.queue.reserve(key, fingerprint, spec, spec["resources"], job_id=job_id)
                jid = row["job_id"]
                if created:
                    # Acquire the per-job prepare lock before releasing node-wide intake.lock so
                    # tick() can distinguish live concurrent _prepare() calls from crashed orphans
                    # without blocking other devices' submissions during slow network fetches.
                    try:
                        prep_fd = self._acquire_prepare_lock(jid)
                    except OSError as error:
                        self.finish_unstarted(row, "failed", f"input preparation failed: {error}", input_preparation_expected=True)
                        created = False
            if created:
                transitioned = False
                try:
                    self.jobs._prepare(row, body)
                    ready = self.queue.ready(jid)
                    if ready["state"] == "done":
                        self.finish_unstarted(row, "cancelled", "cancelled before execution")
                    transitioned = True
                except (OSError, ValueError, tarfile.TarError) as error:
                    self.finish_unstarted(row, "failed", f"input preparation failed: {error}", input_preparation_expected=True)
                    transitioned = True
                finally:
                    self._release_prepare_lock(jid, prep_fd, unlink=transitioned)
                    prep_fd = None
            with self._intake_cond:
                draining = self._draining
            if not draining:
                self.start()
            return self.jobs.status(jid)
        finally:
            if prep_fd is not None and jid is not None:
                self._release_prepare_lock(jid, prep_fd, unlink=False)
            with self._intake_cond:
                self._intake_active -= 1
                if self._intake_active == 0:
                    self._intake_cond.notify_all()

    @staticmethod
    def unstarted_meta(row, fact):
        meta = JobDispatch.base_meta(row)
        if fact.get("input_preparation_expected"):
            meta["input_preparation_expected"] = True
        meta.update(state="finished", phase="finished", outcome=fact["outcome"], exit=None,
                    ended=fact["at"], note=fact["note"],
                    recovery={"status": "not_needed", "reason": "command was not started"})
        meta["execution"].update(worker_alive=False, child_pid=None, returncode=None,
                                 owned_process_group={"scope": "original_process_group", "status": "not_started",
                                                      "pgid": None, "checked_at": None, "error": None})
        meta["controls"] = {"cancel_supported": False, "force_supported": False, "reason": "job is terminal"}
        if fact["outcome"] == "cancelled":
            meta["cancel"] = {"mode": "graceful", "requested_at": fact["at"], "status": "not_applied", "signals": []}
        return meta

    def finish_unstarted(self, row, outcome, reason, *, input_preparation_expected=False):
        if not input_preparation_expected:
            try:
                input_preparation_expected = self.jobs._read_meta(row["job_id"]).get("input_preparation_expected") is True
            except (OSError, ValueError):
                pass
        row = self.queue.record_unstarted(row["job_id"], outcome, reason,
                                          input_preparation_expected=input_preparation_expected)
        if row["state"] == "done":
            # Cancellation is already authoritative in SQLite; output is optional.
            try:
                self.jobs._read_root.mkdir(row["job_id"])
                self.jobs._write_meta(row["job_id"], self.unstarted_meta(row, {
                    "outcome": "cancelled", "note": "cancelled before execution",
                    "input_preparation_expected": input_preparation_expected,
                    "at": (row.get("state_reason") or {}).get("at", time.time())}))
            except (OSError, ValueError):
                pass
            return
        self.finalize(row)

    def _commit_completion(self, row, observation, error=None):
        execution = observation.get("execution") or {}
        problem = self.jobs.host_execution_problem(row["job_id"], observation)
        release = row.get("host_capacity_release")
        state = ("claimed" if execution.get("worker_alive") is True else
                 "done" if problem is None or release is not None or row["state"] == "done" else "blocked")
        if state == "done" and release is None:
            policy = (execution.get("process_management") or {}).get("policy")
            basis = ("owned_cgroup_completed" if policy == "contained" else
                     "not_started" if execution.get("child_pid") is None else "original_process_group_completed")
            release = {"at": time.time(), "basis": basis}
        reason = error or ({"kind": "execution_unknown", "message": problem} if state == "blocked" else None)
        committed = self.queue.set_state(row["job_id"], state, reason,
                                         host_capacity_release=release, observation=observation)
        if (row["state"] != "done" and state == "done"
                and getattr(self.jobs, "dataset_storage", None) is not None):
            bin_name = row["spec"].get("bin")
            if bin_name == "dataset_compact" and observation.get("outcome") == "succeeded":
                self._schedule_compact_auto_sync(row)
            elif bin_name in ("dataset_storage", "job_offload"):
                self._schedule_storage_post_completion(row, observation)
        return committed

    def _schedule_storage_post_completion(self, row, observation):
        jid = row["job_id"]
        spec = row["spec"]
        bin_name = spec.get("bin")
        outcome = observation.get("outcome")
        argv = spec.get("argv") or []
        mode = None
        for i, val in enumerate(argv):
            if val == "--mode" and i + 1 < len(argv):
                mode = argv[i + 1]
                break
        is_failed_auto_sync = (
            bin_name == "dataset_storage"
            and mode == "sync"
            and spec.get("actor_id") == "auto"
            and outcome != "succeeded"
        )

        def run():
            svc = getattr(self.jobs, "dataset_storage", None)
            if svc is not None:
                try:
                    svc.release_space_reservation(jid)
                    svc.invalidate_space_cache(wait_s=0.3)
                    if not is_failed_auto_sync:
                        svc.retry_deferred_auto_sync()
                except Exception:  # noqa: BLE001
                    pass
            discard_svc = getattr(self.jobs, "job_discard", None)
            if discard_svc is not None and bin_name == "job_offload":
                try:
                    discard_svc.invalidate_unreferenced_cache(trigger_async=True, wait_s=0.3)
                except Exception:  # noqa: BLE001
                    pass

        # Spawn off intake.lock so JobDispatch.submit() inside retry_deferred_auto_sync never deadlocks.
        threading.Thread(target=run, daemon=True, name="dataset-storage-post").start()

    def _schedule_compact_auto_sync(self, row):
        jid = row["job_id"]
        target_rid = None
        try:
            report = self.jobs._read_root.read_json(jid + "/out/compact-report.json")
            if isinstance(report, dict) and isinstance(report.get("target_result_id"), str):
                target_rid = report["target_result_id"]
        except (OSError, ValueError):
            pass
        if not target_rid:
            argv = row["spec"].get("argv") or []
            for i, val in enumerate(argv):
                if val == "--target-result-id" and i + 1 < len(argv):
                    target_rid = argv[i + 1]
                    break
        if not target_rid:
            return

        def run():
            try:
                self.jobs.dataset_storage.maybe_auto_sync(target_rid)
            except Exception:  # noqa: BLE001
                pass

        # Spawn off intake.lock so JobDispatch.submit() inside maybe_auto_sync never deadlocks.
        threading.Thread(target=run, daemon=True, name="dataset-auto-sync").start()

    def block_storage(self, row, stage, error, observation=None):
        row = self.queue.get(row["job_id"])
        reason = {"kind": "durability", "stage": stage,
                  "message": f"{type(error).__name__}: {error}", "at": time.time()}
        unstarted = (row.get("state_reason") or {}).get("unstarted")
        if unstarted:
            reason["unstarted"] = unstarted
            observation = self.unstarted_meta(row, unstarted)
        if observation is None:
            observation = self.base_meta(row)
            alive = job_runtime.runner_alive(self.jobs._read_root, row["job_id"])
            observation["execution"]["worker_alive"] = alive
            if not alive:
                observation.update(state="finished", phase="interrupted", outcome="interrupted", lost=True,
                                   recovery={"status": "required", "reason": "execution record is unavailable"})
        # SQLite failure still propagates; a file sync error is not a reservation.
        self._commit_completion(row, observation, reason)

    def finalize(self, row, groups=None):
        """Caller holds intake; commit a stable candidate, never launch/replay it."""
        row = self.queue.get(row["job_id"])
        if row["state"] == "done" and (row.get("state_reason") or {}).get("kind") != "durability":
            return True
        jid, store = row["job_id"], self.jobs._read_root
        stage, candidate = "candidate", None
        try:
            fact = (row.get("state_reason") or {}).get("unstarted")
            if fact:
                stage = "unstarted"
                store.mkdir(jid)
            with job_runtime.runner_lock(store, jid) as acquired:
                if not acquired:
                    return False
                if fact:
                    self.jobs._write_meta(jid, self.unstarted_meta(row, fact))
                candidate = self.jobs._execution_status(jid, worker_alive=False)
                if candidate["state"] != "finished":
                    return False
                execution = candidate.get("execution") or {}
                prior_observation = None
                contained = (row["spec"].get("execution_policy") == "contained" or
                             (execution.get("process_management") or {}).get("policy") == "contained")
                if (row["state"] != "done" and execution.get("kind") == "supervised-v1" and not contained
                        and self.jobs.host_execution_problem(jid, candidate) is not None):
                    previous = execution.get("owned_process_group") or {}
                    current = job_runtime._group_completion(previous.get("pgid"), groups)
                    if any(current[key] != previous.get(key) for key in ("status", "error")):
                        prior_observation = {**candidate, "execution": {**execution}}
                        execution["owned_process_group"] = current
                if candidate.get("lost") or prior_observation is not None:
                    self.jobs._write_meta(jid, candidate)
                stage = "records"
                store.sync(jid + "/meta.json", directory=False)
                if candidate.get("exit") is not None and not candidate.get("lost"):
                    store.sync(jid + "/exitcode", directory=False)
                for name in ("prepared.json", "input-write-limits.json", "inputs.json", "launch.json", "cancel.json", "cancel.force.json", "queue-release.json"):
                    try:
                        store.sync(jid + "/" + name, directory=False)
                    except FileNotFoundError:
                        pass
                stage = "directories"
                store.sync(jid, directory=True)
                store.sync("", directory=True)
                if prior_observation is not None:
                    # Keep the previous query error in the existing event stream.
                    self.queue.observe(jid, prior_observation)
                self._commit_completion(row, candidate)
                return True
        except (OSError, ValueError) as error:
            self.block_storage(row, stage, error, candidate)
            return False

    def _refresh_host_capacity(self, groups=None):
        groups = {} if groups is None else groups
        for row in self.queue.rows(("blocked",)):
            with file_lock(self.intake_path):
                self.finalize(row, groups)

    def _pending(self):
        return bool(self.queue.rows(("preparing", "queued", "claimed", "blocked")))

    def start(self):
        with self.guard:
            if self._closed.is_set() or self.thread and self.thread.is_alive():
                return
            if not self._pending():
                return
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def close(self, timeout=None):
        """Stop dispatching and finish the current tick before closing storage."""
        with self.guard:
            self._closed.set()
            thread = self.thread
        if thread:
            thread.join(timeout=timeout)
        return thread is None or not thread.is_alive()

    def _run(self):
        try:
            while not self._closed.is_set():
                try:
                    with file_lock(self.dispatch_path, blocking=False) as acquired:
                        if acquired:
                            while not self._closed.is_set() and self._pending():
                                self.tick()
                                self.last_error = None
                                self._closed.wait(0.2)
                    # Release the flock before publishing an idle thread. A submit
                    # racing this check either keeps this loop alive or starts a new one.
                    with self.guard:
                        if self._closed.is_set() or not self._pending():
                            self.thread = None
                            return
                    self._closed.wait(0.2)
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"
                    self._closed.wait(1.0)
        finally:
            with self.guard:
                if self.thread is threading.current_thread():
                    self.thread = None

    def tick(self):
        groups = {}
        self._refresh_host_capacity(groups)
        if self.queue.rows(("preparing",)):
            with file_lock(self.intake_path, blocking=False) as acquired:
                if acquired:
                    for row in self.queue.rows(("preparing",)):
                        jid = row["job_id"]
                        with file_lock(self._prepare_lock_path(jid), blocking=False) as prep_acquired:
                            if prep_acquired:
                                current = self.queue.get(jid)
                                if current and current["state"] == "preparing":
                                    self.finish_unstarted(
                                        current, "failed",
                                        "input preparation was interrupted; submit a new request",
                                    )
                                try:
                                    os.unlink(self._prepare_lock_path(jid))
                                except OSError:
                                    pass
        for row in self.queue.rows(("claimed",)):
            if self._closed.is_set():
                return
            jid = row["job_id"]
            with file_lock(self.intake_path):
                try:
                    with self.jobs._read_root.open_file(jid + "/launch.json"):
                        launched = True
                except FileNotFoundError:
                    launched = False
                except (OSError, ValueError) as error:
                    self.block_storage(row, "launch-record", error)
                    continue
                if not launched:
                    if self._launch(row) is False:
                        return
                current = self.queue.get(jid)
                if current["state"] == "claimed":
                    if not self.finalize(current, groups):
                        self.observe_running(jid)
        lease = self.jobs.leases.snapshot(refresh=True) if any(
            device_access(r["spec"]) == "write" or "device_binding" in r["spec"]
            for r in self.queue.rows(("queued",))) else {}
        while not self._closed.is_set():
            row = self.queue.claim_next(self.max_running, lease_snapshot=lease, admit=lambda r:
                lease_problem(r["spec"], lease, mode="recovery" if device_access(r["spec"]) == "recovery" else "start") is None)
            if row is None:
                break
            if self.launch(row) is False:
                break
        self.record_waiting(lease)

    def record_waiting(self, lease=None):
        """Commit why each still-queued job waits, so the event history says who held it and for how long."""
        rows = self.queue.rows(("preparing", "queued", "claimed", "blocked"))
        queued = [row for row in rows if row["state"] == "queued"]
        if queued:
            lease = lease or self.jobs.leases.snapshot()
            self.queue.note_waiting({row["job_id"]: self.waiting(row, rows, lease) for row in queued})

    def launch(self, row):
        with file_lock(self.intake_path):
            launched = self._launch(row)
            if launched is not False:
                self.observe_running(row["job_id"])
            return launched

    def observe_running(self, jid):
        """Caller holds intake. Terminal evidence is committed only by finalize."""
        row = self.queue.get(jid)
        if row["state"] != "claimed":
            return
        try:
            observation = self.jobs._execution_status(jid)
        except (OSError, ValueError) as error:
            self.block_storage(row, "state-observation", error)
            return
        if observation.get("state") != "finished":
            self.queue.observe(jid, observation)

    def _launch(self, row):
        with self.guard:
            if self._closed.is_set():
                abort = True
            else:
                self._launching = True
                abort = False
        if abort:
            current = self.queue.get(row["job_id"])
            if current and current["state"] == "claimed":
                try:
                    with self.jobs._read_root.open_file(row["job_id"] + "/launch.json"):
                        has_launch = True
                except FileNotFoundError:
                    has_launch = False
                except (OSError, ValueError):
                    has_launch = True
                if not has_launch:
                    self.queue.set_state(row["job_id"], "queued")
            return False
        try:
            return self._launch_locked(row)
        finally:
            with self.guard:
                self._launching = False

    def _launch_locked(self, row):
        row = self.queue.get(row["job_id"])
        if row["state"] != "claimed":
            return
        jid = row["job_id"]
        try:
            policy = require_policy(row["spec"])
        except ValueError as error:
            self.finish_unstarted(row, "failed", f"execution policy unavailable: {error}")
            return
        if contained_job(self.jobs, row["spec"]):
            # 节点决定: phonefarm 作业跑在独立作业用户下(见 node_service --contained-phonefarm)。
            # 要在准备输出目录之前定: contained 要求 out/ 是空的
            policy = "contained"
        spec = row["spec"]
        observation = (self.jobs.leases.snapshot(refresh=True) if
                       device_access(spec) == "write" or "device_binding" in spec else {})
        if lease_problem(spec, observation, mode="recovery" if device_access(spec) == "recovery" else "start") is not None:
            self.queue.set_state(jid, "queued")
            return False
        try:
            prepared = self.jobs._read_root.read_json(jid + "/prepared.json")
            if not isinstance(prepared.get("command"), list) or not prepared["command"] or not isinstance(prepared.get("cwd"), str):
                raise ValueError("invalid prepared command")
            self.jobs.programs.require_session(spec, prepared)
            self.jobs.validate_prepared_scope(row, prepared)
            gl = gray_layers.verify_prepared_for_launch(self.jobs, jid, spec, prepared)
            if policy == "process_group":
                prepare_receipt_directory(self.jobs._read_root, jid)
            recovery_out = recovery_source_out(self.jobs, row)
        except (OSError, ValueError, AttributeError, KeyError, SessionError) as error:
            self.finish_unstarted(row, "failed", f"prepared input is unavailable: {error}")
            return
        try:
            meta = self.jobs._read_meta(jid)
            if policy == "contained":
                meta["execution_policy"] = "contained"
            meta.update(phase="starting", state="running", recovery={"status": "not_reported", "reason": "execution has not reported recovery"})
            meta["execution"].update(launch_deadline=time.time() + 30)
            self.jobs._write_meta(jid, meta)
        except (OSError, ValueError) as error:
            self.finish_unstarted(row, "failed", f"launch preparation failed: {error}")
            return
        env = dict(self.jobs.pf_env if self.jobs.pf_env is not None else os.environ,
                   DEVLOCK_LABEL=f"job-{jid}", PF_JOB_OUT=self.jobs.path(jid, "out"),
                   PF_JOB_IN=self.jobs.path(jid, "in"), PF_JOB_EXITF=self.jobs.path(jid, "exitcode"),
                   PF_JOB_ID=jid, PF_NODE_ID=self.jobs.node_id,
                   PF_JOB_LEASE_DIR=self.jobs.path(jid, "out", "lease-receipts"))
        # 审批由 center 签发: 作业拿到公钥只能验签; 策略以 center 的为准(作业自带的只能收紧)。
        # 本节点签不了名时下发 "unavailable": phonefarm 什么决定都不认(失败关闭), 不退回不签名
        ddir = job_approvals.decision_dir(self.jobs, jid)
        os.makedirs(ddir, mode=0o755, exist_ok=True)
        env.update(PF_APPROVAL_PUBKEY=(job_approvals.SIGNER.public_hex() if job_approvals.SIGNER is not None
                                       else approval_sign.UNAVAILABLE),
                   PF_APPROVAL_DECISION_DIR=ddir, PF_APPROVAL_POLICY=approval_sign.center_policy_json())
        if spec.get("actor_id"):
            env["PF_JOB_ACTOR"] = spec["actor_id"]
        if spec.get("research_id"):
            env["PF_JOB_RESEARCH"] = spec["research_id"]
        if gl is not None:
            gl_api = gl.get("api") or "vulkan"
            env["PF_GRAY_LAYER_SO"] = prepared["gray_layer_path"]
            env["PF_GRAY_LAYER_API"] = gl_api
            if gl_api == "gles":
                env["PF_GLES_LAYER_SO"] = prepared["gray_layer_path"]
            else:
                env.pop("PF_GLES_LAYER_SO", None)
            env["PF_GRAY_LAYER_ID"] = gl["layer_id"]
            env["PF_GRAY_LAYER_COMMIT"] = gl["source_commit"]
            env["PF_GRAY_LAYER_SHA256"] = gl["sha256"]
        else:
            # Strip inherited generic PF_GRAY_LAYER_* (typically pointing at a host
            # Vulkan .so) for GLES commands that did not select a registered GLES layer.
            try:
                cmd_api = gray_layers._extract_command_api(spec.get("bin"), spec.get("argv"))
            except ValueError:
                cmd_api = None
            if cmd_api == "gles":
                for key in ("PF_GRAY_LAYER_SO", "PF_GRAY_LAYER_API", "PF_GRAY_LAYER_ID",
                            "PF_GRAY_LAYER_COMMIT", "PF_GRAY_LAYER_SHA256"):
                    env.pop(key, None)
        execution_scope = scope(spec, observation)
        execution_binding = execution_scope.get("binding", {})
        if execution_binding and not execution_binding.get("legacy_serial"):
            env["PF_JOB_DEVICE_BINDING"] = json.dumps(execution_binding, separators=(",", ":"))
        if spec["bin"] == "experiment":
            # Experiments reach the node's programs through these, not through paths of their own checkout.
            bins = self.jobs.bins
            env["PF_EXPERIMENT_COMMIT"] = spec["experiment"]["commit"]
            for key, name, part in (("PHONEFARM_BIN", "phonefarm", 0), ("PF_ROOT", "phonefarm", 1),
                                    ("GAME_OPT_LOOP_BIN", "game_opt_loop", 0)):
                if name in bins:
                    env[key] = bins[name][part]
            if os.environ.get("ANDROID_NDK_HOME"):
                env.setdefault("ANDROID_NDK_HOME", os.environ["ANDROID_NDK_HOME"])
            env["HG_DATA_ROOT"] = self.jobs.data_root
            env["HG_JOBS_DIR"] = self.jobs.dir
            if self.jobs.dataset_archive is not None:
                env["HG_DATASET_ARCHIVE"] = self.jobs.dataset_archive.path
        if spec["bin"] == "install_secrets":
            # The fixed PF profile omits service credentials and ambient paths.
            env["HG_CONFIG_DIR"] = self.jobs.update_config_dir
        if spec["bin"] == "dataset_compact":
            env["HG_DATA_ROOT"] = self.jobs.data_root
            env["HG_JOBS_DIR"] = self.jobs.dir
            if self.jobs.dataset_archive is not None:
                env["HG_DATASET_ARCHIVE"] = self.jobs.dataset_archive.path
            if getattr(self.jobs, "dataset_storage_config", None):
                env["HG_DATASET_STORAGE_CONFIG"] = self.jobs.dataset_storage_config
            if self.jobs.history_sources:
                env["HG_HISTORY_ROOTS"] = json.dumps(
                    [s["jobs_root"] for s in self.jobs.history_sources if s.get("jobs_root")]
                )
        if spec["bin"] in ("dataset_storage", "job_offload"):
            env["HG_DATA_ROOT"] = self.jobs.data_root
            env["HG_JOBS_DIR"] = self.jobs.dir
            if self.jobs.dataset_archive is not None:
                env["HG_DATASET_ARCHIVE"] = self.jobs.dataset_archive.path
            if getattr(self.jobs, "dataset_storage_config", None):
                env["HG_DATASET_STORAGE_CONFIG"] = self.jobs.dataset_storage_config
            if self.jobs.history_sources:
                env["HG_HISTORY_ROOTS"] = json.dumps(
                    [s["jobs_root"] for s in self.jobs.history_sources if s.get("jobs_root")]
                )
        env.pop("PF_RECOVERY_OUT", None)
        env.pop("PF_CAPTURE_MODE", None)
        env.pop("PF_SKILL_TAGS", None)
        if spec.get("capture_mode"):
            env["PF_CAPTURE_MODE"] = spec["capture_mode"]
        if spec.get("skill_tags"):
            env["PF_SKILL_TAGS"] = ",".join(spec["skill_tags"])
        if execution_binding and not execution_binding.get("legacy_serial"):
            env.pop("DEVLOCK_INSTANCE_ID", None)
        if recovery_out is not None:
            env["PF_RECOVERY_OUT"] = recovery_out
        if "phonefarm" in self.jobs.bins:
            env["PHONEFARM_BIN"] = self.jobs.bins["phonefarm"][0]
        record_adb(env, self.jobs.bins.get("adb", ("adb",))[0], self.jobs.path(jid, "out", ".device-io.jsonl"))
        serials = job_apps.targets(spec, observation)
        app_snapshot = {}
        if serials is not None:
            program, cwd = self.jobs.bins.get('phonefarm', (None, None))
            if program is not None and not os.path.isabs(program) and os.sep in program:
                program = os.path.abspath(os.path.join(cwd, program))
            app_snapshot['app_snapshot'] = {'serials': serials, 'phonefarm': program}
        try:
            proc = job_runtime.launch(self.jobs._read_root, jid, self.jobs.path(jid), prepared["command"], prepared["cwd"],
                                      env=env, execution_policy=policy, **app_snapshot,
                                      **({"privileged_entry": self.jobs.worker_entry} if policy == "contained" else {}),
                                      **({"time_budget": spec["time_budget"]} if "time_budget" in spec else {}),
                                      **({"disk_guard": spec["disk_guard"]} if "disk_guard" in spec else {}),
                                      service_at_launch=getattr(self.jobs, "service_at_launch", None))
        except job_runtime.AlreadyLaunchedError:
            return
        except (OSError, ValueError) as error:
            if not job_runtime.runner_alive(self.jobs._read_root, jid):
                self.finish_unstarted(row, "failed", f"worker could not start: {error}")
            return
        threading.Thread(target=proc.wait, daemon=True).start()

    def waiting(self, row, rows=None, lease=None):
        state = row["state"]
        if state in ("preparing", "blocked"):
            return {"kind": "preparing" if state == "preparing" else "durability" if
                    (row.get("state_reason") or {}).get("kind") == "durability" else "recovery", "blocking_jobs": []}
        if state != "queued":
            return {"kind": None, "blocking_jobs": []}
        rows = rows if rows is not None else self.queue.rows(("preparing", "queued", "claimed", "blocked"))
        owners = [r for r in rows if r["state"] in {"claimed", "blocked"}]
        lease = lease or self.jobs.leases.snapshot()
        declared = scope(row["spec"], lease)
        resources = set(row["resources"])
        blockers = blocking_owners(row, owners, lease)
        collisions = [r["job_id"] for r in blockers if resources.intersection(r["resources"])]
        if collisions:
            return {"kind": "resource", "blocking_jobs": collisions, "scope": declared,
                    "reason": "declared resources overlap an active reservation"}
        scope_collisions = [r["job_id"] for r in blockers]
        if scope_collisions:
            # A global/device scope barrier is not an overlap in user-named
            # resources. Keep that distinction for legacy queue consumers.
            return {"kind": "device_lease", "blocking_jobs": scope_collisions, "scope": declared,
                    "lease_status": lease["status"],
                    "reason": "device scope overlaps an active reservation"}
        problem = lease_problem(row["spec"], lease)
        if problem:
            return {"kind": "device_lease", "blocking_jobs": lease_holders(row["spec"], lease), "lease_status": lease["status"],
                    "scope": declared, "reason": problem}
        running = [r for r in owners if r["state"] == "claimed"]
        if len(running) >= self.max_running:
            return {"kind": "capacity", "reason": "max_running", "blocking_jobs": [r["job_id"] for r in running]}
        capacity = job_capacity.waiting(row["spec"], self.queue.capacity_snapshot(rows), rows)
        if capacity:
            return capacity
        return {"kind": None, "blocking_jobs": []}

    def attach(self, meta, row, rows=None):
        meta.update(job_events.public_fields(row))
        if row:
            meta["resources"] = row["resources"]
            meta["request_id"] = row["request_id"]
            meta["device_access"] = device_access(row["spec"])
            meta["recovery_for"] = row["spec"].get("recovery_for")
            if "device_binding" in row["spec"]:
                meta["device_binding"] = row["spec"]["device_binding"]
            if "priority" in row["spec"]:
                meta["priority"] = row["spec"]["priority"]
            meta["queue"] = {"state": row["state"], "submitted_at": row["submitted_at"],
                             "priority": job_priority(row["spec"]),
                             "resources": row["resources"], "waiting": self.waiting(row, rows),
                             "device_scope": scope(row["spec"]),
                             "host_capacity": job_capacity.job_facts(row),
                             "state_reason": row.get("state_reason"),
                             "recovery_for": row["spec"].get("recovery_for")}
            if row["state"] == "done":
                try:
                    meta["queue"]["release"] = self.jobs._read_root.read_json(row["job_id"] + "/queue-release.json")
                except (OSError, ValueError):
                    pass
        return meta

    def snapshot(self):
        lease = self.jobs.leases.snapshot(refresh=True)
        rows = self.queue.rows(("preparing", "queued", "claimed", "blocked"))
        items = []
        for row in rows:
            state = row["state"]
            phase = self.jobs.status(row["job_id"])["phase"] if state == "claimed" else state
            items.append({"job_id": row["job_id"], "request_id": row["request_id"], "phase": phase,
                          "priority": job_priority(row["spec"]),
                          **job_events.public_fields(row),
                          "recovery_for": row["spec"].get("recovery_for"),
                          "device_scope": scope(row["spec"]),
                          "host_capacity": job_capacity.job_facts(row),
                          "submitted_at": row["submitted_at"], "resources": row["resources"],
                          "waiting": self.waiting(row, rows), "state_reason": row.get("state_reason")})
        return {"schema_version": 1, "max_running": self.max_running, "lease": lease,
                "host_capacity": self.queue.capacity_snapshot(rows),
                "active_count": sum(r["state"] == "claimed" for r in rows),
                "blocked_count": sum(r["state"] == "blocked" for r in rows),
                "queued_count": sum(r["state"] in ("preparing", "queued") for r in rows),
                "dispatcher_error": getattr(self, "last_error", None), "items": items}
