"""Where the plugin keeps its files.

Herdr gives plugin commands HERDR_PLUGIN_STATE_DIR and HERDR_PLUGIN_CONFIG_DIR. The parent Claude session runs
`handoffs` outside the plugin, so the same directories are derived the way Herdr 0.9.1 does it
(src/plugin_paths.rs: state_dir()/plugins/<id>, config_dir()/plugins/config/<id>; the id "agent.handoffs" needs no
escaping). HANDOFFS_STATE_DIR / HANDOFFS_CONFIG_DIR override both (tests).
"""
import json
import os
from pathlib import Path

from . import PLUGIN_ID


def _xdg(var, default):
    v = os.environ.get(var)
    return Path(v) if v else Path.home() / default


def state_path():
    """The state directory's path, without creating it (readers: the status line, the board's live views)."""
    d = os.environ.get("HANDOFFS_STATE_DIR") or os.environ.get("HERDR_PLUGIN_STATE_DIR")
    return Path(d) if d else _xdg("XDG_STATE_HOME", ".local/state") / "herdr" / "plugins" / PLUGIN_ID


def state_dir():
    """The plugin's private state directory, mode 0700 (ledger v1 contract, PLAN §3)."""
    p = state_path()
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    if p.stat().st_mode & 0o077:
        os.chmod(p, 0o700)
    return p


def config_dir():
    d = os.environ.get("HANDOFFS_CONFIG_DIR") or os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    return Path(d) if d else _xdg("XDG_CONFIG_HOME", ".config") / "herdr" / "plugins" / "config" / PLUGIN_ID


DEFAULTS = {
    # The start popup lists the newest *BRIEF*.md (any depth) and *PROMPT*.md files under <briefs_dir>/<folder>/.
    "briefs_dir": "~/handoffs",
    # Notifications: Herdr already toasts and plays sounds for blocked/done in background tabs (config [ui.toast],
    # [ui.sound]); ours add what Herdr cannot know (ACK, report, limit), so they stay silent unless it is news.
    "notify": True,
    # Glyph set of $ho_icon, the board and the tab bar: "ascii" (safe everywhere, also over SSH) or "nerd" (Nerd Font
    # codepoints nf-fa-*). Research 2026-11-16 §3.1: ASCII is the protocol fallback, Nerd Font is display sugar.
    "glyphs": "ascii",
    # $ho_icon for every agent, not only hand-offs (from Herdr's live status), so a sidebar row can use it in place
    # of Herdr's state_icon, whose glyphs are fixed. Off: an untracked pane costs no Herdr call.
    "agent_marks": False,
    "sound": {"needs_user": "none", "completed": "none", "no_ack": "request", "limited": "request",
              "no_report": "request", "gone": "none"},
    # The per-attempt observer (observer.py). All windows are measured from the idle/done transition.
    "settle_s": 20,              # debounce: an idle shorter than this is an early settle, not an end
    "stable_s": 3,               # the transcript must be unchanged this long before it is read as final
    "report_grace_s": 120,       # ACK seen: wait this long for the report file before no_report
    "followup_s": 1800,          # after no_ack/no_report, keep watching files this long for a late completion
    "tick_s": 2,                 # file-stat interval of the observer (cheap: two stat calls)
    "herdr_recheck_s": 30,       # re-read Herdr at most this often without an event (bounded recovery polling)
    "observer_spawn": True,      # the hook starts one detached observer per attempt on idle/done
}


MAX_SECONDS = 2**31 - 1


def valid_seconds(value, *, positive=False):
    return type(value) in (int, float) and 0 <= value <= MAX_SECONDS and (not positive or value > 0)


def config():
    cfg = json.loads(json.dumps(DEFAULTS))
    f = config_dir() / "config.json"
    try:
        user = json.loads(f.read_text())
    except (OSError, ValueError):
        user = {}
    if not isinstance(user, dict):
        return cfg
    for k, v in user.items():
        if k in ("tick_s", "herdr_recheck_s", "observer_max_s", "stable_s", "settle_s", "report_grace_s",
                 "followup_s", "harness_idle_poll_s") and not valid_seconds(v, positive=k == "tick_s"):
            continue
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def process_alive(pid, proc=Path("/proc")):
    """The process exists and is not a zombie (an exited child nobody reaped yet still has a /proc entry)."""
    try:
        stat = (proc / str(pid) / "stat").read_text()
    except OSError:
        return False
    return stat[stat.rfind(")") + 2:][:1] not in ("Z", "X", "")


def wait_gone(pid, proc=Path("/proc"), timeout=3.0):
    """After a SIGTERM: wait until the process is gone (a detached worker holds its lock until it exits, so one
    started right after a stop would otherwise find the lock taken and exit at once). True only on a confirmed
    exit; False when it is still running at the deadline."""
    import time
    end = time.monotonic() + timeout
    while process_alive(pid, proc) and time.monotonic() < end:
        time.sleep(0.05)
    return not process_alive(pid, proc)
