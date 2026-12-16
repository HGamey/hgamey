"""Center-disk relief: plan which current compact datasets to move to cold storage, and check they stay readable.

Read-only. It decides nothing by itself: `plan()` lists candidates (oldest registration first) and
`verify_readable()` proves every manifest file of a version still opens through the normal download path
(center archive first, then the cold `archive_frames` fallback) with the size the manifest declares.
The moves and replica deletions are ordinary admin storage jobs (`/results/<id>/storage/{move,delete}`), driven by
`offload_cold.py`, so every guard of those jobs (shared-file protection, #211 floor, cold-delete preconditions) applies.
"""
import shutil
import threading

import dataset_download
from dataset_storage import _is_compact_result_manifest
from node_results import ResultError

GIB = 1 << 30
MARGIN = 1.1  # same 10% margin as the #211 target-space precheck


DEFAULT_MIN_RELEASE_RATIO = 0.5  # never copy >2x to cold compared to what moving truly frees on center


def _fmt_gib(n):
    return f"{n / GIB:.1f} GiB"


def _pin_parts(est):
    parts = []
    blocking = est.get("blocking_datasets") or []
    if blocking:
        more = f" +{len(blocking) - 3}" if len(blocking) > 3 else ""
        parts.append(f"{_fmt_gib(est['protected_bytes'])} shared with un-moved {', '.join(blocking[:3])}{more}")
    if est.get("pinned_hardlink_bytes", 0) > 0:
        parts.append(
            f"{est['pinned_hardlink_files']} files / {_fmt_gib(est['pinned_hardlink_bytes'])} "
            f"pinned by other center hardlinks"
        )
    return parts


def plan(storage, *, low_bytes, target_bytes=None, cold_id="cold-500g", replica_id=None, limit=None,
         refresh=False, min_release_ratio=DEFAULT_MIN_RELEASE_RATIO):
    """Candidates to move to `cold_id` while the center's free space is below `low_bytes`.

    Selection stops once the planned release brings center free space to `target_bytes` (default: `low_bytes`
    plus the planned release's own need, i.e. just back above `low_bytes`), or when cold storage cannot take
    the next one (`free - bytes*1.1 < min_free_bytes`).

    `release_bytes` only counts bytes that moving to `cold_id` will TRULY free on center disk: files
    protected by any other un-moved registered dataset (including superseded versions) or pinned by
    external hardlinks (`st_nlink > own_links`, e.g. legacy `datasets/` trees) are excluded.
    """
    center_free = shutil.disk_usage(storage.jobs.dir).free
    cold = storage._by_id.get(cold_id)
    if cold is None or cold["kind"] != "directory" or cold["layout"] != "archive_frames" or "move" not in cold["modes"]:
        raise ResultError(409, "offload_target_invalid", f"{cold_id} is not a movable archive_frames cold target")
    space = storage.probe_space(cold, fresh=True)
    if not space.get("ok"):
        raise ResultError(409, "offload_target_space_unknown", f"cannot read free space of {cold_id}: {space.get('error')}")
    cold_free, floor = space["free_bytes"], cold["min_free_bytes"]
    goal = target_bytes if target_bytes is not None else low_bytes
    out = {"center_free_bytes": center_free, "low_bytes": low_bytes, "goal_free_bytes": goal,
           "cold_free_bytes": cold_free, "cold_min_free_bytes": floor, "triggered": center_free < low_bytes,
           "candidates": [], "skipped": [], "planned_release_bytes": 0, "planned_cold_bytes": 0}
    if not out["triggered"]:
        return out
    data = storage.all_datasets(refresh=refresh)
    estimates = storage.estimate_move_release(cold_id, refresh=False)
    center = data["center_by_result"]
    rows = []
    for rid, targets in data["items"].items():
        rows.append((rid, targets))
    for rid in center:
        if rid not in data["items"]:
            rows.append((rid, []))
    cands = []
    for rid, targets in rows:
        c = center[rid]
        est = estimates.get(rid)
        why = None
        extra_skip = {}
        if c["kind"] != "archive":
            why = "not an archive dataset"
        elif c["superseded"]:
            why = "superseded"
        elif c["status"] != "present":
            why = f"center copy is {c['status']}"
        elif not _is_compact_result_manifest(rid, storage.results.manifest(rid)):
            why = "not a compact version"
        else:
            mine = {t["id"]: t for t in targets}
            if mine.get(cold_id, {}).get("status") in ("running", "moved", "synced"):
                why = f"already {mine[cold_id]['status']} on {cold_id}"
            elif est is None or est["release_bytes"] <= 0:
                parts = _pin_parts(est or {})
                why = f"frees nothing ({'; '.join(parts)})" if parts else "frees nothing (all files shared)"
                if est is not None:
                    extra_skip = {
                        "release_bytes": 0,
                        "cold_bytes_upper": est["cold_write_upper_bytes"],
                        "protected_bytes": est["protected_bytes"],
                        "pinned_hardlink_bytes": est["pinned_hardlink_bytes"],
                        "blocking_datasets": est["blocking_datasets"],
                    }
            elif (
                est["cold_write_upper_bytes"] > 0
                and min_release_ratio > 0
                and est["release_bytes"] < est["cold_write_upper_bytes"] * min_release_ratio
            ):
                parts = _pin_parts(est)
                detail = f"; {'; '.join(parts)}" if parts else ""
                why = (
                    f"low center release ({_fmt_gib(est['release_bytes'])} freed vs "
                    f"{_fmt_gib(est['cold_write_upper_bytes'])} cold write{detail})"
                )
                extra_skip = {
                    "release_bytes": est["release_bytes"],
                    "cold_bytes_upper": est["cold_write_upper_bytes"],
                    "protected_bytes": est["protected_bytes"],
                    "pinned_hardlink_bytes": est["pinned_hardlink_bytes"],
                    "blocking_datasets": est["blocking_datasets"],
                }
        if why:
            out["skipped"].append({"result_id": rid, "reason": why, **extra_skip})
            continue
        cands.append((storage.results.get(rid)["registered_at"], rid, c, est, {t["id"]: t for t in targets}))
    cands.sort(key=lambda x: (x[0], x[1]))
    free_after, cold_left = center_free, cold_free
    for registered_at, rid, c, est, mine in cands:
        if free_after >= goal or (limit is not None and len(out["candidates"]) >= limit):
            break
        release_bytes = est["release_bytes"]
        need = est["cold_write_upper_bytes"]
        if cold_left - need * MARGIN < floor:
            out["skipped"].append({"result_id": rid, "reason": "cold storage would fall below its floor",
                                   "release_bytes": release_bytes, "cold_bytes_upper": need})
            continue
        rep = mine.get(replica_id) if replica_id else None
        out["candidates"].append({
            "result_id": rid, "registered_at": registered_at,
            "release_bytes": release_bytes, "cold_bytes_upper": need,
            "replica_copy": bool(rep and rep.get("status") == "synced"),
            "protected_bytes": est["protected_bytes"],
            "pinned_hardlink_bytes": est["pinned_hardlink_bytes"],
            "blocking_datasets": est["blocking_datasets"],
        })
        free_after += release_bytes
        cold_left -= need
        out["planned_release_bytes"] += release_bytes
        out["planned_cold_bytes"] += need
    out["center_free_after_bytes"] = free_after
    return out


def verify_readable(storage, rid):
    """Open every manifest file through the download path and check its declared size. Reads no content."""
    ds = dataset_download.Dataset(storage.results, rid)
    checked = missing = 0
    problems = []
    for name, (_entry, files) in ds.frames.items():
        for f in files:
            try:
                ds.open(f).close()
                checked += 1
            except (OSError, ResultError) as exc:
                missing += 1
                if len(problems) < 20:
                    problems.append({"frame": name, "file": f["file"], "error": str(exc)[:200]})
    return {"result_id": rid, "ok": missing == 0, "files_checked": checked, "files_failed": missing, "problems": problems}


ACTOR = "auto-offload"
RETRY_AFTER_S = 6 * 3600


class AutoOffload:
    """Policy loop: keep the center disk above a low-water mark by moving the oldest compact datasets to cold storage.

    Stateless apart from a failure back-off, so a center restart loses nothing: each tick looks at the disks and the
    storage records again. One storage job at a time. Steps per tick, first that applies:
      1. a storage job is running -> wait;
      2. a version is moved to cold, still has a replica copy, and reads back whole through the download path
         -> delete the replica copy (ordinary guarded `delete` job);
      3. the center is below `low_bytes` -> move the oldest planned candidate (ordinary guarded `move` job).
    """

    def __init__(self, storage, *, low_bytes, target_bytes=None, cold_id="cold-500g", replica_id="office-win",
                 clock=None):
        self.storage, self.low, self.cold_id, self.replica_id = storage, low_bytes, cold_id, replica_id
        self.target = target_bytes if target_bytes is not None else low_bytes + (20 << 30)
        self._failed = {}
        self._clock = clock or __import__("time").time

    def _backed_off(self, key):
        return self._clock() - self._failed.get(key, -RETRY_AFTER_S) < RETRY_AFTER_S

    def _active(self):
        queue = self.storage.jobs.dispatch.queue
        with queue._transaction() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw in rows:
            row = queue._row(raw)
            if row["state"] in ("preparing", "queued", "claimed", "blocked") and row["spec"].get("bin") == "dataset_storage":
                return row["job_id"]
        return None

    def tick(self):
        s = self.storage
        busy = self._active()
        if busy:
            return {"action": "busy", "job_id": busy}
        if shutil.disk_usage(s.jobs.dir).free >= self.low and not getattr(self, "cleanup_pending", True):
            return {"action": "idle"}
        data = s.all_datasets()
        for rid, targets in sorted(data["items"].items()):
            mine = {t["id"]: t for t in targets}
            cold, rep = mine.get(self.cold_id), mine.get(self.replica_id)
            if not (cold and rep and cold["status"] == "moved" and cold["verified"] and rep["status"] == "synced"):
                continue
            if self._backed_off(("delete", rid)):
                continue
            try:
                if not verify_readable(s, rid)["ok"]:
                    raise ResultError(409, "offload_not_readable", f"{rid} is not whole on cold storage")
                s.start(rid, self.replica_id, "delete", confirm_result_id=rid, actor=ACTOR)
                self._failed[("delete", rid)] = self._clock()   # a delete job that later fails is not re-sent every tick
                return {"action": "delete_replica", "result_id": rid}
            except (ResultError, OSError, ValueError) as exc:
                self._failed[("delete", rid)] = self._clock()
                return {"action": "error", "step": "delete_replica", "result_id": rid, "error": str(exc)[:200]}
        self.cleanup_pending = False
        if shutil.disk_usage(s.jobs.dir).free >= self.low:
            return {"action": "idle"}
        try:
            plan_ = plan(s, low_bytes=self.low, target_bytes=self.target, cold_id=self.cold_id,
                         replica_id=self.replica_id, limit=len(data["items"]) or None)
        except ResultError as exc:
            return {"action": "error", "step": "plan", "error": str(exc)[:200]}
        for cand in plan_["candidates"]:
            rid = cand["result_id"]
            if self._backed_off(("move", rid)):
                continue
            try:
                s.start(rid, self.cold_id, "move", confirm_result_id=rid, actor=ACTOR)
                self._failed[("move", rid)] = self._clock()   # a move that ends failed is not retried for hours
                self.cleanup_pending = True
                return {"action": "move", "result_id": rid, "release_bytes": cand["release_bytes"]}
            except (ResultError, OSError, ValueError) as exc:
                self._failed[("move", rid)] = self._clock()
                return {"action": "error", "step": "move", "result_id": rid, "error": str(exc)[:200]}
        return {"action": "nothing_to_move", "skipped": len(plan_["skipped"])}


def run_forever(policy, interval_s, log, stop):
    """Drive `policy.tick()` until `stop` is set; a tick that raises is logged and the loop carries on."""
    while not stop.wait(interval_s):
        try:
            result = policy.tick()
            if result["action"] not in ("idle", "busy"):
                log(f"auto-offload: {result}")
        except Exception as exc:  # noqa: BLE001 - a policy bug must never take the center service down
            log(f"auto-offload: tick failed: {exc!r}")


def start_thread(storage, *, low_gib, interval_s, log, cold_id="cold-500g", replica_id="office-win"):
    policy = AutoOffload(storage, low_bytes=low_gib << 30, cold_id=cold_id, replica_id=replica_id)
    stop = threading.Event()
    thread = threading.Thread(target=run_forever, args=(policy, interval_s, log, stop), daemon=True, name="auto-offload")
    thread.start()
    return policy, stop
