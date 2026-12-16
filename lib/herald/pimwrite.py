"""Herald's one door out to the user's mailbox, calendars, tasks, contacts and drive.

Reading is spread across the collectors (`collectors/mail.py`, `calendars.py`,
`tasks.py`, `contacts.py`) and `pim.py`/`dav.py`. Writing is not: every IMAP
STORE, APPEND, MOVE or CREATE and every CalDAV/CardDAV PUT, DELETE or
MKCALENDAR Herald makes, and every DAV write to the user's Seafile drive, is
in this module, and every call here records a row in the `actions` table
before it returns (a drive edit or delete is red: red.py records it, after
the owner's tap; see the drive section). That is what makes the amber tier --
"reversible actions that only the user sees, never silent" -- real, because the
dawn snapshot reads that table and the digest reports what accumulated.

It replaces `gwrite.py`, Herald's door to Google, and keeps its rules:

- **No send.** Nothing here speaks SMTP. Sending is red and lives in red.py,
  which acts only on the user's tap. tools/check.py and tools/guard.py hold
  every other file to that, using lib/herald/policy.py.
- **No invitation, ever.** A calendar write never adds an ATTENDEE or an
  ORGANIZER; any already there is marked `SCHEDULE-AGENT=CLIENT` so a
  scheduling server (RFC 6638) sends nothing; every PUT and DELETE carries
  `Schedule-Reply: F`; nothing here POSTs to a scheduling outbox. This is the
  CalDAV form of gwrite's `sendUpdates="none"`.
- **No delete a person could miss.** A calendar event Herald manages is
  cancelled (retitled and greyed), because CalDAV has no trash. Mail goes to
  the Trash folder, never EXPUNGE of a whole mailbox. The two event deletes
  are about things no person could miss and both refuse rather than guess:
  `calendar_delete_own` takes back an event Herald itself created, proven by
  a `calendar.create` row in the actions table; `calendar_delete_synced`
  removes a scraper-written, unedited event in a category the user ruled off
  one of Herald's own firehose calendars.
- **Private sessions write nothing**: every function taking `actor` refuses
  under HERALD_PRIVATE before it connects (see the bottom of this file).
- **Optimistic concurrency.** Every update is a PUT with `If-Match` on the
  etag just read, and every create is `If-None-Match: *`, so an edit the user
  made in between is refused by the server rather than overwritten.

Calendar identity, carried over unchanged so the sync engine (calsync.py) keeps
working: `X-HERALD-PRIVATE` holds `syncKey` (a stable source id, e.g.
"feed:12487837") and `syncHash` (a hash of the fields Herald last wrote). If a
live event's fields still hash to syncHash, nobody has touched it since the
last write and it may be updated freely. If they differ, the user edited it by
hand: their summary, start, end and description win, and only location and the
source link are refreshed.

Ids: a calendar is its collection URL; an event is its resource name within
that collection (`<uid>.ics`), or `<resource>#<recurrence id>` for one instance
of a recurring event, which is written as an override in the same resource. A
fact's `external_id` is `<calendar url>::<event id>`. A message is the mail
fact's `external_id` (a hash of its Message-ID); the door finds it again by
Message-ID, so a message moved by hand is still found.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import functools
import hashlib
import inspect
import mimetypes
import pathlib
import re
import urllib.parse
import xml.etree.ElementTree as ET
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import urlsplit

from . import config, dav, db, ical, mailfmt, pim, private

CANCEL_PREFIX = "CANCELLED - "

# Fields the user's manual edits are allowed to own, and the ones refreshed anyway.
PROTECTED = ("summary", "start", "end", "description")
ALWAYS_REFRESH = ("location", "source")

TIMEOUT = 45


class Conflict(RuntimeError):
    """The resource changed since it was read. Nothing was written."""


def tz_name() -> str:
    tz = config.tz()
    return getattr(tz, "key", None) or str(tz)


# --------------------------------------------------------------------------
# Connections. Functions, so tests can replace them.
# --------------------------------------------------------------------------

_CLIENT: dav.Client | None = None


def _client() -> dav.Client:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = dav.Client()
    return _CLIENT


def _imap(acct=None):
    return pim.imap(acct=acct)


def _fact_account(fact: dict) -> pim.Account:
    """The account a stored message came from. Facts from before accounts
    name the default account by its login, or nothing."""
    try:
        return pim.account(fact.get("account"))
    except LookupError:
        raise LookupError(f"that message came from mail account {fact.get('account')!r}, "
                          f"which is no longer configured") from None


def _log(con, actor: str, tier: str, kind: str, target: str, summary: str,
         ref: str | None) -> None:
    db.record_action(con, actor=actor, tier=tier, kind=kind, target=target,
                     summary=summary[:200], ref=ref)
    # Commit now, not when the caller's run ends. The write has already
    # happened; if the process is killed before the collector's final commit,
    # the audit row must not roll back with it. On 9 Sep 2026 a killed sync
    # left 104 real events on a calendar with no record.
    con.commit()


# --------------------------------------------------------------------------
# DAV writes: the only PUT, DELETE and MKCALENDAR in the program
# --------------------------------------------------------------------------

def _dav_put(url: str, text: str, *, etag: str | None = None, create: bool = False,
             content_type: str = "text/calendar; charset=utf-8") -> str | None:
    headers = {"Content-Type": content_type, "Schedule-Reply": "F"}
    if create:
        headers["If-None-Match"] = "*"
    elif etag:
        headers["If-Match"] = etag
    r = _client().session.request("PUT", url, data=text.encode("utf-8"),
                                  headers=headers, timeout=TIMEOUT)
    if r.status_code == 412:
        raise Conflict(f"{_short(url)} changed since it was read (or already exists); "
                       f"nothing written")
    if r.status_code == 401:
        raise PermissionError("DAV login failed; check the address and app password")
    if r.status_code not in (200, 201, 204):
        raise RuntimeError(f"PUT {_short(url)} answered {r.status_code}")
    return r.headers.get("ETag")


def _dav_delete(url: str, *, etag: str | None = None) -> None:
    headers = {"Schedule-Reply": "F"}
    if etag:
        headers["If-Match"] = etag
    r = _client().session.request("DELETE", url, headers=headers, timeout=TIMEOUT)
    if r.status_code == 412:
        raise Conflict(f"{_short(url)} changed since it was read; nothing deleted")
    if r.status_code not in (200, 204, 404):
        raise RuntimeError(f"DELETE {_short(url)} answered {r.status_code}")


def _dav_mkcalendar(url: str, name: str, components: tuple[str, ...]) -> None:
    body = ("<?xml version='1.0' encoding='utf-8'?>"
            "<C:mkcalendar xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
            "<D:set><D:prop>"
            f"<D:displayname>{dav._xml_escape(name)}</D:displayname>"
            "<C:supported-calendar-component-set>"
            + "".join(f"<C:comp name='{c}'/>" for c in components)
            + "</C:supported-calendar-component-set>"
            "</D:prop></D:set></C:mkcalendar>")
    r = _client().session.request("MKCALENDAR", url, data=body.encode(),
                                  headers={"Content-Type": "application/xml; charset=utf-8"},
                                  timeout=TIMEOUT)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"MKCALENDAR {_short(url)} answered {r.status_code}; "
                           f"the server may not allow creating collections")


def _short(url: str) -> str:
    return urlsplit(url).path[-80:]


# --------------------------------------------------------------------------
# Calendar: reads
# --------------------------------------------------------------------------

def _collection_url(cal_id: str) -> str:
    return cal_id if cal_id.endswith("/") else cal_id + "/"


def _resource(cal_id: str, event_id: str) -> tuple[str, str | None]:
    name, _, rid = event_id.partition("#")
    if not name or "/" in name:
        raise ValueError(f"not an event id: {event_id!r}")
    return _collection_url(cal_id) + urllib.parse.quote(name), (rid or None)


def _name_of(href: str) -> str:
    return urllib.parse.unquote(urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1])


def _calendar_facts():
    with db.session() as con:
        return con.execute(
            "SELECT external_id, title, data FROM facts WHERE source=? AND kind='calendar'",
            (pim.CALENDAR,)).fetchall()


def calendars(components: tuple[str, ...] = ("VEVENT",)) -> list[dav.Collection]:
    """Live calendar collections supporting any of `components`. Read only."""
    return [c for c in _client().collections("caldav")
            if set(components) & set(c.components)]


def calendar_id(name: str) -> str | None:
    """The URL of a calendar the user can see, by its display name.

    Read from the calendar collector's facts first (free), then from the server.
    """
    for row in _calendar_facts():
        if row["title"] == name:
            return row["external_id"]
    for c in calendars(("VEVENT", "VTODO")):
        if c.name == name:
            return c.url
    return None


def primary_calendar_name() -> str | None:
    """The calendar `primary` means: `calendars.primary`, else the collector's
    choice, else the first event calendar on the server."""
    if config.get("calendars.primary"):
        return config.get("calendars.primary")
    import json  # noqa: PLC0415
    for row in _calendar_facts():
        if json.loads(row["data"] or "{}").get("primary"):
            return row["title"]
    found = sorted(calendars(), key=lambda c: c.url)
    return found[0].name if found else None


def _instant(block: dict) -> str:
    """A start or end as one canonical string, so the hash does not change when
    a server hands the same moment back in another offset or zone."""
    value = (block or {}).get("dateTime") or ""
    if value:
        try:
            t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if t.tzinfo is not None:
                return t.astimezone(dt.timezone.utc).isoformat()
        except ValueError:
            pass
        return value
    return (block or {}).get("date", "") or ""


def field_hash(body: dict) -> str:
    parts = [
        body.get("summary") or "",
        _instant(body.get("start") or {}),
        _instant(body.get("end") or {}),
        body.get("location") or "",
        body.get("description") or "",
        body.get("colorId") or "",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:20]


def summarize(ev: dict) -> dict:
    """Reduce an event to what a sync needs to reason about."""
    props = (ev.get("extendedProperties") or {}).get("private") or {}
    body = {
        "summary": ev.get("summary", "") or "",
        "start": ev.get("start", {}) or {},
        "end": ev.get("end", {}) or {},
        "location": ev.get("location", "") or "",
        "description": ev.get("description", "") or "",
        "colorId": ev.get("colorId", "") or "",
    }
    stored = props.get("syncHash", "")
    return {
        "id": ev["id"],
        "syncKey": props.get("syncKey", ""),
        "summary": body["summary"],
        "start": body["start"].get("dateTime") or body["start"].get("date"),
        "end": body["end"].get("dateTime") or body["end"].get("date"),
        "location": body["location"],
        "description": body["description"],
        "colorId": body["colorId"],
        "managed": bool(stored),
        "user_modified": bool(stored) and field_hash(body) != stored,
        "cancelled_since": props.get("cancelledSince", ""),
        "status": ev.get("status"),
    }


def _event_from(comp, name: str, rid: str | None, etag: str | None) -> dict:
    ev = ical.event_dict(comp, me=pim.my_addresses())
    ev["id"] = f"{name}#{rid}" if rid else name
    ev["etag"] = etag
    if rid:
        ev["recurringEventId"] = name
    return ev


def calendar_raw_window(cal_id: str, lo: dt.datetime, hi: dt.datetime) -> list[dict]:
    """Every event on one calendar overlapping [lo, hi), whole, recurrences
    expanded, cancelled instances left out. Read only."""
    out = []
    for href, (etag, text) in _client().query(_collection_url(cal_id), lo, hi).items():
        try:
            cal = ical.parse(text)
        except ValueError:
            continue
        for comp, rid in ical.instances(cal, lo, hi):
            ev = _event_from(comp, _name_of(href), rid, etag)
            if ev.get("status") == "cancelled":
                continue
            out.append(ev)
    out.sort(key=lambda e: _sort_key(ical.block_value(e["start"])))
    return out


def _sort_key(value: str) -> str:
    if len(value) == 10:
        return value
    try:
        return dt.datetime.fromisoformat(value).astimezone(dt.timezone.utc).isoformat()
    except ValueError:
        return value


def calendar_window(cal_id: str, lo: dt.datetime, hi: dt.datetime) -> list[dict]:
    """Every event on one calendar in [lo, hi), summarised. Read only."""
    return [summarize(e) for e in calendar_raw_window(cal_id, lo, hi)]


def _load(url: str):
    etag, text = _client().get(url)
    return etag, ical.parse(text)


def _component(cal, rid: str | None, *, create_override: bool = True):
    if rid:
        if create_override:
            return ical.override_for(cal, rid)
        for comp in cal.walk("VEVENT"):
            r = comp.get("RECURRENCE-ID")
            if r is not None and ical.rid_key(r.dt) == rid:
                return comp
        master = ical.master_of(cal)
        if master is None:
            raise LookupError(f"no instance {rid}")
        for occ in ical.occurrences(master, ical._as_dt(ical._rid_value(rid)) - dt.timedelta(days=1),
                                    ical._as_dt(ical._rid_value(rid)) + dt.timedelta(days=1)):
            if ical.rid_key(occ) == rid:
                return ical.moved(master, occ)
        raise LookupError(f"{rid} is not an occurrence of this event")
    comp = ical.master_of(cal)
    if comp is None:
        raise LookupError("no VEVENT in that resource")
    return comp


def calendar_event(cal_id: str, event_id: str) -> dict:
    """One live event, whole. Read only; amber.py checks attendees with it."""
    url, rid = _resource(cal_id, event_id)
    etag, cal = _load(url)
    comp = _component(cal, rid, create_override=False)
    return _event_from(comp, _name_of(url), rid, etag)


# --------------------------------------------------------------------------
# Calendar: building bodies
# --------------------------------------------------------------------------

def _source_url(value: str | None) -> str | None:
    """Calendar source metadata requires an absolute HTTP(S) URL.

    Sources often supply a bare domain/path. Repair that unambiguous case;
    omit unusable optional metadata rather than failing the whole event sync.
    Do not strip path punctuation or change query strings (including signatures).
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or re.search(r"[\s\x00-\x1f\x7f\\]", value):
        return None
    if value.startswith("//"):
        value = "https:" + value
    elif not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", value):
        # A relative path or a prose label is not a hostname to guess at.
        if "." not in value.split("/", 1)[0]:
            return None
        value = "https://" + value
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "https") or not host
                or parsed.username is not None or parsed.password is not None):
            return None
        # urlsplit validates IPv6 literals and ports on access, but not DNS names.
        if ":" not in host:
            labels = host.encode("idna").decode("ascii").rstrip(".").split(".")
            if any(not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?",
                                    label) for label in labels):
                return None
        if parsed.port is not None and parsed.port == 0:
            return None
    except (ValueError, UnicodeError):
        return None
    return value


def _calendar_source(body: dict) -> dict:
    """Also protect writes from callers that construct their own event bodies.

    Keep explicit source=None patches (clear metadata), and never mutate the
    caller's body or its nested source dictionary.
    """
    if "source" not in body or body["source"] is None:
        return body
    body = dict(body)
    source = body.pop("source")
    if isinstance(source, dict) and (url := _source_url(source.get("url"))):
        body["source"] = {**source, "url": url}
    return body


def build_event(*, summary: str, start: str, end: str | None, all_day: bool,
                location: str = "", description: str = "", color_id: str = "",
                sync_key: str, source_url: str | None = None,
                source_title: str | None = None,
                reminder_minutes: int | None = None) -> dict:
    """An event body carrying Herald's identity properties."""
    if all_day:
        # iCalendar's all-day DTEND is EXCLUSIVE, but sources carry an
        # inclusive last day ("runs through Oct 3"). Without this a multi-day
        # exhibition renders a day short.
        sd = dt.date.fromisoformat(start[:10])
        ed = dt.date.fromisoformat((end or start)[:10])
        end_is_midnight = (end or "")[11:16] in ("", "00:00")
        if ed <= sd or not end_is_midnight:
            ed = ed + dt.timedelta(days=1)
        s = {"date": sd.isoformat()}
        e = {"date": ed.isoformat()}
    else:
        if not end:
            end = (dt.datetime.fromisoformat(start) + dt.timedelta(hours=1)).isoformat()
        s = {"dateTime": start, "timeZone": tz_name()}
        e = {"dateTime": end, "timeZone": tz_name()}
    body = {
        "summary": summary,
        "location": location or "",
        "description": description or "",
        "start": s,
        "end": e,
        "transparency": "transparent",
    }
    if color_id:
        body["colorId"] = color_id
    if url := _source_url(source_url):
        body["source"] = {"title": (source_title or "Source")[:60], "url": url}
    overrides = [{"method": "popup", "minutes": reminder_minutes}] if reminder_minutes else []
    body["reminders"] = {"useDefault": False, "overrides": overrides}
    body["extendedProperties"] = {"private": {
        "syncKey": sync_key,
        "syncHash": field_hash(body),
    }}
    return body


def _projected(existing: dict, patch: dict) -> dict:
    """What the live event will look like after a partial patch."""
    def block(v):
        return {"dateTime": v} if "T" in (v or "") else {"date": v}
    return {
        "summary": patch.get("summary", existing["summary"]),
        "start": block(existing["start"]),
        "end": block(existing["end"]),
        "location": patch.get("location", existing["location"]),
        "description": patch.get("description", existing["description"]),
        "colorId": patch.get("colorId", existing["colorId"]),
    }


def merge_for_update(existing: dict, desired: dict) -> dict:
    """The merge policy for a hand-edited event: refresh only what is ours."""
    patch = {k: desired[k] for k in ALWAYS_REFRESH if k in desired}
    patch["extendedProperties"] = {"private": dict(desired["extendedProperties"]["private"])}
    patch["extendedProperties"]["private"]["syncHash"] = field_hash(_projected(existing, patch))
    return patch


def _ref(cal_id: str, event_id: str) -> str:
    return f"calendar:{cal_id}::{event_id}"


def _start_text(body: dict) -> str:
    return ical.block_value(body.get("start") or {})


# --------------------------------------------------------------------------
# Calendar: writes
# --------------------------------------------------------------------------

def calendar_insert(con, *, actor: str, cal_id: str, cal_name: str, body: dict,
                    tier: str = "amber") -> dict:
    body = _calendar_source(body)
    cal, uid = ical.new_event(body)
    name = re.sub(r"[^A-Za-z0-9._-]", "-", uid.split("@", 1)[0]) + ".ics"
    url = _collection_url(cal_id) + name
    etag = _dav_put(url, ical.serialize(cal), create=True)
    start = _start_text(body)
    _log(con, actor, tier, "calendar.create", cal_name,
         f"added '{body.get('summary', '')}' on {start[:16]}", _ref(cal_id, name))
    return {**body, "id": name, "etag": etag, "uid": uid}


def _rewrite(cal_id: str, event_id: str, change) -> tuple[dict, dict]:
    """Load one event, let `change(component)` edit it, and PUT it back with
    If-Match. Returns (the event before, the event after)."""
    url, rid = _resource(cal_id, event_id)
    etag, cal = _load(url)
    comp = _component(cal, rid)
    before = _event_from(comp, _name_of(url), rid, etag)
    change(comp)
    for sub in cal.walk():
        if sub.name in ("VEVENT", "VTODO"):
            ical.no_scheduling(sub)
    new_etag = _dav_put(url, ical.serialize(cal), etag=etag)
    after = _event_from(comp, _name_of(url), rid, new_etag)
    return before, after


def calendar_update(con, *, actor: str, cal_id: str, cal_name: str,
                    event_id: str, body: dict, tier: str = "amber") -> dict:
    body = _calendar_source(body)
    _, ev = _rewrite(cal_id, event_id, lambda comp: ical.replace_fields(comp, body))
    _log(con, actor, tier, "calendar.update", cal_name,
         f"updated '{body.get('summary', '')}'", _ref(cal_id, event_id))
    return ev


def calendar_patch(con, *, actor: str, cal_id: str, cal_name: str,
                   event_id: str, patch: dict, what: str,
                   tier: str = "amber", quiet: bool = False) -> dict:
    """A partial update. `quiet` skips the audit row for identity-only
    patches (stamping a syncKey onto an event) that change nothing the user sees."""
    patch = _calendar_source(patch)
    _, ev = _rewrite(cal_id, event_id, lambda comp: ical.patch_fields(comp, patch))
    if not quiet:
        _log(con, actor, tier, "calendar.update", cal_name, what, _ref(cal_id, event_id))
    return ev


def calendar_cancel(con, *, actor: str, cal_id: str, cal_name: str,
                    existing: dict, sync_key: str, color_id: str | None = "8",
                    tier: str = "amber") -> dict | None:
    """Mark a managed event cancelled: retitle and grey, never delete.

    The stored hash is recomputed for the cancelled shape, so an event that
    later reappears in its source is restored cleanly instead of being treated
    as a hand edit and left saying CANCELLED forever.
    """
    if existing["summary"].startswith(CANCEL_PREFIX):
        return None
    since = existing.get("cancelled_since") or dt.date.today().isoformat()
    patch = {"summary": CANCEL_PREFIX + existing["summary"], "colorId": color_id or "8"}
    props = {"syncKey": sync_key, "cancelledSince": since,
             "syncHash": field_hash(_projected(existing, patch))}
    patch["extendedProperties"] = {"private": props}
    _, ev = _rewrite(cal_id, existing["id"], lambda comp: ical.patch_fields(comp, patch))
    _log(con, actor, tier, "calendar.cancel", cal_name,
         f"marked '{existing['summary']}' cancelled", _ref(cal_id, existing["id"]))
    return ev


def calendar_restore(con, *, actor: str, cal_id: str, cal_name: str,
                     existing: dict, color_id: str = "6",
                     tier: str = "amber") -> dict | None:
    """Undo calendar_cancel: drop the prefix and the grey. Used by repairs
    and by a sync when a source turns out not to have dropped the event."""
    if not existing["summary"].startswith(CANCEL_PREFIX):
        return None
    patch = {"summary": existing["summary"][len(CANCEL_PREFIX):], "colorId": color_id}
    props = {"syncKey": existing["syncKey"], "cancelledSince": "",
             "syncHash": field_hash(_projected(existing, patch))}
    patch["extendedProperties"] = {"private": props}
    _, ev = _rewrite(cal_id, existing["id"], lambda comp: ical.patch_fields(comp, patch))
    _log(con, actor, tier, "calendar.restore", cal_name,
         f"restored '{patch['summary']}' (was marked cancelled)", _ref(cal_id, existing["id"]))
    return ev


def calendar_delete_own(con, *, actor: str, cal_id: str, cal_name: str,
                        event_id: str, summary: str, tier: str = "amber") -> bool:
    """Delete an event, but only one Herald itself created.

    This is one of two deletes in the module and it exists for undo: on
    9 September 2026 a sync ran against half-migrated facts and created 51
    duplicates, and greying duplicates of Herald's own making would have left
    them cluttering the calendar for no one's benefit. The guard is the
    actions table: if no `calendar.create` row references the event, this
    refuses, because then it might be something the user made.
    """
    if "#" in event_id:
        return False                     # one instance of a series is never "ours"
    ref = _ref(cal_id, event_id)
    own = con.execute("SELECT 1 FROM actions WHERE kind='calendar.create' AND ref=?",
                      (ref,)).fetchone()
    if not own:
        return False
    url, _ = _resource(cal_id, event_id)
    _dav_delete(url)
    _log(con, actor, tier, "calendar.delete", cal_name,
         f"deleted Herald's own duplicate '{summary}'", ref)
    return True


def calendar_delete_synced(con, *, actor: str, cal_id: str, cal_name: str,
                           event: dict, reason: str, key_prefixes: tuple[str, ...],
                           tier: str = "amber") -> bool:
    """Delete a scraper-written event the user has asked never to see again.

    Narrower than it sounds. `calendar_delete_own` is undo: events Herald
    itself created. This is the other case, raised on 9 September 2026 -- a
    machine-filled events calendar is a firehose Herald owns and keeps
    deterministically, and when the user rules a whole category off it, the
    ones already there have to go too or the rule only applies to the future.
    Greying them with CANCELLED would be a lie: they are not cancelled, they
    are unwanted.

    Three conditions, all required. The event must be **managed** -- it
    carries a syncHash, so a sync wrote it and no person did. It must be
    **unmodified** since that write, so the user has not edited it. And its
    syncKey must start with one of `key_prefixes`, which the caller sets to
    its own scraper sources; that is what keeps this away from `manual:`
    schedules and the `email:` events the scout cycle extracts.
    """
    if not event.get("managed") or event.get("user_modified"):
        return False
    if not (event.get("syncKey") or "").startswith(key_prefixes):
        return False
    if "#" in event["id"]:
        return False
    url, _ = _resource(cal_id, event["id"])
    _dav_delete(url)
    _log(con, actor, tier, "calendar.delete", cal_name,
         f"removed '{event['summary']}' ({reason})", _ref(cal_id, event["id"]))
    return True


# --------------------------------------------------------------------------
# Tasks: VTODO on calendars that support it
# --------------------------------------------------------------------------

def tasklists() -> list[dav.Collection]:
    return calendars(("VTODO",))


def tasklist_id(name: str) -> str | None:
    for row in _tasklist_facts():
        if row["title"] == name:
            return row["external_id"]
    for c in tasklists():
        if c.name == name:
            return c.url
    return None


def _tasklist_facts():
    with db.session() as con:
        return con.execute("SELECT external_id, title FROM facts WHERE source=? AND kind='list'",
                           (pim.TASKS,)).fetchall()


def default_tasklist() -> str | None:
    if config.get("tasks.default_list"):
        return config.get("tasks.default_list")
    rows = _tasklist_facts()
    if rows:
        return sorted(rows, key=lambda r: r["external_id"])[0]["title"]
    found = sorted(tasklists(), key=lambda c: c.url)
    return found[0].name if found else None


def _task_user_request(statement: str) -> str:
    """Require an interactive request, retained in the audit row.

    This is a caller contract, not authentication of the quoted statement.
    Cycles only get amber.task_create; they cannot use these interactive doors.
    """
    import os  # noqa: PLC0415
    if os.environ.get("HERALD_ACTOR"):
        raise PermissionError("task completion and new lists require an interactive request")
    if not isinstance(statement, str) or not statement.strip():
        raise ValueError("quote the user's explicit request; do not infer it")
    return statement.strip()


def tasklist_create(con, *, actor: str, title: str, user_request: str) -> dict:
    """Create a list only on an explicit conversational request, never a cycle."""
    request = _task_user_request(user_request)
    title = title.strip()
    if not title:
        raise ValueError("a task list needs a title")
    if tasklist_id(title):
        raise ValueError(f"a task list named {title!r} already exists")
    home = _client().home("caldav")
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "tasks"
    url = _collection_url(home) + f"herald-{slug}-{hashlib.sha1(title.encode()).hexdigest()[:6]}/"
    _dav_mkcalendar(url, title, ("VTODO",))
    _log(con, actor, "green", "tasklist.create", title,
         f"created task list '{title[:60]}'. User request: {request}", f"tasklist:{url}")
    db.put_fact(con, pim.TASKS, "list", external_id=url, title=title)
    con.commit()
    return {"id": url, "title": title}


def calendar_create(con, *, actor: str, name: str, user_request: str) -> dict:
    """Create an event calendar, only on an explicit conversational request.

    Purelymail has no calendar screen of its own (calendars exist only through
    CalDAV clients), so this is how one named in config comes to exist. Green,
    like a new task list: an empty calendar changes nothing anyone sees.
    """
    request = _task_user_request(user_request)
    name = name.strip()
    if not name:
        raise ValueError("a calendar needs a name")
    if calendar_id(name):
        raise ValueError(f"a calendar named {name!r} already exists")
    home = _client().home("caldav")
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "calendar"
    url = _collection_url(home) + f"herald-{slug}-{hashlib.sha1(name.encode()).hexdigest()[:6]}/"
    _dav_mkcalendar(url, name, ("VEVENT",))
    _log(con, actor, "green", "calendar.collection.create", name,
         f"created calendar '{name[:60]}'. User request: {request}", f"calendar:{url}")
    return {"id": url, "name": name}


def _task_resource(list_url: str, task_id: str) -> str:
    if not task_id or "::" in task_id or "/" in task_id:
        raise ValueError("task_id must be the task's id within the named list")
    return _collection_url(list_url) + urllib.parse.quote(task_id)


def _task_status(con, *, actor: str, list_name: str, task_id: str,
                 status: str, user_statement: str, tier: str) -> dict:
    statement = _task_user_request(user_statement)
    if tier not in ("green", "amber"):
        raise ValueError("private task changes must be green or amber")
    lid = tasklist_id(list_name)
    if not lid:
        raise ValueError(f"no task list named {list_name!r}")
    url = _task_resource(lid, task_id)
    etag, cal = _load(url)
    comp = ical.todo_of(cal)
    if comp is None:
        raise ValueError("that resource holds no task")
    existing = ical.todo_dict(comp, me=pim.my_addresses())
    # An assigned task is visible to whoever assigned it or was assigned it.
    if existing["assigned"]:
        raise PermissionError("assigned tasks are not private tasks")
    if existing["status"] == status:
        pim.store_task(con, list_id=lid, list_name=list_name, task={**existing, "id": task_id})
        con.commit()
        return {**existing, "id": task_id}
    ical.set_todo_status(comp, status)
    ical.no_scheduling(comp)
    new_etag = _dav_put(url, ical.serialize(cal), etag=etag)
    task = {**ical.todo_dict(comp, me=pim.my_addresses()), "id": task_id, "etag": new_etag}
    verb = "completed" if status == "completed" else "reopened"
    action = "complete" if status == "completed" else "reopen"
    _log(con, actor, tier, f"task.{action}", list_name,
         f"{verb} task '{(existing.get('title') or '')[:60]}'. User statement: {statement}",
         f"task:{lid}::{task_id}")
    pim.store_task(con, list_id=lid, list_name=list_name, task=task)
    con.commit()
    return task


def task_complete(con, *, actor: str, list_name: str, task_id: str,
                  user_statement: str, tier: str = "amber") -> dict:
    """Complete a private task after the user explicitly says it is done."""
    return _task_status(con, actor=actor, list_name=list_name, task_id=task_id,
                        status="completed", user_statement=user_statement, tier=tier)


def task_reopen(con, *, actor: str, list_name: str, task_id: str,
                user_statement: str, tier: str = "amber") -> dict:
    """Reopen a private task on the user's explicit request."""
    return _task_status(con, actor=actor, list_name=list_name, task_id=task_id,
                        status="needsAction", user_statement=user_statement, tier=tier)


def task_create(con, *, actor: str, list_name: str, title: str,
                notes: str | None = None, due: str | None = None,
                tier: str = "amber") -> dict:
    """Add a task to one of the user's lists. `due` is a bare ISO date.

    The list must already exist. For an explicitly requested new list, call
    tasklist_create first; background cycles cannot invent lists.
    """
    lid = tasklist_id(list_name)
    if not lid:
        raise ValueError(f"no task list named {list_name!r}")
    cal, uid = ical.new_todo(title=title, notes=notes, due=due)
    name = re.sub(r"[^A-Za-z0-9._-]", "-", uid.split("@", 1)[0]) + ".ics"
    etag = _dav_put(_collection_url(lid) + name, ical.serialize(cal), create=True)
    _log(con, actor, tier, "task.create", list_name,
         f"added task '{title}'" + (f" due {due[:10]}" if due else ""),
         f"task:{lid}::{name}")
    # The written object is authoritative. Store it without another network
    # request that could fail after the write and invite a duplicate retry.
    task = {**ical.todo_dict(ical.todo_of(cal)), "id": name, "etag": etag}
    db.put_fact(con, pim.TASKS, "list", external_id=lid, title=list_name)
    pim.store_task(con, list_id=lid, list_name=list_name, task=task)
    con.commit()
    return task


# --------------------------------------------------------------------------
# Mail: keywords, folders, drafts. No sending.
# --------------------------------------------------------------------------

def _check(result, what: str):
    status, data = result
    if status != "OK":
        raise RuntimeError(f"IMAP {what} failed")
    return data


def keyword(label: str) -> str:
    """A label as an IMAP keyword: an atom, so no spaces or specials."""
    if label.strip().startswith("\\"):
        raise ValueError(f"{label!r} is a system flag, not a label")
    kw = re.sub(r"[\s(){%*\"\\\]]+", "_", label.strip())
    kw = re.sub(r"[^\x21-\x7e]", "_", kw)
    if not kw or kw.startswith("\\"):
        raise ValueError(f"cannot use {label!r} as a label")
    return kw


def _message_fact(con, message: str) -> dict:
    import json  # noqa: PLC0415
    row = con.execute("SELECT id, title, data FROM facts WHERE source=? AND kind='message'"
                      " AND external_id=?", (pim.MAIL, message)).fetchone()
    if not row:
        raise ValueError(f"no mail fact {message!r}; pass a mail fact's external_id")
    return {"id": row["id"], "subject": row["title"] or "", **json.loads(row["data"] or "{}")}


def _locate(client, fact: dict, listed: list[pim.Folder]) -> tuple[pim.Folder, int]:
    """Select the folder holding a message (read-write) and return its UID.

    Found by Message-ID first, so a message the user moved or a folder whose
    UIDVALIDITY changed is still found; the stored UID is the fallback."""
    locations = dict(fact.get("locations") or {})
    order = [fact.get("folder")] + [n for n in locations if n != fact.get("folder")]
    for name in [n for n in order if n]:
        folder = pim.by_name(listed, name)
        if folder is None:
            continue
        validity = pim.select(client, folder, readonly=False)
        if fact.get("message_id"):
            uids = pim.search_uids(client, "HEADER", "Message-ID", pim.quote(fact["message_id"]))
            if uids:
                return folder, uids[-1]
        loc = locations.get(name) or {}
        if loc.get("uid") and str(loc.get("uidvalidity")) == validity:
            return folder, int(loc["uid"])
    raise LookupError("that message is no longer in any folder Herald knows")


def _update_fact(con, fact: dict, **changes) -> None:
    import json  # noqa: PLC0415
    data = {k: v for k, v in fact.items() if k not in ("id", "subject")}
    data.update(changes)
    con.execute("UPDATE facts SET data=? WHERE id=?",
                (json.dumps(data, default=str, sort_keys=True), fact["id"]))


def mail_label(con, *, actor: str, message: str, label: str,
               remove: bool = False, tier: str = "amber") -> dict:
    """Add (or remove) one label, as an IMAP keyword, on one message."""
    fact = _message_fact(con, message)
    acct = _fact_account(fact)
    kw = keyword(label)
    with _imap(acct) as client:
        folder, uid = _locate(client, fact, pim.folders(client))
        if acct.gmail and pim.has_gmail_ext(client):
            # Gmail ignores IMAP keywords; its labels are X-GM-LABELS.
            kw = label.strip()
            _check(client.uid("STORE", str(uid), "-X-GM-LABELS" if remove else "+X-GM-LABELS",
                              f"({pim.quote(pim.mutf7_encode(kw))})"), "STORE")
        else:
            _check(client.uid("STORE", str(uid), "-FLAGS" if remove else "+FLAGS", f"({kw})"),
                   "STORE")
    labels = set(fact.get("labels") or [])
    labels = labels - {kw} if remove else labels | {kw}
    _update_fact(con, fact, labels=sorted(labels))
    verb = "removed" if remove else "applied"
    subject = fact.get("subject") or ""
    _log(con, actor, tier, "mail.label", label,
         f"{verb} '{label}' on '{subject[:60]}'" if subject else f"{verb} '{label}'",
         f"mail:{message}")
    return {"id": message, "folder": folder.name, "labels": sorted(labels)}


def mail_mark_read(con, *, actor: str, message: str, read: bool = True,
                   tier: str = "amber") -> dict:
    fact = _message_fact(con, message)
    with _imap(_fact_account(fact)) as client:
        folder, uid = _locate(client, fact, pim.folders(client))
        _check(client.uid("STORE", str(uid), "+FLAGS" if read else "-FLAGS", "(\\Seen)"),
               "STORE")
    _update_fact(con, fact, unread=not read)
    subject = fact.get("subject") or ""
    _log(con, actor, tier, "mail.read" if read else "mail.unread", folder.name,
         f"marked '{subject[:60]}' {'read' if read else 'unread'}", f"mail:{message}")
    return {"id": message, "unread": not read}


def _create_folder(client, con, actor: str, name: str) -> None:
    _check(client.create(pim.quote(pim.mutf7_encode(name))), "CREATE")
    _log(con, actor, "amber", "mail.folder.create", name, f"created folder '{name}'",
         f"mail-folder:{name}")


def mail_folder_create(con, *, actor: str, name: str, account: str | None = None) -> dict:
    """Create a folder. Amber: only the user sees it, and deleting it is easy."""
    with _imap(account) as client:
        if pim.by_name(pim.folders(client), name):
            return {"folder": name, "created": False}
        _create_folder(client, con, actor, name)
    return {"folder": name, "created": True}


def _move(client, folder: pim.Folder, uid: int, target: pim.Folder) -> None:
    caps = pim.capabilities(client)
    if "MOVE" in caps:
        _check(client.uid("MOVE", str(uid), target.wire), "MOVE")
        return
    _check(client.uid("COPY", str(uid), target.wire), "COPY")
    _check(client.uid("STORE", str(uid), "+FLAGS", "(\\Deleted)"), "STORE")
    if "UIDPLUS" in caps:
        # Removes only this UID, never every \Deleted message in the folder.
        _check(client.uid("EXPUNGE", str(uid)), "UID EXPUNGE")


def mail_move(con, *, actor: str, message: str, folder: str, create: bool = False,
              tier: str = "amber") -> dict:
    """File one message into another folder. `folder` is a name or a special
    use (`\\Archive`, `\\Trash`). Creates a named folder only if asked."""
    fact = _message_fact(con, message)
    acct = _fact_account(fact)
    with _imap(acct) as client:
        listed = pim.folders(client)
        target = pim.special(listed, folder.lower(), acct) if folder.startswith("\\") \
            else pim.by_name(listed, folder)
        if target is None:
            if not create or folder.startswith("\\"):
                raise ValueError(f"no folder named {folder!r}")
            _create_folder(client, con, actor, folder)
            listed = pim.folders(client)
            target = pim.by_name(listed, folder)
            if target is None:
                raise RuntimeError(f"created {folder!r} but cannot see it")
        src, uid = _locate(client, fact, listed)
        if src == target:
            return {"id": message, "folder": target.name, "moved": False}
        _move(client, src, uid, target)
    locations = {k: v for k, v in (fact.get("locations") or {}).items() if k != src.name}
    _update_fact(con, fact, folder=target.name, locations=locations,
                 in_inbox=target.name.upper() == "INBOX" or any(
                     k.upper() == "INBOX" for k in locations),
                 in_trash="\\trash" in target.flags or pim._leaf(target.name) in pim.TRASH_NAMES,
                 in_spam="\\junk" in target.flags or pim._leaf(target.name) in pim.JUNK_NAMES)
    subject = fact.get("subject") or ""
    kind = "mail.trash" if "\\trash" in target.flags else "mail.move"
    _log(con, actor, tier, kind, target.name,
         f"moved '{subject[:60]}' from {src.name} to {target.name}", f"mail:{message}")
    return {"id": message, "folder": target.name, "moved": True}


def mail_trash(con, *, actor: str, message: str, tier: str = "amber") -> dict:
    """Move one message to Trash. Recoverable, which is why it is amber."""
    return mail_move(con, actor=actor, message=message, folder="\\Trash", tier=tier)


def compose(*, to: str, subject: str, body: str, cc: str | None = None,
            in_reply_to: str | None = None, references: str | None = None,
            attachments: list[str] | None = None, account=None,
            from_: str | None = None, quote: dict | None = None) -> EmailMessage:
    """The message a draft or a send carries. Shared with red.py's mail.send.

    From is the account's sending address (`pim.send_from`), or `from_`,
    which must be one of the account's own addresses: Herald never puts an
    address on a message that the account does not own."""
    acct = pim.account(account)
    sender = from_ or pim.send_from(acct)[0]
    allowed = {x.lower() for x in (acct.address, acct.username, *acct.aliases) if x}
    if sender.lower() not in allowed:
        raise PermissionError(f"{sender} is not an address of mail account {acct.id!r}")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = sender.split("@", 1)[-1] or None
    msg["Message-ID"] = make_msgid(domain=domain)
    refs = (references or "").strip()
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        if in_reply_to not in refs:
            refs = f"{refs} {in_reply_to}".strip()
    if refs:
        msg["References"] = refs
    mailfmt.set_body(msg, body, quote)
    for path in attachments or []:
        f = pathlib.Path(path)
        ctype, _ = mimetypes.guess_type(f.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(f.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=f.name)
    return msg


def mail_draft(con, *, actor: str, to: str, subject: str, body: str,
               cc: str | None = None, in_reply_to: str | None = None,
               references: str | None = None, tier: str = "green",
               attachments: list[str] | None = None,
               draft_id: str | None = None, account: str | None = None,
               quote: bool = True) -> dict:
    """Save a draft in the Drafts folder. Green: only the user sees it until sent.

    With `draft_id` (the Message-ID a previous call returned), the old draft is
    flagged deleted and, where the server can remove one message alone
    (UIDPLUS), removed. Callers must keep any recipients, threading and
    attachments they want in the new content.

    `attachments` are local file paths. A draft that carries the file is the
    whole point when the user asked to send one.

    A reply quotes the message it answers ("On <date>, <name> wrote:" and the
    original, lib/herald/mailquote.py) unless `quote` is False; one whose
    original cannot be found raises mailquote.NotFound before anything is saved.
    """
    if draft_id is not None and (not isinstance(draft_id, str) or not draft_id.strip()):
        raise ValueError("draft_id must be a nonempty string")
    # A reply is drafted in the account its thread came from.
    acct = pim.account(account) if account else (pim.account_of_message(con, in_reply_to)
                                                 or pim.default_account())
    quoted = None
    if in_reply_to and quote:
        from . import mailquote  # noqa: PLC0415
        quoted = mailquote.for_reply(con, in_reply_to, acct)
    msg = compose(to=to, subject=subject, body=body, cc=cc, in_reply_to=in_reply_to,
                  references=references, attachments=attachments, account=acct, quote=quoted)
    raw = msg.as_bytes(policy=email_policy.SMTP)
    with _imap(acct) as client:
        listed = pim.folders(client)
        drafts = pim.special(listed, "\\drafts", acct)
        if drafts is None:
            raise RuntimeError("no Drafts folder; set mail.drafts_folder to an existing folder")
        _check(client.append(drafts.wire, "(\\Draft \\Seen)", None, raw), "APPEND")
        replaced = False
        if draft_id:
            pim.select(client, drafts, readonly=False)
            for uid in pim.search_uids(client, "HEADER", "Message-ID", pim.quote(draft_id)):
                _check(client.uid("STORE", str(uid), "+FLAGS", "(\\Deleted)"), "STORE")
                if "UIDPLUS" in pim.capabilities(client):
                    _check(client.uid("EXPUNGE", str(uid)), "UID EXPUNGE")
                replaced = True
    verb = "updated draft" if replaced else "drafted"
    where = "" if acct.default else f" in {acct.address}"
    _log(con, actor, tier, "mail.draft", to,
         f"{verb} '{subject[:60]}' to {to}{where}", f"mail-draft:{msg['Message-ID']}")
    return {"id": msg["Message-ID"], "folder": drafts.name, "replaced": replaced,
            "quoted": quoted["attribution"] if quoted else None,
            "account": acct.id, "from": msg["From"]}


# --------------------------------------------------------------------------
# Contacts
#
# Found by the 12 Sep 2026 audit's own scanner rather than by anyone looking: a
# personal tool that fills in addresses people have texted the user wrote
# straight to the address book, and had since the day it was written. Amber,
# because only the user sees their own contacts.
# --------------------------------------------------------------------------

def contact_set_address(con, *, actor: str, card: str, etag: str | None,
                        formatted: str, display: str = "",
                        tier: str = "amber") -> dict:
    """Put a home address on one existing contact. Never creates a contact.

    `card` is the contact fact's external_id (the vCard's URL). `etag` is the
    one read alongside it, so an entry the user edited in between is refused
    rather than silently overwritten.
    """
    current, text = _client().get(card)
    if etag and current and etag != current:
        raise Conflict("that contact changed since it was read; read it again")
    new = ical.vcard_set_home_address(text, formatted)
    new_etag = _dav_put(card, new, etag=current or etag,
                        content_type="text/vcard; charset=utf-8")
    who = display or ical.vcard(text)["name"] or _name_of(card)
    _log(con, actor, tier, "contacts.update", who,
         f"added a home address to '{who}'", f"contact:{card}")
    return {"id": card, "etag": new_etag, **ical.vcard(new)}


# --------------------------------------------------------------------------
# Files on the user's Seafile drive, over WebDAV (seafdav), for the drive
# extension ($HERALD_HOME/extensions/drive), which looks these up as
# `pimwrite.drive_<op>` and refuses to write while one is missing. Every DAV
# write Herald makes to the drive is here; tools/guard.py refuses a session's
# own curl, requests or rclone against /seafdav and points it at `herald drive`.
#
# Each call is classified in code, never by the caller, from what is on the
# drive now (a PROPFIND on the target first):
#
#   read    ls, tree, find, stat, cat, get: the extension's own, no door
#   create  mkdir; put, cp or mv to a path that does not exist yet.
#           Amber: logged, no card. The write still carries If-None-Match: *
#           (put) or Overwrite: F (cp, mv), so a file that appears between
#           the PROPFIND and the write is a Conflict, never replaced.
#   edit    any put, cp or mv that would replace something: the target exists,
#           or overwrite=True. Red: `drive.edit` in red.py.
#   delete  rm. Red: `drive.delete` in red.py.
#
# A red call files the approval with red.run and waits for the owner's 👍. The
# card is rendered from the payload (operation, exact paths, size of the new
# file, what is there now), and the write runs only inside red.execute, after
# the tap, where it checks the drive still matches what the card described:
# a changed local file, source or target is a Conflict and nothing is written.
#
# The password is never stored. `auth` is (user, password) from the
# environment variable the vault tap set for this one command; it lives in a
# context variable for the length of one call, and is in no payload, approval,
# actions row, URL, log line or setting. A URL with credentials in it is
# refused. Its own login, so a fresh requests.Session per request rather than
# dav.Client (the Purelymail DAV login). PUT, MKCOL, MOVE, COPY, DELETE and
# the PROPFIND read only: no POST, no ACL, nothing that shares a file.
# --------------------------------------------------------------------------

DRIVE_PUT_TIMEOUT = (TIMEOUT, 600)   # (connect, between reads): uploads can be large
DRIVE_EDIT, DRIVE_DELETE = "drive.edit", "drive.delete"

#: (user, password) for the red call in flight, set by `_drive_red` and read
#: by the performer inside red.execute. Never written anywhere.
_DRIVE_AUTH: contextvars.ContextVar = contextvars.ContextVar("herald_drive_auth", default=None)

_PROPFIND_BODY = ("<?xml version='1.0' encoding='utf-8'?>"
                  "<d:propfind xmlns:d='DAV:'><d:prop><d:resourcetype/><d:getcontentlength/>"
                  "<d:getetag/><d:getlastmodified/></d:prop></d:propfind>")


def _drive_auth(auth) -> tuple[str, str]:
    if not (isinstance(auth, (tuple, list)) and len(auth) == 2
            and all(isinstance(a, str) and a for a in auth)):
        raise ValueError("auth is (user, password), from the vault-tapped environment variable")
    return (auth[0], auth[1])


def _drive_url(url: str) -> str:
    parts = urlsplit(str(url))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"not a drive URL: {_drive_path(str(url))}")
    if parts.username is not None or parts.password is not None:
        # Credentials in a URL end up in payloads, logs and the actions table.
        raise ValueError("a drive URL must not carry credentials; pass them as auth")
    return str(url)


def _drive_session(auth: tuple[str, str]):
    import requests  # noqa: PLC0415 -- only the drive needs it at import time
    s = requests.Session()
    s.auth = tuple(auth)
    s.trust_env = False          # no ~/.netrc logins or proxies picked up behind our back
    return s


def _drive_path(url: str) -> str:
    return urllib.parse.unquote(urlsplit(url).path) or "/"


def _drive_request(method: str, url: str, auth, *, headers: dict | None = None,
                   data=None, timeout=TIMEOUT):
    s = _drive_session(auth)
    try:
        r = s.request(method, url, headers=headers or {}, data=data, timeout=timeout,
                      allow_redirects=False)
    finally:
        s.close()
    if r.status_code == 401:
        raise PermissionError("drive login failed; check the Seafile account and password")
    if r.status_code == 403:
        raise PermissionError(f"the drive refused {method} {_drive_path(url)} (403)")
    return r


def _drive_stat(url: str, auth) -> dict | None:
    """What is at `url` now (PROPFIND, Depth 0), or None if nothing is."""
    r = _drive_request("PROPFIND", url, auth, data=_PROPFIND_BODY.encode(),
                       headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"})
    if r.status_code == 404:
        return None
    if r.status_code != 207:
        raise RuntimeError(f"PROPFIND {_drive_path(url)} answered {r.status_code}")
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError as exc:
        raise RuntimeError(f"PROPFIND {_drive_path(url)}: unreadable answer ({exc})") from None
    ns = "{DAV:}"
    for resp in root.iter(f"{ns}response"):
        for propstat in resp.iter(f"{ns}propstat"):
            status = propstat.findtext(f"{ns}status") or ""
            if " 200" not in status:
                continue
            prop = propstat.find(f"{ns}prop")
            if prop is None:
                continue
            kind = prop.find(f"{ns}resourcetype")
            folder = kind is not None and kind.find(f"{ns}collection") is not None
            length = (prop.findtext(f"{ns}getcontentlength") or "").strip()
            return {"dir": folder, "size": int(length) if length.isdigit() else None,
                    "etag": (prop.findtext(f"{ns}getetag") or "").strip() or None,
                    "modified": (prop.findtext(f"{ns}getlastmodified") or "").strip() or None}
    raise RuntimeError(f"PROPFIND {_drive_path(url)}: no properties in the answer")


def _drive_log(actor: str, kind: str, path: str, summary: str, url: str) -> None:
    with db.session() as con:
        _log(con, actor, "amber", kind, path, summary, f"drive:{_drive_path(url)}")


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _there(stat: dict | None) -> dict | None:
    return None if stat is None else {k: stat.get(k) for k in ("dir", "size", "etag", "modified")}


def _drive_red(kind: str, payload: dict, auth, actor: str) -> str:
    """File the card, wait for the tap, and let red.execute do the write."""
    from . import red  # noqa: PLC0415 -- red imports notify, which imports chat
    token = _DRIVE_AUTH.set(_drive_auth(auth))
    try:
        result = red.run(kind, payload, actor=actor)
    finally:
        _DRIVE_AUTH.reset(token)
    if result.get("state") != "done":
        raise PermissionError(f"not done: the owner's answer was {result.get('state')} "
                              f"(approval {result.get('approval_id')})")
    return result["summary"]


# -- the extension's door: drive_put, drive_mkdir, drive_mv, drive_cp, drive_rm

def drive_put(url: str, local_path, *, auth, actor: str, overwrite: bool = False) -> str:
    """Upload one file. A new path is a create (amber); replacing anything, or
    `overwrite`, is an edit and waits for the owner's 👍."""
    auth, url = _drive_auth(auth), _drive_url(url)
    src = pathlib.Path(local_path).resolve()
    size = src.stat().st_size                      # FileNotFoundError before connecting
    if not src.is_file():
        raise IsADirectoryError(f"{src} is not a file")
    path = _drive_path(url)
    there = _drive_stat(url, auth)
    if there and there["dir"]:
        raise Conflict(f"{path} is a folder on the drive; nothing written")
    if there is not None or overwrite:
        return _drive_red(DRIVE_EDIT, {"op": "put", "url": url, "local_path": str(src),
                                       "size": size, "sha256": _sha256(src),
                                       "replaces": _there(there)}, auth, actor)
    r = _drive_put_file(url, src, auth, headers={"If-None-Match": "*"})
    if r.status_code == 412:
        raise Conflict(f"{path} appeared on the drive just now; nothing written "
                       f"(run it again: replacing it needs the owner's 👍)")
    _drive_put_ok(r, path)
    _drive_log(actor, "drive.put", path, f"uploaded {src.name} ({size} bytes) to {path}", url)
    return f"uploaded {src.name} ({size} bytes) to {path}"


def _drive_put_file(url: str, src: pathlib.Path, auth, *, headers: dict):
    headers = {"Content-Type": mimetypes.guess_type(src.name)[0] or "application/octet-stream",
               **headers}
    with src.open("rb") as fh:                     # streamed, never read into memory
        return _drive_request("PUT", url, auth, headers=headers, data=fh,
                              timeout=DRIVE_PUT_TIMEOUT)


def _drive_put_ok(r, path: str) -> None:
    if r.status_code == 409:
        raise FileNotFoundError(f"the folder for {path} does not exist on the drive")
    if r.status_code not in (200, 201, 204):
        raise RuntimeError(f"PUT {path} answered {r.status_code}")


def drive_mkdir(url: str, *, auth, actor: str) -> str:
    """Create a folder. Amber: it replaces nothing (an existing one is a Conflict)."""
    auth, url = _drive_auth(auth), _drive_url(url)
    path = _drive_path(url)
    r = _drive_request("MKCOL", url, auth)
    if r.status_code == 405:
        raise Conflict(f"{path} already exists on the drive")
    if r.status_code == 409:
        raise FileNotFoundError(f"the parent folder of {path} does not exist on the drive")
    if r.status_code not in (200, 201):
        raise RuntimeError(f"MKCOL {path} answered {r.status_code}")
    _drive_log(actor, "drive.mkdir", path, f"created folder {path}", url)
    return f"created folder {path}"


def _drive_relocate(op: str, src_url: str, dest_url: str, *, auth, actor: str,
                    overwrite: bool) -> str:
    auth, src_url, dest_url = _drive_auth(auth), _drive_url(src_url), _drive_url(dest_url)
    src, dest = _drive_path(src_url), _drive_path(dest_url)
    source = _drive_stat(src_url, auth)
    if source is None:
        raise FileNotFoundError(f"{src} is not on the drive")
    target = _drive_stat(dest_url, auth)
    if target is not None or overwrite:
        return _drive_red(DRIVE_EDIT, {"op": op, "url": src_url, "dest_url": dest_url,
                                       "size": None if source["dir"] else source["size"],
                                       "source": _there(source), "replaces": _there(target)},
                          auth, actor)
    method, kind, verb = ("MOVE", "drive.move", "moved") if op == "move" else \
        ("COPY", "drive.copy", "copied")
    r = _drive_request(method, src_url, auth,
                       headers={"Destination": dest_url, "Overwrite": "F"})
    if r.status_code == 412:
        raise Conflict(f"{dest} appeared on the drive just now; nothing {verb} "
                       f"(run it again: replacing it needs the owner's 👍)")
    _drive_relocate_ok(r, method, src, dest)
    _drive_log(actor, kind, src, f"{verb} {src} to {dest}", src_url)
    return f"{verb} {src} to {dest}"


def _drive_relocate_ok(r, method: str, src: str, dest: str) -> None:
    if r.status_code == 404:
        raise FileNotFoundError(f"{src} is not on the drive")
    if r.status_code == 409:
        raise FileNotFoundError(f"the folder for {dest} does not exist on the drive")
    if r.status_code not in (201, 204):
        raise RuntimeError(f"{method} {src} answered {r.status_code}")


def drive_mv(src_url: str, dest_url: str, *, auth, actor: str, overwrite: bool = False) -> str:
    """Move to a new path (amber), or onto something (an edit, 👍 first)."""
    return _drive_relocate("move", src_url, dest_url, auth=auth, actor=actor, overwrite=overwrite)


def drive_cp(src_url: str, dest_url: str, *, auth, actor: str, overwrite: bool = False) -> str:
    """Copy to a new path (amber), or onto something (an edit, 👍 first)."""
    return _drive_relocate("copy", src_url, dest_url, auth=auth, actor=actor, overwrite=overwrite)


def drive_rm(url: str, *, auth, actor: str) -> str:
    """Delete a file or folder: always red, the owner's 👍 first. Seafile keeps
    it in the library's trash."""
    auth, url = _drive_auth(auth), _drive_url(url)
    there = _drive_stat(url, auth)
    if there is None:
        raise FileNotFoundError(f"{_drive_path(url)} is not on the drive")
    return _drive_red(DRIVE_DELETE, {"op": "delete", "url": url, "target": _there(there)},
                      auth, actor)


# -- red.py's side: the card, and the write after the tap ---------------------

def _bytes(n) -> str:
    if n is None:
        return "size unknown"
    return f"{n:,} bytes" + (f" ({n / 1e6:.1f} MB)" if n >= 1_000_000 else "")


def _what(stat: dict | None) -> str:
    if stat is None:
        return "nothing is there now"
    if stat.get("dir"):
        return "a folder" + (f", modified {stat['modified']}" if stat.get("modified") else "")
    return _bytes(stat.get("size")) + (f", modified {stat['modified']}" if stat.get("modified") else "")


def drive_render(kind: str, p: dict) -> str:
    """The card for a drive.edit or drive.delete payload. Paths come from the
    URLs that will be used, never from a description."""
    op = p.get("op")
    url = _drive_url(p.get("url") or "")
    path = _drive_path(url)
    old = "\n\nThe old version stays in the library's file history."
    if kind == DRIVE_DELETE:
        if op != "delete":
            raise ValueError("drive.delete is only for rm")
        target = p.get("target")
        return "\n".join([
            "Delete from your drive?", "",
            f"Path: {path}",
            f"What: {_what(target)}", "",
            "Seafile keeps it in the library's trash."])
    if kind != DRIVE_EDIT:
        raise ValueError(f"not a drive kind: {kind}")
    replaces = p.get("replaces")
    if op == "put":
        size, local = p.get("size"), p.get("local_path")
        if not isinstance(size, int) or not local or not p.get("sha256"):
            raise ValueError("a drive.edit upload needs local_path, size and sha256")
        head = "Replace a file on your drive?" if replaces else \
            "Write a file on your drive, replacing whatever is there by then?"
        return "\n".join([
            head, "",
            "Operation: upload",
            f"Path: {path}",
            f"Now there: {_what(replaces)}",
            f"New file: {_bytes(size)}, from {local}"]) + (old if replaces else
            "\n\nIf something appears there before this runs, nothing is written.")
    if op in ("move", "copy"):
        dest = _drive_path(_drive_url(p.get("dest_url") or ""))
        verb = "Move" if op == "move" else "Copy"
        source = p.get("source") or {}
        new = "a folder" if source.get("dir") else _bytes(p.get("size"))
        head = f"{verb} onto an existing {'folder' if (replaces or {}).get('dir') else 'file'} " \
               f"on your drive?" if replaces else f"{verb} on your drive, replacing whatever is there by then?"
        return "\n".join([
            head, "",
            f"Operation: {op}",
            f"From: {path}",
            f"To: {dest}",
            f"Now at {dest}: {_what(replaces)}",
            f"New file: {new}"]) + (old if replaces else
            "\n\nIf something appears there before this runs, nothing is written.")
    raise ValueError(f"unknown drive.edit operation {op!r}")


def _drive_acting(what: str) -> tuple[str, str]:  # (user, password)
    from . import red  # noqa: PLC0415
    if red.acting() is None:
        raise PermissionError(f"a drive {what} runs only inside red.execute, after the owner's 👍")
    auth = _DRIVE_AUTH.get()
    if auth is None:
        # Another process holds the approval but not the password: fail closed.
        raise PermissionError(f"the drive password was not given to this process; "
                              f"run the {what} again from `herald drive`")
    return auth


def _same(now: dict | None, then: dict | None, what: str) -> None:
    if (now is None) != (then is None) or (now and then and (
            now.get("dir") != then.get("dir")
            or (then.get("etag") and now.get("etag") != then.get("etag"))
            or (not then.get("etag") and now.get("size") != then.get("size")))):
        raise Conflict(f"{what} changed since the card was shown; nothing written. "
                       f"Run it again for a new card.")


def drive_perform_edit(p: dict) -> tuple[str, str]:
    auth = _drive_acting("edit")
    drive_render(DRIVE_EDIT, p)                    # the payload is still well formed
    url, op, replaces = p["url"], p["op"], p.get("replaces")
    path = _drive_path(url)
    if op == "put":
        src = pathlib.Path(p["local_path"])
        if src.stat().st_size != p["size"] or _sha256(src) != p["sha256"]:
            raise Conflict(f"{src} changed since the card was shown; nothing written. "
                           f"Run it again for a new card.")
        _same(_drive_stat(url, auth), replaces, path)
        headers = {"If-Match": replaces["etag"]} if replaces and replaces.get("etag") else \
            ({} if replaces else {"If-None-Match": "*"})
        r = _drive_put_file(url, src, auth, headers=headers)
        if r.status_code == 412:
            raise Conflict(f"{path} changed since the card was shown; nothing written")
        _drive_put_ok(r, path)
        what = "replaced" if replaces else "wrote"
        return (f"{what} {path} with {src.name} ({p['size']} bytes)", f"drive:{path}")
    dest_url = p["dest_url"]
    dest = _drive_path(dest_url)
    _same(_drive_stat(url, auth), p.get("source"), path)
    _same(_drive_stat(dest_url, auth), replaces, dest)
    method, verb = ("MOVE", "moved") if op == "move" else ("COPY", "copied")
    r = _drive_request(method, url, auth, headers={
        "Destination": dest_url, "Overwrite": "T" if replaces else "F"})
    if r.status_code == 412:
        raise Conflict(f"{dest} changed since the card was shown; nothing {verb}")
    _drive_relocate_ok(r, method, path, dest)
    return (f"{verb} {path} to {dest}" + (", replacing what was there" if replaces else ""),
            f"drive:{dest}")


def drive_perform_delete(p: dict) -> tuple[str, str]:
    auth = _drive_acting("delete")
    drive_render(DRIVE_DELETE, p)
    url, then = p["url"], p.get("target")
    path = _drive_path(url)
    now = _drive_stat(url, auth)
    if now is None:
        raise FileNotFoundError(f"{path} is not on the drive")
    _same(now, then, path)
    headers = {"If-Match": then["etag"]} if then and then.get("etag") and not then.get("dir") else {}
    r = _drive_request("DELETE", url, auth, headers=headers)
    if r.status_code == 404:
        raise FileNotFoundError(f"{path} is not on the drive")
    if r.status_code == 412:
        raise Conflict(f"{path} changed since the card was shown; nothing deleted")
    if r.status_code not in (200, 204):
        raise RuntimeError(f"DELETE {path} answered {r.status_code}")
    return (f"deleted {path} ({'a folder' if then and then.get('dir') else _bytes((then or {}).get('size'))}; "
            f"recoverable from the library's trash)", f"drive:{path}")


# --------------------------------------------------------------------------
# Small shared helpers for syncs
# --------------------------------------------------------------------------

def norm_title(t: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())[:36]


def same_start(a: str | None, b: str | None) -> bool:
    """Compare two starts that may be a date or a datetime.

    An all-day event reads back as "2026-08-31" while a source may carry
    "2026-08-31T00:00:00-04:00"; comparing raw fails and the event gets
    duplicated on every run instead of adopted.
    """
    a, b = (a or ""), (b or "")
    if not a or not b:
        return False
    if len(a) == 10 or len(b) == 10:
        return a[:10] == b[:10]
    if a[:16] == b[:16]:
        return True
    try:
        return dt.datetime.fromisoformat(a) == dt.datetime.fromisoformat(b)
    except ValueError:
        return False


# --------------------------------------------------------------------------
# Private sessions write nothing. Every write in this module takes `actor`,
# because every write is logged under one, so that parameter is what marks a
# function as a write. Wrapping by that rule, here at the bottom, covers a
# function added later without anyone having to remember this exists. The
# refusal comes before any connection: the actions row a private session
# could not write is not what stops it.
# --------------------------------------------------------------------------

def _refusing_in_private(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        private.refuse(f"pimwrite.{fn.__name__}")
        return fn(*args, **kwargs)
    return wrapper


for _name, _fn in list(globals().items()):
    if inspect.isfunction(_fn) and _fn.__module__ == __name__ \
            and "actor" in inspect.signature(_fn).parameters:
        globals()[_name] = _refusing_in_private(_fn)
