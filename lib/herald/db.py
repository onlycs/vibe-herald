"""The ledger's structured half.

One wide `facts` table with a JSON payload carries every source, because the
sources are heterogeneous and a table per source would mean a migration per
source. Views on top give each source a comfortable shape.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import sqlite3
from typing import Any, Iterable

from . import config, private

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Everything ingested, from every source.
CREATE TABLE IF NOT EXISTS facts (
    id           INTEGER PRIMARY KEY,
    source       TEXT NOT NULL,          -- mail, calendar, and whatever else is connected
    kind         TEXT NOT NULL,          -- email, event, assignment, location, ...
    external_id  TEXT,                   -- the source's own id, for idempotent upsert
    ts           TEXT,                   -- ISO8601, when the thing happened
    title        TEXT,
    body         TEXT,
    data         TEXT,                   -- JSON, source-specific
    ingested_at  TEXT NOT NULL,
    UNIQUE (source, kind, external_id)
);
CREATE INDEX IF NOT EXISTS idx_facts_ts     ON facts (ts DESC);
CREATE INDEX IF NOT EXISTS idx_facts_lookup ON facts (source, kind, ts DESC);
CREATE INDEX IF NOT EXISTS idx_facts_kind_ts ON facts (kind, ts);

-- Every agent invocation, so "what is eating my quota" is a query.
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY,
    ts            TEXT NOT NULL,
    label         TEXT NOT NULL,         -- cycle:dawn, ask, collector:mail, ...
    engine        TEXT NOT NULL,         -- 'claude' or 'codex'
    model         TEXT,
    session_id    TEXT,
    duration_ms   INTEGER,
    cost_usd      REAL,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cache_read    INTEGER,
    cache_write   INTEGER,
    context_tokens INTEGER,             -- size of the *last* prompt in the run
                                         -- (input + cache_read + cache_write of
                                         -- its final message, not summed across
                                         -- the run) -- "how big is the
                                         -- conversation right now", distinct
                                         -- from the summed columns above which
                                         -- answer "what did this run cost"
    num_turns     INTEGER,
    exit_code     INTEGER,
    fell_back     INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    -- Where the wall clock went, which is a different question from what the
    -- run cost. Measured 12 Sep 2026 across 108 transcripts: model time was
    -- 68% of all elapsed time, and a turn averaged 21 model round trips. So
    -- latency is round trips multiplied by per-round-trip model time, and
    -- nothing above can see either. These four can.
    startup_ms    INTEGER,              -- launch until the CLI's init event
    model_ms      INTEGER,              -- summed thinking and generating
    tool_ms       INTEGER,              -- summed tool execution
    round_trips   INTEGER               -- assistant events; the latency driver
);
CREATE INDEX IF NOT EXISTS idx_runs_ts ON runs (ts DESC);

-- One row per phase of a run, so "which tool ate the turn" is a query rather
-- than an afternoon with the transcripts. Written by think.py from the
-- stream-json events it already parses, so it costs no tokens and no extra
-- round trip.
CREATE TABLE IF NOT EXISTS run_phases (
    id      INTEGER PRIMARY KEY,
    run_id  INTEGER NOT NULL,
    seq     INTEGER NOT NULL,           -- order within the run
    kind    TEXT NOT NULL,              -- 'startup' | 'model' | 'tool'
    name    TEXT,                       -- tool name, for kind='tool'
    ms      INTEGER NOT NULL,
    detail  TEXT
);
CREATE INDEX IF NOT EXISTS idx_run_phases_run ON run_phases (run_id, seq);
CREATE INDEX IF NOT EXISTS idx_run_phases_kind ON run_phases (kind, name);

-- Retrieval measurements contain no query, topic name, source text or answers.
CREATE TABLE IF NOT EXISTS retrievals (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    category TEXT NOT NULL,
    elapsed_ms REAL NOT NULL,
    output_bytes INTEGER NOT NULL,
    estimated_tokens INTEGER NOT NULL,
    item_count INTEGER NOT NULL,
    has_more INTEGER NOT NULL,
    turn_key TEXT,
    parent_id INTEGER REFERENCES retrievals(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_retrievals_ts ON retrievals(ts);
CREATE INDEX IF NOT EXISTS idx_retrievals_turn ON retrievals(turn_key,id);

-- Open loops. The thing that makes Herald feel like it is paying attention.
CREATE TABLE IF NOT EXISTS commitments (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL,
    text        TEXT NOT NULL,
    kind        TEXT,                    -- owed | promised | deadline | unanswered
    due         TEXT,
    source_fact INTEGER REFERENCES facts (id) ON DELETE SET NULL,
    status      TEXT NOT NULL DEFAULT 'open',   -- open | done | dropped
    closed_at   TEXT,
    notes       TEXT,
    announced_at TEXT,    -- when the user was first shown it (obligations.py)
    confirmed_at TEXT,    -- last time the user said it is still real
    asked_at     TEXT     -- last "still real?" check
);
CREATE INDEX IF NOT EXISTS idx_commit_open ON commitments (status, due);

-- Dated things that belong on a calendar rather than on a to-do list: quizzes,
-- tests, due dates. lib/herald/deadlines.py keeps the calendar equal to this
-- table. Rows come from calendar feeds (source = the feed, ref = its fact's
-- external_id) or are added by hand (source 'manual').
CREATE TABLE IF NOT EXISTS deadlines (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    ref         TEXT,
    course      TEXT,
    kind        TEXT NOT NULL,             -- quiz | test | due | event
    title       TEXT NOT NULL,
    due         TEXT NOT NULL,             -- a date, or a datetime
    end_at      TEXT,
    notes       TEXT,
    status      TEXT NOT NULL DEFAULT 'live',   -- live | cancelled
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (source, ref)
);
CREATE INDEX IF NOT EXISTS idx_deadlines_due ON deadlines (status, due);

-- Things the user could apply for, go to, or ask about. Separate from facts because
-- an opportunity has a lifecycle -- found, surfaced, acted on, expired -- and a
-- fact does not. The whole point is that something surfaced once and forgotten
-- is the failure this table exists to prevent.
CREATE TABLE IF NOT EXISTS opportunities (
    id          INTEGER PRIMARY KEY,
    found_at    TEXT NOT NULL,
    title       TEXT NOT NULL,
    org         TEXT,
    kind        TEXT,                    -- internship | research | scholarship
                                         -- | hackathon | event | job | other
    deadline    TEXT,
    url         TEXT,
    source_fact INTEGER REFERENCES facts (id) ON DELETE SET NULL,
    fit         TEXT,                    -- why this one, for this person
    score       INTEGER,                 -- 1 (marginal) .. 5 (drop everything)
    status      TEXT NOT NULL DEFAULT 'new',
                                         -- new | surfaced | interested
                                         -- | applied | passed | expired
    notified_at TEXT,
    notes       TEXT,
    watch_url   TEXT,                    -- a page to recheck until this opens
    watch_for   TEXT,                    -- regex that means it is open; see watch.py
    watch_hash  TEXT,
    watch_checked TEXT,
    watch_hit   TEXT,                    -- the excerpt that first matched watch_for
    watch_error TEXT,
    UNIQUE (title, org)
);
CREATE INDEX IF NOT EXISTS idx_opp_live ON opportunities (status, deadline);

-- One row per job application Herald fills (lib/herald/apply.py). Submitting
-- is the person's; status moves to submitted or rejected from their mail.
CREATE TABLE IF NOT EXISTS applications (
    id             INTEGER PRIMARY KEY,
    url            TEXT NOT NULL UNIQUE,
    company        TEXT,
    title          TEXT,
    ats            TEXT,                 -- workday | greenhouse | ashby | lever | ...
    status         TEXT NOT NULL DEFAULT 'filling',
                                         -- filling | filled | submitted | rejected
                                         -- | closed | withdrawn
    opportunity_id INTEGER REFERENCES opportunities (id) ON DELETE SET NULL,
    pending        TEXT,                 -- JSON: questions with no answer yet
    answers        TEXT,                 -- JSON: answers for this application only
    account        TEXT,                 -- host whose account it uses, if any
    created_at     TEXT NOT NULL,
    filled_at      TEXT,
    submitted_at   TEXT,
    notes          TEXT
);

-- What the digest has already told the user.
-- Browser ownership and checkpoints survive agent and browser restarts.
CREATE TABLE IF NOT EXISTS browser_workspaces (
    id TEXT PRIMARY KEY, slot INTEGER NOT NULL UNIQUE, state TEXT NOT NULL,
    created_at TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
    browser_id TEXT, human_until REAL, last_error TEXT
);
CREATE TABLE IF NOT EXISTS application_browser (
    app_id INTEGER PRIMARY KEY REFERENCES applications(id),
    workspace TEXT NOT NULL REFERENCES browser_workspaces(id),
    tab TEXT, generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS application_checkpoints (
    id INTEGER PRIMARY KEY, app_id INTEGER NOT NULL REFERENCES applications(id),
    ts TEXT NOT NULL, workspace TEXT NOT NULL, generation INTEGER NOT NULL,
    stage TEXT NOT NULL, payload TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_application_checkpoint ON application_checkpoints(app_id, id DESC);
CREATE TABLE IF NOT EXISTS application_attempts (
    app_id INTEGER PRIMARY KEY REFERENCES applications(id), fingerprint TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS application_review_groups (
    id TEXT PRIMARY KEY, workspace TEXT NOT NULL REFERENCES browser_workspaces(id),
    created_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'review'
);
CREATE TABLE IF NOT EXISTS application_review_members (
    group_id TEXT NOT NULL REFERENCES application_review_groups(id),
    app_id INTEGER NOT NULL REFERENCES applications(id), PRIMARY KEY(group_id, app_id)
);
-- The application as data (lib/herald/packets.py): questions, approved
-- answers and where each came from. Reviewed before any form is filled.
CREATE TABLE IF NOT EXISTS application_packets (
    app_id      INTEGER PRIMARY KEY REFERENCES applications(id),
    state       TEXT NOT NULL DEFAULT 'draft',
    source      TEXT,                 -- api | checkpoint | none
    questions   TEXT,                 -- JSON list
    blockers    TEXT,                 -- JSON list of plain sentences
    priority    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    approved_at TEXT,
    filled_at   TEXT
);

--
-- A briefing is supposed to tell them what the user does not know. Without this, every
-- morning re-reports the same exam three weeks running because it is still on
-- the calendar -- which is how a digest stops being read. A thing is new until
-- it has been in a digest once; after that it is context, and only earns a line
-- again if it changed or is about to happen.
CREATE TABLE IF NOT EXISTS reported (
    ref            TEXT PRIMARY KEY,   -- "calendar:<id>", "commitment:12", "opp:7"
    kind           TEXT NOT NULL,
    first_reported TEXT NOT NULL,
    last_reported  TEXT NOT NULL,
    times          INTEGER NOT NULL DEFAULT 1
);

-- Per-collector bookkeeping: cursors and failure streaks.
CREATE TABLE IF NOT EXISTS collector_state (
    collector            TEXT PRIMARY KEY,
    last_run             TEXT,
    last_ok              TEXT,
    cursor               TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    last_complete        TEXT,
    sync_status          TEXT NOT NULL DEFAULT 'unknown',
    pending_retries      INTEGER NOT NULL DEFAULT 0,
    coverage             TEXT
);

-- What Herald sent you, so it can tell whether it is being noisy.
CREATE TABLE IF NOT EXISTS notifications (
    id       INTEGER PRIMARY KEY,
    ts       TEXT NOT NULL,
    channel  TEXT NOT NULL,
    priority TEXT,
    title    TEXT,
    body     TEXT,
    ok       INTEGER
);
CREATE INDEX IF NOT EXISTS idx_notif_ts ON notifications (ts DESC);

-- Chat requests journaled before the transport is acknowledged, so an
-- interrupted turn resumes after a restart (lib/herald/chat/turns.py).
-- Private conversations never enter this table.
CREATE TABLE IF NOT EXISTS chat_turns (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    payload TEXT NOT NULL,
    snapshot TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    parent_id TEXT,
    session_id TEXT,
    messages TEXT NOT NULL DEFAULT '[]',
    answer TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_turns_pending ON chat_turns(status,created_at);

-- Completed replies and terminal progress edits awaiting delivery
-- (lib/herald/chat/outbox.py). `method` is send or edit, `params` holds the
-- Markdown text and, for an edit, the message id.
CREATE TABLE IF NOT EXISTS chat_outbox (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    transport TEXT NOT NULL,
    conversation TEXT NOT NULL,
    method TEXT NOT NULL,
    params TEXT NOT NULL,
    session_id TEXT,
    dedupe_key TEXT UNIQUE,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'pending',
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_outbox_due
    ON chat_outbox (state, next_attempt, id);

-- What was sent to each chat network and what arrived, with the network's
-- answer (lib/herald/chat/log.py). A private topic's rows carry no text.
CREATE TABLE IF NOT EXISTS chat_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    direction TEXT NOT NULL,
    transport TEXT NOT NULL,
    method TEXT NOT NULL,
    conversation TEXT,
    message_id TEXT,
    ok INTEGER,
    error TEXT,
    text TEXT,
    extra TEXT,
    private INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_chat_log_ts ON chat_log (ts);
CREATE INDEX IF NOT EXISTS idx_chat_log_message ON chat_log (transport, conversation, message_id);

-- Work handed to the dev and homelab agent sessions (lib/herald/devwork.py,
-- `herald agent`). One row per approved prompt: a request (dev.request,
-- homelab.request) or a follow-up into a session (agent.followup); `id` is its
-- approval. Rows wait as queued while their target is busy and run one at a
-- time per target, oldest first. The chat bridge (the only process with the
-- OpenCode password) runs them and keeps state, activity, the transcript tail
-- and the full report here; `herald agent` reads it from any process.
CREATE TABLE IF NOT EXISTS agent_runs (
    id            INTEGER PRIMARY KEY,   -- the approval id
    target        TEXT NOT NULL,         -- dev | homelab
    kind          TEXT NOT NULL,         -- request | followup
    parent        INTEGER,               -- a follow-up: the run whose session it continues
    session_id    TEXT,                  -- the OpenCode session, once known
    new_session   INTEGER NOT NULL DEFAULT 0,
    text          TEXT NOT NULL,         -- the prompt, as approved
    asker         TEXT,
    topic         TEXT,                  -- the chat topic it came from
    card_message  TEXT,
    state         TEXT NOT NULL,         -- queued, running, done, failed, interrupted, cancelled
    queued_at     REAL NOT NULL,
    started_at    REAL,
    finished_at   REAL,
    last_activity REAL,
    first_message TEXT,                  -- the prompt's message id in the session
    report        TEXT,                  -- the whole final reply
    error         TEXT,
    tail          TEXT,                  -- the transcript's end, rendered
    interrupt_at  REAL,                  -- `herald agent interrupt` asked
    interrupt_by  TEXT,
    interrupt_done REAL,                 -- the bridge sent the abort
    cancel_by     TEXT,
    token         TEXT,                  -- approval token (lib/herald/agenttoken.py), minted at the 👍
    token_expiry  REAL
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_state ON agent_runs (target, state, queued_at);

-- Read-only questions to a write session (`herald agent ask`): each is answered
-- by a one-way fork of the session, with write tools denied and a shell
-- allowlist; nothing goes back to the session. No tap.
CREATE TABLE IF NOT EXISTS agent_asks (
    id            INTEGER PRIMARY KEY,
    target        TEXT NOT NULL,         -- dev | homelab
    session_id    TEXT,                  -- the write session forked (NULL: its latest)
    question      TEXT NOT NULL,
    asker         TEXT,
    state         TEXT NOT NULL,         -- queued, running, done, failed
    created_at    REAL NOT NULL,
    started_at    REAL,
    finished_at   REAL,
    fork_id       TEXT,                  -- the fork that answered (deleted after)
    answer        TEXT,
    error         TEXT,
    tail          TEXT
);

-- Small transport state that must survive restarts: a Matrix sync token, the
-- last Signal event id, the owner's home room, topic names.
CREATE TABLE IF NOT EXISTS chat_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at REAL
);

-- Messages that ask for an answer without buttons (lib/herald/chat/cards.py):
-- approvals, questions, pickers. Each has a short code (A7, Q3, M12) the owner
-- quotes, replies with, or reacts to. `options` is [[label, data], ...],
-- `data` is the routing string the bridge dispatches on. Consumed once.
CREATE TABLE IF NOT EXISTS chat_cards (
    id INTEGER PRIMARY KEY,
    code TEXT,
    kind TEXT NOT NULL,
    transport TEXT NOT NULL,
    conversation TEXT NOT NULL,
    message_id TEXT,
    text TEXT,
    options TEXT NOT NULL DEFAULT '[]',
    yes TEXT,
    no TEXT,
    free_text INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL,
    consumed_by TEXT,
    choice TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_cards_message ON chat_cards (transport, conversation, message_id);
CREATE INDEX IF NOT EXISTS idx_chat_cards_code ON chat_cards (code);

-- Every write Herald makes outside its own ledger: a calendar event, a task,
-- a label, a draft. CLAUDE.md's amber tier says such an action is "never
-- silent -- every amber action appears in the journal and the next digest",
-- and a rule like that is only real if the writes are recorded somewhere the
-- digest can read. `lib/herald/pimwrite.py` is the only module that writes to
-- the mailbox, calendars, tasks and contacts and it logs here on every call; the dawn snapshot lists whatever has
-- accumulated since the last digest. `reported_at` is set once a digest has
-- carried it, so the same action is never reported twice.
CREATE TABLE IF NOT EXISTS actions (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,          -- collector:campus_calendar, cycle:scout, chat, ...
    tier        TEXT NOT NULL,          -- green | amber | red
    kind        TEXT NOT NULL,          -- calendar.create, task.create, mail.label, ...
    target      TEXT,                   -- the thing acted on: calendar name, list, message id
    summary     TEXT NOT NULL,          -- one line a human can read
    ref         TEXT,                   -- id of what was written, for undo
    reported_at TEXT,
    -- The tap that authorised a red action. NULL for green and amber, and
    -- pimwrite/red.py refuse to write a red row without one, so a red action in
    -- this table either points at an approval the user granted or does not
    -- exist.
    approval_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_actions_unreported ON actions (reported_at, ts);

-- Red-tier actions waiting on a human. CLAUDE.md's red tier -- anything
-- another person sees, anything irreversible -- is enforced by a rule in a
-- prompt, which is exactly as strong as the session reading it. This table is
-- the mechanism for the cases where that is not strong enough: the actor
-- writes what it wants to do, a person taps yes or no somewhere Herald cannot
-- reach on its own, and only then does the actor carry it out. The waiting
-- process is the one that acts; the surface that collects the answer only
-- records it, so nothing can approve itself.
CREATE TABLE IF NOT EXISTS study_sets (
    id        INTEGER PRIMARY KEY,
    created   TEXT NOT NULL,
    chat_id   TEXT NOT NULL,          -- the chat topic key, "<transport>:<conversation>"
    thread_id INTEGER,                -- unused since chat topics carry no thread
    title     TEXT,
    area      TEXT,
    spec      TEXT NOT NULL,          -- the whole set as a session wrote it
    state     TEXT NOT NULL,          -- active | done | abandoned
    pos       INTEGER NOT NULL DEFAULT 0,
    awaiting  TEXT,                   -- answer | rating | NULL
    finished  TEXT,
    summary   TEXT
);

CREATE TABLE IF NOT EXISTS study_answers (
    set_id  INTEGER NOT NULL,
    idx     INTEGER NOT NULL,
    ts      TEXT NOT NULL,
    answer  TEXT,
    correct INTEGER,                  -- deterministic check; NULL for open items
    rating  TEXT,                     -- their own: got it | partial | missed | skipped
    PRIMARY KEY (set_id, idx)
);

-- Which session each chat message came from, so replying to an old message
-- can resume the conversation it was part of. See chat/sessions.py.
CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id  TEXT PRIMARY KEY,
    topic       TEXT NOT NULL,          -- "<transport>:<conversation>"
    engine      TEXT,                   -- a transcript resumes only on its own engine
    model       TEXT,
    turns       INTEGER NOT NULL DEFAULT 0,
    last_ts     REAL,
    orientation TEXT                    -- the card its system prompt was built with
);

CREATE TABLE IF NOT EXISTS chat_messages (
    transport    TEXT NOT NULL,
    conversation TEXT NOT NULL,
    message_id   TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    PRIMARY KEY (transport, conversation, message_id)
);

CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,          -- who is asking: session, cycle, tool
    kind        TEXT NOT NULL,          -- imessage.send, mail.send, ...
    target      TEXT,                   -- who or what it acts on
    summary     TEXT NOT NULL,          -- exactly what will happen, in one line
    payload     TEXT,                   -- JSON the actor needs to carry it out
    state       TEXT NOT NULL,          -- pending | approved | denied | expired | done
    decided_at  TEXT,
    decided_by  TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_pending ON approvals (state, ts);

CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    question TEXT NOT NULL,
    options TEXT NOT NULL,
    chat_id TEXT NOT NULL,          -- the chat topic key the question was shown in
    thread_id INTEGER,              -- unused since chat topics carry no thread
    message_id TEXT,                -- the card's message id in that conversation
    approval_id INTEGER,
    wake INTEGER NOT NULL DEFAULT 1,
    expires_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    answer TEXT,
    answered_at TEXT,
    answered_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_questions_message ON questions (chat_id, message_id);
"""


def now() -> str:
    return dt.datetime.now(config.tz()).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    if private.active():
        # A private session reads the ledger and can change none of it. The
        # sandbox already mounts the file read-only; opening it that way as
        # well turns every write in every caller into one plain error, and
        # skips the schema and migration statements below, which are writes.
        #
        # A WAL database can be opened read-only where nothing can be created
        # only while its -wal and -shm files exist, which is while some other
        # process has it open. When none does, SQLite has checkpointed and
        # removed them, the main file is the whole database, and `immutable`
        # reads it as it stands.
        for flags in ("mode=ro", "immutable=1"):
            con = sqlite3.connect(f"file:{config.DB_PATH}?{flags}", uri=True, timeout=30)
            try:
                con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            except sqlite3.OperationalError:
                con.close()
                continue
            break
        else:
            raise sqlite3.OperationalError("facts.db could not be opened read-only")
        con.row_factory = sqlite3.Row
        return con
    config.ensure_dirs()
    con = sqlite3.connect(config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    _migrate(con)
    return con


# Always reach for this, never bare `with connect() as con:`. A `with` block on
# a sqlite3.Connection commits the transaction -- it does *not* close the
# connection, and the connection sits in a reference cycle (its statement
# cache), so refcounting never reclaims it either; only a sporadic gen-2 GC
# pass does. In a short-lived collector that is invisible. In a daemon it is
# fatal: the old Telegram bridge checkpointed once per 50s poll, leaked one connection
# (two fds, counting the WAL) each time, and hit the 1024-fd limit after ~7
# hours -- going deaf while systemd still showed it green.
# 8 Sep 2026.
@contextlib.contextmanager
def session():
    """A connection that commits on a clean exit and always closes."""
    con = connect()
    try:
        with con:
            yield con
    finally:
        con.close()


# `CREATE TABLE IF NOT EXISTS` above only ever creates a table once -- it does
# nothing for a column added later to a table that already exists on disk.
# This is the first time that has come up (`runs.context_tokens`, 7 Sep 2026),
# so the pattern going forward: add the column to SCHEMA for a fresh database,
# and add one `_add_column_if_missing` call here for every database that
# already exists. SQLite has no "ADD COLUMN IF NOT EXISTS", so check first.
def _add_column_if_missing(con: sqlite3.Connection, table: str, column: str,
                           coltype: str) -> None:
    cols = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def _migrate(con: sqlite3.Connection) -> None:
    _add_column_if_missing(con, "runs", "context_tokens", "INTEGER")
    for col in ("startup_ms", "model_ms", "tool_ms", "round_trips"):
        _add_column_if_missing(con, "runs", col, "INTEGER")
    _add_column_if_missing(con, "actions", "approval_id", "INTEGER")
    _add_column_if_missing(con, "agent_runs", "token", "TEXT")
    _add_column_if_missing(con, "agent_runs", "token_expiry", "REAL")
    for col in ("announced_at", "confirmed_at", "asked_at"):
        _add_column_if_missing(con, "commitments", col, "TEXT")
    for col in ("watch_url", "watch_for", "watch_hash", "watch_checked",
                "watch_hit", "watch_error"):
        _add_column_if_missing(con, "opportunities", col, "TEXT")
    for col, typ in (("last_complete", "TEXT"),
                     ("sync_status", "TEXT NOT NULL DEFAULT 'unknown'"),
                     ("pending_retries", "INTEGER NOT NULL DEFAULT 0"),
                     ("coverage", "TEXT")):
        _add_column_if_missing(con, "collector_state", col, typ)
    con.commit()
    from . import changes
    changes.install(con)


def _one(cur: sqlite3.Cursor):
    """Drain and close a RETURNING cursor, yielding its single value.

    sqlite3 treats a RETURNING cursor as a statement still in progress until it
    is exhausted. Committing before that raises "SQL statements in progress",
    which is a confusing way to discover you forgot to drain it.
    """
    rows = cur.fetchall()
    cur.close()
    return rows[0][0] if rows else None


def put_fact(con: sqlite3.Connection, source: str, kind: str, *,
             external_id: str | None = None, ts: str | None = None,
             title: str | None = None, body: str | None = None,
             data: Any = None) -> int:
    """Insert or update one fact. Returns its row id.

    Upserting on (source, kind, external_id) means a collector can re-read its
    whole window on every run without creating duplicates, which is much simpler
    to get right than incremental cursors.
    """
    payload = json.dumps(data, default=str, sort_keys=True) if data is not None else None
    cur = con.execute(
        """
        INSERT INTO facts (source, kind, external_id, ts, title, body, data, ingested_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, kind, external_id) DO UPDATE SET
            ts = excluded.ts, title = excluded.title, body = excluded.body,
            data = excluded.data, ingested_at = excluded.ingested_at
        RETURNING id
        """,
        (source, kind, external_id, ts, title, body, payload, now()),
    )
    return _one(cur)


def record_action(con: sqlite3.Connection, *, actor: str, tier: str, kind: str,
                  summary: str, target: str | None = None,
                  ref: str | None = None,
                  approval_id: int | None = None) -> int:
    """Log one write that happened outside the ledger. See the actions table.

    Refuses rather than records a bad row. The tier used to be a free-text label
    nobody checked, so a caller could file a red action as green and the digest
    would report it as routine. A red row must now name the approval that
    allowed it, and that approval must actually have been granted.
    """
    from . import policy  # local: policy imports nothing from here, keep it so

    policy.validate_tier(tier)
    if tier == policy.RED:
        if approval_id is None:
            raise PermissionError(
                f"refusing to record red action {kind!r} without an approval id")
        row = con.execute("SELECT state, kind FROM approvals WHERE id = ?",
                          (approval_id,)).fetchone()
        if row is None or row[0] not in ("approved", "done"):
            raise PermissionError(
                f"approval {approval_id} is not granted "
                f"({row[0] if row else 'missing'}); red action {kind!r} not recorded")
    cur = con.execute(
        """
        INSERT INTO actions (ts, actor, tier, kind, target, summary, ref, approval_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
        """,
        (now(), actor, tier, kind, target, summary, ref, approval_id),
    )
    return _one(cur)


def unreported_actions(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Amber actions no digest has carried yet, oldest first."""
    return con.execute(
        "SELECT * FROM actions WHERE reported_at IS NULL ORDER BY ts"
    ).fetchall()


def mark_actions_reported(con: sqlite3.Connection, ids) -> None:
    ids = list(ids)
    if not ids:
        return
    con.executemany("UPDATE actions SET reported_at = ? WHERE id = ?",
                    [(now(), i) for i in ids])
    con.commit()


def already_reported(con: sqlite3.Connection) -> set[str]:
    """Everything the digest has mentioned at least once."""
    return {r[0] for r in con.execute("SELECT ref FROM reported")}


def mark_reported(con: sqlite3.Connection, refs) -> None:
    now_ = now()
    con.executemany("""
        INSERT INTO reported (ref, kind, first_reported, last_reported, times)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT (ref) DO UPDATE SET
            last_reported = excluded.last_reported, times = reported.times + 1
    """, [(ref, ref.split(":", 1)[0], now_, now_) for ref in refs])
    con.commit()


def replace_facts(con: sqlite3.Connection, source: str, kind: str,
                  rows: Iterable[dict]) -> None:
    """Reconcile a complete derived snapshot without revising identical rows.

    Only an authoritative complete snapshot may remove absent rows. Failed or
    partial listings must preserve their previous snapshot instead.
    """
    rows = list(rows)
    wanted = [r.get('external_id') for r in rows]
    if None in wanted or len(set(wanted)) != len(wanted):
        raise ValueError('snapshot rows require unique external_id values')
    existing = {r['external_id']: r['id'] for r in con.execute(
        'SELECT id,external_id FROM facts WHERE source=? AND kind=?', (source, kind))}
    for row in rows:
        put_fact(con, source, kind, **row)
    wanted = set(wanted)
    con.executemany('DELETE FROM facts WHERE id=?',
                    [(fid,) for key, fid in existing.items() if key not in wanted])


def clear(con: sqlite3.Connection, source: str, kind: str) -> int:
    """Drop every fact of one (source, kind). Returns how many went.

    For DERIVED facts only. Source facts — a mail message, a calendar event —
    are immutable history and get upserted. Derived facts are a conclusion the
    collector reached about the source data ("this thread is waiting on the user"),
    and a conclusion that stops being recomputed silently becomes a lie: the row
    keeps asserting yesterday's answer forever because nothing ever revisits it.

    So: upsert what happened, rebuild what it means.
    """
    cur = con.execute("DELETE FROM facts WHERE source = ? AND kind = ?", (source, kind))
    return cur.rowcount


def record_run(con: sqlite3.Connection, **fields) -> int:
    # `fell_back` is deliberately not here. It is NOT NULL DEFAULT 0 and existed
    # for the Codex fallback, which was removed on 9 September 2026; listing it
    # meant inserting NULL into it on every run, which failed the constraint and
    # silently cost every run its row -- silently because _record swallows its
    # own errors on purpose, since losing a spend line is better than losing a
    # finished answer. The column stays for the rows that already have it.
    cols = ("label", "engine", "model", "session_id", "duration_ms", "cost_usd",
            "input_tokens", "output_tokens", "cache_read", "cache_write",
            "context_tokens", "num_turns", "exit_code", "error",
            "startup_ms", "model_ms", "tool_ms", "round_trips")
    vals = [fields.get(c) for c in cols]
    cur = con.execute(
        f"INSERT INTO runs (ts, {', '.join(cols)}) VALUES (?{', ?' * len(cols)}) RETURNING id",
        [now(), *vals],
    )
    row_id = _one(cur)
    con.commit()
    return row_id


def record_phases(con: sqlite3.Connection, run_id: int,
                  phases: list[dict]) -> None:
    """Store a run's phase timeline.

    Best-effort on purpose, like `record_run`: a lost timing row is better than
    a lost answer, so a caller that fails here keeps going.
    """
    if not run_id or not phases:
        return
    con.executemany(
        "INSERT INTO run_phases (run_id, seq, kind, name, ms, detail) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(run_id, i, p["kind"], p.get("name"), int(p["ms"]),
          (p.get("detail") or None))
         for i, p in enumerate(phases)],
    )
    con.commit()


def mark_collector(con: sqlite3.Connection, name: str, ok: bool,
                   cursor: str | None = None, error: str | None = None, *,
                   partial: bool = False, pending: int = 0,
                   coverage: dict | None = None) -> None:
    t = now()
    if ok:
        con.execute(
            """
            INSERT INTO collector_state (collector, last_run, last_ok, cursor,
                                         consecutive_failures, last_error)
            VALUES (?, ?, ?, ?, 0, NULL)
            ON CONFLICT (collector) DO UPDATE SET
                last_run = excluded.last_run, last_ok = excluded.last_ok,
                cursor = COALESCE(excluded.cursor, collector_state.cursor),
                consecutive_failures = 0, last_error = NULL
            """,
            (name, t, t, cursor),
        )
    else:
        con.execute(
            """
            INSERT INTO collector_state (collector, last_run, consecutive_failures, last_error)
            VALUES (?, ?, 1, ?)
            ON CONFLICT (collector) DO UPDATE SET
                last_run = excluded.last_run,
                consecutive_failures = collector_state.consecutive_failures + 1,
                last_error = excluded.last_error
            """,
            (name, t, error),
        )
    status = "partial" if partial else "complete" if ok else "failed"
    con.execute("UPDATE collector_state SET sync_status=?, pending_retries=?, "
                "last_complete=CASE WHEN ?='complete' THEN ? ELSE last_complete END, "
                "coverage=COALESCE(?,coverage), "
                "last_error=CASE WHEN ?='partial' THEN ? ELSE last_error END "
                "WHERE collector=?",
                (status, pending, status, t,
                 json.dumps(coverage, sort_keys=True) if coverage is not None else None,
                 status, error, name))
    con.commit()


def query(sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
    with session() as con:
        return con.execute(sql, tuple(params)).fetchall()
