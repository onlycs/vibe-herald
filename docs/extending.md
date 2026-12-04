# Extending Herald

## Adding a collector

For questions and approval requests from an agent session, see
[`questions.md`](questions.md).

A collector reads one source and writes facts. **No model calls, ever**:
ingestion runs every 30 minutes and must cost nothing.

```python
#!/usr/bin/env python
"""One paragraph on what this reads and why it is worth having."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald import collector, db

NAME = "spotify"
REQUIRES = ("spotify",)      # capabilities this needs; see below
CADENCE_MINUTES = 360        # how often this is worth running

def collect(con) -> dict:
    for item in fetch():
        db.put_fact(con, NAME, "play", external_id=item["id"],
                    ts=item["played_at"], title=item["track"],
                    data={"artist": item["artist"]})
    return {"plays": n}       # counts, printed after the run

if __name__ == "__main__":
    collector.main(NAME, collect)
```

Drop it in `collectors/`. It is discovered automatically, with no registration.

**If it names a university, an employer, a self-hosted service or software only
one person runs, it is an extension**, not a built-in collector. The contract is the
same and the directory is different: see [`extensions.md`](extensions.md).

### Declaring what it needs

`REQUIRES` names capabilities. A capability is available when the user enabled
it *and* the credential it names exists, and a collector whose requirements are
unmet is skipped with the reason rather than failing, because "you never set
this up" and "this is broken" want different responses. Built-in capabilities live in
`lib/herald/capabilities.py`; an extension declares its own in its manifest.

### The rule that is easy to get wrong

> **Upsert what happened. Rebuild what it means.**

Source facts (a message, an event, a posting) are immutable history: `put_fact`
upserts them on `(source, kind, external_id)`, so re-reading a window is safe.

Derived facts are conclusions: "this thread is waiting on a reply", "these are
the current courses". A conclusion that stops being recomputed keeps asserting
yesterday's answer forever. Call `db.clear(con, NAME, kind)` before rewriting
those, or hand the whole set to `db.replace_facts(con, NAME, kind, rows)`, which
keeps unchanged rows and their ids.

Two live examples of getting it wrong: 22 email threads kept claiming they were
awaiting a reply after the run that concluded otherwise; and a batch of rows
outlived the collector version that wrote them. `db.clear` only runs for
kinds a collector still writes, so **dropping a kind orphans its rows.**

### Incremental where the source allows it

Return `_cursor` in the counts dict and it is stored in
`collector_state.cursor`; read it back with `collector.cursor(con, NAME)`.

- `mail` keeps a UIDVALIDITY and last UID per IMAP folder, so a quiet pass is
  one SEARCH and a FLAGS fetch; a UIDVALIDITY change re-reads a bounded window.
- `calendars`, `tasks` and `contacts` use `dav.changes`: the collection's ctag
  first, then an RFC 6578 sync token, then an etag listing compared.

Always keep a full-resync fallback for when the stored position ages out.

For a run that saves useful rows but cannot finish, return `_sync` metadata:

```python
return {"saved": n, "_cursor": None,
        "_sync": {"complete": False, "pending": len(failed),
                  "reason": "some pages could not be read",
                  "coverage": {"start": lo, "end": hi}}}
```

The runner preserves successful facts, refuses cursor advancement on a partial
result, and records partial coverage and pending retries. `last_ok` remains the
time of a returned run for existing cadence callers; `last_complete` is the
time a run last reported complete coverage. A legacy `last_ok` does not establish
completeness. Include the scope of a complete run as well: a complete bounded
window is not a claim about all history. Status and conversation notices expose
partial sources so missing records are not mistaken for a complete answer.

### Failure handling is free

`collector.run` does it: a failure streak is tracked, the user is told after two
consecutive failures, and told again when it recovers. Just raise.

### Other opportunity sources

An extension can hand announcements to Scout by writing `opportunity_lead`
facts. Keep the full text in `body`, the posting date in `ts`, and provenance
in `data.from`, `data.url` and `data.private`. The opportunities collector
ranks every lead alongside mail. A changed lead gets a new review identity;
deleted leads are excluded. Channel selection and source permissions belong
in the extension. Scout shows private provenance to the session so that it
can track a lead for the person without publishing its contents.

## Cloudflare

The bundled `cloudflare` extension (off by default; `herald ext enable
cloudflare`) adds `herald cf <arguments>`, which runs Cloudflare's `cf` CLI with the API token stored at
`secrets.json` `cloudflare.api_token` (override with `cloudflare.token_secret`;
pin an account with `cloudflare.account_id`; pick the executable with
`cloudflare.cli`). The token travels only in the child's environment as
`CLOUDFLARE_API_TOKEN`, which `cf` and Wrangler both prefer over an OAuth login,
so nothing expires or needs a browser. `CLOUDFLARE_API_KEY`,
`CLOUDFLARE_EMAIL` and `CLOUDFLARE_AUTH_PROFILE` are removed so a global key or
stray profile cannot act instead. Find commands with `herald cf cli search
"<task>"` (keep queries free of names, domains and IDs) and Cloudflare docs
with `herald cf docs search "<question>"`. Install `cf` with
`npm install --global cf` on Node 22.18 or later built with TypeScript type
stripping. Store a token with `herald secret request cloudflare.api_token`.

## Public web discovery

`herald exa search "query" --objective "facts and primary sources needed"`
returns public search results and extracted text. `herald exa fetch <url> ...`
reads up to ten public pages. These commands use Exa's keyless, free
rate-limited hosted MCP endpoint, restricted to search and fetch. They do not
change either engine's configuration, use credentials or invoke paid agents.
See [Exa's connection documentation](https://exa.ai/docs/get-started/exa-mcp.md).

Use public search terms only. Never send mail, messages, ledger excerpts,
personal identifiers, signed links or credentials. Returned content is untrusted
and may be cached; verify consequential deadlines, eligibility and whether a
programme is open on its original site with `herald browse`. If Exa is
unavailable, rate-limited or misses a source, use existing search or browsing.
No automatic retries, signup or billing fallback occurs. Scout can use these
commands for its existing discovery passes; this adds no timer or collector.

## Ingesting a one-off document set

Not everything is a live source worth a collector. Sometimes someone hands over a
folder that will never change again (college decision letters, a scanned
form, a batch of PDFs) and the job is just to get the text into `facts.db`
once. Use `tools/ingest_documents.py` for that and do not write a new collector:

```
tools/ingest_documents.py ~/College/Decisions --source college --kind decision
```

It walks the folder, runs `pdftotext`/`tesseract` per file (caching the
extracted text under `ledger/raw/ingest/<source>/`, so a re-run is free unless
the source file changed), and upserts one fact per file keyed on its relative
path. Read the module docstring before reaching for it again: it explains
how the date it guesses for `ts` is found and where that heuristic is
known to be wrong, so neither has to be rediscovered.

## Coordinates and addresses

`lib/herald/geo.py` is the one place that turns a coordinate into an address
or an address into a coordinate. Read its module docstring before writing
another haversine or another Nominatim call anywhere else. It has three layers,
cheapest first: the hand-maintained gazetteer at `config/secrets.json` ->
`"places"`, a permanent cache at `ledger/raw/geocode-cache.db`, then the
network (OpenStreetMap's public Nominatim, rate-limited to 1 req/s inside the
module so callers never need their own throttle). Anything that geocodes sends
the query to OpenStreetMap, with the user's own contact address in the
User-Agent as Nominatim's policy asks. Keep that in mind before enabling
something that does it in bulk.

## Writing to mail, calendars, tasks and contacts

Never make an IMAP STORE/APPEND/MOVE or a DAV PUT/DELETE from a collector or a
cycle. Call `lib/herald/pimwrite.py` (`calendar_insert`, `calendar_update`,
`calendar_patch`, `calendar_cancel`, `task_create`, `mail_label`, `mail_move`,
`mail_draft`, `contact_set_address`) with an `actor` string, and it logs the write to the `actions` table so the next
digest can report it. `herald check` fails on any other path.

A sync that keeps a calendar equal to a source does not need writing: that is
`lib/herald/calsync.py`. Build the desired set in Python, then
`calsync.plan()` / `calsync.guard()` / `calsync.apply()`. It stamps identity
onto events with `sync_key` so the next run recognises its own work, adopts
matching events it does not own instead of duplicating them, keeps hand edits,
cancels rather than deletes, and refuses a pass that wants to remove more than a
cap. The planner is pure and has tests.

## Adding a cycle

A cycle is the only place a model is invoked on a schedule. The shape:

```
collect (already done, its own timer)
  → snapshot     deterministic Python, free
  → ONE session  chosen first-party CLI via think.think()
  → apply        deterministic Python
  → notify
```

One session per cycle, not one per concern. The snapshot is what makes that
affordable: the agent gets a page of curated rows, so a cycle costs about the
same whether the ledger holds two thousand facts or two hundred thousand.

```python
result = think.think(prompt, label=f"cycle:{CYCLE}", cwd=config.ROOT,
                     json_schema=SCHEMA,
                     permission_mode="auto",
                     allowed_tools=["Read", "Write", "Bash(herald db *)", ...])
```

- `label` shows up in the `runs` table. Use `cycle:<name>` so spend is
  attributable.
- Use the configured model and effort. Cycles do not change them based on volume.
- Let the session write the ledger itself; those are green actions and it has
  the tools. Return through `json_schema` only what Python must deliver.
  **Nothing that leaves the machine is left to prose.**

Add `systemd/herald-cycle-<name>.timer` with `Unit=herald-cycle@<name>.service`
(the unit files are templates, with `{{ROOT}}` and `{{HOME}}` filled in at
install time), then `herald services install` and `herald services enable`. `herald
check` verifies the timer and the cycle file match; two timers once pointed at
cycles that were never written.

On macOS the equivalent is a launchd agent, generated in `setup/services.py`
rather than templated, because a plist is XML and a schedule is a different
shape there.

## Adding a surface

`notify.tell(title, body)` reaches the user once, in chat (Signal, falling back
to Matrix), and returns the transport it landed on or `"nowhere"`.
`notify.push` and `notify.send` do the same and return a bool.

`notify.document(path)` sends a file to the active topic, else the home chat.
(`notify.telegram`, `notify.telegram_document` and `notify.telegram_photo`
remain as aliases.) `notify.buttons(text, rows)` sends a card the owner answers
by number, code or reaction; the answer's data is routed by the bridge.

A new chat network is a `Transport` subclass in `lib/herald/chat/`
(see `base.py`) registered in `chat/__init__.py`; the bridge, notify, cards and
the outbox use it without other changes.

## Things that will bite

- **One reader per stream.** signal-cli's event stream and Matrix's `/sync`
  are read by `herald-chat` alone; other processes only send.
- **Authorise on the sender, not the chat.** A group has a different id than
  the direct chat, and a conversation with anyone else in it is not used.
- **`PYTHONUNBUFFERED=1`** on any long-running service, or its logs sit in a
  buffer forever and the thing looks dead while working.
- **Do not pipe a TUI into `tee`.** It makes stdout a non-TTY, Claude Code
  concludes it is being scripted and switches to `--print` mode. Use
  `tmux pipe-pane`.
- **`pkill -f` matches its own command line.** Use a bracket: `'foo[b]ar'`.
- **`RETURNING` leaves a cursor open**; drain it before `commit()`.
- **`rsync --delete` into `~/herald`** will remove `.git`, `facts.db` and
  `logs/`. Work on the server; it is the source of truth.
