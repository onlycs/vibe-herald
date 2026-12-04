"""Which chat message belongs to which session, so a reply can find it.

A topic points at one session at a time, and `/new` moves the pointer. The
old session's transcript is still on disk and the engine can still resume it;
these two tables are what lets a reply to one of its messages ask for it back.

`chat_messages` maps every message of a turn (what the user sent, the
progress message, each reply) to the session the turn ran in, keyed by
(transport, conversation, message id). `chat_sessions` keeps what the bridge
needs to continue a session it is no longer pointing at: the engine that owns
the transcript, the model, the turn count, and the orientation card, which
has to come back byte-for-byte or the resumed session's prompt cache is
invalidated on its first message.
"""

from __future__ import annotations

import sqlite3
import time

from .base import split_key


def save(con: sqlite3.Connection, session_id: str, topic: str, *,
         engine: str | None, model: str | None, turns: int,
         orientation: str | None) -> None:
    """Record a session as it stands after a turn."""
    con.execute("""
        INSERT INTO chat_sessions
            (session_id, topic, engine, model, turns, last_ts, orientation)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (session_id) DO UPDATE SET
            topic = excluded.topic, engine = excluded.engine,
            model = excluded.model, turns = excluded.turns,
            last_ts = excluded.last_ts,
            orientation = COALESCE(excluded.orientation, orientation)
    """, (session_id, topic, engine, model, turns, time.time(), orientation))


def record(con: sqlite3.Connection, topic: str, message_ids, session_id: str) -> None:
    """Attach messages of one conversation to a session."""
    transport, conversation = split_key(topic)
    con.executemany(
        "INSERT OR REPLACE INTO chat_messages (transport, conversation, message_id, session_id) "
        "VALUES (?, ?, ?, ?)",
        [(transport, conversation, str(mid), session_id) for mid in message_ids if mid])


def lookup(con: sqlite3.Connection, topic: str, message_id: str):
    """The session a message belongs to, or None if it was never recorded
    (a digest, a quiz question, anything from before the record existed)."""
    transport, conversation = split_key(topic)
    return con.execute("""
        SELECT s.* FROM chat_messages m
        JOIN chat_sessions s ON s.session_id = m.session_id
        WHERE m.transport = ? AND m.conversation = ? AND m.message_id = ?
    """, (transport, conversation, str(message_id))).fetchone()
