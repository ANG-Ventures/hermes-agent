"""The internal ``delegations`` board (option C, docs/dev/delegate-background-on-kanban-runtime.md §6).

A background unit's immutable card_kind selects these rules, never the current board
name or board.json (a writable file must not switch a runner or respawn policy, RD-9):

* K1 the worker argv is the delegation-unit runner (``kanban_db_dispatch._default_spawn``);
* K2 a run that ends without its own terminal call parks the card ``blocked``, never ``ready``
  (no automatic re-run, I3, Ace 2026-10-21 Q1 = a);
* K4 its running cards are not counted against kanban capacity (Q2 = a);
* K5 ``create_task`` skips the same-incident overlap gate;
* K6 ``create_task`` skips mint checks (ruling-citation lint; per-creator cap retired): the card is the
  container of a delegate_task call already made, not a minted work item (t_49e02567).
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional

DELEGATIONS_BOARD = "delegations"

#: Status a delegations card takes where another board's card would be requeued.
PARKED_STATUS = "blocked"


def is_delegations_board(board: Optional[str]) -> bool:
    """``board`` names the delegations board (slug compare, after normalization)."""
    if not board:
        return False
    from hermes_cli import kanban_db as _kb

    try:
        return _kb._normalize_board_slug(board) == DELEGATIONS_BOARD
    except Exception:
        return False


def conn_is_delegations(conn: sqlite3.Connection) -> bool:
    """*conn* is open on the delegations board's DB file (the file decides, not the caller)."""
    from hermes_cli import kanban_db as _kb

    return _kb.board_for_conn(conn) == DELEGATIONS_BOARD


def creation_kind(conn, board):
    """An explicit delegation request must resolve to the connected file, even after import."""
    from hermes_cli import kanban_db as kb

    if conn_is_delegations(conn) or (is_delegations_board(board) and kb._conn_is_board(conn, DELEGATIONS_BOARD)):
        return "delegation_unit"
    return "card"


@dataclass(frozen=True)
class WorkPolicy:
    unit_runner: bool
    retry: bool
    counts_capacity: bool
    check_overlap: bool
    check_mint: bool

    def requeue_status(self, retry_status: str) -> str:
        return retry_status if self.retry else PARKED_STATUS


_CARD = WorkPolicy(unit_runner=False, retry=True, counts_capacity=True, check_overlap=True, check_mint=True)
_UNIT = WorkPolicy(unit_runner=True, retry=False, counts_capacity=False, check_overlap=False, check_mint=False)


def work_policy(task) -> WorkPolicy:
    """Accept a Task or a projected task row. Only a positive kind selects the unit runner."""
    kind = task["card_kind"] if isinstance(task, (sqlite3.Row, dict)) else getattr(task, "card_kind", None)
    return _UNIT if kind == "delegation_unit" else _CARD


def stored_policy(conn: sqlite3.Connection, task_id: str) -> WorkPolicy:
    from hermes_cli import kanban_db as kb

    return work_policy(kb.get_task(conn, task_id))


def running_capacity(rows, gone):
    total, units = 0, set()
    for row in rows:
        if not work_policy(row).counts_capacity:
            units.add(row["id"])
        elif row["active"] and row["id"] not in gone:
            total += 1
    return total, units


def park_event(conn: sqlite3.Connection, task_id: str, *, outcome: str,
               retry_status: str, run_id: Optional[int] = None) -> None:
    """The ``blocked`` event that makes a K2 park sticky (``recompute_ready`` never promotes it).

    Call inside the caller's write txn, right after the UPDATE that set ``blocked``. The original
    outcome rides the payload so the board says why the unit stopped.
    """
    from hermes_cli import kanban_db as _kb

    board = _kb.board_for_conn(conn)
    _kb._append_event(conn, task_id, "blocked", {
        "reason": f"{board} board: run ended ({outcome}); no automatic re-run",
        "outcome": outcome,
        "source_status": retry_status,
        "board": board,
        "auto": True,
    }, run_id=run_id)
