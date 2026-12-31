"""``lcm-archive.db``, the file beside ``lcm.db`` that a fleet job outside this repo moves old messages into.

Its one table, ``archived_messages``, has the columns of ``messages``, some of them compressed, and an index on
``(session_id, store_id)``. The job commits a message there before it deletes it from ``lcm.db``. LCM never writes to
the file, except that a chat the user deletes leaves it too.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Collection
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from .sqlite_util import GuardedConnection, _is_sqlite_locked_error, guard_connection

logger = logging.getLogger(__name__)

ARCHIVE_NAME = "lcm-archive.db"
#: How long a delete waits for another writer of either file.
LOCK_WAIT_S = 1.0
#: The write lock is held for about this long at a time: one delete of a 100,000-message chat held it for 4.4 s.
STEP_S = 0.02
_STEP_ROWS = 5


class MovedRows:
    """The messages that were moved out of one ``lcm.db``. Without a file there are none. One that cannot be read does
    not keep a chat in ``lcm.db``: a look in it finds nothing, so a summary that needs it to say whose it is stays, and
    ``forget`` raises ``failure``."""

    def __init__(self, conn: GuardedConnection | None = None, failure: sqlite3.Error | None = None) -> None:
        self._conn, self.failure = conn, failure
        self._of: dict[str, set[int]] = {}

    def _look(self, sql: str, args: tuple) -> list[tuple]:
        if self._conn is None or self.failure is not None:
            return []
        try:
            return self._conn.execute(sql, args).fetchall()
        except sqlite3.Error as exc:
            self.failure = exc
            return []

    def note(self, session_ids: Collection[str]) -> None:
        """Read which moved messages are of these chats. Done once, before the write lock on ``lcm.db`` is taken: a chat
        can have a million."""
        for session_id in session_ids:
            self._of[session_id] = {store_id for (store_id,) in self._look(
                "SELECT store_id FROM archived_messages WHERE session_id = ?", (session_id,))}

    def sessions_among(self, asked: str) -> set[str]:
        """Which of the chats in *asked*, a JSON list of ids, have a moved message."""
        return {session_id for (session_id,) in self._look(
            "SELECT value FROM json_each(?) WHERE EXISTS (SELECT 1 FROM archived_messages WHERE session_id = value)", (asked,))}

    def noted(self) -> list[int]:
        return sorted(set().union(*self._of.values()))

    def not_theirs(self, store_ids: Collection[int], session_ids: Collection[str]) -> tuple[set[int], set[int]]:
        """Of messages that ``lcm.db`` lacks: those of other chats, and those that are in neither file."""
        left = sorted(set(store_ids).difference(*(self._of.get(session_id, ()) for session_id in session_ids)))
        owner: dict[int, str] = {}
        for at in range(0, len(left), 10_000):
            owner.update(self._look(
                "SELECT store_id, session_id FROM archived_messages WHERE store_id IN (SELECT value FROM json_each(?))",
                (json.dumps(left[at:at + 10_000]),)))
        return {i for i, session_id in owner.items() if session_id not in session_ids}, set(left).difference(owner)

    def forget(self, session_ids: Collection[str], budget_s: float,
               still_deleted: Callable[[Collection[str]], set[str]]) -> bool:
        """Delete the moved messages of these chats, a short transaction at a time -> whether none is left. It stops
        after about *budget_s* seconds, and at a chat that *still_deleted* no longer names: that one came back."""
        if self.failure is not None:
            raise self.failure
        if self._conn is None:
            return True
        conn = self._conn

        def delete_some(session_id: str, limit: int) -> int:
            return conn.execute("DELETE FROM archived_messages WHERE store_id IN"
                                " (SELECT store_id FROM archived_messages WHERE session_id = ? LIMIT ?)",
                                (session_id, limit)).rowcount
        return delete_in_steps(conn, "archived_messages", session_ids, budget_s, still_deleted, delete_some)


def delete_in_steps(conn: GuardedConnection, table: str, session_ids: Collection[str], budget_s: float,
                    still_deleted: Callable[[Collection[str]], set[str]],
                    delete_some: Callable[[str, int], int]) -> bool:
    """Empty *table* of these chats, a short transaction at a time -> whether none of their rows is left; see
    ``MovedRows.forget``. *delete_some* deletes up to so many rows of one chat and says how many went."""
    deadline, deleted = time.monotonic() + budget_s, 0
    try:
        for session_id in session_ids:
            while conn.execute(f"SELECT 1 FROM {table} WHERE session_id = ? LIMIT 1", (session_id,)).fetchone():
                if deleted and time.monotonic() >= deadline:
                    return False
                rows, held = _delete_for_a_moment(conn, session_id, still_deleted, delete_some)
                if not rows:
                    break
                deleted += rows
                # Off the write lock for as long as it was held, but not past the budget.
                time.sleep(max(0.0, min(held, deadline - time.monotonic())))
        return True
    finally:
        if deleted:
            logger.info("LCM forgot %d row(s) of deleted chats in %s", deleted, table)


def _delete_for_a_moment(conn: GuardedConnection, session_id: str,
                         still_deleted: Callable[[Collection[str]], set[str]],
                         delete_some: Callable[[str, int], int]) -> tuple[int, float]:
    """-> the rows deleted, and the seconds the write lock was held."""
    conn.execute("BEGIN IMMEDIATE")
    began, deleted = time.monotonic(), 0
    try:
        owed = still_deleted([session_id])
        # Asked under the lock: what a chat that comes back after this moves here waits until the lock is off.
        while owed and (rows := delete_some(session_id, _STEP_ROWS)):
            deleted += rows
            if time.monotonic() - began >= STEP_S:
                break
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:  # a full disk ends it by itself
            conn.execute("ROLLBACK")
        raise
    return deleted, time.monotonic() - began


def is_linked_elsewhere(store_path: Path) -> bool:
    """Whether the archive of this ``lcm.db`` is a link out of its own folder, also when ``lcm.db`` is one to the same
    place. It may be another profile's, and nothing in it says whose a message is."""
    path = store_path.with_name(ARCHIVE_NAME)
    return path.resolve().parent != path.parent.resolve()


@contextmanager
def moved_rows(store_path: Path) -> Iterator[MovedRows]:
    """The moved messages of the ``lcm.db`` at *store_path*, which itself need not exist. A store of another name
    (``LCM_DATABASE_PATH``) has none: the archive in its folder is of the ``lcm.db`` there, maybe another profile's."""
    path = store_path.with_name(ARCHIVE_NAME)
    if store_path.name != "lcm.db" or not path.is_file():
        yield MovedRows()
        return
    conn, there, failure = None, None, None
    try:
        conn = guard_connection(sqlite3.connect(str(path), timeout=LOCK_WAIT_S, isolation_level=None,
                                                check_same_thread=False))
        there = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archived_messages'").fetchone()
    except sqlite3.Error as exc:
        failure = exc
    try:
        yield MovedRows(conn if there else None, failure)
    finally:
        if conn is not None:
            conn.close()


@contextmanager
def naming(store: str) -> Iterator[None]:
    """SQLite's errors do not say which file they are about, and a delete tells the user."""
    try:
        yield
    except sqlite3.Error as exc:
        why = "is busy" if _is_sqlite_locked_error(exc) else "could not be read or written"
        raise sqlite3.OperationalError(f"{store} {why} ({exc})") from exc


def wait_for_the_store(store_path: Path) -> None:
    """Raise ``database is locked`` when no write to ``lcm.db`` can start within ``LOCK_WAIT_S``. Opening an engine
    first would find that out much later, with the 30 s its connections wait."""
    conn = guard_connection(sqlite3.connect(str(store_path), timeout=LOCK_WAIT_S, isolation_level=None))
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    finally:
        conn.close()
