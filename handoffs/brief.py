"""What a hand-off needs from a brief file: the attempt ID, the ACK line and the report path.

The briefs here start with `Attempt ID: <ID>` (multiagent skill, review-rounds template) and name the report under
an `Output:` heading, e.g. "- `~/handoffs/2026-11-07-x/REPORT.md`". Both can be overridden on the command line.
"""
import re
from pathlib import Path

ATTEMPT = re.compile(r"^\s*Attempt(?: ID)?\s*:\s*`?([A-Za-z0-9][A-Za-z0-9_.:-]*\.a\d+)`?",
                     re.IGNORECASE | re.MULTILINE)
ATTEMPT_LOOSE = re.compile(r"\b([A-Z][A-Z0-9-]{2,}-\d{8}(?:-[0-9A-Za-z]+)?\.a\d+)\b")
REPORT = re.compile(r"`?((?:~|/)[^\s`'\"]*?/[^\s`'\"/]*REPORT[^\s`'\"/]*\.md)`?")
REPORT_BARE = re.compile(r"`([^\s`/]*REPORT[^\s`/]*\.md)`")   # "`REPORT-a14.md` here": relative to the brief


def parse(text):
    m = ATTEMPT.search(text) or ATTEMPT_LOOSE.search(text)
    attempt = m.group(1) if m else None
    # Prefer a report path after an "Output" heading; otherwise the first REPORT*.md path anywhere.
    out_at = re.search(r"^\s*(?:#+\s*)?Output\s*:?\s*$", text, re.MULTILINE | re.IGNORECASE)
    report = None
    for chunk in ([text[out_at.end():]] if out_at else []) + [text]:
        r = REPORT.search(chunk) or REPORT_BARE.search(chunk)
        if r:
            report = r.group(1)
            break
    return {"attempt": attempt, "ack": f"ACK {attempt}" if attempt else None, "report": report}


def load(path):
    p = Path(path).expanduser()
    info = parse(p.read_text(encoding="utf-8", errors="replace"))
    info["brief"] = str(p.resolve())
    if info["report"] and not info["report"].startswith(("/", "~")):
        info["report"] = str(p.resolve().parent / info["report"])
    return info


def one_line_prompt(info):
    """The one-line prompt of the review-round template: brief path, attempt ID, ACK as first line of the reply."""
    return (f"Attempt ID: {info['attempt']}. Read the brief {info['brief']} and do what it says, within its limits. "
            f"The first line of your final reply must be exactly: {info['ack']}")
