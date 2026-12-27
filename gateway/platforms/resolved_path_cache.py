"""Short-lived cache of resolved path lists, for the media-delivery denylist.

The denylist is thousands of paths on a many-profile install (homes x credential files, every
board db). Resolving all of them for every media path held the gateway loop for 44 s on
2026-12-27: each ``lstat`` inside ``realpath`` gives up the GIL and waits to get it back.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

logger = logging.getLogger(__name__)

RESOLVED_PATHS_TTL_SECONDS = 60.0
_MAX_ENTRIES = 8  # a list that changed (new profile or board) leaves its old entry behind


class ResolvedPathCache:
    """Resolved form of a set of paths, refreshed once it is ``ttl`` seconds old.

    Keyed on the unresolved paths in any order, so every profile home that yields the same set
    shares one entry, and a profile or board that appears is resolved on the next call. The TTL
    only bounds when a retargeted symlink is looked at again.

    Some callers are on the event loop, so one that finds an entry, however old, is answered from
    it at once: an expired entry is refreshed on a thread of its own. Only a caller that finds no
    entry at all waits for the filesystem. The lock is never held while resolving.
    """

    def __init__(self, ttl: float = RESOLVED_PATHS_TTL_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[frozenset[Path], tuple[float, tuple[Path, ...]]] = {}
        self._resolving: dict[frozenset[Path], threading.Event] = {}  # set when that pass ends

    def get(self, paths: Iterable[Path], resolve: Callable[[Path], Path | None]) -> tuple[Path, ...]:
        """``resolve(p)`` for each path, dropping the ones it returns None for."""
        key = frozenset(paths)
        while True:
            with self._lock:
                entry = self._entries.get(key)
                running = self._resolving.get(key)
                owner = running is None and (entry is None or self._clock() >= entry[0])
                if owner:
                    self._resolving[key] = threading.Event()
            if entry is not None:
                if owner:
                    self._resolve_in_background(key, resolve)
                return entry[1]
            if running is None:
                return self._resolve(key, resolve)
            running.wait()  # another caller's first pass over the same paths

    def _resolve(self, key: frozenset[Path], resolve: Callable[[Path], Path | None]) -> tuple[Path, ...]:
        """Run the pass this caller owns and publish it."""
        try:
            expires = self._clock() + self._ttl
            targets = tuple(r for p in key if (r := resolve(p)) is not None)
            with self._lock:
                self._entries.pop(key, None)  # re-inserted last: the first entry is the stalest
                self._entries[key] = (expires, targets)
                while len(self._entries) > _MAX_ENTRIES:
                    del self._entries[next(iter(self._entries))]
            return targets
        finally:
            self._end_pass(key)

    def _resolve_in_background(self, key: frozenset[Path], resolve: Callable[[Path], Path | None]) -> None:
        try:
            threading.Thread(target=self._resolve, args=(key, resolve), name="resolved-paths", daemon=True).start()
        except RuntimeError:  # out of threads: the old entry stands and the next call tries again
            self._end_pass(key)
            logger.warning("resolved-path refresh could not start a thread", exc_info=True)

    def _end_pass(self, key: frozenset[Path]) -> None:
        with self._lock:
            self._resolving.pop(key).set()


def _warm_media_denylist() -> int:
    from gateway.platforms import base  # late: base imports this module
    base._path_under_denied_prefix(Path("/"))  # the check itself, so what it looks up is what gets cached
    return len(base._media_delivery_denied_paths())


async def warm_media_denylist() -> None:
    """Resolve the media-delivery denylist at boot, off the loop, so that no reply pays for the
    first pass (a streamed reply checks it on the event loop). Never raises."""
    started = time.monotonic()
    try:
        count = await asyncio.to_thread(_warm_media_denylist)
    except Exception:
        logger.warning("Media denylist warm-up failed; the first check resolves it", exc_info=True)
    else:
        logger.info("Media denylist warmed: %d paths in %.1fs", count, time.monotonic() - started)
