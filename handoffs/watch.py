"""`handoffs watch`: the replacement for herdr-local's watch-agent.sh, for the parent session.

It runs the per-attempt observer (observer.py) in this process and prints the actionable transitions the ledger
records for the attempt, whoever recorded them (this process, a hook, a detached observer):
- Event-driven: Herdr's `events.subscribe` (pane.agent_status_changed for the hand-off's pane, pane.closed,
  pane.exited) wakes it; between events it only stat()s the transcript and the report, so a late reply or report
  completes the hand-off without a second Herdr event. Herdr itself is re-read at most every herdr_recheck_s (or
  every --poll seconds without a socket).
- Prints only actionable lines, never status changes. needs_user goes to the person directly (Herdr toast from the
  plugin's hook) and is printed here only with --blocked print (default auto: print unless the plugin is enabled).
- ACK only from an agent reply in the transcript after the prompt; never from the screen.
- Bounded: completed, limited, gone and closed end it; no_ack/no_report are printed and then followed for
  followup_s, during which a late reply/report still turns them into completed. `--exit-on actionable` ends at the
  first printed line (one wake per actionable event for a background command).

Exit codes: 0 completed, 1 gone/closed or error, 2 another actionable result, 3 timeout.
With a `record` dict (`watch --json`), run() fills it with the final result (final(), below) or with an "error".
"""
import datetime as dt
import socket
import sys
import time

from . import PLUGIN_ID, assess, display, paths
from .herdr import Herdr, HerdrError
from .ledger import Ledger
from .observer import FOLLOWUP, STOP, Observer


def plugin_enabled(herdr):
    try:
        r = herdr.run("plugin", "list", "--plugin", PLUGIN_ID, "--json", check=False)
    except HerdrError:
        return False
    plugins = ((r or {}).get("result") or {}).get("plugins", []) if isinstance(r, dict) else []
    return any(p.get("plugin_id", p.get("id")) == PLUGIN_ID and p.get("enabled") for p in plugins)


def line(entry, phase, detail):
    t = dt.datetime.now().strftime("%H:%M:%S")
    tag = "ACK_UNKNOWN" if phase == "no_ack" and entry.get("ack_state") == "unknown" else phase.upper()
    s = f"{t} {tag} {entry.get('name')} {entry['attempt']}"
    if phase == "completed":
        s += f" — {entry.get('ack')}"
        if entry.get("report"):
            s += f" · report {entry['report']}"
        u = entry.get("usage") or {}
        if u:
            s += f" · {assess.tokens_summary(u)}"
    elif detail:
        s += f" — {detail}"
    if phase in ("needs_user", "startup_blocked"):
        s += f" (tab {entry.get('tab') or entry.get('pane')})"
    return display.clean(s, 300)


class Events:
    """wake(timeout) for the observer: True on a Herdr event for the pane, False on a quiet tick."""

    def __init__(self, herdr, pane):
        self.herdr, self.pane, self.gen, self.failures = herdr, pane, None, 0

    def __call__(self, timeout):
        if self.failures >= 3:   # the socket keeps failing: tick only (bounded recovery polling)
            time.sleep(timeout)
            return False
        if self.gen is None:
            subs = [{"type": "pane.agent_status_changed", "pane_id": self.pane}, {"type": "pane.closed"},
                    {"type": "pane.exited"}, {"type": "tab.closed"}]
            try:
                self.gen = self.herdr.subscribe(subs, timeout=timeout)
            except (OSError, HerdrError):
                self.failures += 1
                time.sleep(min(timeout, 1))
                return True   # re-read Herdr: we may have missed an event
        try:
            deadline = time.monotonic() + timeout
            sock = getattr(self.gen, "sock", None)
            if sock is not None:
                sock.settimeout(max(0.001, timeout))
            for ev in self.gen:
                self.failures = 0
                data = (ev or {}).get("data") or {}
                if data.get("pane_id") in (None, self.pane):
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                if sock is not None:
                    sock.settimeout(max(0.001, rem))
            self.gen = None      # stream ended (server restart): resubscribe, and re-read Herdr now
            self.failures += 1
            return True
        except (socket.timeout, TimeoutError):
            self.failures = 0
            return False
        except (OSError, HerdrError):
            self.gen.close()
            self.gen = None
            self.failures += 1
            return True


OUTCOMES = {0: "completed", 2: "actionable", 3: "timeout"}


def final(entry, code):
    """The `watch --json` result: how the watch ended (`outcome`, one per exit code; 1 is "gone" or "closed") and the
    hand-off as the ledger has it then."""
    closed = entry.get("closed") and entry.get("phase") != "gone"
    outcome = ("closed" if closed else "gone") if code == 1 else OUTCOMES[code]
    return {"attempt": entry.get("attempt"), "name": entry.get("name"), "outcome": outcome,
            "phase": entry.get("phase"), "ack_state": entry.get("ack_state"), "detail": entry.get("detail") or None,
            "timed_out": code == 3}


def run(key, exit_on="done", blocked="auto", heartbeat=None, poll=10, timeout_s=None, herdr=None, ledger=None,
        cfg=None, out=sys.stdout, clock=time.monotonic, record=None):
    herdr, ledger, cfg = herdr or Herdr(), ledger or Ledger(), dict(cfg or paths.config())
    entry = ledger.find(key)
    if not entry:
        msg = f"no hand-off '{key}' in the ledger ({ledger.path}); register it with `handoffs adopt`"
        print(f"ERROR {msg}", file=out, flush=True)
        if record is not None:
            record["error"] = {"code": "not_found", "message": msg}
        return 1
    code, snapshot = _run(entry, exit_on, blocked, heartbeat, poll, timeout_s, herdr, ledger, cfg, out, clock)
    if record is not None:
        record.update(final(snapshot, code))
    return code


def _run(entry, exit_on, blocked, heartbeat, poll, timeout_s, herdr, ledger, cfg, out, clock):
    """(exit code, the entry that decided it). The entry is never read again after the decision: a record another
    process appends in between must not pair this exit code with a later phase."""
    attempt = entry["attempt"]
    print_blocked = blocked == "print" or (blocked == "auto" and not plugin_enabled(herdr))
    if heartbeat is not None:
        cfg["tick_s"] = heartbeat
    if not herdr.socket_path:
        cfg["herdr_recheck_s"] = poll
    wake = Events(herdr, entry["pane"]) if herdr.socket_path else None
    # the current phase is printed once if it is already actionable; then every new transition
    seen = entry["phase_seq"] - 1 if entry["phase"] in assess.ACTIONABLE else entry["last_seq"]
    start = clock()
    state = {"code": None, "entry": None, "snapshot": None}

    def on_step(res):
        nonlocal seen
        state["entry"] = res.get("entry")
        for r in ledger.since(attempt, seen):
            seen = r["seq"]
            if r["event"] != "phase" and r["event"] != "prompted":
                continue
            phase = r.get("phase") or "working"
            e = ledger.entry(attempt) or entry
            if seen == entry["phase_seq"] and state["entry"] and state["entry"]["phase"] != phase:
                continue
            if phase not in assess.ACTIONABLE or (phase == "needs_user" and not print_blocked):
                continue
            print(line({**e, "ack_state": r.get("ack_state")}, phase, r.get("detail")), file=out, flush=True)
            code = 0 if phase == "completed" else 1 if phase == "gone" else 2 if (
                exit_on == "actionable" or phase == "limited") else None
            if code is not None:
                state["code"], state["snapshot"] = code, ledger.entry(attempt, until=r["seq"]) or e
        if state["code"] is None and timeout_s is not None and clock() - start >= timeout_s:
            e = res.get("entry") or entry
            print(f"TIMEOUT {e.get('name')} {attempt} still {e.get('phase')}", file=out, flush=True)
            state["code"], state["snapshot"] = 3, e
        if state["code"] is not None:
            raise _Stop()

    obs = Observer(attempt, herdr, ledger, cfg)
    try:
        # no overall cap without --timeout (a hand-off may work for hours); after no_ack/no_report the follow-up
        # window still bounds it
        last = obs.run(wake=wake, on_step=on_step, max_s=timeout_s if timeout_s is not None else float("inf"))
    except _Stop:
        return state["code"], state["snapshot"]
    finally:
        if wake and wake.gen is not None:
            wake.gen.close()
    e = state["entry"] or entry     # the entry of the observer's last step: the one `last` is the phase of
    if e.get("closed") or last == "closed":
        return 1, e
    if last in STOP:
        return {"completed": 0, "gone": 1}.get(last, 2), e
    if last in FOLLOWUP:
        return 2, e
    print(f"TIMEOUT {e.get('name')} {attempt} still {last}", file=out, flush=True)
    return 3, e


class _Stop(Exception):
    pass
