"""The quote under a reply: "On <date>, <name> wrote:" and the original.

A reply that goes out bare (Herald's did until 16 Dec 2026) leaves the
recipient to work out what "Friday works" answers, and in a long thread
nobody can. So a reply (`herald act mail-send` or `herald mail draft` with
`--in-reply-to`) quotes the message it answers, the way a mail client does:

- plain text: the reply, a blank line, the attribution, then the original
  with "> " before every line (">" before a line already quoted, so nesting
  reads as ">>")
- HTML: the reply's own rendering (mailfmt), the attribution, then the
  original in a <blockquote type="cite">: its own HTML part when it has one
  (scripts, styles and other active content removed), else its text escaped

The quote is built when the payload is: `red.prepare_mail` puts it in the
mail.send payload, so the approval card shows it and the message that goes
out is the one approved; `pimwrite.mail_draft` builds it for a draft.
`--no-quote` leaves it off.

The original is found by Message-ID, in order: the collector's raw copy
(`pim.cache_path`, which has the HTML part), the mail fact's full text, then a
read-only search of the account's folders (EXAMINE and BODY.PEEK, so nothing
is marked read). A reply whose original cannot be found is refused with the
way out, rather than quietly sent without the quote.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import re
from email import policy as email_policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime

from . import config, mailfmt, mailtext, pim

MAX_QUOTE_CHARS = 50_000      # plain text quoted; longer is cut with a note
MAX_QUOTE_HTML = 300_000      # an HTML part bigger than this is quoted as text
CARD_LINES = 6                # quoted lines the approval card shows


class NotFound(LookupError):
    """The message being replied to is not anywhere Herald can read it."""


# --------------------------------------------------------------------------
# Finding the original
# --------------------------------------------------------------------------

def _parse_raw(raw: bytes) -> dict:
    msg = BytesParser(policy=email_policy.default).parsebytes(raw)
    plain = msg.get_body(preferencelist=("plain",))
    rich = msg.get_body(preferencelist=("html",))

    def content(part) -> str | None:
        if part is None:
            return None
        try:
            return part.get_content()
        except (LookupError, UnicodeDecodeError, AssertionError):
            data = part.get_payload(decode=True) or b""
            return data.decode("utf-8", errors="replace")

    html_part = content(rich)
    text = content(plain)
    if text is None and html_part is not None:
        text = mailtext.html_to_text(html_part)
    when = None
    try:
        when = parsedate_to_datetime(str(msg.get("Date") or ""))
    except (TypeError, ValueError, IndexError, OverflowError):
        pass
    return {"from": str(msg.get("From") or ""), "date": when, "text": text or "",
            "html": html_part}


def _from_facts(con, message_id: str) -> dict | None:
    rows = con.execute("SELECT external_id, ts, body, data FROM facts WHERE source=? AND kind='message'"
                       " AND json_extract(data,'$.message_id')=? ORDER BY ts DESC",
                       (pim.MAIL, message_id)).fetchall()
    for row in rows:
        path = pim.cache_path(row["external_id"])
        if path.exists():
            return {**_parse_raw(path.read_bytes()), "found_in": "cache"}
    for row in rows:
        if row["body"]:
            data = json.loads(row["data"] or "{}")
            when = None
            if row["ts"]:
                try:
                    when = dt.datetime.fromisoformat(row["ts"])
                except ValueError:
                    pass
            text = row["body"] + ("\n[...]" if data.get("body_truncated") else "")
            return {"from": data.get("from") or "", "date": when, "text": text, "html": None,
                    "found_in": "ledger"}
    return None


def _from_imap(message_id: str, acct) -> dict | None:
    """Search the account's folders for the message, read only."""
    with pim.imap(acct=acct) as client:
        listed = pim.folders(client)
        inbox = [f for f in listed if f.name.upper() == "INBOX"]
        order = inbox + [f for f in listed if f not in inbox and f.use() not in ("\\trash", "\\junk")]
        order += [f for f in listed if f not in order]
        for folder in order:
            try:
                pim.select(client, folder, readonly=True)
                uids = pim.search_uids(client, "HEADER", "Message-ID", pim.quote(message_id))
            except Exception:  # noqa: BLE001 -- an unreadable folder is just not where it is
                continue
            if not uids:
                continue
            got = pim.fetch(client, [uids[-1]], items="(UID BODY.PEEK[])")
            item = got.get(uids[-1]) or {}
            if item.get("raw"):
                return {**_parse_raw(item["raw"]), "found_in": f"imap:{folder.name}"}
    return None


def original(con, message_id: str, acct=None) -> dict:
    """{"from", "date", "text", "html", "found_in"} of the message replied to."""
    mid = (pim.message_ids(message_id) or [message_id.strip()])[0]
    found = _from_facts(con, mid)
    if found is None:
        try:
            found = _from_imap(mid, acct or pim.account_of_message(con, mid) or pim.default_account())
        except (OSError, RuntimeError, LookupError) as exc:
            raise NotFound(f"could not look for {mid} to quote it ({type(exc).__name__}: {exc}); "
                           f"send with --no-quote to reply without the quote") from None
    if found is None:
        raise NotFound(f"no message {mid} in the ledger or the account's folders, so there is "
                       f"nothing to quote. `herald mail show <id> --folder F` reads it if it is "
                       f"somewhere unusual; --no-quote replies without the quote")
    return found


# --------------------------------------------------------------------------
# Building the quote
# --------------------------------------------------------------------------

def attribution(sender: str, when: dt.datetime | None) -> str:
    name, addr = parseaddr(sender or "")
    who = f"{name} <{addr}>" if name and addr else (addr or name or "someone")
    if when is None:
        return f"{who} wrote:"
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    local = when.astimezone(config.tz())
    return f"On {local:%a, %-d %b %Y} at {config.clock(local)}, {who} wrote:"


def quote_lines(text: str) -> str:
    text = text.replace("\r\n", "\n").rstrip("\n")
    cut = len(text) > MAX_QUOTE_CHARS
    if cut:
        text = text[:MAX_QUOTE_CHARS].rsplit("\n", 1)[0]
    out = []
    for line in text.split("\n"):
        if line.startswith(">"):
            out.append(">" + line)
        else:
            out.append(("> " + line).rstrip())
    if cut:
        out.append("> [... the rest of the original is not quoted]")
    return "\n".join(out)


_ACTIVE = re.compile(r"<(script|style|head|title|iframe|object|embed|form|template|svg)\b.*?</\1\s*>",
                     re.I | re.S)
_SINGLE = re.compile(r"<(meta|link|base|input|button)\b[^>]*>", re.I)
_EVENTS = re.compile(r"""\s+on[a-z]+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", re.I)
_JS_URL = re.compile(r"""(href|src)\s*=\s*(["']?)\s*javascript:[^"'\s>]*\2""", re.I)


def clean_html(markup: str) -> str:
    """The original's HTML, inside a blockquote: its body only, without
    scripts, styles, frames, forms or event handlers."""
    m = re.search(r"<body\b[^>]*>(.*)</body\s*>", markup, re.I | re.S)
    inner = m.group(1) if m else markup
    inner = re.sub(r"<!--.*?-->", "", inner, flags=re.S)
    inner = _ACTIVE.sub("", inner)
    inner = _SINGLE.sub("", inner)
    inner = _EVENTS.sub("", inner)
    inner = _JS_URL.sub(r"\1=\2#\2", inner)
    inner = re.sub(r"</?(html|body)\b[^>]*>", "", inner, flags=re.I)
    return inner.strip()


BLOCKQUOTE = ('<blockquote type="cite" style="margin:0 0 0 .8ex;border-left:1px solid #ccc;'
              'padding-left:1ex">')


def build(orig: dict) -> dict:
    """{"attribution", "text", "html", "lines"} for a payload or a draft."""
    head = attribution(orig.get("from") or "", orig.get("date"))
    quoted = quote_lines(orig.get("text") or "")
    rich = orig.get("html")
    if rich and len(rich) <= MAX_QUOTE_HTML:
        inner = clean_html(rich)
    else:
        inner = mailfmt.to_html(orig.get("text") or "")
    return {"attribution": head,
            "text": f"{head}\n{quoted}",
            "html": f'<div class="herald-quote"><p>{html.escape(head)}</p>{BLOCKQUOTE}{inner}</blockquote></div>',
            "lines": quoted.count("\n") + 1,
            "html_from": "html" if rich and len(rich) <= MAX_QUOTE_HTML else "text"}


def for_reply(con, in_reply_to: str, acct=None) -> dict:
    return build(original(con, in_reply_to, acct))


def card_preview(quote: dict) -> str:
    """What the approval card shows of the quote."""
    lines = quote["text"].split("\n")
    shown, rest = lines[:CARD_LINES + 1], len(lines) - (CARD_LINES + 1)
    tail = [f"> [... {rest} more quoted line{'s' if rest != 1 else ''}]"] if rest > 0 else []
    return "\n".join(shown + tail)
