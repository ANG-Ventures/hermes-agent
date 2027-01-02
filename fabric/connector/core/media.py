"""Local files a session host may fetch by reference (contract section 4, "Inbound media")."""

from __future__ import annotations

import hashlib
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from gateway.relay.media import filename_from_header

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
        self._files[media_id] = (Path(path), now + self._keep_s)
        return media_id

    def get(self, media_id: str) -> Path | None:
        path, expires = self._files.get(media_id, (None, 0.0))
        return path if path is not None and expires > self._now() and path.is_file() else None


class NotTheFile(ValueError):
    """An uploaded file that is not the one the session host's sealed line names."""


def file_of(action: Mapping[str, Any], path: Path) -> Path:
    """Blocking. The uploaded file at *path*, under the name *action* (a ``send_media``) gives it. The upload came
    beside the link, where anyone on the way could change it: only the line of the link says what the host sent.
    Raises :class:`NotTheFile` for other bytes."""
    if not action.get("sha256"):
        raise NotTheFile("the gateway named no SHA-256 for the file: it is of an older version, update both sides")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != action["sha256"]:
        raise NotTheFile("the uploaded file is not the one the gateway sent")
    name = filename_from_header(action.get("filename")) or "file"  # the upload's own name is nobody's word
    if name == path.name:
        return path
    named = path.parent / "named" / name
    named.parent.mkdir(exist_ok=True)
    named.write_bytes(data)
    return named
