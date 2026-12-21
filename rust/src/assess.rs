//! The phase of one hand-off: a pure decision from the ledger entry, Herdr's live record, the transcript and the
//! report file (`evaluate`), plus the I/O that gathers those facts (`gather`). Same rules as handoffs/assess.py
//! (phases, evidence per transition, IR-02 debounce from the idle/done transition, the screen never ACK evidence).
use crate::error::Result;
use crate::herdr::{Herdr, Lookup};
use crate::transcripts;
use crate::util::{cut, expanduser, g, num, obj, parse_v, pyrepr, pystr, truthy, with, Ts};
use regex::Regex;
use serde_json::{json, Value};
use std::sync::OnceLock;

pub const ACTIONABLE: [&str; 7] =
    ["startup_blocked", "needs_user", "limited", "no_ack", "no_report", "completed", "gone"];
pub const FINAL: [&str; 2] = ["completed", "closed"];
pub const WAIT_FOR_PROMPT: [&str; 2] = ["created", "startup_blocked"];

pub fn is(v: &Value, set: &[&str]) -> bool {
    v.as_str().map(|s| set.contains(&s)).unwrap_or(false)
}

fn reason_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"(?i)(Reason:|Would you like|Allow|approve|\[y/n\]|Do you want|trust)").unwrap())
}

/// Python str.splitlines() boundaries.
pub fn splitlines(t: &str) -> Vec<&str> {
    let mut out = vec![];
    let mut start = 0;
    let b: Vec<(usize, char)> = t.char_indices().collect();
    let mut i = 0;
    while i < b.len() {
        let (pos, c) = b[i];
        let brk =
            matches!(c, '\n' | '\r' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}');
        if brk {
            out.push(&t[start..pos]);
            let mut next = pos + c.len_utf8();
            if c == '\r' && i + 1 < b.len() && b[i + 1].1 == '\n' {
                next += 1;
                i += 1;
            }
            start = next;
        }
        i += 1;
    }
    if start < t.len() {
        out.push(&t[start..]);
    }
    out
}

pub fn blocked_reason(screen: Option<&str>) -> String {
    let lines: Vec<&str> =
        splitlines(screen.unwrap_or("")).into_iter().map(str::trim).filter(|l| !l.is_empty()).collect();
    for (i, ln) in lines.iter().enumerate() {
        if reason_re().is_match(ln) {
            return cut(&lines[i..(i + 3).min(lines.len())].join(" "), 200);
        }
    }
    lines.last().map(|l| cut(l, 200)).unwrap_or_default()
}

pub fn first_line(text: &str) -> String {
    splitlines(text).into_iter().map(str::trim).find(|l| !l.is_empty()).unwrap_or("").to_string()
}

/// The brief's contract: the first line of the final reply is exactly the ACK.
pub fn exact_ack(reply: &Value, ack: &str) -> bool {
    !ack.is_empty() && first_line(g(reply, "text").as_str().unwrap_or("")) == ack
}

/// ("none" | "ok" | "missing" | "stale", mtime ISO or None). Stale = last written before the prompt.
pub fn report_state(path: &Value, since: Option<Ts>) -> (String, Option<String>) {
    let Some(p) = path.as_str().filter(|p| !p.is_empty()) else { return ("none".into(), None) };
    let Some(mt) = crate::util::mtime(&expanduser(p)) else { return ("missing".into(), None) };
    let mt = Ts::local_secs(mt);
    if let Some(s) = since {
        if mt < s.add_secs(-1.0) {
            return ("stale".into(), Some(mt.iso_ms()));
        }
    }
    ("ok".into(), Some(mt.iso_ms()))
}

#[derive(Clone, Debug, Default)]
pub struct Facts {
    pub transcript: Option<Value>,
    pub transcript_mtime: Option<Ts>,
    pub report: (String, Option<String>),
    pub screen: Option<String>,
}

impl Facts {
    pub fn empty() -> Facts {
        Facts { report: ("none".into(), None), ..Default::default() }
    }
}

/// The earliest start of a transcript found without a session id (assess.py since_of): None for an adopted pane,
/// whose agent's session predates the adoption.
pub fn since_of(entry: &Value) -> Option<String> {
    if truthy(g(entry, "adopted")) {
        return None;
    }
    let p = g(entry, "prompted_at");
    let v = if truthy(p) { p } else { g(entry, "created_at") };
    v.as_str().map(String::from)
}

/// The facts `evaluate` needs that cost I/O: transcript (summary, mtime), report, and for a blocked agent one bounded
/// read of the visible screen. Nothing here is a Herdr mutation.
pub fn gather(entry: &Value, live: Option<&Lookup>, herdr: &Herdr) -> Result<Facts> {
    let mut facts = Facts::empty();
    let Some(live) = live.filter(|l| l.is_live()) else { return Ok(facts) };
    let ta = transcript_agent(entry, &live.agent);
    let (a, la) = (&ta, &live.agent);
    let prompted = parse_v(g(entry, "prompted_at"));
    if let Some(f) = transcripts::locate(a, since_of(entry).as_deref()) {
        if let Some(mt) = crate::util::mtime(&f) {
            facts.transcript_mtime = Some(Ts::local_secs(mt));
            facts.transcript = Some(transcripts::parse_for_kind(g(a, "agent").as_str(), &f));
        }
    }
    facts.report = report_state(g(entry, "report"), prompted);
    if g(la, "agent_status").as_str() == Some("blocked") {
        facts.screen = Some(herdr.read(g(la, "pane_id").as_str().unwrap_or(""), "visible", 40)?);
    }
    Ok(facts)
}

/// {agent, kind, value} of the session Herdr reports for a live record (Herdr 0.9.5 integrations), or None.
pub fn session_of(agent: &Value) -> Option<Value> {
    let s = g(agent, "agent_session");
    match g(s, "value").as_str() {
        Some(v) if s.is_object() && !v.is_empty() => {
            Some(json!({"agent": g(s, "agent"), "kind": g(s, "kind"), "value": v}))
        }
        _ => None,
    }
}

/// The live record for transcript lookup, completed from the ledger (assess.py transcript_agent): the kind recorded
/// at creation when Herdr's record has none, and the bound session when Herdr reports none.
pub fn transcript_agent(entry: &Value, agent: &Value) -> Value {
    let mut a = if agent.is_object() { agent.clone() } else { json!({}) };
    if !truthy(g(&a, "agent")) && truthy(g(entry, "kind")) {
        a["agent"] = g(entry, "kind").clone();
    }
    let bound = g(entry, "session");
    let bound_agent = g(bound, "agent");
    if session_of(&a).is_none()
        && bound.is_object()
        && truthy(g(bound, "value"))
        && (bound_agent.is_null() || bound_agent == g(&a, "agent"))
    {
        a["agent_session"] = bound.clone();
    }
    a
}

/// The live record is this hand-off's agent: same pane, and the same name when both have one.
pub fn same_agent(entry: &Value, agent: &Value) -> bool {
    if !truthy(agent) || g(agent, "pane_id") != g(entry, "pane") {
        return false;
    }
    !(truthy(g(entry, "name")) && truthy(g(agent, "name")) && g(agent, "name") != g(entry, "name"))
}

#[derive(Clone, Debug, Default)]
pub struct Eval {
    pub phase: Option<String>,
    pub detail: String,
    pub source: Value,
    pub ack_state: Option<String>,
    pub pending: Option<String>,
    pub status: Value,
    pub transcript: Option<Value>,
}

impl Eval {
    pub fn to_value(&self) -> Value {
        obj(vec![
            ("phase", crate::util::ostr(self.phase.as_deref())),
            ("detail", json!(self.detail)),
            ("source", self.source.clone()),
            ("ack_state", crate::util::ostr(self.ack_state.as_deref())),
            ("pending", crate::util::ostr(self.pending.as_deref())),
            ("status", self.status.clone()),
            ("transcript", self.transcript.clone().unwrap_or(Value::Null)),
        ])
    }
}

/// Decide the next phase (handoffs/assess.py evaluate, line for line).
pub fn evaluate(entry: &Value, live: Option<&Lookup>, facts: &Facts, now: Ts, cfg: &Value) -> Eval {
    let cur = g(entry, "phase").as_str().unwrap_or("");
    let out = Eval { transcript: facts.transcript.clone(), ..Default::default() };
    if truthy(g(entry, "closed")) || FINAL.contains(&cur) {
        return Eval { pending: Some("final".into()), ..out };
    }
    let live = match live {
        Some(l) if l.state != "unknown" => l,
        Some(l) => {
            return Eval {
                pending: Some(format!("herdr unknown: {}", cut(l.error.as_deref().unwrap_or(""), 120))),
                ..out
            }
        }
        None => return Eval { pending: Some("herdr unknown: ".into()), ..out },
    };
    let mut herdr_src = json!({"kind": "herdr", "pane_id": g(entry, "pane")});
    if live.state == "gone" || !same_agent(entry, &live.agent) {
        let detail = if live.state == "gone" {
            "agent not found".to_string()
        } else {
            let nm = if truthy(g(&live.agent, "name")) { g(&live.agent, "name") } else { g(&live.agent, "agent") };
            format!("pane {} now runs {}", pystr(g(entry, "pane")), pyrepr(nm))
        };
        return Eval {
            phase: if cur == "gone" { None } else { Some("gone".into()) },
            detail,
            source: with(&herdr_src, vec![("lookup", json!(live.state))]),
            ..out
        };
    }
    let a = &live.agent;
    let status = g(a, "agent_status").clone();
    let out = Eval { status: status.clone(), ..out };
    herdr_src = with(&herdr_src, vec![("status", status.clone()), ("state_seq", g(a, "state_change_seq").clone())]);
    if cur == "gone" {
        return Eval {
            phase: Some("working".into()),
            detail: format!("recovered: agent live ({})", pystr(&status)),
            source: with(&herdr_src, vec![("recovered", json!(true))]),
            ..out
        };
    }
    if WAIT_FOR_PROMPT.contains(&cur) || !truthy(g(entry, "prompted_at")) {
        return Eval { pending: Some("not prompted".into()), ..out };
    }
    let st = status.as_str();
    if st == Some("blocked") {
        if cur == "needs_user" {
            return out;
        }
        return Eval {
            phase: Some("needs_user".into()),
            detail: blocked_reason(facts.screen.as_deref()),
            source: with(&herdr_src, vec![("screen", json!("visible, 40 lines"))]),
            ..out
        };
    }
    if st == Some("working") {
        if cur == "working" {
            return out;
        }
        return Eval { phase: Some("working".into()), detail: String::new(), source: herdr_src, ..out };
    }
    if !matches!(st, Some("idle") | Some("done")) {
        return Eval { pending: Some(format!("status {}", pyrepr(&status))), ..out };
    }

    let idle_since = parse_v(g(entry, "idle_since")).unwrap_or(now);
    let idle_since = idle_since.max(parse_v(g(entry, "prompted_at")).unwrap_or(idle_since));
    let idle_for = now.minus(&idle_since);
    if idle_for < crate::paths::cfg_f(cfg, "settle_s", 20.0) {
        return Eval { pending: Some("settling".into()), ..out };
    }
    if let Some(tmt) = facts.transcript_mtime {
        if now.minus(&tmt) < crate::paths::cfg_f(cfg, "stable_s", 3.0) {
            return Eval { pending: Some("transcript changing".into()), ..out };
        }
    }

    let mut tr = facts.transcript.clone();
    let prompted = parse_v(g(entry, "prompted_at"));
    let ack = g(entry, "ack").as_str().unwrap_or("").to_string();
    let reply = tr.as_ref().map(|t| g(t, "last_reply").clone()).filter(truthy).unwrap_or(Value::Null);
    let reply_t = parse_v(g(&reply, "t"));
    let fresh = truthy(&reply) && matches!((reply_t, prompted), (Some(r), Some(p)) if r > p);
    let tr_src = json!({
        "kind": "transcript",
        "file": tr.as_ref().map(|t| g(t, "file").clone()).unwrap_or(Value::Null),
        "parser": transcripts::PARSER,
        "reply_ts": if fresh { g(&reply, "t").clone() } else { Value::Null },
        "idle_since": g(entry, "idle_since"),
    });
    let entry_ack_state = g(entry, "ack_state").as_str().map(String::from);
    let go = |phase: &str, detail: String, source: Value, ack_state: Option<&str>| -> Eval {
        if phase == cur && ack_state.map(String::from) == entry_ack_state {
            return out.clone();
        }
        Eval {
            phase: Some(phase.into()),
            detail: cut(&detail, 200),
            source,
            ack_state: ack_state.map(String::from),
            ..out.clone()
        }
    };

    let ack_ok = fresh && exact_ack(&reply, &ack);
    if let Some(t) = tr.as_mut().filter(|t| truthy(t)) {
        if !ack_ok {
            let err = g(t, "error").clone();
            let err_t = parse_v(g(&err, "t"));
            if g(&err, "kind").as_str() == Some("usage_limit_exceeded") {
                if let (Some(et), Some(p)) = (err_t, prompted) {
                    if et <= p {
                        t["error"] = Value::Null; // a limit hit before this prompt belongs to an earlier task
                    }
                }
            }
            if let Some((w, resets)) = transcripts::limit_hit(t, now.secs()) {
                let when = match num(&resets) {
                    Some(x) if truthy(&resets) && (-62135596800.0..253402300800.0).contains(&x) => {
                        Ts::local_secs(x).strftime("%H:%M")
                    }
                    _ => "?".into(),
                };
                return go(
                    "limited",
                    format!("{w} limit, resets {when}"),
                    with(&tr_src, vec![("resets_at", resets)]),
                    None,
                );
            }
        }
    }
    let Some(_) = tr else {
        return go(
            "no_ack",
            "ACK unknown: no readable transcript (the screen is never ACK evidence)".into(),
            with(&tr_src, vec![("kind", json!("transcript_missing"))]),
            Some("unknown"),
        );
    };
    if !ack_ok {
        if !fresh {
            return go("no_ack", "no agent reply after the prompt".into(), tr_src, Some("absent"));
        }
        let fl = first_line(g(&reply, "text").as_str().unwrap_or(""));
        return go("no_ack", format!("reply without {ack}: {}", cut(&fl, 120)), tr_src, Some("absent"));
    }
    let (rstate, rmtime) = facts.report.clone();
    if rstate == "none" || rstate == "ok" {
        return go(
            "completed",
            ack.clone(),
            with(
                &tr_src,
                vec![
                    ("kind", json!("transcript+file")),
                    ("report", g(entry, "report").clone()),
                    ("report_mtime", crate::util::ostr(rmtime.as_deref())),
                ],
            ),
            None,
        );
    }
    if idle_for < crate::paths::cfg_f(cfg, "report_grace_s", 120.0) {
        return Eval { pending: Some("waiting for the report".into()), ..out };
    }
    let what = if rstate == "stale" { "older than the prompt" } else { "missing" };
    go(
        "no_report",
        format!("report {what}: {}", pystr(g(entry, "report"))),
        with(
            &tr_src,
            vec![
                ("kind", json!("transcript+file")),
                ("report", g(entry, "report").clone()),
                ("report_state", json!(rstate)),
            ],
        ),
        None,
    )
}

/// `41.2k out · 23 min · peak 162k` (Claude) / `49.4k out · 21 min` (Codex).
pub fn tokens_summary(tr: &Value) -> String {
    if !truthy(tr) {
        return String::new();
    }
    let mut parts = vec![
        format!("{:.1}k out", num(g(tr, "output_tokens")).unwrap_or(0.0) / 1000.0),
        format!("{:.0} min", num(g(tr, "wall_s")).unwrap_or(0.0) / 60.0),
    ];
    if truthy(g(tr, "peak_context")) {
        parts.push(format!("peak {:.0}k", num(g(tr, "peak_context")).unwrap_or(0.0) / 1000.0));
    }
    parts.join(" · ")
}

pub fn limit_summary(tr: &Value) -> String {
    let lim = g(tr, "limit");
    let Some(m) = lim.as_object() else { return String::new() };
    m.iter()
        .filter_map(|(w, v)| match g(v, "used_percent") {
            Value::Number(n) => Some(format!("{} {:.0}%", w, n.as_f64().unwrap_or(0.0))),
            Value::Bool(b) => Some(format!("{} {:.0}%", w, if *b { 1.0 } else { 0.0 })),
            _ => None,
        })
        .collect::<Vec<_>>()
        .join(" · ")
}
