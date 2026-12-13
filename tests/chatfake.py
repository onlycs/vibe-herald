"""An in-memory chat transport for tests, and helpers to install it.

Each FakeTransport records what Herald sent (`sent`, `edits`, `files`,
`reactions`, `typing_calls`) and can be told to fail the next sends.
"""

from __future__ import annotations

import itertools
import pathlib

from herald import chat
from herald.chat.base import Attachment, Event, Sent, Transport

_ids = itertools.count(1_700_000_000_000)


class FakeTransport(Transport):
    def __init__(self, name: str = "signal", owner: str = "+15550002", *, limit: int = 2000,
                 max_edits: int | None = None, can_edit: bool = True, home: str = "dm"):
        self.name = name
        self._owner = owner
        self.limit = limit
        self.max_edits = max_edits
        self.can_edit = can_edit
        self.edit_interval = 0.0
        self.typing_ttl = 0.0
        # Signal: one reaction per sender, removed by emoji. Matrix: each
        # reaction is an event, removed by redacting it (delete).
        self.replaces_reactions = name == "signal"
        self._home = home
        self.sent: list[tuple[str, str, str]] = []
        self.edits: list[tuple[str, str, str]] = []
        self.files: list[tuple[str, str, str | None]] = []
        self.reactions: list[tuple[str, str, str]] = []
        self.deleted: list[tuple[str, str]] = []
        self.unreacted: list[tuple[str, str, str]] = []           # removed by emoji (Signal)
        self.reaction_ids: dict[str, tuple[str, str, str]] = {}  # reaction event id -> what
        self.reaction_log: list[tuple] = []
        self.reply_to: dict[str, str | None] = {}       # sent message id -> what it replied to
        self.quotes: dict[str, dict | None] = {}        # sent message id -> the quote it showed
        self.typing_calls: list[tuple[str, bool]] = []
        self.created: list[str] = []
        self.foreign: set[str] = set()
        self.fail = 0
        self.transient = True
        self.events: list[Event] = []

    # configuration
    def configured(self) -> bool:
        return True

    def owner(self):
        return self._owner

    def is_owner(self, sender: str) -> bool:
        return sender == self._owner

    def home(self, *, create: bool = True):
        return self._home

    # sending
    def _ok(self) -> Sent | None:
        if self.fail:
            self.fail -= 1
            return Sent(ok=False, transient=self.transient, error="down")
        return None

    def send(self, conversation, text, *, markdown=True, reply_to=None, txn=None, quote=None):
        failed = self._ok()
        if failed:
            return failed
        mid = str(next(_ids))
        self.sent.append((conversation, text, mid))
        self.reply_to[mid] = reply_to
        self.quotes[mid] = quote
        return Sent(ok=True, message_ids=[mid])

    def edit(self, conversation, message_id, text, *, markdown=True):
        failed = self._ok()
        if failed:
            return failed
        self.edits.append((conversation, message_id, text))
        return Sent(ok=True, message_ids=[message_id])

    def delete(self, conversation, message_id):
        self.deleted.append((conversation, message_id))
        self.reaction_log.append(("redact", conversation, None, None, message_id))
        return Sent(ok=True)

    def send_file(self, conversation, path, *, caption=None):
        failed = self._ok()
        if failed:
            return failed
        mid = str(next(_ids))
        self.files.append((conversation, str(path), caption))
        return Sent(ok=True, message_ids=[mid])

    def react(self, conversation, message_id, emoji, *, author=None, remove=False):
        if remove:
            self.unreacted.append((conversation, message_id, emoji))
            self.reaction_log.append(("remove", conversation, message_id, emoji, None))
            return Sent(ok=True)
        self.reactions.append((conversation, message_id, emoji))
        rid = f"r{next(_ids)}"
        self.reaction_ids[rid] = (conversation, message_id, emoji)
        self.reaction_log.append(("react", conversation, message_id, emoji, rid))
        return Sent(ok=True, message_ids=[rid])

    def unreact(self, conversation, message_id, emoji, *, author=None, reaction_id=None):
        if self.replaces_reactions:
            return self.react(conversation, message_id, emoji, author=author, remove=True)
        return super().unreact(conversation, message_id, emoji, author=author, reaction_id=reaction_id)

    def shown(self, conversation, message_id):
        """Herald's reactions on a message as the owner sees them now, from
        the ordered log of reacts, removals and redactions."""
        now: dict[str, str] = {}                   # reaction id or emoji -> emoji
        for op, conv, mid, emoji, rid in self.reaction_log:
            if op == "redact":
                now.pop(rid, None)
                continue
            if (conv, mid) != (conversation, message_id):
                continue
            if op == "remove":
                now = {k: v for k, v in now.items() if v != emoji}
            elif self.replaces_reactions:
                now = {emoji: emoji}
            else:
                now[rid] = emoji
        return sorted(now.values())

    def typing(self, conversation, on=True):
        self.typing_calls.append((conversation, on))

    # conversations
    def list_threads(self):
        return [{"conversation": "dm", "name": "General", "eligible": True},
                *({"conversation": c, "name": c, "eligible": True} for c in self.created)]

    def create_thread(self, name):
        conversation = f"g.new{len(self.created) + 1}"
        self.created.append(conversation)
        return conversation

    def eligible(self, conversation):
        return conversation not in self.foreign

    # receiving
    def fetch(self, attachment: Attachment, dest_dir: pathlib.Path):
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / (attachment.filename or "file.bin")
        dest.write_bytes(b"data")
        return dest

    def receive(self, cursor, stop):
        yield from self.events

    # test helpers
    def texts(self, conversation: str | None = None) -> list[str]:
        return [t for c, t, _ in self.sent if conversation is None or c == conversation]

    def last(self) -> tuple[str, str, str]:
        return self.sent[-1]


def install(*transports: FakeTransport) -> None:
    for name in chat.KNOWN:
        chat.use(name, None)
    for t in transports:
        chat.use(t.name, t)


def uninstall() -> None:
    for name in chat.KNOWN:
        chat.use(name, None)
