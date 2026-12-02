//! Short tab titles for the tabs this plugin created (PLG-5; handoffs/titles.py: same rule, files and calls).
use crate::display;
use crate::herdr::Herdr;
use crate::paths;
use crate::util::{dumps, g, loads, sha256_hex, truthy};
use serde_json::{json, Value};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::AsRawFd;
use std::path::PathBuf;

pub const DEFAULT_MAX: i64 = 24;

/// "HARNESS-REVIEW-20261107.a14" -> "a14"; an attempt without a dotted suffix keeps its last 8 characters.
pub fn short_attempt(attempt: &str) -> String {
    match attempt.rsplit_once('.') {
        Some((_, s)) if !s.is_empty() => s.to_string(),
        _ => {
            let c: Vec<char> = attempt.chars().collect();
            c[c.len().saturating_sub(8)..].iter().collect()
        }
    }
}

/// The title for a hand-off's tab, or None when the plugin does not own the tab. Pure.
pub fn wanted(entry: &Value, glyphs: &Value, cap: &Value) -> Option<String> {
    if !truthy(g(entry, "created_tab")) || truthy(g(entry, "adopted")) || !truthy(g(entry, "tab")) {
        return None;
    }
    let (state, _) = display::canonical(
        g(entry, "phase").as_str(),
        g(entry, "status").as_str(),
        g(entry, "ack_state").as_str(),
        None,
    );
    let cwd = if truthy(g(entry, "cwd")) { crate::util::pystr(g(entry, "cwd")) } else { String::new() };
    let base = cwd.trim_end_matches('/').rsplit('/').next().unwrap_or("").to_string();
    let noun = if !base.is_empty() {
        base
    } else if truthy(g(entry, "name")) {
        crate::util::pystr(g(entry, "name"))
    } else {
        String::new()
    };
    let cap = match cap.as_i64() {
        Some(c) if c >= 8 && !cap.is_boolean() => c as usize,
        _ => DEFAULT_MAX as usize,
    };
    let attempt = if truthy(g(entry, "attempt")) { crate::util::pystr(g(entry, "attempt")) } else { String::new() };
    let text = display::clean(&format!("{} {} {noun}", display::glyph(state, glyphs), short_attempt(&attempt)), 200);
    Some(display::cut_cells(&text, cap)) // the cap is in terminal cells: a wide (CJK) character takes two
}

fn file(attempt: &str) -> PathBuf {
    paths::private_subdir("titles").join(format!("{}.json", sha256_hex(attempt.as_bytes())))
}

fn lock_path(attempt: &str) -> PathBuf {
    file(attempt).with_extension("lock")
}

fn load(attempt: &str) -> Option<Value> {
    loads(&std::fs::read_to_string(file(attempt)).ok()?).filter(|v| v.is_object())
}

fn save(attempt: &str, rec: &Value) {
    let f = file(attempt);
    let tmp = f.with_file_name(format!(".{}.{}.tmp", f.file_name().unwrap().to_string_lossy(), std::process::id()));
    let ok = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&tmp)
        .and_then(|mut fh| std::io::Write::write_all(&mut fh, format!("{}\n", dumps(rec)).as_bytes()));
    if ok.is_ok() {
        let _ = std::fs::rename(&tmp, &f);
    } else {
        let _ = std::fs::remove_file(&tmp);
    }
}

/// Forget ownership. The lock file stays: every process must lock the same inode.
pub fn drop(attempt: &str) {
    let _ = std::fs::remove_file(file(attempt));
}

struct Lock(#[allow(dead_code)] std::fs::File);

fn locked(attempt: &str) -> Option<Lock> {
    let f = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(lock_path(attempt))
        .ok()?;
    if unsafe { libc::flock(f.as_raw_fd(), libc::LOCK_EX) } != 0 {
        return None;
    }
    Some(Lock(f))
}

fn with(rec: &Value, k: &str, v: Value) -> Value {
    let mut r = rec.clone();
    r[k] = v;
    r
}

/// Bring a hand-off's tab title in line with the config. Returns what it did.
pub fn sync(herdr: &Herdr, entry: &Value, cfg: &Value) -> Option<&'static str> {
    let attempt = if truthy(g(entry, "attempt")) { crate::util::pystr(g(entry, "attempt")) } else { String::new() };
    if !paths::cfg_b(cfg, "tab_titles", false) && !file(&attempt).exists() {
        return None; // the common case: off and never owned, no lock, no Herdr call
    }
    let _lock = locked(&attempt)?;
    sync_locked(herdr, entry, cfg, &attempt)
}

fn sync_locked(herdr: &Herdr, entry: &Value, cfg: &Value, attempt: &str) -> Option<&'static str> {
    let mut rec = load(attempt);
    if let Some(r) = &rec {
        let foreign = g(r, "attempt").as_str() != Some(attempt)
            || g(r, "tab") != g(entry, "tab")
            || !truthy(g(entry, "created_tab"))
            || truthy(g(entry, "adopted"));
        if foreign {
            drop(attempt); // a record for another tab or attempt is never acted on (M07)
            rec = None;
        }
    }
    if rec.as_ref().is_some_and(|r| truthy(g(r, "released"))) {
        return None;
    }
    if truthy(g(entry, "closed")) || g(entry, "phase").as_str() == Some("closed") {
        if rec.is_some() {
            drop(attempt);
            return Some("dropped");
        }
        return None;
    }
    // an agent that is gone may leave its tab open: that tab gets its original label back (M09)
    let on = paths::cfg_b(cfg, "tab_titles", false) && g(entry, "phase").as_str() != Some("gone");
    let want = if on {
        let gl = cfg.get("glyphs").cloned().unwrap_or(json!("ascii"));
        wanted(entry, &gl, cfg.get("tab_title_max").unwrap_or(&json!(DEFAULT_MAX)))
    } else {
        None
    };
    if want.is_none() && rec.is_none() {
        return None;
    }
    if let Some(r) = &rec {
        let set = g(r, "set");
        let same = match &want {
            Some(w) => set.as_str() == Some(w.as_str()),
            None => set.is_null(),
        };
        if same {
            return None;
        }
    }
    let tab = g(entry, "tab").as_str().unwrap_or("").to_string();
    let t = herdr.tab_get(&tab);
    if t.state == "gone" {
        drop(attempt);
        return Some("dropped");
    }
    if t.state != "live" {
        return None; // unknown: try again at the next update, the record kept
    }
    let label = g(&t.agent, "label").clone();
    if let Some(r) = &rec {
        let shown = if g(r, "set").is_null() { g(r, "original") } else { g(r, "set") };
        if label != *shown {
            // someone renamed it, even back to its original, and that decision is kept across toggles (M08)
            save(attempt, &with(r, "released", json!(true)));
            return Some("released");
        }
    }
    if rec.is_none() && !label.as_str().is_some_and(|l| !l.is_empty()) {
        return None; // no original label to give back later: the plugin does not take the tab (M09)
    }
    let rec = rec.unwrap_or_else(|| json!({"attempt": attempt, "tab": tab, "original": label, "set": null}));
    let target: Option<String> = match &want {
        Some(w) => Some(w.clone()),
        None => g(&rec, "original").as_str().map(String::from),
    };
    let label_s = label.as_str();
    if target.is_none() || target.as_deref() == label_s {
        return match want {
            None => {
                drop(attempt);
                if target.as_deref() == label_s {
                    Some("restored")
                } else {
                    None
                }
            }
            Some(w) => {
                save(attempt, &with(&rec, "set", json!(w)));
                None
            }
        };
    }
    if herdr.tab_rename(&tab, target.as_deref().unwrap_or("")).is_err() {
        return None;
    }
    match want {
        None => {
            drop(attempt);
            Some("restored")
        }
        Some(w) => {
            save(attempt, &with(&rec, "set", json!(w)));
            Some("renamed")
        }
    }
}
