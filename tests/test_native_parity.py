"""Differential tests: the native build (rust/) against this Python package on the pure parts, through the hidden
`handoffs debug ...` commands. Outputs must be equal as JSON text (key order included), so the native plugin can share
the ledger, the sidebar tokens and the status JSON with the Python one.

    cargo build --release --manifest-path rust/Cargo.toml
    python3 -I -B -m unittest discover -s tests -t . -p test_native_parity.py

HANDOFFS_BIN picks another binary; without one (and no rust/target/release/handoffs) the tests are skipped. The
black-box behaviour (hook, observer, start/close/prompt) is test_controls.py with HANDOFFS_BIN set."""
import datetime as dt
import itertools
import json
import os
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.base import Case
from tests.fakes import agy_transcript, claude_transcript, codex_rollout
from handoffs import actions, assess, board, brief, display, live, transcripts
from handoffs.herdr import Lookup
from handoffs.ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent
BIN = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")
FIX = Path(__file__).resolve().parent / "fixtures"
A = "X-20261107.a1"


def norm(obj):
    return json.dumps(json.loads(json.dumps(obj, default=str)))


@unittest.skipUnless(BIN.is_file(), f"no native build at {BIN}")
class Parity(Case):
    def native(self, *args, stdin=None):
        p = subprocess.run([str(BIN), "debug", *map(str, args)], input=None if stdin is None else json.dumps(stdin),
                           capture_output=True, text=True, timeout=30, env=dict(os.environ))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def same(self, py, rs, what=""):
        self.assertEqual(norm(py), json.dumps(rs), what)

    # ---- transcripts --------------------------------------------------------------------------------------------

    def test_claude_transcripts(self):
        files = sorted((FIX / "claude").glob("*.jsonl"))
        root = self.tmp / "claude"
        files.append(claude_transcript(root, "/w", "s1", [
            ("2026-11-07T10:00:05.250Z", "ACK X\nfirst", {"output_tokens": 5, "input_tokens": 3}, "m1"),
            ("2026-11-07T10:00:06.000Z", "more of it", {"output_tokens": 9}, "m1"),
            ("2026-11-07T10:01:30.5-03:00", None, {"output_tokens": 2, "cache_read_input_tokens": 100}, "m2"),
            ("2026-11-07T13:02:00Z", "last é ✓", {"output_tokens": 1}, "m3")],
            sub=[{"type": "assistant", "timestamp": "2026-11-07T10:00:07Z",
                  "message": {"id": "s1", "model": "sub", "usage": {"output_tokens": 4}}}]))
        for f in files:
            with self.subTest(f.name):
                self.same(transcripts.claude(f), self.native("transcript", "claude", f))

    def test_codex_transcripts(self):
        root = self.tmp / "codex"
        cases = [codex_rollout(root, "s1", "/w", "2026-11-07T10:00:00.000Z", reply="ACK X\n- done"),
                 codex_rollout(root, "s2", "/w", "2026-11-07T11:00:00.000Z", limit_error=True, used=(100.0, 69.0)),
                 codex_rollout(root, "s3", "/w", "2026-11-07T12:00:00.000Z", prompt="p", used=(5.5, 100))]
        for f in cases:
            with self.subTest(f.name):
                self.same(transcripts.codex(f), self.native("transcript", "codex", f))
                info = transcripts.codex(f)
                for now in (0, 1794040287, 1794040289, 1794106545):
                    self.same(transcripts.limit_hit(info, now), self.native("limit-hit", stdin={"info": info, "now": now}))

    def test_agy_transcripts(self):
        root = self.tmp / "agy"
        cases = [
            agy_transcript(root, "a1", [
                ("2026-12-13T10:00:05Z", None, 9596, 0, 289, "gemini-4-neon-xhigh"),
                ("2026-12-13T10:01:30Z", "ACK X\n- done é ✓", 2867, 306508, 1200, "gemini-4-neon-xhigh"),
            ], prompt="ACK X", prompt_t="2026-12-13T10:00:01Z"),
            agy_transcript(root, "a2", [], prompt="ACK X", prompt_t="2026-12-13T11:00:00Z"),
        ]
        for f in cases:
            with self.subTest(f.parent.parent.parent.name):
                self.same(transcripts.agy(f), self.native("transcript", "agy", f))

    # ---- brief, names --------------------------------------------------------------------------------------------

    def test_briefs(self):
        texts = [
            f"Attempt ID: {A}\n\nDo it.\n",
            f"# Brief\nattempt: `{A}`\nOutput:\n- `~/handoffs/2026-11-07-x/REPORT.md`\n",
            "No id here, but HARNESS-REVIEW-20261107-b.a14 is loose.\n\n## Output\n`REPORT-a14.md` here\n",
            f"Attempt ID: {A}\nsee /tmp/x/OLD-REPORT.md\nOutput\n- /abs/path/REPORT-final.md\n",
            "nothing at all\r\nOutput:\r\n",
            f"Attempt ID:{A}\n`/a b/REPORT.md` and 'quoted/REPORT.md'\n",
        ]
        for i, t in enumerate(texts):
            p = self.tmp / f"b{i}" / "BRIEF.md"
            p.parent.mkdir()
            p.write_text(t)
            with self.subTest(i):
                info = brief.load(p)
                info["prompt"] = brief.one_line_prompt(info)
                self.same(info, self.native("brief", p))

    def test_default_names(self):
        for att in (A, "HARNESS-REVIEW-20261107.a14", "PHASE0-20261107.a2", "x.a1", "ÉÉ-20261107-q.a3", "abc",
                    "A" * 60 + "-20261107.a99", "-1-2-20261107.b2", "CTL-20261107.a1"):
            for kind in ("codex", "claude", "agy"):
                with self.subTest(att):
                    self.assertEqual(actions.default_name(kind, att), self.native("name", kind, att))

    # ---- the decision ---------------------------------------------------------------------------------------------

    def test_evaluate_randomized(self):
        rnd = random.Random(20261107)
        now = dt.datetime(2026, 11, 7, 15, 0, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=-3)))
        t = lambda **kw: (now - dt.timedelta(**kw)).isoformat(timespec="milliseconds")
        epoch = now.timestamp()
        cfg = {"settle_s": 20, "stable_s": 3, "report_grace_s": 120}
        for n in range(700):
            entry = {"attempt": A, "pane": "w1:p5", "name": rnd.choice(["codex-x", None]),
                     "phase": rnd.choice(["created", "startup_blocked", "working", "needs_user", "limited", "no_ack",
                                          "no_report", "completed", "gone", "working", "working"]),
                     "closed": rnd.random() < 0.05, "ack": f"ACK {A}",
                     "prompted_at": rnd.choice([None, t(minutes=10), t(minutes=1), t(minutes=10)]),
                     "idle_since": rnd.choice([None, t(seconds=5), t(seconds=25), t(seconds=200)]),
                     "ack_state": rnd.choice([None, None, "absent", "unknown"]),
                     "report": rnd.choice([None, "/r/REPORT.md"])}
            kind = rnd.choice(["none", "unknown", "gone", "live", "live", "live", "live"])
            live = None if kind == "none" else Lookup(kind, error="boom" if kind != "live" else None, agent={
                "pane_id": rnd.choice(["w1:p5", "w1:p5", "w1:p6"]), "name": rnd.choice(["codex-x", "codex-x", "other", None]),
                "agent": rnd.choice(["codex", "claude"]), "state_change_seq": 3,
                "agent_status": rnd.choice(["blocked", "working", "idle", "done", "done", "idle", "weird"])}
                if kind == "live" else None)
            tr = None
            if rnd.random() < 0.8:
                tr = {"file": "/t.jsonl", "agent": "codex",
                      "last_reply": rnd.choice([None, {"text": f"ACK {A}\n- done", "t": t(minutes=2)},
                                                {"text": f"  \nACK {A}", "t": t(minutes=20)},
                                                {"text": "hello\nworld", "t": t(seconds=30)}, {"text": "", "t": None}]),
                      "error": rnd.choice([None, None, {"kind": "usage_limit_exceeded", "message": "m", "t": t(seconds=30)},
                                           {"kind": "usage_limit_exceeded", "t": t(minutes=30)}]),
                      "limit": rnd.choice([None, {"5h": {"used_percent": 100.0, "resets_at": epoch + 3600},
                                                  "7d": {"used_percent": 50, "resets_at": epoch + 99999}},
                                           {"5h": {"used_percent": 20.0, "resets_at": None}}])}
            facts = {"transcript": tr,
                     "transcript_mtime": rnd.choice([None, now - dt.timedelta(seconds=1), now - dt.timedelta(minutes=1)]),
                     "report": rnd.choice([("none", None), ("ok", t(minutes=1)), ("missing", None), ("stale", t(hours=1))]),
                     "screen": rnd.choice([None, "Allow command? [y/n]\n  more\nlines\nfour", "a\n\nb", ""])}
            py = assess.evaluate(entry, live, facts, now, cfg)
            py.pop("transcript")
            doc = {"entry": entry, "now": now.isoformat(timespec="milliseconds"), "cfg": cfg,
                   "live": None if live is None else {"state": live.state, "agent": live.agent, "error": live.error},
                   "facts": {**facts, "transcript_mtime": facts["transcript_mtime"] and
                             facts["transcript_mtime"].isoformat(timespec="milliseconds")}}
            with self.subTest(n):
                self.same(py, self.native("evaluate", stdin=doc), json.dumps(doc))

    def test_display_tokens_labels(self):
        rnd = random.Random(7)
        for n in range(150):
            e = {"attempt": rnd.choice([A, "Y-20261107.a2\x07"]), "pane": "w1:p5", "tab": rnd.choice([None, "w1:t5"]),
                 "name": rnd.choice(["codex-x", None]), "ack": f"ACK {A}",
                 "phase": rnd.choice(["created", "startup_blocked", "working", "needs_user", "limited", "no_ack",
                                      "no_report", "completed", "gone", "closed", "weird"]),
                  "ack_state": rnd.choice([None, "absent", "unknown"]), "detail": rnd.choice(["", "x\ny", "é" * 300]),
                  "usage": rnd.choice([None, {"output_tokens": 41234, "wall_s": 1385}])}
            tr = rnd.choice([None, {}, {"output_tokens": 41234, "wall_s": 1385, "peak_context": 162499},
                             {"output_tokens": 49351, "wall_s": 90, "limit": {"5h": {"used_percent": 53.5},
                                                                              "7d": {"used_percent": None}}}])
            screen = rnd.choice([None, "", "x\n Would you like to run\n  ls -la  \n\nmore\nmore"])
            text = rnd.choice(["a\tb c", "  é  ", "\x00" * 3 + "z" * 100])
            gl = rnd.choice(["ascii", "nerd", "geo", {"base": "geo", "working": "\u25b6"}])
            e["status"] = rnd.choice([None, "working", "blocked", "idle", "done", "not listed"])
            py = {"tokens": [[k, v] for k, v in display.tokens_for(e, tr, gl).items()], "label": display.label(e),
                  "tokens_summary": assess.tokens_summary(tr), "limit_summary": assess.limit_summary(tr),
                  "blocked_reason": assess.blocked_reason(screen), "clean": display.clean(text)}
            with self.subTest(n):
                self.same(py, self.native("display", stdin={"entry": e, "tr": tr, "screen": screen, "text": text,
                                                             "glyphs": gl}))

    # ---- Herdr 0.9.5: lifecycle flags, bound sessions -----------------------------------------------------------

    def test_lifecycle_flags_canonical_and_transcript_agent(self):
        rnd = random.Random(20261117)
        sess = lambda kind, v: {"source": f"herdr:{kind}", "agent": kind, "kind": "id", "value": v}
        agents, pairs = [], []
        for n in range(400):
            a = {"pane_id": "w1:p5"}
            for k, choices in (("agent", ["claude", "codex", "", None]), ("agent_status", ["working", "blocked",
                               "idle", "done", "unknown", "", None]), ("launch_pending", [True, False, 1, None]),
                               ("interactive_ready", [True, False, None]), ("name", ["x", None])):
                if rnd.random() < 0.7:
                    a[k] = rnd.choice(choices)
            if rnd.random() < 0.5:
                a["agent_session"] = rnd.choice([sess("claude", "s1"), sess("codex", "c1"), {"value": ""}, "bad",
                                                 {"agent": "claude", "value": None}, sess("claude", "é" * 12)])
            agents.append(rnd.choice([a, a, a, {}, None]))
            e = {"kind": rnd.choice(["claude", "codex", None, ""]),
                 "session": rnd.choice([None, sess("claude", "b1"), {"agent": None, "kind": "id", "value": "b2"},
                                        {"agent": "codex", "value": ""}, sess("codex", "b3")])}
            pairs.append({"entry": e, "agent": a if rnd.random() < 0.9 else None})
        cases = [list(c) for c in itertools.product(
            [None, "created", "startup_blocked", "working", "needs_user", "limited", "no_ack", "no_report",
             "completed", "gone", "closed", "weird"],
            [None, "working", "blocked", "idle", "done", "unknown", "not listed"], [None, "absent", "unknown"],
            [None, "launching", "startup", "not running", "weird"])]   # every combination, not a sample
        self.same([display.live_flag(a) for a in agents], self.native("live-flag", stdin=agents))
        self.same([list(display.canonical(*c)) for c in cases], self.native("canonical", stdin=cases))
        self.same([assess.transcript_agent(p["entry"], p["agent"]) for p in pairs],
                  self.native("transcript-agent", stdin=pairs))

    def test_glyph_sets_and_maps(self):
        states = ["starting", "working", "needs-you", "blocked", "limited", "ready", "done", "failed", "unknown",
                  "weird", ""]
        sets = ["ascii", "nerd", "geo", "bogus", None, 3, {}, {"working": "\u25b6"}, {"working": "  \x07ab"},
                {"base": "geo", "done": "\u2714", "failed": ""}, {"base": "nerd", "ready": 5}, {"base": 7},
                {"needs-you": "\U0001f514", "base": "ascii"}]
        cases = [{"state": st, "glyphs": gl} for st in states for gl in sets]
        self.same([display.glyph(c["state"], c["glyphs"]) for c in cases], self.native("glyph", stdin={"cases": cases}))

    # ---- board -------------------------------------------------------------------------------------------------

    def test_board_rows_and_render(self):
        now = dt.datetime(2026, 11, 7, 15, 0, tzinfo=dt.timezone(dt.timedelta(hours=-3)))
        entries = [
            {"attempt": A, "pane": "w1:p5", "tab": "w1:t5", "name": "codex-x", "kind": "codex", "phase": "working",
             "detail": "prompted", "phase_ts": (now - dt.timedelta(minutes=12)).isoformat(), "usage": None},
            {"attempt": "B-20261107.a1", "pane": "w1:p6", "tab": "w1:t6", "name": None, "kind": "claude",
             "phase": "completed", "detail": "ACK", "phase_ts": (now - dt.timedelta(hours=3)).isoformat(),
             "usage": {"output_tokens": 41234, "wall_s": 1385}},
            {"attempt": "C-20261107.a1", "pane": "w1:p7", "tab": "w1:t7", "name": "cl", "kind": "claude",
             "phase": "no_ack", "ack_state": "unknown", "detail": "x", "phase_ts": "bad"},
            {"attempt": "D-20261117.a1", "pane": "w1:p10", "tab": "w1:t10", "name": "rs", "kind": "claude",
             "phase": "working", "detail": "prompted", "phase_ts": (now - dt.timedelta(minutes=2)).isoformat(),
             "session": {"agent": "claude", "kind": "id", "value": "0123456789abcdef"}},
        ]
        agents = [{"pane_id": "w1:p5", "agent_status": "blocked", "name": "codex-x"},
                  {"pane_id": "w1:p9", "agent_status": "idle", "terminal_title_stripped": "zsh", "agent": "pi"},
                  {"pane_id": "w1:p8", "agent_status": "working", "name": "mine", "tab_id": "w1:t8",
                   "agent": "claude", "agent_session": {"source": "herdr:claude", "agent": "claude", "kind": "id",
                                                        "value": "ffeeddccbbaa"}},
                  {"pane_id": "w1:p10", "agent_status": "unknown", "name": "rs"},
                  {"pane_id": "w1:p11", "agent": "codex", "agent_status": "blocked", "launch_pending": True,
                   "name": "new"},
                  {"pane_id": "w1:p12", "agent": "codex", "agent_status": "working", "launch_pending": True}]
        stats = {"corrupt": 200000, "unsupported": 1}
        lv = {"w1:p8": {"action": "testing", "children": [
                  {"id": "a1", "type": "Explore", "state": "running", "age": 95, "action": "reading"},
                  {"id": "a2", "type": "a-very-long-agent-type-name", "state": "unknown", "age": 7300, "action": None},
                  {"id": "a3", "type": "", "state": "done", "age": 30, "action": None}]},
              "w1:p5": {"action": "editing", "children": []}}
        py_rows = board.rows(entries, agents, now, lv)
        for width, gl, sel, pane in ((110, "geo", None, None), (100, {"base": "geo", "working": "W"}, None, None),
                                     (110, "ascii", None, None), (60, "nerd", 0, None),
                                     (90, "ascii", 1, None), (120, "ascii", 0, "w1:p6"),
                                     (120, "ascii", 0, "w1:p10"), (120, "nerd", 0, "w1:p8")):
            selected, selected_pane = board.selection(py_rows, sel or 0, pane)
            lines = board.render(py_rows, width, stats, gl, selected if sel is not None else None, now)[1:]
            py = {"rows": [{k: v for k, v in r.items() if k != "entry"} for r in py_rows], "lines": lines,
                  "selection": [selected, selected_pane]}
            with self.subTest(width=width, glyphs=gl, selected=sel, selected_pane=pane):
                self.same(py, self.native("board", stdin={"entries": entries, "agents": agents,
                                                          "now": now.isoformat(), "lv": lv,
                                                          "stats": stats, "width": width, "glyphs": gl,
                                                          "selected": sel, "selected_pane": pane}))

    # ---- live: subagents and current action (PLG-3/4) --------------------------------------------------------------

    def test_classify(self):
        tools = sorted(live.READ | live.EDIT | live.SHELL | live.WEB | live.AGENT | live.PLAN) + ["mcp__a__b", None, 3]
        cmds = ["pytest -q", "python3 -m unittest discover", "cargo test --release", "cd rust&&cargo test", "go test ./...",
                "npm run test", "make -j4", "bin/build-native", "cargo clippy", "npm run build", "git status",
                "gh pr list", "ls", "echo contest", "cat makefile", "x;git log", "(pytest)", "", "tsc --noEmit"]
        inputs = [None, "x", {"command": 42}] + [{"command": c} for c in cmds] + [{"cmd": c.split()} for c in cmds] + \
            [{"CommandLine": c} for c in cmds]
        cases = [[t, i] for t in tools for i in inputs]
        self.same([live.classify(t, i) for t, i in cases], self.native("classify", stdin=cases))

    def test_live_rules_randomized(self):
        rnd = random.Random(20261118)
        tools = [("Read", None), ("Edit", None), ("Bash", {"command": "pytest"}), ("Bash", {"command": "git diff"}),
                 ("Agent", {"prompt": "p"}), ("exec_command", {"cmd": ["cargo", "build"]}), ("mcp__x", None),
                 ("Frobnicate", None), ("x\u0007y", None), ("Zed", None), ("Tool9", None)]
        for case in range(120):
            cfg = rnd.choice([{"agent_tree": True, "agent_action": True}, {"agent_tree": True},
                              {"agent_action": True, "action_ttl_s": 7}, {"agent_tree": True, "agent_action": True,
                                                                        "tree_ttl_s": 20, "tree_done_s": 5}])
            evs, times, t = [], [], 1_000_000
            sessions = ["s1", "s1", "s1", "s2"]
            for _ in range(rnd.randint(1, 30)):
                kind = rnd.choice(["SubagentStart", "SubagentStop", "PreToolUse", "PreToolUse", "Stop", "Other"])
                child = rnd.choice([None, None, "a1", "a2", "a3", "b" * 200])
                e = {"hook_event_name": kind, "session_id": rnd.choice(sessions)}
                if child:
                    e.update(agent_id=child, agent_type=rnd.choice(["Explore", "general-purpose", "x\u0007y", 5]))
                if kind == "PreToolUse":
                    tl, ti = rnd.choice(tools)
                    e.update(tool_name=tl, tool_input=ti)
                if kind == "Stop" and rnd.random() < 0.5:
                    e["background_tasks"] = [{"id": rnd.choice(["a1", "a2", "zz"]), "status": rnd.choice(["running",
                                                                                                          "done"])}]
                if rnd.random() < 0.05:
                    e = {"hook_event_name": kind}
                t += rnd.choice([0, 1, 3, 10, 40, 200])
                evs.append(e)
                times.append(t)
            views = [t + d for d in (0, 6, 25, 90, 400, 5000)]
            py, st = [], live.new_state("w1:p1", "")
            for e, tt in zip(evs, times):
                st = live.apply(st, e, tt, cfg)
                v = live.view(st, tt, cfg)
                toks = live.tokens(v, cfg)
                py.append({"state": st, "view": v, "tokens": toks, "due": live.due(st, toks, tt, cfg)})
            for at in views:
                v = live.view(st, at, cfg)
                py.append({"at": at, "view": v, "tokens": live.tokens(v, cfg)})
            with self.subTest(case=case):
                self.same(py, self.native("live", stdin={"events": evs, "times": times, "cfg": cfg, "views": views}))

    def test_status_line(self):
        entries = [{"attempt": A, "pane": "w1:p5", "tab": "w1:t5", "name": "codex-x", "kind": "codex",
                    "phase": "no_ack", "detail": "x", "phase_ts": "bad"}]
        agents = [{"pane_id": "w1:p5", "agent_status": "idle", "name": "codex-x"},
                  {"pane_id": "w1:p8", "agent_status": "working", "name": "me", "agent": "claude"},
                  {"pane_id": "w1:p9", "agent_status": "blocked", "name": "a-very-long-agent-name-for-the-line"},
                  {"pane_id": "w1:p10", "agent_status": "working", "agent": "codex"}]
        payloads = [{}, None, "x", {"context_window": {"used_percentage": 41.5}, "rate_limits": {
            "five_hour": {"used_percentage": 23.49, "resets_at": 1}, "seven_day": {"used_percentage": 49.5}}},
            {"context_window": {"used_percentage": True}, "rate_limits": {"seven_day": {"used_percentage": 50}}},
            {"context_window": {"used_percentage": -1}, "rate_limits": {"five_hour": {"used_percentage": "9"}}},
            {"context_window": {"used_percentage": 0}, "rate_limits": []}]
        for payload, pane, gl, sub, ag in itertools.product(payloads, ["w1:p8", "w1:p9", None], ["ascii", "geo"],
                                                            [None, "2 sub"], [agents, agents[1:2], []]):
            py = board.status_line(payload, board.rows(entries if ag else [], ag), pane, gl, sub)
            with self.subTest(payload=payload, pane=pane, glyphs=gl, sub=sub, n=len(ag)):
                self.same(py, self.native("status-line", stdin={"entries": entries if ag else [], "agents": ag,
                                                                "payload": payload, "pane": pane, "glyphs": gl,
                                                                "sub": sub}))

    def test_title_wanted(self):
        from handoffs import titles
        base = {"attempt": "HARNESS-REVIEW-20261107.a14", "created_tab": True, "adopted": False, "tab": "w1:t5",
                "cwd": "/home/x/Projects/my-project/", "name": "codex-review", "phase": "working"}
        variants = [{}, {"adopted": True}, {"created_tab": False}, {"tab": None}, {"cwd": None}, {"cwd": "/"},
                    {"cwd": None, "name": None}, {"attempt": "NODOT-ATTEMPT-LONG"}, {"attempt": "X."},
                    {"phase": "completed"}, {"phase": "no_ack", "ack_state": "unknown"}, {"status": "blocked"},
                    {"phase": "limited"}, {"cwd": "/w/a-very-long-project-name-indeed\u0007x"},
                    {"cwd": "/w/\u6f22\u5b57\u6f22\u5b57\u6f22\u5b57\u6f22\u5b57\u6f22\u5b57\uff21"},
                    {"cwd": "/w/emoji\U0001f600\U0001f600name"}]
        cases = [{"entry": base | v, "glyphs": gl, "cap": cap} for v in variants
                 for gl in ("ascii", "geo", {"base": "nerd", "working": "W"}) for cap in (24, 8, 7, True, 30.0, None)]
        self.same([titles.wanted(c["entry"], c["glyphs"], c["cap"] if c["cap"] is not None else 24) for c in cases],
                  self.native("title-wanted", stdin=[c | {"cap": c["cap"] if c["cap"] is not None else 24}
                                                     for c in cases]))

    def test_live_due(self):
        cfg = {"agent_tree": True, "agent_action": True, "action_ttl_s": 100, "tree_ttl_s": 10}
        for prev, val, age, force in itertools.product([None, "editing", "1 sub"], [None, "editing", "reading"],
                                                       [0, 30, 49, 51, 99, 100, 101, 39, 41], [False, True]):
            st = {"reported": {"ho_action": {"value": prev, "ts": 1000}, "ho_sub": {"value": prev, "ts": 1000}}}
            toks = {"ho_sub": val, "ho_action": val}
            with self.subTest(prev=prev, val=val, age=age, force=force):
                self.same(live.due(st, toks, 1000 + age, cfg, force),
                          self.native("live-due", stdin={"state": st, "tokens": toks, "now": 1000 + age, "cfg": cfg,
                                                         "force": force}))

    # ---- the ledger: one file, two writers --------------------------------------------------------------------------

    def test_ledger_fold_of_a_real_shaped_ledger(self):
        src = Path.home() / ".local/state/herdr/plugins/agent.handoffs/handoffs-ledger.v1.jsonl"
        lines = src.read_bytes().splitlines(keepends=True) if src.is_file() else []
        # plus corrupt, unknown-schema and partial lines, and records of an unknown attempt
        extra = [b'{"schema": 2, "seq": 9999, "event": "phase", "attempt": "Z"}\n', b"not json\n",
                 b'{"schema": 1, "seq": 10000, "ts": "t", "event": "phase", "attempt": "nobody", "phase": "gone"}\n',
                 b'{"schema": 1, "seq": 10002, "ts": "2026-11-17T21:00:00.000-03:00", "event": "created", '
                 b'"attempt": "S-20261117.a1", "kind": "claude", "name": "s", "pane_id": "w1:p3"}\n',
                 b'{"schema": 1, "seq": 10003, "ts": "2026-11-17T21:00:01.000-03:00", "event": "status", '
                 b'"attempt": "S-20261117.a1", "status": "idle", "agent_session": {"agent": "claude", "kind": "id", '
                 b'"value": "s1"}}\n',
                 b'{"schema": 1, "seq": 10004, "ts": "2026-11-17T21:00:02.000-03:00", "event": "status", '
                 b'"attempt": "S-20261117.a1", "status": "idle", "agent_session": {"value": ""}}\n',
                 b'{"schema": 1, "seq": 10005, "ts": "2026-11-17T21:00:03.000-03:00", "event": "status", '
                 b'"attempt": "S-20261117.a1", "status": "working", "agent_session": "bad"}\n',
                 b'{"schema": 1, "seq": 10001, "ts"']
        self.ledger.path.write_bytes(b"".join(lines) + b"".join(extra))
        py = Ledger()
        ents = list(py.entries().values())
        self.same({"entries": ents, "stats": py.stats}, self.native("ledger"))

    def test_lines_written_by_both_writers_are_one_ledger(self):
        self.register(attempt="P-20261107.a1")                           # Python appends (created, prompted)
        fake = self.tmp / "fake.json"
        fake.write_text(json.dumps({"agents": {"w1:p7": {"pane_id": "w1:p7", "name": "res", "agent": "claude",
                                                         "agent_status": "idle", "cwd": "/w", "tab_id": "w1:t7",
                                                         "workspace_id": "w1", "state_change_seq": 1}},
                                    "screens": {}, "calls": [], "tabs": {}, "panes_extra": [], "next": 5,
                                    "start_result": "ok", "plugins": [], "fail": {}, "fail_mode": "refused", "seq": 1}))
        env = dict(os.environ, HERDR_BIN_PATH=str(Path(__file__).resolve().parent / "fake_herdr_cli.py"),
                   FAKE_HERDR_STATE=str(fake))
        p = subprocess.run([str(BIN), "adopt", "res", "--attempt", "R-20261107.a1", "--report", "~/x/REPORT.md",
                            "--since", "2026-11-07T10:00:00.000-03:00"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.ledger.append("phase", "R-20261107.a1", phase="needs_user", detail="é ✓ \"q\"",
                           source={"kind": "test"})                       # Python again, after the native records
        raw = self.ledger.path.read_text().splitlines()
        self.assertEqual([json.loads(r)["seq"] for r in raw], list(range(1, len(raw) + 1)))
        for r in raw:   # byte format: what json.dumps(ensure_ascii=False) writes
            self.assertEqual(r, json.dumps(json.loads(r), ensure_ascii=False))
        e = Ledger().entry("R-20261107.a1")
        self.assertEqual((e["phase"], e["prompted_at"], e["adopted"], e["name"]),
                         ("needs_user", "2026-11-07T10:00:00.000-03:00", True, "res"))
        self.assertEqual(oct(self.ledger.path.stat().st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()
