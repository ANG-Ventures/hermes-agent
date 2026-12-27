"""The two verbs that move a session between the home file (``state.db``) and its own file (``session_file``).

``heat``: the home file holds the session; make its file, copy the session into it, then say so in the registry
(``sessions.file_state = 'file'`` and the position row, ONE home transaction: the commit point). ``fold``: bring the
home file up to the session's file (``apply``), compare the two (``differences``), then give the session back to the
home file in ONE home transaction. A process killed between two steps leaves the session whole in the one place the
registry names, and the verb runs again. Nothing calls them but ``hermes sessions heat`` and ``fold``.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Iterable, Optional

from persistence.core.admin import SESSION_ID_BLOCK, SessionFileMove, SessionFileRelease
from persistence.core.errors import NotFound, SessionFileDamaged, SessionFileMissing, SessionFileRefused
from storage_errors import is_sqlite_lock_error

from .._last_active import _recompute_effective_last_active_for_session
from .._schema_ddl import has_session_file_home
from ..conversation._store.sessions import _insert_session_row
from . import session_blocks, session_copy, session_file
from ._base import AdminFile

logger = logging.getLogger("hermes_state")

Step = Callable[[str], None]
_ATTEMPTS = "SELECT t.* FROM tool_attempts t JOIN messages m ON m.id = t.request_row WHERE m.session_id = ?"
_USAGE = "SELECT * FROM session_model_usage WHERE session_id = ?"
_PUT_POSITION = ("INSERT OR REPLACE INTO session_file_positions (session_id, device, inode, version, mark) "
                 "VALUES (?, ?, ?, ?, ?)")


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")]


def _state(conn: sqlite3.Connection, session_id: str) -> Optional[str]:
    session_blocks.require_home(conn)
    row = conn.execute("SELECT file_state FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise NotFound("session", session_id)
    return row[0]


def state_of(admin: AdminFile, session_id: str) -> Optional[str]:
    """The registry's word for a session: None (the home file holds it), ``file`` or ``folding``."""
    with admin._reader() as holder:
        return holder._read_retrying_ioerr(lambda conn: _state(conn, session_id))


def sessions_in_files(admin: AdminFile) -> list[str]:
    """None in a store that was never prepared for session files."""
    def named(conn: sqlite3.Connection) -> list[str]:
        if not has_session_file_home(conn):
            return []
        return [row[0] for row in conn.execute("SELECT id FROM sessions WHERE file_state = 'file' ORDER BY id")]

    with admin._reader() as holder:
        return holder._read_retrying_ioerr(named)


def _prompt_hashes(session: sqlite3.Row) -> list[str]:
    return [value for value in (session["system_prompt_hash"], session["tool_names"]) if value and len(value) == 64]


def _copy(source: sqlite3.Connection, target: sqlite3.Connection, table: str, sql: str, params: tuple) -> int:
    """Insert the rows of ``sql`` on ``source`` into ``table`` of ``target`` as they are; how many."""
    cursor = source.execute(sql, params)
    there = set(_columns(target, table))
    keep = [index for index, column in enumerate(cursor.description) if column[0] in there]
    insert = (f"INSERT INTO {table} ({', '.join(cursor.description[index][0] for index in keep)}) "
              f"VALUES ({', '.join('?' * len(keep))})")
    return sum(target.execute(insert, [row[index] for index in keep]).rowcount for row in cursor)


def _position(file: sqlite3.Connection, path: Path) -> tuple[int, int, int, Optional[int]]:
    """``(device, inode, version, mark)``: the file, and how far it has been written."""
    found = session_file.look(path)
    if found is None:
        raise SessionFileRefused("changed", f"{path} is not there")
    version = file.execute("SELECT version FROM session_copy_clock").fetchone()[0]
    mark = file.execute("SELECT mark FROM session_copy_marks WHERE version = ?", (version,)).fetchone()
    return found.st_dev, found.st_ino, version, mark[0] if mark else None


def _digest(conn: sqlite3.Connection, session_id: str, names: list[str]) -> tuple[int, str]:
    count, digest = 0, hashlib.sha256()
    for row in conn.execute(f"SELECT {', '.join(names)} FROM messages WHERE session_id = ? ORDER BY id", (session_id,)):
        count += 1
        digest.update(repr(tuple(row)).encode())
    return count, digest.hexdigest()


def differences(home: sqlite3.Connection, file: sqlite3.Connection, session_id: str, *,
                columns: Iterable[str] = session_file.TURN_OWNED_COLUMNS, position: bool = True) -> list[str]:
    """What the home file and the session's file do not hold alike, in the caller's snapshot of each: the message
    rows (their count and a digest of every column both files have, the display fields among them), ``columns`` of
    the session row, the tool attempts, the usage rows, and with ``position`` the version the home file says it
    copied against the file's own."""
    found = []
    shared = sorted(set(_columns(home, "messages")) & set(_columns(file, "messages")))
    if _digest(home, session_id, shared) != _digest(file, session_id, shared):
        found.append("messages")
    names = sorted(set(columns) & set(_columns(home, "sessions")) & set(_columns(file, "sessions")))
    select = f"SELECT {', '.join(names)} FROM sessions WHERE id = ?"
    rows = [conn.execute(select, (session_id,)).fetchone() for conn in (home, file)]
    if None in rows or tuple(rows[0]) != tuple(rows[1]):
        found.append("the session row")
    for name, sql in (("tool attempts", _ATTEMPTS), ("usage", _USAGE)):
        if {tuple(row) for row in home.execute(sql, (session_id,))} != {tuple(row) for row in file.execute(sql, (session_id,))}:
            found.append(name)
    if position:
        copied = home.execute("SELECT version FROM session_file_positions WHERE session_id = ?", (session_id,)).fetchone()
        if copied is None or copied[0] != file.execute("SELECT version FROM session_copy_clock").fetchone()[0]:
            found.append("the version")
    return found


def _sync_small(home: sqlite3.Connection, file: sqlite3.Connection, table: str, sql: str, session_id: str) -> None:
    """Make the session's rows of a small table in the home file those of its file."""
    names = _columns(home, table)
    theirs = {tuple(row[name] for name in names) for row in file.execute(sql, (session_id,))}
    ours = {tuple(row[name] for name in names) for row in home.execute(sql, (session_id,))}
    for row in ours - theirs:
        home.execute(f"DELETE FROM {table} WHERE {' AND '.join(f'{name} IS ?' for name in names)}", row)
    for row in theirs - ours:
        home.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", row)


def apply(home: sqlite3.Connection, file: sqlite3.Connection, session_id: str, path: Path) -> int:
    """Bring the home file up to the session's file, inside the caller's home write transaction and the caller's
    snapshot of the file; how many message rows changed. Rows go by id: inserted, updated where they differ, and
    deleted where the file no longer has them. Then the tool attempts, the usage rows, the prompt texts, the
    turn-owned columns of the session row and the position row. A row of the home file that is already the file's
    is not written, so applying twice changes nothing."""
    found = session_file.look(path)
    if found is None or home.execute(
            "SELECT 1 FROM sessions s JOIN session_file_positions p ON p.session_id = s.id WHERE s.id = ? AND "
            "s.file_state = 'file' AND p.device = ? AND p.inode = ?",
            (session_id, found.st_dev, found.st_ino)).fetchone() is None:
        # Another fold finished, or another heat made another file, since the caller read the registry.
        raise SessionFileRefused("state", f"the registry no longer names {path} as the file of session {session_id!r}")
    # The home file numbers its own rows above every block handed out, so a row of this session above the block the
    # file was given (its own record, not its id counter) that the file does not have was written to the home file
    # after the heat (no turn is routed to the file yet): it is not the file's to delete.
    above = session_file.block_of(file) + SESSION_ID_BLOCK
    names = [name for name in _columns(file, "messages") if name in _columns(home, "messages")]
    rest = [name for name in names if name != "id"]
    upsert = (f"INSERT INTO messages ({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) "
              f"ON CONFLICT (id) DO UPDATE SET {', '.join(f'{name} = excluded.{name}' for name in rest)} "
              "WHERE messages.session_id = excluded.session_id AND ("
              f"{' OR '.join(f'messages.{name} IS NOT excluded.{name}' for name in rest)})")
    shown, changed = {}, 0
    for row in file.execute(f"SELECT {', '.join(names)} FROM messages WHERE session_id = ? ORDER BY id", (session_id,)):
        shown[row["id"]] = (row["display_identity"], row["display_order"])
        changed += home.execute(upsert, tuple(row)).rowcount
    for (row_id,) in home.execute("SELECT id FROM messages WHERE session_id = ?", (session_id,)).fetchall():
        if row_id not in shown:
            if row_id >= above:
                raise SessionFileRefused("home_written", f"state.db holds message {row_id} of session {session_id!r}, "
                                                         f"written after the session went to {path}")
            changed += home.execute("DELETE FROM messages WHERE id = ?", (row_id,)).rowcount
    # After every insert, rewrite and delete: the home file's triggers clear or move a row's display slot (its own
    # and its peers') when a row's content or visibility changes, and the file already holds what they settle on.
    for row_id, *slot in home.execute("SELECT id, display_identity, display_order FROM messages WHERE session_id = ?",
                                      (session_id,)).fetchall():
        if tuple(slot) != shown[row_id]:
            home.execute("UPDATE messages SET display_identity = ?, display_order = ? WHERE id = ?", (*shown[row_id], row_id))
    _sync_small(home, file, "tool_attempts", _ATTEMPTS, session_id)
    _sync_small(home, file, "session_model_usage", _USAGE, session_id)
    session = file.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    for prompt_hash in _prompt_hashes(session):
        for row in file.execute("SELECT hash, prompt FROM system_prompts WHERE hash = ?", (prompt_hash,)):
            home.execute("INSERT OR IGNORE INTO system_prompts (hash, prompt) VALUES (?, ?)", tuple(row))
    owned = sorted(session_file.TURN_OWNED_COLUMNS & set(session.keys()) & set(_columns(home, "sessions")))
    before = home.execute("SELECT last_activity_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
    home.execute(f"UPDATE sessions SET {', '.join(f'{name} = ?' for name in owned)} WHERE id = ? AND ("
                 f"{' OR '.join(f'{name} IS NOT ?' for name in owned)})",
                 [*(session[name] for name in owned), session_id, *(session[name] for name in owned)])
    if before is not None and before[0] != session["last_activity_at"]:
        _recompute_effective_last_active_for_session(home, session_id)
    home.execute(_PUT_POSITION, (session_id, *_position(file, path)))
    return changed


def heat(admin: AdminFile, session_id: str, *, source: Optional[str] = None,
         on_step: Step = lambda step: None) -> SessionFileMove:
    """Make the file of a session the home file holds. With ``source`` a session the home file does not hold yet is
    made there first. ``on_step`` is called after each numbered step: ``heat:1`` the file is made, ``heat:2`` it holds
    the session, ``heat:3`` the registry names it."""
    started = time.monotonic()
    session_file.refuse_unsupported_system()
    path = session_file.path_for(admin.db_path.parent, session_id)

    def claim(conn: sqlite3.Connection) -> int:
        if (state := _state(conn, session_id)) is not None:
            raise SessionFileRefused("state", f"session {session_id!r} is already {state!r}")
        if not session_file.made(path.parent):
            raise SessionFileRefused("unprepared", f"{path.parent} is not there: run `hermes sessions prepare`")
        if session_file.look(path) is not None:  # what a heat that died, or a fold, left: no registry row names it
            session_file.to_trash(path)
        return session_blocks.take(conn, session_id)

    def copy(conn: sqlite3.Connection) -> int:
        if file.in_transaction:  # the read is being run again
            file.execute("ROLLBACK")
        file.execute("BEGIN IMMEDIATE")
        session = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        for prompt_hash in _prompt_hashes(session):
            _copy(conn, file, "system_prompts", "SELECT * FROM system_prompts WHERE hash = ?", (prompt_hash,))
        _copy(conn, file, "sessions", "SELECT * FROM sessions WHERE id = ?", (session_id,))
        rows = _copy(conn, file, "messages", "SELECT * FROM messages WHERE session_id = ? ORDER BY id", (session_id,))
        _copy(conn, file, "tool_attempts", _ATTEMPTS, (session_id,))
        _copy(conn, file, "session_model_usage", _USAGE, (session_id,))
        # After the rows, so each is in the file as the home file has it: the triggers and the journal see what is
        # written from here on, and a row that was there already costs the journal nothing.
        for statement in session_file.schema_statements()[1]:
            file.execute(statement)
        session_copy.prepare(file)
        file.execute("COMMIT")
        return rows

    def register(conn: sqlite3.Connection) -> None:
        if position[:2] != _position(reader, path)[:2]:
            raise SessionFileRefused("changed", f"{path} is not the file this heat made")
        if found := differences(conn, reader, session_id, columns=_columns(conn, "sessions"), position=False):
            raise SessionFileRefused("changed", f"session {session_id!r} was written while it was copied "
                                                f"({', '.join(found)}): heat it again")
        if conn.execute("UPDATE sessions SET file_state = 'file' WHERE id = ? AND file_state IS NULL",
                        (session_id,)).rowcount != 1:
            raise SessionFileRefused("state", f"session {session_id!r} is no longer in the home file alone")
        conn.execute(_PUT_POSITION, (session_id, *position))

    with admin._writer("heat_session") as holder:
        holder._read_retrying_ioerr(session_blocks.require_home)  # before a session row is made for it
        if source is not None:
            _insert_session_row(holder, session_id, source)
        file = session_file.create(path, session_id, holder._execute_write(claim))
        try:
            on_step("heat:1")
            rows = holder._read_retrying_ioerr(copy)
            position = _position(file, path)
        finally:
            file.close()
        session_file.full_flush(path)
        on_step("heat:2")
        try:
            with closing(session_file.open_reader(path, session_id)) as reader:
                holder._execute_write(register)
        except SessionFileRefused:
            _put_aside(holder, session_id, path, position)
            raise
        on_step("heat:3")
    return SessionFileMove(session_id, "heated", rows, time.monotonic() - started)


def _put_aside(holder, session_id: str, path: Path, position: tuple) -> None:
    """Trash the file a refused heat made: only that file (another heat may have put its own at the path), and only
    while no registry row names the session's file, both read under the home file's write lock."""
    def unnamed(conn: sqlite3.Connection) -> None:
        found = session_file.look(path)
        if found is not None and (found.st_dev, found.st_ino) == position[:2] and _state(conn, session_id) is None:
            session_file.to_trash(path)

    holder._execute_write(unnamed)


def _begin(file: sqlite3.Connection) -> bool:
    try:
        file.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if is_sqlite_lock_error(exc):
            return False
        raise
    return True


def fold(admin: AdminFile, session_id: str, *, offline: bool = False,
         on_step: Step = lambda step: None) -> SessionFileMove:
    """Check a session's file back in. ``busy`` (nothing changed) when another connection is writing the file.
    ``offline`` is for a home whose processes are stopped: the file is read through a read-only connection and is not
    marked. ``on_step``: ``fold:1`` the file is marked, ``fold:2`` the home file holds what the file holds, ``fold:3``
    the registry says so, ``fold:4`` the file is checkpointed and closed. ``sweep`` renames the file into ``.trash/``
    ``TRASH_GRACE_S`` later."""
    started = time.monotonic()
    path = session_file.path_for(admin.db_path.parent, session_id)
    if (state := state_of(admin, session_id)) != "file":
        raise SessionFileRefused("state", f"session {session_id!r} is {state!r}, not in a file of its own")
    busy = SessionFileMove(session_id, "busy", 0, 0.0)
    try:
        file = (session_file.open_reader(path, session_id) if offline
                else session_file.open_writer(path, session_id, busy_s=0.0))
    except SessionFileMissing:
        logger.error("session %s is registered in a file of its own and %s is not there; it is not made again",
                     session_id, path)
        raise
    except SessionFileDamaged:
        _give_up(admin, session_id, path)
        raise
    except sqlite3.OperationalError as exc:
        if not is_sqlite_lock_error(exc):
            raise
        return busy
    with closing(file):
        if offline:
            file.execute("BEGIN")
        else:
            if not _begin(file):
                return busy
            file.execute("INSERT INTO session_file_retired (retired_at) SELECT ? WHERE NOT EXISTS "
                         "(SELECT 1 FROM session_file_retired)", (time.time(),))
            file.execute("COMMIT")
            on_step("fold:1")
            # Held to the end: no writer gets in between what is applied, what is compared and the registry's word.
            if not _begin(file) or file.execute("SELECT 1 FROM session_file_retired").fetchone() is None:
                return busy  # a writer has it, or opened it in between and cleared the mark
        try:
            health = file.execute("PRAGMA quick_check").fetchone()[0]
        except sqlite3.DatabaseError as exc:
            if (health := session_file.damage(exc)) is None:
                raise  # a read that failed for another reason says nothing about the file: it stays the truth
        if health != "ok":
            file.close()
            _give_up(admin, session_id, path)
            raise SessionFileDamaged(session_id, path, health)
        rows = _check_in(admin, session_id, path, file, offline, on_step)
    on_step("fold:4")
    return SessionFileMove(session_id, "folded", rows, time.monotonic() - started)


def _check_in(admin: AdminFile, session_id: str, path: Path, file: sqlite3.Connection, offline: bool,
              on_step: Step) -> int:
    def settle(conn: sqlite3.Connection) -> list[str]:
        found = differences(conn, file, session_id)
        if not found:
            conn.execute("UPDATE sessions SET file_state = NULL WHERE id = ? AND file_state = 'file'", (session_id,))
            conn.execute("DELETE FROM session_file_positions WHERE session_id = ?", (session_id,))
        return found

    def stop(why: str) -> None:
        if not offline:
            file.execute("DELETE FROM session_file_retired")
        file.execute("COMMIT")
        logger.error("fold of session %s stopped: %s; the session stays in its file", session_id, why)

    with admin._writer("fold_session") as holder:
        try:
            rows = holder._execute_write(lambda conn: apply(conn, file, session_id, path))
        except SessionFileRefused as exc:
            stop(str(exc))
            raise
        on_step("fold:2")
        found = holder._execute_write(settle)
    if found:
        stop(f"the home file and {path} differ in {', '.join(found)}")
        raise SessionFileRefused("differs", f"the home file and {path} differ in {', '.join(found)}")
    on_step("fold:3")
    file.execute("COMMIT")
    if not offline:
        session_file.checkpoint(file)
    return rows


def _give_up(admin: AdminFile, session_id: str, path: Path) -> None:
    """A file that cannot be read: the session keeps what the home file holds and the file is kept in ``.trash/``."""
    def release(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE sessions SET file_state = NULL WHERE id = ? AND file_state = 'file'", (session_id,))
        conn.execute("DELETE FROM session_file_positions WHERE session_id = ?", (session_id,))

    with admin._writer("fold_session") as holder:
        holder._execute_write(release)
    kept = session_file.to_trash(path, suffix=".damaged")
    logger.error("the file of session %s is damaged and was kept as %s; the session has what state.db holds",
                 session_id, kept)


def release(admin: AdminFile, session_id: str, *, dry_run: bool = False) -> SessionFileRelease:
    """Give a session whose file is gone, or holds 0 bytes, back to the home file, in ONE home transaction, with what
    the home file holds. What the file was given after the version the home file was brought up to is lost with the
    file. With ``dry_run`` nothing changes: the answer is what the release would leave, after the same refusals."""
    path = session_file.path_for(admin.db_path.parent, session_id)
    empty: list[tuple[int, int]] = []

    def give_back(conn: sqlite3.Connection) -> SessionFileRelease:
        if (state := _state(conn, session_id)) != "file":
            raise SessionFileRefused("state", f"session {session_id!r} is {state!r}, not in a file of its own")
        if (found := session_file.look(path)) is not None:
            if found.st_size:
                raise SessionFileRefused("present", f"{path} is there: fold the session instead")
            empty[:] = [(found.st_dev, found.st_ino)]
        copied = conn.execute("SELECT version FROM session_file_positions WHERE session_id = ?", (session_id,)).fetchone()
        rows, last_id = conn.execute("SELECT COUNT(*), MAX(id) FROM messages WHERE session_id = ?", (session_id,)).fetchone()
        if not dry_run:
            conn.execute("UPDATE sessions SET file_state = NULL WHERE id = ?", (session_id,))
            conn.execute("DELETE FROM session_file_positions WHERE session_id = ?", (session_id,))
        return SessionFileRelease(session_id, rows, last_id, copied[0] if copied else None)

    with admin._writer("release_session_file") as holder:
        if dry_run:
            return holder._read_retrying_ioerr(give_back)
        released = holder._execute_write(give_back)
        if empty:  # the registry row went first; only that file, and only while no new heat has registered one
            _put_aside(holder, session_id, path, empty[0])
    logger.error("session %s was given back to state.db without its file %s: what the file held after version %s is lost",
                 session_id, path, released.version)
    return released


def sweep(admin: AdminFile, *, now: Optional[float] = None) -> dict[str, int]:
    """Move into ``.trash/`` each file no registry row names: one a fold marked after ``TRASH_GRACE_S``, any other
    after ``TRASH_KEEP_S``; and delete what has been in ``.trash/`` for ``TRASH_KEEP_S`` (a damaged file is kept)."""
    now = time.time() if now is None else now
    sessions = admin.db_path.parent / "sessions"
    done = {"trashed": 0, "deleted": 0}
    if not session_file.made(sessions / ".trash"):
        return done

    def age(path: Path) -> float:
        """Seconds since ``path`` was written; below every grace for a file that is gone."""
        found = session_file.look(path)
        return -1.0 if found is None else now - found.st_mtime

    def unnamed(conn: sqlite3.Connection, path: Path) -> bool:
        row = (conn.execute("SELECT file_state FROM sessions WHERE id = ?", (path.stem,)).fetchone()
               if has_session_file_home(conn) else None)  # an unprepared store names no file
        if (row is not None and row[0] is not None) or age(path) < 0:
            return False
        grace = session_file.TRASH_GRACE_S if session_file.retired(path, path.stem) else session_file.TRASH_KEEP_S
        if age(path) <= grace:
            return False
        session_file.to_trash(path)
        return True

    named = set(sessions_in_files(admin))
    with admin._writer("sweep_session_files") as holder:
        for path in sorted(sessions.glob("[0-9a-f][0-9a-f]/*.db")):
            if path.stem not in named and age(path) > session_file.TRASH_GRACE_S:
                # Under the home file's write lock: no heat registers the file while it is looked at and moved.
                done["trashed"] += holder._execute_write(lambda conn, path=path: unnamed(conn, path))
    for path in (sessions / ".trash").iterdir():
        if (".damaged" not in path.name and not path.name.endswith(("-wal", "-shm"))
                and age(path) > session_file.TRASH_KEEP_S):
            for side in ("", "-wal", "-shm"):
                path.with_name(path.name + side).unlink(missing_ok=True)
            done["deleted"] += 1
    return done
