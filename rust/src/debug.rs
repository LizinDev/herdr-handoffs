//! `handoffs debug <what> ...`: the pure parts of the plugin as JSON, for the differential tests against the Python
//! package (tests/test_native_parity.py). Never mutates anything; not used by Herdr.
use crate::error::{action, Result};
use crate::herdr::Lookup;
use crate::util::{dumps, g, parse_v, pystr, Ts};
use crate::{actions, assess, board, brief, display, live, transcripts};
use serde_json::{json, Value};
use std::io::Read;

fn stdin_json() -> Value {
    let mut s = String::new();
    let _ = std::io::stdin().read_to_string(&mut s);
    crate::util::loads(&s).unwrap_or(Value::Null)
}

fn lookup(v: &Value) -> Option<Lookup> {
    if v.is_null() {
        return None;
    }
    let state: &'static str = match g(v, "state").as_str() {
        Some("live") => "live",
        Some("gone") => "gone",
        _ => "unknown",
    };
    Some(Lookup { state, agent: g(v, "agent").clone(), error: g(v, "error").as_str().map(String::from) })
}

pub fn main(what: &str, rest: &[String]) -> Result<i32> {
    let arg = |i: usize| rest.get(i).cloned().unwrap_or_default();
    let out = match what {
        "brief" => {
            let mut info = brief::load(&arg(0)).map_err(|e| crate::error::Error::Action(e.to_string()))?;
            info["prompt"] = json!(brief::one_line_prompt(&info));
            info
        }
        "classify" => {
            let d = stdin_json();
            let v: Vec<Value> = d.as_array().cloned().unwrap_or_default();
            json!(v.iter().map(|c| live::classify(&c[0], &c[1])).collect::<Vec<_>>())
        }
        "live" => {
            // {"events": [...], "times": [...], "cfg": {...}, "views": [t, ...]} -> per event: state, view, tokens, due
            let d = stdin_json();
            let cfg = g(&d, "cfg");
            let times: Vec<i64> =
                g(&d, "times").as_array().map(|a| a.iter().filter_map(|x| x.as_i64()).collect()).unwrap_or_default();
            let mut st = live::new_state("w1:p1", "");
            let mut out = vec![];
            for (n, ev) in g(&d, "events").as_array().cloned().unwrap_or_default().iter().enumerate() {
                let t = times.get(n).copied().unwrap_or(0);
                st = live::apply(&st, ev, t, cfg);
                let v = live::view(&st, t, cfg);
                let toks = live::tokens(&v, cfg);
                let due: serde_json::Map<String, Value> =
                    live::due(&st, &toks, t, cfg, false).into_iter().map(|(k, v, e)| (k, json!([v, e]))).collect();
                out.push(json!({"state": st, "view": v,
                                "tokens": toks.into_iter().collect::<serde_json::Map<String, Value>>(),
                                "due": due}));
            }
            for t in g(&d, "views").as_array().cloned().unwrap_or_default() {
                let t = t.as_i64().unwrap_or(0);
                let v = live::view(&st, t, cfg);
                out.push(json!({"at": t, "view": v,
                                "tokens": live::tokens(&v, cfg).into_iter().collect::<serde_json::Map<String, Value>>()}));
            }
            json!(out)
        }
        "status-line" => {
            let d = stdin_json();
            let es = g(&d, "entries").as_array().cloned().unwrap_or_default();
            let ag = g(&d, "agents").as_array().cloned().unwrap_or_default();
            let rws = board::rows(&es, &ag, None, &Value::Null);
            json!(board::status_line(
                g(&d, "payload"),
                &rws,
                g(&d, "pane").as_str(),
                g(&d, "glyphs"),
                g(&d, "sub").as_str()
            ))
        }
        "title-wanted" => {
            let d = stdin_json();
            let v: Vec<Value> = d.as_array().cloned().unwrap_or_default();
            json!(v
                .iter()
                .map(|c| crate::titles::wanted(g(c, "entry"), g(c, "glyphs"), g(c, "cap")))
                .collect::<Vec<_>>())
        }
        "live-due" => {
            let d = stdin_json();
            let toks: Vec<(String, Value)> = g(&d, "tokens")
                .as_object()
                .map(|m| m.iter().map(|(k, v)| (k.clone(), v.clone())).collect())
                .unwrap_or_default();
            let due = live::due(
                g(&d, "state"),
                &toks,
                g(&d, "now").as_i64().unwrap_or(0),
                g(&d, "cfg"),
                g(&d, "force").as_bool().unwrap_or(false),
            );
            json!(due.into_iter().map(|(k, v, e)| (k, json!([v, e]))).collect::<serde_json::Map<String, Value>>())
        }
        "brief-text" => brief::parse(&std::fs::read_to_string(arg(0)).unwrap_or_default()),
        "transcript" => {
            let p = std::path::PathBuf::from(arg(1));
            if arg(0) == "claude" {
                transcripts::claude(&p)
            } else {
                transcripts::codex(&p)
            }
        }
        "limit-hit" => {
            let d = stdin_json();
            match transcripts::limit_hit(g(&d, "info"), crate::util::num(g(&d, "now")).unwrap_or(0.0)) {
                Some((w, r)) => json!([w, r]),
                None => Value::Null,
            }
        }
        "evaluate" => {
            let d = stdin_json();
            let f = g(&d, "facts");
            let rep = g(f, "report");
            let facts = assess::Facts {
                transcript: Some(g(f, "transcript").clone()).filter(|t| !t.is_null()),
                transcript_mtime: parse_v(g(f, "transcript_mtime")),
                report: (
                    rep.get(0).and_then(|x| x.as_str()).unwrap_or("none").to_string(),
                    rep.get(1).and_then(|x| x.as_str()).map(String::from),
                ),
                screen: g(f, "screen").as_str().map(String::from),
            };
            let now = parse_v(g(&d, "now")).unwrap_or_else(Ts::now);
            let live = lookup(g(&d, "live"));
            let mut r = assess::evaluate(g(&d, "entry"), live.as_ref(), &facts, now, g(&d, "cfg")).to_value();
            r.as_object_mut().unwrap().remove("transcript");
            r
        }
        "display" => {
            let d = stdin_json();
            let (e, tr) = (g(&d, "entry"), g(&d, "tr"));
            json!({
                "tokens": display::tokens_for(e, tr, g(&d, "glyphs")).into_iter().map(|(k, v)| json!([k, v])).collect::<Vec<_>>(),
                "label": display::label(e),
                "tokens_summary": assess::tokens_summary(tr),
                "limit_summary": assess::limit_summary(tr),
                "blocked_reason": assess::blocked_reason(g(&d, "screen").as_str()),
                "clean": display::clean(&pystr(g(&d, "text")), 80),
            })
        }
        "name" => json!(actions::default_name(&arg(0), &arg(1))),
        "glyph" => {
            let d = stdin_json();
            let v: Vec<Value> = g(&d, "cases").as_array().cloned().unwrap_or_default();
            json!(v
                .iter()
                .map(|c| display::glyph(g(c, "state").as_str().unwrap_or(""), g(c, "glyphs")))
                .collect::<Vec<_>>())
        }
        "live-flag" => {
            let d = stdin_json();
            let v: Vec<Value> = d.as_array().cloned().unwrap_or_default();
            json!(v.iter().map(display::live_flag).collect::<Vec<_>>())
        }
        "canonical" => {
            let d = stdin_json();
            let v: Vec<Value> = d.as_array().cloned().unwrap_or_default();
            json!(v
                .iter()
                .map(|c| {
                    let s = |i: usize| c.get(i).and_then(|x| x.as_str());
                    let (state, reason) = display::canonical(s(0), s(1), s(2), s(3));
                    json!([state, reason])
                })
                .collect::<Vec<_>>())
        }
        "transcript-agent" => {
            let d = stdin_json();
            let v: Vec<Value> = d.as_array().cloned().unwrap_or_default();
            json!(v.iter().map(|c| assess::transcript_agent(g(c, "entry"), g(c, "agent"))).collect::<Vec<_>>())
        }
        "board" => {
            let d = stdin_json();
            let now = parse_v(g(&d, "now"));
            let es = g(&d, "entries").as_array().cloned().unwrap_or_default();
            let ag = g(&d, "agents").as_array().cloned().unwrap_or_default();
            let rws = board::rows(&es, &ag, now, g(&d, "lv"));
            let glyphs = g(&d, "glyphs");
            let requested = g(&d, "selected").as_i64().map(|i| i.max(0) as usize);
            let selected_pane = g(&d, "selected_pane").as_str();
            let (selected, pane) = board::selection(&rws, requested.unwrap_or(0), selected_pane);
            let expanded = if requested.is_some() || selected_pane.is_some() { Some(selected) } else { None };
            let width = g(&d, "width").as_u64().map(|w| w as usize).unwrap_or(110);
            let mut lines = board::render(&rws, width, g(&d, "stats"), glyphs, expanded, now);
            lines.remove(0); // the title line carries the clock
            let rows: Vec<Value> = rws
                .into_iter()
                .map(|mut r| {
                    r.as_object_mut().unwrap().shift_remove("entry");
                    r
                })
                .collect();
            json!({"rows": rows, "lines": lines, "selection": [selected, pane]})
        }
        "parse" => match crate::parse(rest) {
            Ok(a) => json!({"ok": true, "cmd": a.cmd}),
            Err(e) => json!({"ok": false, "error": e}),
        },
        "ledger" => {
            let l = crate::ledger::Ledger::new();
            let es: Vec<Value> = l.entries().into_iter().map(|(_, e)| e).collect();
            json!({"entries": es, "stats": l.stats.borrow().clone()})
        }
        _ => return action(format!("debug: unknown {what}")),
    };
    println!("{}", dumps(&out));
    Ok(0)
}
