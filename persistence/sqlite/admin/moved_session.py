"""A session moved into another store in many short writes, for a source that is deleted afterwards.

:func:`land` appends the source's messages in order. A position between two calls is worth something only while the
session here still begins with the rows it stands for, so it is checked twice: by a hash of those ordered rows, read in
one snapshot, and in the transaction of every append by what any change to them moves (:func:`_stamp`), which costs a
count and not a second reading of the transcript under the write lock.

:func:`missing` is the last word before the source goes: everything it holds against this store, field for field and in
order, in one read snapshot of each side. What the caller does when nothing is missing (*then*: it marks the source for
deletion) runs under this store's write lock, after a check there that no compared session changed since the snapshot
(:func:`_stamp` again, and the row and usage): a writer that removes a session during the look cannot leave the source
deleted and nothing here.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, Literal, Mapping, Optional

from persistence import CorruptStoreError
from persistence.conversation.sessions import MAX_TITLE_LENGTH
from persistence.core.admin import MoveProgress, MoveSourceUnreadable
from persistence.core.errors import SessionFileRefused, TransientStoreError
from persistence.sqlite._state.dbfile import _connect_tracked_db, has_invalid_sqlite_header_preopen

from .._holder import StoreHolder
from ._base import AdminFile

# Columns a moved message must NOT carry over verbatim: ``id`` is reassigned by the target's
# AUTOINCREMENT and ``display_order`` points at a message id of the SOURCE store; left NULL, the
# ``messages_display_order_insert`` trigger recomputes it from ``display_identity`` (a content hash,
# store-independent) or the new id.
_MESSAGE_MOVE_SKIP = frozenset({"id", "display_order"})


def _table_columns(conn, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")]


def _insert_row(conn, table: str, values: dict[str, Any], *, skip: frozenset) -> None:
    columns = [c for c in _table_columns(conn, table) if c in values and c not in skip]
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [values[c] for c in columns])


def _session_row_payload(conn, session_id: str, *, with_rows: bool = False) -> dict[str, Any] | None:
    """The row (every column but ``file_state``, which is this store's own word about a file that stays here) with
    the texts its content hashes name, which mean nothing in another store. ``with_rows``: the caller moves the
    session's messages and usage too. For a session in a file of its own those are stale here, so it is refused."""
    session = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if session is None:
        return None
    session = dict(session)
    if session.pop("file_state", None) is not None and with_rows:
        raise SessionFileRefused("state", f"session {session_id!r} has its rows in a file of its own, which a move "
                                          f"does not read: run `hermes sessions fold {session_id}` first")

    def _stored(prompt_hash):
        row = conn.execute("SELECT prompt FROM system_prompts WHERE hash = ?", (prompt_hash,)).fetchone()
        return row[0] if row else None
    prompt = _stored(session["system_prompt_hash"]) if session["system_prompt_hash"] else None
    # The tools[] pin is content-addressed the same way; a legacy inline list resolves to None.
    tool_pin = _stored(session["tool_names"]) if session["tool_names"] else None
    return {"session": session, "system_prompt": prompt, "tool_pin": tool_pin}


def _is_pin_hash(tool_names: Optional[str]) -> bool:
    """A reference to a stored pin, not a legacy inline JSON list, which can be 64 characters long too."""
    return re.fullmatch("[0-9a-f]{64}", tool_names or "") is not None


def _put_moved_row(conn, payload: Mapping[str, Any], profile_name: str, *, present: bool) -> None:
    """Insert a moved session's row and usage as *profile_name*'s, or with *present* give the resident row theirs."""
    session = {**payload["session"], "profile_name": profile_name}
    session_id, parent_id, title = session["id"], session.get("parent_session_id"), session.get("title")
    if parent_id and conn.execute("SELECT 1 FROM sessions WHERE id = ?", (parent_id,)).fetchone() is None:
        session["parent_session_id"] = None
    if present and not parent_id:
        # The store it comes back from may not have held the parent, and dropped the link for that reason.
        session.pop("parent_session_id", None)
    if title is not None and conn.execute(
            "SELECT 1 FROM sessions WHERE title = ? AND id != ?", (title, session_id)).fetchone():
        suffix = f" ({session_id[-12:]})"
        session["title"] = title[:MAX_TITLE_LENGTH - len(suffix)] + suffix
    session["system_prompt_hash"] = StoreHolder._store_system_prompt(conn, payload.get("system_prompt"))
    if payload.get("tool_pin") is not None or _is_pin_hash(session.get("tool_names")):
        # A pin hash means nothing in this store: re-store the pin, or drop an unresolvable ref.
        session["tool_names"] = StoreHolder._store_system_prompt(conn, payload.get("tool_pin"))
    if present:
        conn.execute("DELETE FROM session_model_usage WHERE session_id = ?", (session_id,))
        columns = [c for c in _table_columns(conn, "sessions") if c in session and c != "id"]
        conn.execute(f"UPDATE sessions SET {', '.join(f'{c} = ?' for c in columns)} WHERE id = ?",
                     [*(session[c] for c in columns), session_id])
    else:
        _insert_row(conn, "sessions", session, skip=frozenset())
    for usage in payload.get("usage") or []:
        _insert_row(conn, "session_model_usage", {**usage, "session_id": session_id}, skip=frozenset())


# Not compared: what each store numbers or derives itself from the columns that are compared.
_DERIVED = _MESSAGE_MOVE_SKIP | {"session_id", "display_identity"}
# Of the session's row: what names it in its store, what the store derives, and what a person or the session list sets
# on it in the store that shows it. The title differs too when another session here had it (``_put_moved_row``).
_ROW_OWN = frozenset({
    "id", "profile_name", "parent_session_id", "effective_last_active", "expiry_finalized", "title", "title_source",
    "archived", "auto_archived", "pinned", "hidden", "last_read_at", "project_id"})
# Columns that only grow while a session lives: a higher value here includes the source's.
_GROWS = ("_tokens", "_count", "_usd", "_unknown", "_at", "_revision", "_generation", "_streak")
_USAGE_KEY = ("model", "billing_provider", "billing_base_url", "billing_mode", "task")
_READ_AHEAD = 500


@contextmanager
def _snapshot(admin: AdminFile) -> Iterator[sqlite3.Connection]:
    """One read transaction on a read-only connection of its own."""
    with AdminFile(admin.db_path)._reader() as holder, holder._read_ctx() as conn:
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")


@contextmanager
def _source_read() -> Iterator[None]:
    """A failure of the source is never mistaken for one of the store the session goes to, which would be waited out."""
    try:
        yield
    except Exception as exc:
        raise MoveSourceUnreadable(f"{type(exc).__name__}: {exc}") from exc


@contextmanager
def _source_snapshot(admin: AdminFile) -> Iterator[sqlite3.Connection]:
    snapshot = _snapshot(admin)
    with _source_read():
        conn = snapshot.__enter__()
    try:
        yield conn
    finally:
        snapshot.__exit__(None, None, None)


def wait_for_writers(path: Path, patience_s: float) -> None:
    """Take the file's write lock once: a write that had begun is committed or gone when this returns."""
    if has_invalid_sqlite_header_preopen(path):  # SQLite would drop the WAL of an empty file, maybe the only copy
        raise CorruptStoreError(f"{path} is empty or not a database")
    conn = _connect_tracked_db(f"{path.absolute().as_uri()}?mode=rw", tracking_path=path, uri=True, timeout=patience_s,
                               isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    finally:
        conn.close()


def _rows(conn, session_id: str, columns: list[str], after_id: int = 0) -> sqlite3.Cursor:
    """The session's messages in order as plain tuples of *columns*."""
    cursor = conn.cursor()
    cursor.row_factory = None
    return cursor.execute(f"SELECT {', '.join(columns)} FROM messages WHERE session_id = ? AND id > ? ORDER BY id",
                          (session_id, after_id))


def _hash_row(digest: Any, row: tuple) -> None:
    digest.update(repr(row).encode("utf-8", "surrogatepass"))


def _stamp(conn, session_id: str) -> tuple:
    """What changes whenever the session's messages here do, without reading them: every rewrite of a text moves
    ``transcript_revision``, every other one a count. Empty: no such session.

    The named limit: a write that changes only ``finish_reason``, ``platform_message_id``, ``effect_disposition`` or
    ``observed`` of a message moves neither, and nor does one that undoes one message while it redoes another (the
    counts stay). :func:`missing` compares all of these in its snapshot, so only such a write between that snapshot
    and the check under the write lock goes unseen: this store keeps its newer value and the source's older one is
    deleted with the source. No message is lost."""
    row = conn.execute("SELECT transcript_revision FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        return ()
    counts = conn.execute("SELECT COUNT(*), MAX(id), SUM(active) FROM messages WHERE session_id = ?", (session_id,)).fetchone()
    shown = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ? AND (active = 1 OR compacted = 1)", (session_id,))
    return row[0], *counts, shown.fetchone()[0]


def _source_session(conn, session_id: str) -> dict[str, Any]:
    payload = _session_row_payload(conn, session_id, with_rows=True)
    if payload is None:
        raise ValueError(f"no session {session_id}")
    return {**payload, "usage": [dict(r) for r in conn.execute(
        "SELECT * FROM session_model_usage WHERE session_id = ?", (session_id,))]}


def _row_plan(conn, payload: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """What the session's row here lacks of the source's, as column values to set, and why it cannot get it: another
    value is here, and nothing says which one is right."""
    session, resident = payload["session"], _session_row_payload(conn, payload["session"]["id"])
    assert resident is not None
    here, lacks = resident["session"], {}
    parent = session["parent_session_id"]
    if parent is not None and here["parent_session_id"] not in (None, parent):
        return {}, "its parent link differs"
    if here["parent_session_id"] != parent and conn.execute("SELECT 1 FROM sessions WHERE id = ?", (parent,)).fetchone():
        lacks["parent_session_id"] = parent  # it was not here when the row came
    for column, value in session.items():
        there = here.get(column)
        if column == "system_prompt_hash":
            value, there = payload["system_prompt"], resident["system_prompt"]
        elif column == "tool_names" and _is_pin_hash(value):
            value, there = payload["tool_pin"], resident["tool_pin"]
        if column in _ROW_OWN or value is None or value == there:
            continue
        if column not in here:
            return {}, f"the session store has no column {column}"
        if there is not None:
            if not column.endswith(_GROWS) or column == "started_at" or column.startswith("last_turn_"):
                return {}, f"its {column} differs"
            if there > value:
                continue
        lacks[column] = value
    return lacks, ""


def _usage_plan(conn, session_id: str, usage: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """The usage rows to write here so that every bucket counts at least what the source's does, and why one cannot: each
    side counted something the other did not."""
    here = {tuple(row[c] for c in _USAGE_KEY): row for row in map(dict, conn.execute(
        "SELECT * FROM session_model_usage WHERE session_id = ?", (session_id,)))}
    writes = []
    for row in usage:
        resident = here.get(tuple(row[c] for c in _USAGE_KEY))
        if resident is None:
            writes.append(row)
            continue
        counters = [c for c, v in row.items() if isinstance(v, (int, float)) and c not in ("first_seen", "last_seen")]
        behind = any((resident.get(c) or 0) < row[c] for c in counters)
        ahead = any((resident.get(c) or 0) > row[c] for c in counters)
        texts = any(row[c] not in (None, resident.get(c)) for c in ("cost_status", "cost_source"))
        if behind and ahead or texts and not (behind or ahead):
            return [], f"its usage of {row['model']} differs"
        # The range in which the bucket was used is both sides', whichever counted more.
        seen = {c: pick(v) for c, pick in (("first_seen", min), ("last_seen", max))
                if (v := [x for x in (row.get(c), resident.get(c)) if x is not None])}
        if behind:
            writes.append({**row, **seen})
        elif any(resident.get(c) != v for c, v in seen.items()):
            writes.append({**resident, **seen})
    return writes, ""


def _plan(conn, payload: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    lacks, why = _row_plan(conn, payload)
    usage, usage_why = _usage_plan(conn, payload["session"]["id"], payload["usage"])
    return lacks, usage, why or usage_why


def _raise_row(conn, payload: Mapping[str, Any]) -> None:
    """Give the resident row and usage what they lack; nothing here is lowered or replaced by another value."""
    session_id = payload["session"]["id"]
    lacks, usage, why = _plan(conn, payload)
    if why:
        raise ValueError(why)
    texts = {"system_prompt_hash": payload["system_prompt"], "tool_names": payload["tool_pin"]}
    for column, value in lacks.items():
        if texts.get(column) is not None:
            value = StoreHolder._store_system_prompt(conn, texts[column])
        conn.execute(f"UPDATE sessions SET {column} = ? WHERE id = ?", (value, session_id))
    for row in usage:
        conn.execute(f"DELETE FROM session_model_usage WHERE session_id = ? AND {' AND '.join(f'{c} = ?' for c in _USAGE_KEY)}",
                     (session_id, *(row[c] for c in _USAGE_KEY)))
        _insert_row(conn, "session_model_usage", row, skip=frozenset())


def _verify(home, unit, payload: Mapping[str, Any], columns: list[str], progress: MoveProgress) -> str:
    """Bring *progress* to where the session here stands, in one snapshot of it; why it cannot be gone on with, or ""."""
    session_id = payload["session"]["id"]
    if absent := set(columns) - set(_table_columns(home, "messages")):
        return f"the session store has no message column {', '.join(sorted(absent))}"
    progress.seen = _stamp(home, session_id)
    if not progress.seen:
        progress.restart()
        return ""
    lacks, usage, why = _plan(home, payload)
    if why:
        return why
    progress.row_in = not lacks and not usage
    if progress.landed:
        digest = hashlib.blake2b()
        rows, count = _rows(home, session_id, columns), 0
        for count, row in enumerate(rows, 1):
            _hash_row(digest, row)
            if count == progress.landed:
                break
        if count < progress.landed or digest.digest() != progress.digest.digest():
            progress.restart()  # say which message it is
            progress.row_in = not lacks and not usage
    if not progress.landed:
        rows = _rows(home, session_id, columns)
    with _source_read():
        theirs = _rows(unit, session_id, ["id", *columns], progress.after_id)
    for row in rows:
        with _source_read():
            wanted = theirs.fetchone()
        if wanted is None:
            break  # continued here after it had landed
        if row != wanted[1:]:
            return f"its message {progress.landed + 1} differs"
        progress.advance(wanted[0], lambda digest, r=row: _hash_row(digest, r))
    return ""


def land(  # health: allow CC -- one loop: read ahead, check, write, let others write
    target: Any, source: Any, session_id: str, progress: MoveProgress, *, profile_name: str, hold_s: float,
    deadline: Optional[float],
) -> Literal["present", "imported", "partial", "differs"]:
    """See ``ProfileRepairAdmin.land_moved_session``."""
    wrote, moved_on, looked, rows, ahead = False, False, False, None, []
    with target._writer("land_moved_session") as holder, _source_snapshot(source) as unit:
        with _source_read():
            payload = _source_session(unit, session_id)
            stored = [c for c in _table_columns(unit, "messages") if c not in _MESSAGE_MOVE_SKIP]
        compared = [c for c in stored if c not in _DERIVED]
        insert = f"INSERT INTO messages ({', '.join(stored)}) VALUES ({', '.join('?' for _ in stored)})"
        picks = [stored.index(c) for c in compared]

        def _put(conn) -> Optional[tuple[int, tuple]]:
            """How many of *ahead* went in and the stamp after them; None when another writer changed the session."""
            if _stamp(conn, session_id) != progress.seen:
                return None
            if not progress.seen:
                _put_moved_row(conn, payload, profile_name, present=False)
            elif not progress.row_in:
                _raise_row(conn, payload)
            count, started = 0, time.monotonic()

            def _for_a_while() -> Iterator[tuple]:
                nonlocal count
                for row in ahead:
                    yield row[1:]
                    count += 1
                    if time.monotonic() - started >= hold_s:
                        return
            conn.executemany(insert, _for_a_while())
            return count, _stamp(conn, session_id)

        while True:
            if progress.seen is None:
                with _snapshot(target) as home:
                    progress.why = _verify(home, unit, payload, compared, progress)
                if progress.why:
                    progress.seen = None
                    return "differs"
                rows, looked = None, True
            with _source_read():
                if rows is None:
                    rows, ahead = _rows(unit, session_id, ["id", *stored], progress.after_id), []
                if len(ahead) < _READ_AHEAD:
                    ahead += rows.fetchmany(_READ_AHEAD)
            if progress.row_in and not ahead:
                if wrote or looked:
                    return "imported" if wrote else "present"
                progress.seen = None  # all of it was here at an earlier call
                continue
            if (wrote or moved_on) and deadline is not None and time.monotonic() >= deadline:
                return "partial"
            timings: dict[str, float] = {}
            done = holder._execute_write(
                _put, None if deadline is None else max(deadline - time.monotonic(), 1.0), timings=timings)
            if done is None:
                progress.seen, moved_on = None, True
                continue
            count, progress.seen = done
            for row in ahead[:count]:
                values = tuple(row[i + 1] for i in picks)
                progress.advance(row[0], lambda digest, v=values: _hash_row(digest, v))
            del ahead[:count]
            wrote = progress.row_in = True
            time.sleep(min(timings["exec_s"] + timings["commit_s"], hold_s))  # others wait for the lock too


def missing(target: Any, source: Any, *, copies: Collection[str], only: Optional[Collection[str]],
            then: Optional[Callable[[], None]] = None, deadline: Optional[float] = None) -> dict[str, str]:
    """See ``ProfileRepairAdmin.moved_sessions_missing``."""
    out, seen = _compare(target, source, copies=copies, only=only)
    if out or then is None:
        return out

    def _fenced(conn) -> bool:
        """Under this store's write lock, where no writer can come between the check and what *then* does."""
        if not all(_stamp(conn, payload["session"]["id"]) == stamp and _plan(conn, payload) == ({}, [], "")
                   for stamp, payload in seen):
            return False
        then()
        return True
    with target._writer("moved_sessions_missing") as holder:
        if holder._execute_write(_fenced, None if deadline is None else max(deadline - time.monotonic(), 1.0)):
            return {}
    raise TransientStoreError("a compared session changed in this store during the comparison", reason="busy")


def _compare(target: Any, source: Any, *, copies: Collection[str], only: Optional[Collection[str]],
             ) -> tuple[dict[str, str], list[tuple[tuple, Mapping[str, Any]]]]:
    """What is missing here, and of each session compared with this store what it looked like here (:func:`_stamp`)
    and the source's row and usage."""
    out: dict[str, str] = {}
    seen: list[tuple[tuple, Mapping[str, Any]]] = []
    with _snapshot(target) as home, _source_snapshot(source) as unit:
        with _source_read():
            columns = [c for c in _table_columns(unit, "messages") if c not in _DERIVED]
            ids = [row[0] for row in unit.execute("SELECT id FROM sessions ORDER BY id")]
        absent = set(columns) - set(_table_columns(home, "messages"))
        for session_id in ids if only is None else [sid for sid in ids if sid in only]:
            with _source_read():
                payload, theirs = _source_session(unit, session_id), _rows(unit, session_id, columns)
                first = theirs.fetchone()
            if session_id in copies:
                if first or payload["usage"]:
                    out[session_id] = "the unit wrote to its copy of this session"
            elif absent:
                out[session_id] = f"the session store has no message column {', '.join(sorted(absent))}"
            elif not (stamp := _stamp(home, session_id)):
                out[session_id] = "it is not in the session store"
            elif why := _first_gap(home, payload, columns, first, theirs):
                out[session_id] = why
            else:
                seen.append((stamp, payload))
    return out, seen


def _first_gap(home, payload: Mapping[str, Any], columns: list[str], first: Optional[tuple], theirs: sqlite3.Cursor) -> str:
    lacks, usage, why = _plan(home, payload)
    if why or lacks or usage:
        return why or f"the session store lacks its {', '.join(lacks) or 'usage'}"
    rows, wanted, number = _rows(home, payload["session"]["id"], columns), first, 1
    while wanted is not None:
        if (row := rows.fetchone()) != wanted:
            return f"its message {number} " + ("is not in the session store" if row is None else "differs")
        with _source_read():
            wanted = theirs.fetchone()
        number += 1
    return ""
