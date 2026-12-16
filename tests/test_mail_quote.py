"""A reply quotes what it answers: "On <date>, <name> wrote:", "> " lines,
and a blockquote in the HTML part. Built with the payload, so the approval
card shows it; `--no-quote` leaves it off. Fake IMAP and SMTP from
tests/fakepim.py: nothing is sent to anyone.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import pathlib
import subprocess
import sys
import unittest
from email import policy as email_policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import fakepim  # noqa: E402
from test_multi_mail import WriteBase  # noqa: E402

from herald import mailquote, pim, pimwrite, red  # noqa: E402

SENT_AT = dt.datetime(2026, 12, 9, 15, 4, tzinfo=dt.timezone.utc)     # 10:04 in New York


def rich_message(*, msgid, frm="Ann Lee <ann@example.org>", subject="Dinner Friday?",
                 text="Are you free Friday at 7?\n\n> On Monday you said:\n> maybe Friday\n\nAnn",
                 html_body=None, date=SENT_AT) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, "me@example.org", subject
    m["Date"], m["Message-ID"] = format_datetime(date), msgid
    m.set_content(text)
    m.add_alternative(html_body or (
        "<html><head><style>p{color:red}</style><script>alert(1)</script></head>"
        "<body><p onclick=\"steal()\">Are you <b>free</b> Friday at 7?</p>"
        "<a href=\"javascript:evil()\">x</a><iframe src=\"https://t.example\"></iframe>"
        "</body></html>"), subtype="html")
    return m.as_bytes()


class Quoting(WriteBase):
    def setUp(self):
        # Collected before WriteBase.setUp runs the collector once.
        self._extra = rich_message(msgid="<dinner@example.org>")
        super().setUp()

    def run_once(self):
        if getattr(self, "_extra", None):
            self.pm.boxes["INBOX"].add(self._extra)
            self._extra = None
        return super().run_once()

    def sending(self):
        self.psmtp = fakepim.FakeSMTP()
        self.gsmtp = fakepim.FakeGmailSMTP(self.gm)
        for target, attr, value in (
                (pim, "smtp", lambda *a, acct=None, **k: self.gsmtp(None, None) if pim.account(acct).gmail
                 else self.psmtp),
                (pim, "imap", lambda *a, acct=None, **k: self._ctx(acct)),
                (red, "SENT_CHECK_WAIT", 0)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    @contextlib.contextmanager
    def _ctx(self, acct):
        yield self.gm if pim.account(acct).gmail else self.pm

    def payload(self, **extra):
        return red.prepare_mail({"to": "ann@example.org", "subject": "Re: Dinner Friday?",
                                 "body": "Friday works. See you at 7.",
                                 "in_reply_to": "<dinner@example.org>", **extra}, self.con)

    def parts(self, raw: bytes) -> tuple[str, str]:
        msg = BytesParser(policy=email_policy.default).parsebytes(raw)
        return tuple(msg.get_body(preferencelist=(kind,)).get_content().replace("\r\n", "\n")
                     for kind in ("plain", "html"))

    # -- mail-send: the card shows it, the message carries it -------------------

    def test_the_card_shows_the_quote_and_the_sent_message_carries_it(self):
        self.sending()
        p = self.payload()
        head = p["quote"]["attribution"]
        self.assertTrue(head.startswith("On Wed, 9 Dec 2026 at "), head)
        self.assertTrue(head.endswith(", Ann Lee <ann@example.org> wrote:"), head)
        card = red.render("mail.send", p)
        self.assertIn("Friday works. See you at 7.", card)
        self.assertIn(head, card)
        self.assertIn("> Are you free Friday at 7?", card)
        red._perform_mail(p)
        ((_, rcpts, raw),) = self.psmtp.sent
        self.assertEqual(rcpts, ["ann@example.org"])               # the fake server only
        plain, rich = self.parts(raw)
        self.assertTrue(plain.startswith("Friday works. See you at 7.\n\n" + head + "\n> Are you free"))
        self.assertIn(">> On Monday you said:\n>> maybe Friday", plain)       # nesting
        self.assertIn("<p>Friday works. See you at 7.</p>", rich)
        self.assertIn('<blockquote type="cite"', rich)
        self.assertIn("Are you <b>free</b> Friday at 7?", rich)          # the original's own HTML
        for active in ("<script", "alert(1)", "<style", "onclick", "javascript:", "<iframe"):
            self.assertNotIn(active, rich, active)

    def test_no_quote_leaves_it_off(self):
        self.sending()
        p = self.payload(quote=None)
        self.assertIsNone(p["quote"])
        self.assertNotIn("wrote:", red.render("mail.send", p))
        red._perform_mail(p)
        plain, rich = self.parts(self.psmtp.sent[0][2])
        self.assertEqual(plain.strip(), "Friday works. See you at 7.")
        self.assertNotIn("blockquote", rich)

    def test_a_new_message_has_no_quote(self):
        p = red.prepare_mail({"to": "a@b.org", "subject": "s", "body": "b"}, self.con)
        self.assertNotIn("quote", p)

    def test_a_long_original_is_cut_on_the_card_not_in_the_message(self):
        body = "\n".join(f"line {i}" for i in range(40))
        self.pm.boxes["INBOX"].add(rich_message(msgid="<long@example.org>", text=body,
                                                html_body="<p>long</p>"))
        super().run_once()
        p = self.payload(in_reply_to="<long@example.org>")
        card = red.render("mail.send", p)
        self.assertIn("> line 5", card)
        self.assertNotIn("> line 6\n", card)
        self.assertIn("> [... 34 more quoted lines]", card)
        self.assertIn("> line 39", p["quote"]["text"])

    # -- drafts -------------------------------------------------------------------

    def drafts(self):
        return [m["raw"] for m in self.pm.boxes["Drafts"].msgs.values()]

    def test_a_draft_reply_quotes_by_default_and_not_with_quote_false(self):
        out = pimwrite.mail_draft(self.con, actor="t", to="ann@example.org", subject="Re: Dinner Friday?",
                                  body="Friday works.", in_reply_to="<dinner@example.org>")
        self.assertTrue(out["quoted"].endswith("Ann Lee <ann@example.org> wrote:"))
        plain, rich = self.parts(self.drafts()[-1])
        self.assertIn("wrote:\n> Are you free Friday at 7?", plain)
        self.assertIn("blockquote", rich)
        out = pimwrite.mail_draft(self.con, actor="t", to="ann@example.org", subject="Re: Dinner Friday?",
                                  body="Friday works.", in_reply_to="<dinner@example.org>", quote=False)
        self.assertIsNone(out["quoted"])
        plain, _ = self.parts(self.drafts()[-1])
        self.assertEqual(plain.strip(), "Friday works.")

    # -- where the original comes from ---------------------------------------------

    def test_without_the_raw_copy_the_ledger_text_is_quoted(self):
        for path in pim.cache_dir().glob("*.eml"):
            path.unlink()
        q = mailquote.for_reply(self.con, "<dinner@example.org>")
        self.assertIn("> Are you free Friday at 7?", q["text"])
        self.assertEqual(q["html_from"], "text")                 # no HTML part to quote
        self.assertIn("<blockquote", q["html"])

    def test_a_message_the_collector_never_read_is_found_read_only(self):
        self.sending()                                             # IMAP: the fake servers
        archive = self.pm.boxes.setdefault("Archive", fakepim.Mailbox("Archive"))
        uid = archive.add(rich_message(msgid="<old@example.org>", text="From last year."))
        start = len(self.pm.log)
        q = mailquote.for_reply(self.con, "<old@example.org>")
        selects = [e for e in self.pm.log[start:] if e[0] == "SELECT"]
        self.assertTrue(selects and all(e[2] for e in selects), selects)   # every folder read only
        self.assertIn("> From last year.", q["text"])
        self.assertNotIn("\\Seen", archive.msgs[uid]["flags"])     # EXAMINE + BODY.PEEK

    def test_an_original_nowhere_is_refused_with_the_way_out(self):
        with self.assertRaises(mailquote.NotFound) as cm:
            self.payload(in_reply_to="<gone@example.org>")
        self.assertIn("--no-quote", str(cm.exception))
        self.assertIsInstance(cm.exception, LookupError)           # cmd_act's clean exit 1
        n = len(self.drafts())
        with self.assertRaises(mailquote.NotFound):
            pimwrite.mail_draft(self.con, actor="t", to="a@b.org", subject="Re: x", body="b",
                                in_reply_to="<gone@example.org>")
        self.assertEqual(len(self.drafts()), n)                    # nothing saved
        p = self.payload(in_reply_to="<gone@example.org>", quote=None)   # --no-quote still works
        self.assertIsNone(p["quote"])


class Pieces(unittest.TestCase):
    def test_attribution_without_a_name_or_date(self):
        self.assertEqual(mailquote.attribution("bob@example.org", None), "bob@example.org wrote:")

    def test_quote_lines(self):
        self.assertEqual(mailquote.quote_lines("a\n\n> b\nc\n"), "> a\n>\n>> b\n> c")

    def test_the_flags_exist(self):
        for argv in (["act", "mail-send", "--help"], ["mail", "draft", "--help"]):
            out = subprocess.run([sys.executable, str(ROOT / "bin" / "herald"), *argv],
                                 capture_output=True, text=True, timeout=60).stdout
            self.assertIn("--no-quote", out, argv)


if __name__ == "__main__":
    unittest.main()
