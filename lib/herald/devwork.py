"""`herald dev` and `herald homelab`: work Herald hands to sessions that have
the access Herald must not have, after the owner's 👍.

Herald's own sessions are locked down: their tools run in Herald's container
with a scrubbed environment, and they never see the OpenCode password, the
GitHub key or the cluster. Some work needs exactly those: a change to Herald's
own code (pushed to its repository) or to the homelab cluster. So a session,
or Angad in chat, *files a request*:

    herald dev "fix the Matrix reconnect backoff"
    herald homelab "raise Herald's memory limit to 3Gi"
    /dev ... and /homelab ... in chat

Filing writes an approval row (kind `dev.request` or `homelab.request`) and
nothing else: no chat, no OpenCode, no credentials, so it works from
herald-mcp's scrubbed shell. The chat bridge notices it, posts the card in
the conversation it came from (with the target, who asked, and the request
verbatim), and runs it only when **the owner reacts 👍 to that card**. 👎
rejects it. A text "yes", a code reply or a quote does not count for these two
kinds: approving one has to be a deliberate act on the card itself. Cards and
requests expire after 24 hours. One 👍 is one run: the approval is consumed
atomically by `red.execute`, which records the action.

The run happens in the bridge (the only process with the OpenCode password),
through `think.delegate`: a long-lived OpenCode session per target, at

    dev       /data/work                 the vibe-herald checkout is /data/work/vibe-herald
    homelab   /data/ops/homelab          cloned on first use from homelab.repo

with the server's normal permissions and model claude-agent/opus, the prompt
queued if the session is busy. The session ids are kept in chat_state
(`devwork.<target>.session`), so every request to a target continues the
same session; `/dev new` (or `herald dev --new`) starts a fresh one. Herald
does not reuse the coordinator session that built it: that is a person's
working session, and a queued request would land in the middle of its work.

When the session is idle again, the bridge posts its final message (trimmed,
with links removed if it is long) and any commit hashes it mentions as a reply
to the card. A failure (session error, usage limit, a run still going after
eight hours) is reported the same way. A run in progress when the bridge
restarts is picked up again from chat_state.
"""

from __future__ import annotations

import json
import re
import time

from . import approvals, config, db

KINDS = {"dev": "dev.request", "homelab": "homelab.request"}
TTL = 24 * 3600
REPORT_LIMIT = 1500

DEFAULTS = {
    "dev": {"location": "/data/work", "title": "Herald dev",
            "preface": ("Requests here come from Herald (Angad's assistant), approved by Angad "
                        "with a 👍 in chat. The vibe-herald checkout is /data/work/vibe-herald; "
                        "read its docs/fork-plan.md first. Commit, push, and say which commits "
                        "you made.")},
    "homelab": {"location": "/data/ops/homelab", "title": "Herald homelab",
                "repo": "git@codeberg.org:tendulkar/homelab.git",
                "preface": ("Read AGENTS.md and README.md in this repo first and follow them; "
                            "stop and report when something needs a human.")},
}


def setting(target: str, key: str):
    value = config.get(f"devwork.{target}.{key}")
    return DEFAULTS[target].get(key) if value in (None, "") else value


def kind_of(target: str) -> str:
    if target not in KINDS:
        raise ValueError(f"unknown target {target!r} (dev or homelab)")
    return KINDS[target]


def target_of(kind: str) -> str | None:
    return next((t for t, k in KINDS.items() if k == kind), None)


# --------------------------------------------------------------------------
# Filing (any process; no credentials)
# --------------------------------------------------------------------------

def file(target: str, request: str, *, asker: str, topic: str | None = None,
         new_session: bool = False) -> int:
    """File a request. Returns the approval id. The bridge posts the card."""
    from . import private  # noqa: PLC0415
    private.refuse(f"herald {target}")
    request = (request or "").strip()
    if not request:
        raise ValueError(f"herald {target} needs the request text")
    if len(request) > 6000:
        raise ValueError("the request is longer than 6000 characters; put the detail in a file "
                         "Herald can read and refer to it")
    payload = {"target": target, "request": request, "asker": asker, "topic": topic,
               "new_session": bool(new_session), "filed": time.time(), "expires": time.time() + TTL}
    return approvals.request(actor=asker, kind=kind_of(target), target=target,
                             summary=f"{target}: {request.splitlines()[0][:120]}", payload=payload)


def asker_from_env() -> str:
    """Who is asking, for the card: a chat turn's session, a cycle, or a terminal."""
    import os  # noqa: PLC0415
    sid = os.environ.get("HERALD_OPENCODE_SESSION")
    topic = os.environ.get("HERALD_CHAT_TOPIC")
    actor = os.environ.get("HERALD_ACTOR")
    if sid:
        return f"a Herald session ({sid}" + (f", in {topic})" if topic else ")")
    if actor:
        return f"Herald ({actor})"
    return "someone at Herald's terminal"


def render(p: dict) -> str:
    target = p.get("target", "?")
    where = ("Herald's own code (vibe-herald), with push access" if target == "dev"
             else "the homelab cluster and its repository")
    lines = [f"Run this in the {target} session? It works on {where}.", "",
             f"Asked by: {p.get('asker') or 'unknown'}"]
    if p.get("new_session"):
        lines.append("In a new session (the previous one's context is not carried over).")
    lines += ["", "Request, verbatim:", "", p.get("request", ""), "",
              "React 👍 to run it, 👎 to reject. Only a reaction counts; "
              "a typed yes does not. Expires in 24 hours."]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Running (the bridge only, inside red.execute)
# --------------------------------------------------------------------------

def _state_key(target: str) -> str:
    return f"devwork.{target}.session"


def session_id(target: str) -> str | None:
    from .chat import state  # noqa: PLC0415
    return state.get(_state_key(target))


def _ensure_location(target: str) -> None:
    """Homelab: clone the repository on the OpenCode server the first time."""
    if target != "homelab":
        return
    from . import opencode as oc  # noqa: PLC0415
    location = setting(target, "location")
    repo = setting(target, "repo")
    client = oc.Client()
    parent = location.rstrip("/").rsplit("/", 1)[0] or "/"
    q = _shq
    code, out = client.run_shell(
        f"if [ ! -d {q(location)}/.git ]; then mkdir -p {q(parent)} && "
        f"git clone {q(repo)} {q(location)}; fi && git -C {q(location)} rev-parse --short HEAD",
        directory="/data" if parent.startswith("/data") else "/", timeout=600)
    if code != 0:
        raise RuntimeError(f"could not prepare {location} on the OpenCode server: {out.strip()[-300:]}")


def _shq(s: str) -> str:
    import shlex  # noqa: PLC0415
    return shlex.quote(str(s))


def run(p: dict, *, approval_id: int | None = None) -> dict:
    """Send the approved request and wait for the session to finish."""
    from . import think  # noqa: PLC0415
    from .chat import state  # noqa: PLC0415
    target = p["target"]
    kind_of(target)
    _ensure_location(target)
    sid = None if p.get("new_session") else session_id(target)
    first_use = sid is None
    text = p["request"]
    if first_use:
        text = setting(target, "preface") + "\n\n---\n\n" + text

    def on_session(s):
        state.put(_state_key(target), s)

    def on_sent(s, message_id):
        pending = state.get("devwork.pending") or {}
        pending[str(approval_id)] = {"session": s, "first": message_id, "topic": p.get("topic"),
                                     "card": p.get("card_message"), "target": target}
        state.put("devwork.pending", pending)

    result = think.delegate(text, location=setting(target, "location"), session_id=sid,
                            title=setting(target, "title"),
                            model=config.get(f"devwork.{target}.model") or "claude-agent/opus",
                            label=f"{target}:{approval_id}", on_session=on_session, on_sent=on_sent)
    _forget_pending(approval_id)
    return result


def _forget_pending(approval_id) -> None:
    from .chat import state  # noqa: PLC0415
    pending = state.get("devwork.pending") or {}
    if pending.pop(str(approval_id), None) is not None:
        state.put("devwork.pending", pending)


def pending_runs() -> dict:
    from .chat import state  # noqa: PLC0415
    return state.get("devwork.pending") or {}


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

_URL = re.compile(r"https?://\S+|\[([^\]]+)\]\([^)]+\)")
_HASH = re.compile(r"(?<![0-9a-fA-F])([0-9a-f]{7,40})(?![0-9a-fA-F])")


def commits(text: str) -> list[str]:
    """Commit hashes a report mentions: hex runs of 7 to 40 with both a
    letter and a digit (so plain numbers and words are left alone)."""
    out = []
    for h in _HASH.findall(text or ""):
        if re.search(r"[a-f]", h) and re.search(r"\d", h) and h not in out:
            out.append(h)
    return out[:20]


def summarize(text: str, limit: int = REPORT_LIMIT) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    plain = _URL.sub(lambda m: m.group(1) or "(link)", text)
    paras = [x.strip() for x in re.split(r"\n\s*\n", plain) if x.strip()]
    out = ""
    for para in paras:
        if len(out) + len(para) + 2 > limit:
            break
        out += ("\n\n" if out else "") + para
    if not out:
        out = plain[:limit].rsplit(" ", 1)[0]
    return out + "\n\n[... trimmed; the whole reply is in the OpenCode session]"


def report(p: dict, result: dict) -> str:
    target = p.get("target", "?")
    sid = result.get("session_id") or "?"
    if result.get("ok"):
        body = summarize(result.get("text") or "(no reply text)")
        hashes = commits(result.get("text") or "")
        tail = f"\n\nCommits: {', '.join(hashes)}" if hashes else ""
        return f"{target} finished (session {sid}):\n\n{body}{tail}"
    why = result.get("error") or "unknown error"
    if result.get("rate_limited"):
        why = "the Claude usage limit was hit: " + why
    partial = summarize(result.get("text") or "", 600)
    return (f"{target} did not finish (session {sid}): {why}"
            + (f"\n\nWhat it said last:\n\n{partial}" if partial else ""))


def card_for(approval_id: int) -> dict | None:
    """The chat card posted for a request, if any."""
    from .chat import cards  # noqa: PLC0415
    with db.session() as con:
        row = con.execute("SELECT id FROM chat_cards WHERE options LIKE ? ORDER BY id DESC LIMIT 1",
                          (f'%"react-approve:{approval_id}"%',)).fetchone()
    return cards.get(row["id"]) if row else None


def unposted() -> list[dict]:
    """Pending dev/homelab approvals that have no card yet."""
    rows = db.query("SELECT * FROM approvals WHERE state = ? AND kind IN (?, ?) ORDER BY id",
                    (approvals.PENDING, *KINDS.values()))
    return [dict(r) for r in rows if card_for(r["id"]) is None]


def expire_old(now: float | None = None) -> int:
    now = time.time() if now is None else now
    n = 0
    for r in db.query("SELECT id, payload FROM approvals WHERE state = ? AND kind IN (?, ?)",
                      (approvals.PENDING, *KINDS.values())):
        p = json.loads(r["payload"] or "{}")
        if p.get("expires", now + 1) <= now:
            with db.session() as con:
                n += con.execute("UPDATE approvals SET state=? WHERE id=? AND state=?",
                                 (approvals.EXPIRED, r["id"], approvals.PENDING)).rowcount
    return n
