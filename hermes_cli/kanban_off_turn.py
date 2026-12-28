"""Best-effort board calls that must not hold a worker's turn (t_49f10888).

Waiting for the board's write lock can take 720 s (120 s busy timeout, 6 tries); the turn liveness watchdog kills a
turn after 600 s without activity. A heartbeat keeps that long wait, so under a busy board it lands as often as it
did on the turn and no claim goes stale sooner, but the wait is on a thread of its own.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

from agent.memory_provider import spawn_context_thread

logger = logging.getLogger(__name__)

TURN_WAIT_SECONDS = 2.0     # the most a turn waits for one call


class OffTurn:
    """Runs one call at a time on a daemon thread, under the caller's contextvars."""

    def __init__(self, name: str):
        self._name, self._in_flight = name, threading.Lock()

    @property
    def busy(self) -> bool:
        return self._in_flight.locked()

    def run(self, call: Callable[[], Any]) -> Optional[Any]:
        """``call()``'s answer if it comes within ``TURN_WAIT_SECONDS``. None when it is late (it still finishes),
        when it raised, or when the previous call is still running (this one is skipped)."""
        if not self._in_flight.acquire(blocking=False):
            return None
        answer: list[Any] = []

        def body() -> None:
            try:
                answer.append(call())
            except Exception:
                logger.debug("%s failed", self._name, exc_info=True)
            finally:
                self._in_flight.release()

        try:
            thread = spawn_context_thread(body, name=self._name)
            thread.start()
        except RuntimeError:        # no thread to be had: skipped, the next one carries the news
            self._in_flight.release()
            return None
        thread.join(TURN_WAIT_SECONDS)
        return answer[0] if answer else None
