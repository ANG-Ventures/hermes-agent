"""A new session together with its transcript, written in short writes: the API's fork of a chat.

Indexing one message costs about 1.5 ms, so 4,000 of them in one write kept every other writer out for seconds. The
messages go in first, a step at a time, under the mark of a deleted chat (``deleted_rows``): no list, search or read
finds them and the id is taken. The last step writes the ``sessions`` row and takes the mark back, so the session is
there whole or not at all.

A claim beside the mark (``COPY_CLAIM_PREFIX``) says until when the rows are being written; each step renews it. Once it
has run out (the process was killed) the rows are a deleted chat's, and any process's next tick takes them out. The claim
also names the parent: when that is deleted or loses messages meanwhile, those rows go after the copy has ended.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from persistence.core.errors import AuthorityRefusal, Conflict, StoreContention
from persistence.sqlite._last_active import _recompute_effective_last_active_for_session
from persistence.sqlite._schema import _index_healed_rows_for_trigram
from persistence.sqlite._schema_ddl import COPY_CLAIM_PREFIX, DELETED_ROWS_PREFIX, FTS_TRIGRAM_EXCLUDED_SOURCES
from session_rules.checkpoints import newest_checkpoint_carrier, without_checkpoints
from session_rules.turns import stamp_message_uid

from .deleted_rows import STEP_S, drop_rows_set_aside, trigram_needs_session
from .messages import _execute_transcript_write, _insert_message_rows, _stamp_tool_call_uids
from .messages_sql import _SET_COUNTERS_SQL, _TIMESTAMP_EPS, _coerce_timestamp, _parse_tool_calls, _tool_calls_count
from .retirement import create_conflict, retired_in
from .uid_carry import _new_occurrence_slot
from .worker_lifecycle import insert_session_row_in_transaction

__all__ = ["create_session_with_messages", "parent_rows_kept"]

logger = logging.getLogger("hermes_state")

#: Seconds a claim holds after a step. More than a step waits for the write lock (``StoreHolder._WRITE_PATIENCE_S``).
CLAIM_S = 120.0
#: Messages one step takes at most, however fast they go.
_STEP_ROWS = 256


def _prepare(messages: list[dict[str, Any]]) -> int:
    """What one insert of all *messages* would settle across them, off the write lock: times, uids, and that only the
    newest native checkpoint is kept -> their tool calls."""
    now, tool_calls, calls_seen = time.time(), 0, {}
    for msg in messages:
        msg["timestamp"] = _coerce_timestamp(msg.get("timestamp"), now)
        now = max(now, msg["timestamp"]) + _TIMESTAMP_EPS
        stamp_message_uid(msg)
        calls = _parse_tool_calls(msg.get("tool_calls"))
        _stamp_tool_call_uids(msg, calls, calls_seen)
        tool_calls += _tool_calls_count(calls)
    for msg in messages[:max(0, newest_checkpoint_carrier(messages, "codex_reasoning_items"))]:
        if (kept := without_checkpoints(msg.get("codex_reasoning_items"))) is not None:
            msg["codex_reasoning_items"] = kept or None
    return tool_calls


class _Copy:
    """One session on its way in: how many of its messages are written, and the claim the last commit left."""

    def __init__(self, holder, messages: list[dict[str, Any]], row: dict[str, Any]) -> None:
        self.holder, self.messages, self.row = holder, messages, row
        self.session_id: str = row["session_id"]
        self.tool_calls = _prepare(messages)
        self.in_trigram = (row["source"] not in FTS_TRIGRAM_EXCLUDED_SOURCES
                           and (row.get("model_config") or {}).get("_delegate_from") is None)
        self.written = 0
        self.claim: Optional[str] = None
        # The caller's, until a step finds the parent and reads its own.
        self.parents_place = {key: row.pop(key, None) for key in ("cwd", "git_repo_root")} if row.get("parent_session_id") else {}

    def step(self, conn) -> tuple[int, Optional[str]]:
        """Write messages for ``STEP_S`` seconds, and the session after the last one -> what the commit makes true."""
        deadline = time.monotonic() + STEP_S
        self._hold_id(conn)
        if (place := conn.execute("SELECT cwd, git_repo_root FROM sessions WHERE id=?", (self.row.get("parent_session_id"),)).fetchone()) is not None:
            self.parents_place = {"cwd": place[0], "git_repo_root": place[1]}
        by_hand = self.in_trigram and trigram_needs_session(conn, "insert")
        at = self.written
        end = min(len(self.messages), at + _STEP_ROWS)
        while at < end:
            msg = self.messages[at]
            _insert_message_rows(self.holder, conn, self.session_id, [msg], prune_checkpoints=False, seed_tail=False)
            _new_occurrence_slot(conn, msg["_row_id"])
            if by_hand:
                conn.execute("INSERT INTO messages_fts_trigram(rowid, content, tool_name) "
                             "SELECT id, content, tool_name FROM messages WHERE id=? AND role <> 'tool'", (msg["_row_id"],))
            at += 1
            if time.monotonic() >= deadline:
                break
        if at == len(self.messages):
            self._publish(conn)
            return at, None
        claim = f"{time.time() + CLAIM_S} {self.row.get('parent_session_id') or ''}"
        conn.executemany("INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         [(DELETED_ROWS_PREFIX + self.session_id, len(self.messages)), (COPY_CLAIM_PREFIX + self.session_id, claim)])
        return at, claim

    def _hold_id(self, conn) -> None:
        if self.claim is None:
            if conflict := create_conflict(conn, self.session_id):
                if conflict[0] == "session_exists":
                    raise Conflict("session", self.session_id)
                raise AuthorityRefusal("not_found")
            if conn.execute("SELECT 1 FROM state_meta WHERE key=?", (DELETED_ROWS_PREFIX + self.session_id,)).fetchone():
                raise Conflict("session", self.session_id)  # another one is on its way in, or its rows on their way out
            return
        # The mark and the count too: a process of an older release does not know the claim, takes the rows for a deleted
        # chat's and leaves the claim behind. The id is free then, and the rows under it may be another session's.
        if conn.execute("SELECT (SELECT value FROM state_meta WHERE key=?), (SELECT CAST(value AS INTEGER) FROM state_meta WHERE key=?), "
                        "(SELECT COUNT(*) FROM messages WHERE session_id=?)",
                        (COPY_CLAIM_PREFIX + self.session_id, DELETED_ROWS_PREFIX + self.session_id, self.session_id),
                        ).fetchone()[:] != (self.claim, len(self.messages), self.written):
            raise StoreContention(f"the messages of the new session {self.session_id} were taken out while they were written")

    def _publish(self, conn) -> None:
        row = self.row
        # The write runs without SQLite's own check of references.
        if (parent := row.get("parent_session_id")) is not None and conn.execute("SELECT 1 FROM sessions WHERE id=?", (parent,)).fetchone() is None:
            if not retired_in(conn, parent):
                raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")
            # Deleted meanwhile: what that delete does to a child that is there, which has the parent's directory by then.
            row = {**self.parents_place, **{key: value for key, value in row.items() if value is not None}, "parent_session_id": None}
        conn.execute("DELETE FROM state_meta WHERE key IN (?,?)", (DELETED_ROWS_PREFIX + self.session_id, COPY_CLAIM_PREFIX + self.session_id))
        insert_session_row_in_transaction(self.holder, conn, **row)
        conn.execute(f"{_SET_COUNTERS_SQL} WHERE id = ?", (len(self.messages), self.tool_calls, self.session_id))
        _recompute_effective_last_active_for_session(conn, self.session_id)
        if self.claim is not None:  # an index rebuilt between two steps has left the rows out: they had no session
            _index_healed_rows_for_trigram(self.holder, conn.cursor(), [self.session_id])

    def give_up(self) -> None:
        """Leave the rows as a deleted chat's now, not when the claim runs out. Fails nothing: the claim does run out."""
        try:
            self.holder._execute_write(lambda conn: conn.execute(
                "DELETE FROM state_meta WHERE key=? AND value=?", (COPY_CLAIM_PREFIX + self.session_id, self.claim)))
        except Exception as exc:  # health: allow BLE001 -- the error that stopped the copy is the one to raise
            logger.debug("the claim on the rows of %s stays until it runs out: %s", self.session_id, exc)
            return
        drop_rows_set_aside(self.holder)


@contextmanager
def parent_rows_kept(holder, session_id: str) -> Iterator[None]:
    """While a branch that has its ``sessions`` row already is given its parent's messages in several writes: a claim that
    names the parent, so that its files stay when it is deleted before the messages that name them are copied."""
    key = COPY_CLAIM_PREFIX + session_id
    holder._execute_write(lambda conn: conn.execute(
        "INSERT OR REPLACE INTO state_meta(key,value) SELECT ?, ? || parent_session_id FROM sessions WHERE id=? AND parent_session_id IS NOT NULL",
        (key, f"{time.time() + CLAIM_S} ", session_id)))
    try:
        yield
    finally:
        try:
            holder._execute_write(lambda conn: conn.execute("DELETE FROM state_meta WHERE key=?", (key,)))
        except Exception as exc:  # health: allow BLE001 -- the messages are written, or their own error is the one to raise
            logger.debug("the claim of %s on its parent's rows stays until it runs out: %s", session_id, exc)


def create_session_with_messages(holder, messages: list[dict[str, Any]], **row: Any) -> None:
    """Create the session *row* (``insert_session_row_in_transaction``'s arguments) holding *messages*."""
    copy = _Copy(holder, messages, row)
    try:
        while True:
            took: dict[str, float] = {}
            copy.written, copy.claim = _execute_transcript_write(
                holder, copy.step, messages[copy.written:copy.written + _STEP_ROWS], foreign_keys=False, timings=took)
            if copy.claim is None:
                return
            time.sleep(took["exec_s"] + took["commit_s"])  # off the write lock for as long as it was held
    except BaseException:
        if copy.claim is not None:
            copy.give_up()
        raise
