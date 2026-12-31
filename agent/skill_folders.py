"""``os.walk`` over a skill root, reading a folder again only when it changed.

Every prompt build checks ~30 skill roots. In a busy gateway each file call hands the GIL to another
thread, and listing a folder is one call per entry, so an unchanged tree cost tens of seconds per
build (t_6ee5ae02). Here an unchanged folder costs one ``stat``.
"""
from __future__ import annotations

import contextvars
import functools
import os
import threading
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

from agent.cache_bounds import publish_lru
from hermes_cli.stale_modules import drop_stale_root_modules

drop_stale_root_modules()  # see agent/prompt_builder.py: before ``utils`` is bound

from utils.files import file_signature, mtime_is_racy

# folder path -> (its signature, names of its folders, names of its files)
_Listings = dict[str, tuple[tuple, tuple[str, ...], tuple[str, ...]]]
_KEPT: OrderedDict[str, _Listings] = OrderedDict()  # per root; a published map is never modified
_KEPT_ROOTS = 128  # a fleet gateway serves ~90 roots: one per profile home and the shared external ones
_LOCK = threading.Lock()
# Adding, removing or renaming an entry moves a POSIX folder's mtime and ctime. Windows has no change
# time to back a restored mtime up, so there every walk is a real one.
_SIGNED = os.name != "nt"

_T = TypeVar("_T")

# What the running background pass (``agent.skills_refresh``) already read, or what a new session takes over from the
# last one: (function, folder) -> its result. None outside both: every read is then real.
WALKED: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("skills_refresh_walked", default=None)


def read_walk(top: str, links: list[str]) -> Iterator[tuple[str, list[str], tuple[str, ...]]]:
    """:func:`walk` that reads every folder, whatever is kept."""
    if os.path.islink(top):
        links.append(top)
    for folder, dirs, files in os.walk(top, followlinks=True):
        links += [path for name in (*dirs, *files) if os.path.islink(path := os.path.join(folder, name))]
        yield folder, dirs, tuple(files)


def walk(top: str, links: Optional[list[str]] = None) -> Iterator[tuple[str, list[str], tuple[str, ...]]]:
    """``os.walk(top, followlinks=True)``: the caller prunes by editing the folder list in place. The links met on
    the way are added to *links*."""
    links = [] if links is None else links
    if not _SIGNED:
        yield from read_walk(top, links)
        return
    with _LOCK:
        kept = _KEPT.get(top, {})
    seen: _Listings = {}
    pending = [top]
    while pending:
        folder = pending.pop()
        try:
            st = os.stat(folder)
            signature = (st.st_dev, *file_signature(st))
            known = kept.get(folder)
            if known is not None and known[0] == signature:
                seen[folder] = known
                _, dirs, files = known
            else:
                # Before the listing: a change made while it is read moves the signature.
                settled = not mtime_is_racy(max(st.st_mtime_ns, st.st_ctime_ns))
                dirs, files, linked = _list(folder)
                links += [os.path.join(folder, name) for name in linked]
                if settled and not linked:
                    seen[folder] = (signature, dirs, files)
        except OSError:  # gone or unreadable: skipped, as os.walk does
            continue
        chosen = list(dirs)
        yield folder, chosen, files
        pending.extend(os.path.join(folder, name) for name in reversed(chosen))
    if seen:
        with _LOCK:
            publish_lru(_KEPT, top, seen, _KEPT_ROOTS)


def _list(folder: str) -> tuple[tuple[str, ...], tuple[str, ...], list[str]]:
    """(folders, files, the links among them: a link's target can change kind and leave *folder* untouched). An
    entry that cannot be told counts as a link: its folder is listed again next time."""
    dirs, files, linked = [], [], []
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                is_link = entry.is_symlink()
            except OSError:
                is_link = True
            if is_link:
                linked.append(entry.name)
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            (dirs if is_dir else files).append(entry.name)
    return tuple(dirs), tuple(files), linked


# once_per_pass walk -> (its result, root, a skill folder below root) -> the result with that folder walked again
REWALKS: dict[Callable, Callable[[Any, Path, Path], Any]] = {}


def once_per_pass(walk: Callable[[Path], _T], rewalk: Optional[Callable[[_T, Path, Path], _T]] = None) -> Callable[[Path], _T]:
    """Within one background pass, *walk* a folder once and hand every asker that result. *rewalk*: how to bring a
    result up to date for one skill folder; without it the whole root is walked again after a write there."""
    if rewalk is not None:
        REWALKS[walk] = rewalk

    @functools.wraps(walk)
    def walked(folder: Path) -> _T:
        done = WALKED.get()
        if done is None:
            return walk(folder)
        key = (walk, str(folder))
        if key not in done:
            done[key] = walk(folder)
        return done[key]

    return walked
