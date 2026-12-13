"""Signal, through a signal-cli daemon's JSON-RPC over HTTP.

signal-cli (v0.14.10 or later) runs in the same container as a supervisor job
(`setup/services.py`):

    signal-cli --data-dir <signal.data_dir> -a <signal.account> \\
        daemon --http 127.0.0.1:8080 --receive-mode on-start

and exposes `POST /api/v1/rpc` for calls (send, sendReaction, sendTyping,
updateGroup, listGroups, remoteDelete) and `GET /api/v1/events`, a
Server-Sent Events stream of incoming envelopes. Each event has an id and the
daemon keeps the last 1000 in memory: a client reconnecting with
`Last-Event-ID` gets what it missed. The bridge saves that id only after an
event is journaled, so a bridge restart loses nothing the daemon still holds.
A daemon restart while the bridge is down does lose what the daemon had
received and not yet streamed; that is the gap of `--receive-mode on-start`.

Conversations: `dm` is the one-to-one chat with the owner, Herald's "General".
`g.<group id>` is a Signal group. Herald talks in a group only while the owner
is a member and the only other member is the bot; a group with anybody else in
it is ignored, because everything said there would be read by them too.

Formatting is plain text plus `textStyle` ranges ("start:length:STYLE", in
UTF-16 code units), converted from Markdown by `chat.markdown.to_signal`.
Edits are sends with `editTimestamp`; Signal clients accept a limited number
of edits per message, so progress edits are capped (`max_edits`).

Message ids are send timestamps (milliseconds), as strings. Received
attachments are written by signal-cli under `<data_dir>/attachments/<id>`;
outgoing ones are sent by file path, which the daemon can read because it
shares the container's filesystem.

Registration is not done here: the account is registered at deploy time.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
import threading
import time
import uuid

import requests

from .. import config
from . import log as chatlog, markdown
from .base import Attachment, Event, Sent, Transport

NAME = "signal"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_TRANSIENT_WORDS = ("rate", "network", "timeout", "timed out", "unavailable", "connection", "retry")


def data_dir() -> pathlib.Path:
    configured = config.get("signal.data_dir")
    return pathlib.Path(os.path.expanduser(configured)) if configured else config.HOME / "signal-cli"


def account() -> str | None:
    return os.environ.get("HERALD_SIGNAL_ACCOUNT") or config.get("signal.account") or None


def rpc_url() -> str:
    return (config.get("signal.rpc_url") or "http://127.0.0.1:8080").rstrip("/")


def daemon_command() -> list[str] | None:
    """The supervisor job that runs signal-cli, or None if Signal is not set up."""
    acct = account()
    if not acct:
        return None
    url = rpc_url()
    listen = re.sub(r"^https?://", "", url).split("/")[0]
    return [config.get("signal.cli") or "signal-cli", "--data-dir", str(data_dir()),
            "-a", acct, "daemon", "--http", listen, "--receive-mode", "on-start",
            "--no-receive-stdout"]


class SignalTransport(Transport):
    name = NAME
    limit = 2000
    can_edit = True
    max_edits = 9          # Signal clients stop applying edits after about ten
    edit_interval = 20.0
    typing_ttl = 10.0      # the indicator lasts 15 s; refresh before it lapses

    def __init__(self, session: requests.Session | None = None):
        self.http = session or requests.Session()
        self._groups: dict[str, dict] = {}
        self._groups_at = 0.0
        self._lock = threading.Lock()

    # -- configuration -------------------------------------------------------

    def configured(self) -> bool:
        return bool(account() and self.owner())

    def owner(self) -> str | None:
        return config.get("signal.owner") or None

    def is_owner(self, sender: str) -> bool:
        owner = self.owner()
        return bool(owner and sender and sender.strip().lower() == owner.strip().lower())

    def _self_ids(self) -> set[str]:
        return {i.lower() for i in (account(), config.get("signal.account_uuid")) if i}

    def home(self, *, create: bool = True) -> str | None:
        return "dm" if self.configured() else None

    # -- RPC -----------------------------------------------------------------

    def rpc(self, method: str, params: dict | None = None, *, timeout: float = 30) -> tuple[dict | None, str, bool]:
        """(result, error, transient). Never raises."""
        body = {"jsonrpc": "2.0", "method": method, "id": uuid.uuid4().hex}
        if params:
            body["params"] = params
        try:
            response = self.http.post(f"{rpc_url()}/api/v1/rpc", json=body, timeout=timeout)
        except requests.RequestException as exc:
            return None, f"signal-cli unreachable ({type(exc).__name__})", True
        if response.status_code >= 500:
            return None, f"signal-cli HTTP {response.status_code}", True
        try:
            data = response.json()
        except ValueError:
            return None, f"signal-cli HTTP {response.status_code}: not JSON", response.status_code >= 500
        if not isinstance(data, dict):
            return None, "signal-cli: unexpected answer", False
        if data.get("error"):
            err = data["error"]
            message = f"{err.get('code', '')} {err.get('message', '')}".strip()
            return None, message, any(w in message.lower() for w in _TRANSIENT_WORDS)
        result = data.get("result")
        return (result if isinstance(result, dict) else {"value": result}), "", False

    def _target(self, conversation: str) -> dict:
        if conversation == "dm":
            owner = self.owner()
            if owner and not _UUID.match(owner) and not owner.startswith("+"):
                return {"username": [owner]}
            return {"recipient": [owner]}
        if conversation.startswith("g."):
            return {"groupId": conversation[2:]}
        raise ValueError(f"not a Signal conversation: {conversation!r}")

    @staticmethod
    def _delivered(result: dict | None) -> tuple[bool, bool, str]:
        """signal-cli reports per-recipient results; (ok, transient, error)."""
        rows = (result or {}).get("results") or []
        if not rows:
            return True, False, ""
        good = [r for r in rows if (r.get("type") or "SUCCESS") == "SUCCESS"]
        if good:
            return True, False, ""
        kinds = ", ".join(sorted({str(r.get("type")) for r in rows}))
        return False, any(k in kinds for k in ("NETWORK", "RATE_LIMIT", "PROOF_REQUIRED")), kinds

    def _send_params(self, conversation: str, text: str, markdown_on: bool) -> dict:
        params = self._target(conversation)
        if markdown_on:
            plain, styles = markdown.to_signal(text)
            params["message"] = plain
            if styles:
                params["textStyle"] = styles
        else:
            params["message"] = text
        return params

    def _call_send(self, method: str, conversation: str, params: dict, log_text: str,
                   log_method: str, message_id: str | None = None) -> Sent:
        result, error, transient = self.rpc(method, params)
        ok = result is not None
        if ok:
            ok, transient, error = self._delivered(result)
        mid = str(result.get("timestamp")) if ok and result and result.get("timestamp") else message_id
        chatlog.sent(NAME, log_method, conversation, message_id=mid, ok=ok,
                     error=error or None, text=log_text)
        if not ok:
            return Sent(ok=False, transient=transient, error=error)
        return Sent(ok=True, message_ids=[mid] if mid else [])

    # -- sending -------------------------------------------------------------

    def send(self, conversation: str, text: str, *, markdown: bool = True,
             reply_to: str | None = None, txn: str | None = None,
             quote: dict | None = None) -> Sent:
        params = self._send_params(conversation, text, markdown)
        if quote and str(quote.get("id") or "").isdigit():
            # signal-cli's quote: the quoted message's timestamp and author,
            # and its text, which recipients show above the reply.
            params["quoteTimestamp"] = int(quote["id"])
            params["quoteAuthor"] = quote.get("author") or account()
            if quote.get("text"):
                params["quoteMessage"] = quote["text"]
        return self._call_send("send", conversation, params, text, "send")

    def edit(self, conversation: str, message_id: str, text: str, *, markdown: bool = True) -> Sent:
        params = self._send_params(conversation, text, markdown)
        params["editTimestamp"] = int(message_id)
        sent = self._call_send("send", conversation, params, text, "edit", message_id)
        # The id that identifies the message (for quotes, reactions and the
        # next edit) stays the original's.
        return Sent(ok=sent.ok, message_ids=[message_id] if sent.ok else [],
                    transient=sent.transient, error=sent.error)

    def delete(self, conversation: str, message_id: str) -> Sent:
        params = dict(self._target(conversation), targetTimestamp=int(message_id))
        return self._call_send("remoteDelete", conversation, params, None, "delete", message_id)

    def send_file(self, conversation: str, path: pathlib.Path, *, caption: str | None = None) -> Sent:
        path = pathlib.Path(path).resolve()
        params = self._send_params(conversation, caption or "", True)
        params["attachments"] = [str(path)]
        sent = self._call_send("send", conversation, params, caption, "send_file")
        return sent

    replaces_reactions = True

    def react(self, conversation: str, message_id: str, emoji: str, *,
              author: str | None = None, remove: bool = False) -> Sent:
        params = dict(self._target(conversation), emoji=emoji,
                      targetAuthor=author or account(), targetTimestamp=int(message_id))
        if remove:
            params["remove"] = True
        return self._call_send("sendReaction", conversation, params, emoji, "react", message_id)

    def unreact(self, conversation: str, message_id: str, emoji: str, *,
                author: str | None = None, reaction_id: str | None = None) -> Sent:
        # A Signal reaction has no id of its own: it is removed by emoji
        # (the reaction's timestamp is not a message that could be deleted).
        return self.react(conversation, message_id, emoji, author=author, remove=True)

    def typing(self, conversation: str, on: bool = True) -> None:
        params = self._target(conversation)
        if not on:
            params["stop"] = True
        self.rpc("sendTyping", params, timeout=10)

    def receipt(self, conversation: str, message_id: str, sender: str) -> None:
        """A read receipt, sent to the sender. Signal delivers receipts one to
        one, so this is the same call in a group topic as in the direct chat."""
        self.rpc("sendReceipt", {"recipient": [sender], "targetTimestamp": [int(message_id)],
                                 "type": "read"}, timeout=10)

    # -- conversations -------------------------------------------------------

    @staticmethod
    def _members(members) -> list[set[str]]:
        """One set of ids per member: newer signal-cli lists {number, uuid}."""
        out = []
        for m in members or []:
            if isinstance(m, str):
                out.append({m.lower()})
            elif isinstance(m, dict):
                ids = {str(v).lower() for k, v in m.items() if k in ("number", "uuid") and v}
                if ids:
                    out.append(ids)
        return out

    def _refresh_groups(self, force: bool = False) -> dict[str, dict]:
        with self._lock:
            if not force and time.time() - self._groups_at < 60:
                return self._groups
        result, error, _ = self.rpc("listGroups", {"detailed": True})
        if result is None:
            return self._groups
        groups = result.get("value") if "value" in result else result
        found = {}
        for g in groups if isinstance(groups, list) else []:
            if isinstance(g, dict) and g.get("id"):
                found[g["id"]] = g
        with self._lock:
            self._groups, self._groups_at = found, time.time()
        return found

    def _group_eligible(self, group: dict) -> bool:
        """Owner present, and nobody else but this account."""
        if group.get("isMember") is False or group.get("isBlocked"):
            return False
        members = self._members(group.get("members"))
        owner_ids = {(self.owner() or "").lower()} | {
            str(a).lower() for a in config.get("signal.owner_aliases", []) or []}
        owner_ids.discard("")
        mine = self._self_ids()
        if not any(m & owner_ids for m in members):
            return False
        others = [m for m in members if not m & owner_ids and not m & mine]
        if not others:
            return True
        # The account may be listed under the id form it was not configured
        # by (an ACI for a number). Only then is one unknown member this bot.
        return len(others) == 1 and len(members) == 2 and not any(m & mine for m in members)

    def list_threads(self) -> list[dict]:
        out = [{"conversation": "dm", "name": "General", "eligible": True}]
        for gid, group in self._refresh_groups(force=True).items():
            out.append({"conversation": f"g.{gid}", "name": group.get("name") or "",
                        "members": sorted(i for m in self._members(group.get("members")) for i in m),
                        "eligible": self._group_eligible(group)})
        return out

    def create_thread(self, name: str) -> str:
        owner = self.owner()
        result, error, _ = self.rpc("updateGroup", {"name": name[:32], "member": [owner],
                                                    "members": [owner]}, timeout=60)
        chatlog.sent(NAME, "updateGroup", None, ok=result is not None, error=error or None, text=name)
        if result is None or not result.get("groupId"):
            raise RuntimeError(f"Signal did not create the group: {error or 'no group id returned'}")
        gid = result["groupId"]
        with self._lock:
            self._groups[gid] = {"id": gid, "name": name, "isMember": True,
                                 "members": [owner, account()]}
            self._groups_at = 0.0
        return f"g.{gid}"

    def maintain(self) -> list[str]:
        """Accept invitations to groups whose only other member is the owner.

        A group the owner creates and adds the bot to can leave the bot a
        pending member until it accepts (`updateGroup` on that group). Any
        group with somebody else in it stays declined."""
        joined = []
        mine = self._self_ids()
        for gid, group in self._refresh_groups(force=True).items():
            pending = self._members(group.get("pendingMembers"))
            if group.get("isMember") or not any(m & mine for m in pending):
                continue
            everyone = list(group.get("members") or []) + list(group.get("pendingMembers") or [])
            if not self._group_eligible({**group, "isMember": True, "members": everyone}):
                continue
            result, error, _ = self.rpc("updateGroup", {"groupId": gid}, timeout=60)
            chatlog.sent(NAME, "acceptGroup", f"g.{gid}", ok=result is not None, error=error or None)
            if result is not None:
                joined.append(f"g.{gid}")
        if joined:
            self._groups_at = 0.0
        return joined

    def eligible(self, conversation: str) -> bool:
        if conversation == "dm":
            return True
        if not conversation.startswith("g."):
            return False
        gid = conversation[2:]
        group = self._refresh_groups().get(gid) or self._refresh_groups(force=True).get(gid)
        return bool(group) and self._group_eligible(group)

    def thread_name(self, conversation: str) -> str:
        if conversation == "dm":
            return "General"
        group = self._refresh_groups().get(conversation[2:]) or {}
        return group.get("name") or conversation

    # -- receiving -----------------------------------------------------------

    def fetch(self, attachment: Attachment, dest_dir: pathlib.Path) -> pathlib.Path | None:
        source = pathlib.Path(attachment.path) if attachment.path else (
            data_dir() / "attachments" / attachment.ref if attachment.ref else None)
        if source is None:
            return None
        for _ in range(10):  # signal-cli may still be writing it
            if source.exists():
                break
            time.sleep(0.5)
        if not source.exists():
            return None
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", attachment.filename or "").strip("-")
        if not safe:
            ext = {"image/jpeg": ".jpg", "image/png": ".png", "application/pdf": ".pdf"}.get(
                attachment.content_type, ".bin")
            safe = f"{attachment.ref or 'attachment'}{ext}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{time.strftime('%Y-%m-%d')}-{safe}"
        shutil.copyfile(source, dest)
        return dest

    def parse(self, payload: dict, cursor: str | None = None) -> Event | None:
        """One SSE `data` object (a receive notification) as an Event."""
        if "params" in payload:
            payload = payload["params"]
        if "result" in payload and isinstance(payload["result"], dict):
            payload = payload["result"]
        env = payload.get("envelope") or {}
        aliases = [a for a in (env.get("sourceUuid"), env.get("sourceNumber"), env.get("source")) if a]
        if not aliases:
            return None
        sender = aliases[0]
        edited = False
        data = env.get("dataMessage")
        if data is None and env.get("editMessage"):
            data = (env["editMessage"] or {}).get("dataMessage")
            edited = True
        if not data:
            return None
        group = (data.get("groupInfo") or data.get("groupV2") or {})
        gid = group.get("groupId") or group.get("id")
        conversation = f"g.{gid}" if gid else "dm"
        ts = (data.get("timestamp") or env.get("timestamp") or 0)
        # The disappearing-messages timer every data message carries (0 when
        # off). signal-cli also stores it on the contact and puts it on every
        # message it sends there, which is how replies get the same timer.
        try:
            expires = int(data["expiresInSeconds"]) if "expiresInSeconds" in data else None
        except (TypeError, ValueError):
            expires = None
        base = dict(transport=NAME, conversation=conversation, sender=sender, ts=ts / 1000,
                    is_group=bool(gid), cursor=cursor, expires_in=expires,
                    extra={"aliases": aliases[1:]})
        if data.get("isExpirationUpdate"):
            # A timer change, not a message: it used to be dropped here.
            return Event(kind="timer", message_id=str(ts), **{**base, "expires_in": expires or 0})
        if reaction := data.get("reaction"):
            return Event(kind="reaction", text=reaction.get("emoji") or "",
                         reply_to=str(reaction.get("targetSentTimestamp") or ""),
                         removed=bool(reaction.get("isRemove")), message_id=str(ts),
                         **{**base, "extra": {**base["extra"],
                                              "target_author": reaction.get("targetAuthorUuid")
                                              or reaction.get("targetAuthorNumber") or reaction.get("targetAuthor")}})
        text = data.get("message") or ""
        attachments = []
        for a in data.get("attachments") or []:
            ref = a.get("id")
            path = data_dir() / "attachments" / ref if ref else None
            att = Attachment(filename=a.get("filename") or "", content_type=a.get("contentType") or "",
                             size=a.get("size"), ref=ref, path=str(path) if path else None)
            if att.content_type == "text/x-signal-plain" and path is not None:
                # A long message arrives as a text attachment holding all of it.
                try:
                    text = path.read_text(errors="replace")
                    continue
                except OSError:
                    pass
            attachments.append(att)
        quote = data.get("quote") or {}
        if quote.get("id"):
            # What the quoted message said and who wrote it, as Signal carries
            # it: the bridge puts it in the turn's prompt.
            author = quote.get("authorUuid") or quote.get("authorNumber") or quote.get("author") or ""
            base["extra"] = {**base["extra"], "quote": {
                "id": str(quote["id"]), "author": author, "text": quote.get("text") or "",
                "from_self": author.lower() in self._self_ids() if author else False}}
        if not text and not attachments:
            if group.get("type") == "UPDATE" or data.get("groupInfo"):
                return Event(kind="membership", message_id=str(ts), **base)
            return None
        return Event(kind="message", message_id=str(ts), text=text, attachments=attachments,
                     reply_to=str(quote["id"]) if quote.get("id") else None, edited=edited, **base)

    def receive(self, cursor: str | None, stop):
        """Follow the daemon's event stream until `stop` is set."""
        last = cursor
        while not stop.is_set():
            headers = {"Accept": "text/event-stream"}
            if last:
                headers["Last-Event-ID"] = str(last)
            try:
                with self.http.get(f"{rpc_url()}/api/v1/events", headers=headers,
                                   stream=True, timeout=(10, 90)) as response:
                    if response.status_code != 200:
                        raise requests.ConnectionError(f"HTTP {response.status_code}")
                    # signal-cli sends "Content-Type: text/event-stream" with no
                    # charset, so requests would decode as ISO-8859-1 (RFC 2616's
                    # text/* default): a 👍 reaction arrived as mojibake and never
                    # matched an approval, and "I’d" became "Iâ€™d". SSE is UTF-8
                    # by definition.
                    response.encoding = "utf-8"
                    event_id, data_lines = None, []
                    for raw in response.iter_lines(decode_unicode=True):
                        if stop.is_set():
                            return
                        line = raw if raw is not None else ""
                        if line == "":
                            if data_lines:
                                try:
                                    payload = json.loads("\n".join(data_lines))
                                except ValueError:
                                    payload = None
                                if event_id is not None:
                                    last = event_id
                                if isinstance(payload, dict):
                                    event = self.parse(payload, cursor=last)
                                    if event is not None:
                                        yield event
                            event_id, data_lines = None, []
                            continue
                        if line.startswith(":"):
                            continue  # keep-alive
                        field, _, value = line.partition(":")
                        value = value[1:] if value.startswith(" ") else value
                        if field == "id":
                            event_id = value
                        elif field == "data":
                            data_lines.append(value)
            except (requests.RequestException, OSError) as exc:
                if stop.is_set():
                    return
                print(f"signal: event stream unavailable ({type(exc).__name__}); retrying",
                      file=sys.stderr, flush=True)
            stop.wait(5)


def check() -> tuple[bool, str]:
    """Is the daemon answering? For health and setup."""
    try:
        response = requests.get(f"{rpc_url()}/api/v1/check", timeout=5)
        return response.status_code == 200, f"HTTP {response.status_code}"
    except requests.RequestException as exc:
        return False, type(exc).__name__
