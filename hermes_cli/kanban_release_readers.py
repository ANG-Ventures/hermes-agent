"""Landing gates and legacy creation-hold release recovery."""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_records as _krec, record_switch

_log = logging.getLogger(__name__)


# A connection keeps its answer this long. No dispatcher tick is shorter (kanban.dispatch_interval_seconds, floor 1 s),
# so a connection that never ticks (linear-watch holds one for days) follows a flipped switch within a tick too.
_LANDING_AGE_S = 1.0


def _landing_mode(conn, *, refresh=False) -> str:
    # Read batches start at connection open or recompute_ready. A write_txn
    # has its own clock: never reuse a pre-lock decision for the locked recheck.
    in_txn = conn is not None and conn.in_transaction
    batch = getattr(conn, "txn_clock", None) if in_txn else conn
    cached, read_at = getattr(batch, "_landing_mode", ("off", None))
    now = time.monotonic()
    # One transaction keeps one answer, however long it runs.
    if not refresh and read_at is not None and (in_txn or now - read_at < _LANDING_AGE_S):
        return cached
    mode = record_switch.mode("landing")
    if hasattr(batch, "__dict__"):
        vars(batch)["_landing_mode"] = (mode, now)
    return mode


def _landing_on(conn, *, refresh=False) -> bool:
    return _landing_mode(conn, refresh=refresh) == "on"


# {connection: can the releases not be read} of the tick this context runs; None outside one.
_TICK: ContextVar[Optional[dict]] = ContextVar("kanban_release_tick", default=None)


@contextmanager
def release_tick():
    """One dispatcher tick, or one ``recompute_ready`` outside of it. While ``task_link_releases`` cannot be read, every
    after-merge edge counts as not released in here, so only the cards behind one are held. Outside, a reader raises."""
    if _TICK.get() is not None:
        yield
        return
    token = _TICK.set({})
    try:
        yield
    finally:
        _TICK.reset(token)


def releases_unreadable(conn) -> bool:
    """True inside a tick that cannot read the releases. Asked once per tick, and logged then."""
    seen = _TICK.get()
    if seen is None or conn is None or not _landing_on(conn):
        return False
    if conn not in seen:
        error = None
        try:   # every row, through the index the gates use: one damaged page of either is found here
            conn.execute("SELECT max(released_why) FROM main.task_link_releases "
                         "INDEXED BY sqlite_autoindex_task_link_releases_1 WHERE parent_id >= ''").fetchone()
        except sqlite3.Error as exc:
            error = exc
            if not any(seen.values()):
                _log.error("kanban tick: the after-merge releases cannot be read; the cards behind such an edge stay "
                           "held (%s: %s)", type(exc).__name__, exc)
        seen[conn] = error is not None
    return seen[conn]


def unreleased_sql(conn=None, *, home: Optional[Path] = None) -> str:
    """Additional gate predicate for task_links AS l. Keep raw links for provenance and placement.
    ``home``: the root that owns ``conn``'s board, when it is not this process's own."""
    if not (_landing_on(conn) if home is None else record_switch.mode("landing", home=home) == "on") or (
            home is None and releases_unreadable(conn)):
        return ""
    return (" AND (l.kind IS NOT 'after-merge' OR NOT EXISTS (SELECT 1 FROM task_link_releases r "
            "WHERE r.parent_id=l.parent_id AND r.child_id=l.child_id AND r.released_why NOT LIKE 'shadow:%'))")


def _legacy_hold_releases(conn):
    from hermes_cli.kanban_db import _latest_block_source

    # Off/shadow rewrote released edges to provenance. Only migrate an extant
    # pair whose last link operation was the release (ids break same-second ties).
    # A link Linear wrote is not one: it lays ``blocks`` over the edge and gives the old kind back.
    rows = conn.execute("""
        SELECT l.parent_id, l.child_id, e.created_at FROM tasks t
        CROSS JOIN task_links l ON l.child_id=t.id
        JOIN task_events e ON e.id=(
            SELECT x.id FROM task_events x WHERE x.task_id=l.child_id
              AND x.kind IN ('linked','unlinked','after_merge_released')
              AND NOT (x.kind='linked' AND COALESCE(x.actor_profile,'') LIKE 'linear:%')
              AND CASE WHEN json_valid(x.payload) THEN json_extract(x.payload,'$.parent') END=l.parent_id
            ORDER BY x.id DESC LIMIT 1)
        WHERE t.status='blocked' AND l.kind='derived-from' AND e.kind='after_merge_released'
    """).fetchall()
    return [row for row in rows if _latest_block_source(conn, row[1]) == "initial_status"]


def _restore_legacy_hold_releases(conn):
    from hermes_cli.kanban_db import write_txn

    if not _landing_on(conn) or releases_unreadable(conn) or not _legacy_hold_releases(conn):
        return
    with write_txn(conn):
        if not _landing_on(conn):
            return
        for parent, child, at in _legacy_hold_releases(conn):
            conn.execute("INSERT OR REPLACE INTO task_link_releases(parent_id,child_id,released_at,released_why) "
                         "VALUES (?,?,?,'legacy')",
                         (parent, child, at))
            conn.execute("UPDATE task_links SET kind='after-merge' WHERE parent_id=? AND child_id=?",
                         (parent, child))


def _creation_dependency_released(conn: sqlite3.Connection, task_id: str) -> bool:
    """Only an extant after-merge link with a real release can lift a creation hold."""
    from hermes_cli.kanban_db import _log

    mode = _landing_mode(conn)
    if releases_unreadable(conn):
        return False
    if mode != "off":
        try:
            released = conn.execute(
                "SELECT 1 FROM task_links l JOIN task_link_releases r USING(parent_id,child_id) "
                "WHERE l.child_id=? AND l.kind='after-merge' AND substr(r.released_why,1,7) != 'shadow:' LIMIT 1",
                (task_id,),
            ).fetchone() is not None
            if mode == "on":
                return released
        except sqlite3.Error as exc:
            if mode == "on":
                raise
            _krec.failed("landing", exc)
            released = None
    else:
        released = None
    legacy = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'after_merge_released' LIMIT 1",
        (task_id,),
    ).fetchone() is not None
    if released is not None and released != legacy:
        _log.warning("records.landing shadow: after-merge release differs for %s", task_id)
    return legacy
