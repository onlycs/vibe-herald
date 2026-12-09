"""In-memory IMAP, SMTP and CalDAV/CardDAV servers for the PIM tests.

Small on purpose: each fake answers the commands Herald sends, in the shapes
imaplib, smtplib and a DAV server actually return, and records what it was
asked so a test can assert what never happened (a POST, an EXPUNGE, a PUT
without If-Match, a non-readonly SELECT during collection).
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

import requests
from requests.adapters import BaseAdapter

# --------------------------------------------------------------------------
# IMAP
# --------------------------------------------------------------------------


def message(*, frm="Ann <ann@example.org>", to="me@example.org", subject="Hi",
            body="Hello there.", msgid=None, date=None, in_reply_to=None,
            references=None, headers=None) -> bytes:
    import datetime as dt
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, to, subject
    m["Date"] = format_datetime(date or dt.datetime.now(dt.timezone.utc))
    m["Message-ID"] = msgid or make_msgid(domain="example.org")
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
    if references:
        m["References"] = references
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(body)
    return m.as_bytes()


class Mailbox:
    def __init__(self, name, flags=(), validity="100"):
        self.name, self.flags, self.validity = name, flags, validity
        self.next = 1
        self.msgs: dict[int, dict] = {}

    def add(self, raw: bytes, flags=()) -> int:
        uid = self.next
        self.next += 1
        self.msgs[uid] = {"raw": raw, "flags": set(flags)}
        return uid


class FakeIMAP:
    """Enough of imaplib.IMAP4 for pim, the mail collector and pimwrite."""

    def __init__(self, caps=("IMAP4REV1", "MOVE", "UIDPLUS")):
        self.capabilities = tuple(caps)
        self.boxes: dict[str, Mailbox] = {}
        for name, flags in (("INBOX", ()), ("Sent", ("\\Sent",)), ("Drafts", ("\\Drafts",)),
                            ("Trash", ("\\Trash",)), ("Junk", ("\\Junk",)),
                            ("Archive", ("\\Archive",))):
            self.boxes[name] = Mailbox(name, flags)
        self.selected: Mailbox | None = None
        self.readonly = True
        self.log: list[tuple] = []
        self.logins = []

    # a factory for pim.imap(factory=...)
    def __call__(self, host, port):
        return self

    def login(self, user, pw):
        self.logins.append(user)
        if pw == "wrong":
            import imaplib
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        return "OK", [b"logged in"]

    def logout(self):
        return "BYE", [b""]

    def list(self):
        out = []
        for b in self.boxes.values():
            flags = " ".join(("\\HasNoChildren",) + tuple(b.flags))
            out.append(f'({flags}) "/" "{b.name}"'.encode())
        return "OK", out

    @staticmethod
    def _name(wire: str) -> str:
        return wire[1:-1] if wire.startswith('"') else wire

    def select(self, mailbox, readonly=False):
        self.log.append(("SELECT", self._name(mailbox), readonly))
        self.selected = self.boxes[self._name(mailbox)]
        self.readonly = readonly
        self._validity = self.selected.validity
        return "OK", [str(len(self.selected.msgs)).encode()]

    def response(self, code):
        return code, [self._validity.encode()]

    def create(self, mailbox):
        self.log.append(("CREATE", self._name(mailbox)))
        self.boxes[self._name(mailbox)] = Mailbox(self._name(mailbox))
        return "OK", [b""]

    def append(self, mailbox, flags, date_time, message):
        self.log.append(("APPEND", self._name(mailbox), flags))
        box = self.boxes[self._name(mailbox)]
        box.add(message, set(re.findall(r"\\?\w+", flags or "")))
        return "OK", [b"APPEND completed"]

    def expunge(self):
        self.log.append(("EXPUNGE",))
        raise AssertionError("Herald must never EXPUNGE a whole mailbox")

    def uid(self, command, *args):
        return self._uid(command, *args)

    def _uid(self, command, *args):
        command = command.upper()
        box = self.selected
        self.log.append(("UID", command, *args))
        if command == "SEARCH":
            crit = [a for a in args if a is not None]
            uids = sorted(box.msgs)
            if crit and crit[0] == "UID":
                lo = int(crit[1].split(":")[0])
                uids = [u for u in uids if u >= lo] or uids[-1:]
            elif crit and crit[0] == "ALL":
                pass
            elif crit and crit[0] == "HEADER":
                want = crit[2].strip('"').lower()
                uids = [u for u in uids if want.encode() in box.msgs[u]["raw"].lower()]
            return "OK", [" ".join(map(str, uids)).encode()]
        if command == "FETCH":
            uids = [int(u) for u in args[0].split(",")]
            out = []
            for i, u in enumerate(uids, 1):
                m = box.msgs.get(u)
                if m is None:
                    continue
                if "BODY[]" in args[1] and "BODY.PEEK[]" not in args[1]:
                    # A plain BODY[] fetch sets \\Seen, as a real server does,
                    # unless the folder was EXAMINEd (read-only).
                    self.log.append(("SEEN-BY-FETCH", box.name, u))
                    if not self.readonly:
                        m["flags"] = m["flags"] | {"\\Seen"}
                flags = " ".join(sorted(m["flags"]))
                if "BODY.PEEK[]" in args[1] or "BODY[]" in args[1]:
                    head = (f'{i} (UID {u} FLAGS ({flags}) INTERNALDATE '
                            f'"01-Dec-2026 10:00:00 +0000" BODY[] {{{len(m["raw"])}}}').encode()
                    out += [(head, m["raw"]), b")"]
                elif "HEADER.FIELDS (MESSAGE-ID)" in args[1]:
                    mid = next((line for line in m["raw"].split(b"\n")
                                if line.lower().startswith(b"message-id:")), b"").rstrip(b"\r")
                    part = mid + b"\r\n\r\n"
                    head = f"{i} (UID {u} BODY[HEADER.FIELDS (MESSAGE-ID)] {{{len(part)}}}".encode()
                    out += [(head, part), b")"]
                else:
                    out.append(f"{i} (UID {u} FLAGS ({flags}))".encode())
            return "OK", out
        assert not self.readonly, f"{command} on a read-only SELECT"
        if command == "STORE":
            uid, op, flags = args
            names = set(flags.strip("()").split())
            m = box.msgs[int(uid)]
            m["flags"] = m["flags"] | names if op.startswith("+") else m["flags"] - names
            return "OK", [b""]
        if command in ("MOVE", "COPY"):
            uid, target = args
            m = box.msgs[int(uid)]
            self.boxes[self._name(target)].add(m["raw"], m["flags"])
            if command == "MOVE":
                del box.msgs[int(uid)]
            return "OK", [b""]
        if command == "EXPUNGE":
            uid = int(args[0])
            if "\\Deleted" in box.msgs.get(uid, {}).get("flags", ()):
                del box.msgs[uid]
            return "OK", [b""]
        raise AssertionError(f"unexpected UID {command}")


class FakeGmail(FakeIMAP):
    """Gmail's IMAP: X-GM-EXT-1, [Gmail]/ folders, labels, Gmail ids.

    Messages carry X-GM-MSGID, X-GM-THRID and a set of labels; a FETCH that
    asks for them gets them in Gmail's shapes; STORE +X-GM-LABELS changes
    labels. `verified` lists the addresses this login may send as; the SMTP
    side (`FakeGmailSMTP`) files every sent message in [Gmail]/Sent Mail with
    From rewritten to the login otherwise, as Gmail does.
    """

    def __init__(self, login="me@terpmail.example.edu"):
        super().__init__(caps=("IMAP4REV1", "MOVE", "UIDPLUS", "X-GM-EXT-1"))
        self.login_name = login
        self.verified: set[str] = set()
        self.boxes = {}
        for name, flags in (("INBOX", ()), ("[Gmail]/Sent Mail", ("\\Sent",)),
                            ("[Gmail]/All Mail", ("\\All",)), ("[Gmail]/Drafts", ("\\Drafts",)),
                            ("[Gmail]/Trash", ("\\Trash",)), ("[Gmail]/Spam", ("\\Junk",)),
                            ("[Gmail]/Starred", ("\\Flagged",)), ("Courses", ())):
            self.boxes[name] = Mailbox(name, flags, validity="7")
        self.next_gm = 1000

    def list(self):
        status, out = super().list()
        return status, [b'(\\HasChildren \\Noselect) "/" "[Gmail]"'] + out

    def put(self, box: str, raw: bytes, *, thrid=None, labels=(), flags=()) -> int:
        self.next_gm += 1
        uid = self.boxes[box].add(raw, flags)
        m = self.boxes[box].msgs[uid]
        m.update(gm_msgid=str(self.next_gm), gm_thrid=str(thrid or self.next_gm),
                 gm_labels=set(labels))
        # All Mail holds a copy of everything.
        if box != "[Gmail]/All Mail":
            self.boxes["[Gmail]/All Mail"].msgs[self.boxes["[Gmail]/All Mail"].add(raw, flags)] = m
        return uid

    def _uid(self, command, *args):
        command = command.upper()
        box = self.selected
        if command == "FETCH" and "X-GM" in args[1] or command == "FETCH" and "HEADER]" in args[1]:
            self.log.append(("UID", command, *args))
            out = []
            for i, u in enumerate([int(x) for x in args[0].split(",")], 1):
                m = box.msgs.get(u)
                if m is None:
                    continue
                labels = " ".join('"' + l + '"' if " " in l else l for l in sorted(m.get("gm_labels") or ()))
                gm = (f"X-GM-THRID {m.get('gm_thrid', 0)} X-GM-MSGID {m.get('gm_msgid', 0)} "
                      f"X-GM-LABELS ({labels}) ") if "X-GM" in args[1] else ""
                flags = " ".join(sorted(m["flags"]))
                if "BODY.PEEK[" in args[1]:
                    raw = m["raw"]
                    head = (f'{i} ({gm}UID {u} FLAGS ({flags}) INTERNALDATE '
                            f'"01-Dec-2026 10:00:00 +0000" BODY[] {{{len(raw)}}}').encode()
                    out += [(head, raw), b")"]
                else:
                    out.append(f"{i} ({gm}UID {u} FLAGS ({flags}))".encode())
            return "OK", out
        if command == "STORE" and "X-GM-LABELS" in args[1]:
            self.log.append(("UID", command, *args))
            assert not self.readonly, "STORE on a read-only SELECT"
            uid, op, value = args
            names = set(re.findall(r'"((?:[^"\\]|\\.)*)"|(\S+)', value.strip("()")))
            labels = {a or b for a, b in names}
            m = box.msgs[int(uid)]
            m["gm_labels"] = (m.get("gm_labels") or set()) | labels if op.startswith("+") \
                else (m.get("gm_labels") or set()) - labels
            return "OK", [b""]
        return super()._uid(command, *args)


class FakeGmailSMTP:
    """smtp.gmail.com: files what it sends in Sent Mail, From rewritten to the
    login unless the From is a verified send-as address."""

    def __init__(self, gmail: FakeGmail):
        self.gmail = gmail
        self.sent = []
        self.logged_in = None

    def __call__(self, host, port):
        return self

    def login(self, user, pw):
        self.logged_in = user

    def sendmail(self, frm, rcpts, raw):
        from email import policy
        from email.parser import BytesParser
        from email.utils import parseaddr
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        claimed = parseaddr(str(msg["From"]))[1]
        if claimed.lower() not in {self.logged_in.lower(), *self.gmail.verified}:
            msg.replace_header("From", self.logged_in)
        filed = msg.as_bytes()
        self.sent.append((frm, list(rcpts), filed))
        self.gmail.put("[Gmail]/Sent Mail", filed, labels={"\\Sent"}, flags={"\\Seen"})
        return {}

    def quit(self):
        pass


class FakeSMTP:
    def __init__(self):
        self.sent = []
        self.logged_in = None

    def __call__(self, host, port):
        return self

    def login(self, user, pw):
        self.logged_in = user

    def sendmail(self, frm, rcpts, raw):
        self.sent.append((frm, list(rcpts), raw))
        return {}

    def quit(self):
        pass


# --------------------------------------------------------------------------
# DAV
# --------------------------------------------------------------------------

BASE = "https://dav.example"
NS = {"D": "DAV:", "C": "urn:ietf:params:xml:ns:caldav",
      "R": "urn:ietf:params:xml:ns:carddav", "CS": "http://calendarserver.org/ns/"}


class Coll:
    def __init__(self, path, name, kind, comps=("VEVENT",)):
        self.path, self.name, self.kind, self.comps = path, name, kind, comps
        self.items: dict[str, tuple[str, str]] = {}
        self.version = 0
        self.history: list[tuple[int, str, bool]] = []    # (version, name, deleted)

    @property
    def ctag(self):
        return f"ctag-{self.version}"

    def put(self, name, text):
        self.version += 1
        etag = '"' + hashlib.sha1(text.encode()).hexdigest()[:12] + '"'
        self.items[name] = (etag, text)
        self.history.append((self.version, name, False))
        return etag

    def delete(self, name):
        self.version += 1
        self.items.pop(name, None)
        self.history.append((self.version, name, True))


class FakeDAV(BaseAdapter):
    """A CalDAV/CardDAV server behind a requests adapter."""

    def __init__(self, *, sync=True, multiget=True):
        super().__init__()
        self.sync, self.multiget = sync, multiget
        self.colls: dict[str, Coll] = {}
        self.requests: list[tuple[str, str, dict, bytes]] = []
        self.add(Coll("/cal/me/personal/", "Personal", "cal", ("VEVENT",)))
        self.add(Coll("/cal/me/tasks/", "Tasks", "cal", ("VTODO",)))
        self.add(Coll("/card/me/default/", "Contacts", "card", ()))

    def add(self, coll):
        self.colls[coll.path] = coll
        return coll

    def session(self) -> requests.Session:
        s = requests.Session()
        s.mount(BASE, self)
        return s

    def client(self):
        from herald import dav
        return dav.Client(base_url=BASE, username="me@example.org", password="pw",
                          session=self.session())

    def coll(self, name) -> Coll:
        return next(c for c in self.colls.values() if c.name == name)

    def methods(self):
        return [m for m, *_ in self.requests]

    # --- requests adapter ----------------------------------------------------

    def close(self):
        pass

    def send(self, request, **kwargs):
        path = urllib.parse.unquote(urllib.parse.urlsplit(request.url).path)
        body = request.body or b""
        if isinstance(body, str):
            body = body.encode()
        self.requests.append((request.method, path, dict(request.headers), body))
        status, headers, content = self.handle(request.method, path, request.headers, body)
        r = requests.Response()
        r.status_code, r._content, r.url = status, content, request.url
        r.headers.update(headers)
        r.request = request
        return r

    def _ms(self, responses) -> bytes:
        out = ['<?xml version="1.0"?><D:multistatus xmlns:D="DAV:" '
               'xmlns:C="urn:ietf:params:xml:ns:caldav" '
               'xmlns:R="urn:ietf:params:xml:ns:carddav" '
               'xmlns:CS="http://calendarserver.org/ns/">']
        for href, props, status in responses:
            if status:
                out.append(f"<D:response><D:href>{href}</D:href><D:status>{status}</D:status></D:response>")
                continue
            out.append(f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>"
                       + "".join(props) + "</D:prop><D:status>HTTP/1.1 200 OK</D:status>"
                       "</D:propstat></D:response>")
        out.append("</D:multistatus>")
        return "".join(out).encode()

    def _find(self, path):
        for p, c in self.colls.items():
            if path.startswith(p):
                return c, path[len(p):]
        return None, None

    def handle(self, method, path, headers, body):
        if method == "PROPFIND":
            depth = headers.get("Depth", "0")
            if path in ("/.well-known/caldav", "/.well-known/carddav"):
                return 301, {"Location": "/principals/me/"}, b""
            if path in ("/", "/principals/me/"):
                return 207, {}, self._ms([(path, [
                    "<D:current-user-principal><D:href>/principals/me/</D:href></D:current-user-principal>",
                    "<C:calendar-home-set><D:href>/cal/me/</D:href></C:calendar-home-set>",
                    "<R:addressbook-home-set><D:href>/card/me/</D:href></R:addressbook-home-set>"], None)])
            if path in ("/cal/me/", "/card/me/") and depth == "1":
                rows = [(path, ["<D:resourcetype><D:collection/></D:resourcetype>"], None)]
                for c in self.colls.values():
                    if not c.path.startswith(path):
                        continue
                    rt = "<C:calendar/>" if c.kind == "cal" else "<R:addressbook/>"
                    props = [f"<D:resourcetype><D:collection/>{rt}</D:resourcetype>",
                             f"<D:displayname>{c.name}</D:displayname>",
                             f"<CS:getctag>{c.ctag}</CS:getctag>"]
                    if self.sync:
                        props.append(f"<D:sync-token>tok-{c.version}</D:sync-token>")
                    if c.comps:
                        props.append("<C:supported-calendar-component-set>"
                                     + "".join(f'<C:comp name="{x}"/>' for x in c.comps)
                                     + "</C:supported-calendar-component-set>")
                    rows.append((c.path, props, None))
                return 207, {}, self._ms(rows)
            coll, name = self._find(path)
            if coll is not None and not name:
                rows = [(coll.path, ["<D:resourcetype><D:collection/></D:resourcetype>"], None)]
                rows += [(coll.path + n, [f"<D:getetag>{e}</D:getetag>"], None)
                         for n, (e, _) in coll.items.items()]
                return 207, {}, self._ms(rows)
            return 404, {}, b""
        if method == "REPORT":
            coll, _ = self._find(path)
            root = ET.fromstring(body)
            tag = root.tag.split("}")[1]
            if tag == "sync-collection":
                if not self.sync:
                    return 403, {}, b""
                token = root.findtext("{DAV:}sync-token") or ""
                since = int(token.split("-")[1]) if token.startswith("tok-") else 0
                changed = {}
                for v, n, deleted in coll.history:
                    if v > since:
                        changed[n] = deleted
                rows = []
                for n, deleted in changed.items():
                    if deleted or n not in coll.items:
                        rows.append((coll.path + n, None, "HTTP/1.1 404 Not Found"))
                    else:
                        rows.append((coll.path + n, [f"<D:getetag>{coll.items[n][0]}</D:getetag>"], None))
                content = self._ms(rows).replace(
                    b"</D:multistatus>", f"<D:sync-token>tok-{coll.version}</D:sync-token></D:multistatus>".encode())
                return 207, {}, content
            data_tag = "R:address-data" if coll.kind == "card" else "C:calendar-data"
            if tag in ("calendar-multiget", "addressbook-multiget"):
                if not self.multiget:
                    return 501, {}, b""
                hrefs = [urllib.parse.unquote(h.text) for h in root.iter("{DAV:}href")]
                names = [h[len(coll.path):] for h in hrefs]
            else:   # calendar-query: every object, the client filters by time
                names = list(coll.items)
            rows = []
            for n in names:
                if n in coll.items:
                    e, t = coll.items[n]
                    t = t.replace("&", "&amp;").replace("<", "&lt;")
                    rows.append((coll.path + n, [f"<D:getetag>{e}</D:getetag>",
                                                 f"<{data_tag}>{t}</{data_tag}>"], None))
            return 207, {}, self._ms(rows)
        coll, name = self._find(path)
        if method == "GET":
            if coll is None or name not in coll.items:
                return 404, {}, b""
            e, t = coll.items[name]
            return 200, {"ETag": e}, t.encode()
        if method == "PUT":
            exists = name in coll.items
            if headers.get("If-None-Match") == "*" and exists:
                return 412, {}, b""
            if headers.get("If-Match") and (not exists or coll.items[name][0] != headers["If-Match"]):
                return 412, {}, b""
            etag = coll.put(name, body.decode())
            return (204 if exists else 201), {"ETag": etag}, b""
        if method == "DELETE":
            if headers.get("If-Match") and coll.items.get(name, ("",))[0] != headers["If-Match"]:
                return 412, {}, b""
            coll.delete(name)
            return 204, {}, b""
        if method == "MKCALENDAR":
            self.add(Coll(path if path.endswith("/") else path + "/",
                          re.search(r"<D:displayname>(.*?)</D:displayname>", body.decode()).group(1),
                          "cal", tuple(re.findall(r"comp name='(\w+)'", body.decode()))))
            return 201, {}, b""
        return 405, {}, b""


def vevent(uid, summary, start, end, *, extra="", rrule=None) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN", "BEGIN:VEVENT",
             f"UID:{uid}", "DTSTAMP:20261101T000000Z", f"SUMMARY:{summary}",
             f"DTSTART;TZID=America/New_York:{start}", f"DTEND;TZID=America/New_York:{end}"]
    if rrule:
        lines.append(f"RRULE:{rrule}")
    if extra:
        lines += extra.split("\n")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def vtodo(uid, summary, *, status="NEEDS-ACTION", due=None, extra="") -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN", "BEGIN:VTODO",
             f"UID:{uid}", "DTSTAMP:20261101T000000Z", f"SUMMARY:{summary}", f"STATUS:{status}"]
    if due:
        lines.append(f"DUE;VALUE=DATE:{due}")
    if extra:
        lines += extra.split("\n")
    lines += ["END:VTODO", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def vcard(uid, name, email, *, version="3.0") -> str:
    return ("BEGIN:VCARD\r\nVERSION:" + version + f"\r\nUID:{uid}\r\nFN:{name}\r\n"
            f"EMAIL;TYPE=INTERNET:{email}\r\nTEL:+1 555 0100\r\nORG:Acme\r\nEND:VCARD\r\n")
