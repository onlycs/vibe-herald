"""Approval tokens for prompts to the dev and homelab write sessions.

A prompt that can change Herald's code or the cluster is sent only with a
token minted when the owner's 👍 on its card is recorded, and the runner
(`devwork.run`) checks the token in code before anything reaches OpenCode:

    token = HMAC-SHA256(key, approval id | target | kind | session | new session
                             | sha256(exact prompt text) | expiry)

so a prompt whose text, target or session was changed after the 👍 is refused,
as is one with no token, an expired one, or one already sent (each approval
id is consumed once per key). A second MAC (`card_mac`) is taken over the same
fields when the card is posted and checked when the 👍 arrives, so a payload
edited between the card and the reaction is caught too: the bridge posts a
fresh card showing what is there now.

**Where the key lives.** `key()` is 32 random bytes made in the memory of the
process that asks for it first, and never written anywhere. Only the chat
bridge (bin/herald-chat) mints and checks, and it runs in the `herald`
container. Herald's chat-turn sessions run their tools in the `mcp` sidecar
(herald-mcp), a separate container with its own process namespace, so they
cannot read that process's memory or environment. They can write the shared
database (approvals, agent_runs), which is exactly what the token makes
useless: a forged, edited or replayed row has no valid token. A restart makes
a new key, so tokens minted before it are void (prompts still queued then are
refused and reported; cards still pending are re-posted on their 👍).

What this does not cover, plainly: anything that holds the OpenCode server's
password can prompt any session directly, around this check. The bridge's
container holds it (and code that runs there, such as a personal extension on
the shared volume, could read it); so does the OpenCode pod itself. Closing that
needs the password moved behind a proxy in its own pod that alone talks to
OpenCode and enforces these tokens for write sessions (docs/fork-plan.md D6).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time

TTL = 24 * 3600

_key: bytes | None = None
_lock = threading.Lock()
_consumed: set[int] = set()


class TokenError(PermissionError):
    """A write prompt without a valid approval token. The message says why."""


def key() -> bytes:
    global _key
    with _lock:
        if _key is None:
            _key = os.urandom(32)
        return _key


def text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _fields(approval_id: int, *, target: str, kind: str, session: str | None,
            new_session: bool, text: str) -> str:
    return "|".join([str(int(approval_id)), target, kind, session or "-",
                     "new" if new_session else "same", text_hash(text)])


def _mac(purpose: str, body: str) -> str:
    return hmac.new(key(), f"{purpose}|{body}".encode(), hashlib.sha256).hexdigest()


def card_mac(approval_id: int, **fields) -> str:
    """Taken when a card is posted, over what the card shows."""
    return _mac("card", _fields(approval_id, **fields))


def card_ok(approval_id: int, mac: str | None, **fields) -> bool:
    return bool(mac) and hmac.compare_digest(str(mac), card_mac(approval_id, **fields))


def mint(approval_id: int, *, ttl: float = TTL, now: float | None = None, **fields) -> tuple[str, float]:
    """A token for one approved prompt. Returns (token, expiry)."""
    expiry = int((now or time.time()) + ttl)
    return f"v1.{expiry}.{_mac('run', _fields(approval_id, **fields) + f'|{expiry}')}", float(expiry)


def check(approval_id: int, token: str | None, *, now: float | None = None, **fields) -> None:
    """Raise TokenError unless `token` was minted for exactly these fields and
    is unexpired. Does not consume it (see `consume`)."""
    if not token:
        raise TokenError("no approval token: every write prompt needs the owner's 👍 on its card")
    try:
        version, expiry, mac = str(token).split(".", 2)
        expiry_i = int(expiry)
    except ValueError:
        raise TokenError("malformed approval token") from None
    if version != "v1":
        raise TokenError("unknown approval token version")
    want = _mac("run", _fields(approval_id, **fields) + f"|{expiry_i}")
    if not hmac.compare_digest(mac, want):
        raise TokenError("the approval token does not match this prompt (its text, target or session "
                         "changed after the 👍, or Herald restarted since)")
    if (now or time.time()) > expiry_i:
        raise TokenError("the approval token has expired")


def consume(approval_id: int) -> None:
    """Mark a token used, once. Raises TokenError on a replay."""
    with _lock:
        if int(approval_id) in _consumed:
            raise TokenError(f"approval {approval_id} was already sent once; a replay is refused")
        _consumed.add(int(approval_id))


def _reset_for_tests() -> None:
    global _key
    with _lock:
        _key = None
        _consumed.clear()
