//! Presentation only: pane metadata tokens, state labels and notifications for a phase transition (as
//! handoffs/display.py). Raw prompt, reply or screen text never enters metadata; values are capped and stripped of
//! control characters. Only the process that appended a transition notifies.
use crate::assess::{self, ACTIONABLE};
use crate::herdr::Herdr;
use crate::util::{cut, g, pystr, truthy};
use regex::Regex;
use serde_json::{json, Value};
use std::sync::OnceLock;

fn ctrl() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new("[\\x00-\\x1f\\x7f\u{2028}\u{2029}]+").unwrap())
}

/// Canonical display vocabulary (handoffs/display.py: STATES, PHASE_STATE, LIVE_STATE, GLYPHS, SECTION).
// States: starting working needs-you blocked limited ready done failed unknown (display.py STATES).
pub const SECTION_TITLE: [&str; 3] = ["ATTENTION", "WORKING", "READY / FINISHED"];

/// Herdr's lifecycle beyond agent_status, from a live record (display.py live_flag): "startup" (launch pending and
/// blocked), "launching" (launch pending), "not running" (no agent kind and an unknown status: restored, not running).
pub fn live_flag(agent: &Value) -> Option<&'static str> {
    if !truthy(agent) {
        return None;
    }
    let st = g(agent, "agent_status");
    if truthy(g(agent, "launch_pending")) {
        return Some(if st.as_str() == Some("blocked") { "startup" } else { "launching" });
    }
    if !truthy(g(agent, "agent")) && (st.is_null() || st.as_str() == Some("unknown")) {
        return Some("not running");
    }
    None
}

fn flag_state(flag: Option<&str>) -> Option<(&'static str, &'static str)> {
    match flag {
        Some("launching") => Some(("starting", "launching")),
        Some("startup") => Some(("needs-you", "startup")),
        Some("not running") => Some(("unknown", "not running")),
        _ => None,
    }
}

/// (state, reason) for a ledger phase (None = an agent the ledger does not track), Herdr's live status and the live
/// record's lifecycle flag (live_flag). Pure; the vocabulary is fixed, so a reason is never prompt, reply or screen
/// text. An agent that is not running is unknown whatever a non-final phase says.
pub fn canonical(
    phase: Option<&str>,
    live: Option<&str>,
    ack_state: Option<&str>,
    flag: Option<&str>,
) -> (&'static str, &'static str) {
    let Some(phase) = phase else {
        if let Some(sr) = flag_state(flag) {
            return sr;
        }
        return match live.unwrap_or("") {
            "working" => ("working", ""),
            "blocked" => ("needs-you", "prompt"),
            "idle" => ("ready", ""),
            "done" => ("done", "turn done"), // Herdr's done = a turn not seen yet
            _ => ("unknown", ""),
        };
    };
    if flag == Some("not running") && !matches!(phase, "completed" | "closed" | "gone") {
        return ("unknown", "not running");
    }
    if live == Some("blocked") && phase != "completed" && phase != "closed" {
        return ("needs-you", if flag == Some("startup") { "startup" } else { "prompt" });
    }
    match phase {
        "created" => ("starting", "not prompted"),
        "startup_blocked" => ("needs-you", "startup"),
        "working" => ("working", ""),
        "needs_user" => ("needs-you", "prompt"),
        "limited" => ("limited", "usage limit"),
        "no_ack" => ("blocked", if ack_state == Some("unknown") { "ACK unknown" } else { "no ACK" }),
        "no_report" => ("blocked", "no report"),
        "completed" => ("done", "ACK ✓"),
        "gone" => ("failed", "gone"),
        "closed" => ("done", "closed"),
        _ => ("unknown", ""),
    }
}

fn glyph_of(state: &str, set: &str) -> &'static str {
    let (nerd, geo, ascii) = match state {
        "starting" => ("\u{f017}", "\u{25cc}", "~"),
        "working" => ("\u{f110}", "\u{25cf}", "*"),
        "needs-you" => ("\u{f059}", "\u{25c6}", "?"),
        "blocked" => ("\u{f06a}", "\u{25a0}", "!"),
        "limited" => ("\u{f04c}", "\u{25c7}", "%"),
        "ready" => ("\u{f111}", "\u{25cb}", "."),
        "done" => ("\u{f00c}", "\u{2713}", "+"),
        "failed" => ("\u{f00d}", "\u{2715}", "x"),
        "unknown" => ("\u{f128}", "\u{00b7}", "-"),
        _ => ("-", "-", "-"),
    };
    match set {
        "nerd" => nerd,
        "geo" => geo,
        _ => ascii,
    }
}

/// One glyph for a canonical state (display.py glyph): a set name ("ascii", "nerd", "geo") or a map {state: glyph,
/// "base": set name}; a mapped glyph is its first character after removing control characters.
pub fn glyph(state: &str, glyphs: &Value) -> String {
    let mut set = glyphs;
    if glyphs.is_object() {
        if let Some(v) = g(glyphs, state).as_str() {
            let c = clean(v, 1);
            if !c.is_empty() {
                return c;
            }
        }
        set = g(glyphs, "base");
    }
    glyph_of(state, set.as_str().unwrap_or("ascii")).to_string()
}

/// $ho_lead: the icon and the agent's name in one token ("● claude"; display.py lead).
pub fn lead(icon: &str, name: &Value) -> String {
    clean(format!("{icon} {}", clean_v(name, 40)).trim(), 48)
}

fn first_truthy<'a>(vs: &[&'a Value]) -> &'a Value {
    vs.iter().copied().find(|v| truthy(v)).unwrap_or(&Value::Null)
}

/// Publish $ho_icon and $ho_lead for an agent the ledger does not track (config agent_marks): the live record's
/// status, else the event's, with the record's lifecycle flag.
pub fn mark(
    herdr: &Herdr,
    pane: &str,
    agent: &Value,
    glyphs: &Value,
    status: Option<&str>,
    kind: &Value,
) -> &'static str {
    let st = g(agent, "agent_status").as_str().filter(|s| !s.is_empty()).or(status.filter(|s| !s.is_empty()));
    let (state, _) = canonical(None, st, None, live_flag(agent));
    let icon = glyph(state, glyphs);
    let name = first_truthy(&[g(agent, "name"), g(agent, "agent"), kind]);
    let toks = [("ho_icon".to_string(), icon.clone()), ("ho_lead".to_string(), lead(&icon, name))];
    let _ = herdr.report_metadata(pane, &toks, &[], &[]);
    state
}

/// Board section of a state: 0 attention, 1 working, 2 ready/finished.
pub fn section(state: &str) -> i64 {
    match state {
        "needs-you" | "blocked" | "limited" => 0,
        "working" | "starting" => 1,
        _ => 2,
    }
}

fn within(table: &[(u32, u32)], o: u32) -> bool {
    table
        .binary_search_by(|(a, b)| {
            if o < *a {
                std::cmp::Ordering::Greater
            } else if o > *b {
                std::cmp::Ordering::Less
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

/// Terminal cells of one character: 0, 1 or 2 (the generated tables of widths.rs, shared with display.py).
pub fn cells(ch: char) -> usize {
    let o = ch as u32;
    if within(&crate::widths::ZERO, o) {
        0
    } else if within(&crate::widths::WIDE, o) {
        2
    } else {
        1
    }
}

/// The longest prefix of `text` that fits `cap` terminal cells, trailing spaces removed.
pub fn cut_cells(text: &str, cap: usize) -> String {
    let mut out = String::new();
    let mut used = 0;
    for ch in text.chars() {
        let w = cells(ch);
        if used + w > cap {
            break;
        }
        out.push(ch);
        used += w;
    }
    out.trim_end().to_string()
}

pub fn clean(text: &str, cap: usize) -> String {
    cut(ctrl().replace_all(text, " ").trim(), cap)
}

fn clean_v(v: &Value, cap: usize) -> String {
    clean(&if truthy(v) { pystr(v) } else { String::new() }, cap)
}

pub fn label(entry: &Value) -> String {
    let phase = g(entry, "phase").as_str().unwrap_or("");
    if phase == "no_ack" && g(entry, "ack_state").as_str() == Some("unknown") {
        return "ACK unknown".into();
    }
    match phase {
        "completed" => "ACK ✓",
        "no_ack" => "no ACK",
        "limited" => "limit",
        "no_report" => "no report",
        "needs_user" => "needs you",
        "startup_blocked" => "needs you (startup)",
        "gone" => "gone",
        "working" => "working",
        "created" => "starting",
        "closed" => "closed",
        other => other,
    }
    .to_string()
}

/// (key, Some(value) | None = clear), in the Python dict's order.
pub fn tokens_for(entry: &Value, tr: &Value, glyphs: &Value) -> Vec<(String, Option<String>)> {
    let attempt = pystr(g(entry, "attempt"));
    let some = |s: String| if s.is_empty() { None } else { Some(s) };
    let (state, reason) =
        canonical(g(entry, "phase").as_str(), g(entry, "status").as_str(), g(entry, "ack_state").as_str(), None);
    let usage = if tr.is_null() { g(entry, "usage") } else { tr };
    vec![
        ("ho_v".into(), Some("1".into())),
        ("ho_attempt".into(), Some(clean(&attempt, 128))),
        ("ho_phase".into(), Some(clean_v(g(entry, "phase"), 32))),
        ("ho_summary".into(), Some(clean(&format!("{} · {}", attempt, label(entry)), 80))),
        ("ho_usage".into(), some(clean(&assess::tokens_summary(usage), 80))),
        ("ho_limit".into(), some(clean(&assess::limit_summary(usage), 80))),
        ("ho_state".into(), Some(state.to_string())),
        ("ho_reason".into(), some(clean(reason, 32))),
        ("ho_icon".into(), Some(glyph(state, glyphs))),
        ("ho_lead".into(), Some(lead(&glyph(state, glyphs), first_truthy(&[g(entry, "name"), g(entry, "kind")])))),
    ]
}

pub fn show(herdr: &Herdr, entry: &Value, tr: &Value) {
    let cfg = crate::paths::config();
    let toks = tokens_for(entry, tr, g(&cfg, "glyphs"));
    let clear: Vec<String> = toks.iter().filter(|(_, v)| v.is_none()).map(|(k, _)| k.clone()).collect();
    let set: Vec<(String, String)> = toks.into_iter().filter_map(|(k, v)| v.map(|v| (k, v))).collect();
    let phase = g(entry, "phase");
    let mut labels = vec![];
    if assess::is(phase, &ACTIONABLE) {
        let lab = label(entry);
        if !lab.is_empty() {
            if assess::is(phase, &["needs_user", "startup_blocked"]) {
                labels.push(("blocked".to_string(), lab));
            } else {
                labels.push(("idle".to_string(), lab.clone()));
                labels.push(("done".to_string(), lab));
            }
        }
    }
    let _ = herdr.report_metadata(g(entry, "pane").as_str().unwrap_or(""), &set, &clear, &labels);
    crate::titles::sync(herdr, entry, &cfg); // config "tab_titles" (PLG-5): the tab follows the state; off = one stat
}

pub fn notify(herdr: &Herdr, cfg: &Value, entry: &Value, tr: &Value) {
    let phase = g(entry, "phase").as_str().unwrap_or("");
    if !crate::paths::cfg_b(cfg, "notify", true) || !ACTIONABLE.contains(&phase) {
        return;
    }
    let nm = if truthy(g(entry, "name")) { g(entry, "name") } else { g(entry, "pane") };
    let name = clean_v(nm, 40);
    let detail = clean_v(g(entry, "detail"), 200);
    let tab = pystr(if truthy(g(entry, "tab")) { g(entry, "tab") } else { g(entry, "pane") });
    let ack = pystr(g(entry, "ack"));
    let attempt = pystr(g(entry, "attempt"));
    let body = match phase {
        "startup_blocked" => {
            format!("blocked at startup in tab {tab}: answer it there, then `handoffs prompt {attempt}`")
        }
        "needs_user" => format!("needs you in tab {tab}: {detail}"),
        "limited" => format!("{detail}; the hand-off is paused"),
        "no_ack" => format!("no {ack}: {detail}"),
        "no_report" => format!("{ack} seen, {detail}"),
        "completed" => format!("{ack} · {}", assess::tokens_summary(tr)),
        _ => format!("the agent is gone ({detail})"),
    };
    let sound = g(g(cfg, "sound"), phase).as_str().unwrap_or("none").to_string();
    if herdr.notify(&format!("{}: {}", name, label(entry)), Some(&body), &sound).is_ok() {
        crate::audit::record(
            cfg,
            vec![
                ("src", json!("plugin")),
                ("pane", g(entry, "pane").clone()),
                ("attempt", g(entry, "attempt").clone()),
                ("phase", json!(phase)),
            ],
        );
    }
}
