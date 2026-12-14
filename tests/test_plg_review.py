"""PLG-3..7 contract checks with disposable state, a fake CLI and synthetic agent events."""
import concurrent.futures
import json
import os
import runpy
import subprocess
import sys
import time
import unittest
from pathlib import Path

from tests.base import Case
from tests.fakes import FakeSocket
from handoffs import live, titles

ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, "-I", "-B", str(ROOT / "bin/handoffs")]
NATIVE = [os.environ.get("HANDOFFS_BIN") or str(ROOT / "rust/target/release/handoffs")]
PANE = "w1:p1"
ON = {"agent_tree": True, "agent_action": True}


def event(name, **fields):
    return {"hook_event_name": name, "session_id": "root", **fields}


class Projection(Case):
    def setUp(self):
        super().setUp()
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps(ON))
        self.fake.add_agent(PANE, name="sample")
        fake_state = self.tmp / "fake.json"
        fake_state.write_text(json.dumps(self.fake.state()))
        self.state = self.tmp / "state"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        self.env.update(HANDOFFS_STATE_DIR=str(self.state), HANDOFFS_CONFIG_DIR=str(self.tmp),
                        HERDR_BIN_PATH=str(ROOT / "tests/fake_herdr_cli.py"), FAKE_HERDR_STATE=str(fake_state),
                        HERDR_ENV="1", HERDR_PANE_ID=PANE, HERDR_TAB_ID="w1:t1",
                        HERDR_SOCKET_PATH=str(self.tmp / "absent.sock"))

    def builds(self):
        if not Path(NATIVE[0]).is_file():
            self.skipTest("build the release binary to check both adapters")
        return (PYTHON, NATIVE)

    def cli(self, build, *args, payload=None, **env):
        p = subprocess.run([*build, *args], input=json.dumps(payload), capture_output=True, text=True,
                           env=self.env | env, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_mixed_writers_share_one_lock_and_recover_a_partial_file(self):
        builds = self.builds()
        sock = FakeSocket()
        self.addCleanup(sock.close)
        self.env["HERDR_SOCKET_PATH"] = sock.path
        folder = self.state / "live"
        folder.mkdir(parents=True)
        (folder / "w1_p1.lock").touch()    # a previous owner exited
        state_file = folder / "w1_p1.json"
        state_file.write_text("{")
        self.assertEqual(self.cli(PYTHON, "agent-hook", payload=event("Stop")), "")

        def run_child(i):
            return self.cli(builds[i % 2], "agent-hook", payload=event("SubagentStart", agent_id=f"c{i}"))

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(list(pool.map(run_child, range(12))), [""] * 12)
        state = json.loads(state_file.read_text())
        self.assertEqual(state["seq"], 13)
        self.assertEqual(set(state["children"]), {f"c{i}" for i in range(12)})
        self.assertEqual([r["params"]["tokens"] for r in sock.requests],
                         [{"ho_sub": f"{n} sub"} for n in range(1, 13)])
        self.assertEqual(set(self.state.iterdir()), {folder})

    def test_large_unused_fields_nonobjects_and_unusual_pane(self):
        for i, build in enumerate(self.builds()):
            state = self.tmp / f"state-{i}"
            env = {"HANDOFFS_STATE_DIR": str(state), "HERDR_PANE_ID": "../sample/pane"}
            for payload in ([], None, False, {"hook_event_name": []}):
                self.assertEqual(self.cli(build, "agent-hook", payload=payload, **env), "")
            self.assertFalse(state.exists())
            payload = event("PreToolUse", agent_id="id", agent_type="type\n\x07x", tool_name="Read",
                            tool_input={"file_path": "synthetic-marker" * 16000}, prompt="synthetic-marker",
                            cwd="/synthetic-marker", session_id=[])
            self.assertEqual(self.cli(build, "agent-hook", payload=payload, **env), "")
            files = list((state / "live").glob("*.json"))
            self.assertEqual(len(files), 1)
            self.assertNotIn("synthetic-marker", files[0].read_text())
            self.assertEqual(json.loads(files[0].read_text())["children"]["id"]["type"], "type x")

    def test_board_respects_each_flag(self):
        self.cli(PYTHON, "agent-hook", payload=event("PreToolUse", tool_name="Edit"))
        self.cli(PYTHON, "agent-hook", payload=event("PreToolUse", agent_id="c", tool_name="Read"))
        for build in self.builds():
            for cfg in ({"agent_tree": True}, {"agent_action": True}):
                with self.subTest(build=build[-1], cfg=cfg):
                    self.config.write_text(json.dumps(cfg))
                    row = json.loads(self.cli(build, "status", "--json"))["handoffs"][0]
                    if cfg.get("agent_tree"):
                        self.assertEqual((row["action"], [c["action"] for c in row["children"]]), (None, [None]))
                    else:
                        self.assertEqual((row["action"], row["children"]), ("editing", []))

    def test_status_line_uses_pane_when_only_a_terminal_title_is_available(self):
        sock = FakeSocket()
        self.addCleanup(sock.close)
        sock.agents = [{"pane_id": "w1:p2", "agent_status": "blocked",
                        "terminal_title_stripped": "fixture-document.txt", "agent": "claude"}]
        for build in self.builds():
            with self.subTest(build=build[-1]):
                line = self.cli(build, "statusline", HERDR_SOCKET_PATH=sock.path)
                self.assertNotIn("fixture-document.txt", line)

    def test_status_line_leaves_pristine_state_dir_absent(self):
        for i, build in enumerate(self.builds()):
            with self.subTest(build=build[-1]):
                state = self.tmp / f"fresh-{i}"
                self.assertEqual(self.cli(build, "statusline", payload={"context_window": {"used_percentage": 42}},
                                          HANDOFFS_STATE_DIR=str(state)), "ctx 42%\n")
                self.assertFalse(state.exists())

    def test_child_session_first_then_root_keeps_child(self):
        for i, build in enumerate(self.builds()):
            with self.subTest(build=build[-1]):
                state = self.tmp / f"order-{i}"
                for ev in [event("SubagentStart", session_id="child-session", agent_id="c"), event("PreToolUse",
                                                                                                 tool_name="Agent")]:
                    self.cli(build, "agent-hook", payload=ev, HANDOFFS_STATE_DIR=str(state))
                saved = json.loads((state / "live/w1_p1.json").read_text())
                self.assertEqual((saved["session"], list(saved["children"])), ("root", ["c"]))

    def test_native_and_python_read_the_same_schema_version(self):
        folder = self.state / "live"
        folder.mkdir(parents=True)
        # JSON has distinct boolean and integer types. A non-version must be ignored.
        st = live.new_state(PANE, "root") | {"v": True, "action": {"name": "reading", "ts": int(time.time())}}
        (folder / "w1_p1.json").write_text(json.dumps(st))
        for build in self.builds():
            with self.subTest(build=build[-1]):
                row = json.loads(self.cli(build, "status", "--json"))["handoffs"][0]
                self.assertIsNone(row["action"])


class Ownership(Case):
    def test_foreign_side_record_cannot_select_a_different_tab(self):
        entry = self.register()
        self.fake.tabs.update({entry["tab"]: "original", "w1:t9": "other"})
        titles._save(entry["attempt"], {"attempt": entry["attempt"], "tab": "w1:t9", "original": "other",
                                        "set": "previous"})
        titles.sync(self.herdr, entry, {"tab_titles": True})
        self.assertEqual(self.fake.tabs["w1:t9"], "other")

    def test_person_can_select_the_original_label(self):
        entry = self.register()
        self.fake.tabs[entry["tab"]] = "original"
        cfg = {"tab_titles": True}
        titles.sync(self.herdr, entry, cfg)
        self.fake.tabs[entry["tab"]] = "original"
        titles.sync(self.herdr, entry | {"phase": "completed"}, cfg)
        self.assertEqual(self.fake.tabs[entry["tab"]], "original")

    def test_install_uninstall_preserves_foreign_commands_and_structure(self):
        path = self.tmp / "claude.json"
        original = {"statusLine": {"type": "command", "command": "/tools/my-handoffs-run statusline"},
                    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/tools/my-handoffs-run agent-hook"}]}],
                              "PreToolUse": []}}
        path.write_text(json.dumps(original))
        codex = self.tmp / "codex.json"
        codex.write_text("{}")
        for flags in (["--statusline"], ["--uninstall"]):
            subprocess.run([sys.executable, "-I", str(ROOT / "bin/install-agent-hooks"), "--claude", str(path),
                            "--codex", str(codex), *flags], capture_output=True, check=True, timeout=5)
        with self.subTest("foreign entries"):
            self.assertEqual(json.loads(path.read_text()), original)
        with self.subTest("absent hooks key"):
            self.assertEqual(json.loads(codex.read_text()), {})


class Coverage(unittest.TestCase):
    def test_notification_classes_agent_changes_and_initial_exit(self):
        fold = runpy.run_path(str(ROOT / "bin/notify-report"))["fold"]

        def status(t, agent, state):
            return {"_t": t, "pane": "p", "src": "herdr", "event": "pane_agent_status_changed",
                    "agent": agent, "status": state}
        records = [status(0, "claude", "blocked"),
                   {"_t": 1, "pane": "p", "src": "native", "agent": "claude", "type": "auth_success"},
                   status(5, "codex", "working"), status(10, "codex", "done"),
                   {"_t": 11, "pane": "q", "agent": "codex", "src": "herdr", "event": "pane_exited"}]
        rep = fold(records)
        with self.subTest("unrelated native event"):
            self.assertEqual([r["what"] for r in rep["unmatched"]], ["auth_success"])
        with self.subTest("kind at change"):
            self.assertEqual(rep["matrix"].get("claude", {}).get("needs you", {}).get("herdr"), 1)
        with self.subTest("exit observed directly"):
            self.assertEqual(rep["matrix"]["codex"].get("exit", {}).get("herdr"), 1)


class Delivery(Case):
    def test_record_each_successful_token_independently(self):
        from handoffs.herdr import HerdrError

        accepted = {}

        class Transport:
            def report_socket(self, pane, tokens, ttl, timeout):
                if "ho_action" in tokens:
                    raise HerdrError("temporarily unavailable")
                accepted.update(tokens)

        transport = Transport()

        def first(st):
            st = live.apply(st, event("SubagentStart", agent_id="c"), 1000, ON)
            return live.apply(st, event("PreToolUse", tool_name="Edit"), 1000, ON)

        live.update(PANE, first, transport, ON, 1000)
        self.assertEqual(accepted["ho_sub"], "1 sub")
        live.update(PANE, lambda st: live.apply(st, event("SubagentStop", agent_id="c"), 1001, ON),
                    transport, ON, 1001)
        self.assertIsNone(accepted["ho_sub"])

    def test_republished_action_expires_at_its_observation_deadline(self):
        deadlines = []

        class Transport:
            def report_socket(self, pane, tokens, ttl, timeout):
                if tokens.get("ho_action"):
                    deadlines.append(now + ttl / 1000)
        now = 1000

        def apply_hook(ev):
            live.update(PANE, lambda st: live.apply(st, ev, now, ON), Transport(), ON, now)

        apply_hook(event("PreToolUse", tool_name="Edit"))
        now = 1100
        apply_hook(event("SubagentStart", agent_id="c"))
        self.assertIsNone(live.view(live.load(PANE), 1121, ON)["action"])
        self.assertLessEqual(deadlines[-1], 1121)

    def test_agent_departure_preserves_restoration_for_a_surviving_tab(self):
        entry = self.register()
        tab = entry["tab"]
        self.fake.tabs[tab] = "original"
        titles.sync(self.herdr, entry, {"tab_titles": True})
        titles.sync(self.herdr, entry | {"phase": "gone"}, {"tab_titles": True})
        titles.sync(self.herdr, entry | {"phase": "gone"}, {"tab_titles": False})
        self.assertEqual(self.fake.tabs[tab], "original")
