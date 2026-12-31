"""Bounded retry for replay-safe transcript reads during session resume."""

import time
from typing import Callable, TypeVar

from persistence import StoreContention
from persistence.conversation.messages import ConversationRequest
from session_rules.origin import reader_batch

_T = TypeVar("_T")


def read_with_retry(read: Callable[[], _T]) -> _T:
    """Retry only store contention, never agent construction or permanent read failures.

    Transcript reads may retire stale queue rows or repair alternation. Both are idempotent,
    so a writer that finishes just after its patience expires must not strand the resume.
    Each store operation already waits out its own write patience (20 s), so one more attempt
    covers a holder that releases just after it; a third would only finish after the clients'
    30 s request timeout.
    """
    try:
        return read()
    except StoreContention:
        time.sleep(0.25)
    return read()


def model_history(messages) -> list:
    """Stored rows as live MODEL history. A resumed high-risk confirmation carries no timestamp here: the resume
    canonicalization would rewrite the live row, and a later edit would archive it as changed. The turn ages the
    request copy from the stored time instead (``_replay_row_timestamps``)."""
    from agent.replay_cleanup import is_dangerous_confirmation

    rows = [m.as_openai_message() for m in messages]
    for row in rows:
        if (row.get("role") == "user" and row.get("_row_id") is not None
                and is_dangerous_confirmation(row.get("content"))):
            row.pop("timestamp", None)
    return rows


def child_history(persistence, target: str, *, repair: bool, home=None) -> list:
    """The child's OWN conversation (no ancestors), row ids included. *home*: the named profile it belongs to."""
    with reader_batch(home):
        messages = persistence.messages.read_conversation(
            target, ConversationRequest(repair_alternation=repair, include_row_ids=True))
    return model_history(messages) if repair else [m.as_openai_message() for m in messages]


def resume_with_prefix(persistence, target: str) -> tuple[list, list, list]:
    """Use a combined read when supported, otherwise fetch the prefix separately."""
    messages = persistence.messages
    read = getattr(messages, "read_resume_with_prefix", None)
    resume = read(target) if read is not None else messages.read_resume_conversations(target)
    prefix = getattr(resume, "ancestor_prefix", None)
    if prefix is None:
        prefix = persistence.lineage.ancestor_display_prefix(target)
    return (model_history(resume.model), [m.as_openai_message() for m in resume.display],
            [m.as_openai_message() for m in prefix])


def read_history(persistence, target: str, *, omit_messages: bool, home=None) -> tuple[list, list, list]:
    """Retire abandoned queue rows on ``persistence``, then restore the model/display projections and the ancestor
    display prefix (model-fed history drops a dangling tool-call tail; display keeps it) as one retryable read. The
    restore reads through ``open_long_read``, so a large transcript never queues on the store's writer mutex; it
    sees the retirement, which commits before its reader opens. *home*: the named profile the chat belongs to."""
    from persistence_assembly import open_long_read

    def read():
        persistence.sessions.retire_undrained_queue_rows(target)
        with open_long_read(persistence) as reader, reader_batch(home):
            if omit_messages:
                return child_history(reader, target, repair=True), [], []
            return resume_with_prefix(reader, target)
    return read_with_retry(read)
