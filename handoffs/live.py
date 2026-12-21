"""Live facts the agents report through their own hooks: in-process subagents (PLG-3) and the current action (PLG-4).

Claude Code (2.1.326) and Codex (0.169) both call command hooks with one JSON object on stdin and the same fields:
`hook_event_name`, `session_id`, `agent_id`/`agent_type` (present when the event comes from a subagent or is about
one), `tool_name`/`tool_input` (PreToolUse). `bin/install-agent-hooks` registers `handoffs agent-hook` for
SubagentStart, SubagentStop, PreToolUse and Stop next to Herdr's own integration hooks. The hook runs inside the
agent's process tree, so it has the agent's HERDR_PANE_ID and HERDR_SOCKET_PATH; outside Herdr it exits at once.

State: one small JSON file per pane (`<state dir>/live/<pane>.json`, 0600, under an flock), never the hand-off
ledger, so ACK evidence and phases are untouched. Children are keyed by the agent's own `agent_id` (stable for the
child's life); a hierarchy is never inferred from names or titles. Rules (`apply`, pure):
- an event from the root agent (no agent_id) with another session_id starts a new state (new conversation);
- SubagentStart makes a running child unless that child already stopped (hooks are separate processes, so a Stop can
  land before its Start); SubagentStop makes it done, creating it if its Start was lost;
- any other event from a child marks it seen (a child whose Start was lost appears as running);
- Claude's Stop lists the session's background tasks: a running child that is no longer listed as running is done;
- PreToolUse sets the action of the root or of the child, as one word of a fixed vocabulary (`classify`): the tool
  input is read only to tell tests, builds and git from other shell commands and is never stored or shown;
- Stop from the root clears its action.
Display (`view`, pure): a running child not seen for `tree_ttl_s` is shown as stale (`unknown`), and dropped after
four times that; a done child stays visible `tree_done_s`; an action older than `action_ttl_s` is not shown.

Tokens: `$ho_sub` ("2 sub", "2 sub · 1 stale") and `$ho_action` ("editing"), reported over the socket only when the
value changed (or half its TTL passed), with a Herdr TTL so a token nobody refreshes disappears by itself (Herdr
expires tokens per key, src/metadata_tokens.rs). Config: `agent_tree` and `agent_action`, both off by default.
"""
import contextlib
import fcntl
import json
import os
import re
import select
import sys
import time

from . import paths
from .herdr import Herdr, HerdrError

SCHEMA = 1
EVENTS = ("SubagentStart", "SubagentStop", "PreToolUse", "Stop")
ACTIONS = ("reading", "editing", "testing", "building", "git", "shell", "web", "delegating", "planning", "tool")
MAX_CHILDREN = 32
OTHER_TOOLS = 8
MAX_STOPPED = 64          # ids of stopped children kept (after display retention) so a late Start cannot revive one
MAX_OLD_SESSIONS = 4      # earlier root sessions of the pane: late events from their children are ignored
BUDGET_S = 3.0            # the whole hook (lock + reports) ends within this; the hosts allow 5 s
GONE_S = 600              # a closed pane's tombstone: late events of its dying agent do not recreate the file
NOTIFICATION_TYPES = ("permission_prompt", "idle_prompt", "auth_success", "elicitation_dialog")
DEFAULTS = {"tree_ttl_s": 900, "tree_done_s": 30, "action_ttl_s": 120}

READ = {"Read", "Grep", "Glob", "LS", "NotebookRead", "view_image", "read_file", "list_dir", "grep_files",
        "ToolSearch", "ListMcpResourcesTool", "ReadMcpResourceTool", "LSP"}
EDIT = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "write_file", "edit_file"}
SHELL = {"Bash", "shell", "exec_command", "local_shell", "unified_exec", "write_stdin", "BashOutput", "Monitor",
         "PowerShell", "run_command", "manage_task"}
WEB = {"WebFetch", "WebSearch", "web_search", "web_fetch", "search_web"}
AGENT = {"Agent", "Task", "spawn_agent", "wait", "wait_agent", "close_agent", "resume_agent",
         "SendMessage", "collaborationspawn_agent", "collaborationwait_agent", "collaborationclose_agent",
         "collaborationresume_agent", "invoke_subagent", "define_subagent", "manage_subagents", "send_message",
         "swarm", "run_workflow"}   # Codex 0.169 hooks + Antigravity CLI collaboration tools
PLAN = {"TodoWrite", "update_plan", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "EnterPlanMode",
        "ExitPlanMode"}
_W = r"(?:^|[\s;&|(/])"
TEST_RE = re.compile(_W + r"(?:pytest|unittest|tox|nox|jest|vitest|mocha|ctest|"
                     r"(?:cargo|go|npm|pnpm|yarn|bun|deno|mix|dotnet|mvn|gradle)\s+(?:run\s+)?test)(?:$|[\s;&|)])")
BUILD_RE = re.compile(_W + r"(?:make|ninja|cmake|tsc|build-native|cargo\s+(?:build|check|clippy)|"
                      r"(?:go|npm|pnpm|yarn|bun)\s+(?:run\s+)?build)(?:$|[\s;&|)])")
GIT_RE = re.compile(_W + r"(?:git|gh)\s")
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]+")   # C0, C1, bidi, zero-width


def enabled(cfg):
    return bool(cfg.get("agent_tree")) or bool(cfg.get("agent_action"))


def _num(cfg, k):
    v = cfg.get(k, DEFAULTS[k])
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 2**31 - 1 else DEFAULTS[k]


def _s(v, cap=128):
    """A short control-free string, or "" (ids and agent types come from the agent; they are capped anyway)."""
    return _CTRL.sub(" ", v).strip()[:cap] if isinstance(v, str) else ""


def _command(tool_input):
    """The shell command of a tool call as one string: Claude `command`, Codex `cmd`/`command`, agy `CommandLine`."""
    if not isinstance(tool_input, dict):
        return ""
    for k in ("command", "cmd", "CommandLine"):
        v = tool_input.get(k)
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return " ".join(x for x in v if isinstance(x, str))
    return ""


def classify(tool_name, tool_input=None):
    """One word of ACTIONS for a tool call. Pure; the tool input never leaves this function."""
    t = tool_name if isinstance(tool_name, str) else ""
    if t in READ:
        return "reading"
    if t in EDIT:
        return "editing"
    if t in WEB:
        return "web"
    if t in AGENT:
        return "delegating"
    if t in PLAN:
        return "planning"
    if t in SHELL:
        c = _command(tool_input)
        if TEST_RE.search(c):
            return "testing"
        if BUILD_RE.search(c):
            return "building"
        if GIT_RE.search(c):
            return "git"
        return "shell"
    return "tool"


def agent_kind(payload):
    """"claude", "codex" or "agy" from the transcript path of a hook payload, else ""."""
    t = payload.get("transcript_path") if isinstance(payload.get("transcript_path"), str) else ""
    if not t and isinstance(payload.get("transcriptPath"), str):
        t = payload["transcriptPath"]
    return "codex" if "/.codex/" in t else "claude" if "/.claude/" in t else "agy" if "/.gemini/" in t else ""


def _normalize(ev):
    """Map an Antigravity CLI camelCase hook payload onto the Claude/Codex snake_case field names. Pure."""
    if not isinstance(ev, dict) or "hook_event_name" in ev or not isinstance(ev.get("hookEventName"), str):
        return ev
    name = ev["hookEventName"]
    conv = ev.get("conversationId") if isinstance(ev.get("conversationId"), str) else ""
    root = ev.get("rootConversationId") if isinstance(ev.get("rootConversationId"), str) else ""
    is_sub = bool(conv and root and conv != root)
    out = {"hook_event_name": "SubagentStop" if is_sub and name == "Stop" else name,
           "session_id": root if is_sub else conv}
    if is_sub:
        out["agent_id"] = conv
    if isinstance(ev.get("transcriptPath"), str):
        out["transcript_path"] = ev["transcriptPath"]
    tc = ev.get("toolCall")
    if isinstance(tc, dict):
        if "name" in tc:
            out["tool_name"] = tc["name"]
        if "args" in tc:
            out["tool_input"] = tc["args"]
    return out


def _agy_reply(payload):
    """Required JSON stdout for Antigravity CLI hooks; None for Claude/Codex (which expect empty stdout)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("hookEventName"), str):
        return None
    if payload["hookEventName"] in ("PreToolUse", "Stop"):
        return '{"decision":"allow"}'
    return "{}"


def new_state(pane, session):
    return {"v": SCHEMA, "seq": 0, "pane": pane, "session": session, "children": {}, "action": None, "reported": {}}


def _child(ev, state, start, end, now):
    return {"type": _s(ev.get("agent_type"), 40), "state": state, "start": start, "end": end, "seen": now,
            "action": None, "action_ts": None}


def _stop(st, cid, now):
    stopped = st.setdefault("stopped", {})
    stopped[cid] = now
    if len(stopped) > MAX_STOPPED:
        for k in sorted(stopped, key=lambda k: (stopped[k], k))[:len(stopped) - MAX_STOPPED]:
            del stopped[k]


def apply(state, ev, now, cfg=None):
    """The state after one hook payload `ev` at `now` (int seconds). Pure: returns a new dict.
    Only a root event (no agent_id) binds or changes the pane's session: a child may carry its own session id, and
    the first event to arrive may be a child's. A new root session keeps the previous ones (MAX_OLD_SESSIONS) so a
    late event from one of their children is ignored, and stopped child ids outlive their display (`stopped`), so a
    Start that arrives after its Stop never revives a child."""
    cfg = cfg or {}
    ev = _normalize(ev) if isinstance(ev, dict) else {}
    st = json.loads(json.dumps(state)) if state else new_state("", "")
    name = ev.get("hook_event_name") if isinstance(ev.get("hook_event_name"), str) else ""
    session = _s(ev.get("session_id"))
    child = _s(ev.get("agent_id"))
    old = [x for x in st.get("old_sessions") or [] if isinstance(x, str)]
    if not child and session:
        if st.get("session") and session != st["session"]:
            # the previous root retires; a root that comes back (A -> B -> A) is current again, not retired
            old = ([x for x in old if x not in (session, st["session"])] + [st["session"]])[-MAX_OLD_SESSIONS:]
            retired = {k: root for k, root in (st.get("retired_children") or {}).items() if root in old}
            retired.update(dict.fromkeys(st.get("children") or {}, st["session"]))
            retired.update(dict.fromkeys(st.get("stopped") or {}, st["session"]))
            st = new_state(st.get("pane", ""), session) | {"reported": st.get("reported") or {},
                                                           "seq": st.get("seq", 0), "old_sessions": old,
                                                           "retired_children": retired}
        elif not st.get("session"):
            st["session"] = session
    kids = st.setdefault("children", {})
    st["seq"] = int(st.get("seq") or 0) + 1
    if child and (session in old or (child in (st.get("retired_children") or {}) and session != st.get("session"))):
        pass   # a child of an earlier root session
    elif child:
        if child in (st.get("retired_children") or {}):
            del st["retired_children"][child]
        c = kids.get(child)
        stopped = child in (st.get("stopped") or {})
        if name == "SubagentStart":
            if c is None and not stopped:
                kids[child] = _child(ev, "running", now, None, now)
            elif c is not None and c["state"] == "running":
                c["seen"] = now
                c["type"] = c.get("type") or _s(ev.get("agent_type"), 40)
                c["start"] = c.get("start") or now
        elif name == "SubagentStop":
            if c is None and not stopped:
                kids[child] = c = _child(ev, "done", None, now, now)
            if c is not None:
                c.update(state="done", end=c.get("end") or now, seen=now, action=None, action_ts=None)
            _stop(st, child, now)
        elif not stopped:
            if c is None:
                kids[child] = c = _child(ev, "running", None, None, now)
            if c["state"] == "running":
                c["seen"] = now
                if name == "PreToolUse":
                    c["action"], c["action_ts"] = classify(ev.get("tool_name"), ev.get("tool_input")), now
    else:
        if name == "PreToolUse":
            st["action"] = {"name": classify(ev.get("tool_name"), ev.get("tool_input")), "ts": now}
        elif name == "Stop":
            st["action"] = None
            tasks = ev.get("background_tasks")
            if isinstance(tasks, list):
                running = {_s(t.get("id")) for t in tasks if isinstance(t, dict) and t.get("status") == "running"}
                for k, c in kids.items():
                    if c["state"] == "running" and k not in running:
                        c.update(state="done", end=now, action=None, action_ts=None)
                        _stop(st, k, now)
    if name == "PreToolUse":
        _note_other(st, ev.get("tool_name"))
    _prune(st, now, cfg)
    return st


def _note_other(st, tool):
    """Tool names the vocabulary does not know (classified "tool", MCP tools aside), the last OTHER_TOOLS of them,
    kept in the file only (never shown) so the vocabulary can follow new agent versions."""
    t = _s(tool, 40)
    if not t or t.startswith("mcp__") or classify(t, None) != "tool":
        return
    seen = [x for x in st.get("other_tools") or [] if isinstance(x, str) and x != t]
    st["other_tools"] = (seen + [t])[-OTHER_TOOLS:]


def _prune(st, now, cfg):
    ttl, keep = _num(cfg, "tree_ttl_s"), _num(cfg, "tree_done_s")
    kids = st.get("children") or {}
    for k in list(kids):
        c = kids[k]
        if (c["state"] == "done" and now - (c.get("end") or now) > keep) or \
                (c["state"] == "running" and now - (c.get("seen") or now) > 4 * ttl):
            del kids[k]
    if len(kids) > MAX_CHILDREN:
        for k in sorted(kids, key=lambda k: (kids[k].get("seen") or 0, k))[:len(kids) - MAX_CHILDREN]:
            del kids[k]
    stopped = st.get("stopped")
    if isinstance(stopped, dict):
        for k in [k for k, t in stopped.items() if not isinstance(t, int) or now - t > 4 * ttl]:
            del stopped[k]


def view(state, now, cfg=None):
    """What to show: {"children": [{"id", "type", "state" (running|unknown|done), "age", "action"}], "action"}.
    Pure. Children in start order (unknown starts last, then id)."""
    cfg = cfg or {}
    ttl, keep, attl = _num(cfg, "tree_ttl_s"), _num(cfg, "tree_done_s"), _num(cfg, "action_ttl_s")
    out = []
    kids = (state or {}).get("children") or {}
    for k in sorted(kids, key=lambda k: (kids[k].get("start") is None, kids[k].get("start") or 0, k)):
        c = kids[k]
        if c["state"] == "done":
            if now - (c.get("end") or now) > keep:
                continue
            s = "done"
        elif now - (c.get("seen") or now) > 4 * ttl:
            continue
        else:
            s = "running" if now - (c.get("seen") or now) <= ttl else "unknown"
        act = c.get("action") if s == "running" and c.get("action_ts") is not None and \
            now - c["action_ts"] <= attl else None
        out.append({"id": k, "type": c.get("type") or "", "state": s,
                    "age": max(0, now - (c.get("start") or c.get("seen") or now)), "action": act})
    a = (state or {}).get("action")
    action = a.get("name") if isinstance(a, dict) and now - (a.get("ts") or 0) <= attl else None
    return {"children": out, "action": action}


def mask(v, cfg):
    """A view with the disabled feature taken out: no children without agent_tree, no actions without agent_action
    (the board, status --json and the sidebar obey the same two switches)."""
    kids = v["children"] if cfg.get("agent_tree") else []
    if not cfg.get("agent_action"):
        kids = [c | {"action": None} for c in kids]
    return {"children": kids, "action": v["action"] if cfg.get("agent_action") else None}


def tokens(v, cfg):
    """{"ho_sub": text | None, "ho_action": word | None} for a view; a disabled feature's token is always None."""
    sub = None
    if cfg.get("agent_tree"):
        run = sum(1 for c in v["children"] if c["state"] == "running")
        stale = sum(1 for c in v["children"] if c["state"] == "unknown")
        parts = ([f"{run} sub"] if run else []) + ([f"{stale} stale"] if stale else [])
        sub = " · ".join(parts) or None
    return {"ho_sub": sub, "ho_action": v["action"] if cfg.get("agent_action") else None}


def deadlines(state, now, cfg):
    """When each token's current value stops being true by time alone (the evidence's own deadline): the action at
    its timestamp + action_ttl_s; the subagent text at the first running child going stale (seen + tree_ttl_s) or
    the first stale one being dropped (seen + 4 x tree_ttl_s). None when nothing is shown."""
    ttl, attl = _num(cfg, "tree_ttl_s"), _num(cfg, "action_ttl_s")
    a = (state or {}).get("action")
    act = a.get("ts") + attl if isinstance(a, dict) and isinstance(a.get("ts"), int) else None
    ends = []
    for c in ((state or {}).get("children") or {}).values():
        seen = c.get("seen") if isinstance(c.get("seen"), int) else now
        if c.get("state") == "running" and now - seen <= 4 * ttl:   # only children the shown text counts
            ends.append(seen + ttl if now - seen <= ttl else seen + 4 * ttl)
    return {"ho_sub": min(ends) if ends else None, "ho_action": act}


def window(key, cfg):
    return _num(cfg, "action_ttl_s") if key == "ho_action" else _num(cfg, "tree_ttl_s")


def due(state, toks, now, cfg, force=False):
    """The token changes to report, each as (value, expiry): a new value (or any value when `force`, or after an
    unconfirmed send, recorded as "?"); the same value again when its evidence now lasts longer than the expiry Herdr
    holds and that expiry is less than half a window away, or ends sooner than what Herdr holds; a clear only for a
    value Herdr still holds."""
    rep = (state or {}).get("reported") or {}
    ends = deadlines(state, now, cfg)
    out = {}
    for k, v in toks.items():
        r = rep.get(k) if isinstance(rep.get(k), dict) else {}
        prev = r.get("value")
        pexp = r.get("exp") if type(r.get("exp")) is int else None
        if v is None:
            if prev is not None and (pexp is None or pexp > now):
                out[k] = (None, None)
            continue
        e = ends.get(k) or now + window(k, cfg)
        if force or v != prev or pexp is None or e < pexp or (e > pexp and (pexp - now) * 2 < window(k, cfg)):
            out[k] = (v, max(e, now + 1))   # (e < pexp: the evidence now ends sooner, e.g. a shortened TTL)
    return out


# ---- files ---------------------------------------------------------------------------------------------------------

def _safe(pane):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", pane)[:120]


def live_dir(create=True):
    """`<state dir>/live`; readers pass create=False and never create directories."""
    if not create:
        return paths.state_path() / "live"
    d = paths.state_dir() / "live"
    d.mkdir(mode=0o700, exist_ok=True)
    return d


def _int_or_none(v):
    return v is None or type(v) is int


def _valid_child(c):
    return (isinstance(c, dict) and c.get("state") in ("running", "done") and isinstance(c.get("type", ""), str)
            and type(c.get("seen")) is int and (c["state"] != "done" or type(c.get("end")) is int)
            and all(_int_or_none(c.get(k)) for k in ("start", "end", "seen", "action_ts"))
            and (c.get("action") is None or isinstance(c.get("action"), str)))


def load(pane, now=None):
    """The pane's state, or None: no file, an unreadable one, another schema, or a pane closed under a recent
    tombstone. Malformed child records are dropped, so no reader trips over them (M10 of the 18/11 review)."""
    stem = _safe(pane)
    try:
        st = json.loads((live_dir(create=False) / f"{stem}.json").read_text())
    except (OSError, ValueError):
        return None
    ok = isinstance(st, dict) and type(st.get("v")) is int and st["v"] == SCHEMA and isinstance(st.get("children"), dict)
    if not ok:
        return None
    session = st.get("session") if isinstance(st.get("session"), str) else ""
    if _suppressed(stem, int(time.time()) if now is None else now, session):
        return None
    st["children"] = {k: c for k, c in st["children"].items() if isinstance(k, str) and _valid_child(c)}
    a = st.get("action")
    if a is not None and not (isinstance(a, dict) and isinstance(a.get("name"), str) and type(a.get("ts")) is int):
        st["action"] = None
    if not isinstance(st.get("reported"), dict):
        st["reported"] = {}
    return st


def _save(pane, st):
    d = live_dir()
    tmp = d / f".{_safe(pane)}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(st) + "\n")
    os.replace(tmp, d / f"{_safe(pane)}.json")


@contextlib.contextmanager
def _locked(stem, deadline):
    """The pane's flock, waited for until `deadline` (time.monotonic); yields False when it could not be had. The
    lock file is never unlinked, so every process locks the same inode."""
    path = live_dir() / f"{stem}.lock"
    while time.monotonic() < deadline:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A collector may have removed the name after open and before flock.
                same = os.path.samestat(os.fstat(fd), path.stat())
            except (BlockingIOError, FileNotFoundError):
                same = False
            if same:
                yield True
                return
        finally:
            os.close(fd)
        time.sleep(min(0.02, max(0, deadline - time.monotonic())))
    yield False


@contextlib.contextmanager
def _transaction(directory, deadline=None):
    """Serialize short filesystem transactions across both builds. Never hold this across a socket call."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if deadline is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("live state lock deadline exceeded")
                    time.sleep(min(0.01, left))
        yield
    finally:
        os.close(fd)


def _closed(stem, now, cleanup=False):
    f = live_dir(False) / f"{stem}.gone"
    try:
        marker = json.loads(f.read_text())
    except FileNotFoundError:
        return {}, {}
    except (ValueError, OSError):
        marker = None

    def fresh(t):
        return type(t) is int and -60 <= now - t <= GONE_S

    if isinstance(marker, dict) and fresh(marker.get("t")) and isinstance(marker.get("session"), str):
        def history(key):
            v = marker.get(key)
            return {k: t for k, t in v.items() if fresh(t)} if isinstance(v, dict) else {}
        sessions = history("sessions")
        sessions[marker["session"]] = marker["t"]
        return sessions, history("children")
    if cleanup:  # only under the directory lock, never from a read-only view
        f.unlink(missing_ok=True)
    return {}, {}


def _suppressed(stem, now, session):
    sessions, _ = _closed(stem, now)
    return bool(sessions) and (not session or session in sessions)


def _forget_stem(stem, now, tab=None):
    d = live_dir(False)
    if not d.is_dir():
        return
    js = d / f"{stem}.json"
    with _transaction(d):
        try:
            st = json.loads(js.read_text())
        except FileNotFoundError:
            return  # a duplicate close preserves the original tombstone
        except ValueError:
            st = {}
        if not isinstance(st, dict):
            st = {}
        if tab is not None and st.get("tab") != tab:
            return
        session = st.get("session") if isinstance(st.get("session"), str) else ""
        sessions, children = _closed(stem, now)
        sessions[session] = now
        for field in ("children", "stopped", "retired_children"):
            if isinstance(st.get(field), dict):
                children.update(dict.fromkeys(st[field], now))
        for old in st.get("old_sessions") or []:
            if isinstance(old, str):
                sessions[old] = now
        marker = {"t": now, "session": session, "sessions": sessions, "children": children}
        tmp = d / f".{stem}.{os.getpid()}.gone.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(marker, fh)
        os.replace(tmp, d / f"{stem}.gone")
        js.unlink()


def forget(pane, now=None):
    _forget_stem(_safe(pane), int(time.time()) if now is None else now)


def clean_markers(listed=None, now=None):
    d = live_dir(False)
    if not d.is_dir():
        return
    now = time.time() if now is None else now
    keep = {_safe(p) for p in listed or ()}
    for f in list(d.glob("*.lock")) + list(d.glob("*.gone")):
        with contextlib.suppress(OSError), _transaction(d):
            if f.stem in keep or (d / f"{f.stem}.json").exists() or now - f.stat().st_mtime <= 86400:
                continue
            with f.open("rb") as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                f.unlink()


def forget_tab(tab):
    """tab.closed (no pane events follow `herdr tab close`): forget every pane recorded in that tab."""
    d = live_dir(create=False)
    if not tab or not d.is_dir():
        return []
    gone = []
    for f in d.glob("*.json"):
        try:
            st = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(st, dict) and st.get("tab") == tab and isinstance(st.get("pane"), str):
            _forget_stem(f.stem, int(time.time()), tab)
            gone.append(st["pane"])
    return sorted(gone)


def prune_unlisted(listed, now=None):
    """Startup: forget the live files of panes Herdr no longer lists (closed while the plugin could not see it).
    `listed` must come from a well-formed agent list (Herdr.agents_strict)."""
    d = live_dir(create=False)
    if not d.is_dir():
        return []
    now = int(time.time()) if now is None else now
    keep = {_safe(p) for p in listed}
    gone = []
    for f in sorted(d.glob("*.json")):
        if not f.name.startswith(".") and f.stem not in keep:
            _forget_stem(f.stem, now)
            gone.append(f.stem)
    clean_markers(listed, now)
    return gone


def update(pane, fn, herdr, cfg, now, force=False, deadline=None, session=None, child=None):
    """Under the pane's lock: state = fn(state), then report the due tokens and record each one that Herdr
    accepted. Everything ends by `deadline` (default BUDGET_S from now): no lock in time = nothing changes; a key
    with no time left is not sent; a send that failed is recorded as "?" so the next update sends it again (or
    clears it). A closed pane's tombstone makes it a no-op. Returns {key: value} of the accepted reports."""
    deadline = time.monotonic() + BUDGET_S if deadline is None else deadline
    stem = _safe(pane)
    with _locked(stem, deadline) as mine:
        if not mine:
            return {}
        d = live_dir()
        with _transaction(d, deadline):
            current = load(pane, now)
            closed, children = _closed(stem, now, cleanup=True)
            if (session is not None and closed
                    and (not session or session in closed or (child and (child in children or current is None)))):
                return {}
            st = fn(current)
            if st is None:
                return {}
            st["pane"] = pane
            changes = due(st, tokens(view(st, now, cfg), cfg), now, cfg, force)
            rep = st.setdefault("reported", {})
            for key, (_, expiry) in changes.items():
                previous = rep.get(key)
                pexp = previous.get("exp") if isinstance(previous, dict) else 0
                rep[key] = {"value": "?", "ts": now, "exp": max(pexp, expiry or 0) if type(pexp) is int else None}
            # Publish the identity before RPC so even the first in-flight hook can be closed.
            _save(pane, st)
        if not changes:
            return {}
        sent = {}
        for k, (v, exp) in changes.items():
            left = deadline - time.monotonic()
            if left < 0.05:
                break
            try:
                herdr.report_socket(pane, {k: v}, (exp - now) * 1000 if v is not None else None,
                                    timeout=min(2.0, left))
                rep[k] = {"value": v, "ts": now, "exp": exp if v is not None else now}
                sent[k] = v
            except (HerdrError, OSError, ValueError):
                pass  # the durable pending record already covers a failed or interrupted send
        with _transaction(d, deadline):
            if (d / f"{stem}.json").exists():  # only close can remove it while we hold the pane lock
                _save(pane, st)
        return sent


def handle(payload, env=None, herdr=None, cfg=None, now=None, deadline=None):
    """`handoffs agent-hook`: one hook payload from Claude, Codex or agy. Never fails the agent: returns a dict."""
    env = os.environ if env is None else env
    pane, sock = env.get("HERDR_PANE_ID"), env.get("HERDR_SOCKET_PATH")
    if env.get("HERDR_ENV") != "1" or not pane or not sock:
        return {"skipped": "not in a Herdr pane"}
    payload = _normalize(payload)
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in EVENTS + ("Notification",):
        return {"skipped": "event"}
    cfg = cfg if cfg is not None else paths.config()
    if payload["hook_event_name"] == "Notification":   # PLG-7: Claude's own notification, fixed vocabulary only
        from . import audit
        t = payload.get("notification_type")
        audit.record(cfg, {"src": "native", "pane": audit.pane_field(pane), "agent": agent_kind(payload),
                           "type": t if t in NOTIFICATION_TYPES else "other"})
        return {"pane": pane, "event": "Notification"}
    if not enabled(cfg):
        return {"skipped": "off"}
    herdr = herdr or Herdr(socket_path=sock)
    now = int(time.time()) if now is None else now
    tab = env.get("HERDR_TAB_ID") or None

    def fn(st):
        st = apply(st or new_state(pane, ""), payload, now, cfg)
        if tab:
            st["tab"] = tab   # `herdr tab close` sends only tab.closed: forget_tab finds the file by it
        return st
    changes = update(pane, fn, herdr, cfg, now, deadline=deadline, session=_s(payload.get("session_id")),
                     child=_s(payload.get("agent_id")))
    return {"pane": pane, "event": payload["hook_event_name"], "reported": changes}


def settle(pane, status, herdr, cfg, now=None):
    """Herdr says the pane's agent is no longer working (plugin event hook): its turn is over, so the root action is
    cleared and the subagent token re-evaluated (a child can go stale without any event). No file: nothing to do."""
    if not enabled(cfg) or status == "working" or load(pane) is None:
        return {}
    now = int(time.time()) if now is None else now

    def fn(st):
        if st is None:
            return None
        st = json.loads(json.dumps(st))
        st["action"] = None
        return st
    return update(pane, fn, herdr, cfg, now)


def republish(pane, herdr, cfg, now=None):
    """Startup: Herdr's tokens do not survive a server restart; report the current values again."""
    if not enabled(cfg) or load(pane) is None:
        return {}
    now = int(time.time()) if now is None else now
    return update(pane, lambda st: st, herdr, cfg, now, force=True)


def main(stdin=None, env=None):
    """The hook's entry point: outside a Herdr pane the payload is read and dropped unparsed (the agent writes it in
    full); inside, nothing that goes wrong reaches the agent."""
    env = os.environ if env is None else env
    deadline = time.monotonic() + BUDGET_S
    try:
        if stdin is not None:
            text = stdin.read()
        else:
            fd = sys.stdin.fileno()
            text = bytearray()
            while (left := deadline - time.monotonic()) > 0 and select.select([fd], [], [], left)[0]:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                text.extend(chunk)
            else:
                return 0
    except Exception:   # noqa: BLE001 - a hook never fails its agent
        return 0
    payload = None
    try:
        payload = json.loads(text or "{}")
    except Exception:   # noqa: BLE001
        payload = None
    reply = _agy_reply(payload)
    if env.get("HERDR_ENV") == "1" and env.get("HERDR_PANE_ID") and env.get("HERDR_SOCKET_PATH") and payload is not None:
        with contextlib.suppress(Exception):
            handle(payload, env, deadline=deadline)
    if reply is not None:
        print(reply)
    return 0
