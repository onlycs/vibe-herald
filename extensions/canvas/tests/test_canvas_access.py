"""Exercise authorization failures, cross-course leaks and the write boundary.

No network: every Canvas response is a Mock.
"""
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

_EXT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_EXT.parents[1] / "lib"))
sys.path.insert(0, str(_EXT / "lib"))

from herald import db  # noqa: E402
from canvas_access.auth import AuthRequired, CanvasError, base_url  # noqa: E402
from canvas_access.client import Client  # noqa: E402
from canvas_access.files import prepare_file, submit, upload  # noqa: E402
from canvas_access.sync import collect_api, collect_news  # noqa: E402

BASE = "https://school.instructure.com"
RESTRICTED = {"id": 132, "name": "Object-Oriented Programming II", "course_code": "202608-CMSC132-0101", "default_view": "wiki"}
NORMAL = {"id": 120, "name": "FIRE120", "course_code": "FIRE120", "default_view": "syllabus"}
POISON = "CMSC132 COURSE CONTENT MUST NEVER BE STORED"


def response(data, status=200, links=None):
    value = Mock(status_code=status, headers={}, links=links or {})
    value.json.return_value = data
    return value


# Which courses are metadata only is the user's setting. These tests pin it,
# so they hold on an install whose config names no course at all.
_real_get = None
_pin = None


def setUpModule():
    global _real_get, _pin
    from herald import config as _config
    _real_get = _config.get
    _pin = patch.object(_config, "get", side_effect=lambda key, default=None:
                        ["CMSC132"] if key == "canvas.metadata_only_courses" else _real_get(key, default))
    _pin.start()


def tearDownModule():
    _pin.stop()


class BaseUrlTests(unittest.TestCase):
    def test_base_url_defaults_to_umd_and_must_be_a_bare_https_origin(self):
        with patch("canvas_access.auth.config.get", side_effect=lambda key, default=None: default):
            self.assertEqual(base_url(), "https://umd.instructure.com")
        for bad in ("http://school.instructure.com", "https://u:p@school.instructure.com",
                    "https://school.instructure.com/login", "https://school.instructure.com:8443"):
            with self.subTest(bad=bad), patch("canvas_access.auth.config.get",
                                              side_effect=lambda key, default=None, b=bad: b if key == "canvas.base_url" else default), \
                    self.assertRaises(ValueError):
                base_url()


class ClientTests(unittest.TestCase):
    """The course boundary, over a fake session store: every Canvas response
    is what `store.request` returns."""

    def setUp(self):
        self.store = Mock(base=BASE)
        self.session = self.store
        self.client = Client(self.store, sleep=lambda _: None, recover=False)
        self.client.courses = {"132": RESTRICTED, "120": NORMAL}

    def test_restricted_assignment_strips_all_content_and_submission_answers(self):
        self.session.request.return_value = response([{"id": 1, "name": "Project 4", "description": POISON,
            "rubric": POISON, "submission": {"score": 95, "body": POISON, "attachments": [POISON], "submission_comments": [POISON]}}])
        result = self.client.get("/api/v1/courses/132/assignments", {"include[]": ["submission"]})
        self.assertEqual(result[0]["submission"]["score"], 95)
        self.assertNotIn(POISON, json.dumps(result))

    def test_restricted_course_never_exposes_syllabus(self):
        self.session.request.return_value = response(RESTRICTED | {"syllabus_body": POISON})
        result = self.client.get("/api/v1/courses/132")
        self.assertNotIn(POISON, json.dumps(result))

    def test_all_restricted_content_routes_and_writes_block_before_request(self):
        for suffix in ("/files", "/pages/news", "/front_page", "/modules", "/discussion_topics", "/enrollments"):
            with self.subTest(suffix=suffix), self.assertRaises(PermissionError):
                self.client.get("/api/v1/courses/132" + suffix)
        with self.assertRaises(PermissionError):
            self.client.gate("POST", "/api/v1/courses/132/assignments/1/submissions")
        with self.assertRaises(PermissionError):
            self.client.get("/api/v1/courses/132", {"include[]": ["syllabus_body"]})
        self.session.request.assert_not_called()

    def test_global_and_encoded_bypasses_are_closed(self):
        for path in ("/api/v1/files/12", "/api/v1/groups/1/files", "/api/v1/courses/120/../132/files",
                     "/api/v1/courses/120/%2e%2e/132/files", "/api/v1/courses/132?include=syllabus_body",
                     "/api/v1/courses/120/quizzes/1/submissions", "/api/v1/courses/120/external_tools/1"):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                self.client.get(path)
        self.session.request.assert_not_called()

    def test_unknown_courses_fail_closed(self):
        with self.assertRaises(PermissionError):
            self.client.get("/api/v1/courses/999/files")
        self.session.request.assert_not_called()

    def test_cannot_submit_quiz_through_assignment_endpoint(self):
        self.session.request.return_value = response({"id": 1, "submission_types": ["online_quiz"]})
        with self.assertRaisesRegex(PermissionError, "quiz"):
            self.client.gate("POST", "/api/v1/courses/120/assignments/1/submissions")
        self.assertEqual(self.session.request.call_count, 1)
        self.assertEqual(self.session.request.call_args.args[0], "GET")

    def test_direct_writes_without_approval_never_contact_canvas(self):
        with self.assertRaises(PermissionError):
            self.client.write("POST", "/api/v1/conversations", {"body": "hello"})
        self.session.request.assert_not_called()

    def test_pagination_consumes_every_page(self):
        next_url = BASE + "/api/v1/courses/120/assignments?page=2"
        self.session.request.side_effect = [response([{"id": 1}], links={"next": {"url": next_url}}), response([{"id": 2}])]
        self.assertEqual(self.client.get("/api/v1/courses/120/assignments"), [{"id": 1}, {"id": 2}])

    def test_off_origin_pagination_is_refused(self):
        self.session.request.return_value = response([], links={"next": {"url": "https://evil.example/api/v1/courses/120/assignments?page=2"}})
        with self.assertRaises(CanvasError):
            self.client.get("/api/v1/courses/120/assignments")
        self.assertEqual(self.session.request.call_count, 1)

    def test_a_lapsed_session_without_recovery_raises_auth_required(self):
        self.store.request.side_effect = AuthRequired("expired")
        with self.assertRaises(AuthRequired):
            self.client.get("/api/v1/users/self")
        self.assertEqual(self.store.request.call_count, 1)

    def test_inbox_never_stores_unscoped_course_content(self):
        self.session.request.return_value = response([{"id": 4, "subject": "Course update", "last_message": POISON, "messages": [{"body": POISON}]}])
        self.assertNotIn(POISON, json.dumps(self.client.get("/api/v1/conversations")))

    def test_news_content_is_only_hashed(self):
        self.session.request.return_value = response({"body": POISON, "title": "News", "updated_at": "2026-10-08", "html_url": BASE + "/courses/132"})
        result = self.client.news_signature(RESTRICTED)
        self.assertEqual(len(result["hash"]), 64)
        self.assertNotIn(POISON, json.dumps(result))


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        self.addCleanup(self.con.close)
        db.put_fact(self.con, "canvas", "assignment", external_id="feed:existing", title="Feed deadline", data={})

    def test_sync_preserves_feed_and_never_stores_restricted_text(self):
        real = Client(Mock(base=BASE), session=Mock(), recover=False)
        real.courses = {"132": RESTRICTED, "120": NORMAL}
        def fetch(path, params=None):
            if path.endswith("assignments"):
                return [{"id": 5, "name": "Project", "description": POISON, "submission": {"score": 20, "body": POISON}}]
            if path.endswith("discussion_topics"):
                return [{"id": 9, "title": "Announcement", "message": "Allowed FIRE news", "posted_at": db.now()}]
            return [{"id": 3, "subject": "Inbox", "last_message": POISON}]
        real._pages = fetch
        counts = collect_api(self.con, real)
        self.assertEqual(counts["courses"], 2)
        self.assertEqual(self.con.execute("SELECT count(*) FROM facts WHERE kind='assignment'").fetchone()[0], 1)
        self.assertNotIn(POISON, "".join(str(tuple(r)) for r in self.con.execute("SELECT * FROM facts")))

    def test_news_first_run_is_baseline_later_change_notifies_once(self):
        db.put_fact(self.con, "canvas", "course", external_id="132", data=RESTRICTED)
        client = Mock()
        client.news_signature.return_value = {"hash": "first", "updated_at": "now", "url": BASE + "/courses/132"}
        with patch("canvas_access.sync.notify.push", return_value=True) as tell:
            collect_news(self.con, client)
            tell.assert_not_called()
            client.news_signature.return_value["hash"] = "second"
            self.assertEqual(collect_news(self.con, client)["news_changes"], 1)
            self.assertEqual(collect_news(self.con, client)["news_changes"], 0)
            tell.assert_called_once()

    def test_news_failed_delivery_retries_next_run(self):
        db.put_fact(self.con, "canvas", "course", external_id="132", data=RESTRICTED)
        client = Mock()
        client.news_signature.return_value = {"hash": "a", "url": BASE}
        collect_news(self.con, client)
        client.news_signature.return_value = {"hash": "b", "url": BASE}
        with patch("canvas_access.sync.notify.push", side_effect=[False, True]) as tell:
            self.assertEqual(collect_news(self.con, client)["news_changes"], 0)
            self.assertEqual(collect_news(self.con, client)["news_changes"], 1)
            self.assertEqual(tell.call_count, 2)

    def test_a_lapse_in_a_collector_is_recorded_and_asks_nobody(self):
        # Collectors hold the ledger's write transaction: asking (a push, a chat
        # card) is the keepalive job's, outside it.
        client = Mock()
        client.catalog.side_effect = AuthRequired("expired")
        with patch("canvas_access.sync.notify.push", return_value=True) as tell, \
                patch("canvas_access.relogin.ask_for_cookie", return_value=True) as card:
            self.assertEqual(collect_api(self.con, client), {"login_required": 1})
            collect_api(self.con, client)
        tell.assert_not_called()
        card.assert_not_called()
        status = json.loads(self.con.execute("SELECT data FROM facts WHERE kind='status'").fetchone()[0])
        self.assertTrue(status["login_required"])
        self.assertEqual(self.con.execute("SELECT count(*) FROM facts WHERE kind='assignment'").fetchone()[0], 1)

    def test_asking_for_a_cookie_happens_once_per_lapse(self):
        from canvas_access.sync import connected, require_login
        with patch("canvas_access.relogin.ask_for_cookie", return_value=True) as card:
            require_login(self.con)
            require_login(self.con)
            self.assertEqual(card.call_count, 1)
            connected(self.con, {"name": "Angad"})
            require_login(self.con)
            self.assertEqual(card.call_count, 2)


class FileTests(unittest.TestCase):
    def test_changed_file_is_rejected_before_any_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "essay.txt")
            path.write_text("original work")
            with patch("canvas_access.files.config.get", side_effect=lambda key, default=None: [tmp] if key == "canvas.upload_roots" else default):
                file = prepare_file(path)
                path.write_text("changed work")
                p = {"course_id": "120", "assignment_id": "3", "files": [file]}
                client = Mock()
                client.get.return_value = {"name": "Homework", "submission_types": ["online_upload"]}
                with patch("canvas_access.files.red.acting", return_value=1), self.assertRaisesRegex(PermissionError, "changed"):
                    submit(p, client)
                client._request.assert_not_called()
                client.write.assert_not_called()

    def test_storage_request_has_no_credentials_and_changed_origin_is_refused(self):
        client = Mock(base=BASE)
        client._request.return_value = ({"upload_url": BASE + "/upload", "upload_params": {"key": "test-upload-key"}}, None)
        client.session.request.return_value = response({"id": 42})
        file = {"name": "work.txt"}
        with patch("canvas_access.files.red.acting", return_value=1):
            self.assertEqual(upload(client, "120", "1", file, b"work"), 42)
        self.assertNotIn("headers", client.session.request.call_args.kwargs)
        self.assertFalse(client.session.request.call_args.kwargs["allow_redirects"])
        client._request.return_value = ({"upload_url": "https://evil.example/upload", "upload_params": {}}, None)
        client.session.request.reset_mock()
        with patch("canvas_access.files.red.acting", return_value=1), self.assertRaises(CanvasError):
            upload(client, "120", "1", file, b"work")
        client.session.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
