"""The setup wizard in a browser.

The same steps as the terminal, rendered as a page. It exists because the
terminal version asks a non-technical person to paste a JSON file into a shell
prompt and to write a thousand words in `nano`, and neither of those is a thing
they will do.

Deliberately small: `http.server` from the standard library, one HTML file, no
build step and no dependencies. Herald already refuses to add a package it does
not need, and a setup wizard that cannot run until you have installed its
dependencies is a joke at the user's expense.

Three things about it are load-bearing rather than incidental:

**It binds to 127.0.0.1 only**, with one exception: inside the Docker image
it binds every interface of the container, and compose publishes the port to
the host's 127.0.0.1 (see `engine.listen_host`). This page can read the machine's Google
credentials and write its config; it has no business being reachable from the
network. Someone setting Herald up on a server gets an SSH port-forward
instruction rather than a bind address.

**Every request carries a token** printed with the URL. The bind already keeps
other machines out; the token keeps *other users on this machine* out, which is
the case a bind address does not cover.

**Long steps run in a worker thread** and are polled. The Google consent flow
waits for a human to click through a sign-in on another device, and the
interview's write-up is a model pass that takes minutes -- neither can be an
HTTP request that either blocks a single-threaded server or times out.
"""

from __future__ import annotations

import json
import mimetypes
import pathlib
import secrets
import socket
import sys
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "lib"))

from herald import config  # noqa: E402
from setup import engine  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
# The page's look. Served without the token: these are the same images
# the public README shows, and nothing else in docs/ is reachable.
BRAND = HERE.parents[1] / "docs" / "brand"
BRAND_FILES = {"plate.jpg": "image/jpeg", "logo-256.png": "image/png",
               "favicon.png": "image/png", "archivo.woff2": "font/woff2"}
TOKEN = secrets.token_urlsafe(18)
#: `herald setup --web --preview`: every page as a new user sees it, and no
#: step's apply ever runs. Buttons say what would have happened and move on.
PREVIEW = False

#: job id -> {"state": running|done, "outcome": {...}, "url": str|None}
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def _job(job_id: str) -> dict:
    with JOBS_LOCK:
        return dict(JOBS.get(job_id) or {})


def _set_job(job_id: str, **fields) -> None:
    with JOBS_LOCK:
        JOBS.setdefault(job_id, {}).update(fields)


def _run_step(job_id: str, step_key: str, answers: dict) -> None:
    state = engine.State()
    step = engine.by_key(step_key)
    if step is None:
        _set_job(job_id, state="done",
                 outcome={"ok": False, "message": f"no such step: {step_key}"})
        return
    if PREVIEW:
        keys = [s.key for s in engine.steps()]
        later = keys[keys.index(step_key) + 1:]
        _set_job(job_id, state="done", outcome={
            "ok": True, "message": "Preview: nothing was saved or changed.",
            "detail": "", "warnings": [], "more": False,
            "next": later[0] if later else step_key})
        return
    try:
        outcome = step.apply(state, answers)
        _set_job(job_id, state="done", outcome={
            "ok": outcome.ok, "message": outcome.message, "detail": outcome.detail,
            "warnings": list(outcome.warnings), "more": outcome.more})
    except Exception as exc:                                        # noqa: BLE001
        _set_job(job_id, state="done", outcome={
            "ok": False, "message": f"{type(exc).__name__}: {exc}",
            "detail": traceback.format_exc()[-1500:], "warnings": [], "more": False})


def _overview_payload(step_key: str | None = None) -> dict:
    state = engine.State()
    rows = engine.overview(state)
    step = engine.by_key(step_key) if step_key else engine.next_step(state)
    if step is None:
        step = engine.by_key("done")
    prompt = engine.as_dict(step.prompt(state))
    status, detail = step.status(state)
    return {"steps": rows, "current": step.key, "title": step.title,
            "status": status, "detail": detail, "prompt": prompt,
            "agent": config.get("agent.name", "Herald"), "preview": PREVIEW}


class Handler(BaseHTTPRequestHandler):
    server_version = "herald-setup"

    # ---- plumbing

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code: int = 200) -> None:
        self._send(code, json.dumps(payload, default=str).encode(),
                   "application/json; charset=utf-8")

    def _authorised(self, query: dict) -> bool:
        return (query.get("token", [None])[0] == TOKEN
                or self.headers.get("X-Herald-Token") == TOKEN)

    def log_message(self, *args):                                   # noqa: A002
        pass

    # ---- routes

    def do_GET(self):                                               # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path

        if path.startswith("/brand/") and path[7:] in BRAND_FILES:
            name = path[7:]
            self._send(200, (BRAND / name).read_bytes(), BRAND_FILES[name])
            return

        if path in ("/", "/index.html"):
            if not self._authorised(query):
                self._send(403, b"Open the full link printed in your terminal, "
                                b"including the part after token=.",
                           "text/plain; charset=utf-8")
                return
            self._send(200, (HERE / "app.html").read_bytes(),
                       "text/html; charset=utf-8")
            return

        if not self._authorised(query):
            self._json({"error": "unauthorised"}, 403)
            return

        if path == "/api/state":
            self._json(_overview_payload(query.get("step", [None])[0]))
            return

        if path.startswith("/api/job/"):
            self._json(_job(path.rsplit("/", 1)[-1]))
            return

        self._json({"error": "not found"}, 404)

    def do_POST(self):                                              # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self._authorised(query):
            self._json({"error": "unauthorised"}, 403)
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json({"error": "bad json"}, 400)
            return

        if parsed.path == "/api/apply":
            job_id = uuid.uuid4().hex
            _set_job(job_id, state="running", url=None, outcome=None)
            threading.Thread(
                target=_run_step,
                args=(job_id, payload.get("step"), payload.get("answers") or {}),
                daemon=True).start()
            self._json({"job": job_id})
            return

        if parsed.path == "/api/draft":
            # The interview is an hour of typing; losing it to a closed tab is
            # not acceptable, so drafts are written as they are typed.
            text = payload.get("piece") or ""
            if PREVIEW:
                self._json({"saved": 0})
                return
            path = config.IDENTITY / "interview"
            path.mkdir(parents=True, exist_ok=True)
            (path / "draft.md").write_text(text)
            self._json({"saved": len(text.split())})
            return

        self._json({"error": "not found"}, 404)


def _forward_command(port: int) -> str:
    host = socket.gethostname()
    return f"ssh -N -L 127.0.0.1:{port}:127.0.0.1:{port} $USER@{host}"


def serve(port: int = 8799, preview: bool = False) -> int:
    global PREVIEW
    PREVIEW = preview
    config.ensure_dirs()
    try:
        httpd = ThreadingHTTPServer((engine.listen_host(), port), Handler)
    except OSError as exc:
        print(f"cannot listen on 127.0.0.1:{port}: {exc}", file=sys.stderr)
        print("something else is using it -- try --port 8800", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{port}/?token={TOKEN}"
    print()
    if preview:
        print(f"\n  Preview: nothing is saved. Home for this run: {config.HOME}")
    print("  Open this in your browser:\n")
    print(f"      {url}\n")
    if engine.over_ssh():
        print("  You are connected over SSH, so first, on the computer you are")
        print("  sitting at, run this and leave it running until setup is done:\n")
        print(f"      {_forward_command(port)}\n")
    print("  The page can only be reached from this computer, and the code in")
    print("  the link keeps other people who use it out. Press Ctrl-C here when")
    print("  you have finished.\n", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped. `herald setup --web` starts it again.\n")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
