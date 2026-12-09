"""When the provider's safeguards refuse a turn ("Opus 5.5's safeguards flagged
this session"): detected narrowly, that turn alone is reverted out of the
topic's OpenCode session, the user is told in a reply to their message, the
turn is journaled as failed with reason "safeguard", and nothing is resent or
moved to another model. A second flag in a row suggests /new, and /new never
carries a reverted turn. Fake OpenCode server; no network, no model."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import config, db, handoff, opencode, think, transcripts  # noqa: E402
from herald.chat import turns  # noqa: E402
from test_chat_bridge import BridgeCase  # noqa: E402
from test_chat_status import StatusCase, until  # noqa: E402
import test_opencode  # noqa: E402
from test_opencode import SAFEGUARD_ERROR, FakeOpenCode  # noqa: E402

REAL_THINK = think.think
DM = "signal:dm"


class Detection(unittest.TestCase):
    def test_the_refusal_is_recognised_with_its_category_and_request_id(self):
        sg = think.safeguard(json.dumps({"type": "provider.unknown", "message": SAFEGUARD_ERROR}))
        self.assertEqual(sg, {"category": "cyber", "request_id": "req_011CabcDEF123456",
                              "model": "Opus 5.5"})
        self.assertEqual(think.safeguard_reason(sg), "safeguard [cyber] req_011CabcDEF123456")

    def test_the_match_is_narrow(self):
        for text in ("usage limit reached", "API Error: 529 overloaded",
                     "our safeguards are working as intended", "", None,
                     "Details: `[cyber]` without the phrase"):
            self.assertIsNone(think.safeguard(text), text)
        self.assertEqual(think.safeguard("Opus 5.5's safeguards flagged this session")["category"], None)


class Engine(unittest.TestCase):
    setUp = test_opencode.EngineTests.setUp
    run_think = test_opencode.EngineTests.run_think

    def prompts(self, sid=None):
        return [c for c in self.fake.calls
                if c[0] == "POST" and c[1].endswith("/prompt") and (sid is None or f"/{sid}/" in c[1])]

    def test_a_flagged_turn_fails_with_the_safeguard_and_is_not_retried(self):
        self.fake.script = "flagged"
        with mock.patch.object(think, "_record") as record:
            r = self.run_think("summarise this exploit write-up")
        self.assertFalse(r.ok)
        self.assertFalse(r.rate_limited)
        self.assertEqual(r.safeguard["category"], "cyber")
        self.assertEqual(r.safeguard["request_id"], "req_011CabcDEF123456")
        self.assertEqual(r.safeguard["session_id"], "ses_1")
        user = [m for m in self.fake.sessions["ses_1"]["messages"] if m["type"] == "user"]
        self.assertEqual(r.safeguard["message_id"], user[0]["id"])
        self.assertTrue(r.error.startswith("safeguard [cyber]"))
        self.assertEqual(len(self.prompts()), 1)                  # one attempt, no retry
        self.assertFalse(any("/revert/" in c[1] for c in self.fake.calls if c[0] == "POST"))
        self.assertTrue(record.call_args.kwargs["error"].startswith("safeguard [cyber] req_"))

    def test_reverting_removes_only_that_turn(self):
        first = self.run_think("what's on today?")
        self.assertTrue(first.ok)
        self.fake.script = "flagged"
        flagged = self.run_think("the flagged one", resume=first.session_id)
        sid = first.session_id
        before = [m["id"] for m in self.fake.sessions[sid]["messages"]]
        self.assertTrue(think.revert_turn(sid, flagged.safeguard["message_id"]))
        after = self.fake.sessions[sid]["messages"]
        self.assertEqual([m["id"] for m in after], before[:before.index(flagged.safeguard["message_id"])])
        self.assertEqual([m.get("text") for m in after if m["type"] == "user"][-1:],
                         [next(c[2]["text"] for c in self.prompts())])     # the first turn stays
        stage, commit = [c for c in self.fake.calls if c[0] == "POST" and "/revert/" in c[1]]
        self.assertEqual(stage[1:], (f"/api/session/{sid}/revert/stage",
                                     {"messageID": flagged.safeguard["message_id"], "files": False}))
        self.assertTrue(commit[1].endswith("/revert/commit"))

    def test_a_refused_revert_is_reported_not_raised(self):
        self.assertFalse(think.revert_turn("ses_missing", "msg_x"))
        self.assertFalse(think.revert_turn(None, "msg_x"))
        self.assertFalse(think.revert_turn("ses_1", None))


class Bridge(StatusCase):
    """The bridge's handling, with think mocked: what it says and records."""
    slots = 3

    def setUp(self):
        super().setUp()
        self.reverts = []
        p = mock.patch.object(self.b.think, "revert_turn",
                              side_effect=lambda s, m: self.reverts.append((s, m)) or True)
        p.start()
        self.addCleanup(p.stop)

    def flag(self):
        self.result_kw = {"ok": False, "error": "safeguard [cyber] req_1: refused",
                          "safeguard": {"category": "cyber", "request_id": "req_1", "model": "Opus 5.5",
                                        "message_id": f"msg_{len(self.calls) + 1}",
                                        "session_id": "sess-main"}}

    def test_it_is_reverted_reported_under_the_message_and_journaled_failed(self):
        self.flag()
        ev = self.say("how would someone break into this router?")
        self.assertEqual(self.reverts, [("sess-main", "msg_1")])
        note = self.reply_of(ev)
        self.assertEqual(len(note), 1)
        self.assertIn("Opus 5.5's safeguards flagged this message (category: cyber)", note[0])
        self.assertIn("removed it from this conversation", note[0])
        for hint in ("rephrase", "/models", "/new"):
            self.assertIn(hint, note[0])
        self.assertNotIn("second message in a row", note[0])
        self.assertEqual(self.shown(ev), [])                       # reaction done
        with db.session() as con:
            row = con.execute("SELECT status, error FROM chat_turns WHERE topic=? ORDER BY created_at DESC",
                              (DM,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertTrue(row["error"].startswith("safeguard [cyber]"))
        self.assertEqual(turns.unfinished(), [])                   # never resumed after a restart
        ts = self.state["threads"][DM]
        self.assertEqual(ts["session_id"], "sess-main")            # the same, reverted, session
        self.assertEqual(ts["safeguard_reverted"], ["msg_1"])

    def test_nothing_is_resent_and_no_other_model_is_tried(self):
        self.flag()
        self.say("flagged words")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].get("model"), None)

    def test_a_second_flag_in_a_row_points_at_the_earlier_conversation(self):
        self.flag()
        self.say("first")
        self.flag()
        ev = self.say("second")
        self.assertIn("second message in a row", self.reply_of(ev)[0])
        self.result_kw = {}
        self.say("fine now")
        self.flag()
        ev = self.say("third, after an answer")
        self.assertNotIn("second message in a row", self.reply_of(ev)[0])

    def test_a_failed_revert_says_so(self):
        self.b.think.revert_turn.side_effect = lambda s, m: False
        self.flag()
        ev = self.say("x")
        self.assertIn("could not remove it", self.reply_of(ev)[0])
        self.assertEqual(self.state["threads"][DM]["safeguard_reverted"], ["msg_1"])

    def test_a_flagged_first_turn_of_a_fresh_session_starts_fresh_next_time(self):
        self.state["threads"][DM] = {"engine": "opencode", "session_id": None, "turns": 0,
                                     "last_ts": time.time()}
        self.result_kw = {"ok": False, "error": "safeguard", "session_id": "sess-new",
                          "safeguard": {"category": "cyber", "message_id": "msg_1",
                                        "session_id": "sess-new"}}
        self.say("x")
        self.assertIsNone(self.state["threads"][DM]["session_id"])
        self.assertNotIn("request", self.state["threads"][DM].get("work") or {})


class EndToEnd(BridgeCase):
    """The bridge with the real engine against the fake OpenCode server."""

    def setUp(self):
        super().setUp()
        self.fake = FakeOpenCode()
        self.addCleanup(self.fake.close)
        self.fake.script = "flag-word"
        env = {"HERALD_OPENCODE_URL": self.fake.url, "OPENCODE_SERVER_PASSWORD": "pw",
               "HERALD_MCP_TOKEN": "tok", "HERALD_MCP_PRIVATE_TOKEN": "ptok",
               "HERALD_MCP_URL": "http://herald:8790/mcp", "HERALD_OPENCODE_LOCATION": "/srv/herald"}
        real_get = config.get

        def get(path, default=None):
            return {"engines.enabled": ["opencode"], "engines.default_engine": "opencode",
                    "prose.mode": "off"}.get(path, real_get(path, default))
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(config, "get", side_effect=get),
                  mock.patch.object(self.b.think, "think", REAL_THINK),
                  mock.patch.object(think, "_load_prose_hook", return_value=_Pass())):
            p.start()
            self.addCleanup(p.stop)
        opencode._registered.clear()

    def users(self, sid):
        return [m["text"] for m in self.fake.sessions[sid]["messages"] if m["type"] == "user"]

    def prompted(self, word):
        return sum(word in c[2]["text"] for c in self.fake.calls
                   if c[0] == "POST" and c[1].endswith("/prompt"))

    def test_flag_revert_continue_and_new_carries_nothing_reverted(self):
        self.say("what's on today?")
        sid = self.state["threads"][DM]["session_id"]
        self.assertEqual(len(self.users(sid)), 1)
        ev = self.say("FLAGME please")
        self.assertIn("safeguards flagged", self.texts()[-1])
        self.assertEqual(self.signal.reply_to[self.signal.sent[-1][2]], ev.message_id)
        self.assertEqual(len(self.users(sid)), 1)                 # reverted: as before the message
        self.assertFalse(any("FLAGME" in u for u in self.users(sid)))
        with db.session() as con:
            run = con.execute("SELECT error FROM runs WHERE session_id=? ORDER BY id DESC", (sid,)).fetchone()
        self.assertTrue(run["error"].startswith("safeguard [cyber] req_011CabcDEF123456"))
        self.say("and tomorrow?")
        self.assertEqual(self.texts()[-1], "All done.")
        self.assertEqual(self.state["threads"][DM]["session_id"], sid)
        self.assertEqual(self.prompted("FLAGME"), 1)                # never resent
        # /new: the carried last turns hold nothing from the reverted turn
        self.say("/new")
        with db.session() as con:
            carried = handoff.brief(con, sid, time.time(), None, after_new=True,
                                    exclude=self.state["threads"][DM]["safeguard_reverted"])
        self.assertIn("what's on today?", carried)
        self.assertIn("and tomorrow?", carried)
        self.assertNotIn("FLAGME", carried)
        self.assertNotIn("ended in an error", carried)

    def test_two_flags_in_a_row_suggest_new(self):
        self.say("hello")
        self.say("FLAGME one")
        self.say("FLAGME two")
        self.assertIn("second message in a row", self.texts()[-1])
        self.assertIn("/new", self.texts()[-1])


class Carry(unittest.TestCase):
    """The backstop: a turn that could not be reverted is still never carried."""

    def test_excluded_turns_and_their_replies_are_left_out(self):
        rows = [{"id": "m5", "type": "assistant", "content": [{"type": "text", "text": "ok later"}]},
                {"id": "m4", "type": "user", "text": "later question"},
                {"id": "m3", "type": "idle", "error": {"message": SAFEGUARD_ERROR}},
                {"id": "m2", "type": "user", "text": "FLAGME"},
                {"id": "m1", "type": "assistant", "content": [{"type": "text", "text": "hi there"}]},
                {"id": "m0", "type": "user", "text": "hello"}]
        with mock.patch.object(opencode.Client, "messages", return_value=rows):
            said = transcripts.opencode_turns("ses_x", exclude=["m2"])
        self.assertEqual([(t["user"], t["reply"]) for t in said],
                         [("hello", "hi there"), ("later question", "ok later")])


class _Pass:
    @staticmethod
    def decide(_):
        return True, ""


if __name__ == "__main__":
    unittest.main()
