"""The user's mail, calendar, tasks and contacts account, over open protocols.

Herald used to read all of this from Google through one OAuth token. It now
talks to a standards mailbox and calendar server (built for Purelymail, but
nothing here is Purelymail-only):

    IMAP     imap.purelymail.com:993, implicit TLS      reading mail, drafts,
                                                         keywords, folders
    SMTP     smtp.purelymail.com:465, implicit TLS      sending (red only)
             (587 with STARTTLS if configured)
    CalDAV   https://purelymail.com, discovered          events and VTODO tasks
    CardDAV  https://purelymail.com, discovered          contacts

Those defaults are Purelymail's documented ones (purelymail.com/docs/setup/
technical and /docs/webDav). Every host, port and URL is a setting, so another
provider works by changing config:

    mail.imap_host / mail.imap_port
    mail.smtp_host / mail.smtp_port / mail.smtp_security ("ssl" | "starttls")
    dav.url              where discovery starts (default https://purelymail.com)
    dav.caldav_url       skip discovery: a principal or calendar-home URL
    dav.carddav_url      the same for contacts

The credential is one login for all four protocols: `purelymail.username` (the
full address) and `purelymail.password` (an app password) in secrets.json.
Never print, log or commit either.

This module only connects and reads. Every write -- a keyword, a move, a draft,
an event, a task, a contact -- is in `pimwrite.py`, the one door, which logs it.
Sending is red and lives in `red.py`.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import imaplib
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email import policy as email_policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime

from . import config, mailtext

#: Fact sources. Neutral names: nothing downstream should care which provider.
MAIL, CALENDAR, TASKS, CONTACTS = "mail", "calendar", "tasks", "contacts"

DEFAULTS = {
    "mail.imap_host": "imap.purelymail.com",
    "mail.imap_port": 993,
    "mail.smtp_host": "smtp.purelymail.com",
    "mail.smtp_port": 465,
    "dav.url": "https://purelymail.com",
}

TIMEOUT = 45

#: Folders never read, by special-use flag or by (case-insensitive) name.
SKIP_USES = {"\\trash", "\\junk", "\\drafts"}
SKIP_NAMES = {"trash", "junk", "spam", "drafts", "deleted messages", "deleted items"}


class NotConfigured(RuntimeError):
    """No account credentials yet. Callers report this as off, not broken."""


def setting(key: str):
    value = config.get(key)
    return DEFAULTS.get(key) if value in (None, "") else value


def username() -> str:
    return str(config.secret("purelymail.username") or "").strip()


def password() -> str:
    return str(config.secret("purelymail.password") or "")


def credentials() -> tuple[str, str]:
    user, pw = username(), password()
    if not user or not pw:
        raise NotConfigured("no mail account yet: run `herald setup --step mail` "
                            "(secrets purelymail.username and purelymail.password)")
    return user, pw


def available() -> bool:
    return bool(username() and password())


def my_addresses() -> set[str]:
    """Every address that counts as the user: the login plus `mail.addresses`."""
    out = {a.lower() for a in (config.get("mail.addresses") or []) if a}
    if username():
        out.add(username().lower())
    if config.get("user.email"):
        out.add(str(config.get("user.email")).lower())
    return out


# --------------------------------------------------------------------------
# IMAP
# --------------------------------------------------------------------------

def _check(result, what: str):
    status, data = result
    if status != "OK":
        raise RuntimeError(f"IMAP {what} failed: {_short(data)}")
    return data


def _short(data) -> str:
    try:
        return b" ".join(d for d in data if isinstance(d, bytes)).decode("utf-8", "replace")[:200]
    except Exception:  # noqa: BLE001
        return "?"


@contextlib.contextmanager
def imap(factory=None, *, creds: tuple[str, str] | None = None):
    """A logged-in IMAP client, logged out afterwards.

    `factory` is for tests: a callable taking (host, port) and returning an
    object with imaplib's interface. `creds` tries a login not yet saved.
    """
    user, pw = creds or credentials()
    host, port = setting("mail.imap_host"), int(setting("mail.imap_port"))
    if factory is not None:
        client = factory(host, port)
    else:
        client = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(),
                                   timeout=TIMEOUT)
    try:
        try:
            _check(client.login(user, pw), "login")
        except imaplib.IMAP4.error:
            # Never echo the server's reply: some include the username.
            raise PermissionError("IMAP login failed; check the address and app password") from None
        yield client
    finally:
        with contextlib.suppress(Exception):
            client.logout()


def smtp(factory=None, *, creds: tuple[str, str] | None = None):
    """A logged-in SMTP client. The caller quits it. Only red.py sends."""
    user, pw = creds or credentials()
    host, port = setting("mail.smtp_host"), int(setting("mail.smtp_port"))
    security = (config.get("mail.smtp_security") or ("starttls" if port == 587 else "ssl")).lower()
    ctx = ssl.create_default_context()
    if factory is not None:
        client = factory(host, port)
    elif security == "starttls":
        client = smtplib.SMTP(host, port, timeout=TIMEOUT)
        client.starttls(context=ctx)
    else:
        client = smtplib.SMTP_SSL(host, port, context=ctx, timeout=TIMEOUT)
    try:
        client.login(user, pw)
    except smtplib.SMTPException:
        with contextlib.suppress(Exception):
            client.quit()
        raise PermissionError("SMTP login failed; check the address and app password") from None
    return client


# --- folder names ----------------------------------------------------------

def mutf7_decode(raw: str) -> str:
    """IMAP's modified UTF-7 (RFC 3501 5.1.3) to text."""
    def repl(m):
        chunk = m.group(1)
        if not chunk:
            return "&"
        b = chunk.replace(",", "/")
        b += "=" * (-len(b) % 4)
        return base64.b64decode(b).decode("utf-16-be")
    return re.sub(r"&([A-Za-z0-9+,]*)-", repl, raw)


def mutf7_encode(text: str) -> str:
    out, buf = [], []

    def flush():
        if buf:
            enc = base64.b64encode("".join(buf).encode("utf-16-be")).decode().rstrip("=")
            out.append("&" + enc.replace("/", ",") + "-")
            buf.clear()
    for ch in text:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def quote(raw: str) -> str:
    """A mailbox name as an IMAP quoted string."""
    return '"' + raw.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass(frozen=True)
class Folder:
    name: str                      # decoded, what a person reads
    raw: str                       # on the wire, modified UTF-7, unquoted
    flags: frozenset = field(default_factory=frozenset)   # lowercased

    @property
    def wire(self) -> str:
        return quote(self.raw)

    def use(self) -> str | None:
        for f in ("\\sent", "\\drafts", "\\trash", "\\junk", "\\archive", "\\all", "\\flagged"):
            if f in self.flags:
                return f
        return None


_LIST = re.compile(rb'\((?P<flags>[^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (?P<name>.+)$')


def folders(client) -> list[Folder]:
    """Every selectable folder."""
    data = _check(client.list(), "LIST")
    out = []
    for item in data or []:
        if item is None:
            continue
        if isinstance(item, tuple):
            # A literal name: (b'(\\HasNoChildren) "/" {5}', b'Inbox')
            head, lit = item
            m = _LIST.match(head.rstrip())
            if not m:
                continue
            flags, raw = m.group("flags"), lit
        else:
            m = _LIST.match(item.rstrip())
            if not m:
                continue
            flags, raw = m.group("flags"), m.group("name")
            if raw.startswith(b'"') and raw.endswith(b'"'):
                raw = re.sub(rb'\\(.)', rb'\1', raw[1:-1])
        flagset = frozenset(f.lower() for f in flags.decode("ascii", "replace").split())
        if "\\noselect" in flagset or "\\nonexistent" in flagset:
            continue
        raw_s = raw.decode("utf-8", "replace")
        out.append(Folder(name=mutf7_decode(raw_s), raw=raw_s, flags=flagset))
    return out


_FALLBACK = {"\\sent": ("Sent", "Sent Messages", "Sent Items", "INBOX.Sent"),
             "\\drafts": ("Drafts", "INBOX.Drafts"),
             "\\trash": ("Trash", "Deleted Messages", "INBOX.Trash"),
             "\\junk": ("Junk", "Spam", "INBOX.Junk"),
             "\\archive": ("Archive", "INBOX.Archive")}

_CONFIG_FOLDER = {"\\sent": "mail.sent_folder", "\\drafts": "mail.drafts_folder",
                  "\\trash": "mail.trash_folder", "\\junk": "mail.junk_folder",
                  "\\archive": "mail.archive_folder"}


def special(listed: list[Folder], use: str) -> Folder | None:
    """The folder with a special use (RFC 6154), else a configured or usual name."""
    named = config.get(_CONFIG_FOLDER.get(use, "")) if use in _CONFIG_FOLDER else None
    if named:
        for f in listed:
            if f.name == named:
                return f
    for f in listed:
        if use in f.flags:
            return f
    for name in _FALLBACK.get(use, ()):
        for f in listed:
            if f.name.lower() == name.lower():
                return f
    return None


def by_name(listed: list[Folder], name: str) -> Folder | None:
    if name.upper() == "INBOX":
        return next((f for f in listed if f.name.upper() == "INBOX"), None)
    return next((f for f in listed if f.name == name), None) or \
        next((f for f in listed if f.name.lower() == name.lower()), None)


def skipped(f: Folder) -> bool:
    return bool(f.flags & SKIP_USES) or f.name.lower() in SKIP_NAMES \
        or f.name.lower().split("/")[-1].split(".")[-1] in SKIP_NAMES


def reading(listed: list[Folder]) -> list[Folder]:
    """The folders the mail collector reads.

    `mail.folders` names them; the default is the inbox plus Sent, which is what
    "is anyone waiting on a reply from me" needs. `"*"` reads every selectable
    folder except Trash, Junk/Spam and Drafts.
    """
    wanted = config.get("mail.folders") or ["INBOX", "\\Sent"]
    if wanted == "*" or wanted == ["*"]:
        return [f for f in listed if not skipped(f)]
    out = []
    for name in wanted:
        f = special(listed, name.lower()) if name.startswith("\\") else by_name(listed, name)
        if f and f not in out and not skipped(f):
            out.append(f)
    return out


def select(client, folder: Folder, *, readonly: bool = True) -> str:
    """Select a folder and return its UIDVALIDITY."""
    _check(client.select(folder.wire, readonly=readonly), f"SELECT {folder.name}")
    typ, resp = client.response("UIDVALIDITY")
    if not resp or not resp[0]:
        raise RuntimeError(f"the server gave no UIDVALIDITY for {folder.name}")
    return resp[0].decode("ascii").strip()


def capabilities(client) -> set[str]:
    caps = getattr(client, "capabilities", ()) or ()
    return {c.decode() if isinstance(c, bytes) else str(c) for c in caps}


def search_uids(client, *criteria) -> list[int]:
    data = _check(client.uid("SEARCH", None, *criteria), "SEARCH")
    return sorted({int(u) for u in (data[0] or b"").split() if u.isdigit()})


_META = {
    "uid": re.compile(rb"UID (\d+)"),
    "flags": re.compile(rb"FLAGS \(([^)]*)\)"),
    "internaldate": re.compile(rb'INTERNALDATE "([^"]+)"'),
}


def _meta(head: bytes) -> dict:
    out = {}
    if m := _META["uid"].search(head):
        out["uid"] = int(m.group(1))
    if m := _META["flags"].search(head):
        out["flags"] = [f.decode("utf-8", "replace") for f in m.group(1).split()]
    if m := _META["internaldate"].search(head):
        try:
            out["internaldate"] = dt.datetime.strptime(
                m.group(1).decode(), "%d-%b-%Y %H:%M:%S %z").isoformat()
        except ValueError:
            pass
    return out


def fetch(client, uids: list[int], items: str = "(UID FLAGS INTERNALDATE BODY.PEEK[])",
          chunk: int = 25) -> dict[int, dict]:
    """{uid: {"flags": [...], "internaldate": iso, "raw": bytes}}.

    Servers order a FETCH response's items as they please, and FLAGS can arrive
    after the literal, so each message's metadata is everything between one
    tuple and the next.
    """
    out: dict[int, dict] = {}
    for i in range(0, len(uids), chunk):
        part = ",".join(str(u) for u in uids[i:i + chunk])
        data = _check(client.uid("FETCH", part, items), "FETCH")
        current = None
        for item in data or []:
            if isinstance(item, tuple):
                current = {"head": item[0], "raw": item[1]}
                meta = _meta(item[0])
                current.update(meta)
                if "uid" in meta:
                    out[meta["uid"]] = current
            elif isinstance(item, bytes):
                if current is not None and not re.match(rb"^\d+ \(", item):
                    meta = _meta(item)
                    current.update({k: v for k, v in meta.items() if k not in current})
                    if "uid" in meta and meta["uid"] not in out:
                        out[meta["uid"]] = current
                    current = None
                    continue
                meta = _meta(item)
                if "uid" in meta:
                    out[meta["uid"]] = {"head": item, **meta}
                current = None
    for v in out.values():
        v.pop("head", None)
    return out


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------

def mime_payload(msg) -> dict:
    """A parsed MIME message in the payload shape mailtext reads."""
    if msg.is_multipart():
        return {"mimeType": msg.get_content_type(),
                "parts": [mime_payload(part) for part in msg.iter_parts()]}
    try:
        raw = msg.get_payload(decode=True) or b""
    except Exception:  # noqa: BLE001
        raw = b""
    if msg.get_content_maintype() == "text":
        try:
            text = raw.decode(msg.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        raw = text.encode("utf-8")
    headers = []
    for name in ("Content-ID", "Content-Disposition"):
        if msg.get(name):
            headers.append({"name": name, "value": _header(msg, name)})
    return {"mimeType": msg.get_content_type(), "filename": msg.get_filename() or "",
            "headers": headers,
            "body": {"data": base64.urlsafe_b64encode(raw).decode(), "size": len(raw)}}


def _header(msg, name: str) -> str:
    try:
        value = msg.get(name)
    except Exception:  # noqa: BLE001 -- a malformed header must not lose the message
        return ""
    return str(value) if value is not None else ""


_MSGID = re.compile(r"<[^<>\s]+>")


def message_ids(value: str) -> list[str]:
    return _MSGID.findall(value or "")


def message_key(message_id: str, fallback: str) -> str:
    """The fact id for a message: stable across folders, filesystem-safe."""
    ident = (message_id or "").strip().lower() or fallback
    return hashlib.sha256(ident.encode()).hexdigest()[:32]


def thread_key(msg_id: str, references: str, in_reply_to: str) -> str:
    """The thread a message belongs to: the first message it refers back to."""
    refs = message_ids(references)
    root = refs[0] if refs else (message_ids(in_reply_to) or [msg_id or ""])[0]
    return hashlib.sha256((root or msg_id or "").strip().lower().encode()).hexdigest()[:24]


_NOREPLY = re.compile(
    r"(no[-_.]?reply|donotreply|do[-_.]?not[-_.]?reply|mailer-daemon|postmaster"
    r"|listserv|bounce|notification|@notifications?\.|automail|auto-confirm)", re.I)


def is_bulk(msg) -> bool:
    """Broadcast rather than correspondence: list or auto headers, or a no-reply sender."""
    if _header(msg, "List-Id") or _header(msg, "List-Unsubscribe"):
        return True
    if _header(msg, "Precedence").lower() in ("bulk", "list", "junk"):
        return True
    if _header(msg, "Auto-Submitted").lower() not in ("", "no"):
        return True
    return bool(_NOREPLY.search(_header(msg, "From")))


def parse(raw: bytes, *, internaldate: str | None = None) -> dict:
    """One message as the facts a collector stores. No folder state here."""
    msg = BytesParser(policy=email_policy.default).parsebytes(raw)
    payload = mime_payload(msg)
    text, body_format = mailtext.body(payload)
    when = None
    try:
        d = parsedate_to_datetime(_header(msg, "Date"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        when = d
    except (TypeError, ValueError, IndexError, OverflowError):
        pass
    if when is None and internaldate:
        when = dt.datetime.fromisoformat(internaldate)
    ts = when.astimezone(config.tz()).isoformat(timespec="seconds") if when else None
    sender = _header(msg, "From")
    mine = my_addresses()
    msg_id = (message_ids(_header(msg, "Message-ID")) or [""])[0]
    return {
        "ts": ts,
        "subject": _header(msg, "Subject"),
        "text": text,
        "body_format": body_format,
        "message_id": msg_id,
        "thread_id": thread_key(msg_id, _header(msg, "References"),
                                _header(msg, "In-Reply-To")),
        "from": sender,
        "to": _header(msg, "To"),
        "cc": _header(msg, "Cc"),
        "reply_to": _header(msg, "Reply-To"),
        "list_id": _header(msg, "List-Id"),
        "in_reply_to": _header(msg, "In-Reply-To"),
        "references": _header(msg, "References"),
        "from_me": any(a.lower() in mine for _, a in getaddresses([sender]) if a),
        "bulk": is_bulk(msg),
        "attachments": mailtext.attachments(payload),
        "payload": payload,
    }


# --------------------------------------------------------------------------
# The raw message cache: images and attachments without another round trip
# --------------------------------------------------------------------------

def cache_dir():
    return config.RAW / "mail"


def cache_path(key: str):
    return cache_dir() / f"{key}.eml"


def cache_put(key: str, raw: bytes) -> None:
    d = cache_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = cache_path(key)
    path.write_bytes(raw)
    path.chmod(0o600)


def cache_prune(days: int) -> int:
    import time  # noqa: PLC0415
    cutoff = time.time() - days * 86400
    n = 0
    d = cache_dir()
    if not d.is_dir():
        return 0
    for p in d.glob("*.eml"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n


def images(message_key_: str, destination, seen, settings, remaining):
    """The pictures in one cached message, for the scout cycle."""
    from . import mailimages  # noqa: PLC0415
    path = cache_path(message_key_)
    if not path.exists():
        return [], {"failed": 1}
    if not (settings["attachments"] or settings["remote"]) or remaining <= 0:
        return [], ({"over_limit": 1} if remaining <= 0 else {})
    msg = BytesParser(policy=email_policy.default).parsebytes(path.read_bytes())
    found = mailtext.images(mime_payload(msg))
    if not settings["attachments"]:
        found = [f for f in found if f["kind"] != "part"]
    return mailimages.collect(found, destination, seen=seen, remote=settings["remote"],
                              limit=min(settings["per_message"], remaining))


def store_task(con, *, list_id: str, list_name: str, task: dict) -> None:
    """One fact format for tasks the collector read and tasks Herald just wrote.

    `task` is `ical.todo_dict(...)` plus its resource name as `id`."""
    from . import db  # noqa: PLC0415
    deleted = bool(task.get("deleted"))
    db.put_fact(
        con, TASKS, "task", external_id=f"{list_id}::{task['id']}",
        ts=task.get("due"), title=task.get("title") or "(untitled)",
        body=task.get("notes") or None,
        data={
            "list": list_name,
            "list_id": list_id,
            "status": "deleted" if deleted else task.get("status", "needsAction"),
            "deleted": deleted,
            "completed": task.get("completed"),
            "parent": task.get("parent"),
            "updated": task.get("updated"),
            "uid": task.get("uid"),
            "etag": task.get("etag"),
            "assigned": bool(task.get("assigned")),
        },
    )


def recent(since: dt.datetime, *, folder: str = "INBOX", limit: int = 20,
           factory=None) -> list[dict]:
    """Messages that arrived in one folder since a moment, newest first. Read only.

    For callers that cannot wait for the collector (a verification code an
    account form is waiting on).
    """
    with imap(factory) as client:
        listed = folders(client)
        f = by_name(listed, folder) or special(listed, folder.lower())
        if f is None:
            return []
        select(client, f)
        day = (since.astimezone(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%d-%b-%Y")
        uids = search_uids(client, "SINCE", day)[-limit:]
        got = fetch(client, uids)
    out = []
    for uid in sorted(got, reverse=True):
        item = got[uid]
        if not item.get("raw"):
            continue
        parsed = parse(item["raw"], internaldate=item.get("internaldate"))
        arrived = item.get("internaldate") or parsed["ts"]
        try:
            if arrived and dt.datetime.fromisoformat(arrived) < since:
                continue
        except ValueError:
            pass
        parsed["uid"] = uid
        out.append(parsed)
    return out
