"""The agent board: a text table (rows/compose/render, pure and tested) and the curses popup around it.

Board v2 (research 2026-11-16 §4.3): three sections — ATTENTION (needs-you, blocked, limited), WORKING, READY /
FINISHED — in the canonical display vocabulary of display.canonical(); the selected row expands into one detail line
(attempt, ledger phase, live status, evidence age, pane/tab, usage). Rows: every hand-off in the ledger that is still
open, then every other live agent ("—" attempt), so the board is also a plain agent list. The phase comes from the
ledger (the hook and the observer keep it current); the live status from one `agent list` per refresh (2 s).
Transcripts are read only on demand (r, u, R), so a refresh costs one Herdr call. Ledger lines that could not be read
are counted on the header line, never hidden. Glyphs: config "glyphs" = "ascii" (default) | "nerd" | "geo" | a map (display.glyph).
"""
import datetime as dt
import importlib
import json
import math
import os

from . import assess, display, live, paths
from .herdr import Herdr, HerdrError
from .ledger import FILENAME, Ledger


class _Lazy:
    """A module imported on first use: the status line and the tab bar need none of the popup's modules (curses,
    the actions), and importing them made the Python fallback miss its 50 ms target."""

    def __init__(self, name):
        self._name, self._mod = name, None

    def __getattr__(self, attr):
        if self._mod is None:
            self._mod = importlib.import_module(self._name)
        return getattr(self._mod, attr)


curses = _Lazy("curses")
subprocess = _Lazy("subprocess")
actions = _Lazy("handoffs.actions")

ORDER = {"needs_user": 0, "startup_blocked": 0, "limited": 1, "no_ack": 1, "no_report": 1, "completed": 2,
         "working": 3, "created": 3}
KEYS = "[enter] go to tab  [r] last reply  [u] usage  [c] close finished  [v] agent view  [R] recheck  [q] quit"
DEFAULT_BRIEFS = "~/handoffs"
LIVE = ("needs_user", "startup_blocked", "limited", "no_ack", "no_report")


def rows(entries, agents, now=None, lv=None):
    """`lv`: {pane: live.view(...)} (subagents and current action from the agents' hooks), when enabled."""
    lv = lv or {}
    live = {a["pane_id"]: a for a in agents}
    out, seen = [], set()
    for e in entries:
        a = live.get(e.get("pane"))
        st = (a or {}).get("agent_status") or "not listed"
        phase = e.get("phase")   # the ledger's phase: the board never invents one from a missing list row
        if st == "blocked" and phase not in ("completed", "closed"):
            phase = "needs_user"
        detail = "ACK unknown (no transcript)" if phase == "no_ack" and e.get("ack_state") == "unknown" else \
            (e.get("detail") or "")
        state, reason = display.canonical(e.get("phase"), st, e.get("ack_state"), display.live_flag(a))
        out.append({"pane": e.get("pane"), "tab": e.get("tab"), "name": e.get("name") or "?", "kind": e.get("kind"),
                    "attempt": e["attempt"], "phase": phase, "status": st, "detail": detail,
                    "age": display.age(e.get("phase_ts"), now), "usage": e.get("usage"), "state": state,
                    "reason": reason, "section": display.SECTION[state], "session": _session(a, e), "entry": e,
                    "action": (lv.get(e.get("pane")) or {}).get("action"),
                    "children": (lv.get(e.get("pane")) or {}).get("children") or []})
        seen.add(e.get("pane"))
    for p, a in live.items():
        if p not in seen:
            state, reason = display.canonical(None, a.get("agent_status"), flag=display.live_flag(a))
            out.append({"pane": p, "tab": a.get("tab_id"), "name": a.get("name") or a.get("terminal_title_stripped")
                        or p, "titled": not a.get("name") and bool(a.get("terminal_title_stripped")),
                        "kind": a.get("agent"), "attempt": "—", "phase": (a.get("agent_status") or "").upper(),
                        "status": a.get("agent_status"), "detail": "", "age": "", "usage": None, "state": state,
                        "reason": reason, "section": display.SECTION[state], "session": _session(a, None),
                        "entry": None, "action": (lv.get(p) or {}).get("action"),
                        "children": (lv.get(p) or {}).get("children") or []})
    out.sort(key=lambda r: (r["section"], r["entry"] is None, ORDER.get(r["phase"], 4)))
    return out


def live_views(agents, cfg, now=None):
    """{pane: live.view} for the listed agents that have a live file (config agent_tree / agent_action)."""
    if not live.enabled(cfg):
        return {}
    t = int(now if now is not None else dt.datetime.now().timestamp())
    out = {}
    for a in agents:
        st = live.load(a["pane_id"]) if a.get("pane_id") else None
        if st is not None:
            out[a["pane_id"]] = live.mask(live.view(st, t, cfg), cfg)
    return out


CHILD_STATE = {"running": "working", "unknown": "unknown", "done": "done"}


def _child_line(c, glyphs):
    """A subagent under its agent's row: its type, state, age since start, and its current action word."""
    s = c["age"]
    age = f"{s / 60:.0f}m" if s < 5400 else f"{s / 3600:.1f}h"
    state = CHILD_STATE.get(c["state"], "unknown")
    name = f"└ {display.glyph(state, glyphs)} {c['type'] or 'subagent'}"
    st_text = "stale" if c["state"] == "unknown" else state
    return f"{'':2}{name[:18]:18} {'sub':6} {'':22} {st_text[:9]:9} {age:>5}  {c.get('action') or ''}".rstrip()


def _session(agent, entry):
    """The first 8 characters of the agent session: Herdr's live one, else the one the ledger bound; "" when none."""
    s = assess.session_of(agent) or (entry or {}).get("session") or {}
    return str(s.get("value") or "")[:8]


def _detail(r):
    """DETAIL column: the fixed reason, then the ledger detail (or the usage of a completed hand-off)."""
    u = r["usage"] or {}
    detail = f"{(u.get('output_tokens') or 0) / 1000:.1f}k out · {(u.get('wall_s') or 0) / 60:.0f} min" \
        if r["phase"] == "completed" and u else r["detail"]
    if not detail and r.get("action") and r["state"] == "working":
        detail = r["action"]
    low, reason = detail.lower(), r["reason"].lower()
    if low == reason or (reason and low.startswith(reason + " ")):
        return detail
    return " · ".join(p for p in (r["reason"], detail) if p)


def _expanded(r, now=None):
    """The selected row's detail line: the facts behind the state, with their age (stale evidence is visible)."""
    e = r["entry"] or {}
    parts = [f"attempt {r['attempt']}" if e else f"pane {r['pane']}"]
    if e:
        parts.append(f"phase {e.get('phase')}" + (f" since {r['age']}" if r["age"] else ""))
    parts.append(f"herdr {r['status']}")
    if r.get("session"):
        parts.append(f"session {r['session']}")
    if e.get("ack_state"):
        parts.append(f"ACK {e['ack_state']}")
    if e.get("report"):
        parts.append(f"report {os.path.basename(str(e['report']))}")
    if e:
        parts.append(f"pane {r['pane']} tab {r['tab']}")
    u = r["usage"] or {}
    if u:
        parts.append(f"{(u.get('output_tokens') or 0) / 1000:.1f}k out · {(u.get('wall_s') or 0) / 60:.0f} min")
    return "    " + " · ".join(p for p in parts if p)


def compose(rws, width=110, ledger_stats=None, glyphs="ascii", selected=None, now=None):
    """[(line, row_index | None)]: the header, then each non-empty section with its title; `selected` expands."""
    w = max(width, 60)
    st = ledger_stats or {}
    bad = st.get("corrupt", 0) + st.get("unsupported", 0)
    need = sum(1 for r in rws if r["section"] == 0)
    title = f"Agents · {len(rws)} · {need} need you" + (f"  (ledger: {bad} unreadable lines ignored)" if bad else "")
    clock = (now or dt.datetime.now()).strftime("%H:%M:%S  %d/%m")
    top = title + " " * (w - len(title) - len(clock)) + clock if len(title) + len(clock) < w else title[:w]
    out = [(top, None)]
    head = f"{'':2}{'AGENT':18} {'KIND':6} {'ATTEMPT':22} {'STATE':9} {'AGE':>5}  DETAIL"
    for sec, name in enumerate(display.SECTION_TITLE):
        idx = [i for i, r in enumerate(rws) if r["section"] == sec]
        if not idx:
            continue
        out.append(("", None))
        out.append((f"{name} ({len(idx)})", None))
        out.append((head[:w], None))
        for i in idx:
            r = rws[i]
            st_text = r["state"].replace("-", " ")
            line = (f"{display.glyph(r['state'], glyphs):2}{str(r['name'])[:18]:18} {str(r['kind'] or '')[:6]:6} "
                    f"{str(r['attempt'])[:22]:22} {st_text[:9]:9} {r['age']:>5}  {_detail(r)}")
            out.append((line[:w], i))
            if selected == i:
                out.append((_expanded(r, now)[:w], i))
            for c in r.get("children") or ():
                out.append((_child_line(c, glyphs)[:w], i))
    if not rws:
        out.append(("  (no agents)", None))
    return [(display.plain_text(ln), idx) for ln, idx in out]


def render(rws, width=110, ledger_stats=None, glyphs="ascii", selected=None, now=None):
    return [ln for ln, _ in compose(rws, width, ledger_stats, glyphs, selected, now)]


def selection(rws, selected=0, selected_pane=None):
    """Keep the selected pane stable while section sorting or a transient Herdr failure changes the rendered lines."""
    if not rws:
        return 0, selected_pane
    if selected_pane is not None:
        for i, r in enumerate(rws):
            if r.get("pane") == selected_pane:
                return i, selected_pane
    selected = max(0, min(selected, len(rws) - 1))
    return selected, rws[selected].get("pane")


def text(herdr=None, ledger=None, cfg=None, width=110):
    """Non-interactive board (for `handoffs board --print`, the tab bar and agents): plain lines."""
    herdr, ledger, cfg = herdr or Herdr(), ledger or Ledger(), cfg or paths.config()
    ag = herdr.agents()
    rws = rows(list(ledger.open_entries().values()), ag, lv=live_views(ag, cfg))
    return "\n".join(render(rws, width, ledger.stats, cfg.get("glyphs", "ascii")))


def tabbar(herdr=None, ledger=None, cfg=None):
    """One line for [ui] tab_bar_right = [{ type = "command", command = "... tabbar", interval_seconds = 5 }]."""
    herdr, ledger, cfg = herdr or Herdr(), ledger or Ledger(), cfg or paths.config()
    gl = cfg.get("glyphs", "ascii")
    rws = [r for r in rows(list(ledger.open_entries().values()), herdr.agents()) if r["entry"]]
    need = [r for r in rws if r["phase"] in LIVE]
    work = [r for r in rws if r["phase"] in ("working", "created")]
    parts = []
    if need:
        n = need[0]
        parts.append(f"{display.glyph(n['state'], gl)} {n['name']} {n['state'].replace('-', ' ')}"
                     + (f" +{len(need) - 1}" if len(need) > 1 else ""))
    if work:
        parts.append(f"{display.glyph('working', gl)} {len(work)}")
    return " · ".join(parts)


def _pct(v):
    """A percentage from Claude's status line input as a whole number (half up), or None."""
    if not isinstance(v, (int, float)) or isinstance(v, bool) or math.isnan(v) or v < 0 or v > 1000:
        return None
    return int(v + 0.5)


def status_line(payload, rws, self_pane=None, glyphs="ascii", sub=None):
    """One line for Claude Code's status line (PLG-6). Pure. From Claude's own input: context used and the 5-hour
    window (the 7-day one from 50 %); from Herdr: the first agent that needs you (and how many more), how many work,
    this pane's own subagents. Never transcript or prompt text; names are capped."""
    p = payload if isinstance(payload, dict) else {}
    parts = []
    cw = p.get("context_window")
    u = _pct(cw.get("used_percentage")) if isinstance(cw, dict) else None
    if u is not None:
        parts.append(f"ctx {u}%")
    rl = p.get("rate_limits")
    for key, lab, floor in (("five_hour", "5h", 0), ("seven_day", "7d", 50)):
        w = rl.get(key) if isinstance(rl, dict) else None
        v = _pct(w.get("used_percentage")) if isinstance(w, dict) else None
        if v is not None and v >= floor:
            parts.append(f"{lab} {v}%")
    others = [r for r in rws if r.get("pane") != self_pane]
    need = [r for r in others if r["section"] == 0]
    work = sum(1 for r in others if r["state"] in ("working", "starting"))
    if need:
        n = need[0]
        # a name the agent was given; never a terminal title (it can carry a document or task name into another
        # agent's footer): an untitled, unnamed agent shows as its kind and pane
        who = f"{n['kind'] or 'agent'} {n['pane']}" if n.get("titled") else n["name"]
        parts.append(f"{display.glyph(n['state'], glyphs)} {display.clean(who, 24)} "
                     f"{n['state'].replace('-', ' ')}" + (f" +{len(need) - 1}" if len(need) > 1 else ""))
    if work:
        parts.append(f"{display.glyph('working', glyphs)} {work}")
    if sub:
        parts.append(sub)
    return " · ".join(parts)


def statusline(text, herdr=None, ledger=None, cfg=None, pane=None):
    """`handoffs statusline`: Claude's status line input on stdin, one line out. Read-only: one agent list over the
    socket (1 s), one ledger read, this pane's live file; with Herdr unreachable the fleet part is left out."""
    herdr, cfg = herdr or Herdr(), cfg or paths.config()
    ledger = ledger or Ledger(paths.state_path() / FILENAME)   # a reader creates nothing
    try:
        payload = json.loads((text or "")[:262144] or "{}")
    except ValueError:
        payload = {}
    try:
        agents = herdr.agents_socket(timeout=1)
    except (HerdrError, OSError, ValueError):
        agents = None
    rws = rows(list(ledger.open_entries().values()), agents) if agents is not None else []
    sub = None
    if pane and cfg.get("agent_tree"):
        st = live.load(pane)
        if st is not None:
            sub = live.tokens(live.view(st, int(dt.datetime.now().timestamp()), cfg), cfg)["ho_sub"]
    return status_line(payload, rws, pane, cfg.get("glyphs", "ascii"), sub)


def pager(stdscr, title, body):
    curses.def_prog_mode()
    curses.endwin()
    try:
        subprocess.run(["less", "-R", "-+F", "-P", title.replace("?", "\\?").replace(":", "\\:") + " (q to return)"],
                       input=body, text=True)
    except OSError:
        print(title + "\n\n" + body + "\n\n[enter]")
        input()
    curses.reset_prog_mode()
    stdscr.refresh()


def confirm(stdscr, question):
    h, w = stdscr.getmaxyx()
    stdscr.addstr(h - 1, 0, (question + " [y/N] ")[: w - 1], curses.A_BOLD)
    stdscr.clrtoeol()
    return stdscr.getch() in (ord("y"), ord("Y"))


def ui(stdscr, herdr, ledger, cfg):
    curses.curs_set(0)
    curses.use_default_colors()
    stdscr.timeout(2000)
    sel, selected_pane, msg, view_on = 0, None, "", False
    gl = cfg.get("glyphs", "ascii")
    while True:
        try:
            ag = herdr.agents()
            rws = rows(list(ledger.open_entries().values()), ag, lv=live_views(ag, cfg))
        except HerdrError as e:
            rws, msg = [], f"herdr: {e}"
        h, w = stdscr.getmaxyx()
        sel, selected_pane = selection(rws, sel, selected_pane)
        lines = compose(rws, w - 1, ledger.stats, gl, sel if rws else None)
        stdscr.erase()
        for i, (ln, ri) in enumerate(lines[: h - 2]):
            attr = curses.A_BOLD if ri is None and ln and not ln.startswith(" ") else 0
            if ri is not None and ri == sel:
                attr |= curses.A_REVERSE if not ln.startswith("    ") else curses.A_DIM
            if ri is not None and rws[ri]["section"] == 0:
                attr |= curses.A_BOLD
            stdscr.addstr(i, 0, ln[: w - 1], attr)
        stdscr.addstr(h - 2, 0, (msg or KEYS)[: w - 1], curses.A_DIM)
        stdscr.refresh()
        k = stdscr.getch()
        msg = ""
        cur = rws[sel] if rws else None
        if k in (ord("q"), 27):
            return 0
        if k in (curses.KEY_DOWN, ord("j")):
            if rws:
                sel, selected_pane = selection(rws, sel + 1)
        elif k in (curses.KEY_UP, ord("k")):
            if rws:
                sel, selected_pane = selection(rws, sel - 1)
        elif k in (10, 13, curses.KEY_ENTER) and cur:
            herdr.focus(cur["pane"]) if cur["status"] != "not listed" else None
            return 0   # the popup closes; Herdr shows the focused tab
        elif k == ord("r") and cur:
            try:
                src, body = actions.reply(cur["pane"], herdr, ledger)
                pager(stdscr, f"{cur['name']} last reply · {src}", body)
            except (actions.ActionError, HerdrError) as e:
                msg = str(e)
        elif k == ord("u") and cur:
            try:
                tr = actions.usage(cur["entry"]["attempt"] if cur["entry"] else cur["pane"], herdr, ledger)
                msg = f"{cur['name']}: {assess.tokens_summary(tr)} · {tr.get('model') or ''} {assess.limit_summary(tr)}"
            except (actions.ActionError, HerdrError) as e:
                msg = str(e)
        elif k == ord("c"):
            ok = [e for e in actions.finished(herdr, ledger) if actions.resolve_close(e, herdr)[0]]
            if not ok:
                msg = "nothing to close (only completed tabs this plugin created whose live identity still matches)"
            elif confirm(stdscr, "Close " + ", ".join(f"{e['name']} (tab {e['tab']}, pane {e['pane']})" for e in ok)
                         + "?"):
                msg = "; ".join(f"{r['attempt']} {r['result']}" for r in actions.close(ok, herdr, ledger))
        elif k == ord("v"):
            try:
                herdr.view_clear() if view_on else herdr.view_set()
                view_on, msg = not view_on, "agent panel: " + ("hand-offs view" if not view_on else "your default")
            except (HerdrError, OSError) as e:
                msg = f"agent view: {e}"
        elif k == ord("R"):
            actions.refresh(herdr, ledger, cfg)
            msg = "rechecked"


def reply_popup(herdr, ledger):
    """`reply` pane: the focused agent's last reply (or the newest finished hand-off's) in less."""
    import json
    ctx = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    target = ctx.get("focused_pane_id") if ctx.get("focused_pane_agent") else None
    if not target:
        done = [e for e in ledger.open_entries().values() if e.get("phase") in ("completed", "no_ack", "limited")]
        target = done[-1]["pane"] if done else None
    if not target:
        print("No agent focused and no finished hand-off.")
        input("[enter]")
        return 1
    src, body = actions.reply(target, herdr, ledger)
    subprocess.run(["less", "-R", "-+F"], input=f"{src}\n\n{body}\n", text=True)
    return 0


def close_popup(herdr, ledger, ask=input, say=print):
    """Lists every candidate with its resolved live tuple; only matching ones are offered, after one 'y'."""
    fin = actions.finished(herdr, ledger)
    ok = []
    for e in fin:
        good, _live, why = actions.resolve_close(e, herdr)
        say(f"  {e['name']:24} {e['attempt']:34} tab {e['tab']} pane {e['pane']}: "
            + ("will close" if good else f"refused: {why}"))
        if good:
            ok.append(e)
    if not ok:
        say("Nothing to close (only completed tabs this plugin created, with a matching live identity).")
        ask("[enter]")
        return 0
    if ask("\nClose these tabs? [y/N] ").strip().lower() == "y":
        say("; ".join(f"{r['attempt']} {r['result']}" + (f" ({r['reason']})" if r["result"] != "closed" else "")
                      for r in actions.close(ok, herdr, ledger)))
        ask("[enter]")
    return 0


def start_popup(herdr, ledger, ask=input, say=print, candidates=None):
    """`start` pane: pick a brief, the kind and a name, confirm, start. Nothing happens before the final 'y', and the
    final name goes through the same checks as the default one (plan_start/replan, then start() under the lock)."""
    import glob
    ctx = __import__("json").loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    if candidates is None:
        root = glob.escape(os.path.expanduser(paths.config().get("briefs_dir") or DEFAULT_BRIEFS))
        candidates = sorted(glob.glob(root + "/*/**/*BRIEF*.md", recursive=True)
                            + glob.glob(root + "/*/*PROMPT*.md"),
                            key=os.path.getmtime)[-9:][::-1]
    for i, c in enumerate(candidates, 1):
        say(f"  {i}. {c}")
    ans = ask("\nBrief (number or path): ").strip()
    path = candidates[int(ans) - 1] if ans.isdigit() and 0 < int(ans) <= len(candidates) else ans
    kind = ask("Kind [codex/claude/agy] (codex): ").strip() or "codex"
    cwd = ask(f"Directory ({ctx.get('focused_pane_cwd') or os.getcwd()}): ").strip() or ctx.get("focused_pane_cwd")
    try:
        plan = actions.plan_start(path, kind, cwd=cwd, workspace=ctx.get("workspace_id"), ledger=ledger,
                                  live_names={a.get("name") for a in herdr.agents()})
        name = ask(f"Agent name ({plan['name']}): ").strip() or plan["name"]
        plan = actions.replan(plan, name, ledger, herdr)
    except (actions.ActionError, OSError, HerdrError) as e:
        ask(f"\n{e}\n[enter]")
        return 1
    say(f"\n  attempt {plan['attempt']}\n  ack     {plan['ack']}\n  report  {plan['report']}\n  tab     "
        f"{plan['name']} in {plan['cwd']}\n  prompt  {plan['prompt']}")
    if ask("\nStart it? [y/N] ").strip().lower() != "y":
        return 0
    try:
        r = actions.start(plan, herdr, ledger)
    except (actions.ActionError, HerdrError) as e:
        ask(f"\n{e}\n[enter]")
        return 1
    ask(f"\n{'prompted' if r['prompted'] else r.get('note')} · tab {r['tab']}\n[enter]")
    return 0


def main(herdr=None, ledger=None, cfg=None):
    herdr, ledger, cfg = herdr or Herdr(), ledger or Ledger(), cfg or paths.config()
    os.environ.setdefault("ESCDELAY", "25")
    return curses.wrapper(ui, herdr, ledger, cfg)


__all__ = ["close_popup", "compose", "main", "render", "reply_popup", "rows", "start_popup", "tabbar", "text"]
