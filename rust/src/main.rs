//! handoffs: watched hand-offs between agents in Herdr — the native build of the `agent.handoffs` plugin.
//!
//! For the parent session (Claude in your own tab):
//!   handoffs start --brief B.md --kind codex [--name N] [--cwd DIR] [--attempt ID] [--report R] [--dry-run] [--json]
//!                  [-- ARGS]
//!   handoffs adopt <agent> --attempt ID [--report R] [--brief B] [--since ISO]   register a pane you prompted
//!   handoffs watch <attempt|name> [--exit-on done|actionable] [--blocked auto|print|skip] [--timeout S] [--json]
//!   handoffs status [--json]                                          the board as text, one line per hand-off
//!   handoffs reply <attempt|name|pane>                                exact last reply (transcript first)
//!   handoffs usage <attempt|name|pane> [--json]                       tokens, time, model, Codex limits
//!   handoffs prompt <attempt> [--json]                                stored prompt after a startup block (once)
//!   handoffs close [--yes]                                            close completed tabs this plugin created
//!   handoffs import-v0 [--dry-run] [--from PATH]                      copy a v0 ledger into v1 (v0 left as is)
//! For Herdr (manifest): hook, startup, refresh, jump, view, board, reply-popup, close-popup, start-popup,
//! tabbar; `observe <attempt>` is the detached observer the hook starts.
//! For Claude Code and Codex hooks (bin/install-agent-hooks): `agent-hook` reads one hook payload on stdin.
//!
//! `handoffs --help` and `handoffs <command> --help` print the texts of help.rs (generated from the Python parser).
//! Same ledger, files, contracts and exit codes as the Python package in handoffs/ (both can run on one ledger).
mod actions;
mod assess;
mod audit;
mod board;
mod brief;
mod debug;
mod display;
mod error;
mod help;
mod herdr;
mod hook;
mod ledger;
mod live;
mod observer;
mod paths;
mod spin;
mod term;
mod titles;
mod transcripts;
mod util;
mod watch;
mod widths;

use error::{Error, Result};
use herdr::Herdr;
use ledger::Ledger;
use serde_json::{json, Value};
use std::path::PathBuf;
use util::{dumps, dumps_indent, g, pystr, thousands, truthy};

pub const PLUGIN_ID: &str = "agent.handoffs";
pub const SOURCE: &str = "plugin:agent.handoffs";

/// The plugin tree: the nearest ancestor of this executable that holds herdr-plugin.toml.
pub fn plugin_root() -> Option<PathBuf> {
    let exe = self_exe()?;
    exe.ancestors().skip(1).find(|d| d.join("herdr-plugin.toml").is_file()).map(PathBuf::from)
}

/// This binary's path. /proc/self/exe reads "<path> (deleted)" once bin/build-native has moved a new build over the
/// running one; the path itself (now the new build) is what children must run.
pub fn self_exe() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let s = exe.to_string_lossy();
    match s.strip_suffix(" (deleted)") {
        Some(p) => Some(PathBuf::from(p)),
        None => Some(exe),
    }
}

/// Start this executable with `args`, detached (own session, no stdio). Returns its pid.
pub fn spawn_detached(args: &[&str]) -> Option<u32> {
    use std::os::unix::process::CommandExt;
    let exe = self_exe()?;
    let mut c = std::process::Command::new(exe);
    c.args(args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    unsafe {
        c.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    c.spawn().ok().map(|ch| ch.id())
}

// ---- argument parsing (the argparse subset the Python CLI used) ------------------------------------------------

pub(crate) struct Args {
    cmd: String,
    pos: Vec<String>,
    opts: std::collections::HashMap<String, String>,
    flags: std::collections::HashSet<String>,
    rest: Vec<String>,
    /// `--help` or `-h` was given: print the help of `cmd` (the top-level help when `cmd` is empty) and exit 0
    help: bool,
}

impl Args {
    fn opt(&self, k: &str) -> Option<&str> {
        self.opts.get(k).map(String::as_str)
    }
    fn flag(&self, k: &str) -> bool {
        self.flags.contains(k)
    }
}

fn usage_error(msg: &str) -> i32 {
    eprintln!("usage: handoffs <command> [options]  (handoffs --help lists the commands)\nhandoffs: error: {msg}");
    2
}

/// The commands that take --json (it may also come before the command: `handoffs --json prompt A`).
const JSON_CMDS: [&str; 6] = ["start", "watch", "status", "reply", "usage", "prompt"];

/// The JSON envelope of the newer --json outputs (start, watch, prompt): one object on stdout.
fn ok_envelope(result: Value) -> Value {
    json!({"schema": 1, "ok": true, "result": result})
}

fn error_envelope(code: &str, message: &str) -> Value {
    json!({"schema": 1, "ok": false, "error": {"code": code, "message": message}})
}

/// (positional names, options taking a value, flags, takes a remainder)
type CommandSpec = (&'static [&'static str], &'static [&'static str], &'static [&'static str], bool);

fn spec(cmd: &str) -> Option<CommandSpec> {
    Some(match cmd {
        "start" => (
            &[],
            &["--brief", "--kind", "--name", "--cwd", "--attempt", "--report", "--prompt", "--workspace"],
            &["--dry-run", "--json"],
            true,
        ),
        "adopt" => (&["target"], &["--attempt", "--report", "--brief", "--since"], &[], false),
        "watch" => (&["key"], &["--exit-on", "--blocked", "--timeout", "--heartbeat", "--poll"], &["--json"], false),
        "status" => (&[], &[], &["--json"], false),
        "reply" | "usage" | "prompt" => (&["key"], &[], &["--json"], false),
        "close" => (&[], &[], &["--yes"], false),
        "observe" => (&["attempt"], &[], &[], false),
        "import-v0" => (&[], &["--from"], &["--dry-run"], false),
        "hook" | "startup" | "refresh" | "jump" | "view" | "board" | "reply-popup" | "close-popup" | "start-popup"
        | "tabbar" | "agent-hook" | "statusline" => (&[], &[], &[], false),
        "spinner" => (&[], &["--ticks"], &["--stop"], false),
        "debug" => (&["what"], &[], &[], true),
        _ => return None,
    })
}

pub(crate) fn parse(argv: &[String]) -> std::result::Result<Args, String> {
    let hoisted: Vec<String>;
    let argv = if argv.len() >= 2 && argv[0] == "--json" && JSON_CMDS.contains(&argv[1].as_str()) {
        hoisted = [argv[1].clone(), argv[0].clone()].into_iter().chain(argv[2..].iter().cloned()).collect();
        &hoisted[..]
    } else {
        argv
    };
    let new = |cmd: &str, help: bool| Args {
        cmd: cmd.to_string(),
        pos: vec![],
        opts: Default::default(),
        flags: Default::default(),
        rest: vec![],
        help,
    };
    let Some(cmd) = argv.first() else { return Err("the following arguments are required: cmd".into()) };
    if cmd == "-h" || cmd == "--help" {
        return Ok(new("", true));
    }
    let Some((pos_names, valued, flags, remainder)) = spec(cmd) else {
        return Err(format!("argument cmd: invalid choice: {}", util::pyrepr_str(cmd)));
    };
    let mut a = new(cmd, false);
    let mut i = 1;
    let required_pos = pos_names.iter().filter(|p| !p.ends_with('?')).count();
    while i < argv.len() {
        let t = &argv[i];
        if t == "-h" || t == "--help" {
            // like argparse: the help wins over everything before it, but not inside the agent's own arguments
            return Ok(new(cmd, true));
        }
        if remainder && a.pos.len() >= required_pos && (t == "--" || !t.starts_with("--")) {
            a.rest = argv[i..].to_vec();
            break;
        }
        if let Some(stripped) = t.strip_prefix("--").filter(|s| !s.is_empty()) {
            let (name, inline) = match stripped.split_once('=') {
                Some((n, v)) => (format!("--{n}"), Some(v.to_string())),
                None => (t.clone(), None),
            };
            if valued.contains(&name.as_str()) {
                let v = match inline {
                    Some(v) => v,
                    None => {
                        i += 1;
                        argv.get(i).cloned().ok_or(format!("argument {name}: expected one argument"))?
                    }
                };
                a.opts.insert(name, v);
            } else if flags.contains(&name.as_str()) && inline.is_none() {
                a.flags.insert(name);
            } else {
                return Err(format!("unrecognized arguments: {t}"));
            }
        } else {
            if a.pos.len() >= pos_names.len() {
                return Err(format!("unrecognized arguments: {t}"));
            }
            a.pos.push(t.clone());
        }
        i += 1;
    }
    if a.pos.len() < required_pos {
        let missing: Vec<&str> = pos_names[a.pos.len()..required_pos].to_vec();
        return Err(format!("the following arguments are required: {}", missing.join(", ")));
    }
    if cmd == "start" && a.opt("--brief").is_none() {
        return Err("the following arguments are required: --brief".into());
    }
    if cmd == "adopt" && a.opt("--attempt").is_none() {
        return Err("the following arguments are required: --attempt".into());
    }
    for (k, choices) in [("--exit-on", &["done", "actionable"][..]), ("--blocked", &["auto", "print", "skip"][..])] {
        if let Some(v) = a.opt(k) {
            if !choices.contains(&v) {
                return Err(format!("argument {k}: invalid choice: {}", util::pyrepr_str(v)));
            }
        }
    }
    for k in ["--timeout", "--heartbeat", "--poll"] {
        if let Some(v) = a.opt(k) {
            if v.parse::<f64>().is_err() {
                return Err(format!("argument {k}: invalid float value: {}", util::pyrepr_str(v)));
            }
        }
    }
    Ok(a)
}

fn main() {
    // Rust ignores SIGPIPE, so println! to a closed pipe (`status --json | head`, a tab-bar command cut off at its
    // timeout) would panic; the default action ends the process quietly instead.
    unsafe {
        libc::signal(libc::SIGPIPE, libc::SIG_DFL);
    }
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let args = match parse(&argv) {
        Ok(a) => a,
        Err(e) => std::process::exit(usage_error(&e)),
    };
    if args.help {
        // before any state, Herdr or ledger access
        print!("{}", help::command(&args.cmd).unwrap_or(help::TOP));
        std::process::exit(0);
    }
    if args.cmd == "hook" {
        std::process::exit(hook::main());
    }
    if args.cmd == "statusline" {
        // read-only: no Ledger::new() (it would create the state directory)
        let mut text = String::new();
        let _ = std::io::Read::read_to_string(&mut std::io::stdin(), &mut text);
        let pane = std::env::var("HERDR_PANE_ID").ok().filter(|p| !p.is_empty());
        println!("{}", board::statusline(&text, &Herdr::new(), &paths::config(), pane.as_deref()));
        std::process::exit(0);
    }
    if args.cmd == "agent-hook" {
        // inside the agent's own hook: no ledger, at most one socket report per token
        std::process::exit(live::main());
    }
    let (herdr, ledger) = (Herdr::new(), Ledger::new());
    let code = match dispatch(&args, &herdr, &ledger) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("handoffs {}: {e}", args.cmd);
            if ["start", "watch", "prompt"].contains(&args.cmd.as_str()) && args.flag("--json") {
                let code = match e {
                    Error::Action(_) => "action_failed",
                    Error::Herdr { .. } => "herdr_failed",
                    Error::Ledger(_) => "ledger_failed",
                };
                println!("{}", dumps(&error_envelope(code, &e.to_string())));
            }
            1
        }
    };
    std::process::exit(code);
}

fn fnum(a: &Args, k: &str) -> Option<f64> {
    a.opt(k).and_then(|v| v.parse().ok())
}

fn dispatch(a: &Args, herdr: &Herdr, ledger: &Ledger) -> Result<i32> {
    let cfg = || paths::config();
    match a.cmd.as_str() {
        "start" => {
            let native: Vec<String> =
                if a.rest.first().map(String::as_str) == Some("--") { a.rest[1..].to_vec() } else { a.rest.clone() };
            let live = actions::live_names(herdr)?;
            let sa = actions::StartArgs {
                brief: a.opt("--brief").unwrap_or(""),
                kind: a.opt("--kind").unwrap_or("codex"),
                name: a.opt("--name"),
                cwd: a.opt("--cwd"),
                attempt: a.opt("--attempt"),
                report: a.opt("--report"),
                prompt: a.opt("--prompt"),
                workspace: a.opt("--workspace"),
                native,
            };
            let plan = actions::plan_start(&sa, Some(ledger), &live)?;
            if a.flag("--dry-run") {
                if a.flag("--json") {
                    println!("{}", dumps(&ok_envelope(json!({"dry_run": true, "plan": plan}))));
                } else {
                    println!("{}", dumps_indent(&plan, 1));
                }
                return Ok(0);
            }
            let r = actions::start(&plan, herdr, ledger)?;
            let prompted = truthy(&r["prompted"]);
            if a.flag("--json") {
                let note = if truthy(&r["note"]) { r["note"].clone() } else { Value::Null };
                println!(
                    "{}",
                    dumps(&ok_envelope(json!({"dry_run": false, "attempt": r["attempt"], "name": r["name"],
                        "tab": r["tab"], "pane": r["pane"], "prompted": prompted, "note": note,
                        "watch": format!("handoffs watch {}", pystr(&r["attempt"]))})))
                );
                return Ok(if prompted { 0 } else { 2 });
            }
            let note = if truthy(&r["note"]) { format!(" — {}", pystr(&r["note"])) } else { String::new() };
            println!(
                "{} {} {} tab {} pane {}{note}\nwatch: handoffs watch {}",
                if prompted { "PROMPTED" } else { "NOT PROMPTED" },
                pystr(&r["name"]),
                pystr(&r["attempt"]),
                pystr(&r["tab"]),
                pystr(&r["pane"]),
                pystr(&r["attempt"])
            );
            Ok(if prompted { 0 } else { 2 })
        }
        "adopt" => {
            let since = a.opt("--since");
            if let Some(s) = since {
                if util::parse_ts(s).is_none() {
                    return error::action(format!("--since {}: an ISO 8601 time with its zone", util::pyrepr_str(s)));
                }
            }
            let attempt = a.opt("--attempt").unwrap_or("");
            let r = actions::adopt(&a.pos[0], attempt, herdr, ledger, a.opt("--report"), a.opt("--brief"), since)?;
            let who = if truthy(&r["name"]) { pystr(&r["name"]) } else { pystr(&r["pane"]) };
            println!("ADOPTED {who} {} (the plugin will not close this tab)", pystr(&r["attempt"]));
            Ok(0)
        }
        "watch" => {
            let json_out = a.flag("--json");
            let o = watch::Opts {
                exit_on: a.opt("--exit-on").unwrap_or("done").into(),
                blocked: a.opt("--blocked").unwrap_or("auto").into(),
                heartbeat: fnum(a, "--heartbeat"),
                poll: fnum(a, "--poll").unwrap_or(10.0),
                timeout: fnum(a, "--timeout"),
                to_stderr: json_out,
            };
            if !json_out {
                return watch::run(&a.pos[0], &o, herdr, ledger, None);
            }
            let mut rec = Value::Null;
            let code = watch::run(&a.pos[0], &o, herdr, ledger, Some(&mut rec))?;
            let doc = match rec.get("error") {
                Some(err) => error_envelope(&pystr(g(err, "code")), &pystr(g(err, "message"))),
                None => ok_envelope(rec),
            };
            println!("{}", dumps(&doc));
            Ok(code)
        }
        "status" => {
            if a.flag("--json") {
                let ag = herdr.agents()?;
                let rws = board::rows(&ledger.open_entries(), &ag, None, &board::live_views(&ag, &cfg()));
                let list: Vec<Value> = rws
                    .iter()
                    .map(|r| {
                        let mut m = serde_json::Map::new();
                        for (k, v) in r.as_object().unwrap() {
                            if k == "entry" {
                                continue;
                            }
                            m.insert(if k == "usage" { "provider_usage".into() } else { k.clone() }, v.clone());
                        }
                        let e = &r["entry"];
                        m.insert("ack".into(), g(e, "ack").clone());
                        m.insert("report".into(), g(e, "report").clone());
                        m.insert("ack_state".into(), g(e, "ack_state").clone());
                        Value::Object(m)
                    })
                    .collect();
                let doc = json!({"schema": 1, "ledger": ledger.path.display().to_string(),
                                 "ledger_stats": ledger.stats.borrow().clone(), "handoffs": list});
                println!("{}", dumps_indent(&doc, 1));
            } else {
                println!("{}", board::text(herdr, ledger, &cfg(), 110)?);
            }
            Ok(0)
        }
        "reply" => {
            let (src, body) = actions::reply(&a.pos[0], herdr, ledger)?;
            if a.flag("--json") {
                println!("{}", dumps(&json!({"source": src, "text": body})));
            } else {
                println!("[{src}]\n{body}");
            }
            Ok(0)
        }
        "usage" => {
            let tr = actions::usage(&a.pos[0], herdr, ledger)?;
            if a.flag("--json") {
                let mut m = tr.as_object().cloned().unwrap_or_default();
                m.remove("last_reply");
                println!("{}", dumps_indent(&Value::Object(m), 1));
            } else {
                let model = if truthy(g(&tr, "model")) { pystr(g(&tr, "model")) } else { String::new() };
                let agent = if tr.get("agent").is_some() { pystr(g(&tr, "agent")) } else { String::new() };
                let input = util::num(g(&tr, "input_tokens")).unwrap_or(0.0) as i64;
                let s = format!(
                    "{agent} {model} · {} · input {} · {}",
                    assess::tokens_summary(&tr),
                    thousands(input),
                    assess::limit_summary(&tr)
                );
                println!("{}", s.trim_matches(|c| c == ' ' || c == '·'));
            }
            Ok(0)
        }
        "prompt" => {
            let (sent, reason) = actions::prompt_pending(&a.pos[0], herdr, ledger)?;
            if a.flag("--json") {
                let why = if reason.is_empty() { Value::Null } else { json!(reason) };
                println!("{}", dumps(&ok_envelope(json!({"attempt": a.pos[0], "sent": sent, "reason": why}))));
            } else if sent {
                println!("PROMPTED {}", a.pos[0]);
            } else {
                println!("NOT SENT {}: {reason}", a.pos[0]);
            }
            Ok(0)
        }
        "close" => {
            let fin = actions::finished(ledger);
            for e in &fin {
                let (ok, _, why) = actions::resolve_close(e, herdr);
                println!(
                    "  {} {} tab {} pane {}: {}",
                    pystr(g(e, "name")),
                    pystr(g(e, "attempt")),
                    pystr(g(e, "tab")),
                    pystr(g(e, "pane")),
                    if ok { "matches live".to_string() } else { format!("refused: {why}") }
                );
            }
            if fin.is_empty() {
                println!("nothing to close");
            } else if a.flag("--yes") {
                for r in actions::close(&fin, herdr, ledger)? {
                    let res = pystr(&r["result"]);
                    let tail = if res == "closed" { String::new() } else { format!(": {}", pystr(&r["reason"])) };
                    println!("{} {}{tail}", res.to_uppercase(), pystr(&r["attempt"]));
                }
            } else {
                println!("(dry run: pass --yes to close the matching ones)");
            }
            Ok(0)
        }
        "observe" => {
            observer::observe(&a.pos[0], herdr, ledger, cfg())?;
            Ok(0)
        }
        "import-v0" => {
            println!("{}", dumps_indent(&ledger::import_v0(ledger, a.opt("--from"), a.flag("--dry-run"))?, 1));
            Ok(0)
        }
        "startup" | "refresh" => {
            let c = cfg();
            hook::refresh_all(herdr, ledger, &c, &hook::default_spawn)?;
            if a.cmd == "startup" {
                spin::spawn(&c);
            }
            Ok(0)
        }
        "spinner" => {
            if a.flag("--stop") {
                return Ok(if spin::stop() { 0 } else { 1 });
            }
            let ticks = match a.opt("--ticks") {
                Some(t) => Some(t.parse::<usize>().map_err(|_| crate::error::Error::Action(format!("--ticks {t}")))?),
                None => None,
            };
            Ok(spin::run(herdr, ledger, ticks))
        }
        "jump" => {
            if actions::jump(herdr, ledger)?.is_none() {
                let _ = herdr.notify("Nothing needs you", None, "none");
            }
            Ok(0)
        }
        "view" => {
            let f = paths::state_dir().join("view-on");
            if f.exists() {
                herdr.view_clear()?;
                let _ = std::fs::remove_file(&f);
            } else {
                herdr.view_set()?;
                std::fs::write(&f, b"").map_err(|e| Error::Action(format!("{}: {e}", f.display())))?;
            }
            Ok(0)
        }
        "board" => Ok(board::ui(herdr, ledger, &cfg())),
        "reply-popup" => board::reply_popup(herdr, ledger),
        "close-popup" => board::close_popup(herdr, ledger),
        "start-popup" => board::start_popup(herdr, ledger),
        "tabbar" => {
            println!("{}", board::tabbar(herdr, ledger, &cfg())?);
            Ok(0)
        }
        "debug" => debug::main(&a.pos[0], &a.rest),
        _ => Ok(2),
    }
}
