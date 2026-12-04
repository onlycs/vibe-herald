"""Canvas authorization: a personal access token, and the HTTP helpers that
keep response bodies and credentials out of every error message.

Upstream logged in through a real browser on the server (a noVNC page on the
tailnet, a keepalive timer renewing cookies every ten minutes), with a QR
mobile-OAuth path beside it. Neither fits a container: there is no display,
no Tailscale serve, and nobody to finish Duo on a timer. A personal access
token is what Canvas offers for exactly this, so it is the only path here:

    Canvas > Account > Settings > Approved Integrations > + New Access Token

stored as the secret `canvas.token` and sent as `Authorization: Bearer`.
It lasts until its expiry date (or forever, if none is set), and when Canvas
rejects it the collectors say so once and stop, rather than retrying a dead
credential every half hour.
"""
from __future__ import annotations

import json
from urllib.parse import urlsplit

import requests
from herald import config

#: UMD's Canvas ("ELMS"). `canvas.base_url` overrides it.
DEFAULT_BASE = "https://umd.instructure.com"

NEW_TOKEN = ("create one in Canvas (Account > Settings > Approved Integrations > "
             "New Access Token) and store it with `herald secret request canvas.token`")


class AuthRequired(RuntimeError):
    pass


class CanvasError(RuntimeError):
    pass


def origin(value):
    p = urlsplit(value)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.port:
        raise ValueError("Canvas requires an HTTPS origin without credentials or a port")
    if p.path not in ("", "/") or p.query or p.fragment:
        raise ValueError("Canvas base URL must contain only the HTTPS origin")
    return f"https://{p.hostname.lower()}"


def base_url():
    return origin(config.get("canvas.base_url") or DEFAULT_BASE)


def checked_json(response, *, auth=False):
    # Neither a response body nor a requests exception is safe to log here.
    if response.status_code in (400, 401) and auth:
        raise AuthRequired("Canvas authorization expired or was revoked; reconnect Canvas")
    if not 200 <= response.status_code < 300:
        raise CanvasError(f"Canvas returned HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        # Some API responses carry Canvas's JSON guard.
        try:
            text = response.text
            if not text.startswith("while(1);"):
                raise ValueError
            return json.loads(text[len("while(1);"):])
        except (ValueError, TypeError):
            raise CanvasError("Canvas returned an invalid JSON response") from None


def http(session, method, url, **kwargs):
    try:
        return session.request(method, url, timeout=30, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise CanvasError("Canvas network request failed") from None


class PersonalToken:
    """The token source `Client` asks before each request.

    `access_token(rejected=...)` is the interface the client uses to retry a
    401 once. A personal token cannot be refreshed, so a rejection of the token
    we hold is final: the user has to make a new one.
    """

    def __init__(self, base_url_=None, token=None):
        self.base = origin(base_url_) if base_url_ else base_url()
        self._token = token

    def access_token(self, rejected=None):
        token = self._token or config.secret("canvas.token")
        if not token:
            raise AuthRequired(f"Canvas has no access token: {NEW_TOKEN}")
        if rejected is not None and rejected == token:
            raise AuthRequired(f"Canvas rejected canvas.token (expired or revoked): {NEW_TOKEN}")
        return token
