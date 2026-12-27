"""Short-lived cache of resolved path lists, for the media-delivery denylist.

The denylist is thousands of paths on a many-profile install (homes x credential files, every
board db). Resolving all of them for every media path held the gateway loop for 44 s on
2026-12-27: each ``lstat`` inside ``realpath`` gives up the GIL and waits to get it back.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

RESOLVED_PATHS_TTL_SECONDS = 60.0


class ResolvedPathCache:
    """Resolved form of a path list, reused for ``ttl`` seconds.

    Keyed on the unresolved list itself, so a caller serving another profile home gets its own
    entry and a profile or board that appears is resolved on the next call. The TTL only bounds
    how long a retargeted symlink keeps its old target.
    """

    def __init__(self, ttl: float = RESOLVED_PATHS_TTL_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[tuple[Path, ...], tuple[float, tuple[Path, ...]]] = {}

    def get(self, paths: Iterable[Path], resolve: Callable[[Path], Path | None]) -> tuple[Path, ...]:
        """``resolve(p)`` for each path, dropping the ones it returns None for."""
        key = tuple(paths)
        # Held while resolving: concurrent misses wait for one pass instead of each running their own.
        with self._lock:
            now = self._clock()
            entry = self._entries.get(key)
            if entry is None or now >= entry[0]:
                self._entries = {k: e for k, e in self._entries.items() if now < e[0]}
                entry = (now + self._ttl, tuple(r for p in key if (r := resolve(p)) is not None))
                self._entries[key] = entry
            return entry[1]
