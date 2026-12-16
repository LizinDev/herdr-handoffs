"""Presentation only: pane metadata tokens, state labels and notifications for a phase transition.

Tokens (PLAN §3 "Display metadata"; render them by adding `$ho_summary` etc. to [ui.sidebar.agents] rows):
    ho_v        "1"
    ho_attempt  the attempt ID (the plugin's agent view filters on it)
    ho_phase    the ledger phase (completed, no_ack, ...)
    ho_summary  "HARNESS-REVIEW-20261107.a14 · ACK ✓"   attempt + a fixed label; never reply/prompt/screen text
    ho_usage    "41.2k out · 23 min · peak 162k"
    ho_limit    "5h 53% · 7d 69%" (Codex)
    ho_state    the canonical display state (PLG-2, 16/11): starting working needs-you blocked limited ready done
                failed unknown — a pure adapter over the ledger phase + Herdr's live status, never a new phase
    ho_reason   a fixed-vocabulary reason for that state ("no ACK", "usage limit", "prompt", ...)
    ho_icon     one glyph for the state (config "glyphs": "ascii" by default, "nerd" for Nerd Font, "geo" for
                plain Unicode shapes, or a {state: glyph} map over a "base" set). With config "agent_marks" the
                hook also publishes it for agents the ledger does not track, from Herdr's live status, so a sidebar
                row can show it in place of Herdr's state_icon
    ho_lead     ho_icon and the agent's name (or kind) as one token ("● claude"), for the first sidebar row
Every value is capped and stripped of control characters. Raw prompt, reply or screen text never enters metadata;
notifications may carry a short, sanitised detail. One notification per (attempt, phase, episode): only the process
that appended the transition notifies.
"""
import datetime as dt
import re

from . import assess
from .herdr import HerdrError

LABEL = {"completed": "ACK ✓", "no_ack": "no ACK", "limited": "limit", "no_report": "no report",
         "needs_user": "needs you", "startup_blocked": "needs you (startup)", "gone": "gone", "working": "working",
         "created": "starting", "closed": "closed"}
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]+")

# Canonical display vocabulary (research 2026-11-16 §3): one state model for the sidebar, the board and the tab bar.
# The ledger phases stay the source of truth; this is a view. `needs-you` = the person can act now; `blocked` = a
# contract failed (no ACK/report); `limited` = usage window exhausted; `ready` = idle, nothing owed.
STATES = ("starting", "working", "needs-you", "blocked", "limited", "ready", "done", "failed", "unknown")
PHASE_STATE = {"created": ("starting", "not prompted"), "startup_blocked": ("needs-you", "startup"),
               "working": ("working", ""), "needs_user": ("needs-you", "prompt"), "limited": ("limited", "usage limit"),
               "no_ack": ("blocked", "no ACK"), "no_report": ("blocked", "no report"), "completed": ("done", "ACK ✓"),
               "gone": ("failed", "gone"), "closed": ("done", "closed")}
LIVE_STATE = {"working": ("working", ""), "blocked": ("needs-you", "prompt"), "idle": ("ready", ""),
              "done": ("done", "turn done"), "unknown": ("unknown", "")}   # Herdr's done = a turn not seen yet
FLAG_STATE = {"launching": ("starting", "launching"), "startup": ("needs-you", "startup"),
              "not running": ("unknown", "not running")}
GLYPHS = {"ascii": {"starting": "~", "working": "*", "needs-you": "?", "blocked": "!", "limited": "%", "ready": ".",
                    "done": "+", "failed": "x", "unknown": "-"},
          "nerd": {"starting": "\uf017", "working": "\uf110", "needs-you": "\uf059", "blocked": "\uf06a",
                   "limited": "\uf04c", "ready": "\uf111", "done": "\uf00c", "failed": "\uf00d", "unknown": "\uf128"},
          # plain Unicode geometric shapes, all in JetBrains Mono (checked with fc-list 17/11), one cell each
          "geo": {"starting": "\u25cc", "working": "\u25cf", "needs-you": "\u25c6", "blocked": "\u25a0",
                  "limited": "\u25c7", "ready": "\u25cb", "done": "\u2713", "failed": "\u2715",
                  "unknown": "\u00b7"}}
SECTION = {"needs-you": 0, "blocked": 0, "limited": 0, "working": 1, "starting": 1, "done": 2, "failed": 2,
           "ready": 2, "unknown": 2}
SECTION_TITLE = ("ATTENTION", "WORKING", "READY / FINISHED")


def live_flag(agent):
    """Herdr's lifecycle beyond agent_status, from a live record: "startup" (launch pending and blocked: a trust or
    update dialog), "launching" (launch pending), "not running" (Herdr keeps the record with no agent kind and an
    unknown status: an agent restored after a server restart that did not resume, or not yet); else None."""
    if not agent:
        return None
    st = agent.get("agent_status")
    if agent.get("launch_pending"):
        return "startup" if st == "blocked" else "launching"
    if not agent.get("agent") and st in (None, "unknown"):
        return "not running"
    return None


def canonical(phase, live_status=None, ack_state=None, flag=None):
    """(state, reason) for a ledger phase (None for an agent the ledger does not track), Herdr's live status and the
    live record's lifecycle flag (live_flag). Pure; the vocabulary is fixed, so a reason is never prompt, reply or
    screen text. An agent that is not running is unknown whatever a non-final phase says; Herdr's `blocked` wins over
    any non-final phase (the board and `jump` already treat it as needs_user); otherwise the phase decides."""
    if phase is None:
        return FLAG_STATE.get(flag) or LIVE_STATE.get(live_status or "", ("unknown", ""))
    if flag == "not running" and phase not in ("completed", "closed", "gone"):
        return FLAG_STATE[flag]
    if live_status == "blocked" and phase not in ("completed", "closed"):
        return "needs-you", "startup" if flag == "startup" else "prompt"
    state, reason = PHASE_STATE.get(phase, ("unknown", ""))
    if phase == "no_ack" and ack_state == "unknown":
        reason = "ACK unknown"
    return state, reason


def glyph(state, glyphs="ascii"):
    """One glyph for a canonical state. `glyphs` is a set name ("ascii", "nerd", "geo") or a map {state: glyph,
    "base": set name}: a mapped glyph is its first character after removing control characters; states the map
    leaves out come from the base set (default "ascii")."""
    if isinstance(glyphs, dict):
        v = clean(glyphs.get(state), 1) if isinstance(glyphs.get(state), str) else ""
        if v:
            return v
        glyphs = glyphs.get("base")
    if not isinstance(glyphs, str):
        glyphs = "ascii"
    return GLYPHS.get(glyphs, GLYPHS["ascii"]).get(state, GLYPHS["ascii"]["unknown"])


def lead(icon, name):
    """$ho_lead: the icon and the agent's name in one token, so a sidebar row shows "● claude" (Herdr puts " · "
    between tokens and only its own state_icon gets a plain space)."""
    return clean(f"{icon} {clean(name, 40)}".strip(), 48)


def mark(herdr, pane, agent, glyphs="ascii", status=None, kind=None):
    """Publish $ho_icon and $ho_lead for an agent the ledger does not track (config agent_marks): the canonical state
    of Herdr's status (the live record's, else `status` from the event), with the lifecycle flag of the record."""
    a = agent or {}
    st = a.get("agent_status") or status
    state, _ = canonical(None, st, flag=live_flag(agent) if agent else None)
    icon = glyph(state, glyphs)
    try:
        herdr.report_metadata(pane, {"ho_icon": icon, "ho_lead": lead(icon, a.get("name") or a.get("agent") or kind)})
    except HerdrError:
        pass
    return state


def _in(table, o):
    lo, hi = 0, len(table)
    while lo < hi:
        mid = (lo + hi) // 2
        a, b = table[mid]
        if o < a:
            hi = mid
        elif o > b:
            lo = mid + 1
        else:
            return True
    return False


def cells(ch):
    """Terminal cells of one character: 0, 1 or 2, from the generated tables in widths.py (glibc wcwidth; the same
    tables are rust/src/widths.rs, so both builds cut a title identically: review 18/11, L04)."""
    from . import widths
    o = ord(ch)
    return 0 if _in(widths.ZERO, o) else 2 if _in(widths.WIDE, o) else 1


def cut_cells(text, cap):
    """The longest prefix of `text` that fits `cap` terminal cells, trailing spaces removed."""
    out, used = [], 0
    for ch in text:
        w = cells(ch)
        if used + w > cap:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip()


def age(iso, now=None):
    """"12m" or "3.4h" since an ISO time; "" when it cannot be read (actions.age is this function)."""
    try:
        t = dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    s = ((now or dt.datetime.now().astimezone()) - t).total_seconds()
    return f"{s / 60:.0f}m" if s < 5400 else f"{s / 3600:.1f}h"


def plain_text(text):
    return _CTRL.sub(" ", str(text or ""))


def clean(text, cap=80):
    return plain_text(text).strip()[:cap]


def label(entry):
    if entry.get("phase") == "no_ack" and entry.get("ack_state") == "unknown":
        return "ACK unknown"
    return LABEL.get(entry.get("phase"), entry.get("phase") or "")


def tokens_for(entry, tr=None, glyphs="ascii"):
    state, reason = canonical(entry.get("phase"), entry.get("status"), entry.get("ack_state"))
    usage = entry.get("usage") if tr is None else tr
    return {
        "ho_v": "1",
        "ho_attempt": clean(entry["attempt"], 128),
        "ho_phase": clean(entry.get("phase"), 32),
        "ho_summary": clean(f"{entry['attempt']} · {label(entry)}"),
        "ho_usage": clean(assess.tokens_summary(usage)) or None,
        "ho_limit": clean(assess.limit_summary(usage)) or None,
        "ho_state": state,
        "ho_reason": clean(reason, 32) or None,
        "ho_icon": glyph(state, glyphs),
        "ho_lead": lead(glyph(state, glyphs), entry.get("name") or entry.get("kind")),
    }


def show(herdr, entry, tr=None, glyphs=None):
    if glyphs is None:
        from . import paths
        glyphs = paths.config().get("glyphs", "ascii")
    toks = tokens_for(entry, tr, glyphs)
    clear = [k for k, v in toks.items() if v is None]
    lab = label(entry) if entry.get("phase") in assess.ACTIONABLE else None
    labels = {}
    if lab:
        labels = {"blocked": lab} if entry.get("phase") in ("needs_user", "startup_blocked") else \
            {"idle": lab, "done": lab}
    try:
        herdr.report_metadata(entry["pane"], {k: v for k, v in toks.items() if v is not None}, clear=clear,
                              state_labels=labels)
    except HerdrError:
        pass
    from . import titles   # config "tab_titles" (PLG-5): the tab follows the state; off = one stat
    try:
        titles.sync(herdr, entry)
    except (HerdrError, OSError):
        pass


def notify(herdr, cfg, entry, tr=None):
    phase = entry.get("phase")
    if not cfg.get("notify", True) or phase not in assess.ACTIONABLE:
        return
    name = clean(entry.get("name") or entry.get("pane"), 40)
    detail = clean(entry.get("detail"), 200)
    tab = entry.get("tab") or entry.get("pane")
    body = {
        "startup_blocked": f"blocked at startup in tab {tab}: answer it there, then `handoffs prompt {entry['attempt']}`",
        "needs_user": f"needs you in tab {tab}: {detail}",
        "limited": f"{detail}; the hand-off is paused",
        "no_ack": f"no {entry.get('ack')}: {detail}",
        "no_report": f"{entry.get('ack')} seen, {detail}",
        "completed": f"{entry.get('ack')} · {assess.tokens_summary(tr)}",
        "gone": f"the agent is gone ({detail})",
    }[phase]
    try:
        herdr.notify(f"{name}: {label(entry)}", body, cfg.get("sound", {}).get(phase, "none"))
    except HerdrError:
        return
    from . import audit
    audit.record(cfg, {"src": "plugin", "pane": entry.get("pane"), "attempt": entry.get("attempt"), "phase": phase})
