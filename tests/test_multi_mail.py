"""Several mail accounts: the default (Purelymail) plus a Gmail account read
and sent over IMAP and SMTP with an app password. Fake servers from
tests/fakepim.py; no network.
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import fakepim  # noqa: E402
from test_pim import Base, mail_collector  # noqa: E402
from herald import config, pim, pimwrite, red  # noqa: E402

ME = "me@example.org"
UMD, LOGIN = "angad@umd.edu", "angad@terpmail.umd.edu"
UMD_ACCOUNT = {"id": "umd", "provider": "gmail", "address": UMD, "username": LOGIN}
SECRETS = {"purelymail.username": ME, "purelymail.password": "pw",
           "mail_accounts.umd.username": LOGIN, "mail_accounts.umd.password": "app-pw"}


class Accounts(Base):
    """`Base` (test_pim) gives a ledger and patches config.secret."""

    def setUp(self):
        super().setUp()
        self.settings: dict = {"mail.accounts": [UMD_ACCOUNT]}
        self.secrets = dict(SECRETS)
        real_get = config.get
        for target, attr, value in (
                (config, "get", lambda k, d=None: self.settings[k] if k in self.settings else real_get(k, d)),
                (config, "secret", lambda k, d=None: self.secrets.get(k, d)),
                (pim, "_send_as_path", lambda: self.tmp / "send-as.json")):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.pm = fakepim.FakeIMAP()
        self.gm = fakepim.FakeGmail(login=LOGIN)

    def factory(self, host, port):
        return self.gm if host == "imap.gmail.com" else self.pm


class AccountConfig(Accounts):
    def test_the_default_account_is_unchanged_and_umd_is_a_gmail_account(self):
        default, umd = pim.accounts()
        self.assertEqual((default.id, default.default, default.username, default.imap_host),
                         ("purelymail", True, ME, "imap.purelymail.com"))
        self.assertEqual((umd.id, umd.address, umd.username, umd.password),
                         ("umd", UMD, LOGIN, "app-pw"))
        self.assertEqual((umd.imap_host, umd.imap_port, umd.smtp_host, umd.smtp_port),
                         ("imap.gmail.com", 993, "smtp.gmail.com", 465))
        self.assertFalse(umd.save_sent)
        self.assertEqual(pim.account("umd"), umd)
        self.assertEqual(pim.account(LOGIN), umd)
        self.assertEqual(pim.account(None), default)
        self.assertEqual(pim.account(ME), default)           # facts from before accounts
        self.assertIn(UMD, pim.my_addresses())
        self.assertIn(LOGIN, pim.my_addresses())

    def test_the_login_comes_from_secrets_then_config_then_the_address(self):
        del self.secrets["mail_accounts.umd.username"]
        self.assertEqual(pim.account("umd").username, LOGIN)       # config username
        self.settings["mail.accounts"] = [dict(UMD_ACCOUNT, username=None)]
        self.assertEqual(pim.account("umd").username, UMD)         # the address
        self.secrets["mail_accounts.umd.username"] = "other@terpmail.umd.edu"
        self.assertEqual(pim.account("umd").username, "other@terpmail.umd.edu")

    def test_bad_entries_are_reported_not_fatal(self):
        self.settings["mail.accounts"] = [UMD_ACCOUNT, dict(UMD_ACCOUNT), {"id": "Bad Id"},
                                          {"id": "x", "provider": "hotmail"},
                                          {"id": "y", "provider": "imap", "address": "y@z.org"}]
        self.assertEqual([a.id for a in pim.accounts()], ["purelymail", "umd"])
        problems = " ".join(pim.account_problems())
        for needle in ("used twice", "Bad Id", "hotmail", "no imap_host"):
            self.assertIn(needle, problems)

    def test_no_mail_accounts_means_exactly_the_old_single_account(self):
        self.settings["mail.accounts"] = None
        (only,) = pim.accounts()
        self.assertTrue(only.default)

    def test_imap_logs_in_with_the_login_not_the_address(self):
        with pim.imap(self.factory, acct="umd"):
            pass
        self.assertEqual(self.gm.logins, [LOGIN])


class CollectBase(Accounts):
    def setUp(self):
        super().setUp()
        shared = fakepim.message(frm="Prof <prof@umd.edu>", to=UMD, subject="Midterm moved",
                                 msgid="<same@umd.edu>")
        self.pm.boxes["INBOX"].add(fakepim.message(subject="Lunch?", msgid="<a@x>"))
        self.pm.boxes["INBOX"].add(shared)       # forwarded to Purelymail as well
        self.gm.put("INBOX", shared, thrid=77, labels={"\\Inbox", "Courses"})
        self.gm.put("INBOX", fakepim.message(frm="Prof <prof@umd.edu>", to=UMD, subject="Re: Midterm moved",
                                             msgid="<r@umd.edu>", in_reply_to="<same@umd.edu>"),
                    thrid=77, labels={"\\Inbox"})

    def run_once(self):
        result = mail_collector.collect(self.con, factory=self.factory)
        self.advance("mail", result)
        return result

    def messages(self):
        return [(r["external_id"], json.loads(r["data"])) for r in self.con.execute(
            "SELECT * FROM facts WHERE source='mail' AND kind='message'")]


class Collecting(CollectBase):

    def test_both_accounts_are_read_and_kept_apart(self):
        result = self.run_once()
        self.assertEqual(result["accounts"], 2)
        msgs = self.messages()
        by_account = {}
        for key, data in msgs:
            by_account.setdefault(data["account"], []).append((key, data))
        self.assertEqual(len(by_account["purelymail"]), 2)
        self.assertEqual(len(by_account["umd"]), 2)
        # The same Message-ID in two accounts is two facts.
        same = [k for k, d in msgs if d["message_id"] == "<same@umd.edu>"]
        self.assertEqual(len(same), 2)
        # The default account's keys are what they always were.
        self.assertIn(pim.message_key("<a@x>", ""), [k for k, _ in by_account["purelymail"]])
        umd = {d["message_id"]: (k, d) for k, d in by_account["umd"]}
        key, data = umd["<same@umd.edu>"]
        self.assertEqual(key, pim.message_key("<same@umd.edu>", "", "umd", data["gm_msgid"]))
        self.assertEqual(data["account_address"], UMD)
        self.assertIn("Courses", data["labels"])
        # Gmail's thread id groups the two UMD messages.
        self.assertEqual(umd["<same@umd.edu>"][1]["thread_id"], umd["<r@umd.edu>"][1]["thread_id"])
        threads = [json.loads(r["data"]) for r in self.con.execute(
            "SELECT data FROM facts WHERE source='mail' AND kind='thread'")]
        self.assertEqual(sorted(t["account"] for t in threads), ["purelymail", "purelymail", "umd"])
        # All Mail and the other virtual folders are not read.
        selected = {e[1] for e in self.gm.log if e[0] == "SELECT"}
        self.assertEqual(selected, {"INBOX", "[Gmail]/Sent Mail"})
        self.assertTrue(all(e[2] for e in self.gm.log if e[0] == "SELECT"))   # read-only
        cursor = json.loads(result["_cursor"])["accounts"]
        self.assertEqual(sorted(cursor), ["purelymail", "umd"])
        self.assertEqual(cursor["umd"]["username"], LOGIN)
        labels = {r["external_id"] for r in self.con.execute(
            "SELECT external_id FROM facts WHERE source='mail' AND kind='label'")}
        self.assertIn("umd:[Gmail]/Sent Mail", labels)
        self.assertIn("INBOX", labels)

    def test_a_second_pass_is_incremental_per_account(self):
        self.run_once()
        self.gm.put("INBOX", fakepim.message(subject="New", msgid="<n@umd.edu>"), labels={"\\Inbox"})
        result = self.run_once()
        self.assertEqual(result["mode"], "incremental")
        self.assertEqual(result["fetched"], 1)

    def test_the_old_single_account_cursor_carries_over(self):
        from herald import db
        db.mark_collector(self.con, "mail", ok=True, cursor=json.dumps(
            {"account": ME, "folders": {"INBOX": {"uidvalidity": "100", "last_uid": 2},
                                        "Sent": {"uidvalidity": "100", "last_uid": 0}}}))
        result = self.run_once()
        # Nothing new in Purelymail; the two UMD messages are new.
        self.assertEqual(result["fetched"], 2)

    def test_one_account_failing_does_not_stop_the_other(self):
        self.secrets["mail_accounts.umd.password"] = "wrong"
        result = self.run_once()
        self.assertIn("umd", result["failed accounts"])
        self.assertFalse(result["_sync"]["complete"])
        self.assertEqual({d["account"] for _, d in self.messages()}, {"purelymail"})


class WriteBase(CollectBase):
    def setUp(self):
        super().setUp()
        self.run_once()
        p = mock.patch.object(pimwrite, "_imap",
                              lambda acct=None: pim.imap(self.factory, acct=acct))
        p.start()
        self.addCleanup(p.stop)

    def umd_key(self, msgid):
        return next(k for k, d in self.messages() if d["account"] == "umd" and d["message_id"] == msgid)



class Writing(WriteBase):
    def test_a_reply_is_drafted_in_the_account_its_thread_came_from(self):
        out = pimwrite.mail_draft(self.con, actor="t", to="prof@umd.edu", subject="Re: Midterm moved",
                                  body="Thanks!", in_reply_to="<r@umd.edu>")
        self.assertEqual(out["account"], "umd")
        self.assertEqual(out["folder"], "[Gmail]/Drafts")
        self.assertEqual(len(self.gm.boxes["[Gmail]/Drafts"].msgs), 1)
        self.assertEqual(len(self.pm.boxes["Drafts"].msgs), 0)
        (draft,) = self.gm.boxes["[Gmail]/Drafts"].msgs.values()
        self.assertIn(f"From: {UMD}".encode(), draft["raw"])
        fresh = pimwrite.mail_draft(self.con, actor="t", to="x@example.org", subject="New", body="b")
        self.assertEqual(fresh["account"], "purelymail")

    def test_a_gmail_label_is_an_x_gm_label(self):
        key = self.umd_key("<r@umd.edu>")
        pimwrite.mail_label(self.con, actor="t", message=key, label="Follow up")
        (m,) = [m for m in self.gm.boxes["INBOX"].msgs.values() if b"<r@umd.edu>" in m["raw"]]
        self.assertIn("Follow up", m["gm_labels"])
        self.assertNotIn("Follow_up", m["flags"])

    def test_moves_use_the_message_s_own_account(self):
        key = self.umd_key("<r@umd.edu>")
        pimwrite.mail_trash(self.con, actor="t", message=key)
        self.assertEqual(len(self.gm.boxes["[Gmail]/Trash"].msgs), 1)
        self.assertEqual(len(self.pm.boxes["Trash"].msgs), 0)

    def test_compose_never_uses_an_address_the_account_does_not_own(self):
        with self.assertRaises(PermissionError):
            pimwrite.compose(to="a@b.org", subject="s", body="b", account="umd",
                             from_="dean@umd.edu")


class Sending(WriteBase):
    def setUp(self):
        super().setUp()
        self.gsmtp = fakepim.FakeGmailSMTP(self.gm)
        self.psmtp = fakepim.FakeSMTP()
        for target, attr, value in (
                (pim, "smtp", lambda *a, acct=None, **k: self.gsmtp(None, None) if pim.account(acct).gmail
                 else self.psmtp),
                (pim, "imap", lambda *a, acct=None, **k: self._imap_ctx(acct)),
                (red, "SENT_CHECK_WAIT", 0)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.gsmtp.logged_in = LOGIN

    @contextlib.contextmanager
    def _imap_ctx(self, acct):
        yield self.gm if pim.account(acct).gmail else self.pm

    def send(self, payload):
        payload = red.prepare_mail(payload, self.con)
        card = red.render("mail.send", payload)
        return payload, card, red._perform_mail(payload)

    def test_a_reply_goes_from_the_umd_account_and_the_card_says_so(self):
        payload, card, (summary, ref) = self.send(
            {"to": "prof@umd.edu", "subject": "Re: Midterm moved", "body": "Thanks!",
             "in_reply_to": "<r@umd.edu>"})
        self.assertEqual(payload["account"], "umd")
        self.assertIn(f"From: {UMD}  (account: umd, {UMD} (signed in as {LOGIN}))", card)
        self.assertIn("Gmail may show it as from", card)
        (frm, rcpts, raw), = self.gsmtp.sent
        self.assertEqual(frm, LOGIN)                         # envelope: the login
        self.assertEqual(self.psmtp.sent, [])
        # Gmail filed it itself; Herald appended nothing.
        self.assertEqual(len(self.gm.boxes["[Gmail]/Sent Mail"].msgs), 1)
        self.assertNotIn("APPEND", [e[0] for e in self.gm.log])
        # Not a verified alias: Gmail rewrote From, and Herald noticed.
        self.assertIn(f"Gmail delivered it as from {LOGIN}", summary)
        payload2, card2, _ = self.send({"to": "a@b.org", "subject": "s", "body": "b", "account": "umd"})
        self.assertEqual(payload2["from"], LOGIN)
        self.assertIn(f"From: {LOGIN}", card2)
        self.assertIn("Send mail as", card2)

    def test_a_verified_alias_is_remembered_as_such(self):
        self.gm.verified.add(UMD)
        _, _, (summary, _) = self.send({"to": "a@b.org", "subject": "s", "body": "b", "account": "umd"})
        self.assertNotIn("delivered it as", summary)
        payload, card, _ = self.send({"to": "a@b.org", "subject": "t", "body": "b", "account": "umd"})
        self.assertEqual(payload["from"], UMD)
        self.assertNotIn("from_note", payload)

    def test_the_default_account_still_appends_to_sent(self):
        payload, card, _ = self.send({"to": "a@b.org", "subject": "s", "body": "b"})
        self.assertEqual(payload["account"], "purelymail")
        self.assertEqual(len(self.psmtp.sent), 1)
        self.assertEqual(len(self.pm.boxes["Sent"].msgs), 1)

    def test_a_tampered_from_is_refused(self):
        payload = red.prepare_mail({"to": "a@b.org", "subject": "s", "body": "b", "account": "umd"},
                                   self.con)
        payload["from"] = "president@umd.edu"
        with self.assertRaises(PermissionError):
            red._perform_mail(payload)
        self.assertEqual(self.gsmtp.sent, [])


class GmailParsing(unittest.TestCase):
    def test_x_gm_labels_with_quotes_and_system_labels(self):
        head = (b'1 (X-GM-THRID 9 X-GM-MSGID 10 X-GM-LABELS (\\Inbox "Course (CMSC) work" '
                b'"a \\"q\\"" Plain) UID 4 FLAGS (\\Seen) BODY[] {3}')
        meta = pim._meta(head)
        self.assertEqual((meta["gm_msgid"], meta["gm_thrid"], meta["uid"]), ("10", "9", 4))
        self.assertEqual(meta["gm_labels"], ["\\Inbox", "Course (CMSC) work", 'a "q"', "Plain"])
        self.assertEqual(meta["flags"], ["\\Seen"])


if __name__ == "__main__":
    unittest.main()
