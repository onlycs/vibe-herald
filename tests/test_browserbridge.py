"""The browser bridge (lib/herald/browserbridge.py) and the chat secret intake
(lib/herald/secretintake.py chat requests), with no browser and no network:
the push service is a fake requests session, the integration handler a tiny
script, and Herald's own HTTP listener runs on a free port.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import requests  # noqa: E402

from herald import browserbridge as bb, config, secretintake  # noqa: E402

HANDLER = """import json, sys
cookies = json.load(sys.stdin)
names = sorted(c["name"] for c in cookies)
if "canvas_session" not in names or any(c["value"] == "BAD" for c in cookies):
    print("Canvas did not accept that cookie."); sys.exit(1)
open(sys.argv[1], "w").write(json.dumps(cookies))
print("Connected to Canvas as Angad.")
"""


class Home(unittest.TestCase):
    """A fresh HERALD_HOME with a canvas integration whose handler records
    what it was given."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        self.got = self.home / "handler-got.json"
        script = self.home / "handler.py"
        script.write_text(HANDLER)
        patches = [mock.patch.object(config, "HOME", self.home),
                   mock.patch.object(config, "SECRETS_PATH", self.home / "secrets.json"),
                   mock.patch.object(bb, "_handler", return_value=[sys.executable, str(script), str(self.got)]),
                   mock.patch.object(bb, "_audit")]
        real_get = config.get

        def get(key, default=None):
            if key == "bridge.integrations":
                return {"canvas": {"domains": ["{canvas.base_url}"], "handler": "herald-canvas connect --cookies-json",
                                   "login": "{canvas.base_url}/login", "title": "Herald needs Canvas"}}
            if key == "canvas.base_url":
                return "https://umd.instructure.com"
            return real_get(key, default)
        patches.append(mock.patch.object(config, "get", side_effect=get))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        config._secrets = None
        self.addCleanup(setattr, config, "_secrets", None)
        bb._deliveries.clear()
        bb._failed_pairs.clear()


class PairingTests(Home):
    def test_a_code_works_once_and_only_the_token_hash_is_kept(self):
        code, _ = bb.new_pairing_code()
        device, token = bb.pair(code.lower().replace("-", ""), "Zen")
        with self.assertRaises(PermissionError):
            bb.pair(code)
        stored = json.loads((self.home / "secrets.json").read_text())
        self.assertNotIn(token, json.dumps(stored))
        self.assertEqual(stored["bridge"]["devices"][device]["name"], "Zen")
        self.assertEqual(bb.authenticate("Bearer " + token), device)
        self.assertIsNone(bb.authenticate("Bearer nope"))
        self.assertIsNone(bb.authenticate(None))
        spooled = "".join(p.read_text() for p in (self.home / "run" / "bridge" / "pairing").glob("*"))
        self.assertNotIn(code.replace("-", ""), spooled)

    def test_an_expired_code_is_refused(self):
        code, _ = bb.new_pairing_code()
        with mock.patch.object(bb, "_now", return_value=time.time() + 11 * 60), self.assertRaises(PermissionError):
            bb.pair(code)

    def test_revoke_removes_the_device_and_its_subscriptions(self):
        device, token = bb.pair(bb.new_pairing_code()[0])
        bb.subscribe(device, _subscription())
        self.assertTrue(bb.revoke(device))
        self.assertIsNone(bb.authenticate("Bearer " + token))
        self.assertEqual(bb.subscriptions(), {})
        self.assertFalse(bb.revoke(device))


def _subscription(endpoint="https://updates.push.services.mozilla.com/wpush/v2/abc"):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    point = key.public_key().public_bytes(serialization.Encoding.X962,
                                          serialization.PublicFormat.UncompressedPoint)
    b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")  # noqa: E731
    return {"endpoint": endpoint, "keys": {"p256dh": b64(point), "auth": b64(os.urandom(16))}}


class CookieTests(Home):
    def setUp(self):
        super().setUp()
        self.device, self.token = bb.pair(bb.new_pairing_code()[0], "LibreWolf")

    def cookies(self, value="GOOD"):
        return [{"name": "canvas_session", "value": value, "domain": ".umd.instructure.com",
                 "path": "/", "secure": True, "httpOnly": True, "sameSite": "lax"},
                {"name": "tracker", "value": "x", "domain": "evil.example"}]

    def test_only_the_canvas_host_reaches_the_handler(self):
        status, reply = bb.deliver(self.device, "canvas", {"cookies": self.cookies()})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["message"], "Connected to Canvas as Angad.")
        got = json.loads(self.got.read_text())
        self.assertEqual([c["name"] for c in got], ["canvas_session"])
        self.assertEqual(got[0]["domain"], "umd.instructure.com")

    def test_a_rejected_cookie_is_not_kept_and_the_reply_never_echoes_it(self):
        status, reply = bb.deliver(self.device, "canvas", {"cookies": self.cookies("BAD")})
        self.assertEqual(status, 422)
        self.assertNotIn("BAD", json.dumps(reply))
        self.assertFalse(self.got.exists())

    def test_unknown_integration_and_foreign_cookies_are_refused(self):
        self.assertEqual(bb.deliver(self.device, "gmail", {"cookies": self.cookies()})[0], 404)
        self.assertEqual(bb.deliver(self.device, "canvas", {"cookies": self.cookies()[1:]})[0], 400)

    def test_deliveries_are_rate_limited_per_device(self):
        statuses = [bb.deliver(self.device, "canvas", {"cookies": self.cookies()})[0] for _ in range(8)]
        self.assertEqual(statuses[:6], [200] * 6)
        self.assertEqual(statuses[6:], [429, 429])

    def test_any_verified_cookie_satisfies_the_open_request_and_wakes_the_waiter(self):
        req, created = bb.request_login("canvas", seconds=30)
        self.assertTrue(created)
        self.assertFalse(bb.request_login("canvas")[1])   # a second caller joins it
        result = {}
        waiter = threading.Thread(target=lambda: result.setdefault("state", bb.wait(req["id"], 10, poll=0.05)))
        waiter.start()
        time.sleep(0.2)
        # The extension's passive push names no request.
        self.assertEqual(bb.deliver(self.device, "canvas", {"cookies": self.cookies()})[0], 200)
        waiter.join(5)
        self.assertEqual(result["state"], "fulfilled")
        self.assertEqual(bb.open_requests(), [])

    def test_a_request_nobody_answers_expires(self):
        req, _ = bb.request_login("canvas", seconds=1)
        self.assertEqual(bb.wait(req["id"], 3, poll=0.05), "expired")
        self.assertTrue(bb.request_login("canvas")[1])    # a fresh one can open


class PushTests(Home):
    def setUp(self):
        super().setUp()
        self.device, _ = bb.pair(bb.new_pairing_code()[0])

    def test_subscriptions_must_point_at_a_known_push_service(self):
        for endpoint in ("http://updates.push.services.mozilla.com/x", "https://evil.example/x",
                         "https://169.254.169.254/latest", "https://fcm.googleapis.com:8443/x"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                bb.subscribe(self.device, _subscription(endpoint))
        with self.assertRaises(ValueError):
            bb.subscribe(self.device, {"endpoint": "https://fcm.googleapis.com/fcm/send/x", "keys": {}})
        sid = bb.subscribe(self.device, _subscription())
        self.assertIn(sid, bb.subscriptions())
        self.assertEqual(bb.subscribe(self.device, _subscription()), sid)  # same endpoint, same id... after re-key
        self.assertEqual(len(bb.subscriptions()), 1)

    def test_vapid_keys_are_made_once(self):
        first = bb.vapid_keys()
        self.assertEqual(bb.vapid_keys(), first)
        self.assertEqual(len(base64.urlsafe_b64decode(first[1] + "=")), 65)

    def test_a_ping_is_encrypted_carries_no_url_and_a_gone_subscription_is_removed(self):
        live = bb.subscribe(self.device, _subscription("https://updates.push.services.mozilla.com/wpush/v2/live"))
        gone = bb.subscribe(self.device, _subscription("https://fcm.googleapis.com/fcm/send/gone"))
        session = mock.Mock()
        sent = []

        def post(url, data=None, headers=None, timeout=None):
            sent.append((url, data, headers))
            r = requests.Response()
            r.status_code = 410 if "gone" in url else 201
            return r
        session.post.side_effect = post
        req, _ = bb.request_login("canvas")
        self.assertEqual(bb.ping(req, session=session), 1)
        self.assertEqual(set(bb.subscriptions()), {live})
        self.assertNotIn(gone, bb.subscriptions())
        url, body, headers = next(s for s in sent if "live" in s[0])
        self.assertTrue(headers["authorization"].startswith("vapid t="))
        self.assertEqual(headers["content-encoding"], "aes128gcm")
        self.assertNotIn(b"instructure", body)
        self.assertNotIn(req["id"].encode(), body)       # encrypted, not plaintext

    def test_no_subscriptions_means_no_ping(self):
        self.assertEqual(bb.ping({"id": "r1", "integration": "canvas"}), 0)

    def test_the_service_worker_opens_only_its_own_login_url(self):
        sw = bb.service_worker()
        table = json.loads(sw.split("const INTEGRATIONS = ", 1)[1].split(";\n", 1)[0])
        self.assertEqual(table, {"canvas": {"title": "Herald needs Canvas",
                                            "login": "https://umd.instructure.com/login"}})
        self.assertIn("INTEGRATIONS[data.integration]", sw)
        self.assertNotIn("data.url", sw)
        self.assertIn(bb.vapid_keys()[1], bb.push_page())


class HttpTests(Home):
    def setUp(self):
        super().setUp()
        self.server = bb.make_server("127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_routes(self):
        self.assertEqual(requests.get(self.url + "/healthz", timeout=5).json(), {"ok": True})
        for path in ("/v1/events", "/v1/pending", "/mcp", "/"):
            with self.subTest(path=path):
                self.assertEqual(requests.get(self.url + path, timeout=5).status_code, 404)
        self.assertEqual(requests.post(self.url + "/v1/cookies/canvas", json={}, timeout=5).status_code, 401)
        self.assertEqual(requests.post(self.url + "/v1/pair", json={"code": "AAAA-BBBB"}, timeout=5).status_code, 403)
        code, _ = bb.new_pairing_code()
        paired = requests.post(self.url + "/v1/pair", json={"code": code, "name": "Zen"}, timeout=5).json()
        auth = {"Authorization": "Bearer " + paired["token"]}
        r = requests.post(self.url + "/v1/push/subscribe", headers=auth, timeout=5,
                          json={"subscription": _subscription(), "name": "Zen"})
        self.assertEqual(r.status_code, 200, r.text)
        r = requests.post(self.url + "/v1/cookies/canvas", headers=auth, timeout=5, json={"cookies": [
            {"name": "canvas_session", "value": "GOOD", "domain": "umd.instructure.com"}]})
        self.assertEqual(r.status_code, 200, r.text)
        page = requests.get(self.url + "/push/", timeout=5)
        self.assertIn("script-src 'self'", page.headers["Content-Security-Policy"])
        sw = requests.get(self.url + "/push/sw.js", timeout=5)
        self.assertEqual(sw.headers["Service-Worker-Allowed"], "/push/")

    def test_pairing_guesses_are_limited(self):
        for _ in range(bb.FAILED_PAIRS_PER_WINDOW):
            requests.post(self.url + "/v1/pair", json={"code": "ZZZZ-ZZZZ"}, timeout=5)
        code, _ = bb.new_pairing_code()
        self.assertEqual(requests.post(self.url + "/v1/pair", json={"code": code}, timeout=5).status_code, 429)


class ChatSecretTests(unittest.TestCase):
    """A secret taken in chat: claimed before anything logs it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        for p in (mock.patch.object(config, "HOME", self.home),
                  mock.patch.object(config, "SECRETS_PATH", self.home / "secrets.json"),
                  mock.patch.object(secretintake.db, "session")):
            p.start()
            self.addCleanup(p.stop)
        config._secrets = None
        self.addCleanup(setattr, config, "_secrets", None)

    def test_a_plain_request_needs_the_code_or_a_quote(self):
        req = secretintake.request_chat("wmata.key", why="transit", topic="signal:dm")
        secretintake.set_card(req, "1700")
        self.assertIsNone(secretintake.claim_chat("signal:dm", "what is this?"))
        self.assertIsNone(secretintake.claim_chat("signal:g.other", f"{req['code']} k"))
        claim = secretintake.claim_chat("signal:dm", "abc123", reply_to="1700")
        self.assertEqual(claim["value"], "abc123")
        claim = secretintake.claim_chat("signal:dm", f"{req['code'].lower()} xyz")
        ok, line = secretintake.fulfil_chat(claim["request"], claim["value"])
        self.assertTrue(ok)
        self.assertNotIn("xyz", line)
        self.assertEqual(json.loads((self.home / "secrets.json").read_text())["wmata"]["key"], "xyz")
        self.assertIsNone(secretintake.claim_chat("signal:dm", f"{req['code']} again"))

    def test_a_handler_request_takes_the_next_message_and_stays_open_on_failure(self):
        script = self.home / "check.py"
        script.write_text("import sys\nv=sys.stdin.read()\n"
                          "print('Connected.' if v=='GOOD' else 'Not a Canvas cookie: ' + v)\n"
                          "sys.exit(0 if v=='GOOD' else 1)\n")
        with mock.patch.object(secretintake, "handler_argv", return_value=[sys.executable, str(script)]):
            req = secretintake.request_chat("canvas.session", why="lapsed", topic="signal:dm",
                                            handler="herald-canvas connect")
        self.assertIsNone(secretintake.claim_chat("signal:dm", "/help"))
        claim = secretintake.claim_chat("signal:dm", "WRONG")
        ok, line = secretintake.fulfil_chat(claim["request"], claim["value"])
        self.assertFalse(ok)
        self.assertNotIn("WRONG", line)          # the handler echoed it; the guard dropped the line
        claim = secretintake.claim_chat("signal:dm", "GOOD")
        self.assertEqual(secretintake.fulfil_chat(claim["request"], claim["value"]), (True, "Connected."))
        self.assertFalse((self.home / "secrets.json").exists())   # the handler keeps it, not secrets.json
        self.assertIsNone(secretintake.claim_chat("signal:dm", "later message"))
        self.assertIn("canvas.session", secretintake.chat_card(req))

    def test_cancel_and_handler_rules(self):
        req = secretintake.request_chat("x.y", why="w", topic="signal:dm")
        claim = secretintake.claim_chat("signal:dm", "cancel")
        self.assertTrue(claim["cancel"])
        secretintake.cancel_chat(claim["request"])
        self.assertIsNone(secretintake.claim_chat("signal:dm", f"{req['code']} v"))
        with self.assertRaises(ValueError):
            secretintake.request_chat("x.y", why="w", topic="signal:dm", handler="/bin/sh -c id")


class BridgeHookTests(unittest.TestCase):
    """bin/herald-chat consumes a claimed message before journaling it."""

    def test_a_claimed_message_never_reaches_the_journal_or_the_log(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("chat_hook_test", str(ROOT / "bin/herald-chat"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        chat_bridge = importlib.util.module_from_spec(spec)
        loader.exec_module(chat_bridge)
        from herald.chat.base import Event
        event = Event(transport="signal", conversation="dm", message_id="55", sender="owner",
                      text="canvas_session=SECRETVALUE", cursor="c1")
        logged = []
        transport = mock.Mock()
        transport.eligible.return_value = True
        claim = {"request": {"code": "K4F2", "path": "canvas.session"}, "value": "canvas_session=SECRETVALUE"}
        with mock.patch.object(chat_bridge, "from_owner", return_value=True), \
                mock.patch.object(chat_bridge.chat, "get", return_value=transport), \
                mock.patch.object(chat_bridge.secretintake, "claim_chat", return_value=claim), \
                mock.patch.object(chat_bridge.chatlog, "received", side_effect=lambda e: logged.append(e.text)), \
                mock.patch.object(chat_bridge, "_journal_receive") as journal, \
                mock.patch.object(chat_bridge, "_fulfil_secret") as fulfil, \
                mock.patch.object(chat_bridge, "_checkpoint"):
            state = {}
            self.assertIsNone(chat_bridge.accept(event, state))
            for _ in range(50):
                if fulfil.called:
                    break
                time.sleep(0.02)
        journal.assert_not_called()
        self.assertEqual(state["cursors"]["signal"], "c1")
        self.assertTrue(logged and all("SECRETVALUE" not in t for t in logged))
        fulfil.assert_called_once()


if __name__ == "__main__":
    unittest.main()
