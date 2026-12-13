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
import os
import re
import shutil
import subprocess
import sys
import time

DEFAULT_URL = "https://github.com/HGamey/experiments.git"
COMMIT = re.compile(r"[0-9a-f]{40}")
ENTRY = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:py|sh)")
CHECKOUT = "experiment"
# Branches and tags of the experiments repository, kept under their own namespace in the mirror.
REFS = "refs/experiments/"
REFSPECS = ("+refs/heads/*:" + REFS + "heads/*", "+refs/tags/*:" + REFS + "tags/*")
# When the repository cannot be reached, how long a job waits for the outside sync to bring its commit into the mirror.
# 12-08: a job failed 16 s before the sync delivered its commit, because the sync was waiting for the lock the job held.
OUTSIDE_SYNC_WAIT_S = 240
OUTSIDE_SYNC_POLL_S = 10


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
