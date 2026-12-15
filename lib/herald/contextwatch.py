"""Tell a session when its context is nearly full, once at each of two levels.

Upstream (benmross/herald 0424290, 3 Dec 2026) added a Claude PostToolUse hook
after two sessions died with "Prompt is too long" in the middle of long work
and the user had to have a brief reconstructed by hand. Here sessions run on
the OpenCode server, which compacts a full context into a summary by default,
so a session does not die; it loses detail at an unchosen moment instead, which
for long work is nearly as bad. A chat topic already starts a fresh session
between turns once a turn has used `engines.renewal_context_share` of the
window; what neither covers is one long turn filling up as it goes.

The engine adapter knows each step's context size (`session.step.ended`
carries the prompt's tokens) and calls `record()`. herald-mcp, which runs every
tool call a Herald session makes, calls `note()` after each one and appends
what it returns to the tool's result: the PostToolUse hook's
`additionalContext`, moved where the hooks went (docs/fork-plan.md, Decision
2). Each level is said once per session (state under $HERALD_HOME/run/context/),
and both sides fail open: an error means no note, never a failed tool call.
"""

from __future__ import annotations

import json
import pathlib
import re
import time

from . import config

DEFAULTS = {"warn": 0.80, "urgent": 0.92, "window_tokens": 1_000_000}
_ID = re.compile(r"[A-Za-z0-9_-]+")


def settings() -> dict:
    return {**DEFAULTS, **{k: v for k, v in (config.get("handoff", {}) or {}).items()
                           if not k.startswith("_")}}


def _dir() -> pathlib.Path:
    return config.HOME / "run" / "context"


def used_tokens(tokens: dict | None) -> int:
    """The prompt's size from an OpenCode TokenUsage: what the model read."""
    t = tokens or {}
    cache = t.get("cache") or {}
    return int(t.get("input") or 0) + int(cache.get("read") or 0) + int(cache.get("write") or 0)


def record(session_id: str | None, used: int, window: int | None) -> None:
    if not session_id or not _ID.fullmatch(session_id) or not used:
        return
    try:
        folder = _dir()
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f".{session_id}.tmp"
        tmp.write_text(json.dumps({"used": int(used), "window": window, "ts": time.time()}))
        tmp.replace(folder / f"{session_id}.json")
    except OSError:
        pass


def level(used: int, window: int, cfg: dict | None = None) -> str | None:
    cfg = cfg or settings()
    if used >= float(cfg["urgent"]) * window:
        return "urgent"
    if used >= float(cfg["warn"]) * window:
        return "warn"
    return None


def advice(level: str, used: int, window: int, chat: bool) -> str:
    pct = round(100 * used / window)
    head = (f"Context is {pct}% full ({used:,} of {window:,} tokens). When it fills, the "
            "OpenCode server compacts this session into a summary and the detail of what you "
            "have done so far is lost.")
    brief = ("write a brief for a successor to a file (what was asked, what is done and "
             "verified, what is left, open questions, files and branches, what not to repeat) "
             "and run `herald handoff --brief <file> --name <short-name>`")
    if chat:
        after = ("The work continues in a fresh session in this same conversation once this "
                 "turn ends.")
        if level == "urgent":
            return (f"{head} Hand off now: do not start new work. Record anything durable in the "
                    f"ledger, {brief}. {after} Then end this turn with one line telling the user.")
        return (f"{head} Finish the step in hand. If what is left is more than a little, record "
                f"anything durable in the ledger, {brief}. {after} If the rest is small, finish it "
                "instead; this conversation starts a fresh session after a turn this full anyway.")
    if level == "urgent":
        return (f"{head} Hand off now: do not start new work. Commit and push, record state in "
                f"the ledger, {brief}. Then say the successor's name in your final answer.")
    return (f"{head} Finish the step in hand, then hand off rather than starting something "
            f"large: commit and push, {brief}. If the remaining work is small enough to finish "
            "well inside the window, finish it instead.")


def note(session_id: str | None, *, chat: bool) -> str | None:
    """What to add to a tool result for this session now, or None."""
    if not session_id or not _ID.fullmatch(str(session_id)):
        return None
    try:
        folder = _dir()
        seen = json.loads((folder / f"{session_id}.json").read_text())
        cfg = settings()
        used = int(seen.get("used") or 0)
        window = int(seen.get("window") or cfg["window_tokens"])
        now = level(used, window, cfg)
        if now is None:
            return None
        said_path = folder / f"{session_id}.said"
        said = json.loads(said_path.read_text()) if said_path.exists() else []
        if now in said or (now == "warn" and "urgent" in said):
            return None
        said.append(now)
        said_path.write_text(json.dumps(said))
        return advice(now, used, window, chat)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def prune(days: int = 30) -> None:
    cutoff = time.time() - days * 86400
    try:
        for old in _dir().iterdir():
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError:
        pass
