"""A new session together with its transcript, written in short writes: an API fork and every branch of a chat.

Indexing one message costs about 1.5 ms, so 4,000 of them in one write kept every other writer out for seconds. The
messages go in first, a step at a time, under the mark of a deleted chat (``deleted_rows``): no list, search or read
finds them and the id is taken. The last step writes the ``sessions`` row and takes the mark back, so the session is
there whole or not at all.

A claim beside the mark (``COPY_CLAIM_PREFIX``) says until when the rows are being written; each step renews it. Once it
has run out (the process was killed) the rows are a deleted chat's, and any process's next tick takes them out. The claim
also names the parent: when that is deleted or loses messages meanwhile, those rows go after the copy has ended. A caller
read the parent's messages before the claim, some from memory: when the parent was deleted by then, the copy names none of
its files that are gone (``media.drop_gone_files``).

``SteppedCopy`` is that protocol. ``create_session_with_messages`` writes messages a caller holds; ``RowCopy`` clones
stored rows for a write that publishes more than the session (the runtime's ``branch``, ``authority._mutation_publish``).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional, TypeVar

from persistence.core.errors import AuthorityRefusal, Conflict, StoreContention
from persistence.sqlite._last_active import _recompute_effective_last_active_for_session
from persistence.sqlite._schema import _index_healed_rows_for_trigram
from persistence.sqlite._schema_ddl import COPY_CLAIM_PREFIX, DELETED_ROWS_PREFIX, FTS_TRIGRAM_EXCLUDED_SOURCES
from persistence.sqlite._state.common import _json_or
from session_rules.checkpoints import has_compaction_checkpoint, newest_checkpoint_carrier, without_checkpoints
from session_rules.turns import stamp_message_uid

from .deleted_rows import STEP_S, drop_rows_set_aside, set_rows_aside, trigram_needs_session
from .media import drop_gone_files
from .messages import _execute_transcript_write, _insert_message_rows, _message_column_names, _stamp_tool_call_uids
from .messages_sql import (
    _SET_CODEX_REASONING_SQL, _SET_COUNTERS_SQL, _SHADOWED_CHECKPOINT_ROWS_SQL, _TIMESTAMP_EPS, _coerce_timestamp, _parse_tool_calls,
    _tool_calls_count, clone_rows_sql)
from .retirement import create_conflict, retired_in
from .sql_common import _placeholders
from .uid_carry import _new_occurrence_slot
from .worker_lifecycle import insert_session_row_in_transaction

__all__ = ["RowCopy", "SteppedCopy", "create_session_with_messages", "parent_files_kept"]

T = TypeVar("T")

logger = logging.getLogger("hermes_state")

#: Seconds a claim holds after a step. More than a step waits for the write lock (``StoreHolder._WRITE_PATIENCE_S``).
CLAIM_S = 120.0
#: Messages one step takes at most, however fast they go.
_STEP_ROWS = 256
#: Rows one statement clones. The search indexes write themselves out at every statement, so one row each costs twice as much.
_CLONED_AT_ONCE = 16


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


class SteppedCopy:
    """One session on its way in: how many of its messages are written, and the claim the last commit left."""

    def __init__(self, holder, session_id: str) -> None:
        self.holder, self.session_id = holder, session_id
        self.source_id = ""  # the session it is a copy of
        self.total = 0
        self.in_trigram = True
        self.written = 0
        self.claim: Optional[str] = None
        self._stepped: Optional[tuple[int, Optional[str]]] = None

    def write_rows(self, conn, at: int, end: int) -> tuple[int, int]:
        """Write some of the messages from *at* on, before *end* -> their first and last row id, with none between them
        that is not theirs."""
        raise NotImplementedError

    def index_by_source(self, source: str, model_config: Optional[dict[str, Any]]) -> None:
        self.in_trigram = source not in FTS_TRIGRAM_EXCLUDED_SOURCES and (model_config or {}).get("_delegate_from") is None

    def run(self, write: Callable[[Any], T], execute: Optional[Callable[..., T]] = None) -> T:
        """Commit *write*, which calls ``step`` once, until every message is in -> what the last one returned. A *write*
        that returns without a step ends the copy: its rows, if any, are a deleted chat's then."""
        def attempt(conn) -> T:
            self._stepped = None  # an attempt that was rolled back wrote nothing
            return write(conn)
        try:
            while True:
                took: dict[str, float] = {}
                result = (execute or self.holder._execute_write)(attempt, foreign_keys=False, timings=took)
                if self._stepped is None:
                    if self.claim is not None:
                        self.give_up()
                    return result
                self.written, self.claim = self._stepped
                if self.claim is None:
                    return result
                time.sleep(took["exec_s"] + took["commit_s"])  # off the write lock for as long as it was held
        except BaseException:
            if self.claim is not None:
                self.give_up()
            raise

    def step(self, conn, publish: Callable[[Any], None]) -> bool:
        """Write messages for ``STEP_S`` seconds, and after the last one the session with *publish* -> whether it did."""
        deadline = time.monotonic() + STEP_S
        self._hold_id(conn)
        by_hand = self.in_trigram and trigram_needs_session(conn, "insert")
        at = self.written
        end = min(self.total, at + _STEP_ROWS)
        while at < end:
            first, last = self.write_rows(conn, at, end)
            if by_hand:
                conn.execute("INSERT INTO messages_fts_trigram(rowid, content, tool_name) "
                             "SELECT id, content, tool_name FROM messages WHERE id BETWEEN ? AND ? AND role <> 'tool'", (first, last))
            at += last - first + 1
            if time.monotonic() >= deadline:
                break
        if at == self.total:
            conn.execute("DELETE FROM state_meta WHERE key IN (?,?)", (DELETED_ROWS_PREFIX + self.session_id, COPY_CLAIM_PREFIX + self.session_id))
            publish(conn)
            _recompute_effective_last_active_for_session(conn, self.session_id)
            if self.claim is not None:  # an index rebuilt between two steps has left the rows out: they had no session
                _index_healed_rows_for_trigram(self.holder, conn.cursor(), [self.session_id])
            self._stepped = at, None
            return True
        claim = f"{time.time() + CLAIM_S} {self.source_id}"
        conn.executemany("INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         [(DELETED_ROWS_PREFIX + self.session_id, self.total), (COPY_CLAIM_PREFIX + self.session_id, claim)])
        self._stepped = at, claim
        return False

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
                        ).fetchone()[:] != (self.claim, self.total, self.written):
            raise StoreContention(f"the messages of the new session {self.session_id} were taken out while they were written")

    def give_up(self) -> None:
        """Take the rows off the id, which a second try needs, and leave them as rows of a deleted chat. Fails nothing: when
        the claim runs out, they are that under this id."""
        try:
            while not self.holder._execute_write(self._free_id, foreign_keys=False):
                time.sleep(STEP_S)
        except Exception as exc:  # health: allow BLE001 -- the error that stopped the copy is the one to raise
            logger.debug("the claim on the rows of %s stays until it runs out: %s", self.session_id, exc)
            return
        drop_rows_set_aside(self.holder)


    def _free_id(self, conn) -> bool:
        """Set the last ``_STEP_ROWS`` of the rows aside, and with the first of them the mark and the claim -> whether it did."""
        claim, mark = COPY_CLAIM_PREFIX + self.session_id, DELETED_ROWS_PREFIX + self.session_id
        if conn.execute("SELECT COUNT(*) FROM state_meta WHERE (key=? AND value=?) OR key=?", (claim, self.claim, mark)).fetchone()[0] != 2:
            conn.execute("DELETE FROM state_meta WHERE key=? AND value=?", (claim, self.claim))
            return True  # taken out meanwhile (``_hold_id``): what is under the id now may be another session's
        ids = conn.execute("SELECT id FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?", (self.session_id, _STEP_ROWS)).fetchall()
        if ids:
            set_rows_aside(conn, self.session_id, from_id=ids[-1][0])
        if len(ids) == _STEP_ROWS:
            return False
        conn.execute("DELETE FROM state_meta WHERE key IN (?,?)", (claim, mark))
        return True


class _MessageCopy(SteppedCopy):
    """Messages the caller holds, and the session row that takes them."""

    def __init__(self, holder, home, messages: list[dict[str, Any]], row: dict[str, Any],
                 parent_place: Optional[tuple[Optional[str], Optional[str]]]) -> None:
        super().__init__(holder, row["session_id"])
        self.source_id = row.get("parent_session_id") or ""
        self.parent_place = parent_place or (None, None)  # the caller's, until a step finds the parent and reads its own
        self.home, self.source_gone = home, False  # deleted before the claim
        self.messages, self.row, self.total = messages, row, len(messages)
        self.tool_calls = _prepare(messages)
        self.index_by_source(row["source"], row.get("model_config"))

    def write_rows(self, conn, at: int, end: int) -> tuple[int, int]:
        msg = self.messages[at]
        if self.source_gone:
            drop_gone_files(msg, self.home)
        _insert_message_rows(self.holder, conn, self.session_id, [msg], prune_checkpoints=False, seed_tail=False)
        _new_occurrence_slot(conn, msg["_row_id"])
        return msg["_row_id"], msg["_row_id"]

    def execute(self, fn, **kwargs):
        return _execute_transcript_write(self.holder, fn, self.messages[self.written:self.written + _STEP_ROWS], **kwargs)

    def write_step(self, conn) -> None:
        if (place := conn.execute("SELECT cwd, git_repo_root FROM sessions WHERE id=?", (self.source_id,)).fetchone()) is not None:
            self.parent_place = place[0], place[1]
        elif self.claim is None:
            self.source_gone = bool(self.source_id)
        self.step(conn, self.publish)

    def publish(self, conn) -> None:
        row = self.row
        # The write runs without SQLite's own check of references.
        if (parent := row.get("parent_session_id")) is not None and conn.execute("SELECT 1 FROM sessions WHERE id=?", (parent,)).fetchone() is None:
            if not retired_in(conn, parent):
                raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")
            # Deleted meanwhile: what that delete does to a child that is there, which has the parent's directory by then.
            own = {key: value for key, value in row.items() if value is not None}
            row = {"cwd": self.parent_place[0], "git_repo_root": self.parent_place[1], **own, "parent_session_id": None}
        insert_session_row_in_transaction(self.holder, conn, **row)
        conn.execute(f"{_SET_COUNTERS_SQL} WHERE id = ?", (self.total, self.tool_calls, self.session_id))


class RowCopy(SteppedCopy):
    """Stored rows of another session, cloned as they are (``_clone_message_rows``)."""

    row_ids: list[int]
    tool_calls: int
    checkpoints: dict[int, str]

    def __init__(self, holder) -> None:
        super().__init__(holder, "")

    def take(self, conn, session_id: str, source_id: str, row_ids: list[int], tool_calls: int) -> None:
        """What to copy and under which id, settled in the first step's write."""
        self.session_id, self.source_id, self.row_ids, self.tool_calls = session_id, source_id, row_ids, tool_calls
        self.total = len(row_ids)
        # A turn that stores a newer native checkpoint takes the older ones out of their rows, maybe before those are copied.
        # Kept: the newest usable one, which the branch goes on from, and the empty markers after it.
        chosen, self.checkpoints = set(row_ids), {}
        for row_id, raw in conn.execute(f"{_SHADOWED_CHECKPOINT_ROWS_SQL} ORDER BY id DESC", (source_id, max(row_ids, default=0) + 1)):
            items = _json_or(raw, None, "Ignoring malformed codex_reasoning_items on message row")
            if row_id in chosen and without_checkpoints(items) is not None:
                self.checkpoints[row_id] = raw
                if has_compaction_checkpoint(items):
                    break

    def write_rows(self, conn, at: int, end: int) -> tuple[int, int]:
        ids = self.row_ids[at:min(end, at + _CLONED_AT_ONCE)]
        sql = clone_rows_sql(_message_column_names(self.holder, conn), f"id IN ({_placeholders(ids)}) AND session_id = ?", retarget=True)
        cur = conn.execute(sql, (self.session_id, *ids, self.source_id))
        if cur.rowcount != len(ids):  # the source was cleared or replaced since the first step
            raise AuthorityRefusal("revision_conflict")
        first = cur.lastrowid - len(ids) + 1  # the ids one statement gives under the write lock follow on each other
        for row_id in self.checkpoints.keys() & set(ids):
            raw = self.checkpoints[row_id]
            conn.execute(f"{_SET_CODEX_REASONING_SQL} AND codex_reasoning_items IS NOT ?", (raw, first + ids.index(row_id), raw))
        return first, cur.lastrowid


@contextmanager
def parent_files_kept(holder, session_id: str, home) -> Iterator[Callable[[list[dict[str, Any]]], None]]:
    """While a branch that has its ``sessions`` row already is given its parent's messages: a claim that names the parent, so
    that its files stay when it is deleted before the messages that name them are copied. Yields what to call with the
    messages of each write before it: it renews the claim, and when the parent was deleted before the claim, takes the
    files that are gone out of them."""
    key, claim, gone = COPY_CLAIM_PREFIX + session_id, "", False

    def begin(conn) -> tuple[str, bool]:
        row = conn.execute("SELECT parent_session_id, model_config FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:  # the append is refused, and the claim there is of the copy that is writing the chat
            return "", False
        # A delete clears the link of its children, not the marker.
        parent = row[0] or (_json_or(row[1] or "{}", {}, "Ignoring malformed model_config on session row")).get("_branched_from")
        if parent is None or conn.execute("SELECT 1 FROM sessions WHERE id=?", (parent,)).fetchone() is None:
            return "", parent is not None
        value = f"{time.time() + CLAIM_S} {parent}"
        conn.execute("INSERT OR REPLACE INTO state_meta(key,value) VALUES(?,?)", (key, value))
        return value, False

    def before(chunk: list[dict[str, Any]]) -> None:
        nonlocal claim
        if gone:
            for message in chunk:
                drop_gone_files(message, home)
        until, _, parent = claim.partition(" ")
        if claim and float(until) - time.time() < CLAIM_S / 2:
            renewed = f"{time.time() + CLAIM_S} {parent}"
            holder._execute_write(lambda conn: conn.execute("UPDATE state_meta SET value=? WHERE key=? AND value=?", (renewed, key, claim)))
            claim = renewed

    claim, gone = holder._execute_write(begin)
    try:
        yield before
    finally:
        try:
            if claim:
                holder._execute_write(lambda conn: conn.execute("DELETE FROM state_meta WHERE key=? AND value=?", (key, claim)))
        except Exception as exc:  # health: allow BLE001 -- the messages are written, or their own error is the one to raise
            logger.debug("the claim of %s on its parent's rows stays until it runs out: %s", session_id, exc)


def create_session_with_messages(holder, home, messages: list[dict[str, Any]], *,
                                 parent_place: Optional[tuple[Optional[str], Optional[str]]] = None, **row: Any) -> None:
    """Create the session *row* (``insert_session_row_in_transaction``'s arguments) holding *messages*, which get the
    state of their rows as from an append. *home*: the profile's, where the files are that they name. *parent_place*: ``SessionRepository.create_with_transcript``."""
    copy = _MessageCopy(holder, home, messages, row, parent_place)
    copy.run(copy.write_step, copy.execute)
