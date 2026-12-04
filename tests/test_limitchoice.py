"""Limit choices require fresh capacity and cannot revive stopped or newer work."""
import json
import time
import types
import unittest
from unittest import mock

from herald import limitchoice



class Capacity(unittest.TestCase):
    def snapshot(self, used=20, reset=None):
        return {"sampled_at": time.time(), "windows": [
            {"label": "5-hour", "used_percent": used, "resets_at": reset}]}

    def test_switch_requires_positive_fresh_reading_for_every_window(self):
        good = self.snapshot(reset=time.time() + 3600)
        bad = [self.snapshot(100), self.snapshot(-1), self.snapshot(float("nan")),
               self.snapshot(10), self.snapshot(reset=time.time() - 1),
               {**good, "sampled_at": time.time() - 3600}, {**good, "windows": []},
               {**good, "windows": good["windows"] + self.snapshot(100)["windows"]}]
        with mock.patch.object(limitchoice.config, "enabled_engines", return_value=["codex"]):
            for snapshot, expected in [(good, True), (self.snapshot(0), True),
                                       *((s, False) for s in bad)]:
                with self.subTest(snapshot=snapshot), \
                        mock.patch.object(limitchoice.usage, "refresh", return_value=snapshot):
                    result = limitchoice.capacity(None, "codex")
                    self.assertEqual(result is not None, expected)
            with mock.patch.object(limitchoice.usage, "refresh", side_effect=RuntimeError("offline")):
                self.assertIsNone(limitchoice.capacity(None, "codex"))
                self.assertIsNone(limitchoice.capacity(None, "claude"))

    def test_card_shows_context_reset_model_effort_and_only_available_choices(self):
        ts = {"engine": "claude", "session_id": "stopped", "last_ts": 10,
              "work": {"request": "fix the wallpaper exporter"}}
        with mock.patch.object(limitchoice.config, "enabled_engines", return_value=["claude", "codex"]), \
                mock.patch.object(limitchoice.limitresume, "reset_at", return_value=time.time() + 3600), \
                mock.patch.object(limitchoice.config, "get", side_effect=lambda k, d=None:
                                  {"engines.codex.model": "gpt-6.1-sol", "engines.codex.effort": "high"}.get(k, d)):
            for snapshot, count in ((self.snapshot(), 3), (None, 2)):
                with mock.patch.object(limitchoice, "capacity", return_value=snapshot):
                    record, text, buttons = limitchoice.make(None, ts, "Export tests passed")
                self.assertEqual(len(buttons), count)
                self.assertIn("wallpaper exporter", text)
                self.assertIn("Export tests passed", text)
                self.assertIn("resets", text)
                self.assertIn("If you don't choose, I'll continue on Claude in this session", text)
                if snapshot:
                    self.assertIn("gpt-6.1-sol", text)
                    self.assertIn("high", text)


    def test_card_offers_same_engine_default_only_for_a_different_model(self):
        settings = {"engines.claude.model": "opus", "engines.claude.effort": "high"}
        with mock.patch.object(limitchoice.config, "enabled_engines", return_value=["claude"]), \
                mock.patch.object(limitchoice.config, "get", side_effect=lambda k, d=None: settings.get(k, d)), \
                mock.patch.object(limitchoice.limitresume, "reset_at", return_value=time.time() + 3600):
            for model in ("custom", "opus", None):
                with self.subTest(model=model):
                    ts = {"engine": "claude", "model": model, "session_id": "stopped", "last_ts": 10}
                    record, text, buttons = limitchoice.make(None, ts)
                    self.assertEqual("default_target" in record, model == "custom")
                    self.assertEqual(any("defaultwait" in b[0]["callback_data"] for b in buttons),
                                     model == "custom")
                    if model == "custom":
                        self.assertEqual(record["default_target"],
                                         {"model": "opus", "effort": "high", "fresh": True})
                        self.assertIn("previous transcript carried over", text)




if __name__ == "__main__":
    unittest.main()
