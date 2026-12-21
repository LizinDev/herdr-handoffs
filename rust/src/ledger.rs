//! Hand-off ledger v1 (PLAN §3): one append-only JSONL file, one JSON object per atomic append. Same file, records,
//! fold and lock as handoffs/ledger.py, so the Python and native plugins can share one ledger:
//!
//! Path: ${XDG_STATE_HOME:-~/.local/state}/herdr/plugins/agent.handoffs/handoffs-ledger.v1.jsonl, mode 0600, its
//! directory 0700. Every record carries {"schema": 1, "seq", "ts", "event", "attempt"}; events created, status,
//! prompt_attempt, prompted, phase, usage. The prompt text never enters the file (only its sha256). Readers skip
//! corrupt/partial lines and unknown schemas and count them (`stats`). Appends hold an exclusive flock on the sibling
//! `.lock` file (the same lock file the Python package uses), so `seq` is monotonic across processes of both.
use crate::error::{Error, Result};
use crate::paths;
use crate::util::{dumps_utf8, g, now_iso, obj, sha256_hex, sha256_v, Obj};
use regex::Regex;
use serde_json::{json, Value};
use std::cell::{Cell, RefCell};
use std::io::{Read, Seek, SeekFrom};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

pub const SCHEMA: i64 = 1;
pub const FILENAME: &str = "handoffs-ledger.v1.jsonl";
pub const V0_FILENAME: &str = "ledger.jsonl";
pub const PHASES: [&str; 10] = [
    "created",
    "startup_blocked",
    "working",
    "needs_user",
    "limited",
    "no_ack",
    "no_report",
    "completed",
    "gone",
    "closed",
];
pub const EVENTS: [&str; 6] = ["created", "status", "prompt_attempt", "prompted", "phase", "usage"];
pub const REQUIRED: [&str; 13] = [
    "attempt",
    "kind",
    "name",
    "pane_id",
    "tab_id",
    "workspace_id",
    "cwd",
    "brief_path",
    "report_path",
    "ack",
    "created_tab",
    "prompt_sha256",
    "created_at",
];
pub const ATTEMPT_PATTERN: &str = "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$";

pub fn attempt_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\z").unwrap())
}

pub fn valid_attempt(a: &str) -> bool {
    attempt_re().is_match(a)
}

pub struct Ledger {
    pub path: PathBuf,
    pub stats: RefCell<Value>,
    depth: Cell<u32>,
    lock_fd: RefCell<Option<std::fs::File>>,
    /// a read error is an Error::Ledger, not an empty ledger (see open)
    strict: bool,
}

fn fresh_stats() -> Value {
    json!({"corrupt": 0, "unsupported": 0, "partial_tail": false})
}

fn flock(fd: i32, op: i32) -> bool {
    unsafe { libc::flock(fd, op) == 0 }
}

impl Ledger {
    pub fn new() -> Ledger {
        Ledger::at(paths::state_dir().join(FILENAME))
    }

    /// The ledger of a CLI command, checked: an error when the state directory cannot be created or the ledger
    /// exists but cannot be read (a missing ledger is an empty one), here and at every later read. Ledger::new()
    /// alone reads such a ledger as empty (Herdr's event hook must never fail on it).
    pub fn open() -> Result<Ledger> {
        let reason = crate::util::os_reason;
        let dir = paths::try_state_dir().map_err(|e| {
            Error::Ledger(format!("cannot use the state directory {}: {}", paths::state_path().display(), reason(&e)))
        })?;
        let led = Ledger { strict: true, ..Ledger::at(dir.join(FILENAME)) };
        let readable = match std::fs::File::open(&led.path) {
            // File::open succeeds on a directory, open(2) for reading in Python does not
            Ok(f) if f.metadata().map(|m| m.is_dir()).unwrap_or(false) => {
                Err(std::io::Error::from_raw_os_error(libc::EISDIR))
            }
            Ok(_) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(e),
        };
        readable.map_err(|e| led.read_error(&e))?;
        Ok(led)
    }

    fn read_error(&self, e: &std::io::Error) -> Error {
        Error::Ledger(format!("cannot read the ledger {}: {}", self.path.display(), crate::util::os_reason(e)))
    }

    /// A failed read: an empty ledger when tolerant or the file is missing, else the error.
    fn unread<T: Default>(&self, e: std::io::Error) -> Result<T> {
        if self.strict && e.kind() != std::io::ErrorKind::NotFound {
            return Err(self.read_error(&e));
        }
        Ok(T::default())
    }

    pub fn at(path: PathBuf) -> Ledger {
        Ledger {
            path,
            stats: RefCell::new(fresh_stats()),
            depth: Cell::new(0),
            lock_fd: RefCell::new(None),
            strict: false,
        }
    }

    // ---- writing ---------------------------------------------------------------------------------------------

    /// Exclusive, re-entrant lock shared by every process that writes this ledger.
    pub fn locked<T>(&self, f: impl FnOnce() -> Result<T>) -> Result<T> {
        if self.depth.get() > 0 {
            self.depth.set(self.depth.get() + 1);
            let r = f();
            self.depth.set(self.depth.get() - 1);
            return r;
        }
        let mut lp = self.path.clone().into_os_string();
        lp.push(".lock");
        let file =
            std::fs::OpenOptions::new().read(true).write(true).create(true).truncate(false).mode(0o600).open(&lp);
        let file =
            file.map_err(|e| Error::Ledger(format!("cannot open the ledger lock {}: {e}", lp.to_string_lossy())))?;
        loop {
            if flock(file.as_raw_fd(), libc::LOCK_EX) {
                break;
            }
            let e = std::io::Error::last_os_error();
            if e.kind() != std::io::ErrorKind::Interrupted {
                return Err(Error::Ledger(format!("cannot lock the ledger: {e}")));
            }
        }
        *self.lock_fd.borrow_mut() = Some(file);
        self.depth.set(1);
        let r = f();
        self.depth.set(0);
        if let Some(file) = self.lock_fd.borrow_mut().take() {
            flock(file.as_raw_fd(), libc::LOCK_UN);
        }
        r
    }

    /// (last seq, file ends with a newline) from the end of the file.
    /// Strict: a read error is returned (a guessed seq could repeat one already written).
    fn tail(&self) -> Result<(i64, bool)> {
        let mut chunk = Vec::new();
        let read = std::fs::File::open(&self.path).and_then(|mut f| {
            let size = f.seek(SeekFrom::End(0))?;
            f.seek(SeekFrom::Start(size.saturating_sub(65536)))?;
            f.read_to_end(&mut chunk)?;
            Ok(size)
        });
        let size = match read {
            Ok(size) => size,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok((0, true)),
            Err(e) => return Err(self.read_error(&e)),
        };
        let newline = chunk.is_empty() || chunk.ends_with(b"\n");
        for line in chunk.split(|&b| b == b'\n').rev() {
            let Ok(t) = std::str::from_utf8(line) else { continue };
            if let Some(Value::Object(r)) = crate::util::loads(t) {
                if let Some(Value::Number(n)) = r.get("seq") {
                    if let Some(i) = n.as_i64() {
                        return Ok((i, newline));
                    }
                }
            }
        }
        if size > 65536 {
            let m = self.records()?.iter().filter_map(|r| g(r, "seq").as_i64()).max().unwrap_or(0);
            return Ok((m, newline));
        }
        Ok((0, newline))
    }

    /// Append one record. `fields` keep their order after the five fixed keys; `ts` None = now.
    pub fn append(&self, event: &str, attempt: &str, ts: Option<String>, fields: Vec<(&str, Value)>) -> Result<Value> {
        if !EVENTS.contains(&event) {
            return Err(Error::Ledger(format!("unknown ledger event {}", crate::util::pyrepr_str(event))));
        }
        if !valid_attempt(attempt) {
            return Err(Error::Ledger(format!("invalid attempt ID {}", crate::util::pyrepr_str(attempt))));
        }
        let get = |k: &str| fields.iter().find(|(f, _)| *f == k).map(|(_, v)| v);
        if event == "phase" {
            let ok = get("phase").and_then(|v| v.as_str()).map(|p| PHASES.contains(&p)).unwrap_or(false);
            if !ok {
                return Err(Error::Ledger(format!(
                    "unknown phase {}",
                    crate::util::pyrepr(get("phase").unwrap_or(&Value::Null))
                )));
            }
        }
        if event == "created" {
            let missing: Vec<String> = REQUIRED
                .iter()
                .filter(|k| **k != "attempt" && get(k).is_none())
                .map(|k| crate::util::pyrepr_str(k))
                .collect();
            if !missing.is_empty() {
                return Err(Error::Ledger(format!("created record lacks [{}]", missing.join(", "))));
            }
        }
        if get("prompt").is_some() {
            return Err(Error::Ledger("the prompt text never enters the ledger (store prompt_sha256)".into()));
        }
        self.locked(|| {
            let (seq, newline) = self.tail()?;
            let mut rec = Obj::new();
            rec.insert("schema".into(), json!(SCHEMA));
            rec.insert("seq".into(), json!(seq + 1));
            rec.insert("ts".into(), Value::String(ts.filter(|t| !t.is_empty()).unwrap_or_else(now_iso)));
            rec.insert("event".into(), json!(event));
            rec.insert("attempt".into(), json!(attempt));
            for (k, v) in fields {
                rec.insert(k.to_string(), v);
            }
            let rec = Value::Object(rec);
            let line = format!("{}{}\n", if newline { "" } else { "\n" }, dumps_utf8(&rec));
            let f = std::fs::OpenOptions::new().append(true).create(true).mode(0o600).open(&self.path);
            match f {
                Ok(mut f) => {
                    let _ = f.set_permissions(std::fs::Permissions::from_mode(0o600));
                    use std::io::Write;
                    // one write(2) of the whole line, like os.write in the Python package
                    f.write_all(line.as_bytes()).map_err(|e| Error::Ledger(format!("ledger write: {e}")))?;
                    Ok(rec)
                }
                Err(e) => Err(Error::Ledger(format!("ledger open {}: {e}", self.path.display()))),
            }
        })
    }

    // ---- reading ---------------------------------------------------------------------------------------------

    /// Strict: a read error other than a missing file is an error (an empty ledger would make every lookup a false
    /// "not found").
    pub fn records(&self) -> Result<Vec<Value>> {
        let mut stats = fresh_stats();
        let raw = match std::fs::read(&self.path) {
            Ok(r) => r,
            Err(e) => {
                *self.stats.borrow_mut() = stats;
                return self.unread(e);
            }
        };
        let lines: Vec<&[u8]> = raw.split(|&b| b == b'\n').collect();
        let last_nonblank = lines.last().map(|l| !trim_bytes(l).is_empty()).unwrap_or(false);
        stats["partial_tail"] = json!(last_nonblank);
        let (mut corrupt, mut unsupported) = (0, 0);
        let mut out = vec![];
        for line in lines {
            if trim_bytes(line).is_empty() {
                continue;
            }
            let r = std::str::from_utf8(line).ok().and_then(crate::util::loads);
            let Some(r) = r else {
                corrupt += 1;
                continue;
            };
            let ev_ok = g(&r, "event").as_str().map(|e| EVENTS.contains(&e)).unwrap_or(false);
            if !r.is_object() || !crate::util::truthy(g(&r, "attempt")) || !ev_ok {
                corrupt += 1;
                continue;
            }
            if crate::util::num(g(&r, "schema")) != Some(SCHEMA as f64) {
                unsupported += 1;
                continue;
            }
            if !r["attempt"].is_string()
                || !r["seq"].is_i64()
                || !r["ts"].is_string()
                || (r["event"] == "phase" && !r["phase"].as_str().is_some_and(|p| PHASES.contains(&p)))
            {
                corrupt += 1;
                continue;
            }
            out.push(r);
        }
        stats["corrupt"] = json!(corrupt);
        stats["unsupported"] = json!(unsupported);
        *self.stats.borrow_mut() = stats;
        Ok(out)
    }

    /// attempt -> folded view, oldest first (see handoffs/ledger.py Ledger.entries).
    pub fn entries(&self) -> Result<Vec<(String, Value)>> {
        self.entries_until(None)
    }

    /// entries() as they were after the record `until` (every record when None).
    pub fn entries_until(&self, until: Option<i64>) -> Result<Vec<(String, Value)>> {
        let mut out: Vec<(String, Value)> = vec![];
        let mut idx: std::collections::HashMap<String, usize> = Default::default();
        for r in self.records()? {
            if until.is_some_and(|u| g(&r, "seq").as_i64().unwrap_or(0) > u) {
                continue;
            }
            let a = attempt_key(&r);
            let ev = g(&r, "event").as_str().unwrap_or("");
            let seq = g(&r, "seq").clone();
            let ts = g(&r, "ts").clone();
            if ev == "created" {
                if idx.contains_key(&a) {
                    continue;
                }
                let mut e = Obj::new();
                if let Value::Object(m) = &r {
                    for (k, v) in m {
                        if !["schema", "seq", "ts", "event"].contains(&k.as_str()) {
                            e.insert(k.clone(), v.clone());
                        }
                    }
                }
                for (k, src) in [
                    ("pane", "pane_id"),
                    ("tab", "tab_id"),
                    ("workspace", "workspace_id"),
                    ("brief", "brief_path"),
                    ("report", "report_path"),
                ] {
                    e.insert(k.into(), g(&r, src).clone());
                }
                let extra = json!({
                    "phase": "created", "detail": "", "phase_seq": seq, "phase_ts": ts, "ack_state": null,
                    "prompted_at": null, "prompt_attempts": 0, "status": null, "status_ts": null,
                    "idle_since": null, "history": [[seq, ts, "created", ""]], "usage": null, "closed": false,
                    "last_seq": seq, "session": null
                });
                if let Value::Object(x) = extra {
                    for (k, v) in x {
                        e.insert(k, v);
                    }
                }
                idx.insert(a.clone(), out.len());
                out.push((a, Value::Object(e)));
                continue;
            }
            let Some(&i) = idx.get(&a) else { continue };
            let e = &mut out[i].1;
            e["last_seq"] = seq.clone();
            match ev {
                "phase" => {
                    let detail = r.get("detail").cloned().unwrap_or(json!(""));
                    let phase = g(&r, "phase").clone();
                    hist_push(e, json!([seq, ts, phase, detail]));
                    e["phase"] = phase.clone();
                    e["detail"] = detail;
                    e["phase_seq"] = seq;
                    e["phase_ts"] = ts;
                    e["ack_state"] = g(&r, "ack_state").clone();
                    if phase.as_str() == Some("closed") {
                        e["closed"] = json!(true);
                    }
                }
                "status" => {
                    let st = g(&r, "status").clone();
                    let idle = |v: &Value| matches!(v.as_str(), Some("idle") | Some("done"));
                    if idle(&st) && !idle(&e["status"]) {
                        e["idle_since"] = ts.clone();
                    } else if !idle(&st) {
                        e["idle_since"] = Value::Null;
                    }
                    e["status"] = st;
                    e["status_ts"] = ts;
                    let sess = g(&r, "agent_session");
                    if sess.is_object() && crate::util::truthy(g(sess, "value")) {
                        e["session"] = sess.clone();
                    }
                }
                "prompt_attempt" => {
                    let n = e["prompt_attempts"].as_i64().unwrap_or(0);
                    e["prompt_attempts"] = json!(n + 1);
                }
                "prompted" => {
                    for k in ["status", "status_ts", "idle_since"] {
                        e[k] = Value::Null;
                    }
                    if !crate::util::truthy(&e["prompted_at"]) {
                        e["prompted_at"] = ts.clone();
                    }
                    hist_push(e, json!([seq, ts, "working", "prompted"]));
                    e["phase"] = json!("working");
                    e["detail"] = json!("prompted");
                    e["phase_seq"] = seq;
                    e["phase_ts"] = ts;
                }
                "usage" => {
                    let mut u = Obj::new();
                    if let Value::Object(m) = &r {
                        for (k, v) in m {
                            if !["schema", "seq", "ts", "event", "attempt"].contains(&k.as_str()) {
                                u.insert(k.clone(), v.clone());
                            }
                        }
                    }
                    e["usage"] = Value::Object(u);
                }
                _ => {}
            }
        }
        Ok(out)
    }

    pub fn entry(&self, attempt: &str) -> Result<Option<Value>> {
        self.entry_until(attempt, None)
    }

    /// The entry of `attempt` as it was after the record `until`: the hand-off a watch result describes.
    pub fn entry_until(&self, attempt: &str, until: Option<i64>) -> Result<Option<Value>> {
        Ok(self.entries_until(until)?.into_iter().find(|(a, _)| a == attempt).map(|(_, e)| e))
    }

    pub fn open_entries(&self) -> Result<Vec<Value>> {
        Ok(self.entries()?.into_iter().map(|(_, e)| e).filter(|e| !closed(e)).collect())
    }

    pub fn attempts(&self) -> Result<std::collections::HashSet<String>> {
        Ok(self.entries()?.into_iter().map(|(a, _)| a).collect())
    }

    /// By attempt ID, agent name or pane ID; the newest open entry wins, then the newest closed one.
    pub fn find(&self, key: &str) -> Result<Option<Value>> {
        let ents: Vec<Value> = self.entries()?.into_iter().map(|(_, e)| e).collect();
        let open: Vec<&Value> = ents.iter().filter(|e| !closed(e)).collect();
        let all: Vec<&Value> = ents.iter().collect();
        for pool in [open, all] {
            for e in pool.into_iter().rev() {
                if ["attempt", "name", "pane"].iter().any(|k| g(e, k).as_str() == Some(key)) {
                    return Ok(Some(e.clone()));
                }
            }
        }
        Ok(None)
    }

    pub fn by_pane(&self, pane: &str) -> Result<Option<Value>> {
        Ok(self.open_entries()?.into_iter().rev().find(|e| g(e, "pane").as_str() == Some(pane)))
    }

    /// Records of one attempt with a seq greater than `seq`.
    pub fn since(&self, attempt: &str, seq: i64) -> Result<Vec<Value>> {
        Ok(self
            .records()?
            .into_iter()
            .filter(|r| g(r, "attempt").as_str() == Some(attempt) && g(r, "seq").as_i64().unwrap_or(0) > seq)
            .collect())
    }
}

impl Default for Ledger {
    fn default() -> Self {
        Ledger::new()
    }
}

/// Records key their attempt by its string; Python dict keys could also be other JSON scalars (never written).
fn attempt_key(r: &Value) -> String {
    match g(r, "attempt") {
        Value::String(s) => s.clone(),
        other => crate::util::dumps(other),
    }
}

fn hist_push(e: &mut Value, item: Value) {
    if let Some(Value::Array(h)) = e.get_mut("history") {
        h.push(item);
    }
}

pub fn closed(e: &Value) -> bool {
    crate::util::truthy(g(e, "closed"))
}

fn trim_bytes(b: &[u8]) -> &[u8] {
    let s = b.iter().position(|c| !c.is_ascii_whitespace()).unwrap_or(b.len());
    let e = b.iter().rposition(|c| !c.is_ascii_whitespace()).map(|i| i + 1).unwrap_or(s);
    &b[s..e.max(s)]
}

// ---- the prompt kept for a startup-blocked retry ----------------------------------------------------------------

fn pending_path(attempt: &str) -> PathBuf {
    let d = paths::private_subdir("pending");
    let _ = std::fs::set_permissions(&d, std::fs::Permissions::from_mode(0o700));
    d.join(format!("{}.prompt", &sha256_hex(attempt.as_bytes())[..32]))
}

pub fn keep_prompt(attempt: &str, text: &str) -> Result<()> {
    let p = pending_path(attempt);
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&p)
        .map_err(|e| Error::Ledger(format!("{}: {e}", p.display())))?;
    use std::io::Write;
    f.write_all(text.as_bytes()).map_err(|e| Error::Ledger(format!("{}: {e}", p.display())))
}

pub fn kept_prompt(attempt: &str) -> Option<String> {
    std::fs::read_to_string(pending_path(attempt)).ok()
}

pub fn drop_prompt(attempt: &str) {
    let _ = std::fs::remove_file(pending_path(attempt));
}

// ---- v0 import (read only) ----------------------------------------------------------------------------------------

fn v0_phase(p: &str) -> Option<Option<&'static str>> {
    Some(match p {
        "PENDING" => None,
        "WORKING" => Some("working"),
        "BLOCKED" => Some("needs_user"),
        "LIMIT" => Some("limited"),
        "NO_ACK" => Some("no_ack"),
        "NO_REPORT" => Some("no_report"),
        "DONE" => Some("no_ack"),
        "GONE" => Some("gone"),
        _ => return None,
    })
}

pub fn v0_path() -> PathBuf {
    paths::state_dir().join(V0_FILENAME)
}

/// Parse a v0 ledger without writing to it: [(line number, record)] and the count of unreadable lines.
pub fn read_v0(path: &Path) -> (Vec<(usize, Value)>, usize) {
    let (mut out, mut bad) = (vec![], 0);
    let Ok(raw) = std::fs::read(path) else { return (out, bad) };
    for (n, line) in raw.split(|&b| b == b'\n').enumerate() {
        if trim_bytes(line).is_empty() {
            continue;
        }
        match std::str::from_utf8(line).ok().and_then(crate::util::loads) {
            Some(r) if r.is_object() && crate::util::truthy(g(&r, "attempt")) && crate::util::truthy(g(&r, "ev")) => {
                out.push((n + 1, r))
            }
            _ => bad += 1,
        }
    }
    (out, bad)
}

type Plan = Vec<(String, Vec<(&'static str, Option<String>, Vec<(&'static str, Value)>)>)>;

/// Translate a v0 ledger into v1 records appended to `ledger` (handoffs/ledger.py import_v0, same rules).
pub fn import_v0(ledger: &Ledger, path: Option<&str>, dry_run: bool) -> Result<Value> {
    let path: PathBuf = path.map(PathBuf::from).unwrap_or_else(v0_path);
    let (recs, bad) = read_v0(&path);
    let have = ledger.attempts()?;
    let mut plan: Plan = vec![];
    let pos = |plan: &Plan, a: &str| plan.iter().position(|(x, _)| x == a);
    let ps = path.display().to_string();
    let t_of = |r: &Value| g(r, "t").as_str().map(String::from);
    for (n, r) in recs {
        let Some(a) = g(&r, "attempt").as_str().map(String::from) else { continue };
        if have.contains(&a) || !valid_attempt(&a) {
            continue;
        }
        let ev = g(&r, "ev").as_str().unwrap_or("");
        if ev == "start" || ev == "adopt" {
            if pos(&plan, &a).is_some() {
                continue;
            }
            let created_tab = crate::util::truthy(g(&r, "created_tab")) && ev == "start";
            let ack = if crate::util::truthy(g(&r, "ack")) { g(&r, "ack").clone() } else { json!(format!("ACK {a}")) };
            let mut list = vec![(
                "created",
                t_of(&r),
                vec![
                    ("kind", g(&r, "kind").clone()),
                    ("name", g(&r, "name").clone()),
                    ("pane_id", g(&r, "pane").clone()),
                    ("tab_id", g(&r, "tab").clone()),
                    ("workspace_id", g(&r, "workspace").clone()),
                    ("cwd", g(&r, "cwd").clone()),
                    ("brief_path", g(&r, "brief").clone()),
                    ("report_path", g(&r, "report").clone()),
                    ("ack", ack),
                    ("created_tab", json!(created_tab)),
                    ("adopted", json!(ev == "adopt")),
                    ("prompt_sha256", sha256_v(g(&r, "prompt").as_str())),
                    ("created_at", g(&r, "t").clone()),
                    ("source", json!({"kind": "import_v0", "path": ps, "line": n})),
                ],
            )];
            if ev == "adopt" {
                list.push((
                    "prompted",
                    t_of(&r),
                    vec![
                        ("prompt_sha256", Value::Null),
                        ("source", json!({"kind": "import_v0", "line": n, "note": "adopted"})),
                    ],
                ));
            }
            plan.push((a, list));
            continue;
        }
        let Some(i) = pos(&plan, &a) else { continue };
        let src = json!({"kind": "import_v0", "path": ps, "line": n});
        match ev {
            "phase" => {
                let ph = g(&r, "phase").as_str().unwrap_or("");
                let mut detail = g(&r, "detail").as_str().unwrap_or("").to_string();
                if ph == "WORKING" && detail == "prompted" {
                    let sha = plan[i].1[0].2.iter().find(|(k, _)| *k == "prompt_sha256").unwrap().1.clone();
                    plan[i].1.push(("prompted", t_of(&r), vec![("prompt_sha256", sha), ("source", src)]));
                    continue;
                }
                let mut new = v0_phase(ph).flatten();
                if ph == "BLOCKED" && detail.contains("startup") {
                    new = Some("startup_blocked");
                }
                if let Some(new) = new {
                    let mut extra: Vec<(&'static str, Value)> = vec![];
                    if new == "no_ack" {
                        extra.push(("ack_state", json!("unknown")));
                    }
                    if ph == "DONE" {
                        extra.push(("v0_phase", json!("DONE")));
                        detail = format!("imported v0 DONE, ACK unverified: {detail}");
                    }
                    let mut f =
                        vec![("phase", json!(new)), ("detail", json!(crate::util::cut(&detail, 200))), ("source", src)];
                    f.extend(extra);
                    plan[i].1.push(("phase", t_of(&r), f));
                }
            }
            "closed" => plan[i].1.push((
                "phase",
                t_of(&r),
                vec![("phase", json!("closed")), ("detail", json!("closed (v0)")), ("source", src)],
            )),
            "usage" => {
                let mut f: Vec<(&'static str, Value)> = vec![("source", src)];
                if let Value::Object(m) = &r {
                    for (k, v) in m {
                        if !["t", "ev", "attempt"].contains(&k.as_str()) {
                            f.push((Box::leak(k.clone().into_boxed_str()), v.clone()));
                        }
                    }
                }
                plan[i].1.push(("usage", t_of(&r), f));
            }
            _ => {}
        }
    }
    let records: usize = plan.iter().map(|(_, v)| v.len()).sum();
    let mut attempts: Vec<String> = plan.iter().map(|(a, _)| a.clone()).collect();
    attempts.sort();
    if !dry_run {
        ledger.locked(|| -> Result<()> {
            let have = ledger.attempts()?;
            for (a, list) in &plan {
                if have.contains(a) {
                    continue;
                }
                for (ev, ts, fields) in list {
                    ledger.append(ev, a, ts.clone(), fields.clone())?;
                }
            }
            Ok(())
        })?;
    }
    Ok(obj(vec![
        ("attempts", json!(attempts)),
        ("records", json!(records)),
        ("unreadable_v0_lines", json!(bad)),
        ("v0_path", json!(ps)),
        ("dry_run", json!(dry_run)),
    ]))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_strict_ledger_never_reads_a_read_error_as_empty() {
        // /proc/self/mem opens, and reading it from offset 0 fails with EIO: a read error after a good open
        let dir = std::env::temp_dir().join(format!("handoffs-ledger-eio-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join(FILENAME);
        let _ = std::fs::remove_file(&path);
        std::os::unix::fs::symlink("/proc/self/mem", &path).unwrap();
        let strict = Ledger { strict: true, ..Ledger::at(path.clone()) };
        let e = strict.find("A").unwrap_err().to_string();
        assert!(e.contains("cannot read the ledger") && e.contains("Input/output error"), "{e}");
        assert!(strict.records().is_err() && strict.since("A", 0).is_err());
        // so append never guesses a seq (not called here: it would write)
        assert!(strict.tail().is_err());
        assert!(Ledger::at(path.clone()).tail().is_err());
        // Herdr's event hook keeps its tolerant reader; a missing ledger is an empty one in both
        assert_eq!(Ledger::at(path.clone()).find("A").unwrap(), None);
        std::fs::remove_file(&path).unwrap();
        assert_eq!(strict.find("A").unwrap(), None);
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
