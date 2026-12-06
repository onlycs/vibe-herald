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

    def test_signed_release_is_latest_and_unsigned_builds_are_marked_pre_releases(self):
        text = WORKFLOW.read_text()
        self.assertIn('tools/ext_release.py publish "$VERSION" "$XPI"', text)
        fallback = text[text.index("Not signed yet;"):]
        self.assertIn("--prerelease --latest=false", fallback)
        self.assertIn("UNSIGNED: awaiting Mozilla's approval", fallback)
        self.assertIn("UNSIGNED: signing failed", fallback)
        self.assertIn("exit 1", fallback)                 # a failure stays red
        self.assertNotIn("updates.json", fallback)
        self.assertIn("Approval: timeout exceeded", text)
        collect = (WORKFLOW.parent / "canvas-bridge-collect.yml").read_text()
        self.assertIn("tools/ext_release.py collect", collect)
        on = collect[collect.index("\non:"):collect.index("\npermissions:")]
        self.assertIn("push:", on)
        self.assertNotIn("paths", on)          # any push to main collects (schedules do not run in forks)


def fake_xpi(path, version, *, signed=True, gecko_id=None):
    import zipfile
    m = json.loads((SRC / "manifest.json").read_text())
    m["version"] = version
    if gecko_id:
        m["browser_specific_settings"]["gecko"]["id"] = gecko_id
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("manifest.json", json.dumps(m))
        z.writestr("background.js", "//")
        if signed:
            z.writestr("META-INF/mozilla.rsa", b"sig")
            z.writestr("META-INF/manifest.mf", "Manifest-Version: 1.0")
    return path


class FakeGh:
    def __init__(self, rels):
        self.rels = [dict(r) for r in rels]
        self.calls = []

    def __call__(self, *args, capture=False):
        self.calls.append(args)
        if args[:2] == ("release", "list"):
            return json.dumps([{"tagName": r["tagName"], "isPrerelease": r.get("isPrerelease", False),
                                "isLatest": r.get("isLatest", False), "name": r.get("name", "")}
                               for r in self.rels])
        if args[:2] == ("release", "create"):
            for r in self.rels:
                if "--latest" in args:
                    r["isLatest"] = False
            self.rels.append({"tagName": args[2], "isLatest": "--latest" in args, "name": ""})
        if args[:2] == ("release", "delete"):
            self.rels = [r for r in self.rels if r["tagName"] != args[2]]
        if args[:2] == ("release", "edit") and "--latest" in args:
            for r in self.rels:
                r["isLatest"] = r["tagName"] == args[2]
        return ""

    def tags(self):
        return sorted(r["tagName"] for r in self.rels)

    def latest(self):
        return [r["tagName"] for r in self.rels if r.get("isLatest")]


class Collect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.status: dict[str, str] = {}
        self.downloads = []

    def amo(self, version, key, secret):
        if version not in self.status:
            return None
        return {"file": {"status": self.status[version], "url": f"https://amo.example/{version}.xpi"}}

    def download(self, url, dest, key, secret):
        self.downloads.append(url)
        fake_xpi(dest, url.rsplit("/", 1)[1][:-4])

    def run_collect(self, gh):
        return er.collect("k", "s", self.dir, gh=gh, amo=self.amo, download=self.download)

    def test_an_approved_version_becomes_the_signed_latest_release(self):
        gh = FakeGh([{"tagName": "canvas-bridge-v1.0.369", "isLatest": True},
                     {"tagName": "canvas-bridge-v1.371.3-unsigned", "isPrerelease": True},
                     {"tagName": "canvas-bridge-v1.372.4-unsigned", "isPrerelease": True}])
        self.status = {"1.372.4": "public", "1.371.3": "unreviewed"}
        did = self.run_collect(gh)
        self.assertIn("published signed 1.372.4", did)
        create = next(c for c in gh.calls if c[:2] == ("release", "create"))
        self.assertEqual(create[2], "canvas-bridge-v1.372.4")
        self.assertIn("--latest", create)
        names = [pathlib.Path(a).name for a in create[3:6]]
        self.assertEqual(names, ["canvas-bridge-1.372.4.xpi", "canvas-bridge.xpi", "updates.json"])
        doc = json.loads((self.dir / "out" / "updates.json").read_text())
        entry = doc["addons"]["canvas-bridge@vibe-herald.onlycs"]["updates"][0]
        self.assertEqual(entry["version"], "1.372.4")
        # the unsigned ones it supersedes are gone, the signed one is latest
        self.assertEqual(gh.tags(), ["canvas-bridge-v1.372.4"])
        self.assertEqual(gh.latest(), ["canvas-bridge-v1.372.4"])

    def test_a_pending_version_is_left_alone(self):
        gh = FakeGh([{"tagName": "canvas-bridge-v1.372.4-unsigned", "isPrerelease": True}])
        self.status = {"1.372.4": "unreviewed"}
        self.assertEqual(self.run_collect(gh), ["1.372.4: unreviewed"])
        self.assertEqual(gh.tags(), ["canvas-bridge-v1.372.4-unsigned"])
        self.assertEqual(self.downloads, [])

    def test_an_older_approval_still_publishes_when_the_newest_waits(self):
        gh = FakeGh([{"tagName": "canvas-bridge-v1.371.3-unsigned", "isPrerelease": True},
                     {"tagName": "canvas-bridge-v1.372.4-unsigned", "isPrerelease": True}])
        self.status = {"1.372.4": "unreviewed", "1.371.3": "public"}
        self.run_collect(gh)
        self.assertEqual(gh.tags(), ["canvas-bridge-v1.371.3", "canvas-bridge-v1.372.4-unsigned"])

    def test_a_rejection_is_marked(self):
        gh = FakeGh([{"tagName": "canvas-bridge-v1.372.4-unsigned", "isPrerelease": True}])
        self.status = {"1.372.4": "disabled"}
        self.run_collect(gh)
        edit = next(c for c in gh.calls if c[:2] == ("release", "edit"))
        self.assertIn("UNSIGNED: rejected by Mozilla", edit[-1])

    def test_nothing_older_than_the_signed_latest_is_collected_and_latest_is_repaired(self):
        gh = FakeGh([{"tagName": "canvas-bridge-v1.380.9", "isLatest": False},
                     {"tagName": "canvas-bridge-v1.375.5", "isLatest": True},
                     {"tagName": "canvas-bridge-v1.378.7-unsigned", "isPrerelease": True}])
        self.status = {"1.378.7": "public"}
        self.run_collect(gh)
        self.assertEqual(self.downloads, [])
        self.assertEqual(gh.latest(), ["canvas-bridge-v1.380.9"])
        self.assertNotIn("canvas-bridge-v1.378.7-unsigned", gh.tags())

    def test_a_file_that_is_not_signed_or_not_this_add_on_is_refused(self):
        for kw in ({"signed": False}, {"gecko_id": "other@example"}):
            xpi = fake_xpi(self.dir / "x.xpi", "1.372.4", **kw)
            with self.assertRaises(SystemExit):
                er.check_signed(xpi, "1.372.4")
        xpi = fake_xpi(self.dir / "x.xpi", "1.372.4")
        with self.assertRaises(SystemExit):
            er.check_signed(xpi, "1.372.5")
        er.check_signed(xpi, "1.372.4")


class Amo(unittest.TestCase):
    def test_jwt_is_hs256_with_a_short_life(self):
        import base64
        import hmac
        token = er.amo_jwt("user:123", "s3cret", now=1000)
        head, body, sig = token.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(head))), {"alg": "HS256", "typ": "JWT"})
        claims = json.loads(base64.urlsafe_b64decode(pad(body)))
        self.assertEqual((claims["iss"], claims["iat"], claims["exp"]), ("user:123", 1000, 1300))
        self.assertTrue(claims["jti"])
        want = hmac.new(b"s3cret", f"{head}.{body}".encode(), hashlib.sha256).digest()
        self.assertEqual(base64.urlsafe_b64decode(pad(sig)), want)

    def test_version_lookup_uses_the_v_prefix_and_404_means_none(self):
        import io
        import urllib.error
        seen = []

        def opener(req, timeout):
            seen.append(req)
            if "1.999.1" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b""))
            return io.BytesIO(b'{"file": {"status": "public", "url": "u"}}')
        self.assertEqual(er.amo_version("1.372.4", "k", "s", opener=opener)["file"]["status"], "public")
        self.assertEqual(seen[0].full_url, "https://addons.mozilla.org/api/v5/addons/addon/"
                                           "canvas-bridge@vibe-herald.onlycs/versions/v1.372.4/")
        self.assertTrue(seen[0].get_header("Authorization").startswith("JWT "))
        self.assertIsNone(er.amo_version("1.999.1", "k", "s", opener=opener))


if __name__ == "__main__":
    unittest.main()
