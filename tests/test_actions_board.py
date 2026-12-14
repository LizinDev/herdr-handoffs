"""Start, prompt retry, close, jump, reply, the board and the popups.

Controls (PHASE1 brief): invalid and duplicate popup name; double prompt; prompt only for a recorded startup_blocked
attempt with a stored prompt and a fresh identity/status match; reused/repurposed tab; double close."""
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.base import Case, iso
from handoffs import actions, board
from handoffs.ledger import kept_prompt

ROOT = Path(__file__).resolve().parent.parent
A = "HO-20261107.a1"


class Start(Case):
    def brief(self, attempt=A):
        b = self.tmp / "BRIEF.md"
        b.write_text(f"Attempt ID: {attempt}\n\nDo it.\n\nOutput:\n- `{self.tmp}/REPORT.md`\n")
        return b

    def test_start_runs_the_review_round_recipe_once(self):
        plan = actions.plan_start(self.brief(), "codex", cwd=str(self.tmp), ledger=self.ledger,
                                  native_args=["--sandbox", "workspace-write"])
        r = actions.start(plan, self.herdr, self.ledger)
        self.assertTrue(r["prompted"])
        create = self.fake.of("tab", "create")[0]
        self.assertIn("--no-focus", create)                     # never steals the person's focus
        start = self.fake.of("agent", "start")[0]
        self.assertEqual(start[start.index("--") + 1:], ["--sandbox", "workspace-write"])
        prompts = self.fake.of("agent", "prompt")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0][2], r["pane"])              # by pane id, not by a name that could move
        self.assertIn(f"ACK {A}", prompts[0][3])
        e = self.ledger.entry(A)
        self.assertEqual((e["report"], e["created_tab"], e["phase"]), (f"{self.tmp}/REPORT.md", True, "working"))
        self.assertIsNotNone(e["prompted_at"])
        self.assertNotIn(prompts[0][3], self.ledger.path.read_text())   # only the digest is in the ledger
        self.assertIsNone(kept_prompt(A))

    def test_refuses_reused_attempt_bad_name_and_live_name(self):
        self.register(attempt=A)
        with self.assertRaises(actions.ActionError):
            actions.plan_start(self.brief(), "codex", ledger=self.ledger)
        with self.assertRaises(actions.ActionError):
            actions.plan_start(self.brief("HO-20261107.a2"), "codex", name="Bad Name", ledger=self.ledger)
        with self.assertRaises(actions.ActionError):
            actions.plan_start(self.brief("HO-20261107.a2"), "codex", name="codex-x", ledger=self.ledger,
                               live_names={"codex-x"})

    def test_start_rechecks_the_name_at_the_moment_of_creation(self):
        plan = actions.plan_start(self.brief(), "codex", ledger=self.ledger)
        self.fake.add_agent("w1:p40", plan["name"], status="idle")       # someone took the name since the plan
        with self.assertRaises(actions.ActionError):
            actions.start(plan, self.herdr, self.ledger)
        self.assertEqual(self.fake.of("tab", "create"), [])

    def test_blocked_at_startup_is_not_prompted_and_prompt_is_idempotent(self):
        self.fake.start_result = "blocked"
        plan = actions.plan_start(self.brief(), "claude", ledger=self.ledger)
        r = actions.start(plan, self.herdr, self.ledger)
        self.assertFalse(r["prompted"])
        self.assertEqual(self.fake.of("agent", "prompt"), [])
        self.assertEqual(self.ledger.entry(A)["phase"], "startup_blocked")
        self.assertEqual(kept_prompt(A), plan["prompt"])
        with self.assertRaises(actions.ActionError):                    # still blocked: nothing sent
            actions.prompt_pending(A, self.herdr, self.ledger)
        self.fake.set_status(r["pane"], "idle")
        self.assertEqual(actions.prompt_pending(A, self.herdr, self.ledger), {"sent": True})
        again = actions.prompt_pending(A, self.herdr, self.ledger)       # double prompt: a no-op
        self.assertFalse(again["sent"])
        self.assertEqual(len(self.fake.of("agent", "prompt")), 1)
        self.assertIsNone(kept_prompt(A))                                # removed after `prompted`

    def test_unconfirmed_status_at_start_is_not_prompted(self):
        plan = actions.plan_start(self.brief(), "codex", ledger=self.ledger)
        orig = self.fake.__call__

        def flaky(argv, **kw):   # agent start succeeds, the status read right after it fails (transport)
            if argv[1:3] == ["agent", "get"]:
                self.fake.calls.append(argv[1:])
                return subprocess.CompletedProcess(argv, 1, "", "connection reset")
            return orig(argv, **kw)
        self.herdr.runner = flaky
        r = actions.start(plan, self.herdr, self.ledger)
        self.assertFalse(r["prompted"])
        self.assertEqual(self.fake.of("agent", "prompt"), [])
        self.assertEqual(self.ledger.entry(A)["phase"], "startup_blocked")

    def test_failed_start_leaves_no_prompt(self):
        self.fake.start_result = "fail"
        r = actions.start(actions.plan_start(self.brief(), "codex", ledger=self.ledger), self.herdr, self.ledger)
        self.assertFalse(r["prompted"])
        self.assertEqual(self.ledger.entry(A)["phase"], "gone")


class PromptRetry(Case):
    """prompt_pending is a compare-and-set on phase, stored prompt and live identity (IR-07)."""

    def blocked(self):
        self.fake.start_result = "blocked"
        b = self.tmp / "B.md"
        b.write_text(f"Attempt ID: {A}\n")
        r = actions.start(actions.plan_start(b, "claude", ledger=self.ledger), self.herdr, self.ledger)
        self.fake.set_status(r["pane"], "idle")
        return r

    def refused(self, why):
        with self.assertRaises(actions.ActionError) as cm:
            actions.prompt_pending(A, self.herdr, self.ledger)
        self.assertIn(why, str(cm.exception))
        self.assertEqual(self.fake.of("agent", "prompt"), [])

    def test_not_startup_blocked(self):
        self.register(attempt=A, prompted=False)
        self.fake.add_agent("w1:p5", "codex-x", status="idle")
        self.refused("not startup_blocked")

    def test_adopted_pane_is_never_prompted(self):
        self.fake.add_agent("w1:p5", "res", status="idle")
        actions.adopt("res", A, self.herdr, self.ledger)
        r = actions.prompt_pending(A, self.herdr, self.ledger)    # adopt records the caller's own prompt
        self.assertFalse(r["sent"])
        self.assertEqual(self.fake.of("agent", "prompt"), [])

    def test_repurposed_pane(self):
        r = self.blocked()
        self.fake.agents[r["pane"]]["name"] = "someone-else"
        self.refused("live identity")

    def test_gone_or_unknown_agent(self):
        r = self.blocked()
        self.fake.fail = {"agent get": 1}
        self.refused("unknown")
        del self.fake.agents[r["pane"]]
        self.refused("gone")

    def test_stored_prompt_missing_or_altered(self):
        self.blocked()
        from handoffs import ledger as L
        L.keep_prompt(A, "a different prompt")
        self.refused("no stored prompt")

    def test_an_unrecorded_earlier_send_blocks_any_retry(self):
        self.blocked()
        self.ledger.append("prompt_attempt", A, prompt_sha256="x", source={"kind": "test"})
        self.refused("never resend")


class Close(Case):
    def completed(self, attempt="A.a1", pane="w1:p5", name="a", created_tab=True):
        self.register(attempt=attempt, pane=pane, name=name, created_tab=created_tab)
        self.fake.add_agent(pane, name, status="idle")
        self.ledger.append("phase", attempt, phase="completed", detail="ACK", source={"kind": "test"})

    def test_close_only_completed_tabs_the_plugin_created(self):
        self.completed("A.a1", "w1:p5", "a")
        self.completed("B.a1", "w1:p6", "b", created_tab=False)          # adopted resident pane
        self.register(attempt="C.a1", pane="w1:p7", name="c")
        self.fake.add_agent("w1:p7", "c", status="working")
        fin = actions.finished(self.herdr, self.ledger)
        self.assertEqual([e["attempt"] for e in fin], ["A.a1"])
        res = actions.close(fin, self.herdr, self.ledger)
        self.assertEqual([(r["attempt"], r["result"]) for r in res], [("A.a1", "closed")])
        self.assertEqual(self.fake.of("tab", "close"), [["tab", "close", "w1:t5"]])
        self.assertTrue(self.ledger.entries()["A.a1"]["closed"])
        self.assertEqual(self.ledger.entries()["A.a1"]["history"][-1][2], "closed")

    def test_adopted_entry_is_refused_even_if_passed_explicitly(self):
        self.completed("B.a1", "w1:p6", "b", created_tab=False)
        res = actions.close([self.ledger.entry("B.a1")], self.herdr, self.ledger)
        self.assertEqual(res[0]["result"], "refused")
        self.assertEqual(self.fake.of("tab", "close"), [])

    def test_repurposed_tab_another_agent(self):
        self.completed()
        self.fake.agents["w1:p5"]["name"] = "the-persons-own-agent"
        res = actions.close(actions.finished(self.herdr, self.ledger), self.herdr, self.ledger)
        self.assertEqual(res[0]["result"], "refused")
        self.assertIn("differs", res[0]["reason"])
        self.assertEqual(self.fake.of("tab", "close"), [])

    def test_repurposed_tab_extra_pane(self):
        self.completed()
        self.fake.panes_extra = [{"pane_id": "w1:p50", "tab_id": "w1:t5", "workspace_id": "w1"}]
        res = actions.close(actions.finished(self.herdr, self.ledger), self.herdr, self.ledger)
        self.assertEqual(res[0]["result"], "refused")
        self.assertIn("2 panes", res[0]["reason"])
        self.assertEqual(self.fake.of("tab", "close"), [])

    def test_reused_tab_id_and_moved_pane(self):
        self.completed()
        self.fake.agents["w1:p5"]["tab_id"] = "w1:t9"                    # the pane now lives in another tab
        res = actions.close(actions.finished(self.herdr, self.ledger), self.herdr, self.ledger)
        self.assertEqual(res[0]["result"], "refused")
        self.assertEqual(self.fake.of("tab", "close"), [])

    def test_unknown_or_gone_agent_is_refused(self):
        self.completed()
        self.fake.fail = {"agent get": 1}
        res = actions.close(actions.finished(self.herdr, self.ledger), self.herdr, self.ledger)
        self.assertEqual(res[0]["result"], "refused")
        del self.fake.agents["w1:p5"]
        res = actions.close(actions.finished(self.herdr, self.ledger), self.herdr, self.ledger)
        self.assertEqual(res[0]["result"], "refused")
        self.assertEqual(self.fake.of("tab", "close"), [])

    def test_double_close(self):
        self.completed()
        fin = actions.finished(self.herdr, self.ledger)
        self.assertEqual(actions.close(fin, self.herdr, self.ledger)[0]["result"], "closed")
        self.assertEqual(actions.close(fin, self.herdr, self.ledger)[0]["result"], "already_closed")
        self.assertEqual(len(self.fake.of("tab", "close")), 1)

    def test_close_popup_shows_the_resolved_tab_and_asks(self):
        self.completed()
        out, answers = [], iter(["y", ""])
        board.close_popup(self.herdr, self.ledger, ask=lambda _: next(answers), say=out.append)
        self.assertIn("tab w1:t5 pane w1:p5: will close", out[0])
        self.assertEqual(len(self.fake.of("tab", "close")), 1)


class StartPopup(Case):
    """The popup's typed name goes through the same checks as the default one (IR-07)."""

    def run_popup(self, name):
        b = self.tmp / "BRIEF.md"
        b.write_text(f"Attempt ID: {A}\n")
        answers = iter([str(b), "codex", str(self.tmp), name, "y", "", ""])
        out = []
        code = board.start_popup(self.herdr, self.ledger, ask=lambda _: next(answers), say=out.append, candidates=[])
        return code, out

    def test_invalid_name_is_refused(self):
        code, _ = self.run_popup("Bad Name!")
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.of("tab", "create"), [])
        self.assertIsNone(self.ledger.entry(A))

    def test_duplicate_live_name_is_refused(self):
        self.fake.add_agent("w1:p40", "taken", status="idle")
        code, _ = self.run_popup("taken")
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.of("tab", "create"), [])

    def test_valid_name_starts(self):
        code, _ = self.run_popup("codex-ok")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.of("agent", "start")[0][2], "codex-ok")


class JumpReply(Case):
    def test_jump_prefers_needs_user_then_no_ack_then_unseen_completed(self):
        self.register(attempt="D.a1", pane="w1:p5", name="d")
        self.register(attempt="N.a1", pane="w1:p6", name="n")
        self.register(attempt="B.a1", pane="w1:p7", name="b")
        self.fake.add_agent("w1:p5", "d", status="done")
        self.fake.add_agent("w1:p6", "n", status="idle")
        self.fake.add_agent("w1:p7", "b", status="working")
        self.ledger.append("phase", "D.a1", phase="completed", source={"kind": "t"})
        self.ledger.append("phase", "N.a1", phase="no_ack", source={"kind": "t"})
        self.assertEqual(actions.jump(self.herdr, self.ledger)["attempt"], "N.a1")
        self.fake.agents["w1:p7"]["agent_status"] = "blocked"
        self.assertEqual(actions.jump(self.herdr, self.ledger)["attempt"], "B.a1")
        self.assertEqual(self.fake.of("agent", "focus")[-1], ["agent", "focus", "w1:p7"])

    def test_jump_breaks_priority_ties_by_oldest_phase(self):
        # Regression: the tiebreak read a missing key ("phase_t"), so ties kept ledger order.
        self.register(attempt="NEW.a1", pane="w1:p5", name="new")
        self.register(attempt="OLD.a1", pane="w1:p6", name="old")
        self.fake.add_agent("w1:p5", "new", status="idle")
        self.fake.add_agent("w1:p6", "old", status="idle")
        self.ledger.append("phase", "NEW.a1", phase="no_ack", source={"kind": "t"}, ts=iso(10))
        self.ledger.append("phase", "OLD.a1", phase="no_ack", source={"kind": "t"}, ts=iso(50))
        self.assertEqual([e["attempt"] for _, e in actions.ranked(self.herdr, self.ledger)], ["OLD.a1", "NEW.a1"])

    def test_reply_and_usage_use_bound_session(self):
        from tests.fakes import claude_transcript
        self.register(attempt=A, kind="claude", name="cl", created_tab=False)
        self.fake.add_agent("w1:p5", "cl", status="idle", cwd="/w")
        self.fake.agents["w1:p5"].pop("agent", None)
        self.fake.agents["w1:p5"].pop("agent_session", None)
        self.ledger.append("status", A, status="idle", agent_session={"agent": "claude", "value": "bound"})
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "bound", [(iso(9), "answer", {}, "m")])
        self.assertEqual(actions.reply(A, self.herdr, self.ledger)[1], "answer")
        self.assertEqual(actions.usage(A, self.herdr, self.ledger)["last_reply"]["text"], "answer")

    def test_reply_prefers_the_transcript_and_labels_the_screen(self):
        from tests.fakes import claude_transcript
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "c1", [(iso(1), "ACK R.a1\nthe answer", {}, "m")])
        self.fake.add_agent("w1:p5", "cl", kind="claude", status="idle", session="c1", cwd="/w")
        src, body = actions.reply("cl", self.herdr, self.ledger)
        self.assertTrue(src.startswith("transcript"))
        self.assertEqual(body, "ACK R.a1\nthe answer")
        self.fake.agents["w1:p5"].pop("agent_session")
        self.fake.screens["w1:p5"] = {"recent-unwrapped": "screen text"}
        self.assertEqual(actions.reply("cl", self.herdr, self.ledger), ("screen (recent-unwrapped, 120 lines)", "screen text"))


class Board(Case):
    def test_rows_put_needs_first_and_list_untracked_agents(self):
        self.register(attempt="W.a1", pane="w1:p5", name="w")
        self.register(attempt="B.a1", pane="w1:p6", name="b")
        self.fake.add_agent("w1:p5", "w", status="working")
        self.fake.add_agent("w1:p6", "b", status="blocked")
        self.fake.add_agent("w1:p9", None, kind="claude", status="idle")
        rws = board.rows(list(self.ledger.open_entries().values()), self.herdr.agents())
        self.assertEqual([r["attempt"] for r in rws], ["B.a1", "W.a1", "—"])
        text = "\n".join(board.render(rws, 120))
        self.assertIn("? b", text)
        self.assertEqual([r["state"] for r in rws], ["needs-you", "working", "ready"])
        self.assertEqual([ln for ln in text.splitlines() if ln and ln[0].isupper() and "(" in ln][:3],
                         ["ATTENTION (1)", "WORKING (1)", "READY / FINISHED (1)"])

    def test_render_widths_and_the_selected_row_expands(self):
        self.register(attempt="W.a1", pane="w1:p5", name="w", report="/r/REPORT.md")
        self.fake.add_agent("w1:p5", "w", status="working")
        self.fake.add_agent("w1:p9", None, kind="claude", status="blocked")
        rws = board.rows(list(self.ledger.open_entries().values()), self.herdr.agents())
        for w in (60, 90, 120):
            lines = board.render(rws, w, {"corrupt": 3}, selected=0)
            self.assertTrue(all(len(ln) <= w for ln in lines), (w, [ln for ln in lines if len(ln) > w]))
            self.assertIn(" need you", lines[0])
        exp = [ln for ln in board.render(rws, 120, selected=1) if ln.startswith("    attempt")]
        self.assertEqual(len(exp), 1)
        self.assertIn("phase working since", exp[0])
        self.assertIn("herdr working", exp[0])
        self.assertIn("report REPORT.md", exp[0])
        self.assertEqual([ln for ln in board.render(rws, 120) if ln.startswith("    ")], [])
        self.assertIn("\uf059", "\n".join(board.render(rws, 120, glyphs="nerd")))

    def test_selection_follows_the_pane_across_refresh_and_outage(self):
        rws = [{"pane": "w1:p5"}, {"pane": "w1:p6"}]
        self.assertEqual(board.selection(rws, 0, "w1:p6"), (1, "w1:p6"))
        self.assertEqual(board.selection([], 1, "w1:p6"), (0, "w1:p6"))
        changed = [{"pane": "w1:p9"}, {"pane": "w1:p5"}, {"pane": "w1:p6"}]
        self.assertEqual(board.selection(changed, 0, "w1:p6"), (2, "w1:p6"))

    def test_detail_dedupe_requires_a_word_boundary(self):
        r = {"usage": None, "phase": "working", "detail": "prompted", "reason": "prompt"}
        self.assertEqual(board._detail(r), "prompt · prompted")

    def test_canonical_states_cover_every_phase_and_status(self):
        from handoffs import display
        from handoffs.ledger import PHASES
        for ph in PHASES:
            for st in (None, "working", "blocked", "idle", "done", "unknown", "not listed"):
                state, reason = display.canonical(ph, st)
                self.assertIn(state, display.STATES, (ph, st))
                self.assertNotEqual(state, "unknown", (ph, st))
                if st == "blocked" and ph not in ("completed", "closed"):
                    self.assertEqual((state, reason), ("needs-you", "prompt"))
        self.assertEqual(display.canonical(None, "idle"), ("ready", ""))
        self.assertEqual(display.canonical(None, "nonsense"), ("unknown", ""))
        self.assertEqual(display.canonical("no_ack", "idle", "unknown"), ("blocked", "ACK unknown"))
        for mode in ("ascii", "nerd"):
            self.assertEqual(len({display.glyph(s, mode) for s in display.STATES}), len(display.STATES))
        toks = display.tokens_for({"attempt": "A.a1", "phase": "no_ack", "ack_state": "unknown", "status": "idle",
                                   "detail": "Would you like to run rm -rf\n"})
        self.assertEqual((toks["ho_state"], toks["ho_reason"], toks["ho_icon"]), ("blocked", "ACK unknown", "!"))
        self.assertNotIn("rm -rf", json.dumps(toks))
        self.assertEqual(display.tokens_for({"attempt": "A.a1", "phase": "working"})["ho_reason"], None)
        self.assertEqual(display.glyph("working", {}), "*")
        persisted = {"output_tokens": 41234, "wall_s": 1385}
        toks = display.tokens_for({"attempt": "A.a1", "phase": "completed", "usage": persisted})
        self.assertEqual(toks["ho_usage"], "41.2k out · 23 min")

    def test_a_missing_list_row_does_not_invent_gone(self):
        self.register(attempt="W.a1", pane="w1:p5", name="w")
        rws = board.rows(list(self.ledger.open_entries().values()), [])
        self.assertEqual((rws[0]["phase"], rws[0]["status"]), ("working", "not listed"))

    def test_corrupt_ledger_lines_are_shown(self):
        self.register()
        with open(self.ledger.path, "a") as f:
            f.write("garbage\n")
        text = board.text(self.herdr, self.ledger, self.cfg)
        self.assertIn("ledger: 1 unreadable lines ignored", text.splitlines()[0])

    def test_tabbar_line(self):
        self.register(attempt="B.a1", pane="w1:p6", name="codex-b")
        self.fake.add_agent("w1:p6", "codex-b", status="blocked")
        self.assertEqual(board.tabbar(self.herdr, self.ledger, self.cfg), "? codex-b needs you")


class Cli(Case):
    def test_launcher_runs_isolated(self):
        p = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs"), "--help"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("watched hand-offs", p.stdout)

    def test_start_dry_run_changes_nothing(self):
        b = self.tmp / "B.md"
        b.write_text("Attempt ID: DRY-20261107.a1\n")
        log = self.tmp / "herdr-calls"
        fake = self.tmp / "herdr"
        fake.write_text(f"#!/bin/sh\necho \"$*\" >> {log}\n"
                        "[ \"$1 $2\" = 'agent list' ] && echo '{\"result\":{\"agents\":[]}}' && exit 0\nexit 1\n")
        fake.chmod(0o755)
        env = dict(os.environ, HERDR_BIN_PATH=str(fake))
        p = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs"), "start", "--brief", str(b),
                            "--kind", "codex", "--dry-run"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        plan = json.loads(p.stdout)
        self.assertEqual((plan["attempt"], plan["name"]), ("DRY-20261107.a1", "codex-dry-a1"))
        self.assertEqual(log.read_text().split("\n")[:-1], ["agent list"])      # only a read
        self.assertFalse(self.ledger.path.exists())
