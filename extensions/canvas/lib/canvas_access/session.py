"""The browser session cookie, replayed against Canvas's API.

Canvas accepts the cookie its own web login sets (`canvas_session`) on
/api/v1, as long as a write also carries the CSRF token from the
`_csrf_token` cookie in `X-CSRF-Token`. That is the whole transport: no API
token, no OAuth. Cookies live in `canvas.auth_dir` (default
$HERALD_HOME/canvas, mode 700) as session.json, never in secrets.json, a log
or a model's context, and every Set-Cookie Canvas answers with is saved, so
a rotated session cookie is kept.

Details that each cost a failure somewhere (from upstream herald-canvas and
from Angad's own Canvas client):

- No Authorization header at all. An empty `Bearer` makes Canvas reject the
  request instead of falling back to the cookie, and `requests` would add a
  Basic header from ~/.netrc, so the session ignores the environment.
- No `_csrf_token` cookie held: a plain GET of the Canvas root with the
  session cookie sets one.
- A 422 on a write is usually a stale CSRF token: refresh it once and replay.
- `while(1);` is stripped only when present (auth.checked_json).
- Expired looks like 401, a redirect to the login page or off Canvas, any
  redirect from /api/v1/users/self, or an HTML page where JSON was expected.

How a cookie gets here: `connect()` (the user pasted it, see
`herald-canvas connect`) or `save_browser()` (recovery.py exported it from
its headless browser after an SSO round trip).
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import unquote, urlsplit

import requests
from herald import config
from .auth import AuthRequired, CanvasError, base_url, checked_json, http, origin

#: Cookies that carry a Canvas login. A bare pasted value is canvas_session.
SESSION_COOKIES = ("canvas_session", "_normandy_session", "_legacy_normandy_session")
#: Set-Cookie attributes someone might paste along with the cookie.
ATTRIBUTES = {"path", "domain", "expires", "max-age", "secure", "httponly", "samesite",
              "priority", "partitioned"}


def auth_dir() -> Path:
    value = config.get("canvas.auth_dir")
    return Path(os.path.expanduser(str(value))) if value else config.HOME / "canvas"


def parse_cookies(text: str) -> dict[str, str]:
    """A pasted cookie as {name: value}.

    Accepts a bare canvas_session value, a `name=value; name=value` header,
    a `Cookie: ...` line, or a Set-Cookie line (its attributes are dropped).
    Raises ValueError with a message that never repeats the input."""
    s = (text or "").strip().strip("'\"")
    if s.lower().startswith("cookie:") or s.lower().startswith("set-cookie:"):
        s = s.split(":", 1)[1].strip()
    if not s:
        raise ValueError("nothing was pasted")
    if "=" not in s:
        if any(c.isspace() for c in s) or ";" in s:
            raise ValueError("that does not look like a cookie value")
        return {"canvas_session": s}
    out = {}
    for part in s.split(";"):
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        name = name.strip()
        if not sep:
            if name.lower() in ATTRIBUTES:
                continue
            raise ValueError("that does not look like a cookie header")
        if name.lower() in ATTRIBUTES:
            continue
        if not name or any(c.isspace() for c in name) or any(c.isspace() for c in value.strip()):
            raise ValueError("that does not look like a cookie header")
        out[name] = value.strip().strip('"')
    if not any(n in out for n in SESSION_COOKIES):
        raise ValueError("there is no canvas_session cookie in it")
    return out


class SessionStore:
    def __init__(self, directory=None, base_url_=None, session=None):
        self.directory = Path(directory) if directory else auth_dir()
        self.base = origin(base_url_) if base_url_ else base_url()
        self.host = urlsplit(self.base).hostname
        self.session = session or requests.Session()
        # Never let the environment add credentials (~/.netrc, proxies).
        self.session.trust_env = False

    # -- storage ----------------------------------------------------------
    @contextmanager
    def locked(self, name="session", blocking=True):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        fd = os.open(self.directory / (name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                raise CanvasError("Canvas sign-in is already running") from None
            yield
        finally:
            os.close(fd)

    def exists(self) -> bool:
        return (self.directory / "session.json").is_file()

    def read(self):
        try:
            record = json.loads((self.directory / "session.json").read_text())
        except (OSError, ValueError):
            raise AuthRequired("Canvas is not connected: send Herald your canvas_session "
                               "cookie (herald-canvas connect)") from None
        if record.get("base_url") != self.base:
            raise AuthRequired("The saved Canvas session belongs to a different institution")
        return record

    def save(self, cookies):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="session-", dir=self.directory)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"base_url": self.base, "cookies": cookies, "updated_at": time.time()}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.directory / "session.json")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _ours(self, cookie) -> bool:
        domain = str(cookie.get("domain", "")).lstrip(".")
        return domain == self.host or self.host.endswith("." + domain)

    # -- the transport ----------------------------------------------------
    def _jar(self, cookies):
        jar = requests.cookies.RequestsCookieJar()
        for c in cookies:
            expires = c.get("expires", -1)
            jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"),
                    secure=c.get("secure", True), expires=int(expires) if expires and expires > 0 else None,
                    rest={"HttpOnly": c.get("httpOnly", False), "SameSite": c.get("sameSite", "Lax")})
        return jar

    def _dump(self):
        out = []
        for c in self.session.cookies:
            out.append({"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
                        "expires": c.expires or -1, "secure": c.secure,
                        "httpOnly": bool(c._rest.get("HttpOnly", False)),
                        "sameSite": {"strict": "Strict", "none": "None"}.get(
                            str(c._rest.get("SameSite", "Lax")).lower(), "Lax")})
        return out

    def _csrf(self):
        return next((unquote(c.value) for c in self.session.cookies if c.name == "_csrf_token"), None)

    def _expired(self, path, response) -> bool:
        status = response.status_code
        if status == 401:
            return True
        if 300 <= status < 400:
            if path.rstrip("/") == "/api/v1/users/self":
                return True
            target = urlsplit(response.headers.get("Location", ""))
            return (target.hostname not in (None, self.host)
                    or target.path.rstrip("/") in ("/login", "/login/canvas", "/login/saml", "/login/cas"))
        return "text/html" in response.headers.get("Content-Type", "")

    def _refresh_csrf(self):
        """A plain GET of the Canvas root sets `_csrf_token` for a live session."""
        response = http(self.session, "GET", self.base + "/",
                        headers={"Accept": "text/html"})
        if response.status_code in (301, 302, 303, 307, 308, 401) and self._expired("/", response):
            raise AuthRequired("Canvas session expired")
        return self._csrf()

    def _send(self, method, path, **kwargs):
        method = method.upper()
        headers = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
        write = method not in ("GET", "HEAD")
        if write:
            csrf = self._csrf() or self._refresh_csrf()
            if not csrf:
                raise AuthRequired("Canvas did not issue a CSRF token for this session")
            headers.update({"X-CSRF-Token": csrf, "Origin": self.base, "Referer": self.base + "/"})
        response = http(self.session, method, self.base + path, headers=headers, **kwargs)
        if write and response.status_code == 422:
            # Usually a stale token. Refresh once and replay; never more.
            csrf = self._refresh_csrf()
            if csrf:
                headers["X-CSRF-Token"] = csrf
                response = http(self.session, method, self.base + path, headers=headers, **kwargs)
        return response

    def request(self, method, path, **kwargs):
        if not path.startswith("/api/v1/") or "?" in path or "#" in path:
            raise PermissionError("Use a Canvas API path and separate parameters")
        with self.locked():
            record = self.read()
            original = record.get("cookies", [])
            # Keep SSO cookies on disk for recovery, but send Canvas only its own.
            canvas = [c for c in original if self._ours(c)]
            self.session.cookies = self._jar(canvas)
            self.session.headers.pop("Authorization", None)
            try:
                response = self._send(method, path, **kwargs)
            finally:
                # Requests has applied Set-Cookie, including a rotated session.
                self.save([c for c in original if not self._ours(c)] + self._dump())
            if self._expired(path, response):
                raise AuthRequired("Canvas session expired")
            return response

    # -- getting a session --------------------------------------------------
    def connect(self, text: str) -> dict:
        """Check a pasted cookie against /api/v1/users/self and keep it only
        if Canvas says who it belongs to. Returns {"name": ..., "id": ...}."""
        pasted = parse_cookies(text)
        cookies = [{"name": n, "value": v, "domain": self.host, "path": "/", "expires": -1,
                    "secure": True, "httpOnly": True, "sameSite": "Lax"} for n, v in pasted.items()]
        with self.locked():
            self.session.cookies = self._jar(cookies)
            self.session.headers.pop("Authorization", None)
            response = self._send("GET", "/api/v1/users/self")
            if self._expired("/api/v1/users/self", response):
                raise AuthRequired("Canvas did not accept that cookie (expired, or from another "
                                   "browser session that has since logged out)")
            user = checked_json(response)
            if not isinstance(user, dict) or not isinstance(user.get("id"), int):
                raise AuthRequired("Canvas did not say who that cookie belongs to")
            try:
                self._refresh_csrf()
            except (AuthRequired, CanvasError):
                pass  # reads work without it; a write fetches it again
            kept = []
            try:
                kept = [c for c in self.read().get("cookies", []) if not self._ours(c)]
            except AuthRequired:
                pass
            self.save(kept + self._dump())
        return {"id": user["id"], "name": user.get("name") or user.get("short_name") or ""}

    def save_browser(self, cookies):
        """Cookies exported from recovery.py's browser context."""
        with self.locked():
            self.save([{k: c.get(k) for k in ("name", "value", "domain", "path", "expires",
                                               "secure", "httpOnly", "sameSite")}
                       for c in cookies])

    def cookies_for_browser(self):
        """The saved cookies in Playwright's add_cookies shape (all of them:
        the SSO ones are what make a silent round trip possible)."""
        try:
            record = self.read()
        except AuthRequired:
            return []
        out = []
        for c in record.get("cookies", []):
            item = {"name": c["name"], "value": c["value"], "domain": c["domain"],
                    "path": c.get("path") or "/", "secure": bool(c.get("secure", True)),
                    "httpOnly": bool(c.get("httpOnly", False)),
                    "sameSite": c.get("sameSite") if c.get("sameSite") in ("Strict", "Lax", "None") else "Lax"}
            if c.get("expires") and c["expires"] > 0:
                item["expires"] = c["expires"]
            out.append(item)
        return out
