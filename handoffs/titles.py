"""Short tab titles for the tabs this plugin created (PLG-5, research 2026-11-16 §4.4), off by default.

With config "tab_titles": true, a hand-off's tab is renamed to "<icon> <short attempt> <project>" ("● a14
my-project"), capped at "tab_title_max" (24) characters, and follows the canonical state on every display
update. Only tabs the plugin created (`start`, `created_tab` and not `adopted`): an adopted or manual tab is never
renamed. Ownership is a side file per attempt (`titles/<sha256(attempt)>.json`: tab, original label, last label
set), never the ledger. Before each rename the live label is read: if someone renamed the tab since (it is neither the
last label set nor the original), the plugin lets go for good ("released") and never touches it again. Turning
the option off restores the original label at the next display update or `refresh`; a closed or gone tab only
drops its file. A display update whose title did not change costs one file read and no Herdr call.
"""
import contextlib
import fcntl
import hashlib
import json
import os

from . import display, paths
from .herdr import HerdrError

DEFAULT_MAX = 24


def short_attempt(attempt):
    """"HARNESS-REVIEW-20261107.a14" -> "a14"; an attempt without a dotted suffix keeps its last 8 characters."""
    a = str(attempt or "")
    return a.rsplit(".", 1)[1] if "." in a and a.rsplit(".", 1)[1] else a[-8:]


def wanted(entry, glyphs="ascii", cap=DEFAULT_MAX):
    """The title for a hand-off's tab, or None when the plugin does not own the tab. Pure."""
    if not entry.get("created_tab") or entry.get("adopted") or not entry.get("tab"):
        return None
    state, _ = display.canonical(entry.get("phase"), entry.get("status"), entry.get("ack_state"))
    noun = os.path.basename(str(entry.get("cwd") or "").rstrip("/")) or entry.get("name") or ""
    cap = cap if isinstance(cap, int) and not isinstance(cap, bool) and cap >= 8 else DEFAULT_MAX
    text = display.clean(f"{display.glyph(state, glyphs)} {short_attempt(entry.get('attempt'))} {noun}", 200)
    return display.cut_cells(text, cap)   # the cap is in terminal cells: a wide (CJK) character takes two


def _file(attempt):
    d = paths.state_dir() / "titles"
    d.mkdir(mode=0o700, exist_ok=True)
    return d / (hashlib.sha256(str(attempt).encode()).hexdigest() + ".json")


def _load(attempt):
    try:
        v = json.loads(_file(attempt).read_text())
    except (OSError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _save(attempt, rec):
    f = _file(attempt)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(rec) + "\n")
    os.replace(tmp, f)


def drop(attempt):
    """Forget ownership. The lock file stays: every process must lock the same inode (M11 of the 18/11 review)."""
    with contextlib.suppress(OSError):
        _file(attempt).unlink()


@contextlib.contextmanager
def _locked(attempt):
    """The hook, the observer and the spinner can update one hand-off at once: without the lock a process holding
    an old record would read the other's fresh label as someone else's rename."""
    fd = os.open(_file(attempt).with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def sync(herdr, entry, cfg=None):
    """Bring a hand-off's tab title in line with the config. Returns what it did (tests)."""
    cfg = cfg if cfg is not None else paths.config()
    attempt = entry.get("attempt")
    if not cfg.get("tab_titles") and not _file(attempt).exists():
        return None   # the common case: off and never owned, no lock, no Herdr call
    with _locked(attempt):
        return _sync(herdr, entry, cfg, attempt)


def _sync(herdr, entry, cfg, attempt):
    rec = _load(attempt)
    if rec is not None and (rec.get("attempt") != attempt or rec.get("tab") != entry.get("tab")
                            or not entry.get("created_tab") or entry.get("adopted")):
        drop(attempt)   # a record for another tab or attempt is never acted on (M07)
        rec = None
    if rec is not None and rec.get("released"):
        return None
    if entry.get("closed") or entry.get("phase") == "closed":   # the plugin closed the tab itself
        if rec is not None:
            drop(attempt)
            return "dropped"
        return None
    # an agent that is gone may leave its tab open: that tab gets its original label back (M09)
    on = bool(cfg.get("tab_titles")) and entry.get("phase") != "gone"
    want = wanted(entry, cfg.get("glyphs", "ascii"), cfg.get("tab_title_max", DEFAULT_MAX)) if on else None
    if want is None and rec is None:
        return None
    if rec is not None and want == rec.get("set"):
        return None
    tab = entry.get("tab")
    t = herdr.tab_get(tab)
    if t.state == "gone":
        drop(attempt)
        return "dropped"
    if t.state != "live":
        return None   # unknown: try again at the next update, the record kept
    label = (t.agent or {}).get("label")
    if rec is not None and label != (rec.get("set") if rec.get("set") is not None else rec.get("original")):
        # the tab no longer shows the plugin's last label: someone renamed it, even back to its original, and that
        # decision is kept (a released record survives turning titles off and on again: M08 of the re-review)
        _save(attempt, {**rec, "released": True})
        return "released"
    if rec is None:
        if not isinstance(label, str) or not label:
            return None   # no original label to give back later: the plugin does not take the tab (M09)
        rec = {"attempt": attempt, "tab": tab, "original": label, "set": None}
    target = want if want is not None else rec.get("original")
    if target is None or target == label:
        if want is None:
            drop(attempt)
            return "restored" if target == label else None
        _save(attempt, {**rec, "set": want})
        return None
    try:
        herdr.tab_rename(tab, target)
    except HerdrError:
        return None
    if want is None:
        drop(attempt)
        return "restored"
    _save(attempt, {**rec, "set": want})
    return "renamed"
