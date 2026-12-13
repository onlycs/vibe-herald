"""What Herald sent to each chat network and what it received, in order.

Before a record like this existed the only evidence of what reached the user
was message ids on a turn row and an outbox that forgets a message once it is
delivered. Every transport call that changes what the user sees goes through
`sent()` with the network's answer; the bridge records each incoming event
with `received()`. Rows live in `chat_log` and are dropped after
`chat.log_days`.

A private session is unrecorded, so its text never reaches this table: the
row keeps the time, method, ids and outcome, with `private` set and no text.
The bridge says which topics are private through `private_topic`; a process
that is itself inside a private session records no text at all.

Logging never raises. A send that worked must not fail because its record
could not be written.
"""
from __future__ import annotations

import datetime as dt
import json
import sys

from .. import config, db, private

# Set by the bridge: topic key -> is that topic in a private session?
private_topic = None
# Set by the bridge: topic key -> is that topic private because its
# disappearing-messages timer is on? Such a topic leaves no rows at all.
silent_topic = None


def _is_private(key: str | None) -> bool:
    if private.active():
        return True
    try:
        return bool(private_topic and key and private_topic(key))
    except Exception:  # noqa: BLE001 -- unknown means unrecorded
        return True


def _silent(key: str | None) -> bool:
    try:
        return bool(silent_topic and key and silent_topic(key))
    except Exception:  # noqa: BLE001 -- unknown means unrecorded
        return True


def _write(direction, transport, method, conversation, message_id, ok, error, text, extra) -> None:
    if _silent(f"{transport}:{conversation}" if conversation else None):
        return
    hidden = _is_private(f"{transport}:{conversation}" if conversation else None)
    try:
        with db.session() as con:
            con.execute(
                """INSERT INTO chat_log
                   (ts, direction, transport, method, conversation, message_id, ok, error, text, extra, private)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (dt.datetime.now(config.tz()).isoformat(timespec="milliseconds"), direction,
                 transport, method, conversation, None if message_id is None else str(message_id),
                 None if ok is None else int(bool(ok)), error,
                 None if hidden else text,
                 None if hidden or not extra else json.dumps(extra, ensure_ascii=False), int(hidden)))
    except Exception as exc:  # noqa: BLE001
        print(f"chat log skipped ({type(exc).__name__})", file=sys.stderr, flush=True)


def sent(transport: str, method: str, conversation: str | None, *, message_id=None,
         ok: bool, error: str | None = None, text: str | None = None,
         extra: dict | None = None) -> None:
    """One outgoing call and the network's answer to it."""
    _write("out", transport, method, conversation, message_id, ok, error, text, extra)


def received(event) -> None:
    """One incoming event: a message, an edit or a reaction. A disappearing
    message, and a change of the timer, leave no row."""
    if getattr(event, "kind", None) == "timer" or getattr(event, "timed", False):
        return
    extra = {"from": event.sender}
    if event.attachments:
        extra["files"] = [a.filename or a.content_type for a in event.attachments]
    if event.reply_to:
        extra["reply_to"] = event.reply_to
    if event.edited:
        extra["edited"] = True
    if event.kind == "reaction" and event.removed:
        extra["removed"] = True
    _write("in", event.transport, event.kind, event.conversation, event.message_id or event.reply_to,
           None, None, event.text, extra)


def prune(days: int | None = None) -> int:
    """Drop rows older than `chat.log_days` (default 30). Returns how many."""
    days = config.get("chat.log_days", 30) if days is None else days
    if not days or days <= 0:
        return 0
    cutoff = (dt.datetime.now(config.tz()) - dt.timedelta(days=days)).isoformat(timespec="milliseconds")
    try:
        with db.session() as con:
            return con.execute("DELETE FROM chat_log WHERE ts < ?", (cutoff,)).rowcount
    except Exception:  # noqa: BLE001
        return 0


def since(value: str) -> str:
    """'90m', '6h', '2d' or an ISO time, as an ISO time in the configured zone."""
    value = value.strip()
    unit = {"m": "minutes", "h": "hours", "d": "days"}.get(value[-1:].lower())
    if unit and value[:-1].replace(".", "", 1).isdigit():
        return (dt.datetime.now(config.tz()) - dt.timedelta(**{unit: float(value[:-1])})).isoformat(timespec="milliseconds")
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=config.tz())
    return parsed.astimezone(config.tz()).isoformat(timespec="milliseconds")


def rows(*, since_ts: str | None = None, until_ts: str | None = None, transport: str | None = None,
         conversation: str | None = None, message_id=None, direction: str | None = None,
         grep: str | None = None, limit: int = 50) -> list[dict]:
    """Matching rows, oldest first; the newest `limit` of them."""
    where, args = [], []
    for clause, value in (("ts >= ?", since_ts), ("ts <= ?", until_ts), ("transport = ?", transport),
                          ("conversation = ?", conversation),
                          ("message_id = ?", None if message_id is None else str(message_id)),
                          ("direction = ?", direction)):
        if value is not None:
            where.append(clause)
            args.append(value)
    if grep:
        where.append("text LIKE ?")
        args.append(f"%{grep}%")
    sql = "SELECT * FROM chat_log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    with db.session() as con:
        return [dict(r) for r in con.execute(sql, (*args, limit)).fetchall()][::-1]
