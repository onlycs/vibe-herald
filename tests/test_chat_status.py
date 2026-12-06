"""chat.progress = reactions and parallel turns: a request's state is Herald's
reaction on the owner's own message (⏳ waiting, 💭 working, removed when the
answer or error is sent); independent messages run beside the topic's turn on
forks of its session, up to chat.max_parallel_turns; quoting a running turn
steers it; ‼️ on a waiting message pushes it in now. Signal replaces a
reaction, Matrix redacts the old one. No network and no model."""

from __future__ import annotations

import pathlib
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import config, think  # noqa: E402
from test_chat_bridge import MXOWNER, BridgeCase  # noqa: E402

DM = "signal:dm"


def until(cond, timeout=10.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class StatusCase(BridgeCase):
    slots = 3

    def setUp(self):
        super().setUp()
        real = config.get
        self.over = {"chat.progress": "reactions", "chat.parallel": True}
        p = mock.patch.object(config, "get",
                              side_effect=lambda k, d=None: self.over[k] if k in self.over else real(k, d))
        p.start()
        self.addCleanup(p.stop)
        for target, attr, value in (
                (self.b, "_model_slots", threading.BoundedSemaphore(self.slots)),
                (self.b.think, "fork_session", self.fake_fork)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.b._live.clear()
        self.b._requests.clear()
        self.block = False
        self.gates: list[threading.Event] = []
        self.forks: list[tuple[str, str]] = []
        self.workers: list[threading.Thread] = []
        self.state["threads"][DM] = {"engine": "opencode", "session_id": "sess-main", "turns": 1,
                                     "last_ts": time.time()}
        self.addCleanup(self.release_all)

    def fake_fork(self, engine, session_id):
        self.forks.append((engine, session_id))
        return f"fork-{len(self.forks)}"

    def fake_think(self, prompt, **kw):
        gate = threading.Event()
        self.calls.append(dict(kw, prompt=prompt, gate=gate))
        n = len(self.calls)
        self.gates.append(gate)
        kw["on_progress"](think.Progress("session", kw.get("resume") or "sess-new"))
        if self.block:
            gate.wait(10)
        values = dict(ok=True, text=f"answer {n}", engine=kw.get("engine"),
                      session_id=kw.get("resume") or "sess-new")
        values.update(self.result_kw)
        return think.Result(**values)

    def release_all(self):
        """Let every turn finish, including ones that start while this runs."""
        self.block = False
        end = time.monotonic() + 10
        while time.monotonic() < end:
            for g in list(self.gates):
                g.set()
            if not any(w.is_alive() for w in self.workers):
                return
            time.sleep(0.02)

    def start(self, *args, **kw):
        """Send without waiting for the turn to finish."""
        event = self.event(*args, **kw)
        worker = self.b.accept(event, self.state)
        if worker:
            self.workers.append(worker)
        return event

    def shown(self, event, transport=None):
        return (transport or self.signal).shown(event.conversation, event.message_id)

    def reply_of(self, event, transport=None):
        t = transport or self.signal
        return [text for conv, text, mid in t.sent if t.reply_to.get(mid) == event.message_id]


class Reactions(StatusCase):
    def test_a_turn_that_starts_at_once_goes_straight_to_thinking_and_is_cleared(self):
        self.block = True
        ev = self.start("what's on today?")
        until(lambda: self.calls, what="the turn")
        self.assertEqual(self.shown(ev), ["💭"])
        self.gates[0].set()
        self.workers[-1].join(10)
        self.assertEqual(self.shown(ev), [])
        self.assertNotIn("⏳", [e for _, _, e in self.signal.reactions])
        self.assertEqual(self.texts(), ["answer 1"])               # no progress messages
        self.assertEqual(self.reply_of(ev), ["answer 1"])          # the reply quotes the request

    def test_an_error_removes_the_reaction_and_replies_with_it(self):
        self.result_kw = {"ok": False, "error": "the model fell over", "text": ""}
        ev = self.say("hi")
        self.assertEqual(self.shown(ev), [])
        self.assertTrue(any("the model fell over" in t for t in self.reply_of(ev)))

    def test_an_exception_also_clears_it(self):
        with mock.patch.object(self.b.think, "think", side_effect=RuntimeError("boom")):
            ev = self.say("hi")
        self.assertEqual(self.shown(ev), [])
        self.assertIn("interrupted", self.texts()[-1])

    def test_message_mode_keeps_the_old_behaviour(self):
        self.over["chat.progress"] = "message"
        self.say("hi")
        self.assertEqual(self.signal.reactions, [])

    def test_matrix_redacts_the_reaction(self):
        room = "!home:example.org"
        self.block = True
        ev = self.start("hi", transport="matrix", conversation=room, sender=MXOWNER)
        until(lambda: self.calls, what="the turn")
        self.assertEqual(self.shown(ev, self.matrix), ["💭"])
        rid = next(r for r, (_, mid, e) in self.matrix.reaction_ids.items() if mid == ev.message_id)
        self.gates[0].set()
        self.workers[-1].join(10)
        self.assertIn((room, rid), self.matrix.deleted)             # redaction, not remove=True
        self.assertEqual(self.matrix.unreacted, [])
        self.assertEqual(self.shown(ev, self.matrix), [])


class Capacity(StatusCase):
    slots = 1

    def test_beyond_capacity_it_waits_then_thinks(self):
        self.block = True
        a = self.start("first thing")
        until(lambda: len(self.calls) == 1, what="the first turn")
        b = self.start("an unrelated question")
        until(lambda: self.shown(b) == ["⏳"], what="⏳ on the second")
        self.assertEqual(len(self.calls), 1)
        self.gates[0].set()
        until(lambda: len(self.calls) == 2, what="the second turn")
        self.assertEqual(self.shown(b), ["💭"])
        until(lambda: self.shown(a) == [], what="the first cleared")   # after its reply
        # Signal: 💭 replaced ⏳ with no removal in between
        self.assertEqual([e for c, m, e in self.signal.unreacted if m == b.message_id], [])
        self.gates[1].set()
        self.release_all()
        self.assertEqual(self.shown(b), [])

    def test_matrix_waiting_then_thinking_redacts_the_hourglass(self):
        room = "!home:example.org"
        self.state["threads"][f"matrix:{room}"] = {"engine": "opencode", "session_id": "mx-main",
                                                  "turns": 1, "last_ts": time.time()}
        self.block = True
        self.start("first", transport="matrix", conversation=room, sender=MXOWNER)
        until(lambda: len(self.calls) == 1, what="the first turn")
        b = self.start("second", transport="matrix", conversation=room, sender=MXOWNER)
        until(lambda: self.shown(b, self.matrix) == ["⏳"], what="⏳")
        hourglass = next(r for r, (_, mid, e) in self.matrix.reaction_ids.items()
                         if mid == b.message_id and e == "⏳")
        self.gates[0].set()
        until(lambda: len(self.calls) == 2, what="the second turn")
        self.assertEqual(self.shown(b, self.matrix), ["💭"])
        self.assertIn((room, hourglass), self.matrix.deleted)

    def test_the_slot_is_shared_across_conversations(self):
        self.say("/topic Other")
        self.block = True
        self.start("in other", conversation="g.new1")
        until(lambda: len(self.calls) == 1, what="the other topic's turn")
        b = self.start("in dm")
        until(lambda: self.shown(b) == ["⏳"], what="⏳")
        self.gates[0].set()
        until(lambda: len(self.calls) == 2, what="the dm turn")
        self.assertEqual(self.calls[-1]["cancel_key"], DM)


class Parallel(StatusCase):
    def test_an_independent_message_runs_beside_the_turn_on_a_fork(self):
        self.block = True
        a = self.start("summarise my inbox")
        until(lambda: len(self.calls) == 1, what="the main turn")
        b = self.start("what's the weather?")
        until(lambda: len(self.calls) == 2, what="the side turn")
        side = self.calls[1]
        self.assertEqual(self.forks, [("opencode", "sess-main")])
        self.assertEqual(side["resume"], "fork-1")
        self.assertTrue(side["cancel_key"].startswith(f"{DM}#side-"))
        self.assertIn("copy of the conversation", side["prompt"])
        self.assertEqual(self.shown(b), ["💭"])
        self.gates[1].set()
        until(lambda: self.reply_of(b), what="the side reply")
        self.assertEqual(self.reply_of(b), ["answer 2"])
        until(lambda: self.shown(b) == [], what="the side request cleared")
        self.assertEqual(self.shown(a), ["💭"])                    # main turn still working
        self.assertEqual(self.state["threads"][DM]["session_id"], "sess-main")
        self.gates[0].set()
        self.release_all()
        self.assertEqual(self.reply_of(a), ["answer 1"])
        notes = self.state["threads"][DM]["side_notes"]
        self.assertEqual(notes[0]["request"], "what's the weather?")
        self.block = False
        self.say("and tomorrow?")
        self.assertIn("parallel copies of this session", self.calls[-1]["prompt"])
        self.assertIn("what's the weather?", self.calls[-1]["prompt"])
        self.assertNotIn("side_notes", self.state["threads"][DM])

    def test_a_side_answer_after_new_is_not_folded_into_the_new_conversation(self):
        self.block = True
        self.start("first")
        until(lambda: len(self.calls) == 1, what="the main turn")
        b = self.start("second")
        until(lambda: len(self.calls) == 2, what="the side turn")
        self.state["threads"][DM]["session_id"] = "sess-after-new"     # what /new leaves
        self.gates[1].set()
        until(lambda: self.reply_of(b) and self.shown(b) == [], what="the side turn's end")
        self.assertNotIn("side_notes", self.state["threads"][DM])

    def test_quoting_the_running_request_steers_it(self):
        self.block = True
        a = self.start("draft the report")
        until(lambda: len(self.calls) == 1, what="the main turn")
        with mock.patch.object(self.b.think, "steer", return_value=True) as steer:
            c = self.say("use last week's numbers", reply_to=a.message_id)
        self.assertEqual(steer.call_args.args[0], DM)
        self.assertIn("use last week's numbers", steer.call_args.args[1])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.forks, [])
        self.assertEqual(self.shown(c), ["💭"])
        self.assertFalse(any("folding this in" in t for t in self.texts()))
        self.gates[0].set()
        self.release_all()
        self.assertEqual(self.shown(c), [])

    def test_quoting_a_side_turn_steers_that_one(self):
        self.block = True
        self.start("first")
        until(lambda: len(self.calls) == 1, what="the main turn")
        b = self.start("second")
        until(lambda: len(self.calls) == 2, what="the side turn")
        with mock.patch.object(self.b.think, "steer", return_value=True) as steer:
            self.say("actually make it short", reply_to=b.message_id)
        self.assertEqual(steer.call_args.args[0], self.calls[1]["cancel_key"])

    def test_stop_reaches_side_turns(self):
        self.block = True
        self.start("first")
        until(lambda: len(self.calls) == 1, what="the main turn")
        self.start("second")
        until(lambda: len(self.calls) == 2, what="the side turn")
        with mock.patch.object(self.b.think, "cancel", return_value=True) as cancel:
            self.say("/stop")
        keys = [c.args[0] for c in cancel.call_args_list]
        self.assertIn(DM, keys)
        self.assertIn(self.calls[1]["cancel_key"], keys)

    def test_without_a_fork_it_waits_for_the_topic(self):
        self.forks_fail = True
        with mock.patch.object(self.b.think, "fork_session", return_value=None):
            self.block = True
            self.start("first")
            until(lambda: len(self.calls) == 1, what="the main turn")
            b = self.start("second")
            time.sleep(0.3)
            self.assertEqual(len(self.calls), 1)
            self.gates[0].set()
            until(lambda: len(self.calls) == 2, what="the queued turn")
        self.assertEqual(self.calls[1]["cancel_key"], DM)
        self.gates[1].set()
        self.release_all()
        self.assertEqual(self.shown(b), [])

    def test_parallel_off_steers_as_before(self):
        self.over["chat.parallel"] = False
        self.block = True
        self.start("first")
        until(lambda: len(self.calls) == 1, what="the main turn")
        with mock.patch.object(self.b.think, "steer", return_value=True) as steer:
            self.say("second")
        steer.assert_called_once()
        self.assertEqual(self.forks, [])


class Urgent(StatusCase):
    slots = 1

    def urgent(self, event, sender=None, emoji="‼️"):
        self.say(emoji, kind="reaction", reply_to=event.message_id,
                 **({"sender": sender} if sender else {}))

    def test_urgent_steers_a_waiting_message_into_the_running_turn(self):
        self.block = True
        a = self.start("long job")
        until(lambda: len(self.calls) == 1, what="the main turn")
        b = self.start("also include March")
        until(lambda: self.shown(b) == ["⏳"], what="⏳")
        with mock.patch.object(self.b.think, "steer", return_value=True) as steer:
            self.urgent(b)
            until(lambda: self.shown(b) == ["💭"], what="💭 after ‼️")
        self.assertEqual(steer.call_args.args[0], DM)
        self.assertIn("also include March", steer.call_args.args[1])
        self.gates[0].set()
        self.release_all()
        self.assertEqual(len(self.calls), 1)                        # it never became its own turn
        self.assertEqual(self.shown(b), [])
        self.assertEqual(self.shown(a), [])

    def test_urgent_with_nothing_running_here_starts_it_over_capacity(self):
        self.say("/topic Other")
        self.block = True
        self.start("busy elsewhere", conversation="g.new1")
        until(lambda: len(self.calls) == 1, what="the other turn")
        b = self.start("now please")
        until(lambda: self.shown(b) == ["⏳"], what="⏳")
        self.urgent(b)
        until(lambda: len(self.calls) == 2, what="the bypassing turn")
        self.assertEqual(self.shown(b), ["💭"])
        self.assertFalse(self.gates[0].is_set())                    # the slot was never freed
        self.gates[1].set()
        until(lambda: self.reply_of(b), what="its reply")
        self.gates[0].set()
        self.release_all()
        # the bypass did not leak a slot
        self.assertTrue(self.b._model_slots.acquire(blocking=False))
        self.b._model_slots.release()

    def test_urgent_when_steering_fails_starts_it(self):
        self.block = True
        self.start("long job")
        until(lambda: len(self.calls) == 1, what="the main turn")
        b = self.start("separate thing")
        until(lambda: self.shown(b) == ["⏳"], what="⏳")
        with mock.patch.object(self.b.think, "steer", return_value=False):
            self.urgent(b)
        until(lambda: len(self.calls) == 2, what="the bypassing turn")
        self.assertEqual(self.shown(b), ["💭"])

    def test_urgent_is_ignored_elsewhere(self):
        self.block = True
        a = self.start("long job")
        until(lambda: len(self.calls) == 1, what="the main turn")
        b = self.start("waiting")
        until(lambda: self.shown(b) == ["⏳"], what="⏳")
        with mock.patch.object(self.b.think, "steer", return_value=True) as steer:
            self.urgent(a)                                           # not waiting
            self.urgent(b, sender="+15559999")                       # not the owner
            self.urgent(b, emoji="👍")                               # not ‼️
        steer.assert_not_called()
        self.assertEqual(self.shown(b), ["⏳"])


class Outbox(unittest.TestCase):
    def test_a_reply_that_waited_for_an_older_one_goes_right_after_it(self):
        from herald.chat import outbox
        from chatfake import FakeTransport
        fake = FakeTransport("signal")
        first = outbox.enqueue("signal", "conv-x", "send", {"text": "one"})
        second = outbox.enqueue("signal", "conv-x", "send", {"text": "two", "reply_to": "42"})
        self.assertIsNone(outbox.deliver(second, lambda name: fake))   # must wait for "one"
        self.assertTrue(outbox.deliver(first, lambda name: fake).ok)
        self.assertEqual(fake.texts("conv-x"), ["one", "two"])
        self.assertEqual(fake.reply_to[fake.sent[-1][2]], "42")
        self.assertEqual(outbox.pending("signal:conv-x"), [])


class Forking(unittest.TestCase):
    def test_fork_stops_before_the_request_still_being_worked_on(self):
        from herald import opencode
        msgs = [{"id": "m3", "type": "assistant"}, {"id": "m2", "type": "user"}, {"id": "m1", "type": "user"}]
        with mock.patch.object(opencode.Client, "busy", return_value=True), \
                mock.patch.object(opencode.Client, "messages", return_value=msgs), \
                mock.patch.object(opencode.Client, "fork", return_value={"id": "ses_fork"}) as fork:
            self.assertEqual(think.fork_session("opencode", "ses_main"), "ses_fork")
        fork.assert_called_once_with("ses_main", "m2")

    def test_an_idle_session_forks_whole(self):
        from herald import opencode
        with mock.patch.object(opencode.Client, "busy", return_value=False), \
                mock.patch.object(opencode.Client, "fork", return_value={"id": "ses_fork"}) as fork:
            self.assertEqual(think.fork_session("opencode", "ses_main"), "ses_fork")
        fork.assert_called_once_with("ses_main", None)

    def test_other_engines_and_errors_do_not_fork(self):
        from herald import opencode
        self.assertIsNone(think.fork_session("claude", "x"))
        self.assertIsNone(think.fork_session("opencode", None))
        with mock.patch.object(opencode.Client, "busy", side_effect=opencode.OpenCodeError("down")):
            self.assertIsNone(think.fork_session("opencode", "ses_main"))


if __name__ == "__main__":
    unittest.main()
