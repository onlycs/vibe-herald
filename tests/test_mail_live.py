"""Reading and filing mail in folders the collector does not read (Trash,
Junk, Archive...), on demand: `herald mail show/move/label/read/trash` with
--folder/--uid. Read only (EXAMINE + BODY.PEEK, never \\Seen); upserted as a
fact so the write commands work; kept out of every mail view."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import functools
import io
import json
import pathlib
import sys
import unittest
from email.message import EmailMessage
from email.utils import format_datetime
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import fakepim  # noqa: E402
from herald import db, pim, pimcli, pimwrite  # noqa: E402
from test_pim import ME, Base, mail_collector  # noqa: E402


def eticket() -> bytes:
    m = EmailMessage()
    m["From"] = "Amtrak <tickets@amtrak.example>"
    m["To"] = ME
    m["Subject"] = "Amtrak: eTicket and Receipt for Your 12/21/2026 Trip"
    m["Date"] = format_datetime(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2))
    m["Message-ID"] = "<eticket-12-21@amtrak.example>"
    m.set_content("Northeast Regional 171, Washington to New York, December 21, 2026.")
    m.add_attachment(b"%PDF-1.4 ticket", maintype="application", subtype="pdf", filename="eTicket.pdf")
    return m.as_bytes()


class Live(Base):
    def setUp(self):
        super().setUp()
        self.imap = fakepim.FakeIMAP()
        self.imap.boxes["INBOX"].add(fakepim.message(subject="Lunch?", msgid="<a@x>"))
        trash = self.imap.boxes["Trash"]
        trash.next = 2987
        self.uid = trash.add(eticket())
        self.archived = self.imap.boxes["Archive"].add(fakepim.message(subject="Old thread", msgid="<old@x>"))
        for target, attr, value in (
                (pim, "live", functools.partial(pim.live, factory=self.imap)),
                (pim, "recent", functools.partial(pim.recent, factory=self.imap)),
                (pimwrite, "_imap", lambda acct=None: pim.imap(self.imap, acct=acct)),
                (db, "session", lambda: contextlib.nullcontext(self.con))):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        parser = argparse.ArgumentParser()
        pimcli.register(parser.add_subparsers(dest="cmd"))
        self.parser = parser

    def herald(self, *argv) -> tuple[int, list]:
        args = self.parser.parse_args(["mail", *argv])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.fn(args)
        self.err = err.getvalue()
        return code, [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]

    def fact(self, key):
        row = self.con.execute("SELECT * FROM facts WHERE source='mail' AND kind='message' AND external_id=?",
                               (key,)).fetchone()
        return json.loads(row["data"]) if row else None

    def test_show_by_uid_reads_trash_without_marking_it_read(self):
        code, (out,) = self.herald("show", "--uid", str(self.uid), "--folder", "Trash")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(out["subject"], "Amtrak: eTicket and Receipt for Your 12/21/2026 Trip")
        self.assertIn("December 21, 2026", out["text"])
        self.assertEqual((out["folder"], out["uid"], out["unread"], out["live"]), ("Trash", 2987, True, True))
        self.assertEqual(out["attachments"], ["eTicket.pdf"])
        # Read only: EXAMINE, BODY.PEEK, and \Seen never set.
        selects = [e for e in self.imap.log if e[0] == "SELECT"]
        self.assertTrue(selects and all(e[2] for e in selects), selects)
        fetches = [e for e in self.imap.log if e[:2] == ("UID", "FETCH")]
        self.assertTrue(all("PEEK" in e[3] for e in fetches), fetches)
        self.assertNotIn("\\Seen", self.imap.boxes["Trash"].msgs[self.uid]["flags"])
        self.assertFalse([e for e in self.imap.log if e[0] == "SEEN-BY-FETCH"])
        # Kept as a fact, marked as not collected and in Trash.
        data = self.fact(out["id"])
        self.assertEqual((data["folder"], data["uid"], data["collected"], data["in_trash"]),
                         ("Trash", 2987, False, True))

    def test_show_by_the_id_mail_list_prints(self):
        code, listed = self.herald("list", "--folder", "Trash", "--days", "30")
        self.assertEqual(code, 0, self.err)
        (row,) = listed
        self.assertEqual(row["uid"], 2987)
        code, (out,) = self.herald("show", row["id"], "--folder", "Trash")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(out["id"], row["id"])
        self.assertIn("eTicket", out["subject"])
        # And afterwards the plain id works too (the fact path).
        code, (again,) = self.herald("show", row["id"])
        self.assertEqual(code, 0, self.err)
        self.assertEqual(again["folder"], "Trash")

    def test_save_attachments(self):
        dest = self.tmp / "att"
        code, (out,) = self.herald("show", "--uid", str(self.uid), "--folder", "\\Trash",
                                   "--save-attachments", str(dest), "--no-store")
        self.assertEqual(code, 0, self.err)
        self.assertEqual((dest / "eTicket.pdf").read_bytes(), b"%PDF-1.4 ticket")
        self.assertNotIn("stored", out)
        self.assertIsNone(self.fact(out["id"]))

    def test_a_bare_unknown_id_says_how_to_read_it_live(self):
        code, _ = self.herald("show", "0123abcd")
        self.assertEqual(code, 1)
        self.assertIn("--folder Trash", self.err)
        code, _ = self.herald("show", "--uid", "5")
        self.assertEqual(code, 2)
        self.assertIn("--uid needs --folder", self.err)
        code, _ = self.herald("show", "--uid", "999", "--folder", "Trash")
        self.assertEqual(code, 2)
        self.assertIn("no message with UID 999", self.err)
        code, _ = self.herald("show", "--uid", "1", "--folder", "Nope")
        self.assertIn("no folder 'Nope'", self.err)

    def test_restore_from_trash_with_move(self):
        code, (out,) = self.herald("move", "--uid", str(self.uid), "--folder", "Trash", "INBOX")
        self.assertEqual(code, 0, self.err)
        self.assertTrue(out["moved"])
        self.assertNotIn(self.uid, self.imap.boxes["Trash"].msgs)
        moved = [m for m in self.imap.boxes["INBOX"].msgs.values() if b"eticket-12-21" in m["raw"]]
        self.assertEqual(len(moved), 1)
        self.assertNotIn("\\Seen", moved[0]["flags"])
        act = self.actions()[-1]
        self.assertEqual((act["kind"], act["tier"], act["target"]), ("mail.move", "amber", "INBOX"))
        data = self.fact(out["id"])
        self.assertEqual((data["folder"], data["in_trash"], data["in_inbox"]), ("INBOX", False, True))

    def test_label_read_and_trash_take_a_live_reference(self):
        listed = pim.recent(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30), folder="Archive")
        key = listed[0]["id"]
        code, _ = self.herald("label", key, "travel", "--folder", "Archive")
        self.assertEqual(code, 0, self.err)
        self.assertIn("travel", self.imap.boxes["Archive"].msgs[self.archived]["flags"])
        code, _ = self.herald("read", "--uid", str(self.archived), "--folder", "Archive")
        self.assertEqual(code, 0, self.err)
        self.assertIn("\\Seen", self.imap.boxes["Archive"].msgs[self.archived]["flags"])
        code, _ = self.herald("trash", key, "--folder", "Archive")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(self.imap.boxes["Archive"].msgs, {})
        self.assertEqual([a["kind"] for a in self.actions()], ["mail.label", "mail.read", "mail.trash"])

    def test_mail_read_on_demand_stays_out_of_digests_and_awaiting_reply(self):
        mail_collector.collect(self.con, factory=self.imap)          # INBOX + Sent only
        self.assertNotIn("Trash", [e[1] for e in self.imap.log if e[0] == "SELECT"][:4])
        self.herald("show", "--uid", str(self.uid), "--folder", "Trash")
        self.herald("show", "--uid", str(self.archived), "--folder", "Archive")
        mail_collector._threads(self.con)
        titles = {r["title"]: json.loads(r["data"]) for r in self.con.execute(
            "SELECT * FROM facts WHERE source='mail' AND kind='thread'")}
        self.assertIn("Lunch?", titles)
        self.assertTrue(titles["Lunch?"]["awaiting_reply"])
        self.assertNotIn("Old thread", titles)                     # Archive, read on demand
        self.assertFalse(any("eTicket" in t for t in titles))       # Trash
        visible = [r["title"] for r in self.con.execute(
            f"SELECT title FROM facts WHERE source='mail' AND kind='message' AND {pim.VIEW_SQL}")]
        self.assertEqual(visible, ["Lunch?"])
        # A collected message read live again stays collected and visible.
        inbox_uid = next(iter(self.imap.boxes["INBOX"].msgs))
        self.herald("show", "--uid", str(inbox_uid), "--folder", "INBOX")
        self.assertIn("Lunch?", [r["title"] for r in self.con.execute(
            f"SELECT title FROM facts WHERE source='mail' AND kind='message' AND {pim.VIEW_SQL}")])

    def test_the_digest_snapshot_skips_them(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_snap", ROOT / "cycles" / "_snapshot.py")
        snap = importlib.util.module_from_spec(spec)
        sys.modules["_snap"] = snap
        self.addCleanup(sys.modules.pop, "_snap", None)
        spec.loader.exec_module(snap)
        mail_collector.collect(self.con, factory=self.imap)
        self.herald("show", "--uid", str(self.uid), "--folder", "Trash")
        rows = snap._rows(self.con, f"""SELECT * FROM facts WHERE source IN {snap._mail_in()}
            AND kind='message' AND json_extract(data,'$.from_me') = 0 AND {pim.VIEW_SQL}""", ())
        self.assertEqual([r["title"] for r in rows], ["Lunch?"])

    def test_the_collector_still_reads_only_inbox_and_sent(self):
        mail_collector.collect(self.con, factory=self.imap)
        read = {e[1] for e in self.imap.log if e[0] == "SELECT"}
        self.assertEqual(read, {"INBOX", "Sent"})


if __name__ == "__main__":
    unittest.main()
