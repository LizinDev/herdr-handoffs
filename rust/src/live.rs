//! Live facts the agents report through their own hooks: in-process subagents (PLG-3) and the current action
//! (PLG-4) (handoffs/live.py: same rules, file, tokens and reports; see its docstring).
use crate::paths;
use crate::util::{dumps, g, loads};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::io::Read;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

pub const SCHEMA: i64 = 1;
pub const EVENTS: [&str; 4] = ["SubagentStart", "SubagentStop", "PreToolUse", "Stop"];
pub const MAX_CHILDREN: usize = 32;
pub const OTHER_TOOLS: usize = 8;
pub const MAX_STOPPED: usize = 64;
pub const MAX_OLD_SESSIONS: usize = 4;
pub const BUDGET_S: f64 = 3.0;
pub const GONE_S: i64 = 600;
pub const NOTIFICATION_TYPES: [&str; 4] = ["permission_prompt", "idle_prompt", "auth_success", "elicitation_dialog"];

const READ: &[&str] = &[
    "Read",
    "Grep",
    "Glob",
    "LS",
    "NotebookRead",
    "view_image",
    "read_file",
    "list_dir",
    "grep_files",
    "ToolSearch",
    "ListMcpResourcesTool",
    "ReadMcpResourceTool",
    "LSP",
];
const EDIT: &[&str] = &["Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "write_file", "edit_file"];
const SHELL: &[&str] = &[
    "Bash",
    "shell",
    "exec_command",
    "local_shell",
    "unified_exec",
    "write_stdin",
    "BashOutput",
    "Monitor",
    "PowerShell",
    "run_command",
    "manage_task",
];
const WEB: &[&str] = &["WebFetch", "WebSearch", "web_search", "web_fetch", "search_web"];
const AGENT: &[&str] = &[
    "Agent",
    "Task",
    "spawn_agent",
    "wait",
    "wait_agent",
    "close_agent",
    "resume_agent",
    "SendMessage",
    "collaborationspawn_agent",
    "collaborationwait_agent",
    "collaborationclose_agent",
    "collaborationresume_agent",
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "send_message",
    "swarm",
    "run_workflow",
];
const PLAN: &[&str] =
    &["TodoWrite", "update_plan", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "EnterPlanMode", "ExitPlanMode"];
const W: &str = r"(?:^|[\s;&|(/])";

fn re(cell: &'static OnceLock<Regex>, pat: impl FnOnce() -> String) -> &'static Regex {
    cell.get_or_init(|| Regex::new(&pat()).expect("regex"))
}

fn test_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    re(&R, || {
        format!(
            "{W}(?:pytest|unittest|tox|nox|jest|vitest|mocha|ctest|(?:cargo|go|npm|pnpm|yarn|bun|deno|mix|dotnet|mvn|gradle)\\s+(?:run\\s+)?test)(?:$|[\\s;&|)])"
        )
    })
}

fn build_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    re(&R, || {
        format!(
            "{W}(?:make|ninja|cmake|tsc|build-native|cargo\\s+(?:build|check|clippy)|(?:go|npm|pnpm|yarn|bun)\\s+(?:run\\s+)?build)(?:$|[\\s;&|)])"
        )
    })
}

fn git_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    re(&R, || format!("{W}(?:git|gh)\\s"))
}

pub(crate) fn ctrl_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    // C0, C1, bidi and zero-width controls (live.py _CTRL)
    re(&R, || r"[\x00-\x1f\x7f-\x{9f}\x{200b}-\x{200f}\x{2028}-\x{202e}\x{2060}-\x{2069}\x{feff}]+".to_string())
}

pub fn enabled(cfg: &Value) -> bool {
    paths::cfg_b(cfg, "agent_tree", false) || paths::cfg_b(cfg, "agent_action", false)
}

fn on(cfg: &Value, k: &str) -> bool {
    paths::cfg_b(cfg, k, false)
}

fn num(cfg: &Value, k: &str) -> i64 {
    let d = match k {
        "tree_ttl_s" => 900,
        "tree_done_s" => 30,
        _ => 120,
    };
    match cfg.get(k) {
        Some(Value::Number(n)) => match n.as_f64() {
            Some(f) if f > 0.0 && f <= i32::MAX as f64 => f as i64,
            _ => d,
        },
        _ => d,
    }
}

/// A short control-free string, or "".
fn s(v: &Value, cap: usize) -> String {
    match v.as_str() {
        Some(t) => ctrl_re().replace_all(t, " ").trim().chars().take(cap).collect(),
        None => String::new(),
    }
}

fn command(input: &Value) -> String {
    let Some(o) = input.as_object() else { return String::new() };
    for k in ["command", "cmd", "CommandLine"] {
        match o.get(k) {
            Some(Value::String(t)) => return t.clone(),
            Some(Value::Array(a)) => return a.iter().filter_map(|x| x.as_str()).collect::<Vec<_>>().join(" "),
            _ => {}
        }
    }
    String::new()
}

/// One word of the fixed action vocabulary for a tool call. The tool input never leaves this function.
pub fn classify(tool: &Value, input: &Value) -> &'static str {
    let t = tool.as_str().unwrap_or("");
    if READ.contains(&t) {
        return "reading";
    }
    if EDIT.contains(&t) {
        return "editing";
    }
    if WEB.contains(&t) {
        return "web";
    }
    if AGENT.contains(&t) {
        return "delegating";
    }
    if PLAN.contains(&t) {
        return "planning";
    }
    if SHELL.contains(&t) {
        let c = command(input);
        if test_re().is_match(&c) {
            return "testing";
        }
        if build_re().is_match(&c) {
            return "building";
        }
        if git_re().is_match(&c) {
            return "git";
        }
        return "shell";
    }
    "tool"
}

/// "claude", "codex" or "agy" from the transcript path of a hook payload, else "".
pub fn agent_kind(payload: &Value) -> &'static str {
    let t = g(payload, "transcript_path")
        .as_str()
        .filter(|s| !s.is_empty())
        .or_else(|| g(payload, "transcriptPath").as_str())
        .unwrap_or("");
    if t.contains("/.codex/") {
        "codex"
    } else if t.contains("/.claude/") {
        "claude"
    } else if t.contains("/.gemini/") {
        "agy"
    } else {
        ""
    }
}

/// Map an Antigravity CLI camelCase hook payload onto the Claude/Codex snake_case field names. Pure.
pub fn normalize(ev: &Value) -> Value {
    let Some(obj) = ev.as_object() else { return ev.clone() };
    if obj.contains_key("hook_event_name") {
        return ev.clone();
    }
    let Some(name) = obj.get("hookEventName").and_then(Value::as_str) else { return ev.clone() };
    let conv = obj.get("conversationId").and_then(Value::as_str).unwrap_or("");
    let root = obj.get("rootConversationId").and_then(Value::as_str).unwrap_or("");
    let is_sub = !conv.is_empty() && !root.is_empty() && conv != root;
    let mapped_name = if is_sub && name == "Stop" { "SubagentStop" } else { name };
    let mut out = Map::new();
    out.insert("hook_event_name".into(), json!(mapped_name));
    out.insert("session_id".into(), json!(if is_sub { root } else { conv }));
    if is_sub {
        out.insert("agent_id".into(), json!(conv));
    }
    if let Some(tp) = obj.get("transcriptPath").and_then(Value::as_str) {
        out.insert("transcript_path".into(), json!(tp));
    }
    if let Some(tc) = obj.get("toolCall").and_then(Value::as_object) {
        if let Some(n) = tc.get("name") {
            out.insert("tool_name".into(), n.clone());
        }
        if let Some(a) = tc.get("args") {
            out.insert("tool_input".into(), a.clone());
        }
    }
    Value::Object(out)
}

fn agy_reply(payload: &Value) -> Option<&'static str> {
    let name = payload.as_object()?.get("hookEventName")?.as_str()?;
    if matches!(name, "PreToolUse" | "Stop") {
        Some(r#"{"decision":"allow"}"#)
    } else {
        Some("{}")
    }
}

pub fn new_state(pane: &str, session: &str) -> Value {
    json!({"v": SCHEMA, "seq": 0, "pane": pane, "session": session, "children": {}, "action": null, "reported": {}})
}

fn i(v: &Value) -> Option<i64> {
    v.as_i64().or_else(|| v.as_f64().map(|f| f as i64))
}

fn child(kind_type: String, state: &str, start: Value, end: Value, now: i64) -> Value {
    json!({"type": kind_type, "state": state, "start": start, "end": end, "seen": now, "action": null,
           "action_ts": null})
}

fn stop(st: &mut Value, cid: &str, now: i64) {
    if !st["stopped"].is_object() {
        st["stopped"] = json!({});
    }
    let stopped = st["stopped"].as_object_mut().unwrap();
    stopped.insert(cid.to_string(), json!(now));
    if stopped.len() > MAX_STOPPED {
        let mut order: Vec<(i64, String)> = stopped.iter().map(|(k, t)| (i(t).unwrap_or(0), k.clone())).collect();
        order.sort();
        let n = stopped.len() - MAX_STOPPED;
        for (_, k) in order.into_iter().take(n) {
            stopped.shift_remove(&k);
        }
    }
}

/// The state after one hook payload at `now` (seconds). Pure (live.py apply: only a root event binds or changes
/// the session; old root sessions and stopped child ids are remembered).
pub fn apply(state: &Value, ev: &Value, now: i64, cfg: &Value) -> Value {
    let norm = normalize(ev);
    let ev = &norm;
    let mut st = if state.is_object() { state.clone() } else { new_state("", "") };
    let name = g(ev, "hook_event_name").as_str().unwrap_or("");
    let session = s(g(ev, "session_id"), 128);
    let cid = s(g(ev, "agent_id"), 128);
    let mut old: Vec<String> = g(&st, "old_sessions")
        .as_array()
        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
        .unwrap_or_default();
    let cur = st["session"].as_str().unwrap_or("").to_string();
    if cid.is_empty() && !session.is_empty() {
        if !cur.is_empty() && session != cur {
            // the previous root retires; a root that comes back (A -> B -> A) is current again, not retired
            old.retain(|x| *x != session && *x != cur);
            old.push(cur.clone());
            let skip = old.len().saturating_sub(MAX_OLD_SESSIONS);
            old = old[skip..].to_vec();
            let mut retired = st["retired_children"].as_object().cloned().unwrap_or_default();
            retired.retain(|_, owner| old.iter().any(|root| owner == root));
            for field in ["children", "stopped"] {
                if let Some(records) = st[field].as_object() {
                    for child in records.keys() {
                        retired.insert(child.clone(), json!(cur));
                    }
                }
            }
            let mut n = new_state(st["pane"].as_str().unwrap_or(""), &session);
            n["reported"] = if st["reported"].is_object() { st["reported"].clone() } else { json!({}) };
            n["seq"] = json!(i(&st["seq"]).unwrap_or(0));
            n["old_sessions"] = json!(old);
            n["retired_children"] = Value::Object(retired);
            st = n;
        } else if cur.is_empty() {
            st["session"] = json!(session);
        }
    }
    if !st["children"].is_object() {
        st["children"] = json!({});
    }
    st["seq"] = json!(i(&st["seq"]).unwrap_or(0) + 1);
    let atype = || s(g(ev, "agent_type"), 40);
    if !cid.is_empty()
        && (old.contains(&session) || (st["retired_children"].get(&cid).is_some() && st["session"] != session))
    {
        // a child of an earlier root session
    } else if !cid.is_empty() {
        if let Some(retired) = st.get_mut("retired_children").and_then(Value::as_object_mut) {
            retired.shift_remove(&cid);
        }
        let stopped = g(&st, "stopped").as_object().is_some_and(|m| m.contains_key(&cid));
        let kids = st["children"].as_object_mut().unwrap();
        let exists = kids.contains_key(&cid);
        match name {
            "SubagentStart" => {
                if !exists && !stopped {
                    kids.insert(cid.clone(), child(atype(), "running", json!(now), Value::Null, now));
                } else if exists {
                    let c = kids.get_mut(&cid).unwrap();
                    if c["state"] == "running" {
                        c["seen"] = json!(now);
                        if !c["type"].as_str().is_some_and(|x| !x.is_empty()) {
                            c["type"] = json!(atype());
                        }
                        if i(&c["start"]).is_none_or(|x| x == 0) {
                            c["start"] = json!(now);
                        }
                    }
                }
            }
            "SubagentStop" => {
                if !exists && !stopped {
                    kids.insert(cid.clone(), child(atype(), "done", Value::Null, json!(now), now));
                }
                if let Some(c) = kids.get_mut(&cid) {
                    let end = i(&c["end"]).filter(|x| *x != 0).unwrap_or(now);
                    c["state"] = json!("done");
                    c["end"] = json!(end);
                    c["seen"] = json!(now);
                    c["action"] = Value::Null;
                    c["action_ts"] = Value::Null;
                }
                stop(&mut st, &cid, now);
            }
            _ if !stopped => {
                if !exists {
                    kids.insert(cid.clone(), child(atype(), "running", Value::Null, Value::Null, now));
                }
                let c = kids.get_mut(&cid).unwrap();
                if c["state"] == "running" {
                    c["seen"] = json!(now);
                    if name == "PreToolUse" {
                        c["action"] = json!(classify(g(ev, "tool_name"), g(ev, "tool_input")));
                        c["action_ts"] = json!(now);
                    }
                }
            }
            _ => {}
        }
    } else if name == "PreToolUse" {
        st["action"] = json!({"name": classify(g(ev, "tool_name"), g(ev, "tool_input")), "ts": now});
    } else if name == "Stop" {
        st["action"] = Value::Null;
        if let Some(tasks) = g(ev, "background_tasks").as_array() {
            let running: Vec<String> = tasks
                .iter()
                .filter(|t| t.is_object() && g(t, "status").as_str() == Some("running"))
                .map(|t| s(g(t, "id"), 128))
                .collect();
            let mut done = vec![];
            for (k, c) in st["children"].as_object_mut().unwrap().iter_mut() {
                if c["state"] == "running" && !running.contains(k) {
                    c["state"] = json!("done");
                    c["end"] = json!(now);
                    c["action"] = Value::Null;
                    c["action_ts"] = Value::Null;
                    done.push(k.clone());
                }
            }
            for k in done {
                stop(&mut st, &k, now);
            }
        }
    }
    if name == "PreToolUse" {
        note_other(&mut st, g(ev, "tool_name"));
    }
    prune(&mut st, now, cfg);
    st
}

/// Tool names the vocabulary does not know (MCP tools aside), the last OTHER_TOOLS, kept in the file only.
fn note_other(st: &mut Value, tool: &Value) {
    let t = s(tool, 40);
    if t.is_empty() || t.starts_with("mcp__") || classify(&json!(t), &Value::Null) != "tool" {
        return;
    }
    let mut seen: Vec<Value> = g(st, "other_tools")
        .as_array()
        .map(|a| a.iter().filter(|x| x.is_string() && x.as_str() != Some(t.as_str())).cloned().collect())
        .unwrap_or_default();
    seen.push(json!(t));
    let skip = seen.len().saturating_sub(OTHER_TOOLS);
    st["other_tools"] = json!(seen[skip..].to_vec());
}

fn prune(st: &mut Value, now: i64, cfg: &Value) {
    let (ttl, keep) = (num(cfg, "tree_ttl_s"), num(cfg, "tree_done_s"));
    let kids = st["children"].as_object_mut().unwrap();
    let or_now = |v: &Value| i(v).filter(|x| *x != 0).unwrap_or(now);
    kids.retain(|_, c| {
        !((c["state"] == "done" && now.saturating_sub(or_now(&c["end"])) > keep)
            || (c["state"] == "running" && now.saturating_sub(or_now(&c["seen"])) > 4_i64.saturating_mul(ttl)))
    });
    if kids.len() > MAX_CHILDREN {
        let mut order: Vec<(i64, String)> = kids.iter().map(|(k, c)| (i(&c["seen"]).unwrap_or(0), k.clone())).collect();
        order.sort();
        let n = kids.len() - MAX_CHILDREN;
        for (_, k) in order.into_iter().take(n) {
            kids.shift_remove(&k);
        }
    }
    if let Some(stopped) = st.get_mut("stopped").and_then(|v| v.as_object_mut()) {
        stopped.retain(|_, t| {
            t.as_i64().is_some_and(|t| now.saturating_sub(t) <= 4_i64.saturating_mul(ttl)) && !t.is_f64()
        });
    }
}

/// What to show: {"children": [{"id", "type", "state" (running|unknown|done), "age", "action"}], "action"}. Pure.
pub fn view(state: &Value, now: i64, cfg: &Value) -> Value {
    let (ttl, keep, attl) = (num(cfg, "tree_ttl_s"), num(cfg, "tree_done_s"), num(cfg, "action_ttl_s"));
    let empty = Map::new();
    let kids = g(state, "children").as_object().unwrap_or(&empty);
    let or_now = |v: &Value| i(v).filter(|x| *x != 0).unwrap_or(now);
    let mut keys: Vec<&String> = kids.keys().collect();
    keys.sort_by_key(|k| {
        let st = i(&kids[*k]["start"]).filter(|x| *x != 0);
        (st.is_none(), st.unwrap_or(0), (*k).clone())
    });
    let mut out = vec![];
    for k in keys {
        let c = &kids[k];
        let s = if c["state"] == "done" {
            if now - or_now(&c["end"]) > keep {
                continue;
            }
            "done"
        } else if now - or_now(&c["seen"]) > 4 * ttl {
            continue;
        } else if now - or_now(&c["seen"]) <= ttl {
            "running"
        } else {
            "unknown"
        };
        let act = match i(&c["action_ts"]) {
            Some(t) if s == "running" && now - t <= attl => c["action"].clone(),
            _ => Value::Null,
        };
        let since = i(&c["start"]).filter(|x| *x != 0).or(i(&c["seen"]).filter(|x| *x != 0)).unwrap_or(now);
        out.push(json!({"id": k, "type": c["type"].as_str().unwrap_or(""), "state": s, "age": (now - since).max(0),
                        "action": act}));
    }
    let a = g(state, "action");
    let action = match (a.is_object(), i(g(a, "ts"))) {
        (true, ts) if now - ts.unwrap_or(0) <= attl => g(a, "name").clone(),
        _ => Value::Null,
    };
    json!({"children": out, "action": action})
}

/// A view with the disabled feature taken out (live.py mask).
pub fn mask(v: &Value, cfg: &Value) -> Value {
    let mut kids: Vec<Value> =
        if on(cfg, "agent_tree") { g(v, "children").as_array().cloned().unwrap_or_default() } else { vec![] };
    if !on(cfg, "agent_action") {
        for c in kids.iter_mut() {
            c["action"] = Value::Null;
        }
    }
    let action = if on(cfg, "agent_action") { g(v, "action").clone() } else { Value::Null };
    json!({"children": kids, "action": action})
}

/// {"ho_sub", "ho_action"} for a view; a disabled feature's token is always null.
pub fn tokens(v: &Value, cfg: &Value) -> Vec<(String, Value)> {
    let mut sub = Value::Null;
    if on(cfg, "agent_tree") {
        let kids = g(v, "children").as_array().cloned().unwrap_or_default();
        let run = kids.iter().filter(|c| c["state"] == "running").count();
        let stale = kids.iter().filter(|c| c["state"] == "unknown").count();
        let mut parts = vec![];
        if run > 0 {
            parts.push(format!("{run} sub"));
        }
        if stale > 0 {
            parts.push(format!("{stale} stale"));
        }
        if !parts.is_empty() {
            sub = json!(parts.join(" · "));
        }
    }
    let action = if on(cfg, "agent_action") { g(v, "action").clone() } else { Value::Null };
    vec![("ho_sub".into(), sub), ("ho_action".into(), action)]
}

/// When each token's current value stops being true by time alone (live.py deadlines).
pub fn deadlines(state: &Value, now: i64, cfg: &Value) -> (Option<i64>, Option<i64>) {
    let (ttl, attl) = (num(cfg, "tree_ttl_s"), num(cfg, "action_ttl_s"));
    let a = g(state, "action");
    let act = if a.is_object() { g(a, "ts").as_i64().filter(|_| !g(a, "ts").is_f64()).map(|t| t + attl) } else { None };
    let mut ends = vec![];
    if let Some(kids) = g(state, "children").as_object() {
        for c in kids.values() {
            let seen = c["seen"].as_i64().filter(|_| !c["seen"].is_f64()).unwrap_or(now);
            if c["state"] == "running" && now - seen <= 4 * ttl {
                // only children the shown text counts
                ends.push(if now - seen <= ttl { seen + ttl } else { seen + 4 * ttl });
            }
        }
    }
    (ends.into_iter().min(), act)
}

pub fn window(key: &str, cfg: &Value) -> i64 {
    if key == "ho_action" {
        num(cfg, "action_ttl_s")
    } else {
        num(cfg, "tree_ttl_s")
    }
}

/// The token changes to report, each as (value, expiry) (live.py due).
pub fn due(
    state: &Value,
    toks: &[(String, Value)],
    now: i64,
    cfg: &Value,
    force: bool,
) -> Vec<(String, Value, Option<i64>)> {
    let rep = g(state, "reported");
    let (sub_end, act_end) = deadlines(state, now, cfg);
    let mut out = vec![];
    for (k, v) in toks {
        let previous = g(rep, k);
        let prev = &previous["value"];
        let expiry = previous["exp"].as_i64();
        let pexp = expiry.unwrap_or(0);
        if v.is_null() {
            if !prev.is_null() && (expiry.is_none() || pexp > now) {
                out.push((k.clone(), Value::Null, None));
            }
            continue;
        }
        let end = if k == "ho_action" { act_end } else { sub_end };
        let e = end.filter(|e| *e != 0).unwrap_or(now + window(k, cfg));
        if force || v != prev || expiry.is_none() || e < pexp || (e > pexp && (pexp - now) * 2 < window(k, cfg)) {
            out.push((k.clone(), v.clone(), Some(e.max(now + 1))));
        }
    }
    out
}

// ---- files ---------------------------------------------------------------------------------------------------

fn safe(pane: &str) -> String {
    pane.chars().map(|c| if c.is_ascii_alphanumeric() || "_.-".contains(c) { c } else { '_' }).take(120).collect()
}

/// `<state dir>/live`; readers (create = false) never create directories.
fn live_dir(create: bool) -> PathBuf {
    if create {
        paths::private_subdir("live")
    } else {
        paths::state_path().join("live")
    }
}

fn int_or_null(v: &Value) -> bool {
    v.is_null() || v.is_i64() || v.is_u64()
}

fn valid_child(c: &Value) -> bool {
    c.is_object()
        && matches!(c["state"].as_str(), Some("running") | Some("done"))
        && c["seen"].as_i64().is_some()
        && (c["state"] != "done" || c["end"].as_i64().is_some())
        && (c.get("type").is_none() || c["type"].is_string())
        && ["start", "end", "seen", "action_ts"].iter().all(|k| int_or_null(&c[*k]))
        && (c["action"].is_null() || c["action"].is_string())
}

/// The pane's state, or None (live.py load: malformed child records are dropped; a pane closed under a recent
/// tombstone of its session reads as none).
pub fn load(pane: &str) -> Option<Value> {
    load_at(pane, now_s())
}

fn load_at(pane: &str, now: i64) -> Option<Value> {
    let stem = safe(pane);
    let t = std::fs::read_to_string(live_dir(false).join(format!("{stem}.json"))).ok()?;
    let mut st = loads(&t)?;
    let v_ok = st["v"].is_i64() && st["v"].as_i64() == Some(SCHEMA);
    if !(st.is_object() && v_ok && st["children"].is_object()) {
        return None;
    }
    let sessions = closed(&stem, now, false).0;
    let session = st["session"].as_str().unwrap_or("");
    if !sessions.is_empty() && (session.is_empty() || sessions.contains_key(session)) {
        return None;
    }
    let kids: Map<String, Value> = st["children"]
        .as_object()
        .unwrap()
        .iter()
        .filter(|(_, c)| valid_child(c))
        .map(|(k, c)| (k.clone(), c.clone()))
        .collect();
    st["children"] = Value::Object(kids);
    let a = &st["action"];
    if !a.is_null() && !(a.is_object() && a["name"].is_string() && (a["ts"].is_i64() || a["ts"].is_u64())) {
        st["action"] = Value::Null;
    }
    if !st["reported"].is_object() {
        st["reported"] = json!({});
    }
    Some(st)
}

fn save(pane: &str, st: &Value) -> bool {
    let d = live_dir(true);
    let tmp = d.join(format!(".{}.{}.tmp", safe(pane), std::process::id()));
    let ok = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&tmp)
        .and_then(|mut f| std::io::Write::write_all(&mut f, format!("{}\n", dumps(st)).as_bytes()));
    if ok.is_ok() {
        std::fs::rename(&tmp, d.join(format!("{}.json", safe(pane)))).is_ok()
    } else {
        let _ = std::fs::remove_file(&tmp);
        false
    }
}

struct Lock(#[allow(dead_code)] std::fs::File);

/// The pane's flock, waited for until `deadline`; None when it could not be had. An opener verifies the inode after collection.
fn locked(stem: &str, deadline: Instant) -> Option<Lock> {
    let path = live_dir(true).join(format!("{stem}.lock"));
    while Instant::now() < deadline {
        let f = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(&path)
            .ok()?;
        if crate::util::flock_retry(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB)
            && std::fs::metadata(&path)
                .is_ok_and(|m| f.metadata().is_ok_and(|own| m.ino() == own.ino() && m.dev() == own.dev()))
        {
            return Some(Lock(f));
        }
        std::thread::sleep(Duration::from_millis(20).min(deadline.saturating_duration_since(Instant::now())));
    }
    None
}

// A short transaction on the directory inode, shared with the Python adapter. No socket I/O inside.
fn transaction(dir: &Path, deadline: Option<Instant>) -> Option<Lock> {
    let f = std::fs::File::open(dir).ok()?;
    if let Some(end) = deadline {
        loop {
            if crate::util::flock_retry(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) {
                return Some(Lock(f));
            }
            if Instant::now() >= end {
                return None;
            }
            std::thread::sleep(Duration::from_millis(10).min(end.saturating_duration_since(Instant::now())));
        }
    }
    crate::util::flock_retry(f.as_raw_fd(), libc::LOCK_EX).then_some(Lock(f))
}

fn closed(stem: &str, now: i64, cleanup: bool) -> (Map<String, Value>, Map<String, Value>) {
    let file = live_dir(false).join(format!("{stem}.gone"));
    let marker = std::fs::read_to_string(&file).ok().and_then(|t| loads(&t)).unwrap_or(Value::Null);
    let fresh = |v: &Value| v.as_i64().is_some_and(|t| (-60..=GONE_S).contains(&now.saturating_sub(t)));
    if let Some(session) = marker["session"].as_str().filter(|_| fresh(&marker["t"])) {
        let history = |key: &str| {
            let mut m = marker[key].as_object().cloned().unwrap_or_default();
            m.retain(|_, t| fresh(t));
            m
        };
        let mut sessions = history("sessions");
        sessions.insert(session.into(), marker["t"].clone());
        return (sessions, history("children"));
    }
    if cleanup && file.exists() {
        let _ = std::fs::remove_file(file);
    }
    (Map::new(), Map::new())
}

fn forget_stem(stem: &str, now: i64, tab: Option<&str>) {
    let d = live_dir(false);
    let Some(_tx) = transaction(&d, None) else { return };
    let js = d.join(format!("{stem}.json"));
    let Ok(text) = std::fs::read_to_string(&js) else { return }; // duplicate close keeps the original marker
    let st = loads(&text).unwrap_or(Value::Null);
    if tab.is_some() && st["tab"].as_str() != tab {
        return;
    }
    let session = st["session"].as_str().unwrap_or("");
    let (mut sessions, mut children) = closed(stem, now, false);
    sessions.insert(session.into(), json!(now));
    for key in ["children", "stopped", "retired_children"] {
        if let Some(records) = st[key].as_object() {
            children.extend(records.keys().map(|k| (k.clone(), json!(now))));
        }
    }
    if let Some(old) = st["old_sessions"].as_array() {
        sessions.extend(old.iter().filter_map(Value::as_str).map(|s| (s.to_owned(), json!(now))));
    }
    let marker = json!({"t": now, "session": session, "sessions": sessions, "children": children});
    let tmp = d.join(format!(".{stem}.{}.gone.tmp", std::process::id()));
    let ok = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&tmp)
        .and_then(|mut f| std::io::Write::write_all(&mut f, dumps(&marker).as_bytes()))
        .and_then(|()| std::fs::rename(&tmp, d.join(format!("{stem}.gone"))));
    if ok.is_ok() {
        let _ = std::fs::remove_file(js);
    }
}

pub fn forget(pane: &str) {
    forget_stem(&safe(pane), now_s(), None);
}

pub fn clean_markers(listed: &[String]) {
    let d = live_dir(false);
    let keep: Vec<String> = listed.iter().map(|p| safe(p)).collect();
    for entry in std::fs::read_dir(&d).into_iter().flatten().flatten() {
        let path = entry.path();
        let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else { continue };
        if !matches!(path.extension().and_then(|s| s.to_str()), Some("gone" | "lock")) || keep.iter().any(|k| k == stem)
        {
            continue;
        }
        let Some(_tx) = transaction(&d, None) else { continue };
        let Ok(f) = std::fs::File::open(&path) else { continue };
        let age = f.metadata().and_then(|m| m.modified()).ok().and_then(|t| t.elapsed().ok());
        if age.is_some_and(|a| a.as_secs() > 86400)
            && !d.join(format!("{stem}.json")).exists()
            && crate::util::flock_retry(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB)
        {
            let _ = std::fs::remove_file(&path);
        }
    }
}

/// tab.closed (no pane events follow `herdr tab close`): forget every pane recorded in that tab.
pub fn forget_tab(tab: &str) -> Vec<String> {
    let mut out = vec![];
    let d = live_dir(false);
    if tab.is_empty() || !d.is_dir() {
        return out;
    }
    for e in std::fs::read_dir(&d).into_iter().flatten().flatten() {
        let p = e.path();
        if p.extension().and_then(|x| x.to_str()) != Some("json") {
            continue;
        }
        let Some(st) = std::fs::read_to_string(&p).ok().and_then(|t| loads(&t)) else { continue };
        if st["tab"].as_str() == Some(tab) {
            if let Some(pane) = st["pane"].as_str() {
                forget_stem(&safe(pane), now_s(), Some(tab));
                out.push(pane.to_string());
            }
        }
    }
    out.sort();
    out
}

/// Startup: forget the live files of panes Herdr no longer lists (from a well-formed listing only).
pub fn prune_unlisted(listed: &[String]) -> Vec<String> {
    let d = live_dir(false);
    if !d.is_dir() {
        return vec![];
    }
    let now = now_s();
    let keep: Vec<String> = listed.iter().map(|p| safe(p)).collect();
    let mut stems: Vec<String> = std::fs::read_dir(&d)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| {
            let p = e.path();
            (p.extension().and_then(|x| x.to_str()) == Some("json"))
                .then(|| p.file_stem().and_then(|x| x.to_str()).map(String::from))
                .flatten()
        })
        .filter(|stem| !stem.starts_with('.') && !keep.contains(stem))
        .collect();
    stems.sort();
    for stem in &stems {
        forget_stem(stem, now, None);
    }
    clean_markers(listed);
    stems
}

/// Under the pane's lock: state = f(state), then report the due tokens and record each one Herdr accepted (live.py
/// update: everything ends by `deadline`; a failed send is recorded as "?"; a closed pane's tombstone is a no-op).
#[allow(clippy::too_many_arguments)] // the same parameters as live.py update
pub fn update(
    pane: &str,
    f: &dyn Fn(Option<Value>) -> Option<Value>,
    herdr: &crate::herdr::Herdr,
    cfg: &Value,
    now: i64,
    force: bool,
    deadline: Option<Instant>,
    hook_ids: Option<(&str, &str)>,
) -> Vec<(String, Value)> {
    let deadline = deadline.unwrap_or_else(|| Instant::now() + Duration::from_secs_f64(BUDGET_S));
    let stem = safe(pane);
    let Some(_lock) = locked(&stem, deadline) else { return vec![] };
    let d = live_dir(true);
    let (mut st, changes) = {
        let Some(_tx) = transaction(&d, Some(deadline)) else { return vec![] };
        let current = load_at(pane, now);
        let (closed, children) = closed(&stem, now, true);
        if let Some((session, child)) = hook_ids {
            if !closed.is_empty()
                && (session.is_empty()
                    || closed.contains_key(session)
                    || (!child.is_empty() && (children.contains_key(child) || current.is_none())))
            {
                return vec![];
            }
        }
        let Some(mut st) = f(current) else { return vec![] };
        st["pane"] = json!(pane);
        let changes = due(&st, &tokens(&view(&st, now, cfg), cfg), now, cfg, force);
        if !st["reported"].is_object() {
            st["reported"] = json!({});
        }
        for (key, _, expiry) in &changes {
            let prior = &st["reported"][key];
            let old = if prior.is_object() { prior["exp"].as_i64() } else { Some(0) };
            st["reported"][key] = json!({"value":"?", "ts": now, "exp": old.map(|p| p.max(expiry.unwrap_or(0)))});
        }
        if !save(pane, &st) {
            return vec![];
        }
        (st, changes)
    };
    if changes.is_empty() {
        return vec![];
    }
    let mut sent = vec![];
    for (k, v, exp) in changes {
        let left = deadline.saturating_duration_since(Instant::now()).as_secs_f64();
        if left < 0.05 {
            break;
        }
        let mut toks = Map::new();
        toks.insert(k.clone(), v.clone());
        let ttl = exp.map(|e| (e - now) * 1000);
        if herdr.report_socket_ttl(pane, Value::Object(toks), ttl, left.min(2.0)).is_ok() {
            let e = if v.is_null() { now } else { exp.unwrap_or(now) };
            st["reported"][&k] = json!({"value": v, "ts": now, "exp": e});
            sent.push((k, v));
        }
    }
    if let Some(_tx) = transaction(&d, Some(deadline)) {
        if d.join(format!("{stem}.json")).exists() {
            save(pane, &st);
        }
    }
    sent
}

fn now_s() -> i64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0)
}

fn env(k: &str) -> Option<String> {
    std::env::var(k).ok().filter(|v| !v.is_empty())
}

fn in_herdr() -> bool {
    env("HERDR_ENV").as_deref() == Some("1") && env("HERDR_PANE_ID").is_some() && env("HERDR_SOCKET_PATH").is_some()
}

/// `handoffs agent-hook`: one hook payload from Claude, Codex or agy.
pub fn handle(payload: &Value, cfg: Option<&Value>, deadline: Option<Instant>) -> Value {
    if !in_herdr() {
        return json!({"skipped": "not in a Herdr pane"});
    }
    let norm = normalize(payload);
    let payload = &norm;
    let (pane, sock) = (env("HERDR_PANE_ID").unwrap_or_default(), env("HERDR_SOCKET_PATH").unwrap_or_default());
    let name = g(payload, "hook_event_name").as_str().unwrap_or("");
    if !payload.is_object() || !(EVENTS.contains(&name) || name == "Notification") {
        return json!({"skipped": "event"});
    }
    let cfg = cfg.cloned().unwrap_or_else(paths::config);
    if name == "Notification" {
        // PLG-7: Claude's own notification, fixed vocabulary only
        let t = g(payload, "notification_type").as_str().unwrap_or("");
        let ty = if NOTIFICATION_TYPES.contains(&t) { t } else { "other" };
        crate::audit::record(
            &cfg,
            vec![
                ("src", json!("native")),
                ("pane", json!(crate::audit::pane_field(&pane))),
                ("agent", json!(agent_kind(payload))),
                ("type", json!(ty)),
            ],
        );
        return json!({"pane": pane, "event": "Notification"});
    }
    if !enabled(&cfg) {
        return json!({"skipped": "off"});
    }
    let mut herdr = crate::herdr::Herdr::new();
    herdr.socket_path = Some(sock);
    let now = now_s();
    let p2 = pane.clone();
    let tab = env("HERDR_TAB_ID");
    let changes = update(
        &pane,
        &|st| {
            let mut st = apply(&st.unwrap_or_else(|| new_state(&p2, "")), payload, now, &cfg);
            if let Some(t) = &tab {
                st["tab"] = json!(t); // `herdr tab close` sends only tab.closed: forget_tab finds the file by it
            }
            Some(st)
        },
        &herdr,
        &cfg,
        now,
        false,
        deadline,
        Some((&s(g(payload, "session_id"), 128), &s(g(payload, "agent_id"), 128))),
    );
    json!({"pane": pane, "event": name, "reported": changes.into_iter().collect::<Map<String, Value>>()})
}

/// Herdr says the pane's agent is not working: clear the root action and re-evaluate the subagent token.
pub fn settle(pane: &str, status: Option<&str>, herdr: &crate::herdr::Herdr, cfg: &Value) {
    if !enabled(cfg) || status == Some("working") || load(pane).is_none() {
        return;
    }
    update(
        pane,
        &|st| {
            st.map(|mut s| {
                s["action"] = Value::Null;
                s
            })
        },
        herdr,
        cfg,
        now_s(),
        false,
        None,
        None,
    );
}

/// Startup: report the current values again (Herdr's tokens do not survive a restart).
pub fn republish(pane: &str, herdr: &crate::herdr::Herdr, cfg: &Value) {
    if !enabled(cfg) || load(pane).is_none() {
        return;
    }
    update(pane, &|st| st, herdr, cfg, now_s(), true, None, None);
}

/// The hook's entry point: outside a Herdr pane the payload is read and dropped unparsed.
pub fn main() -> i32 {
    let deadline = Instant::now() + Duration::from_secs_f64(BUDGET_S);
    let mut bytes = Vec::new();
    let mut input = std::io::stdin().lock();
    let mut pollfd = libc::pollfd { fd: input.as_raw_fd(), events: libc::POLLIN, revents: 0 };
    let mut chunk = [0; 8192];
    loop {
        let left = deadline.saturating_duration_since(Instant::now()).as_millis().min(i32::MAX as u128) as i32;
        if left == 0 || !matches!(crate::util::poll_retry(&mut pollfd, left), Ok(n) if n > 0) {
            return 0;
        }
        match input.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => bytes.extend_from_slice(&chunk[..n]),
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => return 0,
        }
    }
    let Ok(text) = std::str::from_utf8(&bytes) else { return 0 };
    let payload = loads(if text.trim().is_empty() { "{}" } else { text }).unwrap_or(Value::Null);
    let reply = agy_reply(&payload);
    if in_herdr() {
        handle(&payload, None, Some(deadline));
    }
    if let Some(out) = reply {
        println!("{out}");
    }
    0
}
