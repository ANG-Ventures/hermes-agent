"""One value that says who is running this code (docs/ontology/d3-runs-homes-wakes-delegations.md, section 13).

A process builds its value once at boot with ``from_process_env()`` and enters it; work started inside the
process (a delegate child, a cron job, a gateway turn) enters its own. Readers ask ``current()``.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator

KINDS = ("dispatched_worker", "delegate_child", "delegation_unit", "cron_job",
         "gateway_turn", "cli", "nested", "unknown")


@dataclass(frozen=True)
class Execution:
    execution_id: str
    kind: str  # one of KINDS
    parent_id: str | None  # execution_id of the execution that started this one, when known
    session_id: str
    root_session_id: str
    task_id: str | None  # the card this runs under; only ``owns_card`` says it may act as that card's worker
    run_id: int | None
    board_id: str | None
    owns_card: bool


_UNKNOWN = Execution(execution_id="unknown", kind="unknown", parent_id=None, session_id="", root_session_id="",
                     task_id=None, run_id=None, board_id=None, owns_card=False)
_CURRENT: ContextVar[Execution] = ContextVar("hermes_execution", default=_UNKNOWN)


def current() -> Execution:
    """The execution this code runs in. Outside any ``enter()`` its kind is ``unknown`` and it owns nothing."""
    return _CURRENT.get()


@contextmanager
def enter(execution: Execution) -> Iterator[Execution]:
    """Make *execution* the current one for the block, then restore the previous one."""
    token = _CURRENT.set(execution)
    try:
        yield execution
    finally:
        _CURRENT.reset(token)


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _owns_card(task_id: str, owner: str) -> bool:
    """The rule of ``delegation_context.owns_kanban_worker_authority``, which explains each case. Not a call to
    it: slice D3-15 makes that predicate answer from ``current()``, which is not set yet at boot."""
    if not task_id:
        return False
    if not owner:
        return True  # a grant with no owner stamp still counts until slice D3-18
    try:
        return int(owner) == os.getpid()
    except ValueError:
        return False  # "pending" (an unclaimed grant) or a corrupt stamp


def from_process_env() -> Execution:
    """Describe this process from the variables it was started with. Call once at boot, after
    ``claim_kanban_worker_authority()``: an unclaimed grant owns nothing."""
    # In the function, so that delegation_context can import this module.
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, KANBAN_OWNER_PID_ENV

    task_id = _env("HERMES_KANBAN_TASK")
    owns_card = _owns_card(task_id, _env(KANBAN_OWNER_PID_ENV))
    if owns_card:
        kind = "dispatched_worker"
    elif task_id or os.environ.get(DELEGATED_CHILD_ENV_MARKER):
        # The marker alone: scrub_kanban_env removed the card's variables from a worker's descendant.
        kind = "nested"
    else:
        kind = "cli"
    try:
        run_id = int(_env("HERMES_KANBAN_RUN_ID")) if task_id else None
    except ValueError:
        run_id = None
    session_id = _env("HERMES_SESSION_ID")
    # No variable names the parent execution, and HERMES_KANBAN_BOARD is a slug, not a board id.
    return Execution(execution_id=f"exe_{uuid.uuid4().hex}", kind=kind, parent_id=None, session_id=session_id,
                     root_session_id=session_id, task_id=task_id or None, run_id=run_id, board_id=None,
                     owns_card=owns_card)
