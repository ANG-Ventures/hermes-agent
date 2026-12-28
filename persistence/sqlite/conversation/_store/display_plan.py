"""A compaction's display re-fold, worked out before the write lock is taken (t_f50434a9).

``_reconcile_display_orders`` lists and folds every row of the session, so running it inside ``archive_and_compact``
held the store's write lock for as long as the history is long. Rows only influence each other in that fold through
a shared identity, uid or slot. Grouped by those keys, a group with no live row is untouched by the compaction and is
folded here, from one read snapshot. The transaction folds the rest: the groups with a live row, and the rows
inserted since (its own, and concurrent appends).

Invariant: the display columns end up exactly as a full re-fold inside the transaction would write them. A plan
that :func:`plan_is_current` cannot vouch for is dropped for that full re-fold.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Iterator, Optional

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import (
    _fold_display_orders, _key_display_rows, _multiple_live_uids, _reconcile_display_orders, _write_display_columns,
)
from persistence.sqlite.conversation._store.messages_sql import _DISPLAY_FOLD_COLUMNS, _DISPLAY_FOLD_ROWS, logger
from persistence.sqlite.conversation._store.packed_read import _list_display_rows
from persistence.sqlite.conversation._store.sql_common import _id_chunks, _in_one_read, _placeholders


@dataclass(frozen=True)
class DisplayPlan:
    marker: tuple[Any, ...]
    max_id: int
    keyed: dict[int, tuple[bytes, tuple[str, ...]]]  # row id -> (identity, the uids it restates)
    groups: list[list[int]]  # row ids that can influence each other
    group_of: dict[Any, int]  # identity | uid | slot -> index in groups
    live: frozenset[int]  # the groups holding a live row
    settled: list[tuple[tuple[Any, bytes, int], tuple[Any, Any]]]  # (write, the columns it replaces), other rows
    removed: frozenset[int]  # removed steers: in no group
    linked: list[int]  # archived rows holding a forward display link (snapshot_display_links)


def _marker(conn, session_id: str, max_id: int) -> tuple[Any, ...]:
    """What any write that can change an existing row's part in the fold moves; an append does not move it.

    ``transcript_revision`` is bumped by trigger on every payload or display-metadata UPDATE, the undo counters by
    every rewind and redo (one can flip only ``compacted``), the live ids by every other visibility change and
    partial delete, the first id by a whole-session delete."""
    session = conn.execute(
        "SELECT transcript_revision, rewind_count, redo_count FROM sessions WHERE id = ?", (session_id,)).fetchone()
    first = conn.execute("SELECT MIN(id) FROM messages WHERE session_id = ?", (session_id,)).fetchone()[0]
    # +id: the live rows through their own index, not a walk over the archived ones.
    live = tuple(row[0] for row in conn.execute(
        "SELECT id FROM messages WHERE session_id = ? AND active = 1 AND +id <= ? ORDER BY +id", (session_id, max_id)))
    return (None if session is None else tuple(session)), first, live


def _fold_keys(row, identity: bytes, restated: tuple[str, ...]) -> Iterator[Any]:
    """Everything the fold, or the visibility trigger before it, can relate *row* to another row by: identities
    (bytes), uids (str) and slots (int), which never compare equal across kinds."""
    yield identity
    yield row["id"]
    for key in (row["display_identity"], row["display_order"], row["message_uid"], *restated):
        if key is not None and key != "":
            yield key


def _group(listing: list[Any], keyed: dict) -> tuple[list[list[int]], dict[Any, int]]:
    parent: dict[Any, Any] = {}

    def root(key):
        while (up := parent.setdefault(key, key)) != key:
            parent[key] = key = parent[up]
        return key

    for row in listing:
        for key in _fold_keys(row, *keyed[row["id"]]):
            parent[root(key)] = root(row["id"])
    index: dict[Any, int] = {}
    group_of = {key: index.setdefault(root(key), len(index)) for key in list(parent)}
    groups: list[list[int]] = [[] for _ in index]
    for row in listing:
        groups[group_of[row["id"]]].append(row["id"])
    return groups, group_of


def plan_display_orders(holder: StoreHolder, session_id: str,
                        prescan: dict[int, tuple[bytes, bytes]]) -> Optional[DisplayPlan]:
    """The plan for *session_id*, or None when the transaction must re-fold everything itself."""
    def read(conn):
        listing = _list_display_rows(conn, session_id)
        max_id = listing[-1]["id"] if listing else 0
        return listing, _key_display_rows(holder, conn, listing, prescan), max_id, _marker(conn, session_id, max_id)

    try:
        listing, keyed, max_id, marker = _in_one_read(holder, read)
    except sqlite3.Error as exc:
        logger.debug("display plan for %s not built: %s", session_id, exc)
        return None
    # A removed steer only gets its identity again: it takes no slot, so it relates to no other row.
    shown = [row for row in listing if row["active"] or row["compacted"]]
    if any(row["message_uid"] is None for row in shown):
        return None  # the uid backfill of an old store moves no marker
    groups, group_of = _group(shown, keyed)
    live = frozenset(group_of[row["id"]] for row in shown if row["active"])
    # A removed row's id can be another group's slot, so it is told apart by its flags, never by group_of.
    archived = [row for row in listing
                if not (row["active"] or row["compacted"]) or group_of[row["id"]] not in live]
    before = {row["id"]: (row["display_order"], row["display_identity"]) for row in archived}
    return DisplayPlan(
        marker=marker, max_id=max_id, keyed=keyed, groups=groups, group_of=group_of, live=live,
        settled=[(write, before[write[2]]) for write in _fold_display_orders(archived, keyed, set())],
        removed=frozenset(row["id"] for row in listing if not (row["active"] or row["compacted"])),
        linked=[row["id"] for row in shown if not row["active"] and (row["display_order"] or 0) > row["id"]])


def plan_is_current(conn, session_id: str, plan: DisplayPlan) -> bool:
    """Whether the rows *plan* read still take the part in the fold it gave them. Ask before the transaction
    changes any row. The settled rows are compared too: a racing ``_ensure_display_order`` moves no marker."""
    if _marker(conn, session_id, plan.max_id) != plan.marker:
        return False
    expected = {write[2]: before for write, before in plan.settled}
    stored = {row[0]: (row[1], row[2]) for chunk in _id_chunks(expected) for row in conn.execute(
        f"SELECT id, display_order, display_identity FROM messages WHERE id IN ({_placeholders(chunk)})", chunk)}
    return stored == expected


def apply_display_plan(holder: StoreHolder, conn, session_id: str, plan: Optional[DisplayPlan],
                       prescan: Optional[dict[int, tuple[bytes, bytes]]]) -> None:
    """``_reconcile_display_orders`` after the compaction moved its rows, at the cost of the rows it moved."""
    if plan is None:
        _reconcile_display_orders(holder, conn, session_id, prescan)
        return
    added = _list_display_rows(conn, session_id, plan.max_id)
    added_keys = _key_display_rows(holder, conn, added, {})
    touched = set(plan.live)
    for row in added:
        if row["active"] or row["compacted"]:
            touched.update(plan.group_of[key] for key in _fold_keys(row, *added_keys[row["id"]]) if key in plan.group_of)
    ids = sorted(row_id for index in touched for row_id in plan.groups[index])
    listing = [row for chunk in _id_chunks(ids) for row in conn.execute(
        f"SELECT {_DISPLAY_FOLD_COLUMNS} FROM messages WHERE id IN ({_placeholders(chunk)}) AND {_DISPLAY_FOLD_ROWS} "
        "ORDER BY id", chunk)]
    updates = _fold_display_orders(
        listing + added, {**{row_id: plan.keyed[row_id] for row_id in ids}, **added_keys},
        _multiple_live_uids(conn, session_id))
    updates += [write for write, _before in plan.settled
                if write[2] in plan.removed or plan.group_of[write[2]] not in touched]
    _write_display_columns(conn, updates)
