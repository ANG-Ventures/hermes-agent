"""No automatic garbage collection while this process holds a lock other processes wait for: a state.db write or
the cron jobs lock.

A full collection stops every thread of the process. On a large gateway heap that is 2-33 s, and when it starts inside a
write transaction the lock stays held for all of it, so every other process waits too (t_ab37987a: on 2026-12-31 all 32
``_append_chunk`` holds of 5 s and more were one such pause each; t_0bc4cc90: so were the cron jobs lock's 30 s
timeouts outside a deploy, one pause of 28-44 s each). A collection that falls due inside a hold runs right
after it instead: the counters keep counting while collection is off. An explicit ``gc.collect()`` is not affected.
Writes of several stores can overlap without a gap, so collection is off for at most about ``MAX_OFF_S`` at a time.
"""

from __future__ import annotations

import gc
import os
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Optional

MAX_OFF_S = 10.0  # then the next write turns collection on again, until no write is open

_lock = threading.Lock()
_holds = 0
_off_since: Optional[float] = None  # turned off by this module: a process that runs with collection off keeps it off


@contextmanager
def automatic_collection_held() -> Generator[None, None, None]:
    """Automatic collection is off inside the block, in every thread; blocks of several stores may overlap."""
    global _holds, _off_since
    with _lock:
        _holds += 1
        if _holds == 1 and gc.isenabled():
            gc.disable()
            _off_since = time.monotonic()
        elif _off_since is not None and time.monotonic() - _off_since > MAX_OFF_S:
            _off_since = None
            gc.enable()
    try:
        yield
    finally:
        with _lock:
            _holds -= 1
            if _holds == 0 and _off_since is not None:
                _off_since = None
                gc.enable()


def _reset_after_fork() -> None:
    """The holds of the parent's other threads do not exist in the child."""
    global _lock, _holds, _off_since
    _lock = threading.Lock()
    if _off_since is not None:
        gc.enable()
    _holds, _off_since = 0, None


if hasattr(os, "register_at_fork"):  # POSIX only
    os.register_at_fork(after_in_child=_reset_after_fork)
