//! One-key actions and the hand-off start (handoffs/actions.py): start, prompt (startup-blocked retry), adopt, jump,
//! close (IR-04 identity match), reply, usage. The only paths that mutate Herdr:
//!     agent prompt   send()  <- start, prompt_pending
//!     tab close      close
//!     agent start / tab create   start
use crate::assess;
use crate::brief;
use crate::display;
use crate::error::{action, Error, Result};
use crate::herdr::Herdr;
use crate::ledger::{self, drop_prompt, keep_prompt, kept_prompt, valid_attempt, Ledger, ATTEMPT_PATTERN};
use crate::transcripts;
use crate::util::{abspath, expanduser, g, now_iso, obj, ostr, pyrepr, pyrepr_str, pystr, sha256_v, truthy, with, Ts};
use regex::Regex;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::sync::OnceLock;

fn name_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\A[a-z][a-z0-9_-]{0,31}\z").unwrap())
}

pub fn priority(phase: &str) -> Option<i32> {
    Some(match phase {
        "needs_user" | "startup_blocked" => 0,
        "limited" | "no_ack" | "no_report" => 1,
        "completed" => 2,
        _ => return None,
    })
}

pub fn default_name(kind: &str, attempt: &str) -> String {
    static A: OnceLock<(Regex, Regex, Regex)> = OnceLock::new();
    let (suffix, date, nonalnum) = A.get_or_init(|| {
        (Regex::new(r"\.(a\d+)$").unwrap(), Regex::new(r"-?\d{8}").unwrap(), Regex::new(r"[^a-z0-9]+").unwrap())
    });
    let m = suffix.captures(attempt).map(|c| c.get(1).unwrap().as_str().to_string());
    let head = attempt.split('.').next().unwrap_or("");
    let stem = date.replace_all(head, "").to_lowercase();
    let stem = nonalnum.replace_all(&stem, "-");
    let stem: String = crate::util::cut(stem.trim_matches('-'), 18);
    let full = format!("{kind}-{stem}-{}", m.as_deref().unwrap_or("a1"));
    crate::util::cut(&full, 32).trim_matches('-').to_string()
}

pub fn live_names(herdr: &Herdr) -> Result<HashSet<String>> {
    Ok(herdr.agents()?.iter().filter_map(|a| g(a, "name").as_str().map(String::from)).collect())
}

/// The preconditions of a start, for any name (default, --name or typed in the popup).
pub fn check_plan(name: &str, attempt: &str, ledger: Option<&Ledger>, live: &HashSet<String>) -> Result<()> {
    if !name_re().is_match(name) {
        return action(format!("agent name {} must match [a-z][a-z0-9_-]{{0,31}}", pyrepr_str(name)));
    }
    if live.contains(name) {
        return action(format!("an agent named {} is live; pick another name", pyrepr_str(name)));
    }
    if !valid_attempt(attempt) {
        return action(format!("attempt ID {} must match {}", pyrepr_str(attempt), ATTEMPT_PATTERN));
    }
    if let Some(l) = ledger {
        if l.entry(attempt)?.is_some() {
            return action(format!("attempt {attempt} is already in the ledger: attempt IDs are never reused"));
        }
    }
    Ok(())
}

pub struct StartArgs<'a> {
    pub brief: &'a str,
    pub kind: &'a str,
    pub name: Option<&'a str>,
    pub cwd: Option<&'a str>,
    pub attempt: Option<&'a str>,
    pub report: Option<&'a str>,
    pub prompt: Option<&'a str>,
    pub workspace: Option<&'a str>,
    pub native: Vec<String>,
}

/// Everything `start` will do, without doing it (also the --dry-run output).
pub fn plan_start(a: &StartArgs, ledger: Option<&Ledger>, live: &HashSet<String>) -> Result<Value> {
    let mut info = brief::load(a.brief).map_err(|e| Error::Action(format!("{}: {e}", a.brief)))?;
    if let Some(at) = a.attempt.filter(|x| !x.is_empty()) {
        info["attempt"] = json!(at);
    }
    let Some(attempt) = info["attempt"].as_str().map(String::from) else {
        return action(format!("no attempt ID in {}: add 'Attempt ID: <ID>.a1' or pass --attempt", a.brief));
    };
    info["ack"] = json!(format!("ACK {attempt}"));
    if let Some(r) = a.report.filter(|x| !x.is_empty()) {
        info["report"] = json!(r);
    }
    if a.kind != "codex" && a.kind != "claude" && a.kind != "agy" {
        return action(format!("kind {}: codex, claude or agy", pyrepr_str(a.kind)));
    }
    let name = a.name.filter(|x| !x.is_empty()).map(String::from).unwrap_or_else(|| default_name(a.kind, &attempt));
    check_plan(&name, &attempt, ledger, live)?;
    let ws_env = std::env::var("HERDR_WORKSPACE_ID").ok().filter(|v| !v.is_empty());
    let Some(workspace) = a.workspace.filter(|x| !x.is_empty()).map(String::from).or(ws_env) else {
        return action("no workspace: run inside Herdr or pass --workspace");
    };
    let report_path = info["report"]
        .as_str()
        .filter(|r| !r.is_empty())
        .map(|r| json!(abspath(&expanduser(r)).display().to_string()))
        .unwrap_or_else(|| info["report"].clone());
    let cwd_in = a
        .cwd
        .filter(|x| !x.is_empty())
        .map(String::from)
        .unwrap_or_else(|| std::env::current_dir().map(|d| d.display().to_string()).unwrap_or_else(|_| "/".into()));
    let prompt = a.prompt.filter(|x| !x.is_empty()).map(String::from).unwrap_or_else(|| brief::one_line_prompt(&info));
    Ok(obj(vec![
        ("attempt", json!(attempt)),
        ("ack", info["ack"].clone()),
        ("report", report_path),
        ("brief", info["brief"].clone()),
        ("name", json!(name)),
        ("kind", json!(a.kind)),
        ("cwd", json!(abspath(&expanduser(&cwd_in)).display().to_string())),
        ("workspace", json!(workspace)),
        ("native_args", json!(a.native)),
        ("prompt", json!(prompt)),
    ]))
}

/// The popup's final name goes back through plan_start's checks, against a fresh live-name list.
pub fn replan(plan: &Value, name: &str, ledger: &Ledger, herdr: &Herdr) -> Result<Value> {
    check_plan(name, plan["attempt"].as_str().unwrap_or(""), Some(ledger), &live_names(herdr)?)?;
    let mut p = plan.clone();
    p["name"] = json!(name);
    Ok(p)
}

fn identity(a: &Value) -> Value {
    json!({"pane_id": g(a, "pane_id"), "tab_id": g(a, "tab_id"), "workspace_id": g(a, "workspace_id"),
           "name": g(a, "name")})
}

pub fn start(plan: &Value, herdr: &Herdr, ledger: &Ledger) -> Result<Value> {
    let s = |k: &str| plan[k].as_str().unwrap_or("").to_string();
    let (attempt, name, prompt) = (s("attempt"), s("name"), s("prompt"));
    if prompt.contains(['\n', '\r']) {
        return action("the hand-off prompt is one line");
    }
    // compare-and-set: nobody took the attempt or the name since the plan was made
    let (tab, pane) = ledger.locked(|| -> Result<(String, String)> {
        check_plan(&name, &attempt, Some(ledger), &live_names(herdr)?)?;
        let (tab, pane) = herdr.tab_create(&s("workspace"), &s("cwd"), &name)?;
        ledger.append(
            "created",
            &attempt,
            None,
            vec![
                ("kind", plan["kind"].clone()),
                ("name", json!(name)),
                ("pane_id", json!(pane)),
                ("tab_id", json!(tab)),
                ("workspace_id", plan["workspace"].clone()),
                ("cwd", plan["cwd"].clone()),
                ("brief_path", plan["brief"].clone()),
                ("report_path", plan["report"].clone()),
                ("ack", plan["ack"].clone()),
                ("created_tab", json!(true)),
                ("adopted", json!(false)),
                ("prompt_sha256", sha256_v(Some(&prompt))),
                ("created_at", json!(now_iso())),
                ("source", json!({"kind": "action", "action": "start"})),
            ],
        )?; // before the agent starts: a crash leaves the tab id
        Ok((tab, pane))
    })?;
    let mut out = json!({"attempt": attempt, "name": name, "pane": pane, "tab": tab, "prompted": false});
    let native: Vec<String> = plan["native_args"].as_array().map(|a| a.iter().map(pystr).collect()).unwrap_or_default();
    let r = herdr.agent_start(&name, &s("kind"), &pane, &native, 60000);
    let err = g(&r, "error").clone();
    let err_s = if truthy(&err) { pystr(&err) } else { "{}".into() };
    let live = herdr.lookup(&pane);
    let src = json!({"kind": "action", "action": "start", "lookup": live.state});
    if live.state == "gone" {
        ledger.append(
            "phase",
            &attempt,
            None,
            vec![
                ("phase", json!("gone")),
                ("detail", json!(crate::util::cut(&format!("agent did not start: {err_s}"), 200))),
                ("source", src),
            ],
        )?;
        out["note"] = json!(format!("agent did not start: {err_s}; its tab {tab} is still open"));
        return Ok(out);
    }
    let a = if truthy(&live.agent) { live.agent.clone() } else { json!({}) };
    let st = g(&a, "agent_status").as_str();
    let ok = live.is_live()
        && g(&a, "pane_id").as_str() == Some(&pane)
        && g(&a, "name").as_str() == Some(&name)
        && matches!(st, Some("idle") | Some("done"))
        && !err_s.contains("not_ready");
    if !ok {
        // blocked at startup, or the status/identity cannot be confirmed: never prompt blind
        let why = if st == Some("blocked") || err_s.contains("not_ready") {
            "blocked at startup (trust dialog?)".to_string()
        } else {
            format!("not confirmed ready ({}, status {})", live.state, pyrepr(g(&a, "agent_status")))
        };
        keep_prompt(&attempt, &prompt)?;
        ledger.locked(|| {
            ledger.append(
                "phase",
                &attempt,
                None,
                vec![
                    ("phase", json!("startup_blocked")),
                    ("detail", json!(why)),
                    ("source", with(&src, vec![("status", g(&a, "agent_status").clone())])),
                ],
            )
        })?;
        if let Some(e) = ledger.entry(&attempt)? {
            display::show(herdr, &e, &Value::Null);
        }
        out["note"] = json!(format!("{why}: answer it in its tab, then `handoffs prompt {attempt}`"));
        return Ok(out);
    }
    send(ledger, herdr, &attempt, &pane, &prompt, with(&src, vec![("live", identity(&a))]), false)?;
    if let Some(e) = ledger.entry(&attempt)? {
        display::show(herdr, &e, &Value::Null);
    }
    out["prompted"] = json!(true);
    Ok(out)
}

/// The one prompt: intent record, send, delivery record. Caller holds the checks.
fn send(
    ledger: &Ledger,
    herdr: &Herdr,
    attempt: &str,
    pane: &str,
    text: &str,
    source: Value,
    attempt_recorded: bool,
) -> Result<()> {
    let sha = sha256_v(Some(text));
    if !attempt_recorded {
        ledger.locked(|| {
            ledger.append(
                "prompt_attempt",
                attempt,
                None,
                vec![("prompt_sha256", sha.clone()), ("source", source.clone())],
            )
        })?;
    }
    herdr.agent_prompt(pane, text)?;
    ledger.locked(|| {
        ledger.append("prompted", attempt, None, vec![("prompt_sha256", sha.clone()), ("source", source.clone())])
    })?;
    Ok(())
}

/// Send the stored one-line prompt of a hand-off recorded as startup_blocked; idempotent, compare-and-set.
pub fn prompt_pending(attempt: &str, herdr: &Herdr, ledger: &Ledger) -> Result<(bool, String)> {
    let Some(e) = ledger.entry(attempt)? else { return action(format!("unknown attempt {attempt}")) };
    if truthy(g(&e, "prompted_at")) {
        return Ok((false, format!("{attempt} was already prompted at {}", pystr(g(&e, "prompted_at")))));
    }
    if truthy(g(&e, "prompt_attempts")) {
        return action(format!(
            "{attempt}: an earlier send was attempted and its delivery is not recorded; inspect the pane yourself (never resend)"
        ));
    }
    if truthy(g(&e, "adopted")) || !truthy(g(&e, "created_tab")) {
        return action(format!("{attempt} was adopted: the plugin never prompts a pane it did not start"));
    }
    if g(&e, "phase").as_str() != Some("startup_blocked") {
        return action(format!("{attempt} is {}, not startup_blocked: nothing to retry", pystr(g(&e, "phase"))));
    }
    let text = kept_prompt(attempt).unwrap_or_default();
    if text.is_empty() || sha256_v(Some(&text)) != *g(&e, "prompt_sha256") {
        return action(format!("{attempt}: no stored prompt matching the recorded digest; start a new attempt"));
    }
    let pane = pystr(g(&e, "pane"));
    let live = herdr.lookup(&pane);
    if !live.is_live() {
        return action(format!("{attempt}: the agent is {} in Herdr ({}); nothing sent", live.state, live.err_text()));
    }
    let a = &live.agent;
    let want = json!({"pane_id": g(&e, "pane"), "tab_id": g(&e, "tab"), "workspace_id": g(&e, "workspace"),
                      "name": g(&e, "name")});
    if identity(a) != want {
        return action(format!(
            "{attempt}: live identity {} differs from the ledger's {}; nothing sent",
            pyrepr(&identity(a)),
            pyrepr(&want)
        ));
    }
    if !matches!(g(a, "agent_status").as_str(), Some("idle") | Some("done")) {
        return action(format!(
            "{attempt}: the agent is {}, not ready; answer its prompt first",
            pyrepr(g(a, "agent_status"))
        ));
    }
    let src = json!({"kind": "action", "action": "prompt", "live": identity(a)});
    let r = ledger.locked(|| -> Result<Option<String>> {
        let cur = ledger.entry(attempt)?.unwrap_or(json!({}));
        if truthy(g(&cur, "prompted_at"))
            || truthy(g(&cur, "prompt_attempts"))
            || g(&cur, "phase").as_str() != Some("startup_blocked")
        {
            return Ok(Some(format!("{attempt} changed while checking ({}); nothing sent", pystr(g(&cur, "phase")))));
        }
        ledger.append(
            "prompt_attempt",
            attempt,
            None,
            vec![("prompt_sha256", sha256_v(Some(&text))), ("source", src.clone())],
        )?;
        Ok(None)
    })?;
    if let Some(reason) = r {
        return Ok((false, reason));
    }
    send(ledger, herdr, attempt, &pane, &text, src, true)?;
    drop_prompt(attempt);
    if let Some(e) = ledger.entry(attempt)? {
        display::show(herdr, &e, &Value::Null);
    }
    Ok((true, String::new()))
}

/// Register a live agent the caller prompted itself. `since` (ISO) is when that prompt was sent.
pub fn adopt(
    target: &str,
    attempt: &str,
    herdr: &Herdr,
    ledger: &Ledger,
    report: Option<&str>,
    brief: Option<&str>,
    since: Option<&str>,
) -> Result<Value> {
    if !valid_attempt(attempt) {
        return action(format!("attempt ID {} must match {}", pyrepr_str(attempt), ATTEMPT_PATTERN));
    }
    if ledger.entry(attempt)?.is_some() {
        return action(format!("attempt {attempt} is already in the ledger"));
    }
    let live = herdr.lookup(target);
    if !live.is_live() {
        return action(format!("no live agent {} ({})", pyrepr_str(target), live.state));
    }
    let info = &live.agent;
    let report_v = report
        .filter(|r| !r.is_empty())
        .map(|r| json!(abspath(&expanduser(r)).display().to_string()))
        .unwrap_or_else(|| ostr(report));
    let rec = vec![
        ("kind", g(info, "agent").clone()),
        ("name", g(info, "name").clone()),
        ("pane_id", g(info, "pane_id").clone()),
        ("tab_id", g(info, "tab_id").clone()),
        ("workspace_id", g(info, "workspace_id").clone()),
        ("cwd", g(info, "cwd").clone()),
        ("brief_path", ostr(brief)),
        ("report_path", report_v),
        ("ack", json!(format!("ACK {attempt}"))),
        ("created_tab", json!(false)),
        ("adopted", json!(true)),
        ("prompt_sha256", Value::Null),
        ("created_at", json!(now_iso())),
        ("source", json!({"kind": "action", "action": "adopt"})),
    ];
    let name = g(info, "name").clone();
    let pane = g(info, "pane_id").clone();
    ledger.locked(|| -> Result<()> {
        if ledger.entry(attempt)?.is_some() {
            return action(format!("attempt {attempt} is already in the ledger"));
        }
        ledger.append("created", attempt, None, rec)?;
        ledger.append(
            "prompted",
            attempt,
            since.filter(|s| !s.is_empty()).map(String::from),
            vec![
                ("prompt_sha256", Value::Null),
                ("source", json!({"kind": "action", "action": "adopt", "note": "prompted by the caller"})),
            ],
        )?;
        Ok(())
    })?;
    Ok(json!({"attempt": attempt, "name": name, "pane": pane, "created_tab": false}))
}

/// Open hand-offs that need the person, most urgent first.
pub fn ranked(herdr: &Herdr, ledger: &Ledger) -> Result<Vec<(i32, Value)>> {
    let agents = herdr.agents()?;
    let live = |p: &Value| agents.iter().find(|a| g(a, "pane_id") == p && p.is_string());
    let mut out = vec![];
    for e in ledger.open_entries()? {
        let Some(a) = live(g(&e, "pane")) else { continue };
        let st = g(a, "agent_status").as_str();
        let phase = if st == Some("blocked") { "needs_user".to_string() } else { pystr(g(&e, "phase")) };
        if phase == "completed" && st != Some("done") {
            continue; // seen already (Herdr: done = idle and not yet seen)
        }
        if let Some(p) = priority(&phase) {
            out.push((p, e));
        }
    }
    // Same key as Python: priority, then the phase's ISO timestamp (oldest first; missing sorts first).
    out.sort_by(|a, b| {
        a.0.cmp(&b.0).then_with(|| {
            let ts = |e: &Value| g(e, "phase_ts").as_str().unwrap_or("").to_string();
            ts(&a.1).cmp(&ts(&b.1))
        })
    });
    Ok(out)
}

/// Focus the most urgent hand-off; with none, any blocked agent. Returns what it focused.
pub fn jump(herdr: &Herdr, ledger: &Ledger) -> Result<Option<Value>> {
    let r = ranked(herdr, ledger)?;
    if let Some((_, e)) = r.into_iter().next() {
        herdr.focus(g(&e, "pane").as_str().unwrap_or(""))?;
        return Ok(Some(e));
    }
    for a in herdr.agents()? {
        if g(&a, "agent_status").as_str() == Some("blocked") {
            herdr.focus(g(&a, "pane_id").as_str().unwrap_or(""))?;
            return Ok(Some(json!({"pane": g(&a, "pane_id"), "name": g(&a, "name"), "phase": "needs_user"})));
        }
    }
    Ok(None)
}

/// Close candidates: completed hand-offs whose tab this plugin created and has not closed.
pub fn finished(ledger: &Ledger) -> Result<Vec<Value>> {
    Ok(ledger
        .open_entries()?
        .into_iter()
        .filter(|e| {
            truthy(g(e, "created_tab"))
                && !truthy(g(e, "adopted"))
                && truthy(g(e, "tab"))
                && g(e, "phase").as_str() == Some("completed")
        })
        .collect())
}

/// (ok, live tuple, reason): ok only when the live (workspace, tab, root pane, agent name) equals the ledger's, the
/// hand-off is ours, and the tab holds nothing but that pane.
pub fn resolve_close(e: &Value, herdr: &Herdr) -> (bool, Value, String) {
    if !truthy(g(e, "created_tab")) || truthy(g(e, "adopted")) {
        return (false, Value::Null, "adopted tab: never closed by the plugin".into());
    }
    if g(e, "phase").as_str() != Some("completed") {
        return (false, Value::Null, format!("phase {}, not completed", pystr(g(e, "phase"))));
    }
    let want = json!({"workspace_id": g(e, "workspace"), "tab_id": g(e, "tab"), "pane_id": g(e, "pane"),
                      "name": g(e, "name")});
    let live = herdr.lookup(g(e, "pane").as_str().unwrap_or(""));
    if !live.is_live() {
        return (false, Value::Null, format!("agent {} in Herdr: close the tab yourself if it is yours", live.state));
    }
    let mut got = serde_json::Map::new();
    for k in ["workspace_id", "tab_id", "pane_id", "name"] {
        got.insert(k.into(), g(&live.agent, k).clone());
    }
    let got = Value::Object(got);
    if got != want {
        return (
            false,
            got.clone(),
            format!("live identity {} differs from the ledger's {}", pyrepr(&got), pyrepr(&want)),
        );
    }
    let tab_id = pystr(g(e, "tab"));
    let tab = herdr.tab_get(&tab_id);
    if !tab.is_live() {
        return (false, got, format!("tab {tab_id} {} in Herdr", tab.state));
    }
    let ws = g(&tab.agent, "workspace_id");
    let pc = g(&tab.agent, "pane_count");
    if !(ws.is_null() || ws == &want["workspace_id"]) || pc.as_i64() != Some(1) {
        return (false, got, format!("tab {tab_id} now holds {} panes (repurposed)", pystr(pc)));
    }
    (true, got, "match".into())
}

/// Close the given hand-offs' tabs after a fresh identity match (compare-and-set).
pub fn close(entries: &[Value], herdr: &Herdr, ledger: &Ledger) -> Result<Vec<Value>> {
    let mut out = vec![];
    for given in entries {
        let attempt = pystr(g(given, "attempt"));
        let r = ledger.locked(|| -> Result<Value> {
            let Some(e) = ledger.entry(&attempt)? else {
                return Ok(json!({"attempt": attempt, "result": "refused", "reason": "unknown attempt"}));
            };
            if ledger::closed(&e) {
                return Ok(json!({"attempt": attempt, "result": "already_closed", "reason": "closed earlier"}));
            }
            let (ok, got, why) = resolve_close(&e, herdr);
            if !ok {
                return Ok(json!({"attempt": attempt, "result": "refused", "reason": why, "live": got}));
            }
            let tab = pystr(g(&e, "tab"));
            if let Err(err) = herdr.tab_close(&tab) {
                return Ok(
                    json!({"attempt": attempt, "result": "refused", "reason": format!("tab close failed: {err}")}),
                );
            }
            ledger.append(
                "phase",
                &attempt,
                None,
                vec![
                    ("phase", json!("closed")),
                    ("detail", json!(format!("tab {tab} closed"))),
                    ("source", json!({"kind": "action", "action": "close", "live": got})),
                ],
            )?;
            crate::titles::drop(&attempt);
            Ok(json!({"attempt": attempt, "result": "closed", "reason": "match", "live": got}))
        })?;
        out.push(r);
    }
    Ok(out)
}

/// (source, text): the transcript's last reply, else the screen (labelled; never ACK evidence).
pub fn reply(target: &str, herdr: &Herdr, ledger: &Ledger) -> Result<(String, String)> {
    let lines = 120;
    let e = ledger.find(target)?;
    let key = e.as_ref().map(|e| pystr(g(e, "pane"))).unwrap_or_else(|| target.to_string());
    let Some(info) = herdr.agent(&key) else { return action(format!("no live agent {}", pyrepr_str(target))) };
    let entry = e.as_ref().unwrap_or(&Value::Null);
    let since = assess::since_of(entry);
    let tr = transcripts::for_agent(&assess::transcript_agent(entry, &info), since.as_deref());
    if let Some(tr) = &tr {
        let last = g(tr, "last_reply");
        if let Some(t) = g(last, "text").as_str().filter(|t| !t.is_empty()) {
            return Ok((format!("transcript {} ({})", pystr(g(tr, "file")), pystr(g(last, "t"))), t.to_string()));
        }
    }
    let pane = pystr(g(&info, "pane_id"));
    for src in ["recent-unwrapped", "recent"] {
        let text = herdr.read(&pane, src, lines)?;
        if !text.trim().is_empty() {
            return Ok((format!("screen ({src}, {lines} lines)"), text));
        }
    }
    Ok(("screen".into(), String::new()))
}

pub fn usage(target: &str, herdr: &Herdr, ledger: &Ledger) -> Result<Value> {
    let e = ledger.find(target)?;
    let key = e.as_ref().map(|e| pystr(g(e, "pane"))).unwrap_or_else(|| target.to_string());
    let info = herdr.agent(&key);
    if info.is_none() {
        if let Some(u) = e.as_ref().map(|e| g(e, "usage")).filter(|u| truthy(u)) {
            return Ok(u.clone());
        }
    }
    let entry = e.as_ref().unwrap_or(&Value::Null);
    let since = assess::since_of(entry);
    match transcripts::for_agent(&assess::transcript_agent(entry, &info.unwrap_or(json!({}))), since.as_deref()) {
        Some(tr) if truthy(&tr) => Ok(tr),
        _ => action(format!("no transcript found for {}", pyrepr_str(target))),
    }
}

/// "12m" / "1.6h" since an ISO time; "" when it cannot be read.
pub fn age(iso: &Value, now: Option<Ts>) -> String {
    let Some(t) = iso.as_str().and_then(crate::util::parse_ts) else { return String::new() };
    let s = now.unwrap_or_else(Ts::now).minus(&t);
    if s < 5400.0 {
        format!("{:.0}m", s / 60.0)
    } else {
        format!("{:.1}h", s / 3600.0)
    }
}
