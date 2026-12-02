"""The event-complete per-attempt observer, the hook that starts it and the startup refresh (IR-02, unknown vs gone).

Time is a fake clock advanced by the observer's own sleep, so the debounce/grace/follow-up windows run instantly.
Controls: delayed report and late reply complete with no Herdr event; repeated/burst events give one record, one
notification and one observer; transient Herdr failure; server restart rebuilds from the ledger and recovers gone."""
import datetime as dt
import os
import threading

from tests.base import Case, iso
from tests.fakes import claude_transcript
from handoffs import hook, observer
from handoffs.observer import Observer

A = "X-20261107.a1"


class Clock:
    def __init__(self, script=None):
        self.t = dt.datetime.now().astimezone()
        self.script = sorted((script or {}).items())   # [(seconds from start, action)]
        self.start = self.t
        self.slept = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += dt.timedelta(seconds=s)
        self.slept += s
        while self.script and (self.t - self.start).total_seconds() >= self.script[0][0]:
            self.script.pop(0)[1]()


class ObserverRun(Case):
    def setUp(self):
        super().setUp()
        self.cfg.update(settle_s=20, stable_s=0, report_grace_s=60, followup_s=600, tick_s=2, herdr_recheck_s=30)

    def idle_handoff(self, report=None):
        self.register(kind="claude", name="cl-x", report=report, minutes_ago=10)
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="idle", session="s1", cwd="/w")

    def reply(self, text="ACK X-20261107.a1\n- done"):
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "s1", [(iso(0), text, {}, "m1")], prompt_t=iso(10))

    def observe(self, clock, detached=True):
        return Observer(A, self.herdr, self.ledger, self.cfg, clock=clock).run(detached=detached, sleep=clock.sleep)

    def test_late_reply_completes_without_a_second_herdr_event(self):
        self.idle_handoff()
        clock = Clock({45: self.reply})                       # the transcript is flushed 45 s after the idle
        self.assertEqual(self.observe(clock), "completed")
        self.assertEqual(self.phases(), ["created", "working", "no_ack", "completed"])
        gets = self.fake.of("agent", "get")
        self.assertLessEqual(len(gets), 1 + clock.slept // 30 + 1)   # Herdr re-read only every herdr_recheck_s
        # no transcript at all when the debounce ended: ACK unknown (never completed), then the reply completes it
        self.assertEqual([n[2] for n in self.fake.of("notification", "show")], ["cl-x: ACK unknown", "cl-x: ACK ✓"])

    def test_delayed_report_file_completes(self):
        rep = self.tmp / "R.md"
        self.idle_handoff(report=str(rep))
        self.reply()
        clock = Clock({200: lambda: rep.write_text("late")})   # after the grace: no_report first, then completed
        self.assertEqual(self.observe(clock), "completed")
        self.assertEqual(self.phases()[-2:], ["no_report", "completed"])
        self.assertEqual(self.entry()["usage"]["source"]["kind"], "transcript")

    def test_report_before_reply(self):
        rep = self.tmp / "R.md"
        rep.write_text("early")
        self.idle_handoff(report=str(rep))
        clock = Clock({10: self.reply})                       # within the debounce: no no_ack at all
        self.assertEqual(self.observe(clock), "completed")
        self.assertEqual(self.phases(), ["created", "working", "completed"])

    def test_no_ack_is_bounded_by_the_followup_window(self):
        self.idle_handoff()
        clock = Clock()
        self.assertEqual(self.observe(clock), "no_ack")
        self.assertLess(clock.slept, 20 + 600 + 10)
        self.assertEqual(self.entry()["ack_state"], "unknown")       # no transcript: unknown, not completed

    def test_detached_observer_stops_when_the_agent_works_again(self):
        self.idle_handoff()
        clock = Clock({30: lambda: self.fake.set_status("w1:p5", "working")})
        self.cfg["herdr_recheck_s"] = 10
        self.assertEqual(self.observe(clock), "working")
        self.assertLess(clock.slept, 60)

    def test_transient_herdr_failure_is_retried_never_gone(self):
        self.idle_handoff()
        self.reply()
        self.fake.fail = {"agent get": 3}
        self.cfg["herdr_recheck_s"] = 4
        clock = Clock()
        self.assertEqual(self.observe(clock), "completed")
        self.assertNotIn("gone", self.phases())

    def test_single_observer_per_attempt(self):
        with observer.single(A) as first:
            with observer.single(A) as second:
                self.assertEqual((first, second), (True, False))
        with observer.single(A) as again:
            self.assertTrue(again)


class Hook(Case):
    def setUp(self):
        super().setUp()
        self.spawned = []
        self.spawn = self.spawned.append

    def event(self, status=None, pane="w1:p5", kind="pane_agent_status_changed"):
        return hook.handle_event({"event": kind, "data": {"pane_id": pane, "agent_status": status}},
                                 self.herdr, self.ledger, dict(self.cfg, observer_spawn=True), spawn=self.spawn)

    def test_untracked_pane_costs_no_herdr_call(self):
        self.event("idle", pane="w1:p99")
        self.assertEqual(self.fake.calls, [])

    def test_repeated_blocked_events_one_record_one_notification(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="blocked")
        self.fake.screens["w1:p5"] = {"visible": "Allow command? [y/n]\n"}
        for _ in range(5):
            self.event("blocked")
        self.assertEqual(self.phases().count("needs_user"), 1)
        self.assertEqual(len(self.fake.of("notification", "show")), 1)
        meta = self.fake.of("pane", "report-metadata")[0]
        for tok in ("ho_v=1", "ho_attempt=X-20261107.a1", "ho_phase=needs_user", "blocked=needs you"):
            self.assertIn(tok, meta)
        self.assertFalse(any("Allow command" in a for a in meta))   # screen text never enters metadata

    def test_burst_of_concurrent_events_one_transition(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="blocked")
        ts = [threading.Thread(target=self.event, args=("blocked",)) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(self.phases().count("needs_user"), 1)
        self.assertEqual(len(self.fake.of("notification", "show")), 1)

    def test_idle_records_the_transition_and_starts_the_observer_without_deciding(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="idle")
        self.fake.screens["w1:p5"] = {"recent": "… exactly: ACK X-20261107.a1"}
        res = self.event("idle")
        self.assertEqual(self.spawned, [A])
        self.assertEqual(res["pending"], "settling")
        e = self.entry()
        self.assertEqual((e["phase"], e["status"]), ("working", "idle"))
        self.assertIsNotNone(e["idle_since"])
        self.event("idle")                                   # repeated: one status record, a second spawn exits at once
        self.assertEqual(sum(1 for r in self.ledger.records() if r["event"] == "status"), 1)

    def test_transient_failure_on_pane_closed_is_not_gone(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="working")
        self.fake.fail = {"agent get": 1}
        self.event(kind="pane_closed")
        self.assertNotIn("gone", self.phases())
        self.assertEqual(self.fake.of("notification", "show"), [])
        del self.fake.agents["w1:p5"]
        self.event(kind="pane_closed")
        self.assertEqual(self.entry()["phase"], "gone")

    def tab_closed(self, tab):
        return hook.handle_event({"event": "tab_closed", "data": {"workspace_id": "w1", "tab_id": tab}},
                                 self.herdr, self.ledger, dict(self.cfg, observer_spawn=True), spawn=self.spawn)

    def test_tab_closed_rechecks_its_hand_off_and_marks_it_gone(self):   # F-P3-1 (live 07/11: no pane event)
        self.register()
        self.ledger.append("phase", A, phase="no_ack", detail="reply without ACK", source={}, ack_state="absent")
        self.tab_closed("w1:t5")                         # the agent is no longer in Herdr: not found
        self.assertEqual(self.entry()["phase"], "gone")

    def test_tab_closed_with_a_transient_failure_is_not_gone(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="working")
        self.fake.fail = {"agent get": 1}
        self.tab_closed("w1:t5")
        self.assertNotIn("gone", self.phases())

    def test_tab_closed_of_an_untracked_or_final_tab_costs_no_herdr_call(self):
        self.tab_closed("w1:t99")
        self.register()
        self.ledger.append("phase", A, phase="completed", detail="ACK", source={})
        self.tab_closed("w1:t5")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.entry()["phase"], "completed")

    def test_tab_created_events_do_nothing(self):
        hook.handle_event({"event": "tab_created", "data": {"workspace_id": "w1", "tab": {"label": "pi-r2-s1"}}},
                          self.herdr, self.ledger, self.cfg)
        self.assertEqual(self.fake.calls, [])


class Restart(Case):
    """A Herdr server restart: no process keeps state; the startup hook rebuilds everything from the ledger."""

    def setUp(self):
        super().setUp()
        self.spawned = []

    def refresh(self):
        return hook.refresh_all(self.herdr, self.ledger, dict(self.cfg, observer_spawn=True),
                                spawn=self.spawned.append)

    def test_persisted_gone_is_recovered_when_the_agent_is_live(self):
        self.register()
        self.ledger.append("phase", A, phase="gone", detail="agent not found", source={"kind": "herdr"})
        self.fake.add_agent("w1:p5", "codex-x", status="working")
        out = self.refresh()
        self.assertEqual(out[0]["phase"], "working")
        self.assertEqual(self.phases()[-2:], ["gone", "working"])
        self.assertTrue(any(c[:2] == ["pane", "report-metadata"] for c in self.fake.calls))

    def test_unknown_at_startup_changes_nothing_and_retries_in_an_observer(self):
        self.register()
        self.fake.fail = {"agent get": 1}
        out = self.refresh()
        self.assertEqual(out[0]["phase"], "working")
        self.assertEqual(self.spawned, [A])

    def test_idle_hand_off_gets_its_observer_back(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="idle")
        self.refresh()
        self.assertEqual(self.spawned, [A])

    def test_final_hand_offs_only_get_their_tokens_back(self):
        self.register()
        self.ledger.append("phase", A, phase="completed", detail="ACK", source={"kind": "t"})
        self.ledger.append("usage", A, output_tokens=41234, wall_s=1385, source={"kind": "transcript"})
        self.fake.add_agent("w1:p5", "codex-x", status="idle")
        self.refresh()
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.fake.of("agent", "get"), [])
        self.assertIn("ho_phase=completed", self.fake.of("pane", "report-metadata")[0])
        self.assertIn("ho_usage=41.2k out · 23 min", self.fake.of("pane", "report-metadata")[0])
