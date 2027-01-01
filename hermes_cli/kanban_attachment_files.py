"""Files of card attachments on disk: one free name, one writer.

Every writer creates its file exclusively (:func:`create_new`), so two that want the same name at the same moment get two
files, and a writer that fails deletes only the file it made. Rows, size cap and directories belong to ``kanban_db``.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, Collection, Iterable


class AttachmentTooLarge(ValueError):
    """Attachment over the size cap. A ``ValueError`` so generic 400 handlers
    still catch it while the tool/CLI can give a 413-style message."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(f"attachment exceeds {max_bytes // (1024 * 1024)} MB limit")


def collision_free_path(dest_dir: Path, safe_name: str) -> Path:
    """``foo.pdf`` -> ``foo.pdf``, ``foo (1).pdf``, ... first one that doesn't exist."""
    stem, dot, ext = safe_name.partition(".")
    candidate = safe_name
    n = 1
    while os.path.lexists(dest_dir / candidate):
        candidate = f"{stem} ({n}){dot}{ext}"
        n += 1
    return dest_dir / candidate


def unique_attachment_path(directory: Path, filename: str, used: Collection[Path]) -> Path:
    """Return a non-conflicting path under ``directory`` for ``filename``."""
    safe_name = Path(filename).name or "artifact"
    stem, suffix = Path(safe_name).stem or "artifact", Path(safe_name).suffix
    candidate = directory / safe_name
    idx = 1
    while candidate in used or os.path.lexists(candidate):
        candidate = directory / f"{stem}_{idx}{suffix}"
        idx += 1
    return candidate


def create_new(free_path: Callable[[], Path]) -> tuple[Path, BinaryIO]:
    """Create and open the file ``free_path()`` names. A name another writer takes between the look and the open is
    looked for again, never opened. So the caller may delete the returned file: this call made it."""
    while True:
        path = free_path()
        try:
            return path, path.open("xb")
        except FileExistsError:
            continue


def write_new(dest_dir: Path, safe_name: str, data: bytes) -> Path:
    """``data`` in a new file, read back to verify; no file is left when that fails."""
    path, out = create_new(lambda: collision_free_path(dest_dir, safe_name))
    try:
        with out:
            out.write(data)
        if path.read_bytes() != data:
            raise OSError("attachment write verification failed: stored bytes differ from input")
    except BaseException:
        discard((path,))
        raise
    return path


async def write_upload(upload: Any, dest_dir: Path, safe_name: str, max_bytes: int) -> tuple[Path, int]:
    """Stream ``upload`` into a new file, chunk by chunk under the cap so one upload can't fill the disk. -> path and
    size. No file is left when it is too large, cannot be written, or the client goes away."""
    path, out = create_new(lambda: collision_free_path(dest_dir, safe_name))
    total = 0
    try:
        with out:
            while chunk := await upload.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise AttachmentTooLarge(max_bytes)
                out.write(chunk)
    except BaseException:
        discard((path,))
        raise
    return path, total


def discard(paths: Iterable[Path]) -> None:
    """Best-effort delete of files the caller created."""
    for path in paths:
        with contextlib.suppress(OSError):
            Path(path).unlink(missing_ok=True)


def discard_staged(copies: Iterable[Path], attachment_dir: Path) -> None:
    """Remove staged attachment copies whose DB rows never committed; a leaked
    copy would make the retry stage ``name_1.ext`` next to an orphan."""
    discard(copies)
    with contextlib.suppress(OSError):
        attachment_dir.rmdir()


def copy_capped(src: Path, out: BinaryIO, max_bytes: int, too_large: Exception) -> None:
    """Chunked copy that raises ``too_large`` if the file grows past ``max_bytes`` mid-copy."""
    with src.open("rb") as source_file:
        copied = 0
        while chunk := source_file.read(1024 * 1024):
            copied += len(chunk)
            if copied > max_bytes:
                raise too_large
            out.write(chunk)
