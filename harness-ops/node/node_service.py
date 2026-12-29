#!/usr/bin/env python3
"""HGamey 手机节点服务：跑在插着手机的那台机器上，只监听 127.0.0.1，由 cloudflared 隧道出网。

两张脸，管理 token（Authorization: Bearer <PHONEFARM_NODE_TOKEN>）全部可用；
另有**只读 token** = HMAC-SHA256(管理 token, "hgamey-node-readonly-v1") 的十六进制，可读 /node、/jobs 与产物，以及 POST /mcp 的只读工具
（给云端 Actions 用：泄露了也碰不了手机）。两边各自从管理 token 推导，不用传文件。

  /mcp    MCP streamable HTTP（JSON 响应形态）⇄ stdio `phonefarm serve`，工具白名单。给云端 pi 用。
  /jobs   真机任务。给开发机上的 agent 用（客户端 pf-node）：
            POST /jobs           body = tar.gz（可空）, 头 X-Job: {"bin": "phonefarm", "argv": [...], "label": "judge"}
                                 argv 里 @in/<路径> → 上传文件解开后的绝对路径；@out → 本任务输出目录
            GET  /jobs/<id>      状态 JSON（running / exit code）
            GET  /jobs/<id>/log?offset=N   stdout+stderr 增量
            GET  /jobs/<id>/out?archive=tar  目录流式 tar，支持 Range 和 offset；旧接口仍返回 tar.gz
                 /out?meta=1                → {"kind": "tar.gz"|"file", "size", "sha256", "etag"}
                 /out?offset=N&length=M&etag=E  分块下载（断了从 offset 续）；etag 对不上回 409（输出变了，重来）
                 /out?path=<相对路径>[&meta=1|&offset=..]  只下输出目录里的一个文件（目录则打成 tar.gz）
                 也认标准 Range: bytes=a-b（回 206），If-Range 对不上就回整份
            POST /jobs/<id>/cancel  {"force": false} 持久化停止请求；force=true 显式升级
            POST /jobs/<id>/kill    兼容旧升级语义；killed 表示请求已记录
          X-Job 可带 "exe": "@in/<路径>"，用上传的可执行代替缺省的（测未合并分支）。
  /admin/restart  退出进程，由 run_node.sh 的循环用新代码重新拉起。
  /health 无需 token，只回 ok（给隧道探活）。
  /dash   实时看板只读看板，用独立查看密码（~/.config/hgamey/dash.pass），逻辑在 dash.py。
  /remote 远程操作设备（个人操作员令牌，MCP 在 /remote/mcp），网页控制台 /dash/control，逻辑在 node_remote.py。

phonefarm/adb/devlock 在 phonefarm 根目录下执行，game_opt_loop 在它自己的仓库目录下执行。
执行任务使用独立的锁 owner，label 只供展示；phonefarm/GOL/helper 保留内部锁路线，raw adb/fetch_apk 由 devlock run 包裹，
指定了串号（adb -s、fetch_apk 的 serial）只占那台手机，没指定才占整台电脑。
显式 devlock 管理命令的 acquire/renew/release 等身份仍可跨请求，不改写其位置参数。
"""
import sqlite3
import shutil
import node_doctor
import argparse, errno, gzip, hashlib, hmac, io, ipaddress, itertools, json, math, os, re, signal, subprocess, sys, tarfile, tempfile, threading, time, uuid, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote, urlencode
from node_read import NodeRead, artifact_page, image_inventory
from job_center import JobCenter, REMOTE_UPLOAD
from node_identity import load_identity
from node_history import JobHistory, HistoryError, load_history_config
from job_export_cache import (
    DEFAULT_MAX_BYTES as DEFAULT_EXPORT_CACHE_MAX_BYTES,
    ExportCache,
    validate_max_bytes as validate_export_cache_max_bytes,
    validate_root as validate_export_cache_root,
)
from device_registry import DeviceRegistry, RegistryError, LIMIT as MAX_DEVICE_REGISTRY
from device_scope import (DeviceScope, SESSION_VALUES, validate_job as validate_device_job,
                          serial_from_argv, binding_argument, same_binding, canonical_resources)
from center_export import CenterExports, CenterExportError
import center_import
from node_results import NodeResults, ResultError, MAX_RECORD, MAX_IMPORT_BODY
import dataset_compact
import dataset_download
import dataset_catalog
import download_log
import center_disk_gate
import dataset_offload
import dataset_specs
import dataset_storage
import dataset_tree
import fleet_health
import gray_layers
import job_discard
import meeting_requirements
import phone_tethering
import redteam_signoff
import skills_gates
from directory_tar import DirectoryTar
from email.utils import formatdate
from node_result_compare import compare_query
from node_result_cross_compare import cross_compare_query
from node_research import NodeResearch, ResearchError, MAX_WRITE as MAX_RESEARCH_WRITE, ATTACHMENT_MAX, ATTACHMENT_LIMITS
import job_experiment
import approval_sign
import job_approvals
import job_steer
from node_media import MediaError
from node_fleet import FleetState
from node_agents import AgentError, NodeAgents, ACTIVE_WITHIN_S, activity as agent_activity, annotate as agent_annotate
from agent_onboarding import invitation_prompt
from node_directory import NodeDirectory, DirectoryError, _ProbeError, DEADLINE_S
import node_connection_http
import media_thumbs
from node_games import NodeGames, GameError, MAX_MANIFEST
from node_uploads import NodeUploads
from node_deployments import NodeDeployments, DeploymentError
from game_assets import AssetUploadError, UPLOAD_MAX
import agent_duties
import job_runtime
import job_inputs
import job_preparation
import job_budget
from job_capacity import normalize_slots, check_fit, CapacityExceeded
from runtime_identity import ConfiguredPrograms, ProgramCompatibilityError
from job_events import NodeJobEvents, JobEventError
from job_dispatch import JobDispatch, ServiceDraining, file_lock, ADB_RECORDER
from job_queue import RequestConflict, job_priority
from job_policy import require_policy
from node_lease import LeaseState, device_access, job_lease_receipts
from node_session import session_call, recover_session, recovery_plan, SessionError, MAX_REQUEST
from artifact_io import (SafeRoot, ArtifactChanged, relative_path, describe_file, ensure_unchanged,
                         directory_signature, archive_directory, EXPORT_LIMITS, ExportError, export_lock,
                         RefCommitLock)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import dash  # 实时看板 /dash（只读看板，独立查看密码）；它坏了不能拖垮 /jobs 和 /mcp
except Exception as e:  # noqa: BLE001
    dash = None
    print(f"dash 模块加载失败，/dash 不可用: {e!r}", file=sys.stderr)
try:
    import node_remote  # 远程操作 /remote 与 /dash/api/remote（操作员令牌）；坏了不拖垮其它接口
except Exception as e:  # noqa: BLE001
    node_remote = None
    print(f"node_remote 加载失败，/remote 不可用: {e!r}", file=sys.stderr)

MCP_ALLOW = {
    "phonefarm_devices", "phonefarm_fleet", "phonefarm_tasks", "phonefarm_runs", "phonefarm_last",
    "phonefarm_status", "phonefarm_show", "phonefarm_stats", "phonefarm_lessons", "phonefarm_tree",
    "phonefarm_campaign", "phonefarm_hyp", "phonefarm_pred", "phonefarm_caps", "phonefarm_tools",
    "phonefarm_schema", "phonefarm_config", "phonefarm_cat",
    "phonefarm_run", "phonefarm_benchmark", "phonefarm_script",
}
CALL_TIMEOUT = 300
OUT_CHUNK_MAX = 16 << 20   # 分块下载单块上限
MAX_UPLOAD = 512 << 20


# Coordinated with node_launch.STOP_SECONDS (36s): all graceful shutdown stages
# share a single deadline anchored at SIGTERM receipt so accept-loop stop, intake
# drain, response flush, and teardown complete cleanly before SIGKILL.
SHUTDOWN_BUDGET_S = 31.0
INTAKE_DRAIN_CAP_S = 25.0
RESPONSE_FLUSH_CAP_S = 5.0
SERVE_POLL_INTERVAL_S = 0.1


class GracefulThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that tracks actively executing HTTP requests so graceful shutdown
    waits for in-flight responses to finish flushing without blocking on idle keep-alive sockets."""

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
        self._active_lock = threading.Condition()
        self._active_requests = 0
        self.shutting_down = threading.Event()
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)

    def begin_request(self):
        with self._active_lock:
            self._active_requests += 1

    def end_request(self):
        with self._active_lock:
            self._active_requests = max(0, self._active_requests - 1)
            if self._active_requests == 0:
                self._active_lock.notify_all()

    def drain_active_requests(self, timeout=5.0):
        deadline = time.monotonic() + max(0.0, timeout)
        with self._active_lock:
            while self._active_requests > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._active_lock.wait(timeout=remaining)
            return True


class UploadError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def log(s):
    print(time.strftime("%F %T"), s, file=sys.stderr, flush=True)


# 只读 token 能调的 MCP 工具：白名单去掉会起任务、碰手机的三个
MCP_RO = MCP_ALLOW - {"phonefarm_run", "phonefarm_benchmark", "phonefarm_script"}


def readonly_token(admin_token):
    return hmac.new(admin_token.encode(), b"hgamey-node-readonly-v1", "sha256").hexdigest()


def restart_later():
    """Exit once the reply is out; the launcher starts the service again, with new code or as a joined computer."""
    threading.Timer(0.5, lambda: os._exit(0)).start()


def rpc_error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


# ═════════════ /mcp ═════════════

class RequestBody:
    """The connection's reader while one request is handled, counting what was read of its body. A response sent
    without reading the whole body would leave the rest on the connection, read as the start of the next request
    (Cloudflare carries many people's requests over a few connections): such a response closes the connection."""

    def __init__(self, stream, headers):
        self.stream, self.consumed = stream, 0
        lengths = headers.get_all("Content-Length", [])
        self.length = int(lengths[0]) if len(lengths) == 1 and lengths[0].strip().isdigit() else None
        self.unknown = bool(headers.get("Transfer-Encoding")) or (bool(lengths) and self.length is None)

    def unread(self):
        return self.unknown or self.length is not None and self.consumed < self.length

    def _count(self, data):
        self.consumed += len(data)
        return data

    def read(self, *args):
        return self._count(self.stream.read(*args))

    def read1(self, *args):
        return self._count(self.stream.read1(*args))

    def readline(self, *args):
        return self._count(self.stream.readline(*args))

    def readinto(self, buffer):
        n = self.stream.readinto(buffer)
        self.consumed += n or 0
        return n

    def __getattr__(self, name):
        return getattr(self.stream, name)


class McpChild:
    """一个 `phonefarm serve` 子进程；JSON-RPC id 在桥内改写，多客户端互不串号；挂了自动重启。"""

    def __init__(self, root):
        self.root, self.ids, self.lock = root, itertools.count(1), threading.RLock()
        self.waiters, self.proc, self.init_req = {}, None, None
        self._start()

    def _start(self):
        self.proc = subprocess.Popen(
            [os.path.join(self.root, "phonefarm"), "serve", "--root", self.root], cwd=self.root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
        if self.init_req:
            self.request(dict(self.init_req))
            self.notify({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _reader(self, proc):
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            w = self.waiters.pop(msg.get("id"), None)
            if w:
                w[1] = msg
                w[0].set()

    def _write(self, msg):
        with self.lock:
            if self.proc.poll() is not None:
                log(f"phonefarm serve 退出({self.proc.returncode})，重启")
                self._start()
            self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def request(self, msg):
        if msg.get("method") == "initialize":
            self.init_req = {k: v for k, v in msg.items() if k != "id"}
        orig, inner = msg.get("id"), next(self.ids)
        w = [threading.Event(), None]
        self.waiters[inner] = w
        self._write({**msg, "id": inner})
        if not w[0].wait(CALL_TIMEOUT):
            self.waiters.pop(inner, None)
            return rpc_error(orig, -32001, f"phonefarm 超过 {CALL_TIMEOUT}s 没回")
        return {**w[1], "id": orig}

    def notify(self, msg):
        self._write(msg)

    def handle(self, msg, allow=MCP_ALLOW):
        method = msg.get("method")
        if "id" not in msg:
            self.notify(msg)
            return None
        if method == "tools/call":
            name = (msg.get("params") or {}).get("name")
            if name not in allow:
                log(f"mcp 拒绝 {name}")
                return rpc_error(msg["id"], -32601, f"工具 {name} 不在白名单里")
            log(f"mcp tools/call {name}")
        resp = self.request(msg)
        if method == "tools/list" and "result" in resp:
            resp["result"]["tools"] = [t for t in resp["result"].get("tools", []) if t.get("name") in allow]
        return resp


# ═════════════ /jobs ═════════════

def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False


def _is_typed_bound_job(spec):
    if not isinstance(spec, dict) or spec.get("bin") != "phonefarm":
        return False
    argv = spec.get("argv") or []
    return binding_argument(spec) or argv[:2] in (["gray-layer", "session-recover"], ["game-deploy", "recover"])


def _job_lock_args(argv, owner):
    """An explicit CLI label must not turn separate jobs into nested owners."""
    result, i = [], 0
    values = (SESSION_VALUES | {"--request-id", "--request", "--session"} if argv[:1] == ["gray-layer"] else
              {"--serial", "--out", "--pairs", "--mode", "--evidence-origin"} if argv[:1] == ["gray-ab"] else set())
    while i < len(argv):
        arg = argv[i]
        if arg in values:
            if i + 1 == len(argv):
                raise ValueError(f"{arg} requires a value")
            result.extend(argv[i:i + 2])
            i += 2
        elif arg == "--lock-label":
            if i + 1 == len(argv):
                raise ValueError("--lock-label 缺少值；显示名请用任务 label")
            result.extend([arg, owner])
            i += 2
        elif arg.startswith("--lock-label="):
            result.extend(["--lock-label", owner])
            i += 1
        else:
            result.append(arg)
            i += 1
    return result


def _adb_call(argv):
    """adb's own options before its command: the serial it names with -s, and the command."""
    serial, args = None, iter(argv)
    for arg in args:
        if arg == "-s":
            serial = next(args, None)
        elif arg in ("-t", "-H", "-P", "-L", "--one-device"):
            next(args, None)
        elif not arg.startswith("-"):
            return serial, arg
    return serial, None


def _job_time_budget(spec):
    if "time_budget" not in spec:
        return None
    value = job_budget.normalize(spec["time_budget"])
    if device_access(spec) == "recovery":
        raise ValueError("time_budget is not supported for recovery jobs")
    return value


def _job_disk_guard(spec):
    if "disk_guard" not in spec:
        return None
    value = job_budget.normalize_disk_guard(spec["disk_guard"])
    if device_access(spec) == "recovery":
        raise ValueError("disk_guard is not supported for recovery jobs")
    return value


def _job_host_slots(spec):
    if "host_slots" not in spec:
        return None
    value = normalize_slots(spec["host_slots"])
    if device_access(spec) == "recovery":
        raise ValueError("host_slots is not supported for recovery jobs")
    return value


def read_host_capacity(path):
    """Read an explicit administrator policy before starting the service."""
    if path is None:
        return None
    with open(path, "rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("host capacity configuration exceeds 4 KiB")
    value = json.loads(raw)
    if (not isinstance(value, dict) or set(value) != {"schema", "slots"}
            or value["schema"] != "phonefarm/host-capacity@1"):
        raise ValueError("host capacity requires schema phonefarm/host-capacity@1 and slots")
    return normalize_slots(value["slots"])


class Jobs:
    def __init__(self, root, bins, data_dir=None, max_running=2, worker_prefix=None, host_capacity=None,
                 history_sources=None, export_cache_root=None, export_cache_max_bytes=None,
                 require_device_binding=False, experiment_url=None, dataset_archive=None,
                 dataset_storage_config=None, gnirehtet_bin=None, gnirehtet_service=None,
                 gnirehtet_port=None, admit_min_free_bytes=0):
        self.admit_min_free_bytes = admit_min_free_bytes  # 0 = gate off (tests); the service default is 40 GiB
        self.root, self.bins = root, bins
        self.dataset_archive = dataset_archive  # SafeRoot of the files that dataset manifests name as archive:<path>
        self.dataset_storage_config = dataset_storage_config
        self.gnirehtet_bin = gnirehtet_bin
        self.gnirehtet_service = gnirehtet_service
        self.gnirehtet_port = gnirehtet_port
        self.history_sources = history_sources if history_sources is not None else []
        self.data_root = os.path.abspath(data_dir or root)
        self.node_id = load_identity(self.data_root)
        try:
            with open(os.path.join(self.data_root, '_node', 'center.json')) as source:
                self.connection = json.load(source)
        except FileNotFoundError:
            self.connection = None
        self.experiment_url = experiment_url or job_experiment.DEFAULT_URL
        self.experiment_mirror = os.path.join(self.data_root, "_experiments", "experiments.git")
        self.update_config_dir = os.path.expanduser(os.environ.get("HG_CONFIG_DIR") or "~/.config/hgamey")
        if not os.path.isabs(self.update_config_dir):
            self.update_config_dir = os.path.join(os.path.expanduser("~/node"), self.update_config_dir)
        self.dir = os.path.join(self.data_root, "jobs" if data_dir else "_jobs")
        validate_export_cache_root(export_cache_root, self.dir, self.history_sources)
        export_cache_max_bytes = validate_export_cache_max_bytes(export_cache_max_bytes)
        os.makedirs(self.dir, exist_ok=True)
        self._read_root = SafeRoot(self.dir)
        self.export_cache = ExportCache(self._read_root, self.dir, export_cache_root, self.history_sources,
                                        max_bytes=export_cache_max_bytes)
        self.require_device_binding = bool(require_device_binding)
        if not isinstance(max_running, int) or not 1 <= max_running <= 64:
            raise ValueError("max_running must be between 1 and 64")
        self.pf_env, self.worker_entry = None, None
        self.contained_phonefarm = False  # main() 按 --contained-phonefarm 打开
        if worker_prefix is not None:
            from worker_config import node_configuration
            config = node_configuration(worker_prefix, self.dir)
            if "jobs.execution-reconcile-v1" in config.get("capabilities", []):
                self.worker_entry = os.path.join(worker_prefix, "phonefarm-worker")
        self.programs = ConfiguredPrograms(bins, self.pf_env)
        self.leases = LeaseState(bins, env=self.pf_env)
        self.device_scopes = DeviceScope(self)
        self.dispatch = JobDispatch(self, max_running, host_capacity=host_capacity)
        self._out_guard, self._sha_cache = threading.Lock(), {}
        self._ref_commit_lock = RefCommitLock(self.data_root)
        self.gray_layers = None if self.connection else gray_layers.GrayLayers(self)
        self.center = JobCenter(self)

    def path(self, jid, *p):
        if not re.fullmatch(r"[0-9a-f]{12}", jid or ""):
            raise KeyError(jid)
        path = os.path.join(self.dir, jid)
        for part in ("", *p):
            path = os.path.join(path, part) if part else path
            if os.path.islink(path):
                raise ValueError("job paths cannot be symbolic links")
        return path

    def _write_meta(self, jid, meta):
        self.path(jid)  # Validate the public ID before constructing a relative path.
        self._read_root.write_json(jid + "/meta.json", meta)

    def _read_meta(self, jid):
        self.path(jid)
        return self._read_root.read_json(jid + "/meta.json")

    def start(self, spec, body, request_id=None, *, admit=None, selection=None, internal=False, job_id=None):
        return self.center.start(
            spec, body, request_id, admit=admit, selection=selection, internal=internal, job_id=job_id
        )

    def accept(self, request, body, request_id=None, *, job_id=None, admit=None, internal=False):
        """Execute a request whose business context was resolved by the center."""
        if 'recovery' in request:
            recovery = request['recovery']
            def submit(spec, payload, request_id, admit):
                return self.accept({'spec': spec, 'research_devices': []}, payload,
                                   request_id, job_id=job_id, admit=admit)
            if recovery['kind'] == 'session':
                return recover_session(self, recovery['source_job_id'], request_id, submit=submit)
            if recovery['kind'] == 'deployment':
                return self.deployments.recover(recovery['source_job_id'], recovery['body'], request_id, submit=submit)
            raise ValueError('unsupported recovery kind')
        spec, research_devices = request["spec"], request["research_devices"]
        policy = require_policy(spec)
        binname, argv = spec.get("bin"), spec.get("argv") or []
        if binname not in self.bins and binname not in {"dataset_compact", "dataset_storage", "job_offload", "phone_tethering"}:
            raise ValueError(f"bin 只能是 {sorted(self.bins)}")
        if binname == "dataset_storage" and not internal:
            raise ValueError("dataset_storage jobs must be submitted through /results/<id>/storage/{sync,move,delete}")
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            raise ValueError("argv 必须是字符串数组")
        if spec.get("label") is not None and not isinstance(spec["label"], str):
            raise ValueError("label 必须是字符串")
        if (binname == "experiment") != ("experiment" in spec):
            raise ValueError("bin experiment and the experiment field go together")
        experiment = job_experiment.validate(spec) if binname == "experiment" else None
        gray_layer = (
            gray_layers.validate_frozen_spec(spec["gray_layer"], binname=binname, argv=argv)
            if "gray_layer" in spec
            else None
        )
        asset_refs = spec.get("asset_refs")
        if asset_refs is not None:
            import re as _re
            if (not isinstance(asset_refs, list) or len(asset_refs) > 256
                    or any(not isinstance(r, str) or not _re.fullmatch(r"[0-9a-f]{64}", r) for r in asset_refs)):
                raise ValueError("asset_refs must be a list of up to 256 sha256 hex strings")
            asset_refs = sorted(set(asset_refs))
        capture_mode = spec.get("capture_mode")
        if capture_mode is not None:
            if not isinstance(capture_mode, str) or capture_mode not in {"auto", "human_only"}:
                raise ValueError("capture_mode must be 'auto' or 'human_only'")
            if capture_mode == "human_only":
                skills_gates.validate_human_only_command(binname, argv)
        skill_tags = spec.get("skill_tags")
        if skill_tags is not None:
            if (not isinstance(skill_tags, list) or len(skill_tags) > 32
                    or any(not isinstance(t, str) or not skills_gates.SKILL_TAG_RE.fullmatch(t) for t in skill_tags)):
                raise ValueError("skill_tags must be a list of up to 32 valid tag strings")
            skill_tags = sorted(set(skill_tags))
        actor_id, research_id, direction_id = (spec.get(key) for key in ("actor_id", "research_id", "direction_id"))
        external_lock = binname in {"adb", "fetch_apk"}
        if external_lock and spec.get("exe"):
            raise ValueError("adb/fetch_apk 不支持 exe 替换；lease helper 请走 phonefarm 路线并自行持有 lease")
        if binname == "fetch_apk" and (len(argv) != 4 or any(a.startswith("--cache-root") for a in argv)):
            raise ValueError("fetch_apk requires source, byte size, explicit serial and sha256; cache root is node-owned")
        if binname == "dataset_compact":
            if spec.get("exe"):
                raise ValueError("dataset_compact does not support exe replacement")
            dataset_compact.validate_compact_argv(argv)
        if binname == "dataset_storage":
            if spec.get("exe"):
                raise ValueError("dataset_storage does not support exe replacement")
            dataset_storage.validate_storage_argv(argv)
        if binname == "job_offload":
            if spec.get("exe"):
                raise ValueError("job_offload does not support exe replacement")
            job_discard.validate_offload_argv(argv)
        if binname == "phone_tethering":
            if spec.get("exe"):
                raise ValueError("phone_tethering does not support exe replacement")
            phone_tethering.validate_tethering_argv(argv)
            if device_access(spec) != "write":
                raise ValueError("phone_tethering requires device_access=write")
        access = device_access(spec)
        if access not in {"none", "write", "recovery"}:
            raise ValueError("device_access must be none, write or recovery")
        time_budget = _job_time_budget(spec)
        disk_guard = _job_disk_guard(spec)
        host_slots = _job_host_slots(spec)
        priority = job_priority(spec)
        recovery_for = spec.get("recovery_for")
        device_binding = validate_device_job(spec, typed_recovery=access == "recovery" and "device_binding" in spec)
        if (self.require_device_binding and not device_binding
                and access == "write"):
            raise ValueError(
                "this node requires device_binding for device-access jobs; resolve one via devices-resolve")
        legacy_device_bin = binname in {"phonefarm", "game_opt_loop", "adb", "fetch_apk"}
        research_serial = (research_devices[0] if len(research_devices) == 1 and access == "write"
                           and not device_binding and "resources" not in spec and not serial_from_argv(argv) and recovery_for is None else None)
        resources = spec.get("resources", ["device:" + research_serial] if research_serial else
                             [] if device_binding or access == "none" else ["legacy-device"] if legacy_device_bin else [])
        candidates = [value[len("device:"):] for value in resources if isinstance(value, str) and value.startswith("device:")]
        scope_serial = serial_from_argv(argv) or research_serial or (candidates[0] if len(candidates) == 1 else None)
        registry = self.device_scopes.registry() if candidates or access == "write" and scope_serial else {}
        canonical = canonical_resources(["device:" + candidate for candidate in candidates], registry=registry)
        if scope_serial is None and len(canonical) == 1:
            scope_serial = canonical[0][len("device:"):]
        if (access == "write" and not device_binding and recovery_for is None and scope_serial
                and not (binname == "phonefarm" and argv[:1] == ["game-deploy"])):
            device_binding = self.device_scopes.registered(scope_serial, registry)
        typed_parent = False
        if access == "recovery":
            self.path(recovery_for)
            parent = self.dispatch.queue.get(recovery_for)
            if not parent:
                raise KeyError(recovery_for)
            parent_binding = parent["spec"].get("device_binding")
            typed_parent = _is_typed_bound_job(parent["spec"]) or self._recovery_has_typed_parent(parent["spec"])
            if (typed_parent or device_binding is not None) and not same_binding(parent_binding, device_binding):
                raise ValueError("recovery must inherit the original device binding")
            device_binding = parent_binding
            resources = parent["resources"]
        elif recovery_for is not None:
            raise ValueError("recovery_for requires device_access=recovery")
        if not isinstance(resources, list) or len(resources) > 32 or any(
                not isinstance(r, str) or not r or len(r) > 160 or any(ord(c) < 32 for c in r) for r in resources):
            raise ValueError("resources must be at most 32 nonempty resource names")
        resources = canonical_resources(resources, device_binding, registry)
        if len(resources) > 32:
            raise ValueError("resources including the required device reservation must fit within 32 names")
        inputs = (job_inputs.validate(spec["inputs"], request.get("center_id", self.node_id))
                  if "inputs" in spec else None)
        spec = {"bin": binname, "argv": argv, "label": spec.get("label"),
                **({"actor_id": actor_id} if actor_id else {}),
                **({"research_id": research_id} if research_id is not None else {}),
                **({"direction_id": direction_id} if direction_id is not None else {}),
                **({"experiment": experiment} if experiment else {}),
                **({"gray_layer": gray_layer} if gray_layer else {}),
                **({"asset_refs": asset_refs} if asset_refs else {}), "resources": sorted(set(resources)),
                **({"capture_mode": capture_mode} if capture_mode is not None else {}),
                **({"skill_tags": skill_tags} if skill_tags else {}),
                **({"inputs": inputs} if inputs is not None else {}),
                **({"execution_policy": policy} if "execution_policy" in spec else {}),
                **({"time_budget": time_budget} if time_budget is not None else {}),
                **({"disk_guard": disk_guard} if disk_guard is not None else {}),
                **({"host_slots": host_slots} if host_slots is not None else {}),
                **({"priority": priority} if "priority" in spec else {}),
                **({"device_access": access} if "device_access" in spec else {}),
                **({"recovery_for": recovery_for} if recovery_for else {}),
                **({"device_binding": device_binding} if device_binding else {}),
                **({"exe": spec["exe"]} if spec.get("exe") else {})}
        if device_binding and access == "recovery" and (_is_typed_bound_job(spec) or typed_parent):
            self.validate_bound_recovery(spec)
        original_admit = admit
        def admit():
            # submit() calls this only for a new request while holding intake.
            self.programs.require_session(spec)
            if device_binding and access == "write" and spec["argv"][:1] == ["game-deploy"]:
                self.deployments.require_device_binding()
            if original_admit is not None:
                original_admit()
        return self.dispatch.submit(spec, body, request_id, job_id=job_id, admit=admit)

    def _prepare(self, row, body):
        spec, jid = row["spec"], row["job_id"]
        binname, argv = spec["bin"], spec["argv"]
        external_lock = binname in {"adb", "fetch_apk"}
        owner = f"job-{jid}"
        # devlock management commands retain their explicit cross-request labels.
        effective_argv = _job_lock_args(argv, owner) if binname in {"phonefarm", "game_opt_loop"} else argv
        jin, jout = self.path(jid, "in"), self.path(jid, "out")
        self._read_root.mkdir(jid)
        self._read_root.mkdir(jid + "/in")
        self._read_root.mkdir(jid + "/out")
        self._write_meta(jid, {**self.dispatch.base_meta(row), "input_preparation_expected": True})
        with self._read_root.create_file(jid + "/log"):
            pass
        job_preparation.prepare(self, jid, body, spec.get("inputs"))
        if binname == 'phonefarm' and argv[:3] == ['game-deploy', '--request', '@in/manifest.json']:
            self.deployments.prepare_assets(jid)
        gray_layer_verified = (
            gray_layers.verify_for_worker(self, jid, spec)
            if spec.get("gray_layer") and self.gray_layers is None
            else None
        )
        gray_layer_path = (gray_layers.prepare_for_job(self, jid, spec["gray_layer"])
                           if spec.get("gray_layer") else None)

        def sub(a):
            a = a.replace("@out", jout)
            if gray_layer_path is not None:
                a = a.replace("@layer", gray_layer_path)
            return re.sub(r"@in/", jin + "/", a)

        exe, cwd = (self.bins[binname] if binname in self.bins
                    else (sys.executable, os.path.dirname(os.path.abspath(__file__))))
        # A call naming one phone holds that phone's lane only; the whole farm is for calls naming none.
        if binname == "adb":
            lock_serial, adb_command = _adb_call(argv)
            pulling = adb_command == "pull"
        else:
            lock_serial, pulling = argv[2] if binname == "fetch_apk" else None, False
        if pulling or spec.get("inputs", {}).get("cwd") == "input":
            # Preserve a configured relative executable when changing its cwd.
            if not os.path.isabs(exe) and os.sep in exe:
                exe = os.path.abspath(os.path.join(cwd, exe))
            cwd = jout if pulling else jin
        if spec.get("exe"):  # 用上传的可执行替换（测未合并分支）；只能指向本任务的 in 目录
            exe = os.path.realpath(sub(spec["exe"]))
            if not exe.startswith(os.path.realpath(jin) + "/") or not os.path.isfile(exe):
                raise ValueError("exe 只能是本任务上传的文件 @in/...")
            os.chmod(exe, 0o755)
        command = [exe] + [sub(a) for a in effective_argv]
        if self.connection and binname == 'phonefarm' and argv[:3] == ['game-deploy', '--request', '@in/manifest.json']:
            command[command.index('--request') + 1] = self.path(jid, 'in', 'execution-manifest.json')
        if binname == "experiment":  # the code is the pinned commit, unpacked under in/
            checkout = os.path.join(jin, job_experiment.CHECKOUT)
            if self.connection:
                job_experiment.materialize_from_center(self, jid, spec["experiment"]["commit"], checkout)
            else:
                job_experiment.materialize(self.experiment_mirror, self.experiment_url, spec["experiment"]["commit"], checkout)
            command, cwd = job_experiment.command(checkout, [argv[0]] + [sub(a) for a in argv[1:]]), checkout
        if binding_argument(spec) and "device_binding" in spec and spec.get("device_access") != "recovery":
            # Binding is opaque JSON, not an @in/@out template. Check serial
            # after ordinary argument expansion before adding the owned flag.
            validate_device_job({**spec, "argv": command[1:]})
            command += ["--device-binding", json.dumps(spec["device_binding"], separators=(",", ":"))]
        if binname == "fetch_apk":
            command = [exe, "--cache-root", os.path.join(self.data_root, "_games", "cache")] + command[1:]
        if binname == "dataset_compact":
            checkout = os.path.join(jin, job_experiment.CHECKOUT)
            commit = dataset_compact.extract_experiment_commit(argv)
            job_experiment.materialize(self.experiment_mirror, self.experiment_url, commit, checkout)
            command = [exe, os.path.join(os.path.dirname(os.path.realpath(__file__)), "dataset_compact.py")] + command[1:]
        if binname == "dataset_storage":
            command = [exe, os.path.join(os.path.dirname(os.path.realpath(__file__)), "dataset_storage.py")] + command[1:]
        if binname == "job_offload":
            command = [exe, os.path.join(os.path.dirname(os.path.realpath(__file__)), "job_discard.py")] + command[1:]
        if binname == "phone_tethering":
            tether_svc = getattr(self, "tethering", None)
            adb_path = (tether_svc.adb_bin() if tether_svc is not None
                        else (self.bins["adb"][0] if "adb" in self.bins else "")) or ""
            gnir_path = (tether_svc.gnirehtet_bin() if tether_svc is not None
                         else phone_tethering._default_gnirehtet_bin(self.gnirehtet_bin)) or ""
            service_name = (tether_svc.service_name if tether_svc is not None
                            else self.gnirehtet_service or phone_tethering.DEFAULT_SERVICE)
            port = str(tether_svc.port if tether_svc is not None
                       else self.gnirehtet_port or phone_tethering.DEFAULT_PORT)
            pf_exe, pf_cwd = self.bins["phonefarm"] if "phonefarm" in self.bins else ("", "")
            devlock_exe = (self.bins["devlock"][0]
                           if "devlock" in self.bins and os.path.isfile(self.bins["devlock"][0]) else "")
            command = [
                exe,
                os.path.join(os.path.dirname(os.path.realpath(__file__)), "phone_tethering.py"),
                *command[1:],
                "--data-root", self.data_root,
                "--node-id", self.node_id,
                "--service", service_name,
                "--port", port,
                *(["--adb", adb_path] if adb_path else []),
                *(["--gnirehtet-bin", gnir_path] if gnir_path else []),
                *(["--phonefarm", pf_exe, "--phonefarm-cwd", pf_cwd] if pf_exe else []),
                *(["--devlock", devlock_exe, "--owner", owner] if devlock_exe else []),
            ]
        if binname == "adb" and not spec.get("exe"):
            # The job's own adb call is recorded like any adb its scripts run (job_dispatch.record_adb): the recorder
            # runs this same adb with the same arguments, input and output, and returns its exit status.
            command = ["/usr/bin/env", "PF_REAL_ADB=" + command[0], os.path.join(ADB_RECORDER, "adb"), *command[1:]]
        if external_lock:
            command = [self.bins["devlock"][0], "run", owner, *(["--serial", lock_serial] if lock_serial else []),
                       "--"] + command
        self._read_root.write_json(jid + "/prepared.json", {
            "command": command, "cwd": cwd,
            **({"gray_layer_path": gray_layer_path} if gray_layer_path else {}),
            **({"gray_layer_verified": gray_layer_verified} if gray_layer_verified else {}),
        })
        meta = self._read_meta(jid)
        meta["phase"] = "queued"
        self._write_meta(jid, meta)
        self._read_root.sync_tree(jid + "/in")
        self._read_root.sync(jid + "/log", directory=False)
        self._read_root.sync(jid + "/out", directory=True)
        self._read_root.sync(jid, directory=True)
        self._read_root.sync("", directory=True)

    def validate_prepared_scope(self, row, prepared):
        spec, jid = row["spec"], row["job_id"]
        if "device_binding" not in spec or spec["bin"] != "phonefarm":
            return
        exe, cwd = self.bins["phonefarm"]
        if spec.get("inputs", {}).get("cwd") == "input":
            if not os.path.isabs(exe) and os.sep in exe:
                exe = os.path.abspath(os.path.join(cwd, exe))
            cwd = self.path(jid, "in")
        argv = [re.sub(r"@in/", self.path(jid, "in") + "/", arg.replace("@out", self.path(jid, "out")))
                for arg in _job_lock_args(spec["argv"], f"job-{jid}")]
        if self.connection and spec['argv'][:3] == ['game-deploy', '--request', '@in/manifest.json']:
            argv[argv.index('--request') + 1] = self.path(jid, 'in', 'execution-manifest.json')
        if spec.get("device_access") == "recovery":
            if _is_typed_bound_job(spec) or self._recovery_has_typed_parent(spec):
                try:
                    self.validate_bound_recovery(spec)
                except DeploymentError as error:
                    raise ValueError(str(error)) from error
        elif binding_argument(spec):
            argv += ["--device-binding", json.dumps(spec["device_binding"], separators=(",", ":"))]
        if prepared["command"] != [exe, *argv] or prepared["cwd"] != cwd:
            raise ValueError("prepared scoped command differs from its frozen job binding")

    def _recovery_has_typed_parent(self, spec):
        seen = set()
        current = spec.get("recovery_for") if isinstance(spec, dict) else None
        while isinstance(current, str) and current and current not in seen:
            seen.add(current)
            row = self.dispatch.queue.get(current)
            if not row:
                return False
            parent_spec = row.get("spec") or {}
            if _is_typed_bound_job(parent_spec):
                return True
            current = parent_spec.get("recovery_for")
        return False

    def validate_bound_recovery(self, spec):
        if spec["argv"][:2] == ["game-deploy", "recover"]:
            self.deployments.validate_recovery_spec(spec)
        else:
            from node_session import validate_recovery_spec
            validate_recovery_spec(self, spec)

    def _attach_discard(self, jid, meta):
        discard_svc = getattr(self, "job_discard", None)
        if discard_svc is not None and isinstance(meta, dict):
            rec = discard_svc.latest_discard(jid)
            if rec is not None:
                meta["output_discard"] = rec
            offload = discard_svc.latest_offload(jid)
            if offload is not None:
                meta["output_offload"] = offload
        return meta

    def status(self, jid):
        return self._status(jid, self.dispatch.queue.get(jid), self.center.targets.get(jid))

    def _status(self, jid, row, target, *, rows=None, nodes=None):
        if target and target['execution_node_id'] != self.node_id:
            return self._attach_discard(jid, self.center.status(jid, record=target, nodes=nodes))
        reason = (row or {}).get("state_reason") or {}
        if reason.get("kind") == "manual_unknown":
            # Releasing the reservation cannot seal output from an unobserved launch.
            meta = self._read_meta(jid)
            meta.update(state="unknown", phase="interrupted", outcome="unknown", lost=True)
            meta["execution"]["worker_alive"] = False
            meta["controls"] = {"cancel_supported": False, "force_supported": False,
                                "reason": "execution is unknown and its reservation was manually released"}
            meta["recovery"] = {"status": "required", "reason": "launch completion was not observed"}
        elif reason.get("kind") == "cancelled_before_launch":
            meta = self.dispatch.unstarted_meta(row, {"outcome": "cancelled", "at": reason["at"],
                                                     "note": "cancelled before execution"})
        elif reason.get("kind") == "durability":
            if reason.get("unstarted"):
                meta = self.dispatch.unstarted_meta(row, reason["unstarted"])
            else:
                try:
                    meta = self._execution_status(jid, worker_alive=False if row["state"] == "done" else None)
                except (OSError, ValueError):
                    meta = self.dispatch.base_meta(row)
                    saved = row.get("status_projection") or {}
                    meta.update(state="running" if row["state"] == "claimed" else "finished",
                                phase=saved.get("phase") or "interrupted", outcome=saved.get("outcome"),
                                exit=saved.get("exit"), lost=saved.get("lost"),
                                recovery={"status": "required", "reason": "execution record is unavailable"})
                    meta["execution"]["worker_alive"] = row["state"] == "claimed"
            meta["storage_error"] = reason
        elif row and row["state"] in {"preparing", "queued"}:
            meta = self.dispatch.base_meta(row)
            # Projection only: worker launch still requires the persisted running/preparing record.
            meta["state"] = row["state"]
            meta["phase"] = row["state"]
            meta["paused"] = bool(row["paused"])
            meta["controls"] = {"cancel_supported": True, "force_supported": False,
                                "pause_supported": row["state"] == "queued" and not row["paused"],
                                "resume_supported": bool(row["paused"]), "reason": None}
        else:
            raw = self._read_meta(jid) if row and row["state"] == "done" else None
            if raw and raw.get("phase") in {"preparing", "queued"}:
                # Cancellation won the DB transaction before launch. An intake
                # crash may leave its last metadata write behind the done row.
                meta = raw
                meta.update(state="finished", phase="finished", outcome="cancelled", exit=None,
                            recovery={"status": "not_needed", "reason": "cancelled before execution"})
                meta["execution"]["worker_alive"] = False
                request = job_runtime.read_cancel(self._read_root, jid)
                if request:
                    meta["cancel"] = {**request, "status": "not_applied", "signals": []}
                meta["controls"] = {"cancel_supported": False, "force_supported": False, "reason": "job is terminal"}
            else:
                # done was committed after worker release. The finalizer may
                # still hold runner.lock briefly; it is not a live worker.
                meta = self._execution_status(jid, worker_alive=False if row and row["state"] == "done" else None)
        if row and row["state"] == "claimed" and meta.get("state") == "finished":
            meta.update(state="running", phase="finalizing")
            meta["controls"] = {"cancel_supported": False, "force_supported": False,
                                "reason": "waiting for worker release and result storage commit"}
        meta["input_preparation"] = job_preparation.record(self._read_root, jid, expected=meta.get("input_preparation_expected", False))
        meta["execution_node_id"] = self.node_id
        if target and target.get("device_selection"):
            meta["device_selection"] = target["device_selection"]
        if meta.get("phase") == "preparing" or (row and row["state"] == "preparing"):
            try:
                prog = self._read_root.read_json(jid + "/prepare-progress.json")
                if isinstance(prog, dict):
                    meta["prepare_progress"] = prog
            except (FileNotFoundError, ValueError, OSError):
                pass
        return self._attach_discard(jid, self.dispatch.attach(meta, row, rows))

    def _execution_status(self, jid, worker_alive=None):
        meta = self._read_meta(jid)
        if not isinstance(meta, dict) or meta.get("id") != jid:
            raise ValueError("invalid job metadata")
        if (meta.get("execution") or {}).get("kind") == "supervised-v1":
            return self._supervised_status(jid, meta, worker_alive=worker_alive)
        if "exit" not in meta:
            try:   # 重启前起的任务：从 exitcode 文件拿真实退出码
                with self._read_root.open_file(jid + "/exitcode") as f:
                    rc = int(f.read(128).strip())
                    ended = os.fstat(f.fileno()).st_mtime
                meta.update(exit=rc, ended=ended, adopted=True)
            except (FileNotFoundError, ValueError):
                pass
        if "exit" not in meta and not _pid_alive(meta.get("pid")):
            # 节点服务重启前起的任务：进程已经结束，但新进程不是它的父进程，拿不到真实退出码。
            # 记 -1 并标注，免得客户端（pf-node wait/follow）永远等 "running"。
            meta.update(exit=-1, ended=time.time(), lost=True,
                        note="节点服务重启过，这个任务的真实退出码丢了；看日志和输出目录判断结果")
        meta["state"] = "finished" if "exit" in meta else "running"
        meta["controls"] = {"cancel_supported": False, "force_supported": False,
                            "reason": "legacy job has no verifiable worker ownership"}
        return meta

    def _supervised_status(self, jid, meta, worker_alive=None):
        alive = job_runtime.runner_alive(self._read_root, jid) if worker_alive is None else worker_alive
        if not alive:
            # A worker may have finished after our first metadata read.
            meta = self._read_meta(jid)
        terminal = meta.get("phase") in {"finished", "interrupted"}
        starting = (meta.get("phase") in {"preparing", "queued"} or
                    meta.get("phase") == "starting" and time.time() < meta["execution"].get("launch_deadline", 0))
        if not terminal and not alive and not starting:
            meta.update(phase="interrupted", outcome="interrupted", exit=-1, lost=True,
                        note="worker ownership lost; child termination and device recovery are unknown",
                        recovery={"status": "required", "reason": "worker disappeared without a terminal receipt"})
            terminal = True
        meta["state"] = "finished" if terminal else "running"
        meta["execution"]["worker_alive"] = alive
        if terminal and (meta["execution"].get("program_identity") or {}).get("state") == "pending":
            # A lost worker cannot finish its diagnostic record. Preserve raw
            # evidence and never fill it by probing today's configured program.
            meta["execution"]["program_identity"] = {
                "state": "unknown", "source": "program_self_report", "record": None,
                "reason": "worker ended before recording a program runtime identity"}
        reconciliation = meta["execution"].get("reconciliation")
        if not alive and reconciliation and reconciliation.get("state") in {"requested", "running"}:
            meta["execution"]["reconciliation"] = {
                **reconciliation, "state": "unknown", "error": "reconciliation helper exited without a terminal receipt"}
        request = job_runtime.read_cancel(self._read_root, jid)
        if request:
            receipt = meta.get("cancel") or {}
            meta["cancel"] = {**request, **receipt, "mode": request["mode"],
                              "requested_at": request["requested_at"]}
            if not receipt.get("status"):
                meta["cancel"]["status"] = "not_applied" if terminal else "requested"
            meta["cancel"].setdefault("signals", [])
            if not terminal:
                meta["phase"] = "cancelling"
        supported = not terminal and (alive or starting)
        meta["controls"] = {"cancel_supported": supported, "force_supported": supported,
                            "reason": None if supported else ("worker ownership lost" if meta.get("lost") else "job is terminal")}
        return meta

    def log_from(self, jid, offset, limit=4 << 20):
        if not 0 <= offset <= (1 << 63) - 1 or not 1 <= limit <= (4 << 20):
            raise ValueError("offset must be nonnegative; limit must be between 1 and 4194304")
        remote_job = self.center.remote(jid)
        if remote_job and (remote_job.get("artifacts_sync") or {}).get("status") != "complete":
            if (remote_job.get("artifacts_sync") or {}).get("final"):
                raise DirectoryError(409, remote_job["artifacts_sync"]["error"])
            try:
                response = self.center.rpc(remote_job, "GET", "/jobs/" + jid + "/log?" + urlencode({
                    "offset": offset, "limit": limit}), max_bytes=limit)
            except ConnectionError as error:
                raise DirectoryError(503, "execution node is unavailable") from error
            if response["status"] != 200:
                raise DirectoryError(response["status"], "execution log could not be read")
            return response["body"]
        self.path(jid)
        try:
            with self._read_root.open_file(jid + "/log") as f:
                f.seek(offset)
                return f.read(limit)
        except FileNotFoundError:
            self.center.artifacts.require_job(jid)
            raise DirectoryError(409, "execution has no log") from None

    def out_blob(self, jid, rel=None, *, stream_tar=False, hash_tar=False):
        """Return a context-managed file or directory archive and its metadata.

        Every component is opened relative to the pinned jobs root. Directory
        exports use a seekable tar layout or the legacy gzip cache.
        """
        import stat
        self.path(jid)
        rel = relative_path(rel or "")
        if self.center.remote(jid):
            try:
                self.center.artifacts.ensure_output(jid, rel)
            except FileNotFoundError:
                raise
            except OSError as error:
                raise DirectoryError(507 if error.errno in {errno.ENOSPC, errno.EDQUOT} else 503,
                                     'artifact collection failed: ' + str(error)) from error
        target = jid + "/out" + ("/" + rel if rel else "")
        cache_gen = self.export_cache.invalidation_token(jid)
        fd = self._read_root.open_fd(target)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            f = os.fdopen(fd, "rb")
            try:
                info = describe_file(f, self._sha_cache, self._out_guard)
                return f, {"kind": "file", "path": os.path.normpath(rel), **info}
            except BaseException:
                f.close()
                raise
        if stream_tar:
            try:
                archive = DirectoryTar(fd)
                return archive, archive.metadata(rel, self._sha_cache, self._out_guard, hash_tar)
            except BaseException:
                os.close(fd)
                raise
        phase, replaced = "inspect", False
        destination_fd = None

        def storage_error(error, failed_phase, original=None):
            space = failed_phase != "cleanup" and error.errno in {errno.ENOSPC, errno.EDQUOT}
            details = {"phase": failed_phase, "cache_replaced": replaced, "errno": error.errno}
            if original is not None and isinstance(original, ExportError):
                details["original_code"] = original.code
            return ExportError(507 if space else 503,
                               "export_write_space_failed" if space else "export_storage_unavailable",
                               "directory export temporary cleanup failed" if failed_phase == "cleanup"
                               else "directory export storage operation failed", details)

        def cached(signature):
            try:
                old = cache_store.read_json(cache + ".json")
                if old.get("sig") != signature or (binding is not None and old.get("binding") != binding):
                    return None
                f = cache_store.open_file(cache)
                try:
                    info = describe_file(f, self._sha_cache, self._out_guard)
                    if info["size"] == old.get("size") and info["sha256"] == old.get("info", {}).get("sha256"):
                        self.export_cache.touch(jid, os.path.basename(cache))
                        return f, {"kind": "tar.gz", "path": os.path.normpath(rel or "."), **info}
                except BaseException:
                    f.close()
                    raise
                f.close()
            except ExportError:
                raise
            except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
                # A missing or invalid cache may be regenerated; an I/O failure
                # is reported instead of silently starting another write.
                pass
            return None

        try:
            signature = directory_signature(fd, limits=EXPORT_LIMITS)
            phase = "cache_location"
            cache_store, prefix, binding = self.export_cache.target(jid)
            if binding is not None:
                binding = {**binding, "path": rel}
            cache = prefix + "/.outcache-" + hashlib.sha1(rel.encode()).hexdigest()[:10] + ".tar.gz"
            phase = "cache_lookup"
            hit = cached(signature)
            if hit is not None:
                if self.export_cache.eviction_pending():
                    try:
                        self.export_cache.evict_if_needed(keep=(jid, os.path.basename(cache)))
                    except Exception:  # noqa: BLE001
                        pass
                return hit
            phase = "lock"
            lock_acquired = False
            published_inodes = None
            evict_keep = None
            run_evict = False
            unlinked_self = False

            def _on_pending_clear(_df, _db):
                nonlocal unlinked_self, published_inodes, evict_keep
                unlinked_self = True
                published_inodes = None
                evict_keep = None

            try:
                with self.export_cache.lock_job(jid, on_clear=_on_pending_clear):
                    lock_acquired = True
                    destination_fd = cache_store.open_fd(prefix, directory=True)
                    phase = "cache_lookup"
                    hit = cached(signature)
                    if hit is not None:
                        f, info = hit
                    else:
                        temporary = cache + "." + uuid.uuid4().hex + ".tmp"
                        phase = "create"
                        f = cache_store.create_file(temporary)
                        failure = None
                        try:
                            phase = "archive"
                            archived_signature = archive_directory(fd, f, limits=EXPORT_LIMITS, space_fd=destination_fd)
                            if archived_signature != signature:
                                raise ArtifactChanged("artifact directory changed before archiving; retry")
                            archive_size = os.fstat(f.fileno()).st_size
                            oversized_for_cap = (
                                self.export_cache.max_bytes is not None
                                and archive_size > self.export_cache.max_bytes
                            )
                            if self.export_cache.invalidation_token(jid) != cache_gen or oversized_for_cap:
                                # Source outputs were purged/discarded while archiving, or this archive by itself
                                # exceeds max_bytes: unlink temporary BEFORE describe_file so st_ctime_ns is final
                                # for ensure_unchanged(), and deliver the open FD without publishing or evicting hot caches.
                                phase = "cleanup"
                                try:
                                    cache_store.unlink(temporary)
                                except FileNotFoundError:
                                    pass
                                phase = "describe"
                                info = {"kind": "tar.gz", "path": os.path.normpath(rel or "."),
                                        **describe_file(f, self._sha_cache, self._out_guard)}
                                if oversized_for_cap:
                                    run_evict = True
                            else:
                                phase = "publish_archive"
                                replaced = None
                                cache_store.replace(temporary, cache)
                                replaced = True
                                run_evict = True
                                archive_ino = os.fstat(f.fileno()).st_ino
                                # Rename changes the file stamp: keep the original single
                                # content hash after publication, then publish its metadata.
                                phase = "describe"
                                info = {"kind": "tar.gz", "path": os.path.normpath(rel or "."),
                                        **describe_file(f, self._sha_cache, self._out_guard)}
                                phase = "publish_metadata"
                                cache_store.write_json(cache + ".json", {"sig": signature, "size": info["size"], "info": info,
                                                                       **({"binding": binding} if binding is not None else {})})
                                meta_ino = None
                                try:
                                    meta_ino = os.stat(os.path.basename(cache) + ".json", dir_fd=destination_fd,
                                                       follow_symlinks=False).st_ino
                                except OSError:
                                    pass
                                if self.export_cache.invalidation_token(jid) != cache_gen:
                                    self.export_cache._unlink_published_inodes_fd(
                                        destination_fd, jid, os.path.basename(cache), archive_ino, meta_ino
                                    )
                                    unlinked_self = True
                                else:
                                    published_inodes = (os.path.basename(cache), archive_ino, meta_ino)
                                    evict_keep = (jid, os.path.basename(cache))
                                    # Record LRU access before releasing export_lock so concurrent eviction cannot unlink this entry.
                                    self.export_cache.touch(jid, os.path.basename(cache))
                        except BaseException as error:
                            failure = error
                        finally:
                            try:
                                cache_store.unlink(temporary)
                            except FileNotFoundError:
                                pass
                            except OSError as error:
                                failure = storage_error(error, "cleanup", failure)
                            if failure is not None:
                                try:
                                    f.close()
                                except OSError as error:
                                    if isinstance(failure, ExportError):
                                        failure = ExportError(failure.status, failure.code, str(failure),
                                                              {**failure.details, "close_errno": error.errno})
                                    else:
                                        failure = storage_error(error, "close", failure)
                        if failure is not None:
                            raise failure
            finally:
                if lock_acquired:
                    if published_inodes is not None and self.export_cache.invalidation_token(jid) != cache_gen:
                        self.export_cache.unlink_if_unchanged(jid, *published_inodes)
                        unlinked_self = True
                        evict_keep = None
                    if evict_keep is not None:
                        try:
                            ev_res = self.export_cache.evict_if_needed(keep=evict_keep)
                            if ev_res.get("evicted_keep"):
                                unlinked_self = True
                        except Exception:  # noqa: BLE001
                            pass
                    elif run_evict or self.export_cache.eviction_pending():
                        try:
                            self.export_cache.evict_if_needed()
                        except Exception:  # noqa: BLE001
                            pass
            if unlinked_self:
                # Unlinking our own cache entry bumps st_ctime_ns; refresh artifact_stamp on the open FD
                # (verifying content is unchanged) so HTTP ensure_unchanged() passes cleanly.
                try:
                    refreshed = describe_file(f, self._sha_cache, self._out_guard)
                    if refreshed["size"] != info["size"] or refreshed["sha256"] != info["sha256"]:
                        raise ArtifactChanged("export cache changed while unlinking; retry")
                except BaseException:
                    f.close()
                    raise
            return f, info
        except OSError as error:
            raise storage_error(error, phase) from error
        finally:
            if destination_fd is not None:
                os.close(destination_fd)
            os.close(fd)

    def cancel(self, jid, force=False):
        if not isinstance(force, bool):
            raise ValueError("force must be a boolean")
        if self.center.remote(jid):
            return self.center.cancel(jid, force)
        row = self.dispatch.queue.get(jid)
        if row and self.dispatch.queue.cancel_pending(jid):
            self.dispatch.finish_unstarted(row, "cancelled", "cancelled before execution")
            return {"accepted": True, "job": self.status(jid)}
        meta = self.status(jid)
        if not meta["controls"]["cancel_supported"]:
            return {"accepted": False, "job": meta, "reason": meta["controls"]["reason"],
                    "error": meta["controls"]["reason"]}
        job_runtime.request_cancel(self._read_root, jid, force=force)
        self.dispatch.start()
        return {"accepted": True, "job": self.status(jid)}

    def session(self, jid, *, request_id=None, action=None):
        if self.center.remote(jid):
            suffix = '/session' + ('/actions/' + quote(request_id, safe='') if request_id else '')
            return self.center.operation(jid, 'POST' if action else 'GET',
                '/session/actions' if action else suffix, action)
        return session_call(self, jid, request_id=request_id, action=action)

    def recover_session(self, jid, request_id):
        if self.center.remote(jid):
            return self.center.recover(jid, 'session', {}, request_id)
        return recover_session(self, jid, request_id)

    def _check_recovery_children(self, jid):
        children = [r["job_id"] for r in self.dispatch.queue.rows(("preparing", "queued", "claimed", "blocked"))
                    if r["spec"].get("recovery_for") == jid]
        if children:
            raise RequestConflict("recovery jobs must finish and release any blocked reservations first: " + ", ".join(children))

    def host_execution_problem(self, jid, meta):
        """Read existing owned-scope completion facts, never infer from a PID."""
        execution = meta.get("execution") or {}
        if (meta.get("state") != "finished" or execution.get("kind") != "supervised-v1"
                or execution.get("worker_alive") is not False):
            return "source worker completion is unconfirmed; reconcile its execution domain first"
        row = self.dispatch.queue.get(jid)
        contained = ((row or {}).get("spec", {}).get("execution_policy") == "contained"
                     or meta.get("execution_policy") == "contained"
                     or (execution.get("process_management") or {}).get("policy") == "contained")
        if contained:
            return self.host_completion_problem(jid, meta)
        group_status = (execution.get("owned_process_group") or {}).get("status")
        not_started = (execution.get("child_pid") is None and group_status == "not_started"
                       and (meta.get("recovery") or {}).get("status") == "not_needed")
        if meta.get("phase") not in {"finished", "interrupted"} or group_status != "absent" and not not_started:
            return "source original process group completion is unconfirmed"
        return None

    def source_completion_problem(self, jid, meta):
        if meta.get("state") != "finished":
            return "source job has not finished"
        row = self.dispatch.queue.get(jid)
        execution = meta.get("execution") or {}
        contained = ((row or {}).get("spec", {}).get("execution_policy") == "contained"
                     or (execution.get("process_management") or {}).get("policy") == "contained")
        if contained:
            return self.host_completion_problem(jid, meta)
        if row and row["state"] == "done":
            return None
        return self.host_execution_problem(jid, meta)

    def host_completion_problem(self, jid, meta):
        """Qualify contained handback for queue release and session recovery."""
        import stat
        from job_cgroup import completion_problem
        execution = meta.get("execution") or {}
        if execution.get("worker_alive") is not False:
            return "worker completion is unconfirmed"
        problem = completion_problem(meta)
        if problem:
            return problem
        try:
            fd = self._read_root.open_fd(jid + "/out", directory=True)
            try:
                st = os.fstat(fd)
                if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
                    return "output handback to the node's private identity is unconfirmed"
            finally:
                os.close(fd)
        except (OSError, ValueError) as error:
            return "output handback cannot be verified: " + str(error)
        return None

    def reconcile_execution(self, jid, force=False):
        if type(force) is not bool:
            raise ValueError("force must be a boolean")
        if self.worker_entry is None:
            raise RequestConflict("fixed worker reconciliation is not configured on this node")
        self.path(jid)
        with file_lock(self.dispatch.intake_path):
            row = self.dispatch.queue.get(jid)
            status = self.status(jid)
            if not row or row["state"] != "blocked" or status["state"] != "finished":
                raise RequestConflict("execution reconciliation requires a finished job with a blocked reservation")
            execution = status.get("execution") or {}
            if (execution.get("kind") != "supervised-v1" or execution.get("worker_alive") is not False
                    or row["spec"].get("execution_policy") != "contained"
                    and (execution.get("process_management") or {}).get("policy") != "contained"):
                raise RequestConflict("only a contained job without a live worker can be reconciled")
            self._check_recovery_children(jid)
            try:
                proc = job_runtime.launch_reconcile(self._read_root, jid, self.worker_entry, force)
            except ValueError as error:
                raise RequestConflict(str(error)) from None
        def finish():
            proc.wait()
            try:
                with file_lock(self.dispatch.intake_path):
                    self.dispatch.finalize(self.dispatch.queue.get(jid))
                self.dispatch.start()
            except (OSError, ValueError, sqlite3.Error) as error:
                self.dispatch.last_error = f"{type(error).__name__}: {error}"
        threading.Thread(target=finish, daemon=True).start()
        return {"accepted": True, "job": self.status(jid)}

    def reset_queue(self, jid, note):
        """Stop, release and retry saving this task without replaying its command."""
        if not isinstance(note, str) or not note.strip() or len(note) > 2000:
            raise ValueError("reset requires a nonempty review note (at most 2000 characters)")
        if self.center.remote(jid):
            return self.center.reset(jid, note.strip())
        with file_lock(self.dispatch.intake_path):
            row = self.dispatch.queue.get(jid)
            if not row:
                raise KeyError(jid)
            if self.dispatch.queue.cancel_pending(jid):
                self.dispatch.finish_unstarted(row, "cancelled", "reset before execution")
            elif row["state"] == "claimed" and not os.path.exists(self.path(jid, "launch.json")):
                self.dispatch.finish_unstarted(row, "cancelled", "reset before worker launch")
            elif row["state"] != "done" and job_runtime.runner_alive(self._read_root, jid):
                job_runtime.request_cancel(self._read_root, jid)
        # The independent worker applies the same INT/TERM/KILL sequence as cancel.
        # Do not hold intake while it stops: other phones can continue to launch.
        while job_runtime.runner_alive(self._read_root, jid):
            time.sleep(0.05)
        with file_lock(self.dispatch.intake_path):
            row = self.dispatch.queue.get(jid)
            self.dispatch.finalize(row)
            row = self.dispatch.queue.get(jid)
            status = self.status(jid)
            if row["state"] != "done":
                execution = status.get("execution") or {}
                if (row["spec"].get("execution_policy") == "contained"
                        or (execution.get("process_management") or {}).get("policy") == "contained"):
                    problem = self.host_completion_problem(jid, status)
                    if problem:
                        raise RequestConflict(problem)
                group = execution.get("owned_process_group") or {}
                signals = job_runtime.terminate_group(group.get("pgid")) if group.get("status") != "absent" else []
                if signals:
                    execution["owned_process_group"] = job_runtime._group_completion(group.get("pgid"))
                fact = {"at": time.time(), "basis": "administrator_reset", "note": note.strip(),
                        "process_group_signals": signals}
                reason = row.get("state_reason") if (row.get("state_reason") or {}).get("kind") == "durability" else None
                if status.get("state") != "finished":
                    reason = {"kind": "manual_unknown", "message": "reset accepted unknown execution; output is not complete"}
                    status.update(state="unknown", phase="interrupted", outcome="unknown", lost=True)
                self.dispatch.queue.set_state(jid, "done", reason,
                    host_capacity_release=fact, observation=status)
                if signals:
                    try:
                        original = self._read_meta(jid)
                        original.setdefault("execution", {})["owned_process_group"] = execution["owned_process_group"]
                        self._write_meta(jid, original)
                    except (OSError, ValueError) as error:
                        self.dispatch.block_storage(row, "reset-observation", error, status)
        self.dispatch.start()
        status = self.status(jid)
        return {"released": status["queue"]["state"] == "done",
                "storage_committed": "storage_error" not in status, "job": status}

    def kill(self, jid):
        """Compatibility: true means escalation was requested, not completed."""
        return self.cancel(jid, force=True)["accepted"]


# ═════════════ HTTP ═════════════

def request_hostname(value):
    """Lower-case host name of a Host header, without port or IPv6 brackets."""
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else ""
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def legacy_public_host(host, canonical):
    """True when a browser reached a public DNS name other than the canonical one.

    Loopback, IP literals, single-label and .local names (LAN and on-node
    access) are never treated as legacy, so only old public addresses move."""
    if not canonical or not host or host == canonical or host == "localhost" or "." not in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return not host.endswith((".local", ".localhost"))


def browser_page_path(path):
    # Page shells only: the dashboard and the bare root. APIs (including
    # /dash/api/*) keep answering on every address their clients configured.
    return path == "/" or path == "/dash" or path.startswith("/dash/") and not path.startswith("/dash/api/")


def make_handler(mcp, jobs, token, board=None, node=None, fleet=None, remote=None, canonical_host=None):
    canonical_host = request_hostname(canonical_host) or None
    if remote is not None:
        remote.device_scopes, remote.leases = jobs.device_scopes, jobs.leases
    jobs.dispatch.start()
    ro_token = readonly_token(token)
    node = node or NodeRead(jobs, jobs.data_root, os.path.dirname(os.path.abspath(__file__)))
    if not hasattr(jobs, "history"):
        jobs.history = JobHistory(jobs.history_sources, jobs.dir, node.node_id)
    history = jobs.history
    jobs.events = NodeJobEvents(jobs.dispatch.queue, node.node_id, jobs.center.targets)
    device_registry = DeviceRegistry(jobs, node.node_id)
    if not hasattr(jobs, "results"):
        jobs.results = None if jobs.connection else NodeResults(jobs, node.node_id)
    results = jobs.results
    if not hasattr(jobs, "redteam_signoff"):
        jobs.redteam_signoff = None if jobs.connection else redteam_signoff.RedTeamSignoff(jobs, results)
    redteam_signoff_svc = jobs.redteam_signoff
    if not hasattr(jobs, "dataset_compact"):
        jobs.dataset_compact = None if jobs.connection else dataset_compact.DatasetCompact(jobs, results)
    dataset_compact_svc = jobs.dataset_compact
    if not hasattr(jobs, "dataset_storage"):
        jobs.dataset_storage = (None if jobs.connection else
                                dataset_storage.DatasetStorage(jobs, results, config_path=jobs.dataset_storage_config))
    dataset_storage_svc = jobs.dataset_storage
    if not hasattr(jobs, "dataset_specs"):
        jobs.dataset_specs = None if jobs.connection else dataset_specs.DatasetSpecs(jobs, results)
    dataset_specs_svc = jobs.dataset_specs
    if not hasattr(jobs, "skills_gates"):
        jobs.skills_gates = None if jobs.connection else skills_gates.SkillsGatesService(jobs, redteam_signoff_svc)
    skills_gates_svc = jobs.skills_gates
    if not hasattr(jobs, "download_log"):
        jobs.download_log = None if jobs.connection else download_log.DownloadLog(jobs.data_root)
    download_log_svc = jobs.download_log
    if not hasattr(jobs, "job_discard"):
        jobs.job_discard = None if jobs.connection else job_discard.JobDiscard(jobs, results)
    job_discard_svc = jobs.job_discard
    if not hasattr(jobs, "requirements"):
        jobs.requirements = None if jobs.connection else meeting_requirements.MeetingRequirements(jobs, results)
    requirements_svc = jobs.requirements
    if not hasattr(jobs, "tethering"):
        jobs.tethering = None if jobs.connection else phone_tethering.PhoneTethering(
            jobs,
            fleet,
            gnirehtet_bin=jobs.gnirehtet_bin,
            service_name=jobs.gnirehtet_service,
            port=jobs.gnirehtet_port,
        )
    tethering_svc = jobs.tethering
    if not hasattr(jobs, "research"):
        jobs.research = None if jobs.connection else NodeResearch(results, node.node_id)
    research = jobs.research
    if not hasattr(jobs, "directory"):
        jobs.directory = None if jobs.connection else NodeDirectory(jobs.data_root, node.node_id)
    if not hasattr(jobs, "agents"):
        jobs.agents = None if jobs.connection else NodeAgents(jobs.data_root, node.node_id)
    directory = jobs.directory
    if not hasattr(jobs, "games"):
        jobs.games = None if jobs.connection else NodeGames(jobs, node.node_id)
    games = jobs.games
    if not hasattr(jobs, "uploads"):
        jobs.uploads = None if jobs.connection else NodeUploads(jobs, games)
    uploads = jobs.uploads
    exports = CenterExports(jobs) if board and research else None
    if not hasattr(jobs, "deployments"):
        jobs.deployments = NodeDeployments(jobs, games)
    fleet = fleet or getattr(board, "monitor", None) or FleetState(
        jobs.root, None, os.path.join(jobs.data_root, "_dash", "screens"), lease_state=jobs.leases)
    jobs.fleet = fleet
    if not hasattr(jobs, "remote_seen"):
        jobs.remote_seen = fleet_health.RemoteSeenStore(os.path.join(jobs.data_root, "_fleet", "remote_seen.json"))
    from node_remote_center import RemoteCenter
    jobs.remote_center = RemoteCenter(jobs, remote)
    if board is not None and remote is not None and getattr(board, "remote", None) is None:
        if hasattr(board, "set_remote"):
            board.set_remote(remote)
        else:
            board.remote = remote
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_one_request(self):
            self._active_tracked = False
            try:
                super().handle_one_request()
            finally:
                if isinstance(self.rfile, RequestBody):
                    body, self.rfile = self.rfile, self.rfile.stream
                    if body.unread():
                        self.close_connection = True
                if self._active_tracked:
                    self._active_tracked = False
                    end_request = getattr(self.server, "end_request", None)
                    if end_request is not None:
                        end_request()

        def end_headers(self):
            # A connection that ends after this response says so, or the client sends its next request into it. It
            # ends when the request body was not read to its end, or when the route chose to end it.
            unread = isinstance(self.rfile, RequestBody) and self.rfile.unread()
            shutting_down = getattr(self.server, "shutting_down", None)
            if shutting_down is not None and shutting_down.is_set():
                self.close_connection = True
            if ((unread or self.close_connection)
                    and not any(line.lower().startswith(b"connection:") for line in getattr(self, "_headers_buffer", []))):
                self.send_header("Connection", "close")
            super().end_headers()

        def parse_request(self):
            begin_request = getattr(self.server, "begin_request", None)
            if begin_request is not None and not getattr(self, "_active_tracked", False):
                begin_request()
                self._active_tracked = True
            self._target_continue = False
            if not super().parse_request():
                return False
            self.rfile = RequestBody(self.rfile, self.headers)
            if not self._target_guard():
                return False
            if jobs.connection:
                parts = [p for p in urlparse(self.path).path.split('/') if p]
                # Joined computers expose execution and local administration;
                # business and user-facing routes belong to their center.
                roots = {'health', 'whoami', 'doctor', 'node', 'jobs', 'job-sources',
                         'job-events', 'queue', 'requests', 'leases', 'fleet', 'export-caches', 'admin', 'mcp'}
                if not parts or parts[0] not in roots or self.command == 'POST' and parts == ['jobs']:
                    self.close_connection = True
                    self._send(404, {'code': 'not_found', 'error': 'business routes belong to the center'})
                    return False
            if self._target_continue:
                return super().handle_expect_100()
            return True

        def handle_expect_100(self):
            # Do not invite a large request body until its target is checked.
            self._target_continue = True
            return True

        def _target_guard(self):
            # Bind the connection before routing, consuming an upload body or
            # activating observation. Legacy requests without a pin remain
            # readable/executable under their existing authorization contract.
            parsed = urlparse(self.path)
            headers = self.headers.get_all("X-Expected-Node-ID", [])
            query = parse_qs(parsed.query, keep_blank_values=True).get("expected_node_id", [])
            values = headers + query
            if not values:
                return True
            if (len(headers) > 1 or len(query) > 1
                    or any(not re.fullmatch(r"[0-9a-f]{32}", v) for v in values)
                    or len(set(values)) != 1):
                code, error, message = 400, "invalid_target", "expected node must be one consistent 32-character identity"
            else:
                # A page shell must load to explain a changed backend. Its
                # subsequent API/media requests carry the pin and are checked.
                page = parsed.path.rstrip("/") in (dash.TARGET_PAGES | {"/dash/login"})
                if (page and self.command in ("GET", "HEAD") and not headers
                        or parsed.path == "/dash/login" and not headers
                        or values[0] == node.node_id):
                    return True
                code, error, message = 409, "target_mismatch", "connected node differs from the expected target; original request was not routed"
            self.close_connection = True
            self._send(code, {"code": error, "error": message}, extra={"Connection": "close"})
            return False

        def log_message(self, *a):
            pass

        def _restart(self):
            restart_later()

        _COMPRESSIBLE_MIMES = frozenset({
            "application/json",
            "text/html",
            "text/css",
            "text/javascript",
            "application/javascript",
            "image/svg+xml",
            "text/plain",
            "text/markdown",
            "text/csv",
            "application/speculationrules+json",
        })
        _GZIP_MIN_BYTES = 512

        @staticmethod
        def _accepts_gzip(header):
            if not header:
                return False
            for item in header.split(","):
                parts = [p.strip().lower() for p in item.split(";") if p.strip()]
                if not parts or parts[0] not in ("gzip", "x-gzip"):
                    continue
                q = 1.0
                for param in parts[1:]:
                    if param.startswith("q="):
                        try:
                            q = float(param[2:])
                            if not math.isfinite(q) or q < 0.0:
                                q = 0.0
                        except ValueError:
                            q = 0.0
                if q > 0.0:
                    return True
            return False

        @staticmethod
        def _ensure_vary(headers_dict, token):
            key = next((k for k in headers_dict if k.lower() == "vary"), None)
            if key is None:
                headers_dict["Vary"] = token
                return
            val = headers_dict[key]
            existing = val if isinstance(val, list) else [val]
            tokens = [t.strip().lower() for v in existing for t in str(v).split(",") if t.strip()]
            if token.lower() in tokens:
                return
            if isinstance(val, list):
                headers_dict[key] = [*val, token]
            else:
                headers_dict[key] = f"{val}, {token}" if str(val).strip() else token

        @staticmethod
        def _etag_matches(inm, quoted_etag):
            if not inm or not quoted_etag:
                return False
            bare = quoted_etag[2:] if quoted_etag.startswith("W/") else quoted_etag
            weak = f"W/{bare}"
            return any(tok.strip() in (bare, weak, "*") for tok in inm.split(","))

        def _send(self, code, data=b"", ctype="application/json", extra=None):
            if isinstance(data, (dict, list)):
                data = json.dumps(data, ensure_ascii=False).encode()
            extra = dict(extra) if extra else {}
            no_body = code in (204, 304) or (100 <= code < 200)
            if no_body:
                data = b""
            mime = (ctype or "").split(";", 1)[0].strip().lower()
            has_ce = any(k.lower() == "content-encoding" for k in extra)
            has_cr = any(k.lower() == "content-range" for k in extra)
            hdrs = getattr(self, "headers", None)
            has_range_req = bool((hdrs.get("Range", "") if hdrs is not None else "").strip())
            if (not no_body and code != 206 and not has_ce and not has_cr and not has_range_req
                    and mime in self._COMPRESSIBLE_MIMES and len(data) >= self._GZIP_MIN_BYTES):
                self._ensure_vary(extra, "Accept-Encoding")
                ae = hdrs.get("Accept-Encoding", "") if hdrs is not None else ""
                if self._accepts_gzip(ae):
                    compressed = gzip.compress(data, compresslevel=5)
                    if len(compressed) < len(data):
                        data = compressed
                        extra["Content-Encoding"] = "gzip"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if not no_body:
                self.send_header("Content-Length", str(len(data)))
            # Defaults unless the caller set its own (the dashboard lets versioned CSS/JS be cached).
            if not any(k.lower() == "cache-control" for k in extra):
                self.send_header("Cache-Control", "no-store")
            if not any(k.lower() == "x-content-type-options" for k in extra):
                self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in extra.items():
                for one in (v if isinstance(v, list) else [v]):
                    self.send_header(k, one)
            self.end_headers()
            if not getattr(self, "_head_only", False):
                self.wfile.write(data)

        def _authed(self, allow_ro=False):
            got = self.headers.get("Authorization", "")
            self.ro, self.agent, self.agent_role = False, None, None
            if hmac.compare_digest(got, f"Bearer {token}"):
                return True
            if allow_ro and hmac.compare_digest(got, f"Bearer {ro_token}"):
                self.ro = True
                return True
            if jobs.agents is not None and got.startswith("Bearer hgag_"):
                # An agent's own token is scoped by the RBAC role on its exact matched credential entry
                # (`producer` / `redteam` / `delivery_admin` / `readonly`), cannot manage other agents,
                # and attributes writes.
                ident = jobs.agents.verify_identity(got[7:].strip())
                if ident is not None:
                    self.agent, self.agent_role = ident
                    if self.agent_role == "readonly":
                        if allow_ro:
                            self.ro = True
                            return True
                        self._send(403, {"code": "role_forbidden",
                                         "error": "readonly agent token is not permitted to perform write operations"})
                        return False
                    return True
            log(f"401 {self.command} {self.path} 来自 {self.headers.get('CF-Connecting-IP', self.client_address[0])}")
            self._send(401, {"code": "unauthorized", "error": "unauthorized"})
            return False

        def _require_role(self, dashboard, allowed_roles, message, *, code="role_forbidden"):
            """Allow admin token and dashboard steer unconditionally; restrict agent tokens by role."""
            if dashboard or not self.agent:
                return
            if getattr(self, "agent_role", None) not in allowed_roles:
                raise ResultError(403, code, message)

        def _body(self):
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= MAX_UPLOAD:
                self.close_connection = True
                raise UploadError(413, "upload_too_large", f"上传最多 {MAX_UPLOAD >> 20} MiB，这次声明 {n} 字节")
            data = self.rfile.read(n) if n else b""
            if len(data) != n:   # the connection closed partway; a short upload is never used
                self.close_connection = True
                raise UploadError(400, "upload_incomplete", f"上传没收全：收到 {len(data)} / 声明 {n} 字节")
            return data

        def _remote(self, method):
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]
            if parts[:2] == ['node', 'remote']:
                if not self._authed():
                    return True
                if self.agent:
                    self._send(403, {'error': 'internal remote calls require the machine connection'})
                    return True
                try:
                    if remote is None:
                        raise node_remote.RemoteError(503, 'PF remote owner is not configured')
                    if method == 'GET' and parts == ['node', 'remote', 'devices']:
                        self._send(200, remote.devices())
                    elif method in ('POST', 'PUT') and parts == ['node', 'remote']:
                        value = (json.loads(self.headers['X-Remote-Request']) if method == 'PUT'
                                 else json.loads(node_remote._read_body(self, node_remote.JSON_MAX)))
                        if value['operation'] not in ('do', 'query', 'resolve'):
                            raise ValueError('unsupported remote operation')
                        if method == 'PUT':
                            value['args']['body'] = node_remote._read_body(self,
                                node_remote.BINARY_UPLOAD[value['args']['action']])
                        node_remote._send_result(self, getattr(remote, value['operation'])(**value['args']))
                    else:
                        self._send(404, {'error': 'no such internal remote operation'})
                except node_remote.RemoteError as error:
                    self._send(error.status, error.payload)
                except (ValueError, KeyError, TypeError) as error:
                    self._send(400, {'error': str(error)})
                return True
            if parts[:1] == ['remote'] or parts[:3] == ['dash', 'api', 'remote'] or parts == ['dash', 'control']:
                node_remote.handle(jobs.remote_center, self, method, parts, u.query, board, node=node)
                return True
            return False

        def _legacy_redirect(self):
            # Browser navigations to an old public hostname move to the canonical
            # one. Anything carrying credentials or not a page stays where it is,
            # so CLI and agent clients configured with an old URL keep working.
            if (canonical_host is None or self.headers.get("Authorization")
                    or not legacy_public_host(request_hostname(self.headers.get("Host")), canonical_host)):
                return False
            path = urlparse(self.path).path
            if not browser_page_path(path):
                return False
            target = "https://" + canonical_host + (self.path if self.path.startswith("/") else path)
            self._send(308, b"", "text/plain", {"Location": target})
            return True

        def do_HEAD(self):
            self._head_only = True
            try:
                self.do_GET()
            finally:
                self._head_only = False

        def do_GET(self):
            if self._legacy_redirect():
                return
            if node_connection_http.handle(self, "GET",
                    [p for p in urlparse(self.path).path.split("/") if p], directory, board, MAX_UPLOAD, jobs.center):
                return
            self.agent = None  # a kept-alive connection must not carry the previous request's identity
            if self._agent_onboarding("GET"):
                return
            if self._remote("GET"):
                return
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]
            if parts == ["health"]:
                return self._send(200, b"ok", "text/plain")
            if board and parts[:3] == ["dash", "api", "center-export"]:
                return self._center_export("GET", [unquote(p) for p in parts[3:]])
            if board and parts[:3] == ["dash", "api", "center-import"]:
                return self._center_import("GET", [unquote(p) for p in parts[3:]])
            if board and parts == ["dash", "api", "access"]:
                if not board.authed(self):
                    if dash.is_browser_nav_get(self, u.path):
                        return board._login_redirect(self)
                    return self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                return self._send(200, {"steer": board.steered(self),
                                        "steer_configured": bool(board._steer_pass())})
            # Dashboard and token clients share contracts. Only explicit /fleet reads
            # activate device metadata sampling; node/jobs reads stay host-only.
            dataset_list = parts == ["dash", "api", "datasets"]
            if board and parts[:2] == ["dash", "api"] and (dataset_list or dash.is_dash_read_parts(parts[2:])):
                if not board.authed(self):
                    if dash.is_browser_nav_get(self, u.path):
                        return board._login_redirect(self)
                    return self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                if dataset_list:
                    return self._read_get(["results"], {**parse_qs(u.query), "datasets": ["1"]}, dashboard=True)
                return self._read_get(parts[2:], parse_qs(u.query), dashboard=True)
            if board and parts == ["dash", "api", "job-steer"]:
                if not board.authed(self):
                    if dash.is_browser_nav_get(self, u.path):
                        return board._login_redirect(self)
                    return self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                return self._send(200, {"steer": board.steered(self), "items": job_steer.running(jobs)})
            if board and parts[:3] == ["dash", "api", "approvals"]:
                if not board.authed(self):
                    if dash.is_browser_nav_get(self, u.path):
                        return board._login_redirect(self)
                    return self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                try:
                    if len(parts) == 3:
                        return self._send(200, {"node_id": jobs.node_id, "steer": board.steered(self),
                                                "items": job_approvals.pending_all(jobs)})
                    if len(parts) == 6 and parts[5] == "screenshot":
                        if not board.steered(self):  # 截图可能含验证码/余额: 只给能做决定的人看
                            return self._send(403, {"code": "steer_required", "error": "需要操控密码"})
                        with open(job_approvals.screenshot_path(jobs, parts[3], parts[4]), "rb") as f:
                            return self._send(200, f.read(), "image/jpeg")
                except KeyError:
                    pass
                return self._send(404, {"code": "approval_not_found", "error": "no such approval"})
            if board and parts[:1] == ["dash"]:  # 实时看板自己管认证（查看密码，不是管理 token）
                try:
                    return board.handle_get(self, parts, u.query)
                except Exception as e:  # noqa: BLE001
                    log(f"dash GET {u.path} 出错: {e!r}")
                    return self._send(500, {"code": "internal_error", "error": "dash 内部错误"})
            if board and not self.headers.get("Authorization"):
                if not parts and dash.is_browser_nav_get(self, u.path):
                    return board._redirect(self, "/dash" + ("?" + u.query if u.query else ""))
                if board.authed(self):
                    if not parts:
                        return board._redirect(self, "/dash" + ("?" + u.query if u.query else ""))
                    if dash.is_dash_read_parts(parts):
                        return self._read_get(parts, parse_qs(u.query), dashboard=True)
                elif dash.is_browser_nav_get(self, u.path):
                    return board._login_redirect(self)
            if not self._authed(allow_ro=True):
                return
            return self._read_get(parts, parse_qs(u.query))

        def _read_get(self, parts, q, dashboard=False):
            try:
                if parts == ["phonefarm", "help"]:
                    executable, cwd = jobs.bins["phonefarm"]
                    reply = subprocess.run([executable, "help", *q.get("command", [])], cwd=cwd,
                                           env=jobs.pf_env, stdin=subprocess.DEVNULL,
                                           capture_output=True, text=True)
                    return self._send(200, {"node_id": node.node_id, "stdout": reply.stdout,
                                            "stderr": reply.stderr, "exit": reply.returncode})
                if parts[:1] == ["live"]:
                    if len(parts) != 2 or parts[1] not in {"status", "frame", "stream"}:
                        return self._send(404, {"code": "live_operation_not_found", "error": "no such live observation operation"})
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "live observation requires an explicit node identity"})
                    if board is None or getattr(board, "live", None) is None:
                        return self._send(503, {"code": "live_unavailable", "error": "live observation is not configured on this node"})
                    return dash.dash_live.handle(board, self, ["api", *parts], urlparse(self.path).query)
                if parts == ["agents"]:
                    latest = self._agent_latest()
                    return self._send(200, {"node_id": node.node_id, "agents": [agent_annotate(entry, latest) for entry in jobs.agents.list()]})
                if len(parts) == 2 and parts[0] == "agents":
                    try:
                        entry = agent_annotate(jobs.agents.get(parts[1]), self._agent_latest())
                        return self._send(200, {**entry, "work": self._agent_work(entry["name"]), "active_within_s": ACTIVE_WITHIN_S})
                    except AgentError as error:
                        return self._send(error.status, {"code": "agent_error", "error": str(error)})
                if len(parts) == 3 and parts[0] == "agents" and parts[2] == "duties":
                    try:
                        return self._send(200, agent_duties.duties(jobs, parts[1]))
                    except AgentError as error:
                        return self._send(error.status, {"code": "agent_error", "error": str(error)})
                if parts == ["node"]:
                    return self._send(200, node.identity())
                if parts == ["phones"]:
                    import job_selection
                    if not dashboard:
                        fleet.request()   # API/CLI 读取也把本地采样拉开；dashboard 只读缓存，不碰设备
                    return self._send(200, {"node_id": jobs.node_id, "items": job_selection.catalog(jobs)})
                if parts == ["node", "snapshot"]:
                    observation = fleet.request(5) if q.get("devices") == ["1"] else fleet.snapshot()
                    return self._send(200, {"schema_version": 1, "at": time.time(), "identity": node.identity(),
                                            "fleet": observation, "queue": jobs.dispatch.snapshot()})
                if parts == ["node", "executions"]:
                    events = jobs.events.events({**q, "limit": ["50"]})
                    items = [jobs.status(jid) for jid in dict.fromkeys(item["job_id"] for item in events["items"])]
                    return self._send(200, {"items": items, "events": events["items"], "next_cursor": events["next_cursor"],
                                            "has_more": events["has_more"]})
                if len(parts) == 4 and parts[:2] == ["node", "executions"] and parts[3] == "source":
                    job = jobs.status(parts[2])
                    problem = jobs.source_completion_problem(parts[2], job)
                    log_size = None
                    if problem is None:
                        try:
                            with jobs._read_root.open_file(parts[2] + "/log") as stream:
                                log_size = os.fstat(stream.fileno()).st_size
                        except FileNotFoundError:
                            pass  # Finished intake can fail before creating its log.
                    return self._send(200, {"job": job, "completion_problem": problem, "log_size": log_size})
                if parts == ["whoami"]:
                    agent = getattr(self, "agent", None)
                    kind = "agent" if agent else "readonly" if getattr(self, "ro", False) else "admin"
                    out = {"schema_version": 1, "node_id": node.node_id, "credential": kind, "agent": agent}
                    if agent:
                        out["role"] = getattr(self, "agent_role", None)
                    return self._send(200, out)
                if parts == ["doctor"]:
                    q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "doctor requires an explicit node identity"})
                    if set(q) - {"expected_node_id"}:
                        return self._send(400, {"code": "invalid_query", "error": "doctor accepts only expected_node_id"})
                    return self._send(200, node_doctor.report(node))
                if parts[:1] == ["job-sources"]:
                    q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if len(parts) == 1:
                        if set(q) - {"expected_node_id"}:
                            return self._send(400, {"code": "history_invalid_request", "error": "source discovery has no query filters"})
                        return self._send(200, history.sources())
                    if len(parts) >= 3 and parts[2] == "jobs":
                        source_id = unquote(parts[1])
                        if len(parts) == 3:
                            return self._send(200, history.list_jobs(source_id, q))
                        jid = unquote(parts[3])
                        if len(parts) == 4:
                            return self._send(200, history.detail(source_id, jid, q))
                        if len(parts) == 5 and parts[4] == "artifacts":
                            return self._send(200, history.artifacts(source_id, jid, q))
                        if len(parts) == 5 and parts[4] == "log":
                            return self._send(200, history.log_from(source_id, jid, q), "application/octet-stream")
                        if len(parts) == 5 and parts[4] == "out":
                            return self._result_source(history.out_blob(source_id, jid, q), q)
                    return self._send(404, {"code": "history_route_not_found", "error": "no such history read operation"})
                if parts == ["job-events"]:
                    q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "job events require an explicit node identity"})
                    return self._send(200, jobs.events.events(q))
                if parts == ["node", "devices"]:
                    return self._send(200, device_registry.read())
                if parts == ["node", "devices", "resolve"]:
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "device resolution requires an explicit node identity"})
                    if set(q) - {"serial", "expected_node_id"} or len(q.get("serial", [])) != 1:
                        raise ValueError("device resolution requires exactly one serial")
                    return self._send(200, {"node_id": node.node_id,
                                            "binding": jobs.device_scopes.resolve(q["serial"][0])})
                if parts[:1] == ["research-attachments"]:
                    if len(parts) != 2 or set(q) - {"expected_node_id", "thumb"}:
                        raise ValueError("attachment reads require only an explicit node identity")
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        raise ValueError("attachment reads require an explicit node identity")
                    blob, info = research.attachment(unquote(parts[1]))
                    with blob:
                        return self._file_out(blob, info, q, info["media"]["mime"])
                if parts[:1] == ["research-state"]:
                    if len(parts) == 4 and parts[1] == "research" and parts[3] == "assessment":
                        if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                            return self._send(400, {"code": "target_required", "error": "criteria assessment requires an explicit node identity"})
                        if set(q) - {"revision", "expected_node_id"} or "revision" not in q or any(len(v) != 1 for v in q.values()):
                            raise ValueError("criteria assessment requires one explicit revision")
                        return self._send(200, research.assessment(unquote(parts[2]), int(q["revision"][0])))
                    if len(parts) == 5 and parts[1] == "request" and parts[3] == "media":
                        if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                            return self._send(400, {"code": "target_required", "error": "evaluation media requires an explicit node identity"})
                        if set(q) - {"revision", "expected_node_id"} or "revision" not in q or any(len(v) != 1 for v in q.values()):
                            raise ValueError("evaluation media requires an explicit revision and no source override")
                        blob, info = research.media(unquote(parts[2]), parts[4], int(q["revision"][0]))
                        with blob:
                            return self._stream_out(blob, info, {}, media_type=info["media"]["mime"])
                    if len(parts) == 2:
                        return self._send(200, research.list(parts[1], q, blind=dashboard))
                    if len(parts) == 4 and parts[3] == "history":
                        return self._send(200, research.history(parts[1], unquote(parts[2]), q, blind=dashboard))
                    if len(parts) == 3:
                        if set(q) - {"revision", "expected_node_id"} or any(len(v) != 1 for v in q.values()):
                            raise ValueError("unsupported research object query")
                        revision = int(q["revision"][0]) if "revision" in q else None
                        return self._send(200, research.get(parts[1], unquote(parts[2]), revision, blind=dashboard))
                if len(parts) == 2 and parts[0] == "research-operations":
                    return self._send(200, research.operation(unquote(parts[1])))
                if parts == ["research-events"]:
                    if ("cursor" in q or q.get("wait_seconds", ["0"])[0] != "0") and not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "event wait and cursor require an explicit node identity"})
                    return self._send(200, research.events(q))
                if parts == ["result-cross-compare"]:
                    q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "comparison requires an explicit center identity"})
                    return self._send(200, cross_compare_query(results, node.node_id, q))
                if parts == ["result-compare"]:
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "result comparison requires an explicit node identity"})
                    return self._send(200, compare_query(results, node.node_id, q))
                if parts == ["results"]:
                    payload = results.list(q)
                    if redteam_signoff_svc is not None:
                        ds_rids = [it["result_id"] for it in payload.get("items") or [] if it.get("dataset")]
                        if ds_rids:
                            smap = redteam_signoff_svc.status_summary_map(ds_rids)
                            dataset_catalog.apply_signoffs(payload["items"], smap)
                    return self._send(200, payload)
                if len(parts) == 2 and parts[0] == "results":
                    return self._send(200, results.get(unquote(parts[1])))
                if len(parts) == 4 and parts[0] == "results" and parts[2] == "sources":
                    return self._result_source(
                        results.source(unquote(parts[1]), unquote(parts[3]), include_source_path=True), q
                    )
                if len(parts) == 3 and parts[0] == "results" and parts[2] == "download":
                    return self._dataset_download(unquote(parts[1]), q, dashboard)
                if len(parts) == 3 and parts[0] == "results" and parts[2] == "compact":
                    return self._send(200, dataset_compact_svc.status(unquote(parts[1])))
                if len(parts) == 3 and parts[0] == "results" and parts[2] == "redteam-signoff":
                    if redteam_signoff_svc is None:
                        return self._send(404, {"code": "not_found", "error": "redteam signoff lives on the center"})
                    return self._send(200, redteam_signoff_svc.get(unquote(parts[1])))
                if parts == ["datasets", "specs"]:
                    return self._send_cached_json_obj(dataset_specs_svc.all_datasets(), cache_control="private, no-cache")
                if parts == ["datasets", "tree"]:
                    if dataset_specs_svc is None:
                        return self._send(404, {"code": "not_found", "error": "datasets tree lives on the center"})
                    all_ds_items, cursor = [], None
                    while True:
                        tq = {"datasets": ["1"], "limit": ["100"]}
                        if cursor:
                            tq["cursor"] = [cursor]
                        page = results.list(tq)
                        all_ds_items.extend(page.get("items") or [])
                        cursor = page.get("next_cursor")
                        if not cursor:
                            break
                    rids = [it["result_id"] for it in all_ds_items if it.get("dataset")]
                    smap = redteam_signoff_svc.status_summary_map(rids) if (redteam_signoff_svc and rids) else {}
                    specs_by_id = dataset_specs_svc.all_datasets(result_ids=rids)["items"]
                    fleet_devs = []
                    seen_dev_keys = set()
                    if board is not None:
                        snap = board._local_remote_nonblocking()
                        if isinstance(snap, dict):
                            for d in snap.get("devices") or []:
                                if not isinstance(d, dict):
                                    continue
                                dkey = (d.get("node_name") or "", d.get("raw_serial") or d.get("device_id") or d.get("serial") or "")
                                if dkey not in seen_dev_keys:
                                    seen_dev_keys.add(dkey)
                                    fleet_devs.append(d)
                    if jobs.center and getattr(jobs.center, "nodes", None) is not None:
                        try:
                            for nrec in jobs.center.nodes.list():
                                nname = nrec.get("name") or ""
                                nsnap = nrec.get("snapshot") or {}
                                for d in (nsnap.get("fleet") or {}).get("devices") or []:
                                    if not isinstance(d, dict):
                                        continue
                                    raw_s = str(d.get("serial") or "")
                                    norm_s = raw_s.split(":", 1)[1] if ":" in raw_s else raw_s
                                    dkey = (nname, norm_s)
                                    if dkey not in seen_dev_keys:
                                        seen_dev_keys.add(dkey)
                                        fleet_devs.append({**d, "node_name": nname})
                        except Exception:  # noqa: BLE001
                            pass
                    tree = dataset_tree.build_dataset_tree(
                        all_ds_items,
                        specs_by_id,
                        smap,
                        fleet_devices=fleet_devs,
                        include_superseded=q.get("include_superseded") == ["1"],
                        include_raw=q.get("include_raw") == ["1"],
                    )
                    # The catalogue also needs version and signoff data. Reuse this exact snapshot
                    # instead of re-reading every page and its evidence in a second browser round trip.
                    if dashboard and all(q.get(k) == ["1"] for k in ("include_catalog", "include_raw", "include_superseded")):
                        if redteam_signoff_svc is not None:
                            dataset_catalog.apply_signoffs(all_ds_items, smap)
                        tree["catalog"] = [{k: v for k, v in item.items() if k != "provenance"} for item in all_ds_items]
                    return self._send_cached_json_obj(tree, cache_control="private, no-cache")
                if parts == ["skills-gates"]:
                    if skills_gates_svc is None:
                        return self._send(404, {"code": "not_found", "error": "skills-gates lives on the center"})
                    raw_tags = []
                    for tv in q.get("tags") or []:
                        raw_tags.extend(p.strip() for p in tv.split(",") if p.strip())
                    return self._send(200, skills_gates_svc.snapshot(selected_tags=raw_tags[:32]))
                if parts in (["datasets", "catalog"], ["datasets", "catalog.html"]):
                    catalog = dataset_catalog.collect(
                        results, dataset_specs_svc,
                        include_vetoed=q.get("include_vetoed") == ["1"],
                    )
                    if parts[1] == "catalog":
                        return self._send(200, catalog)
                    return self._send(200, dataset_catalog.render_html(catalog).encode(), ctype="text/html; charset=utf-8")
                if parts == ["datasets", "downloads"] and download_log_svc is not None:
                    return self._send(200, download_log_svc.summary())
                if parts == ["datasets", "storage"]:
                    return self._send(200, dataset_storage_svc.all_datasets(
                        refresh=q.get("refresh") == ["1"],
                        cached=dashboard,
                    ))
                if parts == ["datasets", "storage", "offload-plan"]:
                    if not dashboard and self.agent:
                        raise ResultError(403, "admin_required", "该操作需要管理员权限")
                    def _gib(key, default):
                        v = (q.get(key) or [None])[0]
                        return default if v is None else int(float(v) * (1 << 30))
                    lim = (q.get("limit") or [None])[0]
                    return self._send(200, dataset_offload.plan(
                        dataset_storage_svc, low_bytes=_gib("low_gib", 120 << 30),
                        target_bytes=_gib("target_gib", None),
                        cold_id=(q.get("cold") or ["cold-500g"])[0],
                        replica_id=(q.get("replica") or [None])[0],
                        limit=int(lim) if lim else None,
                        refresh=q.get("refresh") == ["1"]))
                if parts == ["requirements"]:
                    return self._send(200, requirements_svc.list(
                        group=(q.get("group") or [None])[0],
                        status=(q.get("status") or [None])[0],
                        cached=dashboard,
                        refresh=q.get("refresh") == ["1"],
                    ))
                if parts == ["datasets", "unlinked"]:
                    catalog = requirements_svc.catalog()
                    return self._send(200, meeting_requirements.unlinked_datasets(
                        catalog, requirements_svc.cited_dataset_ids(catalog)))
                if len(parts) == 2 and parts[0] == "requirements":
                    return self._send(200, requirements_svc.get(unquote(parts[1])))
                if parts == ["tethering"]:
                    if tethering_svc is None:
                        return self._send(404, {"code": "not_found", "error": "tethering lives on the center"})
                    return self._send(200, tethering_svc.status(refresh=q.get("refresh") == ["1"]))
                if parts == ["dataset-storage", "targets"]:
                    return self._send(200, {"schema_version": 1, "targets": dataset_storage_svc.targets(refresh=q.get("refresh") == ["1"])})
                if len(parts) == 3 and parts[0] == "results" and parts[2] == "specs":
                    return self._send(200, dataset_specs_svc.get(unquote(parts[1])))
                if len(parts) == 4 and parts[0] == "results" and parts[2:] == ["storage", "verify-read"]:
                    return self._send(200, dataset_offload.verify_readable(dataset_storage_svc, unquote(parts[1])))
                if len(parts) == 3 and parts[0] == "results" and parts[2] == "storage":
                    storage = dataset_storage_svc.status(unquote(parts[1]), refresh=q.get("refresh") == ["1"])
                    signoff = storage.get("redteam_signoff")
                    if signoff:
                        signoff.update(dataset_catalog.rejection_fields(signoff))
                    return self._send(200, storage)
                if len(parts) == 3 and parts[0] == "results" and parts[2] == "purge-raw":
                    compact_rid = (q.get("compact_result_id") or [None])[0]
                    plan, _ = dataset_compact_svc.purge_plan(unquote(parts[1]), compact_result_id=compact_rid)
                    return self._send(200, plan)
                if len(parts) == 2 and parts[0] == "result-imports":
                    return self._send(200, results.imported(unquote(parts[1])))
                if len(parts) == 3 and parts[0] == "result-imports" and parts[2] == "source":
                    return self._result_source(results.imported(unquote(parts[1]), source=True), q)
                if parts == ["games"]:
                    dedup = (dashboard and q.get("all") != ["1"]) or q.get("dedup") == ["1"]
                    return self._send(200, games.list(dedup=dedup))
                if parts[:1] == ["gray-layers"]:
                    if jobs.gray_layers is None:
                        return self._send(404, {"code": "not_found", "error": "gray layers live on the center"})
                    try:
                        if len(parts) == 1:
                            limit = int((q.get("audit_limit") or ["50"])[0])
                            api_filter = (q.get("api") or [None])[0]
                            return self._send(200, jobs.gray_layers.list(audit_limit=limit, api=api_filter))
                        if len(parts) == 2:
                            return self._send(200, jobs.gray_layers.get(unquote(parts[1])))
                        if len(parts) == 3 and parts[2] == "download":
                            rec = jobs.gray_layers.get(unquote(parts[1]))
                            store, stream = jobs.gray_layers.open_blob(rec["sha256"])
                            try:
                                with stream:
                                    info = {"kind": "file", **describe_file(stream, jobs._sha_cache, jobs._out_guard)}
                                    return self._stream_out(stream, info, q, media_type="application/octet-stream")
                            finally:
                                store.close()
                        return self._send(404, {"code": "not_found", "error": "no such gray-layers route"})
                    except gray_layers.GrayLayerError as error:
                        return self._send(error.status, error.payload)
                    except FileNotFoundError:
                        return self._send(404, {"code": "layer_blob_missing", "error": "gray layer binary is missing on center"})
                if len(parts) == 2 and parts[0] == "uploads":
                    return self._send(200, uploads.get(unquote(parts[1])))
                if len(parts) == 4 and parts[0] == "games" and parts[2] == "versions":
                    return self._send(200, games.get(unquote(parts[1]), unquote(parts[3])))
                if len(parts) >= 4 and parts[0] == "nodes" and parts[2] == "read":
                    entry = directory.get(unquote(parts[1]))
                    query = {key: values for key, values in q.items() if key != "expected_node_id"}
                    path = "/" + "/".join(parts[3:]) + ("?" + urlencode(query, doseq=True) if query else "")
                    try:
                        response = directory.request(entry, path, time.monotonic() + DEADLINE_S,
                            headers={key: self.headers[key] for key in ("Range", "If-Range") if key in self.headers},
                            max_bytes=OUT_CHUNK_MAX)
                    except _ProbeError as error:
                        return self._send(503, {"code": "node_unavailable", "error": error.message})
                    metadata = response["headers"]
                    if len(response["body"]) > OUT_CHUNK_MAX:
                        return self._send(413, {"code": "chunk_too_large", "error": "read this source with bounded ranges"})
                    extra = {key: value for key, value in metadata.items()
                             if key.lower() in {"etag", "accept-ranges", "content-range", "content-disposition"}}
                    return self._send(response["status"], response["body"],
                                      metadata.get("Content-Type", "application/octet-stream"), extra=extra)
                if parts[:1] == ["nodes"] and len(parts) <= 2:
                    refresh = q.get("refresh", ["0"])[0]
                    devices = q.get("devices", ["0"])[0]
                    if refresh not in {"0", "1"} or devices not in {"0", "1"}:
                        raise ValueError("refresh and devices must be 0 or 1")
                    if len(parts) == 1:
                        if devices == "1":
                            raise ValueError("select a registered node before refreshing devices")
                        items = directory.refresh() if refresh == "1" else directory.list()
                        return self._send(200, {"schema_version": 1, "now": time.time(),
                                                "local": {**node.identity(), **directory.get('local')}, "items": items})
                    name = unquote(parts[1])
                    if name == 'local':
                        entry = {**node.identity(), **directory.get(name)}
                        if refresh == "1" or devices == "1":
                            entry['snapshot'] = {'schema_version': 1, 'at': time.time(), 'identity': node.identity(),
                                'fleet': fleet.request(5) if devices == "1" else fleet.snapshot(),
                                'queue': jobs.dispatch.snapshot()}
                        return self._send(200, entry)
                    entry = (directory.refresh(name, devices=devices == "1")
                             if refresh == "1" or devices == "1" else directory.get(name))
                    return self._send(200, entry)
                if parts == ["queue"]:
                    return self._send(200, jobs.center.queue_snapshot())
                if parts == ["leases"]:
                    return self._send(200, {**jobs.leases.snapshot(refresh=True), "node_id": node.node_id})
                if len(parts) == 2 and parts[0] == "requests":
                    return self._send(200, jobs.center.by_request(JobDispatch.request_key(unquote(parts[1]))))
                if parts == ["fleet", "health"]:
                    if not dashboard and q.get("refresh") == ["1"] and fleet is not None:
                        fleet.request(5)
                    local_name = "local"
                    remote_nodes = []
                    if directory is not None:
                        try:
                            local_name = directory.get("local").get("name", "local")
                        except Exception:  # noqa: BLE001
                            local_name = "local"
                        remote_nodes = directory.list()
                    reg_devices = []
                    try:
                        raw_reg = device_registry.read()
                        if isinstance(raw_reg, dict):
                            reg_devices = (
                                raw_reg.get("devices")
                                if isinstance(raw_reg.get("devices"), list)
                                else (raw_reg.get("items") or [])
                            )
                    except Exception:  # noqa: BLE001
                        reg_devices = []
                    local_remote = None
                    if remote is not None:
                        try:
                            local_remote = remote.devices()
                        except Exception:  # noqa: BLE001
                            local_remote = None
                    local_fleet_snap = fleet.snapshot() if fleet is not None else None
                    return self._send(200, fleet_health.evaluate(
                        local_node_id=node.node_id,
                        local_node_name=local_name,
                        local_fleet=local_fleet_snap,
                        local_remote=local_remote,
                        remote_nodes=remote_nodes,
                        registered_devices=reg_devices,
                        remote_seen_store=getattr(jobs, "remote_seen", None),
                        include_retired=q.get("include_retired") == ["1"],
                    ))
                if parts == ["fleet"]:
                    cached = q.get("cached", ["0"])[0]
                    if cached not in {"0", "1"}:
                        raise ValueError("cached must be 0 or 1")
                    if cached == "1":
                        return self._send(200, {**fleet.snapshot(), "node_id": node.node_id})
                    wait = float(q.get("wait", ["0"])[0])
                    if not 0 <= wait <= 5:
                        raise ValueError("wait must be between 0 and 5 seconds")
                    return self._send(200, {**fleet.request(wait), "node_id": node.node_id})
                if parts == ["jobs"]:
                    return self._send(200, node.list_jobs(q))
                if parts == ["experiments", "commits"]:
                    revs = q.get("rev", [])
                    if set(q) - {"rev", "expected_node_id"} or not 1 <= len(revs) <= 50 or not all(job_experiment.REV.fullmatch(rev) for rev in revs):
                        raise ValueError("commit lookup takes 1 to 50 rev values of 7 to 40 lowercase hex digits")
                    return self._send(200, {"node_id": node.node_id, "repository": jobs.experiment_url,
                                            "items": job_experiment.commits(jobs.experiment_mirror, jobs.experiment_url, revs)})
                if parts == ["mcp"]:
                    return self._send(405, b"", extra={"Allow": "POST"})
                if parts == ["jobs", "unreferenced-outputs"]:
                    if job_discard_svc is None:
                        return self._send(404, {"code": "not_found", "error": "unreferenced job outputs live on the center"})
                    min_bytes = int(q.get("min_bytes", ["0"])[0])
                    limit = int(q.get("limit", ["100"])[0])
                    include_empty = q.get("include_empty") == ["1"]
                    category = q.get("category", ["all"])[0]
                    ended_before = (q.get("ended_before") or [None])[0]
                    return self._send(200, job_discard_svc.list_unreferenced(
                        min_bytes=min_bytes, limit=limit, include_empty=include_empty,
                        category=category, ended_before=ended_before,
                        cached=dashboard, refresh=q.get("refresh") == ["1"],
                    ))
                if len(parts) == 2 and parts[0] == "jobs":
                    remote_job = jobs.center.remote(parts[1])
                    if remote_job:
                        jobs.center.refresh(remote_job)
                    return self._send(200, jobs.status(parts[1]))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "log":
                    off = int(q.get("offset", ["0"])[0])
                    limit = int(q.get("limit", [str(4 << 20)])[0])
                    return self._send(200, jobs.log_from(parts[1], off, limit), "application/octet-stream")
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "artifacts":
                    return self._send(200, node.artifacts(parts[1], q))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "input-files":
                    # The files a job was given, as they sit in its input directory on the computer that ran it.
                    jobs.status(parts[1])
                    if jobs.center.remote(parts[1]):
                        return self._send(409, {"code": "inputs_elsewhere", "error": "this job's inputs are on the computer that ran it"})
                    return self._send(200, artifact_page(jobs._read_root, parts[1], q, area="in"))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "artifacts-sync":
                    return self._send(200, jobs.center.artifacts.sync_status(parts[1]))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "inputs":
                    return self._send(200, job_inputs.record(jobs, parts[1]))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "export-cache":
                    q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if set(q) - {"expected_node_id"}:
                        raise ValueError("export cache reads have no source or path override")
                    jobs._read_meta(parts[1])
                    return self._send(200, {"node_id": node.node_id, **jobs.export_cache.inspect(parts[1])})
                if parts == ["export-caches"]:
                    q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if set(q) - {"expected_node_id", "limit"}:
                        raise ValueError("export cache overview accepts only expected_node_id and limit")
                    limit = int(q["limit"][0]) if q.get("limit") else 512
                    if not 1 <= limit <= 512:
                        raise ValueError("export cache overview limit must be 1 to 512")
                    return self._send(200, {"node_id": node.node_id,
                                            **jobs.export_cache.overview(limit=limit)})
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "input-reference":
                    if set(q) != {"path"} or len(q["path"]) != 1:
                        raise ValueError("input reference requires exactly one artifact path")
                    return self._send(200, job_inputs.reference(jobs, parts[1], q["path"][0]))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "leases":
                    jobs._read_meta(parts[1])
                    return self._send(200, job_lease_receipts(jobs._read_root, parts[1]))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "deployment":
                    return self._send(200, jobs.deployments.get(parts[1]))
                if len(parts) == 4 and parts[0] == "jobs" and parts[2:] == ["deployment", "assistance-draft"]:
                    q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                        return self._send(400, {"code": "target_required", "error": "assistance drafts require an explicit node identity"})
                    if (set(q) - {"research_id", "direction_id", "expected_node_id"}
                            or any(len(q.get(key, [])) != 1 or not q[key][0] for key in ("research_id", "direction_id"))):
                        raise ValueError("assistance draft requires one research_id and one direction_id")
                    return self._send(200, jobs.deployments.assistance_draft(parts[1], q["research_id"][0], q["direction_id"][0]))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "session":
                    return self._send(200, jobs.session(parts[1]))
                if len(parts) == 4 and parts[0] == "jobs" and parts[2:] == ["session", "recovery"]:
                    if set(q) - {"expected_node_id"}:
                        raise ValueError("session recovery plan has no source override")
                    return self._send(200, recovery_plan(jobs, parts[1]))
                if len(parts) == 5 and parts[0] == "jobs" and parts[2:4] == ["session", "actions"]:
                    return self._send(200, jobs.session(parts[1], request_id=unquote(parts[4])))
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "out":
                    return self._out(parts[1], q)
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "images":
                    return self._send(200, image_inventory(jobs._read_root, parts[1]))
                if (parts == ["approvals"] or len(parts) >= 3 and parts[0] == "jobs" and parts[2] in ("approvals", "steer")) and self.agent:
                    # 截图里可能有验证码、余额、密码页: agent token 不给看
                    return self._send(403, {"code": "forbidden", "error": "approvals are for people, not agent tokens"})
                if parts == ["approvals"]:
                    return self._send(200, {"node_id": jobs.node_id, "items": job_approvals.pending_all(jobs)})
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "steer":
                    jobs.path(parts[1])  # validates the job id
                    return self._send(200, {"job_id": parts[1], "items": job_steer.list_messages(jobs, parts[1])})
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "approvals":
                    return self._send(200, {"job_id": parts[1], "items": job_approvals.list_requests(
                        jobs, parts[1], pending_only=q.get("pending") == ["1"])})
                if len(parts) == 5 and parts[0] == "jobs" and parts[2] == "approvals" and parts[4] == "screenshot":
                    with open(job_approvals.screenshot_path(jobs, parts[1], parts[3]), "rb") as f:
                        return self._send(200, f.read(), "image/jpeg")
            except (ResearchError, MediaError, RegistryError, JobEventError, HistoryError) as e:
                return self._send(e.status, e.payload)
            except ResultError as e:
                body = {"code": e.code, "error": str(e)}
                if getattr(e, "extra", None):
                    body.update(e.extra)
                return self._send(e.status, body)
            except meeting_requirements.RequirementError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except phone_tethering.TetheringError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except sqlite3.Error:
                return self._send(503, {"code": "node_storage_unavailable", "error": "node records could not be read; retain the original ID"})
            except job_inputs.InputError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except AssetUploadError as e:
                return self._send(e.status, e.payload)
            except (DirectoryError, GameError) as e:
                return self._send(e.status, {"error": str(e)})
            except (SessionError, DeploymentError) as e:
                return self._send(e.status, e.payload)
            except (KeyError, FileNotFoundError) as error:
                if (isinstance(error, FileNotFoundError) and len(parts) == 3
                        and parts[0] == "jobs" and parts[2] in {"out", "artifacts"}):
                    try:
                        jobs.center.artifacts.require_job(parts[1])
                    except (KeyError, FileNotFoundError):
                        pass
                    else:
                        path = q.get("path", [""])[0]
                        return self._send(404, {"code": "artifact_path_not_found", "path": path,
                                                "error": "no such artifact path: " + (path or ".")})
                return self._send(404, {"code": "job_not_found", "error": "no such job"})
            except ExportError as e:
                return self._send(e.status, e.payload)
            except ArtifactChanged as e:
                return self._send(409, {"code": "conflict", "error": str(e)})
            except ValueError as e:
                return self._send(400, {"code": "invalid_request", "error": str(e)})
            self._send(404, {"code": "not_found", "error": "not found"})

        def _out(self, jid, q):
            rel = (q.get("path") or [""])[0] or None
            if q.get("archive") == ["tar"]:
                blob, info = jobs.out_blob(jid, rel, stream_tar=True, hash_tar="meta" in q)
            else:
                blob, info = jobs.out_blob(jid, rel)
            media_type = {".mp4": "video/mp4", ".webm": "video/webm", ".png": "image/png",
                          ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(os.path.splitext(rel or "")[1].lower())
            with blob:
                if info["kind"] != "file":
                    return self._stream_out(blob, info, q)
                return self._file_out(blob, info, q, media_type)

        def _file_out(self, blob, info, q, media_type):
            """With thumb=1 a picture comes as its small copy (media_thumbs) with private cache + 304; the original is sent otherwise."""
            want_thumb = "thumb" in q and q.get("thumb") != ["0"]
            small = media_thumbs.small(jobs.data_root, blob, info, sha_cache=jobs._sha_cache, cache_lock=jobs._out_guard) if want_thumb else None
            if small is None:
                cache_thumb = want_thumb and bool(media_type and media_type.startswith("image/"))
                return self._stream_out(blob, info, q, media_type=media_type,
                                        cache_control="private, max-age=300" if cache_thumb else "no-store",
                                        allow_304=cache_thumb)
            stream, small_info, mime = small
            with stream:
                return self._stream_out(stream, small_info, q, media_type=mime,
                                        cache_control="private, max-age=300", allow_304=True)

        # A dataset version's raw files (dataset_download): list=1 says what there is; frame=<name>&tier=…&channel=…
        # sends one raw file; frame=<name> that frame, and nothing the whole version, each as a tar that resumes.
        def _dataset_download(self, rid, q, dashboard=False):
            dataset = dataset_download.Dataset(results, rid)
            name = (q.get("frame") or [None])[0]
            if "list" in q:
                return self._send_cached_json_obj(
                    dataset.listing(),
                    cache_control="private, max-age=300",
                    etag_token=f"{dataset.etag[:16]}-list-v1",
                )
            caller = self.agent or ("dashboard" if dashboard else "admin")
            if name is not None and ("tier" in q or "channel" in q):
                tier_val = (q.get("tier") or [""])[0]
                ch_val = (q.get("channel") or [""])[0]
                item, filename = dataset.raw(name, tier_val, ch_val)
                want_inline = q.get("inline") == ["1"]
                media_type = None
                if want_inline:
                    ext = os.path.splitext(item["file"])[1].lower()
                    media_type = dataset_download.INLINE_IMAGE_MIME.get(ext)
                    if media_type is None:
                        return self._send(415, {
                            "code": "unsupported_inline_media",
                            "error": f"不支持内联预览 {ext or '未知'} 格式，请直接下载原文件",
                        })
                if download_log_svc is not None and not getattr(self, "_head_only", False) and not want_inline:
                    download_log_svc.record(rid, "file", caller, self.headers, frame=name, tier=tier_val,
                                            channel=ch_val, size=item.get("bytes"))
                with dataset.open(item) as blob:
                    extra_headers = {}
                    if want_inline:
                        dims = None
                        if media_type == "image/png":
                            dims = dataset_download.read_png_dimensions(blob)
                        elif item.get("size"):
                            dims = (item["size"][0], item["size"][1])
                        if dims is not None:
                            extra_headers["X-Image-Width"] = str(dims[0])
                            extra_headers["X-Image-Height"] = str(dims[1])
                    info = {"kind": "file", **describe_file(blob, jobs._sha_cache, jobs._out_guard)}
                    return self._stream_out(
                        blob, info, q, media_type=media_type, filename=filename,
                        extra_headers=extra_headers or None,
                        cache_control="private, max-age=86400" if want_inline else "no-store",
                        allow_304=want_inline,
                    )
            archive = dataset_download.Archive(dataset, name)
            size, etag, start, end, status = archive.size, archive.etag, 0, archive.size, 200
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
            if m and m.group(0) != "bytes=-" and self.headers.get("If-Range", etag).strip('" ') == etag:
                a, b = m.groups()
                start, end = (int(a), min(size, int(b) + 1) if b else size) if a else (max(0, size - int(b)), size)
                if start >= size or end <= start:
                    return self._send(416, b"", extra={"Content-Range": f"bytes */{size}"})
                status = 206
            archive.check()
            if download_log_svc is not None and not getattr(self, "_head_only", False):
                download_log_svc.record(rid, "frame" if name is not None else "version", caller, self.headers,
                                        frame=name, range_start=start, size=size)
            self.send_response(status)
            self.send_header("Content-Type", "application/x-tar")
            self.send_header("Content-Length", str(end - start))
            self.send_header("Content-Disposition", f'attachment; filename="{archive.filename}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", f'"{etag}"')
            self.send_header("Last-Modified", formatdate(dataset.mtime, usegmt=True))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end - 1}/{size}")
            self.end_headers()
            if getattr(self, "_head_only", False):
                return
            try:
                archive.write(self.wfile, start, end)
            except (OSError, ResultError) as exc:
                # Content-Length was sent: end this response rather than leave the client waiting.
                self.close_connection = True
                # Say which side broke: the client/tunnel closing (BrokenPipe/ConnectionReset/timeout on the socket)
                # or the source read failing (EIO and the like on the center disk or the cold share).
                client_side = isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError))
                log(f"dataset download aborted: {rid} {name or '*'} range {start}-{end} "
                    f"{'client/transport' if client_side else 'source/other'} {type(exc).__name__}: {str(exc)[:120]}")

        def _send_cached_json_obj(self, obj, *, cache_control="private, no-cache", etag_token=None, extra_base=None):
            """Serialize a JSON payload and serve it with distinct identity/gzip ETags, 304, and Vary."""
            raw_json = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            sha = hashlib.sha256(raw_json).hexdigest()
            return self._send_json_representation(
                raw_json,
                etag_token=etag_token or sha[:16],
                sha256=sha,
                extra_base=extra_base,
                cache_control=cache_control,
            )

        def _send_json_representation(self, raw_json, *, etag_token, sha256, extra_base=None, allow_gzip=True, cache_control="private, max-age=3600"):
            """Send an immutable JSON representation with RFC 9110 §8.8.3.3 distinct ETag per encoding
            (strong ETag for identity, weak `-gzip` ETag for gzip so cross-encoding If-Range never matches)
            and RFC 9110 §15.4.5 `Vary: Accept-Encoding` on both 200 and 304."""
            hdrs_in = getattr(self, "headers", None)
            ae = hdrs_in.get("Accept-Encoding", "") if hdrs_in is not None else ""
            inm = hdrs_in.get("If-None-Match", "") if hdrs_in is not None else ""
            raw_etag = f'"{etag_token}"' if etag_token else None
            gz_etag = f'W/"{etag_token}-gzip"' if etag_token else None
            base = dict(extra_base or {})
            base["X-Content-SHA256"] = sha256
            base["X-Content-Type-Options"] = "nosniff"
            base["Cache-Control"] = cache_control if etag_token else "no-store"
            self._ensure_vary(base, "Accept-Encoding")
            if allow_gzip and len(raw_json) >= self._GZIP_MIN_BYTES and self._accepts_gzip(ae):
                compressed = gzip.compress(raw_json, compresslevel=5)
                if len(compressed) < len(raw_json):
                    gz_hdr = {**base, "Content-Encoding": "gzip"}
                    if gz_etag:
                        gz_hdr["ETag"] = gz_etag
                        if self._etag_matches(inm, gz_etag):
                            hdr304 = {**base, "ETag": gz_etag}
                            return self._send(304, b"", "application/json; charset=utf-8", hdr304)
                    return self._send(200, compressed, "application/json; charset=utf-8", gz_hdr)
            id_hdr = dict(base)
            if raw_etag:
                id_hdr["ETag"] = raw_etag
                if self._etag_matches(inm, raw_etag):
                    return self._send(304, b"", "application/json; charset=utf-8", id_hdr)
            # Send uncompressed identity bytes without allowing _send to silently re-compress under strong ETag.
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw_json)))
            for k, v in id_hdr.items():
                for one in (v if isinstance(v, list) else [v]):
                    self.send_header(k, one)
            self.end_headers()
            if not getattr(self, "_head_only", False):
                self.wfile.write(raw_json)

        def _result_source(self, source, q):
            blob, info = source
            if isinstance(info, dict) and "_source_path" in info:
                info = dict(info)
                rel_path = str(info.pop("_source_path") or "").lower()
            else:
                rel_path = str((info or {}).get("path") or "").lower()
            if isinstance(blob, bytes):
                # Imported JSON is already bounded, immutable and hashed once
                # in the transaction. It needs no temporary file or rehash.
                if "meta" in q:
                    return self._send(200, info)
                return self._send_json_representation(
                    blob,
                    etag_token=info.get("sha256"),
                    sha256=info["sha256"],
                    extra_base={"Content-Disposition": "attachment"},
                )
            with blob:
                # Immutable small JSON sources (e.g. previews.json, dataset-manifest.json) benefit from gzip +
                # ETag/304 + private cache when served as a full GET/HEAD without chunked/meta params.
                if (rel_path.endswith(".json") and info.get("kind") == "file"
                        and isinstance(info.get("size"), int) and info["size"] <= (4 << 20)
                        and not (set(q) & {"meta", "offset", "etag"})):
                    self._verify_stream_blob(blob, info)
                    raw_range = (self.headers.get("Range") or "").strip()
                    has_range = bool(raw_range)
                    inm = self.headers.get("If-None-Match", "")
                    ae = self.headers.get("Accept-Encoding", "")
                    raw_etag = f'"{info["etag"]}"'
                    gz_etag = f'W/"{info["etag"]}-gzip"'
                    base_hdr = {
                        "Cache-Control": "private, max-age=3600",
                        "X-Content-SHA256": info["sha256"],
                        "X-Total-Size": str(info["size"]),
                        "Vary": "Accept-Encoding",
                    }
                    # Per RFC 9110 §14.2, evaluate If-None-Match before Range processing.
                    if has_range:
                        if self._etag_matches(inm, raw_etag):
                            return self._send(304, b"", "application/json; charset=utf-8", {**base_hdr, "ETag": raw_etag})
                        m_rng = re.fullmatch(r"bytes=(\d*)-(\d*)", raw_range)
                        ifr = (self.headers.get("If-Range") or "").strip()
                        # Per RFC 9110 §13.1.5, If-Range requires strong ETag comparison; weak/gzip tags fall back to 200.
                        ifr_ok = (not ifr) or (ifr == raw_etag)
                        if not m_rng or m_rng.group(0) == "bytes=-" or not ifr_ok:
                            blob.seek(0)
                            raw_json = blob.read(info["size"] + 1)
                            if len(raw_json) == info["size"]:
                                return self._send_json_representation(
                                    raw_json,
                                    etag_token=info["etag"],
                                    sha256=info["sha256"],
                                    extra_base={"X-Total-Size": str(info["size"])},
                                    allow_gzip=False,
                                )
                            blob.seek(0)
                        return self._stream_out(
                            blob, info, q,
                            media_type="application/json; charset=utf-8",
                            extra_headers={"Vary": "Accept-Encoding"},
                            cache_control="private, max-age=3600",
                        )
                    else:
                        wants_gz = info["size"] >= self._GZIP_MIN_BYTES and self._accepts_gzip(ae)
                        if wants_gz and self._etag_matches(inm, gz_etag):
                            return self._send(304, b"", "application/json; charset=utf-8", {**base_hdr, "ETag": gz_etag})
                        if (not wants_gz) and self._etag_matches(inm, raw_etag):
                            return self._send(304, b"", "application/json; charset=utf-8", {**base_hdr, "ETag": raw_etag})
                        blob.seek(0)
                        raw_json = blob.read(info["size"] + 1)
                        if len(raw_json) == info["size"]:
                            return self._send_json_representation(
                                raw_json,
                                etag_token=info["etag"],
                                sha256=info["sha256"],
                                extra_base={"X-Total-Size": str(info["size"])},
                            )
                        blob.seek(0)
                img_mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(os.path.splitext(rel_path)[1])
                if (img_mime and info.get("kind") == "file"
                        and not (set(q) & {"meta", "offset", "etag"})
                        and not (self.headers.get("Range") or "").strip()):
                    return self._stream_out(
                        blob, info, q, media_type=img_mime,
                        cache_control="private, max-age=300", allow_304=True,
                    )
                return self._stream_out(blob, info, q)

        def _device_registry_post(self, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                if not (self.headers.get("X-Expected-Node-ID") or
                        parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    return self._send(400, {"code": "target_required", "error": "device registration requires an explicit node identity"})
                length = self._upload_length(MAX_DEVICE_REGISTRY, 1)
                if self.headers.get_content_type() != "application/json":
                    raise RegistryError("invalid_request", "device registration requires application/json")
                self.connection.settimeout(10)
                body = self.rfile.read(length)
                if len(body) != length:
                    raise RegistryError("invalid_request", "device registration body was interrupted")
                written = device_registry.write(body)
                if board is not None and hasattr(board, "invalidate_registry_cache"):
                    board.invalidate_registry_cache()
                return self._send(200, written)
            except RegistryError as error:
                return self._send(error.status, error.payload)
            except AssetUploadError:
                return self._send(400, {"code": "invalid_request", "error": "device registration requires a Content-Length of 1 to 65536 bytes"})
            except (ValueError, OSError):
                return self._send(503, {"code": "unavailable", "error": "registration could not be confirmed; read the registry before any explicit retry"})

        def _runtime_refresh(self, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                if not (self.headers.get("X-Expected-Node-ID") or
                        parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    return self._send(400, {"code": "target_required", "error": "runtime refresh requires an explicit node identity"})
                length = self._upload_length(1024, 2)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("runtime refresh requires application/json")
                self.connection.settimeout(10)
                body = self.rfile.read(length)
                if len(body) != length or json.loads(body) != {}:
                    raise ValueError("runtime refresh requires an empty JSON object")
                return self._send(200, node.refresh_runtime())
            except AssetUploadError as error:
                return self._send(error.status, error.payload)
            except (ValueError, OSError) as error:
                return self._send(400, {"code": "invalid_runtime_refresh", "error": str(error)})

        def _export_cache_clear_all(self, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                    return self._send(400, {"code": "target_required", "error": "export cache cleanup requires an explicit node identity"})
                if set(q) - {"expected_node_id"}:
                    raise ValueError("export cache cleanup has no source or path override")
                length = self._upload_length(1024, 2)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("export cache cleanup requires application/json")
                self.connection.settimeout(10)
                body = self.rfile.read(length)
                request = json.loads(body) if len(body) == length else None
                if not isinstance(request, dict):
                    raise ValueError("export cache cleanup body must be an object")
                return self._send(200, {"node_id": node.node_id,
                                        **jobs.export_cache.overview(clear=True)})
            except (ExportError, AssetUploadError) as error:
                return self._send(error.status, error.payload)
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})

        def _session_pause_post(self, jid, pausing):
            self.close_connection = True
            if not self._authed():
                return
            row = jobs.dispatch.queue.get(jid)
            if row is None:
                return self._send(404, {"code": "job_not_found", "error": "no such job"})
            if row["state"] != "claimed":
                return self._send(409, {"code": "session_pause_unavailable",
                                        "error": "session pause applies only to a running job; queue states use pause/resume"})
            flag = jid + "/pause.requested"
            try:
                if pausing:
                    try:
                        jobs._read_root.create_file(flag).close()
                    except (FileExistsError, ValueError):
                        pass  # already paused is idempotent
                else:
                    try:
                        jobs._read_root.unlink(flag)
                    except FileNotFoundError:
                        pass
            except (OSError, ValueError) as error:
                return self._send(503, {"code": "session_pause_unavailable", "error": str(error)})
            return self._send(200, {"node_id": node.node_id, "job_id": jid,
                                    "session_pause_requested": pausing,
                                    "note": "takes effect at the next producer safe point; cancel still works"})

        def _agent_onboarding(self, method):
            parts = [unquote(p) for p in urlparse(self.path).path.split("/") if p]
            dashboard = bool(board and parts[:2] == ["dash", "api"])
            if dashboard:
                parts = parts[2:]
            joining = parts == ["join"] and not dashboard
            if not joining and parts[:1] != ["agent-invites"]:
                return False
            self.close_connection = True
            if not joining:
                if dashboard and method == "GET":
                    if not board.authed(self):
                        self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                        return True
                    if not board.steered(self):
                        self._send(403, {"code": "steer_required", "error": "需要操作口令", "need_steer": True})
                        return True
                elif not self._upload_write_auth(dashboard):
                    return True
                if getattr(self, "agent", None):
                    self._send(403, {"code": "admin_required", "error": "managing invites needs the admin token"})
                    return True
            try:
                if method == "GET" and parts == ["agent-invites"]:
                    self._send(200, {"node_id": node.node_id, "invites": jobs.agents.invites()})
                elif method == "DELETE" and len(parts) == 2 and parts[0] == "agent-invites":
                    self._send(200, jobs.agents.revoke_invite(parts[1]))
                elif method == "POST" and (joining or parts == ["agent-invites"]):
                    length = self._upload_length(MAX_REQUEST)
                    data = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(data, dict):
                        raise ValueError("agent onboarding requires a JSON object")
                    if joining:
                        self._send(201, jobs.agents.join(data))
                    else:
                        value = jobs.agents.invite(data.get("hours", 24), data.get("note", ""))
                        # CLI supplies its public URL; the web button can use the request origin.
                        url = str(data.get("url") or (self.headers.get("X-Forwarded-Proto", "http")
                                  + "://" + self.headers.get("Host", ""))).rstrip("/")
                        self._send(201, {**value, "url": url, "node_id": node.node_id,
                                         "prompt": invitation_prompt(url, node.node_id, value["code"])})
                else:
                    self._send(404, {"code": "not_found", "error": "route not found"})
            except (AgentError, AssetUploadError) as error:
                self._send(error.status, {"code": "agent_error", "error": str(error)})
            except ValueError as error:
                self._send(400, {"code": "invalid_request", "error": str(error)})
            return True

        def _agents_post(self, dashboard, body):
            self.close_connection = True
            if not self._authed():
                return
            if self.agent:
                return self._send(403, {"code": "admin_required", "error": "registering agents needs the admin token"})
            try:
                got = self.headers.get("X-Expected-Node-ID")
                if not (got or parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    return self._send(400, {"code": "target_required", "error": "agent registration requires an explicit node identity"})
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("agent registration requires application/json")
                request = json.loads(body)
                if not isinstance(request, dict) or "name" not in request:
                    raise ValueError("agent registration requires a name")
                return self._send(201, jobs.agents.create(request))
            except (AgentError, AssetUploadError) as error:
                return self._send(error.status, {"code": "agent_error", "error": str(error)})
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})

        def _agent_latest(self):
            try:
                return agent_activity(jobs)
            except sqlite3.Error as error:
                log(f"agent activity unreadable: {error}")
                return {}

        def _agent_work(self, name):
            """What an agent is in the middle of: its unfinished jobs (here or on another computer) and the remote
            sessions it holds on this computer's phones."""
            open_jobs = [row["job_id"] for row in jobs.dispatch.queue.rows(("preparing", "queued", "claimed", "blocked"))
                         if row["spec"].get("actor_id") == name]
            for record in jobs.center.targets.rows():
                if (record["execution_node_id"] != jobs.node_id and ((record.get("request") or {}).get("spec") or {}).get("actor_id") == name
                        and record["id"] not in open_jobs):
                    try:
                        if jobs.status(record["id"]).get("state") != "finished":
                            open_jobs.append(record["id"])
                    except Exception:   # an unreadable remote job is reported as possibly running
                        open_jobs.append(record["id"])
            remote = getattr(getattr(jobs, "remote_center", None), "local", None)
            try:
                devices = remote.devices()["devices"] if remote else []
            except Exception:
                devices = []
            sessions = [device["serial"] for device in devices
                        if (device.get("holder") or {}).get("kind") == "remote" and device["holder"].get("operator") == name]
            return {"jobs": open_jobs, "sessions": sessions}

        def _agent_action(self, name, action):
            """Dashboard changes to an agent, with the steer password: archive or bring back, disable (and archive),
            enable, and a new token. Each is recorded with its time and address."""
            self.close_connection = True
            if not self._upload_write_auth(True):
                return
            try:
                data = json.loads(self.rfile.read(self._upload_length(MAX_REQUEST)) or b"{}")
                if not isinstance(data, dict):
                    raise ValueError("agent action requires a JSON object")
                if action == "token":
                    value = jobs.agents.issue_token(name)
                    value.update(node_id=node.node_id)
                elif action == "archive":
                    value = jobs.agents.set_archived(name, data.get("revision"), data.get("archived"))
                elif action == "disable":
                    value = jobs.agents.disable(name, data.get("revision"))
                else:
                    value = jobs.agents.enable(name, data.get("revision"))
                jobs.agents.audit(action if action != "archive" else ("archive" if data.get("archived") else "unarchive"),
                                  name, self.headers.get("CF-Connecting-IP", self.client_address[0]))
                return self._send(201 if action == "token" else 200, value)
            except (AgentError, AssetUploadError) as error:
                return self._send(error.status, {"code": "agent_error", "error": str(error)})
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})

        def _agents_put(self, name, dashboard, body):
            self.close_connection = True
            # The dashboard edits an agent's registration (its tags, a zone) with the steer password.
            if not (self._upload_write_auth(True) if dashboard else self._authed()):
                return
            if dashboard:
                try:
                    body = self.rfile.read(self._upload_length(MAX_REQUEST))
                except AssetUploadError as error:
                    return self._send(error.status, {"code": error.code, "error": str(error)})
            if self.agent and self.agent != name:
                return self._send(403, {"code": "agent_mismatch", "error": "an agent token can only change its own registration"})
            try:
                if not (self.headers.get("X-Expected-Node-ID") or
                        parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    return self._send(400, {"code": "target_required", "error": "agent update requires an explicit node identity"})
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("agent update requires application/json")
                request = json.loads(body)
                if not isinstance(request, dict) or "revision" not in request:
                    raise ValueError("agent update requires a revision")
                if self.agent and ("name" in request or "role" in request or "enabled" in request):
                    return self._send(403, {"code": "role_forbidden",
                                            "error": "agent token cannot modify name, role, or enabled state"})
                return self._send(200, jobs.agents.update(name, request))
            except (AgentError, AssetUploadError) as error:
                return self._send(error.status, {"code": "agent_error", "error": str(error)})
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})

        def _agents_status(self, name, body):
            self.close_connection = True
            if not self._authed():
                return
            if self.agent and self.agent != name:
                return self._send(403, {"code": "agent_mismatch", "error": "an agent token can only report its own status"})
            try:
                if not (self.headers.get("X-Expected-Node-ID") or
                        parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    return self._send(400, {"code": "target_required", "error": "agent status requires an explicit node identity"})
                request = json.loads(body)
                return self._send(200, jobs.agents.post_status(name, request))
            except AgentError as error:
                return self._send(error.status, {"code": "agent_error", "error": str(error)})
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})

        def _export_cache_post(self, jid, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                if not (self.headers.get("X-Expected-Node-ID") or q.get("expected_node_id")):
                    return self._send(400, {"code": "target_required", "error": "export cache cleanup requires an explicit node identity"})
                if set(q) - {"expected_node_id"}:
                    raise ValueError("export cache cleanup has no source or path override")
                length = self._upload_length(1024, 2)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("export cache cleanup requires application/json")
                self.connection.settimeout(10)
                body = self.rfile.read(length)
                if len(body) != length or json.loads(body) != {}:
                    raise ValueError("export cache cleanup requires an empty JSON object")
                jobs._read_meta(jid)
                return self._send(200, {"node_id": node.node_id, **jobs.export_cache.inspect(jid, clear=True)})
            except (ExportError, AssetUploadError) as error:
                return self._send(error.status, error.payload)
            except (KeyError, FileNotFoundError):
                return self._send(404, {"code": "job_not_found", "error": "no such job"})
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})
            except OSError as error:
                return self._send(503, {"code": "export_storage_unavailable", "error": str(error)})

        def _job_discard_post(self, jid, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            if not dashboard and self.agent:
                return self._send(403, {"code": "admin_required", "error": "该操作需要管理员权限"})
            if job_discard_svc is None:
                return self._send(404, {"code": "not_found", "error": "job output discard lives on the center"})
            try:
                length = self._upload_length(MAX_REQUEST, 1)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("discard-output requires application/json")
                self.connection.settimeout(30)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("discard-output request body was interrupted")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("discard-output request must be a JSON object")
                unknown = set(payload) - {"confirm_job_id", "note", "scope", "target_id"}
                if unknown:
                    raise ValueError("unsupported discard-output field(s): " + ", ".join(sorted(unknown)))
                actor = "dashboard" if dashboard else "admin"
                rec = job_discard_svc.discard(
                    jid,
                    payload.get("confirm_job_id"),
                    note=payload.get("note"),
                    actor=actor,
                    scope=payload.get("scope"),
                    target_id=payload.get("target_id"),
                )
                return self._send(200, rec)
            except job_discard.DiscardError as error:
                return self._send(error.status, error.payload)
            except AssetUploadError as error:
                return self._send(error.status, error.payload)
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})
            except (OSError, sqlite3.Error) as error:
                return self._send(503, {"code": "discard_storage_error", "error": str(error)})

        def _job_offload_post(self, jid, dashboard, *, restore=False):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            if not dashboard and self.agent:
                return self._send(403, {"code": "admin_required", "error": "该操作需要管理员权限"})
            if job_discard_svc is None:
                return self._send(404, {"code": "not_found", "error": "job output offload lives on the center"})
            op_name = "restore-output" if restore else "offload-output"
            try:
                length = self._upload_length(MAX_REQUEST, 1)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError(f"{op_name} requires application/json")
                self.connection.settimeout(30)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError(f"{op_name} request body was interrupted")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError(f"{op_name} request must be a JSON object")
                allowed = {"confirm_job_id"} if restore else {"confirm_job_id", "target_id", "note"}
                unknown = set(payload) - allowed
                if unknown:
                    raise ValueError(f"unsupported {op_name} field(s): " + ", ".join(sorted(unknown)))
                actor = "dashboard" if dashboard else "admin"
                req_id = self.headers.get("X-Request-ID")
                if restore:
                    rec = job_discard_svc.start_restore(
                        jid, payload.get("confirm_job_id"), actor=actor, request_id=req_id,
                    )
                else:
                    rec = job_discard_svc.start_offload(
                        jid, payload.get("confirm_job_id"),
                        target_id=payload.get("target_id"), note=payload.get("note"),
                        actor=actor, request_id=req_id,
                    )
                return self._send(202, rec)
            except job_discard.DiscardError as error:
                return self._send(error.status, error.payload)
            except RequestConflict as error:
                return self._send(409, {"code": "request_conflict", "error": str(error)})
            except AssetUploadError as error:
                return self._send(error.status, error.payload)
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})
            except (OSError, sqlite3.Error) as error:
                return self._send(503, {"code": "discard_storage_error", "error": str(error)})

        def _archive_tree_discard_post(self, tree_name, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            if not dashboard and self.agent:
                return self._send(403, {"code": "admin_required", "error": "该操作需要管理员权限"})
            if job_discard_svc is None:
                return self._send(404, {"code": "not_found", "error": "archive cleanup lives on the center"})
            try:
                length = self._upload_length(MAX_REQUEST, 1)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("archive discard requires application/json")
                self.connection.settimeout(30)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("archive discard request body was interrupted")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("archive discard request must be a JSON object")
                unknown = set(payload) - {"confirm_tree_name", "note"}
                if unknown:
                    raise ValueError("unsupported archive discard field(s): " + ", ".join(sorted(unknown)))
                actor = "dashboard" if dashboard else "admin"
                rec = job_discard_svc.discard_archive_tree(
                    tree_name, payload.get("confirm_tree_name"), note=payload.get("note"), actor=actor,
                )
                return self._send(200, rec)
            except job_discard.DiscardError as error:
                return self._send(error.status, error.payload)
            except AssetUploadError as error:
                return self._send(error.status, error.payload)
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})
            except (OSError, sqlite3.Error) as error:
                return self._send(503, {"code": "discard_storage_error", "error": str(error)})

        def _job_cleanup_batch_post(self, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            if not dashboard and self.agent:
                return self._send(403, {"code": "admin_required", "error": "该操作需要管理员权限"})
            if job_discard_svc is None:
                return self._send(404, {"code": "not_found", "error": "job cleanup lives on the center"})
            try:
                length = self._upload_length(MAX_REQUEST, 1)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("cleanup batch requires application/json")
                self.connection.settimeout(30)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("cleanup batch request body was interrupted")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("cleanup batch request must be a JSON object")
                allowed = {"action", "target_id", "job_ids", "archive_trees", "cold_copies", "confirm_count", "note", "scope"}
                unknown = set(payload) - allowed
                if unknown:
                    raise ValueError("unsupported cleanup batch field(s): " + ", ".join(sorted(unknown)))
                actor = "dashboard" if dashboard else "admin"
                rec = job_discard_svc.batch_cleanup(
                    payload.get("action"),
                    job_ids=payload.get("job_ids"),
                    archive_trees=payload.get("archive_trees"),
                    cold_copies=payload.get("cold_copies"),
                    target_id=payload.get("target_id"),
                    confirm_count=payload.get("confirm_count"),
                    note=payload.get("note"),
                    scope=payload.get("scope"),
                    actor=actor,
                    request_id=self.headers.get("X-Request-ID"),
                )
                return self._send(202 if rec.get("action") == "offload" else 200, rec)
            except job_discard.DiscardError as error:
                return self._send(error.status, error.payload)
            except RequestConflict as error:
                return self._send(409, {"code": "request_conflict", "error": str(error)})
            except AssetUploadError as error:
                return self._send(error.status, error.payload)
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})
            except (OSError, sqlite3.Error) as error:
                return self._send(503, {"code": "discard_storage_error", "error": str(error)})

        def _gray_layers_post(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            is_agent = bool(not dashboard and self.agent)
            if jobs.gray_layers is None:
                return self._send(404, {"code": "not_found", "error": "gray layers live on the center"})
            actor = f"agent:{self.agent}" if is_agent else ("dashboard" if dashboard else "admin")
            try:
                if parts == ["gray-layers"]:
                    max_body = gray_layers.MAX_SO_BYTES + (24 << 20)
                    length = self._upload_length(max_body, 1)
                    self.connection.settimeout(120)
                    chunks = []
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(remaining, 1 << 20))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    raw = b"".join(chunks)
                    if len(raw) != length:
                        raise gray_layers.GrayLayerError(400, "upload_incomplete", "gray layer upload body was interrupted")
                    so_bytes, meta = gray_layers.parse_register_request(self.headers, raw)
                    set_default = meta.get("set_default", False)
                    if not isinstance(set_default, bool):
                        raise gray_layers.GrayLayerError(400, "invalid_request", "set_default must be a boolean")
                    if is_agent and set_default:
                        return self._send(403, {"code": "admin_required", "error": "设置默认灰层版本需要管理员权限"})
                    record, created = jobs.gray_layers.register(
                        so_bytes,
                        source_commit=meta.get("source_commit"),
                        layer_id=meta.get("layer_id"),
                        api=meta.get("api"),
                        note=meta.get("note") or "",
                        evidence_jobs=meta.get("evidence_jobs"),
                        filename=meta.get("filename"),
                        set_default=set_default,
                        actor=actor,
                    )
                    return self._send(201 if created else 200, {
                        "schema_version": gray_layers.SCHEMA_VERSION,
                        "node_id": node.node_id,
                        "created": created,
                        "layer": record,
                    })
                if parts == ["gray-layers", "default"]:
                    if is_agent:
                        return self._send(403, {"code": "admin_required", "error": "设置默认灰层版本需要管理员权限"})
                    length = self._upload_length(MAX_REQUEST, 1)
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError("gray-layers/default requires application/json")
                    self.connection.settimeout(30)
                    raw = self.rfile.read(length)
                    if len(raw) != length:
                        raise ValueError("gray-layers/default request body was interrupted")
                    payload = json.loads(raw)
                    if not isinstance(payload, dict) or "layer_id" not in payload:
                        raise ValueError("gray-layers/default requires a JSON object with layer_id (string or null)")
                    unknown = set(payload) - {"layer_id", "note", "api"}
                    if unknown:
                        raise ValueError("unsupported field(s): " + ", ".join(sorted(unknown)))
                    return self._send(200, jobs.gray_layers.set_default(
                        payload["layer_id"],
                        api=payload.get("api"),
                        note=payload.get("note") or "",
                        actor=actor,
                    ))
                return self._send(404, {"code": "not_found", "error": "no such gray-layers write operation"})
            except gray_layers.GrayLayerError as error:
                return self._send(error.status, error.payload)
            except AssetUploadError as error:
                return self._send(error.status, error.payload)
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})

        def _attachment_post(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                if parts != ["research-attachments"]:
                    raise ResearchError(404, "research_operation_not_found", "no such attachment operation")
                if not (self.headers.get("X-Expected-Node-ID") or
                        parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    raise ResearchError(400, "target_required", "attachment upload requires an expected node identity")
                content_type = self.headers.get("Content-Type", "").split(";")[0].strip()
                length = self._upload_length(ATTACHMENT_LIMITS.get(content_type, ATTACHMENT_MAX), 1)
                attachment_id = self.headers.get("X-Attachment-ID", "")
                filename = self.headers.get("X-Filename", "")
                self.connection.settimeout(30)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("attachment upload was interrupted; query the original attachment ID")
                return self._send(201, research.upload_attachment(attachment_id, filename, content_type, raw))
            except (ResearchError, MediaError) as error:
                return self._send(error.status, error.payload)
            except AssetUploadError as error:
                return self._send(error.status, {"code": "invalid_research_request", "error": error.message})
            except (OSError, sqlite3.Error):
                return self._send(503, {"code": "research_storage_error", "error": "attachment save could not be confirmed; query the original ID"})
            except (ValueError, TypeError, OverflowError) as error:
                return self._send(400, {"code": "invalid_research", "error": str(error)})

        def _research_post(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                if len(parts) != 3 or parts[0] != "research-state":
                    raise ResearchError(404, "research_operation_not_found", "no such research write operation")
                if not (self.headers.get("X-Expected-Node-ID") or
                        parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    raise ResearchError(400, "target_required", "research writes require an explicit node identity")
                length = self._upload_length(MAX_RESEARCH_WRITE, 1)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("research writes require application/json")
                self.connection.settimeout(30)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("research body was interrupted; query the original operation ID")
                envelope = json.loads(raw)
                channel, agent = self._channel(dashboard)
                if agent is not None and isinstance(envelope, dict):
                    if envelope.get("actor_label") not in (None, agent):
                        raise ValueError("actor_label is fixed by the agent token; omit it")
                    envelope["actor_label"] = agent
                value = research.write(parts[1], unquote(parts[2]), envelope, channel, agent=agent)
                return self._send(201, value)
            except (ResearchError, MediaError) as e:
                return self._send(e.status, e.payload)
            except AssetUploadError as e:
                return self._send(e.status, {"code": "invalid_research_request", "error": e.message})
            except (OSError, sqlite3.Error):
                return self._send(503, {"code": "research_storage_error", "error": "save could not be confirmed; query the original operation ID"})
            except (ValueError, TypeError, OverflowError) as e:
                return self._send(400, {"code": "invalid_research", "error": str(e)})

        def _result_post(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                adding = len(parts) == 3 and parts[0] == "results" and parts[2] == "supersedes"
                compacting = len(parts) == 3 and parts[0] == "results" and parts[2] == "compact"
                purging = len(parts) == 3 and parts[0] == "results" and parts[2] == "purge-raw"
                signing = len(parts) == 3 and parts[0] == "results" and parts[2] == "redteam-signoff"
                storing = (len(parts) == 4 and parts[0] == "results" and parts[2] == "storage"
                           and parts[3] in ("sync", "move", "delete"))
                if parts not in (["results"], ["result-imports"]) and not (adding or compacting or purging or signing or storing):
                    raise ResultError(404, "result_operation_not_found", "no such result operation")
                if storing and parts[3] in ("move", "delete") and not dashboard and self.agent:
                    raise ResultError(403, "admin_required", "该操作需要管理员权限")
                if signing:
                    self._require_role(
                        dashboard, {"redteam"},
                        "仅 redteam 角色或管理员可提交独立红队签字（严禁 producer 自审）",
                    )
                elif not storing:
                    self._require_role(
                        dashboard, {"producer", "delivery_admin"},
                        "当前角色（如 redteam）无权执行数据登记、精简、替代或清理写操作",
                    )
                if not (compacting or purging or storing or signing) and not (self.headers.get("X-Expected-Node-ID") or
                        parse_qs(urlparse(self.path).query).get("expected_node_id")):
                    raise ResultError(400, "target_required", "result registration requires an expected node identity")
                maximum = MAX_IMPORT_BODY if parts == ["result-imports"] else MAX_RECORD
                length = self._upload_length(maximum, 0 if compacting else 1)
                if length and self.headers.get_content_type() != "application/json":
                    raise ValueError("result writes require application/json")
                self.connection.settimeout(30)
                raw = self.rfile.read(length) if length else b"{}"
                if len(raw) != length and length:
                    raise ValueError("result request body was interrupted; query the original ID")
                payload = json.loads(raw)
                if signing:
                    if redteam_signoff_svc is None:
                        raise ResultError(404, "not_found", "redteam signoff lives on the center")
                    actor = self.agent or ("dashboard" if dashboard else "admin")
                    value = redteam_signoff_svc.signoff(unquote(parts[1]), payload, signer_actor=actor)
                    if requirements_svc is not None:
                        requirements_svc.invalidate_cache(async_refresh=True)
                    if dataset_storage_svc is not None:
                        dataset_storage_svc._all_datasets_cache.invalidate(trigger_async=False)
                    if board is not None and hasattr(board, "_summary_cache"):
                        board._summary_cache.invalidate(trigger_async=False)
                    if value.get("audit_status") == "approved" and dataset_storage_svc is not None:
                        try:
                            dataset_storage_svc.maybe_auto_sync(unquote(parts[1]))
                        except Exception as exc:  # noqa: BLE001
                            log(f"post-signoff auto-sync failed for {parts[1]}: {exc!r}")
                    return self._send(200, value)
                if storing:
                    if not isinstance(payload, dict):
                        raise ValueError("storage request must be a JSON object")
                    mode = parts[3]
                    allowed = {"target_id"} | ({"confirm_result_id"} if mode in ("move", "delete") else set())
                    unknown = set(payload) - allowed
                    if unknown:
                        raise ValueError("unsupported storage field(s): " + ", ".join(sorted(unknown)))
                    if mode == "sync" and not dashboard and self.agent:
                        target_cfg = dataset_storage_svc._by_id.get(payload.get("target_id"))
                        if target_cfg is not None and target_cfg.get("role") in ("replica", "other"):
                            self._require_role(
                                dashboard, {"delivery_admin"},
                                "同步至交付副本目标仅允许 delivery_admin 或管理员执行",
                            )
                        elif getattr(self, "agent_role", None) not in {"producer", "delivery_admin"}:
                            raise ResultError(403, "role_forbidden", "当前角色无权触发冷备存储同步")
                    actor = self.agent or ("dashboard" if dashboard else "admin")
                    value = dataset_storage_svc.start(
                        unquote(parts[1]),
                        payload.get("target_id"),
                        mode,
                        confirm_result_id=payload.get("confirm_result_id"),
                        actor=actor,
                        request_id=self.headers.get("X-Request-ID"),
                    )
                    return self._send(202, value)
                if compacting:
                    actor = self.agent or ("dashboard" if dashboard else "admin")
                    value = dataset_compact_svc.start(
                        unquote(parts[1]), payload, actor=actor, request_id=self.headers.get("X-Request-ID")
                    )
                    return self._send(202, value)
                if purging:
                    if not isinstance(payload, dict):
                        raise ValueError("purge-raw request must be a JSON object")
                    unknown = set(payload) - {"confirm_result_id", "compact_result_id", "note"}
                    if unknown:
                        raise ValueError("unsupported purge-raw field(s): " + ", ".join(sorted(unknown)))
                    is_agent = bool(not dashboard and self.agent)
                    actor = self.agent if is_agent else ("dashboard" if dashboard else "admin")
                    value = dataset_compact_svc.purge_raw(
                        unquote(parts[1]),
                        payload.get("confirm_result_id"),
                        compact_result_id=payload.get("compact_result_id"),
                        actor=actor,
                        note=payload.get("note"),
                        allow_protected=not is_agent,
                    )
                    if dataset_storage_svc is not None:
                        dataset_storage_svc._all_datasets_cache.invalidate(trigger_async=False)
                    if job_discard_svc is not None:
                        job_discard_svc.invalidate_unreferenced_cache(trigger_async=False)
                    if board is not None and hasattr(board, "_summary_cache"):
                        board._summary_cache.invalidate(trigger_async=False)
                    return self._send(200, value)
                if adding:
                    res = results.supersede(unquote(parts[1]), payload)
                    if requirements_svc is not None:
                        requirements_svc.invalidate_cache(async_refresh=True)
                    if dataset_storage_svc is not None:
                        dataset_storage_svc._all_datasets_cache.invalidate(trigger_async=False)
                    if board is not None and hasattr(board, "_summary_cache"):
                        board._summary_cache.invalidate(trigger_async=False)
                    return self._send(200, res)
                actor = self.agent or ("dashboard" if dashboard else "admin")
                value = results.import_report(payload) if parts == ["result-imports"] else results.register(payload, actor=actor)
                is_dataset = bool(
                    (isinstance(payload, dict) and payload.get("dataset"))
                    or (isinstance(value, dict) and (value.get("dataset") or (value.get("manifest") or {}).get("dataset")))
                )
                if parts in (["results"], ["result-imports"]) and is_dataset and redteam_signoff_svc is not None:
                    try:
                        signoff_rec = redteam_signoff_svc.on_dataset_registered(
                            value["result_id"], producer_actor=actor
                        )
                        if signoff_rec is not None:
                            value = {**value, "audit_status": signoff_rec["audit_status"]}
                    except Exception as exc:  # noqa: BLE001
                        log(f"redteam signoff init failed for {value['result_id']}: {exc!r}")
                if parts == ["results"] and dataset_storage_svc is not None:
                    try:
                        dataset_storage_svc.maybe_auto_sync(value["result_id"])
                    except Exception as exc:  # noqa: BLE001
                        log(f"auto-sync check failed for {value['result_id']}: {exc!r}")
                if requirements_svc is not None:
                    requirements_svc.invalidate_cache(async_refresh=True)
                if dataset_storage_svc is not None:
                    dataset_storage_svc._all_datasets_cache.invalidate(trigger_async=False)
                if job_discard_svc is not None:
                    job_discard_svc.invalidate_unreferenced_cache(trigger_async=False)
                if board is not None and hasattr(board, "_summary_cache"):
                    board._summary_cache.invalidate(trigger_async=False)
                return self._send(201, value)
            except ResultError as e:
                body = {"code": e.code, "error": str(e)}
                if getattr(e, "extra", None):
                    body.update(e.extra)
                return self._send(e.status, body)
            except meeting_requirements.RequirementError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except phone_tethering.TetheringError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except RequestConflict as e:
                return self._send(409, {"code": "request_conflict", "error": str(e)})
            except AssetUploadError as e:
                return self._send(e.status, {"code": "invalid_result_request", "error": e.message})
            except (OSError, sqlite3.Error):
                return self._send(503, {"code": "result_storage_error", "error": "registration could not be confirmed; query the original ID"})
            except (ValueError, TypeError, OverflowError) as e:
                return self._send(400, {"code": "invalid_result", "error": str(e)})

        def _verify_stream_blob(self, blob, info):
            try:
                ensure_unchanged(blob)
            except ArtifactChanged:
                if info.get("kind") != "tar.gz" or not info.get("sha256"):
                    raise
                # Concurrent LRU eviction or cache clear unlinks the directory entry (st_nlink -> 0,
                # bumping st_ctime_ns) without changing the open archive inode. Allow only when the
                # inode is unlinked, its identity/size/mtime match, and re-hashing confirms exact sha256.
                st_now = os.fstat(blob.fileno())
                old_stamp = getattr(blob, "artifact_stamp", None)
                if (
                    old_stamp is None
                    or st_now.st_nlink != 0
                    or (st_now.st_dev, st_now.st_ino, st_now.st_mode, st_now.st_size, st_now.st_mtime_ns)
                    != old_stamp[:5]
                ):
                    raise
                refreshed = describe_file(blob, jobs._sha_cache, jobs._out_guard)
                if refreshed["size"] != info["size"] or refreshed["sha256"] != info["sha256"]:
                    raise

        def _stream_out(self, blob, info, q, *, media_type=None, filename=None, extra_headers=None,
                        cache_control="no-store", allow_304=False):
            is_tar = info["kind"] == "tar"
            if not is_tar:
                self._verify_stream_blob(blob, info)
            if "meta" in q:
                return self._send(200, info)
            size, etag = info["size"], info["etag"]
            if "etag" in q and q["etag"][0] != etag:
                return self._send(409, {"code": "output_changed", "error": "输出内容变了，从头下载", **info})
            # Per RFC 9110 §14.2, evaluate If-None-Match before Range processing; omit Content-Length on 304 (§8.6).
            if allow_304 and not is_tar and "offset" not in q:
                quoted_etag = f'"{etag}"'
                if self._etag_matches(self.headers.get("If-None-Match", ""), quoted_etag):
                    self.send_response(304)
                    self.send_header("ETag", quoted_etag)
                    self.send_header("Cache-Control", cache_control)
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    return
            start, end, status = 0, size, 200
            if "offset" in q:  # 分块接口（走 Cloudflare 稳妥，不依赖 Range 头被透传）
                start = int(q["offset"][0])
                length = int((q.get("length") or [OUT_CHUNK_MAX])[0])
                if length < 1:
                    return self._send(416, {"code": "invalid_range", "error": "length must be positive"})
                end = min(size, start + min(length, OUT_CHUNK_MAX))
                if not 0 <= start <= size:
                    return self._send(416, {"code": "invalid_range", "error": "offset 越界", **info})
            else:
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
                ifr = self.headers.get("If-Range", "").strip('" ')
                if m and m.group(0) != "bytes=-" and (not ifr or ifr == etag):
                    a, b = m.groups()
                    if a:
                        start, end = int(a), min(size, int(b) + 1) if b else size
                    else:  # bytes=-N：最后 N 字节
                        start, end = max(0, size - int(b)), size
                    if start >= size or end <= start:
                        return self._send(416, b"", extra={"Content-Range": f"bytes */{size}"})
                    status = 206
            if not is_tar:
                self._verify_stream_blob(blob, info)
            buffered_payload = None
            compressed_alg = None
            raw_len = end - start
            if (not is_tar and raw_len > 0 and raw_len <= (4 << 20)
                    and self.headers.get("X-HG-Compress", "").strip().lower() == "zlib"):
                blob.seek(start)
                parts_buf = []
                need = raw_len
                while need > 0:
                    chunk = blob.read(min(need, 256 << 10))
                    if not chunk:
                        break
                    parts_buf.append(chunk)
                    need -= len(chunk)
                raw_bytes = b"".join(parts_buf)
                if len(raw_bytes) == raw_len:
                    comp = zlib.compress(raw_bytes, level=1)
                    if len(comp) < raw_len:
                        buffered_payload = comp
                        compressed_alg = "zlib"
                    else:
                        buffered_payload = raw_bytes
            wire_len = len(buffered_payload) if buffered_payload is not None else raw_len
            self.send_response(status)
            mime = {"tar": "application/x-tar", "tar.gz": "application/gzip"}.get(info["kind"], "application/octet-stream")
            self.send_header("Content-Type", media_type or mime)
            self.send_header("Content-Length", str(wire_len))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Disposition", "inline" if media_type else f'attachment; filename="{filename}"' if filename else "attachment")
            if media_type:
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", f'"{etag}"')
            if "sha256" in info:
                self.send_header("X-Content-SHA256", info["sha256"])
            self.send_header("X-Total-Size", str(size))
            if compressed_alg is not None:
                self.send_header("X-HG-Compressed", compressed_alg)
                self.send_header("X-HG-Raw-Length", str(raw_len))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end - 1}/{size}")
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            self.end_headers()
            if getattr(self, "_head_only", False):
                return
            if buffered_payload is not None:
                self.wfile.write(buffered_payload)
                return
            if is_tar:
                try:
                    blob.write(self.wfile, start, end)
                except (ValueError, OSError):
                    # Headers already carry Content-Length. A changed member terminates this transfer.
                    self.close_connection = True
                return
            blob.seek(start)
            left = end - start
            while left > 0:
                b = blob.read(min(left, 256 << 10))
                if not b:
                    # Content-Length was already sent: terminate this response
                    # instead of leaving keep-alive clients waiting indefinitely.
                    self.close_connection = True
                    break
                self.wfile.write(b)
                left -= len(b)

        def _requirements_post(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            if requirements_svc is None:
                return self._send(404, {"code": "not_found", "error": "requirements live on the center"})
            try:
                rerunning = len(parts) == 3 and parts[0] == "requirements" and parts[2] == "rerun"
                if parts != ["requirements"] and not rerunning:
                    raise meeting_requirements.RequirementError(404, "not_found", "no such requirement operation")
                if not rerunning:
                    self._require_role(
                        dashboard, {"delivery_admin"},
                        "修改需求看板条目仅允许 delivery_admin 或管理员执行",
                    )
                elif not dashboard and self.agent:
                    req_item = requirements_svc.get(unquote(parts[1]))
                    rerun_cfg = req_item.get("rerun") or {}
                    rkind = rerun_cfg.get("kind")
                    if rkind == "storage":
                        t_cfg = (
                            dataset_storage_svc._by_id.get(rerun_cfg.get("target_id"))
                            if dataset_storage_svc is not None else None
                        )
                        if t_cfg is None or t_cfg.get("role") in dataset_storage.DELIVERY_GATED_ROLES:
                            self._require_role(
                                dashboard, {"delivery_admin"},
                                "经需求看板重跑同步至交付目标仅允许 delivery_admin 或管理员执行",
                            )
                        else:
                            self._require_role(
                                dashboard, {"producer", "delivery_admin"},
                                "当前角色无权经需求看板触发冷备存储同步",
                            )
                    else:
                        self._require_role(
                            dashboard, {"producer", "delivery_admin"},
                            "当前角色无权触发需求看板重跑作业",
                        )
                length = self._upload_length(meeting_requirements.MAX_BODY_BYTES, 0 if rerunning else 1)
                if length and self.headers.get_content_type() != "application/json":
                    raise ValueError("requirement writes require application/json")
                self.connection.settimeout(30)
                raw = self.rfile.read(length) if length else b"{}"
                if length and len(raw) != length:
                    raise ValueError("requirement request body was interrupted")
                payload = json.loads(raw)
                actor = self.agent or ("dashboard" if dashboard else "admin")
                if rerunning:
                    value = requirements_svc.rerun(
                        unquote(parts[1]),
                        payload,
                        actor=actor,
                        request_id=self.headers.get("X-Request-ID"),
                    )
                    return self._send(202, value)
                value = requirements_svc.upsert(payload, actor=actor)
                return self._send(200, value)
            except meeting_requirements.RequirementError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except phone_tethering.TetheringError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except ResultError as e:
                body = {"code": e.code, "error": str(e)}
                if getattr(e, "extra", None):
                    body.update(e.extra)
                return self._send(e.status, body)
            except RequestConflict as e:
                return self._send(409, {"code": "conflict", "error": str(e)})
            except CapacityExceeded as e:
                return self._send(e.status, e.payload)
            except (AssetUploadError, DirectoryError) as e:
                return self._send(e.status, getattr(e, "payload", {"code": "invalid_request", "error": str(e)}))
            except sqlite3.Error:
                return self._send(503, {"code": "node_storage_unavailable", "error": "requirement write could not be confirmed"})
            except ValueError as e:
                return self._send(400, {"code": "invalid_request", "error": str(e)})

        def _tethering_post(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            if tethering_svc is None:
                return self._send(404, {"code": "not_found", "error": "tethering lives on the center"})
            try:
                actor = self.agent or ("dashboard" if dashboard else "admin")
                req_id = self.headers.get("X-Request-ID")
                if parts == ["tethering", "relay", "start"]:
                    return self._send(200, tethering_svc.start_relay(actor=actor))
                if len(parts) == 4 and parts[:2] == ["tethering", "phones"] and parts[3] == "enable":
                    return self._send(202, tethering_svc.enable(unquote(parts[2]), actor=actor, request_id=req_id))
                if len(parts) == 4 and parts[:2] == ["tethering", "phones"] and parts[3] == "disable":
                    return self._send(202, tethering_svc.disable(unquote(parts[2]), actor=actor, request_id=req_id))
                return self._send(404, {"code": "not_found", "error": "no such tethering operation"})
            except phone_tethering.TetheringError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except RequestConflict as e:
                return self._send(409, {"code": "conflict", "error": str(e)})
            except CapacityExceeded as e:
                return self._send(e.status, e.payload)
            except sqlite3.Error:
                return self._send(503, {"code": "node_storage_unavailable", "error": "tethering audit write failed"})
            except ValueError as e:
                return self._send(400, {"code": "invalid_request", "error": str(e)})

        def _requirements_delete(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            if requirements_svc is None:
                return self._send(404, {"code": "not_found", "error": "requirements live on the center"})
            if len(parts) != 2 or parts[0] != "requirements":
                return self._send(404, {"code": "not_found", "error": "no such requirement operation"})
            if not dashboard and self.agent and getattr(self, "agent_role", None) != "delivery_admin":
                return self._send(403, {"code": "role_forbidden", "error": "删除需求看板条目仅允许 delivery_admin 或管理员执行"})
            try:
                return self._send(200, requirements_svc.delete(unquote(parts[1])))
            except meeting_requirements.RequirementError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except phone_tethering.TetheringError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except sqlite3.Error:
                return self._send(503, {"code": "node_storage_unavailable", "error": "requirement delete could not be confirmed"})

        def do_DELETE(self):
            if node_connection_http.handle(self, "DELETE",
                    [p for p in urlparse(self.path).path.split("/") if p], directory, board, MAX_UPLOAD, jobs.center):
                return
            self.agent = None
            if self._agent_onboarding("DELETE"):
                return
            if self._remote("DELETE"):
                return
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            if self._history_read_only(parts):
                return
            if board and parts[:3] == ["dash", "api", "center-export"]:
                return self._center_export("DELETE", [unquote(p) for p in parts[3:]])
            if parts[:1] == ["requirements"]:
                return self._requirements_delete(parts, False)
            if board and parts[:3] == ["dash", "api", "requirements"]:
                return self._requirements_delete(parts[2:], True)
            if self._authed():
                self._send(404, {"code": "not_found", "error": "route not found"})

        # Exporting the center's data by task (更多 → 数据导出). Everything here needs the steer password: it is all
        # the center's data. Downloads are plain GETs (a link), so reads check the cookies only.
        def _center_export(self, method, rest):
            if method == "GET":
                if not board.authed(self):
                    return self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                if not board.steered(self):
                    return self._send(403, {"code": "steer_required", "error": "需要操作口令", "need_steer": True})
            else:
                self.close_connection = True
                if not self._upload_write_auth(True):
                    return
            if exports is None:
                return self._send(404, {"code": "not_found", "error": "只有中心能导出数据"})
            try:
                if method == "GET" and rest == ["tasks"]:
                    return self._send(200, exports.tasks())
                if method == "GET" and not rest:
                    return self._send(200, exports.list())
                if method == "GET" and len(rest) == 1:
                    return self._send(200, exports.get(rest[0]))
                if method == "GET" and len(rest) == 2 and rest[1] == "download":
                    return self._center_export_download(rest[0])
                if method == "POST" and not rest:
                    body = json.loads(self.rfile.read(self._upload_length(64 << 10)) or b"null")
                    return self._send(202, exports.start(body))
                if method == "DELETE" and len(rest) == 1:
                    return self._send(200, exports.delete(rest[0]))
                return self._send(404, {"code": "not_found", "error": "route not found"})
            except CenterExportError as error:
                return self._send(error.status, error.payload())
            except AssetUploadError as error:
                return self._send(error.status, {"code": error.code, "error": str(error)})
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": f"请求不是合法的 JSON：{error}"})

        def _center_export_download(self, eid):
            stream, status = exports.open(eid)
            with stream:
                size, etag = os.fstat(stream.fileno()).st_size, status["sha256"]
                start, end, code = 0, size, 200
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
                if m and m.group(0) != "bytes=-" and self.headers.get("If-Range", etag).strip('" ') == etag:
                    a, b = m.groups()
                    start, end = (int(a), min(size, int(b) + 1) if b else size) if a else (max(0, size - int(b)), size)
                    if start >= size or end <= start:
                        return self._send(416, b"", extra={"Content-Range": f"bytes */{size}"})
                    code = 206
                self.send_response(code)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(end - start))
                self.send_header("Content-Disposition", f'attachment; filename="hgamey-center-{eid}.zip"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", f'"{etag}"')
                self.send_header("X-Content-SHA256", etag)
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end - 1}/{size}")
                self.end_headers()
                if getattr(self, "_head_only", False):
                    return
                stream.seek(start)
                left = end - start
                while left > 0:
                    block = stream.read(min(left, 1 << 20))
                    if not block:
                        self.close_connection = True
                        break
                    self.wfile.write(block)
                    left -= len(block)

        # Previewing a center export before importing it (更多 → 数据导入). The whole dry-run reads this center's
        # data; applying is never done from the web: center_import.py --apply needs the center stopped (it backs up
        # and replaces the three databases), so the page only shows the plan and the exact command to run by hand.
        # Everything here needs the steer password, exactly as 数据导出 does.
        def _center_import(self, method, rest):
            if method == "GET":
                if not board.authed(self):
                    return self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                if not board.steered(self):
                    return self._send(403, {"code": "steer_required", "error": "需要操作口令", "need_steer": True})
            else:
                self.close_connection = True
                if not self._upload_write_auth(True):
                    return
            if exports is None:
                return self._send(404, {"code": "not_found", "error": "只有中心能导入数据"})
            try:
                if method == "GET" and not rest:
                    return self._send(200, {"data_root": jobs.data_root, "jobs_dir": jobs.dir, "node_id": jobs.node_id})
                if method == "POST" and not rest:
                    return self._center_import_preview()
                return self._send(404, {"code": "not_found", "error": "route not found"})
            except AssetUploadError as error:
                return self._send(error.status, {"code": error.code, "error": str(error)})

        def _center_import_preview(self):
            # The uploaded zip goes to a temporary file, is planned without --apply (the dry-run writes nothing to
            # the data root), its report is returned, and the temporary file is removed. Applying stays a hand-run
            # command, printed by the page, that the operator runs after stopping the center.
            length = self._upload_length(MAX_UPLOAD, 1)
            self.connection.settimeout(120)
            fd, path = tempfile.mkstemp(prefix="hgamey-center-import-", suffix=".zip")
            try:
                received = 0
                with os.fdopen(fd, "wb") as out:
                    while received < length:
                        block = self.rfile.read(min(length - received, 1 << 20))
                        if not block:
                            break
                        out.write(block)
                        received += len(block)
                if received != length:
                    return self._send(400, {"code": "upload_incomplete",
                                            "error": f"上传没收全：收到 {received} / 声明 {length} 字节"})
                try:
                    plan = center_import.Plan(path, jobs.data_root)
                except center_import.Refused as refused:
                    return self._send(400, {"code": "import_refused", "error": str(refused),
                                            "refused_code": refused.code, "details": refused.details})
                try:
                    report = plan.report()
                finally:
                    plan.archive.close()
                report["zip"] = None   # a deleted temporary path; the apply command names the operator's own zip
                return self._send(200, report)
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass

        def _history_read_only(self, parts):
            parts = [unquote(p) for p in parts]
            dashboard = parts[:3] == ["dash", "api", "job-sources"]
            if parts[:1] != ["job-sources"] and not dashboard:
                return False
            # The target guard already ran. Never consume a mutation body or
            # allow its leftover bytes to become the next keep-alive request.
            self.close_connection = True
            if dashboard:
                if not board or not board.authed(self):
                    self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
                    return True
            elif not self._authed(allow_ro=True):
                return True
            self._send(405, {"code": "history_read_only", "error": "historical job sources are read-only"},
                       extra={"Allow": "GET", "Connection": "close"})
            return True

        def _channel(self, dashboard):
            """Who is writing: (auth_channel, agent name or None)."""
            if dashboard:
                return "dashboard_steer", None
            agent = getattr(self, "agent", None)
            return ("agent_token", agent) if agent else ("admin_token", None)

        def _upload_write_auth(self, dashboard):
            if not dashboard:
                return self._authed()
            if not board.authed(self):
                self._send(401, {"code": "unauthorized", "error": "需要查看密码"})
            elif self.headers.get("X-HG") != "1":
                self._send(400, {"code": "invalid_request", "error": "请求格式不对"})
            elif not board.steered(self):
                self._send(403, {"code": "steer_required", "error": "需要操作口令", "need_steer": True})
            else:
                return True
            return False

        def _upload_length(self, maximum, minimum=0):
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
                raise AssetUploadError(400, "invalid_upload_length", "a single Content-Length is required; chunked transfer is unsupported")
            length = int(lengths[0])
            if not minimum <= length <= maximum:
                raise AssetUploadError(413, "invalid_upload_length", "upload request exceeds its permitted size")
            return length

        def _upload_post(self, parts, dashboard):
            self.close_connection = True
            if not self._upload_write_auth(dashboard):
                return
            try:
                length = self._upload_length(MAX_MANIFEST)
                if self.headers.get_content_type() != "application/json":
                    raise AssetUploadError(400, "invalid_upload_type", "upload action requires application/json")
                self.connection.settimeout(30)
                body = self.rfile.read(length)
                if len(body) != length:
                    raise AssetUploadError(400, "upload_interrupted", "upload action body was interrupted; query the same ID")
                code, result = uploads.write([unquote(p) for p in parts], json.loads(body or b"{}"))
                return self._send(code, result)
            except AssetUploadError as e:
                return self._send(e.status, e.payload)
            except GameError as e:
                return self._send(e.status, {"error": str(e)})
            except RequestConflict as e:
                return self._send(409, {"code": "conflict", "error": str(e)})
            except (OSError, sqlite3.Error):
                return self._send(503, {"code": "upload_storage_error", "error": "upload could not be confirmed; query the same ID"})
            except ValueError:
                return self._send(400, {"code": "invalid_upload", "error": "invalid upload action"})

        def do_PUT(self):
            # Always close chunk connections, including rejected/unconsumed
            # bodies, so residual file bytes cannot become another HTTP request.
            self.close_connection = True
            if self._remote("PUT"):
                return
            parts = [unquote(p) for p in urlparse(self.path).path.split("/") if p]
            if self._history_read_only(parts):
                return
            dashboard = bool(board and parts[:3] == ["dash", "api", "uploads"])
            if dashboard:
                parts = parts[2:]
            if not self._upload_write_auth(dashboard):
                return
            try:
                if len(parts) != 2 or parts[0] != "uploads":
                    raise AssetUploadError(404, "upload_operation_not_found", "no such upload operation")
                length = self._upload_length(UPLOAD_MAX, 1)
                if self.headers.get_content_type() != "application/octet-stream":
                    raise AssetUploadError(400, "invalid_upload_type", "upload chunk requires application/octet-stream")
                offsets = self.headers.get_all("Upload-Offset", [])
                if len(offsets) != 1 or not re.fullmatch(r"[0-9]{1,20}", offsets[0]):
                    raise AssetUploadError(400, "invalid_upload_offset", "a nonnegative Upload-Offset is required")
                handler, deadline = self, time.monotonic() + 30

                class Body:
                    def read(self, size):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("upload body deadline")
                        handler.connection.settimeout(remaining)
                        return handler.rfile.read1(size)

                return self._send(200, uploads.chunk(parts[1], int(offsets[0]), length, Body()))
            except AssetUploadError as e:
                return self._send(e.status, e.payload)
            except OSError:
                return self._send(503, {"code": "upload_storage_error", "error": "upload could not be confirmed; query the same ID"})

        def _nodes_post(self, parts, dashboard):
            if not self._upload_write_auth(dashboard):
                return
            if not dashboard and self.agent:
                return self._send(403, {"code": "forbidden", "error": "node management requires administrator access"})
            if len(parts) != 2:
                return self._send(404, {"code": "not_found", "error": "join nodes with an invitation"})
            try:
                length = self._upload_length(MAX_REQUEST)
                data = json.loads(self.rfile.read(length) or b"{}")
                return self._send(200, directory.update(unquote(parts[1]), data))
            except (DirectoryError, AssetUploadError) as error:
                return self._send(error.status, {"code": "node_update_error", "error": str(error)})
            except ValueError as error:
                return self._send(400, {"code": "invalid_request", "error": str(error)})

        def do_POST(self):
            if node_connection_http.handle(self, "POST",
                    [p for p in urlparse(self.path).path.split("/") if p], directory, board, MAX_UPLOAD, jobs.center):
                return
            self.agent = None  # a kept-alive connection must not carry the previous request's identity
            if self._agent_onboarding("POST"):
                return
            if self._remote("POST"):
                return
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            if self._history_read_only(parts):
                return
            if parts == ["node", "devices"]:
                return self._device_registry_post(False)
            if board and parts == ["dash", "api", "node", "devices"]:
                return self._device_registry_post(True)
            if board and parts[:3] == ["dash", "api", "center-export"]:
                return self._center_export("POST", [unquote(p) for p in parts[3:]])
            if board and parts[:3] == ["dash", "api", "center-import"]:
                return self._center_import("POST", [unquote(p) for p in parts[3:]])
            if parts == ["node", "runtime", "refresh"]:
                return self._runtime_refresh(False)
            if board and parts == ["dash", "api", "node", "runtime", "refresh"]:
                return self._runtime_refresh(True)
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "export-cache":
                return self._export_cache_post(parts[1], False)
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "discard-output":
                return self._job_discard_post(unquote(parts[1]), False)
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "offload-output":
                return self._job_offload_post(unquote(parts[1]), False, restore=False)
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "restore-output":
                return self._job_offload_post(unquote(parts[1]), False, restore=True)
            if parts == ["jobs", "cleanup", "batch"]:
                return self._job_cleanup_batch_post(False)
            if len(parts) == 3 and parts[0] == "archive-trees" and parts[2] == "discard":
                return self._archive_tree_discard_post(unquote(parts[1]), False)
            if parts == ["export-caches", "clear"]:
                return self._export_cache_clear_all(False)
            if board and len(parts) == 5 and parts[:3] == ["dash", "api", "jobs"] and parts[4] == "export-cache":
                return self._export_cache_post(parts[3], True)
            if board and len(parts) == 5 and parts[:3] == ["dash", "api", "jobs"] and parts[4] == "discard-output":
                return self._job_discard_post(unquote(parts[3]), True)
            if board and len(parts) == 5 and parts[:3] == ["dash", "api", "jobs"] and parts[4] == "offload-output":
                return self._job_offload_post(unquote(parts[3]), True, restore=False)
            if board and len(parts) == 5 and parts[:3] == ["dash", "api", "jobs"] and parts[4] == "restore-output":
                return self._job_offload_post(unquote(parts[3]), True, restore=True)
            if board and parts == ["dash", "api", "jobs", "cleanup", "batch"]:
                return self._job_cleanup_batch_post(True)
            if board and len(parts) == 5 and parts[:3] == ["dash", "api", "archive-trees"] and parts[4] == "discard":
                return self._archive_tree_discard_post(unquote(parts[3]), True)
            if parts[:1] == ["research-attachments"]:
                return self._attachment_post(parts, False)
            if board and parts[:3] == ["dash", "api", "research-attachments"]:
                return self._attachment_post(parts[2:], True)
            if parts[:1] == ["research-state"]:
                return self._research_post(parts, False)
            if board and parts[:3] == ["dash", "api", "research-state"]:
                return self._research_post(parts[2:], True)
            if parts[:1] in (["results"], ["result-imports"]):
                return self._result_post(parts, False)
            if board and parts[:2] == ["dash", "api"] and parts[2:3] in (["results"], ["result-imports"]):
                return self._result_post(parts[2:], True)
            if parts[:1] == ["requirements"]:
                return self._requirements_post(parts, False)
            if board and parts[:3] == ["dash", "api", "requirements"]:
                return self._requirements_post(parts[2:], True)
            if parts[:1] == ["tethering"]:
                return self._tethering_post(parts, False)
            if board and parts[:3] == ["dash", "api", "tethering"]:
                return self._tethering_post(parts[2:], True)
            if parts[:1] == ["gray-layers"]:
                return self._gray_layers_post(parts, False)
            if board and parts[:3] == ["dash", "api", "gray-layers"]:
                return self._gray_layers_post(parts[2:], True)
            if parts[:1] == ["uploads"]:
                return self._upload_post(parts, False)
            if board and parts[:3] == ["dash", "api", "uploads"]:
                return self._upload_post(parts[2:], True)
            if (board and len(parts) == 5 and parts[:3] == ["dash", "api", "agents"]
                    and parts[4] in ("archive", "disable", "enable", "token")):
                return self._agent_action(unquote(parts[3]), parts[4])
            if parts[:1] == ["nodes"]:
                return self._nodes_post(parts, False)
            if board and parts[:3] == ["dash", "api", "nodes"]:
                return self._nodes_post(parts[2:], True)
            if board and len(parts) == 4 and parts[:3] == ["dash", "api", "agents"]:
                return self._agents_put(unquote(parts[3]), True, None)
            if (board and len(parts) == 5 and parts[:3] == ["dash", "api", "jobs"]
                    and parts[4] == "reset" and jobs.center.remote(parts[3])):
                if not self._upload_write_auth(True):
                    return
                try:
                    data = json.loads(self.rfile.read(self._upload_length(MAX_REQUEST)))
                    result = jobs.reset_queue(parts[3], data.get("note"))
                    return self._send(202 if result.get("pending") else 200, result)
                except (DirectoryError, AssetUploadError) as error:
                    return self._send(error.status, {"error": str(error)})
                except ValueError as error:
                    return self._send(400, {"error": str(error)})
                except sqlite3.Error as error:
                    return self._send(503, {"code": "storage_commit_unconfirmed", "error": str(error)})
            if board and len(parts) == 4 and parts[:3] == ["dash", "api", "job-steer"]:
                if not board.steered(self):
                    return self._send(403, {"code": "steer_required", "error": "需要操控密码才能给作业留言"})
                if self.headers.get("X-HG") != "1" or "application/json" not in self.headers.get("Content-Type", ""):
                    return self._send(400, {"code": "invalid_request", "error": "请求格式不对"})
                try:
                    jobs.path(parts[3])
                except KeyError:
                    return self._send(404, {"code": "job_not_found", "error": "no such job"})
                n = int(self.headers.get("Content-Length", 0))
                if n > 4096:
                    return self._send(413, {"code": "request_too_large", "error": "太大"})
                code, result = job_steer.post(jobs, parts[3], self.rfile.read(n) if n else b"", "dash")
                return self._send(code, result)
            if board and len(parts) == 5 and parts[:3] == ["dash", "api", "approvals"]:
                if not board.steered(self):
                    return self._send(403, {"code": "steer_required", "error": "需要操控密码才能审批"})
                # 与 dash 其他写操作同一防跨站口径: 自定义头 + JSON(跨站表单发不出这两样)
                if self.headers.get("X-HG") != "1" or "application/json" not in self.headers.get("Content-Type", ""):
                    return self._send(400, {"code": "invalid_request", "error": "请求格式不对"})
                try:
                    jobs.path(parts[3])
                except KeyError:
                    return self._send(404, {"code": "approval_not_found", "error": "no such approval"})
                n = int(self.headers.get("Content-Length", 0))
                if n > 4096:
                    return self._send(413, {"code": "request_too_large", "error": "太大"})
                code, result = job_approvals.decide(jobs, parts[3], parts[4], self.rfile.read(n) if n else b"", "dash")
                return self._send(code, result)
            if board and parts[:1] == ["dash"]:
                n = int(self.headers.get("Content-Length", 0))
                if n > (256 << 10):
                    self.close_connection = True
                    return self._send(413, {"code": "request_too_large", "error": "太大"})
                try:
                    return board.handle_post(self, parts, self.rfile.read(n) if n else b"")
                except Exception as e:  # noqa: BLE001
                    log(f"dash POST {self.path} 出错: {e!r}")
                    return self._send(500, {"code": "internal_error", "error": "dash 内部错误"})
            if not self._authed(allow_ro=parts == ["mcp"]):
                return
            try:
                if len(parts) == 3 and parts[:2] == ["node", "executions"]:
                    if self.agent:
                        return self._send(403, {"code": "forbidden", "error": "execution intake requires the node connection"})
                    request = json.loads(self.headers.get("X-Execution", "{}"))
                    check_fit(request["spec"], jobs.dispatch.queue.capacity())
                    return self._send(200, jobs.accept(request, self._body(),
                        self.headers.get("X-Request-ID"), job_id=parts[2]))
                if parts[:1] == ["games"]:
                    if not 0 <= int(self.headers.get("Content-Length", 0)) <= MAX_MANIFEST:
                        self.close_connection = True
                        return self._send(413, {"code": "request_too_large", "error": "game request exceeds 64 KiB"})
                    if "application/json" not in self.headers.get("Content-Type", ""):
                        self.close_connection = True
                        return self._send(400, {"code": "invalid_request", "error": "game request requires application/json"})
                    code, result = games.write([unquote(p) for p in parts], json.loads(self._body() or b"{}"),
                                               self.headers.get("X-Request-ID"))
                    return self._send(code, result)
                if len(parts) == 4 and parts[0] == "jobs" and parts[2:] == ["execution", "reconcile"]:
                    if int(self.headers.get("Content-Length", 0)) > MAX_REQUEST:
                        self.close_connection = True
                        return self._send(413, {"code": "request_too_large", "error": "execution reconciliation exceeds 64 KiB"})
                    if "application/json" not in self.headers.get("Content-Type", ""):
                        return self._send(400, {"code": "invalid_request", "error": "execution reconciliation requires application/json"})
                    data = json.loads(self._body() or b"{}")
                    if not isinstance(data, dict) or set(data) - {"force"}:
                        raise ValueError("execution reconciliation accepts only a force boolean")
                    return self._send(200, jobs.reconcile_execution(parts[1], force=data.get("force", False)))
                if len(parts) == 4 and parts[0] == "jobs" and parts[2:] == ["deployment", "recover"]:
                    if not 0 <= int(self.headers.get("Content-Length", 0)) <= MAX_REQUEST:
                        self.close_connection = True
                        return self._send(413, {"code": "request_too_large", "error": "deployment recovery request exceeds 64 KiB"})
                    if "application/json" not in self.headers.get("Content-Type", ""):
                        self.close_connection = True
                        return self._send(400, {"code": "invalid_request", "error": "deployment recovery requires application/json"})
                    return self._send(200, jobs.deployments.recover(parts[1], json.loads(self._body() or b"{}"),
                                                                   self.headers.get("X-Request-ID")))
                if len(parts) == 4 and parts[0] == "jobs" and parts[2] == "session" and parts[3] in {"actions", "recover"}:
                    if int(self.headers.get("Content-Length", 0)) > MAX_REQUEST:
                        self.close_connection = True
                        return self._send(413, {"code": "request_too_large", "error": "session action exceeds 64 KiB"})
                    if "application/json" not in self.headers.get("Content-Type", ""):
                        return self._send(400, {"code": "invalid_request", "error": "session action requires application/json"})
                    action = json.loads(self._body())
                    if not isinstance(action, dict):
                        raise ValueError("session action must be a JSON object")
                    if parts[3] == "recover":
                        if action:
                            raise ValueError("session recovery body must be an empty object; source paths and serial are derived by the node")
                        return self._send(200, jobs.recover_session(parts[1], self.headers.get("X-Request-ID")))
                    return self._send(200, jobs.session(parts[1], action=action))
                if parts == ["jobs"]:
                    # Refuse an unavailable guarantee before reading a potentially large upload.
                    try:
                        spec = json.loads(self.headers.get("X-Job", "{}"))
                        if isinstance(spec, dict) and spec.get("bin") == "dataset_storage":
                            self.close_connection = True
                            return self._send(403, {
                                "code": "internal_bin_forbidden",
                                "error": "dataset_storage 作业只能通过 /results/<id>/storage/{sync,move,delete} 接口发起",
                            })
                        if self.agent and isinstance(spec, dict):
                            if spec.get("actor_id") not in (None, self.agent):
                                raise ValueError("actor_id is fixed by the agent token; omit it")
                            spec["actor_id"] = self.agent
                        require_policy(spec)
                        _job_time_budget(spec)
                        _job_disk_guard(spec)
                        _job_host_slots(spec)
                        job_priority(spec)
                        validate_device_job(spec, typed_recovery=device_access(spec) == "recovery" and "device_binding" in spec)
                        if "device_binding" in spec and not (self.headers.get("X-Expected-Node-ID") or
                                parse_qs(urlparse(self.path).query).get("expected_node_id")):
                            self.close_connection = True
                            return self._send(400, {"code": "target_required", "error": "bound jobs require an explicit node identity"})
                        if "inputs" in spec:
                            job_inputs.validate(spec["inputs"], node.node_id)
                        key = self.headers.get("X-Request-ID")
                        if key is not None:
                            key = jobs.dispatch.request_key(key)
                        selection = None
                        if key is None or (jobs.center.targets.by_request(key) is None
                                           and jobs.dispatch.queue.by_request(key) is None):
                            selection = jobs.center.select_request(spec)
                            if selection[0] == jobs.node_id:
                                check_fit(selection[1]["spec"], jobs.dispatch.queue.capacity())
                                jobs.programs.require_session(selection[1]["spec"])
                        target = selection[0] if selection else (jobs.center.targets.by_request(key) or {}).get("execution_node_id")
                        size = int(self.headers.get("Content-Length", 0))
                        if target not in (None, jobs.node_id) and size > REMOTE_UPLOAD:
                            raise UploadError(413, "input_too_large", f"发往其他电脑的作业，随作业上传的输入最多 "
                                              f"{REMOTE_UPLOAD >> 20} MiB，这次 {size / (1 << 20):.1f} MiB；拆成几个作业分批传")
                    except (ValueError, CapacityExceeded):
                        self.close_connection = True
                        raise
                body = self._body()
                if parts == ["mcp"]:
                    return self._mcp(body)
                if parts == ["agents"]:
                    return self._agents_post(False, body)
                if parts == ["jobs"]:
                    return self._send(200, jobs.start(spec, body, request_id=self.headers.get("X-Request-ID"),
                                                     selection=selection))
                if parts == ["admin", "restart"]:  # 交给外层守护循环重新拉起（加载新代码）
                    self._send(200, {"restarting": True})
                    self._restart()
                    return
                if len(parts) == 4 and parts[0] == "jobs" and parts[2] == "approvals":
                    # 审批只由人做: 只读 token 和 agent token(外部 agent 不能批自己作业里的付款)一律拒绝
                    if self.ro or self.agent:
                        return self._send(403, {"code": "forbidden", "error": "approvals are decided by people: admin token or dashboard steer only"})
                    jobs.path(parts[1])  # validates the job id
                    via = self.headers.get("X-Approval-Via") or ""
                    who = via if via in ("telegram", "cli") else "admin"
                    code, result = job_approvals.decide(jobs, parts[1], parts[3], body, who)
                    return self._send(code, result)
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "steer":
                    # 人工留言: 和审批一样只由人发(只读 token、agent token 拒绝)
                    if self.ro or self.agent:
                        return self._send(403, {"code": "forbidden", "error": "steering messages come from people: admin token or dashboard steer only"})
                    jobs.path(parts[1])
                    via = self.headers.get("X-Approval-Via") or ""
                    code, result = job_steer.post(jobs, parts[1], body, via if via in ("telegram", "cli") else "admin")
                    return self._send(code, result)
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] in {"cancel", "kill"}:
                    data = json.loads(body or b"{}")
                    if not isinstance(data, dict):
                        raise ValueError("cancel body must be an object")
                    receipt = jobs.cancel(parts[1], force=True if parts[2] == "kill" else data.get("force", False))
                    if parts[2] == "kill":
                        receipt["killed"] = receipt["accepted"]
                    code = (202 if receipt.get("pending") else
                            409 if not receipt["accepted"] and receipt["job"]["state"] == "running" else 200)
                    return self._send(code, receipt)
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] in {"session-pause", "session-resume"}:
                    return self._session_pause_post(parts[1], parts[2] == "session-pause")
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] in {"pause", "resume"}:
                    try:
                        row = jobs.dispatch.queue.set_paused(parts[1], parts[2] == "pause")
                    except ValueError as error:
                        return self._send(409, {"code": "pause_unsupported", "error": str(error)})
                    if row is None:
                        return self._send(404, {"code": "job_not_found", "error": "no such job"})
                    return self._send(200, {"node_id": node.node_id, "job_id": parts[1],
                                            "paused": bool(row["paused"]), "state": row["state"]})
                if len(parts) == 3 and parts[0] == "agents" and parts[2] == "status":
                    return self._agents_status(parts[1], body)
                if len(parts) == 3 and parts[0] == "agents" and parts[2] == "checkin":
                    # Checking in moves the agent's unread position, so only the agent itself does it.
                    if self.agent != parts[1]:
                        return self._send(403, {"code": "agent_token_required",
                                                "error": "check in with this agent's own token (get an invite, then pf-node join)"})
                    try:
                        request = json.loads(body or b"{}")
                        if not isinstance(request, dict):
                            raise ValueError("checkin body must be an object")
                        return self._send(200, agent_duties.checkin(jobs, parts[1], rules=request.get("rules") is True))
                    except AgentError as error:
                        return self._send(error.status, {"code": "agent_error", "error": str(error)})
                if len(parts) == 3 and parts[0] == "agents" and parts[2] == "token":
                    if self.agent:
                        return self._send(403, {"code": "admin_required", "error": "issuing agent tokens needs the admin token"})
                    try:
                        return self._send(201, jobs.agents.issue_token(parts[1]))
                    except AgentError as error:
                        return self._send(error.status, {"code": "agent_error", "error": str(error)})
                if len(parts) == 2 and parts[0] == "agents":
                    return self._agents_put(parts[1], False, body)
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "reset":
                    if self.agent:
                        row = jobs.dispatch.queue.get(parts[1])
                        remote_job = jobs.center.remote(parts[1])
                        spec = remote_job["request"]["spec"] if remote_job else row["spec"] if row else {}
                        owner = spec.get("actor_id")
                        if spec.get("research_id") and getattr(jobs, "research", None) is not None:
                            try:
                                owner = jobs.research.get("research", spec["research_id"])["data"].get("owner") or owner
                            except ValueError:
                                pass
                        if owner != self.agent:
                            return self._send(403, {"code": "owner_required", "error": "reset needs the task owner or admin token"})
                    data = json.loads(body or b"{}")
                    if not isinstance(data, dict):
                        raise ValueError("reset body must be an object")
                    result = jobs.reset_queue(parts[1], data.get("note"))
                    return self._send(202 if result.get("pending") else 200, result)
            except RegistryError as e:
                return self._send(e.status, e.payload)
            except ServiceDraining as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except (DirectoryError, GameError) as e:
                return self._send(e.status, {"error": str(e), **({"code": e.code} if getattr(e, "code", None) else {})})
            except sqlite3.Error as e:
                jobs.dispatch.last_error = f"{type(e).__name__}: {e}"
                return self._send(503, {"code": "storage_commit_unconfirmed", "error": "job storage commit could not be confirmed; query job and queue before retrying"})
            except (SessionError, DeploymentError) as e:
                return self._send(e.status, e.payload)
            except (KeyError, FileNotFoundError):
                return self._send(404, {"code": "job_not_found", "error": "no such job"})
            except RequestConflict as e:
                return self._send(409, {"code": "conflict", "error": str(e)})
            except UploadError as e:
                return self._send(e.status, {"code": e.code, "error": str(e)})
            except (CapacityExceeded, ProgramCompatibilityError, center_disk_gate.CenterDiskLow) as e:
                return self._send(e.status, e.payload)
            except (ValueError, tarfile.TarError) as e:
                return self._send(400, {"code": "invalid_request", "error": str(e)})
            self._send(404, {"code": "not_found", "error": "not found"})

        def _mcp(self, body):
            try:
                msg = json.loads(body)
            except ValueError:
                return self._send(400, rpc_error(None, -32700, "parse error"))
            allow = MCP_RO if self.ro else MCP_ALLOW
            out = ([r for r in (mcp.handle(m, allow) for m in msg) if r] if isinstance(msg, list)
                   else mcp.handle(msg, allow))
            if not out:
                return self._send(202, b"")
            extra = {}
            if isinstance(msg, dict) and msg.get("method") == "initialize":
                extra["Mcp-Session-Id"] = uuid.uuid4().hex
            self._send(200, out, extra=extra)

    return H


def argument_parser():
    def bounded_int(low, high):
        def parse(value):
            number = int(value)
            if not low <= number <= high:
                raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
            return number
        return parse

    def history_path(value):
        if not os.path.isabs(value):
            raise argparse.ArgumentTypeError("history roots configuration must be an absolute path")
        return value

    ap = argparse.ArgumentParser()
    ap.add_argument("--phonefarm", default=os.path.expanduser("~/node/phonefarm"), help="phonefarm 根目录（含 phonefarm 可执行）")
    ap.add_argument("--game-opt-loop", default=os.path.expanduser("~/node/game_opt_loop"), help="game_opt_loop 仓库目录（含 game_opt_loop 可执行），与 phonefarm 同级")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1 仅本机；0.0.0.0 或具体内网地址对外）")
    ap.add_argument("--port", type=bounded_int(0, 65535), default=8765)
    ap.add_argument("--data-dir", help="独立运行数据根；新任务写到其中jobs/，不自动搬迁旧_jobs")
    ap.add_argument("--max-running", type=bounded_int(1, 64), default=2, help="宿主队列并发上限（含待核查的资源保留），默认2")
    ap.add_argument("--host-capacity", help="管理员宿主调度容量 JSON 文件（最多4KiB）；省略沿用SQL配置，首次按max-running初始化CPU slots")
    ap.add_argument("--worker-prefix", help="管理员安装的固定worker目录；共用PF环境，不启用contained准入")
    ap.add_argument("--contained-phonefarm", action="store_true",
                    help="phonefarm 作业一律经 --worker-prefix 的固定 worker 跑在独立作业用户下(contained); "
                         "作业用户读不到本服务的密钥文件、碰不到本进程内存, 也就要不到审批签名")
    ap.add_argument("--history-roots", type=history_path, help="旧作业只读来源的绝对配置路径（hgamey/job-history@1，最多64KiB）")
    ap.add_argument("--export-cache-root", help="当前作业目录导出的独立绝对缓存根；省略保留旧布局，不迁移原件或游戏资源")
    ap.add_argument("--export-cache-max-bytes", type=bounded_int(0, 1 << 50), default=DEFAULT_EXPORT_CACHE_MAX_BYTES,
                    help="目录导出缓存总大小上限（字节，默认 4 GiB）；超限时按最近最少使用自动淘汰旧缓存")
    ap.add_argument("--admit-min-free-gib", type=bounded_int(0, 1 << 20), default=40,
                    help="中心数据盘剩余低于此值（GiB，默认 40）时拒收新的采集/压缩等写数据作业（507 center_disk_low）；0 关闭。"
                         "dataset_storage、job_offload 等腾空间作业不受限")
    ap.add_argument("--auto-offload-below-gib", type=bounded_int(0, 1 << 20), default=0,
                    help="中心数据盘剩余低于此值（GiB）时，自动按登记时间从旧到新把现行精简数据集迁到冷存储，并删副本；0 关闭（默认）")
    ap.add_argument("--auto-offload-interval-s", type=bounded_int(30, 86400), default=600)
    ap.add_argument("--auto-offload-cold", default="cold-500g")
    ap.add_argument("--auto-offload-replica", default="office-win")
    ap.add_argument("--require-device-binding", action="store_true", help="拒绝缺少 device_binding 的设备访问任务（多设备纪律）")
    ap.add_argument("--canonical-host", help="对外正式域名；浏览器访问其它公网域名的 / 与 /dash 页面时 308 跳到这里，API、POST 和带 Authorization 的请求不跳")
    ap.add_argument("--experiments-url", default=os.environ.get("HGAMEY_EXPERIMENTS_URL") or job_experiment.DEFAULT_URL,
                    help="实验仓库地址；bin experiment 的任务按提交号从这里取代码")
    ap.add_argument("--dataset-archive", help="数据集存档目录；数据集清单里 archive:<相对路径> 的文件从这里读，不设则这类文件下载报 409")
    ap.add_argument("--dataset-storage-config", help="中心额外的存储目标配置文件绝对路径（hgamey/dataset-storage@1，仅存中心机，不进仓库）")
    ap.add_argument("--gnirehtet-bin", help="手机反向网络共享 gnirehtet 可执行文件路径（可选，默认自动探测 PATH 或 ~/gnirehtet/gnirehtet）")
    ap.add_argument("--gnirehtet-service", default=phone_tethering.DEFAULT_SERVICE,
                    help="中心机用户级 systemd relay 服务名（默认 gnirehtet-relay.service）")
    ap.add_argument("--gnirehtet-port", type=bounded_int(1, 65535), default=phone_tethering.DEFAULT_PORT,
                    help="gnirehtet relay 监听端口（默认 31416）")
    return ap


def _has_known_local_devices(fleet):
    """True when this node has previously seen local devices on disk (`_fleet/seen.json`, zero subprocesses)."""
    return bool(getattr(fleet, "_last_seen", None))


def _warmup_fleet_async(fleet, log_fn=None):
    """Trigger a one-shot non-blocking metadata warmup when known local devices exist on disk."""
    if fleet is None or not _has_known_local_devices(fleet):
        return False
    warmup = getattr(fleet, "warmup_once", None)
    if not callable(warmup):
        return False
    try:
        return bool(warmup())
    except Exception as e:  # noqa: BLE001 - optional startup warmup must never block or fail startup
        if log_fn is not None:
            log_fn(f"冷启动 fleet 预热跳过: {type(e).__name__}: {e}")
        return False


def main():
    ap = argument_parser()
    a = ap.parse_args()
    try:
        history_sources = load_history_config(a.history_roots)
        host_capacity = read_host_capacity(a.host_capacity)
        jobs_root = os.path.join(os.path.abspath(a.data_dir or a.phonefarm), "jobs" if a.data_dir else "_jobs")
        validate_export_cache_root(a.export_cache_root, jobs_root, history_sources)
        dataset_archive = SafeRoot(a.dataset_archive) if a.dataset_archive else None
        if a.dataset_storage_config:
            dataset_storage.load_storage_config(a.dataset_storage_config)
    except (OSError, ValueError) as error:
        ap.error(str(error))
    # 兼容直接 shell 后台启动：继承的 SIGINT 忽略态会穿过 exec，让作业收不到停止信号。
    # 装回 Python 处理器后，子进程 exec 会将它重置为默认。
    signal.signal(signal.SIGINT, signal.default_int_handler)
    token = os.environ.get("PHONEFARM_NODE_TOKEN", "")
    if len(token) < 32:
        sys.exit("PHONEFARM_NODE_TOKEN 未设置或太短（至少 32 字符）")
    root = os.path.abspath(a.phonefarm)
    gol = os.path.abspath(a.game_opt_loop)
    bins = {"phonefarm": (os.path.join(root, "phonefarm"), root),  # 名字 → (可执行, 工作目录)
            "game_opt_loop": (os.path.join(gol, "game_opt_loop"), gol),
            "adb": (os.environ.get("ADB_BIN") or shutil.which("adb") or "adb", root), "devlock": (os.path.join(root, "tools", "devlock"), root),
            # 仅安装 dash/steer 凭据，不发布代码。
            "install_secrets": (sys.executable, os.path.dirname(root)),
            # 节点自己下载 APK 并装到手机（大安装包不经开发机）
            "fetch_apk": (os.path.join(os.path.dirname(os.path.abspath(__file__)), "fetch_apk.sh"), os.path.dirname(root)),
            # 实验仓库里的脚本；解释器和工作目录在准备时按固定的提交确定
            "experiment": (sys.executable, root),
            # 中心数据集精简作业；调用 HGamey/experiments 的 export_compact 与 release
            "dataset_compact": (sys.executable, os.path.dirname(os.path.abspath(__file__))),
            # 中心数据集存储同步与挪动作业（局域网副本、冷存储）
            "dataset_storage": (sys.executable, os.path.dirname(os.path.abspath(__file__))),
            "job_offload": (sys.executable, os.path.dirname(os.path.abspath(__file__))),
            # 中心本机手机反向网络共享开关作业（带设备写租约）
            "phone_tethering": (sys.executable, os.path.dirname(os.path.abspath(__file__)))}
    if a.contained_phonefarm and not a.worker_prefix:
        ap.error("--contained-phonefarm 需要 --worker-prefix(管理员安装的固定 worker)")
    jobs = Jobs(root, bins, data_dir=a.data_dir, max_running=a.max_running, worker_prefix=a.worker_prefix,
                host_capacity=host_capacity, history_sources=history_sources, export_cache_root=a.export_cache_root,
                export_cache_max_bytes=a.export_cache_max_bytes, admit_min_free_bytes=a.admit_min_free_gib << 30,
                require_device_binding=a.require_device_binding,
                experiment_url=a.experiments_url, dataset_archive=dataset_archive,
                dataset_storage_config=a.dataset_storage_config,
                gnirehtet_bin=a.gnirehtet_bin, gnirehtet_service=a.gnirehtet_service,
                gnirehtet_port=a.gnirehtet_port)
    if a.contained_phonefarm:
        if jobs.worker_entry is None:
            ap.error("--worker-prefix 的 worker 不支持 jobs.execution-reconcile-v1, 不能跑 contained")
        jobs.contained_phonefarm = True
    job_approvals.SIGNER = approval_sign.make(log)  # 审批决定由本服务签名(私钥只在内存)
    fleet = FleetState(root, None, os.path.join(jobs.data_root, "_dash", "screens"), lease_state=jobs.leases,
                       cleanup_log=os.path.join(jobs.data_root, "_fleet", "cleanups.jsonl"),
                       seen_log=os.path.join(jobs.data_root, "_fleet", "seen.json"))
    board = None
    if dash and not jobs.connection:
        try:
            board = dash.Dash(root, gol, jobs.dir, jobs=jobs, fleet=fleet,
                              lan_plain=a.host not in ("127.0.0.1", "::1", "localhost"))
        except Exception as e:  # noqa: BLE001
            log(f"dash 起不来，/dash 不可用: {e!r}")
    remote = None
    if node_remote:
        try:
            from remote_owner import PFRemote
            pf_exe, pf_cwd = jobs.leases.bins["phonefarm"]
            owner_backend = PFRemote(pf_exe, pf_cwd, jobs.leases.env,
                                     os.path.join(jobs.data_root, "_remote"))
            owner_backend.env.setdefault("ADB_BIN", bins["adb"][0] if os.path.isfile(bins["adb"][0])
                                         else shutil.which("adb", path=owner_backend.env.get("PATH")) or "adb")
            remote = node_remote.Remote(node_remote.storage_from_leases(jobs.leases),
                adb=owner_backend.env.get("ADB_BIN", bins["adb"][0]),
                hdc=owner_backend.env.get("HDC_BIN") or shutil.which("hdc", path=owner_backend.env.get("PATH")),
                backend=owner_backend)
        except Exception as e:  # noqa: BLE001
            log(f"node_remote 起不来，/remote 不可用: {e!r}")
    if board is not None and remote is not None:
        if hasattr(board, "set_remote"):
            board.set_remote(remote)
        else:
            board.remote = remote
    srv = GracefulThreadingHTTPServer((a.host, a.port), make_handler(McpChild(root), jobs, token, board, fleet=fleet,
                                                                     remote=remote, canonical_host=a.canonical_host))
    if a.auto_offload_below_gib and getattr(jobs, "dataset_storage", None) is not None:
        dataset_offload.start_thread(jobs.dataset_storage, low_gib=a.auto_offload_below_gib,
                                     interval_s=a.auto_offload_interval_s, log=log,
                                     cold_id=a.auto_offload_cold, replica_id=a.auto_offload_replica)
        log(f"auto-offload on: below {a.auto_offload_below_gib} GiB free move oldest compact datasets "
            f"{a.auto_offload_replica}->{a.auto_offload_cold}, every {a.auto_offload_interval_s}s")
    connector = None
    if jobs.connection:
        from node_connector import NodeConnector, LocalHTTP, just_joined
        connector = NodeConnector(jobs.connection, LocalHTTP(f"http://127.0.0.1:{srv.server_port}", token, jobs.node_id,
                                                             sample=just_joined(jobs.data_root)))
        connector.start()
    _warmup_fleet_async(fleet, log_fn=log)
    log(f"节点服务 {a.host}:{srv.server_port}  /mcp({len(MCP_ALLOW)} 工具)  /jobs({', '.join(sorted(bins))})"
        f"  entry={os.path.abspath(__file__)}  phonefarm={root}"
        f"  data_root={jobs.data_root}  jobs_root={jobs.dir}  node_id={jobs.node_id}")

    shutdown_started_at = [None]

    def handle_shutdown(signum, _frame):
        if srv.shutting_down.is_set():
            return
        shutdown_started_at[0] = time.monotonic()
        srv.shutting_down.set()
        log(f"收到信号 {signum}，停止接收新请求并等待准备中任务落盘…")
        threading.Thread(target=srv.shutdown, daemon=True, name="http-shutdown").start()

    old_sigterm = signal.signal(signal.SIGTERM, handle_shutdown)
    try:
        srv.serve_forever(poll_interval=SERVE_POLL_INTERVAL_S)
    finally:
        signal.signal(signal.SIGTERM, old_sigterm)
        srv.shutting_down.set()
        started = shutdown_started_at[0] if shutdown_started_at[0] is not None else time.monotonic()
        shutdown_deadline = started + SHUTDOWN_BUDGET_S
        intake_timeout = min(
            INTAKE_DRAIN_CAP_S,
            max(0.0, (shutdown_deadline - RESPONSE_FLUSH_CAP_S - 0.5) - time.monotonic()),
        )
        drained_intake = jobs.dispatch.drain_intake(timeout=intake_timeout)
        if not drained_intake:
            # Atomically prevent any new launch handoff from starting while checking
            # whether the dispatcher is already mid-handoff (holding intake.lock).
            if jobs.dispatch.begin_close():
                launch_timeout = max(1.0, (shutdown_deadline + 2.0) - time.monotonic())
                if not jobs.dispatch.close(timeout=launch_timeout):
                    log(f"警告：停机等待在途启动交接超时（{launch_timeout:.1f}s），继续退出")
                else:
                    post_launch_intake = max(0.0, (shutdown_deadline - 1.0) - time.monotonic())
                    drained_intake = jobs.dispatch.drain_intake(timeout=post_launch_intake)
                    if drained_intake:
                        response_timeout = min(RESPONSE_FLUSH_CAP_S, max(0.0, (shutdown_deadline + 2.0) - time.monotonic()))
                        if not srv.drain_active_requests(timeout=response_timeout):
                            log(f"警告：停机等待在途 HTTP 响应超时（{response_timeout:.1f}s），继续退出")
                    else:
                        log(f"警告：停机等待准备中任务超时（{post_launch_intake:.1f}s），继续退出")
            else:
                log(f"警告：停机等待准备中任务超时（{intake_timeout:.1f}s），继续退出")
                if not jobs.dispatch.close(timeout=0.5):
                    log("警告：停机等待调度线程结束超时（0.5s），继续退出")
        else:
            response_timeout = min(RESPONSE_FLUSH_CAP_S, max(0.0, shutdown_deadline - time.monotonic()))
            if not srv.drain_active_requests(timeout=response_timeout):
                log(f"警告：停机等待在途 HTTP 响应超时（{response_timeout:.1f}s），继续退出")
            # Intake is drained (no stuck prepare holding intake.lock); prevent new
            # launches and give any already-started handoff the remaining budget.
            jobs.dispatch.begin_close()
            dispatch_timeout = max(1.0, (shutdown_deadline + 2.0) - time.monotonic())
            if not jobs.dispatch.close(timeout=dispatch_timeout):
                log(f"警告：停机等待调度线程结束超时（{dispatch_timeout:.1f}s），继续退出")
        if connector:
            connector.close()
        if board is not None:
            board.close()
        if remote:
            remote.close()
        if jobs.directory:
            jobs.directory.close()
        jobs.center.close()
        if jobs.games:
            jobs.games.close()
        if getattr(jobs, "dataset_storage", None) is not None:
            jobs.dataset_storage.close()
        jobs.history.close()
        jobs.export_cache.close()
        fleet.close()
        srv.server_close()


if __name__ == "__main__":
    main()
