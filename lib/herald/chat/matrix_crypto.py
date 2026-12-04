"""Cross-signing and owner trust for the Matrix transport.

matrix-nio does Olm and Megolm (on vodozemac) but has no cross-signing, so
this module does the part it lacks, with `cryptography` for Ed25519:

- **The bot's cross-signing identity.** A master key, a self-signing key and
  a user-signing key, generated once and kept in `<matrix dir>/cross_signing.json`
  (mode 600, on the volume). They are uploaded with
  `POST /keys/device_signing/upload`; the homeserver asks for
  user-interactive auth, which is answered with the bot's password
  (`m.login.password`). matrix.org runs Matrix Authentication Service, which
  lets an account upload its *first* cross-signing keys without UIA and
  instead asks for approval in the browser to *replace* them
  (`org.matrix.cross_signing_reset`); that URL is reported, never guessed
  around. The bot's device is then signed by its self-signing key, so Element
  shows it as verified by its owner (the bot account).
- **Trusting the owner (TOFU).** The owner's master key is pinned the first
  time it is seen (`<matrix dir>/trust.json`). After that, the owner's devices
  are trusted when their self-signing key (signed by the pinned master) signed
  them; a device it did not sign is not given room keys and is reported. If the
  owner's master key changes, Herald stops sending on Matrix and says so on the
  other chat network until the owner confirms (`/matrix trust`) or verifies
  with emoji.

Every signature follows the spec's signing JSON: canonical JSON of the object
without `signatures` and `unsigned`, Ed25519, unpadded base64.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import time

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=")


def unb64(text: str) -> bytes:
    text = text.replace("-", "+").replace("_", "/")
    return base64.b64decode(text + "=" * (-len(text) % 4))


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def signing_bytes(obj: dict) -> bytes:
    return canonical({k: v for k, v in obj.items() if k not in ("signatures", "unsigned")})


class Key:
    """One Ed25519 signing key, from a 32-byte seed."""

    def __init__(self, seed: bytes | None = None):
        self.seed = seed or os.urandom(32)
        self._sk = Ed25519PrivateKey.from_private_bytes(self.seed)
        from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
        self.public = b64(self._sk.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw))

    def sign(self, obj: dict, user_id: str, key_id: str | None = None) -> dict:
        """`obj` with this key's signature added (other signatures kept)."""
        signature = b64(self._sk.sign(signing_bytes(obj)))
        out = dict(obj)
        sigs = {u: dict(s) for u, s in (obj.get("signatures") or {}).items()}
        sigs.setdefault(user_id, {})[f"ed25519:{key_id or self.public}"] = signature
        out["signatures"] = sigs
        return out


def verify(obj: dict, user_id: str, key_id: str, public: str) -> bool:
    """Whether `obj` carries a valid signature by `public` under `key_id`."""
    sig = ((obj.get("signatures") or {}).get(user_id) or {}).get(key_id)
    if not sig:
        return False
    try:
        Ed25519PublicKey.from_public_bytes(unb64(public)).verify(unb64(sig), signing_bytes(obj))
        return True
    except (InvalidSignature, ValueError):
        return False


def key_of(cross_signing_key: dict) -> str | None:
    """The public key in a cross-signing key object."""
    keys = list((cross_signing_key or {}).get("keys", {}).values())
    return keys[0] if len(keys) == 1 else None


def _write_private(path: pathlib.Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(value, fh)
    tmp.replace(path)


class CrossSigningError(RuntimeError):
    """`approval_url` is set when the homeserver wants a browser approval."""

    def __init__(self, message: str, approval_url: str | None = None):
        super().__init__(message)
        self.approval_url = approval_url


class CrossSigning:
    """The bot's three cross-signing keys and the calls that use them."""

    def __init__(self, directory: pathlib.Path, homeserver: str, user_id: str, device_id: str,
                 token: str, password: str | None = None, session: requests.Session | None = None):
        self.path = pathlib.Path(directory) / "cross_signing.json"
        self.homeserver = homeserver.rstrip("/")
        self.user_id = user_id
        self.device_id = device_id
        self.token = token
        self.password = password
        self.http = session or requests.Session()
        self.http.trust_env = False
        self.master = self.self_signing = self.user_signing = None
        self._load()

    # -- storage -------------------------------------------------------------
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        if raw.get("user_id") != self.user_id:
            return
        self.master = Key(unb64(raw["master"]))
        self.self_signing = Key(unb64(raw["self_signing"]))
        self.user_signing = Key(unb64(raw["user_signing"]))

    def _save(self) -> None:
        _write_private(self.path, {"user_id": self.user_id, "created": time.time(),
                                   "master": b64(self.master.seed),
                                   "self_signing": b64(self.self_signing.seed),
                                   "user_signing": b64(self.user_signing.seed)})

    # -- HTTP ----------------------------------------------------------------
    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        r = self.http.post(self.homeserver + path, json=body, timeout=30,
                           headers={"Authorization": f"Bearer {self.token}"})
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {}

    def query(self, user_id: str) -> dict:
        """keys/query for one user: {"master", "self_signing", "user_signing", "devices"}."""
        status, data = self._post("/_matrix/client/v3/keys/query", {"device_keys": {user_id: []}})
        if status != 200:
            raise CrossSigningError(f"keys/query failed (HTTP {status})")
        return {"master": (data.get("master_keys") or {}).get(user_id),
                "self_signing": (data.get("self_signing_keys") or {}).get(user_id),
                "user_signing": (data.get("user_signing_keys") or {}).get(user_id),
                "devices": (data.get("device_keys") or {}).get(user_id) or {}}

    # -- the bot's own identity ---------------------------------------------
    def _objects(self) -> dict:
        def obj(key: Key, usage: str) -> dict:
            return {"user_id": self.user_id, "usage": [usage],
                    "keys": {f"ed25519:{key.public}": key.public}}
        master = obj(self.master, "master")
        return {"master_key": master,
                "self_signing_key": self.master.sign(obj(self.self_signing, "self_signing"), self.user_id),
                "user_signing_key": self.master.sign(obj(self.user_signing, "user_signing"), self.user_id)}

    def _upload_keys(self) -> None:
        body = self._objects()
        status, data = self._post("/_matrix/client/v3/keys/device_signing/upload", body)
        if status == 200:
            return
        if status != 401 or "flows" not in data:
            raise CrossSigningError(f"device_signing/upload failed (HTTP {status} "
                                    f"{data.get('errcode', '')})")
        stages = {s for flow in data.get("flows") or [] for s in flow.get("stages") or []}
        if "m.login.password" in stages and self.password:
            local = self.user_id.split(":", 1)[0].lstrip("@")
            body["auth"] = {"type": "m.login.password", "session": data.get("session"),
                            "identifier": {"type": "m.id.user", "user": local},
                            "password": self.password}
            status, data2 = self._post("/_matrix/client/v3/keys/device_signing/upload", body)
            if status == 200:
                return
            raise CrossSigningError(f"device_signing/upload refused the password (HTTP {status} "
                                    f"{data2.get('errcode', '')})")
        params = data.get("params") or {}
        url = next((p.get("url") for p in params.values() if isinstance(p, dict) and p.get("url")), None)
        if url:
            raise CrossSigningError(
                "the homeserver wants the bot account's cross-signing reset approved in a browser",
                approval_url=url)
        raise CrossSigningError("the homeserver asked for an authentication Herald cannot do "
                                f"({', '.join(sorted(stages)) or 'none'})")

    def bootstrap(self) -> str:
        """Make sure the bot has cross-signing keys on the server that Herald
        holds the private halves of, and that its device is signed by them.
        Returns what it did; raises CrossSigningError when it cannot."""
        own = self.query(self.user_id)
        server_master = key_of(own["master"]) if own["master"] else None
        did = []
        if not (self.master and server_master == self.master.public):
            if server_master and self.master is None and not self.password:
                raise CrossSigningError(
                    "the bot account already has cross-signing keys Herald does not hold, and "
                    "replacing them needs its password (matrix.password)")
            self.master, self.self_signing, self.user_signing = Key(), Key(), Key()
            self._upload_keys()     # raises before anything is saved on failure
            self._save()
            did.append("replaced cross-signing keys" if server_master else "created cross-signing keys")
            own = self.query(self.user_id)
        device = (own["devices"] or {}).get(self.device_id)
        if not device:
            raise CrossSigningError("the homeserver does not list this device's keys yet")
        ssk_id = f"ed25519:{self.self_signing.public}"
        if not verify(device, self.user_id, ssk_id, self.self_signing.public):
            signed = self.self_signing.sign(device, self.user_id)
            status, data = self._post("/_matrix/client/v3/keys/signatures/upload",
                                      {self.user_id: {self.device_id: signed}})
            if status != 200 or (data.get("failures") or {}):
                raise CrossSigningError(f"signing this device failed (HTTP {status})")
            did.append(f"signed device {self.device_id}")
        return ", ".join(did) or "already cross-signed"

    def sign_master_mac_key(self) -> str | None:
        return self.master.public if self.master else None


# --------------------------------------------------------------------------
# The owner: pin their identity, trust what it signs.

class OwnerTrust:
    """TOFU state for the owner's Matrix identity, in `<matrix dir>/trust.json`."""

    def __init__(self, directory: pathlib.Path, owner: str):
        self.path = pathlib.Path(directory) / "trust.json"
        self.owner = owner
        try:
            self.state = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.state = {}
        if self.state.get("owner") != owner:
            self.state = {"owner": owner}

    def save(self) -> None:
        _write_private(self.path, self.state)

    @property
    def pinned(self) -> str | None:
        return self.state.get("master")

    @property
    def held(self) -> str | None:
        """The new master key waiting for the owner's confirmation, if any."""
        return self.state.get("changed_to")

    def evaluate(self, keys: dict) -> dict:
        """Decide trust from a keys/query result for the owner.

        Returns {"trusted": [device ids], "untrusted": [device ids],
        "event": None | "pinned" | "changed"}. "changed" means the master key
        differs from the pinned one: nothing is trusted until `confirm()`."""
        master = key_of(keys.get("master") or {}) if keys.get("master") else None
        devices = keys.get("devices") or {}
        event = None
        if master and not self.pinned:
            self.state["master"] = master
            self.state["pinned_at"] = time.time()
            event = "pinned"
        elif master and master != self.pinned:
            if self.held != master:
                self.state["changed_to"] = master
                self.state["changed_at"] = time.time()
                event = "changed"
            self.save()
            return {"trusted": [], "untrusted": sorted(devices), "event": event}
        elif not master and self.pinned:
            # Cross-signing removed: as suspicious as a change.
            if self.held != "none":
                self.state["changed_to"] = "none"
                self.state["changed_at"] = time.time()
                event = "changed"
            self.save()
            return {"trusted": [], "untrusted": sorted(devices), "event": event}
        trusted, untrusted = [], []
        ssk = keys.get("self_signing")
        ssk_pub = key_of(ssk) if ssk else None
        ssk_ok = bool(master and ssk_pub and verify(ssk, self.owner, f"ed25519:{master}", master))
        seen = self.state.setdefault("devices", {})
        for device_id, dev in devices.items():
            if master:
                ok = ssk_ok and verify(dev, self.owner, f"ed25519:{ssk_pub}", ssk_pub)
            else:
                # No cross-signing at all: plain TOFU per device key.
                ed = (dev.get("keys") or {}).get(f"ed25519:{device_id}")
                ok = seen.get(device_id) in (None, ed)
                seen.setdefault(device_id, ed)
            (trusted if ok else untrusted).append(device_id)
        self.save()
        return {"trusted": sorted(trusted), "untrusted": sorted(untrusted), "event": event}

    def confirm(self) -> bool:
        """The owner said the new identity is theirs: pin it."""
        new = self.held
        if not new:
            return False
        if new == "none":
            self.state.pop("master", None)
        else:
            self.state["master"] = new
        self.state.pop("changed_to", None)
        self.state.pop("changed_at", None)
        self.state["pinned_at"] = time.time()
        self.save()
        return True
