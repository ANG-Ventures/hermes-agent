"""No automatic garbage collection while this process holds a state.db write lock.

A full collection stops every thread of the process. On a large gateway heap that is 2-33 s, and when it starts inside a
write transaction the lock stays held for all of it, so every other process waits too (t_ab37987a: on 2026-12-31 all 32
``_append_chunk`` holds of 5 s and more were one such pause each). A collection that falls due inside a hold runs right
after it instead: the counters keep counting while collection is off. An explicit ``gc.collect()`` is not affected.
"""

from __future__ import annotations

import gc
import os
import threading
from collections.abc import Generator
from contextlib import contextmanager

_lock = threading.Lock()
_holds = 0
_turned_off = False  # by this module: a process that runs with collection off keeps it off


@contextmanager
def automatic_collection_held() -> Generator[None, None, None]:
    """Automatic collection is off inside the block, in every thread; blocks of several stores may overlap."""
    global _holds, _turned_off
    with _lock:
        _holds += 1
        if _holds == 1 and gc.isenabled():
            gc.disable()
            _turned_off = True
    try:
        yield
    finally:
        with _lock:
            _holds -= 1
            if _holds == 0 and _turned_off:
                _turned_off = False
                gc.enable()


def _reset_after_fork() -> None:
    """The holds of the parent's other threads do not exist in the child."""
    global _lock, _holds, _turned_off
    _lock = threading.Lock()
    if _turned_off:
        gc.enable()
    _holds, _turned_off = 0, False


if hasattr(os, "register_at_fork"):  # POSIX only
    os.register_at_fork(after_in_child=_reset_after_fork)
