#!/usr/bin/env python
"""Calendars — every CalDAV calendar the user has, as `calendar` facts.

Writes facts with source `calendar`: kind `calendar` for each collection and
kind `event` for each event in a window around today. (The file is not called
calendar.py because a script directory named like a standard module shadows it:
`http.cookiejar` and `email` both import `calendar`.)

**Change detection** is per calendar, cheapest first (see `dav.changes`): the
collection's ctag says nothing changed, or RFC 6578 `sync-collection` with the
stored sync token lists exactly what did, or a depth-1 etag listing compared
with the stored etags. Purelymail documents "only the basic CalDAV RFC 4791",
so the sync token may be refused; the fallbacks are not an error. The cursor
is `{calendar url: {ctag, sync_token, etags}}`.

**Recurrence is expanded** into one fact per instance, because a weekly lecture
is fifteen things a query can reason about and one rule it cannot. Expansion
depends on the date as well as the data, so once a day every calendar is read
in full and re-expanded, which is also what lets a far-future instance drift
into the window.

**Roles.** What a calendar is evidence of is declared in `calendars.roles`, not
inferred. The user owns a calendar their own scraper fills with 344 public
events, and a reader that trusted ownership would conclude the user is
personally involved in every one of them. Unlisted calendars are treated as
`feed`, except the primary one; `calendars.ignore` outranks everything.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))

from herald import collector, config, dav, db, ical, pim  # noqa: E402

NAME = "calendars"
SOURCE = pim.CALENDAR
REQUIRES = ("calendar",)

# How often this is worth running:
# a quiet pass is one PROPFIND: every ctag unchanged
CADENCE_MINUTES = 30
PAST_DAYS = 30
# Far enough ahead that nothing real gets truncated: a May commencement must
# exist in January, not arrive as "new" when it drifts inside a short window.
FUTURE_DAYS = 500


def _role(name: str, url: str, primary: bool) -> str:
    roles = config.get("calendars.roles", {}) or {}
    # `calendars.ignore` outranks `roles`. Stamping the role at the source is
    # the only place every reader already looks.
    ignored = set(config.get("calendars.ignore", []) or [])
    if name in ignored or url in ignored:
        return "ignored"
    if name in roles:
        return roles[name]
    if url in roles:
        return roles[url]
    if primary:
        return "mine"
    return "feed"


def _primary(collections: list[dav.Collection]) -> str | None:
    named = config.get("calendars.primary")
    events = [c for c in collections if "VEVENT" in c.components]
    if named:
        for c in events:
            if c.name == named:
                return c.url
    return sorted(events, key=lambda c: c.url)[0].url if events else None


def _iso(block: dict) -> tuple[str | None, bool]:
    if not block:
        return None, False
    if "dateTime" in block:
        # Readers take the clock and date straight out of this string, so it
        # is stored in the user's timezone whatever the server used.
        moment = dt.datetime.fromisoformat(block["dateTime"])
        return moment.astimezone(config.tz()).isoformat(), False
    return block.get("date"), True


def _forget(con, cal_url: str, hrefs) -> int:
    n = 0
    for href in hrefs:
        name = dav.path_key(href).rstrip("/").rsplit("/", 1)[-1]
        base = f"{cal_url}::{name}"
        n += con.execute(
            "DELETE FROM facts WHERE source=? AND kind='event' AND"
            " (external_id = ? OR external_id LIKE ? ESCAPE '\\')",
            (SOURCE, base, base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
             + "#%")).rowcount
    return n


def collect(con, *, reconcile: bool = False, client: dav.Client | None = None) -> dict:
    client = client or dav.Client()
    now = dt.datetime.now(config.tz())
    lo, hi = now - dt.timedelta(days=PAST_DAYS), now + dt.timedelta(days=FUTURE_DAYS)
    me = pim.my_addresses()

    previous = json.loads(collector.cursor(con, NAME) or "{}")
    if previous.get("account") != pim.username():
        previous = {}
    today = now.date().isoformat()
    force = reconcile or previous.get("expanded_on") != today
    state = previous.get("calendars", {})

    collections = [c for c in client.collections("caldav") if "VEVENT" in c.components]
    primary = _primary(collections)
    counts = {"mode": "reconcile" if reconcile else "daily" if force else "incremental",
              "calendars": len(collections), "events": 0, "removed": 0, "unchanged": 0}

    # Network reads first, before the ledger's writer lock.
    fetched: dict[str, tuple] = {}
    for coll in collections:
        changed, removed, new_state, mode = dav.changes(client, coll, state.get(coll.url),
                                                        force=force)
        if mode == "unchanged":
            counts["unchanged"] += 1
        data = client.multiget(coll.url, sorted(changed)) if changed else {}
        fetched[coll.url] = (coll, changed, removed, new_state, mode, data)

    calendar_rows, unclassified = [], []
    for coll, changed, removed, new_state, mode, data in fetched.values():
        is_primary = coll.url == primary
        role = _role(coll.name, coll.url, is_primary)
        declared = coll.name in (config.get("calendars.roles") or {}) or \
            coll.url in (config.get("calendars.roles") or {})
        if not declared and not is_primary:
            unclassified.append(coll.name)
        calendar_rows.append(dict(external_id=coll.url, title=coll.name, data={
            "role": role, "role_declared": declared, "primary": is_primary,
            "color": coll.color, "components": list(coll.components),
            "writable": coll.writable, "timezone": config.tz().key}))
        if mode == "full":
            # Every href was re-read: anything not among them is gone.
            con.execute("DELETE FROM facts WHERE source=? AND kind='event'"
                        " AND json_extract(data,'$.calendar_id')=?", (SOURCE, coll.url))
        counts["removed"] += _forget(con, coll.url, removed)
        for href in changed:
            if mode != "full":
                _forget(con, coll.url, [href])
            if href not in data:
                continue
            etag, text = data[href]
            try:
                cal = ical.parse(text)
            except ValueError as exc:
                print(f"  unreadable event {dav.path_key(href)}: {exc}", file=sys.stderr)
                continue
            name = dav.path_key(href).rstrip("/").rsplit("/", 1)[-1]
            for comp, rid in ical.instances(cal, lo, hi):
                ev = ical.event_dict(comp, me=me)
                if ev["status"] == "cancelled":
                    continue
                start, all_day = _iso(ev["start"])
                end, _ = _iso(ev["end"])
                event_id = f"{name}#{rid}" if rid else name
                db.put_fact(con, SOURCE, "event", external_id=f"{coll.url}::{event_id}",
                            ts=start, title=ev["summary"] or "(no title)",
                            body=ev["description"] or None, data={
                                "calendar_id": coll.url,
                                "calendar": coll.name,
                                # Denormalised so no query can forget to join for it.
                                "role": role,
                                "end": end,
                                "all_day": all_day,
                                "location": ev["location"] or None,
                                "attendees": [a["email"] for a in ev["attendees"]][:25],
                                "organizer": (ev.get("organizer") or {}).get("email"),
                                "status": ev["status"],
                                "recurring_event_id": name if rid else None,
                                "url": (ev.get("source") or {}).get("url"),
                                "uid": str(comp.get("UID") or ""),
                                "etag": etag,
                            })
                counts["events"] += 1
        state[coll.url] = new_state

    # A calendar that is gone takes its events with it.
    live = {c.url for c in collections}
    for url in list(state):
        if url not in live:
            state.pop(url)
    gone = con.execute(
        "SELECT DISTINCT json_extract(data,'$.calendar_id') FROM facts WHERE source=? AND kind='event'",
        (SOURCE,)).fetchall()
    for (url,) in gone:
        if url and url not in live:
            counts["removed"] += con.execute(
                "DELETE FROM facts WHERE source=? AND kind='event' AND json_extract(data,'$.calendar_id')=?",
                (SOURCE, url)).rowcount
    db.replace_facts(con, SOURCE, "calendar", calendar_rows)
    if unclassified:
        # A new calendar is being treated as a feed, which is the safe default
        # but may be wrong. Say so rather than silently deciding.
        counts["unclassified"] = len(unclassified)
        print(f"  calendars not in calendars.roles, defaulting to 'feed': "
              f"{', '.join(unclassified)}", file=sys.stderr)
    counts["_cursor"] = json.dumps({"account": pim.username(), "expanded_on": today,
                                    "calendars": state}, sort_keys=True)
    counts["_sync"] = {"complete": True, "coverage": {
        "mode": counts["mode"], "start": lo.isoformat(), "end": hi.isoformat(),
        "calendars": len(collections)}}
    return counts


if __name__ == "__main__":
    collector.main(NAME, lambda con: collect(con, reconcile="--reconcile" in sys.argv))
