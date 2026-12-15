"""Black-box controls of the PHASE1 brief, through the `handoffs` CLI only, so the same tests run against any tree:

    python3 -I -B -m unittest discover -s tests -t . -p test_controls.py                        # this tree
    HANDOFFS_TREE=/path/to/8dc64b5 python3 -I -B -m unittest discover -s tests -t . -p test_controls.py
    HANDOFFS_BIN=rust/target/release/handoffs python3 -I -B -m unittest discover -s tests -t . -p test_controls.py

Each test runs `bin/handoffs` of HANDOFFS_TREE as a subprocess with HOME, XDG_STATE_HOME and XDG_CONFIG_HOME in a
temp dir and HERDR_BIN_PATH pointing at tests/fake_herdr_cli.py (state in a JSON file). No live Herdr, no socket.
Phases are compared in the v1 vocabulary; the prototype's names (DONE, NO_ACK, ...) are mapped onto it."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TREE = Path(os.environ.get("HANDOFFS_TREE") or HERE.parent).resolve()
FAKE = HERE / "fake_herdr_cli.py"
# A native build (rust/) runs as itself; a tree's bin/handoffs runs under this Python.
CMD = ([str(Path(os.environ["HANDOFFS_BIN"]).resolve())] if os.environ.get("HANDOFFS_BIN") else
       [sys.executable, "-I", "-B", str(TREE / "bin" / "handoffs")])
OLD = {"PENDING": "created", "WORKING": "working", "BLOCKED": "needs_user", "LIMIT": "limited", "NO_ACK": "no_ack",
       "NO_REPORT": "no_report", "DONE": "completed", "GONE": "gone"}
A = "CTL-20261107.a1"
CFG = {"idle_grace_s": 1, "settle_s": 1, "stable_s": 0, "report_grace_s": 1, "followup_s": 8, "tick_s": 0.2,
       "herdr_recheck_s": 1, "observer_max_s": 20, "observer_spawn": False, "notify": True}


class ControlBase(unittest.TestCase):
    """The plumbing (temp HOME, fake Herdr, CLI runner); no tests of its own, so other modules can build on it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="handoffs-ctl-"))
        self.state = self.tmp / "fake-herdr.json"
        self.state.write_text(json.dumps({"agents": {}, "screens": {}, "calls": [], "tabs": {}, "panes_extra": [],
                                          "next": 5, "start_result": "ok", "plugins": [], "fail": {},
                                          "fail_mode": "refused", "seq": 0}))
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp / "home"),
                    "XDG_STATE_HOME": str(self.tmp / "state"), "XDG_CONFIG_HOME": str(self.tmp / "config"),
                    "HERDR_BIN_PATH": str(FAKE), "FAKE_HERDR_STATE": str(self.state), "HERDR_WORKSPACE_ID": "w1",
                    "CLAUDE_PROJECTS": str(self.tmp / "claude"), "CODEX_SESSIONS": str(self.tmp / "codex"),
                    "LANG": "C.UTF-8"}
        (self.tmp / "home").mkdir()
        self.config()
        self.brief = self.tmp / "BRIEF.md"
        self.brief.write_text(f"Attempt ID: {A}\n\nDo it.\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def config(self, **kw):
        d = self.tmp / "config" / "herdr" / "plugins" / "config" / "agent.handoffs"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.json").write_text(json.dumps({**CFG, **kw}))

    # ---- plumbing ---------------------------------------------------------------------------------------------------

    def h(self, *args, stdin=None, event=None):
        env = dict(self.env)
        if event:
            env["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(event)
        return subprocess.run([*CMD, *args], input=stdin,
                              capture_output=True, text=True, env=env, timeout=60)

    def hook(self, pane="w1:p5", kind="pane_agent_status_changed", status=None):
        return self.h("hook", event={"event": kind, "data": {"pane_id": pane, "agent_status": status}})

    def fake(self, fn=None):
        st = json.loads(self.state.read_text())
        if fn:
            fn(st)
            self.state.write_text(json.dumps(st))
        return st

    def calls(self, group, cmd):
        return [c for c in self.fake()["calls"] if c[:2] == [group, cmd]]

    def set_agent(self, pane="w1:p5", **kw):
        def f(st):
            st["seq"] += 1
            st["agents"][pane].update(kw, state_change_seq=st["seq"])
        self.fake(f)

    def phase(self, attempt=A):
        p = self.h("status", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        rows = d["handoffs"] if isinstance(d, dict) else d
        for r in rows:
            if r.get("attempt") == attempt:
                return OLD.get(r["phase"], r["phase"])
        return None

    def wait_phase(self, want, timeout=12):
        end = time.time() + timeout
        ph = None
        while time.time() < end:
            ph = self.phase()
            if ph == want:
                return ph
            time.sleep(0.3)
        return ph

    def start(self, kind="claude", report=None):
        if report:
            self.brief.write_text(f"Attempt ID: {A}\n\nDo it.\n\nOutput:\n- `{report}`\n")
        p = self.h("start", "--brief", str(self.brief), "--kind", kind, "--cwd", "/w")
        return p

    def transcript(self, text, at=None, pane="w1:p5"):
        """A Claude transcript for the pane: the user prompt (with the ACK text), then `text` as the reply."""
        self.set_agent(pane, agent_session={"agent": "claude", "kind": "id", "value": "s1"}, cwd="/w")
        d = self.tmp / "claude" / "-w"
        d.mkdir(parents=True, exist_ok=True)
        now = time.time()
        t = lambda s: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(s)) + f".{int((s % 1) * 1000):03d}Z"
        recs = [{"type": "user", "timestamp": t(now - 600),
                 "message": {"role": "user", "content": f"... must be exactly: ACK {A}"}}]
        if text:
            recs.append({"type": "assistant", "timestamp": t(at if at is not None else now),
                         "message": {"id": "m1", "model": "x", "content": [{"type": "text", "text": text}],
                                     "usage": {"output_tokens": 5}}})
        (d / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")

    def complete(self):
        """A hand-off that reached completed (both trees agree on this one)."""
        self.assertEqual(self.start().returncode, 0)
        self.transcript(f"ACK {A}\n- done")
        time.sleep(1.2)
        self.hook(status="idle")
        time.sleep(1.2)
        self.h("refresh")
        self.assertEqual(self.phase(), "completed")


class Control(ControlBase):
    # ---- IR-06 ------------------------------------------------------------------------------------------------------

    def test_c01_prompt_contains_the_ack_but_no_reply(self):
        p = self.start(kind="codex")
        self.assertEqual(p.returncode, 0, p.stderr)
        prompt = self.calls("agent", "prompt")[0][3]
        self.assertIn(f"ACK {A}", prompt)
        self.fake(lambda st: st["screens"].update({"w1:p5": {"recent": prompt, "visible": prompt,
                                                              "recent-unwrapped": prompt}}))
        time.sleep(1.2)
        self.hook(status="idle")
        time.sleep(1.2)
        self.h("refresh")
        self.assertNotEqual(self.phase(), "completed", "the prompt's own ACK on screen counted as completion")

    # ---- IR-02 ------------------------------------------------------------------------------------------------------

    def test_c02_reply_before_report_then_delayed_report_without_a_second_event(self):
        self.config(observer_spawn=True)
        rep = self.tmp / "REPORT.md"
        self.assertEqual(self.start(report=str(rep)).returncode, 0)
        self.transcript(f"ACK {A}\n- done")
        time.sleep(1.2)
        self.hook(status="idle")                       # the only Herdr event
        time.sleep(2.5)
        rep.write_text("late report")
        self.assertEqual(self.wait_phase("completed"), "completed", "a late report needs a second Herdr event")

    def test_c03_report_before_reply_with_the_reply_flushed_after_the_idle_event(self):
        self.config(observer_spawn=True)
        rep = self.tmp / "REPORT.md"
        self.assertEqual(self.start(report=str(rep)).returncode, 0)
        rep.write_text("report first")
        self.transcript(None)
        time.sleep(1.2)                                # the hand-off is older than the old idle grace
        self.hook(status="idle")
        time.sleep(0.5)
        self.transcript(f"ACK {A}\n- done")            # the transcript catches up after the status event
        self.assertEqual(self.wait_phase("completed"), "completed",
                         "decided at the idle event (grace from the start) and never rechecked")

    def test_c04_stale_reply_from_an_earlier_attempt(self):
        self.fake(lambda st: st["agents"].update({"w1:p7": {
            "pane_id": "w1:p7", "name": "cl-res", "agent": "claude", "agent_status": "idle", "cwd": "/w",
            "tab_id": "w1:t7", "workspace_id": "w1", "state_change_seq": 1}}))
        self.transcript(f"ACK {A}\n- from before", at=time.time() - 2, pane="w1:p7")
        p = self.h("adopt", "cl-res", "--attempt", A)
        self.assertEqual(p.returncode, 0, p.stderr)
        time.sleep(1.2)
        self.hook(pane="w1:p7", status="idle")
        time.sleep(1.2)
        self.h("refresh")
        self.assertNotEqual(self.phase(), "completed", "a reply sent before the hand-off counted")

    # ---- repeated events, transient failure, restart ---------------------------------------------------------------

    def test_c05_burst_of_events_one_record_one_notification(self):
        self.assertEqual(self.start(kind="codex").returncode, 0)
        self.set_agent(agent_status="blocked")
        self.fake(lambda st: st["screens"].update({"w1:p5": {"visible": "Allow command? [y/n]"}}))
        env = dict(self.env, HERDR_PLUGIN_EVENT_JSON=json.dumps(
            {"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p5", "agent_status": "blocked"}}))
        procs = [subprocess.Popen([*CMD, "hook"], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(6)]
        for p in procs:
            p.wait(60)
        self.assertEqual(self.phase(), "needs_user")
        self.assertEqual(len(self.calls("notification", "show")), 1)

    def test_c06_transient_herdr_failure_is_not_gone(self):
        self.assertEqual(self.start(kind="codex").returncode, 0)
        self.set_agent(agent_status="working")
        self.fake(lambda st: st.update(fail={"agent get": 1}))
        self.hook(status="working")
        self.assertNotEqual(self.phase(), "gone", "a transport error was recorded as gone")
        self.assertEqual(self.calls("notification", "show"), [])

    def test_c07_server_restart_recovers_a_persisted_gone(self):
        self.assertEqual(self.start(kind="codex").returncode, 0)
        saved = self.fake()["agents"]["w1:p5"]
        self.fake(lambda st: st["agents"].pop("w1:p5"))
        self.hook(kind="pane_closed")
        self.assertEqual(self.phase(), "gone")
        self.fake(lambda st: st["agents"].update({"w1:p5": dict(saved, agent_status="working")}))  # restored
        self.h("startup")
        self.assertEqual(self.phase(), "working", "startup skipped the persisted gone entry")

    # ---- Herdr 0.9.5 integrations (17/11) --------------------------------------------------------------------------

    def row(self, attempt=A):
        p = self.h("status", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        return next(r for r in json.loads(p.stdout)["handoffs"] if r.get("attempt") == attempt)

    def test_c17_the_bound_session_completes_when_herdr_drops_it(self):
        self.assertEqual(self.start().returncode, 0)
        self.transcript(f"ACK {A}\n- done")                # Herdr reports session s1 for the pane
        self.hook(status="idle")                             # binds it in the ledger
        self.fake(lambda st: st["agents"]["w1:p5"].pop("agent_session"))   # a later record without it
        time.sleep(1.2)
        self.h("refresh")
        self.assertEqual(self.phase(), "completed", "the transcript of the bound session was not found")
        led = self.tmp / "state" / "herdr" / "plugins" / "agent.handoffs" / "handoffs-ledger.v1.jsonl"
        bound = [json.loads(x).get("agent_session") for x in led.read_text().splitlines()
                 if '"agent_session"' in x]
        self.assertEqual(bound, [{"agent": "claude", "kind": "id", "value": "s1"}])

    def test_c18_a_restored_agent_that_is_not_running_is_unknown_not_gone(self):
        self.assertEqual(self.start(kind="codex").returncode, 0)
        self.set_agent(agent_status="working", agent_session={"agent": "codex", "kind": "id", "value": "c1"})
        self.hook(status="working")

        def restored(st):        # Herdr after a restart: same pane and name, no agent kind, status unknown
            a = st["agents"]["w1:p5"]
            a.pop("agent")
            a["agent_status"] = "unknown"
        self.fake(restored)
        self.h("startup")
        self.assertEqual(self.phase(), "working")
        r = self.row()
        self.assertEqual((r["state"], r["reason"], r["session"]), ("unknown", "not running", "c1"))
        self.assertEqual(self.calls("notification", "show"), [])

    def test_c19_agent_marks_publish_an_icon_for_untracked_agents(self):
        self.hook(pane="w1:p9", status="working")
        self.assertEqual(self.calls("pane", "report-metadata"), [], "off by default")
        self.assertEqual(self.calls("agent", "get"), [], "off by default")
        self.config(agent_marks=True, glyphs={"base": "geo", "needs-you": "B"})   # Herdr blocked = needs-you
        self.hook(pane="w1:p9", status="working")         # no record: the event's status, no name
        self.hook(pane="w1:p9", status="blocked")
        toks = [[c[i + 1] for i, x in enumerate(c) if x == "--token"] for c in self.calls("pane", "report-metadata")]
        self.assertEqual(toks, [["ho_icon=\u25cf", "ho_lead=\u25cf"], ["ho_icon=B", "ho_lead=B"]])

    # ---- tab titles (PLG-5) -------------------------------------------------------------------------------------------

    def label(self, tab="w1:t5"):
        return self.fake()["tabs"].get(tab)

    def test_c20_tab_titles_follow_the_state_and_restore_when_turned_off(self):
        self.assertEqual(self.start().returncode, 0)
        original = self.label()
        self.assertEqual(self.calls("tab", "rename"), [], "off by default")
        self.config(tab_titles=True)
        self.h("refresh")
        self.assertEqual(self.label(), "* a1 w")
        self.transcript(f"ACK {A}\n- done")
        time.sleep(1.2)
        self.hook(status="idle")
        time.sleep(1.2)
        self.h("refresh")
        self.assertEqual(self.label(), "+ a1 w")
        n = len(self.calls("tab", "rename"))
        self.h("refresh")
        self.assertEqual(len(self.calls("tab", "rename")), n, "an unchanged title is not renamed again")
        self.config(tab_titles=False)
        self.h("refresh")
        self.assertEqual(self.label(), original)

    def test_c21_a_tab_renamed_by_the_person_is_released(self):
        self.config(tab_titles=True)
        self.assertEqual(self.start().returncode, 0)
        self.assertEqual(self.label(), "* a1 w")
        self.fake(lambda st: st["tabs"].update({"w1:t5": "mine"}))
        self.complete_after_start()
        self.config(tab_titles=False)
        self.h("refresh")
        self.assertEqual(self.label(), "mine")

    def complete_after_start(self):
        self.transcript(f"ACK {A}\n- done")
        time.sleep(1.2)
        self.hook(status="idle")
        time.sleep(1.2)
        self.h("refresh")
        self.assertEqual(self.phase(), "completed")

    def test_c22_adopted_tabs_are_never_renamed(self):
        self.config(tab_titles=True)
        self.fake(lambda st: st["tabs"].update({"w1:t5": "theirs"}))
        self.set_agent_new("w1:p5", "claude-x")
        p = self.h("adopt", "claude-x", "--attempt", A)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.h("refresh")
        self.hook(status="idle")
        self.assertEqual(self.calls("tab", "rename"), [])
        self.assertEqual(self.label(), "theirs")

    def set_agent_new(self, pane, name):
        self.fake(lambda st: st["agents"].update({pane: {
            "pane_id": pane, "name": name, "agent": "claude", "agent_status": "idle", "tab_id": "w1:t5",
            "workspace_id": "w1", "cwd": "/w", "state_change_seq": 1}}))

    # ---- close ------------------------------------------------------------------------------------------------------

    def test_c08_repurposed_tab_is_not_closed(self):
        self.complete()
        self.set_agent(name="the-persons-own-agent")
        self.h("close", "--yes")
        self.assertEqual(self.calls("tab", "close"), [], "closed a tab that now runs someone else's agent")

    def test_c09_tab_with_an_extra_pane_is_not_closed(self):
        self.complete()
        self.fake(lambda st: st["panes_extra"].append({"pane_id": "w1:p50", "tab_id": "w1:t5", "workspace_id": "w1"}))
        self.h("close", "--yes")
        self.assertEqual(self.calls("tab", "close"), [], "closed a tab the person split and reused")

    def test_c10_double_close(self):
        self.complete()
        self.h("close", "--yes")
        self.h("close", "--yes")
        self.assertEqual(len(self.calls("tab", "close")), 1)

    # ---- popup name --------------------------------------------------------------------------------------------------

    def popup(self, name):
        return self.h("start-popup", stdin=f"{self.brief}\ncodex\n/w\n{name}\ny\n\n\n")

    def test_c11_invalid_popup_name(self):
        self.popup("Bad Name!")
        self.assertEqual(self.calls("tab", "create"), [], "an invalid typed name was started")

    def test_c12_duplicate_popup_name(self):
        self.fake(lambda st: st["agents"].update({"w1:p40": {
            "pane_id": "w1:p40", "name": "taken", "agent": "codex", "agent_status": "idle", "cwd": "/w",
            "tab_id": "w1:t40", "workspace_id": "w1", "state_change_seq": 1}}))
        self.popup("taken")
        self.assertEqual(self.calls("tab", "create"), [], "a live agent's name was reused")

    # ---- prompt retry ------------------------------------------------------------------------------------------------

    def blocked_start(self):
        self.fake(lambda st: st.update(start_result="blocked"))
        self.start(kind="claude")
        self.assertEqual(self.calls("agent", "prompt"), [])

    def test_c13_double_prompt_is_idempotent(self):
        self.blocked_start()
        self.set_agent(agent_status="idle")
        first, second = self.h("prompt", A), self.h("prompt", A)
        self.assertEqual(len(self.calls("agent", "prompt")), 1)
        self.assertEqual((first.returncode, second.returncode), (0, 0), second.stderr)

    def test_c14_prompt_retry_while_the_startup_dialog_is_still_open(self):
        self.blocked_start()
        self.h("prompt", A)                            # the person has not answered the dialog yet
        self.assertEqual(self.calls("agent", "prompt"), [], "prompted an agent still blocked at startup")

    def test_c15_prompt_retry_on_a_repurposed_pane(self):
        self.blocked_start()
        self.set_agent(agent_status="idle", name="someone-else")
        self.h("prompt", A)
        self.assertEqual(self.calls("agent", "prompt"), [], "prompted a pane that now runs another agent")

    def test_c16_prompt_retry_on_an_adopted_pane(self):
        self.fake(lambda st: st["agents"].update({"w1:p7": {
            "pane_id": "w1:p7", "name": "cl-res", "agent": "claude", "agent_status": "idle", "cwd": "/w",
            "tab_id": "w1:t7", "workspace_id": "w1", "state_change_seq": 1}}))
        self.h("adopt", "cl-res", "--attempt", A)
        self.h("prompt", A)
        self.assertEqual(self.calls("agent", "prompt"), [], "prompted a resident pane the plugin did not start")

    def test_c23_an_adopted_codex_pane_completes_from_its_older_rollout(self):
        """18/11 live: a Codex re-review adopted in the pane of the first review read "ACK unknown": Herdr reported
        no Codex session, and the rollout fallback only took rollouts started after the adoption."""
        from tests.fakes import codex_rollout
        self.fake(lambda st: st["agents"].update({"w1:p7": {
            "pane_id": "w1:p7", "name": "cx-res", "agent": "codex", "agent_status": "working", "cwd": "/w/review",
            "tab_id": "w1:t7", "workspace_id": "w1", "state_change_seq": 1}}))
        old = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 3600))
        since = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 60))
        p = self.h("adopt", "cx-res", "--attempt", A, "--since", since)
        self.assertEqual(p.returncode, 0, p.stderr)
        now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        codex_rollout(self.tmp / "codex", "019a-old-session", "/w/review", old, reply=f"ACK {A}\n- done", end=now,
                      day=time.strftime("%Y/%m/%d"))
        self.set_agent("w1:p7", agent_status="idle")
        time.sleep(1.2)
        self.hook(pane="w1:p7", status="idle")
        time.sleep(1.2)
        self.h("refresh")
        self.assertEqual(self.phase(), "completed")


if __name__ == "__main__":
    unittest.main()
