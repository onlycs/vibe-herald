"""Signal's disappearing messages map onto /private.

Parsing: signal-cli's expiresInSeconds and isExpirationUpdate reach the Event
(a timer change used to be dropped). The state machine: in a DM, a timer
turned on starts a private session (via timer), the timer back at 0 ends it,
and a /private the owner asked for is never ended by the timer. Decided at
ingress: no timed message reaches chat_log, the turn journal or the ledger,
including the one that switches the timer on, and after a restart.
"""

from __future__ import annotations

import pathlib
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

from herald import db  # noqa: E402
from herald.chat import signal as sg  # noqa: E402
from herald.chat.base import Event  # noqa: E402
from test_chat_bridge import OWNER, BridgeCase  # noqa: E402

WEEK = 7 * 24 * 3600


class Parsing(unittest.TestCase):
    def setUp(self):
        self.t = sg.SignalTransport(session=mock.Mock())
        self.env = {"sourceUuid": OWNER, "sourceNumber": "+15550002", "timestamp": 100}

    def parse(self, data):
        return self.t.parse({"envelope": {**self.env, "dataMessage": {"timestamp": 100, **data}}})

    def test_a_timer_change_is_an_event_not_dropped(self):
        on = self.parse({"expiresInSeconds": WEEK, "isExpirationUpdate": True})
        self.assertEqual((on.kind, on.expires_in, on.conversation, on.text), ("timer", WEEK, "dm", ""))
        self.assertTrue(on.timed)
        off = self.parse({"expiresInSeconds": 0, "isExpirationUpdate": True})
        self.assertEqual((off.kind, off.expires_in, off.timed), ("timer", 0, False))

    def test_messages_carry_their_timer(self):
        timed = self.parse({"message": "hi", "expiresInSeconds": 3600})
        self.assertEqual((timed.kind, timed.expires_in, timed.timed), ("message", 3600, True))
        plain = self.parse({"message": "hi", "expiresInSeconds": 0})
        self.assertEqual((plain.expires_in, plain.timed), (0, False))
        unsaid = self.parse({"message": "hi"})
        self.assertIsNone(unsaid.expires_in)
        self.assertFalse(unsaid.timed)

    def test_the_timer_survives_the_journal_round_trip(self):
        e = self.parse({"message": "hi", "expiresInSeconds": 60})
        self.assertEqual(Event.from_dict(e.to_dict()).expires_in, 60)
        self.assertIsNone(Event.from_dict({"transport": "signal", "conversation": "dm"}).expires_in)


class StateMachine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from test_chat_bridge import load_bridge
        cls.t = staticmethod(load_bridge().timer_transition)

    def test_table(self):
        t = self.t
        cases = [
            # via before, kind, expires -> (action, via after)
            ((None, "timer", WEEK), ("start", "timer")),
            ((None, "message", 60), ("start", "timer")),       # the message that turns it on
            (("timer", "message", 60), (None, "timer")),
            (("timer", "timer", 3600), (None, "timer")),       # a new length, still on
            (("timer", "timer", 0), ("end", None)),
            (("timer", "message", 0), ("end", None)),          # a message without a timer: off
            (("manual", "timer", WEEK), (None, "manual")),
            (("manual", "timer", 0), (None, "manual")),        # the timer never ends a /private
            (("manual", "message", 0), (None, "manual")),
            ((None, "timer", 0), (None, None)),
            ((None, "message", 0), (None, None)),
            (("timer", "message", None), (None, "timer")),     # the network said nothing
            ((None, "reaction", 60), (None, None)),
        ]
        for (via, kind, expires), want in cases:
            self.assertEqual(t(via, kind=kind, expires=expires), want, (via, kind, expires))


class Bridge(BridgeCase):
    @classmethod
    def setUpClass(cls):
        from herald.chat import log as chatlog
        cls._hooks = (chatlog.private_topic, chatlog.silent_topic)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        # The chat log's hooks are module state shared with every other test's
        # bridge: leave them as they were, or a timer session left here would
        # silence their rows.
        from herald.chat import log as chatlog
        chatlog.private_topic, chatlog.silent_topic = cls._hooks
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.scratch = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.scratch, True)
        pm = self.b.private_mod
        for attr, value in (("unavailable", lambda: None),
                            ("new_scratch", lambda owner="x": pathlib.Path(tempfile.mkdtemp(dir=self.scratch))),
                            ("destroy", lambda path: shutil.rmtree(path, True))):
            p = mock.patch.object(pm, attr, value)
            p.start()
            self.addCleanup(p.stop)
        for d in (self.b._ingress_via, self.b._ingress_private, self.b._timer_on):
            d.clear()
        self.addCleanup(lambda: [d.clear() for d in (self.b._ingress_via, self.b._ingress_private,
                                                     self.b._timer_on, self.b._private)])
        self.key = "signal:dm"
        self.sent_events: list[Event] = []

    def ev(self, text="", *, kind="message", expires=None, conversation="dm"):
        self.n += 1
        return Event(transport="signal", conversation=conversation, kind=kind, sender=OWNER, text=text,
                     message_id=f"{time.time_ns()}{self.n}", ts=time.time(), expires_in=expires,
                     is_group=conversation != "dm")

    def put(self, event):
        self.sent_events.append(event)
        worker = self.b.accept(event, self.state)
        if worker:
            worker.join(10)

    def rows(self, table, needle=None):
        with db.session() as con:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
            rows = [dict(zip(cols, r)) for r in con.execute(f"SELECT * FROM {table}")]
        return [r for r in rows if needle is None or needle in str(r)]

    def via(self):
        return (self.b._private.get(self.key) or {}).get("via")

    def assert_unrecorded(self, needle):
        """Not a row of any kind: a private topic's chat_log row has no text,
        so this looks for the message's id as well as its words."""
        mid = next(e.message_id for e in reversed(self.sent_events) if needle in (e.text or ""))
        self.assertEqual([r for r in self.rows("chat_log") if r["message_id"] == mid], [])
        self.assertEqual(self.rows("chat_log", needle), [])
        self.assertEqual(self.rows("chat_turns", needle), [])
        self.assertEqual(self.rows("chat_messages", needle), [])

    def test_timer_on_starts_a_private_session_and_off_ends_it(self):
        log_before = len(self.rows("chat_log"))
        self.put(self.ev(kind="timer", expires=WEEK))
        self.assertEqual(self.via(), "timer")
        self.assertIn("Disappearing messages are on", self.texts()[-1])
        self.assertEqual(self.calls, [])                          # a timer change is not a request
        self.put(self.ev("what's on my calendar, secretly", expires=WEEK))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["private"], self.b._private[self.key]["scratch"])
        self.assert_unrecorded("secretly")
        self.assertEqual(len(self.rows("chat_log")), log_before, "no row in either direction")
        self.put(self.ev(kind="timer", expires=0))
        self.assertIsNone(self.via())
        self.assertIn("Disappearing messages are off", self.texts()[-1])
        self.put(self.ev("an ordinary message", expires=0))
        self.assertIsNone(self.calls[-1].get("private"))
        self.assertTrue(self.rows("chat_log", "an ordinary message"))

    def test_the_message_that_switches_the_timer_on_is_private_too(self):
        self.put(self.ev("first timed words", expires=3600))
        self.assertEqual(self.via(), "timer")
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0]["private"])
        self.assert_unrecorded("first timed words")

    def test_after_a_restart_a_timed_message_is_still_private(self):
        self.put(self.ev(kind="timer", expires=WEEK))
        # The bridge restarts: everything private lived in memory and is gone.
        self.b._private.clear()
        for d in (self.b._ingress_via, self.b._ingress_private, self.b._timer_on):
            d.clear()
        self.put(self.ev("after the restart", expires=WEEK))
        self.assertEqual(self.via(), "timer")
        self.assertTrue(self.calls[-1]["private"])
        self.assert_unrecorded("after the restart")

    def test_a_manual_private_is_not_ended_by_the_timer(self):
        self.put(self.ev("/private"))
        self.assertEqual(self.via(), "manual")
        self.put(self.ev(kind="timer", expires=WEEK))
        self.put(self.ev(kind="timer", expires=0))
        self.assertEqual(self.via(), "manual")
        self.put(self.ev("still private", expires=0))
        self.assertTrue(self.calls[-1]["private"])
        self.put(self.ev("/private off"))
        self.assertIsNone(self.via())

    def test_private_during_a_timer_keeps_it_private_when_the_timer_goes(self):
        self.put(self.ev(kind="timer", expires=WEEK))
        self.put(self.ev("/private", expires=WEEK))
        self.assertEqual(self.via(), "manual")
        self.assertIn("stays private", self.texts()[-1])
        self.put(self.ev(kind="timer", expires=0))
        self.assertEqual(self.via(), "manual")

    def test_a_message_without_a_timer_ends_the_timers_session(self):
        self.put(self.ev(kind="timer", expires=WEEK))
        self.put(self.ev("timer was turned off elsewhere", expires=0))
        self.assertIsNone(self.via())
        self.assertIsNone(self.calls[-1].get("private"))

    def test_private_off_while_the_timer_is_on(self):
        self.put(self.ev(kind="timer", expires=WEEK))
        self.put(self.ev("/private off", expires=WEEK))
        self.assertIsNone(self.via())
        self.assertIn("still on", self.texts()[-1])
        self.put(self.ev("next timed one", expires=WEEK))
        self.assertEqual(self.via(), "timer")
        self.assert_unrecorded("next timed one")

    def test_groups_are_left_alone(self):
        self.put(self.ev(kind="timer", expires=WEEK, conversation="g.abc"))
        self.assertNotIn("signal:g.abc", self.b._private)
        self.assertNotIn("signal:g.abc", self.b._ingress_via)

    def test_without_a_sandbox_timed_messages_are_refused_not_read(self):
        with mock.patch.object(self.b.private_mod, "unavailable", return_value="no bwrap here."):
            self.put(self.ev("do not read me", expires=WEEK))
        self.assertEqual(self.calls, [])
        self.assertIn("will not read these messages", self.texts()[-1])
        self.assert_unrecorded("do not read me")


if __name__ == "__main__":
    unittest.main()
