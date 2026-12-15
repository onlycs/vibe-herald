"""Office VM egress alerts (lib/herald/egress.py): Squid's native access log
over TCP, only TCP_DENIED lines, one alert per host per day after a burst
window, a daily cap with one summary, the ledger, 7 days of denied lines, and
a listener that ignores junk and caps line length and rate."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import socket
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT))

from herald import config, db, egress  # noqa: E402

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 15, 12, 0, tzinfo=UTC).timestamp()


def squid(action="TCP_DENIED/403", method="CONNECT", url="example.com:443", t=T0, client="10.42.0.7"):
    """One line as Squid's `squid` logformat writes it."""
    return f"{t:.3f}      0 {client} {action} 3940 {method} {url} - HIER_NONE/- text/html"


class Parse(unittest.TestCase):
    def test_native_lines(self):
        e = egress.parse(squid())
        self.assertEqual((e["host"], e["port"], e["method"], e["action"], e["code"]),
                         ("example.com", 443, "CONNECT", "TCP_DENIED", 403))
        e = egress.parse(squid(method="GET", url="http://Update.Example.org./x?y=1"))
        self.assertEqual((e["host"], e["port"]), ("update.example.org", None))
        e = egress.parse(squid(url="[2001:db8::1]:443"))
        self.assertEqual(e["host"], "2001:db8::1")
        e = egress.parse(squid(action="TCP_DENIED/0", method="POST", url="https://10.0.0.5:8443/a"))
        self.assertEqual((e["host"], e["port"], e["code"]), ("10.0.0.5", 8443, 0))

    def test_junk_is_ignored(self):
        for line in ("", "hello", "GET / HTTP/1.1", squid().replace(f"{T0:.3f}", "yesterday"),
                     squid(url="error:invalid-request"), squid(url="bad host:443"),
                     squid(url="a" * 300 + ".com:443"), "x " * 3000, squid(action="lower/403"),
                     squid(url="example.com:99999")):
            self.assertIsNone(egress.parse(line), line[:60])

    def test_only_denied_lines_count(self):
        self.assertTrue(egress.denied(egress.parse(squid())))
        self.assertTrue(egress.denied(egress.parse(squid(action="TCP_DENIED_REPLY/403"))))
        for action in ("TCP_TUNNEL/200", "TCP_MISS/200", "NONE_NONE/400"):
            self.assertFalse(egress.denied(egress.parse(squid(action=action))))


class Alerts(unittest.TestCase):
    def setUp(self):
        self.sent: list[str] = []
        self.t = egress.Tracker(send=self.sent.append, daily_cap=3, tz=UTC)
        with db.session() as con:
            con.execute("DELETE FROM facts WHERE source=?", (egress.SOURCE,))
        for p in egress.raw_dir().glob("*.log") if egress.raw_dir().exists() else ():
            p.unlink()

    def deny(self, host, at, method="CONNECT"):
        line = squid(method=method, url=f"{host}:443" if method == "CONNECT" else f"http://{host}/", t=at)
        self.t.observe(egress.parse(line), line, now=at)

    def test_a_burst_is_one_alert_with_its_count(self):
        for s in (0, 5, 40):
            self.deny("telemetry.example.com", T0 + s)
        self.assertEqual(self.t.tick(T0 + 30), [])              # still in the window
        out = self.t.tick(T0 + 61)
        self.assertEqual(out, ["Office VM was refused: telemetry.example.com (CONNECT, 3 times in 40 s)"])
        self.deny("telemetry.example.com", T0 + 300)            # same host, same day: no alert
        self.assertEqual(self.t.tick(T0 + 400), [])
        self.assertEqual(self.sent, out)
        self.t.flush(T0 + 400, force=True)
        with db.session() as con:
            rows = egress.recent(con, 3650)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["host"], rows[0]["count"], rows[0]["alerted"]),
                         ("telemetry.example.com", 4, True))

    def test_a_single_refusal_says_once(self):
        self.deny("a.example", T0, method="GET")
        self.assertEqual(self.t.tick(T0 + 61), ["Office VM was refused: a.example (GET, once)"])

    def test_the_daily_cap_then_one_summary(self):
        for i in range(6):
            self.deny(f"h{i}.example", T0 + i)
        out = self.t.tick(T0 + 70)
        self.assertEqual(len(out), 3)
        self.assertEqual(self.t.tick(T0 + 70 + egress.SUMMARY_DELAY - 1), [])
        self.deny("h6.example", T0 + 200)
        self.t.tick(T0 + 270)
        summary = self.t.tick(T0 + 70 + egress.SUMMARY_DELAY)
        self.assertEqual(len(summary), 1)
        self.assertIn("4 more hosts today", summary[0])
        self.assertIn("h3.example", summary[0])
        self.deny("h7.example", T0 + 2000)
        self.assertEqual(self.t.tick(T0 + 5000), [])            # nothing more that day
        self.assertEqual(len(self.sent), 4)

    def test_a_new_day_starts_over(self):
        self.deny("x.example", T0)
        self.t.tick(T0 + 61)
        tomorrow = T0 + 86400
        self.deny("x.example", tomorrow)
        self.assertEqual(len(self.t.tick(tomorrow + 61)), 1)

    def test_a_restart_does_not_alert_twice(self):
        self.deny("x.example", T0)
        self.t.tick(T0 + 61)
        self.t.flush(T0 + 61, force=True)
        again = egress.Tracker(send=self.sent.append, daily_cap=3, tz=UTC)
        line = squid(url="x.example:443", t=T0 + 100)
        again.observe(egress.parse(line), line, now=T0 + 100)
        self.assertEqual(again.tick(T0 + 200), [])
        self.assertEqual(again.hosts["x.example"]["count"], 2)

    def test_denied_lines_are_kept_for_seven_days(self):
        for d in range(9):
            at = T0 + d * 86400
            self.deny("x.example", at)
            self.t.tick(at + 61)
            self.t.flush(at + 61, force=True)
        days = sorted(p.name for p in egress.raw_dir().glob("denied-*.log"))
        self.assertEqual(len(days), 7)
        self.assertEqual(days[-1], "denied-2026-12-23.log")
        self.assertIn("x.example:443", (egress.raw_dir() / days[-1]).read_text())


class Listener(unittest.TestCase):
    """A fake Squid connecting to the real listener."""

    def setUp(self):
        self.sent: list[str] = []
        self.tracker = egress.Tracker(send=self.sent.append, daily_cap=10, window=0.3, tz=UTC)
        self.ready, self.stop = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=egress.serve, daemon=True, kwargs=dict(
            tracker=self.tracker, port=0, host="127.0.0.1", ready=self.ready, stop=self.stop))
        self.thread.start()
        self.assertTrue(self.ready.wait(5))
        self.addCleanup(self.stop.set)

    def stream(self, payload: bytes):
        with socket.create_connection(("127.0.0.1", self.ready.port), timeout=5) as s:
            s.sendall(payload)

    def wait(self, cond, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not cond():
            time.sleep(0.05)
        return cond()

    def test_squid_stream_to_signal(self):
        now = time.time()
        lines = [squid(t=now, url="evil.example:443"),
                 squid(t=now, action="TCP_TUNNEL/200", url="allowed.example:443"),   # allowed: ignored
                 "garbage that is not a squid line",
                 "x" * 10000,                                                       # over-long: ignored
                 squid(t=now, url="evil.example:443"),
                 squid(t=now, method="GET", url="http://update.example.net/kb")]
        self.stream(("\n".join(lines) + "\n").encode())
        self.assertTrue(self.wait(lambda: len(self.sent) == 2), self.sent)
        self.assertEqual(sorted(self.sent), [
            "Office VM was refused: evil.example (CONNECT, 2 times in 1 s)",
            "Office VM was refused: update.example.net (GET, once)"])
        self.assertNotIn("allowed.example", self.tracker.hosts)

    def test_the_rate_is_capped(self):
        limit = egress.RateLimit(per_second=5)
        got = sum(limit.take(now=100.0) for _ in range(50))
        self.assertEqual(got, 5)
        self.assertEqual(limit.dropped, 45)
        self.assertTrue(limit.take(now=101.0))


class Wiring(unittest.TestCase):
    def test_supervised_job_and_defaults(self):
        from setup import services
        jobs = services.egress_jobs()
        self.assertEqual(list(jobs), ["com.herald.egress"])
        self.assertTrue(jobs["com.herald.egress"]["ProgramArguments"][-1].endswith("bin/herald-egress"))
        s = egress.settings()
        self.assertEqual((s["enabled"], s["port"], s["daily_cap"]), (True, 8796, 10))
        real = config.get
        with mock.patch.object(config, "get", side_effect=lambda k, d=None:
                               False if k == "egress_alerts.enabled" else real(k, d)):
            self.assertEqual(services.egress_jobs(), {})
            self.assertEqual(egress.serve(), 0)                   # disabled: does not listen

    def test_the_port_is_not_shared(self):
        used = {config.get("mcp.port", 8790), 8791, 8792, 8793, 8794, config.get("debug.port"), 8799}
        self.assertNotIn(egress.PORT, used)


if __name__ == "__main__":
    unittest.main()
