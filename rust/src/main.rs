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

/// `handoffs debug --help` (a development command the Python parser does not have, so help.rs has no text for it).
const DEBUG_HELP: &str = "usage: handoffs debug <what> [ARGS]\n\n(development) the pure parts of the plugin as JSON, \
                          for the differential tests (tests/test_native_parity.py); not used by Herdr\n";

/// The options of one command with a fixed choice list (argparse `choices`), and the float ones (`type=float`).
const CHOICES: [(&str, &[&str]); 2] =
    [("--exit-on", &["done", "actionable"]), ("--blocked", &["auto", "print", "skip"])];
const FLOATS: [&str; 3] = ["--timeout", "--heartbeat", "--poll"];

fn choose_from(choices: &[&str]) -> String {
    choices.iter().map(|c| util::pyrepr_str(c)).collect::<Vec<_>>().join(", ")
}

/// How argparse reads one token of a command line, given the options it knows (`--help` first).
enum Tok {
    /// a known option, with the value after `=` when there is one
    Opt(String, Option<String>),
    /// looks like an option but is none of them: an unrecognized argument
    Unknown,
    /// a prefix of more than one option: argparse's error when it reaches this word, not before
    Ambiguous(String),
    /// a value or a positional argument (also `-`, negative numbers and anything with a space)
    Arg,
    /// `--`: everything after it is positional
    Sep,
}

/// argparse's negative-number rule (Python 3.14 `-\.?\d`, matched at the start): `-1e3`, `-1.` and `-1x` are
/// values, never options (the value's own type check comes later).
fn negative_number(t: &str) -> bool {
    let r = t.strip_prefix('-').unwrap_or("");
    let r = r.strip_prefix('.').unwrap_or(r);
    t.starts_with('-') && r.bytes().next().is_some_and(|c| c.is_ascii_digit())
}

fn classify(t: &str, known: &[&str]) -> Tok {
    if !t.starts_with('-') || t.len() == 1 {
        return Tok::Arg;
    }
    if t == "--" {
        return Tok::Sep;
    }
    if let Some(rest) = t.strip_prefix("-h").filter(|_| !t.starts_with("--")) {
        // -hX: argparse runs -h first, and the help exits; -h=X and -h-X give -h a value it ignores (an error)
        let inline = match rest.as_bytes().first() {
            Some(b'=') => Some(rest[1..].to_string()),
            Some(b'-') => Some(rest.to_string()),
            _ => None,
        };
        return Tok::Opt("--help".into(), inline);
    }
    if known.contains(&t) {
        return Tok::Opt(t.to_string(), None);
    }
    let (name, inline) = match t.split_once('=') {
        Some((n, v)) => (n, Some(v.to_string())),
        None => (t, None),
    };
    if inline.is_some() && known.contains(&name) {
        return Tok::Opt(name.to_string(), inline);
    }
    if name.starts_with("--") {
        // argparse accepts an unambiguous prefix of a long option (allow_abbrev)
        let m: Vec<&str> = known.iter().copied().filter(|k| k.starts_with(name)).collect();
        if m.len() > 1 {
            return Tok::Ambiguous(format!("ambiguous option: {t} could match {}", m.join(", ")));
        }
        if let Some(k) = m.first() {
            return Tok::Opt(k.to_string(), inline);
        }
    }
    if negative_number(t) || t.contains(' ') {
        return Tok::Arg;
    }
    Tok::Unknown
}

/// argparse's error for `--help=X` (and `-h=X`): the help takes no value.
fn help_value(v: &str) -> String {
    format!("argument -h/--help: ignored explicit argument {}", util::pyrepr_str(v))
}

/// The parsed command line, the way argparse does it in handoffs/cli.py: an option that takes a value never takes
/// another option as its value (`--prompt=--help` spells a literal one), `-h`/`--help` wins over whatever comes
/// after it except a bad value, unknown options are reported after the rest was read, unambiguous prefixes of long
/// options work (an ambiguous one fails when it is reached), `--help=X` is an error, a top-level `--` makes the
/// next word the command. Each Err is the message of a usage error (exit 2).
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
    // the top level knows only --help; anything else that looks like an option before the command is unrecognized
    let mut extras: Vec<String> = vec![];
    let mut i = 0;
    while i < argv.len() {
        match classify(&argv[i], &["--help"]) {
            Tok::Opt(_, Some(v)) => return Err(help_value(&v)),
            Tok::Opt(..) => return Ok(new("", true)),
            Tok::Ambiguous(e) => return Err(e),
            Tok::Unknown => extras.push(argv[i].clone()),
            Tok::Sep => {
                i += 1; // the next word is the command, even one that looks like an option
                break;
            }
            Tok::Arg => break,
        }
        i += 1;
    }
    let Some(cmd) = argv.get(i) else { return Err("the following arguments are required: <command>".into()) };
    let Some((pos_names, valued, flags, remainder)) = spec(cmd) else {
        return Err(format!(
            "argument <command>: invalid choice: {} (choose from {})",
            util::pyrepr_str(cmd),
            choose_from(&help::COMMANDS)
        ));
    };
    let known: Vec<&str> = ["--help"].iter().chain(valued).chain(flags).copied().collect();
    let argv = &argv[i + 1..];
    // like argparse, every token before `--` is classified first (an ambiguous prefix fails only when reached)
    let sep = argv.iter().position(|t| t == "--").unwrap_or(argv.len());
    let toks: Vec<Tok> = argv[..sep].iter().map(|t| classify(t, &known)).collect();
    let tok = |j: usize| {
        if j < sep {
            &toks[j]
        } else if j == sep {
            &Tok::Sep
        } else {
            &Tok::Arg
        }
    };
    let mut a = new(cmd, false);
    let required_pos = pos_names.iter().filter(|p| !p.ends_with('?')).count();
    let mut positional_only = false;
    let mut j = 0;
    while j < argv.len() {
        let t = &argv[j];
        let kind = if positional_only { &Tok::Arg } else { tok(j) };
        if remainder && a.pos.len() >= required_pos && matches!(kind, Tok::Arg | Tok::Sep) {
            a.rest = argv[j..].to_vec();
            break;
        }
        match kind {
            Tok::Sep => positional_only = true,
            Tok::Unknown => extras.push(t.clone()),
            Tok::Ambiguous(e) => return Err(e.clone()),
            Tok::Arg => {
                if a.pos.len() >= pos_names.len() {
                    extras.push(t.clone());
                } else {
                    a.pos.push(t.clone());
                }
            }
            Tok::Opt(name, inline) => {
                if name == "--help" {
                    if let Some(v) = inline {
                        return Err(help_value(v));
                    }
                    // the help wins over everything before it, but not inside the agent's own arguments
                    return Ok(new(cmd, true));
                }
                if valued.contains(&name.as_str()) {
                    let v = match inline {
                        Some(v) => v.clone(),
                        None if j + 1 < argv.len() && matches!(tok(j + 1), Tok::Arg) => {
                            j += 1;
                            argv[j].clone()
                        }
                        None => return Err(format!("argument {name}: expected one argument")),
                    };
                    if let Some((_, choices)) = CHOICES.iter().find(|(k, _)| k == name) {
                        if !choices.contains(&v.as_str()) {
                            let (r, c) = (util::pyrepr_str(&v), choose_from(choices));
                            return Err(format!("argument {name}: invalid choice: {r} (choose from {c})"));
                        }
                    }
                    if FLOATS.contains(&name.as_str()) && v.parse::<f64>().is_err() {
                        return Err(format!("argument {name}: invalid float value: {}", util::pyrepr_str(&v)));
                    }
                    if FLOATS.contains(&name.as_str()) {
                        let seconds = v.parse::<f64>().unwrap();
                        if !(0.0..=i32::MAX as f64).contains(&seconds) || (name != "--timeout" && seconds == 0.0) {
                            return Err(format!("argument {name}: seconds outside supported range"));
                        }
                    }
                    if name == "--ticks" && v.parse::<i64>().is_err() {
                        return Err(format!("argument {name}: invalid int value: {}", util::pyrepr_str(&v)));
                    }
                    a.opts.insert(name.clone(), v);
                } else if let Some(v) = inline {
                    return Err(format!("argument {name}: ignored explicit argument {}", util::pyrepr_str(v)));
                } else {
                    a.flags.insert(name.clone());
                }
            }
        }
        j += 1;
    }
    let mut missing: Vec<&str> = pos_names[a.pos.len().min(required_pos)..required_pos].to_vec();
    for (c, k) in [("start", "--brief"), ("adopt", "--attempt")] {
        if cmd == c && a.opt(k).is_none() {
            missing.push(k);
        }
    }
    if !missing.is_empty() {
        return Err(format!("the following arguments are required: {}", missing.join(", ")));
    }
    if !extras.is_empty() {
        return Err(format!("unrecognized arguments: {}", extras.join(" ")));
    }
    Ok(a)
}

/// `--json` among the arguments before `--` (after it they belong to the agent): a usage error is then also one
/// JSON object on stdout.
fn json_requested(argv: &[String]) -> bool {
    argv.iter().take_while(|t| *t != "--").any(|t| t == "--json")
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
        Err(e) => {
            let code = usage_error(&e);
            if json_requested(&argv) {
                println!("{}", dumps(&error_envelope("usage_error", &e)));
            }
            std::process::exit(code);
        }
    };
    if args.help {
        // before any state, Herdr or ledger access
        let text = match args.cmd.as_str() {
            "" => help::TOP,
            "debug" => DEBUG_HELP,
            c => help::command(c).unwrap_or(help::TOP),
        };
        print!("{text}");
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
    if args.cmd == "debug" && args.pos.first().map(String::as_str) == Some("parse") {
        std::process::exit(debug::main("parse", &args.rest).unwrap_or(1));
    }
    // an unusable state directory or an unreadable ledger is a ledger_failed error, never an empty ledger (where
    // every lookup would be a false "not found")
    let code = match Ledger::open().and_then(|ledger| dispatch(&args, &Herdr::new(), &ledger)) {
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
                let rws = board::rows(&ledger.open_entries()?, &ag, None, &board::live_views(&ag, &cfg()));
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
            let fin = actions::finished(ledger)?;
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
            let ticks = a.opt("--ticks").map(|t| t.parse::<i64>().unwrap().max(0) as usize);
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

#[cfg(test)]
mod tests {
    use super::*;

    fn p(args: &[&str]) -> std::result::Result<Args, String> {
        parse(&args.iter().map(|s| s.to_string()).collect::<Vec<_>>())
    }

    #[test]
    fn an_option_never_takes_an_option_as_its_value() {
        // as argparse: a missing value, not a prompt or a brief named "--help" (nothing may start)
        for args in [
            &["start", "--brief", "b", "--prompt", "--help"][..],
            &["start", "--brief", "--help"],
            &["start", "--brief", "-h"],
            &["start", "--brief", "b", "--prompt", "-x"],
            &["watch", "A", "--timeout", "--json"],
            &["start", "--brief", "b", "--prompt", "--"],
        ] {
            let e = p(args).err().unwrap_or_else(|| panic!("{args:?} parsed"));
            assert!(e.ends_with(": expected one argument"), "{args:?}: {e}");
        }
        let a = p(&["start", "--brief", "b", "--prompt=--help"]).unwrap();
        assert_eq!((a.help, a.opt("--prompt")), (false, Some("--help")));
        for v in ["-5", "-", "-x y"] {
            assert_eq!(p(&["start", "--brief", "b", "--prompt", v]).unwrap().opt("--prompt"), Some(v));
        }
    }

    #[test]
    fn help_wins_like_argparse() {
        for args in [
            &["--json", "--help"][..],
            &["watch", "--bogus", "--help"],
            &["start", "--he"],
            &["-x", "-h"],
            &["watch", "--help", "--exit-on", "never"],
        ] {
            assert!(p(args).map(|a| a.help).unwrap_or(false), "{args:?}");
        }
        // a bad value before the help is still an error; so is an ambiguous prefix; agent arguments are not ours
        assert!(p(&["watch", "--exit-on", "never", "--help"]).is_err());
        assert_eq!(p(&["watch", "A", "--h"]).err().unwrap(), "ambiguous option: --h could match --help, --heartbeat");
        assert_eq!(p(&["start", "--brief", "b", "--", "--help"]).unwrap().rest, ["--", "--help"]);
        assert_eq!(p(&["start", "--brief", "b", "x", "--help"]).unwrap().rest, ["x", "--help"]);
    }

    #[test]
    fn usage_errors_read_like_argparse() {
        assert_eq!(p(&["watch", "A", "--bogus", "x"]).err().unwrap(), "unrecognized arguments: --bogus x");
        assert_eq!(p(&["close", "--json"]).err().unwrap(), "unrecognized arguments: --json");
        assert_eq!(p(&["adopt"]).err().unwrap(), "the following arguments are required: target, --attempt");
        assert_eq!(p(&["watch", "A", "--json=1"]).err().unwrap(), "argument --json: ignored explicit argument '1'");
        assert_eq!(p(&["--json"]).err().unwrap(), "the following arguments are required: <command>");
        assert!(p(&["bogus"])
            .err()
            .unwrap()
            .starts_with("argument <command>: invalid choice: 'bogus' (choose from 'start'"));
        assert_eq!(p(&["watch", "A", "--tim", "1"]).unwrap().opt("--timeout"), Some("1"));
        assert_eq!(p(&["watch", "--", "A"]).unwrap().pos, ["A"]);
    }

    #[test]
    fn help_takes_no_value_and_negative_numbers_are_values() {
        // --help=X, -h=X and -h-X are usage errors, never help (argparse: "ignored explicit argument")
        for (args, v) in [
            (&["--help=1"][..], "'1'"),
            (&["-h=1"], "'1'"),
            (&["watch", "--help=1"], "'1'"),
            (&["watch", "A", "--help=bad", "--json"], "'bad'"),
            (&["watch", "A", "--hel=x y"], "'x y'"),
            (&["watch", "A", "-h-x"], "'-x'"),
            (&["--help="], "''"),
        ] {
            let e = p(args).err().unwrap_or_else(|| panic!("{args:?} parsed"));
            assert_eq!(e, format!("argument -h/--help: ignored explicit argument {v}"), "{args:?}");
        }
        assert!(p(&["watch", "A", "-hx=1"]).unwrap().help);
        // after a top-level `--` the next word is the command, whatever it looks like
        for (args, c) in [(&["--", "--help"][..], "'--help'"), (&["--", "--json"], "'--json'"), (&["--", "--"], "'--'")]
        {
            let e = p(args).err().unwrap_or_else(|| panic!("{args:?} parsed"));
            assert!(e.starts_with(&format!("argument <command>: invalid choice: {c} (choose from")), "{args:?}: {e}");
        }
        assert!(p(&["--", "watch", "--help"]).unwrap().help);
        assert_eq!(p(&["--", "status"]).unwrap().cmd, "status");
        // an ambiguous prefix fails only when argparse reaches it: a --help before it still wins
        assert!(p(&["watch", "--help", "--h"]).unwrap().help);
        assert!(p(&["watch", "A", "--help", "--h"]).unwrap().help);
        assert_eq!(
            p(&["watch", "A", "--h", "--help"]).err().unwrap(),
            "ambiguous option: --h could match --help, --heartbeat"
        );
        assert_eq!(p(&["watch", "A", "--timeout", "--h"]).err().unwrap(), "argument --timeout: expected one argument");
        // argparse's negative-number rule is `-\.?\d` at the start: such a word is a value
        for v in ["-1e3", "-1.", "-.5", "-1", "-1.x"] {
            assert_eq!(p(&["start", "--brief", "b", "--prompt", v]).unwrap().opt("--prompt"), Some(v));
        }
        assert!(p(&["watch", "A", "--timeout", "-1e3"]).is_err());
        assert!(p(&["watch", "A", "--timeout", "-1."]).is_err());
        assert_eq!(p(&["watch", "-1e3"]).unwrap().pos, ["-1e3"]);
        assert_eq!(
            p(&["spinner", "--ticks", "abc"]).err().unwrap(),
            "argument --ticks: invalid int value: 'abc'"
        );
        assert_eq!(p(&["spinner", "--ticks", "-1"]).unwrap().opt("--ticks"), Some("-1"));
        assert_eq!(
            p(&["watch", "A", "--timeout", "-1abc"]).err().unwrap(),
            "argument --timeout: invalid float value: '-1abc'"
        );
        for v in ["-inf", "-.x", "-x1"] {
            let e = p(&["watch", "A", "--timeout", v]).err().unwrap();
            assert_eq!(e, "argument --timeout: expected one argument", "{v}");
        }
    }

    #[test]
    fn json_is_requested_only_before_the_agent_arguments() {
        let j = |args: &[&str]| json_requested(&args.iter().map(|s| s.to_string()).collect::<Vec<_>>());
        assert!(j(&["watch", "--json"]) && j(&["--json", "bogus"]));
        assert!(!j(&["start", "--brief", "b", "--", "--json"]) && !j(&["watch", "--json=1"]));
    }
}
