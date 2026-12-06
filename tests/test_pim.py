"""Mail, calendars, tasks and contacts over IMAP, SMTP, CalDAV and CardDAV.

Every server here is a fake from tests/fakepim.py, so these run without a
network and can assert what Herald never sends: a write during collection, a
SELECT that is not read-only, an EXPUNGE of a whole mailbox, a PUT without
If-Match, a scheduling POST, an ATTENDEE Herald added.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import json
import os
import pathlib
import sqlite3
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import fakepim  # noqa: E402
from herald import amber, calsync, collector, config, db, ical, pim, pimwrite, red  # noqa: E402

ME = "me@example.org"
SECRETS = {"purelymail.username": ME, "purelymail.password": "pw"}


def _collector(name):
    spec = importlib.util.spec_from_file_location(f"collector_{name}", ROOT / "collectors" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mail_collector = _collector("mail")
calendars_collector = _collector("calendars")
tasks_collector = _collector("tasks")
contacts_collector = _collector("contacts")


def _ledger():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(db.SCHEMA)
    db._migrate(con)
    return con


class Base(unittest.TestCase):
    def setUp(self):
        self.con = _ledger()
        self.addCleanup(self.con.close)
        self.tmp = pathlib.Path(self.enterContext(
            __import__("tempfile").TemporaryDirectory()))
        for target, attr, value in (
                (config, "secret", lambda path, default=None: SECRETS.get(path, default)),
                (config, "RAW", self.tmp / "raw"),
                (pimwrite, "_calendar_facts", lambda: []),
                (pimwrite, "_tasklist_facts", lambda: [])):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("HERALD_ACTOR", None)

    def actions(self):
        return [dict(r) for r in self.con.execute("SELECT * FROM actions ORDER BY id")]

    def advance(self, name, result):
        db.mark_collector(self.con, name, ok=True, cursor=result["_cursor"])


# --------------------------------------------------------------------------
# IMAP: the mail collector
# --------------------------------------------------------------------------

class MailCollector(Base):
    def setUp(self):
        super().setUp()
        self.imap = fakepim.FakeIMAP()
        inbox, sent = self.imap.boxes["INBOX"], self.imap.boxes["Sent"]
        inbox.add(fakepim.message(subject="Lunch?", msgid="<a@x>"))
        inbox.add(fakepim.message(frm="News <news@list.example>", subject="Weekly",
                                  msgid="<b@x>", headers={"List-Id": "<weekly.list>"}))
        inbox.add(fakepim.message(frm="Bob <bob@example.org>", subject="Report", msgid="<c@x>"))
        sent.add(fakepim.message(frm=ME, to="bob@example.org", subject="Re: Report",
                                 msgid="<d@x>", in_reply_to="<c@x>", references="<c@x>"),
                 {"\\Seen"})

    def run_once(self, **kw):
        result = mail_collector.collect(self.con, factory=self.imap, **kw)
        self.advance("mail", result)
        return result

    def fact(self, msgid):
        key = pim.message_key(msgid, "")
        row = self.con.execute("SELECT * FROM facts WHERE source='mail' AND kind='message'"
                               " AND external_id=?", (key,)).fetchone()
        return json.loads(row["data"]) if row else None

    def threads(self):
        return {r["title"]: json.loads(r["data"]) for r in self.con.execute(
            "SELECT * FROM facts WHERE source='mail' AND kind='thread'")}

    def test_first_pass_reads_inbox_and_sent_and_finds_who_is_waiting(self):
        result = self.run_once()
        self.assertEqual(result["fetched"], 4)
        a = self.fact("<a@x>")
        self.assertTrue(a["in_inbox"] and a["unread"] and not a["from_me"])
        self.assertTrue(self.fact("<b@x>")["bulk"])
        self.assertTrue(self.fact("<d@x>")["from_me"])
        threads = self.threads()
        self.assertTrue(threads["Lunch?"]["awaiting_reply"])
        self.assertFalse(threads["Weekly"]["awaiting_reply"])
        self.assertFalse(threads["Re: Report"]["awaiting_reply"])     # answered from Sent
        cursor = json.loads(result["_cursor"])
        folders = cursor["accounts"]["purelymail"]["folders"]
        self.assertEqual(folders["INBOX"], {"uidvalidity": "100", "last_uid": 3})
        self.assertEqual(sorted(folders), ["INBOX", "Sent"])

    def test_collecting_never_changes_the_mailbox(self):
        self.run_once()
        selects = [e for e in self.imap.log if e[0] == "SELECT"]
        self.assertTrue(selects and all(e[2] for e in selects), "every SELECT read-only")
        writes = [e for e in self.imap.log if e[0] in ("APPEND", "CREATE", "EXPUNGE")
                  or (e[0] == "UID" and e[1] not in ("SEARCH", "FETCH"))]
        self.assertEqual(writes, [])
        fetches = [e for e in self.imap.log if e[:2] == ("UID", "FETCH") and "BODY" in e[3]]
        self.assertTrue(all("BODY.PEEK[]" in e[3] for e in fetches))
        self.assertNotIn("Trash", [e[1] for e in selects])

    def test_a_second_pass_fetches_only_new_uids(self):
        self.run_once()
        self.imap.boxes["INBOX"].add(fakepim.message(subject="New", msgid="<e@x>"))
        self.imap.log.clear()
        result = self.run_once()
        self.assertEqual(result["fetched"], 1)
        self.assertIsNotNone(self.fact("<e@x>"))

    def test_a_message_moved_away_or_read_elsewhere_is_noticed(self):
        self.run_once()
        inbox = self.imap.boxes["INBOX"]
        del inbox.msgs[1]                        # "Lunch?" archived on the phone
        inbox.msgs[3]["flags"].add("\\Seen")     # "Report" read on the phone
        result = self.run_once()
        self.assertEqual(result["fetched"], 0)
        self.assertFalse(self.fact("<a@x>")["in_inbox"])
        self.assertFalse(self.threads()["Lunch?"]["awaiting_reply"])
        self.assertFalse(self.fact("<c@x>")["unread"])

    def test_a_uidvalidity_change_rereads_without_duplicates(self):
        self.run_once()
        before = self.con.execute("SELECT count(*) FROM facts WHERE kind='message'").fetchone()[0]
        self.imap.boxes["INBOX"].validity = "200"
        result = self.run_once()
        self.assertEqual(result["reread"], 1)
        self.assertEqual(result["fetched"], 3)
        after = self.con.execute("SELECT count(*) FROM facts WHERE kind='message'").fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(self.fact("<a@x>")["uidvalidity"], "200")
        self.assertTrue(self.fact("<a@x>")["in_inbox"])

    def test_a_big_first_window_is_bounded_and_resumes(self):
        for n in range(5):
            self.imap.boxes["INBOX"].add(fakepim.message(subject=f"m{n}", msgid=f"<m{n}@x>"))
        with mock.patch.object(config, "get", lambda k, d=None: 3 if k == "mail.batch_per_folder" else d):
            first = self.run_once()
            self.assertGreater(first["pending"], 0)
            second = self.run_once()
        self.assertGreater(second["fetched"], 0)
        self.assertIsNotNone(self.fact("<m4@x>") or self.run_once() and self.fact("<m4@x>"))


# --------------------------------------------------------------------------
# IMAP: the door
# --------------------------------------------------------------------------

class MailDoor(Base):
    def setUp(self):
        super().setUp()
        self.imap = fakepim.FakeIMAP()
        self.imap.boxes["INBOX"].add(fakepim.message(subject="Event flyer", msgid="<a@x>"))
        mail_collector.collect(self.con, factory=self.imap)
        self.key = pim.message_key("<a@x>", "")
        p = mock.patch.object(pimwrite, "_imap", lambda acct=None: pim.imap(self.imap, acct=acct))
        p.start()
        self.addCleanup(p.stop)

    def test_a_label_is_a_keyword_and_is_logged(self):
        pimwrite.mail_label(self.con, actor="t", message=self.key, label="Campus Events")
        self.assertEqual(self.imap.boxes["INBOX"].msgs[1]["flags"], {"Campus_Events"})
        (act,) = self.actions()
        self.assertEqual((act["kind"], act["tier"], act["target"]), ("mail.label", "amber", "Campus Events"))
        self.assertIn("Event flyer", act["summary"])

    def test_move_and_trash_never_expunge_the_mailbox(self):
        pimwrite.mail_move(self.con, actor="t", message=self.key, folder="\\Archive")
        self.assertEqual(len(self.imap.boxes["Archive"].msgs), 1)
        self.assertEqual(len(self.imap.boxes["INBOX"].msgs), 0)
        pimwrite.mail_trash(self.con, actor="t", message=self.key)
        self.assertEqual(len(self.imap.boxes["Trash"].msgs), 1)
        self.assertEqual([a["kind"] for a in self.actions()], ["mail.move", "mail.trash"])
        self.assertNotIn(("EXPUNGE",), self.imap.log)

    def test_without_move_a_copy_removes_only_that_uid(self):
        self.imap.capabilities = ("IMAP4REV1", "UIDPLUS")
        self.imap.boxes["INBOX"].add(fakepim.message(subject="other", msgid="<o@x>"), {"\\Deleted"})
        pimwrite.mail_move(self.con, actor="t", message=self.key, folder="Archive")
        self.assertEqual(list(self.imap.boxes["INBOX"].msgs), [2], "the other \\Deleted message stays")

    def test_a_draft_is_appended_to_drafts_and_is_green(self):
        out = pimwrite.mail_draft(self.con, actor="t", to="ann@example.org",
                                  subject="Re: flyer", body="Thanks!", in_reply_to="<a@x>")
        (append,) = [e for e in self.imap.log if e[0] == "APPEND"]
        self.assertEqual(append[1], "Drafts")
        self.assertIn("\\Draft", append[2])
        raw = self.imap.boxes["Drafts"].msgs[1]["raw"]
        self.assertIn(b"In-Reply-To: <a@x>", raw)
        self.assertIn(f"From: {ME}".encode(), raw)
        (act,) = self.actions()
        self.assertEqual((act["kind"], act["tier"]), ("mail.draft", "green"))
        again = pimwrite.mail_draft(self.con, actor="t", to="ann@example.org", subject="Re: flyer",
                                    body="Thanks, see you there", draft_id=out["id"])
        self.assertTrue(again["replaced"])
        self.assertEqual(len(self.imap.boxes["Drafts"].msgs), 1)

    def test_an_unknown_message_is_refused_before_connecting(self):
        with self.assertRaises(ValueError):
            pimwrite.mail_label(self.con, actor="t", message="nope", label="x")
        self.assertEqual(self.actions(), [])


# --------------------------------------------------------------------------
# SMTP: red only
# --------------------------------------------------------------------------

class SendIsRed(unittest.TestCase):
    DDL = """
    CREATE TABLE actions (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL,
        tier TEXT NOT NULL, kind TEXT NOT NULL, target TEXT, summary TEXT NOT NULL,
        ref TEXT, reported_at TEXT, approval_id INTEGER);
    CREATE TABLE approvals (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL,
        kind TEXT NOT NULL, target TEXT, summary TEXT NOT NULL, payload TEXT,
        state TEXT NOT NULL, decided_at TEXT, decided_by TEXT);
    """

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.con.executescript(self.DDL)
        self.smtp, self.imap = fakepim.FakeSMTP(), fakepim.FakeIMAP()

        @contextlib.contextmanager
        def session():
            yield self.con

        def get(i):
            row = self.con.execute("SELECT * FROM approvals WHERE id = ?", (i,)).fetchone()
            return dict(row) if row else None

        for target, attr, value in (
                (red.db, "session", session), (red.approvals, "get", get),
                (config, "secret", lambda path, default=None: SECRETS.get(path, default)),
                (pim, "smtp", lambda *a, **k: self.smtp),
                (pim, "imap", lambda *a, **k: contextlib.nullcontext(self.imap))):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def approve(self, payload, state="approved"):
        cur = self.con.execute("INSERT INTO approvals (ts, actor, kind, summary, payload, state)"
                               " VALUES ('now','t','mail.send','s',?,?)", (json.dumps(payload), state))
        return cur.lastrowid

    def test_one_tap_sends_once_and_files_a_copy_in_sent(self):
        i = self.approve({"to": "Ann <ann@example.org>", "cc": "bob@example.org",
                          "subject": "Plan", "body": "See you at 6.", "in_reply_to": "<a@x>"})
        out = red.execute(i)
        (frm, rcpts, raw), = self.smtp.sent
        self.assertEqual(frm, ME)
        self.assertEqual(rcpts, ["ann@example.org", "bob@example.org"])
        self.assertIn(b"Subject: Plan", raw)
        sent = self.imap.boxes["Sent"].msgs
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[1]["raw"], raw)
        self.assertIn("\\Seen", sent[1]["flags"])
        (act,) = [dict(r) for r in self.con.execute("SELECT * FROM actions")]
        self.assertEqual((act["tier"], act["kind"], act["approval_id"]), ("red", "mail.send", i))
        self.assertTrue(out["ref"].startswith("mail:<"))
        with self.assertRaises(PermissionError):
            red.execute(i)
        self.assertEqual(len(self.smtp.sent), 1)

    def test_nothing_is_sent_without_the_tap(self):
        i = self.approve({"to": "a@example.org", "subject": "s", "body": "b"}, state="pending")
        with self.assertRaises(PermissionError):
            red.execute(i)
        self.assertEqual(self.smtp.sent, [])

    def test_the_tap_shows_the_exact_message(self):
        text = red.render("mail.send", {"to": "a@example.org", "subject": "Hi", "body": "Exact words"})
        self.assertIn("To: a@example.org", text)
        self.assertIn("Exact words", text)


# --------------------------------------------------------------------------
# CalDAV: discovery and the calendars collector
# --------------------------------------------------------------------------

def _stamp(day: dt.date, hour: int) -> str:
    return f"{day:%Y%m%d}T{hour:02d}0000"


class Calendars(Base):
    def setUp(self):
        super().setUp()
        self.dav = fakepim.FakeDAV()
        self.cal = self.dav.coll("Personal")
        self.day = dt.date.today() + dt.timedelta(days=2)
        self.cal.put("one.ics", fakepim.vevent("one", "Dentist", _stamp(self.day, 9), _stamp(self.day, 10)))
        self.cal.put("weekly.ics", fakepim.vevent("weekly", "Lecture", _stamp(self.day, 14),
                                                  _stamp(self.day, 15), rrule="FREQ=WEEKLY;COUNT=3"))

    def run_once(self, **kw):
        result = calendars_collector.collect(self.con, client=self.dav.client(), **kw)
        self.advance("calendars", result)
        return result

    def events(self):
        return {r["external_id"]: r for r in self.con.execute(
            "SELECT * FROM facts WHERE source='calendar' AND kind='event'")}

    def test_discovery_finds_calendars_and_task_lists(self):
        cols = self.dav.client().collections("caldav")
        self.assertEqual({c.name: c.components for c in cols},
                         {"Personal": ("VEVENT",), "Tasks": ("VTODO",)})
        self.assertIn(("PROPFIND", "/.well-known/caldav"), [r[:2] for r in self.dav.requests])

    def test_recurrence_is_expanded_into_instances(self):
        self.run_once()
        ev = self.events()
        self.assertEqual(len(ev), 4)
        lectures = [r for r in ev.values() if r["title"] == "Lecture"]
        self.assertEqual(len(lectures), 3)
        self.assertTrue(all("#" in r["external_id"] for r in lectures))
        data = json.loads(lectures[0]["data"])
        self.assertEqual((data["role"], data["recurring_event_id"]), ("mine", "weekly.ics"))
        (calrow,) = self.con.execute("SELECT * FROM facts WHERE kind='calendar'").fetchall()
        self.assertTrue(json.loads(calrow["data"])["primary"])

    def test_an_unchanged_ctag_reads_nothing(self):
        self.run_once()
        self.dav.requests.clear()
        result = self.run_once()
        self.assertEqual(result["unchanged"], 1)
        self.assertNotIn("REPORT", self.dav.methods())

    def test_the_sync_token_fetches_only_what_changed(self):
        self.run_once()
        self.cal.put("one.ics", fakepim.vevent("one", "Dentist (moved)", _stamp(self.day, 11),
                                               _stamp(self.day, 12)))
        self.dav.requests.clear()
        self.run_once()
        reports = [r for r in self.dav.requests if r[0] == "REPORT"]
        self.assertIn(b"sync-collection", reports[0][3])
        self.assertIn(b"one.ics", reports[1][3])
        self.assertNotIn(b"weekly.ics", reports[1][3])
        titles = sorted(r["title"] for r in self.events().values())
        self.assertIn("Dentist (moved)", titles)
        self.assertEqual(len(titles), 4)

    def test_a_deleted_event_goes(self):
        self.run_once()
        self.cal.delete("one.ics")
        self.run_once()
        self.assertNotIn("Dentist", [r["title"] for r in self.events().values()])

    def test_without_sync_support_etags_are_compared(self):
        self.dav.sync = False
        self.run_once()
        self.cal.put("one.ics", fakepim.vevent("one", "Dentist 2", _stamp(self.day, 9), _stamp(self.day, 10)))
        self.dav.requests.clear()
        self.run_once()
        multiget = [r for r in self.dav.requests if r[0] == "REPORT"]
        self.assertEqual(len(multiget), 1)
        self.assertNotIn(b"weekly.ics", multiget[0][3])
        self.assertIn("Dentist 2", [r["title"] for r in self.events().values()])


# --------------------------------------------------------------------------
# CalDAV: the door
# --------------------------------------------------------------------------

class CalendarDoor(Base):
    def setUp(self):
        super().setUp()
        self.dav = fakepim.FakeDAV()
        client = self.dav.client()
        p = mock.patch.object(pimwrite, "_client", lambda: client)
        p.start()
        self.addCleanup(p.stop)
        self.cal = self.dav.coll("Personal")
        self.cal_id = pimwrite.calendar_id("Personal")
        self.day = dt.date.today() + dt.timedelta(days=3)
        tz = config.tz()
        self.lo = dt.datetime.combine(self.day, dt.time(), tz)
        self.hi = self.lo + dt.timedelta(days=1)

    def start(self, hour):
        return dt.datetime.combine(self.day, dt.time(hour), config.tz()).isoformat()

    def window(self):
        return pimwrite.calendar_window(self.cal_id, self.lo, self.hi)

    def test_insert_is_a_create_only_put_with_no_scheduling(self):
        body = pimwrite.build_event(summary="Study group", start=self.start(18), end=None,
                                    all_day=False, location="Library", sync_key="feed:1",
                                    color_id="5", source_url="example.org/x", reminder_minutes=15)
        ev = pimwrite.calendar_insert(self.con, actor="t", cal_id=self.cal_id,
                                      cal_name="Personal", body=body)
        put = next(r for r in self.dav.requests if r[0] == "PUT")
        self.assertEqual(put[2].get("If-None-Match"), "*")
        self.assertEqual(put[2].get("Schedule-Reply"), "F")
        text = put[3].decode()
        self.assertNotIn("ATTENDEE", text)
        self.assertNotIn("ORGANIZER", text)
        self.assertIn("COLOR:gold", text)
        self.assertIn("URL:https://example.org/x", text)
        self.assertIn("TRIGGER:-PT15M", text)
        (live,) = self.window()
        self.assertEqual((live["summary"], live["syncKey"], live["location"]), ("Study group", "feed:1", "Library"))
        self.assertTrue(live["managed"])
        self.assertFalse(live["user_modified"])
        self.assertEqual(live["id"], ev["id"])
        (act,) = self.actions()
        self.assertEqual((act["kind"], act["ref"]), ("calendar.create", f"calendar:{self.cal_id}::{ev['id']}"))
        self.assertNotIn("POST", self.dav.methods())

    def test_a_hand_edit_is_detected(self):
        body = pimwrite.build_event(summary="Talk", start=self.start(12), end=None, all_day=False,
                                    sync_key="feed:2")
        ev = pimwrite.calendar_insert(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal", body=body)
        etag, text = self.cal.items[ev["id"]]
        self.cal.put(ev["id"], text.replace("SUMMARY:Talk", "SUMMARY:Talk (skipping)"))
        (live,) = self.window()
        self.assertTrue(live["user_modified"])

    def test_one_instance_of_a_series_becomes_an_override(self):
        self.cal.put("series.ics", fakepim.vevent("series", "Lecture", _stamp(self.day, 14),
                                                  _stamp(self.day, 15), rrule="FREQ=DAILY;COUNT=3"))
        (inst,) = self.window()
        self.assertIn("#", inst["id"])
        pimwrite.calendar_patch(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal",
                                event_id=inst["id"], patch={"location": "Room 2"}, what="moved room")
        text = self.cal.items["series.ics"][1]
        self.assertIn("RECURRENCE-ID", text)
        put = [r for r in self.dav.requests if r[0] == "PUT"][-1]
        self.assertTrue(put[2].get("If-Match"))
        (inst,) = self.window()
        self.assertEqual(inst["location"], "Room 2")
        tomorrow = pimwrite.calendar_window(self.cal_id, self.hi, self.hi + dt.timedelta(days=1))
        self.assertEqual(tomorrow[0]["location"], "")

    def test_cancel_greys_and_restore_undoes(self):
        body = pimwrite.build_event(summary="Match", start=self.start(19), end=None,
                                    all_day=False, sync_key="feed:3")
        pimwrite.calendar_insert(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal", body=body)
        (live,) = self.window()
        pimwrite.calendar_cancel(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal",
                                 existing=live, sync_key="feed:3")
        (live,) = self.window()
        self.assertEqual(live["summary"], "CANCELLED - Match")
        self.assertEqual(live["colorId"], "8")
        self.assertFalse(live["user_modified"])
        pimwrite.calendar_restore(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal",
                                  existing=live)
        (live,) = self.window()
        self.assertEqual(live["summary"], "Match")
        self.assertNotIn("DELETE", self.dav.methods())

    def test_delete_own_refuses_what_herald_did_not_create(self):
        self.cal.put("theirs.ics", fakepim.vevent("theirs", "Mine, by hand", _stamp(self.day, 8), _stamp(self.day, 9)))
        self.assertFalse(pimwrite.calendar_delete_own(self.con, actor="t", cal_id=self.cal_id,
                                                      cal_name="Personal", event_id="theirs.ics",
                                                      summary="x"))
        self.assertIn("theirs.ics", self.cal.items)
        body = pimwrite.build_event(summary="Dup", start=self.start(8), end=None, all_day=False, sync_key="k")
        ev = pimwrite.calendar_insert(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal", body=body)
        self.assertTrue(pimwrite.calendar_delete_own(self.con, actor="t", cal_id=self.cal_id,
                                                     cal_name="Personal", event_id=ev["id"], summary="Dup"))
        self.assertNotIn(ev["id"], self.cal.items)

    def test_existing_attendees_are_never_scheduled(self):
        self.cal.put("meet.ics", fakepim.vevent(
            "meet", "Meeting", _stamp(self.day, 10), _stamp(self.day, 11),
            extra=f"ORGANIZER:mailto:{ME}\nATTENDEE:mailto:ann@example.org"))
        (ev,) = self.window()
        pimwrite.calendar_patch(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal",
                                event_id=ev["id"], patch={"description": "notes"}, what="notes")
        text = self.cal.items["meet.ics"][1].replace("\r\n ", "")
        self.assertIn("SCHEDULE-AGENT=CLIENT", text.split("ATTENDEE")[1].split(":")[0])
        self.assertNotIn("POST", self.dav.methods())

    def test_herald_never_adds_an_attendee(self):
        body = pimwrite.build_event(summary="x", start=self.start(9), end=None, all_day=False, sync_key="k")
        body["attendees"] = [{"email": "ann@example.org"}]
        with self.assertRaises(PermissionError):
            pimwrite.calendar_insert(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal", body=body)
        self.assertNotIn("PUT", self.dav.methods())

    def test_a_stale_etag_is_refused_by_the_server(self):
        self.cal.put("e.ics", fakepim.vevent("e", "E", _stamp(self.day, 9), _stamp(self.day, 10)))
        real_get = self.dav.client().get
        stale = ('"stale"', self.cal.items["e.ics"][1])
        with mock.patch.object(pimwrite._client(), "get", lambda href: stale):
            with self.assertRaises(pimwrite.Conflict):
                pimwrite.calendar_patch(self.con, actor="t", cal_id=self.cal_id, cal_name="Personal",
                                        event_id="e.ics", patch={"summary": "F"}, what="x")
        del real_get
        self.assertEqual(self.actions(), [])

    # --- amber, on this door ---------------------------------------------------

    def amber_config(self, path, default=None):
        return {"calendars.roles": {"Personal": "mine", "Tasks": "mine"}}.get(path, default)

    def test_amber_creates_updates_and_cancels_on_a_mine_calendar(self):
        with mock.patch.object(amber.config, "get", self.amber_config):
            ev = amber.event_create(self.con, actor="cycle:dawn", calendar_name="Personal",
                                    summary="Office hours", start=self.start(15), end=None,
                                    why="instructor announcement, fact #12")
            again = amber.event_create(self.con, actor="cycle:dawn", calendar_name="Personal",
                                       summary="Office hours", start=self.start(15), end=None,
                                       why="instructor announcement, fact #12")
            self.assertIsNone(again)
            amber.event_update(self.con, actor="cycle:dawn", calendar_name="Personal",
                               event=f"{self.cal_id}::{ev['id']}", location="Room 101",
                               why="instructor announcement, fact #13")
            amber.event_cancel(self.con, actor="cycle:dawn", calendar_name="Personal",
                               event=ev["id"], why="instructor announcement, fact #14")
        (live,) = self.window()
        self.assertEqual((live["summary"], live["location"]), ("CANCELLED - Office hours", "Room 101"))
        acts = self.actions()
        self.assertEqual([a["kind"] for a in acts], ["calendar.create", "calendar.update", "calendar.update"])
        self.assertTrue(all("fact #" in a["summary"] or a["kind"] == "calendar.create" for a in acts))

    def test_amber_refuses_an_event_someone_else_can_see(self):
        self.cal.put("meet.ics", fakepim.vevent(
            "meet", "Meeting", _stamp(self.day, 10), _stamp(self.day, 11),
            extra="ORGANIZER:mailto:boss@example.org\nATTENDEE:mailto:" + ME))
        with mock.patch.object(amber.config, "get", self.amber_config):
            with self.assertRaises(amber.Refused):
                amber.event_update(self.con, actor="cycle:dawn", calendar_name="Personal",
                                   event="meet.ics", summary="x", why="instructor said so, fact #1")
        self.assertNotIn("PUT", self.dav.methods())

    def test_amber_refuses_without_why_and_off_mine(self):
        with mock.patch.object(amber.config, "get", self.amber_config):
            with self.assertRaises(amber.Refused):
                amber.event_create(self.con, actor="c", calendar_name="Personal", summary="x",
                                   start=self.start(9), end=None, why="")
        with mock.patch.object(amber.config, "get", lambda p, d=None: {"calendars.roles": {"Personal": "feed"}}.get(p, d)):
            with self.assertRaises(amber.Refused):
                amber.event_create(self.con, actor="c", calendar_name="Personal", summary="x",
                                   start=self.start(9), end=None, why="a good reason, fact #2")
        self.assertEqual(self.actions(), [])

    # --- calsync, on this door ---------------------------------------------------

    def test_calsync_creates_then_leaves_alone(self):
        want = {f"feed:{n}": pimwrite.build_event(summary=f"Concert {n}", start=self.start(10 + n),
                                                  end=None, all_day=False, sync_key=f"feed:{n}")
                for n in range(3)}
        ops = calsync.plan(self.window(), want, set(), {"feed"}, dt.date.today())
        counts = calsync.apply(self.con, ops, actor="t", cal_id=self.cal_id, cal_name="Personal")
        self.assertEqual(counts["created"], 3)
        ops = calsync.plan(self.window(), want, set(), {"feed"}, dt.date.today())
        self.assertEqual({o[0] for o in ops}, {"unchanged"})


# --------------------------------------------------------------------------
# VTODO
# --------------------------------------------------------------------------

class Tasks(Base):
    def setUp(self):
        super().setUp()
        self.dav = fakepim.FakeDAV()
        client = self.dav.client()
        p = mock.patch.object(pimwrite, "_client", lambda: client)
        p.start()
        self.addCleanup(p.stop)
        self.list = self.dav.coll("Tasks")
        self.list.put("t1.ics", fakepim.vtodo("t1", "File taxes", due="20270415"))
        self.list.put("t2.ics", fakepim.vtodo("t2", "Done thing", status="COMPLETED"))

    def tasks(self):
        return {r["title"]: json.loads(r["data"]) for r in self.con.execute(
            "SELECT * FROM facts WHERE source='tasks' AND kind='task'")}

    def test_the_collector_reads_vtodo_and_marks_vanished_tasks_deleted(self):
        r = tasks_collector.collect(self.con, client=self.dav.client())
        self.advance("tasks", r)
        t = self.tasks()
        self.assertEqual((t["File taxes"]["status"], t["Done thing"]["status"]), ("needsAction", "completed"))
        self.assertEqual(r["open"], 1)
        self.list.delete("t1.ics")
        self.advance("tasks", tasks_collector.collect(self.con, client=self.dav.client()))
        self.assertTrue(self.tasks()["File taxes"]["deleted"])

    def test_create_and_complete_through_the_door(self):
        task = pimwrite.task_create(self.con, actor="t", list_name="Tasks", title="Call dentist",
                                    due="2027-01-05")
        self.assertIn(task["id"], self.list.items)
        self.assertIn("DUE;VALUE=DATE:20270105", self.list.items[task["id"]][1])
        pimwrite.task_complete(self.con, actor="session", list_name="Tasks", task_id=task["id"],
                               user_statement="I called them")
        self.assertIn("STATUS:COMPLETED", self.list.items[task["id"]][1])
        self.assertEqual([a["kind"] for a in self.actions()], ["task.create", "task.complete"])
        self.assertIn("I called them", self.actions()[1]["summary"])
        self.assertEqual(self.tasks()["Call dentist"]["status"], "completed")

    def test_a_cycle_cannot_complete_and_nobody_can_without_a_statement(self):
        with mock.patch.dict(os.environ, {"HERALD_ACTOR": "cycle:dawn"}):
            with self.assertRaises(PermissionError):
                pimwrite.task_complete(self.con, actor="cycle:dawn", list_name="Tasks",
                                       task_id="t1.ics", user_statement="it's past due")
        with self.assertRaises(ValueError):
            pimwrite.task_complete(self.con, actor="s", list_name="Tasks", task_id="t1.ics",
                                   user_statement=" ")
        self.assertNotIn("PUT", self.dav.methods())

    def test_an_assigned_task_is_refused(self):
        self.list.put("t3.ics", fakepim.vtodo("t3", "Their task",
                                              extra="ORGANIZER:mailto:boss@example.org"))
        with self.assertRaises(PermissionError):
            pimwrite.task_complete(self.con, actor="s", list_name="Tasks", task_id="t3.ics",
                                   user_statement="done")

    def test_a_list_is_created_only_on_request(self):
        out = pimwrite.tasklist_create(self.con, actor="s", title="Groceries",
                                       user_request="make me a groceries list")
        self.assertIn("MKCALENDAR", self.dav.methods())
        self.assertEqual(self.dav.coll("Groceries").comps, ("VTODO",))
        self.assertEqual(self.actions()[0]["tier"], "green")
        self.assertTrue(out["id"].endswith("/"))

    def test_a_calendar_is_created_only_on_request(self):
        with mock.patch.dict(os.environ, {"HERALD_ACTOR": "collector:campus_calendar"}):
            with self.assertRaises(PermissionError):
                pimwrite.calendar_create(self.con, actor="c", name="UMD Campus Events",
                                         user_request="x")
        pimwrite.calendar_create(self.con, actor="s", name="UMD Campus Events",
                                 user_request="make the campus events calendar")
        self.assertEqual(self.dav.coll("UMD Campus Events").comps, ("VEVENT",))
        self.assertEqual(pimwrite.calendar_id("UMD Campus Events"),
                         fakepim.BASE + self.dav.coll("UMD Campus Events").path)


# --------------------------------------------------------------------------
# CardDAV
# --------------------------------------------------------------------------

class Contacts(Base):
    def setUp(self):
        super().setUp()
        self.dav = fakepim.FakeDAV()
        client = self.dav.client()
        p = mock.patch.object(pimwrite, "_client", lambda: client)
        p.start()
        self.addCleanup(p.stop)
        self.book = self.dav.coll("Contacts")
        self.book.put("ann.vcf", fakepim.vcard("ann", "Ann Lee", "ann@example.org"))

    def test_the_collector_names_people(self):
        contacts_collector.collect(self.con, client=self.dav.client())
        (row,) = self.con.execute("SELECT * FROM facts WHERE source='contacts'").fetchall()
        data = json.loads(row["data"])
        self.assertEqual((row["title"], data["emails"], data["organization"]),
                         ("Ann Lee", ["ann@example.org"], "Acme"))
        self.assertTrue(row["external_id"].endswith("/ann.vcf"))

    def test_an_address_is_added_with_if_match_and_logged(self):
        contacts_collector.collect(self.con, client=self.dav.client())
        (row,) = self.con.execute("SELECT * FROM facts WHERE source='contacts'").fetchall()
        etag = json.loads(row["data"])["etag"]
        out = pimwrite.contact_set_address(self.con, actor="t", card=row["external_id"], etag=etag,
                                           formatted="1 Main St, Springfield")
        self.assertIn("1 Main St\\, Springfield", self.book.items["ann.vcf"][1])
        self.assertIn("FN:Ann Lee", self.book.items["ann.vcf"][1])
        put = next(r for r in self.dav.requests if r[0] == "PUT")
        self.assertEqual(put[2]["If-Match"], etag)
        self.assertEqual(out["addresses"], ["1 Main St, Springfield"])
        self.assertEqual(self.actions()[0]["kind"], "contacts.update")

    def test_a_card_edited_since_it_was_read_is_refused(self):
        url = fakepim.BASE + "/card/me/default/ann.vcf"
        with self.assertRaises(pimwrite.Conflict):
            pimwrite.contact_set_address(self.con, actor="t", card=url, etag='"old"', formatted="x")
        self.assertNotIn("PUT", self.dav.methods())


# --------------------------------------------------------------------------
# Pure pieces
# --------------------------------------------------------------------------

class Pure(unittest.TestCase):
    def test_modified_utf7_round_trips(self):
        for name in ("INBOX", "Entwürfe", "R&D", "日本語"):
            self.assertEqual(pim.mutf7_decode(pim.mutf7_encode(name)), name)
        self.assertEqual(pim.mutf7_encode("R&D"), "R&-D")

    def test_keywords_are_atoms(self):
        self.assertEqual(pimwrite.keyword("Campus Events"), "Campus_Events")
        with self.assertRaises(ValueError):
            pimwrite.keyword("\\Seen")

    def test_threads_follow_references(self):
        root = pim.thread_key("<a@x>", "", "")
        self.assertEqual(pim.thread_key("<b@x>", "<a@x>", "<a@x>"), root)
        self.assertEqual(pim.thread_key("<c@x>", "<a@x> <b@x>", "<b@x>"), root)

    def test_all_day_end_is_exclusive(self):
        body = pimwrite.build_event(summary="Fair", start="2026-10-01", end="2026-10-03T18:00",
                                    all_day=True, sync_key="k")
        self.assertEqual((body["start"]["date"], body["end"]["date"]), ("2026-10-01", "2026-10-04"))
        cal, _ = ical.new_event(body)
        ev = ical.event_dict(ical.master_of(ical.parse(ical.serialize(cal))))
        self.assertEqual(ev["end"], {"date": "2026-10-04"})

    def test_private_properties_round_trip(self):
        body = pimwrite.build_event(summary="X", start="2026-10-01T10:00:00-04:00", end=None,
                                    all_day=False, sync_key="feed:9, with; specials")
        cal, _ = ical.new_event(body)
        ev = ical.event_dict(ical.master_of(ical.parse(ical.serialize(cal))))
        self.assertEqual(ev["extendedProperties"]["private"]["syncKey"], "feed:9, with; specials")
        self.assertEqual(pimwrite.summarize({**ev, "id": "x"})["user_modified"], False)

    def test_same_start_compares_instants(self):
        self.assertTrue(pimwrite.same_start("2026-10-01T18:00:00-04:00", "2026-10-01T22:00:00+00:00"))
        self.assertTrue(pimwrite.same_start("2026-10-01", "2026-10-01T00:00:00-04:00"))


if __name__ == "__main__":
    unittest.main()
