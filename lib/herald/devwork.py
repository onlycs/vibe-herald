"""`herald dev`, `herald homelab` and `herald agent`: work Herald hands to
sessions that have the access Herald must not have, after the owner's 👍.

Herald's own sessions are locked down: their tools run in Herald's container
with a scrubbed environment, and they never see the OpenCode password, the
GitHub key or the cluster. Some work needs exactly those: a change to Herald's
own code (pushed to its repository) or to the homelab cluster. So a session,
or Angad in chat, *files a request*:

    herald dev "fix the Matrix reconnect backoff"
    herald homelab "raise Herald's memory limit to 3Gi"
    /dev ... and /homelab ... in chat
    herald agent followup 12 "also add a test for the retry"

Filing writes an approval row (kind `dev.request`, `homelab.request` or
`agent.followup`) and nothing else: no chat, no OpenCode, no credentials, so it
works from herald-mcp's scrubbed shell. The chat bridge notices it, posts the
card in the conversation it came from (the target, who asked, the prompt
verbatim), and accepts it only when **the owner reacts 👍 to that card**. 👎
rejects it. A text "yes", a code reply or a quote does not count for these
kinds. Cards and requests expire after 24 hours. One 👍 is one prompt: the
approval is consumed atomically by `red.execute`, which records the action.
Every prompt an agent session receives has had its own 👍.

**The queue.** An approved prompt becomes a row in `agent_runs`, state
`queued`. The bridge (the only process with the OpenCode password) runs one
row per target at a time, oldest approval first (`pump`), so a request or
follow-up approved while its target is busy waits its turn and is delivered
when the previous one is finished. `herald agent cancel <id>` withdraws a
queued row before it starts.

**Sessions.** A request continues the target's long-lived session
(`chat_state` `devwork.<target>.session`; a request filed with `--new` starts
a fresh one), at

    dev       /data/work                 the vibe-herald checkout is /data/work/vibe-herald
    homelab   /data/ops/homelab          cloned on first use from homelab.repo

with the server's normal permissions and model claude-agent/opus. A follow-up
goes into the session of the run it follows, whichever that is. Herald does not
reuse the coordinator session that built it: that is a person's working
session, and a queued prompt would land in the middle of its work.

**While it runs** the bridge records the session's last activity and the end
of its transcript (`refresh`) every few seconds, for `herald agent status` and
`herald agent report`. `herald agent interrupt <id>` (no tap: stopping work is
safe) asks the bridge to abort the running turn; the bridge does it, says so in
chat and logs it to `actions`.

**When it finishes** the whole final reply, the error and the transcript tail
are kept in the row (`herald agent report <id>`). The bridge posts a trimmed
copy (links removed if it is long) and any commit hashes it mentions as a reply
to the card, then wakes a Herald turn in the conversation the prompt came from
so it can check the result and propose a follow-up without waiting for Angad
to write. A failure (session error, usage limit, a run still going after eight
hours, an interrupt) is reported the same way. A run in progress when the
bridge restarts is collected again from its row.
"""

from __future__ import annotations

import collections
import json
import re
import threading
import time

from . import approvals, config, db

KINDS = {"dev": "dev.request", "homelab": "homelab.request"}
FOLLOWUP = "agent.followup"
ALL_KINDS = (*KINDS.values(), FOLLOWUP)
TTL = 24 * 3600
REPORT_LIMIT = 1500
TAIL_LIMIT = 6000
FINISHED = ("done", "failed", "interrupted", "cancelled", "refused")
ASK_BANNER = "READ-ONLY question: answer it, change nothing, even if asked to."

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

def _check_text(text: str, what: str) -> str:
    text = (text or "").strip()
    if not text:
        raise ValueError(f"{what} needs the prompt text")
    if len(text) > 6000:
        raise ValueError("the prompt is longer than 6000 characters; put the detail in a file "
                         "the session can read and refer to it")
    return text


def file(target: str, request: str, *, asker: str, topic: str | None = None,
         new_session: bool = False) -> int:
    """File a request. Returns the approval id. The bridge posts the card."""
    from . import private  # noqa: PLC0415
    private.refuse(f"herald {target}")
    request = _check_text(request, f"herald {target}")
    payload = {"target": target, "request": request, "asker": asker, "topic": topic,
               "new_session": bool(new_session), "filed": time.time(), "expires": time.time() + TTL}
    return approvals.request(actor=asker, kind=kind_of(target), target=target,
                             summary=f"{target}: {request.splitlines()[0][:120]}", payload=payload)


def file_followup(run_id: int, text: str, *, asker: str, topic: str | None = None) -> int:
    """File a follow-up prompt into the session of run `run_id`. Returns the
    approval id; the bridge posts its 👍 card and queues it once approved."""
    from . import private  # noqa: PLC0415
    private.refuse("herald agent followup")
    parent = get(run_id)
    if parent is None:
        raise ValueError(f"no agent run #{run_id}; `herald agent status` lists them")
    text = _check_text(text, "herald agent followup")
    target = parent["target"]
    payload = {"target": target, "request": text, "parent": parent["id"],
               "session": parent.get("session_id"), "asker": asker,
               "topic": topic or parent.get("topic"), "filed": time.time(), "expires": time.time() + TTL}
    return approvals.request(actor=asker, kind=FOLLOWUP, target=target,
                             summary=f"{target} follow-up to #{parent['id']}: {text.splitlines()[0][:100]}",
                             payload=payload)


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
    if p.get("parent"):
        parent = get(int(p["parent"])) or {}
        busy = running(target)
        lines = [f"Send this follow-up to the {target} session? It works on {where}.", "",
                 f"It continues #{p['parent']} ({_first_line(parent.get('text'))}), "
                 f"session {p.get('session') or parent.get('session_id') or 'not started yet'}.",
                 f"Asked by: {p.get('asker') or 'unknown'}"]
        if busy:
            lines.append(f"The {target} session is busy with #{busy['id']}; this waits its turn.")
    else:
        lines = [f"Run this in the {target} session? It works on {where}.", "",
                 f"Asked by: {p.get('asker') or 'unknown'}"]
        if p.get("new_session"):
            lines.append("In a new session (the previous one's context is not carried over).")
    lines += ["", "Prompt, verbatim:" if p.get("parent") else "Request, verbatim:", "",
              p.get("request", ""), "",
              "React 👍 to run it, 👎 to reject. Only a reaction counts; "
              "a typed yes does not. Expires in 24 hours."]
    return "\n".join(lines)


def token_fields(p: dict) -> dict:
    """What an approval token is bound to, from a card payload: the target,
    request or follow-up, the session a follow-up goes into, whether a
    request starts a new session, and the exact prompt text."""
    followup = bool(p.get("parent"))
    return {"target": p["target"], "kind": "followup" if followup else "request",
            "session": (p.get("session") or None) if followup else None,
            "new_session": bool(p.get("new_session")) and not followup, "text": p.get("request") or ""}


def _first_line(text: str | None, n: int = 70) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line if len(line) <= n else line[:n - 1] + "…"


# --------------------------------------------------------------------------
# The queue (rows in agent_runs; read anywhere, run by the bridge)
# --------------------------------------------------------------------------

def _row(r) -> dict | None:
    return dict(r) if r is not None else None


def get(run_id: int) -> dict | None:
    with db.session() as con:
        return _row(con.execute("SELECT * FROM agent_runs WHERE id=?", (int(run_id),)).fetchone())


def running(target: str) -> dict | None:
    with db.session() as con:
        return _row(con.execute("SELECT * FROM agent_runs WHERE target=? AND state='running' "
                                "ORDER BY started_at LIMIT 1", (target,)).fetchone())


def queued(target: str | None = None) -> list[dict]:
    q = "SELECT * FROM agent_runs WHERE state='queued'" + (" AND target=?" if target else "")
    with db.session() as con:
        return [dict(r) for r in con.execute(q + " ORDER BY queued_at, id", (target,) if target else ())]


def enqueue(p: dict, approval_id: int) -> dict:
    """An approved prompt joins its target's queue. Idempotent per approval."""
    target = p["target"]
    kind_of(target)
    with db.session() as con:
        con.execute(
            "INSERT OR IGNORE INTO agent_runs (id, target, kind, parent, session_id, new_session, text,"
            " asker, topic, card_message, state, queued_at, token, token_expiry)"
            " VALUES (?,?,?,?,?,?,?,?,?,?, 'queued', ?, ?, ?)",
            (int(approval_id), target, "followup" if p.get("parent") else "request", p.get("parent"),
             p.get("session") if p.get("parent") else None, int(bool(p.get("new_session"))),
             p["request"], p.get("asker"), p.get("topic"), p.get("card_message"), time.time(),
             p.get("token"), p.get("token_expiry")))
        con.commit()
    return get(approval_id)


def _update(run_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.session() as con:
        con.execute(f"UPDATE agent_runs SET {cols} WHERE id=?", (*fields.values(), int(run_id)))
        con.commit()


def claim_next(target: str) -> dict | None:
    """Start the oldest queued row of a target, if nothing of it is running."""
    with db.session() as con:
        if con.execute("SELECT 1 FROM agent_runs WHERE target=? AND state='running'", (target,)).fetchone():
            return None
        row = con.execute("SELECT id FROM agent_runs WHERE target=? AND state='queued' "
                          "ORDER BY queued_at, id LIMIT 1", (target,)).fetchone()
        if row is None:
            return None
        now = time.time()
        won = con.execute("UPDATE agent_runs SET state='running', started_at=?, last_activity=? "
                          "WHERE id=? AND state='queued'", (now, now, row["id"])).rowcount
        con.commit()
    return get(row["id"]) if won else None


def cancel(run_id: int, *, by: str) -> dict:
    """Withdraw a queued row before it starts. Raises ValueError otherwise."""
    with db.session() as con:
        won = con.execute("UPDATE agent_runs SET state='cancelled', cancel_by=?, finished_at=? "
                          "WHERE id=? AND state='queued'", (by, time.time(), int(run_id))).rowcount
        if won:
            row = dict(con.execute("SELECT * FROM agent_runs WHERE id=?", (int(run_id),)).fetchone())
            db.record_action(con, actor=by, tier="amber", kind="agent.cancel", target=row["target"],
                             summary=f"cancelled queued {row['target']} #{run_id} before it started: "
                                     f"{_first_line(row['text'])}", ref=f"agent:{run_id}")
        con.commit()
    if not won:
        row = get(run_id)
        if row is None:
            raise ValueError(f"no agent run #{run_id}")
        hint = " (`herald agent interrupt` stops a running one)" if row["state"] == "running" else ""
        raise ValueError(f"#{run_id} is {row['state']}, not queued; only a queued prompt can be cancelled{hint}")
    return row


def request_interrupt(run_id: int, *, by: str) -> dict:
    """Ask the bridge to abort run `run_id`'s turn. Raises ValueError unless it runs."""
    with db.session() as con:
        won = con.execute("UPDATE agent_runs SET interrupt_at=?, interrupt_by=? "
                          "WHERE id=? AND state='running' AND interrupt_at IS NULL",
                          (time.time(), by, int(run_id))).rowcount
        con.commit()
    row = get(run_id)
    if row is None:
        raise ValueError(f"no agent run #{run_id}")
    if not won and not (row["state"] == "running" and row["interrupt_at"]):
        hint = " (`herald agent cancel` withdraws a queued one)" if row["state"] == "queued" else ""
        raise ValueError(f"#{run_id} is {row['state']}, not running{hint}")
    return row


# --------------------------------------------------------------------------
# Status and reports (any process)
# --------------------------------------------------------------------------

def status() -> list[dict]:
    """One entry per session that is known, running or waited on."""
    from .chat import state  # noqa: PLC0415
    out: list[dict] = []
    with db.session() as con:
        active = [dict(r) for r in con.execute(
            "SELECT * FROM agent_runs WHERE state IN ('running','queued') ORDER BY queued_at, id")]
    for target in KINDS:
        rows = [r for r in active if r["target"] == target]
        run = next((r for r in rows if r["state"] == "running"), None)
        waiting = [r for r in rows if r["state"] == "queued"]
        current = state.get(_state_key(target))
        out.append({
            "target": target,
            "session": (run or {}).get("session_id") or current,
            "current_session": current,
            "state": "running" if run else ("queued" if waiting else "idle"),
            "run": run,
            "queue": waiting,
        })
    return out


def recent(limit: int = 5) -> list[dict]:
    with db.session() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM agent_runs WHERE state IN ('done','failed','interrupted','cancelled','refused') "
            "ORDER BY COALESCE(finished_at, queued_at) DESC LIMIT ?", (limit,))]


# --------------------------------------------------------------------------
# Running (the chat bridge only)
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


def run(p: dict, *, approval_id: int | None = None, row: dict | None = None) -> dict:
    """Send one prompt and wait for its session to finish. `p` holds target,
    request and, for a follow-up, parent/session. Used by `pump`."""
    from . import think  # noqa: PLC0415
    from .chat import state  # noqa: PLC0415
    from . import agenttoken  # noqa: PLC0415
    target = p["target"]
    kind_of(target)
    followup = bool(p.get("parent"))
    # The gate: checked here, in code, before anything reaches OpenCode. The
    # token was minted by the bridge when the owner's 👍 was recorded, over
    # exactly this approval, target, session and text (lib/herald/agenttoken.py).
    if approval_id is None:
        raise agenttoken.TokenError("a write prompt needs its approval id")
    agenttoken.check(approval_id, p.get("token"), **token_fields(p))
    agenttoken.consume(approval_id)
    _ensure_location(target)
    if followup:
        sid = p.get("session") or (get(int(p["parent"])) or {}).get("session_id")
        if not sid:
            return {"ok": False, "session_id": None, "text": "", "rate_limited": False,
                    "error": f"#{p['parent']} has no session yet, so there is nothing to follow up in"}
        if not write_session_ok(target, sid):
            raise agenttoken.TokenError(f"session {sid} is not one of Herald's {target} sessions")
    else:
        sid = None if p.get("new_session") else session_id(target)
        if sid and not write_session_ok(target, sid):
            sid = None             # the recorded session is not a Herald write session: start afresh
    text = p["request"]
    if sid is None:
        text = setting(target, "preface") + "\n\n---\n\n" + text

    def on_session(s):
        if not followup:
            state.put(_state_key(target), s)
        if approval_id is not None:
            _update(approval_id, session_id=s)

    def on_sent(s, message_id):
        if approval_id is not None:
            _update(approval_id, session_id=s, first_message=message_id, last_activity=time.time())

    return think.delegate(text, location=setting(target, "location"), session_id=sid,
                          title=setting(target, "title"),
                          model=config.get(f"devwork.{target}.model") or "claude-agent/opus",
                          label=f"{target}:{approval_id}", on_session=on_session, on_sent=on_sent)


_pump_locks: dict[str, threading.Lock] = collections.defaultdict(threading.Lock)


def pump(target: str, *, on_finished=None) -> int:
    """Run the target's queue until it is empty: a row left running by a
    restart is collected first, then queued rows one at a time, oldest first.
    One pump per target per process; a second call returns at once. Returns
    how many rows it finished. `on_finished(row, result)` is called after each
    (the bridge posts the report and wakes a turn)."""
    lock = _pump_locks[target]
    done = 0
    while lock.acquire(blocking=False):
        try:
            while True:
                row = running(target) or claim_next(target)
                if row is None:
                    break
                result = _execute(row)
                row = finish(row, result)
                done += 1
                if on_finished:
                    try:
                        on_finished(row, result)
                    except Exception as exc:  # noqa: BLE001 -- the queue goes on
                        import sys  # noqa: PLC0415
                        print(f"devwork: reporting #{row['id']} failed: {exc}", file=sys.stderr)
        finally:
            lock.release()
        # Something queued between the last look and the release goes now.
        if not queued(target) or running(target):
            break
    return done


def pumping(target: str) -> bool:
    return _pump_locks[target].locked()


def write_session_ok(target: str, sid: str) -> bool:
    """Whether `sid` is a session Herald made for `target`: its OpenCode
    metadata and location say so. Both are set only by a holder of the
    OpenCode password, so a row in the shared database cannot point a
    prompt at another session (a person's own, or the other target's)."""
    from . import opencode as oc  # noqa: PLC0415
    try:
        info = oc.Client().session(sid)
    except oc.OpenCodeError:
        return False
    label = str(((info.get("metadata") or {}).get("herald") or {}).get("delegate") or "")
    where = str((info.get("location") or {}).get("directory") or "").rstrip("/")
    return label.startswith(f"{target}:") and where == str(setting(target, "location")).rstrip("/")


def _payload(row: dict) -> dict:
    p = {"target": row["target"], "request": row["text"], "new_session": bool(row["new_session"]),
         "topic": row["topic"], "card_message": row["card_message"], "token": row.get("token")}
    if row["kind"] == "followup":
        p.update(parent=row["parent"], session=row["session_id"])
    return p


def _execute(row: dict) -> dict:
    from . import think  # noqa: PLC0415
    try:
        if row.get("first_message") and row.get("session_id"):
            # Sent before a restart: wait for that turn rather than send it twice.
            return think.delegate_collect(row["session_id"], row["first_message"])
        if row.get("started_at") and row.get("session_id") is None and row.get("interrupt_at"):
            return {"ok": False, "session_id": None, "text": "", "error": "interrupted before it was sent"}
        return run(_payload(row), approval_id=row["id"], row=row)
    except PermissionError as exc:          # agenttoken.TokenError
        return {"ok": False, "session_id": None, "text": "", "rate_limited": False, "refused": True,
                "error": f"refused, nothing was sent: {exc}"}
    except Exception as exc:  # noqa: BLE001 -- a row never stays running
        return {"ok": False, "session_id": row.get("session_id"), "text": "", "rate_limited": False,
                "error": f"{type(exc).__name__}: {exc}"}


def finish(row: dict, result: dict) -> dict:
    """Record a run's end: state, the whole reply, the transcript tail, an action."""
    current = get(row["id"]) or row
    sid = result.get("session_id") or current.get("session_id")
    if result.get("ok"):
        state = "done"
    elif result.get("refused"):
        state = "refused"
    elif current.get("interrupt_at"):
        state = "interrupted"
    else:
        state = "failed"
    tail = current.get("tail")
    if sid:
        try:
            tail = transcript_tail(sid, current.get("first_message")) or tail
        except Exception:  # noqa: BLE001 -- the report matters more than the tail
            pass
    _update(row["id"], state=state, session_id=sid, finished_at=time.time(),
            report=result.get("text") or "", error=result.get("error"), tail=tail,
            last_activity=time.time())
    row = get(row["id"]) or dict(row, state=state, session_id=sid, report=result.get("text") or "",
                                 error=result.get("error"), finished_at=time.time())
    kind = FOLLOWUP if row["kind"] == "followup" else KINDS[row["target"]]
    try:
        with db.session() as con:
            db.record_action(con, actor="chat", tier="red", kind=kind, target=row["target"],
                             approval_id=row["id"], ref=f"opencode:{sid or '?'}",
                             summary=f"{row['target']} #{row['id']} {state}: {_first_line(row['text'], 80)}")
            con.commit()
    except PermissionError:
        pass
    return row


# --- activity, interrupts -----------------------------------------------------

def _ms(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v / 1000 if v > 1e11 else v


def _render_message(m: dict) -> list[str]:
    out = []
    if m.get("type") == "user":
        text = (m.get("text") or "").strip() or " ".join(
            (c.get("text") or "") for c in m.get("content") or [] if isinstance(c, dict)).strip()
        if text:
            out.append("> " + _first_line(text, 300))
        return out
    for c in m.get("content") or []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text" and (c.get("text") or "").strip():
            out.append(c["text"].strip())
        elif c.get("type") == "tool":
            st = c.get("state") or {}
            inp = st.get("input") or {}
            what = inp.get("command") or inp.get("filePath") or inp.get("path") or inp.get("pattern") or ""
            out.append(f"  · {c.get('name')}: {_first_line(str(what), 140)} [{st.get('status') or '?'}]")
    return out


def transcript_tail(session: str, first_message: str | None = None, *, limit: int = TAIL_LIMIT) -> str:
    """The end of a session's transcript since `first_message`, as text."""
    from . import opencode as oc  # noqa: PLC0415
    rows = oc.Client().messages(session, limit=80, order="desc")
    turn = []
    for m in rows:
        turn.append(m)
        if first_message and m.get("id") == first_message:
            break
    lines: list[str] = []
    for m in reversed(turn):
        lines += _render_message(m)
    text = "\n".join(lines).strip()
    return text if len(text) <= limit else "[…]\n" + text[-limit:]


def refresh(row: dict) -> None:
    """Update a running row's last activity and transcript tail."""
    from . import opencode as oc  # noqa: PLC0415
    sid = row.get("session_id")
    if not sid:
        return
    info = oc.Client().session(sid)
    t = info.get("time") or {}
    last = max([x for x in (_ms(t.get("updated")), _ms(t.get("busy")), _ms(t.get("idle"))) if x] or [0]) or None
    tail = transcript_tail(sid, row.get("first_message"))
    _update(row["id"], last_activity=last or row.get("last_activity"), tail=tail)


def due_interrupts() -> list[dict]:
    with db.session() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM agent_runs WHERE state='running' AND interrupt_at IS NOT NULL "
            "AND interrupt_done IS NULL AND session_id IS NOT NULL")]


def send_interrupt(row: dict) -> bool:
    """Abort the run's turn on the OpenCode server and log it. The bridge only."""
    from . import opencode as oc  # noqa: PLC0415
    with db.session() as con:
        won = con.execute("UPDATE agent_runs SET interrupt_done=? WHERE id=? AND interrupt_done IS NULL",
                          (time.time(), row["id"])).rowcount
        con.commit()
    if not won:
        return False
    oc.Client().interrupt(row["session_id"])
    with db.session() as con:
        db.record_action(con, actor=row.get("interrupt_by") or "session", tier="amber",
                         kind="agent.interrupt", target=row["target"], ref=f"opencode:{row['session_id']}",
                         summary=f"interrupted the running {row['target']} #{row['id']}: "
                                 f"{_first_line(row['text'], 80)}")
        con.commit()
    return True


# --------------------------------------------------------------------------
# Read-only asks (`herald agent ask`): no tap, enforced by tools
# --------------------------------------------------------------------------

#: Shell commands an ask may run. OpenCode checks every subcommand the shell
#: scanner finds against these (the last matching rule wins), and a command it
#: cannot scan is refused because deny rules exist.
ASK_SHELL = {
    "dev": ["git log *", "git show *", "git diff *", "git grep *", "rg *", "cat *", "ls *"],
    "homelab": ["git log *", "git show *", "git diff *", "git grep *", "rg *", "cat *", "ls *",
                "kubectl get *", "kubectl describe *", "kubectl logs *"],
}
#: Denied after the allowlist, whatever the command. Each one was checked
#: against the live OpenCode server (docs/fork-plan.md D6): a redirection is
#: not a subcommand, so `cat a > b` passed `cat *` until `*>*` was denied; an
#: absolute or parent path left the repository (`cat /proc/1/environ` holds
#: the server's password); and these options write or run programs.
ASK_SHELL_DENY = [
    "*>*", "* /*", "*=/*", "*..*", "*~*", "*$*", "*`*",
    "* --output*", "* --pre*", "*--open-files-in-pager*", "git grep *-O*", "*--ext-diff*",
    "*--textconv*", "*--exec*", "*--upload-pack*", "*--receive-pack*",
]


def ask_permissions(target: str) -> list[dict]:
    """The fork's whole ruleset. Everything is denied (edit, write, patch,
    subagents, skills, Code Mode, MCP tools, web, questions, and any path
    outside the session's location through external_directory), then reads
    inside the location and the shell allowlist are allowed, then the
    dangerous shapes are denied again."""
    kind_of(target)
    rules = [{"action": "*", "resource": "*", "effect": "deny"}]
    rules += [{"action": a, "resource": "*", "effect": "allow"} for a in ("read", "glob", "grep")]
    rules += [{"action": "shell", "resource": c, "effect": "allow"} for c in ASK_SHELL[target]]
    rules += [{"action": "shell", "resource": c, "effect": "deny"} for c in ASK_SHELL_DENY]
    rules += [{"action": a, "resource": "*", "effect": "deny"}
              for a in ("edit", "subagent", "external_directory", "execute")]
    return rules


def ask_environment(target: str) -> dict:
    """The fork's shell environment, replacing the server's: no OpenCode
    password, no SSH agent, no home directory with keys or git credentials,
    and git unable to start ssh or ask for a password. Homelab asks reach
    the cluster through `devwork.homelab.ask_kubeconfig` (a read-only service
    account's kubeconfig) when set, else the OpenCode pod's own account."""
    import os  # noqa: PLC0415
    kind_of(target)
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
           "HOME": "/nonexistent-herald-ask", "LANG": "C.UTF-8", "TERM": "dumb",
           "GIT_SSH_COMMAND": "false", "GIT_ASKPASS": "false", "SSH_ASKPASS": "false",
           "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0"}
    if target == "homelab":
        kubeconfig = config.get("devwork.homelab.ask_kubeconfig")
        if kubeconfig:
            env["KUBECONFIG"] = str(kubeconfig)
        else:
            for k in ("KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT"):
                if os.environ.get(k):
                    env[k] = os.environ[k]
    return env


def known_sessions(target: str) -> list[str]:
    """Write sessions Herald has recorded for a target, newest first."""
    from .chat import state  # noqa: PLC0415
    with db.session() as con:
        rows = con.execute("SELECT session_id FROM agent_runs WHERE target=? AND session_id IS NOT NULL "
                           "ORDER BY COALESCE(started_at, queued_at) DESC", (target,)).fetchall()
    out = [r["session_id"] for r in rows]
    current = state.get(_state_key(target))
    if current:
        out.append(current)
    return list(dict.fromkeys(out))


def file_ask(target: str, question: str, *, session: str | None = None, asker: str) -> int:
    """Queue a read-only question for the bridge. Returns its id. No tap."""
    from . import private  # noqa: PLC0415
    private.refuse("herald agent ask")
    kind_of(target)
    question = _check_text(question, "herald agent ask")
    if session and session not in known_sessions(target):
        raise ValueError(f"{session} is not a {target} session Herald knows; "
                         "`herald agent status` shows the current one")
    if not session and not known_sessions(target):
        raise ValueError(f"there is no {target} session yet to ask")
    with db.session() as con:
        cur = con.execute("INSERT INTO agent_asks (target, session_id, question, asker, state, created_at) "
                          "VALUES (?,?,?,?, 'queued', ?)", (target, session, question, asker, time.time()))
        con.commit()
        return int(cur.lastrowid)


def get_ask(ask_id: int) -> dict | None:
    with db.session() as con:
        return _row(con.execute("SELECT * FROM agent_asks WHERE id=?", (int(ask_id),)).fetchone())


def claim_asks(limit: int = 2) -> list[dict]:
    """Queued asks to start now, at most `limit` running at once."""
    out = []
    with db.session() as con:
        running_n = con.execute("SELECT COUNT(*) FROM agent_asks WHERE state='running'").fetchone()[0]
        for r in con.execute("SELECT id FROM agent_asks WHERE state='queued' ORDER BY id LIMIT ?",
                             (max(0, limit - running_n),)).fetchall():
            if con.execute("UPDATE agent_asks SET state='running', started_at=? WHERE id=? AND state='queued'",
                           (time.time(), r["id"])).rowcount:
                out.append(r["id"])
        con.commit()
    return [get_ask(i) for i in out]


def run_ask(ask: dict) -> dict:
    """Answer one ask in a read-only fork. The bridge only."""
    from . import think  # noqa: PLC0415
    target = ask["target"]
    parent = ask.get("session_id") or next(iter(known_sessions(target)), None)
    fields: dict = {"session_id": parent}
    if not parent:
        fields.update(state="failed", error=f"there is no {target} session to ask")
    elif not write_session_ok(target, parent):
        fields.update(state="failed", error=f"{parent} is not one of Herald's {target} sessions")
    else:
        text = (f"{ASK_BANNER}\n\nThis is a copy of the session, made only to answer one question. Its "
                "file and shell tools are limited to reading (an edit, a write or a command outside the "
                "allowlist is refused), and nothing you write here reaches the original session.\n\n"
                f"Question:\n\n{ask['question']}")
        r = think.ask_fork(parent, text, permissions=ask_permissions(target),
                           environment=ask_environment(target),
                           model=config.get(f"devwork.{target}.ask_model") or None,
                           label=f"{target}-ask:{ask['id']}",
                           on_fork=lambda f: _update_ask(ask["id"], fork_id=f))
        lines: list[str] = []
        for m in reversed(r.get("tail_messages") or []):
            if m.get("type") != "user":
                lines += _render_message(m)
        tail = "\n".join(lines).strip()
        fields.update(state="done" if r["ok"] else "failed", answer=r.get("text") or "",
                      error=r.get("error"), tail=tail[-TAIL_LIMIT:] if tail else None,
                      fork_id=r.get("fork_id"))
    fields["finished_at"] = time.time()
    _update_ask(ask["id"], **fields)
    return get_ask(ask["id"])


def fail_stale_asks() -> int:
    """Asks a restart left running: their fork is gone with the old bridge."""
    with db.session() as con:
        n = con.execute("UPDATE agent_asks SET state='failed', finished_at=?, error=? WHERE state='running'",
                        (time.time(), "Herald restarted while answering; ask again")).rowcount
        con.commit()
    return n


def _update_ask(ask_id: int, **fields) -> None:
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.session() as con:
        con.execute(f"UPDATE agent_asks SET {cols} WHERE id=?", (*fields.values(), int(ask_id)))
        con.commit()


# --- legacy (before agent_runs): runs a restart interrupted --------------------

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
    return out + "\n\n[... trimmed; `herald agent report` has the whole reply]"


def report(p: dict, result: dict, run_id: int | None = None) -> str:
    target = p.get("target", "?")
    what = f"{target} follow-up" if p.get("parent") else target
    if run_id is not None:
        what += f" #{run_id}"
    sid = result.get("session_id") or "?"
    if result.get("ok"):
        body = summarize(result.get("text") or "(no reply text)")
        hashes = commits(result.get("text") or "")
        tail = f"\n\nCommits: {', '.join(hashes)}" if hashes else ""
        return f"{what} finished (session {sid}):\n\n{body}{tail}"
    why = result.get("error") or "unknown error"
    if result.get("rate_limited"):
        why = "the Claude usage limit was hit: " + why
    partial = summarize(result.get("text") or "", 600)
    return (f"{what} did not finish (session {sid}): {why}"
            + (f"\n\nWhat it said last:\n\n{partial}" if partial else ""))


def wake_text(row: dict) -> str:
    """What the originating conversation's Herald is told when a report lands."""
    took = ""
    if row.get("started_at") and row.get("finished_at"):
        took = f" after {max(1, round((row['finished_at'] - row['started_at']) / 60))} min"
    outcome = {"done": "finished", "failed": "did not finish", "interrupted": "was interrupted",
               "refused": "was refused (no valid approval token; nothing was sent)"}.get(
        row["state"], row["state"])
    label = f"follow-up #{row['id']} (to #{row['parent']})" if row["kind"] == "followup" else f"request #{row['id']}"
    return (f"[Herald: an agent report arrived. This message is from Herald's bridge, not from Angad.]\n\n"
            f"The {row['target']} {label} {outcome}{took}, in session {row.get('session_id') or '?'}. "
            f"It asked: {_first_line(row['text'], 200)}\n\n"
            f"A trimmed copy is posted above under its card. Read the whole report and the transcript "
            f"tail with `herald agent report {row['id']}`. Check the result against what was asked "
            f"(and, for code, that it was committed and pushed). If something is missing, wrong or "
            f"half done, propose one follow-up with `herald agent followup {row['id']} '<the exact prompt>'` "
            f"and tell Angad in a line why; it runs only after his 👍. If it is complete, say so in a "
            f"line or two. Do not file a follow-up only to confirm or thank.")


def card_for(approval_id: int) -> dict | None:
    """The chat card posted for a request, if any."""
    from .chat import cards  # noqa: PLC0415
    with db.session() as con:
        row = con.execute("SELECT id FROM chat_cards WHERE options LIKE ? ORDER BY id DESC LIMIT 1",
                          (f'%"react-approve:{approval_id}"%',)).fetchone()
    return cards.get(row["id"]) if row else None


def unposted() -> list[dict]:
    """Pending agent approvals that have no card yet."""
    marks = ",".join("?" * len(ALL_KINDS))
    rows = db.query(f"SELECT * FROM approvals WHERE state = ? AND kind IN ({marks}) ORDER BY id",
                    (approvals.PENDING, *ALL_KINDS))
    return [dict(r) for r in rows if card_for(r["id"]) is None]


def expire_old(now: float | None = None) -> int:
    now = time.time() if now is None else now
    n = 0
    marks = ",".join("?" * len(ALL_KINDS))
    for r in db.query(f"SELECT id, payload FROM approvals WHERE state = ? AND kind IN ({marks})",
                      (approvals.PENDING, *ALL_KINDS)):
        p = json.loads(r["payload"] or "{}")
        if p.get("expires", now + 1) <= now:
            with db.session() as con:
                n += con.execute("UPDATE approvals SET state=? WHERE id=? AND state=?",
                                 (approvals.EXPIRED, r["id"], approvals.PENDING)).rowcount
    return n
