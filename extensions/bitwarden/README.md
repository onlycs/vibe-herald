# bitwarden

Herald logs in to the owner's accounts from a self-hosted Vaultwarden, through
Bitwarden's `bw` CLI, read only. Written for vibe-herald (not vendored from
upstream). The skill (`skills/bitwarden/SKILL.md`) is what a session reads.

| | |
|---|---|
| Free, no tap | the index: item names, URIs, usernames, folder, and *whether* an item has a password, notes, a one-time code, passkeys (and their site) and which custom fields. `herald bitwarden find/match/show/coverage` |
| Red `bitwarden.login` | one tap per whole login. The card names the item, account, site and reason. Fills username, password and one-time code into the `herald browse` tab, signs passkey steps, saves the site's session |
| Red `bitwarden.use` | one tap per use: one field (password, username, notes, TOTP, a custom field) to one stated command, as an environment variable or on stdin |
| Never | a vault write; a value in model context, logs, `actions`/`approvals` rows or errors |

## How a value stays out of sight

- **bw** runs only through `lib/bitwarden_vault.py`, which refuses every
  subcommand but `status`, `config server`, `login --apikey`, `logout`,
  `unlock`, `lock`, `sync`, `list items|folders` and `get item`. The vault is
  unlocked with the master password from `BW_PASSWORD` in bw's environment,
  the session key is held in memory and passed as `BW_SESSION` (never on a
  command line), and `bw lock` runs in a `finally`. bw's error text is mapped
  to a fixed list of messages.
- **Logins** go through the browse daemon (`lib/herald/browse_login.py`,
  core, names no password manager): values go only into frames on the item's
  own sites (Bitwarden's URI match rules), filled fields are marked and
  masked, `eval`/`html`/`network --body` are refused on that tab while a
  filled field holds a value, and every daemon reply has the filled values
  (and their URL/JSON/HTML encodings) replaced by `[secret]` for 30 minutes.
- **Commands** given a value get it in their environment or stdin; their
  output comes back with it removed.
- **The guard** (`safety.secret_programs`, `secret_endpoints`, `secret_paths`)
  blocks a session running `bw`, naming the browser's DevTools port, or
  reading `$HERALD_HOME/bitwarden/cli` and `$HERALD_HOME/browser/sessions`.
  Like every guard rule it is a tripwire for the same uid, not a sandbox (see
  docs/fork-plan.md S3).

## Second steps (2FA)

`herald bitwarden coverage` lists, from the index, which sites each method covers:

| Method | Covers | How |
|---|---|---|
| Passkey in Vaultwarden | items with a `fido2Credentials` entry whose rpId is the site (first factor or second) | a Chromium virtual authenticator (DevTools `WebAuthn` domain) on the tab, holding the vault's key for the length of the login |
| TOTP in Vaultwarden | items with a TOTP secret | computed here (RFC 6238, otpauth:// parameters, Steam) and filled |
| Approval on the owner's device | everything else that sends a push prompt (Microsoft Authenticator, Duo Push, Google prompts, GitHub Mobile) | Herald detects the prompt, messages the owner with the number to choose if the page shows one, and waits 3 minutes |
| Not covered | passkeys kept only on a phone or a hardware key (cross-device QR needs Bluetooth next to the server's browser), SMS/email codes (ask the owner), CAPTCHAs | the login stops and says which |

Passkey sign counters: Chromium adds one to a credential's counter per
assertion; Bitwarden never increments a passkey whose counter is 0 (every
passkey it creates). Such a passkey is installed at 0xFFFFFFFF, which wraps, so
the site sees 0 exactly as from the owner's own Bitwarden clients (tested). A
passkey imported with a non-zero counter rises from the higher of the vault's
counter and Herald's own record (`counters.json`); Herald cannot write it back,
so the owner's own clients may then present a lower counter than the site last
saw, which a strict site can treat as a cloned key.

## Sessions

After a login, the cookies the site's URLs would get are saved to
`$HERALD_HOME/browser/sessions/<site>--<item id>.json` (0600).
`herald bitwarden open <item>` puts back any the browser has lost (a restart
drops session cookies) before opening the site, so most repeat tasks need no
login. The login also ticks "remember me / trust this device" when the form
has one. `herald bitwarden sessions` lists them, `forget <item>` drops them.

## Deploy: what it needs

| What | Where |
|---|---|
| `bw` | in the image (`docker/Dockerfile`, bw-oss-linux pinned by sha256); elsewhere set `bitwarden.cli` |
| Chromium + Playwright | in the image (Debian `chromium`, `HERALD_BROWSER_EXECUTABLE`) |
| `bitwarden.server_url` | config: the Vaultwarden URL |
| `bitwarden.client_id`, `bitwarden.client_secret` | secrets, `herald secret request` (web vault: Account settings, Security, Keys, View API key) |
| `bitwarden.master_password` | secret, `herald secret request` |
| optional | `bitwarden.grant_minutes` (15), `bitwarden.data_dir` (`$HERALD_HOME/bitwarden`) |
| egress | the Herald pod reaches the Vaultwarden URL over HTTPS |

Job `index`: `herald bitwarden sync --quiet` every 6 hours.

## Tests

`tests/test_bitwarden.py` runs offline against `tests/fakebw` (a stand-in for
`bw` that keeps its login/lock state and records every call, refusing writes),
and, where Playwright and Chromium exist, a whole login (username, password,
one-time code, passkey with its signature checked) against a fake site through
the browse daemon's own command handlers. Core's half is `tests/test_browse_login.py`.
