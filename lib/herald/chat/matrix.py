"""Matrix, end-to-end encrypted, through matrix-nio on vodozemac.

The fallback network: the bridge runs it beside Signal, and notifications go
here when Signal is not configured or a Signal send fails. Every room Herald
uses is end-to-end encrypted; nothing is ever sent in plaintext.

**Crypto stack.** matrix-nio 0.26's `e2e` extra does Olm and Megolm on
vodozemac (the maintained Rust implementation; libolm is deprecated). It
keeps its crypto store (the Olm account, sessions, inbound group sessions,
device trust) in SQLite under `<matrix dir>/store`, pickled with
`matrix.store_key` (a secret generated on first use). Cross-signing and owner
trust, which nio lacks, are in matrix_crypto.py. See docs/fork-plan.md,
Decisions, "Matrix E2EE".

**One device, forever.** `<matrix dir>/session.json` (mode 600) holds the
user id, device id and access token after the first login. Later starts
restore it; a revoked token is replaced by logging in again *with the same
device id*, so the crypto store stays valid. `matrix.access_token` plus
`matrix.device_id`, when given, are used instead of a password login.

**Incoming.** `/sync` (through nio, which decrypts to-device and room events
as they arrive) with the bridge's saved `since` token, and `full_state` on the
first sync of each process so room state and memberships are known before
anything is sent. A message counts only if it was decrypted from a device
Herald trusts; plaintext in an encrypted room is dropped (a homeserver could
have injected it). An event that cannot be decrypted yet is kept for an hour
and retried after each sync while its room key is requested.

**Outgoing.** Herald encrypts every event type itself (nio would send
reactions in plaintext), after sharing the room's Megolm session with the
trusted devices only. A room that is not encrypted gets `m.room.encryption`
first; a room once seen encrypted is remembered, so lost state can never
downgrade it. If anything in that chain fails, the send fails: never
plaintext.

**Trust.** The owner's devices are trusted when their pinned cross-signing
identity signed them (TOFU, see matrix_crypto.OwnerTrust); others are
blacklisted (no room keys) and reported. A change of the owner's identity
stops Matrix sends and is reported on the other network until `/matrix trust`
or an emoji verification. The owner can verify the bot with emoji (SAS) from
Element; the emoji are shown in chat and confirmed with `/matrix yes`.

Conversations are room ids, as before: each room the owner shares with the
bot (nobody else present) is a topic; the bot joins rooms only on the owner's
invite and encrypts them; `/topic <name>` creates an encrypted room.
"""

from __future__ import annotations

import asyncio
import io
import json
import mimetypes
import os
import pathlib
import re
import sys
import threading
import time
import uuid

import requests

from .. import config
from . import log as chatlog, markdown, state
from .base import Attachment, Event, Sent, Transport

NAME = "matrix"
MEGOLM = "m.megolm.v1.aes-sha2"
PENDING_SECONDS = 3600
OWNER_CHECK_SECONDS = 600
_SYNC_FILTER = {
    "presence": {"types": []},
    "account_data": {"types": []},
    "room": {"timeline": {"limit": 50}, "ephemeral": {"types": []},
             "state": {"lazy_load_members": False}},
}


def homeserver() -> str:
    return (config.get("matrix.homeserver") or "").rstrip("/")


def token() -> str | None:
    return os.environ.get("HERALD_MATRIX_ACCESS_TOKEN") or config.secret("matrix.access_token") or None


def password() -> str | None:
    return os.environ.get("HERALD_MATRIX_PASSWORD") or config.secret("matrix.password") or None


def data_dir() -> pathlib.Path:
    value = config.get("matrix.data_dir")
    return pathlib.Path(os.path.expanduser(str(value))) if value else config.HOME / "matrix"


def store_key() -> str:
    key = config.secret("matrix.store_key")
    if not key:
        import secrets as _secrets  # noqa: PLC0415
        key = _secrets.token_urlsafe(32)
        config.set_secret("matrix.store_key", key)
    return key


class MatrixError(RuntimeError):
    pass


def _write_private(path: pathlib.Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(value, fh)
    tmp.replace(path)


class _Loop:
    """An asyncio loop on its own thread: nio is async, the bridge is not."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="matrix-loop")
        self.thread.start()

    def run(self, coro, timeout: float = 120):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


class MatrixTransport(Transport):
    name = NAME
    limit = 12000
    can_edit = True
    max_edits = None
    edit_interval = 4.0
    typing_ttl = 20.0

    def __init__(self, session: requests.Session | None = None):
        self.http = session or requests.Session()
        self.http.trust_env = False
        self._start_lock = threading.RLock()
        self._lp: _Loop | None = None
        self.client = None
        self.xsign = None
        self.trust = None
        self.hold: str | None = None
        self._pending: list[tuple[str, object, float]] = []
        self._sas: dict[str, dict] = {}
        self._owner_checked = 0.0
        self._first_sync = True
        self._notified: set[str] = set()
        self._created: dict[str, dict[str, str]] = {}

    # -- configuration -------------------------------------------------------

    def configured(self) -> bool:
        return bool(homeserver() and self.me() and self.owner() and (token() or password()))

    def me(self) -> str | None:
        return config.get("matrix.user_id") or None

    def owner(self) -> str | None:
        return config.get("matrix.owner") or None

    def is_owner(self, sender: str) -> bool:
        return bool(sender) and sender == self.owner()

    # -- login and the crypto store -----------------------------------------

    def _http(self, method: str, path: str, *, tok: str | None = None, **kw):
        headers = {"Authorization": f"Bearer {tok}"} if tok else {}
        try:
            r = self.http.request(method, homeserver() + path, headers=headers, timeout=30, **kw)
        except requests.RequestException as exc:
            raise MatrixError(f"homeserver unreachable ({type(exc).__name__})") from None
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {}

    def _password_login(self, device_id: str | None) -> dict:
        pw = password()
        if not pw:
            raise MatrixError("no Matrix login: set matrix.password, or matrix.access_token "
                              "with matrix.device_id")
        local = (self.me() or "").split(":", 1)[0].lstrip("@")
        body = {"type": "m.login.password", "identifier": {"type": "m.id.user", "user": local},
                "password": pw, "initial_device_display_name": config.get("agent.name") or "Herald"}
        if device_id:
            body["device_id"] = device_id
        status, data = self._http("POST", "/_matrix/client/v3/login", json=body)
        if status != 200 or not data.get("access_token"):
            raise MatrixError(f"Matrix password login failed (HTTP {status} {data.get('errcode', '')})")
        if device_id and data.get("device_id") != device_id:
            raise MatrixError("the homeserver gave a different device on re-login; refusing to "
                              "abandon the existing crypto store")
        return {"user_id": data.get("user_id") or self.me(), "device_id": data["device_id"],
                "access_token": data["access_token"]}

    def session(self) -> dict:
        """The stable login: from session.json, the configured token, or a
        first password login. Never a new device once one exists."""
        path = data_dir() / "session.json"
        saved = None
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            saved = None
        if saved and saved.get("user_id") != self.me():
            raise MatrixError(f"{path} belongs to {saved.get('user_id')}, not {self.me()}")
        configured_device = config.get("matrix.device_id") or None
        if token():
            sess = {"user_id": self.me(), "access_token": token(),
                    "device_id": configured_device or (saved or {}).get("device_id")}
        elif saved:
            sess = saved
        else:
            sess = self._password_login(configured_device)
            _write_private(path, sess)
        status, who = self._http("GET", "/_matrix/client/v3/account/whoami", tok=sess["access_token"])
        if status == 401 and not token() and password():
            sess = self._password_login(sess.get("device_id"))
            _write_private(path, sess)
            status, who = self._http("GET", "/_matrix/client/v3/account/whoami", tok=sess["access_token"])
        if status != 200:
            raise MatrixError(f"Matrix login is not valid (HTTP {status} {who.get('errcode', '')})")
        if who.get("user_id") and who["user_id"] != self.me():
            raise MatrixError(f"the Matrix token belongs to {who['user_id']}, not {self.me()}")
        if who.get("device_id"):
            if sess.get("device_id") and sess["device_id"] != who["device_id"]:
                raise MatrixError("the Matrix token belongs to another device than matrix.device_id")
            sess["device_id"] = who["device_id"]
        if not sess.get("device_id"):
            raise MatrixError("set matrix.device_id: the token's device is unknown")
        if not token() and saved != sess:
            _write_private(path, sess)
        return sess

    def _ensure(self):
        with self._start_lock:
            if self.client is not None:
                return self.client
            if not self.configured():
                raise MatrixError("Matrix is not configured")
            from nio import AsyncClient, AsyncClientConfig  # noqa: PLC0415
            from nio.store import SqliteStore  # noqa: PLC0415
            from .matrix_crypto import CrossSigning, OwnerTrust  # noqa: PLC0415
            sess = self.session()
            store = data_dir() / "store"
            store.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._lp = self._lp or _Loop()
            cfg = AsyncClientConfig(store=SqliteStore, encryption_enabled=True,
                                    store_sync_tokens=False, pickle_key=store_key())

            async def make():
                c = AsyncClient(homeserver(), sess["user_id"], device_id=sess["device_id"],
                                store_path=str(store), config=cfg)
                c.restore_login(sess["user_id"], sess["device_id"], sess["access_token"])
                if c.should_upload_keys:
                    await c.keys_upload()
                return c
            client = self._lp.run(make())
            self.trust = OwnerTrust(data_dir(), self.owner())
            self.xsign = CrossSigning(data_dir(), homeserver(), sess["user_id"], sess["device_id"],
                                      sess["access_token"], password(), session=self.http)
            self.client = client
            if self.trust.held:
                self.hold = "the owner's Matrix identity changed; waiting for /matrix trust"
            self._bootstrap_cross_signing()
            return client

    def _bootstrap_cross_signing(self) -> None:
        from .matrix_crypto import CrossSigningError  # noqa: PLC0415
        try:
            did = self.xsign.bootstrap()
            state.put("matrix.cross_signing", {"ok": True, "did": did, "at": time.time()})
            print(f"matrix: cross-signing: {did}", file=sys.stderr, flush=True)
        except CrossSigningError as exc:
            state.put("matrix.cross_signing", {"ok": False, "error": str(exc), "at": time.time()})
            text = f"Matrix cross-signing for the bot is not set up: {exc}."
            if exc.approval_url:
                text += (f" Approve it here while signed in as the bot ({self.me()}), then send "
                         f"`/matrix crosssign`: {exc.approval_url}")
            self._flag("crosssign", text)
        except Exception as exc:  # noqa: BLE001 -- never block chat on this
            print(f"matrix: cross-signing failed ({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)

    def _flag(self, key: str, text: str, *, every: bool = False) -> None:
        """Tell the owner, on whichever network works. Never silent."""
        if key in self._notified and not every:
            return
        self._notified.add(key)
        print(f"matrix: {text}", file=sys.stderr, flush=True)
        try:
            from .. import notify  # noqa: PLC0415
            notify.send(text)
        except Exception as exc:  # noqa: BLE001
            print(f"matrix: could not report ({type(exc).__name__})", file=sys.stderr, flush=True)

    def run(self, coro, timeout: float = 120):
        self._ensure()
        return self._lp.run(coro, timeout)

    # -- rooms ---------------------------------------------------------------

    def _known_encrypted(self) -> set[str]:
        return set(state.get("matrix.encrypted_rooms") or [])

    def _mark_encrypted(self, room: str) -> None:
        rooms = self._known_encrypted()
        if room not in rooms:
            rooms.add(room)
            state.put("matrix.encrypted_rooms", sorted(rooms))

    async def _encrypt_room(self, room_id: str) -> bool:
        c = self.client
        resp = await c.room_put_state(room_id, "m.room.encryption", {"algorithm": MEGOLM})
        from nio import RoomPutStateResponse  # noqa: PLC0415
        if not isinstance(resp, RoomPutStateResponse):
            return False
        room = c.rooms.get(room_id)
        if room is not None:
            room.encrypted = True
        self._mark_encrypted(room_id)
        return True

    def home(self, *, create: bool = True) -> str | None:
        room = config.get("matrix.home_room") or state.get("matrix.home")
        if room or not create or not self.configured():
            return room
        room = self._create_room(config.get("agent.name") or "Herald", direct=True)
        if room:
            state.put("matrix.home", room)
        return room

    def _create_room(self, name: str, *, direct: bool) -> str | None:
        from nio import RoomCreateResponse, RoomPreset  # noqa: PLC0415

        async def make():
            return await self.client.room_create(
                name=name, invite=[self.owner()], is_direct=direct,
                preset=RoomPreset.trusted_private_chat if direct else RoomPreset.private_chat,
                initial_state=[{"type": "m.room.encryption", "state_key": "",
                                "content": {"algorithm": MEGOLM}}])
        resp = self.run(make())
        ok = isinstance(resp, RoomCreateResponse)
        chatlog.sent(NAME, "createRoom", None, ok=ok, error=None if ok else str(resp)[:200], text=name)
        if not ok:
            return None
        self._mark_encrypted(resp.room_id)
        self._created[resp.room_id] = {self.me(): "join", self.owner(): "invite"}
        return resp.room_id

    def members(self, room: str, *, fresh: bool = False) -> dict[str, str]:
        """user id -> membership (join or invite) for everybody present."""
        c = self._ensure()
        r = c.rooms.get(room)
        if r is None:
            return dict(self._created.get(room, {}))
        out = {u: "join" for u in r.users}
        out.update({u: "invite" for u in getattr(r, "invited_users", {})})
        return out

    def forget_members(self, room: str) -> None:
        pass  # nio keeps memberships current from /sync

    def _room_eligible(self, members: dict[str, str]) -> bool:
        owner, me = self.owner(), self.me()
        return owner in members and not set(members) - {owner, me}

    def list_threads(self) -> list[dict]:
        c = self._ensure()
        return [{"conversation": rid, "name": r.display_name or rid, "members": sorted(self.members(rid)),
                 "eligible": self._room_eligible(self.members(rid))} for rid, r in c.rooms.items()]

    def thread_name(self, conversation: str) -> str:
        r = self._ensure().rooms.get(conversation)
        return (r.name if r and r.name else None) or conversation

    def create_thread(self, name: str) -> str:
        room = self._create_room(name, direct=False)
        if not room:
            raise RuntimeError("the homeserver did not create the room")
        return room

    def eligible(self, conversation: str) -> bool:
        if not conversation.startswith("!"):
            return False
        return self._room_eligible(self.members(conversation))

    # -- sending, always encrypted -------------------------------------------

    async def _encrypted_put(self, room_id: str, event_type: str, content: dict, txn: str):
        """Encrypt `content` for `room_id` and send it. Raises on any failure;
        there is no plaintext path."""
        from nio import Api, RoomSendResponse  # noqa: PLC0415
        from nio.exceptions import OlmUnverifiedDeviceError  # noqa: PLC0415
        c = self.client
        if self.hold:
            raise MatrixError(self.hold)
        room = c.rooms.get(room_id)
        if room is None:
            raise MatrixError("room state not synced yet")
        if not room.encrypted:
            if room_id in self._known_encrypted():
                raise MatrixError("room lost its encryption state; refusing to send plaintext")
            if not await self._encrypt_room(room_id):
                raise MatrixError("could not turn on encryption in this room")
        self._mark_encrypted(room_id)
        if not room.members_synced:
            await c.joined_members(room_id)
        if c.should_query_keys:
            await c.keys_query()
        await self._apply_trust()
        if c.olm.should_share_group_session(room_id):
            try:
                await c.share_group_session(room_id, ignore_unverified_devices=False)
            except OlmUnverifiedDeviceError as exc:
                # A device nobody has judged yet: judge it, then try once more.
                await self._apply_trust(force=True)
                if c.olm.should_share_group_session(room_id):
                    try:
                        await c.share_group_session(room_id, ignore_unverified_devices=False)
                    except OlmUnverifiedDeviceError:
                        raise MatrixError(f"an unverified device is in the room ({exc})") from None
        msgtype, encrypted = c.encrypt(room_id, event_type, content)
        if msgtype != "m.room.encrypted" or "ciphertext" not in encrypted:
            raise MatrixError("encryption produced no ciphertext")
        method, path, data = Api.room_send(c.access_token, room_id, msgtype, encrypted, txn)
        resp = await c._send(RoomSendResponse, method, path, data, (room_id,))
        if not isinstance(resp, RoomSendResponse):
            raise MatrixError(f"homeserver refused the event ({getattr(resp, 'status_code', '')} "
                              f"{getattr(resp, 'message', '')})".strip())
        return resp.event_id

    def _send_event(self, room: str, event_type: str, content: dict, *, txn: str | None = None,
                    log_method: str, log_text: str | None, message_id: str | None = None) -> Sent:
        txn = txn or uuid.uuid4().hex
        try:
            event_id = self.run(self._encrypted_put(room, event_type, content, txn))
        except MatrixError as exc:
            chatlog.sent(NAME, log_method, room, message_id=message_id, ok=False, error=str(exc),
                         text=log_text)
            return Sent(ok=False, transient=False, error=str(exc))
        except Exception as exc:  # noqa: BLE001 -- includes encryption errors: never plaintext
            chatlog.sent(NAME, log_method, room, message_id=message_id, ok=False,
                         error=f"{type(exc).__name__}: {exc}", text=log_text)
            return Sent(ok=False, transient=isinstance(exc, (asyncio.TimeoutError, OSError)),
                        error=f"not sent ({type(exc).__name__})")
        chatlog.sent(NAME, log_method, room, message_id=event_id, ok=True, text=log_text)
        return Sent(ok=True, message_ids=[event_id])

    @staticmethod
    def _content(text: str, as_markdown: bool) -> dict:
        if not as_markdown:
            return {"msgtype": "m.text", "body": text}
        return {"msgtype": "m.text", "body": markdown.to_plain(text),
                "format": "org.matrix.custom.html", "formatted_body": markdown.to_html(text)}

    def send(self, conversation: str, text: str, *, markdown: bool = True,
             reply_to: str | None = None, txn: str | None = None,
             quote: dict | None = None) -> Sent:
        content = self._content(text, markdown)
        reply_to = (quote or {}).get("id") or reply_to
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
        from nio import RoomRedactResponse  # noqa: PLC0415
        try:
            resp = self.run(self.client.room_redact(conversation, message_id))
        except Exception as exc:  # noqa: BLE001
            return Sent(ok=False, transient=True, error=type(exc).__name__)
        ok = isinstance(resp, RoomRedactResponse)
        chatlog.sent(NAME, "redact", conversation, message_id=message_id, ok=ok,
                     error=None if ok else str(resp)[:200])
        return Sent(ok=ok, error="" if ok else "redaction refused")

    def send_file(self, conversation: str, path: pathlib.Path, *, caption: str | None = None) -> Sent:
        from nio import UploadResponse  # noqa: PLC0415
        path = pathlib.Path(path)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        blob = path.read_bytes()

        async def upload():
            # encrypt=True: nio encrypts the bytes (AES-CTR) and returns the key.
            return await self.client.upload(io.BytesIO(blob), content_type="application/octet-stream",
                                            filename=path.name, encrypt=True, filesize=len(blob))
        try:
            resp, keys = self.run(upload(), timeout=300)
        except Exception as exc:  # noqa: BLE001
            return Sent(ok=False, transient=True, error=f"upload failed ({type(exc).__name__})")
        if not isinstance(resp, UploadResponse) or not keys:
            chatlog.sent(NAME, "upload", conversation, ok=False, error=str(resp)[:200],
                         extra={"file": path.name})
            return Sent(ok=False, transient=True, error="upload failed")
        msgtype = ("m.image" if mime.startswith("image/") else "m.video" if mime.startswith("video/")
                   else "m.audio" if mime.startswith("audio/") else "m.file")
        content = {"msgtype": msgtype, "body": path.name, "filename": path.name,
                   "file": {"url": resp.content_uri, **keys},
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
        try:
            self.run(self.client.room_typing(conversation, on,
                                             timeout=int(self.typing_ttl * 1000) + 10000), timeout=15)
        except Exception:  # noqa: BLE001 -- a typing indicator is never worth an error
            pass

    # -- trust ---------------------------------------------------------------

    async def _apply_trust(self, *, force: bool = False) -> None:
        """Trust what the owner's pinned identity signed; blacklist the rest
        (and any other device of the bot's own account)."""
        if not force and time.time() - self._owner_checked < OWNER_CHECK_SECONDS:
            return
        self._owner_checked = time.time()
        c, owner = self.client, self.owner()
        loop = asyncio.get_running_loop()
        keys = await loop.run_in_executor(None, self.xsign.query, owner)
        verdict = self.trust.evaluate(keys)
        if verdict["event"] == "changed":
            self.hold = "the owner's Matrix identity changed; waiting for /matrix trust"
            self._flag("identity", "Your Matrix account's cryptographic identity changed (a new "
                       "cross-signing key). Herald has stopped sending on Matrix. If you reset your "
                       "keys yourself, send `/matrix trust` (or verify Herald with emoji in "
                       "Element); if not, someone may have your Matrix password.", every=True)
        if force or c.should_query_keys or owner not in c.device_store.users:
            c.users_for_key_query.add(owner)
            await c.keys_query()
        for device in c.device_store.active_user_devices(owner):
            if device.id in verdict["trusted"] and not self.hold:
                if not device.verified:
                    c.verify_device(device)
            elif not device.blacklisted:
                c.blacklist_device(device)
                if verdict["event"] != "changed":
                    self._flag(f"device:{device.id}",
                               f"Your Matrix account has a device Herald does not trust "
                               f"({device.id}, {device.display_name or 'no name'}): your "
                               f"cross-signing identity has not signed it. Herald will not "
                               f"encrypt to it until you verify it from your other session.")
        for device in c.device_store.active_user_devices(self.me()):
            if device.id != c.device_id and not device.blacklisted:
                c.blacklist_device(device)

    def confirm_identity(self) -> str:
        """`/matrix trust`: the owner says the new identity is theirs."""
        self._ensure()
        if not self.trust.confirm():
            return "Nothing to confirm: Herald trusts your current Matrix identity."
        self.hold = None
        self._notified.discard("identity")
        self.run(self._apply_trust(force=True))
        return "Herald now trusts your new Matrix identity and sends on Matrix again."

    def status(self) -> dict:
        self._ensure()
        c = self.client
        devices = [{"id": d.id, "name": d.display_name, "verified": d.verified,
                    "blacklisted": d.blacklisted}
                   for d in c.device_store.active_user_devices(self.owner())]
        return {"user": self.me(), "device": c.device_id, "hold": self.hold,
                "owner_identity": self.trust.pinned, "owner_devices": devices,
                "cross_signing": state.get("matrix.cross_signing"),
                "encrypted_rooms": sorted(self._known_encrypted())}

    def retry_cross_signing(self) -> str:
        self._ensure()
        self._notified.discard("crosssign")
        self._bootstrap_cross_signing()
        info = state.get("matrix.cross_signing") or {}
        return (f"Cross-signing: {info.get('did')}." if info.get("ok")
                else f"Cross-signing still fails: {info.get('error')}.")

    # -- emoji verification (SAS) --------------------------------------------

    def _mac_with_master(self, sas):
        """nio's MAC covers our device key; Element also wants our master
        key, to mark the bot *user* as verified."""
        from nio.event_builders import ToDeviceMessage  # noqa: PLC0415
        info = ("MATRIX_KEY_VERIFICATION_MAC"
                f"{sas.own_user}{sas.own_device}"
                f"{sas.other_olm_device.user_id}{sas.other_olm_device.id}{sas.transaction_id}")
        calc = sas.established_sas.calculate_mac
        macs = {f"ed25519:{sas.own_device}": calc(sas.own_fp_key, info + f"ed25519:{sas.own_device}")}
        master = self.xsign.sign_master_mac_key() if self.xsign else None
        if master:
            macs[f"ed25519:{master}"] = calc(master, info + f"ed25519:{master}")
        return ToDeviceMessage("m.key.verification.mac", sas.other_olm_device.user_id,
                               sas.other_olm_device.id,
                               {"mac": macs, "keys": calc(",".join(sorted(macs)), info + "KEY_IDS"),
                                "transaction_id": sas.transaction_id})

    async def _verification(self, to_device_events) -> None:
        from nio import KeyVerificationKey, KeyVerificationMac, KeyVerificationStart  # noqa: PLC0415
        from nio import UnknownToDeviceEvent  # noqa: PLC0415
        from nio.event_builders import ToDeviceMessage  # noqa: PLC0415
        c, owner = self.client, self.owner()
        for ev in to_device_events or []:
            if getattr(ev, "sender", None) != owner:
                continue
            if isinstance(ev, UnknownToDeviceEvent) and ev.type == "m.key.verification.request":
                content = ev.source.get("content") or {}
                tx, dev = content.get("transaction_id"), content.get("from_device")
                if tx and dev and "m.sas.v1" in (content.get("methods") or []):
                    self._sas[tx] = {"device": dev, "state": "ready"}
                    await c.to_device(ToDeviceMessage("m.key.verification.ready", owner, dev, {
                        "from_device": c.device_id, "methods": ["m.sas.v1"], "transaction_id": tx}))
            elif isinstance(ev, KeyVerificationStart):
                self._sas.setdefault(ev.transaction_id, {"device": ev.from_device})["state"] = "started"
                if ev.transaction_id in c.key_verifications:
                    await c.accept_key_verification(ev.transaction_id)
            elif isinstance(ev, KeyVerificationKey):
                sas = c.key_verifications.get(ev.transaction_id)
                info = self._sas.setdefault(ev.transaction_id, {})
                if sas and getattr(sas, "their_sas_key", None) and info.get("state") != "shown":
                    info["state"] = "shown"
                    emoji = "  ".join(f"{e} {name}" for e, name in sas.get_emoji())
                    self._flag(f"sas:{ev.transaction_id}",
                               f"Element wants to verify Herald on Matrix. Do these emoji match what "
                               f"Element shows?\n\n{emoji}\n\nSend `/matrix yes` if they match, "
                               f"`/matrix no` if not.", every=True)
            elif isinstance(ev, KeyVerificationMac):
                sas = c.key_verifications.get(ev.transaction_id)
                if sas and sas.verified:
                    await self._finish_sas(sas, ev.mac)

    async def _finish_sas(self, sas, their_macs: dict) -> None:
        from nio.event_builders import ToDeviceMessage  # noqa: PLC0415
        c = self.client
        room_id = (self._sas.get(sas.transaction_id) or {}).get("room")
        if room_id:
            await self._encrypted_put(room_id, "m.key.verification.done", {"m.relates_to": {
                "rel_type": "m.reference", "event_id": sas.transaction_id}}, uuid.uuid4().hex)
        else:
            await c.to_device(ToDeviceMessage("m.key.verification.done", sas.other_olm_device.user_id,
                                              sas.other_olm_device.id,
                                              {"transaction_id": sas.transaction_id}))
        self._sas.pop(sas.transaction_id, None)
        # Their MAC over their master key, checked here (nio checks only the
        # device): a verified master key settles an identity change.
        info = ("MATRIX_KEY_VERIFICATION_MAC"
                f"{sas.other_olm_device.user_id}{sas.other_olm_device.id}"
                f"{sas.own_user}{sas.own_device}{sas.transaction_id}")
        for key_id, mac in (their_macs or {}).items():
            pub = key_id.split(":", 1)[1]
            if pub in (self.trust.held, self.trust.pinned) and \
                    mac == sas.established_sas.calculate_mac(pub, info + key_id):
                if pub == self.trust.held:
                    self.trust.confirm()
                    self.hold = None
        self._owner_checked = 0
        await self._apply_trust(force=True)
        self._flag(f"sas-done:{sas.transaction_id}", "Matrix verification with Element succeeded.",
                   every=True)

    def answer_verification(self, yes: bool) -> str:
        self._ensure()
        c = self.client
        pending = [tx for tx, info in self._sas.items() if info.get("state") == "shown"]
        if not pending:
            return "No Matrix verification is waiting for an answer."
        tx = pending[-1]
        sas = c.key_verifications.get(tx)
        if sas is None:
            self._sas.pop(tx, None)
            return "That verification was cancelled."

        room_id = self._sas[tx].get("room")

        async def go():
            if not yes:
                if room_id:
                    sas.reject_sas()
                    msg = sas.get_cancellation()
                    await self._encrypted_put(room_id, msg.type, {
                        **{k: v for k, v in msg.content.items() if k != "transaction_id"},
                        "m.relates_to": {"rel_type": "m.reference", "event_id": tx}}, uuid.uuid4().hex)
                    self._sas.pop(tx, None)
                else:
                    await c.cancel_key_verification(tx, reject=True)
                return "Verification cancelled: the emoji did not match."
            sas.accept_sas()
            mac = self._mac_with_master(sas)
            if room_id:
                await self._encrypted_put(room_id, mac.type, {
                    **{k: v for k, v in mac.content.items() if k != "transaction_id"},
                    "m.relates_to": {"rel_type": "m.reference", "event_id": tx}}, uuid.uuid4().hex)
            else:
                await c.to_device(mac)
            self._sas[tx]["state"] = "confirmed"
            if sas.verified:
                await self._finish_sas(sas, {})
            return "Confirmed. Element finishes the verification on its side."
        return self.run(go())

    # -- receiving -----------------------------------------------------------

    def fetch(self, attachment: Attachment, dest_dir: pathlib.Path) -> pathlib.Path | None:
        from nio import DownloadResponse  # noqa: PLC0415
        from nio.crypto import decrypt_attachment  # noqa: PLC0415
        ref = attachment.ref or ""
        enc = None
        if ref.startswith("enc:"):
            try:
                enc = json.loads(ref[4:])
            except ValueError:
                return None
            ref = enc.get("url") or ""
        if not re.match(r"^mxc://[^/]+/[^/?#]+$", ref):
            return None
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", attachment.filename or "").strip("-") or "file"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{time.strftime('%Y-%m-%d')}-{safe}"
        try:
            resp = self.run(self.client.download(mxc=ref), timeout=180)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(resp, DownloadResponse):
            return None
        data = resp.body
        if enc is not None:
            try:
                data = decrypt_attachment(data, enc["key"]["k"], enc["hashes"]["sha256"], enc["iv"])
            except Exception:  # noqa: BLE001 -- a bad hash or key: no file
                return None
        dest.write_bytes(data)
        return dest

    @staticmethod
    def _reply_fallback(body: str) -> dict | None:
        """The quote a client put in front of a reply (`> <@who:hs> text`),
        as {"author", "text"}, or None."""
        quoted = []
        for line in (body or "").split("\n"):
            if not line.startswith(">"):
                break
            quoted.append(line[1:].lstrip(" "))
        if not quoted:
            return None
        m = re.match(r"^(?:\* )?<(@[^>]+)>\s?(.*)$", quoted[0])
        author = m.group(1) if m else ""
        if m:
            quoted[0] = m.group(2)
        return {"author": author, "text": "\n".join(quoted).strip()}

    @staticmethod
    def _strip_reply_fallback(body: str) -> str:
        lines = (body or "").split("\n")
        while lines and lines[0].startswith(">"):
            lines.pop(0)
        if lines and not lines[0].strip():
            lines.pop(0)
        return "\n".join(lines)

    def parse(self, room: str, ev: dict, cursor: str | None = None) -> Event | None:
        """A (decrypted) event dict as a bridge Event."""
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
        if etype == "m.room.member":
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
                fallback = self._reply_fallback(body)
                base["extra"] = {**(base.get("extra") or {}), "quote": {
                    "id": reply_to, "author": (fallback or {}).get("author") or "",
                    "text": (fallback or {}).get("text") or "",
                    "from_self": bool(fallback) and fallback.get("author") == self.me()}}
                body = self._strip_reply_fallback(body)
            return Event(kind="message", text=body, reply_to=reply_to, edited=edited, **base)
        if msgtype in ("m.image", "m.file", "m.video", "m.audio"):
            info = content.get("info") or {}
            filename = content.get("filename") or content.get("body") or "attachment"
            caption = content.get("body") if content.get("filename") and content.get("body") != filename else ""
            file = content.get("file")
            ref = ("enc:" + json.dumps({k: file.get(k) for k in ("url", "key", "iv", "hashes", "v")})
                   if isinstance(file, dict) else content.get("url"))
            att = Attachment(filename=filename, content_type=info.get("mimetype") or "",
                             size=info.get("size"), ref=ref)
            return Event(kind="message", text=caption or "", attachments=[att], reply_to=reply_to,
                         edited=edited, extra={"msgtype": msgtype}, **base)
        if msgtype == "m.location":
            m = re.match(r"geo:([-\d.]+),([-\d.]+)", content.get("geo_uri") or "")
            if m:
                return Event(kind="message", location={"latitude": float(m.group(1)),
                                                       "longitude": float(m.group(2))}, **base)
        return None

    def _accept(self, room_id: str, event) -> Event | None:
        """One nio timeline event: kept only if it is state or was decrypted
        from a trusted device. Everything else in an encrypted room is dropped."""
        from nio import MegolmEvent  # noqa: PLC0415
        src = getattr(event, "source", None) or {}
        etype = src.get("type")
        if etype == "m.room.member":
            return self.parse(room_id, src)
        if isinstance(event, MegolmEvent):
            self._pending.append((room_id, event, time.time()))
            return None
        if getattr(event, "sender", None) == self.me():
            return None
        if not getattr(event, "decrypted", False):
            if etype in ("m.room.message", "m.reaction") and getattr(event, "sender", "") == self.owner():
                self._flag(f"plain:{room_id}", "Herald ignored an unencrypted Matrix message: it only "
                           "reads end-to-end encrypted ones. If this room is not encrypted yet, Herald "
                           "turns encryption on in it; send the message again.")
                if room_id not in self._known_encrypted():
                    try:
                        asyncio.run_coroutine_threadsafe(self._encrypt_room(room_id), self._lp.loop)
                    except Exception:  # noqa: BLE001
                        pass
            return None
        if not getattr(event, "verified", False):
            self._owner_checked = 0
            self._flag(f"unverified:{room_id}", "Herald ignored an encrypted Matrix message from a "
                       "device it does not trust. Verify that device from your other session (or "
                       "verify Herald with emoji), then send it again.")
            return None
        content = src.get("content") or {}
        if etype == "m.room.message" and content.get("msgtype") == "m.key.verification.request":
            if src.get("sender") == self.owner() and content.get("to") in (None, self.me()):
                self._inroom_request(room_id, src)
            return None
        if (etype or "").startswith("m.key.verification."):
            if src.get("sender") == self.owner():
                self._inroom_event(room_id, src)
            return None
        return self.parse(room_id, src)

    # -- emoji verification inside a room ------------------------------------
    #
    # Element verifies another *user* (the bot) in their shared room: the
    # request is an m.room.message with msgtype m.key.verification.request and
    # every later step is an (encrypted) room event that points back at it with
    # an m.reference relation. The protocol is the same SAS as over to-device,
    # with the request's event id as the transaction id, so nio's Sas does the
    # cryptography; only the transport differs.

    def _fire(self, coro) -> None:
        """Run `coro` on the Matrix loop without waiting (callable from the
        loop itself, where waiting would deadlock)."""
        fut = asyncio.run_coroutine_threadsafe(coro, self._lp.loop)
        fut.add_done_callback(lambda f: f.exception() and print(
            f"matrix: verification step failed ({type(f.exception()).__name__}: {f.exception()})",
            file=sys.stderr, flush=True))

    def _inroom_send(self, room_id: str, request_id: str, event_type: str, content: dict) -> None:
        content = {k: v for k, v in content.items() if k != "transaction_id"}
        content["m.relates_to"] = {"rel_type": "m.reference", "event_id": request_id}
        self._fire(self._encrypted_put(room_id, event_type, content, uuid.uuid4().hex))

    def _flush_inroom(self, request_id: str) -> None:
        """Take nio's queued verification messages for this request off the
        to-device queue and send them into the room instead."""
        info = self._sas.get(request_id) or {}
        room_id = info.get("room")
        if not room_id:
            return
        olm = self.client.olm
        mine = [m for m in olm.outgoing_to_device_messages
                if (m.content or {}).get("transaction_id") == request_id]
        for m in mine:
            olm.outgoing_to_device_messages.remove(m)
            self._inroom_send(room_id, request_id, m.type, m.content)

    def _inroom_request(self, room_id: str, src: dict) -> None:
        content = src.get("content") or {}
        if "m.sas.v1" not in (content.get("methods") or []):
            return
        request_id = src.get("event_id")
        self._sas[request_id] = {"room": room_id, "device": content.get("from_device"), "state": "ready"}
        self._inroom_send(room_id, request_id, "m.key.verification.ready",
                          {"from_device": self.client.device_id, "methods": ["m.sas.v1"]})

    def _inroom_event(self, room_id: str, src: dict) -> None:
        from nio import (KeyVerificationKey, KeyVerificationMac,  # noqa: PLC0415
                         KeyVerificationStart, ToDeviceEvent)
        content = src.get("content") or {}
        request_id = ((content.get("m.relates_to") or {}).get("event_id"))
        etype = src.get("type")
        if not request_id or request_id not in self._sas:
            return
        if etype in ("m.key.verification.ready", "m.key.verification.done"):
            return
        c, info = self.client, self._sas[request_id]
        if etype == "m.key.verification.start" and "from_device" in content:
            info["device"] = content["from_device"]
        ev = ToDeviceEvent.parse_event({"type": etype, "sender": src.get("sender"),
                                        "content": {**content, "transaction_id": request_id}})
        if ev is None or not hasattr(ev, "transaction_id"):
            return
        # The start commitment is over the content as it was sent.
        ev.source = {"type": etype, "sender": src.get("sender"), "content": content}
        if isinstance(ev, KeyVerificationStart) and not ev.from_device:
            ev.from_device = info.get("device")
        c.olm.handle_key_verification(ev)
        sas = c.key_verifications.get(request_id)
        if isinstance(ev, KeyVerificationStart) and sas and not sas.canceled:
            info["state"] = "started"
            self._inroom_send(room_id, request_id, "m.key.verification.accept",
                              sas.accept_verification().content)
        self._flush_inroom(request_id)
        if isinstance(ev, KeyVerificationKey) and sas and getattr(sas, "their_sas_key", None) \
                and info.get("state") != "shown":
            info["state"] = "shown"
            emoji = "  ".join(f"{e} {name}" for e, name in sas.get_emoji())
            self._flag(f"sas:{request_id}",
                       f"Element wants to verify Herald on Matrix. Do these emoji match what "
                       f"Element shows?\n\n{emoji}\n\nSend `/matrix yes` if they match, "
                       f"`/matrix no` if not.", every=True)
        if isinstance(ev, KeyVerificationMac) and sas and sas.verified:
            self._fire(self._finish_sas(sas, ev.mac))

    async def _housekeep(self, resp) -> list[Event]:
        """After each sync: keys, trust, verification, retried decryptions."""
        c = self.client
        changed = set(getattr(getattr(resp, "device_list", None), "changed", []) or [])
        if self.owner() in changed:
            self._owner_checked = 0
        if c.should_upload_keys:
            await c.keys_upload()
        if c.should_query_keys:
            await c.keys_query()
        if c.should_claim_keys:
            await c.keys_claim(c.get_users_for_key_claiming())
        await self._apply_trust()
        await self._verification(getattr(resp, "to_device_events", []))
        await c.send_to_device_messages()
        out = []
        still = []
        for room_id, event, seen in self._pending:
            try:
                decrypted = c.decrypt_event(event)
            except Exception:  # noqa: BLE001 -- no key yet
                decrypted = None
            if decrypted is not None and getattr(decrypted, "decrypted", False):
                ev = self._accept(room_id, decrypted)
                if ev:
                    out.append(ev)
            elif time.time() - seen < PENDING_SECONDS:
                if not getattr(event, "_herald_asked", False):
                    try:
                        await c.request_room_key(event)
                    except Exception:  # noqa: BLE001
                        pass
                    event._herald_asked = True
                still.append((room_id, event, seen))
            else:
                out.append(Event(transport=NAME, conversation=room_id, kind="encrypted",
                                 sender=event.sender, message_id=event.event_id, ts=time.time()))
        self._pending = still
        return out

    def _handle_invites(self, invites: dict) -> list[Event]:
        out = []
        for room_id, info in (invites or {}).items():
            inviter = None
            for ev in getattr(info, "invite_state", []) or []:
                src = getattr(ev, "source", {}) or {}
                if src.get("type") == "m.room.member" and src.get("state_key") == self.me():
                    inviter = src.get("sender")
            if inviter and self.is_owner(inviter):
                from nio import JoinResponse  # noqa: PLC0415
                joined = isinstance(self._lp.run(self.client.join(room_id)), JoinResponse)
                chatlog.sent(NAME, "join", room_id, ok=joined)
                if joined:
                    out.append(Event(transport=NAME, conversation=room_id, kind="membership",
                                     sender=inviter, ts=time.time()))
            else:
                print(f"matrix: ignoring an invite to {room_id} from {inviter}", file=sys.stderr, flush=True)
        return out

    def receive(self, cursor: str | None, stop):
        from nio import SyncResponse  # noqa: PLC0415
        c = self._ensure()
        since = cursor
        while not stop.is_set():
            first = self._first_sync
            try:
                resp = self._lp.run(c.sync(timeout=0 if (since is None or first) else 30000,
                                           sync_filter=_SYNC_FILTER, since=since, full_state=first),
                                    timeout=90)
            except Exception as exc:  # noqa: BLE001
                resp = exc
            if not isinstance(resp, SyncResponse):
                if stop.is_set():
                    return
                print(f"matrix: sync failed ({str(resp)[:200]}); retrying", file=sys.stderr, flush=True)
                stop.wait(5)
                continue
            self._first_sync = False
            for room_id, room in c.rooms.items():
                if room.encrypted:
                    self._mark_encrypted(room_id)
            try:
                retried = self._lp.run(self._housekeep(resp), timeout=120)
            except Exception as exc:  # noqa: BLE001
                print(f"matrix: housekeeping failed ({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)
                retried = []
            if since is None:
                # First run ever: start from now instead of answering old history.
                since = resp.next_batch
                yield Event(transport=NAME, conversation="", kind="cursor", cursor=since)
                continue
            events = list(self._handle_invites(resp.rooms.invite))
            for room_id, info in resp.rooms.join.items():
                for event in info.timeline.events:
                    ev = self._accept(room_id, event)
                    if ev is not None:
                        events.append(ev)
            events += retried
            for event in events:
                yield event
            since = resp.next_batch
            yield Event(transport=NAME, conversation="", kind="cursor", cursor=since)
