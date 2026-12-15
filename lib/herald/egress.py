"""Alerts when the Office Online Server VM is refused by its egress proxy.

drive/msoffice (a Windows VM running Office Online Server for Seafile) has no
direct internet: its only exit is an allowlisting Squid proxy,
drive/msoffice-egress. A refused request (TCP_DENIED) means either a
legitimate domain is missing from the allowlist or the VM is doing something
it should not, and both are worth a message. Herald cannot read other pods'
logs, so Squid ships its access log here (`access_log tcp://<herald>:8796
squid`, with an acl so only denied lines are sent).

`bin/herald-egress` listens on `egress_alerts.port` (8796) for that stream:
newline-delimited lines in Squid's native format

    time elapsed client action/code size method URL ident hierarchy/from type

There is no auth on the socket (a NetworkPolicy admits only the proxy pod), so
everything is treated as untrusted: a line that does not parse is ignored,
lines are capped in length, connections in number, and lines in rate. Only
lines whose action is TCP_DENIED (any status) count; allowed traffic is
neither alerted nor kept.

Per destination host per day: the first refusal opens a ~60 s window, and
one message goes out at its end with the count ("Office VM was refused:
example.com (CONNECT, 3 times in 40 s)"). Later refusals of that host the
same day only add to its count. At most `egress_alerts.daily_cap` (10) such
messages a day; hosts past that get one "and N more" message ten minutes
after the first of them, and nothing else that day.

The ledger keeps a fact per host per day (source `egress`, kind
`egress_denied`, external id `<date>:<host>`) with counts, methods, ports
and a few sample URLs, so `herald egress` (or a search) can say what the VM
tried to reach. The denied lines themselves are kept for 7 days under
`$HERALD_HOME/raw/egress/` for context.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import re
import socketserver
import sys
import threading
import time
import urllib.parse

from . import config, db

SOURCE = "egress"
KIND = "egress_denied"
STATE = "egress_state"
PORT = 8796
DAILY_CAP = 10
WINDOW = 60.0                 # seconds a burst is counted before its alert
SUMMARY_DELAY = 600.0         # seconds from the first over-the-cap host to the summary
KEEP_DAYS = 7
MAX_LINE = 4096
MAX_CONNECTIONS = 8
LINES_PER_SECOND = 200        # across all connections; beyond it lines are dropped
FLUSH_EVERY = 10.0
SAMPLES = 5

_HOST = re.compile(r"^(?=.{1,253}$)[a-z0-9_](?:[a-z0-9_-]{0,62})(?:\.[a-z0-9_](?:[a-z0-9_-]{0,62}))*$")
_PRINTABLE = re.compile(r"[^\x20-\x7e]")


def settings() -> dict:
    return {"enabled": bool(config.get("egress_alerts.enabled", True)),
            "port": int(config.get("egress_alerts.port", PORT) or PORT),
            "daily_cap": max(0, int(config.get("egress_alerts.daily_cap", DAILY_CAP) or 0)),
            "name": str(config.get("egress_alerts.name", "Office VM") or "Office VM"),
            "bind": str(config.get("egress_alerts.bind", "0.0.0.0") or "0.0.0.0")}


def _host_of(method: str, url: str) -> tuple[str, int | None] | None:
    """(host, port) a request was for, or None if it is not one."""
    if method == "CONNECT":
        # Squid logs a tunnel as host:port, always with the port.
        target = url
        if target.startswith("["):                       # [v6]:443
            end = target.find("]")
            if end < 0:
                return None
            host, rest = target[1:end], target[end + 1:]
            port = rest[1:] if rest.startswith(":") else ""
        else:
            host, _, port = target.rpartition(":") if target.count(":") == 1 else (target, "", "")
        try:
            port_n = int(port)
        except ValueError:
            return None
    elif "://" not in url:
        return None
    else:
        try:
            parts = urllib.parse.urlsplit(url)
            host, port_n = parts.hostname or "", parts.port
        except ValueError:
            return None
    host = host.strip().lower().rstrip(".")
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        if not _HOST.match(host):
            return None
    if port_n is not None and not 0 < port_n < 65536:
        return None
    return host, port_n


def parse(line: str) -> dict | None:
    """One line of Squid's native access log, or None if it is not one."""
    if not line or len(line) > MAX_LINE:
        return None
    f = line.split()
    if len(f) < 10:
        return None
    try:
        when = float(f[0])
        elapsed = int(f[1])
        size = int(f[4])
    except ValueError:
        return None
    action, _, code = f[3].partition("/")
    method, url = f[5], f[6]
    if not re.fullmatch(r"[A-Z][A-Z_]{0,30}", action) or not re.fullmatch(r"\d{1,3}", code or "x"):
        return None
    if not re.fullmatch(r"[A-Z_-]{1,20}", method):
        return None
    target = _host_of(method, url)
    if target is None:
        return None
    return {"time": when, "elapsed": elapsed, "client": f[2][:64], "action": action,
            "code": int(code), "size": size, "method": method, "url": url[:512],
            "host": target[0], "port": target[1]}


def denied(entry: dict | None) -> bool:
    return bool(entry) and entry["action"].startswith("TCP_DENIED")


def _clean(line: str) -> str:
    return _PRINTABLE.sub("?", line)[:MAX_LINE]


class Tracker:
    """Denied requests in, alerts out. `observe` and `tick` take the time, so
    tests drive it with a fake clock; `send` delivers one message."""

    def __init__(self, *, send, daily_cap: int = DAILY_CAP, name: str = "Office VM",
                 window: float = WINDOW, summary_delay: float = SUMMARY_DELAY, tz=None):
        self.send = send
        self.cap = daily_cap
        self.name = name
        self.window = window
        self.summary_delay = summary_delay
        self.tz = tz or config.tz()
        self.lock = threading.RLock()
        self.day: str | None = None
        self.hosts: dict[str, dict] = {}        # today's, by host
        self.alerts = 0                         # alerts sent today
        self.overflow: list[str] = []           # hosts past the cap today
        self.summary_at: float | None = None
        self.summary_sent = False
        self.dirty: set[str] = set()
        self.raw: list[str] = []
        self.last_flush = 0.0

    # -- state ---------------------------------------------------------------
    def _today(self, now: float) -> str:
        return dt.datetime.fromtimestamp(now, self.tz).date().isoformat()

    def _roll(self, now: float) -> None:
        day = self._today(now)
        if day == self.day:
            return
        if self.day is not None:
            self.flush(now, force=True)
        self.day = day
        self.hosts, self.alerts, self.overflow = {}, 0, []
        self.summary_at, self.summary_sent = None, False
        self._load(day)

    def _load(self, day: str) -> None:
        """Pick up today's counts after a restart, so nothing is alerted twice."""
        try:
            with db.session() as con:
                rows = con.execute("SELECT data FROM facts WHERE source=? AND kind=? AND external_id LIKE ?",
                                   (SOURCE, KIND, f"{day}:%")).fetchall()
                state = con.execute("SELECT data FROM facts WHERE source=? AND kind=? AND external_id=?",
                                    (SOURCE, STATE, day)).fetchone()
        except Exception as exc:  # noqa: BLE001 -- a fresh ledger, or none yet
            print(f"herald-egress: could not read today's state ({type(exc).__name__})", file=sys.stderr)
            return
        for r in rows:
            d = json.loads(r[0] or "{}")
            if d.get("host"):
                d["pending_until"] = None
                self.hosts[d["host"]] = d
        s = json.loads(state[0] or "{}") if state else {}
        self.alerts = int(s.get("alerts") or sum(1 for h in self.hosts.values() if h.get("alerted")))
        self.overflow = list(s.get("overflow") or [])
        self.summary_sent = bool(s.get("summary_sent"))

    # -- input ---------------------------------------------------------------
    def observe(self, entry: dict, line: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            self._roll(now)
            host = entry["host"]
            h = self.hosts.get(host)
            if h is None:
                h = self.hosts[host] = {
                    "host": host, "day": self.day, "count": 0, "methods": {}, "ports": [],
                    "codes": [], "samples": [], "first": now, "last": now, "client": entry["client"],
                    "alerted": False, "over_cap": False, "pending_until": now + self.window,
                    "burst": 0, "burst_first": now}
            h["count"] += 1
            h["last"] = now
            h["methods"][entry["method"]] = h["methods"].get(entry["method"], 0) + 1
            if entry["port"] and entry["port"] not in h["ports"] and len(h["ports"]) < 10:
                h["ports"].append(entry["port"])
            if entry["code"] not in h["codes"] and len(h["codes"]) < 5:
                h["codes"].append(entry["code"])
            if entry["url"] not in h["samples"] and len(h["samples"]) < SAMPLES:
                h["samples"].append(entry["url"])
            if h.get("pending_until"):
                h["burst"] += 1
            self.dirty.add(host)
            self.raw.append(_clean(line))

    # -- output --------------------------------------------------------------
    def _alert_text(self, h: dict) -> str:
        methods = ", ".join(m for m, _ in sorted(h["methods"].items(), key=lambda kv: -kv[1]))
        n = h["burst"]
        span = h["last"] - h["burst_first"]
        times = "once" if n == 1 else f"{n} times in {_duration(span)}"
        return f"{self.name} was refused: {h['host']} ({methods}, {times})"

    def tick(self, now: float | None = None) -> list[str]:
        """Send what is due. Returns the messages sent (for tests and logs)."""
        now = time.time() if now is None else now
        out: list[str] = []
        with self.lock:
            self._roll(now)
            for h in sorted(self.hosts.values(), key=lambda h: h["first"]):
                until = h.get("pending_until")
                if not until or now < until:
                    continue
                h["pending_until"] = None
                if self.alerts < self.cap:
                    out.append(self._alert_text(h))
                    h["alerted"] = True
                    self.alerts += 1
                else:
                    h["over_cap"] = True
                    if h["host"] not in self.overflow:
                        self.overflow.append(h["host"])
                    if self.summary_at is None and not self.summary_sent:
                        self.summary_at = now + self.summary_delay
                self.dirty.add(h["host"])
            if self.summary_at is not None and now >= self.summary_at and not self.summary_sent:
                n = len(self.overflow)
                names = ", ".join(self.overflow[:8]) + (", …" if n > 8 else "")
                out.append(f"{self.name} was also refused {n} more host{'s' if n != 1 else ''} today "
                           f"({names}). That is over the {self.cap}-alert daily limit, so no more "
                           f"alerts today; `herald egress` lists everything it tried.")
                self.summary_sent = True
                self.summary_at = None
                self.dirty.add("")
        for text in out:
            try:
                self.send(text)
            except Exception as exc:  # noqa: BLE001 -- the ledger still has it
                print(f"herald-egress: alert not sent ({type(exc).__name__}: {exc})", file=sys.stderr)
        self.flush(now, force=bool(out))
        return out

    def flush(self, now: float, *, force: bool = False) -> None:
        """Write changed hosts to the ledger and denied lines to the raw log."""
        if not force and now - self.last_flush < FLUSH_EVERY:
            return
        self.last_flush = now
        with self.lock:
            dirty, self.dirty = self.dirty, set()
            raw, self.raw = self.raw, []
            rows = [dict(self.hosts[k]) for k in dirty if k in self.hosts]
            state = {"alerts": self.alerts, "overflow": self.overflow[:200],
                     "summary_sent": self.summary_sent}
            day = self.day
        if dirty:
            try:
                with db.session() as con:
                    for h in rows:
                        h.pop("pending_until", None)
                        methods = ", ".join(sorted(h["methods"]))
                        db.put_fact(con, SOURCE, KIND, external_id=f"{day}:{h['host']}",
                                    ts=dt.datetime.fromtimestamp(h["first"], self.tz).isoformat(timespec="seconds"),
                                    title=f"{self.name} was refused: {h['host']}",
                                    body=(f"{self.name} (Office Online Server, drive/msoffice) tried to "
                                          f"reach {h['host']} through its egress proxy and was refused "
                                          f"{h['count']} time(s) on {day} ({methods}). Not on the "
                                          f"allowlist. Samples: " + " ".join(h["samples"])),
                                    data=h)
                    db.put_fact(con, SOURCE, STATE, external_id=day, ts=day, title="egress alert state",
                                data=state)
            except Exception as exc:  # noqa: BLE001 -- counts are kept in memory meanwhile
                print(f"herald-egress: ledger not updated ({type(exc).__name__}: {exc})", file=sys.stderr)
                with self.lock:
                    self.dirty |= dirty
        if raw:
            _keep_lines(raw, day, now)


def _duration(seconds: float) -> str:
    s = max(1, int(round(seconds)))
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    return f"{round(s / 3600)} h"


def raw_dir():
    return config.RAW / "egress"


def _keep_lines(lines: list[str], day: str, now: float) -> None:
    folder = raw_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / f"denied-{day}.log").open("a") as fh:
            fh.write("\n".join(lines) + "\n")
        cutoff = (dt.date.fromisoformat(day) - dt.timedelta(days=KEEP_DAYS - 1)).isoformat()
        for path in folder.glob("denied-*.log"):
            if path.stem[len("denied-"):] < cutoff:
                path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"herald-egress: denied lines not kept ({exc})", file=sys.stderr)


class RateLimit:
    """A token bucket shared by all connections."""

    def __init__(self, per_second: float = LINES_PER_SECOND, burst: float | None = None):
        self.rate = per_second
        self.cap = burst or per_second
        self.tokens = self.cap
        self.at = time.monotonic()
        self.lock = threading.Lock()
        self.dropped = 0

    def take(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self.lock:
            self.tokens = min(self.cap, self.tokens + max(0.0, now - self.at) * self.rate)
            self.at = now
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            self.dropped += 1
            return False


def handle_stream(stream, tracker: Tracker, limit: RateLimit) -> int:
    """Read one connection's lines until it closes. Returns lines accepted."""
    accepted = 0
    while True:
        raw = stream.readline(MAX_LINE + 1)
        if not raw:
            return accepted
        if len(raw) > MAX_LINE:
            # an over-long line: skip the rest of it
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(MAX_LINE + 1)
            continue
        if not limit.take():
            continue
        line = raw.decode("utf-8", "replace").strip()
        entry = parse(line)
        if denied(entry):
            tracker.observe(entry, line)
            accepted += 1


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(*, tracker: Tracker | None = None, port: int | None = None, host: str | None = None,
          ready: threading.Event | None = None, stop: threading.Event | None = None) -> int:
    s = settings()
    if not s["enabled"]:
        print("herald-egress: egress_alerts.enabled is false; not listening", file=sys.stderr)
        return 0
    if tracker is None:
        from . import notify  # noqa: PLC0415
        tracker = Tracker(send=lambda text: notify.send(text), daily_cap=s["daily_cap"], name=s["name"])
    limit = RateLimit()
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    class Handler(socketserver.StreamRequestHandler):
        timeout = 3600                     # an idle stream is dropped; Squid reconnects

        def handle(self):
            if not slots.acquire(blocking=False):
                return
            try:
                handle_stream(self.rfile, tracker, limit)
            except (OSError, ValueError):
                pass
            finally:
                slots.release()

    server = _Server((host or s["bind"], s["port"] if port is None else port), Handler)
    stop = stop or threading.Event()

    def ticker():
        while not stop.wait(1.0):
            try:
                tracker.tick()
            except Exception as exc:  # noqa: BLE001
                print(f"herald-egress: tick failed ({type(exc).__name__}: {exc})", file=sys.stderr)

    threading.Thread(target=ticker, daemon=True, name="egress-tick").start()
    threading.Thread(target=lambda: (stop.wait(), server.shutdown()), daemon=True).start()
    print(f"herald-egress: listening on {server.server_address[0]}:{server.server_address[1]}",
          file=sys.stderr, flush=True)
    if ready is not None:
        ready.port = server.server_address[1]
        ready.set()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        tracker.flush(time.time(), force=True)
    return 0


def recent(con, days: int = 7) -> list[dict]:
    """What the VM was refused, newest day first: [{day, host, count, methods, ...}]."""
    since = (dt.datetime.now(config.tz()).date() - dt.timedelta(days=max(1, days) - 1)).isoformat()
    out = []
    for r in con.execute("SELECT external_id, data FROM facts WHERE source=? AND kind=? AND external_id >= ? "
                         "ORDER BY external_id DESC", (SOURCE, KIND, since)):
        d = json.loads(r[1] or "{}")
        out.append(d)
    return out
