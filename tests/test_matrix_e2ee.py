"""End-to-end encrypted Matrix, with two real matrix-nio (vodozemac) clients
talking through a fake homeserver (tests/fakematrix.py): the bot is Herald's
MatrixTransport, the owner is a plain nio client standing in for Element,
with cross-signing of its own.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

try:
    import nio  # noqa: F401
    HAVE_NIO = True
except ImportError:  # pragma: no cover
    HAVE_NIO = False

from herald import config  # noqa: E402
from herald.chat import matrix_crypto as mc  # noqa: E402

BOT, OWNER = "@herald:example.org", "@angad:example.org"


class CryptoUnitTests(unittest.TestCase):
    def test_signatures_round_trip_and_ignore_signatures_and_unsigned(self):
        key = mc.Key()
        obj = {"user_id": BOT, "b": [1, 2], "a": "é", "unsigned": {"x": 1}}
        signed = key.sign(obj, BOT)
        self.assertTrue(mc.verify(signed, BOT, f"ed25519:{key.public}", key.public))
        signed["unsigned"] = {"changed": True}
        self.assertTrue(mc.verify(signed, BOT, f"ed25519:{key.public}", key.public))
        signed["a"] = "e"
        self.assertFalse(mc.verify(signed, BOT, f"ed25519:{key.public}", key.public))
        self.assertEqual(mc.canonical({"b": 1, "a": "é"}), '{"a":"é","b":1}'.encode())

    def test_matches_vodozemac_ed25519(self):
        import vodozemac
        key = mc.Key()
        obj = {"hello": "world"}
        sig = key.sign(obj, BOT)["signatures"][BOT][f"ed25519:{key.public}"]
        vodozemac.Ed25519PublicKey.from_base64(key.public).verify_signature(
            mc.signing_bytes(obj), vodozemac.Ed25519Signature.from_base64(sig))

    def test_owner_trust_pins_then_holds_on_change(self):
        with tempfile.TemporaryDirectory() as td:
            master, ssk = mc.Key(), mc.Key()
            def keys(m, s, devices):
                mk = {"user_id": OWNER, "usage": ["master"], "keys": {f"ed25519:{m.public}": m.public}}
                sk = m.sign({"user_id": OWNER, "usage": ["self_signing"],
                             "keys": {f"ed25519:{s.public}": s.public}}, OWNER)
                return {"master": mk, "self_signing": sk, "devices": devices}
            signed_dev = ssk.sign({"user_id": OWNER, "device_id": "A", "keys": {}}, OWNER)
            stray = {"user_id": OWNER, "device_id": "B", "keys": {}}
            t = mc.OwnerTrust(pathlib.Path(td), OWNER)
            v = t.evaluate(keys(master, ssk, {"A": signed_dev, "B": stray}))
            self.assertEqual((v["event"], v["trusted"], v["untrusted"]), ("pinned", ["A"], ["B"]))
            other, ssk2 = mc.Key(), mc.Key()
            v = mc.OwnerTrust(pathlib.Path(td), OWNER).evaluate(
                keys(other, ssk2, {"A": ssk2.sign({"user_id": OWNER, "device_id": "A"}, OWNER)}))
            self.assertEqual((v["event"], v["trusted"]), ("changed", []))
            t2 = mc.OwnerTrust(pathlib.Path(td), OWNER)
            self.assertEqual(t2.held, other.public)
            self.assertTrue(t2.confirm())
            self.assertEqual(t2.pinned, other.public)


class _Loop:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, timeout=30):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


@unittest.skipUnless(HAVE_NIO, "matrix-nio[e2e] is not installed")
class EncryptedChatTests(unittest.TestCase):
    """The whole path: login once, cross-sign, encrypted rooms both ways."""

    def setUp(self):
        from fakematrix import FakeHomeserver
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        self.hs = FakeHomeserver()
        self.addCleanup(self.hs.close)
        self.hs.add_user(BOT, "botpw")
        self.hs.add_user(OWNER, "ownerpw")
        self.flags: list[str] = []
        self.state: dict = {}
        settings = {"matrix.homeserver": self.hs.url, "matrix.user_id": BOT, "matrix.owner": OWNER,
                    "matrix.home_room": None, "matrix.data_dir": str(self.home / "matrix"),
                    "matrix.device_id": None}
        real_get = config.get
        for p in (mock.patch.object(config, "get", side_effect=lambda k, d=None: settings[k] if k in settings else real_get(k, d)),
                  mock.patch.object(config, "SECRETS_PATH", self.home / "secrets.json"),
                  mock.patch.dict(os.environ, {"HERALD_MATRIX_PASSWORD": "botpw"}),
                  mock.patch("herald.notify.send", side_effect=lambda text, **k: self.flags.append(text) or True),
                  mock.patch("herald.chat.state.get", side_effect=lambda k, d=None: self.state.get(k, d)),
                  mock.patch("herald.chat.state.put", side_effect=lambda k, v: self.state.__setitem__(k, v))):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("HERALD_MATRIX_ACCESS_TOKEN", None)
        config._secrets = None
        self.addCleanup(setattr, config, "_secrets", None)
        self.owner_loop = _Loop()
        self.owner = self.make_owner()
        self.bots = []

    # -- the owner (an Element stand-in) -------------------------------------
    def make_owner(self, device_id=None, cross_sign=True):
        from nio import AsyncClient, AsyncClientConfig
        store = self.home / f"owner-{device_id or 'main'}"
        store.mkdir()
        cfg = AsyncClientConfig(encryption_enabled=True, store_sync_tokens=False)
        client = AsyncClient(self.hs.url, OWNER, device_id=device_id, store_path=str(store), config=cfg)

        async def go():
            await client.login("ownerpw", device_name="Element")
            await client.keys_upload()
            return client
        self.owner_loop.run(go())
        if cross_sign:
            self.owner_xs = mc.CrossSigning(store, self.hs.url, OWNER, client.device_id,
                                            client.access_token, "ownerpw")
            self.owner_xs.bootstrap()
        return client

    def owner_sync(self, client=None, rounds=2):
        client = client or self.owner

        async def go():
            for _ in range(rounds):
                await client.sync(timeout=100, full_state=True)
                if client.should_query_keys:
                    await client.keys_query()
                await client.send_to_device_messages()
        self.owner_loop.run(go())

    def owner_send(self, room, text, client=None):
        client = client or self.owner

        async def go():
            await client.sync(timeout=100, full_state=True)
            if client.should_query_keys:
                await client.keys_query()
            for dev in client.device_store.active_user_devices(BOT):
                client.verify_device(dev)
            return await client.room_send(room, "m.room.message", {"msgtype": "m.text", "body": text})
        return self.owner_loop.run(go())

    # -- the bot -------------------------------------------------------------
    def bot(self):
        from herald.chat.matrix import MatrixTransport
        t = MatrixTransport()
        self.bots.append(t)
        return t

    def receive_until(self, bot, predicate, timeout=20):
        stop = threading.Event()
        got = []

        def run():
            for ev in bot.receive(None if not hasattr(self, "cursor") else self.cursor, stop):
                if ev.kind == "cursor":
                    self.cursor = ev.cursor
                    continue
                got.append(ev)
                if predicate(ev):
                    stop.set()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout)
        stop.set()
        thread.join(5)
        return got

    def start_bot_room(self):
        bot = self.bot()
        room = bot.home()
        self.assertTrue(room)

        async def join():
            await self.owner.sync(timeout=100, full_state=True)
            await self.owner.join(room)
            await self.owner.sync(timeout=100, full_state=True)
        self.owner_loop.run(join())
        # One bot sync to learn the room's state and the owner's devices.
        self.receive_until(bot, lambda ev: False, timeout=3)
        return bot, room

    # -- tests ---------------------------------------------------------------
    def test_login_once_and_cross_sign_the_device(self):
        bot = self.bot()
        bot._ensure()
        session = json.loads((self.home / "matrix" / "session.json").read_text())
        self.assertEqual(self.hs.login_count, 2)       # the owner, then the bot
        self.assertEqual(oct((self.home / "matrix" / "session.json").stat().st_mode & 0o777), "0o600")
        cs = self.hs.cross[BOT]
        ssk = mc.key_of(cs["self_signing"])
        device = self.hs.device_keys[BOT][session["device_id"]]
        self.assertTrue(mc.verify(device, BOT, f"ed25519:{ssk}", ssk))
        # A restart restores the same device; no new login.
        again = self.bot()
        again._ensure()
        self.assertEqual(self.hs.login_count, 2)
        self.assertEqual(again.client.device_id, session["device_id"])

    def test_a_revoked_token_logs_in_again_on_the_same_device(self):
        bot = self.bot()
        bot._ensure()
        device = bot.client.device_id
        self.hs.tokens.clear()
        again = self.bot()
        again._ensure()
        self.assertEqual(again.client.device_id, device)

    def test_messages_both_ways_are_encrypted(self):
        bot, room = self.start_bot_room()
        self.assertTrue(any(e["type"] == "m.room.encryption" for _, r, e in self.hs.stream if r == room))
        self.owner_send(room, "hello herald")
        got = self.receive_until(bot, lambda ev: ev.kind == "message")
        msgs = [ev for ev in got if ev.kind == "message"]
        self.assertEqual([m.text for m in msgs], ["hello herald"])
        self.assertEqual(msgs[0].sender, OWNER)
        sent = bot.send(room, "hi **back**")
        self.assertTrue(sent.ok, sent.error)
        react = bot.react(room, msgs[0].message_id, "👍")
        self.assertTrue(react.ok, react.error)
        stored = [e for _, r, e in self.hs.stream if r == room and e["sender"] == BOT
                  and e["type"] not in ("m.room.member", "m.room.create", "m.room.encryption", "m.room.name")
                  and "state_key" not in e]
        self.assertTrue(stored)
        self.assertTrue(all(e["type"] == "m.room.encrypted" for e in stored), [e["type"] for e in stored])
        # No plaintext fields (a short word could appear inside base64 by chance).
        dumped = json.dumps([e["content"] for e in stored])
        for field in ('"body"', '"msgtype"', '"formatted_body"'):
            self.assertNotIn(field, dumped)
        # The owner can read it (collected across syncs: nio resumes from its token).
        from nio import RoomMessageText
        texts = []
        for _ in range(10):
            resp = self.owner_loop.run(self.owner.sync(timeout=200, full_state=True))
            if room in resp.rooms.join:
                texts += [ev.body for ev in resp.rooms.join[room].timeline.events
                          if isinstance(ev, RoomMessageText)]
            if "hi back" in texts:
                break
        self.assertIn("hi back", texts)

    def test_home_room_is_created_once_encrypted_and_invites_the_owner(self):
        bot = self.bot()
        room = bot.home()
        self.assertEqual(bot.home(), room)
        creates = [b for m, p, b in self.hs.requests if p == "/_matrix/client/v3/createRoom"]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0]["invite"], [OWNER])
        self.assertIn({"type": "m.room.encryption", "state_key": "",
                       "content": {"algorithm": "m.megolm.v1.aes-sha2"}}, creates[0]["initial_state"])
        topic = bot.create_thread("Taxes")
        body = [b for m, p, b in self.hs.requests if p == "/_matrix/client/v3/createRoom"][-1]
        self.assertEqual((body["name"], body["invite"]), ("Taxes", [OWNER]))
        self.assertTrue(topic.startswith("!"))

    def test_only_rooms_with_just_the_owner_are_topics(self):
        bot, room = self.start_bot_room()
        self.assertTrue(bot.eligible(room))
        self.hs.add_user("@eve:example.org", "x")
        self.hs._emit(room, {"type": "m.room.member", "state_key": "@eve:example.org",
                             "sender": OWNER, "content": {"membership": "invite"}})
        self.receive_until(bot, lambda ev: False, timeout=2)
        self.assertFalse(bot.eligible(room))
        self.assertFalse(bot.eligible("not-a-room"))

    def test_first_sync_starts_from_now_and_edits_are_replacements(self):
        bot, room = self.start_bot_room()
        self.assertTrue(getattr(self, "cursor", None))      # history was skipped
        first = bot.send(room, "draft")
        edited = bot.edit(room, first.message_ids[0], "final")
        self.assertTrue(edited.ok, edited.error)
        self.assertEqual(edited.message_ids, first.message_ids)
        resp = self.owner_loop.run(self.owner.sync(timeout=100, full_state=True))
        from nio import RoomMessageText
        bodies = [ev.source["content"] for ev in resp.rooms.join[room].timeline.events
                  if isinstance(ev, RoomMessageText)]
        replace = [c for c in bodies if (c.get("m.relates_to") or {}).get("rel_type") == "m.replace"]
        self.assertEqual(replace[0]["m.new_content"]["body"], "final")
        self.assertEqual(replace[0]["m.relates_to"]["event_id"], first.message_ids[0])

    def test_a_retried_send_reuses_its_transaction_id(self):
        bot, room = self.start_bot_room()
        bot.send(room, "once", txn="tx-fixed")
        bot.send(room, "once", txn="tx-fixed")
        paths = [p for m, p, b in self.hs.requests if "/send/m.room.encrypted/" in p]
        self.assertTrue(paths)
        self.assertTrue(all(p.endswith("/tx-fixed") for p in paths))

    def test_received_encrypted_files_download_and_decrypt(self):
        bot, room = self.start_bot_room()
        from nio import UploadResponse
        import io as _io
        blob = b"owner's scan"

        async def send():
            await self.owner.sync(timeout=100, full_state=True)
            if self.owner.should_query_keys:
                await self.owner.keys_query()
            for dev in self.owner.device_store.active_user_devices(BOT):
                self.owner.verify_device(dev)
            up, keys = await self.owner.upload(_io.BytesIO(blob), content_type="application/octet-stream",
                                               filename="scan.txt", encrypt=True, filesize=len(blob))
            assert isinstance(up, UploadResponse)
            return await self.owner.room_send(room, "m.room.message", {
                "msgtype": "m.file", "body": "scan.txt", "filename": "scan.txt",
                "file": {"url": up.content_uri, **keys}, "info": {"mimetype": "text/plain", "size": len(blob)}})
        self.owner_loop.run(send())
        got = self.receive_until(bot, lambda ev: ev.kind == "message")
        msg = next(ev for ev in got if ev.kind == "message")
        self.assertTrue(msg.attachments[0].ref.startswith("enc:"))
        path = bot.fetch(msg.attachments[0], self.home / "in")
        self.assertEqual(path.read_bytes(), blob)

    def test_files_are_encrypted_at_rest_on_the_server(self):
        bot, room = self.start_bot_room()
        path = self.home / "secret-note.txt"
        path.write_text("TOP SECRET CONTENTS")
        self.assertTrue(bot.send_file(room, path).ok)
        self.assertTrue(self.hs.media)
        self.assertNotIn(b"TOP SECRET", b"".join(self.hs.media.values()))

    def test_never_plaintext_when_encryption_state_is_lost(self):
        bot, room = self.start_bot_room()
        before = len(self.hs.stream)
        bot.client.rooms[room].encrypted = False
        sent = bot.send(room, "should not go out")
        self.assertFalse(sent.ok)
        self.assertIn("plaintext", sent.error)
        self.assertEqual(len(self.hs.stream), before)

    def test_unencrypted_messages_from_the_owner_are_ignored_and_flagged(self):
        bot, room = self.start_bot_room()
        self.hs._emit(room, {"type": "m.room.message", "sender": OWNER,
                             "content": {"msgtype": "m.text", "body": "plaintext injected"}})
        got = self.receive_until(bot, lambda ev: False, timeout=3)
        self.assertFalse([ev for ev in got if ev.kind == "message"])
        self.assertTrue(any("unencrypted" in f for f in self.flags))

    def test_owner_identity_change_stops_sending_until_confirmed(self):
        bot, room = self.start_bot_room()
        self.assertTrue(bot.send(room, "before").ok)
        # The owner resets cross-signing (new master key).
        self.owner_xs.master = None
        self.hs.cross.pop(OWNER)
        self.owner_xs.bootstrap()
        bot.run(bot._apply_trust(force=True))
        self.assertTrue(bot.hold)
        self.assertTrue(any("identity changed" in f for f in self.flags))
        self.assertFalse(bot.send(room, "during").ok)
        self.assertIn("now trusts", bot.confirm_identity())
        self.assertIsNone(bot.hold)
        self.assertTrue(bot.send(room, "after").ok)

    def test_a_device_the_owner_did_not_sign_gets_no_keys(self):
        bot, room = self.start_bot_room()
        stray = self.make_owner(device_id="STRAY", cross_sign=False)
        self.owner_sync(stray)
        bot.run(bot._apply_trust(force=True))
        devs = {d.id: d for d in bot.client.device_store.active_user_devices(OWNER)}
        self.assertTrue(devs["STRAY"].blacklisted)
        self.assertTrue(devs[self.owner.device_id].verified)
        self.assertTrue(any("STRAY" in f for f in self.flags))

    def test_mas_cross_signing_reset_reports_the_approval_url(self):
        bot = self.bot()
        bot._ensure()
        (self.home / "matrix" / "cross_signing.json").unlink()
        self.hs.mas = True
        again = self.bot()
        again._ensure()
        info = json.dumps(again.status()["cross_signing"])
        self.assertIn("approved in a browser", info)
        self.assertTrue(any("https://account.example.org/reset" in f for f in self.flags))

    def test_emoji_verification_with_the_owner(self):
        bot, room = self.start_bot_room()
        from nio import KeyVerificationStart  # noqa: F401
        bot_device = bot.client.device_id

        async def start():
            await self.owner.sync(timeout=100)
            if self.owner.should_query_keys:
                await self.owner.keys_query()
            device = self.owner.device_store[BOT][bot_device]
            return await self.owner.start_key_verification(device)
        self.owner_loop.run(start())
        # The bot accepts, the owner sends its key, the bot shows emoji.
        self.receive_until(bot, lambda ev: False, timeout=2)
        self.owner_sync()
        self.receive_until(bot, lambda ev: False, timeout=2)
        self.assertTrue(any("emoji match" in f for f in self.flags), self.flags)
        self.owner_sync()
        tx = next(iter(self.owner.key_verifications))

        async def owner_confirm():
            await self.owner.confirm_short_auth_string(tx)
        self.owner_loop.run(owner_confirm())
        self.assertIn("Confirmed", bot.answer_verification(True))
        self.receive_until(bot, lambda ev: False, timeout=2)
        self.owner_sync()
        self.assertTrue(self.owner.key_verifications[tx].verified)
        owner_dev = bot.client.device_store[OWNER][self.owner.device_id]
        self.assertTrue(owner_dev.verified)

    def test_in_room_emoji_verification_like_element(self):
        """Element verifies another user in their DM: every step is an
        encrypted room event relating to the request."""
        from nio import ToDeviceEvent
        from nio.crypto import Sas
        bot, room = self.start_bot_room()
        bot_device = bot.client.device_id
        o = self.owner

        async def owner_room_send(etype, content):
            await o.sync(timeout=100)
            if o.should_query_keys:
                await o.keys_query()
            for dev in o.device_store.active_user_devices(BOT):
                o.verify_device(dev)
            return await o.room_send(room, etype, content, ignore_unverified_devices=True)

        def to_room(content, req):
            c = {k: v for k, v in content.items() if k != "transaction_id"}
            c["m.relates_to"] = {"rel_type": "m.reference", "event_id": req}
            return c

        seen: list[dict] = []

        def owner_events(kind):
            # nio continues from its own last sync token, so keep everything seen.
            resp = self.owner_loop.run(o.sync(timeout=100, full_state=True))
            if room in resp.rooms.join:
                seen.extend(getattr(ev, "source", {}) or {} for ev in resp.rooms.join[room].timeline.events)
            return [s for s in seen if s.get("type") == kind and s.get("sender") == BOT]

        req = self.owner_loop.run(owner_room_send("m.room.message", {
            "msgtype": "m.key.verification.request", "body": "verify", "to": BOT,
            "from_device": o.device_id, "methods": ["m.sas.v1"]})).event_id
        self.receive_until(bot, lambda ev: False, timeout=2)
        self.assertTrue(owner_events("m.key.verification.ready"))
        bot_olm_device = o.device_store[BOT][bot_device]
        sas = Sas(OWNER, o.device_id, o.olm.account.identity_keys["ed25519"], bot_olm_device, req)
        start = to_room(sas.start_verification().content, req)
        # nio's own Sas checks the commitment against its to-device start
        # content; Element (and the bot) use the content as sent in the room.
        from hashlib import sha256
        from nio import Api
        sas._check_commitment = lambda key: sas.commitment == sha256(
            key.encode() + Api.to_canonical_json(start).encode()).hexdigest()
        self.owner_loop.run(owner_room_send("m.key.verification.start", start))
        self.receive_until(bot, lambda ev: False, timeout=2)
        accept = owner_events("m.key.verification.accept")[-1]
        sas.receive_accept_event(ToDeviceEvent.parse_event({
            "type": "m.key.verification.accept", "sender": BOT,
            "content": {**accept["content"], "transaction_id": req}}))
        self.owner_loop.run(owner_room_send("m.key.verification.key", to_room(sas.share_key().content, req)))
        self.receive_until(bot, lambda ev: False, timeout=2)
        key = owner_events("m.key.verification.key")[-1]
        sas.receive_key_event(ToDeviceEvent.parse_event({
            "type": "m.key.verification.key", "sender": BOT,
            "content": {**key["content"], "transaction_id": req}}))
        prompt = next(f for f in self.flags if "emoji match" in f)
        for emoji, name in sas.get_emoji():
            self.assertIn(f"{emoji} {name}", prompt)
        sas.accept_sas()
        self.owner_loop.run(owner_room_send("m.key.verification.mac", to_room(sas.get_mac().content, req)))
        self.assertIn("Confirmed", bot.answer_verification(True))
        self.receive_until(bot, lambda ev: False, timeout=2)
        mac = owner_events("m.key.verification.mac")[-1]
        sas.receive_mac_event(ToDeviceEvent.parse_event({
            "type": "m.key.verification.mac", "sender": BOT,
            "content": {**mac["content"], "transaction_id": req}}))
        self.assertTrue(sas.verified)
        for _ in range(25):
            done = owner_events("m.key.verification.done")
            if done:
                break
            time.sleep(0.2)
        self.assertTrue(done)
        master = mc.key_of(self.hs.cross[BOT]["master"])
        self.assertIn(f"ed25519:{master}", mac["content"]["mac"])
        self.assertTrue(bot.client.device_store[OWNER][o.device_id].verified)
        # None of it travelled in plaintext.
        steps = [e for _, r, e in self.hs.stream if r == room and e["type"].startswith("m.key.verification")]
        self.assertEqual(steps, [])

    def test_a_verification_request_gets_ready(self):
        bot, room = self.start_bot_room()
        from nio.event_builders import ToDeviceMessage
        msg = ToDeviceMessage("m.key.verification.request", BOT, bot.client.device_id,
                              {"from_device": self.owner.device_id, "methods": ["m.sas.v1"],
                               "transaction_id": "txREQ", "timestamp": int(time.time() * 1000)})
        self.owner_loop.run(self.owner.to_device(msg))
        self.receive_until(bot, lambda ev: False, timeout=2)
        ready = [m for m in self.hs.requests if m[1].startswith("/_matrix/client/v3/sendToDevice/m.key.verification.ready")]
        self.assertTrue(ready)


class BridgeCommandTests(unittest.TestCase):
    """/matrix is answered by the bridge, from any network, never by a model."""

    def test_matrix_command_routes_to_the_transport(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("chat_matrix_cmd", str(ROOT / "bin/herald-chat"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        bridge = importlib.util.module_from_spec(spec)
        loader.exec_module(bridge)
        from herald.chat.base import Event
        mx = mock.Mock()
        mx.confirm_identity.return_value = "trusted now"
        mx.answer_verification.return_value = "confirmed"
        mx.status.return_value = {"user": BOT, "device": "D1", "hold": "paused for a reason",
                                  "owner_devices": [{"id": "A", "name": "Element", "verified": True,
                                                     "blacklisted": False}],
                                  "cross_signing": {"ok": True, "did": "already cross-signed"}}
        sent = []
        with mock.patch.object(bridge.chat, "configured", return_value=["signal", "matrix"]), \
                mock.patch.object(bridge.chat, "get", return_value=mx), \
                mock.patch.object(bridge, "send", side_effect=lambda key, text, **k: sent.append(text)):
            for text in ("/matrix trust", "/matrix yes", "/matrix no", "/matrix", "/matrix nonsense"):
                ev = Event(transport="signal", conversation="dm", sender="owner", text=text)
                bridge._handle_matrix(bridge.make_update(ev))
        mx.confirm_identity.assert_called_once()
        self.assertEqual([c.args for c in mx.answer_verification.call_args_list], [(True,), (False,)])
        self.assertIn("PAUSED: paused for a reason", sent[3])
        self.assertIn("A Element: trusted", sent[3])
        self.assertIn("/matrix trust", sent[4])


if __name__ == "__main__":
    unittest.main()
