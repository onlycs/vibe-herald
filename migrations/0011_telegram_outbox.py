"""Add delivery storage without changing existing replies or topic state."""

DESCRIPTION = "add a durable Telegram reply outbox; preserve all existing topic state"


def apply(con) -> str:
    # Superseded: the Telegram outbox became `chat_outbox` (migration 0014),
    # which db.connect creates on every install. Kept so the recorded history
    # of an install that ran it still names a file.
    return "superseded by the chat outbox; nothing to do"
