"""The transport interface every chat surface implements.

A transport is one messaging network (Signal, Matrix) seen from Herald's
side. The bridge, notify, questions and approvals talk to this interface and
never to a network's own API, so adding or removing a network touches one
module.

Identity is normalised to strings:

- a *conversation* is the transport's own id for a chat: `dm` for Signal's
  one-to-one chat with the owner, `g.<base64 group id>` for a Signal group, a
  room id (`!abc:server`) for Matrix.
- a *key* is `<transport>:<conversation>`, which is what the bridge calls a
  topic. `signal:dm`, `signal:g.AbC=`, `matrix:!abc:example.org`. Splitting on
  the first colon gives both halves back, whatever the conversation contains.
- a *message id* is a string unique within its conversation: Signal's send
  timestamp in milliseconds, Matrix's event id.
"""

from __future__ import annotations

import dataclasses
import pathlib
from typing import Callable, Iterable


def key_for(transport: str, conversation: str) -> str:
    return f"{transport}:{conversation}"


def split_key(key: str) -> tuple[str, str]:
    transport, sep, conversation = (key or "").partition(":")
    if not sep or not transport or not conversation:
        raise ValueError(f"not a chat key: {key!r}")
    return transport, conversation


@dataclasses.dataclass
class Attachment:
    """A file that came in with a message, or is going out with one.

    Incoming: `path` is set once the transport has the bytes on disk
    (signal-cli writes them itself; Matrix downloads on request), otherwise
    `ref` is whatever the transport needs to fetch it.
    """
    filename: str = ""
    content_type: str = ""
    size: int | None = None
    path: str | None = None
    ref: str | None = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Attachment":
        fields = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in (data or {}).items() if k in fields})


@dataclasses.dataclass
class Event:
    """One thing that arrived: a message, an edit of one, or a reaction.

    `kind` is `message`, `reaction` or `membership` (the bot was added to a
    conversation). `reply_to` is the message this one quotes or replies to.
    For a reaction, `reply_to` is the message reacted to, `text` the emoji,
    and `removed` says whether it was taken back.

    `cursor` is the transport's acknowledgement token (an SSE event id, a
    Matrix sync batch). The bridge saves it only after the event is journaled.

    `expires_in` is the conversation's disappearing-messages timer as the
    message carries it, in seconds (0: off; None: the network does not say,
    as on Matrix). Kind `timer` is a change of that timer and nothing else
    (`expires_in` is the new value).
    """
    transport: str
    conversation: str
    kind: str = "message"
    message_id: str = ""
    sender: str = ""
    text: str = ""
    ts: float = 0.0
    attachments: list[Attachment] = dataclasses.field(default_factory=list)
    reply_to: str | None = None
    removed: bool = False
    edited: bool = False
    location: dict | None = None
    is_group: bool = False
    expires_in: int | None = None
    cursor: str | None = None
    extra: dict = dataclasses.field(default_factory=dict)

    @property
    def key(self) -> str:
        return key_for(self.transport, self.conversation)

    @property
    def timed(self) -> bool:
        """A disappearing message (or a timer turned on): never recorded."""
        return bool(self.expires_in) and self.expires_in > 0

    def to_dict(self) -> dict:
        data = dataclasses.asdict(self)
        data["attachments"] = [a.to_dict() for a in self.attachments]
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Event":
        fields = {f.name for f in dataclasses.fields(cls)}
        values = {k: v for k, v in (data or {}).items() if k in fields}
        values["attachments"] = [Attachment.from_dict(a) for a in values.get("attachments") or []]
        return cls(**values)


@dataclasses.dataclass
class Sent:
    """The result of a send or an edit. `ok` False with `transient` True means
    retry later; False without it means the network refused for good."""
    ok: bool
    message_ids: list[str] = dataclasses.field(default_factory=list)
    transient: bool = False
    error: str = ""

    @property
    def message_id(self) -> str | None:
        return self.message_ids[-1] if self.message_ids else None


class Transport:
    """What a chat network must provide.

    Methods that a network lacks return `Sent(ok=False)` (or do nothing for
    the indicator), and the capability flags let callers avoid them.
    """

    name: str = ""
    #: the longest text one message carries, in characters
    limit: int = 2000
    #: whether `edit` works at all, and how many times one message may be
    #: edited (None: no limit)
    can_edit: bool = True
    max_edits: int | None = None
    #: least seconds between two edits of the same message
    edit_interval: float = 4.0
    #: seconds the typing indicator lasts without a refresh
    typing_ttl: float = 10.0

    # -- configuration -------------------------------------------------------

    def configured(self) -> bool:
        raise NotImplementedError

    def owner(self) -> str | None:
        raise NotImplementedError

    def is_owner(self, sender: str) -> bool:
        raise NotImplementedError

    def from_owner(self, event: "Event") -> bool:
        """Whether an event was sent by the owner, under any of the ids the
        network gave for its sender (Signal reports a number and an ACI)."""
        return any(s and self.is_owner(s) for s in [event.sender, *event.extra.get("aliases", [])])

    def home(self, *, create: bool = True) -> str | None:
        """The conversation unsolicited messages go to: the owner's direct
        chat. `create` lets a transport that has none open one."""
        raise NotImplementedError

    # -- sending -------------------------------------------------------------

    def send(self, conversation: str, text: str, *, markdown: bool = True,
             reply_to: str | None = None, txn: str | None = None,
             quote: dict | None = None) -> Sent:
        """One message. The caller splits; `text` fits `limit`. `txn` is a
        stable id for a retried send, where the network can deduplicate.
        `quote` ({"id", "author", "text"}) shows the message as a reply that
        quotes that earlier one (Signal's quote, Matrix's in-reply-to);
        `reply_to` alone is the network's default threading, if any."""
        raise NotImplementedError

    def edit(self, conversation: str, message_id: str, text: str, *,
             markdown: bool = True) -> Sent:
        raise NotImplementedError

    def delete(self, conversation: str, message_id: str) -> Sent:
        raise NotImplementedError

    def send_file(self, conversation: str, path: pathlib.Path, *,
                  caption: str | None = None) -> Sent:
        raise NotImplementedError

    def react(self, conversation: str, message_id: str, emoji: str, *,
              author: str | None = None, remove: bool = False) -> Sent:
        """React to a message (`author` wrote it). The returned id is the
        reaction itself, where the network gives it one (Matrix)."""
        raise NotImplementedError

    #: Whether a new reaction from Herald replaces its previous one on the same
    #: message (Signal: one reaction per sender per message). Where it does not
    #: (Matrix), the old reaction is removed by deleting (redacting) its event.
    replaces_reactions: bool = False

    def unreact(self, conversation: str, message_id: str, emoji: str, *,
                author: str | None = None, reaction_id: str | None = None) -> Sent:
        """Take back Herald's reaction: Signal by emoji, Matrix by redacting
        the reaction's own event."""
        if reaction_id:
            return self.delete(conversation, reaction_id)
        return self.react(conversation, message_id, emoji, author=author, remove=True)

    def typing(self, conversation: str, on: bool = True) -> None:
        raise NotImplementedError

    # -- conversations -------------------------------------------------------

    def list_threads(self) -> list[dict]:
        """[{conversation, name, members, eligible}] for every conversation
        the bot is in. `eligible` means only the owner and the bot are in it."""
        raise NotImplementedError

    def create_thread(self, name: str) -> str:
        """Open a new conversation containing the owner and the bot."""
        raise NotImplementedError

    def eligible(self, conversation: str) -> bool:
        """Whether Herald may talk in this conversation: the owner's direct
        chat, or a group or room whose only human member is the owner."""
        raise NotImplementedError

    def maintain(self) -> list[str]:
        """Periodic housekeeping (accepting the owner's invitations). Returns
        the conversations it joined."""
        return []

    # -- receiving -----------------------------------------------------------

    def fetch(self, attachment: Attachment, dest_dir: pathlib.Path) -> pathlib.Path | None:
        """Put an incoming attachment's bytes under `dest_dir`."""
        raise NotImplementedError

    def receive(self, cursor: str | None, stop) -> Iterable[Event]:
        """Yield events from `cursor` on, blocking, until `stop.is_set()`.

        Reconnects on its own. Every yielded event carries the cursor that,
        saved, makes the next call resume after it.
        """
        raise NotImplementedError


#: how a transport is constructed, by name; filled in by the package
Factory = Callable[[], Transport]
