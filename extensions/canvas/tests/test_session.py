"""The browser-session transport, connecting a cookie, and getting a lapsed
session back. No network and no browser: Canvas is a fake requests session.
"""
import json
import os
import pathlib
import sqlite3
import stat
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

_EXT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_EXT.parents[1] / "lib"))
sys.path.insert(0, str(_EXT / "lib"))

import requests  # noqa: E402

from herald import db  # noqa: E402
from canvas_access import relogin  # noqa: E402
from canvas_access.auth import AuthRequired, checked_json  # noqa: E402
from canvas_access.client import Client  # noqa: E402
from canvas_access.session import SessionStore, parse_cookies  # noqa: E402

BASE = "https://umd.instructure.com"
HOST = "umd.instructure.com"


class Reply:
    def __init__(self, status=200, body=None, ctype="application/json", location=None,
                 set_cookies=None, guard=True):
        self.status_code = status
        self.headers = {"Content-Type": ctype}
        if location:
            self.headers["Location"] = location
        text = json.dumps(body if body is not None else {})
        self.text = ("while(1);" + text) if guard and ctype == "application/json" else text
        self.set_cookies = set_cookies or {}
        self.links = {}

    def json(self):
        return json.loads(self.text.removeprefix("while(1);"))


class FakeCanvas:
    """A requests.Session stand-in: records each call, answers from a queue
    (or a function), and applies Set-Cookie to its jar like requests does."""

    def __init__(self, replies):
        self.replies = list(replies) if isinstance(replies, list) else replies
        self.calls = []
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers = {"Authorization": "Bearer "}   # an empty bearer must never go out
        self.trust_env = True

    def request(self, method, url, **kw):
        sent = {c.name: c.value for c in self.cookies}
        self.calls.append({"method": method, "url": url, "cookies": sent, **kw})
        reply = self.replies(method, url, sent) if callable(self.replies) else self.replies.pop(0)
        for name, value in reply.set_cookies.items():
            self.cookies.set(name, value, domain=HOST, path="/")
        return reply


def cookie(name, value, domain=HOST):
    return {"name": name, "value": value, "domain": domain, "path": "/", "expires": -1,
            "secure": True, "httpOnly": True, "sameSite": "Lax"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name) / "canvas"

    def store(self, replies, cookies=None):
        fake = FakeCanvas(replies)
        s = SessionStore(self.dir, BASE, session=fake)
        if cookies is not None:
            s.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            s.save(cookies)
        return s, fake


class ParseTests(unittest.TestCase):
    def test_every_way_of_pasting_it(self):
        self.assertEqual(parse_cookies("abc%2Bdef"), {"canvas_session": "abc%2Bdef"})
        self.assertEqual(parse_cookies(" 'abc' "), {"canvas_session": "abc"})
        self.assertEqual(parse_cookies("canvas_session=abc; _csrf_token=x%3D"),
                         {"canvas_session": "abc", "_csrf_token": "x%3D"})
        self.assertEqual(parse_cookies("Cookie: log_session_id=1; canvas_session=abc"),
                         {"log_session_id": "1", "canvas_session": "abc"})
        self.assertEqual(parse_cookies("canvas_session=a=b; path=/; secure; HttpOnly"),
                         {"canvas_session": "a=b"})

    def test_rejections_never_repeat_the_input(self):
        for bad in ("", "hello there friend", "foo=bar; baz=qux", "a b=c"):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                parse_cookies(bad)
            if bad:
                self.assertNotIn(bad, str(caught.exception))


class TransportTests(Base):
    def test_reads_replay_only_canvas_cookies_with_no_authorization(self):
        s, fake = self.store([Reply(body={"id": 1})],
                             [cookie("canvas_session", "S"), cookie("shib_idp", "X", "shib.idm.umd.edu")])
        response = s.request("GET", "/api/v1/users/self")
        self.assertEqual(checked_json(response), {"id": 1})
        call = fake.calls[0]
        self.assertEqual(call["cookies"], {"canvas_session": "S"})
        self.assertNotIn("Authorization", call["headers"])
        self.assertNotIn("Authorization", fake.headers)
        self.assertFalse(fake.trust_env)
        self.assertFalse(call["allow_redirects"])
        kept = json.loads((self.dir / "session.json").read_text())["cookies"]
        self.assertIn("shib_idp", [c["name"] for c in kept])      # kept on disk for later
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)

    def test_a_rotated_session_cookie_is_kept(self):
        s, _ = self.store([Reply(body={"id": 1}, set_cookies={"canvas_session": "NEW"})],
                          [cookie("canvas_session", "OLD")])
        s.request("GET", "/api/v1/users/self")
        kept = {c["name"]: c["value"] for c in json.loads((self.dir / "session.json").read_text())["cookies"]}
        self.assertEqual(kept["canvas_session"], "NEW")

    def test_the_json_guard_is_stripped_only_when_present(self):
        self.assertEqual(checked_json(Reply(body={"a": 1})), {"a": 1})
        self.assertEqual(checked_json(Reply(body={"a": 1}, guard=False)), {"a": 1})
        self.assertEqual(checked_json(Reply(body=[1, 2], guard=False)), [1, 2])

    def test_a_write_without_a_csrf_cookie_fetches_one_from_the_root(self):
        def canvas(method, url, sent):
            if url == BASE + "/":
                return Reply(ctype="text/html", set_cookies={"_csrf_token": "tok%3D"})
            return Reply(body={"ok": True})
        s, fake = self.store(canvas, [cookie("canvas_session", "S")])
        s.request("POST", "/api/v1/conversations", json={"body": "x"})
        self.assertEqual([c["url"] for c in fake.calls], [BASE + "/", BASE + "/api/v1/conversations"])
        headers = fake.calls[1]["headers"]
        self.assertEqual(headers["X-CSRF-Token"], "tok=")
        self.assertEqual(headers["Origin"], BASE)
        self.assertNotIn("Authorization", headers)

    def test_a_422_write_refreshes_the_token_once_and_replays(self):
        replies = [Reply(422), Reply(ctype="text/html", set_cookies={"_csrf_token": "fresh"}),
                   Reply(body={"ok": True})]
        s, fake = self.store(replies, [cookie("canvas_session", "S"), cookie("_csrf_token", "stale")])
        response = s.request("PUT", "/api/v1/conversations/4", json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fake.calls[0]["headers"]["X-CSRF-Token"], "stale")
        self.assertEqual(fake.calls[2]["headers"]["X-CSRF-Token"], "fresh")
        s2, fake2 = self.store([Reply(422), Reply(ctype="text/html"), Reply(422)],
                               [cookie("canvas_session", "S"), cookie("_csrf_token", "stale")])
        self.assertEqual(s2.request("PUT", "/api/v1/conversations/4", json={}).status_code, 422)
        self.assertEqual(len(fake2.calls), 3)  # one replay, never more

    def test_what_expired_looks_like(self):
        cases = [Reply(401), Reply(302, location=BASE + "/login"),
                 Reply(302, location="https://shib.idm.umd.edu/idp/profile"),
                 Reply(200, ctype="text/html")]
        for reply in cases:
            with self.subTest(status=reply.status_code, loc=reply.headers.get("Location")):
                s, _ = self.store([reply], [cookie("canvas_session", "S")])
                with self.assertRaises(AuthRequired):
                    s.request("GET", "/api/v1/courses")
        s, _ = self.store([Reply(302, location=BASE + "/somewhere")], [cookie("canvas_session", "S")])
        with self.assertRaises(AuthRequired):
            s.request("GET", "/api/v1/users/self")   # any redirect from users/self
        s, _ = self.store([Reply(302, location=BASE + "/files/1/download")], [cookie("canvas_session", "S")])
        self.assertEqual(s.request("GET", "/api/v1/courses/1/files").status_code, 302)

    def test_no_session_at_all_is_auth_required(self):
        s, fake = self.store([])
        with self.assertRaises(AuthRequired):
            s.request("GET", "/api/v1/users/self")
        self.assertEqual(fake.calls, [])


class ConnectTests(Base):
    def test_a_pasted_cookie_is_checked_before_it_is_kept(self):
        s, fake = self.store([Reply(body={"id": 7, "name": "Angad"}),
                              Reply(ctype="text/html", set_cookies={"_csrf_token": "t"})])
        user = s.connect("canvas_session=GOOD")
        self.assertEqual(user, {"id": 7, "name": "Angad"})
        self.assertEqual(fake.calls[0]["url"], BASE + "/api/v1/users/self")
        kept = {c["name"]: c["value"] for c in json.loads((self.dir / "session.json").read_text())["cookies"]}
        self.assertEqual(kept, {"canvas_session": "GOOD", "_csrf_token": "t"})

    def test_a_rejected_cookie_is_not_kept_and_the_old_one_stays(self):
        s, _ = self.store([Reply(302, location=BASE + "/login")], [cookie("canvas_session", "OLD")])
        with self.assertRaises(AuthRequired):
            s.connect("BAD")
        kept = json.loads((self.dir / "session.json").read_text())["cookies"]
        self.assertEqual(kept[0]["value"], "OLD")

    def test_bridge_cookies_for_other_hosts_are_dropped(self):
        s, fake = self.store([Reply(body={"id": 7}), Reply(ctype="text/html")])
        s.connect_cookies([cookie("canvas_session", "GOOD"), cookie("evil", "x", "evil.example")])
        self.assertEqual(fake.calls[0]["cookies"], {"canvas_session": "GOOD"})
        with self.assertRaises(AuthRequired):
            s.connect_cookies([cookie("canvas_session", "x", "evil.example")])


class RecoveryTests(unittest.TestCase):
    """Client recovery: ask the browser and retry once, else ask in chat."""

    def test_a_lapse_asks_the_browser_and_retries_once(self):
        store = Mock(base=BASE)
        store.request.side_effect = [AuthRequired("expired"), Reply(body={"id": 1})]
        with patch("canvas_access.relogin.ask_browser", return_value=True) as ask:
            value, _ = Client(store, recover=True)._request("GET", "/api/v1/users/self")
        self.assertEqual(value, {"id": 1})
        ask.assert_called_once_with(wait=True)
        self.assertEqual(store.request.call_count, 2)

    def test_no_browser_falls_back_to_the_chat_cookie_request(self):
        store = Mock(base=BASE)
        store.request.side_effect = AuthRequired("expired")
        with tempfile.TemporaryDirectory() as td, \
                patch("canvas_access.relogin.ask_browser", return_value=False), \
                patch("canvas_access.relogin.ask_for_cookie", return_value=True) as card, \
                patch("herald.db.connect", side_effect=lambda *a, **k: _memory_db()):
            with self.assertRaises(AuthRequired):
                Client(store, recover=True).get("/api/v1/users/self")
        card.assert_called_once()
        self.assertEqual(store.request.call_count, 1)


def _memory_db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(db.SCHEMA)
    return con


class BrowserAskTests(unittest.TestCase):
    def setUp(self):
        self.bb = Mock()
        self.bb.integrations.return_value = {"canvas": {}}
        self.bb.subscriptions.return_value = {"s1": {}}
        p = patch.object(relogin, "_bridge", return_value=self.bb)
        p.start()
        self.addCleanup(p.stop)

    def test_one_ping_and_one_chat_message_per_request(self):
        self.bb.request_login.return_value = ({"id": "r1", "integration": "canvas"}, True)
        self.bb.ping.return_value = 1
        self.bb.wait.return_value = "fulfilled"
        with patch.object(relogin.notify, "push", return_value=True) as tell:
            self.assertTrue(relogin.ask_browser(wait=True, timeout=5, out=open(os.devnull, "w")))
            self.bb.request_login.return_value = ({"id": "r1", "integration": "canvas"}, False)
            relogin.ask_browser(wait=True, timeout=5, out=open(os.devnull, "w"))
        self.assertEqual(self.bb.ping.call_count, 1)    # a joiner does not push again
        self.assertEqual(tell.call_count, 1)

    def test_no_subscription_means_no_browser_to_ask(self):
        self.bb.subscriptions.return_value = {}
        self.assertFalse(relogin.ask_browser(wait=True))
        self.bb.request_login.assert_not_called()

    def test_an_unanswered_ping_is_not_waited_on_forever(self):
        self.bb.request_login.return_value = ({"id": "r1", "integration": "canvas"}, True)
        self.bb.ping.return_value = 1
        self.bb.wait.return_value = "expired"
        with patch.object(relogin.notify, "push", return_value=True):
            self.assertFalse(relogin.ask_browser(wait=True, timeout=5, out=open(os.devnull, "w")))


class BackoffTests(unittest.TestCase):
    def test_keepalive_pings_back_off_and_reset(self):
        with tempfile.TemporaryDirectory() as td, \
                patch("canvas_access.session.config.get",
                      side_effect=lambda key, default=None: td if key == "canvas.auth_dir" else default):
            self.assertTrue(relogin.ping_due(now=1000))
            relogin.note_ping(False, now=1000)
            self.assertFalse(relogin.ping_due(now=1000 + 1799))
            self.assertTrue(relogin.ping_due(now=1000 + 1800))
            relogin.note_ping(False, now=5000)
            self.assertFalse(relogin.ping_due(now=5000 + 3599))
            self.assertTrue(relogin.ping_due(now=5000 + 3600))
            for i in range(20):
                relogin.note_ping(False, now=10000)
            self.assertTrue(relogin.ping_due(now=10000 + 12 * 3600))
            relogin.reset()
            self.assertTrue(relogin.ping_due(now=0))


if __name__ == "__main__":
    unittest.main()
