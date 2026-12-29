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


def creation_kind(conn: sqlite3.Connection, delegation_unit: bool, board: Optional[str], door: bool) -> str:
    """The kind ``create_task`` stores. ``delegation_unit``: delegate_task's launcher says that it makes a unit,
    whatever its board is called now; the board a caller names never says it. The internal board's own file holds
    units only (its insert trigger says the same for older code).

    ``door``: a person or an agent creates the card (``hermes kanban create``, ``kanban_create``). Refused on the
    internal board, and where the caller names it (``board``, else the board the verb is scoped to) as the alias
    of a renamed one: the unit runner needs a delegation record that such a card does not have, and the wake
    sweeps skip that board, so an ordinary card there would end without anybody hearing of it."""
    from hermes_cli import kanban_db as kb

    if delegation_unit:
        return "delegation_unit"
    here = conn_is_delegations(conn)
    if door and (here or is_delegations_board(board or kb.get_current_board())):
        raise ValueError(f"the {DELEGATIONS_BOARD!r} board is internal: only delegate_task puts work on it; "
                         "create the card on another board")
    return "delegation_unit" if here else "card"


def unit_evidence(row: str = "") -> str:
    """SQL, true for a row that delegate_task's launcher wrote: one line of the body is the whole JSON record of
    ``tools.async_delegation_kanban.card_body`` (what the unit runner reads its record by) and names the
    attempt that is the row's own idempotency key. A card that only quotes a unit's body has another key, and
    a record cut short is no record. SQL, because older code runs it too, through the insert trigger.
    ``row``: a prefix, ``NEW.`` in a trigger."""
    start = (f"instr(char(10) || {row}body, char(10) || '{{\"attempt_id\": \"' || {row}idempotency_key || "
             "'\", \"delegation_id\": \"')")
    rest = f"substr({row}body, {start})"
    line = f"substr({rest}, 1, instr({rest} || char(10), char(10)) - 1)"
    return (f"CASE WHEN {start} > 0 AND json_valid({line}) THEN json_extract({line}, '$.attempt_id') = "
            f"{row}idempotency_key AND json_extract({line}, '$.delegation_id') > '' "
            f"AND ifnull(json_extract({line}, '$.profile_home'), '') > '' ELSE 0 END")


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
