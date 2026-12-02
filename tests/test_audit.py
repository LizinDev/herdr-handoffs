"""PLG-7: the notification audit (config notify_audit) written by both builds, and bin/notify-report's matrix."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.base import Case

ROOT = Path(__file__).resolve().parent.parent
NATIVE = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")
BUILDS = [[sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")]] + ([[str(NATIVE)]] if NATIVE.exists() else [])


class Audit(Case):
    def run_build(self, argv, cmd, cfg, stdin="", **env):
        st, cf = self.tmp / f"s-{BUILDS.index(argv)}", self.tmp / "cfg"
        cf.mkdir(exist_ok=True)
        (cf / "config.json").write_text(json.dumps(cfg))
        e = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        e.update(HANDOFFS_STATE_DIR=str(st), HANDOFFS_CONFIG_DIR=str(cf), HERDR_BIN_PATH="/nonexistent/herdr", **env)
        p = subprocess.run([*argv, cmd], input=stdin, capture_output=True, text=True, env=e, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        f = st / "notify-audit.jsonl"
        lines = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
        if f.exists():
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        return [{k: v for k, v in r.items() if k != "t"} for r in lines]

    def test_both_builds_record_the_same(self):
        ev = json.dumps({"event": "pane_agent_status_changed", "data": {"pane_id": "w1:p3", "workspace_id": "w1",
                                                                         "agent_status": "blocked", "agent": "codex",
                                                                         "state_change_seq": 7}})
        note = json.dumps({"hook_event_name": "Notification", "session_id": "s", "message": "secret CNJ text",
                           "notification_type": "permission_prompt",
                           "transcript_path": "/home/x/.claude/projects/-w/s.jsonl"})
        outs = []
        for argv in BUILDS:
            with self.subTest(argv[-1]):
                self.assertEqual(self.run_build(argv, "hook", {}, HERDR_PLUGIN_EVENT_JSON=ev), [], "off by default")
                self.run_build(argv, "hook", {"notify_audit": True}, HERDR_PLUGIN_EVENT_JSON=ev)
                got = self.run_build(argv, "agent-hook", {"notify_audit": True}, note, HERDR_ENV="1",
                                      HERDR_PANE_ID="w1:p1", HERDR_SOCKET_PATH="/nonexistent.sock")
                self.assertEqual(got, [
                    {"src": "herdr", "event": "pane_agent_status_changed", "pane": "w1:p3", "status": "blocked",
                     "agent": "codex", "seq": 7},
                    {"src": "native", "pane": "w1:p1", "agent": "claude", "type": "permission_prompt"}])
                self.assertNotIn("secret", json.dumps(got))
                outs.append(got)
        self.assertEqual(len({json.dumps(o) for o in outs}), 1)


def rec(t, **kw):
    return json.dumps({"t": f"2026-11-18T10:{t // 60:02d}:{t % 60:02d}.000-03:00", **kw})


class Report(Case):
    def report(self, lines, *args):
        f = self.tmp / "audit.jsonl"
        f.write_text("\n".join(lines + ["not json"]) + "\n")
        p = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "notify-report"), "--file", str(f), *args],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_matrix(self):
        H = dict(src="herdr", event="pane_agent_status_changed")
        lines = [
            rec(0, **H, pane="p1", status="working", agent="claude"),
            rec(10, **H, pane="p1", status="blocked", agent="claude"),
            rec(11, src="native", pane="p1", agent="claude", type="permission_prompt"),      # duplicate of Herdr
            rec(20, **H, pane="p1", status="working", agent="claude"),
            rec(60, **H, pane="p1", status="idle", agent="claude"),
            rec(61, src="native", pane="p1", agent="claude", type="idle_prompt"),
            rec(0, **H, pane="p2", status="working", agent="codex"),
            rec(30, **H, pane="p2", status="done", agent="codex"),
            rec(55, src="plugin", pane="p2", attempt="X.a1", phase="completed"),              # hand-off completed
            rec(40, **H, pane="p2", status="done", agent="codex"),                            # no change: ignored
            rec(70, src="herdr", event="pane_exited", pane="p2"),
            rec(90, src="native", pane="p9", agent="claude", type="auth_success"),           # Herdr saw nothing
        ]
        rep = json.loads(self.report(lines, "--json"))
        self.assertEqual(rep["matrix"], {
            "claude": {"needs you": {"herdr": 1, "plugin": 0, "native": 1, "both": 0, "herdr only": 0, "repeats": 0},
                       "turn done": {"herdr": 1, "plugin": 0, "native": 1, "both": 0, "herdr only": 0, "repeats": 0}},
            "codex": {"exit": {"herdr": 1, "plugin": 0, "native": 0, "both": 0, "herdr only": 1, "repeats": 0},
                      "turn done": {"herdr": 1, "plugin": 1, "native": 0, "both": 0, "herdr only": 0, "repeats": 0}}})
        self.assertEqual(rep["alerts"], {"1": 1, "2": 3})
        self.assertEqual([(u["src"], u["what"]) for u in rep["unmatched"]], [("native", "auth_success")])
        text = self.report(lines)
        self.assertIn("claude   needs you      1       0       1     0          0       0", text)
        self.assertIn("Codex has no notification hook", text)
        since = json.loads(self.report(lines, "--json", "--since", "2026-11-18T10:00:50-03:00"))
        self.assertEqual(since["records"], 5)


if __name__ == "__main__":
    unittest.main()
