"""handoffs: watched hand-offs between agents in Herdr (prototype).

For the parent session (Claude in your own tab):
  handoffs start --brief B.md --kind codex [--name N] [--cwd DIR] [--attempt ID] [--report R] [--dry-run] [-- ARGS]
  handoffs adopt <agent> --attempt ID [--report R] [--brief B] [--since ISO]   register a pane you prompted
  handoffs watch <attempt|name> [--exit-on done|actionable] [--blocked auto|print|skip] [--timeout S]
  handoffs status [--json]                                          the board as text, one line per hand-off
  handoffs reply <attempt|name|pane>                                exact last reply (transcript first)
  handoffs usage <attempt|name|pane> [--json]                       tokens, time, model, Codex limits
  handoffs prompt <attempt>                                         stored prompt after a startup block (once)
  handoffs close [--yes]                                            close completed tabs this plugin created
  handoffs import-v0 [--dry-run] [--from PATH]                      copy a v0 ledger into v1 (v0 left as is)
For Herdr (manifest): hook, startup, refresh, jump, view, board, reply-popup, close-popup, start-popup, tabbar;
`observe <attempt>` is the detached observer the hook starts; `spinner [--stop]` the animated icon
(config "spinner" + "agent_marks") that startup starts.
For Claude Code and Codex hooks (bin/install-agent-hooks): `agent-hook` reads one hook payload on stdin (subagents
and the current action, config "agent_tree" / "agent_action"); `statusline` is Claude's status line command
(context, rate limit, who needs you, how many work, own subagents; read-only).
"""
import argparse
import json
import os
import sys

from . import actions, assess, board, hook, live, observer, paths, spin, watch
from .herdr import Herdr, HerdrError
from .ledger import Ledger, LedgerError, import_v0, parse_ts


def main(argv=None):
    ap = argparse.ArgumentParser(prog="handoffs", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--brief", required=True)
    s.add_argument("--kind", default="codex")
    for opt in ("--name", "--cwd", "--attempt", "--report", "--prompt", "--workspace"):
        s.add_argument(opt)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("native", nargs=argparse.REMAINDER)
    a = sub.add_parser("adopt")
    a.add_argument("target")
    a.add_argument("--attempt", required=True)
    a.add_argument("--report")
    a.add_argument("--brief")
    a.add_argument("--since")
    w = sub.add_parser("watch")
    w.add_argument("key")
    w.add_argument("--exit-on", choices=("done", "actionable"), default="done")
    w.add_argument("--blocked", choices=("auto", "print", "skip"), default="auto")
    w.add_argument("--timeout", type=float)
    w.add_argument("--heartbeat", type=float)
    w.add_argument("--poll", type=float, default=10)
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    for name in ("reply", "usage", "prompt"):
        p = sub.add_parser(name)
        p.add_argument("key")
        p.add_argument("--json", action="store_true")
    c = sub.add_parser("close")
    c.add_argument("--yes", action="store_true")
    o = sub.add_parser("observe")
    o.add_argument("attempt")
    iv = sub.add_parser("import-v0")
    iv.add_argument("--dry-run", action="store_true")
    iv.add_argument("--from", dest="src")
    for name in ("hook", "startup", "refresh", "jump", "view", "board", "reply-popup", "close-popup", "start-popup",
                 "tabbar", "agent-hook", "statusline"):
        sub.add_parser(name)
    sp = sub.add_parser("spinner")
    sp.add_argument("--stop", action="store_true")
    sp.add_argument("--ticks", type=int)
    args = ap.parse_args(argv)
    if args.cmd == "agent-hook":   # inside the agent's own hook: no ledger, at most one socket report per token
        return live.main()
    if args.cmd == "statusline":   # read-only: no state directory is created
        print(board.statusline(sys.stdin.read(), pane=os.environ.get("HERDR_PANE_ID")))
        return 0

    herdr, ledger = Herdr(), Ledger()
    try:
        return dispatch(args, herdr, ledger)
    except (actions.ActionError, HerdrError, LedgerError) as e:
        print(f"handoffs {args.cmd}: {e}", file=sys.stderr)
        return 1


def dispatch(args, herdr, ledger):
    cmd = args.cmd
    if cmd == "start":
        native = args.native[1:] if args.native[:1] == ["--"] else args.native
        plan = actions.plan_start(args.brief, args.kind, args.name, args.cwd, args.attempt, args.report, args.prompt,
                                  args.workspace, native, ledger, {a.get("name") for a in herdr.agents()})
        if args.dry_run:
            print(json.dumps(plan, indent=1))
            return 0
        r = actions.start(plan, herdr, ledger)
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
        return watch.run(args.key, args.exit_on, args.blocked, args.heartbeat, args.poll, args.timeout, herdr, ledger)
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
        print(f"PROMPTED {args.key}" if r["sent"] else f"NOT SENT {args.key}: {r['reason']}")
        return 0
    if cmd == "close":
        fin = actions.finished(herdr, ledger)
        for e in fin:
            ok, got, why = actions.resolve_close(e, herdr)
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
