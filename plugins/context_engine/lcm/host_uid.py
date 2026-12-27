"""Which of the host's rows are already stored, by the host's ``message_uid`` (fork-only; t_9b324ade).

Design: docs/ontology/a1-providers-messages-cron.md, section 5. ``host_uid_columns.py`` writes the ids; this module
reads them. ``ReconcileMixin`` holds the rules for a row the ids cannot decide.

A lookup covers one session and the sessions it was compacted from. A compaction that opens a child session leaves the
raw rows with the parent, while the child's live list starts with the parent's last rows. The engine's lifecycle row
cannot name the parent: a branch in the same chat sets it too, and a branch must keep its own copy of the rows. So the
compaction boundary writes the chain itself, in the ``metadata`` table.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeGuard, cast

from .config import REPLAY_IDENTITY_MODES as MODES
from .sqlite_util import GuardedConnection, StoreClosed
from .store import MessageStore

__all__ = ["MODES", "Known", "Seen", "extend_chain", "first_time", "has_unbound_rows", "known", "new_rows",
           "same_ids", "uids_of"]

logger = logging.getLogger(__name__)

_BATCH = 500        # ids per query, under SQLite's oldest variable limit (999)
_MAX_ANCESTORS = 8  # a row still live after more compactions than this is stored again, never lost
_MERGE_WINDOW = 5_000  # newest rows of a session searched for merged ids: every turn brings an unknown id, and no
                       # index covers the merged ones. A merge older than this is stored again, never lost.
_MAX_REPORTED = 50_000

_reported: set[tuple[str, ...]] = set()
_reported_lock = threading.Lock()


@dataclass(frozen=True)
class Known:
    store_id: int
    via: str  # "uid": the row's own id | "absorbed": the host merged it into that row


@dataclass
class Seen:
    """What ``shadow`` remembers of one session between two ingests of one engine, so a turn pays for its new rows and
    not for the whole transcript again. ``uid`` must not use it: a row deleted meanwhile would still count as stored."""
    session_id: str
    compared: set[str] = field(default_factory=set)  # ids whose rows were compared once
    sessions: list[str] = field(default_factory=list)  # the session, then the ones it was compacted from
    merged: dict[str, tuple[int, dict[str, int]]] = field(default_factory=dict)  # newest row read, merged id -> row
    unbound: bool = False  # a stored row without an id was found


def uids_of(msg: Mapping[str, Any]) -> tuple[str, ...]:
    """The row's own id, then the ids of the rows the host merged into it. ``()`` without an own id: the merged ids
    say nothing about the rest of the text."""
    own, absorbed = msg.get("message_uid"), msg.get("_absorbed_message_uids")
    if not (isinstance(own, str) and own):
        return ()
    if not absorbed:
        return (own,)
    others = absorbed if isinstance(absorbed, list) else []
    return tuple(dict.fromkeys([own, *(uid for uid in others if isinstance(uid, str) and uid)]))


def same_ids(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    return all(one.get(key) == other.get(key) for key in ("message_uid", "_absorbed_message_uids"))


def _connection(store: MessageStore) -> sqlite3.Connection:
    conn = store.connection
    if conn is None:
        raise StoreClosed(f"LCM message store {store.db_path} is closed")
    return conn


def _marks(values: Sequence[Any]) -> str:
    return ", ".join("?" * len(values))


def _batches(values: list[str]) -> Iterator[list[str]]:
    for start in range(0, len(values), _BATCH):
        yield values[start:start + _BATCH]


def _warn_once(store: MessageStore, what: str, where: str) -> None:
    if first_time(store, "unreadable", what, where):
        logger.warning("LCM %s is not a JSON list of ids and is not used: %s", what, where)


def _is_ids(value: Any) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def _merged_ids(store: MessageStore, store_id: int, raw: Any) -> list[str]:
    try:
        ids = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        ids = None
    if not _is_ids(ids):
        _warn_once(store, "host_absorbed_uids", f"store_id={store_id}")
        return []
    return ids


def _merged(store: MessageStore, sid: str, seen: Seen | None) -> dict[str, int]:
    """The first row of *sid* holding each merged id; with *seen*, only rows newer than its last read are read."""
    conn = _connection(store)
    last, found = seen.merged.get(sid, (0, {})) if seen else (0, {})
    newest, = conn.execute("SELECT MAX(store_id) FROM messages WHERE session_id = ?", (sid,)).fetchone()
    if newest is None or newest <= last:
        return found
    if not last:
        start = conn.execute("SELECT store_id FROM messages WHERE session_id = ? ORDER BY store_id DESC LIMIT 1 OFFSET ?",
                             (sid, _MERGE_WINDOW)).fetchone()
        last = start[0] if start else 0
    # Merges are of user and assistant rows. Leaving tool rows out keeps SQLite from walking their long content to
    # reach the last column.
    for store_id, raw in conn.execute(
            "SELECT store_id, host_absorbed_uids FROM messages WHERE session_id = ? AND store_id > ? "
            "AND role <> 'tool' AND host_absorbed_uids IS NOT NULL ORDER BY store_id", (sid, last)).fetchall():
        for uid in _merged_ids(store, store_id, raw):
            found.setdefault(uid, store_id)
    if seen:
        seen.merged[sid] = (newest, found)
    return found


def known(store: MessageStore, session_id: str, uids: Iterable[str], seen: Seen | None = None) -> dict[str, Known]:
    """The stored row of each id, in this session or one it was compacted from. A missing key means not stored;
    ``sqlite3.Error`` passes, so a failed read is never an empty answer."""
    conn, sessions = _connection(store), _chain(store, session_id, seen)
    found: dict[str, Known] = {}
    wanted = list(dict.fromkeys(uids))
    for batch in _batches(wanted):
        for uid, store_id in conn.execute(
                f"SELECT host_uid, MIN(store_id) FROM messages WHERE session_id IN ({_marks(sessions)}) "
                f"AND host_uid IN ({_marks(batch)}) GROUP BY host_uid", (*sessions, *batch)).fetchall():
            found[uid] = Known(store_id, "uid")
    missing = set(wanted) - found.keys()
    for sid in sessions if missing else ():
        merged = _merged(store, sid, seen)
        for uid in missing.intersection(merged):
            found.setdefault(uid, Known(merged[uid], "absorbed"))
    return found


def new_rows(messages: Sequence[Mapping[str, Any]], known: Mapping[str, Known]) -> list[int]:
    """Indexes to store: rows with an id that is neither stored nor on an earlier row of the list. A merged row with
    one unknown part is stored whole: a second copy of old text is better than a lost message. A row without an id is
    never listed; ids cannot decide it."""
    seen = set(known)
    out = []
    for index, msg in enumerate(messages):
        uids = uids_of(msg)
        if not seen.issuperset(uids):
            out.append(index)
            seen.update(uids)
    return out


def has_unbound_rows(store: MessageStore, session_id: str, seen: Seen | None = None) -> bool:
    """Whether a visible row of the session or its ancestors has no host id, so an unknown id may still be stored.
    Counts, each answered from an index alone. The bound rows are counted first: a row another process stores between
    the two reads can then only make this true, which is today's answer."""
    if seen and seen.unbound:
        return True
    sessions = _chain(store, session_id, seen)
    bound, = _connection(store).execute(
        f"SELECT COUNT(*) FROM messages WHERE session_id IN ({_marks(sessions)}) AND host_uid IS NOT NULL",
        sessions).fetchone()
    unbound = sum(store.get_session_count(sid) for sid in sessions) > bound
    if seen:
        seen.unbound = unbound
    return unbound


def _chain_key(session_id: str) -> str:
    return f"host_uid_chain:{session_id}"


def _chain(store: MessageStore, session_id: str, seen: Seen | None = None) -> list[str]:
    """The session and its ancestors. A stored value of any other shape than ``extend_chain`` writes counts as no
    chain: the parent's rows are then unknown, so a kept row can be stored twice but none is lost."""
    if seen and seen.sessions:
        return seen.sessions
    key = _chain_key(session_id)
    try:
        ancestors = store.read_metadata_json(key)
    except (ValueError, RecursionError):
        ancestors = False
    sessions = [session_id]
    if _is_ids(ancestors) and len(ancestors) <= _MAX_ANCESTORS:
        sessions += ancestors
    elif ancestors is not None:
        _warn_once(store, "compaction chain", key)
    if seen:
        seen.sessions = sessions
    return sessions


def extend_chain(store: MessageStore, parent: str, child: str) -> None:
    """Record that a compaction of *parent* opened *child*, in a transaction of its own. The connection's lock keeps
    another thread's transaction (``/lcm doctor clean apply`` takes no store lock) from starting halfway, and one that is
    already open is left alone: this commit would make it permanent. Without the record, a kept row can be stored twice
    but none is lost. A write that fails halfway is rolled back, or it would keep the file locked for every writer."""
    ancestors = [sid for sid in _chain(store, parent) if sid != child][:_MAX_ANCESTORS]
    conn = cast(GuardedConnection, _connection(store))
    with store._write_lock, conn._guard_lock:
        if conn.in_transaction:
            raise sqlite3.OperationalError("another transaction is open on this connection")
        try:
            store.write_metadata_json([_chain_key(child)], json.dumps(ancestors), skip_unchanged=True)
        finally:
            if conn.in_transaction:
                conn.rollback()


def first_time(store: MessageStore, *key: str) -> bool:
    """True once per process for *key* on this store: the gateway builds a new engine on many turns, and each would
    log the same difference again."""
    entry = (str(store.db_path), *key)
    with _reported_lock:
        if entry in _reported:
            return False
        if len(_reported) >= _MAX_REPORTED:
            _reported.clear()
        _reported.add(entry)
        return True
