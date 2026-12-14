"""Behavioral checks for the a2 review. All command paths, sockets and state are synthetic."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILDS = ([sys.executable, "-I", "-B", str(ROOT / "bin/handoffs")],
          [os.environ.get("HANDOFFS_BIN") or str(ROOT / "rust/target/release/handoffs")])
PANE = "w1:p1"


class Rereview(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.config = self.tmp / "cfg"
        self.config.mkdir()
        (self.config / "config.json").write_text(json.dumps({"agent_tree": True, "agent_action": True}))
        self.state = self.tmp / "state"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        self.env.update(HANDOFFS_STATE_DIR=str(self.state), HANDOFFS_CONFIG_DIR=str(self.config),
                        HERDR_BIN_PATH=str(self.tmp / "absent-cli"), HERDR_SOCKET_PATH=str(self.tmp / "absent.sock"),
                        HERDR_ENV="1", HERDR_PANE_ID=PANE, HERDR_TAB_ID="w1:t1")
        self.claude = self.tmp / "claude.json"
        self.codex = self.tmp / "codex.json"

    def builds(self):
        if not Path(BUILDS[1][0]).is_file():
            self.skipTest("build the release binary for adapter comparisons")
        return BUILDS

    def command(self, argv, payload=None, **overrides):
        p = subprocess.run(argv, capture_output=True, text=True, input=json.dumps(payload), timeout=10,
                           env=self.env | overrides)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def installer(self, *args, tree=ROOT):
        return self.command([sys.executable, "-I", "-B", str(tree / "bin/install-agent-hooks"), "--claude",
                             str(self.claude), "--codex", str(self.codex), *args])

    def test_repeat_install_preserves_preexisting_empty_array(self):
        original = {"hooks": {"Stop": []}}
        self.claude.write_text(json.dumps(original))
        self.installer()
        self.installer("--statusline")
        self.installer("--uninstall")
        self.assertEqual(json.loads(self.claude.read_text()), original)

    def test_relocating_plugin_does_not_leave_an_inactive_duplicate(self):
        first = self.tmp / "first"
        (first / "bin").mkdir(parents=True)
        for file in ("bin/install-agent-hooks", "bin/handoffs-run", "herdr-plugin.toml"):
            shutil.copyfile(ROOT / file, first / file)
        self.installer("--statusline", tree=first)
        relocated = self.tmp / "second"
        first.rename(relocated)
        self.installer("--statusline", tree=relocated)
        cfg = json.loads(self.claude.read_text())
        self.assertEqual(len(cfg["hooks"]["Stop"]), 1)
        self.assertIn(str(relocated), cfg["statusLine"]["command"])

    def test_symlinked_settings_keep_link_and_original_container(self):
        actual = self.tmp / "dotfiles.json"
        original = {"hooks": {"Stop": []}}
        actual.write_text(json.dumps(original))
        self.claude.symlink_to(actual)
        self.installer()
        self.installer("--uninstall")
        self.assertTrue(self.claude.is_symlink())
        self.assertEqual(json.loads(self.claude.read_text()), original)

    def state_dir(self, build):
        return self.tmp / ("state-" + ("native" if build == BUILDS[1] else "python"))

    def hook(self, build, name, session, **kw):
        return self.command([*build, "agent-hook"], dict(hook_event_name=name, session_id=session, **kw),
                            HANDOFFS_STATE_DIR=str(self.state_dir(build)))

    def test_resuming_a_root_allows_its_current_children(self):
        for build in self.builds():
            with self.subTest(build=build[-1]):
                for session in ("a", "b", "a"):
                    self.hook(build, "Stop", session)
                self.hook(build, "SubagentStart", "a", agent_id="current")
                saved = json.loads((self.state_dir(build) / "live/w1_p1.json").read_text())
                self.assertIn("current", saved["children"])

    def test_new_agent_in_a_previously_closed_pane_can_publish(self):
        for build in self.builds():
            with self.subTest(build=build[-1]):
                self.hook(build, "PreToolUse", "first", tool_name="Read")
                state = self.state_dir(build)
                for event in ("pane_exited", "pane_agent_detected"):
                    self.command([*build, "hook"], HANDOFFS_STATE_DIR=str(state),
                                 HERDR_PLUGIN_EVENT_JSON=json.dumps({"event": event, "data": {"pane_id": PANE}}))
                self.hook(build, "PreToolUse", "second", tool_name="Edit")
                file = state / "live/w1_p1.json"
                self.assertTrue(file.exists(), "replacement agent was dropped")
                self.assertEqual(json.loads(file.read_text())["session"], "second")

    def test_prune_requires_a_pane_identity_in_every_row(self):
        fake = self.tmp / "listing"
        fake.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"result":{"agents":[{}]}}\'\n')
        fake.chmod(0o700)
        for build in self.builds():
            with self.subTest(build=build[-1]):
                self.hook(build, "Stop", "root")
                state = self.state_dir(build)
                self.command([*build, "refresh"], HANDOFFS_STATE_DIR=str(state), HERDR_BIN_PATH=str(fake))
                self.assertTrue((state / "live/w1_p1.json").exists())

    def test_legacy_report_is_cleared_after_shortening_ttl_on_upgrade(self):
        now = int(time.time())
        (self.config / "config.json").write_text(json.dumps({"agent_action": True, "action_ttl_s": 10}))
        for build in self.builds():
            with self.subTest(build=build[-1]):
                folder = self.state_dir(build) / "live"
                folder.mkdir(parents=True)
                state_file = folder / "w1_p1.json"
                # The previous release published at now - 20 with its old 120-second TTL.
                state_file.write_text(json.dumps({"v": 1, "session": "s", "seq": 1, "children": {},
                    "action": None, "reported": {"ho_action": {"value": "editing", "ts": now - 20}}}))
                self.hook(build, "Stop", "s")
                # The socket is absent: attempting to clear must record uncertain delivery.
                self.assertEqual(json.loads(state_file.read_text())["reported"]["ho_action"]["value"], "?")

    def test_disabled_tracking_does_not_accumulate_pane_files(self):
        self.config.joinpath("config.json").write_text("{}")
        for build in self.builds():
            with self.subTest(build=build[-1]):
                state = self.state_dir(build)
                self.command([*build, "hook"], HANDOFFS_STATE_DIR=str(state),
                             HERDR_PLUGIN_EVENT_JSON=json.dumps({"event": "pane_closed", "data": {"pane_id": PANE}}))
                self.command([*build, "refresh"], HANDOFFS_STATE_DIR=str(state))
                self.assertEqual(list((state / "live").glob("*")), [])

    def test_since_does_not_assign_a_claude_alert_to_codex(self):
        def status(t, agent, value):
            return {"t": t, "pane": PANE, "src": "herdr", "event": "pane_agent_status_changed",
                    "agent": agent, "status": value}

        def at(s):
            return f"2026-11-18T00:00:{s:02d}+00:00"

        records = [status(at(8), "claude", "blocked"),
                   {"t": at(11), "pane": PANE, "src": "native", "agent": "claude", "type": "permission_prompt"},
                   status(at(13), "codex", "working"), status(at(20), "codex", "blocked")]
        audit = self.tmp / "audit.jsonl"
        audit.write_text("\n".join(map(json.dumps, records)))
        cmd = [sys.executable, "-I", "-B", str(ROOT / "bin/notify-report"), "--file", str(audit), "--json"]
        for flags in ([], ["--since", at(10)]):
            with self.subTest(flags=flags):
                rep = json.loads(self.command([*cmd, *flags]))
                self.assertEqual(rep["matrix"]["codex"]["needs you"]["native"], 0)
