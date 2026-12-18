"""Experiments live outside the platform repository (HGamey/experiments by default).

A job with bin `experiment` runs one entry script of that repository at a pinned commit. The node
fetches the commit into a local mirror and unpacks it into the job's input directory, so every run
names the exact code that produced it. Experiments find the node's programs through PHONEFARM_BIN,
GAME_OPT_LOOP_BIN and PF_ROOT, and prefix their own device-lock labels with DEVLOCK_LABEL so the
dashboard can tie a held phone back to the job.
"""
try:
    import fcntl
except ImportError:  # Windows clients check reachability but never take the node's materialize lock
    fcntl = None
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from urllib.parse import urlencode

DEFAULT_URL = "https://github.com/HGamey/experiments.git"
COMMIT = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
ENTRY = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:py|sh)")
CHECKOUT = "experiment"
# Branches and tags of the experiments repository, kept under their own namespace in the mirror.
REFS = "refs/experiments/"
REFSPECS = ("+refs/heads/*:" + REFS + "heads/*", "+refs/tags/*:" + REFS + "tags/*")
# When the repository cannot be reached, how long a job waits for the outside sync to bring its commit into the mirror.
# 12-08: a job failed 16 s before the sync delivered its commit, because the sync was waiting for the lock the job held.
OUTSIDE_SYNC_WAIT_S = 240
OUTSIDE_SYNC_POLL_S = 10
WORKER_CHUNK_BYTES = 256 << 10
WORKER_FETCH_TIMEOUT_S = 60
WORKER_FETCH_ATTEMPTS = 4
WORKER_FETCH_BACKOFF_S = 1.0
MAX_ARCHIVE_BYTES = 128 << 20


def validate(spec):
    """Check the experiment part of a job spec and return the normalized `experiment` field."""
    value = spec.get("experiment")
    if (not isinstance(value, dict) or set(value) != {"commit"} or not isinstance(value["commit"], str)
            or not COMMIT.fullmatch(value["commit"])):
        raise ValueError("experiment jobs need experiment.commit: the full 40-character commit to run")
    argv = spec.get("argv") or []
    if not argv or not ENTRY.fullmatch(argv[0]):
        raise ValueError("experiment argv[0] must be a .py or .sh path inside the experiments repository")
    if spec.get("exe") or "inputs" in spec:
        raise ValueError("experiment jobs take their code from the pinned commit; exe and inputs do not apply")
    return {"commit": value["commit"]}


def command(checkout, argv):
    """Interpreter and arguments for an entry script unpacked under `checkout`."""
    entry = os.path.join(checkout, argv[0])
    interpreter = sys.executable if entry.endswith(".py") else "/bin/bash"
    return [interpreter, entry, *argv[1:]]


def fetch_refs(mirror, url, timeout=300):
    """Fetch every branch and tag of `url` into the bare repository `mirror`, pruning deleted ones.

    Only history reachable from those refs arrives. The node never fetches a bare commit id: GitHub serves
    any commit of the fork network through the parent's URL, which would skip the repository's branch rules.
    """
    if os.path.isdir(mirror) and _git("-C", mirror, "rev-parse", "--is-shallow-repository",
                                      check=False).stdout.strip() == "true":
        shutil.rmtree(mirror)  # older nodes fetched single commits with --depth=1; such a cache cannot answer reachability
    if not os.path.isdir(mirror):
        _git("init", "--bare", "-q", mirror)
    _git("-C", mirror, "fetch", "-q", "--prune", "--no-tags", url, *REFSPECS, timeout=timeout)


def containing_refs(mirror, commit):
    """Branches and tags of the mirror whose history contains `commit`; empty when the mirror lacks it."""
    done = _git("-C", mirror, "for-each-ref", "--format=%(refname)", "--contains", commit, REFS, check=False)
    return done.stdout.split() if not done.returncode else []


def unreachable(url, commit):
    return (f"实验提交 {commit} 不在实验仓库 {url} 的任何分支或标签上，拒绝运行。"
            f"只能运行实验仓库分支或标签里的提交：先推到实验仓库的分支（外部账号用 ext/<团队>/<主题>），再按分支名或提交号提交")


def resolve_ref(mirror, url, ref="main", timeout=300):
    """Resolve a branch/tag name (default 'main') or 40-char commit in the experiments mirror.

    For a branch/tag, refreshes refs from `url` and falls back to the already-synced mirror when offline.
    For a 40-char commit, ensures a branch/tag reaches it (same reachability rule as `materialize`).
    """
    if not isinstance(ref, str) or not ref or len(ref) > 128 or any(c.isspace() or ord(c) < 32 for c in ref):
        raise ValueError("invalid experiment ref")
    os.makedirs(os.path.dirname(mirror), exist_ok=True)
    with open(mirror + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if COMMIT.fullmatch(ref):
            if not (os.path.isdir(mirror) and containing_refs(mirror, ref)):
                try:
                    fetch_refs(mirror, url, timeout=timeout)
                except ValueError as error:
                    if not wait_for_outside_sync(lock, mirror, ref):
                        raise ValueError(f"{error}；{unreachable(url, ref)}") from None
                if not containing_refs(mirror, ref):
                    raise ValueError(unreachable(url, ref))
            return ref
        try:
            fetch_refs(mirror, url, timeout=timeout)
        except ValueError as error:
            if not os.path.isdir(mirror):
                raise ValueError(f"{error}；本地也没有实验仓库镜像") from None
        for candidate in (f"{REFS}heads/{ref}", f"{REFS}tags/{ref}"):
            done = _git("-C", mirror, "rev-parse", "--verify", "--quiet", candidate + "^{commit}", check=False)
            if not done.returncode and COMMIT.fullmatch(done.stdout.strip()):
                return done.stdout.strip()
        raise ValueError(f"实验仓库 {url} 里没有分支或标签 {ref!r}")


def materialize(mirror, url, commit, dest, timeout=300):
    """Unpack `commit` of the experiments repository into `dest` after checking a branch or tag reaches it.

    A commit a branch or tag of the mirror already reaches is used as it is: the mirror is also kept current from
    outside (a bundle of the repository's refs, laid out as fetch_refs lays them), and a slow link to the repository
    would otherwise hold every job for a timeout first. Only a commit the mirror lacks is fetched."""
    os.makedirs(os.path.dirname(mirror), exist_ok=True)
    with open(mirror + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two jobs preparing at once share one mirror
        if not (os.path.isdir(mirror) and containing_refs(mirror, commit)):
            try:
                fetch_refs(mirror, url, timeout=timeout)
            except ValueError as error:  # offline: refs fetched earlier still decide, they came from the same URL
                if not wait_for_outside_sync(lock, mirror, commit):
                    raise ValueError(f"{error}；{unreachable(url, commit)}") from None
            if not containing_refs(mirror, commit):
                raise ValueError(unreachable(url, commit))
        os.makedirs(dest)
        archive = subprocess.Popen(["git", "-C", mirror, "archive", "--format=tar", commit],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        untar = subprocess.run(["tar", "-x", "-f", "-", "-C", dest], stdin=archive.stdout, capture_output=True)
        archive.stdout.close()
        with archive.stderr:
            problem = archive.stderr.read()
        if archive.wait() or untar.returncode:
            raise ValueError(f"experiment commit {commit} could not be unpacked: "
                             f"{(problem or untar.stderr).decode(errors='replace').strip()[-300:]}")


def ensure_archive(mirror, url, commit, *, timeout=300):
    """Build or reuse a deterministic tar.gz archive for a reachable commit in the center mirror."""
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ValueError("experiment commit must be a 40-character lowercase hex SHA")
    os.makedirs(os.path.dirname(mirror), exist_ok=True)
    with open(mirror + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (os.path.isdir(mirror) and containing_refs(mirror, commit)):
            try:
                fetch_refs(mirror, url, timeout=timeout)
            except ValueError as error:
                if not wait_for_outside_sync(lock, mirror, commit):
                    raise ValueError(f"{error}；{unreachable(url, commit)}") from None
            if not containing_refs(mirror, commit):
                raise ValueError(unreachable(url, commit))
        archive_dir = os.path.join(os.path.dirname(mirror), "archives")
        os.makedirs(archive_dir, mode=0o755, exist_ok=True)
        target = os.path.join(archive_dir, commit + ".tar.gz")
        if os.path.isfile(target) and os.path.getsize(target) > 0:
            return target
        fd, tmp = tempfile.mkstemp(prefix=f".archive-{commit[:12]}-", dir=archive_dir)
        archive = None
        try:
            archive = subprocess.Popen(
                ["git", "-C", mirror, "archive", "--format=tar", commit],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            with os.fdopen(fd, "wb") as fh:
                with gzip.GzipFile(filename="", mode="wb", fileobj=fh, mtime=0) as gz:
                    while True:
                        chunk = archive.stdout.read(65536)
                        if not chunk:
                            break
                        gz.write(chunk)
                        if fh.tell() > MAX_ARCHIVE_BYTES:
                            raise ValueError(f"experiment commit {commit} archive exceeds {MAX_ARCHIVE_BYTES} bytes")
                fh.flush()
                os.fsync(fh.fileno())
                final_size = fh.tell()
            archive.stdout.close()
            with archive.stderr:
                problem = archive.stderr.read()
            if archive.wait():
                raise ValueError(
                    f"experiment commit {commit} could not be archived: "
                    f"{problem.decode(errors='replace').strip()[-300:]}"
                )
            if final_size <= 0 or final_size > MAX_ARCHIVE_BYTES:
                raise ValueError(f"experiment commit {commit} archive size {final_size} is out of bounds")
            os.chmod(tmp, 0o644)
            os.replace(tmp, target)
        except BaseException:
            if archive is not None and archive.poll() is None:
                archive.kill()
                archive.wait()
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return target


def _archive_cache_paths(data_root, commit):
    cache_dir = os.path.join(data_root, "_experiments", "archives")
    return (
        cache_dir,
        os.path.join(cache_dir, commit + ".tar.gz"),
        os.path.join(cache_dir, commit + ".json"),
    )


def _verify_archive_file(path, expected_sha256, expected_size):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    if st.st_size != expected_size or expected_size <= 0:
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected_sha256


def _cached_archive(data_root, commit):
    _, archive_path, meta_path = _archive_cache_paths(data_root, commit)
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("commit") != commit:
        return None
    size = meta.get("size")
    sha256 = meta.get("sha256")
    if (not isinstance(size, int) or isinstance(size, bool) or not (1 <= size <= MAX_ARCHIVE_BYTES)
            or not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256)):
        return None
    if _verify_archive_file(archive_path, sha256, size):
        return archive_path
    return None


def _response_error_detail(response):
    try:
        payload = json.loads(response["body"])
        if isinstance(payload, dict) and payload.get("error"):
            return f": {payload['error']}"
    except ValueError:
        pass
    return ""


def _fetch_with_retry(pool, path, headers, *, max_bytes, timeout=None, attempts=None, backoff_s=None):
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
            response = pool.exchange(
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


def _fetch_archive_from_center(jobs, jid, commit):
    from node_connector import _ConnectionPool
    config = getattr(jobs, "connection", None)
    if not isinstance(config, dict) or not config.get("url") or not config.get("token") or not config.get("center_id"):
        raise ValueError(f"cannot fetch experiment commit {commit}: execution node has no center connection")
    cache_dir, target, meta_path = _archive_cache_paths(jobs.data_root, commit)
    os.makedirs(cache_dir, mode=0o755, exist_ok=True)
    headers = {
        "Authorization": "Bearer " + config["token"],
        "X-Expected-Node-ID": config["center_id"],
    }
    base_path = f"/node-connect/experiments/{jid}/{commit}"
    pool = _ConnectionPool(config["url"], set(), threading.Lock(), threading.Event())
    tmp = None
    meta_tmp = None
    try:
        meta_resp = _fetch_with_retry(pool, base_path + "?meta=1", headers, max_bytes=64 << 10)
        if meta_resp["status"] != 200:
            raise ValueError(
                f"center experiment archive metadata returned HTTP {meta_resp['status']}{_response_error_detail(meta_resp)}"
            )
        try:
            info = json.loads(meta_resp["body"])
        except ValueError as error:
            raise ValueError(f"center experiment archive metadata is invalid JSON: {error}") from None
        expected_size = info.get("size") if isinstance(info, dict) else None
        expected_sha256 = info.get("sha256") if isinstance(info, dict) else None
        etag = info.get("etag") if isinstance(info, dict) else None
        if (not isinstance(expected_size, int) or isinstance(expected_size, bool)
                or not (1 <= expected_size <= MAX_ARCHIVE_BYTES)
                or not isinstance(expected_sha256, str) or not SHA256_RE.fullmatch(expected_sha256)
                or not isinstance(etag, str) or not etag):
            raise ValueError("center experiment archive metadata has invalid size/sha256/etag")

        fd, tmp = tempfile.mkstemp(prefix=f".fetch-{commit[:12]}-", dir=cache_dir)
        digest = hashlib.sha256()
        written = 0
        with os.fdopen(fd, "wb") as fh:
            offset = 0
            while offset < expected_size:
                length = min(WORKER_CHUNK_BYTES, expected_size - offset)
                chunk_resp = _fetch_with_retry(
                    pool,
                    base_path + "?" + urlencode({"offset": offset, "length": length, "etag": etag}),
                    headers,
                    max_bytes=length,
                )
                if chunk_resp["status"] != 200:
                    raise ValueError(
                        f"center experiment archive download returned HTTP {chunk_resp['status']}"
                        f"{_response_error_detail(chunk_resp)}"
                    )
                chunk = chunk_resp["body"]
                if not chunk or len(chunk) > length:
                    raise ValueError("center experiment archive download returned unexpected chunk length")
                fh.write(chunk)
                digest.update(chunk)
                written += len(chunk)
                offset += len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        if written != expected_size or digest.hexdigest() != expected_sha256:
            raise ValueError("downloaded experiment archive failed sha256/size verification")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        tmp = None

        mfd, meta_tmp = tempfile.mkstemp(prefix=f".meta-{commit[:12]}-", dir=cache_dir)
        with os.fdopen(mfd, "w", encoding="utf-8") as mfh:
            json.dump({"commit": commit, "size": expected_size, "sha256": expected_sha256}, mfh)
            mfh.flush()
            os.fsync(mfh.fileno())
        os.chmod(meta_tmp, 0o644)
        os.replace(meta_tmp, meta_path)
        meta_tmp = None
        return target
    except (OSError, http.client.HTTPException) as error:
        raise ValueError(f"failed to fetch experiment commit {commit} from center: {error}") from None
    finally:
        pool.close()
        for path in (tmp, meta_tmp):
            if path is not None:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _extract_archive(archive_path, dest):
    os.makedirs(dest)
    dest_real = os.path.realpath(dest)
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            members = tar.getmembers()
            for member in members:
                if member.name in ("", "."):
                    continue
                if os.path.isabs(member.name):
                    raise ValueError(f"experiment archive contains absolute path: {member.name}")
                parts = [p for p in member.name.replace("\\", "/").split("/") if p not in ("", ".")]
                if any(p == ".." for p in parts):
                    raise ValueError(f"experiment archive contains parent traversal: {member.name}")
                if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
                    raise ValueError(f"experiment archive contains unsupported entry type: {member.name}")
                target = os.path.realpath(os.path.join(dest_real, *parts))
                if target != dest_real and not target.startswith(dest_real + os.sep):
                    raise ValueError(f"experiment archive entry escapes checkout: {member.name}")
                if member.issym() or member.islnk():
                    if os.path.isabs(member.linkname):
                        raise ValueError(f"experiment archive contains absolute link target: {member.name}")
                    base = os.path.dirname(target) if member.issym() else dest_real
                    linked = os.path.realpath(os.path.join(base, member.linkname))
                    if linked != dest_real and not linked.startswith(dest_real + os.sep):
                        raise ValueError(f"experiment archive link escapes checkout: {member.name}")
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest_real, members=members, filter="data")
            else:
                tar.extractall(dest_real, members=members)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def materialize_from_center(jobs, jid, commit, dest):
    """Fetch a verified commit archive from center (with local per-commit cache) and unpack into `dest`."""
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ValueError("experiment commit must be a 40-character lowercase hex SHA")
    archive_path = _cached_archive(jobs.data_root, commit)
    if archive_path is None:
        archive_path = _fetch_archive_from_center(jobs, jid, commit)
    try:
        _extract_archive(archive_path, dest)
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError) as error:
        raise ValueError(f"experiment commit {commit} archive could not be unpacked: {error}") from None


def wait_for_outside_sync(lock, mirror, commit):
    """With the repository out of reach, release the mirror lock (the outside sync takes it too) and look again every
    few seconds until a branch or tag of the mirror reaches `commit` or OUTSIDE_SYNC_WAIT_S runs out. Returns with the
    lock held again."""
    deadline = time.monotonic() + OUTSIDE_SYNC_WAIT_S
    while True:
        if os.path.isdir(mirror) and containing_refs(mirror, commit):
            return True
        if time.monotonic() >= deadline:
            return False
        fcntl.flock(lock, fcntl.LOCK_UN)
        time.sleep(min(OUTSIDE_SYNC_POLL_S, max(0.0, deadline - time.monotonic())))
        fcntl.flock(lock, fcntl.LOCK_EX)


REV = re.compile(r"[0-9a-f]{7,40}")
FILES_SHOWN = 200


def commits(mirror, url, revs):
    """What the local mirror knows about each of `revs` (commit ids of 7 to 40 hex digits): the full id, author, time,
    subject and the files it changed, with its page when the repository is on GitHub. Nothing is fetched; an id the
    mirror cannot resolve to exactly one commit is left out."""
    if not os.path.isdir(mirror):
        return []
    web = url[:-len(".git")] if url.startswith("https://github.com/") and url.endswith(".git") else None
    found = []
    for rev in dict.fromkeys(revs):
        resolved = _git("-C", mirror, "rev-parse", "--verify", "--quiet", rev + "^{commit}", check=False)
        if resolved.returncode:
            continue
        sha = resolved.stdout.strip()
        head = _git("-C", mirror, "log", "-1", "--format=%an%x00%at%x00%s", sha, check=False)
        diff = _git("-C", mirror, "diff-tree", "--root", "--no-commit-id", "-r", "-M", "-z", "--name-status", sha, check=False)
        if head.returncode or diff.returncode:
            continue
        author, at, subject = head.stdout.rstrip("\n").split("\0", 2)
        fields, files = diff.stdout.split("\0"), []
        while fields and fields[0]:
            status = fields.pop(0)
            paths = [fields.pop(0) for _ in range(2 if status[:1] in "RC" else 1)]
            files.append({"status": status[:1], "path": paths[-1], **({"from": paths[0]} if len(paths) == 2 else {})})
        found.append({"rev": rev, "commit": sha, "author": author, "at": int(at), "subject": subject,
                      "files": files[:FILES_SHOWN], "files_total": len(files),
                      "url": f"{web}/commit/{sha}" if web else None})
    return found


def _git(*args, check=True, timeout=60):
    try:
        done = subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:  # the launcher reports ValueError as a failed preparation
        raise ValueError(f"experiment repository: git {args[0] if args[0] != '-C' else args[2]} timed out") from None
    if check and done.returncode:
        raise ValueError(f"experiment repository: git {' '.join(a for a in args if not a.startswith('/'))[:80]} "
                         f"failed: {done.stderr.strip()[-300:]}")
    return done
