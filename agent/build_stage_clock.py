"""Per-stage wall and thread-CPU timing for agent builds and system-prompt builds.

A slow first turn can spend many seconds inside ``init_agent`` or ``build_system_prompt_parts``
with no log line saying which stage held the time. ``BuildStageClock`` records, per stage, the
wall time and the calling thread's own CPU time (``time.thread_time()``) and logs ONE line when
the whole build took ``SLOW_BUILD_S`` or more (a prompt build, once per session, is always logged, so
that the share of slow ones can be read):

    PHASE=agent_build_stages session=<id> platform=<p> total_ms=.. cpu_ms=.. stages=tools:wall=..,cpu=..;...

Wall far above CPU means the thread was waiting (interpreter lock, a lock, I/O); wall close to
CPU means the work itself was slow. Laps (``lap``) are consecutive and add up to the total.
``substage`` spans run INSIDE a lap (e.g. ``tools.checks`` inside ``tools``) and are named with
their parent prefix so nobody adds them to the total; sub-spans under ``SUB_FLOOR_MS`` are left
out of the line. Same-named sub-spans are summed (``n=`` counts them).

Fail-open: every timer operation swallows its own exceptions, so timing can never change or
break the build it measures.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Builds faster than this log nothing (normal turns add no noise). Not a config knob by design.
SLOW_BUILD_S = 1.0
# Sub-spans (probes, nested parts) shorter than this are omitted from the line.
SUB_FLOOR_MS = 10.0

_local = threading.local()


def _now() -> Tuple[float, float]:
    return time.perf_counter(), time.thread_time()


class BuildStageClock:
    """Consecutive laps plus nested sub-spans for one build on one thread."""

    def __init__(self, phase: str, *, slow_s: Optional[float] = None) -> None:
        self.phase, self._slow_s = phase, slow_s
        self._ok = True
        self._laps: List[Tuple[str, float, float]] = []
        self._subs: Dict[str, list] = {}
        try:
            self._start = self._last = _now()
        except Exception:
            self._ok = False

    # -- recording ---------------------------------------------------------------------------
    def lap(self, name: str) -> None:
        """Close the stage that ran since the previous lap (or the start) as ``name``."""
        if not self._ok:
            return
        try:
            now = _now()
            self._laps.append((name, now[0] - self._last[0], now[1] - self._last[1]))
            self._last = now
        except Exception:
            self._ok = False

    def _add_sub(self, name: str, start: Tuple[float, float]) -> None:
        if not self._ok:
            return
        try:
            now = _now()
            acc = self._subs.setdefault(name, [0.0, 0.0, 0])
            acc[0] += now[0] - start[0]
            acc[1] += now[1] - start[1]
            acc[2] += 1
        except Exception:
            self._ok = False

    # -- activation (lets nested code record sub-spans without plumbing) ----------------------
    # One active clock per thread, no stack: a build that raises before ``finish`` leaves its clock
    # here until the next build replaces it, which costs a few bounded sub-span sums and nothing else.
    def activate(self) -> "BuildStageClock":
        try:
            _local.clock = self
        except Exception:
            self._ok = False
        return self

    def deactivate(self) -> None:
        try:
            if getattr(_local, "clock", None) is self:
                _local.clock = None
        except Exception:
            pass

    # -- output ------------------------------------------------------------------------------
    def render(self) -> Optional[str]:
        """The stages field, or None when the clock broke or the build was fast."""
        if not self._ok:
            return None
        total_wall = self._last[0] - self._start[0]
        if total_wall < (SLOW_BUILD_S if self._slow_s is None else self._slow_s):
            return None
        parts = [f"{n}:wall={w * 1000:.0f},cpu={c * 1000:.0f}" for n, w, c in self._laps]
        for n, (w, c, k) in self._subs.items():
            if w * 1000 >= SUB_FLOOR_MS:
                parts.append(f"{n}:wall={w * 1000:.0f},cpu={c * 1000:.0f}" + (f",n={k}" if k > 1 else ""))
        total_cpu = self._last[1] - self._start[1]
        return f"total_ms={total_wall * 1000:.0f} cpu_ms={total_cpu * 1000:.0f} stages={';'.join(parts)}"

    def finish(self, session: object = None, **fields: object) -> None:
        """Deactivate and log one INFO line when the build took ``slow_s`` (default ``SLOW_BUILD_S``) or more.

        The total ends at the last ``lap``; call ``lap`` for the final stage first."""
        self.deactivate()
        try:
            body = self.render()
            if body is None:
                return
            extra = "".join(f" {k}={v if v not in (None, '') else '-'}" for k, v in fields.items())
            logger.info("PHASE=%s session=%s%s %s", self.phase, session or "-", extra, body)
        except Exception:
            pass


def active_clock() -> Optional[BuildStageClock]:
    try:
        return getattr(_local, "clock", None)
    except Exception:
        return None


@contextlib.contextmanager
def substage(name: str):
    """Time the enclosed block into the active clock on this thread, if any. Never raises its
    own errors; exceptions from the block propagate unchanged."""
    clock = active_clock()
    start = None
    if clock is not None:
        try:
            start = _now()
        except Exception:
            start = None
    try:
        yield
    finally:
        if clock is not None and start is not None:
            clock._add_sub(name, start)
