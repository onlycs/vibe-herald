#!/usr/bin/env python
"""Mail — recent mail over IMAP, and which threads are actually waiting on the user.

Whole bodies, as the text a person would read, plus what is attached.

This began as metadata and snippets, on the theory that a full message was one
call away. On 14 Sep 2026 that theory cost a turn five extra round trips: the
answer to "do I have class tomorrow" was one sentence in the middle of a
professor's announcement, the snippet ended before it, and the session first had
to discover that the snippet was all the ledger had. A body is a few kilobytes
of disk; a round trip is seconds of the user waiting. What keeps whole bodies
from flooding a session's window is `lib/herald/factview.py`, not truncation
here.

**Cursors.** IMAP has no history feed, but every folder has a UIDVALIDITY and
UIDs that only grow, so the position is `{folder: {uidvalidity, last_uid}}` in
`collector_state.cursor`. A pass fetches only UIDs above the last one. If a
folder's UIDVALIDITY changes, its UIDs mean nothing any more and the folder is
re-read over the recent window (`mail.initial_days`), at most
`mail.batch_per_folder` messages a pass; the facts are keyed by Message-ID, so
that re-read updates rather than duplicates.

**What moved.** New UIDs say nothing about a message read, labelled, archived
or deleted elsewhere. So each pass also lists the UIDs still present in the
recent window and fetches their FLAGS: a message no longer in a folder loses
that location, and flags and keywords are refreshed. That is one SEARCH and one
FLAGS fetch per folder, cheap next to bodies.

**Which folders.** `mail.folders`, default the inbox and Sent: Sent is what lets
a thread know the user already answered. Trash, Junk/Spam and Drafts are never
read. Selecting is always read-only (EXAMINE) and bodies are fetched with
BODY.PEEK, so collecting never marks anything read.

**Waiting on the user.** "Last message wasn't from me" is far too generous: on
a student inbox it flags every listserv digest and every no-reply notification.
So a thread waits on the user only when its last message is from a person (not
list or auto-submitted headers, not a no-reply sender), is still in the inbox,
and the user has not answered.

The raw message is cached under `ledger/raw/mail/` (mode 600) for the scout
cycle's images and attachments, and pruned after `mail.cache_days`.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))

from herald import collector, config, db, mailtext, pim  # noqa: E402

NAME = "mail"
REQUIRES = ("mail",)

# How often this is worth running:
# a quiet pass is one SEARCH and one FLAGS fetch per folder
CADENCE_MINUTES = 30

# How far back thread state is rebuilt, and how far back moves and flags are
# refreshed. An email the user has not answered in five weeks is more of an
# open loop than one from Tuesday, not less. Ninety days covers a semester.
THREAD_DAYS = 90
INITIAL_DAYS = 21
BATCH = 200
CACHE_DAYS = 45


def _since(days: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%d-%b-%Y")


def _existing(con, key: str) -> dict | None:
    row = con.execute("SELECT data FROM facts WHERE source=? AND kind='message' AND external_id=?",
                      (NAME, key)).fetchone()
    return json.loads(row["data"] or "{}") if row else None


def _flags_state(flags: list[str]) -> dict:
    lowered = {f.lower() for f in flags}
    keywords = sorted(f for f in flags if not f.startswith("\\") and not f.startswith("$"))
    return {"unread": "\\seen" not in lowered, "flagged": "\\flagged" in lowered,
            "answered": "\\answered" in lowered, "keywords": keywords}


def _derive(data: dict, folders: dict[str, pim.Folder]) -> dict:
    """Location-dependent fields, from the set of folders the message is in."""
    locs = data.get("locations") or {}
    names = list(locs)
    uses = {n: folders[n].use() if n in folders else None for n in names}
    data["in_inbox"] = any(n.upper() == "INBOX" for n in names)
    data["in_sent"] = any(u == "\\sent" for u in uses.values())
    data["in_trash"] = any(u == "\\trash" for u in uses.values())
    data["in_spam"] = any(u == "\\junk" for u in uses.values())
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


def _store(con, key: str, parsed: dict, folder: pim.Folder, uid: int, validity: str,
           flags: list[str], folders: dict) -> None:
    old = _existing(con, key) or {}
    locations = dict(old.get("locations") or {})
    locations[folder.name] = {"uid": uid, "uidvalidity": validity, **_flags_state(flags)}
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
        "from_me": parsed["from_me"] or folder.use() == "\\sent",
        "bulk": parsed["bulk"],
        "account": pim.username(),
        "locations": locations,
    }
    _derive(data, folders)
    db.put_fact(con, NAME, "message", external_id=key, ts=parsed["ts"],
                title=parsed["subject"], body=text[:mailtext.MAX_CHARS] or None, data=data)


def _relocate(con, folder: pim.Folder, validity: str, present: dict[int, list[str]],
              window_start: str, folders: dict) -> tuple[int, int]:
    """Drop this folder from messages no longer in it; refresh flags on the rest."""
    moved = refreshed = 0
    rows = con.execute(
        "SELECT id, external_id, ts, data FROM facts WHERE source=? AND kind='message'"
        " AND ts >= ?", (NAME, window_start)).fetchall()
    for r in rows:
        data = json.loads(r["data"] or "{}")
        loc = (data.get("locations") or {}).get(folder.name)
        if not loc:
            continue
        uid = int(loc.get("uid") or 0)
        if str(loc.get("uidvalidity")) == validity and uid in present:
            new = _flags_state(present[uid])
            if any(loc.get(k) != v for k, v in new.items()):
                loc.update(new)
                refreshed += 1
            else:
                continue
        else:
            data["locations"].pop(folder.name, None)
            moved += 1
        _derive(data, folders)
        con.execute("UPDATE facts SET data=? WHERE id=?",
                    (json.dumps(data, default=str, sort_keys=True), r["id"]))
    return moved, refreshed


def _threads(con) -> tuple[int, int]:
    """Rebuild thread state from the LEDGER, not from what this pass fetched.

    Thread state is derived, so it is rebuilt rather than upserted: a thread
    that drops out of the window must stop claiming it is waiting on a reply.
    An incremental pass may have touched four messages; rebuilding from those
    four would delete every other thread the user has.
    """
    threads: dict[str, list[dict]] = {}
    for r in con.execute("""
        SELECT ts, title, data FROM facts
        WHERE source = ? AND kind = 'message'
          AND ts >= date('now', '-' || ? || ' days')
    """, (NAME, THREAD_DAYS)):
        d = json.loads(r["data"] or "{}")
        if d.get("in_trash") or d.get("in_spam"):
            continue
        threads.setdefault(d.get("thread_id") or "?", []).append({
            "ts": r["ts"] or "", "from": d.get("from"), "from_me": bool(d.get("from_me")),
            "bulk": bool(d.get("bulk")), "in_inbox": bool(d.get("in_inbox")),
            "subject": r["title"],
        })
    rows, awaiting = [], 0
    for tid, msgs in threads.items():
        msgs.sort(key=lambda m: _utc(m["ts"]))
        last = msgs[-1]
        # Waiting on the user means: a person wrote to them, it is still in
        # their inbox, and the user has not answered.
        needs_reply = (not last["from_me"]) and last["in_inbox"] and not last["bulk"]
        awaiting += int(needs_reply)
        rows.append(dict(external_id=tid, ts=last["ts"] or None, title=last["subject"], data={
            "messages": len(msgs), "last_from": last["from"], "last_from_me": last["from_me"],
            "bulk": last["bulk"], "in_inbox": last["in_inbox"], "awaiting_reply": needs_reply,
            "user_has_replied": any(m["from_me"] for m in msgs),
        }))
    db.replace_facts(con, NAME, "thread", rows)
    return len(threads), awaiting


def _utc(ts: str) -> str:
    try:
        return dt.datetime.fromisoformat(ts).astimezone(dt.timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ts or ""


def collect(con, *, reconcile: bool = False, factory=None) -> dict:
    previous = json.loads(collector.cursor(con, NAME) or "{}")
    account = pim.username()
    state = previous.get("folders", {}) if previous.get("account") == account else {}
    initial_days = int(config.get("mail.initial_days") or INITIAL_DAYS)
    batch = int(config.get("mail.batch_per_folder") or BATCH)
    window_start = (dt.datetime.now(config.tz()) - dt.timedelta(days=THREAD_DAYS)).isoformat()

    counts = {"mode": "reconcile" if reconcile else "incremental" if state else "full",
              "fetched": 0, "moved": 0, "flags refreshed": 0, "pending": 0, "reread": 0}
    cursor: dict[str, dict] = {}
    with pim.imap(factory) as client:
        listed = pim.folders(client)
        by_name = {f.name: f for f in listed}
        wanted = pim.reading(listed)
        for folder in wanted:
            validity = pim.select(client, folder)
            old = state.get(folder.name) or {}
            same = str(old.get("uidvalidity")) == validity and not reconcile
            last = int(old.get("last_uid") or 0) if same else 0
            if old and not same and not reconcile:
                counts["reread"] += 1
            if last:
                uids = [u for u in pim.search_uids(client, "UID", f"{last + 1}:*") if u > last]
            else:
                uids = pim.search_uids(client, "SINCE", _since(initial_days))
            if len(uids) > batch:
                counts["pending"] += len(uids) - batch
                uids = uids[:batch]
            got = pim.fetch(client, uids)
            for uid in uids:
                item = got.get(uid)
                if not item or not item.get("raw"):
                    # Expunged between SEARCH and FETCH: nothing to read, and
                    # nothing will ever arrive under this UID.
                    last = max(last, uid)
                    continue
                parsed = pim.parse(item["raw"], internaldate=item.get("internaldate"))
                key = pim.message_key(parsed["message_id"], f"{account}:{folder.name}:{validity}:{uid}")
                _store(con, key, parsed, folder, uid, validity, item.get("flags") or [], by_name)
                pim.cache_put(key, item["raw"])
                counts["fetched"] += 1
                last = max(last, uid)

            # What moved, and what was read or labelled elsewhere.
            present_uids = pim.search_uids(client, "SINCE", _since(THREAD_DAYS))
            flags = pim.fetch(client, present_uids, items="(UID FLAGS)", chunk=500) \
                if present_uids else {}
            present = {u: (flags.get(u) or {}).get("flags") or [] for u in present_uids}
            moved, refreshed = _relocate(con, folder, validity, present, window_start, by_name)
            counts["moved"] += moved
            counts["flags refreshed"] += refreshed
            cursor[folder.name] = {"uidvalidity": validity, "last_uid": last}

    db.replace_facts(con, NAME, "label", [
        dict(external_id=f.name, title=f.name,
             data={"type": "folder", "special_use": f.use(), "read": f in wanted})
        for f in listed])
    counts["threads"], counts["awaiting reply"] = _threads(con)
    pim.cache_prune(int(config.get("mail.cache_days") or CACHE_DAYS))
    counts["_cursor"] = json.dumps({"account": account, "folders": cursor}, sort_keys=True)
    counts["_sync"] = {"complete": True, "pending": counts["pending"],
                       "coverage": {"mode": counts["mode"], "folders": sorted(cursor)}}
    return counts


if __name__ == "__main__":
    collector.main(NAME, lambda con: collect(con, reconcile="--reconcile" in sys.argv))
