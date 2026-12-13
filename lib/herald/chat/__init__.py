"""Herald's chat surfaces, independent of the network that carries them.

`bin/herald-chat` is the bridge: it runs every configured transport, one
conversation per thread, with the commands, approvals and recovery the
Telegram bridge had. Everything else that needs to reach the user (notify,
questions, approvals, quizzes) goes through the functions here, from any
process: the transports are HTTP clients (a local signal-cli daemon, a Matrix
homeserver), so nothing needs the bridge to be running to send.

Configuration:

    chat.transports   the enabled networks, in no particular order
                      (default ["signal", "matrix"]); one is used only when
                      it is also configured (Signal: signal.account and
                      signal.owner; Matrix: matrix.homeserver, user_id,
                      owner and the matrix.access_token secret)
    chat.primary      where unsolicited messages go first (default signal);
                      the others are the fallback, in order, when it is not
                      configured or a send to it fails

Keys: `<transport>:<conversation>`; see `base.py`.
"""

from __future__ import annotations

import pathlib
import threading

from .. import config
from .base import Attachment, Event, Sent, Transport, key_for, split_key  # noqa: F401
from . import markdown

KNOWN = ("signal", "matrix")
_instances: dict[str, Transport] = {}
_lock = threading.Lock()


def _build(name: str) -> Transport:
    if name == "signal":
        from .signal import SignalTransport  # noqa: PLC0415
        return SignalTransport()
    if name == "matrix":
        from .matrix import MatrixTransport  # noqa: PLC0415
        return MatrixTransport()
    raise KeyError(name)


def get(name: str) -> Transport:
    """The transport called `name` (one instance per process)."""
    with _lock:
        if name not in _instances:
            _instances[name] = _build(name)
        return _instances[name]


def use(name: str, transport: Transport | None) -> None:
    """Install a transport instance (tests), or drop one with None."""
    with _lock:
        if transport is None:
            _instances.pop(name, None)
        else:
            _instances[name] = transport


def enabled() -> list[str]:
    names = config.get("chat.transports")
    if names is None:
        names = list(KNOWN)
    return [n for n in names if n in KNOWN or n in _instances]


def primary() -> str:
    return config.get("chat.primary") or "signal"


def configured() -> list[str]:
    """Enabled and configured transports, primary first."""
    out = []
    for name in enabled():
        try:
            if get(name).configured():
                out.append(name)
        except Exception:  # noqa: BLE001 -- a broken transport is an absent one
            continue
    first = primary()
    return sorted(out, key=lambda n: (n != first, enabled().index(n)))


def available() -> bool:
    return bool(configured())


def transport_for(topic: str) -> tuple[Transport, str]:
    name, conversation = split_key(topic)
    return get(name), conversation


def home_topic(name: str | None = None, *, create: bool = True) -> str | None:
    """Where unsolicited messages go on one transport (default: the first
    configured one), or None."""
    for candidate in ([name] if name else configured()):
        try:
            conversation = get(candidate).home(create=create)
        except Exception:  # noqa: BLE001
            conversation = None
        if conversation:
            return key_for(candidate, conversation)
    return None


def updates_topic() -> str | None:
    """`chat.updates`, a topic key for digests and alerts, if one is set and
    its transport is configured."""
    topic = config.get("chat.updates")
    if topic and ":" in topic and split_key(topic)[0] in configured():
        return topic
    return None


def send(topic: str, text: str, *, as_markdown: bool = True, reply_to: str | None = None,
         quote: dict | None = None) -> Sent:
    """Send Markdown to a topic, split at that network's limit. The result
    lists every message id; `ok` means every piece arrived."""
    transport, conversation = transport_for(topic)
    pieces = markdown.chunks(text, transport.limit) if as_markdown else _plain_chunks(text, transport.limit)
    ids: list[str] = []
    ok, transient, error = True, False, ""
    for i, piece in enumerate(pieces or [""]):
        sent = transport.send(conversation, piece, markdown=as_markdown,
                              reply_to=reply_to if i == 0 else None,
                              **({"quote": quote} if quote and i == 0 else {}))
        ids += sent.message_ids
        if not sent.ok:
            ok, transient, error = False, sent.transient, sent.error
            break
    return Sent(ok=ok, message_ids=ids, transient=transient, error=error)


def _plain_chunks(text: str, limit: int) -> list[str]:
    return [text[i:i + limit] for i in range(0, len(text), limit)] or [""]


def deliver(text: str, *, topic: str | None = None) -> tuple[str | None, Sent]:
    """Unsolicited delivery: `topic` if given, else the updates topic, else
    the primary transport's home, falling back through the others when a
    send fails. Returns (the topic it landed in, result)."""
    tried: list[str] = []
    last = Sent(ok=False, error="no chat transport is configured")
    first = topic or updates_topic()
    candidates = [first] if first else []
    candidates += [t for t in (home_topic(n) for n in configured()) if t]
    for candidate in candidates:
        if candidate in tried:
            continue
        tried.append(candidate)
        try:
            last = send(candidate, text)
        except Exception as exc:  # noqa: BLE001 -- try the next transport
            last = Sent(ok=False, error=f"{type(exc).__name__}: {exc}")
        if last.ok:
            return candidate, last
    return None, last


def send_file(topic: str, path, *, caption: str | None = None) -> Sent:
    transport, conversation = transport_for(topic)
    return transport.send_file(conversation, pathlib.Path(path), caption=caption)


def send_card(kind: str, topic: str, text: str, options=None, *, yes: int | None = None,
              no: int | None = None, ttl: float = 86400, free_text: bool = False,
              as_markdown: bool = True) -> dict | None:
    """File and send a card (see cards.py). Returns it with `message_id`, or
    None if it could not be delivered (the card is then expired)."""
    from . import cards  # noqa: PLC0415
    card = cards.create(kind, topic, text, options, yes=yes, no=no, ttl=ttl, free_text=free_text)
    body = cards.render(card)
    transport, conversation = transport_for(topic)
    if len(body) > transport.limit:
        cards.consume(card["id"], "", "undeliverable")
        raise ValueError("the complete card must fit one message")
    sent = transport.send(conversation, body, markdown=as_markdown)
    if not sent.ok or not sent.message_id:
        cards.consume(card["id"], "", "undeliverable")
        return None
    cards.attach(card["id"], sent.message_id)
    card["message_id"] = sent.message_id
    return card


def limit(topic: str | None = None) -> int:
    """The longest single message on a topic's network (or the smallest of
    the configured ones), for callers that must not be split."""
    if topic:
        return transport_for(topic)[0].limit
    sizes = [get(n).limit for n in configured()] or [2000]
    return min(sizes)
