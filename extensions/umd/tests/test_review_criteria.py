"""A verdict is stale when the criteria it was judged by change, and the
review hands the calendar pass a purge allowance the size of what it newly
dropped (6 Dec 2026: an edited umd.review_criteria left an anime club's
general body meeting on the calendar, because its old verdict still counted)."""

import datetime as dt
import importlib.util
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_EXT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_EXT.parents[1] / "lib"))   # Herald's own lib/
sys.path.insert(0, str(_EXT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakedoor  # noqa: E402
import umd_pim  # noqa: E402
import umd_review  # noqa: E402
from herald import config  # noqa: E402

_spec = importlib.util.spec_from_file_location("campus_review", _EXT / "cycles" / "campus_review.py")
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)
_spec = importlib.util.spec_from_file_location("campus_calendar", _EXT / "collectors" / "campus_calendar.py")
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)

TOMORROW = (dt.date.today() + dt.timedelta(days=1)).isoformat()
TS = f"{TOMORROW}T19:00:00-05:00"
OLD = umd_review.criteria_hash("## Campus events calendar review\n\nKeep anime club meetings.")
NEW = umd_review.criteria_hash("## Campus events calendar review\n\nNo club general body meetings.")


def setUpModule():
    global _door
    _door = fakedoor.installed()
    _door.__enter__()


def tearDownModule():
    _door.__exit__(None, None, None)


def _db(events, verdicts):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, source, kind, external_id,"
                " ts, title, body, data, ingested_at, UNIQUE(source, kind, external_id))")
    for key, title in events:
        con.execute("INSERT INTO facts (source, kind, external_id, ts, title, body, data)"
                    " VALUES ('umd_events','event',?,?,?,?,?)", (key, TS, title, "", "{}"))
    for key, v in verdicts.items():
        con.execute("INSERT INTO facts (source, kind, external_id, data) VALUES (?,?,?,?)",
                    (umd_review.SOURCE, umd_review.KIND, key, json.dumps(v)))
    return con


def verdict(title, keep, criteria=OLD, **extra):
    return {"keep": keep, "reason": "r", "v": umd_review.VERSION,
            "hash": umd_review.content_hash(title, TS, {}, ""),
            **({"criteria": criteria} if criteria else {}), **extra}


class Current(unittest.TestCase):
    def test_a_criteria_change_makes_a_verdict_stale_for_the_review(self):
        v = verdict("Anime Club GBM", True)
        h = v["hash"]
        self.assertTrue(umd_review.current(v, h, OLD))
        self.assertFalse(umd_review.current(v, h, NEW))
        self.assertTrue(umd_review.current(v, h))              # the calendar pass: content only

    def test_a_verdict_from_before_criteria_hashes_is_stale(self):
        v = verdict("Anime Club GBM", True, criteria=None)
        self.assertFalse(umd_review.current(v, v["hash"], NEW))

    def test_the_hash_follows_the_text_not_whitespace(self):
        self.assertEqual(umd_review.criteria_hash("a b\n"), umd_review.criteria_hash("  a b"))
        self.assertNotEqual(umd_review.criteria_hash("a b"), umd_review.criteria_hash("a c"))


class Criteria(unittest.TestCase):
    """Whichever source criteria() used, its text is what gets hashed."""

    def test_config_then_preferences(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(config, "LEDGER", pathlib.Path(d)), \
                mock.patch.object(config, "get", side_effect=lambda k, default=None:
                                  "No club GBMs." if k == "umd.review_criteria" else default):
            from_config = cr.criteria()
            self.assertIn("No club GBMs.", from_config)
            (pathlib.Path(d) / "identity").mkdir()
            (pathlib.Path(d) / "identity" / "preferences.md").write_text(
                "# Prefs\n\n## Campus events calendar review\n\nOnly talks.\n\n## Other\n\nx\n")
            from_prefs = cr.criteria()
        self.assertEqual(from_prefs, "## Campus events calendar review\n\nOnly talks.")
        self.assertNotEqual(umd_review.criteria_hash(from_config), umd_review.criteria_hash(from_prefs))


class Gather(unittest.TestCase):
    def test_everything_upcoming_is_judged_again_after_a_criteria_edit(self):
        con = _db([("terplink:1", "Anime Club GBM"), ("terplink:2", "Career Fair")],
                  {"terplink:1": verdict("Anime Club GBM", True),
                   "terplink:2": verdict("Career Fair", True)})
        todo, _ = cr.gather(con, [], OLD)
        self.assertEqual(todo, [])
        todo, _ = cr.gather(con, [], NEW)
        self.assertEqual(sorted(e["key"] for e in todo), ["terplink:1", "terplink:2"])


class Review(unittest.TestCase):
    rules = "## Campus events calendar review\n\nNo club general body meetings."

    def run_review(self, con, live, answers):
        todo, facts = cr.gather(con, live, umd_review.criteria_hash(self.rules))
        result = SimpleNamespace(ok=True, model="m", error=None, json=lambda: {"verdicts": answers})
        with mock.patch.object(cr.think, "think", return_value=result), \
                mock.patch.object(cr.db, "put_fact", side_effect=self.put):
            return cr.review(con, [TOMORROW], todo, live, facts, self.rules, None)

    def put(self, con, source, kind, *, external_id, ts=None, title=None, data=None, **_):
        con.execute("INSERT INTO facts (source, kind, external_id, ts, title, data) VALUES (?,?,?,?,?,?)"
                    " ON CONFLICT(source, kind, external_id) DO UPDATE SET data=excluded.data",
                    (source, kind, external_id, ts, title, json.dumps(data)))

    def test_new_verdicts_carry_the_criteria_and_count_what_leaves_the_calendar(self):
        con = _db([("terplink:1", "Anime Club GBM"),        # on calendar, kept -> drop: counts
                   ("terplink:2", "Chess Club GBM"),        # on calendar, dropped -> drop: no
                   ("terplink:3", "Robotics GBM"),          # new, not on calendar -> drop: no
                   ("terplink:4", "Career Fair")],          # on calendar, kept -> keep: no
                  {"terplink:1": verdict("Anime Club GBM", True),
                   "terplink:2": verdict("Chess Club GBM", False),
                   "terplink:4": verdict("Career Fair", True)})
        live = [{"syncKey": k, "start": TS, "summary": t, "description": ""}
                for k, t in (("terplink:1", "Anime Club GBM"), ("terplink:2", "Chess Club GBM"),
                             ("terplink:4", "Career Fair"))]
        # every upcoming listing is put to the model again, with the new criteria
        todo, _ = cr.gather(con, live, umd_review.criteria_hash(self.rules))
        self.assertEqual(len(todo), 4)
        order = sorted(todo, key=lambda e: e["ts"])
        ids = {e["key"]: f"N{i}" for i, e in enumerate(order)}
        keep = {"terplink:1": False, "terplink:2": False, "terplink:3": False, "terplink:4": True}
        answers = [{"id": ids[k], "keep": keep[k], "duplicate_of": "", "reason": "gbm"} for k in keep]
        judged, dropped = self.run_review(con, live, answers)
        self.assertEqual((judged, dropped), (4, 1))
        stored = umd_review.verdicts(con)
        for k in keep:
            self.assertEqual(stored[k]["criteria"], umd_review.criteria_hash(self.rules))
            self.assertEqual(stored[k]["keep"], keep[k])
        todo, _ = cr.gather(con, live, umd_review.criteria_hash(self.rules))
        self.assertEqual(todo, [])                     # current again: no second model call


class Allowance(unittest.TestCase):
    def test_the_review_hands_the_calendar_pass_a_cap_sized_to_its_backlog(self):
        with mock.patch.object(cr.subprocess, "run") as run:
            cr.apply_calendar(0)
            cr.apply_calendar(500)
        plain, lifted = (c.args[0] for c in run.call_args_list)
        self.assertEqual(plain[-2:], ["collect", "campus_calendar"])
        self.assertEqual(lifted[-4:], ["collect", "campus_calendar", "--max-purges",
                                       str(umd_review.MAX_PURGES_PER_PASS + 500)])

    def test_the_cap_still_refuses_anything_beyond_it(self):
        cap = umd_review.purge_cap(500)

        def ops(n):
            return [("purge", f"terplink:{i}", {"summary": "x", "start": TS}, None, "review: gbm")
                    for i in range(n)]
        self.assertEqual(len(umd_pim.guard(ops(cap), max_cancels=15, max_purges=cap)), cap)
        self.assertEqual(umd_pim.guard(ops(cap + 1), max_cancels=15, max_purges=cap), [])
        self.assertEqual(umd_pim.guard(ops(61), max_cancels=15,
                                       max_purges=cc.MAX_PURGES_PER_PASS), [])   # default unchanged

    def test_newly_dropped(self):
        self.assertTrue(umd_review.newly_dropped({"keep": True}, False))
        self.assertTrue(umd_review.newly_dropped(None, False))
        self.assertFalse(umd_review.newly_dropped({"keep": False}, False))
        self.assertFalse(umd_review.newly_dropped({"keep": True}, True))


class CalendarPass(unittest.TestCase):
    def test_an_old_criteria_verdict_still_applies_until_re_judged(self):
        # A criteria edit alone must not put back or hold events before the
        # review has answered: the calendar keeps the verdict it has.
        con = _db([("terplink:2", "Chess Club GBM"), ("terplink:4", "Career Fair")],
                  {"terplink:2": verdict("Chess Club GBM", False, criteria=None),
                   "terplink:4": verdict("Career Fair", True, criteria=None)})
        lo = dt.datetime.combine(dt.date.today(), dt.time.min, tzinfo=dt.timezone.utc)
        want, _, ignored, held = cc.desired_events(con, lo, lo + dt.timedelta(days=30),
                                                   {"terplink:4"}, True)
        self.assertIn("terplink:4", want)
        self.assertIn("terplink:2", ignored)
        self.assertEqual(held, 0)


if __name__ == "__main__":
    unittest.main()
