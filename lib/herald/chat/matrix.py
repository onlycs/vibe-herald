"""Matrix, over the plain client-server API.

The fallback network: the bridge runs it beside Signal, and notifications go
here when Signal is not configured or a Signal send fails.

- Incoming: `/sync` long-polls with a `since` token saved in `chat_state`
  only after the batch's events are journaled. A first run starts from "now"
  rather than replaying the rooms' history.
- Outgoing: `PUT /rooms/{room}/send/m.room.message/{txn}` with a plain
  `body` and an `org.matrix.custom.html` `formatted_body`; edits are
  `m.replace` relations, reactions `m.annotation`, typing `m.typing`.
- Media: uploads to `/_matrix/media/v3/upload`; downloads from the
  authenticated `/_matrix/client/v1/media/download` endpoint, falling back to
  the legacy `/_matrix/media/v3/download` one.

Conversations are room ids. Each room the owner shares with the bot is a
topic, as long as nobody else is in it (joined or invited). The bot joins a
room it is invited to only when the owner sent the invite. `/topic <name>`
creates a room and invites the owner. With no `matrix.home_room` configured,
the first unsolicited message creates a direct room with the owner and
remembers it.

End-to-end encryption is not implemented: rooms must be unencrypted. An
encrypted event cannot be read, so the bot says so once per room and ignores
it. (Adding it means libolm/vodozemac state, device verification and key
backup; matrix-nio could do it, at the cost of a native dependency and a
crypto store on the volume. Deferred; see docs/fork-plan.md.)
"""

from __future__ import annotations

import json
import mimetypes
import os
import pathlib
import re
import sys
import threading
import time
import urllib.parse
import uuid

import requests

from .. import config
from . import log as chatlog, markdown, state
from .base import Attachment, Event, Sent, Transport

NAME = "matrix"
_SYNC_FILTER = json.dumps({
    "presence": {"types": []},
    "account_data": {"types": []},
    "room": {"timeline": {"limit": 50}, "ephemeral": {"types": []},
             "state": {"lazy_load_members": True}},
})


def homeserver() -> str:
    return (config.get("matrix.homeserver") or "").rstrip("/")


def token() -> str | None:
    return os.environ.get("HERALD_MATRIX_ACCESS_TOKEN") or config.secret("matrix.access_token") or None


def _q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


class MatrixTransport(Transport):
    name = NAME
    limit = 12000
    can_edit = True
    max_edits = None
    edit_interval = 4.0
    typing_ttl = 20.0

    def __init__(self, session: requests.Session | None = None):
        self.http = session or requests.Session()
        self._members: dict[str, tuple[float, dict[str, str]]] = {}
        self._warned_encrypted: set[str] = set()
        self._lock = threading.Lock()

    # -- configuration -------------------------------------------------------

    def configured(self) -> bool:
        return bool(homeserver() and self.me() and self.owner() and token())

    def me(self) -> str | None:
        return config.get("matrix.user_id") or None

    def owner(self) -> str | None:
        return config.get("matrix.owner") or None

    def is_owner(self, sender: str) -> bool:
        return bool(sender) and sender == self.owner()

    def home(self, *, create: bool = True) -> str | None:
        room = config.get("matrix.home_room") or state.get("matrix.home")
        if room or not create or not self.configured():
            return room
        status, data, error, _ = self._req("POST", "/_matrix/client/v3/createRoom", json={
            "name": config.get("agent.name") or "Herald", "preset": "trusted_private_chat",
            "invite": [self.owner()], "is_direct": True})
        chatlog.sent(NAME, "createRoom", None, ok=status == 200, error=error or None, text="home")
        if status != 200 or not (data or {}).get("room_id"):
            return None
        state.put("matrix.home", data["room_id"])
        return data["room_id"]

    # -- HTTP ----------------------------------------------------------------

    def _req(self, method: str, path: str, *, json=None, params=None, data=None,
             headers=None, timeout: float = 30, stream: bool = False):
        """(status, json, error, transient). Never raises."""
        url = homeserver() + path
        hdrs = {"Authorization": f"Bearer {token()}"}
        hdrs.update(headers or {})
        try:
            response = self.http.request(method, url, json=json, params=params, data=data,
                                         headers=hdrs, timeout=timeout, stream=stream)
        except requests.RequestException as exc:
            return 0, None, f"homeserver unreachable ({type(exc).__name__})", True
        if stream:
            return response.status_code, response, "", response.status_code >= 500
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code == 200:
            return 200, body, "", False
        err = (body or {}).get("errcode", "") + " " + (body or {}).get("error", "") if isinstance(body, dict) else ""
        transient = response.status_code == 429 or response.status_code >= 500
        if response.status_code == 429 and isinstance(body, dict):
            time.sleep(min(10, (body.get("retry_after_ms") or 1000) / 1000))
        return response.status_code, body, f"HTTP {response.status_code} {err.strip()}".strip(), transient

    def _send_event(self, room: str, event_type: str, content: dict, *, txn: str | None = None,
                    log_method: str, log_text: str | None, message_id: str | None = None) -> Sent:
        txn = txn or uuid.uuid4().hex
        status, data, error, transient = self._req(
            "PUT", f"/_matrix/client/v3/rooms/{_q(room)}/send/{_q(event_type)}/{_q(txn)}", json=content)
        ok = status == 200 and bool((data or {}).get("event_id"))
        mid = (data or {}).get("event_id") if ok else message_id
        chatlog.sent(NAME, log_method, room, message_id=mid, ok=ok, error=error or None, text=log_text)
        if not ok:
            return Sent(ok=False, transient=transient, error=error or "no event id")
        return Sent(ok=True, message_ids=[mid])

    @staticmethod
    def _content(text: str, as_markdown: bool) -> dict:
        if not as_markdown:
            return {"msgtype": "m.text", "body": text}
        return {"msgtype": "m.text", "body": markdown.to_plain(text),
                "format": "org.matrix.custom.html", "formatted_body": markdown.to_html(text)}

    # -- sending -------------------------------------------------------------

    def send(self, conversation: str, text: str, *, markdown: bool = True,
             reply_to: str | None = None, txn: str | None = None) -> Sent:
        content = self._content(text, markdown)
        if reply_to:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        return self._send_event(conversation, "m.room.message", content, txn=txn,
                                log_method="send", log_text=text)

    def edit(self, conversation: str, message_id: str, text: str, *, markdown: bool = True) -> Sent:
        new = self._content(text, markdown)
        content = dict(new, body="* " + new["body"], **({"formatted_body": "* " + new["formatted_body"]}
                                                       if "formatted_body" in new else {}))
        content["m.new_content"] = new
        content["m.relates_to"] = {"rel_type": "m.replace", "event_id": message_id}
        sent = self._send_event(conversation, "m.room.message", content, log_method="edit",
                                log_text=text, message_id=message_id)
        return Sent(ok=sent.ok, message_ids=[message_id] if sent.ok else [],
                    transient=sent.transient, error=sent.error)

    def delete(self, conversation: str, message_id: str) -> Sent:
        status, data, error, transient = self._req(
            "PUT", f"/_matrix/client/v3/rooms/{_q(conversation)}/redact/{_q(message_id)}/{uuid.uuid4().hex}",
            json={})
        ok = status == 200
        chatlog.sent(NAME, "redact", conversation, message_id=message_id, ok=ok, error=error or None)
        return Sent(ok=ok, transient=transient, error=error)

    def send_file(self, conversation: str, path: pathlib.Path, *, caption: str | None = None) -> Sent:
        path = pathlib.Path(path)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        blob = path.read_bytes()
        status, data, error, transient = self._req(
            "POST", "/_matrix/media/v3/upload", params={"filename": path.name}, data=blob,
            headers={"Content-Type": mime}, timeout=300)
        uri = (data or {}).get("content_uri") if status == 200 else None
        if not uri:
            chatlog.sent(NAME, "upload", conversation, ok=False, error=error or "no content_uri",
                         extra={"file": path.name})
            return Sent(ok=False, transient=transient, error=error or "upload failed")
        msgtype = ("m.image" if mime.startswith("image/") else "m.video" if mime.startswith("video/")
                   else "m.audio" if mime.startswith("audio/") else "m.file")
        content = {"msgtype": msgtype, "body": path.name, "filename": path.name, "url": uri,
                   "info": {"mimetype": mime, "size": len(blob)}}
        sent = self._send_event(conversation, "m.room.message", content, log_method="send_file",
                                log_text=path.name)
        if sent.ok and caption:
            more = self.send(conversation, caption)
            if more.ok:
                sent.message_ids += more.message_ids
        return sent

    def react(self, conversation: str, message_id: str, emoji: str, *,
              author: str | None = None, remove: bool = False) -> Sent:
        if remove:
            return Sent(ok=False, error="removing a reaction needs its event id")
        content = {"m.relates_to": {"rel_type": "m.annotation", "event_id": message_id, "key": emoji}}
        return self._send_event(conversation, "m.reaction", content, log_method="react",
                                log_text=emoji, message_id=message_id)

    def typing(self, conversation: str, on: bool = True) -> None:
        body = {"typing": on}
        if on:
            body["timeout"] = int(self.typing_ttl * 1000) + 10000
        self._req("PUT", f"/_matrix/client/v3/rooms/{_q(conversation)}/typing/{_q(self.me() or '')}",
                  json=body, timeout=10)

    # -- conversations -------------------------------------------------------

    def members(self, room: str, *, fresh: bool = False) -> dict[str, str]:
        """user id -> membership (join or invite) for everybody present."""
        with self._lock:
            cached = self._members.get(room)
        if cached and not fresh and time.time() - cached[0] < 300:
            return cached[1]
        status, data, _, _ = self._req("GET", f"/_matrix/client/v3/rooms/{_q(room)}/members",
                                       params={"not_membership": "leave"})
        found = {}
        if status == 200:
            for ev in (data or {}).get("chunk") or []:
                membership = (ev.get("content") or {}).get("membership")
                if membership in ("join", "invite") and ev.get("state_key"):
                    found[ev["state_key"]] = membership
            with self._lock:
                self._members[room] = (time.time(), found)
        return found

    def forget_members(self, room: str) -> None:
        with self._lock:
            self._members.pop(room, None)

    def _room_eligible(self, members: dict[str, str]) -> bool:
        owner, me = self.owner(), self.me()
        return owner in members and not set(members) - {owner, me}

    def list_threads(self) -> list[dict]:
        status, data, _, _ = self._req("GET", "/_matrix/client/v3/joined_rooms")
        out = []
        for room in (data or {}).get("joined_rooms") or [] if status == 200 else []:
            members = self.members(room, fresh=True)
            out.append({"conversation": room, "name": self.thread_name(room),
                        "members": sorted(members), "eligible": self._room_eligible(members)})
        return out

    def thread_name(self, conversation: str) -> str:
        status, data, _, _ = self._req(
            "GET", f"/_matrix/client/v3/rooms/{_q(conversation)}/state/m.room.name/")
        return ((data or {}).get("name") if status == 200 else None) or conversation

    def create_thread(self, name: str) -> str:
        status, data, error, _ = self._req("POST", "/_matrix/client/v3/createRoom", json={
            "name": name, "preset": "private_chat", "invite": [self.owner()]})
        chatlog.sent(NAME, "createRoom", None, ok=status == 200, error=error or None, text=name)
        room = (data or {}).get("room_id") if status == 200 else None
        if not room:
            raise RuntimeError(f"the homeserver did not create the room: {error or 'no room id'}")
        with self._lock:
            self._members[room] = (time.time(), {self.me(): "join", self.owner(): "invite"})
        return room

    def eligible(self, conversation: str) -> bool:
        if not conversation.startswith("!"):
            return False
        return self._room_eligible(self.members(conversation))

    def join(self, room: str) -> bool:
        status, _, error, _ = self._req("POST", f"/_matrix/client/v3/join/{_q(room)}", json={})
        chatlog.sent(NAME, "join", room, ok=status == 200, error=error or None)
        return status == 200

    # -- receiving -----------------------------------------------------------

    def fetch(self, attachment: Attachment, dest_dir: pathlib.Path) -> pathlib.Path | None:
        ref = attachment.ref or ""
        m = re.match(r"^mxc://([^/]+)/([^/?#]+)$", ref)
        if not m:
            return None
        server, media = m.group(1), m.group(2)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", attachment.filename or "").strip("-") or media
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{time.strftime('%Y-%m-%d')}-{safe}"
        for path in (f"/_matrix/client/v1/media/download/{_q(server)}/{_q(media)}",
                     f"/_matrix/media/v3/download/{_q(server)}/{_q(media)}"):
            status, response, _, _ = self._req("GET", path, timeout=180, stream=True)
            if status != 200:
                continue
            try:
                with dest.open("wb") as fh:
                    for chunk in response.iter_content(65536):
                        fh.write(chunk)
                return dest
            except (OSError, requests.RequestException):
                return None
            finally:
                response.close()
        return None

    @staticmethod
    def _strip_reply_fallback(body: str) -> str:
        lines = (body or "").split("\n")
        while lines and lines[0].startswith(">"):
            lines.pop(0)
        if lines and not lines[0].strip():
            lines.pop(0)
        return "\n".join(lines)

    def parse(self, room: str, ev: dict, cursor: str | None = None) -> Event | None:
        sender = ev.get("sender") or ""
        if sender == self.me():
            return None
        etype = ev.get("type")
        content = ev.get("content") or {}
        base = dict(transport=NAME, conversation=room, sender=sender,
                    message_id=ev.get("event_id") or "", ts=(ev.get("origin_server_ts") or 0) / 1000,
                    cursor=cursor, is_group=True)
        if etype == "m.reaction":
            rel = content.get("m.relates_to") or {}
            if rel.get("rel_type") != "m.annotation":
                return None
            return Event(kind="reaction", text=rel.get("key") or "", reply_to=rel.get("event_id"), **base)
        if etype == "m.room.encrypted":
            return Event(kind="encrypted", **base)
        if etype == "m.room.member":
            self.forget_members(room)
            if ev.get("state_key") == sender and content.get("membership") == "join":
                return Event(kind="membership", **base)
            return None
        if etype != "m.room.message":
            return None
        rel = content.get("m.relates_to") or {}
        edited = rel.get("rel_type") == "m.replace"
        if edited:
            content = content.get("m.new_content") or content
        msgtype = content.get("msgtype")
        reply_to = ((rel.get("m.in_reply_to") or {}).get("event_id")) if not edited else None
        if msgtype in ("m.text", "m.notice", "m.emote"):
            body = content.get("body") or ""
            if reply_to:
                body = self._strip_reply_fallback(body)
            return Event(kind="message", text=body, reply_to=reply_to, edited=edited, **base)
        if msgtype in ("m.image", "m.file", "m.video", "m.audio"):
            info = content.get("info") or {}
            filename = content.get("filename") or content.get("body") or "attachment"
            caption = content.get("body") if content.get("filename") and content.get("body") != filename else ""
            att = Attachment(filename=filename, content_type=info.get("mimetype") or "",
                             size=info.get("size"), ref=content.get("url"))
            return Event(kind="message", text=caption or "", attachments=[att], reply_to=reply_to,
                         edited=edited, extra={"msgtype": msgtype}, **base)
        if msgtype == "m.location":
            m = re.match(r"geo:([-\d.]+),([-\d.]+)", content.get("geo_uri") or "")
            if m:
                return Event(kind="message", location={"latitude": float(m.group(1)),
                                                       "longitude": float(m.group(2))}, **base)
        return None

    def _handle_invites(self, invites: dict) -> list[Event]:
        out = []
        for room, data in (invites or {}).items():
            inviter = None
            for ev in ((data or {}).get("invite_state") or {}).get("events") or []:
                if ev.get("type") == "m.room.member" and ev.get("state_key") == self.me():
                    inviter = ev.get("sender")
            if inviter and self.is_owner(inviter):
                if self.join(room):
                    out.append(Event(transport=NAME, conversation=room, kind="membership",
                                     sender=inviter, ts=time.time()))
            else:
                print(f"matrix: ignoring an invite to {room} from {inviter}", file=sys.stderr, flush=True)
        return out

    def receive(self, cursor: str | None, stop):
        since = cursor
        while not stop.is_set():
            params = {"filter": _SYNC_FILTER, "timeout": 0 if since is None else 30000}
            if since:
                params["since"] = since
            status, data, error, _ = self._req("GET", "/_matrix/client/v3/sync", params=params, timeout=60)
            if status != 200 or not isinstance(data, dict) or not data.get("next_batch"):
                if stop.is_set():
                    return
                print(f"matrix: sync failed ({error or status}); retrying", file=sys.stderr, flush=True)
                stop.wait(5 if status != 401 else 60)
                continue
            batch = data["next_batch"]
            if since is None:
                # First run: start from now instead of answering old history.
                since = batch
                yield Event(transport=NAME, conversation="", kind="cursor", cursor=batch)
                continue
            rooms = data.get("rooms") or {}
            events: list[Event] = list(self._handle_invites(rooms.get("invite")))
            for room, joined in (rooms.get("join") or {}).items():
                for ev in ((joined or {}).get("timeline") or {}).get("events") or []:
                    event = self.parse(room, ev)
                    if event is not None:
                        events.append(event)
            for event in events:
                yield event
            since = batch
            yield Event(transport=NAME, conversation="", kind="cursor", cursor=batch)
