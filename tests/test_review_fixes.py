"""Regression tests for the fixes to the 18/11 Codex review (PLG-REVIEW-20261118.a1) that its own tests
(test_plg_review.py) do not reach: the hook's deadline (H02), the closed-pane tombstone (M11), pruning only on a
well-formed listing (M12), the notification vocabulary (M13), the observer behind a failing projection (M10), the
confirmed stop (L05), cell-width titles (L04) and the stopped-child memory (M04)."""
import fcntl
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.base import Case
from tests.fakes import FakeSocket
from handoffs import display, hook, live, paths, titles
from handoffs.herdr import Herdr, HerdrError

ROOT = Path(__file__).resolve().parent.parent
NATIVE = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")
BUILDS = [[sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")]] + ([[str(NATIVE)]] if NATIVE.exists() else [])
ON = {"agent_tree": True, "agent_action": True}


class Hook(Case):
    def setUp(self):
        super().setUp()
        self.sock = FakeSocket()
        self.addCleanup(self.sock.close)
        (self.tmp / "cfg").mkdir()
        (self.tmp / "cfg" / "config.json").write_text(json.dumps(ON | {"notify_audit": True}))

    def run_hook(self, argv, payload, state):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        env.update(HANDOFFS_STATE_DIR=str(state), HANDOFFS_CONFIG_DIR=str(self.tmp / "cfg"), HERDR_ENV="1",
                   HERDR_PANE_ID="w1:p1", HERDR_SOCKET_PATH=self.sock.path)
        t = time.monotonic()
        p = subprocess.run([*argv, "agent-hook"], input=json.dumps(payload), capture_output=True, text=True,
                           env=env, timeout=20)
        return p, time.monotonic() - t

    def test_a_held_lock_ends_the_hook_within_its_budget(self):
        for i, argv in enumerate(BUILDS):
            with self.subTest(argv[-1]):
                state = self.tmp / f"s{i}"
                (state / "live").mkdir(parents=True)
                fd = os.open(state / "live" / "w1_p1.lock", os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    p, took = self.run_hook(argv, {"hook_event_name": "PreToolUse", "tool_name": "Read"}, state)
                finally:
                    os.close(fd)
                self.assertEqual((p.returncode, p.stdout), (0, ""), p.stderr)
                self.assertLess(took, live.BUDGET_S + 1.5)
                self.assertGreater(took, live.BUDGET_S - 0.5)
                self.assertFalse((state / "live" / "w1_p1.json").exists())

    def test_a_closed_pane_is_not_written_again_by_a_late_event(self):
        for i, argv in enumerate(BUILDS):
            with self.subTest(argv[-1]):
                state = self.tmp / f"t{i}"
                with mock.patch.dict(os.environ, {"HANDOFFS_STATE_DIR": str(state)}):
                    live.update("w1:p1", lambda st: live.new_state("w1:p1", "s"), Herdr(socket_path=self.sock.path),
                                ON, int(time.time()))
                    live.forget("w1:p1")
                late = {"hook_event_name": "PreToolUse", "tool_name": "Read", "session_id": "s"}
                p, _ = self.run_hook(argv, late, state)   # the closed agent's own late event
                self.assertEqual(p.returncode, 0)
                self.assertFalse((state / "live" / "w1_p1.json").exists())
                self.assertTrue((state / "live" / "w1_p1.lock").exists())   # the same inode for every process
                p, _ = self.run_hook(argv, late | {"session_id": "new"}, state)   # a new agent in the pane (N01)
                self.assertEqual(json.loads((state / "live" / "w1_p1.json").read_text())["session"], "new")

    def test_notification_types_are_a_fixed_vocabulary(self):
        for i, argv in enumerate(BUILDS):
            with self.subTest(argv[-1]):
                state = self.tmp / f"n{i}"
                for t in ("permission_prompt", "sample category", 7):
                    self.run_hook(argv, {"hook_event_name": "Notification", "notification_type": t,
                                         "message": "secret"}, state)
                lines = [json.loads(x) for x in (state / "notify-audit.jsonl").read_text().splitlines()]
                self.assertEqual([x["type"] for x in lines], ["permission_prompt", "other", "other"])
                self.assertNotIn("secret", json.dumps(lines))


class Plugin(Case):
    def test_a_malformed_listing_never_prunes(self):
        class Proc:
            returncode, stdout, stderr = 0, "{}", ""
        h = Herdr(bin_path="herdr", runner=lambda *a, **k: Proc())
        with self.assertRaises(HerdrError):
            h.agents_strict()
        self.assertEqual(h.agents(), [])   # the lenient reader, for display, still says "none"
        self.cfg.update(ON)
        live.update("w1:p1", lambda st: live.new_state("w1:p1", "s"), Herdr(socket_path="/nonexistent"), ON,
                    int(time.time()))
        hook.refresh_all(h, self.ledger, self.cfg)
        self.assertIsNotNone(live.load("w1:p1"))

    def test_a_failing_projection_does_not_stop_the_observer(self):
        self.cfg.update(ON)
        with mock.patch.object(live, "settle", side_effect=OSError("disk full")), \
                mock.patch.object(hook.observer, "Observer") as obs:
            obs.return_value.step.return_value = {"status": "working", "entry": None}
            with mock.patch.object(self.ledger, "by_pane", return_value={"attempt": "A.a1", "phase": "working",
                                                                         "closed": False}):
                hook.handle_event({"event": "pane_agent_status_changed",
                                   "data": {"pane_id": "w1:p1", "agent_status": "blocked"}},
                                  self.herdr, self.ledger, self.cfg)
        obs.return_value.step.assert_called_once()

    def test_stop_reports_failure_when_the_process_outlives_the_wait(self):
        proc = self.tmp / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "stat").write_text("4242 (handoffs-native) S 1 1 1")
        self.assertFalse(paths.wait_gone(4242, proc, timeout=0.1))
        (proc / "4242" / "stat").write_text("4242 (handoffs-native) Z 1 1 1")
        self.assertTrue(paths.wait_gone(4242, proc, timeout=0.1))
        self.assertTrue(paths.wait_gone(4243, proc, timeout=0.1))


class Rules(unittest.TestCase):
    def test_titles_are_cut_by_terminal_cells(self):
        self.assertEqual(display.cut_cells("● a1 漢字漢字漢字", 10), "● a1 漢字")
        self.assertEqual(display.cut_cells("● a1 ab", 24), "● a1 ab")
        self.assertEqual(display.cut_cells("x 漢", 3), "x")

    def test_stopped_children_are_remembered_beyond_display(self):
        st = live.apply(live.new_state("p", ""), {"hook_event_name": "SubagentStop", "agent_id": "c"}, 1000, ON)
        self.assertIn("c", st["stopped"])
        st = live.apply(st, {"hook_event_name": "SubagentStart", "agent_id": "c"}, 1200, ON)
        self.assertEqual(st["children"], {})
        st = live.apply(st, {"hook_event_name": "Stop", "session_id": "s"}, 1000 + 4 * 900 + 1, ON)
        self.assertNotIn("c", st.get("stopped") or {})   # forgotten after 4 x tree_ttl_s



class SecondRound(Case):
    """Round two (re-review PLG-REVIEW-20261118.a2): fixes its own tests (test_plg_rereview.py) do not reach."""

    def test_a_peer_that_closes_without_a_reply_is_not_a_delivery(self):
        import socket
        import threading
        path = str(self.tmp / "mute.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen(4)

        def mute():
            for _ in range(2):
                c, _ = srv.accept()
                c.makefile("rb").readline()
                c.close()
        threading.Thread(target=mute, daemon=True).start()
        with self.assertRaises(HerdrError):
            Herdr(socket_path=path).report_socket("w1:p1", {"ho_action": "reading"}, 1000, timeout=2)
        st = live.apply(live.new_state("w1:p1", ""), {"hook_event_name": "PreToolUse", "session_id": "s",
                                                      "tool_name": "Read"}, int(time.time()), ON)
        live.update("w1:p1", lambda _: st, Herdr(socket_path=path), ON, int(time.time()))
        self.assertEqual(live.load("w1:p1")["reported"]["ho_action"]["value"], "?")
        srv.close()

    def test_a_spent_budget_never_takes_the_lock(self):
        live.live_dir()
        with live._locked("w1_p9", time.monotonic() - 1) as mine:
            self.assertFalse(mine)

    def test_incomplete_child_records_are_dropped_on_load(self):
        st = live.new_state("w1:p1", "s") | {"children": {"ok": {"type": "x", "state": "running", "start": 1,
                                                                   "end": None, "seen": 1, "action": None,
                                                                   "action_ts": None},
                                                            "bad": {"type": "x"}, "worse": 3,
                                                            "float": {"state": "done", "seen": 1.5}},
                                              "action": {"name": "reading"}}
        (live.live_dir() / "w1_p1.json").write_text(json.dumps(st))
        got = live.load("w1:p1")
        self.assertEqual((list(got["children"]), got["action"]), (["ok"], None))
        self.cfg.update(ON)
        live.settle("w1:p1", "idle", Herdr(socket_path="/nonexistent"), self.cfg)   # no KeyError

    def test_the_subagent_deadline_counts_only_shown_children(self):
        st = {"children": {"old": {"state": "running", "seen": 1000}, "new": {"state": "running", "seen": 4500}}}
        self.assertEqual(live.deadlines(st, 4700, ON)["ho_sub"], 5400)

    def test_tombstones_must_be_well_formed_and_not_in_the_future(self):
        d = live.live_dir()
        now = int(time.time())
        for text, held in ((json.dumps({"t": now, "session": "s"}), True), (f"{now:_}", False), ("garbage", False),
                           (json.dumps({"t": now + 3600, "session": "s"}), False),
                           (json.dumps({"t": now - live.GONE_S - 1, "session": "s"}), False)):
            with self.subTest(text=text):
                (d / "w1_p1.gone").write_text(text)
                self.assertEqual(live._suppressed("w1_p1", now, "s"), held)
                self.assertFalse(live._suppressed("w1_p1", now, "another"))

    def test_audit_validators_reject_a_trailing_newline(self):
        from handoffs import audit
        got = audit.herdr_fields("pane_agent_detected", "w1:p1\n", {"agent": "codex\n"})
        self.assertEqual((got["pane"], got["agent"]), ("other", "other"))

    def test_rocket_titles_fit_their_cells(self):
        title = display.cut_cells("● a1 " + "\U0001F680" * 20, 20)
        self.assertEqual(sum(display.cells(c) for c in title), 19)
        self.assertEqual(display.cells("́"), 0)   # a combining accent takes no cell

    def test_a_release_survives_turning_titles_off_and_on(self):
        entry = self.register()
        self.fake.tabs[entry["tab"]] = "original"
        titles.sync(self.herdr, entry, {"tab_titles": True})
        self.fake.tabs[entry["tab"]] = "original"   # the person picks the original label back
        titles.sync(self.herdr, entry, {"tab_titles": False})
        titles.sync(self.herdr, entry | {"phase": "completed"}, {"tab_titles": True})
        self.assertEqual(self.fake.tabs[entry["tab"]], "original")

    def test_a_tab_without_an_original_label_is_never_taken(self):
        entry = self.register()
        self.fake.tabs[entry["tab"]] = ""
        self.assertIsNone(titles.sync(self.herdr, entry, {"tab_titles": True}))
        self.assertEqual(self.fake.tabs[entry["tab"]], "")


if __name__ == "__main__":
    unittest.main()
