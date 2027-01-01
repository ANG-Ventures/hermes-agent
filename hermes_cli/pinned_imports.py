"""Import this checkout's modules at one commit, whatever the files on disk become (stdlib only).

A process that outlives a deploy imports its lazy modules from the new tree while the ones it holds are from the old
one: ``cannot import name ...``. The gateway avoids that by importing everything at boot (``gateway.boot_preload``:
12 CPU seconds and 360 MB more). For a small process that is too much; this costs one ``git ls-tree`` at the start and
one ``git cat-file`` per module the deploy changed.
"""
from __future__ import annotations

import contextlib
import hashlib
import linecache
import os
import subprocess
import sys
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from importlib.util import decode_source, spec_from_file_location
from pathlib import Path
from typing import Iterable


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True, timeout=60, stdin=subprocess.DEVNULL,
                          capture_output=True).stdout


class _PinnedLoader(SourceFileLoader):
    def __init__(self, name: str, path: str, root: Path, blob: str, files: Iterable[str]):
        super().__init__(name, path)
        self._root, self._blob, self._files = root, blob, files

    def package_files(self) -> list[Path]:
        """The ``.py`` files the commit has under this package, relative to it. A package that imports whatever its
        directory holds (``persistence.sqlite``) asks this: the directory holds the next deploy's files too, and a module
        the commit does not have is found by no one here but the path finder, which loads it from the new tree."""
        inside = Path(self.path).parent.relative_to(self._root)
        return [Path(rel).relative_to(inside) for rel in self._files if Path(rel).is_relative_to(inside)]

    def _file_is_pinned(self) -> bool:
        try:
            data = Path(self.path).read_bytes()
        except OSError:
            return False
        algorithm = "sha1" if len(self._blob) == 40 else "sha256"
        return hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest() == self._blob

    def get_code(self, fullname: str):
        with contextlib.suppress(OSError, SyntaxError, EOFError):      # gone, or half written by the deploy
            code = super().get_code(fullname)
            if self._file_is_pinned():      # asked after the load: a file changed in between is not used
                return code
        source = _git(self._root, "cat-file", "blob", self._blob)
        # ``inspect.getsource`` (``kanban_survivor`` sends a function to a host that way) reads the file otherwise.
        lines = decode_source(source).splitlines(keepends=True)
        linecache.cache[self.path] = (len(source), None, lines, self.path)
        return self.source_to_code(source, self.path)


class PinnedImports(MetaPathFinder):
    def __init__(self, root: Path, commit: str):
        self._root, self._blobs, self._dirs = root, {}, set()
        for entry in _git(root, "ls-tree", "-r", "-z", "--full-tree", commit).decode().split("\0"):
            meta, _, rel = entry.partition("\t")
            if rel.endswith(".py"):
                self._blobs[rel] = meta.split()[2]
                self._dirs.update(str(p) for p in Path(rel).parents)

    def find_spec(self, fullname, path, target=None):
        rel = fullname.replace(".", "/")
        parent = os.path.realpath(self._root / os.path.dirname(rel))
        if path is not None and parent not in map(os.path.realpath, path):
            return None                     # a package of the same name from somewhere else
        for name, places in ((f"{rel}/__init__.py", [str(self._root / rel)]), (f"{rel}.py", None)):
            if name in self._blobs:
                file = str(self._root / name)
                return spec_from_file_location(fullname, file, submodule_search_locations=places,
                                               loader=_PinnedLoader(fullname, file, self._root, self._blobs[name],
                                                                    self._blobs))
        if path is not None and rel in self._dirs:      # a package without ``__init__.py``
            spec = ModuleSpec(fullname, None, is_package=True)
            spec.submodule_search_locations = [str(self._root / rel)]
            return spec
        return None


def pin_imports(root: Path, commit: str) -> None:
    """From here on every module of ``root`` this process has not imported yet comes from ``commit``."""
    sys.meta_path.insert(sys.meta_path.index(PathFinder), PinnedImports(root, commit))
