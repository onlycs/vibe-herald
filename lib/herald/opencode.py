"""The OpenCode server's HTTP API, as Herald's `opencode` engine uses it.

This fork runs every model turn through an OpenCode server (v2 HTTP API) in
the same cluster instead of launching `claude` or `codex` as a subprocess. The
server owns the provider login (Claude through its `claude-agent` provider) and
the session transcripts; Herald owns the ledger, the tools and the rules.

This module is only the client: requests in, JSON out, and the event stream.
`think.py` is still the one place that starts a model turn, and it is the only
caller of `prompt()`. Everything else here (listing models, registering the MCP
server, deleting a private session) runs no inference.

Configuration, all under `engines.opencode` with environment overrides so the
container can be configured from a Kubernetes manifest:

    url        HERALD_OPENCODE_URL        default http://opencode.assistant.svc.cluster.local
    user       HERALD_OPENCODE_USER       default opencode
    password   OPENCODE_SERVER_PASSWORD   (secret; also secrets.json opencode.password)
    location   HERALD_OPENCODE_LOCATION   the directory sessions are created in on
                                          the OpenCode server, default /data/herald.
                                          It must exist there: OpenCode answers 404
                                          LocationNotFoundError otherwise (LocationMissing)
    model      HERALD_OPENCODE_MODEL      default claude-agent/opus

How sessions reach Herald's files is `mcp_url`/`HERALD_MCP_URL`: the address
of `bin/herald-mcp` as the OpenCode server sees it. See docs/architecture.md,
"The OpenCode engine".
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from urllib.parse import quote

import requests
import urllib3

from . import config

DEFAULT_URL = "http://opencode.assistant.svc.cluster.local"
DEFAULT_MODEL = "claude-agent/opus"
DEFAULT_LOCATION = "/data/herald"
DEFAULT_MCP_URL = "http://herald.assistant.svc.cluster.local:8790/mcp"

# The MCP server names sessions see. Tool names arrive as `<server>_<tool>`,
# which is also the permission action OpenCode checks.
MCP_NAME = "herald"
MCP_PRIVATE_NAME = "herald-private"

# Herald's effort names onto the claude-agent provider's variants. A model
# whose catalog lists no variants gets none.
VARIANTS = {"minimal": "low", "low": "low", "medium": "medium", "high": "high",
            "xhigh": "xhigh", "max": "max", "ultra": "max"}


class OpenCodeError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class LocationMissing(OpenCodeError):
    """The OpenCode server is up and accepted the password, but the directory
    Herald's sessions live in does not exist on *its* filesystem. OpenCode does
    not create it; it answers 404 LocationNotFoundError until someone does."""

    def __init__(self, directory: str):
        super().__init__(
            f"The OpenCode server has no directory {directory}: create "
            f"HERALD_OPENCODE_LOCATION ({directory}) on the OpenCode server "
            f"(e.g. `mkdir -p {directory}` in its pod or init container).", status=404)
        self.directory = directory


def _setting(key: str, env: str, default=None):
    value = os.environ.get(env)
    if value:
        return value
    value = config.get(f"engines.opencode.{key}")
    return value if value not in (None, "") else default


def base_url() -> str:
    return str(_setting("url", "HERALD_OPENCODE_URL", DEFAULT_URL)).rstrip("/")


def location() -> str:
    return str(_setting("location", "HERALD_OPENCODE_LOCATION", DEFAULT_LOCATION))


def default_model() -> str:
    return str(_setting("model", "HERALD_OPENCODE_MODEL", DEFAULT_MODEL))


def mcp_url() -> str:
    return str(_setting("mcp_url", "HERALD_MCP_URL", DEFAULT_MCP_URL))


def password() -> str | None:
    return os.environ.get("OPENCODE_SERVER_PASSWORD") or config.secret("opencode.password")


def model_ref(model: str | None, effort: str | None = None) -> dict:
    """`provider/model` (or a bare model on the default provider) as a Model.Ref."""
    model = model or default_model()
    if "/" in model:
        provider, model_id = model.split("/", 1)
    else:
        provider = default_model().split("/", 1)[0]
        model_id = model
    ref = {"providerID": provider, "id": model_id}
    variant = VARIANTS.get((effort or "").lower())
    if variant:
        ref["variant"] = variant
    return ref


def ref_name(ref: dict | None) -> str | None:
    if not ref:
        return None
    return f"{ref.get('providerID')}/{ref.get('id')}"


class Client:
    """One OpenCode server. Thread-safe: `requests.Session` is used per call."""

    def __init__(self, url: str | None = None, *, user: str | None = None,
                 password_: str | None = None, timeout: float = 30):
        self.url = (url or base_url()).rstrip("/")
        self.auth = (user or str(_setting("user", "HERALD_OPENCODE_USER", "opencode")),
                     password_ if password_ is not None else (password() or ""))
        self.timeout = timeout

    # -- plumbing ---------------------------------------------------------
    def _request(self, method: str, path: str, *, params=None, body=None,
                 data: bytes | None = None, timeout: float | None = None,
                 headers: dict | None = None):
        try:
            r = requests.request(
                method, self.url + path, params=params,
                json=body if data is None else None, data=data, auth=self.auth,
                headers=headers, timeout=timeout or self.timeout)
        except requests.RequestException as exc:
            raise OpenCodeError(f"OpenCode server unreachable at {self.url}: {exc}") from exc
        if r.status_code >= 400:
            detail = r.text[:500]
            try:
                payload = r.json()
                if isinstance(payload, dict) and payload.get("_tag") == "LocationNotFoundError":
                    raise LocationMissing(str((payload.get("location") or {}).get("directory")
                                              or (params or {}).get("location[directory]") or location()))
                detail = payload.get("message") or payload.get("error") or detail
                if isinstance(detail, dict):
                    detail = detail.get("message") or json.dumps(detail)[:500]
            except ValueError:
                pass
            raise OpenCodeError(f"OpenCode {method} {path}: HTTP {r.status_code}: {detail}",
                                status=r.status_code)
        if r.status_code == 204 or not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text

    @staticmethod
    def _loc(directory: str | None) -> dict:
        return {"location[directory]": directory} if directory else {}

    # -- read-only --------------------------------------------------------
    def info(self) -> dict:
        return self._request("GET", "/api/info") or {}

    def models(self, directory: str | None = None) -> list[dict]:
        return (self._request("GET", "/api/model", params=self._loc(directory)) or {}).get("data") or []

    def session(self, session_id: str) -> dict:
        return (self._request("GET", f"/api/session/{quote(session_id)}") or {}).get("data") or {}

    def messages(self, session_id: str, *, limit: int = 50, order: str = "desc") -> list[dict]:
        out = self._request("GET", f"/api/session/{quote(session_id)}/message",
                            params={"limit": str(limit), "order": order}) or {}
        return out.get("data") or []

    def mcp_status(self, directory: str | None = None) -> list[dict]:
        return (self._request("GET", "/api/mcp", params=self._loc(directory)) or {}).get("data") or []

    # -- sessions ---------------------------------------------------------
    def create_session(self, *, directory: str, title: str | None = None,
                       model: dict | None = None, permissions: list[dict] | None = None,
                       metadata: dict | None = None) -> dict:
        body = {"location": {"directory": directory}}
        if title:
            body["title"] = title
        if model:
            body["model"] = model
        if permissions is not None:
            body["permissions"] = permissions
        if metadata:
            body["metadata"] = metadata
        return (self._request("POST", "/api/session", body=body) or {}).get("data") or {}

    def delete_session(self, session_id: str) -> None:
        try:
            self._request("DELETE", f"/api/session/{quote(session_id)}")
        except OpenCodeError as exc:
            if exc.status != 404:
                raise

    def switch_model(self, session_id: str, model: dict) -> None:
        self._request("POST", f"/api/session/{quote(session_id)}/model", body={"model": model})

    def set_instruction(self, session_id: str, key: str, value: str) -> None:
        self._request("PUT", f"/api/experimental/session/{quote(session_id)}/instructions/entries/{quote(key, safe='')}",
                      body={"value": value})

    def prompt(self, session_id: str, text: str, *, delivery: str = "steer",
               files: list[dict] | None = None, message_id: str | None = None) -> dict:
        body: dict = {"text": text, "delivery": delivery}
        if files:
            body["files"] = files
        if message_id:
            body["id"] = message_id
        return (self._request("POST", f"/api/session/{quote(session_id)}/prompt", body=body) or {}).get("data") or {}

    def revert(self, session_id: str, message_id: str) -> None:
        """Remove `message_id` and everything after it from the session (the
        conversation only: files are left as they are). Stage, then commit."""
        base = f"/api/session/{quote(session_id)}/revert"
        self._request("POST", f"{base}/stage", body={"messageID": message_id, "files": False})
        self._request("POST", f"{base}/commit", body={})

    def interrupt(self, session_id: str) -> bool:
        out = self._request("POST", f"/api/session/{quote(session_id)}/interrupt") or {}
        return bool(out.get("interrupted"))

    def set_permissions(self, session_id: str, rules: list[dict]) -> None:
        """Replace a session's permission ruleset (last matching rule wins)."""
        self._request("PATCH", f"/api/session/{quote(session_id)}", body={"permissions": rules})

    def set_environment(self, session_id: str, variables: dict) -> None:
        """Replace the environment the session's shell commands run with."""
        self._request("PUT", f"/api/session/{quote(session_id)}/environment",
                      body={"variables": {str(k): str(v) for k, v in variables.items()}})

    def fork(self, session_id: str, before: str | None = None) -> dict:
        body = {"before": before} if before else {}
        return (self._request("POST", f"/api/session/{quote(session_id)}/fork", body=body) or {}).get("data") or {}

    def busy(self, session_id: str) -> bool:
        t = (self.session(session_id).get("time") or {})
        return bool(t.get("busy")) and (not t.get("idle") or t["busy"] > t["idle"])

    # -- shell on the server (no model) -----------------------------------
    def shell(self, command: str, *, directory: str, timeout_ms: int = 300_000) -> dict:
        return (self._request("POST", "/api/shell", params=self._loc(directory),
                              body={"command": command, "timeout": timeout_ms}) or {}).get("data") \
            or (self._request("GET", "/api/shell", params=self._loc(directory)) or {})

    def shell_status(self, shell_id: str, *, directory: str) -> dict:
        out = self._request("GET", f"/api/shell/{quote(shell_id)}", params=self._loc(directory)) or {}
        return out.get("data") or out

    def shell_output(self, shell_id: str, *, directory: str) -> str:
        out = self._request("GET", f"/api/shell/{quote(shell_id)}/output", params=self._loc(directory)) or {}
        data = out.get("data") if isinstance(out, dict) else out
        if isinstance(data, dict):
            return str(data.get("text") or data.get("output") or data.get("content") or "")
        return str(data or "")

    def run_shell(self, command: str, *, directory: str, timeout: float = 300) -> tuple[int | None, str]:
        """Run one command on the OpenCode server and wait. (exit code, output)."""
        started = self.shell(command, directory=directory, timeout_ms=int(timeout * 1000))
        sid = started.get("id") or (started.get("info") or {}).get("id")
        if not sid:
            raise OpenCodeError("the OpenCode server did not start the command")
        deadline = time.monotonic() + timeout + 30
        while time.monotonic() < deadline:
            info = self.shell_status(sid, directory=directory)
            info = info.get("info") or info
            if info.get("status") not in (None, "running", "pending"):
                return info.get("exit"), self.shell_output(sid, directory=directory)
            time.sleep(1)
        raise OpenCodeError("the command on the OpenCode server did not finish in time")

    # -- MCP --------------------------------------------------------------
    def put_mcp(self, name: str, config_: dict, directory: str) -> None:
        self._request("PUT", f"/api/experimental/mcp/{quote(name, safe='')}",
                      params=self._loc(directory), body={"config": config_})

    # -- events -----------------------------------------------------------
    def events(self, stop: threading.Event | None = None,
               read_timeout: float = 60) -> Iterator[dict]:
        """Server-sent events, decoded, until `stop` is set or the stream ends.

        The server sends a heartbeat comment every few seconds, so a read that
        waits `read_timeout` with nothing at all means the connection is gone.
        Raises OpenCodeError on a broken stream; the caller reconnects.
        """
        try:
            r = requests.get(self.url + "/api/event", auth=self.auth, stream=True,
                             timeout=(self.timeout, read_timeout),
                             headers={"Accept": "text/event-stream"})
        except requests.RequestException as exc:
            raise OpenCodeError(f"OpenCode event stream unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise OpenCodeError(f"OpenCode event stream: HTTP {r.status_code}", status=r.status_code)
        data: list[str] = []
        try:
            for raw in _lines(r):
                if stop is not None and stop.is_set():
                    return
                if raw is None:
                    continue
                if raw == "":
                    if data:
                        try:
                            yield json.loads("\n".join(data))
                        except ValueError:
                            pass
                        data = []
                    else:
                        yield {"type": "heartbeat"}
                    continue
                if raw.startswith(":"):
                    yield {"type": "heartbeat"}
                    continue
                if raw.startswith("data:"):
                    data.append(raw[5:].lstrip(" "))
        except (requests.RequestException, urllib3.exceptions.HTTPError, OSError) as exc:
            # read1 on the raw stream raises urllib3's errors (a read timeout
            # when heartbeats stop) and socket errors, not requests' own.
            raise OpenCodeError(f"OpenCode event stream broke: {exc}") from exc
        finally:
            r.close()


def _lines(response) -> Iterator[str]:
    """Lines of a streaming response as soon as each arrives.

    `iter_lines()` reads 512-byte chunks and holds a short event until more
    bytes come, which on an event stream means until the next heartbeat.
    `read1` returns whatever has arrived."""
    raw = response.raw
    raw.decode_content = True
    buf = b""
    while True:
        chunk = raw.read1(65536) if hasattr(raw, "read1") else raw.read(1)
        if not chunk:
            if buf:
                yield buf.decode("utf-8", "replace").rstrip("\r")
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            yield line.decode("utf-8", "replace").rstrip("\r")


# --------------------------------------------------------------------------
# What a Herald session may use on the OpenCode server.
# --------------------------------------------------------------------------

def permissions(*, private: bool = False, lean: bool = False) -> list[dict]:
    """The ruleset every Herald session is created with.

    The last matching rule wins. Everything is denied, then only Herald's own
    MCP tools (which run in Herald's container, behind Herald's guard) and the
    read-only web tools are allowed. The OpenCode server's built-in shell and
    file tools would act on the OpenCode server's disk, where none of Herald's
    files are and none of its rules apply.
    """
    rules = [{"action": "*", "resource": "*", "effect": "deny"}]
    if lean:
        return rules
    server = MCP_PRIVATE_NAME if private else MCP_NAME
    rules += [{"action": f"{server}_*", "resource": "*", "effect": "allow"},
              {"action": "webfetch", "resource": "*", "effect": "allow"},
              {"action": "websearch", "resource": "*", "effect": "allow"}]
    return rules


_registered: dict[tuple, float] = {}
_registered_lock = threading.Lock()
_REGISTER_TTL = 300


def mcp_token(private: bool = False) -> str | None:
    key = "HERALD_MCP_PRIVATE_TOKEN" if private else "HERALD_MCP_TOKEN"
    value = os.environ.get(key)
    if value:
        return value
    return config.secret("mcp.private_token" if private else "mcp.token")


def ensure_mcp(client: Client, *, private: bool = False, force: bool = False) -> None:
    """Register Herald's MCP server at the Herald location, at most every few
    minutes. A runtime registration does not survive an OpenCode restart, so
    this runs before turns rather than once at boot; PUT replaces, so it is
    idempotent."""
    name = MCP_PRIVATE_NAME if private else MCP_NAME
    directory = location()
    token = mcp_token(private)
    if not token:
        raise OpenCodeError(
            "Herald's MCP token is not set (HERALD_MCP_TOKEN, or secrets.json mcp.token); "
            "OpenCode sessions would have no way to reach Herald's files.")
    url = mcp_url()
    if private:
        url = url.rstrip("/") + "-private" if url.endswith("/mcp") else url
    key = (client.url, directory, name, url, token)
    now = time.monotonic()
    with _registered_lock:
        if not force and now - _registered.get(key, -1e9) < _REGISTER_TTL:
            return
    client.put_mcp(name, {"type": "remote", "url": url, "oauth": False,
                          "headers": {"Authorization": f"Bearer {token}"},
                          "timeout": {"execution": 3_600_000}},
                   directory)
    with _registered_lock:
        _registered[key] = now


def catalog(client: Client | None = None) -> list[dict]:
    """Models as Herald's pickers want them: `provider/model`, name, efforts."""
    client = client or Client()
    providers = config.get("engines.opencode.providers") or [default_model().split("/", 1)[0]]
    rows = []
    for m in client.models(location()):
        if providers and m.get("providerID") not in providers:
            continue
        if m.get("enabled") is False or m.get("status") not in (None, "active"):
            continue
        variants = [v.get("id") for v in m.get("variants") or [] if isinstance(v, dict) and v.get("id")]
        rows.append({"engine": "opencode", "model": f"{m['providerID']}/{m['id']}",
                     "name": m.get("name") or m["id"], "efforts": variants,
                     "context_window": (m.get("limit") or {}).get("context")})
    return rows
