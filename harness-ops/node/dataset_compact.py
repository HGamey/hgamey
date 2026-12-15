"""Dataset compaction orchestration, automatic result registration, and confirmed, audited raw deletion.

All raw decoding, PNG/OpenEXR encoding, bit-exact readback verification and compact manifest
generation live in HGamey/experiments (`dataset/export_compact.py` and `dataset/release.py`).
This module only orchestrates the platform job (`bin="dataset_compact"`): materializing a pinned
experiments commit via `job_experiment`, running `export_compact.py` and `release.py compact-manifest`
with plain Python (no `-I`, so center user site-packages such as OpenEXR work), recording the
verification report, registering the new compact result, and performing confirmed/audited raw deletion.
"""
from contextlib import contextmanager
import argparse
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from artifact_io import SafeRoot, relative_path
import dataset_download
import job_experiment
from node_results import NodeResults, ResultError, identifier, manifest as validate_result_manifest


JOB_REF = re.compile(r"job:([0-9a-f]{12}):(.+)\Z")
ARCHIVE_REF = re.compile(r"archive:(.+)\Z")
ACTIVE_STATES = ("preparing", "queued", "claimed", "blocked")


class CompactError(Exception):
    pass


def frame_name(entry, number):
    job, frame = entry.get("job"), entry.get("frame")
    if isinstance(job, str) and frame is not None:
        return f"{job[:8]}-{dataset_download.safe(frame)}"
    return f"frame-{number:04d}"


def default_compact_result_id(rid):
    if len(rid) + len("-compact") <= 64:
        return f"{rid}-compact"
    return f"{rid[:56]}-compact"


def _human_bytes(n):
    if n is None:
        return "0 B"
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}" if val < 100 else f"{val:.0f} {unit}"
        val /= 1024.0
    return f"{n} B"


def _resolve_raw_path(job_id, rel, jobs_dir, history_dirs):
    clean = relative_path(rel)
    for root in (jobs_dir, *history_dirs):
        candidate = Path(root) / job_id / "out" / clean
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    raise CompactError(f"找不到原始文件 job:{job_id}:{clean}")


def _frame_already_converted(frames_root, name, entry):
    """True when `<frames_root>/<name>/frame.json` already exists with matching raw sha256s."""
    meta_path = Path(frames_root) / name / "frame.json"
    if not meta_path.is_file():
        return False
    try:
        existing = json.loads(meta_path.read_text(encoding="utf-8"))
        done_tiers = existing["tiers"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    wanted = {
        (t, c): item.get("raw", item).get("sha256")
        for t, chs in entry["tiers"].items()
        for c, item in chs.items()
    }
    listed = {(t, c) for t, chs in done_tiers.items() for c in chs}
    if listed != set(wanted):
        return False
    return all(
        (not want_sha) or (done_tiers[t][c].get("raw") or {}).get("sha256") == want_sha
        for (t, c), want_sha in wanted.items()
    )


def _stage_frames(manifest_doc, source_rid, stage_dir, frames_root, jobs_dir, history_dirs):
    """Stage raw frames as `<stage_dir>/<frame_name>/frame.json` + symlinks for `export_compact.py`."""
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged_count = 0
    already_converted = 0
    already_archived = 0
    for number, entry in enumerate(manifest_doc["frames"], 1):
        name = frame_name(entry, number)
        has_job_file = any(
            JOB_REF.match(item.get("path", ""))
            for channels in entry["tiers"].values()
            for item in channels.values()
        )
        if not has_job_file:
            already_archived += 1
            continue
        is_done = _frame_already_converted(frames_root, name, entry)
        if is_done:
            already_converted += 1
        listed = json.loads(json.dumps(entry))
        folder = stage_dir / name
        folder.mkdir(parents=True, exist_ok=True)
        for tier, channels in entry["tiers"].items():
            for channel, item in channels.items():
                m = JOB_REF.match(item["path"])
                if not m:
                    raise CompactError(f"{name}/{tier}/{channel}: 混合帧暂不支持非 job: 路径 {item['path']!r}")
                ext = os.path.splitext(m.group(2))[1]
                rel = f"{tier}/{channel}{ext}"
                listed["tiers"][tier][channel]["file"] = rel
                if not is_done:
                    target = _resolve_raw_path(m.group(1), m.group(2), jobs_dir, history_dirs)
                    link = folder / rel
                    link.parent.mkdir(parents=True, exist_ok=True)
                    if not link.is_symlink():
                        os.symlink(target, link)
        (folder / "frame.json").write_text(
            json.dumps({"dataset": source_rid, "name": name, **listed}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
        staged_count += 1
    return staged_count, already_converted, already_archived


# ── Worker minimal local adapter for NodeResults registration ──

class _WorkerArtifacts:
    def __init__(self, jobs_dir, history_dirs):
        self.root = SafeRoot(jobs_dir)
        self.history = [SafeRoot(h) for h in history_dirs if os.path.isdir(h)]

    def close(self):
        self.root.close()
        for h in self.history:
            h.close()

    def require_job(self, jid):
        if not re.fullmatch(r"[0-9a-f]{12}", jid or ""):
            raise ValueError(f"invalid job id {jid!r}")
        for store in (self.root, *self.history):
            try:
                os.close(store.open_fd(jid, directory=True))
                return
            except FileNotFoundError:
                continue
        raise FileNotFoundError(jid)

    def open_output(self, jid, path):
        rel = relative_path(path)
        for store in (self.root, *self.history):
            try:
                return store.open_file(f"{jid}/out/{rel}")
            except FileNotFoundError:
                continue
        raise FileNotFoundError(f"{jid}/out/{rel}")


class _WorkerCenter:
    def __init__(self, artifacts):
        self.artifacts = artifacts

    @staticmethod
    def remote(_jid):
        return None


class _WorkerJobs:
    def __init__(self, data_root, jobs_dir, history_dirs, archive_root):
        self.data_root = data_root
        self.dir = jobs_dir
        self._out_guard = threading.Lock()
        self._sha_cache = {}
        self.dataset_archive = SafeRoot(archive_root)
        self.center = _WorkerCenter(_WorkerArtifacts(jobs_dir, history_dirs))

    def close(self):
        self.dataset_archive.close()
        self.center.artifacts.close()

    def status(self, jid):
        for store in (self.center.artifacts.root, *self.center.artifacts.history):
            try:
                return store.read_json(f"{jid}/meta.json")
            except FileNotFoundError:
                continue
        raise KeyError(jid)


def _build_compact_result_manifest(source_manifest, compact_manifest_doc, report, compact_job_id, target_rid, supersede):
    """Build the phonefarm/result@1 document for the newly created compact dataset version."""
    ratio = report["ratio"]
    short_commit = (report.get("experiment_commit") or "")[:8]
    claim = (
        f"无损精简版（作业 {compact_job_id}，experiments {short_commit}，源自 {source_manifest['result_id']}）："
        f"共 {report['total_frames']} 帧（新转 {report['converted_frames']}、跳过已校验 {report['skipped_frames']}），"
        f"{report['verified_files']} 个文件全部逐位回读校验一致；"
        f"精简后 {_human_bytes(report['compact_bytes'])}（原 raw {_human_bytes(report['raw_bytes'])}，{ratio:.2f}×）。"
    )
    sources = []
    for src in source_manifest.get("sources") or []:
        if src.get("kind") == "imported_json":
            continue
        if src.get("name") in ("dataset-manifest", "compact-report"):
            continue
        sources.append(dict(src))
    sources.append({"name": "dataset-manifest", "kind": "job_output", "job_id": compact_job_id, "path": "dataset-manifest.json"})
    if len(sources) < 64:
        sources.append({"name": "compact-report", "kind": "job_output", "job_id": compact_job_id, "path": "compact-report.json"})
    source_names = {s["name"] for s in sources}

    metrics = []
    for m in source_manifest.get("metrics") or []:
        ref = m.get("source")
        if ref is not None and (ref.get("name") not in source_names or ref.get("name") == "dataset-manifest"):
            continue
        metrics.append(dict(m))
    if "compact-report" in source_names:
        compact_metrics = [
            {"name": "compact_verified_files", "value": report["verified_files"], "unit": "files",
             "scope": "unknown", "method": "measured", "source": {"name": "compact-report", "pointer": "/verified_files"}},
            {"name": "compact_size_bytes", "value": report["compact_bytes"], "unit": "bytes",
             "scope": "unknown", "method": "measured", "source": {"name": "compact-report", "pointer": "/compact_bytes"}},
            {"name": "compact_raw_size_bytes", "value": report["raw_bytes"], "unit": "bytes",
             "scope": "unknown", "method": "measured", "source": {"name": "compact-report", "pointer": "/raw_bytes"}},
            {"name": "compact_ratio", "value": report["ratio"], "unit": "ratio",
             "scope": "unknown", "method": "derived", "source": {"name": "compact-report", "pointer": "/ratio"}},
        ]
        for cm in compact_metrics:
            if len(metrics) < 256:
                metrics.append(cm)

    dataset = dict(source_manifest["dataset"])
    dataset["size_bytes"] = compact_manifest_doc["size_bytes"]
    dataset["frames"] = len(compact_manifest_doc["frames"])
    if isinstance(compact_manifest_doc.get("scenes"), list):
        dataset["scenes"] = len(compact_manifest_doc["scenes"])
    dataset["location"] = (
        f"精简存档 frames/（见 dataset-manifest.json 的 archive: 路径和 sha256，"
        f"由作业 {compact_job_id} / experiments {short_commit} 无损转换并逐位校验）"
    )

    claims = [claim, *(source_manifest.get("claims") or [])][:64]
    doc = {
        "schema": "phonefarm/result@1",
        "result_id": target_rid,
        "title": source_manifest["title"],
        "job_id": compact_job_id,
        "labels": dict(source_manifest.get("labels") or {}),
        "origin": dict(source_manifest.get("origin") or {}),
        "outcome": source_manifest.get("outcome", "unknown"),
        "source_outcome": source_manifest.get("source_outcome"),
        "sources": sources,
        "metrics": metrics,
        "claims": claims,
        "limitations": list(source_manifest.get("limitations") or []),
        "dataset": dataset,
    }
    if supersede:
        doc["supersedes"] = source_manifest["result_id"]
    validate_result_manifest(doc)
    return doc


def run_compact_job(source_rid, target_rid, experiment_commit, workers, supersede, out_dir,
                    data_root, jobs_dir, archive_root, node_id, job_id, checkout_dir, history_dirs=()):
    """Orchestrate compaction using the materialized experiments checkout (`export_compact.py` + `release.py`)."""
    try:
        os.nice(10)
    except OSError:
        pass
    start_all = time.monotonic()
    checkout = Path(checkout_dir)
    export_script = checkout / "dataset" / "export_compact.py"
    release_script = checkout / "dataset" / "release.py"
    if not export_script.is_file() or not release_script.is_file():
        raise CompactError(f"experiments 提交 {experiment_commit} 缺少 dataset/export_compact.py 或 dataset/release.py")

    worker_jobs = _WorkerJobs(data_root, jobs_dir, history_dirs, archive_root)
    try:
        results = NodeResults(worker_jobs, node_id)
        source_manifest = results.manifest(source_rid)
        if not source_manifest.get("dataset"):
            raise CompactError(f"{source_rid}: 不是数据集结果")
        ds = dataset_download.Dataset(results, source_rid)
        manifest_doc = json.loads(ds.manifest.decode("utf-8"))
        frames_root = Path(archive_root) / "frames"
        frames_root.mkdir(parents=True, exist_ok=True)
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        out_manifest_path = out_path / "dataset-manifest.json"

        with tempfile.TemporaryDirectory(prefix=f"compact-{job_id}-") as work_tmp:
            work = Path(work_tmp)
            old_manifest_path = work / "old-dataset-manifest.json"
            old_manifest_path.write_bytes(ds.manifest)
            stage_dir = work / "stage"
            staged_count, already_converted, already_archived = _stage_frames(
                manifest_doc, source_rid, stage_dir, frames_root, jobs_dir, history_dirs
            )
            total_frames = len(manifest_doc["frames"])
            skipped_frames = already_converted + already_archived
            converted_frames = staged_count - already_converted
            print(
                f"精简任务 {job_id}: {source_rid} -> {target_rid} | experiments={experiment_commit[:12]} | "
                f"共 {total_frames} 帧（跳过已校验 {skipped_frames} 帧，待转 {converted_frames} 帧，并发 {workers}）",
                flush=True,
            )

            # 1. Delegate conversion + bit-exact readback verification to experiments/dataset/export_compact.py (no -I).
            if staged_count > 0:
                export_cmd = [
                    sys.executable, "-u", str(export_script),
                    str(stage_dir), "--out", str(frames_root), "--workers", str(workers),
                ]
                done = subprocess.run(export_cmd)
                if done.returncode != 0:
                    raise CompactError(f"export_compact.py 退出码 {done.returncode}")

            # 2. Delegate archive: manifest assembly & digest/size checks to experiments/dataset/release.py compact-manifest.
            # Unpacked git archives have no .git directory; stub publish_command (we register the result directly).
            release_runner = (
                "import argparse, sys; sys.path.insert(0, sys.argv[1]); "
                "import release; release.publish_command = lambda _d: ''; "
                "release.compact_manifest(argparse.Namespace("
                "old=release.Path(sys.argv[2]), root=release.Path(sys.argv[3]), "
                "add_frames=[], out=release.Path(sys.argv[4])))"
            )
            release_cmd = [
                sys.executable, "-c", release_runner,
                str(checkout / "dataset"), str(old_manifest_path), str(archive_root), str(out_manifest_path),
            ]
            done = subprocess.run(release_cmd)
            if done.returncode != 0:
                raise CompactError(f"release.py compact-manifest 退出码 {done.returncode}")

        # 3. Enrich compact manifest metadata & write compact-report.json.
        new_manifest = json.loads(out_manifest_path.read_text(encoding="utf-8"))
        verified_files = 0
        channel_totals = {}
        formats_seen = {}
        for frame in new_manifest["frames"]:
            for members in frame["tiers"].values():
                for ch, item in members.items():
                    verified_files += 1
                    cb = item["bytes"]
                    rb = (item.get("raw") or {}).get("bytes", cb)
                    totals = channel_totals.setdefault(ch, [0, 0, 0])
                    totals[0] += rb
                    totals[1] += cb
                    totals[2] += 1
                    if item.get("format"):
                        formats_seen[ch] = item["format"]

        compact_total = new_manifest["size_bytes"]
        raw_total = (new_manifest.get("compact") or {}).get("raw_size_bytes")
        if raw_total is None:
            raw_total = sum(v[0] for v in channel_totals.values())
        ratio = round(raw_total / compact_total, 4) if compact_total else 1.0
        duration_s = round(time.monotonic() - start_all, 3)

        new_manifest.setdefault("compact", {}).update({
            "job_id": job_id,
            "source_result_id": source_rid,
            "experiment_commit": experiment_commit,
            "bit_exact": True,
            "total_frames": total_frames,
            "converted_frames": converted_frames,
            "skipped_frames": skipped_frames,
            "verified_files": verified_files,
            "raw_size_bytes": raw_total,
            "compact_size_bytes": compact_total,
            "ratio": ratio,
        })
        if formats_seen:
            new_manifest["channels"] = {**new_manifest.get("channels", {}), **formats_seen}
        out_manifest_path.write_text(json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        report = {
            "schema": "hgamey/dataset-compact-report@1",
            "job_id": job_id,
            "experiment_commit": experiment_commit,
            "source_result_id": source_rid,
            "target_result_id": target_rid,
            "bit_exact": True,
            "total_frames": total_frames,
            "converted_frames": converted_frames,
            "skipped_frames": skipped_frames,
            "already_archived_frames": already_archived,
            "verified_files": verified_files,
            "raw_bytes": raw_total,
            "compact_bytes": compact_total,
            "ratio": ratio,
            "channels": {
                ch: {
                    "raw_bytes": vals[0],
                    "compact_bytes": vals[1],
                    "files": vals[2],
                    "ratio": round(vals[0] / vals[1], 4) if vals[1] else 1.0,
                    "format": formats_seen.get(ch),
                }
                for ch, vals in sorted(channel_totals.items())
            },
            "duration_s": duration_s,
            "completed_at": time.time(),
        }
        (out_path / "compact-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        # 4. Register the new compact result (with verification claims & metrics bound to compact-report).
        result_doc = _build_compact_result_manifest(
            source_manifest, new_manifest, report, job_id, target_rid, supersede
        )
        (out_path / "result.json").write_text(
            json.dumps(result_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        results.register(result_doc)
        print(
            f"完成并已登记精简版 {target_rid}：{_human_bytes(raw_total)} -> {_human_bytes(compact_total)} "
            f"({ratio:.2f}x)，逐位校验 {verified_files} 个文件，耗时 {duration_s:.1f}s",
            flush=True,
        )
        return report
    finally:
        worker_jobs.close()


# ── Center-side coordination, raw purge planner & audit log ──

class DatasetCompact:
    """Center service for launching dataset compaction jobs and performing confirmed, audited raw deletion."""

    def __init__(self, jobs, results):
        self.jobs = jobs
        self.results = results
        self._purge_lock = threading.Lock()
        root = SafeRoot(jobs.data_root)
        try:
            root.mkdir("_results")
        finally:
            root.close()
        self.db_path = os.path.join(jobs.data_root, "_results", "dataset_ops.sqlite3")
        with self._db(True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS raw_purges (
                purge_id TEXT PRIMARY KEY,
                result_id TEXT NOT NULL,
                compact_result_id TEXT NOT NULL,
                at REAL NOT NULL,
                actor TEXT NOT NULL,
                deleted_files INTEGER NOT NULL,
                deleted_bytes INTEGER NOT NULL,
                protected_files INTEGER NOT NULL,
                skipped_files INTEGER NOT NULL,
                job_ids TEXT NOT NULL,
                note TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS raw_purges_by_result ON raw_purges(result_id, at DESC)")

    @contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _compact_jobs_for(self, rid):
        """Compact jobs whose source or target result is `rid`, newest first."""
        out = []
        queue = self.jobs.dispatch.queue
        with queue._transaction() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY sequence DESC").fetchall()
        for raw_row in rows:
            row = queue._row(raw_row)
            spec = row["spec"]
            if spec.get("bin") != "dataset_compact":
                continue
            argv = spec.get("argv") or []
            src = self._arg_value(argv, "--source-result")
            dst = self._arg_value(argv, "--target-result")
            if src != rid and dst != rid:
                continue
            proj = row.get("status_projection") or {}
            out.append({
                "job_id": row["job_id"],
                "queue_state": row["state"],
                "state": proj.get("state") or ("finished" if row["state"] == "done" else "running"),
                "outcome": proj.get("outcome"),
                "source_result_id": src,
                "target_result_id": dst,
                "experiment_commit": self._arg_value(argv, "--experiment-commit"),
                "started": row["submitted_at"],
                "ended": proj.get("ended"),
                "note": proj.get("note"),
            })
        return out

    @staticmethod
    def _arg_value(argv, flag):
        for i, item in enumerate(argv):
            if item == flag and i + 1 < len(argv):
                return argv[i + 1]
        return None

    def _read_compact_report(self, rid, manifest_meta=None):
        """Read compact verification conclusion from a result's compact-report source or dataset-manifest.compact."""
        try:
            stream, info = self.results.source(rid, "compact-report")
            with stream:
                if info["size"] <= 2 << 20:
                    data = json.loads(stream.read().decode("utf-8"))
                    if isinstance(data, dict):
                        return data
        except (ResultError, OSError, ValueError):
            pass
        if isinstance(manifest_meta, dict) and isinstance(manifest_meta.get("compact"), dict):
            c = manifest_meta["compact"]
            return {
                "schema": "manifest-compact",
                "job_id": c.get("job_id"),
                "experiment_commit": c.get("experiment_commit"),
                "source_result_id": c.get("source_result_id"),
                "bit_exact": bool(c.get("bit_exact", True)),
                "total_frames": c.get("total_frames") or len(manifest_meta.get("frames") or []),
                "converted_frames": c.get("converted_frames"),
                "skipped_frames": c.get("skipped_frames"),
                "verified_files": c.get("verified_files"),
                "raw_bytes": c.get("raw_size_bytes"),
                "compact_bytes": c.get("compact_size_bytes") or manifest_meta.get("size_bytes"),
                "ratio": c.get("ratio") or (
                    round(c["raw_size_bytes"] / manifest_meta["size_bytes"], 4)
                    if c.get("raw_size_bytes") and manifest_meta.get("size_bytes") else None
                ),
                "lossless": c.get("lossless"),
            }
        return None

    def purge_history(self, rid):
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM raw_purges WHERE result_id=? ORDER BY at DESC", (rid,)
            ).fetchall()
        return [
            {
                "purge_id": r["purge_id"],
                "result_id": r["result_id"],
                "compact_result_id": r["compact_result_id"],
                "at": r["at"],
                "actor": r["actor"],
                "deleted_files": r["deleted_files"],
                "deleted_bytes": r["deleted_bytes"],
                "protected_files": r["protected_files"],
                "skipped_files": r["skipped_files"],
                "job_ids": json.loads(r["job_ids"]),
                "note": r["note"],
            }
            for r in rows
        ]

    def _all_datasets(self):
        items, cursor = [], None
        while True:
            query = {"datasets": ["1"], "limit": ["100"]}
            if cursor:
                query["cursor"] = [cursor]
            page = self.results.list(query)
            items.extend(page["items"])
            cursor = page.get("next_cursor")
            if not cursor:
                return items

    def _verify_compact_replacement(self, src_ds, compact_rid):
        """Verify `compact_rid` is an archive-backed compact dataset covering every frame of `src_ds`
        with matching raw sha256/bytes and existing compact files on disk at declared size."""
        if self.jobs.dataset_archive is None:
            return False, "中心未配置 --dataset-archive"
        try:
            comp_ds = dataset_download.Dataset(self.results, compact_rid)
        except ResultError:
            return False, f"精简版 {compact_rid} 缺少有效的 dataset-manifest"
        comp_doc = json.loads(comp_ds.manifest.decode("utf-8"))
        archive_root = Path(self.jobs.dataset_archive.path)
        verified_frames = 0
        for name, (src_entry, src_files) in src_ds.frames.items():
            if name not in comp_ds.frames:
                return False, f"精简版 {compact_rid} 缺少帧 {name}"
            comp_entry, comp_files = comp_ds.frames[name]
            comp_by_key = {(f["tier"], f["channel"]): (f, comp_entry["tiers"][f["tier"]][f["channel"]]) for f in comp_files}
            for sf in src_files:
                key = (sf["tier"], sf["channel"])
                if key not in comp_by_key:
                    return False, f"精简版 {compact_rid} 缺少 {name}/{sf['tier']}/{sf['channel']}"
                cf, comp_item = comp_by_key[key]
                if cf["job"] is not None:
                    return False, f"精简版 {compact_rid} 的 {name}/{sf['tier']}/{sf['channel']} 仍指向原始作业文件"
                src_item = src_entry["tiers"][sf["tier"]][sf["channel"]]
                raw_rec = comp_item.get("raw") or {}
                if src_item.get("sha256") and raw_rec.get("sha256") != src_item["sha256"]:
                    return False, f"精简版 {compact_rid} 的 {name}/{sf['tier']}/{sf['channel']} 原 raw sha256 不一致"
                if raw_rec.get("bytes") is not None and raw_rec["bytes"] != sf["bytes"]:
                    return False, f"精简版 {compact_rid} 的 {name}/{sf['tier']}/{sf['channel']} 原 raw 字节数不一致"
                archived_file = archive_root / cf["path"]
                if not archived_file.is_file() or archived_file.is_symlink() or archived_file.stat().st_size != cf["bytes"]:
                    return False, f"精简存档文件缺失或大小不符：{cf['path']}"
            verified_frames += 1
        has_compact_meta = isinstance(comp_doc.get("compact"), dict) or any(
            s.get("name") == "compact-report" for s in (self.results.manifest(compact_rid).get("sources") or [])
        )
        if not has_compact_meta:
            for name in src_ds.frames:
                if not (archive_root / "frames" / name / "frame.json").is_file():
                    return False, f"精简版 {compact_rid} 缺少校验记录"
        return True, verified_frames

    def _find_verified_compact(self, rid, src_ds, requested_compact_rid=None):
        """Find a verified compact result replacing `rid`. Returns (compact_rid, verified_frames, reason)."""
        candidates = []
        if requested_compact_rid:
            candidates.append(identifier(requested_compact_rid))
        else:
            rec = self.results.get(rid)
            for sup in rec.get("superseded_by") or []:
                if sup not in candidates:
                    candidates.append(sup)
            default_id = default_compact_result_id(rid)
            if default_id not in candidates:
                candidates.append(default_id)
            for job in self._compact_jobs_for(rid):
                dst = job.get("target_result_id")
                if dst and dst != rid and dst not in candidates:
                    candidates.append(dst)
        last_reason = "尚未找到替代它的精简版"
        for cid in candidates:
            try:
                self.results.manifest(cid)
            except ResultError:
                continue
            ok, info = self._verify_compact_replacement(src_ds, cid)
            if ok:
                return cid, info, None
            last_reason = info
        return None, 0, last_reason

    def _protected_job_files(self, exclude_rid):
        """All (job_id, rel_path) raw files referenced by any OTHER active (not superseded) registered dataset."""
        protected = set()
        for item in self._all_datasets():
            other = item["result_id"]
            if other == exclude_rid or item.get("superseded_by"):
                continue
            try:
                ds = dataset_download.Dataset(self.results, other)
            except ResultError:
                continue
            for _, files in ds.frames.values():
                for f in files:
                    if f["job"] is not None:
                        protected.add((f["job"], f["path"]))
        return protected

    def purge_plan(self, rid, compact_result_id=None):
        rid = identifier(rid)
        history = self.purge_history(rid)
        base = {
            "result_id": rid,
            "eligible": False,
            "reason": None,
            "compact_result_id": None,
            "verified_frames": 0,
            "total_frames": 0,
            "deletable_files": 0,
            "deletable_bytes": 0,
            "protected_files": 0,
            "already_missing_files": 0,
            "history": history,
        }
        src_manifest = self.results.manifest(rid)
        if not src_manifest.get("dataset"):
            base["reason"] = "该结果不是数据集"
            return base, []
        try:
            src_ds = dataset_download.Dataset(self.results, rid)
        except ResultError:
            base["reason"] = "该版本没有有效的 dataset-manifest"
            return base, []
        base["total_frames"] = len(src_ds.frames)
        raw_items = {}
        for _, files in src_ds.frames.values():
            for f in files:
                if f["job"] is not None:
                    raw_items[(f["job"], f["path"])] = f["bytes"]
        if not raw_items:
            base["reason"] = "该版本没有指向作业输出的原始帧"
            return base, []

        comp_rid, verified_frames, reason = self._find_verified_compact(rid, src_ds, compact_result_id)
        if comp_rid is None:
            base["reason"] = reason
            return base, []
        base["compact_result_id"] = comp_rid
        base["verified_frames"] = verified_frames

        protected = self._protected_job_files(rid)
        deletable = []
        protected_count = 0
        missing_count = 0
        jobs_root = Path(self.jobs.dir).resolve()
        for (jid, rel), declared_bytes in sorted(raw_items.items()):
            if (jid, rel) in protected:
                protected_count += 1
                continue
            try:
                target = Path(self.jobs.path(jid, "out", *rel.split("/")))
            except (KeyError, ValueError):
                missing_count += 1
                continue
            try:
                st = os.lstat(target)
            except FileNotFoundError:
                missing_count += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                missing_count += 1
                continue
            if jobs_root not in target.resolve().parents:
                missing_count += 1
                continue
            deletable.append({"job_id": jid, "rel": rel, "path": target, "bytes": declared_bytes})

        base["deletable_files"] = len(deletable)
        base["deletable_bytes"] = sum(d["bytes"] for d in deletable)
        base["protected_files"] = protected_count
        base["already_missing_files"] = missing_count
        if not deletable:
            base["reason"] = (
                "原始帧已被其他未替代数据集引用，全部受保护保留"
                if protected_count
                else "中心磁盘上已没有可删除的原始帧文件"
            )
            return base, []
        base["eligible"] = True
        return base, deletable

    def purge_raw(
        self,
        rid,
        confirm_result_id,
        *,
        compact_result_id=None,
        actor="admin",
        note=None,
        allow_protected=True,
    ):
        rid = identifier(rid)
        if confirm_result_id != rid:
            raise ResultError(400, "confirmation_required", "删除原始帧必须显式确认 confirm_result_id 与版本 ID 一致")
        if note is not None:
            if not isinstance(note, str) or len(note) > 512 or "\x00" in note:
                raise ResultError(400, "invalid_note", "备注必须是 512 字以内的字符串")
            note = note.strip() or None
        with self._purge_lock:
            plan, deletable = self.purge_plan(rid, compact_result_id=compact_result_id)
            if not plan["eligible"]:
                raise ResultError(409, "raw_purge_unavailable", plan["reason"] or "当前不能删除该版本的原始帧")
            if not allow_protected and plan["protected_files"] > 0:
                raise ResultError(
                    403,
                    "admin_required",
                    f"该版本有 {plan['protected_files']} 个原始帧文件仍被其他未替代数据集引用保护，需要管理员权限执行删除",
                )
            deleted_files = 0
            deleted_bytes = 0
            skipped_files = 0
            touched_jobs = set()
            for item in deletable:
                path = item["path"]
                try:
                    st = os.lstat(path)
                except FileNotFoundError:
                    skipped_files += 1
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size != item["bytes"]:
                    skipped_files += 1
                    continue
                os.unlink(path)
                deleted_files += 1
                deleted_bytes += item["bytes"]
                touched_jobs.add(item["job_id"])
            record = {
                "purge_id": "rp-" + secrets.token_hex(6),
                "result_id": rid,
                "compact_result_id": plan["compact_result_id"],
                "at": time.time(),
                "actor": actor,
                "deleted_files": deleted_files,
                "deleted_bytes": deleted_bytes,
                "protected_files": plan["protected_files"],
                "skipped_files": skipped_files,
                "job_ids": sorted(touched_jobs),
                "note": note,
            }
            with self._db(True) as db:
                db.execute(
                    """INSERT INTO raw_purges
                       (purge_id, result_id, compact_result_id, at, actor, deleted_files, deleted_bytes,
                        protected_files, skipped_files, job_ids, note)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record["purge_id"], record["result_id"], record["compact_result_id"], record["at"],
                        record["actor"], record["deleted_files"], record["deleted_bytes"],
                        record["protected_files"], record["skipped_files"], json.dumps(record["job_ids"]),
                        record["note"],
                    ),
                )
            export_cache = getattr(self.jobs, "export_cache", None)
            cache_jobs = sorted({item["job_id"] for item in deletable} | touched_jobs)
            if export_cache is not None and cache_jobs:
                cleared_files = 0
                cleared_bytes = 0
                for cjid in cache_jobs:
                    res = export_cache.clear_job_best_effort(cjid)
                    cleared_files += res["deleted_files"]
                    cleared_bytes += res["deleted_bytes"]
                record["export_cache_cleared_files"] = cleared_files
                record["export_cache_cleared_bytes"] = cleared_bytes
            return record

    def status(self, rid):
        rid = identifier(rid)
        src_manifest = self.results.manifest(rid)
        archive_configured = self.jobs.dataset_archive is not None
        jobs_list = self._compact_jobs_for(rid)
        active_job = next((j for j in jobs_list if j["queue_state"] in ACTIVE_STATES), None)

        has_manifest = False
        is_compact = False
        has_job_files = False
        manifest_doc = None
        try:
            ds = dataset_download.Dataset(self.results, rid)
            has_manifest = True
            manifest_doc = json.loads(ds.manifest.decode("utf-8"))
            has_job_files = any(f["job"] is not None for _, files in ds.frames.values() for f in files)
            has_archive_files = any(f["job"] is None for _, files in ds.frames.values() for f in files)
            is_compact = has_archive_files and not has_job_files
        except ResultError:
            pass

        compact_report = self._read_compact_report(rid, manifest_doc) if (is_compact or any(
            s.get("name") == "compact-report" for s in (src_manifest.get("sources") or [])
        )) else None

        purge, _ = self.purge_plan(rid) if (has_manifest and has_job_files) else (
            {"result_id": rid, "eligible": False, "reason": None, "compact_result_id": None,
             "verified_frames": 0, "total_frames": len((manifest_doc or {}).get("frames") or []),
             "deletable_files": 0, "deletable_bytes": 0, "protected_files": 0,
             "already_missing_files": 0, "history": self.purge_history(rid)},
            [],
        )

        suggested_id = default_compact_result_id(rid)
        compact_result_id = purge.get("compact_result_id")
        if compact_result_id is None:
            for j in jobs_list:
                if j.get("source_result_id") == rid and j.get("target_result_id"):
                    try:
                        self.results.manifest(j["target_result_id"])
                        compact_result_id = j["target_result_id"]
                        break
                    except ResultError:
                        pass

        can_compact = bool(
            archive_configured and has_manifest and has_job_files and active_job is None and compact_result_id is None
        )
        resumable = bool(
            can_compact and any(j.get("source_result_id") == rid and j["queue_state"] == "done" for j in jobs_list)
        )
        return {
            "schema_version": 1,
            "result_id": rid,
            "archive_configured": archive_configured,
            "has_manifest": has_manifest,
            "is_compact": is_compact,
            "can_compact": can_compact,
            "resumable": resumable,
            "default_target_result_id": suggested_id,
            "compact_result_id": compact_result_id,
            "active_job": active_job,
            "compact_report": compact_report,
            "jobs": jobs_list[:10],
            "purge": purge,
        }

    def start(self, rid, options=None, *, actor=None, request_id=None):
        rid = identifier(rid)
        options = options or {}
        if not isinstance(options, dict):
            raise ValueError("compact request must be a JSON object")
        unknown = set(options) - {"result_id", "workers", "supersede", "experiment_commit"}
        if unknown:
            raise ValueError("unsupported compact option(s): " + ", ".join(sorted(unknown)))
        if self.jobs.dataset_archive is None:
            raise ResultError(409, "dataset_archive_unset", "中心未配置 --dataset-archive，不能生成精简版")
        src_manifest = self.results.manifest(rid)
        if not src_manifest.get("dataset"):
            raise ResultError(409, "not_a_dataset", "该结果不是数据集")
        ds = dataset_download.Dataset(self.results, rid)
        has_job_files = any(f["job"] is not None for _, files in ds.frames.values() for f in files)
        if not has_job_files:
            raise ResultError(409, "already_compact", "该版本已经是精简版，没有可转换的原始帧")

        target_rid = identifier(options["result_id"]) if options.get("result_id") else default_compact_result_id(rid)
        if target_rid == rid:
            raise ValueError("target result_id must differ from the source result_id")
        try:
            self.results.manifest(target_rid)
            raise ResultError(409, "result_exists", f"精简版结果 {target_rid} 已经存在")
        except ResultError as err:
            if err.code != "result_not_found":
                raise

        active = [j for j in self._compact_jobs_for(rid) if j["queue_state"] in ACTIVE_STATES]
        if active:
            raise ResultError(409, "compact_already_running", f"该版本已有精简作业正在进行：{active[0]['job_id']}")

        workers = options.get("workers")
        if workers is None:
            workers = min(6, max(1, os.cpu_count() or 1))
        if type(workers) is not int or not 1 <= workers <= 16:
            raise ValueError("workers must be an integer between 1 and 16")
        supersede = options.get("supersede", True)
        if type(supersede) is not bool:
            raise ValueError("supersede must be a boolean")

        requested_ref = options.get("experiment_commit") or "main"
        experiment_commit = job_experiment.resolve_ref(
            self.jobs.experiment_mirror, self.jobs.experiment_url, requested_ref
        )

        argv = [
            "--source-result", rid,
            "--target-result", target_rid,
            "--experiment-commit", experiment_commit,
            "--workers", str(workers),
            "--out", "@out",
            "--supersede" if supersede else "--no-supersede",
        ]
        spec = {
            "bin": "dataset_compact",
            "argv": argv,
            "label": f"生成精简版：{rid} → {target_rid}",
            "device_access": "none",
            "resources": [f"dataset-compact:{rid}"],
            **({"actor_id": actor} if actor else {}),
        }
        labels = src_manifest.get("labels") or {}
        research_store = getattr(self.jobs, "research", None)
        if research_store is not None and labels.get("research_id"):
            try:
                research_store.get("research", labels["research_id"])
                spec["research_id"] = labels["research_id"]
                if labels.get("direction_id"):
                    if research_store.get("direction", labels["direction_id"])["research_id"] == labels["research_id"]:
                        spec["direction_id"] = labels["direction_id"]
            except ValueError:
                pass

        job = self.jobs.start(spec, b"", request_id=request_id)
        return {
            "schema_version": 1,
            "source_result_id": rid,
            "target_result_id": target_rid,
            "experiment_commit": experiment_commit,
            "job": job,
        }


def validate_compact_argv(argv):
    """Validate argv for built-in bin `dataset_compact` so arbitrary scripts/paths cannot be executed."""
    if not isinstance(argv, list) or len(argv) != 11:
        raise ValueError("dataset_compact requires exact internal arguments")
    if (
        argv[0] != "--source-result"
        or argv[2] != "--target-result"
        or argv[4] != "--experiment-commit"
        or argv[6] != "--workers"
        or argv[8] != "--out"
        or argv[9] != "@out"
        or argv[10] not in ("--supersede", "--no-supersede")
    ):
        raise ValueError("invalid dataset_compact arguments")
    identifier(argv[1])
    identifier(argv[3])
    if not job_experiment.COMMIT.fullmatch(argv[5]):
        raise ValueError("dataset_compact requires a 40-character experiment commit")
    if not re.fullmatch(r"[0-9]{1,2}", argv[7]) or not 1 <= int(argv[7]) <= 16:
        raise ValueError("dataset_compact workers must be 1..16")


def extract_experiment_commit(argv):
    validate_compact_argv(argv)
    return argv[5]


def _main(argv=None):
    ap = argparse.ArgumentParser(description="Center worker: dataset compaction via HGamey/experiments")
    ap.add_argument("--source-result", required=True)
    ap.add_argument("--target-result", required=True)
    ap.add_argument("--experiment-commit", required=True)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--out", required=True)
    ap.add_argument("--supersede", action="store_true", default=True)
    ap.add_argument("--no-supersede", dest="supersede", action="store_false")
    args = ap.parse_args(argv)

    data_root = os.environ.get("HG_DATA_ROOT")
    jobs_dir = os.environ.get("HG_JOBS_DIR")
    archive_root = os.environ.get("HG_DATASET_ARCHIVE")
    node_id = os.environ.get("PF_NODE_ID")
    job_id = os.environ.get("PF_JOB_ID")
    job_in = os.environ.get("PF_JOB_IN")
    if not all((data_root, jobs_dir, archive_root, node_id, job_id, job_in)):
        sys.exit("dataset_compact: missing required node environment variables")
    checkout_dir = os.path.join(job_in, job_experiment.CHECKOUT)
    history_raw = os.environ.get("HG_HISTORY_ROOTS")
    history_dirs = json.loads(history_raw) if history_raw else []
    try:
        run_compact_job(
            args.source_result,
            args.target_result,
            args.experiment_commit,
            args.workers,
            args.supersede,
            args.out,
            data_root,
            jobs_dir,
            archive_root,
            node_id,
            job_id,
            checkout_dir,
            history_dirs=history_dirs,
        )
    except (CompactError, ResultError, OSError, ValueError) as exc:
        sys.exit(f"dataset_compact: {exc}")


if __name__ == "__main__":
    _main()
