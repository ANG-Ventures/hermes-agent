"""Work on large values cut into pieces, for a process with many threads.

One C call keeps the GIL until it returns, so a single call over megabytes stops every other thread. Between
two pieces a waiting thread gets its turn. The reverse also costs: a call that RELEASES the GIL waits a switch
interval per runnable thread to get it back, so many small releases are as slow as one long hold.
:func:`short_switch_interval` shortens that wait for work made of many small releases.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import marshal
import sys
import threading
from collections.abc import Iterator
from typing import Any

# A tenth of CPython's 5 ms. Measured 2026-12-30 (t_28214568): one tick of the kanban dispatcher (some 27,000 short
# file and database calls, 1.3 s of CPU) beside two busy threads took 46.8 s at 5 ms, 9.0 s at 0.5 ms, 7.8 s at 0.1 ms.
SHORT_SWITCH_INTERVAL_S = 0.0005
_short_lock = threading.Lock()
_short_callers = 0
_interval_before = 0.0


@contextlib.contextmanager
def short_switch_interval() -> Iterator[None]:
    """While a caller is inside, the interpreter's threads change over every :data:`SHORT_SWITCH_INTERVAL_S`.

    The interval is the process's, so callers on several threads are counted: the first one in shortens it and the
    last one out puts back what it was. An interval that is already shorter is left alone."""
    global _short_callers, _interval_before
    with _short_lock:
        if not _short_callers:
            _interval_before = sys.getswitchinterval()
            if _interval_before > SHORT_SWITCH_INTERVAL_S:
                sys.setswitchinterval(SHORT_SWITCH_INTERVAL_S)
        _short_callers += 1
    try:
        yield
    finally:
        with _short_lock:
            _short_callers -= 1
            if not _short_callers and _interval_before > SHORT_SWITCH_INTERVAL_S:
                sys.setswitchinterval(_interval_before)


def sha256_hex(data: bytes) -> str:
    """sha256 fed in chunks below 2048 bytes, the size from which hashlib releases the GIL.

    In a busy gateway hashing 256 delegation records took 10 s instead of 4 ms (t_f27172df)."""
    digest = hashlib.sha256()
    view = memoryview(data)
    for start in range(0, len(view), 2047):
        digest.update(view[start:start + 2047])
    return digest.hexdigest()


def copy_json(value: Any) -> Any:
    """Private copy of a JSON-native value (a marshal round trip is ~3x faster than deepcopy)."""
    try:
        return marshal.loads(marshal.dumps(value))  # noqa: S302 -- reads only what it just wrote
    except (ValueError, TypeError):  # a value that is not JSON-native
        return copy.deepcopy(value)


def copy_json_by_item(value: dict[str, Any], key: str) -> dict[str, Any]:
    """``copy_json`` of a dict whose bulk is the dict under ``key``, one of that dict's items at a time."""
    return {
        name: {k: copy_json(v) for k, v in part.items()} if name == key else copy_json(part)
        for name, part in value.items()
    }
