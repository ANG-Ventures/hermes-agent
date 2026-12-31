"""Make a COPY of ``state.db`` whole: fold into it every session file it names (``make_whole``).

While a session is in a file of its own, ``state.db`` lacks its latest turns, so a copy of ``state.db`` alone (a
backup, a snapshot, an archive about to be imported) is not the whole home. The copy says so itself: its registry
(``sessions.file_state``) is part of the one read snapshot the copy is. ``make_whole`` reads that registry, has
the caller fetch exactly the files it names, folds each into the copy with the product's own ``fold`` and checks
that the copy then names none. The home is only read. Which sessions are in files is never taken from a directory
listing or a config file.

A copy that cannot be made whole is refused (``CopyNotWhole``) and the caller does not keep it. A registry that
cannot be read never counts as "names none" once the registry column is seen: such a copy would be kept as whole
without the turns that are only in files. Its callers copy a home out (``hermes_cli.backup_restore.whole_store_copy``).
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, suppress
from pathlib import Path

from hermes_cli.sqlite_safe_read import connect_tracked, has_live_connection
from persistence.core.admin import SessionCopyWhole, SessionFileFetch, SessionFileFolded, SessionFileRecord
from persistence.core.errors import (
    CopyNotWhole, PersistenceError, SessionFileDamaged, SessionFileMissing, SessionFileRefused)
from sqlite_support import read_only_db_uri

from .._holder import _ensure_test_isolation
from .._schema_ddl import add_session_file_home, has_session_file_home
from . import session_file, session_move
from ._backup import _safe_copy_db
from ._base import AdminFile

_SIDES = ("-wal", "-shm")
#: What a fold of the copy refuses with when the file that was fetched is not the one the copy names (another
#: heat's, another block's) or is behind what the copy was already brought up to: the home went on between the copy
#: of ``state.db`` and the copy of the file (a fold and a new heat), and a fresh copy of ``state.db`` names the new one.
_HOME_WENT_ON = frozenset({"state", "stale"})
#: SQLite's primary result codes for a file that is not a database, for one whose pages cannot be read as one, and
#: for one whose schema this SQLite cannot use (a file format it does not know; ``sessions`` is a view or a virtual
#: table it cannot resolve): no session's file can be folded into any of them.
_NO_SCHEMA = frozenset({sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_ERROR})
_NAMED = "SELECT id FROM sessions WHERE file_state IS NOT NULL ORDER BY id"


def fetch_from(root: Path) -> SessionFileFetch:
    """Fetch a session's file from its place under ``root`` (a home, or a snapshot of one) with the backup API:
    a read, which takes one consistent snapshot of a file a gateway is writing and never blocks its writer."""
    def fetch(session_id: str, dest: Path) -> bool:
        source = session_file.path_for(Path(root), session_id)
        if session_file.look(source) is None:
            return False
        if not _safe_copy_db(source, dest):
            raise SessionFileRefused("unknown", f"{source} is there and could not be copied; nothing was changed")
        return True

    return fetch


def named_in(db_path: Path, *, live: bool = False, strict: bool = False, alone: bool = False) -> list[str]:
    """The sessions the copy at ``db_path`` says are in files of their own, in one statement on a read-only
    connection; the ``-wal`` and ``-shm`` that connection made beside the copy are taken away again. With ``live``
    the file is a home's own store, not a copy: another process may have opened it meanwhile, so what the read
    left beside it stays, as any reader's does. None for a
    copy with no ``sessions.file_state`` column or no ``sessions`` table, and for a file SQLite reads no schema
    from (not a database, a damaged schema, a schema it cannot use): nothing can be folded into those, and the
    caller judges the file as it did before; with ``strict`` such a file is ``unread`` too, for a caller that has
    nothing but this file to say which session files belong to it. Any other failure is ``CopyNotWhole``: a copy that cannot say which
    sessions are in files is not one that names none. Its reason is ``registry`` once the column is seen, and
    ``unread`` when the copy could not be read that far (locked, a rollback journal it would have to play back,
    a folder that takes no ``-shm``): the caller of a copy it took byte for byte may then keep it with every
    session file beside it, as it did before. With ``alone`` (and ``live``) a store that has no ``-wal``, ``-shm``
    or ``-journal`` beside it, so that no connection is open on it and the file is whole by itself, is read as
    that one file (``immutable``): the read makes nothing beside a store nobody has open."""
    made = [] if live else [side for side in _SIDES if not os.path.lexists(f"{db_path}{side}")]
    alone = alone and live and not any(os.path.lexists(f"{db_path}{side}") for side in (*_SIDES, "-journal"))
    seen = False
    try:
        with closing(connect_tracked(read_only_db_uri(db_path) + ("&immutable=1" if alone else ""), uri=True, tracking_path=db_path,
                                     connect_fn=sqlite3.connect)) as conn:
            seen = "file_state" in {row[1] for row in conn.execute("PRAGMA table_info('sessions')")}
            return [row[0] for row in conn.execute(_NAMED)] if seen else []
    except sqlite3.Error as exc:
        if not seen and not strict and getattr(exc, "sqlite_errorcode", 0) & 0xFF in _NO_SCHEMA:
            return []
        raise CopyNotWhole(None, "registry" if seen else "unread", (
            f"which sessions {db_path} says are in files of their own cannot be read ({exc}), so it is not known "
            "to hold every message")) from exc
    finally:
        for side in made:
            with suppress(OSError):
                os.unlink(f"{db_path}{side}")


def other_programs(path: Path) -> bool:
    """Whether ``path`` is shown to be another program's database: its schema can be read and has no table of the
    record a heat writes. A file that cannot show it (damaged, not a database) is not; nothing is left beside it."""
    made = [side for side in _SIDES if not os.path.lexists(f"{path}{side}")]
    try:
        with closing(connect_tracked(read_only_db_uri(path), uri=True, tracking_path=path,
                                     connect_fn=sqlite3.connect)) as conn:
            return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'session_file_block'").fetchone() is None
    except sqlite3.Error:
        return False
    finally:
        for side in made:
            with suppress(OSError):
                os.unlink(f"{path}{side}")


class _Fetched:
    """The session files one ``make_whole`` had fetched beside the copy, at the places a fold reads them from,
    and the directories it made for them: all of it is taken away again, whatever happened."""

    def __init__(self, copy_dir: Path) -> None:
        self.copy_dir, self.files, self.directories = copy_dir, [], []
        # A writable open of a store writes this beside it (``_schema._parse_schema_columns``).
        cache = copy_dir / "cache"
        self.cache = None if os.path.lexists(cache) else cache

    def take(self, session_id: str, fetch: SessionFileFetch) -> None:
        try:
            dest = session_file.path_for(self.copy_dir, session_id)
            for directory in (dest.parent.parent, dest.parent):
                with suppress(FileExistsError):
                    os.mkdir(directory, 0o700)
                    self.directories.append(directory)
                if os.path.islink(directory):  # it leads out of the copy's folder, to a home: nothing is put or removed there
                    raise CopyNotWhole(session_id, "staging", (
                        f"{directory} is a link, so it is not a folder of the copy's own and the file of session "
                        f"{session_id!r} was not fetched through it"))
            if os.path.lexists(dest):  # not a folder of the copy's own: a home's file is never folded from here
                raise CopyNotWhole(session_id, "staging", f"{dest} is already there, so the file of session "
                                                          f"{session_id!r} was not fetched to it")
            self.files.append(dest)
            there = fetch(session_id, dest)
        except SessionFileRefused as exc:  # whether the file is at its place could not be told
            raise CopyNotWhole(session_id, exc.reason, str(exc), retry=exc.reason == "unknown") from exc
        if not there or not os.path.lexists(dest):
            raise CopyNotWhole(session_id, "missing", (
                f"session {session_id!r} is in a file of its own that is not at its place, so the copy cannot be "
                "brought to hold it"), retry=True)

    def remove(self) -> None:
        for path in self.files:
            for side in ("", *_SIDES, "-journal"):
                with suppress(FileNotFoundError):
                    os.unlink(f"{path}{side}")
        if self.cache is not None:
            with suppress(FileNotFoundError):
                os.unlink(self.cache / "schema_columns.json")
        for directory in (*reversed(self.directories), *((self.cache,) if self.cache is not None else ())):
            with suppress(OSError):  # not empty: something else is in it, and it is not this call's
                os.rmdir(directory)


def _fold_each(admin: AdminFile, named: list[str]) -> int:
    """Fold every named session into the copy; the message rows that changed. ONE writer of the copy is held for
    all of it: each fold takes the store's writer more than once, and opening the copy anew for each cost more
    than the folds. A copy made by another release lacks pieces a fold needs, and gets them first."""
    rows = 0
    with admin._writer("make_whole") as holder:
        if not holder._read_retrying_ioerr(has_session_file_home):
            holder._execute_write(add_session_file_home)
        known = {record.session_id for record in session_move.registry(admin) if record.generation is not None}
        for session_id in named:
            if session_id not in known:
                raise CopyNotWhole(session_id, "registry", (
                    f"the copy says session {session_id!r} is in a file of its own and has no record of which "
                    "file, so no file can be folded into it"))
            try:
                done = session_move.fold(admin, session_id, offline=True, give_up=False)
            except SessionFileRefused as exc:
                raise CopyNotWhole(session_id, exc.reason, str(exc), retry=exc.reason in _HOME_WENT_ON) from exc
            except (SessionFileDamaged, SessionFileMissing) as exc:
                reason = "damaged" if isinstance(exc, SessionFileDamaged) else "missing"
                raise CopyNotWhole(session_id, reason, str(exc)) from exc
            except (PersistenceError, sqlite3.Error) as exc:
                raise CopyNotWhole(session_id, "store", f"session {session_id!r} could not be folded into the "
                                                        f"copy: {exc}") from exc
            if done.status != "folded":
                raise CopyNotWhole(session_id, "in_use", f"the fetched file of session {session_id!r} is being "
                                                         "written, so it was not folded into the copy")
            rows += done.rows
    return rows


def _sealed(db_path: Path) -> None:
    """Have the copy be ONE file that names no session, or refuse it: its WAL is brought into it (a caller keeps
    the file alone), and its registry is read once more from the file as it then is."""
    try:
        with closing(connect_tracked(str(db_path), tracking_path=db_path, connect_fn=sqlite3.connect,
                                     isolation_level=None)) as conn:
            busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            left = [row[0] for row in conn.execute(_NAMED)]
    except sqlite3.Error as exc:
        raise CopyNotWhole(None, "registry", f"{db_path} cannot be read after its session files were folded "
                                             f"into it ({exc})") from exc
    if busy or session_move._beside(db_path):
        raise CopyNotWhole(None, "in_use", f"{db_path} has a WAL that could not be brought into it, so the file "
                                           "alone does not hold what was folded into it")
    if left:
        raise CopyNotWhole(left[0], "left", f"{db_path} still says {len(left)} session(s) are in files of their "
                                            f"own after the fold (the first is {left[0]!r})")
    if not has_live_connection(db_path):  # else the sides are in use, and the WAL holds nothing
        for side in _SIDES:
            with suppress(FileNotFoundError):
                os.unlink(f"{db_path}{side}")


_Word = tuple[SessionFileRecord, frozenset[tuple[int, int]], tuple[int, int]]


def _own_word(path: Path, session_id: str) -> _Word:
    """``(which file is at path, every (version, mark) it keeps, the one it is at)``, in one read snapshot of it."""
    with closing(session_file.open_reader(path, session_id)) as reader:
        reader.execute("BEGIN")
        record = SessionFileRecord(session_id, session_file.block_of(reader), session_file.heat_of(reader))
        marks = dict(map(tuple, reader.execute("SELECT version, mark FROM session_copy_marks")))
        version = reader.execute("SELECT version FROM session_copy_clock").fetchone()[0]
        return record, frozenset(marks.items()), (version, marks[version])


def _folded(path: Path, session_id: str) -> SessionFileFolded:
    """What was folded, by the fetched file's own word. One that cannot say it is held to be no file's: every file
    of the session is then carried beside the copy."""
    try:
        record, marks, _at = _own_word(path, session_id)
    except (sqlite3.Error, PersistenceError, LookupError, TypeError, ValueError):
        return SessionFileFolded(SessionFileRecord(session_id, None, None), frozenset())
    return SessionFileFolded(record, marks)


def held_in(path: Path, folded: SessionFileFolded, *, live: bool = False) -> bool:
    """Whether the file at ``path`` is the one ``folded`` names, at a version the folded file went through: the copy
    it was folded into then holds what this file holds. False for any other file and for one that cannot show it.
    With ``live`` the file lies in a home, where another process may have opened it meanwhile: what the read left
    beside it stays, as any reader's does; beside any other file it is taken away again."""
    made = [] if live else [side for side in _SIDES if not os.path.lexists(f"{path}{side}")]
    try:
        record, _marks, at = _own_word(path, folded.record.session_id)
        return record.generation is not None and record == folded.record and at in folded.marks
    except (sqlite3.Error, PersistenceError, LookupError, TypeError, ValueError, OSError):
        return False
    finally:
        for side in made:
            with suppress(OSError):
                os.unlink(f"{path}{side}")


def make_whole_file(db_path: Path, fetch: SessionFileFetch) -> SessionCopyWhole:
    """``make_whole`` for the copy at ``db_path``, whatever its name: the folder it lies in is the copy's own."""
    db_path = Path(db_path)
    _ensure_test_isolation(db_path)
    named = named_in(db_path)
    if not named:
        return SessionCopyWhole((), 0)
    fetched = _Fetched(db_path.parent)
    try:
        # Every file first, then the folds: a session folded in the home meanwhile keeps its file at its place for
        # ``TRASH_GRACE_S`` only, and the folds of a large copy take longer than that.
        for session_id in named:
            fetched.take(session_id, fetch)
        rows = _fold_each(AdminFile(db_path, read_only=False), named)
        files = tuple(map(_folded, fetched.files, named))
    finally:
        fetched.remove()
    _sealed(db_path)
    return SessionCopyWhole(tuple(named), rows, files)


def make_whole(copy_dir: Path, fetch: SessionFileFetch) -> SessionCopyWhole:
    """Bring the copy ``copy_dir/state.db`` to hold every session it says is in a file of its own. ``copy_dir`` is
    a folder of the copy's own (a staging folder): ``fetch`` is called once for each named session to put its file
    under it, ALL of them before the first fold (a home leaves a folded file at its place for ``TRASH_GRACE_S``
    only), and what was fetched is taken away again. A copy that names none is only read. Refusals:
    ``CopyNotWhole``; with ``retry`` the home went on between the two copies and the caller starts again from a
    fresh copy of ``state.db``. A kill leaves the folder for its owner to remove; the home was only read."""
    return make_whole_file(Path(copy_dir) / "state.db", fetch)
