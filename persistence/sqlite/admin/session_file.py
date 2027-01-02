"""A session's own SQLite file (the ``sqlite-sessions`` provider): where it is, what it holds and how it is opened.

``<home>/sessions/<2 hex>/<session id>.db``; the two digits are the first byte of SHA-256 of the id. ``prepare_home``
makes ``sessions/`` and its 256 directories once; none is made on demand. ONE function makes a file, ``create``, under
a name of the heat's own (``heating_path``), and ``publish`` gives it the session's name once it is whole;
``session_move.heat`` is their only caller: every other open is of a file that is there and raises
``SessionFileMissing`` when it is not. The file holds the tables a turn writes, declared as the home file declares them
(``schema_statements``), one ``sessions`` row, the session-copy journal and its own version stamp. Which sessions have a
file is the home file's word (``sessions.file_state``), never the directory's. The turns of a session in
a file reach it through ``_session_router``.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import logging
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from hermes_cli.sqlite_safe_read import has_live_connection
from hermes_constants import mkdir_under_hermes_home
from persistence.core.admin import SESSION_ID_BLOCK
from persistence.core.errors import SessionFileDamaged, SessionFileMissing, SessionFileRefused
from sqlite_support import (
    _path_on_network_fs, apply_database_pragmas, apply_wal_with_fallback, is_sqlite_wal_reset_vulnerable,
    path_on_cross_vm_fs, read_only_db_uri, writer_autocheckpoint_enabled,
)
from storage_errors import is_sqlite_lock_error

from .._holder import _ensure_test_isolation
from .._schema_ddl import DEFERRED_INDEX_SQL, MESSAGE_ARCHIVE_TRIGGERS, MESSAGE_INPUT_TRIGGERS, PLATFORM_MSG_ID_INDEX_SQL, SCHEMA_SQL
from .._state import readpool
from .._state.dbfile import _connect_tracked_db
from ..conversation._store.uid_projection import UID_INDEX_SQL
from . import session_copy

logger = logging.getLogger("hermes_state")

#: Descriptors one connection that writes a session file holds: the file, its WAL and its shared memory.
FDS_PER_WRITER = 3
OPEN_FILES_CAP = 64
#: The automatic checkpoint of a writer is off, and a session in use keeps its writer open for days.
CHECKPOINT_EVERY_WRITES = 50
#: ``prepare_home`` refuses a process with fewer free descriptors.
PREPARE_FREE_FDS = 400
#: A file checked back in is renamed into ``.trash/`` this long after; a file no registry row names, and a file in
#: ``.trash/``, after ``TRASH_KEEP_S``.
TRASH_GRACE_S, TRASH_KEEP_S = 600, 86_400
_LABEL = "session file"
_TABLES = ("schema_version", "system_prompts", "sessions", "messages", "tool_attempts", "session_model_usage",
           "compression_locks", "session_turn_leases")
_INDEXES = ("idx_messages_session_uid", "idx_messages_session_any_uid", "idx_messages_platform_msg_id",
            "idx_messages_display_identity", "idx_messages_display_page")
# One row while the file is being checked back in (``session_move.fold``): a writer that still holds a handle reads
# the registry again before its next write.
_RETIRED_SQL = "CREATE TABLE session_file_retired (retired_at REAL NOT NULL)"
# The message-id block the file was given when it was made: one row, written by ``create`` and never changed. It is
# the record of which ids are the file's; nothing derives the block from the id counter. A row numbered outside it is
# undone before its statement ends (``_BLOCK_TRIGGER_SQL``, made with the other triggers once the copied rows are in).
# ``heat``: a random number the heat that made the file drew, written here and in the home file (``heat_of``).
_BLOCK_SQL = "CREATE TABLE session_file_block (first_id INTEGER NOT NULL, heat INTEGER)"
_BLOCK_FULL = "session_file_block_full"
_BLOCK_TRIGGER_SQL = (
    "CREATE TRIGGER messages_id_block AFTER INSERT ON messages WHEN new.id NOT BETWEEN "
    "(SELECT first_id FROM session_file_block) AND "
    f"(SELECT first_id FROM session_file_block) + {SESSION_ID_BLOCK - 1} "
    f"BEGIN SELECT RAISE(ABORT, '{_BLOCK_FULL}'); END")
# The same for a row whose id is changed: without it an UPDATE could move a row out of the block.
_BLOCK_UPDATE_TRIGGER_SQL = (
    "CREATE TRIGGER IF NOT EXISTS messages_id_block_update AFTER UPDATE OF id ON messages WHEN new.id NOT BETWEEN "
    "(SELECT first_id FROM session_file_block) AND "
    f"(SELECT first_id FROM session_file_block) + {SESSION_ID_BLOCK - 1} "
    "BEGIN SELECT RAISE(ABORT, 'session_file_block: a message id of this file stays inside its block'); END")
# A tool attempt is written with no message, session or usage row written, and the triggers of ``session_copy`` do
# not follow ``tool_attempts``. Without these the file would stay at the version a fold recorded for it
# (``session_blocks.settle``), and a file with an attempt the home file lacks would pass for what that fold left.
_ATTEMPT_TICK_SQL = tuple(
    f"CREATE TRIGGER IF NOT EXISTS session_file_attempt_{verb} AFTER {verb.upper()} ON tool_attempts BEGIN "
    f"{session_copy.TICK} END" for verb in ("insert", "update", "delete"))
# _MIGRATIONS[n - 1] takes a file from version n to n + 1. A migration only adds.
_MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (_BLOCK_UPDATE_TRIGGER_SQL,), ("ALTER TABLE session_file_block ADD COLUMN heat INTEGER",), _ATTEMPT_TICK_SQL)
FILE_VERSION = len(_MIGRATIONS) + 1

#: Every other column: its truth is the home file's row, whatever the session's file says.
CONTROL_OWNED_COLUMNS = frozenset({
    "id", "runtime_revision", "runtime_generation", "source", "created_source", "user_id", "session_key", "chat_id",
    "chat_type", "thread_id", "display_name", "origin_json", "expiry_finalized", "model", "model_config",
    "parent_session_id", "started_at", "effective_last_active", "ended_at", "end_reason", "cwd", "git_branch",
    "git_repo_root", "git_metadata_generation", "title", "title_source", "handoff_state", "handoff_platform",
    "handoff_error", "profile_name", "transport_profile", "archived", "auto_archived", "pinned", "hidden",
    "last_read_at", "project_id", "file_state",
})


def path_for(home: Path, session_id: str) -> Path:
    """Where the file of ``session_id`` is under ``home``. An id that is not its own file name is refused: two ids
    could otherwise name one file."""
    from tools.delegation_unit_store import unit_store_dir  # the one file-name rule; tools/ imports this backend's door

    if not session_id or unit_store_dir(home, session_id).name != session_id:
        raise SessionFileRefused("name", f"session id {session_id!r} cannot name a session file")
    return Path(home) / "sessions" / hashlib.sha256(session_id.encode()).hexdigest()[:2] / f"{session_id}.db"


@lru_cache(maxsize=1)
def schema_statements() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(tables and indexes, triggers)`` of a session file, those on ``messages`` each as the home file's DDL
    declares it: no index on ``sessions``, no full-text table or trigger, no list-revision trigger, no control
    table, no list of the files its messages name. The last five triggers are the file's own: two keep the ids of
    its rows inside its block, three move its version on at a write of a tool attempt (``_ATTEMPT_TICK_SQL``)."""
    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(SCHEMA_SQL)
        reference.executescript(DEFERRED_INDEX_SQL)
        reference.execute(PLATFORM_MSG_ID_INDEX_SQL)
        reference.execute(UID_INDEX_SQL)
        rows = reference.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL").fetchall()
    finally:
        reference.close()
    declared = {name: sql for _, name, _, sql in rows}
    return (tuple(declared[name] for name in (*_TABLES, *_INDEXES)),
            (*(sql for kind, name, table, sql in rows if kind == "trigger" and table == "messages"
               and name not in (*MESSAGE_ARCHIVE_TRIGGERS, *MESSAGE_INPUT_TRIGGERS)), _BLOCK_TRIGGER_SQL, _BLOCK_UPDATE_TRIGGER_SQL, *_ATTEMPT_TICK_SQL))


def table_names() -> frozenset[str]:
    """Every table a session's file can have, SQLite's own id counter among them: a database that holds any other
    table is not one a heat made."""
    return frozenset({*_TABLES, "session_file_retired", "session_file_block", "sqlite_sequence",
                      *session_copy.TABLE_NAMES})


def look(path: Path) -> Optional[os.stat_result]:
    """What is at ``path``; None ONLY when its directory is there and holds no entry of that name. Anything else is
    not an answer and is refused, so no caller clears a registry row, releases a session or moves a file on it: a look
    that fails another way (no search permission, an I/O error), a link to nothing at ``path``, and a directory that
    is itself missing or a link to nothing (a volume that is not mounted). Every "is the file there" of this module
    and ``session_move`` is this call."""
    try:
        return os.stat(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise SessionFileRefused("unknown", f"cannot tell whether {path} is there ({exc}); nothing was changed") from exc
    try:
        os.lstat(path)
        why = "it is a link to nothing"
    except FileNotFoundError:
        try:
            os.stat(path.parent)
            return None
        except OSError as exc:
            why = f"its directory cannot be read: {exc}"
    except OSError as exc:
        why = str(exc)
    raise SessionFileRefused("unknown", f"cannot tell whether {path} is there ({why}); nothing was changed")


def made(directory: Path) -> bool:
    """Whether a directory ``prepare_home`` makes has been made: False only when nothing at all is at its path."""
    try:
        os.lstat(directory)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SessionFileRefused("unknown", f"cannot tell whether {directory} is there ({exc}); nothing was changed") from exc
    return True


def _itself(path: Path, kind: Callable[[int], bool]) -> bool:
    """Whether what is at ``path`` is of ``kind`` (``stat.S_ISDIR``, ``stat.S_ISREG``) itself, not a link to one."""
    try:
        return kind(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SessionFileRefused("unknown", f"cannot tell whether {path} is there ({exc}); nothing was changed") from exc


def _linkable(home: Path, session_ids: Iterable[str] = ()) -> Iterator[Path]:
    """Each place of ``home`` a session file is reached through or lies at: ``sessions/``, ``.trash`` and the shards in
    it, the files of ``session_ids``, every file of ``.trash`` and every database of a shard. What has a known name is
    given by that name, whatever a listing says: a folder that may not be listed (mode 0111) is still gone through. The
    rest is found by listing, names matched in any case: a Mac's disk opens a shard ``E8`` as ``e8``. A folder is listed
    only after it was given, so a caller that stops at a link lists nothing behind one."""
    def entries(folder: Path) -> list[Path]:
        try:
            return sorted(folder.iterdir())
        except OSError:
            return []

    yield (sessions := home / "sessions")
    known = [sessions / name for name in (".trash", *(f"{byte:02x}" for byte in range(256)))]
    yield from known
    for session_id in session_ids:
        with suppress(SessionFileRefused):  # an id that is no file name has no file
            yield path_for(home, session_id)
    for folder in dict.fromkeys((*known, *entries(sessions))):
        trash = (name := folder.name.casefold()) == ".trash"
        if trash or re.fullmatch("[0-9a-f]{2}", name):
            yield folder
            yield from (path for path in entries(folder) if trash or path.name.casefold().endswith(".db"))


def _leads_somewhere(path: Path) -> bool:
    """Whether ``path`` is a symbolic link and what it leads to is there."""
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode) and bool(os.stat(path))
    except OSError:
        return False


def refuse_links(home: Path, session_ids: Iterable[str] = (), *, broken: bool = False) -> None:
    """Refuse a home where one of these places (``_linkable``) is a symbolic link that leads somewhere: what is behind it
    may be another home's, and a verb that makes, moves or deletes a session's file would do that there. Every such verb
    asks this first but ``fold``, the way back to ``state.db``, and names the sessions it is about (``session_ids``). A
    link to nothing (a volume that is not mounted), and a place that may not be looked at, are refused only with
    ``broken``: nothing can be done through either, and the verb that meets one answers ``unknown`` for that session and
    goes on with the others."""
    for path in _linkable(home, session_ids):
        if _itself(path, stat.S_ISLNK) if broken else _leads_somewhere(path):
            raise _linked(path, "nothing was changed")


def _linked(path: Path, done: str) -> SessionFileRefused:
    return SessionFileRefused("linked", f"{path} is a symbolic link: session files must live inside the home; "
                                        f"{done}. Put the folder or file itself there")


def refuse_link_at(path: Path) -> None:
    """``refuse_links`` for the one file at ``path``, asked again by a verb that is under way: a link may have been put
    there since. Asked AFTER a look at ``path``, so what the look found was the home's own."""
    for place in (path.parent.parent, path.parent, path):
        if _leads_somewhere(place):
            raise _linked(place, "nothing was done through it")


def _open_folder(place: Path, *, within: Optional[int] = None, follow: bool = False) -> int:
    """A descriptor of the folder ``place`` (by its name in the folder ``within``), which may be no link unless
    ``follow``. ``O_PATH``, where the system has it, opens a folder that may not be listed too."""
    flags = os.O_DIRECTORY | getattr(os, "O_PATH", os.O_RDONLY) | (0 if follow else os.O_NOFOLLOW)
    try:
        return os.open(place if within is None else place.name, flags, dir_fd=within)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _linked(place, "nothing was done through it") from exc
        raise SessionFileRefused("unknown", f"{place} cannot be opened ({exc}); nothing was changed") from exc


@contextmanager
def inside(folder: Path, *, follow: bool = False) -> Iterator[int]:
    """A descriptor of ``folder``, a folder of ``sessions/``, to make, rename and delete files by their names in it
    (``dir_fd``): what is done so stays in that very folder, whatever is put at its path meanwhile. Neither it nor
    ``sessions/`` may be a link, unless ``follow`` (a fold, the way back out of a linked home). SQLite opens files by
    path only, so this does not hold for the files it makes itself. ``FileNotFoundError`` when it is not there."""
    refuse_unsupported_system()
    sessions = _open_folder(folder.parent, follow=follow)
    try:
        descriptor = _open_folder(folder, within=sessions, follow=follow)
    finally:
        os.close(sessions)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def refuse_unsupported_system() -> None:
    if sys.platform == "win32":
        raise SessionFileRefused("host", "session files are not supported on Windows yet")


def _connect(path: Path, session_id: str, *, write: bool, busy_s: float, new: bool = False) -> sqlite3.Connection:
    _ensure_test_isolation(path)
    try:
        if (found := look(path)) is None:
            raise SessionFileMissing(session_id, path)
        if not found.st_size and not new:
            # What a cut-off write or a restore leaves. SQLite would open it as a database with no table; it is not
            # proof the session's rows are gone, so nothing gives the session up on it.
            raise SessionFileRefused("empty", (
                f"{path} is there and holds nothing; nothing was changed. `hermes sessions release {session_id} "
                "--accept-loss` gives the session back to state.db with what state.db holds"))
        conn = _connect_tracked_db(path.as_uri() + "?mode=rw" if write else read_only_db_uri(path), tracking_path=path,
                                   uri=True, check_same_thread=False, timeout=busy_s, isolation_level=None)
    except sqlite3.OperationalError as exc:
        if look(path) is None:  # gone between the look and the open
            raise SessionFileMissing(session_id, path) from exc
        raise SessionFileRefused("unknown", f"{path} is there and cannot be opened ({exc}); nothing was changed") from exc
    conn.row_factory = sqlite3.Row
    return conn


def _configure_writer(conn: sqlite3.Connection) -> None:
    """A store writer's settings, set by the code that sets them for ``state.db``. Foreign keys are off: the parent
    session's row is not in the file."""
    if apply_wal_with_fallback(conn, db_label=_LABEL) != "wal":
        raise SessionFileRefused("host", wal_refusal())
    apply_database_pragmas(conn, db_label=_LABEL)
    if not writer_autocheckpoint_enabled():
        conn.execute("PRAGMA wal_autocheckpoint=0")  # the writer checkpoints itself: ``checkpoint``
    conn.execute("PRAGMA foreign_keys=OFF")


def wal_refusal() -> str:
    if is_sqlite_wal_reset_vulnerable():
        return (f"this interpreter's SQLite {sqlite3.sqlite_version} has the WAL-reset bug, so it is not given WAL: "
                "session files need SQLite 3.51.3 or later (card t_b61f9f3b)")
    return "this home's file system or database.journal_mode does not give WAL, which session files need"


def damage(exc: BaseException) -> Optional[str]:
    """What is wrong with the file when ``exc`` says it cannot be read as one; None for a lock or any other failure."""
    if not isinstance(exc, sqlite3.DatabaseError) or is_sqlite_lock_error(exc):
        return None
    return None if isinstance(exc, sqlite3.OperationalError) and "no such" not in str(exc) else str(exc)


def _set_up(conn: sqlite3.Connection, path: Path, session_id: str, steps: Callable[[], object]) -> sqlite3.Connection:
    """``conn`` after ``steps``; closed (an open transaction rolled back) when they fail, with a file that cannot be
    read as a session file raised as ``SessionFileDamaged``."""
    try:
        steps()
    except BaseException as exc:
        conn.close()
        if (detail := damage(exc)) is not None:
            raise SessionFileDamaged(session_id, path, detail) from exc
        raise
    return conn


def _check(conn: sqlite3.Connection, path: Path, session_id: str) -> int:
    """The file's version, after a look that it is the file of ``session_id``."""
    ids = [row[0] for row in conn.execute("SELECT id FROM sessions")]
    version = conn.execute("SELECT version FROM schema_version").fetchone()
    if ids != [session_id] or version is None:
        raise sqlite3.DatabaseError(f"it holds the sessions {ids!r}")
    if version[0] > FILE_VERSION:
        raise SessionFileRefused("version", f"{path} is of version {version[0]}; this release reads up to {FILE_VERSION}")
    return version[0]


def heating_path(path: Path, heat: int) -> Path:
    """Where the heat numbered ``heat`` makes the file it will publish at ``path``: a name in the same directory
    that no other heat, no reader of ``sessions/<2 hex>/*.db`` and no sweep of session files takes for a session's
    file. A heat never makes its file at the session's path: a second heat of the session (another process) may
    move what it finds there to the trash, and SQLite opens a file's WAL by NAME, so the first heat's connection
    would then write into the WAL of the file the second made at that path."""
    return path.with_name(f".{path.name}.{heat}.heating")


def heated_session(made: Path) -> Optional[str]:
    """The session a heat's own name for its file is for; None for a file ``heating_path`` could not have made,
    by its whole name and the shard it lies in: any other hidden ``*.heating`` file is not this store's."""
    stem, _, number = made.name.removesuffix(".heating").rpartition(".")
    if not (stem.startswith(".") and stem.endswith(".db") and number.isdigit()):
        return None
    session_id = stem[1:-len(".db")]
    try:
        return session_id if heating_path(path_for(made.parents[2], session_id), int(number)) == made else None
    except SessionFileRefused:
        return None


def create(path: Path, session_id: str, first_message_id: int, heat: int) -> sqlite3.Connection:
    """Make the file of one session at ``path`` (``heating_path``) and return its writer; ``messages`` numbers its
    rows from ``first_message_id`` and ``heat`` is the number of the heat that makes it (``heat_of``).
    ``session_move.heat`` is the only caller. The file must not be there and its directory must be."""
    _ensure_test_isolation(path)
    try:
        with inside(path.parent) as shard:
            os.close(os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=shard))
    except FileNotFoundError as exc:
        raise SessionFileRefused("unprepared", f"{path.parent} is not there: run `hermes sessions prepare`") from exc
    conn = _connect(path, session_id, write=True, busy_s=1.0, new=True)

    def steps() -> None:
        conn.execute("PRAGMA page_size=4096")
        _configure_writer(conn)
        conn.execute("BEGIN IMMEDIATE")
        for statement in (*schema_statements()[0], _RETIRED_SQL, _BLOCK_SQL):
            conn.execute(statement)
        conn.execute("INSERT INTO session_file_block (first_id, heat) VALUES (?, ?)", (first_message_id, heat))
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (FILE_VERSION,))
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('messages', ?)", (first_message_id - 1,))
        conn.execute("COMMIT")
        _fsync_dir(path.parent)

    try:
        return _set_up(conn, path, session_id, steps)
    except BaseException:
        discard(path)  # this call made it, under a name only this heat uses
        raise


def discard(made: Path) -> None:
    """Unlink a heat's own name for its file (``heating_path``) with its WAL and shared memory. Never a session's
    path: by that name the file may be another heat's, registered. Behind a link put there since, nothing is unlinked."""
    try:
        with inside(made.parent) as shard:
            for side in ("", "-wal", "-shm"):
                with suppress(FileNotFoundError):
                    os.unlink(f"{made.name}{side}", dir_fd=shard)
    except FileNotFoundError:
        pass  # the folder is gone, and the file with it
    except SessionFileRefused as exc:
        logger.warning("%s was not removed: %s", made, exc)


def remove_aside(path: Path, was: Optional[os.stat_result], sides: Iterable[str]) -> bool:
    """Unlink the set-aside file ``path`` with its ``sides``; False, with nothing unlinked, when the file of that name in
    the home's own ``.trash/`` is not the one that was looked at (``was``)."""
    with inside(path.parent) as trash:
        try:
            found = os.stat(path.name, dir_fd=trash, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if was is None or (found.st_dev, found.st_ino) != (was.st_dev, was.st_ino):
            return False
        for side in ("", *sides):
            with suppress(FileNotFoundError):
                os.unlink(f"{path.name}{side}", dir_fd=trash)
    return True


def publish(made: Path, path: Path, which: tuple[int, int]) -> None:
    """Give the finished file ``made``, which no connection writes, the session's name ``path``: one hard link,
    which fails when the name is taken, so no file already there is ever replaced. What has the name then is the very
    file the caller read (``which``: its device and inode), or nothing keeps it: no link is followed, and anything put
    at ``made`` since is refused. The caller holds the home file's write lock and unlinks ``made``
    afterwards (``discard``). A WAL or shared-memory file at ``path`` that belongs to no file (the file it was written
    for was moved without it) goes to the trash first: SQLite would replay it into the file published here."""
    if any(look(Path(f"{path}{side}")) is not None for side in ("-wal", "-shm")) and look(path) is None:
        to_trash(path)
    with inside(path.parent) as shard:
        def at(name: str) -> tuple[int, int, bool]:
            found = os.stat(name, dir_fd=shard, follow_symlinks=False)
            return found.st_dev, found.st_ino, stat.S_ISREG(found.st_mode)

        try:
            os.link(made.name, path.name, src_dir_fd=shard, dst_dir_fd=shard, follow_symlinks=False)
        except FileExistsError as exc:
            if at(path.name) != (*which, True):  # not this publication, run again
                raise SessionFileRefused("changed", (
                    f"{path} is there, put by another heat or a restore since this heat began; nothing of it was "
                    "changed: heat the session again")) from exc
        else:
            if (found := at(path.name)) != (*which, True):
                if found == at(made.name):  # the name this call gave; anything else was put there since, and stays
                    os.unlink(path.name, dir_fd=shard)
                raise SessionFileRefused("changed", f"{made} or {path} was replaced while this heat published it; it was "
                                                    "not registered: heat the session again")
    _fsync_dir(path.parent)


def open_writer(path: Path, session_id: str, *, busy_s: float = 1.0,
                registered: Optional[Callable[[], Optional[int]]] = None) -> sqlite3.Connection:
    """Open for writing a file that is there. It is brought to this release's version first, in one BEGIN IMMEDIATE
    before any other statement on its tables. With ``registered`` (the generation the registry names for the session,
    read under the file's write lock) a mark left by a ``fold`` that died is cleared, and a file the registry does not
    name, one an earlier heat made among them, is refused."""
    conn = _connect(path, session_id, write=True, busy_s=busy_s)

    def steps() -> None:
        _configure_writer(conn)
        conn.execute("BEGIN IMMEDIATE")
        version = _check(conn, path, session_id)
        if registered is not None:
            if registered() != block_of(conn):
                raise SessionFileRefused("state", f"{path} is not the file the registry names for session {session_id!r}")
            conn.execute("DELETE FROM session_file_retired")
        for statements in _MIGRATIONS[version - 1:]:
            for statement in statements:
                conn.execute(statement)
        conn.execute("UPDATE schema_version SET version = ? WHERE version <> ?", (FILE_VERSION, FILE_VERSION))
        conn.execute("COMMIT")

    return _set_up(conn, path, session_id, steps)


def open_reader(path: Path, session_id: str) -> sqlite3.Connection:
    """A read-only connection that never waits for a lock (the caller skips and comes back), reads every version up to
    this release's and never migrates: what a process that does not own the file opens."""
    conn = _connect(path, session_id, write=False, busy_s=0.0)
    return _set_up(conn, path, session_id, lambda: _check(conn, path, session_id))


def block_of(conn: sqlite3.Connection) -> int:
    """The first id of the block the file was given when it was made, read from its record. No two files of a home
    were given the same block, and a copy of the file carries it: it is the file's generation, the one thing the
    registry (``session_file_positions.generation``) names a session's file by."""
    return conn.execute("SELECT first_id FROM session_file_block").fetchone()[0]


def heat_of(conn: sqlite3.Connection) -> Optional[int]:
    """The number of the heat that made the file: drawn at random by that heat and written once, here and in the
    home file (``session_id_blocks.heat``, ``session_file_positions.heat``). A block does not name a heat: a
    ``state.db`` put back from before a heat hands the same block to the next one. Every step that moves, deletes
    or writes over a file, or brings one home, compares this number. None for a file made before it was kept."""
    if "heat" not in {row[1] for row in conn.execute("PRAGMA table_info('session_file_block')")}:
        return None
    return conn.execute("SELECT heat FROM session_file_block").fetchone()[0]


def checkpoint(conn: sqlite3.Connection) -> None:
    """The writer's own checkpoint (its automatic one is off): the whole WAL into the file, then an empty WAL."""
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


def full_flush(path: Path) -> None:
    """Have the drive put ``path`` on stable storage: F_FULLFSYNC on macOS, where a commit's fsync does not survive a
    power cut. It flushes the whole drive. A no-op on every other system. The caller holds no connection to ``path``
    in this process: opening and closing a file cancels the POSIX locks of every connection the process has on it."""
    if sys.platform != "darwin":
        return
    import fcntl  # not on Windows, and this module is loaded with the backend on every system

    descriptor = os.open(path, os.O_RDONLY)
    try:
        fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
    finally:
        os.close(descriptor)


def _fsync_dir(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def trash_name(trash: Path, name: str, suffix: str = "") -> Path:
    """A name in ``trash`` for the file called ``name`` that nothing there has: the time in nanoseconds, counted on
    while a clock that repeats gives one that is taken (a rename onto it would write over that file, which may hold
    the only copy of its turns). The caller holds what keeps another process from setting a file aside meanwhile
    (the home file's write lock, or the home's maintenance reservation)."""
    stamp = time.time_ns()
    while look(target := trash / f"{name}.{stamp}{suffix}") is not None:
        stamp += 1
    return target


_ASIDE_NAME = re.compile(r"(?P<name>.+\.db|\..+\.db\.\d+\.heating)\.(?P<stamp>\d{15,})(?:\.[a-z]+)*", re.DOTALL)


def aside_since(home: Path, since_ns: int) -> list[tuple[Path, Path]]:
    """``(where it is, where it was)`` for each file moved into ``sessions/.trash`` from ``since_ns`` on, the last one
    first, by the time in its name (``trash_name``). The second is the session's own place, or for a heat's staging file
    its name in that shard. No link is followed: what lies behind one is not this home's. ``SessionFileRefused`` (``in_use``) when one is there and its WAL is still at the place: the
    two are renamed one after the other (``to_trash``), so without it the file may lack its last turns."""
    trash, found = home / "sessions" / ".trash", []
    if not (_itself(trash.parent, stat.S_ISDIR) and _itself(trash, stat.S_ISDIR)):
        return []
    for path in trash.iterdir():
        match = _ASIDE_NAME.fullmatch(path.name)
        if match is None or int(match["stamp"]) < since_ns or not _itself(path, stat.S_ISREG):
            continue
        name = match["name"]
        session_id = name[:-len(".db")] if name.endswith(".db") else name[1:].rpartition(".db.")[0]
        try:
            place = path_for(home, session_id).with_name(name)
        except SessionFileRefused:
            continue  # not a session's file by its name
        deadline = time.monotonic() + 1.0
        while look(place) is None and (wal := look(Path(f"{place}-wal"))) is not None and wal.st_size:
            if time.monotonic() > deadline:
                raise SessionFileRefused("in_use", f"{place}-wal is still there and its file is {path}: a move of the "
                                                   "two did not end")
            time.sleep(0.01)
        found.append((int(match["stamp"]), path, place))
    return [(path, place) for _stamp, path, place in sorted(found, reverse=True)]


def to_trash(path: Path, *, suffix: str = "", follow: bool = False) -> Path:
    """Rename a file, with its WAL and shared memory, into ``sessions/.trash/``. The registry row was changed first,
    but for the file a release keeps (``session_move.release``).
    Never a file this process has open, and refused with nothing moved when ``.trash/`` is not there, or when it or the
    file's folder is a link (``inside``; not with ``follow``)."""
    if has_live_connection(path):
        raise SessionFileRefused("in_use", f"{path} is open in this process")
    trash = path.parent.parent / ".trash"
    if not made(trash):
        raise SessionFileRefused("unprepared", f"{trash} is not there, so {path} was not moved: run `hermes sessions prepare`")
    target = trash_name(trash, path.name, suffix)
    with inside(path.parent, follow=follow) as shard, inside(trash, follow=follow) as there:
        for side in ("", "-wal", "-shm"):
            with suppress(FileNotFoundError):
                os.rename(f"{path.name}{side}", f"{target.name}{side}", src_dir_fd=shard, dst_dir_fd=there)
        with suppress(FileNotFoundError):
            os.utime(target.name, dir_fd=there, follow_symlinks=follow)  # the 24 hours count from here
    return target


def retired(path: Path, session_id: str) -> bool:
    """Whether a ``fold`` marked the file. False for a file that cannot be read now."""
    try:
        conn = open_reader(path, session_id)
    except (sqlite3.Error, SessionFileMissing, SessionFileDamaged, SessionFileRefused):
        return False
    try:
        return conn.execute("SELECT 1 FROM session_file_retired").fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def descriptor_budget() -> tuple[Optional[int], Optional[int]]:
    """``(the process's soft descriptor limit, descriptors open now)``, each None where the system does not tell."""
    return readpool._fd_soft_limit(), readpool._open_fd_count()


class _DarwinStatFs(ctypes.Structure):
    _fields_ = [("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32), ("f_blocks", ctypes.c_uint64),
                ("f_bfree", ctypes.c_uint64), ("f_bavail", ctypes.c_uint64), ("f_files", ctypes.c_uint64),
                ("f_ffree", ctypes.c_uint64), ("f_fsid", ctypes.c_int32 * 2), ("f_owner", ctypes.c_uint32),
                ("f_type", ctypes.c_uint32), ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
                ("f_fstypename", ctypes.c_char * 16), ("f_mntonname", ctypes.c_char * 1024),
                ("f_mntfromname", ctypes.c_char * 1024), ("f_flags_ext", ctypes.c_uint32),
                ("f_reserved", ctypes.c_uint32 * 7)]


def network_file_system(directory: Path) -> Optional[str]:
    """The reason ``directory`` is not on a local file system, or None. Linux: its mount's type in
    ``/proc/self/mountinfo`` (NFS, SMB/CIFS, sshfs, and the virtiofs/9p of a VM's host folder). macOS: ``statfs``
    without ``MNT_LOCAL``. Any other system is taken as local."""
    probe = str(directory / "x")
    if sys.platform == "linux":
        return "a network or VM-host file system" if _path_on_network_fs(probe) or path_on_cross_vm_fs(probe) else None
    if sys.platform != "darwin":
        return None
    found = _DarwinStatFs()
    libc = ctypes.CDLL(None, use_errno=True)
    statfs = getattr(libc, "statfs$INODE64", None) or libc.statfs  # Intel keeps the 32-bit-inode call under the plain name
    if statfs(os.fsencode(directory), ctypes.byref(found)) != 0:
        raise OSError(ctypes.get_errno(), f"statfs({directory})")
    return None if found.f_flags & 0x1000 else f"a {found.f_fstypename.decode()} mount, which is not local"  # MNT_LOCAL


def _gives_wal(sessions: Path) -> bool:
    descriptor, name = tempfile.mkstemp(prefix=".probe-", suffix=".db", dir=sessions)  # a file this call made
    os.close(descriptor)
    probe = Path(name)
    conn = sqlite3.connect(probe, isolation_level=None)
    try:
        return apply_wal_with_fallback(conn, db_label=_LABEL) == "wal"
    finally:
        conn.close()
        for side in ("", "-wal", "-shm"):
            with suppress(FileNotFoundError):
                os.unlink(f"{probe}{side}")


def make_folder(folder: Path) -> bool:
    """Make ``folder`` of ``sessions/`` when it is not there, and sync it to disk; whether it was made. Refused when it
    or ``sessions/`` is a link."""
    made, sessions = False, _open_folder(folder.parent)
    try:
        with suppress(FileExistsError):
            os.mkdir(folder.name, 0o700, dir_fd=sessions)
            made = True
    finally:
        os.close(sessions)
    _fsync_dir(folder)
    return made


def prepare_home(home: Path) -> int:
    """Make ``sessions/``, its 256 directories and ``.trash/`` under ``home`` and sync each to disk; how many were
    made. Refused on a network file system, where SQLite is not given WAL, with too few free descriptors, and in a home
    where one of them is a link already, to something or to nothing (``refuse_links``)."""
    refuse_unsupported_system()
    if reason := network_file_system(home):
        raise SessionFileRefused("host", f"{home} is on {reason}: session files need a local file system")
    limit, used = descriptor_budget()
    if limit is not None and used is not None and limit - used < PREPARE_FREE_FDS:
        raise SessionFileRefused("host", f"{limit - used} descriptors are free in this process (limit {limit}, open "
                                         f"{used}): session files need {PREPARE_FREE_FDS}")
    refuse_links(Path(home), broken=True)
    sessions = Path(home) / "sessions"
    mkdir_under_hermes_home(sessions)
    if not _gives_wal(sessions):
        raise SessionFileRefused("host", wal_refusal())
    made = sum(make_folder(sessions / name) for name in (*(f"{byte:02x}" for byte in range(256)), ".trash"))
    _fsync_dir(sessions)
    _fsync_dir(Path(home))
    return made


@dataclass(slots=True)
class _Open:
    conn: Optional[sqlite3.Connection] = None  # opened by the first use, outside the pool's lock
    block: int = 0  # the generation of the file ``conn`` is open on
    uses: int = 0  # under way or waiting now
    writes: int = 0  # committed since the WAL was last brought into the file
    turn: threading.Lock = field(default_factory=threading.Lock)  # one write transaction on the connection at a time


class SessionFilePool:
    """The session files one process has open for writing: at most ``cap``, the least recently used closed first,
    never one in use. ``generation_of`` is the registry's word for a session: the generation of its file
    (``session_file_positions.generation``) while ``sessions.file_state`` is ``file``, else None. The pool's lock is
    held for bookkeeping only: a file is opened, and one put out is closed, outside it."""

    def __init__(self, home: Path, generation_of: Callable[[str], Optional[int]], cap: int = OPEN_FILES_CAP) -> None:
        self._home, self._generation_of, self.cap = Path(home), generation_of, cap
        self._lock = threading.Lock()
        self._open: OrderedDict[str, _Open] = OrderedDict()

    def open_ids(self) -> list[str]:
        with self._lock:
            return list(self._open)

    @contextmanager
    def use(self, session_id: str) -> Iterator[sqlite3.Connection]:
        """The session's writer inside one write transaction, marked in use for the block: committed when the block
        ends, rolled back when it raises. EVERY entry, one that finds the file already open included, reads the
        registry under the file's write lock: a connection to a file that is not the one the registry names now (the
        session was folded, or folded and heated again into a new file) is refused and closed with nothing written,
        and the mark of a fold that has not settled is cleared (that fold then answers ``busy``). A row numbered
        outside the file's block is refused (``block_full``) with nothing written."""
        entry = self._entered(session_id)
        gone = False
        try:
            with entry.turn:
                if entry.conn is None:
                    entry.conn = self._opened(session_id)
                    entry.block = block_of(entry.conn)
                entry.conn.execute("BEGIN IMMEDIATE")
                try:
                    if gone := self._generation_of(session_id) != entry.block:
                        raise SessionFileRefused("state", (
                            f"the file this process has open for session {session_id!r} is no longer its file; "
                            "nothing was written"))
                    entry.conn.execute("DELETE FROM session_file_retired")
                    yield entry.conn
                    entry.conn.execute("COMMIT")
                    entry.writes += 1
                except BaseException as exc:
                    if entry.conn.in_transaction:
                        entry.conn.execute("ROLLBACK")
                    if isinstance(exc, sqlite3.IntegrityError) and _BLOCK_FULL in str(exc):
                        raise SessionFileRefused("block_full", (
                            f"the file of session {session_id!r} has given out every id of its block; fold the session "
                            "and heat it again: the heat takes the next block")) from exc
                    raise
                if entry.writes >= CHECKPOINT_EVERY_WRITES:
                    entry.writes = 0
                    with suppress(sqlite3.Error):  # committed already: a checkpoint that fails is the next one's work
                        entry.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        finally:
            with self._lock:
                entry.uses -= 1
                dropped = (gone or entry.conn is None) and not entry.uses and self._open.get(session_id) is entry
                if dropped:
                    del self._open[session_id]
            if dropped and entry.conn is not None:
                entry.conn.close()

    def _entered(self, session_id: str) -> _Open:
        """The session's entry, counted in use; one that is new has no connection yet. Files over the cap are closed
        after the lock is let go."""
        put_out: list[_Open] = []
        try:
            with self._lock:
                entry = self._open.get(session_id)
                if entry is None:
                    while len(self._open) >= self.cap:
                        idle = next((sid for sid, held in self._open.items() if not held.uses), None)
                        if idle is None:
                            raise SessionFileRefused("in_use", f"all {self.cap} session files this process may write are in use")
                        put_out.append(self._open.pop(idle))
                    entry = self._open[session_id] = _Open()
                self._open.move_to_end(session_id)
                entry.uses += 1
                return entry
        finally:
            for held in put_out:
                _closed(held)

    def _opened(self, session_id: str) -> sqlite3.Connection:
        path = path_for(self._home, session_id)
        if self._generation_of(session_id) is None:
            raise SessionFileRefused("state", f"session {session_id!r} is not in a file of its own")
        # The read pool's gate: it counts every descriptor of the process, these three for each file among them.
        if not readpool._fd_headroom_ok(need=FDS_PER_WRITER, fresh=True):
            raise SessionFileRefused("host", "too few free descriptors to open another session file")
        try:
            return open_writer(path, session_id, registered=lambda: self._generation_of(session_id))
        except SessionFileMissing:
            logger.error("session %s is registered in a file of its own and %s is not there; it is not made again",
                         session_id, path)
            raise

    def drop(self, session_id: str) -> None:
        """Close the session's file unless a write on it is under way: it was folded, or is about to be replaced."""
        with self._lock:
            held = self._open.get(session_id)
            if held is None or held.uses:
                return
            del self._open[session_id]
        _closed(held)

    def close(self) -> None:
        with self._lock:
            held, self._open = list(self._open.values()), OrderedDict()
        for entry in held:
            _closed(entry)


def _closed(entry: _Open) -> None:
    if entry.conn is None:
        return
    with suppress(sqlite3.Error):  # a busy reader keeps the WAL; the next checkpoint takes it
        checkpoint(entry.conn)
    entry.conn.close()
