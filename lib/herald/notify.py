"""Reach the user, on the chat networks (Signal first, Matrix as fallback).

Chat is the one channel: it is where the user reads and replies, so a session
tells them something by saying it there. Unsolicited messages (digests,
alerts, `herald notify`) go to `chat.updates` if set, else to the primary
transport's direct chat with the owner, and fall back to the next configured
transport when that send fails. See `lib/herald/chat/__init__.py`.

Things a turn sends (a file, an approval, a question) go to the conversation
of the chat turn that is running them, read from the topic key the bridge
gives the engine's environment.

The old Telegram names (`telegram`, `telegram_document`, `telegram_photo`)
remain as aliases because extensions call them.
"""

from __future__ import annotations

import os
import pathlib

from . import chat, db

#: The shortest per-message limit among the configured transports, for
#: callers that must fit one message. Read `limit()` for the live value.
LIMIT = 2000


def limit(topic: str | None = None) -> int:
    try:
        return chat.limit(topic)
    except Exception:  # noqa: BLE001
        return LIMIT


def _record(channel: str, title: str, body: str, ok: bool) -> None:
    try:
        with db.session() as con:
            con.execute(
                "INSERT INTO notifications (ts, channel, priority, title, body, ok)"
                " VALUES (?, ?, 'default', ?, ?, ?)",
                (db.now(), channel, title[:120], body, int(ok)))
    except Exception:  # noqa: BLE001 -- the record never costs the message
        pass


def own_topic() -> str | None:
    """The chat topic of the turn this process belongs to, exactly, from the
    environment the bridge's engine runs in; None outside a chat turn."""
    for name in ("HERALD_CHAT_TOPIC", "HERALD_TELEGRAM_TOPIC"):
        value = os.environ.get(name, "")
        if ":" in value:
            try:
                transport, _ = chat.split_key(value)
            except ValueError:
                continue
            if transport in chat.KNOWN:
                return value
    return None


def live_topic() -> str | None:
    """The topic whose turn is running now: this process's own, else the one
    chat turn that is live, if exactly one is. Ambiguous means None."""
    own = own_topic()
    if own:
        return own
    try:
        from . import activity  # noqa: PLC0415
        live = [t["key"] for t in activity.active() if t.get("service") == "chat"]
    except Exception:  # noqa: BLE001
        return None
    return live[0] if len(live) == 1 else None


def push(title: str, message: str, *, priority: str = "default",
         tags: str | None = None, click: str | None = None,
         actions: list[dict] | None = None, record: bool = True) -> bool:
    """Tell the user. Returns whether it landed.

    `priority`, `tags`, `click` and `actions` are accepted and ignored: they
    were ntfy's, and callers (including extensions) still pass them."""
    return send(f"**{title}**\n\n{message}" if title else message, record=record)


def send(text: str, *, record: bool = True, topic: str | None = None,
         thread_id=None) -> bool:
    """Send Markdown. `topic` None means wherever unsolicited things go.

    `thread_id` is the Telegram-era argument; a string topic key passed there
    is honoured, anything else ignored."""
    if topic is None and isinstance(thread_id, str) and ":" in thread_id:
        topic = thread_id
    where, sent = chat.deliver(text, topic=topic)
    if record:
        _record(where.split(":", 1)[0] if where else "chat",
                text.splitlines()[0] if text else "", text, sent.ok)
    return sent.ok


telegram = send  # extensions still call notify.telegram(text)


def _file(path, caption: str | None, topic: str | None, kind: str, record: bool) -> bool:
    path = pathlib.Path(path)
    candidates = [topic] if topic else []
    live = live_topic()
    if live and live not in candidates:
        candidates.append(live)
    for name in chat.configured():
        home = chat.home_topic(name)
        if home and home not in candidates:
            candidates.append(home)
    ok, where = False, None
    for candidate in candidates:
        try:
            ok = chat.send_file(candidate, path, caption=caption).ok
        except Exception:  # noqa: BLE001 -- try the next one
            ok = False
        if ok:
            where = candidate
            break
    if record:
        _record(where.split(":", 1)[0] if where else "chat", f"{kind}: {path.name}", caption or "", ok)
    return ok


def photo(path, *, caption: str | None = None, topic: str | None = None,
          record: bool = True, thread_id=None) -> bool:
    """Send an image or video into the conversation that asked (a running
    chat turn), else where unsolicited things go."""
    return _file(path, caption, topic, "image", record)


def document(path, *, caption: str | None = None, topic: str | None = None,
             record: bool = True, verbatim: bool = False, thread_id=None) -> bool:
    """Send a file as a document. The user reads Herald from a phone; a report
    that only exists as a file on the server does not exist from there.
    `verbatim` is accepted for compatibility: files are sent as they are."""
    return _file(path, caption, topic, "document", record)


telegram_photo = photo
telegram_document = document


def ask_topic() -> str | None:
    """Where an approval or question goes: the asking chat turn's own topic,
    never the liveness guess (a cycle's approval routed into whichever topic
    happens to be busy would be worse than the updates topic)."""
    return own_topic() or chat.updates_topic() or chat.home_topic()


def ask(approval_id: int, text: str, *, yes: str = "Yes, do it",
        no: str = "No", topic: str | None = None, plain: bool = False,
        thread_id=None) -> bool:
    """Put a red-tier action in front of the user as an approval card.

    Pairs with lib/herald/approvals.py: this only asks. The owner's answer is
    recorded by the chat bridge and acted on by whichever process is waiting,
    so a notification cannot itself cause anything to happen.
    """
    topic = topic or ask_topic()
    if not topic:
        return False
    try:
        card = chat.send_card("approval", topic, text,
                              [(yes, f"approve:{approval_id}"), (no, f"deny:{approval_id}")],
                              yes=0, no=1, ttl=7 * 86400, as_markdown=not plain)
    except ValueError:
        if plain:
            raise ValueError("a literal approval cannot be truncated")
        raise
    ok = card is not None
    _record(topic.split(":", 1)[0], f"approval {approval_id}", text, ok)
    return ok


def buttons(text: str, rows: list[list[tuple[str, str]]], *, topic: str | None = None,
            kind: str = "choice", thread_id=None) -> bool:
    """A message with choices, each `(label, data)`. The owner's answer reaches
    the bridge, which routes it by `data`'s prefix; this only sends."""
    topic = topic or chat.updates_topic() or chat.home_topic()
    if not topic:
        return False
    options = [option for row in rows for option in row]
    card = chat.send_card(kind, topic, text, options, ttl=7 * 86400)
    ok = card is not None
    _record(topic.split(":", 1)[0], text.splitlines()[0] if text else "", text, ok)
    return ok


def tell(title: str, body: str, *, priority: str = "default",
         tags: str | None = None, click: str | None = None,
         topic: str | None = None, thread_id=None) -> str:
    """Reach the user once. Returns the transport it landed on, or "nowhere"."""
    message = f"**{title}**\n\n{body}" if title else body
    where, sent = chat.deliver(message, topic=topic)
    _record(where.split(":", 1)[0] if where else "chat", title or (body.splitlines() or [""])[0],
            message, sent.ok)
    return where.split(":", 1)[0] if sent.ok and where else "nowhere"
