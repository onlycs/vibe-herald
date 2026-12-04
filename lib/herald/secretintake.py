"""Taking a secret from the user's phone without it passing through a model.

A session that needs an API key has had two options, both bad. It could ask the
user to paste the key into chat, where it lands on the chat provider's servers,
in the model's context and in the session transcript on disk. Or it could ask
them to open a shell on the server and edit `secrets.json` by hand, which from
a phone means they do it later or not at all.

This is the third option. A session runs `herald secret request <path>`, which
writes a request into a spool and sends the user a one-time link. The link
opens a page served by `bin/herald-secrets`, a small stdlib HTTP server bound
to localhost and exposed to the user's own devices by whatever the install
puts in front of it (on a tailnet, `tailscale serve`). They paste the value,
the server writes it with `config.set_secret`, and the session is told only
that the path is now set.

What holds it together:

- **The value never comes back out.** No endpoint returns it, the spool never
  holds it, the server never logs it, and the confirmation names the path only.
- **A link works once and expires.** The token is 192 random bits. The spool
  holds its SHA-256, so reading the spool does not yield a usable link.
- **Every stored value is logged** as an `actions` row (green: the user asked,
  and it touches only their own machine), so the digest shows it.
- **The page says whose words the reason is.** The `--why` is written by a
  session and shown labelled as such, so a request that something fetched has
  talked a session into making reads as what it is.

A session can still write `secrets.json` through Python, as it always could.
This module adds a way in for the user and no new way out for anyone.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import re
import secrets as _random
import time

from . import config, db

PATH_RE = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+){0,5}$")
MAX_VALUE = 64 * 1024
MAX_WHY = 300
DEFAULT_MINUTES = 15
MAX_MINUTES = 24 * 60


def spool() -> pathlib.Path:
    return config.HOME / "run" / "secrets"


def port() -> int:
    return int(config.get("surfaces.secret_intake.port", 8792))


def base_url() -> str | None:
    url = config.get("surfaces.secret_intake.url")
    return str(url).rstrip("/") if url else None


def enabled() -> bool:
    return bool(base_url())


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> float:
    return time.time()


def _stamp(t: float) -> str:
    return dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# What is already there, without saying what it is

def _lookup(path: str):
    """(exists, node, blocker): whether `path` holds a value, and if not,
    the dotted prefix that would be clobbered by writing it, if any."""
    node = config.secrets()
    parts = path.split(".")
    for i, part in enumerate(parts):
        if not isinstance(node, dict):
            return False, None, ".".join(parts[:i])
        if part not in node:
            return False, None, None
        node = node[part]
    return True, node, None


def has(path: str) -> bool:
    config._secrets = None  # another process may have written it since
    exists, node, _ = _lookup(path)
    return exists and node not in (None, "", {})


def check_path(path: str) -> str | None:
    """Why `path` cannot be requested, or None if it can."""
    if not PATH_RE.match(path or ""):
        return ("a secret path is one to six dotted names of letters, digits, "
                "'_' and '-', such as openai.api_key")
    config._secrets = None
    exists, node, blocker = _lookup(path)
    if blocker:
        return (f"{blocker} already holds a value that is not a group, and "
                f"writing {path} would replace it")
    if exists and isinstance(node, dict):
        return (f"{path} is a group of {len(node)} values; writing one value "
                "there would delete them. Name the key inside it.")
    return None


# --------------------------------------------------------------------------
# Requests

def request(path: str, *, why: str, as_json: bool = False,
            minutes: int = DEFAULT_MINUTES, actor: str = "session",
            thread_id: int | None = None) -> tuple[dict, str]:
    """Open a request and return (the request, the link). Sends nothing."""
    if problem := check_path(path):
        raise ValueError(problem)
    why = " ".join((why or "").split())
    if not why:
        raise ValueError("say why with --why: the user sees it on the page")
    if len(why) > MAX_WHY:
        raise ValueError(f"--why is limited to {MAX_WHY} characters")
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"--minutes must be between 1 and {MAX_MINUTES}")
    base = base_url()
    if not base:
        raise LookupError(
            "no intake URL is set. Expose 127.0.0.1:%d to your phone (on a "
            "tailnet: `tailscale serve --bg --https=<port> http://127.0.0.1:%d`), "
            "then `herald config set surfaces.secret_intake.url https://...`"
            % (port(), port()))
    token = _random.token_hex(24)
    now = _now()
    req = {
        "id": _hash(token)[:10],
        "path": path,
        "why": why,
        "json": bool(as_json),
        "replaces": has(path),
        "actor": actor,
        "thread_id": thread_id,
        "created": now,
        "expires": now + minutes * 60,
        "state": "pending",
    }
    d = spool()
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    _write(_hash(token), req)
    return req, f"{base}/s/{token}"


def _write(key: str, req: dict) -> None:
    target = spool() / f"{key}.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(req, indent=1))
    tmp.replace(target)


def _state(req: dict) -> str:
    if req["state"] == "pending" and _now() > req["expires"]:
        return "expired"
    return req["state"]


def find(token: str) -> dict | None:
    """The live request a token opens, or None. Never says which reason."""
    if not re.fullmatch(r"[0-9a-f]{48}", token or ""):
        return None
    f = spool() / f"{_hash(token)}.json"
    if not f.is_file():
        return None
    req = json.loads(f.read_text())
    return req if _state(req) == "pending" else None


def all_requests() -> list[dict]:
    out = []
    if not spool().is_dir():
        return out
    for f in spool().glob("*.json"):
        try:
            req = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        req["state"] = _state(req)
        out.append(req)
    return sorted(out, key=lambda r: r["created"], reverse=True)


def get(request_id: str) -> dict | None:
    return next((r for r in all_requests() if r["id"] == request_id), None)


def wait(request_id: str, *, poll: float = 2.0) -> str:
    """Block until the request is stored or expired, and say which."""
    while True:
        req = get(request_id)
        if req is None:
            return "missing"
        if req["state"] != "pending":
            return req["state"]
        time.sleep(poll)


def store(token: str, raw: str) -> dict:
    """Write the submitted value. Raises ValueError with a message the user
    can read on the page; the value itself never appears in one."""
    req = find(token)
    if req is None:
        raise LookupError("expired or used")
    value = (raw or "").strip()
    if not value:
        raise ValueError("Nothing was pasted.")
    if len(value.encode()) > MAX_VALUE:
        raise ValueError(f"That is longer than {MAX_VALUE // 1024} KB.")
    if req["json"]:
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("This one has to be JSON, and what was pasted "
                             "does not parse.") from None
    # Checked again at write time: the file may have changed since the request.
    if problem := check_path(req["path"]):
        raise ValueError(problem)
    config.set_secret(req["path"], value)
    req["state"] = "stored"
    req["stored"] = _now()
    _write(_hash(token), req)
    summary = (f"stored a value at secrets.{req['path']} from the intake page"
               + (", replacing the old one" if req["replaces"] else ""))
    with db.session() as con:
        db.record_action(con, actor="secret-intake", tier="green",
                         kind="secret.store", target=f"secrets.{req['path']}",
                         summary=summary, ref=req["id"])
        con.commit()
    return req


def prune(days: int = 7) -> int:
    """Drop finished requests older than `days`. They hold no value, only
    the record of what was asked, and the actions table keeps that."""
    cutoff = _now() - days * 86400
    n = 0
    for f in spool().glob("*.json") if spool().is_dir() else ():
        try:
            req = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if _state(req) != "pending" and req["created"] < cutoff:
            f.unlink(missing_ok=True)
            n += 1
    return n


# --------------------------------------------------------------------------
# Over chat, when there is no intake page
#
# A deployment with no page exposed to the user's phone (this fork's
# container) can still take a secret without a model seeing it: the chat
# bridge itself takes it. `request_chat` opens a request bound to one
# conversation and returns a card to post there. The bridge calls
# `claim_chat` on every owner message *before* journaling or logging it; a
# message that answers a pending request is consumed there and never becomes
# a turn, a log row, a transcript line or model input. The value then goes to
# secrets.json, or to a handler: a program inside an enabled extension's
# bin/ that reads it on stdin, checks it and keeps it where it belongs (the
# canvas extension's `herald-canvas connect` verifies a session cookie and
# saves it in its own store).
#
# What answers a request: a message starting with the request's code
# (`K4F2 <value>`), a reply quoting the card, or, for a request with a
# handler (which checks what it gets), simply the next message in that
# conversation. `cancel` (or `<code> cancel`) withdraws it. A failed check
# leaves the request open and says so without repeating the value.
#
# What the chat network keeps is outside Herald's control: the pasted
# message stays on the user's device and the network's servers, as any
# message does, so the confirmation asks the user to delete it.

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
HANDLER_TIMEOUT = 180


def _code() -> str:
    return "".join(_random.choice(CODE_ALPHABET) for _ in range(4))


def handler_argv(handler: list[str] | str | None) -> list[str] | None:
    """The handler as an argv, if it is allowed: its program must be a file
    inside the bin/ directory of an enabled extension. Anything else could
    hand the pasted value to an arbitrary program."""
    if not handler:
        return None
    import shlex  # noqa: PLC0415
    argv = shlex.split(handler) if isinstance(handler, str) else list(handler)
    if not argv:
        return None
    from . import extensions  # noqa: PLC0415
    prog = pathlib.Path(argv[0])
    for ext in extensions.enabled():
        bindir = (ext.path / "bin").resolve()
        candidate = (bindir / prog.name) if not prog.is_absolute() else prog.resolve()
        if candidate.is_file() and candidate.resolve().parent == bindir:
            path = str(candidate.resolve())
            try:
                first = candidate.read_bytes()[:128].split(b"\n", 1)[0]
            except OSError:
                first = b""
            # A Python script runs with Herald's own interpreter, whatever its
            # shebang finds on PATH.
            return ([config.python(), path, *argv[1:]] if b"python" in first
                    else [path, *argv[1:]])
    raise ValueError(f"a handler must be a program in an enabled extension's bin/ "
                     f"directory; {argv[0]!r} is not")


def request_chat(path: str, *, why: str, topic: str, minutes: int = DEFAULT_MINUTES,
                 actor: str = "session", as_json: bool = False,
                 handler: list[str] | str | None = None) -> dict:
    """Open a request answered in chat. Returns it; the caller posts
    `chat_card(req)` to `topic` and records the message id with `set_card`."""
    if not topic or ":" not in topic:
        raise ValueError("a chat secret request needs the chat topic it is asked in")
    argv = handler_argv(handler)
    if argv is None and (problem := check_path(path)):
        raise ValueError(problem)
    why = " ".join((why or "").split())
    if not why:
        raise ValueError("say why with --why: the user sees it")
    if len(why) > MAX_WHY:
        raise ValueError(f"--why is limited to {MAX_WHY} characters")
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"--minutes must be between 1 and {MAX_MINUTES}")
    # One open request per conversation: a newer one replaces the older.
    for old in pending_chat(topic, all_=True):
        _set(old, state="replaced")
    token = _random.token_hex(24)
    now = _now()
    req = {"id": _hash(token)[:10], "key": _hash(token), "path": path, "why": why,
           "json": bool(as_json), "replaces": argv is None and has(path), "actor": actor,
           "thread_id": topic, "channel": "chat", "topic": topic, "code": _code(),
           "handler": argv, "bare": argv is not None, "card": None,
           "created": now, "expires": now + minutes * 60, "state": "pending"}
    d = spool()
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    _write(req["key"], req)
    return req


def chat_card(req: dict) -> str:
    how = (f"Send it as your next message here, or as `{req['code']} <value>`."
           if req.get("bare") else
           f"Send `{req['code']} <value>`, or reply to this message with it.")
    minutes = max(1, round((req["expires"] - req["created"]) / 60))
    return (f"🔑 Herald needs `{req['path']}` (request {req['code']}, open {minutes} minutes).\n\n"
            f"Why, in the session's words: {req['why']}\n\n"
            f"{how} Herald's chat bridge takes it before anything else sees it: it is "
            f"not passed to the model, logged or kept in the conversation. "
            f"Send `cancel` to withdraw the request.")


def _set(req: dict, **changes) -> dict:
    req.update(changes)
    _write(req["key"], req)
    return req


def set_card(req: dict, message_id: str | None) -> None:
    if message_id:
        _set(req, card=str(message_id))


def pending_chat(topic: str, *, all_: bool = False) -> list[dict]:
    rows = [r for r in all_requests()
            if r.get("channel") == "chat" and r.get("topic") == topic and r["state"] == "pending"]
    return rows if all_ else rows[:1]


def claim_chat(topic: str, text: str, *, reply_to: str | None = None) -> dict | None:
    """Whether an owner message in `topic` answers a pending request.

    Returns None (an ordinary message) or {"request": req, "value": str} or
    {"request": req, "cancel": True}. Called by the bridge before the message
    is journaled or logged, so None must be cheap and the common case."""
    if not spool().is_dir():
        return None
    rows = pending_chat(topic)
    if not rows:
        return None
    req = rows[0]
    body = (text or "").strip()
    if not body:
        return None
    head, _, rest = body.partition(" ")
    if head.upper().rstrip(":") == req["code"]:
        if rest.strip().lower() == "cancel":
            return {"request": req, "cancel": True}
        return {"request": req, "value": rest.strip()}
    if body.lower() in ("cancel", "/cancel"):
        return {"request": req, "cancel": True}
    if req.get("card") and reply_to == req["card"]:
        return {"request": req, "value": body}
    if req.get("bare") and not body.startswith("/"):
        return {"request": req, "value": body}
    return None


def cancel_chat(req: dict) -> None:
    _set(req, state="cancelled")


def fulfil_chat(req: dict, raw: str) -> tuple[bool, str]:
    """Store or hand over a claimed value. (ok, a line for the user). Neither
    the line nor anything logged contains the value."""
    import os  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    value = (raw or "").strip()
    if not value:
        return False, "Nothing was sent."
    if len(value.encode()) > MAX_VALUE:
        return False, f"That is longer than {MAX_VALUE // 1024} KB."
    if req.get("handler"):
        env = dict(os.environ, HERALD_SECRET_PATH=req["path"], HERALD_SECRET_REQUEST=req["id"],
                   HERALD_ROOT=str(config.ROOT), HERALD_HOME=str(config.HOME))
        try:
            r = subprocess.run(req["handler"], input=value, text=True, capture_output=True,
                               timeout=HANDLER_TIMEOUT, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"The handler could not run ({type(exc).__name__})."
        line = next((ln.strip() for ln in (r.stdout or r.stderr or "").splitlines()
                     if ln.strip()), "")
        # A handler is trusted not to echo the value; this is a second guard.
        if value in line:
            line = ""
        if r.returncode != 0:
            return False, line or "It was not accepted."
        summary = f"handed {req['path']} from chat to its handler"
        message = line or "Accepted."
    else:
        if req["json"]:
            try:
                value = json.loads(value)
            except ValueError:
                return False, "This one has to be JSON, and what was sent does not parse."
        if problem := check_path(req["path"]):
            return False, problem
        config.set_secret(req["path"], value)
        summary = (f"stored a value at secrets.{req['path']} from chat"
                   + (", replacing the old one" if req["replaces"] else ""))
        message = f"Stored `{req['path']}`."
    _set(req, state="stored", stored=_now())
    with db.session() as con:
        db.record_action(con, actor="secret-intake", tier="green", kind="secret.store",
                         target=req["path"] if req.get("handler") else f"secrets.{req['path']}",
                         summary=summary, ref=req["id"])
        con.commit()
    return True, message
