"""PLG-3 subagents and PLG-4 current action (live.py): the pure rules, the agent-hook command end to end against a
fake Herdr socket (Python and native builds as black boxes, same payloads, same file and reports), the plugin hook's
settle/forget, the board's child rows, and bin/install-agent-hooks on copies of the two agent configs.

Payload shapes are the ones captured from Claude Code 2.1.326 on 18/11 (SubagentStart/Stop carry agent_id and
agent_type with the parent's session_id; a subagent's PreToolUse carries its agent_id; the root's Stop lists
background_tasks) and Codex 0.169's hook input schemas (the same field names)."""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from handoffs import board, hook, live
from handoffs.herdr import Herdr
from tests.base import Case
from tests.fakes import FakeSocket

ROOT = Path(__file__).resolve().parent.parent
NATIVE = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")
ON = {"agent_tree": True, "agent_action": True}
S = "64b3155d-88d8-4051-b058-aeb8860930c8"


def ev(name, child=None, **kw):
    d = {"session_id": S, "transcript_path": "/x.jsonl", "cwd": "/tmp", "hook_event_name": name}
    if child:
        d.update(agent_id=child, agent_type=kw.pop("type", "general-purpose"))
    d.update(kw)
    return d


def run(events, cfg=ON, start=1000, step=5):
    st, t = None, start
    for e in events:
        st = live.apply(st or live.new_state("w1:p1", ""), e, t, cfg)
        t += step
    return st, t - step


class Rules(unittest.TestCase):
    def test_classify_is_a_fixed_vocabulary(self):
        cases = [(("Read", None), "reading"), (("Grep", None), "reading"), (("Edit", None), "editing"),
                 (("apply_patch", None), "editing"), (("WebFetch", None), "web"), (("Agent", None), "delegating"),
                 (("spawn_agent", None), "delegating"),
                 (("collaborationspawn_agent", None), "delegating"), (("collaborationwait_agent", None), "delegating"), (("TodoWrite", None), "planning"),
                 (("update_plan", None), "planning"), (("mcp__x__y", None), "tool"), ((None, None), "tool"),
                 (("Bash", {"command": "python3 -I -B -m unittest discover -s tests"}), "testing"),
                 (("Bash", {"command": "cd rust && cargo test --release"}), "testing"),
                 (("Bash", {"command": "npx vitest run"}), "testing"),
                 (("exec_command", {"cmd": ["pytest", "-q"]}), "testing"),
                 (("Bash", {"command": "bin/build-native"}), "building"),
                 (("Bash", {"command": "cargo clippy --all"}), "building"),
                 (("shell", {"command": ["git", "status"]}), "git"),
                 (("Bash", {"command": "gh pr view 3"}), "git"),
                 (("Bash", {"command": "ls -la /tmp/contest"}), "shell"),
                 (("Bash", {"command": "cat latest.txt"}), "shell"),
                 (("run_command", {"CommandLine": "cargo test --release"}), "testing"),
                 (("run_command", {"CommandLine": "git status"}), "git"),
                 (("edit_file", None), "editing"), (("search_web", None), "web"),
                 (("invoke_subagent", None), "delegating"), (("swarm", None), "delegating"),
                 (("Bash", {"command": 42}), "shell"), (("Bash", "x"), "shell")]
        for (tool, inp), want in cases:
            self.assertEqual(live.classify(tool, inp), want, (tool, inp))
            self.assertIn(want, live.ACTIONS)

    def test_a_child_runs_reads_and_stops(self):
        st, t = run([ev("PreToolUse", tool_name="Agent", tool_input={"prompt": "secret CNJ 0001"}),
                     ev("SubagentStart", "a1"), ev("PreToolUse", "a1", tool_name="Read"),
                     ev("SubagentStop", "a1")])
        v = live.view(st, t, ON)
        self.assertEqual([(c["id"], c["state"], c["type"]) for c in v["children"]],
                         [("a1", "done", "general-purpose")])
        self.assertEqual(v["action"], "delegating")
        self.assertNotIn("secret", json.dumps(st))                     # tool input is never stored

    def test_a_stop_before_its_start_stays_done(self):
        st, t = run([ev("SubagentStop", "a1"), ev("SubagentStart", "a1"), ev("PreToolUse", "a1", tool_name="Read")])
        self.assertEqual([c["state"] for c in live.view(st, t, ON)["children"]], ["done"])

    def test_a_lost_start_still_shows_the_child(self):
        st, t = run([ev("PreToolUse", "a2", tool_name="Bash", tool_input={"command": "pytest"})])
        c = live.view(st, t, ON)["children"]
        self.assertEqual([(x["id"], x["state"], x["action"]) for x in c], [("a2", "running", "testing")])

    def test_only_a_root_event_binds_the_session_and_a_second_root_session_resets(self):
        st, t = run([ev("SubagentStart", "a1"), ev("PreToolUse", "a1", tool_name="Read") | {"session_id": "other"}])
        self.assertEqual((st["session"], list(st["children"])), ("", ["a1"]))   # children never bind it
        st = live.apply(st, ev("PreToolUse", tool_name="Read"), t + 1, ON)
        self.assertEqual((st["session"], list(st["children"])), (S, ["a1"]))    # the first root binds, keeps a1
        st = live.apply(st, ev("PreToolUse", tool_name="Edit") | {"session_id": "new"}, t + 2, ON)
        self.assertEqual((st["session"], st["children"], st["action"]["name"], st["old_sessions"]),
                         ("new", {}, "editing", [S]))
        st = live.apply(st, ev("PreToolUse", "a1", tool_name="Read"), t + 3, ON)   # a child of the old session
        self.assertEqual(st["children"], {})

    def test_a_late_start_never_revives_a_stopped_child(self):
        cfg = ON | {"tree_done_s": 30}
        st = live.apply(live.new_state("p", ""), ev("SubagentStop", "c"), 1000, cfg)
        st = live.apply(st, ev("PreToolUse", tool_name="Read"), 1031, cfg)   # display retention over: pruned
        self.assertEqual(st["children"], {})
        st = live.apply(st, ev("SubagentStart", "c"), 1032, cfg)
        self.assertEqual(st["children"], {})

    def test_root_stop_clears_its_action_and_reconciles_background_tasks(self):
        st, t = run([ev("SubagentStart", "a1"), ev("SubagentStart", "a2"), ev("PreToolUse", tool_name="Edit"),
                     ev("Stop", background_tasks=[{"id": "a2", "type": "subagent", "status": "running"}])])
        v = live.view(st, t, ON)
        self.assertIsNone(v["action"])
        self.assertEqual({c["id"]: c["state"] for c in v["children"]}, {"a1": "done", "a2": "running"})
        st2, _ = run([ev("SubagentStart", "a1"), ev("Stop")])          # Codex: no background_tasks, no inference
        self.assertEqual(live.view(st2, 1010, ON)["children"][0]["state"], "running")

    def test_stale_children_and_actions_expire(self):
        cfg = ON | {"tree_ttl_s": 100, "tree_done_s": 10, "action_ttl_s": 20}
        st, t = run([ev("SubagentStart", "a1"), ev("PreToolUse", "a1", tool_name="Read"),
                     ev("PreToolUse", tool_name="Edit"), ev("SubagentStart", "a2"), ev("SubagentStop", "a2")], cfg)
        self.assertEqual(live.tokens(live.view(st, t, cfg), cfg), {"ho_sub": "1 sub", "ho_action": "editing"})
        self.assertEqual(live.tokens(live.view(st, t + 21, cfg), cfg), {"ho_sub": "1 sub", "ho_action": None})
        self.assertEqual([c["id"] for c in live.view(st, t + 11, cfg)["children"]], ["a1"])   # done a2 gone
        v = live.view(st, t + 150, cfg)
        self.assertEqual((v["children"][0]["state"], v["children"][0]["action"]), ("unknown", None))
        self.assertEqual(live.tokens(v, cfg)["ho_sub"], "1 stale")
        self.assertEqual(live.view(st, t + 500, cfg)["children"], [])
        st = live.apply(st, ev("PreToolUse", tool_name="Read"), t + 500, cfg)    # pruned from the file too
        self.assertEqual(st["children"], {})

    def test_children_are_capped(self):
        st, _ = run([ev("SubagentStart", f"c{i:02d}") for i in range(40)], step=1)
        self.assertEqual(len(st["children"]), live.MAX_CHILDREN)
        self.assertNotIn("c00", st["children"])

    def test_disabled_features_publish_nothing(self):
        st, t = run([ev("SubagentStart", "a1"), ev("PreToolUse", tool_name="Edit")])
        v = live.view(st, t, ON)
        self.assertEqual(live.tokens(v, {"agent_tree": True}), {"ho_sub": "1 sub", "ho_action": None})
        self.assertEqual(live.tokens(v, {"agent_action": True}), {"ho_sub": None, "ho_action": "editing"})

    def test_due_follows_the_evidence_deadline(self):
        cfg = ON | {"action_ttl_s": 100}
        rep = {"ho_action": {"value": "editing", "ts": 1000, "exp": 1100}}

        def st(ts):
            return {"action": {"name": "editing", "ts": ts}, "children": {}, "reported": rep}
        self.assertEqual(live.due(st(1000), {"ho_action": "editing"}, 1040, cfg), {})      # same evidence
        self.assertEqual(live.due(st(1040), {"ho_action": "editing"}, 1040, cfg), {})      # Herdr holds it 60 s more
        self.assertEqual(live.due(st(1060), {"ho_action": "editing"}, 1060, cfg), {"ho_action": ("editing", 1160)})
        self.assertEqual(live.due(st(1001), {"ho_action": "reading"}, 1001, cfg), {"ho_action": ("reading", 1101)})
        self.assertEqual(live.due(st(1000), {"ho_action": None}, 1050, cfg), {"ho_action": (None, None)})
        self.assertEqual(live.due(st(1000), {"ho_action": None}, 1100, cfg), {})            # expired in Herdr
        self.assertEqual(live.due(st(1000), {"ho_action": "editing"}, 1001, cfg, force=True),
                         {"ho_action": ("editing", 1100)})
        old = {"action": None, "children": {}, "reported": {"ho_action": {"value": "x", "ts": 1000}}}   # 0.9.0 record
        self.assertEqual(live.due(old, {"ho_action": None}, 1119, ON), {"ho_action": (None, None)})
        self.assertEqual(live.due(old, {"ho_action": None}, 1121, ON), {"ho_action": (None, None)})
        unsure = {"action": {"name": "editing", "ts": 1000}, "children": {},
                  "reported": {"ho_action": {"value": "?", "ts": 1000, "exp": 1100}}}
        self.assertEqual(live.due(unsure, {"ho_action": "editing"}, 1001, cfg), {"ho_action": ("editing", 1100)})

class SockCase(Case):
    def setUp(self):
        super().setUp()
        self.sock = FakeSocket()

    def tearDown(self):
        self.sock.close()
        super().tearDown()

    def env(self, **kw):
        e = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        e.update(HANDOFFS_STATE_DIR=str(self.state), HANDOFFS_CONFIG_DIR=str(self.cfgdir), HERDR_ENV="1",
                 HERDR_PANE_ID="w1:p1", HERDR_SOCKET_PATH=self.sock.path)
        e.update(kw)
        return e


class Hook(SockCase):
    """`handoffs agent-hook` as a black box: Python (bin/handoffs) and the native build, same scenario."""

    def scenario(self, argv):
        self.state = self.tmp / ("state-" + Path(argv[0]).name)
        self.cfgdir = self.tmp / "cfg"
        self.cfgdir.mkdir(exist_ok=True)
        (self.cfgdir / "config.json").write_text(json.dumps(ON))
        self.sock.requests.clear()

        def hook_(payload, **kw):
            p = subprocess.run([*argv, "agent-hook"], input=json.dumps(payload), capture_output=True, text=True,
                               env=self.env(**kw), timeout=20)
            self.assertEqual((p.returncode, p.stdout), (0, ""), p.stderr)

        hook_(ev("PreToolUse", tool_name="Agent", tool_input={"prompt": "x"}))
        hook_(ev("SubagentStart", "a1"))
        hook_(ev("PreToolUse", "a1", tool_name="Read"))
        hook_(ev("PreToolUse", tool_name="Agent"))                      # unchanged: no report
        hook_(ev("SubagentStop", "a1"))
        hook_(ev("Stop", background_tasks=[]))
        hook_(ev("UserPromptSubmit", prompt="never read"))               # not ours: ignored
        hook_(ev("SubagentStart", "a9"), HERDR_ENV="")                    # outside Herdr: ignored
        hook_({"broken": True})
        reps = [(r["params"]["pane_id"], r["params"]["tokens"], r["params"].get("ttl_ms"))
                for r in self.sock.requests if r["method"] == "pane.report_metadata"]
        st = json.loads((self.state / "live" / "w1_p1.json").read_text())
        mode = (self.state / "live" / "w1_p1.json").stat().st_mode & 0o777
        return reps, {k: v for k, v in st.items() if k != "reported"}, mode

    def test_python_and_native_report_the_same(self):
        py = self.scenario([sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")])
        want = [("w1:p1", {"ho_action": "delegating"}, 120000), ("w1:p1", {"ho_sub": "1 sub"}, 900000),
                ("w1:p1", {"ho_sub": None}, None), ("w1:p1", {"ho_action": None}, None)]
        self.assertEqual(py[0], want)
        self.assertEqual(py[2], 0o600)
        self.assertEqual(list(py[1]["children"]), ["a1"])
        self.assertNotIn("a9", json.dumps(py[1]))
        if not NATIVE.exists():
            self.skipTest("native build missing")
        rs = self.scenario([str(NATIVE)])
        self.assertEqual(rs[0], py[0])
        self.assertEqual(rs[2], 0o600)
        for k in ("v", "pane", "session", "action"):
            self.assertEqual(rs[1][k], py[1][k], k)
        self.assertEqual({k: (c["state"], c["type"]) for k, c in rs[1]["children"].items()},
                         {k: (c["state"], c["type"]) for k, c in py[1]["children"].items()})

    def test_off_by_default(self):
        for argv in ([sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")], [str(NATIVE)]):
            if not Path(argv[-1]).exists():
                continue
            self.state, self.cfgdir = self.tmp / "s-off", self.tmp / "c-off"
            p = subprocess.run([*argv, "agent-hook"], input=json.dumps(ev("SubagentStart", "a1")), text=True,
                               capture_output=True, env=self.env(), timeout=20)
            self.assertEqual(p.returncode, 0)
            self.assertFalse((self.state / "live" / "w1_p1.json").exists())
        self.assertEqual(self.sock.requests, [])

    def test_agy_camel_case_payload_and_json_stdout_in_both_builds(self):
        builds = [[sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")]] + ([[str(NATIVE)]] if NATIVE.exists()
                                                                                   else [])
        for i, argv in enumerate(builds):
            with self.subTest(argv[-1]):
                self.state = self.tmp / f"s-agy-{i}"
                self.cfgdir = self.tmp / "c-agy"
                self.cfgdir.mkdir(exist_ok=True)
                (self.cfgdir / "config.json").write_text(json.dumps(ON))
                self.sock.requests.clear()

                def call(payload, argv=argv, **kw):
                    p = subprocess.run([*argv, "agent-hook"], input=json.dumps(payload), capture_output=True, text=True,
                                       env=self.env(**kw), timeout=20)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    return json.loads(p.stdout)

                self.assertEqual(call({"hookEventName": "PreToolUse", "conversationId": "c1",
                                       "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}),
                                 {"decision": "allow"})
                self.assertEqual(call({"hookEventName": "PreToolUse", "conversationId": "sub1",
                                       "rootConversationId": "c1", "toolCall": {"name": "read_file", "args": {}}}),
                                 {"decision": "allow"})
                self.assertEqual(call({"hookEventName": "Stop", "conversationId": "sub1", "rootConversationId": "c1"}),
                                 {"decision": "allow"})
                self.assertEqual(call({"hookEventName": "Stop", "conversationId": "c1", "fullyIdle": True}),
                                 {"decision": "allow"})
                # Outside Herdr, agy hooks still emit valid JSON on stdout so the agent is never blocked.
                self.assertEqual(call({"hookEventName": "PreToolUse", "conversationId": "c2",
                                       "toolCall": {"name": "read_file", "args": {}}}, HERDR_ENV=""),
                                 {"decision": "allow"})
                toks = [r["params"]["tokens"] for r in self.sock.requests if r["method"] == "pane.report_metadata"]
                self.assertEqual(toks, [{"ho_action": "git"}, {"ho_sub": "1 sub"}, {"ho_sub": None},
                                        {"ho_action": None}])


class StatusLine(SockCase):
    """PLG-6: `handoffs statusline` on Claude's status line input, both builds, live Herdr faked and absent."""

    def line(self, argv, payload, *, raw=None, **env):
        self.state, self.cfgdir = self.tmp / "s-line", self.tmp / "c-line"
        self.cfgdir.mkdir(exist_ok=True)
        (self.cfgdir / "config.json").write_text(json.dumps({"glyphs": "geo", "agent_tree": True}))
        p = subprocess.run([*argv, "statusline"], input=json.dumps(payload) if raw is None else raw,
                           capture_output=True, text=True, env=self.env(**env), timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_both_builds(self):
        self.sock.agents = [{"pane_id": "w1:p1", "agent": "claude", "agent_status": "working", "name": "me"},
                            {"pane_id": "w1:p2", "agent": "codex", "agent_status": "blocked", "name": "rev"},
                            {"pane_id": "w1:p3", "agent": "codex", "agent_status": "working"}]
        payload = {"model": {"display_name": "Opus"}, "context_window": {"used_percentage": 41.6},
                   "rate_limits": {"five_hour": {"used_percentage": 23, "resets_at": 1}}}
        builds = [[sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")]] + ([[str(NATIVE)]] if NATIVE.exists()
                                                                                   else [])
        for argv in builds:
            with self.subTest(argv[-1]):
                self.assertEqual(self.line(argv, payload), "ctx 42% · 5h 23% · ◆ rev needs you · ● 1\n")
                self.assertEqual(self.line(argv, payload, HERDR_SOCKET_PATH=str(self.tmp / "none.sock")),
                                 "ctx 42% · 5h 23%\n")
                self.assertEqual(self.line(argv, "garbage"), "◆ rev needs you · ● 1\n")
        writes = [r for r in self.sock.requests if r["method"] != "agent.list"]
        self.assertEqual(writes, [], "the status line only reads")

    def test_out_of_range_percentages_are_dropped_not_fatal(self):
        builds = [[sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")]] + ([[str(NATIVE)]] if NATIVE.exists()
                                                                                   else [])
        for big in (10**400, -10**400):
            payload = {"context_window": {"used_percentage": big},
                       "rate_limits": {"five_hour": {"used_percentage": 20, "resets_at": 1}}}
            for argv in builds:
                with self.subTest(argv[-1], sign=big > 0):
                    self.assertEqual(self.line(argv, payload, HERDR_SOCKET_PATH=str(self.tmp / "none.sock")),
                                     "5h 20%\n")
        raw = ('{"context_window": {"used_percentage": NaN}, "rate_limits": {"five_hour": {"used_percentage": 1e400},'
               ' "seven_day": {"used_percentage": 70, "resets_at": 1}}, "model": {"display_name": "Infinity 1e999"}}')
        for argv in builds:   # literals Python's json reads and serde_json does not
            with self.subTest(argv[-1], raw=True):
                self.assertEqual(self.line(argv, None, raw=raw, HERDR_SOCKET_PATH=str(self.tmp / "none.sock")),
                                 "7d 70%\n")

    def test_malformed_numbers_and_huge_ints_fail_like_python(self):
        builds = [[sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")]] + ([[str(NATIVE)]] if NATIVE.exists()
                                                                                   else [])
        rl = '"rate_limits": {"five_hour": {"used_percentage": 20, "resets_at": 1}}'
        cases = {"-": "\n", "1.2.3": "\n", "1e": "\n", "1-2": "\n", "01": "\n",
                 "1" + "0" * 4300: "\n",            # 4301 digits: over Python's int limit, json.loads raises
                 "1" + "0" * 4299: "5h 20%\n",      # 4300 digits: read, then out of range
                 "1" + "0" * 5000 + "e0": "5h 20%\n", "-1e400": "5h 20%\n"}
        for tok, want in cases.items():
            raw = f'{{{rl}, "context_window": {{"used_percentage": {tok}}}}}'
            for argv in builds:
                with self.subTest(argv[-1], tok=tok[:12], n=len(tok)):
                    self.assertEqual(self.line(argv, None, raw=raw, HERDR_SOCKET_PATH=str(self.tmp / "none.sock")),
                                     want)

    def test_pct_rejects_what_is_not_a_percentage(self):
        from handoffs import board
        for v in (10**400, -10**400, float("nan"), float("inf"), -1, 1000.5, True, "50", None):
            with self.subTest(v=v):
                self.assertIsNone(board._pct(v))
        self.assertEqual((board._pct(0), board._pct(41.6), board._pct(1000)), (0, 42, 1000))


class PluginHook(Case):
    def setUp(self):
        super().setUp()
        self.sock = FakeSocket()
        self.cfg.update(ON)
        self.herdr = Herdr(bin_path="herdr", runner=self.fake, socket_path=self.sock.path)

    def tearDown(self):
        self.sock.close()
        super().tearDown()

    def test_idle_clears_the_action_and_close_forgets_the_pane(self):
        t = int(time.time())
        live.update("w1:p1", lambda st: live.apply(live.new_state("w1:p1", ""), ev("PreToolUse", tool_name="Edit"), t,
                                                   self.cfg), self.herdr, self.cfg, t)
        hook.handle_event({"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p1", "agent_status": "idle"}},
                          self.herdr, self.ledger, self.cfg)
        self.assertIsNone(live.load("w1:p1")["action"])
        toks = [r["params"]["tokens"] for r in self.sock.requests if r["method"] == "pane.report_metadata"]
        self.assertEqual(toks, [{"ho_action": "editing"}, {"ho_action": None}])
        hook.handle_event({"event": "pane_closed", "data": {"pane_id": "w1:p1"}}, self.herdr, self.ledger, self.cfg)
        self.assertIsNone(live.load("w1:p1"))

    def write_live(self, pane, tab):
        st = live.new_state(pane, "s") | {"tab": tab}
        (live.live_dir() / f"{pane.replace(':', '_')}.json").write_text(json.dumps(st))

    def test_tab_close_forgets_its_panes_in_both_builds(self):
        for build in ("python", "native"):
            with self.subTest(build):
                self.write_live("w1:p1", "w1:t1")
                self.write_live("w1:p2", "w1:t2")
                ev = {"event": "tab_closed", "data": {"tab_id": "w1:t1", "workspace_id": "w1"}}
                if build == "python":
                    hook.handle_event(ev, self.herdr, self.ledger, self.cfg)
                else:
                    if not NATIVE.exists():
                        continue
                    env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
                    env.update(HERDR_PLUGIN_EVENT_JSON=json.dumps(ev), HERDR_BIN_PATH="/nonexistent/herdr")
                    p = subprocess.run([str(NATIVE), "hook"], env=env, capture_output=True, text=True, timeout=20)
                    self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIsNone(live.load("w1:p1"))
                self.assertIsNotNone(live.load("w1:p2"))
                for pane in ("w1:p1", "w1:p2"):   # a clean slate for the next build (tombstones included)
                    live.forget(pane)
                    (live.live_dir() / (pane.replace(":", "_") + ".gone")).unlink(missing_ok=True)

    def test_startup_prunes_unlisted_panes(self):
        self.write_live("w1:p1", "w1:t1")
        self.write_live("w1:p7", "w1:t7")
        self.fake.add_agent("w1:p1", "a", kind="claude", status="idle")
        hook.refresh_all(self.herdr, self.ledger, self.cfg)
        self.assertIsNotNone(live.load("w1:p1"))
        self.assertIsNone(live.load("w1:p7"))
        self.assertEqual(live.prune_unlisted([]), ["w1_p1"])

    def test_untouched_when_off(self):
        self.cfg.update(agent_tree=False, agent_action=False)
        hook.handle_event({"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p1", "agent_status": "idle"}},
                          self.herdr, self.ledger, self.cfg)
        self.assertEqual(self.sock.requests, [])


class Board(Case):
    def test_child_rows_under_their_agent(self):
        st, t = run([ev("PreToolUse", tool_name="Edit"), ev("SubagentStart", "a1", type="Explore"),
                     ev("PreToolUse", "a1", tool_name="Grep"), ev("SubagentStart", "a2"), ev("SubagentStop", "a2")],
                    start=1000, step=30)
        agents = [{"pane_id": "w1:p1", "agent": "claude", "agent_status": "working", "name": "main"}]
        rws = board.rows([], agents, lv={"w1:p1": live.view(st, t, ON)})
        lines = board.render(rws, width=100, glyphs="ascii")
        i = next(n for n, ln in enumerate(lines) if "main" in ln)
        self.assertIn("editing", lines[i])
        self.assertEqual(lines[i + 1], "  └ * Explore        sub                           working      2m  reading")
        self.assertEqual(lines[i + 2], "  └ + general-purpos sub                           done         0m")


class Installer(Case):
    def test_install_is_idempotent_and_uninstall_keeps_herdrs_hooks(self):
        claude, codex = self.tmp / "claude.json", self.tmp / "hooks.json"
        herdr_hook = {"hooks": [{"type": "command", "command": "bash herdr-agent-state.sh session", "timeout": 10}]}
        claude.write_text(json.dumps({"theme": "dark", "hooks": {"SessionStart": [herdr_hook]}}, indent=2))
        codex.write_text(json.dumps({"hooks": {"SessionStart": [herdr_hook]}}))

        def inst(*a):
            p = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "install-agent-hooks"), "--claude",
                                str(claude), "--codex", str(codex), *a], capture_output=True, text=True, timeout=20)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout

        inst()
        once = claude.read_text()
        self.assertIn("already installed", inst())
        self.assertEqual(claude.read_text(), once)
        c = json.loads(once)
        self.assertEqual(c["theme"], "dark")
        self.assertEqual(c["hooks"]["SessionStart"], [herdr_hook])
        for e in live.EVENTS + ("Notification",):
            cmd = c["hooks"][e][-1]["hooks"][0]["command"]
            self.assertTrue(cmd.endswith("bin/handoffs-run agent-hook"), cmd)
        self.assertNotIn("Notification", json.loads(codex.read_text())["hooks"])   # Codex has no such event
        self.assertEqual(set(json.loads(codex.read_text())["hooks"]), {"SessionStart", *live.EVENTS})
        self.assertEqual(len(list(self.tmp.glob("claude.json.handoffs-*.bak"))), 1)
        inst("--statusline")
        self.assertTrue(json.loads(claude.read_text())["statusLine"]["command"].endswith("handoffs-run statusline"))
        self.assertNotIn("statusLine", json.loads(codex.read_text()))
        inst("--uninstall")
        self.assertEqual(json.loads(claude.read_text()), {"theme": "dark", "hooks": {"SessionStart": [herdr_hook]}})
        mine = {"type": "command", "command": "~/my-line.sh"}
        claude.write_text(json.dumps({"statusLine": mine}))
        self.assertIn("kept (another statusLine is set)", inst("--statusline"))
        inst("--uninstall")
        self.assertEqual(json.loads(claude.read_text())["statusLine"], mine)
        self.assertEqual(json.loads(codex.read_text()), {"hooks": {"SessionStart": [herdr_hook]}})

    def test_agy_install_and_uninstall_preserve_herdr_and_guard_hooks(self):
        agy = self.tmp / "agy-hooks.json"
        original = {
            "herdr": {"PreInvocation": [{"type": "command", "command": "bash herdr-agent-state.sh session", "timeout": 10}]},
            "class-c-guard": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "/bin/guard"}]}]},
        }
        agy.write_text(json.dumps(original, indent=2))

        def inst(*a):
            p = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "install-agent-hooks"), "--agy", str(agy), *a],
                               capture_output=True, text=True, timeout=20)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout

        inst()
        once = agy.read_text()
        self.assertIn("already installed", inst())
        self.assertEqual(agy.read_text(), once)
        data = json.loads(once)
        self.assertEqual(data["herdr"], original["herdr"])
        self.assertEqual(data["class-c-guard"], original["class-c-guard"])
        self.assertEqual(data["handoffs"]["PreToolUse"][0]["matcher"], "*")
        self.assertTrue(data["handoffs"]["PreToolUse"][0]["hooks"][0]["command"].endswith("bin/handoffs-run agent-hook"))
        self.assertTrue(data["handoffs"]["Stop"][0]["command"].endswith("bin/handoffs-run agent-hook"))
        self.assertIn("{'PreToolUse': 1, 'Stop': 1}", inst("--status"))
        inst("--uninstall")
        self.assertEqual(json.loads(agy.read_text()), original)


if __name__ == "__main__":
    unittest.main()
