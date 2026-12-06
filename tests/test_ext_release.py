"""The canvas-bridge extension's distribution: signed by Mozilla as an
unlisted add-on, released on GitHub with self-updates, an unsigned pre-release
only when signing fails (tools/ext_release.py and the workflow)."""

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
    def test_every_run_gets_a_new_higher_version(self):
        def key(v):  # Firefox compares dotted parts numerically, missing parts are 0
            parts = [int(x) for x in v.split(".")]
            return parts + [0] * (4 - len(parts))
        self.assertEqual(er.version_for(370, 12), "1.370.12")
        self.assertEqual(er.version_for(370, 12, 2), "1.370.12.2")
        runs = [(370, 12, 1), (370, 12, 2), (370, 13, 1),       # re-run, then a dispatch on the same commit
                (371, 14, 1), (375, 15, 1), (375, 15, 3)]
        versions = [er.version_for(*r) for r in runs]
        self.assertEqual(len(set(versions)), len(versions))
        self.assertEqual([key(v) for v in versions], sorted(key(v) for v in versions))
        self.assertGreater(key(versions[0]), key("1.0.369"))    # above the first, unsigned release
        for bad in ((0, 1), (1, 0), (1, 1, 0)):
            with self.assertRaises(ValueError):
                er.version_for(*bad)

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
    def test_unlisted_signing_only(self):
        text = WORKFLOW.read_text()
        self.assertIn("web-ext sign --channel=unlisted", text)
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("--channel=listed", code)
        self.assertNotIn("channel listed", code)
        self.assertIn("secrets.AMO_JWT_ISSUER", text)
        self.assertIn("secrets.AMO_JWT_SECRET", text)
        self.assertIn('"$GITHUB_RUN_NUMBER" "$GITHUB_RUN_ATTEMPT"', text)
        self.assertIn("fetch-depth: 0", text)        # the version includes the commit count

    def test_signed_release_is_latest_and_the_fallback_never_is(self):
        text = WORKFLOW.read_text()
        signed = text[text.index("Publish the signed release"):text.index("Signing failed;")]
        for asset in ('"dist/canvas-bridge-$VERSION.xpi"', "dist/canvas-bridge.xpi", "dist/updates.json"):
            self.assertIn(asset, signed)
        self.assertIn("--latest", signed)
        fallback = text[text.index("Signing failed;"):]
        self.assertIn("--prerelease --latest=false", fallback)
        self.assertIn("UNSIGNED", fallback)
        self.assertIn("exit 1", fallback)
        self.assertNotIn("updates.json", fallback)


if __name__ == "__main__":
    unittest.main()
