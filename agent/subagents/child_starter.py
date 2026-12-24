"""Start each child of a delegate_task batch as soon as it is built (t_0cfa34c0).

Child builds queue behind every other session's builds, so a call that started nothing until its last child was
built once held 8 ready children for 32 minutes. ``spawn`` still builds one child at a time; this owns the pool
they run on, which of them already started, and what a call that fails after some started has to undo.
"""

from __future__ import annotations

import contextvars
import json
import logging
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any, Optional

from agent.daemon_pool import DaemonThreadPoolExecutor
from agent.subagents import config
from agent.subagents.background import _new_delegation_id
from agent.subagents.batch import _resolve_async_session_key
from agent.subagents.child_run import _register_child, _signal_child_stop
from agent.subagents.dispatch_state import FailureNotices, child_state, drop_queued_child
from approval import notify_lease

logger = logging.getLogger("agent.subagents.spawn")  # log-record parity with the caller

STARTED_THEN_STOPPED = (
    "{n} subagent(s) had started while the others were being built. They were told to stop and no result will "
    "arrive, but work they already did stays: check for it before you retry.")


class ChildStarter:
    """The runs of one call's children. ``children`` is the caller's live ``(index, task, child)`` list."""

    def __init__(self, children: list[tuple], task_list: list[dict[str, Any]], parent_agent: Any, *,
                 run: Callable[..., dict[str, Any]], reap: Callable[[Any, str], Any],
                 discard: Callable[[list[tuple], Any], None], owner: tuple[str, Any, Any], max_workers: int,
                 live_deleg_id: Optional[str], admission: Any, batch_owned: bool, joined_event: bool,
                 durable: bool, detached: Callable[[], bool]) -> None:
        self.children, self.parent_agent, self._ui_session_id = children, parent_agent, owner[0]
        self._owner = {"owner_session_id": owner[0] or None, "owner_transport": owner[1],
                       "owner_session_record": owner[2]}
        self._run, self._reap, self._discard = run, reap, discard
        self.live_deleg_id, self.admission, self.batch_owned = live_deleg_id, admission, batch_owned
        self.unit_id = live_deleg_id or _new_delegation_id()  # no live transcript directory: still needs its id
        # A background unit and a recovered one (``joined_event``) deliver only via their completion event, so they
        # join timed_out_running children too. So does a gateway /background task agent: its one reply is the only
        # delivery, and a late result would otherwise never reach the user (Prism c4562a87c0ec).
        self.join_late = batch_owned or joined_event or getattr(parent_agent, "background_task_agent", False) is True
        # Signing grants are minted all or nothing once every child is built, and written into the brief.
        self._early = len(task_list) > 1 and not any(t.get("sign_grant") for t in task_list)
        # Such a batch may run in another process, which rebuilds its children: an early start would run them twice.
        self._may_leave = durable and (config._get_background_runtime() == "kanban" or detached())
        # Daemon workers: joined normally, but one abandoned after an interrupt must not block interpreter exit.
        self.executor = DaemonThreadPoolExecutor(max_workers=max_workers)
        self.started: dict[int, Future] = {}
        self._lease: Any = None
        self._left = False
        self.notices: FailureNotices  # early failure reports, set by the caller before the first build
        self._n_tasks = len(task_list)

    def future(self, i: int, task: dict[str, Any], child: Any) -> Future:
        """The child's run: the one already started, else submitted now."""
        if i in self.started:
            return self.started[i]
        return self.executor.submit(
            contextvars.copy_context().run, self._run, task_index=i, goal=task["goal"], child=child,
            parent_agent=self.parent_agent, **self._owner)

    def child_built(self) -> None:
        """The newest child is fully set up: list it as queued, then start every child that may start now."""
        _, task, child = self.children[-1]
        may_leave = self._may_leave and not any(
            getattr(c, "_inherit_mode", None) == "fork" for _, _, c in self.children)  # a fork child stays here
        # Another process would rebuild this child from its task and run it: no stop is accepted until that is settled.
        child._delegate_may_leave = may_leave
        _register_child(child, self.parent_agent, task["goal"], status="queued", **self._owner)
        if self.started:
            # A running sibling may have re-resolved the process-global tool names this build saved as the parent's.
            self.children[-1][2]._delegate_saved_tool_names = getattr(
                self.children[0][2], "_delegate_saved_tool_names", None)
        if not self._early or may_leave:
            return
        if not self.started and not self._admit():
            return
        try:
            for i, task, child in self.children:
                if i not in self.started:
                    self._start(i, task, child)
            self.notices.watch(self.started)
        except BaseException:
            self.discard()
            raise

    def _admit(self) -> bool:
        if self.admission is not None:
            try:
                self.admission.note_delegation(self.live_deleg_id)  # a lost reply must not respawn them
            except Exception:  # health: allow BLE001 -- retried, and reported, once every child is built
                logger.debug("delegate_task: receipt unwritable; not starting children early", exc_info=True)
                return False
        if self.batch_owned:
            # The approval transport a background unit gets at dispatch: these children outlive the turn.
            key, _ = _resolve_async_session_key(self.parent_agent, self._ui_session_id)
            self._lease = notify_lease.acquire(key)
        return True

    def _start(self, i: int, task: dict[str, Any], child: Any) -> None:
        child._delegate_may_leave = False
        if self.batch_owned:
            child._delegation_unit_id = self.unit_id  # the run's durable record names the unit that reports it
        if self.join_late:
            child._delegate_join_late = True
        token = notify_lease._current.set(self._lease) if self._lease is not None else None
        try:
            self.started[i] = self.future(i, task, child)
        finally:
            if token is not None:
                notify_lease._current.reset(token)

    def leaving(self, runtime: Any) -> None:
        """Where the unit runs is settled: in another process (*runtime* is set), so these copies are not its live
        children, or here, so a queued one can be stopped."""
        self._left = runtime is not None
        for _, _, child in self.children:
            if self._left:
                drop_queued_child(child)
            else:
                child._delegate_may_leave = False

    def states(self) -> list[str]:
        """Each task's state for the dispatch reply, aligned with its goals; ``refused``: it got no child. A unit in
        another process is only ``dispatched``."""
        built = {i: "dispatched" if self._left else child_state(child) for i, _, child in self.children}
        return [built.get(i, "refused") for i in range(self._n_tasks)]

    def release_lease(self) -> None:
        lease, self._lease = self._lease, None
        if lease is not None:
            lease.release()

    def stop(self) -> None:
        """The call fails after some children started: stop them. Each one's teardown runs when its run ends."""
        self.notices.mute()  # the call's own reply reports the failure
        if not self.started:
            return
        logger.warning("delegate_task: stopping %d child(ren) of %s started before the call failed",
                       len(self.started), self.unit_id)
        for i, _, child in self.children:
            if i in self.started:
                _signal_child_stop(child, "Delegation was not admitted")
                self._reap(child, "delegation_not_admitted")
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.release_lease()

    def discard(self) -> dict[str, str]:
        """Release every child of a failing call; the extra error fields when some had already started."""
        self.stop()
        self._discard(self.children, self.parent_agent)
        return {"note": self._note()} if self.started else {}

    def rejected(self, result: str) -> str:
        """A refused dispatch's *result*, which says nothing started: corrected when some children had."""
        if not self.started:
            return result
        return json.dumps({**json.loads(result), "started": True, "note": self._note()}, ensure_ascii=False)

    def _note(self) -> str:
        return STARTED_THEN_STOPPED.format(n=len(self.started))
