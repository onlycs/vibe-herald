"""The drive write door: pimwrite.drive_put/mkdir/mv/cp/rm against a fake
Seafile WebDAV server on 127.0.0.1 (no network beyond loopback)."""

from __future__ import annotations

import base64
import contextlib
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import db, pimwrite, private  # noqa: E402

AUTH = ("herald@example.org", "s3cret")


class FakeSeafDAV:
    """Just enough of seafdav: files and folders by path, Basic auth, and the
    status codes RFC 4918 gives for each conflict."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/seafdav", "/seafdav/Lib"}
        self.requests: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _path(self, raw):
                return urllib.parse.unquote(urllib.parse.urlsplit(raw).path).rstrip("/") or "/"

            def _reply(self, code):
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                chunked = self.headers.get("Transfer-Encoding") == "chunked"
                body = self.rfile.read(n) if n else (self._chunks() if chunked else b"")
                owner.requests.append({"method": self.command, "path": self.path,
                                       "headers": dict(self.headers), "body": body,
                                       "chunked": chunked})
                want = "Basic " + base64.b64encode(":".join(AUTH).encode()).decode()
                if self.headers.get("Authorization") != want:
                    return self._reply(401)
                self._reply(owner.answer(self.command, self._path(self.path), self.headers, body))

            def _chunks(self):
                out = b""
                while True:
                    size = int(self.rfile.readline().strip(), 16)
                    if not size:
                        self.rfile.readline()
                        return out
                    out += self.rfile.read(size)
                    self.rfile.readline()

            do_PUT = do_MKCOL = do_MOVE = do_COPY = do_DELETE = do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/seafdav/Lib"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def _parent(self, p):
        return p.rsplit("/", 1)[0] or "/"

    def _exists(self, p):
        return p in self.files or p in self.dirs

    def answer(self, method, p, headers, body):
        if method == "PUT":
            if headers.get("If-None-Match") == "*" and self._exists(p):
                return 412
            if self._parent(p) not in self.dirs:
                return 409
            new = p not in self.files
            self.files[p] = body
            return 201 if new else 204
        if method == "MKCOL":
            if self._exists(p):
                return 405
            if self._parent(p) not in self.dirs:
                return 409
            self.dirs.add(p)
            return 201
        if method in ("MOVE", "COPY"):
            dest = urllib.parse.unquote(urllib.parse.urlsplit(headers["Destination"]).path).rstrip("/")
            if not self._exists(p):
                return 404
            existed = self._exists(dest)
            if existed and headers.get("Overwrite") == "F":
                return 412
            if self._parent(dest) not in self.dirs:
                return 409
            if p in self.files:
                self.files[dest] = self.files[p]
                if method == "MOVE":
                    del self.files[p]
            else:
                self.dirs.add(dest)
                if method == "MOVE":
                    self.dirs.discard(p)
            return 204 if existed else 201
        if method == "DELETE":
            if p in self.files:
                del self.files[p]
                return 204
            if p in self.dirs:
                self.dirs.discard(p)
                return 204
            return 404
        return 405


class Drive(unittest.TestCase):
    def setUp(self):
        self.dav = FakeSeafDAV()
        self.addCleanup(self.dav.close)
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.con = sqlite3.connect(self.tmp / "ledger.db", check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        self.addCleanup(self.con.close)

        @contextlib.contextmanager
        def session():
            yield self.con
        p = mock.patch.object(pimwrite.db, "session", session)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop(private.ENV, None)

    def url(self, path):
        return self.dav.base + "/" + urllib.parse.quote(path)

    def actions(self):
        return [dict(r) for r in self.con.execute("SELECT * FROM actions ORDER BY id")]

    def local(self, name="notes.txt", data=b"hello drive\n"):
        f = self.tmp / name
        f.write_bytes(data)
        return f

    def test_put_creates_streams_and_logs_one_amber_row(self):
        big = self.local("report.pdf", os.urandom(300_000))
        out = pimwrite.drive_put(self.url("report.pdf"), big, auth=AUTH, actor="drive")
        self.assertEqual(out, "uploaded report.pdf (300000 bytes) to /seafdav/Lib/report.pdf")
        self.assertEqual(self.dav.files["/seafdav/Lib/report.pdf"], big.read_bytes())
        req = self.dav.requests[-1]
        self.assertEqual(req["headers"]["If-None-Match"], "*")
        self.assertEqual(req["headers"]["Content-Type"], "application/pdf")
        (act,) = self.actions()
        self.assertEqual((act["kind"], act["tier"], act["target"], act["actor"]),
                         ("drive.put", "amber", "/seafdav/Lib/report.pdf", "drive"))

    def test_put_without_overwrite_is_a_conflict_and_writes_nothing(self):
        self.dav.files["/seafdav/Lib/notes.txt"] = b"theirs"
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.drive_put(self.url("notes.txt"), self.local(), auth=AUTH, actor="drive")
        self.assertEqual(self.dav.files["/seafdav/Lib/notes.txt"], b"theirs")
        self.assertEqual(self.actions(), [])
        out = pimwrite.drive_put(self.url("notes.txt"), self.local(), auth=AUTH, actor="drive",
                                 overwrite=True)
        self.assertTrue(out.startswith("replaced notes.txt"))
        self.assertNotIn("If-None-Match", self.dav.requests[-1]["headers"])
        self.assertEqual(self.dav.files["/seafdav/Lib/notes.txt"], b"hello drive\n")

    def test_put_of_a_missing_local_file_never_connects(self):
        with self.assertRaises(FileNotFoundError):
            pimwrite.drive_put(self.url("x"), self.tmp / "nope", auth=AUTH, actor="drive")
        self.assertEqual(self.dav.requests, [])

    def test_mkdir_and_an_existing_folder(self):
        self.assertEqual(pimwrite.drive_mkdir(self.url("Taxes 2026"), auth=AUTH, actor="drive"),
                         "created folder /seafdav/Lib/Taxes 2026")
        self.assertIn("/seafdav/Lib/Taxes 2026", self.dav.dirs)
        self.assertEqual(self.dav.requests[-1]["method"], "MKCOL")
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.drive_mkdir(self.url("Taxes 2026"), auth=AUTH, actor="drive")
        self.assertEqual([(a["kind"], a["target"]) for a in self.actions()],
                         [("drive.mkdir", "/seafdav/Lib/Taxes 2026")])

    def test_move_and_copy_send_destination_and_overwrite(self):
        self.dav.files["/seafdav/Lib/a.txt"] = b"A"
        out = pimwrite.drive_cp(self.url("a.txt"), self.url("b.txt"), auth=AUTH, actor="drive")
        self.assertEqual(out, "copied /seafdav/Lib/a.txt to /seafdav/Lib/b.txt")
        req = self.dav.requests[-1]
        self.assertEqual((req["method"], req["headers"]["Destination"], req["headers"]["Overwrite"]),
                         ("COPY", self.url("b.txt"), "F"))
        with self.assertRaises(pimwrite.Conflict):     # b.txt exists now
            pimwrite.drive_mv(self.url("a.txt"), self.url("b.txt"), auth=AUTH, actor="drive")
        self.assertIn("/seafdav/Lib/a.txt", self.dav.files)
        pimwrite.drive_mv(self.url("a.txt"), self.url("b.txt"), auth=AUTH, actor="drive",
                          overwrite=True)
        self.assertEqual(self.dav.requests[-1]["headers"]["Overwrite"], "T")
        self.assertNotIn("/seafdav/Lib/a.txt", self.dav.files)
        self.assertEqual([a["kind"] for a in self.actions()], ["drive.copy", "drive.move"])
        self.assertEqual(self.actions()[-1]["target"], "/seafdav/Lib/a.txt")

    def test_moving_what_is_not_there(self):
        with self.assertRaises(FileNotFoundError):
            pimwrite.drive_mv(self.url("ghost"), self.url("b"), auth=AUTH, actor="drive")

    def test_rm_and_a_missing_file(self):
        self.dav.files["/seafdav/Lib/old.txt"] = b"x"
        self.assertEqual(pimwrite.drive_rm(self.url("old.txt"), auth=AUTH, actor="drive"),
                         "deleted /seafdav/Lib/old.txt")
        with self.assertRaises(FileNotFoundError):
            pimwrite.drive_rm(self.url("old.txt"), auth=AUTH, actor="drive")
        self.assertEqual([(a["kind"], a["tier"]) for a in self.actions()], [("drive.delete", "amber")])

    def test_a_bad_login_is_a_permission_error_and_unlogged(self):
        with self.assertRaises(PermissionError):
            pimwrite.drive_mkdir(self.url("x"), auth=("herald@example.org", "wrong"), actor="drive")
        self.assertEqual(self.actions(), [])

    def test_private_sessions_write_nothing_and_never_connect(self):
        f = self.local()
        with mock.patch.dict(os.environ, {private.ENV: "1"}):
            for call in (lambda: pimwrite.drive_put(self.url("n"), f, auth=AUTH, actor="drive"),
                         lambda: pimwrite.drive_mkdir(self.url("d"), auth=AUTH, actor="drive"),
                         lambda: pimwrite.drive_mv(self.url("a"), self.url("b"), auth=AUTH, actor="drive"),
                         lambda: pimwrite.drive_cp(self.url("a"), self.url("b"), auth=AUTH, actor="drive"),
                         lambda: pimwrite.drive_rm(self.url("a"), auth=AUTH, actor="drive")):
                with self.assertRaises(private.Refused):
                    call()
        self.assertEqual(self.dav.requests, [])
        self.assertEqual(self.actions(), [])

    def test_only_webdav_write_methods_and_never_post_or_acl(self):
        self.dav.files["/seafdav/Lib/a"] = b"a"
        pimwrite.drive_put(self.url("n"), self.local(), auth=AUTH, actor="drive")
        pimwrite.drive_mkdir(self.url("d"), auth=AUTH, actor="drive")
        pimwrite.drive_cp(self.url("a"), self.url("c"), auth=AUTH, actor="drive")
        pimwrite.drive_mv(self.url("c"), self.url("d/c"), auth=AUTH, actor="drive")
        pimwrite.drive_rm(self.url("a"), auth=AUTH, actor="drive")
        self.assertEqual([r["method"] for r in self.dav.requests],
                         ["PUT", "MKCOL", "COPY", "MOVE", "DELETE"])

    def test_the_extension_finds_every_op(self):
        for op in ("put", "mkdir", "mv", "cp", "rm"):
            self.assertTrue(callable(getattr(pimwrite, f"drive_{op}", None)), op)


if __name__ == "__main__":
    unittest.main()
