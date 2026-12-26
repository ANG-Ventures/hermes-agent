"""Local files a session host may fetch by reference (contract section 4, "Inbound media")."""

from __future__ import annotations

import secrets
import time
from pathlib import Path
from typing import Callable

#: Longer than the contract's "about an hour": a frame replayed to a host that was away still names its files.
KEEP_S = 24 * 3600.0


class MediaShelf:
    """Unguessable ids for files already on disk. The files belong to the platform adapter's cache, not to us."""

    def __init__(self, keep_s: float = KEEP_S, now: Callable[[], float] = time.monotonic) -> None:
        self._keep_s, self._now = keep_s, now
        self._files: dict[str, tuple[Path, float]] = {}  # in the order they expire

    def put(self, path: str | Path) -> str:
        now = self._now()
        while self._files and next(iter(self._files.values()))[1] <= now:
            del self._files[next(iter(self._files))]
        media_id = secrets.token_hex(16)
        self.put_back(media_id, path)
        return media_id

    def put_back(self, media_id: str, path: str | Path) -> None:
        """*path* under an id given out before: an event kept over a restart still names it."""
        self._files[media_id] = (Path(path), self._now() + self._keep_s)

    def get(self, media_id: str) -> Path | None:
        path, expires = self._files.get(media_id, (None, 0.0))
        return path if path is not None and expires > self._now() and path.is_file() else None
