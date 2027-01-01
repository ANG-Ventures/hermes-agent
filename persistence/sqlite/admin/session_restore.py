"""Bring a carried session file home whose session ``state.db`` does not hold: the row, the messages, all of it.

An import or a restore keeps a session's file its ``state.db`` does not name in ``sessions/.trash``. ``heat`` can name such
a file again only while ``state.db`` has the session's row. When it has none, the file is the session's only copy, and
nothing but ``restore`` brings it back. The file itself holds the row (a heat copies it in).
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from itertools import chain
from pathlib import Path
from typing import Optional

from persistence.core.admin import SESSION_ID_BLOCK, SessionFileRestored
from persistence.core.errors import NotFound, SessionFileRefused

from .._last_active import _recompute_effective_last_active_for_session
from .._schema_ddl import DELETED_ROWS_PREFIX
from . import session_file, session_move
from ._base import AdminFile
from .moved_session import _put_moved_row, _session_row_payload


def _refuse_links(home: Path) -> None:
    """Refuse a home whose ``sessions/``, a shard, ``.trash`` or a file in one is a symbolic link, wherever it leads:
    the file behind it may be another profile's, and a restore would write to it and move it away."""
    sessions, shard = home / "sessions", "[0-9a-f][0-9a-f]"
    for path in chain((sessions, sessions / ".trash"), sessions.glob(shard), sessions.glob(f"{shard}/*.db"), sessions.glob(".trash/*")):
        if session_file._itself(path, stat.S_ISLNK):
            raise SessionFileRefused("linked", f"{path} is a symbolic link: session files must live inside the home; "
                                               "nothing was changed. Put the folder or file itself there")


def _candidates(home: Path) -> list[tuple[Path, str]]:
    """``(path, session id)`` of each file set aside in ``sessions/.trash``, and of each at a session's place."""
    _refuse_links(home)
    trash, found = home / "sessions" / ".trash", []
    if session_file.made(trash):
        found += [(path, session_id) for path, session_id, _why in session_move._set_aside(trash) if session_id]
    for path in sorted((home / "sessions").glob("[0-9a-f][0-9a-f]/*.db")):
        try:
            if session_file.path_for(home, path.stem) == path:
                found.append((path, path.stem))
        except SessionFileRefused:
            continue
    return found


def rowless(admin: AdminFile) -> list[tuple[Path, str]]:
    """The carried files whose session ``state.db`` has no row of: ``(path, session id)``. A read."""
    found = _candidates(admin.db_path.parent)
    if not found:
        return []
    with admin._reader() as holder:
        here = holder._read_retrying_ioerr(lambda conn: {session_id for _path, session_id in found if conn.execute(
            "SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()})
    return [(path, session_id) for path, session_id in found if session_id not in here]


def _chosen(admin: AdminFile, which: str) -> tuple[Path, str]:
    home = admin.db_path.parent
    path = Path(os.path.abspath(which)) if os.sep in which else None
    of = [(at, session_id) for at, session_id in _candidates(home)
          if (session_id == which if path is None else at.resolve() == path.resolve())]
    if not of:
        raise NotFound("session file", which)
    if len(of) > 1:
        raise SessionFileRefused("several", f"{len(of)} files of session {which!r} are kept; name one by its path: "
                                            + ", ".join(str(at) for at, _session in of))
    return of[0]


def _ids_free(conn: sqlite3.Connection, file: sqlite3.Connection, session_id: str) -> bool:
    """Whether every message can keep the id it has in the file: no other session has it, or was given its block."""
    ids = [row[0] for row in file.execute("SELECT id FROM messages WHERE session_id = ?", (session_id,))]
    for at in range(0, len(ids), 500):
        some = ids[at:at + 500]
        if conn.execute(f"SELECT 1 FROM messages WHERE id IN ({', '.join('?' * len(some))}) LIMIT 1", some).fetchone():
            return False
    if not session_move._columns(conn, "session_file_positions"):
        return True
    blocks = [row[0] for row in conn.execute("SELECT generation FROM session_file_positions WHERE generation IS NOT NULL")]
    return not any(block <= row_id < block + SESSION_ID_BLOCK for block in blocks for row_id in ids)


def _moved_whole(home: Path, path: Path, session_id: str) -> None:
    """Refuse a file of ``.trash`` whose WAL is still in the shard it was moved from (a kill between the renames of
    ``session_file.to_trash``): the turns only the WAL holds would be left out, and a second run refused. A shard that
    is not there holds no WAL (a snapshot restored into a new home makes ``.trash`` alone)."""
    named = session_file._ASIDE_NAME.fullmatch(path.name)
    was = session_file.path_for(home, session_id).with_name(named["name"] if named else f"{session_id}.db")
    if session_file.made(was.parent) and session_file.look(was) is None and (side := session_move._beside(was)):
        raise SessionFileRefused("in_use", f"{was}{side} is there without its file and may hold turns that {path} does not; nothing "
                                           "was changed. It belongs to one file, the one last moved from there: it must never be "
                                           "put beside another copy of the session")


def _slots(rows: list[sqlite3.Row], ids: dict[int, int]) -> list[tuple]:
    """``(display_identity, display_order, id)`` for each of the file's messages ``rows`` under its new id (``ids``), in
    the order they were shown in. A slot is the id of a message of the session, so it becomes that message's new id. When
    one is not (that message is gone), the slots are numbered anew, in their order, with the new ids from the lowest."""
    slots = sorted({row["display_order"] for row in rows if row["display_order"] is not None})
    to = ids if ids.keys() >= set(slots) else dict(zip(slots, sorted(ids.values())))  # no more slots than messages
    return [(row["display_identity"], to.get(row["display_order"]), ids[row["id"]]) for row in rows]


def restore(admin: AdminFile, which: str) -> SessionFileRestored:
    """Restore the session of the carried file ``which`` (a session id, or a path) in ONE write transaction, which is
    undone unless ``state.db`` then holds all the file holds. Messages keep their ids, or all get new ones when another
    session has one of them. The file is only read; one at the session's place is then set aside, as nothing names it.
    ``SessionFileRefused``: ``several`` files of the session, ``present`` (``state.db`` has its row: ``heat`` or ``fold``
    is the way), ``deleting``, ``damaged``, ``linked``, ``in_use`` (a WAL beside it that holds turns), ``differs``."""
    path, session_id = _chosen(admin, which)
    at_place = path.parent.name != ".trash"
    if at_place:
        session_move._checkpointed(path, session_id)
    if side := session_move._beside(path):
        raise SessionFileRefused("in_use", f"{path.name}{side} is beside it and may hold turns the file does not")
    if not at_place:
        _moved_whole(home=admin.db_path.parent, path=path, session_id=session_id)
    made = [side for side in ("-wal", "-shm") if not os.path.lexists(f"{path}{side}")]
    try:
        with closing(session_file.open_reader(path, session_id)) as file:
            file.execute("BEGIN")
            if why := session_move._not_whole(file, path):
                raise SessionFileRefused("damaged", f"{path} does not read whole ({why})")
            with admin._writer("restore_session_file") as holder:
                restored = holder._execute_write(lambda conn: _put(conn, file, path, session_id))
    finally:
        if not at_place and not session_move._beside(path):
            for side in made:
                Path(f"{path}{side}").unlink(missing_ok=True)
    if at_place:
        with admin._writer("restore_session_file") as holder:
            holder._execute_write(lambda conn: session_file.to_trash(path, suffix=session_move.RESTORED))
    return restored


def _put(conn: sqlite3.Connection, file: sqlite3.Connection, path: Path, session_id: str) -> SessionFileRestored:
    if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone():
        raise SessionFileRefused("present", f"state.db holds session {session_id!r}; nothing was changed. `hermes "
                                            f"sessions heat {session_id}` names the file again when it can be")
    if conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (DELETED_ROWS_PREFIX + session_id,)).fetchone():
        raise SessionFileRefused("deleting", f"session {session_id!r} was deleted and its messages are still being "
                                             "removed; nothing was changed: run it again later")
    payload = _session_row_payload(file, session_id)
    if payload is None:
        raise SessionFileRefused("damaged", f"{path} holds no row of session {session_id!r}")
    payload["usage"] = [dict(row) for row in file.execute(session_move._USAGE, (session_id,))]
    _put_moved_row(conn, payload, payload["session"].get("profile_name"), present=False)
    kept_ids = _ids_free(conn, file, session_id)
    names = session_move._fold_columns(conn, file)
    ids: dict[int, int] = {}
    for row in file.execute(f"SELECT {', '.join(names)} FROM messages WHERE session_id = ? ORDER BY id", (session_id,)):
        there = names if kept_ids else [name for name in names if name not in ("id", "display_order")]
        ids[row["id"]] = conn.execute(
            f"INSERT INTO messages ({', '.join(there)}) VALUES ({', '.join('?' * len(there))}) RETURNING id",
            [row[name] for name in there]).fetchone()[0]
    # The insert triggers settle a display slot of their own; the file's is what a fold would bring.
    shown = file.execute("SELECT id, display_identity, display_order FROM messages WHERE session_id = ?", (session_id,)).fetchall()
    conn.executemany("UPDATE messages SET display_identity = ?, display_order = ? WHERE id = ?",
                     [(row["display_identity"], row["display_order"], row["id"]) for row in shown] if kept_ids else _slots(shown, ids))
    attempts = file.execute(session_move._ATTEMPTS, (session_id,)).fetchall()
    conn.executemany("INSERT INTO tool_attempts (request_row, call_uid, attempt_uid) VALUES (?, ?, ?)",
                     [(ids[row["request_row"]], row["call_uid"], row["attempt_uid"]) for row in attempts])
    _recompute_effective_last_active_for_session(conn, session_id)
    _compare(conn, file, path, session_id, names, kept_ids)
    title, first, last = conn.execute(
        "SELECT s.title, MIN(m.timestamp), MAX(m.timestamp) FROM sessions s LEFT JOIN messages m ON m.session_id = s.id "
        "WHERE s.id = ?", (session_id,)).fetchone()
    return SessionFileRestored(session_id, path, title, len(ids), len(attempts), len(payload["usage"]), first, last, kept_ids)


def _compare(conn: sqlite3.Connection, file: sqlite3.Connection, path: Path, session_id: str, names: list[str],
             kept_ids: bool) -> None:
    """Raise, which undoes it all, unless the messages here are those of the file, in order, and are shown in its order."""
    same = [name for name in names if kept_ids or name not in ("id", "display_order")]
    if not kept_ids:
        same.append("CASE WHEN display_order IS NOT NULL THEN DENSE_RANK() OVER (ORDER BY display_order) END")
    found: list[Optional[tuple]] = [session_move._digest(side, session_id, same) for side in (conn, file)]
    if found[0] != found[1]:
        raise SessionFileRefused("differs", f"what was written to state.db is not what {path} holds; nothing was changed")
