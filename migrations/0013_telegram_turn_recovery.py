"""Preserve existing sessions while adding a journal for unfinished turns."""

DESCRIPTION = 'add durable Telegram requests and early native-session checkpoints'


def apply(con) -> str:
    # Superseded: the turn journal became `chat_turns` (migration 0014),
    # which db.connect creates on every install.
    return 'superseded by the chat turn journal; nothing to do'
