"""Placement of derived directory exports; originals and builder locks stay put."""
from contextlib import contextmanager
import errno
import os
import re
import stat
import threading

from artifact_io import SafeRoot, ExportError, export_lock

CACHE_FILE = re.compile(r"\.outcache-[0-9a-f]{10}\.tar\.gz(?:\.json)?\Z")
DEFAULT_MAX_BYTES = 4 << 30
_MAX_ACCESS_TRACKED = 8192


def _cache_unit_key(name):
    base = os.path.basename(name)
    return base[:-5] if base.endswith(".json") else base


def validate_max_bytes(value):
    if value is None:
        return DEFAULT_MAX_BYTES
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("export-cache-max-bytes must be a non-negative integer")
    return value


def validate_root(path, jobs_root, history_sources):
    if path is None:
        return None
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        raise ValueError("export-cache-root must be an absolute directory")
    path = os.path.realpath(path)
    for original in [jobs_root, *(entry["jobs_root"] for entry in history_sources)]:
        original = os.path.realpath(original)
        if os.path.commonpath((path, original)) in (path, original):
            raise ValueError("export-cache-root must not overlap current or historical jobs")
    return path


class ExportCache:
    def __init__(self, original, jobs_root, root=None, history_sources=(), *, max_bytes=None):
        self.configured_root = validate_root(root, jobs_root, history_sources)
        self.max_bytes = validate_max_bytes(max_bytes)
        self.original = original
        self.jobs_root = os.path.realpath(jobs_root)
        observed = os.fstat(original.fd)
        self.source = {"jobs_root": self.jobs_root, "device": observed.st_dev, "inode": observed.st_ino}
        self.namespace = f"jobs-{observed.st_dev:x}-{observed.st_ino:x}"
        self.store, self.error = original, None
        self._access_lock = threading.Lock()
        self._access_seq = 0
        self._last_access = {}
        self._job_gen = {}
        self._pending_clear_gen = {}
        self._eviction_pending = False
        self._evict_lock = threading.Lock()
        if self.configured_root is not None:
            self.store = None
            try:
                os.makedirs(self.configured_root, mode=0o700, exist_ok=True)
                self.store = SafeRoot(self.configured_root)
            except (OSError, ValueError) as error:
                self.error = ExportError(507 if getattr(error, "errno", None) in (errno.ENOSPC, errno.EDQUOT) else 503,
                                         "export_storage_unavailable", "external export cache could not be opened: " + str(error))
        if self.error is None:
            self.evict_if_needed()

    def close(self):
        if self.configured_root is not None and self.store is not None:
            self.store.close()

    def public(self):
        external = self.configured_root is not None
        return {"scope": "directory_export", "mode": "external" if external else "legacy_job_directory",
                "configured_root": self.configured_root,
                "effective_root": os.path.join(self.configured_root, self.namespace) if external else self.jobs_root,
                "availability": "unavailable" if self.error else "available",
                "reason": str(self.error) if self.error else None}

    def touch(self, jid, cache_name):
        """Record an in-memory LRU access for `(jid, cache_name)` without altering disk mtimes."""
        key = (jid, _cache_unit_key(cache_name))
        with self._access_lock:
            self._access_seq += 1
            self._last_access[key] = self._access_seq
            if len(self._last_access) > _MAX_ACCESS_TRACKED:
                cutoff = sorted(self._last_access.values())[len(self._last_access) // 2]
                self._last_access = {k: v for k, v in self._last_access.items() if v >= cutoff}

    def _forget_access(self, jid, names):
        keys = {(jid, _cache_unit_key(n)) for n in names}
        if not keys:
            return
        with self._access_lock:
            for k in keys:
                self._last_access.pop(k, None)

    def invalidation_token(self, jid):
        """Monotonic per-job generation bumped whenever source outputs are purged or discarded."""
        with self._access_lock:
            return self._job_gen.get(jid, 0)

    def eviction_pending(self):
        with self._access_lock:
            return self._eviction_pending

    def has_pending_clear(self, jid):
        with self._access_lock:
            return jid in self._pending_clear_gen

    def _consume_pending_clear_locked(self, jid):
        """While caller ALREADY holds `export_lock(self.original, jid)`, drain any deferred clear for `jid`.
        Returns `(ran, deleted_files, deleted_bytes)`."""
        ran = False
        deleted_files = 0
        deleted_bytes = 0
        for _ in range(4):
            with self._access_lock:
                target = self._pending_clear_gen.get(jid, 0)
            if not target:
                break
            try:
                res = self._inspect(jid, clear=True)
            except (ExportError, OSError):
                return ran, deleted_files, deleted_bytes
            ran = True
            deleted = res.get("deleted") or {}
            deleted_files += int(deleted.get("count") or 0)
            deleted_bytes += int(deleted.get("bytes") or 0)
            with self._access_lock:
                if self._pending_clear_gen.get(jid, 0) <= target:
                    self._pending_clear_gen.pop(jid, None)
                    break
        return ran, deleted_files, deleted_bytes

    def drain_pending_clear(self, jid):
        """Acquire `export_lock` outside a holder's lock to finish a deferred clear for `jid`.
        Never removes `_pending_clear_gen[jid]` until the lock is actually held and clear runs.
        Never calls `evict_if_needed()` (avoids lock-order inversion when invoked under `_evict_lock`).
        Returns `(ran, deleted_files, deleted_bytes)`."""
        with self._access_lock:
            if jid not in self._pending_clear_gen:
                return False, 0, 0
        try:
            with export_lock(self.original, jid):
                return self._consume_pending_clear_locked(jid)
        except (ExportError, OSError):
            return False, 0, 0

    @contextmanager
    def lock_job(self, jid, *, on_clear=None):
        """Centralized per-job `export_lock` wrapper used by every lock holder (export builders,
        LRU eviction, explicit clear, and inode-matched unlink). Guarantees any `_pending_clear_gen[jid]`
        registered before or during the lock is drained before returning (both inside-lock and post-lock)."""
        acquired = False
        try:
            with export_lock(self.original, jid) as directory:
                acquired = True
                try:
                    yield directory
                finally:
                    if self.has_pending_clear(jid):
                        ran, df, db = self._consume_pending_clear_locked(jid)
                        if ran and on_clear is not None:
                            on_clear(df, db)
        finally:
            if acquired and self.has_pending_clear(jid):
                ran, df, db = self.drain_pending_clear(jid)
                if ran and on_clear is not None:
                    on_clear(df, db)

    def _unlink_published_inodes_fd(self, directory, jid, cache_name, archive_ino, meta_ino):
        """Unlink a just-published archive/metadata pair from open `directory` fd if their inodes still match."""
        unlinked = []
        targets = []
        if meta_ino is not None:
            targets.append((cache_name + ".json", meta_ino))
        if archive_ino is not None:
            targets.append((cache_name, archive_ino))
        for name, expected_ino in targets:
            if not CACHE_FILE.fullmatch(name):
                continue
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_ino == expected_ino:
                    os.unlink(name, dir_fd=directory)
                    unlinked.append(name)
            except (FileNotFoundError, OSError):
                pass
        self._forget_access(jid, unlinked)

    def unlink_if_unchanged(self, jid, cache_name, archive_ino, meta_ino):
        """Under `lock_job`, unlink a just-published pair if its inodes still match."""
        if self.error:
            return
        prefix = self.namespace + "/" + jid if self.configured_root is not None else jid
        try:
            with self.lock_job(jid):
                directory = self.store.open_fd(prefix, directory=True)
                try:
                    self._unlink_published_inodes_fd(directory, jid, cache_name, archive_ino, meta_ino)
                finally:
                    os.close(directory)
        except (ExportError, FileNotFoundError, NotADirectoryError, OSError, ValueError):
            pass

    def target(self, jid):
        if self.error:
            raise self.error
        if self.configured_root is None:
            return self.store, jid, None
        prefix = self.namespace + "/" + jid
        try:
            for directory in (self.namespace, prefix):
                try:
                    fd = self.store.open_fd(directory, directory=True)
                except FileNotFoundError:
                    self.store.mkdir(directory)
                else:
                    os.close(fd)
        except (OSError, ValueError) as error:
            raise ExportError(507 if getattr(error, "errno", None) in (errno.ENOSPC, errno.EDQUOT) else 503,
                              "export_storage_unavailable", "external export cache namespace is unavailable: " + str(error)) from error
        return self.store, prefix, {**self.source, "job": jid}

    def inspect(self, jid, *, clear=False):
        if self.error:
            raise self.error
        if clear:
            with self.lock_job(jid):
                res = self._inspect(jid, clear=True)
            if self.eviction_pending():
                try:
                    self.evict_if_needed()
                except Exception:  # noqa: BLE001
                    pass
            return res
        return self._inspect(jid)

    def clear_job_best_effort(self, jid):
        """Best-effort cleanup of regenerable export caches for one job.
        Registers the pending clear generation BEFORE probing or attempting `export_lock` so an
        active builder releasing `export_lock` can never miss the handoff (zero lost-wakeup window).
        Still fast-paths without creating `.out-export.lock` when no cache files exist."""
        out = {"deleted_files": 0, "deleted_bytes": 0, "skipped_busy": False}
        if self.error or not re.fullmatch(r"[0-9a-f]{12}", str(jid or "")):
            return out
        with self._access_lock:
            gen = self._job_gen.get(jid, 0) + 1
            self._job_gen[jid] = gen
            self._pending_clear_gen[jid] = gen
        try:
            preview = self._inspect(jid, clear=False)
        except (ExportError, OSError):
            return out
        if preview["count"] == 0 and preview["complete"]:
            with self._access_lock:
                if self._pending_clear_gen.get(jid, 0) == gen:
                    self._pending_clear_gen.pop(jid, None)
            return out
        try:
            cleared = self.inspect(jid, clear=True)
        except ExportError as error:
            if isinstance(getattr(error, "payload", None), dict) and error.payload.get("code") == "export_busy":
                out["skipped_busy"] = True
            return out
        except OSError:
            return out
        with self._access_lock:
            if self._pending_clear_gen.get(jid, 0) <= gen:
                self._pending_clear_gen.pop(jid, None)
        deleted = cleared.get("deleted") or {}
        out["deleted_files"] = int(deleted.get("count") or 0)
        out["deleted_bytes"] = int(deleted.get("bytes") or 0)
        return out

    OVERVIEW_LIMIT = 512

    def _known_jobs(self):
        """Enumerate all job namespaces in the cache root (never truncated)."""
        prefix = self.namespace if self.configured_root is not None else ""
        try:
            directory = self.store.open_fd(prefix, directory=True)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except (OSError, ValueError) as error:
            raise ExportError(503, "export_storage_unavailable",
                              "export cache root is unavailable: " + str(error)) from error
        try:
            names = os.listdir(directory)
        except OSError as error:
            raise ExportError(503, "export_storage_unavailable",
                              "export cache root could not be listed: " + str(error)) from error
        finally:
            os.close(directory)
        return sorted(name for name in names if re.fullmatch(r"[0-9a-f]{12}", name))

    def _job_cache_units(self, jid):
        """Scan regular `CACHE_FILE` entries in `jid`, grouped by base `.tar.gz` cache unit."""
        prefix = self.namespace + "/" + jid if self.configured_root is not None else jid
        try:
            directory = self.store.open_fd(prefix, directory=True)
        except (FileNotFoundError, NotADirectoryError, OSError, ValueError):
            return []
        try:
            try:
                names = os.listdir(directory)
            except OSError:
                return []
            grouped = {}
            for name in names:
                if not CACHE_FILE.fullmatch(name):
                    continue
                try:
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                unit = _cache_unit_key(name)
                bucket = grouped.setdefault(unit, {"files": [], "bytes": 0, "mtime_ns": 0})
                bucket["files"].append((name, info.st_ino, info.st_size, info.st_mtime_ns))
                bucket["bytes"] += info.st_size
                if info.st_mtime_ns > bucket["mtime_ns"]:
                    bucket["mtime_ns"] = info.st_mtime_ns
            return [(unit, bucket["files"], bucket["bytes"], bucket["mtime_ns"]) for unit, bucket in grouped.items()]
        finally:
            os.close(directory)

    def _evict_unit(self, jid, unit, files, rank, *, ignore_access_bump=False):
        """Evict one scanned cache unit under `lock_job` if neither access seq nor on-disk files changed.
        Also drains any concurrent `_pending_clear_gen[jid]` before releasing the lock.
        Returns `(evicted_files, evicted_bytes)`."""
        prefix = self.namespace + "/" + jid if self.configured_root is not None else jid
        evicted_files = 0
        evicted_bytes = 0

        def _on_clear(df, db):
            nonlocal evicted_files, evicted_bytes
            evicted_files += df
            evicted_bytes += db

        try:
            with self.lock_job(jid, on_clear=_on_clear):
                stale = False
                if not ignore_access_bump:
                    with self._access_lock:
                        cur_seq = self._last_access.get((jid, unit))
                    if rank[0] == 1:
                        if cur_seq != rank[1]:
                            stale = True
                    elif cur_seq is not None:
                        stale = True
                if not stale:
                    directory = self.store.open_fd(prefix, directory=True)
                    try:
                        scanned = {name: (ino, size, mtime_ns) for name, ino, size, mtime_ns in files}
                        # If a companion file (.tar.gz or .tar.gz.json) appeared after scan, a rebuild occurred.
                        for companion in (unit, unit + ".json"):
                            if companion not in scanned:
                                try:
                                    os.stat(companion, dir_fd=directory, follow_symlinks=False)
                                    stale = True
                                    break
                                except FileNotFoundError:
                                    pass
                                except OSError:
                                    stale = True
                                    break
                        to_unlink = []
                        if not stale:
                            # Verify every scanned entry still matches its scanned regular-file identity before unlinking any.
                            ordered = sorted(scanned.keys(), key=lambda n: (0 if n.endswith(".json") else 1, n))
                            for name in ordered:
                                if not CACHE_FILE.fullmatch(name):
                                    continue
                                try:
                                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                                except FileNotFoundError:
                                    continue
                                except OSError:
                                    stale = True
                                    break
                                if not stat.S_ISREG(info.st_mode):
                                    stale = True
                                    break
                                if (info.st_ino, info.st_size, info.st_mtime_ns) != scanned[name]:
                                    stale = True
                                    break
                                to_unlink.append((name, info.st_size))
                        if not stale:
                            unlinked = []
                            for name, size in to_unlink:
                                try:
                                    os.unlink(name, dir_fd=directory)
                                    evicted_files += 1
                                    evicted_bytes += size
                                    unlinked.append(name)
                                except FileNotFoundError:
                                    pass
                                except OSError:
                                    pass
                            self._forget_access(jid, unlinked)
                    finally:
                        os.close(directory)
        except (ExportError, FileNotFoundError, NotADirectoryError, OSError, ValueError):
            pass
        return evicted_files, evicted_bytes

    def evict_if_needed(self, *, keep=None):
        """Evict least-recently-used regenerable export cache units until total cache size <= `max_bytes`.
        Never touches originals, symlinks, `.tmp` files, or jobs holding `export_lock`. Preserves `keep`
        unless the `keep` unit by itself exceeds `max_bytes` (including `max_bytes == 0`) or skipping
        busy jobs still leaves total cache size above `max_bytes`."""
        result = {"evicted_files": 0, "evicted_bytes": 0, "total_bytes": 0, "evicted_keep": False}
        if self.error or self.max_bytes is None:
            return result
        keep_key = (keep[0], _cache_unit_key(keep[1])) if keep is not None else None
        with self._evict_lock:
            try:
                job_ids = self._known_jobs()
            except (ExportError, OSError):
                return result
            with self._access_lock:
                access_snapshot = dict(self._last_access)
            candidates = []
            keep_candidate = None
            total_bytes = 0
            for jid in job_ids:
                for unit, files, ubytes, mtime_ns in self._job_cache_units(jid):
                    total_bytes += ubytes
                    seq = access_snapshot.get((jid, unit))
                    rank = (1, seq) if seq is not None else (0, mtime_ns)
                    entry = (rank, jid, unit, files, ubytes)
                    if keep_key is not None and (jid, unit) == keep_key:
                        keep_candidate = entry
                    else:
                        candidates.append(entry)
            result["total_bytes"] = total_bytes
            if total_bytes <= self.max_bytes:
                with self._access_lock:
                    self._eviction_pending = False
                return result
            # If the newly published `keep` unit by itself cannot fit in `max_bytes` (including
            # `max_bytes == 0`), drop it FIRST so a single oversized export never wipes hot caches
            # that already fit under the cap. The caller still streams its already-open FD.
            if keep_candidate is not None and keep_candidate[4] > self.max_bytes:
                rank, jid, unit, files, _ubytes = keep_candidate
                ef, eb = self._evict_unit(jid, unit, files, rank, ignore_access_bump=True)
                result["evicted_files"] += ef
                result["evicted_bytes"] += eb
                if ef > 0:
                    result["evicted_keep"] = True
                total_bytes = max(0, total_bytes - eb)
                keep_candidate = None
            if total_bytes <= self.max_bytes:
                with self._access_lock:
                    self._eviction_pending = False
                result["total_bytes"] = total_bytes
                return result
            candidates.sort(key=lambda item: (item[0], item[1], item[2]))
            for rank, jid, unit, files, _ubytes in candidates:
                if total_bytes <= self.max_bytes:
                    break
                ef, eb = self._evict_unit(jid, unit, files, rank)
                result["evicted_files"] += ef
                result["evicted_bytes"] += eb
                total_bytes = max(0, total_bytes - eb)
            # If skipping busy jobs still leaves total > max_bytes, unlink `keep` as well
            # (caller still holds its open FD) so disk usage returns within cap immediately.
            if total_bytes > self.max_bytes and keep_candidate is not None:
                rank, jid, unit, files, _ubytes = keep_candidate
                ef, eb = self._evict_unit(jid, unit, files, rank, ignore_access_bump=True)
                result["evicted_files"] += ef
                result["evicted_bytes"] += eb
                if ef > 0:
                    result["evicted_keep"] = True
                total_bytes = max(0, total_bytes - eb)
            with self._access_lock:
                self._eviction_pending = total_bytes > self.max_bytes
            result["total_bytes"] = max(0, total_bytes)
            return result

    @staticmethod
    def _error_row(jid, error):
        payload = getattr(error, "payload", None)
        if isinstance(payload, dict):
            return {"job_id": jid, "scope": "directory_export_cache",
                    "count": None, "bytes": None, "complete": False,
                    "errors": [{"code": payload.get("code"), "error": payload.get("error")}]}
        return {"job_id": jid, "scope": "directory_export_cache",
                "count": None, "bytes": None, "complete": False,
                "errors": [{"error": str(error)}]}

    def overview(self, job_ids=None, *, clear=False, limit=OVERVIEW_LIMIT):
        """Aggregate/clear over ALL regenerable caches; response `jobs` list stays bounded to `limit`
        while `totals`, `deleted`, and `complete` cover every job (never truncating at 512)."""
        if self.error:
            raise self.error
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= self.OVERVIEW_LIMIT:
            raise ValueError("overview limit must be 1 to 512")
        all_ids = self._known_jobs() if job_ids is None else list(job_ids)
        all_rows = []
        totals = {"count": 0, "bytes": 0}
        deleted = {"count": 0, "bytes": 0}
        for jid in all_ids:
            try:
                if clear:
                    preview = self._inspect(jid, clear=False)
                    if preview["count"] > 0 or not preview["complete"]:
                        row = self.inspect(jid, clear=True)
                    else:
                        row = {**preview, "deleted": {"count": 0, "bytes": 0}}
                else:
                    row = self.inspect(jid, clear=False)
            except (ExportError, OSError, ValueError) as error:
                all_rows.append(self._error_row(jid, error))
                continue
            all_rows.append(row)
            totals["count"] += row["count"]
            totals["bytes"] += row["bytes"]
            if clear and row.get("deleted"):
                deleted["count"] += row["deleted"]["count"]
                deleted["bytes"] += row["deleted"]["bytes"]

        if len(all_rows) <= limit:
            items = all_rows
        else:
            def _priority(row):
                del_info = row.get("deleted") or {}
                has_activity = (
                    (not row.get("complete", False))
                    or (row.get("count") or 0) > 0
                    or (del_info.get("count") or 0) > 0
                )
                weight = (row.get("bytes") or 0) + (del_info.get("bytes") or 0)
                return (0 if has_activity else 1, -weight, row.get("job_id") or "")

            items = sorted(all_rows, key=_priority)[:limit]

        result = {"schema": "phonefarm/export-cache-overview@1", "mode": self.public()["mode"],
                  "byte_basis": "logical_file_sizes", "max_bytes": self.max_bytes,
                  "scanned_jobs": len(all_ids), "truncated": len(items) < len(all_rows),
                  "jobs": items,
                  "totals": {**totals, "jobs": len(all_rows)},
                  "complete": all(item.get("complete", False) for item in all_rows)}
        if clear:
            result["deleted"] = deleted
        return result

    def _inspect(self, jid, *, clear=False):
        placement = self.public()
        prefix = self.namespace + "/" + jid if self.configured_root is not None else jid
        result = {"job_id": jid, "scope": "directory_export_cache", "mode": placement["mode"],
                  "cache_path": os.path.join(placement["effective_root"], jid),
                  "byte_basis": "logical_file_sizes", "count": 0, "bytes": 0, "complete": True, "errors": []}
        if clear:
            result["deleted"] = {"count": 0, "bytes": 0}
        try:
            directory = self.store.open_fd(prefix, directory=True)
        except FileNotFoundError:
            return result  # Reading never creates an external job namespace.
        except (OSError, ValueError) as error:
            raise ExportError(503, "export_storage_unavailable", "export cache directory is unavailable: " + str(error)) from error
        try:
            def error(name, operation, problem):
                detail = {"name": name, "operation": operation, "error": str(problem)}
                if detail not in result["errors"]:
                    result["errors"].append(detail)
                result["complete"] = False

            def entries():
                files = []
                try:
                    names = os.listdir(directory)
                except OSError as problem:
                    error(None, "list", problem)
                    return files
                for name in names:
                    if not CACHE_FILE.fullmatch(name):
                        continue
                    try:
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            error(name, "inspect", "matching cache entry is not a regular file; retained")
                        else:
                            files.append((name, info.st_size))
                    except FileNotFoundError:
                        pass  # Another observer may have removed it after listing.
                    except OSError as problem:
                        error(name, "inspect", problem)
                return files

            files = entries()
            if clear:
                unlinked = []
                # Remove metadata (.json) before archive (.tar.gz) so readers never see dangling metadata.
                ordered = sorted(files, key=lambda item: (0 if item[0].endswith(".json") else 1, item[0]))
                for name, size in ordered:
                    try:
                        os.unlink(name, dir_fd=directory)
                        result["deleted"]["count"] += 1
                        result["deleted"]["bytes"] += size
                        unlinked.append(name)
                    except FileNotFoundError:
                        pass
                    except OSError as problem:
                        error(name, "unlink", problem)
                self._forget_access(jid, unlinked)
                files = entries()
            result.update(count=len(files), bytes=sum(size for _, size in files))
            return result
        finally:
            os.close(directory)
