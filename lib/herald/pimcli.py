"""`herald mail`, `herald task`, `herald calendar` and `herald contact`: the door, as commands.

Sessions reach the user's mailbox, task lists and address book through these,
the way they reach calendars through `herald amber`. Every write goes through
`pimwrite`, so it is logged to the `actions` table and reported in the next
digest; the reads (`mail list`, `mail show`, `mail folders`, `task lists`) only
read, and never mark anything seen. Sending is not here: it is red, and is
`herald act mail-send`.

Kept out of bin/herald so the command file stays about dispatch.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import sys


def _out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str))


def _actor(args) -> str:
    return args.actor or os.environ.get("HERALD_ACTOR") or "session"


def _body(args) -> str:
    if getattr(args, "body_file", None):
        return pathlib.Path(args.body_file).expanduser().read_text()
    return args.body or ""


def _live(args) -> bool:
    """Whether the command names a live message (`--uid`, or `--folder`)
    rather than a collected fact."""
    return getattr(args, "uid", None) is not None or bool(getattr(args, "src_folder", None))


def _resolve(con, args, message: str | None) -> tuple[str | None, dict | None]:
    """(fact id, live read or None) for a command's message reference.

    A live reference (an id `mail list` printed plus --folder, or --uid with
    --folder) is read over IMAP read-only and upserted as a fact (see
    pim.store_live), so pimwrite finds it as it finds collected mail."""
    from herald import pim  # noqa: PLC0415
    if _live(args):
        if getattr(args, "uid", None) is not None and not args.src_folder:
            raise ValueError("--uid needs --folder (the folder the UID belongs to)")
        if getattr(args, "uid", None) is None and not message:
            raise ValueError("name the message: an id from `mail list`, or --uid")
        item = pim.live(folder=args.src_folder, uid=args.uid, key=message, acct=args.account,
                        days=args.days or None)
        return item["key"], item
    if not message:
        raise ValueError("name the message (a mail fact's id), or use --folder/--uid for one the "
                         "collector did not read")
    row = _fact(con, message)
    if row is None:
        raise LookupError(f"no mail fact {message!r}. A message in a folder the collector does not "
                          f"read (Trash, Junk, Archive...) needs --folder: `herald mail show {message} "
                          f"--folder Trash`, or `--uid N --folder Trash`")
    return row["external_id"], None


def _fact(con, ref: str):
    """A mail fact by external_id, or by `mail:<id>` as candidates name them."""
    ref = ref.split(":", 1)[1] if ref.startswith("mail:") else ref
    if ref.isdigit():
        row = con.execute("SELECT * FROM facts WHERE id=? AND source='mail'", (int(ref),)).fetchone()
        if row:
            return row
    return con.execute("SELECT * FROM facts WHERE source='mail' AND kind='message'"
                       " AND external_id=?", (ref,)).fetchone()


# --------------------------------------------------------------------------
# mail
# --------------------------------------------------------------------------

def cmd_mail(args) -> int:
    from herald import db, pim, pimwrite  # noqa: PLC0415
    op = args.op
    try:
        if op == "accounts":
            _out([{"id": a.id, "provider": a.provider, "address": a.address,
                   "username": a.username, "default": a.default, "configured": a.configured,
                   "from": pim.send_from(a)[0], "from_note": pim.send_from(a)[1] or None}
                  for a in pim.accounts()])
            for problem in pim.account_problems():
                print(f"mail.accounts: {problem}", file=sys.stderr)
            return 0
        if op == "folders":
            with pim.imap(acct=args.account) as client:
                _out([{"name": f.name, "special_use": f.use()} for f in pim.folders(client)])
            return 0
        if op == "list":
            since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)
            for m in pim.recent(since, folder=args.folder, limit=args.limit, acct=args.account):
                _out({"uid": m["uid"], "folder": args.folder, "date": m["ts"], "from": m["from"],
                      "subject": m["subject"],
                      "message_id": m["message_id"], "account": m["account"],
                      "id": m["id"], "attachments":
                      [a.get("filename") for a in m["attachments"]]})
            return 0
        with db.session() as con:
            if op == "show":
                return _show(con, args)
            if op == "draft":
                body = _body(args)
                if not body:
                    print("draft needs --body or --body-file", file=sys.stderr)
                    return 1
                _out(pimwrite.mail_draft(
                    con, actor=_actor(args), to=args.to, subject=args.subject, body=body,
                    cc=args.cc, in_reply_to=args.in_reply_to, references=args.references,
                    attachments=args.attach or None, draft_id=args.replace,
                    account=args.account, quote=not args.no_quote))
                return 0
            if op == "folder":
                _out(pimwrite.mail_folder_create(con, actor=_actor(args), name=args.name,
                                                 account=args.account))
                return 0
            message, rest = _positionals(args)
            mid, item = _resolve(con, args, message)
            if item is not None:
                pim.store_live(con, item)
            if op == "label":
                _out(pimwrite.mail_label(con, actor=_actor(args), message=mid,
                                         label=rest, remove=args.remove))
            elif op == "move":
                _out(pimwrite.mail_move(con, actor=_actor(args), message=mid,
                                        folder=rest, create=args.create))
            elif op == "trash":
                _out(pimwrite.mail_trash(con, actor=_actor(args), message=mid))
            elif op == "read":
                _out(pimwrite.mail_mark_read(con, actor=_actor(args), message=mid,
                                             read=not args.unread))
            else:
                print(f"unknown mail command {op}", file=sys.stderr)
                return 1
    except (ValueError, LookupError, PermissionError, RuntimeError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


def _positionals(args) -> tuple[str | None, str | None]:
    """(message, destination or label). `move` and `label` take [message] and
    a trailing argument; with --uid the message is left out."""
    refs = list(getattr(args, "refs", None) or [])
    if args.op in ("move", "label"):
        what = "folder" if args.op == "move" else "label"
        if args.uid is not None:
            if len(refs) != 1:
                raise ValueError(f"with --uid give only the {what}")
            return None, refs[0]
        if len(refs) != 2:
            raise ValueError(f"give the message and the {what}")
        return refs[0], refs[1]
    return getattr(args, "message", None), None


def _save(msg, directory: str) -> list[str]:
    dest = pathlib.Path(directory).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    saved = []
    for part in msg.walk():
        name = part.get_filename()
        if not name:
            continue
        target = dest / pathlib.Path(name).name
        target.write_bytes(part.get_payload(decode=True) or b"")
        saved.append(str(target))
    return saved


def _show_live(con, args) -> int:
    """One message from any folder, read without marking it read; printed as
    a fact would be, and (unless --no-store) kept as one so later commands work."""
    from email import policy as email_policy  # noqa: PLC0415
    from email.parser import BytesParser  # noqa: PLC0415

    from herald import pim  # noqa: PLC0415
    key, item = _resolve(con, args, args.message)
    parsed, f = item["parsed"], item["folder"]
    state = pim.flags_state(item["flags"], (item.get("gm") or {}).get("gm_labels"))
    msg = BytesParser(policy=email_policy.default).parsebytes(item["raw"])
    out = {"id": key, "date": parsed["ts"], "subject": parsed["subject"],
           **{k: parsed.get(k) for k in ("from", "to", "cc", "reply_to", "message_id", "references")},
           "folder": f.name, "labels": sorted(set(state["keywords"]) | {f.name}),
           "unread": state["unread"], "text": parsed["text"],
           "attachments": [p.get_filename() for p in msg.walk() if p.get_filename()],
           "uid": item["uid"], "account": item["account"].id, "live": True}
    if args.save_attachments:
        out["saved"] = _save(msg, args.save_attachments)
    if not args.no_store:
        pim.store_live(con, item)
        out["stored"] = True
    _out(out)
    return 0


def _show(con, args) -> int:
    """One message whole, from the collector's copy; attachments saved on request."""
    from email import policy as email_policy  # noqa: PLC0415
    from email.parser import BytesParser  # noqa: PLC0415

    from herald import pim  # noqa: PLC0415
    if _live(args):
        return _show_live(con, args)
    if not args.message:
        print("name the message, or use --uid N --folder F", file=sys.stderr)
        return 1
    row = _fact(con, args.message)
    if row is None:
        print(f"no mail fact {args.message!r}. A message in a folder the collector does not read "
              f"(Trash, Junk, Archive...) needs --folder: `herald mail show {args.message} --folder "
              f"Trash`, or `--uid N --folder Trash`", file=sys.stderr)
        return 1
    data = json.loads(row["data"] or "{}")
    out = {"id": row["external_id"], "date": row["ts"], "subject": row["title"],
           **{k: data.get(k) for k in ("from", "to", "cc", "reply_to", "message_id",
                                       "references", "folder", "labels", "unread")},
           "text": row["body"]}
    path = pim.cache_path(row["external_id"])
    if path.exists():
        msg = BytesParser(policy=email_policy.default).parsebytes(path.read_bytes())
        out["attachments"] = [p.get_filename() for p in msg.walk() if p.get_filename()]
        if args.save_attachments:
            out["saved"] = _save(msg, args.save_attachments)
    else:
        out["attachments"] = [a.get("filename") for a in data.get("attachments") or []]
        out["note"] = "the raw message is not cached; attachments cannot be saved"
    _out(out)
    return 0


# --------------------------------------------------------------------------
# task
# --------------------------------------------------------------------------

def cmd_task(args) -> int:
    from herald import db, pimwrite  # noqa: PLC0415
    try:
        if args.op == "lists":
            _out([{"name": c.name, "id": c.url} for c in pimwrite.tasklists()])
            return 0
        with db.session() as con:
            if args.op == "add":
                list_name = args.list or pimwrite.default_tasklist()
                if not list_name:
                    print("no task list exists; make one with `herald task list-create`",
                          file=sys.stderr)
                    return 1
                _out(pimwrite.task_create(con, actor=_actor(args), list_name=list_name,
                                          title=args.title, notes=args.notes, due=args.due))
            elif args.op in ("done", "reopen"):
                fn = pimwrite.task_complete if args.op == "done" else pimwrite.task_reopen
                list_name, task_id = args.list, args.task
                if "::" in task_id:
                    # A task fact's external_id: "<list url>::<task id>".
                    row = con.execute("SELECT data FROM facts WHERE source='tasks' AND"
                                      " kind='task' AND external_id=?", (task_id,)).fetchone()
                    if row and not list_name:
                        list_name = json.loads(row["data"] or "{}").get("list")
                    task_id = task_id.rsplit("::", 1)[1]
                if not list_name:
                    print("give --list, or the task fact's external_id", file=sys.stderr)
                    return 1
                _out(fn(con, actor=_actor(args), list_name=list_name, task_id=task_id,
                        user_statement=args.said))
            elif args.op == "list-create":
                _out(pimwrite.tasklist_create(con, actor=_actor(args), title=args.title,
                                              user_request=args.said))
    except (ValueError, LookupError, PermissionError, RuntimeError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_calendar(args) -> int:
    from herald import db, pimwrite  # noqa: PLC0415
    try:
        if args.op == "list":
            _out([{"name": c.name, "id": c.url, "components": list(c.components)}
                  for c in pimwrite.calendars(("VEVENT", "VTODO"))])
            return 0
        with db.session() as con:
            _out(pimwrite.calendar_create(con, actor=_actor(args), name=args.name,
                                          user_request=args.said))
    except (ValueError, LookupError, PermissionError, RuntimeError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


# --------------------------------------------------------------------------
# contact
# --------------------------------------------------------------------------

def cmd_contact(args) -> int:
    from herald import db, pimwrite  # noqa: PLC0415
    try:
        with db.session() as con:
            row = con.execute("SELECT title, data FROM facts WHERE source='contacts'"
                              " AND kind='person' AND external_id=?", (args.card,)).fetchone()
            etag = json.loads(row["data"] or "{}").get("etag") if row else None
            _out(pimwrite.contact_set_address(con, actor=_actor(args), card=args.card,
                                              etag=etag, formatted=args.address,
                                              display=row["title"] if row else ""))
    except (ValueError, LookupError, PermissionError, RuntimeError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


def register(sub) -> None:
    """Add `mail`, `task`, `calendar` and `contact` to bin/herald's subcommands."""
    who = argparse.ArgumentParser(add_help=False)
    who.add_argument("--actor", default=None,
                     help="who is acting, for the audit row (default: $HERALD_ACTOR, else session)")

    m = sub.add_parser("mail", help="read the mailbox live; draft, label, file (logged)")
    ms = m.add_subparsers(dest="op", required=True)
    acc = argparse.ArgumentParser(add_help=False)
    acc.add_argument("--account", default=None,
                     help="mail account id (`herald mail accounts`); default: the default account")
    ms.add_parser("accounts", help="read: the mail accounts, and the From each sends as")
    ms.add_parser("folders", parents=[acc], help="read: every folder and its special use")
    ls = ms.add_parser("list", parents=[acc], help="read: recent messages in one folder, live over IMAP")
    ls.add_argument("--folder", default="INBOX")
    ls.add_argument("--days", type=int, default=3)
    ls.add_argument("--limit", type=int, default=20)
    live = argparse.ArgumentParser(add_help=False)
    live.add_argument("--folder", dest="src_folder", metavar="FOLDER",
                      help="read the message live from this folder (any: Trash, Junk, Archive, "
                           "a name or \\Trash); then the message is the id `mail list` printed")
    live.add_argument("--uid", type=int, help="the message's UID in --folder, instead of an id")
    live.add_argument("--account", default=None, help="mail account id (default: the default account)")
    live.add_argument("--days", type=int, default=365,
                      help="how far back to look for an id in --folder (0: the whole folder)")
    sh = ms.add_parser("show", parents=[live],
                       help="read: one message whole: a collected fact, or live from any folder "
                            "(--folder/--uid), never marked read")
    sh.add_argument("message", nargs="?", help="a mail fact's external_id (or mail:<fact id>), or "
                                               "with --folder the id `mail list` printed")
    sh.add_argument("--save-attachments", metavar="DIR")
    sh.add_argument("--no-store", action="store_true",
                    help="with --folder/--uid: do not keep it as a mail fact")
    d = ms.add_parser("draft", parents=[who, acc],
                      help="green: save a draft in Drafts (a reply: in the account its thread came from)")
    d.add_argument("--to", required=True)
    d.add_argument("--subject", required=True)
    d.add_argument("--body")
    d.add_argument("--body-file")
    d.add_argument("--cc")
    d.add_argument("--in-reply-to", help="Message-ID being replied to; the draft quotes it "
                                         "('On <date>, <name> wrote:' and '> ' lines)")
    d.add_argument("--references")
    d.add_argument("--no-quote", action="store_true",
                   help="with --in-reply-to: do not quote the original under the reply")
    d.add_argument("--attach", action="append", help="a local file; repeat for more")
    d.add_argument("--replace", metavar="DRAFT_ID",
                   help="the Message-ID of an earlier draft this one replaces")
    lb = ms.add_parser("label", parents=[who, live], help="amber: add a label (IMAP keyword)")
    lb.add_argument("refs", nargs="+", metavar="[MESSAGE] LABEL",
                    help="the message (omit with --uid), then the label")
    lb.add_argument("--remove", action="store_true")
    mv = ms.add_parser("move", parents=[who, live],
                       help="amber: file into a folder (from any folder with --folder/--uid)")
    mv.add_argument("refs", nargs="+", metavar="[MESSAGE] DESTINATION",
                    help="the message (omit with --uid), then a folder name or \\Archive / \\Trash")
    mv.add_argument("--create", action="store_true", help="create the folder if missing")
    tr = ms.add_parser("trash", parents=[who, live], help="amber: move to Trash")
    tr.add_argument("message", nargs="?")
    rd = ms.add_parser("read", parents=[who, live], help="amber: mark read (or --unread)")
    rd.add_argument("message", nargs="?")
    rd.add_argument("--unread", action="store_true")
    fo = ms.add_parser("folder", parents=[who, acc], help="amber: create a folder")
    fo.add_argument("name")
    m.set_defaults(fn=cmd_mail)

    t = sub.add_parser("task", help="task lists (VTODO): add, complete, reopen (logged)")
    ts = t.add_subparsers(dest="op", required=True)
    ts.add_parser("lists", help="read: every task list")
    a = ts.add_parser("add", parents=[who], help="amber: add a task")
    a.add_argument("--title", required=True)
    a.add_argument("--list")
    a.add_argument("--due", help="YYYY-MM-DD")
    a.add_argument("--notes")
    for op, text in (("done", "complete a task the user said is done"),
                     ("reopen", "reopen a task on the user's request")):
        p = ts.add_parser(op, parents=[who], help=f"amber: {text}")
        p.add_argument("task", help="a task fact's external_id, or its id with --list")
        p.add_argument("--list")
        p.add_argument("--said", required=True,
                       help="the user's own words asking for it; never inferred")
    lc = ts.add_parser("list-create", parents=[who], help="green: a new list, only when asked")
    lc.add_argument("--title", required=True)
    lc.add_argument("--said", required=True, help="the user's own words asking for it")
    t.set_defaults(fn=cmd_task)

    k = sub.add_parser("calendar", help="calendars: list, or create one when asked "
                                        "(events themselves are `herald amber`)")
    ks = k.add_subparsers(dest="op", required=True)
    ks.add_parser("list", help="read: every calendar and task list")
    kc = ks.add_parser("create", parents=[who], help="green: a new event calendar, only when asked")
    kc.add_argument("name")
    kc.add_argument("--said", required=True, help="the user's own words asking for it")
    k.set_defaults(fn=cmd_calendar)

    c = sub.add_parser("contact", help="contacts: add a home address (logged)")
    cs = c.add_subparsers(dest="op", required=True)
    ad = cs.add_parser("address", parents=[who], help="amber: set one contact's home address")
    ad.add_argument("card", help="a contacts fact's external_id (the vCard URL)")
    ad.add_argument("--address", required=True)
    c.set_defaults(fn=cmd_contact)
