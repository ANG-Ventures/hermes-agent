"""Which of the host's rows are already stored, by the host's ``message_uid`` (fork-only; t_9b324ade, t_113031bd).

Design: docs/ontology/a1-providers-messages-cron.md, section 5. ``host_uid_columns.py`` writes the ids of new rows; this
module reads them, gives rows from before the ids theirs (``bind``) and lists the rows the engine wrote into the live
context itself (``emitted_rows``). ``ReconcileMixin`` holds the rules for a row the ids cannot decide.

A lookup covers one session and the sessions it was compacted from. A compaction that opens a child session leaves the
raw rows with the parent, while the child's live list starts with the parent's last rows. The engine's lifecycle row
cannot name the parent: a branch in the same chat sets it too, and a branch must keep its own copy of the rows. So the
compaction boundary writes the chain itself, in the ``metadata`` table.
"""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import accumulate, pairwise
from typing import TYPE_CHECKING, Any, Dict, List, Optional, TypeGuard, cast

from .config import REPLAY_IDENTITY_MODES as MODES
from .sqlite_util import GuardedConnection, StoreClosed
from .store import MessageStore

if TYPE_CHECKING:
    from .engine import LCMEngine

__all__ = ["MODES", "HostUidMixin", "Known", "RowMap", "Seen", "bind", "extend_chain", "first_time", "has_unbound_rows",
           "known", "new_rows", "proven_pairs", "record_emitted", "same_ids", "stored_ids", "uids_of"]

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
    via: str  # "uid": the row's own id | "absorbed": the host merged it into that row | "emitted": the engine wrote
    #           the row into the live context itself, so no stored row has the id and store_id is 0


@dataclass
class Seen:
    """What ``shadow`` remembers of one session between two ingests of one engine, so a turn pays for its new rows and
    not for the whole transcript again. ``uid`` must not use it: a row deleted meanwhile would still count as stored."""
    session_id: str
    compared: set[str] = field(default_factory=set)  # ids whose rows were compared once
    sessions: list[str] = field(default_factory=list)  # the session, then the ones it was compacted from
    merged: dict[str, tuple[int, dict[str, int]]] = field(default_factory=dict)  # newest row read, merged id -> row
    unbound: bool = False  # a stored row without an id was found


@dataclass(frozen=True)
class RowMap:
    """What the ids say about which stored row each live row is. Live rows go by ``id()``."""
    by_id: dict[int, int]
    undecided: dict[int, str | None]  # rows whose text has to be compared, with their own host id
    owner: dict[int, str]  # stored row -> its host id

    def with_text(self, by_text: Mapping[int, int]) -> dict[int, int]:
        """``by_id``, and for the undecided rows what their text says. A stored row that is taken, or that has another
        id than the live row, is not that row."""
        taken = set(self.by_id.values())
        return {**{at: store_id for at, store_id in by_text.items()
                   if at in self.undecided and store_id not in taken
                   and self.undecided[at] in (None, self.owner.get(store_id, self.undecided[at]))}, **self.by_id}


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
    """The stored row of each id, in this session or one it was compacted from, or the note that the engine wrote the
    row itself. A missing key means not stored; ``sqlite3.Error`` passes, so a failed read is never an empty answer."""
    conn, sessions = _connection(store), _chain(store, session_id, seen)
    found: dict[str, Known] = {}
    wanted = list(dict.fromkeys(uids))
    for batch in _batches(wanted):
        for uid, store_id in conn.execute(
                f"SELECT host_uid, MIN(store_id) FROM messages WHERE session_id IN ({_marks(sessions)}) "
                f"AND host_uid IN ({_marks(batch)}) GROUP BY host_uid", (*sessions, *batch)).fetchall():
            found[uid] = Known(store_id, "uid")
    # In whatever session: a compaction child and a branch both start with the summary written in their parent.
    for batch in _batches([uid for uid in wanted if uid not in found]):
        for uid, in conn.execute(f"SELECT host_uid FROM emitted_rows WHERE host_uid IN ({_marks(batch)})",
                                 tuple(batch)).fetchall():
            found[uid] = Known(0, "emitted")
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


def has_unbound_rows(store: MessageStore, session_id: str, seen: Seen | None = None, *, after: int = 0) -> bool:
    """Whether a visible row of the session or its ancestors, newer than row ``after``, has no host id, so an unknown
    id may still be stored. Counts, each answered from indexes alone; hidden rows (``superseded_by``) are in
    neither. The bound rows are counted first: a row another process stores between the two reads can then only make
    this true, which is today's answer. ``+`` keeps SQLite off an index that has to read each row for its host id."""
    if seen and seen.unbound:
        return True
    sessions = _chain(store, session_id, seen)
    where = f"FROM messages WHERE session_id IN ({_marks(sessions)}) AND"
    visible_rows = f"{where} superseded_by IS NULL AND store_id > ?"
    bound, = _connection(store).execute(
        f"SELECT COUNT(*) {where} host_uid IS NOT NULL AND +store_id > ? "
        f"AND +store_id IN (SELECT store_id {visible_rows})",
        (*sessions, after, *sessions, after)).fetchone()
    visible, = _connection(store).execute(f"SELECT COUNT(*) {visible_rows}", (*sessions, after)).fetchone()
    unbound = visible > bound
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


@contextlib.contextmanager
def _own_transaction(store: MessageStore) -> Iterator[GuardedConnection]:
    """For a write that commits. The connection's lock keeps another thread's transaction (``/lcm doctor clean apply``
    takes no store lock) from starting halfway, and one that is already open is left alone: this commit would make it
    permanent. A write that fails halfway is rolled back, or it would keep the file locked for every writer."""
    conn = cast(GuardedConnection, _connection(store))
    with store._write_lock, conn._guard_lock:
        if conn.in_transaction:
            raise sqlite3.OperationalError("another transaction is open on this connection")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.rollback()


def extend_chain(store: MessageStore, parent: str, child: str) -> None:
    """Record that a compaction of *parent* opened *child*. Without the record, a kept row can be stored twice but none
    is lost."""
    ancestors = [sid for sid in _chain(store, parent) if sid != child][:_MAX_ANCESTORS]
    with _own_transaction(store):
        store.write_metadata_json([_chain_key(child)], json.dumps(ancestors), skip_unchanged=True)


def stored_ids(store: MessageStore, session_id: str, after: int = 0) -> dict[int, str]:
    """The host id of each of the session's own visible rows newer than row ``after``, the first copy of an id first;
    read from two indexes alone."""
    rows = "SELECT store_id FROM messages WHERE session_id = ? AND store_id > ? AND superseded_by IS NULL"
    return dict(_connection(store).execute(
        "SELECT store_id, host_uid FROM messages WHERE session_id = ? AND host_uid IS NOT NULL AND +store_id > ? "
        f"AND +store_id IN ({rows}) ORDER BY host_uid, store_id", (session_id, after, session_id, after)).fetchall())


def _same_row(store: MessageStore, uids: Sequence[str], copies: Sequence[int]) -> int | None:
    """The first of ``copies``, stored rows with the live row's own id, that holds the same merged rows. A row can be
    stored alone and again with a later message merged into it, and its own id does not tell the two apart."""
    if len(uids) == len(copies) == 1:
        return copies[0]
    for store_id, raw in _connection(store).execute(
            f"SELECT store_id, host_absorbed_uids FROM messages WHERE store_id IN ({_marks(copies)}) ORDER BY store_id",
            tuple(copies)).fetchall():
        if {uids[0], *(_merged_ids(store, store_id, raw) if raw is not None else ())} == set(uids):
            return store_id
    return None


def bind(store: MessageStore, session_id: str, pairs: Iterable[tuple[int, str]]) -> int:
    """Give rows stored before the ids theirs: ``(store_id, uid)`` each. Fills NULL only, and never puts an id on a
    second row of the session. The rows are listed under ``host_uid_bound:<session>`` in ``metadata``, in the same
    transaction, so the change can be undone:

        UPDATE messages SET host_uid = NULL WHERE store_id IN (
            SELECT j.value FROM metadata m, json_each(m.value) j WHERE m.key LIKE 'host_uid_bound:%');
        DELETE FROM metadata WHERE key LIKE 'host_uid_bound:%';
    """
    key = f"host_uid_bound:{session_id}"
    with _own_transaction(store) as conn:
        bound = [store_id for store_id, uid in pairs if conn.execute(
            "UPDATE messages SET host_uid = ? WHERE store_id = ? AND session_id = ? AND host_uid IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM messages WHERE session_id = ? AND host_uid = ?)",
            (uid, store_id, session_id, session_id, uid)).rowcount]
        if bound:
            store.write_metadata_json([key], json.dumps([*(store.read_metadata_json(key) or []), *bound]))  # commits
    return len(bound)


def record_emitted(store: MessageStore, session_id: str, uid: str, kind: str, node_ids: Sequence[int] = ()) -> None:
    """Remember a row the engine wrote into the live context: a ``summary`` of these nodes, a kept ``objective``, or a
    ``note``. The store never gets a message with this id."""
    with _own_transaction(store) as conn:
        conn.execute("INSERT OR IGNORE INTO emitted_rows (host_uid, session_id, kind, node_ids, created_at) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (uid, session_id, kind, json.dumps(list(node_ids)) if node_ids else None, time.time()))
        conn.commit()


def _anchors(
    host: Sequence[Hashable], stored: Sequence[Hashable], i0: int, i1: int, p0: int, p1: int,
) -> dict[int, int]:
    """Rows of ``host[i0:i1]`` whose text occurs once there and once in ``stored[p0:p1]``."""
    here, there = Counter(host[i0:i1]), Counter(stored[p0:p1])
    at = {stored[p]: p for p in range(p0, p1)}
    return {i: at[host[i]] for i in range(i0, i1) if here[host[i]] == 1 == there[host[i]]}


def _in_order(pairs: Mapping[int, int]) -> dict[int, int]:
    """The pairs that cross no other pair."""
    if not pairs:
        return {}
    ordered = sorted(pairs.items())
    places = [p for _, p in ordered]
    before = [-1, *accumulate(places, max)]
    after = [*accumulate(reversed(places), min)][::-1] + [max(places) + 1]
    return {i: p for at, (i, p) in enumerate(ordered) if before[at] < p < after[at + 1]}


def proven_pairs(host: Sequence[Hashable], stored: Sequence[Hashable], fixed: Mapping[int, int],
                 alike: Callable[[int, int], bool]) -> dict[int, int]:
    """Which stored row each host row is, as ``{host index: stored index}``, for the rows with one possible answer.

    Both lists are in order. ``fixed`` pairs are known already. Between two pairs, a text that occurs once on each side
    is one row; where no such text is left, the rows pair by position when both sides have the same number of rows and
    ``alike`` holds for each. Any other row is left out: a repeated "ok" next to a dropped row could be either."""
    pairs: dict[int, int] = {}
    spans = [(0, len(host), 0, len(stored), _in_order(fixed))]
    while spans:
        i0, i1, p0, p1, found = spans.pop()
        found = found or _in_order(_anchors(host, stored, i0, i1, p0, p1))
        if not found:
            if i1 - i0 == p1 - p0 and all(alike(i, p0 + i - i0) for i in range(i0, i1)):
                pairs.update(zip(range(i0, i1), range(p0, p1)))
            continue
        pairs.update(found)
        for (i, p), (j, q) in pairwise([(i0 - 1, p0 - 1), *sorted(found.items()), (i1, p1)]):
            if j - i > 1 and q - p > 1:
                spans.append((i + 1, j, p + 1, q, {}))
    return pairs


def _was_reported(store: MessageStore, *key: str) -> bool:
    with _reported_lock:
        return (str(store.db_path), *key) in _reported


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


class HostUidMixin:
    """The part of ``ReconcileMixin`` that goes by id alone: whether the ids decide a call, the binding, the row map."""

    def _may_hold_unbound_rows(self: LCMEngine, places: List[Optional[int]]) -> bool:
        """In a session that has stored rows without an id: whether an unknown id may be one of theirs. ``places`` has
        the stored row of each live row, or None. Both are in the same order, so a stored copy of an unknown row that
        follows every known one is newer than the last known one's. An unknown row before a known one, or no known
        row, proves nothing."""
        while places and places[-1] is None:
            places.pop()
        return not places or None in places or has_unbound_rows(
            self._store, self._session_id, after=places[-1] or 0)

    def _decided_by_ids(
        self: LCMEngine, messages: List[Dict[str, Any]], known: Optional[dict[str, Known]]
    ) -> Optional[dict[str, Known]]:
        """``known`` when no row of the list needs its text compared to know if it is stored, else None."""
        if known is not None and all(uids_of(msg) or self._is_left_out_of_the_store(msg, known) for msg in messages):
            return known
        return None

    def _resume_cursor(
        self: LCMEngine, messages: List[Dict[str, Any]], replay_messages: List[Dict[str, Any]],
        compared: List[Dict[str, Any]], known: Optional[dict[str, Known]],
    ) -> int:
        """The ingest cursor of a resume: by id when the ids decide it (``known``), else by the text of ``compared``."""
        if known is None:
            return self._reconcile_ingest_cursor_from_store(compared)
        return self._first_unknown_row(messages, replay_messages, known)

    def _first_unknown_row(
        self: LCMEngine, messages: List[Dict[str, Any]], replay_messages: List[Dict[str, Any]],
        known: dict[str, Known],
    ) -> int:
        """The ingest cursor of a resume the ids decide: the first row to store."""
        cursor = min(self._rows_missed_by_text(messages, range(len(messages)), known), default=len(messages))
        self._count_changed_texts(replay_messages, list(range(cursor)), known)
        self._record_ingest_reconciliation(
            action="advanced cursor", reason="matched by host id", cursor=cursor, incoming=len(messages),
            session_count=self._store.get_session_count(self._session_id), stored_tail_count=0,
        )
        return cursor

    def _known_after_binding(
        self: LCMEngine, messages: List[Dict[str, Any]], compared: Optional[List[Dict[str, Any]]], text_start: int,
        known: Optional[dict[str, Known]], decided: Optional[dict[str, Known]],
    ) -> Optional[dict[str, Known]]:
        """``known``; after a resume that went by text, old rows get their ids first and it is read again."""
        if compared is None or decided is not None:
            return known
        self._bind_stored_rows(messages, compared, text_start)
        return self._known_host_uids(messages)

    def _bind_stored_rows(
        self: LCMEngine, messages: List[Dict[str, Any]], compared: List[Dict[str, Any]], text_start: int
    ) -> None:
        """A resume, in every mode: stored rows from before the ids get theirs. Text says that ``messages`` up to
        ``text_start`` are stored; ``proven_pairs`` says which row each one is. ``compared`` are the same rows as the
        text matcher read them. A row that is not proven keeps no id. Each unknown id is tried once per process; a
        try that failed does not count."""
        with self._comparison_guard("binding"):
            if not text_start or not has_unbound_rows(self._store, self._session_id):
                return
            uids = {idx: own for idx, msg in enumerate(messages) if (own := uids_of(msg))}
            found = known(self._store, self._session_id, [uid for own in uids.values() for uid in own])
            rows = [idx for idx, msg in enumerate(messages) if not self._is_left_out_of_the_store(msg, found)]
            # A merged row has several ids and its stored copy could take only one.
            wanted = {idx: uids[idx][0] for idx in rows
                      if idx < text_start and len(uids.get(idx, ())) == 1 and uids[idx][0] not in found}
            if all(_was_reported(self._store, "unproven", self._session_id, uid) for uid in wanted.values()):
                return
            stored = self._store.get_session_tail(self._session_id, limit=max(len(messages) * 4, 64))
            place = {row["store_id"]: at for at, row in enumerate(stored)}
            kept = {idx: place[hit.store_id] for idx in rows
                    if (own := uids.get(idx)) and (hit := found.get(own[0])) and hit.store_id in place}
            # From ``text_start`` on, only a row known by id is stored. Another one may repeat an older row's text, and
            # would then prove a wrong place for the rows before it.
            rows = [idx for idx in rows if idx < text_start or idx in kept]
            strip = self._strip_inline_persisted_output_metadata
            with self._replay_identity_memo_scope():
                host_texts = [strip(self._message_replay_identity(compared[idx])) for idx in rows]
                stored_texts = [strip(self._message_replay_identity(row, stored_row=True)) for row in stored]

            def alike(at: int, pos: int) -> bool:
                host, kept = host_texts[at], stored_texts[pos]
                return host == kept or (
                    host[0] == kept[0] == "user" and self._user_row_rerenders_stored(host[1], kept[1])
                    and not self._user_row_stamps_differ(host[1], kept[1])
                )

            fixed = {at: kept[idx] for at, idx in enumerate(rows) if idx in kept}
            pairs = proven_pairs(host_texts, stored_texts, fixed, alike)
            bound = bind(self._store, self._session_id, [
                (stored[pos]["store_id"], wanted[rows[at]]) for at, pos in sorted(pairs.items()) if rows[at] in wanted
            ])
            for uid in wanted.values():
                first_time(self._store, "unproven", self._session_id, uid)
            logger.info("LCM bound stored rows to host ids: session=%s bound=%d unproven=%d",
                        self._session_id, bound, len(wanted) - bound)

    def _store_id_map_by_host_uid(self: LCMEngine, messages: List[Dict[str, Any]]) -> RowMap:
        """The rows found by id, and the rows the ids cannot decide: without an id, with an id that is on two rows of
        the list, stored only with other rows merged in, or unknown while old rows without an id may hold it."""
        owner = stored_ids(self._store, self._session_id, self._last_compacted_store_id)
        copies: dict[str, list[int]] = {}
        for store_id, uid in owner.items():
            copies.setdefault(uid, []).append(store_id)
        uids = {id(msg): uids_of(msg) for msg in messages}
        uses = Counter(own[0] for own in uids.values() if own)
        by_id = {at: row for at, own in uids.items() if own and own[0] in copies and uses[own[0]] == 1
                 and (row := _same_row(self._store, own, copies[own[0]])) is not None}
        rest = {id(msg): uids[id(msg)] for msg in messages if id(msg) not in by_id and not self._is_emitted_row(msg)}
        unknown_may_be_old = (
            bool(rest) and has_unbound_rows(self._store, self._session_id)
            and self._may_hold_unbound_rows([by_id.get(id(msg)) for msg in messages]))
        undecided = {at: own[0] if own else None for at, own in rest.items()
                     if not own or uses[own[0]] > 1 or own[0] in copies or unknown_may_be_old}
        return RowMap(by_id, undecided, owner)

    def _log_row_map_differences(self: LCMEngine, messages: List[Dict[str, Any]], by_text: dict[int, int]) -> None:
        """``shadow``: log once each message the ids map to another stored row than its text does."""
        rows = self._store_id_map_by_host_uid(messages)
        by_id = rows.with_text(by_text)
        for msg in messages:
            today, found = by_text.get(id(msg)), by_id.get(id(msg))
            uids = uids_of(msg)
            if today == found or not uids:
                continue
            if first_time(self._store, "map", self._session_id, uids[0]):
                logger.info("record_mismatch name=lcm_store_id_map key=%s session=%s today=%s by_id=%s role=%s",
                            uids[0], self._session_id, today, found, msg.get("role"))
