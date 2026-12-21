"""The phase of one hand-off: a pure decision from the ledger entry, Herdr's live record, the transcript and the
report file (`evaluate`), plus the I/O that gathers those facts (`gather`).

Phases (ledger v1 vocabulary) and the evidence each transition needs:
    created          `handoffs start` recorded the hand-off; nothing sent yet                        action
    startup_blocked  the agent is blocked at startup (trust dialog); no prompt sent                  action + herdr
    working          the prompt was delivered (`prompted`), or Herdr reports `working`               action / herdr
    needs_user       Herdr reports `blocked`; detail = one bounded visible-screen read (data only)   herdr (+ screen)
    limited          Codex stopped on its usage limit after the prompt                               transcript
    no_ack           idle/done, settled, and no exact ACK in an agent reply after the prompt.
                     ack_state "absent" (a reply without it, or none) or "unknown" (no usable
                     transcript: the screen is never read for the ACK)                               transcript
    no_report        exact ACK seen, the report file is missing (or older than the prompt) once
                     report_grace_s has passed since the idle transition                             transcript + file
    completed        exact ACK as the first line of an agent reply timestamped after the prompt,
                     plus the report (when one is named) written after the prompt                    transcript + file
    gone             Herdr answered "not found" for the pane, or the pane runs another agent         herdr
    closed           the plugin closed the tab it created, after a fresh identity match              action

Herdr transport errors and timeouts give no transition at all ("unknown": retry later). `completed` and `closed` are
final. `gone` is recovered (back to `working`) when a refresh finds the same agent live in the same pane.

Debounce (IR-02): every window is measured from the idle/done transition recorded in the ledger (`idle_since`),
never from the hand-off's start, and the transcript must be unchanged for stable_s before it is read as final.
"""
import datetime as dt
import os
import re
from pathlib import Path

from . import transcripts
from .ledger import parse_ts

ACTIONABLE = ("startup_blocked", "needs_user", "limited", "no_ack", "no_report", "completed", "gone")
RESULTS = ("completed", "limited", "no_ack", "no_report")       # the observer's bounded terminal results
FINAL = ("completed", "closed")                                  # no transition out (except completed -> closed)
WAIT_FOR_PROMPT = ("created", "startup_blocked")                  # not prompted: no reply can count yet
REASON = re.compile(r"(Reason:|Would you like|Allow|approve|\[y/n\]|Do you want|trust)", re.IGNORECASE)


def blocked_reason(screen):
    lines = [ln.strip() for ln in (screen or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if REASON.search(ln):
            return " ".join(lines[i:i + 3])[:200]
    return lines[-1][:200] if lines else ""


def first_line(text):
    for ln in (text or "").splitlines():
        if ln.strip():
            return ln.strip()
    return ""


def exact_ack(reply, ack):
    """The brief's contract: the first line of the final reply is exactly the ACK."""
    return bool(ack) and first_line((reply or {}).get("text")) == ack


def _secs(a, b):
    return (a - b).total_seconds() if a and b else None


def report_state(path, since):
    """("none" | "ok" | "missing" | "stale", mtime ISO or None). Stale = last written before the prompt."""
    if not path:
        return "none", None
    try:
        st = Path(path).expanduser().stat()
    except OSError:
        return "missing", None
    mt = dt.datetime.fromtimestamp(st.st_mtime).astimezone()
    if since and mt < since - dt.timedelta(seconds=1):
        return "stale", mt.isoformat(timespec="milliseconds")
    return "ok", mt.isoformat(timespec="milliseconds")


def gather(entry, live, herdr, now=None):
    """The facts `evaluate` needs that cost I/O: the transcript (file, summary, mtime), the report, and for a blocked
    agent one bounded read of the visible screen. Nothing here is a Herdr mutation."""
    facts = {"transcript": None, "transcript_mtime": None, "report": ("none", None), "screen": None}
    if live is None or live.state != "live":
        return facts
    a = transcript_agent(entry, live.agent)
    prompted = parse_ts(entry.get("prompted_at"))
    f = transcripts.locate(a, since=since_of(entry))
    if f is not None:
        try:
            facts["transcript_mtime"] = dt.datetime.fromtimestamp(os.stat(f).st_mtime).astimezone()
            facts["transcript"] = transcripts.parse_for_kind(a.get("agent"), f)
        except OSError:
            pass
    facts["report"] = report_state(entry.get("report"), prompted)
    if a.get("agent_status") == "blocked":
        facts["screen"] = herdr.read(a["pane_id"], "visible", 40)
    return facts


def session_of(agent):
    """{agent, kind, value} of the session Herdr reports for a live record (Herdr 0.9.5 integrations), or None."""
    s = (agent or {}).get("agent_session")
    if not isinstance(s, dict) or not isinstance(s.get("value"), str) or not s["value"]:
        return None
    return {"agent": s.get("agent"), "kind": s.get("kind"), "value": s["value"]}


def since_of(entry):
    """The earliest start a transcript found without a session id may have: the hand-off's prompt (or creation).
    None for an adopted pane: its agent's session predates the adoption by definition (18/11: the Codex re-review,
    adopted in the pane of the first review, read "ACK unknown"); the ACK must still be a reply after the prompt."""
    if entry.get("adopted"):
        return None
    return entry.get("prompted_at") or entry.get("created_at")


def transcript_agent(entry, agent):
    """The live record for transcript lookup, completed from the ledger: the kind recorded at creation when Herdr's
    record has none (an agent restored after a server restart and not running yet), and the session bound to the
    hand-off when Herdr reports none (a failed session report). A session Herdr reports wins over the bound one."""
    a = dict(agent or {})
    if not a.get("agent") and entry.get("kind"):
        a["agent"] = entry["kind"]
    bound = entry.get("session")
    if session_of(a) is None and isinstance(bound, dict) and bound.get("value") and \
            bound.get("agent") in (None, a.get("agent")):
        a["agent_session"] = bound
    return a


def same_agent(entry, agent):
    """The live record is this hand-off's agent: same pane, and the same name when both have one."""
    if not agent or agent.get("pane_id") != entry.get("pane"):
        return False
    return not (entry.get("name") and agent.get("name") and agent["name"] != entry["name"])


def evaluate(entry, live, facts, now, cfg):
    """Decide the next phase. Returns {phase: str | None (no transition), detail, source, ack_state, pending, status}.
    `live` is a herdr.Lookup; `facts` comes from gather()."""
    cur = entry.get("phase")
    out = {"phase": None, "detail": "", "source": None, "ack_state": None, "pending": None, "status": None,
           "transcript": facts.get("transcript")}
    if entry.get("closed") or cur in FINAL:
        return {**out, "pending": "final"}
    if live is None or live.state == "unknown":
        return {**out, "pending": "herdr unknown: " + str(getattr(live, "error", "") or "")[:120]}
    herdr_src = {"kind": "herdr", "pane_id": entry.get("pane")}
    if live.state == "gone" or not same_agent(entry, live.agent):
        detail = "agent not found" if live.state == "gone" else \
            f"pane {entry.get('pane')} now runs {live.agent.get('name') or live.agent.get('agent')!r}"
        return {**out, "phase": None if cur == "gone" else "gone", "detail": detail,
                "source": {**herdr_src, "lookup": live.state}}
    a = live.agent
    status = a.get("agent_status")
    out["status"] = status
    herdr_src.update(status=status, state_seq=a.get("state_change_seq"))
    if cur == "gone":   # recovery: the same agent is live in the same pane
        return {**out, "phase": "working", "detail": f"recovered: agent live ({status})",
                "source": {**herdr_src, "recovered": True}}
    if cur in WAIT_FOR_PROMPT or not entry.get("prompted_at"):
        return {**out, "pending": "not prompted"}
    if status == "blocked":
        if cur == "needs_user":
            return out
        return {**out, "phase": "needs_user", "detail": blocked_reason(facts.get("screen")),
                "source": {**herdr_src, "screen": "visible, 40 lines"}}
    if status == "working":
        return out if cur == "working" else {**out, "phase": "working", "detail": "", "source": herdr_src}
    if status not in ("idle", "done"):
        return {**out, "pending": f"status {status!r}"}

    idle_since = parse_ts(entry.get("idle_since")) or now
    idle_since = max(idle_since, parse_ts(entry.get("prompted_at")) or idle_since)
    idle_for = _secs(now, idle_since) or 0
    if idle_for < cfg.get("settle_s", 20):
        return {**out, "pending": "settling"}
    tmt = facts.get("transcript_mtime")
    if tmt is not None and (_secs(now, tmt) or 0) < cfg.get("stable_s", 3):
        return {**out, "pending": "transcript changing"}

    tr = facts.get("transcript")
    prompted = parse_ts(entry.get("prompted_at"))
    ack = entry.get("ack") or ""
    reply = (tr or {}).get("last_reply") or None
    reply_t = parse_ts((reply or {}).get("t"))
    fresh = bool(reply and reply_t and prompted and reply_t > prompted)
    tr_src = {"kind": "transcript", "file": (tr or {}).get("file"), "parser": transcripts.PARSER,
              "reply_ts": (reply or {}).get("t") if fresh else None, "idle_since": entry.get("idle_since")}

    def go(phase, detail, source, ack_state=None):
        if phase == cur and ack_state == entry.get("ack_state"):   # one record per episode
            return out
        return {**out, "phase": phase, "detail": detail[:200], "source": source, "ack_state": ack_state}

    ack_ok = fresh and exact_ack(reply, ack)
    if tr and not ack_ok:
        err = tr.get("error") or {}
        err_t = parse_ts(err.get("t"))
        if err.get("kind") == "usage_limit_exceeded" and err_t and prompted and err_t <= prompted:
            tr = {**tr, "error": None}   # a limit hit before this prompt belongs to an earlier task
        hit = transcripts.limit_hit(tr, now.timestamp())
        if hit:
            try:
                when = dt.datetime.fromtimestamp(hit[1]).strftime("%H:%M") if hit[1] else "?"
            except (OverflowError, OSError, ValueError, TypeError):
                when = "?"
            return go("limited", f"{hit[0]} limit, resets {when}", {**tr_src, "resets_at": hit[1]})
    if tr is None:
        return go("no_ack", "ACK unknown: no readable transcript (the screen is never ACK evidence)",
                  {**tr_src, "kind": "transcript_missing"}, "unknown")
    if not ack_ok:
        if not fresh:
            return go("no_ack", "no agent reply after the prompt", tr_src, "absent")
        return go("no_ack", f"reply without {ack}: {first_line(reply.get('text'))[:120]}", tr_src, "absent")
    rstate, rmtime = facts.get("report") or ("none", None)
    if rstate in ("none", "ok"):
        return go("completed", ack, {**tr_src, "kind": "transcript+file", "report": entry.get("report"),
                                     "report_mtime": rmtime})
    if idle_for < cfg.get("report_grace_s", 120):
        return {**out, "pending": "waiting for the report"}
    what = "older than the prompt" if rstate == "stale" else "missing"
    return go("no_report", f"report {what}: {entry.get('report')}",
              {**tr_src, "kind": "transcript+file", "report": entry.get("report"), "report_state": rstate})


def tokens_summary(tr):
    """`41.2k out · 23 min · peak 162k` (Claude) / `49.4k out · 21 min` (Codex)."""
    if not tr:
        return ""
    parts = [f"{(tr.get('output_tokens') or 0) / 1000:.1f}k out", f"{(tr.get('wall_s') or 0) / 60:.0f} min"]
    if tr.get("peak_context"):
        parts.append(f"peak {tr['peak_context'] / 1000:.0f}k")
    return " · ".join(parts)


def limit_summary(tr):
    lim = (tr or {}).get("limit") or {}
    return " · ".join(f"{w} {v.get('used_percent'):.0f}%" for w, v in lim.items()
                      if isinstance(v.get("used_percent"), (int, float)))
