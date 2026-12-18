//! Finite frame-audit capture: original property values, owned files and target exit.
use crate::{
    confirmation_transport::{bounded, journal, new_file, quote as q},
    devlease::{durable_replace, Lease},
    graylayer::{self, LayerApi, LAYER_NAME, LAYER_PROPERTIES, SO, STATE},
};
use serde_json::{json, Map, Value};
use std::{cell::{Cell, RefCell}, collections::{BTreeMap, HashSet}, fs, path::{Path, PathBuf}, time::{Duration, Instant}};

const LEGACY_SCHEMA: &str = "phonefarm/gray-capture-session@1";
const SCHEMA: &str = "phonefarm/gray-capture-session@2";
const CONTROL_RESOURCE_SCHEMA: &str = "phonefarm/gray-capture-session@3";
pub(crate) const LEGACY_CONTROL_PARENT_SCHEMA: &str = "phonefarm/gray-control-resources@1";
pub(crate) const INPUT_CONTROL_PARENT_SCHEMA: &str = "phonefarm/gray-control-resources@2";
pub(crate) const CONTROL_PARENT_SCHEMA: &str = "phonefarm/gray-control-resources@3";
const SCOPE: &str = "gray_capture_owned_installation_properties_target_stopped";
const EVAL_OWNER: &str = "gray_eval_launch";
const EVAL_SCOPE: &str = "gray_eval_launch_owned_resources";
const SCRIPT_OWNER: &str = "gray_eval_script";
const LOADOP_OWNER: &str = "gray_ab_loadop";
const CONTROL_OWNER: &str = "gray_layer_control";
const CONTROL_SCOPE: &str = "gray_layer_control_owned_installation_properties_target_stopped";
const REFBENCH_OWNER: &str = "gray_refbench_loadop";
const REFBENCH_PACKAGE: &str = "io.github.hgamey.refbench";
const REFBENCH_SCOPE: &str = "gray_refbench_loadop_owned_installation_properties_outputs_target_stopped";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum RefbenchArm { BaselineOff, BaselineOn, RewriteOff, RewriteOn }
impl RefbenchArm {
    pub const ALL: [Self; 4] = [Self::BaselineOff, Self::BaselineOn, Self::RewriteOff, Self::RewriteOn];
    pub fn label(self) -> &'static str { match self {
        Self::BaselineOff => "A_noloayer_off", Self::BaselineOn => "B_nolayer_on",
        Self::RewriteOff => "C_rewrite_off", Self::RewriteOn => "D_rewrite_on",
    }}
    pub fn knob(self) -> &'static str { if matches!(self, Self::BaselineOn | Self::RewriteOn) { "on" } else { "off" } }
    pub fn layered(self) -> bool { matches!(self, Self::RewriteOff | Self::RewriteOn) }
    fn index(self) -> u64 { Self::ALL.iter().position(|arm| *arm == self).unwrap() as u64 }
}

pub(crate) struct RefbenchOutput { pub bytes: Vec<u8>, pub source_path: String }
pub(crate) struct RefbenchOutputs {
    pub refbench: Option<RefbenchOutput>,
    pub layer: Option<RefbenchOutput>,
    pub started: Option<RefbenchOutput>,
}
const CAP: u64 = 8 * 1024 * 1024;

pub(crate) struct Session {
    lease: RefCell<Lease>,
    adb: PathBuf,
    pub dir: PathBuf,
    state: RefCell<Value>,
    // A failed device check stops this attempt. A fresh recovery owner can retry
    // known completed operations; persistent pending/uncertain writes cannot.
    stopped: RefCell<Option<String>>,
    known_dirs: RefCell<HashSet<String>>,
    startup_knobs: RefCell<BTreeMap<String, String>>,
    direct_root: Cell<Option<bool>>,
}

impl Session {
    pub fn new(lease: Lease, out: &Path, pkg: &str, origin: &str) -> Result<Self, String> {
        Self::new_owned(lease, out, pkg, origin, "standalone", None)
    }

    pub fn new_eval(lease: Lease, out: &Path, pkg: &str, origin: &str, marker: Option<&str>) -> Result<Self, String> {
        Self::new_owned(lease, out, pkg, origin, EVAL_OWNER, marker)
    }
    pub fn new_script(lease: Lease, out: &Path, pkg: &str, origin: &str) -> Result<Self, String> {
        Self::new_owned(lease, out, pkg, origin, SCRIPT_OWNER, None)
    }

    pub fn new_loadop(lease: Lease, out: &Path, pkg: &str, origin: &str) -> Result<Self,String> {
        Self::new_owned(lease,out,pkg,origin,LOADOP_OWNER,None)
    }

    pub fn new_refbench_loadop(lease: Lease, out: &Path, origin: &str) -> Result<Self, String> {
        Self::new_owned(lease, out, REFBENCH_PACKAGE, origin, REFBENCH_OWNER, None)
    }

    pub fn new_control(lease: Lease, out: &Path, pkg: &str, origin: &str) -> Result<Self, String> {
        Self::new_owned(lease, out, pkg, origin, CONTROL_OWNER, None)
    }

    fn new_owned(lease: Lease, out: &Path, pkg: &str, origin: &str, owner: &str, marker: Option<&str>) -> Result<Self, String> {
        if !graylayer::valid_package(pkg) || !matches!(origin, "device" | "synthetic") {
            return Err("invalid gray capture package or evidence origin".into());
        }
        if marker.is_some_and(|name| !valid_marker(name)) { return Err("launch marker must be a safe, distinct filename in the target files directory".into()); }
        std::fs::create_dir_all(out).map_err(|e| e.to_string())?;
        let token = lease.token().to_owned();
        // The control descriptor publishes this relative directory. Its name
        // must not disclose the internal Lease token used by other producers.
        let name = if owner == CONTROL_OWNER {
            format!("gray-session-{}-{}", std::process::id(), stamp()?)
        } else { format!("gray-{token}") };
        let output_root = out.canonicalize().map_err(|e| e.to_string())?;
        let dir = output_root.join(name);
        std::fs::create_dir(&dir).map_err(|e| e.to_string())?;
        for parent in dir.ancestors() {
            fs::File::open(parent).and_then(|f| f.sync_all()).map_err(|e| e.to_string())?;
        }
        let mut state = json!({"schema":SCHEMA,"serial":lease.serial,"token":token,"package":pkg,
            "completion_owner":owner,"launch_marker":marker,"generation":0,"round_label":null,"base_recovery":null,
            "stage":"new","boot_id":null,"native_dir":null,"properties":{},"files":[],
            "remote":format!("/data/local/tmp/phonefarm-gray-{token}"),
            "staging_created":false,"installation_owned":false,"state_owned":false,
            "write_pending":null,"transport_uncertain":false,"evidence_origin":origin,
            "created_at":chrono::Utc::now().to_rfc3339()});
        if owner == CONTROL_OWNER {
            state["schema"] = json!(CONTROL_RESOURCE_SCHEMA);
            state["control_session_id"] = json!(dir.file_name().and_then(|s| s.to_str()).ok_or("invalid control session directory")?);
            state["control_resources"] = json!({"path":"eval-session.json","schema":CONTROL_PARENT_SCHEMA});
        }
        if let Some(binding) = lease.device_binding() {
            if owner != CONTROL_OWNER { return Err("device binding is only supported by control sessions".into()); }
            state["device_binding"] = json!(binding);
            state["lease_scope"] = json!("device");
        }
        let transport = transport_path_for_serial(&lease.serial)?;
        let session = Self { lease:RefCell::new(lease), adb:transport, dir,
            state:RefCell::new(state), stopped:RefCell::new(None), known_dirs:RefCell::new(HashSet::new()),
            startup_knobs:RefCell::new(BTreeMap::new()), direct_root:Cell::new(None) };
        session.save()?;
        Ok(session)
    }

    pub fn resume(dir: &Path, serial: &str) -> Result<Self, String> {
        Self::resume_owned(dir, serial, "standalone")
    }

    pub fn resume_eval(dir: &Path, serial: &str) -> Result<Self, String> {
        Self::resume_owned(dir, serial, EVAL_OWNER)
    }

    pub fn resume_loadop(dir:&Path,serial:&str)->Result<Self,String> {Self::resume_owned(dir,serial,LOADOP_OWNER)}

    pub fn resume_refbench_loadop(dir: &Path, serial: &str) -> Result<Self, String> {
        Self::resume_owned(dir, serial, REFBENCH_OWNER)
    }

    pub fn resume_control(dir: &Path, serial: &str) -> Result<Self, String> {
        Self::resume_owned(dir, serial, CONTROL_OWNER)
    }

    fn resume_owned(dir: &Path, serial: &str, owner: &str) -> Result<Self, String> {
        let dir = dir.canonicalize().map_err(|e| e.to_string())?;
        let mut state: Value = serde_json::from_slice(&bounded(&dir.join("session.json"), 1024 * 1024)?).map_err(|e| e.to_string())?;
        with_target_original(&mut state);
        validate(&state, &dir, serial)?;
        if owner == EVAL_OWNER {
            if !matches!(completion_owner(&state)?,EVAL_OWNER|SCRIPT_OWNER) {return Err("this session requires its dedicated recovery entry point".into());}
        } else { require_owner(&state, owner)?; }
        pending_clear(&state)?;
        let storage = crate::lease_storage::resolve();
        let lease = if let Some(binding) = state.get("device_binding") {
            let binding = crate::device_registry::parse_binding(&binding.to_string())?;
            Lease::acquire_device_recovery(&storage, &binding, &dir, crate::devlease::wait_timeout()?)?
        } else {
            let (root, legacy) = storage.roots()?;
            Lease::acquire_recovery(&root, &legacy, serial, &dir, crate::devlease::wait_timeout()?)?
        };
        let transport = transport_path_for_serial(&lease.serial)?;
        Ok(Self {lease:RefCell::new(lease), adb:transport, dir, state:RefCell::new(state),
            stopped:RefCell::new(None), known_dirs:RefCell::new(HashSet::new()),
            startup_knobs:RefCell::new(BTreeMap::new()), direct_root:Cell::new(None)})
    }

    fn save(&self) -> Result<(), String> {
        durable_replace(&self.dir.join("session.json"), &serde_json::to_vec_pretty(&*self.state.borrow()).map_err(|e| e.to_string())?)
    }
    fn hold(&self) -> Result<(), String> { self.lease.borrow_mut().hold_for_recovery(&self.dir) }
    fn require_eval(&self) -> Result<(), String> { require_parent(&self.state.borrow()) }
    fn package(&self) -> String { self.state.borrow()["package"].as_str().unwrap().into() }
    fn remote(&self) -> String { self.state.borrow()["remote"].as_str().unwrap().into() }
    pub(crate) fn api(&self) -> LayerApi { session_api(&self.state.borrow()).unwrap_or(LayerApi::Vulkan) }

    pub fn configure_api(&self, api: LayerApi) -> Result<(), String> {
        self.ready()?;
        if self.state.borrow()["stage"] != "new" {
            return Err("layer API must be configured before prepare".into());
        }
        if api == LayerApi::Gles {
            self.state.borrow_mut()["api"] = json!("gles");
            self.save()?;
        }
        Ok(())
    }
    fn ready(&self) -> Result<(), String> {
        pending_clear(&self.state.borrow())?;
        if let Some(error) = &*self.stopped.borrow() { return Err(error.clone()); }
        Ok(())
    }
    fn stop<T>(&self, error: String) -> Result<T, String> {
        if self.stopped.borrow().is_none() { *self.stopped.borrow_mut() = Some(error.clone()); }
        Err(error)
    }

    fn is_hdc(&self) -> bool {
        crate::device::is_hdc_serial(&self.lease.borrow().serial)
    }

    fn transport_target_args(&self) -> Vec<String> {
        let serial = self.lease.borrow().serial.clone();
        if let Some(key) = crate::device::hdc_key(&serial) {
            vec!["-t".into(), key.into()]
        } else {
            vec!["-s".into(), serial]
        }
    }

    fn command(&self, operation: &str, args: &[String], timeout: u64) -> Result<crate::lease_command::Output, String> {
        let args: Vec<String> = [self.transport_target_args(), args.to_vec()].concat();
        journal(&self.dir, json!({"event":"command_intent","operation":operation,"args":args}))?;
        let result = crate::lease_command::run(&self.lease.borrow(), &self.adb, &args,
            &self.dir.join("commands"), operation, Duration::from_millis(timeout));
        let output = match result {
            Ok(output) => output,
            Err(error) => {
                self.state.borrow_mut()["transport_uncertain"] = json!(true);
                let saved = self.save();
                let held = self.hold();
                return self.stop(format!("{operation}: {error}; uncertainty_saved={}; hold_saved={}", saved.is_ok(), held.is_ok()));
            }
        };
        // These raw transport files exist independently of later result JSON.
        journal(&self.dir, json!({"event":"command_result","operation":operation,
            "code":output.code,"stdout_path":output.stdout_path}))?;
        if output.code != 0 {
            return self.stop(format!("{operation}: exit {}: {}", output.code, output.stderr.trim()));
        }
        Ok(output)
    }
    fn read(&self, operation: &str, command: &str) -> Result<String, String> {
        self.ready()?;
        Ok(self.command(operation, &["shell".into(), command.into()], 30_000)?.stdout)
    }
    pub(crate) fn is_direct_root(&self) -> bool {
        if let Some(v) = self.direct_root.get() {
            return v;
        }
        let mut args = self.transport_target_args();
        args.push("shell".into());
        args.push("id -u".into());
        let direct = crate::lease_command::run(
            &self.lease.borrow(),
            &self.adb,
            &args,
            &self.dir.join("commands"),
            "root_direct_probe",
            Duration::from_millis(4_000),
        )
        .ok()
        .is_some_and(|out| out.code == 0 && crate::device::uid_output_is_root(&out.stdout));
        self.direct_root.set(Some(direct));
        direct
    }
    pub(crate) fn wrap_root(&self, command: &str) -> String {
        crate::device::wrap_root_cmd(command, self.is_direct_root())
    }
    fn root_read(&self, operation: &str, command: &str) -> Result<String, String> {
        self.read(operation, &self.wrap_root(command))
    }
    fn write_update(&self, operation: &str, args: &[String], update: impl FnOnce(&mut Value)) -> Result<(), String> {
        self.mutate(operation, args, 120_000, update).map(|_| ())
    }
    fn mutate(&self, operation: &str, args: &[String], timeout: u64, update: impl FnOnce(&mut Value)) -> Result<crate::lease_command::Output, String> {
        self.ready()?;
        self.hold()?;
        let pending = json!({"operation":operation,"args":args});
        {
            let mut state = self.state.borrow_mut();
            state["write_pending"] = pending.clone();
            if state["schema"] == SCHEMA || state["schema"] == CONTROL_RESOURCE_SCHEMA { state["base_recovery"] = Value::Null; }
        }
        self.save()?;
        let output = self.command(operation, args, timeout)?;
        {
            let mut state = self.state.borrow_mut();
            update(&mut state);
            state["write_pending"] = Value::Null;
        }
        if let Err(error) = self.save() {
            self.state.borrow_mut()["write_pending"] = pending;
            return self.stop(format!("write completion persistence failed: {error}"));
        }
        Ok(output)
    }
    fn write(&self, operation: &str, command: &str) -> Result<(), String> {
        self.write_update(operation, &["shell".into(), command.into()], |_| {})
    }
    fn root_write(&self, operation: &str, command: &str) -> Result<(), String> {
        self.write(operation, &self.wrap_root(command))
    }
    fn root_update(&self, operation: &str, command: &str, update: impl FnOnce(&mut Value)) -> Result<(), String> {
        self.write_update(operation, &["shell".into(), self.wrap_root(command)], update)
    }

    /// Internal identity only: token must never enter the public descriptor.
    pub fn control_identity(&self) -> Result<Value, String> {
        require_owner(&self.state.borrow(), CONTROL_OWNER)?;
        let state = self.state.borrow();
        let mut identity = json!({"serial":state["serial"],"token":state["token"],"boot_id":state["boot_id"],
            "native_dir":state["native_dir"],"package":state["package"],"session":self.dir,
            "completion_owner":CONTROL_OWNER,"control_session_id":state["control_session_id"],
            "control_parent_schema":state["control_resources"]["schema"],
            "evidence_origin":state["evidence_origin"]});
        if let Some(binding) = state.get("device_binding") {
            identity["device_binding"] = binding.clone();
            identity["lease_scope"] = json!("device");
        }
        Ok(identity)
    }

    pub fn control_ready(&self) -> Result<(), String> {
        require_owner(&self.state.borrow(), CONTROL_OWNER)?;
        self.ready()
    }

    pub fn control_has_resources(&self) -> Result<bool, String> {
        require_owner(&self.state.borrow(), CONTROL_OWNER)?;
        Ok(self.state.borrow()["schema"] == CONTROL_RESOURCE_SCHEMA)
    }

    pub fn eval_identity(&self) -> Result<Value, String> {
        self.require_eval()?;
        let state = self.state.borrow();
        let mut identity = json!({"serial":state["serial"],"token":state["token"],"boot_id":state["boot_id"],
            "native_dir":state["native_dir"],"package":state["package"],"session":self.dir,
            "completion_owner":completion_owner(&state)?,
            "control_parent_schema":state["control_resources"]["schema"],
            "evidence_origin":state["evidence_origin"],"base_recovery":state["base_recovery"]});
        if let Some(binding) = state.get("device_binding") {
            identity["device_binding"] = binding.clone();
            identity["lease_scope"] = json!("device");
        }
        Ok(identity)
    }
    pub fn eval_ready(&self) -> Result<(), String> { self.require_eval()?; self.ready() }
    pub fn eval_transport(&self, operation: &str, args: &[String], timeout_ms: u64, mutation: bool) -> Result<crate::lease_command::Output, String> {
        self.eval_ready()?;
        if mutation {
            if self.state.borrow()["stage"] != "active" { return Err("eval mutations require an active gray installation session".into()); }
            self.mutate(operation, args, timeout_ms, |_| {})
        } else {
            self.command(operation, args, timeout_ms)
        }
    }
    pub fn eval_present(&self, path: &str) -> Result<bool, String> { self.eval_ready()?; self.present(path) }
    pub fn eval_stop_target(&self) -> Result<(), String> {
        self.eval_ready()?;
        if self.state.borrow()["stage"] != "active" { return Err("eval target stop requires an active gray installation session".into()); }
        self.stop_target()
    }
    pub fn eval_launch_marker(&self) -> Result<Option<String>, String> {
        self.eval_ready()?;
        let marker = self.state.borrow()["launch_marker"].as_str().map(str::to_owned);
        let Some(marker) = marker else { return Ok(None); };
        let path = launch_marker_path(&self.package(), &marker);
        if !self.present(&path)? { return Ok(None); }
        self.root_read("launch_marker", &format!("cat {}", q(&path))).map(Some)
    }

    // A missing directory is proved through a successful ancestor listing, not
    // a failed ls/test. Positive directory knowledge only avoids repeated walks;
    // every actual absence decision still uses a fresh successful listing.
    fn entries(&self, dir: &str) -> Result<Option<Vec<String>>, String> {
        if dir != "/" && !self.known_dirs.borrow().contains(dir) {
            let (parent, name) = split_path(dir)?;
            if self.entries(&parent)?.is_none_or(|names| !names.iter().any(|n| n == &name)) {
                return Ok(None);
            }
        }
        let output = self.root_read("directory_listing", &format!("ls -1A -- {}", q(dir)))?;
        self.known_dirs.borrow_mut().insert(dir.into());
        Ok(Some(output.lines().map(str::to_owned).collect()))
    }
    fn present(&self, path: &str) -> Result<bool, String> {
        let (parent, name) = split_path(path)?;
        Ok(self.entries(&parent)?.is_some_and(|names| names.iter().any(|n| n == &name)))
    }
    fn expect_presence(&self, path: &str, expected: bool) -> Result<(), String> {
        if self.present(path)? != expected {
            return self.stop(format!("file presence readback differs: {path}, expected_present={expected}"));
        }
        Ok(())
    }
    fn native_dir(&self) -> Result<String, String> {
        if self.is_hdc() {
            // OpenHarmony 7.1 kernel XPM/fs-verity rejects unsigned `.so` files under userdata
            // (`el1/bundle`); `EglWrapperLayer::DoLoadLayers` searches `/system/lib64/` first.
            let dump = self.read("native_directory", &format!("bm dump -n {}", q(&self.package())))?;
            if crate::device::parse_main_ability(&dump).is_empty() {
                return self.stop("target OpenHarmony bundle is not installed or has no main ability".into());
            }
            let dir = graylayer::OHOS_GLES_INSTALL_DIR.to_string();
            if self.entries(&dir)?.is_none() {
                return self.stop("target has no readable /system/lib64 directory".into());
            }
            return Ok(dir);
        }
        let dump = self.read("native_directory", &format!("dumpsys package {}", q(&self.package())))?;
        let paths: Vec<_> = dump.lines().filter_map(|l| l.trim().strip_prefix("legacyNativeLibraryDir=")).collect();
        if paths.len() != 1 || !graylayer::valid_install_dir(paths[0]) {
            return self.stop("unrecognized current native library directory".into());
        }
        let dir = format!("{}/arm64", paths[0]);
        if self.entries(&dir)?.is_none() { return self.stop("target has no readable arm64 native library directory".into()); }
        Ok(dir)
    }
    fn property(&self, property: &str) -> Result<String, String> {
        if self.is_hdc() {
            let raw = self.read("property_readback", &format!("param get {}", q(property)))?;
            let value = crate::device::parse_oh_param_get(&raw);
            if value.contains(['\n', '\r', '\0']) || value.len() > graylayer::PROP_VALUE_MAX {
                return self.stop(format!("invalid property readback: {property}"));
            }
            return Ok(value);
        }
        let value = self.read("property_readback", &format!("getprop {}", q(property)))?;
        let value = value.strip_suffix('\n').unwrap_or(&value).to_owned();
        if value.contains(['\n', '\r', '\0']) || value.len() > graylayer::PROP_VALUE_MAX {
            return self.stop(format!("invalid property readback: {property}"));
        }
        Ok(value)
    }
    fn set_property(&self, property: &str, value: &str) -> Result<(), String> {
        if self.is_hdc() {
            let command = format!("param set {} {}", q(property), q(value));
            self.root_write("property_write", &command)?;
            if self.property(property)? != value {
                return self.stop(format!("property readback differs: {property}"));
            }
            return Ok(());
        }
        // debug.* is settable by the shell domain everywhere; some root tools (Honor, su in u:r:kernel) are denied it by init.
        let command = format!("setprop {} {}", q(property), q(value));
        if property.starts_with("debug.") { self.write("property_write", &command)?; } else { self.root_write("property_write", &command)?; }
        if self.property(property)? != value {
            return self.stop(format!("property readback differs: {property}"));
        }
        Ok(())
    }
    fn stop_target(&self) -> Result<(), String> {
        let package = self.package();
        if self.is_hdc() {
            let cmd = format!(
                "aa force-stop {} 2>&1 || true; p=$(pidof {} 2>/dev/null); [ -n \"$p\" ] && kill -9 $p 2>/dev/null || true",
                q(&package),
                q(&package),
            );
            self.root_write("stop_target", &cmd)?;
            if self.target_alive()? {
                return self.stop("target process absence not verified".into());
            }
            return Ok(());
        }
        self.write("stop_target", &format!("am force-stop {}", q(&package)))?;
        if self.target_alive()? {
            return self.stop("target process absence not verified".into());
        }
        Ok(())
    }

    pub fn target_alive(&self) -> Result<bool, String> {
        let ps = self.root_read("target_readback", "ps -A -o NAME")?;
        match target_in_process_list(&ps, &self.package()) {
            Ok(alive) => Ok(alive),
            Err(error) => self.stop(error),
        }
    }

    pub fn crash_log(&self) -> Result<String, String> {
        if self.is_hdc() {
            return self.root_read("crash_log", "hilog -x | tail -n 200");
        }
        self.root_read("crash_log", "logcat -b crash -d -t 200")
    }

    pub fn configure_display(&self, wm_size: Option<&str>, wm_density: Option<u32>) -> Result<(), String> {
        self.ready()?;
        if self.state.borrow()["stage"] != "new" {
            return Err("display override must be configured before prepare".into());
        }
        if wm_size.is_none() && wm_density.is_none() {
            return Ok(());
        }
        if self.is_hdc() {
            return Err("--wm-size / --wm-density is not supported on OpenHarmony (hdc) devices".into());
        }
        let size = wm_size.map(parse_wm_size).transpose()?;
        let density = wm_density.map(validate_wm_density).transpose()?;
        self.state.borrow_mut()["display"] = json!({
            "requested_size": size,
            "requested_density": density,
            "original_size": null,
            "original_density": null,
            "size_applied": false,
            "density_applied": false,
            "restored": false,
        });
        self.save()
    }

    pub fn configure_knobs(&self, mode: &str, knobs: &BTreeMap<String, String>) -> Result<Option<String>, String> {
        self.ready()?;
        if self.state.borrow()["stage"] != "new" {
            return Err("session knobs must be configured before prepare".into());
        }
        let api = self.api();
        let is_hdc = self.is_hdc();
        let mut effective = BTreeMap::new();
        let replay_dir = if mode == "replay" {
            let package = self.package();
            let token = self.state.borrow()["token"].as_str().unwrap_or("").to_owned();
            let dir = managed_replay_dir_for(&package, &token, is_hdc)?;
            let prop_dir = replay_dir_prop_value(&dir, &package, is_hdc);
            if api == LayerApi::Gles {
                let p = |name: &str| if is_hdc { graylayer::ohos_prop_for(name) } else { name.to_string() };
                effective.insert(p("debug.knobs.gles_replay"), "1".into());
                effective.insert(p("debug.knobs.gles_replay_base"), prop_dir);
                effective.insert(p("debug.knobs.gles_replay_go"), String::new());
                effective.insert(p("debug.knobs.gles_replay_fmt"), "platform".into());
            } else {
                effective.insert("debug.knobs.framedump".into(), "1".into());
                effective.insert("debug.knobs.framedump_dir".into(), prop_dir);
                effective.insert("debug.knobs.framedump_go".into(), String::new());
                effective.insert("debug.knobs.framedump_stop".into(), String::new());
                effective.insert("debug.knobs.framedump_n".into(), "16".into());
            }
            Some(dir)
        } else {
            None
        };
        for (raw_name, value) in knobs {
            let prop = normalize_knob_name_for(raw_name, is_hdc)?;
            validate_knob_value(value)?;
            let managed_base = if api == LayerApi::Gles {
                if is_hdc { "debug.graphic.knobs.gles_replay_base" } else { "debug.knobs.gles_replay_base" }
            } else {
                "debug.knobs.framedump_dir"
            };
            if replay_dir.is_some() && prop == managed_base {
                return Err(format!("{prop} is managed by replay mode"));
            }
            effective.insert(prop, value.clone());
        }
        if let Some(dir) = &replay_dir {
            self.state.borrow_mut()["replay_dir"] = json!(dir);
            self.save()?;
        }
        *self.startup_knobs.borrow_mut() = effective;
        Ok(replay_dir)
    }

    pub fn prepare(&self) -> Result<(), String> {
        self.ready()?;
        if self.state.borrow()["stage"] != "new" { return Err("gray capture already prepared".into()); }
        let api = self.api();
        let is_hdc = self.is_hdc();
        if is_hdc && api != LayerApi::Gles {
            return Err("OpenHarmony (hdc) gray-layer session currently supports --api gles only".into());
        }
        let boot = self.read("boot_identity", "cat /proc/sys/kernel/random/boot_id")?;
        let boot = boot.trim();
        if boot.is_empty() || !boot.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-') {
            return self.stop("invalid device boot identity".into());
        }
        let native = self.native_dir()?;
        let mut check_absent = vec![
            api.state_path().to_string(),
            format!("{native}/{}", api.so_name()),
            self.remote(),
        ];
        if let Some(dir) = self.state.borrow().get("replay_dir").and_then(Value::as_str) {
            check_absent.push(dir.to_owned());
        }
        for path in check_absent {
            if self.present(&path)? { return self.stop(format!("pre-existing installation/session path; refusing overwrite: {path}")); }
        }
        let api_props = session_layer_properties(api, is_hdc);
        let global_prop = session_global_prop(api, is_hdc);
        let mut properties = Map::new();
        for &property in api_props {
            properties.insert(property.into(), json!(self.property(property)?));
        }
        if properties[global_prop] != "" {
            return self.stop(format!("global {} layer is already enabled; reconcile it before capture", api.as_str()));
        }
        if is_hdc && properties[graylayer::OHOS_GLES_HAP_PROP] != "" {
            return self.stop("debug.graphic.debug_hap is already set; reconcile it before capture".into());
        }
        let extra_keys: Vec<String> = self
            .startup_knobs
            .borrow()
            .keys()
            .filter(|k| !api_props.contains(&k.as_str()))
            .cloned()
            .collect();
        let mut extra_properties = Map::new();
        for property in extra_keys {
            extra_properties.insert(property.clone(), json!(self.property(&property)?));
        }
        let has_display = self.state.borrow().get("display").is_some();
        let display_orig = if has_display {
            let size_out = self.read("wm_size_readback", "wm size")?;
            let (phys_size, over_size) = parse_wm_size_readback(&size_out)?;
            if let Some(ov) = over_size {
                return self.stop(format!("wm size already has an override ({ov}); reset before capture"));
            }
            let dens_out = self.read("wm_density_readback", "wm density")?;
            let (phys_dens, over_dens) = parse_wm_density_readback(&dens_out)?;
            if let Some(ov) = over_dens {
                return self.stop(format!("wm density already has an override ({ov}); reset before capture"));
            }
            Some((phys_size, phys_dens))
        } else {
            None
        };
        let token = self.state.borrow()["token"].as_str().unwrap().to_owned();
        let mut files = Vec::new();
        let paths = session_output_paths(&self.state.borrow())?;
        for path in paths {
            let (parent, name) = split_path(&path)?;
            let backup = format!("{parent}/.phonefarm-gray-{token}-{name}.bak");
            if self.present(&backup)? { return self.stop(format!("backup already exists: {backup}")); }
            files.push(json!({"path":path,"backup":backup,"original_present":self.present(&path)?,
                "acquired":false,"backup_done":false,"restored":false,"archive":null}));
        }
        let mut state = self.state.borrow_mut();
        state["boot_id"] = json!(boot); state["native_dir"] = json!(native);
        state["properties"] = Value::Object(properties); state["files"] = json!(files);
        if !extra_properties.is_empty() {
            state["extra_properties"] = Value::Object(extra_properties);
        }
        if let Some((phys_size, phys_dens)) = display_orig {
            state["display"]["original_size"] = json!(phys_size);
            state["display"]["original_density"] = json!(phys_dens);
        }
        state["stage"] = json!("prepared");
        drop(state);
        self.save()
    }

    pub fn install(&self, so: Option<&str>, ts: bool, extras: Option<&str>) -> Result<(), String> {
        self.install_mode(so, ts, extras, None, true, None)
    }

    pub fn install_storeop(&self, so: Option<&str>, rule: &str, extras: Option<&str>) -> Result<(), String> {
        let rule = storeop_rule(rule)?;
        self.install_mode(so, false, extras, Some(&rule), true, None)
    }
    pub fn install_script(&self, so: Option<&str>) -> Result<(), String> {
        require_owner(&self.state.borrow(), SCRIPT_OWNER)?;
        self.install_mode(so, false, None, None, false, None)
    }

    pub fn install_loadop(&self,so:Option<&str>)->Result<(),String> {
        require_owner(&self.state.borrow(),LOADOP_OWNER)?;
        self.install_mode(so,false,None,None,false,None)
    }

    pub fn install_control(&self, so: Option<&str>, mode: &str) -> Result<(), String> {
        require_owner(&self.state.borrow(), CONTROL_OWNER)?;
        if let Some(rejection) = graylayer::mode_admission_rejection(mode, so.is_some()) {
            return Err(rejection.to_string());
        }
        let api = self.api();
        let properties = control_properties_for_target(api, mode, self.is_hdc())?;
        self.install_mode(so, false, None, None, false, Some(properties))
    }

    fn install_mode(&self, so: Option<&str>, ts: bool, extras: Option<&str>, storeop: Option<&str>, frameaudit: bool, control: Option<Vec<&'static str>>) -> Result<(), String> {
        self.ready()?;
        if self.state.borrow()["stage"] != "prepared" { return Err("gray capture must be prepared before install".into()); }
        let api = self.api();
        let is_hdc = self.is_hdc();
        let local = so.map(str::to_owned).unwrap_or_else(|| api.default_so_path());
        let local = crate::eval::resolve_path(&local).ok_or("layer SO not found")?;
        let metadata = fs::metadata(&local).map_err(|e| e.to_string())?;
        if !metadata.is_file() || metadata.len() == 0 { return Err("layer SO must be a nonempty regular file".into()); }
        let extras = intent_extras(extras.unwrap_or(""))?;
        let component = self.launch_component()?;
        self.activate_outputs()?;
        self.install_owned_layer(&local)?;
        let package = self.package();
        let startup_knobs = self.startup_knobs.borrow().clone();
        let api_props = session_layer_properties(api, is_hdc);
        let global_prop = session_global_prop(api, is_hdc);
        let target_prop = session_target_prop(api, is_hdc);
        for (index, &property) in api_props.iter().enumerate().filter(|(_, p)| **p != global_prop) {
            let value = if property == target_prop
                || (is_hdc && (property == graylayer::OHOS_GLES_HAP_PROP || property == graylayer::OHOS_GLES_LEGACY_TARGET_PROP))
            {
                package.as_str()
            } else if let Some(override_val) = startup_knobs.get(property) {
                override_val.as_str()
            } else if let Some(values) = &control {
                values[index]
            } else {
                match property {
                    "debug.knobs.passdump" if completion_owner(&self.state.borrow())? != LOADOP_OWNER => "1",
                    "debug.knobs.frameaudit" if frameaudit => "1",
                    "debug.knobs.frameaudit_ts" if ts => "1",
                    graylayer::STOREOP_PROP => storeop.unwrap_or("0"),
                    graylayer::STOREOP_LIVE_PROP if storeop.is_some() => "1",
                    _ => "0",
                }
            };
            self.set_property(property, value)?;
        }
        for (property, value) in &startup_knobs {
            if !api_props.contains(&property.as_str()) {
                self.set_property(property, value)?;
            }
        }
        self.set_property(global_prop, session_global_value(api, is_hdc))?;
        self.launch_target(&component, &extras)
    }

    // Activation owns the target/output obligations even before a layer exists.
    fn activate_outputs(&self) -> Result<(), String> {
        self.ready()?;
        if self.state.borrow()["stage"] != "prepared" { return Err("gray outputs must be prepared before activation".into()); }
        self.hold()?;
        self.state.borrow_mut()["stage"] = json!("active");
        if let Err(error) = self.save() { return self.stop(format!("active intent persistence failed: {error}")); }
        self.stop_target()?;
        let req_size = self.state.borrow().get("display").and_then(|d| d["requested_size"].as_str()).map(str::to_owned);
        let req_dens = self.state.borrow().get("display").and_then(|d| d["requested_density"].as_u64()).map(|v| v as u32);
        if let Some(sz) = req_size {
            self.write_update("wm_size_override", &["shell".into(), format!("wm size {sz}")], |s| {
                s["display"]["size_applied"] = json!(true);
            })?;
            let (_, ov) = parse_wm_size_readback(&self.read("wm_size_verify", "wm size")?)?;
            if ov.as_deref() != Some(sz.as_str()) {
                return self.stop(format!("wm size override readback differs: expected {sz}, got {ov:?}"));
            }
        }
        if let Some(dpi) = req_dens {
            self.write_update("wm_density_override", &["shell".into(), format!("wm density {dpi}")], |s| {
                s["display"]["density_applied"] = json!(true);
            })?;
            let (_, ov) = parse_wm_density_readback(&self.read("wm_density_verify", "wm density")?)?;
            if ov != Some(dpi) {
                return self.stop(format!("wm density override readback differs: expected {dpi}, got {ov:?}"));
            }
        }
        let files = self.state.borrow()["files"].as_array().unwrap().clone();
        for (index, file) in files.iter().enumerate() {
            let path = file["path"].as_str().unwrap();
            let backup = file["backup"].as_str().unwrap();
            self.expect_presence(path, file["original_present"] == true)?;
            self.expect_presence(backup, false)?;
            if file["original_present"] == true {
                self.root_update("backup_history", &format!("mv -- {} {}", q(path), q(backup)), |state| {
                    state["files"][index]["backup_done"] = json!(true);
                    state["files"][index]["acquired"] = json!(true);
                })?;
                self.expect_presence(path, false)?; self.expect_presence(backup, true)?;
            } else {
                // Preparation-time absence alone does not establish ownership.
                // Acquire only after the target stopped and this fresh check.
                self.state.borrow_mut()["files"][index]["acquired"] = json!(true);
                if let Err(error) = self.save() { return self.stop(format!("output ownership persistence failed: {error}")); }
            }
        }
        Ok(())
    }

    fn install_owned_layer(&self, local: &Path) -> Result<(), String> {
        self.ready()?;
        let state = self.state.borrow();
        if state["stage"] != "active" || ["installation_owned", "state_owned", "staging_created"].iter().any(|key| state[*key] != false)
            || state["files"].as_array().is_none_or(|files| files.iter().any(|f| f["acquired"] != true || f["restored"] == true)) {
            return Err("layer installation requires active outputs and no existing owned installation".into());
        }
        drop(state);
        let api = self.api();
        let is_hdc = self.is_hdc();
        let so = api.so_name();
        let state_path = api.state_path();
        let remote = self.remote();
        // adb push runs as shell; a root-owned 0755 directory would reject it.
        self.write_update("create_staging", &["shell".into(), format!("mkdir -- {}", q(&remote))], |s| s["staging_created"] = json!(true))?;
        let push_args: Vec<String> = if is_hdc {
            vec!["file".into(), "send".into(), local.to_string_lossy().into(), format!("{remote}/{so}")]
        } else {
            vec!["push".into(), local.to_string_lossy().into(), format!("{remote}/{so}")]
        };
        self.write_update("push_layer", &push_args, |_| {})?;
        let installed = format!("{}/{so}", self.state.borrow()["native_dir"].as_str().unwrap());
        self.root_update("install_layer", &format!("cp -- {} {}", q(&format!("{remote}/{so}")), q(&installed)), |s| s["installation_owned"] = json!(true))?;
        if is_hdc {
            self.root_write("layer_mode", &format!("chmod 644 {}", q(&installed)))?;
            self.root_write("layer_owner", &format!("chown root:root {}", q(&installed)))?;
            self.root_write("layer_context", &format!("chcon u:object_r:system_lib_file:s0 {}", q(&installed)))?;
            self.expect_presence(&installed, true)?;
            let mode = self.root_read("layer_metadata", &format!("stat -c '%a %u %g' {}", q(&installed)))?;
            let context = self.root_read("layer_context_readback", &format!("ls -Zd -- {}", q(&installed)))?;
            if mode.trim() != "644 0 0"
                || !context.split_whitespace().any(|s| s == "u:object_r:system_lib_file:s0")
            {
                return self.stop("installed layer mode/owner/context readback differs".into());
            }
        } else {
            self.root_write("layer_mode", &format!("chmod 755 {}", q(&installed)))?;
            self.root_write("layer_owner", &format!("chown system:system {}", q(&installed)))?;
            self.root_write("layer_context", &format!("chcon u:object_r:apk_data_file:s0 {}", q(&installed)))?;
            self.expect_presence(&installed, true)?;
            let mode = self.root_read("layer_metadata", &format!("stat -c '%a %u %g' {}", q(&installed)))?;
            let context = self.root_read("layer_context_readback", &format!("ls -Zd -- {}", q(&installed)))?;
            if mode.trim() != "755 1000 1000" || !context.split_whitespace().any(|s| s == "u:object_r:apk_data_file:s0") {
                return self.stop("installed layer mode/owner/context readback differs".into());
            }
        }
        let registration = format!("{}|{}", self.package(), self.state.borrow()["native_dir"].as_str().unwrap());
        self.root_update("register_layer", &format!("printf '%s\\n' {} > {}", q(&registration), q(state_path)), |s| s["state_owned"] = json!(true))?;
        if self.root_read("registration_readback", &format!("cat {}", q(state_path)))?.trim_end_matches('\n') != registration {
            return self.stop("layer registration readback differs".into());
        }
        Ok(())
    }

    fn launch_component(&self) -> Result<String, String> {
        if self.is_hdc() {
            let dump = self.read("resolve_activity", &format!("bm dump -n {}", q(&self.package())))?;
            let ability = crate::device::parse_main_ability(&dump);
            if ability.is_empty()
                || !ability.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'$'))
            {
                return Err("could not resolve a main ability for the OpenHarmony target bundle".into());
            }
            return Ok(ability);
        }
        let activity = self.read("resolve_activity", &format!("cmd package resolve-activity --brief {}", q(&self.package())))?;
        let component = activity.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("").trim();
        if component.split_once('/').is_none_or(|(pkg, class)| pkg != self.package() || class.is_empty()
            || !class.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'$'))) {
            return Err("could not resolve a launch component for the target package".into());
        }
        Ok(component.into())
    }
    fn launch_target(&self, component: &str, extras: &[String]) -> Result<(), String> {
        if self.is_hdc() {
            return self.write(
                "launch_target",
                &format!("aa start -b {} -a {}", q(&self.package()), q(component)),
            );
        }
        let extras = extras.iter().map(|arg| q(arg)).collect::<Vec<_>>().join(" ");
        self.write("launch_target", &format!("am start -n {} {extras}", q(component)))
    }

    pub fn restart_eval(&self, label: &str, rule: Option<&str>, extras: &str) -> Result<(), String> {
        require_owner(&self.state.borrow(), EVAL_OWNER)?;
        self.restart_mode(label, rule, false, extras)
    }
    pub fn restart_script(&self, label: &str, layered: bool, loadop: bool, storeop: &str) -> Result<(), String> {
        require_owner(&self.state.borrow(), SCRIPT_OWNER)?;
        self.restart_mode(label, layered.then_some(storeop), loadop && layered, "")
    }
    pub fn restart_loadop(&self,label:&str,rewrite:bool)->Result<(),String> {
        require_owner(&self.state.borrow(),LOADOP_OWNER)?;
        self.restart_mode(label,Some("0"),rewrite,"")
    }

    pub fn start_refbench_arm(&self, arm: RefbenchArm, frames: u32, intensity: u32, so: Option<&str>) -> Result<(), String> {
        require_owner(&self.state.borrow(), REFBENCH_OWNER)?;
        refbench_next_arm(&self.state.borrow(), arm)?;
        self.ready()?;
        if !(60..=100000).contains(&frames) || !(1..=64).contains(&intensity) {
            return Err("refbench frames must be 60..100000 and intensity 1..64".into());
        }
        let extras = intent_extras(&format!("--es scene bw_pingpong --es run_id {} --es frames {frames} --es intensity {intensity} --es knob.loadop {}", arm.label(), arm.knob()))?;
        let local = if arm == RefbenchArm::RewriteOff {
            let path = so.map(str::to_owned).unwrap_or_else(graylayer::layer_so_path);
            let path = crate::eval::resolve_path(&path).ok_or("layer SO not found")?;
            let metadata = fs::metadata(&path).map_err(|e| e.to_string())?;
            if !metadata.is_file() || metadata.len() == 0 { return Err("layer SO must be a nonempty regular file".into()); }
            Some(path)
        } else { None };
        let state = self.state.borrow().clone();
        let native = state["native_dir"].as_str().ok_or("refbench is not prepared")?;
        if self.read("refbench_boot", "cat /proc/sys/kernel/random/boot_id")?.trim() != state["boot_id"].as_str().unwrap_or("") {
            return self.stop("device boot changed before refbench arm".into());
        }
        if self.native_dir()? != native { return self.stop("target installation changed before refbench arm".into()); }
        if arm == RefbenchArm::RewriteOn {
            if state["installation_owned"] != true || state["state_owned"] != true {
                return Err("last refbench arm requires the original owned installation".into());
            }
            self.check_registration()?;
            self.expect_presence(&format!("{native}/{SO}"), true)?;
            if self.property("debug.vulkan.layers")? != "" { return self.stop("previous refbench layer has not been narrowed".into()); }
        } else {
            // A/B are genuinely uninstalled; C proves the same condition before
            // its first install. Merely turning loadop off is not this baseline.
            if state["installation_owned"] != false || state["state_owned"] != false || state["staging_created"] != false {
                return Err("unlayered refbench arm already owns an installation".into());
            }
            self.expect_presence(&format!("{native}/{SO}"), false)?;
            self.expect_presence(STATE, false)?;
            if self.property("debug.vulkan.layers")? != "" { return self.stop("refbench unlayered condition is not clear".into()); }
        }
        let component = self.launch_component()?;
        if arm == RefbenchArm::BaselineOff {
            self.activate_outputs()?;
        } else {
            if self.target_alive()? { return Err("previous refbench target has not exited; no next arm launched".into()); }
            self.stop_target()?;
            self.clear_round_outputs()?;
        }
        {
            let mut state = self.state.borrow_mut();
            for file in state["files"].as_array_mut().unwrap() { file["archive"] = Value::Null; }
            state["generation"] = json!(arm.index());
            state["round_label"] = json!(arm.label());
        }
        if let Err(error) = self.save() { return self.stop(format!("refbench arm intent persistence failed: {error}")); }
        journal(&self.dir, json!({"event":"refbench_arm","label":arm.label(),"layered":arm.layered(),
            "frames":frames,"intensity":intensity,"knob_loadop":arm.knob(),"extras":extras}))?;
        if let Some(local) = local { self.install_owned_layer(&local)?; }
        if arm.layered() {
            let package = self.package();
            for (property, value) in LAYER_PROPERTIES.into_iter().zip(control_properties("loadop")?) {
                let value = if property == graylayer::TARGET_PROP { &package } else { value };
                if property != "debug.vulkan.layers" { self.set_property(property, value)?; }
            }
            self.set_property("debug.vulkan.layers", LAYER_NAME)?;
        }
        self.launch_target(&component, &extras)
    }

    pub fn refbench_outputs(&self) -> Result<RefbenchOutputs, String> {
        require_owner(&self.state.borrow(), REFBENCH_OWNER)?;
        self.ready()?;
        if self.state.borrow()["stage"] != "active" || self.state.borrow()["round_label"].is_null() {
            return Err("refbench outputs require a started arm".into());
        }
        Ok(RefbenchOutputs {
            refbench: self.refbench_raw([launch_marker_path(REFBENCH_PACKAGE, "refbench_out.json")])?,
            layer: self.refbench_raw(output_paths(REFBENCH_PACKAGE).into_iter().filter(|p| p.contains("knobs_layer_out")))?,
            started: self.refbench_raw([launch_marker_path(REFBENCH_PACKAGE, "refbench_started")])?,
        })
    }

    fn refbench_raw(&self, paths: impl IntoIterator<Item=String>) -> Result<Option<RefbenchOutput>, String> {
        for path in paths {
            if !self.present(&path)? { continue; }
            let output = self.command("refbench_output", &["shell".into(), self.wrap_root(&format!("cat {}", q(&path)))], 30_000)?;
            return Ok(Some(RefbenchOutput { bytes: bounded(&output.stdout_path, CAP)?, source_path: path }));
        }
        Ok(None)
    }

    fn restart_mode(&self, label: &str, rule: Option<&str>, loadop: bool, extras: &str) -> Result<(), String> {
        self.eval_ready()?;
        if !valid_label(label) { return Err("invalid eval round label".into()); }
        let rule = rule.map(storeop_rule).transpose()?;
        let extras = intent_extras(extras)?;
        let state = self.state.borrow();
        if state["stage"] != "active" || state["installation_owned"] != true || state["state_owned"] != true
            || state["files"].as_array().is_none_or(|files| files.iter().any(|f| f["acquired"] != true || f["restored"] == true)) {
            return Err("eval restart requires the original active installation and owned outputs".into());
        }
        let generation = state["generation"].as_u64().ok_or("missing eval generation")?.checked_add(1).ok_or("eval generation overflow")?;
        let expected_boot = state["boot_id"].as_str().unwrap().to_owned();
        let expected_native = state["native_dir"].as_str().unwrap().to_owned();
        drop(state);
        if self.read("restart_boot", "cat /proc/sys/kernel/random/boot_id")?.trim() != expected_boot {
            return self.stop("device boot changed before eval restart".into());
        }
        if self.native_dir()? != expected_native { return self.stop("target installation changed before eval restart".into()); }
        self.check_registration()?;
        self.expect_presence(&format!("{expected_native}/{SO}"), true)?;
        let component = self.launch_component()?;
        self.stop_target()?;
        self.narrow()?;
        self.clear_round_outputs()?;
        {
            let mut state = self.state.borrow_mut();
            for file in state["files"].as_array_mut().unwrap() { file["archive"] = Value::Null; }
            state["generation"] = json!(generation);
            state["round_label"] = json!(label);
        }
        if let Err(error) = self.save() { return self.stop(format!("round transition persistence failed: {error}")); }
        journal(&self.dir, json!({"event":"eval_round","generation":generation,"label":label,"rule":rule}))?;
        let package = self.package();
        for property in LAYER_PROPERTIES.into_iter().filter(|p| *p != "debug.vulkan.layers") {
            let value = match property {
                "debug.knobs.passdump" if rule.is_some() && completion_owner(&self.state.borrow())? != LOADOP_OWNER => "1",
                "debug.knobs.loadop" if loadop => "1",
                graylayer::STOREOP_PROP => rule.as_deref().unwrap_or("0"),
                graylayer::TARGET_PROP => &package,
                _ => "0",
            };
            self.set_property(property, value)?;
        }
        self.set_property("debug.vulkan.layers", if rule.is_some() { LAYER_NAME } else { "" })?;
        self.launch_target(&component, &extras)
    }

    fn clear_round_outputs(&self) -> Result<(), String> {
        let files = self.state.borrow()["files"].as_array().unwrap().clone();
        for (index, file) in files.iter().enumerate() {
            let path = file["path"].as_str().unwrap();
            self.expect_presence(file["backup"].as_str().unwrap(), file["original_present"] == true)?;
            if self.present(path)? {
                self.archive(index, path)?;
                self.root_update("clear_round_output", &format!("rm -f -- {}", q(path)), |s| s["files"][index]["archive"] = Value::Null)?;
                self.expect_presence(path, false)?;
            }
        }
        Ok(())
    }

    // Participating applications declare this action and identify their renderer's
    // VkInstance with their Android package in VkApplicationInfo::pApplicationName.
    pub fn declares_renderer(&self) -> Result<bool, String> {
        let package = self.package();
        let component = self.read("resolve_renderer", &format!(
            "cmd package resolve-activity --brief -a io.github.hgamey.action.VULKAN_RENDERER -p {}", q(&package)))?;
        Ok(component.lines().filter_map(|line| line.trim().split_once('/')).any(|(pkg, _)| pkg == package))
    }

    pub fn wait_for_renderer(&self, deadline: Instant, stopped: impl Fn() -> bool) -> Result<Value, String> {
        let package = self.package();
        let mut observed_first = false;
        loop {
            if stopped() { return Err("stopped while waiting for application presentation".into()); }
            if Instant::now() >= deadline { return Err("timed out waiting for application presentation".into()); }
            if let Some(marker) = self.marker()? {
                if !observed_first {
                    journal(&self.dir, json!({"event":"first_renderer_marker","instances":marker["instances"]}))?;
                    observed_first = true;
                }
                if let Some(proof) = first_application_present(&marker, &package) {
                    self.narrow()?;
                    journal(&self.dir, json!({"event":"application_presented","instance":proof}))?;
                    return Ok(proof);
                }
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    }

    pub fn narrow(&self) -> Result<(), String> {
        let api = self.api();
        let is_hdc = self.is_hdc();
        self.set_property(session_global_prop(api, is_hdc), "")?;
        if is_hdc && api == LayerApi::Gles {
            self.set_property(graylayer::OHOS_GLES_HAP_PROP, "")?;
        }
        Ok(())
    }
    pub fn set_storeop(&self, on: bool) -> Result<(), String> { self.set_property(graylayer::STOREOP_ON_PROP, if on { "1" } else { "0" }) }
    pub fn trigger(&self, go: u32) -> Result<(), String> {
        let api = self.api();
        if api == LayerApi::Gles {
            self.acquire_gles_audit_tag(go)?;
            let prop = if self.is_hdc() {
                graylayer::ohos_prop_for(graylayer::GLES_AUDIT_GO_PROP)
            } else {
                graylayer::GLES_AUDIT_GO_PROP.to_string()
            };
            return self.set_property(&prop, &go.to_string());
        }
        self.set_property(graylayer::FA_GO_PROP, &go.to_string())
    }

    fn acquire_gles_audit_tag(&self, tag: u32) -> Result<(), String> {
        self.ready()?;
        if self.state.borrow()["stage"] != "active" {
            return Err("GLES audit trigger requires an active session".into());
        }
        let already = self
            .state
            .borrow()
            .get("gles_audit_tags")
            .and_then(Value::as_array)
            .is_some_and(|arr| arr.iter().any(|v| v.as_u64() == Some(u64::from(tag))));
        if already {
            return Ok(());
        }
        let pkg = self.package();
        let token = self.state.borrow()["token"].as_str().unwrap_or("").to_owned();
        let candidates = gles_audit_tag_paths_for_target(&pkg, tag, self.is_hdc());
        gles_audit_tag_fits(&self.state.borrow(), &self.dir, tag, &candidates)?;
        let mut new_entries = Vec::with_capacity(candidates.len());
        for path in &candidates {
            let (parent, name) = split_path(path)?;
            let backup = format!("{parent}/.phonefarm-gray-{token}-{name}.bak");
            if self.present(&backup)? {
                return Err(format!("GLES audit backup already exists: {backup}"));
            }
            let orig_present = self.present(path)?;
            new_entries.push(json!({
                "path": path,
                "backup": backup,
                "original_present": orig_present,
                "acquired": false,
                "backup_done": false,
                "restored": false,
                "archive": null,
            }));
        }
        let start_idx;
        {
            let mut state = self.state.borrow_mut();
            if state.get("gles_audit_tags").and_then(Value::as_array).is_none() {
                state["gles_audit_tags"] = json!([]);
            }
            state["gles_audit_tags"].as_array_mut().unwrap().push(json!(tag));
            let files = state["files"].as_array_mut().ok_or("missing gray session files")?;
            start_idx = files.len();
            files.extend(new_entries);
        }
        self.save()?;
        for offset in 0..candidates.len() {
            let index = start_idx + offset;
            let (path, backup, orig_present) = {
                let state = self.state.borrow();
                let f = &state["files"][index];
                (
                    f["path"].as_str().unwrap().to_owned(),
                    f["backup"].as_str().unwrap().to_owned(),
                    f["original_present"] == true,
                )
            };
            self.expect_presence(&path, orig_present)?;
            self.expect_presence(&backup, false)?;
            if orig_present {
                self.root_update(
                    "backup_history",
                    &format!("mv -- {} {}", q(&path), q(&backup)),
                    |state| {
                        state["files"][index]["backup_done"] = json!(true);
                        state["files"][index]["acquired"] = json!(true);
                    },
                )?;
                self.expect_presence(&path, false)?;
                self.expect_presence(&backup, true)?;
            } else {
                self.state.borrow_mut()["files"][index]["acquired"] = json!(true);
                self.save()?;
            }
        }
        Ok(())
    }
    pub fn tap(&self, x: u32, y: u32) -> Result<(), String> {
        if self.is_hdc() {
            return self.write("tap", &format!("uitest uiInput click {x} {y}"));
        }
        self.write("tap", &format!("input tap {x} {y}"))
    }
    pub fn swipe(&self, x1: u32, y1: u32, x2: u32, y2: u32, duration_ms: u32) -> Result<(), String> {
        if !(1..=10_000).contains(&duration_ms) { return Err("swipe duration must be 1..10000 ms".into()); }
        let cmd = if self.is_hdc() {
            let dist = ((f64::from(x2) - f64::from(x1)).hypot(f64::from(y2) - f64::from(y1))).max(1.0);
            let vel = ((dist / (f64::from(duration_ms) / 1000.0)).round() as u32).clamp(200, 40_000);
            format!("uitest uiInput swipe {x1} {y1} {x2} {y2} {vel}")
        } else {
            format!("input swipe {x1} {y1} {x2} {y2} {duration_ms}")
        };
        self.mutate("swipe", &["shell".into(), cmd],
            u64::from(duration_ms) + 30_000, |_| {}).map(|_| ())
    }

    pub fn display_rotation(&self) -> Result<u32, String> {
        if self.is_hdc() {
            return Ok(0);
        }
        rotation_from_input(&self.read("display_rotation", "dumpsys input")?)
    }


    fn json_output(&self, audit: bool, go: Option<u32>) -> Result<Option<Value>, String> {
        let api = self.api();
        let is_hdc = self.is_hdc();
        let pkg = self.package();
        let audit_stem = api.output_stems()[1];
        let mut candidates: Vec<String> = Vec::new();
        if audit && api == LayerApi::Gles {
            if let Some(expected) = go {
                candidates.extend(gles_audit_tag_paths_for_target(&pkg, expected, is_hdc));
            }
        }
        candidates.extend(
            output_paths_for_target(&pkg, api, is_hdc)
                .into_iter()
                .filter(|p| p.contains(audit_stem) == audit),
        );
        for path in candidates {
            if !self.present(&path)? { continue; }
            let text = self.root_read("capture_json", &format!("cat {}", q(&path)))?;
            let value: Value = serde_json::from_str(&text).map_err(|e| format!("invalid capture JSON at {path}: {e}"))?;
            if go.is_none_or(|expected| {
                value["go"].as_u64() == Some(expected.into())
                    || (api == LayerApi::Gles && value["tag"].as_str() == Some(expected.to_string().as_str()))
            }) {
                return Ok(Some(value));
            }
        }
        Ok(None)
    }
    pub fn marker(&self) -> Result<Option<Value>, String> { self.json_output(false, None) }
    /// Like `marker()`, but treats a transient JSON parse error (e.g. while the layer
    /// is rewriting `knobs_layer_out.json` / `gles_layer_out.json` in place) as `Ok(None)`
    /// while still failing on any transport or device error.
    pub fn marker_if_valid(&self) -> Result<Option<Value>, String> {
        let api = self.api();
        let is_hdc = self.is_hdc();
        let audit_stem = api.output_stems()[1];
        for path in output_paths_for_target(&self.package(), api, is_hdc).into_iter().filter(|p| !p.contains(audit_stem)) {
            if !self.present(&path)? { continue; }
            let text = self.root_read("capture_json", &format!("cat {}", q(&path)))?;
            if let Ok(value) = serde_json::from_str::<Value>(&text) {
                return Ok(Some(value));
            }
        }
        Ok(None)
    }
    pub fn audit(&self, go: u32) -> Result<Option<Value>, String> { self.json_output(true, Some(go)) }

    /// Write an arbitrary `debug.knobs.*` property during an active session, recording its
    /// pre-session original value in `extra_properties` before the first mutation so recovery
    /// always restores it.
    pub fn set_knob_property(&self, raw_name: &str, value: &str) -> Result<(), String> {
        self.ready()?;
        let api = self.api();
        let is_hdc = self.is_hdc();
        let prop = normalize_knob_name_for(raw_name, is_hdc)?;
        validate_knob_value(value)?;
        let managed_base = if api == LayerApi::Gles {
            if is_hdc { "debug.graphic.knobs.gles_replay_base" } else { "debug.knobs.gles_replay_base" }
        } else {
            "debug.knobs.framedump_dir"
        };
        if self.state.borrow().get("replay_dir").and_then(Value::as_str).is_some()
            && prop == managed_base
        {
            return Err(format!("{prop} is managed by replay mode"));
        }
        let api_props = session_layer_properties(api, is_hdc);
        let tracked = api_props.contains(&prop.as_str())
            || self
                .state
                .borrow()
                .get("extra_properties")
                .and_then(Value::as_object)
                .is_some_and(|m| m.contains_key(&prop));
        if !tracked {
            let orig = self.property(&prop)?;
            {
                let mut state = self.state.borrow_mut();
                if state.get("extra_properties").and_then(Value::as_object).is_none() {
                    state["extra_properties"] = json!({});
                }
                state["extra_properties"][&prop] = json!(orig);
            }
            self.save()?;
        }
        self.set_property(&prop, value)
    }

    /// Fresh directory listing that bypasses positive directory cache for dynamic paths.
    pub fn list_remote_dir(&self, dir: &str) -> Result<Option<Vec<String>>, String> {
        self.ready()?;
        self.known_dirs.borrow_mut().remove(dir);
        self.entries(dir)
    }

    /// List and stat all regular files directly inside `dir`, returning `(filename, size_bytes)`
    /// in deterministic sorted order. Rejects unsafe filenames.
    pub fn stat_remote_regular_files(&self, dir: &str) -> Result<Vec<(String, u64)>, String> {
        let Some(mut names) = self.list_remote_dir(dir)? else {
            return Ok(Vec::new());
        };
        names.sort();
        let mut safe_names = Vec::with_capacity(names.len());
        for name in names {
            if name.is_empty()
                || name == "."
                || name == ".."
                || name.contains('/')
                || name.chars().any(char::is_control)
            {
                return Err(format!("unsafe remote filename in {dir}: {name:?}"));
            }
            safe_names.push(name);
        }
        let mut result = Vec::new();
        for chunk in safe_names.chunks(64) {
            let quoted = chunk
                .iter()
                .map(|name| q(&format!("{dir}/{name}")))
                .collect::<Vec<_>>()
                .join(" ");
            let out = self.root_read("stat_replay_files", &format!("stat -c '%s %f' {quoted}"))?;
            let lines: Vec<&str> = out.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
            if lines.len() != chunk.len() {
                return Err(format!(
                    "unexpected stat line count in {dir}: expected {}, got {}",
                    chunk.len(),
                    lines.len()
                ));
            }
            for (name, line) in chunk.iter().zip(lines) {
                let (size_s, mode_hex) = line
                    .split_once(' ')
                    .ok_or_else(|| format!("unrecognized stat output for {name}: {line:?}"))?;
                let size: u64 = size_s
                    .parse()
                    .map_err(|_| format!("invalid file size for {name}: {size_s:?}"))?;
                let mode = u32::from_str_radix(mode_hex.trim(), 16)
                    .map_err(|_| format!("invalid file mode for {name}: {mode_hex:?}"))?;
                // S_IFMT = 0o170000, S_IFREG = 0o100000
                if (mode & 0o170000) == 0o100000 {
                    result.push((name.clone(), size));
                }
            }
        }
        Ok(result)
    }

    /// Stream a single remote file directly to `local_path` under the device lease, enforcing
    /// `max_bytes` and exact `expected_size` match.
    pub fn pull_remote_file(
        &self,
        remote_path: &str,
        local_path: &Path,
        expected_size: u64,
        max_bytes: u64,
        timeout_ms: u64,
    ) -> Result<u64, String> {
        self.ready()?;
        if !graylayer::valid_install_dir(remote_path) {
            return Err("invalid remote file path".into());
        }
        if expected_size > max_bytes {
            return Err(format!(
                "remote file {remote_path} ({expected_size} bytes) exceeds limit ({max_bytes} bytes)"
            ));
        }
        if self.is_hdc() {
            let mut args = self.transport_target_args();
            args.extend([
                "file".into(),
                "recv".into(),
                remote_path.into(),
                local_path.to_string_lossy().into(),
            ]);
            journal(
                &self.dir,
                json!({"event":"command_intent","operation":"pull_replay_file","remote":remote_path,"expected_bytes":expected_size}),
            )?;
            let result = crate::lease_command::run(
                &self.lease.borrow(),
                &self.adb,
                &args,
                &self.dir.join("commands"),
                "pull_replay_file",
                Duration::from_millis(timeout_ms),
            );
            let output = match result {
                Ok(output) => output,
                Err(error) => {
                    let _ = fs::remove_file(local_path);
                    self.state.borrow_mut()["transport_uncertain"] = json!(true);
                    let saved = self.save();
                    let held = self.hold();
                    return self.stop(format!(
                        "pull_replay_file: {error}; uncertainty_saved={}; hold_saved={}",
                        saved.is_ok(),
                        held.is_ok()
                    ));
                }
            };
            let actual_bytes = fs::symlink_metadata(local_path)
                .ok()
                .filter(|m| m.is_file())
                .map(|m| m.len());
            journal(
                &self.dir,
                json!({"event":"command_result","operation":"pull_replay_file","code":output.code,"bytes":actual_bytes}),
            )?;
            if output.code != 0 || output.stdout.contains("[Fail]") {
                let _ = fs::remove_file(local_path);
                return Err(format!(
                    "pull_replay_file {remote_path}: exit {}: {} {}",
                    output.code,
                    output.stdout.trim(),
                    output.stderr.trim()
                ));
            }
            let Some(bytes) = actual_bytes else {
                let _ = fs::remove_file(local_path);
                return Err(format!("pull_replay_file {remote_path}: local file missing after hdc file recv"));
            };
            if bytes > max_bytes || bytes != expected_size {
                let _ = fs::remove_file(local_path);
                return Err(format!(
                    "pull_replay_file {remote_path}: expected {expected_size} bytes, got {bytes}"
                ));
            }
            return Ok(bytes);
        }
        let args = vec![
            "-s".into(),
            self.lease.borrow().serial.clone(),
            "exec-out".into(),
            self.wrap_root(&format!("cat {}", q(remote_path))),
        ];
        journal(
            &self.dir,
            json!({"event":"command_intent","operation":"pull_replay_file","remote":remote_path,"expected_bytes":expected_size}),
        )?;
        let result = crate::lease_command::run_to_file(
            &self.lease.borrow(),
            &self.adb,
            &args,
            &self.dir.join("commands"),
            local_path,
            max_bytes,
            "pull_replay_file",
            Duration::from_millis(timeout_ms),
        );
        let output = match result {
            Ok(output) => output,
            Err(error) => {
                let _ = fs::remove_file(local_path);
                self.state.borrow_mut()["transport_uncertain"] = json!(true);
                let saved = self.save();
                let held = self.hold();
                return self.stop(format!(
                    "pull_replay_file: {error}; uncertainty_saved={}; hold_saved={}",
                    saved.is_ok(),
                    held.is_ok()
                ));
            }
        };
        journal(
            &self.dir,
            json!({"event":"command_result","operation":"pull_replay_file","code":output.code,"bytes":output.bytes}),
        )?;
        if output.code != 0 {
            let _ = fs::remove_file(local_path);
            return Err(format!(
                "pull_replay_file {remote_path}: exit {}: {}",
                output.code,
                output.stderr.trim()
            ));
        }
        if output.bytes != expected_size {
            let _ = fs::remove_file(local_path);
            return Err(format!(
                "pull_replay_file {remote_path}: expected {expected_size} bytes, got {}",
                output.bytes
            ));
        }
        Ok(output.bytes)
    }

    /// Delete one segment subdirectory under the session-managed replay directory and verify absence.
    pub fn remove_replay_segment(&self, label: &str) -> Result<(), String> {
        self.ready()?;
        if !valid_label(label) || label.contains('/') || label.contains("..") {
            return Err("invalid replay segment label".into());
        }
        let replay_dir = self
            .state
            .borrow()
            .get("replay_dir")
            .and_then(Value::as_str)
            .map(str::to_owned)
            .ok_or("session has no managed replay directory")?;
        if !valid_managed_replay_dir_for(&self.package(), &replay_dir, self.is_hdc()) {
            return Err("invalid managed replay directory".into());
        }
        let seg_dir = format!("{replay_dir}/{label}");
        if self.present(&seg_dir)? {
            self.root_write("remove_replay_segment", &format!("rm -rf -- {}", q(&seg_dir)))?;
            let prefix = format!("{seg_dir}/");
            self.known_dirs
                .borrow_mut()
                .retain(|d| d != &seg_dir && !d.starts_with(&prefix));
            self.expect_presence(&seg_dir, false)?;
        }
        Ok(())
    }
    pub fn screenshot(&self, dst: &Path) -> Result<(), String> {
        new_file(dst, &self.screenshot_bytes()?)
    }
    pub fn screenshot_bytes(&self) -> Result<Vec<u8>, String> {
        self.ready()?;
        if self.is_hdc() {
            let token = self.state.borrow()["token"].as_str().unwrap_or("ohos").to_owned();
            let ts = stamp()?;
            let remote_jpg = format!("/data/local/tmp/pf-gray-shot-{token}-{}-{ts}.jpeg", std::process::id());
            let local_jpg = self.dir.join("commands").join(format!("shot-{}-{ts}.jpeg", std::process::id()));
            let capture_res = (|| -> Result<Vec<u8>, String> {
                self.command("screenshot", &["shell".into(), format!("snapshot_display -f {}", q(&remote_jpg))], 30_000)?;
                self.command("screenshot_recv", &["file".into(), "recv".into(), remote_jpg.clone(), local_jpg.to_string_lossy().into()], 30_000)?;
                let raw = bounded(&local_jpg, CAP)?;
                let img = image::load_from_memory(&raw).map_err(|e| format!("failed to decode OpenHarmony screenshot: {e}"))?;
                let mut png = Vec::new();
                img.write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
                    .map_err(|e| format!("failed to encode OpenHarmony screenshot as PNG: {e}"))?;
                if png.len() as u64 > CAP {
                    return Err("encoded OpenHarmony screenshot exceeds size limit".into());
                }
                Ok(png)
            })();
            let _ = fs::remove_file(&local_jpg);
            if self.ready().is_ok() {
                let _ = self.command("screenshot_cleanup", &["shell".into(), format!("rm -f -- {}", q(&remote_jpg))], 10_000);
            }
            return capture_res;
        }
        let output = self.command("screenshot", &["exec-out".into(), "screencap".into(), "-p".into()], 30_000)?;
        let bytes = bounded(&output.stdout_path, CAP)?;
        if !bytes.starts_with(b"\x89PNG\r\n\x1a\n") { return Err("screenshot is not a PNG".into()); }
        Ok(bytes)
    }

    fn archive(&self, index: usize, path: &str) -> Result<(), String> {
        let prior = self.state.borrow()["files"][index]["archive"].as_str().map(str::to_owned);
        if let Some(prior) = prior {
            let meta = fs::symlink_metadata(&prior).map_err(|e| format!("recorded archive unavailable: {e}"))?;
            if !meta.is_file() || meta.len() > CAP { return Err("recorded archive is not a bounded regular file".into()); }
            bounded(Path::new(&prior), CAP).map_err(|e| format!("recorded archive unreadable: {e}"))?;
            return Ok(());
        }
        let output = self.command("archive_output", &["shell".into(), self.wrap_root(&format!("cat {}", q(path)))], 30_000)?;
        let generation = self.state.borrow()["generation"].as_u64().unwrap_or(0);
        let name = format!("output-g{generation}-{index}-{}-{}.raw", std::process::id(), stamp()?);
        let destination = self.dir.join(name);
        new_file(&destination, &bounded(&output.stdout_path, CAP)?)?;
        journal(&self.dir, json!({"event":"output_archived","generation":generation,"index":index,"remote":path,"archive":destination}))?;
        self.state.borrow_mut()["files"][index]["archive"] = json!(destination);
        self.save()
    }
    fn restore_file(&self, index: usize) -> Result<(), String> {
        let file = self.state.borrow()["files"][index].clone();
        if file["acquired"] != true { return Ok(()); }
        let path = file["path"].as_str().unwrap(); let backup = file["backup"].as_str().unwrap();
        let original = file["original_present"] == true;
        if file["restored"] == true {
            self.expect_presence(path, original)?; self.expect_presence(backup, false)?;
            return Ok(());
        }
        self.expect_presence(backup, original)?;
        if self.present(path)? {
            self.archive(index, path)?;
            self.root_write("remove_capture_output", &format!("rm -f -- {}", q(path)))?;
            self.expect_presence(path, false)?;
        }
        if original {
            self.root_update("restore_history", &format!("mv -- {} {}", q(backup), q(path)), |s| s["files"][index]["restored"] = json!(true))?;
        } else {
            self.state.borrow_mut()["files"][index]["restored"] = json!(true); self.save()?;
        }
        self.expect_presence(path, original)?; self.expect_presence(backup, false)
    }
    fn restore(&self) -> Result<Value, String> {
        validate(&self.state.borrow(), &self.dir, &self.lease.borrow().serial)?;
        pending_clear(&self.state.borrow())?;
        if self.state.borrow()["stage"] != "active" {
            return Ok(json!({"scope":"no_device_mutations","no_device_mutations":true,"target_stopped":null,"property_values_restored":null}));
        }
        self.ready()?;
        let boot = self.read("recovery_boot", "cat /proc/sys/kernel/random/boot_id")?;
        if self.state.borrow()["boot_id"].as_str() != Some(boot.trim()) { return self.stop("device boot changed; original values cannot be applied automatically".into()); }
        let expected_native = self.state.borrow()["native_dir"].as_str().ok_or("missing native directory")?.to_owned();
        if expected_native != self.native_dir()? { return self.stop("target installation directory changed; recovery refused".into()); }
        let api = self.api();
        let so = api.so_name();
        let state_path = api.state_path();
        let uninstalled_refbench = completion_owner(&self.state.borrow())? == REFBENCH_OWNER && self.state.borrow()["installation_owned"] == false;
        if uninstalled_refbench {
            self.expect_presence(&format!("{expected_native}/{so}"), false)?;
        }
        let state_owned = self.state.borrow()["state_owned"] == true;
        if self.present(state_path)? {
            if !state_owned { return self.stop("unowned layer registration appeared; recovery refused".into()); }
            self.check_registration()?;
        }
        self.stop_target()?;
        self.narrow()?;
        let mut local_errors = Vec::new();
        let count = self.state.borrow()["files"].as_array().unwrap().len();
        for index in 0..count {
            if let Err(error) = self.restore_file(index) {
                // Artifact storage errors need not prevent other known-safe
                // cleanup. Device/identity uncertainty always stops immediately.
                self.ready()?;
                local_errors.push(error);
            }
        }
        let installed = format!("{}/{so}", self.state.borrow()["native_dir"].as_str().unwrap());
        if self.state.borrow()["installation_owned"] == true {
            self.root_write("remove_layer", &format!("rm -f -- {}", q(&installed)))?;
            self.expect_presence(&installed, false)?;
        }
        if state_owned && self.present(state_path)? {
            self.check_registration()?;
            self.root_write("remove_registration", &format!("rm -f -- {}", q(state_path)))?;
        }
        self.expect_presence(state_path, false)?;
        let staging_created = self.state.borrow()["staging_created"] == true;
        if staging_created && self.present(&self.remote())? {
            self.root_write("remove_staging_layer", &format!("rm -f -- {}", q(&format!("{}/{so}", self.remote()))))?;
            let entries = self.entries(&self.remote())?.ok_or("staging directory disappeared during recovery")?;
            if !entries.is_empty() { return self.stop("unexpected staging files; directory preserved".into()); }
            self.root_write("remove_staging_directory", &format!("rmdir -- {}", q(&self.remote())))?;
        }
        self.expect_presence(&self.remote(), false)?;
        let is_hdc = self.is_hdc();
        let replay_dir = self.state.borrow().get("replay_dir").and_then(Value::as_str).map(str::to_owned);
        if let Some(dir) = replay_dir {
            if !valid_managed_replay_dir_for(&self.package(), &dir, is_hdc) {
                return self.stop("invalid managed replay directory; recovery refused".into());
            }
            if self.present(&dir)? {
                self.root_write("remove_replay_dir", &format!("rm -rf -- {}", q(&dir)))?;
                let prefix = format!("{dir}/");
                self.known_dirs.borrow_mut().retain(|d| d != &dir && !d.starts_with(&prefix));
            }
            self.expect_presence(&dir, false)?;
        }
        let originals = self.state.borrow()["properties"].clone();
        for &property in session_layer_properties(api, is_hdc) { self.set_property(property, originals[property].as_str().ok_or("missing original property")?)?; }
        let extra_originals: Vec<(String, String)> = self
            .state
            .borrow()
            .get("extra_properties")
            .and_then(Value::as_object)
            .map(|m| {
                let mut pairs: Vec<(String, String)> = m
                    .iter()
                    .filter_map(|(k, v)| v.as_str().map(|s| (k.clone(), s.to_owned())))
                    .collect();
                pairs.sort_by(|a, b| a.0.cmp(&b.0));
                pairs
            })
            .unwrap_or_default();
        for (property, value) in extra_originals {
            self.set_property(&property, &value)?;
        }
        let display_snapshot = self.state.borrow().get("display").cloned();
        let display_restored = if let Some(disp) = display_snapshot {
            if disp["size_applied"] == true {
                self.write_update("wm_size_reset", &["shell".into(), "wm size reset".into()], |_| {})?;
                let (_, ov) = parse_wm_size_readback(&self.read("wm_size_restore_verify", "wm size")?)?;
                if ov.is_some() {
                    return self.stop(format!("wm size reset readback still shows override: {ov:?}"));
                }
            }
            if disp["density_applied"] == true {
                self.write_update("wm_density_reset", &["shell".into(), "wm density reset".into()], |_| {})?;
                let (_, ov) = parse_wm_density_readback(&self.read("wm_density_restore_verify", "wm density")?)?;
                if ov.is_some() {
                    return self.stop(format!("wm density reset readback still shows override: {ov:?}"));
                }
            }
            self.state.borrow_mut()["display"]["restored"] = json!(true);
            self.save()?;
            Some(true)
        } else {
            None
        };
        if !local_errors.is_empty() { return Err(local_errors.join("; ")); }
        let (_, scope) = local_recovery_contract(completion_owner(&self.state.borrow())?);
        let mut rec = json!({"scope":scope,"target_stopped":true,
            "app_check":"force-stop succeeded; exact package/package:child names absent from ps NAME",
            "property_values_restored":true,"owned_installation_absent":true,
            "acquired_historical_files_restored":true,"owned_staging_absent":true,"game_state_restored":false});
        if let Some(ok) = display_restored {
            rec["display_restored"] = json!(ok);
        }
        Ok(rec)
    }

    fn check_registration(&self) -> Result<(), String> {
        let registration = self.root_read("recovery_registration", &format!("cat {}", q(self.api().state_path())))?;
        let expected = format!("{}|{}", self.package(), self.state.borrow()["native_dir"].as_str().unwrap());
        if registration.trim_end_matches('\n') != expected {
            return self.stop("layer registration no longer matches this session".into());
        }
        Ok(())
    }

    pub fn finish(&self, error: Option<&str>) -> Result<Value, String> {
        self.finish_owned(error, "standalone")
    }

    pub fn finish_refbench_loadop(&self, error: Option<&str>) -> Result<Value, String> {
        self.finish_owned(error, REFBENCH_OWNER)
    }

    pub fn finish_control(&self, error: Option<&str>) -> Result<Value, String> {
        self.finish_owned(error, CONTROL_OWNER)
    }

    fn finish_owned(&self, error: Option<&str>, owner: &str) -> Result<Value, String> {
        require_local_completion(&self.state.borrow(), owner)?;
        let mut value = self.restore_report(error)?;
        if value["status"] == "verified" {
            let report_path = PathBuf::from(value["report_path"].as_str().ok_or("missing recovery report path")?);
            self.lease.borrow_mut().complete_recovery(value["scope"].as_str().unwrap(), self.state.borrow()["evidence_origin"].as_str().unwrap(), &[&report_path])?;
            value["status"] = json!("reported_complete");
        }
        Ok(value)
    }

    pub fn restore_for_eval(&self, error: Option<&str>) -> Result<Value, String> {
        self.require_eval()?;
        self.state.borrow_mut()["base_recovery"] = Value::Null;
        self.save()?;
        let value = self.restore_report(error)?;
        if value["status"] == "verified" {
            self.state.borrow_mut()["base_recovery"] = value["report_path"].clone();
            if let Err(error) = self.save() {
                self.state.borrow_mut()["base_recovery"] = Value::Null;
                self.hold()?;
                return Err(format!("base recovery evidence persistence failed: {error}"));
            }
        }
        Ok(value)
    }

    pub fn complete_eval(&self, parent_report: &Path) -> Result<(), String> {
        self.require_eval()?;
        pending_clear(&self.state.borrow())?;
        let state = self.state.borrow().clone();
        let base_path = PathBuf::from(state["base_recovery"].as_str().ok_or("gray base has not been verified since the last mutation")?);
        let base = read_local_report(&base_path, &self.dir)?;
        let control = completion_owner(&state)? == CONTROL_OWNER;
        let base_schema = if control { "phonefarm/gray-control-recovery@1" } else { "phonefarm/gray-capture-recovery@1" };
        let base_scope = if control { CONTROL_SCOPE } else { SCOPE };
        if base["schema"] != base_schema || base["status"] != "verified"
            || (base["scope"] != base_scope && base["scope"] != "no_device_mutations")
            || !report_matches(&base, &state, &self.dir) {
            return Err("current base recovery report is not verified for this session".into());
        }
        if base["scope"] != "no_device_mutations" { self.ready()?; }
        let parent = read_local_report(parent_report, &self.dir)?;
        let (schema, scope) = parent_recovery_contract(completion_owner(&state)?)?;
        if parent["schema"] != schema || parent["status"] != "verified"
            || parent["scope"] != scope || parent["base_recovery"] != state["base_recovery"]
            || !report_matches(&parent, &state, &self.dir) {
            return Err("parent recovery report is not verified for this gray eval session".into());
        }
        self.lease.borrow_mut().complete_recovery(scope, state["evidence_origin"].as_str().unwrap(), &[parent_report, &base_path])
    }

    fn restore_report(&self, error: Option<&str>) -> Result<Value, String> {
        let (schema, default_scope) = local_recovery_contract(completion_owner(&self.state.borrow())?);
        let checks = self.restore();
        let scope = checks.as_ref().ok().and_then(|v| v["scope"].as_str()).unwrap_or(default_scope).to_owned();
        let report_path = self.dir.join(format!("recovery-{}-{}.json", std::process::id(), stamp()?));
        let value = json!({"schema":schema,"status":if checks.is_ok(){"verified"}else{"required"},
            "scope":scope,"serial":self.lease.borrow().serial,"token":self.state.borrow()["token"],
            "completion_owner":completion_owner(&self.state.borrow())?,"package":self.package(),"session":self.dir,
            "checks":checks.as_ref().ok(),"error":checks.as_ref().err(),"experiment_error":error,
            "evidence_origin":self.state.borrow()["evidence_origin"],"game_state_restored":false,
            "report_path":report_path,"at":chrono::Utc::now().to_rfc3339()});
        if checks.is_err() { self.hold()?; }
        new_file(&report_path, &serde_json::to_vec_pretty(&value).map_err(|e| e.to_string())?)?;
        Ok(value)
    }
}

fn adb_path() -> Result<PathBuf, String> { crate::device::locate_adb().map(PathBuf::from).ok_or("ADB not available".into()) }
fn transport_path_for_serial(serial: &str) -> Result<PathBuf, String> {
    if crate::device::is_hdc_serial(serial) {
        crate::device::locate_hdc().map(PathBuf::from).ok_or("HDC not available".into())
    } else {
        adb_path()
    }
}
fn session_layer_properties(api: LayerApi, is_hdc: bool) -> &'static [&'static str] {
    if is_hdc && api == LayerApi::Gles {
        &graylayer::OHOS_GLES_LAYER_PROPERTIES
    } else {
        api.layer_properties()
    }
}
fn session_global_prop(api: LayerApi, is_hdc: bool) -> &'static str {
    if is_hdc && api == LayerApi::Gles {
        graylayer::OHOS_GLES_LAYER_PROP
    } else {
        api.global_prop()
    }
}
fn session_global_value(api: LayerApi, is_hdc: bool) -> &'static str {
    if is_hdc && api == LayerApi::Gles {
        graylayer::OHOS_GLES_LAYER_VALUE
    } else {
        api.global_value()
    }
}
fn session_target_prop(api: LayerApi, is_hdc: bool) -> &'static str {
    if is_hdc && api == LayerApi::Gles {
        graylayer::OHOS_GLES_TARGET_PROP
    } else {
        api.target_prop()
    }
}
fn stamp() -> Result<i64, String> { chrono::Utc::now().timestamp_nanos_opt().ok_or("timestamp unavailable".into()) }
fn split_path(path: &str) -> Result<(String, String), String> {
    if !graylayer::valid_install_dir(path) { return Err("invalid absolute remote path".into()); }
    let (parent, name) = path.rsplit_once('/').ok_or("remote path has no parent")?;
    Ok((if parent.is_empty() { "/" } else { parent }.into(), name.into()))
}
fn first_application_present(marker: &Value, package: &str) -> Option<Value> {
    if marker["pkg"] != package || marker["layer_loaded"] != true { return None; }
    marker["instances"].as_array()?.iter().find(|i|
        i["application"] == true && i["id"].as_u64().is_some_and(|n| n > 0) &&
        i["presented"].as_u64().is_some_and(|n| n > 0)).cloned()
}

/// Returns `Some(frames)` once `knobs_layer_out.json` proves the target package's
/// Vulkan layer is loaded and has actually rendered/presented at least one frame.
/// Multi-Activity apps (e.g. LaunchActivity HWUI -> GameActivity) initially emit
/// `frames=0`; callers must wait until this returns `Some(_)` before clearing
/// `debug.vulkan.layers`.
pub(crate) fn marker_rendered_frames(marker: &Value, package: &str) -> Option<u64> {
    if marker["layer_loaded"] != true || marker["pkg"].as_str() != Some(package) {
        return None;
    }
    let frames = marker["readonly_stats"]["frames"]
        .as_u64()
        .or_else(|| marker["frames"].as_u64())
        .unwrap_or(0);
    if frames > 0 {
        return Some(frames);
    }
    let presented = marker["instances"]
        .as_array()
        .and_then(|arr| arr.iter().filter_map(|i| i["presented"].as_u64()).max())
        .unwrap_or(0);
    (presented > 0).then_some(presented)
}

pub(crate) fn normalize_knob_name(raw: &str) -> Result<String, String> {
    normalize_knob_name_for(raw, false)
}

pub(crate) fn normalize_knob_name_for(raw: &str, is_hdc: bool) -> Result<String, String> {
    let suffix = raw
        .strip_prefix("debug.graphic.knobs.")
        .or_else(|| raw.strip_prefix("debug.knobs."))
        .unwrap_or(raw);
    if suffix.is_empty()
        || suffix.len() > 64
        || !suffix.as_bytes()[0].is_ascii_alphanumeric()
        || !suffix.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
        || suffix.contains("..")
        || suffix.ends_with('.')
    {
        return Err(format!("invalid knob name {raw:?}"));
    }
    let prefix = if is_hdc { "debug.graphic.knobs." } else { "debug.knobs." };
    let full = format!("{prefix}{suffix}");
    if matches!(suffix, "target" | "gles_target") {
        return Err(format!("{full} is managed by --package"));
    }
    Ok(full)
}

pub(crate) fn validate_knob_value(value: &str) -> Result<(), String> {
    if value.len() > graylayer::PROP_VALUE_MAX {
        return Err(format!(
            "knob value exceeds Android property limit ({} > {})",
            value.len(),
            graylayer::PROP_VALUE_MAX
        ));
    }
    if value.contains(['\n', '\r', '\0']) {
        return Err("knob value contains control characters".into());
    }
    Ok(())
}

fn ohos_host_files_dir(package: &str) -> String {
    format!("/data/app/el2/100/base/{package}/haps/entry/files")
}

fn replay_dir_prop_value(host_dir: &str, package: &str, is_hdc: bool) -> String {
    if !is_hdc {
        return host_dir.to_owned();
    }
    let host_prefix = ohos_host_files_dir(package);
    if let Some(rel) = host_dir.strip_prefix(&host_prefix) {
        format!("/data/storage/el2/base/haps/entry/files{rel}")
    } else {
        host_dir.to_owned()
    }
}

pub(crate) fn valid_managed_replay_dir(package: &str, dir: &str) -> bool {
    valid_managed_replay_dir_for(package, dir, false)
}

pub(crate) fn valid_managed_replay_dir_for(package: &str, dir: &str, is_hdc: bool) -> bool {
    if !graylayer::valid_package(package) {
        return false;
    }
    if replay_dir_prop_value(dir, package, is_hdc).len() > graylayer::PROP_VALUE_MAX {
        return false;
    }
    let prefix = if is_hdc {
        format!("{}/", ohos_host_files_dir(package))
    } else {
        format!("/data/data/{package}/files/")
    };
    let Some(name) = dir.strip_prefix(&prefix) else {
        return false;
    };
    if name == "pfr" {
        return true;
    }
    name.strip_prefix("pfr_").is_some_and(|tag| {
        !tag.is_empty()
            && tag.len() <= 32
            && tag.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    })
}

fn managed_replay_dir(package: &str, token: &str) -> Result<String, String> {
    managed_replay_dir_for(package, token, false)
}

fn managed_replay_dir_for(package: &str, token: &str, is_hdc: bool) -> Result<String, String> {
    let base = if is_hdc {
        ohos_host_files_dir(package)
    } else {
        format!("/data/data/{package}/files")
    };
    let tag: String = token
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .take(8)
        .collect();
    let candidate = if tag.is_empty() {
        format!("{base}/pfr")
    } else {
        format!("{base}/pfr_{tag}")
    };
    if replay_dir_prop_value(&candidate, package, is_hdc).len() <= graylayer::PROP_VALUE_MAX {
        return Ok(candidate);
    }
    let fallback = format!("{base}/pfr");
    if replay_dir_prop_value(&fallback, package, is_hdc).len() <= graylayer::PROP_VALUE_MAX {
        return Ok(fallback);
    }
    Err("target package name is too long for managed replay directory property".into())
}

fn session_api(state: &Value) -> Result<LayerApi, String> {
    match state.get("api") {
        None | Some(Value::Null) => Ok(LayerApi::Vulkan),
        Some(v) => match v.as_str() {
            Some("vulkan") => Ok(LayerApi::Vulkan),
            Some("gles") => Ok(LayerApi::Gles),
            _ => Err("invalid gray session api".into()),
        },
    }
}

fn output_paths(package: &str) -> Vec<String> {
    output_paths_for(package, LayerApi::Vulkan)
}

fn gles_audit_tag_paths(package: &str, tag: u32) -> [String; 3] {
    [
        format!("/storage/emulated/0/Android/data/{package}/files/gles_audit_{tag}.json"),
        format!("/data/data/{package}/gles_audit_{tag}.json"),
        format!("/data/local/tmp/gles_audit_{tag}.json"),
    ]
}

fn gles_audit_tag_paths_for_target(package: &str, tag: u32, is_hdc: bool) -> Vec<String> {
    if is_hdc {
        return vec![
            format!("{}/gles_audit_{tag}.json", ohos_host_files_dir(package)),
            format!("/data/local/tmp/gles_audit_{tag}.json"),
        ];
    }
    gles_audit_tag_paths(package, tag).to_vec()
}

fn output_paths_for(package: &str, api: LayerApi) -> Vec<String> {
    api.output_stems().iter().flat_map(|name| [
        format!("/storage/emulated/0/Android/data/{package}/files/{name}.json"),
        format!("/data/data/{package}/{name}.json"),
        format!("/data/local/tmp/{name}.{package}.json"),
    ]).collect()
}

fn output_paths_for_target(package: &str, api: LayerApi, is_hdc: bool) -> Vec<String> {
    if is_hdc {
        let files_dir = ohos_host_files_dir(package);
        return api.output_stems().iter().flat_map(|name| [
            format!("{files_dir}/{name}.json"),
            format!("/data/local/tmp/{name}.{package}.json"),
        ]).collect();
    }
    output_paths_for(package, api)
}
/// Dedicated bounded read limit for `{session}/session.json` shared between
/// `gray_control::descriptor` and GLES audit tag admission budgeting.
pub(crate) const CONTROL_SESSION_JSON_LIMIT: usize = 256 * 1024;
const GLES_AUDIT_TAG_LIMIT: usize = 32;
/// Reserve headroom below `CONTROL_SESSION_JSON_LIMIT` for non-file recovery/stage
/// fields while `gles_audit_tag_fits` explicitly projects worst-case archive paths
/// for every tracked file entry.
const GLES_AUDIT_STATE_BUDGET: usize = CONTROL_SESSION_JSON_LIMIT - 32 * 1024;

fn gles_audit_tag_fits(state: &Value, session_dir: &Path, tag: u32, candidates: &[String]) -> Result<(), String> {
    let existing = state
        .get("gles_audit_tags")
        .and_then(Value::as_array)
        .map(Vec::len)
        .unwrap_or(0);
    if existing >= GLES_AUDIT_TAG_LIMIT {
        return Err(format!(
            "GLES audit tag limit ({GLES_AUDIT_TAG_LIMIT}) reached for session"
        ));
    }
    let token = state["token"].as_str().unwrap_or("");
    let mut simulated = state.clone();
    if simulated.get("gles_audit_tags").and_then(Value::as_array).is_none() {
        simulated["gles_audit_tags"] = json!([]);
    }
    simulated["gles_audit_tags"].as_array_mut().unwrap().push(json!(tag));
    let files = simulated["files"].as_array_mut().ok_or("missing gray session files")?;
    for path in candidates {
        let (parent, name) = split_path(path)?;
        let backup = format!("{parent}/.phonefarm-gray-{token}-{name}.bak");
        files.push(json!({
            "path": path,
            "backup": backup,
            "original_present": true,
            "acquired": true,
            "backup_done": true,
            "restored": true,
            "archive": null,
        }));
    }
    // Account for worst-case absolute archive paths that stop()/recover() may write
    // into every tracked file entry (matches `archive()` filename pattern).
    for (idx, entry) in files.iter_mut().enumerate() {
        if let Some(obj) = entry.as_object_mut() {
            if obj.get("archive").is_none_or(Value::is_null) {
                let archive_path = session_dir.join(format!(
                    "output-g999999-{idx}-9999999-99999999999999999999.raw"
                ));
                obj.insert("archive".into(), json!(archive_path));
            }
            obj.insert("original_present".into(), json!(true));
            obj.insert("acquired".into(), json!(true));
            obj.insert("backup_done".into(), json!(true));
            obj.insert("restored".into(), json!(true));
        }
    }
    let projected = serde_json::to_vec_pretty(&simulated).map_err(|e| e.to_string())?.len();
    if projected > GLES_AUDIT_STATE_BUDGET {
        return Err(format!(
            "GLES audit session state budget exceeded ({projected} > {GLES_AUDIT_STATE_BUDGET} bytes; read limit {CONTROL_SESSION_JSON_LIMIT})"
        ));
    }
    Ok(())
}

fn valid_label(value: &str) -> bool {
    !value.is_empty() && value.len() <= 128 && value.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
}
fn valid_marker(name: &str) -> bool {
    valid_marker_for_api(name, LayerApi::Vulkan)
}
fn valid_marker_for_api(name: &str, api: LayerApi) -> bool {
    let reserved = match api {
        LayerApi::Vulkan => matches!(name, "knobs_layer_out.json" | "knobs_frameaudit.json"),
        LayerApi::Gles => matches!(name, "gles_layer_out.json" | "gles_audit.json"),
    };
    valid_label(name) && name.as_bytes().first().is_some_and(|b| b.is_ascii_alphanumeric() || *b == b'_') && !reserved
}
fn launch_marker_path(package: &str, marker: &str) -> String {
    format!("/storage/emulated/0/Android/data/{package}/files/{marker}")
}
fn session_output_paths(state: &Value) -> Result<Vec<String>, String> {
    let package = state["package"].as_str().ok_or("missing gray package")?;
    let api = session_api(state)?;
    let is_hdc = state["serial"].as_str().is_some_and(crate::device::is_hdc_serial);
    let mut paths = output_paths_for_target(package, api, is_hdc);
    if let Some(marker) = state["launch_marker"].as_str() {
        if !valid_marker_for_api(marker, api) { return Err("invalid gray launch marker filename".into()); }
        paths.push(launch_marker_path(package, marker));
    }
    if completion_owner(state)? == REFBENCH_OWNER {
        paths.extend(["refbench_out.json", "refbench_started"].map(|name| launch_marker_path(package, name)));
    }
    if api == LayerApi::Gles {
        if let Some(tags) = state.get("gles_audit_tags") {
            let arr = tags.as_array().ok_or("invalid gles_audit_tags")?;
            for item in arr {
                let tag = item.as_u64().and_then(|v| u32::try_from(v).ok()).ok_or("invalid gles_audit_tags entry")?;
                paths.extend(gles_audit_tag_paths_for_target(package, tag, is_hdc));
            }
        }
    }
    Ok(paths)
}
fn completion_owner(state: &Value) -> Result<&str, String> {
    match state["schema"].as_str() {
        Some(LEGACY_SCHEMA) if state.get("completion_owner").is_none() || state["completion_owner"] == "standalone" => Ok("standalone"),
        Some(SCHEMA) => match state["completion_owner"].as_str() {
            Some(owner @ ("standalone" | EVAL_OWNER | SCRIPT_OWNER | LOADOP_OWNER | CONTROL_OWNER | REFBENCH_OWNER)) => Ok(owner),
            _ => Err("gray session has no recognized completion owner".into()),
        },
        Some(CONTROL_RESOURCE_SCHEMA) if state["completion_owner"] == CONTROL_OWNER
            && control_parent_schema(&state["control_resources"]).is_ok() => Ok(CONTROL_OWNER),
        _ => Err("unsupported gray session schema or completion owner".into()),
    }
}
/// Validates the base's durable binding, rather than inferring capabilities from
/// the currently installed binary. C2A parents remain idle-only on recovery.
pub(crate) fn control_parent_schema(binding:&Value)->Result<&'static str,String> {
    for schema in [LEGACY_CONTROL_PARENT_SCHEMA,INPUT_CONTROL_PARENT_SCHEMA,CONTROL_PARENT_SCHEMA] {
        if *binding==json!({"path":"eval-session.json","schema":schema}) {return Ok(schema);}
    }
    Err("unrecognized control resource parent binding".into())
}
pub(crate) fn control_parent_supports_input(schema:&str)->bool {
    matches!(schema,INPUT_CONTROL_PARENT_SCHEMA|CONTROL_PARENT_SCHEMA)
}
fn require_owner(state: &Value, expected: &str) -> Result<(), String> {
    let owner = completion_owner(state)?;
    if owner != expected { return Err(format!("gray session belongs to {owner}; use its dedicated recovery entry point")); }
    Ok(())
}
fn require_parent(state: &Value) -> Result<(), String> {
    if completion_owner(state)? == CONTROL_OWNER && state["schema"] != CONTROL_RESOURCE_SCHEMA {
        return Err("legacy control session has no resource parent".into());
    }
    parent_recovery_contract(completion_owner(state)?).map(|_| ())
}
fn require_local_completion(state:&Value,owner:&str)->Result<(),String> {
    require_owner(state,owner)?;
    if state["schema"]==CONTROL_RESOURCE_SCHEMA {return Err("control session requires its bound resource parent before completion".into());}
    Ok(())
}
pub(crate) fn parent_recovery_contract(owner: &str) -> Result<(&'static str, &'static str), String> {
    match owner {
        EVAL_OWNER => Ok(("phonefarm/gray-eval-launch-recovery@1", EVAL_SCOPE)),
        SCRIPT_OWNER => Ok(("phonefarm/gray-eval-script-recovery@1", "gray_eval_script_owned_resources")),
        LOADOP_OWNER => Ok(("phonefarm/gray-ab-loadop-recovery@1", "gray_ab_loadop_owned_resources")),
        CONTROL_OWNER => Ok(("phonefarm/gray-control-resources-recovery@1", "gray_control_owned_resources_installation_properties_target_stopped")),
        _ => Err("gray session is not owned by an eval parent".into()),
    }
}
fn read_local_report(path: &Path, dir: &Path) -> Result<Value, String> {
    if path.parent() != Some(dir) { return Err("recovery report must be directly within the session directory".into()); }
    let metadata = fs::symlink_metadata(path).map_err(|e| e.to_string())?;
    if !metadata.is_file() { return Err("recovery report is not a regular file".into()); }
    serde_json::from_slice(&bounded(path, 1024 * 1024)?).map_err(|e| format!("invalid recovery report: {e}"))
}
fn local_recovery_contract(owner: &str) -> (&'static str, &'static str) {
    match owner {
        CONTROL_OWNER => ("phonefarm/gray-control-recovery@1", CONTROL_SCOPE),
        REFBENCH_OWNER => ("phonefarm/gray-refbench-loadop-recovery@1", REFBENCH_SCOPE),
        _ => ("phonefarm/gray-capture-recovery@1", SCOPE),
    }
}
fn refbench_next_arm(state: &Value, arm: RefbenchArm) -> Result<(), String> {
    let index = arm.index();
    let ordered = if index == 0 {
        state["stage"] == "prepared" && state["round_label"].is_null() && state["generation"] == 0
    } else {
        state["stage"] == "active" && state["generation"] == index - 1
            && state["round_label"] == RefbenchArm::ALL[index as usize - 1].label()
            && state["files"].as_array().is_some_and(|files| !files.is_empty()
                && files.iter().all(|file| file["acquired"] == true && file["restored"] == false))
    };
    if ordered { Ok(()) } else { Err("refbench arms must run once in A/B/C/D order; partial attempts only support recovery".into()) }
}
fn report_matches(report: &Value, state: &Value, dir: &Path) -> bool {
    ["serial", "token", "evidence_origin"].iter().all(|key| report[*key] == state[*key])
        && report["session"].as_str().is_some_and(|path| Path::new(path) == dir)
        && report["game_state_restored"] == false
}
fn pending_clear(state: &Value) -> Result<(), String> {
    if state["transport_uncertain"] != false || state.get("write_pending") != Some(&Value::Null) {
        Err("gray capture has an unresolved command/write; independent reconciliation is required before further device operations".into())
    } else { Ok(()) }
}

fn valid_session_directory(dir: &Path, owner: &str, token: &str) -> bool {
    let Some(name) = dir.file_name().and_then(|s| s.to_str()) else { return false; };
    if owner != CONTROL_OWNER { return name == format!("gray-{token}"); }
    name.strip_prefix("gray-session-").and_then(|s| s.split_once('-')).is_some_and(|(pid, nanos)| {
        !pid.is_empty() && !nanos.is_empty() && pid.bytes().all(|b| b.is_ascii_digit())
            && nanos.bytes().all(|b| b.is_ascii_digit())
    })
}

// Sessions saved before debug.knobs.target joined LAYER_PROPERTIES never set it; it had no other writer.
fn with_target_original(state: &mut Value) {
    if session_api(state).unwrap_or(LayerApi::Vulkan) == LayerApi::Vulkan {
        if let Some(properties) = state.get_mut("properties").and_then(Value::as_object_mut).filter(|m| !m.is_empty()) {
            properties.entry(graylayer::TARGET_PROP).or_insert_with(|| json!(""));
        }
    }
}

fn control_properties(mode: &str) -> Result<[&'static str; 13], String> {
    if !matches!(mode, "probe" | "target" | "passdump" | "loadop" | "frameaudit" | "frameaudit-ts" | "replay") {
        return Err(format!("unsupported gray control mode: {mode}"));
    }
    Ok(LAYER_PROPERTIES.map(|property| match property {
        "debug.vulkan.layers" => LAYER_NAME,
        "debug.knobs.loadop" if mode == "loadop" => "1",
        "debug.knobs.passdump" if matches!(mode, "passdump" | "frameaudit" | "frameaudit-ts") => "1",
        "debug.knobs.frameaudit" if matches!(mode, "frameaudit" | "frameaudit-ts") => "1",
        "debug.knobs.frameaudit_ts" if mode == "frameaudit-ts" => "1",
        _ => "0",
    }))
}

fn control_properties_for_target(api: LayerApi, mode: &str, is_hdc: bool) -> Result<Vec<&'static str>, String> {
    if !is_hdc {
        return control_properties_for(api, mode);
    }
    if api != LayerApi::Gles {
        return Err("OpenHarmony (hdc) gray-layer session currently supports --api gles only".into());
    }
    if !matches!(mode, "probe" | "frameaudit" | "replay") {
        return Err(format!("unsupported GLES gray control mode: {mode}; expected probe, frameaudit, or replay"));
    }
    Ok(graylayer::OHOS_GLES_LAYER_PROPERTIES
        .iter()
        .map(|&property| match property {
            graylayer::OHOS_GLES_LAYER_PROP => graylayer::OHOS_GLES_LAYER_VALUE,
            "debug.graphic.knobs.gles_audit" if mode == "frameaudit" => "1",
            "debug.graphic.knobs.gles_replay" if mode == "replay" => "1",
            _ => "",
        })
        .collect())
}

fn control_properties_for(api: LayerApi, mode: &str) -> Result<Vec<&'static str>, String> {
    match api {
        LayerApi::Vulkan => Ok(control_properties(mode)?.to_vec()),
        LayerApi::Gles => {
            if !matches!(mode, "probe" | "frameaudit" | "replay") {
                return Err(format!("unsupported GLES gray control mode: {mode}; expected probe, frameaudit, or replay"));
            }
            Ok(api
                .layer_properties()
                .iter()
                .map(|&property| match property {
                    "debug.gles.layers" => api.global_value(),
                    "debug.knobs.gles_audit" if mode == "frameaudit" => "1",
                    "debug.knobs.gles_replay" if mode == "replay" => "1",
                    _ => "",
                })
                .collect())
        }
    }
}

/// The display rotation `dumpsys input` reports: its touch mappers' `SurfaceOrientation: N`, or where there is none
/// (Android 16 on HONOR and REDMAGIC prints none) the built-in display's viewport, `Viewport INTERNAL: displayId=0, …, orientation=N, …`.
/// Other displays' viewports do not count.
pub(crate) fn rotation_from_input(text: &str) -> Result<u32, String> {
    fn agreed<'a>(values: impl Iterator<Item = &'a str>, what: &str) -> Result<Option<u32>, String> {
        let mut orientation = None;
        for value in values {
            let rotation = value.trim().parse::<u32>().ok().filter(|n| *n <= 3)
                .ok_or(format!("invalid {what} from dumpsys input"))?;
            if orientation.is_some_and(|prior| prior != rotation) {
                return Err("conflicting display orientations from dumpsys input".into());
            }
            orientation = Some(rotation);
        }
        Ok(orientation)
    }
    let lines = || text.lines().map(str::trim);
    let surface = agreed(lines().filter_map(|line| line.strip_prefix("SurfaceOrientation:")), "SurfaceOrientation")?;
    let viewport = || lines().filter_map(|line| line.strip_prefix("Viewport INTERNAL:")).filter_map(|fields| {
        let field = |name: &str| fields.split(',').map(str::trim).find_map(|f| f.strip_prefix(name));
        (field("displayId=") == Some("0")).then(|| field("orientation=").unwrap_or(""))
    });
    surface.map_or_else(|| agreed(viewport(), "built-in display viewport orientation"), |rotation| Ok(Some(rotation)))?
        .ok_or("display rotation unavailable in dumpsys input".into())
}

fn target_in_process_list(text: &str, package: &str) -> Result<bool, String> {
    let mut names = text.lines().map(str::trim).filter(|s| !s.is_empty());
    if names.next() != Some("NAME") { return Err("unrecognized ps NAME output; target liveness unknown".into()); }
    Ok(names.any(|name| name == package || name.starts_with(&format!("{package}:"))))
}

pub(crate) fn parse_wm_size(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    let (w_str, h_str) = trimmed.split_once('x').or_else(|| trimmed.split_once('X'))
        .ok_or_else(|| format!("invalid --wm-size {raw:?}: expected <W>x<H>"))?;
    if !w_str.bytes().all(|b| b.is_ascii_digit()) || !h_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err(format!("invalid --wm-size {raw:?}: width and height must be positive integers"));
    }
    let w: u32 = w_str.parse().map_err(|_| format!("invalid --wm-size width in {raw:?}"))?;
    let h: u32 = h_str.parse().map_err(|_| format!("invalid --wm-size height in {raw:?}"))?;
    if !(320..=8192).contains(&w) || !(320..=8192).contains(&h) {
        return Err(format!("--wm-size {raw:?} out of supported range 320..=8192"));
    }
    Ok(format!("{w}x{h}"))
}

pub(crate) fn validate_wm_density(dpi: u32) -> Result<u32, String> {
    if !(120..=1200).contains(&dpi) {
        return Err(format!("--wm-density {dpi} out of supported range 120..=1200"));
    }
    Ok(dpi)
}

pub(crate) fn parse_wm_density(raw: &str) -> Result<u32, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || !trimmed.bytes().all(|b| b.is_ascii_digit()) {
        return Err(format!("invalid --wm-density {raw:?}: expected positive integer DPI"));
    }
    let dpi: u32 = trimmed.parse().map_err(|_| format!("invalid --wm-density {raw:?}"))?;
    validate_wm_density(dpi)
}

pub(crate) fn parse_wm_size_readback(text: &str) -> Result<(String, Option<String>), String> {
    let mut physical = None;
    let mut over = None;
    for line in text.lines().map(str::trim) {
        if let Some(rest) = line.strip_prefix("Physical size:") {
            physical = Some(parse_wm_size(rest.trim())?);
        } else if let Some(rest) = line.strip_prefix("Override size:") {
            over = Some(parse_wm_size(rest.trim())?);
        }
    }
    let phys = physical.ok_or_else(|| format!("unrecognized wm size output: {text:?}"))?;
    Ok((phys, over))
}

pub(crate) fn parse_wm_density_readback(text: &str) -> Result<(u32, Option<u32>), String> {
    let mut physical = None;
    let mut over = None;
    for line in text.lines().map(str::trim) {
        if let Some(rest) = line.strip_prefix("Physical density:") {
            physical = Some(parse_wm_density(rest.trim())?);
        } else if let Some(rest) = line.strip_prefix("Override density:") {
            over = Some(parse_wm_density(rest.trim())?);
        }
    }
    let phys = physical.ok_or_else(|| format!("unrecognized wm density output: {text:?}"))?;
    Ok((phys, over))
}

fn storeop_rule(rule: &str) -> Result<String, String> {
    let rule = rule.trim();
    if matches!(rule, "0" | "ds") { return Ok(rule.into()); }
    let items = rule.split(',').map(|item| {
        let (signature, attachment) = item.split_once(':').ok_or("storeop rule requires sig:attachment items, 0 or ds")?;
        let attachment = attachment.trim().parse::<u32>().map_err(|_| "invalid storeop attachment index")?;
        Ok((signature.to_owned(), attachment))
    }).collect::<Result<Vec<_>, &str>>()?;
    graylayer::storeop_spec(&items)
}

fn validate(state: &Value, dir: &Path, serial: &str) -> Result<(), String> {
    let owner = completion_owner(state)?;
    if let Some(value) = state.get("device_binding") {
        let binding = crate::device_registry::parse_binding(&value.to_string())?;
        if owner != CONTROL_OWNER || binding.serial != serial || state["lease_scope"] != "device" {
            return Err("invalid scoped control session identity".into());
        }
    } else if state.get("lease_scope").is_some() {
        return Err("lease scope requires its original device binding".into());
    }
    let token = state["token"].as_str().ok_or("missing gray session token")?;
    let package = state["package"].as_str().ok_or("missing gray session package")?;
    if state["serial"] != serial || !graylayer::valid_package(package)
        || token.is_empty() || !token.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        || !valid_session_directory(dir, owner, token)
        || (owner == CONTROL_OWNER && state["control_session_id"].as_str() != dir.file_name().and_then(|s| s.to_str()))
        || state["remote"] != format!("/data/local/tmp/phonefarm-gray-{token}")
        || !matches!(state["stage"].as_str(), Some("new" | "prepared" | "active"))
        || !matches!(state["evidence_origin"].as_str(), Some("device" | "synthetic"))
        || state.get("write_pending").is_none()
        || !state["transport_uncertain"].is_boolean()
        || ["staging_created", "installation_owned", "state_owned"].iter().any(|key| !state[*key].is_boolean()) {
        return Err("invalid or mismatched gray session identity".into());
    }
    if owner == REFBENCH_OWNER {
        if package != REFBENCH_PACKAGE || !state["base_recovery"].is_null()
            || (state["round_label"].is_null() && state["generation"] != 0)
            || (!state["round_label"].is_null() && !RefbenchArm::ALL.iter().any(|arm|
                state["round_label"] == arm.label() && state["generation"] == arm.index())) {
            return Err("invalid refbench package or arm sequence".into());
        }
    }
    if state["schema"] == SCHEMA || state["schema"] == CONTROL_RESOURCE_SCHEMA {
        let api = session_api(state)?;
        if state.get("launch_marker").is_none_or(|v| !v.is_null() && v.as_str().is_none_or(|s| !valid_marker_for_api(s, api)))
            || state["generation"].as_u64().is_none()
            || state.get("round_label").is_none_or(|v| !v.is_null() && v.as_str().is_none_or(|s| !valid_label(s)))
            || state.get("base_recovery").is_none_or(|v| !v.is_null() && v.as_str().is_none_or(|p| Path::new(p).parent() != Some(dir)))
            || (matches!(owner, "standalone" | CONTROL_OWNER) && (!state["launch_marker"].is_null() || state["generation"] != 0 || !state["round_label"].is_null() || (state["schema"] != CONTROL_RESOURCE_SCHEMA && !state["base_recovery"].is_null())))
            || (matches!(owner,SCRIPT_OWNER|LOADOP_OWNER|REFBENCH_OWNER) && !state["launch_marker"].is_null())
            || (state["stage"] != "active" && (state["generation"] != 0 || !state["round_label"].is_null())) {
            return Err("invalid gray session generation, marker or recovery evidence".into());
        }
    } else if !state["launch_marker"].is_null() {
        return Err("legacy gray sessions cannot own a launch marker".into());
    }
    if state["stage"] != "active" && ["staging_created", "installation_owned", "state_owned"].iter().any(|key| state[*key] == true) {
        return Err("nonactive gray session contains device mutations".into());
    }
    if let Some(disp) = state.get("display") {
        let Some(obj) = disp.as_object() else { return Err("invalid gray session display state".into()); };
        if !obj.get("size_applied").is_some_and(Value::is_boolean)
            || !obj.get("density_applied").is_some_and(Value::is_boolean)
            || !obj.get("restored").is_some_and(Value::is_boolean) {
            return Err("invalid gray session display flags".into());
        }
        if let Some(sz) = disp["requested_size"].as_str() { parse_wm_size(sz)?; }
        else if !disp["requested_size"].is_null() { return Err("invalid gray session requested_size".into()); }
        if let Some(dpi) = disp["requested_density"].as_u64() { validate_wm_density(dpi as u32)?; }
        else if !disp["requested_density"].is_null() { return Err("invalid gray session requested_density".into()); }
        if state["stage"] != "active" && (disp["size_applied"] == true || disp["density_applied"] == true) {
            return Err("nonactive gray session contains display override mutations".into());
        }
    }
    let is_hdc = crate::device::is_hdc_serial(serial);
    if let Some(dir) = state.get("replay_dir") {
        if dir.as_str().is_none_or(|s| !valid_managed_replay_dir_for(package, s, is_hdc)) {
            return Err("invalid gray session managed replay directory".into());
        }
    }
    let api = session_api(state)?;
    if let Some(tags) = state.get("gles_audit_tags") {
        let Some(arr) = tags.as_array() else {
            return Err("invalid gles_audit_tags".into());
        };
        if api != LayerApi::Gles || arr.len() > GLES_AUDIT_TAG_LIMIT {
            return Err("invalid gles_audit_tags for session API".into());
        }
        let mut seen = std::collections::HashSet::new();
        for item in arr {
            let Some(tag) = item.as_u64().and_then(|v| u32::try_from(v).ok()) else {
                return Err("invalid gles_audit_tags entry".into());
            };
            if !seen.insert(tag) {
                return Err("duplicate gles_audit_tags entry".into());
            }
        }
    }
    let api_props = session_layer_properties(api, is_hdc);
    if let Some(extra) = state.get("extra_properties") {
        let Some(obj) = extra.as_object() else {
            return Err("invalid gray session extra properties".into());
        };
        for (prop, val) in obj {
            let normalized = normalize_knob_name_for(prop, is_hdc)?;
            if normalized != *prop || api_props.contains(&prop.as_str()) {
                return Err("invalid gray session extra property name".into());
            }
            let Some(s) = val.as_str() else {
                return Err("invalid gray session extra property value".into());
            };
            validate_knob_value(s)?;
        }
    }
    if state["stage"] == "new" && (!state["boot_id"].is_null() || !state["native_dir"].is_null()
        || state["files"].as_array().is_none_or(|files| !files.is_empty())
        || state["properties"].as_object().is_none_or(|properties| !properties.is_empty())) {
        return Err("unprepared gray session contains partial baseline state".into());
    }
    if state["stage"] != "new" {
        if state["boot_id"].as_str().is_none_or(|s| s.is_empty() || !s.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-'))
            || state["native_dir"].as_str().is_none_or(|s| !graylayer::valid_install_dir(s))
            || state["properties"].as_object().is_none_or(|m| m.len() != api_props.len())
            || api_props.iter().any(|p| state["properties"][*p].as_str().is_none_or(|s| s.len() > graylayer::PROP_VALUE_MAX || s.contains(['\n', '\r', '\0'])))
            || state["properties"][session_global_prop(api, is_hdc)] != ""
            || (is_hdc && api == LayerApi::Gles && state["properties"][graylayer::OHOS_GLES_HAP_PROP] != "") {
            return Err("invalid gray session original values".into());
        }
        let files = state["files"].as_array().ok_or("missing gray session files")?;
        let paths = session_output_paths(state)?;
        if files.len() != paths.len() { return Err("invalid gray session file inventory".into()); }
        for (file, path) in files.iter().zip(paths) {
            let (parent, name) = split_path(&path)?;
            if file["path"] != path || file["backup"] != format!("{parent}/.phonefarm-gray-{token}-{name}.bak")
                || ["original_present", "acquired", "backup_done", "restored"].iter().any(|key| !file[*key].is_boolean())
                || (file["backup_done"] == true && (file["acquired"] != true || file["original_present"] != true))
                || (file["restored"] == true && file["acquired"] != true)
                || (file["acquired"] == true && file["original_present"] == true && file["backup_done"] != true)
                || (state["stage"] == "prepared" && (file["acquired"] == true || file["backup_done"] == true || file["restored"] == true)) {
                return Err("invalid gray session file ownership".into());
            }
            if !file["archive"].is_null() && file["archive"].as_str().is_none_or(|p| Path::new(p).parent() != Some(dir)) {
                return Err("invalid gray session output archive".into());
            }
        }
    }
    Ok(())
}

// Intent extras are argv, never a shell fragment. Quotes/backslashes only group
// literal values; substitutions and shell operators have no execution meaning.
fn intent_extras(text: &str) -> Result<Vec<String>, String> {
    let mut words = Vec::new(); let mut word = String::new();
    let mut quote = None; let mut escape = false; let mut started = false;
    for ch in text.chars() {
        if ch == '\0' || ch == '\n' || ch == '\r' { return Err("control character in intent extras".into()); }
        if escape { word.push(ch); escape = false; started = true; continue; }
        if ch == '\\' && quote != Some('\'') { escape = true; started = true; continue; }
        if quote == Some(ch) { quote = None; continue; }
        if quote.is_none() && matches!(ch, '\'' | '"') { quote = Some(ch); started = true; continue; }
        if quote.is_none() && ch.is_whitespace() {
            if started { words.push(std::mem::take(&mut word)); started = false; }
        } else { word.push(ch); started = true; }
    }
    if quote.is_some() || escape { return Err("unfinished quoting in intent extras".into()); }
    if started { words.push(word); }
    let mut cursor = 0;
    while cursor < words.len() {
        let flag = words[cursor].as_str();
        let count = match flag { "--esn" => 2, "--es" | "--ez" | "--ei" | "--el" | "--ef" | "--eu" | "--ecn" => 3,
            _ => return Err(format!("unsupported intent extra {flag}; use typed scalar --es/--ez/--ei/--el/--ef/--eu/--ecn/--esn")) };
        if cursor + count > words.len() || words[cursor + 1].is_empty() { return Err("incomplete intent extra".into()); }
        if count == 3 {
            let value = &words[cursor + 2];
            let valid = match flag { "--ez" => matches!(value.as_str(), "true" | "false"), "--ei" => value.parse::<i32>().is_ok(),
                "--el" => value.parse::<i64>().is_ok(), "--ef" => value.parse::<f32>().is_ok_and(f32::is_finite), _ => true };
            if !valid { return Err(format!("invalid value for intent extra {flag}")); }
        }
        cursor += count;
    }
    Ok(words)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn application_readiness_requires_the_declared_instances_own_present() {
        let pkg = "com.example.fixture";
        let mut marker = json!({"layer_loaded":true,"pkg":pkg,"readonly_stats":{"frames":60},
            "instances":[{"id":1,"application":false,"presented":60}]});
        assert!(first_application_present(&marker, pkg).is_none());
        marker["instances"].as_array_mut().unwrap().push(json!({"id":2,"application":true,"presented":0}));
        assert!(first_application_present(&marker, pkg).is_none());
        marker["instances"][1]["presented"] = json!(1);
        assert_eq!(first_application_present(&marker, pkg).unwrap()["id"], 2);
        assert!(first_application_present(&marker, "com.other.fixture").is_none());
    }

    /// Finite on-device check for our refbench fixture, using the same scoped
    /// resource owner, first-presentation decision and restoration as control.
    #[test]
    #[ignore = "requires an installed refbench and a physical-device lease"]
    fn refbench_first_presentation_on_device() -> Result<(), String> {
        let required = |key| std::env::var(key).map_err(|_| format!("missing {key}"));
        let serial = required("REFBENCH_SERIAL")?;
        let package = required("REFBENCH_TEST_PACKAGE")?;
        if !matches!(package.as_str(), REFBENCH_PACKAGE | "io.github.hgamey.refbench.presenttest") {
            return Err("this test requires the refbench fixture".into());
        }
        let layer = required("REFBENCH_TEST_LAYER")?;
        let out = PathBuf::from(required("PF_JOB_OUT")?);
        let lease = Lease::target(Some(&serial), "refbench-present-test")?;
        let base = Session::new_control(lease, &out, &package, "device")?;
        let parent = crate::gray_eval_session::Parent::new_control(base, "observe")?;
        let base = &parent.base;
        let result = (|| -> Result<Value, String> {
            base.prepare()?;
            if !base.declares_renderer()? { return Err("refbench renderer is undeclared".into()); }
            base.install_control(Some(&layer), "probe")?;
            base.wait_for_renderer(Instant::now() + Duration::from_secs(80), || false)
        })();
        let recovery = parent.finish(result.as_ref().err().map(String::as_str))?;
        let evidence = json!({"package":package,"instance":result.as_ref().ok(),
            "error":result.as_ref().err(),"recovery_status":recovery["status"]});
        new_file(&out.join("refbench-presentation.json"), &serde_json::to_vec_pretty(&evidence).unwrap())?;
        if recovery["status"] != "reported_complete" { return Err(format!("refbench recovery: {recovery}")); }
        result.map(|_| ())
    }

    #[test]
    fn intent_extras_are_literal_typed_arguments() {
        let words = intent_extras("--es scene 'city static' --es literal '$(id);x' --ei count 3 --es empty \"\"").unwrap();
        assert_eq!(words, ["--es", "scene", "city static", "--es", "literal", "$(id);x", "--ei", "count", "3", "--es", "empty", ""]);
        for bad in ["--es x 'unterminated", "--ei n nope", "--ez flag yes", "-n other/Activity", "--es only-key"] {
            assert!(intent_extras(bad).is_err());
        }
    }
    #[test]
    fn pending_write_or_uncertain_transport_is_not_a_recoverable_readback_failure() {
        assert!(pending_clear(&json!({"write_pending":null,"transport_uncertain":false})).is_ok());
        assert!(pending_clear(&json!({"write_pending":{"operation":"setprop"},"transport_uncertain":false})).is_err());
        assert!(pending_clear(&json!({"write_pending":null,"transport_uncertain":true})).is_err());
        assert!(pending_clear(&json!({})).is_err());
    }
    #[test]
    fn storeop_rule_validates_before_install_and_normalizes_with_shared_spec() {
        for rule in ["0", "ds"] { assert_eq!(storeop_rule(rule).unwrap(), rule); }
        assert_eq!(storeop_rule("DEADBEEF:1,12345678:0,deadbeef:1").unwrap(), "12345678:0,deadbeef:1");
        for rule in ["", "1234567:0", "deadbeef:32", "deadbeef:0;id", "deadbeef:0,", "ds:0"] {
            assert!(storeop_rule(rule).is_err(), "accepted {rule:?}");
        }
    }
    #[test]
    fn target_liveness_is_exact_and_malformed_output_is_unknown() {
        assert!(target_in_process_list("NAME\ncom.example.fixture:worker\n", "com.example.fixture").unwrap());
        assert!(!target_in_process_list("NAME\ncom.example.fixture2\n", "com.example.fixture").unwrap());
        assert!(target_in_process_list("", "com.example.fixture").is_err());
    }
    #[test]
    fn refbench_arm_order_refuses_replay_and_skips() {
        let mut state = json!({"stage":"prepared","generation":0,"round_label":null,
            "files":[{"acquired":true,"restored":false}]});
        assert!(refbench_next_arm(&state, RefbenchArm::BaselineOff).is_ok());
        state["stage"] = json!("active");
        // Activation without a completed launch-intent save cannot be replayed.
        assert!(refbench_next_arm(&state, RefbenchArm::BaselineOff).is_err());
        state["round_label"] = json!(RefbenchArm::BaselineOff.label());
        assert!(refbench_next_arm(&state, RefbenchArm::BaselineOn).is_ok());
        assert!(refbench_next_arm(&state, RefbenchArm::BaselineOff).is_err());
        assert!(refbench_next_arm(&state, RefbenchArm::RewriteOff).is_err());
        state["files"][0]["restored"] = json!(true);
        assert!(refbench_next_arm(&state, RefbenchArm::BaselineOn).is_err());
    }
    #[test]
    fn control_modes_do_not_inherit_capture_flags() {
        for (mode, enabled) in [
            ("probe", vec![]), ("target", vec![]),
            ("loadop", vec!["debug.knobs.loadop"]),
            ("passdump", vec!["debug.knobs.passdump"]),
            ("frameaudit", vec!["debug.knobs.passdump", "debug.knobs.frameaudit"]),
            ("frameaudit-ts", vec!["debug.knobs.passdump", "debug.knobs.frameaudit", "debug.knobs.frameaudit_ts"]),
        ] {
            let properties = control_properties(mode).unwrap();
            let actual: Vec<_> = LAYER_PROPERTIES.into_iter().zip(properties)
                .filter_map(|(key, value)| if key == "debug.vulkan.layers" {
                    assert_eq!(value, LAYER_NAME); None
                } else if value == "1" { Some(key) } else { assert_eq!(value, "0"); None }).collect();
            assert_eq!(actual, enabled, "{mode}");
        }
        for mode in ["copyprobe", "upop", "off", "unknown"] { assert!(control_properties(mode).is_err()); }
    }

    #[test]
    fn sessions_saved_before_the_target_property_resume_with_an_empty_original() {
        let mut saved = json!({"properties": {}});
        for property in LAYER_PROPERTIES.into_iter().filter(|p| *p != graylayer::TARGET_PROP) { saved["properties"][property] = json!("7"); }
        saved["properties"]["debug.vulkan.layers"] = json!("");
        with_target_original(&mut saved);
        let properties = saved["properties"].as_object().unwrap();
        assert_eq!(properties.len(), LAYER_PROPERTIES.len());
        assert_eq!(properties[graylayer::TARGET_PROP], "");
        let mut current = json!({"properties": {graylayer::TARGET_PROP: "com.example.previous"}});
        with_target_original(&mut current);
        assert_eq!(current["properties"][graylayer::TARGET_PROP], "com.example.previous");
        // An unprepared session must keep its empty baseline.
        let mut fresh = json!({"stage": "new", "properties": {}});
        with_target_original(&mut fresh);
        assert_eq!(fresh["properties"], json!({}));
    }

    #[test]
    fn without_surface_orientation_the_built_in_display_viewport_gives_the_rotation() {
        // Real Android 16 sections, display IDs blanked: HONOR's landscape touch screen, and REDMAGIC's portrait one
        // with the reader's own viewport list, the same display twice.
        let honor = include_str!("testdata/dumpsys_input_android16_honor.txt");
        let redmagic = include_str!("testdata/dumpsys_input_android16_redmagic.txt");
        assert!(!honor.contains("SurfaceOrientation") && !redmagic.contains("SurfaceOrientation"));
        assert_eq!(rotation_from_input(honor).unwrap(), 1);
        assert_eq!(rotation_from_input(redmagic).unwrap(), 0);
        let viewport = honor.lines().find(|line| line.trim().starts_with("Viewport INTERNAL:")).unwrap();
        let others = format!("{honor}\n{}\n{}\n", viewport.replace("displayId=0", "displayId=1").replace("orientation=1", "orientation=0"),
            viewport.replace("INTERNAL: displayId=0", "EXTERNAL: displayId=2").replace("orientation=1", "orientation=3"));
        assert_eq!(rotation_from_input(&others).unwrap(), 1, "only display 0 counts");
        for text in [honor.replace("orientation=1", "orientation=4"), honor.replace("orientation=1, ", ""),
            format!("{honor}\n{}\n", viewport.replace("orientation=1", "orientation=0")),
            honor.replace("displayId=0", "displayId=1")] {
            assert!(rotation_from_input(&text).is_err(), "accepted {:?}", text.lines().find(|l| l.contains("Viewport")));
        }
    }

    #[test]
    fn display_rotation_requires_unambiguous_actual_readback() {
        assert_eq!(rotation_from_input("Touch Input Mapper:\n  SurfaceOrientation: 3\n").unwrap(), 3);
        assert_eq!(rotation_from_input("SurfaceOrientation: 0\nSurfaceOrientation: 0\n").unwrap(), 0);
        for text in ["", "rotation=1", "SurfaceOrientation: 4", "SurfaceOrientation: unknown",
            "SurfaceOrientation: 0\nSurfaceOrientation: 1\n"] {
            assert!(rotation_from_input(text).is_err(), "accepted {text:?}");
        }
    }

    #[test]
    fn parent_completion_and_marker_ownership_are_explicit() {
        assert!(require_owner(&json!({"schema":LEGACY_SCHEMA}), "standalone").is_ok());
        assert!(completion_owner(&json!({"schema":LEGACY_SCHEMA,"completion_owner":EVAL_OWNER})).is_err());
        assert!(completion_owner(&json!({"schema":SCHEMA})).is_err());
        let parent = json!({"schema":SCHEMA,"completion_owner":EVAL_OWNER,"package":"com.example.fixture","launch_marker":"megacity_started"});
        assert!(require_owner(&parent, "standalone").is_err());
        assert!(require_owner(&parent, EVAL_OWNER).is_ok());
        let script=json!({"schema":SCHEMA,"completion_owner":SCRIPT_OWNER,"package":"com.example.fixture","launch_marker":null});
        assert!(require_parent(&script).is_ok());
        assert!(require_owner(&script,"standalone").is_err());
        assert!(require_owner(&script,EVAL_OWNER).is_err());
        assert_eq!(parent_recovery_contract(SCRIPT_OWNER).unwrap(),("phonefarm/gray-eval-script-recovery@1","gray_eval_script_owned_resources"));
        assert_ne!(parent_recovery_contract(SCRIPT_OWNER).unwrap(),parent_recovery_contract(EVAL_OWNER).unwrap());
        let loadop=json!({"schema":SCHEMA,"completion_owner":LOADOP_OWNER});
        assert!(require_parent(&loadop).is_ok());assert!(require_owner(&loadop,SCRIPT_OWNER).is_err());
        assert_eq!(parent_recovery_contract(LOADOP_OWNER).unwrap(),("phonefarm/gray-ab-loadop-recovery@1","gray_ab_loadop_owned_resources"));
        let refbench=json!({"schema":SCHEMA,"completion_owner":REFBENCH_OWNER,"package":REFBENCH_PACKAGE,"launch_marker":null});
        assert!(require_parent(&refbench).is_err());
        assert!(require_local_completion(&refbench, REFBENCH_OWNER).is_ok());
        assert!(require_owner(&refbench, LOADOP_OWNER).is_err());
        let refbench_paths=session_output_paths(&refbench).unwrap();
        assert_eq!(refbench_paths.len(),8);
        assert_eq!(&refbench_paths[6..], &[
            launch_marker_path(REFBENCH_PACKAGE,"refbench_out.json"),
            launch_marker_path(REFBENCH_PACKAGE,"refbench_started")]);
        assert_eq!(local_recovery_contract(REFBENCH_OWNER),("phonefarm/gray-refbench-loadop-recovery@1",REFBENCH_SCOPE));
        let control = json!({"schema":SCHEMA,"completion_owner":CONTROL_OWNER});
        assert!(require_owner(&control, CONTROL_OWNER).is_ok());
        assert!(require_parent(&control).is_err());
        assert!(require_local_completion(&control, CONTROL_OWNER).is_ok());
        let mut resources=json!({"schema":CONTROL_RESOURCE_SCHEMA,"completion_owner":CONTROL_OWNER,"control_resources":{"path":"eval-session.json","schema":CONTROL_PARENT_SCHEMA}});
        assert!(require_parent(&resources).is_ok());
        assert!(require_local_completion(&resources, CONTROL_OWNER).is_err());
        assert_eq!(control_parent_schema(&resources["control_resources"]).unwrap(),CONTROL_PARENT_SCHEMA);
        assert!(control_parent_supports_input(CONTROL_PARENT_SCHEMA));
        resources["control_resources"]["schema"]=json!(INPUT_CONTROL_PARENT_SCHEMA);
        assert!(require_parent(&resources).is_ok());
        assert!(require_local_completion(&resources, CONTROL_OWNER).is_err());
        assert_eq!(control_parent_schema(&resources["control_resources"]).unwrap(),INPUT_CONTROL_PARENT_SCHEMA);
        assert!(control_parent_supports_input(INPUT_CONTROL_PARENT_SCHEMA));
        resources["control_resources"]["schema"]=json!(LEGACY_CONTROL_PARENT_SCHEMA);
        assert!(require_parent(&resources).is_ok());
        assert!(require_local_completion(&resources, CONTROL_OWNER).is_err());
        assert_eq!(control_parent_schema(&resources["control_resources"]).unwrap(),LEGACY_CONTROL_PARENT_SCHEMA);
        assert!(!control_parent_supports_input(LEGACY_CONTROL_PARENT_SCHEMA));
        assert!(!control_parent_supports_input("phonefarm/gray-control-resources@4"));
        resources["control_resources"]=Value::Null;
        assert!(require_owner(&resources,CONTROL_OWNER).is_err());
        for owner in ["standalone", EVAL_OWNER, SCRIPT_OWNER, LOADOP_OWNER] {
            assert!(require_owner(&control, owner).is_err());
            assert!(!valid_session_directory(Path::new("gray-session-42-123456"), owner, "secret-token"));
        }
        assert!(valid_session_directory(Path::new("gray-session-42-123456"), CONTROL_OWNER, "secret-token"));
        assert!(!valid_session_directory(Path::new("gray-secret-token"), CONTROL_OWNER, "secret-token"));
        let paths = session_output_paths(&parent).unwrap();
        assert_eq!(paths.len(), 7);
        assert_eq!(paths[6], "/storage/emulated/0/Android/data/com.example.fixture/files/megacity_started");
        for name in ["../started", "/tmp/started", "knobs_layer_out.json", "", ".", "started;id"] { assert!(!valid_marker(name)); }
    }

    #[test]
    fn wm_size_and_density_validation_and_readback() {
        assert_eq!(parse_wm_size("1440x3200").unwrap(), "1440x3200");
        assert_eq!(parse_wm_size("1620X3580").unwrap(), "1620x3580");
        for bad in ["", "1440", "100x200", "9000x1080", "1440x3200;id", "1440x-1"] {
            assert!(parse_wm_size(bad).is_err(), "accepted {bad:?}");
        }
        assert_eq!(parse_wm_density("640").unwrap(), 640);
        for bad in ["", "80", "1600", "640;id", "-1"] {
            assert!(parse_wm_density(bad).is_err(), "accepted {bad:?}");
        }
        assert_eq!(
            parse_wm_size_readback("Physical size: 1216x2688\n").unwrap(),
            ("1216x2688".into(), None)
        );
        assert_eq!(
            parse_wm_size_readback("Physical size: 1216x2688\nOverride size: 1620x3580\n").unwrap(),
            ("1216x2688".into(), Some("1620x3580".into()))
        );
        assert_eq!(
            parse_wm_density_readback("Physical density: 520\nOverride density: 680\n").unwrap(),
            (520, Some(680))
        );
    }

    #[test]
    fn marker_rendered_frames_waits_for_nonzero_frames_from_target_package() {
        let pkg = "com.example.multiactivity";
        // LaunchActivity HWUI instance writes frames=0 -> must NOT narrow yet.
        assert_eq!(
            marker_rendered_frames(
                &json!({"layer_loaded": true, "pkg": pkg, "readonly_stats": {"frames": 0, "render_pass_begins": 0}}),
                pkg
            ),
            None
        );
        // Wrong package or unloaded layer -> never qualifies.
        assert_eq!(
            marker_rendered_frames(
                &json!({"layer_loaded": true, "pkg": "com.other.app", "readonly_stats": {"frames": 300}}),
                pkg
            ),
            None
        );
        assert_eq!(
            marker_rendered_frames(
                &json!({"layer_loaded": false, "pkg": pkg, "readonly_stats": {"frames": 300}}),
                pkg
            ),
            None
        );
        // Real renderer frames > 0 -> qualifies.
        assert_eq!(
            marker_rendered_frames(
                &json!({"layer_loaded": true, "pkg": pkg, "readonly_stats": {"frames": 300, "render_pass_begins": 4200}}),
                pkg
            ),
            Some(300)
        );
        // Legacy top-level frames > 0 and instances[].presented > 0 also qualify.
        assert_eq!(
            marker_rendered_frames(&json!({"layer_loaded": true, "pkg": pkg, "frames": 12}), pkg),
            Some(12)
        );
        assert_eq!(
            marker_rendered_frames(
                &json!({"layer_loaded": true, "pkg": pkg, "readonly_stats": {"frames": 0}, "instances": [{"id": 1, "presented": 0}, {"id": 2, "presented": 3}]}),
                pkg
            ),
            Some(3)
        );
    }

    #[test]
    fn knob_names_values_and_managed_replay_dir_are_validated() {
        assert_eq!(normalize_knob_name("framedump_replay").unwrap(), "debug.knobs.framedump_replay");
        assert_eq!(normalize_knob_name("debug.knobs.framedump_n").unwrap(), "debug.knobs.framedump_n");
        for bad in ["", "target", "debug.knobs.target", "../evil", "a..b", "bad;id", "bad name", "-leading", "trailing."] {
            assert!(normalize_knob_name(bad).is_err(), "accepted {bad:?}");
        }
        assert!(validate_knob_value("540,720,1080,1440").is_ok());
        assert!(validate_knob_value(&"x".repeat(graylayer::PROP_VALUE_MAX + 1)).is_err());
        assert!(validate_knob_value("bad\nval").is_err());

        let dir = managed_replay_dir("com.example.fixture", "abcdef1234567890").unwrap();
        assert_eq!(dir, "/data/data/com.example.fixture/files/pfr_abcdef12");
        assert!(valid_managed_replay_dir("com.example.fixture", &dir));
        assert!(valid_managed_replay_dir("com.example.fixture", "/data/data/com.example.fixture/files/pfr"));
        for bad in [
            "/data/data/com.other.pkg/files/pfr_abcdef12",
            "/data/data/com.example.fixture/files/other",
            "/data/data/com.example.fixture/files/pfr_abc/sub",
            "/data/local/tmp/pfr_abcdef12",
        ] {
            assert!(!valid_managed_replay_dir("com.example.fixture", bad), "accepted {bad:?}");
        }
    }

    #[test]
    fn gles_session_api_properties_and_marker_contract() {
        assert_eq!(session_api(&json!({})).unwrap(), LayerApi::Vulkan);
        assert_eq!(session_api(&json!({"api": "gles"})).unwrap(), LayerApi::Gles);
        assert!(session_api(&json!({"api": "dx12"})).is_err());

        let props = control_properties_for(LayerApi::Gles, "replay").unwrap();
        assert_eq!(props.len(), LayerApi::Gles.layer_properties().len());
        assert_eq!(props[0], LayerApi::Gles.global_value());
        assert!(control_properties_for(LayerApi::Gles, "probe").is_ok());
        assert!(control_properties_for(LayerApi::Gles, "frameaudit").is_ok());
        assert!(control_properties_for(LayerApi::Gles, "loadop").is_err());

        assert!(normalize_knob_name("gles_target").is_err());
        assert_eq!(normalize_knob_name("gles_replay_heights").unwrap(), "debug.knobs.gles_replay_heights");

        let pkg = "com.example.glesapp";
        let paths = output_paths_for(pkg, LayerApi::Gles);
        assert!(paths.iter().any(|p| p.ends_with("/gles_layer_out.json")));
        assert!(paths.iter().any(|p| p.ends_with("/gles_audit.json")));
        assert!(!valid_marker_for_api("gles_layer_out.json", LayerApi::Gles));
        assert!(!valid_marker_for_api("gles_audit.json", LayerApi::Gles));
        // Legacy Vulkan records (with api omitted -> Vulkan) must still allow GLES filenames as custom launch_marker.
        assert!(valid_marker_for_api("gles_layer_out.json", LayerApi::Vulkan));
        assert!(valid_marker_for_api("gles_audit.json", LayerApi::Vulkan));
        assert!(!valid_marker_for_api("knobs_layer_out.json", LayerApi::Vulkan));
        assert!(valid_marker_for_api("knobs_layer_out.json", LayerApi::Gles));
        let legacy_vk_state = json!({"schema": SCHEMA, "completion_owner": EVAL_OWNER, "package": pkg, "launch_marker": "gles_layer_out.json"});
        let legacy_paths = session_output_paths(&legacy_vk_state).unwrap();
        assert!(legacy_paths.iter().any(|p| p.ends_with("/gles_layer_out.json")));
        let gles_conflict_state = json!({"schema": SCHEMA, "completion_owner": EVAL_OWNER, "package": pkg, "api": "gles", "launch_marker": "gles_layer_out.json"});
        assert!(session_output_paths(&gles_conflict_state).is_err());
        let gles_audit_state = json!({"schema": SCHEMA, "completion_owner": CONTROL_OWNER, "package": pkg, "api": "gles", "gles_audit_tags": [17]});
        let gles_audit_paths = session_output_paths(&gles_audit_state).unwrap();
        assert!(gles_audit_paths.iter().any(|p| p.ends_with("/files/gles_audit_17.json")));
        assert!(gles_audit_paths.iter().any(|p| p.ends_with("/gles_audit_17.json")));
        assert_eq!(
            marker_rendered_frames(&json!({"layer_loaded": true, "pkg": pkg, "frames": 30}), pkg),
            Some(30)
        );
    }

    #[test]
    fn gles_audit_tag_budget_stays_within_control_session_read_limit() {
        let pkg = "com.example.very.long.android.game.package.name.for.budget.test";
        let token = "1234567890abcdef1234567890abcdef";
        // Simulate a deeply nested 1,100-byte --out session directory (like CI / long job paths)
        let nested_out = PathBuf::from("/tmp").join(
            (0..22).map(|i| format!("nested_session_output_segment_{i:02}_xxxxxxxxxxxxxxxx")).collect::<PathBuf>(),
        ).join("gray-session-123456");
        assert!(nested_out.to_string_lossy().len() > 1050);

        let mut state = json!({
            "schema": CONTROL_RESOURCE_SCHEMA,
            "serial": "SER123456",
            "token": token,
            "package": pkg,
            "api": "gles",
            "completion_owner": CONTROL_OWNER,
            "control_session_id": "gray-session-123456",
            "control_resources": {"path": "eval-session.json", "schema": CONTROL_PARENT_SCHEMA},
            "launch_marker": "launch_marker_test.json",
            "generation": 1,
            "round_label": null,
            "base_recovery": null,
            "stage": "active",
            "boot_id": "boot-12345678-1234-1234-1234-1234567890ab",
            "native_dir": format!("/data/app/~~hash==/{pkg}-hash==/lib/arm64"),
            "properties": {
                "debug.gles.layers": "",
                "debug.knobs.gles_target": "",
                "debug.knobs.gles_audit": "",
                "debug.knobs.gles_audit_tag": "",
                "debug.knobs.gles_replay": "",
            },
            "files": [],
            "remote": format!("/data/local/tmp/phonefarm-gray-{token}"),
            "staging_created": true,
            "installation_owned": true,
            "state_owned": true,
            "write_pending": null,
            "transport_uncertain": false,
            "evidence_origin": "device",
            "created_at": "2026-12-15T00:00:00Z",
        });
        for tag in 1..=(GLES_AUDIT_TAG_LIMIT as u32) {
            let candidates = gles_audit_tag_paths(pkg, tag);
            gles_audit_tag_fits(&state, &nested_out, tag, &candidates)
                .unwrap_or_else(|e| panic!("tag {tag} should fit within budget even on 1.1KiB nested out dir: {e}"));
            if state.get("gles_audit_tags").and_then(Value::as_array).is_none() {
                state["gles_audit_tags"] = json!([]);
            }
            state["gles_audit_tags"].as_array_mut().unwrap().push(json!(tag));
            let files = state["files"].as_array_mut().unwrap();
            for path in &candidates {
                let (parent, name) = split_path(path).unwrap();
                files.push(json!({
                    "path": path,
                    "backup": format!("{parent}/.phonefarm-gray-{token}-{name}.bak"),
                    "original_present": true,
                    "acquired": true,
                    "backup_done": true,
                    "restored": false,
                    "archive": null,
                }));
            }
        }
        // Populate EVERY tracked file with a real nested archive path (simulating full stop/archive)
        let mut archived_state = state.clone();
        for (idx, f) in archived_state["files"].as_array_mut().unwrap().iter_mut().enumerate() {
            f["archive"] = json!(nested_out.join(format!("output-g1-{idx}-99999-1797321920000000000.raw")));
            f["restored"] = json!(true);
        }
        let archived_len = serde_json::to_vec_pretty(&archived_state).unwrap().len();
        assert!(
            archived_len <= GLES_AUDIT_STATE_BUDGET,
            "32 archived tags on 1.1KiB nested path serialized to {archived_len} > budget {GLES_AUDIT_STATE_BUDGET}"
        );
        assert!(
            archived_len < CONTROL_SESSION_JSON_LIMIT,
            "32 archived tags serialized to {archived_len} >= control read limit {CONTROL_SESSION_JSON_LIMIT}"
        );

        // 33rd tag is rejected before mutating state or device
        let over_candidates = gles_audit_tag_paths(pkg, (GLES_AUDIT_TAG_LIMIT as u32) + 1);
        let err = gles_audit_tag_fits(&state, &nested_out, (GLES_AUDIT_TAG_LIMIT as u32) + 1, &over_candidates)
            .unwrap_err();
        assert!(err.contains("limit"), "unexpected error: {err}");

        // Extremely deep session_dir (~3.2 KiB) hits the archive-inclusive byte budget
        // BEFORE ever exceeding CONTROL_SESSION_JSON_LIMIT during archiving!
        let extreme_out = PathBuf::from("/tmp").join(
            (0..64).map(|i| format!("extremely_deep_nested_segment_{i:02}_xxxxxxxxxxxxxxxxxxxx")).collect::<PathBuf>(),
        ).join("gray-session-123456");
        let mut deep_state = state.clone();
        deep_state["gles_audit_tags"] = json!([]);
        deep_state["files"] = json!([]);
        let mut admitted = 0u32;
        for tag in 1..=(GLES_AUDIT_TAG_LIMIT as u32) {
            let candidates = gles_audit_tag_paths(pkg, tag);
            if gles_audit_tag_fits(&deep_state, &extreme_out, tag, &candidates).is_err() {
                break;
            }
            admitted = tag;
            deep_state["gles_audit_tags"].as_array_mut().unwrap().push(json!(tag));
            let files = deep_state["files"].as_array_mut().unwrap();
            for path in &candidates {
                let (parent, name) = split_path(path).unwrap();
                files.push(json!({
                    "path": path,
                    "backup": format!("{parent}/.phonefarm-gray-{token}-{name}.bak"),
                    "original_present": true,
                    "acquired": true,
                    "backup_done": true,
                    "restored": true,
                    "archive": extreme_out.join(format!("output-g1-{}-99999-1797321920000000000.raw", files.len())),
                }));
            }
        }
        assert!(admitted > 0 && admitted < GLES_AUDIT_TAG_LIMIT as u32, "expected byte budget cap before 32 tags on 3.2KiB path, got admitted={admitted}");
        let deep_archived_len = serde_json::to_vec_pretty(&deep_state).unwrap().len();
        assert!(
            deep_archived_len < CONTROL_SESSION_JSON_LIMIT,
            "deep archived state {deep_archived_len} must remain readable under {CONTROL_SESSION_JSON_LIMIT}"
        );
    }

    #[test]
    fn ohos_gles_session_helpers_map_props_and_sandbox_paths() {
        let pkg = "com.example.ohos";
        assert_eq!(session_global_prop(LayerApi::Gles, true), graylayer::OHOS_GLES_LAYER_PROP);
        assert_eq!(session_global_value(LayerApi::Gles, true), graylayer::OHOS_GLES_LAYER_VALUE);
        assert_eq!(session_target_prop(LayerApi::Gles, true), graylayer::OHOS_GLES_TARGET_PROP);
        assert_eq!(session_layer_properties(LayerApi::Gles, true), &graylayer::OHOS_GLES_LAYER_PROPERTIES);
        assert_eq!(
            normalize_knob_name_for("gles_replay_heights", true).unwrap(),
            "debug.graphic.knobs.gles_replay_heights"
        );
        assert_eq!(
            normalize_knob_name_for("debug.knobs.gles_replay_heights", true).unwrap(),
            "debug.graphic.knobs.gles_replay_heights"
        );
        assert_eq!(
            normalize_knob_name_for("debug.graphic.knobs.gles_replay_heights", true).unwrap(),
            "debug.graphic.knobs.gles_replay_heights"
        );
        assert!(normalize_knob_name_for("gles_target", true).is_err());
        assert!(normalize_knob_name_for("target", true).is_err());

        let host_dir = managed_replay_dir_for(pkg, "abcdef123456", true).unwrap();
        assert_eq!(host_dir, format!("/data/app/el2/100/base/{pkg}/haps/entry/files/pfr_abcdef12"));
        assert!(valid_managed_replay_dir_for(pkg, &host_dir, true));
        assert!(!valid_managed_replay_dir_for(pkg, &host_dir, false));
        assert_eq!(
            replay_dir_prop_value(&host_dir, pkg, true),
            "/data/storage/el2/base/haps/entry/files/pfr_abcdef12"
        );

        let outs = output_paths_for_target(pkg, LayerApi::Gles, true);
        assert!(outs.contains(&format!("/data/app/el2/100/base/{pkg}/haps/entry/files/gles_layer_out.json")));
        assert!(outs.contains(&format!("/data/local/tmp/gles_layer_out.{pkg}.json")));
        assert!(!outs.iter().any(|p| p.starts_with("/storage/emulated/")));

        let props = control_properties_for_target(LayerApi::Gles, "replay", true).unwrap();
        assert_eq!(props.len(), graylayer::OHOS_GLES_LAYER_PROPERTIES.len());
        let replay_idx = graylayer::OHOS_GLES_LAYER_PROPERTIES
            .iter()
            .position(|p| *p == "debug.graphic.knobs.gles_replay")
            .unwrap();
        assert_eq!(props[replay_idx], "1");
        assert!(control_properties_for_target(LayerApi::Vulkan, "probe", true).is_err());
    }

    #[test]
    fn ohos_gles_session_fake_hdc_replay_lifecycle() {
        if crate::isolate_fd_test("gray_session::tests::ohos_gles_session_fake_hdc_replay_lifecycle") {
            return;
        }
        use std::os::unix::fs::PermissionsExt;

        let root = std::env::temp_dir().join(format!(
            "pf-ohos-gles-session-{}-{}",
            std::process::id(),
            stamp().unwrap()
        ));
        let leases_dir = root.join("leases");
        let farm_dir = root.join("farm");
        let out_dir = root.join("out");
        let dev_root = root.join("devfs");
        let props_dir = root.join("props");
        let cmd_log = root.join("hdc.log");
        let fake_so = root.join("libGLES_layer_refknobs.so");
        let sample_jpg = root.join("sample.jpeg");
        for d in [&leases_dir, &farm_dir, &out_dir, &dev_root, &props_dir] {
            fs::create_dir_all(d).unwrap();
        }
        fs::write(&fake_so, b"\x7fELFfake-ohos-gles-layer").unwrap();
        // Create a real tiny 2x2 JPEG so screenshot_bytes() JPEG->PNG transcoding is exercised.
        let tiny_img = image::RgbImage::from_pixel(2, 2, image::Rgb([10, 20, 30]));
        tiny_img.save_with_format(&sample_jpg, image::ImageFormat::Jpeg).unwrap();

        let pkg = "com.example.ohos";
        let native_rel = "system/lib64";
        let files_rel = format!("data/app/el2/100/base/{pkg}/haps/entry/files");
        fs::create_dir_all(dev_root.join(native_rel)).unwrap();
        fs::write(dev_root.join(native_rel).join("libiGraphicsCore.z.so"), b"sys").unwrap();
        fs::create_dir_all(dev_root.join(&files_rel)).unwrap();
        fs::create_dir_all(dev_root.join("data/local/tmp")).unwrap();

        let fake_hdc = root.join("fake-hdc");
        let script = format!(
            r#"#!/usr/bin/env python3
import os, shutil, sys

DEV = {dev:?}
PROPS = {props:?}
LOG = {log:?}
SAMPLE_JPG = {jpg:?}
PKG = {pkg:?}

args = sys.argv[1:]
with open(LOG, "a") as f:
    f.write(" ".join(args) + "\n")

if args and args[0] == "-p":
    args = args[1:]

if args == ["list", "targets"]:
    print("FAKEOHOS")
    sys.exit(0)

if len(args) < 3 or args[0] != "-t" or args[1] != "FAKEOHOS":
    sys.stderr.write(f"unexpected target args: {{args}}\n")
    sys.exit(2)

rest = args[2:]
def map_dev(p):
    return os.path.join(DEV, p.lstrip("/"))

if rest[0] == "file" and rest[1] == "send":
    src, dst = rest[2], map_dev(rest[3])
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(src, dst)
    print("FileTransfer finish")
    sys.exit(0)

if rest[0] == "file" and rest[1] == "recv":
    src, dst = map_dev(rest[2]), rest[3]
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(src, dst)
    print("FileTransfer finish")
    sys.exit(0)

if rest[0] != "shell":
    sys.stderr.write(f"unexpected hdc subcmd: {{rest}}\n")
    sys.exit(2)

cmd = " ".join(rest[1:])
import shlex
tokens = shlex.split(cmd)

if cmd == "id -u":
    print("0")
elif cmd == "cat /proc/sys/kernel/random/boot_id":
    print("11111111-2222-3333-4444-555555555555")
elif cmd.startswith("bm dump -n "):
    import json as _json
    print(_json.dumps({{
        "applicationInfo": {{
            "codePath": "/data/app/el1/bundle/public/" + PKG,
            "nativeLibraryPath": "libs/arm64",
        }},
        "hapModuleInfos": [{{"mainAbility": "UnityPlayerAbility"}}],
    }}))
elif cmd.startswith("param get "):
    name = tokens[2]
    p = os.path.join(PROPS, name)
    if os.path.exists(p):
        print(open(p).read())
    else:
        print(f'Get parameter "{{name}}" fail! errNum is:106!')
elif cmd.startswith("param set "):
    name = tokens[2]
    val = tokens[3] if len(tokens) > 3 else ""
    with open(os.path.join(PROPS, name), "w") as f:
        f.write(val)
    print(f"Set parameter {{name}} {{val}} success")
elif cmd.startswith("ls -1A -- "):
    target = map_dev(tokens[3])
    if not os.path.isdir(target):
        sys.exit(1)
    for e in sorted(os.listdir(target)):
        print(e)
elif cmd.startswith("mkdir -- "):
    os.mkdir(map_dev(tokens[2]))
elif cmd.startswith("rmdir -- "):
    os.rmdir(map_dev(tokens[2]))
elif cmd.startswith("cp -- "):
    shutil.copy2(map_dev(tokens[2]), map_dev(tokens[3]))
elif cmd.startswith("rm -f -- "):
    p = map_dev(tokens[3])
    if os.path.exists(p):
        os.remove(p)
elif cmd.startswith("rm -rf -- "):
    p = map_dev(tokens[3])
    if os.path.isdir(p):
        shutil.rmtree(p)
    elif os.path.exists(p):
        os.remove(p)
elif cmd.startswith("chmod ") or cmd.startswith("chown ") or cmd.startswith("chcon "):
    pass
elif cmd.startswith("stat -c '%a %u %g' "):
    print("644 0 0")
elif cmd.startswith("ls -Zd -- "):
    print("u:object_r:system_lib_file:s0 " + tokens[3])
elif cmd.startswith("printf '%s\\n' "):
    # registration write: printf '%s\n' '<reg>' > '<path>'
    reg = tokens[2]
    dst = map_dev(tokens[4])
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w") as f:
        f.write(reg + "\n")
elif cmd.startswith("cat "):
    p = map_dev(tokens[1])
    sys.stdout.write(open(p).read())
elif cmd.startswith("aa force-stop ") or cmd.startswith("aa start "):
    pass
elif cmd == "ps -A -o NAME":
    print("NAME\ninit\nhdcd")
elif cmd.startswith("uitest uiInput "):
    pass
elif cmd.startswith("snapshot_display -f "):
    dst = map_dev(tokens[2])
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(SAMPLE_JPG, dst)
else:
    sys.stderr.write(f"unhandled fake hdc shell cmd: {{cmd}}\n")
    sys.exit(3)
"#,
            dev = dev_root.to_string_lossy(),
            props = props_dir.to_string_lossy(),
            log = cmd_log.to_string_lossy(),
            jpg = sample_jpg.to_string_lossy(),
            pkg = pkg,
        );
        fs::write(&fake_hdc, script).unwrap();
        let mut perms = fs::metadata(&fake_hdc).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&fake_hdc, perms).unwrap();
        // Hold a mock .HDCServer.pid record lock in an isolated TMPDIR so fd_lock's
        // transport proxy takes the fast path instead of spawning a bootstrap per call.
        let hdc_tmp = root.join("hdc_tmp");
        fs::create_dir_all(&hdc_tmp).unwrap();
        let _hdc_mutex = {
            use std::os::fd::AsRawFd;
            let f = fs::OpenOptions::new()
                .create(true)
                .read(true)
                .write(true)
                .open(hdc_tmp.join(".HDCServer.pid"))
                .unwrap();
            let fl = libc::flock {
                l_type: libc::F_WRLCK as i16,
                l_whence: libc::SEEK_SET as i16,
                l_start: 0,
                l_len: 0,
                l_pid: 0,
            };
            assert_eq!(unsafe { libc::fcntl(f.as_raw_fd(), libc::F_SETLK, &fl) }, 0);
            f
        };
        std::env::set_var("TMPDIR", &hdc_tmp);
        std::env::set_var("HDC_BIN", &fake_hdc);

        let lease = Lease::acquire(
            &leases_dir,
            &farm_dir,
            "hdc:FAKEOHOS",
            "ohos-gles-test",
            Duration::from_secs(2),
        )
        .unwrap();
        let base = Session::new_control(lease, &out_dir, pkg, "synthetic").unwrap();
        let parent = crate::gray_eval_session::Parent::new_control(base, "observe").unwrap();
        let base = &parent.base;

        base.configure_api(LayerApi::Gles).unwrap();
        assert!(base.configure_display(Some("1080x2400"), None).is_err());

        let mut startup = BTreeMap::new();
        startup.insert("gles_replay_heights".into(), "720,1080".into());
        let replay_dir = base.configure_knobs("replay", &startup).unwrap().unwrap();
        assert!(replay_dir.starts_with(&format!("/data/app/el2/100/base/{pkg}/haps/entry/files/pfr_")));

        base.prepare().unwrap();
        base.install_control(Some(fake_so.to_str().unwrap()), "replay").unwrap();

        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.debug_layer")).unwrap(), "GLES_layer_refknobs");
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.debug_hap")).unwrap(), pkg);
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.knobs.gles_target")).unwrap(), pkg);
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.knobs.gles_replay")).unwrap(), "1");
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.knobs.gles_replay_heights")).unwrap(), "720,1080");
        assert!(
            fs::read_to_string(props_dir.join("debug.graphic.knobs.gles_replay_base"))
                .unwrap()
                .starts_with("/data/storage/el2/base/haps/entry/files/pfr_")
        );

        base.narrow().unwrap();
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.debug_layer")).unwrap(), "");
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.debug_hap")).unwrap(), "");

        base.set_knob_property("gles_replay_go", "seg1").unwrap();
        base.set_knob_property("custom_ohos_flag", "42").unwrap();
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.knobs.gles_replay_go")).unwrap(), "seg1");
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.knobs.custom_ohos_flag")).unwrap(), "42");

        // Exercise pull_remote_file via hdc file recv
        let seg_host = dev_root.join(replay_dir.trim_start_matches('/')).join("seg1");
        fs::create_dir_all(&seg_host).unwrap();
        fs::write(seg_host.join("replay.json"), br#"{"ok":true}"#).unwrap();
        let pulled = root.join("pulled_replay.json");
        let pulled_bytes = base
            .pull_remote_file(&format!("{replay_dir}/seg1/replay.json"), &pulled, 11, 1024, 10_000)
            .unwrap();
        assert_eq!(pulled_bytes, 11);
        assert_eq!(fs::read(&pulled).unwrap(), br#"{"ok":true}"#);

        // Exercise input, rotation, and JPEG->PNG screenshot on hdc
        assert_eq!(base.display_rotation().unwrap(), 0);
        base.tap(100, 200).unwrap();
        base.swipe(100, 200, 300, 400, 250).unwrap();
        let png = base.screenshot_bytes().unwrap();
        assert!(png.starts_with(b"\x89PNG\r\n\x1a\n"));

        // Finish & verify full clean restore
        let recovery = parent.finish(None).unwrap();
        assert_eq!(recovery["status"], "reported_complete", "recovery={recovery}");
        assert!(!dev_root.join(native_rel).join("libGLES_layer_refknobs.so").exists());
        assert!(dev_root.join(native_rel).join("libiGraphicsCore.z.so").exists());
        assert!(!dev_root.join(graylayer::GLES_STATE.trim_start_matches('/')).exists());
        assert!(!dev_root.join(replay_dir.trim_start_matches('/')).exists());
        for prop in graylayer::OHOS_GLES_LAYER_PROPERTIES {
            assert_eq!(fs::read_to_string(props_dir.join(prop)).unwrap(), "", "prop {prop} not restored");
        }
        assert_eq!(fs::read_to_string(props_dir.join("debug.graphic.knobs.custom_ohos_flag")).unwrap(), "");

        let log = fs::read_to_string(&cmd_log).unwrap();
        assert!(!log.contains("su -c"), "direct root hdc must not emit su -c:\n{log}");
        assert!(!log.contains("setprop"), "hdc must not emit setprop:\n{log}");
        assert!(!log.contains("getprop"), "hdc must not emit getprop:\n{log}");
        assert!(!log.contains("dumpsys"), "hdc must not emit dumpsys:\n{log}");
        assert!(!log.contains("am start"), "hdc must not emit am start:\n{log}");
        assert!(log.contains("aa start -b 'com.example.ohos' -a 'UnityPlayerAbility'"));
        assert!(log.contains("uitest uiInput click 100 200"));
        assert!(log.contains("uitest uiInput swipe 100 200 300 400"));

        let _ = fs::remove_dir_all(&root);
    }
}
