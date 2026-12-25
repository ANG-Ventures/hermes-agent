"""The live parent of a boomerang wake: the lookup of the home session's agent and the error of a wait that
found none to fork (``kanban_boomerang_wake.resolve_parent``)."""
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


class ParentStillBusy(RuntimeError):
    """The live parent could not be forked within the wait: no helper ran, the wake itself is re-delivered."""

    def __init__(self, wait_s: float):
        super().__init__(f"live parent not forkable after {wait_s:.0f} s (mid-turn with no complete turn, or still "
                         "starting); no fold of a live parent")
        self.wait_s = wait_s
