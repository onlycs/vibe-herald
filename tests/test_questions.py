"""`herald ask`: durable questions and consent, as chat cards. The bridge
side (answers by code, quote and reaction) is in test_chat_bridge.py."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import approvals, config, db, private, questions  # noqa: E402
from chatfake import FakeTransport, install, uninstall  # noqa: E402

OWNER = "+15550002"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


class Questions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(config, "DB_PATH", pathlib.Path(tmp.name) / "facts.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.signal = FakeTransport("signal", owner=OWNER)
        install(self.signal)
        self.addCleanup(uninstall)
        env = mock.patch.dict("os.environ", {"HERALD_TELEGRAM_TOPIC": "signal:g.work"})
        env.start()
        self.addCleanup(env.stop)

    def ask(self, **kwargs):
        return questions.request("Which format?", options=["CSV", "JSON"], **kwargs)

    def tap(self, row, choice=0, *, sender=OWNER, topic=None, message_id=None):
        return questions.answer(row["id"], "", sender=sender, topic=topic or row["chat_id"],
                                message_id=message_id or row["message_id"], choice=choice)

    def test_asked_in_the_asking_topic_with_the_options_listed(self):
        row = self.ask()
        conversation, text, mid = self.signal.last()
        self.assertEqual((row["chat_id"], conversation, str(row["message_id"])), ("signal:g.work", "g.work", mid))
        self.assertIn("1. CSV", text)
        self.assertIn("2. JSON", text)
        self.assertTrue(row["wake"])

    def test_outside_a_chat_turn_it_goes_home_and_wakes_nothing(self):
        with mock.patch.dict("os.environ", {"HERALD_TELEGRAM_TOPIC": ""}):
            row = self.ask()
        self.assertEqual(row["chat_id"], "signal:dm")
        self.assertFalse(row["wake"])

    def test_another_topic_is_recorded_but_not_woken(self):
        row = self.ask(topic="signal:dm")
        self.assertFalse(row["wake"])
        self.assertTrue(questions.asked_from("signal:dm", "signal:dm"))
        self.assertFalse(questions.asked_from(None, "signal:dm"))

    def test_answer_persists_and_cannot_be_changed(self):
        row = self.ask()
        self.assertEqual(self.tap(row, 1)["answer"], "JSON")
        self.assertIsNone(self.tap(row, 0))
        self.assertEqual(questions.get(row["id"])["answer"], "JSON")

    def test_owner_topic_and_card_are_bound(self):
        row = self.ask()
        self.assertIsNone(self.tap(row, sender="+15559999"))
        self.assertIsNone(self.tap(row, topic="signal:dm"))
        self.assertIsNone(self.tap(row, message_id="123"))
        self.assertIsNone(self.tap(row, 5))
        self.assertEqual(self.tap(row)["answer"], "CSV")

    def test_a_quoted_reply_answers_only_the_question_quoted(self):
        first, second = self.ask(), questions.request("Title?")
        answered = questions.reply("signal:g.work", second["message_id"], "Overview", sender=OWNER)
        self.assertEqual(answered["id"], second["id"])
        self.assertEqual(questions.get(first["id"])["state"], "pending")
        self.assertIsNone(questions.reply("signal:g.work", "999", "x", sender=OWNER))

    def test_consent_needs_the_approve_choice_and_makes_one_receipt(self):
        row = questions.request("Post this exact reply to the specified issue.", approval=True)
        self.assertIn("yes Q", self.signal.last()[1])
        self.assertIsNone(questions.answer(row["id"], "yes", sender=OWNER, topic=row["chat_id"],
                                           message_id=row["message_id"]))
        answered = self.tap(row)
        self.assertTrue(answered["approved"])
        self.assertEqual(approvals.get(row["approval_id"])["state"], "done")
        self.assertIsNone(self.tap(row))
        actions = db.query("SELECT * FROM actions")
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["kind"], "consent")

    def test_decline_grants_nothing(self):
        row = questions.request("Proceed?", approval=True)
        self.assertFalse(self.tap(row, 1)["approved"])
        self.assertEqual(approvals.get(row["approval_id"])["state"], "denied")
        self.assertFalse(db.query("SELECT * FROM actions"))

    def test_expired_question_and_approval_cannot_be_answered(self):
        row = questions.request("Proceed?", approval=True)
        with db.session() as con:
            con.execute("UPDATE questions SET expires_at=0 WHERE id=?", (row["id"],))
        self.assertIsNone(self.tap(row))
        self.assertEqual(questions.get(row["id"])["state"], "expired")
        self.assertEqual(approvals.get(row["approval_id"])["state"], "expired")

    def test_failed_delivery_expires_both_records(self):
        self.signal.fail = 1
        with self.assertRaises(RuntimeError):
            questions.request("Proceed?", approval=True)
        self.assertEqual(db.query("SELECT state FROM questions")[0]["state"], "expired")
        self.assertEqual(db.query("SELECT state FROM approvals")[0]["state"], "expired")

    def test_oversized_and_invalid_questions_are_not_sent(self):
        for kwargs in ({"question": "x" * 2500}, {"question": ""},
                       {"question": "Q?", "options": ["same", "same"]},
                       {"question": "Q?", "approval": True, "options": ["Yes"]}):
            with self.assertRaises(ValueError):
                questions.request(**kwargs)
        self.assertEqual(self.signal.sent, [])

    def test_private_sessions_cannot_ask(self):
        with mock.patch.dict("os.environ", {private.ENV: "1"}):
            with self.assertRaises(private.Refused):
                self.ask()
        self.assertEqual(self.signal.sent, [])

    def test_blocking_wait_returns_answer_and_disables_async_resume(self):
        row = self.ask(wake=False)
        with mock.patch.object(questions.time, "sleep", side_effect=lambda _: self.tap(row, 1)):
            answered = questions.wait(row["id"])
        self.assertEqual(answered["answer"], "JSON")
        self.assertFalse(answered["wake"])

    def test_cli_exposes_both_modes_and_a_topic(self):
        cli = load("questions_cli_test", ROOT / "bin/herald")
        with mock.patch.object(sys, "argv", ["herald", "ask", "Q?", "--topic", "signal:dm", "--wait"]), \
                mock.patch.object(cli, "cmd_ask", return_value=0) as run:
            cli.main()
        args = run.call_args.args[0]
        self.assertEqual((args.topic, args.wait), ("signal:dm", True))


if __name__ == "__main__":
    unittest.main()
