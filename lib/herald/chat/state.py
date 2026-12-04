"""Small values a transport must keep across restarts, in `chat_state`.

A Matrix sync token, the last Signal event id, the owner's home room, the
names of topics Herald created. Stored as JSON. Reads never raise: a missing
database or row is the default.
"""

from __future__ import annotations

import json
import time

from .. import db


def get(key: str, default=None):
    try:
        with db.session() as con:
            row = con.execute("SELECT value FROM chat_state WHERE key=?", (key,)).fetchone()
    except Exception:  # noqa: BLE001 -- a lost read is the default
        return default
    if row is None or row["value"] is None:
        return default
    try:
        return json.loads(row["value"])
    except ValueError:
        return default


def put(key: str, value) -> None:
    with db.session() as con:
        con.execute("""INSERT INTO chat_state (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT (key) DO UPDATE SET value=excluded.value,
                       updated_at=excluded.updated_at""",
                    (key, json.dumps(value), time.time()))


def delete(key: str) -> None:
    with db.session() as con:
        con.execute("DELETE FROM chat_state WHERE key=?", (key,))


def prefixed(prefix: str) -> dict:
    """Every key starting with `prefix`, with the prefix removed."""
    try:
        with db.session() as con:
            rows = con.execute("SELECT key, value FROM chat_state WHERE key LIKE ? ESCAPE '\\'",
                               (prefix.replace("%", "\\%").replace("_", "\\_") + "%",)).fetchall()
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for row in rows:
        try:
            out[row["key"][len(prefix):]] = json.loads(row["value"])
        except (TypeError, ValueError):
            continue
    return out
