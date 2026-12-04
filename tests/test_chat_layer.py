"""The transport-neutral chat layer: formatting, splitting, cards, the
outbox, the turn journal, and the migration off Telegram's tables."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sqlite3
import sys
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import db  # noqa: E402
from herald.chat import cards, markdown, outbox, sessions, turns  # noqa: E402
from herald.chat.base import Event, split_key  # noqa: E402
from chatfake import FakeTransport, install, uninstall  # noqa: E402


class Markdown(unittest.TestCase):
    def test_signal_styles_are_utf16_ranges(self):
        plain, styles = markdown.to_signal("🎉 **bold** and *it* and `code`")
        self.assertEqual(plain, "🎉 bold and it and code")
        # The emoji is two UTF-16 units, so bold starts at 3.
        self.assertIn("3:4:BOLD", styles)
        self.assertIn("12:2:ITALIC", styles)
        self.assertIn("19:4:MONOSPACE", styles)

    def test_stray_asterisks_and_urls_are_left_alone(self):
        text = "see https://x.test/a*b*c and 2 * 3 * 4"
        self.assertEqual(markdown.to_signal(text), (text, []))
        self.assertNotIn("<em>", markdown.to_html(text))

    def test_headings_bullets_links_and_fences(self):
        plain, styles = markdown.to_signal("# Title\n- one\n[site](https://a.test)\n```\nx = **1**\n```")
        self.assertEqual(plain, "Title\n• one\nsite (https://a.test)\nx = **1**")
        self.assertIn("0:5:BOLD", styles)

    def test_html_escapes_everything_it_did_not_write(self):
        html = markdown.to_html("<script>alert(1)</script> **b** [l](https://a.test/?x=1&y=2)")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("<strong>b</strong>", html)
        self.assertIn('<a href="https://a.test/?x=1&amp;y=2">l</a>', html)
        self.assertNotIn("(https://a.test", html)

    def test_unsafe_link_schemes_stay_text(self):
        self.assertNotIn("href", markdown.to_html("[x](javascript:alert(1))"))

    def test_chunks_split_at_paragraphs_and_never_inside_a_fence(self):
        paras = ["word " * 30, "```\n" + "line\n" * 40 + "```", "end " * 10]
        pieces = markdown.chunks("\n\n".join(paras), 200)
        self.assertTrue(all(len(p) <= 200 for p in pieces), [len(p) for p in pieces])
        for piece in pieces:
            self.assertEqual(piece.count("```") % 2, 0, piece)
        self.assertEqual(markdown.to_plain("\n\n".join(pieces)).count("line"), 40)

    def test_a_short_text_is_one_piece_and_empty_is_none(self):
        self.assertEqual(markdown.chunks("hi", 10), ["hi"])
        self.assertEqual(markdown.chunks("", 10), [])

    def test_one_huge_paragraph_is_cut_on_words(self):
        pieces = markdown.chunks("abc " * 500, 300)
        self.assertTrue(all(len(p) <= 300 for p in pieces))
        self.assertEqual("".join(pieces).replace(" ", ""), "abc" * 500)


class Keys(unittest.TestCase):
    def test_a_room_id_keeps_its_colons(self):
        self.assertEqual(split_key("matrix:!abc:example.org"), ("matrix", "!abc:example.org"))
        event = Event(transport="signal", conversation="g.AbC=")
        self.assertEqual(event.key, "signal:g.AbC=")
        self.assertEqual(Event.from_dict(event.to_dict()), event)


class Cards(unittest.TestCase):
    def setUp(self):
        self.signal = FakeTransport("signal")
        install(self.signal)
        self.addCleanup(uninstall)
        from herald import chat
        self.chat = chat

    def approval(self):
        return self.chat.send_card("approval", "signal:dm", "Send it?",
                                   [("Yes", "approve:7"), ("No", "deny:7")], yes=0, no=1)

    def test_a_card_carries_its_code_and_how_to_answer(self):
        card = self.approval()
        text = self.signal.last()[1]
        self.assertIn(f"yes {card['code']}", text)
        self.assertIn("👍", text)
        self.assertEqual(cards.by_message("signal:dm", card["message_id"])["id"], card["id"])

    def test_code_replies_parse_either_way_round(self):
        self.assertEqual(cards.parse_code_reply("yes A7"), ("A7", "yes"))
        self.assertEqual(cards.parse_code_reply("a7 no"), ("A7", "no"))
        self.assertEqual(cards.parse_code_reply("Q3 2"), ("Q3", "2"))
        self.assertEqual(cards.parse_code_reply("2 m12"), ("M12", "2"))
        self.assertIsNone(cards.parse_code_reply("yes"))
        self.assertIsNone(cards.parse_code_reply("send it to A7 tomorrow please"))

    def test_choose_by_word_number_label_and_reaction(self):
        card = self.approval()
        self.assertEqual(cards.choose(card, "yes"), 0)
        self.assertEqual(cards.choose(card, "Decline"), 1)
        self.assertEqual(cards.choose(card, "2"), 1)
        self.assertEqual(cards.choose(card, emoji="👍🏽"), 0)
        self.assertEqual(cards.choose(card, emoji="👎"), 1)
        self.assertIsNone(cards.choose(card, "maybe"))
        menu = self.chat.send_card("menu", "signal:dm", "Pick", [("a", "x:0"), ("b", "x:1"), ("c", "x:2")])
        self.assertEqual(cards.choose(menu, emoji="3️⃣"), 2)
        self.assertIsNone(cards.choose(menu, emoji="4️⃣"))
        self.assertIsNone(cards.choose(menu, "yes"))

    def test_one_answer_consumes_a_card_once(self):
        card = self.approval()
        self.assertTrue(cards.consume(card["id"], "0", "signal:x"))
        self.assertFalse(cards.consume(card["id"], "1", "signal:x"))
        self.assertFalse(cards.is_open(cards.get(card["id"])))

    def test_an_expired_card_answers_nothing(self):
        card = self.chat.send_card("menu", "signal:dm", "Pick", [("a", "x:0")], ttl=1)
        with db.session() as con:
            con.execute("UPDATE chat_cards SET expires_at=? WHERE id=?", (time.time() - 1, card["id"]))
        self.assertFalse(cards.consume(card["id"], "0", "x"))
        self.assertIsNone(cards.latest_menu("signal:dm"))

    def test_latest_menu_is_per_conversation_and_newest(self):
        first = self.chat.send_card("menu", "signal:dm", "Pick", [("a", "x:0")])
        second = self.chat.send_card("menu", "signal:dm", "Pick again", [("b", "y:0")])
        self.chat.send_card("menu", "signal:g.other", "Elsewhere", [("c", "z:0")])
        self.assertEqual(cards.latest_menu("signal:dm")["id"], second["id"])
        cards.retire("signal:dm", data_prefix="y:")
        self.assertEqual(cards.latest_menu("signal:dm")["id"], first["id"])

    def test_an_undeliverable_card_is_closed(self):
        self.signal.fail = 1
        self.assertIsNone(self.approval())

    def test_a_card_too_long_for_one_message_is_refused(self):
        with self.assertRaises(ValueError):
            self.chat.send_card("approval", "signal:dm", "x" * 3000, [("Yes", "a"), ("No", "b")], yes=0, no=1)


class Outbox(unittest.TestCase):
    def setUp(self):
        self.signal = FakeTransport("signal")
        install(self.signal)
        self.addCleanup(uninstall)

    def test_a_queued_reply_survives_an_outage_and_keeps_its_order(self):
        self.signal.fail = 1
        first = outbox.enqueue("signal", "dm", "send", {"text": "one"}, session_id="s1")
        second = outbox.enqueue("signal", "dm", "send", {"text": "two"}, session_id="s1")
        self.assertFalse(outbox.deliver(first).ok)
        self.assertIsNone(outbox.deliver(second), "a later piece waits for the earlier one")
        with db.session() as con:
            con.execute("UPDATE chat_outbox SET next_attempt=0")
        outbox.retry()
        self.assertEqual(self.signal.texts(), ["one", "two"])
        self.assertEqual(outbox.pending(), [])
        with db.session() as con:
            mid = self.signal.sent[0][2]
            self.assertEqual(sessions.lookup.__name__, "lookup")
            row = con.execute("SELECT session_id FROM chat_messages WHERE message_id=?", (mid,)).fetchone()
        self.assertEqual(row["session_id"], "s1")

    def test_a_permanent_rejection_is_kept_for_inspection(self):
        self.signal.fail, self.signal.transient = 1, False
        ident = outbox.enqueue("signal", "dm", "send", {"text": "x"})
        outbox.deliver(ident)
        with db.session() as con:
            self.assertEqual(con.execute("SELECT state FROM chat_outbox WHERE id=?", (ident,)).fetchone()[0],
                             "failed")

    def test_edits_are_queued_too(self):
        ident = outbox.enqueue("signal", "dm", "edit", {"message_id": "5", "text": "done"}, key="p:5")
        outbox.deliver(ident)
        self.assertEqual(self.signal.edits, [("dm", "5", "done")])
        with self.assertRaises(ValueError):
            outbox.enqueue("signal", "dm", "delete", {})


class Journal(unittest.TestCase):
    def update(self, mid="1", text="hello"):
        return {"id": f"signal:dm:{mid}", "event": Event(transport="signal", conversation="dm",
                                                         message_id=mid, text=text).to_dict()}

    def test_a_replayed_event_is_not_received_twice(self):
        topic = "signal:dm"
        first = turns.receive(self.update("j1"), topic)
        self.assertEqual(first, "signal:dm:j1")
        with db.session() as con:
            turns.finish_in(con, first)
        self.assertIsNone(turns.receive(self.update("j1"), topic))

    def test_session_checkpoint_and_recovery_update_carry_followups(self):
        topic = "signal:dm"
        root_update = self.update("j2")
        root = turns.begin(root_update, topic, {"engine": "opencode"})
        turns.session(root, "sess-9", {"engine": "opencode", "turns": 0}, ["j2"])
        follow = self.update("j3", "also this")
        turns.receive(follow, topic)
        self.assertTrue(turns.attach(root, ["signal:dm:j3"]))
        row = turns.get(root)
        self.assertEqual(row["session_id"], "sess-9")
        recovered = turns.recovery_update(row)
        self.assertTrue(recovered["_recover"])
        self.assertEqual([Event.from_dict(f["event"]).text for f in recovered["_recovery_followups"]],
                         ["also this"])
        with db.session() as con:
            self.assertEqual(sessions.lookup(con, topic, "j2")["session_id"], "sess-9")
        self.assertIn(root, [r["id"] for r in turns.unfinished(("signal",))])
        self.assertNotIn(root, [r["id"] for r in turns.unfinished(("matrix",))])
        turns.cancel(topic)
        self.assertNotIn(root, [r["id"] for r in turns.unfinished()])


class Migration(unittest.TestCase):
    def test_telegram_rows_move_under_neutral_names(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE telegram_sessions (session_id TEXT PRIMARY KEY, topic TEXT NOT NULL, engine TEXT,
                model TEXT, turns INTEGER NOT NULL DEFAULT 0, last_ts REAL, orientation TEXT);
            CREATE TABLE telegram_messages (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                session_id TEXT NOT NULL, PRIMARY KEY (chat_id, message_id));
            CREATE TABLE telegram_outbox (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, method TEXT NOT NULL,
                params TEXT NOT NULL, fallback TEXT, session_id TEXT, dedupe_key TEXT UNIQUE,
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'pending', last_error TEXT);
            CREATE TABLE telegram_turns (id TEXT PRIMARY KEY, topic TEXT NOT NULL, payload TEXT NOT NULL,
                snapshot TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'queued', parent_id TEXT,
                session_id TEXT, messages TEXT NOT NULL DEFAULT '[]', answer TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE telegram_log (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, direction TEXT NOT NULL,
                method TEXT NOT NULL, chat_id INTEGER, thread_id INTEGER, message_id INTEGER, ok INTEGER,
                error TEXT, text TEXT, extra TEXT, private INTEGER NOT NULL DEFAULT 0);
            INSERT INTO telegram_sessions VALUES ('s1', '-100:7', 'claude', 'opus', 3, 1.0, 'card');
            INSERT INTO telegram_messages VALUES (-100, 55, 's1');
            INSERT INTO telegram_outbox (created_at, method, params) VALUES ('t', 'sendMessage',
                '{"chat_id": -100, "message_thread_id": 7, "text": "hi"}');
            INSERT INTO telegram_turns (id, topic, payload, status, created_at, updated_at)
                VALUES ('update:1', '-100:7', '{}', 'running', 1, 1);
            INSERT INTO telegram_log (ts, direction, method, chat_id, thread_id, message_id, text)
                VALUES ('t', 'out', 'sendMessage', -100, 7, 55, 'hi');
        """)
        spec = importlib.util.spec_from_file_location("m14", ROOT / "migrations" / "0014_chat_tables.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        note = module.apply(con)
        self.assertIn("1 sessions", note)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertFalse(any(t.startswith("telegram_") for t in tables), tables)
        self.assertEqual(dict(con.execute("SELECT topic, turns FROM chat_sessions").fetchone()),
                         {"topic": "telegram:-100:7", "turns": 3})
        self.assertEqual(tuple(con.execute("SELECT transport, conversation, message_id FROM chat_messages").fetchone()),
                         ("telegram", "-100", "55"))
        row = con.execute("SELECT conversation, method, state FROM chat_outbox").fetchone()
        self.assertEqual(tuple(row), ("-100:7", "send", "failed"))
        self.assertEqual(con.execute("SELECT status FROM chat_turns").fetchone()[0], "done")
        self.assertEqual(con.execute("SELECT conversation FROM chat_log").fetchone()[0], "-100:7")
        self.assertIn("nothing to move", module.apply(con))


if __name__ == "__main__":
    unittest.main()
