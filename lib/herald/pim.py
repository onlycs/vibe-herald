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

**More mail accounts.** Mail (not calendars or contacts) can come from more
than one account. The account above is the default, id `purelymail`, and
keeps working exactly as before. `mail.accounts` adds others:

    "mail": {"accounts": [
      {"id": "umd", "provider": "gmail", "address": "angad@umd.edu",
       "username": "angad@terpmail.umd.edu"}]}

with the login in secrets.json as `mail_accounts.<id>.username` (optional, it
falls back to the config `username`, then the address) and
`mail_accounts.<id>.password`. `provider` fills in servers and folders
(`purelymail`, `gmail`, or `imap` with every host given); any field can be
set per account: `imap_host`, `imap_port`, `smtp_host`, `smtp_port`,
`smtp_security`, `folders`, `sent_folder`, `drafts_folder`, `trash_folder`,
`save_sent`, `send_as_verified`, `aliases`, `enabled`. See `Account`.

**Gmail** (provider `gmail`) logs in with an app password over IMAP and SMTP;
the Google APIs stay out. Its labels are IMAP folders, and with X-GM-EXT-1 the
collector reads X-GM-MSGID (stable message ids), X-GM-THRID (Gmail's own
threads) and X-GM-LABELS. Gmail files sent mail itself, so nothing is appended
to Sent. And Gmail rewrites the From of a message to the login address unless
the From is a verified "Send mail as" alias: see `send_from` and red.py.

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
import json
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


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------

DEFAULT_ID = "purelymail"
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

#: What a provider fills in. `gmail`: Google's documented IMAP/SMTP servers;
#: Gmail saves sent mail itself; its Sent folder is found by special use
#: (`[Gmail]/Sent Mail`, or its translation).
PROVIDERS = {
    "purelymail": {"imap_host": "imap.purelymail.com", "imap_port": 993,
                   "smtp_host": "smtp.purelymail.com", "smtp_port": 465,
                   "folders": ["INBOX", "\\Sent"], "save_sent": True},
    "gmail": {"imap_host": "imap.gmail.com", "imap_port": 993,
              "smtp_host": "smtp.gmail.com", "smtp_port": 465,
              "folders": ["INBOX", "\\Sent"], "save_sent": False,
              "sent_folder": "[Gmail]/Sent Mail", "drafts_folder": "[Gmail]/Drafts",
              "trash_folder": "[Gmail]/Trash"},
    "imap": {"imap_port": 993, "smtp_port": 465, "folders": ["INBOX", "\\Sent"], "save_sent": True},
}


@dataclass(frozen=True)
class Account:
    """One mail account (`accounts()` builds them from config and secrets)."""
    id: str
    provider: str
    address: str                   # what mail arrives at and is sent as
    username: str                  # the IMAP/SMTP login
    password: str = field(default="", repr=False, compare=False)
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = ""        # ssl | starttls | "" (by port)
    folders: tuple = ("INBOX", "\\Sent")
    folder_names: tuple = ()       # ((special use, folder name), ...)
    save_sent: bool = True
    send_as_verified: bool | None = None
    aliases: tuple = ()
    default: bool = False

    @property
    def gmail(self) -> bool:
        return self.provider == "gmail"

    @property
    def configured(self) -> bool:
        return bool(self.username and self.password and self.imap_host)

    def named(self, use: str) -> str | None:
        return dict(self.folder_names).get(use)

    def label(self) -> str:
        """How the account is named to the user."""
        if self.username and self.username.lower() != self.address.lower():
            return f"{self.address} (signed in as {self.username})"
        return self.address or self.id


def _str(value) -> str:
    return str(value or "").strip()


def _build(spec: dict, *, default: bool) -> Account:
    ident = _str(spec.get("id")) or (DEFAULT_ID if default else "")
    provider = _str(spec.get("provider")) or ("purelymail" if default else "imap")
    if provider not in PROVIDERS:
        raise ValueError(f"mail account {ident!r}: unknown provider {provider!r} "
                         f"(one of {', '.join(PROVIDERS)})")
    base = dict(PROVIDERS[provider])
    base.update({k: v for k, v in spec.items() if v not in (None, "")})
    secret = f"mail_accounts.{ident}"
    if default:
        user = _str(config.secret(f"{secret}.username") or config.secret("purelymail.username")
                    or spec.get("username"))
        pw = str(config.secret(f"{secret}.password") or config.secret("purelymail.password") or "")
    else:
        user = _str(config.secret(f"{secret}.username") or spec.get("username") or spec.get("address"))
        pw = str(config.secret(f"{secret}.password") or "")
    address = _str(spec.get("address")) or user
    names = tuple((use, _str(base[key])) for use, key in
                  (("\\sent", "sent_folder"), ("\\drafts", "drafts_folder"),
                   ("\\trash", "trash_folder"), ("\\junk", "junk_folder"),
                   ("\\archive", "archive_folder")) if _str(base.get(key)))
    folders_ = base.get("folders") or ["INBOX", "\\Sent"]
    if isinstance(folders_, str):
        folders_ = [folders_]
    verified = base.get("send_as_verified")
    return Account(
        id=ident, provider=provider, address=address, username=user, password=pw,
        imap_host=_str(base.get("imap_host")), imap_port=int(base.get("imap_port") or 993),
        smtp_host=_str(base.get("smtp_host")), smtp_port=int(base.get("smtp_port") or 465),
        smtp_security=_str(base.get("smtp_security")).lower(), folders=tuple(folders_),
        folder_names=names, save_sent=bool(base.get("save_sent", True)),
        send_as_verified=verified if isinstance(verified, bool) else None,
        aliases=tuple(a for a in (base.get("aliases") or []) if a), default=default)


def _default_spec() -> dict:
    """The default account from the settings that predate `mail.accounts`."""
    return {"id": DEFAULT_ID, "provider": "purelymail",
            "address": config.get("mail.address"),
            "imap_host": setting("mail.imap_host"), "imap_port": setting("mail.imap_port"),
            "smtp_host": setting("mail.smtp_host"), "smtp_port": setting("mail.smtp_port"),
            "smtp_security": config.get("mail.smtp_security"),
            "folders": config.get("mail.folders"),
            "sent_folder": config.get("mail.sent_folder"),
            "drafts_folder": config.get("mail.drafts_folder"),
            "trash_folder": config.get("mail.trash_folder"),
            "junk_folder": config.get("mail.junk_folder"),
            "archive_folder": config.get("mail.archive_folder")}


def account_problems() -> list[str]:
    return accounts(_problems=True)  # type: ignore[return-value]


def accounts(*, _problems: bool = False) -> list[Account]:
    """Every mail account, the default first. Accounts that are switched off
    (`enabled: false`) or misconfigured are left out (`account_problems()`
    says why)."""
    problems: list[str] = []
    listed = config.get("mail.accounts") or []
    if not isinstance(listed, list):
        problems.append("mail.accounts must be a list")
        listed = []
    default_spec = _default_spec()
    extra = []
    for spec in listed:
        if not isinstance(spec, dict):
            problems.append("an entry of mail.accounts is not an object")
            continue
        ident = _str(spec.get("id"))
        if ident == DEFAULT_ID or spec.get("default"):
            # Settings for the default account itself.
            default_spec.update({k: v for k, v in spec.items() if k != "default"})
            default_spec["id"] = DEFAULT_ID
            continue
        extra.append(spec)
    out: list[Account] = []
    seen = set()
    for spec, is_default in [(default_spec, True)] + [(s, False) for s in extra]:
        ident = _str(spec.get("id"))
        if not _ID.match(ident):
            problems.append(f"mail account id {ident!r}: lowercase letters, digits, - and _")
            continue
        if ident in seen:
            problems.append(f"mail account id {ident!r} is used twice")
            continue
        seen.add(ident)
        if spec.get("enabled") is False:
            continue
        try:
            acct = _build(spec, default=is_default)
        except (ValueError, TypeError) as exc:
            problems.append(str(exc))
            continue
        if not acct.imap_host:
            problems.append(f"mail account {ident!r} has no imap_host")
            continue
        if not is_default and "@" not in acct.address:
            problems.append(f"mail account {ident!r} has no address")
            continue
        out.append(acct)
    return problems if _problems else out  # type: ignore[return-value]


def default_account() -> Account:
    found = accounts()
    if found and found[0].default:
        return found[0]
    return _build(_default_spec(), default=True)


def account(ref: str | Account | None = None) -> Account:
    """An account by id, address or login; None is the default. Facts from
    before multiple accounts name the default account by its login."""
    if isinstance(ref, Account):
        return ref
    if not ref:
        return default_account()
    ref_l = str(ref).strip().lower()
    for a in accounts():
        if ref_l in (a.id, a.address.lower(), a.username.lower()):
            return a
    raise LookupError(f"no mail account {ref!r} (see mail.accounts)")


def configured_accounts() -> list[Account]:
    return [a for a in accounts() if a.configured]


def username(acct: str | Account | None = None) -> str:
    return account(acct).username


def password(acct: str | Account | None = None) -> str:
    return account(acct).password


def credentials(acct: str | Account | None = None) -> tuple[str, str]:
    a = account(acct)
    if not a.username or not a.password:
        if a.default:
            raise NotConfigured("no mail account yet: run `herald setup --step mail` "
                                "(secrets purelymail.username and purelymail.password)")
        raise NotConfigured(f"mail account {a.id!r} has no login: secrets "
                            f"mail_accounts.{a.id}.username and .password")
    return a.username, a.password


def available(acct: str | Account | None = None) -> bool:
    try:
        a = account(acct)
    except LookupError:
        return False
    return bool(a.username and a.password)


def any_available() -> bool:
    return bool(configured_accounts())


def my_addresses() -> set[str]:
    """Every address that counts as the user: each account's address, login and
    aliases, plus `mail.addresses` and `user.email`."""
    out = {a.lower() for a in (config.get("mail.addresses") or []) if a}
    for a in accounts():
        for value in (a.address, a.username, *a.aliases):
            if value:
                out.add(value.lower())
    if config.get("user.email"):
        out.add(str(config.get("user.email")).lower())
    return out


def getaddr(value: str) -> str:
    from email.utils import parseaddr  # noqa: PLC0415
    return parseaddr(str(value or ""))[1]


def account_of_message(con, message_id: str | None) -> Account | None:
    """The account a message (by its Message-ID header) was read from, so a
    reply goes out from the account the thread came from."""
    import json  # noqa: PLC0415
    if not message_id:
        return None
    mid = message_id.strip()
    rows = con.execute("SELECT data FROM facts WHERE source=? AND kind='message'"
                       " AND json_extract(data,'$.message_id')=? ORDER BY ts DESC",
                       (MAIL, mid)).fetchall()
    for r in rows:
        ref = (json.loads(r["data"] or "{}")).get("account")
        try:
            return account(ref)
        except LookupError:
            continue
    return None


# --------------------------------------------------------------------------
# Sending as an address: what Gmail does to From
# --------------------------------------------------------------------------

def _send_as_path():
    return config.HOME / "run" / "mail-send-as.json"


def send_as_state() -> dict:
    import json  # noqa: PLC0415
    try:
        return json.loads(_send_as_path().read_text())
    except (OSError, ValueError):
        return {}


def record_send_as(acct: Account, address: str, delivered_from: str) -> str:
    """Remember what Gmail did with From. Returns "verified" or "rewritten"."""
    import json  # noqa: PLC0415
    import time  # noqa: PLC0415
    verdict = "verified" if delivered_from.lower() == address.lower() else "rewritten"
    state = send_as_state()
    state[f"{acct.id}:{address.lower()}"] = {"state": verdict, "from": delivered_from,
                                             "at": time.time()}
    path = _send_as_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1))
    return verdict


def send_from(acct: Account) -> tuple[str, str]:
    """(From address, a note for the approval card).

    Never spoofs. When the address and the login differ, Gmail delivers the
    address only if it is a verified "Send mail as" alias of the login; with
    any other From, Gmail replaces it with the login. Herald learns which
    from the first send (red.py checks the copy Gmail filed in Sent):

    - known verified, or `send_as_verified: true`: the address;
    - known rewritten, or `send_as_verified: false`: the login, said plainly;
    - not known yet: the address, with the card saying Gmail may show the login.
    """
    address, login = acct.address, acct.username
    if not login or address.lower() == login.lower():
        return address or login, ""
    if not acct.gmail:
        return address, ""
    known = (send_as_state().get(f"{acct.id}:{address.lower()}") or {}).get("state")
    if acct.send_as_verified is True or (acct.send_as_verified is None and known == "verified"):
        return address, ""
    if acct.send_as_verified is False or known == "rewritten":
        return login, (f"Sent as {login}: Gmail does not let this account send as {address} "
                       f"(add it under Gmail Settings > Accounts > Send mail as).")
    return address, (f"Gmail may show it as from {login} unless {address} is a verified "
                     f"\"Send mail as\" address of that account; Herald checks after sending.")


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
def imap(factory=None, *, creds: tuple[str, str] | None = None, acct: str | Account | None = None):
    """A logged-in IMAP client for one account (default: the default account),
    logged out afterwards.

    `factory` is for tests: a callable taking (host, port) and returning an
    object with imaplib's interface. `creds` tries a login not yet saved.
    """
    a = account(acct)
    user, pw = creds or credentials(a)
    host, port = a.imap_host, int(a.imap_port)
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


def smtp(factory=None, *, creds: tuple[str, str] | None = None, acct: str | Account | None = None):
    """A logged-in SMTP client for one account. The caller quits it. Only red.py sends."""
    a = account(acct)
    user, pw = creds or credentials(a)
    host, port = a.smtp_host, int(a.smtp_port)
    if not host:
        raise NotConfigured(f"mail account {a.id!r} has no smtp_host")
    security = (a.smtp_security or ("starttls" if port == 587 else "ssl")).lower()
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


def special(listed: list[Folder], use: str, acct: str | Account | None = None) -> Folder | None:
    """The folder with a special use (RFC 6154), else a configured or usual name."""
    named = account(acct).named(use) if use in _CONFIG_FOLDER else None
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


def reading(listed: list[Folder], acct: str | Account | None = None) -> list[Folder]:
    """The folders the mail collector reads.

    `mail.folders` names them; the default is the inbox plus Sent, which is what
    "is anyone waiting on a reply from me" needs. `"*"` reads every selectable
    folder except Trash, Junk/Spam and Drafts.
    """
    a = account(acct)
    wanted = list(a.folders) or ["INBOX", "\\Sent"]
    if wanted == ["*"]:
        return [f for f in listed if not skipped(f) and not _gmail_virtual(a, f)]
    out = []
    for name in wanted:
        f = special(listed, name.lower(), a) if name.startswith("\\") else by_name(listed, name)
        if f and f not in out and not skipped(f):
            out.append(f)
    return out


def _gmail_virtual(a: Account, f: Folder) -> bool:
    """Gmail's All Mail, Important and Starred hold copies of every message
    in other folders; reading them would read everything twice."""
    return a.gmail and bool(f.flags & {"\\all", "\\important", "\\flagged"})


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
    "uid": re.compile(rb"(?<![-\w])UID (\d+)"),
    "flags": re.compile(rb"(?<![-\w])FLAGS \(([^)]*)\)"),
    "internaldate": re.compile(rb'INTERNALDATE "([^"]+)"'),
    "gm_msgid": re.compile(rb"X-GM-MSGID (\d+)"),
    "gm_thrid": re.compile(rb"X-GM-THRID (\d+)"),
}
_GM_LABELS = re.compile(rb"X-GM-LABELS \(")
_ATOM = re.compile(rb'"((?:[^"\\]|\\.)*)"|([^\s()"]+)')

GMAIL_FETCH = "(UID FLAGS INTERNALDATE X-GM-MSGID X-GM-THRID X-GM-LABELS BODY.PEEK[])"
GMAIL_FLAGS = "(UID FLAGS X-GM-LABELS)"


def gm_labels(head: bytes) -> list[str] | None:
    """X-GM-LABELS (a parenthesised list of atoms and quoted strings)."""
    m = _GM_LABELS.search(head)
    if not m:
        return None
    rest = head[m.end():]
    depth, end, quoted, esc = 1, None, False, False
    for i, ch in enumerate(rest):
        c = bytes([ch])
        if quoted:
            if esc:
                esc = False
            elif c == b"\\":
                esc = True
            elif c == b'"':
                quoted = False
            continue
        if c == b'"':
            quoted = True
        elif c == b"(":
            depth += 1
        elif c == b")":
            depth -= 1
            if depth == 0:
                end = i
                break
    body = rest[:end] if end is not None else rest
    out = []
    for q, atom in _ATOM.findall(body):
        raw = re.sub(rb'\\(.)', rb'\1', q) if q else atom
        out.append(mutf7_decode(raw.decode("utf-8", "replace")))
    return out


def has_gmail_ext(client) -> bool:
    return "X-GM-EXT-1" in {c.upper() for c in capabilities(client)}


def _meta(head: bytes) -> dict:
    out = {}
    for key in ("gm_msgid", "gm_thrid"):
        if m := _META[key].search(head):
            out[key] = m.group(1).decode()
    labels = gm_labels(head)
    if labels is not None:
        out["gm_labels"] = labels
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


def _salt(acct) -> str:
    """Keys of the default account are what they always were; any other
    account's are salted with its id, so the same message in two accounts is
    two facts and two threads."""
    if acct is None:
        return ""
    a = account(acct)
    return "" if a.default else f"{a.id}\0"


def message_key(message_id: str, fallback: str, acct: str | Account | None = None,
                gm_msgid: str | None = None) -> str:
    """The fact id for a message: stable across folders, filesystem-safe.
    Gmail's X-GM-MSGID, when there is one, is the stable id."""
    ident = (f"gm:{gm_msgid}" if gm_msgid else (message_id or "").strip().lower()) or fallback
    return hashlib.sha256((_salt(acct) + ident).encode()).hexdigest()[:32]


def thread_key(msg_id: str, references: str, in_reply_to: str,
               acct: str | Account | None = None, gm_thrid: str | None = None) -> str:
    """The thread a message belongs to: Gmail's X-GM-THRID when there is one,
    else the first message it refers back to."""
    if gm_thrid:
        return hashlib.sha256((_salt(acct) + f"gmthr:{gm_thrid}").encode()).hexdigest()[:24]
    refs = message_ids(references)
    root = refs[0] if refs else (message_ids(in_reply_to) or [msg_id or ""])[0]
    return hashlib.sha256((_salt(acct) + (root or msg_id or "").strip().lower()).encode()).hexdigest()[:24]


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


def parse(raw: bytes, *, internaldate: str | None = None, acct: str | Account | None = None,
          gm_thrid: str | None = None) -> dict:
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
                                _header(msg, "In-Reply-To"), acct, gm_thrid),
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
           factory=None, acct: str | Account | None = None) -> list[dict]:
    """Messages that arrived in one folder since a moment, newest first. Read only.

    For callers that cannot wait for the collector (a verification code an
    account form is waiting on).
    """
    a = account(acct)
    with imap(factory, acct=a) as client:
        listed = folders(client)
        f = by_name(listed, folder) or special(listed, folder.lower(), a)
        if f is None:
            return []
        validity = select(client, f)
        day = (since.astimezone(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%d-%b-%Y")
        uids = search_uids(client, "SINCE", day)[-limit:]
        got = fetch(client, uids, items=GMAIL_FETCH) if a.gmail and has_gmail_ext(client) else fetch(client, uids)
    out = []
    for uid in sorted(got, reverse=True):
        item = got[uid]
        if not item.get("raw"):
            continue
        parsed = parse(item["raw"], internaldate=item.get("internaldate"), acct=a,
                       gm_thrid=item.get("gm_thrid"))
        parsed["account"] = a.id
        parsed["id"] = message_key(parsed["message_id"], f"{a.username}:{f.name}:{validity}:{uid}", a,
                                   item.get("gm_msgid"))
        arrived = item.get("internaldate") or parsed["ts"]
        try:
            if arrived and dt.datetime.fromisoformat(arrived) < since:
                continue
        except ValueError:
            pass
        parsed["uid"] = uid
        out.append(parsed)
    return out


# --------------------------------------------------------------------------
# Fact shape (shared by the collector and live reads) and which facts the
# digest, awaiting-reply and other mail views may show
# --------------------------------------------------------------------------

TRASH_NAMES = {"trash", "deleted messages", "deleted items", "bin"}
JUNK_NAMES = {"junk", "spam", "bulk mail", "junk e-mail", "junk email"}

#: The WHERE clause every view of mail facts uses (digest, awaiting reply,
#: scout, deadlines, opportunities). A fact read on demand from a folder the
#: collector does not read (`collected` false), or one in Trash or Junk, is
#: not new mail and is not waiting on a reply. Facts from before `collected`
#: existed count as collected.
VIEW_SQL = ("COALESCE(json_extract(data, '$.collected'), 1) = 1"
            " AND COALESCE(json_extract(data, '$.in_trash'), 0) = 0"
            " AND COALESCE(json_extract(data, '$.in_spam'), 0) = 0")


def in_views(data: dict) -> bool:
    """VIEW_SQL, for a fact's data already loaded."""
    return data.get("collected", True) is not False and not data.get("in_trash") \
        and not data.get("in_spam")


def _leaf(name: str) -> str:
    return name.lower().split("/")[-1].split(".")[-1]


def flags_state(flags: list[str], gm_labels: list[str] | None = None) -> dict:
    """What a folder's flags say. Gmail's labels (X-GM-LABELS, without its
    system ones like \\Inbox) count as keywords."""
    lowered = {f.lower() for f in flags}
    keywords = sorted({f for f in flags if not f.startswith("\\") and not f.startswith("$")}
                      | {g for g in (gm_labels or []) if not g.startswith("\\")})
    return {"unread": "\\seen" not in lowered, "flagged": "\\flagged" in lowered,
            "answered": "\\answered" in lowered, "keywords": keywords}


def derive(data: dict, folders: dict) -> dict:
    """Location-dependent fields, from the set of folders the message is in.
    `folders` maps folder names to Folder (for their special use)."""
    locs = data.get("locations") or {}
    names = list(locs)
    uses = {n: folders[n].use() if n in folders else None for n in names}
    data["in_inbox"] = any(n.upper() == "INBOX" for n in names)
    data["in_sent"] = any(u == "\\sent" for u in uses.values())
    data["in_trash"] = any(u == "\\trash" or _leaf(n) in TRASH_NAMES for n, u in uses.items())
    data["in_spam"] = any(u == "\\junk" or _leaf(n) in JUNK_NAMES for n, u in uses.items())
    primary = next((n for n in names if n.upper() == "INBOX"), names[0] if names else None)
    data["folder"] = primary
    if primary:
        data["uid"] = locs[primary].get("uid")
        data["uidvalidity"] = locs[primary].get("uidvalidity")
    keywords = set()
    for loc in locs.values():
        keywords |= set(loc.get("keywords") or [])
    data["labels"] = sorted(keywords | set(names))
    data["unread"] = any(loc.get("unread") for loc in locs.values()) if locs else data.get("unread", False)
    return data


def message_data(parsed: dict, acct: Account, locations: dict, *, sent: bool = False,
                 gm: dict | None = None) -> dict:
    """A message fact's data, before `derive`."""
    text = parsed["text"]
    data = {
        "snippet": mailtext.compact(text)[:300],
        "body_format": parsed["body_format"],
        "body_truncated": len(text) > mailtext.MAX_CHARS,
        "attachments": parsed["attachments"],
        "thread_id": parsed["thread_id"],
        "message_id": parsed["message_id"],
        "from": parsed["from"], "to": parsed["to"], "cc": parsed["cc"],
        "reply_to": parsed["reply_to"], "list_id": parsed["list_id"],
        "in_reply_to": parsed["in_reply_to"], "references": parsed["references"],
        "from_me": parsed["from_me"] or sent,
        "bulk": parsed["bulk"],
        "account": acct.id,
        "account_address": acct.address,
        "locations": locations,
    }
    if gm:
        data.update({k: gm[k] for k in ("gm_msgid", "gm_thrid") if gm.get(k)})
    return data


# --------------------------------------------------------------------------
# Live reads of any folder, on demand (`herald mail show --folder/--uid`)
# --------------------------------------------------------------------------

def find_folder(listed: list[Folder], name: str, acct: str | Account | None = None) -> Folder | None:
    """A folder by name, or by special use (\\Trash, \\Junk, \\Archive)."""
    if name.startswith("\\"):
        return special(listed, name.lower(), acct)
    return by_name(listed, name) or special(listed, "\\" + name.lower(), acct)


def _key_for(head: bytes, a: Account, fallback: str, gm_msgid: str | None) -> str:
    msg = BytesParser(policy=email_policy.default).parsebytes(head or b"")
    return message_key((message_ids(_header(msg, "Message-ID")) or [""])[0], fallback, a, gm_msgid)


def live(*, folder: str, uid: int | None = None, key: str | None = None,
         acct: str | Account | None = None, days: int | None = 365, factory=None) -> dict:
    """One message from any folder, read over IMAP without changing it: the
    folder is EXAMINEd (read only) and the body fetched with BODY.PEEK, so the
    server never sets \\Seen. Name it by UID, or by the id `mail list` prints
    (searched among the folder's messages of the last `days`, or all of them
    with days None).

    Returns {"account", "folder", "folder_use", "uid", "uidvalidity", "flags",
    "key", "raw", "parsed", "gm"}; LookupError if there is no such message."""
    if uid is None and not key:
        raise ValueError("name the message: an id from `mail list`, or --uid")
    a = account(acct)
    with imap(factory, acct=a) as client:
        listed = folders(client)
        f = find_folder(listed, folder, a)
        if f is None:
            raise LookupError(f"no folder {folder!r} in {a.id}; `herald mail folders` lists them")
        validity = select(client, f, readonly=True)
        gmail = a.gmail and has_gmail_ext(client)
        if uid is None:
            uids = search_uids(client, "SINCE", _since_day(days)) if days else search_uids(client, "ALL")
            items = ("(UID X-GM-MSGID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])" if gmail
                     else "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            heads = fetch(client, uids, items=items, chunk=200) if uids else {}
            uid = next((u for u, it in sorted(heads.items(), reverse=True)
                        if _key_for(it.get("raw") or b"", a, f"{a.username}:{f.name}:{validity}:{u}",
                                    it.get("gm_msgid")) == key), None)
            if uid is None:
                span = f"the last {days} days" if days else "it"
                raise LookupError(f"no message {key} in {f.name} ({span}); `herald mail list --folder "
                                  f"{f.name!r}` prints the ids, or use --uid")
        got = fetch(client, [int(uid)], items=GMAIL_FETCH if gmail else
                    "(UID FLAGS INTERNALDATE BODY.PEEK[])")
    item = got.get(int(uid))
    if not item or not item.get("raw"):
        raise LookupError(f"no message with UID {uid} in {f.name}")
    parsed = parse(item["raw"], internaldate=item.get("internaldate"), acct=a,
                   gm_thrid=item.get("gm_thrid") if gmail else None)
    found = message_key(parsed["message_id"], f"{a.username}:{f.name}:{validity}:{uid}", a,
                        item.get("gm_msgid") if gmail else None)
    gm = {k: item.get(k) for k in ("gm_msgid", "gm_thrid", "gm_labels")} if gmail else None
    return {"account": a, "folder": f, "folder_use": f.use(), "uid": int(uid), "uidvalidity": validity,
            "flags": item.get("flags") or [], "key": found, "raw": item["raw"], "parsed": parsed,
            "gm": gm, "listed": {x.name: x for x in listed}}


def _since_day(days: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%d-%b-%Y")


def store_live(con, item: dict) -> str:
    """Upsert a live read as a mail fact, so `mail move/label/read/trash` and
    later `show` find it. A message the collector never saw is marked
    `collected: false`, which keeps it out of every mail view (VIEW_SQL);
    `data.folder` is the folder it was read in. Returns the fact's id."""
    from . import db  # noqa: PLC0415
    a, f = item["account"], item["folder"]
    row = con.execute("SELECT data FROM facts WHERE source='mail' AND kind='message' AND external_id=?",
                      (item["key"],)).fetchone()
    old = json.loads(row["data"] or "{}") if row else {}
    locations = dict(old.get("locations") or {})
    locations[f.name] = {"uid": item["uid"], "uidvalidity": item["uidvalidity"],
                         **flags_state(item["flags"], (item.get("gm") or {}).get("gm_labels"))}
    data = message_data(item["parsed"], a, locations, sent=f.use() == "\\sent", gm=item.get("gm"))
    data["collected"] = bool(old.get("collected", True)) if row else False
    derive(data, item.get("listed") or {f.name: f})
    # Where it was just seen is where it is.
    data["folder"], data["uid"], data["uidvalidity"] = f.name, item["uid"], item["uidvalidity"]
    data["read_live_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    text = item["parsed"]["text"]
    db.put_fact(con, "mail", "message", external_id=item["key"], ts=item["parsed"]["ts"],
                title=item["parsed"]["subject"], body=text[:mailtext.MAX_CHARS] or None, data=data)
    cache_put(item["key"], item["raw"])
    return item["key"]
