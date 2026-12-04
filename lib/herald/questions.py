"""Questions in the asking chat topic, with durable answers and consent.

An answer goes back to the session that asked and to no other. A question
asked from a chat turn may wake that same topic; any other asker reads its
answer with `result` or `wait`.

A question is a card (lib/herald/chat/cards.py). Ordinary answers are an
option (by number, code, quote or reaction) or a quoted reply in the owner's
own words. Consent needs the owner's explicit yes bound to this card: `yes
Q7`, a quote of the card saying yes, or a 👍 on it. A "yes" that names no card
is conversation, never consent. Neither grants a safety override nor executes
the action described in the question.
"""

from __future__ import annotations

import json
import time

from . import approvals, chat, db, notify, private, red

CALLBACK = "question"


def get(question_id: int) -> dict:
    with db.session() as con:
        row = con.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
        if row is None:
            raise ValueError("question does not exist")
        result = dict(row)
        if result["state"] == "pending" and result["expires_at"] <= time.time():
            con.execute("UPDATE questions SET state='expired' WHERE id=? AND state='pending'",
                        (question_id,))
            if result["approval_id"]:
                con.execute("UPDATE approvals SET state='expired' WHERE id=? AND state='pending'",
                            (result["approval_id"],))
            result["state"] = "expired"
    result["options"] = json.loads(result["options"])
    return result


def result(question_id: int) -> dict:
    row = get(question_id)
    # Consume affirmative consent through red.py exactly once, recording a
    # receipt. A crash after the tap but before consumption is recoverable.
    if row["approval_id"] and row["state"] == "answered" and row["answer"] == "Approve":
        approval = approvals.get(row["approval_id"])
        if approval and approval["state"] == approvals.APPROVED:
            try:
                red.execute(row["approval_id"], actor=row["actor"])
            except PermissionError:
                # Another reader may have claimed the same receipt.
                if (approvals.get(row["approval_id"]) or {}).get("state") != approvals.DONE:
                    raise
        receipt = db.query("SELECT id FROM def asked_from(own: str | None, topic: str | None) -> bool:
    """Whether the question lands in the asking process's own chat topic.

    Only then may an answer re-enter that topic as a message. A terminal,
    remote or scheduled session has no topic: its question is shown in the
    updates topic (or wherever `--topic` says), which is somebody else's
    conversation. Waking it hands the answer to a session that never asked. On
    25 Nov 2026 that session read an approval for a deploy and performed it
    from the question text, while the session that had asked was still
    waiting to do the same thing from its own working tree.
    """
    return own is not None and own == topic


def request(question: str, *, options: list[str] | None = None, approval: bool = False,
            actor: str = "session", timeout: int = 86400, wake: bool = True,
            topic: str | None = None) -> dict:
    private.refuse("A chat question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a question needs text")
    if not 1 <= timeout <= 604800:
        raise ValueError("timeout must be between 1 second and 7 days")
    options = list(options or [])
    if approval and options:
        raise ValueError("approval questions use fixed Approve / Decline answers")
    if approval:
        options = ["Approve", "Decline"]
    if len(options) > 8 or len(set(options)) != len(options):
        raise ValueError("use at most eight distinct options")
    if any(not isinstance(o, str) or not o.strip() or len(o) > 80 for o in options):
        raise ValueError("each option must contain 1 to 80 characters")
    text = red.render("consent", {"question": question}) if approval else question
    own = notify.own_topic()
    if topic is None:
        topic = notify.ask_topic()
    if not topic:
        raise RuntimeError("no chat transport is configured")
    if len(text) > notify.limit(topic) - 300:
        raise ValueError("the complete question must fit one chat message")
    wake = wake and asked_from(own, topic)
    with db.session() as con:
        approval_id = None
        if approval:
            approval_id = con.execute(
                "INSERT INTO approvals (ts,actor,kind,target,summary,payload,state)"
                " VALUES (?,?,'consent',?,?,?,'pending')",
                (db.now(), actor, f"chat:{topic}", question,
                 json.dumps({"question": question}))).lastrowid
        question_id = con.execute(
            "INSERT INTO questions (ts,actor,question,options,chat_id,thread_id,approval_id,wake,expires_at)"
            " VALUES (?,?,?,?,?,NULL,?,?,?)",
            (db.now(), actor, question, json.dumps(options), topic,
             approval_id, int(wake), time.time() + timeout)).lastrowid
    try:
        card = chat.send_card(
            "question", topic, text,
            [(option, f"{CALLBACK}:{question_id}:{i}") for i, option in enumerate(options)],
            yes=0 if approval else None, no=1 if approval else None,
            ttl=timeout, free_text=not approval, as_markdown=not approval)
        if not card or not card.get("message_id"):
            raise RuntimeError("could not deliver the question to chat")
        with db.session() as con:
            con.execute("UPDATE questions SET message_id=? WHERE id=?",
                        (str(card["message_id"]), question_id))
    except Exception:
        with db.session() as con:
            con.execute("UPDATE questions SET state='expired' WHERE id=?", (question_id,))
            if approval_id:
                con.execute("UPDATE approvals SET state='expired' WHERE id=? AND state='pending'",
                            (approval_id,))
        raise
    return get(question_id)


def _from_owner(topic: str, sender: str) -> bool:
    try:
        transport, _ = chat.transport_for(topic)
    except (KeyError, ValueError):
        return False
    return transport.is_owner(sender)


def answer(question_id: int, text: str, *, sender: str, topic: str, message_id: str,
           choice: int | None = None) -> dict | None:
    """Called by the bridge only. Binds the owner, the topic and the card."""
    row = get(question_id)
    if not _from_owner(topic, sender):
        return None
    if str(row["chat_id"]) != topic or str(row["message_id"]) != str(message_id):
        return None
    if choice is not None:
        if not 0 <= choice < len(row["options"]):
            return None
        text = row["options"][choice]
    elif row["approval_id"]:
        return None  # Free text, including "yes", cannot grant consent.
    if not text.strip():
        return None
    by = f"{topic.split(':', 1)[0]}:{sender}"
    with db.session() as con:
        won = con.execute(
            "UPDATE questions SET state='answered',answer=?,answered_at=?,answered_by=?"
            " WHERE id=? AND state='pending' AND expires_at>?",
            (text, db.now(), by, question_id, time.time())).rowcount
        if not won:
            return None
        if row["approval_id"]:
            state = approvals.APPROVED if choice == 0 else approvals.DENIED
            won = con.execute(
                "UPDATE approvals SET state=?,decided_at=?,decided_by=? WHERE id=? AND state='pending'",
                (state, db.now(), by, row["approval_id"])).rowcount
            if not won:
                raise PermissionError("the consent request is no longer pending")
    return result(question_id)


def reply(topic: str, quoted: str, text: str, *, sender: str) -> dict | None:
    """A quoted reply to a question card, in the owner's own words."""
    rows = db.query("SELECT id FROM questions WHERE chat_id=? AND message_id=?", (topic, str(quoted)))
    if not rows:
        return None
    return answer(rows[0]["id"], text or "", sender=sender, topic=topic, message_id=quoted)


           "message_thread_id": msg.get("message_thread_id")}
    return answer(rows[0]["id"], msg.get("text") or "",
                  sender=(msg.get("from") or {}).get("id"), message=original)


def wait(question_id: int) -> dict:
    with db.session() as con:
        con.execute("UPDATE questions SET wake=0 WHERE id=? AND state='pending'", (question_id,))
    while True:
        row = result(question_id)
        if row["state"] != "pending":
            return row
        time.sleep(1)
