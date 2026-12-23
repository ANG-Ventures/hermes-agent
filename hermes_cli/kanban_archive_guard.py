"""Archiving a card must not silently release the cards that wait on it (t_6b639ece).

An ``archived`` parent satisfies a gating edge exactly like a ``done`` one, so archiving an UNFINISHED card
promoted its children at once, even when the archived card itself was still waiting on open work (2026-12-22:
two children of a dropped step went ``ready`` ahead of its open predecessor). ``archive_task`` therefore refuses
while a card waits on the target, unless the caller says what happens to it: ``release_children`` (they no
longer wait) or ``reparent`` (they wait on that open card instead).
"""
from __future__ import annotations

import sqlite3
from typing import Iterable, Optional

_CLOSED = ("done", "archived")


class WaitingChildrenError(ValueError):
    """Archive refused: open cards wait on the target. A ValueError, so the dashboard answers 409."""


def waiting_children(conn: sqlite3.Connection, task_id: str) -> list[sqlite3.Row]:
    """``(id, status, title, kind)`` of every card a gating edge from the unfinished ``task_id`` still holds."""
    from hermes_cli import kanban_db as kb

    return conn.execute(
        "SELECT c.id, c.status, c.title, COALESCE(l.kind, ?) AS kind FROM task_links l "
        "JOIN tasks c ON c.id = l.child_id JOIN tasks p ON p.id = l.parent_id "
        "WHERE l.parent_id = ? AND COALESCE(l.kind, ?) IN (?, ?) "
        "AND p.status NOT IN ('done', 'archived') "
        "AND c.status NOT IN ('done', 'archived', 'running', 'review') ORDER BY c.id",
        (kb.DEFAULT_LINK_KIND, task_id, kb.DEFAULT_LINK_KIND, *kb.GATING_LINK_KINDS),
    ).fetchall()


def reparent_children(conn: sqlite3.Connection, task_id: str, new_parent: str) -> None:
    """Make every waiting child of ``task_id`` wait on ``new_parent`` too, with the same edge kind."""
    from hermes_cli import kanban_db as kb

    target = kb.get_task(conn, new_parent)
    if target is None or target.status in _CLOSED or new_parent == task_id:
        state = "unknown" if target is None else target.status
        raise WaitingChildrenError(
            f"--reparent {new_parent} ({state}) would hold nothing; name another card that is still open")
    for child in waiting_children(conn, task_id):
        kb.link_tasks(conn, new_parent, child["id"], kind=child["kind"])


def refuse_if_waiting(conn: sqlite3.Connection, task_id: str, reparent: Optional[str] = None) -> None:
    """Raise :class:`WaitingChildrenError` naming each child the archive would release. Runs in its write txn."""
    from hermes_cli import kanban_db as kb

    held = [c for c in waiting_children(conn, task_id)
            if not (reparent and (reparent, c["kind"]) in kb.parent_links(conn, c["id"]))]
    if not held:
        return
    names = "; ".join(f"{c['id']} [{c['status']}] {c['title']}" for c in held)
    open_parents = [pid for pid, _ in kb.unsatisfied_parents(conn, task_id)]
    hint = f"--reparent {open_parents[0]}" if open_parents else "--reparent <open card>"
    raise WaitingChildrenError(
        f"{len(held)} card(s) wait on it and would stop waiting: {names}. "
        f"Use {hint} to make them wait on that card instead, or --release-children to let them go")


def children_first(conn: sqlite3.Connection, task_ids: Iterable[str]) -> list[str]:
    """``task_ids`` ordered so a card comes after its descendants in the list: a whole chain archives cleanly."""
    from hermes_cli import kanban_db as kb

    wanted, order = list(dict.fromkeys(task_ids)), []

    def visit(tid: str) -> None:
        if tid in order:
            return
        for child in kb.child_ids(conn, tid):
            if child in wanted:
                visit(child)
        order.append(tid)

    for tid in wanted:
        visit(tid)
    return order
