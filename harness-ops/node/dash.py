"""实时看板 /dash：节点自带的只读看板（node_service 只负责挂载，逻辑都在这里）。

只读纪律：
  - 本模块不起任何任务、不碰设备锁、不往手机写东西。唯一碰手机的是 `phonefarm fleet`（只读快照），
    它自己按设备锁分档：锁被别人持有时只 cat sysfs，不跑 dumpsys、不截图。
  - 截图只在「锁空闲且已空闲 ≥ FREE_GRACE_S 秒」时交给 fleet 截，最小间隔 SHOT_EVERY_S；
    锁刚释放的那一小段（别人可能马上又拿锁开测）连 fleet 都不跑。
  - 没人看页面时（VIEW_IDLE_S 内无请求）采样线程完全停下，对手机零开销。

首页（/dash）只放产品视角：手机槽位、目标运行（goal mode，见 dash_goals.py）、时间线、掌舵；
开发 agent 的任务、设备锁、日志、旧的实验证据在维护页（/dash/maint）。

访问控制：独立查看密码 ~/.config/hgamey/dash.pass（与管理 token 无关），只能看；
  掌舵密码 ~/.config/hgamey/steer.pass：改 human.md、停止、起新目标（每次记时间与来源 IP，见 steer.audit.jsonl）。
  写接口只收 JSON + X-HG 头（跨站表单发不出），cookie 均为 HttpOnly/SameSite=Strict，经 HTTPS 到达时再加 Secure。
  浏览器：/dash/login 表单 → HttpOnly cookie（值是密码的 HMAC，不是密码本身）。
  命令行：HTTP Basic，用户名随意，密码 = 查看密码。

接口（都要密码，都只读）：
  GET /dash                 页面
  GET /dash/static/<文件>    页面资源
  GET /dash/api/state       手机 + 设备锁 + 任务 + 温度/电量历史（页面每 3 秒拉一次）
  GET /dash/api/log?job=ID  任务日志尾部
  GET /dash/api/shot[?serial=S]  最近一张手机截图（jpeg）
  GET /dash/live, /dash/api/live/{status,stream,frame}  近实时画面（见 dash_live.py 的测量纪律）
  GET /dash/maint           维护页
  GET /dash/api/home        首页：手机槽位（至少 4 格）+ 目标运行列表
  GET /dash/api/run?id=R    一个目标运行：state、goal.md、human.md 与历史、events、report
  POST /dash/api/steer/unlock|lock         掌舵解锁 / 上锁
  POST /dash/api/run/human|stop            改 human.md / 停止（掌舵密码）
  POST /dash/api/goal/draft|confirm        新目标起草 / 确认并开跑（掌舵密码）
"""
import collections, glob, gzip, hashlib, hmac, json, math, os, re, shutil, stat, threading, time
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
from device_scope import scope as device_scope
from device_registry import DeviceRegistry, RegistryError
import agent_duties
import dash_cache
import fleet_health
import node_agents
import job_selection
from node_directory import DirectoryError
from node_games import GameError, MAX_MANIFEST
from node_read import NodeRead

import dash_goals
import dash_live
import sqlite3
from job_queue import RequestConflict
from job_capacity import CapacityExceeded
from job_events import public_fields
import dataset_samples
from node_session import SessionError, MAX_REQUEST
from node_deployments import DeploymentError
from node_fleet import (FleetState, read_lock, VIEW_IDLE_S, FLEET_EVERY_FREE_S,
                        FLEET_EVERY_HELD_S, FREE_GRACE_S, SHOT_EVERY_S)

TOUR_PREFIX = agent_duties.TOUR_PREFIX
ZOMBIE_ITEM_MAX_AGE_S = 30 * 86400.0
RECENT_JOBS_WINDOW_S = 72 * 3600.0


def _is_tour(research_id):
    return isinstance(research_id, str) and research_id.startswith(TOUR_PREFIX)

CONFIG_DIR = os.path.expanduser(os.environ.get("HG_CONFIG_DIR") or "~/.config/hgamey")  # 测试实例可指向别处
PASS_FILE = os.path.join(CONFIG_DIR, "dash.pass")     # 查看密码：只能看
STEER_FILE = os.path.join(CONFIG_DIR, "steer.pass")   # 掌舵密码：改 human.md、起新目标、停止
STEER_COOKIE = "hg_steer"
STEER_MAX_AGE = 12 * 3600
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dash_static")
# Pages link their CSS/JS/SVG with ?v=<content hash>; such a request may stay in the browser cache, so switching
# pages does not fetch every file again. Pages and unversioned requests stay no-store.
ASSET_LINK = re.compile(r'(/dash/static/[a-z0-9_.-]+\.(?:js|css|svg))"')
ES_IMPORT_LINK = re.compile(r"""((?:from|import)\s+['"])(\./command-[a-z0-9_.-]+\.js)(['"])""")
ASSET_CACHE = {"Cache-Control": "private, max-age=31536000, immutable"}
SAMPLES_CACHE_TTL_S = 600.0
_asset_versions = {}
_static_cache = {}
_static_cache_lock = threading.Lock()
_GZIP_MIN_BYTES = 512

# A fixed, self-contained icon is also available on the login page.
DASH_MARK = b'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
<rect width="32" height="32" rx="7" fill="#12346b"/>
<path fill="white" d="M6 6h5v8h10V6h5v20h-5v-8H11v8H6z"/>
<path fill="#59e1be" d="M14 6h4v5h-4zm0 15h4v5h-4z"/></svg>'''
MARK_VERSION = hashlib.sha256(DASH_MARK).hexdigest()[:12]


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


def _command_js_stat_stamp():
    """Stat-only dependency signature for `command.js` and `command-*.js` (zero file opens on hot hits)."""
    stamps = []
    for fn in sorted(os.listdir(STATIC_DIR)):
        if fn == "command.js" or (fn.startswith("command-") and fn.endswith(".js")):
            st = os.stat(os.path.join(STATIC_DIR, fn))
            stamps.append((fn, st.st_mtime_ns, st.st_size))
    return tuple(stamps)


def _asset_version(name, _seen=None):
    if name == "mark.svg":
        return MARK_VERSION
    path = os.path.join(STATIC_DIR, name)
    rewrite_es = name.endswith(".js") and (name == "command.js" or name.startswith("command-"))
    try:
        st = os.stat(path)
        if not rewrite_es:
            stamp = (st.st_mtime_ns, st.st_size)
            known = _asset_versions.get(name)
            if known and known[0] == stamp:
                return known[1]
            with open(path, "rb") as f:
                version = hashlib.sha256(f.read()).hexdigest()[:12]
            _asset_versions[name] = (stamp, version)
            return version
        dep_stamp = _command_js_stat_stamp()
        known = _asset_versions.get(name)
        if known and known[0] == dep_stamp:
            return known[1]
        seen = set() if _seen is None else set(_seen)
        if name in seen:
            with open(path, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()[:12]
        seen.add(name)
        with open(path, "rb") as f:
            raw = f.read()
        rewritten = _versioned_es_imports(raw, _seen=seen)
        version = hashlib.sha256(rewritten).hexdigest()[:12]
        _asset_versions[name] = (dep_stamp, version)
        return version
    except OSError:
        return None


def _versioned_es_imports(js_bytes, _seen=None):
    """Rewrite relative `./command-*.js` ES imports to carry `?v=<hash>` so browser caches them immutably."""
    def repl(m):
        target = m.group(2)[2:]
        ver = _asset_version(target, _seen=_seen)
        return f"{m.group(1)}{m.group(2)}?v={ver}{m.group(3)}" if ver else m.group(0)
    return ES_IMPORT_LINK.sub(repl, js_bytes.decode("utf-8")).encode("utf-8")


def _static_asset_cached(name):
    """Read a non-HTML static asset and cache both raw and gzipped bytes by (mtime_ns, size)."""
    path = os.path.join(STATIC_DIR, name)
    st = os.stat(path)
    rewrite_es = name.endswith(".js") and (name == "command.js" or name.startswith("command-"))
    if rewrite_es:
        stamp = (st.st_mtime_ns, st.st_size, _asset_version(name))
    else:
        stamp = (st.st_mtime_ns, st.st_size)
    with _static_cache_lock:
        hit = _static_cache.get(name)
        if hit and hit[0] == stamp:
            return hit[1], hit[2]
    with open(path, "rb") as f:
        raw = f.read()
    if rewrite_es:
        raw = _versioned_es_imports(raw)
    gz = None
    if len(raw) >= _GZIP_MIN_BYTES:
        comp = gzip.compress(raw, compresslevel=5)
        if len(comp) < len(raw):
            gz = comp
    with _static_cache_lock:
        _static_cache[name] = (stamp, raw, gz)
    return raw, gz


def _versioned_links(html):
    def link(m):
        version = _asset_version(m.group(1).rsplit("/", 1)[1])
        return f'{m.group(1)}?v={version}"' if version else m.group(0)
    return ASSET_LINK.sub(link, html.decode()).encode()
STATIC_TYPES = {".json": "application/json; charset=utf-8", ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
MEETING_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}
MEETING_CACHE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".svg"})
MEETING_MAX_BYTES = 64 << 20

# Single source of truth for dashboard page routing, login ?next= validation, and retired 302 redirects.
ACTIVE_PAGES = frozenset({
    "/dash",
    "/dash/jobs",
    "/dash/games",
    "/dash/fleet",
    "/dash/skills",
    "/dash/control",
    "/dash/live",
    "/dash/datasets",
    "/dash/requirements",
    "/dash/research",
    "/dash/doctor",
    "/dash/research/report",
    "/dash/research/flow",
    "/dash/research/open",
    "/dash/meeting",
    "/dash/command",
    "/dash/showcase",
    "/dash/showcase/command",
    "/dash/meeting/tuesday",
})
RETIRED_REDIRECTS = {
    "/dash/results": "/dash/datasets",
    "/dash/gol": "/dash#goals",
    "/dash/tour": "/dash",
    "/dash/tour/replay": "/dash/jobs",
    "/dash/approvals": "/dash/jobs#approvals",
    "/dash/maint": "/dash/jobs",
    "/dash/structure": "/dash/fleet",
    "/dash/export": "/dash/jobs#export",
    "/dash/import": "/dash/jobs#import",
}
TARGET_PAGES = set(ACTIVE_PAGES) | set(RETIRED_REDIRECTS)
# Where a login may return to: any active or redirectable dashboard page (single source of truth).
LOGIN_PAGES = set(TARGET_PAGES)

# Read-only endpoints exposed to view-password dashboard sessions (under /dash/api/<...> and direct browser GET).
DASH_READ_TOP = frozenset({
    "doctor", "node", "nodes", "phones", "games", "gray-layers", "uploads",
    "jobs", "job-sources", "job-events", "fleet", "queue", "requests", "leases",
    "results", "result-imports", "result-cross-compare", "result-compare",
    "research-state", "research-attachments", "research-operations", "research-events",
    "agents", "experiments", "dataset-storage", "requirements", "tethering",
    "skills-gates",
})
DASH_READ_PAIRS = frozenset({
    ("datasets", "specs"), ("datasets", "storage"), ("datasets", "catalog"),
    ("datasets", "catalog.html"), ("datasets", "downloads"), ("datasets", "unlinked"),
    ("datasets", "tree"),
})


def is_dash_read_parts(parts):
    """True if `parts` (URL path segments) is in the dashboard read-only allowlist."""
    if not parts:
        return False
    return parts[0] in DASH_READ_TOP or (len(parts) >= 2 and (parts[0], parts[1]) in DASH_READ_PAIRS)


def accepts_html(accept_header):
    """True when an HTTP Accept header explicitly accepts text/html (with non-zero quality)."""
    for item in (accept_header or "").split(","):
        media, *params = [p.strip().lower() for p in item.split(";")]
        if media != "text/html":
            continue
        q = 1.0
        for p in params:
            if p.startswith("q="):
                try:
                    q = float(p[2:])
                except ValueError:
                    q = 0.0
        if q > 0:
            return True
    return False


def is_browser_nav_get(h, path=None):
    """True for unauthenticated browser GET page navigations that should 303 to /dash/login instead of JSON 401.

    Strictly returns False for non-GET methods, requests carrying an Authorization or X-HG header, and API/CLI
    GETs that neither accept text/html nor target `/` or `*.html`.
    """
    if getattr(h, "command", None) != "GET":
        return False
    if h.headers.get("Authorization") or h.headers.get("X-HG"):
        return False
    p = urlparse(h.path).path if path is None else path
    return p == "/" or p.endswith(".html") or accepts_html(h.headers.get("Accept", ""))


def _login_next(value):
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return False
    if "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return False
    raw_path = parsed.path
    segs = [p for p in raw_path.split("/") if p]
    if any(p in (".", "..") or unquote(p) in (".", "..") or "/" in unquote(p) or "\\" in unquote(p) for p in segs):
        return False
    if raw_path == "/":
        return True
    norm = raw_path.rstrip("/")
    if norm in LOGIN_PAGES:
        return True
    if len(segs) >= 3 and segs[0] == "dash" and segs[1] == "api" and is_dash_read_parts(segs[2:]):
        return True
    if is_dash_read_parts(segs):
        return True
    return False


COOKIE = "hg_dash"
SLOTS_MIN = 4
# PF's own sampling (EphemeralObservation, devlease.rs) holds each idle phone for a moment every ~30 s to read its
# temperatures and battery and take the screenshot. That is not someone using the phone.
SAMPLING = "observation"


def _holders(held):
    """The lock's held_by (PF joins every holder's label with ", ") without PF's own sampling; None if nothing is left."""
    return ", ".join(x for x in (held or "").split(", ") if x and x != SAMPLING) or None


def _sampling_only(held):
    return bool(held) and _holders(held) is None
JOBS_SHOWN = 30
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\r")
REDACT = re.compile(r"(Bearer\s+|sk-[A-Za-z0-9]{4})[A-Za-z0-9._\-]{8,}|((?:api[_-]?key|token|secret|password)\s*[=:]\s*)\S+", re.I)
HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff",
           "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
                                      "script-src 'self'; frame-ancestors 'none'",
           # Our own (empty) speculation rules: a CDN in front (Cloudflare Speed Brain) otherwise adds rules that prefetch
           # every same-origin link on pointerdown; it refuses those no-store prefetches with a 503 that the browser logs
           # as an error on each click (downloads included). It leaves an origin's own Speculation-Rules header alone.
           "Speculation-Rules": '"/dash/speculation-rules"'}
SPECULATION_RULES = b'{"prefetch":[],"prerender":[]}'


def _now():
    return time.time()


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def log_err(s):
    print(time.strftime("%F %T"), s, file=__import__("sys").stderr, flush=True)


def _redact(s):
    return REDACT.sub(lambda m: (m.group(1) or m.group(2)) + "***", s)


# ═════════════ 主体 ═════════════

class Dash:
    def __init__(self, phonefarm_root, gol_root, jobs_dir, jobs=None, fleet=None, lan_plain=False, remote=None):
        self._lan_plain = lan_plain
        self.pf_root, self.gol_root, self.jobs_dir = phonefarm_root, gol_root, jobs_dir
        self.job_service = jobs
        self.remote = remote
        node_dir = os.path.dirname(os.path.dirname(jobs_dir.rstrip("/")))  # ~/node
        self.goals = dash_goals.Goals(os.environ.get("HG_GOALS_DIR", os.path.join(node_dir, "goals")),
                                      os.path.join(os.path.dirname(jobs_dir.rstrip("/")), "_dash", "demo-goals"),
                                      jobs=jobs, gol_exe=os.path.join(gol_root, "game_opt_loop"))
        self.shot_dir = os.path.join(os.path.dirname(jobs_dir.rstrip("/")), "_dash", "screens")
        # Node-local, read-only snapshot for the showcase: data.json and screen-<BRAND>.jpg. Not in the repo.
        self.showcase_dir = os.path.join(os.path.dirname(jobs_dir.rstrip("/")), "_dash", "showcase")
        # Node-local, read-only static bundle for /dash/meeting/ (MEETING.html, meeting.js, images). Not in the repo.
        self.meeting_dir = os.path.join(os.path.dirname(jobs_dir.rstrip("/")), "_dash", "meeting")
        self._meeting_thumb_lock = threading.Lock()
        self._meeting_thumb_cache = collections.OrderedDict()
        self._meeting_thumb_bytes = 0
        self._meeting_thumb_inflight = {}
        self.last_view = 0.0
        self.monitor = fleet or FleetState(self.pf_root, None, self.shot_dir,
                                          lease_state=jobs.leases if jobs else None)
        self.meta_cache = {}
        self.fails = collections.defaultdict(list)
        self.wake = threading.Event()
        lease_reader = self.monitor.leases
        pf_exe, pf_cwd = (lease_reader.bins["phonefarm"] if lease_reader else
                          (os.path.join(self.pf_root, "phonefarm"), self.pf_root))
        live_backend = dash_live.PFBackend(self.monitor, pf_exe, pf_cwd,
            lease_reader.env if lease_reader else None, os.path.join(os.path.dirname(jobs_dir.rstrip("/")), "_dash", "live"))
        self.live = dash_live.LiveHub(lambda: self.monitor.snapshot()["lock"], live_backend,
                                     device_scopes=jobs.device_scopes if jobs else None)
        self._summary_cache = dash_cache.SnapshotCache("dash_summary", self._build_summary, ttl_s=30.0)
        self._remote_dev_lock = threading.Lock()
        self._remote_dev_cache = None
        self._remote_dev_inflight = False
        self._remote_dev_threads = set()
        self._remote_dev_closed = False
        self._reg_cache_lock = threading.Lock()
        self._reg_cache = None
        self._reg_cache_gen = 0
        self._samples_gen = 0
        self._samples_bg_lock = threading.Lock()
        self._samples_bg_inflight = False
        self._samples_bg_threads = set()
        self._samples_closed = False

    def set_remote(self, remote):
        """Attach node_remote.Remote lazily (never probes devices at startup; refreshed async on /summary)."""
        self.remote = remote

    def _remote_dev_state(self):
        lock = getattr(self, "_remote_dev_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._remote_dev_lock = lock
        if not hasattr(self, "_remote_dev_cache"):
            self._remote_dev_cache = None
        if not hasattr(self, "_remote_dev_inflight"):
            self._remote_dev_inflight = False
        threads = getattr(self, "_remote_dev_threads", None)
        if threads is None:
            threads = set()
            self._remote_dev_threads = threads
        if not hasattr(self, "_remote_dev_closed"):
            self._remote_dev_closed = False
        return lock, threads

    def _local_remote_nonblocking(self, ttl_s=15.0):
        """Return cached `remote.devices()` snapshot immediately without blocking; refresh async single-flight."""
        remote_svc = getattr(self, "remote", None)
        if remote_svc is None:
            return None
        lock, threads = self._remote_dev_state()
        now_m = time.monotonic()
        with lock:
            cached = self._remote_dev_cache
            is_fresh = cached is not None and (now_m - cached[0]) < ttl_s
            if (not is_fresh) and (not self._remote_dev_inflight) and (not self._remote_dev_closed):
                self._remote_dev_inflight = True

                def _worker():
                    try:
                        val = remote_svc.devices()
                        if isinstance(val, dict):
                            with lock:
                                if not self._remote_dev_closed:
                                    prior = self._remote_dev_cache
                                    had_prior = prior is not None
                                    changed = (not had_prior) or (prior[1] != val)
                                    self._remote_dev_cache = (time.monotonic(), val)
                                    sc = getattr(self, "_summary_cache", None)
                                    if sc is not None and changed:
                                        if not had_prior:
                                            sc.clear()
                                        else:
                                            sc.invalidate(trigger_async=True)
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        with lock:
                            self._remote_dev_inflight = False
                            threads.discard(threading.current_thread())

                t = threading.Thread(target=_worker, name="dash-remote-devices", daemon=True)
                t.start()
                threads.add(t)
        return cached[1] if cached is not None else None

    def invalidate_registry_cache(self):
        lock = getattr(self, "_reg_cache_lock", None)
        if lock is not None:
            with lock:
                self._reg_cache_gen = getattr(self, "_reg_cache_gen", 0) + 1
                self._reg_cache = None
        sc = getattr(self, "_summary_cache", None)
        if sc is not None:
            sc.clear()

    def _local_registry_cached(self, ttl_s=15.0):
        """Read local DeviceRegistry with a short TTL + generation guard so stale concurrent reads never overwrite writes."""
        js = self.job_service
        if js is None:
            return {"devices": []}
        lock = getattr(self, "_reg_cache_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._reg_cache_lock = lock
        impl_sig = (id(DeviceRegistry), id(getattr(DeviceRegistry, "read", None)), getattr(js, "node_id", None))
        now_m = time.monotonic()
        with lock:
            cached = getattr(self, "_reg_cache", None)
            start_gen = getattr(self, "_reg_cache_gen", 0)
            if cached is not None and cached[0] == impl_sig and (now_m - cached[1]) < ttl_s:
                return cached[2]
        val = DeviceRegistry(js, js.node_id).read()
        if isinstance(val, dict):
            with lock:
                if getattr(self, "_reg_cache_gen", 0) == start_gen:
                    self._reg_cache = (impl_sig, time.monotonic(), val)
            return val
        return {"devices": []}

    def _keep_fleet_fresh(self):
        """Gently keep local FleetState metadata fresh during active dashboard visits using pure in-memory
        timestamp checks and single-flight metadata-only probe (zero leases.snapshot, zero screenshots, zero cleaner)."""
        mon = getattr(self, "monitor", None)
        if mon is None:
            return
        if not (getattr(mon, "_last_seen", None) or getattr(mon, "_sampled_at", None)):
            return
        meta_refresh = getattr(mon, "refresh_metadata_async", None)
        if callable(meta_refresh):
            try:
                meta_refresh(min_age_s=45.0)
            except Exception:  # noqa: BLE001
                pass
            return
        sampled_at = getattr(mon, "_sampled_at", None)
        age = max(0.0, _now() - float(sampled_at)) if isinstance(sampled_at, (int, float)) else None
        if (age is None or age >= 45.0) and hasattr(mon, "request"):
            try:
                mon.request(wait=0, observe=False)
            except Exception:  # noqa: BLE001
                pass

    def close(self, timeout=5.0):
        """Stop background refresh threads cleanly (summary cache, samples SWR, remote device probe)."""
        lock, threads = self._remote_dev_state()
        with lock:
            self._remote_dev_closed = True
            active = list(threads)
        slock = getattr(self, "_samples_bg_lock", None)
        if slock is not None:
            with slock:
                self._samples_closed = True
                active.extend(getattr(self, "_samples_bg_threads", ()))
        deadline = time.monotonic() + max(0.0, float(timeout))
        for t in active:
            if t.ident is not None:
                rem = max(0.0, deadline - time.monotonic())
                t.join(timeout=rem)
        sc = getattr(self, "_summary_cache", None)
        if sc is not None and hasattr(sc, "close"):
            sc.close(timeout=max(0.0, deadline - time.monotonic()))

    # ── 认证 ──
    def _pass(self):
        try:
            p = open(PASS_FILE).read().strip()
            return p if len(p) >= 12 else None
        except OSError:
            return None

    def _cookie_attrs(self, h, max_age=2592000):
        # Secure 只给经 HTTPS 到达的请求（Cloudflare 隧道会带 X-Forwarded-Proto: https）；
        # 明文 HTTP 入口（LAN 绑定、frp 等 TCP 直通）带 Secure 的 cookie 会被浏览器丢掉，登录后又回登录页。
        https = (h.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"
        secure = "; Secure" if https and not self._lan_plain else ""
        return f"; Path=/dash; Max-Age={max_age}; HttpOnly{secure}; SameSite=Strict"

    def _cookie_val(self, pw, salt=b"hgamey-dash-v1"):
        return hmac.new(pw.encode(), salt, hashlib.sha256).hexdigest()

    def _steer_pass(self):
        try:
            p = open(STEER_FILE).read().strip()
            return p if len(p) >= 12 else None
        except OSError:
            return None

    def _cookie(self, h, name):
        for part in h.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def steered(self, h):
        pw = self._steer_pass()
        v = self._cookie(h, STEER_COOKIE)
        return bool(pw and v and hmac.compare_digest(v, self._cookie_val(pw, b"hgamey-steer-v1")))

    def _throttled(self, ip):
        now = _now()
        self.fails[ip] = [t for t in self.fails[ip] if now - t < 600]
        return len(self.fails[ip]) >= 10

    def authed(self, h):
        pw = self._pass()
        if not pw:
            return False
        for part in h.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and hmac.compare_digest(v, self._cookie_val(pw)):
                return True
        auth = h.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            import base64
            try:
                _, _, given = base64.b64decode(auth[6:]).decode().partition(":")
                return hmac.compare_digest(given.encode(), pw.encode())
            except ValueError:
                return False
        return False

    def _ip(self, h):
        return h.headers.get("CF-Connecting-IP", h.client_address[0])

    def _login_redirect(self, h):
        """Send a page visit to the login form, remembering the page and its query (a task, a job, a node pin) to
        come back to; the browser keeps any #fragment across both redirects."""
        parsed = urlparse(h.path)
        page_path = "/" if parsed.path == "/" else parsed.path.rstrip("/")
        page = page_path + ("?" + parsed.query if parsed.query else "")
        location = "/dash/login"
        if page != "/dash" and _login_next(page):
            location += "?" + urlencode({"next": page})
        return self._redirect(h, location)

    def _login_destination(self, h):
        query = parse_qs(urlparse(h.path).query)
        destination = query.get("next", ["/dash"])
        expected = query.get("expected_node_id", [])
        if len(destination) != 1 or not _login_next(destination[0]):
            return "/dash"
        dest = destination[0]
        parsed_dest = urlparse(dest)
        if parsed_dest.path in ("", "/"):
            dest = "/dash" + ("?" + parsed_dest.query if parsed_dest.query else "")
        if "?" not in dest and len(expected) == 1 and re.fullmatch(r"[0-9a-f]{32}", expected[0]):
            return dest + "?" + urlencode({"expected_node_id": expected[0]})   # older login links
        return dest

    # ── HTTP 入口：node_service 只调这两个 ──
    def handle_get(self, h, parts, query):
        sub = parts[1:]
        if sub == ["login"]:
            return self._login_page(h)
        if sub == ["speculation-rules"]:   # fetched by the browser itself, maybe before login; says nothing
            return self._send(h, 200, SPECULATION_RULES, "application/speculationrules+json")
        if sub == ["static", "mark.svg"]:
            etag = f'"{MARK_VERSION}"'
            cached = parse_qs(query).get("v") == [MARK_VERSION]
            extra = {**(ASSET_CACHE if cached else {"Cache-Control": "private, max-age=3600"}), "ETag": etag}
            inm = (h.headers.get("If-None-Match") or "") if getattr(h, "headers", None) is not None else ""
            if inm and any(tok.strip() in (etag, f"W/{etag}", "*") for tok in inm.split(",")):
                return self._send(h, 304, b"", "image/svg+xml", extra=extra)
            return self._send(h, 200, DASH_MARK, "image/svg+xml", extra=extra)
        if not self.authed(h):
            if sub and sub[0] == "api" and not is_browser_nav_get(h):
                return self._send(h, 401, {"error": "需要查看密码"}, extra={"WWW-Authenticate": 'Basic realm="HGamey dash"'})
            return self._login_redirect(h)
        if dash_live.handle(self, h, sub, query):  # /dash/live 与 /dash/api/live/*
            return
        if sub and sub[0] == "meeting":
            raw_path = urlparse(h.path).path
            if sub == ["meeting"] and not raw_path.endswith("/"):
                safe_q = "".join(c for c in query if 33 <= ord(c) < 127)
                loc = "/dash/meeting/" + ("?" + safe_q if safe_q else "")
                return h._send(302, b"", "text/plain", {**HEADERS, "Location": loc})
            return self._meeting(h, raw_path, query)
        norm_page = "/" + "/".join(parts)
        if norm_page in RETIRED_REDIRECTS:
            dest = RETIRED_REDIRECTS[norm_page]
            safe_q = "".join(c for c in query if 33 <= ord(c) < 127)
            if safe_q:
                base_dest, sep, frag = dest.partition("#")
                dest = f"{base_dest}?{safe_q}" + (f"#{frag}" if sep else "")
            return h._send(302, b"", "text/plain", {**HEADERS, "Location": dest})
        if sub == ["datasets"] and (set(parse_qs(query)) & {"evidence", "job_id", "compare"}):
            return self._static(h, "evidence.html")
        if sub in (["jobs"], ["fleet"], ["skills"], ["games"], ["datasets"], ["requirements"], ["research"], ["doctor"]):
            if sub == ["fleet"]:
                self._keep_fleet_fresh()
            return self._static(h, sub[0] + ".html")
        if sub == ["research", "report"]:
            return self._static(h, "report.html")
        if sub == ["research", "open"]:
            return self._static(h, "game-open.html")
        if sub == ["research", "flow"]:
            return self._static(h, "flow.html")
        if len(sub) == 2 and sub[0] == "static" and sub[1].startswith(("command.", "command-", "showcase.")):
            return self._static(h, sub[1], query)
        if sub in (["command"], ["showcase"], ["showcase", "command"]):
            self._keep_fleet_fresh()
            q = parse_qs(query)
            replay = sub == ["showcase", "command"] or (sub == ["command"] and (
                q.get("view") == ["map"] or set(q) & {"task", "t", "panel", "src", "range"}))
            return self._static(h, "command.html" if replay else "showcase.html")
        if sub == ["api", "command"]:
            # Heavy history is read only for the explicit task map (defaults to 7-day window; ?all=1 for full history).
            import dash_command
            model = getattr(self, "_command_model", None)
            if model is None:
                self._command_model = model = dash_command.CommandModel(self.job_service, getattr(self, "monitor", None))
            q = parse_qs(query, keep_blank_values=True)
            all_jobs = q.get("all") == ["1"]
            days = None
            if "days" in q:
                raw_days = q["days"]
                if len(raw_days) != 1 or not str(raw_days[0]).strip():
                    return self._send(h, 400, {"error": "days must be an integer between 1 and 365"})
                try:
                    days = int(raw_days[0])
                except ValueError:
                    return self._send(h, 400, {"error": "days must be an integer between 1 and 365"})
                if days < 1 or days > 365:
                    return self._send(h, 400, {"error": "days must be an integer between 1 and 365"})
            try:
                return self._send(h, 200, model.get(all_jobs=all_jobs, days=days))
            except (OSError, ValueError, KeyError, AttributeError, sqlite3.Error):
                return self._send(h, 503, {"error": "暂时读不到本节点任务记录"})
        if sub == ["api", "showcase"]:
            try:
                with open(os.path.join(self.showcase_dir, "data.json"), "rb") as snapshot:
                    return self._send(h, 200, snapshot.read(), "application/json; charset=utf-8")
            except OSError:
                return self._send(h, 404, {"error": "本节点没有历史展示快照"})
        if sub == ["api", "summary"]:
            self._keep_fleet_fresh()
            q = parse_qs(query)
            return self._send(h, 200, self.summary(
                refresh=q.get("refresh") == ["1"],
                include_archived=q.get("include_archived") == ["1"],
                include_retired=q.get("include_retired") == ["1"],
            ))
        if sub == ["api", "tasks"]:
            return self._task_list(h, parse_qs(query))
        if sub == ["api", "datasets", "samples"]:
            return self._dataset_samples(h, refresh=parse_qs(query).get("refresh") == ["1"])
        if sub == ["api", "phone-work"]:
            return self._send(h, 200, self._phone_work())
        if sub == ["api", "tasks", "now"]:
            return self._task_now(h, parse_qs(query))
        if len(sub) == 2 and sub[0] == "static" and sub[1] in ("mark.svg", "doctor.js", "doctor.css", "target.js", "job-state.js", "shell.js", "shell.css", "research.js", "research-plans.json", "research-evaluation.js", "research-criteria.js", "research-task.js", "research-compare.js", "research.css", "results.js", "results.css", "catalog.js", "skills.js", "skills.css", "schedule.js", "datasets.js", "datasets.css", "requirements.js", "requirements.css", "jobs.js", "jobs.css", "fleet.js", "fleet.css", "fleet-tethering.js", "structure.css", "structure.js", "fleet-phones.js", "phone-state.js", "game-names.js", "games.js", "games-upload.js", "games-deploy.js", "games-layers.js", "games.css", "meeting-tuesday.js", "meeting-tuesday.css", "app.css"):
            return self._static(h, sub[1], query)
        self.last_view = _now()
        self.wake.set()
        # Only explicit screenshot requests wake USB screenshot capture; passive home/summary/state reads do not.
        if sub == ["api", "shot"]:
            self.monitor.request(observe=True)
        q = parse_qs(query)
        if not sub:
            self._keep_fleet_fresh()
            return self._static(h, "home.html")
        if sub == ["api", "home"]:
            self._keep_fleet_fresh()
            return self._send(h, 200, self.home(h, include_archived=q.get("include_archived") == ["1"]))
        if sub == ["api", "run"]:
            try:
                return self._send(h, 200, self.goals.detail((q.get("id") or [""])[0]))
            except KeyError:
                return self._send(h, 404, {"error": "没有这个目标运行"})
        if sub == ["api", "run", "human_rev"]:
            try:
                t = self.goals.history_text((q.get("id") or [""])[0], (q.get("name") or [""])[0])
                return self._send(h, 200, {"text": t})
            except KeyError:
                return self._send(h, 404, {"error": "没有这个版本"})
        if sub[0] == "static" and len(sub) == 2:
            return self._static(h, sub[1], query)
        if sub == ["api", "state"]:
            return self._send(h, 200, self.state())
        if sub == ["api", "log"]:
            jid = (q.get("job") or [""])[0]
            return self._send(h, 200, self.log_tail(jid, int((q.get("bytes") or ["16384"])[0])))
        if sub == ["api", "shot"]:
            return self._shot(h, (q.get("serial") or [""])[0], (q.get("t") or [""])[0])
        if sub and sub[0] not in ("api", "static"):   # a mistyped or retired page: say so, with a way back
            return self._send(h, 404, _versioned_links(NOT_FOUND_HTML.encode()), "text/html; charset=utf-8")
        return self._send(h, 404, {"error": "not found"})

    def handle_post(self, h, parts, body):
        if parts[1:] == ["login"]:
            ip, now = self._ip(h), _now()
            self.fails[ip] = [t for t in self.fails[ip] if now - t < 600]
            if len(self.fails[ip]) >= 10:
                return self._login_page(h, "失败次数太多，10 分钟后再试", 429)
            pw = (parse_qs(body.decode(errors="replace")).get("pw") or [""])[0].strip()
            real = self._pass()
            if real and hmac.compare_digest(pw.encode(), real.encode()):
                ck = f"{COOKIE}={self._cookie_val(real)}{self._cookie_attrs(h)}"
                return self._redirect(h, self._login_destination(h), {"Set-Cookie": ck})
            self.fails[ip].append(now)
            time.sleep(1)
            return self._login_page(h, "密码不对", 401)
        if parts[1:] == ["logout"]:
            return self._redirect(h, "/dash/login", {"Set-Cookie": [
                f"{COOKIE}={self._cookie_attrs(h, 0)}",
                f"{STEER_COOKIE}={self._cookie_attrs(h, 0)}"]})
        sub = parts[1:]
        if not (sub and sub[0] == "api"):
            return self._send(h, 404, {"error": "not found"})
        if not self.authed(h):
            return self._send(h, 401, {"error": "需要查看密码"})
        # 写接口一律要 JSON + 自定义头（跨站表单发不出来），再加掌舵密码
        if h.headers.get("X-HG") != "1" or "application/json" not in h.headers.get("Content-Type", ""):
            return self._send(h, 400, {"error": "请求格式不对"})
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self._send(h, 400, {"error": "请求不是 JSON"})
        ip = self._ip(h)
        if sub == ["api", "steer", "unlock"]:
            if self._throttled(ip):
                return self._send(h, 429, {"error": "失败次数太多，10 分钟后再试"})
            real = self._steer_pass()
            if not real:
                return self._send(h, 503, {"error": "节点上还没设置操作口令"})
            if hmac.compare_digest(str(data.get("pw", "")).strip().encode(), real.encode()):
                ck = (f"{STEER_COOKIE}={self._cookie_val(real, b'hgamey-steer-v1')}" + self._cookie_attrs(h, STEER_MAX_AGE))
                log_err(f"dash 掌舵解锁 来自 {ip}")
                return self._send(h, 200, {"ok": True}, extra={"Set-Cookie": ck})
            self.fails[ip].append(_now())
            time.sleep(1)
            return self._send(h, 403, {"error": "操作口令不对"})
        if sub == ["api", "steer", "lock"]:
            return self._send(h, 200, {"ok": True}, extra={"Set-Cookie": f"{STEER_COOKIE}={self._cookie_attrs(h, 0)}"})
        if not self.steered(h):
            return self._send(h, 403, {"error": "需要操作口令", "need_steer": True})
        try:
            if sub[:2] == ["api", "games"]:
                if len(body) > MAX_MANIFEST:
                    return self._send(h, 413, {"error": "game request exceeds 64 KiB"})
                code, result = self.job_service.games.write([unquote(p) for p in sub[1:]], data,
                                                           h.headers.get("X-Request-ID"))
                return self._send(h, code, result)
            if len(sub) == 5 and sub[:2] == ["api", "jobs"] and sub[3:] == ["execution", "reconcile"]:
                if len(body) > MAX_REQUEST:
                    return self._send(h, 413, {"error": "execution reconciliation exceeds 64 KiB"})
                if set(data) - {"force"}:
                    raise ValueError("execution reconciliation accepts only a force boolean")
                return self._send(h, 200, self.job_service.reconcile_execution(sub[2], force=data.get("force", False)))
            if len(sub) == 5 and sub[:2] == ["api", "jobs"] and sub[3:] == ["deployment", "recover"]:
                if len(body) > MAX_REQUEST:
                    return self._send(h, 413, {"error": "deployment recovery request exceeds 64 KiB"})
                return self._send(h, 200, self.job_service.deployments.recover(sub[2], data, h.headers.get("X-Request-ID")))
            if len(sub) == 5 and sub[:2] == ["api", "jobs"] and sub[3:] == ["session", "recover"]:
                if data:
                    raise ValueError("session recovery body must be an empty object; source paths and serial are derived by the node")
                return self._send(h, 200, self.job_service.recover_session(sub[2], h.headers.get("X-Request-ID")))
            if len(sub) == 5 and sub[:2] == ["api", "jobs"] and sub[3:] == ["session", "actions"]:
                if len(body) > MAX_REQUEST:
                    return self._send(h, 413, {"error": "session action exceeds 64 KiB"})
                return self._send(h, 200, self.job_service.session(sub[2], action=data))
            if sub == ["api", "jobs"]:
                if isinstance(data, dict) and data.get("bin") == "dataset_storage":
                    return self._send(h, 403, {
                        "code": "internal_bin_forbidden",
                        "error": "dataset_storage 作业只能通过 /results/<id>/storage/{sync,move,delete} 接口发起",
                    })
                return self._send(h, 200, self.job_service.start(data, b"", request_id=h.headers.get("X-Request-ID")))
            if len(sub) == 4 and sub[:2] == ["api", "jobs"] and sub[3] == "reset":
                return self._send(h, 200, self.job_service.reset_queue(sub[2], data.get("note")))
            if len(sub) == 4 and sub[:2] == ["api", "jobs"] and sub[3] in ("pause", "resume"):
                if not self.job_service:
                    return self._send(h, 503, {"error": "作业服务不可用"})
                from job_queue import JobQueue
                try:
                    row = self.job_service.dispatch.queue.set_paused(sub[2], sub[3] == "pause")
                except ValueError as error:
                    return self._send(h, 409, {"code": "pause_unsupported", "error": str(error)})
                if row is None:
                    return self._send(h, 404, {"error": "no such job"})
                log_err(f"dash job {sub[3]} {sub[2]} paused={bool(row['paused'])} 来自 {ip}")
                return self._send(h, 200, {"node_id": self.job_service.node_id, "job_id": sub[2],
                                           "paused": bool(row["paused"]), "state": row["state"]})
            if len(sub) == 4 and sub[:2] == ["api", "jobs"] and sub[3] == "cancel":
                if not self.job_service:
                    return self._send(h, 503, {"error": "作业服务不可用"})
                r = self.job_service.cancel(sub[2], force=data.get("force", False))
                code = 409 if not r["accepted"] and r["job"]["state"] == "running" else 200
                log_err(f"dash job cancel {sub[2]} accepted={r['accepted']} 来自 {ip}")
                return self._send(h, code, r)
            elif sub == ["api", "run", "human"]:
                r = self.goals.save_human(str(data.get("id", "")), data.get("text"), ip, base_mtime=data.get("base_mtime"))
            elif sub == ["api", "run", "stop"]:
                r = self.goals.stop(str(data.get("id", "")), ip)
            elif sub == ["api", "goal", "draft"]:
                r = self.goals.draft(data.get("intent"), data.get("game"), data.get("device"), ip)
            elif sub == ["api", "goal", "confirm"]:
                r = self.goals.confirm(str(data.get("id", "")), data.get("goal_md"), ip)
            else:
                return self._send(h, 404, {"error": "not found"})
        except (DirectoryError, GameError) as e:
            return self._send(h, e.status, {"error": str(e)})
        except sqlite3.Error as e:
            self.job_service.dispatch.last_error = f"{type(e).__name__}: {e}"
            return self._send(h, 503, {"error": "无法确认作业存储提交；请先查询任务和队列状态"})
        except (SessionError, DeploymentError) as e:
            return self._send(h, e.status, e.payload)
        except (KeyError, FileNotFoundError):
            return self._send(h, 404, {"error": "没有这个任务或目标运行"})
        except RequestConflict as e:
            return self._send(h, 409, {"error": str(e)})
        except CapacityExceeded as e:
            return self._send(h, e.status, e.payload)
        except ValueError as e:
            return self._send(h, 400 if sub[:2] in (["api", "jobs"], ["api", "games"]) else 409, {"error": str(e)})
        log_err(f"dash 掌舵 {'/'.join(sub[1:])} 来自 {ip}: {json.dumps(r, ensure_ascii=False)[:200]}")
        return self._send(h, 200, r)

    # ── 响应小工具 ──
    def _send(self, h, code, data, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        h._send(code, data, ctype, {**HEADERS, **(extra or {})})

    def _redirect(self, h, to, extra=None):
        h._send(303, b"", "text/plain", {**HEADERS, "Location": to, **(extra or {})})

    def _static(self, h, name, query=""):
        ext = os.path.splitext(name)[1]
        if not re.fullmatch(r"[a-z0-9_.-]+", name) or ext not in STATIC_TYPES:
            return self._send(h, 404, {"error": "not found"})
        if ext == ".html":
            try:
                with open(os.path.join(STATIC_DIR, name), "rb") as f:
                    data = f.read()
            except OSError:
                return self._send(h, 404, {"error": "not found"})
            data = _versioned_links(data)
            return self._send(h, 200, data, STATIC_TYPES[ext], None)
        try:
            data, gz = _static_asset_cached(name)
        except OSError:
            return self._send(h, 404, {"error": "not found"})
        cached = ext in (".js", ".css", ".svg") and parse_qs(query).get("v") == [_asset_version(name)]
        extra = dict(ASSET_CACHE) if cached else {}
        hdrs = getattr(h, "headers", None)
        ae = hdrs.get("Accept-Encoding", "") if hdrs is not None else ""
        has_range = bool((hdrs.get("Range", "") if hdrs is not None else "").strip())
        if gz is not None and not has_range and _accepts_gzip(ae):
            extra["Content-Encoding"] = "gzip"
            extra["Vary"] = "Accept-Encoding"
            return self._send(h, 200, gz, STATIC_TYPES[ext], extra)
        self._send(h, 200, data, STATIC_TYPES[ext], extra or None)

    def _samples_state(self):
        lock = getattr(self, "_samples_cache_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._samples_cache_lock = lock
        cache = getattr(self, "_samples_cache", None)
        if cache is None:
            cache = {}
            self._samples_cache = cache
        bglock = getattr(self, "_samples_bg_lock", None)
        if bglock is None:
            bglock = threading.Lock()
            self._samples_bg_lock = bglock
        if not hasattr(self, "_samples_bg_inflight"):
            self._samples_bg_inflight = False
        if not hasattr(self, "_samples_bg_threads"):
            self._samples_bg_threads = set()
        if not hasattr(self, "_samples_closed"):
            self._samples_closed = False
        return lock, cache, bglock

    def _compute_dataset_samples(self, results, *, force_recompute=False, stamps_by_rid=None):
        lock, cache, _ = self._samples_state()
        now_m = time.monotonic()
        with lock:
            self._samples_gen = getattr(self, "_samples_gen", 0) + 1
            start_gen = self._samples_gen
        if stamps_by_rid is None:
            stamps_by_rid = {}
            if hasattr(results, "dataset_version_stamps"):
                try:
                    stamps_by_rid = results.dataset_version_stamps() or {}
                except (OSError, ValueError, sqlite3.Error):
                    stamps_by_rid = {}
        items_meta = []
        query = {"datasets": ["1"], "limit": ["100"]}
        while True:
            page = results.list(query)
            items_meta.extend(page["items"])
            if not page.get("next_cursor"):
                break
            query = {**query, "cursor": [page["next_cursor"]]}
        out = {}
        updates = {}
        current_ids = set()
        has_errors = False
        for item in items_meta:
            rid = item["result_id"]
            current_ids.add(rid)
            ver_key = (
                item.get("registered_at"),
                stamps_by_rid.get(rid),
                item.get("manifest_sha256"),
                item.get("superseded_by"),
            )
            hit = None
            if not force_recompute:
                with lock:
                    entry = cache.get(rid)
                    entry_ok = (entry[3] if len(entry) >= 4 else True) if entry is not None else False
                    if (
                        entry is not None
                        and entry[0] == ver_key
                        and entry_ok
                        and (now_m - entry[1]) < SAMPLES_CACHE_TTL_S
                    ):
                        hit = entry[2]
            if hit is not None:
                out[rid] = hit
                continue
            ok_flag = True
            try:
                computed = dataset_samples.samples(self.job_service, rid)
            except (OSError, ValueError, KeyError):
                computed = []
                ok_flag = False
                has_errors = True
            out[rid] = computed
            updates[rid] = (ver_key, now_m, computed, ok_flag)
        stamps_sig = tuple(sorted((rid, stamps_by_rid.get(rid)) for rid in current_ids))
        with lock:
            if getattr(self, "_samples_gen", 0) == start_gen:
                cache.update(updates)
                for stale_rid in list(cache):
                    if stale_rid not in current_ids:
                        cache.pop(stale_rid, None)
                snap = (stamps_sig, time.monotonic(), out, has_errors)
                self._samples_snapshot = snap
        return out

    def _dataset_samples(self, h, *, refresh=False):
        """Sample pictures of every dataset, keyed by `dataset_version_stamps()` with incremental recompute,
        non-blocking stale-while-revalidate background refresh, and ETag/304 conditional responses."""
        results = getattr(self.job_service, "results", None) if self.job_service else None
        if results is None:
            return self._send(h, 503, {"error": "结果服务不可用"})
        lock, _, bglock = self._samples_state()
        now_m = time.monotonic()
        stamps_by_rid = None
        stamps_sig = None
        if hasattr(results, "dataset_version_stamps"):
            try:
                stamps_by_rid = results.dataset_version_stamps() or {}
                stamps_sig = tuple(sorted(stamps_by_rid.items()))
            except (OSError, ValueError, sqlite3.Error):
                stamps_by_rid = None
                stamps_sig = None
        out = None
        if not refresh and stamps_sig is not None:
            with lock:
                snap = getattr(self, "_samples_snapshot", None)
            if snap is not None and snap[0] == stamps_sig:
                snap_has_err = snap[3] if len(snap) >= 4 else False
                snap_expired = (now_m - snap[1]) >= SAMPLES_CACHE_TTL_S
                out = snap[2]
                if snap_expired or snap_has_err:
                    with bglock:
                        if not self._samples_bg_inflight and not self._samples_closed:
                            self._samples_bg_inflight = True

                            def _bg_refresh():
                                try:
                                    self._compute_dataset_samples(results, force_recompute=snap_expired)
                                except Exception:  # noqa: BLE001
                                    pass
                                finally:
                                    with bglock:
                                        self._samples_bg_inflight = False
                                        self._samples_bg_threads.discard(threading.current_thread())

                            t = threading.Thread(target=_bg_refresh, name="dash-samples-swr", daemon=True)
                            self._samples_bg_threads.add(t)
                            t.start()
        if out is None:
            out = self._compute_dataset_samples(
                results,
                force_recompute=bool(refresh),
                stamps_by_rid=stamps_by_rid,
            )
        payload = {"items": out}
        if hasattr(h, "_send_cached_json_obj"):
            sec_base = {k: v for k, v in HEADERS.items() if k.lower() != "cache-control"}
            return h._send_cached_json_obj(payload, cache_control="private, no-cache", extra_base=sec_base)
        return self._send(h, 200, payload)

    def _task_list(self, h, q):
        """Fast SQLite-backed task list ordered by latest activity (no 18k-job CommandModel scan)."""
        research = getattr(self.job_service, "research", None) if self.job_service else None
        if (research is None or set(q) - {"state", "research_id", "chain", "all", "tour", "expected_node_id"}
                or any(len(v) != 1 for v in q.values())):
            return self._send(h, 400, {"error": "tasks take only state, research_id, chain, all and tour"})
        try:
            items, node_id = self._every_task(research, tours=q.get("tour", [""])[0] == "1")
            at = {item["id"]: item["updated_at"] for item in items}
            bump = lambda rid, t: at.__setitem__(rid, max(at[rid], t)) if rid in at and t else None  # noqa: E731
            for kind in ("direction", "note"):
                for row in research.list(kind, {"limit": ["100"]})["items"]:
                    bump(row.get("research_id"), row.get("updated_at"))
            queue = getattr(getattr(self.job_service, "dispatch", None), "queue", None)
            if queue is not None and hasattr(queue, "list_recent"):
                for row in queue.list_recent(200):
                    rid = (row.get("spec") or {}).get("research_id")
                    bump(rid, row.get("status_committed_at") or row.get("submitted_at"))
            center = getattr(self.job_service, "center", None)
            if center is not None and hasattr(center.targets, "list_recent"):
                for rec in center.targets.list_recent(200):
                    rid = ((rec.get("request") or {}).get("spec") or {}).get("research_id")
                    bump(rid, rec.get("status_observed_at") or rec.get("observed_at") or rec.get("submitted_at"))
        except ValueError as error:
            return self._send(h, 400, {"error": str(error)})
        except (OSError, sqlite3.Error) as error:
            return self._send(h, 503, {"error": f"任务列表暂不可用：{type(error).__name__}"})
        tasks = {item["id"]: {**item, "active_at": at[item["id"]]} for item in items}
        roots, chains = self._chains(tasks, {t["id"]: t.get("created_at") or 0 for t in items})
        if q.get("chain"):
            if q["chain"][0] not in tasks:
                return self._send(h, 404, {"error": "没有这个任务"})
            out = [{**tasks[rid], "root": roots[rid]} for rid in chains[roots[q["chain"][0]]]]
        elif q.get("all", [""])[0] == "1":
            out = sorted(({**task, "root": roots[rid]} for rid, task in tasks.items()), key=lambda t: t["active_at"], reverse=True)
        else:
            state, held = q.get("state", [""])[0], q.get("research_id", [""])[0]
            out = []
            for r, chain in chains.items():
                if state and not any(tasks[rid]["state"] == state for rid in chain) or held and roots.get(held) != r:
                    continue
                out.append({**tasks[r], "chain": chain, "follow_ons": len(chain) - 1,
                            "active_at": max(tasks[rid]["active_at"] for rid in chain)})
            out.sort(key=lambda t: t["active_at"], reverse=True)
        return self._send(h, 200, {"schema_version": 1, "node_id": node_id, "items": out, "next_cursor": None})

    def _task_now(self, h, q):
        """What one task is doing now, for the line at the top of its page: what it waits on a person for (agent
        questions with no reply, comparisons nobody has judged; oldest first) and the newest thing its owner wrote in
        it. Its jobs are read by the page itself, from the same list as its 作业 section."""
        research = getattr(self.job_service, "research", None) if self.job_service else None
        if research is None:
            return self._send(h, 503, {"error": "研究服务不可用"})
        if set(q) - {"id", "expected_node_id"} or len(q.get("id", [])) != 1 or any(len(v) != 1 for v in q.values()):
            return self._send(h, 400, {"error": "tasks/now takes one id"})
        rid = q["id"][0]
        try:
            owner = research.get("research", rid)["data"].get("owner")
            last = research.last_written(rid, owner) if owner else None
        except ValueError:
            return self._send(h, 404, {"error": "没有这个任务"})
        except (OSError, sqlite3.Error) as error:
            return self._send(h, 503, {"error": f"任务暂不可用：{type(error).__name__}"})
        if last and last["text"]:
            last["text"] = last["text"][:280]
        oldest = lambda items: sorted(({"id": item["id"], "at": item["updated_at"]} for item in items), key=lambda item: item["at"])   # noqa: E731
        return self._send(h, 200, {"id": rid, "owner": owner, "questions": oldest(self._questions(rid)),
                                   "comparisons": oldest(self._reviews(rid)), "last": last})

    @staticmethod
    def _every_task(research, tours=False):
        """Every task of this node, page by page, and the node id. 我来当一次 Agent tasks only when asked for."""
        query, items, node_id = {"limit": ["100"]}, [], None
        while True:
            page = research.list("research", query)
            items, node_id = items + page["items"], page["node_id"]
            if not page.get("next_cursor"):
                return [t for t in items if tours or not _is_tour(t["id"])], node_id
            query = {**query, "cursor": [page["next_cursor"]]}

    @staticmethod
    def _chains(tasks, created):
        """Tasks that follow one another (`follows`) as chains: each task's root, and each root's tasks in order (the
        root, then each task after the one it follows, siblings by creation). In a cycle its earliest task is the root."""
        order = lambda rid: (created.get(rid, 0), rid)

        def root(rid):
            seen = []
            while rid not in seen:
                seen.append(rid)
                if tasks[rid].get("follows") not in tasks:
                    return rid
                rid = tasks[rid]["follows"]
            return min(seen[seen.index(rid):], key=order)
        roots, children = {rid: root(rid) for rid in tasks}, collections.defaultdict(list)
        for rid, task in tasks.items():
            if rid != roots[rid] and task.get("follows") in tasks:
                children[task["follows"]].append(rid)

        def walk(rid, out):
            out.append(rid)
            for child in sorted(children[rid], key=order):
                if child not in out:
                    walk(child, out)
            return out
        return roots, {r: walk(r, []) for r in set(roots.values())}

    def _meeting_thumb_state(self):
        lock = getattr(self, "_meeting_thumb_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._meeting_thumb_lock = lock
        cache = getattr(self, "_meeting_thumb_cache", None)
        if cache is None:
            cache = collections.OrderedDict()
            self._meeting_thumb_cache = cache
        if not hasattr(self, "_meeting_thumb_bytes"):
            self._meeting_thumb_bytes = sum(len(v) for v in cache.values())
        inflight = getattr(self, "_meeting_thumb_inflight", None)
        if inflight is None:
            inflight = {}
            self._meeting_thumb_inflight = inflight
        return lock, cache, inflight

    def _meeting_thumb_cached(self, real_target, st, read_raw, max_dim=960):
        """Return lightweight JPEG thumbnail bytes with thread-safe LRU, byte budget, and per-key single-flight.

        Checks the in-memory cache BEFORE invoking `read_raw()`, so hot GET/HEAD hits never read multi-MB
        source PNGs from disk. Concurrent cold requests for the same image share a single decode.
        """
        max_items = 128
        max_total_bytes = 16 << 20
        max_single_bytes = 4 << 20
        lock, cache, inflight = self._meeting_thumb_state()
        key = (real_target, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size, max_dim)
        slot = None
        is_leader = False
        with lock:
            hit = cache.get(key)
            if hit is not None:
                cache.move_to_end(key)
                return hit
            slot = inflight.get(key)
            if slot is None:
                slot = {"event": threading.Event(), "result": None}
                inflight[key] = slot
                is_leader = True
        if not is_leader:
            slot["event"].wait(timeout=30.0)
            return slot["result"]

        out = None
        try:
            raw_data = read_raw()
            if len(raw_data) <= MEETING_MAX_BYTES:
                import io
                from PIL import Image
                with Image.open(io.BytesIO(raw_data)) as im:
                    if im.width * im.height <= 40_000_000:
                        if im.width > max_dim or im.height > max_dim:
                            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                        if im.mode in ("RGBA", "LA", "P"):
                            rgba = im.convert("RGBA")
                            bg = Image.new("RGB", rgba.size, (255, 255, 255))
                            bg.paste(rgba, mask=rgba.split()[-1])
                            im = bg
                        elif im.mode != "RGB":
                            im = im.convert("RGB")
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=82, optimize=True)
                        out = buf.getvalue()
        except Exception:  # noqa: BLE001 - Pillow absent or synthetic/invalid test image
            out = None
        finally:
            with lock:
                if out is not None and len(out) <= max_single_bytes:
                    old = cache.pop(key, None)
                    if old is not None:
                        self._meeting_thumb_bytes = max(0, self._meeting_thumb_bytes - len(old))
                    cache[key] = out
                    self._meeting_thumb_bytes += len(out)
                    while len(cache) > max_items or self._meeting_thumb_bytes > max_total_bytes:
                        _, evicted = cache.popitem(last=False)
                        self._meeting_thumb_bytes = max(0, self._meeting_thumb_bytes - len(evicted))
                slot["result"] = out
                inflight.pop(key, None)
                slot["event"].set()
        return out

    def _meeting(self, h, raw_path, query=""):
        """Serve node-local read-only meeting bundle files under self.meeting_dir, falling back to the
        built-in Tuesday quality solidification handbook page when no custom index exists."""
        prefix = "/dash/meeting/"
        if not raw_path.startswith(prefix):
            return self._send(h, 404, {"error": "not found"})
        suffix = raw_path[len(prefix):]
        if suffix == "tuesday":
            return self._static(h, "meeting-tuesday.html")
        if not suffix:
            rel_segs = ["MEETING.html"]
        else:
            rel_segs = []
            for raw_seg in suffix.split("/"):
                if not raw_seg or raw_seg in (".", "..") or "\\" in raw_seg or "\x00" in raw_seg:
                    return self._send(h, 404, {"error": "not found"})
                seg = unquote(raw_seg)
                if (not seg or seg in (".", "..") or "/" in seg or "\\" in seg
                        or any(ord(c) < 32 or ord(c) == 127 for c in seg)):
                    return self._send(h, 404, {"error": "not found"})
                rel_segs.append(seg)
        ext = os.path.splitext(rel_segs[-1])[1].lower()
        if ext not in MEETING_TYPES:
            return self._send(h, 404, {"error": "not found"})
        root = getattr(self, "meeting_dir", None)
        if not root or not os.path.isdir(root):
            if not suffix:
                return self._static(h, "meeting-tuesday.html")
            return self._send(h, 404, {"error": "not found"})
        real_root = os.path.realpath(root)
        real_target = os.path.realpath(os.path.join(real_root, *rel_segs))
        try:
            if os.path.commonpath([real_root, real_target]) != real_root or real_target == real_root:
                return self._send(h, 404, {"error": "not found"})
        except ValueError:
            return self._send(h, 404, {"error": "not found"})
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(real_target, flags)
        except OSError:
            if not suffix:
                return self._static(h, "meeting-tuesday.html")
            return self._send(h, 404, {"error": "not found"})
        raw_holder = []

        def _read_raw():
            nonlocal fd
            if raw_holder:
                return raw_holder[0]
            with os.fdopen(fd, "rb") as f:
                fd = None
                buf = f.read(MEETING_MAX_BYTES + 1)
            raw_holder.append(buf)
            return buf

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MEETING_MAX_BYTES:
                return self._send(h, 404, {"error": "not found"})
            q = parse_qs(query) if query else {}
            if q.get("thumb") == ["1"] and ext in (".png", ".jpg", ".jpeg", ".webp"):
                etag = f'"thumb-{st.st_dev:x}-{st.st_ino:x}-{st.st_mtime_ns:x}-{st.st_ctime_ns:x}-{st.st_size:x}"'
                inm = (h.headers.get("If-None-Match") or "") if getattr(h, "headers", None) is not None else ""
                if inm and any(tok.strip() in (etag, f"W/{etag}", "*") for tok in inm.split(",")):
                    return self._send(
                        h, 304, b"", "image/jpeg",
                        extra={"Cache-Control": "private, no-cache", "ETag": etag},
                    )
                thumb = self._meeting_thumb_cached(real_target, st, _read_raw)
                if thumb is not None:
                    return self._send(
                        h, 200, thumb, "image/jpeg",
                        extra={"Cache-Control": "private, no-cache", "ETag": etag},
                    )
                data = _read_raw()
                if len(data) > MEETING_MAX_BYTES:
                    return self._send(h, 404, {"error": "not found"})
                return self._send(h, 200, data, MEETING_TYPES[ext], extra={"Cache-Control": "private, no-cache"})
            data = _read_raw()
        except OSError:
            return self._send(h, 404, {"error": "not found"})
        finally:
            if fd is not None:
                os.close(fd)
        if len(data) > MEETING_MAX_BYTES:
            return self._send(h, 404, {"error": "not found"})
        extra = {"Cache-Control": "private, max-age=3600"} if ext in MEETING_CACHE_EXTS else None
        self._send(h, 200, data, MEETING_TYPES[ext], extra=extra)

    def _login_page(self, h, msg="", code=200):
        html = LOGIN_HTML.replace("{{msg}}", f'<p class="err" role="alert">{msg}</p>' if msg else "")
        if not self._pass():
            html = html.replace("{{hint}}", "节点上还没设置查看密码（~/.config/hgamey/dash.pass）")
        html = html.replace("{{hint}}", "")
        self._send(h, code, _versioned_links(html.encode()), "text/html; charset=utf-8")

    def _shot(self, h, serial="", taken=""):
        pat = (re.sub(r"[^0-9A-Za-z_-]", "_", serial) if serial else "*") + ".jpg"
        shots = sorted(glob.glob(os.path.join(self.shot_dir, pat)), key=_mtime)
        if not shots:
            return self._send(h, 404, {"error": "还没有截图"})
        # The overview asks for a shot by the time it was taken (&t=shot_at): that picture never changes, so the
        # browser may keep it instead of downloading every phone's picture again on each 8 s refresh.
        cache = {"Cache-Control": "private, max-age=86400"} if taken and taken == str(int(_mtime(shots[-1]))) else None
        self._send(h, 200, open(shots[-1], "rb").read(), "image/jpeg", extra=cache)

    # ── 任务 ──
    def _job_meta(self, jid):
        p = os.path.join(self.jobs_dir, jid, "meta.json")
        mt = _mtime(p)
        c = self.meta_cache.get(jid)
        if c and c[0] == mt:
            return c[1]
        m = _load(p)
        if m:
            self.meta_cache[jid] = (mt, m)
        return m

    def _alive(self, pid):
        try:
            os.kill(int(pid), 0)
            return True
        except (OSError, TypeError, ValueError):
            return False

    def _pretty_argv(self, jid, argv):
        jin = os.path.join(self.jobs_dir, jid, "in") + "/"
        jout = os.path.join(self.jobs_dir, jid, "out")
        out = []
        for a in argv or []:
            a = a.replace(jout, "@out")
            a = re.sub(re.escape(jin) + r"\d+/", "", a)
            out.append(_redact(a))
        return out

    def jobs(self, limit=JOBS_SHOWN):
        if self.job_service is not None:
            reader = NodeRead(self.job_service, self.job_service.data_root, os.path.dirname(os.path.abspath(__file__)))
            metas = reader.list_jobs({"limit": [str(max(1, min(int(limit), 100)))]})["items"]
        else:
            try:
                ids = {e.name for e in os.scandir(self.jobs_dir) if e.is_dir() and re.fullmatch(r"[0-9a-f]{12}", e.name)}
            except OSError:
                ids = set()
            metas = [m for jid in ids if (m := self._job_meta(jid))]
            metas.sort(key=lambda m: m.get("started", 0), reverse=True)
            metas = metas[:limit]
        out = []
        for m in metas:
            if self.job_service:
                state = "lost" if m.get("lost") else m["state"]
            elif "exit" in m:
                state = "finished"
            elif self._alive(m.get("pid")):
                state = "running"
            else:
                state = "lost"
            logp = os.path.join(self.jobs_dir, m["id"], "log")
            argv = m.get("argv") or []
            label = m.get("label") or next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--lock-label"), None)
            out.append({"id": m["id"], "label": label, "bin": m.get("bin"),
                        "argv": self._pretty_argv(m["id"], m.get("argv")), "started": m.get("started"),
                        "ended": m.get("ended"), "exit": m.get("exit"), "state": state,
                        "phase": m.get("phase"), "outcome": m.get("outcome"),
                        "storage_error": m.get("storage_error"),
                        **({key: m.get(key) for key in public_fields(None)} if self.job_service else public_fields(None)),
                        "recovery": {key: m["recovery"].get(key) for key in ("status", "reason")}
                        if isinstance(m.get("recovery"), dict) else None,
                        "log_bytes": os.path.getsize(logp) if os.path.exists(logp) else 0, "log_mtime": _mtime(logp)})
        return out

    def log_tail(self, jid, nbytes):
        if not re.fullmatch(r"[0-9a-f]{12}", jid or ""):
            return {"error": "bad job id"}
        p = os.path.join(self.jobs_dir, jid, "log")
        nbytes = max(1024, min(nbytes, 256 << 10))
        try:
            with open(p, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - nbytes))
                data = f.read()
        except OSError:
            return {"error": "no such job"}
        if size > nbytes:
            data = data.split(b"\n", 1)[-1]
        text = _redact(ANSI.sub(b"", data).decode(errors="replace"))
        return {"job": jid, "size": size, "text": text}

    # ── 实验证据扫描线程 ──
    def _job_meta(self, jid):
        try:
            return self.job_service.status(jid)
        except (KeyError, OSError, ValueError):
            return None

    def _job_holder(self, meta, jid, serial, everywhere, aimed=None, known=()):
        """The job's entry on this phone. A job that holds every phone works only on the ones it names:
        after @ in its lock label, after --device/--serial, or as a serial in its argv."""
        bound = (meta.get("device_binding") or {}).get("serial")
        if everywhere and bound and bound != serial:
            return None
        rid = meta.get("research_id")
        argv = meta.get("argv") or []
        targets = {aimed} if aimed else {
            argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("--device", "--extra-device", "--serial", "-s")
        } | {a for a in argv if a in known}
        kind = "global" if everywhere and not bound and targets and serial not in targets else "job"
        return {"kind": kind, "job_id": jid, "label": meta.get("label"), "actor_id": meta.get("actor_id"),
                "research_id": rid, "research_title": self._research_title(rid), "state": meta.get("state")}

    def _research_title(self, rid):
        if not rid or getattr(self.job_service, "research", None) is None:
            return None
        try:
            return self.job_service.research.get("research", rid)["data"].get("title")
        except (KeyError, OSError, ValueError):
            return None

    def _holder(self, serial, lock, known=()):
        """Who holds this phone: a node job (with its research and agent) or an outside lock label."""
        entry = next((e for e in (lock.get("lease") or {}).get("entries", [])
                      if e.get("serial") == serial and e.get("state") == "active" and e.get("label") != SAMPLING), None)
        jid, label = (entry or {}).get("job_id"), (entry or {}).get("label")
        held = _holders(lock.get("held_by")) if lock.get("status") == "held" else None
        global_job = aimed = None
        if not entry and held:
            # A node job's own label, or an experiment's lock under it: job-<id>[-<what>][@<serial>].
            match = re.fullmatch(r"job-([0-9a-f]{12})(?:-[^@]*)?(?:@(.+))?", held)
            if match:
                jid = global_job = match.group(1)
                aimed = match.group(2)
            elif "@" in held:  # experiments outside the node name their lock <label>@<serial>
                label = held if held.rsplit("@", 1)[1] == serial else None
            else:
                label = held
        if jid and self.job_service:
            meta = self._job_meta(jid)
            if meta:
                return self._job_holder(meta, jid, serial, bool(global_job), aimed, known)
        return {"kind": "external", "label": label} if label else None

    def _global_holder(self, serial, lock, known=()):
        if lock.get("status") != "held":
            return None
        held = _holders(lock.get("held_by"))
        match = re.fullmatch(r"job-([0-9a-f]{12})(?:-[^@]*)?(?:@(.+))?", held or "")
        if not match or not self.job_service:
            return None
        jid, aimed = match.groups()
        meta = self._job_meta(jid)
        entry = self._job_holder(meta, jid, serial, True, aimed, known) if meta else None
        return {**entry, "kind": "global"} if entry else None

    def _reservations(self):
        """Only actively running device-write jobs hold a scheduling reservation."""
        queue = getattr(getattr(self.job_service, "dispatch", None), "queue", None)
        if queue is None:
            return []
        try:
            return [row for row in queue.rows(("claimed",)) if device_scope(row["spec"])["scope"] != "none"]
        except (OSError, ValueError, sqlite3.Error):
            return []

    def _reserved(self, serial, owners, known=()):
        """The job that reserved this phone in the queue while it holds no lock, e.g. between measurements."""
        for row in owners:
            scope = device_scope(row["spec"])
            if scope["scope"] == "device" and serial not in (scope["binding"]["device_id"], scope["binding"]["serial"]):
                continue
            meta = self._job_meta(row["job_id"])
            entry = meta and self._job_holder(meta, row["job_id"], serial, False, known=known)
            if entry:
                return {**entry, "kind": "global" if scope["scope"] == "global" else "job", "reserved": True,
                        **({"state": "blocked"} if row["state"] == "blocked" else {})}
        return None

    def _tasks(self):
        """Open, recently delivered and closed tasks, newest first, with jobs still working for each. A chain of tasks
        (`follows`) is one row under its root: open while one of its tasks is, else delivered once one delivered, else
        closed. Time and reason come from its latest task in that state, the owner from the latest of them that has one,
        and jobs and the latest note from all of its tasks."""
        research = getattr(self.job_service, "research", None) if self.job_service else None
        queue = getattr(getattr(self.job_service, "dispatch", None), "queue", None)
        if research is None:
            return []
        # The center's rows include jobs it sent to other computers; those are read from its record of them.
        center = getattr(self.job_service, "center", None)
        try:
            tasks = {item["id"]: item for item in self._every_task(research)[0]}
            if center is not None:
                rows = (center.active_task_rows(("queued", "claimed", "blocked", "unknown"))
                        if hasattr(center, "active_task_rows") else center.task_rows())
            elif queue is not None:
                rows = queue.rows(("queued", "claimed", "blocked"))
            else:
                rows = []
        except (OSError, ValueError, sqlite3.Error, DirectoryError):
            return []
        jobs = collections.defaultdict(list)
        for row in rows:
            rid = row["spec"].get("research_id")
            if not rid or row["state"] not in ("queued", "claimed", "blocked", "unknown"):
                continue
            remote = center.remote(row["job_id"]) if center is not None else None
            if remote:
                try:
                    status, computer = center.status(row["job_id"]), center.node(remote["execution_node_id"])["name"]
                except (OSError, ValueError, KeyError, DirectoryError):
                    continue
                jobs[rid].append({"job_id": row["job_id"], "label": status.get("label"), "state": row["state"],
                                  "actor_id": status.get("actor_id"), "computer": computer,
                                  "public": {key: status.get(key) for key in ("state", "phase", "outcome", "lost", "queue", "stop_requested")}})
                continue
            meta = self._job_meta(row["job_id"]) or {}
            jobs[rid].append({"job_id": row["job_id"], "label": meta.get("label"), "state": row["state"],
                              "actor_id": meta.get("actor_id"),
                              "public": {"state": meta.get("state") or row["state"], "phase": meta.get("phase"),
                                         "outcome": meta.get("outcome"), "lost": meta.get("lost"),
                                         "queue": {"state": row["state"]}}})
        chains = collections.defaultdict(list)
        for rid, root in self._chains(tasks, {})[0].items():
            chains[root].append(tasks[rid])
        shown = []
        for root, members in chains.items():
            state = next((s for s in ("active", "delivered", "closed") if any(t["state"] == s for t in members)), None)
            if state:
                ranked = sorted((t for t in members if t["state"] == state), key=lambda t: t["updated_at"], reverse=True)
                shown.append((ranked[0], next((t["owner"] for t in ranked if t.get("owner")), None), root, members))
        shown.sort(key=lambda row: row[0]["updated_at"], reverse=True)
        # Each state keeps its own quota: many active tasks must not push every delivered report off the page.
        quota, out = {"active": 10, "delivered": 5, "closed": 10}, []
        for latest, owner, root, members in shown:
            state = latest["state"]
            if not quota[state]:
                continue
            quota[state] -= 1
            task = {"id": root, "title": tasks[root]["title"], "owner": owner, "state": state,
                    "updated_at": latest["updated_at"], "follow_ons": len(members) - 1,
                    "jobs": [job for t in members for job in jobs.get(t["id"], [])]}
            if state == "closed":
                task["state_reason"] = (research.get("research", latest["id"])["data"].get("state_reason") or "")[:200]
            elif state == "delivered":
                task["report_url"] = "/dash/research/report?" + urlencode({"id": latest["id"]})
            else:
                notes = [n for n in (self._latest_note(research, t["id"]) for t in members) if n]
                task["latest_note"] = max(notes, key=lambda n: n["updated_at"]) if notes else None
                # A first task already delivered or closed: the follow-on that moves, so the row can say which.
                if tasks[root]["state"] != "active":
                    task["now"] = {"id": latest["id"], "title": latest["title"], "first": tasks[root]["state"]}
            out.append(task)
        return out

    @staticmethod
    def _latest_note(research, rid):
        """The newest note of a task, so the home page can say what is happening without opening it."""
        try:
            items = research.list("note", {"research_id": [rid], "limit": ["1"]})["items"]
        except (OSError, ValueError, sqlite3.Error):
            return None
        if not items:
            return None
        note = items[0]
        return {"id": note["id"], "text": note["text"][:280], "actor_label": note.get("actor_label"),
                "auth_channel": note.get("auth_channel"), "updated_at": note["updated_at"]}

    def _disabled_agent_names(self):
        registry = getattr(self.job_service, "agents", None) if self.job_service else None
        if registry is None:
            return set()
        try:
            return {e["name"] for e in registry.list() if not e.get("enabled", True)}
        except (OSError, ValueError, sqlite3.Error):
            return set()

    def _is_archived_zombie(self, item, disabled_agents, now):
        updated = item.get("updated_at")
        if not isinstance(updated, (int, float)) or (now - updated) <= ZOMBIE_ITEM_MAX_AGE_S:
            return False
        actor = item.get("actor_label") or item.get("actor") or ""
        return (not actor) or (actor in disabled_agents)

    def _questions(self, research_id=None, *, include_archived=False, archived_counter=None):
        research = getattr(self.job_service, "research", None) if self.job_service else None
        if research is None:
            return []
        try:
            items = research.open_questions(research_id)
        except (OSError, ValueError, sqlite3.Error):
            return []
        now = _now()
        disabled = self._disabled_agent_names() if not include_archived else set()
        out = []
        archived = 0
        for item in items:
            if not include_archived and research_id is None and self._is_archived_zombie(item, disabled, now):
                archived += 1
                continue
            out.append({**item, "url": "/dash/research?" + urlencode({"kind": "research", "id": item["research_id"]}) + "#note-" + item["id"]})
        if archived_counter is not None:
            archived_counter.append(archived)
        return out

    def _reviews(self, research_id=None, *, include_archived=False, archived_counter=None):
        """Comparisons waiting for a person: open evaluation requests with no answer yet, newest first."""
        research = getattr(self.job_service, "research", None) if self.job_service else None
        if research is None:
            return []
        try:
            now = _now()
            disabled = self._disabled_agent_names() if not include_archived else set()
            archived = 0
            out, scope = [], {"research_id": [research_id]} if research_id else {}
            for item in research.list("request", {"state": ["open"], "limit": ["100"], **scope})["items"]:
                if item.get("feedback_count"):
                    continue
                record = research.get("request", item["id"])
                data, spec = record["data"], record["data"].get("evaluation") or {}
                if data.get("type") != "evaluation" or not spec:
                    continue
                actor_label = (record.get("audit") or {}).get("actor_label")
                row = {"id": record["id"], "research_id": record["research_id"], "title": data["title"],
                       "need": (data.get("need") or "")[:280], "actor_label": actor_label,
                       "updated_at": record["updated_at"], "items": len(spec.get("items") or spec.get("slots") or ())}
                if not include_archived and research_id is None and self._is_archived_zombie(row, disabled, now):
                    archived += 1
                    continue
                rid = record["research_id"]
                try:
                    title = research.get("research", rid)["data"].get("title")
                except ValueError:   # ResearchError: the research is gone
                    title = None
                row["research_title"] = title or rid
                row["url"] = "/dash/research?" + urlencode({"kind": "research", "id": rid}) + "#cmp-" + record["id"]
                out.append(row)
            if archived_counter is not None:
                archived_counter.append(archived)
            return out
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return []

    def _agents(self):
        """Every agent as a human sees it: who it is (its registration note), last check-in, what it says it is doing, what it still owes (unanswered
        guidance comes first) and the research it owns, read only, the same duties as its own check-in. Whether it is
        folded away (archived: idle three days, archived by hand, disabled) and when it was last active."""
        registry = getattr(self.job_service, "agents", None) if self.job_service else None
        if registry is None:
            return []
        try:
            out, latest = [], node_agents.activity(self.job_service)
            entries = registry.list()
            enabled = [e for e in entries if e.get("enabled", True)]
            checkins = [(e.get("checkin") or {}).get("at") for e in enabled]
            include_unbounded = any(c is None for c in checkins)
            numeric_checkins = [c for c in checkins if isinstance(c, (int, float))]
            min_checkin_at = min(numeric_checkins) if numeric_checkins else None
            snap = (
                agent_duties.build_snapshot(
                    self.job_service,
                    min_checkin_at=min_checkin_at,
                    include_unbounded=include_unbounded,
                )
                if enabled
                else None
            )
            for entry in entries:
                shown = node_agents.annotate(entry, latest)
                owed = (
                    agent_duties.duties(self.job_service, entry["name"], snapshot=snap)
                    if entry.get("enabled", True)
                    else None
                )
                out.append({"name": entry["name"], "note": entry.get("note") or None, "checkin_at": (entry.get("checkin") or {}).get("at"),
                            "status": entry.get("status"), "owes": [duty["kind"] for duty in owed["duties"]] if owed else [],
                            "research": [item["research_id"] for item in owed["research"]["mine"]] if owed else [],
                            "archived": shown["archived"], "activity_at": shown["activity"]["at"]})
            return out
        except (OSError, ValueError, sqlite3.Error):
            return []

    @staticmethod
    def _device_busy(serial, lock, registry):
        lease = lock.get("lease") or {}
        devices = (lease.get("device_scopes") or {}).get("devices") or []
        for device in registry.get("devices", []):
            aliases = device.get("aliases") or []
            if serial in aliases:
                state = next((item.get("status") for item in devices if item.get("device_id") == device.get("device_id")), None)
                if state is not None:
                    holding = [e for e in lease.get("entries", []) if e.get("state") == "active"
                               and (e.get("device_id") == device.get("device_id") or e.get("serial") in aliases)]
                    return state != "clear" and not (holding and all(e.get("label") == SAMPLING for e in holding))
                break
        # Without a registry scope, PF's lease entries still name the phone each holder has (a global entry, or one
        # whose phone is unknown, holds them all).
        entries = [e for e in lease.get("entries", []) if e.get("state") == "active"]
        if lock.get("status") != "free" and entries:
            return any(e.get("label") != SAMPLING and (e.get("scope") == "global" or e.get("serial") in (serial, None)) for e in entries)
        return lock.get("status") != "free" and not _sampling_only(lock.get("held_by"))

    # ── 汇总 ──
    def _build_summary(self, *, include_archived=False, include_retired=False):
        """Fast (<200ms) materialized overview snapshot for `/dash` — never wakes USB screenshot sampling."""
        now = _now()
        js = self.job_service
        local_node_id = getattr(js, "node_id", "") if js else ""
        local_name = "local"
        remote_nodes = []
        directory = getattr(js, "directory", None) if js else None
        if directory is not None:
            try:
                local_name = directory.get("local").get("name", "local")
            except Exception:  # noqa: BLE001
                local_name = "local"
            try:
                remote_nodes = directory.list()
            except Exception:  # noqa: BLE001
                remote_nodes = []
        reg_devices = []
        if js is not None:
            try:
                raw_reg = self._local_registry_cached()
                if isinstance(raw_reg, dict):
                    reg_devices = raw_reg.get("devices") if isinstance(raw_reg.get("devices"), list) else (raw_reg.get("items") or [])
            except Exception:  # noqa: BLE001
                reg_devices = []
        local_queue_snap = {}
        if js is not None and getattr(js, "dispatch", None) is not None and hasattr(js.dispatch, "snapshot"):
            try:
                local_queue_snap = js.dispatch.snapshot() or {}
            except (OSError, ValueError, sqlite3.Error):
                local_queue_snap = {}
        local_scopes_devs = list((((local_queue_snap.get("lease") or {}).get("device_scopes") or {}).get("devices") or []))
        local_remote = self._local_remote_nonblocking()
        local_fleet_snap = self.monitor.snapshot()
        fh = fleet_health.evaluate(
            local_node_id=local_node_id,
            local_node_name=local_name,
            local_fleet=local_fleet_snap,
            local_remote=local_remote,
            remote_nodes=remote_nodes,
            registered_devices=reg_devices,
            local_scopes_devices=local_scopes_devs,
            remote_seen_store=getattr(js, "remote_seen", None) if js else None,
            now=now,
            include_retired=include_retired,
        )
        pw = self._phone_work()
        # Derive busy device refs directly from the canonical `job_selection.phones` projection over the
        # exact same local/remote snapshots so `busy_device_refs` matches `/dash/api/phones` 1-to-1,
        # deduplicates dual-alias registrations, and excludes disappeared devices even on ready nodes.
        local_fleet_for_phones = local_fleet_snap
        if not (local_fleet_for_phones or {}).get("devices"):
            # Keep consistency when `fleet_health.evaluate` was mocked or supplied synthetic online local devices.
            fh_local = [
                {"serial": d.get("serial"), "model": d.get("model"), "online": bool(d.get("online"))}
                for d in fh["devices"]
                if d.get("node_id") == local_node_id and d.get("serial")
            ]
            if fh_local:
                local_fleet_for_phones = {"devices": fh_local, "stale": False}
        local_phones = job_selection.phones(
            local_node_id, "local", {"fleet": local_fleet_for_phones, "queue": local_queue_snap}, True
        )
        local_phone_by_exact = {}
        local_phone_by_norm = {}
        for ph in local_phones:
            if not ph.get("connected"):
                continue
            for key_s in [ph.get("serial"), *(ph.get("aliases") or [])]:
                if key_s:
                    local_phone_by_exact.setdefault(str(key_s), ph)
                    local_phone_by_norm.setdefault(fleet_health.normalize_serial(key_s), ph)
        active_remote_nodes = {n["node_id"] for n in fh["nodes"] if not n.get("local") and n.get("status") == "ready"}
        # "online" on a remote snapshot is the last phone reading. Once its
        # host disconnects it no longer counts as reachable on any dashboard.
        disconnected = {n["node_id"] for n in fh["nodes"] if not n.get("local")} - active_remote_nodes
        online_devices = sum(1 for d in fh["devices"] if d.get("online") and d.get("node_id") not in disconnected)
        remote_phone_by_ref = {}
        for entry in (remote_nodes or []):
            if not isinstance(entry, dict) or entry.get("node_id") not in active_remote_nodes:
                continue
            rnid = entry["node_id"]
            rsnap = entry.get("snapshot") or {}
            if not ((rsnap.get("fleet") or {}).get("devices")):
                fh_rem = [
                    {"serial": d.get("serial"), "model": d.get("model"), "online": bool(d.get("online"))}
                    for d in fh["devices"]
                    if d.get("node_id") == rnid and d.get("serial")
                ]
                if fh_rem:
                    rsnap = {**rsnap, "fleet": {"devices": fh_rem, "stale": False}}
            for ph in job_selection.phones(rnid, entry.get("name") or rnid[:8], rsnap, True):
                if ph.get("connected"):
                    remote_phone_by_ref[ph["ref"]] = ph

        busy_device_entries = []
        seen_busy_refs = set()
        for s, holder in (pw.get("local") or {}).items():
            ph = local_phone_by_exact.get(str(s)) or local_phone_by_norm.get(fleet_health.normalize_serial(s))
            if ph is None:
                continue
            ref = ph["ref"]
            if ref in seen_busy_refs:
                continue
            seen_busy_refs.add(ref)
            h = holder if isinstance(holder, dict) else {}
            busy_device_entries.append({
                "ref": ref,
                "node_id": local_node_id,
                "device_id": ph["device_id"],
                "serial": ph["serial"],
                "local": True,
                "job_id": h.get("job_id"),
                "label": h.get("label"),
            })
        for ref, holder in (pw.get("remote") or {}).items():
            if not isinstance(ref, str) or ref in seen_busy_refs:
                continue
            ph = remote_phone_by_ref.get(ref)
            if ph is None:
                continue
            seen_busy_refs.add(ref)
            h = holder if isinstance(holder, dict) else {}
            busy_device_entries.append({
                "ref": ref,
                "node_id": ph["node_id"],
                "device_id": ph["device_id"],
                "serial": ph["serial"],
                "local": False,
                "job_id": h.get("job_id"),
                "label": h.get("label"),
            })
        busy_device_refs = [e["ref"] for e in busy_device_entries]
        busy_count = len(busy_device_refs)

        redteam = {
            "approved": 0, "vetoed": 0, "vetoed_active": 0, "vetoed_superseded": 0,
            "pending_redteam": 0, "pending_vlm": 0, "superseded_count": 0,
            "total_current": 0, "approved_frames": 0, "pending_compact": 0, "pending_raw": 0,
        }
        results_svc = getattr(js, "results", None) if js else None
        signoff_svc = getattr(js, "redteam_signoff", None) if js else None
        if results_svc is not None:
            try:
                smap = signoff_svc.status_summary_map() if signoff_svc is not None else {}
                items, cursor = [], None
                while True:
                    q = {"datasets": ["1"], "limit": ["100"]}
                    if cursor:
                        q["cursor"] = [cursor]
                    page = results_svc.list(q)
                    items.extend(page["items"])
                    cursor = page.get("next_cursor")
                    if not cursor:
                        break
                for it in items:
                    rid = it["result_id"]
                    ds = it.get("dataset") or {}
                    st = (smap.get(rid) or {}).get("audit_status") or "pending_redteam"
                    is_sup = bool(it.get("superseded_by"))
                    if is_sup:
                        redteam["superseded_count"] += 1
                    if st in ("vetoed", "quarantined"):
                        redteam["vetoed"] += 1
                        if is_sup:
                            redteam["vetoed_superseded"] += 1
                        else:
                            redteam["vetoed_active"] += 1
                        continue
                    if is_sup:
                        continue
                    redteam["total_current"] += 1
                    if st in redteam:
                        redteam[st] += 1
                    if st == "approved" and isinstance(ds.get("frames"), (int, float)):
                        redteam["approved_frames"] += int(ds["frames"])
                    if st == "pending_redteam":
                        if "-compact" in rid:
                            redteam["pending_compact"] += 1
                        else:
                            redteam["pending_raw"] += 1
            except Exception:  # noqa: BLE001
                pass

        disks = []
        try:
            jobs_dir = getattr(self, "jobs_dir", None) or (getattr(js, "dir", None) if js else None)
            if jobs_dir:
                du = shutil.disk_usage(jobs_dir)
                disks.append({
                    "id": "center", "name": "中心盘 (ThinkCentre)",
                    "ok": True, "free_bytes": du.free, "total_bytes": du.total,
                    "used_pct": round((du.used / du.total) * 100.0, 1) if du.total else None,
                })
        except OSError:
            pass
        storage_svc = getattr(js, "dataset_storage", None) if js else None
        if storage_svc is not None:
            try:
                # Always read live non-blocking space snapshot directly (<0.1ms) without waiting on heavy dedup scan
                target_disks = []
                for t in getattr(storage_svc, "_targets", None) or []:
                    sp = storage_svc.probe_space_nonblocking(t)
                    tot, free = sp.get("total_bytes"), sp.get("free_bytes")
                    used_pct = round(((tot - free) / tot) * 100.0, 1) if (isinstance(tot, (int, float)) and tot > 0 and isinstance(free, (int, float))) else None
                    st_dev = None
                    tpath = t.get("path")
                    ssh_cfg = t.get("ssh") if isinstance(t.get("ssh"), dict) else {}
                    ssh_dest = str(ssh_cfg.get("destination") or "").strip()
                    disk_group = str(t.get("disk_group") or "").strip() or None
                    if isinstance(tpath, str) and tpath and t.get("kind", "directory") == "directory" and not ssh_dest:
                        try:
                            st_dev = os.stat(tpath).st_dev
                        except OSError:
                            st_dev = None
                    target_disks.append((
                        {
                            "id": t.get("id"), "name": t.get("name"), "role": t.get("role"),
                            "ok": bool(sp.get("ok")), "pending": bool(sp.get("pending")),
                            "free_bytes": free, "total_bytes": tot, "used_pct": used_pct,
                            "below_floor": bool(sp.get("below_floor")),
                        },
                        st_dev,
                        ssh_dest,
                        disk_group,
                    ))
                disks.extend(self._dedup_storage_disks(target_disks))
            except Exception:  # noqa: BLE001
                pass

        recent_jobs = []
        try:
            for j in self.jobs(limit=24):
                ts = j.get("started") or j.get("ended") or 0
                is_active = j.get("state") in ("running", "preparing", "queued", "blocked")
                if is_active or (isinstance(ts, (int, float)) and (now - ts) <= RECENT_JOBS_WINDOW_S):
                    recent_jobs.append({
                        "id": j["id"], "label": j.get("label"), "bin": j.get("bin"),
                        "state": j.get("state"), "phase": j.get("phase"), "outcome": j.get("outcome"),
                        "actor_id": j.get("actor_id"), "started": j.get("started"), "ended": j.get("ended"),
                    })
                if len(recent_jobs) >= 8:
                    break
        except Exception:  # noqa: BLE001
            pass

        meeting = {"present": False, "status": "missing", "url": "/dash/meeting/", "approved_db": redteam["approved"]}
        mdir = getattr(self, "meeting_dir", None)
        mfile = os.path.join(mdir, "MEETING.html") if mdir else None
        if mfile and os.path.isfile(mfile):
            meeting["present"] = True
            meeting["mtime"] = _mtime(mfile)
            st_meta = _load(os.path.join(mdir, "meeting-status.json"))
            if isinstance(st_meta, dict) and st_meta.get("live_truth") is True:
                meeting["status"] = "live"
            elif isinstance(st_meta, dict) and isinstance(st_meta.get("approved_count"), int):
                meeting["bundle_approved"] = st_meta["approved_count"]
                meeting["generated_at"] = st_meta.get("generated_at")
                meeting["status"] = "synced" if st_meta["approved_count"] == redteam["approved"] else "stale"
            else:
                meeting["status"] = "untracked"
        elif os.path.isfile(os.path.join(STATIC_DIR, "meeting-tuesday.html")):
            meeting["present"] = True
            meeting["status"] = "live"

        q_arch, r_arch = [], []
        questions = self._questions(include_archived=include_archived, archived_counter=q_arch)
        reviews = self._reviews(include_archived=include_archived, archived_counter=r_arch)
        task_counts = self._task_counts()

        return {
            "schema_version": 1,
            "generated_at": now,
            "fleet_health": {
                "ok": fh["ok"],
                "alerts": fh["alerts"],
                "nodes": fh["nodes"],
                "devices": fh["devices"],
                "retired_nodes": fh.get("retired_nodes") or [],
                "retired_devices": fh.get("retired_devices") or [],
                "online_devices": online_devices,
                "total_devices": len(fh["devices"]),
                "busy_devices": busy_count,
                "busy_device_refs": busy_device_refs,
                "busy_device_entries": busy_device_entries,
                "retired_nodes_count": len(fh.get("retired_nodes") or []),
                "retired_devices_count": len(fh.get("retired_devices") or []),
            },
            "redteam": redteam,
            "task_counts": task_counts,
            "storage": {"disks": disks},
            "recent_jobs": recent_jobs,
            "meeting": meeting,
            "questions": questions,
            "reviews": reviews,
            "archived_questions_count": q_arch[0] if q_arch else 0,
            "archived_reviews_count": r_arch[0] if r_arch else 0,
        }

    @staticmethod
    def _dedup_storage_disks(entries):
        """Transitively merge storage targets that share a `disk_group`, local `st_dev`, or identical
        `ssh.destination` FS (when neither declares a `disk_group` and `free_bytes` is within 0.5% drift).
        Order-independent via Union-Find; never merges distinct `disk_group`, distinct `ssh.destination`, or unknown identity."""
        def _split_name(name):
            s = str(name or "").strip()
            for o, c in (("（", "）"), ("(", ")")):
                if o in s and s.endswith(c):
                    head, _, tail = s.partition(o)
                    return head.strip(), tail[:-1].strip()
            return s, ""

        norm = []
        for entry in entries:
            if len(entry) == 4:
                disk, st_dev, ssh_dest, disk_group = entry
            else:
                disk, st_dev, ssh_dest = entry
                disk_group = None
            norm.append((dict(disk), st_dev, str(ssh_dest or "").strip(), str(disk_group or "").strip() or None))
        n = len(norm)
        if n == 0:
            return []

        parent = list(range(n))

        def _find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def _union(a, b):
            ra, rb = _find(a), _find(b)
            if ra != rb:
                if ra < rb:
                    parent[rb] = ra
                else:
                    parent[ra] = rb

        by_group = {}
        by_dev = {}
        ssh_buckets = {}
        for i, (disk, st_dev, ssh_dest, disk_group) in enumerate(norm):
            if disk_group:
                if disk_group in by_group:
                    _union(by_group[disk_group], i)
                else:
                    by_group[disk_group] = i
            if st_dev is not None:
                if st_dev in by_dev:
                    _union(by_dev[st_dev], i)
                else:
                    by_dev[st_dev] = i
            tot, free = disk.get("total_bytes"), disk.get("free_bytes")
            if (
                not disk_group
                and ssh_dest
                and disk.get("ok")
                and isinstance(tot, (int, float))
                and tot > 0
                and isinstance(free, (int, float))
            ):
                bkey = (ssh_dest, int(tot))
                drift_limit = max(int(tot * 0.005), 1 << 28)
                bucket = ssh_buckets.setdefault(bkey, [])
                for prev_i, prev_free in bucket:
                    if abs(int(prev_free) - int(free)) <= drift_limit:
                        _union(prev_i, i)
                bucket.append((i, free))

        groups = {}
        for i in range(n):
            groups.setdefault(_find(i), []).append(i)

        merged = []
        for root in sorted(groups):
            idxs = groups[root]
            base = dict(norm[idxs[0]][0])
            for idx in idxs[1:]:
                disk = norm[idx][0]
                base_ids = base.setdefault("merged_ids", [base["id"]])
                if disk.get("id") and disk["id"] not in base_ids:
                    base_ids.append(disk["id"])
                base_roles = base.setdefault("roles", [base["role"]] if base.get("role") else [])
                if disk.get("role") and disk["role"] not in base_roles:
                    base_roles.append(disk["role"])
                base["below_floor"] = bool(base.get("below_floor") or disk.get("below_floor"))
                free = disk.get("free_bytes")
                if isinstance(base.get("free_bytes"), (int, float)) and isinstance(free, (int, float)):
                    base["free_bytes"] = min(base["free_bytes"], free)
                if isinstance(base.get("used_pct"), (int, float)) and isinstance(disk.get("used_pct"), (int, float)):
                    base["used_pct"] = max(base["used_pct"], disk["used_pct"])
                p1, s1 = _split_name(base.get("name"))
                p2, s2 = _split_name(disk.get("name"))
                if p1 and p1 == p2 and s1 and s2:
                    parts = [x.strip() for x in s1.split("/") if x.strip()]
                    if s2 not in parts:
                        parts.append(s2)
                    base["name"] = f"{p1}（{' / '.join(parts)}）"
                elif disk.get("name") and disk["name"] not in str(base.get("name") or ""):
                    base["name"] = f"{base.get('name') or ''} / {disk['name']}".strip(" /")
            merged.append(base)
        return merged

    def summary(self, *, refresh=False, include_archived=False, include_retired=False):
        cache = getattr(self, "_summary_cache", None)
        if include_archived or include_retired or cache is None:
            return self._build_summary(include_archived=include_archived, include_retired=include_retired)
        return cache.get(refresh=refresh, sync_refresh=False)

    def home(self, h, *, include_archived=False):
        """首页：手机槽位 + 目标运行列表。"""
        runs = [r for r in self.goals.list() if not r.get("demo")]
        running = [r for r in runs if r["status"] in ("running", "paused") and not r["demo"]]  # 示例不占真手机
        snapshot = self.monitor.snapshot()
        lock = snapshot["lock"]
        lease_entries = (lock.get("lease") or {}).get("entries", [])
        fl = snapshot
        slots = []
        known = {d.get("serial") for d in fl.get("devices") or [] if d.get("serial")}
        owners = self._reservations() if self.job_service else []
        registry = {"devices": []}
        if self.job_service and self.job_service.bins.get("phonefarm"):
            try:
                registry = self._local_registry_cached()
            except RegistryError:
                pass
        local_scopes_devs = list((((lock.get("lease") or {}).get("device_scopes") or {}).get("devices") or []))
        if not local_scopes_devs and self.job_service and getattr(self.job_service, "dispatch", None) is not None:
            try:
                qsnap = self.job_service.dispatch.snapshot() or {}
                local_scopes_devs = list((((qsnap.get("lease") or {}).get("device_scopes") or {}).get("devices") or []))
            except (OSError, ValueError, sqlite3.Error):
                local_scopes_devs = []
        reg_devs = registry.get("devices") if isinstance(registry.get("devices"), list) else []
        local_node_id = getattr(self.job_service, "node_id", None) or "local"
        entity_of, peers_of, primary_of = fleet_health._build_entity_map(
            local_node_id, is_local=True, scopes_devices=local_scopes_devs, registered_devices=reg_devs,
        )
        local_last_seen_norm = {}
        for s_k, ts_v in (fl.get("last_seen") or {}).items():
            if isinstance(ts_v, (int, float)) and not isinstance(ts_v, bool):
                ns_k = fleet_health.normalize_serial(s_k)
                if ns_k and (ns_k not in local_last_seen_norm or float(ts_v) > local_last_seen_norm[ns_k]):
                    local_last_seen_norm[ns_k] = float(ts_v)

        def _dev_online(d_row):
            if d_row.get("online") is not None:
                return bool(d_row.get("online"))
            return str(d_row.get("state") or "").lower() == "device"

        def _dev_own_seen(d_row):
            return fleet_health.latest_seen_at(d_row.get("last_seen_at"), d_row.get("last_seen"))

        entity_order = []
        entity_groups = {}
        for d in fl.get("devices") or []:
            s_raw = d.get("serial")
            ns = fleet_health.normalize_serial(s_raw) if s_raw else ""
            ekey = entity_of(ns) if ns else (str(id(d)),)
            if ekey not in entity_groups:
                entity_order.append(ekey)
                entity_groups[ekey] = []
            entity_groups[ekey].append(d)

        now_home = _now()
        for ekey in entity_order:
            group = entity_groups[ekey]
            peers = peers_of.get(ekey, frozenset(ekey))
            primary = primary_of.get(ekey)

            def _slot_rank(d_row):
                s_r = d_row.get("serial") or ""
                ns_r = fleet_health.normalize_serial(s_r)
                own_ts = fleet_health.latest_seen_at(_dev_own_seen(d_row), local_last_seen_norm.get(ns_r))
                return (
                    1 if _dev_online(d_row) else 0,
                    own_ts if own_ts is not None else -1.0,
                    1 if ns_r == primary else 0,
                    ns_r,
                    str(s_r),
                )

            ranked = sorted(group, key=_slot_rank, reverse=True)
            rep = ranked[0]
            serial = rep.get("serial")
            group_serials = [d_row.get("serial") for d_row in ranked if d_row.get("serial")]
            any_online = any(_dev_online(d_row) for d_row in ranked)
            ts_cands = [_dev_own_seen(d_row) for d_row in ranked]
            for p in peers:
                if p in local_last_seen_norm:
                    ts_cands.append(local_last_seen_norm[p])
            merged_seen = fleet_health.latest_seen_at(*ts_cands)
            is_retired = fleet_health.is_device_retired(online=any_online, seen_at=merged_seen, now=now_home)

            goal = next((r for r in running if r.get("job_id") and any(
                e.get("job_id") == r["job_id"] and e.get("serial") in group_serials for e in lease_entries)), None)
            waiting = None
            if not goal:
                waiting = next((r for r in running if r["state"].get("device") in (*group_serials, None, "any")), None)
            shot_at = None
            for s_cand in group_serials:
                shot = os.path.join(self.shot_dir, re.sub(r"[^0-9A-Za-z_-]", "_", s_cand) + ".jpg")
                if os.path.exists(shot):
                    shot_at = int(_mtime(shot))
                    break
            holder = None
            global_holder = None
            for s_cand in group_serials:
                if holder is None:
                    h_cand = self._holder(s_cand, lock, known) or self._reserved(s_cand, owners, known)
                    if h_cand and h_cand.get("kind") == "global":
                        global_holder = global_holder or h_cand
                    elif h_cand:
                        holder = h_cand
                if global_holder is None:
                    global_holder = self._global_holder(s_cand, lock, known)
            registered = None
            for src_list in (reg_devs, local_scopes_devs):
                for device in src_list:
                    if not isinstance(device, dict):
                        continue
                    did = device.get("device_id") or device.get("id")
                    dev_aliases = device.get("aliases") or []
                    if any(s_cand in dev_aliases or s_cand == did for s_cand in group_serials):
                        registered = did
                        break
                if registered:
                    break

            def _first_val(fn):
                for d_row in ranked:
                    v = fn(d_row)
                    if v is not None:
                        return v
                return None

            model_str = _first_val(lambda r: " ".join(x for x in (r.get("brand"), r.get("model")) if x) or None)
            cleanups = []
            for d_row in ranked:
                for c_item in (d_row.get("cleanups") or []):
                    if c_item not in cleanups:
                        cleanups.append(c_item)
            online_out = True if any_online else (rep.get("online") if len(ranked) == 1 else False)
            slots.append({
                "serial": serial, "device_id": registered, "online": online_out, "state": rep.get("state"),
                "retired": is_retired,
                **({"last_seen": merged_seen} if merged_seen is not None else {}),
                "model": model_str, "os": _first_val(lambda r: r.get("os")),
                "battery_pct": _first_val(lambda r: (r.get("battery") or {}).get("level_pct")),
                "battery_status": _first_val(lambda r: (r.get("battery") or {}).get("status")),
                "on_battery": _first_val(lambda r: (r.get("battery") or {}).get("on_battery")),
                "soc_c": _first_val(lambda r: (r.get("thermal") or {}).get("soc_max_c")),
                "gpu_c": _first_val(lambda r: (r.get("thermal") or {}).get("gpu_c")),
                "battery_c": _first_val(lambda r: (r.get("battery") or {}).get("temp_c") or (r.get("thermal") or {}).get("battery_c")),
                "busy": any(self._device_busy(s_cand, lock, registry) for s_cand in group_serials),
                "light": rep.get("probe_depth") == "light",
                "screen_on": _first_val(lambda r: r.get("screen_on")),
                "holder": holder, "global_holder": global_holder, "cleanups": cleanups,
                "shot_at": shot_at,
                "goal": goal and {"run_id": goal["run_id"], "summary": goal["state"].get("goal_summary") or goal["intent"],
                                  "demo": goal["demo"]},
                "waiting_goal": waiting and {"run_id": waiting["run_id"],
                                             "summary": waiting["state"].get("goal_summary") or waiting["intent"],
                                             "holder": _holders(lock.get("held_by"))},
            })
        while len(slots) < SLOTS_MIN:
            slots.append(None)
        q_arch, r_arch = [], []
        tasks_list = self._tasks()
        t_counts = self._task_counts()
        t_counts["shown_delivered_chains"] = sum(1 for t in tasks_list if t.get("state") == "delivered")
        return {"now": _now(), "slots": slots, "elsewhere": self._elsewhere(), "tasks": tasks_list,
                "task_counts": t_counts,
                "questions": self._questions(include_archived=include_archived, archived_counter=q_arch),
                "reviews": self._reviews(include_archived=include_archived, archived_counter=r_arch),
                "archived_questions_count": q_arch[0] if q_arch else 0,
                "archived_reviews_count": r_arch[0] if r_arch else 0,
                "agents": self._agents(), "fleet_age_s": snapshot.get("age_s"),
                "fleet_err": snapshot.get("error"), "runs": runs, "steer": self.steered(h), "steer_configured": bool(self._steer_pass()),
                "harness_ready": self.goals.harness_support(),
                "busy": lock["status"] != "free" and not _sampling_only(lock.get("held_by")),
                "lock": {"status": lock.get("status"), "lease": lock.get("lease"),
                         "held_by": lock.get("held_by"), "since": lock.get("since"), "stale": lock.get("stale"),
                         "queue": lock.get("queue") or []}}

    def _elsewhere(self):
        """Phones on the other joined computers, grouped by computer, from their last report (nothing is sampled).
        `idle` only says a phone was last seen idle; its computer takes the lock when a job runs there. `connected`: the
        newest reading has it online, else `last_seen` is when one last did. `registered`: the phone is in that
        computer's device registry, so jobs can be sent to it."""
        directory = getattr(self.job_service, "directory", None) if self.job_service else None
        if directory is None:
            return []
        try:
            entries = directory.list()
        except (OSError, ValueError, DirectoryError):
            return []
        out, held = [], self._remote_holders()
        for entry in entries:
            snapshot, connected = entry.get("snapshot") or {}, entry["connection"]["status"] == "ready"
            phones = job_selection.phones(entry["node_id"], entry["name"], snapshot, connected)
            if not phones:
                continue
            fleet = snapshot.get("fleet") or {}
            row = []
            for phone in phones:
                seen = phone["observation"] or {}
                b, t = seen.get("battery") or {}, seen.get("thermal") or {}
                row.append({"ref": phone["ref"], "serial": phone["serial"], "idle": phone["idle"],
                            "connected": phone["connected"], "retired": bool(phone.get("retired")),
                            "last_seen": phone["last_seen"],
                            "model": " ".join(x for x in (seen.get("brand"), seen.get("model")) if x) or None,
                            "battery_pct": b.get("level_pct"), "soc_c": t.get("soc_max_c"),
                            "battery_c": b.get("temp_c") or t.get("battery_c"), "holder": held.get(phone["ref"]),
                            "registered": phone["device_binding"] is not None, "cleanups": seen.get("cleanups") or [],
                            "device_id": phone["device_id"] if phone["device_binding"] else None})
            out.append({"name": entry["name"], "node_id": entry["node_id"], "connected": connected,
                        "sampled_at": fleet.get("sampled_at"), "stale": bool(entry.get("stale") or fleet.get("stale", True)),
                        "phones": row})
        return out

    def _phone_work(self):
        """What each phone is working on, for 全部手机 on the 设备 page, read the way the home page reads it: this computer's
        phones by serial (its lock and queue), other computers' phones by ref (the center's record of the jobs it sent
        there). A phone in neither is idle. Each job's start time is added when it is known."""
        snapshot = self.monitor.snapshot()
        lock = snapshot["lock"]
        known = {d.get("serial") for d in snapshot.get("devices") or [] if d.get("serial")}
        owners = self._reservations() if self.job_service else []
        local = {}
        for serial in sorted(known):
            holder = self._holder(serial, lock, known) or self._reserved(serial, owners, known) or self._global_holder(serial, lock, known)
            if holder:
                local[serial] = {**holder, "started": (self._job_meta(holder["job_id"]) or {}).get("started") if holder.get("job_id") else None}
        center = getattr(self.job_service, "center", None) if self.job_service else None
        remote = {}
        for ref, holder in self._remote_holders().items():
            try:
                started = center.status(holder["job_id"]).get("started") if center.remote(holder["job_id"]) else None
            except (OSError, ValueError, KeyError, DirectoryError):
                started = None
            remote[ref] = {**holder, "started": started}
        return {"now": _now(), "local": local, "remote": remote}

    def _task_counts(self):
        """True chain-level and task-level counts (untruncated by the home display quota)."""
        research = getattr(self.job_service, "research", None) if self.job_service else None
        empty = {"active_chains": 0, "delivered_chains": 0, "closed_chains": 0,
                 "total_chains": 0, "delivered_tasks": 0, "total_tasks": 0}
        if research is None:
            return empty
        try:
            items = self._every_task(research)[0]
        except (OSError, ValueError, sqlite3.Error):
            return empty
        tasks = {item["id"]: item for item in items}
        chains = collections.defaultdict(list)
        for rid, root in self._chains(tasks, {})[0].items():
            chains[root].append(tasks[rid])
        active_c = delivered_c = closed_c = 0
        for members in chains.values():
            st = next((s for s in ("active", "delivered", "closed") if any(t["state"] == s for t in members)), None)
            if st == "active":
                active_c += 1
            elif st == "delivered":
                delivered_c += 1
            elif st == "closed":
                closed_c += 1
        return {
            "active_chains": active_c,
            "delivered_chains": delivered_c,
            "closed_chains": closed_c,
            "total_chains": len(chains),
            "delivered_tasks": sum(1 for t in items if t.get("state") == "delivered"),
            "total_tasks": len(items),
        }

    def _remote_holders(self):
        """The job working on each phone of another computer, by the phone's ref: the center's own record of the jobs
        it sent there (the phone it chose, the state last reported), excluding stale rows on disconnected/unknown nodes."""
        center = getattr(self.job_service, "center", None) if self.job_service else None
        directory = getattr(self.job_service, "directory", None) if self.job_service else None
        active_remote_nodes = set()
        if directory is None:
            return {}
        try:
            active_remote_nodes = {
                entry.get("node_id")
                for entry in directory.list()
                if isinstance(entry, dict) and (entry.get("connection") or {}).get("status") == "ready"
            }
        except (OSError, ValueError, sqlite3.Error):
            # Fail closed when directory state is unavailable so stale claimed rows never leak as busy.
            return {}
        try:
            if center is not None:
                records = (center.targets.active_rows(("claimed", "blocked"))
                           if hasattr(center.targets, "active_rows") else center.targets.rows())
            else:
                records = []
        except (OSError, ValueError, sqlite3.Error):
            return {}
        held = {}
        for record in records:
            phone, seen = record.get("device_selection") or {}, record.get("observation") or {}
            ref = phone.get("ref")
            if not ref or (seen.get("queue") or {}).get("state") not in ("claimed", "blocked"):
                continue
            target_nid = record.get("execution_node_id") or (ref.partition("/")[0] if "/" in ref else None)
            if active_remote_nodes is not None and target_nid not in active_remote_nodes:
                continue
            spec = record["request"]["spec"]
            held[ref] = {"kind": "job", "job_id": record["id"], "label": seen.get("label") or spec.get("label"),
                         "actor_id": seen.get("actor_id") or spec.get("actor_id"), "research_id": spec.get("research_id"),
                         "research_title": self._research_title(spec.get("research_id")), "state": seen.get("state")}
        return held

    def state(self):
        snapshot = self.monitor.snapshot()
        lock = snapshot["lock"]
        fl = snapshot
        shots = sorted(glob.glob(os.path.join(self.shot_dir, "*.jpg")), key=_mtime)
        shot = {"age_s": int(_now() - _mtime(shots[-1])), "at": int(_mtime(shots[-1]))} if shots else None
        return {"now": _now(), "lock": lock, "devices": fl.get("devices") or [], "notes": fl.get("notes") or [],
                "fleet_age_s": snapshot.get("age_s"), "fleet_err": snapshot.get("error"),
                "fleet_skip": snapshot.get("deferred"), "shot": shot, "jobs": self.jobs(), "hist": self.monitor.history(),
                "policy": {"shot_every_s": SHOT_EVERY_S, "free_grace_s": FREE_GRACE_S,
                           "fleet_every_free_s": FLEET_EVERY_FREE_S, "fleet_every_held_s": FLEET_EVERY_HELD_S}}


LOGIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>HGamey 实时看板</title><link rel="icon" href="/dash/static/mark.svg">
<style>
:root{color-scheme:light;--bg:#f3f7fb;--card:#fff;--ink:#152940;--sub:#506579;--line:#c7d2de;--acc:#154d9d;--btn:#1f5fbf;--bad:#b32534}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#0d151e;--card:#16222f;--ink:#f1f5fa;--sub:#b8cadb;--line:#435567;--acc:#8dbfff;--bad:#ff9898}}
body{margin:0;min-height:100dvh;display:grid;place-items:center;background:var(--bg);color:var(--ink);font:16px system-ui,-apple-system,"PingFang SC",sans-serif}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:30px;width:min(376px,calc(100vw - 32px));box-sizing:border-box}
h1{display:flex;align-items:center;gap:10px;margin:0;font-size:24px}.sub{color:var(--sub);margin:12px 0 24px}.err{color:var(--bad)}.hint{color:var(--sub);font-size:13px;margin:12px 0 0}
input,button{width:100%;box-sizing:border-box;font:inherit;padding:11px 12px;border-radius:9px;border:1px solid var(--line);background:transparent;color:var(--ink)}
:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
button{margin-top:14px;background:var(--btn);border:0;color:#fff;font-weight:600;cursor:pointer}
</style></head><body>
<form method="post" class="card">
<h1><img alt="" width="34" height="34" src="/dash/static/mark.svg">HGamey 实时看板</h1><p class="sub">登录后可查看采集进度与交付数据。</p>{{msg}}
<label for="view-password">查看密码</label>
<input id="view-password" style="margin-top:8px" type="password" name="pw" autofocus autocomplete="current-password" required>
<button type="submit">进入</button><p class="hint">{{hint}}</p></form></body></html>"""

NOT_FOUND_HTML = LOGIN_HTML.split("<body>")[0].replace("<title>HGamey 实时看板</title>", "<title>HGamey · 没有这个页面</title>") + """<body>
<style>a{color:var(--acc)}</style><div class="card"><h1>没有这个页面</h1><p class="sub">地址可能拼错了，或这个页面已经搬走。</p>
<p><a href="/dash">回到总览</a> · <a href="/dash/research">任务</a> · <a href="/dash/jobs">运行</a></p></div></body></html>"""
