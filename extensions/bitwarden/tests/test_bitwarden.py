"""The bitwarden extension, offline: a fake `bw` (tests/fakebw) for the vault,
and for logins a real Chromium driven through the browse daemon's own command
handlers against a fake multi-step site (username, password, one-time code,
passkey). Browser tests skip where Playwright or Chromium is missing."""
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
from unittest import mock

HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[3] / "lib"))
sys.path.insert(0, str(HERE.parents[1] / "lib"))
from herald import browse_daemon, browse_login, config, red  # noqa: E402
import bitwarden_cli  # noqa: E402
import bitwarden_login as bl  # noqa: E402
import bitwarden_vault as vault  # noqa: E402

FAKEBW = str(HERE.parent / "fakebw")
SERVER = "https://vault.example.test"
MASTER = "correct horse battery staple 1!"
PASSWORD = "Tr0ub4dor&3-xyz"
TOTP_SECRET = "JBSWY3DPEHPK3PXP"
API_TOKEN = "tok_live_abcdef1234567890"
NOTE = "recovery codes: 1111-2222-3333"
ITEM_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CRED_UUID = "6c2b8e7a-1f0e-4b5e-9a7c-3d2e1f0a9b8c"


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def make_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    return key, key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption())


KEY, PKCS8 = make_key()


def fixture() -> dict:
    return {
        "server": SERVER, "email": "owner@example.test", "client_id": "user.1234", "client_secret": "s3cr3t-api",
        "master_password": MASTER,
        "folders": [{"id": "f1", "name": "Work"}],
        "items": [
            {"object": "item", "id": ITEM_ID, "type": 1, "name": "Example", "folderId": "f1",
             "notes": NOTE, "favorite": True, "revisionDate": "2026-12-01T00:00:00Z",
             "fields": [{"name": "api token", "value": API_TOKEN, "type": 1}],
             "login": {"username": "owner@example.test", "password": PASSWORD,
                       "totp": f"otpauth://totp/Example:owner?secret={TOTP_SECRET}&issuer=Example",
                       "uris": [{"uri": "https://login.example.test/", "match": None}],
                       "fido2Credentials": [{
                           "credentialId": CRED_UUID, "keyType": "public-key", "keyAlgorithm": "ECDSA",
                           "keyCurve": "P-256", "keyValue": _b64url(PKCS8), "rpId": "example.test",
                           "userHandle": _b64url(b"user-handle-1"), "userName": "owner", "counter": "0",
                           "rpName": "Example", "userDisplayName": "Owner", "discoverable": "true",
                           "creationDate": "2026-01-01T00:00:00Z"}]}},
            {"object": "item", "id": "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed", "type": 2, "name": "Recovery codes",
             "notes": NOTE, "login": None},
            {"object": "item", "id": "6ec0bd7f-11c0-43da-975e-2a8ad9ebae0b", "type": 1, "name": "Other",
             "login": {"username": "someone", "password": "other-pass-77",
                       "uris": [{"uri": "other.test", "match": 1}]}},
            {"object": "item", "id": "a3bb189e-8bf9-3888-9912-ace4e6543002", "type": 1, "name": "Gone",
             "deletedDate": "2026-11-01T00:00:00Z", "login": {"username": "x", "password": "deleted-pw-1"}},
        ],
    }


SECRET_VALUES = [MASTER, PASSWORD, TOTP_SECRET, API_TOKEN, NOTE, "s3cr3t-api", _b64url(PKCS8), "other-pass-77"]


class Env(unittest.TestCase):
    """A data directory with the fake vault, and the settings and secrets."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.data = self.tmp / "bw"
        (self.data / "cli").mkdir(parents=True)
        (self.data / "cli" / "fake-vault.json").write_text(json.dumps(fixture()))
        settings = {"bitwarden.server_url": SERVER, "bitwarden.cli": FAKEBW, "bitwarden.data_dir": str(self.data),
                    "bitwarden.grant_minutes": 15}
        secrets = {"bitwarden.client_id": "user.1234", "bitwarden.client_secret": "s3cr3t-api",
                   "bitwarden.master_password": MASTER}
        real_get = config.get
        self.patches = [
            mock.patch.object(config, "get", side_effect=lambda k, d=None: settings.get(k, real_get(k, d))),
            mock.patch.object(config, "secret", side_effect=lambda k, d=None: secrets.get(k, d)),
            mock.patch.object(config, "HOME", self.tmp),
        ]
        for p in self.patches:
            p.start()
        self.secrets = secrets

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def calls(self) -> list[dict]:
        path = self.data / "cli" / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Vault(Env):
    def test_index_has_names_sites_usernames_and_no_value(self):
        data = vault.refresh_index()
        text = vault.index_path().read_text()
        for v in SECRET_VALUES:
            self.assertNotIn(v, text)
        self.assertEqual(vault.index_path().stat().st_mode & 0o777, 0o600)
        names = [r["name"] for r in data["items"]]
        self.assertEqual(names, ["Example", "Other", "Recovery codes"], "deleted items are left out")
        ex = vault.get("Example")
        self.assertEqual(ex["username"], "owner@example.test")
        self.assertEqual(ex["folder"], "Work")
        self.assertTrue(ex["password"] and ex["totp"] and ex["notes"])
        self.assertEqual(ex["fields"], ["api token"])
        self.assertEqual(ex["passkeys"], [{"rpId": "example.test", "userName": "owner", "discoverable": True}])

    def test_bw_is_locked_after_and_never_written(self):
        vault.refresh_index()
        calls = self.calls()
        self.assertFalse([c for c in calls if "write_attempt" in c])
        self.assertFalse([c for c in calls if "--session" in c.get("argv", [])])
        subs = [c["argv"][0] for c in calls]
        self.assertEqual(subs[-1], "lock")
        self.assertIn("login", subs)
        self.assertEqual(vault.status()["status"], "locked")
        unlock = next(c for c in calls if c["argv"][0] == "unlock")
        self.assertIn("BW_PASSWORD", unlock["env"])
        self.assertNotIn(MASTER, json.dumps(calls))
        # Logged in once: the next use only unlocks.
        before = len(self.calls())
        vault.refresh_index()
        self.assertNotIn("login", [c["argv"][0] for c in self.calls()[before:]])

    def test_writes_are_refused_before_bw_runs(self):
        for args in (["create", "item", "e30="], ["edit", "item", ITEM_ID], ["delete", "item", ITEM_ID],
                     ["restore", "item", ITEM_ID], ["get", "password", ITEM_ID], ["list", "send"],
                     ["config", "foo"], ["send", "x"], ["import", "a", "b"], ["move", "a", "b"]):
            with self.assertRaises(vault.VaultError):
                vault._run(args)
        self.assertEqual(self.calls(), [])

    def test_a_wrong_password_says_so_without_it(self):
        self.secrets["bitwarden.master_password"] = "wrong-master-pw"
        with self.assertRaises(vault.VaultError) as caught:
            vault.refresh_index()
        self.assertIn("master password was refused", str(caught.exception))
        self.assertNotIn("wrong-master-pw", str(caught.exception))

    def test_server_change_logs_out_and_back_in(self):
        vault.refresh_index()
        st = json.loads((self.data / "cli" / "fake-state.json").read_text())
        self.assertEqual(st["server"], SERVER)

    def test_missing_setup_is_named(self):
        self.secrets.pop("bitwarden.master_password")
        self.assertEqual(vault.missing(), ["secret bitwarden.master_password"])


class Codes(unittest.TestCase):
    def test_rfc6238_vectors(self):
        sha1 = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(vault.totp(f"otpauth://totp/x?secret={sha1}&digits=8", at=59)[0], "94287082")
        self.assertEqual(vault.totp(f"otpauth://totp/x?secret={sha1}&digits=8", at=1111111109)[0], "07081804")
        sha256 = base64.b32encode(b"12345678901234567890123456789012").decode()
        self.assertEqual(vault.totp(f"otpauth://totp/x?secret={sha256}&digits=8&algorithm=SHA256", at=59)[0],
                         "46119246")
        self.assertEqual(vault.totp(sha1.lower(), at=59), ("287082", 1))

    def test_steam(self):
        code, _ = vault.totp("steam://" + TOTP_SECRET, at=0)
        self.assertEqual(len(code), 5)
        self.assertTrue(set(code) <= set(vault.STEAM))

    def test_bad_secret(self):
        with self.assertRaises(vault.VaultError):
            vault.totp("not base32 !!!")


class Uris(unittest.TestCase):
    def test_match_kinds(self):
        m = vault.uri_matches
        self.assertTrue(m({"uri": "https://github.com/login"}, "https://gist.github.com/x"))
        self.assertFalse(m({"uri": "github.com"}, "https://github.com.evil.io/"))
        self.assertTrue(m({"uri": "https://a.b.com", "match": 1}, "https://a.b.com/x"))
        self.assertFalse(m({"uri": "https://a.b.com", "match": 1}, "https://c.b.com/x"))
        self.assertTrue(m({"uri": "https://b.com/app", "match": 2}, "https://b.com/app/login"))
        self.assertFalse(m({"uri": "https://b.com/app", "match": 3}, "https://b.com/app/login"))
        self.assertTrue(m({"uri": r"^https://(www\.)?b\.com/", "match": 4}, "https://www.b.com/"))
        self.assertFalse(m({"uri": "https://b.com", "match": 5}, "https://b.com/"))

    def test_hosts(self):
        row = {"uris": [{"uri": "https://login.example.com/", "match": None}, {"uri": "a.other.org", "match": 1},
                        {"uri": "androidapp://com.x", "match": None}, {"uri": "x", "match": 5}]}
        self.assertEqual(vault.hosts(row), ["=a.other.org", "example.com"])


class Passkeys(Env):
    def test_conversion(self):
        item = fixture()["items"][0]
        got = vault.passkeys(item, "login.example.test")
        self.assertEqual(len(got), 1)
        c = got[0]
        self.assertEqual(base64.b64decode(c["credentialId"]), uuid.UUID(CRED_UUID).bytes)
        self.assertEqual(base64.b64decode(c["privateKey"]), PKCS8)
        self.assertEqual(base64.b64decode(c["userHandle"]), b"user-handle-1")
        self.assertEqual(c["signCount"], browse_login.WRAP_TO_ZERO, "a counter of 0 stays 0 at the site")
        self.assertTrue(c["resident"])
        self.assertEqual(vault.passkeys(item, "example.org"), [])

    def test_counters_that_move(self):
        item = json.loads(json.dumps(fixture()["items"][0]))
        cred = item["login"]["fido2Credentials"][0]
        cred["counter"] = "7"
        cred["credentialId"] = "b64." + _b64url(b"\x01\x02\x03")
        self.assertEqual(vault.passkeys(item, "example.test")[0]["signCount"], 7)
        cid = hashlib.sha256(b"\x01\x02\x03").hexdigest()[:32]
        vault.note_counts([{"id": cid, "signCount": 8}])
        self.assertEqual(vault.passkeys(item, "example.test")[0]["signCount"], 8)
        vault.note_counts([{"id": cid, "signCount": 3}])
        self.assertEqual(vault.passkeys(item, "example.test")[0]["signCount"], 8, "never backwards")


class Cards(Env):
    def setUp(self):
        super().setUp()
        vault.refresh_index()

    def test_login_card_comes_from_the_index(self):
        text = bl.render_login({"item": ITEM_ID, "tab": "abc123", "site": "login.example.test",
                                "reason": "download the November invoice"})
        for want in ("Example", "owner@example.test", "login.example.test (tab abc123)",
                     "passkey (example.test) and one-time code", "download the November invoice"):
            self.assertIn(want, text)
        for v in SECRET_VALUES:
            self.assertNotIn(v, text)

    def test_login_card_refuses_a_site_the_item_does_not_have(self):
        with self.assertRaises(ValueError):
            bl.render_login({"item": ITEM_ID, "tab": "abc123", "site": "example.test.evil.net", "reason": "x"})
        with self.assertRaises(ValueError):
            bl.render_login({"item": ITEM_ID, "tab": "nope", "site": "login.example.test", "reason": "x"})
        with self.assertRaises(ValueError):
            bl.render_login({"item": ITEM_ID, "tab": "abc123", "site": "login.example.test", "reason": " "})

    def test_prepare_checks_the_tab_is_on_the_site(self):
        with mock.patch.object(bl, "tab_url", return_value="https://phish.test/login"):
            with self.assertRaises(ValueError) as caught:
                bl.prepare_login("Example", "abc123", "why")
        self.assertIn("phish.test", str(caught.exception))
        with mock.patch.object(bl, "tab_url", return_value="https://login.example.test/x"):
            p = bl.prepare_login("Example", "ABC123", "why")
        self.assertEqual(p, {"item": ITEM_ID, "tab": "abc123", "site": "login.example.test", "reason": "why"})

    def test_use_card(self):
        p = {"item": ITEM_ID, "field": "field:api token", "env": "API_TOKEN", "command": "deploy --prod",
             "reason": "deploy"}
        text = bl.render_use(p)
        self.assertIn("the field api token, in the environment variable $API_TOKEN", text)
        self.assertIn("Command: deploy --prod", text)
        self.assertNotIn(API_TOKEN, text)
        for bad in ("PATH", "LD_PRELOAD", "HERALD_X", "BW_SESSION", "lower", "PYTHONPATH"):
            with self.assertRaises(ValueError):
                bl.render_use(dict(p, env=bad))
        with self.assertRaises(ValueError):
            bl.render_use(dict(p, field="field:nope"))
        with self.assertRaises(ValueError):
            bl.render_use(dict(p, command=""))

    def test_performers_refuse_without_a_tap(self):
        with self.assertRaises(PermissionError):
            bl.perform_login({"item": ITEM_ID, "tab": "abc123", "site": "login.example.test", "reason": "x"})
        with self.assertRaises(PermissionError):
            bl.perform_use({"item": ITEM_ID, "field": "password", "env": "PW", "command": "true", "reason": "x"})
        self.assertEqual(set(_ext_kinds()), {"bitwarden.login", "bitwarden.use"})

    def test_use_gives_the_value_and_takes_it_out_of_the_output(self):
        token = red._ACTING.set(99)
        out = []
        try:
            with mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
                summary, ref = bl.perform_use({
                    "item": ITEM_ID, "field": "field:api token", "deliver": "env", "env": "API_TOKEN",
                    "command": [sys.executable, "-c",
                                "import os, urllib.parse as u; t = os.environ['API_TOKEN']; "
                                "print('len', len(t)); print(t); print(u.quote(t))"],
                    "reason": "test"})
                summary2, _ = bl.perform_use({
                    "item": ITEM_ID, "field": "notes", "deliver": "stdin",
                    "command": [sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"],
                    "reason": "test"})
        finally:
            red._ACTING.reset(token)
        printed = "\n".join(out)
        self.assertIn(f"len {len(API_TOKEN)}", printed)
        self.assertNotIn(API_TOKEN, printed)
        self.assertIn("[secret]", printed)
        self.assertIn("exit 0", summary)
        self.assertNotIn(API_TOKEN, summary + ref)
        self.assertNotIn(NOTE, printed + summary2)
        self.assertEqual(self.calls()[-1]["argv"][0], "lock")

    def test_coverage(self):
        cov = bitwarden_cli.coverage(vault.load_index()["items"])
        self.assertEqual([e["name"] for e in cov["passkey"]], ["Example"])
        self.assertEqual(cov["passkey"][0]["rp_ids"], ["example.test"])
        self.assertEqual([e["name"] for e in cov["totp"]], ["Example"])
        self.assertEqual([e["name"] for e in cov["device"]], ["Other"])
        self.assertEqual(cov["device"][0]["sites"], ["other.test"])


def _ext_kinds():
    import importlib.util
    spec = importlib.util.spec_from_file_location("bw_red_test", HERE.parents[1] / "red.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.KINDS


class Grant(Env):
    def setUp(self):
        super().setUp()
        vault.refresh_index()
        self.row = {"id": 5, "kind": "bitwarden.login", "state": "done",
                    "decided_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
                    "payload": json.dumps({"item": ITEM_ID, "tab": "abc123", "site": "login.example.test"})}

    def check(self, row, tab="abc123", recorded=True):
        con = mock.MagicMock()
        con.execute.return_value.fetchone.return_value = (1,) if recorded else None
        session = contextlib.nullcontext(con)
        with mock.patch.object(bl.approvals, "get", return_value=row), \
                mock.patch.object(bl.db, "session", return_value=session):
            return bl.grant(5, tab)

    def test_live_grant(self):
        self.assertEqual(self.check(self.row)["item"], ITEM_ID)

    def test_refusals(self):
        for row, tab, rec in ((dict(self.row, kind="bitwarden.use"), "abc123", True),
                              (dict(self.row, state="approved"), "abc123", True),
                              (self.row, "ffffff", True),
                              (dict(self.row, decided_at="2026-01-01T00:00:00+00:00"), "abc123", True),
                              (self.row, "abc123", False)):
            with self.assertRaises(PermissionError):
                self.check(row, tab, rec)


# --- a whole login, in a real browser ------------------------------------------

SITE_LOGIN = """<!doctype html><title>Sign in</title>
<form id=f1 onsubmit="next(event)"><label for=u>Email or username</label>
  <input id=u name=username autocomplete=username><button type=submit>Next</button></form>
<form id=f2 method=post action="/session" style="display:none"><input type=hidden name=username id=hu>
  <label for=p>Password</label><input id=p name=password type=password>
  <label><input type=checkbox name=trust> Remember this device</label><button type=submit>Sign in</button></form>
__ALERT__
<script>function next(e){ e.preventDefault(); hu.value = u.value; f1.style.display = 'none'; f2.style.display = 'block'; }</script>"""

SITE_OTP = """<!doctype html><title>Two-step</title><form method=post action="/otp">
<label for=c>Enter the code from your authenticator app</label>
<input id=c name=code autocomplete=one-time-code inputmode=numeric><button>Verify</button></form>"""

SITE_PASSKEY = """<!doctype html><title>Security key</title><p>Use your passkey to finish signing in.</p>
<script>(async () => {
  const id = Uint8Array.from(atob('__CID__'), c => c.charCodeAt(0));
  const c = await navigator.credentials.get({publicKey: {challenge: new TextEncoder().encode('ch-42'),
     rpId: 'example.test', allowCredentials: [{type: 'public-key', id}], timeout: 10000}});
  const b = x => btoa(String.fromCharCode(...new Uint8Array(x)));
  await fetch('/webauthn', {method: 'POST', body: JSON.stringify({ad: b(c.response.authenticatorData),
     cd: b(c.response.clientDataJSON), sig: b(c.response.signature)})});
  location.href = '/home';
})();</script>"""


def _chromium():
    yield None
    for name in ("chromium", "chromium-browser", "google-chrome"):
        if shutil.which(name):
            yield shutil.which(name)


class Browser:
    """A Chromium page on an event loop of its own, and the real browse
    daemon's command handlers pointed at it."""

    def __init__(self, test):
        from playwright.async_api import async_playwright
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.test, self.seen = test, {"posts": [], "webauthn": []}

        async def start():
            self.pw = await async_playwright().start()
            self.browser = None
            for exe in _chromium():
                try:
                    self.browser = await self.pw.chromium.launch(executable_path=exe, args=["--no-sandbox"])
                    break
                except Exception:                     # noqa: BLE001
                    continue
            if self.browser is None:
                return False
            self.ctx = await self.browser.new_context()
            self.page = await self.ctx.new_page()
            await self.ctx.route("https://login.example.test/**", self.serve)
            self.daemon = browse_daemon.Daemon()
            self.tab = browse_daemon.Tab("default", "abc123", "T" * 32, self.page, "test")

            @contextlib.asynccontextmanager
            async def using(_req, mutates=False):
                yield self.tab
            self.daemon.using = using

            async def conn(_ws):
                return mock.Mock(ctx=self.ctx)
            self.daemon.conn = conn
            return True
        self.ok = self.run(start())

    def run(self, coro, timeout=120):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def serve(self, route):
        req = route.request
        path = urllib.parse.urlsplit(req.url).path
        html = lambda b: route.fulfill(body=b, content_type="text/html")  # noqa: E731
        if req.method == "POST":
            if path == "/webauthn":
                self.seen["webauthn"].append(json.loads(req.post_data))
                return await route.fulfill(body="ok", headers={"Set-Cookie": "sid=s-1; Path=/; Secure; HttpOnly"})
            form = {k: v[0] for k, v in urllib.parse.parse_qs(req.post_data or "").items()}
            self.seen["posts"].append((path, form))
            if path == "/session":
                if form.get("username") == "owner@example.test" and form.get("password") == PASSWORD:
                    return await html(SITE_OTP)
                return await html(SITE_LOGIN.replace("__ALERT__", "<p role=alert>Wrong password.</p>"))
            if path == "/otp":
                now = time.time()
                if form.get("code") in {vault.totp(TOTP_SECRET, at=now + d)[0] for d in (-30, 0, 30)}:
                    return await html(SITE_PASSKEY.replace("__CID__", base64.b64encode(uuid.UUID(CRED_UUID).bytes).decode()))
                return await html(SITE_OTP)
        if path == "/code":
            return await html(SITE_OTP)
        if path == "/home":
            return await html("<h1>Welcome, owner</h1><p>Your invoices</p>")
        return await html(SITE_LOGIN.replace("__ALERT__", ""))

    def request(self, req, timeout=None):
        if req.get("cmd") == "locate":
            return {"ok": True, "url": self.page.url, "tab": "abc123", "workspace": "default"}
        if req.get("cmd") == "open":
            self.run(self.page.goto(req["url"]))
            return {"ok": True, "out": f"tab abc123  Sign in  {self.page.url}"}
        return self.run(self.daemon.handle(dict(req)))

    def close(self):
        async def stop():
            if getattr(self, "browser", None):
                await self.browser.close()
            await self.pw.stop()
        with contextlib.suppress(Exception):
            self.run(stop(), timeout=30)
        self.loop.call_soon_threadsafe(self.loop.stop)


try:
    import playwright  # noqa: F401
    HAVE_PLAYWRIGHT = True
except ImportError:
    HAVE_PLAYWRIGHT = False


@unittest.skipUnless(HAVE_PLAYWRIGHT, "Playwright is not installed")
class WholeLogin(Env):
    def setUp(self):
        super().setUp()
        vault.refresh_index()
        self.b = Browser(self)
        if not self.b.ok:
            self.b.close()
            self.skipTest("no Chromium that Playwright can start")
        self.patches2 = [mock.patch.object(bl.browse_daemon, "request", side_effect=self.b.request),
                         mock.patch.object(bitwarden_cli.browse_daemon, "request", side_effect=self.b.request),
                         mock.patch.object(bl.notify, "tell")]
        for p in self.patches2:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches2):
            p.stop()
        self.b.close()
        super().tearDown()

    def test_username_password_code_and_passkey_in_one_tap(self):
        self.b.run(self.b.page.goto("https://login.example.test/"))
        p = bl.prepare_login("Example", "abc123", "fetch the invoice")
        with mock.patch.object(bl, "_grant_left", return_value=600):
            result = bl.run_login(p, approval_id=7, first=True)
        self.assertEqual(result["state"], "done", result)
        posts = dict(self.b.seen["posts"])
        self.assertEqual(posts["/session"]["password"], PASSWORD)
        self.assertEqual(posts["/session"]["trust"], "on", "remember this device is ticked")
        self.assertEqual(len(self.b.seen["webauthn"]), 1)
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        w = {k: base64.b64decode(v) for k, v in self.b.seen["webauthn"][0].items()}
        KEY.public_key().verify(w["sig"], w["ad"] + hashlib.sha256(w["cd"]).digest(), ec.ECDSA(hashes.SHA256()))
        self.assertEqual(int.from_bytes(w["ad"][33:37], "big"), 0)
        self.assertTrue(self.b.page.url.endswith("/home"))
        self.assertTrue(any("saved the site session" in s for s in result["steps"]), result)
        text = bl.summarize(result, 7, "abc123")
        for v in SECRET_VALUES:
            self.assertNotIn(v, text)
        self.assertEqual(self.calls()[-1]["argv"][0], "lock", "the vault is locked again")
        self.assertFalse([c for c in self.calls() if "write_attempt" in c])
        sessions = browse_login.session_status()
        self.assertEqual(sessions[0]["name"], f"example.test--{ITEM_ID[:8]}")

    def test_a_filled_tab_is_sealed_to_reads(self):
        self.b.run(self.b.page.goto("https://login.example.test/code"))
        code = vault.totp(TOTP_SECRET)[0]
        r = self.b.request({"cmd": "login_fill", "tab": "abc123", "hosts": ["example.test"],
                            "values": {"otp": code}, "submit": False})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["filled"], ["otp"])
        for cmd in ({"cmd": "eval", "js": "() => document.querySelector('#c').value"},
                    {"cmd": "html"}, {"cmd": "network", "body": 1}):
            r = self.b.request(dict(cmd, tab="abc123"))
            self.assertFalse(r["ok"])
            self.assertIn("herald browse unseal abc123", r["out"])
        snap = self.b.request({"cmd": "snap", "tab": "abc123"})
        self.assertNotIn(code, json.dumps(snap))
        self.assertIn("emptied 1", self.b.request({"cmd": "unseal", "tab": "abc123"})["out"])
        r = self.b.request({"cmd": "eval", "tab": "abc123", "js": "() => document.querySelector('#c').value"})
        self.assertTrue(r["ok"], r)

    def test_refused_password_stops_and_says_so(self):
        fx = fixture()
        fx["items"][0]["login"]["password"] = "an-old-password"
        (self.data / "cli" / "fake-vault.json").write_text(json.dumps(fx))
        self.b.run(self.b.page.goto("https://login.example.test/"))
        p = bl.prepare_login("Example", "abc123", "x")
        with mock.patch.object(bl, "_grant_left", return_value=600):
            result = bl.run_login(p, approval_id=7, first=True)
        self.assertEqual(result["state"], "refused", result)
        self.assertNotIn("an-old-password", json.dumps(result))

    def test_a_tab_that_moved_gets_nothing(self):
        self.b.run(self.b.page.goto("https://login.example.test/"))
        p = bl.prepare_login("Example", "abc123", "x")
        p["site"] = "login.example.test"
        with mock.patch.object(bl, "tab_url", return_value="https://evil.test/login"):
            with self.assertRaises(bl.LoginError):
                bl.run_login(p, approval_id=7, first=True)
        self.assertEqual(self.b.seen["posts"], [])

    def test_open_restores_the_saved_session(self):
        self.b.run(self.b.page.goto("https://login.example.test/"))
        p = bl.prepare_login("Example", "abc123", "x")
        with mock.patch.object(bl, "_grant_left", return_value=600):
            bl.run_login(p, approval_id=7, first=True)
        self.b.run(self.b.ctx.clear_cookies())
        out = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            bitwarden_cli.main(["open", "Example"])
        self.assertIn("1 cookies put back", "\n".join(out))
        names = [c["name"] for c in self.b.run(self.b.ctx.cookies(["https://login.example.test/"]))]
        self.assertEqual(names, ["sid"])


if __name__ == "__main__":
    unittest.main()
