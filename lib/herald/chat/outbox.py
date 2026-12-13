"""Retain completed replies across outages and bridge restarts.

Only text delivery is retried here, never tools, model turns or approvals.
Neither Signal nor Matrix-without-a-saved-transaction-id offers exactly-once
delivery to a client that crashed mid-request, so an ambiguous timeout can
still duplicate an accepted message. Chunk order and confirmed successes are
preserved: a pending send in a conversation waits for every older pending send
in the same conversation.

A row is either `send` (params: text, markdown, reply_to) or `edit` (params:
message_id, text, markdown). Matrix sends reuse the row's id as the
transaction id, so a retry of a request the homeserver already accepted is
deduplicated by the server.
"""
from __future__ import annotations

import json
import sys
import time

from .. import db
from . import sessions
from .base import key_for

METHODS = ("send", "edit")


def enqueue(transport: str, conversation: str, method: str, params: dict, *,
            session_id: str | None = None, key: str | None = None) -> int:
    with db.session() as con:
        return enqueue_in(con, transport, conversation, method, params,
                          session_id=session_id, key=key)


def enqueue_in(con, transport: str, conversation: str, method: str, params: dict, *,
               session_id: str | None = None, key: str | None = None) -> int:
    """Queue in the caller's transaction, including a turn-completion commit."""
    if method not in METHODS:
        raise ValueError("Only text messages and edits may be queued")
    row = con.execute("""
            INSERT INTO chat_outbox (created_at, transport, conversation, method, params, session_id, dedupe_key)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dedupe_key) DO UPDATE SET params=excluded.params, state='pending',
                next_attempt=0
            RETURNING id
    """, (db.now(), transport, conversation, method, json.dumps(params), session_id, key)).fetchone()
    return row[0]


def deliver(identifier: int, get_transport=None):
    """Try one row now. Returns the transport's `Sent`, or None if the row
    was not due, was claimed elsewhere, or must wait for an older one."""
    if get_transport is None:
        from . import get as get_transport  # noqa: PLC0415 -- the registry imports this module
    now = time.time()
    with db.session() as con:
        # Claim before doing I/O; no database lock is held during a request.
        # A crashed worker's lease expires, so restart recovery needs no reset.
        row = con.execute("""
            UPDATE chat_outbox SET next_attempt=?, attempts=attempts+1
            WHERE id=? AND state='pending' AND next_attempt<=?
              AND (method!='send' OR NOT EXISTS (
                SELECT 1 FROM chat_outbox older
                WHERE older.id<chat_outbox.id AND older.state='pending' AND older.method='send'
                  AND older.transport=chat_outbox.transport
                  AND older.conversation=chat_outbox.conversation))
            RETURNING *
        """, (now + 300, identifier, now)).fetchone()
    if row is None:
        return None
    params = json.loads(row["params"])
    try:
        transport = get_transport(row["transport"])
    except KeyError:
        transport = None
    if transport is None:
        result = None
    elif row["method"] == "send":
        result = transport.send(row["conversation"], params.get("text", ""),
                                markdown=params.get("markdown", True),
                                reply_to=params.get("reply_to"),
                                txn=f"outbox-{identifier}", quote=params.get("quote"))
    else:
        result = transport.edit(row["conversation"], str(params["message_id"]), params.get("text", ""),
                                markdown=params.get("markdown", True))
    with db.session() as con:
        if result is not None and result.ok:
            if row["session_id"] and result.message_ids:
                sessions.record(con, key_for(row["transport"], row["conversation"]),
                                result.message_ids, row["session_id"])
            con.execute("DELETE FROM chat_outbox WHERE id=?", (identifier,))
        elif result is None or result.transient:
            delay = min(300, 5 * 2 ** min(row["attempts"], 6))
            con.execute("UPDATE chat_outbox SET next_attempt=?, last_error=? WHERE id=?",
                        (time.time() + delay,
                         "transport unavailable" if result is None else (result.error or "transient")[:300],
                         identifier))
        else:
            con.execute("UPDATE chat_outbox SET state='failed', last_error=? WHERE id=?",
                        ((result.error or "rejected")[:300], identifier))
            print(f"chat delivery {identifier}: permanent rejection; retained for inspection",
                  file=sys.stderr, flush=True)
    if row["method"] == "send" and result is not None and result.ok:
        _deliver_next(row["transport"], row["conversation"], get_transport)
    return result


def _deliver_next(transport: str, conversation: str, get_transport) -> None:
    """A newer reply in the same conversation that had to wait for this one
    (two turns answering at once) goes now, not on the next retry sweep."""
    with db.session() as con:
        nxt = con.execute("""
            SELECT id FROM chat_outbox WHERE state='pending' AND method='send' AND transport=?
              AND conversation=? AND next_attempt<=? ORDER BY id LIMIT 1
        """, (transport, conversation, time.time())).fetchone()
    if nxt:
        deliver(nxt[0], get_transport)


def retry(get_transport=None, transports: tuple[str, ...] | None = None) -> None:
    with db.session() as con:
        ids = [r[0] for r in con.execute(
            "SELECT id, transport FROM chat_outbox WHERE state='pending' AND next_attempt<=? "
            "ORDER BY id LIMIT 20", (time.time(),)) if transports is None or r[1] in transports]
    for identifier in ids:
        deliver(identifier, get_transport)


def pending(topic: str | None = None) -> list[dict]:
    with db.session() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM chat_outbox WHERE state='pending' ORDER BY id")]
    if topic:
        rows = [r for r in rows if key_for(r["transport"], r["conversation"]) == topic]
    return rows
