"""Signal (signal-cli JSON-RPC + SSE) and Matrix (client-server API) against
mocked servers: what is sent, what is parsed, and who counts as the owner."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import config  # noqa: E402
from herald.chat import matrix as mx, signal as sg  # noqa: E402
from herald.chat.base import Attachment  # noqa: E402

OWNER = "8b0c5f4e-1111-4222-8333-444455556666"
OWNER_NUMBER = "+15550002"
BOT = "+15550001"


def settings(values: dict):
    real = config.get

    def get(key, default=None):
        return values[key] if key in values else real(key, default)
    return mock.patch.object(config, "get", side_effect=get)


class Response:
    def __init__(self, status=200, body=None, lines=None, content=b""):
        self.status_code = status
        self._body = body
        self._lines = lines or []
        self._content = content

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_lines(self, decode_unicode=True):
        yield from self._lines

    def iter_content(self, size):
        yield self._content

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class SignalCli:
    """A stand-in for signal-cli's HTTP daemon."""

    def __init__(self):
        self.calls: list[dict] = []
        self.results: dict[str, object] = {}
        self.stream: list[str] = []
        self.headers: list[dict] = []

    def post(self, url, json=None, timeout=None):
        assert url.endswith("/api/v1/rpc"), url
        self.calls.append(json)
        result = self.results.get(json["method"], {"timestamp": 1700000000123})
        if isinstance(result, Exception):
            raise result
        if isinstance(result, dict) and "error" in result:
            return Response(200, {"jsonrpc": "2.0", "error": result["error"], "id": json["id"]})
        return Response(200, {"jsonrpc": "2.0", "result": result, "id": json["id"]})

    def get(self, url, headers=None, stream=False, timeout=None):
        assert url.endswith("/api/v1/events"), url
        self.headers.append(dict(headers or {}))
        return Response(200, lines=list(self.stream))

    def last(self, method):
        return [c for c in self.calls if c["method"] == method][-1]["params"]


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = settings({"signal.account": BOT, "signal.owner": OWNER,
                            "signal.owner_aliases": [OWNER_NUMBER], "signal.data_dir": self.tmp.name,
                            "signal.rpc_url": "http://127.0.0.1:8080", "signal.account_uuid": None})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cli = SignalCli()
        self.t = sg.SignalTransport(session=self.cli)

    def test_daemon_command_uses_the_documented_flags(self):
        cmd = sg.daemon_command()
        self.assertEqual(cmd[:1], ["signal-cli"])
        self.assertEqual(cmd[cmd.index("--data-dir") + 1], self.tmp.name)
        self.assertEqual(cmd[cmd.index("-a") + 1], BOT)
        self.assertEqual(cmd[cmd.index("--http") + 1], "127.0.0.1:8080")
        self.assertEqual(cmd[cmd.index("--receive-mode") + 1], "on-start")
        with mock.patch.dict("os.environ", {"HERALD_SIGNAL_ACCOUNT": "+15559999"}):
            self.assertEqual(sg.account(), "+15559999")

    def test_send_converts_markdown_to_text_styles(self):
        sent = self.t.send("dm", "**Hi** there")
        self.assertEqual(sent.message_ids, ["1700000000123"])
        params = self.cli.last("send")
        self.assertEqual(params["recipient"], [OWNER])
        self.assertEqual(params["message"], "Hi there")
        self.assertEqual(params["textStyle"], ["0:2:BOLD"])

    def test_groups_are_addressed_by_id(self):
        self.t.send("g.QUJD", "x")
        self.assertEqual(self.cli.last("send")["groupId"], "QUJD")
        self.assertNotIn("recipient", self.cli.last("send"))

    def test_edit_references_the_original_timestamp(self):
        sent = self.t.edit("dm", "1700000000001", "new text")
        self.assertEqual(self.cli.last("send")["editTimestamp"], 1700000000001)
        self.assertEqual(sent.message_ids, ["1700000000001"])

    def test_reaction_typing_delete_and_file(self):
        self.t.react("dm", "17", "👍", author=OWNER)
        self.assertEqual(self.cli.last("sendReaction"),
                         {"recipient": [OWNER], "emoji": "👍", "targetAuthor": OWNER, "targetTimestamp": 17})
        self.t.typing("g.QUJD")
        self.assertEqual(self.cli.last("sendTyping"), {"groupId": "QUJD"})
        self.t.typing("dm", on=False)
        self.assertTrue(self.cli.last("sendTyping")["stop"])
        self.t.delete("dm", "17")
        self.assertEqual(self.cli.last("remoteDelete")["targetTimestamp"], 17)
        path = pathlib.Path(self.tmp.name) / "a.pdf"
        path.write_bytes(b"x")
        self.t.send_file("dm", path, caption="the file")
        self.assertEqual(self.cli.last("send")["attachments"], [str(path.resolve())])

    def test_failures_are_transient_or_permanent(self):
        import requests
        self.cli.results["send"] = requests.ConnectionError("down")
        self.assertTrue(self.t.send("dm", "x").transient)
        self.cli.results["send"] = {"error": {"code": -1, "message": "Invalid group id"}}
        sent = self.t.send("dm", "x")
        self.assertFalse(sent.ok)
        self.assertFalse(sent.transient)
        self.cli.results["send"] = {"timestamp": 5, "results": [{"type": "NETWORK_FAILURE"}]}
        self.assertTrue(self.t.send("dm", "x").transient)

    def test_create_thread_makes_a_group_with_the_owner(self):
        self.cli.results["updateGroup"] = {"groupId": "TkVX", "timestamp": 9}
        self.assertEqual(self.t.create_thread("Taxes"), "g.TkVX")
        params = self.cli.last("updateGroup")
        self.assertEqual(params["name"], "Taxes")
        self.assertIn(OWNER, params["member"])

    def test_only_owner_only_groups_are_eligible(self):
        self.cli.results["listGroups"] = [
            {"id": "MINE", "name": "Work", "isMember": True,
             "members": [{"number": OWNER_NUMBER, "uuid": OWNER}, {"number": BOT, "uuid": "bot-uuid"}]},
            {"id": "SHARED", "name": "Family", "isMember": True,
             "members": [{"number": OWNER_NUMBER, "uuid": OWNER}, {"number": BOT}, {"number": "+15553333"}]},
            {"id": "NOTME", "name": "Other", "isMember": True,
             "members": [{"number": BOT}, {"number": "+15553333"}]},
            {"id": "LEFT", "name": "Gone", "isMember": False, "members": [{"uuid": OWNER}]},
        ]
        self.assertTrue(self.t.eligible("dm"))
        self.assertTrue(self.t.eligible("g.MINE"))
        self.assertFalse(self.t.eligible("g.SHARED"))
        self.assertFalse(self.t.eligible("g.NOTME"))
        self.assertFalse(self.t.eligible("g.LEFT"))
        self.assertFalse(self.t.eligible("g.UNKNOWN"))
        names = {t["conversation"]: t["eligible"] for t in self.t.list_threads()}
        self.assertEqual(names["g.MINE"], True)
        self.assertEqual(names["g.SHARED"], False)

    def test_invitations_to_owner_only_groups_are_accepted(self):
        self.cli.results["listGroups"] = [
            {"id": "OWNERS", "name": "Plans", "isMember": False,
             "members": [{"number": OWNER_NUMBER, "uuid": OWNER}], "pendingMembers": [{"number": BOT}]},
            {"id": "CROWD", "name": "Party", "isMember": False,
             "members": [{"uuid": OWNER}, {"number": "+15553333"}], "pendingMembers": [{"number": BOT}]},
            {"id": "MINE", "name": "Work", "isMember": True, "members": [{"uuid": OWNER}, {"number": BOT}]},
        ]
        self.assertEqual(self.t.maintain(), ["g.OWNERS"])
        accepted = [c["params"] for c in self.cli.calls if c["method"] == "updateGroup"]
        self.assertEqual(accepted, [{"groupId": "OWNERS"}])

    def test_read_receipts_go_to_the_sender_in_dm_and_groups(self):
        # The bridge marks owner messages read as soon as it has them; Signal
        # delivers receipts one to one, so a group topic is the same call.
        for conversation in ("dm", "g.MINE"):
            self.t.receipt(conversation, "1700000000999", OWNER)
            self.assertEqual(self.cli.last("sendReceipt"),
                             {"recipient": [OWNER], "targetTimestamp": [1700000000999], "type": "read"})
        self.assertEqual(sum(c["method"] == "sendReceipt" for c in self.cli.calls), 2)

    def test_owner_is_recognised_by_aci_or_alias(self):
        event = self.t.parse({"envelope": {"sourceUuid": OWNER, "sourceNumber": OWNER_NUMBER,
                                           "timestamp": 5, "dataMessage": {"timestamp": 5, "message": "hi"}}})
        self.assertTrue(self.t.from_owner(event))
        stranger = self.t.parse({"envelope": {"sourceNumber": "+15553333", "sourceUuid": "x",
                                              "timestamp": 5, "dataMessage": {"timestamp": 5, "message": "hi"}}})
        self.assertFalse(self.t.from_owner(stranger))

    def test_envelopes_become_events(self):
        att_dir = pathlib.Path(self.tmp.name) / "attachments"
        att_dir.mkdir()
        (att_dir / "abc123").write_bytes(b"PNG")
        (att_dir / "long1").write_text("a very long message " * 200)
        env = {"sourceUuid": OWNER, "timestamp": 100}
        msg = self.t.parse({"envelope": {**env, "dataMessage": {
            "timestamp": 100, "message": "look", "groupInfo": {"groupId": "MINE", "type": "DELIVER"},
            "quote": {"id": 42, "author": BOT, "text": "old"},
            "attachments": [{"contentType": "image/png", "filename": "p.png", "id": "abc123", "size": 3}]}}},
            cursor="ev-7")
        self.assertEqual((msg.kind, msg.conversation, msg.message_id, msg.reply_to, msg.cursor),
                         ("message", "g.MINE", "100", "42", "ev-7"))
        dest = self.t.fetch(msg.attachments[0], pathlib.Path(self.tmp.name) / "inbox")
        self.assertEqual(dest.read_bytes(), b"PNG")
        self.assertTrue(dest.name.endswith("p.png"))
        long = self.t.parse({"envelope": {**env, "dataMessage": {"timestamp": 101, "message": "a very",
            "attachments": [{"contentType": "text/x-signal-plain", "id": "long1"}]}}})
        self.assertTrue(long.text.startswith("a very long message a very"))
        self.assertEqual(long.attachments, [])
        reaction = self.t.parse({"envelope": {**env, "dataMessage": {"timestamp": 102, "reaction": {
            "emoji": "👍", "targetAuthor": BOT, "targetSentTimestamp": 99, "isRemove": False}}}})
        self.assertEqual((reaction.kind, reaction.text, reaction.reply_to), ("reaction", "👍", "99"))
        self.assertIsNone(self.t.parse({"envelope": {**env, "typingMessage": {"action": "STARTED"}}}))
        self.assertIsNone(self.t.parse({"envelope": {**env, "receiptMessage": {}}}))
        wrapped = self.t.parse({"jsonrpc": "2.0", "method": "receive", "params": {"envelope": {
            **env, "dataMessage": {"timestamp": 103, "message": "wrapped"}}}})
        self.assertEqual(wrapped.text, "wrapped")

    def test_event_stream_resumes_from_the_saved_id(self):
        self.cli.stream = [": keepalive", "id: 7", "event: receive",
                           "data: " + json.dumps({"envelope": {"sourceUuid": OWNER, "timestamp": 1,
                                                               "dataMessage": {"timestamp": 1, "message": "a"}}}),
                           "", "id: 8",
                           "data: " + json.dumps({"envelope": {"sourceUuid": OWNER, "timestamp": 2,
                                                               "dataMessage": {"timestamp": 2, "message": "b"}}}),
                           ""]
        stop = threading.Event()
        got = []
        for event in self.t.receive("6", stop):
            got.append((event.text, event.cursor))
            if len(got) == 2:
                stop.set()
                break
        self.assertEqual(got, [("a", "7"), ("b", "8")])
        self.assertEqual(self.cli.headers[0]["Last-Event-ID"], "6")


class Homeserver:
    """A stand-in for a Matrix homeserver's client-server API."""

    def __init__(self):
        self.requests: list[tuple[str, str, object]] = []
        self.sync_batches: list[dict] = []
        self.members: dict[str, list[dict]] = {}
        self.download = b""

    def request(self, method, url, json=None, params=None, data=None, headers=None, timeout=None, stream=False):
        path = url.split("example.org", 1)[1]
        self.requests.append((method, path, json if json is not None else params))
        assert headers["Authorization"] == "Bearer tok"
        if path.startswith("/_matrix/client/v3/sync"):
            return Response(200, self.sync_batches.pop(0) if self.sync_batches else {"next_batch": "end"})
        if "/send/" in path:
            return Response(200, {"event_id": f"$e{len(self.requests)}"})
        if path.endswith("/members"):
            room = path.split("/rooms/")[1].split("/")[0].replace("%21", "!").replace("%3A", ":")
            return Response(200, {"chunk": self.members.get(room, [])})
        if path == "/_matrix/client/v3/createRoom":
            return Response(200, {"room_id": "!new:example.org"})
        if path.startswith("/_matrix/client/v3/join/"):
            return Response(200, {"room_id": "x"})
        if path == "/_matrix/media/v3/upload":
            return Response(200, {"content_uri": "mxc://example.org/up1"})
        if "/media/download/" in path:
            return Response(200, content=self.download)
        return Response(200, {})

    def sent(self, kind="m.room.message"):
        return [(p, body) for m, p, body in self.requests if m == "PUT" and f"/send/{kind}/" in p]


def member(user, membership="join"):
    return {"type": "m.room.member", "state_key": user, "content": {"membership": membership}}


class MatrixTests(unittest.TestCase):
    ME, OWNER = "@herald:example.org", "@angad:example.org"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = settings({"matrix.homeserver": "https://example.org", "matrix.user_id": self.ME,
                            "matrix.owner": self.OWNER, "matrix.home_room": None})
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict("os.environ", {"HERALD_MATRIX_ACCESS_TOKEN": "tok"})
        env.start()
        self.addCleanup(env.stop)
        self.hs = Homeserver()
        self.t = mx.MatrixTransport(session=self.hs)

    def test_configured_from_settings_and_token(self):
        self.assertTrue(self.t.configured())
        self.assertTrue(self.t.is_owner(self.OWNER))
        self.assertFalse(self.t.is_owner("@someone:example.org"))

    def test_send_has_plain_body_and_html(self):
        sent = self.t.send("!r:example.org", "**bold** <b>raw</b>", reply_to="$q")
        self.assertTrue(sent.ok)
        path, body = self.hs.sent()[-1]
        self.assertIn("/rooms/%21r%3Aexample.org/send/m.room.message/", path)
        self.assertEqual(body["body"], "bold <b>raw</b>")
        self.assertEqual(body["format"], "org.matrix.custom.html")
        self.assertIn("<strong>bold</strong> &lt;b&gt;raw&lt;/b&gt;", body["formatted_body"])
        self.assertEqual(body["m.relates_to"], {"m.in_reply_to": {"event_id": "$q"}})

    def test_a_retried_send_reuses_its_transaction_id(self):
        self.t.send("!r:example.org", "x", txn="outbox-5")
        self.assertTrue(self.hs.sent()[-1][0].endswith("/outbox-5"))

    def test_edit_is_an_m_replace(self):
        sent = self.t.edit("!r:example.org", "$orig", "new")
        _, body = self.hs.sent()[-1]
        self.assertEqual(body["m.relates_to"], {"rel_type": "m.replace", "event_id": "$orig"})
        self.assertEqual(body["m.new_content"]["body"], "new")
        self.assertEqual(sent.message_ids, ["$orig"])

    def test_reaction_typing_and_file(self):
        self.t.react("!r:example.org", "$card", "👍")
        self.assertEqual(self.hs.sent("m.reaction")[-1][1]["m.relates_to"],
                         {"rel_type": "m.annotation", "event_id": "$card", "key": "👍"})
        self.t.typing("!r:example.org")
        self.assertTrue(any(m == "PUT" and "/typing/" in p and b["typing"] for m, p, b in self.hs.requests))
        path = pathlib.Path(self.tmp.name) / "photo.png"
        path.write_bytes(b"png")
        self.t.send_file("!r:example.org", path, caption="look")
        bodies = [b for _, b in self.hs.sent()]
        self.assertEqual(bodies[-2]["msgtype"], "m.image")
        self.assertEqual(bodies[-2]["url"], "mxc://example.org/up1")
        self.assertEqual(bodies[-1]["body"], "look")

    def test_rooms_with_anyone_else_are_not_topics(self):
        self.hs.members["!mine:example.org"] = [member(self.ME), member(self.OWNER, "invite")]
        self.hs.members["!shared:example.org"] = [member(self.ME), member(self.OWNER), member("@x:example.org")]
        self.hs.members["!noowner:example.org"] = [member(self.ME), member("@x:example.org")]
        self.assertTrue(self.t.eligible("!mine:example.org"))
        self.assertFalse(self.t.eligible("!shared:example.org"))
        self.assertFalse(self.t.eligible("!noowner:example.org"))

    def test_create_thread_invites_the_owner(self):
        self.assertEqual(self.t.create_thread("Taxes"), "!new:example.org")
        body = [b for m, p, b in self.hs.requests if p == "/_matrix/client/v3/createRoom"][-1]
        self.assertEqual(body["invite"], [self.OWNER])
        self.assertTrue(self.t.eligible("!new:example.org"))

    def test_home_room_is_created_once_and_remembered(self):
        room = self.t.home()
        self.assertEqual(room, "!new:example.org")
        self.assertEqual(self.t.home(), room)
        creates = [p for m, p, b in self.hs.requests if p == "/_matrix/client/v3/createRoom"]
        self.assertEqual(len(creates), 1)

    def test_first_sync_starts_from_now_then_events_follow(self):
        timeline = [
            {"type": "m.room.message", "sender": self.OWNER, "event_id": "$1", "origin_server_ts": 1000,
             "content": {"msgtype": "m.text", "body": "> <@herald:example.org> old\n\nhello",
                         "m.relates_to": {"m.in_reply_to": {"event_id": "$0"}}}},
            {"type": "m.reaction", "sender": self.OWNER, "event_id": "$2",
             "content": {"m.relates_to": {"rel_type": "m.annotation", "event_id": "$card", "key": "👎"}}},
            {"type": "m.room.message", "sender": self.ME, "event_id": "$3", "content": {"msgtype": "m.text", "body": "mine"}},
            {"type": "m.room.message", "sender": self.OWNER, "event_id": "$4",
             "content": {"msgtype": "m.file", "body": "cv.pdf", "url": "mxc://example.org/f1",
                         "info": {"mimetype": "application/pdf", "size": 3}}},
            {"type": "m.room.encrypted", "sender": self.OWNER, "event_id": "$5", "content": {}},
        ]
        self.hs.sync_batches = [
            {"next_batch": "b1", "rooms": {"join": {"!r:example.org": {"timeline": {"events": [
                {"type": "m.room.message", "sender": self.OWNER, "event_id": "$old",
                 "content": {"msgtype": "m.text", "body": "history"}}]}}}}},
            {"next_batch": "b2", "rooms": {
                "join": {"!r:example.org": {"timeline": {"events": timeline}}},
                "invite": {"!inv:example.org": {"invite_state": {"events": [
                    {"type": "m.room.member", "state_key": self.ME, "sender": self.OWNER,
                     "content": {"membership": "invite"}}]}},
                    "!spam:example.org": {"invite_state": {"events": [
                        {"type": "m.room.member", "state_key": self.ME, "sender": "@x:example.org",
                         "content": {"membership": "invite"}}]}}}}},
        ]
        stop = threading.Event()
        events = []
        for event in self.t.receive(None, stop):
            events.append(event)
            if event.kind == "cursor" and event.cursor == "b2":
                break
        kinds = [(e.kind, e.text, e.cursor) for e in events]
        self.assertEqual(kinds[0], ("cursor", "", "b1"))
        self.assertNotIn("history", [e.text for e in events])
        message = next(e for e in events if e.message_id == "$1")
        self.assertEqual((message.text, message.reply_to), ("hello", "$0"))
        reaction = next(e for e in events if e.kind == "reaction")
        self.assertEqual((reaction.text, reaction.reply_to), ("👎", "$card"))
        self.assertNotIn("mine", [e.text for e in events])
        file_event = next(e for e in events if e.message_id == "$4")
        self.assertEqual(file_event.attachments[0].ref, "mxc://example.org/f1")
        self.assertTrue(any(e.kind == "encrypted" for e in events))
        self.assertTrue(any(e.kind == "membership" and e.conversation == "!inv:example.org" for e in events))
        joins = [p for m, p, b in self.hs.requests if p.startswith("/_matrix/client/v3/join/")]
        self.assertEqual(len(joins), 1, "only the owner's invite is accepted")
        since = [b for m, p, b in self.hs.requests if p.startswith("/_matrix/client/v3/sync")][1]
        self.assertEqual(since["since"], "b1")

    def test_download_uses_the_authenticated_media_endpoint(self):
        self.hs.download = b"%PDF"
        dest = self.t.fetch(Attachment(filename="cv.pdf", ref="mxc://example.org/f1"),
                            pathlib.Path(self.tmp.name))
        self.assertEqual(dest.read_bytes(), b"%PDF")
        self.assertTrue(any("/_matrix/client/v1/media/download/example.org/f1" in p
                            for m, p, b in self.hs.requests))


if __name__ == "__main__":
    unittest.main()
