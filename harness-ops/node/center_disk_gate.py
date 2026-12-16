"""Admission gate: refuse new data-producing jobs while the center disk is nearly full.

A full center disk corrupts running jobs and platform databases. The worst case should be that collection pauses.
Jobs that free or move space (dataset_storage, job_offload) and small control jobs are never refused.
"""
import os
import shutil

EXEMPT_BINS = {"dataset_storage", "job_offload", "phone_tethering", "adb", "fetch_apk"}


class CenterDiskLow(ValueError):
    status = 507

    def __init__(self, free, floor, path):
        gib = lambda n: f"{n / (1 << 30):.1f} GiB"
        super().__init__(f"center disk has {gib(free)} free, below the {gib(floor)} admission floor; "
                         "new collection and compaction jobs are paused until space is freed")
        self.payload = {"code": "center_disk_low", "error": str(self), "free_bytes": free, "floor_bytes": floor}


def check(spec, floor_bytes, paths):
    """Raise CenterDiskLow if any of `paths` has less than `floor_bytes` available to a non-exempt job."""
    if not floor_bytes or spec.get("bin") in EXEMPT_BINS:
        return
    for path in paths:
        if path and os.path.isdir(path):
            free = shutil.disk_usage(path).free
            if free < floor_bytes:
                raise CenterDiskLow(free, floor_bytes, path)
