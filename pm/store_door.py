"""The one door through which gc deletes from ``tools/`` and PM records what it installed there.

``tools/`` also holds tools put there by hand, so a tree may go only when its bytes, as they are on
disk now, have a digest PM recorded when it installed them. A name, a mark, a stage pin or a facts row
only says which digest to compare with; without a digest that matches, the tree stays.

The store directory is opened once and every change is made on a name relative to it, never through a
link. Windows has no such calls: there the names are paths under the store, checked for links first.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pm.filesystem import is_junction, remove_tree
from pm.store import digest_matches, entry_component, is_os_metadata

# Holds one file per tool PM installed: named like the entry, holding the digest of its bytes. Beside
# the entries, because a file inside one would change the digest other checkouts' releases verify.
MARKS = ".installed-by-pm"
SET_ASIDE_PREFIX = ".reclaim-"

_RELATIVE = {os.open, os.stat, os.rename, os.unlink} <= os.supports_dir_fd and hasattr(os, "O_DIRECTORY")


@dataclass(frozen=True)
class OnDisk:
    """What is on disk for one name after :func:`change`."""

    path: Path | None  # the tree or mark that is there; None when nothing is
    error: str = ""  # why the change was not made, or not whole
    owned: bool = True  # False: a tree not deleted because its bytes are not what PM installed


@dataclass(frozen=True)
class _Folder:
    """An open directory; ``fd`` is None where names cannot be used relative to one."""

    path: Path
    fd: int | None

    def _at(self, name: str) -> tuple:
        return (self.path / name, None) if self.fd is None else (name, self.fd)

    def lstat(self, name: str) -> os.stat_result | None:
        target, fd = self._at(name)
        try:
            return os.stat(target, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def directory(self, name: str) -> os.stat_result | None:
        """*name*'s stat when it is a directory itself, not a link to one."""
        found = self.lstat(name)
        return found if found and stat.S_ISDIR(found.st_mode) and not is_junction(self.path / name) else None

    @contextmanager
    def folder(self, name: str) -> Iterator[_Folder]:
        if self.fd is None:
            if self.directory(name) is None:
                raise NotADirectoryError(f"{self.path / name} is not a real directory")
            yield _Folder(self.path / name, None)
            return
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
        try:
            yield _Folder(self.path / name, fd)
        finally:
            os.close(fd)

    def mkdir(self, name: str) -> None:
        target, fd = self._at(name)
        os.mkdir(target, dir_fd=fd)

    def rename(self, name: str, to: str) -> None:
        (source, fd), (target, _fd) = self._at(name), self._at(to)
        os.replace(source, target, src_dir_fd=fd, dst_dir_fd=fd)

    def unlink(self, name: str) -> None:
        target, fd = self._at(name)
        os.unlink(target, dir_fd=fd)

    def remove_tree(self, name: str) -> None:
        if self.fd is None:
            remove_tree(self.path / name)  # clears Windows' read-only bits
        else:
            shutil.rmtree(name, dir_fd=self.fd)

    def read(self, name: str) -> str | None:
        """The text of the regular file *name*; None when there is none."""
        found = self.lstat(name)
        if found is None or not stat.S_ISREG(found.st_mode):
            return None
        target, fd = self._at(name)
        with open(os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=fd), encoding="utf-8") as stream:
            return stream.read()

    def write(self, name: str, text: str) -> None:
        """Replace *name* with a new file; whatever *name* was is never opened."""
        temporary = f".publish-{uuid.uuid4().hex}"
        target, fd = self._at(temporary)
        try:
            with open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd), "w",
                      encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            self.rename(temporary, name)
        except BaseException:
            if self.lstat(temporary) is not None:
                self.unlink(temporary)
            raise


@contextmanager
def _open_store(root: Path) -> Iterator[_Folder]:
    """The store itself may be an operator's link to another disk; only names below it are not followed."""
    if not _RELATIVE:
        yield _Folder(root, None)
        return
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield _Folder(root, fd)
    finally:
        os.close(fd)


def _mark(store: _Folder, name: str) -> str | None:
    try:
        with store.folder(MARKS) as marks:
            return marks.read(name)
    except (OSError, ValueError):
        return None  # no mark PM can vouch for


def _is_cached_archive(entry: Path, sha256: str) -> bool:
    """A cached download is one file, and the digest PM verified it against is the entry's name."""
    files = [path for path in entry.iterdir() if not is_os_metadata(path)]
    if len(files) != 1 or not stat.S_ISREG(files[0].lstat().st_mode):
        return False
    with files[0].open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == sha256


def _owned(store: _Folder, name: str, recorded: str | None) -> bool:
    """Whether the bytes under *name* now are the ones PM installed there."""
    entry = store.path / name
    try:
        judged = store.directory(name)
        if judged is None:
            return False
        if archive := re.fullmatch(r"fetch-([a-f0-9]{64})", name):
            matches = _is_cached_archive(entry, archive[1])
        else:
            matches = any(digest_matches(entry, digest) for digest in {recorded, _mark(store, name)} if digest)
        # The bytes were read by path: they count only if that path is still the entry in the open store.
        return matches and all(now is not None and os.path.samestat(judged, now)
                               for now in (store.directory(name), entry.lstat()))
    except OSError:
        return False  # unreadable bytes prove nothing


def owned(root: Path, recorded: Mapping[str, str | None]) -> dict[str, bool]:
    """For each entry name and its digest in facts, whether :func:`change` would delete it. Writes nothing."""
    with _open_store(root) as store:
        return {name: _owned(store, name, digest) for name, digest in recorded.items()}


def _delete(store: _Folder, name: str, recorded: str | None) -> OnDisk:
    """The tree leaves its name first, so no reader finds half a tool. What a hold keeps stays set
    aside, and the next tool install clears it: half a tree matches no digest."""
    if not _owned(store, name, recorded):
        there = store.lstat(name) is not None
        return OnDisk(store.path / name if there else None, "its files are not the ones pm installed", owned=False)
    aside = f"{SET_ASIDE_PREFIX}{uuid.uuid4().hex}"
    error = ""
    try:
        store.rename(name, aside)
        store.remove_tree(aside)
    except OSError as exc:
        error = str(exc)
    for left in (name, aside):
        if store.lstat(left) is not None:
            return OnDisk(store.path / left, error or "it is still there")
    try:
        with store.folder(MARKS) as marks:
            if marks.read(name) is not None:
                marks.unlink(name)
    except (OSError, ValueError):
        pass  # a mark without its tree vouches for nothing
    return OnDisk(None)


def _write_mark(store: _Folder, name: str, digest: str) -> OnDisk:
    path = store.path / MARKS / name
    try:
        if store.directory(entry_component(name)) is None:
            return OnDisk(None)  # nothing installed under that name, nothing to mark
        if store.lstat(MARKS) is None:
            store.mkdir(MARKS)
        with store.folder(MARKS) as marks:
            there = marks.lstat(name)
            if there is not None and not stat.S_ISREG(there.st_mode):
                return OnDisk(path, f"{path} is not a regular file")
            if there is None or marks.read(name) != digest:
                marks.write(name, digest)
            return OnDisk(path)
    except (OSError, ValueError) as exc:
        return OnDisk(None, str(exc))


def change(root: Path, *, delete: Mapping[str, str | None] | None = None,
           mark: Mapping[str, str] | None = None) -> dict[str, OnDisk]:
    """Delete and mark store entries by name; returns what is on disk for each name afterwards.

    *delete* maps an entry to the digest facts recorded for it, if any; a tree whose bytes match neither
    that nor its mark is left as it is. *mark* maps an entry to the digest recorded when it was installed,
    never one taken now: the tree may have been replaced since. One name that fails does not stop the
    others. The caller holds the store lock."""
    if not root.is_dir():
        return {}
    with _open_store(root) as store:
        return {**{name: _write_mark(store, name, digest) for name, digest in (mark or {}).items()},
                **{name: _delete(store, name, recorded) for name, recorded in (delete or {}).items()}}
