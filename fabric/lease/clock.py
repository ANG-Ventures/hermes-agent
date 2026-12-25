"""The clock the lease stops are measured on: seconds that keep counting while the computer sleeps.

``time.monotonic()`` stops during sleep on Linux (CLOCK_MONOTONIC) and on macOS (mach_absolute_time). A laptop
that slept for ten minutes would then still believe its last renewal was seconds ago, and take its first step
after the wake while the session had long been granted to another computer.

Linux: CLOCK_BOOTTIME. macOS: ``clock_gettime(CLOCK_MONOTONIC)``, which clock_gettime(3) there describes as
continuing to increment while the system is asleep (unlike CLOCK_UPTIME_RAW). Elsewhere: ``time.monotonic``.

``python -m fabric.lease.clock --watch 180`` is the check for a computer that sleeps: start it, sleep the computer
for a minute, wake it. It reports how much of the sleep each clock counted.
"""
from __future__ import annotations

import argparse
import time
from typing import Callable


def sleep_counting_clock() -> Callable[[], float]:
    clock_id = getattr(time, "CLOCK_BOOTTIME", None)
    if clock_id is None and hasattr(time, "clock_gettime"):
        clock_id = time.CLOCK_MONOTONIC
    if clock_id is None:
        return time.monotonic
    return lambda: time.clock_gettime(clock_id)


def watch(seconds: float, wall: Callable[[], float] = time.time, pause: Callable[[float], None] = time.sleep) -> str:
    """Sample the wall clock, ``time.monotonic`` and the lease clock once a second for *seconds*; the verdict line
    says how much of the largest gap in wall time (the sleep) each of the two counted."""
    lease = sleep_counting_clock()
    first = previous = (wall(), time.monotonic(), lease())
    gap = (0.0, 0.0, 0.0)
    while previous[0] - first[0] < seconds:
        pause(1.0)
        sample = (wall(), time.monotonic(), lease())
        step = tuple(b - a for a, b in zip(previous, sample))
        if step[0] > gap[0]:
            gap = step
        previous = sample
    verdict = "ok" if gap[0] < 5 or gap[2] >= gap[0] - 2 else "FAIL: the lease clock did not count the sleep"
    return (f"largest gap {gap[0]:.1f} s by the wall clock: time.monotonic counted {gap[1]:.1f} s, "
            f"the lease clock {gap[2]:.1f} s: {verdict}" + ("" if gap[0] >= 5 else " (the computer did not sleep)"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Does the lease clock count the time this computer sleeps?")
    parser.add_argument("--watch", type=float, default=180.0, metavar="SECONDS")
    line = watch(parser.parse_args(argv).watch)
    print(line)
    return 1 if "FAIL" in line else 0


if __name__ == "__main__":
    raise SystemExit(main())
