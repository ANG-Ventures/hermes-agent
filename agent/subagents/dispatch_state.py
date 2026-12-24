"""What a background batch tells its parent before and while its children start (t_bdeaf853): which built children
are queued, running or finished, the dispatch reply's text, and the early notice of a child that failed."""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Sequence
from functools import partial
from typing import Any, Optional

from agent.subagents.batch import _resolve_async_session_key, _waiting_on_resume
from agent.subagents.child_run import _fabricated_entry
from agent.subagents.progress import SUBAGENT_FAILURE_STATUSES, _quiet
from agent.subagents.registry import _active_subagents, _active_subagents_lock


def drop_queued_child(child: Any) -> None:
    sid = getattr(child, "_subagent_id", None)
    with _active_subagents_lock:
        record = _active_subagents.get(sid) if isinstance(sid, str) else None
        if record is not None and record.get("agent") is child and record.get("status") == "queued":
            del _active_subagents[record["subagent_id"]]


def child_state(child: Any) -> str:
    """``queued``, ``running`` or ``finished`` for a built child of a dispatched unit, read from the live registry."""
    sid = getattr(child, "_subagent_id", None)
    if not isinstance(sid, str) or not sid:
        return "queued"  # never listed: nothing proves that it started
    with _active_subagents_lock:
        record = _active_subagents.get(sid)
        if record is None or record.get("agent") is not child:
            return "finished"
        return "queued" if record.get("status") == "queued" else "running"


def dispatch_note(states: list[str]) -> str:
    """The dispatch reply's text. It says ``running`` only for a child whose run has started."""
    states = [s for s in states if s != "refused"]  # no child: listed under "refused"
    if len(states) == 1:
        lead = {"queued": "Subagent is queued in the background and has not started yet.",
                "running": "Subagent is running in the background.",
                "finished": "Subagent was dispatched in the background and its run has already ended.",
                }.get(states[0], "Subagent was dispatched to its own background process.")
        return (f"{lead} You and the user can keep working; its full result re-enters the conversation as a "
                "new message when it finishes. Do not wait or poll — just continue.")
    counts = ", ".join(f"{states.count(s)} {s}" for s in dict.fromkeys(states))
    return (f"{len(states)} subagents were dispatched in the background ({counts}). You and the user can keep "
            "working; they wait on each other and their consolidated results re-enter the conversation as a "
            "single message once ALL of them finish. Do not wait or poll — just continue.")


class FailureNotices:
    """Tells the parent of a detached batch about a failed child when it fails, not when the last sibling ends
    (t_bdeaf853). Until the batch joins, siblings may still be building and the unit is not registered yet: the
    child's future reports it, with the routing captured here on the parent's thread. From then on the join does."""

    def __init__(self, enabled: bool, unit_id: str, task_list: list[dict[str, Any]], parent_agent: Any, *,
                 origin_ui_session_id: str, origin_session_id: str, live_paths: list, show_paths: bool,
                 refused: Sequence[dict[str, Any]] = (), **fields: Any) -> None:
        self.unit_id, self.n_tasks, self.live_paths = unit_id, len(task_list), live_paths if show_paths else []
        self._refused = refused  # the caller's live list: these tasks get no child
        self._lock, self._reported, self._watched = threading.Lock(), set(), set()
        self._joining = threading.Event()
        self._origin: Optional[dict[str, Any]] = None
        if enabled and self.n_tasks > 1:
            from agent.subagents.background import _capture_routing_origin
            session_key, ui_session_id = _resolve_async_session_key(parent_agent, origin_ui_session_id)
            self._origin = {
                **_capture_routing_origin(), "session_key": session_key, "origin_ui_session_id": ui_session_id,
                "origin_session_id": origin_session_id, "parent_session_id": getattr(parent_agent, "session_id", None),
                "goal": task_list[0]["goal"], "goals": [t["goal"] for t in task_list], "dispatched_at": time.time(),
                **fields}

    def watch(self, started: dict[int, Any]) -> None:
        """Report each child in ``started`` (index -> future, the caller's live dict) that fails before the join."""
        if self._origin is None:
            return
        for i in started.keys() - self._watched:
            self._watched.add(i)
            # In the caller's context, as the run itself: its profile decides what the notice redacts.
            started[i].add_done_callback(partial(contextvars.copy_context().run, self._ended_early, i, started))

    def _ended_early(self, i: int, started: dict[int, Any], future: Any) -> None:
        if self._joining.is_set() or future.cancelled():
            return
        exc = future.exception()
        entry = future.result() if exc is None else _fabricated_entry(i, "error", str(exc), None)
        siblings = [f for k, f in list(started.items()) if k != i]
        if len(siblings) + 1 + len(self._refused) < self.n_tasks or any(not f.done() for f in siblings):
            self.report(entry)

    def join_started(self) -> None:
        self._joining.set()

    def mute(self) -> None:
        """The call failed: its reply says so, and nothing more may arrive from it."""
        with self._lock:  # a report under way is queued before this returns; none follows
            self._origin = None

    def report(self, entry: dict[str, Any]) -> None:
        index = entry.get("task_index")
        if entry.get("status") not in SUBAGENT_FAILURE_STATUSES or _waiting_on_resume(entry):
            return
        with self._lock, _quiet("task failure notice failed", exc_info=True):
            origin = self._origin
            if origin is None or index in self._reported:
                return
            self._reported.add(index)
            from agent.subagents.background import push_task_failure_notice
            path = self.live_paths[index] if isinstance(index, int) and index < len(self.live_paths) else None
            push_task_failure_notice(self.unit_id, {**entry, **({"live_transcript": path} if path else {})},
                                     n_tasks=self.n_tasks, origin=None if self._joining.is_set() else origin)
