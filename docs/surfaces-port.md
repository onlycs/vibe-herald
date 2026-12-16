# Porting upstream's surface layer (plan, not built)

Status: plan only, written 16 Dec 2026 against upstream `benmross/herald`
`05bdc1c` .. `59ca0b1` (11-12 Dec 2026; upstream/main was `1efb72f` when this
was written). Nothing here is implemented yet. Read `docs/fork-plan.md`
("Chat", R1-R6, "Reply quoting", "Disappearing messages") first: most of what
follows is about how those fork decisions meet upstream's design.

**Goal.** If Signal goes away (ban, protocol break, signal-cli abandoned), the
fix is a new adapter and a config change. The conversation core and the
features built on it (sessions, the turn journal, the outbox, cards and
approvals, private mode, reactions, parallel turns, devwork, notify) should
need no change.

## Summary and recommendation

Upstream did, for Telegram, roughly what `wip/chat` did for us on 4 Dec: it
took the conversation core out of the platform code. Upstream's version puts
it in `lib/herald/conversation/` behind a `Surface` interface with a registry
and a surface-neutral outbox. Ours sits behind `lib/herald/chat/base.py:Transport`
with a registry (`lib/herald/chat/__init__.py`) and `chat_outbox`, but the core
itself is still the 3,400-line script `bin/herald-chat`.

So we are not starting from zero. `bin/herald-chat` names Signal or Matrix in
about 27 places, nearly all of them help text, `/matrix` housekeeping and one
Signal-specific timestamp rule. The goal is mostly met already. What a port
adds:

1. **The same interface as upstream** (`Address`, `Inbound`, `Outbound`,
   `MessageRef`, `Capabilities`, `Surface`, `surfaces.deliver`, `outbox`).
   Upstream's later work then ports by file instead of by hand: the app
   surface, the turn event stream, and a Signal surface if the upstream author
   writes one. Any surface built for upstream's layer becomes a candidate
   replacement for Signal.
2. **An importable core**, `lib/herald/conversation/`. It can be tested
   directly instead of through `load_bridge`, and `check.py` can hold it to
   "no platform code".
3. **A test that proves the swap**: the core run end to end on a surface with
   no platform at all (upstream `e676c36`).

**Recommendation: adopt upstream's interface, not upstream's core.**

- **Take as-is** (or with small, marked fork additions): `surfaces/model.py`,
  `surfaces/base.py`, `surfaces/__init__.py` and `outbox.py`.
- **Reshape our own `bin/herald-chat`** into `lib/herald/conversation/`, using
  the same file split as upstream.
- **Why not take upstream's `conversation/core.py`:** it is the same lineage as
  our bridge, but ours has diverged further. On top of the shared ancestor we
  added the OpenCode engine and its parallel side turns, status reactions,
  cards with approval tokens, private mode decided at ingress, reply quoting
  both ways, safeguard reverts, devwork wake-ups, the limit card's engine moves
  and handoff carry-over. Re-applying all of that onto upstream's core is the
  larger and riskier change, and it would give us no new behaviour.

## What upstream built (05bdc1c .. 59ca0b1)

| Commits | What |
|---|---|
| 05bdc1c, b13172a | `docs/surfaces.md`: design, then as built |
| 71f5409 | `surfaces/model.py` (Address, MessageRef, Inbound, Outbound, Button, Progress, Capabilities, TurnEvent, SurfaceError), `surfaces/base.py` (Surface), `surfaces/__init__.py` (registry, `for_key`, `deliver` with primary then fallback), `outbox.py` (table `outbox`: surface, op, payload) |
| 8358b25, 16f033d, 4928459 | `bin/herald-telegram` (−4,100 lines) becomes `conversation/{core,working,pickers,limits,commands,prompts,control,daemon}.py`; notify, questions, approvals, study, red and cycles go through the registry |
| 4a7bf00, 57446ac | the turn event stream (`surfaces.model.EVENTS`), for timeline surfaces |
| a941e8a .. 761c45d, e676c36, 889685a | tests moved onto a surface test harness; a platformless surface end to end |
| 82c82f8, 27531be, 15ddb82 .. c967592, f35f6a7, c4372f3, af94ea3, 59ca0b1 | the Herald app surface (HTTPS+SSE, pairing, APNs, `native.db`, importer from Telegram), switching guide |
| 73d6ce6, 3eadd80, 53a2548 | the Telegram lifeline (while Telegram is off, its bot points at the app) and the upgrade path for a Telegram install |
| migration 0015 | `telegram_outbox` rows copied into `outbox` as `bot` jobs; `telegram_log` gains `surface` |
| 994e597 | LaTeX guidance when the surface renders it |
| 30a49b8, 51eafba | context for sessions started elsewhere: added and reverted, so nothing to port |

Commits after `59ca0b1` (`232f0ba` .. `1efb72f`) are mostly app work. They are
out of scope here and become portable once step 1 is in.

## How it maps onto ours

| Upstream | Ours today | After the port |
|---|---|---|
| `Address(surface, chat, thread)`, `.key` = `"{chat}:{thread or 'main'}"` | `key_for(transport, conversation)` = `"signal:dm"`, `"signal:<group id>"`, `"matrix:!room:server"` | `Address("signal", "signal", "dm")` etc. Keys stay **byte-identical**, as upstream kept Telegram's (see Keys below) |
| `Inbound` | `chat.base.Event` (+ `extra["quote"]`, `expires_in`, `timed`) | `Inbound`; the fork fields go into marked additions (see Conflicts) |
| `Outbound` (`markdown`, `kind`, `buttons`, `reply_to`, `silent`, `plain`, `extra`) | `Transport.send(conversation, text, markdown=, reply_to=, quote=)` | `Outbound`; `quote` goes in `Outbound.extra["quote"]`, which is upstream's own escape for surface-only hints |
| `Surface` | `Transport` (`send/edit/delete/send_file/react/unreact/typing/list_threads/create_thread/eligible/maintain/fetch/receive/home`) | `surfaces/signal.py` and `surfaces/matrix.py` wrap the existing transports. `chat/signal.py`, `chat/matrix.py` and `matrix_crypto.py` stay as their platform clients, as `tgapi.py` does for upstream |
| registry `surfaces.get/for_key/deliver`, `surfaces.enabled/primary/fallback` | `chat.get/transport_for/deliver/home_topic`, `chat.enabled/primary` | upstream's registry; `chat.*` config keys read as aliases for `surfaces.*` for one release |
| `outbox` (`surface`, `op` send/edit/progress/bot, `topic`, `payload`, `dedupe_key`) | `chat_outbox` (`transport`, `conversation`, `method`, `params`), in-order per conversation, next-in-line delivery (R6) | upstream's table and module. It already keeps sends to one topic in order; we add next-in-line delivery, which upstream lacks: it waits for the retry sweep |
| `telegram_log` + `surface` column | `chat_log` (already has `transport`) | unchanged; `transport` *is* the surface |
| `conversation/core.py` | `bin/herald-chat` sections "small helpers", "state", "sessions", "the turn", "dispatch" | `conversation/core.py` |
| `conversation/working.py` | `class Working`, `class Request` (reactions) | `conversation/working.py` |
| `conversation/pickers.py`, `limits.py` | "settings commands", "usage limits", cards | `conversation/pickers.py`, `limits.py`; cards logic in `surfaces/cards.py` (below) |
| `conversation/commands.py`, `prompts.py` | `chat/commands.py`, PREAMBLE/PRIVATE_PREAMBLE/QUOTE_PARA, `sent_at_line`, `replied_to`, `reply_marker` | same names |
| `conversation/control.py` | none | later, with the app surface |
| `conversation/daemon.py` | `main()` in `bin/herald-chat` | `conversation/daemon.py`; `bin/herald-chat` becomes a shim, so the supervisor job `com.herald.chat`, the process name and `herald restart --defer` are unchanged |
| none | devwork section (cards, wake, interrupts, asks) | `conversation/devwork.py`, fork-only |
| turn journal `tgturns` (Inbound dicts) | `chat_turns` via `chat/turns.py` (Event dicts) | `chat_turns`, recovering **both** dict shapes |
| `notify.send/send_file/ask_approval/send_buttons` (+ old names) | `notify.push/send/photo/document/ask/buttons/tell` over `chat.deliver` | upstream's neutral names added, ours kept as wrappers |
| `surfaces/telegram.py`, `lifeline.py`, `app/` | none | not ported now (see "Not in this port") |

## Conflicts

### Keys and `split_key` (a bug for Matrix)

Upstream's `model.split_key` uses `rpartition(":")`. A Matrix room id contains
a colon (`matrix:!abc:example.org`), so it would split as chat
`matrix:!abc`, thread `example.org`. Ours uses `partition(":")`. Partitioning
on the first colon is also correct for Telegram's keys (`-1001234567890:57`).

The fix is a one-line change in `model.py`. It is marked as a fork change and
is a candidate to offer upstream (asking first: that's outward-facing).

The direct chat is `signal:dm` here. Upstream's convention would make it
`signal:main` (thread None, see `docs/surfaces.md`, "Keys"). We keep `dm`, as
upstream kept Telegram's keys: renaming would orphan every stored session,
journal row, card and log row of the live chat. `Inbound.general` marks it as
General, and our core already keys General off `is_general(key)`, not off
`thread is None`.

### Private sessions

- **Upstream:** the core decides privacy (`/private`) and tells surfaces
  through `surface.private`; private conversations never enter the outbox or
  the log.
- **Ours:** we keep that, and Signal also decides at ingress. A
  disappearing-message timer turns a DM private and turns it back (424b1d8,
  decided as each event arrives so a timer change can't race a turn). On top
  of that, private OpenCode turns use the `/mcp-private` endpoint, and the
  sessions are deleted at the end.
- **Mapping:** the Signal surface sets a fork field, `Inbound.expires_in`, and
  the core makes the decision. Upstream's `Inbound` has no such field, and
  `meta` is reserved for the core, so this is a marked addition.
  - Every other surface leaves it None.
  - A replacement surface without disappearing messages gets only `/private`.
    That's a feature lost with Signal, not a code change.
- **What to test:** with the timer on, the conversation turns private and logs
  nothing; turning it off ends private mode; and a private conversation never
  reaches the outbox (the tests in `test_chat_disappearing.py`, moved).

### Cards, approvals and approval tokens

- **Upstream:** the core always sends choices as `Outbound.buttons`, and taps
  come back as `Inbound(kind="callback")` carrying the button's data. A surface
  without buttons is told to render them itself, for example as numbered
  choices.
- **Ours (Decision 18):** neither Signal nor Matrix has buttons, so choices are
  cards with codes (`A7`, `Q3`, `M12`, `C5`). They can be answered by code, by
  quoting the card, by a reaction, or with a bare number for pickers.
  - A card is bound to its conversation and message, expires, and is consumed
    atomically (`chat/cards.py`, table `chat_cards`).
  - Consent is "yes bound to the card's code or quote", never a bare yes.
  - Devwork prompts carry an approval token that has to match the card and its
    message (D6). `devwork.run` checks this.
- **Mapping:** `chat/cards.py` moves to `surfaces/cards.py`, a renderer shared
  by every surface whose `Capabilities.buttons` is False.
  - **Outbound:** turns `Outbound.buttons` into a card message.
  - **Inbound:** turns an answer bound to a card into
    `Inbound(kind="callback", callback=Callback(data=<option data>, ref=<card message>))`.
    Binding, expiry, atomic consumption and the consent rule stay in that one
    module, so a replacement surface inherits them instead of re-deciding them.
  - **Tokens:** the approval-token check stays in `devwork`, which is
    surface-neutral, and reads the card message from `Callback.ref`.
- **Constraints:**
  - Callback data strings must not change. Cards already in flight (open
    approvals) have to resolve after the cutover.
  - Upstream's rule that "typing yes is not consent" is stricter than ours. A
    future upstream button-less helper (see "If upstream adds Signal") must not
    quietly replace our consent rule, or the other way round.

### Reactions (R1, R3, R4)

- **What upstream has:** `Capabilities.reactions`, but no `react`/`unreact` on
  `Surface`, and only `message`/`callback` inbound kinds.
- **What we use reactions for:**
  - Status: read, ⏳, 💭, cleared after the reply.
  - `replaces_reactions`: Signal keeps one reaction per sender; Matrix redacts.
  - Answering cards (👍 👎 1️⃣ ...).
  - ‼️ to make a waiting message urgent.
- **Mapping:** marked fork additions:
  - `Surface.react(ref, emoji)`, `Surface.unreact(ref, emoji)` and
    `Capabilities.replaces_reactions`. The defaults do nothing, so a surface
    without reactions just loses the status display.
  - An inbound `kind="reaction"`, carrying `emoji` and `ref` to the target.
    `surfaces/cards.py` turns a reaction on a card into a callback, and the
    core handles ‼️ as it does now.
- **Progress:** with `chat.progress = message`, status falls back to the
  existing progress message through `Surface.progress`. That's the degradation
  path for a surface without reactions, and it's tested.

### OpenCode turns, side turns and the event stream

- **Upstream's core and `think.py` changes target the CLI engines:**
  `_run_process`, tool detail, and subagent lines feeding the event stream (89
  lines in `think.py`).
- **Our turns run on OpenCode** (`_run_opencode`, streamed over SSE).
  - **Parallel side turns** (R2, `think.fork_session`) exist only here.
  - **Steering** goes through `think.steer` with the OpenCode delivery modes.
- **Consequences:**
  - **Upstream's core:** don't take it (see the recommendation).
  - **Upstream's `think.py` hunks:** take only what the CLI engines need, which
    are disabled here (Decision 6). They are low value and optional.
  - **The turn event stream:** only a timeline surface (the app) needs it, so
    it's deferred. When it's wanted, OpenCode's `session.tool.*`,
    `session.step.*` and text deltas map onto `tool.started/finished`, `text`
    and `turn.ended`. `_opencode_turn` is the one place that sees them, and it
    already feeds `Progress`.
  - **Side turns:** they need nothing from the surface beyond what main turns
    use. Their cancel keys (`<topic>#side-N`) and fold-back stay in the core.

### Reply quoting (Q1, Q2)

| | Upstream | Ours | After the port |
|---|---|---|---|
| Inbound quote | `Inbound.quote` (a string) and `reply_to` (a `ReplyTo`) | `extra["quote"]` = `{id, author, text, from_self}`, then a lookup in `chat_log` | `ReplyTo` gets the fork fields `author` and `from_self`; `Inbound.quote` keeps the text |
| Outbound quote | — | `send(..., quote=)` | `Outbound.extra["quote"]`; the `[[reply-to: <id>]]` marker is unchanged |

### Surface-owned commands

- `/matrix` (E2EE status, trust, verification) belongs to the Matrix adapter.
- `/topic` makes a Signal group or a Matrix room.
- Pairing words are per network.

Upstream has `set_commands` and extension commands, but no way for a surface
to own commands. The fork addition is `Surface.commands() -> {word: handler}`,
dispatched before the core's own commands. `/topic` stays in the core and
calls `Surface.create_thread`.

### Names and labels

Upstream kept the unit and run label `telegram` because other code reads them.
We keep ours, unchanged:

- the supervisor job `com.herald.chat`, the process `bin/herald-chat` and the
  tables `chat_*`;
- `HERALD_CHAT_TOPIC`, plus `HERALD_TELEGRAM_TOPIC` (which is still exported).

Upstream's `HERALD_TOPIC` gets added as a third alias.

### Migrations

The numbering has already split:

| Number | Upstream | Ours |
|---|---|---|
| 0014 | `0014_durable_approval_answers` | `0014_chat_tables` |
| 0015 | `0015_surface_outbox_and_log` | — |
| 0016 | `0016_agent_jobs` | — |

The runner keys on the full file name, so nothing collides in a database, but
the order does matter.

- **The rule from now on:** fork migrations take the next free number and a
  `fork_` prefix (`0015_fork_surface_outbox.py`). An upstream migration we port
  keeps its file name and is renumbered only if its content changes.
- **Upstream's 0015 is not ported.** It moves `telegram_outbox`, which we
  don't have.
- **Ours copies pending `chat_outbox` rows into `outbox` as `send` jobs.** The
  originals are left marked `migrated`, as upstream did.

## Commit order

Each step lands on `main` on its own. Each one leaves `pytest` green,
`herald test` no worse than its baseline, `herald check` holding and CI's
`check` and `image` green, and each is deployable by itself. Steps 1-4 change
no behaviour.

1. **Interface.**
   - Copy upstream's `surfaces/model.py`, `base.py` and `__init__.py` (with the
     upstream commit in the header).
   - Fork additions, each marked `# fork:`:
     - the `split_key` fix;
     - `Inbound.expires_in` and the reaction kind;
     - `ReplyTo.author/from_self`;
     - `Surface.react/unreact/commands`;
     - `Capabilities.replaces_reactions`.
   - Nothing uses it yet. Tests: model round trips (journal serialization),
     and keys for `signal:dm`, `signal:<group>` and `matrix:!a:b.org`.
2. **Adapters.**
   - `surfaces/signal.py` and `surfaces/matrix.py` wrap the existing transports
     (`Event` → `Inbound`, `Outbound` → `send`/`send_file`, react, typing,
     threads, owner check, cursor).
   - `surfaces/cards.py` comes out of `chat/cards.py`.
   - `BUILTIN = {"signal", "matrix"}`.
   - Tests reuse the fake signal-cli and the fake homeserver from
     `test_chat_transports.py` and `test_matrix_e2ee.py`.
3. **Outbox.**
   - Upstream's `outbox.py` (it already keeps one topic's sends in order),
     plus next-in-line delivery (R6, the tests in `test_chat_quotes.py` and
     `test_chat_layer.py`).
   - Migration `0015_fork_surface_outbox` creates the table only.
   - The bridge still writes to `chat_outbox`.
4. **Move the core**, as pure moves:
   - `bin/herald-chat` → `lib/herald/conversation/{core,working,pickers,limits,commands,prompts,devwork,daemon}.py`;
   - `bin/herald-chat` becomes a shim;
   - `load_bridge` in the tests imports the package.
   - Two commits: the move itself (reviewable with `git diff -M`), then the
     import fixes.
5. **Switch the core to surfaces** (the risky one; see "Cutover"):
   - the core consumes `Inbound` and sends `Outbound` through the registry;
   - the journal recovers both dict shapes;
   - pending `chat_outbox` rows move to `outbox` at daemon start (as upstream's
     `adopt_migrations` does);
   - the `chat.*` config keys are aliased to `surfaces.*`.
6. **Neutral delivery:** `notify`, `questions`, `approvals`, `study`, `red`,
   `cycles` and the extension hooks go through `surfaces.deliver`, using
   upstream's API names with ours kept as wrappers.
7. **The proof:**
   - `tests/test_surface_swap.py` runs the core end to end on a platformless
     surface: buttons off, reactions off, cards through `surfaces/cards.py`,
     approvals with tokens, private mode via `/private`, the outbox through an
     outage, and recovery after a restart.
   - A `check.py` rule: nothing in `lib/herald/conversation/` imports
     `herald.chat.signal`, `herald.chat.matrix` or `matrix_crypto`, or talks to
     signal-cli or a homeserver.
   - `herald surfaces status|enable|disable|primary`.
8. **Clean-up, one release later:**
   - drop the `Event` and `chat.deliver` paths, and the `chat_outbox` writes;
   - keep the `chat.*` config aliases.

**Later and optional:** the turn event stream for OpenCode, `conversation/control.py`,
and the app surface (a candidate Signal replacement). Each gets its own plan
because of what it needs in the k3s deploy (TLS, pairing, push).

## Cutover: keeping the live Signal chat working

Only step 5 changes what runs. Steps 1-4 can ship whenever their tests pass.

- **A switch to go back.** Step 5 ships with `chat.core` = `legacy` (the
  default) | `surfaces`. Both paths live in the one process for a release.
  - **Flip:** set the key in the config overlay
    (`HERALD_CONFIG_OVERLAY` ConfigMap) and run `herald restart --defer`, which
    waits until no topic is mid-turn.
  - **Roll back:** set `legacy` again. If the image is at fault, pin the
    deployment to the previous `ghcr.io/onlycs/vibe-herald:<sha>`.
- **Flip only with an empty queue.** `herald chat status` must show no pending
  outbox rows and no running or paused turns. Then neither direction has
  anything to migrate on the spot. The daemon still moves leftovers, and
  `migrated` rows are kept.
- **Leave signal-cli alone.** Its daemon (`com.herald.signal`, receive mode
  `on-start`) holds events the bridge hasn't read. A bridge restart is safe,
  because the bridge resumes from its saved `Last-Event-ID`, but a daemon
  restart loses that buffer. The Signal surface must read the same
  `chat_state` cursor the transport writes today (step 2 tests it).
- **Keep stored state valid:**
  - topic keys, `chat_sessions`, `chat_messages` (reply-to-resume),
    `chat_cards` and callback data stay byte-identical, so open cards, quoted
    replies and resumed sessions keep working across the flip;
  - the journal reads legacy rows, so a turn interrupted around the flip
    resumes.
- **Check it live after the flip.** This needs Angad: we can patch the
  deployment but can't exec into the pod. Each item is one message:
  - a DM, and the reply arrives;
  - the reactions go ⏳/💭 and then clear;
  - a quoted reply carries its context;
  - a `[[reply-to:]]` answer comes back as a quote;
  - a card answered by code, and one answered by reaction;
  - `/models` as a numbered card;
  - the disappearing timer turns private mode on and off;
  - a Matrix message;
  - `herald notify` lands in Signal;
  - stopping the signal job briefly sends an alert to Matrix, the fallback.
- **Canary (optional).** Matrix could run on the new core a day before Signal,
  in a second process (`chat.enabled = ["matrix"]` there, `["signal"]` in the
  legacy one). Their keys never overlap and outbox retries are already
  per-transport. But both processes write the bridge state file and the
  `chat_state` checkpoint, so the canary needs per-process state first. Only
  worth it if step 5 turns out large.

## Risks

- **The core move (step 4) is big and touches every chat test.** That's why it
  is mechanical and separate from the switch. A failing test after step 4 is
  an import problem, not a behaviour change.
- **Two journal shapes during the release with both paths.** This is covered
  by recovery tests for both shapes and by the empty-queue rule.
- **Card consent.** Moving the card logic into a shared module must keep
  "bound to code or quote" and atomic consumption exactly. Port
  `test_chat_bridge` Cards/Pickers and `test_agent_ask` (token binding) as-is
  and run them against both the Signal surface and the platformless one.
- **Reactions as the status display.** A regression is cosmetic for the turn
  but confusing for the user, who reads ⏳ as "queued". There are tests per
  surface for adding, replacing and clearing them.
- **The rest of upstream's code assumes buttons and edits:** `limits.py`,
  `pickers.py`, study quizzes, extension taps. We take only the interface, so
  this hits us only when we port one of those files. Each port gets a
  button-less test.
- **Drift.** Upstream changes `conversation/` often (three of the six
  commits in the four days since `59ca0b1` touch it). Our core doesn't follow it, so feature ports stay
  manual. What we gain is that *surfaces* port by file. The fork plan's
  decisions log records which upstream core commits we've taken.
- **Flaky chat tests.** The chat_status and Continuity tests are already
  flaky. Step 5's comparison against the baseline has to run the suspect
  modules twice, alone, before calling a failure new.

## If upstream adds a Signal surface

Upstream's docs name Signal as a later surface, and the author may build one.
There is no Signal code upstream as of `1efb72f`. The likely collisions:

- **The file and the name.** `lib/herald/surfaces/signal.py`, `BUILTIN["signal"]`,
  settings under `surfaces.signal`, secrets under `signal.*`. Our top-level
  `signal.*` keys (`account`, `owner`, `owner_aliases`, `rpc_url`,
  `account_uuid`) would probably keep the same names with different meanings
  or defaults.
- **Keys.** By upstream's own convention the DM would be `signal:main`. Ours
  is `signal:dm`. Taking his surface would need a key migration across
  `chat_*`, the state file, the sessions and cards; ours keeps `dm`.
- **The transport.** If he uses signal-cli in another mode (JSON-RPC on stdio,
  or signal-cli-rest-api), two adapters must never run on one account: a
  second linked device or a second daemon on the same data directory
  corrupts it. Ours owns `$HERALD_HOME/signal-cli` and the
  `com.herald.signal` job.
- **Choices without buttons.** He'll need his own answer for Signal, most
  likely numbered choices turned into callbacks, as his doc suggests. Ours is
  codes, quotes and reactions with bound consent. These are two different
  consent rules; pick one deliberately, never by merge.
- **Disappearing messages and private mode, reactions, quotes.** If he models
  them, his field names will differ from our `# fork:` additions. Converge on
  his names when they land, and keep ours as aliases for a release.
- **Migrations.** He would add Signal tables under his own numbers (see
  "Migrations" above).

**What to do when it lands.** Diff his surface against ours, feature by
feature, using this list. If his is a superset, adopt his file and carry our
additions as a small patch (and offer them upstream). Otherwise keep ours and
borrow fixes. Either way the core doesn't change: the interface boundary from
steps 1-2 is the point.

**Lowering the collision cost now:**

- Keep the Signal adapter thin. Platform code stays in `chat/signal.py`, so
  the file that can collide is small.
- Mark every fork addition to upstream's interface `# fork:`.
- Propose the `split_key` fix and the reaction/disappearing fields upstream,
  but only after asking. That's outward-facing.

## Not in this port

- **Telegram surface and lifeline:** Telegram was removed from this fork
  (Decision 22).
- **The app surface** (`surfaces/app/`, about 4,000 lines, APNs, pairing,
  `native.db`, Tailscale TLS): it's the strongest candidate replacement for
  Signal and gets its own plan once steps 1-7 are in. It would also need the
  turn event stream for OpenCode.
- **`conversation/control.py`**, typed commands as API calls: only the app
  uses it.
- **Upstream's `think.py` CLI-engine hunks:** the engines they serve are
  disabled here.
