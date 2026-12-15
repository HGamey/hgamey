//! End-to-end tests for deferred global-layer narrowing and generic replay mode/action.
//! Runs the real compiled `phonefarm` binary against an isolated fake ADB script.
#![cfg(unix)]

use serde_json::{json, Value};
use std::fs;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

static SEQ: AtomicU64 = AtomicU64::new(0);
const PKG: &str = "com.example.fixture";
const SERIAL: &str = "FAKE-REPLAY-01";
const NATIVE_DIR: &str = "/data/app/~~synthetic/com.example.fixture/lib/arm64";

struct TempDir(PathBuf);
impl TempDir {
    fn new(tag: &str) -> Self {
        let p = std::env::temp_dir().join(format!(
            "pf-gray-replay-{tag}-{}-{}",
            std::process::id(),
            SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&p).unwrap();
        Self(p)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

const FAKE_ADB_PY: &str = r#"#!/usr/bin/env python3
import base64
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import sys

argv = sys.argv[1:]
args = argv[2:] if len(argv) >= 2 and argv[0] == '-s' else argv
state_path = Path(os.environ['PF_FAKE_STATE'])
state = json.loads(state_path.read_text())
pkg = state['pkg']
marker_path = f'/storage/emulated/0/Android/data/{pkg}/files/knobs_layer_out.json'

def save():
    tmp = state_path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, state_path)

def finish(code, out='', err='', binary=None):
    if binary is not None:
        sys.stdout.buffer.write(binary)
    else:
        sys.stdout.write(out)
    sys.stderr.write(err)
    raise SystemExit(code)

def file_bytes(path):
    v = state['files'][path]
    if isinstance(v, dict) and '__b64__' in v:
        return base64.b64decode(v['__b64__'])
    return v.encode('utf-8')

def ensure_dir(d):
    parts = PurePosixPath(d).parts
    cur = ''
    for part in parts:
        cur = '/' if part == '/' else (cur.rstrip('/') + '/' + part)
        if cur not in state['dirs']:
            state['dirs'].append(cur)

if len(args) == 3 and args[0] == 'push':
    state['files'][args[2]] = {'__b64__': base64.b64encode(Path(args[1]).read_bytes()).decode('ascii')}
    save()
    finish(0, 'pushed\n')

if len(args) == 2 and args[0] == 'exec-out':
    cmd = args[1]
    words = shlex.split(cmd)
    if words[:2] == ['su', '-c'] and len(words) == 3:
        words = shlex.split(words[2])
    if words[:1] == ['cat']:
        path = [w for w in words[1:] if not w.startswith('-')][-1]
        if path not in state['files']:
            finish(1, err=f'cat: {path}: No such file\n')
        finish(0, binary=file_bytes(path))
    finish(1, err=f'unsupported exec-out: {args}\n')

if len(args) != 2 or args[0] != 'shell':
    finish(1, err=f'unexpected adb args: {args}\n')

words = shlex.split(args[1])
if words[:2] == ['su', '-c'] and len(words) == 3:
    words = shlex.split(words[2])
words = [w for w in words if w != '2>&1']

def operands():
    out = []
    skip_next = False
    for w in words[1:]:
        if skip_next:
            skip_next = False
            continue
        if w == '--':
            continue
        if words[0] == 'stat' and w == '-c':
            skip_next = True
            continue
        if w.startswith('-'):
            continue
        out.append(w)
    return out

if words == ['cat', '/proc/sys/kernel/random/boot_id']:
    finish(0, '11111111-2222-3333-4444-555555555555\n')
elif words[:2] == ['dumpsys', 'package']:
    parent = str(PurePosixPath(state['native_dir']).parent)
    finish(0, f'Packages:\n  legacyNativeLibraryDir={parent}\n')
elif words[:3] == ['cmd', 'package', 'resolve-activity']:
    if '-a' in words:
        finish(0, 'No activity found\n')
    finish(0, f'{pkg}/.LaunchActivity\n')
elif words[:1] == ['getprop'] and len(words) == 2:
    finish(0, state['properties'].get(words[1], '') + '\n')
elif words[:1] == ['setprop'] and len(words) == 3:
    prop, val = words[1], words[2]
    state['properties'][prop] = val
    state['prop_history'].append([prop, val])
    if prop == 'debug.knobs.framedump_go' and val and pkg in state['processes']:
        rdir = state['properties'].get('debug.knobs.framedump_dir', '')
        if rdir:
            seg = f'{rdir}/{val}'
            ensure_dir(seg)
            if val in state.get('refuse_labels', []):
                state['files'][f'{seg}/refused.json'] = json.dumps({'label': val, 'reason': 'disk_space'})
            else:
                raw_payload = bytes([0x00, 0x01, 0x0d, 0x0a, 0xfe, 0xff]) * 128
                state['files'][f'{seg}/summary.json'] = json.dumps({'label': val, 'captured': 1, 'dropped': 0})
                state['files'][f'{seg}/replay.json'] = json.dumps({'frame': 300, 'tiers': [540, 720]})
                state['files'][f'{seg}/index.csv'] = 'seq,frame\n0,300\n'
                state['files'][f'{seg}/f300_replay_a0_960x540.raw'] = {'__b64__': base64.b64encode(raw_payload).decode('ascii')}
    save()
    finish(0)
elif words[:2] == ['am', 'force-stop']:
    target = words[2]
    state['processes'] = [p for p in state['processes'] if p != target and not p.startswith(target + ':')]
    save()
    finish(0)
elif words[:2] == ['am', 'start']:
    if pkg not in state['processes']:
        state['processes'].append(pkg)
    state['launch_properties'] = dict(state['properties'])
    frames = state.get('initial_frames', 0)
    state['files'][marker_path] = json.dumps({
        'layer_loaded': True,
        'pkg': pkg,
        'readonly_stats': {'frames': frames, 'render_pass_begins': frames * 20},
    })
    save()
    finish(0, 'Starting: Intent\nStatus: ok\n')
elif words == ['ps', '-A', '-o', 'NAME']:
    finish(0, 'NAME\n' + ''.join(p + '\n' for p in state['processes']))
elif words[:1] == ['ls']:
    directory = operands()[-1].rstrip('/') or '/'
    if '-Zd' in words:
        if directory not in state['files'] and directory not in state['dirs']:
            finish(1, err='ls: not found\n')
        finish(0, f'u:object_r:apk_data_file:s0 {directory}\n')
    if directory not in state['dirs']:
        finish(1, err=f'ls: {directory}: No such directory\n')
    names = set()
    for p in list(state['files'].keys()) + list(state['dirs']):
        if p == directory:
            continue
        if str(PurePosixPath(p).parent) == directory:
            names.add(PurePosixPath(p).name)
    finish(0, ''.join(n + '\n' for n in sorted(names)))
elif words[:1] == ['printf'] and '>' in words:
    gt = words.index('>')
    path = words[gt + 1]
    state['files'][path] = words[2] + '\n'
    save()
    finish(0)
elif words[:1] == ['cat']:
    path = operands()[-1]
    if path not in state['files']:
        finish(1, err=f'cat: {path}: No such file\n')
    finish(0, file_bytes(path).decode('utf-8', 'replace'))
elif words[:1] == ['mkdir']:
    for p in operands():
        ensure_dir(p)
    save()
    finish(0)
elif words[:1] in (['cp'], ['mv']):
    src, dst = operands()
    if src not in state['files']:
        finish(1, err=f'missing {src}\n')
    state['files'][dst] = state['files'][src]
    if words[0] == 'mv':
        del state['files'][src]
    save()
    finish(0)
elif words[:1] in (['chmod'], ['chown'], ['chcon']):
    finish(0)
elif words[:1] == ['stat']:
    fmt = words[words.index('-c') + 1] if '-c' in words else ''
    ops = operands()
    if fmt == '%a %u %g':
        finish(0, '755 1000 1000\n')
    elif fmt == '%s %f':
        lines = []
        for p in ops:
            if p in state['files']:
                lines.append(f'{len(file_bytes(p))} 81a4')
            elif p in state['dirs']:
                lines.append('4096 41ed')
            else:
                finish(1, err=f'stat: {p}: No such file\n')
        finish(0, '\n'.join(lines) + '\n')
    finish(1, err=f'unsupported stat fmt: {fmt}\n')
elif words[:1] == ['rm']:
    recursive = any(w.startswith('-') and 'r' in w for w in words[1:])
    for p in operands():
        p = p.rstrip('/')
        state['files'].pop(p, None)
        if recursive:
            prefix = p + '/'
            for k in [k for k in state['files'] if k.startswith(prefix)]:
                del state['files'][k]
            state['dirs'] = [d for d in state['dirs'] if d != p and not d.startswith(prefix)]
    save()
    finish(0)
elif words[:1] == ['rmdir']:
    for p in operands():
        p = p.rstrip('/')
        if p in state['dirs']:
            state['dirs'].remove(p)
    save()
    finish(0)
else:
    finish(1, err=f'unhandled shell command: {words}\n')
"#;

struct Harness {
    _tmp: TempDir,
    pf: PathBuf,
    adb: PathBuf,
    state_path: PathBuf,
    lease_dir: PathBuf,
    devlock_dir: PathBuf,
    so_path: PathBuf,
    out_dir: PathBuf,
}

impl Harness {
    fn new(tag: &str, initial_frames: u64, refuse_labels: &[&str]) -> Self {
        let tmp = TempDir::new(tag);
        let adb = tmp.0.join("fake-adb");
        fs::write(&adb, FAKE_ADB_PY).unwrap();
        fs::set_permissions(&adb, fs::Permissions::from_mode(0o755)).unwrap();
        let so_path = tmp.0.join("libVkLayer_refknobs.so");
        fs::write(&so_path, b"synthetic-layer-so-bytes").unwrap();
        let out_dir = tmp.0.join("out");
        let lease_dir = tmp.0.join("leases");
        let devlock_dir = tmp.0.join("devlocks");
        fs::create_dir_all(&lease_dir).unwrap();
        fs::create_dir_all(&devlock_dir).unwrap();
        let state_path = tmp.0.join("device-state.json");
        let dirs = vec![
            "/",
            "/data",
            "/data/app",
            "/data/app/~~synthetic",
            "/data/app/~~synthetic/com.example.fixture",
            "/data/app/~~synthetic/com.example.fixture/lib",
            NATIVE_DIR,
            "/data/local",
            "/data/local/tmp",
            "/data/data",
            "/data/data/com.example.fixture",
            "/data/data/com.example.fixture/files",
            "/storage",
            "/storage/emulated",
            "/storage/emulated/0",
            "/storage/emulated/0/Android",
            "/storage/emulated/0/Android/data",
            "/storage/emulated/0/Android/data/com.example.fixture",
            "/storage/emulated/0/Android/data/com.example.fixture/files",
        ];
        let state = json!({
            "pkg": PKG,
            "native_dir": NATIVE_DIR,
            "initial_frames": initial_frames,
            "refuse_labels": refuse_labels,
            "processes": [],
            "properties": {},
            "prop_history": [],
            "dirs": dirs,
            "files": {},
        });
        fs::write(&state_path, serde_json::to_vec_pretty(&state).unwrap()).unwrap();
        Self {
            _tmp: tmp,
            pf: PathBuf::from(env!("CARGO_BIN_EXE_phonefarm")),
            adb,
            state_path,
            lease_dir,
            devlock_dir,
            so_path,
            out_dir,
        }
    }

    fn cmd(&self) -> Command {
        let mut c = Command::new(&self.pf);
        c.env("ADB_BIN", &self.adb)
            .env("PF_FAKE_STATE", &self.state_path)
            .env("PHONEFARM_LEASE_DIR", &self.lease_dir)
            .env("DEVLOCK_DIR", &self.devlock_dir)
            .env("DEVLOCK_WAIT_SECONDS", "0")
            .env_remove("PF_JOB_ID")
            .env_remove("PF_JOB_OUT");
        c
    }

    fn read_state(&self) -> Value {
        serde_json::from_slice(&fs::read(&self.state_path).unwrap()).unwrap()
    }

    fn write_marker_frames(&self, frames: u64) {
        let mut state = self.read_state();
        let marker_path = format!("/storage/emulated/0/Android/data/{PKG}/files/knobs_layer_out.json");
        state["files"][marker_path] = json!(serde_json::to_string(&json!({
            "layer_loaded": true,
            "pkg": PKG,
            "readonly_stats": {"frames": frames, "render_pass_begins": frames * 20},
        }))
        .unwrap());
        let tmp = self.state_path.with_extension("tmp");
        fs::write(&tmp, serde_json::to_vec_pretty(&state).unwrap()).unwrap();
        fs::rename(&tmp, &self.state_path).unwrap();
    }

    fn spawn_session(&self, mode: &str, extra_args: &[&str]) -> Child {
        let mut c = self.cmd();
        c.args([
            "gray-layer",
            "session",
            "--mode",
            mode,
            "--package",
            PKG,
            "--serial",
            SERIAL,
            "--out",
            self.out_dir.to_str().unwrap(),
            "--so",
            self.so_path.to_str().unwrap(),
            "--max-seconds",
            "60",
            "--power-policy",
            "observe",
            "--evidence-origin",
            "synthetic",
            "--json",
        ])
        .args(extra_args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
        c.spawn().unwrap()
    }

    fn status(&self, request_id: Option<&str>) -> Option<Value> {
        let mut c = self.cmd();
        c.args([
            "gray-layer",
            "session-status",
            "--out",
            self.out_dir.to_str().unwrap(),
            "--json",
        ]);
        if let Some(id) = request_id {
            c.args(["--request-id", id]);
        }
        let out = c.output().unwrap();
        if !out.status.success() {
            return None;
        }
        serde_json::from_slice(&out.stdout).ok()
    }

    fn wait_ready(&self, child: &mut Child) -> Value {
        let deadline = Instant::now() + Duration::from_secs(20);
        while Instant::now() < deadline {
            if let Some(status) = child.try_wait().unwrap() {
                let mut out = String::new();
                let mut err = String::new();
                if let Some(mut s) = child.stdout.take() { let _ = std::io::Read::read_to_string(&mut s, &mut out); }
                if let Some(mut s) = child.stderr.take() { let _ = std::io::Read::read_to_string(&mut s, &mut err); }
                panic!("session exited prematurely with {status}\nstdout:\n{out}\nstderr:\n{err}");
            }
            if let Some(v) = self.status(None) {
                if v["phase"] == "ready" {
                    return v;
                }
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        panic!("timed out waiting for session ready");
    }

    fn send_action(&self, sid: &str, request_id: &str, action: &str, params: Value) -> Value {
        let payload = json!({
            "schema": "phonefarm/gray-control-action@1",
            "request_id": request_id,
            "session_id": sid,
            "actor_id": "agent",
            "control_epoch": 1,
            "action": action,
            "params": params,
        });
        let mut child = self
            .cmd()
            .args([
                "gray-layer",
                "session-action",
                "--out",
                self.out_dir.to_str().unwrap(),
                "--request",
                "-",
                "--json",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(&serde_json::to_vec(&payload).unwrap())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(
            out.status.success(),
            "session-action failed: {}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        serde_json::from_slice(&out.stdout).unwrap()
    }

    fn wait_receipt(&self, request_id: &str) -> Value {
        let deadline = Instant::now() + Duration::from_secs(20);
        while Instant::now() < deadline {
            if let Some(v) = self.status(Some(request_id)) {
                if matches!(v["status"].as_str(), Some("completed" | "failed" | "unknown" | "not_executed")) {
                    return v;
                }
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        panic!("timed out waiting for receipt {request_id}");
    }
}

#[test]
fn deferred_narrow_waits_for_nonzero_frames_then_narrows_and_restores() {
    let h = Harness::new("deferred-narrow", 0, &[]);
    let mut child = h.spawn_session("frameaudit", &[]);
    let ready = h.wait_ready(&mut child);
    let sid = ready["session_id"].as_str().unwrap().to_owned();

    // LaunchActivity emitted frames=0: session must enter ready WITHOUT clearing debug.vulkan.layers.
    assert_eq!(ready["attachment_evidence"]["frames"], 0);
    assert_eq!(ready["attachment_evidence"]["global_layer_narrowed"], false);
    assert_eq!(
        h.read_state()["properties"]["debug.vulkan.layers"],
        "VK_LAYER_refknobs_readonly"
    );

    // Once GameActivity renders frames > 0, serve() automatically narrows debug.vulkan.layers
    // and updates session-control.json attachment_evidence.
    h.write_marker_frames(300);
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut after = Value::Null;
    while Instant::now() < deadline {
        if h.read_state()["properties"]["debug.vulkan.layers"] == "" {
            if let Some(st) = h.status(None) {
                if st["attachment_evidence"]["global_layer_narrowed"] == true {
                    after = st;
                    break;
                }
            }
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    assert_eq!(after["attachment_evidence"]["global_layer_narrowed"], true, "debug.vulkan.layers/descriptor not narrowed: {after}");
    assert_eq!(after["attachment_evidence"]["application_presented"], true);
    assert_eq!(after["attachment_evidence"]["frames"], 300);

    h.send_action(&sid, "stop-1", "stop", json!({}));
    let out = child.wait_with_output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stdout));
    let final_desc: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(final_desc["phase"], "closed");
    assert_eq!(final_desc["recovery"]["status"], "reported_complete");
    assert_eq!(h.read_state()["properties"]["debug.vulkan.layers"], "");
}

#[test]
fn deferred_narrow_restores_global_prop_even_when_frames_stays_zero() {
    let h = Harness::new("frames-zero-stop", 0, &[]);
    let mut child = h.spawn_session("frameaudit", &[]);
    let ready = h.wait_ready(&mut child);
    let sid = ready["session_id"].as_str().unwrap().to_owned();
    assert_eq!(
        h.read_state()["properties"]["debug.vulkan.layers"],
        "VK_LAYER_refknobs_readonly"
    );

    h.send_action(&sid, "stop-1", "stop", json!({}));
    let out = child.wait_with_output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stdout));
    let final_desc: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(final_desc["phase"], "closed");
    assert_eq!(final_desc["recovery"]["status"], "reported_complete");
    assert_eq!(h.read_state()["properties"]["debug.vulkan.layers"], "");
}

#[test]
fn replay_mode_triggers_pulls_binary_artifacts_handles_refusal_and_restores_all_knobs() {
    let h = Harness::new("replay-e2e", 300, &["seg_refused"]);
    let mut child = h.spawn_session(
        "replay",
        &[
            "--knob",
            "framedump_replay=deadbeef",
            "--knob",
            "framedump_replay_heights=540,720",
            "--knob",
            "framedump_replay_probe=0",
        ],
    );
    let ready = h.wait_ready(&mut child);
    let sid = ready["session_id"].as_str().unwrap().to_owned();
    let replay_dir = ready["replay_dir"].as_str().unwrap().to_owned();
    assert!(replay_dir.starts_with(&format!("/data/data/{PKG}/files/pfr_")));
    assert_eq!(ready["action_capabilities"]["replay"], 1);
    assert!(ready["allowed_actions"]
        .as_array()
        .unwrap()
        .contains(&json!("replay")));
    // Startup frames=300 narrowed immediately.
    assert_eq!(ready["attachment_evidence"]["global_layer_narrowed"], true);
    assert_eq!(h.read_state()["properties"]["debug.vulkan.layers"], "");

    // All startup knobs must have been applied BEFORE am start.
    let launch_props = h.read_state()["launch_properties"].clone();
    assert_eq!(launch_props["debug.knobs.framedump"], "1");
    assert_eq!(launch_props["debug.knobs.framedump_dir"], replay_dir);
    assert_eq!(launch_props["debug.knobs.framedump_go"], "");
    assert_eq!(launch_props["debug.knobs.framedump_n"], "16");
    assert_eq!(launch_props["debug.knobs.framedump_replay"], "deadbeef");
    assert_eq!(launch_props["debug.knobs.framedump_replay_heights"], "540,720");
    assert_eq!(launch_props["debug.knobs.framedump_replay_probe"], "0");

    // 1. Trigger a successful replay action with dynamic knobs.
    h.send_action(
        &sid,
        "rep-1",
        "replay",
        json!({
            "label": "seg_1",
            "frames": 8,
            "knobs": {"framedump_beauty_tone_check": 1},
            "timeout_seconds": 30,
        }),
    );
    let rec = h.wait_receipt("rep-1");
    assert_eq!(rec["status"], "completed", "{rec}");
    let result = &rec["result"];
    assert_eq!(result["label"], "seg_1");
    assert_eq!(result["device_cleaned"], true);
    assert_eq!(result["summary_path"], "gray-control/artifacts/replay-seg_1/summary.json");
    assert_eq!(result["replay_manifest_path"], "gray-control/artifacts/replay-seg_1/replay.json");
    assert_eq!(result["marker_path"], "gray-control/artifacts/replay-seg_1/marker.json");
    assert_eq!(result["manifest_path"], "gray-control/artifacts/replay-seg_1/replay-manifest.json");
    assert_eq!(result["file_count"], 4);

    let pulled_raw = fs::read(h.out_dir.join("gray-control/artifacts/replay-seg_1/f300_replay_a0_960x540.raw")).unwrap();
    let expected_raw: Vec<u8> = [0x00u8, 0x01, 0x0d, 0x0a, 0xfe, 0xff]
        .iter()
        .copied()
        .cycle()
        .take(6 * 128)
        .collect();
    assert_eq!(pulled_raw, expected_raw);
    assert!(h.out_dir.join("gray-control/artifacts/replay-seg_1/marker.json").is_file());
    assert!(h.out_dir.join("gray-control/artifacts/replay-seg_1/replay-manifest.json").is_file());
    // Device segment directory was cleaned up after pull.
    let seg_dir = format!("{replay_dir}/seg_1");
    assert!(!h.read_state()["dirs"].as_array().unwrap().contains(&json!(seg_dir)));

    // 2. Trigger a refused replay action and verify clean failure + refused.json pull.
    h.send_action(&sid, "rep-2", "replay", json!({"label": "seg_refused", "timeout_seconds": 30}));
    let refused = h.wait_receipt("rep-2");
    assert_eq!(refused["status"], "failed", "{refused}");
    assert_eq!(refused["error"]["code"], "replay_refused");
    assert!(refused["error"]["message"].as_str().unwrap().contains("disk_space"));
    assert!(h.out_dir.join("gray-control/artifacts/replay-seg_refused/refused.json").is_file());

    // 3. Stop session and verify ALL extra knobs and managed replay_dir are restored/deleted.
    h.send_action(&sid, "stop-1", "stop", json!({}));
    let out = child.wait_with_output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stdout));
    let final_desc: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(final_desc["phase"], "closed");
    assert_eq!(final_desc["recovery"]["status"], "reported_complete");

    let final_state = h.read_state();
    assert!(!final_state["dirs"].as_array().unwrap().contains(&json!(replay_dir)));
    for prop in [
        "debug.vulkan.layers",
        "debug.knobs.framedump",
        "debug.knobs.framedump_dir",
        "debug.knobs.framedump_go",
        "debug.knobs.framedump_stop",
        "debug.knobs.framedump_n",
        "debug.knobs.framedump_replay",
        "debug.knobs.framedump_replay_heights",
        "debug.knobs.framedump_replay_probe",
        "debug.knobs.framedump_beauty_tone_check",
    ] {
        assert_eq!(final_state["properties"][prop], "", "property {prop} was not restored");
    }
}
