"""Host-only node identity and generic job/output discovery. No device probing."""
import base64
import copy
import hashlib
import json
import math
import os
import platform
import re
import socket
import stat
import subprocess
import time
import uuid
import job_input_archive
from artifact_io import open_child, relative_path, EXPORT_LIMITS
from game_assets import ASSET_WRITE_LIMITS
from job_policy import process_policies
from runtime_identity import read_build_info, runtime_snapshot


IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".svg")
IMAGE_SCAN_ENTRIES = 4000
IMAGE_SCAN_DEPTH = 16


def image_inventory(read_root, jid, limit=120, max_bytes=64 << 20):
    """One job's image artifacts, newest first, each hashed so the task page can group byte-identical
    screenshots. Bounded by entry count, depth and total hashed bytes; `truncated` says what was left out."""
    found, scanned = [], 0

    def scan(dir_fd, prefix, depth):
        nonlocal scanned
        if depth > IMAGE_SCAN_DEPTH or scanned >= IMAGE_SCAN_ENTRIES:
            return
        for name in sorted(os.listdir(dir_fd)):
            scanned += 1
            try:
                child = open_child(dir_fd, name)   # links and special files are simply not artifacts
            except (ValueError, OSError):
                continue
            try:
                st = os.fstat(child)
                if stat.S_ISDIR(st.st_mode):
                    scan(child, prefix + "/" + name, depth + 1)
                elif stat.S_ISREG(st.st_mode) and name.lower().endswith(IMAGE_SUFFIXES):
                    found.append({"path": (prefix + "/" + name).lstrip("/"),
                                  "bytes": st.st_size, "mtime": st.st_mtime})
            finally:
                os.close(child)
    out_fd = read_root.open_fd(jid + "/out", directory=True)
    try:
        scan(out_fd, "", 0)
    finally:
        os.close(out_fd)
    found.sort(key=lambda image: (-image["mtime"], image["path"]))
    total, hashed = len(found), 0
    images = []
    for image in found[:limit]:
        if hashed + image["bytes"] > max_bytes:
            break
        with read_root.open_file(jid + "/out/" + image["path"]) as stream:
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
            image["sha256"] = digest.hexdigest()
        hashed += image["bytes"]
        images.append(image)
    return {"schema_version": 1, "job_id": jid, "images": images,
            "total_images": total, "truncated": len(images) < total}


def page_size(query, default=50):
    n = int(query.get("limit", [str(default)])[0])
    if not 1 <= n <= 200:
        raise ValueError("limit must be between 1 and 200")
    return n


def encode_cursor(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def decode_cursor(value):
    try:
        if len(value) > 2048:
            raise ValueError
        return json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
    except (ValueError, UnicodeError):
        raise ValueError("invalid cursor") from None


def artifact_page(read_root, jid, query, cursor_scope=(), area="out"):
    """Read one safe directory of a job's outputs (or, with area="in", of its inputs); optional scope binds historical
    cursors."""
    rel = relative_path(query.get("path", [""])[0])
    limit = page_size(query, 100)
    prefix = [*cursor_scope, jid, rel, *([area] if area != "out" else [])]
    after = ""
    if query.get("cursor"):
        cursor = decode_cursor(query["cursor"][0])
        if not (isinstance(cursor, list) and len(cursor) == len(prefix) + 1
                and cursor[:-1] == prefix and isinstance(cursor[-1], str)):
            raise ValueError("cursor must belong to this artifact directory")
        after = cursor[-1]
    target = jid + "/" + area + ("/" + rel if rel else "")
    directory = read_root.open_fd(target, directory=True)
    entries = []
    try:
        names = sorted(name for name in os.listdir(directory) if name > after)
        for name in names[:limit]:
            item = {"name": name, "path": os.path.join(rel, name)}
            try:
                st = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    item.update(kind="unavailable", reason="links and special files are not downloadable")
                else:
                    item.update(kind="directory" if stat.S_ISDIR(st.st_mode) else "file",
                                size=st.st_size, modified=st.st_mtime)
            except OSError:
                item.update(kind="unavailable", reason="artifact changed or is unreadable")
            entries.append(item)
    finally:
        os.close(directory)
    cursor = encode_cursor([*prefix, entries[-1]["name"]]) if len(names) > limit else None
    return {"schema_version": 1, "job": jid, "path": rel, "items": entries, "next_cursor": cursor}



class NodeRead:
    def __init__(self, jobs, data_root, source_dir):
        self.jobs = jobs
        self.started = time.time()
        self.data_root = os.path.abspath(data_root)
        self.node_id = jobs.node_id
        self.service = {"revision": None, "dirty": None,
                        "source_kind": "startup_checkout_observation",
                        "instance_id": uuid.uuid4().hex, "observed_at": self.started,
                        "runtime": runtime_snapshot(os.path.join(os.path.dirname(__file__), "node_service.py"))}
        try:
            self.service["revision"] = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=source_dir, stderr=subprocess.DEVNULL, timeout=3).decode().strip()
            self.service["dirty"] = bool(subprocess.check_output(
                ["git", "status", "--porcelain", "--untracked-files=no"], cwd=source_dir,
                stderr=subprocess.DEVNULL, timeout=3).strip())
        except (OSError, subprocess.SubprocessError):
            # A deployed release is a plain tree; deploy.py names its commit in runtime-build.json.
            declared = read_build_info(source_dir)
            if declared is not None:
                self.service.update(revision=declared["revision"], dirty=declared["dirty"],
                                    source_kind="installation_declaration")
        jobs.service_at_launch = {"node_id": self.node_id, "service": copy.deepcopy(self.service)}

    def refresh_runtime(self):
        """Explicit host observation; never replace this service's startup facts."""
        self.jobs.programs.refresh()
        return self.identity()

    def _program_observations(self):
        return self.jobs.programs.snapshot()

    def identity(self):
        value = {"schema_version": 1, "node_id": self.node_id,
                "host": {"hostname": socket.gethostname(), "platform": platform.system()},
                "service": copy.deepcopy(self.service), "started_at": self.started,
                "storage": {"jobs_root": os.path.abspath(self.jobs.dir), "data_root": self.data_root,
                            "export_cache": self.jobs.export_cache.public()},
                "execution": {"bins": sorted(self.jobs.bins), "max_running": self.jobs.dispatch.max_running,
                              "process_policies": process_policies(), "programs": self._program_observations(),
                              "host_capacity": self.jobs.dispatch.queue.capacity(),
                              "input_limits": dict(job_input_archive.POLICY),
                              "require_device_binding": bool(getattr(self.jobs, "require_device_binding", False)),
                              "experiments": ({"url": self.jobs.experiment_url} if "experiment" in self.jobs.bins else None),
                              "export_limits": dict(EXPORT_LIMITS),
                              "asset_write_limits": dict(ASSET_WRITE_LIMITS)},
                "target_binding": {"header": "X-Expected-Node-ID", "query": "expected_node_id",
                                   "unbound_legacy_requests": "accepted_without_target_guarantee"},
                "capabilities": ["node.target-v1", "node.doctor-v1", "node.runtime-v1", "node.protocol-compat-v1", "devices.registry-v1", "devices.lanes-v1", "results.index-v1", "results.compare-v1", "results.cross-compare-v1", "research.state-v1", "research.watch-v1", "research.criteria-v1", "research.evaluation-v1", "fleet.read", "fleet.cached-v1", "fleet.directory-v1", "games.prepare-v1", "games.upload-v1", "games.write-limits-v1",
                                 "jobs.routing-v1", "jobs.list", "jobs.read", "jobs.artifacts", "jobs.download.range", "jobs.history-read-v1",
                                 "jobs.cancel", "jobs.supervised-v1", "jobs.idempotency-v1", "jobs.queue-v1", "jobs.priority-v1", "jobs.durability-v1",
                                 "jobs.execution-policy-v1", "jobs.inputs-v1", "jobs.input-limits-v1", "jobs.directory-tar-v1", "jobs.export-limits-v1", "jobs.export-cache-root-v1", "jobs.export-cache-cleanup-v1", "jobs.time-budget-v1", "jobs.disk-guard-v1", "jobs.host-capacity-v1", "jobs.state-events-v1", "jobs.research-link-v1",
                                 "leases.read-v1", "jobs.recovery-v1", "jobs.leases-v1", "jobs.session-control-v1",
                                 "jobs.session-recovery-v1", "jobs.session-recovery-chain-v1"] +
                                (["jobs.execution-reconcile-v1"] if self.jobs.worker_entry else []) +
                                (["jobs.require-device-binding-v1"] if getattr(self.jobs, "require_device_binding", False) else []) +
                                (["jobs.experiment-v1"] if "experiment" in self.jobs.bins else []) +
                                (["games.device-lanes-v1"] if getattr(self.jobs, "deployments", None)
                                 and self.jobs.deployments.device_binding_available else []) +
                                (["games.deploy-v1"] if getattr(self.jobs, "deployments", None)
                                 and self.jobs.deployments.support["available"] else []) +
                                (["games.install-v1"] if getattr(self.jobs, "deployments", None)
                                 and self.jobs.deployments.installation_support["available"] else []) +
                                (["games.initialize-v1"] if getattr(self.jobs, "deployments", None)
                                 and self.jobs.deployments.initialization_support["available"] else []) +
                                (["games.scene-v1"] if getattr(self.jobs, "deployments", None)
                                 and self.jobs.deployments.scene_support["available"] else []),
                "devices": {"status": "not_probed", "reason": "node identity does not probe phones"}}
        value['role'] = 'executor' if self.jobs.connection else 'center'
        if self.jobs.connection:
            try:
                with open(os.path.join(self.data_root, '_node', 'update.json')) as source:
                    value['updates'] = json.load(source)
            except FileNotFoundError:
                value['updates'] = {'enabled': False, 'status': 'not_installed'}
            value['updates']['current_revision'] = self.service['revision']
        else:
            value['updates'] = {'recommended_revision': self.service['revision']}
        if self.jobs.connection:
            value['center'] = {key: self.jobs.connection[key] for key in ('url', 'center_id')}
            value['capabilities'] = [cap for cap in value['capabilities']
                if not cap.startswith(('research.', 'results.')) and cap not in {
                    'fleet.directory-v1', 'jobs.routing-v1', 'games.prepare-v1', 'games.upload-v1', 'games.write-limits-v1'}]
        elif getattr(self.jobs, 'directory', None) is not None:
            for entry in self.jobs.directory.list():
                capabilities = ((entry.get('snapshot') or {}).get('identity') or {}).get('capabilities', [])
                for cap in capabilities:
                    if cap in {'games.deploy-v1', 'games.install-v1', 'games.initialize-v1', 'games.scene-v1', 'games.device-lanes-v1'}:
                        if cap not in value['capabilities']:
                            value['capabilities'].append(cap)
        return value

    def _disk_only_job_ids(self, queue, targets_store):
        """Return any legacy/unindexed job directory IDs on disk absent from SQLite (cached by dir mtime)."""
        try:
            st = os.stat(self.jobs.dir)
            stamp = (st.st_mtime_ns, st.st_nlink)
        except OSError:
            return ()
        cached = getattr(self, "_disk_only_cache", None)
        if cached and cached[0] == stamp:
            return cached[1]
        try:
            disk_ids = {jid for jid in os.listdir(self.jobs.dir) if re.fullmatch(r"[0-9a-f]{12}", jid)}
        except OSError:
            return ()
        indexed = queue.job_id_set() | targets_store.job_id_set()
        extras = tuple(sorted(disk_ids - indexed))
        self._disk_only_cache = (stamp, extras)
        return extras

    def list_jobs(self, query):
        limit = page_size(query)
        search = query.get("query", [""])[0].casefold()
        state = query.get("state", [""])[0]
        if state not in ("", "running", "finished", "lost", "preparing", "queued", "blocked"):
            raise ValueError("state must be running, finished, lost, preparing, queued or blocked")
        research = query.get("research", [""])[0]
        if research and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", research):
            raise ValueError("research must be a research id")
        outcome = query.get("outcome", [""])[0]
        if outcome and outcome not in ("succeeded", "failed", "cancelled", "interrupted", "unknown"):
            raise ValueError("outcome must be succeeded, failed, cancelled, interrupted or unknown")
        scope = [search, state, outcome] + ([research] if research else [])
        after = None
        if query.get("cursor"):
            cursor = decode_cursor(query["cursor"][0])
            if not (isinstance(cursor, list) and len(cursor) == 2 + len(scope) and
                    isinstance(cursor[0], (int, float)) and math.isfinite(cursor[0]) and
                    isinstance(cursor[1], str) and re.fullmatch(r"[0-9a-f]{12}", cursor[1]) and
                    cursor[2:] == scope):
                raise ValueError("cursor must belong to the same query and state")
            after = tuple(cursor[:2])

        queue = self.jobs.dispatch.queue
        targets_store = self.jobs.center.targets
        # Only active queue rows are needed by _status() for queue position / waiting calculation.
        active_rows = queue.rows(("preparing", "queued", "claimed", "blocked"))
        nodes = None
        entries, warnings = [], []
        seen_ids = set()

        def _evaluate(jid, row, target):
            nonlocal nodes
            if not re.fullmatch(r"[0-9a-f]{12}", jid) or jid in seen_ids:
                return
            seen_ids.add(jid)
            try:
                if target and target['execution_node_id'] != self.node_id and nodes is None:
                    nodes = self.jobs.directory.list()
                meta = self.jobs._status(jid, row, target, rows=active_rows, nodes=nodes)
                started = meta.get("started", 0)
                if not isinstance(started, (int, float)) or not math.isfinite(started):
                    raise ValueError("invalid start time")
                key = (started, jid)
                if after is not None and key >= after:
                    return
                if state == "lost" and not meta.get("lost"):
                    return
                if state == "running" and meta["state"] not in ("running", "preparing", "queued"):
                    return
                if state == "finished" and meta["state"] != "finished":
                    return
                if state in ("preparing", "queued") and meta.get("phase") != state:
                    return
                if state == "blocked" and meta.get("queue", {}).get("state") != "blocked":
                    return
                if research and meta.get("research_id") != research:
                    return
                if outcome and meta.get("outcome") != outcome:
                    return
                if search:
                    haystack = json.dumps({k: meta.get(k) for k in ("id", "bin", "label", "argv")}, ensure_ascii=False).casefold()
                    if search not in haystack:
                        return
                entries.append((key, meta))
            except (OSError, ValueError, KeyError, TypeError):
                warnings.append({"job": jid, "error": "metadata_unavailable"})

        # Map requested `state` filter to local SQLite queue states for direct index pushdown.
        sql_states = None
        if state == "preparing":
            sql_states = ("preparing",)
        elif state == "queued":
            sql_states = ("queued",)
        elif state == "blocked":
            sql_states = ("blocked",)
        elif state == "running":
            sql_states = ("preparing", "queued", "claimed", "blocked")
        elif state == "finished":
            sql_states = ("done",)

        # 1. Evaluate any disk-only unindexed job dirs (typically empty in production; preserves synthetic test fixtures).
        for jid in self._disk_only_job_ids(queue, targets_store):
            _evaluate(jid, None, None)

        # 1b. Always evaluate all non-terminal local and remote rows first so active jobs (even if
        # submitted earliest and started last) are never missed on any page.
        priority_local = [
            row for row in active_rows
            if (sql_states is None or row["state"] in sql_states)
            and (not research or row["spec"].get("research_id") == research)
        ]
        if priority_local:
            p_targets = targets_store.get_many([r["job_id"] for r in priority_local]) if hasattr(targets_store, "get_many") else {}
            for row in priority_local:
                jid = row["job_id"]
                _evaluate(jid, row, p_targets.get(jid))

        if state != "finished" and hasattr(targets_store, "active_rows"):
            priority_remote = [
                rec for rec in targets_store.active_rows(("preparing", "queued", "claimed", "blocked", "unknown"))
                if not research or ((rec.get("request") or {}).get("spec") or {}).get("research_id") == research
            ]
            if priority_remote:
                p_local = queue.get_many([r["id"] for r in priority_remote]) if hasattr(queue, "get_many") else {}
                for rec in priority_remote:
                    jid = rec["id"]
                    if jid not in seen_ids:
                        _evaluate(jid, p_local.get(jid), rec)

        def _row_upper_started(row):
            sa = row.get("started_at")
            if isinstance(sa, (int, float)) and math.isfinite(sa):
                return float(sa)
            vals = [float(row.get("submitted_at") or 0)]
            sc = row.get("status_committed_at")
            if isinstance(sc, (int, float)) and math.isfinite(sc):
                vals.append(float(sc))
            return max(vals)

        def _target_sort_started(rec):
            obs = rec.get("observation")
            if isinstance(obs, dict):
                v = obs.get("started")
                return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else 0.0
            v = rec.get("submitted_at")
            return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else 0.0

        # 2. Stream local SQLite rows (ordered by provable upper bound on `started`) & remote targets
        # (ordered by exact `started`) newest-first in bounded batches until remaining rows on both
        # sides are strictly below the page cutoff.
        batch_size = max(limit * 2 + 20, 80)
        q_offset = 0
        t_offset = 0
        q_done = False
        t_done = False
        q_oldest_upper = float("inf")
        t_oldest_started = float("inf")
        while not (q_done and t_done):
            q_batch = [] if q_done else queue.list_recent(
                batch_size, q_offset, states=sql_states, research=research or None,
                search=search or None, after=after,
            )
            q_offset += len(q_batch)
            if q_batch:
                q_oldest_upper = _row_upper_started(q_batch[-1])
            if len(q_batch) < batch_size:
                q_done = True

            t_batch = [] if t_done else targets_store.list_recent(
                batch_size, t_offset, research=research or None,
                search=search or None, after=after,
            )
            t_offset += len(t_batch)
            if t_batch:
                t_oldest_started = _target_sort_started(t_batch[-1])
            if len(t_batch) < batch_size:
                t_done = True

            t_by_id = {rec["id"]: rec for rec in t_batch}
            q_by_id = {row["job_id"]: row for row in q_batch}
            missing_t = [row["job_id"] for row in q_batch if row["job_id"] not in seen_ids and row["job_id"] not in t_by_id]
            if missing_t and hasattr(targets_store, "get_many"):
                t_by_id.update(targets_store.get_many(missing_t))
            missing_q = [rec["id"] for rec in t_batch if rec["id"] not in seen_ids and rec["id"] not in q_by_id]
            if missing_q and hasattr(queue, "get_many"):
                q_by_id.update(queue.get_many(missing_q))

            for row in q_batch:
                jid = row["job_id"]
                _evaluate(jid, row, t_by_id.get(jid))
            for rec in t_batch:
                jid = rec["id"]
                if jid in seen_ids:
                    continue
                _evaluate(jid, q_by_id.get(jid), rec)

            if len(entries) > limit:
                entries.sort(key=lambda pair: pair[0], reverse=True)
                cutoff_started = entries[limit][0][0]
                if not q_done and q_oldest_upper < cutoff_started:
                    q_done = True
                if not t_done and t_oldest_started < cutoff_started:
                    t_done = True
                if q_done and t_done:
                    break

        # 2b. Small-DB fallback for `search` in case a meta.json field (e.g. label) was mutated after enqueue.
        # Guarded strictly by <=250 total rows so production (20k+ jobs) NEVER degrades to a full scan.
        if search and len(entries) <= limit and hasattr(queue, "count") and queue.count() <= 250:
            fb_q = queue.list_recent(250, 0, states=sql_states, research=research or None)
            fb_t = targets_store.list_recent(250, 0, research=research or None)
            fb_t_map = {rec["id"]: rec for rec in fb_t}
            fb_q_map = {row["job_id"]: row for row in fb_q}
            for row in fb_q:
                jid = row["job_id"]
                if jid not in seen_ids:
                    _evaluate(jid, row, fb_t_map.get(jid))
            for rec in fb_t:
                jid = rec["id"]
                if jid not in seen_ids:
                    _evaluate(jid, fb_q_map.get(jid), rec)

        entries.sort(key=lambda pair: pair[0], reverse=True)
        page = entries[:limit]
        cursor = encode_cursor([*page[-1][0], *scope]) if len(entries) > limit else None
        return {"schema_version": 1, "node_id": self.node_id, "items": [m for _, m in page],
                "next_cursor": cursor, "warnings": warnings[:100], "warning_count": len(warnings)}

    def artifacts(self, jid, query):
        self.jobs.status(jid)
        return self.jobs.center.artifacts.list(jid, query)
