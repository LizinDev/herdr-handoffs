//! `handoffs watch`: the replacement for herdr-local's watch-agent.sh, for the parent session (handoffs/watch.py).
//! Runs the per-attempt observer in this process and prints the actionable transitions the ledger records for the
//! attempt, whoever recorded them. Event-driven over the socket when there is one, polling otherwise; ACK only from
//! the transcript; bounded. Exit codes: 0 completed, 1 gone/closed or error, 2 another actionable result, 3 timeout.
//! With a record (`watch --json`), run() fills it with the final result (final_record) or with an "error".
use crate::assess::{self, ACTIONABLE};
use crate::error::Result;
use crate::herdr::{Herdr, Next, Subscription};
use crate::ledger::Ledger;
use crate::observer::{Observer, FOLLOWUP, STOP};
use crate::util::{cut, g, pystr, truthy, Ts};
use crate::{paths, PLUGIN_ID};
use serde_json::{json, Value};
use std::io::Write;
use std::time::Instant;

pub fn plugin_enabled(herdr: &Herdr) -> bool {
    let Ok(Some(r)) = herdr.plugin_list(PLUGIN_ID) else { return false };
    g(g(&r, "result"), "plugins")
        .as_array()
        .map(|ps| {
            ps.iter().any(|p| {
                let id = if p.get("plugin_id").is_some() { g(p, "plugin_id") } else { g(p, "id") };
                id.as_str() == Some(PLUGIN_ID) && truthy(g(p, "enabled"))
            })
        })
        .unwrap_or(false)
}

pub fn line(entry: &Value, phase: &str, detail: &Value) -> String {
    let t = Ts::now().strftime("%H:%M:%S");
    let tag = if phase == "no_ack" && g(entry, "ack_state").as_str() == Some("unknown") {
        "ACK_UNKNOWN".to_string()
    } else {
        phase.to_uppercase()
    };
    let mut s = format!("{t} {tag} {} {}", pystr(g(entry, "name")), pystr(g(entry, "attempt")));
    if phase == "completed" {
        s += &format!(" — {}", pystr(g(entry, "ack")));
        if truthy(g(entry, "report")) {
            s += &format!(" · report {}", pystr(g(entry, "report")));
        }
        let u = g(entry, "usage");
        if truthy(u) {
            s += &format!(" · {}", assess::tokens_summary(u));
        }
    } else if truthy(detail) {
        s += &format!(" — {}", pystr(detail));
    }
    if phase == "needs_user" || phase == "startup_blocked" {
        let tab = if truthy(g(entry, "tab")) { g(entry, "tab") } else { g(entry, "pane") };
        s += &format!(" (tab {})", pystr(tab));
    }
    cut(&s, 300)
}

/// wake(timeout) for the observer: true on a Herdr event for the pane, false on a quiet tick.
struct Events<'a> {
    herdr: &'a Herdr,
    pane: String,
    sub: Option<Subscription>,
    failures: u32,
}

impl Events<'_> {
    fn wake(&mut self, timeout: f64) -> bool {
        if self.failures >= 3 {
            std::thread::sleep(std::time::Duration::from_secs_f64(timeout.max(0.0)));
            return false;
        }
        if self.sub.is_none() {
            let subs = json!([{"type": "pane.agent_status_changed", "pane_id": self.pane}, {"type": "pane.closed"},
                              {"type": "pane.exited"}]);
            match self.herdr.subscribe(subs, timeout) {
                Ok(s) => self.sub = Some(s),
                Err(_) => {
                    self.failures += 1;
                    std::thread::sleep(std::time::Duration::from_secs_f64(timeout.clamp(0.0, 1.0)));
                    return true; // re-read Herdr: we may have missed an event
                }
            }
        }
        let sub = self.sub.as_mut().unwrap();
        loop {
            match sub.next() {
                Ok(Next::Event(ev)) => {
                    self.failures = 0;
                    let p = g(g(&ev, "data"), "pane_id");
                    if p.is_null() || p.as_str() == Some(&self.pane) {
                        return true;
                    }
                }
                Ok(Next::Timeout) => {
                    self.failures = 0;
                    return false;
                }
                Ok(Next::Closed) | Err(_) => {
                    self.sub = None; // stream ended (server restart): resubscribe, and re-read Herdr now
                    self.failures += 1;
                    return true;
                }
            }
        }
    }
}

pub struct Opts {
    pub exit_on: String,
    pub blocked: String,
    pub heartbeat: Option<f64>,
    pub poll: f64,
    pub timeout: Option<f64>,
    /// print the lines on stderr (`watch --json`: stdout carries only the final JSON object)
    pub to_stderr: bool,
}

/// The `watch --json` result: how the watch ended (`outcome`, one per exit code; 1 is "gone" or "closed") and the
/// hand-off as the ledger has it then (watch.final in the Python package).
pub fn final_record(entry: &Value, code: i32) -> Value {
    let closed = truthy(g(entry, "closed")) && g(entry, "phase").as_str() != Some("gone");
    let outcome = match code {
        0 => "completed",
        1 if closed => "closed",
        1 => "gone",
        3 => "timeout",
        _ => "actionable",
    };
    let detail = if truthy(g(entry, "detail")) { g(entry, "detail").clone() } else { Value::Null };
    json!({"attempt": g(entry, "attempt"), "name": g(entry, "name"), "outcome": outcome, "phase": g(entry, "phase"),
           "ack_state": g(entry, "ack_state"), "detail": detail, "timed_out": code == 3})
}

pub fn run(key: &str, o: &Opts, herdr: &Herdr, ledger: &Ledger, record: Option<&mut Value>) -> Result<i32> {
    let say = |s: String| {
        if o.to_stderr {
            let mut l = std::io::stderr().lock();
            let _ = writeln!(l, "{s}");
            let _ = l.flush();
        } else {
            let mut l = std::io::stdout().lock();
            let _ = writeln!(l, "{s}");
            let _ = l.flush();
        }
    };
    let Some(entry) = ledger.find(key) else {
        let msg =
            format!("no hand-off '{key}' in the ledger ({}); register it with `handoffs adopt`", ledger.path.display());
        say(format!("ERROR {msg}"));
        if let Some(r) = record {
            *r = json!({"error": {"code": "not_found", "message": msg}});
        }
        return Ok(1);
    };
    let attempt = pystr(g(&entry, "attempt"));
    let code = follow(&entry, &attempt, o, herdr, ledger, &say)?;
    if let Some(r) = record {
        *r = final_record(&ledger.entry(&attempt).unwrap_or_else(|| entry.clone()), code);
    }
    Ok(code)
}

fn follow(entry: &Value, attempt: &str, o: &Opts, herdr: &Herdr, ledger: &Ledger, say: &dyn Fn(String)) -> Result<i32> {
    let entry = entry.clone();
    let attempt = attempt.to_string();
    let mut cfg = paths::config();
    let print_blocked = o.blocked == "print" || (o.blocked == "auto" && !plugin_enabled(herdr));
    if let Some(h) = o.heartbeat.filter(|h| *h != 0.0) {
        cfg["tick_s"] = json!(h);
    }
    if herdr.socket_path.is_none() {
        cfg["herdr_recheck_s"] = json!(o.poll);
    }
    let mut events =
        herdr.socket_path.as_ref().map(|_| Events { herdr, pane: pystr(g(&entry, "pane")), sub: None, failures: 0 });
    let mut seen = if assess::is(g(&entry, "phase"), &ACTIONABLE) {
        g(&entry, "phase_seq").as_i64().unwrap_or(0) - 1
    } else {
        g(&entry, "last_seq").as_i64().unwrap_or(0)
    };
    let start = Instant::now();
    let mut code: Option<i32> = None;
    let timeout_s = o.timeout.filter(|t| *t != 0.0);
    let mut on_step = |res: &crate::observer::StepResult| -> bool {
        for r in ledger.since(&attempt, seen) {
            seen = g(&r, "seq").as_i64().unwrap_or(seen);
            let ev = g(&r, "event").as_str().unwrap_or("");
            if ev != "phase" && ev != "prompted" {
                continue;
            }
            let phase = g(&r, "phase").as_str().unwrap_or("working").to_string();
            let mut e = ledger.entry(&attempt).unwrap_or_else(|| entry.clone());
            if !ACTIONABLE.contains(&phase.as_str()) || (phase == "needs_user" && !print_blocked) {
                continue;
            }
            e["ack_state"] = g(&r, "ack_state").clone();
            say(line(&e, &phase, g(&r, "detail")));
            if phase == "completed" {
                code = Some(0);
            } else if phase == "gone" {
                code = Some(1);
            } else if o.exit_on == "actionable" || phase == "limited" {
                code = Some(2);
            }
        }
        if code.is_none() {
            if let Some(t) = timeout_s {
                if start.elapsed().as_secs_f64() >= t {
                    let e = res.entry.clone().unwrap_or_else(|| entry.clone());
                    say(format!("TIMEOUT {} {attempt} still {}", pystr(g(&e, "name")), pystr(g(&e, "phase"))));
                    code = Some(3);
                }
            }
        }
        code.is_none()
    };
    let mut obs = Observer::new(&attempt, herdr, ledger, cfg);
    // no overall cap without --timeout (a hand-off may work for hours); the follow-up window still bounds it
    let max_s = timeout_s.unwrap_or(f64::INFINITY);
    let last = {
        let mut wake_fn;
        let wake: Option<&mut dyn FnMut(f64) -> bool> = match events.as_mut() {
            Some(ev) => {
                wake_fn = move |t: f64| ev.wake(t);
                Some(&mut wake_fn)
            }
            None => None,
        };
        obs.run(wake, false, Some(max_s), Some(&mut on_step))?
    };
    if let Some(c) = code {
        return Ok(c);
    }
    let e = ledger.entry(&attempt).unwrap_or(json!({}));
    let last = last.unwrap_or_default();
    if truthy(g(&e, "closed")) || last == "closed" {
        return Ok(1);
    }
    if STOP.contains(&last.as_str()) {
        return Ok(match last.as_str() {
            "completed" => 0,
            "gone" => 1,
            _ => 2,
        });
    }
    if FOLLOWUP.contains(&last.as_str()) {
        return Ok(2);
    }
    say(format!("TIMEOUT {} {attempt} still {last}", pystr(g(&e, "name"))));
    Ok(3)
}
