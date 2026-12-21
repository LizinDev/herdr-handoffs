"""`handoffs watch` over the fake Herdr socket (events.subscribe) and without a socket (bounded polling)."""
import io
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

from handoffs import watch
from handoffs.herdr import Herdr, HerdrError
from tests.base import Case, iso
from tests.fakes import FakeSocket, claude_transcript

A = "X-20261107.a1"


class SubscriptionTests(unittest.TestCase):
    def test_manifest_delivers_pane_closed(self):
        import tomllib
        from pathlib import Path
        manifest = Path(__file__).resolve().parents[1] / "herdr-plugin.toml"
        events = tomllib.loads(manifest.read_text())["events"]
        self.assertTrue(any(e["on"] == "pane.closed" and e["command"][-1] == "hook" for e in events))

    def test_partial_event_survives_quiet_ticks(self):
        sock = Mock()
        sock.recv.side_effect = [b'{"result":{}}\n{"event":', *[TimeoutError()] * 4,
                                 b'"pane.closed","data":{"pane_id":"w1:p5"}}\n']
        herdr = Herdr()
        with patch.object(herdr, "_connect", return_value=sock) as connect:
            wake = watch.Events(herdr, "w1:p5")
            for _ in range(4):
                self.assertFalse(wake(0.01))
            self.assertTrue(wake(0.1))
            connect.assert_called_once()
            wake.gen.close()

    def test_invalid_handshake_closes_socket(self):
        sock = Mock()
        sock.recv.return_value = b"invalid\n"
        herdr = Herdr()
        with patch.object(herdr, "_connect", return_value=sock), self.assertRaises(HerdrError):
            herdr.subscribe([])
        sock.close.assert_called_once()


class Watch(Case):
    def setUp(self):
        super().setUp()
        self.sock = FakeSocket()
        self.herdr = Herdr(bin_path="herdr", runner=self.fake, socket_path=self.sock.path)
        self.addCleanup(self.sock.close)
        self.cfg.update(settle_s=0.3, stable_s=0, report_grace_s=0.5, followup_s=1.5, tick_s=0.1, herdr_recheck_s=5)

    def reply(self, text=f"ACK {A}\n- fine"):
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "s1", [(iso(0), text, {}, "m1")], prompt_t=iso(10))

    def drive(self, steps, **kw):
        """steps: [(delay s, action)] where action is a status string, None (pane closed) or a callable."""
        def play():
            for delay, act in steps:
                time.sleep(delay)
                if act is None:
                    self.fake.agents.pop("w1:p5", None)
                    self.sock.events.put({"event": "pane.closed", "data": {"pane_id": "w1:p5"}})
                elif callable(act):
                    act()
                else:
                    self.fake.set_status("w1:p5", act)
                    self.sock.push("w1:p5", act)
        threading.Thread(target=play, daemon=True).start()
        out = io.StringIO()
        code = watch.run(A, herdr=self.herdr, ledger=self.ledger, cfg=self.cfg, out=out, timeout_s=10, **kw)
        return code, [ln for ln in out.getvalue().splitlines() if ln]

    def handoff(self, status="working", report=None):
        self.register(kind="claude", name="cl-x", report=report)
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status=status, session="s1", cwd="/w")

    def test_only_actionable_lines_and_exit_on_completed(self):
        self.handoff()
        self.fake.screens["w1:p5"] = {"visible": "Allow? [y/n]"}
        code, lines = self.drive([(0.1, "blocked"), (0.1, "working"), (0.1, self.reply), (0.0, "idle")],
                                 blocked="print")
        self.assertEqual(code, 0)
        self.assertEqual([ln.split()[1] for ln in lines], ["NEEDS_USER", "COMPLETED"])
        self.assertEqual(self.sock.requests[0]["params"]["subscriptions"][0],
                         {"type": "pane.agent_status_changed", "pane_id": "w1:p5"})

    def test_early_settle_is_not_reported(self):
        # idle for 0.1 s then working again (the herdr-local early-settle trap): no NO_ACK line
        self.handoff()
        code, lines = self.drive([(0.1, "idle"), (0.1, "working"), (0.1, self.reply), (0.0, "idle")])
        self.assertEqual((code, [ln.split()[1] for ln in lines]), (0, ["COMPLETED"]))

    def test_the_prompt_on_screen_never_completes(self):
        self.handoff()
        self.fake.screens["w1:p5"] = {"recent": f"... must be exactly: ACK {A}\n"}
        code, lines = self.drive([(0.1, "idle")])
        self.assertEqual(code, 2)                              # bounded result after the follow-up window
        self.assertEqual([ln.split()[1] for ln in lines], ["ACK_UNKNOWN"])

    def test_late_report_completes_with_no_further_event(self):
        rep = self.tmp / "R.md"
        self.handoff(report=str(rep))
        self.reply()
        code, lines = self.drive([(0.1, "idle"), (1.0, lambda: rep.write_text("late"))])
        self.assertEqual(code, 0)
        self.assertEqual([ln.split()[1] for ln in lines], ["NO_REPORT", "COMPLETED"])

    def test_needs_user_is_left_to_herdr_when_the_plugin_is_enabled(self):
        self.fake.plugins = [{"plugin_id": "agent.handoffs", "enabled": True}]
        self.handoff()
        _code, lines = self.drive([(0.1, "blocked"), (0.1, "working"), (0.1, self.reply), (0.0, "idle")])
        self.assertEqual([ln.split()[1] for ln in lines], ["COMPLETED"])

    def test_exit_on_actionable_for_a_background_command(self):
        self.handoff()
        code, lines = self.drive([(0.1, lambda: self.reply("Which branch?")), (0.0, "idle")], exit_on="actionable")
        self.assertEqual(code, 2)
        self.assertEqual(lines[0].split()[1], "NO_ACK")
        self.assertIn("Which branch?", lines[0])

    def test_json_result_is_the_entry_that_ended_the_watch(self):
        # Another process records completed right after the NO_ACK that ends `--exit-on actionable`: the result keeps
        # the phase that gave exit code 2 (never "actionable" with phase "completed").
        self.handoff()
        since = self.ledger.since

        def racing_since(attempt, seq):
            recs = since(attempt, seq)
            if any(r.get("phase") == "no_ack" for r in recs):
                self.ledger.append("phase", attempt, phase="completed", detail="raced", source={"kind": "test"})
            return recs
        self.ledger.since = racing_since
        rec = {}
        code, lines = self.drive([(0.1, lambda: self.reply("Which branch?")), (0.0, "idle")], exit_on="actionable",
                                 record=rec)
        self.assertEqual((code, lines[0].split()[1]), (2, "NO_ACK"))
        self.assertEqual(self.ledger.entry(A)["phase"], "completed")
        self.assertEqual((rec["outcome"], rec["phase"]), ("actionable", "no_ack"))
        self.assertIn("Which branch?", rec["detail"])

    def test_gone_after_the_tab_closes(self):
        self.handoff()
        code, lines = self.drive([(0.1, None)])
        self.assertEqual((code, lines[-1].split()[1]), (1, "GONE"))

    def test_server_restart_resubscribes(self):
        self.handoff()
        code, _lines = self.drive([(0.1, lambda: self.sock.events.put(None)), (0.2, self.reply), (0.0, "idle")])
        self.assertEqual(code, 0)
        self.assertGreaterEqual(sum(1 for r in self.sock.requests if r["method"] == "events.subscribe"), 2)

    def test_polls_without_a_socket(self):
        self.herdr = Herdr(bin_path="herdr", runner=self.fake, socket_path=None)
        self.handoff(status="idle")
        self.reply()
        out = io.StringIO()
        self.assertEqual(watch.run("cl-x", herdr=self.herdr, ledger=self.ledger, cfg=self.cfg, out=out, poll=0.05), 0)
        self.assertIn(f"COMPLETED cl-x {A}", out.getvalue())

    def test_unknown_hand_off(self):
        out = io.StringIO()
        self.assertEqual(watch.run("nope", herdr=self.herdr, ledger=self.ledger, cfg=self.cfg, out=out), 1)
