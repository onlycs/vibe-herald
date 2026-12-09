"""Everything umd reads from mail or writes to a calendar, in one file.

Upstream read Gmail labels out of `gmail` facts and wrote the campus events
calendar through `lib/herald/gwrite.py`. This install has no Google: mail and
calendars are Purelymail over IMAP and CalDAV, read by core's `mail` and
`calendars` collectors and written through `lib/herald/pimwrite.py`. The two
touch points are still isolated here, so a change in either is one file.

**Mail is read from facts, never from IMAP.** Herald's mail collectors write
`message` facts under each source whose manifest (or core) role is `mail`
(`extensions.mail_sources()`); this reads those. A message counts as campus
mail when it is filed in one of the folders the user names in
`umd.event_mail_folders` (IMAP folder names, matched against `data.folder`),
or carries one of them as a label (`data.labels`, by name or by the id of a
`label` fact of the same source), so a source that models folders as labels
works too.

**Calendar writes go through Herald's single write door, never direct HTTP.**
The diff, adoption rules, caps and writing live in core `lib/herald/calsync.py`,
which writes through the door and logs each change to the `actions` table.
This module only resolves the calendar, reads its window and builds event
bodies, all through the door.
"""

from __future__ import annotations

import datetime as dt
import json

from herald import config, extensions

DEFAULT_CALENDAR = "UMD Campus Events"


class Unavailable(RuntimeError):
    """The calendar door is not usable on this install (yet)."""


# --------------------------------------------------------------------------
# Mail


def event_mail_folders() -> list[str]:
    """The folders whose mail is read for events.

    `umd.event_mail_labels` was upstream's name, when they were Gmail labels;
    it is still honoured so an older config keeps working.
    """
    value = config.get("umd.event_mail_folders")
    if value is None:
        value = config.get("umd.event_mail_labels")
    return [str(v) for v in (value or []) if str(v).strip()]


def _folder_match(folder: str, wanted: set[str]) -> bool:
    """`Maryland` matches `Maryland`, `INBOX/Maryland` and `INBOX.Maryland`."""
    f = (folder or "").strip().strip('"').lower()
    if not f:
        return False
    leaf = f.replace(".", "/").rsplit("/", 1)[-1]
    return f in wanted or leaf in wanted


def campus_mail(con, folders: list[str], since: dt.datetime) -> list[dict]:
    """Mail facts filed under `folders` since `since`, oldest first, as
    {"id", "ts", "subject", "from", "body"}.

    Core's IMAP collector (`collectors/mail.py`, source `mail`) stores each
    message with `data.folder` (its folder, the inbox first), `data.labels`
    (its IMAP keywords plus the names of every folder it is in) and
    `data.from`. It reads only the folders in `mail.folders`, so a campus
    folder named here has to be listed there too.
    """
    if not folders:
        return []
    wanted = {f.strip().lower() for f in folders}
    out = []
    for source in extensions.mail_sources():
        label_ids = {r[0] for r in con.execute(
            "SELECT external_id, title FROM facts WHERE source=? AND kind='label'", (source,))
            if (r[1] or "").strip().lower() in wanted}
        for r in con.execute("""SELECT external_id, ts, title, body, data FROM facts
                                WHERE source=? AND kind='message' AND ts >= ?""",
                             (source, since.isoformat())):
            try:
                d = json.loads(r["data"] or "{}")
            except json.JSONDecodeError:
                continue
            if d.get("in_trash") or d.get("in_spam") or d.get("collected", True) is False:
                continue               # Trash/Junk, or read on demand from a folder not collected
            labels = {str(x) for x in d.get("labels") or []}
            if not (_folder_match(d.get("folder") or "", wanted)
                    or labels & label_ids
                    or {x.lower() for x in labels} & wanted):
                continue
            out.append({"id": r["external_id"], "ts": r["ts"], "subject": r["title"] or "",
                        "from": d.get("from") or "", "body": r["body"] or ""})
    return sorted(out, key=lambda m: m["ts"] or "")


# --------------------------------------------------------------------------
# Calendar


def _door():
    """Herald's single write door for calendars.

    `lib/herald/pimwrite.py`, which replaced `gwrite.py` with the same
    calendar API: `calendar_id(name)` (a CalDAV collection URL),
    `calendar_window(cal_id, lo, hi)` returning dicts with id, syncKey,
    summary, start, end, location, description, colorId, managed and
    user_modified, and `build_event(...)` with the keyword arguments below.
    """
    import importlib  # noqa: PLC0415
    try:
        pimwrite = importlib.import_module("herald.pimwrite")
    except ImportError:
        raise Unavailable("the calendar write door (lib/herald/pimwrite.py) is not in "
                          "this Herald yet; campus events stay off the calendar") from None
    return pimwrite


def _calsync():
    """Core's calendar diff engine, which writes through the door.

    `lib/herald/calsync.py` writes through pimwrite; `plan`, `guard`,
    `describe`, `apply` and `covered_elsewhere` kept gwrite-era signatures.
    Imported lazily so that merely loading this extension connects to nothing.
    """
    from herald import calsync  # noqa: PLC0415
    return calsync


def calendar_name() -> str:
    return config.get("calendars.write.campus_event") or DEFAULT_CALENDAR


def available() -> str | None:
    """Why campus events cannot be written now, or None if they can."""
    try:
        _door()
    except Unavailable as exc:
        return str(exc)
    return None


def calendar_id(name: str) -> str:
    cal_id = _door().calendar_id(name)
    if not cal_id:
        # Not created here: a new calendar is the user's call, and a collector
        # must not invent one. `herald calendar create` is the interactive door.
        raise RuntimeError(f"no calendar named {name!r} on this account; create it first "
                           f"(herald calendar create {name!r} --said '...')")
    return cal_id


def calendar_window(cal_id: str, lo: dt.datetime, hi: dt.datetime) -> list[dict]:
    return _door().calendar_window(cal_id, lo, hi)


def build_event(*, summary: str, start: str, end: str | None, all_day: bool,
                location: str, description: str, color_id: str | None,
                sync_key: str, source_url: str | None, source_title: str) -> dict:
    return _door().build_event(
        summary=summary, start=start, end=end, all_day=all_day, location=location,
        description=description, color_id=color_id, sync_key=sync_key,
        source_url=source_url, source_title=source_title)


def covered_elsewhere(con):
    return _calsync().covered_elsewhere(con)


def plan(*args, **kwargs):
    return _calsync().plan(*args, **kwargs)


def guard(*args, **kwargs):
    return _calsync().guard(*args, **kwargs)


def describe(ops):
    return _calsync().describe(ops)


def apply(con, ops, **kwargs) -> dict:
    """Carry out a plan through the door; each write lands in `actions`."""
    return _calsync().apply(con, ops, **kwargs)
