"""The only module that talks to Herdr: the CLI (HERDR_BIN_PATH) for ordinary calls, the socket for the two things
the 0.9.1 CLI does not wrap (agent.view.set/clear) and for event subscriptions.

Every method is a thin wrapper over a documented 0.9.1 command (`herdr <group>` help, docs/socket-api). Tests pass a
`runner` (fake subprocess.run) and a socket path served by tests/fakes.py, so nothing here needs a live Herdr.
"""
import json
import os
import socket
import subprocess
import time

from . import SOURCE


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("socket deadline exceeded")
    return left


class HerdrError(RuntimeError):
    """A failed Herdr call. `code` is the server's error code when it answered with one (JSON on stderr, e.g.
    agent_not_found); None means the call itself failed (no server, timeout, unparsable output): state unknown."""

    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


# Codes that prove the target does not exist (Herdr 0.9.1 src/app/agents.rs, src/app/api/*.rs). Any other failure,
# including server_unavailable, a timeout or a missing socket, is "unknown": retry later, never "gone".
GONE_CODES = {"agent_not_found", "agent_pane_not_found", "agent_name_not_found", "pane_not_found", "tab_not_found",
              "target_pane_not_found", "not_found"}


def _error_code(text):
    try:
        err = json.loads(text or "").get("error") or {}
    except (ValueError, AttributeError):
        return None
    return err.get("code") if isinstance(err, dict) else None


class Lookup:
    """Result of an identity read: state is "live" (agent is the record), "gone" (Herdr says it does not exist) or
    "unknown" (Herdr could not be asked: transport error, timeout, other server error). A plain class on purpose:
    equality and hashing by identity, and no dataclasses import on the status line's path."""

    def __init__(self, state: str, agent: dict | None = None, error: str | None = None):
        self.state, self.agent, self.error = state, agent, error

    def __repr__(self):
        return f"Lookup({self.state!r}, {self.agent!r}, {self.error!r})"


class Subscription:
    """Keep unfinished lines across socket timeouts, including bytes received with the ack."""

    def __init__(self, sock):
        self.sock = sock
        self.pending = bytearray()

    def close(self):
        self.sock.close()

    def readline(self):
        while b"\n" not in self.pending:
            chunk = self.sock.recv(8192)
            if not chunk:
                return b""
            self.pending.extend(chunk)
        end = self.pending.index(b"\n") + 1
        line = self.pending[:end]
        del self.pending[:end]
        return line

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            line = self.readline()
            if not line:
                self.close()
                raise StopIteration
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                return event


class Herdr:
    def __init__(self, bin_path=None, runner=None, socket_path=None):
        self.bin = bin_path or os.environ.get("HERDR_BIN_PATH") or "herdr"
        self.runner = runner or subprocess.run
        self.socket_path = socket_path or os.environ.get("HERDR_SOCKET_PATH")

    # ---- CLI ------------------------------------------------------------------------------------------------------

    def run(self, *args, timeout=15, check=True):
        """Run `herdr ARGS`; return parsed JSON (dict) or the raw text. Server errors are JSON on stderr, exit 1."""
        try:
            p = self.runner([self.bin, *map(str, args)], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HerdrError(f"herdr {' '.join(map(str, args))}: {e}") from e
        if p.returncode != 0:
            if check:
                text = (p.stderr or p.stdout or f"exit {p.returncode}").strip()
                raise HerdrError(text[:400], code=_error_code(text))
            return None
        out = (p.stdout or "").strip()
        try:
            return json.loads(out) if out else {}
        except ValueError:
            return out

    def agents(self):
        r = self.run("agent", "list")
        return ((r or {}).get("result") or {}).get("agents", []) if isinstance(r, dict) else []

    def agents_strict(self):
        """agent list for a destructive reconciliation (startup prune): only a well-formed answer counts; anything
        else (no result, no agents array, a non-object entry) is HerdrError, never an empty list."""
        r = self.run("agent", "list")
        res = r.get("result") if isinstance(r, dict) else None
        ags = res.get("agents") if isinstance(res, dict) else None
        if not isinstance(ags, list) or not all(isinstance(a, dict) and isinstance(a.get("pane_id"), str)
                                                and a["pane_id"].strip() and a["pane_id"] == a["pane_id"].strip() for a in ags):
            raise HerdrError("agent list: malformed answer")   # every row must name its pane (M12)
        return ags

    def lookup(self, target):
        """agent get, three-valued (see Lookup). Only a not-found code from the server means gone."""
        try:
            r = self.run("agent", "get", target)
        except HerdrError as e:
            return Lookup("gone" if e.code in GONE_CODES else "unknown", error=str(e))
        res = ((r or {}).get("result") or {}) if isinstance(r, dict) else {}
        a = res.get("agent") or (res if res.get("pane_id") else None)
        return Lookup("live", a) if a else Lookup("unknown", error="agent get: no agent record in the reply")

    def agent(self, target):
        """agent get; None when the agent is not live or Herdr cannot say (callers that only display)."""
        return self.lookup(target).agent

    def tab_get(self, tab_id):
        """tab get, three-valued like lookup(); the record is TabInfo (tab_id, workspace_id, pane_count, ...)."""
        try:
            r = self.run("tab", "get", tab_id)
        except HerdrError as e:
            return Lookup("gone" if e.code in GONE_CODES else "unknown", error=str(e))
        res = ((r or {}).get("result") or {}) if isinstance(r, dict) else {}
        t = res.get("tab") or (res if res.get("tab_id") else None)
        return Lookup("live", t) if t else Lookup("unknown", error="tab get: no tab record in the reply")

    def read(self, target, source="recent", lines=80):
        r = self.run("agent", "read", target, "--source", source, "--lines", lines, check=False)
        if isinstance(r, dict):   # JSON envelope: result.text (tolerate shapes)
            res = r.get("result") or {}
            return res.get("text") or res.get("content") or ""
        return r or ""

    def focus(self, target):
        return self.run("agent", "focus", target)

    def tab_create(self, workspace, cwd, label):
        r = self.run("tab", "create", "--workspace", workspace, "--cwd", cwd, "--label", label, "--no-focus")
        res = r["result"]
        return res["tab"]["tab_id"], res["root_pane"]["pane_id"]

    def tab_close(self, tab_id):
        return self.run("tab", "close", tab_id)

    def tab_rename(self, tab_id, label):
        return self.run("tab", "rename", tab_id, label)

    def agent_start(self, name, kind, pane, native_args=(), timeout_ms=60000):
        args = ["agent", "start", name, "--kind", kind, "--pane", pane, "--timeout", timeout_ms]
        if native_args:
            args += ["--", *native_args]
        try:   # agent_not_ready (blocked at startup, e.g. the trust dialog) is an error with the name still usable
            return self.run(*args, timeout=timeout_ms / 1000 + 10)
        except HerdrError as e:
            return {"error": str(e)}

    def agent_prompt(self, target, text):
        return self.run("agent", "prompt", target, text)

    def report_metadata(self, pane_id, tokens=None, clear=(), state_labels=None, agent=None, ttl_ms=None):
        args = ["pane", "report-metadata", pane_id, "--source", SOURCE]
        if agent:
            args += ["--agent", agent]
        for k, v in (tokens or {}).items():
            args += ["--token", f"{k}={v}"]
        for k in clear:
            args += ["--clear-token", k]
        for k, v in (state_labels or {}).items():
            args += ["--state-label", f"{k}={v}"]
        if ttl_ms:
            args += ["--ttl-ms", ttl_ms]
        return self.run(*args, check=False)

    def notify(self, title, body=None, sound="none"):
        args = ["notification", "show", title[:80]]
        if body:
            args += ["--body", body[:300]]
        args += ["--sound", sound]
        return self.run(*args, check=False)

    # ---- socket ---------------------------------------------------------------------------------------------------

    def _connect(self, timeout):
        if not self.socket_path:
            raise HerdrError("no HERDR_SOCKET_PATH")
        deadline = time.monotonic() + timeout
        while True:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.settimeout(_remaining(deadline))
                s.connect(self.socket_path)
                return s
            except BlockingIOError:
                s.close()
                time.sleep(min(0.01, _remaining(deadline)))
            except BaseException:
                s.close()
                raise

    def call(self, method, params, timeout=10):
        """One newline-delimited JSON exchange under a single deadline."""
        deadline = time.monotonic() + timeout
        with self._connect(_remaining(deadline)) as s:
            req = json.dumps({"id": f"handoffs:{method}", "method": method, "params": params})
            s.settimeout(_remaining(deadline))
            s.sendall((req + "\n").encode())
            line = bytearray()
            while True:
                s.settimeout(_remaining(deadline))
                chunk = s.recv(8192)
                if not chunk:
                    raise HerdrError(f"{method}: incomplete reply")
                data, newline, _ = chunk.partition(b"\n")
                line.extend(data)
                if newline:
                    break
        try:
            msg = json.loads(line)
        except ValueError as e:
            raise HerdrError(f"{method}: unparsable reply") from e
        if not isinstance(msg, dict):
            raise HerdrError(f"{method}: unparsable reply")
        if "error" in msg:
            raise HerdrError(f"{method}: {msg['error']}")
        if "result" not in msg:
            raise HerdrError(f"{method}: reply without a result")
        return msg["result"]

    def agents_socket(self, timeout=3):
        """agent list over the socket (the spinner's per-frame read: no process per frame)."""
        return (self.call("agent.list", {}, timeout=timeout) or {}).get("agents") or []

    def report_socket(self, pane_id, tokens, ttl_ms=None, timeout=3):
        """pane report-metadata over the socket; merges with the pane's other tokens of this source. A value None
        clears that token; `ttl_ms` makes Herdr expire the reported tokens by itself (per token)."""
        params = {"pane_id": pane_id, "source": SOURCE, "tokens": tokens}
        if ttl_ms:
            params["ttl_ms"] = ttl_ms
        return self.call("pane.report_metadata", params, timeout=timeout)

    def subscribe(self, subscriptions, timeout=None):
        """Yield event envelopes ({"event": ..., "data": {...}}) from events.subscribe. The first line is the ack.
        `timeout` bounds the wait for each line (socket.timeout propagates so callers can do housekeeping)."""
        s = self._connect(10)
        stream = Subscription(s)
        try:
            s.sendall((json.dumps({"id": "handoffs:sub", "method": "events.subscribe",
                                   "params": {"subscriptions": subscriptions}}) + "\n").encode())
            ack = json.loads(stream.readline())
            if not isinstance(ack, dict) or "error" in ack or "result" not in ack:
                raise HerdrError("events.subscribe: invalid acknowledgement")
            s.settimeout(timeout)
            return stream
        except ValueError as exc:
            stream.close()
            raise HerdrError("events.subscribe: invalid acknowledgement") from exc
        except BaseException:
            stream.close()
            raise

    def view_set(self, label="hand-offs"):
        """Agent panel: delegates this plugin tracks, plus anything blocked, attention first (agent.view.set)."""
        return self.call("agent.view.set", {
            "source": SOURCE, "label": label,
            "filter": {"op": "any", "filters": [
                {"op": "exists", "field": {"token": "ho_attempt"}},
                {"op": "in", "field": "status", "values": ["blocked"]},
            ]},
            "sort": [{"field": "attention", "order": "desc"}, {"field": "state_change_seq", "order": "desc"}],
        })

    def view_clear(self):
        return self.call("agent.view.clear", {"source": SOURCE})
