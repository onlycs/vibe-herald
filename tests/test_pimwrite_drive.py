"""The drive's DAV door, by class, against a fake Seafile WebDAV on 127.0.0.1.

Every drive write is classified in code from what is on the drive now (a
PROPFIND on the target first):

    create  mkdir; put, cp, mv to a path that does not exist: amber, logged,
            no card, and never a replace even if something appears meanwhile
    edit    put, cp, mv that would replace something (or overwrite=True): red
            `drive.edit`, the owner's 👍 first, re-checked after the tap
    delete  rm: red `drive.delete`
    read    the extension's own; a session's own curl/requests/rclone against
            /seafdav is refused by the guard and pointed at `herald drive`

and the password, given per call, is never stored anywhere.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import approvals, db, mcpserver, pimwrite, private, red, safety  # noqa: E402

SECRET = "pw-7f3c9e1d-never-stored"
AUTH = ("herald@example.org", SECRET)


class FakeSeafDAV:
    """Just enough of seafdav: files and folders by path, Basic auth, ETags,
    PROPFIND Depth 0, If-Match / If-None-Match, and RFC 4918's conflicts."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/seafdav", "/seafdav/Lib"}
        self.requests: list[dict] = []
        self.on_request = None                    # hook(method, path) before answering
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                chunked = self.headers.get("Transfer-Encoding") == "chunked"
                body = self.rfile.read(n) if n else (self._chunks() if chunked else b"")
                path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).rstrip("/") or "/"
                owner.requests.append({"method": self.command, "path": path,
                                       "headers": dict(self.headers), "body": body})
                want = "Basic " + base64.b64encode(":".join(AUTH).encode()).decode()
                if self.headers.get("Authorization") != want:
                    return self._reply(401)
                if owner.on_request:
                    owner.on_request(self.command, path)
                code, out = owner.answer(self.command, path, self.headers, body)
                self._reply(code, out)

            def _reply(self, code, out=b""):
                self.send_response(code)
                if out:
                    self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def _chunks(self):
                out = b""
                while True:
                    size = int(self.rfile.readline().strip(), 16)
                    if not size:
                        self.rfile.readline()
                        return out
                    out += self.rfile.read(size)
                    self.rfile.readline()

            do_PUT = do_MKCOL = do_MOVE = do_COPY = do_DELETE = do_POST = do_PROPFIND = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/seafdav/Lib"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def etag(self, p):
        return '"' + hashlib.sha1(self.files[p]).hexdigest()[:12] + '"' if p in self.files else '"dir"'

    def _parent(self, p):
        return p.rsplit("/", 1)[0] or "/"

    def _exists(self, p):
        return p in self.files or p in self.dirs

    def methods(self):
        return [r["method"] for r in self.requests]

    def answer(self, method, p, headers, body):
        if method == "PROPFIND":
            if not self._exists(p):
                return 404, b""
            folder = p in self.dirs
            props = ("<d:resourcetype><d:collection/></d:resourcetype>" if folder else
                     f"<d:resourcetype/><d:getcontentlength>{len(self.files[p])}</d:getcontentlength>")
            xml = (f"<?xml version='1.0'?><d:multistatus xmlns:d='DAV:'><d:response>"
                   f"<d:href>{urllib.parse.quote(p)}</d:href><d:propstat><d:prop>{props}"
                   f"<d:getetag>{self.etag(p)}</d:getetag>"
                   f"<d:getlastmodified>Wed, 16 Dec 2026 10:00:00 GMT</d:getlastmodified>"
                   f"</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                   f"</d:multistatus>")
            return 207, xml.encode()
        if method == "PUT":
            if headers.get("If-None-Match") == "*" and self._exists(p):
                return 412, b""
            if headers.get("If-Match") and (p not in self.files or headers["If-Match"] != self.etag(p)):
                return 412, b""
            if self._parent(p) not in self.dirs:
                return 409, b""
            new = p not in self.files
            self.files[p] = body
            return (201 if new else 204), b""
        if method == "MKCOL":
            if self._exists(p):
                return 405, b""
            if self._parent(p) not in self.dirs:
                return 409, b""
            self.dirs.add(p)
            return 201, b""
        if method in ("MOVE", "COPY"):
            dest = urllib.parse.unquote(urllib.parse.urlsplit(headers["Destination"]).path).rstrip("/")
            if not self._exists(p):
                return 404, b""
            existed = self._exists(dest)
            if existed and headers.get("Overwrite") == "F":
                return 412, b""
            if self._parent(dest) not in self.dirs:
                return 409, b""
            if p in self.files:
                self.files[dest] = self.files[p]
                if method == "MOVE":
                    del self.files[p]
            else:
                self.dirs.add(dest)
                if method == "MOVE":
                    self.dirs.discard(p)
            return (204 if existed else 201), b""
        if method == "DELETE":
            if headers.get("If-Match") and headers["If-Match"] != self.etag(p):
                return 412, b""
            if p in self.files:
                del self.files[p]
                return 204, b""
            if p in self.dirs:
                self.dirs.discard(p)
                return 204, b""
            return 404, b""
        return 405, b""


class DriveCase(unittest.TestCase):
    def setUp(self):
        self.dav = FakeSeafDAV()
        self.addCleanup(self.dav.close)
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dbfile = self.tmp / "ledger.db"
        self.con = sqlite3.connect(self.dbfile, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        self.addCleanup(self.con.close)

        @contextlib.contextmanager
        def session():
            yield self.con

        self.cards: list[tuple[int, str]] = []
        self.answer = approvals.APPROVED          # what the owner taps
        self.before_tap = None                    # hook(approval_id) between card and tap

        def ask(approval_id, text, **_kw):
            self.cards.append((approval_id, text))
            if self.before_tap:
                self.before_tap(approval_id)
            if self.answer:
                approvals.decide(approval_id, self.answer, "owner")
            return True

        for target, attr, value in ((db, "session", session), (red.notify, "ask", ask)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop(private.ENV, None)

    def url(self, path):
        return self.dav.base + "/" + urllib.parse.quote(path)

    def actions(self):
        return [dict(r) for r in self.con.execute("SELECT * FROM actions ORDER BY id")]

    def approvals_rows(self):
        return [dict(r) for r in self.con.execute("SELECT * FROM approvals ORDER BY id")]

    def local(self, name="notes.txt", data=b"hello drive\n"):
        f = self.tmp / name
        f.write_bytes(data)
        return f


# --------------------------------------------------------------------------
# (2) Move/create: amber, logged, no card
# --------------------------------------------------------------------------

class Create(DriveCase):
    def test_put_to_a_new_path_is_amber_streamed_and_has_no_card(self):
        big = self.local("report.pdf", os.urandom(300_000))
        out = pimwrite.drive_put(self.url("report.pdf"), big, auth=AUTH, actor="drive")
        self.assertEqual(out, "uploaded report.pdf (300000 bytes) to /seafdav/Lib/report.pdf")
        self.assertEqual(self.dav.files["/seafdav/Lib/report.pdf"], big.read_bytes())
        self.assertEqual(self.dav.methods(), ["PROPFIND", "PUT"])     # looked first
        put = self.dav.requests[-1]
        self.assertEqual(put["headers"]["If-None-Match"], "*")
        self.assertEqual(put["headers"]["Content-Type"], "application/pdf")
        self.assertEqual(self.cards, [])
        (act,) = self.actions()
        self.assertEqual((act["kind"], act["tier"], act["target"], act["actor"]),
                         ("drive.put", "amber", "/seafdav/Lib/report.pdf", "drive"))

    def test_mkdir_is_amber_and_an_existing_folder_is_a_conflict(self):
        self.assertEqual(pimwrite.drive_mkdir(self.url("Taxes 2026"), auth=AUTH, actor="drive"),
                         "created folder /seafdav/Lib/Taxes 2026")
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.drive_mkdir(self.url("Taxes 2026"), auth=AUTH, actor="drive")
        self.assertEqual([(a["kind"], a["tier"]) for a in self.actions()], [("drive.mkdir", "amber")])
        self.assertEqual(self.cards, [])

    def test_cp_and_mv_to_new_paths_are_amber_with_overwrite_false(self):
        self.dav.files["/seafdav/Lib/a.txt"] = b"A"
        self.assertEqual(pimwrite.drive_cp(self.url("a.txt"), self.url("b.txt"), auth=AUTH, actor="drive"),
                         "copied /seafdav/Lib/a.txt to /seafdav/Lib/b.txt")
        self.assertEqual(self.dav.requests[-1]["headers"]["Overwrite"], "F")
        pimwrite.drive_mv(self.url("a.txt"), self.url("c.txt"), auth=AUTH, actor="drive")
        self.assertEqual(self.dav.requests[-1]["headers"]["Overwrite"], "F")
        self.assertEqual(sorted(self.dav.files), ["/seafdav/Lib/b.txt", "/seafdav/Lib/c.txt"])
        self.assertEqual([(a["kind"], a["tier"]) for a in self.actions()],
                         [("drive.copy", "amber"), ("drive.move", "amber")])
        self.assertEqual(self.cards, [])

    def test_something_appearing_after_the_propfind_is_never_replaced(self):
        def sneak(method, path):
            if method == "PUT" and path == "/seafdav/Lib/late.txt":
                self.dav.files[path] = b"the user's"
        self.dav.on_request = sneak
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.drive_put(self.url("late.txt"), self.local(), auth=AUTH, actor="drive")
        self.assertEqual(self.dav.files["/seafdav/Lib/late.txt"], b"the user's")
        self.assertEqual(self.actions(), [])

    def test_moving_what_is_not_there_asks_nothing(self):
        with self.assertRaises(FileNotFoundError):
            pimwrite.drive_mv(self.url("ghost"), self.url("b"), auth=AUTH, actor="drive")
        self.assertEqual((self.cards, self.actions()), ([], []))


# --------------------------------------------------------------------------
# (3) Edit: anything that would replace a file is red, 👍 first
# --------------------------------------------------------------------------

class Edit(DriveCase):
    def test_put_onto_an_existing_file_is_a_card_then_a_replace(self):
        self.dav.files["/seafdav/Lib/notes.txt"] = b"theirs, 17 bytes!"
        then = self.dav.etag("/seafdav/Lib/notes.txt")
        out = pimwrite.drive_put(self.url("notes.txt"), self.local(), auth=AUTH, actor="drive")
        ((aid, card),) = self.cards
        self.assertIn("Replace a file on your drive?", card)
        self.assertIn("Path: /seafdav/Lib/notes.txt", card)
        self.assertIn("Now there: 17 bytes", card)
        self.assertIn(f"New file: 12 bytes, from {self.tmp / 'notes.txt'}", card)
        self.assertEqual(out, "replaced /seafdav/Lib/notes.txt with notes.txt (12 bytes)")
        self.assertEqual(self.dav.files["/seafdav/Lib/notes.txt"], b"hello drive\n")
        put = [r for r in self.dav.requests if r["method"] == "PUT"]
        self.assertEqual([r["headers"].get("If-Match") for r in put], [then])   # only that version
        (act,) = self.actions()
        self.assertEqual((act["kind"], act["tier"], act["target"], act["approval_id"]),
                         ("drive.edit", "red", "/seafdav/Lib/notes.txt", aid))

    def test_nothing_is_written_before_the_tap_or_on_no(self):
        self.dav.files["/seafdav/Lib/notes.txt"] = b"theirs"
        written = []
        self.before_tap = lambda _id: written.append(dict(self.dav.files))
        self.answer = approvals.DENIED
        with self.assertRaises(PermissionError):
            pimwrite.drive_put(self.url("notes.txt"), self.local(), auth=AUTH, actor="drive")
        self.assertEqual(written[0]["/seafdav/Lib/notes.txt"], b"theirs")     # at card time
        self.assertEqual(self.dav.files["/seafdav/Lib/notes.txt"], b"theirs")
        self.assertNotIn("PUT", self.dav.methods())
        self.assertEqual(self.actions(), [])

    def test_overwrite_true_is_an_edit_even_on_an_empty_path(self):
        out = pimwrite.drive_put(self.url("fresh.txt"), self.local(), auth=AUTH, actor="drive",
                                 overwrite=True)
        ((_, card),) = self.cards
        self.assertIn("Now there: nothing is there now", card)
        self.assertIn("If something appears there before this runs, nothing is written.", card)
        self.assertEqual(out, "wrote /seafdav/Lib/fresh.txt with notes.txt (12 bytes)")
        self.assertEqual(self.dav.requests[-1]["headers"]["If-None-Match"], "*")
        self.assertEqual(self.actions()[0]["kind"], "drive.edit")

    def test_cp_and_mv_onto_existing_files_are_cards_with_both_paths(self):
        self.dav.files["/seafdav/Lib/a.txt"] = b"AAAA"
        self.dav.files["/seafdav/Lib/b.txt"] = b"B"
        pimwrite.drive_cp(self.url("a.txt"), self.url("b.txt"), auth=AUTH, actor="drive")
        ((_, card),) = self.cards
        for line in ("Copy onto an existing file on your drive?", "From: /seafdav/Lib/a.txt",
                     "To: /seafdav/Lib/b.txt", "Now at /seafdav/Lib/b.txt: 1 bytes", "New file: 4 bytes"):
            self.assertIn(line, card)
        self.assertEqual(self.dav.requests[-1]["headers"]["Overwrite"], "T")
        self.assertEqual(self.dav.files["/seafdav/Lib/b.txt"], b"AAAA")
        self.dav.files["/seafdav/Lib/c.txt"] = b"C"
        pimwrite.drive_mv(self.url("a.txt"), self.url("c.txt"), auth=AUTH, actor="drive")
        self.assertIn("Move onto an existing file", self.cards[-1][1])
        self.assertNotIn("/seafdav/Lib/a.txt", self.dav.files)
        self.assertEqual([(a["kind"], a["tier"]) for a in self.actions()],
                         [("drive.edit", "red"), ("drive.edit", "red")])

    def test_a_local_file_changed_after_the_card_is_not_uploaded(self):
        self.dav.files["/seafdav/Lib/notes.txt"] = b"theirs"
        f = self.local()
        self.before_tap = lambda _id: f.write_bytes(b"something else entirely")
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.drive_put(self.url("notes.txt"), f, auth=AUTH, actor="drive")
        self.assertEqual(self.dav.files["/seafdav/Lib/notes.txt"], b"theirs")

    def test_a_target_changed_after_the_card_is_not_replaced(self):
        self.dav.files["/seafdav/Lib/notes.txt"] = b"theirs"
        self.before_tap = lambda _id: self.dav.files.update({"/seafdav/Lib/notes.txt": b"edited by hand"})
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.drive_put(self.url("notes.txt"), self.local(), auth=AUTH, actor="drive")
        self.assertEqual(self.dav.files["/seafdav/Lib/notes.txt"], b"edited by hand")

    def test_a_copy_target_changed_after_the_card_is_not_replaced(self):
        # COPY and MOVE carry no If-Match on their destination: only the
        # re-check after the tap stands between the card and a silent replace.
        self.dav.files["/seafdav/Lib/a.txt"] = b"A"
        self.dav.files["/seafdav/Lib/b.txt"] = b"B"
        self.before_tap = lambda _id: self.dav.files.update({"/seafdav/Lib/b.txt": b"edited by hand"})
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.drive_cp(self.url("a.txt"), self.url("b.txt"), auth=AUTH, actor="drive")
        self.assertEqual(self.dav.files["/seafdav/Lib/b.txt"], b"edited by hand")
        self.assertNotIn("COPY", self.dav.methods())

    def test_holding_the_password_is_not_enough_without_the_tap(self):
        self.dav.files["/seafdav/Lib/old.txt"] = b"x"
        token = pimwrite._DRIVE_AUTH.set(AUTH)
        try:
            with self.assertRaises(PermissionError):
                pimwrite.drive_perform_delete({"op": "delete", "url": self.url("old.txt"),
                                               "target": {"dir": False, "size": 1, "etag": None,
                                                          "modified": None}})
        finally:
            pimwrite._DRIVE_AUTH.reset(token)
        self.assertIn("/seafdav/Lib/old.txt", self.dav.files)
        self.assertEqual(self.dav.requests, [])

    def test_the_write_runs_only_inside_red_execute(self):
        payload = {"op": "put", "url": self.url("notes.txt"), "local_path": str(self.local()),
                   "size": 12, "sha256": "x", "replaces": None}
        with self.assertRaises(PermissionError):
            pimwrite.drive_perform_edit(payload)          # no tap: refused
        with self.assertRaises(PermissionError):
            pimwrite.drive_perform_delete({"op": "delete", "url": self.url("x"), "target": None})
        # An approval executed by a process that was never given the password
        # fails closed: the approval is consumed and nothing is written.
        i = approvals.request(actor="t", kind="drive.edit", summary="s", payload=payload)
        approvals.decide(i, approvals.APPROVED, "owner")
        with self.assertRaises(PermissionError):
            red.execute(i)
        self.assertEqual(self.dav.files, {})
        self.assertNotIn("PUT", self.dav.methods())


# --------------------------------------------------------------------------
# (4) Delete: always red
# --------------------------------------------------------------------------

class Delete(DriveCase):
    def test_rm_is_a_card_then_a_delete(self):
        self.dav.files["/seafdav/Lib/old.txt"] = b"x" * 2048
        out = pimwrite.drive_rm(self.url("old.txt"), auth=AUTH, actor="drive")
        ((aid, card),) = self.cards
        self.assertEqual(card.splitlines()[0], "Delete from your drive?")
        self.assertIn("Path: /seafdav/Lib/old.txt", card)
        self.assertIn("What: 2,048 bytes", card)
        self.assertNotIn("/seafdav/Lib/old.txt", self.dav.files)
        self.assertTrue(out.startswith("deleted /seafdav/Lib/old.txt"))
        (act,) = self.actions()
        self.assertEqual((act["kind"], act["tier"], act["target"], act["approval_id"]),
                         ("drive.delete", "red", "/seafdav/Lib/old.txt", aid))

    def test_a_folder_says_so_and_no_keeps_it(self):
        self.dav.dirs.add("/seafdav/Lib/Old")
        self.answer = approvals.DENIED
        with self.assertRaises(PermissionError):
            pimwrite.drive_rm(self.url("Old"), auth=AUTH, actor="drive")
        self.assertIn("What: a folder", self.cards[0][1])
        self.assertIn("/seafdav/Lib/Old", self.dav.dirs)
        self.assertNotIn("DELETE", self.dav.methods())

    def test_a_missing_file_is_not_found_and_asks_nothing(self):
        with self.assertRaises(FileNotFoundError):
            pimwrite.drive_rm(self.url("ghost.txt"), auth=AUTH, actor="drive")
        self.assertEqual((self.cards, self.actions()), ([], []))


# --------------------------------------------------------------------------
# (5) The password is never stored; private sessions write nothing
# --------------------------------------------------------------------------

class Password(DriveCase):
    def test_no_trace_of_the_password_anywhere(self):
        home = self.tmp / "home"
        home.mkdir()
        out, err = io.StringIO(), io.StringIO()
        self.dav.files["/seafdav/Lib/a.txt"] = b"A"
        with mock.patch.object(pimwrite.config, "HOME", home), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            pimwrite.drive_put(self.url("new.txt"), self.local(), auth=AUTH, actor="drive")
            pimwrite.drive_mkdir(self.url("D"), auth=AUTH, actor="drive")
            pimwrite.drive_put(self.url("new.txt"), self.local(), auth=AUTH, actor="drive")
            pimwrite.drive_cp(self.url("a.txt"), self.url("new.txt"), auth=AUTH, actor="drive")
            self.answer = approvals.DENIED
            with contextlib.suppress(PermissionError):
                pimwrite.drive_rm(self.url("a.txt"), auth=AUTH, actor="drive")
            with self.assertRaises(PermissionError):
                pimwrite.drive_mkdir(self.url("E"), auth=("herald@example.org", "wrong"), actor="drive")
        self.con.commit()
        self.assertTrue(self.actions() and self.approvals_rows())
        stored = self.dbfile.read_bytes() + b"".join(
            p.read_bytes() for p in self.tmp.rglob("*") if p.is_file() and p != self.dbfile)
        for where, text in (("database", stored.decode("latin-1")), ("stdout", out.getvalue()),
                            ("stderr", err.getvalue()), ("cards", repr(self.cards)),
                            ("rows", repr(self.actions()) + repr(self.approvals_rows()))):
            self.assertNotIn(SECRET, text, where)
        self.assertIsNone(pimwrite._DRIVE_AUTH.get())            # gone after each call

    def test_a_url_with_credentials_is_refused_before_connecting(self):
        bad = self.dav.base.replace("http://", f"http://u:{SECRET}@") + "/x"
        with self.assertRaises(ValueError):
            pimwrite.drive_mkdir(bad, auth=AUTH, actor="drive")
        with self.assertRaises(ValueError):
            pimwrite.drive_mkdir(self.url("x"), auth=None, actor="drive")
        self.assertEqual(self.dav.requests, [])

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
        self.assertEqual((self.dav.requests, self.actions(), self.cards), ([], [], []))

    def test_only_dav_methods_on_the_wire_never_post_or_acl(self):
        self.dav.files["/seafdav/Lib/a"] = b"a"
        pimwrite.drive_put(self.url("n"), self.local(), auth=AUTH, actor="drive")
        pimwrite.drive_mkdir(self.url("d"), auth=AUTH, actor="drive")
        pimwrite.drive_cp(self.url("a"), self.url("c"), auth=AUTH, actor="drive")
        pimwrite.drive_mv(self.url("c"), self.url("d/c"), auth=AUTH, actor="drive")
        pimwrite.drive_rm(self.url("a"), auth=AUTH, actor="drive")
        self.assertLessEqual(set(self.dav.methods()), {"PROPFIND", "PUT", "MKCOL", "COPY", "MOVE", "DELETE"})

    def test_the_extension_finds_every_op_and_red_knows_both_kinds(self):
        for op in ("put", "mkdir", "mv", "cp", "rm"):
            self.assertTrue(callable(getattr(pimwrite, f"drive_{op}", None)), op)
        self.assertIn("drive.edit", red.KINDS)
        self.assertIn("drive.delete", red.KINDS)


# --------------------------------------------------------------------------
# (1, 6) Reads stay in the extension; a session's own DAV client is refused
# --------------------------------------------------------------------------

class Guard(unittest.TestCase):
    DRIVE = "https://drive.example.org/seafdav/Lib"

    def blocked(self, command, cwd="/tmp"):
        event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "guard.py")],
                           input=json.dumps(event), capture_output=True, text=True, timeout=30,
                           env={**os.environ, "HERALD_PRIVATE": ""})
        return r.returncode == 2, r.stderr

    def test_curl_requests_and_rclone_against_seafdav_are_refused(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = tmp / "up.py"
        script.write_text(f"import requests\nrequests.put('{self.DRIVE}/a.txt', data=b'x')\n")
        conf = tmp / "rclone.conf"
        conf.write_text(f"[seafile]\ntype = webdav\nurl = {self.DRIVE}\n")
        for command in (
                f"curl -u me:pw {self.DRIVE}/report.pdf",                     # a read, too
                f"curl -X PUT -T report.pdf {self.DRIVE}/report.pdf",
                f"curl -X DELETE {self.DRIVE}/old.txt",
                f"python3 -c \"import requests; requests.delete('{self.DRIVE}/x')\"",
                f"python3 - <<'EOF'\nimport requests\nrequests.request('MOVE', '{self.DRIVE}/a')\nEOF\n",
                f"python3 {script}",
                f"rclone copy notes.txt :webdav,url='{self.DRIVE}':",
                f"rclone --config {conf} copy notes.txt seafile:Lib/"):
            with self.subTest(command=command.splitlines()[0]):
                blocked, why = self.blocked(command, str(tmp))
                self.assertTrue(blocked, command)
                self.assertIn("herald drive", why)

    def test_herald_drive_and_ordinary_commands_pass(self):
        for command in ("herald drive put notes.txt /Lib/notes.txt", "herald drive ls /Lib",
                        "grep -rn seafdav docs/", "curl https://example.org/", "ls ~/Documents"):
            with self.subTest(command=command):
                self.assertFalse(self.blocked(command)[0], command)

    def test_no_tap_or_setting_lifts_it(self):
        s = safety.Settings(rules={"drive": "off"}, allowed={"drive"})
        found = safety.check_bash(f"curl {self.DRIVE}/x", "/tmp", s)
        block, _ = safety.verdict(found, s)
        self.assertEqual([f.rule for f in block], ["drive"])

    def test_herald_mcp_shell_refuses_it_too(self):
        with self.assertRaises(mcpserver.ToolError) as cm:
            mcpserver._check("Bash", {"command": f"curl {self.DRIVE}/x"}, "/tmp", False)
        self.assertIn("herald drive", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
