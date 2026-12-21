//! The spinner (handoffs/spin.py): animated $ho_icon / $ho_lead for every working agent (config "spinner" with
//! "agent_marks"). Herdr's state_icon never animates and Claude Code animates its title only while its pane has
//! terminal focus, so this process draws the frames: every `spinner_ms` it reports the next frame for each working
//! agent (the requests sent together) and lists the agents at most once a second; an agent that stops gets its
//! static icon back. Cost: each pane.report_metadata makes Herdr 0.9.5 schedule a full render whatever it changes
//! (PERF-20261117.a1), so frames only go to working agents and the listing is not repeated per frame. One process per user
//! (the lock and pid file the Python build uses); startup starts it; it exits when the option is turned off, after
//! `--ticks`, on SIGTERM (`spinner --stop`), or when Herdr stays unreachable.
use crate::assess::{self, FINAL};
use crate::herdr::Herdr;
use crate::ledger::Ledger;
use crate::observer::try_single;
use crate::util::{g, sha256_hex, truthy};
use crate::{display, paths, spawn_detached};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::os::unix::fs::PermissionsExt;
use std::sync::atomic::{AtomicBool, Ordering};

pub const PIDFILE: &str = "spinner.pid";
const MAX_FAILS: u32 = 10;
const LIST_S: f64 = 1.0; // agents are listed at most this often; frames in between reuse the working set

/// The frames of config "spinner": a string (one frame per character) or a list; each frame one control-free
/// character. Fewer than two: no spinner.
pub fn frames(cfg: &Value) -> Vec<String> {
    let raw: Vec<Value> = match g(cfg, "spinner") {
        Value::String(s) => s.chars().map(|c| Value::String(c.to_string())).collect(),
        Value::Array(a) => a.clone(),
        _ => return vec![],
    };
    raw.iter().filter_map(|v| v.as_str()).map(|s| display::clean(s, 1)).filter(|s| !s.is_empty()).collect()
}

pub fn enabled(cfg: &Value) -> bool {
    paths::cfg_b(cfg, "agent_marks", false) && frames(cfg).len() >= 2
}

fn interval(cfg: &Value) -> f64 {
    let v = match g(cfg, "spinner_ms") {
        Value::Number(n) => n.as_f64().unwrap_or(250.0),
        _ => 250.0,
    };
    if v.is_finite() {
        v.clamp(50.0, i32::MAX as f64) / 1000.0
    } else {
        0.25
    }
}

fn live_map(herdr: &Herdr) -> crate::error::Result<BTreeMap<String, Value>> {
    let mut m = BTreeMap::new();
    for a in herdr.agents_socket()? {
        if let Some(p) = g(&a, "pane_id").as_str().filter(|p| !p.is_empty()) {
            m.insert(p.to_string(), a.clone());
        }
    }
    Ok(m)
}

/// Put the static icon back on agents that stopped working.
fn settle(
    herdr: &Herdr,
    ledger: &Ledger,
    cfg: &Value,
    panes: &BTreeSet<String>,
    live: &BTreeMap<String, Value>,
) -> crate::error::Result<()> {
    for p in panes {
        let Some(a) = live.get(p) else { continue };
        match ledger.by_pane(p)? {
            Some(e) if !assess::is(g(&e, "phase"), &FINAL) => display::show(herdr, &e, &Value::Null),
            _ => {
                display::mark(herdr, p, a, g(cfg, "glyphs"), None, &Value::Null);
            }
        }
    }
    Ok(())
}

fn working_of(live: &BTreeMap<String, Value>) -> BTreeSet<String> {
    live.iter().filter(|(_, a)| g(a, "agent_status").as_str() == Some("working")).map(|(p, _)| p.clone()).collect()
}

/// Report frame `f` for every working pane, the requests sent together so the server can drain them in one pass.
/// Returns the first error (the others are still sent).
fn frame(
    herdr: &Herdr,
    f: &str,
    working: &BTreeSet<String>,
    live: &BTreeMap<String, Value>,
) -> crate::error::Result<()> {
    let one = |p: &String| -> crate::error::Result<()> {
        let a = &live[p];
        let name = [g(a, "name"), g(a, "agent")].into_iter().find(|v| truthy(v)).unwrap_or(&Value::Null);
        let mut toks = Map::new();
        toks.insert("ho_icon".into(), Value::String(f.to_string()));
        toks.insert("ho_lead".into(), Value::String(display::lead(f, name)));
        herdr.report_socket(p, Value::Object(toks)).map(|_| ())
    };
    if working.len() <= 1 {
        return working.iter().try_for_each(one);
    }
    let results: Vec<crate::error::Result<()>> = std::thread::scope(|sc| {
        let hs: Vec<_> = working.iter().map(|p| sc.spawn(move || one(p))).collect();
        hs.into_iter().map(|h| h.join().unwrap_or(Ok(()))).collect()
    });
    results.into_iter().collect()
}

static TERM: AtomicBool = AtomicBool::new(false);

extern "C" fn on_term(_: libc::c_int) {
    TERM.store(true, Ordering::Relaxed);
}

/// The loop: 0 (turned off, ticks done, SIGTERM, or another spinner runs) or 1 (Herdr unreachable).
pub fn run(herdr: &Herdr, ledger: &Ledger, ticks: Option<usize>) -> i32 {
    let Some(_lock) = try_single("spinner", sha256_hex(b"spinner")) else { return 0 };
    unsafe {
        libc::signal(libc::SIGTERM, on_term as extern "C" fn(libc::c_int) as *const () as libc::sighandler_t);
    }
    let pidfile = paths::state_dir().join(PIDFILE);
    let me = std::process::id();
    let _ = std::fs::write(&pidfile, format!("{me}\n"));
    let _ = std::fs::set_permissions(&pidfile, std::fs::Permissions::from_mode(0o600));
    let (mut cfg, mut checked) = (paths::config(), std::time::Instant::now());
    let (mut n, mut prev, mut fails, mut code) = (0usize, BTreeSet::new(), 0u32, 0);
    let (mut live, mut listed): (BTreeMap<String, Value>, Option<std::time::Instant>) = (BTreeMap::new(), None);
    while enabled(&cfg) && ticks.map(|t| n < t).unwrap_or(true) && !TERM.load(Ordering::Relaxed) {
        let step = (|| -> crate::error::Result<BTreeSet<String>> {
            let fresh = listed.map(|t| t.elapsed().as_secs_f64() >= LIST_S).unwrap_or(true);
            if fresh {
                live = live_map(herdr)?;
                listed = Some(std::time::Instant::now());
            }
            let working = working_of(&live);
            if fresh {
                let stopped: BTreeSet<String> = prev.difference(&working).cloned().collect();
                settle(herdr, ledger, &cfg, &stopped, &live)?; // a ledger read error is a failed step
            }
            let fr = frames(&cfg);
            let res = frame(herdr, &fr[n % fr.len()], &working, &live);
            prev = working.clone();
            res.map(|_| working)
        })();
        match step {
            Ok(_) => fails = 0,
            Err(_) => {
                listed = None;
                fails += 1;
                if fails >= MAX_FAILS {
                    code = 1;
                    break;
                }
            }
        }
        n += 1;
        if checked.elapsed().as_secs_f64() >= 2.0 {
            cfg = paths::config();
            checked = std::time::Instant::now();
        }
        let wait = if prev.is_empty() { 1.0 } else { interval(&cfg) };
        let mut slept = 0.0;
        while slept < wait && !TERM.load(Ordering::Relaxed) {
            let step = (wait - slept).min(0.05);
            std::thread::sleep(std::time::Duration::from_secs_f64(step));
            slept += step;
        }
    }
    if !prev.is_empty() {
        if let Ok(live) = live_map(herdr) {
            let _ = settle(herdr, ledger, &paths::config(), &prev, &live);
        }
    }
    if std::fs::read_to_string(&pidfile).map(|t| t.trim() == me.to_string()).unwrap_or(false) {
        let _ = std::fs::remove_file(&pidfile);
    }
    code
}

/// Start `handoffs spinner` detached when enabled (startup).
pub fn spawn(cfg: &Value) -> Option<u32> {
    if !enabled(cfg) {
        return None;
    }
    spawn_detached(&["spinner"])
}

/// Stop the recorded spinner after verifying its argv (this binary's, or the Python launcher's of the same tree).
pub fn stop() -> bool {
    let pidfile = paths::state_dir().join(PIDFILE);
    let Some(pid) = std::fs::read_to_string(&pidfile).ok().and_then(|t| t.trim().parse::<i32>().ok()) else {
        return false;
    };
    let Ok(cmdline) = std::fs::read(format!("/proc/{pid}/cmdline")) else { return false };
    let mut expected: Vec<Vec<u8>> = vec![];
    if let Some(exe) = crate::self_exe() {
        expected.push(format!("{}\0spinner", exe.display()).into_bytes());
    }
    if let Some(root) = crate::plugin_root() {
        for name in ["handoffs", "handoffs-native"] {
            expected.push(format!("{}\0spinner", root.join("bin").join(name).display()).into_bytes());
        }
    }
    if !expected.iter().any(|e| cmdline.windows(e.len()).any(|w| w == e.as_slice())) {
        return false;
    }
    unsafe {
        libc::kill(pid, libc::SIGTERM);
    }
    paths::wait_gone(pid) // it holds the lock until it has restored the icons; success only on a confirmed exit
}
