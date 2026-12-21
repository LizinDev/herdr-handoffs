"""The agent-facing interfaces, on both builds: `--help`, `start --json`, `watch --json`, `prompt --json`.

PythonJson runs bin/handoffs of this tree; NativeJson runs the native build (HANDOFFS_BIN, else
rust/target/release/handoffs; skipped without one); Parity runs each scenario on both and compares the output; Help
checks the native --help texts against the Python parser and rust/src/help.rs against tools/gen_help.py.

    HANDOFFS_BIN=/abs/path/handoffs python3 -I -B -m unittest discover -s tests -t . -p test_agent_json.py
"""
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

from tests.test_controls import A, ControlBase

ROOT = Path(__file__).resolve().parent.parent
BIN = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs").resolve()
PY = [sys.executable, "-I", "-B", str(ROOT / "bin" / "handoffs")]
NATIVE = [str(BIN)]
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?([+-]\d\d:\d\d|Z)")


class Scenarios(ControlBase):
    """Each sc_* method runs one scenario on self.CMD, asserts what both builds must do, and returns the outputs
    (normalized) for Parity."""
    CMD = PY

    def h(self, *args, stdin=None, event=None):
        env = dict(self.env)
        if event:
            env["HERDR_PLUGIN_EVENT_JSON"] = json.dumps(event)
        return subprocess.run([*self.CMD, *args], input=stdin, capture_output=True, text=True, env=env, timeout=60)

    def norm(self, text):
        return TS.sub("<ts>", text.replace(str(self.tmp), "<tmp>"))

    def one_json(self, p):
        """stdout is exactly one JSON object on one line."""
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 1, f"stdout: {p.stdout!r} stderr: {p.stderr!r}")
        return json.loads(self.norm(lines[0]))

    # ---- prompt --json ----------------------------------------------------------------------------------------------

    def blocked_start(self):
        self.fake(lambda st: st.update(start_result="blocked"))
        self.assertEqual(self.start().returncode, 2)

    def sc_prompt_sent_then_skipped(self):
        self.blocked_start()
        self.set_agent(agent_status="idle")
        first, second = self.h("prompt", A, "--json"), self.h("--json", "prompt", A)
        self.assertEqual((first.returncode, second.returncode), (0, 0), second.stderr)
        a, b = self.one_json(first), self.one_json(second)
        self.assertEqual(a, {"schema": 1, "ok": True, "result": {"attempt": A, "sent": True, "reason": None}})
        self.assertEqual(b["result"]["sent"], False)
        self.assertIn("already prompted", b["result"]["reason"])
        self.assertEqual(len(self.calls("agent", "prompt")), 1)
        return [a, b]

    def sc_prompt_refused(self):
        self.blocked_start()                       # the startup dialog is still open: refused, exit 1
        p = self.h("prompt", A, "--json")
        self.assertEqual(p.returncode, 1)
        d = self.one_json(p)
        self.assertEqual((d["ok"], d["error"]["code"]), (False, "action_failed"))
        self.assertIn("not ready", d["error"]["message"])
        q = self.h("prompt", "NOPE-20261107.a1", "--json")
        self.assertEqual(q.returncode, 1)
        e = self.one_json(q)
        self.assertEqual(e["error"], {"code": "action_failed", "message": "unknown attempt NOPE-20261107.a1"})
        self.assertEqual(self.calls("agent", "prompt"), [])
        return [d, e]

    # ---- start --json -----------------------------------------------------------------------------------------------

    def sc_start_prompted(self):
        p = self.h("start", "--brief", str(self.brief), "--kind", "claude", "--cwd", "/w", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.one_json(p)
        r = d["result"]
        self.assertEqual((d["schema"], d["ok"]), (1, True))
        self.assertEqual(list(r), ["dry_run", "attempt", "name", "tab", "pane", "prompted", "note", "watch"])
        self.assertEqual((r["attempt"], r["prompted"], r["note"], r["dry_run"]), (A, True, None, False))
        self.assertEqual(r["watch"], f"handoffs watch {A}")
        self.assertEqual(len(self.calls("agent", "prompt")), 1)
        return [d]

    def sc_start_not_prompted(self):
        self.fake(lambda st: st.update(start_result="blocked"))
        p = self.h("--json", "start", "--brief", str(self.brief), "--kind", "claude", "--cwd", "/w")
        self.assertEqual(p.returncode, 2, p.stderr)
        r = self.one_json(p)["result"]
        self.assertEqual(r["prompted"], False)
        self.assertIn(f"handoffs prompt {A}", r["note"])
        return [r]

    def sc_start_dry_run_and_errors(self):
        p = self.h("start", "--brief", str(self.brief), "--kind", "codex", "--cwd", "/w", "--dry-run", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.one_json(p)
        self.assertEqual(d["result"]["dry_run"], True)
        self.assertEqual(d["result"]["plan"]["attempt"], A)
        self.assertEqual(self.calls("tab", "create"), [])
        q = self.h("start", "--brief", str(self.tmp / "missing.md"), "--json")
        self.assertEqual(q.returncode, 1)
        e = self.one_json(q)
        self.assertEqual((e["ok"], e["error"]["code"]), (False, "action_failed"))
        self.assertTrue(e["error"]["message"].startswith("<tmp>/missing.md: No such file or directory"), e)
        e["error"]["message"] = "<tmp>/missing.md: No such file or directory"    # the OS wording differs
        return [d, e]

    # ---- watch --json -----------------------------------------------------------------------------------------------

    def sc_watch_completed(self):
        self.complete()
        p = self.h("watch", A, "--json", "--timeout", "10")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.one_json(p)
        self.assertEqual(d["result"], {"attempt": A, "name": d["result"]["name"], "outcome": "completed",
                                       "phase": "completed", "ack_state": None, "detail": d["result"]["detail"],
                                       "timed_out": False})
        self.assertRegex(p.stderr, rf"COMPLETED \S+ {A} ")
        return [d]

    def sc_watch_actionable(self):
        self.blocked_start()
        p = self.h("watch", A, "--json", "--exit-on", "actionable", "--blocked", "print", "--timeout", "10")
        self.assertEqual(p.returncode, 2, p.stderr)
        d = self.one_json(p)
        self.assertEqual((d["result"]["outcome"], d["result"]["phase"]), ("actionable", "startup_blocked"))
        self.assertIn("STARTUP_BLOCKED", p.stderr)
        return [d]

    def sc_watch_timeout(self):
        self.assertEqual(self.start().returncode, 0)
        p = self.h("watch", A, "--json", "--timeout", "1")
        self.assertEqual(p.returncode, 3, p.stderr)
        d = self.one_json(p)
        self.assertEqual((d["result"]["outcome"], d["result"]["timed_out"]), ("timeout", True))
        self.assertIn("TIMEOUT", p.stderr)
        return [d]

    def sc_watch_not_found(self):
        p = self.h("--json", "watch", "NOPE-20261107.a1")
        self.assertEqual(p.returncode, 1)
        d = self.one_json(p)
        self.assertEqual((d["ok"], d["error"]["code"]), (False, "not_found"))
        self.assertIn("ERROR no hand-off", p.stderr)
        q = self.h("watch", "NOPE-20261107.a1")                  # without --json: unchanged, on stdout
        self.assertEqual(q.returncode, 1)
        self.assertTrue(q.stdout.startswith("ERROR no hand-off 'NOPE-20261107.a1'"), q.stdout)
        return [d]

    def sc_watch_gone(self):
        self.assertEqual(self.start().returncode, 0)
        self.fake(lambda st: st["agents"].pop("w1:p5"))
        self.hook(kind="pane_closed")
        p = self.h("watch", A, "--json", "--timeout", "10")
        self.assertEqual(p.returncode, 1, p.stderr)
        d = self.one_json(p)
        self.assertEqual((d["ok"], d["result"]["outcome"], d["result"]["phase"]), (True, "gone", "gone"))
        self.assertIn("GONE", p.stderr)
        return [d]

    def sc_watch_closed(self):
        self.complete()
        self.assertEqual(self.h("close", "--yes").returncode, 0)
        p = self.h("watch", A, "--json", "--timeout", "10")
        self.assertEqual(p.returncode, 1, p.stderr)
        d = self.one_json(p)
        self.assertEqual((d["ok"], d["result"]["outcome"], d["result"]["phase"]), (True, "closed", "closed"))
        return [d]

    # ---- an unusable state directory or ledger: an error object, never a traceback or a false not_found -----------

    def sc_unusable_ledger(self):
        out = []
        blocker = self.tmp / "a-file"
        blocker.write_text("")
        led_dir = self.tmp / "led-dir"
        (led_dir / "handoffs-ledger.v1.jsonl").mkdir(parents=True)
        for state, args in ((self.tmp / "a-file" / "state", ["watch", A, "--json"]),   # under a regular file
                            (blocker, ["prompt", A, "--json"]),                       # the directory is a file
                            (led_dir, ["--json", "watch", A]),                        # the ledger is a directory
                            (led_dir, ["start", "--brief", str(self.brief), "--json"])):
            self.env["HANDOFFS_STATE_DIR"] = str(state)
            p = self.h(*args)
            self.assertEqual(p.returncode, 1, (args, p.stderr))
            self.assertNotIn("Traceback", p.stderr)
            d = self.one_json(p)
            self.assertEqual((d["ok"], d["error"]["code"]), (False, "ledger_failed"), d)
            self.assertRegex(d["error"]["message"], r"^cannot (use the state directory|read the ledger) <tmp>/")
            out.append(d)
        self.assertEqual(self.fake()["calls"], [], "Herdr was called with an unusable ledger")
        return out

    @unittest.skipUnless(os.path.exists("/proc/self/mem"), "needs /proc/self/mem")
    def sc_ledger_read_error(self):
        # the ledger opens but reading it fails (EIO from /proc/self/mem): ledger_failed, never a false not_found.
        # Only read-only commands here: nothing may ever append to that path.
        state = self.tmp / "eio"
        state.mkdir(mode=0o700)
        (state / "handoffs-ledger.v1.jsonl").symlink_to("/proc/self/mem")
        self.env["HANDOFFS_STATE_DIR"] = str(state)
        out = []
        for args in (["watch", A, "--json", "--timeout", "1"], ["prompt", A, "--json"]):
            p = self.h(*args)
            self.assertEqual(p.returncode, 1, (args, p.stderr))
            d = self.one_json(p)
            self.assertEqual(d["error"], {"code": "ledger_failed", "message":
                             "cannot read the ledger <tmp>/eio/handoffs-ledger.v1.jsonl: Input/output error"}, args)
            out.append(d)
        for args in (["close"], ["adopt", "some-agent", "--attempt", A]):
            p = self.h(*args)
            self.assertEqual((p.returncode, p.stdout), (1, ""), args)
            self.assertIn("cannot read the ledger", p.stderr, args)
            out.append(self.norm(p.stderr))
        self.assertEqual(self.fake()["calls"], [], "Herdr was called after a failed ledger read")
        return out

    # ---- start popup ------------------------------------------------------------------------------------------------

    def sc_start_popup_reads_briefs_dir(self):
        d = self.tmp / "my-briefs" / "2026-12-14-x"
        d.mkdir(parents=True)
        (d / "BRIEF.md").write_text(f"Attempt ID: {A}\n")
        self.config(briefs_dir=str(self.tmp / "my-briefs"))
        p = self.h("start-popup", stdin="\n\n\n\n\n\n")      # lists, then gives up: nothing is started
        self.assertIn(f"1. {d / 'BRIEF.md'}", p.stdout)
        self.assertEqual(self.calls("tab", "create"), [])
        return [self.norm(p.stdout.split("\n")[0])]

    # ---- --help and usage errors --------------------------------------------------------------------------------

    def sc_help_and_usage_errors(self):
        for args in (["--help"], ["-h"], ["start", "--help"], ["watch", "-h"], ["prompt", "--help"],
                     ["start", "--brief", "x", "--help"], ["--json", "--help"], ["watch", "--bogus", "--help"],
                     ["start", "--brief", "x", "--bogus", "--help"], ["start", "--he"], ["watch", "--help", "--h"],
                     ["watch", A, "--help", "--h"], ["--", "watch", "--help"], ["watch", A, "-hx=1"]):
            p = self.h(*args)
            self.assertEqual(p.returncode, 0, (args, p.stderr))
            self.assertTrue(p.stdout.startswith("usage: handoffs"), (args, p.stdout))
        self.assertIn("--json", self.h("watch", "--help").stdout)
        self.assertIn("exit codes", self.h("--help").stdout)
        self.assertFalse((self.tmp / "state").exists(), "--help created the state directory")
        self.assertEqual(self.fake()["calls"], [], "--help called Herdr")
        for args in (["watch"], ["bogus", "--help"], ["prompt", A, "--yes"], ["watch", A, "--exit-on", "never"],
                     ["start", "--brief", "--help"], ["watch", A, "--h"], ["start", "--", "--json"],
                     ["--help=1"], ["-h=1"], ["watch", "--help=1"], ["watch", A, "-h-x"], ["--", "--help"],
                     ["--", "--json"], ["--", "--", "status"], ["watch", A, "--h", "--help"]):
            p = self.h(*args)
            self.assertEqual(p.returncode, 2, args)
            self.assertEqual(p.stdout, "", args)
            self.assertIn("error:", p.stderr, args)
        # with --json (before or after the command, never after `--`): also one error object on stdout
        out = []
        for args in (["watch", "--json"], ["watch", A, "--json", "--bogus"], ["--json", "watch", A, "--exit-on", "x"],
                     ["--json", "bogus"], ["close", "--json"], ["watch", A, "--timeout", "x", "--json"],
                     ["start", "--brief", str(self.brief), "--prompt", "--help", "--json"],
                     ["start", "--json", "--brief", str(self.brief), "--prompt", "-x"],
                     ["adopt", "--json"], ["watch", A, "--help=bad", "--json"],
                     ["watch", A, "--timeout", "-1abc", "--json"]):
            p = self.h(*args)
            self.assertEqual(p.returncode, 2, args)
            d = self.one_json(p)
            self.assertEqual((d["ok"], d["error"]["code"]), (False, "usage_error"), args)
            self.assertIn(f"error: {d['error']['message']}", self.norm(p.stderr), args)
            out.append(d)
        self.assertFalse((self.tmp / "state").exists(), "a usage error created the state directory")
        self.assertEqual(self.fake()["calls"], [], "a usage error called Herdr")
        return out

    def sc_option_never_takes_an_option_as_its_value(self):
        # `--prompt --help` is a missing value (exit 2, nothing started), not a prompt; `--prompt=--help` is one
        p = self.h("start", "--brief", str(self.brief), "--kind", "claude", "--cwd", "/w", "--prompt", "--help")
        self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
        self.assertIn("argument --prompt: expected one argument", p.stderr)
        self.assertEqual(self.fake()["calls"], [])
        self.assertFalse((self.tmp / "state").exists())
        q = self.h("start", "--brief", str(self.brief), "--kind", "claude", "--cwd", "/w", "--prompt=--help",
                   "--dry-run", "--json")
        self.assertEqual(q.returncode, 0, q.stderr)
        d = self.one_json(q)
        self.assertEqual(d["result"]["plan"]["prompt"], "--help")
        self.assertEqual(self.calls("tab", "create"), [])
        prompts = [d["result"]["plan"]["prompt"]]
        # argparse's negative-number rule (`-\.?\d` at the start): these are values, not options
        for v in ("-5", "-1e3", "-1.", "-.5", "-1.x"):
            r = self.h("start", "--brief", str(self.brief), "--cwd", "/w", "--prompt", v, "--dry-run", "--json")
            self.assertEqual(self.one_json(r)["result"]["plan"]["prompt"], v)
            prompts.append(v)
        for v in ("-1e3", "-1."):
            w = self.h("watch", A, "--timeout", v, "--json")
            self.assertEqual((w.returncode, self.one_json(w)["error"]["code"]), (2, "usage_error"), (v, w.stderr))
        return prompts


SCENARIOS = sorted(n for n in dir(Scenarios) if n.startswith("sc_"))


def _tests(cls):
    def make(name):
        def test(self):
            getattr(self, name)()
        return test

    for n in SCENARIOS:
        setattr(cls, "test_" + n[3:], make(n))
    return cls


@_tests
class PythonJson(Scenarios):
    CMD = PY


@_tests
@unittest.skipUnless(BIN.is_file(), f"no native build at {BIN}")
class NativeJson(Scenarios):
    CMD = NATIVE


@unittest.skipUnless(BIN.is_file(), f"no native build at {BIN}")
class Parity(Scenarios):
    """The same scenario on both builds gives the same JSON (times and temp paths normalized)."""

    def both(self, name):
        out = {}
        for label, cmd in (("python", PY), ("native", NATIVE)):
            self.setUp()
            try:
                self.CMD = cmd
                out[label] = getattr(self, name)()
            finally:
                self.tearDown()
        self.assertEqual(out["python"], out["native"], name)

    def test_parity(self):
        self.tearDown()   # each run below gets its own temp dir
        for n in SCENARIOS:
            with self.subTest(n):
                self.both(n)


class Help(unittest.TestCase):
    def test_generator_help_writes_nothing(self):
        import importlib.util
        from unittest import mock
        for name in ("gen_help", "gen_widths"):
            with self.subTest(name):
                spec = importlib.util.spec_from_file_location(f"_{name}", ROOT / "tools" / f"{name}.py")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                with mock.patch.object(Path, "write_text") as write, mock.patch("sys.stdout"), \
                        self.assertRaises(SystemExit) as done:
                    mod.main(["--help"])
                self.assertEqual(done.exception.code, 0)
                write.assert_not_called()

    def test_help_rs_is_generated_from_the_parser(self):
        sys.path.insert(0, str(ROOT / "tools"))
        try:
            import gen_help
        finally:
            sys.path.remove(str(ROOT / "tools"))
        self.assertEqual((ROOT / "rust" / "src" / "help.rs").read_text(), gen_help.render(),
                         "rust/src/help.rs is stale: run python3 tools/gen_help.py")

    @unittest.skipUnless(BIN.is_file(), f"no native build at {BIN}")
    def test_native_help_matches_the_python_parser(self):
        from handoffs import cli
        names = list(next(a for a in cli.parser()._actions if isinstance(a, __import__("argparse")._SubParsersAction))
                     .choices)
        for args, want in [(["--help"], cli.help_text())] + [([n, "--help"], cli.help_text(n)) for n in names]:
            with self.subTest(args):
                p = subprocess.run([*NATIVE, *args], capture_output=True, text=True, timeout=30,
                                   env={"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent"})
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, want, ""))


if __name__ == "__main__":
    unittest.main()
