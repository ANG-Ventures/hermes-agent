"""Wait out a busy auth store while a background delegation unit resolves its credentials.

The unit resolves a route per child before that child starts, and one lock timeout there used to end the whole
batch. A holder on a loaded host keeps the lock past the 15 s wait (a nice-19 process holding it for ~40 ms of CPU
took up to 22 s at load ~190, t_93afc6de), so the unit queues for it with backoff and gives up after a budget.
"""
from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable, Optional, TypeVar

from hermes_cli.auth_constants import AuthLockTimeout

logger = logging.getLogger(__name__)

RETRY_BUDGET_SECONDS = 600.0
_BACKOFF_FIRST_S, _BACKOFF_MAX_S = 1.0, 30.0
_T = TypeVar("_T")


def auth_lock_timeout_in(exc: Optional[BaseException]) -> Optional[AuthLockTimeout]:
    """The lock timeout behind *exc*: resolvers re-raise it as a RuntimeError or ValueError."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, AuthLockTimeout):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


def with_auth_lock_retry(resolve: Callable[[], _T], *, parent: Any = None,
                         budget_seconds: float = RETRY_BUDGET_SECONDS) -> _T:
    """``resolve()``, called again after each auth-lock timeout until *budget_seconds* have passed.

    Any other failure, the last timeout, and a timeout after *parent* was interrupted propagate unchanged."""
    started, backoff, attempt = time.monotonic(), _BACKOFF_FIRST_S, 1
    while True:
        try:
            return resolve()
        except Exception as exc:
            busy = auth_lock_timeout_in(exc)
            waited = time.monotonic() - started
            if busy is None or waited >= budget_seconds or getattr(parent, "_interrupt_requested", False) is True:
                raise
            delay = min(backoff * random.uniform(0.5, 1.0), budget_seconds - waited)
            logger.warning("delegation: auth store busy (attempt %d, %.0f s so far), retrying in %.1f s: %s",
                           attempt, waited, delay, busy)
        time.sleep(delay)
        backoff, attempt = min(backoff * 2, _BACKOFF_MAX_S), attempt + 1


def call_route(resolve: Callable[[Any, Any], _T], cfg: Any, parent: Any, recorded_unit: Any) -> _T:
    """``resolve(cfg, parent)`` for a call's own route: a recorded unit waits, a live call answers its model at once."""
    return with_auth_lock_retry(lambda: resolve(cfg, parent), parent=parent,
                                budget_seconds=RETRY_BUDGET_SECONDS if recorded_unit else 0.0)
