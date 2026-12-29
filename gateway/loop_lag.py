"""Event-loop lag and garbage-collector pauses of the running gateway, as log lines.

The liveness watchdog (``gateway/shutdown_watchdog.py``) reports only stalls of 10 s and more. This meter shows the
ones below that: every minute ``PHASE=loop_lag`` with the lateness of a timer on the loop, and ``PHASE=gc_pause`` for
each full collection that held every thread for more than 100 ms. It measures and logs, nothing else.
"""
from __future__ import annotations

import asyncio
import gc
import logging
import threading
import time
from collections import deque
from typing import Any, Optional

logger = logging.getLogger(__name__)

SAMPLE_INTERVAL_S = 0.2
REPORT_INTERVAL_S = 60.0
LAG_OVER_MS = 200.0
GC_PAUSE_MIN_MS = 100.0
FULL_GENERATION = 2


def _percentile(ordered: list[float], q: float) -> float:
    """The value at rank ``q`` (0..1) of a non-empty sorted list."""
    return ordered[round(q * (len(ordered) - 1))]


class LoopLagMeter:
    """Armed on construction; :meth:`stop` disarms it. Both run on the loop's thread."""

    def __init__(self, loop: asyncio.AbstractEventLoop, *, interval: float = SAMPLE_INTERVAL_S,
                 report_every: float = REPORT_INTERVAL_S) -> None:
        self._loop, self._interval, self._report_every = loop, interval, report_every
        self._lags_ms: list[float] = []
        self._gc_started: Optional[float] = None
        # Filled inside the collector, logged by the next tick: a collection can start while its thread holds a
        # logging or queue lock, so logging from the callback could deadlock.
        self._gc_pauses: deque[tuple[int, float, int, str]] = deque()
        self._window_started = time.monotonic()
        gc.callbacks.append(self._on_gc)
        self._schedule()

    def stop(self) -> None:
        self._timer.cancel()
        if self._on_gc in gc.callbacks:
            gc.callbacks.remove(self._on_gc)

    def _schedule(self) -> None:
        self._due = time.monotonic() + self._interval
        self._timer = self._loop.call_later(self._interval, self._tick)

    def _tick(self) -> None:
        now = time.monotonic()
        self._lags_ms.append(max(0.0, now - self._due) * 1000)
        self._log_gc_pauses()
        if now - self._window_started >= self._report_every:
            self._log_window(now)
        self._schedule()  # from now, not from the missed due time: one stall is one sample

    def _log_window(self, now: float) -> None:
        lags = sorted(self._lags_ms)
        logger.info(
            "PHASE=loop_lag window_s=%.0f samples=%d p50_ms=%.1f p99_ms=%.1f max_ms=%.1f over_%dms=%d",
            now - self._window_started, len(lags), _percentile(lags, 0.5), _percentile(lags, 0.99), lags[-1],
            LAG_OVER_MS, sum(lag > LAG_OVER_MS for lag in lags))
        self._lags_ms, self._window_started = [], now

    def _on_gc(self, phase: str, info: dict[str, Any]) -> None:
        if info["generation"] != FULL_GENERATION:
            return
        if phase == "start":
            self._gc_started = time.perf_counter()
        elif self._gc_started is not None:
            pause_ms = (time.perf_counter() - self._gc_started) * 1000
            self._gc_started = None
            if pause_ms > GC_PAUSE_MIN_MS:
                self._gc_pauses.append(
                    (info["generation"], pause_ms, info["collected"], threading.current_thread().name))

    def _log_gc_pauses(self) -> None:
        while self._gc_pauses:
            logger.info("PHASE=gc_pause generation=%d ms=%.0f collected=%d thread=%s", *self._gc_pauses.popleft())
