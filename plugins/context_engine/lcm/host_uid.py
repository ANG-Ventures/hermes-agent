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
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .config import REPLAY_IDENTITY_MODES as MODES
from .sqlite_util import StoreClosed
from .store import MessageStore

__all__ = ["MODES", "Known", "extend_chain", "first_time", "has_unbound_rows", "known", "new_rows", "uids_of"]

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


def uids_of(msg: Mapping[str, Any]) -> tuple[str, ...]:
    """The row's own id, then the ids of the rows the host merged into it. ``()`` without an own id: the merged ids
    say nothing about the rest of the text."""
    own, absorbed = msg.get("message_uid"), msg.get("_absorbed_message_uids")
    if not (isinstance(own, str) and own):
        return ()
    others = absorbed if isinstance(absorbed, list) else []
    return tuple(dict.fromkeys([own, *(uid for uid in others if isinstance(uid, str) and uid)]))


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


def known(store: MessageStore, session_id: str, uids: Iterable[str]) -> dict[str, Known]:
    """The stored row of each id, in this session or one it was compacted from. A missing key means not stored;
    ``sqlite3.Error`` passes, so a failed read is never an empty answer."""
    conn, sessions = _connection(store), _chain(store, session_id)
    found: dict[str, Known] = {}
    wanted = list(dict.fromkeys(uids))
    for batch in _batches(wanted):
        for uid, store_id in conn.execute(
                f"SELECT host_uid, MIN(store_id) FROM messages WHERE session_id IN ({_marks(sessions)}) "
                f"AND host_uid IN ({_marks(batch)}) GROUP BY host_uid", (*sessions, *batch)).fetchall():
            found[uid] = Known(store_id, "uid")
    missing = set(wanted) - found.keys()
    for sid in sessions if missing else ():
        # Merges are of user and assistant rows. Leaving tool rows out keeps SQLite from walking their long content to
        # reach the last column.
        for store_id, absorbed in conn.execute(
                "SELECT store_id, host_absorbed_uids FROM messages WHERE session_id = ? AND store_id > COALESCE((SELECT "
                "store_id FROM messages WHERE session_id = ? ORDER BY store_id DESC LIMIT 1 OFFSET ?), 0) "
                "AND role <> 'tool' AND host_absorbed_uids IS NOT NULL ORDER BY store_id",
                (sid, sid, _MERGE_WINDOW)).fetchall():
            for uid in missing.intersection(json.loads(absorbed)):
                found.setdefault(uid, Known(store_id, "absorbed"))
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


def has_unbound_rows(store: MessageStore, session_id: str) -> bool:
    """Whether a visible row of the session or its ancestors has no host id, so an unknown id may still be stored.
    Counts, each answered from an index alone. The bound rows are counted first: a row another process stores between
    the two reads can then only make this true, which is today's answer."""
    sessions = _chain(store, session_id)
    bound, = _connection(store).execute(
        f"SELECT COUNT(*) FROM messages WHERE session_id IN ({_marks(sessions)}) AND host_uid IS NOT NULL",
        sessions).fetchone()
    return sum(store.get_session_count(sid) for sid in sessions) > bound


def _chain_key(session_id: str) -> str:
    return f"host_uid_chain:{session_id}"


def _chain(store: MessageStore, session_id: str) -> list[str]:
    return [session_id, *(store.read_metadata_json(_chain_key(session_id)) or [])]


def extend_chain(store: MessageStore, parent: str, child: str) -> None:
    """Record that a compaction of *parent* opened *child*."""
    ancestors = [sid for sid in _chain(store, parent) if sid != child][:_MAX_ANCESTORS]
    store.write_metadata_json([_chain_key(child)], json.dumps(ancestors), skip_unchanged=True)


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
