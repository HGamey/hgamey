"""Downloading a registered dataset version: one raw file, one frame, or the whole version.

The files come from the result's dataset manifest, its source named dataset-manifest: JSON whose frames each list
tiers → channels → {"path": "job:<job>:<path>", "bytes": n, …}. A frame is named <job[:8]>-<frame> after its own job
and frame fields, as the previews index names it, or frame-<n> without them.

A frame or the whole version comes as a tar laid out from the manifest alone (fixed headers, the declared byte counts),
so its length is known before the first byte and any range of it can be sent from any offset: a broken download
resumes with Range and If-Range on the same ETag. Under one folder named after the version (and the frame) the archive
holds dataset-manifest.json (whole version only), each frame's frame.json (its manifest entry, each file with its place
in the archive) and the raw files as <frame>/<tier>/<channel>.<ext>. A file whose size is not the declared one stops
the download before anything is sent.
"""
import hashlib
import json
import os
import re
import tarfile

from artifact_io import relative_path
from node_results import ResultError

SOURCE, MANIFEST_LIMIT = "dataset-manifest", 64 << 20
JOB_REF, NAME = re.compile(r"job:([0-9a-f]{12}):(.+)\Z"), re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}\Z")
BLOCK, RECORD = 512, 10240


def invalid(message):
    return ResultError(409, "dataset_manifest_invalid", message)


def safe(value):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:64]


class Dataset:
    def __init__(self, results, rid):
        self.results, self.rid = results, rid
        stream, info = results.source(rid, SOURCE)
        with stream:
            if info["size"] > MANIFEST_LIMIT:
                raise ResultError(413, "dataset_manifest_too_large", "dataset manifest exceeds 64 MiB")
            self.manifest = stream.read()
        self.etag, self.mtime = info["sha256"], int(results.get(rid)["registered_at"])
        try:
            frames = json.loads(self.manifest)["frames"]
        except (ValueError, KeyError, TypeError):
            raise invalid("dataset manifest has no frames list") from None
        if not isinstance(frames, list):
            raise invalid("dataset manifest has no frames list")
        self.frames = {}
        for number, entry in enumerate(frames, 1):
            if not isinstance(entry, dict) or not isinstance(entry.get("tiers"), dict):
                raise invalid(f"frame {number} lists no tiers")
            job, frame = entry.get("job"), entry.get("frame")
            name = f"{job[:8]}-{safe(frame)}" if isinstance(job, str) and frame is not None else f"frame-{number:04d}"
            if name in self.frames:
                raise invalid(f"two frames are named {name}")
            self.frames[name] = (entry, self._files(entry["tiers"], name))

    @staticmethod
    def _files(tiers, name):
        files = []
        for tier, channels in tiers.items():
            if not NAME.match(tier) or not isinstance(channels, dict):
                raise invalid(f"frame {name}: tier {tier!r} is not a plain name")
            for channel, item in channels.items():
                ref = JOB_REF.match(item.get("path", "")) if isinstance(item, dict) else None
                size = item.get("bytes") if isinstance(item, dict) else None
                if not NAME.match(channel) or ref is None or type(size) is not int or size < 0:
                    raise invalid(f"frame {name}: {tier}/{channel} needs a job: path and its bytes")
                extension = os.path.splitext(ref.group(2))[1]
                files.append({"tier": tier, "channel": channel, "job": ref.group(1), "path": relative_path(ref.group(2)),
                              "bytes": size, "file": f"{tier}/{channel}{extension if EXTENSION.match(extension) else ''}"})
        return files

    def frame(self, name):
        if name not in self.frames:
            raise ResultError(404, "dataset_frame_not_found", "no frame of this name in the dataset manifest")
        return self.frames[name]

    def raw(self, name, tier, channel):
        _, files = self.frame(name)
        item = next((f for f in files if f["tier"] == tier and f["channel"] == channel), None)
        if item is None:
            raise ResultError(404, "dataset_file_not_found", "this frame has no such tier and channel")
        return item, f"{name}_{tier}_{channel}{os.path.splitext(item['file'])[1]}"

    def listing(self):
        archive = Archive(self, None)
        tiers = {}
        for _, files in self.frames.values():
            for f in files:
                tiers.setdefault(f["tier"], [])
                if f["channel"] not in tiers[f["tier"]]:
                    tiers[f["tier"]].append(f["channel"])
        return {"result_id": self.rid, "frames": [{"name": name, "bytes": sum(f["bytes"] for f in files)}
                                                  for name, (_, files) in self.frames.items()],
                "tiers": tiers, "files": sum(len(files) for _, files in self.frames.values()),
                "bytes": sum(f["bytes"] for _, files in self.frames.values() for f in files),
                "archive_bytes": archive.size, "filename": archive.filename}

    def open(self, item):
        """The raw file, checked against its declared size."""
        stream = self.results.jobs.center.artifacts.open_output(item["job"], item["path"])
        if os.fstat(stream.fileno()).st_size != item["bytes"]:
            stream.close()
            raise ResultError(409, "dataset_file_changed", f"{item['job']}:{item['path']} is not the size the manifest declares")
        return stream


class Archive:
    """The tar of one frame (name) or of the whole version (None), as segments: bytes, or (file item) to copy."""

    def __init__(self, dataset, name):
        self.dataset, root = dataset, dataset.rid if name is None else f"{dataset.rid}-{name}"
        self.filename = root + ".tar"
        self.etag = hashlib.sha256(f"{dataset.etag}\n{name or ''}\ntar-v1".encode()).hexdigest()[:32]
        members = [(f"{root}/dataset-manifest.json", dataset.manifest)] if name is None else []
        for frame in ([name] if name is not None else dataset.frames):
            entry, files = dataset.frame(frame)
            folder = root if name is not None else f"{root}/{frame}"
            listed = json.loads(json.dumps(entry))
            for f in files:
                listed["tiers"][f["tier"]][f["channel"]]["file"] = f["file"]
            members.append((f"{folder}/frame.json", (json.dumps({"dataset": dataset.rid, "name": frame, **listed},
                                                                ensure_ascii=False, indent=1) + "\n").encode()))
            members += [(f"{folder}/{f['file']}", f) for f in files]
        self.segments = []
        for arcname, data in members:
            info = tarfile.TarInfo(arcname)
            info.size, info.mtime, info.mode = len(data) if isinstance(data, bytes) else data["bytes"], dataset.mtime, 0o644
            self.segments.append(info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape"))
            self.segments.append(data)
            if info.size % BLOCK:
                self.segments.append(bytes(BLOCK - info.size % BLOCK))
        used = sum(len(s) if isinstance(s, bytes) else s["bytes"] for s in self.segments) + 2 * BLOCK
        self.segments.append(bytes(2 * BLOCK + (-used) % RECORD))
        self.size = used + (-used) % RECORD

    def check(self):
        """Every file is there at its declared size, before the first byte goes out."""
        for segment in self.segments:
            if isinstance(segment, dict):
                self.dataset.open(segment).close()

    def write(self, out, start, end):
        at = 0
        for segment in self.segments:
            size = len(segment) if isinstance(segment, bytes) else segment["bytes"]
            lo, hi = max(start, at), min(end, at + size)
            if lo < hi:
                if isinstance(segment, bytes):
                    out.write(segment[lo - at:hi - at])
                else:
                    with self.dataset.open(segment) as stream:
                        stream.seek(lo - at)
                        left = hi - lo
                        while left:
                            block = stream.read(min(left, 1 << 20))
                            if not block:
                                raise OSError(f"{segment['job']}:{segment['path']} ended early")
                            out.write(block)
                            left -= len(block)
            at += size
            if at >= end:
                break
