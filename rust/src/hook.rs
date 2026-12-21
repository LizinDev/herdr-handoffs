//! Herdr event hook and the startup refresh (handoffs/hook.py).
//!
//! Hook events: pane.agent_status_changed, pane.agent_detected, pane.exited, pane.closed, and tab.closed (only a
//! trigger to recheck the open hand-offs of that tab, F-P3-1). Events are triggers, not
//! truth: a tracked pane is re-read with `agent get`. A pane this plugin does not track costs one ledger read and no
//! Herdr call; with config "agent_marks" also one `agent get` and one `pane report-metadata` ($ho_icon, $ho_lead). A Herdr transport error changes nothing; only a not-found answer makes a hand-off `gone`.
use crate::assess::{self, FINAL};
use crate::error::Result;
use crate::herdr::Herdr;
use crate::ledger::Ledger;
use crate::observer::{self, Observer, StepResult, STOP};
use crate::util::{g, truthy};
use crate::{display, live, paths};
use serde_json::{json, Value};

pub const PANE_EVENTS: [&str; 4] = ["pane_agent_status_changed", "pane_agent_detected", "pane_exited", "pane_closed"];

pub type Spawn<'s> = &'s dyn Fn(&str);

fn spawn_obs(cfg: &Value, attempt: &str, spawn: Spawn) -> bool {
    if paths::cfg_b(cfg, "observer_spawn", true) {
        spawn(attempt);
        true
    } else {
        false
    }
}

pub fn handle_event(
    event: &Value,
    herdr: &Herdr,
    ledger: &Ledger,
    cfg: &Value,
    spawn: Spawn,
) -> Result<Vec<StepResult>> {
    let kind = g(event, "event").as_str().unwrap_or("");
    let data = g(event, "data");
    if kind == "tab_closed" {
        let Some(tab) = g(data, "tab_id").as_str().filter(|t| !t.is_empty()) else { return Ok(vec![]) };
        live::forget_tab(tab);
        let mut out = vec![];
        for e in ledger.open_entries()? {
            if g(&e, "tab").as_str() == Some(tab) && truthy(g(&e, "pane")) {
                let ev = json!({"event": "pane_closed", "data": {"pane_id": g(&e, "pane"), "tab_id": tab}});
                out.extend(handle_event(&ev, herdr, ledger, cfg, spawn)?);
            }
        }
        return Ok(out);
    }
    if !PANE_EVENTS.contains(&kind) {
        return Ok(vec![]);
    }
    let Some(pane) = g(data, "pane_id").as_str().filter(|p| !p.is_empty()) else { return Ok(vec![]) };
    crate::audit::record(cfg, crate::audit::herdr_fields(kind, pane, data));
    if matches!(kind, "pane_exited" | "pane_closed") {
        live::forget(pane);
    } else if kind == "pane_agent_status_changed" {
        live::settle(pane, g(data, "agent_status").as_str(), herdr, cfg);
    }
    let entry = ledger.by_pane(pane)?.filter(|e| !assess::is(g(e, "phase"), &FINAL));
    let Some(entry) = entry else {
        if paths::cfg_b(cfg, "agent_marks", false)
            && matches!(kind, "pane_agent_status_changed" | "pane_agent_detected")
        {
            let a = herdr.lookup(pane).agent; // the event has no agent name and no lifecycle fields
            let st = g(data, "agent_status").as_str().filter(|s| !s.is_empty());
            if st.is_some() || truthy(&a) {
                display::mark(herdr, pane, &a, g(cfg, "glyphs"), st, g(data, "agent"));
            }
        }
        return Ok(vec![]);
    };
    let src = json!({"kind": "herdr", "event": kind, "pane_id": pane, "state_seq": g(data, "state_change_seq")});
    let attempt = g(&entry, "attempt").as_str().unwrap_or("").to_string();
    let mut res = Observer::new(&attempt, herdr, ledger, cfg.clone()).step(true, None, Some(&src))?;
    let e = res.entry.clone().unwrap_or(entry);
    if matches!(res.status(), Some("idle") | Some("done"))
        && !truthy(g(&e, "closed"))
        && !assess::is(g(&e, "phase"), &STOP)
        && !assess::is(g(&e, "phase"), &assess::WAIT_FOR_PROMPT)
    {
        res.observer = Some(spawn_obs(cfg, g(&e, "attempt").as_str().unwrap_or(""), spawn));
    }
    Ok(vec![res])
}

/// Startup hook and the `refresh` action: one result per open hand-off.
pub fn refresh_all(herdr: &Herdr, ledger: &Ledger, cfg: &Value, spawn: Spawn) -> Result<Vec<Value>> {
    let mut out = vec![];
    for entry in ledger.open_entries()? {
        let attempt = g(&entry, "attempt").as_str().unwrap_or("").to_string();
        if assess::is(g(&entry, "phase"), &FINAL) {
            display::show(herdr, &entry, &Value::Null);
            out.push(json!({"attempt": attempt, "phase": g(&entry, "phase"), "changed": false}));
            continue;
        }
        let src = json!({"kind": "herdr", "event": "refresh", "pane_id": g(&entry, "pane")});
        let mut res = Observer::new(&attempt, herdr, ledger, cfg.clone()).step(true, None, Some(&src))?;
        let e = res.entry.clone().unwrap_or(entry);
        if !res.changed && g(&e, "phase").as_str() != Some("gone") && truthy(&res.eval.status) {
            // tokens do not survive a server restart
            display::show(herdr, &e, res.eval.transcript.as_ref().unwrap_or(&Value::Null));
        } else if g(&e, "phase").as_str() == Some("gone") {
            crate::titles::sync(herdr, &e, cfg); // a gone agent's surviving tab: retry restoring its title (M09)
        }
        let unknown = res.pending().starts_with("herdr unknown");
        let idle = matches!(res.status(), Some("idle") | Some("done"));
        if (idle || unknown)
            && !truthy(g(&e, "closed"))
            && !assess::is(g(&e, "phase"), &STOP)
            && !assess::is(g(&e, "phase"), &assess::WAIT_FOR_PROMPT)
        {
            res.observer = Some(spawn_obs(cfg, &attempt, spawn));
        }
        out.push(json!({"attempt": g(&e, "attempt"), "phase": g(&e, "phase"), "changed": res.changed,
                        "pending": res.eval.pending, "observer": res.observer.unwrap_or(false)}));
    }
    let marks = paths::cfg_b(cfg, "agent_marks", false);
    if marks || live::enabled(cfg) {
        // tokens do not survive a restart: republish them
        let tracked: Vec<Value> = ledger
            .open_entries()?
            .into_iter()
            .filter(|e| !assess::is(g(e, "phase"), &FINAL))
            .map(|e| g(&e, "pane").clone())
            .collect();
        let listed = herdr.agents_strict(); // only a well-formed listing may delete files (M12)
        if let (Ok(ags), true) = (&listed, live::enabled(cfg)) {
            let panes: Vec<String> = ags.iter().filter_map(|a| g(a, "pane_id").as_str().map(String::from)).collect();
            live::prune_unlisted(&panes);
        }
        for a in listed.unwrap_or_default() {
            let p = g(&a, "pane_id");
            if !truthy(p) {
                continue;
            }
            if marks && !tracked.contains(p) {
                display::mark(herdr, p.as_str().unwrap_or(""), &a, g(cfg, "glyphs"), None, &Value::Null);
            }
            live::republish(p.as_str().unwrap_or(""), herdr, cfg);
        }
    }
    live::clean_markers(&[]); // day-old lock/tombstone files go whatever the switches say (N08)
    Ok(out)
}

pub fn default_spawn(attempt: &str) {
    observer::spawn(attempt)
}

/// `handoffs hook`: the event from HERDR_PLUGIN_EVENT_JSON. Always exits 0 (a Herdr error is printed).
pub fn main() -> i32 {
    let raw = std::env::var("HERDR_PLUGIN_EVENT_JSON").unwrap_or_default();
    let raw = if raw.is_empty() { "{}".to_string() } else { raw };
    let Some(event) = crate::util::loads(&raw) else { return 0 };
    let (herdr, ledger, cfg) = (Herdr::new(), Ledger::new(), paths::config());
    if let Err(e) = handle_event(&event, &herdr, &ledger, &cfg, &default_spawn) {
        eprintln!("handoffs hook: {e}");
    }
    0
}
