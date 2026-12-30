"""Resolving many fixed names under many folders without a file call for each of them (t_65ab534b).

The read deny-list resolves about 30 store names in every profile home, and a fresh session asks for it twice. With
33 homes that was 6,671 ``lstat`` calls a time, each of which gives up the interpreter lock: 9 to 12 s with one other
thread computing. Nearly none of the names is a link, so what has to be known is which ones are.
"""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path, PurePath
from typing import Literal

Kind = Literal["link", "absent", "other"]

# A folder changed less than this long ago is not remembered: a second change could carry the same timestamp.
_SETTLED_S = 2.0

# Folder -> (its identity and change time, what each name asked for in it is). Adding, removing or replacing an entry
# moves the folder's ctime, which no call can set back (``utime`` moves it too).
_KNOWN: dict[str, tuple[tuple[int, int, int], dict[str, Kind]]] = {}


class LinkLookup:
    """One pass over many names. Every folder is looked at once a pass, so a pass sees each change made before it."""

    def __init__(self) -> None:
        self._folders: dict[str, dict[str, Kind]] = {}

    def resolve(self, base: Path, name: str) -> Path:
        """``(base / name).resolve()`` for a *base* that is resolved already."""
        folder = str(base)
        for part in PurePath(name).parts:
            kind = "link" if os.name == "nt" else self._kind(folder, part)  # Windows: junctions, no change time
            if kind == "link":
                return (base / name).resolve()
            if kind == "absent":
                return base / name
            folder = os.path.join(folder, part)
        return Path(folder)

    def _kind(self, folder: str, name: str) -> Kind:
        if folder not in self._folders:
            self._folders[folder] = _names_in(folder)
        names = self._folders[folder]
        if name not in names:
            names[name] = _look(os.path.join(folder, name))
        return names[name]


def _look(path: str) -> Kind:
    try:
        return "link" if stat.S_ISLNK(os.lstat(path).st_mode) else "other"
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:  # not ours to see: ``resolve`` takes it as it is written, too
        return "other"


def _names_in(folder: str) -> dict[str, Kind]:
    """What is known of *folder* as it is now."""
    try:
        st = os.stat(folder)
    except OSError:
        return {}
    state = (st.st_dev, st.st_ino, st.st_ctime_ns)
    known = _KNOWN.get(folder)
    if known is not None and known[0] == state:
        return known[1]
    names: dict[str, Kind] = {}
    if time.time() - st.st_ctime > _SETTLED_S:
        _KNOWN[folder] = (state, names)
    return names
