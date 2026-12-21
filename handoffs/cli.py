"""handoffs: watched hand-offs between agents in Herdr.

The full reference is docs/commands.md. In short:

For you or the delegating agent:
  handoffs start --brief B.md [--kind codex|claude|agy] [--name N] [--cwd DIR] [--attempt ID] [--report R]
                 [--prompt TEXT] [--workspace ID] [--dry-run] [--json] [-- AGENT-ARGS]
  handoffs adopt <agent> --attempt ID [--report R] [--brief B] [--since ISO]   track an agent you prompted
  handoffs watch <attempt|name> [--exit-on done|actionable] [--blocked auto|print|skip] [--timeout S] [--json]
  handoffs status [--json]                       every agent and hand-off
  handoffs reply <attempt|name|pane> [--json]    exact last reply, from the transcript
  handoffs usage <attempt|name|pane> [--json]    tokens, time, model, Codex limits
  handoffs prompt <attempt> [--json]             send the stored prompt once after a startup dialog
  handoffs close [--yes]                         close completed tabs this plugin created
  handoffs import-v0 [--dry-run] [--from PATH]   copy a v0 ledger into v1 (the v0 file is only read)
For Herdr (the manifest): hook, startup, refresh, jump, view, board, reply-popup, close-popup, start-popup,
tabbar. `observe <attempt>` is the detached observer the hook starts. `spinner [--stop]` is the animated
icon (config "spinner" and "agent_marks") that startup starts.
For the agents' own hooks (bin/install-agent-hooks): `agent-hook` reads one hook payload on stdin (subagents and
the current action, config "agent_tree" and "agent_action"). `statusline` is Claude Code's status line command.
"""
import argparse
import json
import os
import sys

from . import actions, assess, board, hook, live, observer, paths, spin, watch
from .herdr import Herdr, HerdrError
from .ledger import Ledger, LedgerError, import_v0, parse_ts

JSON_CMDS = ("start", "watch", "status", "reply", "usage", "prompt")   # commands that take --json
# exit codes, shown by --help here and in the native build (docs/commands.md has the full table)
EXITS = """exit codes:
  0  success
  1  operational error (watch: also gone or closed)
  2  usage error (start: tab created but not prompted; watch: another actionable result)
  3  watch: timeout
--json works before or after the command. Full reference: docs/commands.md"""
START_EXITS = "exit codes: 0 prompted (or --dry-run), 1 error, 2 tab created but not prompted (or a usage error)"
WATCH_EXITS = ("exit codes: 0 completed, 1 gone, closed or error, 2 another actionable result (or a usage error), "
               "3 timeout")
PROMPT_EXITS = "exit codes: 0 evaluated (sent, or skipped because it was already sent), 1 refused or error, " \
    "2 usage error"


def envelope(result=None, code=None, message=None):
    """The JSON envelope of the newer --json outputs (start, watch, prompt): one object on stdout."""
    if code:
        return {"schema": 1, "ok": False, "error": {"code": code, "message": message}}
    return {"schema": 1, "ok": True, "result": result}


def hoist_json(argv):
    """`handoffs --json CMD ...` is `handoffs CMD --json ...` (the flag works before or after the command)."""
    if len(argv) >= 2 and argv[0] == "--json" and argv[1] in JSON_CMDS:
        return [argv[1], "--json", *argv[2:]]
    return argv


class UsageError(Exception):
    """A command line the parser rejects (exit 2). Raised in place of argparse's own exit, so that main() can also
    print the JSON error object when --json was given."""

    def __init__(self, parser, message):
        super().__init__(message)
        self.parser = parser


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(self, message)


def json_requested(argv):
    """`--json` among the arguments before `--` (after it they belong to the agent)."""
    return "--json" in (argv[:argv.index("--")] if "--" in argv else argv)


ERROR_CODES = ((actions.ActionError, "action_failed"), (HerdrError, "herdr_failed"), (LedgerError, "ledger_failed"),
               (OSError, "os_error"))


def seconds(value, *, positive=False):
    try:
        result = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid float value: {value!r}") from None
    if not paths.valid_seconds(result, positive=positive):
        raise argparse.ArgumentTypeError("seconds outside supported range")
    return result


def interval(value):
    return seconds(value, positive=True)


def parser():
    """The argument parser (the native build's --help text is generated from it: tests/test_agent_json.py)."""
    fmt = argparse.RawDescriptionHelpFormatter
    ap = Parser(prog="handoffs", description=__doc__.splitlines()[0], formatter_class=fmt, epilog=EXITS)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>")
    s = sub.add_parser("start", help="start an agent in a new tab, prompt it and record the hand-off",
                       epilog=START_EXITS)
    s.add_argument("--brief", required=True, help="the brief file (gives the attempt ID and the report path)")
    s.add_argument("--kind", default="codex", help="codex, claude or agy (default: codex)")
    for opt, h in (("--name", "Herdr agent name (default: <kind>-<slug>-<aN> from the attempt ID)"),
                   ("--cwd", "working directory of the agent (default: the current directory)"),
                   ("--attempt", "attempt ID (default: from the brief)"),
                   ("--report", "report file the agent must write (default: from the brief)"),
                   ("--prompt", "replace the one-line prompt"),
                   ("--workspace", "Herdr workspace (default: $HERDR_WORKSPACE_ID)")):
        s.add_argument(opt, help=h)
    s.add_argument("--dry-run", action="store_true", help="print the plan as JSON and change nothing")
    s.add_argument("--json", action="store_true", help="print one JSON object (the receipt, or the plan with --dry-run)")
    s.add_argument("native", nargs=argparse.REMAINDER, help="arguments for the agent, after --")
    a = sub.add_parser("adopt", help="track an agent you prompted yourself")
    a.add_argument("target", help="Herdr agent name or pane ID")
    a.add_argument("--attempt", required=True, help="attempt ID")
    a.add_argument("--report", help="report file the agent must write")
    a.add_argument("--brief", help="the brief file")
    a.add_argument("--since", help="ISO 8601 time with zone: replies before it never count")
    w = sub.add_parser("watch", help="follow a hand-off and print only lines that need action", epilog=WATCH_EXITS)
    w.add_argument("key", help="attempt ID or agent name")
    w.add_argument("--exit-on", choices=("done", "actionable"), default="done",
                   help="exit when the hand-off ends (done) or after the first printed line (actionable)")
    w.add_argument("--blocked", choices=("auto", "print", "skip"), default="auto",
                   help="print NEEDS_USER lines (auto: only when the plugin is not enabled in Herdr)")
    w.add_argument("--timeout", type=seconds, help="give up after this many seconds (exit code 3)")
    w.add_argument("--heartbeat", type=interval, help="seconds between file checks (default: config tick_s)")
    w.add_argument("--poll", type=interval, default=10, help="seconds between Herdr reads without a socket (default: 10)")
    w.add_argument("--json", action="store_true",
                   help="print the lines on stderr and one JSON object with the final result on stdout")
    st = sub.add_parser("status", help="every agent and hand-off, as text or JSON")
    st.add_argument("--json", action="store_true", help="print JSON")
    for name, h in (("reply", "exact last reply of the agent, from its transcript"),
                    ("usage", "tokens, time, model and Codex limits, from the transcript")):
        p = sub.add_parser(name, help=h)
        p.add_argument("key", help="attempt ID, agent name or pane ID")
        p.add_argument("--json", action="store_true", help="print JSON")
    p = sub.add_parser("prompt", help="send the stored prompt once, after a start blocked at a startup dialog",
                       epilog=PROMPT_EXITS)
    p.add_argument("key", help="attempt ID")
    p.add_argument("--json", action="store_true", help="print one JSON object: whether it was sent, and why not")
    c = sub.add_parser("close", help="close completed tabs this plugin created (lists them without --yes)")
    c.add_argument("--yes", action="store_true", help="close the matching tabs")
    o = sub.add_parser("observe", help="(run by the hook) the detached observer of one attempt")
    o.add_argument("attempt")
    iv = sub.add_parser("import-v0", help="copy a v0 ledger into the v1 ledger (the v0 file is only read)")
    iv.add_argument("--dry-run", action="store_true", help="print what would be added")
    iv.add_argument("--from", dest="src", help="the v0 ledger (default: ledger.jsonl in the state directory)")
    for name, h in (("hook", "(run by Herdr) pane and tab event hook"),
                    ("startup", "(run by Herdr) rebuild the sidebar tokens and start background helpers"),
                    ("refresh", "recheck every hand-off"),
                    ("jump", "focus the agent that needs you"),
                    ("view", "toggle the agent panel view: hand-offs and blocked agents first"),
                    ("board", "(popup) the board"),
                    ("reply-popup", "(popup) last reply of the focused agent"),
                    ("close-popup", "(popup) close completed tabs"),
                    ("start-popup", "(popup) start a hand-off from a brief"),
                    ("tabbar", "one line for Herdr's tab bar"),
                    ("agent-hook", "(run by agent hooks) read one hook payload on stdin"),
                    ("statusline", "(run by Claude Code) status line from its input on stdin")):
        sub.add_parser(name, help=h)
    sp = sub.add_parser("spinner", help="(started by startup) animate the icon of working agents")
    sp.add_argument("--stop", action="store_true", help="stop the running spinner and restore the static icons")
    sp.add_argument("--ticks", type=int, help="stop after this many frames (tests)")
    return ap


def help_text(cmd=None):
    """The --help text of the native build, from parser() in one fixed layout (no terminal width, no colour).
    tools/gen_help.py writes it into rust/src/help.rs; None for an unknown command."""
    ap = parser()
    sub = next(a for a in ap._actions if isinstance(a, argparse._SubParsersAction))
    helps = {c.dest: c.help for c in sub._choices_actions}
    if cmd is None:
        out = ["usage: handoffs [--json] <command> [options]", "", ap.description, "", "commands:"]
        out += [f"  {n:<12}  {helps.get(n) or ''}".rstrip() for n in sub.choices]
        out += ["", "Run `handoffs <command> --help` for its options.", ap.epilog]
        return "\n".join(out) + "\n"
    p = sub.choices.get(cmd)
    if p is None:
        return None
    pos = [a for a in p._actions if not a.option_strings]
    opts = [a for a in p._actions if a.option_strings and not isinstance(a, argparse._HelpAction)]

    def meta(a):
        if a.nargs == argparse.REMAINDER:
            return "[-- AGENT-ARGS]"
        return f"[<{a.dest}>]" if a.nargs == "?" else f"<{a.dest}>"

    def flag(a):
        if a.nargs == 0:
            return a.option_strings[0]
        value = "|".join(a.choices) if a.choices else a.dest.upper()
        return f"{a.option_strings[0]} {value}"

    def what(a):
        h = a.help or ""
        if a.choices and not a.option_strings:
            h = (h + "; " if h else "") + "one of: " + ", ".join(a.choices)
        return h + (" (required)" if a.required and a.option_strings else "")

    usage = ["handoffs", cmd] + [meta(a) for a in pos if a.nargs != argparse.REMAINDER] + (
        ["[options]"] if opts else []) + [meta(a) for a in pos if a.nargs == argparse.REMAINDER]
    out = ["usage: " + " ".join(usage), "", helps[cmd]]
    def table(rows):
        w = min(max(len(k) for k, _ in rows), 26)
        return [f"  {k:<{w}}  {v}".rstrip() if len(k) <= w else f"  {k}\n  {'':<{w}}  {v}".rstrip() for k, v in rows]

    if pos:
        out += ["", "arguments:"] + table([(meta(a), what(a)) for a in pos])
    out += ["", "options:"] + table([("-h, --help", "print this help and exit")] + [(flag(a), what(a)) for a in opts])
    if p.epilog:
        out += ["", p.epilog]
    return "\n".join(out) + "\n"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        args = parser().parse_args(hoist_json(argv))
    except UsageError as e:   # argparse's own output on stderr, and with --json one error object on stdout
        e.parser.print_usage(sys.stderr)
        print(f"{e.parser.prog}: error: {e}", file=sys.stderr)
        if json_requested(argv):
            print(json.dumps(envelope(code="usage_error", message=str(e))))
        return 2
    if args.cmd == "agent-hook":   # inside the agent's own hook: no ledger, at most one socket report per token
        return live.main()
    if args.cmd == "statusline":   # read-only: no state directory is created
        print(board.statusline(sys.stdin.read(), pane=os.environ.get("HERDR_PANE_ID")))
        return 0

    try:
        # an unusable state directory or an unreadable ledger is a ledger_failed error, never a traceback or an
        # empty ledger (where every lookup would be a false "not found")
        # (Herdr's event hook builds its own ledger, as in the native build)
        herdr, ledger = Herdr(), None if args.cmd == "hook" else Ledger.open()
        return dispatch(args, herdr, ledger)
    except (actions.ActionError, HerdrError, LedgerError, OSError) as e:
        print(f"handoffs {args.cmd}: {e}", file=sys.stderr)
        if args.cmd in ("start", "watch", "prompt") and args.json:
            code = next(c for t, c in ERROR_CODES if isinstance(e, t))
            print(json.dumps(envelope(code=code, message=str(e))))
        return 1


def dispatch(args, herdr, ledger):
    cmd = args.cmd
    if cmd == "start":
        native = args.native[1:] if args.native[:1] == ["--"] else args.native
        plan = actions.plan_start(args.brief, args.kind, args.name, args.cwd, args.attempt, args.report, args.prompt,
                                  args.workspace, native, ledger, {a.get("name") for a in herdr.agents()})
        if args.dry_run:
            print(json.dumps(envelope({"dry_run": True, "plan": plan})) if args.json else json.dumps(plan, indent=1))
            return 0
        r = actions.start(plan, herdr, ledger)
        if args.json:
            print(json.dumps(envelope({"dry_run": False, "attempt": r["attempt"], "name": r["name"], "tab": r["tab"],
                                       "pane": r["pane"], "prompted": r["prompted"], "note": r.get("note") or None,
                                       "watch": f"handoffs watch {r['attempt']}"})))
            return 0 if r["prompted"] else 2
        print(f"{'PROMPTED' if r['prompted'] else 'NOT PROMPTED'} {r['name']} {r['attempt']} tab {r['tab']} pane "
              f"{r['pane']}" + (f" — {r['note']}" if r.get("note") else "") +
              f"\nwatch: handoffs watch {r['attempt']}")
        return 0 if r["prompted"] else 2
    if cmd == "adopt":
        if args.since and parse_ts(args.since) is None:
            raise actions.ActionError(f"--since {args.since!r}: an ISO 8601 time with its zone")
        r = actions.adopt(args.target, args.attempt, herdr, ledger, args.report, args.brief, args.since)
        print(f"ADOPTED {r['name'] or r['pane']} {r['attempt']} (the plugin will not close this tab)")
        return 0
    if cmd == "watch":
        if not args.json:
            return watch.run(args.key, args.exit_on, args.blocked, args.heartbeat, args.poll, args.timeout, herdr,
                             ledger)
        rec = {}
        rc = watch.run(args.key, args.exit_on, args.blocked, args.heartbeat, args.poll, args.timeout, herdr, ledger,
                       out=sys.stderr, record=rec)
        err = rec.pop("error", None)
        print(json.dumps(envelope(code=err["code"], message=err["message"]) if err else envelope(rec)))
        return rc
    if cmd == "status":
        if args.json:
            ag = herdr.agents()
            rws = board.rows(list(ledger.open_entries().values()), ag, lv=board.live_views(ag, paths.config()))
            # `provider_usage`: the delegate's transcript usage
            print(json.dumps({"schema": 1, "ledger": str(ledger.path), "ledger_stats": ledger.stats, "handoffs": [
                {("provider_usage" if k == "usage" else k): v for k, v in r.items() if k != "entry"} | {
                    "ack": (r["entry"] or {}).get("ack"), "report": (r["entry"] or {}).get("report"),
                    "ack_state": (r["entry"] or {}).get("ack_state")} for r in rws]}, indent=1, default=str))
        else:
            print(board.text(herdr, ledger))
        return 0
    if cmd == "reply":
        src, body = actions.reply(args.key, herdr, ledger)
        print(json.dumps({"source": src, "text": body}) if args.json else f"[{src}]\n{body}")
        return 0
    if cmd == "usage":
        tr = actions.usage(args.key, herdr, ledger)
        if args.json:
            print(json.dumps({k: v for k, v in tr.items() if k != "last_reply"}, indent=1))
        else:
            print(f"{tr.get('agent', '')} {tr.get('model') or ''} · {assess.tokens_summary(tr)} · input "
                  f"{(tr.get('input_tokens') or 0):,} · {assess.limit_summary(tr)}".strip(" ·"))
        return 0
    if cmd == "prompt":
        r = actions.prompt_pending(args.key, herdr, ledger)
        if args.json:
            print(json.dumps(envelope({"attempt": args.key, "sent": r["sent"], "reason": r.get("reason") or None})))
        else:
            print(f"PROMPTED {args.key}" if r["sent"] else f"NOT SENT {args.key}: {r['reason']}")
        return 0
    if cmd == "close":
        fin = actions.finished(herdr, ledger)
        for e in fin:
            ok, _live, why = actions.resolve_close(e, herdr)
            print(f"  {e['name']} {e['attempt']} tab {e['tab']} pane {e['pane']}: "
                  + ("matches live" if ok else f"refused: {why}"))
        if not fin:
            print("nothing to close")
        elif args.yes:
            for r in actions.close(fin, herdr, ledger):
                print(f"{r['result'].upper()} {r['attempt']}" + ("" if r["result"] == "closed" else f": {r['reason']}"))
        else:
            print("(dry run: pass --yes to close the matching ones)")
        return 0
    if cmd == "observe":
        observer.observe(args.attempt, herdr, ledger, paths.config())
        return 0
    if cmd == "import-v0":
        print(json.dumps(import_v0(ledger, args.src, dry_run=args.dry_run), indent=1))
        return 0
    if cmd == "hook":
        return hook.main()
    if cmd in ("startup", "refresh"):
        hook.refresh_all(herdr, ledger)
        if cmd == "startup":
            spin.spawn(paths.config())
        return 0
    if cmd == "spinner":
        if args.stop:
            return 0 if spin.stop() else 1
        return spin.run(herdr, ledger, ticks=args.ticks)
    if cmd == "jump":
        e = actions.jump(herdr, ledger)
        if e is None:
            herdr.notify("Nothing needs you", None, "none")
        return 0
    if cmd == "view":
        f = paths.state_dir() / "view-on"
        if f.exists():
            herdr.view_clear()
            f.unlink()
        else:
            herdr.view_set()
            f.touch()
        return 0
    if cmd == "board":
        return board.main(herdr, ledger)
    if cmd == "reply-popup":
        return board.reply_popup(herdr, ledger)
    if cmd == "close-popup":
        return board.close_popup(herdr, ledger)
    if cmd == "start-popup":
        return board.start_popup(herdr, ledger)
    if cmd == "tabbar":
        print(board.tabbar(herdr, ledger))
        return 0
    return 2
