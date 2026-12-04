#!/usr/bin/env python
"""Deep-pull mail over IMAP, for one-off analysis.

The mail collector keeps a recent window of a few folders. Some jobs need more:
building a voice profile out of how the user actually writes (their Sent
folder, years of it), or sweeping old mail for things the user still owes
someone.

This is that escape hatch. It writes JSONL to ledger/raw/ and touches nothing
else: folders are examined read-only and bodies fetched with BODY.PEEK, so
nothing is marked read. Safe to re-run and cheap to throw away.

    tools/pull-mail.py --folder '\\Sent' --out voice/sent.jsonl
    tools/pull-mail.py --folder INBOX --since 2025-09-01 --out sweep/received.jsonl
    tools/pull-mail.py --folder INBOX --search 'FROM "registrar"' --out sweep/reg.jsonl
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import shlex
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))

from herald import config, pim  # noqa: E402

BATCH = 25
BODY_CAP = 20_000

_QUOTED = re.compile(
    r"^\s*(>|On .{5,80} wrote:|-{2,} ?Forwarded message|_{5,}|From: )", re.M)


def _own_words(text: str) -> str:
    """Drop quoted history so a voice profile sees what the user wrote, not replies."""
    cut = _QUOTED.search(text)
    if cut and cut.start() > 40:
        text = text[:cut.start()]
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", default="INBOX",
                    help="a folder name, or a special use such as \\Sent or \\Archive")
    ap.add_argument("--since", help="YYYY-MM-DD; default: everything")
    ap.add_argument("--search", help="extra IMAP SEARCH criteria, e.g. 'FROM \"x\"'")
    ap.add_argument("--out", required=True, help="path under ledger/raw/")
    ap.add_argument("--limit", type=int, default=5000, help="newest N messages")
    ap.add_argument("--min-chars", type=int, default=0,
                    help="skip messages whose own-words body is shorter")
    args = ap.parse_args()

    criteria = []
    if args.since:
        criteria += ["SINCE", dt.date.fromisoformat(args.since).strftime("%d-%b-%Y")]
    if args.search:
        criteria += shlex.split(args.search, posix=False)
    if not criteria:
        criteria = ["ALL"]

    out = config.RAW / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with pim.imap() as client:
        listed = pim.folders(client)
        folder = (pim.special(listed, args.folder.lower()) if args.folder.startswith("\\")
                  else pim.by_name(listed, args.folder))
        if folder is None:
            print(f"no folder {args.folder!r}", file=sys.stderr)
            return 1
        pim.select(client, folder)
        uids = pim.search_uids(client, *criteria)[-args.limit:]
        print(f"{len(uids)} messages in {folder.name} match")
        with out.open("w", encoding="utf-8") as fh:
            for i in range(0, len(uids), BATCH):
                got = pim.fetch(client, uids[i:i + BATCH])
                for uid in sorted(got):
                    raw = got[uid].get("raw")
                    if not raw:
                        continue
                    m = pim.parse(raw, internaldate=got[uid].get("internaldate"))
                    text = _own_words(m["text"])[:BODY_CAP]
                    if len(text) < args.min_chars:
                        continue
                    fh.write(json.dumps({
                        "uid": uid, "folder": folder.name, "message_id": m["message_id"],
                        "thread_id": m["thread_id"], "date": m["ts"], "from": m["from"],
                        "to": m["to"], "cc": m["cc"], "subject": m["subject"], "text": text,
                    }, ensure_ascii=False) + "\n")
                    written += 1
                print(f"  {min(i + BATCH, len(uids))}/{len(uids)}", end="\r", flush=True)

    size = out.stat().st_size / 1e6
    print(f"\nwrote {written} messages to {out} ({size:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
