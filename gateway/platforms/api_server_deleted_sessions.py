"""What the API server's own stores (``response_store.db``, ``runs_idempotency.db``) ask and do about deleted chats.

Their rows hold answers, and ``state.db`` alone says which chats the user deleted. An answer is served only after that
was asked: when it cannot be, nothing is served. Text a delete removed is also taken out of the ``-wal``; while another
connection reads the store that is not possible, so the store remembers it (``wal_scrub_due``) and its next call, or the
adapter's minute timer, tries again."""

import logging
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from persistence import STORE_FAILURES, AuthorityRefusal
from sqlite_support import empty_wal, zero_freed_pages

logger = logging.getLogger("gateway.platforms.api_server")


@contextmanager
def session_store(home: Path | None):
    """The ``state.db`` of *home* to read from, or None when there is no home or no store: the store this process holds open, else a
    reader of its own, which costs an open per call."""
    from persistence_assembly import live_stores, open_persistence_reader, profile_scope, store_exists
    if home is None or not store_exists(scope := profile_scope(home=home)):
        yield None
        return
    with live_stores() as stores:
        live = next((store for store in stores if store.scope.hermes_home_key == scope.hermes_home_key), None)
        if live is not None:
            yield live
            return
    with open_persistence_reader(scope.profile_dir) as reader:
        yield reader


def deleted_sessions(home: Path | None, session_ids) -> set[str]:
    """Those of *session_ids* the user deleted, as *home*'s ``state.db`` says. Refuses ``storage_unavailable`` when it
    cannot be read: the caller then serves nothing."""
    ids = sorted({sid for sid in session_ids if sid})
    if not ids:
        return set()
    try:
        with session_store(home) as store:
            return set() if store is None else store.runtime.deleted_sessions(ids)
    except (*STORE_FAILURES, sqlite3.Error, OSError) as exc:
        logger.warning("state.db of %s cannot say which sessions were deleted: %s", home, type(exc).__name__)
        raise AuthorityRefusal("storage_unavailable") from exc


def prepare_scrub(conn: sqlite3.Connection) -> None:
    zero_freed_pages(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS wal_scrub_due (token TEXT PRIMARY KEY)")


def scrub(conn: sqlite3.Connection, label: str, *, wait_ms: int = 250) -> None:
    """Empty the ``-wal`` of the store on *conn* (no transaction open), or remember that it is due."""
    try:
        due = conn.execute("SELECT token FROM wal_scrub_due").fetchall()
        if empty_wal(conn, wait_ms=wait_ms):
            with conn:
                conn.executemany("DELETE FROM wal_scrub_due WHERE token=?", due)
        elif not due:
            with conn:
                conn.execute("INSERT INTO wal_scrub_due VALUES (?)", (uuid.uuid4().hex,))
            logger.warning("%s-wal still holds the text of deleted sessions: another connection is using the store. "
                           "It is tried again on the next call and every minute", label)
    except sqlite3.OperationalError as exc:  # the rows are gone already; a caller's read or write must not fail on this
        logger.warning("%s-wal may still hold the text of deleted sessions: %s", label, exc)


def scrub_if_due(conn: sqlite3.Connection, label: str) -> None:
    """What an earlier ``scrub``, of any process, could not do; it waits for nobody."""
    if conn.execute("SELECT 1 FROM wal_scrub_due LIMIT 1").fetchone():
        scrub(conn, label, wait_ms=0)
