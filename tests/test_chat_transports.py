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
from herald.chat import signal as sg  # noqa: E402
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

    def test_event_stream_is_utf8_without_a_charset(self):
        # The real daemon says only "text/event-stream". requests then defaults
        # to ISO-8859-1, which turned a 👍 reaction into mojibake, so approval
        # taps never matched. Feed a real requests.Response with raw bytes.
        import io
        import requests
        reaction = {"envelope": {"sourceUuid": OWNER, "timestamp": 3, "dataMessage": {
            "timestamp": 3, "reaction": {"emoji": "👍", "targetAuthorUuid": BOT,
                                         "targetSentTimestamp": 2, "isRemove": False}}}}
        message = {"envelope": {"sourceUuid": OWNER, "timestamp": 4, "dataMessage": {
            "timestamp": 4, "message": "I’d like that, café ☕"}}}
        body = ("id: 1\ndata: " + json.dumps(reaction, ensure_ascii=False) + "\n\n"
                "id: 2\ndata: " + json.dumps(message, ensure_ascii=False) + "\n\n").encode("utf-8")
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/event-stream"
        response.raw = io.BytesIO(body)
        self.cli.get = lambda url, headers=None, stream=False, timeout=None: response

        stop = threading.Event()
        got = []
        for event in self.t.receive(None, stop):
            got.append(event)
            if len(got) == 2:
                stop.set()
                break
        self.assertEqual((got[0].kind, got[0].text), ("reaction", "👍"))
        self.assertEqual(got[1].text, "I’d like that, café ☕")


# Matrix is end-to-end encrypted and tested with real matrix-nio clients
# against a fake homeserver: tests/test_matrix_e2ee.py.


if __name__ == "__main__":
    unittest.main()
