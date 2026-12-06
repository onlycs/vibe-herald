"""Messages that ask for an answer, on networks with no buttons.

Telegram had inline keyboards: a tap carried opaque callback data and the
sender's id. Signal has nothing like them, and Matrix's only equivalent is a
reaction. So every message that asks (a red-action approval, a `herald ask`
question, the /models picker, a usage-limit choice, a quiz step) is a *card*:
a row in `chat_cards` with a short code, the options as (label, data) pairs,
and the message id it was sent as. The owner answers a card by

- replying with its code: `yes A7`, `no A7`, `Q3 2`, `A7 no`;
- quoting (Signal) or replying to (Matrix) the card with yes, no, an option
  number or an option's label;
- reacting to it: 👍 / 👎 for yes and no, 1️⃣ 2️⃣ 3️⃣... for an option;
- for a picker (kind `menu`) only, sending a bare number while it is the
  newest open picker in that conversation.

`resolve()` turns any of those into the option's `data`, the same routing
string a Telegram button carried (`approve:7`, `question:3:1`, `model:<t>:4`),
and the bridge dispatches on it exactly as it did on a tap. What stays true:

- The bridge authenticates the sender as the configured owner before any of
  this runs, and a card answers only in the conversation it was sent to.
- `consume()` claims a card atomically, so one answer is one action and a
  repeated reply, reaction or code does nothing.
- Cards expire (`expires_at`); an expired card answers nothing.
- A bare "yes" with no code and no quote is never an answer: it could be
  meant for the conversation.
- The surface records the decision; it never performs the action. Approvals
  and questions keep their own atomic state in their own tables.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata

from .. import db
from .base import split_key

PREFIX = {"approval": "A", "question": "Q", "menu": "M", "choice": "C"}
YES = {"yes", "y", "yeah", "yep", "approve", "approved", "ok", "okay", "confirm", "do it",
       "👍", "✅", "✔", "☑"}
NO = {"no", "n", "nope", "deny", "denied", "decline", "declined", "reject", "cancel",
      "👎", "❌", "✖", "🚫"}
KEYCAPS = ["1⃣", "2⃣", "3⃣", "4⃣", "5⃣", "6⃣", "7⃣",
           "8⃣", "9⃣", "\U0001f51f"]
CODE = r"[AQMCaqmc]\d{1,7}"
_ANSWER = r"(?:\d{1,2}|yes|y|no|n|ok|okay|approve|approved|deny|denied|decline|declined)"
_CODE_REPLY = re.compile(rf"^\s*(?:(?P<a1>{_ANSWER})\s*[,:]?\s+(?P<c1>{CODE})|(?P<c2>{CODE})\s*[,:]?\s+(?P<a2>.+?))\s*[.!]?\s*$",
                         re.I | re.S)


def _norm_emoji(text: str) -> str:
    """Drop variation selectors and skin tones, so 👍🏽 and 👍 agree."""
    return "".join(ch for ch in (text or "") if ch not in "️︎"
                   and not 0x1F3FB <= ord(ch) <= 0x1F3FF).strip()


def _number_from_emoji(emoji: str) -> int | None:
    e = _norm_emoji(emoji)
    for i, cap in enumerate(KEYCAPS):
        if e == cap.replace("️", ""):
            return i + 1
    return None


REACT_PREFIX = "react-"


def reaction_only(card: dict) -> bool:
    """A card only the owner's 👍 or 👎 reaction can answer (herald dev and
    homelab): its options' data start with `react-`."""
    return bool(card.get("options")) and all(d.startswith(REACT_PREFIX) for _, d in card["options"])


def reaction_choice(card: dict, emoji: str) -> int | None:
    """👍 is yes and 👎 is no, exactly; nothing else answers a reaction-only card."""
    e = _norm_emoji(emoji)
    if e == "👍":
        return int(card["yes"])
    if e == "👎":
        return int(card["no"])
    return None


def footer(card: dict) -> str:
    """The instructions under a card, written for what this card accepts."""
    code = card["code"]
    options = card["options"]
    lines: list[str] = []
    yes_no = card.get("yes") is not None and card.get("no") is not None
    if reaction_only(card):
        return f"React 👍 to approve or 👎 to reject ({code}). Typed answers do not count."
    if options and not yes_no:
        lines += [f"{i + 1}. {label}" for i, (label, _) in enumerate(options)]
        lines.append("")
    if yes_no:
        lines.append(f"Reply `yes {code}` or `no {code}`, quote this message with yes or no, "
                     f"or react 👍 / 👎.")
    elif options:
        last = min(len(options), len(KEYCAPS))
        react = f"react {KEYCAPS[0]}" + (f"–{KEYCAPS[last - 1]}" if last > 1 else "")
        bare = "send the number, " if card["kind"] == "menu" else ""
        lines.append(f"Reply `{code} <number>`, {bare}quote this message with a number, or {react}.")
    if card.get("free_text"):
        lines.append("Or quote this message to answer in your own words.")
    if not lines:
        lines.append(f"Quote this message to answer ({code}).")
    return "\n".join(lines)


def render(card: dict) -> str:
    """The card's Markdown: its text, its options and how to answer, with the
    code in the last line so it is visible in a notification preview too."""
    return f"{card['text'].rstrip()}\n\n{footer(card)}"


def _row(row) -> dict | None:
    if row is None:
        return None
    card = dict(row)
    card["options"] = json.loads(card["options"] or "[]")
    card["free_text"] = bool(card.get("free_text"))
    return card


def create(kind: str, topic: str, text: str, options: list[tuple[str, str]] | None = None, *,
           yes: int | None = None, no: int | None = None, ttl: float = 86400,
           free_text: bool = False) -> dict:
    """File a card and return it (with `code`); `send()` then delivers it."""
    if kind not in PREFIX:
        raise ValueError(f"unknown card kind {kind!r}")
    options = [(str(label), str(data)) for label, data in (options or [])]
    transport, conversation = split_key(topic)
    now = time.time()
    with db.session() as con:
        cid = con.execute(
            "INSERT INTO chat_cards (kind, transport, conversation, text, options, yes, no, free_text,"
            " created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (kind, transport, conversation, text, json.dumps(options),
             None if yes is None else str(yes), None if no is None else str(no), int(free_text),
             now, now + ttl)).lastrowid
        code = f"{PREFIX[kind]}{cid}"
        con.execute("UPDATE chat_cards SET code=? WHERE id=?", (code, cid))
    return get(cid)


def attach(card_id: int, message_id: str) -> None:
    with db.session() as con:
        con.execute("UPDATE chat_cards SET message_id=? WHERE id=?", (str(message_id), card_id))


def get(card_id: int) -> dict | None:
    with db.session() as con:
        card = _row(con.execute("SELECT * FROM chat_cards WHERE id=?", (card_id,)).fetchone())
    return card


def by_code(code: str) -> dict | None:
    with db.session() as con:
        card = _row(con.execute("SELECT * FROM chat_cards WHERE code=?", (code.upper(),)).fetchone())
    return card


def by_message(topic: str, message_id: str) -> dict | None:
    transport, conversation = split_key(topic)
    with db.session() as con:
        card = _row(con.execute(
            "SELECT * FROM chat_cards WHERE transport=? AND conversation=? AND message_id=? ORDER BY id DESC",
            (transport, conversation, str(message_id))).fetchone())
    return card


def latest_menu(topic: str, *, within: float = 3600) -> dict | None:
    """The newest open picker in a conversation, for a bare-number reply."""
    transport, conversation = split_key(topic)
    with db.session() as con:
        card = _row(con.execute(
            "SELECT * FROM chat_cards WHERE transport=? AND conversation=? AND kind='menu'"
            " AND consumed_at IS NULL AND expires_at>? AND created_at>? AND message_id IS NOT NULL"
            " ORDER BY id DESC LIMIT 1",
            (transport, conversation, time.time(), time.time() - within)).fetchone())
    return card


def is_open(card: dict) -> bool:
    return bool(card) and card.get("consumed_at") is None and card.get("expires_at", 0) > time.time()


def parse_code_reply(text: str) -> tuple[str, str] | None:
    """`yes A7`, `A7 no`, `Q3 2`, `2 Q3` -> (code, answer), else None."""
    m = _CODE_REPLY.match(text or "")
    if not m:
        return None
    code = (m.group("c1") or m.group("c2")).upper()
    answer = (m.group("a1") or m.group("a2") or "").strip()
    return code, answer


def choose(card: dict, answer: str = "", *, emoji: str | None = None) -> int | None:
    """Which option an answer picks, or None if it picks none of them."""
    options = card["options"]
    if emoji is not None:
        e = _norm_emoji(emoji)
        if card.get("yes") is not None and e in {_norm_emoji(x) for x in YES}:
            return int(card["yes"])
        if card.get("no") is not None and e in {_norm_emoji(x) for x in NO}:
            return int(card["no"])
        n = _number_from_emoji(emoji)
        if n is not None and 1 <= n <= len(options):
            return n - 1
        return None
    word = unicodedata.normalize("NFKC", answer or "").strip().strip(".!").strip().lower()
    if not word:
        return None
    if card.get("yes") is not None and (word in YES or _norm_emoji(word) in YES):
        return int(card["yes"])
    if card.get("no") is not None and (word in NO or _norm_emoji(word) in NO):
        return int(card["no"])
    if word.isdigit() and 1 <= int(word) <= len(options):
        return int(word) - 1
    for i, (label, _) in enumerate(options):
        if word == label.strip().lower():
            return i
    return None


def consume(card_id: int, choice: str, by: str) -> bool:
    """Claim a card. False if it was already answered or has expired."""
    with db.session() as con:
        return con.execute(
            "UPDATE chat_cards SET consumed_at=?, consumed_by=?, choice=?"
            " WHERE id=? AND consumed_at IS NULL AND expires_at>?",
            (time.time(), by, choice, card_id, time.time())).rowcount > 0


def retire(topic: str, kind: str = "menu", *, data_prefix: str | None = None) -> int:
    """Close a conversation's open cards of one kind (a newer picker replaced
    them). Returns how many."""
    transport, conversation = split_key(topic)
    closed = 0
    with db.session() as con:
        for row in con.execute("SELECT id, options FROM chat_cards WHERE transport=? AND conversation=?"
                               " AND kind=? AND consumed_at IS NULL", (transport, conversation, kind)).fetchall():
            options = json.loads(row["options"] or "[]")
            if data_prefix and not any(d.startswith(data_prefix) for _, d in options):
                continue
            closed += con.execute("UPDATE chat_cards SET consumed_at=?, consumed_by='superseded'"
                                  " WHERE id=? AND consumed_at IS NULL", (time.time(), row["id"])).rowcount
    return closed
