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

### 1. OpenCode engine (branch: main)
- [ ] `opencode` engine in `lib/herald/think.py` over the OpenCode v2 HTTP API
      (`lib/herald/opencode.py` holds the HTTP client; think.py stays the only
      module that starts a model turn)
- [ ] default engine; config `engines.opencode.*`, env `HERALD_OPENCODE_URL`,
      `OPENCODE_SERVER_PASSWORD`, model default `claude-agent/opus`, effort -> variant
- [ ] new session per conversation, resume by session ID
- [ ] streaming progress (SSE `/api/event`) into `Progress`
- [ ] steering (`delivery: "steer"`), interrupt for `/stop`
- [ ] `/models` from `GET /api/model`
- [ ] `runs` / `run_phases` bookkeeping
- [ ] structured JSON output for cycles (prompt + parse + one repair turn)
- [ ] Herald MCP server (`bin/herald-mcp`) exposing Herald's filesystem and
      shell to OpenCode sessions, with `tools/guard.py` rules applied in-process
- [ ] prose Stop hook ported as a Herald-side post-turn check
- [ ] private sessions via a read-only MCP identity
- [ ] docs/architecture.md: drop "processes, never HTTP APIs", explain why
- [ ] tests (mock OpenCode server)

### 2. Chat surfaces: Signal (primary), Matrix (fallback), Telegram removed (branch: wip/chat)
- [ ] transport-agnostic chat layer (`lib/herald/chat/`)
- [ ] Signal transport over signal-cli JSON-RPC (HTTP daemon in the container)
- [ ] Matrix transport over the client-server API
- [ ] bridge ported (`bin/herald-chat`), commands, threads, attachments,
      splitting, progress, owner-only auth, approvals/questions, outbox and
      turn recovery
- [ ] Telegram code, setup step and tests removed; `herald-rootd` dropped
- [ ] tests (mock signal-cli and homeserver)

### 3. Purelymail over IMAP/SMTP/CalDAV/CardDAV, Google removed (branch: wip/pim)
- [ ] IMAP reader with UIDVALIDITY/UID cursors
- [ ] SMTP send (red, approval every time)
- [ ] CalDAV events + VTODO tasks with sync-token/ctag cursors
- [ ] CardDAV contacts
- [ ] single write door replacing `gwrite.py`, `actions` audit, no iTIP
- [ ] `herald amber` works on the new door
- [ ] google-workspace skill and Google setup removed; new skill + setup step
- [ ] tests (mock IMAP/SMTP/DAV)

### 4. Bundled extensions canvas, umd, transit (branch: wip/ext)
- [ ] vendored under `extensions/` with upstream attribution
- [ ] no Google, no Telegram, no systemd; supervisor jobs
- [ ] Canvas headless login (API token)
- [ ] enabled by default for this install; keys documented

### 5. Container image and CI (branch: main)
- [ ] `docker/Dockerfile`: checkout + venv baked in, signal-cli, one volume
- [ ] entrypoint runs `bin/herald-supervisor`
- [ ] `.github/workflows/image.yml` -> `ghcr.io/onlycs/vibe-herald:{main,sha}`
- [ ] `deploy/README.md`: env vars, secrets, ports, volume paths

### 6. Tests and checks
- [ ] `python -m pytest` green
- [ ] `tools/check.py` green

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

## Needs from Angad

- (filled in as work proceeds)

## PIM: progress (branch wip/pim)

- Done: `pim.py` (IMAP/SMTP), `dav.py` (read-only CalDAV/CardDAV), `ical.py`,
  `pimwrite.py` (the door), collectors `mail`, `calendars`, `tasks`,
  `contacts`; red `mail.send` over SMTP + Sent APPEND; policy/guard/check
  police IMAP/SMTP/DAV; setup step `mail`; `herald mail|task|contact`; Google
  code, skill, setup and tests removed. Suite and check green.
- Next: tests with fake IMAP/SMTP/DAV; merge main + umd `TODO(pim-merge)`;
  docs (architecture, README, skill `mail-calendar`); decisions below.
