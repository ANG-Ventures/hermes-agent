"""The two verbs that move a session between the home file (``state.db``) and its own file (``session_file``).

``heat``: the home file holds the session; make its file, copy the session into it, then say so in the registry
(``sessions.file_state = 'file'`` and the position row, ONE home transaction: the commit point). From that commit the
home file refuses every write to the session's turn data (the guard triggers of ``_schema_ddl``). A heat never
replaces a file that holds messages and was made by a heat the home file has no record of (``_kept``): it names that
file again, or refuses. ``fold``:
bring the home file up to the session's file in home write transactions of at most ``FOLD_BATCH_ROWS`` message rows each, compare
the two (``differences``), then give the session back to the home file in ONE home transaction, the last. A process
killed between two steps leaves the session whole in the one place the registry names, and the verb runs again.
Nothing calls them but ``hermes sessions heat`` and ``fold``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Iterable, Optional, TypeVar

from persistence.core.admin import SESSION_ID_BLOCK, SessionFileMove, SessionFileRecord, SessionFileRelease
from persistence.core.errors import NotFound, SessionFileDamaged, SessionFileMissing, SessionFileRefused
from storage_errors import is_sqlite_lock_error

from .._last_active import _recompute_effective_last_active_for_session
from .._schema_ddl import TURN_OWNED_COLUMNS, has_session_file_guards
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
#: In the name of a live file a restore moved into ``.trash/`` before it put another heat's file in its place
#: (``set_aside``): kept, never swept.
REPLACED = ".replaced"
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
    """Move whatever is at a session's path into ``.trash/`` as ``REPLACED``, where no sweep deletes it, and say
    where it went; None when nothing is there. For a restore that is about to put another heat's file at the path:
    the caller holds the home's maintenance reservation. The file's WAL is brought into it first, and the move is
    refused (``in_use``) while it cannot be."""
    path = session_file.path_for(home, session_id)
    if session_file.look(path) is None:
        return None
    _checkpointed(path, session_id)
    return session_file.to_trash(path, suffix=REPLACED)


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

    def __init__(self, holder, file: sqlite3.Connection, session_id: str, path: Path) -> None:
        self.holder, self.file, self.session_id, self.path = holder, file, session_id, path
        self.generation, self.heat = session_file.block_of(file), session_file.heat_of(file)
        self.version = file.execute("SELECT version FROM session_copy_clock").fetchone()[0]
        self.mark = self._mark(self.version)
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
        if before is not None and before[0] != session["last_activity_at"]:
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
            return []

        return self.write(flip, passed=False)


_Rows = dict[int, bytes]
_Kept = tuple[int, Optional[int], _Rows, _Rows]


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


def _only_in_file(ids: _Rows, home: _Rows) -> set[int]:
    """The ids of the file's messages the home file does not hold: not at that id, or a row that differs there."""
    return {row_id for row_id, same in ids.items() if home.get(row_id) != same}


def _kept(conn: sqlite3.Connection, path: Path, session_id: str) -> Optional[_Kept]:
    """Why the file at ``path``, which no registry row names, is not a leftover: ``(its generation, its heat, the
    messages it holds, the messages the home file holds of the session)``, each by id (``_messages``), when it
    holds a message and the home file has no record of the heat that made it (``session_blocks.knows``: a
    ``state.db`` put back from before that heat, or from another history in which the same block went to another
    heat). The home file cannot say that it holds what such a file holds, so no sweep, no heat and no delete of the
    session moves it. None for a leftover (the home file has the record of a heat that died and of one whose file
    a fold checked in, and it was the truth when the fold ended), for a file that holds no message and for one
    that is not a session's file. A file that cannot be read now is refused: the caller leaves it where it is."""
    try:
        reader = session_file.open_reader(path, session_id)
    except (SessionFileMissing, SessionFileDamaged):
        return None
    except SessionFileRefused as exc:
        if exc.reason == "empty":
            return None
        raise
    except sqlite3.Error as exc:
        raise SessionFileRefused("in_use", f"{path} cannot be read now ({exc}); it stays where it is") from exc
    def read(what: Callable[[], T]) -> Optional[T]:
        try:
            return what()
        except sqlite3.Error as exc:
            if session_file.damage(exc) is not None:
                return None
            raise SessionFileRefused("in_use", f"{path} cannot be read now ({exc}); it stays where it is") from exc

    with closing(reader):
        if (identity := read(lambda: (session_file.block_of(reader), session_file.heat_of(reader)))) is None:
            return None
        # Before the messages are read: a leftover is the common case, and its text is not gone through.
        if (conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_id_blocks'").fetchone()
                and session_blocks.knows(conn, session_id, *identity)):
            return None
        names = _fold_columns(conn, reader)
        if not (ids := read(lambda: _messages(reader, session_id, names))):
            return None
    return (*identity, ids, _messages(conn, session_id, names))


def _page_kept(conn: sqlite3.Connection, path: Path, session_id: str, kept: _Kept) -> None:
    """Say ONCE for each heat, at ERROR, that a file is kept and what to run: the record is a ``state_meta`` row
    written in the caller's write transaction, so every later pass finds it."""
    generation, heat, ids, home = kept
    said = conn.execute("SELECT value FROM state_meta WHERE key = ?", (_KEPT_KEY + session_id,)).fetchone()
    try:
        if said is not None and (was := json.loads(said[0])).get("generation") == generation and was.get("heat") == heat:
            return
    except (ValueError, AttributeError):
        pass  # not this module's record: say it again
    conn.execute("INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)", (_KEPT_KEY + session_id, json.dumps(
        {"generation": generation, "heat": heat, "path": str(path), "at": time.time()})))
    if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
        todo = ("state.db does not hold that session at all, so the file is its only copy: it is a SQLite database "
                "and is not moved or deleted")
    else:
        todo = (f"`hermes sessions heat {session_id}` registers the file again and `hermes sessions fold "
                f"{session_id}` then brings its rows home; `hermes sessions release {session_id} --discard-file` "
                "prints what each side holds")
    logger.error("%s holds %d message(s) of session %s that state.db does not have, and state.db has no record of "
                 "the heat that made it (was state.db put back from before it, or from another backup?). The file "
                 "is kept where it is: no sweep moves or deletes it. %s", path, len(_only_in_file(ids, home)),
                 session_id, todo)


def _adopt(conn: sqlite3.Connection, session_id: str, path: Path, found: os.stat_result, kept: _Kept) -> int:
    """Name a kept file (``_kept``) as the session's again, in the caller's write transaction; how many message rows
    it holds. Only when the home file holds no message of the session the file lacks (a fold deletes those), none
    the file holds otherwise in any column a fold writes (a fold writes the file's row over it) and nothing else
    was given the ids of the file's block. A fold then brings every row of the file home."""
    generation, heat, ids, home = kept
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
    if (taken or conn.execute("SELECT 1 FROM session_id_blocks WHERE first_id = ?", (generation,)).fetchone()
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


def heat(admin: AdminFile, session_id: str, *, source: Optional[str] = None,
         on_step: Step = lambda step: None) -> SessionFileMove:
    """Make the file of a session the home file holds. With ``source`` a session the home file does not hold yet is
    made there first. ``on_step`` is called after each numbered step: ``heat:1`` the file is made, ``heat:2`` it holds
    the session, ``heat:3`` the registry names it. A file that is already at the session's path and holds messages
    the home file has no record of (``_kept``) is not replaced: it is named as the session's file again
    (``adopted``, no step), or the heat is refused (``differs``) when the home file holds messages it lacks."""
    started = time.monotonic()
    session_file.refuse_unsupported_system()
    path = session_file.path_for(admin.db_path.parent, session_id)
    adopted: list[int] = []
    number = secrets.randbits(63)  # this heat's own: in the block's record and in the file it makes

    def claim(conn: sqlite3.Connection) -> int:
        if (state := _state(conn, session_id)) is not None:
            raise SessionFileRefused("state", f"session {session_id!r} is already {state!r}")
        if not session_file.made(path.parent):
            raise SessionFileRefused("unprepared", f"{path.parent} is not there: run `hermes sessions prepare`")
        found = session_file.look(path)
        # A session id is its own file name, and a volume that folds case gives two ids one name: the file at the
        # path may be another session's, registered and live.
        other = conn.execute(
            "SELECT s.id FROM sessions s LEFT JOIN session_file_positions p ON p.session_id = s.id WHERE s.id <> ? "
            "AND s.file_state IS NOT NULL AND (lower(s.id) = lower(?) OR (p.device = ? AND p.inode = ?))",
            (session_id, session_id, *((found.st_dev, found.st_ino) if found else (None, None)))).fetchone()
        if other is not None and session_file.path_for(admin.db_path.parent, other[0]).parent == path.parent:
            raise SessionFileRefused("name", f"{path} is the file of session {other[0]!r}: fold that session first")
        if found is not None and (kept := _kept(conn, path, session_id)) is not None:
            adopted[:] = [_adopt(conn, session_id, path, found, kept)]
            return 0
        if found is not None:  # what a heat that died, or a fold, left: no registry row names it
            session_file.to_trash(path)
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
        # Before a session row is made for it; with the guards, or the home file would take the session's rows.
        holder._read_retrying_ioerr(lambda conn: session_blocks.require_home(conn, guards=True))
        if source is not None:
            _insert_session_row(holder, session_id, source)
        first_id = holder._execute_write(claim)
        if adopted:
            return SessionFileMove(session_id, "adopted", adopted[0], time.monotonic() - started)
        file = session_file.create(path, session_id, first_id, number)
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


def _put_aside(holder, session_id: str, path: Path, position: tuple, *, suffix: str = "") -> Optional[Path]:
    """Trash one file (a refused heat's, a damaged or a released one) and say where it went: only that file (another
    heat may have put its own at the path), and only while no registry row names the session's file, both read under
    the home file's write lock. None when it was not moved."""
    def unnamed(conn: sqlite3.Connection) -> Optional[Path]:
        found = session_file.look(path)
        if found is not None and (found.st_dev, found.st_ino) == position[:2] and _state(conn, session_id) is None:
            return session_file.to_trash(path, suffix=suffix)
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


def fold(admin: AdminFile, session_id: str, *, offline: bool = False,
         on_step: Step = lambda step: None) -> SessionFileMove:
    """Check a session's file back in. ``busy`` (nothing changed) when another connection is writing the file. The
    fold holds the FILE's write lock from its first read to the registry's last word, ``offline`` too, so no writer
    commits a row the fold did not read. ``offline`` is for a home whose processes are stopped: the file is not
    marked. ``on_step``: ``fold:1`` the file is marked, ``fold:2`` the home file holds what the file holds, ``fold:3``
    the registry says so, ``fold:4`` the file is checkpointed and closed. ``sweep`` renames the file into ``.trash/``
    ``TRASH_GRACE_S`` later."""
    started = time.monotonic()
    path = session_file.path_for(admin.db_path.parent, session_id)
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
            _give_up(admin, session_id, path, damaged)
            raise SessionFileDamaged(session_id, path, health)
        rows, hold_s = _check_in(admin, session_id, path, file, offline, on_step)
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
        moving = _Fold(holder, file, session_id, path)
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
        kept = _put_aside(holder, session_id, path, identity, suffix=".damaged") if holder._execute_write(release) else None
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
                                           "brought into it; nothing was changed: run the release again")


def release(admin: AdminFile, session_id: str, *, dry_run: bool = False,
            discard_file: bool = False) -> SessionFileRelease:
    """Give a session back to the home file, in ONE home transaction, with what the home file holds. Without
    ``discard_file`` only a session whose file is gone, or holds 0 bytes: what the file was given after the version
    the home file was brought up to is lost with the file. With ``discard_file`` also one whose file is there (the
    way out of a fold that refuses): the file is kept in ``.trash/`` as ``.released`` and is never swept. It is put
    there BEFORE the registry gives the session back, inside that transaction: a release that stops in between
    (no ``.trash/``, a kill) leaves the file kept and the session registered, never a file the sweep may delete,
    and the release is run again. The file's WAL is brought into it first (``_checkpointed``), and a file whose WAL
    is not empty is not moved: the two are renamed one after the other, and a kill between them would leave the
    kept file without what was only in its WAL. With ``discard_file`` also a session the home file holds whose
    path has a file no registry row names (one the sweep keeps, ``_kept``): that file is kept the same way and the
    registry is not changed. With ``dry_run`` nothing changes: the answer is what the release would leave, after
    the same refusals."""
    path = session_file.path_for(admin.db_path.parent, session_id)
    aside: list[tuple[int, int]] = []

    def give_back(conn: sqlite3.Connection) -> SessionFileRelease:
        state, found = _state(conn, session_id), session_file.look(path)
        if state != "file" and not (state is None and discard_file and found is not None):
            raise SessionFileRefused("state", f"session {session_id!r} is {state!r}, not in a file of its own")
        copied = conn.execute("SELECT version, device FROM session_file_positions WHERE session_id = ?",
                              (session_id,)).fetchone()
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

    with admin._writer("release_session_file") as holder:
        in_file, names = _file_ids(holder, path, session_id)
        if dry_run:
            return holder._read_retrying_ioerr(give_back)
        if discard_file:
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
    """Move the file of each session that was deleted into ``.trash/``, where the sweep deletes it ``TRASH_KEEP_S``
    later; how many. The file a fold left in its shard and the file a deleted session was in when it was deleted
    both hold the whole transcript. Only a file no registry row names, read under the home file's write lock: an id
    that was made again and heated keeps its file. A file that holds messages, of a heat the home file has no record
    of (``_kept``: the session was deleted, or pruned as empty, by a ``state.db`` put back from before its heat) is not
    moved: it is paged as the sweep pages it. A home that was never prepared has none and is not opened."""
    home = admin.db_path.parent
    if not session_file.made(home / "sessions" / ".trash"):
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
        if (kept := _kept(conn, path, session_id)) is not None:
            _page_kept(conn, path, session_id, kept)
            return 0
        session_file.to_trash(path)
        return 1

    moved = 0
    with admin._writer("remove_session_files") as holder:
        for session_id, path in found:
            try:
                moved += holder._execute_write(lambda conn, session_id=session_id, path=path: unnamed(conn, session_id, path))
            except SessionFileRefused as exc:  # open in this process: the sweep takes it once it is closed
                logger.warning("the file of deleted session %s stays in its shard for the sweep: %s", session_id, exc)
    return moved


def sweep(admin: AdminFile, *, now: Optional[float] = None) -> dict[str, int]:
    """Move into ``.trash/`` each file no registry row names: one a fold marked after ``TRASH_GRACE_S``, any other
    after ``TRASH_KEEP_S``; and delete what has been in ``.trash/`` for ``TRASH_KEEP_S`` (a damaged file and one a
    release or a restore put aside are kept). A file that holds messages and was made by a heat the home file has no
    record of (``_kept``) is never moved: it stays in its shard and one ERROR line says what to run."""
    now = time.time() if now is None else now
    home = admin.db_path.parent
    sessions = home / "sessions"
    done = {"trashed": 0, "deleted": 0}
    if not session_file.made(sessions / ".trash"):
        return done

    def age(path: Path) -> float:
        """Seconds since ``path`` was written; below every grace for a file that is gone."""
        found = session_file.look(path)
        return -1.0 if found is None else now - found.st_mtime

    def unnamed(conn: sqlite3.Connection, path: Path) -> bool:
        # An unprepared store names no file.
        if ("file_state" in _columns(conn, "sessions") and _named(conn, home, path.stem)) or age(path) < 0:
            return False
        if (kept := _kept(conn, path, path.stem)) is not None:
            _page_kept(conn, path, path.stem, kept)
            return False
        grace = session_file.TRASH_GRACE_S if session_file.retired(path, path.stem) else session_file.TRASH_KEEP_S
        if age(path) <= grace:
            return False
        session_file.to_trash(path)
        return True

    def a_session_file(path: Path) -> bool:
        """Whether ``path`` is where a session's file is kept: any other ``.db`` in a shard is not the sweep's."""
        try:
            return session_file.path_for(home, path.stem) == path
        except SessionFileRefused:
            return False

    def old(path: Path) -> bool:
        """Whether a file in ``.trash/`` is the sweep's to delete now."""
        return (not any(kept in path.name for kept in (".damaged", ".released", REPLACED))
                and not path.name.endswith(("-wal", "-shm")) and age(path) > session_file.TRASH_KEEP_S)

    named = set(sessions_in_files(admin))
    with admin._writer("sweep_session_files") as holder:
        for path in sorted(sessions.glob("[0-9a-f][0-9a-f]/*.db")):
            try:
                if a_session_file(path) and path.stem not in named and age(path) > session_file.TRASH_GRACE_S:
                    # Under the home file's write lock: no heat registers the file while it is looked at and moved.
                    done["trashed"] += holder._execute_write(lambda conn, path=path: unnamed(conn, path))
            except SessionFileRefused as exc:  # one file that cannot be looked at or is open here: the rest still go
                logger.warning("the sweep left %s where it is: %s", path, exc)
    for path in (sessions / ".trash").iterdir():
        try:
            if old(path):
                for side in ("", "-wal", "-shm"):
                    path.with_name(path.name + side).unlink(missing_ok=True)
                done["deleted"] += 1
        except SessionFileRefused as exc:
            logger.warning("the sweep left %s where it is: %s", path, exc)
    return done
