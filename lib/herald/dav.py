"""Reading CalDAV and CardDAV: discovery, listings, and change detection.

Read only, deliberately. The methods this client will send are PROPFIND,
REPORT, GET and OPTIONS; `request()` refuses anything else, so the only code
that can PUT, DELETE or MKCALENDAR is `pimwrite.py`, where it is logged.

Discovery follows RFC 6764 and RFC 4791/6352: start from one URL (`dav.url`,
Purelymail's is https://purelymail.com), PROPFIND `/.well-known/caldav` (or
`carddav`) for `current-user-principal`, then the principal for
`calendar-home-set` / `addressbook-home-set`, then the home, depth 1, for the
collections in it. `dav.caldav_url` and `dav.carddav_url` skip straight to a
known principal or home.

Change detection, cheapest first:

1. `sync-collection` (RFC 6578) with the stored sync token: only what changed.
2. The collection's `getctag` (CalendarServer extension): unchanged means skip.
3. A depth-1 `getetag` listing compared with the stored etags.

Purelymail documents "only the basic CalDAV RFC 4791", so (1) may be refused;
the collectors fall back to (2) and (3) without complaint.
"""

from __future__ import annotations

import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import requests

from . import pim

NS = {
    "d": "DAV:",
    "c": "urn:ietf:params:xml:ns:caldav",
    "card": "urn:ietf:params:xml:ns:carddav",
    "cs": "http://calendarserver.org/ns/",
    "ical": "http://apple.com/ns/ical/",
}
for _p, _u in NS.items():
    ET.register_namespace(_p if _p != "d" else "D", _u)

def _qname(prop: str) -> str:
    """The element name for a "prefix:local" property in a PROPFIND body.

    Only the DAV: prefix is rewritten (to the declared `D`). A substring
    replace once turned "card:addressbook-home-set" into "carD:...", an
    undeclared prefix, and Purelymail rejected the body with 400.
    """
    prefix, _, local = prop.partition(":")
    return f"D:{local}" if prefix == "d" else prop


READ_METHODS = {"PROPFIND", "REPORT", "GET", "OPTIONS", "HEAD"}
TIMEOUT = 45
MAX_REDIRECTS = 5


class DavError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SyncUnsupported(DavError):
    """The server refused sync-collection, or the token is no longer valid."""


def _q(tag: str) -> str:
    prefix, local = tag.split(":", 1)
    return f"{{{NS[prefix]}}}{local}"


@dataclass
class Collection:
    url: str
    name: str
    kind: str                       # "calendar" | "addressbook"
    ctag: str | None = None
    sync_token: str | None = None
    components: tuple = ()          # VEVENT, VTODO, ...
    color: str | None = None
    timezone: str | None = None
    writable: bool = True
    extra: dict = field(default_factory=dict)


class Client:
    """One account's DAV session. `session` is injectable for tests."""

    def __init__(self, *, base_url: str | None = None, username: str | None = None,
                 password: str | None = None, session: requests.Session | None = None):
        if username is None or password is None:
            username, password = pim.credentials()
        self.base = (base_url or pim.setting("dav.url")).rstrip("/") + "/"
        self.session = session or requests.Session()
        self.session.auth = (username, password)
        self.session.headers.setdefault("User-Agent", "herald-pim/1")

    # --- transport ----------------------------------------------------------

    def url(self, href: str, base: str | None = None) -> str:
        return urllib.parse.urljoin(base or self.base, href)

    def request(self, method: str, url: str, *, body: str | bytes | None = None,
                headers: dict | None = None, ok=(200, 207)) -> requests.Response:
        """A read. Redirects are followed by hand so PROPFIND stays PROPFIND
        (requests would turn a 301/302 into a GET)."""
        method = method.upper()
        if method not in READ_METHODS:
            raise PermissionError(f"dav.Client reads only; {method} belongs in pimwrite")
        h = {"Content-Type": "application/xml; charset=utf-8"} if body else {}
        h.update(headers or {})
        for _ in range(MAX_REDIRECTS + 1):
            r = self.session.request(method, url, data=body, headers=h,
                                     timeout=TIMEOUT, allow_redirects=False)
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                url = self.url(r.headers["Location"], url)
                continue
            r.final_url = url
            if r.status_code == 401:
                raise PermissionError("DAV login failed; check the address and app password")
            if r.status_code not in ok:
                raise DavError(f"{method} {urllib.parse.urlsplit(url).path} answered "
                               f"{r.status_code}", r.status_code)
            return r
        raise DavError(f"{method} {url}: too many redirects")

    def propfind(self, url: str, props: list[str], depth: str = "0") -> list[dict]:
        body = ("<?xml version='1.0' encoding='utf-8'?><D:propfind xmlns:D='DAV:' "
                + " ".join(f"xmlns:{p}='{u}'" for p, u in NS.items() if p != "d")
                + "><D:prop>" + "".join(f"<{_qname(p)}/>" for p in props)
                + "</D:prop></D:propfind>")
        r = self.request("PROPFIND", url, body=body, headers={"Depth": depth})
        return parse_multistatus(r.content, r.final_url)

    # --- discovery ----------------------------------------------------------

    def _href_prop(self, url: str, prop: str) -> str | None:
        for item in self.propfind(url, [prop]):
            hrefs = item["props"].get(prop)
            if isinstance(hrefs, list) and hrefs:
                return self.url(hrefs[0], item.get("_base", url))
        return None

    def principal(self, kind: str) -> str:
        """The current user's principal URL, for `caldav` or `carddav`."""
        explicit = pim.setting(f"dav.{kind}_url")
        starts = [explicit] if explicit else []
        starts += [self.url(f"/.well-known/{kind}"), self.base]
        last: Exception | None = None
        for start in starts:
            try:
                found = self._href_prop(start, "d:current-user-principal")
            except (DavError, requests.RequestException) as exc:
                last = exc
                continue
            if found:
                return found
            if start == explicit:
                return explicit
        raise DavError(f"could not discover the {kind} principal from {self.base}"
                       + (f" ({last})" if last else ""))

    def home(self, kind: str) -> str:
        """The calendar or address book home set."""
        prop = "c:calendar-home-set" if kind == "caldav" else "card:addressbook-home-set"
        principal = self.principal(kind)
        found = self._href_prop(principal, prop)
        return found or principal

    def collections(self, kind: str) -> list[Collection]:
        """Every calendar (kind="caldav") or address book (kind="carddav")."""
        home = self.home(kind)
        props = ["d:resourcetype", "d:displayname", "cs:getctag", "d:sync-token",
                 "c:supported-calendar-component-set", "ical:calendar-color",
                 "d:current-user-privilege-set"]
        out = []
        for item in self.propfind(home, props, depth="1"):
            types = item["props"].get("d:resourcetype") or []
            if kind == "caldav" and "c:calendar" not in types:
                continue
            if kind == "carddav" and "card:addressbook" not in types:
                continue
            comps = tuple(item["props"].get("c:supported-calendar-component-set") or ())
            privs = item["props"].get("d:current-user-privilege-set")
            writable = True if privs is None else bool(
                {"d:write", "d:write-content", "d:all", "d:bind"} & set(privs))
            name = item["props"].get("d:displayname") or \
                urllib.parse.unquote(item["href"].rstrip("/").rsplit("/", 1)[-1])
            out.append(Collection(
                url=item["href"], name=name,
                kind="calendar" if kind == "caldav" else "addressbook",
                ctag=item["props"].get("cs:getctag"),
                sync_token=item["props"].get("d:sync-token"),
                components=comps or (("VEVENT", "VTODO") if kind == "caldav" else ()),
                color=item["props"].get("ical:calendar-color"),
                writable=writable))
        return out

    # --- change detection ---------------------------------------------------

    def sync(self, url: str, token: str | None) -> tuple[dict, set, str]:
        """RFC 6578: ({href: etag} changed, {href} removed, new token)."""
        body = ("<?xml version='1.0' encoding='utf-8'?>"
                "<D:sync-collection xmlns:D='DAV:'>"
                f"<D:sync-token>{_xml_escape(token or '')}</D:sync-token>"
                "<D:sync-level>1</D:sync-level>"
                "<D:prop><D:getetag/></D:prop></D:sync-collection>")
        try:
            r = self.request("REPORT", url, body=body, headers={"Depth": "1"})
        except DavError as exc:
            raise SyncUnsupported(str(exc), exc.status) from None
        changed, removed = {}, set()
        root = ET.fromstring(r.content)
        for resp in root.findall(_q("d:response")):
            href = self.url(resp.findtext(_q("d:href")) or "", url)
            status = resp.findtext(_q("d:status")) or ""
            if " 404" in status:
                removed.add(href)
                continue
            if _same(href, url):
                continue
            etag = None
            for ps in resp.findall(_q("d:propstat")):
                if " 200" in (ps.findtext(_q("d:status")) or " 200"):
                    etag = ps.findtext(f"{_q('d:prop')}/{_q('d:getetag')}") or etag
            changed[href] = etag
        new = root.findtext(_q("d:sync-token"))
        if not new:
            raise SyncUnsupported("sync-collection answered without a token")
        return changed, removed, new

    def etags(self, url: str) -> dict[str, str]:
        """{href: etag} for every member of a collection."""
        out = {}
        for item in self.propfind(url, ["d:getetag", "d:resourcetype"], depth="1"):
            if _same(item["href"], url) or "d:collection" in (item["props"].get("d:resourcetype") or []):
                continue
            out[item["href"]] = item["props"].get("d:getetag")
        return out

    def multiget(self, url: str, hrefs: list[str], kind: str = "caldav",
                 chunk: int = 50) -> dict[str, tuple[str | None, str]]:
        """{href: (etag, text)}. Falls back to one GET each if REPORT is refused."""
        out: dict[str, tuple[str | None, str]] = {}
        if kind == "caldav":
            tag, data = "C:calendar-multiget", "C:calendar-data"
            ns = "xmlns:C='urn:ietf:params:xml:ns:caldav'"
        else:
            tag, data = "C:addressbook-multiget", "C:address-data"
            ns = "xmlns:C='urn:ietf:params:xml:ns:carddav'"
        for i in range(0, len(hrefs), chunk):
            part = hrefs[i:i + chunk]
            body = (f"<?xml version='1.0' encoding='utf-8'?><{tag} xmlns:D='DAV:' {ns}>"
                    f"<D:prop><D:getetag/><{data}/></D:prop>"
                    + "".join(f"<D:href>{_xml_escape(urllib.parse.urlsplit(h).path)}</D:href>"
                              for h in part)
                    + f"</{tag}>")
            try:
                r = self.request("REPORT", url, body=body, headers={"Depth": "1"})
                got = parse_multistatus(r.content, r.final_url)
            except DavError:
                got = None
            if got is None:
                for h in part:
                    with _suppress_missing():
                        out[h] = self.get(h)
                continue
            prop = "c:calendar-data" if kind == "caldav" else "card:address-data"
            for item in got:
                text = item["props"].get(prop)
                if text:
                    out[item["href"]] = (item["props"].get("d:getetag"), text)
        return out

    def get(self, href: str) -> tuple[str | None, str]:
        r = self.request("GET", self.url(href), ok=(200,))
        return r.headers.get("ETag"), r.content.decode("utf-8", "replace")

    def query(self, url: str, start, end, component: str = "VEVENT") -> dict[str, tuple[str | None, str]]:
        """calendar-query with a time range: {href: (etag, text)}.

        Falls back to every object in the collection when the server will not
        filter; the caller filters by time itself either way.
        """
        def stamp(t):
            return t.astimezone(_utc()).strftime("%Y%m%dT%H%M%SZ")
        body = ("<?xml version='1.0' encoding='utf-8'?>"
                "<C:calendar-query xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
                "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
                "<C:filter><C:comp-filter name='VCALENDAR'>"
                f"<C:comp-filter name='{component}'>"
                f"<C:time-range start='{stamp(start)}' end='{stamp(end)}'/>"
                "</C:comp-filter></C:comp-filter></C:filter></C:calendar-query>")
        try:
            r = self.request("REPORT", url, body=body, headers={"Depth": "1"})
            got = parse_multistatus(r.content, r.final_url)
            out = {i["href"]: (i["props"].get("d:getetag"), i["props"]["c:calendar-data"])
                   for i in got if i["props"].get("c:calendar-data")}
            missing = [i["href"] for i in got
                       if not i["props"].get("c:calendar-data") and not _same(i["href"], url)]
            if missing:
                out.update(self.multiget(url, missing))
            return out
        except DavError:
            return self.multiget(url, list(self.etags(url)))


def changes(client: Client, coll: Collection, prev: dict | None, *,
            force: bool = False) -> tuple[set, set, dict, str]:
    """What changed in one collection since `prev` (a cursor this returned).

    Returns (changed hrefs, removed hrefs, new cursor, mode), mode being
    "unchanged" (the ctag says so), "sync" (RFC 6578), "etag" (listing
    compared) or "full" (no usable cursor: every href is "changed").
    """
    prev = prev or {}
    known: dict = dict(prev.get("etags") or {})
    if not force and prev and coll.ctag and prev.get("ctag") == coll.ctag:
        return set(), set(), prev, "unchanged"
    if not force and prev.get("sync_token"):
        try:
            changed, removed, token = client.sync(coll.url, prev["sync_token"])
        except SyncUnsupported:
            pass
        else:
            for h in removed:
                known.pop(h, None)
            real = {h for h, e in changed.items() if e is None or known.get(h) != e}
            for h, e in changed.items():
                known[h] = e
            return real, set(removed), {"ctag": coll.ctag, "sync_token": token,
                                        "etags": known}, "sync"
    listing = client.etags(coll.url)
    if force or not prev:
        changed = set(listing)
        mode = "full"
    else:
        changed = {h for h, e in listing.items() if known.get(h) != e or e is None}
        mode = "etag"
    removed = set(known) - set(listing)
    token = coll.sync_token
    return changed, removed, {"ctag": coll.ctag, "sync_token": token, "etags": listing}, mode


class _suppress_missing:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return exc_type is not None and issubclass(exc_type, DavError) and \
            getattr(exc, "status", None) in (404, 410)


def _utc():
    import datetime as dt  # noqa: PLC0415
    return dt.timezone.utc


def _xml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("'", "&apos;"))


def _same(a: str, b: str) -> bool:
    pa = urllib.parse.unquote(urllib.parse.urlsplit(a).path).rstrip("/")
    pb = urllib.parse.unquote(urllib.parse.urlsplit(b).path).rstrip("/")
    return pa == pb


def path_key(url: str) -> str:
    """A URL reduced to the part that identifies a resource on its server."""
    return urllib.parse.unquote(urllib.parse.urlsplit(url).path)


def _prop_value(el: ET.Element):
    """A property's value: text, a list of hrefs, or a list of child tags."""
    children = list(el)
    if not children:
        return (el.text or "").strip()
    hrefs = el.findall(_q("d:href"))
    if hrefs:
        return [(h.text or "").strip() for h in hrefs]
    comps = el.findall(_q("c:comp"))
    if comps:
        return [c.get("name") for c in comps]
    privs = el.findall(_q("d:privilege"))
    if privs:
        out = []
        for p in privs:
            for c in p:
                out.append(_short(c.tag))
        return out
    return [_short(c.tag) for c in children]


def _short(tag: str) -> str:
    for prefix, uri in NS.items():
        if tag.startswith(f"{{{uri}}}"):
            return f"{prefix}:{tag[len(uri) + 2:]}"
    return tag


def parse_multistatus(content: bytes, base: str) -> list[dict]:
    """[{"href": absolute url, "props": {"d:displayname": ..., ...}}], 200s only."""
    root = ET.fromstring(content)
    out = []
    for resp in root.findall(_q("d:response")):
        href = urllib.parse.urljoin(base, (resp.findtext(_q("d:href")) or "").strip())
        props = {}
        for ps in resp.findall(_q("d:propstat")):
            status = ps.findtext(_q("d:status")) or "HTTP/1.1 200 OK"
            if " 200" not in status:
                continue
            prop = ps.find(_q("d:prop"))
            if prop is None:
                continue
            for el in prop:
                props[_short(el.tag)] = _prop_value(el)
        out.append({"href": href, "props": props, "_base": base})
    return out
