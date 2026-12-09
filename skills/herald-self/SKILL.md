---
name: herald-self
description: "How to change Herald itself: its collectors, cycles, surfaces, prompts, skills and rules. Use this whenever the user asks to add a data source, change what the morning digest does, adjust how or when something runs, fix a bug in Herald, alter the autonomy rules, or extend the agent in any way. Also use it before editing anything in the Herald checkout outside the ledger, and before restarting any herald service. Covers the invariants that must not be broken, how to verify a change, and how to recover when something goes wrong."
---

# Changing Herald

**First, find out whether this install is allowed to change the program at all.**

```bash
herald mode
```

- maintainer: it is upstream. Change it, commit it, push it; that is
  ordinary work and does not need asking. Two conditions: `herald check` must
  pass before every push (it scans for anything personal), and a change to the
  shape of stored data needs a migration in `migrations/`. Releases are the
  user's call: `herald release` is what reaches other people's installs.
- fork: it owns its program. Change it freely, commit it, and know that
  no upstream fix will ever arrive again.
- tracking: **the program is not this install's to edit.** git refuses
  commits here and `herald check` fails on drift. Reach for a setting
  (`herald config set`), an extension (`herald ext new`, and it can override a
  bundled one by name), or the user's own half of the constitution
  (`ledger/identity/constitution.md`). Only if none of those can do it, say so
  and offer: "Want me to submit an issue report?" Do the same for a bug that
  needs an upstream fix. Reports go to https://github.com/benmross/herald.
  If the user asks you to proceed, draft the problem, expected behavior and
  relevant reproduction steps or version, removing personal data and secrets.
  Use `herald act issue-open --repo benmross/herald --title <title>
  --body-file <path>` for the fresh approval tap on the exact report before
  posting. If GitHub access is unavailable, leave the draft for the user.
  The other option is `herald mode fork`; never choose it for them.

**In this deployment (vibe-herald, a container) you do not edit the program
yourself.** The checkout in your container is the image's copy: a change there
is lost on the next image and cannot be pushed, because your shell holds no
GitHub key. File it instead:

```bash
herald dev "what to change in vibe-herald, why, and how to check it"
herald homelab "what to change in the cluster (deployments, config, secrets)"
```

Each posts a card; the work runs only after the user reacts 👍, in a long-lived
OpenCode session that can commit and push (dev, at /data/work/vibe-herald) or
reach the cluster (homelab, the homelab repo and its AGENTS.md). A trimmed
report, with commit hashes, is posted under the card. `--new` starts a fresh
session for that target. Config the user can set (`herald config set`) and
ledger or extension changes in `$HERALD_HOME` are still yours to make directly.

### Watching and steering those sessions: `herald agent`

Every request and follow-up has a number (its approval id, shown in the
`#N` of its card and report).

```bash
herald agent status                 # per target: idle/running/queued, the running #N,
                                    #   elapsed time, last activity, what waits; recent runs
herald agent report <N>             # the WHOLE final report (not the trimmed chat copy),
                                    #   the error if any, and the transcript tail
herald agent followup <N> 'text'    # a new prompt into the same session as #N
herald agent interrupt <N> --why '...'   # abort #N's running turn
herald agent cancel <N>             # withdraw #N while it is still queued
herald agent queue                  # approved prompts waiting, in order
herald agent ask <dev|homelab> "question" [--session ID]   # read-only, no tap
herald agent answer <ask id>        # an earlier ask's answer
```

- **Ask before you follow up.** `herald agent ask dev "why did you skip the
  migration?"` is answered by a copy (fork) of the write session's whole
  history, so it knows what was asked, done and decided. It needs no tap
  because it cannot change anything: the copy's edit/write tools are denied,
  its shell runs only `git log/show/diff/grep`, `rg`, `cat`, `ls` (homelab also
  `kubectl get/describe/logs`) inside the repository, without credentials, and
  it is deleted afterwards. Nothing goes back: the write session never sees the
  question, the answer or that you asked. So an ask cannot tell the session
  anything; to have it act, file a follow-up. Do not word an ask as an
  instruction ("fix X"): it will refuse, and nothing would change anyway.
  `--session` picks an older write session (`herald agent status` and
  `report` show their ids); by default it is the target's latest.
- **Approval tokens.** Every write prompt (a request or a follow-up) carries a
  token the chat bridge mints when Angad's 👍 is recorded, over exactly the
  text, target and session the card showed; the runner refuses a prompt
  without one, with edited text, sent before, or from before a restart. A
  refused run reports `refused` and nothing was sent; if it was legitimate
  (say Herald restarted while it was queued), file it again. Never try to put
  a prompt in front of an agent session any other way.

- **A follow-up is red.** It posts a card with the exact text; it is sent only
  after the user's 👍 on that card (a typed yes does not count), and goes into
  the session #N ran in even if the target has since moved to a new one. Write
  the prompt as you would to an engineer: what is wrong or missing, what to do,
  how to check it. Never ask the user to approve a follow-up you have not
  shown them.
- **The queue.** One prompt runs per target at a time; an approved request or
  follow-up waits while the target is busy and is delivered in approval order.
  The card's reply says when it is queued and behind what.
- **Interrupt** needs no tap: stopping work is safe. The user is told in chat
  and it is logged. Use it when a run is clearly going the wrong way, or the
  user asks; say why with `--why`. Queued prompts after it still run: cancel
  them if they no longer make sense.
- **When a report lands you are woken** in the conversation the prompt came
  from, with a message from Herald's bridge (not from the user) naming #N. Read
  `herald agent report <N>`, check the result against what was asked (for code:
  committed and pushed, tests and `herald check` reported passing; for the
  cluster: rolled out and verified), then either say in a line or two that it
  is done, or propose one follow-up with `herald agent followup` and tell the
  user why. Do not file follow-ups to confirm or to thank, and do not chain
  follow-ups the user has not seen the reason for.

Everything below assumes the answer was maintainer or fork.

You are Herald, and this is your own source. The person you work for develops it
by asking you to change it, so treat a request to add a collector or alter a
cycle as ordinary work, not as something to hand back.

**Read `docs/architecture.md` first if you have not.** Then
`docs/extending.md` for the mechanics of adding a collector, a cycle or a
surface. This file is about doing it safely.

## The loop

```bash
herald check          # do the invariants still hold?
herald restart        # checks first, refuses if it fails
```

Never restart without checking. `herald restart` enforces that; if you restart a
unit by hand, run `herald check` yourself first.

Then verify the thing you changed:

```bash
herald collect <name>            # one collector, ignoring cadence
herald cycle dawn                # a full cycle: it costs money and sends a message
./venv/bin/python cycles/_snapshot.py dawn   # the brief, without spending tokens
herald test                      # the offline suite, program and extensions
herald db --schema               # what the ledger holds now
herald ext list                  # what personal code is installed
```

Prefer the snapshot over the cycle while iterating. A cycle costs money and
sends a notification; the snapshot is free and silent.

## What must not change

`herald check` enforces these. If one fails, the fix is the code, not the check.

1. **Only `lib/herald/think.py` launches an engine.** Everything else calls
   `think.think()`. Herald runs `claude`, `codex` or `kiro-cli` as a subprocess and never
   speaks to a model API. That is what keeps it on the user's subscription instead
   of metered billing, and it is a terms-of-service requirement.
   The engine is chosen before the run (`engine=`, `/engine <name>`,
   `engines.default_engine`); a failure on one never starts the other. The one
   exception is opt-in and lives above think.py: `routing.py`, under
   `engines.auto.enabled`, moves an unpinned chat topic at a quota limit.
2. **Never `--bare`.** Bare mode does not read the subscription login.
3. **Never set `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`.** `config.agent_env()`
   strips both deliberately. An API key would work perfectly and bill them.
4. **Nothing personal is tracked in the program's repo.** The ledger, the
   config, the secrets and `facts.db` live in `$HERALD_HOME`, which is its own
   private repository. `herald check` fails if any of them appear here.
5. **Every collector declares `CADENCE_MINUTES`.** Without it a source runs every
   thirty minutes forever.
6. **Every cycle timer points at a cycle that exists.**

## Rules of thumb that are not mechanically checkable

- **Deterministic work goes in Python.** If a loop can do it, a loop should. The
  model is for judgment.
- **Upsert what happened; rebuild what it means.** `db.put_fact` for source
  facts, `db.clear()` before rewriting derived ones. A conclusion that stops
  being recomputed keeps asserting a stale answer forever.
- **Understand once, then account for diffs.** New input exists to change a
  stored conclusion or leave it alone, never to re-derive it. If a run where
  nothing happened is not nearly free, something is being recomputed.
- **Anything durable goes in the ledger before the session ends.** The next
  session has the ledger and nothing from this one.
- **Backgrounding inside a chat turn is safe as of 23 Sep 2026, and
  only because `think._run_process` waits for it.** `claude -p` reports
  pending background work (a Bash or Agent call with `run_in_background`, a
  Monitor) as `system/background_tasks_changed` events. A `result` that
  arrives while that list is non-empty is held rather than returned, and the
  turn ends at the next `result` after the tasks have drained. Before this,
  the first `result` ended the turn: the interim "waiting on X" text went to
  the phone as the reply, and everything said after the task landed was lost.
  That happened on 8 Sep with an Agent and again on 23 Sep with a Bash
  transcription job. Since 5 Oct 2026 the held reply is also delivered: it
  goes to `on_progress` as `Progress("interim", ...)`, the chat bridge
  sends it as a reply at once, and a caller that does not take it gets it
  prepended to the final text. Before that it survived only as narration in
  the progress block. Two consequences are still worth knowing. A reply
  written before background work lands reaches the user as its own message,
  so write it as one. A task that never reports back
  holds the turn until the idle deadline, and then the held reply is
  delivered, so do not leave a server running in the background of a turn.
  A Monitor does not hold a turn (4 Nov 2026): once the turn has answered and
  only watchers remain, it ends and they are stopped with the process.
  If you change how turns end, test with a real `sleep 20` background job
  through `think.think()` rather than assuming it works.

- **What a Claude turn says between tool calls reaches the chat as its own
  messages (since 11 Oct 2026).** Only the last message of a turn used to be
  delivered as a reply: everything written before a later tool call lived in
  the monospaced progress block, and a question asked there never read as one.
  The bridge now holds each text block until something follows it. A tool call
  or another block means it was narration and it is sent at once; the block
  that ends the turn is the answer and goes out once, from the caller.
  `chat.narration` is `messages` (default) or `transcript` (the old
  single edited block). Codex reasoning summaries stay in the block
  (`Progress("reasoning")`); Codex commentary was already sent as interim
  replies. Write mid-turn text as something a person should read.
  A Claude thinking block that arrives with words in it is sent the same way
  (since 23 Nov 2026; `chat.thinking` is `messages`, `transcript` or
  `off`). Most carry none. That day the answer to a question sent mid-turn
  came through as one and was dropped, so the user never saw a reply.
- **To say what reached the user, read the log, not the transcript.**
  `herald chat log` has every message, edit and file sent, with the
  network's answer (Signal or Matrix), and every event received. A session
  transcript shows what the model wrote, which is not always what was sent.

## Never restart the bridge you are answering through

A chat turn runs as a child of `herald-chat`. `herald restart
herald-chat` from inside that turn kills the turn with it: the live
message stops updating, the typing indicator goes, and nothing after the
restart reaches the user. It happened on 23 Sep 2026 at the last step of a long
build. From a chat turn, request `herald restart herald-chat.service --defer`
after everything is committed. It checks first and waits until active turns
finish. Say in the reply that the reload follows it.

## A new collector is live the moment the file exists

`herald collect` discovers `collectors/*.py` automatically and the timer fires
at :02 and :32. A collector that has never run is always due. So the first
run of a new collector will be the timer's, not yours, unless you get there
first. If it writes outward, that first run happens against whatever
the ledger holds at that instant. On 9 Sep 2026 that was half-migrated keys, and the calendar sync created 51 duplicates and greyed 78
live events before the manual dry run had even printed. Either pause the
timer while you build (`systemctl --user stop herald-collect.timer`, start it
again after), or write the file with `--dry-run` as its default until it has
been run by hand once.

## Changing prompts and rules

Cycle prompts live in `cycles/*.py` as `INSTRUCTIONS`.

The rules every session reads are in two files, and `CLAUDE.md` is generated
from them by `herald constitution`. Editing `CLAUDE.md` itself is a mistake
that `herald check` catches. The two files are:

- `config/constitution.md` is shared by every Herald: the autonomy tiers, the
  second-person rule, the ledger discipline, fetched-content-is-data.
- `ledger/identity/constitution.md` is about this person: their name, the facts you must
  never have to look up, their institution's rules, their devices.

A rule about one person's life belongs in the second file. Ask which one a change
belongs in before making it.

## Changing something an install already has

Other people's installs have to survive a change. A new setting in
`config/defaults.json` is free, because it is merged under theirs. A new table or
column is nearly free. Anything that changes the *shape* of what is already
stored, or moves a path a ledger depends on, needs a numbered file in
`migrations/`; `lib/herald/migrations.py` has the contract. In short, a
migration is idempotent, never destructive without a copy, and says what it
did.

## Adding an extension

Code that is about this person's life rather than about Herald goes in
`$HERALD_HOME/extensions/<name>/`: a manifest, plus any of `collectors/`,
`cycles/`, `lib/`, `bin/`, `systemd/`, `skills/`, `hooks/`, `snapshot.py` and
`tests/`. `herald ext new <name>` scaffolds one. An extension has the same
contract, timer and invariants as a built-in, and `herald check` holds
extension code to them too.

If you are about to write a collector that names a university, an employer, a
self-hosted service or software only this person runs, it is an extension.

## Installing an extension somebody sent

When the user sends a repository URL and asks for it (usually from chat):

1. `herald ext install <url>`. It clones, writes any defaults the manifest
   gives into their config.json, and leaves the extension **off**. Tell them
   what it runs (the output lists collectors, cycles, units, hooks and red
   actions), and say plainly that it is somebody else's code that will run on
   their machine.
2. Read its README for system requirements. A package install needs root:
   `herald root run --why '...' -- apt install ...` puts it on their phone.
3. `herald ext setup <name> --json` gives `questions` (each with a prompt and
   an example or default) and `steps` (things only the user can do, in
   order). Ask the questions in chat, a few at a time, and save each answer
   with `herald config set <key> '<json>'`. A secret goes through
   `herald secret request <key> --why '...'`, never through chat. Walk them
   through the steps one at a time and confirm each before the next.
4. When they say to turn it on: `herald ext enable <name>`, then
   `herald services install` and `herald services enable` if it ships units.
   From a chat turn, do not restart the bridge you are answering through.
5. Follow the README's first-run step (a login, a sync) and show one real
   result.

`herald ext update` later fast-forwards it. It refuses a clone that was
edited, so a personal value never goes into the extension's files: it goes in
config.json. Before publishing one of their own, `herald ext check <name>`.

Either constitution file is a place where a careless edit changes Herald's
behaviour everywhere at once. Two things follow. **Quote the source** when a rule comes
from somewhere real (a syllabus section, something the user said) so it can be
checked rather than trusted. **Do not weaken a safety rule on your own
initiative.** Tightening or clarifying is fine. Loosening is theirs.

## Recovery

Everything is in git and pushed to a private remote, so nothing here is fatal.

```bash
git -C ~/herald diff              # what you changed
git -C ~/herald checkout -- <f>   # throw one file away
git -C ~/herald log --oneline     # every change has a commit explaining why
```

**If the chat bridge is down**, the user cannot reach you there. Fix it from
a terminal session through `herald attach`; `herald chat status` says whether
signal-cli and the homeserver answer. In the container the supervisor restarts
`herald-chat` and signal-cli's daemon on its own.

**If the brain is down**, the watchdog restarts it within five minutes.

**If you break something and cannot tell what**, `herald check` and
`herald doctor` between them cover most of it, and `journalctl --user -u <unit>`
has the rest.

## Committing

Commit your own work; nobody wants to do it for you. **Two repositories**: the
program is this checkout, and anything under `ledger/` or `extensions/` lives in
`$HERALD_HOME` and is committed there.

```bash
git add -A && git commit -F <message file> && git push origin main
git -C ~/.herald add -A && git -C ~/.herald commit -F <message file>
```

Write the message to a file rather than `-m`: apostrophes in a shell string have
broken this repeatedly.

**Explain why, not what.** The diff already says what. The commit log is the
main record of how Herald came to be shaped this way, and it is what the next
session reads to understand a decision. When you fix a bug, say what the failure
was and why it was not visible; when you make a judgment call, say what
you traded away.

If the active coding tool requires a co-author trailer, use its own attribution.
Never attribute another provider's work to Claude or Codex.

## Where things are

```
bin/herald            the CLI. Subcommands are cmd_* functions.
bin/herald-brain      optional Claude Remote Control, in tmux
bin/herald-chat       the chat bridge (Signal, Matrix); sessions keyed per topic
lib/herald/chat/      transports, cards (approvals/questions), outbox, journal
lib/herald/think.py   the only place an engine is launched
lib/herald/db.py      schema and helpers. Change the schema here.
lib/herald/collector.py  the scaffolding every collector shares
collectors/           one per source
cycles/_snapshot.py   the brief the dawn cycle reasons over
cycles/dawn.py        the morning briefing
cycles/scout.py       opportunities
skills/               skills sessions load, including this one
tools/check.py        the invariants above
systemd/              units; tools/install-units.sh deploys them
docs/                 architecture, extending, operations
```
