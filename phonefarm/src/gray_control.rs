//! One live gray-layer owner; host-only clients publish bounded, immutable actions.
use crate::gray_eval_session::Parent;
use crate::gray_session::Session;
use crate::graylayer::{GrayCliAdmission, LayerApi};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashSet};
use std::ffi::CString;
use std::fs::{self, File, OpenOptions};
use std::io::{BufReader, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};

const DESCRIPTOR: &str = "session-control.json";
const CONTROL: &str = "gray-control";
const SCHEMA: &str = "phonefarm/gray-control@1";
const ACTION: &str = "phonefarm/gray-control-action@1";
const RECEIPT: &str = "phonefarm/gray-control-action-result@1";
const LIMIT: usize = 64 * 1024;
const MAX_REQUESTS: usize = 1024;
const FRAME_AGE_SECONDS: i64 = 30;
const REPLAY_MAX_FILE_BYTES: u64 = 256 * 1024 * 1024;
const REPLAY_MAX_TOTAL_BYTES: u64 = 512 * 1024 * 1024;
const REPLAY_MAX_FILES: usize = 4096;
const REPLAY_RECEIPT_FILE_LIST_LIMIT: usize = 128;
const REPLAY_DEFAULT_TIMEOUT_SECONDS: u64 = 90;
const ACTIONS: &[&str] = &[
    "capture",
    "sample",
    "quality",
    "tap",
    "swipe",
    "marker",
    "audit",
    "trigger",
    "replay",
    "narrow",
    "take_control",
    "release_control",
    "stop",
];
static STOP: AtomicBool = AtomicBool::new(false);
static TEMP_SEQUENCE: AtomicU64 = AtomicU64::new(0);

#[derive(Debug)]
struct Error {
    code: &'static str,
    message: String,
}
type Result<T> = std::result::Result<T, Error>;
fn err(code: &'static str, message: impl Into<String>) -> Error {
    Error {
        code,
        message: message.into(),
    }
}
impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        err(
            if e.kind() == std::io::ErrorKind::NotFound {
                "not_found"
            } else {
                "io_error"
            },
            e.to_string(),
        )
    }
}
fn device(e: String) -> Error {
    err("device_error", e)
}
fn now() -> String {
    chrono::Utc::now().to_rfc3339()
}
fn safe_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}
fn string<'a>(v: &'a Value, key: &str) -> Result<&'a str> {
    v[key]
        .as_str()
        .ok_or_else(|| err("invalid_request", format!("{key} must be a string")))
}
fn number(v: &Value, key: &str) -> Result<u64> {
    v[key].as_u64().ok_or_else(|| {
        err(
            "invalid_request",
            format!("{key} must be an unsigned integer"),
        )
    })
}

/// Pin the out directory. Every child access walks directory descriptors with
/// O_NOFOLLOW, including the final file; no check-then-follow mailbox paths.
struct Store {
    root: File,
    path: PathBuf,
}
impl Store {
    fn open(path: &Path) -> Result<Self> {
        if fs::symlink_metadata(path)?.file_type().is_symlink() {
            return Err(err("invalid_request", "out must not be a symlink"));
        }
        let path = path.canonicalize()?;
        let root = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(&path)?;
        Ok(Self { root, path })
    }
    fn parent(&self, rel: &str) -> Result<(File, CString)> {
        let mut parts = Vec::new();
        for part in Path::new(rel).components() {
            match part {
                Component::Normal(s) => parts.push(
                    CString::new(s.as_encoded_bytes())
                        .map_err(|_| err("invalid_request", "NUL path"))?,
                ),
                _ => {
                    return Err(err(
                        "invalid_request",
                        "path must be relative and contain no traversal",
                    ))
                }
            }
        }
        let name = parts
            .pop()
            .ok_or_else(|| err("invalid_request", "empty path"))?;
        let mut dir = self.root.try_clone()?;
        for part in parts {
            let fd = unsafe {
                libc::openat(
                    dir.as_raw_fd(),
                    part.as_ptr(),
                    libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                )
            };
            if fd < 0 {
                return Err(std::io::Error::last_os_error().into());
            }
            dir = unsafe { File::from_raw_fd(fd) };
        }
        Ok((dir, name))
    }
    fn open_file(&self, rel: &str, flags: i32) -> Result<File> {
        let (dir, name) = self.parent(rel)?;
        let fd = unsafe {
            libc::openat(
                dir.as_raw_fd(),
                name.as_ptr(),
                flags | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                0o600,
            )
        };
        if fd < 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let file = unsafe { File::from_raw_fd(fd) };
        if !file.metadata()?.is_file() {
            return Err(err(
                "invalid_request",
                "control record is not a regular file",
            ));
        }
        Ok(file)
    }
    fn read(&self, rel: &str) -> Result<Value> {
        self.read_limit(rel, LIMIT)
    }
    fn read_limit(&self, rel: &str, limit: usize) -> Result<Value> {
        let file = self.open_file(rel, libc::O_RDONLY)?;
        if file.metadata()?.len() > limit as u64 {
            return Err(err("invalid_request", "control record exceeds read limit"));
        }
        let mut bytes = Vec::new();
        file.take((limit + 1) as u64).read_to_end(&mut bytes)?;
        if bytes.len() > limit {
            return Err(err(
                "invalid_request",
                "control record grew beyond read limit",
            ));
        }
        serde_json::from_slice(&bytes)
            .map_err(|e| err("invalid_request", format!("invalid control JSON: {e}")))
    }
    fn optional(&self, rel: &str) -> Result<Option<Value>> {
        match self.read(rel) {
            Ok(v) => Ok(Some(v)),
            Err(e) if e.code == "not_found" => Ok(None),
            Err(e) => Err(e),
        }
    }
    fn write(&self, rel: &str, value: &Value, replace: bool) -> Result<()> {
        let bytes = serde_json::to_vec_pretty(value).map_err(|e| err("io_error", e.to_string()))?;
        self.write_bytes(rel, &bytes, replace)
    }
    fn write_bytes(&self, rel: &str, bytes: &[u8], replace: bool) -> Result<()> {
        let (dir, name) = self.parent(rel)?;
        let tmp = CString::new(format!(
            ".control-{}-{}",
            std::process::id(),
            TEMP_SEQUENCE.fetch_add(1, Ordering::Relaxed)
        ))
        .unwrap();
        let fd = unsafe {
            libc::openat(
                dir.as_raw_fd(),
                tmp.as_ptr(),
                libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                0o600,
            )
        };
        if fd < 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let mut file = unsafe { File::from_raw_fd(fd) };
        let saved = (|| -> Result<()> {
            file.write_all(bytes)?;
            file.sync_all()?;
            let code = unsafe {
                if replace {
                    libc::renameat(
                        dir.as_raw_fd(),
                        tmp.as_ptr(),
                        dir.as_raw_fd(),
                        name.as_ptr(),
                    )
                } else {
                    libc::linkat(
                        dir.as_raw_fd(),
                        tmp.as_ptr(),
                        dir.as_raw_fd(),
                        name.as_ptr(),
                        0,
                    )
                }
            };
            if code != 0 {
                return Err(std::io::Error::last_os_error().into());
            }
            dir.sync_all()?;
            Ok(())
        })();
        unsafe {
            libc::unlinkat(dir.as_raw_fd(), tmp.as_ptr(), 0);
        }
        saved
    }
    fn mkdir(&self, rel: &str) -> Result<()> {
        let (dir, name) = self.parent(rel)?;
        if unsafe { libc::mkdirat(dir.as_raw_fd(), name.as_ptr(), 0o700) } != 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        dir.sync_all()?;
        Ok(())
    }
    fn lock(&self, name: &str, wait: Duration) -> Result<File> {
        let file = self.open_file(&format!("{CONTROL}/{name}.lock"), libc::O_RDWR)?;
        let until = Instant::now() + wait;
        loop {
            match file.try_lock() {
                Ok(()) => return Ok(file),
                Err(std::fs::TryLockError::WouldBlock) if Instant::now() < until => {
                    std::thread::sleep(Duration::from_millis(10))
                }
                Err(std::fs::TryLockError::WouldBlock) => {
                    return Err(err("conflict", format!("{name} is busy")))
                }
                Err(e) => return Err(err("io_error", e.to_string())),
            }
        }
    }
    fn live(&self) -> Result<bool> {
        match self.lock("owner", Duration::ZERO) {
            Ok(_) => Ok(false),
            Err(e) if e.code == "conflict" => Ok(true),
            Err(e) => Err(e),
        }
    }
    fn requests(&self) -> Result<Vec<Value>> {
        // Directory entries are obtained from the pinned descriptor, then each
        // request is independently opened under it without following symlinks.
        let (dir, name) = self.parent(&format!("{CONTROL}/requests/_"))?;
        drop(name);
        let dup = unsafe { libc::dup(dir.as_raw_fd()) };
        if dup < 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let stream = unsafe { libc::fdopendir(dup) };
        if stream.is_null() {
            unsafe {
                libc::close(dup);
            }
            return Err(std::io::Error::last_os_error().into());
        }
        let mut names = Vec::new();
        loop {
            let entry = unsafe { libc::readdir(stream) };
            if entry.is_null() {
                break;
            }
            let name = unsafe { std::ffi::CStr::from_ptr((*entry).d_name.as_ptr()) }
                .to_string_lossy()
                .into_owned();
            if name.starts_with('.') {
                continue;
            }
            names.push(name);
            if names.len() > MAX_REQUESTS {
                unsafe {
                    libc::closedir(stream);
                }
                return Err(err("invalid_request", "too many control requests"));
            }
        }
        unsafe {
            libc::closedir(stream);
        }
        let mut values = Vec::new();
        for name in names {
            let id = name
                .strip_suffix(".json")
                .filter(|s| safe_id(s))
                .ok_or_else(|| err("invalid_request", "invalid mailbox filename"))?;
            let value = self.read(&format!("{CONTROL}/requests/{name}"))?;
            if value["request"]["request_id"] != id {
                return Err(err("invalid_request", "request identity mismatch"));
            }
            number(&value, "sequence")?;
            values.push(value);
        }
        values.sort_by_key(|v| v["sequence"].as_u64().unwrap());
        if values
            .windows(2)
            .any(|p| p[0]["sequence"] == p[1]["sequence"])
        {
            return Err(err("invalid_request", "duplicate mailbox sequence"));
        }
        Ok(values)
    }
}

#[derive(Default)]
struct Args {
    command: String,
    out: Option<PathBuf>,
    session: Option<PathBuf>,
    serial: Option<String>,
    binding: Option<crate::device_registry::DeviceBinding>,
    package: Option<String>,
    mode: String,
    api: LayerApi,
    so: Option<String>,
    actor: String,
    origin: String,
    power_policy: String,
    wm_size: Option<String>,
    wm_density: Option<u32>,
    knobs: BTreeMap<String, String>,
    seconds: u64,
    request: Option<String>,
    request_id: Option<String>,
    keep: bool,
    help: bool,
}
pub fn handles(args: &[String]) -> bool {
    args.first().is_some_and(|s| {
        matches!(
            s.as_str(),
            "session" | "session-status" | "session-action" | "session-recover"
        )
    })
}
fn parse(args: &[String]) -> Result<Args> {
    if !handles(args) {
        return Err(err("invalid_request", "unknown gray control entry"));
    }
    let mut a = Args {
        command: args[0].clone(),
        actor: "agent".into(),
        origin: "device".into(),
        power_policy: "observe".into(),
        seconds: 900,
        ..Args::default()
    };
    let mut serial_count = 0;
    let mut i = 1;
    while i < args.len() {
        let key = args[i].as_str();
        if matches!(key, "--help" | "-h") {
            a.help = true;
            i += 1;
            continue;
        }
        if key == "--json" {
            i += 1;
            continue;
        }
        if key == "--keep-prop" && a.command == "session" {
            a.keep = true;
            i += 1;
            continue;
        }
        let allowed = match a.command.as_str() {
            "session" => matches!(
                key,
                "--out"
                    | "--serial"
                    | "--package"
                    | "--mode"
                    | "--api"
                    | "--so"
                    | "--actor-id"
                    | "--evidence-origin"
                    | "--max-seconds"
                    | "--power-policy"
                    | "--wm-size"
                    | "--wm-density"
                    | "--knob"
                    | "--device-binding"
            ),
            "session-status" => matches!(key, "--out" | "--request-id"),
            "session-action" => matches!(key, "--out" | "--request"),
            "session-recover" => matches!(key, "--session" | "--serial"),
            _ => false,
        };
        if !allowed {
            return Err(err("invalid_request", format!("unknown option {key}")));
        }
        i += 1;
        let value = args
            .get(i)
            .ok_or_else(|| err("invalid_request", format!("{key} requires a value")))?;
        match key {
            "--out" => a.out = Some(value.into()),
            "--session" => a.session = Some(value.into()),
            "--serial" => { a.serial = Some(value.clone()); serial_count += 1; }
            "--device-binding" => {
                if a.binding.is_some() { return Err(err("invalid_request", "duplicate device binding")); }
                a.binding = Some(crate::device_registry::parse_binding(value)
                    .map_err(|e| err("invalid_request", e))?);
            }
            "--package" => a.package = Some(value.clone()),
            "--mode" => a.mode = value.clone(),
            "--api" => {
                a.api = LayerApi::parse(value).map_err(|e| err("invalid_request", e))?;
            }
            "--so" => a.so = Some(value.clone()),
            "--actor-id" => a.actor = value.clone(),
            "--evidence-origin" => a.origin = value.clone(),
            "--power-policy" => a.power_policy = value.clone(),
            "--wm-size" => {
                a.wm_size = Some(
                    crate::gray_session::parse_wm_size(value)
                        .map_err(|e| err("invalid_request", e))?,
                );
            }
            "--wm-density" => {
                a.wm_density = Some(
                    crate::gray_session::parse_wm_density(value)
                        .map_err(|e| err("invalid_request", e))?,
                );
            }
            "--knob" => {
                let (raw_name, raw_val) = value
                    .split_once('=')
                    .ok_or_else(|| err("invalid_request", "--knob requires NAME=VALUE"))?;
                let prop = crate::gray_session::normalize_knob_name(raw_name)
                    .map_err(|e| err("invalid_request", e))?;
                crate::gray_session::validate_knob_value(raw_val)
                    .map_err(|e| err("invalid_request", e))?;
                a.knobs.insert(prop, raw_val.to_owned());
            }
            "--request" => a.request = Some(value.clone()),
            "--request-id" => a.request_id = Some(value.clone()),
            "--max-seconds" => {
                a.seconds = value
                    .parse()
                    .map_err(|_| err("invalid_request", "max-seconds must be an integer"))?
            }
            _ => unreachable!(),
        }
        i += 1;
    }
    if a.help {
        return Ok(a);
    }
    if a.command == "session-recover" {
        if a.session.is_none() || a.serial.is_none() {
            return Err(err(
                "invalid_request",
                "recover requires --session and --serial",
            ));
        }
    } else if a.out.is_none() {
        return Err(err("invalid_request", "--out is required"));
    }
    if a.command == "session" {
        if a.binding.as_ref().is_some_and(|b| serial_count != 1 || a.serial.as_deref() != Some(&b.serial)) {
            return Err(err("invalid_request", "device binding requires exactly one matching explicit serial"));
        }
        if a.serial.as_ref().is_none_or(|s| s.is_empty())
            || a.package
                .as_ref()
                .is_none_or(|p| !crate::graylayer::valid_package(p))
        {
            return Err(err(
                "invalid_request",
                "session requires explicit --serial and valid --package",
            ));
        }
        if !(1..=3600).contains(&a.seconds)
            || !safe_id(&a.actor)
            || !matches!(a.origin.as_str(), "device" | "synthetic")
            || !matches!(a.power_policy.as_str(), "observe" | "battery")
        {
            return Err(err(
                "invalid_request",
                "invalid budget, actor, evidence origin or power policy",
            ));
        }
        if !matches!(
            a.mode.as_str(),
            "probe"
                | "target"
                | "passdump"
                | "loadop"
                | "frameaudit"
                | "frameaudit-ts"
                | "replay"
                | "copyprobe"
                | "upop"
        ) {
            return Err(err(
                "invalid_request",
                "an explicit supported --mode is required",
            ));
        }
        if a.api == LayerApi::Gles && !matches!(a.mode.as_str(), "probe" | "frameaudit" | "replay") {
            return Err(err(
                "invalid_request",
                "GLES session supports --mode probe, frameaudit, or replay",
            ));
        }
        if a.mode == "replay"
            && ((a.api == LayerApi::Vulkan && a.knobs.contains_key("debug.knobs.framedump_dir"))
                || (a.api == LayerApi::Gles && a.knobs.contains_key("debug.knobs.gles_replay_base")))
        {
            return Err(err(
                "invalid_request",
                "replay directory knob is managed by replay mode",
            ));
        }
    }
    if a.command == "session-action" && a.request.is_none() {
        return Err(err("invalid_request", "--request is required"));
    }
    if a.request_id.as_ref().is_some_and(|id| !safe_id(id)) {
        return Err(err("invalid_request", "invalid request ID"));
    }
    Ok(a)
}
pub(crate) fn uses_device_binding(args: &[String]) -> bool {
    parse(args).is_ok_and(|a| !a.help && a.command == "session" && a.binding.is_some())
}
pub fn admission(args: &[String]) -> std::result::Result<GrayCliAdmission, String> {
    let a = parse(args).map_err(|e| e.message)?;
    if a.help {
        return Ok(GrayCliAdmission::Help);
    }
    Ok(if a.command == "session" {
        crate::graylayer::mode_admission_rejection(&a.mode, a.so.is_some())
            .map(GrayCliAdmission::Reject)
            .unwrap_or(GrayCliAdmission::Proceed)
    } else {
        GrayCliAdmission::Proceed
    })
}
pub fn run(args: &[String]) -> i32 {
    let result = (|| -> Result<(Value, i32)> {
        let a = parse(args)?;
        if a.help {
            return Ok((
                json!({"usage":"gray-layer session --mode MODE --package PKG --serial S --out DIR [--max-seconds 900] [--power-policy observe|battery] [--knob NAME=VALUE]...; session-status --out DIR [--request-id ID] --json; session-action --out DIR --request FILE|- --json; session-recover --session DIR --serial S --json"}),
                0,
            ));
        }
        if a.command == "session" {
            if let Some(v) = crate::graylayer::mode_admission_rejection(&a.mode, a.so.is_some()) {
                return Ok((v, 2));
            }
        }
        match a.command.as_str() {
            "session" => start(&a),
            "session-recover" => recover(&a),
            "session-status" => {
                let store = Store::open(a.out.as_ref().unwrap())?;
                let d = descriptor(&store)?;
                Ok((
                    if let Some(id) = a.request_id {
                        receipt(&store, &d, &id)?
                    } else {
                        observed(&store, d)?
                    },
                    0,
                ))
            }
            "session-action" => {
                let store = Store::open(a.out.as_ref().unwrap())?;
                let req = read_request(a.request.as_ref().unwrap())?;
                Ok((publish(&store, &req)?, 0))
            }
            _ => unreachable!(),
        }
    })();
    match result {
        Ok((v, code)) => {
            println!("{v}");
            code
        }
        Err(e) => {
            println!(
                "{}",
                json!({"schema":"phonefarm/gray-control-error@1","code":e.code,"error":e.message})
            );
            2
        }
    }
}

fn descriptor(store: &Store) -> Result<Value> {
    let mut d = store.read(DESCRIPTOR)?;
    if d["schema"] != SCHEMA || d["producer"] != "phonefarm" {
        return Err(err("invalid_request", "unrecognized control descriptor"));
    }
    let sid = string(&d, "session_id")?;
    let rel = string(&d, "session_path")?;
    if !safe_id(sid) || !sid.starts_with("gray-session-") || sid != rel {
        return Err(err("invalid_request", "invalid session identity/path"));
    }
    let m = store.read_limit(
        &format!("{rel}/session.json"),
        crate::gray_session::CONTROL_SESSION_JSON_LIMIT,
    )?;
    if !matches!(
        m["schema"].as_str(),
        Some("phonefarm/gray-capture-session@2" | "phonefarm/gray-capture-session@3")
    ) || m["completion_owner"] != "gray_layer_control"
        || m["control_session_id"] != sid
        || m["serial"] != d["serial"]
        || m["package"] != d["package"]
        || m.get("device_binding") != d.get("device_binding")
        || m.get("lease_scope") != d.get("lease_scope")
    {
        return Err(err(
            "invalid_request",
            "descriptor does not match its control session",
        ));
    }
    if d["action_capabilities"]["sample"] == 2 && m["schema"] != "phonefarm/gray-capture-session@3"
    {
        return Err(err(
            "invalid_request",
            "finite input capability requires a bound resource parent",
        ));
    }
    if m["schema"] == "phonefarm/gray-capture-session@3" {
        let parent_schema = crate::gray_session::control_parent_schema(&m["control_resources"])
            .map_err(|e| err("invalid_request", e))?;
        if d["action_capabilities"]["sample"] == 2
            && !crate::gray_session::control_parent_supports_input(parent_schema)
        {
            return Err(err(
                "invalid_request",
                "finite input capability does not match its resource parent",
            ));
        }
        let parent = store.read_limit(&format!("{rel}/eval-session.json"), 8 * 1024 * 1024)?;
        if parent["schema"] != parent_schema
            || ["token", "serial", "completion_owner", "device_binding", "lease_scope"]
                .iter()
                .any(|k| parent["identity"][*k] != m[*k])
        {
            return Err(err(
                "invalid_request",
                "control resource parent is missing or mismatched",
            ));
        }
        if d.get("power").is_some() {
            d["power"] = crate::gray_eval_session::control_power_snapshot(&parent)
                .map_err(|e| err("invalid_request", e))?;
        }
    }
    if !d["job_id"].is_null()
        && !d["job_id"]
            .as_str()
            .is_some_and(crate::lease_receipt::valid_job_id)
    {
        return Err(err("invalid_request", "invalid descriptor job ID"));
    }
    if let Some(label) = d["latest_quality"]["label"].as_str() {
        if !safe_id(label) {
            return Err(err("invalid_request", "invalid quality label"));
        }
        let path = format!("{CONTROL}/quality/{label}/quality.json");
        let quality = store.read(&path)?;
        crate::gray_quality::validate(&quality, &d, label, &path)
            .map_err(|e| err("invalid_request", e))?;
        d["latest_quality"] = crate::gray_quality::summary(&quality);
    }
    Ok(d)
}
fn observed(store: &Store, mut d: Value) -> Result<Value> {
    let live = store.live()?;
    d["live_owner"] = json!(live);
    if !live && d["phase"] != "closed" {
        d["phase"] = json!("recovery_required");
        d["accepting"] = json!(false);
        d["allowed_actions"] = json!([]);
        d["recovery"]["status"] = json!("required");
        d["recovery"]["error"] = json!("owner is not running; reconnect cannot replay actions");
    }
    Ok(d)
}
fn read_request(path: &str) -> Result<Value> {
    let mut bytes = Vec::new();
    if path == "-" {
        std::io::stdin()
            .take((LIMIT + 1) as u64)
            .read_to_end(&mut bytes)?;
    } else {
        File::open(path)?
            .take((LIMIT + 1) as u64)
            .read_to_end(&mut bytes)?;
    }
    if bytes.len() > LIMIT {
        return Err(err("invalid_request", "request exceeds 64 KiB"));
    }
    let v = serde_json::from_slice(&bytes).map_err(|e| err("invalid_request", e.to_string()))?;
    validate_request(&v)?;
    Ok(v)
}
fn exact(v: &Value, keys: &[&str]) -> Result<()> {
    let o = v
        .as_object()
        .ok_or_else(|| err("invalid_request", "expected object"))?;
    if o.len() != keys.len() || !keys.iter().all(|k| o.contains_key(*k)) {
        return Err(err(
            "invalid_request",
            format!("expected fields: {}", keys.join(",")),
        ));
    }
    Ok(())
}
fn validate_request(r: &Value) -> Result<()> {
    exact(
        r,
        &[
            "schema",
            "request_id",
            "session_id",
            "actor_id",
            "control_epoch",
            "action",
            "params",
        ],
    )?;
    if r["schema"] != ACTION {
        return Err(err("invalid_request", "unknown action schema"));
    }
    for key in ["request_id", "session_id", "actor_id"] {
        if !safe_id(string(r, key)?) {
            return Err(err("invalid_request", format!("invalid {key}")));
        }
    }
    number(r, "control_epoch")?;
    let p = &r["params"];
    match string(r, "action")? {
        "capture" | "marker" | "narrow" | "release_control" | "stop" => exact(p, &[])?,
        "quality" => {
            exact(p, &["op", "label"])?;
            if !matches!(string(p, "op")?, "begin" | "checkpoint" | "finish")
                || !safe_id(string(p, "label")?)
            {
                return Err(err(
                    "invalid_request",
                    "quality requires begin/checkpoint/finish and a 1–64 character safe label",
                ));
            }
        }
        "sample" => {
            let mut fields = vec!["seconds"];
            if p.get("render_comm").is_some() {
                fields.push("render_comm");
            }
            if p.get("input").is_some() {
                fields.extend(["input", "frame_id"]);
                if !safe_id(string(p, "frame_id")?) {
                    return Err(err("invalid_request", "invalid sample frame_id"));
                }
            }
            exact(p, &fields)?;
            crate::gray_script::Plan::control(p.get("input"), number(p, "seconds")?)
                .map_err(|e| err("invalid_request", e))?;
            if let Some(comm) = p.get("render_comm") {
                let comm = comm
                    .as_str()
                    .ok_or_else(|| err("invalid_request", "render_comm must be a string"))?;
                if comm.is_empty() || comm.len() > 64 || comm.chars().any(char::is_control) {
                    return Err(err(
                        "invalid_request",
                        "render_comm must be 1..64 bytes without control characters",
                    ));
                }
            }
        }
        "tap" => {
            exact(p, &["x", "y", "frame_id"])?;
            coordinates(p, &["x", "y"])?;
            if !safe_id(string(p, "frame_id")?) {
                return Err(err("invalid_request", "invalid frame_id"));
            }
        }
        "swipe" => {
            exact(p, &["x1", "y1", "x2", "y2", "duration_ms", "frame_id"])?;
            coordinates(p, &["x1", "y1", "x2", "y2"])?;
            if !(1..=10000).contains(&number(p, "duration_ms")?) || !safe_id(string(p, "frame_id")?)
            {
                return Err(err("invalid_request", "invalid swipe duration/frame_id"));
            }
        }
        "audit" | "trigger" => {
            exact(p, &["go"])?;
            if !(1..=u32::MAX as u64).contains(&number(p, "go")?) {
                return Err(err("invalid_request", "go must be 1..u32::MAX"));
            }
        }
        "replay" => {
            parse_replay_params(p, string(r, "request_id")?, LayerApi::Vulkan)?;
        }
        "take_control" => {
            exact(p, &["kind", "ttl_seconds"])?;
            if !matches!(string(p, "kind")?, "agent" | "human")
                || !(1..=300).contains(&number(p, "ttl_seconds")?)
            {
                return Err(err("invalid_request", "invalid control kind/TTL"));
            }
        }
        _ => return Err(err("invalid_request", "unsupported action")),
    }
    Ok(())
}
fn coordinates(p: &Value, keys: &[&str]) -> Result<()> {
    for key in keys {
        if number(p, key)? > u32::MAX as u64 {
            return Err(err("invalid_request", "coordinate exceeds u32"));
        }
    }
    Ok(())
}
fn receipt_path(id: &str, kind: &str) -> String {
    format!("{CONTROL}/{kind}/{id}.json")
}
fn initial_receipt(envelope: &Value) -> Value {
    let r = &envelope["request"];
    json!({"schema":RECEIPT,"session_id":r["session_id"],"request_id":r["request_id"],"sequence":envelope["sequence"],"status":"accepted","requested_at":envelope["requested_at"],"started_at":null,"finished_at":null,"result":null,"error":null})
}
fn receipt(store: &Store, d: &Value, id: &str) -> Result<Value> {
    if !safe_id(id) {
        return Err(err("invalid_request", "invalid request ID"));
    }
    let e = store.read(&receipt_path(id, "requests"))?;
    if e["request"]["session_id"] != d["session_id"] {
        return Err(err("invalid_request", "request belongs to another session"));
    }
    if let Some(v) = store.optional(&receipt_path(id, "results"))? {
        return Ok(v);
    }
    let mut v = store
        .optional(&receipt_path(id, "started"))?
        .unwrap_or_else(|| initial_receipt(&e));
    if !store.live()? {
        // Re-read after observing a stopped owner, so a completed action wins.
        if let Some(done) = store.optional(&receipt_path(id, "results"))? {
            return Ok(done);
        }
        if let Some(started) = store.optional(&receipt_path(id, "started"))? {
            v = started;
        }
        let started = v["status"] == "started";
        v["status"] = json!(if started { "unknown" } else { "not_executed" });
        v["error"] = json!(if started {
            "owner stopped without an action result; do not replay"
        } else {
            "owner stopped before starting this request"
        });
    }
    Ok(v)
}
fn sample_capability(d: &Value, r: &Value) -> Result<()> {
    if r["action"] != "sample" {
        return Ok(());
    }
    if !d["allowed_actions"]
        .as_array()
        .is_some_and(|a| a.iter().any(|v| v == "sample"))
    {
        return Err(err(
            "invalid_request",
            "this session does not support sampling",
        ));
    }
    if r["params"].get("input").is_some() && d["action_capabilities"]["sample"] != 2 {
        return Err(err(
            "invalid_request",
            "this session does not support finite input sampling; start a newer control session",
        ));
    }
    Ok(())
}
struct ReplayParams {
    label: String,
    timeout_seconds: u64,
    knobs: BTreeMap<String, String>,
}

fn parse_replay_params(p: &Value, default_label: &str, api: LayerApi) -> Result<ReplayParams> {
    let obj = p
        .as_object()
        .ok_or_else(|| err("invalid_request", "replay params must be an object"))?;
    const ALLOWED_KEYS: &[&str] = &[
        "label",
        "frames",
        "timeout_seconds",
        "heights",
        "tiers",
        "atts",
        "channels",
        "sig",
        "probe",
        "knobs",
    ];
    for key in obj.keys() {
        if !ALLOWED_KEYS.contains(&key.as_str()) {
            return Err(err("invalid_request", format!("unknown replay param {key}")));
        }
    }
    if obj.contains_key("heights") && obj.contains_key("tiers") {
        return Err(err("invalid_request", "specify either heights or tiers, not both"));
    }
    let label = match obj.get("label") {
        Some(v) => {
            let s = v
                .as_str()
                .ok_or_else(|| err("invalid_request", "replay label must be a string"))?;
            if !safe_id(s) {
                return Err(err("invalid_request", "invalid replay label"));
            }
            s.to_owned()
        }
        None => default_label.to_owned(),
    };
    let timeout_seconds = match obj.get("timeout_seconds") {
        Some(v) => {
            let n = v
                .as_u64()
                .ok_or_else(|| err("invalid_request", "timeout_seconds must be an integer"))?;
            if !(5..=600).contains(&n) {
                return Err(err("invalid_request", "timeout_seconds must be 5..=600"));
            }
            n
        }
        None => REPLAY_DEFAULT_TIMEOUT_SECONDS,
    };
    let mut knobs = BTreeMap::new();
    if let Some(v) = obj.get("frames") {
        let n = v
            .as_u64()
            .ok_or_else(|| err("invalid_request", "frames must be an integer"))?;
        if api == LayerApi::Gles {
            if n != 1 {
                return Err(err("invalid_request", "GLES replay captures 1 frame per action; trigger separate labels for multiple frames"));
            }
        } else {
            if !(1..=36000).contains(&n) {
                return Err(err("invalid_request", "frames must be 1..=36000"));
            }
            knobs.insert("debug.knobs.framedump_n".into(), n.to_string());
        }
    }
    if let Some(v) = obj.get("heights").or_else(|| obj.get("tiers")) {
        let arr = v
            .as_array()
            .ok_or_else(|| err("invalid_request", "heights/tiers must be an array of integers"))?;
        if arr.is_empty() || arr.len() > 16 {
            return Err(err("invalid_request", "heights/tiers must have 1..=16 entries"));
        }
        let mut parts = Vec::with_capacity(arr.len());
        for item in arr {
            let h = item
                .as_u64()
                .ok_or_else(|| err("invalid_request", "height tier must be an integer"))?;
            if !(64..=8192).contains(&h) {
                return Err(err("invalid_request", "height tier must be 64..=8192"));
            }
            parts.push(h.to_string());
        }
        let joined = parts.join(",");
        crate::gray_session::validate_knob_value(&joined)
            .map_err(|e| err("invalid_request", e))?;
        let prop = match api {
            LayerApi::Vulkan => "debug.knobs.framedump_replay_heights",
            LayerApi::Gles => "debug.knobs.gles_replay_heights",
        };
        knobs.insert(prop.into(), joined);
    }
    if let Some(v) = obj.get("atts") {
        if api == LayerApi::Gles {
            return Err(err("invalid_request", "atts is only supported for Vulkan replay"));
        }
        let arr = v
            .as_array()
            .ok_or_else(|| err("invalid_request", "atts must be an array of integers"))?;
        if arr.is_empty() || arr.len() > 16 {
            return Err(err("invalid_request", "atts must have 1..=16 entries"));
        }
        let mut parts = Vec::with_capacity(arr.len());
        for item in arr {
            let idx = item
                .as_u64()
                .ok_or_else(|| err("invalid_request", "attachment index must be an integer"))?;
            if idx > 31 {
                return Err(err("invalid_request", "attachment index must be 0..=31"));
            }
            parts.push(idx.to_string());
        }
        let joined = parts.join(",");
        crate::gray_session::validate_knob_value(&joined)
            .map_err(|e| err("invalid_request", e))?;
        knobs.insert("debug.knobs.framedump_replay_atts".into(), joined);
    }
    if let Some(v) = obj.get("channels") {
        if api == LayerApi::Gles {
            return Err(err("invalid_request", "channels is only supported for Vulkan replay"));
        }
        let arr = v
            .as_array()
            .ok_or_else(|| err("invalid_request", "channels must be an array of strings"))?;
        if arr.is_empty() || arr.len() > 16 {
            return Err(err("invalid_request", "channels must have 1..=16 entries"));
        }
        let mut parts = Vec::with_capacity(arr.len());
        for item in arr {
            let ch = item
                .as_str()
                .ok_or_else(|| err("invalid_request", "channel must be a string"))?;
            if ch.is_empty()
                || ch.len() > 32
                || !ch.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
            {
                return Err(err("invalid_request", format!("invalid channel name {ch:?}")));
            }
            parts.push(ch.to_owned());
        }
        let joined = parts.join(",");
        crate::gray_session::validate_knob_value(&joined)
            .map_err(|e| err("invalid_request", e))?;
        knobs.insert("debug.knobs.framedump_beauty_read".into(), joined);
    }
    if let Some(v) = obj.get("sig") {
        if api == LayerApi::Gles {
            return Err(err("invalid_request", "sig is only supported for Vulkan replay"));
        }
        let s = v
            .as_str()
            .ok_or_else(|| err("invalid_request", "sig must be a string"))?;
        if s.is_empty()
            || s.len() > 64
            || !s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b':'))
        {
            return Err(err("invalid_request", "invalid replay pass signature"));
        }
        knobs.insert("debug.knobs.framedump_replay".into(), s.to_owned());
    }
    if let Some(v) = obj.get("probe") {
        if api == LayerApi::Gles {
            return Err(err("invalid_request", "probe is only supported for Vulkan replay"));
        }
        let b = v
            .as_bool()
            .ok_or_else(|| err("invalid_request", "probe must be a boolean"))?;
        knobs.insert(
            "debug.knobs.framedump_replay_probe".into(),
            if b { "1" } else { "0" }.into(),
        );
    }
    if let Some(v) = obj.get("knobs") {
        let map = v
            .as_object()
            .ok_or_else(|| err("invalid_request", "knobs must be an object"))?;
        if map.len() > 32 {
            return Err(err("invalid_request", "at most 32 knobs per replay action"));
        }
        for (raw_name, raw_val) in map {
            let prop = crate::gray_session::normalize_knob_name(raw_name)
                .map_err(|e| err("invalid_request", e))?;
            let managed = match api {
                LayerApi::Vulkan => matches!(
                    prop.as_str(),
                    "debug.knobs.framedump_dir"
                        | "debug.knobs.framedump_go"
                        | "debug.knobs.framedump_stop"
                ),
                LayerApi::Gles => matches!(
                    prop.as_str(),
                    "debug.knobs.gles_replay_base"
                        | "debug.knobs.gles_replay_dir"
                        | "debug.knobs.gles_replay_go"
                ),
            };
            if managed {
                return Err(err(
                    "invalid_request",
                    format!("{prop} is managed by the replay action"),
                ));
            }
            let val = match raw_val {
                Value::String(s) => s.clone(),
                Value::Bool(b) => if *b { "1" } else { "0" }.into(),
                Value::Number(n) => {
                    if let Some(u) = n.as_u64() {
                        u.to_string()
                    } else if let Some(i) = n.as_i64() {
                        i.to_string()
                    } else {
                        return Err(err("invalid_request", format!("knob {raw_name} must be string, integer or boolean")));
                    }
                }
                _ => {
                    return Err(err(
                        "invalid_request",
                        format!("knob {raw_name} must be string, integer or boolean"),
                    ))
                }
            };
            crate::gray_session::validate_knob_value(&val)
                .map_err(|e| err("invalid_request", e))?;
            knobs.insert(prop, val);
        }
    }
    Ok(ReplayParams {
        label,
        timeout_seconds,
        knobs,
    })
}

fn replay_capability(d: &Value, r: &Value) -> Result<()> {
    if r["action"] == "replay"
        && (d["action_capabilities"]["replay"] != 1
            || !d["allowed_actions"]
                .as_array()
                .is_some_and(|a| a.iter().any(|v| v == "replay"))
            || d["replay_dir"].as_str().is_none())
    {
        return Err(err(
            "invalid_request",
            "this session does not support replay; start a replay mode control session",
        ));
    }
    Ok(())
}

fn quality_capability(d: &Value, r: &Value) -> Result<()> {
    if r["action"] == "quality"
        && (d["action_capabilities"]["quality"] != 1
            || !d["allowed_actions"]
                .as_array()
                .is_some_and(|a| a.iter().any(|v| v == "quality")))
    {
        return Err(err(
            "invalid_request",
            "this owner does not support quality checkpoints; start a newer control session",
        ));
    }
    Ok(())
}
fn sample_budget(deadline: Instant, plan: &crate::gray_script::Plan) -> Result<()> {
    let required_ms = plan.duration_ms().max((plan.seconds + 10) * 1000);
    if deadline.saturating_duration_since(Instant::now()) < Duration::from_millis(required_ms) {
        return Err(err(
            "budget_exhausted",
            "remaining session budget does not cover the full input plan and sampling window",
        ));
    }
    Ok(())
}
fn publish(store: &Store, r: &Value) -> Result<Value> {
    validate_request(r)?;
    let _publisher = store.lock("publisher", Duration::from_secs(2))?;
    let d = descriptor(store)?;
    if r["session_id"] != d["session_id"] {
        return Err(err("conflict", "session_id mismatch"));
    }
    let id = string(r, "request_id")?;
    if let Some(prior) = store.optional(&receipt_path(id, "requests"))? {
        if prior["request"] != *r {
            return Err(err("conflict", "request ID already has different content"));
        }
        return receipt(store, &d, id);
    }
    if !store.live()? {
        return Err(err("owner_unavailable", "control owner is not running"));
    }
    if d["accepting"] != true {
        return Err(err("session_closed", "session is not accepting actions"));
    }
    sample_capability(&d, r)?;
    quality_capability(&d, r)?;
    replay_capability(&d, r)?;
    let pending = store.requests()?;
    if pending.iter().any(|e| e["request"]["action"] == "stop") {
        return Err(err("session_closed", "stop is already queued"));
    }
    if pending.len() >= MAX_REQUESTS || (pending.len() >= MAX_REQUESTS - 1 && r["action"] != "stop")
    {
        return Err(err(
            "session_closed",
            "request budget reached; one slot is reserved for stop",
        ));
    }
    let seq = number(
        &store.read(&format!("{CONTROL}/publisher.json"))?,
        "next_sequence",
    )?;
    let next = seq
        .checked_add(1)
        .ok_or_else(|| err("io_error", "sequence exhausted"))?;
    store.write(
        &format!("{CONTROL}/publisher.json"),
        &json!({"next_sequence":next}),
        true,
    )?;
    let e = json!({"sequence":seq,"requested_at":now(),"request":r});
    store.write(&receipt_path(id, "requests"), &e, false)?;
    Ok(initial_receipt(&e))
}

extern "C" fn interrupted(_: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}
struct Interrupt {
    previous: libc::sigaction,
}
impl Interrupt {
    fn install() -> Result<Self> {
        STOP.store(false, Ordering::SeqCst);
        let mut action: libc::sigaction = unsafe { std::mem::zeroed() };
        let mut previous = unsafe { std::mem::zeroed() };
        action.sa_sigaction = interrupted as *const () as usize;
        unsafe {
            libc::sigemptyset(&mut action.sa_mask);
        }
        if unsafe { libc::sigaction(libc::SIGINT, &action, &mut previous) } != 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        Ok(Self { previous })
    }
}
impl Drop for Interrupt {
    fn drop(&mut self) {
        unsafe {
            libc::sigaction(libc::SIGINT, &self.previous, std::ptr::null_mut());
        }
    }
}

fn create_control(store: &Store) -> Result<()> {
    for rel in [
        CONTROL,
        "gray-control/requests",
        "gray-control/started",
        "gray-control/results",
        "gray-control/artifacts",
        "gray-control/quality",
    ] {
        store.mkdir(rel)?;
    }
    for name in ["owner", "publisher"] {
        let file = store.open_file(
            &format!("{CONTROL}/{name}.lock"),
            libc::O_CREAT | libc::O_EXCL | libc::O_RDWR,
        )?;
        file.sync_all()?;
    }
    store.write(
        &format!("{CONTROL}/publisher.json"),
        &json!({"next_sequence":1}),
        false,
    )
}
fn job_identity(store: &Store) -> Result<Value> {
    match (
        std::env::var_os("PF_JOB_ID"),
        std::env::var_os("PF_JOB_OUT"),
    ) {
        (None, None) => Ok(Value::Null),
        (Some(id), Some(out)) => {
            let id = id
                .to_str()
                .filter(|s| crate::lease_receipt::valid_job_id(s))
                .ok_or_else(|| {
                    err(
                        "invalid_request",
                        "PF_JOB_ID must be 12 lowercase hex characters",
                    )
                })?;
            if Path::new(&out).canonicalize()? != store.path {
                return Err(err(
                    "invalid_request",
                    "--out must match PF_JOB_OUT for a node session",
                ));
            }
            Ok(json!(id))
        }
        _ => Err(err(
            "invalid_request",
            "PF_JOB_ID and PF_JOB_OUT must be supplied together",
        )),
    }
}
fn allowed(mode: &str) -> Value {
    json!(ACTIONS
        .iter()
        .filter(|a| {
            if matches!(**a, "trigger" | "audit") {
                matches!(mode, "frameaudit" | "frameaudit-ts")
            } else if **a == "replay" {
                mode == "replay"
            } else {
                true
            }
        })
        .copied()
        .collect::<Vec<_>>())
}

struct DeferredNarrow {
    pending: bool,
    started_at: Instant,
    next_check: Instant,
}

impl DeferredNarrow {
    fn inactive() -> Self {
        let now = Instant::now();
        Self {
            pending: false,
            started_at: now,
            next_check: now,
        }
    }

    fn active(now: Instant) -> Self {
        Self {
            pending: true,
            started_at: now,
            next_check: now + Self::poll_interval(Duration::ZERO),
        }
    }

    fn poll_interval(elapsed: Duration) -> Duration {
        if elapsed < Duration::from_secs(20) {
            Duration::from_secs(1)
        } else if elapsed < Duration::from_secs(60) {
            Duration::from_secs(2)
        } else {
            Duration::from_secs(5)
        }
    }

    fn should_poll(&self, now: Instant) -> bool {
        self.pending && now >= self.next_check
    }

    fn schedule_next(&mut self, now: Instant) {
        self.next_check = now + Self::poll_interval(now.saturating_duration_since(self.started_at));
    }
}

fn apply_marker_narrow(
    store: &Store,
    base: &Session,
    d: &mut Value,
    package: &str,
    marker: &Value,
    deferred: &mut DeferredNarrow,
) -> Result<bool> {
    if !deferred.pending {
        return Ok(false);
    }
    let Some(frames) = crate::gray_session::marker_rendered_frames(marker, package) else {
        return Ok(false);
    };
    base.narrow().map_err(device)?;
    deferred.pending = false;
    d["attachment_evidence"] = json!({
        "kind": "instance_marker",
        "application_presented": true,
        "frames": frames,
        "global_layer_narrowed": true,
    });
    save_descriptor(store, d)?;
    Ok(true)
}
fn save_descriptor(store: &Store, d: &mut Value) -> Result<()> {
    d["updated_at"] = json!(now());
    store.write(DESCRIPTOR, d, true)
}
fn start(a: &Args) -> Result<(Value, i32)> {
    crate::gray_eval_session::admit_control_power(a.serial.as_ref().unwrap(), &a.power_policy)
        .map_err(device)?;
    let out = a.out.as_ref().unwrap();
    std::fs::create_dir_all(out)?;
    let store = Store::open(out)?;
    let job = job_identity(&store)?;
    if store.optional(DESCRIPTOR)?.is_some() {
        return Err(err("conflict", "out already belongs to a control session"));
    }
    create_control(&store)?;
    let _owner = store.lock("owner", Duration::ZERO)?;
    let _interrupt = Interrupt::install()?;
    let lease = if let Some(binding) = &a.binding {
        crate::devlease::Lease::acquire_device(&crate::lease_storage::resolve(), binding,
            "gray-layer-control", crate::devlease::wait_timeout().map_err(device)?)
    } else {
        crate::devlease::Lease::target(a.serial.as_deref(), "gray-layer-control")
    }.map_err(device)?;
    let binding = lease.device_binding().cloned();
    let base = Session::new_control(lease, &store.path, a.package.as_ref().unwrap(), &a.origin)
        .map_err(device)?;
    let parent = Parent::new_control(base, &a.power_policy).map_err(device)?;
    let base = &parent.base;
    let sid = base
        .dir
        .file_name()
        .and_then(|s| s.to_str())
        .filter(|s| safe_id(s))
        .ok_or_else(|| err("io_error", "invalid public session directory"))?;
    let deadline = Instant::now() + Duration::from_secs(a.seconds);
    let mut d = json!({"schema":SCHEMA,"producer":"phonefarm","session_id":sid,"session_path":sid,"job_id":job,
        "serial":a.serial,"package":a.package,"mode":a.mode,"phase":"starting","accepting":false,
        "controller":{"actor_id":a.actor,"kind":"agent","epoch":1,"expires_at":null},"allowed_actions":allowed(&a.mode),"action_capabilities":{"sample":2,"quality":1,"replay":1},"latest_quality":null,
        "power":parent.control_power_state().map_err(device)?,"latest_image":null,"recovery":{"status":"not_reported","session_path":sid,"reports":[],"error":null},
        "created_at":now(),"updated_at":now(),"deadline_at":(chrono::Utc::now()+chrono::Duration::seconds(a.seconds as i64)).to_rfc3339(),
        "max_seconds":a.seconds,"frame_max_age_seconds":FRAME_AGE_SECONDS,"keep_prop":a.keep,"stop_reason":null});
    if let Some(binding) = &binding {
        d["device_binding"] = json!(binding);
        d["lease_scope"] = json!("device");
    }
    if a.api == LayerApi::Gles {
        d["api"] = json!("gles");
    }
    if a.wm_size.is_some() || a.wm_density.is_some() {
        d["display_override"] = json!({"wm_size": a.wm_size, "wm_density": a.wm_density});
    }
    if !a.knobs.is_empty() {
        d["knobs"] = json!(a.knobs);
    }
    store.write(DESCRIPTOR, &d, false)?;
    let package = a.package.as_deref().unwrap().to_owned();
    let preparation = (|| -> Result<DeferredNarrow> {
        base.configure_api(a.api).map_err(device)?;
        base.configure_display(a.wm_size.as_deref(), a.wm_density).map_err(device)?;
        if let Some(replay_dir) = base.configure_knobs(&a.mode, &a.knobs).map_err(device)? {
            d["replay_dir"] = json!(replay_dir);
        }
        base.prepare().map_err(device)?;
        if STOP.load(Ordering::SeqCst) || Instant::now() >= deadline {
            return Err(err("stopped", "stopped before installation"));
        }
        base.install_control(a.so.as_deref(), &a.mode)
            .map_err(device)?;
        let mut deferred = DeferredNarrow::inactive();
        if !a.keep {
            let until = (Instant::now() + Duration::from_secs(80)).min(deadline);
            if a.api == LayerApi::Vulkan && base.declares_renderer().map_err(device)? {
                let stopped = || STOP.load(Ordering::SeqCst) || Instant::now() >= deadline;
                let proof = base.wait_for_renderer(until, stopped).map_err(|message| {
                    if stopped() { err("stopped", message) } else { device(message) }
                })?;
                d["attachment_evidence"] = json!({"kind":"application_present","application_presented":true,"instance":proof});
            } else {
                // Existing clients can open a control channel without declaring ownership of a renderer.
                // Multi-Activity apps (e.g. LaunchActivity HWUI -> GameActivity) emit a frames=0 marker
                // before the main renderer initializes; keep debug.vulkan.layers set until frames > 0.
                loop {
                    if STOP.load(Ordering::SeqCst) || Instant::now() >= deadline {
                        return Err(err("stopped", "stopped while waiting for layer marker"));
                    }
                    if let Some(marker) = base.marker_if_valid().map_err(device)? {
                        if let Some(frames) = crate::gray_session::marker_rendered_frames(&marker, &package) {
                            base.narrow().map_err(device)?;
                            d["attachment_evidence"] = json!({
                                "kind": "instance_marker",
                                "application_presented": true,
                                "frames": frames,
                                "global_layer_narrowed": true,
                            });
                        } else {
                            deferred = DeferredNarrow::active(Instant::now());
                            d["attachment_evidence"] = json!({
                                "kind": "instance_marker",
                                "application_presented": null,
                                "frames": 0,
                                "global_layer_narrowed": false,
                            });
                        }
                        break;
                    }
                    if Instant::now() >= until {
                        return Err(err("device_error", "layer marker was not observed within 80 seconds"));
                    }
                    std::thread::sleep(Duration::from_millis(200));
                }
            }
        }
        Ok(deferred)
    })();
    let (stop_request, failure) = match preparation {
        Ok(deferred) => {
            d["phase"] = json!("ready");
            d["accepting"] = json!(true);
            save_descriptor(&store, &mut d)?;
            serve(&store, &parent, &mut d, deadline, &a.actor, deferred)
        }
        Err(e) => {
            let message = public_text(&base, &e.message);
            d["stop_reason"] = json!(message);
            (
                None,
                if e.code == "stopped" {
                    None
                } else {
                    Some(message)
                },
            )
        }
    };
    finish(
        &store,
        &base,
        Some(&parent),
        &mut d,
        stop_request.as_ref(),
        failure.as_deref(),
    )
}

/// Returns only at an action boundary. SIGINT never interrupts the independently
/// supervised transport process group; that bounded call must report first.
fn serve(
    store: &Store,
    parent: &Parent,
    d: &mut Value,
    deadline: Instant,
    original_actor: &str,
    mut deferred: DeferredNarrow,
) -> (Option<Value>, Option<String>) {
    let base = &parent.base;
    let package = d["package"].as_str().unwrap_or("").to_owned();
    let mut used_go = HashSet::new();
    let mut used_replay_labels = HashSet::new();
    loop {
        if STOP.load(Ordering::SeqCst) || Instant::now() >= deadline {
            d["stop_reason"] = json!(if STOP.load(Ordering::SeqCst) {
                "SIGINT"
            } else {
                "budget_expired"
            });
            return (None, None);
        }
        let cycle = (|| -> Result<Option<Value>> {
            base.control_ready().map_err(device)?;
            if expire_control(d, original_actor)? {
                save_descriptor(store, d)?;
            }
            let pending = store.requests()?;
            // Stop is a lifecycle request, not another delayed input. The loop
            // handles one action per turn, rechecking this at each boundary.
            if let Some(envelope) = pending.iter().find(|e| e["request"]["action"] == "stop") {
                let id = string(&envelope["request"], "request_id")?;
                if store.optional(&receipt_path(id, "results"))?.is_none() {
                    if store.optional(&receipt_path(id, "started"))?.is_some() {
                        return Err(err("unknown", "stop was already started without a result"));
                    }
                    let mut record = initial_receipt(envelope);
                    record["status"] = json!("started");
                    record["started_at"] = json!(now());
                    store.write(&receipt_path(id, "started"), &record, false)?;
                    d["stop_reason"] = json!("requested");
                    return Ok(Some(record));
                }
            }
            let mut ran_action = false;
            for envelope in pending {
                let r = &envelope["request"];
                validate_request(r)?;
                let id = string(r, "request_id")?;
                if store.optional(&receipt_path(id, "results"))?.is_some() {
                    continue;
                }
                if store.optional(&receipt_path(id, "started"))?.is_some() {
                    return Err(err(
                        "unknown",
                        "started action has no result; refusing replay",
                    ));
                }
                if STOP.load(Ordering::SeqCst) || Instant::now() >= deadline {
                    return Ok(None);
                }
                let mut record = initial_receipt(&envelope);
                record["status"] = json!("started");
                record["started_at"] = json!(now());
                store.write(&receipt_path(id, "started"), &record, false)?;
                if r["action"] == "stop" {
                    d["stop_reason"] = json!("requested");
                    return Ok(Some(record));
                }
                d["phase"] = json!("executing");
                save_descriptor(store, d)?;
                let answer = execute(
                    store,
                    parent,
                    d,
                    r,
                    original_actor,
                    &mut used_go,
                    &mut used_replay_labels,
                    &mut deferred,
                    deadline,
                    number(&envelope, "sequence")?,
                );
                let health = base.control_ready().and_then(|_| {
                    if r["action"] == "sample" && d["phase"] == "measuring" {
                        parent.control_health()
                    } else {
                        Ok(())
                    }
                });
                record["finished_at"] = json!(now());
                match answer {
                    Ok(value) => {
                        record["status"] = json!(if health.is_err() {
                            "unknown"
                        } else if value
                            .get("collection")
                            .is_some_and(|c| c["status"] == "failed")
                        {
                            "failed"
                        } else {
                            "completed"
                        });
                        record["result"] = value;
                        if r["action"] == "sample" {
                            record["result"]["resource_health"] = json!({"status":if health.is_ok(){"ready"}else{"required"},"error":health.as_ref().err().map(|e|public_text(base,e))});
                            d["latest_sample"] = record["result"].clone();
                        }
                    }
                    Err(e) => {
                        record["status"] = json!(if health.is_ok() { "failed" } else { "unknown" });
                        record["error"] =
                            json!({"code":e.code,"message":public_text(base,&e.message)});
                    }
                }
                store.write(&receipt_path(id, "results"), &record, false)?;
                if r["action"] == "sample" {
                    d["active_sample"] = Value::Null;
                }
                if let Err(error) = health {
                    return Err(device(error));
                }
                d["phase"] = json!("ready");
                save_descriptor(store, d)?;
                ran_action = true;
                break;
            }
            if !ran_action && deferred.should_poll(Instant::now()) {
                deferred.schedule_next(Instant::now());
                if let Some(marker) = base.marker_if_valid().map_err(device)? {
                    apply_marker_narrow(store, base, d, &package, &marker, &mut deferred)?;
                }
            }
            Ok(None)
        })();
        match cycle {
            Ok(Some(stop)) => return (Some(stop), None),
            Err(e) => return (None, Some(public_text(base, &e.message))),
            Ok(None) => {}
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}
fn bump_epoch(d: &mut Value) -> Result<u64> {
    let e = number(&d["controller"], "epoch")?
        .checked_add(1)
        .ok_or_else(|| err("io_error", "control epoch exhausted"))?;
    d["controller"]["epoch"] = json!(e);
    Ok(e)
}
fn expire_control(d: &mut Value, original: &str) -> Result<bool> {
    let Some(expires) = d["controller"]["expires_at"].as_str() else {
        return Ok(false);
    };
    let expires = chrono::DateTime::parse_from_rfc3339(expires)
        .map_err(|_| err("invalid_request", "invalid controller expiry"))?;
    if chrono::Utc::now() < expires {
        return Ok(false);
    }
    let epoch = bump_epoch(d)?;
    d["controller"] = json!({"actor_id":original,"kind":"agent","epoch":epoch,"expires_at":null});
    Ok(true)
}
fn require_controller(d: &Value, r: &Value) -> Result<()> {
    if d["controller"]["epoch"] != r["control_epoch"] {
        return Err(err(
            "conflict",
            "control epoch changed; refresh session status",
        ));
    }
    if d["controller"]["actor_id"] != r["actor_id"] {
        return Err(err(
            "conflict",
            "another actor currently owns input control",
        ));
    }
    Ok(())
}
fn execute(
    store: &Store,
    parent: &Parent,
    d: &mut Value,
    r: &Value,
    original: &str,
    used_go: &mut HashSet<u32>,
    used_replay_labels: &mut HashSet<String>,
    deferred: &mut DeferredNarrow,
    deadline: Instant,
    sequence: u64,
) -> Result<Value> {
    let base = &parent.base;
    if r["session_id"] != d["session_id"] {
        return Err(err("conflict", "request session mismatch"));
    }
    expire_control(d, original)?;
    let action = string(r, "action")?;
    let id = string(r, "request_id")?;
    let p = &r["params"];
    if matches!(
        action,
        "tap" | "swipe" | "trigger" | "replay" | "narrow" | "release_control" | "sample" | "quality"
    ) {
        require_controller(d, r)?;
    }
    match action {
        "quality" => {
            quality_capability(d, r)?;
            execute_quality(store, base, d, r)
        }
        "sample" => {
            sample_capability(d, r)?;
            let seconds = number(p, "seconds")?;
            let plan = crate::gray_script::Plan::control(p.get("input"), seconds)
                .map_err(|e| err("invalid_request", e))?;
            sample_budget(deadline, &plan)?;
            let input_kind = if p.get("input").is_some() {
                "finite"
            } else {
                "idle"
            };
            let initial_frame = if input_kind == "finite" {
                let image = input_image(d, p)?;
                let w = u32::try_from(number(image, "width")?)
                    .map_err(|_| err("invalid_request", "invalid image width"))?;
                let h = u32::try_from(number(image, "height")?)
                    .map_err(|_| err("invalid_request", "invalid image height"))?;
                plan.validate_screen(w, h)
                    .map_err(|e| err("invalid_request", e))?;
                image.clone()
            } else {
                Value::Null
            };
            let label = format!("sample_{sequence}");
            let relative = format!("{CONTROL}/artifacts/{label}");
            let out = store.path.join(&relative);
            store.mkdir(&relative)?;
            d["phase"] = json!("measuring");
            d["active_sample"] = json!({"request_id":id,"seconds":seconds,"input_kind":input_kind,"planned_input_ms":plan.duration_ms(),"started_at":now(),"path":relative});
            save_descriptor(store, d)?;
            store.write(&format!("{relative}/sample-request.json"), &json!({
                "schema":"phonefarm/gray-control-sample-request@1", "request_id":id,"power_policy":d["power"]["policy"],
                "input_kind":input_kind,"planned_input_ms":plan.duration_ms(),"initial_frame":initial_frame,
            }), false)?;
            let collection = parent.sample_current(&label, &plan, input_kind, &out, || {
                require_controller(d, r).map_err(|e| e.message)?;
                if input_kind == "finite" {
                    verify_image(
                        base,
                        &initial_frame,
                        &out.join("input-check.png"),
                        Some(&out.join("input-frame.json")),
                    )
                    .map_err(|e| e.message)?;
                }
                sample_budget(deadline, &plan).map_err(|e| e.message)
            });
            let (trace_ok, sampler_ok, input) = match collection {
                Ok(result) => result,
                Err(error) => {
                    store.write(
                        &format!("{relative}/collection-error.json"),
                        &json!({"error":public_text(base,&error)}),
                        false,
                    )?;
                    (false, false, Value::Null)
                }
            };
            d["power"] = parent.control_power_state().map_err(device)?;
            // Observation only: the target is not stopped or restarted here.
            let alive = base.target_alive().unwrap_or(false);
            let origin = base.control_identity().map_err(device)?["evidence_origin"]
                .as_str()
                .ok_or_else(|| device("missing evidence origin".into()))?
                .to_owned();
            let run = crate::eval::summarize_control_sample(
                &out,
                &label,
                seconds,
                trace_ok,
                sampler_ok,
                input,
                alive,
                &origin,
                p["render_comm"].as_str(),
            )
            .map_err(device)?;
            let artifacts=run["artifacts"].as_array().ok_or_else(||device("sample result has no artifacts".into()))?.iter().map(|a|json!({"name":a["name"],"path":format!("{relative}/{}",a["path"].as_str().unwrap_or(""))})).collect::<Vec<_>>();
            let mut collection = run["collection"].clone();
            if let Some(error) = collection["error"].as_str() {
                collection["error"] = json!(
                    public_text(base, error).replace(&format!("{}/", store.path.display()), "")
                );
            }
            let mut power = run["power"].clone();
            if let Some(error) = power["error"].as_str() {
                power["error"] = json!(public_text(base, error));
            }
            let result = json!({"path":format!("{relative}/run.json"),"collection":collection,"requested_seconds":run["requested_seconds"],
                "input_kind":input_kind,"planned_input_ms":plan.duration_ms(),"initial_frame":initial_frame,"power":power,
                "metrics":run["metrics"],"metric_provenance":run["metric_provenance"],"limitations":run["limitations"],"artifacts":artifacts});
            d["latest_sample"] = result.clone();
            d["active_sample"] = Value::Null;
            save_descriptor(store, d)?;
            Ok(result)
        }
        "take_control" => {
            if d["controller"]["epoch"] != r["control_epoch"] {
                return Err(err("conflict", "control epoch changed"));
            }
            let same = d["controller"]["actor_id"] == r["actor_id"]
                && d["controller"]["kind"] == p["kind"];
            let epoch = if same {
                number(&d["controller"], "epoch")?
            } else {
                bump_epoch(d)?
            };
            let expires = if p["kind"] == "human" {
                json!((chrono::Utc::now()
                    + chrono::Duration::seconds(number(p, "ttl_seconds")? as i64))
                .to_rfc3339())
            } else {
                Value::Null
            };
            d["controller"] = json!({"actor_id":r["actor_id"],"kind":p["kind"],"epoch":epoch,"expires_at":expires});
            save_descriptor(store, d)?;
            Ok(json!({"controller":d["controller"]}))
        }
        "release_control" => {
            let epoch = bump_epoch(d)?;
            d["controller"] =
                json!({"actor_id":original,"kind":"agent","epoch":epoch,"expires_at":null});
            save_descriptor(store, d)?;
            Ok(json!({"controller":d["controller"]}))
        }
        "capture" => {
            let path = format!("{CONTROL}/artifacts/capture-{id}.png");
            let (image, _) = capture_image(store, base, id, &path)?;
            d["latest_image"] = image.clone();
            save_descriptor(store, d)?;
            Ok(json!({"input_available":!image["rotation"].is_null(),"image":image}))
        }
        "tap" | "swipe" => {
            check_frame(store, base, d, r)?;
            if action == "tap" {
                base.tap(number(p, "x")? as u32, number(p, "y")? as u32)
                    .map_err(device)?;
            } else {
                base.swipe(
                    number(p, "x1")? as u32,
                    number(p, "y1")? as u32,
                    number(p, "x2")? as u32,
                    number(p, "y2")? as u32,
                    number(p, "duration_ms")? as u32,
                )
                .map_err(device)?;
            }
            Ok(json!({"action":action,"params":p,"control_epoch":d["controller"]["epoch"]}))
        }
        "narrow" => {
            base.narrow().map_err(device)?;
            deferred.pending = false;
            if let Some(ev) = d.get_mut("attachment_evidence").and_then(Value::as_object_mut) {
                ev.insert("global_layer_narrowed".into(), json!(true));
                save_descriptor(store, d)?;
            }
            Ok(json!({"global_layer_property_cleared":true,"target_layer_unloaded":false}))
        }
        "replay" => {
            replay_capability(d, r)?;
            execute_replay(store, base, d, r, used_replay_labels, deferred, deadline)
        }
        "trigger" => {
            frameaudit_mode(d)?;
            let go = number(p, "go")? as u32;
            if used_go.contains(&go) {
                return Err(err(
                    "conflict",
                    "go was already triggered in this session; use a new go",
                ));
            }
            base.trigger(go).map_err(device)?;
            used_go.insert(go);
            Ok(json!({"go":go,"triggered":true,"capture_complete":false}))
        }
        "marker" | "audit" => {
            let value = if action == "marker" {
                base.marker().map_err(device)?
            } else {
                frameaudit_mode(d)?;
                let go = number(p, "go")? as u32;
                if !used_go.contains(&go) {
                    return Err(err(
                        "conflict",
                        "audit requires a successful trigger with this go in the current session",
                    ));
                }
                base.audit(go).map_err(device)?
            };
            let Some(value) = value else {
                return Err(err(
                    "not_found",
                    "requested gray evidence is not available yet",
                ));
            };
            if action == "marker" {
                let package = d["package"].as_str().unwrap_or("").to_owned();
                apply_marker_narrow(store, base, d, &package, &value, deferred)?;
            }
            let path = format!("{CONTROL}/artifacts/{id}.json");
            store.write(&path, &value, false)?;
            Ok(
                json!({"path":path,"observed_at":now(),"go":p.get("go"),"kind":action,"new_capture_claimed":action=="audit"}),
            )
        }
        _ => Err(err("invalid_request", "unsupported executable action")),
    }
}
fn frameaudit_mode(d: &Value) -> Result<()> {
    if !matches!(d["mode"].as_str(), Some("frameaudit" | "frameaudit-ts")) {
        return Err(err(
            "invalid_request",
            "trigger/audit require a frameaudit mode",
        ));
    }
    Ok(())
}

fn execute_replay(
    store: &Store,
    base: &Session,
    d: &mut Value,
    r: &Value,
    used_replay_labels: &mut HashSet<String>,
    deferred: &mut DeferredNarrow,
    deadline: Instant,
) -> Result<Value> {
    let id = string(r, "request_id")?;
    let api = base.api();
    let params = parse_replay_params(&r["params"], id, api)?;
    if used_replay_labels.contains(&params.label) {
        return Err(err(
            "conflict",
            "replay label was already triggered in this session; use a new label",
        ));
    }
    let replay_dir = string(d, "replay_dir")?.to_owned();
    let package = string(d, "package")?.to_owned();
    for (prop, val) in &params.knobs {
        base.set_knob_property(prop, val).map_err(device)?;
    }
    used_replay_labels.insert(params.label.clone());
    let go_prop = match api {
        LayerApi::Vulkan => "debug.knobs.framedump_go",
        LayerApi::Gles => "debug.knobs.gles_replay_go",
    };
    let summary_name = match api {
        LayerApi::Vulkan => "summary.json",
        LayerApi::Gles => "replay_summary.json",
    };
    base.set_knob_property(go_prop, &params.label)
        .map_err(device)?;

    let seg_dir = format!("{replay_dir}/{}", params.label);
    let wait_deadline = (Instant::now() + Duration::from_secs(params.timeout_seconds)).min(deadline);
    let mut last_alive_check = Instant::now();
    let mut refused = false;
    loop {
        let names = base.list_remote_dir(&seg_dir).map_err(device)?.unwrap_or_default();
        if names.iter().any(|name| name == "refused.json") {
            refused = true;
            break;
        }
        let done = match api {
            LayerApi::Vulkan => names.iter().any(|name| name == summary_name),
            LayerApi::Gles => {
                names.iter().any(|name| name == summary_name)
                    && names.iter().any(|name| name == "replay.json")
            }
        };
        if done {
            break;
        }
        if STOP.load(Ordering::SeqCst) || Instant::now() >= wait_deadline {
            match api {
                LayerApi::Vulkan => {
                    let _ = base.set_knob_property("debug.knobs.framedump_stop", &params.label);
                }
                LayerApi::Gles => {
                    let _ = base.set_knob_property("debug.knobs.gles_replay_go", "");
                }
            }
            let stopped = STOP.load(Ordering::SeqCst);
            return Err(err(
                if stopped { "stopped" } else { "timeout" },
                if stopped {
                    "stopped while waiting for replay output".into()
                } else {
                    format!(
                        "timed out waiting for replay {summary_name} after {}s",
                        params.timeout_seconds
                    )
                },
            ));
        }
        if last_alive_check.elapsed() >= Duration::from_secs(5) {
            last_alive_check = Instant::now();
            if !base.target_alive().map_err(device)? {
                let final_names = base.list_remote_dir(&seg_dir).map_err(device)?.unwrap_or_default();
                if final_names.iter().any(|name| name == "refused.json") {
                    refused = true;
                    break;
                }
                let final_done = match api {
                    LayerApi::Vulkan => final_names.iter().any(|name| name == summary_name),
                    LayerApi::Gles => {
                        final_names.iter().any(|name| name == summary_name)
                            && final_names.iter().any(|name| name == "replay.json")
                    }
                };
                if final_done {
                    break;
                }
                return Err(err(
                    "device_error",
                    "target process exited before replay completed",
                ));
            }
        }
        std::thread::sleep(Duration::from_millis(500));
    }

    let rel_dir = format!("{CONTROL}/artifacts/replay-{}", params.label);
    if refused {
        store.mkdir(&rel_dir)?;
        let mut detail = String::new();
        if let Ok(entries) = base.stat_remote_regular_files(&seg_dir) {
            if let Some((_, size)) = entries.iter().find(|(n, _)| n == "refused.json") {
                if *size <= 1024 * 1024 {
                    let local_refused = store.path.join(&rel_dir).join("refused.json");
                    if base
                        .pull_remote_file(
                            &format!("{seg_dir}/refused.json"),
                            &local_refused,
                            *size,
                            1024 * 1024,
                            30_000,
                        )
                        .is_ok()
                    {
                        detail = fs::read_to_string(&local_refused)
                            .unwrap_or_default()
                            .trim()
                            .to_owned();
                    }
                }
            }
        }
        let _ = base.remove_replay_segment(&params.label);
        return Err(err(
            "replay_refused",
            if detail.is_empty() {
                format!("layer refused replay ({rel_dir}/refused.json)")
            } else {
                format!("layer refused replay ({rel_dir}/refused.json): {detail}")
            },
        ));
    }

    let entries = base.stat_remote_regular_files(&seg_dir).map_err(device)?;
    if entries.len() > REPLAY_MAX_FILES {
        return Err(err(
            "invalid_request",
            format!(
                "replay produced {} files, exceeding limit {REPLAY_MAX_FILES}",
                entries.len()
            ),
        ));
    }
    let mut planned_total: u64 = 0;
    for (name, size) in &entries {
        if *size > REPLAY_MAX_FILE_BYTES {
            return Err(err(
                "invalid_request",
                format!(
                    "replay file {name} ({size} bytes) exceeds per-file limit ({REPLAY_MAX_FILE_BYTES} bytes)"
                ),
            ));
        }
        planned_total = planned_total.saturating_add(*size);
        if planned_total > REPLAY_MAX_TOTAL_BYTES {
            return Err(err(
                "invalid_request",
                format!(
                    "replay output ({planned_total} bytes) exceeds per-action limit ({REPLAY_MAX_TOTAL_BYTES} bytes)"
                ),
            ));
        }
    }

    store.mkdir(&rel_dir)?;
    let mut pulled_files = Vec::with_capacity(entries.len());
    let mut total_bytes: u64 = 0;
    let mut summary_path: Option<String> = None;
    let mut replay_manifest_path: Option<String> = None;
    for (name, size) in entries {
        let remote_path = format!("{seg_dir}/{name}");
        let rel_file = format!("{rel_dir}/{name}");
        let local_path = store.path.join(&rel_file);
        let timeout_ms = (size / (1024 * 1024) * 2000).clamp(60_000, 300_000);
        let written = base
            .pull_remote_file(&remote_path, &local_path, size, REPLAY_MAX_FILE_BYTES, timeout_ms)
            .map_err(device)?;
        if name == summary_name {
            summary_path = Some(rel_file.clone());
        } else if name == "replay.json" {
            replay_manifest_path = Some(rel_file.clone());
        }
        total_bytes = total_bytes.saturating_add(written);
        pulled_files.push(json!({
            "name": name,
            "path": rel_file,
            "size_bytes": written,
        }));
    }

    let mut marker_path: Option<String> = None;
    let mut marker_val = None;
    for attempt in 0..3 {
        if let Some(m) = base.marker_if_valid().map_err(device)? {
            marker_val = Some(m);
            break;
        }
        if attempt < 2 {
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    if let Some(marker) = marker_val {
        apply_marker_narrow(store, base, d, &package, &marker, deferred)?;
        let mpath = format!("{rel_dir}/marker.json");
        if store.optional(&mpath)?.is_none() {
            store.write(&mpath, &marker, false)?;
            marker_path = Some(mpath);
        }
    }

    base.remove_replay_segment(&params.label).map_err(device)?;

    let observed_at = now();
    let manifest_path = format!("{rel_dir}/replay-manifest.json");
    let manifest = json!({
        "schema": "phonefarm/gray-control-replay@1",
        "label": params.label,
        "path": rel_dir,
        "knobs": params.knobs,
        "summary_path": summary_path,
        "replay_manifest_path": replay_manifest_path,
        "marker_path": marker_path,
        "total_bytes": total_bytes,
        "file_count": pulled_files.len(),
        "files": pulled_files,
        "device_cleaned": true,
        "observed_at": observed_at,
    });
    store.write(&manifest_path, &manifest, false)?;

    let truncated = pulled_files.len() > REPLAY_RECEIPT_FILE_LIST_LIMIT;
    let receipt_files = if truncated {
        pulled_files[..REPLAY_RECEIPT_FILE_LIST_LIMIT].to_vec()
    } else {
        pulled_files
    };
    Ok(json!({
        "label": params.label,
        "path": rel_dir,
        "manifest_path": manifest_path,
        "summary_path": summary_path,
        "replay_manifest_path": replay_manifest_path,
        "marker_path": marker_path,
        "total_bytes": total_bytes,
        "file_count": manifest["file_count"],
        "files": receipt_files,
        "files_truncated": truncated,
        "device_cleaned": true,
        "observed_at": observed_at,
    }))
}
fn capture_image(
    store: &Store,
    base: &Session,
    id: &str,
    path: &str,
) -> Result<(Value, image::DynamicImage)> {
    let before_rotation = base.display_rotation().ok();
    let bytes = base.screenshot_bytes().map_err(device)?;
    let captured_at = now();
    store.write_bytes(path, &bytes, false)?;
    drop(bytes);
    let decoded =
        crate::gray_quality::read_png(BufReader::new(store.open_file(path, libc::O_RDONLY)?))
            .map_err(device)?;
    let after_rotation = base.display_rotation().ok();
    let rotation = if before_rotation == after_rotation {
        after_rotation
    } else {
        None
    };
    base.control_ready().map_err(device)?;
    Ok((
        json!({"path":path,"request_id":id,"captured_at":captured_at,"width":decoded.width(),"height":decoded.height(),
        "rotation":rotation,"format":"png","lossless":true}),
        decoded,
    ))
}
fn save_quality(store: &Store, d: &mut Value, manifest: &Value, replace: bool) -> Result<()> {
    store.write(string(manifest, "path")?, manifest, replace)?;
    d["latest_quality"] = crate::gray_quality::summary(manifest);
    save_descriptor(store, d)
}
fn execute_quality(store: &Store, base: &Session, d: &mut Value, r: &Value) -> Result<Value> {
    let label = string(&r["params"], "label")?;
    let op = string(&r["params"], "op")?;
    let id = string(r, "request_id")?;
    let directory = format!("{CONTROL}/quality/{label}");
    let path = format!("{directory}/quality.json");
    let prior = store.optional(&path)?;
    if prior.is_none() && op != "begin" {
        return Err(err("conflict", "quality label has not begun"));
    }
    let mut manifest = prior
        .clone()
        .unwrap_or_else(|| crate::gray_quality::new_manifest(d, label, &path, &now()));
    crate::gray_quality::validate(&manifest, d, label, &path).map_err(|e| err("conflict", e))?;
    let attempt_dir = format!("{directory}/attempts/{id}");
    let attempt_path = format!("{attempt_dir}/attempt.json");
    crate::gray_quality::start_attempt(&mut manifest, r, &attempt_path, &now())
        .map_err(|e| err("conflict", e))?;
    if prior.is_none() {
        store.mkdir(&directory)?;
        store.mkdir(&format!("{directory}/attempts"))?;
    }
    store.mkdir(&attempt_dir)?;
    save_quality(store, d, &manifest, prior.is_some())?;
    let acquisition = (|| -> Result<()> {
        let original = format!("{attempt_dir}/original.png");
        let (image, decoded) = capture_image(store, base, id, &original)?;
        manifest["active_attempt"]["image"] = image.clone();
        d["latest_image"] = image;
        save_quality(store, d, &manifest, true)?;
        let (bytes, width, height) =
            crate::gray_quality::half_preview(&decoded).map_err(|e| err("preview_error", e))?;
        let preview = format!("{attempt_dir}/preview-half.png");
        store.write_bytes(&preview, &bytes, false)?;
        manifest["active_attempt"]["preview"] = json!({"path":preview,"width":width,"height":height,"format":"png",
            "derived":true,"method":"stride2_rgb_even_coordinates","source_path":original});
        save_quality(store, d, &manifest, true)?;
        if op == "finish" {
            let marker = base
                .marker()
                .map_err(device)?
                .ok_or_else(|| err("not_found", "quality finish marker is not available"))?;
            let marker_path = format!("{attempt_dir}/marker.json");
            store.write(&marker_path, &marker, false)?;
            manifest["active_attempt"]["marker"] =
                json!({"path":marker_path,"observed_at":now(),"kind":"marker"});
            save_quality(store, d, &manifest, true)?;
            crate::gray_quality::validate_marker_for_api(&marker, string(d, "package")?, base.api())
                .map_err(|e| err("invalid_evidence", e))?;
        }
        Ok(())
    })();
    let error = acquisition
        .err()
        .map(|e| json!({"code":e.code,"message":public_text(base,&e.message)}));
    let attempt = crate::gray_quality::finish_attempt(&mut manifest, error, &now())
        .map_err(|e| err("io_error", e))?;
    store.write(&attempt_path, &attempt, false)?;
    save_quality(store, d, &manifest, true)?;
    Ok(
        json!({"quality":crate::gray_quality::summary(&manifest),"image":attempt["image"],
        "collection":{"status":if attempt["status"]=="completed"{"complete"}else{"failed"},"error":attempt["error"]["message"]}}),
    )
}
fn png_dimensions(path: &Path) -> Result<(u32, u32)> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)?;
    let decoded = crate::gray_quality::read_png(BufReader::new(file)).map_err(device)?;
    Ok((decoded.width(), decoded.height()))
}
fn frame_fresh(image: &Value) -> Result<()> {
    let at = chrono::DateTime::parse_from_rfc3339(string(image, "captured_at")?)
        .map_err(|_| err("conflict", "invalid capture timestamp"))?;
    let age = chrono::Utc::now()
        .signed_duration_since(at)
        .num_milliseconds();
    if !(0..=FRAME_AGE_SECONDS * 1000).contains(&age) {
        return Err(err(
            "conflict",
            "capture is stale; capture again before input",
        ));
    }
    Ok(())
}
fn input_image<'a>(d: &'a Value, p: &Value) -> Result<&'a Value> {
    let image = &d["latest_image"];
    if image.is_null() || image["request_id"] != p["frame_id"] {
        return Err(err(
            "conflict",
            "frame_id must reference the latest capture",
        ));
    }
    frame_fresh(image)?;
    number(image, "rotation").map_err(|_| {
        err(
            "conflict",
            "image orientation is unknown; input is unavailable",
        )
    })?;
    number(image, "width")?;
    number(image, "height")?;
    Ok(image)
}
fn verify_image(
    base: &Session,
    image: &Value,
    verify: &Path,
    evidence: Option<&Path>,
) -> Result<()> {
    frame_fresh(image)?;
    base.screenshot(verify).map_err(device)?;
    let (w, h) = png_dimensions(verify)?;
    let rotation = base.display_rotation().map_err(device)?;
    let matches = image["width"] == w && image["height"] == h && image["rotation"] == rotation;
    if let Some(path) = evidence {
        let value = json!({"schema":"phonefarm/gray-input-frame@1","source_image":image,
            "verification_image":"input-check.png","observed_at":now(),
            "observed":{"width":w,"height":h,"rotation":rotation},"geometry_matches":matches});
        crate::confirmation_transport::new_file(path, &serde_json::to_vec_pretty(&value).unwrap())
            .map_err(device)?;
    }
    if !matches {
        return Err(err(
            "conflict",
            "display geometry changed; capture again before input",
        ));
    }
    frame_fresh(image)
}
fn check_frame(store: &Store, base: &Session, d: &Value, r: &Value) -> Result<()> {
    let p = &r["params"];
    let image = input_image(d, p)?;
    let width = number(image, "width")?;
    let height = number(image, "height")?;
    let points = if r["action"] == "tap" {
        vec![(number(p, "x")?, number(p, "y")?)]
    } else {
        vec![
            (number(p, "x1")?, number(p, "y1")?),
            (number(p, "x2")?, number(p, "y2")?),
        ]
    };
    if points.iter().any(|(x, y)| *x >= width || *y >= height) {
        return Err(err(
            "invalid_request",
            "coordinates are outside the captured image",
        ));
    }
    let verify = store.path.join(format!(
        "{CONTROL}/artifacts/input-check-{}.png",
        string(r, "request_id")?
    ));
    verify_image(base, image, &verify, None)
}

fn close_mailbox(store: &Store, d: &mut Value) -> Result<()> {
    let _publisher = store.lock("publisher", Duration::from_secs(2))?;
    d["accepting"] = json!(false);
    d["allowed_actions"] = json!([]);
    d["phase"] = json!("restoring");
    save_descriptor(store, d)?;
    for e in store.requests()? {
        let id = string(&e["request"], "request_id")?;
        if store.optional(&receipt_path(id, "results"))?.is_some()
            || store.optional(&receipt_path(id, "started"))?.is_some()
        {
            continue;
        }
        let mut result = initial_receipt(&e);
        result["status"] = json!("not_executed");
        result["finished_at"] = json!(now());
        result["error"] = json!("session stopped before executing this request");
        store.write(&receipt_path(id, "results"), &result, false)?;
    }
    Ok(())
}
fn public_text(base: &Session, message: &str) -> String {
    let identity = base.control_identity().unwrap_or(Value::Null);
    let mut result = message.to_owned();
    if let Some(token) = identity["token"].as_str() {
        if !token.is_empty() {
            result = result.replace(token, "[lease]");
        }
    }
    if let Some(path) = base.dir.to_str() {
        result = result.replace(
            path,
            base.dir
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("[session]"),
        );
    }
    result
}
fn public_recovery(
    store: &Store,
    base: &Session,
    d: &Value,
    report: std::result::Result<Value, String>,
) -> Value {
    let mut reports = d["recovery"]["reports"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    match report {
        Ok(report) => {
            let done = report["status"] == "reported_complete";
            let path = report["report_path"]
                .as_str()
                .and_then(|p| Path::new(p).strip_prefix(&store.path).ok())
                .map(|p| p.to_string_lossy().into_owned());
            if let Some(path) = path {
                let value = json!(path);
                if !reports.contains(&value) {
                    reports.push(value);
                }
            }
            json!({"status":if done{"reported_complete"}else{"required"},"session_path":d["session_path"],"scope":report["scope"],"reports":reports,"error":report["error"].as_str().map(|e|public_text(base,e)),"game_state_restored":false,"job_recovery_complete":false})
        }
        Err(error) => {
            json!({"status":"required","session_path":d["session_path"],"reports":reports,"error":public_text(base,&error),"game_state_restored":false,"job_recovery_complete":false})
        }
    }
}
fn finish(
    store: &Store,
    base: &Session,
    parent: Option<&Parent>,
    d: &mut Value,
    stop: Option<&Value>,
    failure: Option<&str>,
) -> Result<(Value, i32)> {
    let mailbox = close_mailbox(store, d);
    let failure = failure
        .map(str::to_owned)
        .or_else(|| mailbox.as_ref().err().map(|e| e.message.clone()));
    let report = if let Some(parent) = parent {
        parent.finish(failure.as_deref())
    } else {
        base.finish_control(failure.as_deref())
    };
    d["recovery"] = public_recovery(store, base, d, report);
    if let Some(parent) = parent {
        d["power"] = parent.control_power_state().map_err(device)?;
    }
    let done = d["recovery"]["status"] == "reported_complete";
    d["phase"] = json!(if done { "closed" } else { "recovery_required" });
    d["accepting"] = json!(false);
    d["allowed_actions"] = json!([]);
    if let Some(error) = failure.as_ref() {
        d["last_error"] = json!(error);
    }
    save_descriptor(store, d)?;
    if let Some(stop) = stop {
        let mut result = stop.clone();
        result["status"] = json!(if done { "completed" } else { "failed" });
        result["finished_at"] = json!(now());
        result["result"] = json!({"recovery":d["recovery"]});
        result["error"] = d["recovery"]["error"].clone();
        store.write(
            &receipt_path(string(stop, "request_id")?, "results"),
            &result,
            false,
        )?;
    }
    mailbox?;
    let mut output = d.clone();
    output["live_owner"] = json!(false);
    Ok((output, if done && failure.is_none() { 0 } else { 2 }))
}
fn recover(a: &Args) -> Result<(Value, i32)> {
    let session = a.session.as_ref().unwrap().canonicalize()?;
    let out = session
        .parent()
        .ok_or_else(|| err("invalid_request", "session has no out parent"))?;
    let store = Store::open(out)?;
    let mut d = descriptor(&store)?;
    if session != store.path.join(string(&d, "session_path")?)
        || d["serial"] != a.serial.as_deref().unwrap()
    {
        return Err(err("conflict", "recovery serial/context mismatch"));
    }
    let _owner = store.lock("owner", Duration::ZERO).map_err(|e| {
        if e.code == "conflict" {
            err(
                "owner_unavailable",
                "live owner must receive stop instead of recover",
            )
        } else {
            e
        }
    })?;
    if d["phase"] == "closed" {
        let mut result = d;
        result["live_owner"] = json!(false);
        return Ok((result, 0));
    }
    let base = Session::resume_control(&session, a.serial.as_ref().unwrap()).map_err(device)?;
    d["stop_reason"] = json!("recovery_requested");
    if base.control_has_resources().map_err(device)? {
        let parent = Parent::resume_control(base).map_err(device)?;
        finish(&store, &parent.base, Some(&parent), &mut d, None, None)
    } else {
        finish(&store, &base, None, &mut d, None, None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let p = std::env::temp_dir().join(format!(
                "gray-control-{}-{}",
                std::process::id(),
                TEMP_SEQUENCE.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&p).unwrap();
            Self(p)
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    fn fixture() -> (Fixture, Store, Value) {
        let temp = Fixture::new();
        let store = Store::open(&temp.0).unwrap();
        create_control(&store).unwrap();
        fs::create_dir(store.path.join("gray-session-test")).unwrap();
        store.write("gray-session-test/session.json",&json!({"schema":"phonefarm/gray-capture-session@2","control_session_id":"gray-session-test","completion_owner":"gray_layer_control","serial":"fake","package":"com.example.fixture"}),false).unwrap();
        let d = json!({"schema":SCHEMA,"producer":"phonefarm","session_id":"gray-session-test","session_path":"gray-session-test","job_id":null,"serial":"fake","package":"com.example.fixture","accepting":true,"phase":"ready","controller":{"actor_id":"agent","kind":"agent","epoch":1,"expires_at":null}});
        store.write(DESCRIPTOR, &d, false).unwrap();
        (temp, store, d)
    }
    fn request(id: &str) -> Value {
        json!({"schema":ACTION,"request_id":id,"session_id":"gray-session-test","actor_id":"agent","control_epoch":1,"action":"capture","params":{}})
    }
    #[test]
    fn mailbox_is_idempotent_ordered_and_does_not_replay_started() {
        if crate::isolate_fd_test("gray_control::tests::mailbox_is_idempotent_ordered_and_does_not_replay_started") { return; }
        let (_temp, store, d) = fixture();
        let owner = store.lock("owner", Duration::ZERO).unwrap();
        let r = request("same");
        assert_eq!(publish(&store, &r).unwrap()["status"], "accepted");
        assert_eq!(publish(&store, &r).unwrap()["sequence"], 1);
        let mut quality = request("quality");
        quality["action"] = json!("quality");
        quality["params"] = json!({"op":"begin","label":"comparison_1"});
        assert_eq!(
            publish(&store, &quality).unwrap_err().code,
            "invalid_request"
        );
        assert_eq!(store.requests().unwrap().len(), 1);
        let mut quality_owner = d.clone();
        quality_owner["allowed_actions"] = json!(["quality"]);
        quality_owner["action_capabilities"] = json!({"quality":1});
        quality_capability(&quality_owner, &quality).unwrap();
        validate_request(&quality).unwrap();
        quality["params"]["label"] = json!("../outside");
        assert!(validate_request(&quality).is_err());
        // Old C1 descriptors remain readable; the newer helper must not enqueue
        // unsupported sample requests into their live mailbox.
        let mut sample = request("sample");
        sample["action"] = json!("sample");
        sample["params"] = json!({"seconds":1});
        assert_eq!(
            publish(&store, &sample).unwrap_err().code,
            "invalid_request"
        );
        let mut input_request = request("finite");
        input_request["action"] = json!("sample");
        input_request["params"] =
            json!({"seconds":1,"frame_id":"frame-1","input":[{"action":"sleep","ms":11000}]});
        validate_request(&input_request).unwrap();
        let mut old = d.clone();
        old["allowed_actions"] = json!(["sample"]);
        store.write(DESCRIPTOR, &old, true).unwrap();
        assert_eq!(
            publish(&store, &input_request).unwrap_err().code,
            "invalid_request"
        );
        assert_eq!(store.requests().unwrap().len(), 1);
        let mut invalid = input_request.clone();
        invalid["params"]
            .as_object_mut()
            .unwrap()
            .remove("frame_id");
        assert!(validate_request(&invalid).is_err());
        invalid = input_request.clone();
        invalid["params"]["input"] = Value::Null;
        assert!(validate_request(&invalid).is_err());
        invalid = input_request.clone();
        invalid["params"].as_object_mut().unwrap().remove("input");
        assert!(validate_request(&invalid).is_err());
        invalid = input_request.clone();
        invalid["params"]["input"][0]["ms"] = json!(10000);
        assert!(validate_request(&invalid).is_err());
        let mut spoofed = old.clone();
        spoofed["action_capabilities"] = json!({"sample":2});
        store.write(DESCRIPTOR, &spoofed, true).unwrap();
        assert!(descriptor(&store).is_err());
        store.write(DESCRIPTOR, &d, true).unwrap();
        let mut manifest = store.read("gray-session-test/session.json").unwrap();
        manifest["schema"] = json!("phonefarm/gray-capture-session@3");
        manifest["control_resources"] =
            json!({"path":"eval-session.json","schema":crate::gray_session::CONTROL_PARENT_SCHEMA});
        store
            .write("gray-session-test/session.json", &manifest, true)
            .unwrap();
        assert!(descriptor(&store).is_err()); // No parent: never fall back to C1.
        manifest["control_resources"]["schema"] =
            json!(crate::gray_session::LEGACY_CONTROL_PARENT_SCHEMA);
        store
            .write("gray-session-test/session.json", &manifest, true)
            .unwrap();
        store
            .write(
                "gray-session-test/eval-session.json",
                &json!({"schema":crate::gray_session::LEGACY_CONTROL_PARENT_SCHEMA,
            "identity":{"serial":"fake","completion_owner":"gray_layer_control"}}),
                false,
            )
            .unwrap();
        store.write(DESCRIPTOR, &old, true).unwrap();
        assert!(descriptor(&store).is_ok()); // Original C2A remains readable.
        assert!(publish(&store, &input_request).is_err());
        store.write(DESCRIPTOR, &spoofed, true).unwrap();
        assert!(descriptor(&store).is_err()); // Capability cannot upgrade an old parent.
        store.write(DESCRIPTOR, &d, true).unwrap();
        manifest["schema"] = json!("phonefarm/gray-capture-session@2");
        store
            .write("gray-session-test/session.json", &manifest, true)
            .unwrap();
        assert!(descriptor(&store).is_ok());
        let mut changed = r.clone();
        changed["action"] = json!("marker");
        assert_eq!(publish(&store, &changed).unwrap_err().code, "conflict");
        store
            .write(
                "gray-control/publisher.json",
                &json!({"next_sequence":8}),
                true,
            )
            .unwrap();
        assert_eq!(publish(&store, &request("later")).unwrap()["sequence"], 8);
        assert_eq!(store.requests().unwrap().len(), 2);
        let mut started = receipt(&store, &d, "same").unwrap();
        started["status"] = json!("started");
        started["started_at"] = json!(now());
        store
            .write(&receipt_path("same", "started"), &started, false)
            .unwrap();
        drop(owner);
        assert_eq!(receipt(&store, &d, "same").unwrap()["status"], "unknown");
        assert_eq!(
            receipt(&store, &d, "later").unwrap()["status"],
            "not_executed"
        );
        assert_eq!(publish(&store, &r).unwrap()["status"], "unknown");
        assert_eq!(
            publish(&store, &request("new")).unwrap_err().code,
            "owner_unavailable"
        );
    }
    #[test]
    fn control_epoch_and_image_freshness_reject_stale_input() {
        let mut d = json!({"controller":{"actor_id":"human","kind":"human","epoch":2,"expires_at":(chrono::Utc::now()-chrono::Duration::seconds(1)).to_rfc3339()}});
        let r = request("tap");
        assert_eq!(require_controller(&d, &r).unwrap_err().code, "conflict");
        assert!(expire_control(&mut d, "agent").unwrap());
        assert_eq!(d["controller"]["epoch"], 3);
        assert_eq!(d["controller"]["actor_id"], "agent");
        let mut current = r;
        current["control_epoch"] = json!(3);
        assert!(require_controller(&d, &current).is_ok());
        let plan =
            crate::gray_script::Plan::control(Some(&json!([{"action":"sleep","ms":30000}])), 1)
                .unwrap();
        assert!(sample_budget(Instant::now() + Duration::from_secs(20), &plan).is_err());
        assert!(sample_budget(Instant::now() + Duration::from_secs(31), &plan).is_ok());
        assert!(frame_fresh(&json!({"captured_at":now()})).is_ok());
        assert!(frame_fresh(
            &json!({"captured_at":(chrono::Utc::now()-chrono::Duration::seconds(31)).to_rfc3339()})
        )
        .is_err());

        // Quality records preserve failed attempts without advancing the stage,
        // and use the current actor/epoch independently at each checkpoint.
        let path = "gray-control/quality/example/quality.json";
        let mut quality = crate::gray_quality::new_manifest(&d, "example", path, &now());
        let mut stage = current;
        stage["action"] = json!("quality");
        stage["params"] = json!({"op":"begin","label":"example"});
        crate::gray_quality::start_attempt(&mut quality, &stage, "attempt-bad.json", &now())
            .unwrap();
        let failed = crate::gray_quality::finish_attempt(
            &mut quality,
            Some(json!({"message":"bad PNG"})),
            &now(),
        )
        .unwrap();
        assert!(quality["phase"].is_null());
        assert_eq!(failed["status"], "failed");
        stage["request_id"] = json!("begin-retry");
        crate::gray_quality::start_attempt(&mut quality, &stage, "attempt-begin.json", &now())
            .unwrap();
        quality["active_attempt"]["image"] = json!({"path":"original.png"});
        quality["active_attempt"]["preview"] = json!({"path":"preview-half.png"});
        let begin = crate::gray_quality::finish_attempt(&mut quality, None, &now()).unwrap();
        assert!(
            crate::gray_quality::start_attempt(&mut quality, &stage, "duplicate.json", &now())
                .is_err()
        );
        stage["params"]["op"] = json!("finish");
        assert!(
            crate::gray_quality::start_attempt(&mut quality, &stage, "too-early.json", &now())
                .is_err()
        );
        stage["params"]["op"] = json!("checkpoint");
        stage["request_id"] = json!("checkpoint-human");
        d["controller"] = json!({"actor_id":"human","kind":"human","epoch":4});
        assert!(require_controller(&d, &stage).is_err());
        stage["actor_id"] = json!("human");
        stage["control_epoch"] = json!(4);
        require_controller(&d, &stage).unwrap();
        crate::gray_quality::start_attempt(&mut quality, &stage, "attempt-checkpoint.json", &now())
            .unwrap();
        quality["active_attempt"]["image"] = json!({"path":"checkpoint.png"});
        quality["active_attempt"]["preview"] = json!({"path":"checkpoint-half.png"});
        crate::gray_quality::finish_attempt(&mut quality, None, &now()).unwrap();
        stage["params"]["op"] = json!("finish");
        stage["request_id"] = json!("finish-missing-marker");
        crate::gray_quality::start_attempt(&mut quality, &stage, "attempt-failed.json", &now())
            .unwrap();
        quality["active_attempt"]["image"] = json!({"path":"failed-original.png"});
        quality["active_attempt"]["preview"] = json!({"path":"failed-half.png"});
        assert!(crate::gray_quality::finish_attempt(&mut quality, None, &now()).is_err());
        let failed_finish = crate::gray_quality::finish_attempt(
            &mut quality,
            Some(json!({"message":"missing marker"})),
            &now(),
        )
        .unwrap();
        assert_eq!(quality["phase"], "checkpointed");
        assert_eq!(failed_finish["image"]["path"], "failed-original.png");
        assert_eq!(quality["stages"]["begin"], begin);
        let marker = json!({"layer_loaded":true,"pkg":"com.example.fixture","readonly_stats":{"frames":10,"render_pass_begins":300}});
        crate::gray_quality::validate_marker(&marker, "com.example.fixture").unwrap();
        assert!(crate::gray_quality::validate_marker(&marker, "other.package").is_err());
        assert!(crate::gray_quality::validate_marker(
            &json!({"frames":10,"render_pass_begins":300}),
            "com.example.fixture"
        )
        .is_err());
        stage["request_id"] = json!("finish-retry");
        crate::gray_quality::start_attempt(&mut quality, &stage, "attempt-finish.json", &now())
            .unwrap();
        quality["active_attempt"]["image"] = json!({"path":"finish.png"});
        quality["active_attempt"]["preview"] = json!({"path":"finish-half.png"});
        quality["active_attempt"]["marker"] = json!({"path":"marker.json"});
        crate::gray_quality::finish_attempt(&mut quality, None, &now()).unwrap();
        assert_eq!(quality["phase"], "collected");
        crate::gray_quality::validate(&quality, &d, "example", path).unwrap();
        assert!(crate::gray_quality::start_attempt(
            &mut quality,
            &stage,
            "duplicate-finish.json",
            &now()
        )
        .is_err());
    }

    #[test]
    fn session_admits_valid_wm_display_options_and_rejects_invalid() {
        let base = |extra: &[&str]| {
            let mut v: Vec<String> = vec![
                "session", "--mode", "frameaudit", "--package", "com.example.fixture",
                "--serial", "S", "--out", "/tmp/unused",
            ].into_iter().map(str::to_owned).collect();
            v.extend(extra.iter().map(|s| s.to_string()));
            v
        };
        let a = parse(&base(&["--wm-size", "1440x3184", "--wm-density", "616"])).unwrap();
        assert_eq!(a.wm_size.as_deref(), Some("1440x3184"));
        assert_eq!(a.wm_density, Some(616));
        assert!(admission(&base(&["--wm-size", "1440x3184", "--wm-density", "616"])).is_ok());
        assert!(parse(&base(&["--wm-size", "bad"])).is_err());
        assert!(parse(&base(&["--wm-size", "100x100"])).is_err());
        assert!(parse(&base(&["--wm-density", "50"])).is_err());
        assert!(parse(&base(&["--wm-density", "616;id"])).is_err());
    }

    #[test]
    fn replay_mode_cli_knobs_and_action_validation() {
        let base = |mode: &str, extra: &[&str]| {
            let mut v: Vec<String> = vec![
                "session", "--mode", mode, "--package", "com.example.fixture",
                "--serial", "S", "--out", "/tmp/unused",
            ].into_iter().map(str::to_owned).collect();
            v.extend(extra.iter().map(|s| s.to_string()));
            v
        };
        let parsed = parse(&base("replay", &[
            "--knob", "framedump_replay=deadbeef",
            "--knob", "debug.knobs.framedump_replay_heights=540,720,1080,1440",
            "--knob", "framedump_replay_probe=1",
        ])).unwrap();
        assert_eq!(parsed.mode, "replay");
        assert_eq!(parsed.knobs.get("debug.knobs.framedump_replay").map(String::as_str), Some("deadbeef"));
        assert_eq!(parsed.knobs.get("debug.knobs.framedump_replay_heights").map(String::as_str), Some("540,720,1080,1440"));
        assert_eq!(parsed.knobs.get("debug.knobs.framedump_replay_probe").map(String::as_str), Some("1"));
        assert!(admission(&base("replay", &["--knob", "framedump_n=16"])).is_ok());
        assert!(parse(&base("replay", &["--knob", "framedump_dir=/data/local/tmp/x"])).is_err());
        assert!(parse(&base("replay", &["--knob", "target=com.other.pkg"])).is_err());
        assert!(parse(&base("replay", &["--knob", "missing_equals"])).is_err());

        // Allowed actions split cleanly between replay and frameaudit.
        let replay_actions = allowed("replay");
        assert!(replay_actions.as_array().unwrap().contains(&json!("replay")));
        assert!(replay_actions.as_array().unwrap().contains(&json!("capture")));
        assert!(!replay_actions.as_array().unwrap().contains(&json!("trigger")));
        let fa_actions = allowed("frameaudit");
        assert!(!fa_actions.as_array().unwrap().contains(&json!("replay")));
        assert!(fa_actions.as_array().unwrap().contains(&json!("trigger")));

        // Action request validation and parameter mapping.
        let mut req = request("rep-1");
        req["action"] = json!("replay");
        req["params"] = json!({});
        validate_request(&req).unwrap();
        let default_p = parse_replay_params(&req["params"], "rep-1", LayerApi::Vulkan).unwrap();
        assert_eq!(default_p.label, "rep-1");
        assert_eq!(default_p.timeout_seconds, REPLAY_DEFAULT_TIMEOUT_SECONDS);
        assert!(default_p.knobs.is_empty());

        req["params"] = json!({
            "label": "seg_city_1",
            "frames": 24,
            "heights": [540, 720, 1080, 1440],
            "atts": [0, 3],
            "channels": ["albedo", "depth"],
            "sig": "deadbeef",
            "probe": false,
            "timeout_seconds": 120,
            "knobs": {
                "framedump_beauty_tone_check": 1,
                "framedump_n": 32,
                "custom_flag": true
            }
        });
        validate_request(&req).unwrap();
        let full_p = parse_replay_params(&req["params"], "rep-1", LayerApi::Vulkan).unwrap();
        assert_eq!(full_p.label, "seg_city_1");
        assert_eq!(full_p.timeout_seconds, 120);
        // Explicit knobs override convenience fields cleanly.
        assert_eq!(full_p.knobs["debug.knobs.framedump_n"], "32");
        assert_eq!(full_p.knobs["debug.knobs.framedump_replay_heights"], "540,720,1080,1440");
        assert_eq!(full_p.knobs["debug.knobs.framedump_replay_atts"], "0,3");
        assert_eq!(full_p.knobs["debug.knobs.framedump_beauty_read"], "albedo,depth");
        assert_eq!(full_p.knobs["debug.knobs.framedump_replay"], "deadbeef");
        assert_eq!(full_p.knobs["debug.knobs.framedump_replay_probe"], "0");
        assert_eq!(full_p.knobs["debug.knobs.framedump_beauty_tone_check"], "1");
        assert_eq!(full_p.knobs["debug.knobs.custom_flag"], "1");

        for bad_params in [
            json!({"unknown_field": 1}),
            json!({"heights": [540], "tiers": [720]}),
            json!({"frames": 0}),
            json!({"timeout_seconds": 1}),
            json!({"label": "../escape"}),
            json!({"knobs": {"framedump_go": "x"}}),
            json!({"knobs": {"framedump_dir": "/tmp/x"}}),
            json!({"knobs": {"framedump_stop": "x"}}),
            json!({"knobs": {"target": "com.other"}}),
        ] {
            req["params"] = bad_params.clone();
            assert!(validate_request(&req).is_err(), "accepted {bad_params}");
        }

        // Capability check requires replay=1, replay in allowed_actions, and replay_dir.
        req["params"] = json!({});
        let mut d = json!({
            "allowed_actions": ["capture", "replay"],
            "action_capabilities": {"sample": 2, "quality": 1, "replay": 1},
            "replay_dir": "/data/data/com.example.fixture/files/pfr_abcd1234",
        });
        replay_capability(&d, &req).unwrap();
        d.as_object_mut().unwrap().remove("replay_dir");
        assert!(replay_capability(&d, &req).is_err());

        // DeferredNarrow backoff schedule.
        assert_eq!(DeferredNarrow::poll_interval(Duration::from_secs(0)), Duration::from_secs(1));
        assert_eq!(DeferredNarrow::poll_interval(Duration::from_secs(30)), Duration::from_secs(2));
        assert_eq!(DeferredNarrow::poll_interval(Duration::from_secs(90)), Duration::from_secs(5));
    }

    #[test]
    fn gles_session_cli_api_validation() {
        let base = |mode: &str, extra: &[&str]| {
            let mut v: Vec<String> = vec![
                "session", "--api", "gles", "--mode", mode, "--package", "com.example.glesapp",
                "--serial", "S", "--out", "/tmp/unused",
            ].into_iter().map(str::to_owned).collect();
            v.extend(extra.iter().map(|s| s.to_string()));
            v
        };
        let p = parse(&base("replay", &["--knob", "gles_replay_heights=540,720,1080,1440"])).unwrap();
        assert_eq!(p.api, LayerApi::Gles);
        assert_eq!(p.mode, "replay");
        assert!(parse(&base("probe", &[])).is_ok());
        assert!(parse(&base("frameaudit", &[])).is_ok());
        assert!(parse(&base("loadop", &[])).is_err());
        assert!(parse(&base("passdump", &[])).is_err());
        assert!(parse(&base("replay", &["--knob", "gles_replay_base=/tmp/x"])).is_err());
        assert!(parse(&base("replay", &["--knob", "gles_target=com.other.pkg"])).is_err());

        // GLES replay params dispatch to debug.knobs.gles_* and reject Vulkan-only fields.
        let gles_p = parse_replay_params(
            &json!({"label": "gseg_1", "heights": [540, 720, 1080, 1440], "frames": 1, "knobs": {"gles_replay_compare": 1}}),
            "rep-g",
            LayerApi::Gles,
        ).unwrap();
        assert_eq!(gles_p.label, "gseg_1");
        assert_eq!(gles_p.knobs.get("debug.knobs.gles_replay_heights").map(String::as_str), Some("540,720,1080,1440"));
        assert_eq!(gles_p.knobs.get("debug.knobs.gles_replay_compare").map(String::as_str), Some("1"));
        assert!(!gles_p.knobs.contains_key("debug.knobs.framedump_replay_heights"));
        for bad in [
            json!({"frames": 2}),
            json!({"atts": [0]}),
            json!({"channels": ["depth"]}),
            json!({"sig": "deadbeef"}),
            json!({"probe": true}),
            json!({"knobs": {"gles_replay_go": "x"}}),
            json!({"knobs": {"gles_replay_base": "/tmp/x"}}),
        ] {
            assert!(parse_replay_params(&bad, "rep-g", LayerApi::Gles).is_err(), "accepted {bad}");
        }

        // Quality marker validation dispatches by API.
        assert!(crate::gray_quality::validate_marker_for_api(
            &json!({"layer_loaded": true, "pkg": "com.example.glesapp", "frames": 100, "draws": 5000}),
            "com.example.glesapp",
            LayerApi::Gles,
        ).is_ok());
        assert!(crate::gray_quality::validate_marker_for_api(
            &json!({"layer_loaded": true, "pkg": "com.example.glesapp", "frames": 100}),
            "com.example.glesapp",
            LayerApi::Gles,
        ).is_err());
    }

    #[test]
    fn descriptor_reads_archived_gles_session_json_above_64kib() {
        let (_temp, store, _d) = fixture();
        let nested_prefix = "/tmp/".to_owned() + &"nested_dir_segment_xxxxxxxx/".repeat(40);
        assert!(nested_prefix.len() > 1050);
        let mut files = Vec::new();
        for idx in 0..96 {
            files.push(json!({
                "path": format!("/storage/emulated/0/Android/data/com.example.fixture/files/gles_audit_{idx}.json"),
                "backup": format!("/storage/emulated/0/Android/data/com.example.fixture/files/.phonefarm-gray-tok-gles_audit_{idx}.json.bak"),
                "original_present": true,
                "acquired": true,
                "backup_done": true,
                "restored": true,
                "archive": format!("{nested_prefix}gray-session-test/output-g1-{idx}-99999-1797321920000000000.raw"),
            }));
        }
        let manifest = json!({
            "schema": "phonefarm/gray-capture-session@2",
            "control_session_id": "gray-session-test",
            "completion_owner": "gray_layer_control",
            "serial": "fake",
            "package": "com.example.fixture",
            "api": "gles",
            "gles_audit_tags": (1..=32).collect::<Vec<u32>>(),
            "files": files,
        });
        let raw = serde_json::to_vec_pretty(&manifest).unwrap();
        assert!(raw.len() > LIMIT, "fixture should exceed generic 64KiB LIMIT (got {})", raw.len());
        assert!(raw.len() < crate::gray_session::CONTROL_SESSION_JSON_LIMIT);
        store.write("gray-session-test/session.json", &manifest, true).unwrap();
        let desc = descriptor(&store).expect("descriptor should read archived session.json up to 256KiB");
        assert_eq!(desc["session_id"], "gray-session-test");
    }
}
