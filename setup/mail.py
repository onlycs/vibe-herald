"""Step 4: the mail, calendar and contacts account (Purelymail by default).

One login serves all four protocols Herald uses: IMAP to read mail, SMTP to
send it (only after a tap), CalDAV for calendars and tasks, CardDAV for
contacts. So this step asks for two things, the full address and an app
password, and proves each protocol accepts them before saving anything.

The password goes straight to `secrets.json` (mode 600) as
`purelymail.password`, the address as `purelymail.username`. For another
account listed in `mail.accounts` (a school Gmail, say) choose it under
"Account": its login goes to `mail_accounts.<id>.username` and `.password`,
and only IMAP and SMTP are checked, because only mail comes from it. Nothing about it is
kept in the wizard's state file. Servers default to Purelymail's documented ones
(purelymail.com/docs/setup/technical, /docs/webDav) and are ordinary settings
(`mail.imap_host`, `mail.smtp_host`, `dav.url`, ...) for any other provider.
"""

from __future__ import annotations

from herald import config, pim

from .engine import BLOCKED, DONE, PARTIAL, TODO, Field, Outcome, Prompt, State, Step

INTRO = """\
Herald reads your mail, calendars, tasks and contacts from your mail account,
over the standard protocols (IMAP, CalDAV, CardDAV). It can also send mail,
but only ever after you tap Yes on the exact message.

**Use an app password, not your account password.** In Purelymail, open
[Account → Security → App passwords](https://purelymail.com/manage/) and create
one called "Herald". If you use two-factor sign-in, an app password is the only
kind these protocols accept.

The password is kept on this computer, readable only by you, and is only ever
sent to your mail provider.
"""

_status_cache: dict = {}


def _probe(user: str, password: str, acct=None) -> list[tuple[str, bool, str]]:
    """[(protocol, ok, detail)] for IMAP, SMTP and (default account only)
    CalDAV/CardDAV."""
    from herald import dav  # noqa: PLC0415
    a = pim.account(acct)
    creds = (user, password)
    results = []
    try:
        with pim.imap(creds=creds, acct=a) as client:
            n = len(pim.folders(client))
            gm = " with Gmail extensions" if a.gmail and pim.has_gmail_ext(client) else ""
        results.append(("IMAP", True, f"{n} folders{gm}"))
    except Exception as exc:  # noqa: BLE001
        results.append(("IMAP", False, _plain(exc)))
    try:
        client = pim.smtp(creds=creds, acct=a)
        client.quit()
        results.append(("SMTP", True, "login accepted"))
    except Exception as exc:  # noqa: BLE001
        results.append(("SMTP", False, _plain(exc)))
    if not a.default:
        return results
    for kind, label in (("caldav", "CalDAV"), ("carddav", "CardDAV")):
        try:
            found = dav.Client(username=user, password=password).collections(kind)
            results.append((label, True, f"{len(found)} "
                            + ("calendars" if kind == "caldav" else "address books")))
        except Exception as exc:  # noqa: BLE001
            results.append((label, False, _plain(exc)))
    return results


def _plain(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc)[:160]}"


def status(state: State) -> tuple[str, str]:
    if not pim.available():
        return TODO, "not connected"
    key = (pim.username(), config.secret("purelymail.password") is not None)
    if _status_cache.get("key") == key:
        return _status_cache["status"]
    try:
        with pim.imap() as client:
            pim.folders(client)
        result = (DONE, f"connected as {pim.username()}")
    except PermissionError:
        result = (BLOCKED, "the saved app password no longer signs in")
    except Exception as exc:  # noqa: BLE001
        result = (PARTIAL, f"saved, but the mail server did not answer ({_plain(exc)})")
    _status_cache.update(key=key, status=result)
    return result


def prompt(state: State) -> Prompt:
    return Prompt(
        title="Connect your mail account",
        blurb=INTRO + (f"\n\nCurrently connected as **{pim.username()}**. Entering "
                       f"details again replaces them." if pim.available() else ""),
        fields=[
            Field(key="account", label="Account", type="choice",
                  choices=[a.id for a in pim.accounts()], default=pim.DEFAULT_ID,
                  help="purelymail is the main account (mail, calendars, contacts). Others "
                       "come from mail.accounts and give mail only."),
            Field(key="address", label="Login (usually your full email address)", required=True,
                  placeholder="you@example.org",
                  help="The whole address, not just the part before the @."),
            Field(key="password", label="App password", type="secret", required=True,
                  help="Created in your mail provider's settings for Herald alone."),
        ],
        action="Check and save")


def apply(state: State, answers: dict) -> Outcome:
    user = (answers.get("address") or "").strip()
    password = answers.get("password") or ""
    ident = (answers.get("account") or pim.DEFAULT_ID).strip()
    try:
        acct = pim.account(ident)
    except LookupError as exc:
        return Outcome(ok=False, message=str(exc))
    if "@" not in user:
        return Outcome(ok=False, message="That is not a full email address.")
    if not password:
        return Outcome(ok=False, message="No app password given.")
    results = _probe(user, password, acct)
    if not acct.default:
        ok = dict((n, o) for n, o, _ in results)
        if not ok.get("IMAP"):
            return Outcome(ok=False, message=f"{acct.id}: the mail server did not accept that.",
                           detail="; ".join(f"{n}: {d}" for n, o, d in results if not o)
                           + (". A Google account needs an app password (2-Step Verification on; "
                              "your school's admin may not allow them)." if acct.gmail else ""))
        config.set_secret(f"mail_accounts.{acct.id}.username", user)
        config.set_secret(f"mail_accounts.{acct.id}.password", password)
        _status_cache.clear()
        return Outcome(ok=True, message=f"{acct.id}: connected as {user}.",
                       detail=", ".join(f"{n} {d}" for n, o, d in results if o),
                       warnings=[f"{n}: {d}" for n, o, d in results if not o])
    by = {name: (ok, detail) for name, ok, detail in results}
    if not by.get("IMAP", (False,))[0]:
        return Outcome(ok=False, message="The mail server did not accept that.",
                       detail=f"IMAP: {by['IMAP'][1]}. Check the address and that you "
                              f"pasted the app password whole.")
    config.set_secret("purelymail.username", user)
    config.set_secret("purelymail.password", password)
    _status_cache.clear()
    for cap in ("mail", "calendar", "contacts"):
        config.set_user(f"capabilities.{cap}", True)
    if not config.get("user.email"):
        config.set_user("user.email", user)
    state.step("mail")["address"] = user
    warnings = [f"{name}: {detail}" for name, ok, detail in results if not ok]
    lines = ", ".join(f"{name} {detail}" for name, ok, detail in results if ok)
    return Outcome(ok=True, message=f"Connected as {user}.", detail=lines,
                   warnings=warnings)


STEP = Step(key="mail", title="Connect your mail account",
            summary="Mail, calendars, tasks and contacts: the core of everything",
            status_fn=status, prompt_fn=prompt, apply_fn=apply)
