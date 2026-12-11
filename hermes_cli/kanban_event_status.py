"""``status_after`` on status-changing kanban events (t_52958ca7, Spock follow-up 2).

A trace checker that maps board events to lifecycle steps had to guess the status a card ended in from the event
kind (``claimed`` -> running, ``completed`` -> done, ``promoted`` -> ready or review). Every event kind in
:data:`STATUS_CHANGING_KINDS` now carries ``status_after``: the card's ``tasks.status`` read inside the same
transaction, after the writer's status UPDATE. Callers: :func:`hermes_cli.kanban_db._append_event` (every event the
board API writes) and the two raw event writers, the dashboard's direct status move and the board import.

Additive only. Existing keys (``status``, ``to_status``, ``retry_status``, ``source_status``) keep their meaning, and
a row written before this change simply has no ``status_after`` (read it with :func:`status_after`, which returns
``None`` then).

The stamp is the board's, never the caller's: a ``status_after`` already in the payload (a producer record spread
into a ``sendback``, say) is overwritten with ``tasks.status``. The one board writer that appends before its UPDATE
(``reopen --to review``'s handoff) names the status it lands in through ``_append_event``'s private
``_status_after`` argument, not through the payload.

The stamp never fails a status change: any exception while stamping returns the payload unchanged (no stamp), so
the writer's transaction commits exactly as it would without this module.

Each step is stamped with its own result. A transaction that moves a card twice (an operator send-back on an
unclaimed review card writes ``claimed`` with ``running``, then ``changes_requested`` with ``ready``) stamps both;
the trace checker checks steps, and the last stamped event of a transaction equals the committed status.

Rows that carry no stamp, by design (they do not go through :func:`stamp`, and their writers are not changed here):
the provisional ``review_requested`` and the ``needs_operator`` rows written by the SQL lifecycle triggers
(``kanban_lifecycle_guards``; a board writer that follows adopts and stamps the provisional review row, a raw-only
writer leaves it unstamped, and the human-ready demotion is stamped on the ``assigned``/``created`` row beside it);
the raw ``review_requested``/``needs_operator``/``blocked``/``lifecycle_repaired`` rows of the legacy repair
(``kanban_lifecycle_repair``); and journal replay, which re-inserts recorded payloads as they were. Read those with
:func:`status_after` (``None``) and fall back to the event kind.

Off switch: ``kanban.event_status_after: false`` in the board home's ``config.yaml`` (default on). An unreadable
config leaves it on: the key only adds information.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

STATUS_AFTER_KEY = "status_after"
CONFIG_KEY = "event_status_after"

#: Event kinds that record a card's status change (the step event, not the notes that ride in the same
#: transaction such as ``commented`` or ``takeover``). Census: card t_52958ca7 step-1 comment.
STATUS_CHANGING_KINDS: frozenset[str] = frozenset({
    # create / claim / promote
    "created", "imported", "claimed", "claim_rejected", "promoted", "promoted_manual", "after_merge_prerequisite_closed",
    # an assignee change can move status (the human-ready trigger sends a human-assigned ready card to todo)
    "assigned",
    # handback / review
    "completed", "review_requested", "changes_requested", "sendback", "completion_no_new_head",
    # block family
    "blocked", "unblocked", "scheduled", "dependency_wait", "block_loop_detected", "triage_stranded_subtree",
    # operator verbs
    "requeued", "reopened", "demoted", "archived", "triage_resolved", "specified", "decomposed",
    "status", "descendant_invalidated", "quota_crash_repaired",
    # claim release (dispatcher, retry status)
    "reclaimed", "gave_up", "crashed", "rate_limited", "timed_out", "capped", "stale", "spawn_failed",
    "protocol_violation", "cohort_death", "infra_unavailable", "system_interrupted", "provider_rejected",
    "workspace_refused", "stranded_by_mount_loss", "stalled_reclaimed", "reconciled",
    "door_held", "door_fault", "placement_reroute",
    # continuation: origin host unreachable, fenced running -> retry status (kanban_continuation.interrupt_lost_hosts)
    "HOST_LOST",
})


def enabled() -> bool:
    """``kanban.event_status_after`` (default on). Only ``false``/``off``/``0``/``no`` turn it off."""
    try:
        from hermes_cli import kanban_db as _kb

        value = (_kb._board_home_kanban_cfg() or {}).get(CONFIG_KEY, True)
    except Exception:
        return True
    return value is not False and str(value).strip().lower() not in ("off", "false", "0", "no")


def stamp(
    conn: sqlite3.Connection, task_id: str, kind: str, payload: Optional[dict], *, landing: Optional[str] = None,
) -> Optional[dict]:
    """Return ``payload`` with the board's ``status_after`` for a status-changing ``kind`` (a new dict; the caller's
    is never mutated). ``tasks.status`` is read unless ``landing`` (board code only: the status a writer that appends
    before its UPDATE lands in) is given; either way it overwrites any ``status_after`` the caller put in the payload.
    Any other kind, a non-dict payload, or the switch off returns ``payload`` unchanged. With the switch on, a caller's
    ``status_after`` is dropped BEFORE the read, so a card row that is gone or ANY exception in the read returns the
    payload without it: the board's stamp or no stamp, never the caller's."""
    try:
        if kind not in STATUS_CHANGING_KINDS:
            return payload
        if payload is not None and not isinstance(payload, dict):
            return payload
        if not enabled():
            return payload
    except Exception:
        return payload
    cleaned = without_status_after(payload)
    try:
        value = landing
        if value is None:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return cleaned
            value = row[0]
        return {**(cleaned or {}), STATUS_AFTER_KEY: value}
    except Exception:
        return cleaned


def status_after(payload: Any) -> Optional[str]:
    """The recorded resulting status of an event payload, or ``None`` (a row written before t_52958ca7, a kind that
    does not change status, or the switch off). Accepts a dict or the raw JSON text."""
    if isinstance(payload, str):
        import json

        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, dict):
        return None
    value = payload.get(STATUS_AFTER_KEY)
    return value if isinstance(value, str) else None


def without_status_after(payload: Any) -> Any:
    """``payload`` minus ``status_after``: for dedupe code that compares a stored payload with a freshly built one."""
    if isinstance(payload, dict) and STATUS_AFTER_KEY in payload:
        return {k: v for k, v in payload.items() if k != STATUS_AFTER_KEY}
    return payload
