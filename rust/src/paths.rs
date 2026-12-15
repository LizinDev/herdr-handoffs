//! Where the plugin keeps its files (same rules as handoffs/paths.py).
//!
//! Herdr gives plugin commands HERDR_PLUGIN_STATE_DIR and HERDR_PLUGIN_CONFIG_DIR. Outside the plugin the directories
//! are derived the way Herdr 0.9.1 does it: state_dir()/plugins/<id>, config_dir()/plugins/config/<id>.
//! HANDOFFS_STATE_DIR / HANDOFFS_CONFIG_DIR override both (tests).
use crate::util::{home, loads};
use crate::PLUGIN_ID;
use serde_json::{json, Value};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::PathBuf;

fn env(k: &str) -> Option<String> {
    std::env::var(k).ok().filter(|v| !v.is_empty())
}

fn xdg(var: &str, default: &str) -> PathBuf {
    env(var).map(PathBuf::from).unwrap_or_else(|| home().join(default))
}

/// The state directory's path, without creating it (readers: the status line, the board's live views).
pub fn state_path() -> PathBuf {
    env("HANDOFFS_STATE_DIR")
        .or_else(|| env("HERDR_PLUGIN_STATE_DIR"))
        .map(PathBuf::from)
        .unwrap_or_else(|| xdg("XDG_STATE_HOME", ".local/state").join("herdr").join("plugins").join(PLUGIN_ID))
}

/// The plugin's private state directory, mode 0700 (ledger v1 contract).
pub fn state_dir() -> PathBuf {
    let p = state_path();
    let _ = try_state_dir();
    p
}

/// state_dir(), with the error when the directory cannot be created or made private (paths.state_dir in Python).
pub fn try_state_dir() -> std::io::Result<PathBuf> {
    let p = state_path();
    std::fs::DirBuilder::new().recursive(true).mode(0o700).create(&p)?;
    let m = std::fs::metadata(&p)?;
    if m.permissions().mode() & 0o077 != 0 {
        std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o700))?;
    }
    Ok(p)
}

/// A private subdirectory of the state dir (pending/, observers/, ...), 0700.
pub fn private_subdir(name: &str) -> PathBuf {
    let d = state_dir().join(name);
    let _ = std::fs::DirBuilder::new().mode(0o700).create(&d);
    d
}

pub fn config_dir() -> PathBuf {
    env("HANDOFFS_CONFIG_DIR").or_else(|| env("HERDR_PLUGIN_CONFIG_DIR")).map(PathBuf::from).unwrap_or_else(|| {
        xdg("XDG_CONFIG_HOME", ".config").join("herdr").join("plugins").join("config").join(PLUGIN_ID)
    })
}

pub fn defaults() -> Value {
    json!({
        "briefs_dir": "~/handoffs",
        "notify": true,
        "glyphs": "ascii",
        "agent_marks": false,
        "sound": {"needs_user": "none", "completed": "none", "no_ack": "request", "limited": "request",
                  "no_report": "request", "gone": "none"},
        "settle_s": 20,
        "stable_s": 3,
        "report_grace_s": 120,
        "followup_s": 1800,
        "tick_s": 2,
        "herdr_recheck_s": 30,
        "observer_spawn": true
    })
}

/// DEFAULTS with config.json on top (a dict value updates the default dict, anything else replaces it).
pub fn config() -> Value {
    let mut cfg = defaults();
    let user = std::fs::read_to_string(config_dir().join("config.json")).ok().and_then(|t| loads(&t));
    if let (Some(Value::Object(u)), Value::Object(c)) = (user, &mut cfg) {
        for (k, v) in u {
            match (v, c.get_mut(&k)) {
                (Value::Object(vo), Some(Value::Object(co))) => {
                    for (k2, v2) in vo {
                        co.insert(k2, v2);
                    }
                }
                (v, _) => {
                    c.insert(k, v);
                }
            }
        }
    }
    cfg
}

/// cfg.get(k, default) as a number.
pub fn cfg_f(cfg: &Value, k: &str, default: f64) -> f64 {
    match cfg.get(k) {
        Some(Value::Number(n)) => n.as_f64().unwrap_or(default),
        Some(Value::Bool(b)) => {
            if *b {
                1.0
            } else {
                0.0
            }
        }
        _ => default,
    }
}

/// cfg.get(k, default) as Python truthiness.
pub fn cfg_b(cfg: &Value, k: &str, default: bool) -> bool {
    match cfg.get(k) {
        Some(v) => crate::util::truthy(v),
        None => default,
    }
}

/// The process exists and is not a zombie (an exited child nobody reaped yet still has a /proc entry).
pub fn process_alive(pid: i32) -> bool {
    let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else { return false };
    let state = stat.rfind(')').and_then(|i| stat.get(i + 2..i + 3)).unwrap_or("");
    !matches!(state, "Z" | "X" | "")
}

/// After a SIGTERM: wait (3 s at most) until the process is gone; a detached worker holds its lock until it exits.
/// True only on a confirmed exit; false when it is still running at the deadline.
pub fn wait_gone(pid: i32) -> bool {
    let end = std::time::Instant::now() + std::time::Duration::from_secs(3);
    while process_alive(pid) && std::time::Instant::now() < end {
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    !process_alive(pid)
}
