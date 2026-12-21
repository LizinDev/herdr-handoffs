"""The spinner: animated $ho_icon/$ho_lead for working agents (config "spinner" + "agent_marks"), against a fake
Herdr socket for the frames and the fake CLI for the static icons put back afterwards. The native build runs the
same scenario as a black box (`handoffs spinner --ticks N` with HERDR_SOCKET_PATH and HERDR_BIN_PATH faked)."""
import json
import os
import subprocess
import time
import unittest
from pathlib import Path

from handoffs import spin
from handoffs.herdr import Herdr
from tests.base import Case
from tests.fakes import FakeSocket

ROOT = Path(__file__).resolve().parent.parent
NATIVE = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")
FRAMES = "⠋⠙⠹"


class Spinner(Case):
    def setUp(self):
        super().setUp()
        self.sock = FakeSocket()
        self.herdr = Herdr(bin_path="herdr", runner=self.fake, socket_path=self.sock.path)
        self.cfg.update(agent_marks=True, glyphs="geo", spinner=FRAMES, spinner_ms=50)
        self.sock.agents = [{"pane_id": "w1:p1", "agent": "claude", "agent_status": "working"},
                            {"pane_id": "w1:p2", "agent": "codex", "name": "rev", "agent_status": "working"},
                            {"pane_id": "w1:p3", "agent": "claude", "agent_status": "idle"}]
        self.fake.add_agent("w1:p1", None, kind="claude", status="idle")

    def tearDown(self):
        self.sock.close()
        super().tearDown()

    def frames_sent(self):
        """(pane, tokens) per frame report, in arrival order (a frame's reports are sent together: any order)."""
        return [(r["params"]["pane_id"], r["params"]["tokens"]) for r in self.sock.requests
                if r["method"] == "pane.report_metadata"]

    def frames_sorted(self):
        return sorted(self.frames_sent(), key=lambda x: (x[0], x[1]["ho_icon"]))

    def test_frames(self):
        self.assertEqual(spin.frames({"spinner": "ab\x07"}), ["a", "b"])
        self.assertEqual(spin.frames({"spinner": ["⣾x", "", 3, " ⣽"]}), ["⣾", "⣽"])
        self.assertEqual(spin.frames({}), [])
        self.assertFalse(spin.enabled({"spinner": "ab"}))                  # needs agent_marks
        self.assertFalse(spin.enabled({"spinner": "a", "agent_marks": True}))
        self.assertTrue(spin.enabled({"spinner": "ab", "agent_marks": True}))

    def test_working_agents_get_successive_frames_and_others_nothing(self):
        prev, _ = spin.tick(self.herdr, self.ledger, self.cfg, 0, set())
        spin.tick(self.herdr, self.ledger, self.cfg, 1, prev)
        self.assertEqual(self.frames_sorted(), [
            ("w1:p1", {"ho_icon": "⠋", "ho_lead": "⠋ claude"}), ("w1:p1", {"ho_icon": "⠙", "ho_lead": "⠙ claude"}),
            ("w1:p2", {"ho_icon": "⠋", "ho_lead": "⠋ rev"}), ("w1:p2", {"ho_icon": "⠙", "ho_lead": "⠙ rev"})])
        self.assertEqual(self.fake.calls, [])                                # no process per frame

    def test_an_agent_that_stops_gets_its_static_icon_back(self):
        prev, _ = spin.tick(self.herdr, self.ledger, self.cfg, 0, set())
        self.sock.agents[0]["agent_status"] = "idle"
        self.assertEqual(spin.tick(self.herdr, self.ledger, self.cfg, 1, prev)[0], {"w1:p2"})
        marks = [c for c in self.fake.calls if c[:2] == ["pane", "report-metadata"]]
        self.assertEqual([(c[2], c[-1]) for c in marks], [("w1:p1", "ho_lead=○ claude")])

    def test_a_tracked_hand_off_gets_its_own_tokens_back(self):
        self.register(pane="w1:p1", kind="claude", name="cl-x")
        prev, _ = spin.tick(self.herdr, self.ledger, self.cfg, 0, set())
        self.sock.agents[0]["agent_status"] = "idle"
        spin.tick(self.herdr, self.ledger, self.cfg, 1, prev)
        marks = [c for c in self.fake.calls if c[:2] == ["pane", "report-metadata"] and c[2] == "w1:p1"]
        self.assertEqual(len(marks), 1)
        self.assertIn("ho_summary=X-20261107.a1 · working", marks[0])

    def test_run_is_bounded_single_and_settles_on_exit(self):
        cfg = dict(self.cfg)
        self.assertEqual(spin.run(self.herdr, self.ledger, cfg_fn=lambda: cfg, ticks=3, sleep=lambda s: None), 0)
        self.assertEqual(len(self.frames_sent()), 6)
        # on exit the agents still working get their static icon (the spinner is gone)
        marks = {c[2] for c in self.fake.calls if c[:2] == ["pane", "report-metadata"]}
        self.assertEqual(marks, {"w1:p1", "w1:p2"})
        self.assertFalse((Path(os.environ["XDG_STATE_HOME"]) / "herdr/plugins/agent.handoffs/spinner.pid").exists())
        with spin.single() as mine:                                         # a second spinner exits at once
            self.assertTrue(mine)
            self.assertEqual(spin.run(self.herdr, self.ledger, cfg_fn=lambda: cfg, ticks=3,
                                      sleep=lambda s: None), 0)

    def lists(self):
        return sum(1 for r in self.sock.requests if r["method"] == "agent.list")

    def test_agents_are_listed_once_a_second_not_per_frame(self):
        t = [0.0]
        cfg = dict(self.cfg)
        sleep = lambda s: t.__setitem__(0, t[0] + s)                            # spinner_ms 50: 20 frames/s
        spin.run(self.herdr, self.ledger, cfg_fn=lambda: cfg, ticks=40, sleep=sleep, clock=lambda: t[0])
        self.assertEqual(len(self.frames_sent()), 80)                          # 40 frames x 2 working agents
        self.assertLessEqual(self.lists(), 4 + 1)                              # ~2 s of frames, + the final settle

    def test_a_stop_is_seen_within_a_second_and_settled(self):
        t = [0.0]
        cfg = dict(self.cfg)

        def sleep(s):
            t[0] += s
            if t[0] > 0.5:
                self.sock.agents[1]["agent_status"] = "idle"
        spin.run(self.herdr, self.ledger, cfg_fn=lambda: cfg, ticks=30, sleep=sleep, clock=lambda: t[0])
        rev = [f for p, f in self.frames_sent() if p == "w1:p2"]
        self.assertLessEqual(len(rev), 1.1 / 0.05 + 1)                         # frames stop at the next listing
        marks = [c for c in self.fake.calls if c[:2] == ["pane", "report-metadata"] and c[2] == "w1:p2"]
        self.assertEqual(len(marks), 1)

    def test_off_or_unreachable_ends_the_loop(self):
        self.assertEqual(spin.run(self.herdr, self.ledger, cfg_fn=lambda: {"spinner": FRAMES}, ticks=5,
                                  sleep=lambda s: None), 0)
        self.sock.close()
        h = Herdr(bin_path="herdr", runner=self.fake, socket_path=str(self.tmp / "nope.sock"))
        self.assertEqual(spin.run(h, self.ledger, cfg_fn=lambda: self.cfg, sleep=lambda s: None), 1)

    @unittest.skipUnless(NATIVE.is_file(), f"no native build at {NATIVE}")
    def test_native_black_box(self):
        state = self.tmp / "fake-herdr.json"
        state.write_text(json.dumps({"agents": {}, "screens": {}, "calls": [], "tabs": {}, "panes_extra": [],
                                     "next": 5, "start_result": "ok", "plugins": [], "fail": {},
                                     "fail_mode": "refused", "seq": 0}))
        conf = self.tmp / "conf"
        conf.mkdir()
        (conf / "config.json").write_text(json.dumps({"agent_marks": True, "glyphs": "geo", "spinner": FRAMES,
                                                      "spinner_ms": 50}))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp),
               "XDG_STATE_HOME": str(self.tmp / "nstate"), "HANDOFFS_CONFIG_DIR": str(conf),
               "HERDR_SOCKET_PATH": self.sock.path, "FAKE_HERDR_STATE": str(state),
               "HERDR_BIN_PATH": str(ROOT / "tests" / "fake_herdr_cli.py")}
        p = subprocess.run([str(NATIVE), "spinner", "--ticks", "2"], env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.frames_sorted(), [
            ("w1:p1", {"ho_icon": "⠋", "ho_lead": "⠋ claude"}), ("w1:p1", {"ho_icon": "⠙", "ho_lead": "⠙ claude"}),
            ("w1:p2", {"ho_icon": "⠋", "ho_lead": "⠋ rev"}), ("w1:p2", {"ho_icon": "⠙", "ho_lead": "⠙ rev"})])
        self.assertEqual(sum(1 for r in self.sock.requests if r["method"] == "agent.list"), 2)   # 1 + final settle
        calls = json.loads(state.read_text())["calls"]
        self.assertEqual(sorted(c[2] for c in calls if c[:2] == ["pane", "report-metadata"]), ["w1:p1", "w1:p2"])

    @unittest.skipUnless(NATIVE.is_file(), f"no native build at {NATIVE}")
    def test_stop_waits_so_a_restart_gets_the_lock(self):
        """18/11 live: `spinner --stop` returned before the old spinner let go of its lock, so the spinner `startup`
        started right after exited at once and the icons stopped animating."""
        state = self.tmp / "fake-herdr.json"
        state.write_text(json.dumps({"agents": {}, "screens": {}, "calls": [], "tabs": {}, "panes_extra": [],
                                     "next": 5, "start_result": "ok", "plugins": [], "fail": {},
                                     "fail_mode": "refused", "seq": 0}))
        conf = self.tmp / "conf2"
        conf.mkdir()
        (conf / "config.json").write_text(json.dumps({"agent_marks": True, "spinner": FRAMES, "spinner_ms": 50}))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp),
               "XDG_STATE_HOME": str(self.tmp / "s2"), "HANDOFFS_CONFIG_DIR": str(conf),
               "HERDR_SOCKET_PATH": self.sock.path, "FAKE_HERDR_STATE": str(state),
               "HERDR_BIN_PATH": str(ROOT / "tests" / "fake_herdr_cli.py")}
        pidfile = self.tmp / "s2" / "herdr" / "plugins" / "agent.handoffs" / spin.PIDFILE
        for _ in range(2):
            old = subprocess.Popen([str(NATIVE), "spinner"], env=env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text().strip() == str(old.pid):
                    break
                time.sleep(0.05)
            self.assertEqual(pidfile.read_text().strip(), str(old.pid), "the new spinner did not get the lock")
            p = subprocess.run([str(NATIVE), "spinner", "--stop"], env=env, capture_output=True, timeout=10)
            self.assertEqual(p.returncode, 0)
            self.assertIsNotNone(old.poll(), "--stop returned while the old spinner still ran")

    @unittest.skipUnless(NATIVE.is_file(), f"no native build at {NATIVE}")
    def test_sigterm_wakes_a_long_frame_wait(self):
        """The frame wait is one poll(2) on a self-pipe: no wake-ups while it waits, and SIGTERM ends it at once."""
        import signal

        from handoffs import PLUGIN_ID
        state = self.tmp / "fake-herdr.json"
        state.write_text(json.dumps({"agents": {}, "screens": {}, "calls": [], "tabs": {}, "panes_extra": [],
                                     "next": 5, "start_result": "ok", "plugins": [], "fail": {},
                                     "fail_mode": "refused", "seq": 0}))
        conf = self.tmp / "conf3"
        conf.mkdir()
        (conf / "config.json").write_text(json.dumps({"agent_marks": True, "spinner": FRAMES, "spinner_ms": 5000}))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp),
               "XDG_STATE_HOME": str(self.tmp / "s3"), "HANDOFFS_CONFIG_DIR": str(conf),
               "HERDR_SOCKET_PATH": self.sock.path, "FAKE_HERDR_STATE": str(state),
               "HERDR_BIN_PATH": str(ROOT / "tests" / "fake_herdr_cli.py")}
        pidfile = self.tmp / "s3" / "herdr" / "plugins" / PLUGIN_ID / spin.PIDFILE
        proc = subprocess.Popen([str(NATIVE), "spinner"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text().strip() == str(proc.pid):
                    break
                time.sleep(0.05)
            time.sleep(0.5)   # the first frame is drawn; the 5 s wait has started

            def switches():
                status = Path(f"/proc/{proc.pid}/status").read_text()
                return int(next(ln.split()[1] for ln in status.splitlines() if ln.startswith("voluntary_ctxt")))
            before = switches()
            time.sleep(1.0)
            self.assertLess(switches() - before, 10, "the wait woke up repeatedly (a step sleep, not one poll)")
            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=5), 0)
            self.assertLess(time.monotonic() - t0, 0.5, "SIGTERM did not end the frame wait at once")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
