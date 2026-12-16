"""Regression checks for the December review, using only isolated fixture state."""
import datetime as dt
import fcntl
import io
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

from tests.base import Case
from handoffs import actions, assess, board, cli, display, hook, ledger, live, observer, paths, spin, transcripts, watch
from handoffs.herdr import Lookup

ROOT = Path(__file__).resolve().parent.parent
BIN = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust/target/release/handoffs")


class Review(Case):
    def test_session_requires_regular_file_and_stays_in_root(self):
        outside = self.tmp / "outside.jsonl"
        outside.write_text("{}\n")
        cdir = Path(os.environ["CLAUDE_PROJECTS"]) / "project"
        (cdir / "demo.jsonl").mkdir(parents=True)
        (cdir / "link.jsonl").symlink_to(outside)
        self.assertIsNone(transcripts.claude_file("demo"))
        self.assertIsNone(transcripts.claude_file("link"))
        self.assertIsNone(transcripts.claude_file("../../outside"))
        self.assertIsNone(transcripts.claude_file(str(outside.with_suffix(""))))
        self.assertIsNone(transcripts.claude_file("*"))
        sdir = Path(os.environ["CODEX_SESSIONS"]) / "2026/12/15"
        sdir.mkdir(parents=True)
        (sdir / "rollout-real.jsonl").write_text("{}\n")
        (sdir / "rollout-link.jsonl").symlink_to(outside)
        self.assertIsNone(transcripts.codex_file("*"))
        self.assertIsNone(transcripts.codex_file("link"))
        self.assertIsNone(transcripts.codex_file("../real"))
        adir = Path(os.environ["AGY_BRAIN"]) / "esc/.system_generated/logs"
        adir.mkdir(parents=True)
        (adir / "transcript.jsonl").symlink_to(outside)
        self.assertIsNone(transcripts.agy_file("esc"))

    def test_explicit_session_waits_for_own_rollout(self):
        path = Path(os.environ["CODEX_SESSIONS"]) / "2026/12/15/rollout-first.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": "/w"}}))
        self.assertIsNone(transcripts.codex_file("second", "/w"))
        self.assertIsNone(transcripts.codex_file(None, "/w", "2026-12-15T00:00:00Z"))

    def test_prompt_starts_fresh_idle_window(self):
        attempt = self.register(prompted=False)["attempt"]
        self.ledger.append("phase", attempt, phase="startup_blocked", detail="trust")
        self.fake.add_agent("w1:p5", "codex-x", kind="codex", status="idle")
        spawned = []
        hook.handle_event({"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p5", "agent_status": "idle"}},
                          self.herdr, self.ledger, dict(self.cfg, observer_spawn=True), spawn=spawned.append)
        self.assertEqual(spawned, [])
        self.ledger.append("prompted", attempt)
        self.assertIsNone(self.entry()["idle_since"])
        self.assertIsNone(self.entry()["status"])
        now = dt.datetime(2026, 12, 15, 12, 1, 1, tzinfo=dt.timezone.utc)
        entry = {**self.entry(), "prompted_at": "2026-12-15T12:01:00Z", "idle_since": "2026-12-15T12:00:00Z"}
        ev = assess.evaluate(entry, Lookup("live", self.fake.agents["w1:p5"]),
                             {"transcript": None, "transcript_mtime": None, "report": ("none", None), "screen": None},
                             now, self.cfg)
        self.assertEqual(ev["pending"], "settling")

    def test_close_during_observation_wins_and_tail_errors_even_nonstrict(self):
        attempt = self.register()["attempt"]
        self.fake.add_agent("w1:p5", "codex-x", kind="codex", status="blocked")
        obs = observer.Observer(attempt, self.herdr, self.ledger, self.cfg)
        def close(*args):
            self.ledger.append("phase", attempt, phase="gone")
            return {}
        with mock.patch.object(obs, "_facts", side_effect=close):
            self.assertFalse(obs.step()["changed"])
        self.assertEqual(self.entry()["phase"], "gone")
        bad_path = self.tmp / "as-dir"
        bad_path.mkdir()
        with self.assertRaises(ledger.LedgerError):
            ledger.Ledger(bad_path, strict=False).append("status", attempt, status="idle")

    def test_watch_detail_and_board_strip_controls(self):
        entry = self.register()
        line = watch.line(entry, "no_ack", "first\t\x1b[2Jsecond")
        self.assertNotIn("\t", line)
        self.assertNotIn("\x1b", line)
        self.assertEqual(display.clean("a\u2066\x9bb"), "a b")
        rows = board.rows([], [{"pane_id": "p", "name": "a\x1b[2J\x1b]52;c;x\x07b", "agent_status": "working"}])
        rendered = "\n".join(ln for ln, _ in board.compose(rows))
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\x07", rendered)

    def test_watch_and_config_reject_unusable_intervals(self):
        for flag, value in (("--heartbeat", "0"), ("--poll", "inf"), ("--timeout", "nan"),
                            ("--heartbeat", "1e20"), ("--timeout", "-1")):
            with self.subTest(flag=flag, value=value), self.assertRaises(cli.UsageError):
                cli.parser().parse_args(["watch", "A", flag, value])
        paths.config_dir().mkdir(parents=True)
        (paths.config_dir() / "config.json").write_text(json.dumps({"tick_s": 1e20, "settle_s": True}))
        cfg = paths.config()
        self.assertEqual((cfg["tick_s"], cfg["settle_s"]), (paths.DEFAULTS["tick_s"], paths.DEFAULTS["settle_s"]))
        st = live.apply(live.new_state("p", "s"), {"hook_event_name": "SubagentStart", "agent_id": "c"},
                        1000, {"agent_tree": True, "tree_ttl_s": 1e20})
        self.assertIn("c", st["children"])
        now = dt.datetime(2026, 12, 15, 12, 5, 0, tzinfo=dt.timezone.utc)
        entry = {**self.register(prompted_at="2026-12-15T12:00:00Z"), "idle_since": "2026-12-15T12:00:00Z"}
        agent = {"pane_id": "w1:p5", "name": "codex-x", "agent": "codex", "agent_status": "idle"}
        tr = {"file": "/t", "agent": "codex", "last_reply": None,
              "limit": {"5h": {"used_percent": 100.0, "resets_at": 1e20}}}
        ev = assess.evaluate(entry, Lookup("live", agent),
                             {"transcript": tr, "transcript_mtime": now - dt.timedelta(minutes=1),
                              "report": ("none", None), "screen": None}, now, self.cfg)
        self.assertEqual((ev["phase"], ev["detail"]), ("limited", "5h limit, resets ?"))

    def test_non_object_config_and_hook_events_ignored(self):
        paths.config_dir().mkdir(parents=True)
        (paths.config_dir() / "config.json").write_text("[]")
        self.assertEqual(paths.config(), paths.DEFAULTS)
        self.assertIsNone(hook.handle_event([], self.herdr, self.ledger, self.cfg))
        self.assertIsNone(hook.handle_event({"event": "pane_closed", "data": []}, self.herdr, self.ledger, self.cfg))

    def test_failed_frames_stop_spinner(self):
        cfg = dict(self.cfg, agent_marks=True, spinner="ab")
        with mock.patch.object(spin, "listing", return_value={}), mock.patch.object(spin, "frame", return_value=OSError()):
            self.assertEqual(spin.run(self.herdr, self.ledger, cfg_fn=lambda: cfg, ticks=spin.MAX_FAILS,
                                      sleep=lambda _: None), 1)

    def test_watch_skips_recovered_initial_gone_and_bounds_events(self):
        attempt = self.register()["attempt"]
        self.ledger.append("phase", attempt, phase="gone")
        self.fake.add_agent("w1:p5", "codex-x", kind="codex", status="working")
        record = {}
        code = watch.run(attempt, timeout_s=0, herdr=self.herdr, ledger=self.ledger, cfg=self.cfg,
                         out=io.StringIO(), record=record)
        self.assertEqual((code, record["phase"]), (3, "working"))
        seen_subs = []
        class Stream:
            def __init__(self):
                self.sock = mock.Mock()
                self.n = 0
            def __iter__(self):
                return self
            def __next__(self):
                self.n += 1
                return {"event": "pane.closed", "data": {"pane_id": "other"}}
        stream = Stream()
        def sub(subs, timeout=None):
            seen_subs.extend(subs)
            return stream
        self.herdr.socket_path = "/tmp/fake.sock"
        ticks = iter([0.0, 0.4, 1.1])
        with mock.patch.object(self.herdr, "subscribe", side_effect=sub), \
                mock.patch.object(watch.time, "monotonic", side_effect=lambda: next(ticks)):
            self.assertFalse(watch.Events(self.herdr, "w1:p5")(1.0))
        self.assertIn({"type": "tab.closed"}, seen_subs)
        self.assertAlmostEqual(stream.sock.settimeout.call_args_list[-1].args[0], 0.6)

    def test_adopt_rechecks_after_lookup_and_prompt_drops_lock(self):
        attempt = "race.a1"
        self.fake.add_agent("w1:p5", "codex-x", kind="codex", status="working")
        lookup = self.herdr.lookup
        def concurrent_lookup(target):
            self.register(attempt=attempt)
            return lookup(target)
        with mock.patch.object(self.herdr, "lookup", side_effect=concurrent_lookup):
            with self.assertRaises(actions.ActionError):
                actions.adopt("w1:p5", attempt, self.herdr, self.ledger)
        att2 = self.register(attempt="pend.a1", pane="w1:p6", name="codex-p", prompted=False)["attempt"]
        self.ledger.append("phase", att2, phase="startup_blocked", detail="trust")
        ledger.keep_prompt(att2, "p")
        self.fake.add_agent("w1:p6", "codex-p", kind="codex", status="idle")
        unlocked = []
        real_prompt = self.herdr.agent_prompt
        def check_prompt(pane, text):
            fd = os.open(str(self.ledger.path) + ".lock", os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                unlocked.append(True)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            return real_prompt(pane, text)
        with mock.patch.object(self.herdr, "agent_prompt", side_effect=check_prompt):
            self.assertEqual(actions.prompt_pending(att2, self.herdr, self.ledger), {"sent": True})
        self.assertEqual(unlocked, [True])

    def test_nullable_board_status_and_validation(self):
        row, = board.rows([], [{"pane_id": "p", "agent_status": None}])
        self.assertEqual(row["phase"], "")
        with self.assertRaises(actions.ActionError):
            actions.check_plan("ok", "A.a1\n", self.ledger, ())
        with self.assertRaises(actions.ActionError):
            actions.check_plan("ok\n", "A.a1", self.ledger, ())
        with self.assertRaises(actions.ActionError):
            actions.start({"prompt": "hi\rthere"}, self.herdr, self.ledger)

    def test_incomplete_ledger_record_is_counted(self):
        lines = [
            json.dumps({"schema": 1, "attempt": "A", "event": "created"}),
            json.dumps({"schema": 1, "seq": 1, "ts": "t", "attempt": [1], "event": "created"}),
            json.dumps({"schema": 1, "seq": 2, "ts": "t", "attempt": "A", "event": "phase"}),
        ]
        self.ledger.path.write_text("\n".join(lines) + "\n")
        self.assertEqual(self.ledger.entries(), {})
        self.assertEqual(self.ledger.stats["corrupt"], 3)

    def test_native_ticks_symlink_loop_and_debug_parse(self):
        if not BIN.is_file():
            self.skipTest(f"no native build at {BIN}")
        env = {**os.environ, "HANDOFFS_STATE_DIR": "/dev/null/state"}
        p = subprocess.run([str(BIN), "debug", "parse", "status"], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual((p.returncode, json.loads(p.stdout)["ok"]), (0, True), p.stderr)
        p = subprocess.run([str(BIN), "spinner", "--ticks", "abc"], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(p.returncode, 2, p.stderr)
        briefs = self.tmp / "briefs"
        (briefs / "sub").mkdir(parents=True)
        (briefs / "sub" / "loop").symlink_to(briefs / "sub")
        paths.config_dir().mkdir(parents=True, exist_ok=True)
        (paths.config_dir() / "config.json").write_text(json.dumps({"briefs_dir": str(briefs)}))
        fake_state = self.tmp / "fake.json"
        fake_state.write_text(json.dumps(self.fake.state()))
        run_env = {**os.environ, "HERDR_BIN_PATH": str(ROOT / "tests/fake_herdr_cli.py"),
                   "FAKE_HERDR_STATE": str(fake_state)}
        p = subprocess.run([str(BIN), "start-popup"], input="\n", capture_output=True, text=True, env=run_env,
                           timeout=10)
        self.assertGreaterEqual(p.returncode, 0, p.stderr)
        p = subprocess.run(["/bin/sh", "handoffs-run", "status", "--json"], cwd=ROOT / "bin",
                           capture_output=True, text=True, env=run_env, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.ledger.append("created", "NP.a1", kind="codex", name="c", pane_id=None, tab_id=None, workspace_id="w1",
                           cwd="/w", brief_path="/b", report_path=None, ack="ACK NP.a1", created_tab=False,
                           adopted=True, prompt_sha256=None, created_at="2026-12-15T00:00:00Z")
        self.ledger.append("phase", "NP.a1", phase="completed", detail="ok")
        p = subprocess.run([str(BIN), "reply-popup"], input="\n", capture_output=True, text=True,
                           env={**run_env, "HERDR_PLUGIN_CONTEXT_JSON": "{}"}, timeout=10)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("No agent focused", p.stdout)
