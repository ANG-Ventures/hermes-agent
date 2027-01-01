"""The live parent of a boomerang wake: the lookup of the home session's agent and the error of a wait that
found none to fork (``kanban_boomerang_wake.resolve_parent``), and what a helper that forks nothing gets of a busy one."""
from __future__ import annotations

from typing import Any


def _live_agent(runner: Any, session_key: str) -> tuple:
    """``(agent | None, busy)``: busy = the per-session TurnState slot holds a running agent
    (or the pending sentinel), the serialisation point P0.5 named; else the idle cached agent."""
    from gateway.run import _AGENT_PENDING_SENTINEL

    try:
        running = runner._running_agents.get(session_key)  # noqa: SLF001
    except Exception:
        running = None
    if running is not None:
        return (None if running is _AGENT_PENDING_SENTINEL else running), True
    cache, lock = getattr(runner, "_agent_cache", None), getattr(runner, "_agent_cache_lock", None)
    if cache is None:
        return None, False
    if lock is not None:
        with lock:
            hit = cache.get(session_key)
    else:
        hit = cache.get(session_key)
    agent = hit[0] if isinstance(hit, tuple) and hit else hit
    return (None if agent is _AGENT_PENDING_SENTINEL else agent), False


def route_view(agent: Any) -> Any:
    """A snapshot of a busy agent with no history, for a helper on a model of its own (t_cb78318b). That helper is a
    fresh child and reads none. With none here, its last resort (a fork on the parent's model) is refused
    ``turn_complete`` and the wake goes to the chat, never a fork of rows no cache holds. None: the route lock is held."""
    from agent.route_snapshot import snapshot_parent

    try:
        view = snapshot_parent(agent)
    except RuntimeError:
        return None
    view._session_messages, view._fork_turn_prefix, view._fork_compacted_prefix = [], None, None
    return view


class ParentStillBusy(RuntimeError):
    """The live parent could not be forked within the wait: no helper ran, the wake itself is re-delivered."""

    def __init__(self, wait_s: float):
        super().__init__(f"live parent not forkable after {wait_s:.0f} s (mid-turn with no complete turn, or still "
                         "starting); no fold of a live parent")
        self.wait_s = wait_s


class ParentWaitStopped(RuntimeError):
    """The gateway began shutting down while a wake waited for its live parent: the claim stays open
    for the next boot's reconcile, as for a child interrupted by the shutdown (t_8e5ac5a5 r2)."""
