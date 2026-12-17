"""Test doubles: a fake `herdr` CLI (a subprocess.run replacement with state), a fake Herdr socket server, and
transcript fixtures in the formats read on this machine (Claude Code JSONL, Codex CLI 0.167.0 rollouts).
No test touches a live Herdr: Herdr() is always built with runner=FakeHerdr() and a temp socket path."""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import queue
from pathlib import Path


class FakeHerdr:
    """Emulates the 0.9.1 CLI commands the plugin uses. `calls` records every argv (without the binary).
    Errors follow 0.9.1: exit 1 with {"id", "error": {"code", "message"}} on stderr. `fail` makes the next N calls of
    one "group cmd" fail like a transport problem (no JSON, or a timeout), e.g. fail["agent get"] = 2."""

    def __init__(self):
        self.agents = {}      # pane_id -> agent record (agent list/get shape)
        self.screens = {}     # pane_id -> {"visible": str, "recent": str, "recent-unwrapped": str}
        self.calls = []
        self.tabs = {}        # tab_id -> label (tabs created through `tab create`)
        self.panes_extra = []  # extra panes [{pane_id, tab_id, workspace_id}] (e.g. a split the person added)
        self.next = 1
        self.start_result = "ok"   # "ok" | "blocked" | "fail"
        self.plugins = []
        self.fail = {}        # "group cmd" -> remaining transport failures
        self.fail_mode = "refused"   # "refused" (non-JSON stderr) | "timeout" | "server_unavailable"
        self.seq = 0

    def state(self):
        return {k: getattr(self, k) for k in ("agents", "screens", "calls", "tabs", "panes_extra", "next",
                                               "start_result", "plugins", "fail", "fail_mode", "seq")}

    def load(self, st):
        for k, v in st.items():
            setattr(self, k, v)
        return self

    def add_agent(self, pane, name=None, kind="codex", status="working", session=None, cwd="/w", tab=None):
        self.seq += 1
        self.agents[pane] = {"pane_id": pane, "name": name, "agent": kind, "agent_status": status, "cwd": cwd,
                             "state_change_seq": self.seq,
                             "tab_id": tab or pane.replace(":p", ":t"), "workspace_id": pane.split(":")[0],
                             **({"agent_session": {"agent": kind, "kind": "id", "value": session}} if session else {})}
        return self.agents[pane]

    def _find(self, target):
        if target in self.agents:
            return self.agents[target]
        for a in self.agents.values():
            if a.get("name") == target:
                return a
        return None

    def set_status(self, pane, status):
        self.seq += 1
        self.agents[pane]["agent_status"] = status
        self.agents[pane]["state_change_seq"] = self.seq

    def tab_panes(self, tab):
        return [a["pane_id"] for a in self.agents.values() if a.get("tab_id") == tab] + \
            [p["pane_id"] for p in self.panes_extra if p.get("tab_id") == tab]

    def __call__(self, argv, capture_output=True, text=True, timeout=None):
        args = [str(a) for a in argv[1:]]
        self.calls.append(args)
        ok = lambda obj: subprocess.CompletedProcess(argv, 0, json.dumps(obj) if not isinstance(obj, str) else obj, "")
        err = lambda code: subprocess.CompletedProcess(argv, 1, "", json.dumps(
            {"id": "cli", "error": {"code": code, "message": code}}))
        g, c = (args + ["", ""])[:2]
        key = f"{g} {c}"
        if self.fail.get(key):
            self.fail[key] -= 1
            if self.fail_mode == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout or 15)
            if self.fail_mode == "server_unavailable":
                return err("server_unavailable")
            return subprocess.CompletedProcess(argv, 1, "", "error: herdr server is not running (connection refused)")
        if g == "agent" and c == "list":
            return ok({"id": "cli", "result": {"agents": list(self.agents.values()), "type": "agent_list"}})
        if g == "agent" and c == "get":
            a = self._find(args[2])
            return ok({"result": {"agent": a, "type": "agent_info"}}) if a else err("agent_not_found")
        if g == "agent" and c == "read":
            a = self._find(args[2])
            src = args[args.index("--source") + 1] if "--source" in args else "recent"
            return ok(self.screens.get(a["pane_id"], {}).get(src, "")) if a else err("agent_not_found")
        if g == "agent" and c in ("focus", "prompt"):
            return ok({"result": {"type": "ok"}}) if self._find(args[2]) else err("agent_not_found")
        if g == "agent" and c == "start":
            pane = args[args.index("--pane") + 1]
            if self.start_result == "fail":
                return err("agent_start_failed")
            st = "blocked" if self.start_result == "blocked" else "idle"
            tab = next((t for t, lab in self.tabs.items() if t.split(":t")[-1] == pane.split(":p")[-1]), None)
            self.add_agent(pane, name=args[2], kind=args[args.index("--kind") + 1], status=st, tab=tab)
            return err("agent_not_ready") if st == "blocked" else ok({"result": {"type": "agent_started"}})
        if g == "tab" and c == "create":
            n = self.next
            self.next += 1
            ws = args[args.index("--workspace") + 1]
            tab, pane = f"{ws}:t{n}", f"{ws}:p{n}"
            self.tabs[tab] = args[args.index("--label") + 1]
            return ok({"result": {"tab": {"tab_id": tab}, "root_pane": {"pane_id": pane}}})
        if g == "tab" and c == "get":
            t = args[2]
            if t not in self.tabs and not self.tab_panes(t):
                return err("tab_not_found")
            return ok({"result": {"type": "tab_info", "tab": {
                "tab_id": t, "workspace_id": t.split(":")[0], "label": self.tabs.get(t, ""),
                "pane_count": len(self.tab_panes(t)) or 1}}})
        if g == "tab" and c == "rename":
            if args[2] not in self.tabs and not self.tab_panes(args[2]):
                return err("tab_not_found")
            self.tabs[args[2]] = " ".join(args[3:])
            return ok({"result": {"type": "ok"}})
        if g == "tab" and c in ("close", "focus"):
            if c == "close":
                self.tabs.pop(args[2], None)
                for p, a in list(self.agents.items()):
                    if a.get("tab_id") == args[2]:
                        del self.agents[p]
            return ok({"result": {"type": "ok"}})
        if g == "pane" and c == "list":
            return ok({"result": {"panes": self.panes_extra}})
        if g in ("pane", "workspace") and c == "report-metadata":
            return ok({"result": {"type": "ok"}})
        if g == "notification":
            return ok({"result": {"type": "ok"}})
        if g == "plugin" and c == "list":
            return ok({"result": {"plugins": self.plugins, "type": "plugin_list"}})
        if g == "plugin" and c == "pane":
            return ok({"result": {"type": "ok"}})
        return subprocess.CompletedProcess(argv, 2, "", f"fake herdr: unhandled {args}")

    def of(self, group, cmd):
        return [c for c in self.calls if c[:2] == [group, cmd]]


class FakeSocket:
    """A Unix socket that answers events.subscribe with an ack and then the queued events, and any other method
    with {"result": {...}}. `requests` records what it received."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="fake-herdr-")
        self.path = os.path.join(self.dir, "herdr.sock")
        self.events = queue.Queue()
        self.requests = []
        self.agents = []          # what agent.list answers (the spinner)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(8)
        self.alive = True
        threading.Thread(target=self._loop, daemon=True).start()

    def push(self, pane, status):
        self.events.put({"event": "pane.agent_status_changed",
                         "data": {"pane_id": pane, "workspace_id": pane.split(":")[0], "agent_status": status}})

    def _loop(self):
        while self.alive:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn:
            f = conn.makefile("rwb")
            line = f.readline()
            if not line:
                return
            req = json.loads(line)
            self.requests.append(req)
            if req["method"] == "events.subscribe":
                f.write(json.dumps({"id": req["id"], "result": {"type": "subscription_started"}}).encode() + b"\n")
                f.flush()
                while self.alive:
                    try:
                        ev = self.events.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if ev is None:
                        return   # stream end (server restart)
                    try:
                        f.write(json.dumps(ev).encode() + b"\n")
                        f.flush()
                    except OSError:
                        return
            elif req["method"] == "agent.list":
                f.write(json.dumps({"id": req["id"], "result": {"type": "agent_list", "agents": self.agents}}).encode()
                        + b"\n")
                f.flush()
            else:
                f.write(json.dumps({"id": req["id"], "result": {"type": "agent_view", "active": True}}).encode() + b"\n")
                f.flush()

    def close(self):
        self.alive = False
        self.srv.close()
        shutil.rmtree(self.dir, ignore_errors=True)   # the socket's temp dir (1753 were left in /tmp before 17/12)


# ---- transcript fixtures ------------------------------------------------------------------------------------------

def claude_transcript(root, cwd, session, replies, sub=None, prompt="go", prompt_t=None):
    """replies: [(iso time, text or None, usage dict, msg id)]. Writes <root>/<slug>/<session>.jsonl. The first
    record is the user's prompt (which, for a hand-off, contains the ACK text)."""
    slug = "".join(ch if ch.isalnum() else "-" for ch in cwd)
    d = Path(root) / slug
    d.mkdir(parents=True, exist_ok=True)
    t0 = prompt_t or (replies[0][0] if replies else "2026-11-07T10:00:00.000Z")
    lines = [{"type": "user", "timestamp": t0, "message": {"role": "user", "content": prompt}}]
    for t, text, usage, mid in replies:
        content = [{"type": "text", "text": text}] if text else [{"type": "tool_use", "id": "x", "name": "Bash"}]
        lines.append({"type": "assistant", "timestamp": t, "uuid": mid + t,
                      "message": {"id": mid, "model": "claude-opus-5-5", "content": content, "usage": usage}})
    p = d / f"{session}.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    if sub:
        sd = d / session / "subagents"
        sd.mkdir(parents=True)
        (sd / "a.jsonl").write_text("\n".join(json.dumps(x) for x in sub) + "\n")
    return p


def codex_rollout(root, session, cwd, started, *, reply=None, limit_error=False, used=(53.0, 69.0),
                  resets=(1794040288, 1794106544), out_tokens=49351, day="2026/11/07", prompt=None, end=None):
    d = Path(root) / day
    d.mkdir(parents=True, exist_ok=True)
    recs = [
        {"timestamp": started, "type": "session_meta", "payload": {"id": session, "timestamp": started, "cwd": cwd}},
        {"timestamp": started, "type": "turn_context", "payload": {"model": "gpt-5.6-sol", "effort": "high"}},
        {"timestamp": started, "type": "event_msg", "payload": {"type": "task_started"}},
        *([{"timestamp": started, "type": "event_msg", "payload": {"type": "user_message", "message": prompt}}]
          if prompt else []),
        {"timestamp": started, "type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 13459474, "cached_input_tokens": 13157376,
                                  "output_tokens": out_tokens}, "model_context_window": 258400},
            "rate_limits": {"limit_id": "codex", "primary": {"used_percent": used[0], "window_minutes": 300,
                                                             "resets_at": resets[0]},
                            "secondary": {"used_percent": used[1], "window_minutes": 10080,
                                          "resets_at": resets[1]}}}},
    ]
    end = end or (started.replace(":00.", ":21.") if ":00." in started else started)
    if limit_error:
        recs.append({"timestamp": end, "type": "event_msg", "payload": {
            "type": "task_complete", "last_agent_message": None,
            "error": {"message": "You've hit your usage limit. ... try again at 4:57 PM.",
                      "codex_error_info": "usage_limit_exceeded"}}})
    elif reply is not None:
        recs.append({"timestamp": end, "type": "event_msg",
                     "payload": {"type": "task_complete", "last_agent_message": reply}})
    p = d / f"rollout-{started[:19].replace(':', '-')}-{session}.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    return p


def agy_transcript(root, session, steps, prompt="go", prompt_t=None):
    """steps: [(iso time, content or None, input_tokens, cache_read_tokens, output_tokens, model)].
    Writes <root>/<session>/.system_generated/logs/transcript.jsonl."""
    d = Path(root) / session / ".system_generated" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    t0 = prompt_t or (steps[0][0] if steps else "2026-12-13T10:00:00Z")
    recs = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": t0, "content": prompt}]
    for i, (t, content, inp, cache, out, model) in enumerate(steps, 1):
        rec = {"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
               "created_at": t, "model": model, "input_tokens": inp, "cache_read_tokens": cache,
               "output_tokens": out}
        if content is not None:
            rec["content"] = content
        recs.append(rec)
    p = d / "transcript.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    return p
