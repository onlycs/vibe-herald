# vibe-herald fork plan

Angad's self-hosted Herald: runs in a container in the homelab k3s cluster
(namespace `assistant`), thinks through the in-cluster OpenCode server, talks
over Signal (Matrix as fallback), and runs mail/calendar/tasks/contacts on
Purelymail over IMAP/SMTP/CalDAV/CardDAV.

This file is the hand-off. A later session (or this one after a pod restart or
context compaction) should read it first and resume from the checklist.
Keep it current: tick items as they land on `main`, add commit hashes.

## Working layout

- Main checkout: `/data/work/vibe-herald` (branch `main`, remote `origin` =
  `git@github.com:onlycs/vibe-herald.git`, `upstream` = benmross/herald).
- Virtualenv: `/data/work/venv` (`uv venv` + `requirements.txt` + pytest),
  symlinked as `venv` into each checkout/worktree (gitignored).
- Parallel work happens in git worktrees `/data/work/wt-<name>` on branches
  `wip/<name>`, pushed to origin for safety and merged into `main`.
- Baseline before the fork work: `python -m pytest` = 1204 passed, 28 skipped;
  `tools/check.py` = "architecture holds" (warnings only).

## Checklist

### 1. OpenCode engine (branch: wip/opencode -> main, c51c24e)
- [x] `opencode` engine in `lib/herald/think.py` (`_run_opencode`) over the
      OpenCode v2 HTTP API; `lib/herald/opencode.py` is the HTTP client
- [x] default engine; config `engines.opencode.*`, env `HERALD_OPENCODE_URL`,
      `OPENCODE_SERVER_PASSWORD`, model default `claude-agent/opus`, effort -> variant
- [x] new session per conversation, resume by session ID
- [x] streaming progress (SSE `/api/event`) into `Progress`
- [x] steering (`delivery: "steer"`), interrupt for `/stop` (verified live)
- [x] `/models` from `GET /api/model`
- [x] `runs` / `run_phases` bookkeeping (verified live)
- [x] structured JSON output for cycles (prompt + parse + one repair turn)
- [x] Herald MCP server (`bin/herald-mcp`, `lib/herald/mcpserver.py`) with
      `tools/guard.py` applied in-process; MCP `notifications/cancelled` kills
      the running shell
- [x] prose Stop hook ported as a Herald-side post-turn check
- [x] private sessions via `/mcp-private` + `HERALD_MCP_PRIVATE_TOKEN`;
      `private.destroy` deletes the OpenCode sessions
- [x] tests: `tests/test_opencode.py` (fake OpenCode server) + `tests/conftest.py`
      (throwaway HERALD_HOME for the suite, legacy engine config for old tests)
- [x] docs/architecture.md: rule dropped and explained; "The OpenCode engine"
      section (hooks -> MCP guard + post-turn prose; private; gaps)
- [x] supervisor job for `herald-mcp` (`services.mcp_jobs`); tokens generated
      at first start (`setup/container_defaults.py`); check.py rule: only
      think.py prompts the OpenCode server
- [x] SSE read latency fix (read1 instead of iter_lines), verified live

### 2. Chat surfaces: Signal (primary), Matrix (fallback), Telegram removed (branch: wip/chat)
- [x] transport-agnostic chat layer (`lib/herald/chat/`), migration 0014
- [x] Signal transport over signal-cli JSON-RPC (HTTP daemon in the container)
- [x] Matrix transport, end-to-end encrypted (wip/matrix-e2ee; Decisions "Matrix E2EE")
- [x] bridge ported (`bin/herald-chat`), commands, threads, attachments,
      splitting, progress, owner-only auth, approvals/questions, outbox and
      turn recovery
- [x] Telegram code, setup step and tests removed; `herald-rootd` dropped
- [x] tests (mock signal-cli and homeserver): tests/test_chat_*.py
      (all on wip/chat; merge pending)

### 3. Purelymail over IMAP/SMTP/CalDAV/CardDAV, Google removed (branch: wip/pim)
- [x] IMAP reader with UIDVALIDITY/UID cursors (`collectors/mail.py`,
      `lib/herald/pim.py`)
- [x] SMTP send (red `mail.send` in `red.py`, approval every time, copy
      APPENDed to Sent)
- [x] CalDAV events + VTODO tasks with sync-token/ctag/etag cursors
      (`lib/herald/dav.py`, `collectors/calendars.py`, `collectors/tasks.py`)
- [x] CardDAV contacts (`collectors/contacts.py`)
- [x] single write door `lib/herald/pimwrite.py` replacing `gwrite.py`,
      `actions` audit, no iTIP (no ATTENDEE added, SCHEDULE-AGENT=CLIENT,
      `Schedule-Reply: F`, DAV POST classified red)
- [x] `herald amber` works on the new door (same refusals)
- [x] google-workspace skill and Google setup removed; `mail-calendar` skill,
      `herald setup --step mail`, `herald mail|task|calendar|contact`
- [x] tests (`tests/test_pim.py` with `tests/fakepim.py`: fake IMAP, SMTP,
      CalDAV/CardDAV)
- [x] Drive/Docs/Sheets writes removed (no Purelymail equivalent); Google
      deps dropped from requirements.txt
- [ ] live test against the real Purelymail account (needs Angad's app
      password); CalDAV sync-collection and MKCALENDAR support unverified

### 4. Bundled extensions canvas, umd, transit (branch: wip/ext)
- [x] vendored under `extensions/` with upstream attribution (f0d5d2a; each
      README's header names the upstream commit, author and licence status)
- [x] no Google, no Telegram, no systemd; supervisor jobs (manifest `jobs`,
      89ecb8d; umd 0c8a479; transit 4c50e88)
- [x] ~~Canvas headless login (API token `canvas.token`, a4bca68)~~ replaced
      (wip/canvas-session): browser session cookie, kept fresh by the
      canvas-bridge extension, Web Push login pings and a chat cookie paste;
      see Decisions "Canvas session". Merged to main in 09bcfbb; CI green
      (check, image, canvas-bridge). Not yet exercised against real ELMS,
      a real push service or a real browser: needs Angad's ingress + pairing.
- [x] enabled by default for this install; keys documented (88c6e60,
      04f829a; each extension README has a "Deploy: what it needs" table)
- [x] after wip/pim merges: resolve every `TODO(pim-merge)` in
      `extensions/umd/lib/umd_pim.py` and `collectors/campus_calendar.py`
      (done on wip/pim: the assumed API is the real one; `REQUIRES` adds
      `calendar`)
- [x] container entrypoint runs `python setup/container_defaults.py` before
      `bin/herald-supervisor` (docker/entrypoint.sh)

### 5. Container image and CI (branch: main)
- [x] `docker/Dockerfile`: debian:trixie-slim, checkout at /opt/herald + venv,
      signal-cli 0.14.10 native (sha256 pinned), one volume /home/herald
      (HERALD_HOME=/home/herald/.herald, signal-cli data under it)
- [x] entrypoint: container_defaults.py (MCP tokens, mode=fork, extension
      defaults, autostart unless HERALD_AUTOSTART=0) then `bin/herald-supervisor`
- [x] `.github/workflows/image.yml` -> `ghcr.io/onlycs/vibe-herald:{main,sha}`
      (tests gate the push); check.yml switched to pytest
- [x] `deploy/README.md`: env vars, secrets, ports, volume paths, probes,
      first start (written against the chat/pim WIP keys; recheck after merge)
- [x] `HERALD_CONFIG_OVERLAY` / `HERALD_SECRETS_OVERLAY`: mounted JSON merged
      over config.json / secrets.json (ConfigMap + Secret), never written back
- [x] image built and pushed by CI (`image` green since eccc0b2); `check`
      green since 9292f5f. Cause of the red `check`: tests/conftest.py undid
      test_browse_daemon's class-level `config.HOME` patch (those tests only
      run where Playwright is installed, i.e. in check.yml). check.yml now
      annotates failed tests (tools/junit_annotations.py), since job logs need
      auth to read and annotations do not.

### 6. Tests and checks
- [x] `python -m pytest` green on main after all merges (1099 passed, 28
      skipped; lower than 1204 because Telegram/Google tests were deleted and
      replaced), plus each bundled extension's own tests
- [x] `tools/check.py`: "architecture holds" (with HOME not /data: in this pod
      HOME=/data and the personal-path scan counts every /data path; CI and the
      container are unaffected)

### 7. Bitwarden/Vaultwarden logins (branch: wip/bitwarden -> main, ca45e8a)
- [x] `extensions/bitwarden/` (bundled, on by default): `bw` wrapper that
      refuses every non-read subcommand, unlock per use and lock in `finally`
      (`lib/bitwarden_vault.py`); free index of names/URIs/usernames
      (`herald bitwarden find|match|show|coverage`, job every 6 h)
- [x] red `bitwarden.login` (one tap per whole login, 15-minute grant on the
      same tab via `herald bitwarden fill --approval`), red `bitwarden.use`
      (one field to one stated command, env or stdin, output scrubbed)
- [x] core `lib/herald/browse_login.py` + browse daemon commands
      `login_scan|login_fill|login_click|unseal|webauthn|site_session`; sealed
      tabs, every daemon reply scrubbed; `herald browse unseal`
- [x] passkeys through a CDP virtual authenticator (counter-0 passkeys stay 0);
      TOTP computed locally; push-prompt approval on the owner's phone;
      `herald bitwarden coverage` reports which sites each covers
- [x] per-site saved sessions (`$HERALD_HOME/browser/sessions`,
      `herald bitwarden open` restores them); "remember this device" ticked
- [x] guard: `safety.secret_programs` (bw), `secret_endpoints` (DevTools
      port), secret paths for bw's data and saved sessions
- [x] image: `bw` 2026.11.1 (oss) pinned by sha256 (Playwright and its
      Chromium were already added in 631ffa6/67099da);
      `--disable-dev-shm-usage` in the container
- [x] tests: `tests/test_browse_login.py` (real Chromium: fill, seal, OTP
      boxes, passkey signature + counter 0, sessions, guard),
      `extensions/bitwarden/tests/` (fake `bw`, whole multi-step login in a
      real browser through the daemon's handlers); `herald check` holds
- [ ] live run against the real Vaultwarden and a real site (needs the
      server URL, API key and master password); the spec
      `ledger/state/areas/accounts.md` was not readable from the dev pod, so
      this was built from the request's summary: check it against the spec

### 8. Browser sign-in view and secret page in the container (branch: wip/browser-view)
- [x] image: xvfb, x11vnc, novnc, websockify; /tmp/.X11-unix made (non-root
      Xvfb cannot, and with -nolisten tcp it then has no socket at all)
- [x] the supervisor already runs bin/herald-browser and bin/herald-secrets
      from the launchd table once `surfaces.browser_view.url` /
      `surfaces.secret_intake.url` are set; no systemd involved (verified)
- [x] `surfaces.*.bind` (lib/herald/bindaddr.py; env HERALD_SURFACES_BIND):
      127.0.0.1 default, 0.0.0.0, `pod`, or a private address; public refused
- [x] the view page relays `/vnc/` to websockify on 127.0.0.1:6093, so one
      port (8793) carries the view and the live screen; x11vnc and websockify
      never leave loopback; `/healthz` on 8793 and 8792
- [x] herald-browser replaces a headless profile browser started before it
      (nothing unfinished in it) with a headed one
- [x] CI smoke test of the built image before it is pushed (docker/smoke.sh:
      real entrypoint and supervisor, dummy URLs, bind 0.0.0.0; 8793/8792
      answer on the container IP, 6093/5993 only on loopback, a link's token
      reaches x11vnc through 8793/vnc/ and a wrong one does not)
- [ ] homelab: private ingress for 8793 and 8792, URLs and binds in the
      ConfigMap (deploy/README.md "Ports")

### 9. Agent session control (branch: wip/agent-control)
- [x] `herald agent status|report|interrupt|followup|cancel|queue`, the
      `agent_runs` queue, wake-up turn on reports (D5); herald-self skill
- [x] tests: tests/test_agent_sessions.py (bridge with a stand-in run; pump,
      interrupt, follow-up session and restart collection against the fake
      OpenCode server; the CLI), tests/test_devwork.py updated

### 10. Read-only asks and approval tokens (branch: wip/agent-ask)
- [x] `herald agent ask|answer` (one-way fork, ruleset and environment set
      before the prompt, banner, fork deleted), `devwork.write_session_ok`
- [x] approval tokens on every write prompt (dev, homelab, follow-up), card
      MAC, check in `devwork.run`; check.py: only devwork.py may call
      `think.delegate`/`think.ask_fork`
- [x] tests: tests/test_agent_ask.py (fake server applies the ruleset; ask can
      quote, cannot edit/push, parent unchanged; untokened/altered/replayed/
      re-pointed/pre-restart refused; edited card re-posted); live probe of
      the rules against the real OpenCode server
- [ ] homelab: proxy holding the OpenCode password; read-only SA for asks;
      read-only repository mount for asks (D6)

## Branch state (updated 2026-12-04, evening)

All four branches are merged into `main` (wip/opencode c51c24e, wip/ext
b6a44a9, wip/chat 5db6b7e, wip/pim 63191a6; merge commits cec691b, then
"Merge wip/chat", eccc0b2). The wip/* branches and /data/work/wt-* worktrees
are finished and can be deleted. After the merges on main:
- 92ae15f: OpenCode tool calls get the turn's chat topic
  (`$HERALD_HOME/run/opencode-sessions/<sid>.json`, read by herald-mcp from
  `_meta["ai.opencode/sessionID"]`).
- dc90368 / e15e5b7: deploy/README.md and docs/docker.md match the merged code.

Remaining, none blocking: live tests against real Signal, Matrix and
Purelymail (need Angad's credentials); first CI image build; see "Known gaps".

## Known gaps

- Deployment finding (fixed): OpenCode does not create
  `HERALD_OPENCODE_LOCATION`; Herald now reports a missing location as
  "create HERALD_OPENCODE_LOCATION on the OpenCode server" (opencode.LocationMissing)
  and the doctor's model check retries once for a new location's lazily
  loaded model list. The OpenCode pod's init creates /data/herald.

- Matrix: no server-side key backup (the crypto store on the volume is the
  only copy of the bot's Megolm sessions); emoji verification is tested
  against matrix-nio standing in for Element, not against Element itself.
- signal-cli `--receive-mode on-start`: messages received while the bridge was
  down are lost if signal-cli also restarts before the bridge reads them.
- Chat commands and card answers are not journaled; one arriving in the instant
  before a crash is lost.
- OpenCode's own `webfetch`/`websearch` are not seen by the egress rule.
- Private sessions: no bubblewrap in an unprivileged pod, so the private shell
  is restricted to read-only programs; transcripts live on the OpenCode server
  until the private conversation ends.
- Extension hooks (`hooks/hooks.json`) do not run on the opencode engine.
- Quota readings (`/usage`) are not implemented for the opencode engine.
- `herald attach` has no terminal for opencode; use OpenCode's own UI.
- IMAP change detection rescans recent UIDs/flags each pass (no CONDSTORE).
- Bitwarden: tested against a fake `bw` and a fake site only; the real bw
  CLI's messages are matched by pattern (B1) and may need adjusting. Imported
  passkeys with a non-zero counter can regress at the site when used from
  Bitwarden's own clients afterwards (B5). Logins in cross-origin iframes
  whose host is not in the item's URIs get nothing (by design); WebAuthn
  ceremonies inside such iframes are untested. The daemon's scrub list is in
  memory: after a daemon restart, a still-filled field is protected only by
  the seal check, not by scrubbing.

### Chat: progress (branch wip/chat)
- Complete and pushed; suite green (1086 passed, 28 skipped), check.py holds
  (its "nothing personal" check fails only where HOME=/data, on main too).
- Left for later: Matrix E2EE; Claude account switching (cswap) cards in chat;
  merging Matrix multi-file uploads into one turn.

## Decisions

1. **How OpenCode sessions reach Herald: an MCP server Herald exposes.**
   OpenCode sessions run on the OpenCode server's filesystem, in another pod.
   Herald runs `bin/herald-mcp` (streamable HTTP, port 8790, bearer token
   `HERALD_MCP_TOKEN`) inside its own container. Its tools (`shell`, `read`,
   `write`, `edit`, `glob`, `grep`, `ls`) run in Herald's checkout as the Herald
   user, so every path in every prompt (`ledger/...`, `herald amber ...`) keeps
   meaning what it meant. Before each turn the engine registers the server with
   OpenCode (`PUT /api/experimental/mcp/herald?location[directory]=...`) at a
   dedicated location (`engines.opencode.location`, default `/data/herald`),
   so other OpenCode sessions never see it. Each Herald session is created
   with a permission ruleset that denies every built-in tool (`shell`, `read`,
   `edit`, `glob`, `grep`, `subagent`, `question`, `execute`...) and allows only
   `herald_*`, `webfetch` and `websearch`. Rejected alternatives: shipping
   commands over HTTP one by one (reinvents MCP badly); a shared volume (the
   cluster has no RWX storage between the two pods, and it would expose secrets
   to the OpenCode pod).
2. **The guard moves into the MCP server.** `tools/guard.py` was a Claude Code
   PreToolUse hook. With every tool call arriving at Herald's MCP server,
   `lib/herald/safety.py` and `lib/herald/policy.py` are applied in-process
   before the call runs, on every engine-independent tool. This is stronger
   than the hook (it cannot be unregistered from the session side). The gap:
   `webfetch`/`websearch` run on the OpenCode server and are not inspected by
   the egress rule (they are GETs; documented).
3. **The prose Stop hook becomes a post-turn check in the engine adapter.**
   After a turn finishes, the final text is linted with `prose.py`; in `block`
   mode a flagged reply is sent back once into the same session with the list,
   and the rewrite is what is returned. Same cost (one round trip), same log.
4. **Structured output:** OpenCode v2 has no native JSON-schema response format,
   so the schema goes into the prompt, the final text is parsed, and one repair
   turn is sent on a parse failure (as the Kiro adapter does).
5. **Effort -> variant:** `low|medium|high|xhigh|max` map 1:1 to the
   claude-agent variants; `ultra` maps to `max`; `minimal` to `low`.
6. **claude/codex/kiro engines stay in the code but are disabled by default**
   (`engines.enabled = ["opencode"]`). No CLI is installed in the image.
7. **Private sessions:** a second MCP registration (`herald-private`, its own
   token) whose tools refuse writes and run commands with `HERALD_PRIVATE=1`.
   OpenCode keeps the transcript on its server; Herald deletes the session when
   the private conversation ends. Documented as a weaker guarantee than the
   bubblewrap version.
8. Root bot (`herald-rootd`) is dropped: no root in the container.

### Extensions

9. **Vendored, not installed.** canvas, umd and transit are copied into
   `extensions/` (upstream `git archive`, no nested `.git`) rather than
   `herald ext install`ed into `$HERALD_HOME`, so the image carries them and
   `herald ext update` never fast-forwards over the container changes. None of
   the three upstream repositories has a LICENSE file; the author's Herald is
   MIT, and each README records that.
10. **Enabled by default through `config/defaults.json`.** `extensions.<name>.enabled`
    and `capabilities.<key>` for canvas, umd, transit and purelymail, because
    `Extension.enabled` and `capabilities.enabled` already read the merged
    config: no new code path, and the user's config.json still wins. Rejected:
    a first-run config file the entrypoint seeds (a second source of truth that
    only exists in the container). What a bundled extension never gets without
    an install step (its manifest's setting defaults, launchers for its
    commands, skill links) is done by `setup/container_defaults.py`, idempotent,
    which the entrypoint runs at every start.
11. **Extension jobs are a manifest field, not unit files.** `"jobs": [{"name",
    "command", "every_minutes" | "at" | "keepalive"}]`. `setup/services.py`
    adds them to the launchd table (which *is* the supervisor's table), and
    renders `herald-ext-<ext>-<job>` service/timer units on systemd. Only umd
    needed one (the campus review at 01:45/07:45/13:45/19:45); canvas's
    keepalive/login units died with the browser login, and transit's schedule
    rebuild was already a collector on the shared timer.
12. **Canvas: personal access token** (superseded; see "Canvas session" below).
13. **umd: one adapter, `extensions/umd/lib/umd_pim.py`.** Mail is read from
    mail-role `message` facts by IMAP folder (`umd.event_mail_folders`,
    falling back to upstream's `umd.event_mail_labels`); calendar reads and
    writes go through the write door, assumed to be `herald.pimwrite` with
    gwrite's calendar API, plus core `calsync` (assumed retargeted by
    wip/pim). Until the door exists, the calendar pass reports
    `calendar_unavailable` and writes nothing, and the review still judges.
14. **`tools/check.py` now scans enabled bundled extensions** (tier rules and
    collector contract) as it already scanned personal ones.

### Chat

15. **One bridge, every transport.** `bin/herald-chat` runs each configured
    `Transport` (`lib/herald/chat/signal.py`, `matrix.py`) in its own receive
    thread feeding one queue; everything above the transport (sessions, the
    journal, the outbox, commands, cards) is shared. Keys are
    `<transport>:<conversation>`; message ids are strings. Telegram's tables
    became `chat_turns`, `chat_outbox`, `chat_log`, `chat_sessions`,
    `chat_messages` (migration 0014 keeps old rows under transport
    `telegram`); new: `chat_cards`, `chat_state`.
16. **Signal through signal-cli's HTTP daemon**, run by the supervisor as job
    `com.herald.signal` (`herald chat signal-daemon` execs
    `signal-cli --data-dir $HERALD_HOME/signal-cli -a <account> daemon --http
    127.0.0.1:8080 --receive-mode on-start --no-receive-stdout`), listed before
    `com.herald.chat`. Calls go to `POST /api/v1/rpc`; events come from the SSE
    stream `GET /api/v1/events`, resumed with `Last-Event-ID` (saved only after
    journaling). Gap: with `on-start`, events the daemon received while the
    bridge was down are lost if the daemon restarts before the bridge reads
    them (it keeps 1000 in memory). Formatting is `textStyle` ranges; edits use
    `editTimestamp` and are capped at 9 per message (Signal clients stop
    applying edits around ten), at most one per 20 s. Long messages split at
    2000 characters.
17. **Owner and topics.** `signal.owner` must be an ACI or a phone number
    (Signal never reports a sender's username). Topics: the direct chat
    ("General"), and groups whose members are only the owner and the bot.
    `/topic <name>` creates one with `updateGroup`; a group the owner creates
    and adds the bot to is accepted every five minutes if nobody else is in it.
    Groups and rooms with anyone else are ignored and logged.
18. **Cards instead of buttons.** Approvals (`A7`), questions (`Q3`), pickers
    (`M12`) and other choices (`C5`) are messages with a code. Answers: `yes
    A7` / `no A7` / `Q3 2`, a quote of the card with yes/no/number (or free
    text, for a question), a reaction (👍 👎 1️⃣...), or for a picker a bare
    number. A card is bound to its conversation and message, expires, and is
    consumed atomically; the bridge records, the asker acts. This relaxes
    upstream's "typing yes is not consent" to "typing yes *bound to the card's
    code or quote* is consent", which the task required; a bare "yes" is still
    conversation. `/models` and `/effort` are numbered cards.
19. **Matrix over plain HTTP** (`requests`, no matrix-nio): `/sync` with a
    saved `next_batch` (first run starts from now), `m.replace` edits,
    `m.reaction`, `m.typing`, uploads to `/_matrix/media/v3/upload`, downloads
    from the authenticated `/_matrix/client/v1/media/download` with a legacy
    fallback. Outbox sends reuse a transaction id so retries are deduplicated.
    (Superseded: Matrix is now end-to-end encrypted through matrix-nio; see
    "Matrix E2EE" below.)
20. **Primary and fallback.** `chat.primary` (default `signal`) gets digests and
    alerts; on a failed send `chat.deliver` tries the other configured
    transport's home (Matrix: `matrix.home_room`, else a direct room created on
    first use and remembered in `chat_state`). `chat.updates` can name a topic
    for them instead.
21. **Engines.** `/claude`, `/codex`, `/kiro`, `/opus`, `/sonnet`, `/fable` are
    gone; `/engine` lists enabled engines and `/engine <name>` switches (a
    summary carries over). `codex_transport="app-server"` is passed only for
    codex. The Claude account-switch (cswap) options of the usage-limit card
    are not offered in chat.
22. **Dropped with Telegram:** forum-topic name dots, album and split-paste
    merging (Signal sends files and long text in one message), the root bot
    (`herald-rootd`, `herald root`, `rootcmd.py`, its check.py rule).
    Extension command files may be `chat_commands.py` (or the old
    `telegram_commands.py`). `think.py` still exports the bridge's topic key as
    `HERALD_TELEGRAM_TOPIC`; notify also reads `HERALD_CHAT_TOPIC`, so the
    engine can rename it later.

### PIM

15. **Fact sources renamed to neutral names**: `mail` (kinds `message`,
    `thread`, `label`), `calendar` (kinds `event`, `calendar`), `tasks`
    (kinds `task`, `list`), `contacts` (kind `person`). Every consumer
    (snapshot, scout, search, deadlines, calsync, applications,
    opportunities, ledger skill) was updated. Collectors are `mail`,
    `calendars` (not `calendar.py`: a script directory named like the stdlib
    `calendar` module shadows it for `email` and `http.cookiejar`), `tasks`,
    `contacts`. Old migrations that mention `gcal` are left as history.
16. **Message identity is a hash of the Message-ID** (`pim.message_key`,
    32 hex), stable across folders and moves; `data.folder` (inbox first),
    `data.locations` ({folder: uid, uidvalidity, flags}), `data.labels` (IMAP
    keywords plus every folder name), `data.message_id`, `data.thread_id`
    (hash of the first References id). Raw messages are cached (mode 600)
    under `ledger/raw/mail/<id>.eml` for images and attachments.
17. **Event shape kept as gwrite's** (summary, start/end blocks, colorId,
    extendedProperties.private, attendees, organizer) so calsync, deadlines,
    amber, scout and umd did not change. `ical.py` maps it to VEVENT; Herald's
    identity is one `X-HERALD-PRIVATE` JSON property; colorId is a 1-11
    palette id written as RFC 7986 `COLOR` plus `X-HERALD-COLOR-ID`. Event ids
    are resource names; one instance of a series is `<resource>#<recurrence
    id>` and is written as an override. Calendar ids are collection URLs;
    fact external_ids are `<calendar url>::<event id>`. `syncHash` now hashes
    instants in UTC so a server's choice of zone cannot read as a hand edit.
18. **The door's public API** (`lib/herald/pimwrite.py`): reads
    `calendar_id`, `primary_calendar_name`, `calendars`, `calendar_window`,
    `calendar_raw_window`, `calendar_event`, `tasklists`, `tasklist_id`,
    `default_tasklist`, `build_event`, `summarize`, `merge_for_update`,
    `field_hash`, `norm_title`, `same_start`, `compose`, `keyword`; writes
    (each takes `con`, `actor`, logs, refuses in private mode)
    `calendar_insert/update/patch/cancel/restore/delete_own/delete_synced`,
    `calendar_create`, `task_create/complete/reopen`, `tasklist_create`,
    `mail_label`, `mail_mark_read`, `mail_move`, `mail_trash`,
    `mail_folder_create`, `mail_draft`, `contact_set_address`.
19. **Policy polices protocols, not Google methods.** `policy.find_calls`
    finds SMTP sends (red), IMAP STORE/COPY/MOVE/APPEND/CREATE/UID EXPUNGE
    (amber), EXPUNGE/DELETE/SETACL (red), DAV PUT/DELETE/MKCALENDAR/PROPPATCH
    (amber), POST/ACL (red); each family only in code mentioning its protocol.
    `guard.decide_google` became `decide_tiers` (herald-mcp calls it
    unconditionally now).
20. **Secrets and settings.** One login: secrets `purelymail.username`,
    `purelymail.password`. Settings `mail.imap_host` (imap.purelymail.com),
    `mail.imap_port` (993), `mail.smtp_host` (smtp.purelymail.com),
    `mail.smtp_port` (465), `mail.smtp_security` (ssl|starttls),
    `mail.folders` (INBOX, \Sent), `mail.addresses`, `mail.initial_days`,
    `mail.batch_per_folder`, `mail.cache_days`, `dav.url`
    (https://purelymail.com), `dav.caldav_url`, `dav.carddav_url`,
    `calendars.primary`, `tasks.default_list`. Capabilities `mail`,
    `calendar`, `contacts` (on by default; "off" until the secrets exist).
21. **Purelymail URLs verified** from purelymail.com/docs/setup/technical
    (IMAP 993 TLS, SMTP 465 TLS or 587 STARTTLS) and /docs/webDav (CalDAV and
    CardDAV: server https://purelymail.com, per-user URLs at
    /manage/calDavUrl, /manage/cardDavUrl; "only the basic CalDAV RFC 4791";
    no calendar UI). `/.well-known/caldav` and `/.well-known/carddav` answer
    401 with Basic auth (exist). Sync-collection support is not documented,
    hence the ctag/etag fallback.
22. **The purelymail extension stays** for routing/Sieve red actions; its
    `draft` now calls `pimwrite.mail_draft`, and its own mailbox collector is
    superseded (leave `purelymail.address` unset so mail is read once).
23. **Removed:** Drive/Docs/Sheets writes (`drive-upload` act kind), Google
    Tasks/People/Gmail/Calendar code, `setup/google.py`, the
    `google-workspace` skill, `{{GOOGLE}}` unit placeholders,
    `google.credentials_dir`.

### Canvas session (branch wip/canvas-session)

C1. **No API token.** UMD students cannot count on being allowed one, so
    Canvas is reached with the browser session cookie (`canvas_session`),
    replayed against /api/v1 by `extensions/canvas/lib/canvas_access/session.py`
    (upstream's SessionStore, tightened): no Authorization header and
    `trust_env=False` (an empty bearer makes Canvas reject; ~/.netrc would add
    Basic); CSRF from `_csrf_token`, fetched with a GET of the Canvas root if
    missing, refreshed once on a 422; `while(1);` stripped only when present;
    401, a redirect to login or off-host, any redirect from users/self, or HTML
    means expired. Cookies in `canvas.auth_dir` ($HERALD_HOME/canvas, 0700).
C2. **No browser on the server.** The first plan (headless Chromium doing
    the UMD SSO/Duo round trip) was dropped by Angad before it was built;
    nothing browser-related is in the image.
C3. **The canvas-bridge extension** (`browser/canvas-bridge/`, MV2 with a
    non-persistent background page, gecko id `canvas-bridge@vibe-herald.onlycs`,
    min 140.0) is passive: on every `canvas_session` change, at startup and
    every 30 minutes it checks users/self and posts the Canvas host's cookies
    to `/v1/cookies/canvas`. It reads cookies for one configured origin only
    (with `firstPartyDomain: null` and `partitionKey: {}` for LibreWolf's FPI
    and dFPI), never opens a tab, sends nothing until paired. Herald keeps any
    fresh verified cookie, asked for or not.
C3a. **Distribution: signed unlisted, from GitHub releases** (Angad). CI
    signs with `web-ext sign --channel=unlisted` (Mozilla signs it; nothing is
    listed or published on addons.mozilla.org; never `listed`) using repo
    secrets `AMO_JWT_ISSUER`/`AMO_JWT_SECRET`, so no browser needs
    `xpinstall.signatures.required=false`. Version
    `1.<commit count of main>.<run number>[.<attempt>]` (tools/ext_release.py):
    AMO accepts each version once and only above earlier ones, and this rises
    with every run including re-runs (it supersedes the first, unsigned
    `1.0.369`). On main: release `canvas-bridge-v<version>` marked latest with
    the signed versioned .xpi, `canvas-bridge.xpi` and `updates.json`
    (update_link = versioned URL, update_hash sha256). The push run waits 15
    min for approval. The first real submissions (1.371.3, 1.372.4) were
    accepted and validated but not approved within 30 min (a new unlisted
    add-on can wait for a human), so a pending version is published as an
    unsigned pre-release `canvas-bridge-v<version>-unsigned` ("awaiting
    Mozilla's approval", run green) and canvas-bridge-collect.yml (every push
    to main, since GitHub runs no schedules in this fork by default, plus
    cron and manual; `tools/ext_release.py collect`, stdlib HS256 JWT like
    web-ext's)
    polls AMO's version detail and publishes the signed file when
    `file.status` is `public`, deleting the unsigned releases it supersedes
    (and the first-scheme 1.0.N ones) and re-marking the highest signed release
    latest. Signing failure: the same pre-release "signing failed", run red.
    Pre-releases are never latest; the unsigned fallback needs the pref false.
    `update_url` =
    `https://github.com/onlycs/vibe-herald/releases/latest/download/updates.json`
    directly, not a Herald mirror: Firefox's AddonUpdateChecker fetches it
    with a ServiceRequest (XHR, follows redirects) whose BadCertHandler allows
    redirects and, where `extensions.update.requireBuiltInCerts` is on, only
    requires built-in roots, which github.com and
    release-assets.githubusercontent.com have (Sectigo, Let's Encrypt); the
    .xpi download (XPIInstall) handles redirects the same way. Consequences:
    these stay the repo's only releases, and the gecko id never changes.
    Permission-widening updates prompt the owner (deliberate).
C4. **Login pings are Web Push, from a page, not the extension.** Firefox
    ships `extensions.serviceWorkerRegister.allowed=false` and
    `extensions.backgroundServiceWorker.enabled=false`, so an extension cannot
    have the service worker the Push API needs. The bridge serves `/push/`
    (page + `sw.js`); Angad opens it once per browser, pairs, allows
    notifications; the subscription is POSTed to `/v1/push/subscribe`.
    Pushes (pywebpush, VAPID key pair generated into secrets) carry only
    `{id, integration}`; the worker opens the login URL from its own
    Herald-served table, never from the push. 404/410 from a push service
    deletes that subscription; endpoints must be known push-service hosts.
C5. **The browser bridge** (`lib/herald/browserbridge.py`, `bin/herald-bridge`,
    port 8791, supervisor job `com.herald.bridge`) is the one port published
    through an ingress: `/v1/pair`, `/v1/cookies/<integration>`,
    `/v1/push/subscribe`, `/push/`, `/healthz`. No SSE and no polling (Angad's
    amendment). Pairing codes from `/pair` in chat or `herald bridge pair`
    (one use, 10 minutes, hash spooled); device tokens stored as SHA-256 in
    secrets; `herald bridge revoke`. Generic per integration
    (`bridge.integrations.<name>`: cookie domains, handler program in an
    extension's bin/, login URL, title); only canvas exists. Deliveries are
    rate limited (6 per device per 10 minutes) and audited without values.
C6. **Login requests** are spooled ($HERALD_HOME/run/bridge/requests), one
    open per integration (concurrent callers join it: one push, one chat
    message). `herald-canvas` on AuthRequired: request + push + chat message,
    wait up to 3 minutes, retry once; no subscription or no answer -> chat
    cookie-paste card (once per lapse). The keepalive job (10 minutes) does the
    same with backoff (30 min doubling to 12 h). Collectors only record the
    lapse (they hold the ledger's write transaction).
C7. **Chat secret intake** (`secretintake.request_chat`, `herald secret
    request --chat [--handler ...]`): the chat bridge consumes the answering
    message in `accept()` before journaling or logging it (logged as
    "[a secret for Herald; not recorded]"), then stores it in secrets.json or
    hands it on stdin to a handler, which must be a program in an enabled
    extension's bin/. Answer by code (`K4F2 <value>`), by quoting the card,
    or, for handler requests, as the next message; `cancel` withdraws. The
    message itself stays on the chat network; the reply asks Angad to delete it.

### Matrix E2EE (branch wip/matrix-e2ee)

M1. **Crypto stack: matrix-nio 0.26 `[e2e]`, which runs on vodozemac.**
    Options checked (Dec 2026): mautrix-python's `encryption` extra still
    needs python-olm (libolm, deprecated); vodozemac's own Python bindings
    are only primitives (Account, Session, GroupSession, Sas) with no
    device tracking, key sharing or store; matrix-rust-sdk has no maintained
    Python crypto bindings on PyPI. matrix-nio moved its `e2e` extra from
    python-olm to vodozemac in 0.26 (July 2026) and brings Olm/Megolm,
    to-device key sharing, key requests, encrypted attachments, a SQLite
    crypto store and legacy SAS. Pinned `>=0.26,<0.27` because the transport
    uses two of its internals (`_send`, the olm machine's outgoing queue).
M2. **What nio lacks, Herald adds** (lib/herald/chat/matrix_crypto.py and
    matrix.py): cross-signing (keys generated and signed with `cryptography`'s
    Ed25519, uploaded with password UIA, or reported as a MAS approval URL
    when the server wants a browser approval to replace existing keys); the
    bot's device signed by its self-signing key; owner trust (TOFU pin of the
    owner's master key, devices trusted only if their pinned identity signed
    them, others blacklisted and reported); verification requests and the
    in-room flow Element uses to verify another user (nio does only to-device
    start/accept/key/mac), with the MAC also covering the bot's master key so
    Element marks the bot *user* verified.
M3. **Never plaintext.** nio's `room_send` sends reactions unencrypted; the
    transport encrypts every event type itself, refuses a room whose
    encryption state is missing (a room once seen encrypted is remembered),
    turns encryption on in an unencrypted room before the first send, and
    drops plaintext (or undecryptable, or unverified-device) events received
    in encrypted rooms, telling the owner once.
M4. **Stable device.** `$HERALD_HOME/matrix/` (volume): `session.json`
    (user, device, token; 0600), `store/` (nio SQLite crypto store pickled
    with the generated secret `matrix.store_key`), `cross_signing.json`
    (0600), `trust.json`. Password login happens once; a revoked token
    re-logs in with the same device id; a token for a different device than
    the store is refused.
M5. **Owner identity change:** Matrix sends stop (`hold`), the owner is told
    on the other network, and `/matrix trust` or an emoji verification
    covering the new master key resumes.
M6. **Key backup: not done** (optional in the brief). The bot's Megolm
    sessions live only in the crypto store on the volume; losing the volume
    loses the bot's ability to read old messages, which a restored backup of
    the volume covers. The owner's own history is unaffected.
M7. Tests: tests/fakematrix.py (an in-memory homeserver) with two real nio
    clients exchanging Olm/Megolm traffic (messages, reactions, edits,
    encrypted files both ways), cross-signing with password UIA and the MAS
    approval case, TOFU trust and identity change, both emoji verification
    flows. tests/test_matrix_e2ee.py.

### Multi-account mail (branch wip/multi-mail)

MM1. **Accounts** (`pim.Account`, `pim.accounts()`): the default account is
     id `purelymail`, built from the settings that predate this
     (`mail.imap_host`..., secrets `purelymail.*`), so nothing changes for it.
     `mail.accounts` adds others: `{id, provider, address, username, ...}`;
     login in secrets `mail_accounts.<id>.username` (overrides config
     `username`, which falls back to `address`) and `.password`. `address` (where
     mail arrives, what is sent as) and `username` (the login) are separate:
     the UMD account is `angad@umd.edu` signed in as `angad@terpmail.umd.edu`.
     Providers fill servers: `gmail` = imap.gmail.com:993 / smtp.gmail.com:465.
     Bad entries are skipped and reported (`herald doctor`, `herald mail accounts`).
MM2. **Collector**: one `mail` collector reads every account with a login;
     cursor `{"accounts": {id: {username, folders}}}` (the old single-account
     cursor is read as `purelymail`'s). Facts carry `account` and
     `account_address`. Message and thread keys of the default account are
     unchanged; other accounts' are salted with the id, so a message in two
     accounts is two facts. Label facts of other accounts are `<id>:<folder>`.
     One account failing (bad password) is reported in the pass and marks the
     sync incomplete; the others still run. Search indexes facts, so it is per
     account with no change.
MM3. **Gmail over IMAP/SMTP, app password; no Google APIs, no OAuth.** OAuth
     (XOAUTH2) was dropped on Angad's word; the account model has room for an
     `auth` method if it is ever needed. With X-GM-EXT-1 the collector fetches
     X-GM-MSGID (the message key), X-GM-THRID (the thread) and X-GM-LABELS
     (into labels); All Mail/Important/Starred are never read; labels written
     by `herald mail label` are X-GM-LABELS; nothing is appended to Sent.
MM4. **Replies go from the thread's account**: `mail draft` and
     `act mail-send` look up the account of `--in-reply-to`; `--account`
     overrides. `red.prepare_mail` fixes account, From and a From note into the
     payload before the card is shown; `compose` refuses a From the account
     does not own. Sending stays red.
MM5. **Gmail and From.** Gmail rewrites From to the login unless it is a
     verified Send-mail-as alias. Herald never spoofs: after a send it reads
     the copy Gmail filed in Sent, records `verified`/`rewritten`
     (`$HERALD_HOME/run/mail-send-as.json`), reports a rewrite, and later cards
     use the From recipients will see (the login, with a note). Config
     `send_as_verified` overrides the detection.
MM6. **Calendar and contacts for the UMD account: out of scope** (mail only).

### Security: engine credentials out of the shell (wip/scrub-env)

S1. herald-mcp re-execs with `config.tool_env()` (allowlist; drops
    `OPENCODE_SERVER_PASSWORD`, MCP and Matrix tokens and anything named
    `*_PASSWORD/_TOKEN/_SECRET/_KEY/...`; keeps only its own listening tokens);
    tool subprocesses get the allowlist only.
S2. `secrets` guard rule always (not removable by settings) covers
    `/proc/*/environ`, `/etc/herald-secrets`, the overlay file, and
    `$HERALD_HOME/secrets.json`; recursive greps over a parent and commands
    naming the OpenCode password / MCP tokens are blocked; grep/glob tools skip
    secret paths.
S3. Same-uid limit documented; hard boundary = herald-mcp as a sidecar
    container without the password (`HERALD_MCP_SUPERVISE=0` in the main one).

### herald dev / herald homelab (wip/dev-homelab)

D1. Filing writes only an approval row (`dev.request`/`homelab.request`):
    no chat, no OpenCode, no credentials, so it works from herald-mcp's
    scrubbed shell and from sidecar mode. The bridge posts the card (every 15 s
    it looks for unposted ones), in the filing turn's topic or the home topic.
D2. Reaction-only cards: options `react-approve:<id>`/`react-deny:<id>`;
    only the owner's exact 👍/👎 answers (other emoji, codes, quotes and typed
    yes are refused with a note). 24 h TTL on card and request. Consumed
    atomically (card, then `red.execute`'s approved->done), recorded in
    approvals and actions. `red.request` refuses these kinds.
D3. Execution in the bridge via `think.delegate` (think.py stays the only
    prompter): one long-lived session per target stored in chat_state
    (`devwork.<target>.session`), delivery `queue`, server permissions, opus.
    Not this coordinator session: queued requests would land in a person's
    working session. dev at /data/work; homelab at /data/ops/homelab, cloned
    on first use via OpenCode's `/api/shell`; first prompt of a session gets a
    preface (fork-plan for dev, AGENTS.md/README.md for homelab).
D4. Report: final message trimmed to ~1500 chars (links removed when long) +
    commit hashes, as a reply to the card; failures (error, usage limit, 8 h
    still running) reported the same way. A run in flight survives a bridge
    restart (`devwork.pending` in chat_state; `think.delegate_collect`).

D5. **`herald agent`** (wip/agent-control). Approved prompts become rows of
    `agent_runs` (id = approval id): state queued, running, done, failed,
    interrupted or cancelled. The bridge runs one row per target at a time,
    oldest approval first (`devwork.pump`); a row left running by a restart is
    collected (`delegate_collect`), never sent twice. Everything `herald agent`
    does is a read or a conditional UPDATE of that table, so it works from
    herald-mcp's shell without the OpenCode password; the bridge does the
    OpenCode side. `status` (state, running id, elapsed, last activity from
    the session's `time.updated`, queue), `report` (whole reply, error,
    transcript tail rendered from the session's messages, refreshed every
    15 s while running), `cancel` (queued only; amber action), `interrupt`
    (no tap: the bridge calls `/interrupt` within 3 s, posts a notice under
    the card, logs an amber `agent.interrupt`; later queued rows still run),
    `followup` (new kind `agent.followup`, reaction-only like dev.request,
    card shows the exact text; goes into the session of the run it follows,
    and does not move the target's current session). When a run finishes the
    bridge posts the trimmed report under its card and wakes a turn in the
    originating topic with a bridge-authored message (`devwork.wake_text`;
    `devwork.wake: false` turns it off; never in a private conversation).
    Requests are now serialized per target where before each approval sent
    its prompt at once with OpenCode's server-side queue.

D6. **Read-only asks and approval tokens** (wip/agent-ask).
    *Asks:* `herald agent ask` queues a row in `agent_asks`; the bridge forks
    the write session (`POST /api/session/{id}/fork`, full history), then,
    before any prompt, replaces the fork's permission ruleset
    (`PATCH /api/session/{id}`) and its shell environment
    (`PUT /api/session/{id}/environment`), prompts it once behind the
    `READ-ONLY question` banner, stores the answer and deletes the fork. The
    parent is never prompted. Ruleset (`devwork.ask_permissions`): deny `*`;
    allow read/glob/grep (paths outside the location go through
    `external_directory`, denied); shell allowlist `git log/show/diff/grep`,
    `rg`, `cat`, `ls` (+ `kubectl get/describe/logs` for homelab); then deny
    `*>*`, absolute paths (`* /*`, `*=/*`), `..`, `~`, `$`, backticks,
    `--output`, `--pre`, pager and external-diff/textconv options; deny edit,
    subagent (a subagent has its own permissions), Code Mode. Checked against
    the live server (2026-12-09) with a model told to try: writes, compound
    commands, commit/push, `--output`, `rg --pre`, outside reads all refused;
    two holes found and closed on the way: `cat a > b` passed `cat *` (a
    redirection is not a subcommand) and `cat /proc/1/environ` passed (shell
    paths are not reliably checked against external_directory; that file is
    the server's environment with its password). Environment: no OpenCode
    password, HOME outside /data (no keys), `GIT_SSH_COMMAND=false`,
    `GIT_CONFIG_GLOBAL=/dev/null`; homelab: the in-cluster account, or
    `devwork.homelab.ask_kubeconfig`. Only sessions whose OpenCode metadata
    says Herald made them for that target (`herald.delegate = "<target>:…"`,
    the target's location) can be asked or prompted (`write_session_ok`).
    *Not done, and what it would take:* a read-only mount of the checkout (the
    fork runs in the same OpenCode server process, as root, on the same disk;
    a separate OpenCode server for asks with the repository mounted readOnly,
    i.e. a homelab change); a dedicated read-only service account for homelab
    asks (today they use the OpenCode pod's account, which can also patch the
    herald Deployment; the allowlist is what keeps asks to get/describe/logs;
    a `view`-only SA plus a kubeconfig at `devwork.homelab.ask_kubeconfig`
    closes it).
    *Tokens* (lib/herald/agenttoken.py): HMAC-SHA256 over approval id, target,
    kind, session, new-session flag, sha256(exact text) and expiry; minted in
    the bridge when the owner's 👍 is recorded (after checking a `card_mac`
    taken when the card was posted, so an edit between card and 👍 re-posts
    the card); checked and consumed in `devwork.run` before anything is sent.
    Untokened, altered, re-pointed, replayed, expired and pre-restart prompts
    are refused (`refused` state, reported under the card). The key is 32
    random bytes in the bridge process's memory, in the `herald` container;
    chat-turn sessions run their tools in the `mcp` sidecar, a different
    container with its own PID namespace (no `shareProcessNamespace`), which
    can write the database but cannot read that memory. Same uid, so this is
    "another container", not "another uid or pod". A restart makes a new key
    (queued prompts are refused and must be refiled; pending cards re-post).
    *What it does not cover, plainly:* the OpenCode password is the master
    key and bypasses the token: the bridge's container has it in its
    environment, so code that runs there (a personal extension or hook on the
    shared volume, which the sidecar can write) could prompt any session; so
    can anything in the OpenCode pod. And the bridge trusts Signal events from
    signal-cli on 127.0.0.1:8080, which the sidecar shares: while signal-cli is
    down the sidecar could bind that port and feed a forged 👍. *What it
    would take:* a small proxy in its own pod (own service account and
    Secret) that alone holds the OpenCode password, verifies these tokens for
    write-session prompts (dev/homelab locations) and passes Herald's other
    traffic; the bridge holds only the token key (a Secret mounted in the
    herald container and the proxy, not the sidecar); no executable code from
    the shared volume in the herald container (personal extensions in the
    sidecar or disabled); signal-cli on a unix socket or with an auth token.

### Disappearing messages are /private (Signal)

DM1. signal.py puts a data message's `expiresInSeconds` on the Event
     (`expires_in`; None where the network says nothing, as on Matrix) and
     turns `isExpirationUpdate` into an Event of kind `timer` (it was dropped).
DM2. In the DM, `timer_transition` (bin/herald-chat) decides at ingress, in
     `_journal_receive`, before anything records the event: a timer turned on
     (a timer event, or any message carrying one) starts a private session
     with `via: timer`; the timer back at 0 (or a message without one) ends it;
     a /private the owner asked for (`via: manual`, also when sent while the
     timer is on) is never ended by the timer. A timed event is never written
     to chat_log (no row at all, not even the private metadata row), never
     journaled as a turn, and while the timer is on the DM leaves no chat_log
     rows in either direction. Every timed message carries its timer, so after
     a restart (all private state was in memory) the first one starts a private
     session again; a timed message is never handled outside one (no sandbox
     here: it is refused with a notice). Groups are left alone.
DM3. Replies use the same timer without Herald setting it: signal-cli stores
     an incoming message's timer on the contact and puts the contact's timer on
     every message it sends there (SendHelper, 0.14.10).

### The drive's DAV door (pimwrite.drive_*, red drive.edit/drive.delete)

DR1. Every DAV write to the Seafile drive is in `lib/herald/pimwrite.py`, for
     the drive extension (`$HERALD_HOME/extensions/drive`, which calls
     `pimwrite.drive_put/mkdir/mv/cp/rm`). Classified in code after a
     PROPFIND on the target: create (mkdir; put/cp/mv to an empty path) is
     amber, logged, no card, and still sent with If-None-Match: * or
     Overwrite: F so nothing that appears meanwhile is replaced; edit (put,
     cp or mv onto something, or overwrite=True) and delete (rm) are red,
     `drive.edit` / `drive.delete` in red.py. Reads (ls, tree, find, stat,
     cat, get) are the extension's own.
DR2. A red drive call is `red.run` inside pimwrite: the card is rendered from
     the payload (operation, paths from the URLs, size of the new file, what
     is there now) and the write runs only inside `red.execute`. After the
     tap it checks the drive still matches the card (local file sha256,
     source and target etag or size) and sends If-Match where DAV allows, so
     a change in between is a Conflict, never a silent replace.
DR3. No password is stored. `auth` arrives per call from the vault-tapped
     environment variable (`bitwarden.use`), lives in a context variable for
     the length of that one call, and is in no payload, approval, actions
     row, URL, log or setting. A URL with credentials is refused. An approval
     executed by a process without the password fails closed.
DR4. `safety.rule_drive` (applied by tools/guard.py and herald-mcp): a
     session's own curl/wget/httpie, WebDAV client, rclone (including a
     remote whose rclone.conf URL is /seafdav) or interpreter code naming
     /seafdav is refused and pointed at `herald drive`. Not in RULES: no
     setting or `herald safety allow` tap lifts it. A tripwire: a URL built
     at runtime passes it, which is why DR3 keeps the password out of reach.

### Reply quoting, both ways

Q1. Inbound (upstream 73c058f, for Telegram, ported to Signal and Matrix):
    `sent_at_line` now gives the message's own id and, when it quotes or
    replies to another, that message as a quoted block with who wrote it (the
    user or Herald) and when, marked as data. Its text comes from the
    network's copy (Signal's dataMessage.quote, kept in event.extra["quote"];
    a Matrix reply fallback, which used to be stripped and lost) or else from
    chat_log by message id, which covers Herald's own replies and messages from
    earlier sessions within chat.log_days. A Signal message id is its send time,
    so "when" survives even without a log row; a quote whose text is gone says
    so. Private topics' log rows have no text, so there only the network's copy
    is used.
Q2. Outbound: a turn that starts its answer with `[[reply-to: <id>]]` (the
    preambles say how) is sent as a reply quoting that message of this
    conversation: Signal's quoteTimestamp/quoteAuthor/quoteMessage, Matrix's
    m.in_reply_to. The id must be in chat_log for this conversation (the text
    is what Signal shows); otherwise the marker is dropped and the answer goes
    out as usual. `Transport.send(..., quote=)`, carried through the outbox.
    Default replies are unchanged (Signal still sends them without a quote).

### Chat status as reactions, parallel turns (wip/reactions)

R1. `chat.progress` = `reactions` (default here) | `message`. In reactions
    mode the Working tracker posts nothing (no progress, narration, thinking
    or "folding this in" messages) and keeps only the typing indicator; the
    state is Herald's reaction on the owner's message (a `Request` in
    bin/herald-chat): read receipt, then ⏳ when it cannot start now (no model
    slot, or waiting for the topic's lock), 💭 when it starts, removed after
    the reply (sent as a reply to it) or the error. Removal goes through
    `Transport.unreact`: Signal `sendReaction remove=true` (one reaction per
    sender, so 💭 simply replaces ⏳, `replaces_reactions = True`); Matrix
    redacts the reaction's own `m.reaction` event (its id is kept from
    `react()`), and redacts ⏳ after adding 💭. Reactions are cosmetic: a failure
    is logged and never affects the turn.
R2. Parallel turns: when a topic's main turn is running and a new message
    neither quotes it nor is a command, it becomes a side turn (`chat.parallel`,
    default true, OpenCode only, not private mode): `think.fork_session` forks
    the topic's session (`POST /api/session/{id}/fork`, `before` = the newest
    user message when the session is busy, so the fork does not contain the
    request still being worked on), the turn runs on a copy of the topic state
    with cancel key `<topic>#side-N`, and its prompt says it is a copy
    answering one message. It never moves the topic's session, model,
    counters, handoff or routing.
R3. Steering: a message quoting a running turn's request, a message already
    folded into it, or anything it posted, is steered into that turn
    (`think.steer(<its cancel key>)`); its reaction becomes 💭 and clears when
    that turn answers. With `chat.parallel` off, every message steers the main
    turn, as before.
R4. Capacity: `chat.max_parallel_turns` (default 3, was 2) bounds model turns
    across all topics. A side turn forks first, then waits for a slot with ⏳.
    ‼️ from the owner on their own ⏳ message: steer it (marked urgent) into
    the running turn it quotes, else the newest running turn in that topic; if
    none runs there (or steering fails) it starts at once over capacity (it
    holds no slot, so none leaks). A slot acquired after ‼️ already folded the
    message in is given back.
R5. Continuity. Fold-back: a side turn that succeeds adds {request, reply,
    session} to the topic's `side_notes` (last 5), only if the topic still has
    the session it was forked from; the next main turn's prompt lists them
    ("answered by parallel copies; already sent"), then they are dropped.
    `/new` and `/clear` drop pending notes, and a side turn finishing after
    them adds none. Handoff (`handoff.begin`) and routing run only for main
    turns, so a `/new` summary covers the main thread plus the notes it
    absorbed. A reply quoting a side answer resumes the fork (chat_messages
    maps its message ids to the fork's session, as for any reply).
R6. Recovery. Side turns are journaled like any turn (`turns.begin`), with
    `side: true` and `parent` in the snapshot. After a restart a running side
    turn resumes on its fork (`_side` with that session), never overwriting the
    topic's session. Replies go through the outbox with `reply_to` (send() now
    passes it on durable paths too); after a successful send the outbox
    delivers the next waiting reply in the same conversation at once, since
    two turns may finish together (it used to wait for the 5 s retry sweep).
    `/stop` cancels the main turn and every side turn in the topic.

### Bitwarden (branch wip/bitwarden)

B1. **bw CLI, read only, locked between uses.** `bitwarden_vault._run` is the
    only caller of `bw` and allows `status`, `config server`, `login --apikey`,
    `logout`, `unlock`, `lock`, `sync`, `list items|folders`, `get item`.
    Login is the personal API key (`BW_CLIENTID`/`BW_CLIENTSECRET` env), unlock
    is `--passwordenv BW_PASSWORD --raw`; the session key lives in the
    process's memory and in `BW_SESSION` of bw children, never argv or disk;
    `bw lock` in `finally`. bw's data under `$HERALD_HOME/bitwarden/cli`, one
    bw at a time (flock). bw's errors map to fixed messages. `bw-oss` build
    (Vaultwarden needs no licensed features). TOTP is computed by Herald from
    the item (no `bw get totp`, which wants premium on Bitwarden's servers).
B2. **Index** (`$HERALD_HOME/bitwarden/index.json`, 0600): id, name, type,
    folder, URIs with match type, username, and booleans for password, TOTP,
    notes, plus passkey rpIds and custom field names. No values. Rebuilt by
    `herald bitwarden sync` and a manifest job every 6 hours (quiet before
    setup). Usernames are deliberately free (the request).
B3. **Login = one approval, a short grant.** Card built from the index (item,
    account, site, 2FA the vault can do) plus the caller's reason. The
    performer drives a loop over the daemon (fill what the page asks, press its
    own sign-in/next button, up to 8 rounds). `herald bitwarden fill <tab>
    --approval N` reruns it within `bitwarden.grant_minutes` (15) of the tap,
    checked against the approvals row (kind, state done, same tab, age) and its
    actions row; each continuation is an actions row of its own. A fill goes
    only into frames whose host matches the item's URIs by Bitwarden's rules
    (base domain default; host/startsWith/exact as `=host`; regex for the
    matched host only), https or loopback only; the first fill also requires
    the card's site. Forms with only new-password fields are never filled.
    States reported: done, stuck, refused, code_not_in_vault, device_timeout,
    captcha, new_password, left.
B4. **Where values go and do not.** Core `lib/herald/browse_login.py` (names no
    password manager) does the page side inside the browse daemon, the only
    Playwright client. Fields filled are marked `data-herald-secret` and a
    one-time code is masked; while one still holds a value, `eval`, `html`,
    `network --body` are refused on that tab; every daemon reply is scrubbed of
    filled values (raw, URL, JSON, HTML forms) for 30 minutes; fill errors are
    generic (Playwright's text can quote what it typed). Approval payloads,
    actions rows and summaries hold ids, names and hosts only.
B5. **Passkeys: CDP virtual authenticator.** `WebAuthn.addVirtualAuthenticator`
    (ctap2, internal, resident keys, UV) on a DevTools session the daemon holds
    for the tab until the grant runs out (Chromium removes it on detach;
    measured). Bitwarden stores P-256 PKCS#8 base64url keys and UUID (or
    `b64.`) credential ids. Chromium increments the counter on every
    assertion; Bitwarden never increments a passkey whose counter is 0, so
    such a passkey is installed at 0xFFFFFFFF and the site sees 0 (measured
    and tested). A non-zero counter rises from max(vault, `counters.json`);
    it cannot be written back (no vault writes). BE/BS flags set, as
    Bitwarden's. Rejected: overriding `navigator.credentials` in the page
    (what Bitwarden's extension does): the request named the virtual
    authenticator, and it keeps the key out of page JavaScript.
B6. **Second steps without the vault**: a push/number-match prompt is detected
    from the page text and sent to Angad in chat (with the number), and the
    loop waits 3 minutes. Hybrid (QR) passkeys on his phone cannot work from a
    server browser (Bluetooth proximity). `herald bitwarden coverage` groups
    login items into passkey / TOTP / device and lists their sites.
B7. **Sessions**: after a done login the cookies for the item's URL and the
    tab's URL are saved by the daemon to `$HERALD_HOME/browser/sessions/
    <site>--<item id prefix>.json` (0600; values never cross the socket);
    `herald bitwarden open` restores missing ones (session cookies die with a
    browser restart) before opening the site. One profile browser, so sessions
    are per site and item, not separate browsers per site.
B8. **Guard.** New settings `safety.secret_programs` (["bw"]) and
    `safety.secret_endpoints` (the DevTools port on loopback), plus secret
    paths `$HERALD_HOME/bitwarden/cli` and `$HERALD_HOME/browser/sessions`. A
    tripwire, as every guard rule: a same-uid shell that builds the port or
    path at runtime is not stopped (S3).
B9. **Browser in the image.** Playwright and its Chromium are in the image
    since 631ffa6 (C2 only kept a browser out of the Canvas plan). Headless;
    the live screen for `herald browse login` is still not set up in the
    container. `HERALD_BROWSER_EXECUTABLE` can point `herald browse` at
    another Chromium (used to test on the Alpine dev pod); the image does not
    set it.

### Safeguard flags (wip/safeguard-revert)

SG1. Detection (`think.safeguard`): an OpenCode execution failure whose error
     (the execution.failed event, or an assistant/idle message's error)
     contains "safeguards flagged"; nothing broader. Records the `Details:
     [..]` category, the `req_..` request id and the model name the provider
     used. `Result.safeguard` carries them plus the user message that began
     the turn. Never counted as a rate limit, never retried; `anchors._ping`
     does not fall back to another model on it. runs.error starts
     `safeguard [<category>] <request id>`. `herald think` and cycles just
     fail with that reason (a one-shot session has nothing to revert).
SG2. Chat (`_safeguard_turn`): `think.revert_turn` stages a revert to the
     turn's first user message (files false) and commits, so the topic's
     session is as before that message; steering delivered into the turn goes
     with it, earlier turns are untouched. The reply quotes the user's
     message: the model's safeguards flagged it (category), Herald removed it,
     rephrase / `/models` / `/new`. The journal row is status `failed` with the
     reason (recovery ignores `failed`, so it is never resent); the reaction
     is cleared. No resend, rephrase, split, summary or model/engine switch.
     A flagged first turn of a fresh session leaves `session_id` None (the
     reverted session lost its orientation with the message). A failed revert
     is said plainly, with /new suggested.
SG3. Two flags in a row in one topic (`safeguard_streak`, reset by any other
     outcome): the reply says the earlier conversation is probably the
     trigger and suggests /new.
SG4. `/new` carry-over: handoff read transcript files only, and OpenCode keeps
     none, so for OpenCode topics nothing was carried at all. It now reads the
     session's turns from the server (`transcripts.opencode_turns`), which no
     longer holds a reverted turn, and also skips the user messages listed in
     `safeguard_reverted` (and their replies) in case a revert failed. A
     safeguard error on the last run does not add "ended in an error".

### Office VM egress alerts (wip/egress-alerts)

E1. `bin/herald-egress` (supervised job `com.herald.egress`, on unless
    `egress_alerts.enabled` is false) listens on TCP 8796 for Squid's native
    access log from drive/msoffice-egress. 8793 was asked for but is
    `bin/herald-browser`'s (and 8794 browser review, 8795 `herald debug`), so
    8796. No auth on the socket: a NetworkPolicy admits only the proxy pod;
    lines that do not parse are dropped, lines > 4 KB, > 8 connections and
    > 200 lines/s (token bucket) too.
E2. Only `TCP_DENIED*` actions. Host from the URL (CONNECT host:port, else the
    URL's host), validated as a hostname or IP. Per host per day: a 60 s
    window from the first refusal, then one message with the count; later
    refusals that day only count. `daily_cap` (10) messages a day, then one
    summary 10 min after the first host over the cap, then silence until
    the next day (configured timezone).
E3. Ledger: fact `egress`/`egress_denied`, external id `<date>:<host>`, with
    count, methods, ports, codes, up to 5 sample URLs, alerted/over_cap; plus
    `egress`/`egress_state` per day (alerts sent, overflow, summary_sent), so a
    restart neither re-alerts nor forgets the cap. Written at most every 10 s
    and whenever an alert goes out. Denied lines appended to
    `raw/egress/denied-<date>.log`, 7 days kept. `herald egress [--days N]`
    lists them (allowed in private sessions; read-only), and the constitution
    points sessions at it.

## Needs from Angad

- Office VM egress alerts: on the `herald` Service add port `egress-log` TCP
  8796; a NetworkPolicy admitting only msoffice-egress to it; Squid
  `access_log tcp://herald.assistant.svc.cluster.local:8796 squid <acl>`.

- Bitwarden: `herald config set bitwarden.server_url https://<vaultwarden>`,
  then `herald secret request bitwarden.client_id`, `bitwarden.client_secret`
  (web vault: Account settings > Security > Keys > View API key) and
  `bitwarden.master_password`; the pod needs HTTPS egress to Vaultwarden and
  ~1Gi more memory headroom for Chromium (deploy/README.md). Then
  `herald bitwarden sync` and `herald bitwarden coverage`.

- Chat config (wip/reactions): nothing required. If the homelab ConfigMap sets
  `chat.max_parallel_turns`, raise it to 3 or remove it. `chat.progress:
  "message"` or `chat.parallel: false` restore the old behaviour.

- UMD Gmail (done on the deployment): config `mail.accounts` with
  `{"id": "umd", "provider": "gmail", "address": "angad@umd.edu",
  "username": "angad@terpmail.umd.edu"}` and secret
  `mail_accounts.umd.password` (a Google app password). Optional: make
  angad@umd.edu a verified "Send mail as" alias in that Gmail, or replies go
  out from angad@terpmail.umd.edu (the card says which).

- `OPENCODE_SERVER_PASSWORD` in the Herald pod's environment (Secret), and a
  ClusterIP Service `herald` exposing port 8790 that the OpenCode pod can reach
  (NetworkPolicy recommended). Image pull secret if the ghcr package is private.
- The k8s manifests themselves (another repo): see deploy/README.md.
- Signal: register `theangadbot.01` with signal-cli into `$HERALD_HOME/signal-cli`
  at deploy; set `signal.account` (the number or ACI it is registered under; or
  env `HERALD_SIGNAL_ACCOUNT`) and `signal.owner` (Angad's ACI or number).
- Matrix (fallback, E2EE): `matrix.homeserver`
  (`https://matrix-client.matrix.org`), `matrix.user_id` (the bot),
  `matrix.owner` (`@angadtendulkar4:matrix.org`), secret `matrix.password`
  (or `matrix.access_token` + `matrix.device_id`). If the bot account already
  has cross-signing keys, approve the reset link Herald sends, then
  `/matrix crosssign`. Optionally verify Herald from Element (emoji over
  Signal, `/matrix yes`).

- Purelymail app password (Account > Security > App passwords), then
  `herald setup --step mail` (or secrets `purelymail.username`,
  `purelymail.password`). Optionally `calendars.roles` for each calendar and
  `mail.folders` to add folders beyond INBOX and Sent (e.g. the umd campus
  folder). Create "UMD Campus Events" with
  `herald calendar create 'UMD Campus Events' --said '...'`.
- Canvas, no token: an **ingress hostname** for the browser bridge (port
  8791, TLS) and `HERALD_BRIDGE_URL` set to it; then **install and pair the
  canvas-bridge extension** in Zen/LibreWolf (`/pair` in chat, enter the URL
  and code in its options) and **open `<bridge>/push/`** once to allow login
  notifications (LibreWolf: `dom.push.enabled` and
  `dom.push.connection.enabled` true first). Without the extension, paste the
  `canvas_session` cookie when Herald asks in chat.
- Install `canvas-bridge.xpi` from the latest GitHub release in Zen or
  LibreWolf (signed, unlisted; no about:config change).
- WMATA API key (developer.wmata.com, Default Tier) -> secret
  `transit.wmata_api_key`.
- `umd.contact_email` (UMD address for the scrapers' User-Agent) and
  `umd.review_criteria` (what campus events to keep), plus a CalDAV calendar
  named "UMD Campus Events"; optionally a mail folder for campus mail named in
  `umd.event_mail_folders`.

## PIM: progress (branch wip/pim)

- Done: everything in section 3 except a live test; main merged into
  wip/pim and the umd `TODO(pim-merge)` markers resolved; docs updated.
  `python -m pytest`: 1328 passed; `tools/check.py`: architecture holds (the
  "nothing personal" check fails only when HOME=/data, environment-only).
- Next: a live run against the real account once credentials exist.
