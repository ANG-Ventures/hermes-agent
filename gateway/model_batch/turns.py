"""Run something in a chat BETWEEN its turns: at once when it is idle, else when its running turn ends."""

from __future__ import annotations

import asyncio
import contextvars
from typing import Any, Awaitable, Callable, Optional, TypeVar

_T = TypeVar("_T")

BUSY: Any = object()  # ``run_when_idle``: the chat is mid-turn and nothing ran


async def run_when_idle(runner: Any, session_key: str, source: Any, operation: Callable[[], Awaitable[_T]]) -> _T:
    """``await operation()`` holding the chat's session guard, as a typed command does; ``BUSY`` when a turn runs."""
    from gateway.session_context import reset_session_vars

    reset_session_vars()  # this task's context can be a copy of ANOTHER chat's
    adapter = runner._delivery_adapter_for(source)
    key = adapter._source_session_key(source)
    adapter._heal_stale_session_lock(key)
    if adapter._active_sessions.get(key) is not None or runner._is_session_running(session_key):
        return BUSY
    if adapter._session_task_is_stale(key):  # a finished owner would get the guard below healed away
        adapter._session_tasks.pop(key, None)
    guard = adapter._active_sessions[key] = asyncio.Event()
    try:
        return await operation()
    finally:
        if adapter._active_sessions.get(key) is guard:  # else a /stop or /new there took the session over
            # A held message starts its turn here: in a clean context, as from the adapter, never the caller's.
            await asyncio.create_task(adapter._drain_pending_after_session_command(key, guard),
                                      context=contextvars.Context())


def turn_mark(runner: Any, source: Any) -> Optional[tuple[Any, Any]]:
    """Identifies the turn now running in the chat, or None. A turn learns its generation after it started."""
    adapter = runner._delivery_adapter_for(source)
    active = adapter._active_sessions.get(adapter._source_session_key(source)) if adapter is not None else None
    return None if active is None else (active, getattr(active, "_hermes_run_generation", None))


def run_after_turn(runner: Any, source: Any, operation: Callable[[], Awaitable[None]], *, timeout: float) -> None:
    """Run ``operation`` once the running turn's reply is delivered, before the chat's next message is taken."""
    from gateway.session_context import reset_session_vars

    adapter = runner._delivery_adapter_for(source)
    key = adapter._source_session_key(source)

    async def clean() -> None:
        reset_session_vars()
        await operation()

    async def after_delivery() -> None:
        # A fresh task: never the adapter's session task, so /model saves before it returns instead of
        # registering a second post-delivery callback that would never fire.
        await asyncio.create_task(clean(), context=contextvars.Context())

    after_delivery.post_delivery_timeout = timeout  # ty: ignore[unresolved-attribute]
    mark = turn_mark(runner, source)
    adapter.register_post_delivery_callback(key, after_delivery, generation=mark[1] if mark else None)
