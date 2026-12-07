"""Logging in with a vault item, and handing a value to one command.

`bitwarden.login` (red, one tap per login): the card names the item, its
username, the site the tab is on and the reason. After the tap, `run_login`
unlocks the vault, takes the item, locks it again, and drives the sign-in on
that tab through the browse daemon (lib/herald/browse_login.py): fill what
the page asks for (username, password, one-time code), press its own
sign-in/next button, and go round again for the next step, up to `ROUNDS`
times. Passkeys go into a virtual authenticator on the tab first, so a
passkey step (first factor or second) completes on its own; a "use a
passkey" button is pressed when the item has one for the site. A step that
wants the owner's own device (a push prompt, number matching) is sent to
them in chat and waited for. When nothing is left to fill, the tab's cookies
are saved as the site's session (`session_name`), so the next task starts
signed in.

For `GRANT_MINUTES` after the tap, `herald bitwarden fill <tab> --approval N`
runs the same loop again on that tab with that item (a session clicked
"Try another way", say). That is the "one tap per whole login": the grant is
the approval row itself, checked for kind, tab, item and age, so nothing
else can be filled under it.

`bitwarden.use` (red, one tap per use): one field of one item (password,
username, notes, one-time code or a custom field) given to one stated
command, as an environment variable or on standard input. The command's
output is printed with the value removed.

Nothing here prints, logs or raises a value: summaries and errors are built
from the index (names, hosts) and fixed words.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import time

import bitwarden_vault as vault
from herald import approvals, browse_daemon, browse_login, browse_tabs, config, db, notify, red

ROUNDS = 8
DEVICE_WAIT = 180
OUTPUT_LIMIT = 20000
FIELDS = ("password", "username", "notes", "totp")
BAD_ENV = re.compile(r"^(PATH|HOME|SHELL|USER|LOGNAME|PWD|TERM|LANG|TZ|IFS|ENV|BASH_ENV|BASH_FUNC_.*|"
                     r"LD_.*|DYLD_.*|PYTHON.*|NODE_.*|PERL.*|RUBY.*|GIT_.*|SSH_.*|HERALD_.*|BW_.*|"
                     r"BITWARDENCLI_.*|LC_.*|TMPDIR|PS[0-9]|PROMPT_COMMAND)$")


class LoginError(RuntimeError):
    """A login could not go on. The message names hosts and steps only."""


def grant_minutes() -> int:
    return max(1, min(int(config.get("bitwarden.grant_minutes", 15) or 15), 60))


# --- the browse daemon -----------------------------------------------------------

def _daemon(cmd: str, **fields) -> dict:
    req = {"cmd": cmd, "session": browse_tabs.session_name(None), "timeout": fields.pop("timeout", 120)}
    req.update(fields)
    r = browse_daemon.request(req, timeout=req["timeout"] + 30)
    if not r.get("ok"):
        raise LoginError(r.get("out") or f"the browse daemon refused {cmd}")
    return r.get("data") or {}


def tab_url(tab: str) -> str:
    r = browse_daemon.request({"cmd": "locate", "tab": tab, "session": browse_tabs.session_name(None)},
                              timeout=60)
    if not r.get("ok"):
        raise LoginError(r.get("out") or f"no tab {tab}")
    return r.get("url") or ""


def session_name(row: dict, host: str) -> str:
    return f"{browse_login.site_of(host)}--{row['id'][:8]}".lower()


# --- the card ------------------------------------------------------------------

def _tab(p: dict) -> str:
    tab = str(p.get("tab") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{6}", tab):
        raise ValueError("a login names the tab by its six-character id (`herald browse open` prints it)")
    return tab


def prepare_login(item: str, tab: str, reason: str) -> dict:
    """The payload for a login, from the index and the tab as it is now."""
    row = vault.get(item)
    tab = _tab({"tab": tab})
    url = tab_url(tab)
    if not vault.matches(row, url):
        raise ValueError(f"tab {tab} is on {browse_login.host_of(url) or url[:60]}, which is not one of "
                         f"{row['name']!r}'s sites ({', '.join(vault.hosts(row)) or 'none saved'})")
    if not (reason or "").strip():
        raise ValueError("say why: --reason")
    return {"item": row["id"], "tab": tab, "site": browse_login.host_of(url), "reason": reason.strip()[:300]}


def render_login(p: dict) -> str:
    row = vault.get(str(p.get("item") or ""))
    tab = _tab(p)
    site = str(p.get("site") or "").lower()
    if not site or not vault.matches(row, f"https://{site}/"):
        raise ValueError(f"the payload's site {site!r} is not one of {row['name']!r}'s sites")
    if not str(p.get("reason") or "").strip():
        raise ValueError("a login needs a reason")
    keys = [k["rpId"] for k in row.get("passkeys") or [] if browse_login.host_ok(f"https://{site}/", [k["rpId"]])]
    second = ("passkey (" + ", ".join(sorted(set(keys))) + ")" if keys else "") + \
             (" and " if keys and row.get("totp") else "") + ("one-time code" if row.get("totp") else "")
    return "\n".join([
        "Log in with Bitwarden?", "",
        f"Item: {row['name']}",
        f"Account: {row.get('username') or '(no username saved)'}",
        f"Site: {site} (tab {tab})",
        f"Second step from the vault: {second or 'none saved; a prompt on your phone if the site asks'}",
        f"Why: {str(p['reason']).strip()[:300]}", "",
        f"Herald fills the saved sign-in into that tab and logs in. For {grant_minutes()} minutes it may "
        "finish this login's later steps on that tab without asking again. No value is shown to it."])


# --- the loop ------------------------------------------------------------------

def _wait_code(spec: str) -> str:
    code, left = vault.totp(spec)
    if left < 5:                     # too close to the edge to survive a submit
        time.sleep(left + 1)
        code, _ = vault.totp(spec)
    return code


def run_login(p: dict, *, approval_id: int, first: bool) -> dict:
    """Drive the sign-in on the payload's tab. Returns {state, steps, url, summary}."""
    row = vault.get(str(p["item"]))
    tab = _tab(p)
    url = tab_url(tab)
    host = browse_login.host_of(url)
    allowed = vault.hosts(row, url)
    if not browse_login.host_ok(url, allowed):
        raise LoginError(f"tab {tab} is now on {host or 'no site'}, not one of {row['name']!r}'s sites; "
                         "nothing was filled")
    if first and browse_login.site_of(host) != browse_login.site_of(str(p.get("site") or "")):
        raise LoginError(f"tab {tab} moved to {host} after the card named {p.get('site')}; nothing was filled")

    with vault.unlocked() as v:
        item = v.item(row["id"])
    login = item.get("login") or {}
    values = {"username": login.get("username") or "", "password": login.get("password") or ""}
    totp_spec = login.get("totp") or ""
    keys = vault.passkeys(item, host)
    item = login = None              # nothing of the item outlives this point but these three

    steps: list[str] = []
    try:
        if keys:
            ttl = max(60, _grant_left(approval_id))
            _daemon("webauthn", tab=tab, op="add", credentials=keys, ttl=ttl)
            steps.append(f"passkey ready ({', '.join(sorted({k['rpId'] for k in keys}))})")
        keys = None
        state, told, pressed_passkey, settled = "stuck", False, False, False
        filled: dict[str, int] = {}
        for _ in range(ROUNDS):
            time.sleep(1.0)
            s = _daemon("login_scan", tab=tab, hosts=allowed)
            if not s.get("url_ok"):
                state = "left"
                break
            if s.get("captcha"):
                state = "captcha"
                break
            want = {}
            if s.get("username") and values["username"]:
                want["username"] = values["username"]
            if s.get("password") and values["password"]:
                want["password"] = values["password"]
            if s.get("otp") and not s.get("password"):
                if not totp_spec:
                    state = "code_not_in_vault"
                    break
                want["otp"] = _wait_code(totp_spec)
            if want:
                again = [k for k in want if filled.get(k)]
                if again and (s.get("alert") or any(filled[k] >= 2 for k in again)):
                    state = "refused"            # a form already sent came back, with an error or twice
                    break
                for k in want:
                    filled[k] = filled.get(k, 0) + 1
                r = _daemon("login_fill", tab=tab, hosts=allowed, values=want, submit=True, remember=True)
                if not r.get("filled"):
                    state = "stuck"
                    break
                steps.append("filled " + "+".join(r["filled"]))
                settled = False
                continue
            if s.get("passkey_button") and s.get("passkeys") and not pressed_passkey:
                if _daemon("login_click", tab=tab, hosts=allowed).get("clicked"):
                    pressed_passkey = True
                    steps.append("pressed the passkey button")
                    settled = False
                    continue
            if s.get("device_prompt"):
                if not told:
                    told = True
                    number = s.get("number")
                    notify.tell("Approve the sign-in on your phone",
                                f"{row['name']} on {host}" + (f": choose {number}" if number else "")
                                + f". Herald waits {DEVICE_WAIT // 60} minutes.")
                    steps.append("asked you to approve on your device")
                if _wait_device(tab, allowed):
                    continue
                state = "device_timeout"
                break
            if s.get("new_password"):
                state = "new_password"
                break
            if s.get("username") or s.get("password") or s.get("otp"):
                state = "stuck"
                break
            # Nothing to fill. A passkey step or a redirect may still be on
            # its way: look again once the page has had a moment.
            if not settled:
                settled = True
                time.sleep(2.0)
                continue
            state = "done"
            break
        status = _daemon("webauthn", tab=tab, op="status")
        if status.get("counts"):
            vault.note_counts(status["counts"])
        if status.get("asserted"):
            steps.append(f"passkey signed {status['asserted']}x")
        now_url = tab_url(tab)
        if state == "done" and browse_login.host_ok(now_url, allowed):
            try:
                saved = _daemon("site_session", op="save", tab=tab, name=session_name(row, host),
                                urls=[u for u in [vault.first_url(row)] if u])
                steps.append(f"saved the site session ({saved.get('cookies', 0)} cookies)")
            except LoginError:
                steps.append("could not save the site session")
    finally:
        values = totp_spec = None
    return {"state": state, "steps": steps, "url": now_url, "item": row["name"], "site": host}


def _wait_device(tab: str, hosts: list[str]) -> bool:
    deadline = time.time() + DEVICE_WAIT
    while time.time() < deadline:
        time.sleep(4)
        s = _daemon("login_scan", tab=tab, hosts=hosts)
        if not s.get("device_prompt") or not s.get("url_ok"):
            return True
    return False


NEXT = {
    "done": "no sign-in fields are left; check with `herald browse text <tab>` that it is the signed-in page",
    "left": "the tab left the item's sites mid-login; nothing more was filled",
    "captcha": "the site shows a challenge only a person can pass: `herald browse login <tab>` hands the tab over",
    "code_not_in_vault": "the site asks for a code this item has no TOTP secret for; ask Angad for it or pick another method on the page",
    "refused": "the site refused the saved sign-in (the same form came back with an error); read it with `herald browse text <tab>`",
    "device_timeout": "the approval on the phone did not happen in time",
    "new_password": "the page asks for a new password; Herald never sets one",
    "stuck": "the page wants something the loop does not recognise; look with `snap`, act, then continue with `herald bitwarden fill <tab> --approval <id>`",
}


def summarize(result: dict, approval_id: int, tab: str) -> str:
    what = "; ".join(result["steps"]) or "nothing to fill"
    nxt = NEXT.get(result["state"], "").replace("<tab>", tab).replace("<id>", str(approval_id))
    return f"{result['state']}: {result['item']} on {result['site']} ({what}). {nxt}"


def perform_login(p: dict) -> tuple[str, str]:
    approval_id = red.acting()
    if approval_id is None:
        raise PermissionError("a Bitwarden login runs only after its tap")
    try:
        result = run_login(p, approval_id=approval_id, first=True)
    except (LoginError, vault.VaultError, browse_login.FillError, ValueError) as e:
        raise RuntimeError(f"login not finished: {e}") from None
    except SystemExit as e:
        raise RuntimeError(f"login not finished: {e}") from None
    return (summarize(result, approval_id, p["tab"])[:600], f"bitwarden:{p['item']}@{result['site']}")


# --- the grant -------------------------------------------------------------------

def _decided(row: dict) -> float | None:
    try:
        return dt.datetime.fromisoformat(row.get("decided_at") or "").timestamp()
    except ValueError:
        return None


def _grant_left(approval_id: int) -> float:
    row = approvals.get(approval_id) or {}
    t = _decided(row)
    return 0 if t is None else t + grant_minutes() * 60 - time.time()


def grant(approval_id: int, tab: str) -> dict:
    """The payload of a live login grant for this tab, or PermissionError."""
    row = approvals.get(int(approval_id))
    if row is None or row.get("kind") != "bitwarden.login":
        raise PermissionError(f"approval {approval_id} is not a Bitwarden login")
    if row.get("state") != approvals.DONE:
        raise PermissionError(f"approval {approval_id} is {row.get('state')}, not a login that was carried out")
    payload = json.loads(row.get("payload") or "{}")
    if payload.get("tab") != str(tab).lower():
        raise PermissionError(f"approval {approval_id} was for tab {payload.get('tab')}, not {tab}")
    if _grant_left(int(approval_id)) <= 0:
        raise PermissionError(f"approval {approval_id} is more than {grant_minutes()} minutes old; "
                              "ask again with a new login")
    with db.session() as con:
        done = con.execute("SELECT 1 FROM actions WHERE approval_id = ? AND kind = 'bitwarden.login'",
                           (int(approval_id),)).fetchone()
    if not done:
        raise PermissionError(f"approval {approval_id} has no record of its login")
    return payload


def continue_login(approval_id: int, tab: str) -> str:
    payload = grant(approval_id, tab)
    result = run_login(payload, approval_id=int(approval_id), first=False)
    text = summarize(result, int(approval_id), tab)
    with db.session() as con:
        db.record_action(con, actor="session", tier="red", kind="bitwarden.login",
                         target=payload.get("site"), summary=("continued: " + text)[:600],
                         ref=f"bitwarden:{payload['item']}@{result['site']}", approval_id=int(approval_id))
        con.commit()
    return text


# --- bitwarden.use ---------------------------------------------------------------

def _field(p: dict, row: dict) -> str:
    field = str(p.get("field") or "password")
    if field in FIELDS:
        has = {"password": row.get("password"), "username": row.get("username"),
               "notes": row.get("notes"), "totp": row.get("totp")}[field]
        if not has:
            raise ValueError(f"{row['name']!r} has no {field}")
        return field
    if field.startswith("field:") and field[6:] in (row.get("fields") or []):
        return field
    raise ValueError(f"{row['name']!r} has no field {field!r}; it has: "
                     + ", ".join([f for f in FIELDS if row.get(f)] + [f"field:{n}" for n in row.get("fields") or []]))


def _command(p: dict) -> list[str]:
    cmd = p.get("command")
    argv = shlex.split(cmd) if isinstance(cmd, str) else [str(a) for a in cmd or []]
    if not argv:
        raise ValueError("a use names the one command that gets the value")
    return argv


def render_use(p: dict) -> str:
    row = vault.get(str(p.get("item") or ""))
    field = _field(p, row)
    argv = _command(p)
    deliver = p.get("deliver") or "env"
    if deliver == "env":
        name = str(p.get("env") or "")
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", name) or BAD_ENV.match(name):
            raise ValueError("give an environment variable name like API_TOKEN (not PATH, LD_*, HERALD_*...)")
        how = f"in the environment variable ${name}"
    elif deliver == "stdin":
        how = "on standard input"
    else:
        raise ValueError("deliver is env or stdin")
    if not str(p.get("reason") or "").strip():
        raise ValueError("a use needs a reason")
    what = field.replace("field:", "the field ") if field.startswith("field:") else f"the {field}"
    return "\n".join([
        "Give a Bitwarden value to one command?", "",
        f"Item: {row['name']}" + (f" ({row['username']})" if row.get("username") else ""),
        f"Value: {what}, {how}",
        f"Command: {shlex.join(argv)}",
        f"In: {p.get('cwd') or config.ROOT}",
        f"Why: {str(p['reason']).strip()[:300]}", "",
        "It runs once. Its output comes back to Herald with the value removed."])


def perform_use(p: dict) -> tuple[str, str]:
    if red.acting() is None:
        raise PermissionError("a Bitwarden value is used only after its tap")
    row = vault.get(str(p["item"]))
    field = _field(p, row)
    argv = _command(p)
    try:
        with vault.unlocked() as v:
            item = v.item(row["id"])
        login = item.get("login") or {}
        if field == "totp":
            value = vault.totp(login.get("totp") or "")[0]
        elif field in ("password", "username"):
            value = login.get(field) or ""
        elif field == "notes":
            value = item.get("notes") or ""
        else:
            value = next((f.get("value") or "" for f in item.get("fields") or [] if f.get("name") == field[6:]), "")
        item = login = None
    except vault.VaultError as e:
        raise RuntimeError(f"not done: {e}") from None
    if not value:
        raise RuntimeError(f"not done: {row['name']!r}'s {field} is empty")
    env = dict(os.environ)
    stdin = None
    if (p.get("deliver") or "env") == "env":
        env[p["env"]] = value
    else:
        stdin = value
    timeout = max(5, min(int(p.get("timeout") or 300), 3600))
    try:
        proc = subprocess.run(argv, input=stdin, capture_output=True, text=True, env=env,
                              cwd=p.get("cwd") or str(config.ROOT), timeout=timeout)
        code, out = proc.returncode, (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    except subprocess.TimeoutExpired:
        code, out = "timeout", ""
    except OSError as e:
        code, out = f"could not start ({type(e).__name__})", ""
    finally:
        env = None
    parts = [value] + [line for line in value.splitlines() if len(line) >= 6]
    out = browse_login.scrub(out, parts)
    value = None
    if len(out) > OUTPUT_LIMIT:
        out = out[:OUTPUT_LIMIT] + f"\n[{len(out) - OUTPUT_LIMIT} more characters cut]"
    print(f"--- output of `{shlex.join(argv)[:120]}` (the value removed) ---", file=sys.stdout)
    print(out.rstrip() or "(none)", file=sys.stdout)
    print("--- end of output ---", file=sys.stdout, flush=True)
    return (f"ran `{shlex.join(argv)[:80]}` with {row['name']}'s {field}: exit {code}",
            f"bitwarden:{row['id']}:{field}")
