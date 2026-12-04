"""The browser bridge: Herald, a browser extension, and Web Push.

Some services can only be signed in to by a person in a real browser: UMD's
Canvas sits behind CAS/Shibboleth and Duo, and students cannot count on being
allowed an API token. So Herald uses the session cookie the user's own login
creates, and two things in the user's browser keep it fresh:

1. **The extension** (browser/canvas-bridge/) watches the `canvas_session`
   cookie and, whenever it changes and Canvas accepts it, posts the Canvas
   host's cookies here. Herald always checks and keeps a fresh cookie, whether
   or not it asked for one.
2. **Web Push**, for when Herald needs Canvas and holds no valid cookie: it
   opens a *login request* and pushes `{id, integration}` to every subscribed
   browser. The service worker shows "Herald needs Canvas"; a tap opens
   `<canvas>/login`, the SSO session (or the user, with Duo) signs in, the
   extension sees the new cookie and posts it, and that satisfies the request
   and wakes whoever was waiting.

Firefox does not let an extension register a service worker
(`extensions.serviceWorkerRegister.allowed` and
`extensions.backgroundServiceWorker.enabled` both default to false), and the
Push API needs one, so the push half lives on a small page this listener
serves at /push/, which the user opens once to subscribe.

This module is Herald's side of both: the HTTP listener (`bin/herald-bridge`,
port 8791, the one Herald port meant to be published through an ingress) and
the functions the rest of Herald calls (`request_login`, `ping`, `wait`,
pairing, devices, subscriptions).

Routes, and nothing else:

    POST /v1/pair                      {code, name?} -> {device, token}
    POST /v1/cookies/<integration>     bearer; {cookies: [...], request_id?}
    POST /v1/push/subscribe            bearer; {subscription, name?}
    GET  /push/  /push/sw.js           the subscribe page and its service worker
    GET  /healthz

**What the server can make a browser do is deliberately small.** A push
carries an id and an integration name, never a URL. The service worker opens
only the login URL in its own static configuration (served by Herald from
`canvas.base_url`, not from the push), and the extension only reads cookies
for its own configured origin.

**What a delivery can change is small too.** Cookies are filtered to the
integration's configured hosts (`bridge.integrations.<name>.domains`), then
handed on stdin to the integration's handler: a program in an enabled
extension's bin/ (`herald-canvas connect --cookies-json`), which checks them
with the service before keeping them. Deliveries are rate limited per device.

**Secrets.** A pairing code is shown to the owner in chat (`/pair`) or a
terminal (`herald bridge pair`), works once and expires in ten minutes; only
its hash is spooled. It is exchanged for a device token, of which only the
SHA-256 is kept (secrets.json `bridge.devices.<id>`). Push subscriptions and
the VAPID key pair are in secrets.json under `bridge.push`. `herald bridge
revoke` removes a device and its subscriptions. Every pairing, revocation,
subscription and delivery is an `actions` row, without values.

Login requests live in a spool ($HERALD_HOME/run/bridge/requests) so a
`herald-canvas` process waiting for one and the bridge satisfying it can be
different processes. One open request per integration: a second caller joins
the open one, so concurrent callers share one push and one login.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets as _random
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, db

DEFAULT_PORT = 8791
PAIR_MINUTES = 10
REQUEST_SECONDS = 180
PUSH_TTL = 300
#: Push services a subscription may point at. Herald POSTs to the endpoint, so
#: an arbitrary URL there would be a request from inside the user's network.
PUSH_HOSTS = ("updates.push.services.mozilla.com", "push.services.mozilla.com",
              "fcm.googleapis.com", "web.push.apple.com", "*.notify.windows.com")
MAX_BODY = 64 * 1024
DELIVERIES_PER_WINDOW = 6       # per device
DELIVERY_WINDOW = 600
FAILED_PAIRS_PER_WINDOW = 10    # across all clients
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _now() -> float:
    return time.time()


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def root() -> pathlib.Path:
    return config.HOME / "run" / "bridge"


def _dir(name: str) -> pathlib.Path:
    d = root() / name
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        root().chmod(0o700)
    return d


def _write(path: pathlib.Path, value: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


def _read(path: pathlib.Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _lock(name: str):
    d = root()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / f"{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _audit(kind: str, target: str, summary: str, ref: str | None = None) -> None:
    try:
        with db.session() as con:
            db.record_action(con, actor="browser-bridge", tier="green", kind=kind,
                             target=target, summary=summary, ref=ref)
            con.commit()
    except Exception as exc:  # noqa: BLE001 -- the audit row is not worth the request
        print(f"herald-bridge: audit row not written ({type(exc).__name__})", file=sys.stderr)


# --------------------------------------------------------------------------
# Integrations

def _expand(value: str) -> str:
    """`{canvas.base_url}` placeholders filled from config; `{key|fallback}`
    uses the fallback when the setting is empty."""
    def fill(m):
        key, _, fallback = m[1].partition("|")
        return str(config.get(key) or fallback)
    return re.sub(r"\{([A-Za-z0-9_.-]+(?:\|[^{}]*)?)\}", fill, str(value))


def _host(value: str) -> str:
    value = _expand(value).strip().lower()
    if "://" in value:
        from urllib.parse import urlsplit  # noqa: PLC0415
        value = urlsplit(value).hostname or ""
    return value.lstrip(".")


def integrations() -> dict[str, dict]:
    """Configured integrations: {name: {"domains", "handler", "login_url", "title"}}.

    `bridge.integrations.<name>` in config: `domains` (hosts whose cookies it
    accepts; `{canvas.base_url}` placeholders allowed), `handler` (the program
    that checks and keeps them), `login` (the page a push opens) and `title`."""
    out = {}
    for name, spec in (config.get("bridge.integrations") or {}).items():
        if not NAME_RE.match(str(name)) or not isinstance(spec, dict) or spec.get("enabled") is False:
            continue
        domains = [h for h in (_host(d) for d in spec.get("domains") or [] if d) if h]
        login = _expand(spec.get("login") or "")
        if not login.startswith("https://"):
            login = ""
        if domains and spec.get("handler"):
            out[name] = {"domains": domains, "handler": spec["handler"], "login_url": login,
                         "title": str(spec.get("title") or f"Herald needs {name}")}
    return out


def _handler(spec: dict) -> list[str]:
    from . import secretintake  # noqa: PLC0415 -- same rule: a program in an extension's bin/
    argv = secretintake.handler_argv(spec["handler"])
    if not argv:
        raise ValueError("no handler")
    return argv


# --------------------------------------------------------------------------
# Pairing and devices

def new_pairing_code(minutes: int = PAIR_MINUTES) -> tuple[str, float]:
    raw = "".join(_random.choice(CODE_ALPHABET) for _ in range(8))
    code = f"{raw[:4]}-{raw[4:]}"
    expires = _now() + minutes * 60
    _write(_dir("pairing") / f"{_sha(_norm_code(code))}.json", {"expires": expires})
    _prune(_dir("pairing"))
    return code, expires


def _norm_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def _prune(folder: pathlib.Path) -> None:
    """Drop spool entries a day past their expiry."""
    for f in folder.glob("*.json"):
        v = _read(f)
        if v is None or v.get("expires", v.get("expires_at", 0)) < _now() - 86400:
            f.unlink(missing_ok=True)


def devices() -> dict[str, dict]:
    config._secrets = None
    value = config.secret("bridge.devices") or {}
    return value if isinstance(value, dict) else {}


def pair(code: str, name: str = "") -> tuple[str, str]:
    """Exchange a pairing code for (device id, device token). Raises
    PermissionError for a wrong, used or expired code."""
    with _lock("pair"):
        path = _dir("pairing") / f"{_sha(_norm_code(code))}.json"
        record = _read(path) if _norm_code(code) else None
        path.unlink(missing_ok=True) if record else None
        if not record or record.get("expires", 0) < _now():
            raise PermissionError("unknown or expired pairing code")
        device = "d" + _random.token_hex(4)
        token = _random.token_urlsafe(32)
        name = re.sub(r"[^\w .@()-]", "", name or "")[:60] or "browser"
        config.set_secret(f"bridge.devices.{device}",
                          {"sha256": _sha(token), "name": name, "created": _now()})
    _audit("bridge.pair", f"bridge.devices.{device}", f"paired a browser extension ({name})", device)
    return device, token


def authenticate(header: str | None) -> str | None:
    """The device a bearer token belongs to, or None."""
    if not header or not header.startswith("Bearer "):
        return None
    digest = _sha(header[7:].strip())
    for device, info in devices().items():
        if isinstance(info, dict) and hmac.compare_digest(str(info.get("sha256", "")), digest):
            return device
    return None


def revoke(device: str) -> bool:
    current = devices()
    if device not in current:
        return False
    path = config.SECRETS_PATH
    data = json.loads(path.read_text()) if path.exists() else {}
    (data.get("bridge") or {}).get("devices", {}).pop(device, None)
    subs = (data.get("bridge") or {}).get("push", {}).get("subscriptions", {})
    for sid in [k for k, v in subs.items() if isinstance(v, dict) and v.get("device") == device]:
        subs.pop(sid, None)
    path.write_text(json.dumps(data, indent=2))
    os.chmod(path, 0o600)
    config._secrets = None
    _audit("bridge.revoke", f"bridge.devices.{device}", "revoked a browser extension", device)
    return True


# --------------------------------------------------------------------------
# Login requests

def _requests() -> list[dict]:
    rows = []
    for f in _dir("requests").glob("*.json"):
        v = _read(f)
        if v:
            if v.get("state") == "open" and v.get("expires_at", 0) < _now():
                v["state"] = "expired"
            rows.append(v)
    return sorted(rows, key=lambda r: r.get("created", 0))


def open_requests() -> list[dict]:
    return [r for r in _requests() if r.get("state") == "open"]


def public(req: dict) -> dict:
    """What the extension is told: an id, an integration, an expiry."""
    return {"id": req["id"], "integration": req["integration"], "expires_at": int(req["expires_at"])}


def request_login(integration: str, *, seconds: int = REQUEST_SECONDS) -> tuple[dict, bool]:
    """Open a login request, or join the one already open for `integration`.
    Returns (request, created_now)."""
    if integration not in integrations():
        raise ValueError(f"no browser-bridge integration named {integration!r}")
    with _lock("requests"):
        for r in open_requests():
            if r["integration"] == integration:
                return r, False
        req = {"id": "r" + _random.token_hex(6), "integration": integration, "state": "open",
               "created": _now(), "expires_at": _now() + seconds}
        _write(_dir("requests") / f"{req['id']}.json", req)
        _prune(_dir("requests"))
    return req, True


def get_request(request_id: str) -> dict | None:
    if not re.fullmatch(r"r[0-9a-f]{12}", request_id or ""):
        return None
    for r in _requests():
        if r["id"] == request_id:
            return r
    return None


def fulfil(integration: str) -> None:
    """A fresh, verified cookie satisfies every open request for its
    integration, whoever sent it and whether or not it named one."""
    with _lock("requests"):
        for r in open_requests():
            if r["integration"] == integration:
                r.update(state="fulfilled", fulfilled=_now())
                _write(_dir("requests") / f"{r['id']}.json", r)


def wait(request_id: str, timeout: float = REQUEST_SECONDS, *, poll: float = 1.0) -> str:
    """Block until the request is fulfilled or expires: `fulfilled`,
    `expired` or `missing`."""
    deadline = time.monotonic() + timeout
    while True:
        r = get_request(request_id)
        if r is None:
            return "missing"
        if r["state"] != "open":
            return r["state"]
        if time.monotonic() >= deadline:
            return "expired"
        time.sleep(poll)


# --------------------------------------------------------------------------
# Cookie deliveries

_deliveries: dict[str, list[float]] = {}
_deliveries_lock = threading.Lock()


def _rate_ok(device: str) -> bool:
    now = _now()
    with _deliveries_lock:
        recent = [t for t in _deliveries.get(device, []) if now - t < DELIVERY_WINDOW]
        if len(recent) >= DELIVERIES_PER_WINDOW:
            _deliveries[device] = recent
            return False
        recent.append(now)
        _deliveries[device] = recent
        return True


def filter_cookies(cookies, domains: list[str]) -> list[dict]:
    """Only well-formed cookies whose domain is exactly one of `domains`."""
    out = []
    for c in cookies if isinstance(cookies, list) else []:
        if not isinstance(c, dict):
            continue
        name, value, domain = c.get("name"), c.get("value"), str(c.get("domain") or "").lower().lstrip(".")
        if not isinstance(name, str) or not isinstance(value, str) or not name or domain not in domains:
            continue
        if len(name) > 256 or len(value) > 8192:
            continue
        expires = c.get("expirationDate", c.get("expires"))
        out.append({"name": name, "value": value, "domain": domain, "path": c.get("path") or "/",
                    "secure": bool(c.get("secure", True)), "httpOnly": bool(c.get("httpOnly", False)),
                    "sameSite": {"strict": "Strict", "lax": "Lax", "no_restriction": "None",
                                 "none": "None"}.get(str(c.get("sameSite") or "lax").lower(), "Lax"),
                    "expires": float(expires) if isinstance(expires, (int, float)) and expires > 0 else -1})
    return out


def deliver(device: str, integration: str, body: dict) -> tuple[int, dict]:
    """Handle one POST /v1/cookies/<integration>. (HTTP status, reply)."""
    spec = integrations().get(integration)
    if spec is None:
        return 404, {"error": "unknown integration"}
    if not _rate_ok(device):
        return 429, {"error": "too many deliveries; wait a few minutes"}
    request_id = body.get("request_id")
    request_id = str(request_id) if isinstance(request_id, str) and get_request(request_id) else None
    cookies = filter_cookies(body.get("cookies"), spec["domains"])
    if not cookies:
        return 400, {"error": "no cookies for this integration's host"}
    try:
        r = subprocess.run(_handler(spec), input=json.dumps(cookies), text=True,
                           capture_output=True, timeout=60,
                           env=dict(os.environ, HERALD_BRIDGE_DEVICE=device,
                                    HERALD_ROOT=str(config.ROOT), HERALD_HOME=str(config.HOME)))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return 500, {"error": f"handler failed ({type(exc).__name__})"}
    line = next((ln.strip() for ln in (r.stdout or r.stderr or "").splitlines() if ln.strip()), "")
    if any(c["value"] in line for c in cookies):
        line = ""
    if r.returncode != 0:
        _audit("bridge.cookies", integration, f"refused {len(cookies)} cookies from {device}: "
                                              f"{line[:120] or 'not accepted'}", device)
        return 422, {"error": line[:200] or "not accepted"}
    fulfil(integration)
    _audit("bridge.cookies", integration,
           f"kept {len(cookies)} cookies from {device}" + (f" for {request_id}" if request_id else ""),
           request_id or device)
    return 200, {"ok": True, "message": line[:200]}


# --------------------------------------------------------------------------
# Web Push

def vapid_keys() -> tuple[str, str]:
    """(private, public) as base64url, generated once into secrets.json."""
    import base64  # noqa: PLC0415
    private = config.secret("bridge.push.vapid_private")
    public = config.secret("bridge.push.vapid_public")
    if private and public:
        return private, public
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415
    with _lock("vapid"):
        config._secrets = None
        private = config.secret("bridge.push.vapid_private")
        public = config.secret("bridge.push.vapid_public")
        if private and public:
            return private, public
        key = ec.generate_private_key(ec.SECP256R1())
        raw = key.private_numbers().private_value.to_bytes(32, "big")
        point = key.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
        b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")  # noqa: E731
        private, public = b64(raw), b64(point)
        config.set_secret("bridge.push.vapid_private", private)
        config.set_secret("bridge.push.vapid_public", public)
    return private, public


def subscriptions() -> dict[str, dict]:
    config._secrets = None
    value = config.secret("bridge.push.subscriptions") or {}
    return value if isinstance(value, dict) else {}


def _push_host_ok(endpoint: str) -> bool:
    from urllib.parse import urlsplit  # noqa: PLC0415
    p = urlsplit(endpoint or "")
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.port not in (None, 443):
        return False
    allowed = list(PUSH_HOSTS) + list(config.get("bridge.push.extra_hosts") or [])
    host = p.hostname.lower()
    return any(host == a or (a.startswith("*.") and host.endswith(a[1:])) for a in allowed)


def subscribe(device: str, subscription, name: str = "") -> str:
    """Keep one browser's push subscription. Returns its id."""
    if not isinstance(subscription, dict):
        raise ValueError("no subscription")
    endpoint = subscription.get("endpoint")
    keys = subscription.get("keys") or {}
    if not isinstance(endpoint, str) or not _push_host_ok(endpoint):
        raise ValueError("that push service is not one Herald sends to")
    if not all(isinstance(keys.get(k), str) and 8 <= len(keys[k]) <= 200 for k in ("p256dh", "auth")):
        raise ValueError("the subscription has no usable keys")
    sid = "s" + _sha(endpoint)[:10]
    name = re.sub(r"[^\w .@()-]", "", name or "")[:60] or "browser"
    config.set_secret(f"bridge.push.subscriptions.{sid}", {
        "endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]},
        "device": device, "name": name, "created": _now()})
    _audit("bridge.subscribe", f"bridge.push.subscriptions.{sid}",
           f"subscribed a browser to login pings ({name}, paired as {device})", sid)
    return sid


def unsubscribe(sid: str) -> bool:
    path = config.SECRETS_PATH
    data = json.loads(path.read_text()) if path.exists() else {}
    subs = (data.get("bridge") or {}).get("push", {}).get("subscriptions", {})
    if sid not in subs:
        return False
    subs.pop(sid)
    path.write_text(json.dumps(data, indent=2))
    os.chmod(path, 0o600)
    config._secrets = None
    return True


def _contact() -> str:
    url = public_url()
    return (config.get("bridge.push.contact") or (url if url and url.startswith("https://") else None)
            or "mailto:herald@localhost.invalid")


def ping(req: dict, *, session=None) -> int:
    """Push {id, integration} to every subscription. Returns how many took
    it; a subscription the push service says is gone (404/410) is removed."""
    subs = subscriptions()
    if not subs:
        return 0
    from py_vapid import Vapid02  # noqa: PLC0415
    from pywebpush import WebPushException, webpush  # noqa: PLC0415
    private, _ = vapid_keys()
    vapid = Vapid02.from_raw(private.encode())
    payload = json.dumps({"id": req["id"], "integration": req["integration"]})
    sent = 0
    for sid, sub in subs.items():
        if not isinstance(sub, dict) or not _push_host_ok(sub.get("endpoint", "")):
            continue
        try:
            webpush({"endpoint": sub["endpoint"], "keys": sub["keys"]}, payload,
                    vapid_private_key=vapid, vapid_claims={"sub": _contact()},
                    ttl=PUSH_TTL, timeout=15, requests_session=session,
                    headers={"Urgency": "high", "Topic": req["integration"][:32]})
            sent += 1
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                unsubscribe(sid)
                _audit("bridge.unsubscribe", f"bridge.push.subscriptions.{sid}",
                       f"the push service says subscription {sid} is gone", sid)
            else:
                print(f"herald-bridge: push to {sid} failed (HTTP {status})", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 -- one bad subscription must not stop the rest
            print(f"herald-bridge: push to {sid} failed ({type(exc).__name__})", file=sys.stderr)
    return sent


def push_page() -> str:
    _, public = vapid_keys()
    return PAGE_HTML.replace("{{VAPID}}", public)


def service_worker() -> str:
    """The worker, with each integration's title and login URL baked in. A
    push names an integration; what a tap opens comes from here, never from
    the push."""
    table = {n: {"title": s["title"], "login": s["login_url"]}
             for n, s in integrations().items() if s["login_url"]}
    return SW_JS.replace("{{INTEGRATIONS}}", json.dumps(table))


PAGE_HTML = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Herald login pings</title><meta name=vapid content="{{VAPID}}">
<style>body{font:16px system-ui;max-width:34rem;margin:2rem auto;padding:0 1rem}
input,button{font:inherit;padding:.4rem;margin:.2rem 0}#out{white-space:pre-wrap}</style>
</head><body><h1>Herald login pings</h1>
<p>When Herald needs you to sign in to Canvas, it sends this browser a
notification. Tapping it opens your Canvas login page. Subscribe once per
browser.</p>
<p><label>Pairing code (from <code>/pair</code> in chat) or device token<br>
<input id=code autocomplete=off size=32></label></p>
<p><label>Name for this browser<br><input id=name value="" size=32></label></p>
<p><button id=go>Subscribe</button></p><p id=out></p>
<script src="/push/page.js"></script></body></html>"""

PAGE_JS = r"""
const out = (t) => { document.getElementById('out').textContent = t; };
const b64 = (s) => { const p = '='.repeat((4 - s.length % 4) % 4);
  const raw = atob((s + p).replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0)); };
document.getElementById('go').addEventListener('click', async () => {
  try {
    if (!('serviceWorker' in navigator) || !('PushManager' in window))
      return out('This browser has no Web Push. In LibreWolf, set dom.push.enabled and dom.push.connection.enabled to true in about:config.');
    const entered = document.getElementById('code').value.trim();
    const name = document.getElementById('name').value.trim() || navigator.userAgent.slice(0, 60);
    let token = entered;
    if (/^[A-Za-z0-9]{4}-?[A-Za-z0-9]{4}$/.test(entered)) {
      const r = await fetch('/v1/pair', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                         body: JSON.stringify({code: entered, name: name + ' (push)'})});
      if (!r.ok) return out('That pairing code was not accepted.');
      token = (await r.json()).token;
    }
    if (await Notification.requestPermission() !== 'granted')
      return out('Notifications are blocked for this page; allow them and try again.');
    const reg = await navigator.serviceWorker.register('/push/sw.js', {scope: '/push/'});
    await navigator.serviceWorker.ready;
    const key = document.querySelector('meta[name=vapid]').content;
    let sub = await reg.pushManager.getSubscription();
    if (!sub) sub = await reg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: b64(key)});
    const r = await fetch('/v1/push/subscribe', {method: 'POST',
      headers: {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token},
      body: JSON.stringify({subscription: sub.toJSON(), name})});
    out(r.ok ? 'Subscribed. Herald can now ask this browser to sign in to Canvas.'
             : 'Herald refused the subscription: ' + ((await r.json()).error || r.status));
  } catch (e) { out('Could not subscribe: ' + e.name); }
});
"""

SW_JS = r"""
// Herald login pings. A push names an integration and a request id; what a
// tap opens comes only from this table, which Herald serves.
const INTEGRATIONS = {{INTEGRATIONS}};
self.addEventListener('push', (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = {}; }
  const spec = INTEGRATIONS[data.integration];
  if (!spec) return;
  event.waitUntil(self.registration.showNotification(spec.title, {
    body: 'Tap to log in.', tag: 'herald-' + data.integration, requireInteraction: true,
    data: {integration: data.integration}}));
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const spec = INTEGRATIONS[(event.notification.data || {}).integration];
  if (spec && spec.login.startsWith('https://')) event.waitUntil(clients.openWindow(spec.login));
});
"""


# --------------------------------------------------------------------------
# The listener

_failed_pairs: list[float] = []


class Handler(BaseHTTPRequestHandler):
    server_version = "herald-bridge"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Method and path only: no headers, no bodies, no query strings.
        sys.stderr.write(f"herald-bridge: {self.command} {self.path.split('?')[0]}\n")

    def _json(self, status: int, value: dict) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _cors(self):
        origin = self.headers.get("Origin") or ""
        # Extensions call from moz-extension:// origins; nothing else needs CORS.
        if origin.startswith(("moz-extension://", "chrome-extension://")):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Vary", "Origin")

    def _body(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n > MAX_BODY:
            return None
        try:
            value = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _page(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.rstrip("/") == "/healthz":
            return self._json(200, {"ok": True})
        if path in ("/push", "/push/"):
            return self._page(200, push_page().encode(), "text/html; charset=utf-8", {
                "Content-Security-Policy": "default-src 'none'; script-src 'self'; "
                                           "connect-src 'self'; style-src 'unsafe-inline'; "
                                           "base-uri 'none'; frame-ancestors 'none'"})
        if path == "/push/page.js":
            return self._page(200, PAGE_JS.encode(), "text/javascript; charset=utf-8")
        if path == "/push/sw.js":
            return self._page(200, service_worker().encode(), "text/javascript; charset=utf-8",
                              {"Service-Worker-Allowed": "/push/"})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        body = self._body()
        if body is None:
            return self._json(400, {"error": "bad request"})
        if path == "/v1/pair":
            now = _now()
            _failed_pairs[:] = [t for t in _failed_pairs if now - t < PAIR_MINUTES * 60]
            if len(_failed_pairs) >= FAILED_PAIRS_PER_WINDOW:
                return self._json(429, {"error": "too many attempts"})
            try:
                device, token = pair(str(body.get("code") or ""), str(body.get("name") or ""))
            except PermissionError:
                _failed_pairs.append(now)
                return self._json(403, {"error": "unknown or expired pairing code"})
            return self._json(200, {"device": device, "token": token})
        device = authenticate(self.headers.get("Authorization"))
        if device is None:
            return self._json(401, {"error": "unauthorized"})
        if path == "/v1/push/subscribe":
            try:
                sid = subscribe(device, body.get("subscription"), str(body.get("name") or ""))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            return self._json(200, {"ok": True, "subscription": sid})
        m = re.fullmatch(r"/v1/cookies/([a-z][a-z0-9_-]{0,31})", path)
        if m:
            status, reply = deliver(device, m[1], body)
            return self._json(status, reply)
        return self._json(404, {"error": "not found"})


def make_server(host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.stopping = threading.Event()
    return server


def serve(host: str | None = None, port: int | None = None) -> int:
    host = host or os.environ.get("HERALD_BRIDGE_HOST") or "0.0.0.0"
    port = int(port or os.environ.get("HERALD_BRIDGE_PORT") or config.get("bridge.port") or DEFAULT_PORT)
    if not integrations():
        print("herald-bridge: no integrations configured (bridge.integrations); nothing to serve",
              file=sys.stderr)
    server = make_server(host, port)
    print(f"herald-bridge: serving on {host}:{port} for {', '.join(integrations()) or 'nothing'}",
          file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stopping.set()
    return 0


def public_url() -> str | None:
    """Where the extension reaches the bridge (the ingress), if configured."""
    url = os.environ.get("HERALD_BRIDGE_URL") or config.get("bridge.url")
    return str(url).rstrip("/") if url else None
