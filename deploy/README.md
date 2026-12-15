# Deploying vibe-herald

Everything a Kubernetes manifest for this image needs. The manifests live in
another repository; this file is their reference. Target: the homelab k3s
cluster, namespace `assistant`, beside the OpenCode server
(`opencode.assistant.svc.cluster.local`, port 80).

## Image

`ghcr.io/onlycs/vibe-herald:main` (moving) and `ghcr.io/onlycs/vibe-herald:<commit sha>`
(pinned), built by `.github/workflows/image.yml` on every push to `main`
after the tests pass. `linux/amd64` only (signal-cli's native build is amd64).

If the package is private, the cluster needs an image pull secret for
`ghcr.io` (a GitHub token with `read:packages`).

Runs as uid/gid 1000 (`herald`), entrypoint `tini -- /opt/herald/docker/entrypoint.sh`,
which runs `setup/container_defaults.py` and then `bin/herald-supervisor`.

It carries Playwright with its Chromium (`herald browse`, headless,
`PLAYWRIGHT_BROWSERS_PATH=/opt/playwright`) and Bitwarden's `bw` CLI
(`bw-oss-linux`, pinned by sha256) for the bitwarden extension.

## Workload shape

- **One replica, `Recreate` strategy** (or a StatefulSet). Two copies would
  share one SQLite ledger and one Signal account; Signal in particular breaks
  if two clients run the same account at once.
- `securityContext`: `runAsUser: 1000`, `runAsGroup: 1000`, `fsGroup: 1000`,
  `allowPrivilegeEscalation: false`, capabilities drop `ALL`. A writable root
  filesystem is needed (`/opt/herald` is written at run time: the `ledger`
  symlink, generated `CLAUDE.md`, skill links).
- Resources: 1Gi request / 3Gi limit. Collectors and the chat bridge are
  light and model work happens on the OpenCode server, but `herald browse`
  runs Chromium in this pod (a few hundred MB per open site). Chromium is
  started with `--disable-dev-shm-usage` in the container, so the default
  64Mi `/dev/shm` is enough.
- Healthcheck: the image's `HEALTHCHECK` is `bin/herald-supervisor --healthy`.
  As a Kubernetes liveness probe: `exec: ["/opt/herald/venv/bin/python",
  "/opt/herald/bin/herald-supervisor", "--healthy"]`, `periodSeconds: 60`,
  `timeoutSeconds: 30`, `initialDelaySeconds: 300`, `failureThreshold: 3`.
  A readiness probe can be `httpGet: {path: /healthz, port: 8790}` (Herald's
  MCP server).

## Volume

One PersistentVolumeClaim, `ReadWriteOnce`, mounted at **`/home/herald`**.
5Gi is plenty to start (the ledger, mail cache and signal-cli's store).

| path | what |
|---|---|
| `/home/herald/.herald` | `HERALD_HOME`: `config.json`, `secrets.json`, `ledger/` (facts.db, journal, state), `extensions/`, logs |
| `/home/herald/.herald/signal-cli` | signal-cli's account data (`signal.data_dir`); keys and session state for `theangadbot.01` |
| `/home/herald/.local/bin` | launchers for bundled extension commands (on PATH) |

Back up the PVC; it is the whole person. The program is in the image.

## Ports

| port | what | expose |
|---|---|---|
| 8790 | `bin/herald-mcp`, Herald's tools for OpenCode sessions (`/mcp`, `/mcp-private`, `/healthz`) | ClusterIP Service `herald` in `assistant`; the OpenCode pod must reach it. Nothing outside the cluster should. A NetworkPolicy allowing only the OpenCode pod is recommended: the endpoint is a shell, protected by a bearer token. |
| 8791 | `bin/herald-bridge`, the browser bridge: `/v1/pair`, `/v1/cookies/<integration>`, `/v1/push/subscribe`, `/push/` (page + service worker), `/healthz` | **The one port to publish through an ingress** (TLS, any hostname, e.g. `herald-bridge.<your domain>`): the canvas-bridge extension and the `/push/` page run in Angad's browser, wherever it is. Everything on it needs a device token except pairing (one-time codes, rate limited), the push page and health. Service port `bridge` on the same `herald` Service is fine. |
| 8792 | `bin/herald-secrets`, the secret paste page (`/s/<one-time token>`, `/healthz`); runs once `surfaces.secret_intake.url` is set | Only to Angad's devices: a **private** ingress (tailnet, VPN or LAN-only entrypoint), TLS, hostname = `surfaces.secret_intake.url`. Needs `surfaces.secret_intake.bind: "0.0.0.0"` (or env `HERALD_SURFACES_BIND=0.0.0.0`) so the Service can reach it; tokens are single use and expire. Never on the public ingress. |
| 8793 | `bin/herald-browser`, the browser view for `herald browse login` (`/v/<token>/...`, `/healthz`) **and** the live screen at `/vnc/` (relayed inside the pod to websockify on 127.0.0.1:6093, which needs the same token); runs once `surfaces.browser_view.url` is set | Same as 8792: private ingress only, TLS, hostname = `surfaces.browser_view.url`, route `/` (including `/vnc/` and WebSocket upgrades) to 8793 with no path rewriting. `surfaces.browser_view.bind: "0.0.0.0"`. |
| 8796 | `bin/herald-egress`, raw TCP (not HTTP): Squid's access log from drive/msoffice-egress, for the Office VM refusal alerts; on by default (`egress_alerts.enabled`) | Cluster only: Service port `egress-log` (TCP 8796) on the `herald` Service, and a NetworkPolicy ingress rule admitting **only** the msoffice-egress pod to it. Never on an ingress. See "Office VM egress alerts" below. |
| 5993, 6093 | x11vnc and websockify/noVNC, always 127.0.0.1 inside the pod | never; 8793 relays `/vnc/` |
| 9333 | the profile browser's DevTools, 127.0.0.1 | never |
| 8799 | setup page (`herald setup --web`, only while it runs) | not exposed; use `kubectl port-forward` |
| 8080 | signal-cli JSON-RPC daemon, bound to 127.0.0.1 inside the pod | never |

`surfaces.*.bind` takes `127.0.0.1` (default), `0.0.0.0`, `pod` (the pod's IP
from `$POD_IP`, set it with the downward API) or a private address; a public
address is refused. Prefer `0.0.0.0`: with `pod`, `kubectl port-forward` and
in-pod checks on 127.0.0.1 no longer reach the page. Both pages answer only
their tokens (everything else is a plain 404) and log no token or value.
Expose them only where Angad's own devices reach them, never on the public
`herald.<domain>` ingress that carries 8791.

With the Service named `herald` the default `HERALD_MCP_URL`
(`http://herald.assistant.svc.cluster.local:8790/mcp`) is already right.

The ingress for 8791 must route only to port 8791, never to 8790 (a shell
behind a bearer token) or 8799. Server-sent responses are small JSON; no
websocket or long-lived connection is needed (login pings go through the
browser's own push service, not through the ingress).

## Environment variables

| variable | required | default | what |
|---|---|---|---|
| `OPENCODE_SERVER_PASSWORD` | **yes** (Secret) | | basic-auth password of the OpenCode server (user `opencode`) |
| `HERALD_OPENCODE_URL` | no | `http://opencode.assistant.svc.cluster.local` | OpenCode server base URL |
| `HERALD_OPENCODE_USER` | no | `opencode` | basic-auth user |
| `HERALD_OPENCODE_MODEL` | no | `claude-agent/opus` | default model, `provider/model` |
| `HERALD_OPENCODE_LOCATION` | no | `/data/herald` | directory on the OpenCode server's filesystem where Herald's sessions live. **It must already exist there: OpenCode does not create it** and answers 404 `LocationNotFoundError` until it does (create it in the OpenCode pod's init container or image). Holds nothing of Herald's. |
| `HERALD_MCP_URL` | no | `http://herald.assistant.svc.cluster.local:8790/mcp` | how the OpenCode server reaches this pod's MCP server |
| `HERALD_MCP_TOKEN`, `HERALD_MCP_PRIVATE_TOKEN` | no | generated on first start into `secrets.json` | bearer tokens for `/mcp` and `/mcp-private`. Herald serves and registers them itself, so leave unset unless you want them in a Secret |
| `HERALD_MCP_PORT`, `HERALD_MCP_HOST` | no | `8790`, `0.0.0.0` | MCP listener |
| `HERALD_MCP_SUPERVISE` | no | `1` | `0`: the supervisor does not start herald-mcp (run it as a sidecar; see "Isolating herald-mcp") |
| `HERALD_BRIDGE_URL` | recommended | config `bridge.url` | the browser bridge's public https URL (the ingress), shown with `/pair` codes and used as the Web Push contact |
| `HERALD_BRIDGE_PORT`, `HERALD_BRIDGE_HOST` | no | `8791`, `0.0.0.0` | browser bridge listener |
| `HERALD_SIGNAL_ACCOUNT` | no | config `signal.account` | the account signal-cli is registered under (the bot's ACI, or its number) |
| `HERALD_MATRIX_PASSWORD` | no | secret `matrix.password` | the Matrix bot's password: first login, re-login on the same device if the token is revoked, cross-signing setup |
| `HERALD_MATRIX_ACCESS_TOKEN` | no | secret `matrix.access_token` | instead of a password login: a token (with config `matrix.device_id`) |
| `HERALD_CONFIG_OVERLAY` | recommended | | path of a JSON file (mount a ConfigMap) merged **over** `config.json` |
| `HERALD_SECRETS_OVERLAY` | recommended | | path of a JSON file (mount a Secret) merged **over** `secrets.json` |
| `HERALD_AUTOSTART` | no | `1` | `0` keeps the supervisor idle until `herald services enable` (e.g. to finish the setup interview first) |
| `TZ` | no | | the container clock; Herald's own schedule uses config `timezone` |

Set in the image, do not override: `HOME=/home/herald`,
`HERALD_HOME=/home/herald/.herald`, `HERALD_ROOT=/opt/herald`,
`HERALD_CONTAINER=1`, `PATH`.

## Config overlay (ConfigMap)

Mount at e.g. `/etc/herald/config.json` and set
`HERALD_CONFIG_OVERLAY=/etc/herald/config.json`. Values here win over
anything Herald writes to its own config, so keep it to what should not drift:

```json
{
  "timezone": "America/New_York",
  "signal": {
    "account": "<bot ACI or number, as registered with signal-cli>",
    "owner": "<Angad's Signal ACI (UUID) or phone number>"
  },
  "matrix": {
    "homeserver": "https://matrix-client.matrix.org",
    "user_id": "@<bot localpart>:matrix.org",
    "owner": "@angadtendulkar4:matrix.org"
  },
  "chat": {"primary": "signal", "transports": ["signal", "matrix"]},
  "canvas": {"base_url": "https://umd.instructure.com"},
  "umd": {"contact_email": "<address UMD feeds may contact>"}
}
```

## Secrets overlay (Secret)

Mount at e.g. `/etc/herald-secrets/secrets.json`, set
`HERALD_SECRETS_OVERLAY` to it. Mode 0400 is fine (uid 1000 must read it).

```json
{
  "purelymail": {"username": "<full address>", "password": "<Purelymail app password>"},
  "matrix": {"password": "<the bot account's password>"},
  "transit": {"wmata_api_key": "<developer.wmata.com key>"}
}
```

Secrets Herald generates or collects itself and keeps in the volume's
`secrets.json`: `mcp.token`, `mcp.private_token`, anything a session collects
with `herald secret request`.

## What each surface needs

**OpenCode.** `OPENCODE_SERVER_PASSWORD` (plus the URL if not the default),
and one thing on the OpenCode side: **the directory `HERALD_OPENCODE_LOCATION`
(default `/data/herald`) must exist on the OpenCode server's filesystem.**
OpenCode does not create it; until it exists every call at that location gets
404 `LocationNotFoundError`, which `herald doctor` reports as "create
HERALD_OPENCODE_LOCATION on the OpenCode server". Create it in the OpenCode
pod's init container (e.g. `mkdir -p /data/herald` on its data volume).
Nothing else is installed for Herald: Herald registers its MCP server at that
location on each turn. The OpenCode pod must be able to open TCP to
`herald:8790`.

A location the OpenCode server has only just started serving loads its model
list lazily, so the first `/api/model` there may not list `claude-agent`
yet; `herald doctor` asks once more before reporting the model missing.

**Signal (primary).** signal-cli runs inside this container as the
supervisor's `com.herald.signal` job (`herald chat signal-daemon`, which execs
`signal-cli --data-dir $HERALD_HOME/signal-cli -a <account> daemon --http
127.0.0.1:8080 --receive-mode on-start --no-receive-stdout`), started before
the chat bridge (`com.herald.chat`). Both jobs appear only once Signal is
configured. The bot account (`theangadbot.01`)
is registered once at deploy time, headless, into the volume:

```bash
kubectl -n assistant exec -it deploy/herald -- \
  signal-cli --data-dir /home/herald/.herald/signal-cli -a <ACI> register --recovery-key ...
```

Then set `signal.account` (the same ACI) and `signal.owner` (Angad's ACI or
phone number; Signal never reports usernames, so a username will not work),
and restart the pod. `herald chat status` shows what the bridge sees.

Conversations: the direct chat is "General"; `/topic <name>` creates a Signal
group with just Angad and the bot as another conversation. Approvals and
questions arrive as cards with a code (`A7`); answer `yes A7`, quote the card,
or react 👍/👎.

**Matrix (fallback), end-to-end encrypted.** Config `matrix.homeserver`
(`https://matrix-client.matrix.org` for matrix.org), `matrix.user_id` (the
bot), `matrix.owner` (`@angadtendulkar4:matrix.org`), and the secret
`matrix.password`. Alternatively `matrix.access_token` plus config
`matrix.device_id` (a token without its device id is refused, because the
crypto store belongs to one device); the password is still needed for
cross-signing.

- **Login happens once.** Herald logs in with the localpart as an `m.id.user`
  identifier (what matrix.org's MAS accepts), then keeps the device in
  `/home/herald/.herald/matrix/session.json`. A restart restores it; a revoked
  token is replaced by logging in again *on the same device*. Never delete
  that directory: it is the crypto store (`store/`, encrypted with the
  generated secret `matrix.store_key`), the session and the bot's
  cross-signing keys (`cross_signing.json`). Losing it means a new device and
  messages Herald can no longer read.
- **Cross-signing** is set up on first start: Herald creates the bot's keys
  and signs its device, so Element shows the device as verified by the bot.
  matrix.org allows the *first* upload without a password; if the bot account
  already has cross-signing keys (it was ever opened in Element), replacing
  them needs approval in a browser: Herald sends the link over Signal, approve
  it while signed in as the bot, then send `/matrix crosssign`.
- **Trust.** Your devices are trusted when your own cross-signing identity
  signed them (pinned the first time Herald sees it). A device it did not sign
  gets no room keys and is reported. If your identity changes, Herald stops
  sending on Matrix and tells you on Signal; `/matrix trust` accepts it.
- **Verifying Herald** from Element (its user page > Verify): Herald posts the
  emoji over Signal; reply `/matrix yes` if they match.
- Every room is encrypted: Herald creates rooms with encryption and turns it
  on in a room you invite it to; it never sends or reads plaintext there.
- `/matrix status` shows the device, cross-signing and your devices' trust.

**Mail, calendar, tasks, contacts (Purelymail).** `purelymail.username` and
`purelymail.password` (an app password). Defaults: IMAP
`imap.purelymail.com:993`, SMTP `smtp.purelymail.com:465`, DAV discovery from
`https://purelymail.com` (`/.well-known/caldav`, `/.well-known/carddav`);
override under `mail.*` and `dav.*` (Purelymail shows the exact per-user URLs
at purelymail.com/manage/calDavUrl and /manage/cardDavUrl). Purelymail has no
calendar screen: create calendars with `herald calendar create NAME`. Mark
which calendars are Angad's own with `calendars.roles` (`mine`), or `herald
amber` refuses to write to them. `herald setup --step mail` tests all four
protocols. Leave `purelymail.address` unset unless you want the purelymail
extension's admin/catch-all features; its mailbox collector would otherwise
read the same mail the core one does.

**More mail accounts (UMD Gmail).** Mail only (no calendar or contacts for
it yet). Config, in the overlay:

```json
{"mail": {"accounts": [
  {"id": "umd", "provider": "gmail", "address": "angad@umd.edu",
   "username": "angad@terpmail.umd.edu"}
]}}
```

Secrets: `mail_accounts.umd.username` (optional; overrides `username`) and
`mail_accounts.umd.password`, a Google app password (needs 2-Step
Verification on the account; a Workspace admin can forbid app passwords).
`provider: gmail` means IMAP `imap.gmail.com:993`, SMTP `smtp.gmail.com:465`,
folders INBOX and Sent (`[Gmail]/Sent Mail`, found by its special use),
X-GM-MSGID/X-GM-THRID/X-GM-LABELS when offered, and no copy appended to Sent
(Gmail files its own). Other keys per account: `imap_host`, `imap_port`,
`smtp_host`, `smtp_port`, `smtp_security`, `folders`, `sent_folder`,
`drafts_folder`, `trash_folder`, `save_sent`, `send_as_verified`, `aliases`,
`enabled`. The default Purelymail account is id `purelymail` and keeps its old
settings. `herald mail accounts` lists them; `herald doctor` reports each.
Entering or replacing a login: `herald setup --step mail` (choose the
account), or `herald secret request mail_accounts.umd.password --chat` in a
chat turn.

**Sending as angad@umd.edu.** Herald signs in to Gmail as
`angad@terpmail.umd.edu`. Gmail keeps another address in From only if it is a
verified "Send mail as" alias of that login (Gmail Settings > Accounts > Send
mail as); otherwise it rewrites From to the login. Herald never spoofs: the
first send from the account checks the copy Gmail filed in Sent, remembers
what Gmail did ($HERALD_HOME/run/mail-send-as.json), and from then on the
approval card shows the From recipients will actually see. If
angad@umd.edu is (or becomes) a verified alias, set `"send_as_verified": true`
on the account, or let the next send discover it.

**Canvas** (bundled, on by default) uses Angad's own browser session, no token:

1. Publish port 8791 through an ingress and set `HERALD_BRIDGE_URL` to it.
2. Install the canvas-bridge extension in Zen or LibreWolf: download
   `canvas-bridge.xpi` from the latest release
   (<https://github.com/onlycs/vibe-herald/releases/latest/download/canvas-bridge.xpi>)
   and open it in the browser. It is signed by Mozilla as an unlisted add-on
   (not on addons.mozilla.org), so no `about:config` change is needed, and it
   updates itself from the same releases; an update that adds permissions
   waits for you to approve it, by design. Only if signing ever fails is there
   an unsigned pre-release, which needs `xpinstall.signatures.required` =
   `false` (kept false while it is installed); see
   `browser/canvas-bridge/README.md`. Send `/pair` to Herald and enter the
   bridge URL and code in its options.
3. Open `<bridge>/push/` in that browser, enter another `/pair` code, allow
   notifications (LibreWolf: `dom.push.enabled` and
   `dom.push.connection.enabled` true first). Herald then pings it when the
   session lapses.
4. Without the extension: when Herald asks in chat, paste the
   `canvas_session` cookie as the next message there.

Herald generates and keeps in the volume's `secrets.json`: the VAPID key
pair (`bridge.push.vapid_*`), device token hashes (`bridge.devices.*`) and
push subscriptions (`bridge.push.subscriptions.*`). `herald bridge status`
lists them; `herald bridge revoke <device>` forgets one.

**Bitwarden** (bundled, on by default; `extensions/bitwarden/README.md`):
config `bitwarden.server_url` (the Vaultwarden URL; the pod needs HTTPS egress
to it), secrets `bitwarden.client_id` and `bitwarden.client_secret` (web
vault: Account settings, Security, Keys, View API key) and
`bitwarden.master_password`, each through `herald secret request`. Then
`herald bitwarden sync` builds the index (a job rebuilds it every 6 hours)
and `herald bitwarden coverage` lists which sites a vault passkey or TOTP
covers. bw's data, the index and saved site sessions live on the volume
(`$HERALD_HOME/bitwarden`, `$HERALD_HOME/browser/sessions`).

**Other extensions**: transit
needs `transit.wmata_api_key`; umd needs `umd.contact_email`, a CalDAV
calendar named "UMD Campus Events" (`calendars.write.campus_event`;
`herald calendar create "UMD Campus Events"`), and the folder campus mail is
filed into added to `mail.folders`.

## Chat status and parallel turns

Defaults in this fork (`config/defaults.json`), nothing required:

```json
{"chat": {"progress": "reactions", "parallel": true, "max_parallel_turns": 3}}
```

- `progress: "reactions"`: no progress, narration or thinking messages. The
  owner's own message carries the state: ⏳ waiting for a free slot, 💭
  working, removed when the reply (which quotes the message) or the error is
  sent. `"message"` restores the edited progress message.
- `parallel: true`: a message that arrives while the conversation is busy and
  does not quote the running request runs at once on a fork of the
  conversation's OpenCode session. Quoting a running request or its reply
  steers that request. `false` restores "every new message steers the running
  turn".
- `max_parallel_turns`: model turns at once across all conversations; beyond
  it a message waits with ⏳. ‼️ on your own ⏳ message steers it into the
  running turn it quotes (else the newest one), or starts it over capacity if
  nothing runs in that conversation.

If the ConfigMap overlay sets `chat.max_parallel_turns` (the old default was
2), raise it or drop it; the overlay wins over these defaults.

## Office VM egress alerts

drive/msoffice (the Office Online Server VM) reaches the internet only through
the allowlisting Squid in drive/msoffice-egress. Herald alerts on Signal when
that proxy refuses a request: a missing allowlist entry, or the VM doing
something it should not. Squid sends its log to `bin/herald-egress` (a
supervised job, TCP **8796**; 8793 is the browser view and 8795 the debug
page, so the port asked for originally was taken).

Homelab side:

- `herald` Service: add `{name: egress-log, port: 8796, targetPort: 8796,
  protocol: TCP}`.
- NetworkPolicy on the Herald pod: allow ingress to TCP 8796 from the
  msoffice-egress pod only (namespace `drive`, its pod labels). The socket has
  no authentication; that rule is what keeps others off it.
- Squid (msoffice-egress), sending only refused requests:

      acl refused http_status 403
      access_log tcp://herald.assistant.svc.cluster.local:8796 squid refused

  (or any acl that matches TCP_DENIED; Herald ignores every other line anyway).
  The format must be Squid's native `squid` logformat.

Herald side, all optional (`config/defaults.json`): `egress_alerts.enabled`
(true), `egress_alerts.port` (8796), `egress_alerts.daily_cap` (10),
`egress_alerts.name` ("Office VM"), `egress_alerts.bind` ("0.0.0.0").

What it does: only TCP_DENIED lines count; one Signal message per refused host
per day, sent about 60 s after the first refusal with the count ("Office VM
was refused: example.com (CONNECT, 3 times in 40 s)"); at most `daily_cap` a
day, then one "and N more" message. Lines that do not parse are ignored; lines
over 4 KB, more than 8 connections and more than 200 lines/s are dropped.
`herald egress` lists what was refused by day (facts `egress_denied` in the
ledger); the denied lines themselves are kept 7 days in
`$HERALD_HOME/raw/egress/`.

## `herald dev` and `herald homelab`

Herald files these requests; the chat bridge posts a card and, only after
Angad reacts 👍 to it, sends the request to a long-lived OpenCode session with
the server's normal permissions (model `claude-agent/opus`), then posts the
result under the card. Nothing to set on Herald's side beyond what the bridge
already has (`OPENCODE_SERVER_PASSWORD`). On the OpenCode side:

- dev: location `/data/work` must exist (it does: the vibe-herald checkout is
  `/data/work/vibe-herald`).
- homelab: on first use Herald runs, on the OpenCode server, `git clone
  git@codeberg.org:tendulkar/homelab.git /data/ops/homelab` (from `/data`), so
  the OpenCode pod's SSH config and deploy key must reach Codeberg; the session
  is told to read AGENTS.md and README.md first. The ServiceAccount gives it
  exactly the access AGENTS.md describes.

Optional config: `devwork.dev.location`, `devwork.homelab.location`,
`devwork.homelab.repo`, `devwork.<target>.model`. The session ids are in
chat state (`devwork.<target>.session`); `/dev --new ...` or `herald dev --new`
starts a fresh one.

## Isolating herald-mcp (recommended)

herald-mcp's shell is what Herald sessions run commands with. It already runs
with a scrubbed environment and the guard blocks reading process environments
and the secrets overlay, but it is the same Unix user as the bridge, which
holds `OPENCODE_SERVER_PASSWORD`. For a hard boundary run it as a second
container in the pod:

- main container: everything as now, plus `HERALD_MCP_SUPERVISE=0` (the
  supervisor then does not start herald-mcp);
- `mcp` container: same image, same volume at `/home/herald`, the secrets
  overlay mounted, command `["/opt/herald/venv/bin/python",
  "/opt/herald/bin/herald-mcp"]`, port 8790; **no `OPENCODE_SERVER_PASSWORD`
  and no Matrix token in its env**, and leave `shareProcessNamespace` off so
  it cannot see the main container's processes. Keep the same
  `HERALD_CONFIG_OVERLAY`/`HERALD_SECRETS_OVERLAY` and `TZ`.

Never put the OpenCode password into the secrets overlay or secrets.json:
those are files herald-mcp's container can read. Keep it as an env var of the
main container only.

## First start

1. Apply the PVC, Secret(s), ConfigMap, Deployment and Service.
2. The entrypoint creates `HERALD_HOME`, generates the MCP tokens, sets
   `mode: fork` (updates come from new images, never `git` in the pod),
   applies extension defaults and switches the supervisor on.
3. Register signal-cli (above).
4. Optionally run the setup interview, which writes who Angad is into the
   ledger: `kubectl -n assistant port-forward deploy/herald 8799` and
   `kubectl -n assistant exec -it deploy/herald -- herald setup --web`.
5. `kubectl -n assistant exec deploy/herald -- herald doctor` lists anything
   still missing.

## Updating

Push to `main`; CI builds `:main` and `:<sha>`. Roll the Deployment (or pin
the sha). Changes Herald makes to its own program inside the pod (fork mode)
are lost on the next image unless they were pushed to the repository.
