"""test_hook_watch.py for the native build, as a black box: `handoffs watch` of the binary over the fake Herdr
socket (tests/fakes.FakeSocket, events.subscribe) and without a socket (bounded polling); the Herdr CLI is
tests/fake_herdr_cli.py with its state in a JSON file. Same scenarios and expectations as the Python tests."""
import fcntl
import json
import os
import subprocess
import threading
import time
import unittest
from pathlib import Path

from tests.base import Case, iso
from tests.fakes import FakeSocket, claude_transcript

ROOT = Path(__file__).resolve().parent.parent
BIN = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")
FAKE = Path(__file__).resolve().parent / "fake_herdr_cli.py"
A = "X-20261107.a1"


@unittest.skipUnless(BIN.is_file(), f"no native build at {BIN}")
class NativeWatch(Case):
    def setUp(self):
        super().setUp()
        self.sock = FakeSocket()
        self.addCleanup(self.sock.close)
        self.state = self.tmp / "fake-herdr.json"
        self.write_state({"agents": {}, "screens": {}, "calls": [], "tabs": {}, "panes_extra": [], "next": 5,
                          "start_result": "ok", "plugins": [], "fail": {}, "fail_mode": "refused", "seq": 0})
        d = Path(os.environ["XDG_CONFIG_HOME"]) / "herdr" / "plugins" / "config" / "agent.handoffs"
        d.mkdir(parents=True)
        (d / "config.json").write_text(json.dumps({"settle_s": 0.3, "stable_s": 0, "report_grace_s": 0.5,
                                                   "followup_s": 1.5, "tick_s": 0.1, "herdr_recheck_s": 5,
                                                   "observer_spawn": False}))

    # ---- the fake's state file, under the fake CLI's own lock -------------------------------------------------------

    def write_state(self, st):
        self.state.write_text(json.dumps(st))

    def edit(self, fn):
        with open(str(self.state) + ".lock", "a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            st = json.loads(self.state.read_text())
            fn(st)
            tmp = str(self.state) + ".tmp"
            Path(tmp).write_text(json.dumps(st))
            os.replace(tmp, self.state)

    def set_status(self, status):
        def f(st):
            st["seq"] += 1
            st["agents"]["w1:p5"].update(agent_status=status, state_change_seq=st["seq"])
        self.edit(f)

    def reply(self, text=f"ACK {A}\n- fine"):
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "s1", [(iso(0), text, {}, "m1")], prompt_t=iso(10))

    def handoff(self, status="working", report=None):
        self.register(kind="claude", name="cl-x", report=report)
        self.edit(lambda st: st["agents"].update({"w1:p5": {
            "pane_id": "w1:p5", "name": "cl-x", "agent": "claude", "agent_status": status, "cwd": "/w",
            "state_change_seq": 1, "tab_id": "w1:t5", "workspace_id": "w1",
            "agent_session": {"agent": "claude", "kind": "id", "value": "s1"}}}))

    def drive(self, steps, *args, socket=True, key=A):
        def play():
            for delay, act in steps:
                time.sleep(delay)
                if act is None:
                    self.edit(lambda st: st["agents"].pop("w1:p5", None))
                    self.sock.events.put({"event": "pane.closed", "data": {"pane_id": "w1:p5"}})
                elif callable(act):
                    act()
                else:
                    self.set_status(act)
                    self.sock.push("w1:p5", act)
        threading.Thread(target=play, daemon=True).start()
        env = dict(os.environ, HERDR_BIN_PATH=str(FAKE), FAKE_HERDR_STATE=str(self.state))
        if socket:
            env["HERDR_SOCKET_PATH"] = self.sock.path
        p = subprocess.run([str(BIN), "watch", key, "--timeout", "10", *args], capture_output=True, text=True,
                           env=env, timeout=60)
        return p.returncode, [ln for ln in p.stdout.splitlines() if ln]

    def tags(self, lines):
        return [ln.split()[1] for ln in lines]

    # ---- the scenarios of test_hook_watch.py ------------------------------------------------------------------------

    def test_only_actionable_lines_and_exit_on_completed(self):
        self.handoff()
        self.edit(lambda st: st["screens"].update({"w1:p5": {"visible": "Allow? [y/n]"}}))
        code, lines = self.drive([(0.2, "blocked"), (0.2, "working"), (0.1, self.reply), (0.0, "idle")],
                                 "--blocked", "print")
        self.assertEqual((code, self.tags(lines)), (0, ["NEEDS_USER", "COMPLETED"]))
        self.assertEqual(self.sock.requests[0]["params"]["subscriptions"][0],
                         {"type": "pane.agent_status_changed", "pane_id": "w1:p5"})

    def test_early_settle_is_not_reported(self):
        self.handoff()
        code, lines = self.drive([(0.2, "idle"), (0.1, "working"), (0.1, self.reply), (0.0, "idle")])
        self.assertEqual((code, self.tags(lines)), (0, ["COMPLETED"]))

    def test_the_prompt_on_screen_never_completes(self):
        self.handoff()
        self.edit(lambda st: st["screens"].update({"w1:p5": {"recent": f"... must be exactly: ACK {A}\n"}}))
        code, lines = self.drive([(0.2, "idle")])
        self.assertEqual((code, self.tags(lines)), (2, ["ACK_UNKNOWN"]))

    def test_late_report_completes_with_no_further_event(self):
        rep = self.tmp / "R.md"
        self.handoff(report=str(rep))
        self.reply()
        code, lines = self.drive([(0.2, "idle"), (1.2, lambda: rep.write_text("late"))])
        self.assertEqual((code, self.tags(lines)), (0, ["NO_REPORT", "COMPLETED"]))

    def test_needs_user_is_left_to_herdr_when_the_plugin_is_enabled(self):
        self.edit(lambda st: st.update(plugins=[{"plugin_id": "agent.handoffs", "enabled": True}]))
        self.handoff()
        _code, lines = self.drive([(0.2, "blocked"), (0.2, "working"), (0.1, self.reply), (0.0, "idle")])
        self.assertEqual(self.tags(lines), ["COMPLETED"])

    def test_exit_on_actionable_for_a_background_command(self):
        self.handoff()
        code, lines = self.drive([(0.2, lambda: self.reply("Which branch?")), (0.0, "idle")], "--exit-on", "actionable")
        self.assertEqual((code, lines[0].split()[1]), (2, "NO_ACK"))
        self.assertIn("Which branch?", lines[0])

    def test_gone_after_the_tab_closes(self):
        self.handoff()
        code, lines = self.drive([(0.2, None)])
        self.assertEqual((code, lines[-1].split()[1]), (1, "GONE"))

    def test_server_restart_resubscribes(self):
        self.handoff()
        code, _lines = self.drive([(0.2, lambda: self.sock.events.put(None)), (0.3, self.reply), (0.0, "idle")])
        self.assertEqual(code, 0)
        self.assertGreaterEqual(sum(1 for r in self.sock.requests if r["method"] == "events.subscribe"), 2)

    def test_polls_without_a_socket(self):
        self.handoff(status="idle")
        self.reply()
        code, lines = self.drive([], "--poll", "0.05", socket=False, key="cl-x")
        self.assertEqual(code, 0)
        self.assertIn(f"COMPLETED cl-x {A}", "\n".join(lines))

    def test_unknown_hand_off(self):
        code, lines = self.drive([], key="nope")
        self.assertEqual(code, 1)
        self.assertTrue(lines[0].startswith("ERROR no hand-off 'nope'"))


if __name__ == "__main__":
    unittest.main()
