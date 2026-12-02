"""assess.evaluate: the phase decision, with the facts gathered from fakes and fixture transcripts.

Controls (PHASE1 brief): the prompt contains the ACK but the agent never replies; report before reply, reply before
report, delayed report; a stale reply from an earlier attempt; transient Herdr failure is unknown, not gone."""
import datetime as dt
import os

from tests.base import Case, iso, ts
from tests.fakes import claude_transcript, codex_rollout
from handoffs import assess


class Evaluate(Case):
    def setUp(self):
        super().setUp()
        self.cfg.update(settle_s=20, stable_s=0, report_grace_s=60)

    def handoff(self, kind="claude", report=None, minutes_ago=10, status="idle", idle_s_ago=30, session="s1"):
        self.register(kind=kind, name="cl-x", report=report, minutes_ago=minutes_ago)
        self.fake.add_agent("w1:p5", "cl-x", kind=kind, status=status, session=session, cwd="/w")
        if status in ("idle", "done"):
            self.ledger.append("status", "X-20261107.a1", ts=iso(seconds_ago=idle_s_ago), status=status,
                               source={"kind": "test"})
        return self.entry()

    def decide(self, now=None):
        e = self.entry()
        live = self.herdr.lookup(e["pane"])
        facts = assess.gather(e, live, self.herdr)
        return assess.evaluate(e, live, facts, now or dt.datetime.now().astimezone(), self.cfg)

    def reply(self, text, minutes_ago=1, prompt="go"):
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "s1", [(iso(minutes_ago), text, {}, "m1")],
                          prompt=prompt, prompt_t=iso(10))

    # ---- IR-06: the prompt is not the reply -----------------------------------------------------------------------

    def test_prompt_contains_the_ack_but_the_agent_never_replies(self):
        prompt = "Attempt ID: X-20261107.a1. Read the brief /b.md ... must be exactly: ACK X-20261107.a1"
        self.handoff()
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "s1", [], prompt=prompt, prompt_t=iso(10))
        self.fake.screens["w1:p5"] = {"recent": prompt, "visible": prompt, "recent-unwrapped": prompt}
        r = self.decide()
        self.assertEqual((r["phase"], r["ack_state"]), ("no_ack", "absent"))
        self.assertEqual(self.fake.of("agent", "read"), [])          # the screen is never read for the ACK

    def test_no_transcript_is_ack_unknown_never_completed(self):
        prompt = "… The first line of your final reply must be exactly: ACK X-20261107.a1"
        self.handoff(session=None)
        self.fake.screens["w1:p5"] = {"recent": prompt + "\nACK X-20261107.a1\n"}
        r = self.decide()
        self.assertEqual((r["phase"], r["ack_state"]), ("no_ack", "unknown"))
        self.assertEqual(r["source"]["kind"], "transcript_missing")
        self.assertEqual(self.fake.of("agent", "read"), [])

    def test_ack_must_be_the_first_line_of_an_agent_reply(self):
        self.handoff()
        self.reply("Done. I will now print ACK X-20261107.a1 as asked")
        self.assertEqual(self.decide()["phase"], "no_ack")

    def test_exact_ack_after_the_prompt_completes(self):
        self.handoff()
        self.reply("ACK X-20261107.a1\n- all good")
        r = self.decide()
        self.assertEqual(r["phase"], "completed")
        self.assertEqual(r["source"]["kind"], "transcript+file")
        self.assertIsNotNone(r["source"]["reply_ts"])

    def test_stale_reply_from_an_earlier_attempt_never_counts(self):
        # the pane answered the same ACK one second before this hand-off's prompt (a resident pane, an earlier run)
        self.handoff(minutes_ago=0)
        prompted = self.entry()["prompted_at"]
        before = ts(dt.datetime.fromisoformat(prompted) - dt.timedelta(seconds=1))
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "s1", [(before, "ACK X-20261107.a1", {}, "m0")])
        r = self.decide(now=dt.datetime.now().astimezone() + dt.timedelta(minutes=5))
        self.assertEqual((r["phase"], r["detail"]), ("no_ack", "no agent reply after the prompt"))

    # ---- IR-02: report and reply in either order; debounce from the idle transition -------------------------------

    def test_report_before_reply(self):
        rep = self.tmp / "R.md"
        rep.write_text("report")
        self.handoff(report=str(rep), status="working")
        self.assertIsNone(self.decide()["phase"])                     # working: the report alone is nothing
        self.fake.set_status("w1:p5", "idle")
        self.ledger.append("status", "X-20261107.a1", ts=iso(seconds_ago=30), status="idle", source={"kind": "t"})
        self.assertEqual(self.decide()["phase"], "no_ack")             # idle without a reply yet
        self.reply("ACK X-20261107.a1")
        self.ledger.append("phase", "X-20261107.a1", phase="no_ack", detail="x", source={"kind": "t"})
        self.assertEqual(self.decide()["phase"], "completed")          # no_ack advances to completed

    def test_reply_before_report_waits_then_no_report_then_completed(self):
        rep = self.tmp / "R.md"
        self.handoff(report=str(rep), idle_s_ago=30)
        self.reply("ACK X-20261107.a1")
        r = self.decide()
        self.assertEqual((r["phase"], r["pending"]), (None, "waiting for the report"))
        r = self.decide(now=dt.datetime.now().astimezone() + dt.timedelta(seconds=60))
        self.assertEqual(r["phase"], "no_report")
        self.ledger.append("phase", "X-20261107.a1", phase="no_report", detail="x", source={"kind": "t"})
        rep.write_text("late report")                                  # delayed file creation
        self.assertEqual(self.decide()["phase"], "completed")

    def test_a_report_older_than_the_prompt_does_not_count(self):
        rep = self.tmp / "R.md"
        rep.write_text("previous attempt's report")
        old = dt.datetime.now().timestamp() - 3600
        os.utime(rep, (old, old))
        self.handoff(report=str(rep), idle_s_ago=300)
        self.reply("ACK X-20261107.a1")
        r = self.decide()
        self.assertEqual(r["phase"], "no_report")
        self.assertIn("older than the prompt", r["detail"])

    def test_debounce_counts_from_the_idle_transition_not_the_start(self):
        # started an hour ago; idle for 5 s only: an early settle, not an end (the old code said NO_ACK at once)
        self.handoff(minutes_ago=60, idle_s_ago=5)
        self.assertEqual(self.decide()["pending"], "settling")
        r = self.decide(now=dt.datetime.now().astimezone() + dt.timedelta(seconds=20))
        self.assertEqual(r["phase"], "no_ack")

    def test_a_transcript_still_being_written_is_not_final(self):
        self.cfg["stable_s"] = 30
        self.handoff()
        self.reply("ACK X-20261107.a1")
        self.assertEqual(self.decide()["pending"], "transcript changing")

    # ---- unknown is not gone ----------------------------------------------------------------------------------------

    def test_transport_error_and_timeout_are_unknown(self):
        self.handoff()
        for mode in ("refused", "timeout", "server_unavailable"):
            self.fake.fail_mode, self.fake.fail = mode, {"agent get": 1}
            live = self.herdr.lookup("w1:p5")
            self.assertEqual(live.state, "unknown", mode)
            r = assess.evaluate(self.entry(), live, {}, dt.datetime.now().astimezone(), self.cfg)
            self.assertIsNone(r["phase"], mode)
            self.assertTrue(r["pending"].startswith("herdr unknown"), mode)

    def test_not_found_is_gone_and_a_live_agent_recovers_it(self):
        self.handoff(status="working")
        del self.fake.agents["w1:p5"]
        r = self.decide()
        self.assertEqual((r["phase"], r["source"]["lookup"]), ("gone", "gone"))
        self.ledger.append("phase", "X-20261107.a1", phase="gone", detail="x", source=r["source"])
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="working", session="s1")
        r = self.decide()
        self.assertEqual(r["phase"], "working")
        self.assertTrue(r["source"]["recovered"])

    def test_a_pane_running_another_agent_is_gone(self):
        self.handoff(status="working")
        self.fake.agents["w1:p5"]["name"] = "someone-else"
        r = self.decide()
        self.assertEqual(r["phase"], "gone")
        self.assertIn("someone-else", r["detail"])

    # ---- other phases ------------------------------------------------------------------------------------------------

    def test_blocked_is_needs_user_with_the_screen_reason(self):
        self.handoff(status="blocked")
        self.fake.screens["w1:p5"] = {"visible": "…\n Would you like to run the following command?\n"
                                                 " Reason: needs localhost\n $ curl 127.0.0.1\n"}
        r = self.decide()
        self.assertEqual(r["phase"], "needs_user")
        self.assertIn("Would you like", r["detail"])

    def test_not_prompted_never_completes(self):
        self.register(name="cl-x", kind="claude", prompted=False)
        self.ledger.append("phase", "X-20261107.a1", phase="startup_blocked", detail="trust", source={"kind": "t"})
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="idle", session="s1")
        self.reply("ACK X-20261107.a1")
        self.assertEqual(self.decide()["pending"], "not prompted")

    def test_codex_usage_limit_after_the_prompt(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="idle", session="s9")
        self.ledger.append("status", "X-20261107.a1", ts=iso(1), status="idle", source={"kind": "t"})
        codex_rollout(os.environ["CODEX_SESSIONS"], "s9", "/w", iso(2), end=iso(1), limit_error=True,
                      used=(100.0, 40.0), resets=(4102444800, 4102444800))
        r = self.decide()
        self.assertEqual(r["phase"], "limited")
        self.assertIn("5h limit, resets", r["detail"])

    def test_codex_reply_is_task_complete_never_the_user_message(self):
        self.register()
        self.fake.add_agent("w1:p5", "codex-x", status="idle", session="s8")
        self.ledger.append("status", "X-20261107.a1", ts=iso(1), status="idle", source={"kind": "t"})
        codex_rollout(os.environ["CODEX_SESSIONS"], "s8", "/w", iso(2), prompt="… exactly: ACK X-20261107.a1")
        self.assertEqual(self.decide()["phase"], "no_ack")
        codex_rollout(os.environ["CODEX_SESSIONS"], "s8", "/w", iso(2), end=iso(1), reply="ACK X-20261107.a1\nok",
                      prompt="… exactly: ACK X-20261107.a1")
        self.assertEqual(self.decide()["phase"], "completed")

    def test_final_phases_do_not_move(self):
        self.handoff()
        self.ledger.append("phase", "X-20261107.a1", phase="completed", detail="x", source={"kind": "t"})
        self.fake.set_status("w1:p5", "working")
        self.assertEqual(self.decide()["pending"], "final")


class Summaries(Case):
    def test_token_and_limit_text(self):
        self.assertEqual(assess.tokens_summary({"output_tokens": 41200, "wall_s": 1380, "peak_context": 162600}),
                         "41.2k out · 23 min · peak 163k")
        self.assertEqual(assess.limit_summary({"limit": {"5h": {"used_percent": 53.0}, "7d": {"used_percent": 69.0}}}),
                         "5h 53% · 7d 69%")
