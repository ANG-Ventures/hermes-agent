"""The rows a busy queue wrote when it accepted a prompt that then never ran."""

from __future__ import annotations

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import _sql_json_extract
from persistence.sqlite.conversation._store.sql_common import QUEUED_PROMPT_METADATA_KEY


def _retire_undrained_queue_rows_conn(conn, session_id: str) -> int:
    """The still-marked == never-drained accept-row UPDATE (#125577), on a caller's connection."""
    return conn.execute(
        "UPDATE messages SET active = 0 "
        "WHERE session_id = ? AND role = 'user' AND active = 1 "
        f"AND COALESCE({_sql_json_extract('display_metadata', '$.' + QUEUED_PROMPT_METADATA_KEY)}, 0) = 1",
        (session_id,),
    ).rowcount


def retire_undrained_queue_rows(holder: StoreHolder, session_id: str) -> int:
    """Deactivate busy-queue accept rows that never drained (#125577): a restart discarded the
    in-memory queue, so nothing re-placed/deactivated the row written at accept time and
    alternation repair would glue the never-run prompt into the previous turn's user message.
    The drain's replacement row carries no marker, so still-marked == never drained; a
    dispatched-then-interrupted turn's row is never marked (its discard is handled in-process,
    #123532). Deactivated, never deleted — the row stays as history.

    Split out of :meth:`reopen_session` so the read-only mount paths (#85303: resume,
    lazy watch, hydration) can retire stale accept rows WITHOUT clearing ``ended_at`` —
    after a restart the marked row would otherwise stay active and visible on every
    mount until the next send. Idempotent; returns the number of rows retired.
    """
    return holder._execute_write(
        lambda conn: _retire_undrained_queue_rows_conn(conn, session_id))
