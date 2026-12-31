"""The one line a kanban handback carries when another model than the expected one did the work.

A worker that falls back mid-run records each hop on its run as ``worker_route_substituted``
(:mod:`kanban_worker_route`), but nobody reads events: 1 of 73 such cards said so in its summary
(t_ac8c514d). ``complete_task`` and ``request_review`` add this line from the run's own events.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Optional

from agent.error_classifier import FailoverReason
from agent.fallback_notice import fallback_reason_text
from hermes_cli.kanban_db_graph import events_of_kind
from hermes_cli.kanban_worker_route import WORKER_ROUTE_SUBSTITUTED_EVENT, _model_key


def _why(payload: dict) -> str:
    """The recorded reason in words. An auth-stage event holds the raw exception text in ``reason``
    and its class in ``cause``; raw text is never shown."""
    token = payload.get("cause") or ("auth" if payload.get("stage") == "auth" else payload.get("reason"))
    try:
        return fallback_reason_text(FailoverReason(token))
    except ValueError:
        return fallback_reason_text(None)


def ran_on_line(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> Optional[str]:
    """``Ran on X instead of Y from HH:MM: <reason>`` for this run, else None.

    A hop to another provider serving the same model is not a model change and is skipped, so the
    time and the reason are those of the first hop that left the expected model; the name is the
    last other model used. A recorded hop back to the expected model ends the span (``to HH:MM``).
    """
    if run_id is None:
        return None
    expected = other = why = since = until = None
    for event in events_of_kind(conn, task_id, WORKER_ROUTE_SUBSTITUTED_EVENT):
        # An unreadable event is skipped: this line must never cost a worker its handback.
        payload = event.payload if event.run_id == run_id and isinstance(event.payload, dict) else {}
        source, target = _model_key(payload.get("from_model")), _model_key(payload.get("to_model"))
        if not source or not target:
            continue
        expected = expected or source
        at = time.strftime("%H:%M", time.localtime(event.created_at))
        if target != expected:
            other, until = target, None
            since, why = since or at, why or _why(payload)
        elif other and until is None:
            until = at
    if other is None:
        return None
    return f"Ran on {other} instead of {expected} from {since}{f' to {until}' if until else ''}: {why}"


def add_to_handback(
    conn: sqlite3.Connection, task_id: str, run_id: Optional[int], summary: Optional[str],
) -> tuple[Optional[str], dict]:
    """``(summary with the line appended, event payload fields)``; unchanged and ``{}`` without a line.

    The event keeps only the summary's first line, so the chat notice reads ``ran_on`` instead."""
    line = ran_on_line(conn, task_id, run_id)
    if line is None:
        return summary, {}
    return "\n".join(filter(None, [summary, line])), {"ran_on": line}
