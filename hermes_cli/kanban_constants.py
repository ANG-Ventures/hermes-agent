"""Pure data constants shared by ``kanban_parser`` and the Kanban DB stack.

Kept stdlib-only so building the ``hermes kanban`` CLI parser (including
``hermes --help``) never imports ``kanban_db``, SQLite, ``hermes_cli.config``,
or ``tools.toolsets``.
"""

from __future__ import annotations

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

__all__ = [
    "DEFAULT_CLAIM_TTL_SECONDS",
    "DEFAULT_FAILURE_LIMIT",
    "NOTIFY_DELIVERY_MODES",
    "VALID_BLOCK_KINDS",
    "VALID_INITIAL_STATUSES",
    "VALID_SORT_ORDERS",
    "VALID_STATUSES",
]
