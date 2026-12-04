"""This install's bundled extensions are on by default, and the start script
makes them usable.

Upstream ships every bundled extension off. vibe-herald is one person's
install, so `config/defaults.json` turns canvas, umd, transit and purelymail
on, and `setup/container_defaults.py` (run by the container entrypoint)
writes their setting defaults and links their commands.
"""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import capabilities, config, extensions  # noqa: E402

ON = ("canvas", "umd", "transit", "purelymail")


def _script():
    spec = importlib.util.spec_from_file_location(
        "container_defaults", ROOT / "setup" / "container_defaults.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Defaults(unittest.TestCase):
    def test_defaults_json_turns_them_and_their_capabilities_on(self):
        defaults = json.loads((ROOT / "config" / "defaults.json").read_text())
        for name in ON:
            self.assertIs(defaults["extensions"][name]["enabled"], True, name)
        for key in ("canvas_api", "campus_events", "mail_events", "wmata", "purelymail"):
            self.assertIs(defaults["capabilities"][key], True, key)

    def test_a_bundled_one_is_on_unless_the_user_says_otherwise(self):
        canvas = extensions.find("canvas")
        self.assertTrue(canvas.bundled)
        real = config.get
        # The user's config.json silent: the merged value is defaults.json's.
        shipped = json.loads((ROOT / "config" / "defaults.json").read_text())
        with mock.patch.object(config, "get", side_effect=lambda k, d=None:
                               shipped["extensions"]["canvas"]["enabled"]
                               if k == "extensions.canvas.enabled" else real(k, d)):
            self.assertTrue(canvas.enabled)
        with mock.patch.object(config, "get", side_effect=lambda k, d=None:
                               False if k == "extensions.canvas.enabled" else real(k, d)):
            self.assertFalse(canvas.enabled)

    def test_their_capabilities_are_registered(self):
        shipped = json.loads((ROOT / "config" / "defaults.json").read_text())["extensions"]
        real = config.get

        def get(key, default=None):
            parts = key.split(".")
            if len(parts) == 3 and parts[0] == "extensions" and parts[2] == "enabled":
                return (shipped.get(parts[1]) or {}).get("enabled")
            return real(key, default)

        with mock.patch.object(config, "get", side_effect=get):
            keys = set(capabilities.registry())
        self.assertLessEqual({"canvas_api", "campus_events", "mail_events", "wmata"}, keys)

    def test_umd_review_is_a_job(self):
        jobs = {j["name"]: j for j in extensions.find("umd").jobs()}
        self.assertEqual(jobs["campus_review"]["at"], ["01:45", "07:45", "13:45", "19:45"])
        self.assertEqual(jobs["campus_review"]["argv"][1:], ["cycle", "campus_review"])
        for name in ON:
            self.assertEqual(extensions.job_problems(extensions.find(name)), [], name)
            self.assertFalse(extensions.find(name).units(), f"{name} ships systemd units")


class StartScript(unittest.TestCase):
    def test_it_applies_defaults_and_syncs_and_never_fails_the_start(self):
        mod = _script()
        ext = mock.Mock(settings_needed=lambda: [("canvas.token", "secret")])
        ext.name = "canvas"
        report = {"commands_linked": ["herald-canvas"], "skills_linked": [],
                  "commands_skipped": []}
        out = io.StringIO()
        with mock.patch.object(mod.extensions, "enabled", return_value=[ext]), \
                mock.patch.object(mod.extensions, "apply_defaults",
                                  return_value=["canvas.base_url"]) as apply, \
                mock.patch.object(mod.extensions, "sync", return_value=report), \
                redirect_stdout(out):
            self.assertEqual(mod.main(), 0)
        apply.assert_called_once_with(ext)
        text = out.getvalue()
        self.assertIn("canvas: set canvas.base_url", text)
        self.assertIn("canvas.token (secret)", text)
        self.assertIn("linked herald-canvas", text)
        with mock.patch.object(mod.extensions, "enabled", return_value=[]), \
                mock.patch.object(mod.extensions, "sync", side_effect=OSError("ro")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(mod.main(), 0)


if __name__ == "__main__":
    unittest.main()
