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
import math
import re
import sqlite3
import threading
import time
from bisect import bisect
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import accumulate, islice, pairwise
from typing import TYPE_CHECKING, Any, Dict, List, Optional, TypeGuard, Unpack, cast

from agent.context_compressor import _TOOL_RESULT_SUMMARIZERS, _is_demotable_text
from agent.replay_cleanup import _INTERRUPTED_NOTICES
from session_rules.recovery import DANGLING_NOTICES, is_projected_orphan

from .config import REPLAY_IDENTITY_MODES as MODES
from .ingest_protection import _is_hermes_persisted_output_marker, protect_message_for_ingest
from .message_content import normalize_content_value
from .sqlite_util import GuardedConnection, StoreClosed, _temporary_sqlite_busy_timeout
from .store import MessageStore

if TYPE_CHECKING:
    from .engine import LCMEngine

__all__ = ["MODES", "HostUidMixin", "Known", "RowMap", "Seen", "bind", "extend_chain", "first_time", "has_merged_ids",
           "has_unbound_rows", "is_projected_orphan", "known", "new_rows", "proven_pairs", "record_emitted", "same_ids",
           "stored_ids", "uids_of", "unbound_sessions"]

logger = logging.getLogger(__name__)

_BATCH = 500        # ids per query, under SQLite's oldest variable limit (999)
_MAX_ANCESTORS = 8  # a row still live after more compactions than this is stored again, never lost
_MERGE_WINDOW = 5_000  # newest rows of a session searched for merged ids: every turn brings an unknown id, and no
                       # index covers the merged ones. A merge older than this is stored again, never lost.
_MAX_REPORTED = 50_000
_BIND_ROWS = 20_000  # a session with more rows no summary has replaced is not bound and stays on text: each of them has
#                      to be read and compared (about 40 us), or a second copy of a text would go unseen
_BIND_BUSY_MS = 250  # how long the binding of a resume waits for another process's write. The first message waits with it,
#                      and a binding that gave up costs nothing: the next resume tries again

# The host's resume shows one of these under the id of a tool result whose call was interrupted. Compared whole: a tool
# can print text that begins the same way.
_NOTES = frozenset((*_INTERRUPTED_NOTICES, *DANGLING_NOTICES))
# How the host shows a result it saved to a file: a block with the path and the first lines. An untrusted tool's block
# stands inside another one, and a hint can follow it. A tool that prints such a block returns it as JSON, on one line.
_PREVIEW = re.compile(r"^<persisted-output>\nThis tool result was too large \(", re.MULTILINE)
# What follows the name in the host's one line for a tool it has no format of its own for: a call that was refused, or the
# arguments and the size of the result.
_OTHER_TOOL_SUMMARY = re.compile(
    r"(?: `(?s:.{1,200}?)`)? (?:BLOCKED|awaiting the user's approval), not run|.* \([\d,]+ chars result\)")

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
class Undecided:
    """A live row whose text has to be compared: its host id, and the stored rows it must lie between."""
    uid: str | None
    after: int
    before: float


@dataclass(frozen=True)
class RowMap:
    """What the ids say about which stored row each live row is. Live rows go by ``id()``."""
    by_id: dict[int, int]
    undecided: dict[int, Undecided]
    owner: dict[int, str]  # stored row -> its host id

    def left_for_text(self, stored: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """The rows of ``stored`` that some undecided row may be: not taken, and without the id of another message."""
        taken, uids = set(self.by_id.values()), {None, *(row.uid for row in self.undecided.values())}
        any_id = any(row.uid is None for row in self.undecided.values())
        return [row for row in stored
                if row["store_id"] not in taken and (any_id or self.owner.get(row["store_id"]) in uids)]

    def span(self, at: int) -> tuple[int, float]:
        """The stored rows between which the undecided live row must lie."""
        return self.undecided[at].after, self.undecided[at].before

    def may_be(self, at: int, store_id: int) -> bool:
        """Whether the ids allow the undecided live row to be this stored row."""
        row = self.undecided[at]
        return row.after < store_id < row.before and row.uid in (None, self.owner.get(store_id, row.uid))


@dataclass(frozen=True)
class LiveRows:
    """The live list of a resume, by index: the ids of each row, which of those are stored, the rows the store should
    have, and of these the ones to find a stored row for, with their ids."""
    uids: dict[int, tuple[str, ...]]
    found: dict[str, Known]
    rows: list[int]
    wanted: dict[int, tuple[str, ...]]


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


def _is_preview(content: Any) -> bool:
    parts = content if isinstance(content, list) else [{"text": content}]
    return any(isinstance(part, dict) and _PREVIEW.search(str(part.get("text"))) for part in parts)


def _is_summary_of_call(text: str, call_id: Any, messages: Iterable[Mapping[str, Any]]) -> bool:
    """Whether ``text`` is the host's one line for a cleared result of this call. Each form starts with the tool's name in
    brackets, or its first words (``[todo]`` for ``todo_list``). That is enough for a tool with its own format:
    none of those heads a result so. Any other tool (a plugin's) can, so there the rest must fit too."""
    label = re.match(r"\[([^\]\s]+)\](?= )", text)
    names = {(call.get("function") or {}).get("name")
             for msg in messages for call in msg.get("tool_calls") or () if call.get("id") == call_id}
    return label is not None and any(
        f"{name}_".startswith(f"{label[1]}_") if name in _TOOL_RESULT_SUMMARIZERS
        else name == label[1] and _OTHER_TOOL_SUMMARY.match(text, label.end()) is not None for name in names)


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


def _merged_rows(store: MessageStore, sid: str, after: int) -> Iterator[tuple[int, list[str]]]:
    """The rows of *sid* newer than row ``after`` that the host merged others into, with the ids of those."""
    # Merges are of user and assistant rows. Leaving tool rows out keeps SQLite from walking their long content to
    # reach the last column.
    for store_id, raw in _connection(store).execute(
            "SELECT store_id, host_absorbed_uids FROM messages WHERE session_id = ? AND store_id > ? "
            "AND role <> 'tool' AND host_absorbed_uids IS NOT NULL ORDER BY store_id", (sid, after)).fetchall():
        yield store_id, _merged_ids(store, store_id, raw)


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
    for store_id, ids in _merged_rows(store, sid, last):
        for uid in ids:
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


def unbound_sessions(store: MessageStore) -> list[str]:
    """The sessions with a stored row, hidden or not, that has no host id."""
    conn = _connection(store)
    bound = dict(conn.execute("SELECT session_id, COUNT(*) FROM messages INDEXED BY idx_msg_host_uid "
                              "WHERE host_uid IS NOT NULL GROUP BY session_id").fetchall())
    return [sid for sid, rows in conn.execute("SELECT session_id, COUNT(*) FROM messages INDEXED BY idx_msg_session "
                                              "GROUP BY session_id").fetchall() if rows > bound.get(sid, 0)]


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
def _own_transaction(store: MessageStore, busy_ms: int | None = None) -> Iterator[GuardedConnection]:
    """For a write that commits. The connection's lock keeps another thread's transaction (``/lcm doctor clean apply``
    takes no store lock) from starting halfway, and one that is already open is left alone: this commit would make it
    permanent. A write that fails halfway is rolled back, or it would keep the file locked for every writer.
    ``busy_ms``: wait only this long for another process's write, not the connection's own 30 s."""
    conn = cast(GuardedConnection, _connection(store))
    with store._write_lock, conn._guard_lock:
        if conn.in_transaction:
            raise sqlite3.OperationalError("another transaction is open on this connection")
        with contextlib.nullcontext() if busy_ms is None else _temporary_sqlite_busy_timeout([_connection(store)], busy_ms):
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
    read from two indexes alone, as one value (see ``match_rows``)."""
    rows = "SELECT store_id FROM messages WHERE session_id = ? AND store_id > ? AND superseded_by IS NULL"
    found, = _connection(store).execute(
        "SELECT json_group_array(json_array(host_uid, store_id)) FROM messages WHERE session_id = ? "
        f"AND host_uid IS NOT NULL AND +store_id > ? AND +store_id IN ({rows})",
        (session_id, after, session_id, after)).fetchone()
    return {store_id: uid for uid, store_id in sorted(json.loads(found))}


def _own_and_merged(uids: Iterable[str]) -> tuple[str | None, frozenset[str]]:
    own, *merged = [*uids] or [None]
    return own, frozenset(uid for uid in merged if uid and uid != own)


def _copies(
    store: MessageStore, session_id: str, owner: Mapping[int, str], after: int
) -> dict[tuple[str | None, frozenset[str]], list[int]]:
    """The rows of ``owner``, all newer than row ``after``, by the id of each and the ids merged into it. A row can be
    stored alone and again with a later message merged into it, and its own id does not tell the two apart."""
    merged = dict(_merged_rows(store, session_id, after)) if owner else {}
    found: dict[tuple[str | None, frozenset[str]], list[int]] = {}
    for store_id, uid in owner.items():
        found.setdefault(_own_and_merged([uid, *merged.get(store_id, ())]), []).append(store_id)
    return found


def has_merged_ids(store: MessageStore, store_id: int) -> bool:
    return _connection(store).execute(
        "SELECT host_absorbed_uids IS NOT NULL FROM messages WHERE store_id = ?", (store_id,)).fetchone()[0]


def _unproven_key(session_id: str) -> str:
    return f"host_uid_unproven:{session_id}"


def bind(store: MessageStore, session_id: str, pairs: Iterable[tuple[int, Unpack[tuple[str, ...]]]],
         busy_ms: int | None = None) -> int:
    """Give rows stored before the ids theirs: ``(store_id, uid, *ids merged into it)`` each. Fills NULL only, and
    never puts an id on a second row of the session. The rows are listed under ``host_uid_bound:<session>`` in ``metadata``, in the same
    transaction, so the change can be undone:

        UPDATE messages SET host_uid = NULL, host_absorbed_uids = NULL WHERE store_id IN (
            SELECT j.value FROM metadata m, json_each(m.value) j WHERE m.key LIKE 'host_uid_bound:%');
        DELETE FROM metadata WHERE key LIKE 'host_uid_bound:%' OR key LIKE 'host_uid_unproven:%';
    """
    key = f"host_uid_bound:{session_id}"
    with _own_transaction(store, busy_ms) as conn:
        bound = [store_id for store_id, uid, *merged in pairs if conn.execute(
            "UPDATE messages SET host_uid = ?, host_absorbed_uids = ? WHERE store_id = ? AND session_id = ? "
            "AND host_uid IS NULL AND host_absorbed_uids IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM messages WHERE session_id = ? AND host_uid = ?)",
            (uid, json.dumps(merged) if merged else None, store_id, session_id, session_id, uid)).rowcount]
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
    host: Sequence[Hashable], stored: Sequence[Hashable], alike: Callable[[int, int], bool], here: range, there: range,
) -> dict[int, int]:
    """Rows of ``here`` that are alike one row of ``there``, which is alike no other row of ``here``."""
    hosts: dict[Hashable, list[int]] = {}
    places: dict[Hashable, list[int]] = {}
    for i in here:
        hosts.setdefault(host[i], []).append(i)
    for p in there:
        places.setdefault(stored[p], []).append(p)
    pairs = {}
    for i in here:
        hits = list(islice((p for p in places.get(host[i], ()) if alike(i, p)), 2))
        if len(hits) == 1 and not any(j != i and alike(j, hits[0]) for j in hosts[host[i]]):
            pairs[i] = hits[0]
    return pairs


def _in_order(pairs: Mapping[int, int]) -> dict[int, int]:
    """The pairs that cross no other pair."""
    if not pairs:
        return {}
    ordered = sorted(pairs.items())
    places = [p for _, p in ordered]
    before = [-1, *accumulate(places, max)]
    after = [*accumulate(reversed(places), min)][::-1] + [max(places) + 1]
    return {i: p for at, (i, p) in enumerate(ordered) if before[at] < p < after[at + 1]}


def _copy_of_each(copies: Mapping[int, Sequence[int]], after: int) -> dict[int, int]:
    """One stored copy for each live row, given all of its copies, oldest first. Of several, the first that keeps the
    rows in order: after the row before it, and before the next row that has one copy. None is chosen if none does."""
    chosen = {at: same[0] for at, same in copies.items() if len(same) == 1}
    fixed = _in_order(chosen)
    before: dict[int, float] = {}
    limit = math.inf
    for at in sorted(copies, reverse=True):
        before[at] = limit
        limit = fixed.get(at, limit)
    for at in sorted(copies):
        if at not in chosen and (place := next((p for p in copies[at] if after < p < before[at]), None)):
            chosen[at] = after = place
        after = fixed.get(at, after)
    return chosen


def proven_pairs(host: Sequence[Hashable], stored: Sequence[Hashable], fixed: Mapping[int, int],
                 alike: Callable[[int, int], bool]) -> dict[int, int]:
    """Which stored row each host row is, as ``{host index: stored index}``, for the rows with one possible answer.

    Both lists are in order, and hold a key each: rows with different keys are never ``alike``. ``fixed`` pairs are
    known already. Between two pairs, two rows that are alike each other and nothing else are one row; where there are
    none, the rows pair by position when both sides have the same number of rows and ``alike`` holds for each. Any
    other row is left out: a repeated "ok" next to a dropped row could be either."""
    pairs: dict[int, int] = {}
    spans = [(0, len(host), 0, len(stored), _in_order(fixed))]
    while spans:
        i0, i1, p0, p1, found = spans.pop()
        found = found or _in_order(_anchors(host, stored, alike, range(i0, i1), range(p0, p1)))
        if not found:
            if i1 - i0 == p1 - p0 and all(alike(i, p0 + i - i0) for i in range(i0, i1)):
                pairs.update(zip(range(i0, i1), range(p0, p1)))
            continue
        pairs.update(found)
        for (i, p), (j, q) in pairwise([(i0 - 1, p0 - 1), *sorted(found.items()), (i1, p1)]):
            if j - i > 1 and q - p > 1:
                spans.append((i + 1, j, p + 1, q, {}))
    return pairs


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

    # False on the engine of one call for a session without an engine (``_store_without_engine``). Messages without an id
    # are still compared there: they say which stored rows are old, and which call a result is of (t_0346ac7c). The
    # store lacks them, so text can find no start and take all of the history for new every turn: the ids have the last word.
    stores_rows_without_id = True

    def _may_be_stored(self: LCMEngine, msg: Dict[str, Any]) -> bool:
        return not is_projected_orphan(msg) and (self.stores_rows_without_id or bool(uids_of(msg)))

    def _missed_rows(
        self: LCMEngine, messages: List[Dict[str, Any]], replay_messages: List[Dict[str, Any]], start: int,
        found: Optional[dict[str, Known]], ignored: List[bool],
    ) -> tuple[dict[str, Known], List[int]]:
        """The stored ids, and the rows before ``start`` that are not stored although text counts them as such. Without
        ``found`` old rows without an id are stored, and an unknown id may be one of theirs: then a row is missed when
        no such row with its text is left for it between the same two stored rows known by id. A stored row with another
        id is another message. Live rows without an id take theirs first. A row too many is stored a second time, never
        lost."""
        if found is not None:
            return found, self._rows_missed_by_text(messages, range(start), found)
        found = known(self._store, self._session_id, [uid for msg in messages for uid in uids_of(msg)])
        missed = self._rows_missed_by_text(messages, range(start), found)
        if not missed:
            return found, []
        compared = self._rows_the_text_matcher_reads(messages, replay_messages, ignored)

        def key(row: Dict[str, Any], stored_row: bool = False) -> tuple[Any, ...]:
            text = self._strip_inline_persisted_output_metadata(self._message_replay_identity(row, stored_row=stored_row))
            return ("user", self._user_row_lookup_key(text[1])) if text[0] == "user" else text

        stored = max(self._store.get_session_tail(self._session_id, limit=max(len(messages) * 4, 64)),
                     self._stored_rows_after_frontier(), key=len)
        owner = stored_ids(self._store, self._session_id, stored[0]["store_id"] - 1 if stored else 0)
        places = _in_order({idx: hit.store_id for idx, msg in enumerate(messages)
                            if (own := uids_of(msg)) and (hit := found.get(own[0])) and hit.via != "emitted"})
        known_live, known_stored = [*places], [*places.values()]

        def live_key(idx: int) -> tuple[int, tuple[Any, ...]]:
            return bisect(known_live, idx), key(compared[idx])

        with self._replay_identity_memo_scope():
            left = Counter((bisect(known_stored, row["store_id"]), key(row, True))
                           for row in stored if row["store_id"] not in owner)
            left.subtract(live_key(idx) for idx in range(start) if not uids_of(messages[idx]))
            without = []
            for idx in missed:
                left[place := live_key(idx)] -= 1
                if left[place] < 0:
                    without.append(idx)
        return found, without

    def _is_deleted_chat(self: LCMEngine, session_id: str, messages: List[Dict[str, Any]]) -> bool:
        """Whether the host saved this chat once and has no row for it now. Only the host's mark on a saved message
        proves the save: a message gets its id before that, and the save can fail. Without a bound store, or when the
        read fails, the answer is no: a deleted chat stored again is better than a lost one."""
        store = getattr(self, "_persistence", None)
        if store is None or not any(msg.get("_db_persisted") for msg in messages):
            return False
        try:
            deleted = store.sessions.list_row(session_id) is None
        except Exception as exc:  # health: allow BLE001 -- any backend's error means the same: not known
            logger.warning("LCM could not ask if session=%s was deleted, its last messages are stored: %s",
                           session_id, type(exc).__name__)
            return False
        if deleted:
            logger.info("LCM does not store the end of session=%s: the chat was deleted", session_id)
        return deleted

    def _ingest_ended_session(self: LCMEngine, session_id: str, messages: List[Dict[str, Any]]) -> None:
        if not self._is_deleted_chat(session_id, messages):
            self._ingest_messages(messages)

    def _may_hold_unbound_rows(self: LCMEngine, places: List[Optional[int]]) -> bool:
        """In a session that has stored rows without an id: whether an unknown id may be one of theirs. ``places`` has
        the stored row of each live row, or None. Both are in the same order, so a stored copy of an unknown row that
        follows every known one is newer than the last known one's. An unknown row before a known one, or no known
        row, proves nothing."""
        if None not in places:
            return False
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
            rows = self._rows_to_compare(messages, compared)
            cursor = self._reconcile_ingest_cursor_from_store([compared[idx] for idx in rows])
            return rows[cursor - 1] + 1 if cursor else 0
        return self._first_unknown_row(messages, replay_messages, known)

    def _rows_to_compare(
        self: LCMEngine, messages: List[Dict[str, Any]], compared: List[Dict[str, Any]], start: int = 0
    ) -> List[int]:
        """Indexes of the live rows whose texts are compared with the stored ones: each row before ``start``, and from
        there on all but the results the host made up on load. The store has none of those, so one in the middle would
        end a match. Engines before t_fd42e3ac stored them: one with such a copy is compared like any other row."""
        made_up = [idx for idx in range(start, len(messages)) if is_projected_orphan(messages[idx])]
        left_out = self._orphans_without_a_copy({idx: compared[idx] for idx in made_up}, len(messages)) if made_up else ()
        return [idx for idx in range(len(messages)) if idx not in left_out]

    def _orphans_without_a_copy(self: LCMEngine, orphans: Mapping[int, Dict[str, Any]], count: int) -> set[int]:
        """Which of these made-up results have no stored copy among the rows that ``count`` live rows are compared with."""
        calls = {msg.get("tool_call_id") for msg in orphans.values()}
        copies = Counter(self._message_replay_identity(row, stored_row=True)
                         for row in self._store.get_session_tail(self._session_id, limit=max(count * 4, 256))
                         if row["role"] == "tool" and row["tool_call_id"] in calls)
        left_out = set()
        for idx, msg in orphans.items():
            identity = self._message_replay_identity(msg)
            if copies[identity]:
                copies[identity] -= 1
            else:
                left_out.add(idx)
        return left_out

    def _first_unknown_row(
        self: LCMEngine, messages: List[Dict[str, Any]], replay_messages: List[Dict[str, Any]],
        known: dict[str, Known],
    ) -> int:
        """The ingest cursor of a resume the ids decide: the first row to store."""
        cursor = min(self._rows_missed_by_text(messages, range(len(messages)), known), default=len(messages))
        self._count_changed_texts(messages, replay_messages, list(range(cursor)), known)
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
        """A resume, in every mode: stored rows from before the ids get theirs. A row that is not proven keeps no id,
        and is listed under ``host_uid_unproven:<session>`` in ``metadata`` so it is tried once; a try that failed
        does not count. ``bind_stored.py`` does the same outside a turn for the sessions this leaves out."""
        with self._comparison_guard("binding"):
            if not text_start or not has_unbound_rows(self._store, self._session_id):
                return
            live = self._live_rows(messages, text_start)
            # A merged row is left to ``bind_stored.py``: a resume gives a stored row one id.
            live = replace(live, wanted={idx: own for idx, own in live.wanted.items() if len(own) == 1})
            # A session is tried once, also over restarts: only ids that no earlier try left unproven start another.
            if set(self._store.read_metadata_json(_unproven_key(self._session_id)) or []).issuperset(
                    own for own, in live.wanted.values()):
                return
            if (rows_after := self._count_rows_after_frontier()) > _BIND_ROWS:
                if first_time(self._store, "too long to bind", self._session_id):
                    logger.info("LCM did not bind stored rows, too many: session=%s rows=%d", self._session_id, rows_after)
                return
            self._write_binding(live, self._proven_rows(live, compared, text_start), _BIND_BUSY_MS)

    def _count_rows_after_frontier(self: LCMEngine) -> int:
        rows, = _connection(self._store).execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ? AND store_id > ?",
            (self._session_id, self._last_compacted_store_id)).fetchone()
        return rows

    def _live_rows(self: LCMEngine, messages: List[Dict[str, Any]], text_start: int) -> LiveRows:
        """The rows of a resume as the binding sees them. Text says that ``messages`` up to ``text_start`` are stored."""
        uids = {idx: own for idx, msg in enumerate(messages) if (own := uids_of(msg))}
        found = known(self._store, self._session_id, [uid for own in uids.values() for uid in own])
        rows = [idx for idx, msg in enumerate(messages) if not self._is_left_out_of_the_store(msg, found)]
        wanted = {idx: uids[idx] for idx in rows if idx < text_start and idx in uids and uids[idx][0] not in found}
        return LiveRows(uids, found, rows, wanted)

    def _proven_rows(
        self: LCMEngine, live: LiveRows, compared: List[Dict[str, Any]], text_start: int
    ) -> list[tuple[int, tuple[str, ...]]]:
        """The stored row of each wanted live row that ``proven_pairs`` can place, with the ids of the live row.
        ``compared`` are the live rows as the text matcher read them."""
        uids, found = live.uids, live.found
        # Two ends of one list, the longer is used: a live row may be any row that no summary has replaced yet, and
        # a second copy of its text that is not looked at would make the first look like the only one.
        stored = max(self._store.get_session_tail(self._session_id, limit=max(len(compared) * 4, 64)),
                     self._stored_rows_after_frontier(), key=len)
        place = {row["store_id"]: at for at, row in enumerate(stored)}
        before = stored[0]["store_id"] - 1 if stored else 0
        owner = stored_ids(self._store, self._session_id, before)
        copies = _copies(self._store, self._session_id, owner, before)
        kept = {idx: place[same[0]] for idx in live.rows
                if len(same := copies.get(_own_and_merged(uids.get(idx, ())), ())) == 1 and same[0] in place}
        # From ``text_start`` on, only a row known by id is stored. Another one may repeat an older row's text, and
        # would then prove a wrong place for the rows before it.
        rows = [idx for idx in live.rows if idx < text_start or idx in kept]
        strip = self._strip_inline_persisted_output_metadata
        with self._replay_identity_memo_scope():
            host_texts = [strip(self._message_replay_identity(compared[idx])) for idx in rows]
            stored_texts = [strip(self._message_replay_identity(row, stored_row=True)) for row in stored]
        host_stamps, stored_stamps = ([self._user_row_stamp(text[1]) if text[0] == "user" else "" for text in texts]
                                      for texts in (host_texts, stored_texts))

        def alike(at: int, pos: int) -> bool:
            own, owned_by = uids.get(rows[at]), owner.get(stored[pos]["store_id"])
            if own and own[0] != owned_by and (owned_by or own[0] in found):
                return False  # one of the two has an id, and not the other's
            host, text = host_texts[at], stored_texts[pos]
            if host == text or not host[0] == text[0] == "user":
                return host == text
            sent, saved = host_stamps[at], stored_stamps[pos]  # first ``_user_row_stamps_differ``: it is cheap here
            return not (sent and saved and sent != saved) and self._user_row_rerenders_stored(host[1], text[1])

        def key(text: tuple[Any, ...]) -> Hashable:
            # The whole text: thousands of rows can share their first paragraph, as every typed /skill command does.
            return self._user_row_lookup_key(text[1]) if text[0] == "user" else text

        fixed = {at: kept[idx] for at, idx in enumerate(rows) if idx in kept}
        pairs = proven_pairs([*map(key, host_texts)], [*map(key, stored_texts)], fixed, alike)
        return [(stored[pos]["store_id"], live.wanted[rows[at]]) for at, pos in sorted(pairs.items())
                if rows[at] in live.wanted]

    def _write_binding(self: LCMEngine, live: LiveRows, pairs: list[tuple[int, tuple[str, ...]]],
                       busy_ms: int | None = None) -> int:
        """Bind ``pairs`` and list the wanted ids that no stored row has now."""
        bound = bind(self._store, self._session_id, [(store_id, *own) for store_id, own in pairs], busy_ms)
        wanted = {own[0] for own in live.wanted.values()}
        if unproven := sorted(wanted.difference(stored_ids(self._store, self._session_id).values())):
            with _own_transaction(self._store, busy_ms):
                self._store.write_metadata_json([_unproven_key(self._session_id)], json.dumps(unproven))
        logger.info("LCM bound stored rows to host ids: session=%s bound=%d unproven=%d",
                    self._session_id, bound, len(wanted) - bound)
        return bound

    def _put_results_over_notes(
        self: LCMEngine, messages: List[Dict[str, Any]], replay_messages: List[Dict[str, Any]],
        hits: Mapping[int, Optional[Known]], stored: dict[int, Dict[str, Any]],
    ) -> None:
        """``uid``: the first text of an id stays, unless it is the host's note that a result is missing and the host
        has the result now. By id the message is stored, so nothing else would ever save the result. What the host
        leaves in place of a result it cleared is not one, and neither is the preview of one it saved to a file, unless
        the file is read here: either would stay for good. ``stored`` gets the new text, so a second row with the id
        finds no note."""
        if self._config.replay_identity != "uid":
            return
        for idx, hit in hits.items():
            old, new = stored.get(hit.store_id) if hit else None, replay_messages[idx]
            if (not hit or not old or not old["role"] == new.get("role") == "tool"
                    or old["content"] not in _NOTES
                    or (text := normalize_content_value(new.get("content")) or "") in _NOTES
                    or not _is_demotable_text(text, 0) or _is_summary_of_call(text, new.get("tool_call_id"), messages)
                    or self._is_ignored_row(messages[idx])):
                continue
            # The file behind a marker is found by the marker as the host wrote it, before redaction; an insert does
            # the same.
            if _is_hermes_persisted_output_marker(sent := normalize_content_value(messages[idx].get("content"))):
                new = {**new, "content": sent}  # sidecar-exempt: a copy for the store, never replayed
            elif _is_preview(messages[idx].get("content")):
                continue
            kept = protect_message_for_ingest(new, config=self._config, hermes_home=self._hermes_home,
                                              session_id=str(old["session_id"]))
            result = normalize_content_value(kept.get("content")) or ""
            if _is_preview(result):
                continue
            if self._store.gc_externalized_tool_result(
                hit.store_id, result,
                before_commit=lambda conn, store_id: self._archive_chunks_for_messages([store_id], connection=conn),
            ):
                stored[hit.store_id] = {**old, "content": result}  # sidecar-exempt: LCM store row, it has no sidecar column

    def _payloads_from(self: LCMEngine, scan_start: int, count: int) -> int:
        """The first of ``count`` rows whose broken output an ingest saves to a file of its own."""
        return scan_start

    def _store_id_map_by_host_uid(self: LCMEngine, messages: List[Dict[str, Any]]) -> RowMap:
        """The rows found by id, and the rows the ids cannot decide: without an id, with an id that is on two rows of
        the list, stored only with other rows merged in, or unknown while old rows without an id may hold it."""
        frontier = self._last_compacted_store_id
        owner = stored_ids(self._store, self._session_id, frontier)
        copies, stored = _copies(self._store, self._session_id, owner, frontier), set(owner.values())
        uids = {id(msg): uids_of(msg) for msg in messages}
        uses = Counter(own[0] for own in uids.values() if own)
        chosen = _copy_of_each({at: same for at, msg in enumerate(messages) if (own := uids[id(msg)])
                                and uses[own[0]] == 1 and (same := copies.get(_own_and_merged(own)))}, frontier)
        by_id = {id(messages[at]): place for at, place in chosen.items()}
        rest = {id(msg): uids[id(msg)] for msg in messages
                if id(msg) not in by_id and not self._is_emitted_row(msg) and not is_projected_orphan(msg)}
        unknown_may_be_old = (
            bool(rest) and has_unbound_rows(self._store, self._session_id)
            and self._may_hold_unbound_rows([by_id.get(id(msg)) for msg in messages]))
        places = [*_in_order(chosen).items()]
        spans = pairwise([(-1, frontier), *places, (len(messages), math.inf)])
        between = {id(msg): (int(p), q) for (i, p), (j, q) in spans for msg in messages[i + 1:j]}
        undecided = {at: Undecided(own[0] if own else None, *between[at]) for at, own in rest.items()
                     if not own or uses[own[0]] > 1 or own[0] in stored or unknown_may_be_old}
        return RowMap(by_id, undecided, owner)

    def _log_row_map_differences(self: LCMEngine, messages: List[Dict[str, Any]], by_text: dict[int, int]) -> None:
        """``shadow``: log once each message the ids map to another stored row than its text does. A message the ids
        cannot decide goes by text in ``uid`` too."""
        rows = self._store_id_map_by_host_uid(messages)
        for msg in messages:
            today, found = by_text.get(id(msg)), rows.by_id.get(id(msg))
            uids = uids_of(msg)
            if today == found or not uids or id(msg) in rows.undecided:
                continue
            if first_time(self._store, "map", self._session_id, uids[0]):
                logger.info("record_mismatch name=lcm_store_id_map key=%s session=%s today=%s by_id=%s role=%s",
                            uids[0], self._session_id, today, found, msg.get("role"))
