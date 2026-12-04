"""Canvas errors and the HTTP helpers that keep response bodies and
credentials out of every error message.

Canvas is reached with the browser session cookie the user's own login
created, replayed against /api/v1 (see session.py). There is no API token:
UMD students cannot count on being allowed to make one. How the cookie
arrives and how a lapsed one is renewed are in session.py and recovery.py.
"""
from __future__ import annotations

import json
from urllib.parse import urlsplit

import requests
from herald import config

#: UMD's Canvas ("ELMS"). `canvas.base_url` overrides it.
DEFAULT_BASE = "https://umd.instructure.com"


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


GUARD = "while(1);"


def checked_json(response, *, auth=False):
    # Neither a response body nor a requests exception is safe to log here.
    if response.status_code in (400, 401) and auth:
        raise AuthRequired("Canvas authorization expired or was revoked; reconnect Canvas")
    if not 200 <= response.status_code < 300:
        raise CanvasError(f"Canvas returned HTTP {response.status_code}")
    try:
        text = response.text
    except (AttributeError, TypeError, ValueError):
        text = None
    if isinstance(text, str):
        # Cookie-authenticated API responses carry Canvas's JSON guard. Strip
        # it only when it is actually there.
        body = text[len(GUARD):] if text.startswith(GUARD) else text
        try:
            return json.loads(body)
        except ValueError:
            raise CanvasError("Canvas returned an invalid JSON response") from None
    try:
        return response.json()
    except ValueError:
        raise CanvasError("Canvas returned an invalid JSON response") from None


def http(session, method, url, **kwargs):
    try:
        return session.request(method, url, timeout=30, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise CanvasError("Canvas network request failed") from None
