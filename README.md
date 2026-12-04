<p align="center">
  <img src="docs/brand/banner.jpg" alt="Herald: a second you that never sleeps" width="100%">
</p>

<p align="center">
  A personal agent that runs on your own machine, on the Claude or ChatGPT subscription you already pay for.
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/install.md">Install guide</a> ·
  <a href="#extensions">Extensions</a> ·
  <a href="#docs">Docs</a>
</p>

---

> **This is vibe-herald**, a single-user fork of [Herald](https://github.com/benmross/herald)
> that runs as a container in a homelab cluster. Turns go through an
> [OpenCode](https://opencode.ai) server's HTTP API instead of a local CLI,
> Signal is the chat surface with Matrix as a fallback, and mail, calendar,
> tasks and contacts live on Purelymail over IMAP/SMTP/CalDAV/CardDAV. The
> canvas, umd and transit extensions are bundled and on. Deployment:
> [`deploy/README.md`](deploy/README.md). Work in progress:
> [`docs/fork-plan.md`](docs/fork-plan.md). The rest of this README is
> upstream's and describes upstream Herald.

Herald reads your accounts, writes what it learns into a ledger on your disk,
and works for you around the clock. You talk to it on Signal (or Matrix), from
your phone or your computer, and that is where it tells you things.

- Reads your mail, calendars, tasks and contacts (Purelymail over IMAP, CalDAV and CardDAV), GitHub, any `.ics` feed, job postings, and iMessage on a Mac.
- Remembers every conclusion in plain files you own, so a quiet morning costs almost nothing.
- Drafts replies, manages your calendar, browses, fills in forms, and writes its own extensions.
- Sends a digest at 6:30 AM, and a message the hour it finds something closing tomorrow.
- Asks before anything another person sees, anything that costs money, or anything permanent.
- Runs the official `claude` or `codex` CLI, so there is no API key and no per-token bill.

## Quick start

You need a Claude or ChatGPT subscription, a mail account with IMAP and
CalDAV (Purelymail by default), and a Mac or
Linux machine with 4 GB of RAM. Windows works through WSL2 or Docker.

```bash
curl -fsSL https://raw.githubusercontent.com/benmross/herald/main/install.sh | bash
herald setup --web
```

Setup opens in your browser and takes about half an hour, mostly you writing
about yourself. New to the terminal? [`docs/install.md`](docs/install.md)
walks through every step.

<details>
<summary><b>Docker</b></summary>

```bash
git clone https://github.com/benmross/herald herald-docker && cd herald-docker
docker compose -f docker/compose.yml up -d --build
docker exec -it herald herald setup --web
```

No sudo, one volume, and a healthcheck that covers the bridge, the database,
your sources and your login. See [`docs/docker.md`](docs/docker.md).

</details>

## Using it

Message the bot on Signal for everything: questions, errands, changes to how
Herald works ("read this feed too", "send the digest at seven"). Your direct
chat with it is "General"; each group holding only you and the bot is its own
topic (`/topic <name>` opens one), and quoting an old message picks that thread
back up. Matrix works the same way, one topic per room you share with the bot,
and is where messages go when Signal is unavailable. Only your own account is
answered.

Approvals and choices arrive as a message with a short code: reply `yes A7` or
`no A7` (or an option's number), quote the message with your answer, or react
👍 / 👎 / 1️⃣ 2️⃣.

| Chat command | What it does |
|---|---|
| `/new` | new conversation that sees the last few messages of this one; model and thinking level stay |
| `/clear` | forget this conversation entirely (`/reset` is the same) |
| `/stop` | cancel the running turn |
| `/private` | read-only and unrecorded until `/private off` |
| `/models`, `/effort` | pick a model and thinking level by number; the conversation continues on the same provider |
| `/engine <name>` | switch engine (when more than one is enabled); a new conversation starts with a summary of the topic's work |
| `/topic <name>`, `/topics` | open a new topic (a Signal group or Matrix room with just you and the bot); list them |
| `/context` | what this topic is using and how full its memory is (`/debug` for the technical report) |
| `/update` | update Herald and its extensions |
| `/obligations` | what you owe people |
| `/usage` | subscription usage and reset times |
| `/help` | the command guide |

The terminal is for setup and repairs:

| Terminal command | What it does |
|---|---|
| `herald status` | what it has read, what it cost, what is failing |
| `herald doctor` | find what is broken and how to fix it |
| `herald health` | quick pass or fail |
| `herald update` | update Herald and its extensions |
| `herald setup` | re-run any setup step |
| `herald attach` | a conversation in the terminal, if chat is down |
| `herald chat status`, `herald chat log` | whether Signal/Matrix answer; what was sent and received |

## What it does on its own

| Kind of action | What happens |
|---|---|
| **Just does it** | Reading, searching, writing its notes, drafting. |
| **Does it, then tells you** | Reversible things only you see: a calendar event, a mail label, a task. Listed in the next digest. |
| **Asks every time** | Anything another person sees, anything that costs money, anything permanent. |

The full rules are in [`config/constitution.md`](config/constitution.md).
[`SECURITY.md`](SECURITY.md) covers what is stored, where it goes, and how
text from mail and web pages is kept from acting as instructions.

## Extensions

Three are bundled with this fork under [`extensions/`](extensions/), adapted
to run in the container (no Google, no Telegram, no systemd), and on by
default along with `purelymail`. Each README says which secrets and settings
it needs.

| Bundled | What it does |
|---|---|
| [canvas](extensions/canvas/README.md) | Canvas LMS (UMD's ELMS) through a personal access token: courses, grades, submissions, announcements. From [herald-canvas](https://github.com/benmross/herald-canvas) |
| [umd](extensions/umd/README.md) | UMD campus events on a calendar of their own, filtered against criteria you write. From [herald-umd](https://github.com/benmross/herald-umd) |
| [transit](extensions/transit/README.md) | DC buses and Metro: live arrivals, alerts, trip planning. From [herald-transit](https://github.com/benmross/herald-transit) |

Others can be installed: send your Herald a repository URL and ask it to
install it. It shows you what the extension runs and leaves it off until you
say so.

| Extension | What it does |
|---|---|
| [shop](https://github.com/benmross/herald-shop) | clothes in your sizes from H&M, Uniqlo, Old Navy and Kohl's |
| [discord](https://github.com/benmross/herald-discord) | messages from your own Discord client, with club channels read for events |
| [ios](https://github.com/benmross/herald-ios) | build and ship iPhone apps by driving your Mac over SSH |

Setup offers these at the end, and `herald ext available` lists them any time.
Find more under the [`herald-extension`](https://github.com/topics/herald-extension)
topic, or write your own with [`docs/extensions.md`](docs/extensions.md).

## Your data

The checkout is the program, identical for everyone. `~/.herald` is you:
settings, credentials and the ledger. It goes only to the services you
connected and the model CLI you already use. Delete it and Herald forgets you.

Run it on something that stays on. An old laptop or a Raspberry Pi works well;
[`docs/hosting.md`](docs/hosting.md) compares free options.

## Docs

| Doc | Covers |
|---|---|
| [install](docs/install.md) | step-by-step setup |
| [docker](docs/docker.md) | running in a container |
| [hosting](docs/hosting.md) | where to run it |
| [updates](docs/updates.md) | following releases, or owning your copy |
| [extensions](docs/extensions.md) | adding your own sources |
| [extending](docs/extending.md) | collectors, cycles and surfaces |
| [architecture](docs/architecture.md) | how it is built, and why |
| [operations](docs/operations.md) | logs, restarts, fixing things |

MIT licensed.
