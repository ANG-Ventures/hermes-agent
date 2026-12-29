"""One frozen copy per version of a provider-plugin tree, shared by every process that imports it.

``providers.plugin_reload`` imports each plugin from a frozen copy. A copy per process made every short-lived
command write and delete about 600 files and folders, and those writes wait for every other process writing to the
same volume: 0.2 s alone, over 14 s on a busy host (t_23b7c3c2).

What keeps a process on one version is unchanged: a copy is named after everything that was copied into it (path,
size, mtime and ctime of each file) and nothing writes to it once it is published, except Python's bytecode cache.
An updated tree gets another name, so a running gateway imports the new version from the new copy while objects of
the old one keep importing their late files from the old copy.

Layout, beside the private roots of ``plugin_reload``::

    runtime/provider-plugins/tree-<version of the shared helpers>/
        owner.lock                     every process using the root holds it shared until it exits
        config, scripts                links to the home's (see ``snapshot_files.copy_siblings``)
        trees/shared/                  the helpers beside the packages
        trees/<package version>/<name> one package, with those helpers beside it

A root is reclaimed by the next process that has to make one, when nobody holds its lock and no process started
using it for ``IDLE_SECONDS``. Where a shared lock is not available (Windows, a lock file of another user) the
caller makes its private copy as before.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

from pm.filesystem import lock_matches_path, lock_path
from providers.snapshot_files import (
    HOME_LINKS, OWNER_LOCK, SETUP_LOCK, claim_dead_roots, claim_name, copy_siblings, shares_helpers,
    snapshot_ignore, snapshot_parent,
)

logger = logging.getLogger(__name__)

TREE_PREFIX = "tree-"
_STAGED_PREFIX = ".new-tree-"
IDLE_SECONDS = 24 * 3600

_lock = threading.Lock()
# Root -> the descriptor holding its owner lock shared; never closed, so it is released by the process's exit.
_held: dict[Path, int] = {}
# model-providers folder -> the root whose helpers this process imports. Set once: helpers are imported by bare
# name, so a process has one version of them, a package reloaded later included.
_pinned: dict[Path, Path] = {}


class _Changed(OSError):
    """The source tree moved while it was copied: the copy may mix two versions and is not published."""


def shared_snapshot(plugin_dir: Path) -> Path | None:
    """The shared frozen copy of *plugin_dir*, made if this version has none; None when it cannot be shared."""
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return None
    try:
        with _lock:
            return _shared_snapshot(plugin_dir)
    except OSError as exc:
        logger.debug("no shared copy of provider plugin %s: %s", plugin_dir.name, exc)
        return None


def _shared_snapshot(plugin_dir: Path) -> Path:
    source = plugin_dir.resolve()
    name = plugin_dir.name
    version = _digest(name, str(source), *_tree_stamp(source))
    if shares_helpers(plugin_dir):
        folder = plugin_dir.parent.resolve()
        if folder not in _pinned:
            _pinned[folder] = _root(folder)
        root = _pinned[folder]
    else:
        root = _root(None, version)
    slot = root / "trees" / version
    target = slot / name
    if not slot.is_dir():
        staged = Path(tempfile.mkdtemp(prefix=".copy-", dir=root))
        try:
            helpers = root / "trees" / "shared"
            if helpers.is_dir():
                shutil.copytree(helpers, staged / version, symlinks=True)
            shutil.copytree(source, staged / version / name, ignore=snapshot_ignore, dirs_exist_ok=True)
            if version != _digest(name, str(source), *_tree_stamp(source)):
                raise _Changed(f"{source} changed while it was copied")
            _publish(staged / version, slot)
        finally:
            shutil.rmtree(staged, ignore_errors=True)
    if not (target / "__init__.py").is_file():
        raise FileNotFoundError(f"{target} is incomplete")
    return target


def _digest(*parts: str) -> str:
    return hashlib.sha1("\n".join(parts).encode("utf-8", "surrogatepass"), usedforsecurity=False).hexdigest()[:16]


def _file_stamp(path: Path | str, name: str) -> str:
    st = os.stat(path)
    return f"{name}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def _tree_stamp(tree: Path) -> list[str]:
    """Every file the copy of *tree* holds. Wider than ``tree_fingerprint``: a copy outlives the process that made
    it, so a changed data file has to name another copy too. Linked folders are followed, as ``copytree`` does."""
    stamp = []
    for root, dirs, files in os.walk(tree, followlinks=True):
        ignored = snapshot_ignore(root, dirs + files)
        dirs[:] = sorted(d for d in dirs if d not in ignored)
        rel = os.path.relpath(root, tree)
        stamp.append(f"{rel}/")
        stamp += [_file_stamp(os.path.join(root, f), f) for f in sorted(files) if f not in ignored]
    return stamp


def _helpers_stamp(folder: Path) -> list[str]:
    """What ``snapshot_files.copy_siblings`` takes from *folder*: code by content stamp, the rest by name."""
    stamp = [str(folder), *(n for n in HOME_LINKS if (folder.parent.parent / n).is_dir())]
    for child in sorted(folder.iterdir()):
        if child.name.startswith((".", "__")):
            continue
        shared = child.name.startswith("_")
        if child.is_dir():
            stamp.append(f"{child.name}/")
            stamp += _tree_stamp(child) if shared else []
        elif child.suffix != ".py":
            stamp.append(child.name)
        elif shared:
            stamp.append(_file_stamp(child, child.name))
    return stamp


def _root(folder: Path | None, version: str = "") -> Path:
    """The root for *folder*'s helpers as they are now (None: a package without helpers), held by this process."""
    parent = snapshot_parent()
    version = version if folder is None else _digest(*_helpers_stamp(folder))
    root = parent / f"{TREE_PREFIX}{version}"
    for _ in range(3):  # a sweep took the root between two of our steps: make it again
        if root in _held or _hold(root):
            return root
        _reclaim(parent)
        staged = Path(tempfile.mkdtemp(prefix=_STAGED_PREFIX, dir=parent))
        fd = None
        try:
            fd = _hold_file(staged / OWNER_LOCK, create=True)
            (staged / "trees").mkdir()
            if folder is not None:
                copy_siblings(folder, staged)
                if version != _digest(*_helpers_stamp(folder)):
                    raise _Changed(f"{folder} changed while it was copied")
            if _publish(staged, root) and fd is not None:
                _held[root] = fd  # the lock belongs to the file, which the rename moved along
                return root
        finally:
            if fd is not None and _held.get(root) != fd:
                os.close(fd)
            shutil.rmtree(staged, ignore_errors=True)
    raise OSError(f"could not hold {root}")


def _publish(staged: Path, final: Path) -> bool:
    """Rename a finished copy into place; False when another process published the same version first."""
    try:
        os.rename(staged, final)
        return True
    except OSError:
        if final.is_dir():
            return False
        raise


def _hold(root: Path) -> bool:
    fd = _hold_file(root / OWNER_LOCK)
    if fd is None:
        return False
    os.utime(fd)  # last use, for the sweep
    _held[root] = fd
    return True


def _hold_file(path: Path, *, create: bool = False) -> int | None:
    """*path* locked shared, or None when it is gone or a sweep has it. A sweep renames a root only while it holds
    the lock exclusively, so a shared lock on the file still at *path* cannot be on a root being deleted."""
    import fcntl

    try:
        fd = os.open(path, os.O_RDWR | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        return None
    with contextlib.suppress(BlockingIOError):
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if lock_matches_path(fd, path):
            return fd
    os.close(fd)
    return None


def _reclaim(parent: Path) -> None:
    """Delete the shared roots nobody holds or lately used, and the private roots of dead processes: those were
    reclaimed by each new private root, which is now the exception."""
    claimed = []
    with contextlib.suppress(OSError):
        for entry in parent.iterdir():
            if not entry.name.startswith((TREE_PREFIX, _STAGED_PREFIX)):
                continue
            with contextlib.suppress(OSError):
                fd = lock_path(entry / OWNER_LOCK, timeout=0, read_only=True)
                if fd is None:
                    continue
                try:
                    if time.time() - os.fstat(fd).st_mtime >= IDLE_SECONDS:
                        claim = claim_name(parent)
                        os.rename(entry, claim)
                        claimed.append(claim)
                finally:
                    os.close(fd)
        setup = lock_path(parent / SETUP_LOCK, timeout=0)
        if setup is not None:
            try:
                claimed += claim_dead_roots(parent)
            finally:
                os.close(setup)
    for claim in claimed:
        shutil.rmtree(claim, ignore_errors=True)
