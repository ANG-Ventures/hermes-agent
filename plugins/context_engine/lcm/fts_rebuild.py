"""Rebuild an FTS5 index of lcm.db beside the live one, in short write transactions (fork-only; t_01b29a43).

FTS5's own ``'rebuild'`` is one statement, so it holds the write lock for as long as it takes to index every row. Here:

* a second index ``<fts>_rebuild`` is filled in rowid order, about ``HOLD_S`` of write lock at a time, with a pause as
  long as the hold after each batch so that waiting writers get in;
* a cursor in ``metadata`` says how far it has come. Triggers mirror every change of a row at or below the cursor into
  the new index; a row above it is read, as it then is, when the cursor gets there. So nothing has to be replayed;
* the transaction that finds no row left also swaps: the old index's tables are renamed away, the new index takes the
  name. Until then readers use the old index;
* the old index's pages are freed afterwards, again in short transactions.

Every step commits with its cursor, so a rebuild whose process died goes on where it stopped, and two processes that
rebuild the same index share the work instead of undoing it.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import time
from contextlib import contextmanager
from typing import Callable, Iterator

from .fts_index import (
    ExternalContentFtsSpec,
    _database_path_for_connection,
    _drop_fts_table,
    _drop_fts_triggers,
    _fts_needs_rebuild_structural,
    get_existing_table_names,
    get_fts_shadow_table_names,
    quote_sql_identifier,
)
from .sqlite_util import _is_sqlite_locked_error, says_nothing_about_the_data

logger = logging.getLogger(__name__)

HOLD_S = 0.1
_ROWS_PER_STATEMENT = 16
_BLOCKS_PER_STATEMENT = 256
# A rebuild stamps its progress several times a second; one this old has lost its process.
STALE_S = 120.0
_MAX_LOCKED_TRIES = 10
# The new index exists next to the old one until the swap.
_FREE_SHARE_OF_DB = 0.5
_MIN_FREE_BYTES = 1024 * 1024 * 1024


def rebuild_beside(conn: sqlite3.Connection, spec: ExternalContentFtsSpec, replaced: Callable[[], None]) -> None:
    """Replace the index. *conn* is the caller's own, with no transaction open.

    *replaced* runs inside the swap's transaction: it creates the index's triggers and records the outcome.
    """
    began = time.monotonic()
    delete_leftovers(conn, spec)
    if not rebuild_was_started(conn, spec):
        _require_space(conn, spec, os.path.getsize(_database_path_for_connection(conn)) * _FREE_SHARE_OF_DB)
    _paced(conn, lambda: _start(conn, spec))
    while not _paced(conn, lambda: _index_next_rows(conn, spec, replaced)):
        try:
            _require_space(conn, spec, 0)
        except sqlite3.OperationalError:
            _paced(conn, lambda: _forget(conn, spec))
            delete_leftovers(conn, spec)
            raise
    logger.warning("LCM FTS '%s' rebuilt in %.1fs", spec.table_name, time.monotonic() - began)
    delete_leftovers(conn, spec)


def rebuild_was_started(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    """A new index exists that can be filled further: all its parts are there, exactly as this code makes them."""
    side = _side(spec)
    parts = [side, *get_fts_shadow_table_names(side)]
    if len(get_existing_table_names(conn, parts)) != len(parts) or _cursor(conn, spec) is None:
        return False
    stored = {row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?", (spec.content_table,))}
    return all(sql in stored for sql in _side_triggers(spec))


def rebuild_is_running(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (_stamp_key(spec),)).fetchone()
    return row is not None and abs(time.time() - float(row[0])) < STALE_S


def rebuild_was_interrupted(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    """A rebuild left a new or an old index behind and nobody is working on it."""
    left = get_existing_table_names(conn, [_side(spec)]) or _retired_tables(conn, spec)
    return bool(left) and not rebuild_is_running(conn, spec)


def delete_leftovers(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> None:
    """Free the pages of replaced indexes, and of a new one that cannot be filled further."""
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA legacy_alter_table = ON")  # a rename must not parse the triggers of a damaged index
    started = rebuild_was_started(conn, spec)
    if not started and get_existing_table_names(conn, [_side(spec)]):
        _paced(conn, lambda: _forget(conn, spec))
    for table in _retired_tables(conn, spec):
        try:
            if table.endswith("_data"):  # nearly all of the index; one DROP would hold the lock while it reads it all
                while _paced(conn, lambda table=table: _delete_blocks(conn, spec, table)):
                    pass
            _paced(conn, lambda table=table: conn.execute(f"DROP TABLE IF EXISTS {quote_sql_identifier(table)}"))
        except sqlite3.DatabaseError as exc:
            if says_nothing_about_the_data(exc):
                raise
            kept = table.replace("_retired_", "_unreadable_")
            logger.warning("LCM cannot delete the replaced index table '%s' (%s); it stays as '%s'", table, exc, kept)
            _paced(conn, lambda table=table, kept=kept: conn.execute(
                f"ALTER TABLE {quote_sql_identifier(table)} RENAME TO {quote_sql_identifier(kept)}"))
    if not started:
        _paced(conn, lambda: conn.execute("DELETE FROM metadata WHERE key = ?", (_stamp_key(spec),)))


def _side(spec: ExternalContentFtsSpec) -> str:
    return f"{spec.table_name}_rebuild"


def _cursor_key(spec: ExternalContentFtsSpec) -> str:
    return f"fts_rebuild_cursor:{spec.table_name}"


def _stamp_key(spec: ExternalContentFtsSpec) -> str:
    return f"fts_rebuild_at:{spec.table_name}"


def _cursor(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> int | None:
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (_cursor_key(spec),)).fetchone()
    return None if row is None else int(row[0])


def _put(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute("INSERT INTO metadata(key, value) VALUES(?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def _side_triggers(spec: ExternalContentFtsSpec) -> list[str]:
    side, table = quote_sql_identifier(_side(spec)), quote_sql_identifier(spec.content_table)
    rowid, column = quote_sql_identifier(spec.content_rowid), quote_sql_identifier(spec.indexed_column)

    def indexed(row: str) -> str:
        return (f"{row}.{rowid} <= (SELECT CAST(value AS INTEGER) FROM metadata "
                f"WHERE key = '{_cursor_key(spec)}')")

    add = f"INSERT INTO {side}(rowid, {column}) VALUES(new.{rowid}, new.{column});"
    remove = f"INSERT INTO {side}({side}, rowid, {column}) VALUES('delete', old.{rowid}, old.{column});"
    return [
        f"CREATE TRIGGER {_side(spec)}_insert AFTER INSERT ON {table} WHEN {indexed('new')} BEGIN {add} END",
        f"CREATE TRIGGER {_side(spec)}_delete AFTER DELETE ON {table} WHEN {indexed('old')} BEGIN {remove} END",
        f"CREATE TRIGGER {_side(spec)}_update AFTER UPDATE OF {column} ON {table} WHEN {indexed('old')} "
        f"BEGIN {remove} {add} END",
    ]


def _start(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> None:
    if rebuild_was_started(conn, spec):
        return
    _forget(conn, spec)
    if _fts_needs_rebuild_structural(conn, spec):
        _drop_live_triggers(conn, spec)  # they cannot write the damaged index, so every save fails
    rowid, table = quote_sql_identifier(spec.content_rowid), quote_sql_identifier(spec.content_table)
    conn.execute(f"CREATE VIRTUAL TABLE {quote_sql_identifier(_side(spec))} USING fts5("
                 f"{quote_sql_identifier(spec.indexed_column)}, content={table}, content_rowid={rowid})")
    for sql in _side_triggers(spec):
        conn.execute(sql)
    _put(conn, _cursor_key(spec), conn.execute(f"SELECT COALESCE(MIN({rowid}), 1) - 1 FROM {table}").fetchone()[0])
    _put(conn, _stamp_key(spec), time.time())


def _index_next_rows(conn: sqlite3.Connection, spec: ExternalContentFtsSpec, replaced: Callable[[], None]) -> bool:
    """One batch; True once the new index is in place."""
    cursor = _cursor(conn, spec)
    if cursor is None:  # another process put it in place
        return True
    side, table = quote_sql_identifier(_side(spec)), quote_sql_identifier(spec.content_table)
    rowid, column = quote_sql_identifier(spec.content_rowid), quote_sql_identifier(spec.indexed_column)
    until = time.monotonic() + HOLD_S
    while True:
        last = conn.execute(f"SELECT MAX({rowid}) FROM (SELECT {rowid} FROM {table} WHERE {rowid} > ? "
                            f"ORDER BY {rowid} LIMIT {_ROWS_PER_STATEMENT})", (cursor,)).fetchone()[0]
        if last is None:
            _swap(conn, spec)
            replaced()
            return True
        conn.execute(f"INSERT INTO {side}(rowid, {column}) SELECT {rowid}, {column} FROM {table} "
                     f"WHERE {rowid} > ? AND {rowid} <= ? ORDER BY {rowid}", (cursor, last))
        cursor = last
        if time.monotonic() >= until:
            break
    _put(conn, _cursor_key(spec), cursor)
    _put(conn, _stamp_key(spec), time.time())
    return False


def _swap(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> None:
    _drop_fts_triggers(conn, _side_triggers(spec))
    _drop_live_triggers(conn, spec)
    _retire(conn, spec, spec.table_name)
    conn.execute(f"ALTER TABLE {quote_sql_identifier(_side(spec))} RENAME TO {quote_sql_identifier(spec.table_name)}")
    conn.execute("DELETE FROM metadata WHERE key = ?", (_cursor_key(spec),))
    _put(conn, _stamp_key(spec), time.time())


def _drop_live_triggers(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> None:
    """Only those that write the index: one that fills the content table itself has to go on."""
    _drop_fts_triggers(conn, [sql for sql in spec.trigger_sqls if spec.table_name.lower() in sql.lower()])


def _forget(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> None:
    _drop_fts_triggers(conn, _side_triggers(spec))
    _retire(conn, spec, _side(spec))
    conn.execute("DELETE FROM metadata WHERE key = ?", (_cursor_key(spec),))


def _retire(conn: sqlite3.Connection, spec: ExternalContentFtsSpec, table: str) -> None:
    """Remove an index in no time, whatever its size or damage: rename its tables away, then drop the empty rest."""
    shadows = get_fts_shadow_table_names(table)
    existing = get_existing_table_names(conn, shadows)
    for shadow in shadows:
        if shadow in existing:
            retired = f"{_retired_prefix(spec)}{time.time_ns()}{shadow[len(table):]}"
            conn.execute(f"ALTER TABLE {quote_sql_identifier(shadow)} RENAME TO {quote_sql_identifier(retired)}")
    _drop_fts_table(conn, table)


def _retired_prefix(spec: ExternalContentFtsSpec) -> str:
    return f"{spec.table_name}_retired_"


def _retired_tables(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> list[str]:
    return [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name GLOB ?",
                                           (_retired_prefix(spec) + "*",))]


def _delete_blocks(conn: sqlite3.Connection, spec: ExternalContentFtsSpec, table: str) -> bool:
    """One batch; False when the table is empty or another process has dropped it."""
    if not get_existing_table_names(conn, [table]):
        return False
    quoted = quote_sql_identifier(table)
    _put(conn, _stamp_key(spec), time.time())
    until = time.monotonic() + HOLD_S
    while True:
        if not conn.execute(f"DELETE FROM {quoted} WHERE id IN "
                            f"(SELECT id FROM {quoted} ORDER BY id LIMIT {_BLOCKS_PER_STATEMENT})").rowcount:
            return False
        if time.monotonic() >= until:
            return True


def _require_space(conn: sqlite3.Connection, spec: ExternalContentFtsSpec, needed: float) -> None:
    free = shutil.disk_usage(os.path.dirname(os.path.realpath(_database_path_for_connection(conn)))).free
    if free < max(needed, _MIN_FREE_BYTES):
        raise sqlite3.OperationalError(
            f"not enough free space to rebuild '{spec.table_name}' beside the old index: {free >> 20} MiB free, "
            f"{int(max(needed, _MIN_FREE_BYTES)) >> 20} MiB needed; the old index is kept")


def _paced(conn: sqlite3.Connection, step: Callable[[], object]) -> object:
    """Run *step* in one write transaction, then leave the lock free for as long as it was held."""
    for tries_left in reversed(range(_MAX_LOCKED_TRIES)):
        try:
            with _write_transaction(conn):
                began = time.monotonic()
                result = step()
            break
        except sqlite3.OperationalError as exc:
            if not tries_left or not _is_sqlite_locked_error(exc):
                raise
    time.sleep(time.monotonic() - began)
    return result


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
