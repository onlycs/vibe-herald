"""Chat: Signal (primary) and Matrix (fallback), how Herald reaches a person.

Optional, but an agent that can only be reached by sitting at the machine it
runs on is a much smaller thing. This is where the morning digest arrives,
where a deadline interrupts, and where "yes, do that" is answered.

Nothing here registers a Signal account: the bot's account is registered
with signal-cli at deploy time (see docs/operations.md, "Chat"). This step
records which account that is and who the owner is, and checks that the
local signal-cli daemon answers. For Matrix it records the homeserver, the
bot's user id, the owner's user id and the bot's access token (a secret), and
checks the token with `/account/whoami`.
"""

from __future__ import annotations

import re

from herald import config

from .engine import DONE, TODO, Field, Outcome, Prompt, State, Step

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_MXID = re.compile(r"^@[^:\s]+:[^\s]+$")

BLURB = """\
This is where you will talk to your agent, from your phone and your computer
alike, and where it tells you things.

**Signal** is the main one. Herald talks through a signal-cli account that is
registered when it is deployed. Give that account's identifier, and your own
Signal identity: your account's ACI (a UUID) or your phone number. Only
messages from you are answered; everyone else is ignored.

**Matrix** is the fallback, used when Signal is not set up or a Signal send
fails, and as a second place to talk. It is end-to-end encrypted. It needs the
bot's user id and its password (Herald logs in once and keeps that device), or
an access token plus its device id, and your own user id.

Fill in either or both. A blank field leaves the current value alone.
"""


def _configured() -> list[str]:
    from herald import chat  # noqa: PLC0415
    try:
        return chat.configured()
    except Exception:  # noqa: BLE001
        return []


def status(state: State) -> tuple[str, str]:
    names = _configured()
    if not names:
        return TODO, "not set up (Herald still works from a terminal)"
    parts = []
    if "signal" in names:
        parts.append(f"Signal {config.get('signal.account')} → {config.get('signal.owner')}")
    if "matrix" in names:
        parts.append(f"Matrix {config.get('matrix.user_id')} → {config.get('matrix.owner')}")
    return DONE, "; ".join(parts)


def prompt(state: State) -> Prompt:
    return Prompt(
        title="Chat: Signal and Matrix",
        blurb=BLURB,
        fields=[
            Field(key="signal_account", label="Signal: the bot's account",
                  default=config.get("signal.account") or "",
                  placeholder="+15551234567 or the account's ACI",
                  help="What signal-cli is registered under on this machine."),
            Field(key="signal_owner", label="Signal: you",
                  default=config.get("signal.owner") or "",
                  placeholder="your ACI (UUID) or +15557654321"),
            Field(key="matrix_homeserver", label="Matrix: homeserver",
                  default=config.get("matrix.homeserver") or "",
                  placeholder="https://matrix.example.org"),
            Field(key="matrix_user_id", label="Matrix: the bot's user id",
                  default=config.get("matrix.user_id") or "",
                  placeholder="@herald:example.org"),
            Field(key="matrix_owner", label="Matrix: you",
                  default=config.get("matrix.owner") or "",
                  placeholder="@you:example.org"),
            Field(key="matrix_password", label="Matrix: the bot's password", type="secret",
                  placeholder="(kept)" if config.secret("matrix.password") else "",
                  help="Used to log in once (the device is then kept) and to set up "
                       "cross-signing. Or give a token and its device id instead."),
            Field(key="matrix_token", label="Matrix: or an access token", type="secret",
                  placeholder="syt_..." if not config.secret("matrix.access_token") else "(kept)"),
            Field(key="matrix_device", label="Matrix: that token's device id",
                  default=config.get("matrix.device_id") or "", placeholder="ABCDEFGHIJ"),
            Field(key="primary", label="Send digests and alerts to", type="choice",
                  choices=["signal", "matrix"], default=config.get("chat.primary") or "signal"),
        ],
        action="Save and check")


def _check_matrix(homeserver: str, token: str, user_id: str) -> str | None:
    import requests  # noqa: PLC0415
    try:
        response = requests.get(f"{homeserver.rstrip('/')}/_matrix/client/v3/account/whoami",
                                headers={"Authorization": f"Bearer {token}"}, timeout=15)
    except requests.RequestException as exc:
        return f"could not reach {homeserver}: {type(exc).__name__}"
    if response.status_code != 200:
        return f"the homeserver refused the token (HTTP {response.status_code})"
    who = (response.json() or {}).get("user_id")
    if who != user_id:
        return f"that token belongs to {who}, not {user_id}"
    return None


def apply(state: State, answers: dict) -> Outcome:
    values = {k: (answers.get(k) or "").strip() for k in
              ("signal_account", "signal_owner", "matrix_homeserver", "matrix_user_id",
               "matrix_owner", "matrix_token", "matrix_password", "matrix_device", "primary")}
    settings: dict = {}
    if values["signal_account"]:
        acct = values["signal_account"]
        if not (acct.startswith("+") and acct[1:].isdigit()) and not _UUID.match(acct):
            return Outcome(ok=False, message="The Signal account should be a phone number "
                                             "starting with + or an ACI (UUID).")
        settings["signal.account"] = acct
    if values["signal_owner"]:
        owner = values["signal_owner"]
        if not (owner.startswith("+") and owner[1:].isdigit()) and not _UUID.match(owner):
            return Outcome(ok=False, message="Your Signal identity should be your ACI (UUID) "
                                             "or your phone number starting with +.",
                           detail="Signal does not tell a bot which username sent a message, "
                                  "only the number or ACI, so a username cannot be matched.")
        settings["signal.owner"] = owner
    for key, setting, what in (("matrix_user_id", "matrix.user_id", "the bot's user id"),
                               ("matrix_owner", "matrix.owner", "your user id")):
        if values[key]:
            if not _MXID.match(values[key]):
                return Outcome(ok=False, message=f"Matrix: {what} looks like @name:server.")
            settings[setting] = values[key]
    if values["matrix_homeserver"]:
        if not values["matrix_homeserver"].startswith(("https://", "http://")):
            return Outcome(ok=False, message="The homeserver is a URL, like https://matrix.example.org.")
        settings["matrix.homeserver"] = values["matrix_homeserver"].rstrip("/")
    if values["primary"] in ("signal", "matrix"):
        settings["chat.primary"] = values["primary"]
    warnings = []
    token = values["matrix_token"] or config.secret("matrix.access_token")
    homeserver = settings.get("matrix.homeserver") or config.get("matrix.homeserver")
    user_id = settings.get("matrix.user_id") or config.get("matrix.user_id")
    if values["matrix_token"] and homeserver and user_id:
        why = _check_matrix(homeserver, token, user_id)
        if why:
            return Outcome(ok=False, message="Matrix did not accept that.", detail=why)
    if settings:
        config.set_users(settings)
    if values["matrix_token"]:
        config.set_secret("matrix.access_token", values["matrix_token"])
    if values["matrix_password"]:
        config.set_secret("matrix.password", values["matrix_password"])
    if values["matrix_device"]:
        config.set_user("matrix.device_id", values["matrix_device"])
    config.set_user("capabilities.chat", True)
    config.reload()
    from herald import chat  # noqa: PLC0415
    for name in list(chat.KNOWN):
        chat.use(name, None)
    names = _configured()
    if "signal" in names:
        from herald.chat import signal as sig  # noqa: PLC0415
        ok, detail = sig.check()
        if not ok:
            warnings.append(f"signal-cli is not answering at {sig.rpc_url()} ({detail}). "
                            "The supervisor starts it once setup's last step has run.")
    if not names:
        return Outcome(ok=True, message="Saved. No transport is complete yet, so Herald "
                                        "still works only from a terminal.", warnings=warnings)
    return Outcome(ok=True, message=f"Saved: {', '.join(names)} configured. Send /help to the "
                                    f"bot once Herald is running.", warnings=warnings,
                   detail="Only messages from your own account are answered.")


STEP = Step(key="chat", title="Chat", optional=True,
            summary="How your agent reaches you, and how you reply",
            status_fn=status, prompt_fn=prompt, apply_fn=apply)
