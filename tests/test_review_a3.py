"""Regression cases for review a3. Production commands run with disposable state."""
import fcntl
import json
import os
import runpy
import shutil
import socket
import subprocess
import threading
import time
import unittest

from tests import test_plg_rereview as fixtures
from tests.base import Case
from handoffs import display, live, paths

PANE = fixtures.PANE


class Commands(unittest.TestCase):
    setUp = fixtures.Rereview.setUp
    builds = fixtures.Rereview.builds
    command = fixtures.Rereview.command
    installer = fixtures.Rereview.installer
    state_dir = fixtures.Rereview.state_dir
    hook = fixtures.Rereview.hook

    def event(self, build, event, **data):
        self.command([*build, "hook"], HANDOFFS_STATE_DIR=str(self.state_dir(build)),
                     HERDR_PLUGIN_EVENT_JSON=json.dumps({"event": event, "data": {"pane_id": PANE, **data}}))

    def test_late_hooks_after_close(self):
        for build in self.builds():
            for event, late in (("pane_agent_detected", "old"), ("pane_closed", "old"), (None, "")):
                with self.subTest(build=build[-1], event=event):
                    state = self.state_dir(build)
                    shutil.rmtree(state, ignore_errors=True)
                    self.hook(build, "Stop", "old")
                    self.event(build, "pane_exited")
                    if event:
                        self.event(build, event)
                    self.hook(build, "PreToolUse", late, tool_name="Read")
                    self.assertFalse((state / "live/w1_p1.json").exists())

    def test_two_closes_remember_both_sessions_and_children(self):
        for build in self.builds():
            with self.subTest(build=build[-1]):
                self.hook(build, "Stop", "first")
                self.hook(build, "SubagentStart", "child-session", agent_id="first-child")
                self.event(build, "pane_exited")
                self.hook(build, "Stop", "second")
                self.event(build, "pane_exited")
                self.hook(build, "Stop", "first")
                self.hook(build, "PreToolUse", "child-session", agent_id="first-child", tool_name="Read")
                self.assertFalse((self.state_dir(build) / "live/w1_p1.json").exists())

    def test_replacement_accepts_settle_without_a_session(self):
        for build in self.builds():
            with self.subTest(build=build[-1]):
                self.hook(build, "Stop", "old")
                self.event(build, "pane_exited")
                self.hook(build, "PreToolUse", "new", tool_name="Read")
                self.event(build, "pane_agent_status_changed", agent_status="idle")
                state = json.loads((self.state_dir(build) / "live/w1_p1.json").read_text())
                self.assertIsNone(state["action"])

    def test_known_child_of_retired_root(self):
        for build in self.builds():
            with self.subTest(build=build[-1]):
                self.hook(build, "Stop", "old")
                self.hook(build, "PreToolUse", "child-session", agent_id="child", tool_name="Read")
                self.hook(build, "Stop", "new")
                self.hook(build, "PreToolUse", "child-session", agent_id="child", tool_name="Edit")
                state = json.loads((self.state_dir(build) / "live/w1_p1.json").read_text())
                self.assertEqual(state["children"], {})

    def test_legacy_custom_ttl_and_incomplete_child(self):
        for build in self.builds():
            with self.subTest(build=build[-1]):
                self.hook(build, "Stop", "s")
                f = self.state_dir(build) / "live/w1_p1.json"
                saved = json.loads(f.read_text())
                saved["reported"] = {"ho_action": {"value": "editing", "ts": int(time.time()) - 180}}
                saved["children"] = {"no-clock": {"state": "running"}}
                f.write_text(json.dumps(saved))
                self.hook(build, "Stop", "s")
                actual = json.loads(f.read_text())
                with self.subTest("no evidence clock"):
                    self.assertEqual(actual["children"], {})
                with self.subTest("old publisher used a 600-second TTL"):
                    self.assertEqual(actual["reported"]["ho_action"]["value"], "?")

    def test_blank_pane_in_listing_preserves_cache(self):
        fake = self.tmp / "listing"
        fake.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"result":{"agents":[{"pane_id":" "}]}}\'\n')
        fake.chmod(0o700)
        for build in self.builds():
            with self.subTest(build=build[-1]):
                self.hook(build, "Stop", "root")
                state = self.state_dir(build)
                self.command([*build, "refresh"], HANDOFFS_STATE_DIR=str(state), HERDR_BIN_PATH=str(fake))
                self.assertTrue((state / "live/w1_p1.json").exists())

    def test_close_during_first_report(self):
        for build in self.builds():
            with self.subTest(build=build[-1]), socket.socket(socket.AF_UNIX) as srv:
                address = self.tmp / ("sock-" + str(self.builds().index(build)))
                srv.bind(str(address))
                srv.listen()
                srv.settimeout(4)
                state = self.state_dir(build)
                with subprocess.Popen([*build, "agent-hook"], stdin=subprocess.PIPE, env=self.env | {
                        "HANDOFFS_STATE_DIR": str(state), "HERDR_SOCKET_PATH": str(address)}) as proc:
                    proc.stdin.write(b'{"hook_event_name":"PreToolUse","session_id":"old","tool_name":"Read"}')
                    proc.stdin.close()
                    conn, _ = srv.accept()
                    with conn:
                        self.event(build, "pane_exited")
                    proc.wait(timeout=4)
                self.hook(build, "Stop", "old")
                self.assertFalse((state / "live/w1_p1.json").exists())

    def test_hook_deadline_includes_open_stdin(self):
        for build in self.builds():
            with self.subTest(build=build[-1]), subprocess.Popen([*build, "agent-hook"], stdin=subprocess.PIPE,
                                                                 env=self.env) as p:
                try:
                    self.assertEqual(p.wait(timeout=4), 0)
                finally:
                    if p.poll() is None:
                        p.kill()

    def test_directory_lock_obeys_hook_deadline(self):
        for build in self.builds():
            with self.subTest(build=build[-1]):
                d = self.state_dir(build) / "live"
                d.mkdir(parents=True)
                fd = os.open(d, os.O_DIRECTORY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    with subprocess.Popen([*build, "agent-hook"], stdin=subprocess.PIPE,
                                          env=self.env | {"HANDOFFS_STATE_DIR": str(d.parent)}) as p:
                        try:
                            p.communicate(b'{"hook_event_name":"Stop"}', timeout=4)
                            self.assertEqual(p.returncode, 0)
                        finally:
                            if p.poll() is None:
                                p.kill()
                finally:
                    os.close(fd)

    def test_interrupted_report_is_unconfirmed(self):
        for build in self.builds():
            with self.subTest(build=build[-1]), socket.socket(socket.AF_UNIX) as server:
                addr = self.tmp / ("pending-" + str(self.builds().index(build)))
                server.bind(str(addr))
                server.listen()
                server.settimeout(4)
                state = self.state_dir(build)
                env = self.env | {"HANDOFFS_STATE_DIR": str(state), "HERDR_SOCKET_PATH": str(addr)}
                with subprocess.Popen([*build, "agent-hook"], stdin=subprocess.PIPE, env=env) as p:
                    p.stdin.write(b'{"hook_event_name":"PreToolUse","tool_name":"Read"}')
                    p.stdin.close()
                    conn, _ = server.accept()
                    with conn:
                        self.assertTrue(conn.recv(4096))
                        p.kill()
                f = state / "live/w1_p1.json"
                self.assertEqual(json.loads(f.read_text())["reported"]["ho_action"]["value"], "?")

    def test_full_socket_backlog_recovers(self):
        from handoffs.herdr import Herdr
        addr = str(self.tmp / "backlog")
        with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as filler:
            server.bind(addr)
            server.listen(0)
            filler.connect(addr)
            accepted = threading.Timer(0.15, lambda: server.accept()[0].close())
            accepted.start()
            try:
                with Herdr(socket_path=addr)._connect(1):
                    pass
            finally:
                accepted.join()

    def test_unterminated_reply_is_unconfirmed(self):
        for build in self.builds():
            with self.subTest(build=build[-1]), socket.socket(socket.AF_UNIX) as server:
                addr = self.tmp / ("partial-" + str(self.builds().index(build)))
                server.bind(str(addr))
                server.listen()
                def respond():
                    conn, _ = server.accept()
                    with conn:
                        conn.recv(4096)
                        conn.sendall(b'{"result":{}}')
                peer = threading.Thread(target=respond)
                peer.start()
                state = self.state_dir(build)
                self.command([*build, "agent-hook"], {"hook_event_name": "PreToolUse", "tool_name": "Read"},
                             HERDR_SOCKET_PATH=str(addr), HANDOFFS_STATE_DIR=str(state))
                peer.join(3)
                self.assertEqual(json.loads((state / "live/w1_p1.json").read_text())["reported"]["ho_action"]["value"], "?")

    def test_report_deadline_includes_partial_reads(self):
        for build in self.builds():
            with self.subTest(build=build[-1]), socket.socket(socket.AF_UNIX) as srv:
                addr = self.tmp / ("slow-" + str(self.builds().index(build)))
                srv.bind(str(addr))
                srv.listen()
                def slow():
                    c, _ = srv.accept()
                    with c:
                        c.recv(4096)
                        try:
                            for _ in range(9):
                                c.sendall(b" ")
                                time.sleep(0.4)
                            c.sendall(b'{"result":{}}\n')
                        except OSError:
                            pass
                worker = threading.Thread(target=slow)
                worker.start()
                try:
                    start = time.monotonic()
                    self.command([*build, "agent-hook"], {"hook_event_name": "PreToolUse", "tool_name": "Read"},
                                 HANDOFFS_STATE_DIR=str(self.state_dir(build)), HERDR_SOCKET_PATH=str(addr))
                    self.assertLess(time.monotonic() - start, 3.4)
                finally:
                    worker.join(5)

    def test_foreign_launcher_beside_plugin_is_preserved(self):
        line = {"type": "command", "command": f"{fixtures.ROOT}/examples/handoffs-run statusline"}
        self.claude.write_text(json.dumps({"statusLine": line}))
        self.installer("--statusline")
        self.assertEqual(json.loads(self.claude.read_text())["statusLine"], line)

    def test_record_only_contains_current_commands_per_target(self):
        first = self.tmp / "one"
        (first / "bin").mkdir(parents=True)
        for file in ("bin/install-agent-hooks", "bin/handoffs-run", "herdr-plugin.toml"):
            shutil.copyfile(fixtures.ROOT / file, first / file)
        self.installer(tree=first)
        second = self.tmp / "two"
        first.rename(second)
        self.installer(tree=second)
        record = json.loads((self.state / "agent-hooks-install.json").read_text())
        for cfg in (self.claude, self.codex):
            self.assertEqual(record[str(cfg)]["commands"], [f"{second}/bin/handoffs-run agent-hook"])
        foreign = {"type": "command", "command": f"{first}/bin/handoffs-run statusline"}
        cfg = json.loads(self.claude.read_text())
        self.claude.write_text(json.dumps(cfg | {"statusLine": foreign}))
        self.installer("--uninstall", tree=second)
        self.assertEqual(json.loads(self.claude.read_text())["statusLine"], foreign)


class Rules(Case):
    def test_cleanup_respects_held_lock(self):
        lock = live.live_dir() / "w1_p1.lock"
        with lock.open("w") as f:
            os.utime(lock, (0, 0))
            fcntl.flock(f, fcntl.LOCK_EX)
            live.clean_markers()
            self.assertTrue(lock.exists())

    def test_high_plane_variation_selector(self):
        self.assertEqual(display.cut_cells("a\U000e0100b", 2), "a\U000e0100b")

    def test_notifications_cannot_change_herdr_agent_identity(self):
        fold = runpy.run_path(str(fixtures.ROOT / "bin/notify-report"))["fold"]
        def status(t, agent=None):
            row = {"_t": t, "pane": PANE, "src": "herdr", "event": "pane_agent_status_changed", "status": "blocked"}
            return row | ({"agent": agent} if agent else {})
        detect = {"_t": 1, "pane": PANE, "src": "herdr", "event": "pane_agent_detected", "agent": "codex"}
        note = {"_t": 2, "pane": PANE, "src": "native", "agent": "claude", "type": "permission_prompt"}
        rep = fold([status(0, "claude"), detect, note, status(3)], since=1)
        self.assertEqual(rep["matrix"]["codex"]["needs you"]["native"], 0)


    def test_unknown_kind_cannot_supply_native_credit(self):
        fold = runpy.run_path(str(fixtures.ROOT / "bin/notify-report"))["fold"]
        for kind, native in ((None, "claude"), ("codex", "")):
            with self.subTest(kind=kind):
                status = {"_t": 2, "src": "herdr", "pane": PANE, "event": "pane_agent_status_changed",
                          "status": "blocked", "agent": kind}
                note = {"_t": 3, "src": "native", "pane": PANE, "type": "permission_prompt", "agent": native}
                rep = fold([status, note], since=1)
                self.assertEqual(rep["matrix"][kind or "?"]["needs you"]["native"], 0)
                self.assertEqual(rep["unmatched"][0]["kind"], "claude")
