"""Shared setUp: an isolated XDG_STATE_HOME / XDG_CONFIG_HOME and transcript roots, a FakeHerdr-backed Herdr, a
Ledger. Every test runs against these; nothing reaches a live Herdr, the real ~/.local/state or ~/.config."""
import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from handoffs.herdr import Herdr  # noqa: E402
from handoffs.ledger import Ledger, now_iso, sha256  # noqa: E402
from tests.fakes import FakeHerdr  # noqa: E402

ENV = ("HANDOFFS_STATE_DIR", "HANDOFFS_CONFIG_DIR", "CLAUDE_PROJECTS", "CODEX_SESSIONS", "AGY_BRAIN",
       "HERDR_WORKSPACE_ID", "HERDR_PLUGIN_STATE_DIR", "HERDR_PLUGIN_CONFIG_DIR", "HERDR_SOCKET_PATH",
       "HERDR_PLUGIN_CONTEXT_JSON", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "HERDR_BIN_PATH", "HERDR_PANE_ID",
       "HERDR_ENV", "FAKE_HERDR_STATE")

CFG = {"notify": True,
       "sound": {"needs_user": "none", "completed": "none", "no_ack": "request", "limited": "request",
                 "no_report": "request", "gone": "none"},
       "settle_s": 20, "stable_s": 3, "report_grace_s": 120, "followup_s": 1800, "tick_s": 2,
       "herdr_recheck_s": 30, "observer_spawn": False}


def ts(t):
    return t.isoformat(timespec="milliseconds")


def iso(minutes_ago=0, seconds_ago=0):
    t = dt.datetime.now().astimezone() - dt.timedelta(minutes=minutes_ago, seconds=seconds_ago)
    return ts(t)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="handoffs-test-"))
        self._env = {k: os.environ.get(k) for k in ENV}
        for k in ENV:
            os.environ.pop(k, None)
        os.environ["XDG_STATE_HOME"] = str(self.tmp / "xdg-state")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xdg-config")
        os.environ["CLAUDE_PROJECTS"] = str(self.tmp / "claude")
        os.environ["CODEX_SESSIONS"] = str(self.tmp / "codex")
        os.environ["AGY_BRAIN"] = str(self.tmp / "agy")
        os.environ["HERDR_WORKSPACE_ID"] = "w1"
        os.environ["HERDR_BIN_PATH"] = str(self.tmp / "no-herdr-here")   # a stray real call fails, never reaches Herdr
        self.fake = FakeHerdr()
        self.herdr = Herdr(bin_path="herdr", runner=self.fake, socket_path=None)
        self.ledger = Ledger()
        assert str(self.ledger.path).startswith(str(self.tmp)), self.ledger.path
        self.cfg = dict(CFG)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def register(self, attempt="X-20261107.a1", pane="w1:p5", name="codex-x", kind="codex", report=None,
                 minutes_ago=5, created_tab=True, prompted=True, prompted_at=None):
        """A hand-off as `start` records it: created, then prompted `minutes_ago` minutes ago."""
        t = prompted_at or iso(minutes_ago)
        self.ledger.append("created", attempt, ts=t, kind=kind, name=name, pane_id=pane,
                           tab_id=pane.replace(":p", ":t"), workspace_id=pane.split(":")[0], cwd="/w",
                           brief_path="/b.md", report_path=report, ack=f"ACK {attempt}", created_tab=created_tab,
                           adopted=not created_tab, prompt_sha256=sha256("p"), created_at=t,
                           source={"kind": "test"})
        if prompted:
            self.ledger.append("prompted", attempt, ts=t, prompt_sha256=sha256("p"), source={"kind": "test"})
        return self.ledger.entry(attempt)

    def entry(self, attempt="X-20261107.a1"):
        return self.ledger.entry(attempt)

    def phases(self, attempt="X-20261107.a1"):
        return [p for _, _, p, _ in self.entry(attempt)["history"]]
