#!/usr/bin/env python
"""Contacts — names Herald can attach to addresses, from CardDAV.

The point is not the address book itself, which most people barely maintain. It
is that a bare address in an inbox summary is noise, and the name behind it is
a person. Joined against mail facts, this is what lets the agent talk about who
wrote rather than what address did.

Facts: source `contacts`, kind `person`, external id the vCard's URL (which is
what `pimwrite.contact_set_address` takes), with its etag so a write can refuse
a card edited since. An address book whose ctag has not moved is not re-read.
"""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))

from herald import collector, dav, db, ical, pim  # noqa: E402

NAME = "contacts"
REQUIRES = ("contacts",)

# How often this is worth running:
# an address book the user barely maintains
CADENCE_MINUTES = 1440


def collect(con, *, client: dav.Client | None = None) -> dict:
    client = client or dav.Client()
    previous = json.loads(collector.cursor(con, NAME) or "{}")
    if previous.get("account") != pim.username():
        previous = {}
    state = previous.get("books", {})
    counts = {"address books": 0, "contacts": 0, "with email": 0, "removed": 0}
    books = client.collections("carddav")
    counts["address books"] = len(books)

    for book in books:
        changed, removed, new_state, mode = dav.changes(client, book, state.get(book.url))
        data = client.multiget(book.url, sorted(changed), kind="carddav") if changed else {}
        if mode == "full":
            keep = set(changed)
            for r in con.execute("SELECT external_id FROM facts WHERE source=? AND kind='person'"
                                 " AND json_extract(data,'$.book')=?", (NAME, book.url)).fetchall():
                if r["external_id"] not in keep:
                    removed.add(r["external_id"])
        for href in removed:
            counts["removed"] += con.execute(
                "DELETE FROM facts WHERE source=? AND kind='person' AND external_id=?",
                (NAME, href)).rowcount
        for href, (etag, text) in data.items():
            card = ical.vcard(text)
            if not card["name"] and not card["emails"]:
                continue
            db.put_fact(con, NAME, "person", external_id=href,
                        title=card["name"] or card["emails"][0], body=card["note"],
                        data={"emails": card["emails"], "phones": card["phones"],
                              "organization": card["organization"], "title": card["title"],
                              "addresses": card["addresses"], "uid": card["uid"],
                              "etag": etag, "book": book.url, "book_name": book.name})
            counts["contacts"] += 1
            counts["with email"] += int(bool(card["emails"]))
        state[book.url] = new_state

    live = {b.url for b in books}
    counts["removed"] += sum(con.execute(
        "DELETE FROM facts WHERE source=? AND kind='person' AND json_extract(data,'$.book')=?",
        (NAME, url)).rowcount for (url,) in con.execute(
            "SELECT DISTINCT json_extract(data,'$.book') FROM facts WHERE source=? AND kind='person'",
            (NAME,)).fetchall() if url not in live)
    state = {k: v for k, v in state.items() if k in live}
    counts["_cursor"] = json.dumps({"account": pim.username(), "books": state}, sort_keys=True)
    return counts


if __name__ == "__main__":
    collector.main(NAME, collect)
