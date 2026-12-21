import ast
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

from handoffs import brief, transcripts
from tests.base import Case, iso
from tests.fakes import agy_transcript, claude_transcript, codex_rollout

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "claude"
# The multiagent skill's reference script. Run read-only (python3 -I -B, no write), never edited from here.
USAGE_SCRIPT = Path(os.path.expanduser("~/.claude/skills/multiagent/scripts/claude-session-usage.py"))
KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def script_numbers(path):
    p = subprocess.run([sys.executable, "-I", "-B", str(USAGE_SCRIPT), str(path)], capture_output=True, text=True,
                       timeout=30)
    assert p.returncode == 0, p.stderr
    out = p.stdout
    m = re.search(r"files: (\d+)  replies: (\d+)  models: (\{.*\})", out)
    nums = {"files": int(m.group(1)), "replies": int(m.group(2)), "models": ast.literal_eval(m.group(3))}
    for k in KEYS:
        mk = re.search(rf"^  {k}\s+([\d,]+)$", out, re.MULTILINE)
        nums[k] = int(mk.group(1).replace(",", "")) if mk else 0
    nums["peak"] = int(re.search(r"peak context \(one reply\)\s+([\d,]+)", out).group(1).replace(",", ""))
    mt = re.search(r"= ([\d.]+) min", out)
    nums["minutes"] = mt.group(1) if mt else None
    return nums


@unittest.skipUnless(USAGE_SCRIPT.is_file(), f"{USAGE_SCRIPT} not present")
class ParityWithUsageScript(unittest.TestCase):
    """One transcript parser (PLAN §2): the plugin's provider-usage numbers equal claude-session-usage.py's on an
    identical fixture corpus (tests/fixtures/claude: streamed parts, subagents, sidechains, corrupt and indented
    lines, missing usage/ids, a partial last line, a prompt with no reply)."""

    def corpus(self):
        files = sorted(FIXTURES.glob("*.jsonl"))
        self.assertGreaterEqual(len(files), 6)
        return files

    def test_summary_numbers_match(self):
        for f in self.corpus():
            with self.subTest(f.name):
                want = script_numbers(f)
                got = transcripts.claude(f)
                self.assertEqual(got["replies"], want["replies"])
                self.assertEqual(got["output_tokens"], want["output_tokens"])
                self.assertEqual(got["input_tokens"], want["input_tokens"] + want["cache_creation_input_tokens"]
                                 + want["cache_read_input_tokens"])
                self.assertEqual(got["peak_context"], want["peak"])
                self.assertEqual(f"{got['wall_s'] / 60:.1f}", want["minutes"])

    def test_every_printed_number_matches(self):
        for f in self.corpus():
            with self.subTest(f.name):
                want = script_numbers(f)
                u = transcripts.claude_usage(f)
                self.assertEqual((u["files"], u["replies"], u["models"], u["peak_context"]),
                                 (want["files"], want["replies"], want["models"], want["peak"]))
                for k in KEYS:
                    self.assertEqual(u["totals"].get(k, 0), want[k], k)
                self.assertEqual(f"{(u['last'] - u['first']).total_seconds() / 60:.1f}", want["minutes"])


class FixtureReplies(unittest.TestCase):
    def test_last_reply_is_the_main_sessions_final_assistant_message(self):
        want = {"basic.jsonl": "ACK FX-20261107.a1\n- done",
                "streamed.jsonl": "ACK FX-20261107.a1\n- report written",      # one message over two records
                "with-subagents.jsonl": "ACK FX-20261107.a1\nall good",      # never a subagent's text
                "inline-sidechain.jsonl": "ACK FX-20261107.a1\nmain reply",  # never a sidechain record
                "messy.jsonl": "Which branch should I use?",
                "prompt-only.jsonl": None}                                   # the prompt is a user record
        for name, text in want.items():
            with self.subTest(name):
                r = transcripts.claude(FIXTURES / name)["last_reply"]
                self.assertEqual(r and r["text"], text)


class ClaudeTranscript(Case):
    def test_last_reply_tokens_and_peak_match_the_usage_script_method(self):
        u1 = {"input_tokens": 3, "output_tokens": 10, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 0}
        u1b = dict(u1, output_tokens=40)                    # streamed part of the same message: max, not sum
        u2 = {"input_tokens": 1, "output_tokens": 200, "cache_creation_input_tokens": 50, "cache_read_input_tokens": 5000}
        sub = [{"type": "assistant", "timestamp": iso(1), "message": {"id": "s1", "content": [{"type": "text", "text": "sub"}],
                                                                      "usage": dict(u1, output_tokens=7)}}]
        p = claude_transcript(os.environ["CLAUDE_PROJECTS"], "/home/u/proj", "sess-1",
                              [(iso(10), None, u1, "m1"), (iso(10), "partial", u1b, "m1"),
                               (iso(2), "ACK X.a1\n\n- done", u2, "m2")], sub=sub)
        self.assertEqual(transcripts.claude_file("sess-1", "/home/u/proj"), p)
        self.assertEqual(transcripts.claude_file("sess-1"), p)        # without cwd: glob
        r = transcripts.claude(p)
        self.assertEqual(r["last_reply"]["text"], "ACK X.a1\n\n- done")  # a subagent's text never counts
        self.assertEqual(r["output_tokens"], 40 + 200 + 7)
        self.assertEqual(r["peak_context"], 1 + 50 + 5000)
        self.assertEqual(r["replies"], 3)
        self.assertGreaterEqual(r["wall_s"], 8 * 60)


class CodexRollout(Case):
    def test_reply_model_tokens_and_limits(self):
        codex_rollout(os.environ["CODEX_SESSIONS"], "01a1-sess", "/w", "2026-11-07T03:31:08.223Z", reply="ACK Y.a2\nok")
        f = transcripts.codex_file("01a1-sess")
        r = transcripts.codex(f)
        self.assertEqual(r["last_reply"]["text"], "ACK Y.a2\nok")
        self.assertEqual(r["model"], "gpt-5.6-sol high")
        self.assertEqual(r["output_tokens"], 49351)
        self.assertEqual(r["limit"]["5h"]["used_percent"], 53.0)
        self.assertIsNone(transcripts.limit_hit(r, now=1794000000))

    def test_usage_limit_error_gives_the_reset(self):
        codex_rollout(os.environ["CODEX_SESSIONS"], "s2", "/w", "2026-11-07T03:31:08.223Z", limit_error=True,
                      used=(100.0, 69.0))
        r = transcripts.codex(transcripts.codex_file("s2"))
        self.assertIsNone(r["last_reply"])
        self.assertEqual(r["error"]["kind"], "usage_limit_exceeded")
        self.assertEqual(transcripts.limit_hit(r, now=1794000000), ("5h", 1794040288))

    def test_rollout_found_by_cwd_and_start_when_herdr_reports_no_session(self):
        old = codex_rollout(os.environ["CODEX_SESSIONS"], "old", "/w", "2026-11-06T10:00:00.000Z", reply="x")
        new = codex_rollout(os.environ["CODEX_SESSIONS"], "new", "/w", "2026-11-07T10:00:00.000Z", reply="y")
        os.utime(old, (1, 1))
        self.assertEqual(transcripts.codex_file(None, "/w", since="2026-11-07T09:59:00+00:00"), new)
        self.assertIsNone(transcripts.codex_file(None, "/other", since="2026-11-07T09:59:00+00:00"))


class AgyTranscript(Case):
    def test_reply_tokens_peak_and_safe_session_lookup(self):
        p = agy_transcript(
            os.environ["AGY_BRAIN"], "conv-1",
            [(iso(10), None, 9000, 0, 200, "gemini-4-neon-xhigh"),
             (iso(2), "ACK Z.a1\n- verified", 2500, 30000, 500, "gemini-4-neon-xhigh")],
            prompt="ACK Z.a1", prompt_t=iso(11))
        self.assertEqual(transcripts.agy_file("conv-1"), p)
        self.assertIsNone(transcripts.agy_file("../conv-1"))
        self.assertIsNone(transcripts.agy_file("a/b"))
        r = transcripts.for_agent({"agent": "agy", "agent_session": {"agent": "agy", "kind": "id", "value": "conv-1"}})
        self.assertEqual(r["agent"], "agy")
        self.assertEqual(r["model"], "gemini-4-neon-xhigh")
        self.assertEqual(r["last_reply"]["text"], "ACK Z.a1\n- verified")
        self.assertEqual(r["replies"], 2)
        self.assertEqual(r["output_tokens"], 700)
        self.assertEqual(r["input_tokens"], 9000 + 2500 + 30000)
        self.assertEqual(r["peak_context"], 32500)
        self.assertGreaterEqual(r["wall_s"], 9 * 60)

    def test_user_prompt_never_counts_as_reply(self):
        p = agy_transcript(os.environ["AGY_BRAIN"], "conv-2", [], prompt="ACK Z.a2")
        self.assertIsNone(transcripts.agy(p)["last_reply"])


class Briefs(Case):
    def test_review_brief_heading_and_relative_report(self):
        b = self.tmp / "a14" / "REVIEW-BRIEF.md"
        b.parent.mkdir()
        b.write_text("# Full review (attempt ID: HARNESS-REVIEW-20261107.a14)\n\ntext\n\n## Output\n\n"
                     "1. `REPORT-a14.md` here: findings\n")
        i = brief.load(b)
        self.assertEqual(i["attempt"], "HARNESS-REVIEW-20261107.a14")
        self.assertEqual(i["ack"], "ACK HARNESS-REVIEW-20261107.a14")
        self.assertEqual(i["report"], str(b.parent.resolve() / "REPORT-a14.md"))

    def test_prompt_style_brief(self):
        i = brief.parse("Attempt ID: HERDR-PLUGIN-20261107.a1\n\nmore ~/x/REPORT.md\n\nOutput:\n"
                        "- `~/handoffs/2026-11-07-herdr-plugin/REPORT.md`:\n")
        self.assertEqual(i["attempt"], "HERDR-PLUGIN-20261107.a1")
        self.assertEqual(i["report"], "~/handoffs/2026-11-07-herdr-plugin/REPORT.md")   # the Output one wins

    def test_one_line_prompt_carries_attempt_brief_and_ack(self):
        p = brief.one_line_prompt({"attempt": "Z.a3", "ack": "ACK Z.a3", "brief": "/b/BRIEF.md"})
        self.assertNotIn("\n", p)
        for s in ("Z.a3", "/b/BRIEF.md", "ACK Z.a3"):
            self.assertIn(s, p)
