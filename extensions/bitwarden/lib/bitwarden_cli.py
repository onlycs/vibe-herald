"""`herald bitwarden`: the free half (the index, saved sessions, opening a
site) and shortcuts into the two red kinds.

    herald bitwarden status                     setup, the vault's state, the index's age
    herald bitwarden sync                       rebuild the index (unlock, sync, read, lock)
    herald bitwarden find <words> [--json]      items by name, site or username
    herald bitwarden match <url>                items saved for a page
    herald bitwarden show <item>                one item's index entry
    herald bitwarden coverage [--json]          which sites each second-step method covers
    herald bitwarden open <item> [--url URL]    restore its saved session, open it in a tab
    herald bitwarden login <tab> <item> --reason "..."      red: one tap, then log in
    herald bitwarden fill <tab> --approval N    finish that login's later steps (no new tap)
    herald bitwarden use <item> --field F (--env NAME | --stdin) --reason "..." -- <command...>
    herald bitwarden sessions                   saved site sessions
    herald bitwarden forget <item>              drop an item's saved sessions

`login` and `use` are `herald act run bitwarden.login|bitwarden.use` with
the payload built for you.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import bitwarden_login as bl
import bitwarden_vault as vault
from herald import browse_daemon, browse_login, browse_tabs, red, secretintake


def _age(ts) -> str:
    if not ts:
        return "never"
    mins = (time.time() - float(ts)) / 60
    return f"{mins:.0f} min ago" if mins < 120 else f"{mins / 60:.1f} h ago" if mins < 72 * 60 else f"{mins / 1440:.0f} days ago"


def _line(r: dict) -> str:
    sites = ", ".join(sorted({browse_login.host_of(u["uri"] if "://" in u["uri"] else "https://" + u["uri"])
                              for u in r["uris"]} - {""})) or "-"
    marks = "".join([" totp" if r.get("totp") else "", " passkey" if r.get("passkeys") else "",
                     " notes" if r.get("notes") else ""])
    return f"{r['id']}  {r['name'][:40]:<40}  {(r.get('username') or '-')[:32]:<32}  {sites[:60]}{marks}"


def cmd_status(_a) -> int:
    need = vault.missing()
    idx = vault.load_index()
    print(f"server           {vault.server_url() if 'setting bitwarden.server_url' not in need else '(not set)'}")
    for name in ("client_id", "client_secret", "master_password"):
        print(f"{name:<17}{'set' if secretintake.has(f'bitwarden.{name}') else 'NOT SET'}")
    print(f"index            {len(idx['items'])} items, built {_age(idx.get('built'))}")
    if need:
        print("missing: " + ", ".join(need))
        return 1
    try:
        st = vault.status()
        print(f"vault            {st.get('status')} (bw {st.get('serverUrl') or 'no server'}, last sync "
              f"{st.get('lastSync') or 'never'})")
    except vault.VaultError as e:
        print(f"vault            {e}")
        return 1
    return 0


def cmd_sync(a) -> int:
    if a.quiet and vault.missing():
        return 0                     # the scheduled job, before setup: nothing to do, nothing to say
    try:
        data = vault.refresh_index()
    except vault.VaultError as e:
        print(str(e), file=sys.stderr)
        return 1
    if not a.quiet:
        print(f"indexed {len(data['items'])} items")
    return 0


def cmd_find(a) -> int:
    rows = vault.find(" ".join(a.words))
    if a.json:
        print(json.dumps(rows, indent=1))
    else:
        for r in rows[: a.limit]:
            print(_line(r))
        if len(rows) > a.limit:
            print(f"... {len(rows) - a.limit} more")
        if not rows:
            print("no items match" + ("" if vault.load_index().get("built") else
                                      "; the index is empty, `herald bitwarden sync` builds it"))
    return 0 if rows else 1


def cmd_match(a) -> int:
    rows = [r for r in vault.load_index()["items"] if vault.matches(r, a.url)]
    for r in rows:
        print(_line(r))
    if not rows:
        print(f"no item is saved for {browse_login.host_of(a.url) or a.url}")
    return 0 if rows else 1


def cmd_show(a) -> int:
    try:
        print(json.dumps(vault.get(a.item), indent=1))
    except vault.VaultError as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


def coverage(rows: list[dict]) -> dict:
    """Each login item's sites, by the second step Herald can do itself."""
    out = {"passkey": [], "totp": [], "device": []}
    for r in rows:
        if r["type"] != "login" or not r["uris"]:
            continue
        sites = sorted({h.lstrip("=") for h in vault.hosts(r)})
        entry = {"id": r["id"], "name": r["name"], "sites": sites}
        if r.get("passkeys"):
            out["passkey"].append(dict(entry, rp_ids=sorted({k["rpId"] for k in r["passkeys"]})))
        if r.get("totp"):
            out["totp"].append(entry)
        if not r.get("passkeys") and not r.get("totp"):
            out["device"].append(entry)
    return out


def cmd_coverage(a) -> int:
    cov = coverage(vault.load_index()["items"])
    if a.json:
        print(json.dumps(cov, indent=1))
        return 0
    heads = {"passkey": "Passkey in the vault: the virtual authenticator signs, no tap on a device",
             "totp": "One-time code in the vault: filled from its TOTP secret",
             "device": "Nothing in the vault for a second step: a prompt on your phone (push, number "
                       "match) if the site asks, else you finish it (`herald browse login`)"}
    for key, head in heads.items():
        print(f"{head} ({len(cov[key])})")
        for e in cov[key]:
            extra = f"  [rp {', '.join(e['rp_ids'])}]" if e.get("rp_ids") else ""
            print(f"  {e['name'][:40]:<40} {', '.join(e['sites'])[:70]}{extra}")
        print()
    return 0


def cmd_open(a) -> int:
    try:
        row = vault.get(a.item)
    except vault.VaultError as e:
        print(str(e), file=sys.stderr)
        return 1
    url = a.url or vault.first_url(row)
    if not url or not vault.matches(row, url):
        print(f"{url or 'no URL'} is not one of {row['name']!r}'s sites", file=sys.stderr)
        return 1
    session = browse_tabs.session_name(a.session)
    host = browse_login.host_of(url)
    name = bl.session_name(row, host)
    r = browse_daemon.request({"cmd": "site_session", "op": "restore", "name": name, "session": session,
                               "workspace": a.workspace, "timeout": 60}, timeout=90)
    restored = (r.get("data") or {}) if r.get("ok") else {}
    o = browse_daemon.request({"cmd": "open", "url": url, "session": session, "workspace": a.workspace,
                               "wait": 4000, "timeout": 120}, timeout=150)
    if not o.get("ok"):
        print(o.get("out"), file=sys.stderr)
        return 1
    head = (o.get("out") or "").splitlines()[0]
    tab = head.split()[1] if head.startswith("tab ") else None
    print(head)
    if restored.get("saved"):
        print(f"saved session from {_age(restored['saved'])}: {restored.get('restored', 0)} cookies put back, "
              f"{restored.get('kept', 0)} the browser still had")
    else:
        print("no saved session for this item and site")
    if tab:
        s = browse_daemon.request({"cmd": "login_scan", "tab": tab, "hosts": vault.hosts(row, url),
                                   "session": session, "timeout": 60}, timeout=90)
        d = s.get("data") or {}
        asks = [k for k in ("username", "password", "otp") if d.get(k)]
        if asks:
            print(f"the page asks for {', '.join(asks)}: log in with "
                  f"`herald bitwarden login {tab} {row['id']} --reason \"...\"`")
        else:
            print("no sign-in fields on this page: probably signed in already (check with "
                  f"`herald browse text {tab}`), or the login is behind a 'Sign in' link")
    return 0


def _run_red(kind: str, payload: dict, a) -> int:
    try:
        text = red.render(kind, payload)
    except (ValueError, vault.VaultError, bl.LoginError) as e:
        print(f"cannot ask: {e}", file=sys.stderr)
        return 1
    if a.show:
        print(text)
        return 0
    try:
        result = red.run(kind, payload, actor=a.actor, timeout=a.timeout, topic=a.topic)
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0 if result.get("state") == "done" else 3


def cmd_login(a) -> int:
    try:
        payload = bl.prepare_login(a.item, a.tab, a.reason)
    except (ValueError, vault.VaultError, bl.LoginError) as e:
        print(f"cannot ask: {e}", file=sys.stderr)
        return 1
    return _run_red("bitwarden.login", payload, a)


def cmd_fill(a) -> int:
    try:
        print(bl.continue_login(a.approval, a.tab))
    except PermissionError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    except (bl.LoginError, vault.VaultError, browse_login.FillError) as e:
        print(f"login not finished: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_use(a) -> int:
    command = list(a.command)
    if command and command[0] == "--":
        command = command[1:]
    payload = {"item": a.item, "field": a.field, "command": command, "reason": a.reason,
               "deliver": "stdin" if a.stdin else "env", "timeout": a.command_timeout}
    if not a.stdin:
        payload["env"] = a.env
    if a.cwd:
        payload["cwd"] = a.cwd
    try:
        payload["item"] = vault.get(a.item)["id"]
    except vault.VaultError as e:
        print(str(e), file=sys.stderr)
        return 1
    return _run_red("bitwarden.use", payload, a)


def cmd_sessions(_a) -> int:
    rows = browse_login.session_status()
    idx = {r["id"][:8]: r["name"] for r in vault.load_index()["items"]}
    for r in rows:
        item = idx.get(r["name"].rsplit("--", 1)[-1], "?")
        print(f"{r['name']:<40} {item[:30]:<30} {r['cookies']:>4} cookies, saved {_age(r['saved'])}")
    if not rows:
        print("no saved site sessions")
    return 0


def cmd_forget(a) -> int:
    try:
        row = vault.get(a.item)
    except vault.VaultError as e:
        print(str(e), file=sys.stderr)
        return 1
    gone = 0
    for r in browse_login.session_status():
        if r["name"].endswith("--" + row["id"][:8]):
            gone += browse_login.forget_session(r["name"])
    print(f"forgot {gone} saved session{'s' if gone != 1 else ''} of {row['name']}")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="herald bitwarden", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="op", required=True)
    red_common = argparse.ArgumentParser(add_help=False)
    red_common.add_argument("--actor", default="session")
    red_common.add_argument("--timeout", type=int, default=600, help="seconds to wait for the tap")
    red_common.add_argument("--topic", default=None)
    red_common.add_argument("--show", action="store_true", help="print the card and ask nothing")

    sub.add_parser("status").set_defaults(fn=cmd_status)
    x = sub.add_parser("sync")
    x.add_argument("--quiet", action="store_true")
    x.set_defaults(fn=cmd_sync)
    x = sub.add_parser("find")
    x.add_argument("words", nargs="*")
    x.add_argument("--json", action="store_true")
    x.add_argument("--limit", type=int, default=40)
    x.set_defaults(fn=cmd_find)
    x = sub.add_parser("match")
    x.add_argument("url")
    x.set_defaults(fn=cmd_match)
    x = sub.add_parser("show")
    x.add_argument("item")
    x.set_defaults(fn=cmd_show)
    x = sub.add_parser("coverage")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_coverage)
    x = sub.add_parser("open")
    x.add_argument("item")
    x.add_argument("--url")
    x.add_argument("--session")
    x.add_argument("--workspace")
    x.set_defaults(fn=cmd_open)
    x = sub.add_parser("login", parents=[red_common])
    x.add_argument("tab")
    x.add_argument("item")
    x.add_argument("--reason", required=True)
    x.set_defaults(fn=cmd_login)
    x = sub.add_parser("fill")
    x.add_argument("tab")
    x.add_argument("--approval", type=int, required=True)
    x.set_defaults(fn=cmd_fill)
    x = sub.add_parser("use", parents=[red_common])
    x.add_argument("item")
    x.add_argument("--field", default="password",
                   help="password, username, notes, totp or field:<name>")
    how = x.add_mutually_exclusive_group(required=True)
    how.add_argument("--env", help="environment variable the command gets it in")
    how.add_argument("--stdin", action="store_true", help="give it on standard input")
    x.add_argument("--reason", required=True)
    x.add_argument("--cwd")
    x.add_argument("--command-timeout", type=int, default=300)
    x.add_argument("command", nargs=argparse.REMAINDER)
    x.set_defaults(fn=cmd_use)
    sub.add_parser("sessions").set_defaults(fn=cmd_sessions)
    x = sub.add_parser("forget")
    x.add_argument("item")
    x.set_defaults(fn=cmd_forget)
    return p


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    return int(a.fn(a) or 0)


if __name__ == "__main__":
    sys.exit(main())
