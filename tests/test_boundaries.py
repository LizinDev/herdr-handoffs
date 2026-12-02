"""What the plugin must never do, checked on the source and by running every non-mutating path against recording
fakes; and the manifest checked against Herdr 0.9.1's rules (read from the v0.9.1 source:
src/api/schema/events.rs PLUGIN_HOOK_EVENT_KINDS, the manifest docs in docs/next/website/src/content/docs/plugins.mdx)
because linking it needs a live Herdr.

The named actions and the only paths allowed to reach them:
    agent prompt  actions._send  <- actions.start, actions.prompt_pending
    tab close     actions.close
    agent start / tab create   actions.start
No path sends keys or text into a pane, answers an approval, issues or consumes the GPU go-ahead, runs a launcher or
contacts 127.0.0.1:8080 (or any TCP address)."""
import ast
import io
import os
import re
import socket
import subprocess
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from tests.base import Case, iso

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "handoffs"

# v0.9.1 PLUGIN_HOOK_EVENT_KINDS (dot names)
HOOK_EVENTS = {"workspace.created", "workspace.updated", "workspace.closed", "workspace.renamed", "workspace.moved",
               "workspace.reordered", "workspace.focused", "worktree.created", "worktree.opened", "worktree.removed",
               "tab.created", "tab.closed", "tab.renamed", "tab.moved", "tab.focused", "pane.created", "pane.closed",
               "pane.focused", "pane.moved", "pane.exited", "pane.agent_detected", "pane.agent_status_changed"}
PLACEMENTS = {"overlay", "popup", "split", "tab", "zoomed"}
CONTEXTS = {"global", "workspace", "tab", "pane", "selection"}   # PluginActionContext in v0.9.1

FORBIDDEN = {
    "send-keys": "keys into a pane (approving prompts is the person's job)",
    "send-text": "text into a pane",
    "send_keys": "keys into a pane", "send_input": "input into a pane",
    "8080": "the model server", "127.0.0.1": "a localhost service", "localhost": "a localhost service",
    "server stop": "stopping Herdr", "consume": "the go-ahead consumer", "approve-": "an approval command",
    "AF_INET": "a TCP socket", "http://": "a URL", "https://": "a URL",
}
# Every Herdr CLI (group, command) the plugin may issue, and the herdr.py method that issues it. Anything new fails.
HERDR_VERBS = {("agent", "list"): "agents", ("agent", "get"): "lookup", ("agent", "read"): "read",
               ("agent", "focus"): "focus", ("tab", "create"): "tab_create", ("tab", "close"): "tab_close",
               ("tab", "get"): "tab_get", ("agent", "start"): "agent_start", ("agent", "prompt"): "agent_prompt",
               ("pane", "report-metadata"): "report_metadata",
               ("notification", "show"): "notify",
               ("plugin", "list"): None, ("tab", "rename"): "tab_rename"}
# Who may call each mutating Herdr method (module.function).
MUTATORS = {"agent_prompt": {"actions._send"}, "tab_close": {"actions.close"}, "agent_start": {"actions.start"},
            "tab_create": {"actions.start"}, "_send": {"actions.start", "actions.prompt_pending"},
            "tab_rename": {"titles._sync"}}
# Who may start a process, and how.
PROCESS = {"herdr.Herdr.run", "board.pager", "board.reply_popup", "observer.spawn", "spin.spawn"}


def code_strings(path):
    """Every string literal in a module except docstrings (docstrings describe what the code must not do)."""
    tree = ast.parse(path.read_text())
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]


class Boundaries(unittest.TestCase):
    def test_no_forbidden_calls_in_code(self):
        for f in sorted(PKG.glob("*.py")):
            for s in code_strings(f):
                for bad, why in FORBIDDEN.items():
                    self.assertNotIn(bad, s, f"{f.name}: {why}: {s!r}")
        self.assertFalse(re.search(r'"pane",\s*"run"', (PKG / "herdr.py").read_text()), "pane run types into TUIs")

    def test_mutating_herdr_calls_only_from_the_named_actions(self):
        for method, allowed in MUTATORS.items():
            with self.subTest(method):
                self.assertEqual(callers(method), allowed)

    def test_herdr_cli_verbs_are_an_allowlist(self):
        tree = ast.parse((PKG / "herdr.py").read_text())
        seen = set()
        for n in ast.walk(tree):
            seq = None
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "run":
                seq = n.args
            elif isinstance(n, ast.List):
                seq = n.elts
            if seq and len(seq) >= 2 and all(isinstance(x, ast.Constant) and isinstance(x.value, str)
                                             for x in seq[:2]):
                seen.add((seq[0].value, seq[1].value))
        seen = {v for v in seen if v[0] in ("agent", "tab", "pane", "workspace", "notification", "plugin",
                                              "server", "session", "worktree")}
        self.assertTrue(seen <= set(HERDR_VERBS), seen - set(HERDR_VERBS))
        socket_methods = {n.args[0].value for n in ast.walk(tree) if isinstance(n, ast.Call)
                          and getattr(n.func, "attr", "") == "call" and n.args and isinstance(n.args[0], ast.Constant)}
        self.assertEqual(socket_methods, {"agent.view.set", "agent.view.clear", "agent.list", "pane.report_metadata"})

    def test_processes_only_from_known_places(self):
        found = set()
        for f in PKG.glob("*.py"):
            tree = ast.parse(f.read_text())
            for fn, qual in functions(tree, f.stem):
                for n in ast.walk(fn):
                    if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in (
                            "run", "Popen", "execv", "execvp", "execve", "system", "popen", "spawnv", "call",
                            "check_call", "check_output"):
                        base = getattr(n.func.value, "id", "") if isinstance(n.func, ast.Attribute) else ""
                        if base in ("subprocess", "os"):
                            found.add(qual)
                    if isinstance(n, ast.Attribute) and n.attr == "runner" and qual != "herdr.Herdr.__init__":
                        found.add(qual)
        self.assertTrue(found <= PROCESS, found - PROCESS)
        src = (PKG / "observer.py").read_text()
        spawn = src[src.index("def spawn("):src.index("class Observer")]
        self.assertIn('"observe", attempt]', spawn)       # the detached process is the observer, nothing else

    def test_no_exec_and_no_go_ahead(self):
        self.assertEqual(callers("execv"), set())
        src = "\n".join(p.read_text() for p in PKG.glob("*.py"))
        self.assertNotRegex(src, r"\b(issue|consume)(_digest)?\s*\(")

    def test_no_network_modules(self):
        for f in PKG.glob("*.py"):
            for n in ast.walk(ast.parse(f.read_text())):
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    names = [a.name for a in n.names] + ([n.module] if isinstance(n, ast.ImportFrom) else [])
                    for m in names:
                        self.assertFalse(str(m).split(".")[0] in ("urllib", "http", "requests", "ssl", "ftplib",
                                                                   "smtplib", "xmlrpc"), f"{f.name} imports {m}")

    def test_stdlib_only(self):
        import sys
        for f in PKG.glob("*.py"):
            for n in ast.walk(ast.parse(f.read_text())):
                if isinstance(n, ast.Import):
                    mods = [a.name.split(".")[0] for a in n.names]
                elif isinstance(n, ast.ImportFrom) and n.level == 0:
                    mods = [n.module.split(".")[0]]
                else:
                    continue
                for m in mods:
                    self.assertIn(m, sys.stdlib_module_names, f"{f.name} imports {m}")


def functions(tree, stem):
    """(function node, "module.Class.function" or "module.function") for every def in a module."""
    out = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            out.append((node, f"{stem}.{node.name}"))
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef):
                    out.append((sub, f"{stem}.{node.name}.{sub.name}"))
    return out


def callers(method):
    found = set()
    for f in PKG.glob("*.py"):
        for fn, qual in functions(ast.parse(f.read_text()), f.stem):
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and (getattr(n.func, "attr", "") == method or
                                                getattr(n.func, "id", "") == method):
                    found.add(qual)
    return found


FORBIDDEN_CALLS = (("agent", "prompt"), ("tab", "close"), ("agent", "start"), ("tab", "create"), ("pane", "run"),
                   ("pane", "send-keys"), ("pane", "send-text"), ("server", "stop"))


class NoSideEffectsOutsideTheNamedActions(Case):
    """Run every observing path end to end (hook events of every kind and status, refresh/startup, the observer,
    watch, board/status/tabbar, jump, reply, usage, close in dry run, import-v0) against a recording fake Herdr, with
    process starts and TCP connects trapped. Only the named actions may prompt, start, create or close."""

    def setUp(self):
        super().setUp()
        self.cfg.update(settle_s=0, stable_s=0, report_grace_s=0, followup_s=0, tick_s=0.01, herdr_recheck_s=0)
        self.inet, self.procs = [], []
        real_connect = socket.socket.connect

        def connect(sock, addr):
            if sock.family != socket.AF_UNIX:
                self.inet.append(addr)
                raise OSError("network blocked in tests")
            return real_connect(sock, addr)

        def popen(*a, **kw):
            self.procs.append(a[0] if a else kw.get("args"))
            raise OSError("process start blocked in tests")
        for target, fake in (("socket.socket.connect", connect), ("subprocess.Popen", popen),
                             ("os.execv", popen), ("os.system", popen)):
            p = mock.patch(target, fake)
            p.start()
            self.addCleanup(p.stop)

    def scenario(self):
        from tests.fakes import claude_transcript
        from handoffs import actions, board, hook, observer, watch
        for i, status in enumerate(("working", "blocked", "idle", "done", "unknown")):
            a, pane = f"B{i}-20261107.a1", f"w1:p{10 + i}"
            self.register(attempt=a, pane=pane, name=f"n{i}", kind="claude")
            self.fake.add_agent(pane, f"n{i}", kind="claude", status=status, session=f"s{i}")
            self.fake.screens[pane] = {k: f"... exactly: ACK {a}" for k in ("visible", "recent", "recent-unwrapped")}
            if status in ("idle", "done"):
                claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", f"s{i}", [(iso(0), f"ACK {a}", {}, "m")])
        spawned = []
        for kind in ("pane_agent_status_changed", "pane_agent_detected", "pane_exited", "pane_closed",
                     "tab_created", "tab_closed", "workspace_created"):
            for i in range(5):
                hook.handle_event({"event": kind, "data": {"pane_id": f"w1:p{10 + i}", "workspace_id": "w1"}},
                                  self.herdr, self.ledger, dict(self.cfg, observer_spawn=True), spawn=spawned.append)
        self.fake.fail = {"agent get": 2}
        hook.refresh_all(self.herdr, self.ledger, dict(self.cfg, observer_spawn=True), spawn=spawned.append)
        for i in range(5):
            observer.Observer(f"B{i}-20261107.a1", self.herdr, self.ledger, self.cfg).run(max_s=0.05)
            watch.run(f"B{i}-20261107.a1", herdr=self.herdr, ledger=self.ledger, cfg=self.cfg, out=io.StringIO(),
                      timeout_s=0.05, poll=0.01)
        board.text(self.herdr, self.ledger, self.cfg)
        board.rows(list(self.ledger.open_entries().values()), self.herdr.agents())
        board.tabbar(self.herdr, self.ledger, self.cfg)
        actions.jump(self.herdr, self.ledger)
        for i in range(5):
            for fn in (actions.reply, actions.usage):
                try:
                    fn(f"B{i}-20261107.a1", self.herdr, self.ledger)
                except actions.ActionError:
                    pass
        for e in actions.finished(self.herdr, self.ledger):
            actions.resolve_close(e, self.herdr)
        from handoffs import ledger as L
        L.import_v0(self.ledger, self.tmp / "absent.jsonl")
        return spawned

    def test_observing_paths_never_prompt_close_start_or_connect(self):
        spawned = self.scenario()
        for call in FORBIDDEN_CALLS:
            self.assertEqual(self.fake.of(*call), [], call)
        self.assertEqual(self.inet, [])
        self.assertEqual(self.procs, [])
        self.assertTrue(set(spawned) <= {f"B{i}-20261107.a1" for i in range(5)})
        phases = {a: e["phase"] for a, e in self.ledger.entries().items()}
        # the scenario really ran: the idle/done panes with a transcript ACK completed, the blocked one needs the user
        self.assertEqual((phases["B1-20261107.a1"], phases["B2-20261107.a1"], phases["B3-20261107.a1"]),
                         ("needs_user", "completed", "completed"))

    def test_the_named_actions_do_exactly_their_one_thing(self):
        from handoffs import actions
        b = self.tmp / "B.md"
        b.write_text("Attempt ID: NA-20261107.a1\n")
        actions.start(actions.plan_start(b, "codex", ledger=self.ledger), self.herdr, self.ledger)
        self.assertEqual([len(self.fake.of(*c)) for c in FORBIDDEN_CALLS], [1, 0, 1, 1, 0, 0, 0, 0])
        self.ledger.append("phase", "NA-20261107.a1", phase="completed", detail="x", source={"kind": "test"})
        actions.close(actions.finished(self.herdr, self.ledger), self.herdr, self.ledger)
        self.assertEqual([len(self.fake.of(*c)) for c in FORBIDDEN_CALLS], [1, 1, 1, 1, 0, 0, 0, 0])
        self.assertEqual((self.inet, self.procs), ([], []))



class Manifest(Case):
    def setUp(self):
        super().setUp()
        self.m = tomllib.loads((ROOT / "herdr-plugin.toml").read_text())

    def test_required_fields_and_ids(self):
        m = self.m
        for k in ("id", "name", "version", "min_herdr_version"):
            self.assertIn(k, m)
        self.assertRegex(m["id"], r"^[A-Za-z0-9.:_-]+$")
        self.assertLessEqual(tuple(map(int, m["min_herdr_version"].split("."))), (0, 9, 1))
        for kind in ("actions", "panes"):
            ids = [x["id"] for x in m.get(kind, [])]
            self.assertEqual(len(ids), len(set(ids)), kind)
            for i in ids:
                self.assertRegex(i, r"^[A-Za-z0-9:_-]+$")   # local ids: no dots

    def test_the_only_tab_event_is_tab_closed(self):
        # `herdr tab close` sends no pane event, so tab.closed is the one tab event: a recheck trigger for hand-offs.
        self.assertEqual([e["on"] for e in self.m["events"] if e["on"].startswith("tab.")], ["tab.closed"])

    def test_events_contexts_placements(self):
        for e in self.m["events"]:
            self.assertIn(e["on"], HOOK_EVENTS)
        for a in self.m["actions"]:
            self.assertTrue(set(a.get("contexts", [])) <= CONTEXTS, a)
        for p in self.m["panes"]:
            self.assertIn(p.get("placement", "overlay"), PLACEMENTS)
            for dim in ("width", "height"):
                v = p.get(dim)
                if v is not None:
                    self.assertTrue(isinstance(v, int) or re.fullmatch(r"(100|[1-9][0-9]?)%", v), (p["id"], v))

    def test_every_command_resolves(self):
        pane_ids = {p["id"] for p in self.m["panes"]}
        items = self.m["actions"] + self.m["events"] + self.m["panes"] + self.m.get("startup", [])
        for it in items:
            cmd = it["command"]
            native = cmd[:2] == ["/bin/sh", "bin/handoffs-run"]
            if cmd[:3] == ["python3", "-I", "bin/handoffs"] or native:
                self.assertTrue((ROOT / "bin" / ("handoffs-run" if native else "handoffs")).is_file())
                try:   # the CLI parser accepts the subcommand (dispatch replaced: nothing runs); the native CLI is
                    ns = _parser_accepts(cmd[2:] if native else cmd[3:])   # the same (test_native_boundaries)
                except SystemExit as e:
                    self.fail(f"{cmd}: {e}")
                self.assertTrue(ns)
            else:
                m = re.search(r"--plugin (\S+) --entrypoint (\S+)", " ".join(cmd))
                self.assertTrue(m, cmd)
                self.assertEqual(m.group(1), self.m["id"])
                self.assertIn(m.group(2), pane_ids)


def _parser_accepts(argv):
    """Build the CLI parser without running a command."""
    from handoffs import cli
    captured = {}

    def fake_dispatch(args, herdr, ledger):
        captured["args"] = args
        return 0
    real = cli.dispatch
    cli.dispatch = fake_dispatch
    try:
        cli.main(list(argv))
    finally:
        cli.dispatch = real
    return captured.get("args")
