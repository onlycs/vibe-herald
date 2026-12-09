"""Durable chat work, saved before the transport is acknowledged.

The delivery outbox protects answers. This journal protects work that has not
answered yet. Native session ids are checkpointed as soon as the engine
reports one, before tools run. Recovery continues the transcript; it never
replays recorded tool calls or approvals. Private turns never enter it.

An *update* is the dict the bridge handles: `{"id": ..., "event": {...}}`
plus bookkeeping keys that start with `_` (`_turn_ids`, `_recover`, ...).
`id` is `<transport>:<conversation>:<message id>` for a real message, which is
what makes receiving the same event twice (a replayed SSE stream, a re-sent
sync batch) harmless.
"""
from __future__ import annotations

import json
import time
import uuid

from .. import db
from . import sessions

MAX_RECOVERIES = 3


def receive(update: dict, topic: str) -> str | None:
    identifier = update.get("id") or f"local:{uuid.uuid4().hex}"
    with db.session() as con:
        con.execute("""INSERT OR IGNORE INTO chat_turns
            (id,topic,payload,created_at,updated_at) VALUES (?,?,?,?,?)""",
                    (identifier, topic, json.dumps(update), time.time(), time.time()))
        row = con.execute('SELECT status FROM chat_turns WHERE id=?', (identifier,)).fetchone()
    return identifier if row['status'] in ('queued', 'running') else None


def begin(update: dict, topic: str, snapshot: dict) -> str:
    ids = update.get('_turn_ids') or [receive(update, topic)]
    ids = [i for i in ids if i]
    root = ids[0]
    payload = {k: v for k, v in update.items() if k != '_recover'}
    payload['_turn_ids'] = ids
    with db.session() as con:
        con.execute("""UPDATE chat_turns SET status='running',payload=?,snapshot=?,session_id=COALESCE(?,session_id),
            attempts=attempts+1,updated_at=?,error=NULL WHERE id=?""",
                    (json.dumps(payload), json.dumps(snapshot), snapshot.get('session_id'), time.time(), root))
        for child in ids[1:]:
            con.execute("UPDATE chat_turns SET parent_id=?,status='attached' WHERE id=?", (root, child))
    update['_turn_ids'] = ids
    return root


def session(root: str, session_id: str, snapshot: dict, message_ids=()) -> None:
    snapshot = dict(snapshot, session_id=session_id)
    with db.session() as con:
        con.execute('UPDATE chat_turns SET session_id=?,snapshot=?,updated_at=? WHERE id=?',
                    (session_id, json.dumps(snapshot), time.time(), root))
        row = con.execute('SELECT topic FROM chat_turns WHERE id=?', (root,)).fetchone()
        sessions.save(con, session_id, row['topic'], engine=snapshot.get('engine'),
                      model=snapshot.get('model'), turns=snapshot.get('turns', 0),
                      orientation=snapshot.get('orientation'))
        sessions.record(con, row['topic'], message_ids, session_id)


def progress(root: str, message_ids) -> None:
    ids = list(dict.fromkeys(str(i) for i in message_ids if i))
    with db.session() as con:
        con.execute('UPDATE chat_turns SET messages=? WHERE id=?', (json.dumps(ids), root))
        row = con.execute('SELECT topic, session_id FROM chat_turns WHERE id=?', (root,)).fetchone()
        if row and row['session_id']:
            sessions.record(con, row['topic'], ids, row['session_id'])


def attach(root: str, ids: list[str]) -> bool:
    with db.session() as con:
        row = con.execute('SELECT status FROM chat_turns WHERE id=?', (root,)).fetchone()
        if not row or row['status'] != 'running':
            return False
        for identifier in ids:
            con.execute("UPDATE chat_turns SET parent_id=?,status='attached' WHERE id=? AND status='queued'",
                        (root, identifier))
    return True


def detach(ids: list[str]) -> None:
    with db.session() as con:
        for identifier in ids:
            con.execute("UPDATE chat_turns SET parent_id=NULL,status='queued' WHERE id=? AND status='attached'",
                        (identifier,))


def answer(root: str, result: dict, snapshot: dict) -> None:
    with db.session() as con:
        con.execute('UPDATE chat_turns SET answer=?,snapshot=?,session_id=COALESCE(?,session_id),updated_at=? WHERE id=?',
                    (json.dumps(result), json.dumps(snapshot), result.get('session_id'), time.time(), root))


def finish_in(con, root: str, *, paused: bool = False) -> None:
    """Commit in the same transaction as queuing the answer, before network I/O."""
    con.execute("""UPDATE chat_turns SET status=?,payload='{}',answer=NULL,
        updated_at=? WHERE (id=? OR parent_id=?) AND status NOT IN ('done','failed')""",
                ('paused' if paused else 'done', time.time(), root, root))


def acknowledge(update: dict) -> None:
    """Non-model messages are consumed; attached steering belongs to its root."""
    with db.session() as con:
        for identifier in update.get('_turn_ids', []):
            con.execute("UPDATE chat_turns SET status='done',payload='{}' WHERE id=? AND status='queued'",
                        (identifier,))


def fail(root: str, reason: str) -> None:
    """A turn that ended for good and must never be resumed or resent (the
    provider's safeguards refused it): status 'failed' with the reason, for it
    and the steering attached to it. Recovery only picks up queued, running
    and paused turns."""
    with db.session() as con:
        con.execute("""UPDATE chat_turns SET status='failed',error=?,payload='{}',updated_at=?
                       WHERE id=? OR parent_id=?""", (reason[:500], time.time(), root, root))


def pause(root: str, error: str) -> None:
    with db.session() as con:
        con.execute("UPDATE chat_turns SET status='paused',error=?,updated_at=? WHERE id=? AND status!='done'",
                    (error[:500], time.time(), root))


def cancel(topic: str) -> None:
    with db.session() as con:
        con.execute("""UPDATE chat_turns SET status='done',payload='{}',answer=NULL,
            updated_at=? WHERE topic=? AND status NOT IN ('done','failed')""", (time.time(), topic))


def supersede_paused(topic: str) -> None:
    with db.session() as con:
        con.execute("UPDATE chat_turns SET status='done',payload='{}',answer=NULL WHERE topic=? AND status='paused'",
                    (topic,))


def unfinished(transports: tuple[str, ...] | None = None) -> list[dict]:
    with db.session() as con:
        rows = [dict(r) for r in con.execute("""SELECT * FROM chat_turns
            WHERE parent_id IS NULL AND status IN ('queued','running','paused')
            ORDER BY created_at,id""")]
    if transports is not None:
        rows = [r for r in rows if r['topic'].split(':', 1)[0] in transports]
    return rows


def recovery_update(row: dict) -> dict:
    update = json.loads(row['payload'])
    update['_turn_ids'] = [row['id']]
    update['_recover'] = True
    with db.session() as con:
        children = [dict(r) for r in con.execute(
            "SELECT id,payload FROM chat_turns WHERE parent_id=? AND status='attached' ORDER BY created_at,id",
            (row['id'],))]
    update['_turn_ids'] += [c['id'] for c in children]
    original_ids = json.loads(row['payload']).get('_turn_ids', [])
    update['_recovery_followups'] = update.get('_recovery_followups', []) + [
        json.loads(c['payload']) for c in children if c['id'] not in original_ids]
    return update


def get(root: str) -> dict | None:
    with db.session() as con:
        row = con.execute('SELECT * FROM chat_turns WHERE id=?', (root,)).fetchone()
        return dict(row) if row else None
