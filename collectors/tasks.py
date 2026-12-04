#!/usr/bin/env python
"""Tasks — the user's own lists, as VTODOs on their CalDAV account.

Small and cheap, and it is the one place the user has already written down
things they mean to do, which makes it the natural home for commitments Herald
wants to hand back to them rather than only mention.

A task list is any calendar collection that supports VTODO. Facts: source
`tasks`, kind `list` (external id: the collection URL) and kind `task`
(external id: `<list url>::<resource name>`). Change detection is the same as
the calendars collector's (`dav.changes`).

A task that vanishes is kept and marked deleted rather than dropped: the
history is worth more than the tidiness, and it stops a reader asserting it is
still open.
"""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))

from herald import collector, dav, db, ical, pim  # noqa: E402

NAME = "tasks"
REQUIRES = ("calendar",)

# How often this is worth running:
# their own task lists; they do not change every half hour
CADENCE_MINUTES = 60


def _mark_deleted(con, external_id: str) -> int:
    row = con.execute("SELECT ts, title, body, data FROM facts WHERE source=? AND kind='task'"
                      " AND external_id=?", (NAME, external_id)).fetchone()
    if not row:
        return 0
    data = json.loads(row["data"] or "{}")
    if data.get("deleted"):
        return 0
    data.update(deleted=True, status="deleted")
    db.put_fact(con, NAME, "task", external_id=external_id, ts=row["ts"],
                title=row["title"], body=row["body"], data=data)
    return 1


def collect(con, *, client: dav.Client | None = None) -> dict:
    client = client or dav.Client()
    previous = json.loads(collector.cursor(con, NAME) or "{}")
    if previous.get("account") != pim.username():
        previous = {}
    state = previous.get("lists", {})
    me = pim.my_addresses()
    lists = [c for c in client.collections("caldav") if "VTODO" in c.components]
    counts = {"lists": len(lists), "tasks": 0, "open": 0, "deleted": 0}

    fetched = []
    for coll in lists:
        changed, removed, new_state, mode = dav.changes(client, coll, state.get(coll.url))
        data = client.multiget(coll.url, sorted(changed)) if changed else {}
        fetched.append((coll, changed, removed, new_state, mode, data))

    db.replace_facts(con, NAME, "list", [dict(external_id=c.url, title=c.name) for c in lists])
    for coll, changed, removed, new_state, mode, data in fetched:
        seen = set()
        for href in changed:
            if href not in data:
                continue
            etag, text = data[href]
            try:
                comp = ical.todo_of(ical.parse(text))
            except ValueError:
                comp = None
            if comp is None:
                continue
            name = dav.path_key(href).rstrip("/").rsplit("/", 1)[-1]
            task = {**ical.todo_dict(comp, me=me), "id": name, "etag": etag}
            pim.store_task(con, list_id=coll.url, list_name=coll.name, task=task)
            seen.add(f"{coll.url}::{name}")
            counts["tasks"] += 1
            counts["open"] += int(task["status"] == "needsAction")
        gone = {f"{coll.url}::{dav.path_key(h).rstrip('/').rsplit('/', 1)[-1]}" for h in removed}
        if mode == "full":
            # A complete listing: anything stored for this list and not in it is gone.
            gone |= {r["external_id"] for r in con.execute(
                "SELECT external_id FROM facts WHERE source=? AND kind='task'"
                " AND json_extract(data,'$.list_id')=?", (NAME, coll.url))} - seen
        for ext in gone:
            counts["deleted"] += _mark_deleted(con, ext)
        state[coll.url] = new_state

    # A whole list removed takes its tasks with it, as deleted.
    live = {c.url for c in lists}
    for r in con.execute("SELECT external_id, json_extract(data,'$.list_id') lid FROM facts"
                         " WHERE source=? AND kind='task'", (NAME,)).fetchall():
        if r["lid"] not in live:
            counts["deleted"] += _mark_deleted(con, r["external_id"])
    state = {k: v for k, v in state.items() if k in live}
    counts["_cursor"] = json.dumps({"account": pim.username(), "lists": state}, sort_keys=True)
    return counts


if __name__ == "__main__":
    collector.main(NAME, collect)
