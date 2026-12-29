"""The files of the provider-plugin snapshot folder: what is copied, how roots are named, claimed and locked.

Used by the shared copies (``providers.shared_snapshots``) and the private ones (``providers.plugin_reload``).
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import uuid
from pathlib import Path

from pm.filesystem import lock_fd, unlock_fd
from hermes_cli.home_data_layout import PROVIDER_PLUGIN_SNAPSHOT_PARTS
from hermes_constants import get_default_hermes_root, mkdir_under_hermes_home

logger = logging.getLogger(__name__)

_SNAPSHOT_IGNORE_ANY = shutil.ignore_patterns("__pycache__", ".git", "node_modules", ".venv")
_SNAPSHOT_SKIP_DIRS_ONLY = frozenset({"tests", "evals"})  # a regular file with one of these names is runtime data


def snapshot_ignore(src: str, names: list[str]) -> set[str]:
    return _SNAPSHOT_IGNORE_ANY(src, names) | {
        n for n in names if n in _SNAPSHOT_SKIP_DIRS_ONLY and os.path.isdir(os.path.join(src, n))}


# The directory is Hermes-private, and these names are reserved in it. A sweep reclaims "owned-" roots (made under
# the setup lock) once their owner.lock exists and nobody holds it, and finishes REAPING_PREFIX claims; the
# shared "tree-" roots have their own sweep (``shared_snapshots``). Entries under any other name are never touched.
OWNED_PREFIX = "owned-"
UNSWEPT_PREFIX = "unswept-"
REAPING_PREFIX = f".reaping-{OWNED_PREFIX}"
OWNER_LOCK = "owner.lock"
SETUP_LOCK = ".setup.lock"


def _owner_gone(root: Path) -> bool:
    """Whether *root* has an owner lock file that nobody holds. A root without one is not provably ours (a directory
    someone made by hand, or an owner that died between creating its root and locking it) and is left alone."""
    try:
        fd = os.open(root / OWNER_LOCK, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        if lock_fd(fd, wait=False):
            unlock_fd(fd)
            return True
        return False
    finally:
        os.close(fd)


def snapshot_parent() -> Path:
    return mkdir_under_hermes_home(get_default_hermes_root().joinpath(*PROVIDER_PLUGIN_SNAPSHOT_PARTS))


def claim_name(parent: Path) -> Path:
    return parent / f"{REAPING_PREFIX}{uuid.uuid4().hex}"


def claim_dead_roots(parent: Path) -> list[Path]:
    """Rename the owned roots whose owner is gone, and the claims a sweeper killed mid-delete left behind, to fresh
    names; the caller deletes them after releasing the setup lock, so a large dead root never holds up other
    processes starting. A claim another sweeper is still deleting can be taken again and deleted twice: both deletes
    ignore errors, so the cost is the duplicated work."""
    claimed = []
    with contextlib.suppress(OSError):
        for entry in parent.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            with contextlib.suppress(OSError):  # unreadable, or another user's: not ours to judge
                leftover = entry.name.startswith(REAPING_PREFIX)
                if leftover or (entry.name.startswith(OWNED_PREFIX) and _owner_gone(entry)):
                    claim = claim_name(parent)
                    os.rename(entry, claim)
                    claimed.append(claim)
    return claimed


def _link(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError as exc:  # Windows without the symlink privilege
        logger.warning("Could not link %s for provider plugins (%s); they will not see it", target, exc)


# Folders of a home that its provider helpers reach from their own ``__file__``.
HOME_LINKS = ("config", "scripts")


def shares_helpers(plugin_dir: Path) -> bool:
    """Whether *plugin_dir* sits in a ``model-providers`` folder with ``_`` helpers beside the packages."""
    folder = plugin_dir.parent
    return folder.name == "model-providers" and any(
        p.suffix == ".py" or (p / "__init__.py").is_file() for p in folder.glob("_[!_]*"))


def copy_siblings(folder: Path, base: Path) -> None:
    """Freeze what the packages of the ``model-providers`` *folder* share into ``<base>/trees/shared``.

    Only code is frozen. A data file beside the helpers is a link, so one that is re-read when it changes still is.
    Each tree sits at ``<base>/trees/<slot>``, as deep as the folder is in its home, with the home's ``config`` and
    ``scripts`` linked into ``<base>``: a path a plugin builds from its own ``__file__`` (``parents[3] / "config"``)
    still resolves. Other providers are empty directories: a helper may ask whether one exists."""
    siblings = base / "trees" / "shared"
    siblings.mkdir(parents=True)
    for child in folder.iterdir():
        if child.name.startswith((".", "__")):
            continue
        if child.is_dir():
            if child.name.startswith("_"):
                shutil.copytree(child, siblings / child.name, ignore=snapshot_ignore)
            else:
                (siblings / child.name).mkdir()
        elif child.suffix != ".py":
            _link(child, siblings / child.name)
        elif child.name.startswith("_"):
            shutil.copy2(child, siblings / child.name)
    for name in HOME_LINKS:
        if (folder.parent.parent / name).is_dir():
            _link(folder.parent.parent / name, base / name)
