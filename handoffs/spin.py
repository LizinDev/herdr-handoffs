"""The spinner (config "spinner" with "agent_marks"): animated $ho_icon / $ho_lead for every working agent.

Herdr's state_icon never animates, and Claude Code animates its own title only while its pane has terminal focus
(measured 17/11: the focused pane alternates, the others freeze), so a background agent shows no motion. This process
draws the frames itself: every `spinner_ms` it reports the next frame for each working agent (a socket report merges
with the pane's other tokens) and lists the agents at most once a second. An agent that stops working gets its static
icon back: the hand-off's tokens when the ledger tracks it, else display.mark.

Cost (Herdr 0.9.5 source, PERF-20261117.a1): every pane.report_metadata is classified as UI-changing by method, so
each one makes the server start a thread, drain its internal events and schedule a full render for every client,
even for an unchanged or invisible token; there is no multi-pane report. Measured ~0.4 % of a core per report/s and
~0.25 % per agent.list/s. So the spinner lists once a second (not per frame), sends one frame's reports together,
and never reports for an agent that is not working. One process per user (flock + pid file); `startup` starts it; it exits when the option is turned off, after
`--ticks` (tests), or when Herdr stays unreachable."""
import contextlib
import fcntl
import hashlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import assess, display, paths
from .herdr import HerdrError
from .ledger import LedgerError

PIDFILE = "spinner.pid"
ROOT = Path(__file__).resolve().parent.parent
MAX_FAILS = 10
LIST_S = 1.0          # agents are listed at most this often; frames in between reuse the working set


def frames(cfg):
    """The frames of config "spinner": a string (one frame per character) or a list; each frame is one
    control-free character. Fewer than two frames: no spinner."""
    v = cfg.get("spinner")
    if isinstance(v, str):
        v = list(v)
    if not isinstance(v, list):
        return []
    out = [display.clean(f, 1) for f in v if isinstance(f, str)]
    return [f for f in out if f]


def enabled(cfg):
    return bool(cfg.get("agent_marks")) and len(frames(cfg)) >= 2


def interval(cfg):
    v = cfg.get("spinner_ms", 250)
    return max(float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 250.0, 50.0) / 1000


def settle(herdr, ledger, cfg, panes, live):
    """Put the static icon back on agents that stopped working."""
    for p in sorted(panes):
        a = live.get(p)
        if a is None:
            continue
        e = ledger.by_pane(p)
        if e is not None and e["phase"] not in assess.FINAL:
            display.show(herdr, e)
        else:
            display.mark(herdr, p, a, cfg.get("glyphs", "ascii"))


def listing(herdr):
    """{pane: agent record} from one agent.list over the socket."""
    return {a["pane_id"]: a for a in herdr.agents_socket() if a.get("pane_id")}


def frame(herdr, f, working, live):
    """Report frame `f` for every working pane, the requests sent together so the server can drain them in one
    pass. Returns the first error, if any (the others are still sent)."""
    errors = []

    def one(p):
        a = live[p]
        try:
            herdr.report_socket(p, {"ho_icon": f, "ho_lead": display.lead(f, a.get("name") or a.get("agent"))})
        except (HerdrError, OSError, ValueError) as e:
            errors.append(e)
    panes = sorted(working)
    if len(panes) == 1:
        one(panes[0])
    else:
        threads = [threading.Thread(target=one, args=(p,)) for p in panes]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    return errors[0] if errors else None


def tick(herdr, ledger, cfg, n, prev, live=None):
    """One frame. `live`: a fresh listing, or None to list now. Returns (working panes, the listing used)."""
    fr = frames(cfg)
    live = listing(herdr) if live is None else live
    working = {p for p, a in live.items() if a.get("agent_status") == "working"}
    err = frame(herdr, fr[n % len(fr)], working, live)
    settle(herdr, ledger, cfg, prev - working, live)
    if err is not None:
        raise err
    return working, live


@contextlib.contextmanager
def single():
    """The same lock file as the native build (observer.rs try_single("spinner", sha256("spinner")))."""
    d = paths.state_dir() / "spinner"
    d.mkdir(mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    fd = os.open(d / (hashlib.sha256(b"spinner").hexdigest() + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def run(herdr, ledger, cfg_fn=paths.config, ticks=None, sleep=time.sleep, clock=time.monotonic):
    """The loop. Returns 0 (turned off, ticks done, or another spinner runs) or 1 (Herdr unreachable)."""
    with single() as mine:
        if not mine:
            return 0

        def on_term(*_):
            raise SystemExit(0)   # `spinner --stop`: leave through `finally`, so the static icons come back
        old = signal.signal(signal.SIGTERM, on_term)
        pidfile = paths.state_dir() / PIDFILE
        pidfile.write_text(f"{os.getpid()}\n")
        os.chmod(pidfile, 0o600)
        cfg, checked, n, prev, fails = cfg_fn(), clock(), 0, set(), 0
        live, listed = None, None
        try:
            while enabled(cfg) and (ticks is None or n < ticks):
                try:
                    fresh = listed is None or clock() - listed >= LIST_S
                    if fresh:
                        live, listed = listing(herdr), clock()
                    working = {p for p, a in live.items() if a.get("agent_status") == "working"}
                    if fresh:
                        settle(herdr, ledger, cfg, prev - working, live)
                    err = frame(herdr, frames(cfg)[n % len(frames(cfg))], working, live)
                    if err is not None:
                        raise err
                    prev, fails = working, 0
                except (HerdrError, LedgerError, OSError, ValueError):   # a failed step
                    listed = None
                    fails += 1
                    if fails >= MAX_FAILS:
                        return 1
                n += 1
                if clock() - checked >= 2:
                    cfg, checked = cfg_fn(), clock()
                sleep(interval(cfg) if prev else 1.0)
            return 0
        finally:
            with contextlib.suppress(HerdrError, LedgerError, OSError, ValueError):
                if prev:
                    settle(herdr, ledger, cfg_fn(), prev, listing(herdr))
            with contextlib.suppress(OSError):
                if pidfile.read_text().strip() == str(os.getpid()):
                    pidfile.unlink()
            signal.signal(signal.SIGTERM, old)


def spawn(cfg):
    """Start `handoffs spinner` detached when enabled (startup). The only other process the plugin starts here."""
    if not enabled(cfg):
        return None
    return subprocess.Popen([sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs"), "spinner"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, close_fds=True)


def stop(kill=None, proc=Path("/proc")):
    """Stop the recorded spinner after verifying its argv (this package's or the native build's), and wait for it to
    exit (a restart right after `--stop` must not find the old lock)."""
    pidfile = paths.state_dir() / PIDFILE
    try:
        pid = int(pidfile.read_text().strip())
        cmdline = (proc / str(pid) / "cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    expected = [(str(ROOT / "bin" / name) + "\0spinner").encode() for name in ("handoffs", "handoffs-native")]
    if not any(e in cmdline for e in expected):
        return False
    (kill or os.kill)(pid, signal.SIGTERM)
    if kill is None:   # it holds the lock until it has restored the icons; success only on a confirmed exit
        return paths.wait_gone(pid, proc)
    return True
