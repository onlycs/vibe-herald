"""A small Matrix homeserver for tests: enough of the client-server API for two
real matrix-nio clients to log in, upload and claim Olm keys, exchange
to-device messages, share Megolm sessions, send encrypted room events and
encrypted media, and upload cross-signing keys and signatures.

It keeps everything in memory and is deliberately simple: one global event
stream (a sync token is a position in it), no federation, no power levels.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeHomeserver:
    def __init__(self, server_name: str = "example.org"):
        self.name = server_name
        self.lock = threading.RLock()
        self.passwords: dict[str, str] = {}
        self.tokens: dict[str, tuple[str, str]] = {}         # token -> (user, device)
        self.device_keys: dict[str, dict[str, dict]] = {}    # user -> device -> keys
        self.otks: dict[tuple[str, str], dict[str, dict]] = {}
        self.fallback: dict[tuple[str, str], dict[str, dict]] = {}
        self.cross: dict[str, dict[str, dict]] = {}          # user -> {master, self_signing, user_signing}
        self.to_device: dict[tuple[str, str], list[dict]] = {}
        self.rooms: dict[str, dict] = {}
        self.stream: list[tuple[int, str, dict]] = []        # (pos, room, event)
        self.pos = 0
        self.changed: list[tuple[int, str]] = []
        self.media: dict[str, bytes] = {}
        self.mas = False                                      # answer UIA like matrix.org's MAS
        self.requests: list[tuple[str, str, dict]] = []
        self.login_count = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def reply(self, status, obj=None, raw: bytes | None = None, ctype="application/json"):
                body = raw if raw is not None else json.dumps(obj if obj is not None else {}).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self):
                n = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(n) if n else b""
                return data

            def handle_any(self, method):
                url = urllib.parse.urlsplit(self.path)
                path = urllib.parse.unquote(url.path)
                query = dict(urllib.parse.parse_qsl(url.query))
                raw = self.body()
                try:
                    data = json.loads(raw) if raw and "json" in (self.headers.get("Content-Type") or "json") else {}
                except ValueError:
                    data = {}
                fake.requests.append((method, path, data if isinstance(data, dict) else {}))
                auth = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                who = fake.tokens.get(auth) or fake.tokens.get(query.get("access_token", ""))
                status, obj, blob = fake.route(method, path, query, data, raw, who)
                if blob is not None:
                    return self.reply(status, raw=blob, ctype="application/octet-stream")
                return self.reply(status, obj)

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

            def do_PUT(self):
                self.handle_any("PUT")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()

    def add_user(self, user: str, password: str) -> None:
        self.passwords[user] = password

    # -- the event stream ----------------------------------------------------

    def _emit(self, room: str, event: dict) -> dict:
        with self.lock:
            self.pos += 1
            event = {"event_id": f"$e{self.pos}", "origin_server_ts": int(time.time() * 1000),
                     "room_id": room, **event}
            self.stream.append((self.pos, room, event))
            r = self.rooms[room]
            if "state_key" in event:
                r["state"][(event["type"], event["state_key"])] = event
                if event["type"] == "m.room.member":
                    r["members"][event["state_key"]] = event["content"]["membership"]
            return event

    def _device_changed(self, user: str) -> None:
        with self.lock:
            self.pos += 1
            self.changed.append((self.pos, user))

    # -- routing -------------------------------------------------------------

    def route(self, method, path, query, data, raw, who):  # noqa: C901 -- a router
        p = path
        if p == "/_matrix/client/v3/login" and method == "POST":
            ident = (data.get("identifier") or {}).get("user") or data.get("user")
            user = ident if ident and ident.startswith("@") else f"@{ident}:{self.name}"
            if self.passwords.get(user) != data.get("password"):
                return 403, {"errcode": "M_FORBIDDEN"}, None
            device = data.get("device_id") or "DEV" + uuid.uuid4().hex[:6].upper()
            token = "tok_" + uuid.uuid4().hex
            self.tokens[token] = (user, device)
            self.login_count += 1
            return 200, {"user_id": user, "device_id": device, "access_token": token}, None
        if who is None:
            return 401, {"errcode": "M_UNKNOWN_TOKEN"}, None
        user, device = who
        if p == "/_matrix/client/v3/account/whoami":
            return 200, {"user_id": user, "device_id": device}, None
        if p == "/_matrix/client/v3/keys/upload":
            if data.get("device_keys"):
                self.device_keys.setdefault(user, {})[device] = data["device_keys"]
                self._device_changed(user)
            self.otks.setdefault((user, device), {}).update(data.get("one_time_keys") or {})
            self.fallback.setdefault((user, device), {}).update(data.get("fallback_keys") or {})
            counts = {}
            for k in self.otks[(user, device)]:
                alg = k.split(":")[0]
                counts[alg] = counts.get(alg, 0) + 1
            return 200, {"one_time_key_counts": counts}, None
        if p == "/_matrix/client/v3/keys/query":
            out = {"device_keys": {}, "master_keys": {}, "self_signing_keys": {}, "user_signing_keys": {},
                   "failures": {}}
            for u in data.get("device_keys") or {}:
                out["device_keys"][u] = self.device_keys.get(u, {})
                cs = self.cross.get(u) or {}
                if "master" in cs:
                    out["master_keys"][u] = cs["master"]
                if "self_signing" in cs:
                    out["self_signing_keys"][u] = cs["self_signing"]
                if "user_signing" in cs and u == user:
                    out["user_signing_keys"][u] = cs["user_signing"]
            return 200, out, None
        if p == "/_matrix/client/v3/keys/claim":
            out = {}
            for u, devs in (data.get("one_time_keys") or {}).items():
                for d, _alg in devs.items():
                    pool = self.otks.get((u, d)) or {}
                    if pool:
                        kid = next(iter(pool))
                        out.setdefault(u, {})[d] = {kid: pool.pop(kid)}
                    elif self.fallback.get((u, d)):
                        kid, key = next(iter(self.fallback[(u, d)].items()))
                        out.setdefault(u, {})[d] = {kid: key}
            return 200, {"one_time_keys": out, "failures": {}}, None
        m = re.fullmatch(r"/_matrix/client/v3/sendToDevice/([^/]+)/([^/]+)", p)
        if m:
            with self.lock:
                self.pos += 1    # like a real server: to-device traffic moves the sync token
            for u, devs in (data.get("messages") or {}).items():
                targets = self.device_keys.get(u, {}).keys() if "*" in devs else devs.keys()
                for d in targets:
                    content = devs.get(d, devs.get("*"))
                    self.to_device.setdefault((u, d), []).append(
                        {"type": m[1], "sender": user, "content": content})
            return 200, {}, None
        if p == "/_matrix/client/v3/keys/device_signing/upload":
            if self.cross.get(user, {}).get("master") or True:
                auth = data.get("auth")
                first = not self.cross.get(user)
                if self.mas and not first:
                    return 401, {"session": "s1", "flows": [{"stages": ["org.matrix.cross_signing_reset"]}],
                                 "params": {"org.matrix.cross_signing_reset": {
                                     "url": "https://account.example.org/reset"}}}, None
                if not self.mas and (not auth or auth.get("password") != self.passwords.get(user)):
                    return 401, {"session": "s1", "flows": [{"stages": ["m.login.password"]}],
                                 "params": {}}, None
            self.cross[user] = {"master": data["master_key"], "self_signing": data["self_signing_key"],
                                "user_signing": data["user_signing_key"]}
            self._device_changed(user)
            return 200, {}, None
        if p == "/_matrix/client/v3/keys/signatures/upload":
            for u, objs in data.items():
                for kid, obj in objs.items():
                    target = self.device_keys.get(u, {}).get(kid)
                    if target is None and (self.cross.get(u, {}).get("master") or {}).get("keys", {}).get(f"ed25519:{kid}"):
                        target = self.cross[u]["master"]
                    if target is None:
                        continue
                    for su, sigs in (obj.get("signatures") or {}).items():
                        target.setdefault("signatures", {}).setdefault(su, {}).update(sigs)
                self._device_changed(u)
            return 200, {"failures": {}}, None
        if p == "/_matrix/client/v3/createRoom":
            room = f"!r{uuid.uuid4().hex[:8]}:{self.name}"
            self.rooms[room] = {"state": {}, "members": {}, "name": data.get("name")}
            self._emit(room, {"type": "m.room.create", "state_key": "", "sender": user,
                              "content": {"creator": user}})
            self._emit(room, {"type": "m.room.member", "state_key": user, "sender": user,
                              "content": {"membership": "join"}})
            for ev in data.get("initial_state") or []:
                self._emit(room, {"type": ev["type"], "state_key": ev.get("state_key", ""),
                                  "sender": user, "content": ev["content"]})
            if data.get("name"):
                self._emit(room, {"type": "m.room.name", "state_key": "", "sender": user,
                                  "content": {"name": data["name"]}})
            for inv in data.get("invite") or []:
                self._emit(room, {"type": "m.room.member", "state_key": inv, "sender": user,
                                  "content": {"membership": "invite"}})
            return 200, {"room_id": room}, None
        m = re.fullmatch(r"/_matrix/client/v3/(?:join|rooms/([^/]+)/join)/?([^/]*)", p)
        if m and method == "POST":
            room = m[1] or m[2]
            self._emit(room, {"type": "m.room.member", "state_key": user, "sender": user,
                              "content": {"membership": "join"}})
            return 200, {"room_id": room}, None
        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/send/([^/]+)/([^/]+)", p)
        if m:
            ev = self._emit(m[1], {"type": m[2], "sender": user, "content": data,
                                   "unsigned": {"transaction_id": m[3]}})
            return 200, {"event_id": ev["event_id"]}, None
        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/state/([^/]+)/?(.*)", p)
        if m and method == "PUT":
            ev = self._emit(m[1], {"type": m[2], "state_key": m[3], "sender": user, "content": data})
            return 200, {"event_id": ev["event_id"]}, None
        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/joined_members", p)
        if m:
            r = self.rooms[m[1]]
            return 200, {"joined": {u: {} for u, s in r["members"].items() if s == "join"}}, None
        m = re.fullmatch(r"/_matrix/client/v3/rooms/([^/]+)/(typing|redact)/.*", p)
        if m:
            return 200, ({"event_id": "$redaction"} if m[2] == "redact" else {}), None
        if p == "/_matrix/media/v3/upload":
            mid = uuid.uuid4().hex[:10]
            self.media[mid] = raw
            return 200, {"content_uri": f"mxc://{self.name}/{mid}"}, None
        m = re.fullmatch(r"/_matrix/(?:client/v1|media/v3)/media/download/([^/]+)/([^/]+)(?:/.*)?", p) or \
            re.fullmatch(r"/_matrix/media/v3/download/([^/]+)/([^/]+)(?:/.*)?", p)
        if m:
            if m[2] not in self.media:
                return 404, {"errcode": "M_NOT_FOUND"}, None
            return 200, None, self.media[m[2]]
        if p == "/_matrix/client/v3/sync":
            return 200, self.sync(user, device, query), None
        if p.startswith("/_matrix/client/v3/user/") and "/filter" in p:
            return 200, {"filter_id": "1"}, None
        return 404, {"errcode": "M_UNRECOGNIZED", "error": p}, None

    def sync(self, user, device, query):
        timeout = int(query.get("timeout") or 0) / 1000
        since = int(query.get("since") or 0)
        full = query.get("full_state") == "true" or since == 0
        deadline = time.time() + min(timeout, 2)
        while True:
            with self.lock:
                fresh = [e for e in self.stream if e[0] > since]
                td = self.to_device.get((user, device)) or []
                changed = [u for pos, u in self.changed if pos > since]
                if fresh or td or changed or time.time() >= deadline:
                    break
            time.sleep(0.05)
        with self.lock:
            self.to_device[(user, device)] = []
            join, invite = {}, {}
            for room, r in self.rooms.items():
                membership = r["members"].get(user)
                if membership == "join":
                    timeline = [e for pos, rm, e in self.stream if rm == room and pos > since][-50:]
                    state = list(r["state"].values()) if full else []
                    if timeline or state:
                        join[room] = {"timeline": {"events": timeline, "limited": False,
                                                   "prev_batch": str(since)},
                                      "state": {"events": state}, "ephemeral": {"events": []},
                                      "account_data": {"events": []},
                                      "summary": {}, "unread_notifications": {}}
                elif membership == "invite":
                    invite[room] = {"invite_state": {"events": list(r["state"].values())}}
            otk = {}
            for k in self.otks.get((user, device), {}):
                alg = k.split(":")[0]
                otk[alg] = otk.get(alg, 0) + 1
            return {"next_batch": str(self.pos), "rooms": {"join": join, "invite": invite, "leave": {}},
                    "to_device": {"events": td},
                    "device_lists": {"changed": sorted(set(changed)), "left": []},
                    "device_one_time_keys_count": otk, "presence": {"events": []},
                    "account_data": {"events": []}}
