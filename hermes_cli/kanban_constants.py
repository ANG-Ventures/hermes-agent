"""Pure data constants shared by ``kanban_parser`` and the Kanban DB stack.

Kept stdlib-only so building the ``hermes kanban`` CLI parser (including
``hermes --help``) never imports ``kanban_db``, SQLite, ``hermes_cli.config``,
or ``tools.toolsets``.
"""

from __future__ import annotations

import re

from hermes_cli.kanban_workflow import DEFAULT_STATUSES as VALID_STATUSES

VALID_INITIAL_STATUSES = {"running", "blocked"}

# Typed block reasons, each routed differently so a cron cannot loop
# unblock -> re-block forever; ``None`` = legacy un-typed (a generic human blocker).
#   * ``dependency``  - waits on an open parent task: ``todo``, promoted by ``recompute_ready``.
#   * ``needs_input`` - needs a human decision it cannot derive: ``blocked``.
#   * ``capability``  - a hard wall no agent can pass (access, credentials): ``blocked``.
#   * ``transient``   - a flaky failure that may clear on retry.
#   * ``deferred``    - waits on wall-clock time (``until``): parks in ``scheduled`` and
#                       ``wake_due_scheduled`` returns it to ``ready``. It never pages.
# The unblock-loop breaker (``BLOCK_RECURRENCE_LIMIT``) sends a repeated
# ``needs_input``/``capability`` block to ``triage``.
VALID_BLOCK_KINDS = {"dependency", "needs_input", "capability", "transient", "deferred"}

# Claim window before the next tick reclaims a running task; long workers
# ``heartbeat_claim`` or raise it via HERMES_KANBAN_CLAIM_TTL_SECONDS (long
# single-call MCP workflows).
DEFAULT_CLAIM_TTL_SECONDS = 15 * 60

# After this many consecutive non-success attempts on a task/profile the
# dispatcher parks the task in ``blocked`` with a reason — prevents retry storms.
DEFAULT_FAILURE_LIMIT = 2

# Canonical sort-order mappings for ``hermes kanban list --sort``.
# Each value is a raw SQL fragment appended after ``ORDER BY``.
VALID_SORT_ORDERS: dict[str, str] = {
    "created": "created_at ASC, id ASC",
    "created-desc": "created_at DESC, id DESC",
    "priority": "priority DESC, created_at ASC",
    "priority-desc": "priority ASC, created_at ASC",
    "status": "status ASC, created_at ASC",
    "assignee": "assignee ASC, created_at ASC",
    "title": "title ASC, id ASC",
    "updated": "started_at DESC NULLS LAST, created_at DESC",
    "completed-desc": "completed_at DESC NULLS LAST, id DESC",
}

# Notifier reaction to a terminal event: "notify" = passive adapter.send only
# (default); "notify+wake" = send AND wake the destination agent; "wake" = wake only.
NOTIFY_DELIVERY_MODES = ("notify", "notify+wake", "wake")

# A task id joined onto a filesystem root is one plain path component (every id minted here is).
_TASK_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")


def task_path_segment(task_id: str) -> str:
    """``task_id`` if it is a single plain path component, else ``ValueError``."""
    if not isinstance(task_id, str) or not _TASK_PATH_SEGMENT_RE.fullmatch(task_id):
        raise ValueError(f"invalid task id {task_id!r}: must be a single path component")
    return task_id


# Dependency edge kinds (why each exists: ``kanban_db``).
LINK_KIND_BLOCKS = "blocks"
LINK_KIND_DERIVED_FROM = "derived-from"
LINK_KIND_AFTER_MERGE = "after-merge"
VALID_LINK_KINDS = {LINK_KIND_BLOCKS, LINK_KIND_DERIVED_FROM, LINK_KIND_AFTER_MERGE}
DEFAULT_LINK_KIND = LINK_KIND_BLOCKS

# Per-card harness brain spellings (``kanban_db.normalize_card_brain`` validates).
CARD_BRAIN_ALLOWED = (
    "clrf | clxf-<N> | dtlrf | dtlxf-<N> | alrf | cliproxy:<model> | openrouter:<model>"
)

# Who is minting a card (``kanban_db.classify_create_origin``).
CREATE_ORIGIN_WORKER = "worker"
CREATE_ORIGIN_CRON = "cron"
CREATE_ORIGIN_GATEWAY = "gateway"
CREATE_ORIGIN_HAND = "hand"
CREATE_ORIGIN_SCRIPT = "script"

# What sent an operator send-back back (request_changes ``operator_kind``).
OPERATOR_KIND_HUMAN = "human"
OPERATOR_KIND_MACHINE = "machine"
OPERATOR_KINDS: tuple[str, ...] = (OPERATOR_KIND_HUMAN, OPERATOR_KIND_MACHINE)

# ``--takeover`` on these verbs ADOPTS the card: the taking session becomes its
# home (children and pings follow). Other verbs stay a one-off foreign action;
# ``edit --session <sid>`` re-homes without a status change. ``--operator``
# never re-homes (it applies a relayed ruling, it does not adopt). ``complete``
# is terminal, so it never adopts either. Sweep actors (cron sessions,
# delegate children) never re-home: see ``kanban_db._can_adopt_home``.
REHOME_ON_TAKEOVER_ACTIONS: frozenset[str] = frozenset({
    "assign", "unblock", "promote", "reclaim", "triage-resolve",
})

#: Statuses a human may resolve a ``triage`` card into. Deliberately does NOT
#: include ``ready`` — routing straight into the work pool would re-arm the very
#: unblock→re-block spin the escalation exists to stop. ``todo`` goes through
#: ``recompute_ready``, so parent gating still applies.
TRIAGE_RESOLVE_TARGETS = ("todo", "done", "archived")

# Boomerang wake level (t_7be18632): accepted on a REQUEST only. The level lives on
# ``tasks.boomerang_wake``; the row is stored as the plain wake mode, so a gateway that
# predates the level still wakes on it (Apollo F-1: no stored mode an old notifier
# cannot read).
BOOMERANG_REQUEST_MODES = {"notify+boomerang": "notify+wake", "boomerang": "wake"}

# Status/ownership subcommands policed by the home-session guard
# (kanban_db.check_home_session). Runtime actions (dispatch, daemon, gc,
# heartbeat) are deliberately absent: they are the execution lane. ``claim``
# is guarded: the verb is chat-reachable and a foreign claim would hold the
# home card's lease (the assignee / its dispatched worker stay exempt).
HOME_GUARDED_ACTIONS: frozenset[str] = frozenset({
    "claim", "complete", "block", "unblock", "archive", "assign", "reassign",
    "reclaim", "set-model", "priority", "edit", "update", "promote", "triage-resolve",
    "schedule", "requeue", "reopen", "reopen-review", "request-review",
    "request-changes", "link", "unlink", "specify", "decompose", "workspace",
    "rehome", "sendback",
})

# Rest of a ``SELECT <column>`` subquery that reads a card's first ``created`` event; ``.format`` takes the
# outer query's card id. ``+kind`` keeps SQLite off ``idx_events_kind_created``, which reads every card's
# ``created`` events for each card (t_a5dfbca5). The heartbeat term is always true here and lets it use the
# partial index ``idx_events_non_heartbeat``; a board without that index falls back to ``idx_events_task``.
FROM_FIRST_CREATED_EVENT = ("FROM task_events WHERE task_id = {} AND +kind = 'created' AND kind != 'heartbeat' "
                            "ORDER BY id LIMIT 1")

__all__ = [
    "BOOMERANG_REQUEST_MODES",
    "CARD_BRAIN_ALLOWED",
    "CREATE_ORIGIN_CRON",
    "CREATE_ORIGIN_GATEWAY",
    "CREATE_ORIGIN_HAND",
    "CREATE_ORIGIN_SCRIPT",
    "CREATE_ORIGIN_WORKER",
    "DEFAULT_CLAIM_TTL_SECONDS",
    "DEFAULT_FAILURE_LIMIT",
    "DEFAULT_LINK_KIND",
    "FROM_FIRST_CREATED_EVENT",
    "HOME_GUARDED_ACTIONS",
    "LINK_KIND_AFTER_MERGE",
    "LINK_KIND_BLOCKS",
    "LINK_KIND_DERIVED_FROM",
    "NOTIFY_DELIVERY_MODES",
    "OPERATOR_KINDS",
    "OPERATOR_KIND_HUMAN",
    "OPERATOR_KIND_MACHINE",
    "REHOME_ON_TAKEOVER_ACTIONS",
    "TRIAGE_RESOLVE_TARGETS",
    "VALID_BLOCK_KINDS",
    "VALID_INITIAL_STATUSES",
    "VALID_LINK_KINDS",
    "VALID_SORT_ORDERS",
    "VALID_STATUSES",
    "task_path_segment",
]
