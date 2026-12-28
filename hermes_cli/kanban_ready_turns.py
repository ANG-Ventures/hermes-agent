"""The ready lane's turns: a card is decided with the board's dispatch lock handed back, and started under it (t_64d384ee).

Deciding reads profiles, models, PR state and file overlap, 7.5 s per start on the Studio on 2026-12-27, and none of it
needs the lock. Booking a host slot and claiming the card do. So a turn reads :func:`card_facts`, decides, and in
:meth:`ReadyTurns.settle` takes the lock and asks whether what it read still stands. A card is never started on facts that moved:

* it is no longer ready, or somebody claimed it: its turn is over;
* a column its route was chosen from moved (body, skills, origin, priority ...): the next tick routes it again;
* anything else moved, or another run started on this board (an admit, a second dispatcher: the caps, the PR owner and
  the file overlap were judged without it), or this tick's budget shrank: the same card has its turn again at once, and
  that one is decided with the lock held from start to claim.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from typing import Any, Optional

from hermes_cli import kanban_db as _kb

_log = logging.getLogger(__name__)

_FACTS_SQL = (
    "SELECT t.*, (SELECT MAX(id) FROM task_runs) AS _board_run, "
    # The dispatcher's own comments: this turn itself may have written them.
    "(SELECT MAX(id) FROM task_comments WHERE task_id = t.id "
    "AND author NOT IN ('dispatcher', 'kanban-dispatcher')) AS _comment "
    "FROM tasks t WHERE t.id = ?"
)

# Routed columns a gate of the turn itself may write: the default assignee, and a reaped or handed-over workspace it makes
# good. They cost a second turn, which starts the card in this tick as before.
_OWN_WRITES = frozenset({"assignee", "workspace_kind", "workspace_path", "branch_name"})


def card_facts(conn: sqlite3.Connection, task_id: str) -> Optional[dict[str, Any]]:
    """The card's row, its newest comment and the board's newest run; None for a card that is gone."""
    row = conn.execute(_FACTS_SQL, (task_id,)).fetchone()
    return dict(row) if row is not None else None


class ReadyTurns:
    """Iterates ``(index, row)`` over the routed ready rows. ``active``: each turn starts with the lock handed back
    (``release``) and :meth:`settle` takes it again (``hold``); otherwise the caller holds the lock throughout (``kanban
    admit``, ``narrow_lock: false``) and a turn is one plain pass. ``budget``: what is left to this tick, now."""

    def __init__(self, conn: sqlite3.Connection, rows: list, *, active: bool, release: Callable[[], None],
                 hold: Callable[[], None], budget: Callable[[], Any]) -> None:
        self._conn, self._rows, self._active = conn, rows, active
        self._release, self._hold, self._budget = release, hold, budget
        self._read: Any = None                          # (facts, budget) of a turn decided without the lock
        self._again: Optional[dict[str, Any]] = None    # the row as it is now, for the same card's second turn

    def __iter__(self) -> Iterator[tuple[int, Any]]:
        for index, row in enumerate(self._rows):
            if self._active:
                self._release()
                self._read = card_facts(self._conn, row["id"]), self._budget()
            yield index, row
            if self._again is not None:
                row, self._again, self._read = self._again, None, None
                yield index, row

    def settle(self, row: Any) -> bool:
        """Take the lock; whether the card may start on what this turn read."""
        if self._read is None:
            return True         # held since before the first read
        self._hold()
        now = card_facts(self._conn, row["id"])
        if now is None or now["status"] != "ready" or now["claim_lock"] is not None:
            _log.info("kanban dispatch: %s left ready while it was decided; not started", row["id"])
            return False
        if any(now[k] != row[k] for k in row.keys() if k not in _OWN_WRITES):
            _log.info("kanban dispatch: %s was edited after it was routed; the next tick routes it again", row["id"])
            return False
        if (now, self._budget()) != self._read:
            self._again = now
            return False
        return True


def claim_refusal(exc: RuntimeError) -> str:
    """What a claim refused by the linear door is booked as; any other error is raised again."""
    code = str(getattr(exc, "code", ""))
    if not code.startswith("linear_"):
        raise exc
    detail = getattr(exc, "detail", "")
    return f"{code} ({detail})" if detail else code


def note_lane_route(conn: sqlite3.Connection, claimed: Any, source: Optional[str]) -> None:
    """Record the lane-override route on the run (in-memory only on the
    card) so a rate-limited close is charged to the pool that served it."""
    if source is None or not claimed.provider_override:
        return
    with _kb.write_txn(conn):
        _kb._append_event(conn, claimed.id, "dispatch_lane_route", {
            "provider": claimed.provider_override, "model": claimed.model_override,
        }, run_id=claimed.current_run_id)


def fallback_route_source(source, selection):
    """The route source of a start that took a fallback, for its spawn line."""
    if selection[1].get("reason") == "pool_shed":
        return (f"pool-shed({source}; {selection[1]['pool']} eligible "
                f"{selection[1]['eligible']}, priority <= {selection[1]['max_priority']})")
    skipped = selection[1].get("fallback_skipped")
    if not skipped:
        return f"dispatch-fallback(capped {source})"
    return (f"dispatch-fallback(capped {source}; "
            f"skipped {_kb._format_skipped_rungs(skipped)})")
