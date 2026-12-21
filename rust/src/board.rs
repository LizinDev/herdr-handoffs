//! The agent board: a text table (rows/compose/render, pure) and the full-screen popup around it (handoffs/board.py;
//! the curses UI becomes a small raw-terminal loop with the same keys). Board v2: three sections (ATTENTION, WORKING,
//! READY / FINISHED) in the canonical vocabulary of display::canonical; the selected row expands into one detail line.
//! Rows: every open hand-off, then every other live agent ("—" attempt). The phase comes from the ledger; the live
//! status from one `agent list` per refresh (2 s). Transcripts are read only on demand. Ledger lines that could not
//! be read are counted on the header line.
use crate::actions;
use crate::assess;
use crate::display;
use crate::error::Error;
use crate::herdr::Herdr;
use crate::ledger::Ledger;
use crate::live;
use crate::term::{Key, Term};
use crate::util::{clen, cut, g, ljust, num, pystr, rjust, truthy, Ts};
use serde_json::{json, Value};
use std::io::{BufRead, Write};

pub const KEYS: &str =
    "[enter] go to tab  [r] last reply  [u] usage  [c] close finished  [v] agent view  [R] recheck  [q] quit";
const LIVE: [&str; 5] = ["needs_user", "startup_blocked", "limited", "no_ack", "no_report"];

fn order(phase: &str) -> i32 {
    match phase {
        "needs_user" | "startup_blocked" => 0,
        "limited" | "no_ack" | "no_report" => 1,
        "completed" => 2,
        "working" | "created" => 3,
        _ => 4,
    }
}

/// `lv`: {pane: live::view} (subagents and current action from the agents' hooks), or null.
pub fn rows(entries: &[Value], agents: &[Value], now: Option<Ts>, lv: &Value) -> Vec<Value> {
    let live = |p: &Value| agents.iter().rev().find(|a| g(a, "pane_id") == p);
    let lv_of = |p: &Value| -> (Value, Value) {
        let v = p.as_str().map(|p| g(lv, p)).unwrap_or(&Value::Null);
        let kids = g(v, "children");
        (g(v, "action").clone(), if truthy(kids) { kids.clone() } else { json!([]) })
    };
    let mut out: Vec<Value> = vec![];
    let mut seen: Vec<Value> = vec![];
    for e in entries {
        let a = live(g(e, "pane"));
        let st = a.map(|a| g(a, "agent_status")).filter(|s| truthy(s)).cloned().unwrap_or(json!("not listed"));
        let mut phase = g(e, "phase").clone();
        if st.as_str() == Some("blocked") && !assess::is(&phase, &["completed", "closed"]) {
            phase = json!("needs_user");
        }
        let detail = if phase.as_str() == Some("no_ack") && g(e, "ack_state").as_str() == Some("unknown") {
            json!("ACK unknown (no transcript)")
        } else if truthy(g(e, "detail")) {
            g(e, "detail").clone()
        } else {
            json!("")
        };
        let flag = a.and_then(display::live_flag);
        let (state, reason) = display::canonical(g(e, "phase").as_str(), st.as_str(), g(e, "ack_state").as_str(), flag);
        out.push(json!({
            "pane": g(e, "pane"), "tab": g(e, "tab"),
            "name": if truthy(g(e, "name")) { g(e, "name").clone() } else { json!("?") },
            "kind": g(e, "kind"), "attempt": g(e, "attempt"), "phase": phase, "status": st, "detail": detail,
            "age": actions::age(g(e, "phase_ts"), now), "usage": g(e, "usage"), "state": state, "reason": reason,
            "section": display::section(state), "session": session_short(a.unwrap_or(&Value::Null), e), "entry": e,
            "action": lv_of(g(e, "pane")).0, "children": lv_of(g(e, "pane")).1
        }));
        seen.push(g(e, "pane").clone());
    }
    // {a["pane_id"]: a for a in agents}: the last record per pane, in first-seen order
    let mut panes: Vec<Value> = vec![];
    for a in agents {
        let p = g(a, "pane_id").clone();
        if !panes.contains(&p) {
            panes.push(p);
        }
    }
    for p in panes {
        if seen.contains(&p) {
            continue;
        }
        let a = live(&p).unwrap();
        let name = [g(a, "name"), g(a, "terminal_title_stripped")]
            .into_iter()
            .find(|v| truthy(v))
            .cloned()
            .unwrap_or_else(|| p.clone());
        let status = g(a, "agent_status");
        let phase = status.as_str().unwrap_or_default().to_uppercase();
        let (state, reason) = display::canonical(None, status.as_str(), None, display::live_flag(a));
        let titled = !truthy(g(a, "name")) && truthy(g(a, "terminal_title_stripped"));
        out.push(json!({"pane": p, "tab": g(a, "tab_id"), "name": name, "titled": titled, "kind": g(a, "agent"),
                        "attempt": "—",
                        "phase": phase, "status": status, "detail": "", "age": "", "usage": null, "state": state,
                        "reason": reason, "section": display::section(state),
                        "session": session_short(a, &Value::Null), "entry": null,
                        "action": lv_of(&p).0, "children": lv_of(&p).1}));
    }
    out.sort_by_key(|r| {
        (r["section"].as_i64().unwrap_or(2), r["entry"].is_null(), order(r["phase"].as_str().unwrap_or("")))
    });
    out
}

/// {pane: live::view} for the listed agents that have a live file (config agent_tree / agent_action).
pub fn live_views(agents: &[Value], cfg: &Value) -> Value {
    let mut out = serde_json::Map::new();
    if !live::enabled(cfg) {
        return Value::Object(out);
    }
    let t = Ts::now().secs() as i64;
    for a in agents {
        if let Some(p) = g(a, "pane_id").as_str().filter(|p| !p.is_empty()) {
            if let Some(st) = live::load(p) {
                out.insert(p.to_string(), live::mask(&live::view(&st, t, cfg), cfg));
            }
        }
    }
    Value::Object(out)
}

/// A subagent under its agent's row: its type, state, age since start, and its current action word.
fn child_line(c: &Value, glyphs: &Value) -> String {
    let s = num(&c["age"]).unwrap_or(0.0);
    let age = if s < 5400.0 { format!("{:.0}m", s / 60.0) } else { format!("{:.1}h", s / 3600.0) };
    let state = match c["state"].as_str() {
        Some("running") => "working",
        Some("done") => "done",
        _ => "unknown",
    };
    let ty = c["type"].as_str().filter(|t| !t.is_empty()).unwrap_or("subagent");
    let name = format!("└ {} {ty}", display::glyph(state, glyphs));
    let st_text = if c["state"].as_str() == Some("unknown") { "stale" } else { state };
    let action = c["action"].as_str().unwrap_or("");
    format!(
        "{:2}{} {} {} {} {}  {action}",
        "",
        ljust(&cut(&name, 18), 18),
        ljust("sub", 6),
        ljust("", 22),
        ljust(&cut(st_text, 9), 9),
        rjust(&age, 5)
    )
    .trim_end()
    .to_string()
}

/// The first 8 characters of the agent session: Herdr's live one, else the one the ledger bound; "" when none.
fn session_short(agent: &Value, entry: &Value) -> String {
    let v = match assess::session_of(agent) {
        Some(s) => s["value"].clone(),
        None => g(g(entry, "session"), "value").clone(),
    };
    if truthy(&v) {
        pystr(&v).chars().take(8).collect()
    } else {
        String::new()
    }
}

fn usage_text(u: &Value) -> String {
    format!(
        "{:.1}k out · {:.0} min",
        num(g(u, "output_tokens")).unwrap_or(0.0) / 1000.0,
        num(g(u, "wall_s")).unwrap_or(0.0) / 60.0
    )
}

/// DETAIL column: the fixed reason, then the ledger detail (or the usage of a completed hand-off).
fn detail(r: &Value) -> String {
    let u = &r["usage"];
    let reason = pystr(&r["reason"]);
    let mut d = if r["phase"].as_str() == Some("completed") && truthy(u) { usage_text(u) } else { pystr(&r["detail"]) };
    if d.is_empty() && truthy(&r["action"]) && r["state"].as_str() == Some("working") {
        d = pystr(&r["action"]);
    }
    let (low, reason_low) = (d.to_lowercase(), reason.to_lowercase());
    if low == reason_low || (!reason_low.is_empty() && low.starts_with(&(reason_low + " "))) {
        return d;
    }
    [reason, d].into_iter().filter(|p| !p.is_empty()).collect::<Vec<_>>().join(" · ")
}

/// The selected row's detail line: the facts behind the state, with their age (stale evidence is visible).
fn expanded(r: &Value) -> String {
    let e = &r["entry"];
    let has = !e.is_null();
    let mut parts: Vec<String> = vec![];
    parts.push(if has { format!("attempt {}", pystr(&r["attempt"])) } else { format!("pane {}", pystr(&r["pane"])) });
    if has {
        let age = pystr(&r["age"]);
        parts.push(format!(
            "phase {}{}",
            pystr(g(e, "phase")),
            if age.is_empty() { String::new() } else { format!(" since {age}") }
        ));
    }
    parts.push(format!("herdr {}", pystr(&r["status"])));
    if truthy(&r["session"]) {
        parts.push(format!("session {}", pystr(&r["session"])));
    }
    if truthy(g(e, "ack_state")) {
        parts.push(format!("ACK {}", pystr(g(e, "ack_state"))));
    }
    if truthy(g(e, "report")) {
        let rp = pystr(g(e, "report"));
        parts.push(format!("report {}", rp.rsplit('/').next().unwrap_or("")));
    }
    if has {
        parts.push(format!("pane {} tab {}", pystr(&r["pane"]), pystr(&r["tab"])));
    }
    if truthy(&r["usage"]) {
        parts.push(usage_text(&r["usage"]));
    }
    format!("    {}", parts.into_iter().filter(|p| !p.is_empty()).collect::<Vec<_>>().join(" · "))
}

/// [(line, row index | None)]: the header, then each non-empty section with its title; `selected` expands.
pub fn compose(
    rws: &[Value],
    width: usize,
    ledger_stats: &Value,
    glyphs: &Value,
    selected: Option<usize>,
    now: Option<Ts>,
) -> Vec<(String, Option<usize>)> {
    let w = width.max(60);
    let bad = g(ledger_stats, "corrupt").as_i64().unwrap_or(0) + g(ledger_stats, "unsupported").as_i64().unwrap_or(0);
    let need = rws.iter().filter(|r| r["section"].as_i64() == Some(0)).count();
    let title = format!(
        "Agents · {} · {} need you{}",
        rws.len(),
        need,
        if bad != 0 { format!("  (ledger: {bad} unreadable lines ignored)") } else { String::new() }
    );
    let clock = now.unwrap_or_else(Ts::now).strftime("%H:%M:%S  %d/%m");
    let top = if clen(&title) + clen(&clock) < w {
        format!("{title}{}{clock}", " ".repeat(w - clen(&title) - clen(&clock)))
    } else {
        cut(&title, w)
    };
    let mut out: Vec<(String, Option<usize>)> = vec![(top, None)];
    let head = format!(
        "{:2}{} {} {} {} {}  DETAIL",
        "",
        ljust("AGENT", 18),
        ljust("KIND", 6),
        ljust("ATTEMPT", 22),
        ljust("STATE", 9),
        rjust("AGE", 5)
    );
    for (sec, name) in display::SECTION_TITLE.iter().enumerate() {
        let idx: Vec<usize> = (0..rws.len()).filter(|&i| rws[i]["section"].as_i64() == Some(sec as i64)).collect();
        if idx.is_empty() {
            continue;
        }
        out.push((String::new(), None));
        out.push((format!("{name} ({})", idx.len()), None));
        out.push((cut(&head, w), None));
        for i in idx {
            let r = &rws[i];
            let st_text = pystr(&r["state"]).replace('-', " ");
            let kind = if truthy(&r["kind"]) { pystr(&r["kind"]) } else { String::new() };
            let line = format!(
                "{}{} {} {} {} {}  {}",
                ljust(&display::glyph(r["state"].as_str().unwrap_or(""), glyphs), 2),
                ljust(&cut(&pystr(&r["name"]), 18), 18),
                ljust(&cut(&kind, 6), 6),
                ljust(&cut(&pystr(&r["attempt"]), 22), 22),
                ljust(&cut(&st_text, 9), 9),
                rjust(&pystr(&r["age"]), 5),
                detail(r)
            );
            out.push((cut(&line, w), Some(i)));
            if selected == Some(i) {
                out.push((cut(&expanded(r), w), Some(i)));
            }
            for c in r["children"].as_array().map(Vec::as_slice).unwrap_or(&[]) {
                out.push((cut(&child_line(c, glyphs), w), Some(i)));
            }
        }
    }
    if rws.is_empty() {
        out.push(("  (no agents)".into(), None));
    }
    for (line, _) in &mut out {
        if let std::borrow::Cow::Owned(clean) = display::plain_text(line) {
            *line = clean;
        }
    }
    out
}

pub fn render(
    rws: &[Value],
    width: usize,
    ledger_stats: &Value,
    glyphs: &Value,
    selected: Option<usize>,
    now: Option<Ts>,
) -> Vec<String> {
    compose(rws, width, ledger_stats, glyphs, selected, now).into_iter().map(|(l, _)| l).collect()
}

/// Preserve pane identity across section re-sorts and transient empty refreshes; fall back to the nearest row when
/// the selected pane really disappeared.
pub fn selection(rws: &[Value], selected: usize, selected_pane: Option<&str>) -> (usize, Option<String>) {
    if rws.is_empty() {
        return (0, selected_pane.map(String::from));
    }
    if let Some(pane) = selected_pane {
        if let Some(i) = rws.iter().position(|r| g(r, "pane").as_str() == Some(pane)) {
            return (i, Some(pane.to_string()));
        }
    }
    let i = selected.min(rws.len() - 1);
    (i, g(&rws[i], "pane").as_str().map(String::from))
}

pub fn text(herdr: &Herdr, ledger: &Ledger, cfg: &Value, width: usize) -> crate::error::Result<String> {
    let ag = herdr.agents()?;
    let rws = rows(&ledger.open_entries()?, &ag, None, &live_views(&ag, cfg));
    let gl = g(cfg, "glyphs").clone();
    Ok(render(&rws, width, &ledger.stats.borrow(), &gl, None, None).join("\n"))
}

/// A percentage from Claude's status line input as a whole number (half up), or None.
fn pct(v: &Value) -> Option<i64> {
    if v.is_boolean() {
        return None;
    }
    let f = v.as_f64()?;
    if f.is_nan() || !(0.0..=1000.0).contains(&f) {
        return None;
    }
    Some((f + 0.5).floor() as i64)
}

/// One line for Claude Code's status line (PLG-6; board.py status_line). Pure.
pub fn status_line(
    payload: &Value,
    rws: &[Value],
    self_pane: Option<&str>,
    glyphs: &Value,
    sub: Option<&str>,
) -> String {
    let mut parts: Vec<String> = vec![];
    if let Some(u) = pct(g(g(payload, "context_window"), "used_percentage")) {
        parts.push(format!("ctx {u}%"));
    }
    for (key, lab, floor) in [("five_hour", "5h", 0), ("seven_day", "7d", 50)] {
        if let Some(v) = pct(g(g(g(payload, "rate_limits"), key), "used_percentage")) {
            if v >= floor {
                parts.push(format!("{lab} {v}%"));
            }
        }
    }
    let others: Vec<&Value> = rws.iter().filter(|r| g(r, "pane").as_str() != self_pane).collect();
    let need: Vec<&&Value> = others.iter().filter(|r| r["section"].as_i64() == Some(0)).collect();
    let work = others.iter().filter(|r| matches!(r["state"].as_str(), Some("working" | "starting"))).count();
    if let Some(n) = need.first() {
        let st = pystr(&n["state"]);
        // a name the agent was given; never a terminal title (board.py status_line)
        let who = if truthy(&n["titled"]) {
            format!("{} {}", if truthy(&n["kind"]) { pystr(&n["kind"]) } else { "agent".into() }, pystr(&n["pane"]))
        } else {
            pystr(&n["name"])
        };
        parts.push(format!(
            "{} {} {}{}",
            display::glyph(&st, glyphs),
            display::clean(&who, 24),
            st.replace('-', " "),
            if need.len() > 1 { format!(" +{}", need.len() - 1) } else { String::new() }
        ));
    }
    if work > 0 {
        parts.push(format!("{} {work}", display::glyph("working", glyphs)));
    }
    if let Some(s) = sub.filter(|s| !s.is_empty()) {
        parts.push(s.to_string());
    }
    parts.join(" · ")
}

/// `handoffs statusline`: Claude's status line input on stdin, one line out. Read-only.
pub fn statusline(text: &str, herdr: &Herdr, cfg: &Value, pane: Option<&str>) -> String {
    // a reader creates nothing: the ledger is read at its path, never through state_dir()
    let ledger = Ledger::at(crate::paths::state_path().join(crate::ledger::FILENAME));
    let cut_text: String = text.chars().take(262144).collect();
    let payload =
        crate::util::loads_lenient(if cut_text.trim().is_empty() { "{}" } else { &cut_text }).unwrap_or(json!({}));
    let rws = match herdr.agents_socket_t(1.0) {
        Ok(agents) => rows(&ledger.open_entries().unwrap_or_default(), &agents, None, &Value::Null), // tolerant reader
        Err(_) => vec![],
    };
    let mut sub: Option<String> = None;
    if let Some(p) = pane {
        if crate::paths::cfg_b(cfg, "agent_tree", false) {
            if let Some(st) = live::load(p) {
                let v = live::view(&st, Ts::now().secs() as i64, cfg);
                sub = live::tokens(&v, cfg)
                    .into_iter()
                    .find(|(k, _)| k == "ho_sub")
                    .and_then(|(_, v)| v.as_str().map(String::from));
            }
        }
    }
    let gl = cfg.get("glyphs").cloned().unwrap_or(json!("ascii"));
    status_line(&payload, &rws, pane, &gl, sub.as_deref())
}

/// One line for [ui] tab_bar_right (a command widget).
pub fn tabbar(herdr: &Herdr, ledger: &Ledger, cfg: &Value) -> crate::error::Result<String> {
    let gl = g(cfg, "glyphs").clone();
    let rws: Vec<Value> = rows(&ledger.open_entries()?, &herdr.agents()?, None, &Value::Null)
        .into_iter()
        .filter(|r| !r["entry"].is_null())
        .collect();
    let need: Vec<&Value> = rws.iter().filter(|r| assess::is(&r["phase"], &LIVE)).collect();
    let work = rws.iter().filter(|r| assess::is(&r["phase"], &["working", "created"])).count();
    let mut parts = vec![];
    if let Some(n) = need.first() {
        parts.push(format!(
            "{} {} {}{}",
            display::glyph(n["state"].as_str().unwrap_or(""), &gl),
            pystr(&n["name"]),
            pystr(&n["state"]).replace('-', " "),
            if need.len() > 1 { format!(" +{}", need.len() - 1) } else { String::new() }
        ));
    }
    if work > 0 {
        parts.push(format!("{} {work}", display::glyph("working", &gl)));
    }
    Ok(parts.join(" · "))
}

/// Show `body` in less (the terminal is restored around it).
fn pager(term: Option<&mut Term>, title: &str, body: &str) {
    let mut suspended = term;
    if let Some(t) = suspended.as_deref_mut() {
        t.suspend();
    }
    let prompt = format!("{} (q to return)", title.replace('?', "\\?").replace(':', "\\:"));
    let ok = run_less(&["-R", "-+F", "-P", &prompt], body);
    if !ok {
        println!("{title}\n\n{body}\n\n[enter]");
        let mut s = String::new();
        let _ = std::io::stdin().lock().read_line(&mut s);
    }
    if let Some(t) = suspended {
        t.resume();
    }
}

fn run_less(args: &[&str], body: &str) -> bool {
    let child = std::process::Command::new("less").args(args).stdin(std::process::Stdio::piped()).spawn();
    let Ok(mut child) = child else { return false };
    if let Some(mut si) = child.stdin.take() {
        let _ = si.write_all(body.as_bytes());
    }
    let _ = child.wait();
    true
}

pub fn ui(herdr: &Herdr, ledger: &Ledger, cfg: &Value) -> i32 {
    let mut term = match Term::open() {
        Some(t) => t,
        None => {
            eprintln!("handoffs board: not a terminal");
            return 1;
        }
    };
    let (mut sel, mut selected_pane, mut msg, mut view_on) = (0i64, None, String::new(), false);
    let gl = g(cfg, "glyphs").clone();
    loop {
        let entries = match ledger.open_entries() {
            Ok(es) => es,
            Err(e) => {
                drop(term); // restores the screen before the message
                eprintln!("handoffs board: {e}");
                return 1;
            }
        };
        let rws = match herdr.agents() {
            Ok(a) => rows(&entries, &a, None, &live_views(&a, cfg)),
            Err(e) => {
                msg = format!("herdr: {e}");
                vec![]
            }
        };
        let (h, w) = term.size();
        let picked = selection(&rws, sel.max(0) as usize, selected_pane.as_deref());
        sel = picked.0 as i64;
        selected_pane = picked.1;
        let selected = if rws.is_empty() { None } else { Some(sel as usize) };
        let lines = compose(&rws, w.saturating_sub(1), &ledger.stats.borrow(), &gl, selected, None);
        term.clear();
        for (i, (ln, ri)) in lines.iter().take(h.saturating_sub(2)).enumerate() {
            let mut attr = vec![];
            if ri.is_none() && !ln.is_empty() && !ln.starts_with(' ') {
                attr.push(1);
            }
            if let Some(r) = ri {
                if *r == sel as usize {
                    attr.push(if ln.starts_with("    ") { 2 } else { 7 });
                }
                if rws[*r]["section"].as_i64() == Some(0) {
                    attr.push(1);
                }
            }
            term.put(i, &cut(ln, w.saturating_sub(1)), &attr);
        }
        let foot = if msg.is_empty() { KEYS.to_string() } else { msg.clone() };
        term.put(h.saturating_sub(2), &cut(&foot, w.saturating_sub(1)), &[2]);
        term.flush();
        let k = term.key(2000);
        msg.clear();
        let cur = rws.get(sel as usize).cloned();
        match k {
            Key::Char('q') | Key::Esc => return 0,
            Key::Down | Key::Char('j') if !rws.is_empty() => {
                let picked = selection(&rws, (sel + 1) as usize, None);
                sel = picked.0 as i64;
                selected_pane = picked.1;
            }
            Key::Up | Key::Char('k') if !rws.is_empty() => {
                let picked = selection(&rws, sel.saturating_sub(1) as usize, None);
                sel = picked.0 as i64;
                selected_pane = picked.1;
            }
            Key::Enter => {
                if let Some(c) = cur {
                    if c["status"].as_str() != Some("not listed") {
                        let _ = herdr.focus(&pystr(&c["pane"]));
                    }
                    return 0; // the popup closes; Herdr shows the focused tab
                }
            }
            Key::Char('r') => {
                if let Some(c) = cur {
                    match actions::reply(&pystr(&c["pane"]), herdr, ledger) {
                        Ok((src, body)) => {
                            pager(Some(&mut term), &format!("{} last reply · {src}", pystr(&c["name"])), &body)
                        }
                        Err(e) => msg = e.to_string(),
                    }
                }
            }
            Key::Char('u') => {
                if let Some(c) = cur {
                    let key = if c["entry"].is_null() { pystr(&c["pane"]) } else { pystr(&c["entry"]["attempt"]) };
                    match actions::usage(&key, herdr, ledger) {
                        Ok(tr) => {
                            let model = if truthy(g(&tr, "model")) { pystr(g(&tr, "model")) } else { String::new() };
                            msg = format!(
                                "{}: {} · {} {}",
                                pystr(&c["name"]),
                                assess::tokens_summary(&tr),
                                model,
                                assess::limit_summary(&tr)
                            )
                        }
                        Err(e) => msg = e.to_string(),
                    }
                }
            }
            Key::Char('c') => {
                let ok: Vec<Value> = actions::finished(ledger)
                    .unwrap_or_default()
                    .into_iter()
                    .filter(|e| actions::resolve_close(e, herdr).0)
                    .collect();
                if ok.is_empty() {
                    msg =
                        "nothing to close (only completed tabs this plugin created whose live identity still matches)"
                            .into();
                } else {
                    let q = format!(
                        "Close {}?",
                        ok.iter()
                            .map(|e| format!(
                                "{} (tab {}, pane {})",
                                pystr(g(e, "name")),
                                pystr(g(e, "tab")),
                                pystr(g(e, "pane"))
                            ))
                            .collect::<Vec<_>>()
                            .join(", ")
                    );
                    if term.confirm(&q) {
                        msg = match actions::close(&ok, herdr, ledger) {
                            Ok(rs) => rs
                                .iter()
                                .map(|r| format!("{} {}", pystr(&r["attempt"]), pystr(&r["result"])))
                                .collect::<Vec<_>>()
                                .join("; "),
                            Err(e) => e.to_string(),
                        };
                    }
                }
            }
            Key::Char('v') => {
                let r = if view_on { herdr.view_clear() } else { herdr.view_set() };
                match r {
                    Ok(_) => {
                        msg = format!("agent panel: {}", if !view_on { "hand-offs view" } else { "your default" });
                        view_on = !view_on;
                    }
                    Err(e) => msg = format!("agent view: {e}"),
                }
            }
            Key::Char('R') => {
                let _ = crate::hook::refresh_all(herdr, ledger, cfg, &crate::hook::default_spawn);
                msg = "rechecked".into();
            }
            _ => {}
        }
    }
}

fn ask(prompt: &str) -> String {
    print!("{prompt}");
    let _ = std::io::stdout().flush();
    let mut s = String::new();
    let _ = std::io::stdin().lock().read_line(&mut s);
    if s.ends_with('\n') {
        s.pop();
    }
    s
}

fn ctx() -> Value {
    crate::util::plugin_context()
}

/// `reply` pane: the focused agent's last reply (or the newest finished hand-off's) in less.
pub fn reply_popup(herdr: &Herdr, ledger: &Ledger) -> crate::error::Result<i32> {
    let c = ctx();
    let mut target =
        if truthy(g(&c, "focused_pane_agent")) { g(&c, "focused_pane_id").as_str().map(String::from) } else { None };
    if target.as_deref().map(|t| t.is_empty()).unwrap_or(true) {
        let done: Vec<Value> = ledger
            .open_entries()?
            .into_iter()
            .filter(|e| assess::is(g(e, "phase"), &["completed", "no_ack", "limited"]))
            .collect();
        target = done.last().and_then(|e| g(e, "pane").as_str().filter(|p| !p.is_empty()).map(String::from));
    }
    let Some(target) = target else {
        println!("No agent focused and no finished hand-off.");
        ask("[enter]");
        return Ok(1);
    };
    let (src, body) = actions::reply(&target, herdr, ledger)?;
    run_less(&["-R", "-+F"], &format!("{src}\n\n{body}\n"));
    Ok(0)
}

/// Lists every candidate with its resolved live tuple; only matching ones are offered, after one 'y'.
pub fn close_popup(herdr: &Herdr, ledger: &Ledger) -> crate::error::Result<i32> {
    let mut ok = vec![];
    for e in actions::finished(ledger)? {
        let (good, _, why) = actions::resolve_close(&e, herdr);
        println!(
            "  {} {} tab {} pane {}: {}",
            ljust(&pystr(g(&e, "name")), 24),
            ljust(&pystr(g(&e, "attempt")), 34),
            pystr(g(&e, "tab")),
            pystr(g(&e, "pane")),
            if good { "will close".to_string() } else { format!("refused: {why}") }
        );
        if good {
            ok.push(e);
        }
    }
    if ok.is_empty() {
        println!("Nothing to close (only completed tabs this plugin created, with a matching live identity).");
        ask("[enter]");
        return Ok(0);
    }
    if ask("\nClose these tabs? [y/N] ").trim().to_lowercase() == "y" {
        let rs = actions::close(&ok, herdr, ledger)?;
        println!(
            "{}",
            rs.iter()
                .map(|r| {
                    let mut s = format!("{} {}", pystr(&r["attempt"]), pystr(&r["result"]));
                    if r["result"].as_str() != Some("closed") {
                        s += &format!(" ({})", pystr(&r["reason"]));
                    }
                    s
                })
                .collect::<Vec<_>>()
                .join("; ")
        );
        ask("[enter]");
    }
    Ok(0)
}

fn glob_candidates() -> Vec<String> {
    // glob("<briefs_dir>/*/**/*BRIEF*.md", recursive=True) + glob("<briefs_dir>/*/*PROMPT*.md"); the glob
    // module skips names starting with a dot
    let cfg = crate::paths::config();
    let dir = crate::util::pystr(crate::util::g(&cfg, "briefs_dir"));
    let dir = if dir.is_empty() || dir == "None" { "~/handoffs".to_string() } else { dir };
    let root = crate::util::expanduser(&dir);
    let mut found: Vec<std::path::PathBuf> = vec![];
    fn walk(d: &std::path::Path, out: &mut Vec<std::path::PathBuf>) {
        let Ok(it) = std::fs::read_dir(d) else { return };
        for e in it.flatten() {
            let n = e.file_name().to_string_lossy().into_owned();
            if n.starts_with('.') {
                continue;
            }
            let p = e.path();
            if e.file_type().is_ok_and(|t| t.is_dir()) {
                walk(&p, out);
            } else if n.contains("BRIEF") && n.ends_with(".md") {
                out.push(p);
            }
        }
    }
    let tops: Vec<std::path::PathBuf> = std::fs::read_dir(&root)
        .map(|it| {
            it.flatten()
                .filter(|e| !e.file_name().to_string_lossy().starts_with('.'))
                .map(|e| e.path())
                .filter(|p| p.is_dir())
                .collect()
        })
        .unwrap_or_default();
    for t in &tops {
        walk(t, &mut found);
    }
    for t in &tops {
        if let Ok(it) = std::fs::read_dir(t) {
            for e in it.flatten() {
                let n = e.file_name().to_string_lossy().into_owned();
                if !n.starts_with('.') && n.contains("PROMPT") && n.ends_with(".md") {
                    found.push(e.path());
                }
            }
        }
    }
    let mut with_t: Vec<(f64, String)> =
        found.into_iter().map(|p| (crate::util::mtime(&p).unwrap_or(0.0), p.display().to_string())).collect();
    with_t.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
    let n = with_t.len();
    with_t.into_iter().skip(n.saturating_sub(9)).rev().map(|(_, p)| p).collect()
}

/// `start` pane: pick a brief, the kind and a name, confirm, start. Nothing happens before the final 'y', and the
/// final name goes through the same checks as the default one.
pub fn start_popup(herdr: &Herdr, ledger: &Ledger) -> crate::error::Result<i32> {
    let c = ctx();
    let candidates = glob_candidates();
    for (i, p) in candidates.iter().enumerate() {
        println!("  {}. {p}", i + 1);
    }
    let ans = ask("\nBrief (number or path): ").trim().to_string();
    let path = match ans.parse::<usize>() {
        Ok(n) if ans.chars().all(|c| c.is_ascii_digit()) && n > 0 && n <= candidates.len() => candidates[n - 1].clone(),
        _ => ans,
    };
    let kind = {
        let k = ask("Kind [codex/claude/agy] (codex): ").trim().to_string();
        if k.is_empty() {
            "codex".to_string()
        } else {
            k
        }
    };
    let cwd_default = g(&c, "focused_pane_cwd")
        .as_str()
        .filter(|s| !s.is_empty())
        .map(String::from)
        .unwrap_or_else(|| std::env::current_dir().map(|d| d.display().to_string()).unwrap_or_default());
    let cwd_ans = ask(&format!("Directory ({cwd_default}): ")).trim().to_string();
    let cwd = if cwd_ans.is_empty() { g(&c, "focused_pane_cwd").as_str().map(String::from) } else { Some(cwd_ans) };
    let ws = g(&c, "workspace_id").as_str().map(String::from);
    let planned = (|| -> crate::error::Result<Value> {
        let live = actions::live_names(herdr)?;
        let plan = actions::plan_start(
            &actions::StartArgs {
                brief: &path,
                kind: &kind,
                name: None,
                cwd: cwd.as_deref(),
                attempt: None,
                report: None,
                prompt: None,
                workspace: ws.as_deref(),
                native: vec![],
            },
            Some(ledger),
            &live,
        )?;
        let dflt = pystr(&plan["name"]);
        let typed = ask(&format!("Agent name ({dflt}): ")).trim().to_string();
        let name = if typed.is_empty() { dflt } else { typed };
        actions::replan(&plan, &name, ledger, herdr)
    })();
    let plan = match planned {
        Ok(p) => p,
        Err(e) => {
            ask(&format!("\n{e}\n[enter]"));
            return Ok(1);
        }
    };
    println!(
        "\n  attempt {}\n  ack     {}\n  report  {}\n  tab     {} in {}\n  prompt  {}",
        pystr(&plan["attempt"]),
        pystr(&plan["ack"]),
        pystr(&plan["report"]),
        pystr(&plan["name"]),
        pystr(&plan["cwd"]),
        pystr(&plan["prompt"])
    );
    if ask("\nStart it? [y/N] ").trim().to_lowercase() != "y" {
        return Ok(0);
    }
    match actions::start(&plan, herdr, ledger) {
        Ok(r) => {
            let what = if truthy(&r["prompted"]) { "prompted".to_string() } else { pystr(&r["note"]) };
            ask(&format!("\n{what} · tab {}\n[enter]", pystr(&r["tab"])));
            Ok(0)
        }
        Err(e @ (Error::Action(_) | Error::Herdr { .. })) => {
            ask(&format!("\n{e}\n[enter]"));
            Ok(1)
        }
        Err(e) => Err(e),
    }
}
