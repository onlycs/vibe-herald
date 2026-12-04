"""iCalendar and vCard, converted to the shapes the rest of Herald reasons about.

Herald's calendar code (calsync, deadlines, amber, the scout cycle) was written
against one event shape, and that shape is kept as the program's own:

    {"id", "summary", "location", "description",
     "start": {"dateTime": iso, "timeZone": tz} | {"date": "YYYY-MM-DD"},
     "end": same, "colorId", "transparency": "opaque" | "transparent",
     "source": {"title", "url"}, "reminders": {"overrides": [{"minutes"}]},
     "extendedProperties": {"private": {"syncKey", "syncHash", ...}},
     "attendees": [{"email", "self"}], "organizer": {"email", "self"},
     "status", "recurringEventId"}

This module maps it to and from VEVENT. Herald's own identity properties live
in one `X-HERALD-PRIVATE` property holding JSON, because iCalendar property
names are case-insensitive and the keys are not. `colorId` is a small palette
token (1-11), written as RFC 7986 `COLOR` for clients and `X-HERALD-COLOR-ID`
so it reads back exactly.

Recurring events are expanded here, because CalDAV stores one resource with a
rule where Herald wants the fifteen lectures a query can reason about. An
instance's id is `<resource>#<recurrence id>`; changing one instance writes an
override (a VEVENT with RECURRENCE-ID) into the same resource.

Nothing here adds an ATTENDEE or ORGANIZER. Anything already there is marked
`SCHEDULE-AGENT=CLIENT` before a write, which tells a scheduling server
(RFC 6638) not to send invitations on Herald's behalf.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
import uuid
from zoneinfo import ZoneInfo

import icalendar
from dateutil.rrule import rruleset, rrulestr

from . import config

PRODID = "-//Herald//pimwrite//EN"

#: Herald's palette ids (Google's numbering, kept so configs and stored colours
#: still mean the same thing) as CSS colour names for RFC 7986 COLOR.
COLORS = {"1": "lavender", "2": "darkseagreen", "3": "mediumorchid", "4": "lightcoral",
          "5": "gold", "6": "darkorange", "7": "deepskyblue", "8": "gray",
          "9": "royalblue", "10": "green", "11": "red"}
_COLOR_IDS = {v: k for k, v in COLORS.items()}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def new_uid() -> str:
    return f"{uuid.uuid4()}@herald"


def parse(text: str) -> icalendar.Calendar:
    return icalendar.Calendar.from_ical(text)


def new_calendar() -> icalendar.Calendar:
    cal = icalendar.Calendar()
    cal.add("prodid", PRODID)
    cal.add("version", "2.0")
    return cal


def serialize(cal: icalendar.Calendar) -> str:
    try:
        cal.add_missing_timezones()
    except Exception:  # noqa: BLE001 -- an unknown TZID still serialises without one
        pass
    return cal.to_ical().decode("utf-8")


def _text(comp, name: str) -> str:
    v = comp.get(name)
    if v is None:
        return ""
    if isinstance(v, list):
        v = v[0]
    return str(v)


def _tzname(value) -> str | None:
    tz = getattr(value, "tzinfo", None)
    if tz is None:
        return None
    return getattr(tz, "key", None) or getattr(tz, "zone", None) or str(tz)


def _local_tz():
    return config.tz()


def block(value) -> dict:
    """A date or datetime as an event's start/end block."""
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:            # floating: the user's own wall clock
            value = value.replace(tzinfo=_local_tz())
        name = _tzname(value)
        out = {"dateTime": value.isoformat()}
        if name and name.upper() != "UTC":
            out["timeZone"] = name
        return out
    return {"date": value.isoformat()}


def from_block(b: dict):
    """An event block back to a date or an aware datetime."""
    if not b:
        raise ValueError("empty time block")
    if b.get("dateTime"):
        t = dt.datetime.fromisoformat(b["dateTime"].replace("Z", "+00:00"))
        tz = b.get("timeZone")
        if tz:
            zone = ZoneInfo(tz)
            t = t.astimezone(zone) if t.tzinfo else t.replace(tzinfo=zone)
        elif t.tzinfo is None:
            t = t.replace(tzinfo=_local_tz())
        return t
    if b.get("date"):
        return dt.date.fromisoformat(b["date"][:10])
    raise ValueError(f"no date or dateTime in {b!r}")


def block_value(b: dict) -> str:
    return (b or {}).get("dateTime") or (b or {}).get("date") or ""


def _set(comp, name: str, value) -> None:
    if name in comp:
        del comp[name]
    if value not in (None, ""):
        comp.add(name, value)


def _private(comp) -> dict:
    raw = _text(comp, "X-HERALD-PRIVATE")
    if not raw:
        return {}
    try:
        val = json.loads(raw)
    except ValueError:
        return {}
    return val if isinstance(val, dict) else {}


def _set_private(comp, props: dict) -> None:
    props = {k: v for k, v in props.items() if v not in (None, "")}
    if "X-HERALD-PRIVATE" in comp:
        del comp["X-HERALD-PRIVATE"]
    if props:
        comp.add("X-HERALD-PRIVATE", json.dumps(props, sort_keys=True, ensure_ascii=True))


def _mail(value) -> str:
    return re.sub(r"(?i)^mailto:", "", str(value or "")).strip()


def no_scheduling(comp) -> None:
    """Tell a scheduling server not to send anything for this component."""
    for name in ("ATTENDEE", "ORGANIZER"):
        v = comp.get(name)
        for item in (v if isinstance(v, list) else [v] if v is not None else []):
            item.params["SCHEDULE-AGENT"] = "CLIENT"


def _touch(comp) -> None:
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    _set(comp, "DTSTAMP", now)
    _set(comp, "LAST-MODIFIED", now)


# --------------------------------------------------------------------------
# VEVENT <-> event dict
# --------------------------------------------------------------------------

def _end_of(comp, start):
    if comp.get("DTEND") is not None:
        return comp.get("DTEND").dt
    if comp.get("DURATION") is not None:
        return start + comp.get("DURATION").dt
    if isinstance(start, dt.datetime):
        return start
    return start + dt.timedelta(days=1)


def event_dict(comp, *, me: set[str] | None = None) -> dict:
    """One VEVENT (or one expanded instance of it) as Herald's event shape."""
    me = {m.lower() for m in (me or set())}
    start = comp.get("DTSTART").dt
    end = _end_of(comp, start)
    color = _text(comp, "X-HERALD-COLOR-ID") or _COLOR_IDS.get(_text(comp, "COLOR").lower(), "")
    ev = {
        "summary": _text(comp, "SUMMARY"),
        "location": _text(comp, "LOCATION"),
        "description": _text(comp, "DESCRIPTION"),
        "start": block(start),
        "end": block(end),
        "colorId": color,
        "transparency": "transparent" if _text(comp, "TRANSP").upper() == "TRANSPARENT" else "opaque",
        "status": (_text(comp, "STATUS") or "CONFIRMED").lower(),
        "extendedProperties": {"private": _private(comp)},
    }
    if url := _text(comp, "URL"):
        ev["source"] = {"title": _text(comp, "X-HERALD-SOURCE-TITLE") or "Source", "url": url}
    alarms = []
    for sub in comp.subcomponents:
        if sub.name == "VALARM" and sub.get("TRIGGER") is not None:
            trig = sub.get("TRIGGER").dt
            if isinstance(trig, dt.timedelta):
                alarms.append({"method": "popup", "minutes": int(-trig.total_seconds() // 60)})
    ev["reminders"] = {"useDefault": False, "overrides": alarms}
    attendees = comp.get("ATTENDEE")
    attendees = attendees if isinstance(attendees, list) else [attendees] if attendees else []
    ev["attendees"] = [{"email": _mail(a), "self": _mail(a).lower() in me} for a in attendees]
    if comp.get("ORGANIZER") is not None:
        org = _mail(comp.get("ORGANIZER"))
        ev["organizer"] = {"email": org, "self": org.lower() in me}
    return ev


def _apply_fields(comp, body: dict) -> None:
    """Write the fields present in `body` onto a VEVENT. Patch semantics:
    absent keys are left alone; None or "" clears."""
    if "attendees" in body or "organizer" in body:
        raise PermissionError("Herald never adds attendees or an organizer: "
                              "an invitation reaches another person, which is red")
    for key, prop in (("summary", "SUMMARY"), ("location", "LOCATION"),
                      ("description", "DESCRIPTION")):
        if key in body:
            _set(comp, prop, body[key] or None)
    for key, prop in (("start", "DTSTART"), ("end", "DTEND")):
        if key in body and body[key]:
            _set(comp, prop, from_block(body[key]))
            if key == "end" and "DURATION" in comp:
                del comp["DURATION"]
    if "colorId" in body:
        cid = str(body["colorId"] or "")
        _set(comp, "X-HERALD-COLOR-ID", cid or None)
        _set(comp, "COLOR", COLORS.get(cid) if cid else None)
    if "transparency" in body:
        _set(comp, "TRANSP", "TRANSPARENT" if body["transparency"] == "transparent" else "OPAQUE")
    if "source" in body:
        src = body["source"] or {}
        _set(comp, "URL", src.get("url") or None)
        _set(comp, "X-HERALD-SOURCE-TITLE", (src.get("title") or None) if src.get("url") else None)
    if "reminders" in body:
        comp.subcomponents = [s for s in comp.subcomponents if s.name != "VALARM"]
        for o in (body["reminders"] or {}).get("overrides") or []:
            alarm = icalendar.Alarm()
            alarm.add("action", "DISPLAY")
            alarm.add("description", "Reminder")
            alarm.add("trigger", dt.timedelta(minutes=-int(o.get("minutes") or 0)))
            comp.add_component(alarm)
    if "extendedProperties" in body:
        props = _private(comp)
        props.update(((body["extendedProperties"] or {}).get("private")) or {})
        _set_private(comp, props)
    _touch(comp)


def new_event(body: dict, *, uid: str | None = None) -> tuple[icalendar.Calendar, str]:
    """A whole calendar object for a new event. Returns (calendar, uid)."""
    uid = uid or new_uid()
    cal = new_calendar()
    ev = icalendar.Event()
    ev.add("uid", uid)
    ev.add("sequence", 0)
    ev.add("created", dt.datetime.now(dt.timezone.utc).replace(microsecond=0))
    _apply_fields(ev, {"transparency": "opaque", **body})
    cal.add_component(ev)
    return cal, uid


def replace_fields(comp, body: dict) -> None:
    """A full update: every field Herald manages is set from `body`; the
    resource's identity, recurrence and any attendees are kept."""
    full = {"summary": "", "location": "", "description": "", "colorId": "",
            "source": None, "reminders": {"overrides": []}}
    full.update(body)
    # A full update replaces Herald's private properties rather than merging.
    if "X-HERALD-PRIVATE" in comp:
        del comp["X-HERALD-PRIVATE"]
    _apply_fields(comp, full)


def patch_fields(comp, patch: dict) -> None:
    _apply_fields(comp, patch)


# --------------------------------------------------------------------------
# Recurrence
# --------------------------------------------------------------------------

def rid_key(value) -> str:
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            return value.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return value.strftime("%Y%m%dT%H%M%S")
    return value.strftime("%Y%m%d")


def _naive_local(t: dt.datetime) -> dt.datetime:
    return t.astimezone(_local_tz()).replace(tzinfo=None) if t.tzinfo else t


def _align(value, base: dt.datetime):
    """Make a date/datetime comparable with the rule's DTSTART."""
    if not isinstance(value, dt.datetime):
        value = dt.datetime.combine(value, base.time() if base.tzinfo is None else dt.time())
        if base.tzinfo is not None:
            value = value.replace(tzinfo=base.tzinfo)
        return value
    if base.tzinfo is None:
        return _naive_local(value)
    if value.tzinfo is None:
        return value.replace(tzinfo=base.tzinfo)
    return value


def _dates(prop) -> list:
    if prop is None:
        return []
    out = []
    for item in (prop if isinstance(prop, list) else [prop]):
        for d in getattr(item, "dts", []):
            v = d.dt
            if isinstance(v, tuple):          # a PERIOD: its start
                v = v[0]
            out.append(v)
    return out


def occurrences(comp, lo: dt.datetime, hi: dt.datetime, limit: int = 2000) -> list:
    """Starts of a recurring VEVENT in [lo, hi], as dates or aware datetimes."""
    start = comp.get("DTSTART").dt
    all_day = not isinstance(start, dt.datetime)
    base = dt.datetime.combine(start, dt.time()) if all_day else start
    rs = rruleset()
    rules = comp.get("RRULE")
    for rr in (rules if isinstance(rules, list) else [rules] if rules is not None else []):
        rr = copy.deepcopy(rr)
        if "UNTIL" in rr:
            until = rr["UNTIL"][0]
            if base.tzinfo is not None:
                if not isinstance(until, dt.datetime):
                    until = dt.datetime.combine(until, dt.time(23, 59, 59), base.tzinfo)
                elif until.tzinfo is None:
                    until = until.replace(tzinfo=base.tzinfo)
                until = until.astimezone(dt.timezone.utc)
            else:
                until = _align(until, base) if isinstance(until, dt.datetime) \
                    else dt.datetime.combine(until, dt.time(23, 59, 59))
            rr["UNTIL"] = [until]
        rs.rrule(rrulestr(rr.to_ical().decode(), dtstart=base))
    for v in _dates(comp.get("RDATE")):
        rs.rdate(_align(v, base))
    for v in _dates(comp.get("EXDATE")):
        rs.exdate(_align(v, base))
    if base.tzinfo is None:
        lo_c, hi_c = _naive_local(lo), _naive_local(hi)
    else:
        lo_c, hi_c = lo, hi
    out = []
    for occ in rs.xafter(lo_c, inc=True, count=limit):
        if occ > hi_c:
            break
        if all_day:
            out.append(occ.date())
        elif occ.tzinfo is None:
            out.append(occ.replace(tzinfo=_local_tz()))
        else:
            out.append(occ)
    return out


def _as_dt(v) -> dt.datetime:
    if isinstance(v, dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=_local_tz())
    return dt.datetime.combine(v, dt.time(), _local_tz())


def _overlaps(start, end, lo, hi) -> bool:
    s, e = _as_dt(start), _as_dt(end)
    if e <= s:
        e = s + dt.timedelta(seconds=1)
    return s < hi and e > lo


def instances(cal: icalendar.Calendar, lo: dt.datetime, hi: dt.datetime) -> list[tuple]:
    """Every VEVENT occurrence overlapping [lo, hi).

    Returns [(component, rid or None)]: the component is the override for that
    instance, or a copy of the master moved to that occurrence.
    """
    masters, overrides = {}, {}
    for comp in cal.walk("VEVENT"):
        if comp.get("DTSTART") is None:
            continue
        uid = _text(comp, "UID")
        if comp.get("RECURRENCE-ID") is not None:
            overrides.setdefault(uid, {})[rid_key(comp.get("RECURRENCE-ID").dt)] = comp
        else:
            masters[uid] = comp
    out = []
    for uid, m in masters.items():
        start = m.get("DTSTART").dt
        dur = _end_of(m, start) - start
        if m.get("RRULE") is None and m.get("RDATE") is None:
            if _overlaps(start, start + dur, lo, hi):
                out.append((m, None))
            continue
        span = dur if isinstance(dur, dt.timedelta) else dt.timedelta(0)
        mine = overrides.get(uid, {})
        for occ in occurrences(m, lo - span - dt.timedelta(days=1), hi):
            key = rid_key(occ)
            if key in mine:
                continue
            if _overlaps(occ, occ + dur, lo, hi):
                out.append((moved(m, occ), key))
    for uid, ovs in overrides.items():
        for key, ov in ovs.items():
            s = ov.get("DTSTART").dt
            if _overlaps(s, _end_of(ov, s), lo, hi):
                out.append((ov, key))
    return out


def moved(master, occ):
    """A copy of a recurring master standing for one occurrence."""
    comp = icalendar.Event.from_ical(master.to_ical())
    start = master.get("DTSTART").dt
    dur = _end_of(master, start) - start
    for name in ("RRULE", "RDATE", "EXDATE", "DTSTART", "DTEND", "DURATION"):
        if name in comp:
            del comp[name]
    comp.add("dtstart", occ)
    comp.add("dtend", occ + dur)
    return comp


def override_for(cal: icalendar.Calendar, rid: str):
    """The VEVENT to edit for one instance, creating the override if needed."""
    master = None
    for comp in cal.walk("VEVENT"):
        r = comp.get("RECURRENCE-ID")
        if r is not None and rid_key(r.dt) == rid:
            return comp
        if r is None:
            master = comp
    if master is None:
        raise LookupError(f"no recurring event for instance {rid}")
    near = _as_dt(_rid_value(rid))
    occ = next((o for o in occurrences(master, near - dt.timedelta(days=1),
                                       near + dt.timedelta(days=1))
                if rid_key(o) == rid), None)
    if occ is None:
        raise LookupError(f"{rid} is not an occurrence of this event")
    comp = moved(master, occ)
    comp.add("recurrence-id", occ)
    cal.add_component(comp)
    return comp


def _rid_value(rid: str):
    if len(rid) == 8:
        return dt.date(int(rid[:4]), int(rid[4:6]), int(rid[6:8]))
    t = dt.datetime.strptime(rid.rstrip("Z"), "%Y%m%dT%H%M%S")
    return t.replace(tzinfo=dt.timezone.utc) if rid.endswith("Z") else t


def master_of(cal: icalendar.Calendar):
    for comp in cal.walk("VEVENT"):
        if comp.get("RECURRENCE-ID") is None:
            return comp
    events = cal.walk("VEVENT")
    return events[0] if events else None


# --------------------------------------------------------------------------
# VTODO
# --------------------------------------------------------------------------

def _iso(v) -> str | None:
    if v is None:
        return None
    v = v.dt if hasattr(v, "dt") else v
    if isinstance(v, dt.datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=_local_tz())
        return v.isoformat()
    return v.isoformat()


def todo_dict(comp, *, me: set[str] | None = None) -> dict:
    me = {m.lower() for m in (me or set())}
    status = _text(comp, "STATUS").upper()
    attendees = comp.get("ATTENDEE")
    attendees = attendees if isinstance(attendees, list) else [attendees] if attendees else []
    others = [a for a in attendees if _mail(a).lower() not in me]
    org = _mail(comp.get("ORGANIZER")) if comp.get("ORGANIZER") is not None else ""
    parent = None
    rel = comp.get("RELATED-TO")
    for r in (rel if isinstance(rel, list) else [rel] if rel is not None else []):
        if str(r.params.get("RELTYPE", "PARENT")).upper() == "PARENT":
            parent = str(r)
    return {
        "uid": _text(comp, "UID"),
        "title": _text(comp, "SUMMARY"),
        "notes": _text(comp, "DESCRIPTION") or None,
        "status": {"COMPLETED": "completed", "CANCELLED": "cancelled"}.get(status, "needsAction"),
        "due": _iso(comp.get("DUE")),
        "completed": _iso(comp.get("COMPLETED")),
        "updated": _iso(comp.get("LAST-MODIFIED")),
        "parent": parent,
        "assigned": bool(others) or bool(org and org.lower() not in me),
    }


def new_todo(*, title: str, notes: str | None = None, due: str | None = None,
             uid: str | None = None) -> tuple[icalendar.Calendar, str]:
    uid = uid or new_uid()
    cal = new_calendar()
    todo = icalendar.Todo()
    todo.add("uid", uid)
    todo.add("created", dt.datetime.now(dt.timezone.utc).replace(microsecond=0))
    todo.add("summary", title)
    todo.add("status", "NEEDS-ACTION")
    if notes:
        todo.add("description", notes)
    if due:
        todo.add("due", dt.date.fromisoformat(due[:10]))
    _touch(todo)
    cal.add_component(todo)
    return cal, uid


def set_todo_status(comp, status: str) -> None:
    if status == "completed":
        _set(comp, "STATUS", "COMPLETED")
        _set(comp, "COMPLETED", dt.datetime.now(dt.timezone.utc).replace(microsecond=0))
        _set(comp, "PERCENT-COMPLETE", 100)
    else:
        _set(comp, "STATUS", "NEEDS-ACTION")
        _set(comp, "COMPLETED", None)
        _set(comp, "PERCENT-COMPLETE", None)
    _touch(comp)


def todo_of(cal: icalendar.Calendar):
    todos = cal.walk("VTODO")
    return todos[0] if todos else None


# --------------------------------------------------------------------------
# vCard (3.0 and 4.0): enough to name people and add an address
# --------------------------------------------------------------------------

def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def _unescape(v: str) -> str:
    return re.sub(r"\\([\\,;nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), v)


def _escape(v: str) -> str:
    return (v.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
            .replace("\n", "\\n"))


def vcard(text: str) -> dict:
    """A vCard's useful fields."""
    out = {"uid": "", "name": "", "emails": [], "phones": [], "organization": None,
           "title": None, "note": None, "addresses": []}
    for line in _unfold(text):
        if ":" not in line:
            continue
        head, value = line.split(":", 1)
        name = head.split(";", 1)[0].split(".")[-1].upper()
        if name == "FN":
            out["name"] = _unescape(value).strip()
        elif name == "N" and not out["name"]:
            parts = [_unescape(p) for p in value.split(";")]
            out["name"] = " ".join(p for p in (parts[1:2] + parts[:1]) if p).strip()
        elif name == "EMAIL":
            out["emails"].append(_mail(_unescape(value)))
        elif name == "TEL":
            out["phones"].append(re.sub(r"(?i)^tel:", "", _unescape(value)).strip())
        elif name == "ORG":
            out["organization"] = _unescape(value.split(";")[0]).strip() or None
        elif name == "TITLE":
            out["title"] = _unescape(value).strip() or None
        elif name == "NOTE":
            out["note"] = _unescape(value).strip() or None
        elif name == "UID":
            out["uid"] = value.strip()
        elif name == "ADR":
            parts = [_unescape(p) for p in re.split(r"(?<!\\);", value)]
            out["addresses"].append(", ".join(p for p in parts if p.strip()))
    out["emails"] = [e for e in out["emails"] if e]
    out["phones"] = [p for p in out["phones"] if p]
    return out


def vcard_set_home_address(text: str, formatted: str) -> str:
    """The same card with its home address set to one formatted line.

    Every other line is kept byte for byte; a previous home ADR is replaced,
    any other address is left alone.
    """
    lines = _unfold(text)
    version = next((ln.split(":", 1)[1].strip() for ln in lines
                    if ln.upper().startswith("VERSION:")), "3.0")
    param = "TYPE=home" if version.startswith("4") else "TYPE=HOME"
    new = f"ADR;{param}:;;{_escape(formatted)};;;;"
    out, placed = [], False
    for ln in lines:
        head = ln.split(":", 1)[0].upper()
        if head.split(";", 1)[0].split(".")[-1] == "ADR" and "HOME" in head:
            if not placed:
                out.append(new)
                placed = True
            continue
        if ln.upper() == "END:VCARD" and not placed:
            out.append(new)
            placed = True
        out.append(ln)
    return "\r\n".join(out) + "\r\n"
