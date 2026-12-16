"""Center-disk relief: plan which current compact datasets to move to cold storage, and check they stay readable.

Read-only. It decides nothing by itself: `plan()` lists candidates (oldest registration first) and
`verify_readable()` proves every manifest file of a version still opens through the normal download path
(center archive first, then the cold `archive_frames` fallback) with the size the manifest declares.
The moves and replica deletions are ordinary admin storage jobs (`/results/<id>/storage/{move,delete}`), driven by
`offload_cold.py`, so every guard of those jobs (shared-file protection, #211 floor, cold-delete preconditions) applies.
"""
import shutil

import dataset_download
from dataset_storage import _is_compact_result_manifest
from node_results import ResultError

GIB = 1 << 30
MARGIN = 1.1  # same 10% margin as the #211 target-space precheck


def plan(storage, *, low_bytes, target_bytes=None, cold_id="cold-500g", replica_id=None, limit=None):
    """Candidates to move to `cold_id` while the center's free space is below `low_bytes`.

    Selection stops once the planned release brings center free space to `target_bytes` (default: `low_bytes`
    plus the planned release's own need, i.e. just back above `low_bytes`), or when cold storage cannot take
    the next one (`free - bytes*1.1 < min_free_bytes`).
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
    data = storage.all_datasets()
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
        why = None
        if c["kind"] != "archive":
            why = "not an archive dataset"
        elif c["superseded"]:
            why = "superseded"
        elif c["status"] != "present":
            why = f"center copy is {c['status']}"
        elif c["exclusive_active_bytes"] <= 0:
            why = "frees nothing (all files shared)"
        elif not _is_compact_result_manifest(rid, storage.results.manifest(rid)):
            why = "not a compact version"
        else:
            mine = {t["id"]: t for t in targets}
            if mine.get(cold_id, {}).get("status") in ("running", "moved", "synced"):
                why = f"already {mine[cold_id]['status']} on {cold_id}"
        if why:
            out["skipped"].append({"result_id": rid, "reason": why})
            continue
        cands.append((storage.results.get(rid)["registered_at"], rid, c, {t["id"]: t for t in targets}))
    cands.sort(key=lambda x: (x[0], x[1]))
    free_after, cold_left = center_free, cold_free
    for registered_at, rid, c, mine in cands:
        if free_after >= goal or (limit is not None and len(out["candidates"]) >= limit):
            break
        need = c["expected_bytes"]  # upper bound of what lands on cold (shared files already there are skipped)
        if cold_left - need * MARGIN < floor:
            out["skipped"].append({"result_id": rid, "reason": "cold storage would fall below its floor"})
            continue
        rep = mine.get(replica_id) if replica_id else None
        out["candidates"].append({
            "result_id": rid, "registered_at": registered_at,
            "release_bytes": c["exclusive_active_bytes"], "cold_bytes_upper": need,
            "replica_copy": bool(rep and rep.get("status") == "synced"),
        })
        free_after += c["exclusive_active_bytes"]
        cold_left -= need
        out["planned_release_bytes"] += c["exclusive_active_bytes"]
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
