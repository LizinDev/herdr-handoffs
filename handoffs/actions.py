"""One-key actions and the hand-off start, shared by the CLI, the manifest actions and the board.

start   the review-round recipe in one command: new tab (--no-focus) -> agent start -> one-line prompt pointing at
        the brief -> ledger -> sidebar tokens. It sends exactly one prompt (the one the skills already send). The
        plan (syntax, attempt never reused, name not live) is re-checked under the ledger lock right before the tab
        is created, so a name typed in the popup goes through the same checks as the default one (IR-07).
prompt  the stored prompt of a hand-off recorded as startup_blocked, only after a fresh identity/status match;
        idempotent, and never after any earlier send attempt (IR-07).
adopt   register an existing agent (a resident hand-off the caller prompted itself); the plugin will never close it.
jump    focus the agent that needs the person most: needs_user > limited/no_ack/no_report > unseen completed.
close   close the tab of a completed hand-off the plugin created, only if the live (workspace, tab, root pane,
        agent name) still equals the ledger's and the tab holds no other pane; idempotent (IR-04).
reply   the exact last reply of an agent, from its transcript; the screen only as a labelled display fallback.
"""
import os
import re

from . import assess, brief, display, hook, titles, transcripts
from .herdr import HerdrError
from .ledger import ATTEMPT, Ledger, drop_prompt, keep_prompt, kept_prompt, now_iso, sha256

NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
PRIORITY = {"needs_user": 0, "startup_blocked": 0, "limited": 1, "no_ack": 1, "no_report": 1, "completed": 2}


class ActionError(RuntimeError):
    pass


def default_name(kind, attempt):
    m = re.search(r"\.(a\d+)$", attempt or "")
    stem = re.sub(r"-?\d{8}", "", (attempt or "").split(".")[0])         # HARNESS-REVIEW-20261107 -> harness-review
    stem = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:18]
    return f"{kind}-{stem}-{m.group(1) if m else 'a1'}"[:32].strip("-")


def check_plan(name, attempt, ledger, live_names):
    """The preconditions of a start, for any name (default, --name or typed in the popup)."""
    if not NAME.fullmatch(name or ""):
        raise ActionError(f"agent name {name!r} must match [a-z][a-z0-9_-]{{0,31}}")
    if name in set(live_names or ()):
        raise ActionError(f"an agent named {name!r} is live; pick another name")
    if not ATTEMPT.fullmatch(attempt or ""):
        raise ActionError(f"attempt ID {attempt!r} must match {ATTEMPT.pattern}")
    if ledger and ledger.entry(attempt):
        raise ActionError(f"attempt {attempt} is already in the ledger: attempt IDs are never reused")


def plan_start(brief_path, kind, name=None, cwd=None, attempt=None, report=None, prompt=None, workspace=None,
               native_args=(), ledger=None, live_names=()):
    """Everything `start` will do, without doing it (also the --dry-run output)."""
    try:
        info = brief.load(brief_path)
    except OSError as e:   # the native build reports the same as an action error: "<path>: <reason>"
        raise ActionError(f"{brief_path}: {e.strerror or e}") from None
    info["attempt"] = attempt or info["attempt"]
    if not info["attempt"]:
        raise ActionError(f"no attempt ID in {brief_path}: add 'Attempt ID: <ID>.a1' or pass --attempt")
    info["ack"] = f"ACK {info['attempt']}"
    info["report"] = report or info["report"]
    if kind not in ("codex", "claude", "agy"):
        raise ActionError(f"kind {kind!r}: codex, claude or agy")
    name = name or default_name(kind, info["attempt"])
    check_plan(name, info["attempt"], ledger, live_names)
    workspace = workspace or os.environ.get("HERDR_WORKSPACE_ID")
    if not workspace:
        raise ActionError("no workspace: run inside Herdr or pass --workspace")
    report_path = info["report"] and os.path.abspath(os.path.expanduser(info["report"]))
    return {"attempt": info["attempt"], "ack": info["ack"], "report": report_path, "brief": info["brief"],
            "name": name, "kind": kind, "cwd": os.path.abspath(os.path.expanduser(cwd or os.getcwd())),
            "workspace": workspace, "native_args": list(native_args),
            "prompt": prompt or brief.one_line_prompt(info)}


def replan(plan, name, ledger, herdr):
    """The popup's final name goes back through plan_start's checks, against a fresh live-name list."""
    check_plan(name, plan["attempt"], ledger, {a.get("name") for a in herdr.agents()})
    return {**plan, "name": name}


def _identity(a):
    return {"pane_id": a.get("pane_id"), "tab_id": a.get("tab_id"), "workspace_id": a.get("workspace_id"),
            "name": a.get("name")}


def start(plan, herdr, ledger=None):
    ledger = ledger or Ledger()
    if "\n" in plan["prompt"] or "\r" in plan["prompt"]:
        raise ActionError("the hand-off prompt is one line")
    with ledger.locked():   # compare-and-set: nobody took the attempt or the name since the plan was made
        check_plan(plan["name"], plan["attempt"], ledger, {a.get("name") for a in herdr.agents()})
        tab, pane = herdr.tab_create(plan["workspace"], plan["cwd"], plan["name"])
        rec = dict(kind=plan["kind"], name=plan["name"], pane_id=pane, tab_id=tab, workspace_id=plan["workspace"],
                   cwd=plan["cwd"], brief_path=plan["brief"], report_path=plan["report"], ack=plan["ack"],
                   created_tab=True, adopted=False, prompt_sha256=sha256(plan["prompt"]), created_at=now_iso(),
                   source={"kind": "action", "action": "start"})
        ledger.append("created", plan["attempt"], **rec)   # before the agent starts: a crash leaves the tab id
    out = {"attempt": plan["attempt"], "name": plan["name"], "pane": pane, "tab": tab, "prompted": False}
    r = herdr.agent_start(plan["name"], plan["kind"], pane, plan["native_args"])
    err = ((r or {}).get("error") or {}) if isinstance(r, dict) else {}
    live = herdr.lookup(pane)
    src = {"kind": "action", "action": "start", "lookup": live.state}
    if live.state == "gone":
        ledger.append("phase", plan["attempt"], phase="gone", detail=f"agent did not start: {err}"[:200], source=src)
        return {**out, "note": f"agent did not start: {err}; its tab {tab} is still open"}
    a = live.agent or {}
    ok = live.state == "live" and a.get("pane_id") == pane and a.get("name") == plan["name"] and \
        a.get("agent_status") in ("idle", "done") and "not_ready" not in str(err)
    if not ok:   # blocked at startup, or the status/identity cannot be confirmed: never prompt blind
        why = "blocked at startup (trust dialog?)" if a.get("agent_status") == "blocked" or "not_ready" in str(err) \
            else f"not confirmed ready ({live.state}, status {a.get('agent_status')!r})"
        keep_prompt(plan["attempt"], plan["prompt"])
        with ledger.locked():
            ledger.append("phase", plan["attempt"], phase="startup_blocked", detail=why,
                          source={**src, "status": a.get("agent_status")})
        e = ledger.entry(plan["attempt"])
        display.show(herdr, e)
        return {**out, "note": f"{why}: answer it in its tab, then `handoffs prompt {plan['attempt']}`"}
    _send(ledger, herdr, plan["attempt"], pane, plan["prompt"], {**src, "live": _identity(a)})
    display.show(herdr, ledger.entry(plan["attempt"]))
    return {**out, "prompted": True}


def _send(ledger, herdr, attempt, pane, text, source, attempt_recorded=False):
    """The one prompt: intent record, send, delivery record. Caller holds the checks."""
    if not attempt_recorded:
        with ledger.locked():
            ledger.append("prompt_attempt", attempt, prompt_sha256=sha256(text), source=source)
    herdr.agent_prompt(pane, text)
    with ledger.locked():
        ledger.append("prompted", attempt, prompt_sha256=sha256(text), source=source)


def prompt_pending(attempt, herdr, ledger=None):
    """Send the stored one-line prompt of a hand-off recorded as startup_blocked. Compare-and-set on the phase and
    the live identity; idempotent: an already prompted attempt returns {"sent": False} and sends nothing."""
    ledger = ledger or Ledger()
    e = ledger.entry(attempt)
    if not e:
        raise ActionError(f"unknown attempt {attempt}")
    if e.get("prompted_at"):
        return {"sent": False, "reason": f"{attempt} was already prompted at {e['prompted_at']}"}
    if e.get("prompt_attempts"):
        raise ActionError(f"{attempt}: an earlier send was attempted and its delivery is not recorded; inspect the "
                          "pane yourself (never resend)")
    if e.get("adopted") or not e.get("created_tab"):
        raise ActionError(f"{attempt} was adopted: the plugin never prompts a pane it did not start")
    if e["phase"] != "startup_blocked":
        raise ActionError(f"{attempt} is {e['phase']}, not startup_blocked: nothing to retry")
    text = kept_prompt(attempt)
    if not text or sha256(text) != e.get("prompt_sha256"):
        raise ActionError(f"{attempt}: no stored prompt matching the recorded digest; start a new attempt")
    live = herdr.lookup(e["pane"])
    if live.state != "live":
        raise ActionError(f"{attempt}: the agent is {live.state} in Herdr ({live.error}); nothing sent")
    a = live.agent
    want = {"pane_id": e["pane"], "tab_id": e["tab"], "workspace_id": e["workspace"], "name": e["name"]}
    if _identity(a) != want:
        raise ActionError(f"{attempt}: live identity {_identity(a)} differs from the ledger's {want}; nothing sent")
    if a.get("agent_status") not in ("idle", "done"):
        raise ActionError(f"{attempt}: the agent is {a.get('agent_status')!r}, not ready; answer its prompt first")
    src = {"kind": "action", "action": "prompt", "live": _identity(a)}
    with ledger.locked():
        cur = ledger.entry(attempt)
        if cur.get("prompted_at") or cur.get("prompt_attempts") or cur["phase"] != "startup_blocked":
            return {"sent": False, "reason": f"{attempt} changed while checking ({cur['phase']}); nothing sent"}
        ledger.append("prompt_attempt", attempt, prompt_sha256=sha256(text), source=src)
    _send(ledger, herdr, attempt, e["pane"], text, src, attempt_recorded=True)
    drop_prompt(attempt)
    display.show(herdr, ledger.entry(attempt))
    return {"sent": True}


def adopt(target, attempt, herdr, ledger=None, report=None, brief=None, since=None):
    """Register a live agent the caller prompted itself. `since` (ISO) is when that prompt was sent; replies before
    it never count (default: now)."""
    ledger = ledger or Ledger()
    if not ATTEMPT.fullmatch(attempt or ""):
        raise ActionError(f"attempt ID {attempt!r} must match {ATTEMPT.pattern}")
    if ledger.entry(attempt):
        raise ActionError(f"attempt {attempt} is already in the ledger")
    live = herdr.lookup(target)
    if live.state != "live":
        raise ActionError(f"no live agent {target!r} ({live.state})")
    info = live.agent
    rec = dict(kind=info.get("agent"), name=info.get("name"), pane_id=info["pane_id"], tab_id=info.get("tab_id"),
               workspace_id=info.get("workspace_id"), cwd=info.get("cwd"), brief_path=brief,
               report_path=report and os.path.abspath(os.path.expanduser(report)), ack=f"ACK {attempt}",
               created_tab=False, adopted=True, prompt_sha256=None, created_at=now_iso(),
               source={"kind": "action", "action": "adopt"})
    with ledger.locked():
        if ledger.entry(attempt):
            raise ActionError(f"attempt {attempt} is already in the ledger")
        ledger.append("created", attempt, **rec)
        ledger.append("prompted", attempt, ts=since or None, prompt_sha256=None,
                      source={"kind": "action", "action": "adopt", "note": "prompted by the caller"})
    return {"attempt": attempt, "name": rec["name"], "pane": rec["pane_id"], "created_tab": False}


def ranked(herdr, ledger=None):
    """Open hand-offs that need the person, most urgent first: [(priority, entry)]."""
    ledger = ledger or Ledger()
    live = {a["pane_id"]: a for a in herdr.agents()}
    out = []
    for e in ledger.open_entries().values():
        if e.get("pane") not in live:
            continue
        phase = "needs_user" if live[e["pane"]].get("agent_status") == "blocked" else e.get("phase")
        if phase == "completed" and live[e["pane"]].get("agent_status") != "done":
            continue   # seen already (Herdr: done = idle and not yet seen)
        if phase in PRIORITY:
            out.append((PRIORITY[phase], e))
    # Same key as Rust: a corrupt non-string phase_ts sorts as "" instead of failing the comparison.
    out.sort(key=lambda x: (x[0], x[1].get("phase_ts") if isinstance(x[1].get("phase_ts"), str) else ""))
    return out


def jump(herdr, ledger=None):
    """Focus the most urgent hand-off; with none, any blocked agent Herdr knows about. Returns what it focused."""
    r = ranked(herdr, ledger)
    if r:
        herdr.focus(r[0][1]["pane"])
        return r[0][1]
    for a in herdr.agents():
        if a.get("agent_status") == "blocked":
            herdr.focus(a["pane_id"])
            return {"pane": a["pane_id"], "name": a.get("name"), "phase": "needs_user"}
    return None


def finished(herdr=None, ledger=None):
    """Close candidates: completed hand-offs whose tab this plugin created and has not closed. Whether each may
    really be closed is decided by close(), against fresh live state."""
    ledger = ledger or Ledger()
    return [e for e in ledger.open_entries().values()
            if e.get("created_tab") and not e.get("adopted") and e.get("tab") and e.get("phase") == "completed"]


def resolve_close(e, herdr):
    """(ok, live tuple or None, reason). ok only when the live (workspace, tab, root pane, agent name) equals the
    ledger's, the hand-off is ours, and the tab holds nothing but that pane."""
    if not e.get("created_tab") or e.get("adopted"):
        return False, None, "adopted tab: never closed by the plugin"
    if e.get("phase") != "completed":
        return False, None, f"phase {e.get('phase')}, not completed"
    want = {"workspace_id": e.get("workspace"), "tab_id": e.get("tab"), "pane_id": e.get("pane"), "name": e.get("name")}
    live = herdr.lookup(e["pane"])
    if live.state != "live":
        return False, None, f"agent {live.state} in Herdr: close the tab yourself if it is yours"
    got = {k: live.agent.get(k) for k in want}
    if got != want:
        return False, got, f"live identity {got} differs from the ledger's {want}"
    tab = herdr.tab_get(e["tab"])
    if tab.state != "live":
        return False, got, f"tab {e['tab']} {tab.state} in Herdr"
    if tab.agent.get("workspace_id") not in (None, want["workspace_id"]) or tab.agent.get("pane_count") != 1:
        return False, got, f"tab {e['tab']} now holds {tab.agent.get('pane_count')} panes (repurposed)"
    return True, got, "match"


def close(entries, herdr, ledger=None):
    """Close the given hand-offs' tabs after a fresh identity match (compare-and-set). Returns
    [{"attempt", "result": closed | already_closed | refused, "reason", "live"}]; tab_close runs only on a match."""
    ledger = ledger or Ledger()
    out = []
    for given in entries:
        with ledger.locked():
            e = ledger.entry(given["attempt"])
            if e is None:
                out.append({"attempt": given["attempt"], "result": "refused", "reason": "unknown attempt"})
                continue
            if e["closed"]:
                out.append({"attempt": e["attempt"], "result": "already_closed", "reason": "closed earlier"})
                continue
            ok, got, why = resolve_close(e, herdr)
            if not ok:
                out.append({"attempt": e["attempt"], "result": "refused", "reason": why, "live": got})
                continue
            try:
                herdr.tab_close(e["tab"])
            except HerdrError as err:
                out.append({"attempt": e["attempt"], "result": "refused", "reason": f"tab close failed: {err}"})
                continue
            ledger.append("phase", e["attempt"], phase="closed", detail=f"tab {e['tab']} closed",
                          source={"kind": "action", "action": "close", "live": got})
            titles.drop(e["attempt"])
            out.append({"attempt": e["attempt"], "result": "closed", "reason": "match", "live": got})
    return out


def reply(target, herdr, ledger=None, lines=120):
    """(source, text): the transcript's last reply, else the screen (recent-unwrapped, then recent). Display only:
    a screen text is labelled as such and is never ACK evidence."""
    ledger = ledger or Ledger()
    e = ledger.find(target)
    info = herdr.agent(e["pane"] if e else target)
    if not info:
        raise ActionError(f"no live agent {target!r}")
    tr = transcripts.for_agent(assess.transcript_agent(e or {}, info), since=assess.since_of(e or {}))
    last = (tr or {}).get("last_reply")
    if last and last.get("text"):
        return f"transcript {tr['file']} ({last.get('t')})", last["text"]
    for src in ("recent-unwrapped", "recent"):
        text = herdr.read(info["pane_id"], src, lines)
        if text.strip():
            return f"screen ({src}, {lines} lines)", text
    return "screen", ""


def usage(target, herdr, ledger=None):
    ledger = ledger or Ledger()
    e = ledger.find(target)
    info = herdr.agent(e["pane"] if e else target)
    if info is None and e and e.get("usage"):
        return e["usage"]
    tr = transcripts.for_agent(assess.transcript_agent(e or {}, info), since=assess.since_of(e or {}))
    if not tr:
        raise ActionError(f"no transcript found for {target!r}")
    return tr


def refresh(herdr, ledger=None, cfg=None):
    return hook.refresh_all(herdr, ledger, cfg)


age = display.age


__all__ = [
    "ActionError",
    "adopt",
    "age",
    "assess",
    "close",
    "finished",
    "jump",
    "plan_start",
    "prompt_pending",
    "ranked",
    "refresh",
    "replan",
    "reply",
    "resolve_close",
    "start",
    "usage",
]
