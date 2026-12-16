"""Herdr event hook and the startup refresh.

Hook events (manifest [[events]]): pane.agent_status_changed, pane.agent_detected, pane.exited, pane.closed, and
tab.closed. `herdr tab close` sends no pane event (measured live 07/11, F-P3-1), so `tab.closed` is only a trigger to
recheck the open hand-off(s) in that tab with the same rule as every event. Herdr runs one process per event with HERDR_PLUGIN_EVENT_JSON =
{"event": "pane_agent_status_changed", "data": {...}}. Events are triggers, not truth: the hook re-reads the agent
with `agent get`. A pane this plugin does not track costs one ledger read and no Herdr call; with config
"agent_marks" it also gets one `agent get` and one `pane report-metadata` ($ho_icon and $ho_lead).

With config "agent_tree"/"agent_action" (live.py) every pane event also costs one file read: a status change clears
the root action of a pane that stopped working, an exit or close deletes the pane's live file.

For a tracked pane the hook runs one observer step (status record + at most one transition). When the agent is
idle/done it starts the detached per-attempt observer, which finishes the decision without a second Herdr event.
A Herdr transport error or timeout changes nothing ("unknown"); only a not-found answer makes a hand-off `gone`.

`refresh_all` (startup hook and the refresh action) rebuilds everything from the ledger after a server restart:
it re-applies the sidebar tokens, recovers `gone` entries whose agent is in fact live, and restarts the observer of
every hand-off that is idle without a final result or whose state Herdr could not report.
"""
import contextlib
import json
import os
import sys

from . import assess, audit, display, live, observer, paths, titles
from .herdr import Herdr, HerdrError
from .ledger import Ledger

PANE_EVENTS = ("pane_agent_status_changed", "pane_agent_detected", "pane_exited", "pane_closed")


def _spawn(cfg, attempt, spawn):
    if cfg.get("observer_spawn", True):
        (spawn or observer.spawn)(attempt)
        return True
    return False


def handle_event(event, herdr=None, ledger=None, cfg=None, spawn=None):
    herdr, ledger, cfg = herdr or Herdr(), ledger or Ledger(), cfg or paths.config()
    if not isinstance(event, dict) or not isinstance(event.get("data"), dict):
        return None
    kind = event.get("event") or ""
    data = event.get("data") or {}
    if kind == "tab_closed":      # F-P3-1: recheck the hand-offs of that tab; nothing else reads tab events (IR-03)
        tab = data.get("tab_id")
        with contextlib.suppress(OSError, ValueError, TypeError):
            live.forget_tab(tab)
        res = [handle_event({"event": "pane_closed", "data": {"pane_id": e["pane"], "tab_id": tab}}, herdr, ledger,
                            cfg, spawn)
               for e in list(ledger.open_entries().values()) if tab and e.get("tab") == tab and e.get("pane")]
        return res or None
    if kind not in PANE_EVENTS:
        return None
    pane = data.get("pane_id")
    if not pane:
        return None
    try:   # optional projections: a failure here must never keep the observer below from running (M10)
        audit.record(cfg, audit.herdr_fields(kind, pane, data))
        if kind in ("pane_exited", "pane_closed"):
            live.forget(pane)
        elif kind == "pane_agent_status_changed":
            live.settle(pane, data.get("agent_status"), herdr, cfg)
    except Exception:   # noqa: BLE001 - optional projections never keep the observer below from running (M10)
        pass
    entry = ledger.by_pane(pane)
    if entry is None or entry["phase"] in assess.FINAL:
        if cfg.get("agent_marks") and kind in ("pane_agent_status_changed", "pane_agent_detected"):
            a = herdr.lookup(pane).agent   # the event has no agent name and no lifecycle fields
            st = data.get("agent_status")
            if st or a:
                return {"mark": display.mark(herdr, pane, a, cfg.get("glyphs", "ascii"), st, data.get("agent"))}
        return None
    src = {"kind": "herdr", "event": kind, "pane_id": pane, "state_seq": data.get("state_change_seq")}
    res = observer.Observer(entry["attempt"], herdr, ledger, cfg).step(read_herdr=True, source=src)
    e = res.get("entry") or entry
    if res.get("status") in ("idle", "done") and not e["closed"] and e["phase"] not in observer.STOP + assess.WAIT_FOR_PROMPT:
        res["observer"] = _spawn(cfg, e["attempt"], spawn)
    return res


def refresh_all(herdr=None, ledger=None, cfg=None, spawn=None):
    """Startup hook and the `refresh` action. Returns one result per open hand-off."""
    herdr, ledger, cfg = herdr or Herdr(), ledger or Ledger(), cfg or paths.config()
    out = []
    for entry in ledger.open_entries().values():
        if entry["phase"] in assess.FINAL:
            display.show(herdr, entry, None)
            out.append({"attempt": entry["attempt"], "phase": entry["phase"], "changed": False})
            continue
        res = observer.Observer(entry["attempt"], herdr, ledger, cfg).step(
            read_herdr=True, source={"kind": "herdr", "event": "refresh", "pane_id": entry.get("pane")})
        e = res.get("entry") or entry
        if not res.get("changed") and e["phase"] != "gone" and res.get("status"):
            display.show(herdr, e, res.get("transcript"))   # tokens do not survive a server restart
        elif e["phase"] == "gone":   # a gone agent's surviving tab: retry restoring its title (M09)
            with contextlib.suppress(HerdrError, OSError, ValueError):
                titles.sync(herdr, e)
        unknown = (res.get("pending") or "").startswith("herdr unknown")
        idle = res.get("status") in ("idle", "done")
        if (idle or unknown) and not e["closed"] and e["phase"] not in observer.STOP + assess.WAIT_FOR_PROMPT:
            res["observer"] = _spawn(cfg, e["attempt"], spawn)
        out.append({"attempt": e["attempt"], "phase": e["phase"], "changed": res.get("changed"),
                    "pending": res.get("pending"), "observer": res.get("observer", False)})
    if cfg.get("agent_marks") or live.enabled(cfg):   # tokens do not survive a restart: republish them
        tracked = {e.get("pane") for e in ledger.open_entries().values() if e["phase"] not in assess.FINAL}
        try:
            agents = herdr.agents_strict()
        except HerdrError:
            agents = None
        if agents is not None and live.enabled(cfg):   # only a well-formed listing may delete files (M12)
            with contextlib.suppress(OSError, ValueError):
                live.prune_unlisted([a["pane_id"] for a in agents if isinstance(a.get("pane_id"), str)])
        agents = agents or []
        for a in agents:
            if not a.get("pane_id"):
                continue
            if cfg.get("agent_marks") and a["pane_id"] not in tracked:
                display.mark(herdr, a["pane_id"], a, cfg.get("glyphs", "ascii"))
            with contextlib.suppress(OSError, ValueError):
                live.republish(a["pane_id"], herdr, cfg)
    with contextlib.suppress(OSError):
        live.clean_markers()   # day-old lock/tombstone files go whatever the switches say (N08)
    return out


def main():
    try:
        event = json.loads(os.environ.get("HERDR_PLUGIN_EVENT_JSON") or "{}")
    except ValueError:
        return 0
    try:
        handle_event(event)
    except HerdrError as e:
        print(f"handoffs hook: {e}", file=sys.stderr)
    return 0
