"""Getting a live Canvas session back, without a browser on the server.

Two ways, tried in this order:

1. **The user's own browser** (lib/herald/browserbridge.py). Herald opens a
   login request and sends a Web Push to every browser subscribed at the
   bridge's /push/ page. Tapping the notification opens Canvas's login page;
   UMD's SSO signs in by itself if its session is alive, or the user does,
   with Duo. The canvas-bridge extension sees the new `canvas_session`,
   checks it, and posts it to Herald, which satisfies the request. The
   extension also does this unasked whenever the cookie changes, so most
   lapses never need a ping at all.
2. **A pasted cookie** over chat. A chat secret request (lib/herald/
   secretintake.py) with `herald-canvas connect` as its handler: the bridge
   takes the next message before any model or log sees it and hands it here.

The keepalive job (every ten minutes) is what normally notices a lapse.
Pings from it back off (30 minutes, doubling after each unanswered one, at
most 12 hours) so an ignored notification is not repeated all day.
Collectors never wait: they run inside the ledger's write transaction.
"""
from __future__ import annotations

import json
import sys
import time

from herald import config, notify

BACKOFF_START = 1800
BACKOFF_MAX = 12 * 3600

COOKIE_HOWTO = ("Canvas's login lapsed and no browser answered. In a browser signed in to "
                "Canvas, copy the canvas_session cookie (DevTools > Storage/Application > "
                "Cookies) and send it here.")


def _bridge():
    try:
        from herald import browserbridge  # noqa: PLC0415
    except ImportError:
        return None
    try:
        return browserbridge if "canvas" in browserbridge.integrations() else None
    except Exception:  # noqa: BLE001
        return None


def browser_available() -> bool:
    bb = _bridge()
    try:
        return bool(bb and bb.subscriptions())
    except Exception:  # noqa: BLE001
        return False


def ask_browser(*, wait: bool = True, timeout: float = 180, out=sys.stderr) -> bool:
    """Ping subscribed browsers for a login. True when a fresh, verified
    cookie arrived within `timeout` (always False with wait=False)."""
    bb = _bridge()
    if bb is None or not browser_available():
        return False
    req, created = bb.request_login("canvas", seconds=int(timeout))
    if created:
        if bb.ping(req) == 0:
            return False
        notify.push("Canvas needs a login",
                    "Herald sent your browser a notification: tap it and sign in to Canvas "
                    "(approve Duo if it asks). The extension hands the new session to Herald.")
    if not wait:
        return False
    print("Waiting for the browser login (up to %d minutes)..." % max(1, round(timeout / 60)),
          file=out, flush=True)
    return bb.wait(req["id"], timeout) == "fulfilled"


def ask_for_cookie() -> bool:
    """Post a chat request whose answer goes straight to `herald-canvas
    connect`. Returns whether it was posted."""
    try:
        from herald import chat, secretintake  # noqa: PLC0415
        if not chat.available():
            return False
        topic = chat.home_topic()
        if not topic:
            return False
        req = secretintake.request_chat("canvas.session", why=COOKIE_HOWTO, topic=topic,
                                        minutes=24 * 60, actor="canvas",
                                        handler=["herald-canvas", "connect"])
        sent = chat.send(topic, secretintake.chat_card(req))
        if not sent.ok:
            secretintake.cancel_chat(req)
            return False
        secretintake.set_card(req, (sent.message_ids or [None])[0])
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"canvas: could not ask for a cookie in chat ({type(exc).__name__})", file=sys.stderr)
        return False


# -- keepalive backoff ------------------------------------------------------

def _state_path():
    from .session import auth_dir  # noqa: PLC0415
    return auth_dir() / "relogin.json"


def _state() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}


def _save_state(value: dict) -> None:
    path = _state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def ping_due(now: float | None = None) -> bool:
    s = _state()
    now = time.time() if now is None else now
    interval = min(BACKOFF_START * 2 ** max(0, s.get("misses", 0) - 1), BACKOFF_MAX) if s.get("misses") else 0
    return now - s.get("last", 0) >= interval


def note_ping(answered: bool, now: float | None = None) -> None:
    s = _state()
    now = time.time() if now is None else now
    _save_state({"last": now, "misses": 0 if answered else s.get("misses", 0) + 1})


def reset() -> None:
    _save_state({"last": 0, "misses": 0})
