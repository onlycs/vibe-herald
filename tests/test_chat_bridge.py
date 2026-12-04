"""bin/herald-chat against in-memory transports: who can drive it, how
replies, approvals, questions, pickers, topics, steering, /stop, reply-to
resume and turn recovery behave. No network and no model."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import pathlib
import re
import sys
import time
import unittest
from contextlib import nullcontext
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import approvals, db, notify, questions, think  # noqa: E402
from herald.chat import cards, outbox, sessions, turns  # noqa: E402
from herald.chat.base import Attachment, Event  # noqa: E402
from chatfake import FakeTransport, install, uninstall  # noqa: E402

OWNER = "+15550002"
MXOWNER = "@me:example.org"


def load_bridge():
    loader = importlib.machinery.SourceFileLoader("herald_chat_bridge", str(ROOT / "bin" / "herald-chat"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class BridgeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.b = load_bridge()

    def setUp(self):
        self.signal = FakeTransport("signal", owner=OWNER)
        self.matrix = FakeTransport("matrix", owner=MXOWNER, home="!home:example.org")
        install(self.signal, self.matrix)
        self.addCleanup(uninstall)
        self.state = {"threads": {}, "cursors": {}}
        self.calls: list[dict] = []
        self.reply = "Done."
        self.result_kw: dict = {}
        for target, attr, value in (
                (self.b, "delta_for", lambda ts: ""),
                (self.b, "orientation_for", lambda ts, fresh: None),
                (self.b.activity, "Turn", lambda *a: nullcontext()),
                (self.b.think, "think", self.fake_think),
                (self.b.think, "resolve_engine", lambda e: e or "opencode"),
                (self.b.config, "default_engine", lambda: "opencode"),
                (self.b, "_maybe_restart", lambda: None)):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.b._private.clear()
        self.b._running_turns.clear()
        self.b._recovered_ids.clear()
        self.n = 0

    def fake_think(self, prompt, **kw):
        self.calls.append(dict(kw, prompt=prompt))
        kw["on_progress"](think.Progress("session", kw.get("resume") or "sess-new"))
        values = dict(ok=True, text=self.reply, engine=kw.get("engine"),
                      session_id=kw.get("resume") or "sess-new")
        values.update(self.result_kw)
        return think.Result(**values)

    def event(self, text="", *, conversation="dm", sender=OWNER, transport="signal",
              kind="message", reply_to=None, attachments=None, mid=None):
        self.n += 1
        return Event(transport=transport, conversation=conversation, kind=kind, sender=sender,
                     text=text, message_id=mid or f"{time.time_ns()}{self.n}", ts=time.time(),
                     reply_to=reply_to, attachments=attachments or [])

    def say(self, *args, **kw) -> Event:
        event = self.event(*args, **kw)
        worker = self.b.accept(event, self.state)
        if worker:
            worker.join(10)
        return event

    def texts(self, transport=None):
        return (transport or self.signal).texts()


class Authorisation(BridgeCase):
    def test_only_the_owner_drives_it(self):
        self.say("what's on today?", sender="+15559999")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.signal.sent, [])
        self.say("what's on today?")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("what's on today?", self.calls[0]["prompt"])
        self.assertIn("Signal", self.calls[0]["prompt"])
        self.assertEqual(self.texts()[-1], "Done.")
        self.assertEqual(self.calls[0]["cancel_key"], "signal:dm")
        self.assertNotIn("codex_transport", self.calls[0])

    def test_a_conversation_someone_else_is_in_is_ignored(self):
        self.signal.foreign.add("g.family")
        self.say("hello", conversation="g.family")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.signal.sent, [])

    def test_matrix_runs_beside_signal(self):
        self.say("hi from matrix", transport="matrix", conversation="!room:example.org", sender=MXOWNER)
        self.assertEqual(self.matrix.texts(), ["Done."])
        self.say("intruder", transport="matrix", conversation="!room:example.org", sender="@x:example.org")
        self.assertEqual(len(self.calls), 1)

    def test_strangers_cannot_answer_cards(self):
        notify.ask(7, "Send the mail?", topic="signal:dm")
        code = re.search(r"yes (A\d+)", self.texts()[-1]).group(1)
        with mock.patch.object(approvals, "decide") as decide:
            self.say(f"yes {code}", sender="+15559999")
        decide.assert_not_called()


class Replies(BridgeCase):
    def test_a_long_reply_is_split_at_the_transport_limit(self):
        self.signal.limit = 120
        self.reply = "\n\n".join(f"Paragraph {i}: " + "words " * 12 for i in range(4))
        self.say("explain")
        pieces = self.texts()
        self.assertGreaterEqual(len(pieces), 4)
        self.assertTrue(all(len(p) <= 120 for p in pieces))

    def test_a_reply_waits_in_the_outbox_through_an_outage(self):
        self.signal.fail = 1
        self.say("hello")
        self.assertEqual(self.texts(), [])
        pending = outbox.pending("signal:dm")
        self.assertEqual(len(pending), 1)
        with db.session() as con:
            con.execute("UPDATE chat_outbox SET next_attempt=0")
        outbox.retry()
        self.assertEqual(self.texts(), ["Done."])
        self.assertEqual(len(self.calls), 1, "delivery never runs the model again")

    def test_attachments_are_archived_and_named_in_the_turn(self):
        self.say("what is this?", attachments=[Attachment(filename="syllabus.pdf", content_type="application/pdf")])
        self.assertIn("syllabus.pdf", self.calls[0]["prompt"])
        self.assertIn("What the user said with it: what is this?", self.calls[0]["prompt"])

    def test_audio_gets_the_dictation_advice(self):
        self.say("", attachments=[Attachment(filename="v.aac", content_type="audio/aac")])
        self.assertEqual(self.calls, [])
        self.assertIn("dictation", self.texts()[-1])


class Commands(BridgeCase):
    def test_help_unknown_and_new(self):
        self.say("/help")
        self.assertIn("/new", self.texts()[-1])
        self.say("/nwe")
        self.assertIn("isn't a command", self.texts()[-1])
        self.say("/home/me/file.txt is broken")
        self.assertEqual(len(self.calls), 1, "a path is not a command")
        self.say("/new")
        self.assertIsNone(self.state["threads"]["signal:dm"]["session_id"])
        self.assertEqual(len(self.calls), 1)

    def test_stop_interrupts_the_running_turn(self):
        with mock.patch.object(self.b.think, "cancel", return_value=True) as cancel:
            self.say("/stop")
        cancel.assert_called_once_with("signal:dm")
        self.assertIn("Stopped", self.texts()[-1])
        with mock.patch.object(self.b.think, "cancel", return_value=False):
            self.say("/stop")
        self.assertIn("Nothing running", self.texts()[-1])

    def test_a_message_during_a_turn_steers_it(self):
        with mock.patch.object(self.b.think, "steer", return_value=True) as steer:
            self.say("also check the PDF")
        self.assertEqual(self.calls, [])
        self.assertEqual(steer.call_args.args[0], "signal:dm")
        self.assertIn("also check the PDF", steer.call_args.args[1])
        self.assertIn("folding this in", self.texts()[-1])

    def test_topic_creates_a_conversation_with_its_own_session(self):
        self.say("/topic Taxes")
        self.assertEqual(self.signal.created, ["g.new1"])
        self.assertIn("signal:g.new1", self.state["threads"])
        self.assertIn("This is Taxes", self.signal.texts("g.new1")[0])
        self.say("what do I owe?", conversation="g.new1")
        self.assertEqual(self.calls[-1]["cancel_key"], "signal:g.new1")

    def test_engine_lists_enabled_engines(self):
        with mock.patch.object(self.b.config, "enabled_engines", return_value=("opencode",)):
            self.say("/engine")
        self.assertIn("Only", self.texts()[-1])
        with mock.patch.object(self.b.config, "enabled_engines", return_value=("opencode", "claude")):
            self.say("/engine")
            self.assertIn("opencode, claude", self.texts()[-1])
            self.say("/engine claude")
        self.assertEqual(self.state["threads"]["signal:dm"]["engine"], "claude")

    def test_codex_alone_gets_the_app_server_transport(self):
        self.state["threads"]["signal:dm"] = {"engine": "codex", "session_id": None, "turns": 0, "last_ts": 0}
        self.say("hi")
        self.assertEqual(self.calls[0]["codex_transport"], "app-server")


class Pickers(BridgeCase):
    ROWS = [{"engine": "opencode", "model": "claude-agent/opus", "name": "Opus", "efforts": ["low", "high"]},
            {"engine": "opencode", "model": "claude-agent/sonnet", "name": "Sonnet", "efforts": ["low", "max"]}]

    def test_models_is_a_numbered_card_answered_by_number(self):
        with mock.patch.object(self.b.think, "available_models", return_value=self.ROWS), \
                mock.patch.object(self.b.config, "enabled_engines", return_value=("opencode",)):
            self.say("/models")
            card_text = self.texts()[-1]
            self.assertIn("1. opencode/Opus", card_text)
            self.assertIn("2. opencode/Sonnet", card_text)
            self.say("2")
            ts = self.state["threads"]["signal:dm"]
            self.assertEqual((ts["engine"], ts["model"]), ("opencode", "claude-agent/sonnet"))
            self.assertIn("Choose a thinking level", self.texts()[-1])
            self.say("3")
            self.assertEqual(ts["effort"], "max")
            self.say("1")   # the picker is used up: an ordinary message now
        self.assertEqual(len(self.calls), 1)

    def test_a_number_out_of_range_is_conversation(self):
        with mock.patch.object(self.b.think, "available_models", return_value=self.ROWS), \
                mock.patch.object(self.b.config, "enabled_engines", return_value=("opencode",)):
            self.say("/models")
            self.say("12")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("12", self.calls[0]["prompt"])


class Approvals(BridgeCase):
    def ask(self, approval_id=None):
        approval_id = approval_id or approvals.request(actor="t", kind="drill", summary="Do it")
        self.assertTrue(notify.ask(approval_id, "Run the drill?", topic="signal:dm"))
        conversation, text, mid = self.signal.last()
        code = re.search(r"yes (A\d+)", text).group(1)
        return approval_id, code, mid

    def test_yes_with_the_code_approves_once(self):
        approval_id, code, mid = self.ask()
        self.say(f"yes {code}")
        self.assertEqual(approvals.get(approval_id)["state"], approvals.APPROVED)
        self.assertTrue(any("approved" in t for _, _, t in self.signal.edits))
        self.say(f"no {code}")
        self.assertEqual(approvals.get(approval_id)["state"], approvals.APPROVED)
        self.assertRegex(self.texts()[-1], "already answered|no longer open")
        self.assertEqual(self.calls, [], "answering a card never starts a turn")

    def test_a_thumbs_down_reaction_denies(self):
        approval_id, code, mid = self.ask()
        self.say("👎", kind="reaction", reply_to=mid)
        self.assertEqual(approvals.get(approval_id)["state"], approvals.DENIED)

    def test_quoting_the_card_with_yes_approves(self):
        approval_id, code, mid = self.ask()
        self.say("yes", reply_to=mid)
        self.assertEqual(approvals.get(approval_id)["state"], approvals.APPROVED)

    def test_a_bare_yes_is_conversation_not_consent(self):
        approval_id, code, mid = self.ask()
        self.say("yes")
        self.assertEqual(approvals.get(approval_id)["state"], approvals.PENDING)
        self.assertEqual(len(self.calls), 1)

    def test_a_code_from_another_conversation_is_refused(self):
        approval_id, code, mid = self.ask()
        self.say(f"yes {code}", conversation="g.other")
        self.assertEqual(approvals.get(approval_id)["state"], approvals.PENDING)
        self.assertIn("another conversation", self.signal.texts("g.other")[-1])


class Questions(BridgeCase):
    def test_an_option_by_code_is_recorded_for_the_asker(self):
        row = questions.request("Which format?", options=["CSV", "JSON"], topic="signal:dm")
        code = re.search(r"(Q\d+) <number>", self.texts()[-1]).group(1)
        self.say(f"{code} 2")
        self.assertEqual(questions.get(row["id"])["answer"], "JSON")
        self.assertIn("Answer recorded: JSON", self.texts()[-1])
        self.assertEqual(self.calls, [], "the asker was not this topic's turn, so nothing wakes")

    def test_a_quoted_reply_answers_in_the_owners_words(self):
        row = questions.request("What should the page be called?", topic="signal:dm")
        mid = self.signal.last()[2]
        self.say("Field notes", reply_to=mid)
        self.assertEqual(questions.get(row["id"])["answer"], "Field notes")

    def test_consent_needs_an_answer_bound_to_the_card(self):
        row = questions.request("Deploy the site?", approval=True, topic="signal:dm")
        mid = self.signal.last()[2]
        self.say("sure, go on", reply_to=mid)
        self.assertEqual(questions.get(row["id"])["state"], "pending")
        self.say("👍", kind="reaction", reply_to=mid)
        result = questions.result(row["id"])
        self.assertTrue(result["approved"])

    def test_a_question_from_this_topics_turn_wakes_it(self):
        with mock.patch.dict("os.environ", {"HERALD_TELEGRAM_TOPIC": "signal:dm"}):
            row = questions.request("CSV or JSON?", options=["CSV", "JSON"])
        self.assertTrue(row["wake"])
        mid = self.signal.last()[2]
        self.say("1", reply_to=mid)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("My answer: CSV", self.calls[0]["prompt"])


class Continuity(BridgeCase):
    def test_replying_to_an_old_message_resumes_its_session(self):
        with db.session() as con:
            sessions.save(con, "sess-old", "signal:dm", engine="opencode", model="m", turns=4, orientation=None)
            sessions.record(con, "signal:dm", ["old-1"], "sess-old")
        self.state["threads"]["signal:dm"] = {"session_id": "sess-now", "turns": 2, "last_ts": time.time(),
                                              "engine": "opencode"}
        self.say("and what about this?", reply_to="old-1")
        self.assertEqual(self.calls[0]["resume"], "sess-old")
        self.assertIn("Back in the conversation", self.texts()[0])
        self.say("next")
        self.assertEqual(self.calls[1]["resume"], "sess-old")

    def test_every_message_of_a_turn_is_filed_under_its_session(self):
        event = self.say("hello")
        reply_id = self.signal.sent[-1][2]
        with db.session() as con:
            self.assertEqual(sessions.lookup(con, "signal:dm", event.message_id)["session_id"], "sess-new")
            self.assertEqual(sessions.lookup(con, "signal:dm", reply_id)["session_id"], "sess-new")

    def test_an_interrupted_turn_resumes_its_session_after_a_restart(self):
        event = self.event("write the report")
        update = self.b.make_update(event)
        root = turns.begin(update, "signal:dm", {"engine": "opencode", "turns": 0})
        turns.session(root, "sess-crashed", {"engine": "opencode", "turns": 0}, [event.message_id])
        for worker in self.b._recover_turns(self.state):
            worker.join(10)
        self.assertEqual(self.calls[0]["resume"], "sess-crashed")
        self.assertIn("interrupted", self.calls[0]["prompt"])
        self.assertIn("write the report", self.calls[0]["prompt"])
        self.assertEqual(turns.get(root)["status"], "done")

    def test_a_finished_answer_is_delivered_without_the_model(self):
        event = self.event("summarise")
        update = self.b.make_update(event)
        root = turns.begin(update, "signal:dm", {"engine": "opencode", "turns": 0})
        turns.answer(root, {"ok": True, "text": "The summary.", "session_id": "s9"}, {"engine": "opencode"})
        for worker in self.b._recover_turns(self.state):
            worker.join(10)
        self.assertEqual(self.calls, [])
        self.assertIn("The summary.", self.texts())
        self.assertEqual(turns.get(root)["status"], "done")

    def test_a_replayed_event_runs_once(self):
        event = self.event("once")
        self.b.accept(event, self.state).join(10)
        self.assertIsNone(self.b.accept(event, self.state))
        self.assertEqual(len(self.calls), 1)

    def test_cursor_events_are_saved_in_state(self):
        self.b.accept(Event(transport="matrix", conversation="", kind="cursor", cursor="b7"), self.state)
        self.assertEqual(self.state["cursors"]["matrix"], "b7")


class Progress(BridgeCase):
    def test_progress_message_is_edited_and_capped(self):
        self.signal.max_edits = 3
        with mock.patch.object(self.b.config, "get", side_effect=lambda k, d=None: "transcript"
                               if k == "chat.narration" else d):
            w = self.b.Working("signal:dm")
            for i in range(6):
                w.on_progress(think.Progress("tool", f"Read file{i}.py"))
                w._publish()
            w.settle("the answer")
        progress = [t for _, t, _ in self.signal.sent]
        self.assertEqual(len(progress), 1)
        self.assertIn("working", progress[0])
        self.assertLessEqual(len(self.signal.edits), 3)
        self.assertIn("done", self.signal.edits[-1][2])

    def test_narration_goes_out_as_messages(self):
        w = self.b.Working("signal:dm", narration="messages")
        w.on_progress(think.Progress("text", "Let me look at the calendar."))
        w.on_progress(think.Progress("tool", "Bash: herald db"))
        self.assertEqual(self.texts(), ["Let me look at the calendar."])
        w.settle("Final answer.")


class Limits(BridgeCase):
    def test_a_usage_limit_offers_a_choice_and_stop_closes_it(self):
        self.result_kw = {"ok": False, "rate_limited": True, "error": "You've hit your limit", "text": ""}
        keyboard = [[{"text": "Continue when limit resets", "callback_data": "limit:0123456789abcdef:wait"}],
                    [{"text": "Stop", "callback_data": "limit:0123456789abcdef:stop"}]]

        def make(con, ts, progress="", request="", **kw):
            record = {"token": "0123456789abcdef", "engine": ts.get("engine"), "session_id": ts.get("session_id"),
                      "last_ts": ts.get("last_ts"), "model": ts.get("model"), "effort": ts.get("effort")}
            return record, "Usage limit reached.", keyboard
        with mock.patch.object(self.b.limitchoice, "make", side_effect=make):
            self.say("big job")
        card_text = self.texts()[-1]
        self.assertIn("2. Stop", card_text)
        ts = self.state["threads"]["signal:dm"]
        self.assertIn(self.b.limitchoice.KEY, ts)
        self.say("2")
        self.assertNotIn(self.b.limitchoice.KEY, ts)
        self.assertTrue(any("Stopped" in t for _, _, t in self.signal.edits))


if __name__ == "__main__":
    unittest.main()
