"""Signing a tab in with a credential handed to the browser, unseen.

A password manager extension (an extension under `extensions/`, never
core) gets the username, password, one-time code or passkey out of its
vault after the owner's tap and hands them to the browse daemon, which puts
them into the page. This module is what the daemon does with them. It names
no password manager: anything that can produce a credential can use it.

The values must never reach a model, and a model reads pages all day through
the same daemon. So:

- **Filled fields are sealed.** Every field a secret went into is marked
  `data-herald-secret`; a one-time code is drawn as dots, as a password
  already is. While a sealed field still holds a value, the daemon refuses
  `eval`, `html` and response bodies on that tab (`sealed`), and `herald
  browse unseal <tab>` empties those fields.
- **Every reply is scrubbed.** The daemon keeps the values it filled in
  memory for `SCRUB_SECONDS` and removes them (and their URL, JSON and HTML
  encodings) from everything it answers (`scrub`), whatever the command.
- **Only the credential's own sites.** A fill or a passkey goes only into
  frames whose host matches one of the hosts the caller names (`host_ok`),
  which the caller takes from the vault item, so a login page that has
  redirected somewhere else gets nothing.
- **Errors are generic.** A failure inside a fill is reported as which step
  failed, never with the exception text of the browser library, which can
  quote what it was typing.

Passkeys use Chromium's virtual authenticator over the DevTools protocol
(`Authenticator`). It lives only as long as the DevTools session that made
it, so the daemon holds that session for the tab until the login is done or
`ttl` runs out. Chromium adds one to a credential's sign counter on every
assertion, and a counter of 0xFFFFFFFF wraps to 0: a passkey whose stored
counter is 0 (every passkey Bitwarden creates; Bitwarden never increments
those) is installed at 0xFFFFFFFF so the site sees 0, the same as from the
owner's own Bitwarden clients.

Site sessions (`save_session`, `restore_session`): after a login, the
cookies for the site are written to `$HERALD_HOME/browser/sessions/<name>.json`
(0600), and put back into the profile browser before a later task if the
browser lost them (a restart drops session cookies). They never pass over
the daemon's socket.
"""
from __future__ import annotations

import base64
import html as _html
import json
import os
import pathlib
import re
import time
import urllib.parse

from . import config

SCRUB_SECONDS = 30 * 60
WRAP_TO_ZERO = 0xFFFFFFFF
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")

# Two-label public suffixes common enough to matter. A host under one of these
# keeps three labels as its site (bbc.co.uk), any other keeps two.
_SECOND_LEVEL = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk", "sch.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "co.nz", "org.nz", "govt.nz", "ac.nz",
    "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp", "co.in", "net.in", "org.in", "gov.in", "ac.in",
    "com.br", "com.cn", "com.mx", "com.sg", "com.hk", "com.tw", "co.kr", "co.za", "com.tr",
    "github.io", "gitlab.io", "herokuapp.com", "vercel.app", "netlify.app", "pages.dev",
    "workers.dev", "web.app", "firebaseapp.com", "appspot.com", "azurewebsites.net",
    "cloudfront.net", "s3.amazonaws.com", "blogspot.com", "myshopify.com", "fly.dev",
}


# --- hosts ---------------------------------------------------------------------

def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def site_of(host: str) -> str:
    """The registrable domain of a host, closely enough: the last two labels,
    or three under a known two-label suffix. An IP address or `localhost` is
    its own site."""
    host = (host or "").lower().rstrip(".")
    if not host or re.fullmatch(r"[\d.]+|\[?[0-9a-f:]+\]?", host) or "." not in host:
        return host
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def host_ok(url: str, hosts: list[str]) -> bool:
    """Whether a page or frame URL is one a credential may go into.

    `hosts` entries are `=host` (that host exactly) or a bare site (the site
    and every host under it), which is Bitwarden's default "base domain"
    match. Only https, or http on loopback, ever matches."""
    parts = urllib.parse.urlsplit(url or "")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if parts.scheme != "https" and not (parts.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
        return False
    for h in hosts or []:
        h = str(h).lower().strip()
        if h.startswith("="):
            if host == h[1:]:
                return True
        elif h and (host == h or host.endswith("." + h)):
            return True
    return False


# --- scrubbing -----------------------------------------------------------------

class Secrets:
    """The values the daemon has filled, held for scrubbing its replies."""

    def __init__(self):
        self._held: dict[str, float] = {}

    def add(self, *values: str, seconds: float = SCRUB_SECONDS) -> None:
        until = time.time() + seconds
        for v in values:
            if isinstance(v, str) and len(v) >= 4:
                self._held[v] = max(until, self._held.get(v, 0))

    def live(self) -> list[str]:
        now = time.time()
        for v in [v for v, t in self._held.items() if t < now]:
            del self._held[v]
        return list(self._held)

    def scrub(self, text):
        return scrub(text, self.live())


def _forms(value: str) -> set[str]:
    out = {value, urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value),
           json.dumps(value)[1:-1], _html.escape(value)}
    return {f for f in out if f}


def scrub(text, values: list[str]):
    """`text` with every value (raw, URL-, JSON- or HTML-encoded) replaced."""
    if not values or not isinstance(text, str) or not text:
        return text
    forms = sorted({f for v in values for f in _forms(v)}, key=len, reverse=True)
    for f in forms:
        if f in text:
            text = text.replace(f, "[secret]")
    return text


def scrub_all(obj, values: list[str]):
    """scrub, through the strings of a JSON-like reply."""
    if not values:
        return obj
    if isinstance(obj, str):
        return scrub(obj, values)
    if isinstance(obj, list):
        return [scrub_all(x, values) for x in obj]
    if isinstance(obj, dict):
        return {k: scrub_all(v, values) for k, v in obj.items()}
    return obj


# --- the page side -------------------------------------------------------------

# One function for every mode, so finding fields and filling them happen in the
# same call and cannot disagree. It never returns a field's value.
LOGIN_JS = r"""
(arg) => {
  const mode = arg.mode;
  const all = [];
  (function walk(root){ root.querySelectorAll('*').forEach(x => { if (x.shadowRoot) walk(x.shadowRoot); all.push(x); }); })(document);
  const vis = e => { const r = e.getBoundingClientRect(); if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(e); return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const usable = e => vis(e) && !e.disabled && !e.readOnly;
  const labelOf = e => { let t = '';
    try { if (e.labels && e.labels.length) t = [...e.labels].map(l => l.innerText).join(' '); } catch (_) {}
    if (!t && e.getAttribute('aria-labelledby')) t = e.getAttribute('aria-labelledby').split(/\s+/).map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
    return t; };
  const words = e => [e.name, e.id, e.getAttribute('autocomplete'), e.getAttribute('aria-label'), e.placeholder, labelOf(e)]
    .filter(Boolean).join(' ').toLowerCase();
  const inputs = all.filter(e => e.tagName === 'INPUT' && usable(e));
  const type = e => (e.getAttribute('type') || 'text').toLowerCase();
  const ac = e => (e.getAttribute('autocomplete') || '').toLowerCase();
  const OTP = /one.?time|otp|totp|2fa|mfa|two.?factor|verification|security.?code|auth(entication|enticator)?.?code|passcode|\bcode\b|\btoken\b|\bpin\b/;
  const NOT_OTP = /zip|postal|promo|coupon|gift|country|phone|area|captcha|search|referral|invite/;
  const USER = /user|e-?mail|login|log.?in|account|identifier|sign.?in|member|customer|phone|\bid\b/;
  const passwords = inputs.filter(e => type(e) === 'password');
  const newPw = passwords.filter(e => ac(e) === 'new-password');
  const curPw = passwords.filter(e => ac(e) !== 'new-password');
  // A one-time code: one field, or a row of single-character boxes.
  let otp = inputs.filter(e => ['text', 'tel', 'number', ''].includes(type(e)) &&
    (ac(e) === 'one-time-code' || (OTP.test(words(e)) && !NOT_OTP.test(words(e)))) && !(e.maxLength === 1));
  const boxes = inputs.filter(e => ['text', 'tel', 'number', 'password'].includes(type(e)) && e.maxLength === 1);
  let otpBoxes = [];
  if (boxes.length >= 4 && boxes.length <= 8) { otpBoxes = boxes; otp = []; }
  otp = otp.filter(e => !passwords.includes(e));
  // A username: marked as one, or the visible text field before a password.
  let users = inputs.filter(e => ['email', 'text', 'tel', ''].includes(type(e)) && !otp.includes(e) && !otpBoxes.includes(e) &&
    (['username', 'email', 'webauthn', 'username webauthn', 'email webauthn'].includes(ac(e)) || type(e) === 'email' || USER.test(words(e))) &&
    !/search|query|\bq\b/.test(words(e)));
  if (!users.length && curPw.length) {
    const f = curPw[0].form;
    const before = inputs.filter(e => ['email', 'text', 'tel', ''].includes(type(e)) && (!f || e.form === f) &&
      (curPw[0].compareDocumentPosition(e) & Node.DOCUMENT_POSITION_PRECEDING));
    if (before.length) users = [before[before.length - 1]];
  }
  const buttons = all.filter(e => (e.matches('button, [role=button], input[type=submit], input[type=button], a') && vis(e) && !e.disabled));
  const label = e => (e.innerText || e.value || e.getAttribute('aria-label') || e.title || '').replace(/\s+/g, ' ').trim();
  const PASSKEY = /passkey|security key|use (a |your )?(passkey|security key|device)|sign in with (a )?(passkey|face|fingerprint|windows hello|touch id)|face id|touch id|windows hello/i;
  const passkeyButton = buttons.find(b => PASSKEY.test(label(b)) && label(b).length < 80);
  const REMEMBER = /remember|keep me (signed|logged)|stay (signed|logged)|trust (this )?(device|browser|computer)|don.t ask (again|on this)|skip .{0,20}next time/i;
  const remember = all.filter(e => e.tagName === 'INPUT' && type(e) === 'checkbox' && !e.disabled &&
    REMEMBER.test(words(e) + ' ' + ((e.closest('label') || {}).innerText || '') + ' ' + ((e.parentElement || {}).innerText || '').slice(0, 120)));
  const body = (document.body && document.body.innerText || '').slice(0, 20000);
  const DEVICE = /(check|approve|confirm|open|tap|respond).{0,60}(your )?(phone|device|app|notification|prompt|authenticator)|we.ve sent (a )?(notification|push|prompt)|sent a (notification|push|prompt)|waiting for (your )?approval|number (shown|matching|on your)|(approve|deny) (this )?sign.?in/i;
  let number = null;
  if (DEVICE.test(body)) { for (const line of body.split('\n')) { if (/number|tap|match|select|enter|choose/i.test(line)) {
    const m = line.match(/\b(\d{2,3})\b/); if (m) { number = m[1]; break; } } }
    if (!number) { const big = all.find(e => /^\s*\d{2,3}\s*$/.test(e.innerText || '') && vis(e) && parseFloat(getComputedStyle(e).fontSize) >= 28);
      if (big) number = big.innerText.trim(); } }
  const captcha = all.some(e => e.tagName === 'IFRAME' && vis(e) && /captcha|turnstile|challenges\.cloudflare|arkoselabs|funcaptcha/i.test(e.src || ''));
  const alerts = all.filter(e => (e.getAttribute('role') === 'alert' || e.getAttribute('aria-live') === 'assertive') && vis(e))
    .map(e => (e.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean).slice(0, 2).join(' | ').slice(0, 200);
  const sealedNow = all.some(e => e.hasAttribute && e.hasAttribute('data-herald-secret') && (e.value || '').length > 0);

  const summary = () => ({
    username: users.length > 0, password: curPw.length > 0, new_password: newPw.length > 0,
    otp: otp.length > 0 || otpBoxes.length > 0, otp_boxes: otpBoxes.length,
    passkey_button: passkeyButton ? label(passkeyButton).slice(0, 60) : null,
    remember: remember.length > 0, device_prompt: DEVICE.test(body), number, captcha,
    alert: alerts, sealed: sealedNow, title: document.title.slice(0, 80) });

  if (mode === 'scan') return summary();
  if (mode === 'sealed') return sealedNow;
  if (mode === 'clear') {
    let n = 0;
    all.filter(e => e.hasAttribute && e.hasAttribute('data-herald-secret')).forEach(e => {
      try { const set = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e), 'value').set; set.call(e, '');
        e.dispatchEvent(new Event('input', {bubbles: true})); } catch (_) { e.value = ''; }
      e.removeAttribute('data-herald-secret'); n++; });
    return n;
  }
  // Mark what a fill will touch, for the Python side to fill through the
  // browser's own input events.
  all.forEach(e => e.removeAttribute && e.removeAttribute('data-herald-field'));
  const mark = (e, name) => { e.setAttribute('data-herald-field', name); return name; };
  if (mode === 'passkey') { return passkeyButton ? mark(passkeyButton, 'passkey') : null; }
  const out = {fields: [], remember: null, submit: null, summary: summary()};
  if (newPw.length && !curPw.length) return out;           // sign-up or change-password: never
  const want = arg.want || {};
  if (want.username && users.length) out.fields.push(['username', mark(users[0], 'username')]);
  if (want.password && curPw.length) out.fields.push(['password', mark(curPw[0], 'password')]);
  if (want.otp && otp.length && !curPw.length) out.fields.push(['otp', mark(otp[0], 'otp')]);
  if (want.otp && otpBoxes.length && !curPw.length) otpBoxes.forEach((b, i) => out.fields.push(['otp:' + i, mark(b, 'otp:' + i)]));
  if (!out.fields.length) return out;
  if (arg.remember && remember.length && !remember[0].checked) out.remember = mark(remember[0], 'remember');
  const last = document.querySelector('[data-herald-field="' + out.fields[out.fields.length - 1][1] + '"]');
  const form = last && (last.form || last.closest('form'));
  const SUBMIT = /^(sign ?in|log ?in|log ?on|next|continue|verify|submit|confirm|done|ok|go|proceed|authenticate)\b/i;
  const scope = form ? buttons.filter(b => form.contains(b) || b.form === form) : buttons;
  const btn = scope.find(b => SUBMIT.test(label(b)) && !PASSKEY.test(label(b))) ||
    (form ? scope.find(b => (b.type || '').toLowerCase() === 'submit') : null);
  if (btn) out.submit = mark(btn, 'submit'); else if (form) out.submit = 'form';
  return out;
}
"""

MASK_JS = """(el) => { el.setAttribute('data-herald-secret', '1');
  if ((el.getAttribute('type') || '').toLowerCase() !== 'password') el.style.setProperty('-webkit-text-security', 'disc', 'important'); }"""


class FillError(Exception):
    """A fill failed; the message names the step, never a value."""


def _frames(page, hosts):
    return [fr for fr in page.frames if host_ok(fr.url, hosts)]


async def scan(page, hosts: list[str]) -> dict:
    """What the page asks for, in the frames a credential may go into."""
    found = {"url_ok": host_ok(page.url, hosts), "frames": 0}
    for fr in _frames(page, hosts):
        try:
            s = await fr.evaluate(LOGIN_JS, {"mode": "scan"})
        except Exception:                                     # noqa: BLE001
            continue
        found["frames"] += 1
        for k, v in s.items():
            if isinstance(v, bool):
                found[k] = found.get(k, False) or v
            elif v and not found.get(k):
                found[k] = v
    return found


async def sealed(page) -> bool:
    """Whether any field of any frame still holds a value Herald filled."""
    for fr in page.frames:
        try:
            if await fr.evaluate(LOGIN_JS, {"mode": "sealed"}):
                return True
        except Exception:                                     # noqa: BLE001
            continue
    return False


async def clear(page) -> int:
    n = 0
    for fr in page.frames:
        try:
            n += int(await fr.evaluate(LOGIN_JS, {"mode": "clear"}) or 0)
        except Exception:                                     # noqa: BLE001
            continue
    return n


async def fill(page, hosts: list[str], values: dict, *, submit: bool = True,
               remember: bool = True) -> dict:
    """Fill the username, password and/or one-time code a page asks for.

    `values` holds any of `username`, `password`, `otp`. Only fields of those
    kinds that the page shows are filled, in the first frame (main frame
    first) on one of `hosts` that has any; a form that asks for a new
    password is never filled. With `submit` the form is then sent with its
    own sign-in/next button (or submitted), and with `remember` a "remember
    me / trust this device" box is ticked first. Returns the kinds filled.
    """
    if not host_ok(page.url, hosts):
        raise FillError("the tab is not on one of this credential's sites")
    want = {"username": bool(values.get("username")), "password": bool(values.get("password")),
            "otp": bool(values.get("otp"))}
    for fr in _frames(page, hosts):
        try:
            plan = await fr.evaluate(LOGIN_JS, {"mode": "plan", "want": want, "remember": remember})
        except Exception:                                     # noqa: BLE001
            continue
        if not plan.get("fields"):
            continue
        done = []
        for kind, name in plan["fields"]:
            loc = fr.locator(f'[data-herald-field="{name}"]').first
            if kind.startswith("otp:"):
                value = (values.get("otp") or "")[int(kind[4:]):int(kind[4:]) + 1]
            else:
                value = values.get(kind) or ""
            try:
                await loc.fill(value, timeout=8000)
                if kind != "username":
                    await loc.evaluate(MASK_JS)
            except Exception:                                 # noqa: BLE001 -- never pass the library's text on
                raise FillError(f"could not fill the {kind.split(':')[0]} field") from None
            done.append(kind.split(":")[0])
        if plan.get("remember"):
            try:
                await fr.locator('[data-herald-field="remember"]').first.check(timeout=4000)
                done.append("remember")
            except Exception:                                 # noqa: BLE001
                pass
        sent = None
        if submit:
            try:
                if plan.get("submit") == "submit":
                    await fr.locator('[data-herald-field="submit"]').first.click(timeout=8000)
                    sent = "button"
                elif plan.get("submit") == "form":
                    await fr.locator(f'[data-herald-field="{plan["fields"][-1][1]}"]').first.press("Enter", timeout=5000)
                    sent = "enter"
            except Exception:                                 # noqa: BLE001
                raise FillError("filled, but could not send the form") from None
        return {"filled": sorted(set(done), key=done.index), "submitted": sent,
                "frame": host_of(fr.url)}
    return {"filled": [], "submitted": None, "frame": None}


async def click_passkey(page, hosts: list[str]) -> str | None:
    """Press the page's "use a passkey" button, in a frame on `hosts`."""
    for fr in _frames(page, hosts):
        try:
            name = await fr.evaluate(LOGIN_JS, {"mode": "passkey"})
        except Exception:                                     # noqa: BLE001
            continue
        if name:
            try:
                await fr.locator('[data-herald-field="passkey"]').first.click(timeout=8000)
                return host_of(fr.url)
            except Exception:                                 # noqa: BLE001
                raise FillError("could not press the passkey button") from None
    return None


# --- passkeys --------------------------------------------------------------------

class Authenticator:
    """A virtual authenticator holding some passkeys, for one tab.

    Made over a DevTools session of the page, which must stay attached:
    Chromium removes the authenticator when it detaches."""

    def __init__(self, cdp, authenticator_id: str, rp_ids: list[str], until: float):
        self.cdp, self.id, self.rp_ids, self.until = cdp, authenticator_id, rp_ids, until
        self.asserted = 0

    @classmethod
    async def install(cls, page, credentials: list[dict], ttl: float) -> "Authenticator":
        cdp = await page.context.new_cdp_session(page)
        try:
            await cdp.send("WebAuthn.enable", {"enableUI": False})
            made = await cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
                "protocol": "ctap2", "ctap2Version": "ctap2_1", "transport": "internal",
                "hasResidentKey": True, "hasUserVerification": True, "isUserVerified": True,
                "automaticPresenceSimulation": True}})
            auth = cls(cdp, made["authenticatorId"], sorted({c["rpId"] for c in credentials}),
                       time.time() + ttl)

            def asserted(_event):
                auth.asserted += 1
            cdp.on("WebAuthn.credentialAsserted", asserted)
            for c in credentials:
                cred = {"credentialId": c["credentialId"], "isResidentCredential": bool(c.get("resident", True)),
                        "rpId": c["rpId"], "privateKey": c["privateKey"], "signCount": int(c.get("signCount", 0)),
                        "backupEligibility": True, "backupState": True}
                if c.get("userHandle"):
                    cred["userHandle"] = c["userHandle"]
                if c.get("userName"):
                    cred["userName"] = c["userName"]
                try:
                    await cdp.send("WebAuthn.addCredential", {"authenticatorId": auth.id, "credential": cred})
                except Exception:                             # noqa: BLE001
                    raise FillError(f"the browser refused a passkey for {c['rpId']}") from None
            return auth
        except FillError:
            await _detach(cdp)
            raise
        except Exception:                                     # noqa: BLE001
            await _detach(cdp)
            raise FillError("the browser would not make a virtual authenticator") from None

    async def counts(self) -> list[dict]:
        """Each credential's sign counter now, by a hash of its id (never its key)."""
        import hashlib  # noqa: PLC0415
        got = await self.cdp.send("WebAuthn.getCredentials", {"authenticatorId": self.id})
        return [{"id": hashlib.sha256(base64.b64decode(c["credentialId"])).hexdigest()[:32],
                 "rpId": c.get("rpId"), "signCount": int(c.get("signCount", 0)) & 0xFFFFFFFF}
                for c in got.get("credentials", [])]

    async def remove(self) -> None:
        try:
            await self.cdp.send("WebAuthn.removeVirtualAuthenticator", {"authenticatorId": self.id})
            await self.cdp.send("WebAuthn.disable")
        except Exception:                                     # noqa: BLE001
            pass
        await _detach(self.cdp)


async def _detach(cdp) -> None:
    try:
        await cdp.detach()
    except Exception:                                         # noqa: BLE001
        pass


# --- site sessions -----------------------------------------------------------------

def sessions_dir() -> pathlib.Path:
    d = config.HOME / "browser" / "sessions"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def session_path(name: str) -> pathlib.Path:
    if not NAME.match(name or ""):
        raise ValueError("a session name is lowercase letters, digits, '.', '_' and '-'")
    return sessions_dir() / f"{name}.json"


def _session_urls(urls: list[str]) -> list[str]:
    return [u for u in urls if isinstance(u, str) and u.startswith(("https://", "http://"))][:20]


async def save_session(ctx, name: str, urls: list[str]) -> dict:
    """Write the cookies these URLs would be sent, for a later restore."""
    urls = _session_urls(urls)
    if not urls:
        raise ValueError("no http(s) URLs to save a session for")
    cookies = await ctx.cookies(urls)
    path = session_path(name)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"saved": time.time(), "urls": urls, "cookies": cookies}, f)
    os.replace(tmp, path)
    return {"name": name, "cookies": len(cookies), "saved": time.time()}


async def restore_session(ctx, name: str) -> dict:
    """Put back saved cookies the browser no longer has. Expired ones are
    dropped; ones the browser has (perhaps newer) are left alone."""
    path = session_path(name)
    if not path.exists():
        return {"name": name, "restored": 0, "saved": None}
    data = json.loads(path.read_text())
    now = time.time()
    have = {(c["name"], c["domain"], c["path"]) for c in await ctx.cookies(data.get("urls") or [])}
    add = [c for c in data.get("cookies", [])
           if (c["name"], c["domain"], c["path"]) not in have and (c.get("expires", -1) in (-1, None) or c["expires"] > now)]
    if add:
        await ctx.add_cookies(add)
    return {"name": name, "restored": len(add), "saved": data.get("saved"),
            "kept": len(data.get("cookies", [])) - len(add)}


def session_status() -> list[dict]:
    out = []
    for p in sorted(sessions_dir().glob("*.json")):
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        now = time.time()
        live = [c for c in data.get("cookies", []) if c.get("expires", -1) in (-1, None) or c["expires"] > now]
        out.append({"name": p.stem, "saved": data.get("saved"), "cookies": len(live),
                    "sites": sorted({host_of(u) for u in data.get("urls", [])})})
    return out


def forget_session(name: str) -> bool:
    path = session_path(name)
    if path.exists():
        path.unlink()
        return True
    return False
