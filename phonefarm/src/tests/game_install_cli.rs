//! games install on a rooted phone, against the simulated phone in support/fake_install_adb.py (never real-device
//! data): a root install skips ColorOS's approval screens; a commit refused for policy or left waiting becomes a Magisk
//! module mounted by a reboot; a module that does not mount is removed with a reboot; and a genuine failure, or a phone
//! without root Magisk, is reported and restored.
#![cfg(unix)]
use serde_json::{json, Value};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};

static NEXT: AtomicU64 = AtomicU64::new(0);
const PACKAGE: &str = "com.example.colorosgame";
const MODULE: &str = "pf_game_com_example_colorosgame";

struct Phone {
    root: PathBuf,
    apk: Value,
    env: Vec<(&'static str, String)>,
}
impl Phone {
    fn new(env: &[(&'static str, &str)]) -> Self {
        let root = std::env::temp_dir().join(format!(
            "phonefarm-game-install-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(root.join("cache")).unwrap();
        for (name, tool) in [("adb", "adb"), ("aapt2", "aapt2")] {
            let path = root.join(name);
            std::fs::write(&path, format!("#!/bin/sh\nexec python3 {} {tool} \"$@\"\n", fake().display())).unwrap();
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        let made = Command::new("python3")
            .arg(fake())
            .args(["make-apk", root.join("cache/game.apk").to_str().unwrap(), PACKAGE, "637"])
            .output()
            .unwrap();
        assert!(made.status.success(), "{made:?}");
        let apk = serde_json::from_slice(&made.stdout).unwrap();
        let env = env.iter().map(|(k, v)| (*k, v.to_string())).collect();
        Self { root, apk, env }
    }
    fn install(&self, run: &str) -> (Value, i32) {
        let request = self.request(run);
        self.phonefarm(&["--request", request.to_str().unwrap(), "--serial", "fixture-phone", "--out",
            self.root.join(run).to_str().unwrap(), "--json"])
    }
    fn recover(&self, run: &str, into: &str) -> (Value, i32) {
        let session = self.root.join(run).join("game-deploy");
        self.phonefarm(&["recover", "--session", session.to_str().unwrap(), "--serial", "fixture-phone", "--out",
            self.root.join(into).to_str().unwrap(), "--json"])
    }
    fn request(&self, run: &str) -> PathBuf {
        let request = json!({"schema":"phonefarm/game-install-request@1","node_id":"fixture-node","game_id":"gi-pilot",
            "version":"v4","serial":"fixture-phone","mode":"apply",
            "recipe":{"schema":"phonefarm/game-install-recipe@1","package":PACKAGE,"version_code":637,
                "apk_sha256":self.apk["sha256"],"apk_asset_name":"game.apk"},
            "assets":[{"name":"game.apk","path":self.root.join("cache/game.apk"),"sha256":self.apk["sha256"],"size":self.apk["size"]}]});
        let path = self.root.join(format!("{run}.json"));
        std::fs::write(&path, request.to_string()).unwrap();
        path
    }
    fn phonefarm(&self, args: &[&str]) -> (Value, i32) {
        let mut command = Command::new(env!("CARGO_BIN_EXE_phonefarm"));
        command
            .arg("game-deploy")
            .args(args)
            .current_dir(&self.root)
            .env("ADB_BIN", self.root.join("adb"))
            .env("AAPT2_BIN", self.root.join("aapt2"))
            .env("PF_FAKE_PHONE", self.root.join("phone"))
            .env("PHONEFARM_LEASE_DIR", self.root.join("leases"))
            .env("PHONEFARM_STATE_DIR", self.root.join("state"))
            .env("DEVLOCK_DIR", self.root.join("legacy"))
            .env("DEVLOCK_BIN", Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap().join("tools/devlock"))
            .env("PHONEFARM_LEASE_TIMEOUT_MS", "1000")
            .env("PHONEFARM_INSTALL_COMMIT_WAIT_MS", "1500")
            .env("PHONEFARM_INSTALL_BOOT_WAIT_MS", "4000");
        for key in ["DEVLOCK_INSTANCE_ID", "PF_JOB_ID", "PF_JOB_LEASE_DIR", "PF_JOB_OUT", "PF_RECOVERY_OUT", "PF_RUNTIME_REPORT"] {
            command.env_remove(key);
        }
        for (key, value) in &self.env {
            command.env(key, value);
        }
        let output = command.output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let report = stdout
            .lines()
            .rev()
            .find_map(|line| serde_json::from_str::<Value>(line).ok())
            .unwrap_or_else(|| panic!("no report: {stdout} {}", String::from_utf8_lossy(&output.stderr)));
        (report, output.status.code().unwrap())
    }
    fn file(&self, path: &str) -> PathBuf {
        self.root.join("phone").join(path)
    }
    fn log(&self, tool: &str) -> String {
        std::fs::read_to_string(self.file(&format!("{tool}.log"))).unwrap_or_default()
    }
    fn reboots(&self) -> u64 {
        let state: Value = serde_json::from_str(&std::fs::read_to_string(self.file("state.json")).unwrap()).unwrap();
        state["reboots"].as_u64().unwrap_or(0)
    }
    fn stage_left(&self) -> bool {
        std::fs::read_dir(self.file("data/local/tmp")).unwrap().any(|e| {
            e.unwrap().file_name().to_string_lossy().starts_with("pf-install-")
        })
    }
}
impl Drop for Phone {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}
fn fake() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/support/fake_install_adb.py")
}

#[test]
fn a_root_install_skips_the_approval_screens_a_shell_install_waits_on() {
    let phone = Phone::new(&[("PF_FAKE_ROOT", "1"), ("PF_FAKE_COMMIT", "root_only")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (0, Some("committed")), "{report}");
    assert_eq!(report["installed"]["method"], "package_installer_root");
    assert_eq!(report["installed"]["apk_path"], format!("/data/app/{PACKAGE}/base.apk"));
    assert_eq!(report["installer"]["root"], true);
    assert_eq!(report["checks"]["installer"]["magisk_version"], "30700");
    assert_eq!(report["recovery"]["status"], "verified");
    assert!(phone.log("pm").contains("uid=0 install-commit 1"), "the commit runs as root");
    assert!(!phone.log("pm").contains("uid=2000 install-"));
    assert_eq!(phone.reboots(), 0);
    assert!(!phone.stage_left());
}

#[test]
fn a_commit_left_waiting_is_abandoned_and_the_apk_installed_as_a_magisk_module() {
    let phone = Phone::new(&[("PF_FAKE_ROOT", "1"), ("PF_FAKE_COMMIT", "waits")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (0, Some("committed")), "{report}");
    let installed = &report["installed"];
    assert_eq!(installed["method"], "magisk_module");
    assert_eq!(installed["apk_path"], format!("/system/app/{MODULE}/base.apk"));
    assert_eq!(installed["version_code"], 637);
    assert_eq!(installed["apk_sha256"], phone.apk["sha256"]);
    assert_eq!(installed["module"]["uninstall"], format!("su -c 'touch /data/adb/modules/{MODULE}/remove', then reboot"));
    assert_eq!(report["installer"]["abandoned"], true);
    assert!(report["installer"]["commit_outcome"].as_str().unwrap().contains("abandoned"), "{report}");
    let module = phone.file(&format!("data/adb/modules/{MODULE}"));
    let prop = std::fs::read_to_string(module.join("module.prop")).unwrap();
    assert!(prop.starts_with(&format!("id={MODULE}\nname=gi-pilot v4\nversion=637\nversionCode=637\n")), "{prop}");
    assert!(module.join(format!("system/app/{MODULE}/lib/arm64/libgame.so")).exists(), "the phone's first ABI");
    assert!(!module.join(format!("system/app/{MODULE}/lib/arm")).exists());
    assert_eq!(phone.reboots(), 1);
    assert!(phone.log("pm").contains("uid=0 install-abandon 1"));
    assert!(phone.log("am").contains("force-stop com.oplus.appdetail"), "its install screens are closed");
    assert!(!phone.stage_left());

    // Installing it again names the module and how to uninstall it.
    let (again, code) = phone.install("again");
    assert_eq!(code, 2);
    assert!(again["error"].as_str().unwrap().contains(&format!("installed by the Magisk module {MODULE}: uninstall it with `su -c 'touch /data/adb/modules/{MODULE}/remove'` and a reboot")), "{again}");
}

#[test]
fn a_policy_refusal_becomes_a_module_but_a_genuine_failure_or_no_magisk_is_reported_and_restored() {
    let phone = Phone::new(&[("PF_FAKE_ROOT", "1"), ("PF_FAKE_COMMIT", "refused")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["installed"]["method"].as_str()), (0, Some("magisk_module")), "{report}");
    assert!(report["installer"]["commit_outcome"].as_str().unwrap().contains("-99"));

    let phone = Phone::new(&[("PF_FAKE_ROOT", "1"), ("PF_FAKE_COMMIT", "storage")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (2, Some("restored")), "{report}");
    assert!(report["error"].as_str().unwrap().contains("refused the APK (INSUFFICIENT_STORAGE)"), "{report}");
    assert!(!phone.file(&format!("data/adb/modules/{MODULE}")).exists());
    assert!(!phone.stage_left());

    let phone = Phone::new(&[("PF_FAKE_COMMIT", "refused")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (2, Some("restored")), "{report}");
    assert!(report["error"].as_str().unwrap().contains("no root Magisk"), "{report}");
    assert_eq!(report["installer"]["root"], false);
    assert!(!phone.stage_left());
}

#[test]
fn a_module_that_does_not_mount_is_removed_with_a_reboot() {
    let phone = Phone::new(&[("PF_FAKE_ROOT", "1"), ("PF_FAKE_COMMIT", "waits"), ("PF_FAKE_MOUNT", "broken")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (2, Some("restored")), "{report}");
    assert!(report["error"].as_str().unwrap().contains("did not appear after the module reboot"), "{report}");
    assert_eq!(report["checks"]["module_removed"]["id"], MODULE);
    assert!(!phone.file(&format!("data/adb/modules/{MODULE}")).exists());
    assert_eq!(phone.reboots(), 2, "one to mount the module, one to remove it");
    assert!(!phone.stage_left());
}

#[test]
fn a_phone_still_away_after_the_module_reboot_is_recovered_once_it_is_back() {
    let phone = Phone::new(&[("PF_FAKE_ROOT", "1"), ("PF_FAKE_COMMIT", "waits"), ("PF_FAKE_STAY_OFFLINE", "1")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (2, Some("recovery_required")), "{report}");
    assert!(report["error"].as_str().unwrap().contains("not back from the module reboot; run recovery once it has booted"), "{report}");
    std::fs::remove_file(phone.file("offline")).unwrap();
    let (report, code) = phone.recover("install", "recovery");
    assert_eq!((code, report["phase"].as_str()), (0, Some("committed")), "{report}");
    assert_eq!(report["installed"]["method"], "magisk_module");
    assert_eq!(report["recovery"]["status"], "verified");
    assert_eq!(phone.reboots(), 1);
    assert!(!phone.stage_left());
}

#[test]
fn root_without_binder_services_uses_shell_for_pm_and_succeeds() {
    // Simulates a rooted phone whose su context (e.g. u:r:kernel:s0) cannot see binder services:
    // `su -c 'id -u'` returns 0, `su -c 'service check package'` prints `not found`, and `su -c 'pm ...'`
    // fails; system-service commands (`pm`) must run as shell user (uid=2000) and succeed.
    let phone = Phone::new(&[("PF_FAKE_ROOT", "1"), ("PF_FAKE_ROOT_NO_BINDER", "1")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (0, Some("committed")), "{report}");
    assert_eq!(report["installer"]["root"], true);
    assert_eq!(report["installer"]["pm_root"], false);
    assert_eq!(report["installed"]["method"], "package_installer");
    assert_eq!(report["recovery"]["status"], "verified");
    assert!(phone.log("service").contains("uid=0 check package"), "root binder visibility was checked");
    assert!(phone.log("pm").contains("uid=2000 install-create"), "pm fell back to shell user");
    assert!(!phone.log("pm").contains("uid=0 install-"), "pm must not run as root without binder access");
    assert!(!phone.stage_left());
}

#[test]
fn failed_install_create_settles_cleanly_and_recovers_legacy_session() {
    // Fresh non-zero install-create failure settles immediately (not recovery_required) and cleans stage.
    let phone = Phone::new(&[("PF_FAKE_CREATE_FAIL", "1")]);
    let (report, code) = phone.install("install");
    assert_eq!((code, report["phase"].as_str()), (2, Some("restored")), "{report}");
    assert_eq!(report["recovery"]["status"], "verified");
    assert!(report["installer"]["session_id"].is_null());
    assert!(!phone.stage_left());

    // Simulate a pre-fix recovery_required session (create_attempted=true, session_id=null, no create_rejected)
    // whose journal recorded install_create exiting non-zero, and verify `game-deploy recover` settles it.
    let legacy_dir = phone.root.join("legacy-run/game-deploy");
    std::fs::create_dir_all(&legacy_dir).unwrap();
    let boot_id = std::fs::read_to_string(phone.file("proc/sys/kernel/random/boot_id")).unwrap();
    let boot_id = boot_id.trim().to_string();
    let token = "legacytok01";
    let stage = phone.file(&format!("data/local/tmp/pf-install-{token}"));
    std::fs::create_dir_all(&stage).unwrap();
    std::fs::write(stage.join(".phonefarm-owner"), format!("{token}\n")).unwrap();
    std::fs::write(stage.join("base.apk"), b"dummy").unwrap();
    let req: Value = serde_json::from_str(&std::fs::read_to_string(phone.request("legacy-req")).unwrap()).unwrap();
    let legacy_state = json!({
        "schema": "phonefarm/game-install-session@1",
        "request": req,
        "token": token,
        "boot_id": boot_id,
        "phase": "applying",
        "stage_attempted": true,
        "write_pending": null,
        "transport_uncertain": false,
        "create_attempted": true,
        "session_id": null,
        "session_abandoned": false,
        "commit_attempted": false,
        "commit_confirmed": false,
        "checks": {},
        "source_session": null,
        "root": true,
        "magisk": false
    });
    std::fs::write(legacy_dir.join("session.json"), legacy_state.to_string()).unwrap();
    std::fs::write(
        legacy_dir.join("12345-000012.stdout"),
        format!("cmd: Can't find service: package\n\nPF_GAME_DEPLOY_EXIT:{token}:12:255\n"),
    )
    .unwrap();
    std::fs::write(
        legacy_dir.join("journal.jsonl"),
        concat!(
            "{\"at\":\"2026-12-14T00:00:00Z\",\"operation\":\"install_create\",\"event\":\"start\"}\n",
            "{\"at\":\"2026-12-14T00:00:01Z\",\"operation\":\"install_create\",\"event\":\"exit\",\"code\":0,\"stdout\":\"12345-000012.stdout\"}\n"
        ),
    )
    .unwrap();
    let (rec, rec_code) = phone.recover("legacy-run", "legacy-recovery");
    assert_eq!((rec_code, rec["phase"].as_str()), (0, Some("restored")), "{rec}");
    assert_eq!(rec["recovery"]["status"], "verified");
    assert!(!phone.stage_left());

    // Match the exact production legacy journal shape:
    // - `journal.jsonl` recorded `Option<&OsStr>` as `{"Unix": [bytes...]}` with local adb `code: 0`
    // - stdout filename sequence (`000018`) differs from marker sequence (`16`) because earlier raw
    //   `adb push` calls did not emit a shell marker
    // - remote `pm install-create` exit code (`20`) is in the token-tagged marker line
    // Also verify chained recovery (a prior failed recover dir without `journal.jsonl`, pointing
    // via `source_session` back to the original session dir) settles cleanly.
    let osstr_dir = phone.root.join("osstr-run/game-deploy");
    std::fs::create_dir_all(&osstr_dir).unwrap();
    let osstr_token = "987654-1700000000000000000";
    let osstr_stage = phone.file(&format!("data/local/tmp/pf-install-{osstr_token}"));
    std::fs::create_dir_all(&osstr_stage).unwrap();
    std::fs::write(osstr_stage.join(".phonefarm-owner"), format!("{osstr_token}\n")).unwrap();
    std::fs::write(osstr_stage.join("base.apk"), b"dummy").unwrap();
    let mut osstr_state = legacy_state.clone();
    osstr_state["token"] = json!(osstr_token);
    std::fs::write(osstr_dir.join("session.json"), osstr_state.to_string()).unwrap();
    let stdout_name = "987654-000018.stdout";
    std::fs::write(
        osstr_dir.join(stdout_name),
        format!("cmd: Can't find service: package\n\nPF_GAME_DEPLOY_EXIT:{osstr_token}:16:20\n"),
    )
    .unwrap();
    let unix_bytes: Vec<u8> = stdout_name.as_bytes().to_vec();
    let osstr_journal = format!(
        "{}\n{}\n",
        json!({"at":"2026-12-14T00:00:00Z","operation":"install_create","event":"start"}),
        json!({"at":"2026-12-14T00:00:01Z","operation":"install_create","event":"exit","code":0,"stdout":{"Unix":unix_bytes}}),
    );
    std::fs::write(osstr_dir.join("journal.jsonl"), osstr_journal).unwrap();

    // First verify chained recover from a prior failed recover directory (no journal.jsonl here).
    let chained_dir = phone.root.join("osstr-prev-recover/game-deploy");
    std::fs::create_dir_all(&chained_dir).unwrap();
    let mut chained_state = osstr_state.clone();
    chained_state["source_session"] = json!(osstr_dir.to_string_lossy());
    std::fs::write(chained_dir.join("session.json"), chained_state.to_string()).unwrap();
    let (chained_rec, chained_code) = phone.recover("osstr-prev-recover", "osstr-chained-recovery");
    assert_eq!((chained_code, chained_rec["phase"].as_str()), (0, Some("restored")), "{chained_rec}");
    assert_eq!(chained_rec["recovery"]["status"], "verified");
    assert!(!phone.stage_left());

    // Direct recover on the OsStr-journaled original session also succeeds.
    let (osstr_rec, osstr_code) = phone.recover("osstr-run", "osstr-direct-recovery");
    assert_eq!((osstr_code, osstr_rec["phase"].as_str()), (0, Some("restored")), "{osstr_rec}");
    assert_eq!(osstr_rec["recovery"]["status"], "verified");

    // Conversely, if recorded stdout shows rc=0 without a parseable session ID, recovery stays required.
    let ambig_dir = phone.root.join("ambig-run/game-deploy");
    std::fs::create_dir_all(&ambig_dir).unwrap();
    let ambig_token = "ambigtok02";
    let ambig_stage = phone.file(&format!("data/local/tmp/pf-install-{ambig_token}"));
    std::fs::create_dir_all(&ambig_stage).unwrap();
    std::fs::write(ambig_stage.join(".phonefarm-owner"), format!("{ambig_token}\n")).unwrap();
    let mut ambig_state = legacy_state.clone();
    ambig_state["token"] = json!(ambig_token);
    std::fs::write(ambig_dir.join("session.json"), ambig_state.to_string()).unwrap();
    std::fs::write(
        ambig_dir.join("12345-000012.stdout"),
        format!("unexpected output\n\nPF_GAME_DEPLOY_EXIT:{ambig_token}:12:0\n"),
    )
    .unwrap();
    std::fs::write(
        ambig_dir.join("journal.jsonl"),
        concat!(
            "{\"at\":\"2026-12-14T00:00:00Z\",\"operation\":\"install_create\",\"event\":\"start\"}\n",
            "{\"at\":\"2026-12-14T00:00:01Z\",\"operation\":\"install_create\",\"event\":\"exit\",\"code\":0,\"stdout\":\"12345-000012.stdout\"}\n"
        ),
    )
    .unwrap();
    let (ambig_rec, ambig_code) = phone.recover("ambig-run", "ambig-recovery");
    assert_eq!((ambig_code, ambig_rec["phase"].as_str()), (2, Some("recovery_required")), "{ambig_rec}");
    assert_eq!(ambig_rec["recovery"]["status"], "required");
}

#[test]
fn honor_three_screen_packageinstaller_prompts_are_confirmed_via_uiautomator_only_when_focused() {
    // End-to-end HONOR sideload flow: root without binder services falls back to shell `pm`,
    // `pm install-commit` waits while com.android.packageinstaller shows three screens, and
    // phonefarm confirms each screen via uiautomator dump + bounds center until commit succeeds.
    let phone = Phone::new(&[
        ("PF_FAKE_ROOT", "1"),
        ("PF_FAKE_ROOT_NO_BINDER", "1"),
        ("PF_FAKE_COMMIT", "honor_ui"),
        ("PF_FAKE_HONOR_UI", "1"),
        ("PHONEFARM_INSTALL_COMMIT_WAIT_MS", "15000"),
    ]);
    let (report, code) = phone.install("honor-install");
    assert_eq!((code, report["phase"].as_str()), (0, Some("committed")), "{report}");
    assert_eq!(report["installer"]["pm_root"], false);
    assert_eq!(report["installed"]["status"], "verified");
    assert_eq!(report["installed"]["method"], "package_installer");
    let reasons: Vec<&str> = report["checks"]["installer_ui"]
        .as_array()
        .expect("installer_ui audit trail")
        .iter()
        .filter_map(|v| v["reason"].as_str())
        .collect();
    assert_eq!(
        reasons,
        vec![
            "honor_unknown_source_continue",
            "honor_icp_acknowledge",
            "honor_detail_checkbox",
            "honor_detail_continue_install",
        ]
    );
    assert!(!phone.stage_left());

    // Foreground window guard: if another app is focused, uiautomator dump & input tap must not fire.
    let guarded = Phone::new(&[
        ("PF_FAKE_COMMIT", "honor_ui"),
        ("PF_FAKE_HONOR_UI", "wrong_focus"),
    ]);
    let (g_report, g_code) = guarded.install("guarded-install");
    assert_eq!((g_code, g_report["phase"].as_str()), (2, Some("restored")), "{g_report}");
    assert!(guarded.log("input").is_empty(), "must never tap when foreground is not com.android.packageinstaller");
    assert!(guarded.log("uiautomator").is_empty(), "must not dump UI when foreground is not com.android.packageinstaller");
}
