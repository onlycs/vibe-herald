"""Move the Telegram bridge's tables to the transport-neutral chat tables.

Telegram was replaced by Signal and Matrix (lib/herald/chat/). Its rows keep
their shape under neutral names with `transport = 'telegram'`, so history
(which message belonged to which session, what was sent) survives. Nothing
can be delivered to Telegram any more, so pending outbox rows are kept as
failed and unfinished turns as done, each with the reason.

Topic keys gain the transport prefix: `<chat>:<thread>` becomes
`telegram:<chat>:<thread>`.
"""

DESCRIPTION = "rename telegram_* tables to chat_*; keep their rows under transport 'telegram'"


def _exists(con, table: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (table,)).fetchone() is not None


def apply(con) -> str:
    from herald import db
    # db.connect has normally created the new tables already; make sure.
    start = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS chat_turns")
    end = db.SCHEMA.index("CREATE INDEX IF NOT EXISTS idx_chat_cards_code")
    end = db.SCHEMA.index(";", end) + 1
    for statement in db.SCHEMA[start:end].split(";"):
        if statement.strip():
            con.execute(statement)
    moved = {}
    if _exists(con, "telegram_sessions"):
        moved["sessions"] = con.execute("""
            INSERT OR IGNORE INTO chat_sessions (session_id, topic, engine, model, turns, last_ts, orientation)
            SELECT session_id, 'telegram:' || topic, engine, model, turns, last_ts, orientation
            FROM telegram_sessions""").rowcount
        con.execute("DROP TABLE telegram_sessions")
    if _exists(con, "telegram_messages"):
        moved["messages"] = con.execute("""
            INSERT OR IGNORE INTO chat_messages (transport, conversation, message_id, session_id)
            SELECT 'telegram', CAST(chat_id AS TEXT), CAST(message_id AS TEXT), session_id
            FROM telegram_messages""").rowcount
        con.execute("DROP TABLE telegram_messages")
    if _exists(con, "telegram_outbox"):
        moved["outbox"] = con.execute("""
            INSERT INTO chat_outbox (created_at, transport, conversation, method, params, session_id,
                                     dedupe_key, attempts, next_attempt, state, last_error)
            SELECT created_at, 'telegram',
                   CAST(json_extract(params, '$.chat_id') AS TEXT)
                     || COALESCE(':' || json_extract(params, '$.message_thread_id'), ''),
                   CASE method WHEN 'sendMessage' THEN 'send' ELSE 'edit' END,
                   params, session_id,
                   CASE WHEN dedupe_key IS NULL THEN NULL ELSE 'telegram:' || dedupe_key END,
                   attempts, next_attempt,
                   CASE state WHEN 'pending' THEN 'failed' ELSE state END,
                   CASE state WHEN 'pending' THEN 'Telegram was removed' ELSE last_error END
            FROM telegram_outbox""").rowcount
        con.execute("DROP TABLE telegram_outbox")
    if _exists(con, "telegram_turns"):
        moved["turns"] = con.execute("""
            INSERT OR IGNORE INTO chat_turns (id, topic, payload, snapshot, status, parent_id, session_id,
                                              messages, answer, attempts, error, created_at, updated_at)
            SELECT 'telegram:' || id, 'telegram:' || topic, payload, snapshot,
                   'done', CASE WHEN parent_id IS NULL THEN NULL ELSE 'telegram:' || parent_id END,
                   session_id, messages, answer, attempts,
                   CASE status WHEN 'done' THEN error ELSE 'Telegram was removed' END,
                   created_at, updated_at
            FROM telegram_turns""").rowcount
        con.execute("DROP TABLE telegram_turns")
    if _exists(con, "telegram_log"):
        moved["log"] = con.execute("""
            INSERT INTO chat_log (ts, direction, transport, method, conversation, message_id,
                                  ok, error, text, extra, private)
            SELECT ts, direction, 'telegram', method,
                   CAST(chat_id AS TEXT) || COALESCE(':' || thread_id, ''),
                   CAST(message_id AS TEXT), ok, error, text, extra, private
            FROM telegram_log""").rowcount
        con.execute("DROP TABLE telegram_log")
    if not moved:
        return "no Telegram tables; nothing to move"
    return "moved " + ", ".join(f"{n} {name}" for name, n in moved.items())
