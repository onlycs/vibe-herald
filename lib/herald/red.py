"""The only module that carries out a red action.

Red, in the constitution: anything another person sees, anything irreversible,
anything that spends money. For most of Herald's life that tier was a sentence
in a prompt. `approvals.py` was built to make it a machine-checkable gate, and
an audit on 12 Sep 2026 found it had never fired once. Nothing was wired to it.

This is the wiring. A red action happens in exactly one way:

    approval_id = red.request("mail.send", payload, actor="chat")
    # the user's phone shows exactly what will happen, with Yes and No
    state = approvals.wait(approval_id)
    if state == "approved":
        red.execute(approval_id)

or, in one call, `red.run(...)`. Three properties are the point, and each one
closes a specific way a rule-in-a-prompt fails.

**The tap text is built from the payload, never from the caller's description.**
A session talked into something by an email it read could ask to "send the lunch
plan to Mum" while the payload mails something else to someone else. So what the
user approves is rendered here, from the exact recipients, subject and body that
will go out. The caller does not get to summarise its own request.

**An approval is consumed atomically before the action runs.** `execute` moves
the row from approved to done in one conditional UPDATE and proceeds only if it
won that race. One tap, one action, however many processes try to act on it. If
the action then fails, the approval stays consumed: failing closed means asking
again, and the other direction means an old tap can be replayed.

**Approving and acting are different processes.** The chat bridge records
the owner's answer and does nothing else; this module, in the process that
asked, does the work. A compromised session can request an action. It cannot
approve one, because approving means an answer bound to this approval's card
(its code, a quote of it, or a reaction to it) from the owner's own Signal or
Matrix account, which the bridge checks by sender id.

`tools/check.py` holds every other file in the program to this: no SMTP send,
no scheduling POST, no permanent deletes anywhere but here.

**An extension can add a kind, and it gets the same door.** A service only one
person uses (a learning-management system, a self-hosted app) has red actions
of its own, and without a way in here the choice would be between naming that
service in the program and letting its extension act with no tap at all. So an
enabled extension may ship `red.py` beside its manifest, exporting
`KINDS = {"<extension>.<verb>": (render, perform)}`. The prefix is enforced and
a built-in kind cannot be replaced, so an extension can never change what
"mail.send" does. Its performer runs only inside `execute`, after the claim,
and `acting()` lets the code underneath it refuse to run anywhere else.
"""

from __future__ import annotations

import contextvars
import importlib.util
import json
import re
import sys

from . import approvals, config, db, notify, private

TAP_TIMEOUT = 600

#: The approval being carried out right now, set only for the duration of a
#: performer inside `execute`. Read it through `acting()`.
_ACTING: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "herald_red_acting", default=None)


# --------------------------------------------------------------------------
# Kinds. Each has a renderer (what the user sees) and a performer (what runs).
# --------------------------------------------------------------------------

def _mail_account(p: dict):
    from . import pim  # noqa: PLC0415
    return pim.account(p.get("account"))


def prepare_mail(p: dict, con=None) -> dict:
    """Fix the account, From and the From note into a mail.send payload
    before it is shown, so the card is exactly what is sent. The account is
    the one given, else the one the message replied to came from, else the
    default."""
    from . import db, pim  # noqa: PLC0415
    p = dict(p)
    if p.get("account"):
        acct = pim.account(p["account"])
    else:
        acct = None
        if p.get("in_reply_to"):
            if con is not None:
                acct = pim.account_of_message(con, p["in_reply_to"])
            else:
                with db.session() as c:
                    acct = pim.account_of_message(c, p["in_reply_to"])
        acct = acct or pim.default_account()
    if p.get("in_reply_to") and "quote" not in p:
        # The quote is part of what is approved: built now, shown on the card,
        # sent from the payload. `"quote": None` (--no-quote) leaves it off.
        from . import mailquote  # noqa: PLC0415
        if con is not None:
            p["quote"] = mailquote.for_reply(con, p["in_reply_to"], acct)
        else:
            with db.session() as c:
                p["quote"] = mailquote.for_reply(c, p["in_reply_to"], acct)
    sender, note = pim.send_from(acct)
    p["account"] = acct.id
    p["from"] = sender
    if note:
        p["from_note"] = note
    else:
        p.pop("from_note", None)
    return p


def _render_mail(p: dict) -> str:
    """The card. Says which account sends it and what From recipients see."""
    from . import pim  # noqa: PLC0415
    body = (p.get("body") or "").strip()
    preview = body if len(body) <= 700 else body[:700] + "\n[...]"
    acct = _mail_account(p)
    sender = p.get("from") or pim.send_from(acct)[0]
    lines = ["Send this email?", "",
             f"From: {sender}" + ("" if acct.default and len(pim.accounts()) == 1
                                  else f"  (account: {acct.id}, {acct.label()})"),
             f"To: {p.get('to', '?')}"]
    if p.get("cc"):
        lines.append(f"Cc: {p['cc']}")
    lines += [f"Subject: {p.get('subject', '')}"]
    if p.get("from_note"):
        lines += ["", p["from_note"]]
    lines += ["", preview]
    if p.get("quote"):
        from . import mailquote  # noqa: PLC0415
        lines += ["", mailquote.card_preview(p["quote"])]
    return "\n".join(lines)


#: How long to look for Gmail's own copy in Sent before giving up on knowing
#: what From it delivered.
SENT_CHECK_TRIES = 6
SENT_CHECK_WAIT = 1.5


def _delivered_from(acct, message_id: str) -> str | None:
    """The From on the copy Gmail filed in Sent: what recipients saw."""
    import time  # noqa: PLC0415
    from email import policy as email_policy  # noqa: PLC0415
    from email.parser import BytesParser  # noqa: PLC0415
    from email.utils import parseaddr  # noqa: PLC0415

    from . import pim  # noqa: PLC0415
    with pim.imap(acct=acct) as box:
        sent = pim.special(pim.folders(box), "\\sent", acct)
        if sent is None:
            return None
        for attempt in range(SENT_CHECK_TRIES):
            pim.select(box, sent)
            uids = pim.search_uids(box, "HEADER", "Message-ID", pim.quote(message_id))
            if uids:
                got = pim.fetch(box, uids[-1:], items="(UID BODY.PEEK[HEADER])")
                raw = next((v.get("raw") for v in got.values() if v.get("raw")), None)
                if raw:
                    head = BytesParser(policy=email_policy.default).parsebytes(raw)
                    return parseaddr(str(head.get("From") or ""))[1] or None
            if attempt + 1 < SENT_CHECK_TRIES:
                time.sleep(SENT_CHECK_WAIT)
    return None


def _perform_mail(p: dict) -> tuple[str, str]:
    """Send over SMTP from the payload's account, then make sure Sent has it.

    The only SMTP send in the program. The message is built by the same
    function that builds drafts, from exactly the payload the user approved;
    the envelope recipients are the To and Cc addresses in it and nothing else,
    and From is the one the card showed, which must belong to the account.
    Gmail files its own copy in Sent; other servers get one appended. A
    failure there does not undo a send that happened, so it is reported in
    the summary rather than raised.

    When a Gmail account sends as an address other than its login, the copy in
    Sent shows what Gmail actually delivered: the address (a verified "Send
    mail as" alias) or the login (Gmail rewrote it). That is remembered, so the
    next card says it, and reported now.
    """
    from email import policy as email_policy  # noqa: PLC0415
    from email.utils import getaddresses  # noqa: PLC0415

    from . import pim, pimwrite  # noqa: PLC0415
    for field in ("to", "subject", "body"):
        if not p.get(field):
            raise ValueError(f"mail.send payload is missing {field!r}")
    acct = _mail_account(p)
    msg = pimwrite.compose(to=p["to"], subject=p["subject"], body=p["body"],
                           cc=p.get("cc"), in_reply_to=p.get("in_reply_to"),
                           references=p.get("references"), account=acct,
                           from_=p.get("from"), quote=p.get("quote") or None)
    rcpts = [a for _, a in getaddresses([p["to"], p.get("cc") or ""]) if a]
    if not rcpts:
        raise ValueError("mail.send has no recipient address")
    raw = msg.as_bytes(policy=email_policy.SMTP)
    client = pim.smtp(acct=acct)
    try:
        client.sendmail(acct.username, rcpts, raw)
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001
            pass
    sender = pim.getaddr(msg["From"])
    filed = ""
    if acct.save_sent:
        try:
            with pim.imap(acct=acct) as box:
                sent = pim.special(pim.folders(box), "\\sent", acct)
                if sent is None:
                    filed = " (no Sent folder to file a copy in)"
                else:
                    status, _ = box.append(sent.wire, "(\\Seen)", None, raw)
                    if status != "OK":
                        filed = " (the copy in Sent was not saved)"
        except Exception as exc:  # noqa: BLE001 -- the send already happened
            filed = f" (the copy in Sent was not saved: {type(exc).__name__})"
    elif acct.gmail and sender.lower() != acct.username.lower():
        try:
            seen = _delivered_from(acct, msg["Message-ID"])
        except Exception:  # noqa: BLE001 -- the send already happened
            seen = None
        if seen:
            if pim.record_send_as(acct, sender, seen) == "rewritten":
                filed = (f" (Gmail delivered it as from {seen}, not {sender}: {sender} is not a "
                         f"verified Send mail as address of {acct.username}; later mail from "
                         f"this account says so on the card)")
        else:
            filed = f" (could not check which From Gmail delivered)"
    where = "" if acct.default and len(pim.accounts()) == 1 else f" from {sender}"
    return (f"sent '{p['subject'][:60]}' to {p['to']}{where}{filed}", f"mail:{msg['Message-ID']}")


def _render_drill(_p: dict) -> str:
    return ("Drill: nothing will be sent or changed.\n\n"
            "Tap Yes to confirm the red-tier approval path works end to end: "
            "this message reached you, your tap is recorded, and the waiting "
            "process acts on it exactly once.")


def _perform_drill(_p: dict) -> tuple[str, str]:
    return ("drill: approval path exercised end to end, no outward effect", "drill")


def _render_safety_allow(p: dict) -> str:
    rule = p.get("rule", "?")
    lines = [f"Lift the safety rule '{rule}' for {p.get('minutes', 10)} minutes?", ""]
    if p.get("command"):
        lines += ["The blocked command:", str(p["command"])[:600], ""]
    if p.get("why"):
        lines += ["Its reason, in its own words: " + str(p["why"])[:300]]
    return "\n".join(lines)


def _perform_safety_allow(p: dict) -> tuple[str, str]:
    """Write the allowance the guard reads. See lib/herald/safety.py."""
    import os  # noqa: PLC0415
    import time  # noqa: PLC0415
    from . import config, safety  # noqa: PLC0415
    rule = p.get("rule")
    if rule not in safety.RULES:
        raise ValueError(f"unknown safety rule {rule!r}")
    minutes = max(1, min(int(p.get("minutes", 10)), 120))
    d = safety.allow_dir(str(config.HOME))
    os.makedirs(d, mode=0o700, exist_ok=True)
    with open(os.path.join(d, f"{rule}.allow"), "w") as f:
        f.write(str(time.time() + minutes * 60))
    return (f"lifted safety rule {rule} for {minutes} min", f"safety:{rule}")


def _render_pr(p: dict) -> str:
    where = f" on {p['host']}" if p.get("host") else ""
    commits = p.get("commits") or []
    files = p.get("files") or []
    lines = ["Open this pull request?", "",
             f"Repo: {p.get('repo', '?')}",
             f"Into: {p.get('base', '?')} from {p.get('head', '?')}",
             f"Pushes {p.get('branch', '?')} at {str(p.get('sha', '?'))[:10]} "
             f"to {p.get('push_to', '?')}{where}", "",
             f"Title: {p.get('title', '')}", "",
             f"Commits ({len(commits)}):"]
    lines += [f"  {c}" for c in commits[:15]]
    if len(commits) > 15:
        lines.append(f"  and {len(commits) - 15} more")
    lines += ["", f"Files: {p.get('stat') or len(files)}"]
    lines += [f"  {f}" for f in files[:20]]
    if len(files) > 20:
        lines.append(f"  and {len(files) - 20} more")
    body = (p.get("body") or "").strip()
    preview = body if len(body) <= 900 else body[:900] + "\n[...]"
    lines += ["", preview or "(no description)"]
    return "\n".join(lines)


def _perform_pr(p: dict) -> tuple[str, str]:
    """Push the approved commit and open the pull request.

    The branch is checked against the commit hash the user was shown before
    anything leaves the machine, so a commit added after the tap cannot ride
    along on it. The push names that exact commit for the same reason.
    """
    from . import ghpr  # noqa: PLC0415
    for field in ("repo", "base", "head", "remote", "branch", "sha", "dir", "title"):
        if not p.get(field):
            raise ValueError(f"github.pr payload is missing {field!r}")
    cwd, host = p["dir"], p.get("host")
    now = ghpr.run(["git", "rev-parse", p["branch"]], cwd=cwd, host=host).strip()
    if now != p["sha"]:
        raise PermissionError(
            f"{p['branch']} moved from {p['sha'][:10]} to {now[:10]} after the "
            "approval was asked for; nothing pushed. Ask again.")
    ghpr.run(["git", "push", p["remote"], f"{p['sha']}:refs/heads/{p['branch']}"],
             cwd=cwd, host=host)
    try:  # tracking is a convenience for later pushes; the PR does not need it
        ghpr.run(["git", "branch", f"--set-upstream-to={p['remote']}/{p['branch']}",
                  p["branch"]], cwd=cwd, host=host)
    except ghpr.PullRequestError:
        pass
    url = ghpr.run(["gh", "pr", "create", "--repo", p["repo"], "--base", p["base"],
                    "--head", p["head"], "--title", p["title"], "--body-file", "-"],
                   cwd=cwd, host=host, stdin=p.get("body") or "").strip()
    url = url.splitlines()[-1] if url else ""
    return (f"opened PR '{p['title'][:60]}' on {p['repo']}", url or f"github:{p['repo']}")


def _render_issue(p: dict) -> str:
    repo, title, body = (p.get(k) for k in ("repo", "title", "body"))
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("issue-open needs a GitHub repository as owner/repo")
    if not isinstance(title, str) or not title.strip() or any(ord(c) < 32 for c in title):
        raise ValueError("an issue needs a nonempty, single-line title")
    if not isinstance(body, str):
        raise ValueError("an issue needs a body string")
    text = (f"Open this GitHub issue?\n\nRepository: https://github.com/{repo}\n"
            f"Title: {title}\n\n{body}")
    # Unlike mail/PR previews, the whole issue must be visible before approval.
    # Refuse rather than silently lose the end through notify.ask's size cap.
    if len(text) > notify.limit() - 300:
        raise ValueError("the complete issue approval exceeds one chat message; shorten the body")
    return text


def _perform_issue(p: dict) -> tuple[str, str]:
    from . import ghpr  # noqa: PLC0415
    _render_issue(p)
    url = ghpr.run(["gh", "issue", "create", "--repo", f"github.com/{p['repo']}",
                    "--title", p["title"], "--body-file", "-"],
                   cwd=str(config.ROOT), stdin=p["body"]).strip()
    return (f"opened issue '{p['title'][:60]}' on {p['repo']}",
            url.splitlines()[-1] if url else f"github:{p['repo']}")


def _render_consent(p: dict) -> str:
    question = p.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("consent needs the complete proposed action")
    text = f"Approve this action?\n\n{question}"
    if len(text) > notify.limit() - 300:
        raise ValueError("the complete consent request must fit one chat message")
    return text


def _perform_consent(p: dict) -> tuple[str, str]:
    _render_consent(p)
    # This records permission, not completion of the described action. The
    # caller still uses normal tools, whose mandatory gates remain in force.
    return (f"consent granted: {p['question']}", "consent")


def _render_devwork(p: dict) -> str:
    from . import devwork  # noqa: PLC0415
    return devwork.render(p)


def _perform_devwork(p: dict) -> tuple[str, str]:
    """After the owner's 👍 on its card: the prompt joins its target's queue
    (agent_runs). The chat bridge runs the queue, one prompt per target at a
    time, and posts each report as a reply to its card (devwork.pump)."""
    from . import devwork  # noqa: PLC0415
    approval_id = acting()
    row = devwork.enqueue(p, approval_id)
    what = f"{row['target']} follow-up to #{row['parent']}" if row["kind"] == "followup" else f"{row['target']} request"
    return (f"queued {what} #{row['id']}: {p.get('request', '')[:80]}", f"agent:{row['id']}")


def _render_drive_edit(p: dict) -> str:
    from . import pimwrite  # noqa: PLC0415
    return pimwrite.drive_render("drive.edit", p)


def _perform_drive_edit(p: dict) -> tuple[str, str]:
    """A put, cp or mv that replaces something on the drive. Filed only by
    pimwrite.drive_put/cp/mv, which hold the password for this one call;
    the write re-checks that the drive still matches the card."""
    from . import pimwrite  # noqa: PLC0415
    return pimwrite.drive_perform_edit(p)


def _render_drive_delete(p: dict) -> str:
    from . import pimwrite  # noqa: PLC0415
    return pimwrite.drive_render("drive.delete", p)


def _perform_drive_delete(p: dict) -> tuple[str, str]:
    from . import pimwrite  # noqa: PLC0415
    return pimwrite.drive_perform_delete(p)


KINDS = {
    "mail.send": (_render_mail, _perform_mail),
    "drive.edit": (_render_drive_edit, _perform_drive_edit),
    "drive.delete": (_render_drive_delete, _perform_drive_delete),
    "dev.request": (_render_devwork, _perform_devwork),
    "homelab.request": (_render_devwork, _perform_devwork),
    "agent.followup": (_render_devwork, _perform_devwork),
    "drill": (_render_drill, _perform_drill),
    "safety.allow": (_render_safety_allow, _perform_safety_allow),
    "github.pr": (_render_pr, _perform_pr),
    "github.issue": (_render_issue, _perform_issue),
    "consent": (_render_consent, _perform_consent),
}


#: Kinds that only the owner's 👍 reaction on their card can approve.
REACTION_ONLY = {"dev.request", "homelab.request", "agent.followup"}

_EXTENSION_KINDS: dict | None = None


def _extension_kinds() -> dict:
    """Kinds shipped by enabled extensions, loaded once per process.

    This is the one place the manifest-is-read-never-imported rule gives way,
    and only when a red action is actually being rendered or carried out. A
    `red.py` that fails to import contributes nothing and says so on stderr:
    a broken extension must not take `mail.send` down with it.
    """
    global _EXTENSION_KINDS
    if _EXTENSION_KINDS is not None:
        return _EXTENSION_KINDS
    from . import extensions  # noqa: PLC0415
    found: dict = {}
    for ext in extensions.enabled():
        path = ext.path / "red.py"
        if not path.exists():
            continue
        lib = str(ext.path / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        try:
            spec = importlib.util.spec_from_file_location(
                f"herald_ext_red_{ext.path.name}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            declared = dict(getattr(module, "KINDS", {}))
        except Exception as exc:  # noqa: BLE001
            print(f"red: extension {ext.name} red.py did not load: {exc}",
                  file=sys.stderr)
            continue
        for kind, pair in declared.items():
            if not kind.startswith(f"{ext.name}.") or kind in KINDS:
                print(f"red: ignoring kind {kind!r} from extension {ext.name}: "
                      f"a kind must be named '{ext.name}.<verb>'", file=sys.stderr)
                continue
            found[kind] = pair
    _EXTENSION_KINDS = found
    return found


def kinds() -> dict:
    """Every kind this install can carry out. Built-ins always win."""
    return {**_extension_kinds(), **KINDS}


def acting() -> int | None:
    """The approval id being carried out in this call stack, or None.

    For the layer underneath a performer. A function that writes to a service
    can call this and refuse when it is None, which turns "always go through
    red.py" from a convention the caller keeps into one the callee checks.
    """
    return _ACTING.get()


# --------------------------------------------------------------------------
# The flow
# --------------------------------------------------------------------------

def render(kind: str, payload: dict) -> str:
    known = kinds()
    if kind not in known:
        raise ValueError(f"unknown red action {kind!r}; known: {sorted(known)}")
    return known[kind][0](payload)


def request(kind: str, payload: dict, *, actor: str,
            topic: str | None = None) -> int:
    """File the approval and put it on the user's phone. Returns its id."""
    private.refuse("A red action")
    if kind in REACTION_ONLY:
        raise ValueError(f"{kind} is filed with `herald {kind.split('.')[0]}`; the bridge posts its card")
    text = render(kind, payload)
    if kind == "github.issue":
        target = payload.get("repo")
    elif kind == "mail.send":
        target = payload.get("to")
    elif kind in ("drive.edit", "drive.delete"):
        from . import pimwrite  # noqa: PLC0415
        target = pimwrite._drive_path(payload.get("url") or "")
    else:
        target = payload.get("target") if kind not in KINDS or kind == "github.pr" else None
    approval_id = approvals.request(actor=actor, kind=kind, target=target,
                                    summary=text.splitlines()[0], payload=payload)
    display = {"plain": True} if kind == "github.issue" else {}
    if not notify.ask(approval_id, text, yes="Yes, do it", no="No",
                      topic=topic, **display):
        # An approval nobody can see is an approval that will only ever expire.
        # Say so now rather than letting the caller wait out the timeout.
        with db.session() as con:
            con.execute("UPDATE approvals SET state = ? WHERE id = ? AND state = ?",
                        (approvals.EXPIRED, approval_id, approvals.PENDING))
            con.commit()
        raise RuntimeError("could not deliver the approval request to chat")
    return approval_id


def execute(approval_id: int, *, actor: str = "red") -> dict:
    """Carry out an approved action, exactly once."""
    private.refuse("A red action")
    row = approvals.get(approval_id)
    if row is None:
        raise PermissionError(f"approval {approval_id} does not exist")
    kind = row["kind"]
    known = kinds()
    if kind not in known:
        raise PermissionError(f"approval {approval_id} is for unknown kind {kind!r}")

    # Claim it. Only one process can move approved -> done, and only a row the
    # user actually approved can be moved at all.
    with db.session() as con:
        won = con.execute(
            "UPDATE approvals SET state = ? WHERE id = ? AND state = ?",
            (approvals.DONE, approval_id, approvals.APPROVED)).rowcount
        con.commit()
    if not won:
        state = (approvals.get(approval_id) or {}).get("state", "missing")
        raise PermissionError(
            f"approval {approval_id} is {state}, not approved; nothing done")

    payload = json.loads(row["payload"] or "{}")
    token = _ACTING.set(approval_id)
    try:
        summary, ref = known[kind][1](payload)
    finally:
        _ACTING.reset(token)
    with db.session() as con:
        db.record_action(con, actor=actor, tier="red", kind=kind,
                         target=row["target"], summary=summary, ref=ref,
                         approval_id=approval_id)
        con.commit()
    return {"approval_id": approval_id, "kind": kind, "summary": summary, "ref": ref}


def run(kind: str, payload: dict, *, actor: str, timeout: int = TAP_TIMEOUT,
        topic: str | None = None) -> dict:
    """Request, wait for the tap, and act if approved."""
    approval_id = request(kind, payload, actor=actor, topic=topic)
    state = approvals.wait(approval_id, timeout=timeout)
    if state != approvals.APPROVED:
        return {"approval_id": approval_id, "kind": kind, "state": state,
                "summary": f"not done: {state}"}
    result = execute(approval_id, actor=actor)
    result["state"] = "done"
    return result
