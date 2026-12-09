"""browse_login: filling a credential into a page without it coming back out.

The pure parts (hosts, scrubbing) always run. The page parts need Playwright
and a Chromium (CI installs both); they are skipped where neither runs.
"""
import asyncio
import base64
import hashlib
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald import browse_daemon, browse_login, config, safety  # noqa: E402

try:
    from playwright.async_api import async_playwright
except ImportError:                                           # noqa: BLE001
    async_playwright = None


class Hosts(unittest.TestCase):
    def test_site_of(self):
        self.assertEqual(browse_login.site_of("login.github.com"), "github.com")
        self.assertEqual(browse_login.site_of("www.bbc.co.uk"), "bbc.co.uk")
        self.assertEqual(browse_login.site_of("someone.github.io"), "someone.github.io")
        self.assertEqual(browse_login.site_of("localhost"), "localhost")
        self.assertEqual(browse_login.site_of("10.0.0.5"), "10.0.0.5")

    def test_host_ok(self):
        ok = browse_login.host_ok
        self.assertTrue(ok("https://accounts.example.com/login", ["example.com"]))
        self.assertTrue(ok("https://example.com/", ["example.com"]))
        self.assertFalse(ok("https://example.com.evil.net/", ["example.com"]))
        self.assertFalse(ok("https://notexample.com/", ["example.com"]))
        self.assertFalse(ok("http://example.com/", ["example.com"]), "plain http never gets a credential")
        self.assertTrue(ok("http://localhost:8080/", ["localhost"]))
        self.assertTrue(ok("https://a.example.com/", ["=a.example.com"]))
        self.assertFalse(ok("https://b.example.com/", ["=a.example.com"]))
        self.assertFalse(ok("about:blank", ["example.com"]))


class Scrub(unittest.TestCase):
    def test_every_encoding_goes(self):
        v = 'p@ss w"rd&1'
        text = (f"raw {v} | url {urllib.parse.quote(v, safe='')} | plus {urllib.parse.quote_plus(v)} "
                f"| json {json.dumps(v)} | html p@ss w&quot;rd&amp;1")
        out = browse_login.scrub(text, [v])
        self.assertNotIn("p@ss", out)
        self.assertEqual(out.count("[secret]"), 5)

    def test_short_values_are_not_held(self):
        s = browse_login.Secrets()
        s.add("abc", "123456")
        self.assertEqual(s.live(), ["123456"])
        self.assertEqual(s.scrub("code 123456"), "code [secret]")

    def test_expiry(self):
        s = browse_login.Secrets()
        s.add("hunter22", seconds=-1)
        self.assertEqual(s.live(), [])

    def test_nested_replies(self):
        out = browse_login.scrub_all({"out": "x hunter22", "data": {"l": ["hunter22"]}, "n": 3}, ["hunter22"])
        self.assertEqual(out, {"out": "x [secret]", "data": {"l": ["[secret]"]}, "n": 3})


class DaemonReplies(unittest.IsolatedAsyncioTestCase):
    async def test_every_reply_is_scrubbed(self):
        d = browse_daemon.Daemon()
        d.secrets.add("hunter22")

        async def fake(_req):
            return {"ok": False, "out": "TimeoutError: fill('hunter22') failed"}
        d._handle = fake
        resp = await d.handle({"cmd": "x"})
        self.assertNotIn("hunter22", json.dumps(resp))

    async def test_sealed_tab_refuses_reads(self):
        d = browse_daemon.Daemon()
        st = mock.Mock(tab="abc123", page=object())
        with mock.patch.object(browse_login, "sealed", mock.AsyncMock(return_value=True)):
            with self.assertRaises(browse_daemon.Refused) as caught:
                await d.refuse_sealed(st)
        self.assertIn("herald browse unseal abc123", str(caught.exception))
        with mock.patch.object(browse_login, "sealed", mock.AsyncMock(return_value=False)):
            await d.refuse_sealed(st)


class Guard(unittest.TestCase):
    def settings(self):
        return safety.Settings(secret_paths=["/h/.herald/bitwarden/cli", "/h/.herald/browser/sessions"],
                               secret_programs=["bw"], secret_endpoints=["127.0.0.1:9333", "localhost:9333"])

    def blocked(self, cmd):
        return [f.rule for f in safety.check_bash(cmd, "/tmp", self.settings())]

    def test_bw_and_devtools_and_stores(self):
        self.assertIn("secrets", self.blocked("bw list items"))
        self.assertIn("secrets", self.blocked("BITWARDENCLI_APPDATA_DIR=/x /usr/local/bin/bw get item 1"))
        self.assertIn("secrets", self.blocked("curl -s http://127.0.0.1:9333/json"))
        self.assertIn("secrets", self.blocked("python3 -c 'connect(\"ws://localhost:9333/devtools\")'"))
        self.assertIn("secrets", self.blocked("cat /h/.herald/browser/sessions/github.com--1.json"))
        self.assertEqual(self.blocked("herald bitwarden find github"), [])
        self.assertEqual(self.blocked("curl -s http://127.0.0.1:93330/"), [])

    def test_defaults_carry_them(self):
        d = json.loads((pathlib.Path(__file__).resolve().parents[1] / "config" / "defaults.json").read_text())
        self.assertIn("bw", d["safety"]["secret_programs"])
        self.assertIn("127.0.0.1:9333", d["safety"]["secret_endpoints"])
        self.assertIn("$HERALD_HOME/bitwarden/cli", d["safety"]["secret_paths"])


# --- in a real browser -------------------------------------------------------------

LOGIN = """<!doctype html><html><body>
<form id=f action="/session" method=post>
  <label for=u>Email</label><input id=u name=login type=email autocomplete=username>
  <label for=p>Password</label><input id=p name=password type=password autocomplete=current-password>
  <label><input type=checkbox name=remember id=r> Keep me signed in</label>
  <button type=submit>Sign in</button>
</form>
<input type=search name=q placeholder=Search>
</body></html>"""

HOLD = LOGIN.replace('<form id=f action="/session" method=post>', '<form id=f onsubmit="return false">')

SIGNUP = """<!doctype html><form><input name=email type=email autocomplete=username>
<input name=pw type=password autocomplete=new-password><input name=pw2 type=password autocomplete=new-password>
<button>Create account</button></form>"""

BOXES = """<!doctype html><form onsubmit="window.code=[...document.querySelectorAll('input')].map(i=>i.value).join('');return false">
<p>Enter the 6-digit code from your authenticator</p>""" + "".join(
    f'<input maxlength=1 inputmode=numeric name=d{i}>' for i in range(6)) + "<button>Verify</button></form>"

PASSKEY = """<!doctype html><button id=b onclick="go()">Sign in with a passkey</button><script>
async function go(){ try {
  const c = await navigator.credentials.get({publicKey: {challenge: new TextEncoder().encode('challenge-123'),
    rpId: 'example.test', userVerification: 'preferred', timeout: 8000}});
  const b = x => btoa(String.fromCharCode(...new Uint8Array(x)));
  window.result = {id: b(c.rawId), ad: b(c.response.authenticatorData), cd: b(c.response.clientDataJSON),
                   sig: b(c.response.signature), uh: c.response.userHandle ? b(c.response.userHandle) : null};
} catch (e) { window.result = {error: e.name}; } }
</script>"""


def _chromium_candidates():
    yield None                                            # Playwright's own
    for name in ("chromium", "chromium-browser", "google-chrome"):
        if shutil.which(name):
            yield shutil.which(name)


@unittest.skipIf(async_playwright is None, "Playwright is not installed")
class InBrowser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.browser = None
        for exe in _chromium_candidates():
            try:
                self.browser = await self.pw.chromium.launch(executable_path=exe, args=["--no-sandbox"])
                break
            except Exception:                             # noqa: BLE001
                continue
        if self.browser is None:
            await self.pw.stop()
            self.skipTest("no Chromium that Playwright can start")
        self.ctx = await self.browser.new_context()
        self.page = await self.ctx.new_page()
        self.posted = []

        async def serve(route):
            req = route.request
            path = urllib.parse.urlsplit(req.url).path
            if req.method == "POST":
                self.posted.append(urllib.parse.parse_qs(req.post_data or ""))
                await route.fulfill(status=200, body="<h1>Welcome back</h1>", content_type="text/html",
                                    headers={"Set-Cookie": "sid=abc123; Path=/; Secure; HttpOnly"})
                return
            body = {"/": LOGIN, "/hold": HOLD, "/signup": SIGNUP, "/code": BOXES, "/passkey": PASSKEY}.get(path, "<p>nothing</p>")
            await route.fulfill(body=body, content_type="text/html")
        await self.ctx.route("https://*.example.test/**", serve)
        await self.ctx.route("https://example.test/**", serve)

    async def asyncTearDown(self):
        if self.browser:
            await self.browser.close()
        await self.pw.stop()

    async def test_scan_fill_submit(self):
        await self.page.goto("https://login.example.test/")
        s = await browse_login.scan(self.page, ["example.test"])
        self.assertTrue(s["username"] and s["password"] and s["remember"])
        self.assertFalse(s["otp"])
        got = await browse_login.fill(self.page, ["example.test"],
                                      {"username": "me@x.test", "password": "hunter2-Secret"})
        self.assertEqual(got["filled"], ["username", "password", "remember"])
        self.assertEqual(got["submitted"], "button")
        await self.page.wait_for_load_state()
        self.assertEqual(self.posted[0]["login"], ["me@x.test"])
        self.assertEqual(self.posted[0]["password"], ["hunter2-Secret"])
        self.assertEqual(self.posted[0]["remember"], ["on"])
        self.assertNotIn("q", self.posted[0])

    async def test_filled_fields_are_sealed_until_emptied(self):
        await self.page.goto("https://login.example.test/hold")
        await browse_login.fill(self.page, ["example.test"], {"password": "hunter2-Secret"}, submit=False)
        self.assertTrue(await browse_login.sealed(self.page))
        html = await self.page.content()
        self.assertNotIn("hunter2-Secret", html)
        self.assertEqual(await browse_login.clear(self.page), 1)
        self.assertFalse(await browse_login.sealed(self.page))
        self.assertEqual(await self.page.eval_on_selector("#p", "e => e.value"), "")

    async def test_other_sites_and_signups_get_nothing(self):
        await self.page.goto("https://login.example.test/")
        with self.assertRaises(browse_login.FillError):
            await browse_login.fill(self.page, ["other.test"], {"password": "x1234567"})
        await self.page.goto("https://login.example.test/signup")
        got = await browse_login.fill(self.page, ["example.test"], {"username": "a@b.c", "password": "x1234567"})
        self.assertEqual(got["filled"], [])
        self.assertEqual(await self.page.eval_on_selector("[name=pw]", "e => e.value"), "")

    async def test_code_boxes(self):
        await self.page.goto("https://login.example.test/code")
        s = await browse_login.scan(self.page, ["example.test"])
        self.assertTrue(s["otp"])
        self.assertEqual(s["otp_boxes"], 6)
        got = await browse_login.fill(self.page, ["example.test"], {"otp": "042917"})
        self.assertEqual(got["filled"], ["otp"])
        self.assertEqual(await self.page.evaluate("window.code"), "042917")
        style = await self.page.eval_on_selector("[name=d0]", "e => e.style.getPropertyValue('-webkit-text-security')")
        self.assertEqual(style, "disc")

    async def test_passkey_signs_with_counter_zero(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        pkcs8 = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption())
        cid = os.urandom(16)
        await self.page.goto("https://example.test/passkey")
        auth = await browse_login.Authenticator.install(self.page, [{
            "credentialId": base64.b64encode(cid).decode(), "rpId": "example.test",
            "privateKey": base64.b64encode(pkcs8).decode(), "userHandle": base64.b64encode(b"user-1").decode(),
            "signCount": browse_login.WRAP_TO_ZERO, "resident": True}], ttl=60)
        try:
            self.assertEqual(await browse_login.click_passkey(self.page, ["example.test"]), "example.test")
            await self.page.wait_for_function("window.result", timeout=10000)
            r = await self.page.evaluate("window.result")
            self.assertNotIn("error", r)
            ad, cd, sig = (base64.b64decode(r[k]) for k in ("ad", "cd", "sig"))
            self.assertEqual(base64.b64decode(r["id"]), cid)
            self.assertEqual(ad[:32], hashlib.sha256(b"example.test").digest())
            self.assertEqual(int.from_bytes(ad[33:37], "big"), 0, "the site must see counter 0, as from Bitwarden")
            self.assertTrue(ad[32] & 0x01 and ad[32] & 0x04, "user present and verified")
            key.public_key().verify(sig, ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
            self.assertEqual(json.loads(cd)["origin"], "https://example.test")
            self.assertEqual(auth.asserted, 1)
            counts = await auth.counts()
            self.assertEqual(counts[0]["signCount"], 0)
            self.assertNotIn("privateKey", json.dumps(counts))
        finally:
            await auth.remove()
        await self.page.evaluate("window.result = null")
        await self.page.click("#b")
        await self.page.wait_for_function("window.result", timeout=20000)
        # Gone: no authenticator answers. Which error says so depends on the
        # build (NotAllowedError here, NotSupportedError in CI's headless shell).
        self.assertIn((await self.page.evaluate("window.result")).get("error"),
                      ("NotAllowedError", "NotSupportedError"), "after removal the passkey is gone")

    async def test_site_session_round_trip(self):
        home = pathlib.Path(tempfile.mkdtemp())
        with mock.patch.object(config, "HOME", home):
            await self.page.goto("https://login.example.test/")
            await browse_login.fill(self.page, ["example.test"], {"username": "a@x.test", "password": "pw-123456"})
            await self.page.wait_for_load_state()
            saved = await browse_login.save_session(self.ctx, "example.test--abcd1234", ["https://login.example.test/"])
            self.assertEqual(saved["cookies"], 1)
            path = home / "browser" / "sessions" / "example.test--abcd1234.json"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            await self.ctx.clear_cookies()
            back = await browse_login.restore_session(self.ctx, "example.test--abcd1234")
            self.assertEqual(back["restored"], 1)
            names = [c["name"] for c in await self.ctx.cookies(["https://login.example.test/"])]
            self.assertEqual(names, ["sid"])
            again = await browse_login.restore_session(self.ctx, "example.test--abcd1234")
            self.assertEqual(again["restored"], 0)
            self.assertEqual(browse_login.session_status()[0]["name"], "example.test--abcd1234")
            with self.assertRaises(ValueError):
                browse_login.session_path("../x")


if __name__ == "__main__":
    unittest.main()
