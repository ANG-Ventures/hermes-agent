"""The router of the ``sqlite-sessions`` provider: which file a verb that names a session reads and writes.

While ``sessions.file_state`` is ``'file'`` the session's own file is the truth for its turn data
(``TURN_OWNED_COLUMNS``, ``messages``, ``tool_attempts``, ``session_model_usage``, its lease and its compression lock)
and ``state.db`` for everything else. :func:`session_holder` gives a repository verb a :class:`SessionHolder`, which
offers the part of ``StoreHolder`` the store functions use and looks the place up at EVERY transaction:

* a write runs in one transaction of the session's file, and never takes the lock of ``state.db``;
* a read of a session with no compression ancestor runs on its file;
* a read of a session that continues another one runs on a private copy, in memory, of the rows of the whole chain,
  each segment read from where it lives: correct, and slower the longer the chain;
* a session that is in ``state.db`` is read and written there, as without this provider.

On a connection to a session's file the name ``sessions`` is a view: the control-owned columns come from the rows
``state.db`` holds of the session and its relatives (read again for every transaction), the turn-owned ones of the
session itself from its file. An authorizer refuses a statement that names a control-owned column, or a row, of the
file's own ``sessions`` table, and a table of ``state.db`` is not there at all. Such a statement is a fault of the
routing: nothing of its transaction is written, it is counted in :data:`MISROUTED` and logged, and the write is run
again with the session folded into ``state.db``, which is always correct. A read is not run again; it raises.

:meth:`SessionFiles.check_in` is for the verbs that are "folded first": they then run on ``state.db`` as they are."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, suppress
from functools import lru_cache
from typing import Any, Callable, Generator, Iterable, Optional, TypeVar, cast

from persistence.conversation.messages import ReadCheck
from persistence.core.errors import SessionFileDamaged, SessionFileMissing, SessionFileRefused, StoreContention
from storage_errors import is_sqlite_lock_error

from ._holder import StoreHolder
from ._last_active import in_session_file
from ._state.errors import _STATE_DB_REPLACED_MSG, InSessionFile, StateDbReplacedError
from ._schema_ddl import SCHEMA_SQL, SESSION_FILE_GUARD, TURN_OWNED_COLUMNS, has_session_file_tables

logger = logging.getLogger("hermes_state")
T = TypeVar("T")

#: ``(session id, what was refused)`` of every statement sent to a session's file that the file does not own.
MISROUTED: list[tuple[str, str]] = []
_MISROUTED_KEPT = 1000
_RETRY_S, _READ_PATIENCE_S = 0.02, 5.0
_INDEXED_BY = re.compile(r"\s+INDEXED\s+BY\s+\w+", re.IGNORECASE)
_WRITTEN = re.compile(r"\b(UPDATE(?:\s+OR\s+\w+)?|INTO|DELETE\s+FROM)\s+sessions\b", re.IGNORECASE)


@lru_cache(maxsize=2048)
def _for_file(sql: str) -> str:
    """A store statement as a session's file takes it: it has one session, so not the indexes that only find a
    session's rows, and a write of ``sessions`` goes to its table and not to the view of that name."""
    return _WRITTEN.sub(r"\1 main.sessions", _INDEXED_BY.sub("", sql))


class FileConnection:
    """A connection to one session's file, as the store functions use one."""

    in_session_file = True

    def __init__(self, conn: sqlite3.Connection, session_id: str) -> None:
        self._conn, self.session_id = conn, session_id

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        return self._conn.execute(_for_file(sql), *args)

    def executemany(self, sql: str, *args: Any) -> sqlite3.Cursor:
        return self._conn.executemany(_for_file(sql), *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _columns(conn: Any, table: str) -> dict[str, str]:
    return {row[1]: row[2] for row in conn.execute(f"PRAGMA table_info({table})")}


def live_segment(conn: Any, session_id: str) -> str:
    """The segment of the conversation of ``session_id`` that has its turn lease: of the sessions with one lease key
    (``_session_turn_lease_key_on_conn``) the one a turn runs on. It goes by the key and not by
    ``get_compression_tip``, which does not step to the continuation of a delegated session. Of two that continue one
    parent an end that is not a compression changes nothing: the lease would be left where nobody looks."""
    from .conversation._store.compression import _session_turn_lease_key_on_conn
    from .conversation._store.messages import _is_explicit_fork_child_row

    current = _session_turn_lease_key_on_conn(cast(StoreHolder, None), conn, session_id)
    seen = {current}
    while (row := conn.execute("SELECT end_reason FROM sessions WHERE id = ?", (current,)).fetchone()) and row[0] == "compression":
        nearest = next((child["id"] for child in conn.execute(
            "SELECT id, parent_session_id, source, model_config FROM sessions WHERE parent_session_id = ? ORDER BY "
            "end_reason IS NOT 'compression', started_at DESC, id", (current,)).fetchall()
            if child["id"] not in seen
            and not _is_explicit_fork_child_row(cast(StoreHolder, None), dict(child), include_reset=True)), None)
        if nearest is None:
            break
        seen.add(nearest)
        current = nearest
    return current


class _OfAnotherSegment(Exception):
    """A session in a file of its own shares the turn lease of the segment ``live``, which is not in that file."""

    def __init__(self, live: str) -> None:
        super().__init__(live)
        self.live = live


class _Registry:
    """The rows ``state.db`` holds of a session and of the sessions its compression chain reaches, at one moment."""

    def __init__(self, conn: sqlite3.Connection, session_ids: Iterable[str]) -> None:
        from .admin.session_move import _registered

        rows: dict[str, sqlite3.Row] = {}
        self.chain: list[str] = []  # the named sessions and the compression ancestors of each
        for session_id in session_ids:
            current: Optional[str] = session_id
            while current is not None:  # no cap: the lease key is the root's id, however far that is
                row = None if current in self.chain else self._row(conn, rows, current)
                if row is None:
                    break
                if row["id"] == session_id or row["end_reason"] == "compression":
                    self.chain.append(row["id"])
                else:
                    break  # the parent of a fork: its row is read, its messages are not
                current = row["parent_session_id"]
        # What a compression continued into, which the walk to the live tip reads.
        due = [sid for sid in self.chain if rows[sid]["end_reason"] == "compression"]
        for sid in due:
            for row in conn.execute("SELECT * FROM sessions WHERE parent_session_id = ?", (sid,)).fetchall():
                if row["id"] not in rows:
                    rows[row["id"]] = row
                    if row["end_reason"] == "compression":
                        due.append(row["id"])
        self.rows = rows
        self.names = _columns(conn, "sessions")
        self.in_files = {sid: generation for sid in self.chain
                         if rows[sid]["file_state"] is not None and (generation := _registered(conn, sid)) is not None}
        self.heats = {sid: conn.execute("SELECT heat FROM session_file_positions WHERE session_id = ?", (sid,)).fetchone()[0]
                      for sid in self.in_files}
        # Two sessions that continue one parent have one lease, and only one of them has it in its file.
        self.live = live_segment(conn, self.chain[0]) if len(self.chain) > 1 and self.in_files else None

    @staticmethod
    def _row(conn: sqlite3.Connection, rows: dict[str, sqlite3.Row], session_id: str) -> Optional[sqlite3.Row]:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is not None:
            rows[session_id] = row
        return row

    def check_heat(self, conn: sqlite3.Connection, session_id: str) -> None:
        """Refuse the file of another heat that was given the same block: a ``state.db`` that was put back hands a
        block out again. ``differs`` and not ``state``: looking again does not help."""
        from .admin.session_file import heat_of

        if heat_of(conn) != self.heats[session_id]:
            raise SessionFileRefused("differs", f"the file of session {session_id!r} is of another heat than the one "
                                                "state.db names; it was neither read nor written")

    def put(self, conn: sqlite3.Connection, session_id: str) -> None:
        """Make the view ``sessions`` of a connection to the file of ``session_id``."""
        if [row[1] for row in conn.execute("PRAGMA temp.table_info(session_registry)")] != list(self.names):
            self._make_view(conn, session_id)
        conn.execute("DELETE FROM temp.session_registry")
        conn.executemany(f"INSERT INTO temp.session_registry VALUES ({', '.join('?' * len(self.names))})",
                         [tuple(row) for row in self.rows.values()])

    def _make_view(self, conn: sqlite3.Connection, session_id: str) -> None:
        """Once a connection (a rolled back transaction takes it back): the authorizer makes SQLite prepare every
        statement again."""
        conn.execute("DROP VIEW IF EXISTS temp.sessions")
        conn.execute("DROP TABLE IF EXISTS temp.session_registry")
        conn.execute("CREATE TEMP TABLE session_registry (" + ", ".join(
            f'"{name}" {kind}{" PRIMARY KEY" if name == "id" else ""}' for name, kind in self.names.items()) + ")")
        owned = TURN_OWNED_COLUMNS & {row[1] for row in conn.execute("PRAGMA main.table_info(sessions)")}
        conn.execute("CREATE TEMP VIEW sessions AS SELECT " + ", ".join(
            f'CASE WHEN f.id IS NULL THEN r."{name}" ELSE f."{name}" END AS "{name}"' if name in owned else f'r."{name}"'
            for name in self.names) + " FROM temp.session_registry r LEFT JOIN main.sessions f ON f.id = r.id")
        conn.set_authorizer(_authorizer(session_id))


_OPERATIONS = {sqlite3.SQLITE_INSERT: "INSERT", sqlite3.SQLITE_DELETE: "DELETE"}


def _authorizer(session_id: str) -> Callable[..., int]:
    """Refuse what the file does not own. A trigger of the file is part of its schema, and the view reads ``id`` and
    the turn-owned columns only, so neither needs an exception of its own."""
    def decide(action: int, first: Optional[str], second: Optional[str], database: Optional[str], inner: Optional[str]) -> int:
        if database != "main" or first != "sessions" or second in TURN_OWNED_COLUMNS:
            return sqlite3.SQLITE_OK
        if action in _OPERATIONS and inner is None:
            _misrouted(session_id, f"{_OPERATIONS[action]} of the session row")
        elif action == sqlite3.SQLITE_UPDATE or action == sqlite3.SQLITE_READ and second not in ("id", "", "ROWID"):
            _misrouted(session_id, f"{'UPDATE' if action == sqlite3.SQLITE_UPDATE else 'READ'} of sessions.{second}")
        else:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return decide


def _misrouted(session_id: str, what: str) -> None:
    del MISROUTED[:-_MISROUTED_KEPT]
    MISROUTED.append((session_id, what))


def _is_misrouted(exc: sqlite3.Error) -> bool:
    text = str(exc)
    return "prohibited" in text or "not authorized" in text or isinstance(exc, sqlite3.OperationalError) and "no such table" in text


class SessionFiles:
    """The session files of one open store: the connections this process writes them through, and the fold of the
    "folded first" verbs."""

    def __init__(self, home: StoreHolder) -> None:
        from .admin.session_file import SessionFilePool

        self.home = home
        self.folder = home.db_path.parent
        self._pool = SessionFilePool(self.folder, self.generation)
        self._snapshot = threading.local()  # ``readers``: this thread's, while it reads one state (``one_state``)
        self._prepared = False

    def prepared(self) -> bool:
        self._prepared = self._prepared or self.home._read_retrying_ioerr(has_session_file_tables)
        return self._prepared

    def generation(self, session_id: str) -> Optional[int]:
        """Which file the registry names for the session; None: it is in ``state.db``."""
        from .admin.session_move import _registered

        if not session_id or not self.prepared():
            return None
        return self.home._read_retrying_ioerr(lambda conn: _registered(conn, session_id))

    def in_files(self) -> list[str]:
        if not self.prepared():
            return []
        return [row[0] for row in self.home._read_all("SELECT id FROM sessions WHERE file_state = 'file' ORDER BY id")]

    def registry(self, session_ids: Iterable[str]) -> Optional[_Registry]:
        """None: no session of the chains of ``session_ids`` is in a file of its own."""
        if not self.prepared():
            return None
        held = self.home._read_retrying_ioerr(lambda conn: _Registry(conn, session_ids))
        return held if held.in_files else None

    # ── writes ──

    def write(self, session_id: str, fn: Callable[[Any], T], patience_s: float) -> T:
        """``fn`` in one write transaction of the session's file. ``SessionFileRefused`` (``state``) with nothing
        written when the registry no longer names the file."""
        deadline = time.monotonic() + patience_s
        while True:
            try:
                with self._pool.use(session_id) as conn:
                    registry = self.registry([session_id])
                    if registry is None or session_id not in registry.in_files:
                        raise SessionFileRefused("state", f"session {session_id!r} is not in a file of its own")
                    if registry.live not in (None, session_id) and registry.rows[session_id]["end_reason"] != "compression":
                        raise _OfAnotherSegment(registry.live)
                    if self.home._db_file_was_replaced():
                        raise StateDbReplacedError(_STATE_DB_REPLACED_MSG)  # the registry of a file nobody else reads
                    registry.check_heat(conn, session_id)
                    registry.put(conn, session_id)
                    done = fn(FileConnection(conn, session_id))
                return done
            except sqlite3.OperationalError as exc:
                if not is_sqlite_lock_error(exc) or time.monotonic() >= deadline:
                    raise
            time.sleep(_RETRY_S)

    def check_in(self, session_ids: Iterable[str], *, patience_s: Optional[float] = None, give_up: bool = False) -> None:
        """Fold every one of ``session_ids`` that is in a file of its own, and the compression ancestors of each. A file
        that is damaged stays the session's and the verb fails, but with ``give_up`` (a delete): to go on with what
        ``state.db`` holds would drop the turns since the heat without a word."""
        if self.home.read_only:
            return
        registry = self.registry([sid for sid in session_ids if sid])
        for session_id in registry.in_files if registry is not None else ():
            self._fold(session_id, self.home._TRANSCRIPT_WRITE_PATIENCE_S if patience_s is None else patience_s, give_up)

    def _fold(self, session_id: str, patience_s: float, give_up: bool) -> None:
        from .admin._base import AdminFile
        from .admin.session_move import fold

        deadline = time.monotonic() + patience_s
        admin = AdminFile(self.home.db_path, read_only=False)
        while self.generation(session_id) is not None:
            try:
                if fold(admin, session_id, give_up=give_up).status != "busy":
                    logger.info("session %s was folded into state.db for a verb that runs there", session_id)
                    return
            except SessionFileRefused:
                if self.generation(session_id) is None:
                    return  # another fold settled it in between
                raise
            if time.monotonic() >= deadline:
                raise StoreContention(f"the file of session {session_id!r} stayed busy for {patience_s:.0f} s")
            time.sleep(_RETRY_S)

    # ── reads ──

    @contextmanager
    def reader(self, session_id: str, registry: _Registry) -> Generator[FileConnection, None, None]:
        """A read-only connection to the session's file. The registry was read BEFORE the file is: a fold that ends
        in between leaves the file as it was then, so the two are one state of the session."""
        from .admin.session_file import block_of, open_reader, path_for

        readers = getattr(self._snapshot, "readers", None)
        if readers is not None:
            if session_id not in readers:
                with self.one_state(None):  # opened as any other, and kept
                    opened = self.reader(session_id, registry)
                    readers[session_id] = (opened, opened.__enter__())
                readers[session_id][1].execute("BEGIN")
            yield readers[session_id][1]
            return
        with closing(open_reader(path_for(self.folder, session_id), session_id)) as conn:
            if block_of(conn) != registry.in_files[session_id]:
                raise SessionFileRefused("state", f"the file of session {session_id!r} is another heat's now")
            registry.check_heat(conn, session_id)
            registry.put(conn, session_id)
            yield FileConnection(conn, session_id)

    @contextmanager
    def one_state(self, readers: Optional[dict]) -> Generator[None, None, None]:
        """Every read of a session's file by this thread in the block goes through one transaction on it."""
        before, self._snapshot.readers = getattr(self._snapshot, "readers", None), readers
        try:
            yield
        finally:
            self._snapshot.readers = before
            for opened, conn in (readers or {}).values():
                conn.execute("ROLLBACK")
                opened.__exit__(None, None, None)

    @contextmanager
    def copy(self, registry: _Registry) -> Generator[sqlite3.Connection, None, None]:
        """The rows of a whole chain in a private database in memory with the schema of ``state.db``, each segment
        from where it lives."""
        with closing(sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)) as conn:
            conn.row_factory = sqlite3.Row
            for statement in _copy_schema():
                conn.execute(statement)
            for column, kind in registry.names.items():
                if column not in _columns(conn, "sessions"):
                    conn.execute(f'ALTER TABLE sessions ADD COLUMN "{column}" {kind}')
            conn.execute("BEGIN")
            for row in registry.rows.values():
                _insert(conn, "sessions", [row])
            for session_id in registry.chain:
                if session_id in registry.in_files:
                    with self.reader(session_id, registry) as source:
                        if not source.in_transaction:
                            source.execute("BEGIN")
                        row = source.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                        _insert(conn, "sessions", [row])
                        _copy_rows(source, conn, session_id, row)
                else:
                    self.home._read_retrying_ioerr(
                        lambda source, sid=session_id: _copy_rows(source, conn, sid, registry.rows[sid]))
            conn.execute("COMMIT")
            yield conn

    def drop(self, session_id: str) -> None:
        self._pool.drop(session_id)

    def close(self) -> None:
        with suppress(sqlite3.Error):
            self._pool.close()


@lru_cache(maxsize=1)
def _copy_schema() -> tuple[str, ...]:
    """The tables and indexes of ``state.db`` a chain's copy needs, no trigger among them: a copied row stays as it is."""
    from ._schema_ddl import DEFERRED_INDEX_SQL, PLATFORM_MSG_ID_INDEX_SQL
    from .conversation._store.uid_projection import UID_INDEX_SQL

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(DEFERRED_INDEX_SQL)
        conn.executescript(PLATFORM_MSG_ID_INDEX_SQL)
        conn.executescript(UID_INDEX_SQL)
        return tuple(row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND type IN ('table', 'index') "
            "AND tbl_name NOT LIKE '%fts%' AND name NOT LIKE 'sqlite_%' ORDER BY type DESC"))


def _insert(conn: sqlite3.Connection, table: str, rows: list[sqlite3.Row]) -> None:
    if rows:
        names = [name for name in rows[0].keys() if name in _columns(conn, table)]
        conn.executemany(f"INSERT OR REPLACE INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                         [[row[name] for name in names] for row in rows])


def _copy_rows(source: Any, target: sqlite3.Connection, session_id: str, session: sqlite3.Row) -> None:
    for table in ("messages", "session_model_usage"):
        _insert(target, table, source.execute(f"SELECT * FROM {table} WHERE session_id = ? ORDER BY rowid", (session_id,)).fetchall())
    _insert(target, "tool_attempts", source.execute(
        "SELECT * FROM tool_attempts WHERE request_row IN (SELECT id FROM messages WHERE session_id = ?)", (session_id,)).fetchall())
    _insert(target, "system_prompts", source.execute(
        "SELECT * FROM system_prompts WHERE hash IN (?, ?)", (session["system_prompt_hash"], session["tool_names"])).fetchall())


class SessionHolder:
    """What the store functions use of a ``StoreHolder``, for the verbs that name ``session_ids`` (the module
    docstring). What is not about a session's rows (the patience constants, the token queue, the meta keys) is the
    store's own holder's. ``own_row``: the read is of the session alone, whatever it continues."""

    def __init__(self, files: SessionFiles, session_ids: Iterable[str], *, own_row: bool = False) -> None:
        self.home, self.files, self.session_ids, self.own_row = files.home, files, tuple(session_ids), own_row

    def __getattr__(self, name: str) -> Any:
        return getattr(self.home, name)

    def _execute_write(self, fn: Callable[[Any], T], patience_s: Optional[float] = None, **kwargs: Any) -> T:
        if self.home.read_only or len(self.session_ids) != 1:
            return self.home._execute_write(fn, patience_s=patience_s, **kwargs)
        session_id, patience = self.session_ids[0], self.home._WRITE_PATIENCE_S if patience_s is None else patience_s
        deadline = time.monotonic() + patience
        while True:
            left = max(0.0, deadline - time.monotonic())
            if self.files.generation(session_id) is None:
                try:
                    return self.home._execute_write(fn, patience_s=patience_s, **kwargs)
                except sqlite3.IntegrityError as exc:
                    # A guard trigger: the session was heated since the look, and nothing was written.
                    if SESSION_FILE_GUARD not in str(exc) or self.files.generation(session_id) is None or not left:
                        raise
                continue
            try:
                return self.files.write(session_id, fn, left)
            except SessionFileRefused as exc:
                if exc.reason != "state" or not left:
                    raise  # else: folded since the look, and nothing was written
            except InSessionFile as exc:
                self.files.check_in([exc.session_id], patience_s=max(left, 1.0))
            except _OfAnotherSegment as exc:
                self.files.check_in([session_id, exc.live], patience_s=max(left, 1.0))
            except sqlite3.DatabaseError as exc:
                if not _is_misrouted(exc):
                    raise
                if not MISROUTED or MISROUTED[-1][0] != session_id or "no such table" in str(exc):
                    _misrouted(session_id, str(exc))
                logger.warning("a write of session %s does not belong in its file (%s); the session is folded and the "
                               "write runs on state.db", session_id, exc)
                self.files.check_in([session_id], patience_s=max(left, 1.0))

    def _write_sql(self, sql: str, params: Any = (), *, many: bool = False, patience_s: Optional[float] = None) -> None:
        StoreHolder._write_sql(cast(StoreHolder, self), sql, params, many=many, patience_s=patience_s)

    def _write_rowcount(self, sql: str, params: Any = (), *, patience_s: Optional[float] = None) -> int:
        return StoreHolder._write_rowcount(cast(StoreHolder, self), sql, params, patience_s=patience_s)

    @contextmanager
    def _read_ctx(self, **kwargs: Any) -> Generator[Any, None, None]:
        deadline = time.monotonic() + _READ_PATIENCE_S
        while True:
            registry = self.files.registry(self.session_ids)
            own = self.session_ids[0] if len(self.session_ids) == 1 else None
            if registry is None or self.own_row and own not in registry.in_files:
                source = self.home._read_ctx(**kwargs)
            elif own is not None and (self.own_row or registry.chain == [own]):
                source = self.files.reader(own, registry)
            else:
                source = self.files.copy(registry)
            try:
                conn = source.__enter__()
            except (sqlite3.OperationalError, SessionFileMissing, SessionFileRefused) as exc:
                # Folded (and heated again) since the registry was read, or a lock only its opening meets.
                passing = exc.reason == "state" if isinstance(exc, SessionFileRefused) else (
                    isinstance(exc, SessionFileMissing) and self.files.registry(self.session_ids) is None or is_sqlite_lock_error(exc))
                if not passing or time.monotonic() >= deadline:
                    raise
                time.sleep(_RETRY_S)
                continue
            try:
                yield conn
            except BaseException as exc:
                if not source.__exit__(type(exc), exc, exc.__traceback__):
                    raise
            else:
                source.__exit__(None, None, None)
            return

    def _read_ctx_with_timeout(self, busy_timeout_s: float) -> Any:
        return self.home._read_ctx_with_timeout(busy_timeout_s) if self.files.registry(self.session_ids) is None else self._read_ctx()

    def _read_retrying_ioerr(self, fn: Callable[[Any], T]) -> T:
        return StoreHolder._read_retrying_ioerr(cast(StoreHolder, self), fn)

    def _read_one(self, sql: str, params: Any = ()) -> Optional[sqlite3.Row]:
        return self._read_retrying_ioerr(lambda conn: conn.execute(sql, params).fetchone())

    def _read_all(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        return self._read_retrying_ioerr(lambda conn: conn.execute(sql, params).fetchall())

    @contextmanager
    def transcript_read_snapshot(self) -> Generator[ReadCheck, None, None]:
        """One state for every read of the block: the reads of it go through one connection in one transaction."""
        if self.files.registry(self.session_ids) is None:
            with self.home.transcript_read_snapshot() as consistent:
                yield consistent
            return
        with self._read_ctx() as conn:
            conn.execute("BEGIN")
            self._read_ctx = lambda **_kwargs: _lent(conn)  # type: ignore[method-assign]
            try:
                yield ReadCheck(lambda: True, pinned=True)
            finally:
                del self._read_ctx
                if conn.in_transaction:
                    conn.execute("ROLLBACK")


@contextmanager
def _lent(conn: Any) -> Generator[Any, None, None]:
    yield conn


def session_holder(home: StoreHolder, *session_ids: str, own_row: bool = False) -> StoreHolder:
    """The holder of a verb that names ``session_ids``: ``home`` itself on a store without session files. Typed as
    the holder the store functions declare."""
    files = home.session_files
    return home if files is None else cast(StoreHolder, SessionHolder(files, session_ids, own_row=own_row))


def folded(home: StoreHolder, *session_ids: Optional[str], give_up: bool = False) -> StoreHolder:
    """``home``, after each of ``session_ids`` that was in a file of its own was folded into it."""
    if home.session_files is not None:
        home.session_files.check_in([sid for sid in session_ids if sid], give_up=give_up)
    return home


def alone_or_folded(home: StoreHolder, session_id: str) -> StoreHolder:
    """For a write that also reads or changes the rows of the sessions this one continues: its own holder while it
    continues none, else ``state.db`` with the chain folded into it."""
    if home.session_files is None:
        return home
    registry = home.session_files.registry([session_id])
    if registry is not None and registry.chain != [session_id]:
        return folded(home, session_id)
    return session_holder(home, session_id)


def lease_holder(home: StoreHolder, session_id: str) -> StoreHolder:
    """Where the turn lease of the conversation of ``session_id`` is: with its live segment, whichever segment is
    named, so two callers that name two segments meet at one row."""
    if home.session_files is None or not home.session_files.in_files():
        return home
    return session_holder(home, home._read_retrying_ioerr(lambda conn: live_segment(conn, session_id)), own_row=True)


@contextmanager
def read_snapshot(home: StoreHolder) -> Generator[ReadCheck, None, None]:
    """``transcript_read_snapshot`` of the store, its session files in it."""
    with home.transcript_read_snapshot() as consistent:
        if home.session_files is None:
            yield consistent
            return
        with home.session_files.one_state({}):
            yield consistent


def folded_conversation(home: StoreHolder, session_id: str) -> StoreHolder:
    """``folded`` for a verb that may move the live segment of the conversation: with every session below this one,
    so the turn lease is in ``state.db`` whichever segment had it or gets it."""
    return home if home.session_files is None else folded(home, *with_descendants(home, session_id))


def folded_if_compressed(home: StoreHolder, session_id: Optional[str]) -> StoreHolder:
    """``folded_conversation`` when the session ended for a compression: a child made for it, or its reopening, moves
    the live segment of the conversation."""
    if home.session_files is None or not session_id or home._read_one(
            "SELECT 1 FROM sessions WHERE id = ? AND end_reason = 'compression'", (session_id,)) is None:
        return home
    return folded_conversation(home, session_id)


def with_descendants(home: StoreHolder, session_id: str) -> list[str]:
    """``session_id`` and every session below it, when one of the store's sessions is in a file."""
    if home.session_files is None or not home.session_files.in_files():
        return [session_id]
    return [session_id, *(row[0] for row in home._read_all(
        "WITH RECURSIVE below(id) AS (SELECT id FROM sessions WHERE parent_session_id = ?1 UNION "
        "SELECT s.id FROM sessions s JOIN below ON s.parent_session_id = below.id) SELECT id FROM below WHERE id <> ?1",
        (session_id,)))]


def with_key(home: StoreHolder, session_ids: Iterable[str], session_key: str, since: float) -> list[str]:
    """``session_ids`` and the sessions ``user_message_contains`` takes for ``session_key``."""
    ids = [sid for sid in session_ids if sid]
    if home.session_files is not None and session_key:
        ids += [row[0] for row in home._read_all(
            "SELECT id FROM sessions WHERE session_key = ? AND (ended_at IS NULL OR ended_at >= ?)", (session_key, since))]
    return list(dict.fromkeys(ids))


def given_up_or_folded(home: StoreHolder, *session_ids: str) -> StoreHolder:
    """``folded`` for a delete: a file that cannot be folded does not keep the owner from deleting its session."""
    try:
        return folded(home, *session_ids, give_up=True)
    except (SessionFileRefused, SessionFileMissing, SessionFileDamaged) as exc:
        logger.warning("sessions %s are deleted without their file folded first: %s", ", ".join(session_ids), exc)
        return home


def rows_in_files(home: StoreHolder, sql: str, params: tuple) -> list[sqlite3.Row]:
    """The rows of ``sql`` in the file of every session that is in one: what asks for all leases reads them all. A
    session folded meanwhile is left to the caller's next look."""
    found: list[sqlite3.Row] = []
    for session_id in home.session_files.in_files() if home.session_files is not None else ():
        with session_holder(home, session_id, own_row=True)._read_ctx() as conn:
            if in_session_file(conn):
                found += conn.execute(sql, params).fetchall()
    return found


def activity_holder(home: StoreHolder, session_id: str) -> StoreHolder:
    """Where an activity stamp goes: ``state.db`` writes the stamps of many sessions in one statement, a session in
    a file of its own is stamped there."""
    files = home.session_files
    return home if files is None or files.generation(session_id) is None else session_holder(home, session_id, own_row=True)


def _is_in_file(holder: StoreHolder, conn: Any, session_id: str) -> bool:
    files = home_of(holder).session_files
    if files is None or in_session_file(conn) or not files.prepared():
        return False
    row = conn.execute("SELECT file_state FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return row is not None and row[0] is not None


def need_rows(holder: StoreHolder, conn: Any, *session_ids: str) -> None:
    """Called by a transaction of ``state.db`` before it reads or writes the turn data of ``session_ids`` there: one
    that is in a file of its own is folded first, and the transaction runs again."""
    for session_id in session_ids:
        if _is_in_file(holder, conn, session_id):
            raise InSessionFile(session_id)


def need_lease(holder: StoreHolder, conn: Any, session_id: str) -> None:
    """``need_rows`` of the segment that has the turn lease of the conversation of ``session_id``."""
    if home_of(holder).session_files is not None and not in_session_file(conn):
        need_rows(holder, conn, live_segment(conn, session_id))


def need_chain(holder: StoreHolder, conn: Any, *session_ids: str) -> None:
    """``need_rows`` of ``session_ids``, of the sessions each continues and of its lease."""
    files = home_of(holder).session_files
    if files is None or in_session_file(conn) or not files.prepared():
        return
    for session_id in session_ids:
        need_rows(holder, conn, *_Registry(conn, [session_id]).chain)
        need_lease(holder, conn, session_id)


@contextmanager
def rows_of(holder: StoreHolder, conn: Any, session_id: str) -> Generator[Any, None, None]:
    """For a transaction of ``state.db`` that only reads the turn data of ``session_id``: the connection to read it
    on. A session's file is read without waiting for its writer."""
    if not _is_in_file(holder, conn, session_id):
        yield conn
        return
    with home_of(holder).session_files.reader(session_id, _Registry(conn, [session_id])) as source:
        yield source


def each_file(holder: Any, conn: Any, *, but: Iterable[str] = ()) -> Generator[tuple[str, Any], None, None]:
    """``(session id, connection to its file)`` of every session in a file of its own but ``but``, for a question to
    the whole store whose stale answer does harm (a file is deleted, a message is run twice): what such a session wrote
    since it was heated is only there."""
    files = home_of(holder).session_files
    if files is None or not files.prepared():
        return
    for (session_id,) in conn.execute("SELECT id FROM sessions WHERE file_state IS NOT NULL").fetchall():
        if session_id not in but:
            with rows_of(holder, conn, session_id) as rows:
                yield session_id, rows


def has_files(holder: Any) -> bool:
    """Whether a session of the store can be in a file of its own; only then has ``sessions`` a ``file_state``."""
    files = home_of(holder).session_files
    return files is not None and files.prepared()


def home_of(holder: StoreHolder) -> StoreHolder:
    """The holder of ``state.db`` itself, for a write of a control-owned column."""
    return holder.home if isinstance(holder, SessionHolder) else holder
