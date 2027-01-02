"""A background fork cut by a gateway restart starts again from its session's LIVE agent (t_dd69a5c6).

The durable record of a background unit holds the parent's lane. It cannot hold what a fork is made of: the parent's
rows, its system prompt and the seat that served its last answer live on the agent, and the parent rebuilt from the
record has none, so every relaunched fork was refused ``seat_known``. The live agent of the same session has all of
them once it has had one answer after the boot. The relaunch waits for that answer, then forks as a fresh dispatch does.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from agent.turn_facade_lease import turn_owner
from gateway.kanban_boomerang_wake import _busy_fork_parent, _gateway_stopping
from gateway.kanban_wake_live_parent import _live_agent
from tools.delegate_tool_fork import _last_served, is_fork_task

logger = logging.getLogger(__name__)

#: The restart notice opens a turn in the session, so its first answer is normally seconds away. Past this the
#: rebuilt parent is used: its forks are refused, and the refusal tells the session to dispatch again.
LIVE_PARENT_WAIT_S = 1800.0
POLL_S = 1.0


def _same_conversation(agent: Any, dispatched_sid: str) -> bool:
    """*agent* runs the session that dispatched the unit, or the one a compaction continued it in."""
    sid = str(getattr(agent, "session_id", "") or "")
    if sid == dispatched_sid:
        return True
    try:
        return sid in agent.persistence.lineage.chain(dispatched_sid)
    except Exception:  # health: allow BLE001 -- no store or an unreadable one: not proven the same, keep waiting
        logger.debug("fork relaunch: lineage of %s unreadable", dispatched_sid, exc_info=True)
        return False


def live_fork_view(runner: Any, route: dict[str, Any]) -> Any:
    """The fork parent cut from the live agent of *route*'s session, or None while there is none to cut."""
    sid = str(route.get("parent_session_id") or "")
    agent, busy = _live_agent(runner, str(route.get("session_key") or ""))
    if busy:
        agent = turn_owner(sid) or agent
    if agent is None or not _last_served(agent) or not _same_conversation(agent, sid):
        return None
    return _busy_fork_parent(agent)


class ForkRelaunch:
    """The runner of a relaunched unit with forks. ``prepare`` waits for the live parent before the attempt is marked
    started, so a restart during the wait costs the unit none of its relaunches."""

    def __init__(self, runner: Any, record: dict[str, Any], run: Callable[[], dict[str, Any]],
                 interrupt: Callable[[], None], parent: Any) -> None:
        self._runner, self._record, self._run = runner, record, run
        self._interrupt, self._parent = interrupt, parent
        self._stop = threading.Event()

    def interrupt(self) -> None:
        self._stop.set()
        self._interrupt()

    def prepare(self) -> bool:
        """False: the gateway is stopping, the unit stays with the next boot. True: go on, with or without a parent."""
        started = time.monotonic()
        deadline = started + LIVE_PARENT_WAIT_S
        unit = self._record.get("delegation_id")
        while not self._stop.is_set():
            if _gateway_stopping(self._runner):
                return False
            view = live_fork_view(self._runner, self._record.get("route") or {})
            if view is not None:
                self._parent._live_fork_parent = view
                # The child runner reads the sandbox and the cwd of its parent's terminal under this id.
                self._parent._current_task_id = getattr(view, "_current_task_id", None)
                logger.info("async_delegation_fork_relaunch delegation_id=%s parent=live waited_s=%.0f",
                            unit, time.monotonic() - started)
                return True
            if time.monotonic() >= deadline:
                logger.warning("async_delegation_fork_relaunch delegation_id=%s parent=none waited_s=%.0f",
                               unit, time.monotonic() - started)
                return True
            self._stop.wait(POLL_S)
        return not _gateway_stopping(self._runner)

    def __call__(self) -> dict[str, Any]:
        return self._run()


def relaunch_runner(runner: Any, record: dict[str, Any], built: tuple[Any, Any, Any]) -> tuple[Any, Any]:
    """``(runner, interrupt_fn)`` of a relaunched unit: *built* as it is, or waiting for the live parent of its forks."""
    run, interrupt, parent = built
    if not any(is_fork_task(task) for task in (record.get("source") or {}).get("tasks") or []):
        return run, interrupt
    relaunch = ForkRelaunch(runner, record, run, interrupt, parent)
    return relaunch, relaunch.interrupt
