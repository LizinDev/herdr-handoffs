"""Hand-off ledger v1 (PLAN §3): one append-only JSONL file, one JSON object per atomic append.

Path: ${XDG_STATE_HOME:-~/.local/state}/herdr/plugins/agent.handoffs/handoffs-ledger.v1.jsonl, mode 0600, its
directory 0700. Every record carries {"schema": 1, "seq": <monotonic>, "ts": <ISO 8601 with zone, ms>, "event",
"attempt"}. Events:

    created    the creation record. Required: attempt, kind, name, pane_id, tab_id, workspace_id, cwd, brief_path,
               report_path, ack, created_tab, prompt_sha256, created_at (+ adopted, source)
    status     a Herdr agent status observed for the hand-off's pane (status, source: herdr state_seq), plus
               agent_session {agent, kind, value} when Herdr reports a session the entry has not bound yet (Herdr 0.9.5
               integrations); a session change with the same status repeats the status. Readers without this field
               ignore it, so the record stays readable by older builds.
    prompt_attempt  the plugin is about to send the one-line prompt (intent; written before the send)
    prompted   the prompt was delivered to the pane (prompt_sha256, source). Never completion evidence.
    phase      a phase transition: phase, detail, source (the evidence), plus ack_state for no_ack
    usage      the final provider-usage snapshot (a cache of the transcript, not an authority)

Phase vocabulary: created, startup_blocked, working, needs_user, limited, no_ack, no_report, completed, gone, closed.
The exact one-line prompt never enters this file: only its sha256. A startup-blocked hand-off keeps the prompt in a
separate 0600 file (pending/), deleted once `prompted` is recorded (the PLAN's "redacted after prompted").

Readers skip corrupt or partial lines (a crash mid-write leaves at most one partial final line) and records of an
unknown schema, and count both (`stats`). Appends hold an exclusive flock on a sibling lock file, so `seq` is
monotonic across concurrent hook processes; an append after a partial last line starts on a fresh line.
Attempt IDs are immutable and never reused.
"""
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import threading
from pathlib import Path

from . import paths

SCHEMA = 1
FILENAME = "handoffs-ledger.v1.jsonl"
V0_FILENAME = "ledger.jsonl"
PHASES = ("created", "startup_blocked", "working", "needs_user", "limited", "no_ack", "no_report", "completed",
          "gone", "closed")
EVENTS = ("created", "status", "prompt_attempt", "prompted", "phase", "usage")
REQUIRED = ("attempt", "kind", "name", "pane_id", "tab_id", "workspace_id", "cwd", "brief_path", "report_path", "ack",
            "created_tab", "prompt_sha256", "created_at")
ATTEMPT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class LedgerError(RuntimeError):
    pass


def now_iso(t=None):
    return (t or dt.datetime.now().astimezone()).isoformat(timespec="milliseconds")


def parse_ts(s):
    """Timezone-aware datetime from an ISO string (a trailing Z is UTC); None when absent or unparsable."""
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.astimezone()


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None


_local = threading.local()


class Ledger:
    def __init__(self, path=None, strict=False):
        self.path = Path(path) if path else paths.state_dir() / FILENAME
        self.stats = {"corrupt": 0, "unsupported": 0, "partial_tail": False}
        self.strict = strict   # a read error is a LedgerError, not an empty ledger (see open)

    @classmethod
    def open(cls):
        """The ledger of a CLI command, checked: LedgerError when the state directory cannot be created or the ledger
        exists but cannot be read (a missing ledger is an empty one), here and at every later read. Ledger() alone
        reads such a ledger as empty (Herdr's event hook must never fail on it)."""
        try:
            d = paths.state_dir()
        except OSError as e:
            raise LedgerError(f"cannot use the state directory {paths.state_path()}: {e.strerror or e}") from None
        led = cls(d / FILENAME, strict=True)
        try:
            with open(led.path, "rb"):
                pass
        except FileNotFoundError:
            pass
        except OSError as e:
            raise led._read_error(e) from None
        return led

    def _read_error(self, e):
        return LedgerError(f"cannot read the ledger {self.path}: {e.strerror or e}")

    # ---- writing --------------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def locked(self):
        """Exclusive, re-entrant (per thread) lock shared by every process that writes this ledger."""
        depth = getattr(_local, "depth", {})
        _local.depth = depth
        key = str(self.path)
        if depth.get(key):
            depth[key] += 1
            try:
                yield
            finally:
                depth[key] -= 1
            return
        fd = os.open(str(self.path) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            depth[key] = 1
            try:
                yield
            finally:
                depth[key] = 0
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _tail(self):
        """(last seq, file ends with a newline) from the end of the file."""
        try:
            with open(self.path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 65536))
                chunk = f.read()
        except FileNotFoundError:
            return 0, True
        except OSError as e:
            raise self._read_error(e) from None
        newline = chunk.endswith(b"\n") or not chunk
        for line in reversed(chunk.splitlines()):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and isinstance(r.get("seq"), int):
                return r["seq"], newline
        if size > 65536:   # no whole record in the tail window: fall back to a full read
            return max((r["seq"] for r in self.records()), default=0), newline
        return 0, newline

    def append(self, event, attempt, **fields):
        if event not in EVENTS:
            raise LedgerError(f"unknown ledger event {event!r}")
        if not ATTEMPT.fullmatch(str(attempt or "")):
            raise LedgerError(f"invalid attempt ID {attempt!r}")
        if event == "phase" and fields.get("phase") not in PHASES:
            raise LedgerError(f"unknown phase {fields.get('phase')!r}")
        if event == "created":
            missing = [k for k in REQUIRED if k not in {**fields, "attempt": attempt}]
            if missing:
                raise LedgerError(f"created record lacks {missing}")
        if "prompt" in fields:
            raise LedgerError("the prompt text never enters the ledger (store prompt_sha256)")
        with self.locked():
            seq, newline = self._tail()
            rec = {"schema": SCHEMA, "seq": seq + 1, "ts": fields.pop("ts", None) or now_iso(), "event": event,
                   "attempt": attempt, **fields}
            line = (("" if newline else "\n") + json.dumps(rec, ensure_ascii=False, default=str) + "\n").encode()
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, line)
            finally:
                os.close(fd)
        return rec

    # ---- reading --------------------------------------------------------------------------------------------------

    def records(self):
        self.stats = {"corrupt": 0, "unsupported": 0, "partial_tail": False}
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as e:
            if self.strict:   # an empty ledger would make every lookup a false "not found"
                raise self._read_error(e) from None
            return []
        lines = raw.split(b"\n")
        self.stats["partial_tail"] = bool(lines and lines[-1].strip())
        out = []
        for line in lines:
            if not line.strip():
                continue
            try:
                r = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.stats["corrupt"] += 1
                continue
            if not isinstance(r, dict) or not r.get("attempt") or r.get("event") not in EVENTS:
                self.stats["corrupt"] += 1
                continue
            if r.get("schema") != SCHEMA:
                self.stats["unsupported"] += 1
                continue
            if (not isinstance(r["attempt"], str) or type(r.get("seq")) is not int or
                    not isinstance(r.get("ts"), str) or (r["event"] == "phase" and r.get("phase") not in PHASES)):
                self.stats["corrupt"] += 1
                continue
            out.append(r)
        return out

    def entries(self, until=None):
        """attempt -> folded view, oldest first: the created fields plus phase, detail, phase_seq, phase_ts,
        prompted_at, status, idle_since, history [(seq, ts, phase, detail)], usage, closed, last_seq, session (the
        newest agent session Herdr reported for the pane, or None). With `until`: as it was after that record."""
        out = {}
        for r in self.records():
            if until is not None and r["seq"] > until:
                continue
            a = r["attempt"]
            ev = r["event"]
            if ev == "created":
                if a in out:   # attempt IDs are never reused: a second creation record is ignored
                    continue
                out[a] = {**{k: v for k, v in r.items() if k not in ("schema", "seq", "ts", "event")},
                          "pane": r.get("pane_id"), "tab": r.get("tab_id"), "workspace": r.get("workspace_id"),
                          "brief": r.get("brief_path"), "report": r.get("report_path"),
                          "phase": "created", "detail": "", "phase_seq": r["seq"], "phase_ts": r["ts"],
                          "ack_state": None, "prompted_at": None, "prompt_attempts": 0, "status": None,
                          "status_ts": None, "idle_since": None, "history": [(r["seq"], r["ts"], "created", "")],
                          "usage": None, "closed": False, "last_seq": r["seq"], "session": None}
                continue
            e = out.get(a)
            if e is None:
                continue
            e["last_seq"] = r["seq"]
            if ev == "phase":
                e["history"].append((r["seq"], r["ts"], r["phase"], r.get("detail", "")))
                e.update(phase=r["phase"], detail=r.get("detail", ""), phase_seq=r["seq"], phase_ts=r["ts"],
                         ack_state=r.get("ack_state"))
                if r["phase"] == "closed":
                    e["closed"] = True
            elif ev == "status":
                st = r.get("status")
                if st in ("idle", "done") and e["status"] not in ("idle", "done"):
                    e["idle_since"] = r["ts"]
                elif st not in ("idle", "done"):
                    e["idle_since"] = None
                e["status"], e["status_ts"] = st, r["ts"]
                if isinstance(r.get("agent_session"), dict) and r["agent_session"].get("value"):
                    e["session"] = r["agent_session"]
            elif ev == "prompt_attempt":
                e["prompt_attempts"] += 1
            elif ev == "prompted":
                e.update(status=None, status_ts=None, idle_since=None)
                e["prompted_at"] = e["prompted_at"] or r["ts"]
                e["history"].append((r["seq"], r["ts"], "working", "prompted"))
                e.update(phase="working", detail="prompted", phase_seq=r["seq"], phase_ts=r["ts"])
            elif ev == "usage":
                e["usage"] = {k: v for k, v in r.items() if k not in ("schema", "seq", "ts", "event", "attempt")}
        return out

    def entry(self, attempt, until=None):
        """The entry of `attempt`; with `until`, as it was after that record (the hand-off a watch result describes)."""
        return self.entries(until).get(attempt)

    def open_entries(self):
        return {a: e for a, e in self.entries().items() if not e["closed"]}

    def find(self, key):
        """By attempt ID, agent name or pane ID; the newest open entry wins, then the newest closed one."""
        ents = list(self.entries().values())
        for pool in ([e for e in ents if not e["closed"]], ents):
            for e in reversed(pool):
                if key in (e.get("attempt"), e.get("name"), e.get("pane")):
                    return e
        return None

    def by_pane(self, pane_id):
        for e in reversed(list(self.open_entries().values())):
            if e.get("pane") == pane_id:
                return e
        return None

    def since(self, attempt, seq):
        """Records of one attempt with a seq greater than `seq` (what watch prints)."""
        return [r for r in self.records() if r["attempt"] == attempt and r["seq"] > seq]


# ---- the prompt kept for a startup-blocked retry -------------------------------------------------------------------

def _pending_path(attempt):
    d = paths.state_dir() / "pending"
    d.mkdir(mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    return d / (hashlib.sha256(attempt.encode()).hexdigest()[:32] + ".prompt")


def keep_prompt(attempt, text):
    p = _pending_path(attempt)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def kept_prompt(attempt):
    try:
        return _pending_path(attempt).read_text(encoding="utf-8")
    except OSError:
        return None


def drop_prompt(attempt):
    try:
        _pending_path(attempt).unlink()
    except FileNotFoundError:
        pass


# ---- v0 import (read only) ------------------------------------------------------------------------------------------

V0_PHASES = {"PENDING": None, "WORKING": "working", "BLOCKED": "needs_user", "LIMIT": "limited", "NO_ACK": "no_ack",
             "NO_REPORT": "no_report", "DONE": "no_ack", "GONE": "gone"}
# v0 DONE becomes no_ack + ack_state unknown (user decision D-P1-3, 07/11): the prototype could have accepted the ACK
# from the screen (IR-06), so an imported completion is not evidence; the original v0 phase is kept in `v0_phase`.


def v0_path():
    return paths.state_dir() / V0_FILENAME


def read_v0(path):
    """Parse a v0 ledger without writing to it: [(line number, record)] and the count of unreadable lines."""
    out, bad = [], 0
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return out, bad
    for n, line in enumerate(raw.split(b"\n"), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            bad += 1
            continue
        if isinstance(r, dict) and r.get("attempt") and r.get("ev"):
            out.append((n, r))
        else:
            bad += 1
    return out, bad


def import_v0(ledger, path=None, dry_run=False):
    """Translate a v0 ledger into v1 records appended to `ledger`. The v0 file is opened read-only and never
    rewritten. Attempts already in v1 are skipped, so a second import adds nothing. The v0 prompt text is not copied
    (only its sha256), so an imported startup-blocked hand-off cannot be prompted from the plugin."""
    path = Path(path) if path else v0_path()
    recs, bad = read_v0(path)
    have = set(ledger.entries())
    plan = {}
    for n, r in recs:
        a = r["attempt"]
        if a in have or not ATTEMPT.fullmatch(a):
            continue
        if r["ev"] in ("start", "adopt"):
            if a in plan:
                continue
            created_tab = bool(r.get("created_tab")) and r["ev"] == "start"
            plan[a] = [("created", dict(
                ts=r.get("t"), kind=r.get("kind"), name=r.get("name"), pane_id=r.get("pane"), tab_id=r.get("tab"),
                workspace_id=r.get("workspace"), cwd=r.get("cwd"), brief_path=r.get("brief"),
                report_path=r.get("report"), ack=r.get("ack") or f"ACK {a}", created_tab=created_tab,
                adopted=r["ev"] == "adopt", prompt_sha256=sha256(r.get("prompt")), created_at=r.get("t"),
                source={"kind": "import_v0", "path": str(path), "line": n}))]
            if r["ev"] == "adopt":   # the caller prompted an adopted pane itself, before adopting it
                plan[a].append(("prompted", dict(ts=r.get("t"), prompt_sha256=None,
                                                 source={"kind": "import_v0", "line": n, "note": "adopted"})))
            continue
        if a not in plan:
            continue
        src = {"kind": "import_v0", "path": str(path), "line": n}
        if r["ev"] == "phase":
            ph, detail = r.get("phase"), r.get("detail") or ""
            if ph == "WORKING" and detail == "prompted":
                plan[a].append(("prompted", dict(ts=r.get("t"), prompt_sha256=plan[a][0][1]["prompt_sha256"],
                                                 source=src)))
                continue
            new = V0_PHASES.get(ph)
            if ph == "BLOCKED" and "startup" in detail:
                new = "startup_blocked"
            if new:
                extra = {"ack_state": "unknown"} if new == "no_ack" else {}
                if ph == "DONE":
                    extra["v0_phase"] = "DONE"
                    detail = f"imported v0 DONE, ACK unverified: {detail}"
                plan[a].append(("phase", dict(ts=r.get("t"), phase=new, detail=detail[:200], source=src, **extra)))
        elif r["ev"] == "closed":
            plan[a].append(("phase", dict(ts=r.get("t"), phase="closed", detail="closed (v0)", source=src)))
        elif r["ev"] == "usage":
            plan[a].append(("usage", dict(ts=r.get("t"), source=src, **{
                k: v for k, v in r.items() if k not in ("t", "ev", "attempt")})))
    if not dry_run:
        with ledger.locked():
            have = set(ledger.entries())
            for a, recs_a in plan.items():
                if a in have:
                    continue
                for ev, fields in recs_a:
                    ledger.append(ev, a, **fields)
    return {"attempts": sorted(plan), "records": sum(len(v) for v in plan.values()), "unreadable_v0_lines": bad,
            "v0_path": str(path), "dry_run": dry_run}
