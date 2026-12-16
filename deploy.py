#!/usr/bin/env python3
"""Deploy one commit of this repository to a node: build, publish, restart, check.

    python3 deploy.py rhodes1                 # origin/main
    python3 deploy.py rhodes1 --ref <commit>  # any commit; deploying the previous commit is the rollback
    python3 deploy.py rhodes1 --status        # installed commit and what the running nodes report

One commit is one version. phonefarm and game_opt_loop are built from the commit with its SHA stamped in
(`runtime-info`). harness-ops is published as a complete release behind the <root>/harness-ops cursor
(harness-ops/node/deploy_overlay.py) and declares the same SHA in node/runtime-build.json. The services are
stopped while files change and started again; the deploy succeeds only when every configured node reports
that SHA for the service, phonefarm and game_opt_loop.

Node data is never written: _jobs, _research, _node, tasks/ and the other RESERVED names stay put, and files
that exist only in the installation are left alone. Jobs present at publication are recorded in the receipt;
--force is accepted for compatibility. Per-node settings live in deploy/<node>.json: paths and service
commands only, no secrets.
"""
import argparse
from contextlib import contextmanager, ExitStack
import fcntl
import filecmp
import ipaddress
import json
import os
import plistlib
import pwd
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

LINGER_DIR = Path('/var/lib/systemd/linger')   # systemd records users with lingering enabled here

REPO = Path(__file__).resolve().parent
SCHEMA, CONFIG_SCHEMA = "hgamey/deploy@1", "hgamey/deploy-node@1"
# These path parts hold execution data, never code.
RESERVED = {".git", "_jobs", "jobs", "runs", "lease-receipts", "secrets", ".updates", ".target", "__pycache__", "tasks"}
# (component directory, crate directory, executable)
PROGRAMS = (("phonefarm", "phonefarm/src", "phonefarm"), ("game_opt_loop", "game_opt_loop", "game_opt_loop"))
GRAY_LAYER = ("libVkLayer_refknobs.so", "VkLayer_refknobs.json")
BUSY = ("claimed", "preparing", "blocked")
KEEP = 5
KILLMODE_DROPIN_NAME = "10-hgamey-killmode.conf"
KILLMODE_DROPIN_CONTENT = (
    "# Managed by hgamey deploy.py: keep detached job_runtime workers alive across service restarts.\n"
    "[Service]\n"
    "KillMode=process\n"
)


class DeployError(RuntimeError):
    pass


class RolledBack(DeployError):
    pass


def say(message):
    print("deploy: " + message, file=sys.stderr, flush=True)


def path(value):
    return Path(os.path.expanduser(value))


def run(argv, **kwargs):
    say("$ " + " ".join(map(str, argv)))
    # Build and service commands talk on stderr; stdout carries only the receipt JSON.
    subprocess.run([str(a) for a in argv], check=True, stdout=sys.stderr, **kwargs)


def git(*args):
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True, text=True).stdout.strip()


def load_config(name, config_file=None):
    file = path(config_file) if config_file else REPO / "deploy" / (name + ".json")
    try:
        config = json.loads(file.read_text())
    except (OSError, ValueError) as error:
        raise DeployError(f"cannot read {file}: {error}")
    required = {"schema", "root", "work", "jobs_roots", "stop", "start", "nodes", "gray_layer"}
    if config.get("schema") != CONFIG_SCHEMA or not required <= set(config):
        raise DeployError(f"{file} needs schema {CONFIG_SCHEMA} and keys {sorted(required)}")
    return config


def service_plan(root, node_id, platform, home, environment):
    """The service manager owns the launcher; independent task groups survive its restart."""
    user = pwd.getpwuid(os.getuid()).pw_name
    args = [sys.executable, str(root / 'harness-ops/node/node_launch.py'), '--config',
            str(root / 'node-launch.json'), '--workdir', str(root), '--no-tunnel']
    if platform == 'darwin':
        label = 'com.hgamey.node.' + node_id
        filename = root / (label + '.plist')
        installed = '/Library/LaunchDaemons/' + label + '.plist'
        content = plistlib.dumps({'Label': label, 'UserName': user, 'ProgramArguments': args,
            'WorkingDirectory': str(root), 'EnvironmentVariables': environment, 'KeepAlive': True,
            'StandardOutPath': str(root / 'launcher.log'), 'StandardErrorPath': str(root / 'launcher.log')})
        stop = ['sudo', '-n', '/bin/launchctl', 'bootout', 'system/' + label]
        start = ['sudo', '-n', '/bin/launchctl', 'bootstrap', 'system', installed]
        rule = user + ' ALL=(root) NOPASSWD: ' + ', '.join(' '.join(command[2:]) for command in (stop, start))
        install = '''set -e
rule=$(/usr/bin/mktemp)
trap '/bin/rm -f "$rule"' EXIT
printf '%s\\n' "$3" > "$rule"
/usr/sbin/visudo -cf "$rule"
/usr/bin/install -o root -g wheel -m 644 "$1" "$2"
/usr/bin/install -d -o root -g wheel -m 755 /etc/sudoers.d
/usr/bin/install -o root -g wheel -m 440 "$rule" "$4"
'''
        return {'path': filename, 'content': content,
                'prepare': [['sudo', '/bin/sh', '-c', install, 'hgamey-join-service', str(filename),
                             installed, rule, '/etc/sudoers.d/hgamey-node-' + node_id]],
                'stop': [stop], 'start': [start]}
    if platform != 'linux':
        raise DeployError('joining a computer currently supports Linux and macOS')
    label = 'hgamey-node-' + node_id + '.service'
    def word(value):
        return json.dumps(value, ensure_ascii=False).replace('%', '%%')
    content = '\n'.join(['[Unit]', 'Description=HGamey execution node', '', '[Service]', 'Type=simple',
        'ExecStart=' + ' '.join(word(value) for value in args), 'WorkingDirectory=' + str(root).replace('%', '%%'),
        'Environment=' + ' '.join(word(key + '=' + value) for key, value in environment.items()),
        'KillMode=process', 'Restart=on-failure', '', '[Install]', 'WantedBy=default.target', ''])
    return {'path': home / '.config/systemd/user' / label, 'content': content.encode(),
            'prepare': ([] if (LINGER_DIR / user).exists() else [['sudo', 'loginctl', 'enable-linger', user]])
                       + [['systemctl', '--user', 'daemon-reload']],
            'stop': [['systemctl', '--user', 'stop', label]],
            'start': [['systemctl', '--user', 'enable', '--now', label]]}


def join_node(center, invite, name, root, port, ref, fetch, *, home=None):
    """Enroll once, then use the ordinary publication and version check."""
    sys.path.insert(0, str(REPO / 'harness-ops/node'))
    from node_connector import join
    root = path(root).resolve()
    if root.exists() and any(root.iterdir()):
        raise DeployError('join requires a new empty installation directory; use --config to upgrade an existing installation')
    data = root / 'data'
    data.mkdir(parents=True, exist_ok=True)
    node = join(center, invite, name, str(data))
    token_file = data / '_node/admin.token'
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(secrets.token_urlsafe(32) + '\n')
    launch = {'schema': 'hgamey/node-launch@1', 'node_token_file': str(token_file), 'service_args': [
        '--phonefarm', str(root / 'phonefarm'), '--game-opt-loop', str(root / 'game_opt_loop'),
        '--data-dir', str(data), '--host', '127.0.0.1', '--port', str(port)]}
    (root / 'node-launch.json').write_text(json.dumps(launch, indent=1) + '\n')
    environment = {'DEVLOCK_DIR': str(path(os.environ.get('DEVLOCK_DIR', str(root / 'locks'))).resolve()),
                   'HG_CONFIG_DIR': str(root / 'config'), 'PATH': os.environ.get('PATH', os.defpath)}
    service = service_plan(root, node['node_id'], sys.platform, home or Path.home(), environment)
    service['path'].parent.mkdir(parents=True, exist_ok=True)
    service['path'].write_bytes(service['content'])
    config = {'schema': CONFIG_SCHEMA, 'name': name, 'root': str(root), 'work': str(root / 'deploy-work'),
        'repository': str(REPO),
        'jobs_roots': [str(data / 'jobs')], 'stop': service['stop'], 'start': service['start'],
        'nodes': [{'url': 'http://127.0.0.1:' + str(port), 'token_file': str(token_file)}],
        'gray_layer': False, 'path_prepend': ['~/.cargo/bin']}
    configuration = root / 'deploy-node.json'
    configuration.write_text(json.dumps(config, indent=1) + '\n')
    if any(command[0] == 'sudo' for command in service['prepare']):
        say('join needs sudo to ' + ('install the system LaunchDaemon and its noninteractive restart permission'
                                    if sys.platform == 'darwin' else 'enable lingering for the joining user'))
    for command in service['prepare']:
        run(command)
    # A new launchd job has no service to boot out yet. Future upgrades use stop.
    first = sys.platform == 'darwin'
    result = deploy(name, {**config, 'stop': []} if first else config, ref, fetch, False)
    if result == 0:
        install_updates(configuration, home=home)
    say('joined; upgrades: python3 deploy.py --config ' + shlex.quote(str(configuration)))
    return result


def _is_loopback_address(host):
    try:
        return ipaddress.ip_address(host.strip('[]')).is_loopback
    except ValueError:
        return False


def node_open(request, node_url, timeout):
    """Open request to a node. A node on this machine is never reached through http_proxy: the proxy cannot see our
    loopback and answers 502, which reads as a failed deploy. Other URLs keep the environment's proxy settings."""
    host = (urllib.parse.urlsplit(node_url).hostname or '').lower()
    if host == 'localhost' or host.endswith('.localhost') or _is_loopback_address(host):
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def reports(config, wait):
    """What each configured node says it runs, read from GET /node."""
    found = []
    for node in config["nodes"]:
        token = path(node["token_file"]).read_text().strip()
        request = urllib.request.Request(node["url"].rstrip("/") + "/node",
            headers={"Authorization": "Bearer " + token, "User-Agent": "phonefarm-target/1"})
        deadline = time.monotonic() + wait
        while True:
            try:
                with node_open(request, node['url'], 10) as response:
                    value = json.load(response)
                break
            except (OSError, ValueError) as error:
                if time.monotonic() >= deadline:
                    value, failure = None, str(error)
                    break
                time.sleep(2)
        if value is None:
            found.append({"url": node["url"], "error": failure})
            continue
        programs = (value.get("execution") or {}).get("programs") or {}

        def stamped(name):
            return (((programs.get(name) or {}).get("identity") or {}).get("build") or {}).get("source_revision")

        found.append({"url": node["url"], "node_id": value.get("node_id"),
                      "service": (value.get("service") or {}).get("revision"),
                      "phonefarm": stamped("phonefarm"), "game_opt_loop": stamped("game_opt_loop")})
    return found


def busy(config):
    found = []
    for root in config["jobs_roots"]:
        database = path(root) / ".queue.sqlite3"
        if not database.exists():
            continue
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            rows = connection.execute("SELECT job_id, state FROM jobs WHERE state IN (?, ?, ?)", BUSY).fetchall()
        finally:
            connection.close()
        found += [{"jobs_root": root, "job_id": job, "state": state} for job, state in rows]
    return found


def extract(sha, destination):
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    archive = subprocess.Popen(["git", "-C", str(REPO), "archive", "--format=tar", sha], stdout=subprocess.PIPE)
    # -m gives fresh mtimes, so cargo never takes an older commit's file for one it already built.
    unpack = subprocess.run(["tar", "-x", "-m", "-f", "-", "-C", str(destination)], stdin=archive.stdout)
    archive.stdout.close()
    if archive.wait() or unpack.returncode:
        raise DeployError("could not extract " + sha)


def identity(executable, name):
    out = subprocess.run([str(executable), "runtime-info", "--json"], cwd=executable.parent,
                         capture_output=True, timeout=10, check=True).stdout
    value = json.loads(out)
    if value.get("program") != name:
        raise DeployError(f"{executable} reports program {value.get('program')!r}, expected {name}")
    return value.get("build") or {}


def build(sha, source, work, config):
    builds = work / "builds"
    result = builds / sha
    wanted = [executable for _, _, executable in PROGRAMS] + (list(GRAY_LAYER) if config["gray_layer"] else [])
    if all((result / name).is_file() for name in wanted):
        say("reusing the build of " + sha[:12])
        return result
    partial = builds / (sha + ".partial")
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir(parents=True)
    env = dict(os.environ, HGAMEY_BUILD_REVISION=sha, HGAMEY_BUILD_DIRTY="false")
    env["PATH"] = os.pathsep.join([os.path.expanduser(p) for p in config.get("path_prepend", [])] + [env.get("PATH", os.defpath)])
    env.update({key: os.path.expanduser(value) for key, value in config.get("build_env", {}).items()})
    for name, crate, executable in PROGRAMS:
        target = work / "target" / name
        run(["cargo", "build", "--release", "--locked", "-q"], cwd=source / crate, env=dict(env, CARGO_TARGET_DIR=str(target)))
        shutil.copy2(target / "release" / executable, partial / executable)
        if sys.platform == "darwin":
            run(["codesign", "--force", "--sign", "-", partial / executable])
        stamped = identity(partial / executable, name)
        if stamped.get("source_revision") != sha or stamped.get("source_dirty") is not False:
            raise DeployError(f"{name} build reports {stamped}, expected a clean {sha}")
    if config["gray_layer"]:
        layer = source / "phonefarm" / "knobs" / "gray" / "build"
        run([layer / "build_layer.sh"], cwd=source / "phonefarm", env=env)
        for name in GRAY_LAYER:
            shutil.copy2(layer / "out" / name, partial / name)
    if result.exists():
        shutil.rmtree(result)
    os.replace(partial, result)
    return result


class Publication:
    """Replaces installation files one by one, keeping what it overwrote so a failure can put it back."""

    def __init__(self, backup):
        self.backup, self.replaced, self.created = backup, [], []

    def put(self, source, target, mode):
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise DeployError(f"{target} is not an ordinary file; not replacing it")
        if target.is_file() and target.stat().st_mode & 0o777 == mode and filecmp.cmp(source, target, shallow=False):
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            saved = self.backup / str(len(self.replaced))
            shutil.copy2(target, saved)
            self.replaced.append((target, saved))
        else:
            self.created.append(target)
        temporary = target.with_name("." + target.name + ".deploy")
        shutil.copyfile(source, temporary)
        os.chmod(temporary, mode)
        os.replace(temporary, target)
        return True

    def component(self, source, target):
        changed = 0
        for base, directories, files in os.walk(source):
            directories[:] = sorted(d for d in directories if d not in RESERVED)
            for name in sorted(set(files) - RESERVED):
                file = Path(base) / name
                if file.is_symlink():
                    raise DeployError(f"{file} is a symlink; deploy publishes ordinary files only")
                mode = 0o755 if file.stat().st_mode & 0o111 else 0o644
                changed += self.put(file, target / file.relative_to(source), mode)
        return changed

    def undo(self):
        for target, saved in reversed(self.replaced):
            temporary = target.with_name("." + target.name + ".deploy")
            shutil.copy2(saved, temporary)
            os.replace(temporary, target)
        for target in reversed(self.created):
            if target.exists():
                target.unlink()

    def save(self):
        (self.backup / "manifest.json").write_text(json.dumps(
            {"replaced": [[str(t), str(s)] for t, s in self.replaced], "created": [str(t) for t in self.created]}, indent=1))


def prune(directory, keep, protect):
    entries = sorted((p for p in directory.iterdir() if p.name != protect), key=lambda p: p.stat().st_mtime)
    for old in entries[:-keep] if len(entries) > keep else []:
        shutil.rmtree(old, ignore_errors=True)


def deploy(name, config, ref, fetch, force, *, automatic=False):
    root, work = path(config["root"]), path(config["work"])
    work.mkdir(parents=True, exist_ok=True)
    with open(work / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeployError("another deploy is running on this node")
        if fetch:
            run(["git", "-C", REPO, "fetch", "-q", "origin"])
        sha = git("rev-parse", "--verify", ref + "^{commit}")
        started = time.time()
        say(f"deploying {sha[:12]} ({ref}) to {name}")
        before = reports(config, wait=0)
        source = work / "src"
        extract(sha, source)
        built = build(sha, source, work, config)
        with idle_window(config, automatic) as idle:
            if not idle:
                return 3
            return publish(name, config, sha, ref, started, before, source, built, work, automatic)


@contextmanager
def idle_window(config, automatic):
    if not automatic:
        yield True
        return
    # Job launch already holds intake; keep that same lock across publication.
    # A request received during the build can finish before we decide to switch.
    with ExitStack() as locks:
        for root in config['jobs_roots']:
            stream = locks.enter_context(open(path(root) / '.intake.lock', 'a'))
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        paused = load_config(None, path(config['root']) / 'deploy-node.json').get('updates_paused', False)
        yield not paused and not any(job['state'] in ('claimed', 'preparing') for job in busy(config))


def _systemd_stop_targets(stop_commands):
    """Extract `(systemctl_prefix, is_user, units)` from `systemctl [...] stop <unit>...` entries."""
    targets = []
    for argv in stop_commands or []:
        if not isinstance(argv, (list, tuple)) or not argv:
            continue
        cmd = [str(a) for a in argv]
        ctl_idx = next((i for i, tok in enumerate(cmd) if os.path.basename(tok) == "systemctl"), None)
        if ctl_idx is None:
            continue
        try:
            stop_idx = cmd.index("stop", ctl_idx + 1)
        except ValueError:
            continue
        prefix = cmd[:stop_idx]
        is_user = "--user" in prefix[ctl_idx + 1:]
        units = [arg if "." in arg else arg + ".service" for arg in cmd[stop_idx + 1:] if not arg.startswith("-")]
        if units:
            targets.append((prefix, is_user, units))
    return targets


def ensure_systemd_killmode(config, *, home=None, runner=None):
    """Ensure every systemd unit in `config['stop']` has `KillMode=process` before stopping it.

    If a unit's effective KillMode is not `process`, install `<unit>.d/10-hgamey-killmode.conf` setting
    `KillMode=process` and run `daemon-reload` so detached `job_runtime.py` workers survive the restart.
    Units that already report `KillMode=process` are left untouched.
    """
    targets = _systemd_stop_targets(config.get("stop"))
    if not targets:
        return []
    exec_run = runner or subprocess.run
    user_base = (
        Path(home) / ".config/systemd/user"
        if home is not None
        else Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "systemd/user"
    )
    updated = []
    reload_prefixes = []
    for prefix, is_user, units in targets:
        scope_changed = False
        for unit in units:
            probe = exec_run([*prefix, "show", "-p", "LoadState", "-p", "KillMode", unit],
                             capture_output=True, text=True, check=False)
            if probe.returncode != 0:
                say(f"warning: could not inspect KillMode of {unit}: {(probe.stderr or probe.stdout).strip()}")
                continue
            props = {}
            for line in probe.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
            if props.get("LoadState") != "loaded":
                continue
            current = props.get("KillMode", "")
            if current == "process":
                continue
            dropin_dir = (user_base if is_user else Path("/etc/systemd/system")) / f"{unit}.d"
            dropin = dropin_dir / KILLMODE_DROPIN_NAME
            dropin_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=dropin_dir, delete=False, encoding="utf-8") as tmp:
                tmp.write(KILLMODE_DROPIN_CONTENT)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp_path = tmp.name
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, dropin)
            say(f"installed {dropin} (was KillMode={current or 'unknown'} -> process)")
            updated.append({"unit": unit, "previous": current, "dropin": str(dropin)})
            scope_changed = True
        if scope_changed and prefix not in reload_prefixes:
            reload_prefixes.append(prefix)
    for prefix in reload_prefixes:
        if runner is not None:
            runner([*prefix, "daemon-reload"], check=True)
        else:
            run([*prefix, "daemon-reload"])
    return updated


def publish(name, config, sha, ref, started, before, source, built, work, automatic):
    root = path(config['root'])
    backup = work / "backups" / time.strftime("%Y%m%dT%H%M%S")
    backup.mkdir(parents=True)
    publication, changed = Publication(backup), {}
    cursor = root / "harness-ops"
    release_before = os.readlink(cursor).split("/")[1] if cursor.is_symlink() else None
    started_new = False
    ensure_systemd_killmode(config)
    for argv in config["stop"]:
        run(argv)
    try:
        jobs = busy(config)  # Manual publication still records rather than rejects live jobs.
        if config.get('repository'):
            publication.put(source / 'deploy.py', root / 'deploy.py', 0o755)
        for component, _, executable in PROGRAMS:
            changed[component] = publication.component(source / component, root / component)
            changed[component] += publication.put(built / executable, root / component / executable, 0o755)
        if config["gray_layer"]:
            for file in GRAY_LAYER:
                changed["phonefarm"] += publication.put(built / file, root / "phonefarm/knobs/gray/build/out" / file, 0o644)
        (source / "harness-ops/node/runtime-build.json").write_text(json.dumps(
            {"schema": "hgamey/source-build@1", "repository": "HGamey/hgamey", "revision": sha, "dirty": False}) + "\n")
        overlay = json.loads(subprocess.run(
            [sys.executable, str(source / "harness-ops/node/deploy_overlay.py"), "activate", "--root", str(root),
             "--source", str(source / "harness-ops"), "--keep", "10"],
            check=True, capture_output=True, text=True).stdout)
        if automatic:
            for argv in config['start']:
                run(argv)
            started_new = True
            after = reports(config, wait=120)
            if not all(report.get(key) == sha for report in after for key in ('service', 'phonefarm', 'game_opt_loop')):
                raise DeployError('updated service does not report the recommended version')
    except BaseException as error:
        say("publication failed; putting the previous files back")
        if started_new:
            for argv in config['stop']:
                run(argv)
        publication.undo()
        if release_before and os.readlink(cursor).split("/")[1] != release_before:
            run([sys.executable, source / "harness-ops/node/deploy_overlay.py", "rollback", "--root", root, "--run", release_before])
        for argv in config["start"]:
            run(argv)
        if automatic:
            restored = reports(config, wait=120)
            if any(current.get(key) != previous.get(key) for current, previous in zip(restored, before)
                   for key in ('service', 'phonefarm', 'game_opt_loop')):
                raise DeployError('rollback did not restore the previous running version') from error
            raise RolledBack(str(error)) from error
        raise
    finally:
        publication.save()
    if not automatic:
        for argv in config["start"]:
            run(argv)
        after = reports(config, wait=120)
    ok = all(report.get(key) == sha for report in after for key in ("service", "phonefarm", "game_opt_loop"))
    receipt = {"schema": SCHEMA, "node": name, "commit": sha, "ref": ref, "status": "succeeded" if ok else "check_failed",
               "started_at": started, "finished_at": time.time(), "harness_release": overlay["run_id"],
               "files_changed": changed, "backup": str(backup), "forced_over": jobs, "before": before, "after": after}
    (root / "deploy-state" / overlay["run_id"] / "deploy.json").write_text(json.dumps(receipt, indent=1) + "\n")
    prune(work / "builds", KEEP, sha)
    prune(work / "backups", KEEP, backup.name)
    print(json.dumps(receipt, indent=1))
    if not ok:
        say("a node does not report the deployed commit; see 'after' above. To go back: "
            f"python3 deploy.py {name} --ref <previous commit>")
        service_log = root / "node_service.log"
        if service_log.is_file():
            tail = service_log.read_text(errors="replace").splitlines()[-8:]
            say(f"last lines of {service_log} (the service's own reason, e.g. 'Address already in use'):")
            for line in tail:
                say("  " + line)
    return 0 if ok else 1


def status(name, config):
    root = path(config["root"])
    cursor = root / "harness-ops"
    release = os.readlink(cursor).split("/")[1] if cursor.is_symlink() else None
    receipt = root / "deploy-state" / release / "deploy.json" if release else None
    installed = json.loads(receipt.read_text()) if receipt and receipt.is_file() else None
    print(json.dumps({"node": name, "harness_release": release,
                      "installed": installed and {k: installed[k] for k in ("commit", "status", "finished_at")},
                      "running": reports(config, wait=0)}, indent=1))
    return 0


def update_path(config):
    return path(config['jobs_roots'][0]).parent / '_node/update.json'


def write_json(filename, value):
    with tempfile.NamedTemporaryFile(mode='w', dir=filename.parent, delete=False) as stream:
        json.dump(value, stream, indent=1)
        temporary = stream.name
    os.replace(temporary, filename)


def update_state(config, **fields):
    filename = update_path(config)
    try:
        value = json.loads(filename.read_text())
    except FileNotFoundError:
        value = {}
    if fields:
        value.update(fields, observed_at=time.time())
        write_json(filename, value)
    return value


def pause_updates(config_file, paused):
    config = load_config(None, config_file)
    config['updates_paused'] = paused
    write_json(path(config_file), config)
    return update_state(config, paused=paused, status='paused' if paused else 'waiting')


def update_service_plan(root, node_id, platform, home):
    """Run outside the node service, which publication stops and restarts."""
    args = [sys.executable, str(root / 'deploy.py'), 'auto', '--config', str(root / 'deploy-node.json')]
    if platform == 'darwin':
        label = 'com.hgamey.node-update.' + node_id
        source = root / (label + '.plist')
        target = '/Library/LaunchDaemons/' + label + '.plist'
        content = plistlib.dumps({'Label': label, 'UserName': pwd.getpwuid(os.getuid()).pw_name,
            'ProgramArguments': args, 'WorkingDirectory': str(root), 'StartInterval': 60, 'RunAtLoad': True,
            'EnvironmentVariables': {'HOME': str(home), 'PATH': os.environ.get('PATH', os.defpath)},
            'StandardOutPath': str(root / 'auto-update.log'), 'StandardErrorPath': str(root / 'auto-update.log')})
        commands = [['sudo', '/usr/bin/install', '-o', 'root', '-g', 'wheel', '-m', '644', str(source), target],
                    ['sudo', '/bin/launchctl', 'bootstrap', 'system', target]]
        return {'files': {source: content}, 'commands': commands}
    label = 'hgamey-node-update-' + node_id
    directory = home / '.config/systemd/user'
    word = lambda value: json.dumps(value, ensure_ascii=False).replace('%', '%%')
    service = '\n'.join(['[Unit]', 'Description=Update the idle HGamey execution node', '', '[Service]',
        'Type=oneshot', 'ExecStart=' + ' '.join(word(value) for value in args),
        'WorkingDirectory=' + str(root).replace('%', '%%'),
        'Environment=' + word('PATH=' + os.environ.get('PATH', os.defpath)), ''])
    timer = '\n'.join(['[Unit]', 'Description=Check the HGamey recommended version', '', '[Timer]',
        'OnBootSec=30', 'OnUnitInactiveSec=60', '', '[Install]', 'WantedBy=timers.target', ''])
    return {'files': {directory / (label + '.service'): service.encode(),
                      directory / (label + '.timer'): timer.encode()},
            'commands': [['systemctl', '--user', 'daemon-reload'],
                         ['systemctl', '--user', 'enable', '--now', label + '.timer']]}


def install_updates(config_file, *, home=None):
    config = load_config(None, config_file)
    root = path(config['root'])
    config.setdefault('repository', str(REPO))
    # Bootstrap only the updater: the old service can demonstrate its own upgrade.
    if Path(__file__).resolve() != (root / 'deploy.py').resolve():
        shutil.copyfile(__file__, root / 'deploy.py')
    write_json(root / 'deploy-node.json', config)
    node_id = (update_path(config).parent / 'id').read_text().strip()
    plan = update_service_plan(root, node_id, sys.platform, home or Path.home())
    for filename, content in plan['files'].items():
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_bytes(content)
    for command in plan['commands']:
        run(command)
    initial = {} if update_state(config) else {'status': 'waiting', 'recommended_revision': None, 'behind': None}
    update_state(config, enabled=True, paused=config.get('updates_paused', False), **initial)


def auto_update(config_file, *, fetch=True):
    global REPO
    config = load_config(None, config_file)
    REPO = path(config['repository'])
    state = update_state(config)
    if config.get('updates_paused'):
        update_state(config, status='paused', paused=True)
        return 0
    try:
        sys.path.insert(0, str(path(config['root']) / 'harness-ops/node'))
        from node_connector import exchange
        connection = json.loads((update_path(config).parent / 'center.json').read_text())
        response = exchange(connection['url'], 'GET', '/node-connect/update', headers={
            'Authorization': 'Bearer ' + connection['token'], 'X-Expected-Node-ID': connection['center_id']})
        if response['status'] != 200:
            raise DeployError('center recommendation returned HTTP ' + str(response['status']))
        revision = json.loads(response['body'])['revision']
        current = reports(config, wait=0)[0]['service']
        update_state(config, recommended_revision=revision, current_revision=current, error=None,
                     behind=state.get('behind') if state.get('recommended_revision') == revision else None)
        if current == revision:
            update_state(config, status='current', behind=0)
            return 0
        if fetch:
            run(['git', '-C', REPO, 'fetch', '-q', 'origin'])
        behind = int(git('rev-list', '--count', current + '..' + revision))
        if any(job['state'] in ('claimed', 'preparing') for job in busy(config)):
            update_state(config, status='waiting', behind=behind)
            return 0
        update_state(config, behind=behind, status='building')
        result = deploy(config.get('name', 'joined'), config, revision, False, False, automatic=True)
        paused = load_config(None, config_file).get('updates_paused', False)
        update_state(config, status=('paused' if paused else 'waiting') if result == 3 else 'updated',
                     paused=paused, behind=behind if result == 3 else 0,
                     current_revision=current if result == 3 else revision)
        return 0
    except (DeployError, OSError, ValueError, KeyError, subprocess.CalledProcessError, sqlite3.Error) as error:
        update_state(config, status='rolled_back' if isinstance(error, RolledBack) else 'failed', error=str(error))
        say('automatic update failed: ' + str(error))
        return 2


def main(argv=None):
    global REPO
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['auto']:
        parser = argparse.ArgumentParser(description='Follow the center version while idle; preserve the old version on failure.')
        parser.add_argument('--config', required=True)
        action = parser.add_mutually_exclusive_group()
        action.add_argument('--install', action='store_true', help='install the periodic updater without changing the running node')
        action.add_argument('--pause', action='store_true', help='pause automatic updates on this computer')
        action.add_argument('--resume', action='store_true', help='resume automatic updates')
        args = parser.parse_args(argv[1:])
        if args.install:
            install_updates(args.config)
            return 0
        if args.pause or args.resume:
            print(json.dumps(pause_updates(args.config, args.pause)))
            return 0
        return auto_update(args.config)
    if argv[:1] == ['join']:
        parser = argparse.ArgumentParser(description='Install this computer as an outbound HGamey execution node.', allow_abbrev=False)
        parser.add_argument('--center', required=True)
        parser.add_argument('--invite', required=True)
        parser.add_argument('--name', required=True)
        parser.add_argument('--root', required=True, help='new empty installation directory')
        parser.add_argument('--port', type=int, default=8765)
        parser.add_argument('--ref', default='origin/main')
        parser.add_argument('--no-fetch', action='store_true')
        args = parser.parse_args(argv[1:])
        try:
            return join_node(args.center, args.invite, args.name, args.root, args.port, args.ref, not args.no_fetch)
        except (DeployError, OSError, ValueError, subprocess.CalledProcessError) as error:
            say('join failed: ' + str(error))
            return 2
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("node", nargs='?', help="node name; settings come from deploy/<node>.json")
    parser.add_argument('--config', help='local deployment configuration generated by join')
    parser.add_argument("--ref", default="origin/main", help="commit, branch or tag to deploy (default origin/main)")
    parser.add_argument("--no-fetch", action="store_true", help="do not git fetch origin first")
    parser.add_argument("--force", action="store_true", help="accepted for compatibility; deployment already proceeds over running jobs")
    parser.add_argument("--status", action="store_true", help="show the installed commit and what the nodes report")
    args = parser.parse_args(argv)
    if not args.node and not args.config:
        parser.error('provide a node name or --config')
    try:
        config = load_config(args.node, args.config)
        if config.get('repository'):
            REPO = path(config['repository'])
        name = args.node or config.get('name', 'joined')
        if args.status:
            return status(name, config)
        return deploy(name, config, args.ref, not args.no_fetch, args.force)
    except (DeployError, OSError, ValueError, subprocess.CalledProcessError, sqlite3.Error) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            say(error.stderr if isinstance(error.stderr, str) else error.stderr.decode(errors="replace"))
        say(f"failed: {error}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
