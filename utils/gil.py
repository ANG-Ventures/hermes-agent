"""Work on large values cut into pieces, for a process with many threads.

One C call keeps the GIL until it returns, so a single call over megabytes stops every other thread. Between
two pieces a waiting thread gets its turn. The reverse also costs: a call that RELEASES the GIL waits a switch
interval per runnable thread to get it back, so many small releases are as slow as one long hold.
"""

from __future__ import annotations

import copy
import hashlib
import marshal
from typing import Any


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
