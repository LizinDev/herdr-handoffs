"""The notification audit (PLG-7, research 2026-11-16 §5.4), off by default: with config "notify_audit": true, three
sources append one line each to `<state dir>/notify-audit.jsonl` (0600, rotated to `.1` at 1 MB):
- `herdr`: every pane event the plugin hook receives (event, pane, status, agent kind, Herdr's seq);
- `plugin`: every notification this plugin shows (attempt, phase);
- `native`: every Claude Code `Notification` hook (its fixed `notification_type`, never the message).
No prompt, reply or screen text. `bin/notify-report` folds the file into the coverage matrix: which state change
reached the person through Herdr, the plugin, the agent itself, or several of them (duplicates). Codex has no
notification hook, so its own notifications stay unobservable here.
"""
import contextlib
import json
import os
import re

from . import paths
from .ledger import now_iso

NAME = "notify-audit.jsonl"
STATUSES = ("idle", "working", "blocked", "done", "unknown")
EVENTS = ("pane_agent_status_changed", "pane_agent_detected", "pane_exited", "pane_closed")
_KIND = re.compile(r"[a-z0-9_-]{1,20}")
_PANE = re.compile(r"[A-Za-z0-9_:.-]{1,64}")


def pane_field(pane):
    """A pane id as an audit field (fullmatch: no trailing newline slips through, as in rust/src/audit.rs)."""
    return pane if isinstance(pane, str) and _PANE.fullmatch(pane) else "other"


def herdr_fields(kind, pane, data):
    """A Herdr event as audit fields, each checked against its schema at the producer: a fixed event and status
    vocabulary, an agent kind of [a-z0-9_-], a pane id, an integer seq; anything else becomes "other" or is left out."""
    st, ag, seq = data.get("agent_status"), data.get("agent"), data.get("state_change_seq")
    return {"src": "herdr", "event": kind if kind in EVENTS else "other",
            "pane": pane_field(pane),
            "status": None if st is None else st if st in STATUSES else "other",
            "agent": None if ag is None else ag if isinstance(ag, str) and _KIND.fullmatch(ag) else "other",
            "seq": seq if isinstance(seq, int) and not isinstance(seq, bool) else None}
MAX_BYTES = 1_000_000


def record(cfg, rec):
    if not cfg.get("notify_audit"):
        return
    f = paths.state_dir() / NAME
    with contextlib.suppress(OSError):
        if f.stat().st_size > MAX_BYTES:
            os.replace(f, f.with_name(NAME + ".1"))
    line = json.dumps({"t": now_iso(), **{k: v for k, v in rec.items() if v is not None}}) + "\n"
    with contextlib.suppress(OSError):
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
