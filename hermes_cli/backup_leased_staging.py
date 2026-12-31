"""Staging folders of an import, a restore, a pack and an export: marked with their own name, and locked while the run
that made one lives, so that the next run removes what a killed one left and nothing else."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator, Optional

from hermes_cli.backup_staging import _lock

_WHOLE_PREFIX, _MEMBER_PREFIX = ".state-whole-", ".import-session-"
PACK_PREFIX, EXPORT_PREFIX = ".transfer-pack-", "hermes-export-"
STAGING_MARK = ".hermes-staging"
_STAGING_KEPT_S = 24 * 3600  # a folder of a release that held no lock on its marker may be a running import's


def mark_staging(folder: Path) -> None:
    """Write into a staging folder this code made the marker that says so: the folder's own name. A folder that
    a kill left is known by it, never by its name alone."""
    (folder / STAGING_MARK).write_bytes(os.fsencode(folder.name))


def is_marked(folder: Path) -> bool:
    """Whether ``folder`` holds the marker ``mark_staging`` writes: this code made it, under this very name."""
    try:
        return (folder / STAGING_MARK).read_bytes() == os.fsencode(folder.name)
    except OSError:
        return False


def _leased_mark(name: str) -> bytes:
    return b" " + os.fsencode(name) + b"\nleased\n"  # the first byte is the lock's (Windows locks what it covers)


@contextmanager
def leased_staging(folder: Path, prefix: str) -> Iterator[Path]:
    """A staging folder of this run's own in ``folder``, removed when the run is done with it. Its marker is locked for
    as long as the run lives, so a later run knows a killed one's at once (``sweep_staging``). It holds copies only."""
    with tempfile.TemporaryDirectory(prefix=prefix, dir=folder) as work:
        with open(Path(work, STAGING_MARK), "x+b") as lease:
            try:
                _lock(lease)
            except OSError:  # a file system without locks: known by its age, as before
                lease.write(os.fsencode(Path(work).name))
            else:
                lease.seek(0)
                lease.write(_leased_mark(Path(work).name))
            lease.flush()
            yield Path(work)


def _abandoned(folder: Path) -> bool:
    """Whether the marker in ``folder`` is this code's own and its run is gone: nobody holds the lock on it, or, for one
    that says nothing of a lock, a day has passed."""
    with open(folder / STAGING_MARK, "r+b") as lease:
        lease.seek(1)
        if lease.read(4096) == _leased_mark(folder.name)[1:]:
            _lock(lease)  # OSError: its run is alive
            return True
        lease.seek(0)
        return (lease.read(4096) == os.fsencode(folder.name)
                and time.time() - folder.lstat().st_mtime > _STAGING_KEPT_S)


def sweep_staging(folder: Path) -> None:
    """Remove from ``folder`` the staging folders killed runs left: those of this user, with a prefix this code gives and
    the marker that repeats that exact name, whose run is gone (``_abandoned``). Each holds copies only: what it was made from
    is in the home or in the archive. One listing of ``folder``; such a folder can hold a full ``state.db``."""
    with suppress(OSError):
        for entry in list(os.scandir(folder)):
            with suppress(OSError):
                if (entry.name.startswith((_WHOLE_PREFIX, _MEMBER_PREFIX, PACK_PREFIX, EXPORT_PREFIX)) and entry.is_dir(follow_symlinks=False)
                        and (not hasattr(os, "getuid") or entry.stat(follow_symlinks=False).st_uid == os.getuid())  # windows-footgun: ok
                        and _abandoned(Path(entry.path))):
                    shutil.rmtree(entry.path, ignore_errors=True)


@contextmanager
def swept_staging(prefix: str, folder: Optional[Path] = None) -> Iterator[Path]:
    """``leased_staging`` in ``folder`` (by default where temporary files go), after ``sweep_staging`` of it."""
    folder = folder or Path(tempfile.gettempdir())
    sweep_staging(folder)
    with leased_staging(folder, prefix) as work:
        yield work
