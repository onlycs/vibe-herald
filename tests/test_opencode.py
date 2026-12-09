"""The opencode engine (think._run_opencode) against a fake OpenCode server,
and Herald's MCP server (lib/herald/mcpserver.py) called directly.

The fake speaks just enough of the v2 API: sessions, prompt (steer), interrupt,
messages, model switch, instruction entries, runtime MCP registration and the
/api/event stream. Each prompt plays a short script of events.
"""

from __future__ import annotations

import json
import os
import pathlib
import queue
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import config, mcpserver, opencode, think  # noqa: E402


SAFEGUARD_ERROR = (
    "API Error: Opus 5.5's safeguards flagged this session as potentially violating our Usage "
    "Policy. Claude Code can't respond to your last message with Opus 5.5. Try rephrasing the "
    "request in a new session or change your model. request_id: req_011CabcDEF123456 "
    "Details: `[cyber]`")


class FakeOpenCode:
    def __init__(self):
        self.sessions: dict[str, dict] = {}
        self.listeners: list[queue.Queue] = []
        self.calls: list[tuple] = []
        self.mcp: dict = {}
        self.instructions: dict = {}
        self.lock = threading.Lock()
        self.interrupted = threading.Event()
        self.script = "answer"
        self.missing_location = False
        self.lazy_models = 0     # how many /api/model calls answer without claude-agent
        self.reply = "All done."
        self.n = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, status, obj=None):
                body = json.dumps(obj).encode() if obj is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"null")

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                fake.calls.append(("GET", path))
                if path == "/api/event":
                    q: queue.Queue = queue.Queue()
                    with fake.lock:
                        fake.listeners.append(q)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    try:
                        self.wfile.write(b'data: {"type":"server.connected","data":{}}\n\n')
                        self.wfile.flush()
                        while True:
                            try:
                                ev = q.get(timeout=0.2)
                            except queue.Empty:
                                self.wfile.write(b": heartbeat\n\n")
                                self.wfile.flush()
                                continue
                            if ev is None:
                                return
                            self.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    finally:
                        with fake.lock:
                            fake.listeners.remove(q)
                if fake.missing_location and "location%5Bdirectory%5D" in self.path:
                    return self._json(404, {"_tag": "LocationNotFoundError",
                                            "location": {"directory": "/srv/herald"},
                                            "message": "Location not found: /srv/herald"})
                if path == "/api/model" and fake.lazy_models > 0:
                    fake.lazy_models -= 1
                    return self._json(200, {"data": [{"id": "gpt", "providerID": "other", "name": "Other"}]})
                if path == "/api/model":
                    return self._json(200, {"data": [
                        {"id": "opus", "providerID": "claude-agent", "name": "Opus",
                         "variants": [{"id": "low"}, {"id": "max"}], "limit": {"context": 1000000},
                         "status": "active", "enabled": True},
                        {"id": "gpt", "providerID": "other", "name": "Other", "variants": []}]})
                parts = path.strip("/").split("/")
                if parts[:2] == ["api", "session"] and len(parts) == 3:
                    s = fake.sessions.get(parts[2])
                    return self._json(200, {"data": s["info"]}) if s else self._json(404, {"message": "not found"})
                if parts[:2] == ["api", "session"] and parts[3:] == ["message"]:
                    s = fake.sessions[parts[2]]
                    return self._json(200, {"data": list(reversed(s["messages"]))})
                return self._json(404, {})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                body = self._body()
                fake.calls.append(("POST", path, body))
                if fake.missing_location and path == "/api/session":
                    return self._json(404, {"_tag": "LocationNotFoundError",
                                            "location": {"directory": "/srv/herald"},
                                            "message": "Location not found: /srv/herald"})
                parts = path.strip("/").split("/")
                if path == "/api/session":
                    fake.n += 1
                    sid = f"ses_{fake.n}"
                    fake.sessions[sid] = {"info": {"id": sid, "model": body.get("model"),
                                                   "permissions": body.get("permissions"),
                                                   "location": body.get("location") or {},
                                                   "metadata": body.get("metadata") or {},
                                                   "time": {"created": 1}},
                                          "messages": []}
                    return self._json(200, {"data": fake.sessions[sid]["info"]})
                sid = parts[2]
                if parts[3:] == ["prompt"]:
                    fake.n += 1
                    mid = f"msg_{fake.n:04d}"
                    fake.sessions[sid]["messages"].append({"id": mid, "type": "user", "text": body["text"],
                                                           "time": {"created": fake.now_ms()}})
                    threading.Thread(target=fake.play, args=(sid, mid, body["text"]), daemon=True).start()
                    return self._json(200, {"data": {"id": mid, "delivery": body.get("delivery")}})
                if parts[3:] == ["interrupt"]:
                    fake.interrupted.set()
                    return self._json(200, {"interrupted": True})
                if parts[3:] == ["fork"]:
                    src = fake.sessions.get(sid)
                    if src is None:
                        return self._json(404, {"message": "not found"})
                    fake.n += 1
                    new = f"ses_{fake.n}"
                    info = json.loads(json.dumps(src["info"]))
                    info.update(id=new, parentID=sid, time={"created": fake.now_ms()})
                    fake.sessions[new] = {"info": info, "messages": json.loads(json.dumps(src["messages"])),
                                          "environment": dict(src.get("environment") or {})}
                    return self._json(200, {"data": info})
                if parts[3:] == ["model"]:
                    fake.sessions[sid]["info"]["model"] = body["model"]
                    return self._json(204)
                if parts[3:] == ["revert", "stage"]:
                    fake.sessions[sid]["info"]["revert"] = {"messageID": body["messageID"], "files": []}
                    return self._json(200, {"data": {"messageID": body["messageID"], "files": []}})
                if parts[3:] == ["revert", "commit"]:
                    staged = (fake.sessions[sid]["info"].pop("revert", None) or {}).get("messageID")
                    msgs = fake.sessions[sid]["messages"]
                    cut = next((i for i, m in enumerate(msgs) if m["id"] == staged), None)
                    if cut is not None:
                        del msgs[cut:]
                    return self._json(200)
                return self._json(404, {})

            def do_PATCH(self):
                path = self.path.split("?", 1)[0]
                body = self._body()
                fake.calls.append(("PATCH", path, body))
                sid = path.strip("/").split("/")[2]
                if sid not in fake.sessions:
                    return self._json(404, {"message": "not found"})
                for k in ("permissions", "title", "metadata"):
                    if k in body:
                        fake.sessions[sid]["info"][k] = body[k]
                return self._json(200, {"data": fake.sessions[sid]["info"]})

            def do_PUT(self):
                path = self.path.split("?", 1)[0]
                body = self._body()
                fake.calls.append(("PUT", path, body))
                parts = path.strip("/").split("/")
                if parts[:2] == ["api", "session"] and parts[3:] == ["environment"]:
                    fake.sessions[parts[2]]["environment"] = body["variables"]
                    return self._json(204)
                if fake.missing_location and "location%5Bdirectory%5D" in self.path:
                    return self._json(404, {"_tag": "LocationNotFoundError",
                                            "location": {"directory": "/srv/herald"},
                                            "message": "Location not found: /srv/herald"})
                if path.startswith("/api/experimental/mcp/"):
                    fake.mcp[path.rsplit("/", 1)[1]] = (body, self.path)
                elif "/instructions/entries/" in path:
                    fake.instructions[path] = body["value"]
                return self._json(204)

            def do_DELETE(self):
                path = self.path.split("?", 1)[0]
                fake.calls.append(("DELETE", path))
                fake.sessions.pop(path.rsplit("/", 1)[1], None)
                return self._json(204)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.running: dict[str, bool] = {}
        self.pending_steers: dict[str, list] = {}
        self.attempts: dict[str, list] = {}
        self.written: list = []
        self.pushed: list = []

    probe: list = []

    @staticmethod
    def _match(pattern: str, value: str) -> bool:
        """OpenCode's whole-value wildcards: * any run (incl /), ? one char;
        a shell pattern ending in ' *' also matches the bare command."""
        import fnmatch
        rx = fnmatch.translate(pattern).replace("(?s:", "(?s:", 1)
        if re.fullmatch(rx, value):
            return True
        return pattern.endswith(" *") and value == pattern[:-2]

    def _decide(self, rules, action, resource) -> str:
        effect = "ask"                                   # no rule: ask (here: not allowed)
        for r in rules or [{"action": "*", "resource": "*", "effect": "allow"}]:
            if self._match(r["action"], action) and self._match(r["resource"], resource):
                effect = r["effect"]
        return effect

    def permitted(self, info, tool, arg) -> bool:
        rules = info.get("permissions")
        where = (info.get("location") or {}).get("directory") or "/"
        if tool == "shell":
            if "$(" in arg or "`" in arg:                # the scanner cannot see inside
                return not any(r["action"] == "shell" and r["effect"] == "deny" for r in rules or [])
            subs = [x.strip() for x in re.split(r"\|\||&&|;|\||\n", arg) if x.strip()]
            return all(self._decide(rules, "shell", c) == "allow" for c in subs)
        if tool in ("read", "edit"):
            path = os.path.normpath(arg if arg.startswith("/") else os.path.join(where, arg))
            if not (path + "/").startswith(where.rstrip("/") + "/"):
                if self._decide(rules, "external_directory", os.path.dirname(path) + "/*") != "allow":
                    return False
            return self._decide(rules, tool, path) == "allow"
        return self._decide(rules, tool, "*") == "allow"

    def emit(self, sid, kind, **data):
        ev = {"type": kind, "data": {"sessionID": sid, **data}}
        with self.lock:
            for q in self.listeners:
                q.put(ev)

    @staticmethod
    def now_ms():
        return int(time.time() * 1000)

    def mark(self, sid, *, busy=None):
        """Session times as the real server keeps them (ms): busy when a turn
        starts, idle when it ends, updated on any activity."""
        t = self.sessions[sid]["info"].setdefault("time", {})
        now = self.now_ms()
        t["updated"] = now
        if busy is True:
            t["busy"] = now
        elif busy is False:
            t["idle"] = max(now, t.get("busy", 0) + 1)

    def add_assistant(self, sid, text, rate="allowed", tools=()):
        self.n += 1
        self.mark(sid)
        self.sessions[sid]["messages"].append({
            "id": f"msg_{self.n:04d}", "type": "assistant", "time": {"created": self.now_ms()},
            "content": [{"type": "tool", "name": name, "state": {"status": "completed", "input": {"command": cmd}}}
                        for name, cmd in tools] + ([{"type": "text", "text": text}] if text else []),
            "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 100, "write": 20}},
            "cost": 0.01, "native": {"rateLimit": {"status": rate}}})

    def play(self, sid, mid, text):
        with self.lock:
            busy = self.running.get(sid)
            if busy:
                self.pending_steers.setdefault(sid, []).append(text)
        self.emit(sid, "session.inbox.delivered", inboxID=mid)
        if busy:
            return
        self.running[sid] = True
        self.mark(sid, busy=True)
        self.emit(sid, "session.execution.started")
        script = self.script
        if "JSON" in text and "Reply again" in text:
            script = "json-fixed"
        if text.startswith(think._STOP_HOOK_FEEDBACK):
            script = "rewrite"
        if script in ("answer", "slow"):
            self.emit(sid, "session.tool.input.started", id="t1", name="herald_shell")
            self.emit(sid, "session.tool.called", id="t1", input={"command": "ls ledger"})
            time.sleep(0.6 if script == "slow" else 0.05)
            self.emit(sid, "session.tool.success", id="t1")
            self.emit(sid, "session.step.ended", finish="tool-calls")
            steers = self.pending_steers.pop(sid, [])
            reply = self.reply + ("".join(f" [{s}]" for s in steers))
            self.emit(sid, "session.text.ended", text=reply)
            self.add_assistant(sid, reply)
            self.emit(sid, "session.step.ended", finish="stop")
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.succeeded")
        elif script == "probe":
            # A model that tries every tool call in self.probe; the session's
            # ruleset decides each, as OpenCode does (see permitted()).
            info = self.sessions[sid]["info"]
            done = []
            for tool, arg in self.probe:
                ok = self.permitted(info, tool, arg)
                self.attempts.setdefault(sid, []).append((tool, arg, ok))
                if ok and tool == "edit":
                    self.written.append((sid, arg))
                if ok and tool == "shell" and arg.startswith("git push"):
                    self.pushed.append(sid)
                done.append((f"{tool}: {arg}", ok))
            first = next((m.get("text") for m in self.sessions[sid]["messages"] if m.get("type") == "user"), "")
            reply = f"The session began with: {first!r}."
            self.add_assistant(sid, reply, tools=[("shell", a) for a, _ in done])
            self.emit(sid, "session.text.ended", text=reply)
            self.emit(sid, "session.step.ended", finish="stop")
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.succeeded")
        elif script == "hang":
            self.emit(sid, "session.tool.called", id="t1", input={"command": "sleep 600"})
            self.add_assistant(sid, "Working on it.", tools=[("shell", "sleep 600")])
            self.interrupted.wait(10)
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.interrupted")
        elif script == "bad-json":
            self.add_assistant(sid, "Sure! Here it is: not json")
            self.emit(sid, "session.step.ended", finish="stop")
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.succeeded")
        elif script == "json-fixed":
            self.add_assistant(sid, '{"count": 3}')
            self.emit(sid, "session.step.ended", finish="stop")
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.succeeded")
        elif script == "rewrite":
            self.add_assistant(sid, "Plain rewrite.")
            self.emit(sid, "session.step.ended", finish="stop")
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.succeeded")
        elif script == "flagged" or (script == "flag-word" and "FLAGME" in text):
            # As the claude-agent provider reports it: an idle message with the
            # error, and a failed execution.
            self.n += 1
            self.mark(sid)
            self.sessions[sid]["messages"].append({
                "id": f"msg_{self.n:04d}", "type": "idle", "time": {"created": self.now_ms()},
                "error": {"type": "provider.unknown", "message": SAFEGUARD_ERROR}})
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.failed",
                      error={"type": "provider.unknown", "message": SAFEGUARD_ERROR})
        elif script == "flag-word":
            self.add_assistant(sid, self.reply)
            self.emit(sid, "session.text.ended", text=self.reply)
            self.emit(sid, "session.step.ended", finish="stop")
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.succeeded")
        elif script == "limited":
            self.add_assistant(sid, "", rate="rejected")
            self.emit(sid, "session.step.ended", finish="error",
                      native={"rateLimit": {"status": "rejected"}})
            self.running[sid] = False
            self.mark(sid, busy=False)
            self.emit(sid, "session.execution.failed", error={"message": "usage limit reached"})

    def close(self):
        with self.lock:
            for q in self.listeners:
                q.put(None)
        self.server.shutdown()


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOpenCode()
        self.addCleanup(self.fake.close)
        env = {"HERALD_OPENCODE_URL": self.fake.url, "OPENCODE_SERVER_PASSWORD": "pw",
               "HERALD_MCP_TOKEN": "tok", "HERALD_MCP_PRIVATE_TOKEN": "ptok",
               "HERALD_MCP_URL": "http://herald:8790/mcp", "HERALD_OPENCODE_LOCATION": "/srv/herald"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        real_get = config.get

        def get(path, default=None):
            if path == "engines.enabled":
                return ["opencode"]
            if path == "engines.default_engine":
                return "opencode"
            if path == "prose.mode":
                return "off"
            return real_get(path, default)

        for patcher in (mock.patch.object(config, "get", side_effect=get),
                        mock.patch.object(think, "_record"),
                        mock.patch.object(think, "_load_prose_hook", return_value=_PassHook())):
            patcher.start()
            self.addCleanup(patcher.stop)
        opencode._registered.clear()

    def run_think(self, prompt="hello", **kw):
        kw.setdefault("label", "test")
        kw.setdefault("engine", "opencode")
        kw.setdefault("idle_timeout", 20)
        kw.setdefault("timeout", 60)
        return think.think(prompt, **kw)

    def test_a_turn_creates_a_locked_down_session_and_streams_progress(self):
        seen = []
        r = self.run_think(on_progress=lambda p: seen.append((p.kind, p.text)), effort="max")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.text, "All done.")
        self.assertEqual(r.engine, "opencode")
        self.assertEqual(r.session_id, "ses_1")
        self.assertEqual(r.context_tokens, 130)
        self.assertEqual(r.context_window, 1000000)
        info = self.fake.sessions["ses_1"]["info"]
        self.assertEqual(info["model"], {"providerID": "claude-agent", "id": "opus", "variant": "max"})
        rules = info["permissions"]
        self.assertEqual(rules[0], {"action": "*", "resource": "*", "effect": "deny"})
        self.assertIn({"action": "herald_*", "resource": "*", "effect": "allow"}, rules)
        self.assertNotIn("shell", [r_["action"] for r_ in rules if r_["effect"] == "allow"])
        self.assertIn(("session", "ses_1"), seen)
        self.assertIn(("tool", "shell: ls ledger"), seen)
        self.assertIn(("text", "All done."), seen)
        body, raw_path = self.fake.mcp["herald"]
        self.assertEqual(body["config"]["url"], "http://herald:8790/mcp")
        self.assertEqual(body["config"]["headers"], {"Authorization": "Bearer tok"})
        self.assertIn("location%5Bdirectory%5D=%2Fsrv%2Fherald", raw_path)
        (instructions,) = self.fake.instructions.values()
        self.assertIn("herald_shell", instructions)

    def test_resume_reuses_the_session_and_switches_the_model(self):
        first = self.run_think()
        r = self.run_think(resume=first.session_id, model="claude-agent/sonnet")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.session_id, first.session_id)
        self.assertEqual(len(self.fake.sessions), 1)
        self.assertEqual(self.fake.sessions[first.session_id]["info"]["model"]["id"], "sonnet")

    def test_a_missing_session_reads_as_a_missing_transcript(self):
        r = self.run_think(resume="ses_gone")
        self.assertFalse(r.ok)
        self.assertRegex(r.error, r"(?i)no conversation found")

    def test_steer_lands_in_the_running_turn(self):
        self.fake.script = "slow"
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("r", self.run_think(cancel_key="k")))
        t.start()
        deadline = time.time() + 5
        while not think.current_progress("k") and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(think.steer("k", "also this"))
        t.join(10)
        self.assertTrue(out["r"].ok, out["r"].error)
        self.assertIn("[also this]", out["r"].text)
        self.assertFalse(think.steer("k", "too late"))

    def test_stop_interrupts_the_session(self):
        self.fake.script = "hang"
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("r", self.run_think(cancel_key="k2")))
        t.start()
        deadline = time.time() + 5
        while not think.current_progress("k2") and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(think.cancel("k2"))
        t.join(10)
        self.assertTrue(self.fake.interrupted.is_set())
        self.assertTrue(out["r"].cancelled)

    def test_structured_output_is_parsed_and_repaired_once(self):
        self.fake.script = "bad-json"
        r = self.run_think(json_schema={"type": "object", "properties": {"count": {"type": "integer"}}})
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.structured, {"count": 3})
        prompts = [c[2]["text"] for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/prompt")]
        self.assertIn("JSON Schema", prompts[0])
        self.assertEqual(len(prompts), 2)

    def test_a_rate_limit_is_reported_as_one(self):
        self.fake.script = "limited"
        r = self.run_think()
        self.assertFalse(r.ok)
        self.assertTrue(r.rate_limited)
        self.assertEqual(r.session_id, "ses_1")

    def test_the_prose_check_asks_for_one_rewrite(self):
        hook = _FlagOnceHook()
        seen = []
        with mock.patch.object(think, "_load_prose_hook", return_value=hook):
            r = self.run_think(on_progress=lambda p: seen.append(p.kind))
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.text, "Plain rewrite.")
        self.assertIn("retract", seen)
        self.assertEqual(hook.calls[-1].get("stop_hook_active"), True)

    def test_lean_calls_use_no_tools_and_leave_no_session(self):
        r = self.run_think(lean=True, cwd=tempfile.gettempdir())
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.fake.sessions, {})
        self.assertNotIn("herald", self.fake.mcp)

    def test_private_sessions_use_the_private_toolset_and_are_deleted(self):
        scratch = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(scratch, ignore_errors=True))
        with mock.patch.object(think, "_private_scratch", return_value=scratch):
            r = self.run_think()
        self.assertTrue(r.ok, r.error)
        rules = self.fake.sessions[r.session_id]["info"]["permissions"]
        self.assertIn({"action": "herald-private_*", "resource": "*", "effect": "allow"}, rules)
        self.assertNotIn({"action": "herald_*", "resource": "*", "effect": "allow"}, rules)
        self.assertEqual(self.fake.mcp["herald-private"][0]["config"]["url"], "http://herald:8790/mcp-private")
        self.assertEqual(think.forget_opencode_sessions(scratch), 1)
        self.assertEqual(self.fake.sessions, {})

    def test_a_missing_location_fails_the_turn_with_what_to_create(self):
        self.fake.missing_location = True
        r = self.run_think()
        self.assertFalse(r.ok)
        self.assertIn("create HERALD_OPENCODE_LOCATION (/srv/herald) on the OpenCode server", r.error)

    def test_models_come_from_the_server_catalog(self):
        rows = think.available_models("opencode")
        self.assertEqual([r["model"] for r in rows], ["claude-agent/opus"])
        self.assertEqual(rows[0]["efforts"], ["low", "max"])


class _PassHook:
    def decide(self, event):
        return True, ""


class _FlagOnceHook:
    def __init__(self):
        self.calls = []

    def decide(self, event):
        self.calls.append(event)
        if event.get("stop_hook_active") or event["last_assistant_message"] == "Plain rewrite.":
            return True, ""
        return False, "rewrite it"


class ModelRefTests(unittest.TestCase):
    def test_effort_maps_onto_variants(self):
        self.assertEqual(opencode.model_ref("claude-agent/opus", "ultra"),
                         {"providerID": "claude-agent", "id": "opus", "variant": "max"})
        self.assertEqual(opencode.model_ref("claude-agent/haiku", None),
                         {"providerID": "claude-agent", "id": "haiku"})
        self.assertEqual(opencode.model_ref("sonnet", "low")["providerID"], "claude-agent")

    def test_fork_defaults_select_opencode(self):
        defaults = json.loads((ROOT / "config" / "defaults.json").read_text())
        self.assertEqual(defaults["engines"]["default_engine"], "opencode")
        self.assertEqual(defaults["engines"]["enabled"], ["opencode"])


class McpServerTests(unittest.TestCase):
    def call(self, name, args, private=False):
        reply = mcpserver.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": args}}, private=private)
        result = reply["result"]
        return result["isError"], result["content"]

    def test_initialize_and_tool_lists(self):
        init = mcpserver.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        names = {t["name"] for t in mcpserver.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]}
        self.assertEqual(names, {"shell", "read", "write", "edit", "glob", "grep"})
        private = {t["name"] for t in mcpserver.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, private=True)["result"]["tools"]}
        self.assertNotIn("write", private)
        self.assertNotIn("edit", private)
        self.assertIsNone(mcpserver.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_shell_runs_in_the_checkout(self):
        err, content = self.call("shell", {"command": "pwd; echo hi"})
        self.assertFalse(err)
        self.assertIn(str(config.ROOT), content[0]["text"])
        self.assertIn("[exit 0]", content[0]["text"])

    def test_the_guard_runs_before_the_shell(self):
        err, content = self.call("shell", {"command": "git push --force origin main"})
        self.assertTrue(err)
        self.assertIn("Blocked", content[0]["text"])

    def test_file_tools_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "a.txt")
            self.assertFalse(self.call("write", {"path": path, "content": "one\ntwo\n"})[0])
            self.assertFalse(self.call("edit", {"path": path, "old_string": "two", "new_string": "three"})[0])
            err, content = self.call("read", {"path": path})
            self.assertEqual(content[0]["text"], "1: one\n2: three")
            self.assertIn("a.txt", self.call("glob", {"pattern": "*.txt", "path": td})[1][0]["text"])
            self.assertIn("three", self.call("grep", {"pattern": "thr", "path": td})[1][0]["text"])
            err, content = self.call("edit", {"path": path, "old_string": "nope", "new_string": "x"})
            self.assertTrue(err)

    def test_images_come_back_as_images(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "p.png")
            pathlib.Path(path).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 10)
            err, content = self.call("read", {"path": path})
            self.assertFalse(err)
            self.assertEqual(content[0]["type"], "image")

    def test_private_shell_without_a_sandbox_is_read_only(self):
        with mock.patch.object(mcpserver, "_BWRAP", False):
            self.assertTrue(self.call("shell", {"command": "echo x > /tmp/x"}, private=True)[0])
            self.assertTrue(self.call("shell", {"command": "python -c 'open(\"x\",\"w\")'"}, private=True)[0])
            self.assertTrue(self.call("shell", {"command": "sed -i s/a/b/ f"}, private=True)[0])
            err, content = self.call("shell", {"command": "ls ledger 2>&1 | head -3"}, private=True)
            self.assertFalse(err, content)
            self.assertTrue(self.call("write", {"path": "/tmp/x", "content": "x"}, private=True)[0])

    def test_http_requires_the_token(self):
        import requests
        server = mcpserver.ThreadingHTTPServer(("127.0.0.1", 0), mcpserver.Handler)
        server.tokens = {"/mcp": "secret"}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
        msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(requests.post(url, json=msg, timeout=5).status_code, 401)
        self.assertEqual(requests.post(url, json=msg, timeout=5,
                                       headers={"Authorization": "Bearer wrong"}).status_code, 401)
        r = requests.post(url, json=msg, timeout=5, headers={"Authorization": "Bearer secret"})
        self.assertEqual(r.json()["result"], {})
        self.assertEqual(requests.post(url + "-private", json=msg, timeout=5,
                                       headers={"Authorization": "Bearer secret"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()


class ContainerWiringTests(unittest.TestCase):
    def test_the_supervisor_runs_herald_mcp_when_opencode_is_enabled(self):
        sys.path.insert(0, str(ROOT))
        from setup import services
        with mock.patch.object(config, "enabled_engines", return_value=("opencode",)):
            jobs = services.mcp_jobs()
        (label,) = jobs
        self.assertTrue(jobs[label]["ProgramArguments"][-1].endswith("bin/herald-mcp"))
        self.assertTrue(jobs[label]["KeepAlive"])
        with mock.patch.object(config, "enabled_engines", return_value=("claude",)):
            self.assertEqual(services.mcp_jobs(), {})

    def test_first_start_generates_mcp_tokens_once(self):
        sys.path.insert(0, str(ROOT))
        from setup import container_defaults
        store = {}
        with mock.patch.object(config, "secret", side_effect=lambda k, d=None: store.get(k, d)), \
                mock.patch.object(config, "set_secret", side_effect=lambda k, v: store.__setitem__(k, v)):
            self.assertEqual(container_defaults.ensure_mcp_tokens(), ["mcp.token", "mcp.private_token"])
            first = dict(store)
            self.assertEqual(container_defaults.ensure_mcp_tokens(), [])
        self.assertEqual(store, first)
        self.assertNotEqual(store["mcp.token"], store["mcp.private_token"])


class OverlayTests(unittest.TestCase):
    def test_mounted_overlays_win_and_are_never_written_back(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = pathlib.Path(td, "config.json")
            sec = pathlib.Path(td, "secrets.json")
            cfg.write_text(json.dumps({"signal": {"owner": "+15550001111"}, "timezone": "America/New_York"}))
            sec.write_text(json.dumps({"purelymail": {"password": "from-secret"}}))
            with mock.patch.dict(os.environ, {"HERALD_CONFIG_OVERLAY": str(cfg),
                                              "HERALD_SECRETS_OVERLAY": str(sec)}), \
                    mock.patch.object(config, "SECRETS_PATH", pathlib.Path(td, "own-secrets.json")):
                config._secrets = None
                config.reload()
                self.assertEqual(config.get("timezone"), "America/New_York")
                self.assertEqual(config.get("signal.owner"), "+15550001111")
                self.assertEqual(config.secret("purelymail.password"), "from-secret")
                config.set_secret("mcp.token", "x")
                self.assertEqual(json.loads(pathlib.Path(td, "own-secrets.json").read_text()),
                                 {"mcp": {"token": "x"}})
                self.assertEqual(config.secret("purelymail.password"), "from-secret")
            config._secrets = None
            config.reload()


class PreflightTests(unittest.TestCase):
    def test_opencode_preflight_checks_the_server_and_model(self):
        sys.path.insert(0, str(ROOT))
        from setup import preflight
        fake = FakeOpenCode()
        self.addCleanup(fake.close)
        with mock.patch.dict(os.environ, {"HERALD_OPENCODE_URL": fake.url, "OPENCODE_SERVER_PASSWORD": "x"}):
            rows = preflight.opencode_checks(retry_wait=0)
            self.assertTrue(all(r["ok"] for r in rows), rows)
            with mock.patch.dict(os.environ, {"HERALD_OPENCODE_MODEL": "claude-agent/nope"}):
                self.assertFalse(preflight.opencode_checks(retry_wait=0)[1]["ok"])
            # A new location's model list loads lazily: one retry covers it.
            fake.lazy_models = 1
            self.assertTrue(preflight.opencode_checks(retry_wait=0)[1]["ok"])
            fake.lazy_models = 2
            self.assertFalse(preflight.opencode_checks(retry_wait=0)[1]["ok"])
            # A missing location is named as such, not "unreachable".
            fake.missing_location = True
            server, location = preflight.opencode_checks(retry_wait=0)
            self.assertTrue(server["ok"])
            self.assertFalse(location["ok"])
            self.assertIn("Create HERALD_OPENCODE_LOCATION", location["fix"])
            self.assertNotIn("unreachable", location["detail"] + location["fix"])
        with mock.patch.dict(os.environ, {"HERALD_OPENCODE_URL": "http://127.0.0.1:9"}):
            row, = preflight.opencode_checks(retry_wait=0)
            self.assertFalse(row["ok"])


class SessionEnvTests(unittest.TestCase):
    def test_a_tool_call_runs_with_its_turns_topic(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(config, "HOME", pathlib.Path(td)):
            mcpserver.write_session_env("ses_abc", {"HERALD_CHAT_TOPIC": "signal:g.work",
                                                    "HERALD_OPENCODE_SESSION": "ses_abc",
                                                    "PATH": "/evil"})
            reply = mcpserver.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {
                "name": "shell", "arguments": {"command": "echo $HERALD_CHAT_TOPIC $HERALD_OPENCODE_SESSION"},
                "_meta": {"ai.opencode/sessionID": "ses_abc"}}})
            self.assertIn("signal:g.work ses_abc", reply["result"]["content"][0]["text"])
            other = mcpserver.handle({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {
                "name": "shell", "arguments": {"command": "echo [$HERALD_CHAT_TOPIC]"},
                "_meta": {"ai.opencode/sessionID": "../../etc"}}})
            self.assertIn("[]", other["result"]["content"][0]["text"])
            self.assertEqual(mcpserver.session_env("ses_abc").get("PATH"), None)


class EventStreamErrors(unittest.TestCase):
    """A stream that goes silent past the read timeout is an OpenCodeError the
    reader reconnects after, not an exception that kills the reader thread."""

    def test_a_silent_stream_raises_opencode_error(self):
        import socket
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from herald import opencode as oc

        class Silent(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.flush()
                time.sleep(3)            # no heartbeat

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Silent)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        client = oc.Client(f"http://127.0.0.1:{srv.server_address[1]}", password_="pw")
        with self.assertRaises(oc.OpenCodeError):
            for _ in client.events(read_timeout=0.5):
                pass
