"""Downloading a registered dataset version: one raw file, one frame, or the whole version.

The files come from the result's dataset manifest, its source named dataset-manifest: JSON whose frames each list
tiers → channels → {"path": "job:<job>:<path>", "bytes": n, …}. A path may instead be archive:<path>, a file under the
dataset archive the center is started with (--dataset-archive), e.g. a lossless compact copy kept after the job's raw
output was removed; one manifest may mix both. A frame is named <job[:8]>-<frame> after its own job and frame fields,
as the previews index names it, or frame-<n> without them.

A frame or the whole version comes as a tar laid out from the manifest alone (fixed headers, the declared byte counts),
so its length is known before the first byte and any range of it can be sent from any offset: a broken download
resumes with Range and If-Range on the same ETag. Under one folder named after the version (and the frame) the archive
holds dataset-manifest.json (whole version only), each frame's frame.json (its manifest entry, each file with its place
in the archive) and the files as <frame>/<tier>/<channel>.<ext>, the extension that of the file's path. A file whose
size is not the declared one stops the download before anything is sent.
"""
import hashlib
import json
import os
import re
import struct
import tarfile
from urllib.parse import quote
import zlib

from artifact_io import relative_path
from node_results import ResultError
from range_tar import RangeTar

SOURCE, MANIFEST_LIMIT = "dataset-manifest", 64 << 20
REF, NAME = re.compile(r"(?:job:([0-9a-f]{12})|archive):(.+)\Z"), re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}\Z")
TIER_DIM_RE = re.compile(r"(\d+)x(\d+)\Z")
INLINE_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


_PNG_VALID_DEPTHS = {
    0: (1, 2, 4, 8, 16),
    2: (8, 16),
    3: (1, 2, 4, 8),
    4: (8, 16),
    6: (8, 16),
}


def read_png_dimensions(stream):
    """Read `(width, height)` from a strictly validated 33-byte PNG signature + IHDR chunk (length,
    type, fields, and CRC-32) without disturbing stream position."""
    pos = stream.tell()
    try:
        stream.seek(0)
        head = stream.read(33)
        if len(head) != 33 or head[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        ihdr_len = struct.unpack(">I", head[8:12])[0]
        if ihdr_len != 13 or head[12:16] != b"IHDR":
            return None
        w, h, bit_depth, color_type, compression, flt, interlace = struct.unpack(">IIBBBBB", head[16:29])
        expected_crc = struct.unpack(">I", head[29:33])[0]
        actual_crc = zlib.crc32(head[12:29]) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            return None
        if not (1 <= w <= 0x7FFFFFFF and 1 <= h <= 0x7FFFFFFF):
            return None
        if color_type not in _PNG_VALID_DEPTHS or bit_depth not in _PNG_VALID_DEPTHS[color_type]:
            return None
        if compression != 0 or flt != 0 or interlace not in (0, 1):
            return None
        return w, h
    except OSError:
        pass
    finally:
        try:
            stream.seek(pos)
        except OSError:
            pass
    return None


def invalid(message):
    return ResultError(409, "dataset_manifest_invalid", message)


def safe(value):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:64]


class Dataset:
    def __init__(self, results, rid):
        self.results, self.rid, self.archive = results, rid, results.jobs.dataset_archive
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
                ref = REF.match(item.get("path", "")) if isinstance(item, dict) else None
                size = item.get("bytes") if isinstance(item, dict) else None
                if not NAME.match(channel) or ref is None or type(size) is not int or size < 0:
                    raise invalid(f"frame {name}: {tier}/{channel} needs a job: or archive: path and its bytes")
                extension = os.path.splitext(ref.group(2))[1]
                sz = item.get("size")
                dims = (list(sz) if isinstance(sz, list) and len(sz) == 2
                        and all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in sz) else None)
                files.append({"tier": tier, "channel": channel, "job": ref.group(1), "path": relative_path(ref.group(2)),
                              "bytes": size, "file": f"{tier}/{channel}{extension if EXTENSION.match(extension) else ''}",
                              **({"size": dims} if dims else {})})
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
        """What there is: frames with their sizes, tiers with their channels, native dimensions per tier,
        inline-viewable lossless raster channels, and each <tier>/<channel>'s file extension."""
        archive = Archive(self, None)
        tiers, found, tier_sizes, inline_channels = {}, {}, {}, {}
        for _, files in self.frames.values():
            for f in files:
                t = f["tier"]
                ch = f["channel"]
                tiers.setdefault(t, [])
                if ch not in tiers[t]:
                    tiers[t].append(ch)
                ext = os.path.splitext(f["file"])[1].lower()
                found.setdefault(f"{t}/{ch}", set()).add(os.path.splitext(f["file"])[1])
                if ext in INLINE_IMAGE_MIME:
                    ic = inline_channels.setdefault(t, [])
                    if ch not in ic:
                        ic.append(ch)
                if t not in tier_sizes:
                    if f.get("size"):
                        tier_sizes[t] = {"width": f["size"][0], "height": f["size"][1]}
                    else:
                        m = TIER_DIM_RE.fullmatch(t)
                        if m:
                            tier_sizes[t] = {"width": int(m.group(1)), "height": int(m.group(2))}
        # Preserve exact per-frame PNG listing (including mixed raw/compact archives).
        png = {name: [f"{f['tier']}/{f['channel']}" for f in files if f["file"].lower().endswith(".png")]
               for name, (_, files) in self.frames.items()}
        return {"result_id": self.rid, "png": png, "frames": [{"name": name, "bytes": sum(f["bytes"] for f in files)}
                                                  for name, (_, files) in self.frames.items()],
                "tiers": tiers, "tier_sizes": tier_sizes, "inline_channels": inline_channels,
                "native_preview_url_template": f"/dash/api/results/{quote(self.rid, safe='')}/download?frame={{frame}}&tier={{tier}}&channel={{channel}}&inline=1",
                "extensions": {key: kinds.pop() for key, kinds in found.items() if len(kinds) == 1},
                "files": sum(len(files) for _, files in self.frames.values()),
                "bytes": sum(f["bytes"] for _, files in self.frames.values() for f in files),
                "archive_bytes": archive.size, "filename": archive.filename}

    def open(self, item):
        """The file, checked against its declared size: a job's output, or (job None) a file under the archive
        (falling back to configured directory+archive_frames storage targets in config order)."""
        if item["job"] is not None:
            stream = self.results.jobs.center.artifacts.open_output(item["job"], item["path"])
        else:
            storage = getattr(self.results.jobs, "dataset_storage", None)
            has_fallback = storage is not None and storage.has_archive_fallback()
            if self.archive is None and not has_fallback:
                raise ResultError(409, "dataset_archive_unset", f"archive:{item['path']} needs the center started with --dataset-archive")
            stream = None
            if self.archive is not None:
                try:
                    stream = self.archive.open_file(item["path"])
                except FileNotFoundError:
                    stream = None
            if stream is None:
                if has_fallback:
                    stream = storage.open_archive_fallback(item["path"])
                else:
                    raise FileNotFoundError(item["path"])
        if os.fstat(stream.fileno()).st_size != item["bytes"]:
            stream.close()
            raise ResultError(409, "dataset_file_changed", f"{item['job'] or 'archive'}:{item['path']} is not the size the manifest declares")
        return stream


class Archive(RangeTar):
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
        def entries():
            for arcname, data in members:
                info = tarfile.TarInfo(arcname)
                info.size = len(data) if isinstance(data, bytes) else data["bytes"]
                info.mtime, info.mode = dataset.mtime, 0o644
                yield info, data

        # Include zero-length members in the existence/size check as well.
        self.files = [data for _, data in members if isinstance(data, dict)]
        super().__init__(entries(), dataset.open)

    def check(self):
        """Every file is there at its declared size, before the first byte goes out."""
        for item in self.files:
            self.dataset.open(item).close()
