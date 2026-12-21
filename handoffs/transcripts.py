"""Read an agent's own session file instead of its screen: the exact last reply (for the ACK), tokens, wall time,
model and, for Codex, the account limit with its reset time.

Claude Code: ~/.claude/projects/<cwd slug>/<session id>.jsonl (Herdr: `agent get` -> agent_session.value).
    last reply  = the text blocks of the last main-session `assistant` message (records sharing its message id are
                  joined; sidechain and subagent records never count). `user` records, which carry the hand-off
                  prompt and therefore the ACK text, are never a reply.
    tokens      = claude_usage(): the exact method of the multiagent skill's claude-session-usage.py (per message id
                  the largest counts, summed; peak context = max(input + cache_creation + cache_read) of one reply;
                  sidechains under <session id>/subagents/*.jsonl included). tests/test_transcripts.py runs that
                  script read-only on the fixture corpus in tests/fixtures/claude and compares every number.
Codex: ~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<session id>.jsonl
    last reply  = the last event_msg task_complete.last_agent_message (never a user_message)
    limit       = task_complete.error.codex_error_info == "usage_limit_exceeded", and the last token_count.rate_limits
                  (primary = 5 h window, secondary = 7 d window: used_percent, resets_at epoch)
    tokens      = the last token_count.info.total_token_usage; model/effort from the last turn_context
Antigravity CLI (agy): ~/.gemini/antigravity-cli/brain/<session id>/.system_generated/logs/transcript.jsonl
    last reply  = the last PLANNER_RESPONSE record with non-empty `content` (USER_INPUT/GENERIC never count)
    tokens      = summed input_tokens + cache_read_tokens and output_tokens across PLANNER_RESPONSE steps;
                  peak context = max(input_tokens + cache_read_tokens) of one step

Formats verified on this machine 2026-11-07 (Claude Code transcripts; Codex CLI 0.167.0 rollouts) and 2026-12-13
(Antigravity CLI 1.5.13). All are undocumented internals: every field is optional here. A missing or unreadable
transcript is "ACK unknown" in assess.py, never a screen read. CLAUDE_PROJECTS / CODEX_SESSIONS / AGY_BRAIN override
the roots (tests).
"""
import collections
import datetime as dt
import json
import os
from pathlib import Path


def _root(env, default):
    return Path(os.environ.get(env) or Path.home() / default)


PARSER = "handoffs.transcripts/2"


def _iter_json(path):
    """Every JSON object line, like claude-session-usage.py's `json.loads(line)` loop (bad lines skipped)."""
    try:
        f = open(path, encoding="utf-8", errors="replace")  # noqa: SIM115 - closed by the `with` below
    except OSError:
        return
    with f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def _ts(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


# ---- locating files -----------------------------------------------------------------------------------------------

def _valid_session(s):
    return isinstance(s, str) and bool(s) and s not in (".", "..") and not any(c in s for c in "/\\\0*?[]")


def _inside_file(path, root):
    try:
        return path.is_file() and path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def claude_file(session_id, cwd=None):
    if not _valid_session(session_id):
        return None
    root = _root("CLAUDE_PROJECTS", ".claude/projects")
    if cwd:   # Claude's slug: every non-alphanumeric character becomes "-"
        slug = "".join(c if c.isalnum() else "-" for c in str(cwd))
        p = root / slug / f"{session_id}.jsonl"
        if _inside_file(p, root):
            return p
    hits = sorted(root.glob(f"*/{session_id}.jsonl"))
    return next((p for p in hits if _inside_file(p, root)), None)


def codex_file(session_id=None, cwd=None, since=None):
    """By session id (rollout file name ends with it); else the newest rollout whose session_meta cwd matches and
    that started at or after `since` (a hand-off's start time) [fallback: Herdr may not report Codex sessions]."""
    root = _root("CODEX_SESSIONS", ".codex/sessions")
    if session_id is not None:
        if not _valid_session(session_id):
            return None
        hits = sorted(root.glob(f"*/*/*/rollout-*{session_id}.jsonl"))
        return next((p for p in reversed(hits) if _inside_file(p, root)), None)
    if not cwd:
        return None
    since_dt = _ts(since) if since else None
    for p in sorted((p for p in root.glob("*/*/*/rollout-*.jsonl") if _inside_file(p, root)), key=lambda p: p.stat().st_mtime, reverse=True)[:40]:
        meta = next(_iter_json(p), {})
        pl = meta.get("payload") or {}
        if meta.get("type") != "session_meta" or str(pl.get("cwd")) != str(cwd):
            continue
        t = _ts(pl.get("timestamp") or meta.get("timestamp"))
        if since and (not since_dt or not t or (since_dt - t).total_seconds() > 120):
            continue
        return p
    return None


def agy_file(session_id=None):
    """Antigravity CLI transcript by conversation id under AGY_BRAIN (~/.gemini/antigravity-cli/brain)."""
    if not _valid_session(session_id):
        return None
    root = _root("AGY_BRAIN", ".gemini/antigravity-cli/brain")
    p = root / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    return p if _inside_file(p, root) else None


# ---- reading ------------------------------------------------------------------------------------------------------

def claude_files(path):
    path = Path(path)
    sub = path.parent / path.stem / "subagents"
    return [path] + (sorted(sub.glob("*.jsonl")) if sub.is_dir() else [])


def claude_usage(path):
    """The numbers claude-session-usage.py prints, computed the same way: files, replies (distinct message ids with
    usage), models per reply, summed per-message maxima, peak context, first and last user/assistant timestamp."""
    files = claude_files(path)
    per, models, stamps = {}, {}, []
    for f in files:
        for r in _iter_json(f):
            if r.get("timestamp") and r.get("type") in ("user", "assistant"):
                stamps.append(r["timestamp"])
            m = r.get("message") or {}
            u = m.get("usage") if isinstance(m, dict) else None
            if r.get("type") != "assistant" or not u:
                continue
            mid = m.get("id") or r.get("uuid")
            cur = per.setdefault(mid, collections.Counter())
            models[mid] = m.get("model", "?")
            for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
                cur[k] = max(cur[k], u.get(k) or 0)
    tot = collections.Counter()
    for c in per.values():
        tot.update(c)
    ctx = [c["input_tokens"] + c["cache_creation_input_tokens"] + c["cache_read_input_tokens"] for c in per.values()]
    t = sorted(filter(None, map(_ts, stamps)))
    return {"files": len(files), "replies": len(per), "models": dict(collections.Counter(models.values())),
            "totals": dict(tot), "peak_context": max(ctx, default=0), "first": t[0] if t else None,
            "last": t[-1] if t else None}


def _claude_last_reply(path):
    """(reply, model): the last main-session assistant message that has text, all its text blocks joined."""
    last, last_id, model = None, None, None
    for r in _iter_json(path):
        if r.get("type") != "assistant" or r.get("isSidechain"):
            continue
        m = r.get("message")
        if not isinstance(m, dict):
            continue
        text = "\n".join(c.get("text", "") for c in m.get("content") or []
                         if isinstance(c, dict) and c.get("type") == "text").strip()
        if not text:
            continue
        mid = m.get("id") or r.get("uuid")
        if last is not None and mid is not None and mid == last_id:
            last = {"text": (last["text"] + "\n" + text).strip(), "t": r.get("timestamp") or last["t"]}
        else:
            last = {"text": text, "t": r.get("timestamp")}
        last_id, model = mid, m.get("model") or model
    return last, model


def claude(path):
    path = Path(path)
    u = claude_usage(path)
    last, model = _claude_last_reply(path)
    tot = collections.Counter(u["totals"])
    t0, t1 = u["first"], u["last"]
    return {
        "agent": "claude", "file": str(path), "parser": PARSER, "model": model, "last_reply": last,
        "replies": u["replies"], "output_tokens": tot["output_tokens"],
        "input_tokens": tot["input_tokens"] + tot["cache_creation_input_tokens"] + tot["cache_read_input_tokens"],
        "peak_context": u["peak_context"],
        "started": t0.isoformat() if t0 else None, "ended": t1.isoformat() if t1 else None,
        "wall_s": round((t1 - t0).total_seconds()) if t0 and t1 else 0,
        "limit": None, "error": None,
    }


def codex(path):
    path = Path(path)
    last = err = tokens = limits = model = effort = started = None
    ended = None
    for r in _iter_json(path):
        p = r.get("payload") or {}
        typ = p.get("type") if r.get("type") == "event_msg" else r.get("type")
        ended = r.get("timestamp") or ended
        if r.get("type") == "session_meta":
            started = p.get("timestamp") or r.get("timestamp")
        elif r.get("type") == "turn_context":
            model, effort = p.get("model") or model, p.get("effort") or effort
        elif typ == "token_count":
            info = p.get("info") or {}
            tokens = info.get("total_token_usage") or tokens
            limits = p.get("rate_limits") or limits
            if info.get("model_context_window"):
                tokens = dict(tokens or {}, context_window=info["model_context_window"])
        elif typ == "task_complete":
            e = p.get("error")
            if p.get("last_agent_message"):
                last, err = {"text": p["last_agent_message"], "t": r.get("timestamp")}, None
            elif e:
                err = {"kind": (e or {}).get("codex_error_info"), "message": (e or {}).get("message"),
                       "t": r.get("timestamp")}
    lim = None
    if limits:
        lim = {}
        for key, name in (("primary", "5h"), ("secondary", "7d")):
            w = limits.get(key) or {}
            if w:
                lim[name] = {"used_percent": w.get("used_percent"), "resets_at": w.get("resets_at"),
                             "window_minutes": w.get("window_minutes")}
    t0, t1 = _ts(started), _ts(ended)
    return {
        "agent": "codex", "file": str(path), "parser": PARSER, "model": model and (f"{model} {effort}" if effort else model),
        "last_reply": last, "replies": None,
        "output_tokens": (tokens or {}).get("output_tokens", 0),
        "input_tokens": (tokens or {}).get("input_tokens", 0),
        "cached_input_tokens": (tokens or {}).get("cached_input_tokens", 0),
        "peak_context": None, "context_window": (tokens or {}).get("context_window"),
        "started": t0.isoformat() if t0 else None, "ended": t1.isoformat() if t1 else None,
        "wall_s": round((t1 - t0).total_seconds()) if t0 and t1 else 0,
        "limit": lim, "error": err,
    }


def _ival(v):
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return int(v)
    return 0


def agy(path):
    """Read an Antigravity CLI transcript.jsonl: last PLANNER_RESPONSE text, summed tokens, peak context and wall time."""
    path = Path(path)
    last = model = None
    replies = total_in = total_out = peak = 0
    stamps = []
    for r in _iter_json(path):
        typ = r.get("type")
        if r.get("created_at") and typ in ("USER_INPUT", "PLANNER_RESPONSE"):
            stamps.append(r["created_at"])
        if typ != "PLANNER_RESPONSE":
            continue
        replies += 1
        if r.get("model"):
            model = r["model"]
        inp = _ival(r.get("input_tokens"))
        cache = _ival(r.get("cache_read_tokens"))
        out = _ival(r.get("output_tokens"))
        total_in += inp + cache
        total_out += out
        peak = max(peak, inp + cache)
        raw = r.get("content")
        text = raw.strip() if isinstance(raw, str) else ""
        if text:
            last = {"text": text, "t": r.get("created_at")}
    t = sorted(filter(None, map(_ts, stamps)))
    t0, t1 = (t[0], t[-1]) if t else (None, None)
    return {
        "agent": "agy", "file": str(path), "parser": PARSER, "model": model, "last_reply": last,
        "replies": replies, "output_tokens": total_out, "input_tokens": total_in, "peak_context": peak,
        "started": t0.isoformat() if t0 else None, "ended": t1.isoformat() if t1 else None,
        "wall_s": round((t1 - t0).total_seconds()) if t0 and t1 else 0,
        "limit": None, "error": None,
    }


def parse_for_kind(kind, path):
    if kind == "claude":
        return claude(path)
    if kind == "agy":
        return agy(path)
    return codex(path)


def locate(agent_info, since=None):
    """The transcript file of a Herdr agent record (agent get/list), or None."""
    kind = (agent_info or {}).get("agent")
    sess = ((agent_info or {}).get("agent_session") or {}).get("value")
    cwd = (agent_info or {}).get("cwd")
    if kind == "claude":
        return claude_file(sess, cwd)
    if kind == "codex":
        return codex_file(sess, cwd, since)
    if kind == "agy":
        return agy_file(sess)
    return None


def for_agent(agent_info, since=None):
    """Transcript summary for a Herdr agent record (agent get/list), or None when no file is found."""
    f = locate(agent_info, since)
    if f is None:
        return None
    return parse_for_kind((agent_info or {}).get("agent"), f)


def limit_hit(info, now=None):
    """(window, resets_at) when Codex stopped on its usage limit or a window is at 100 %; else None."""
    if not info:
        return None
    now = now or dt.datetime.now().timestamp()
    lim = info.get("limit") or {}
    full = [(w, v.get("resets_at")) for w, v in lim.items()
            if (v.get("used_percent") or 0) >= 100 and (v.get("resets_at") or 0) > now]
    if (info.get("error") or {}).get("kind") == "usage_limit_exceeded":
        return full[0] if full else ("limit", max((v.get("resets_at") or 0 for v in lim.values()), default=None))
    return full[0] if full else None
