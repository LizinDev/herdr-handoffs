//! Read an agent's own session file instead of its screen: the exact last reply (for the ACK), tokens, wall time,
//! model and, for Codex, the account limit with its reset time. Same files, fields and rules as
//! handoffs/transcripts.py (Claude Code project JSONL incl. subagents; Codex CLI 0.167.0 rollouts). Every field is
//! optional. CLAUDE_PROJECTS / CODEX_SESSIONS override the roots (tests).
use crate::util::{g, home, num, obj, parse_v, pyround, truthy, Ts};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};

pub const PARSER: &str = "handoffs.transcripts/2";

fn root(env: &str, default: &str) -> PathBuf {
    std::env::var(env).ok().filter(|v| !v.is_empty()).map(PathBuf::from).unwrap_or_else(|| home().join(default))
}

/// Every JSON object line (bad lines skipped), text decoded with errors="replace", universal newlines.
pub fn iter_json(path: &Path) -> Vec<Value> {
    let Ok(raw) = std::fs::read(path) else { return vec![] };
    let text = String::from_utf8_lossy(&raw).replace("\r\n", "\n").replace('\r', "\n");
    text.split('\n').filter_map(crate::util::loads).filter(|v| v.is_object()).collect()
}

fn first_json(path: &Path) -> Value {
    // next(_iter_json(p), {}): the first object line
    let Ok(f) = std::fs::File::open(path) else { return json!({}) };
    use std::io::BufRead;
    for line in std::io::BufReader::new(f).split(b'\n') {
        let Ok(line) = line else { break };
        let t = String::from_utf8_lossy(&line);
        for part in t.split('\r') {
            if let Some(v) = crate::util::loads(part).filter(|v| v.is_object()) {
                return v;
            }
        }
    }
    json!({})
}

fn ts_of(v: &Value) -> Option<Ts> {
    match v {
        Value::String(_) => parse_v(v),
        Value::Null => None,
        other => crate::util::parse_ts(&crate::util::pystr(other)),
    }
}

fn subdirs(d: &Path) -> Vec<PathBuf> {
    let mut v: Vec<PathBuf> = std::fs::read_dir(d)
        .map(|it| it.filter_map(|e| e.ok()).map(|e| e.path()).filter(|p| p.is_dir()).collect())
        .unwrap_or_default();
    v.sort();
    v
}

fn files_in(d: &Path, pred: impl Fn(&str) -> bool) -> Vec<PathBuf> {
    let mut v: Vec<PathBuf> = std::fs::read_dir(d)
        .map(|it| {
            it.filter_map(|e| e.ok())
                .filter(|e| e.file_name().to_str().map(&pred).unwrap_or(false))
                .map(|e| e.path())
                .collect()
        })
        .unwrap_or_default();
    v.sort();
    v
}

// ---- locating files ----------------------------------------------------------------------------------------------

fn valid_session(s: &str) -> bool {
    !s.is_empty() && s != "." && s != ".." && !s.contains(['/', '\\', '\0', '*', '?', '[', ']'])
}

fn inside_file(path: &Path, root: &Path) -> bool {
    path.is_file() && path.canonicalize().ok().zip(root.canonicalize().ok()).is_some_and(|(p, r)| p.starts_with(r))
}

pub fn claude_file(session: Option<&str>, cwd: Option<&str>) -> Option<PathBuf> {
    let sid = session.filter(|s| valid_session(s))?;
    let root = root("CLAUDE_PROJECTS", ".claude/projects");
    let name = format!("{sid}.jsonl");
    if let Some(cwd) = cwd.filter(|c| !c.is_empty()) {
        let slug: String = cwd.chars().map(|c| if c.is_alphanumeric() { c } else { '-' }).collect();
        let p = root.join(slug).join(&name);
        if inside_file(&p, &root) {
            return Some(p);
        }
    }
    subdirs(&root).into_iter().map(|d| d.join(&name)).find(|p| inside_file(p, &root))
}

fn rollouts(root: &Path, pred: impl Fn(&str) -> bool + Copy) -> Vec<PathBuf> {
    let mut out = vec![];
    for y in subdirs(root) {
        for m in subdirs(&y) {
            for d in subdirs(&m) {
                out.extend(files_in(&d, pred));
            }
        }
    }
    out.sort();
    out
}

/// By session id; else the newest rollout whose session_meta cwd matches and that started at or after `since`.
pub fn codex_file(session: Option<&str>, cwd: Option<&str>, since: Option<&str>) -> Option<PathBuf> {
    let root = root("CODEX_SESSIONS", ".codex/sessions");
    if let Some(s) = session {
        let sid = valid_session(s).then_some(s)?;
        let tail = format!("{sid}.jsonl");
        let hits = rollouts(&root, |n| n.starts_with("rollout-") && n.len() >= 8 + tail.len() && n.ends_with(&tail));
        return hits.into_iter().rev().find(|p| inside_file(p, &root));
    }
    let cwd = cwd.filter(|c| !c.is_empty())?;
    let since_dt = since.filter(|s| !s.is_empty()).and_then(crate::util::parse_ts);
    let mut all: Vec<(f64, PathBuf)> = rollouts(&root, |n| n.starts_with("rollout-") && n.ends_with(".jsonl"))
        .into_iter()
        .filter(|p| inside_file(p, &root))
        .map(|p| (crate::util::mtime(&p).unwrap_or(0.0), p))
        .collect();
    all.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    for (_, p) in all.into_iter().take(40) {
        let meta = first_json(&p);
        let pl = g(&meta, "payload");
        if g(&meta, "type").as_str() != Some("session_meta") || crate::util::pystr(g(pl, "cwd")) != cwd {
            continue;
        }
        let tv = if truthy(g(pl, "timestamp")) { g(pl, "timestamp") } else { g(&meta, "timestamp") };
        let t = ts_of(tv);
        if since.is_some_and(|s| !s.is_empty()) && !since_dt.zip(t).is_some_and(|(s, t)| s.minus(&t) <= 120.0) {
            continue;
        }
        return Some(p);
    }
    None
}

/// Antigravity CLI transcript by conversation id under AGY_BRAIN (~/.gemini/antigravity-cli/brain).
pub fn agy_file(session: Option<&str>) -> Option<PathBuf> {
    let sid = session.filter(|s| valid_session(s))?;
    let root = root("AGY_BRAIN", ".gemini/antigravity-cli/brain");
    let p = root
        .join(sid)
        .join(".system_generated")
        .join("logs")
        .join("transcript.jsonl");
    inside_file(&p, &root).then_some(p)
}

// ---- reading ---------------------------------------------------------------------------------------------------

pub fn claude_files(path: &Path) -> Vec<PathBuf> {
    let stem = path.file_stem().map(|s| s.to_os_string()).unwrap_or_default();
    let sub = path.parent().unwrap_or(Path::new(".")).join(stem).join("subagents");
    let mut v = vec![path.to_path_buf()];
    if sub.is_dir() {
        v.extend(files_in(&sub, |n| n.ends_with(".jsonl")));
    }
    v
}

const KEYS: [&str; 4] = ["input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"];

fn ival(v: &Value) -> i64 {
    // `u.get(k) or 0` used as an int count
    match v {
        Value::Number(n) => n.as_i64().unwrap_or_else(|| n.as_f64().unwrap_or(0.0) as i64),
        Value::Bool(true) => 1,
        _ => 0,
    }
}

/// The numbers claude-session-usage.py prints, computed the same way.
pub fn claude_usage(path: &Path) -> Value {
    let files = claude_files(path);
    let mut order: Vec<String> = vec![];
    let mut per: HashMap<String, [i64; 4]> = HashMap::new();
    let mut models: HashMap<String, String> = HashMap::new();
    let mut stamps: Vec<Value> = vec![];
    for f in &files {
        for r in iter_json(f) {
            let typ = g(&r, "type").as_str();
            if truthy(g(&r, "timestamp")) && matches!(typ, Some("user") | Some("assistant")) {
                stamps.push(g(&r, "timestamp").clone());
            }
            let m = g(&r, "message");
            let u = if m.is_object() { g(m, "usage") } else { &Value::Null };
            if typ != Some("assistant") || !truthy(u) {
                continue;
            }
            let idv = if truthy(g(m, "id")) { g(m, "id") } else { g(&r, "uuid") };
            let mid = crate::util::dumps(idv); // a distinct key per JSON value (None included)
            if !per.contains_key(&mid) {
                order.push(mid.clone());
                per.insert(mid.clone(), [0; 4]);
            }
            let cur = per.get_mut(&mid).unwrap();
            let model = match m.get("model") {
                Some(v) => crate::util::pystr(v),
                None => "?".into(),
            };
            models.insert(mid.clone(), model);
            for (i, k) in KEYS.iter().enumerate() {
                cur[i] = cur[i].max(ival(g(u, k)));
            }
        }
    }
    let mut tot = [0i64; 4];
    let mut peak = 0i64;
    let mut mcount: Vec<(String, i64)> = vec![];
    for mid in &order {
        let c = per[mid];
        for i in 0..4 {
            tot[i] += c[i];
        }
        peak = peak.max(c[0] + c[2] + c[3]);
        let m = &models[mid];
        match mcount.iter_mut().find(|(k, _)| k == m) {
            Some(x) => x.1 += 1,
            None => mcount.push((m.clone(), 1)),
        }
    }
    let mut t: Vec<Ts> = stamps.iter().filter_map(ts_of).collect();
    t.sort(); // stable: equal instants keep their order
    let mut totals = serde_json::Map::new();
    if !order.is_empty() {
        // Counter.update only creates the keys that appear (all four do, from the per-message Counter loop)
        for (i, k) in KEYS.iter().enumerate() {
            totals.insert(k.to_string(), json!(tot[i]));
        }
    }
    let models_v: serde_json::Map<String, Value> = mcount.into_iter().map(|(k, v)| (k, json!(v))).collect();
    obj(vec![
        ("files", json!(files.len())),
        ("replies", json!(order.len())),
        ("models", Value::Object(models_v)),
        ("totals", Value::Object(totals)),
        ("peak_context", json!(peak)),
        ("first", t.first().map(|x| json!(x.iter_pair())).unwrap_or(Value::Null)),
        ("last", t.last().map(|x| json!(x.iter_pair())).unwrap_or(Value::Null)),
    ])
}

trait Pair {
    fn iter_pair(&self) -> [i64; 2];
}
impl Pair for Ts {
    fn iter_pair(&self) -> [i64; 2] {
        [self.us, self.off as i64]
    }
}
fn from_pair(v: &Value) -> Option<Ts> {
    let a = v.as_array()?;
    Some(Ts { us: a.first()?.as_i64()?, off: a.get(1)?.as_i64()? as i32 })
}

/// (reply, model): the last main-session assistant message that has text, all its text blocks joined.
fn claude_last_reply(path: &Path) -> (Value, Value) {
    let mut last: Option<(String, Value)> = None;
    let mut last_id: Value = Value::Null;
    let mut model: Value = Value::Null;
    for r in iter_json(path) {
        if g(&r, "type").as_str() != Some("assistant") || truthy(g(&r, "isSidechain")) {
            continue;
        }
        let m = g(&r, "message");
        if !m.is_object() {
            continue;
        }
        let parts: Vec<String> = g(m, "content")
            .as_array()
            .map(|a| {
                a.iter()
                    .filter(|c| c.is_object() && g(c, "type").as_str() == Some("text"))
                    .map(|c| match c.get("text") {
                        Some(Value::String(t)) => t.clone(),
                        Some(other) => crate::util::pystr(other),
                        None => String::new(),
                    })
                    .collect()
            })
            .unwrap_or_default();
        let text = parts.join("\n").trim().to_string();
        if text.is_empty() {
            continue;
        }
        let mid = if truthy(g(m, "id")) { g(m, "id").clone() } else { g(&r, "uuid").clone() };
        let ts = g(&r, "timestamp").clone();
        last = match last {
            Some((lt, lts)) if !mid.is_null() && mid == last_id => {
                Some((format!("{lt}\n{text}").trim().to_string(), if truthy(&ts) { ts } else { lts }))
            }
            _ => Some((text, ts)),
        };
        last_id = mid;
        if truthy(g(m, "model")) {
            model = g(m, "model").clone();
        }
    }
    (last.map(|(t, ts)| json!({"text": t, "t": ts})).unwrap_or(Value::Null), model)
}

pub fn claude(path: &Path) -> Value {
    let u = claude_usage(path);
    let (last, model) = claude_last_reply(path);
    let tot = g(&u, "totals");
    let n = |k: &str| g(tot, k).as_i64().unwrap_or(0);
    let t0 = from_pair(g(&u, "first"));
    let t1 = from_pair(g(&u, "last"));
    let wall = match (t0, t1) {
        (Some(a), Some(b)) => pyround(b.minus(&a)),
        _ => 0,
    };
    obj(vec![
        ("agent", json!("claude")),
        ("file", json!(path.display().to_string())),
        ("parser", json!(PARSER)),
        ("model", model),
        ("last_reply", last),
        ("replies", g(&u, "replies").clone()),
        ("output_tokens", json!(n("output_tokens"))),
        ("input_tokens", json!(n("input_tokens") + n("cache_creation_input_tokens") + n("cache_read_input_tokens"))),
        ("peak_context", g(&u, "peak_context").clone()),
        ("started", t0.map(|t| json!(t.iso())).unwrap_or(Value::Null)),
        ("ended", t1.map(|t| json!(t.iso())).unwrap_or(Value::Null)),
        ("wall_s", json!(wall)),
        ("limit", Value::Null),
        ("error", Value::Null),
    ])
}

pub fn codex(path: &Path) -> Value {
    let mut last = Value::Null;
    let mut err = Value::Null;
    let mut tokens = Value::Null;
    let mut limits = Value::Null;
    let mut model = Value::Null;
    let mut effort = Value::Null;
    let mut started = Value::Null;
    let mut ended = Value::Null;
    for r in iter_json(path) {
        let p = if truthy(g(&r, "payload")) { g(&r, "payload").clone() } else { json!({}) };
        let rtype = g(&r, "type").as_str();
        let typ = if rtype == Some("event_msg") { g(&p, "type").as_str() } else { rtype };
        if truthy(g(&r, "timestamp")) {
            ended = g(&r, "timestamp").clone();
        }
        if rtype == Some("session_meta") {
            started = if truthy(g(&p, "timestamp")) { g(&p, "timestamp").clone() } else { g(&r, "timestamp").clone() };
        } else if rtype == Some("turn_context") {
            if truthy(g(&p, "model")) {
                model = g(&p, "model").clone();
            }
            if truthy(g(&p, "effort")) {
                effort = g(&p, "effort").clone();
            }
        } else if typ == Some("token_count") {
            let info = g(&p, "info");
            if truthy(g(info, "total_token_usage")) {
                tokens = g(info, "total_token_usage").clone();
            }
            if truthy(g(&p, "rate_limits")) {
                limits = g(&p, "rate_limits").clone();
            }
            if truthy(g(info, "model_context_window")) {
                let mut t = if tokens.is_object() { tokens.clone() } else { json!({}) };
                t["context_window"] = g(info, "model_context_window").clone();
                tokens = t;
            }
        } else if typ == Some("task_complete") {
            let e = g(&p, "error");
            if truthy(g(&p, "last_agent_message")) {
                last = json!({"text": g(&p, "last_agent_message"), "t": g(&r, "timestamp")});
                err = Value::Null;
            } else if truthy(e) {
                err = json!({"kind": g(e, "codex_error_info"), "message": g(e, "message"), "t": g(&r, "timestamp")});
            }
        }
    }
    let mut lim = Value::Null;
    if truthy(&limits) {
        let mut m = serde_json::Map::new();
        for (key, name) in [("primary", "5h"), ("secondary", "7d")] {
            let w = g(&limits, key);
            if truthy(w) {
                m.insert(
                    name.into(),
                    json!({"used_percent": g(w, "used_percent"), "resets_at": g(w, "resets_at"),
                           "window_minutes": g(w, "window_minutes")}),
                );
            }
        }
        lim = Value::Object(m);
    }
    let t0 = ts_of(&started);
    let t1 = ts_of(&ended);
    let tk = |k: &str| match tokens.get(k) {
        Some(v) => v.clone(),
        None => json!(0),
    };
    let model_v = if truthy(&model) {
        if truthy(&effort) {
            json!(format!("{} {}", crate::util::pystr(&model), crate::util::pystr(&effort)))
        } else {
            model.clone()
        }
    } else {
        model.clone()
    };
    obj(vec![
        ("agent", json!("codex")),
        ("file", json!(path.display().to_string())),
        ("parser", json!(PARSER)),
        ("model", model_v),
        ("last_reply", last),
        ("replies", Value::Null),
        ("output_tokens", tk("output_tokens")),
        ("input_tokens", tk("input_tokens")),
        ("cached_input_tokens", tk("cached_input_tokens")),
        ("peak_context", Value::Null),
        ("context_window", g(&tokens, "context_window").clone()),
        ("started", t0.map(|t| json!(t.iso())).unwrap_or(Value::Null)),
        ("ended", t1.map(|t| json!(t.iso())).unwrap_or(Value::Null)),
        (
            "wall_s",
            json!(match (t0, t1) {
                (Some(a), Some(b)) => pyround(b.minus(&a)),
                _ => 0,
            }),
        ),
        ("limit", lim),
        ("error", err),
    ])
}

pub fn agy(path: &Path) -> Value {
    let mut last = Value::Null;
    let mut model = Value::Null;
    let mut replies = 0i64;
    let mut total_in = 0i64;
    let mut total_out = 0i64;
    let mut peak = 0i64;
    let mut stamps: Vec<Value> = vec![];
    for r in iter_json(path) {
        let typ = g(&r, "type").as_str();
        if truthy(g(&r, "created_at")) && matches!(typ, Some("USER_INPUT") | Some("PLANNER_RESPONSE")) {
            stamps.push(g(&r, "created_at").clone());
        }
        if typ != Some("PLANNER_RESPONSE") {
            continue;
        }
        replies += 1;
        if truthy(g(&r, "model")) {
            model = g(&r, "model").clone();
        }
        let inp = ival(g(&r, "input_tokens"));
        let cache = ival(g(&r, "cache_read_tokens"));
        let out = ival(g(&r, "output_tokens"));
        total_in += inp + cache;
        total_out += out;
        if inp + cache > peak {
            peak = inp + cache;
        }
        if let Some(raw) = g(&r, "content").as_str() {
            let text = raw.trim();
            if !text.is_empty() {
                last = json!({"text": text, "t": g(&r, "created_at")});
            }
        }
    }
    let mut t: Vec<Ts> = stamps.iter().filter_map(ts_of).collect();
    t.sort();
    let t0 = t.first().copied();
    let t1 = t.last().copied();
    let wall = match (t0, t1) {
        (Some(a), Some(b)) => pyround(b.minus(&a)),
        _ => 0,
    };
    obj(vec![
        ("agent", json!("agy")),
        ("file", json!(path.display().to_string())),
        ("parser", json!(PARSER)),
        ("model", model),
        ("last_reply", last),
        ("replies", json!(replies)),
        ("output_tokens", json!(total_out)),
        ("input_tokens", json!(total_in)),
        ("peak_context", json!(peak)),
        ("started", t0.map(|t| json!(t.iso())).unwrap_or(Value::Null)),
        ("ended", t1.map(|t| json!(t.iso())).unwrap_or(Value::Null)),
        ("wall_s", json!(wall)),
        ("limit", Value::Null),
        ("error", Value::Null),
    ])
}

pub fn parse_for_kind(kind: Option<&str>, path: &Path) -> Value {
    match kind {
        Some("claude") => claude(path),
        Some("agy") => agy(path),
        _ => codex(path),
    }
}

/// The transcript file of a Herdr agent record (agent get/list), or None.
pub fn locate(agent: &Value, since: Option<&str>) -> Option<PathBuf> {
    let kind = g(agent, "agent").as_str();
    let sess = g(g(agent, "agent_session"), "value").as_str();
    let cwd_s = crate::util::pystr(g(agent, "cwd"));
    let cwd = if truthy(g(agent, "cwd")) { Some(cwd_s.as_str()) } else { None };
    match kind {
        Some("claude") => claude_file(sess, cwd),
        Some("codex") => codex_file(sess, cwd, since),
        Some("agy") => agy_file(sess),
        _ => None,
    }
}

pub fn for_agent(agent: &Value, since: Option<&str>) -> Option<Value> {
    let f = locate(agent, since)?;
    Some(parse_for_kind(g(agent, "agent").as_str(), &f))
}

/// (window, resets_at) when Codex stopped on its usage limit or a window is at 100 %; else None.
pub fn limit_hit(info: &Value, now: f64) -> Option<(String, Value)> {
    if !truthy(info) {
        return None;
    }
    // `now = now or time.time()`
    let now = if now == 0.0 { crate::util::Ts::now().secs() } else { now };
    let lim = g(info, "limit");
    let empty = serde_json::Map::new();
    let lm = lim.as_object().unwrap_or(&empty);
    let full: Vec<(String, Value)> = lm
        .iter()
        .filter(|(_, v)| {
            num(g(v, "used_percent")).unwrap_or(0.0) >= 100.0 && num(g(v, "resets_at")).unwrap_or(0.0) > now
        })
        .map(|(w, v)| (w.clone(), g(v, "resets_at").clone()))
        .collect();
    if g(g(info, "error"), "kind").as_str() == Some("usage_limit_exceeded") {
        if let Some(f) = full.into_iter().next() {
            return Some(f);
        }
        let mx = lm
            .values()
            .map(|v| if truthy(g(v, "resets_at")) { g(v, "resets_at").clone() } else { json!(0) })
            .fold(None::<Value>, |acc, v| match acc {
                None => Some(v),
                Some(a) => Some(if num(&v).unwrap_or(0.0) > num(&a).unwrap_or(0.0) { v } else { a }),
            });
        return Some(("limit".into(), mx.unwrap_or(Value::Null)));
    }
    full.into_iter().next()
}
