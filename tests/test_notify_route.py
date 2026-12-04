"""One channel, chat: Signal first, Matrix when Signal fails or is absent.

`push()` used to be ntfy itself, so `herald notify` without a file and every
cycle-failure alert skipped the chat channel entirely (ntfy was removed on
16 Nov 2026).
"""

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from herald import notify  # noqa: E402
from chatfake import FakeTransport, install, uninstall  # noqa: E402


class Route(unittest.TestCase):
    def setUp(self):
        self.signal = FakeTransport("signal")
        self.matrix = FakeTransport("matrix", owner="@me:x", home="!home:x")
        install(self.signal, self.matrix)
        self.addCleanup(uninstall)

    def test_push_goes_to_signal_and_ignores_old_ntfy_arguments(self):
        self.assertTrue(notify.push("Scout failed", "timeout", priority="high",
                                    tags="warning", actions=[{"label": "x"}]))
        conversation, text, _ = self.signal.last()
        self.assertEqual(conversation, "dm")
        self.assertIn("Scout failed", text)
        self.assertEqual(self.matrix.sent, [])

    def test_matrix_is_the_fallback_when_signal_fails(self):
        self.signal.fail, self.signal.transient = 1, False
        self.assertEqual(notify.tell("Digest", "body"), "matrix")
        self.assertEqual(self.matrix.last()[0], "!home:x")

    def test_matrix_alone_carries_everything(self):
        install(self.matrix)
        self.assertTrue(notify.send("hello"))
        self.assertEqual(self.matrix.texts(), ["hello"])

    def test_primary_setting_puts_matrix_first(self):
        real = notify.chat.config.get
        with mock.patch.object(notify.chat.config, "get",
                               side_effect=lambda k, d=None: "matrix" if k == "chat.primary" else real(k, d)):
            self.assertTrue(notify.send("hello"))
        self.assertEqual(self.matrix.texts(), ["hello"])
        self.assertEqual(self.signal.sent, [])

    def test_everything_failing_is_reported_not_rerouted(self):
        self.signal.fail = self.matrix.fail = 5
        self.assertFalse(notify.push("Scout failed", "timeout"))
        self.assertEqual(notify.tell("Digest", "body"), "nowhere")
        self.assertFalse(hasattr(notify, "ntfy"))

    def test_long_text_is_split_at_the_transports_limit(self):
        self.signal.limit = 100
        notify.send("\n\n".join(f"paragraph {i} " + "x" * 60 for i in range(5)))
        self.assertEqual(len(self.signal.sent), 5)
        self.assertTrue(all(len(t) <= 100 for t in self.signal.texts()))

    def test_files_go_to_the_asking_turns_topic(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "report.pdf"
            path.write_bytes(b"%PDF")
            with mock.patch.dict(os.environ, {"HERALD_TELEGRAM_TOPIC": "signal:g.abc"}):
                self.assertTrue(notify.document(path, caption="the report"))
        self.assertEqual(self.signal.files, [("g.abc", str(path), "the report")])

    def test_own_topic_ignores_keys_of_unknown_transports(self):
        with mock.patch.dict(os.environ, {"HERALD_TELEGRAM_TOPIC": "-100:1356"}):
            self.assertIsNone(notify.own_topic())
        with mock.patch.dict(os.environ, {"HERALD_CHAT_TOPIC": "matrix:!r:x"}):
            self.assertEqual(notify.own_topic(), "matrix:!r:x")


if __name__ == "__main__":
    unittest.main()
