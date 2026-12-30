"""What the API server's own stores (``response_store.db``, ``runs_idempotency.db``) ask and do about deleted chats.

Their rows hold answers, and ``state.db`` alone says which chats the user deleted. An answer is served only after that
was asked: when it cannot be, nothing is served. Text a delete removed is also taken out of the ``-wal``. The delete's
own transaction marks that as due (``wal_scrub_due``) and the emptied ``-wal`` clears the mark, so after a crash, or while
another connection reads the store, the store's next call or the adapter's minute timer tries again."""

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
    """The ``state.db`` of *home* to read from: the store this process holds open, else a reader of its own, which
    costs an open per call. None when there is no home or no store."""
    from persistence_assembly import live_stores, open_persistence_reader, profile_scope, store_exists
    if home is None:
        yield None
        return
    scope = profile_scope(home=home)
    with live_stores() as stores:
        live = next((store for store in stores if store.scope.hermes_home_key == scope.hermes_home_key), None)
        if live is not None:
            yield live
            return
    if not store_exists(scope):
        yield None
        return
    with open_persistence_reader(scope.profile_dir) as reader:
        yield reader


def deleted_sessions(home: Path | None, session_ids) -> set[str]:
    """Those of *session_ids* the user deleted, as *home*'s ``state.db`` says. Refuses ``storage_unavailable`` when it
    is missing or cannot be read: the caller then serves nothing. Without a *home* there is nobody to ask."""
    ids = sorted({sid for sid in session_ids if sid})
    if not ids or home is None:
        return set()
    try:
        with session_store(home) as store:
            if store is None:
                raise FileNotFoundError("no state.db")
            return store.runtime.deleted_sessions(ids)
    except (*STORE_FAILURES, sqlite3.Error, OSError) as exc:
        logger.warning("state.db of %s cannot say which sessions were deleted: %s", home, type(exc).__name__)
        raise AuthorityRefusal("storage_unavailable") from exc


def prepare_scrub(conn: sqlite3.Connection) -> None:
    zero_freed_pages(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS wal_scrub_due (token TEXT PRIMARY KEY)")


def mark_scrub_due(conn: sqlite3.Connection) -> None:
    """In the transaction that removes a deleted chat's text: the ``-wal`` still holds it until ``scrub`` succeeded."""
    conn.execute("INSERT INTO wal_scrub_due VALUES (?)", (uuid.uuid4().hex,))


def scrub(conn: sqlite3.Connection, label: str, *, wait_ms: int = 250, again: bool = False) -> None:
    """Empty the ``-wal`` of the store on *conn* (no transaction open), or leave it marked as due. *again*: an earlier
    call has logged that already."""
    try:
        due = conn.execute("SELECT token FROM wal_scrub_due").fetchall()
        if empty_wal(conn, wait_ms=wait_ms):
            with conn:
                conn.executemany("DELETE FROM wal_scrub_due WHERE token=?", due)
            return
        if not due:
            with conn:
                mark_scrub_due(conn)
        if not again:
            logger.warning("%s-wal still holds the text of deleted sessions: another connection is using the store. "
                           "It is tried again on the next call and every minute", label)
    except sqlite3.OperationalError as exc:  # the rows are gone already; a caller's read or write must not fail on this
        logger.warning("%s-wal may still hold the text of deleted sessions: %s", label, exc)


def scrub_if_due(conn: sqlite3.Connection, label: str) -> None:
    """What an earlier ``scrub``, of any process, could not do or never came to; it waits for nobody."""
    if conn.execute("SELECT 1 FROM wal_scrub_due LIMIT 1").fetchone():
        scrub(conn, label, wait_ms=0, again=True)
