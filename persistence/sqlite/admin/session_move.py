"""The two verbs that move a session between the home file (``state.db``) and its own file (``session_file``).

``heat``: the home file holds the session; make its file, copy the session into it, then say so in the registry
(``sessions.file_state = 'file'`` and the position row, ONE home transaction: the commit point). From that commit the
home file refuses every write to the session's turn data (the guard triggers of ``_schema_ddl``). A heat never
replaces a file that holds messages and that the home file did not let go as it is (``_kept``): it names that
file again, or refuses. ``fold``:
bring the home file up to the session's file in home write transactions of at most ``FOLD_BATCH_ROWS`` message rows each, compare
the two (``differences``), then give the session back to the home file in ONE home transaction, the last. A process
killed between two steps leaves the session whole in the one place the registry names, and the verb runs again.
Nothing calls them but ``hermes sessions heat`` and ``fold``.

NOTHING here deletes a file that holds a message on its own: not the sweep, not a heat, not the cleanup after a
session was deleted, on any record, name or age. Such a file is SET ASIDE in ``sessions/.trash`` (or kept in its
shard, ``_note``) and stays until a person runs ``purge``, which goes through each set-aside file and deletes those
whose every message ``state.db`` or the session's live file holds (``_why_kept``), each inside one write transaction of ``state.db`` and
under the home's maintenance reservation. The sweep and a heat delete one thing: a heat's own staging file that holds
no message (``_unfinished``). The backups, snapshots, exports, imports and restores know session files; the provider
stays for a lab home only until the operator lifts that: a heat refuses unless the environment says so (``require_session_files_lab``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterable, Iterator, Optional, TypeVar

from persistence.core.admin import (
    SESSION_ID_BLOCK, SessionFileMove, SessionFileRecord, SessionFileRelease, require_session_files_lab)
from persistence.core.errors import NotFound, PersistenceError, SessionFileDamaged, SessionFileMissing, SessionFileRefused
from storage_errors import is_sqlite_lock_error
from hermes_cli.sqlite_safe_read import same_content

from .._holder import StoreHolder
from .._last_active import _recompute_effective_last_active_for_session
from .._schema_ddl import (
    DELETED_ROWS_PREFIX, TURN_OWNED_COLUMNS, add_session_file_home, has_session_file_guards, has_session_file_tables)
from ..conversation._store.sessions import _insert_session_row
from . import session_blocks, session_copy, session_file
from ._base import AdminFile

logger = logging.getLogger("hermes_state")

T = TypeVar("T")
Step = Callable[[str], None]
#: The most message rows one home write transaction of a fold takes, and how long a fold aims to hold the home
#: file's write lock at a time: a transaction that took longer halves the next one's rows, down to
#: ``_FOLD_FEWEST_ROWS`` (a commit costs what it costs however few rows it has). Rows the home file already holds
#: as the file has them take no transaction at all. After each the fold stays off the lock for as long as it held
#: it, so a writer that waited gets in. Before this a 50,000-row session with every row changed was one transaction
#: that held the lock for 8.5 s.
FOLD_BATCH_ROWS, FOLD_HOLD_S = 500, 0.1
_FOLD_FEWEST_ROWS = 100
_ATTEMPTS = "SELECT t.* FROM tool_attempts t JOIN messages m ON m.id = t.request_row WHERE m.session_id = ?"
_USAGE = "SELECT * FROM session_model_usage WHERE session_id = ?"
# The whole row: ``applied_version`` goes back to NULL, the fold that began has finished.
_PUT_POSITION = ("INSERT OR REPLACE INTO session_file_positions (session_id, device, inode, version, mark, generation, "
                 "heat) VALUES (?, ?, ?, ?, ?, ?, ?)")
#: ``state_meta`` key of the one page about a file the sweep keeps (``_kept``): this, then the session id.
_KEPT_KEY = "session_file.kept.v1."
#: Why a file is in ``sessions/.trash``, by the last word of its name (``purge`` says it; none of them is deleted
#: by anything else). No word: a fold or a newer heat left it behind and the sweep or a heat moved it there.
REPLACED, UNFINISHED, DELETED, RESTORED = ".replaced", ".unfinished", ".deleted", ".restored"
_WHY_ASIDE = {
    "": "a fold or a newer heat left it behind",
    REPLACED: "a restore put another file in its place",
    ".released": "`hermes sessions release --discard-file` gave the session back to state.db without it",
    UNFINISHED: "a heat that did not finish left it",
    ".damaged": "it could not be read as a session's file",
    DELETED: "its session was deleted",
    RESTORED: "`hermes sessions restore-file` brought its session back to state.db",
    ".kept": "the sweep of an earlier release kept it",
}
#: A name in ``.trash/``: a session's file (``to_trash``) or a heat's staging file.
_ASIDE = re.compile(r"(?:\.(?P<staged>.+)\.db\.\d+\.heating|(?P<session>.+)\.db)\.\d+"
                    r"(?:\.[a-z]+)*?(?P<why>\.[a-z]+)?", re.DOTALL)
_WAY_OUT = ("`hermes sessions release {0} --discard-file` prints what each side holds; with `--accept-loss` it gives "
            "the session back to state.db with what state.db holds and keeps the file in sessions/.trash")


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


def _previewed(admin: AdminFile) -> ContextManager[StoreHolder]:
    """What a ``dry_run`` reads ``state.db`` with: a connection that cannot write. The writer of a writable handle brings
    the schema up when it opens (a missing index is made), which a preview must not."""
    return AdminFile(admin.db_path)._reader()


def _brought_up(admin: AdminFile, session_id: str) -> None:
    """Give a store that says ``session_id`` is in a file the pieces a later release added, as ``prepare`` would. Under
    a provider that was set back nothing else adds them, and the ways back (``fold``, ``release``) must run there."""
    with admin._reader() as holder:
        if holder._read_retrying_ioerr(has_session_file_tables):
            return
    if session_id in sessions_in_files(admin):
        with admin._writer("bring_up_session_files") as holder:
            holder._execute_write(add_session_file_home)


def _says_in_a_file(conn: sqlite3.Connection, session_id: str) -> bool:
    """Whether the registry column says so, whatever other piece the store lacks."""
    return "file_state" in _columns(conn, "sessions") and conn.execute(
        "SELECT 1 FROM sessions WHERE id = ? AND file_state = 'file'", (session_id,)).fetchone() is not None


def _registered(conn: sqlite3.Connection, session_id: str) -> Optional[int]:
    """The generation of the file the registry names for a session (``session_file.block_of``); None when it names
    none. Which file is the session's is this number and nothing else: not the path, not the device and inode."""
    row = conn.execute("SELECT p.generation FROM sessions s JOIN session_file_positions p ON p.session_id = s.id "
                       "WHERE s.id = ? AND s.file_state = 'file'", (session_id,)).fetchone()
    return None if row is None else row[0]


def generation_of(admin: AdminFile, session_id: str) -> Optional[int]:
    """What ``SessionFilePool`` asks the registry before every write."""
    with admin._reader() as holder:
        return holder._read_retrying_ioerr(lambda conn: _registered(conn, session_id))


def sessions_in_files(admin: AdminFile) -> list[str]:
    """None in a store that was never prepared for session files. Read from the registry column alone: a store that
    lost another piece still names its sessions."""
    def named(conn: sqlite3.Connection) -> list[str]:
        if "file_state" not in _columns(conn, "sessions"):
            return []
        return [row[0] for row in conn.execute("SELECT id FROM sessions WHERE file_state = 'file' ORDER BY id")]

    with admin._reader() as holder:
        return holder._read_retrying_ioerr(named)


def registry(admin: AdminFile) -> list[SessionFileRecord]:
    """Each session the registry says is in a file of its own, with the block and the heat of the file it names."""
    def named(conn: sqlite3.Connection) -> list[SessionFileRecord]:
        if "file_state" not in _columns(conn, "sessions"):
            return []
        heat = "p.heat" if "heat" in _columns(conn, "session_file_positions") else "NULL"
        return [SessionFileRecord(*row) for row in conn.execute(
            f"SELECT s.id, p.generation, {heat} FROM sessions s LEFT JOIN session_file_positions p ON p.session_id = s.id "
            "WHERE s.file_state = 'file' ORDER BY s.id")]

    with admin._reader() as holder:
        return holder._read_retrying_ioerr(named)


def record_of(path: Path) -> Optional[SessionFileRecord]:
    """Which heat's file is at ``path``, by the file's own word, wherever it lies (a home, a snapshot); None when
    nothing there can be read as the file of the session it is named for."""
    try:
        with closing(session_file.open_reader(path, path.stem)) as reader:
            return SessionFileRecord(path.stem, session_file.block_of(reader), session_file.heat_of(reader))
    except (sqlite3.Error, SessionFileMissing, SessionFileDamaged, SessionFileRefused):
        return None


def set_aside(home: Path, session_id: str) -> Optional[Path]:
    """Move whatever is at a session's path into ``.trash/`` as ``REPLACED`` and say where it went; None when
    nothing is there. For a restore that is about to put another heat's file at the path:
    the caller holds the home's maintenance reservation. The file's WAL is brought into it first, and the move is
    refused (``in_use``) while it cannot be."""
    path = session_file.path_for(home, session_id)
    if session_file.look(path) is None:
        return None
    _checkpointed(path, session_id)
    return session_file.to_trash(path, suffix=REPLACED)


def keep_aside(path: Path, home: Path) -> Path:
    """Move ``path``, a session's own file that lies at no session's place and that no registry names (taken out
    of an archive or copied out of a snapshot), into ``home``'s ``.trash/`` as ``REPLACED`` and say where it is. It
    may hold the only copy of its turns, so ``.trash/`` is made when the home has none, and it is the owner's alone,
    whatever mode it was taken out with. ``OSError``, with the file as it was, when ``sessions/.trash`` leads out
    of the home through a link: the turns would leave it. When ``.trash/`` holds the very same file already (an import or a
    restore run again) nothing is moved, and that file is the answer. Its name there has ``.db`` in small letters, however ``path``
    is spelled (an archive's ``one.DB``): every reader of ``.trash/`` goes by that, ``restore-file`` among them."""
    name = path.stem + path.suffix.lower()
    trash = home / "sessions" / ".trash"
    os.makedirs(trash, mode=0o700, exist_ok=True)
    if not trash.resolve().is_relative_to(home.resolve()):
        raise OSError(f"{trash} leads out of the home (a link), so the file was not put there")
    if held := _aside_already(path, name, trash):
        return held
    os.chmod(path, 0o600)
    kept = session_file.trash_name(trash, name, REPLACED)
    os.replace(path, kept)
    return kept


def _aside_already(path: Path, called: str, trash: Path) -> Optional[Path]:
    """The ``*.replaced`` file of ``trash`` that was set aside as ``called`` and holds the same content as ``path``; None
    when there is none, or when that cannot be told."""
    try:
        size, names = os.stat(path).st_size, sorted(os.listdir(trash))
    except OSError:
        return None
    for name in names:
        named, there = session_file._ASIDE_NAME.fullmatch(name), trash / name
        if named is None or named["name"] != called or not name.endswith(REPLACED):
            continue
        with suppress(OSError):
            found = os.lstat(there)
            if stat.S_ISREG(found.st_mode) and found.st_size == size and not _beside(there):
                with open(path, "rb") as one, open(there, "rb") as other:
                    if same_content(one, other):
                        return there
    return None


def why_not_a_copy(path: Path, home: Path) -> str:
    """Why the session's own file at ``path`` (taken out of an archive, named for its session, at no session's
    place) is not shown to be a copy of what ``home`` holds: "" only when ``home``'s ``state.db`` or the session's
    live file holds its every message and tool attempt alike, by ``purge``'s own compare (``_why_kept``, after
    its look for a delete of the session that is under way: those rows are leaving), here as one read of
    ``state.db`` that takes no write lock. A ``state.db`` that is not there is a reason too. One that
    cannot be read now (a lock that outlasts the wait) is ``SessionFileRefused``, whose text says so: that is not
    the same as holding none of it, and it is the answer for every other file of that home, without a second wait."""
    store = home / "state.db"
    if session_file.look(store) is None:
        return f"{store} is not there"
    try:
        def asked(conn: sqlite3.Connection) -> str:  # one read: the mark of a delete under way, then the compare
            if conn.execute("SELECT 1 FROM state_meta WHERE key=?", (DELETED_ROWS_PREFIX + path.stem,)).fetchone():
                return f"session {path.stem} was deleted, and the messages {store} still holds of it are on their way out"
            return _why_kept(lambda step: step(conn), home, path, path.stem)

        with AdminFile(store)._reader() as holder:
            return holder._read_retrying_ioerr(asked)
    except (sqlite3.Error, PersistenceError, OSError) as exc:
        raise SessionFileRefused("unknown", f"whether {store} holds its turns could not be told ({exc})") from exc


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


_HELD_TABLES = ("compression_locks", "session_turn_leases")


def _held(holder, conn: sqlite3.Connection, session_id: str) -> dict[str, tuple[str, str]]:
    """Where ``state.db`` has the compression lock of a session and the turn lease of its conversation: the lease goes
    with the live segment, the one a turn writes to."""
    from .._session_router import live_segment
    from ..conversation._store.compression import _session_turn_lease_key_on_conn

    held = {"compression_locks": ("session_id", session_id)}
    if live_segment(conn, session_id) == session_id:
        held["session_turn_leases"] = ("conversation_id", _session_turn_lease_key_on_conn(holder, conn, session_id))
    return held


def _position(file: sqlite3.Connection, path: Path) -> tuple[int, int, int, Optional[int], int, Optional[int]]:
    """``(device, inode, version, mark, generation, heat)``: where the file is, how far it has been written, and
    which file it is."""
    found = session_file.look(path)
    if found is None:
        raise SessionFileRefused("changed", f"{path} is not there")
    version = file.execute("SELECT version FROM session_copy_clock").fetchone()[0]
    mark = file.execute("SELECT mark FROM session_copy_marks WHERE version = ?", (version,)).fetchone()
    return (found.st_dev, found.st_ino, version, mark[0] if mark else None, session_file.block_of(file),
            session_file.heat_of(file))


def _digest(conn: sqlite3.Connection, session_id: str, names: list[str]) -> tuple[int, str]:
    count, digest = 0, hashlib.sha256()
    for row in conn.execute(f"SELECT {', '.join(names)} FROM messages WHERE session_id = ? ORDER BY id", (session_id,)):
        count += 1
        digest.update(repr(tuple(row)).encode())
    return count, digest.hexdigest()


def differences(home: sqlite3.Connection, file: sqlite3.Connection, session_id: str, *,
                columns: Iterable[str] = TURN_OWNED_COLUMNS, position: bool = True) -> list[str]:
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


class _Fold:
    """One fold's writes to the home file. Each is ONE bounded write transaction that first reads the registry again
    (another fold, a release or another heat may have settled since) and holds the session's pass for its length, so
    the guard triggers let these rows through and no one else's."""

    def __init__(self, holder, file: sqlite3.Connection, session_id: str, path: Path, *, paced: bool = True) -> None:
        self.holder, self.file, self.session_id, self.path, self.paced = holder, file, session_id, path, paced
        self.generation, self.heat = session_file.block_of(file), session_file.heat_of(file)
        self.version = file.execute("SELECT version FROM session_copy_clock").fetchone()[0]
        self.mark = self._mark(self.version)
        self.changed = False
        self.longest_hold_s, self.writes, self.rows = 0.0, 0, min(_FOLD_FEWEST_ROWS, FOLD_BATCH_ROWS)

    def _mark(self, version: int) -> Optional[int]:
        """The random mark the file gave a version; None when it no longer keeps it."""
        row = self.file.execute("SELECT mark FROM session_copy_marks WHERE version = ?", (version,)).fetchone()
        return row[0] if row else None

    def named(self, conn: sqlite3.Connection) -> None:
        if _registered(conn, self.session_id) != self.generation:
            raise SessionFileRefused("state", f"the registry does not name {self.path} as the file of session "
                                              f"{self.session_id!r}; " + _WAY_OUT.format(self.session_id))
        # A generation names a heat, not a version of its file: an older copy of the file (a restore) has it too,
        # and applied it would take away the rows a later version already brought home. The version counts from
        # the fold's FIRST rows (a fold that died after them brought rows home too), and a copy that was written
        # again after the restore reaches the same number with another mark.
        version, mark, begun, begun_mark, heat = conn.execute(
            "SELECT version, mark, applied_version, applied_mark, heat FROM session_file_positions WHERE session_id = ?",
            (self.session_id,)).fetchone()
        if heat != self.heat:  # the same block, handed out again by a state.db put back from before the other heat
            raise SessionFileRefused("state", f"{self.path} is the file of another heat of session {self.session_id!r} "
                                              "than the one the registry names; " + _WAY_OUT.format(self.session_id))
        if begun is not None and begun >= version:
            version, mark = begun, begun_mark
        if version > self.version or None not in (mark, self._mark(version)) and mark != self._mark(version):
            raise SessionFileRefused("stale", (
                f"{self.path} is at version {self.version} and state.db was already brought up to version {version} "
                f"of that file: it is an older copy, or one written again since; " + _WAY_OUT.format(self.session_id)))

    def write(self, step: Callable[[sqlite3.Connection], T], *, passed: bool = True) -> T:
        def run(conn: sqlite3.Connection) -> T:
            self.named(conn)
            if passed:
                conn.execute("INSERT OR IGNORE INTO session_file_pass (session_id) VALUES (?)", (self.session_id,))
                conn.execute("UPDATE session_file_positions SET applied_version = ?, applied_mark = ? WHERE session_id "
                             "= ? AND applied_version IS NOT ?", (self.version, self.mark, self.session_id, self.version))
            done = step(conn)
            conn.execute("DELETE FROM session_file_pass WHERE session_id = ?", (self.session_id,))
            return done

        timings: dict[str, float] = {}
        try:
            return self.holder._execute_write(run, timings=timings)
        finally:
            held = timings.get("exec_s", 0.0) + timings.get("commit_s", 0.0)
            self.longest_hold_s, self.writes = max(self.longest_hold_s, held), self.writes + 1
            if held > FOLD_HOLD_S:
                self.rows = max(min(_FOLD_FEWEST_ROWS, FOLD_BATCH_ROWS), self.rows // 2)
            elif held < FOLD_HOLD_S / 2:
                self.rows = min(FOLD_BATCH_ROWS, self.rows * 2)
            if self.paced:  # ``offline``: no other process is there to wait for the lock
                time.sleep(held)

    def read(self, sql: str) -> list:
        return self.holder._read_retrying_ioerr(lambda conn: conn.execute(sql, (self.session_id,)).fetchall())

    def apply(self) -> int:
        """Bring the home file up to the session's file, in the caller's snapshot of the file; how many message rows
        changed. Rows go by id: inserted, updated where they differ, and deleted where the file no longer has them.
        Then the tool attempts, the usage rows, the prompt texts, the turn-owned columns of the session row and the
        position row. A row of the home file that is already the file's is not written, so applying twice changes
        nothing, and a fold that died between two transactions is run again."""
        home, file, session_id = self.holder, self.file, self.session_id
        # The home file numbers its own rows above every block handed out, so a row of this session above the block
        # the file was given that the file does not have was written to the home file after the heat, past the
        # guards (a store that lost its triggers): it is not the file's to delete. Looked for before anything is
        # written, so this refusal changes nothing.
        above = self.generation + SESSION_ID_BLOCK
        in_file = {row[0] for row in file.execute("SELECT id FROM messages WHERE session_id = ?", (session_id,))}

        def only_at_home() -> list[int]:
            """The rows of the session the home file holds and the file does not: the fold's to delete, and
            refused when one was written to the home file after the heat."""
            found = sorted(row[0] for row in self.read("SELECT id FROM messages WHERE session_id = ?")
                           if row[0] not in in_file)
            if written := [row_id for row_id in found if row_id >= above]:
                raise SessionFileRefused("home_written", (
                    f"state.db holds {len(written)} message(s) of session {session_id!r} written after the session "
                    f"went to {self.path} (the first is {written[0]}); " + _WAY_OUT.format(session_id)))
            return found

        only_at_home()
        names = home._read_retrying_ioerr(lambda conn: _fold_columns(conn, file))
        rest = [name for name in names if name != "id"]
        upsert = (f"INSERT INTO messages ({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) "
                  f"ON CONFLICT (id) DO UPDATE SET {', '.join(f'{name} = excluded.{name}' for name in rest)} "
                  f"WHERE {' OR '.join(f'messages.{name} IS NOT excluded.{name}' for name in rest)}")

        def put(conn: sqlite3.Connection, rows: list) -> int:
            # Before a row or anything that hangs on one (a tool attempt) is written: an id of the file that the
            # home file gave to another session would otherwise take that session's row or its attempts.
            taken = conn.execute(
                f"SELECT id, session_id FROM messages WHERE id IN ({', '.join('?' * len(rows))}) AND session_id IS NOT ?",
                (*(row["id"] for row in rows), session_id)).fetchone()
            if taken is not None:
                raise SessionFileRefused("differs", f"state.db holds message {taken[0]} as session {taken[1]!r}'s and "
                                                    f"{self.path} holds a row of that id; " + _WAY_OUT.format(session_id))
            return sum(conn.execute(upsert, tuple(row)).rowcount for row in rows)

        def differing(rows: list) -> list:
            """Those of the file's rows the home file does not hold as they are: read outside the write lock, which
            the guards make safe (no one else writes them)."""
            held = {row[0]: tuple(row) for row in home._read_retrying_ioerr(lambda conn: conn.execute(
                f"SELECT {', '.join(names)} FROM messages WHERE id IN ({', '.join('?' * len(rows))})",
                [row["id"] for row in rows]).fetchall())}
            return [row for row in rows if held.get(row["id"]) != tuple(row)]

        shown, changed, due = {}, 0, []
        cursor = file.execute(f"SELECT {', '.join(names)} FROM messages WHERE session_id = ? ORDER BY id", (session_id,))
        while rows := cursor.fetchmany(FOLD_BATCH_ROWS):
            shown.update((row["id"], (row["display_identity"], row["display_order"])) for row in rows)
            due += differing(rows)
            while len(due) >= self.rows:
                rows, due = due[:self.rows], due[self.rows:]
                changed += self.write(lambda conn, rows=rows: put(conn, rows))
        while due:
            rows, due = due[:self.rows], due[self.rows:]
            changed += self.write(lambda conn, rows=rows: put(conn, rows))
        # Read again, and refused again: in a store that lost its triggers a row may have been written to the home
        # file since the first look, and it is not the file's to delete.
        gone = only_at_home()
        while ids := gone[:self.rows]:
            del gone[:self.rows]
            changed += self.write(lambda conn, ids=ids: sum(
                conn.execute("DELETE FROM messages WHERE id = ? AND session_id = ?", (row_id, session_id)).rowcount
                for row_id in ids))
        # After every insert, rewrite and delete: the home file's triggers clear or move a row's display slot (its
        # own and its peers') when a row's content or visibility changes, and the file already holds what they
        # settle on.
        slots = [(*shown[row_id], row_id) for row_id, *slot in self.read(
            "SELECT id, display_identity, display_order FROM messages WHERE session_id = ?") if tuple(slot) != shown[row_id]]
        while some := slots[:self.rows]:
            del slots[:self.rows]
            self.write(lambda conn, some=some: conn.executemany(
                "UPDATE messages SET display_identity = ?, display_order = ? WHERE id = ?", some))
        self.changed = bool(changed)
        self.write(self._rest)
        logger.info("fold of session %s: %d message rows in %d home transactions, the longest held %.3f s",
                    session_id, changed, self.writes, self.longest_hold_s)
        return changed

    def _rest(self, conn: sqlite3.Connection) -> None:
        file, session_id = self.file, self.session_id
        _sync_small(conn, file, "tool_attempts", _ATTEMPTS, session_id)
        _sync_small(conn, file, "session_model_usage", _USAGE, session_id)
        session = file.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        for prompt_hash in _prompt_hashes(session):
            for row in file.execute("SELECT hash, prompt FROM system_prompts WHERE hash = ?", (prompt_hash,)):
                conn.execute("INSERT OR IGNORE INTO system_prompts (hash, prompt) VALUES (?, ?)", tuple(row))
        owned = sorted(TURN_OWNED_COLUMNS & set(session.keys()) & set(_columns(conn, "sessions")))
        before = conn.execute("SELECT last_activity_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
        conn.execute(f"UPDATE sessions SET {', '.join(f'{name} = ?' for name in owned)} WHERE id = ? AND ("
                     f"{' OR '.join(f'{name} IS NOT ?' for name in owned)})",
                     [*(session[name] for name in owned), session_id, *(session[name] for name in owned)])
        if self.changed or before is not None and before[0] != session["last_activity_at"]:
            _recompute_effective_last_active_for_session(conn, session_id)
        conn.execute(_PUT_POSITION, (session_id, *_position(file, self.path)))

    def settle(self) -> list[str]:
        """Compare the two sides and, when they hold alike, give the session back in one home transaction: what
        they differ in. The compare is a read outside the write lock: from the heat to this flip the guard triggers
        let no one but this fold write the session's rows. In a store that lost its triggers nothing held the rows
        still, so there the compare is made again inside the flip's transaction."""
        if found := self.holder._read_retrying_ioerr(lambda conn: differences(conn, self.file, self.session_id)):
            return found

        def flip(conn: sqlite3.Connection) -> list[str]:
            if not has_session_file_guards(conn) and (late := differences(conn, self.file, self.session_id)):
                return late
            conn.execute("UPDATE sessions SET file_state = NULL WHERE id = ? AND file_state = 'file'", (self.session_id,))
            conn.execute("DELETE FROM session_file_positions WHERE session_id = ?", (self.session_id,))
            for table in _HELD_TABLES:  # a turn or a compression that is running goes on in ``state.db``
                names = [name for name in _columns(conn, table) if name in _columns(self.file, table)]
                conn.executemany(f"INSERT OR REPLACE INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                                 [tuple(row) for row in self.file.execute(f"SELECT {', '.join(names)} FROM {table}")])
            # The fold FINISHED, at this version of the file: from here the file is a leftover while it is at
            # exactly this version, and not a write later (``_let_go``).
            session_blocks.settle(conn, self.session_id, self.generation, self.heat, self.version, self.mark)
            return []

        return self.write(flip, passed=False)


_Rows = dict[int, bytes]


@dataclass(frozen=True)
class _Seen:
    """A session file's own word for which file it is (``generation``, ``heat``) and how far it has been written
    (``version`` and that version's random ``mark``). ``pristine``: nothing a turn writes was written to it since
    the heat that made it copied the session in, so all it holds is what the home file held then."""
    generation: int
    heat: Optional[int]
    version: int
    mark: Optional[int]
    pristine: bool


@dataclass(frozen=True)
class _Damaged:
    """A file at a session's path that holds something and cannot be read as a session's file: ``detail`` says why."""
    detail: str


@dataclass(frozen=True)
class _Kept:
    """A file no registry row names that holds messages, gone through: the file, the messages it holds and the
    messages the home file holds of the session, each by id (``_messages``)."""
    seen: _Seen
    ids: _Rows
    home: _Rows


def _fold_columns(home: sqlite3.Connection, file: sqlite3.Connection) -> list[str]:
    """The columns of a message row a fold writes home, ``id`` among them: those both files have. The fold and
    every compare of the two sides before one (``_messages``) take this list, so a column added to ``messages`` is
    compared from the release that folds it."""
    there = set(_columns(home, "messages"))
    return [name for name in _columns(file, "messages") if name in there]


def _messages(conn: sqlite3.Connection, session_id: str, names: list[str]) -> _Rows:
    """A session's messages by id: a digest of every column of ``names`` (``_fold_columns``). A row is the same
    message on both sides only when each of them is the same. Not its id alone: a ``state.db`` put back from before
    a heat numbers its next messages from its old counter, so it gives an id the file holds to another message, of
    the same session too. And every field a fold would write over: a row is rewritten in place
    (``set_user_message_content``, ``set_latest_user_api_content``), and which side holds the later value cannot be
    told, so neither is written over."""
    rest = [name for name in names if name != "id"]
    return {row[0]: hashlib.sha256(repr(tuple(row)[1:]).encode()).digest() for row in conn.execute(
        f"SELECT id, {', '.join(rest)} FROM messages WHERE session_id = ?", (session_id,))}


def _attempts_only_in_file(file: sqlite3.Connection, home: sqlite3.Connection, session_id: str) -> int:
    """How many tool attempts of the session the file holds that the home file does not hold alike, by every
    column both have. A turn writes these too, and a file that holds no message the home file lacks can still
    hold one (written after the fold, past ``SessionFilePool``): such a file is not a copy."""
    there = set(_columns(home, "tool_attempts"))
    names = [name for name in _columns(file, "tool_attempts") if name in there]
    if not names:
        return 0
    pick = _ATTEMPTS.replace("t.*", ", ".join(f"t.{name}" for name in names))
    return len({tuple(row) for row in file.execute(pick, (session_id,))}
               - {tuple(row) for row in home.execute(pick, (session_id,))})


def _only_in_file(ids: _Rows, home: _Rows) -> set[int]:
    """The ids of the file's messages the home file does not hold: not at that id, or a row that differs there."""
    return {row_id for row_id, same in ids.items() if home.get(row_id) != same}


def _seen(file: sqlite3.Connection) -> _Seen:
    start, version = file.execute("SELECT start, version FROM session_copy_clock").fetchone()
    mark = file.execute("SELECT mark FROM session_copy_marks WHERE version = ?", (version,)).fetchone()
    return _Seen(session_file.block_of(file), session_file.heat_of(file), version, mark[0] if mark else None,
                 version == start)


def _not_whole(conn: sqlite3.Connection, path: Path) -> str:
    """Why the file at ``path``, read on ``conn``, cannot be trusted to show all it holds; "" when it can. It has
    no WAL or journal with bytes beside it, it passes ``quick_check``, and it is no longer than the pages its
    first page declares: ``quick_check`` walks only those, so a first page gone back to an earlier state (the
    one-page, no-table header ``create`` first writes among them) reads whole in front of every later page."""
    if side := _beside(path):
        return f"{path.name}{side} is beside it and may hold what the file does not"
    if (health := conn.execute("PRAGMA quick_check").fetchone()[0]) != "ok":
        return health
    declared = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
    if (size := os.stat(path).st_size) > declared:
        return f"it is {size} bytes long and its first page declares {declared}"
    return ""


def _holds_nothing(path: Path, session_id: str, *, a_session_file: bool = False) -> bool:
    """THE one place a file that is there is judged to hold nothing, and so may be deleted with nobody asked:
    0 bytes with no WAL, or it reads whole (``_not_whole``) and holds no session row and no message. With
    ``a_session_file`` (it was read as a session's file: what a heat that died before it copied a message left)
    its session row is not counted. False for anything that cannot be told, and for a file that holds a table a
    session's file does not have (another program's database). A file it says False of is damaged or holds
    something, and is kept."""
    try:
        found = session_file.look(path)
        if found is None or not found.st_size:
            return found is not None and not _beside(path)
        with closing(session_file._connect(path, session_id, write=False, busy_s=0.0)) as conn:
            if _not_whole(conn, path):
                return False
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
            if tables - session_file.table_names():
                return False
            return not any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                           for table in (("messages",) if a_session_file else ("sessions", "messages"))
                           if table in tables)
    except (sqlite3.Error, SessionFileMissing, SessionFileRefused, ValueError, OSError):
        return False


#: What reading a damaged file raises that is not SQLite's own error: a record row that is not there or holds NULL
#: (``TypeError``), and text that is not text (``UnicodeDecodeError``). Such a file is damaged, and that is all it
#: costs: the sweep and the purge go on to the next file.
_NOT_ROWS = (TypeError, ValueError)


def _not_rows(exc: BaseException) -> str:
    return f"a row of it cannot be read ({type(exc).__name__}: {exc})"


def _in_use(path: Path, exc: BaseException) -> SessionFileRefused:
    return SessionFileRefused("in_use", f"{path} cannot be read now ({exc}); it stays where it is")


def _examine(path: Path, session_id: str, home: Optional[Callable[[Callable[[sqlite3.Connection], Any]], Any]] = None,
             ) -> "_Seen | _Kept | _Damaged | None":
    """What the file at ``path`` is, by its own word, without the home file's write lock being needed. None:
    nothing there, 0 bytes, or a file that holds no session and no message. ``_Damaged``: it holds something and
    cannot be read as a session's file, or (with ``home``) one of its messages cannot be read. Without ``home``
    its ``_Seen``, a few rows. With ``home`` (it runs a read on the home file) its ``_Kept``: every message of
    both sides is gone through, in ONE read transaction of the file, so the messages are those of the version
    named. A file that cannot be read now for another reason (a lock) is refused: the caller leaves it."""
    try:
        reader = session_file.open_reader(path, session_id)
    except SessionFileMissing:
        return None
    except SessionFileDamaged as exc:
        return None if _holds_nothing(path, session_id) else _Damaged(str(exc))
    except SessionFileRefused as exc:
        if exc.reason == "empty":
            return None if _holds_nothing(path, session_id) else _Damaged(str(exc))
        raise
    except sqlite3.Error as exc:
        raise _in_use(path, exc) from exc
    except _NOT_ROWS as exc:
        return _Damaged(_not_rows(exc))
    with closing(reader):
        try:
            reader.execute("BEGIN")
            seen = _seen(reader)
            if home is None:
                return seen
            names = home(lambda conn: _fold_columns(conn, reader))
            ids = _messages(reader, session_id, names)
        except sqlite3.Error as exc:
            if (detail := session_file.damage(exc)) is not None:
                return _Damaged(detail)
            raise _in_use(path, exc) from exc
        except _NOT_ROWS as exc:
            return _Damaged(_not_rows(exc))
    return _Kept(seen, ids, home(lambda conn: _messages(conn, session_id, names)))


def _let_go(conn: sqlite3.Connection, session_id: str, seen: _Seen) -> bool:
    """Whether the home file let the heat of this file go at exactly the version the file is at
    (``session_blocks.settle``): a fold finished there, so the home file holds what the file holds, or the session
    was deleted with the file as it is. A record of the heat alone is not that: a ``state.db`` put back from a
    backup has the record of a heat whose file was written since."""
    if seen.mark is None or conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_id_blocks'").fetchone() is None:
        return False
    return session_blocks.settled_at(conn, session_id, seen.generation, seen.heat) == (seen.version, seen.mark)


def _noted(conn: sqlite3.Connection, session_id: str, seen: _Seen) -> Optional[bool]:
    """The word the last look through this very version of a file wrote down (``_note``): whether it is a
    leftover; None when no look at this version did."""
    said = conn.execute("SELECT value FROM state_meta WHERE key = ?", (_KEPT_KEY + session_id,)).fetchone()
    try:
        was = json.loads(said[0]) if said is not None else {}
        if all(was.get(name) == getattr(seen, name) for name in ("generation", "heat", "version", "mark")):
            return bool(was["leftover"])
    except (ValueError, AttributeError, KeyError, TypeError):
        pass  # not this module's record: look again
    return None


def _judged(conn: sqlite3.Connection, session_id: str, seen: _Seen) -> Optional[bool]:
    """Whether a file no registry row names is a leftover, as far as the home file's records say without the file
    being gone through: True for one let go at this version (``_let_go``), else ``_noted``, None when it has to
    be gone through (``_leftover``). For a heat, which holds the write lock and only MOVES the file to the trash on this word (a message the home
    file dropped since that fold is taken for deleted on purpose: a rewind is not undone by the next heat); the
    sweep goes through the file each time."""
    return True if _let_go(conn, session_id, seen) else _noted(conn, session_id, seen)


def _leftover(conn: sqlite3.Connection, session_id: str, kept: _Kept) -> bool:
    """Whether a file that was gone through is a leftover: it holds no message; or the home file holds every one
    of its messages alike AND either let it go at the version it is at (``_let_go``: a fold finished there), or
    it is ``pristine`` and of a heat this home file began (it has the block's record): a heat that died before
    it registered. The messages come first: a record that a fold finished says nothing of a home file that lost
    rows since (a salvage, a rewind). The records are still asked, because a turn changes more than message
    rows: a file that was written since the fold, or of a heat this home file has no record of, is not a
    leftover on its messages alone."""
    if not kept.ids:
        return True
    if _only_in_file(kept.ids, kept.home):
        return False  # whatever the records say: the home file does not hold what the file holds
    return _let_go(conn, session_id, kept.seen) or (kept.seen.pristine and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_id_blocks'").fetchone() is not None
        and session_blocks.owner(conn, kept.seen.generation) == (session_id, kept.seen.heat))


def _note(conn: sqlite3.Connection, path: Path, session_id: str, kept: _Kept) -> bool:
    """Write down, in the caller's write transaction, whether this version of the file is a leftover
    (``_leftover``), so no later pass goes through the file again; and say ONCE for that version, at ERROR, that
    a file which is not one is kept, and what to run. The record is in the ``state.db`` whose rows it speaks of:
    a ``state.db`` put back from a backup brings its own. The answer."""
    seen, leftover, only = kept.seen, _leftover(conn, session_id, kept), len(_only_in_file(kept.ids, kept.home))
    conn.execute("INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)", (_KEPT_KEY + session_id, json.dumps(
        {"generation": seen.generation, "heat": seen.heat, "version": seen.version, "mark": seen.mark,
         "leftover": leftover, "only": only, "path": str(path), "at": time.time()})))
    if leftover:
        return True
    if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
        todo = ("state.db does not hold that session at all, so the file is its only copy: it is a SQLite database "
                "and is not moved or deleted")
    elif _let_go(conn, session_id, seen):
        todo = ("A fold of this file finished at the version it is at, and state.db dropped or rewrote those "
                "messages since. If that was on purpose (a rewind, a prompt rewritten after its turn) nothing is to "
                "do: the next heat of the session sets the file aside. If state.db lost them (a salvage, a restore) "
                "they are only in this file: it is a SQLite database, and no command brings them home")
    else:
        todo = (f"`hermes sessions heat {session_id}` registers the file again when state.db holds no message the "
                f"file lacks, and `hermes sessions fold {session_id}` then brings its rows home; when the heat "
                f"refuses, `hermes sessions release {session_id} --discard-file` prints what each side holds and "
                "sets the file aside")
    logger.error("%s holds %d message(s) of session %s that state.db does not have. The file is kept where it is: "
                 "no sweep moves or deletes it. %s", path, only, session_id, todo)
    return False


def _keep_damaged(path: Path, session_id: str, damaged: _Damaged) -> Path:
    """Keep a file no registry row names that cannot be read as a session's file in ``.trash/`` as ``.damaged``
    and say so at ERROR: what can still be read of it is the only copy of whatever the
    home file was not brought up to. The caller holds the home file's write lock."""
    kept = session_file.to_trash(path, suffix=".damaged")
    logger.error("%s cannot be read as the file of session %s (%s) and no registry row names it. It is kept as %s: "
                 "the rows that can still be read are read with `sqlite3`", path, session_id,
                 damaged.detail, kept)
    return kept


def _kept(conn: sqlite3.Connection, path: Path, session_id: str) -> "_Kept | _Damaged | None":
    """Why the file at ``path``, which no registry row names, is not a leftover, read in the caller's write
    transaction (a heat; the sweep goes through the file outside it): its ``_Kept`` when it holds messages and the
    home file did not let it go at the version it is at (``_judged``), ``_Damaged`` when it cannot be read as a
    session's file. None for a leftover: a file a fold checked in, unwritten since; the file of a heat that died
    before it registered (``_leftover``); and one that holds no message."""
    seen = _examine(path, session_id)
    if not isinstance(seen, _Seen) or _judged(conn, session_id, seen):
        return seen if isinstance(seen, _Damaged) else None
    kept = _examine(path, session_id, lambda read: read(conn))
    if isinstance(kept, _Kept):
        return None if _leftover(conn, session_id, kept) else kept
    return kept if isinstance(kept, _Damaged) else None


def _adopt(conn: sqlite3.Connection, session_id: str, path: Path, found: os.stat_result, kept: _Kept) -> int:
    """Name a kept file (``_kept``) as the session's again, in the caller's write transaction; how many message rows
    it holds. Only when the home file holds no message of the session the file lacks (a fold deletes those), none
    the file holds otherwise in any column a fold writes (a fold writes the file's row over it) and nothing else
    was given the ids of the file's block. A fold then brings every row of the file home."""
    generation, heat, ids, home = kept.seen.generation, kept.seen.heat, kept.ids, kept.home
    only = _only_in_file(ids, home)
    discard = (f"nothing was changed. `hermes sessions release {session_id} --discard-file` prints what each side "
               "holds; with `--accept-loss` state.db keeps its rows and the file is kept in sessions/.trash as "
               "*.released")
    if mine := _only_in_file(home, ids):
        raise SessionFileRefused("differs", (
            f"{path} holds {len(only)} message(s) of session {session_id!r} that state.db does not have, and "
            f"state.db holds {len(mine)} the file does not ({len(mine & only)} of them under an id where the file "
            f"holds another message or the same one otherwise), so neither is the whole session; {discard}"))
    last = generation + SESSION_ID_BLOCK - 1
    # The file's rows below its block were the home file's own when it was heated; the home file was put back
    # from before some of them and may have numbered another session's rows alike since. A fold would refuse on
    # the first such id (``differs``) with the session already out of the home file's hands, so it is looked for
    # here, before the registry changes.
    earlier = sorted(row_id for row_id in only if row_id < generation)
    taken = any(conn.execute(f"SELECT 1 FROM messages WHERE id IN ({', '.join('?' * len(some))}) LIMIT 1", some).fetchone()
                for some in (earlier[at:at + 500] for at in range(0, len(earlier), 500)))
    # The block may be in the home file's record as this very heat's: a ``state.db`` put back from after the heat
    # was let go, or from the middle of it. As another session's or another heat's it was handed out again.
    if (taken or session_blocks.owner(conn, generation) not in (None, (session_id, heat))
            or conn.execute("SELECT 1 FROM session_file_positions WHERE generation = ?", (generation,)).fetchone()
            or conn.execute("SELECT 1 FROM messages WHERE id BETWEEN ? AND ? AND session_id IS NOT ? LIMIT 1",
                            (generation, last, session_id)).fetchone()):
        raise SessionFileRefused("differs", (
            f"state.db has given message ids that {path} holds to another session since that file was made; {discard}"))
    session_blocks.record(conn, session_id, generation, heat)
    conn.execute("UPDATE sessions SET file_state = 'file' WHERE id = ? AND file_state IS NULL", (session_id,))
    # Version 0: the home file was brought up to nothing of this file, so no copy of it is an older one.
    conn.execute(_PUT_POSITION, (session_id, found.st_dev, found.st_ino, 0, None, generation, heat))
    conn.execute("DELETE FROM state_meta WHERE key = ?", (_KEPT_KEY + session_id,))
    logger.warning("session %s: %s, which holds %d message(s) state.db does not have, is its file again", session_id,
                   path, len(only))
    return len(ids)


@contextmanager
def _in_its_shard(made: Path) -> Iterator[None]:
    """Refuse a heat whose shard folder, or the file it makes there (``made``), is moved away while it runs: each of its
    steps opens one of the two by name. What it raised has rolled its home transaction back."""
    try:
        yield
    except FileNotFoundError as exc:
        session_file.refuse_link_at(made)
        raise SessionFileRefused("changed", (f"{made.parent} or the file this heat made in it was moved away meanwhile "
                                             f"({exc}); the session stays in state.db: heat it again")) from exc


def heat(admin: AdminFile, session_id: str, *, source: Optional[str] = None,
         on_step: Step = lambda step: None) -> SessionFileMove:
    """Make the file of a session the home file holds. With ``source`` a session the home file does not hold yet is
    made there first. ``on_step`` is called after each numbered step: ``heat:1`` the file is made (under a name of
    this heat's own, ``session_file.heating_path``), ``heat:2`` it holds the session, ``heat:3`` it has the
    session's name and the registry names it (one home transaction). A file that is already at the session's path and holds messages
    the home file did not let go as it is (``_kept``) is not replaced: it is named as the session's file again
    (``adopted``, no step), or the heat is refused (``differs``) when the home file holds messages it lacks.
    Refused (``lab``) before anything outside a lab home (``require_session_files_lab``)."""
    require_session_files_lab()
    started = time.monotonic()
    session_file.refuse_unsupported_system()
    session_file.refuse_links(admin.db_path.parent, [session_id])
    path = session_file.path_for(admin.db_path.parent, session_id)
    adopted: list[int] = []
    number = secrets.randbits(63)  # this heat's own: in the block's record and in the file it makes
    made = session_file.heating_path(path, number)  # where it makes the file: published at ``path`` by ``register``

    def claim(conn: sqlite3.Connection) -> int:
        if (state := _state(conn, session_id)) is not None:
            raise SessionFileRefused("state", f"session {session_id!r} is already {state!r}")
        if not session_file.made(path.parent):
            session_file.refuse_link_at(path)  # not there because ``sessions/`` was swapped for a link
            raise SessionFileRefused("unprepared", f"{path.parent} is not there: run `hermes sessions prepare`")
        found = session_file.look(path)
        session_file.refuse_link_at(path)
        # A session id is its own file name, and a volume that folds case gives two ids one name: the file at the
        # path may be another session's, registered and live.
        other = conn.execute(
            "SELECT s.id FROM sessions s LEFT JOIN session_file_positions p ON p.session_id = s.id WHERE s.id <> ? "
            "AND s.file_state IS NOT NULL AND (lower(s.id) = lower(?) OR (p.device = ? AND p.inode = ?))",
            (session_id, session_id, *((found.st_dev, found.st_ino) if found else (None, None)))).fetchone()
        if other is not None and session_file.path_for(admin.db_path.parent, other[0]).parent == path.parent:
            raise SessionFileRefused("name", f"{path} is the file of session {other[0]!r}: fold that session first")
        if found is not None:
            if isinstance(kept := _kept(conn, path, session_id), _Kept):
                adopted[:] = [_adopt(conn, session_id, path, found, kept)]
                return 0
            if isinstance(kept, _Damaged):
                _keep_damaged(path, session_id, kept)
            else:  # what a heat that died, or a fold, left: no registry row names it
                session_file.to_trash(path)
                conn.execute("DELETE FROM state_meta WHERE key = ?", (_KEPT_KEY + session_id,))
        return session_blocks.take(conn, session_id, number)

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
        for table, (where, key) in _held(holder, conn, session_id).items():
            _copy(conn, file, table, f"SELECT * FROM {table} WHERE {where} = ?", (key,))
        # After the rows, so each is in the file as the home file has it: the triggers and the journal see what is
        # written from here on, and a row that was there already costs the journal nothing.
        for statement in session_file.schema_statements()[1]:
            file.execute(statement)
        session_copy.prepare(file)
        file.execute("COMMIT")
        return rows

    def register(conn: sqlite3.Connection) -> None:
        session_file.refuse_link_at(made)
        with closing(session_file.open_reader(made, session_id)) as reader:
            if found := differences(conn, reader, session_id, columns=_columns(conn, "sessions"), position=False):
                raise SessionFileRefused("changed", f"session {session_id!r} was written while it was copied "
                                                    f"({', '.join(found)}): heat it again")
            # A turn or a compression may be running: what it holds goes with the session, in this transaction.
            for table, (where, key) in _held(holder, conn, session_id).items():
                sql = f"SELECT * FROM {table} WHERE {where} = ?"
                if [tuple(row) for row in conn.execute(sql, (key,))] != [tuple(row) for row in reader.execute(f"SELECT * FROM {table}")]:
                    raise SessionFileRefused("changed", f"session {session_id!r} was taken or let go by a turn while it "
                                                        "was copied: heat it again")
                conn.execute(f"DELETE FROM {table} WHERE {where} = ?", (key,))
            position = _position(reader, made)  # the same file under either name
        if conn.execute("UPDATE sessions SET file_state = 'file' WHERE id = ? AND file_state IS NULL",
                        (session_id,)).rowcount != 1:
            raise SessionFileRefused("state", f"session {session_id!r} is no longer in the home file alone")
        # Last, and under the home file's write lock: the file gets the session's name only whole, and only in the
        # transaction that registers it. A kill before the commit leaves it there unwritten (``_leftover``).
        # The reader is closed FIRST: SQLite keeps one shared-memory file for a database in a process, named
        # after the first name the process opened it by. A connection this process opened at the session's name
        # while a reader was open on the heat's own name would share ``<heat's name>-shm``, which ``discard``
        # then unlinks, and every other process would use ``<session's name>-shm``: two writers, each sure it
        # holds the write lock.
        session_file.publish(made, path, position[:2])
        conn.execute(_PUT_POSITION, (session_id, *position))

    with admin._writer("heat_session") as holder, _in_its_shard(made):
        # Before a session row is made for it; with the guards, or the home file would take the session's rows.
        holder._read_retrying_ioerr(lambda conn: session_blocks.require_home(conn, guards=True))
        if source is not None:
            _insert_session_row(holder, session_id, source)
        _close_own(holder, session_id)  # the file of an earlier heat, which ``claim`` moves away
        first_id = holder._execute_write(claim)
        if adopted:
            return SessionFileMove(session_id, "adopted", adopted[0], time.monotonic() - started)
        file = session_file.create(made, session_id, first_id, number)
        registered = False
        try:
            try:
                on_step("heat:1")
                rows = holder._read_retrying_ioerr(copy)
                session_file.checkpoint(file)  # no WAL goes with the file to the session's name
            finally:
                file.close()
            session_file.full_flush(made)
            on_step("heat:2")
            holder._execute_write(register)
            registered = True
        finally:
            if registered:
                session_file.discard(made)  # the session's name is the file's other link
            else:
                # A heat that did not register may hold the only copy of what it copied: ``state.db`` was put
                # back from before those rows while the heat ran, and that is why it was refused.
                try:
                    _unfinished(made, session_id)
                except (SessionFileRefused, sqlite3.Error, OSError) as exc:
                    logger.error("%s, which a heat of session %s made and did not register, could not be gone "
                                 "through (%s); it stays where it is", made, session_id, exc)
        on_step("heat:3")
    return SessionFileMove(session_id, "heated", rows, time.monotonic() - started)


def _close_own(holder, session_id: str) -> None:
    """Close this process's own writer of a session's file, which the router keeps open between turns."""
    if holder.session_files is not None:
        holder.session_files.drop(session_id)


def _put_aside(holder, session_id: str, path: Path, position: tuple, *, suffix: str = "",
               follow: bool = False) -> Optional[Path]:
    """Trash one file (a refused heat's, a damaged or a released one) and say where it went: only that file (another
    heat may have put its own at the path), and only while no registry row names the session's file, both read under
    the home file's write lock. None when it was not moved."""
    def unnamed(conn: sqlite3.Connection) -> Optional[Path]:
        found = session_file.look(path)
        if found is not None and (found.st_dev, found.st_ino) == position[:2] and _state(conn, session_id) is None:
            return session_file.to_trash(path, suffix=suffix, follow=follow)
        return None

    return holder._execute_write(unnamed)


def _begin(file: sqlite3.Connection) -> bool:
    try:
        file.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if is_sqlite_lock_error(exc):
            return False
        raise
    return True


def fold(admin: AdminFile, session_id: str, *, offline: bool = False, give_up: bool = True,
         on_step: Step = lambda step: None) -> SessionFileMove:
    """Check a session's file back in. ``busy`` (nothing changed) when another connection is writing the file. The
    fold holds the FILE's write lock from its first read to the registry's last word, ``offline`` too, so no writer
    commits a row the fold did not read. ``offline`` is for a home whose processes are stopped: the file is not
    marked, and the fold does not stay off the home file's write lock between its transactions. Without
    ``give_up`` (a copy that is being made whole, ``session_whole``) a file that cannot be read changes nothing:
    the session stays registered, where a home gives it back to ``state.db`` with what ``state.db`` holds.
    ``on_step``: ``fold:1`` the file is marked, ``fold:2`` the home file holds what the file holds, ``fold:3``
    the registry says so, ``fold:4`` the file is checkpointed and closed. ``sweep`` renames the file into ``.trash/``
    ``TRASH_GRACE_S`` later."""
    started = time.monotonic()
    path = session_file.path_for(admin.db_path.parent, session_id)
    _brought_up(admin, session_id)
    if (state := state_of(admin, session_id)) != "file":
        raise SessionFileRefused("state", f"session {session_id!r} is {state!r}, not in a file of its own")
    busy = SessionFileMove(session_id, "busy", 0, 0.0)
    damaged = session_file.look(path)  # the file this fold reads: the one it may give up
    try:
        file = session_file.open_writer(path, session_id, busy_s=0.0)
    except SessionFileMissing:
        logger.error("session %s is registered in a file of its own and %s is not there; it is not made again",
                     session_id, path)
        raise
    except SessionFileDamaged:
        if give_up:
            _give_up(admin, session_id, path, damaged)
        raise
    except sqlite3.OperationalError as exc:
        if not is_sqlite_lock_error(exc):
            raise
        return busy
    with closing(file):
        if not _begin(file):
            return busy
        if not offline:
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
            if give_up:
                _give_up(admin, session_id, path, damaged)
            raise SessionFileDamaged(session_id, path, health)
        rows, hold_s = _check_in(admin, session_id, path, file, offline, on_step)
    with admin._writer("fold_session") as holder:
        _close_own(holder, session_id)
    on_step("fold:4")
    return SessionFileMove(session_id, "folded", rows, time.monotonic() - started, hold_s)


def _check_in(admin: AdminFile, session_id: str, path: Path, file: sqlite3.Connection, offline: bool,
              on_step: Step) -> tuple[int, float]:
    def stop(why: str) -> None:
        if not offline:
            file.execute("DELETE FROM session_file_retired")
        file.execute("COMMIT")
        logger.error("fold of session %s stopped: %s; the session stays in its file", session_id, why)

    with admin._writer("fold_session") as holder:
        moving = _Fold(holder, file, session_id, path, paced=not offline)
        try:
            rows = moving.apply()
            on_step("fold:2")
            found = moving.settle()
        except SessionFileRefused as exc:
            stop(str(exc))
            raise
    if found:
        stop(f"the home file and {path} differ in {', '.join(found)}")
        raise SessionFileRefused("differs", f"the home file and {path} differ in {', '.join(found)}; "
                                 + _WAY_OUT.format(session_id))
    on_step("fold:3")
    file.execute("COMMIT")
    if not offline:
        session_file.checkpoint(file)
    return rows, moving.longest_hold_s


def _give_up(admin: AdminFile, session_id: str, path: Path, damaged: Optional[os.stat_result]) -> None:
    """A file that cannot be read: the session keeps what the home file holds and the file is kept in ``.trash/``.
    Only the file this fold read is given up and moved: a heat that ran in between has put its own at the path."""
    trash = path.parent.parent / ".trash"
    if damaged is None or not session_file.made(trash):
        raise SessionFileRefused("unprepared", f"{trash} is not there to keep the damaged file of session "
                                               f"{session_id!r} in; nothing was changed: run `hermes sessions prepare`")
    identity = (damaged.st_dev, damaged.st_ino)

    def release(conn: sqlite3.Connection) -> bool:
        found = session_file.look(path)
        if found is None or (found.st_dev, found.st_ino) != identity:
            return False
        conn.execute("UPDATE sessions SET file_state = NULL WHERE id = ? AND file_state = 'file'", (session_id,))
        conn.execute("DELETE FROM session_file_positions WHERE session_id = ?", (session_id,))
        return True

    with admin._writer("fold_session") as holder:
        kept = (_put_aside(holder, session_id, path, identity, suffix=".damaged", follow=True)
                if holder._execute_write(release) else None)
    logger.error("the file of session %s is damaged and %s; the session has what state.db holds", session_id,
                 f"was kept as {kept}" if kept else "another file had taken its place before it could be moved")


def _file_ids(holder, path: Path, session_id: str) -> tuple[Optional[_Rows], list[str]]:
    """``(the messages a session's file holds, by id, the columns they were read by)``; None for the first when the
    file is not there or cannot be read now."""
    try:
        with closing(session_file.open_reader(path, session_id)) as reader:
            names = holder._read_retrying_ioerr(lambda conn: _fold_columns(conn, reader))
            return _messages(reader, session_id, names), names
    except (sqlite3.Error, SessionFileMissing, SessionFileDamaged, SessionFileRefused):
        return None, holder._read_retrying_ioerr(lambda conn: _columns(conn, "messages"))


def _checkpointed(path: Path, session_id: str) -> None:
    """Bring the whole WAL of a file that is about to be kept in ``.trash/`` into the file, on a connection of its
    own that is closed before the move. Refused, with nothing changed, while another connection keeps the WAL from
    emptying. A file that is not there, holds nothing or is not a database has no WAL to bring in."""
    found = session_file.look(path)
    if found is None or not found.st_size:
        return
    try:
        conn = session_file._connect(path, session_id, write=True, busy_s=1.0)
    except SessionFileMissing:
        return
    try:
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        if is_sqlite_lock_error(exc):
            busy = 1
        elif session_file.damage(exc) is not None:
            return
        else:
            raise
    finally:
        conn.close()
    if busy:
        raise SessionFileRefused("in_use", f"another connection is reading or writing {path}, so its WAL could not be "
                                           "brought into it; nothing was changed: run it again")


def release(admin: AdminFile, session_id: str, *, dry_run: bool = False,
            discard_file: bool = False) -> SessionFileRelease:
    """Give a session back to the home file, in ONE home transaction, with what the home file holds. Without
    ``discard_file`` only a session whose file is gone, or holds 0 bytes: what the file was given after the version
    the home file was brought up to is lost with the file. With ``discard_file`` also one whose file is there (the
    way out of a fold that refuses): the file is kept in ``.trash/`` as ``.released``. It is put
    there BEFORE the registry gives the session back, inside that transaction: a release that stops in between
    (no ``.trash/``, a kill) leaves the file kept and the session registered, never a file the sweep may delete,
    and the release is run again. The file's WAL is brought into it first (``_checkpointed``), and a file whose WAL
    is not empty is not moved: the two are renamed one after the other, and a kill between them would leave the
    kept file without what was only in its WAL. With ``discard_file`` also a session the home file holds whose
    path has a file no registry row names (one the sweep keeps, ``_kept``): that file is kept the same way and the
    registry is not changed. With ``dry_run`` no row, no table and no file changes: the answer is what
    the release would leave, after the same refusals."""
    session_file.refuse_links(admin.db_path.parent, [session_id])
    path = session_file.path_for(admin.db_path.parent, session_id)
    if not dry_run:
        _brought_up(admin, session_id)
    aside: list[tuple[int, int]] = []

    def give_back(conn: sqlite3.Connection) -> SessionFileRelease:
        # A preview adds no piece a later release added (``_brought_up``), so it reads a store that lacks some.
        state = "file" if dry_run and _says_in_a_file(conn, session_id) else _state(conn, session_id)
        found = session_file.look(path)
        session_file.refuse_link_at(path)  # a file that is gone because its folder was swapped is not released
        if state != "file" and not (state is None and discard_file and found is not None):
            raise SessionFileRefused("state", f"session {session_id!r} is {state!r}, not in a file of its own")
        copied = conn.execute("SELECT version, device FROM session_file_positions WHERE session_id = ?",
                              (session_id,)).fetchone() if _columns(conn, "session_file_positions") else None
        if not discard_file:
            if found is not None and found.st_size:
                raise SessionFileRefused("present", f"{path} is there: fold the session instead. If the fold refuses, "
                                         + _WAY_OUT.format(session_id))
            if found is None and copied is not None and os.stat(path.parent).st_dev != copied[1]:
                # A volume that is not mounted shows the empty directory under its mount point.
                raise SessionFileRefused("unknown", (
                    f"{path.parent} is not on the volume the file of session {session_id!r} was made on, so the file "
                    "may be on a volume that is not mounted; nothing was changed. If this home was copied or restored "
                    "to another volume, `--discard-file` releases the session"))
        aside[:] = [] if found is None or found.st_size else [(found.st_dev, found.st_ino)]
        ids = _messages(conn, session_id, names)
        if not dry_run:
            if found is not None and found.st_size:
                wal = session_file.look(Path(f"{path}-wal"))
                if wal is not None and wal.st_size:
                    raise SessionFileRefused("in_use", f"{path} was written while it was being released; nothing "
                                                       "was changed: run the release again")
                logger.error("the file of session %s is kept as %s", session_id,
                             session_file.to_trash(path, suffix=".released"))
            conn.execute("UPDATE sessions SET file_state = NULL WHERE id = ?", (session_id,))
            conn.execute("DELETE FROM state_meta WHERE key = ?", (_KEPT_KEY + session_id,))
            conn.execute("DELETE FROM session_file_positions WHERE session_id = ?", (session_id,))
        return SessionFileRelease(
            session_id, len(ids), max(ids, default=None), copied[0] if copied else None,
            file_rows=None if in_file is None else len(in_file),
            only_in_file=None if in_file is None else len(_only_in_file(in_file, ids)),
            only_in_store=None if in_file is None else len(_only_in_file(ids, in_file)))

    with _previewed(admin) if dry_run else admin._writer("release_session_file") as holder:
        session_file.refuse_link_at(path)  # the read would leave SQLite's files beside what the link leads to
        in_file, names = _file_ids(holder, path, session_id)
        if dry_run:
            return holder._read_retrying_ioerr(give_back)
        if discard_file:
            session_file.refuse_link_at(path)
            _checkpointed(path, session_id)
        released = holder._execute_write(give_back)
        if aside:  # a file that holds nothing: only that file, and only while no new heat has registered one
            _put_aside(holder, session_id, path, aside[0])
    logger.error("session %s was given back to state.db without its file %s: what the file held after version %s is lost",
                 session_id, path, released.version)
    return released


def _named(conn: sqlite3.Connection, home: Path, session_id: str) -> bool:
    """Whether the registry names the file at the path of ``session_id`` as a session's: this one's, or that of an
    id that differs in case only and is kept in the same shard, which a volume that folds case has at the same
    path."""
    shard = session_file.path_for(home, session_id).parent
    return any(other == session_id or session_file.path_for(home, other).parent == shard for (other,) in conn.execute(
        "SELECT id FROM sessions WHERE lower(id) = lower(?) AND file_state IS NOT NULL", (session_id,)))


def trash_removed(admin: AdminFile, session_ids: Iterable[str]) -> int:
    """Set the file of each session that was deleted aside in ``.trash/`` as ``DELETED``; how many. Nothing
    deletes it from there: a session can look empty to the ``state.db`` that deletes it (one put back from before
    its heat) while its file holds every turn. Only a file no registry row names, read under the home file's
    write lock: an id that was made again and heated keeps its file. A home that was never prepared has none and
    is not opened."""
    home = admin.db_path.parent
    if not session_file.made(home / "sessions" / ".trash"):
        return 0
    session_ids = list(session_ids)
    try:
        session_file.refuse_links(home, session_ids)
    except SessionFileRefused as exc:  # the delete has committed: nothing here fails it
        logger.warning("the files of deleted sessions stay where they are: %s", exc)
        return 0
    found = []
    for session_id in session_ids:
        try:
            if session_file.look(path := session_file.path_for(home, session_id)) is not None:
                found.append((session_id, path))
        except SessionFileRefused:
            continue  # no file name, or a file that cannot be looked at now: the sweep comes back to it
    if not found:
        return 0

    def unnamed(conn: sqlite3.Connection, session_id: str, path: Path) -> int:
        if _named(conn, home, session_id) or session_file.look(path) is None:
            return 0
        session_file.refuse_link_at(path)
        # The file and its WAL are renamed one after the other: a kill between the two would leave the set-aside
        # file without what was only in its WAL.
        _checkpointed(path, session_id)
        session_file.to_trash(path, suffix=DELETED)
        conn.execute("DELETE FROM state_meta WHERE key = ?", (_KEPT_KEY + session_id,))
        return 1

    moved = 0
    with admin._writer("remove_session_files") as holder:
        for session_id, path in found:
            try:
                moved += holder._execute_write(lambda conn, session_id=session_id, path=path: unnamed(conn, session_id, path))
            except SessionFileRefused as exc:  # open in this process: the sweep takes it once it is closed
                logger.warning("the file of deleted session %s stays in its shard for the sweep: %s", session_id, exc)
    return moved


def _unfinished(made: Path, session_id: str) -> bool:
    """What a heat of ``session_id`` that did not register left under its own name
    (``session_file.heating_path``): deleted when it holds no message (whether it was), else set aside in
    ``.trash/`` as ``UNFINISHED`` for ``purge``. It is a copy of what the home file held of the session then, and
    a ``state.db`` put back from before that no longer holds it."""
    session_file.refuse_link_at(made)
    try:
        if os.path.samefile(made, session_file.path_for(made.parents[2], session_id)):
            # The heat registered and was killed before it took its own name away: the file is the session's,
            # live under that name. Never opened by this one (the shared-memory file would be named after it).
            session_file.discard(made)
            return True
    except FileNotFoundError:
        pass
    # A killed heat's WAL is its own. With it beside the file nothing says the file holds nothing
    # (``_not_whole``), and the purge would keep it for good.
    _checkpointed(made, session_id)
    found = _examine(made, session_id)
    if isinstance(found, _Seen) and _holds_nothing(made, session_id, a_session_file=True):
        found = None
    if found is None:
        session_file.discard(made)
        return True
    session_file.make_folder(made.parent.parent / ".trash")
    kept = session_file.to_trash(made, suffix=UNFINISHED)
    logger.warning("%s, which a heat of session %s left unfinished, holds messages and is set aside as %s; "
                   "`hermes sessions purge` deletes it once state.db or the session's file holds them all", made,
                   session_id, kept)
    return False


def _held_elsewhere(read: Callable[[Callable[[sqlite3.Connection], Any]], Any], home: Path, path: Path,
                    session_id: str) -> tuple[int, int, bool]:
    """For ``purge``. ``(how many messages the trashed file at path holds that the session does not hold alike, how many
    tool attempts (``_attempts_only_in_file``), whether the home file holds the session at all)``. The session is its
    live file while the registry names one, and only that: the rows the home file still has of it are from before the
    heat, and the next fold writes over them. Else it is the home file's rows. What the home file holds, and which file
    it names as the session's, are read in ONE read transaction of it; the live file is read inside that. A live
    file that cannot be read now is not shown to hold anything. ``sqlite3.Error`` when the trashed file cannot be
    read through."""
    def compared(conn: sqlite3.Connection) -> tuple[int, int, bool]:
        own = not conn.in_transaction
        if own:
            conn.execute("BEGIN")
        try:
            known = conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is not None
            in_file = "file_state" in _columns(conn, "sessions") and _registered(conn, session_id) is not None
            with closing(session_file.open_reader(path, session_id)) as reader:
                names = _fold_columns(conn, reader)
                ids = _messages(reader, session_id, names)
                if not in_file:
                    return (len(_only_in_file(ids, _messages(conn, session_id, names))),
                            _attempts_only_in_file(reader, conn, session_id), known)
                try:
                    with closing(session_file.open_reader(session_file.path_for(home, session_id), session_id)) as live:
                        return (len(_only_in_file(ids, _messages(live, session_id, names))),
                                _attempts_only_in_file(reader, live, session_id), known)
                except (sqlite3.Error, SessionFileMissing, SessionFileDamaged, SessionFileRefused):
                    return len(ids), 0, known
        finally:
            if own and conn.in_transaction:
                conn.execute("ROLLBACK")

    return read(compared)


KEPT_KEYS = ("kept", "files", "bytes", "staging", "staging_bytes")
_SIDES = ("-wal", "-shm", "-journal")
#: Not a file anybody set aside: an import of an earlier release reserved ``.trash/`` as a home and left its lock there.
_LOCK = "gateway.lock"


def _aside_size(path: Path) -> int:
    size = 0
    for side in ("", *_SIDES):
        try:
            size += os.lstat(f"{path}{side}").st_size
        except OSError:
            pass
    return size


def _staging(home: Path) -> list[Path]:
    """What a killed heat left under a hidden name of its own in the shards."""
    return list((home / "sessions").glob("[0-9a-f][0-9a-f]/.*.heating"))


def kept_files(admin: AdminFile) -> dict[str, int]:
    """What nothing deletes on its own, for a person to see: ``kept`` files in the shards that hold messages the
    home file lacks or cannot be said to hold (``_note``); the ``files`` and ``bytes`` set aside in
    ``sessions/.trash``; and the ``staging`` files (and ``staging_bytes``) killed heats left in the shards."""
    def noted(conn: sqlite3.Connection) -> int:
        kept = 0
        for (value,) in conn.execute("SELECT value FROM state_meta WHERE key GLOB ?", (_KEPT_KEY + "*",)):
            try:  # a file someone moved out of its shard since is not counted: no sweep comes by to clear its note
                note = json.loads(value)
                kept += not note.get("leftover") and session_file.look(Path(note["path"])) is not None
            except (ValueError, AttributeError, KeyError, TypeError, SessionFileRefused):
                kept += 1
        return kept

    home = admin.db_path.parent
    trash = home / "sessions" / ".trash"
    if not session_file.made(trash):  # never prepared (every home on the default provider): nothing else is read
        return dict.fromkeys(KEPT_KEYS, 0)
    aside = [_aside_size(path) for path in trash.iterdir() if not path.name.endswith(_SIDES) and path.name != _LOCK]
    staging = [_aside_size(path) for path in _staging(home)]
    with admin._reader() as holder:
        return {"kept": holder._read_retrying_ioerr(noted), "files": len(aside), "bytes": sum(aside),
                "staging": len(staging), "staging_bytes": sum(staging)}


def _beside(path: Path) -> str:
    """The WAL or rollback journal beside ``path`` that holds bytes, by its ending; "" when there is none. What
    cannot be looked at counts as there."""
    for side in ("-wal", "-journal"):
        try:
            if os.lstat(f"{path}{side}").st_size:
                return side
        except FileNotFoundError:
            continue
        except OSError:
            return side
    return ""


Read = Callable[[Callable[[sqlite3.Connection], Any]], Any]


def _why_kept(read: Read, home: Path, path: Path, session_id: str) -> str:
    """Why the file at ``path`` in ``.trash/`` is not shown to be a copy: "" only when it holds no message, or
    reads whole (``_not_whole``) and ``state.db`` or the session's live file holds every one of its messages
    alike and every one of its tool attempts (``_held_elsewhere``, one read through ``read``). For ``purge``, which
    deletes on "". No connection
    writes a file in ``.trash/``, so a WAL or journal that holds bytes is not expected and nothing is shown of a
    file that has one: beside it, or left at the session's place when the file was moved from there without it (a
    kill between the two renames of ``to_trash``). The ``-wal`` and ``-shm`` this read itself made beside such a
    file are taken away again."""
    if side := _beside(path):
        return f"{path.name}{side} is beside it and may hold what the file does not"
    try:
        place = session_file.path_for(home, session_id)
        if session_file.look(place) is None and (side := _beside(place)):
            return f"{place.name}{side}, which it was written with, is still in its shard without it"
    except SessionFileRefused as exc:
        return str(exc)
    made: list[str] = []
    try:
        made = [side for side in ("-wal", "-shm") if session_file.look(Path(f"{path}{side}")) is None]
        seen = _examine(path, session_id)
        if seen is None:
            return ""
        if isinstance(seen, _Damaged):
            return f"it cannot be read as a session's file ({seen.detail})"
        with closing(session_file.open_reader(path, session_id)) as reader:
            if why := _not_whole(reader, path):
                return f"it does not read whole ({why})"
        only, attempts, known = _held_elsewhere(read, home, path, session_id)
    except SessionFileMissing:
        return "it is no longer there: another purge took it"
    except (SessionFileRefused, SessionFileDamaged) as exc:
        return str(exc)
    except sqlite3.Error as exc:
        return f"it cannot be read through ({exc})"
    except _NOT_ROWS as exc:
        return f"it cannot be read through: {_not_rows(exc)}"
    finally:
        if made and not _beside(path):  # nothing was written to it: what the read left holds nothing
            with suppress(OSError, SessionFileRefused), session_file.inside(path.parent) as folder:
                for side in made:
                    with suppress(OSError):
                        os.unlink(f"{path.name}{side}", dir_fd=folder)
    if only:
        return (f"it holds {only} message(s) of session {session_id} that neither state.db nor the session's "
                "file holds" + ("" if known else ", and state.db holds no such session"))
    return (f"it holds {attempts} tool attempt(s) of session {session_id} that state.db does not hold, nor a live file "
            "of the session" if attempts else "")


def _set_aside(trash: Path) -> Iterable[tuple[Path, Optional[str], str]]:
    """``(path, the session it is of, why it is there)`` for each file in ``sessions/.trash``. The session is None
    for a file under a name this module does not give, or that is not a plain file: it is not opened."""
    for path in sorted(trash.iterdir()):
        if path.name.endswith(_SIDES) or path.name == _LOCK:
            continue
        match = _ASIDE.fullmatch(path.name)
        try:
            plain = stat.S_ISREG(os.lstat(path).st_mode)
        except OSError:
            plain = False
        why = _WHY_ASIDE.get(match["why"] or "") if match is not None and plain else None
        if match is None or why is None:
            yield path, None, "not a name Hermes gives a file"
        else:
            yield path, match["staged"] or match["session"], why


def purge(admin: AdminFile, *, dry_run: bool = False) -> list[dict[str, Any]]:
    """Go through every file set aside in ``sessions/.trash`` and delete those ``_why_kept`` shows to be a copy:
    the ONE place a file that holds messages is deleted, and only a person runs it (``hermes sessions purge``,
    which holds the home's maintenance reservation, so no import or restore replaces ``state.db`` meanwhile).
    Each file is gone through and unlinked inside ONE write transaction of ``state.db``, the lock every step of a
    heat and a fold takes: neither changes what ``state.db`` holds between the compare and the unlink. With
    ``dry_run`` nothing is deleted and no write lock is taken. One entry for each file: its ``path``, ``bytes``,
    ``why`` it is there (``_WHY_ASIDE``), whether it was ``deleted`` (with ``dry_run``: would be) and, when not,
    why it was ``kept``. A file under a name this module does not give is not opened and is kept."""
    home = admin.db_path.parent
    trash = home / "sessions" / ".trash"
    listed: list[dict[str, Any]] = []
    if not session_file.made(trash):
        return listed
    session_file.refuse_links(home)
    aside = list(_set_aside(trash))  # the live file of each is read as its session's: that may be no link either
    session_file.refuse_links(home, [session_id for _path, session_id, _why in aside if session_id is not None])

    def judged(conn: sqlite3.Connection, path: Path, session_id: str) -> str:
        if conn.execute("SELECT 1 FROM state_meta WHERE key=?", (DELETED_ROWS_PREFIX + session_id,)).fetchone():
            return f"session {session_id} was deleted, and the messages state.db still holds of it are on their way out"
        was = session_file.look(path)
        session_file.refuse_link_at(path)
        kept = _why_kept(lambda step: step(conn), home, path, session_id)
        if not kept and not dry_run:
            session_file.refuse_link_at(session_file.path_for(home, session_id))  # its live file was read too
            if not session_file.remove_aside(path, was, _SIDES):
                return "it is no longer the file that was gone through"
        return kept

    with (_previewed(admin) if dry_run else admin._writer("purge_session_files")) as holder:
        run = holder._read_retrying_ioerr if dry_run else holder._execute_write
        for path, session_id, why in aside:
            entry = {"path": str(path), "bytes": _aside_size(path), "why": why, "deleted": False,
                     "kept": "it is not a file Hermes set aside, so it was not opened"}
            if session_id is not None:
                entry["kept"] = run(lambda conn, path=path, session_id=session_id: judged(conn, path, session_id))
                entry["deleted"] = not entry["kept"]
            listed.append(entry)
    return listed


def sweep(admin: AdminFile, *, now: Optional[float] = None) -> dict[str, int]:
    """Set aside in ``.trash/`` each file no registry row names: one a fold marked after ``TRASH_GRACE_S``, any
    other after ``TRASH_KEEP_S`` (``trashed``). What a file HOLDS decides, each time, and no record of it: a file
    is moved only when the home file holds every one of its messages alike (``_leftover``). A file that fails the
    compare is ``kept`` in its shard, where one ERROR line says what to run (``_note``); one that cannot be read
    as a session's file goes to ``.trash/`` as ``.damaged``. Nothing in ``.trash/`` is deleted here (``purge``).
    ``deleted`` counts the one thing the sweep deletes: the staging file of a killed heat that holds no message
    (``_unfinished``). A file is gone through OUTSIDE the home file's write lock, and a kept one once for each
    version of it (``_note``): under the lock only its few identity rows and the home file's records of it are
    read, and the sweep stays off the lock after each file for as long as it held it."""
    now = time.time() if now is None else now
    home = admin.db_path.parent
    sessions = home / "sessions"
    done = {"trashed": 0, "deleted": 0, "kept": 0}
    if not session_file.made(sessions / ".trash"):
        return done
    session_file.refuse_links(home)
    kept: set[Path] = set()

    def age(path: Path) -> float:
        """Seconds since ``path`` was written; below every grace for a file that is gone."""
        found = session_file.look(path)
        return -1.0 if found is None else now - found.st_mtime

    def unnamed(conn: sqlite3.Connection, path: Path, compared: "_Kept | _Damaged | None") -> Optional[bool]:
        """Whether the file was moved; None when the file is no longer the one that was gone through outside the
        lock (the next pass takes it)."""
        # An unprepared store names no file.
        if ("file_state" in _columns(conn, "sessions") and _named(conn, home, path.stem)) or age(path) < 0:
            return False
        session_file.refuse_link_at(path)
        seen = _examine(path, path.stem)
        if isinstance(seen, _Seen) and isinstance(compared, _Damaged):
            seen = compared  # its messages could not be read through
        if isinstance(seen, _Damaged):
            _keep_damaged(path, path.stem, seen)
            return False
        if isinstance(seen, _Seen):
            # Gone through at this very version, outside the lock: a record that a fold finished here is not
            # that (a state.db salvaged after the fold has the record and lacks rows).
            if not isinstance(compared, _Kept) or compared.seen != seen:
                return None
            if not _note(conn, path, path.stem, compared):
                kept.add(path)
                return False
        grace = session_file.TRASH_GRACE_S if session_file.retired(path, path.stem) else session_file.TRASH_KEEP_S
        if age(path) <= grace:
            return False
        session_file.to_trash(path)
        conn.execute("DELETE FROM state_meta WHERE key = ?", (_KEPT_KEY + path.stem,))
        return True

    def a_session_file(path: Path) -> bool:
        """Whether ``path`` is where a session's file is kept: any other ``.db`` in a shard is not the sweep's."""
        try:
            return session_file.path_for(home, path.stem) == path
        except SessionFileRefused:
            return False

    def settle(holder, path: Path) -> bool:
        """Whether the file was moved. What needs the file or the home file's rows read is read here, before the
        write lock is asked for: a kept file already written down for the version it is at takes no lock at all."""
        compared: "_Kept | _Damaged | None" = None
        session_file.refuse_link_at(path)
        if isinstance(seen := _examine(path, path.stem), _Seen):
            if holder._read_retrying_ioerr(lambda conn: _noted(conn, path.stem, seen)) is False:
                kept.add(path)  # gone through at this version already, and kept
                return False
            found = _examine(path, path.stem, holder._read_retrying_ioerr)
            if not isinstance(found, (_Kept, _Damaged)):
                return False  # gone or emptied since the look: the next pass takes it
            compared = found
        timings: dict[str, float] = {}
        # Under the home file's write lock: no heat registers the file while it is looked at and moved.
        moved = holder._execute_write(lambda conn: unnamed(conn, path, compared), timings=timings)
        time.sleep(timings.get("exec_s", 0.0) + timings.get("commit_s", 0.0))
        return bool(moved)

    named = set(sessions_in_files(admin))
    with admin._writer("sweep_session_files") as holder:
        for path in sorted(sessions.glob("[0-9a-f][0-9a-f]/*.db")):
            try:
                if a_session_file(path) and path.stem not in named and age(path) > session_file.TRASH_GRACE_S:
                    done["trashed"] += settle(holder, path)
            except SessionFileRefused as exc:  # one file that cannot be looked at or is open here: the rest still go
                logger.warning("the sweep left %s where it is: %s", path, exc)
    for path in sessions.glob("[0-9a-f][0-9a-f]/.*.heating"):
        # What a heat that was killed left under its own name: never a session's file, never written by a turn.
        # Only a name and a shard ``heating_path`` gives: any other file is not the sweep's to open or delete.
        try:
            if (heated := session_file.heated_session(path)) is not None and age(path) > session_file.TRASH_KEEP_S:
                done["deleted"] += _unfinished(path, heated)
        except (SessionFileRefused, sqlite3.Error, OSError) as exc:
            logger.warning("the sweep left %s where it is: %s", path, exc)
    done["kept"] = len(kept)
    return done
