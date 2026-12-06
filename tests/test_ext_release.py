"""The canvas-bridge extension's distribution: unsigned GitHub releases with
self-updates, never addons.mozilla.org (tools/ext_release.py and the
workflow)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "browser" / "canvas-bridge"
WORKFLOW = ROOT / ".github" / "workflows" / "canvas-bridge.yml"

spec = importlib.util.spec_from_file_location("ext_release", ROOT / "tools" / "ext_release.py")
er = importlib.util.module_from_spec(spec)
spec.loader.exec_module(er)


class Manifest(unittest.TestCase):
    def test_the_gecko_id_and_update_url_are_fixed(self):
        gecko = json.loads((SRC / "manifest.json").read_text())["browser_specific_settings"]["gecko"]
        self.assertEqual(gecko["id"], "canvas-bridge@vibe-herald.onlycs")       # never changes
        self.assertEqual(gecko["update_url"],
                         "https://github.com/onlycs/vibe-herald/releases/latest/download/updates.json")


class Release(unittest.TestCase):
    def test_versions_always_increase(self):
        self.assertEqual(er.version_for(367), "1.0.367")
        self.assertGreater(tuple(map(int, er.version_for(368).split("."))),
                           tuple(map(int, er.version_for(367).split("."))))
        with self.assertRaises(ValueError):
            er.version_for(0)

    def test_stage_stamps_the_version_and_leaves_out_tests(self):
        with tempfile.TemporaryDirectory() as d:
            dest = pathlib.Path(d) / "src"
            er.stage(SRC, dest, "1.0.42")
            self.assertEqual(json.loads((dest / "manifest.json").read_text())["version"], "1.0.42")
            self.assertFalse((dest / "test").exists())
            self.assertFalse((dest / "README.md").exists())
            self.assertTrue((dest / "background.js").exists())

    def test_stage_refuses_a_changed_id(self):
        with tempfile.TemporaryDirectory() as d:
            src = pathlib.Path(d) / "in"
            src.mkdir()
            m = json.loads((SRC / "manifest.json").read_text())
            m["browser_specific_settings"]["gecko"]["id"] = "other@example"
            (src / "manifest.json").write_text(json.dumps(m))
            with self.assertRaises(SystemExit):
                er.stage(src, pathlib.Path(d) / "out", "1.0.1")

    def test_updates_json_is_firefox_s_update_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            xpi = pathlib.Path(d) / "canvas-bridge-1.0.42.xpi"
            xpi.write_bytes(b"PK fake")
            doc = er.updates("1.0.42", xpi, "140.0")
        entry, = doc["addons"]["canvas-bridge@vibe-herald.onlycs"]["updates"]
        self.assertEqual(entry["version"], "1.0.42")
        self.assertEqual(entry["update_link"], "https://github.com/onlycs/vibe-herald/releases/download/"
                                               "canvas-bridge-v1.0.42/canvas-bridge-1.0.42.xpi")
        self.assertEqual(entry["update_hash"], "sha256:" + hashlib.sha256(b"PK fake").hexdigest())
        self.assertEqual(entry["applications"]["gecko"]["strict_min_version"], "140.0")


class Workflow(unittest.TestCase):
    def test_no_amo_signing_and_a_latest_release_with_the_three_assets(self):
        text = WORKFLOW.read_text()
        self.assertNotIn("AMO_JWT", text)
        self.assertNotIn("web-ext sign", text)
        self.assertIn("--self-hosted", text)
        self.assertIn("--latest", text)
        for asset in ('"dist/canvas-bridge-$VERSION.xpi"', "dist/canvas-bridge.xpi", "dist/updates.json"):
            self.assertIn(asset, text)
        self.assertIn("fetch-depth: 0", text)        # the version is the commit count


if __name__ == "__main__":
    unittest.main()
