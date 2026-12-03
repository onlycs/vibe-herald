"""The one file umd reaches mail and calendars through, offline.

`lib/umd_pim.py` is what changes when the Purelymail write door lands, so
these pin what the rest of the extension relies on: a missing door is a
reason, not a crash; the calendar pass goes through the door and calsync and
nothing else; and nothing here imports a Google client.
"""

import datetime as dt
import importlib.util
import json
import pathlib
import sqlite3
import sys
import unittest
from unittest import mock

_EXT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_EXT.parents[1] / "lib"))   # Herald's own lib/
sys.path.insert(0, str(_EXT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakedoor  # noqa: E402
import umd_pim  # noqa: E402
import umd_review  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "campus_calendar_pim", _EXT / "collectors" / "campus_calendar.py")
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)


def _db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, source, kind, external_id,"
                " ts, title, body, data, ingested_at, UNIQUE (source, kind, external_id))")
    return con


class Door(unittest.TestCase):
    def test_no_door_is_a_reason_not_a_crash(self):
        with mock.patch.dict(sys.modules, {"herald.pimwrite": None}):
            why = umd_pim.available()
            self.assertIn("pimwrite", why)
            with self.assertRaises(umd_pim.Unavailable):
                umd_pim.calendar_window("cal", None, None)

    def test_a_missing_calendar_says_so(self):
        with fakedoor.installed(fakedoor.FakeDoor(calendars={})):
            self.assertIsNone(umd_pim.available())
            with self.assertRaisesRegex(RuntimeError, "create it first"):
                umd_pim.calendar_id("UMD Campus Events")

    def test_calendar_name_defaults(self):
        with mock.patch.object(umd_pim.config, "get", return_value=None):
            self.assertEqual(umd_pim.calendar_name(), "UMD Campus Events")

    def test_no_umd_code_names_gwrite_or_a_google_client(self):
        import ast
        code = [p for d in ("lib", "collectors", "cycles") for p in (_EXT / d).rglob("*.py")]
        for path in code:
            names = set()
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    names |= {a.name for a in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names |= {node.module or ""} | {a.name for a in node.names}
            with self.subTest(path=path.name):
                self.assertFalse({n for n in names if "gwrite" in n or "google" in n
                                  or n in ("gmail", "gcal", "gtasks")}, names)


class CalendarPass(unittest.TestCase):
    def _kept(self, con, key="terplink:1", title="Fall Fest"):
        ts = (dt.datetime.now(cc.config.tz()) + dt.timedelta(days=2)).replace(
            hour=19, minute=0, second=0, microsecond=0).isoformat()
        data = {"source": "terplink", "location": "McKeldin Mall", "end": None,
                "host": "SEE", "all_day": False, "categories": [], "status": "confirmed"}
        con.execute("INSERT INTO facts (source, kind, external_id, ts, title, body, data)"
                    " VALUES ('umd_events','event',?,?,?,?,?)",
                    (key, ts, title, "", json.dumps(data)))
        h = umd_review.content_hash(title, ts, data, "")
        con.execute("INSERT INTO facts (source, kind, external_id, data) VALUES (?,?,?,?)",
                    (umd_review.SOURCE, umd_review.KIND, key,
                     json.dumps({"keep": True, "v": umd_review.VERSION, "hash": h})))

    def test_without_a_door_the_pass_is_skipped_and_writes_nothing(self):
        con = _db()
        self._kept(con)
        with mock.patch.dict(sys.modules, {"herald.pimwrite": None}), \
                mock.patch.object(umd_pim, "apply") as apply:
            self.assertEqual(cc.collect(con), {"calendar_unavailable": 1})
        apply.assert_not_called()

    def test_kept_events_reach_the_door_through_calsync(self):
        con = _db()
        self._kept(con)
        door = fakedoor.FakeDoor()
        seen = {}

        def plan(live, want, cancelled, complete, today, ignored):
            seen["want"] = want
            return [("create", k, None, b, "") for k, b in want.items()]

        with fakedoor.installed(door), \
                mock.patch.object(umd_pim, "covered_elsewhere",
                                  return_value=lambda title, start: None), \
                mock.patch.object(umd_pim, "plan", side_effect=plan), \
                mock.patch.object(umd_pim, "guard", side_effect=lambda ops, **k: ops), \
                mock.patch.object(umd_pim, "apply", return_value={"created": 1}) as apply:
            self.assertEqual(cc.collect(con), {"created": 1})
        self.assertEqual(door.windows[0][0], "cal-1")
        self.assertEqual(list(seen["want"]), ["terplink:1"])
        body = seen["want"]["terplink:1"]
        self.assertEqual(body["extendedProperties"]["private"]["syncKey"], "terplink:1")
        kwargs = apply.call_args.kwargs
        self.assertEqual((kwargs["cal_id"], kwargs["cal_name"]), ("cal-1", "UMD Campus Events"))
        self.assertEqual(kwargs["actor"], "collector:campus_calendar")


if __name__ == "__main__":
    unittest.main()
