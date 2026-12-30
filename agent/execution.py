"""One value that says who is running this code (docs/ontology/d3-runs-homes-wakes-delegations.md, section 13).

A process enters its value once at boot, for its whole life, with ``enter_process_from_env()``; work started inside the
process (a delegate child, a cron job, a gateway turn) enters its own on top. Readers ask ``current()``. The process's
value is a plain global, because a new thread starts with an empty context: a worker's heartbeat thread is still that
worker. What is entered on top travels as any ContextVar does (``copy_context``).
"""
from __future__ import annotations

import logging
import os
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from typing import Iterator

_log = logging.getLogger(__name__)

KINDS = ("dispatched_worker", "delegate_child", "delegation_unit", "cron_job",
         "gateway_turn", "cli", "nested", "unknown")
# What a guard here and in delegation_context catches. SystemExit too: ``ConfigBackendUnavailable`` is one.
FAULTS = (Exception, SystemExit)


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
    board_pin: str | None = None
    pid: int = field(default_factory=os.getpid)  # where it was made; a fork inherits the value, not this pid


_UNKNOWN = Execution(execution_id="unknown", kind="unknown", parent_id=None, session_id="", root_session_id="",
                     task_id=None, run_id=None, board_id=None, owns_card=False)
_PROCESS = _UNKNOWN
_BOOT_FAULT_LOGGED = False
_ENTERED: ContextVar[tuple[Execution, ...]] = ContextVar("hermes_execution", default=())  # outermost first


def _in_this_process(execution: Execution) -> Execution:
    """*execution*, or what it is in a process forked from the one that made it: nested, owning nothing. Checked at each
    read, not in an at-fork hook, so that a context copied before the fork cannot bring the ownership back."""
    if not execution.owns_card or execution.pid == os.getpid():
        return execution
    return replace(execution, execution_id=f"{execution.execution_id}.{os.getpid()}", kind="nested",
                   parent_id=execution.execution_id, owns_card=False)


def warn(log: logging.Logger, message: str, *args: object) -> None:
    """Log a fault that was survived. The log call can fail too, and must not undo that."""
    with suppress(*FAULTS):
        log.warning(message, *args)


def current() -> Execution:
    """The execution this code runs in. In a process that entered none its kind is ``unknown`` and it owns nothing."""
    entered = _ENTERED.get()
    return _in_this_process(entered[-1] if entered else _PROCESS)


def lineage() -> tuple[Execution, ...]:
    """The process's own execution, then everything entered on top of it here, innermost (``current()``) last."""
    return tuple(map(_in_this_process, (_PROCESS, *_ENTERED.get())))


def enter_process(execution: Execution) -> None:
    """Make *execution* what this process is, in every thread. Only a process's entry point calls this."""
    global _PROCESS
    _PROCESS = execution


def enter_process_from_env(kind: str = "") -> None:
    """What every entry point calls, once, after ``claim_kanban_worker_authority()``. *kind* replaces the one the
    environment gives. A fault here never stops a start: the process goes on as ``unknown``, which owns nothing, and
    says so once (a delegation unit enters twice: as the CLI, then as itself)."""
    global _BOOT_FAULT_LOGGED
    try:
        execution = from_process_env()
        enter_process(replace(execution, kind=kind) if kind else execution)
    except FAULTS as exc:  # one line, not a traceback at each boot
        enter_process(_UNKNOWN)
        if not _BOOT_FAULT_LOGGED:
            _BOOT_FAULT_LOGGED = True
            warn(_log, "execution unknown: this process could not be described from its environment: %r", exc)


def push(execution: Execution) -> Token[tuple[Execution, ...]]:
    """Token form of :func:`enter`, undone by :func:`pop`."""
    return _ENTERED.set((*_ENTERED.get(), execution))


def pop(token: Token[tuple[Execution, ...]]) -> None:
    _ENTERED.reset(token)


@contextmanager
def enter(execution: Execution) -> Iterator[Execution]:
    """Make *execution* the current one for the block, then restore the previous one."""
    token = push(execution)
    try:
        yield execution
    finally:
        pop(token)


def started_here(kind: str, *, session_id: str = "", root_session_id: str = "") -> Execution:
    """A new execution of *kind* started by the current one. It runs under the same card and never owns it."""
    parent = current()
    return replace(parent, execution_id=f"exe_{uuid.uuid4().hex}", kind=kind, session_id=session_id,
                   parent_id=None if parent.execution_id == _UNKNOWN.execution_id else parent.execution_id,
                   root_session_id=root_session_id or session_id, owns_card=False)


def started_or_unknown(kind: str, *, session_id: str = "", root_session_id: str = "") -> Execution:
    """:func:`started_here` for a child and a cron job: they start whatever this module does. One that got no id is
    still of its *kind* and under the same card, because the fences ask for those; it owns nothing either."""
    try:
        return started_here(kind, session_id=session_id, root_session_id=root_session_id)
    except FAULTS as exc:
        warn(_log, "execution unknown: a %s could not be described: %r", kind, exc)
    parent = (_PROCESS, *_ENTERED.get())[-1]  # current(), which may be what failed, without its fork check
    return replace(parent, execution_id=_UNKNOWN.execution_id, kind=kind, session_id=session_id, parent_id=None,
                   root_session_id=root_session_id or session_id, owns_card=False)


def push_turn(session_id: str) -> Token[tuple[Execution, ...]]:
    """Enter a gateway turn. A turn replaces the one its task was copied from: they are peers, not parent and child.
    A card's worker that binds the chat it reports to (a delegation unit) enters none: it stays that worker. Like
    :func:`started_or_unknown`, it never fails."""
    token = leave_turn()
    owns_card = False
    with suppress(*FAULTS):  # the start below meets the same fault, and logs it
        owns_card = current().owns_card
    if not owns_card:
        push(started_or_unknown("gateway_turn", session_id=session_id))
    return token


def leave_turn() -> Token[tuple[Execution, ...]]:
    """Drop the gateway turn this context is directly in, if any."""
    entered = _ENTERED.get()
    in_turn = entered and entered[-1].kind == "gateway_turn"
    return _ENTERED.set(entered[:-1] if in_turn else entered)


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _owns_card(task_id: str, owner: str) -> bool:
    """The rule of ``delegation_context.owns_kanban_worker_authority``, which explains each case. Not a call to
    it: that predicate can answer from ``lineage()``, which is not set yet at boot."""
    if not task_id or not owner:
        return False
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
    # S7 routes workers by DB pin, not by slug or record id.
    return Execution(execution_id=f"exe_{uuid.uuid4().hex}", kind=kind, parent_id=None, session_id=session_id,
                     root_session_id=session_id, task_id=task_id or None, run_id=run_id, board_id=None,
                     owns_card=owns_card, board_pin=(_env("HERMES_KANBAN_DB") or None) if task_id else None)