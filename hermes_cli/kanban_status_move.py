"""The kanban dashboard's status moves: which verb a drag or a ``PATCH status`` runs, and the refusals.

Used by the dashboard (``plugins/kanban/dashboard/plugin_api.py``) and by a person's status move in Linear
(:mod:`hermes_cli.kanban_linear_moves`), so both follow the same rules. The allowed pairs are
``kanban_workflow.DEFAULT_WORKFLOW``; nothing here imports the web framework.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Optional

from hermes_cli import kanban_card_state, kanban_db, kanban_db_notify, kanban_event_status, kanban_studio_browser_pin
from hermes_cli.kanban_reopen_rows import bring_back_rows
from hermes_cli.kanban_workflow import ARCHIVED, DEFAULT_WORKFLOW

_REVIEW_EXIT_STATUSES = frozenset({"done", "blocked", "archived"})
_REVIEW_EXIT_REFUSAL = (
    "Claim review and request changes with a full coverage comment "
    "(POST /tasks/{id}/request-changes); direct review reopening is retired. "
    "An operator bounce without a review sends {\"operator\": \"<who: why>\"} "
    "to the same route"
)


def _review_exit_refused(current_status: Optional[str], new_status: Optional[str]) -> bool:
    return (
        current_status == "review"
        and new_status is not None
        and new_status != "review"
        and new_status not in _REVIEW_EXIT_STATUSES
    )


def _claimed_review_exit_refused(
    conn: sqlite3.Connection, task_id: str, new_status: Optional[str],
) -> bool:
    """A ``running`` card whose current run was claimed FROM ``review`` is a
    review in progress: moving it to todo/triage/scheduled would close the
    reviewer run without ``request_changes`` and hand unreviewed work back
    (FleetReview #999). ``ready`` is allowed -- it resumes to ``review``."""
    if new_status is None or new_status in ("ready", "running", "review"):
        return False
    if new_status in _REVIEW_EXIT_STATUSES:
        return False
    row = conn.execute(
        "SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    if row is None or row["status"] != "running" or row["current_run_id"] is None:
        return False
    return kanban_db._retry_status_for_run(
        conn, task_id, row["current_run_id"],
    ) == "review"


class _StatusRejected(Exception):
    """A status the dashboard may not set via this path; the message is user-facing."""


class MoveRefused(Exception):
    """The card cannot make this move now; the message is user-facing."""


_RUNNING_DIRECT_MSG = "Cannot set status to 'running' directly; use the dispatcher/claim path"


def _drag_to(conn, task_id: str, s: str) -> bool:
    """Drag-drop into ready/todo/triage: blocked/scheduled -> ready re-opens via ``unblock_task``;
    leaving ``review`` goes through ``reopen_review_task`` (stale-run recovery, parent re-gate,
    ``review_reopened`` event) instead of a raw write; ``triage`` needs no current-state query."""
    current = kanban_db.get_task(conn, task_id) if s != "triage" else None
    if s == "ready" and current and current.status in ("blocked", "scheduled"):
        return kanban_db.unblock_task(conn, task_id)
    # A review card never gets here (``_review_exit_refused`` runs first; ``_set_status_direct``
    # refuses it again inside its txn): leaving review is a verdict (POST /request-changes).
    return _set_status_direct(conn, task_id, s)


def _to_review(conn, task_id: str, p) -> bool:
    ok, _why = kanban_db.request_review(
        conn, task_id, summary=p.summary, metadata=p.metadata, reviewer=(p.assignee or None), force=True, with_reason=True)
    if not ok:    # the one refusal that names what to do about it
        kanban_studio_browser_pin.check_assign(conn, task_id, p.assignee)
    return ok


# Status verb dispatch shared by PATCH /tasks/{id} and POST /tasks/bulk: (conn, task_id,
# payload) -> ok. ``review`` uses request_review (never a block, so it can't trip unblock-loop
# detection) and ``done`` pass ``force=True``: a dashboard action is a human override of a live worker claim.
_STATUS_HANDLERS: dict[str, Any] = {
    "done": lambda conn, tid, p: kanban_db.complete_task(
        conn, tid, result=p.result, summary=p.summary, metadata=p.metadata, force=True),
    "blocked": lambda conn, tid, p: kanban_db.block_task(
        conn, tid, reason=getattr(p, "block_reason", None), kind="needs_input"),
    "scheduled": lambda conn, tid, p: kanban_db.schedule_task(
        conn, tid, reason=getattr(p, "block_reason", None), wake_at=p.wake_at),
    "review": _to_review,
    "ready": lambda conn, tid, p: _drag_to(conn, tid, "ready"),
    "todo": lambda conn, tid, p: _drag_to(conn, tid, "todo"),
    "triage": lambda conn, tid, p: _drag_to(conn, tid, "triage")}


def _apply_status(conn, task_id: str, s: str, p, unknown_detail: str) -> bool:
    """Dispatch a status verb; raises ``_StatusRejected`` (user-facing message)
    for ``running`` or an unknown status (``unknown_detail``)."""
    if s == "running":
        raise _StatusRejected(_RUNNING_DIRECT_MSG)
    handler = _STATUS_HANDLERS.get(s)
    if handler is None:
        raise _StatusRejected(unknown_detail)
    return handler(conn, task_id, p)


def _open_parent_refusal(conn, task_id: str, s: Optional[str]) -> Optional[str]:
    """complete_task/request_review return bare False for a dependency refusal too;
    for a refused ``done``/``review`` name the open parents instead of the generic text."""
    if s not in ("done", "review"):
        return None
    blockers = kanban_db.unsatisfied_parents(conn, task_id)
    if not blockers:
        return None
    detail = ", ".join(f"{pid} ({status})" for pid, status in blockers)
    return f"cannot move {task_id} to {s!r}: unsatisfied parent dependencies: {detail}; complete the parents first (done or archived)"


def move_conflict(conn, task_id: str, s: Optional[str]) -> str:
    """Why the card cannot move to ``s``, naming the parent(s) it waits on when that is the reason."""
    blockers = _parents_blocking_ready(conn, task_id) if s == "ready" else []
    if blockers:
        names = ", ".join(f"{p['title']!r} ({p['id']}, status={p['status']})" for p in blockers)
        return f"Cannot move to 'ready': blocked by parent(s) not done — {names}"
    return _open_parent_refusal(conn, task_id, s) or f"status transition to {s!r} not valid from current state"


def _check_move(conn, task, p) -> None:
    s = p.status
    if s == ARCHIVED:
        try:
            kanban_db._archive_closed_pr_gate(conn, task.id)
            kanban_db._refuse_if_waiting(conn, task.id)
        except ValueError as exc:
            raise MoveRefused(str(exc)) from exc
        return
    if s == "running":
        raise _StatusRejected(_RUNNING_DIRECT_MSG)
    if s not in _STATUS_HANDLERS:
        raise _StatusRejected(f"unknown status: {s}")
    # The table was measured on a worker's card with no wake time: a person's card closes from todo too. An assign
    # refuses a running card itself.
    closes = s == "done" and kanban_db._operator_todo(task.status, p.assignee)
    barred = (s not in (task.status, "scheduled") and task.status != "running" and not closes
              and not DEFAULT_WORKFLOW.can_move(task.status, s))
    waits = s in ("done", "review") or (s == "ready" and task.status not in ("blocked", "scheduled"))
    if barred or (waits and kanban_db.unsatisfied_parents(conn, task.id)):
        raise MoveRefused(move_conflict(conn, task.id, s))
    if s == "done" and task.status not in ("review", "scheduled") and not any(
            kanban_db._substantive_text(text) for text in (p.result, p.summary, task.result)):
        raise kanban_db.EmptyCompletionError(task.id)


def check_patch(conn, task, p) -> None:
    """Raise for what a ``PATCH`` asks that can be known to fail before it writes anything. Its parts commit one after
    another: an assign before the status (a review takes its reviewer itself), so a refusal at the status would leave
    the new assignee, title and body on the card (t_ccac4ce6)."""
    if p.title is not None and not p.title.strip():
        raise ValueError("title cannot be empty")
    if p.clear_model_override or p.model_override is not None:
        kanban_db._validate_model_override_args(None if p.clear_model_override else p.model_override, p.provider_override)
    if not p.clear_reasoning_effort:
        kanban_db.normalize_reasoning_effort(p.reasoning_effort)
    if p.assignee is not None and p.status not in (None, "review"):
        _check_move(conn, task, p)


def _parents_blocking_ready(conn: sqlite3.Connection, task_id: str) -> list:
    """Parent rows (id, title, status) not ``done`` that block promotion to ``ready``.

    Used to enrich the 409 response from :func:`update_task` so the dashboard can show an actionable toast
    (#26744) instead of a silent no-op. Returns ``[]`` when nothing blocks the transition (e.g. no parents,
    or all parents already done).
    """
    rows = conn.execute(
        "SELECT t.id, t.title, t.status FROM tasks t "
        "JOIN task_links l ON l.parent_id = t.id "
        f"WHERE l.child_id = ? AND COALESCE(l.kind, ?) IN (?, ?){kanban_db.unreleased_sql(conn)} AND t.status != 'done'",
        (task_id, kanban_db.DEFAULT_LINK_KIND, *kanban_db.GATING_LINK_KINDS)).fetchall()
    return [{"id": r["id"], "title": r["title"], "status": r["status"]} for r in rows]


def _set_status_direct(conn: sqlite3.Connection, task_id: str, new_status: str) -> bool:
    """Direct status write for drag-drop moves without a structured verb (todo<->ready,
    running<->ready) + a ``status`` event. Leaving ``running`` closes the run as 'reclaimed'
    so attempt history isn't orphaned.

    Moving a card OFF running releases its claim, so the worker is proven gone FIRST, exactly
    like ``kanban_db.reclaim_task``: releasing and then trying to kill (ignoring the result) let
    the dispatcher claim a second worker beside a survivor. A failed or unprovable termination
    refuses the move. Descendant invalidation on a parent re-open hands back deferred
    terminations that are drained post-commit."""
    terminations: list = []
    effective_status = new_status
    held = conn.execute(
        "SELECT status, worker_pid, claim_lock, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if held is None:
        return False
    if _claimed_review_exit_refused(conn, task_id, new_status):
        return False  # refused BEFORE terminating the reviewer worker
    released_lock = held["claim_lock"]
    if held["status"] == "running" and new_status != "running":
        termination = kanban_db._terminate_reclaimed_worker(
            held["worker_pid"], held["claim_lock"],
            conn=conn, task_id=task_id, run_id=held["current_run_id"],
            owner_window=kanban_db._worker_owner_window(conn, task_id, held["worker_pid"], held["current_run_id"]))
        if kanban_db._worker_survived_termination(termination):
            kanban_db._refuse_reclaim_unproven_death(
                conn, task_id, held["claim_lock"], termination, reason=f"dashboard status move to {new_status}")
            return False
    with kanban_db.write_txn(conn):
        prev = conn.execute(
            "SELECT status, current_run_id, worker_pid, claim_lock, worker_started_at FROM tasks WHERE id = ?",
            (task_id,)).fetchone()
        if prev is None:
            return False
        if _review_exit_refused(prev["status"], new_status):
            return False  # re-checked inside the txn: a card that entered review after the pre-check
        if prev["status"] == "running" and (held["status"] != "running" or prev["claim_lock"] != released_lock):
            return False  # claimed/re-claimed between the termination check and here; that owner was never checked
        if prev["status"] == "running" and new_status == "ready":
            resume_status = kanban_db._retry_status_for_run(conn, task_id, prev["current_run_id"])
            if resume_status == "review":
                effective_status = "review" if kanban_db._parents_satisfied(conn, task_id) else "todo"
        # Never promote to 'ready' unless all BLOCKING parents are done/archived — otherwise the
        # dispatcher spawns a child whose upstream work hasn't completed.
        if effective_status == "ready":
            parent_statuses = conn.execute(
                "SELECT t.status FROM tasks t JOIN task_links l ON l.parent_id = t.id "
                f"WHERE l.child_id = ? AND COALESCE(l.kind, ?) IN (?, ?){kanban_db.unreleased_sql(conn)}",
                (task_id, kanban_db.DEFAULT_LINK_KIND, *kanban_db.GATING_LINK_KINDS)).fetchall()
            if parent_statuses and not all(p["status"] in {"done", "archived"} for p in parent_statuses):
                return False
        was_running = prev["status"] == "running"
        reopening_satisfied_parent = prev["status"] in {"done", "archived"} and effective_status not in {"done", "archived"}
        if reopening_satisfied_parent:
            bring_back_rows(conn, task_id)
            kanban_card_state.record_close(conn, task_id, None)
            kanban_db_notify.resubscribe_home(conn, task_id)
        cur = conn.execute(
            "UPDATE tasks SET status = ? WHERE id = ?", (effective_status, task_id))
        if cur.rowcount != 1:
            return False
        if reopening_satisfied_parent:
            kanban_db.sync_reopened(conn, task_id)
        run_id = None
        if was_running and effective_status != "running" and prev["current_run_id"]:
            run_id = kanban_db._end_run(
                conn, task_id, outcome="reclaimed", status="reclaimed",
                summary=f"status changed to {effective_status} (dashboard/direct)")
            # Worker already proven gone above; nothing left to terminate.
        actor = kanban_db._EVENT_ACTOR.get()   # bound for a person's move in Linear; the dashboard binds none
        conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at, actor_profile) "
            "VALUES (?, ?, 'status', ?, ?, ?)",
            (task_id, run_id, json.dumps(kanban_event_status.stamp(
                conn, task_id, "status", {"status": effective_status, "requested_status": new_status})),
             int(time.time()), actor.profile if actor else None))
        if reopening_satisfied_parent:
            # Domain-layer invalidation composes via a savepoint inside our txn and hands
            # back worker terminations to perform post-commit.
            result = kanban_db.invalidate_descendants_for_parent_reopen(conn, task_id, author="dashboard")
            terminations.extend(result["terminations"])
    for entry in terminations:
        pid, claim_lock = entry[0], entry[1]
        kanban_db._terminate_reclaimed_worker(
            pid, claim_lock, owner_window=kanban_db._termination_window(entry),
            started_at=getattr(entry, "started_at", None))
    # Re-opening something may have made children stale.
    if effective_status in {"done", "ready", "review"}:
        kanban_db.recompute_ready(conn)
    return True
