//! The notification audit (PLG-7; handoffs/audit.py: same file, lines and rotation), off by default.
use crate::paths;
use crate::util::{dumps, g, now_iso};
use serde_json::{json, Map, Value};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;

const NAME: &str = "notify-audit.jsonl";
const MAX_BYTES: u64 = 1_000_000;

/// Append {"t": now, ...fields without nulls} when config "notify_audit" is on.
pub fn record(cfg: &Value, fields: Vec<(&str, Value)>) {
    if !paths::cfg_b(cfg, "notify_audit", false) {
        return;
    }
    let f = paths::state_dir().join(NAME);
    if std::fs::metadata(&f).map(|m| m.len() > MAX_BYTES).unwrap_or(false) {
        let _ = std::fs::rename(&f, f.with_file_name(format!("{NAME}.1")));
    }
    let mut m = Map::new();
    m.insert("t".into(), Value::String(now_iso()));
    for (k, v) in fields {
        if !v.is_null() {
            m.insert(k.into(), v);
        }
    }
    if let Ok(mut fh) = std::fs::OpenOptions::new().append(true).create(true).mode(0o600).open(&f) {
        let _ = fh.write_all(format!("{}\n", dumps(&Value::Object(m))).as_bytes());
    }
}

const STATUSES: [&str; 5] = ["idle", "working", "blocked", "done", "unknown"];
const EVENTS: [&str; 4] = ["pane_agent_status_changed", "pane_agent_detected", "pane_exited", "pane_closed"];

fn kind_ok(t: &str) -> bool {
    (1..=20).contains(&t.len())
        && t.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-')
}

fn pane_ok(t: &str) -> bool {
    (1..=64).contains(&t.len()) && t.bytes().all(|b| b.is_ascii_alphanumeric() || b"_:.-".contains(&b))
}

/// A pane id as an audit field (audit.py pane_field).
pub fn pane_field(pane: &str) -> &str {
    if pane_ok(pane) {
        pane
    } else {
        "other"
    }
}

/// A Herdr event as audit fields, each checked against its schema (audit.py herdr_fields).
pub fn herdr_fields(kind: &str, pane: &str, data: &Value) -> Vec<(&'static str, Value)> {
    let st = g(data, "agent_status");
    let ag = g(data, "agent");
    let seq = g(data, "state_change_seq");
    let status = if st.is_null() {
        Value::Null
    } else if st.as_str().is_some_and(|s| STATUSES.contains(&s)) {
        st.clone()
    } else {
        json!("other")
    };
    let agent = if ag.is_null() {
        Value::Null
    } else if ag.as_str().is_some_and(kind_ok) {
        ag.clone()
    } else {
        json!("other")
    };
    vec![
        ("src", json!("herdr")),
        ("event", json!(if EVENTS.contains(&kind) { kind } else { "other" })),
        ("pane", json!(pane_field(pane))),
        ("status", status),
        ("agent", agent),
        ("seq", if seq.is_i64() || seq.is_u64() { seq.clone() } else { Value::Null }),
    ]
}
