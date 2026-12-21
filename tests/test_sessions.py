"""Herdr 0.9.5 integrations (17/11): the session a hand-off is bound to, and Herdr's lifecycle fields on the board.

Measured on a named test session (17/11): `herdr integration install claude|codex` hooks report only the session
(`pane.report_agent_session` on SessionStart); `agent list` carries it as agent_session {source, agent, kind, value};
a pane keeps its ID and agent name across a server restart, and Herdr resumes it with `claude --resume <id>`; while
that agent is not running Herdr keeps the record with no agent kind and status unknown; `agent start` shows
launch_pending (blocked on a trust dialog) and then interactive_ready."""
import datetime as dt
import os

from handoffs import assess, board, display, hook
from handoffs.herdr import Lookup
from handoffs.ledger import Ledger
from handoffs.observer import Observer
from tests.base import Case, iso
from tests.fakes import claude_transcript, codex_rollout

A = "X-20261107.a1"


def event(pane="w1:p5", status="working"):
    return {"event": "pane_agent_status_changed", "data": {"pane_id": pane, "agent_status": status}}


class Binding(Case):
    def statuses(self):
        return [(r.get("status"), (r.get("agent_session") or {}).get("value")) for r in self.ledger.records()
                if r["event"] == "status"]

    def test_the_session_is_bound_once_and_rebound_on_a_change(self):
        self.register(kind="claude", name="cl-x")
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="working", session="s1")
        hook.handle_event(event(), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        hook.handle_event(event(), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)   # nothing new
        self.assertEqual(self.statuses(), [("working", "s1")])
        self.assertEqual(self.entry()["session"], {"agent": "claude", "kind": "id", "value": "s1"})
        self.fake.agents["w1:p5"]["agent_session"]["value"] = "s2"   # /clear, or a resume with a new id
        hook.handle_event(event(), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        self.assertEqual(self.statuses(), [("working", "s1"), ("working", "s2")])
        self.assertEqual(self.entry()["session"]["value"], "s2")
        self.assertEqual(self.entry()["status"], "working")

    def test_a_session_change_keeps_the_idle_timestamp(self):
        self.register(kind="claude", name="cl-x")
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="idle", session="s1")
        hook.handle_event(event(status="idle"), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        since = self.entry()["idle_since"]
        self.fake.agents["w1:p5"]["agent_session"]["value"] = "s2"
        hook.handle_event(event(status="idle"), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        self.assertEqual(self.entry()["idle_since"], since)

    def test_no_session_records_nothing_extra(self):
        self.register(kind="codex", name="codex-x")
        self.fake.add_agent("w1:p5", "codex-x", kind="codex", status="working")
        hook.handle_event(event(), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        self.assertEqual(self.statuses(), [("working", None)])
        self.assertIsNone(self.entry()["session"])

    def test_another_agent_in_the_pane_binds_nothing(self):
        self.register(kind="claude", name="cl-x")
        self.fake.add_agent("w1:p5", "someone-else", kind="claude", status="working", session="s9")
        Observer(A, self.herdr, self.ledger, self.cfg).step()
        self.assertIsNone(self.entry()["session"])

    def test_older_readers_skip_the_extra_field(self):
        """The field rides on `status`, an event every build knows: no unknown-event (corrupt) lines."""
        self.register(kind="claude", name="cl-x")
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="working", session="s1")
        hook.handle_event(event(), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        led = Ledger()
        led.entries()
        self.assertEqual(led.stats, {"corrupt": 0, "unsupported": 0, "partial_tail": False})


class TranscriptFallback(Case):
    def test_a_bound_codex_session_beats_the_newest_rollout_of_the_folder(self):
        self.register(kind="codex", name="codex-x", minutes_ago=10)
        mine = codex_rollout(os.environ["CODEX_SESSIONS"], "sess-mine", "/w", iso(9), reply=f"ACK {A}")
        codex_rollout(os.environ["CODEX_SESSIONS"], "sess-other", "/w", iso(1), reply="someone else")
        os.utime(mine, (1, 1))   # the other agent's rollout is the newest of the folder
        self.fake.add_agent("w1:p5", "codex-x", kind="codex", status="working", session="sess-mine")
        hook.handle_event(event(), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        del self.fake.agents["w1:p5"]["agent_session"]   # a later record without it (a failed session report)
        live = self.herdr.lookup("w1:p5")
        facts = assess.gather(self.entry(), live, self.herdr)
        self.assertEqual(facts["transcript"]["file"], str(mine))
        # without the binding the folder guess picks the other agent's rollout
        guess = assess.gather({**self.entry(), "session": None}, live, self.herdr)
        self.assertNotEqual(guess["transcript"]["file"], str(mine))

    def test_the_session_herdr_reports_wins_over_the_bound_one(self):
        e = {"kind": "claude", "session": {"agent": "claude", "kind": "id", "value": "old"}}
        a = {"agent": "claude", "agent_session": {"source": "herdr:claude", "agent": "claude", "kind": "id",
                                                  "value": "new"}}
        self.assertEqual(assess.transcript_agent(e, a)["agent_session"]["value"], "new")
        self.assertEqual(assess.transcript_agent(e, {"agent": "claude"})["agent_session"]["value"], "old")
        self.assertNotIn("agent_session", assess.transcript_agent(e, {"agent": "codex"}))   # another kind's session

    def test_a_restored_agent_that_is_not_running_still_reads_its_transcript(self):
        """After a server restart Herdr keeps the record without an agent kind; the ledger supplies kind+session."""
        self.register(kind="claude", name="cl-x", minutes_ago=10)
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="working", session="s1")
        hook.handle_event(event(), self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        claude_transcript(os.environ["CLAUDE_PROJECTS"], "/w", "s1", [(iso(1), f"ACK {A}", {}, "m1")], prompt_t=iso(10))
        rec = self.fake.agents["w1:p5"]
        del rec["agent"]
        rec["agent_status"] = "unknown"
        res = Observer(A, self.herdr, self.ledger, self.cfg).step()
        self.assertEqual(res["pending"], "status 'unknown'")          # never gone: same pane, same name
        self.assertIsNotNone(res["transcript"])
        self.assertEqual(self.entry()["phase"], "working")


class Lifecycle(Case):
    def test_live_flag(self):
        f = display.live_flag
        self.assertIsNone(f(None))
        self.assertEqual(f({"agent": "claude", "agent_status": "blocked", "launch_pending": True}), "startup")
        self.assertEqual(f({"agent": "claude", "agent_status": "working", "launch_pending": True}), "launching")
        self.assertEqual(f({"name": "x", "agent_status": "unknown", "agent_session": {"value": "s"}}), "not running")
        self.assertIsNone(f({"agent": "claude", "agent_status": "unknown"}))
        self.assertIsNone(f({"agent": "claude", "agent_status": "idle", "interactive_ready": True}))

    def test_canonical_with_a_flag(self):
        c = display.canonical
        self.assertEqual(c(None, "working", flag="launching"), ("starting", "launching"))
        self.assertEqual(c(None, "blocked", flag="startup"), ("needs-you", "startup"))
        self.assertEqual(c(None, "unknown", flag="not running"), ("unknown", "not running"))
        self.assertEqual(c("working", "unknown", flag="not running"), ("unknown", "not running"))
        self.assertEqual(c("completed", "unknown", flag="not running"), ("done", "ACK ✓"))
        self.assertEqual(c("gone", "unknown", flag="not running"), ("failed", "gone"))
        self.assertEqual(c("working", "blocked", flag="startup"), ("needs-you", "startup"))
        self.assertEqual(c("working", "blocked"), ("needs-you", "prompt"))

    def test_board_shows_the_lifecycle_and_the_session(self):
        now = dt.datetime.now().astimezone()
        e = {"attempt": A, "pane": "w1:p5", "tab": "w1:t5", "name": "cl-x", "kind": "claude", "phase": "working",
             "phase_ts": now.isoformat(), "session": {"agent": "claude", "kind": "id", "value": "0123456789ab"}}
        agents = [{"pane_id": "w1:p5", "name": "cl-x", "agent_status": "unknown"},
                  {"pane_id": "w1:p6", "agent": "codex", "agent_status": "blocked", "launch_pending": True,
                   "name": "cx"}]
        rws = board.rows([e], agents, now)
        by = {r["pane"]: r for r in rws}
        self.assertEqual((by["w1:p5"]["state"], by["w1:p5"]["reason"]), ("unknown", "not running"))
        self.assertEqual((by["w1:p6"]["state"], by["w1:p6"]["reason"]), ("needs-you", "startup"))
        self.assertEqual(by["w1:p5"]["session"], "01234567")
        sel = next(i for i, r in enumerate(rws) if r["pane"] == "w1:p5")
        text = "\n".join(board.render(rws, 140, None, "ascii", sel, now))
        self.assertIn("session 01234567", text)


class AgentMarks(Case):
    """config agent_marks: $ho_icon for every agent, so a sidebar row can replace Herdr's fixed state_icon."""

    def ev(self, status="working", pane="w1:p9", kind="pane_agent_status_changed"):
        data = {"pane_id": pane, **({"agent_status": status} if status else {})}
        return hook.handle_event({"event": kind, "data": data}, self.herdr, self.ledger, self.cfg,
                                 spawn=lambda a: None)

    def metadata(self):
        return [c for c in self.fake.calls if c[:2] == ["pane", "report-metadata"]]

    def test_off_by_default_an_untracked_pane_costs_nothing(self):
        self.ev()
        self.assertEqual(self.fake.calls, [])

    def tokens(self):
        return [[c[i + 1] for i, x in enumerate(c) if x == "--token"] for c in self.metadata()]

    def test_on_one_read_and_one_metadata_call_per_event(self):
        self.cfg.update(agent_marks=True, glyphs="geo")
        self.fake.add_agent("w1:p9", None, kind="claude", status="working")
        self.ev("working")
        self.fake.set_status("w1:p9", "done")
        self.ev("done")
        self.assertEqual(len(self.fake.of("agent", "get")), 2)
        self.assertEqual(self.tokens(), [["ho_icon=\u25cf", "ho_lead=\u25cf claude"],
                                         ["ho_icon=\u2713", "ho_lead=\u2713 claude"]])

    def test_the_name_wins_and_a_vanished_record_falls_back_to_the_event(self):
        self.cfg.update(agent_marks=True, glyphs={"base": "geo", "ready": "R"})
        self.fake.add_agent("w1:p9", "reviewer", kind="codex", status="idle")
        self.ev(None, kind="pane_agent_detected")
        self.assertEqual(self.tokens()[-1], ["ho_icon=R", "ho_lead=R reviewer"])
        hook.handle_event({"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p8", "agent": "codex",
                                                                          "agent_status": "blocked"}},
                          self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        self.assertEqual(self.tokens()[-1], ["ho_icon=\u25c6", "ho_lead=\u25c6 codex"])

    def test_closed_panes_and_tracked_hand_offs_get_no_mark(self):
        self.cfg.update(agent_marks=True)
        self.ev("idle", kind="pane_closed")
        self.register(kind="claude", name="cl-x")
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="working", session="s1")
        self.ev("working", pane="w1:p5")
        self.assertFalse(any(c[2] == "w1:p9" for c in self.metadata()))
        self.assertFalse(any(c.count("--token") == 2 for c in self.metadata()))   # no mark on a tracked pane

    def test_restart_gives_every_untracked_agent_its_icon_back(self):
        self.cfg.update(agent_marks=True, glyphs="geo")
        self.register(kind="claude", name="cl-x")
        self.fake.add_agent("w1:p5", "cl-x", kind="claude", status="working", session="s1")
        self.fake.add_agent("w1:p7", "a", kind="codex", status="blocked")
        self.fake.add_agent("w1:p8", "b", kind="claude", status="idle")
        hook.refresh_all(self.herdr, self.ledger, self.cfg, spawn=lambda a: None)
        marks = {c[2]: c[-1] for c in self.metadata() if c.count("--token") == 2}
        self.assertEqual(marks, {"w1:p7": "ho_lead=\u25c6 a", "w1:p8": "ho_lead=\u25cb b"})

    def test_glyph_maps(self):
        g = display.glyph
        self.assertEqual(g("working", "geo"), "\u25cf")
        self.assertEqual(g("working", {"working": "  \x07\u25b6x"}), "\u25b6")   # first character, control-free
        self.assertEqual(g("done", {"base": "geo"}), "\u2713")
        self.assertEqual(g("done", {"done": ""}), "+")                         # empty: the base set (ascii)
        self.assertEqual(g("done", {"base": "nope"}), "+")
        self.assertEqual(display.canonical(None, "done"), ("done", "turn done"))


class LookupSemantics(Case):
    def test_identity_equality_and_hashing(self):
        a, b = Lookup("gone"), Lookup("gone")
        self.assertNotEqual(a, b)
        self.assertEqual(a, a)
        live = Lookup("live", {"pane_id": "w1:p1"})
        self.assertEqual(len({a, b, live}), 3)   # hashable by identity, even with a dict inside
        live.agent = None                         # fields stay assignable
        self.assertEqual(repr(Lookup("unknown", error="boom")), "Lookup('unknown', None, 'boom')")
