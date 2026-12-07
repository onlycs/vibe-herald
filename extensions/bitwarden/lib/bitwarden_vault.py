"""The vault: Bitwarden's `bw` CLI against a self-hosted Vaultwarden, read only.

Three rules, each checked here rather than trusted to callers:

- **Read only.** `_run` refuses every `bw` subcommand except the ones that
  log in, unlock, lock, sync and read (`ALLOWED`); `bw create/edit/delete/
  restore/move/share/import/send...` cannot be run through this module.
- **Locked between uses.** `unlocked()` unlocks with the master password,
  yields, and locks again in `finally`. The session key exists only in this
  process's memory and in the environment of the `bw` children it starts;
  it is never on a command line (`/proc/<pid>/cmdline` is world-readable)
  and never on disk.
- **No value leaves through an error.** `bw`'s own messages are reduced to a
  fixed vocabulary (`_classify`), and nothing here prints.

Secrets (secrets.json, through `herald secret request`): `bitwarden.client_id`
and `bitwarden.client_secret` (the account's personal API key, for `bw login
--apikey`) and `bitwarden.master_password` (for `bw unlock`). Settings:
`bitwarden.server_url` (the Vaultwarden URL), `bitwarden.cli` (default
`bw`), `bitwarden.data_dir` (default `$HERALD_HOME/bitwarden`: `cli/` is
bw's own data, `index.json` the cached index, `counters.json` passkey sign
counters).

The index (`refresh_index`, `load_index`) is what a session may read freely:
each item's id, name, type, URIs, username, and *whether* it has a password,
notes, a one-time code or passkeys (with their site), plus custom field
names. Never a value.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import time
import urllib.parse
import uuid

from herald import browse_login, config

ALLOWED = {"status", "config", "login", "logout", "unlock", "lock", "sync", "list", "get"}
TYPES = {1: "login", 2: "note", 3: "card", 4: "identity", 5: "ssh-key"}
# Bitwarden URI match types.
DOMAIN, HOST, STARTS_WITH, EXACT, REGEX, NEVER = 0, 1, 2, 3, 4, 5


class VaultError(RuntimeError):
    """Something about the vault failed. The message never holds a value."""


class NotConfigured(VaultError):
    pass


# --- settings --------------------------------------------------------------------

def data_dir() -> pathlib.Path:
    d = pathlib.Path(str(config.get("bitwarden.data_dir") or (config.HOME / "bitwarden"))).expanduser()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def server_url() -> str:
    url = str(config.get("bitwarden.server_url") or "").strip().rstrip("/")
    if not url.startswith("https://") and not url.startswith("http://127.0.0.1") \
            and not url.startswith("http://localhost"):
        raise NotConfigured("set bitwarden.server_url to the Vaultwarden address (https://...)")
    return url


def cli() -> str:
    exe = str(config.get("bitwarden.cli") or "bw")
    found = shutil.which(exe)
    if not found:
        raise NotConfigured(f"`{exe}` is not installed (the image ships it; elsewhere install "
                            "Bitwarden's CLI and set bitwarden.cli)")
    return found


def _secret(name: str) -> str:
    config._secrets = None              # another process may have stored it since
    value = config.secret(f"bitwarden.{name}")
    if not isinstance(value, str) or not value.strip():
        raise NotConfigured(f"secrets.json has no bitwarden.{name}; store it with "
                            f"`herald secret request bitwarden.{name}`")
    return value.strip() if name != "master_password" else value


def missing() -> list[str]:
    """What setup still needs, by name."""
    out = []
    if not str(config.get("bitwarden.server_url") or "").strip():
        out.append("setting bitwarden.server_url")
    for name in ("client_id", "client_secret", "master_password"):
        v = config.secret(f"bitwarden.{name}")
        if not isinstance(v, str) or not v.strip():
            out.append(f"secret bitwarden.{name}")
    return out


# --- running bw --------------------------------------------------------------------

def _env(extra: dict | None = None) -> dict:
    d = data_dir()
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
           "HOME": str(d), "LANG": "C.UTF-8",
           "BITWARDENCLI_APPDATA_DIR": str(d / "cli"),
           "BW_NOINTERACTION": "true", "NODE_NO_WARNINGS": "1"}
    for k in ("SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "HTTPS_PROXY", "NO_PROXY", "TZ"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    env.update(extra or {})
    return env


def _classify(sub: str, code: int, err: str) -> str:
    text = (err or "").lower()
    for pattern, what in (
            (r"invalid master password", "the master password was refused"),
            (r"client_id|client_secret|invalid_client|api key", "the API key was refused"),
            (r"you are not logged in|not logged in", "bw is not logged in"),
            (r"vault is locked", "the vault is locked"),
            (r"not found", "no such item"),
            (r"more than one result", "more than one item matches"),
            (r"enotfound|econnrefused|etimedout|eai_again|fetch failed|getaddrinfo|socket hang up",
             "the Vaultwarden server could not be reached"),
            (r"certificate|self.signed|unable to verify", "the Vaultwarden server's certificate was refused"),
            (r"two.?step|2fa|two-factor", "the account wants two-step login; use the API key login"),
            (r"logout required|already logged in", "bw is logged in to another account or server")):
        if re.search(pattern, text):
            return f"bw {sub}: {what}"
    return f"bw {sub} failed (exit {code})"


def _run(args: list[str], *, extra: dict | None = None, timeout: float = 120) -> str:
    sub = args[0] if args else ""
    if sub not in ALLOWED:
        raise VaultError(f"refused: `bw {sub}` is not a read; this extension never changes the vault")
    if sub == "config" and args[1:2] != ["server"]:
        raise VaultError("refused: only `bw config server` is used")
    if sub == "list" and args[1:2] not in (["items"], ["folders"]):
        raise VaultError("refused: only items and folders are listed")
    if sub == "get" and args[1:2] != ["item"]:
        raise VaultError("refused: only `bw get item` is used")
    try:
        proc = subprocess.run([cli(), *args, "--nointeraction"], capture_output=True, text=True,
                              env=_env(extra), timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise VaultError(f"bw {sub} did not finish in {timeout:.0f}s") from None
    except OSError as e:
        raise VaultError(f"bw could not run ({type(e).__name__})") from None
    if proc.returncode != 0:
        raise VaultError(_classify(sub, proc.returncode, proc.stderr + "\n" + proc.stdout))
    return proc.stdout


@contextlib.contextmanager
def _lock():
    """One bw at a time: two of them on one data directory corrupt it."""
    fd = os.open(data_dir() / "bw.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + 180
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise VaultError("another vault operation has held the lock for three minutes") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)


def status() -> dict:
    """`bw status`: server, account, locked or not. Holds no secret."""
    try:
        return json.loads(_run(["status"], timeout=60) or "{}")
    except ValueError:
        raise VaultError("bw status did not answer in JSON") from None


def _ensure_login() -> None:
    url = server_url()
    st = status()
    if (st.get("serverUrl") or "").rstrip("/") != url:
        if st.get("status") != "unauthenticated":
            with contextlib.suppress(VaultError):
                _run(["logout"])
        _run(["config", "server", url])
        st = status()
    if st.get("status") == "unauthenticated":
        _run(["login", "--apikey"], extra={"BW_CLIENTID": _secret("client_id"),
                                           "BW_CLIENTSECRET": _secret("client_secret")})


class Vault:
    """An unlocked vault, for the length of a `with unlocked()` block."""

    def __init__(self, session: str):
        self._env = {"BW_SESSION": session}

    def sync(self) -> None:
        _run(["sync"], extra=self._env, timeout=300)

    def items(self) -> list[dict]:
        try:
            return json.loads(_run(["list", "items"], extra=self._env, timeout=300) or "[]")
        except ValueError:
            raise VaultError("bw list items did not answer in JSON") from None

    def folders(self) -> dict:
        try:
            rows = json.loads(_run(["list", "folders"], extra=self._env) or "[]")
        except ValueError:
            return {}
        return {r.get("id"): r.get("name") for r in rows if r.get("id")}

    def item(self, item_id: str) -> dict:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", item_id or ""):
            raise VaultError("an item is named by its id")
        try:
            return json.loads(_run(["get", "item", item_id], extra=self._env) or "{}")
        except ValueError:
            raise VaultError("bw get item did not answer in JSON") from None


@contextlib.contextmanager
def unlocked(*, sync: bool = False):
    """Unlock, yield a Vault, lock again whatever happens."""
    with _lock():
        _ensure_login()
        key = _run(["unlock", "--passwordenv", "BW_PASSWORD", "--raw"],
                   extra={"BW_PASSWORD": _secret("master_password")}).strip()
        if not key:
            raise VaultError("bw unlock gave no session")
        try:
            vault = Vault(key)
            if sync:
                vault.sync()
            yield vault
        finally:
            key = None
            with contextlib.suppress(VaultError):
                _run(["lock"])


# --- the index -----------------------------------------------------------------

def index_path() -> pathlib.Path:
    return data_dir() / "index.json"


def summarize(item: dict, folders: dict | None = None) -> dict | None:
    """What may be known about an item without a tap. Never a value."""
    if item.get("deletedDate") or item.get("object") not in (None, "item"):
        return None
    login = item.get("login") or {}
    uris = []
    for u in login.get("uris") or []:
        if isinstance(u, dict) and u.get("uri"):
            uris.append({"uri": u["uri"], "match": u.get("match")})
    passkeys = [{"rpId": p.get("rpId"), "userName": p.get("userName"),
                 "discoverable": str(p.get("discoverable")).lower() == "true"}
                for p in login.get("fido2Credentials") or [] if isinstance(p, dict) and p.get("rpId")]
    return {
        "id": item.get("id"), "name": item.get("name") or "", "type": TYPES.get(item.get("type"), "other"),
        "folder": (folders or {}).get(item.get("folderId")) if item.get("folderId") else None,
        "username": login.get("username") or None, "uris": uris,
        "password": bool(login.get("password")), "totp": bool(login.get("totp")),
        "passkeys": passkeys, "notes": bool(item.get("notes")),
        "fields": [f.get("name") for f in item.get("fields") or [] if isinstance(f, dict) and f.get("name")],
        "favorite": bool(item.get("favorite")), "revised": item.get("revisionDate"),
    }


def write_index(rows: list[dict]) -> dict:
    data = {"built": time.time(), "server": server_url(), "items": rows}
    path = index_path()
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)
    return data


def refresh_index() -> dict:
    """Unlock, sync, read every item into the index, lock."""
    with unlocked(sync=True) as v:
        folders = v.folders()
        rows = [r for r in (summarize(i, folders) for i in v.items()) if r]
    rows.sort(key=lambda r: (r["name"].lower(), r["id"]))
    return write_index(rows)


def load_index() -> dict:
    path = index_path()
    if not path.exists():
        return {"built": None, "items": []}
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"built": None, "items": []}


def find(query: str, rows: list[dict] | None = None) -> list[dict]:
    rows = load_index()["items"] if rows is None else rows
    q = (query or "").lower().strip()
    if not q:
        return list(rows)
    exact = [r for r in rows if r["id"] == query or r["name"].lower() == q]
    if exact:
        return exact
    def hay(r):
        return " ".join([r["name"], r.get("username") or "", r.get("folder") or ""]
                        + [u["uri"] for u in r["uris"]]).lower()
    return [r for r in rows if all(w in hay(r) for w in q.split())]


def get(ref: str) -> dict:
    """One index row by id or exact name; an error naming the choices otherwise."""
    rows = load_index()["items"]
    hits = [r for r in rows if r["id"] == ref] or [r for r in rows if r["name"].lower() == (ref or "").lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise VaultError(f"no item {ref!r} in the index; `herald bitwarden find <words>` searches it "
                         "(`herald bitwarden sync` refreshes it)")
    raise VaultError(f"{len(hits)} items are named {ref!r}; use an id: "
                     + ", ".join(f"{r['id']} ({r.get('username') or '-'})" for r in hits[:6]))


# --- URIs ----------------------------------------------------------------------

def _parse(uri: str):
    uri = (uri or "").strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*://", uri, re.I):
        uri = "https://" + uri
    try:
        parts = urllib.parse.urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return parts


def uri_matches(entry: dict, url: str, default: int = DOMAIN) -> bool:
    """Bitwarden's URI match rules for one saved URI against a page URL."""
    match = entry.get("match")
    match = default if match is None else int(match)
    raw = entry.get("uri") or ""
    if match == NEVER:
        return False
    if match == REGEX:
        try:
            return bool(re.search(raw, url, re.I))
        except re.error:
            return False
    saved, page = _parse(raw), _parse(url)
    if saved is None or page is None:
        return False
    if match == DOMAIN:
        return browse_login.site_of(saved.hostname) == browse_login.site_of(page.hostname)
    if match == HOST:
        return (saved.hostname, saved.port) == (page.hostname, page.port)
    if match == STARTS_WITH:
        return url.startswith(raw if "://" in raw else "https://" + raw)
    if match == EXACT:
        return url == (raw if "://" in raw else "https://" + raw)
    return False


def matches(row: dict, url: str) -> bool:
    return any(uri_matches(u, url) for u in row.get("uris") or [])


def hosts(row: dict, url: str | None = None) -> list[str]:
    """The browse_login host list a credential may be filled into: a bare
    site for a base-domain URI, `=host` for the stricter kinds, and for a
    regular-expression URI the host of the page it matched."""
    out = []
    for u in row.get("uris") or []:
        match = DOMAIN if u.get("match") is None else int(u["match"])
        if match == NEVER:
            continue
        if match == REGEX:
            if url and uri_matches(u, url):
                out.append("=" + browse_login.host_of(url))
            continue
        parts = _parse(u.get("uri") or "")
        if parts is None:
            continue
        out.append(browse_login.site_of(parts.hostname) if match == DOMAIN else "=" + parts.hostname.lower())
    return sorted(set(out))


def first_url(row: dict) -> str | None:
    for u in row.get("uris") or []:
        parts = _parse(u.get("uri") or "")
        if parts is not None and int(u.get("match") or 0) not in (REGEX, NEVER):
            return urllib.parse.urlunsplit(parts)
    return None


# --- one-time codes ------------------------------------------------------------

STEAM = "23456789BCDFGHJKMNPQRTVWXY"


def totp(spec: str, at: float | None = None) -> tuple[str, int]:
    """The code for a Bitwarden TOTP field now, and seconds it stays valid.

    Accepts an otpauth:// URI (secret, digits, period, algorithm), steam://
    and a bare base32 secret, as Bitwarden does."""
    at = time.time() if at is None else at
    spec = (spec or "").strip()
    digits, period, algo, steam = 6, 30, "sha1", False
    if spec.lower().startswith("otpauth://"):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(spec).query)
        secret = (q.get("secret") or [""])[0]
        digits = int((q.get("digits") or [6])[0])
        period = int((q.get("period") or [30])[0])
        algo = (q.get("algorithm") or ["SHA1"])[0].lower()
        if (q.get("encoder") or [""])[0].lower() == "steam":
            steam = True
    elif spec.lower().startswith("steam://"):
        secret, steam = spec[8:], True
    else:
        secret = spec
    secret = re.sub(r"[\s=-]", "", secret).upper()
    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    except (ValueError, TypeError):
        raise VaultError("the item's one-time code secret is not base32") from None
    if algo not in ("sha1", "sha256", "sha512") or not 1 <= digits <= 10 or period <= 0:
        raise VaultError("the item's one-time code settings are not ones Bitwarden supports")
    counter = int(at // period)
    mac = hmac.new(key, struct.pack(">Q", counter), getattr(hashlib, algo)).digest()
    off = mac[-1] & 0x0F
    n = struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF
    if steam:
        code = ""
        for _ in range(5):
            code += STEAM[n % len(STEAM)]
            n //= len(STEAM)
    else:
        code = str(n % 10 ** digits).zfill(digits)
    return code, int(period - (at % period))


# --- passkeys ------------------------------------------------------------------

def _b64url(s: str) -> bytes:
    s = (s or "").strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def credential_id(raw: str) -> bytes:
    """Bitwarden keeps a 16-byte credential id as a UUID string and any
    other as `b64.` + base64url."""
    raw = (raw or "").strip()
    if raw.startswith("b64."):
        return _b64url(raw[4:])
    try:
        return uuid.UUID(raw).bytes
    except ValueError:
        return _b64url(raw)


def counters_path() -> pathlib.Path:
    return data_dir() / "counters.json"


def _counters() -> dict:
    try:
        return json.loads(counters_path().read_text())
    except (OSError, ValueError):
        return {}


def note_counts(counts: list[dict]) -> None:
    """Remember sign counters the browser reached for passkeys whose vault
    counter is not 0 (those Herald cannot write back)."""
    known = _counters()
    changed = False
    for c in counts or []:
        cid, n = c.get("id"), int(c.get("signCount") or 0)
        if cid in known and n > int(known[cid]):
            known[cid] = n
            changed = True
    if changed:
        path = counters_path()
        fd = os.open(path.with_suffix(".tmp"), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(known, f)
        os.replace(path.with_suffix(".tmp"), path)


def passkeys(item: dict, host: str) -> list[dict]:
    """The item's passkeys for a host, as the browse daemon's virtual
    authenticator takes them (base64 binary fields, as DevTools wants).

    A passkey whose vault counter is 0 is given 0xFFFFFFFF so the site sees
    0 again (see browse_login). One with a counter keeps rising from the
    higher of the vault's and Herald's own record."""
    host = (host or "").lower()
    known = _counters()
    out = []
    for p in (item.get("login") or {}).get("fido2Credentials") or []:
        rp = (p.get("rpId") or "").lower()
        if not rp or not (host == rp or host.endswith("." + rp)):
            continue
        if (p.get("keyAlgorithm") or "ECDSA") != "ECDSA" or (p.get("keyCurve") or "P-256") != "P-256":
            continue
        try:
            cid = credential_id(p.get("credentialId"))
            key = _b64url(p.get("keyValue"))
            handle = _b64url(p["userHandle"]) if p.get("userHandle") else b""
        except (ValueError, TypeError):
            continue
        cid_hash = hashlib.sha256(cid).hexdigest()[:32]
        vault_count = int(str(p.get("counter") or "0") or 0)
        if vault_count == 0:
            sign = browse_login.WRAP_TO_ZERO
        else:
            sign = max(vault_count, int(known.get(cid_hash, 0)))
            if cid_hash not in known:
                known[cid_hash] = sign
                path = counters_path()
                fd = os.open(path.with_suffix(".tmp"), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump(known, f)
                os.replace(path.with_suffix(".tmp"), path)
        cred = {"credentialId": base64.b64encode(cid).decode(), "rpId": rp,
                "privateKey": base64.b64encode(key).decode(), "signCount": sign,
                "resident": str(p.get("discoverable")).lower() == "true"}
        if handle:
            cred["userHandle"] = base64.b64encode(handle).decode()
        if p.get("userName"):
            cred["userName"] = p["userName"]
        out.append(cred)
    return out
