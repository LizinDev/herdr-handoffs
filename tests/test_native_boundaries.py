"""test_boundaries.py for the native build: what the plugin must never do, checked on the Rust source (rust/src) and
by running every observing command of the binary against the recording fake herdr (tests/fake_herdr_cli.py).

The named actions and the only functions allowed to reach them (as in the Python package):
    agent prompt  actions::send  <- actions::start, actions::prompt_pending
    tab close     actions::close
    agent start / tab create   actions::start
No path sends keys or text into a pane, answers an approval, issues or consumes the GPU go-ahead, runs a launcher or
opens a TCP socket. Processes start only from herdr::run_capture, main::spawn_detached and board::run_less."""
import json
import os
import re
import subprocess
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

from tests.test_boundaries import FORBIDDEN, HERDR_VERBS

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "rust" / "src"
BIN = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")
FAKE = Path(__file__).resolve().parent / "fake_herdr_cli.py"
STRING = re.compile(r'r#"(?:.|\n)*?"#|"(?:\\.|[^"\\])*"')
FN = re.compile(r"^\s*(?:pub(?:\(crate\))?\s+)?fn\s+(\w+)", re.MULTILINE)


def code(path):
    """Source without comments (// and //! lines; there are no block comments in rust/src)."""
    out = []
    for line in path.read_text().splitlines():
        s, i, in_str = [], 0, False
        while i < len(line):
            c = line[i]
            if c == '"' and (i == 0 or line[i - 1] != "\\"):
                in_str = not in_str
            if not in_str and line.startswith("//", i):
                break
            s.append(c)
            i += 1
        out.append("".join(s))
    return "\n".join(out)


def literals(path):
    return [m.group(0) for m in STRING.finditer(code(path))]


def callers(pattern):
    """{"module.function"} that contain a call matching `pattern` (definitions excluded)."""
    found = set()
    for f in SRC.glob("*.rs"):
        src = code(f)
        fns = [(m.start(), m.group(1)) for m in FN.finditer(src)]
        for m in re.finditer(pattern, src):
            line = src[src.rfind("\n", 0, m.start()) + 1:src.find("\n", m.start())]
            if re.search(r"\bfn\s", line):
                continue
            owner = [n for pos, n in fns if pos <= m.start()]
            found.add(f"{f.stem}.{owner[-1] if owner else '?'}")
    return found


class Source(unittest.TestCase):
    def test_no_forbidden_strings_in_code(self):
        for f in sorted(SRC.glob("*.rs")):
            for s in literals(f):
                for bad, why in FORBIDDEN.items():
                    self.assertNotIn(bad, s, f"{f.name}: {why}: {s}")

    def test_no_network(self):
        for f in SRC.glob("*.rs"):
            src = code(f)
            for bad in ("TcpStream", "TcpListener", "UdpSocket", "std::net", "ToSocketAddrs", "AF_INET"):
                self.assertNotIn(bad, src, f.name)

    def test_herdr_cli_verbs_are_an_allowlist(self):
        src = code(SRC / "herdr.rs")
        groups = "agent|tab|pane|workspace|notification|plugin|server|session|worktree"
        seen = set(re.findall(rf'"({groups})"(?:\.into\(\))?\s*,\s*"([a-z-]+)"', src))
        self.assertTrue(seen, "no verbs found: the pattern is stale")
        self.assertTrue(seen <= set(HERDR_VERBS), seen - set(HERDR_VERBS))
        self.assertEqual(set(re.findall(r'self\.call(?:_timeout)?\(\s*"([^"]+)"', src)),
                         {"agent.view.set", "agent.view.clear", "agent.list", "pane.report_metadata"})   # + spinner

    def test_mutating_herdr_calls_only_from_the_named_actions(self):
        self.assertEqual(callers(r"\.agent_prompt\("), {"actions.send"})
        self.assertEqual(callers(r"\.tab_close\("), {"actions.close"})
        self.assertEqual(callers(r"\.agent_start\("), {"actions.start"})
        self.assertEqual(callers(r"\.tab_create\("), {"actions.start"})
        self.assertEqual(callers(r"\.tab_rename\("), {"titles.sync_locked"})
        self.assertEqual(callers(r"\bsend\(ledger"), {"actions.start", "actions.prompt_pending"})

    def test_processes_only_from_known_places(self):
        self.assertEqual(callers(r"Command::new\("),
                         {"herdr.run_capture", "main.spawn_detached", "board.run_less"})
        self.assertEqual(callers(r"\.exec\(\)"), set())
        self.assertEqual(callers(r"libc::(fork|execv\w*|system|popen)\b"), set())
        self.assertEqual(callers(r"\brun_capture\("), {"herdr.run_t"})
        self.assertEqual(callers(r"\bspawn_detached\("),
                         {"observer.spawn", "spin.spawn"})
        obs = code(SRC / "observer.rs")
        self.assertIn('spawn_detached(&["observe", attempt])', obs)   # the detached process is the observer
        self.assertIn('spawn_detached(&["spinner"])', code(SRC / "spin.rs"))     # the spinner, nothing else

    def test_no_exec_and_no_go_ahead(self):
        src = "\n".join(code(f) for f in SRC.glob("*.rs"))
        self.assertNotRegex(src, r"\b(issue|consume)(_digest)?\s*\(")
        self.assertNotIn("goahead.py", src)

    def test_few_pinned_dependencies(self):
        cargo = tomllib.loads((ROOT / "rust" / "Cargo.toml").read_text())
        manifest = tomllib.loads((ROOT / "herdr-plugin.toml").read_text())
        self.assertEqual(cargo["package"]["version"], manifest["version"])
        deps = cargo["dependencies"]
        self.assertEqual(set(deps), {"serde_json", "regex", "libc", "serde"})
        for name, spec in deps.items():
            v = spec if isinstance(spec, str) else spec["version"]
            self.assertTrue(v.startswith("="), f"{name} is not pinned exactly: {v}")
        lock = tomllib.loads((ROOT / "rust" / "Cargo.lock").read_text())
        names = {p["name"] for p in lock["package"]}
        self.assertEqual(names - {"handoffs"}, {
            "aho-corasick", "equivalent", "hashbrown", "indexmap", "itoa", "libc", "memchr", "proc-macro2", "quote",
            "regex", "regex-automata", "regex-syntax", "ryu", "serde", "serde_derive", "serde_json", "syn",
            "unicode-ident"})


@unittest.skipUnless(BIN.is_file(), f"no native build at {BIN}")
class Observing(unittest.TestCase):
    """Every observing command of the binary, against the recording fake: no mutating Herdr call, only allowed
    verbs, and the hook of an untracked pane makes no Herdr call at all."""

    MUTATING = (["agent", "prompt"], ["tab", "close"], ["tab", "create"], ["agent", "start"])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="handoffs-nb-"))
        self.state = self.tmp / "fake.json"
        agents = {f"w1:p{i}": {"pane_id": f"w1:p{i}", "name": f"ag{i}", "agent": "codex", "cwd": "/w",
                               "agent_status": st, "tab_id": f"w1:t{i}", "workspace_id": "w1", "state_change_seq": i}
                  for i, st in ((5, "idle"), (6, "blocked"), (7, "working"))}
        self.state.write_text(json.dumps({"agents": agents, "screens": {"w1:p6": {"visible": "Allow? [y/n]"}},
                                          "calls": [], "tabs": {}, "panes_extra": [], "next": 9, "start_result": "ok",
                                          "plugins": [], "fail": {}, "fail_mode": "refused", "seq": 9}))
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp / "home"),
                    "XDG_STATE_HOME": str(self.tmp / "s"), "XDG_CONFIG_HOME": str(self.tmp / "c"),
                    "HERDR_BIN_PATH": str(FAKE), "FAKE_HERDR_STATE": str(self.state), "HERDR_WORKSPACE_ID": "w1",
                    "CLAUDE_PROJECTS": str(self.tmp / "cl"), "CODEX_SESSIONS": str(self.tmp / "cx"),
                    "AGY_BRAIN": str(self.tmp / "ag")}
        cfgd = self.tmp / "c" / "herdr" / "plugins" / "config" / "agent.handoffs"
        cfgd.mkdir(parents=True)
        (cfgd / "config.json").write_text(json.dumps({"observer_spawn": False,
                                                      "settle_s": 0, "stable_s": 0, "followup_s": 0.5, "report_grace_s": 0,
                                                      "tick_s": 0.1, "observer_max_s": 3}))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def h(self, *args, event=None):
        env = dict(self.env, **({"HERDR_PLUGIN_EVENT_JSON": json.dumps(event)} if event else {}))
        return subprocess.run([str(BIN), *args], capture_output=True, text=True, env=env, timeout=60, input="")

    def calls(self):
        return json.loads(self.state.read_text())["calls"]

    def test_jump_breaks_ties_by_oldest_phase(self):
        """Same order as the Python ranked(): priority, then phase_ts oldest first (regression: Rust kept ledger order)."""
        import datetime as dt
        from unittest import mock

        from handoffs.ledger import Ledger
        st = json.loads(self.state.read_text())
        st["agents"]["w1:p7"]["agent_status"] = "idle"
        self.state.write_text(json.dumps(st))

        def at(minutes):
            return (dt.datetime.now().astimezone() - dt.timedelta(minutes=minutes)).isoformat(timespec="milliseconds")

        with mock.patch.dict(os.environ, self.env):   # the ledger goes where the binary will look for it
            led = Ledger()
            for attempt, pane, minutes in (("NEW-20261107.a1", "w1:p5", 10), ("OLD-20261107.a1", "w1:p7", 50)):
                led.append("created", attempt, ts=at(minutes), kind="codex", name=pane, pane_id=pane,
                           tab_id=pane.replace(":p", ":t"), workspace_id="w1", cwd="/w", brief_path="/b.md",
                           report_path=None, ack=f"ACK {attempt}", created_tab=True, adopted=False,
                           prompt_sha256="0" * 64, created_at=at(minutes), source={"kind": "test"})
                led.append("phase", attempt, ts=at(minutes), phase="no_ack", source={"kind": "test"})
        p = self.h("jump")
        self.assertEqual(p.returncode, 0, p.stderr)
        focus = [c for c in self.calls() if c[:2] == ["agent", "focus"]]
        self.assertEqual(focus[-1][2], "w1:p7", focus)

    def test_untracked_hook_makes_no_call(self):
        self.h("hook", event={"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p5"}})
        self.assertEqual(self.calls(), [])

    def test_observing_commands_never_mutate(self):
        for i in (5, 6, 7):
            p = self.h("adopt", f"ag{i}", "--attempt", f"B{i}-20261107.a1")
            self.assertEqual(p.returncode, 0, p.stderr)
        time.sleep(0.05)
        for args in (("hook",), ("refresh",), ("startup",), ("status",), ("status", "--json"), ("tabbar",),
                     ("reply", "ag5"), ("usage", "ag5"), ("close",), ("jump",),
                     ("observe", "B5-20261107.a1"), ("watch", "B7-20261107.a1", "--timeout", "1",
                                                                         "--poll", "0.2", "--heartbeat", "0.2")):
            ev = {"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p6"}} if args == ("hook",) else None
            self.h(*args, event=ev)
        calls = self.calls()
        for c in calls:
            self.assertNotIn(c[:2], [list(m) for m in self.MUTATING], c)
            self.assertIn(tuple(c[:2]), HERDR_VERBS, c)
        st = json.loads(self.h("status", "--json").stdout)
        phases = {r["attempt"]: r["phase"] for r in st["handoffs"] if r["attempt"] != "—"}
        self.assertEqual(phases["B6-20261107.a1"], "needs_user")   # the scenario really ran
        self.assertEqual(phases["B5-20261107.a1"], "no_ack")



class Manifest(unittest.TestCase):
    def test_the_launcher_runs_native_when_built_else_python(self):
        tmp = Path(tempfile.mkdtemp(prefix="handoffs-run-"))
        try:
            b = tmp / "bin"
            b.mkdir()
            import shutil
            shutil.copy(ROOT / "bin" / "handoffs-run", b / "handoffs-run")
            (b / "handoffs").write_text("import sys; print('python', *sys.argv[1:])\n")
            run = lambda: subprocess.run(["/bin/sh", str(b / "handoffs-run"), "status", "--json"], capture_output=True,
                                         text=True, timeout=10).stdout.strip()
            self.assertEqual(run(), "python status --json")
            (b / "handoffs-native").write_text("#!/bin/sh\necho native \"$@\"\n")
            (b / "handoffs-native").chmod(0o755)
            self.assertEqual(run(), "native status --json")
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_native_commands_parse(self):
        m = tomllib.loads((ROOT / "herdr-plugin.toml").read_text())
        items = m["actions"] + m["events"] + m["panes"] + m.get("startup", [])
        native = [it["command"][1:] for it in items if it["command"][:2] == ["/bin/sh", "bin/handoffs-run"]]
        if not native:
            self.skipTest("the manifest runs the Python package")
        if not BIN.is_file():
            self.skipTest(f"no native build at {BIN}")
        for cmd in native:
            p = subprocess.run([str(BIN), "debug", "parse", *cmd[1:]], capture_output=True, text=True, timeout=10)
            self.assertEqual(json.loads(p.stdout)["ok"], True, (cmd, p.stdout))


if __name__ == "__main__":
    unittest.main()
