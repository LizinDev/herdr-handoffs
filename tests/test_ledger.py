"""Ledger v1 (PLAN §3) and the read-only v0 importer."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from tests.base import Case, iso
from handoffs import ledger as L
from handoffs.ledger import Ledger, LedgerError, sha256

CREATED = dict(kind="codex", name="codex-x", pane_id="w1:p5", tab_id="w1:t5", workspace_id="w1", cwd="/w",
               brief_path="/b.md", report_path=None, ack="ACK X-20261107.a1", created_tab=True, adopted=False,
               prompt_sha256=sha256("p"), created_at="2026-11-07T10:00:00.000-03:00", source={"kind": "test"})


APPEND_MANY = """
import sys
sys.path.insert(0, sys.argv[1])
from handoffs.ledger import Ledger
led = Ledger(sys.argv[2])
for i in range(int(sys.argv[3])):
    led.append("status", "X-20261107.a1", status=sys.argv[4] + str(i), source={"kind": "test"})
"""
ROOT = Path(__file__).resolve().parent.parent


class V1(Case):
    def test_path_and_modes(self):
        want = self.tmp / "xdg-state" / "herdr" / "plugins" / "agent.handoffs" / "handoffs-ledger.v1.jsonl"
        self.assertEqual(self.ledger.path, want)
        self.ledger.append("created", "X-20261107.a1", **CREATED)
        self.assertEqual(stat.S_IMODE(want.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(want.parent.stat().st_mode), 0o700)

    def test_state_dir_is_tightened_to_0700(self):
        d = self.ledger.path.parent
        os.chmod(d, 0o755)
        Ledger()
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)

    def test_records_carry_schema_seq_ts_and_source(self):
        self.ledger.append("created", "X-20261107.a1", **CREATED)
        self.ledger.append("phase", "X-20261107.a1", phase="needs_user", detail="approval requested",
                           source={"kind": "herdr", "pane_id": "w1:p5", "state_seq": 991})
        recs = [json.loads(x) for x in self.ledger.path.read_text().splitlines()]
        self.assertEqual([r["seq"] for r in recs], [1, 2])
        for r in recs:
            self.assertEqual(r["schema"], 1)
            self.assertRegex(r["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")
            self.assertIn("kind", r["source"])

    def test_required_creation_fields_vocabulary_and_no_prompt_text(self):
        bad = dict(CREATED)
        del bad["prompt_sha256"]
        with self.assertRaises(LedgerError):
            self.ledger.append("created", "X-20261107.a1", **bad)
        with self.assertRaises(LedgerError):
            self.ledger.append("phase", "X-20261107.a1", phase="DONE", source={})
        with self.assertRaises(LedgerError):
            self.ledger.append("created", "X-20261107.a1", prompt="the text", **CREATED)
        with self.assertRaises(LedgerError):
            self.ledger.append("created", "bad id\n", **CREATED)
        self.assertFalse(self.ledger.path.exists())

    def test_attempt_ids_are_immutable(self):
        self.ledger.append("created", "X-20261107.a1", **CREATED)
        self.ledger.append("created", "X-20261107.a1", **dict(CREATED, pane_id="w1:p9"))
        self.assertEqual(self.ledger.entry("X-20261107.a1")["pane"], "w1:p5")

    def test_corrupt_last_line_is_tolerated_counted_and_not_glued_to(self):
        self.ledger.append("created", "X-20261107.a1", **CREATED)
        with open(self.ledger.path, "ab") as f:
            f.write(b'{"schema":1,"seq":2,"ts":"x","event":"pha')   # a crash mid-append
        e = self.ledger.entry("X-20261107.a1")
        self.assertEqual(e["phase"], "created")
        self.assertEqual(self.ledger.stats["corrupt"], 1)
        self.assertTrue(self.ledger.stats["partial_tail"])
        self.ledger.append("phase", "X-20261107.a1", phase="working", detail="", source={"kind": "test"})
        self.assertEqual(self.ledger.entry("X-20261107.a1")["phase"], "working")
        self.assertEqual(self.ledger.stats["corrupt"], 1)          # the new record is whole
        self.assertEqual([r["seq"] for r in self.ledger.records()], [1, 2])

    def test_unknown_schema_is_ignored_and_counted(self):
        self.ledger.append("created", "X-20261107.a1", **CREATED)
        with open(self.ledger.path, "a") as f:
            f.write(json.dumps({"schema": 2, "seq": 9, "ts": iso(), "event": "phase", "attempt": "X-20261107.a1",
                                "phase": "completed"}) + "\n")
        self.assertEqual(self.ledger.entry("X-20261107.a1")["phase"], "created")
        self.assertEqual(self.ledger.stats["unsupported"], 1)

    def test_seq_is_monotonic_across_concurrent_processes(self):
        self.ledger.append("created", "X-20261107.a1", **CREATED)
        procs = [subprocess.Popen([sys.executable, "-I", "-B", "-c", APPEND_MANY, str(ROOT), str(self.ledger.path),
                                   "25", t]) for t in "abcd"]
        for p in procs:
            self.assertEqual(p.wait(60), 0)
        seqs = [r["seq"] for r in self.ledger.records()]
        self.assertEqual(seqs, list(range(1, 102)))
        self.assertEqual(self.ledger.stats["corrupt"], 0)

    def test_prompt_kept_outside_the_ledger_in_a_private_file(self):
        L.keep_prompt("X-20261107.a1", "the prompt")
        self.assertEqual(L.kept_prompt("X-20261107.a1"), "the prompt")
        f = L._pending_path("X-20261107.a1")
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        L.drop_prompt("X-20261107.a1")
        self.assertIsNone(L.kept_prompt("X-20261107.a1"))


class ImportV0(Case):
    def v0(self):
        p = self.ledger.path.parent / "ledger.jsonl"
        rows = [
            {"t": "2026-11-07T01:00:00-03:00", "ev": "start", "attempt": "A-20261107.a1", "name": "codex-a",
             "kind": "codex", "pane": "w1:p5", "tab": "w1:t5", "workspace": "w1", "cwd": "/w", "brief": "/b.md",
             "report": "/r.md", "ack": "ACK A-20261107.a1", "created_tab": True, "prompt": "SECRET prompt text"},
            {"t": "2026-11-07T01:00:01-03:00", "ev": "phase", "attempt": "A-20261107.a1", "phase": "WORKING",
             "detail": "prompted"},
            {"t": "2026-11-07T01:30:00-03:00", "ev": "phase", "attempt": "A-20261107.a1", "phase": "DONE",
             "detail": "ACK A-20261107.a1"},
            {"t": "2026-11-07T01:30:00-03:00", "ev": "usage", "attempt": "A-20261107.a1", "output_tokens": 5},
            {"t": "2026-11-07T02:00:00-03:00", "ev": "start", "attempt": "B-20261107.a1", "name": "claude-b",
             "kind": "claude", "pane": "w1:p6", "tab": "w1:t6", "workspace": "w1", "cwd": "/w", "brief": "/b2.md",
             "report": None, "ack": "ACK B-20261107.a1", "created_tab": True, "prompt": "SECRET 2"},
            {"t": "2026-11-07T02:00:02-03:00", "ev": "phase", "attempt": "B-20261107.a1", "phase": "BLOCKED",
             "detail": "blocked at startup (trust dialog?)"},
            {"t": "2026-11-07T03:00:00-03:00", "ev": "adopt", "attempt": "C-20261107.a1", "name": "claude-c",
             "kind": "claude", "pane": "w1:p7", "tab": "w1:t7", "workspace": "w1", "cwd": "/w", "created_tab": False,
             "prompt": None},
            {"t": "2026-11-07T03:10:00-03:00", "ev": "phase", "attempt": "C-20261107.a1", "phase": "GONE",
             "detail": "agent not found"},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n" + '{"t": "broken')
        return p

    def test_import_maps_v0_and_never_rewrites_it(self):
        p = self.v0()
        before = (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
        r = L.import_v0(self.ledger)
        self.assertEqual(r["attempts"], ["A-20261107.a1", "B-20261107.a1", "C-20261107.a1"])
        self.assertEqual(r["unreadable_v0_lines"], 1)
        self.assertEqual(before, (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino))
        ents = self.ledger.entries()
        a, b, c = ents["A-20261107.a1"], ents["B-20261107.a1"], ents["C-20261107.a1"]
        # D-P1-3: a v0 DONE may rest on a screen ACK (IR-06), so it is imported as no_ack with the ACK unknown
        self.assertEqual((a["phase"], a["ack_state"], a["prompted_at"], a["usage"]["output_tokens"]),
                         ("no_ack", "unknown", "2026-11-07T01:00:01-03:00", 5))
        self.assertTrue(any(rec.get("v0_phase") == "DONE" for rec in self.ledger.records()))
        self.assertEqual(b["phase"], "startup_blocked")
        self.assertEqual((c["phase"], c["adopted"], c["created_tab"]), ("gone", True, False))
        text = self.ledger.path.read_text()
        self.assertNotIn("SECRET", text)                               # prompts are not carried, only digests
        self.assertEqual(a["prompt_sha256"], sha256("SECRET prompt text"))
        for rec in self.ledger.records():
            self.assertEqual(rec["schema"], 1)
            self.assertEqual(rec["source"]["kind"], "import_v0")

    def test_import_is_idempotent_and_dry_run_writes_nothing(self):
        self.v0()
        r = L.import_v0(self.ledger, dry_run=True)
        self.assertEqual(r["records"], 9)
        self.assertFalse(self.ledger.path.exists())
        L.import_v0(self.ledger)
        n = len(self.ledger.records())
        self.assertEqual(L.import_v0(self.ledger)["attempts"], [])
        self.assertEqual(len(self.ledger.records()), n)

    def test_imported_startup_blocked_cannot_be_prompted(self):
        from handoffs import actions
        self.v0()
        L.import_v0(self.ledger)
        self.fake.add_agent("w1:p6", "claude-b", kind="claude", status="idle")
        with self.assertRaises(actions.ActionError) as cm:
            actions.prompt_pending("B-20261107.a1", self.herdr, self.ledger)
        self.assertIn("no stored prompt", str(cm.exception))
        self.assertEqual(self.fake.of("agent", "prompt"), [])
