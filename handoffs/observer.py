"""The event-complete per-attempt observer (IR-02, PLAN D7).

One `step` = read Herdr (or reuse the last read), record the agent status in the ledger when it changed (this is
what timestamps the idle/done transition), gather the transcript/report facts, then — under the ledger lock, as a
compare-and-set on the entry's last seq — evaluate and append at most one phase transition. Only the process that
appended a transition updates the sidebar and notifies, so a burst of events gives one record and one notification.

`run` repeats `step` on a file-stat tick until a bounded terminal result:
    completed, limited, gone, closed       -> stop
    no_ack, no_report                      -> keep watching the transcript and report for followup_s (a late reply or
                                              report advances it to completed with no Herdr event), then stop
    the agent leaves idle/done (detached)  -> stop; the next idle/done hook starts a new observer
Herdr is re-read on an event, or at most every herdr_recheck_s (bounded recovery polling); transcript and report are
only stat()ed between reads and parsed when they change.

The hook starts one detached observer per attempt on idle/done (`handoffs observe <attempt>`); a per-attempt flock
makes extra starts from an event burst exit at once. `handoffs watch` runs the same loop in the parent's process.
"""
import contextlib
import datetime as dt
import fcntl
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

from . import assess, display, paths
from .herdr import Lookup
from .ledger import parse_ts

STOP = ("completed", "limited", "gone", "closed")
FOLLOWUP = ("no_ack", "no_report")
ROOT = Path(__file__).resolve().parent.parent


def now_dt():
    return dt.datetime.now().astimezone()


@contextlib.contextmanager
def single(attempt):
    """Yield True for the one observer of `attempt`, False when another process already observes it."""
    d = paths.state_dir() / "observers"
    d.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(d / (hashlib.sha256(attempt.encode()).hexdigest()[:32] + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def spawn(attempt):
    """Start `handoffs observe <attempt>` detached from the hook process (its own session, no stdio). This is the
    only process the plugin starts besides runs.py; tests/test_boundaries.py pins its argv."""
    return subprocess.Popen([sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs"), "observe", attempt],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, close_fds=True)


class Observer:
    def __init__(self, attempt, herdr, ledger, cfg, clock=now_dt):
        self.attempt, self.herdr, self.ledger, self.cfg, self.clock = attempt, herdr, ledger, cfg, clock
        self.live = None          # the last Lookup
        self.read_at = None       # when Herdr was last read
        self.sig = None           # (transcript mtime, report state) at the last full evaluation
        self.facts = None

    # ---- one step -------------------------------------------------------------------------------------------------

    def _status_from_ledger(self, entry):
        """Reuse the last live record, with the newest status a hook recorded in the ledger."""
        if self.live is None or self.live.state != "live":
            return self.live
        a = dict(self.live.agent)
        if entry.get("status"):
            a["agent_status"] = entry["status"]
        return Lookup("live", a)

    def record_status(self, entry, live, source=None):
        """Append a `status` event when Herdr's status for the pane differs from the ledger's last one, or when Herdr
        reports an agent session the entry has not bound yet (then with `agent_session`)."""
        if live is None or live.state != "live" or not assess.same_agent(entry, live.agent):
            return entry
        st = live.agent.get("agent_status")
        sess = assess.session_of(live.agent)

        def due(e):
            return bool(st and st != e.get("status")) or bool(sess and sess != e.get("session"))
        if not due(entry):
            return entry
        with self.ledger.locked():
            e = self.ledger.entry(self.attempt)
            if e is None or e["last_seq"] != entry["last_seq"] or not due(e):
                return entry
            extra = {"agent_session": sess} if sess and sess != e.get("session") else {}
            self.ledger.append("status", self.attempt, status=st or e.get("status"), source=source or {
                "kind": "herdr", "pane_id": entry.get("pane"), "state_seq": live.agent.get("state_change_seq")},
                **extra)
            return self.ledger.entry(self.attempt)

    def step(self, read_herdr=True, now=None, source=None):
        entry = self.ledger.entry(self.attempt)
        if entry is None:
            return {"phase": None, "entry": None, "changed": False, "pending": "unknown attempt"}
        if entry["closed"] or entry["phase"] in assess.FINAL:
            return {"phase": None, "entry": entry, "changed": False, "pending": "final"}
        if read_herdr or self.live is None:
            self.live = self.herdr.lookup(entry["pane"])
            self.read_at = self.clock()
            entry = self.record_status(entry, self.live, source)
        live = self.live if read_herdr else self._status_from_ledger(entry)
        facts = self._facts(entry, live)
        now = now or self.clock()
        with self.ledger.locked():
            cur = self.ledger.entry(self.attempt)   # compare-and-set: decide on the newest entry
            if cur is None or cur["last_seq"] != entry["last_seq"]:
                self.live = None
                return {"phase": None, "entry": cur, "changed": False, "pending": "ledger changed"}
            res = assess.evaluate(cur, live, facts, now, self.cfg)
            changed = False
            if res["phase"]:
                extra = {"ack_state": res["ack_state"]} if res["ack_state"] else {}
                self.ledger.append("phase", self.attempt, phase=res["phase"], detail=res["detail"],
                                   source=res["source"], **extra)
                if res["phase"] == "completed" and res.get("transcript"):
                    tr = res["transcript"]
                    self.ledger.append("usage", self.attempt, source={"kind": "transcript", "file": tr.get("file")},
                                       **{k: tr.get(k) for k in ("model", "output_tokens", "input_tokens",
                                                                 "peak_context", "wall_s")})
                changed = True
                cur = self.ledger.entry(self.attempt)
        if changed:
            display.show(self.herdr, cur, res.get("transcript"))
            display.notify(self.herdr, self.cfg, cur, res.get("transcript"))
        return {**res, "entry": cur, "changed": changed}

    def _facts(self, entry, live):
        """gather(), but the transcript is parsed again only when its mtime or the report state changed."""
        if live is None or live.state != "live":
            return assess.gather(entry, live, self.herdr)
        f = assess.transcripts.locate(assess.transcript_agent(entry, live.agent), since=assess.since_of(entry))
        try:
            mt = os.stat(f).st_mtime if f else None
        except OSError:
            mt = None
        rep = assess.report_state(entry.get("report"), parse_ts(entry.get("prompted_at")))
        sig = (str(f), mt, rep, live.agent.get("agent_status"))
        if self.facts is None or sig != self.sig:
            self.facts, self.sig = assess.gather(entry, live, self.herdr), sig
        return self.facts

    # ---- the loop -------------------------------------------------------------------------------------------------

    def run(self, wake=None, detached=False, max_s=None, on_step=None, sleep=time.sleep):
        """Step until a bounded terminal result. `wake(timeout)` blocks for at most `timeout` seconds and returns
        True when a Herdr event for the pane arrived (None: no event source, tick only). Returns the last phase."""
        tick = float(self.cfg.get("tick_s", 2))
        recheck = float(self.cfg.get("herdr_recheck_s", 30))
        max_s = max_s if max_s is not None else self.cfg.get("observer_max_s") or (
            self.cfg.get("settle_s", 20) + self.cfg.get("report_grace_s", 120) + self.cfg.get("followup_s", 1800) + 60)
        start = self.clock()
        event = True
        while True:
            due = event or self.read_at is None or (self.clock() - self.read_at).total_seconds() >= recheck
            res = self.step(read_herdr=due)
            if on_step:
                on_step(res)
            e = res.get("entry")
            if e is None:
                return None
            phase = e["phase"]
            if e["closed"] or phase in STOP:
                return phase
            now = self.clock()
            if phase in FOLLOWUP:
                since = parse_ts(e.get("phase_ts")) or now
                if (now - since).total_seconds() >= self.cfg.get("followup_s", 1800):
                    return phase
            elif detached and res.get("status") in ("working", "blocked") and (self.live and self.live.state ==
                                                                               "live"):
                return phase   # left idle: the next idle/done hook starts a new observer
            if (now - start).total_seconds() >= max_s:
                return phase
            if wake is None:
                sleep(tick)
                event = False
            else:
                event = bool(wake(tick))


def observe(attempt, herdr, ledger, cfg):
    """`handoffs observe <attempt>`: the detached observer. Exits at once if another one runs for this attempt."""
    with single(attempt) as mine:
        if not mine:
            return None
        return Observer(attempt, herdr, ledger, cfg).run(detached=True)
