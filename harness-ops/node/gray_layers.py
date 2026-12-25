"""Registered Vulkan/GLES gray-layer (.so) versions, per-API default selection, audit log, and worker materialization."""
from contextlib import closing, contextmanager
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zlib
from urllib.parse import urlencode

from artifact_io import SafeRoot


SCHEMA_VERSION = 1
MAX_SO_BYTES = 64 << 20  # 64 MiB
SUPPORTED_APIS = ("vulkan", "gles")
DEFAULT_API = "vulkan"
DEFAULT_FILENAMES = {
    "vulkan": "libVkLayer_refknobs.so",
    "gles": "libGLES_layer_refknobs.so",
}
FALLBACK_PATHS = {
    "vulkan": "knobs/gray/build/out/libVkLayer_refknobs.so",
    "gles": "knobs/gray/gles_build/out/libGLES_layer_refknobs.so",
}
_CLI_API_ALIASES = {
    "vulkan": "vulkan",
    "vk": "vulkan",
    "gles": "gles",
    "opengles": "gles",
    "egl": "gles",
}
DEFAULT_FILENAME = DEFAULT_FILENAMES[DEFAULT_API]
ELF_MAGIC = b"\x7fELF"
WORKER_CHUNK_BYTES = 256 << 10  # 256 KiB chunks so slow WAN/relay links stay well under per-request read timeout
WORKER_FETCH_TIMEOUT_S = 60
WORKER_FETCH_ATTEMPTS = 4
WORKER_FETCH_BACKOFF_S = 1.0

LAYER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.so$")

_NON_LAYER_GRAY_SUBS = frozenset({
    "status", "off", "session-status", "session-action",
    "session-recover", "refbench-recover", "npuop-restore",
    "help", "-h", "--help",
})


class GrayLayerError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    @property
    def payload(self):
        out = {"code": self.code, "error": self.message}
        if self.details:
            out["details"] = self.details
        return out


def _clean_text(value, field, *, max_len=2000, required=False):
    if value is None:
        if required:
            raise GrayLayerError(400, "invalid_request", f"{field} is required")
        return ""
    if not isinstance(value, str):
        raise GrayLayerError(400, "invalid_request", f"{field} must be a string")
    text = value.strip()
    if required and not text:
        raise GrayLayerError(400, "invalid_request", f"{field} must be non-empty")
    if len(text) > max_len:
        raise GrayLayerError(400, "invalid_request", f"{field} exceeds {max_len} characters")
    return text


def _validate_commit(value):
    if not isinstance(value, str):
        raise GrayLayerError(400, "invalid_request", "source_commit must be a lowercase hex git SHA (7-40 chars)")
    commit = value.strip().lower()
    if not COMMIT_RE.fullmatch(commit):
        raise GrayLayerError(400, "invalid_request", "source_commit must be 7-40 hex characters")
    return commit


def _validate_layer_id(value, fallback_commit):
    if value is None or (isinstance(value, str) and not value.strip()):
        return fallback_commit
    if not isinstance(value, str):
        raise GrayLayerError(400, "invalid_request", "layer_id must be a string")
    lid = value.strip()
    if lid.lower() == "default" or not LAYER_ID_RE.fullmatch(lid):
        raise GrayLayerError(400, "invalid_request",
                             "layer_id must be 1-64 letters, digits, dots, underscores, or hyphens (and not 'default')")
    return lid


def _validate_api(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_API
    if not isinstance(value, str):
        raise GrayLayerError(400, "invalid_request", "api must be 'vulkan' or 'gles'")
    api = value.strip().lower()
    if api not in SUPPORTED_APIS:
        raise GrayLayerError(400, "invalid_request", f"api must be one of {', '.join(SUPPORTED_APIS)}")
    return api


def _validate_filename(value, api=DEFAULT_API):
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_FILENAMES.get(api, DEFAULT_FILENAME)
    if not isinstance(value, str):
        raise GrayLayerError(400, "invalid_request", "filename must be a string")
    name = os.path.basename(value.strip())
    if not FILENAME_RE.fullmatch(name):
        raise GrayLayerError(400, "invalid_request", "filename must be a simple *.so filename")
    return name


def _validate_evidence_jobs(value):
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p for p in re.split(r"[\s,;]+", value.strip()) if p]
    elif isinstance(value, list):
        parts = value
    else:
        raise GrayLayerError(400, "invalid_request", "evidence_jobs must be a list of 12-hex job IDs")
    if len(parts) > 32:
        raise GrayLayerError(400, "invalid_request", "evidence_jobs accepts at most 32 job IDs")
    cleaned = []
    seen = set()
    for item in parts:
        if not isinstance(item, str) or not JOB_ID_RE.fullmatch(item.strip()):
            raise GrayLayerError(400, "invalid_request", f"invalid evidence job ID: {item!r}")
        jid = item.strip()
        if jid not in seen:
            seen.add(jid)
            cleaned.append(jid)
    return cleaned


def _validate_so_bytes(data):
    if not isinstance(data, (bytes, bytearray)):
        raise GrayLayerError(400, "invalid_request", "binary payload is required")
    data = bytes(data)
    if not data:
        raise GrayLayerError(400, "invalid_binary", "uploaded .so file is empty")
    if len(data) > MAX_SO_BYTES:
        raise GrayLayerError(413, "binary_too_large", f".so exceeds {MAX_SO_BYTES >> 20} MiB limit")
    if not data.startswith(ELF_MAGIC):
        raise GrayLayerError(400, "invalid_binary", "uploaded file is not an ELF shared object (missing \\x7fELF magic)")
    return data


def _extract_so_arg(argv):
    """Return (has_so, value) from an argv list."""
    for idx, arg in enumerate(argv):
        if arg == "--so":
            return True, (argv[idx + 1] if idx + 1 < len(argv) else "")
        if arg.startswith("--so="):
            return True, arg[len("--so="):]
    return False, None


def _parse_cli_api(raw):
    if not isinstance(raw, str):
        raise ValueError(f"unsupported --api {raw!r}; expected vulkan or gles")
    key = raw.strip().lower()
    if key not in _CLI_API_ALIASES:
        raise ValueError(f"unsupported --api {raw!r}; expected vulkan or gles")
    return _CLI_API_ALIASES[key]


def _extract_command_api(binname, argv):
    """Return the target graphics API ('vulkan' or 'gles') for a phonefarm gray-layer command, or None if N/A.

    Mirrors phonefarm's LayerApi::parse (--api <vulkan|vk|gles|opengles|egl>), rejects
    unsupported --api=... syntax, invalid values, and conflicting repeated --api flags.
    """
    if binname != "phonefarm" or not isinstance(argv, list) or not argv:
        return None
    sub = argv[0]
    if sub in ("frame-audit", "eval"):
        return DEFAULT_API
    if sub != "gray-layer" or len(argv) < 2 or argv[1] in _NON_LAYER_GRAY_SUBS:
        return None
    if any(a in ("--help", "-h") for a in argv):
        return None
    seen = []
    idx = 1
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            break
        if arg.startswith("--api="):
            raise ValueError("phonefarm gray-layer expects '--api <vulkan|gles>', not '--api=...'")
        if arg == "--api":
            if idx + 1 >= len(argv):
                raise ValueError("--api requires a value (vulkan or gles)")
            seen.append(_parse_cli_api(argv[idx + 1]))
            idx += 2
            continue
        idx += 1
    if len(set(seen)) > 1:
        raise ValueError("conflicting --api values in gray-layer command")
    return seen[-1] if seen else DEFAULT_API


def _uses_layer_placeholder(argv):
    return any("@layer" in a for a in argv)


def _needs_default_gray_layer(binname, argv):
    if not isinstance(argv, list):
        return False
    if _uses_layer_placeholder(argv):
        return True
    if binname != "phonefarm" or not argv:
        return False
    if any(a in ("--help", "-h") for a in argv):
        return False
    sub = argv[0]
    if sub == "gray-layer":
        if len(argv) < 2:
            return False
        if argv[1] in _NON_LAYER_GRAY_SUBS:
            return False
        return True
    if sub in ("frame-audit", "eval"):
        if len(argv) >= 2 and argv[1] in ("help", "-h", "--help"):
            return False
        return True
    return False


def validate_frozen_spec(value, *, binname=None, argv=None):
    """Validate a center-resolved gray_layer object attached to a job spec."""
    if not isinstance(value, dict):
        raise ValueError("gray_layer must be a resolved layer object")
    required = {"layer_id", "source_commit", "sha256", "size_bytes", "filename", "selection"}
    allowed = required | {"api"}
    if not required.issubset(value) or not set(value).issubset(allowed):
        raise ValueError("gray_layer object has invalid fields")
    lid = value["layer_id"]
    commit = value["source_commit"]
    sha = value["sha256"]
    size = value["size_bytes"]
    filename = value["filename"]
    selection = value["selection"]
    api = value.get("api", DEFAULT_API)
    if not isinstance(lid, str) or not LAYER_ID_RE.fullmatch(lid):
        raise ValueError("gray_layer.layer_id is invalid")
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise ValueError("gray_layer.source_commit is invalid")
    if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
        raise ValueError("gray_layer.sha256 is invalid")
    if not isinstance(size, int) or isinstance(size, bool) or not (1 <= size <= MAX_SO_BYTES):
        raise ValueError("gray_layer.size_bytes is invalid")
    if not isinstance(filename, str) or not FILENAME_RE.fullmatch(filename):
        raise ValueError("gray_layer.filename is invalid")
    if selection not in ("default", "explicit"):
        raise ValueError("gray_layer.selection must be 'default' or 'explicit'")
    if not isinstance(api, str) or api not in SUPPORTED_APIS:
        raise ValueError("gray_layer.api must be 'vulkan' or 'gles'")
    if binname is not None:
        command_api = _extract_command_api(binname, argv)
        if command_api is not None and api != command_api:
            raise ValueError(
                f"gray layer {lid} is registered for api={api}, but command targets api={command_api}"
            )
    out = {
        "layer_id": lid,
        "source_commit": commit,
        "sha256": sha,
        "size_bytes": size,
        "filename": filename,
        "selection": selection,
    }
    if api != DEFAULT_API:
        out["api"] = api
    return out


def same_frozen_spec(prior_gl, cur_gl, *, store=None, jobs=None, jid=None):
    """Return True when cur_gl represents the same registered layer as prior_gl on idempotent retry.

    Only bridges a legacy 6-field GLES record (saved before the api field existed) and its upgraded
    7-field representation, verifying the immutable registry record's api, version, and digest.
    """
    if not isinstance(prior_gl, dict) or not isinstance(cur_gl, dict):
        return False
    if prior_gl == cur_gl:
        return True
    legacy_keys = {"layer_id", "source_commit", "sha256", "size_bytes", "filename", "selection"}
    if set(prior_gl) != legacy_keys or set(cur_gl) != (legacy_keys | {"api"}):
        return False
    api = cur_gl.get("api")
    if api not in SUPPORTED_APIS or api == DEFAULT_API:
        return False
    if any(prior_gl[k] != cur_gl[k] for k in legacy_keys):
        return False
    if store is not None:
        try:
            rec = store.get(cur_gl["layer_id"])
        except GrayLayerError:
            return False
    elif jobs is not None and jid is not None:
        try:
            rec = _fetch_layer_meta_from_center(jobs, jid, cur_gl)
        except ValueError:
            return False
    else:
        return False
    return (
        isinstance(rec, dict)
        and rec.get("api") == api
        and rec.get("sha256") == cur_gl["sha256"]
        and rec.get("size_bytes") == cur_gl["size_bytes"]
        and rec.get("source_commit") == cur_gl["source_commit"]
        and rec.get("filename") == cur_gl["filename"]
    )


def _validate_verified_meta(meta, frozen, raw_gl, *, binname=None, argv=None):
    if not isinstance(meta, dict):
        raise ValueError("center gray-layer verification payload must be an object")
    api = meta.get("api")
    if not isinstance(api, str) or api not in SUPPORTED_APIS:
        raise ValueError(f"center gray-layer verification returned unsupported api={api!r}")
    for key in ("layer_id", "sha256", "size_bytes", "source_commit", "filename"):
        if meta.get(key) != frozen[key]:
            raise ValueError(f"gray layer {frozen['layer_id']} {key} does not match center registry")
    if "api" in raw_gl and raw_gl["api"] != api:
        raise ValueError(
            f"gray layer {frozen['layer_id']} is registered on center for api={api}, not api={raw_gl['api']}"
        )
    if binname is not None:
        command_api = _extract_command_api(binname, argv)
        if command_api is not None and api != command_api:
            raise ValueError(
                f"gray layer {frozen['layer_id']} is registered on center for api={api}, "
                f"but command targets api={command_api}"
            )
    out = dict(frozen)
    if api != DEFAULT_API:
        out["api"] = api
    else:
        out.pop("api", None)
    verified = {
        "layer_id": frozen["layer_id"],
        "api": api,
        "sha256": frozen["sha256"],
        "size_bytes": frozen["size_bytes"],
        "source_commit": frozen["source_commit"],
        "filename": frozen["filename"],
    }
    return out, verified


def _exchange_with_retry(
    url,
    path,
    headers,
    *,
    max_bytes,
    timeout=None,
    attempts=None,
    backoff_s=None,
):
    """GET from center with bounded retry on transient transport errors and 5xx responses."""
    import http.client
    from node_connector import exchange
    if timeout is None:
        timeout = WORKER_FETCH_TIMEOUT_S
    if attempts is None:
        attempts = WORKER_FETCH_ATTEMPTS
    if backoff_s is None:
        backoff_s = WORKER_FETCH_BACKOFF_S
    last_error = None
    last_response = None
    for attempt in range(max(1, int(attempts))):
        try:
            response = exchange(
                url,
                "GET",
                path,
                headers=headers,
                timeout=timeout,
                max_bytes=max_bytes,
            )
            if response["status"] < 500 or attempt + 1 >= attempts:
                return response
            last_response = response
            last_error = None
        except (OSError, http.client.HTTPException) as error:
            last_error = error
            last_response = None
            if attempt + 1 >= attempts:
                raise
        if backoff_s > 0:
            time.sleep(min(8.0, backoff_s * (2 ** attempt)))
    if last_error is not None:
        raise last_error
    return last_response


def _fetch_layer_meta_from_center(jobs, jid, frozen):
    import http.client
    config = getattr(jobs, "connection", None)
    if not isinstance(config, dict) or not config.get("url") or not config.get("token") or not config.get("center_id"):
        raise ValueError(
            f"cannot verify gray layer {frozen['layer_id']} API: execution node has no center connection"
        )
    try:
        response = _exchange_with_retry(
            config["url"],
            f"/node-connect/gray-layers/{jid}/{frozen['sha256']}/meta",
            headers={
                "Authorization": "Bearer " + config["token"],
                "X-Expected-Node-ID": config["center_id"],
            },
            max_bytes=64 << 10,
        )
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise ValueError(
            f"cannot verify gray layer {frozen['layer_id']} API on center: {error}"
        ) from None
    if response["status"] != 200:
        detail = ""
        try:
            payload = json.loads(response["body"])
            if isinstance(payload, dict) and payload.get("error"):
                detail = f": {payload['error']}"
        except ValueError:
            pass
        raise ValueError(
            f"cannot verify gray layer {frozen['layer_id']} API on center (HTTP {response['status']}{detail})"
        )
    try:
        return json.loads(response["body"])
    except ValueError as error:
        raise ValueError(
            f"cannot verify gray layer {frozen['layer_id']} API on center: invalid JSON ({error})"
        ) from None


def verify_for_worker(jobs, jid, spec):
    """Confirm a remote job's frozen gray_layer identity and true API against center during preparation."""
    raw_gl = spec.get("gray_layer") if isinstance(spec, dict) else None
    if not isinstance(raw_gl, dict):
        raise ValueError("spec gray_layer must be a resolved layer object")
    frozen = validate_frozen_spec(raw_gl)
    meta = _fetch_layer_meta_from_center(jobs, jid, frozen)
    _, verified = _validate_verified_meta(
        meta, frozen, raw_gl, binname=spec.get("bin"), argv=spec.get("argv")
    )
    return verified


def verify_prepared_for_launch(jobs, jid, spec, prepared):
    """Validate frozen gray_layer metadata and prepared binary before spawning a worker.

    Protects queued jobs created before an upgrade: resolves the authoritative registered API on
    center/standalone nodes or via center verification on execution nodes, rejects cross-API or
    unconfirmed/unregistered/tampered layers before execution, and confirms the prepared binary
    matches the frozen digest and size.
    """
    raw_gl = spec.get("gray_layer") if isinstance(spec, dict) else None
    gl_path = prepared.get("gray_layer_path") if isinstance(prepared, dict) else None
    if raw_gl is None and not gl_path:
        return None
    if raw_gl is None:
        raise ValueError("prepared gray_layer_path has no gray_layer spec")
    if not isinstance(raw_gl, dict):
        raise ValueError("spec gray_layer must be a resolved layer object")
    if not isinstance(gl_path, str) or not gl_path:
        raise ValueError("spec gray_layer is missing prepared gray_layer_path")
    store = getattr(jobs, "gray_layers", None)
    if store is not None:
        resolved = store.resolve_for_spec(spec, resolve_default=False)
        frozen = resolved["gray_layer"]
    else:
        base = validate_frozen_spec(raw_gl)
        verified_meta = prepared.get("gray_layer_verified")
        if verified_meta is None:
            verified_meta = _fetch_layer_meta_from_center(jobs, jid, base)
        frozen, _ = _validate_verified_meta(
            verified_meta, base, raw_gl, binname=spec.get("bin"), argv=spec.get("argv")
        )
    if not _verify_file(gl_path, frozen["sha256"], frozen["size_bytes"]):
        raise ValueError(f"prepared gray layer binary for {frozen['layer_id']} is missing or corrupted")
    return frozen


def _blob_dir(data_root):
    return os.path.join(data_root, "_gray_layers", "blobs")


def _blob_path(data_root, sha256):
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise ValueError("invalid gray layer sha256")
    return os.path.join(_blob_dir(data_root), sha256 + ".so")


def _verify_file(path, expected_sha256, expected_size):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    if st.st_size != expected_size:
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        head = fh.read(4)
        if head != ELF_MAGIC:
            return False
        digest.update(head)
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected_sha256


def _install_blob_atomic(data_root, sha256, data):
    bdir = _blob_dir(data_root)
    os.makedirs(bdir, mode=0o755, exist_ok=True)
    target = _blob_path(data_root, sha256)
    if _verify_file(target, sha256, len(data)):
        return target
    fd, tmp = tempfile.mkstemp(prefix=f".tmp-{sha256[:12]}-", dir=bdir)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def _write_prepare_progress(jobs, jid, payload):
    """Best-effort atomic progress update visible on /jobs/<id> during slow remote prepare fetches."""
    try:
        store = getattr(jobs, "_read_root", None)
        if store is not None:
            store.write_json(f"{jid}/prepare-progress.json", payload)
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        p = jobs.path(jid, "prepare-progress.json")
        tmp = p + f".tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        pass


def _decode_gray_chunk(response, expected_max):
    headers = {k.lower(): v for k, v in (response.get("headers") or {}).items()}
    comp = (headers.get("x-hg-compressed") or "").strip().lower()
    body = response["body"]
    if not comp:
        return body
    if comp != "zlib":
        raise ValueError(f"unsupported gray-layer chunk compression: {comp}")
    try:
        dec = zlib.decompressobj()
        raw = dec.decompress(body, expected_max + 1)
        if not dec.eof or dec.unconsumed_tail or len(raw) > expected_max:
            raise ValueError("compressed gray-layer chunk truncated or exceeded expected length")
        return raw
    except zlib.error as error:
        raise ValueError(f"compressed gray-layer chunk decode failed: {error}") from None


def _fetch_blob_from_center(jobs, jid, sha256, expected_size, *, layer_id=None):
    import http.client
    config = jobs.connection
    bdir = _blob_dir(jobs.data_root)
    os.makedirs(bdir, mode=0o755, exist_ok=True)
    target = _blob_path(jobs.data_root, sha256)
    if _verify_file(target, sha256, expected_size):
        return target
    fd, tmp = tempfile.mkstemp(prefix=f".fetch-{sha256[:12]}-", dir=bdir)
    digest = hashlib.sha256()
    written = 0
    chunk_index = 0
    _write_prepare_progress(jobs, jid, {
        "stage": "gray_layer_download",
        "layer_id": layer_id,
        "sha256": sha256,
        "received_bytes": 0,
        "total_bytes": expected_size,
        "chunks": 0,
        "updated_at": time.time(),
    })
    try:
        with os.fdopen(fd, "wb") as fh:
            offset = 0
            while offset < expected_size:
                length = min(WORKER_CHUNK_BYTES, expected_size - offset)
                try:
                    response = _exchange_with_retry(
                        config["url"],
                        f"/node-connect/gray-layers/{jid}/{sha256}?" + urlencode({"offset": offset, "length": length}),
                        headers={
                            "Authorization": "Bearer " + config["token"],
                            "X-Expected-Node-ID": config["center_id"],
                            "X-HG-Compress": "zlib",
                        },
                        max_bytes=length,
                    )
                except (OSError, http.client.HTTPException) as error:
                    raise ValueError(f"center gray-layer download failed at offset {offset}: {error}") from None
                if response["status"] != 200:
                    raise ValueError(f"center gray-layer download returned HTTP {response['status']}")
                chunk = _decode_gray_chunk(response, length)
                if not chunk:
                    raise ValueError("center gray-layer download ended prematurely")
                if offset == 0 and not chunk.startswith(ELF_MAGIC):
                    raise ValueError("downloaded gray layer is not a valid ELF file")
                fh.write(chunk)
                digest.update(chunk)
                written += len(chunk)
                offset += len(chunk)
                chunk_index += 1
                _write_prepare_progress(jobs, jid, {
                    "stage": "gray_layer_download",
                    "layer_id": layer_id,
                    "sha256": sha256,
                    "received_bytes": written,
                    "total_bytes": expected_size,
                    "chunks": chunk_index,
                    "updated_at": time.time(),
                })
            fh.flush()
            os.fsync(fh.fileno())
        if written != expected_size or digest.hexdigest() != sha256:
            raise ValueError("downloaded gray layer failed sha256/size verification")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def prepare_for_job(jobs, jid, layer_meta):
    """Ensure the job's gray layer .so is cached locally and materialize a job-local copy under in/.gray-layer/."""
    layer = validate_frozen_spec(layer_meta)
    sha256 = layer["sha256"]
    size_bytes = layer["size_bytes"]
    filename = layer["filename"]
    cached = _blob_path(jobs.data_root, sha256)
    if not _verify_file(cached, sha256, size_bytes):
        if jobs.connection:
            cached = _fetch_blob_from_center(jobs, jid, sha256, size_bytes, layer_id=layer["layer_id"])
        else:
            raise ValueError(f"gray layer blob {layer['layer_id']} ({sha256[:12]}) is missing or corrupted on center")
    dest_dir = jobs.path(jid, "in", ".gray-layer")
    os.makedirs(dest_dir, mode=0o755, exist_ok=True)
    dest_path = os.path.join(dest_dir, filename)
    shutil.copyfile(cached, dest_path)
    os.chmod(dest_path, 0o644)
    return dest_path


class GrayLayers:
    """Center-owned registry of Vulkan/GLES gray-layer binaries, per-API defaults, and durable audit history."""

    def __init__(self, jobs):
        self.jobs = jobs
        self.data_root = jobs.data_root
        self.db_path = os.path.join(self.data_root, "_results", "dataset_ops.sqlite3")
        self.blob_dir = _blob_dir(self.data_root)
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        os.makedirs(self.blob_dir, mode=0o755, exist_ok=True)
        with self._connect() as conn:
            self._init_schema(conn)

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self, conn):
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS gray_layer_versions (
                layer_id TEXT PRIMARY KEY,
                api TEXT NOT NULL DEFAULT 'vulkan',
                source_commit TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                filename TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                evidence_jobs_json TEXT NOT NULL DEFAULT '[]',
                registered_by TEXT NOT NULL,
                registered_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gray_layer_default (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                layer_id TEXT,
                updated_by TEXT NOT NULL,
                updated_at REAL NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS gray_layer_defaults (
                api TEXT PRIMARY KEY,
                layer_id TEXT,
                updated_by TEXT NOT NULL,
                updated_at REAL NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS gray_layer_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                api TEXT NOT NULL DEFAULT 'vulkan',
                layer_id TEXT,
                previous_layer_id TEXT,
                source_commit TEXT,
                sha256 TEXT,
                actor TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                at REAL NOT NULL
            );
        """)
        vcols = {r["name"] for r in conn.execute("PRAGMA table_info(gray_layer_versions)")}
        if "api" not in vcols:
            conn.execute("ALTER TABLE gray_layer_versions ADD COLUMN api TEXT NOT NULL DEFAULT 'vulkan'")
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(gray_layer_audit)")}
        if "api" not in acols:
            conn.execute("ALTER TABLE gray_layer_audit ADD COLUMN api TEXT NOT NULL DEFAULT 'vulkan'")
        # Sync per-API defaults table with legacy singleton table, preserving any
        # newer valid Vulkan default change (including clearing to NULL) made during a rollback,
        # while ignoring a legacy pointer that was pointed at a non-Vulkan (e.g. GLES) layer.
        vk_row = conn.execute(
            "SELECT layer_id, updated_by, updated_at, note FROM gray_layer_defaults WHERE api = ?",
            (DEFAULT_API,),
        ).fetchone()
        legacy = conn.execute(
            "SELECT layer_id, updated_by, updated_at, note FROM gray_layer_default WHERE singleton = 1"
        ).fetchone()
        if legacy is not None:
            legacy_lid = legacy["layer_id"]
            legacy_valid = True
            if legacy_lid is not None:
                vrow = conn.execute(
                    "SELECT api FROM gray_layer_versions WHERE layer_id = ?", (legacy_lid,)
                ).fetchone()
                if vrow is not None and self._row_api(vrow) != DEFAULT_API:
                    legacy_valid = False
            if not legacy_valid:
                # Repair legacy singleton pointer back to the last valid Vulkan default (or NULL).
                keep_lid = vk_row["layer_id"] if vk_row is not None else None
                keep_by = vk_row["updated_by"] if vk_row is not None else legacy["updated_by"]
                keep_at = vk_row["updated_at"] if vk_row is not None else legacy["updated_at"]
                keep_note = vk_row["note"] if vk_row is not None else ""
                conn.execute(
                    "INSERT INTO gray_layer_default (singleton, layer_id, updated_by, updated_at, note) "
                    "VALUES (1, ?, ?, ?, ?) "
                    "ON CONFLICT(singleton) DO UPDATE SET layer_id=excluded.layer_id, "
                    "updated_by=excluded.updated_by, updated_at=excluded.updated_at, note=excluded.note",
                    (keep_lid, keep_by, keep_at, keep_note),
                )
            elif (
                vk_row is None
                or float(legacy["updated_at"]) > float(vk_row["updated_at"])
                or (
                    float(legacy["updated_at"]) == float(vk_row["updated_at"])
                    and legacy_lid != vk_row["layer_id"]
                )
            ):
                conn.execute(
                    "INSERT INTO gray_layer_defaults (api, layer_id, updated_by, updated_at, note) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(api) DO UPDATE SET layer_id=excluded.layer_id, "
                    "updated_by=excluded.updated_by, updated_at=excluded.updated_at, note=excluded.note",
                    (DEFAULT_API, legacy_lid, legacy["updated_by"], legacy["updated_at"], legacy["note"]),
                )
        conn.commit()

    def _row_api(self, row):
        try:
            api = row["api"]
        except (IndexError, KeyError):
            api = None
        return api if api in SUPPORTED_APIS else DEFAULT_API

    def _default_rows(self, conn):
        rows = conn.execute(
            "SELECT api, layer_id, updated_by, updated_at, note FROM gray_layer_defaults"
        ).fetchall()
        out = {}
        for r in rows:
            if r["api"] in SUPPORTED_APIS:
                out[r["api"]] = r
        return out

    def _default_row(self, conn, api=DEFAULT_API):
        return conn.execute(
            "SELECT api, layer_id, updated_by, updated_at, note FROM gray_layer_defaults WHERE api = ?",
            (api,),
        ).fetchone()

    def _write_default(self, conn, api, layer_id, actor, now, note):
        conn.execute(
            "INSERT INTO gray_layer_defaults (api, layer_id, updated_by, updated_at, note) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(api) DO UPDATE SET layer_id=excluded.layer_id, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at, note=excluded.note",
            (api, layer_id, actor, now, note),
        )
        if api == DEFAULT_API:
            conn.execute(
                "INSERT INTO gray_layer_default (singleton, layer_id, updated_by, updated_at, note) "
                "VALUES (1, ?, ?, ?, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET layer_id=excluded.layer_id, "
                "updated_by=excluded.updated_by, updated_at=excluded.updated_at, note=excluded.note",
                (layer_id, actor, now, note),
            )

    def _row_to_dict(self, row, default_ids):
        evidence = json.loads(row["evidence_jobs_json"] or "[]")
        sha = row["sha256"]
        size = int(row["size_bytes"])
        api = self._row_api(row)
        default_id = default_ids.get(api) if isinstance(default_ids, dict) else default_ids
        blob_present = os.path.isfile(_blob_path(self.data_root, sha))
        return {
            "layer_id": row["layer_id"],
            "api": api,
            "source_commit": row["source_commit"],
            "sha256": sha,
            "size_bytes": size,
            "filename": row["filename"],
            "note": row["note"] or "",
            "evidence_jobs": evidence,
            "registered_by": row["registered_by"],
            "registered_at": float(row["registered_at"]),
            "is_default": row["layer_id"] == default_id,
            "blob_present": blob_present,
        }

    def list(self, *, audit_limit=50, api=None):
        filter_api = _validate_api(api) if api is not None and str(api).strip() else None
        with self._lock, closing(self._connect()) as conn:
            drows = self._default_rows(conn)
            default_ids = {k: (drows[k]["layer_id"] if k in drows else None) for k in SUPPORTED_APIS}
            defaults_info = {
                k: (
                    {
                        "api": k,
                        "layer_id": drows[k]["layer_id"],
                        "updated_by": drows[k]["updated_by"],
                        "updated_at": float(drows[k]["updated_at"]),
                        "note": drows[k]["note"] or "",
                    }
                    if k in drows
                    else None
                )
                for k in SUPPORTED_APIS
            }
            if filter_api:
                rows = conn.execute(
                    "SELECT * FROM gray_layer_versions WHERE api = ? ORDER BY registered_at DESC, layer_id ASC",
                    (filter_api,),
                ).fetchall()
                audit_rows = conn.execute(
                    "SELECT id, action, api, layer_id, previous_layer_id, source_commit, sha256, actor, note, at "
                    "FROM gray_layer_audit WHERE api = ? ORDER BY id DESC LIMIT ?",
                    (filter_api, max(1, min(int(audit_limit), 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM gray_layer_versions ORDER BY registered_at DESC, layer_id ASC"
                ).fetchall()
                audit_rows = conn.execute(
                    "SELECT id, action, api, layer_id, previous_layer_id, source_commit, sha256, actor, note, at "
                    "FROM gray_layer_audit ORDER BY id DESC LIMIT ?",
                    (max(1, min(int(audit_limit), 200)),),
                ).fetchall()
            items = [self._row_to_dict(r, default_ids) for r in rows]
            audit = [
                {
                    "id": int(r["id"]),
                    "action": r["action"],
                    "api": self._row_api(r),
                    "layer_id": r["layer_id"],
                    "previous_layer_id": r["previous_layer_id"],
                    "source_commit": r["source_commit"],
                    "sha256": r["sha256"],
                    "actor": r["actor"],
                    "note": r["note"] or "",
                    "at": float(r["at"]),
                }
                for r in audit_rows
            ]
            primary_api = filter_api or DEFAULT_API
            return {
                "schema_version": SCHEMA_VERSION,
                "node_id": self.jobs.node_id,
                "apis": list(SUPPORTED_APIS),
                "default_layer_id": default_ids[primary_api],
                "default": defaults_info[primary_api],
                "default_layer_ids": default_ids,
                "defaults": defaults_info,
                "fallback": FALLBACK_PATHS[primary_api],
                "fallbacks": dict(FALLBACK_PATHS),
                "items": items,
                "audit": audit,
            }

    def get(self, layer_id):
        if not isinstance(layer_id, str) or not LAYER_ID_RE.fullmatch(layer_id):
            raise GrayLayerError(404, "layer_not_found", f"no such gray layer: {layer_id!r}")
        with self._lock, closing(self._connect()) as conn:
            drows = self._default_rows(conn)
            default_ids = {k: (drows[k]["layer_id"] if k in drows else None) for k in SUPPORTED_APIS}
            row = conn.execute(
                "SELECT * FROM gray_layer_versions WHERE layer_id = ?", (layer_id,)
            ).fetchone()
            if row is None:
                raise GrayLayerError(404, "layer_not_found", f"no such gray layer: {layer_id}")
            return self._row_to_dict(row, default_ids)

    def default(self, api=DEFAULT_API):
        target_api = _validate_api(api)
        with self._lock, closing(self._connect()) as conn:
            drow = self._default_row(conn, target_api)
            if not drow or not drow["layer_id"]:
                return None
            row = conn.execute(
                "SELECT * FROM gray_layer_versions WHERE layer_id = ?", (drow["layer_id"],)
            ).fetchone()
            if row is None or self._row_api(row) != target_api:
                return None
            return self._row_to_dict(row, {target_api: drow["layer_id"]})

    @contextmanager
    def _ref_commit_lock_ctx(self):
        lock = getattr(self.jobs, "_ref_commit_lock", None)
        if lock is None:
            yield
            return
        with lock:
            yield

    def register(
        self,
        so_bytes,
        *,
        source_commit,
        layer_id=None,
        api=DEFAULT_API,
        note="",
        evidence_jobs=None,
        filename=None,
        set_default=False,
        actor="admin",
    ):
        data = _validate_so_bytes(so_bytes)
        clean_api = _validate_api(api)
        commit = _validate_commit(source_commit)
        lid = _validate_layer_id(layer_id, commit)
        clean_note = _clean_text(note, "note", max_len=2000)
        evidence = _validate_evidence_jobs(evidence_jobs)
        fname = _validate_filename(filename, api=clean_api)
        if not isinstance(set_default, bool):
            raise GrayLayerError(400, "invalid_request", "set_default must be a boolean")
        sha256 = hashlib.sha256(data).hexdigest()
        size_bytes = len(data)
        now = time.time()

        with self._ref_commit_lock_ctx(), self._lock, closing(self._connect()) as conn:
            existing = conn.execute(
                "SELECT * FROM gray_layer_versions WHERE layer_id = ?", (lid,)
            ).fetchone()
            created = False
            if existing is not None:
                same_content = (
                    self._row_api(existing) == clean_api
                    and existing["sha256"] == sha256
                    and existing["source_commit"] == commit
                    and existing["filename"] == fname
                    and (existing["note"] or "") == clean_note
                    and json.loads(existing["evidence_jobs_json"] or "[]") == evidence
                )
                if not same_content:
                    raise GrayLayerError(
                        409,
                        "layer_conflict",
                        f"gray layer {lid!r} already exists with different content; use a new layer_id",
                        {
                            "existing_api": self._row_api(existing),
                            "existing_sha256": existing["sha256"],
                            "existing_source_commit": existing["source_commit"],
                        },
                    )
                _install_blob_atomic(self.data_root, sha256, data)
            else:
                _install_blob_atomic(self.data_root, sha256, data)
                conn.execute(
                    "INSERT INTO gray_layer_versions "
                    "(layer_id, api, source_commit, sha256, size_bytes, filename, note, evidence_jobs_json, registered_by, registered_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (lid, clean_api, commit, sha256, size_bytes, fname, clean_note, json.dumps(evidence), actor, now),
                )
                conn.execute(
                    "INSERT INTO gray_layer_audit "
                    "(action, api, layer_id, previous_layer_id, source_commit, sha256, actor, note, at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("register", clean_api, lid, None, commit, sha256, actor, clean_note, now),
                )
                created = True

            if set_default:
                drow = self._default_row(conn, clean_api)
                prev = drow["layer_id"] if drow else None
                if prev != lid:
                    self._write_default(conn, clean_api, lid, actor, now, clean_note)
                    conn.execute(
                        "INSERT INTO gray_layer_audit "
                        "(action, api, layer_id, previous_layer_id, source_commit, sha256, actor, note, at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("set_default", clean_api, lid, prev, commit, sha256, actor, clean_note, now),
                    )
            conn.commit()
            drows = self._default_rows(conn)
            default_ids = {k: (drows[k]["layer_id"] if k in drows else None) for k in SUPPORTED_APIS}
            row = conn.execute("SELECT * FROM gray_layer_versions WHERE layer_id = ?", (lid,)).fetchone()
            return self._row_to_dict(row, default_ids), created

    def set_default(self, layer_id, *, api=None, note="", actor="admin"):
        clean_note = _clean_text(note, "note", max_len=2000)
        requested_api = _validate_api(api) if api is not None else None
        if layer_id is not None:
            if not isinstance(layer_id, str) or not LAYER_ID_RE.fullmatch(layer_id.strip()):
                raise GrayLayerError(400, "invalid_request", "layer_id must be a valid layer ID or null")
            layer_id = layer_id.strip()
        now = time.time()
        with self._ref_commit_lock_ctx(), self._lock, closing(self._connect()) as conn:
            target_row = None
            if layer_id is not None:
                target_row = conn.execute(
                    "SELECT * FROM gray_layer_versions WHERE layer_id = ?", (layer_id,)
                ).fetchone()
                if target_row is None:
                    raise GrayLayerError(404, "layer_not_found", f"no such gray layer: {layer_id}")
                row_api = self._row_api(target_row)
                if requested_api is not None and requested_api != row_api:
                    raise GrayLayerError(
                        400,
                        "api_mismatch",
                        f"gray layer {layer_id} is registered for api={row_api}, not api={requested_api}",
                    )
                target_api = row_api
                if not _verify_file(_blob_path(self.data_root, target_row["sha256"]),
                                    target_row["sha256"], int(target_row["size_bytes"])):
                    raise GrayLayerError(409, "layer_blob_missing",
                                         f"gray layer {layer_id} binary is missing or corrupted on center")
            else:
                target_api = requested_api or DEFAULT_API
            drow = self._default_row(conn, target_api)
            prev = drow["layer_id"] if drow else None
            self._write_default(conn, target_api, layer_id, actor, now, clean_note)
            action = "set_default" if layer_id is not None else "clear_default"
            conn.execute(
                "INSERT INTO gray_layer_audit "
                "(action, api, layer_id, previous_layer_id, source_commit, sha256, actor, note, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    action,
                    target_api,
                    layer_id,
                    prev,
                    target_row["source_commit"] if target_row else None,
                    target_row["sha256"] if target_row else None,
                    actor,
                    clean_note,
                    now,
                ),
            )
            conn.commit()
            drows = self._default_rows(conn)
            default_ids = {k: (drows[k]["layer_id"] if k in drows else None) for k in SUPPORTED_APIS}
            return {
                "schema_version": SCHEMA_VERSION,
                "node_id": self.jobs.node_id,
                "api": target_api,
                "default_layer_id": layer_id,
                "previous_layer_id": prev,
                "default_layer_ids": default_ids,
                "action": action,
                "actor": actor,
                "note": clean_note,
                "at": now,
                "layer": self._row_to_dict(target_row, default_ids) if target_row else None,
            }

    def open_blob(self, sha256):
        if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
            raise FileNotFoundError("invalid gray layer sha256")
        root = SafeRoot(self.blob_dir)
        try:
            stream = root.open_file(sha256 + ".so")
        except Exception:
            root.close()
            raise
        return root, stream

    def resolve_for_spec(self, spec, *, resolve_default=True):
        """Resolve explicit or per-API default registered gray layer into a frozen metadata object on spec."""
        if not isinstance(spec, dict):
            return spec
        binname = spec.get("bin")
        argv = spec.get("argv") if isinstance(spec.get("argv"), list) else []
        raw = spec.get("gray_layer")
        has_so, so_val = _extract_so_arg(argv)
        uses_placeholder = _uses_layer_placeholder(argv)
        explicit_custom_so = has_so and so_val != "@layer"
        command_api = _extract_command_api(binname, argv)
        default_api = command_api or DEFAULT_API

        if raw is None:
            if explicit_custom_so or not resolve_default or not _needs_default_gray_layer(binname, argv):
                return spec
            rec = self.default(api=default_api)
            if rec is None:
                if uses_placeholder:
                    raise ValueError(f"argv uses @layer, but no default {default_api} gray layer version is configured")
                return spec
            return {**spec, "gray_layer": self._freeze(rec, "default")}

        if isinstance(raw, dict):
            if explicit_custom_so:
                raise ValueError("gray_layer cannot be combined with an explicit --so path (use --so @layer or omit --so)")
            frozen = validate_frozen_spec(raw)
            frozen_api = frozen.get("api", DEFAULT_API)
            try:
                registered = self.get(frozen["layer_id"])
            except GrayLayerError as error:
                raise ValueError(
                    f"gray layer {frozen['layer_id']} is not registered on this center: {error.message}"
                ) from None
            reg_api = registered.get("api", DEFAULT_API)
            if registered["sha256"] != frozen["sha256"]:
                raise ValueError(
                    f"gray layer {frozen['layer_id']} sha256 does not match registered version"
                )
            if registered["size_bytes"] != frozen["size_bytes"]:
                raise ValueError(
                    f"gray layer {frozen['layer_id']} size_bytes does not match registered version"
                )
            if registered["source_commit"] != frozen["source_commit"]:
                raise ValueError(
                    f"gray layer {frozen['layer_id']} source_commit does not match registered version"
                )
            if registered["filename"] != frozen["filename"]:
                raise ValueError(
                    f"gray layer {frozen['layer_id']} filename does not match registered version"
                )
            if "api" in raw and frozen_api != reg_api:
                raise ValueError(
                    f"gray layer {frozen['layer_id']} is registered for api={reg_api}, not api={frozen_api}"
                )
            frozen_api = reg_api
            if reg_api != DEFAULT_API:
                frozen = {**frozen, "api": reg_api}
            if command_api is not None and frozen_api != command_api:
                raise ValueError(
                    f"gray layer {frozen['layer_id']} is registered for api={frozen_api}, "
                    f"but command targets api={command_api}"
                )
            if not _verify_file(_blob_path(self.data_root, registered["sha256"]),
                                registered["sha256"], registered["size_bytes"]):
                raise ValueError(f"gray layer {frozen['layer_id']} binary is missing or corrupted on center")
            return {**spec, "gray_layer": frozen}

        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("gray_layer must be a registered layer_id string")

        if explicit_custom_so:
            raise ValueError("gray_layer cannot be combined with an explicit --so path (use --so @layer or omit --so)")

        requested = raw.strip()
        if requested.lower() == "default":
            rec = self.default(api=default_api)
            if rec is None:
                raise ValueError(f"no default {default_api} gray layer version is configured")
            return {**spec, "gray_layer": self._freeze(rec, "default")}

        try:
            rec = self.get(requested)
        except GrayLayerError as error:
            raise ValueError(error.message) from None
        if command_api is not None and rec["api"] != command_api:
            raise ValueError(
                f"gray layer {requested} is registered for api={rec['api']}, but command targets api={command_api}"
            )
        if not _verify_file(_blob_path(self.data_root, rec["sha256"]), rec["sha256"], rec["size_bytes"]):
            raise ValueError(f"gray layer {requested} binary is missing or corrupted on center")
        return {**spec, "gray_layer": self._freeze(rec, "explicit")}

    @staticmethod
    def _freeze(rec, selection):
        api = rec.get("api", DEFAULT_API)
        frozen = {
            "layer_id": rec["layer_id"],
            "source_commit": rec["source_commit"],
            "sha256": rec["sha256"],
            "size_bytes": rec["size_bytes"],
            "filename": rec["filename"],
            "selection": selection,
        }
        if api != DEFAULT_API:
            frozen["api"] = api
        return frozen


def parse_register_request(headers, body):
    """Parse POST /gray-layers body (application/octet-stream + header meta, or application/json with so_base64)."""
    ctype = (headers.get_content_type() or "").lower()
    if ctype == "application/json":
        try:
            payload = json.loads(body)
        except ValueError as error:
            raise GrayLayerError(400, "invalid_request", f"invalid JSON body: {error}") from None
        if not isinstance(payload, dict):
            raise GrayLayerError(400, "invalid_request", "JSON body must be an object")
        allowed = {"layer_id", "api", "source_commit", "note", "evidence_jobs", "filename", "set_default", "so_base64"}
        unknown = set(payload) - allowed
        if unknown:
            raise GrayLayerError(400, "invalid_request", "unsupported field(s): " + ", ".join(sorted(unknown)))
        raw_b64 = payload.get("so_base64")
        if not isinstance(raw_b64, str) or not raw_b64:
            raise GrayLayerError(400, "invalid_request", "so_base64 is required for application/json uploads")
        try:
            so_bytes = base64.b64decode(raw_b64, validate=True)
        except ValueError as error:
            raise GrayLayerError(400, "invalid_request", f"invalid so_base64: {error}") from None
        meta = {k: v for k, v in payload.items() if k != "so_base64"}
        return so_bytes, meta

    if ctype in ("application/octet-stream", "application/x-sharedlib"):
        meta_b64 = headers.get("X-Gray-Layer-Meta-B64")
        meta_raw = headers.get("X-Gray-Layer-Meta")
        if meta_b64:
            try:
                meta = json.loads(base64.b64decode(meta_b64, validate=True).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as error:
                raise GrayLayerError(400, "invalid_request", f"invalid X-Gray-Layer-Meta-B64: {error}") from None
        elif meta_raw:
            try:
                meta = json.loads(meta_raw)
            except ValueError as error:
                raise GrayLayerError(400, "invalid_request", f"invalid X-Gray-Layer-Meta: {error}") from None
        else:
            raise GrayLayerError(400, "invalid_request", "binary upload requires X-Gray-Layer-Meta or X-Gray-Layer-Meta-B64")
        if not isinstance(meta, dict):
            raise GrayLayerError(400, "invalid_request", "gray layer metadata must be a JSON object")
        allowed = {"layer_id", "api", "source_commit", "note", "evidence_jobs", "filename", "set_default"}
        unknown = set(meta) - allowed
        if unknown:
            raise GrayLayerError(400, "invalid_request", "unsupported metadata field(s): " + ", ".join(sorted(unknown)))
        return body, meta

    raise GrayLayerError(400, "invalid_request",
                         "POST /gray-layers requires application/octet-stream or application/json")
