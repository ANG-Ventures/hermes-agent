"""Answers about the skill folders, kept in the process and refreshed off the turn's path.

A turn needs two of them: the skills index the session would build now
(``agent.skills_index_delta``) and the search index behind the optional skill hints
(``tools.skill_search``). Working either out walks every skill folder. In a busy gateway each file
call hands the GIL to another thread, so a walk of 0.02 s alone took over 10 s in front of the
reply. A turn therefore only :func:`read`\\ s the newest kept answer; one background thread works
all of them out again ``REFRESH_SECONDS`` after the end of its last full pass, and at once after an in-process skill write
(:func:`expire`). A new session's prompt takes the kept index too (:func:`settled`) unless a skill was written in
this process since; then, or for a kind of session with nothing kept, it is worked out on the turn from the folder
walks of the last pass, and only the skills this process wrote since are looked at again. The same pass fills the skill name table (``tools.skill_name_index``) that ``skill_view``
looks names up in; it is dropped, not kept, by a write. Within one pass every skill folder is walked once, whoever asks (:data:`WALKED`).
``skills.background_refresh: false`` turns the background work off for a profile: each turn then
works both answers out itself.
"""
from __future__ import annotations

import contextvars
import inspect
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional, TypeVar

from agent.skill_folders import REWALKS, WALKED
from agent.skill_utils import _skills_cfg_get

logger = logging.getLogger(__name__)

# A skill added or edited by another process is seen by the turns that start this much later, plus one pass.
REFRESH_SECONDS = 30.0
KEPT_MAX = 64
# A new session does not take an answer older than this: passes that take or fail this long are not refreshing it.
SETTLED_MAX_AGE_SECONDS = 300.0

# Key kind of the name tables. A write in this process drops them at once; other answers stay readable meanwhile.
NAMES = "names"

_T = TypeVar("_T")

class SkillsManifest(dict):
    """``{relative path: file version}`` of a root's SKILL.md and DESCRIPTION.md files, plus what the same
    walk saw of the root's other Markdown outside skill packages (legacy flat ``<name>.md`` skills), and
    ``places``: the root and every link below it, each with the real path it led to."""

    __slots__ = ("markdown", "places")

    def __init__(self) -> None:
        super().__init__()
        self.markdown: list[str] = []
        self.places: list[tuple[str, str]] = []


class _Kept:
    """One answer, and how its newest caller works it out: the callable and that caller's
    contextvars (profile home, session)."""

    __slots__ = ("asked", "failures", "started", "value", "writes")

    def __init__(self) -> None:
        self.value: Any = None
        self.started = 0.0
        self.writes = 0  # the newest write of this process the value has seen (``_writes``)
        self.failures = 0  # passes failed in a row

    def publish(self, value: Any, started: float, writes: int) -> None:
        """An answer that saw less never replaces a newer one (a prompt built while a pass runs)."""
        self.failures = 0
        if (writes, started) >= (self.writes, self.started):
            self.value, self.started, self.writes = value, started, writes


class _Walks(NamedTuple):
    """The folder walks of a full pass: when it began, what it saw, the profiles (``_profile``) it walked for, and
    the newest write of this process they include."""

    started: float
    seen: dict
    profiles: frozenset
    writes: int


_NO_WALKS = _Walks(-math.inf, {}, frozenset(), 0)


_lock = threading.Lock()  # the state below; never held while computing
_pass_lock = threading.Lock()  # one pass at a time
_kept: OrderedDict[tuple, _Kept] = OrderedDict()
_wake = threading.Event()
_thread: Optional[threading.Thread] = None
_next_pass = 0.0
_writes = 0  # how many times this process wrote skills
_index_write = 0  # the newest of them that may have changed an index row
_written: dict[Optional[Path], int] = {}  # skill folder -> its newest write not in ``_last_walks``; None: any folder
_last_walks = _NO_WALKS


def _profile(key: tuple) -> Any:
    """Which profile an answer is for, lifetime included: keys carry ``skill_roots_identity()`` second."""
    return key[1][0]


def _entry(key: tuple, compute: Callable[[], Any]) -> _Kept:
    """The entry for *key*, most recently used; caller holds ``_lock``. It always takes the newest
    caller's way to work the answer out: an earlier caller's context may have stopped working."""
    global _thread, _next_pass
    item = _kept.setdefault(key, _Kept())
    _kept.move_to_end(key)
    item.asked = (compute, contextvars.copy_context())
    while len(_kept) > KEPT_MAX:
        _kept.popitem(last=False)
    if _thread is None or not _thread.is_alive():
        _next_pass = time.monotonic() + REFRESH_SECONDS
        # Not bound to this caller's context: every entry brings its own (``_Kept.context``).
        _thread = threading.Thread(target=_loop, name="skills-refresh", daemon=True)
        _thread.start()
    return item


def enabled() -> bool:
    """False only when the active profile's config.yaml says ``skills.background_refresh: false``."""
    return _skills_cfg_get("background_refresh") is not False


def read(key: tuple, compute: Callable[[], Any]) -> Any:
    """The newest answer kept for *key*, or None when there is none yet; then the background thread
    works it out. Never computes and never waits, unless the background refresh is switched off."""
    if not enabled():
        return fresh(key, compute)
    with _lock:
        value = _entry(key, compute).value
    if value is None:
        _wake.set()
    return value


def fresh(key: tuple, compute: Callable[[], Any]) -> Any:
    """Work the answer out now, on this thread, and keep it for later :func:`read`\\ s."""
    started, writes = time.monotonic(), _writes
    value = compute()
    with _lock:
        _entry(key, compute).publish(value, started, writes)
    return value


def _recent(started: float) -> bool:
    return time.monotonic() - started < SETTLED_MAX_AGE_SECONDS


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(os.path.join(folder, ""))


def _seen_at(places: dict[str, list[tuple[str, str]]], written: Path) -> dict[str, set[Path]]:
    """root -> the folders below it that show the skill folder *written*: profiles link the same skill into their
    own trees. *places*: ``SkillsManifest.places`` by root; they still tell where a deleted folder was."""
    at, real = str(written), {os.path.realpath(written)}
    for path, target in (place for found in places.values() for place in found):
        if _within(at, path):
            real.add(target + at[len(path):])
        elif _within(path, at):
            real.add(target)
    spots: dict[str, set[Path]] = {}
    for root, found in places.items():
        for path, target in found:
            for changed in real:
                if not (_within(changed, target) or _within(target, changed)):
                    continue
                spot = Path(path + changed[len(target):])  # a link to something inside the folder: the link
                spots.setdefault(root, set()).add(spot.parent if spot.suffix == ".md" else spot)
    return spots


def _current_walks() -> Optional[_Walks]:
    """The last pass's folder walks with the skills this process wrote since walked again, or None when they are
    old or a write did not say which folder it touched."""
    global _last_walks
    with _lock:
        walks, writes = _last_walks, _writes
        written = [folder for folder, write in _written.items() if write > walks.writes]
    folders = [folder for folder in written if folder is not None]
    if not _recent(walks.started) or len(folders) < len(written):
        return None
    if not folders:
        return walks
    seen = dict(walks.seen)
    for folder in folders:
        places = {root: found.places for (_walk, root), found in seen.items() if isinstance(found, SkillsManifest)}
        spots = _seen_at(places, folder)
        for (walk, root), found in list(seen.items()):
            if root in places and root not in spots:
                continue
            changed, rewalk = spots.get(root, set()), REWALKS.get(walk)
            if rewalk is None or not all(Path(root) in spot.parents for spot in changed):
                del seen[walk, root]
                continue
            for spot in changed:
                found = rewalk(found, Path(root), spot)
            seen[walk, root] = found
    patched = walks._replace(seen=seen, writes=writes)
    with _lock:
        if _last_walks is walks:
            _last_walks = patched
    return patched


def settled(key: tuple, compute: Callable[[], Any]) -> Any:
    """:func:`read` for a caller that must have an answer: the kept one, or else one worked out now, from the
    folder walks of the last pass when those are still good (:func:`_current_walks`). A pass that did not know
    this profile may have walked a deleted one's folders at the same paths."""
    if not enabled():
        return fresh(key, compute)
    with _lock:
        item = _entry(key, compute)
        if item.value is not None and not item.failures and item.writes >= _index_write and _recent(item.started):
            return item.value
    walks = _current_walks()
    if walks is None or _profile(key) not in walks.profiles:
        return fresh(key, compute)
    context = contextvars.copy_context()
    context.run(WALKED.set, dict(walks.seen))
    value = context.run(compute)
    with _lock:
        item.publish(value, walks.started, walks.writes)
    return value


def last_walked(walk: Callable[[Path], _T]) -> dict[str, _T]:
    """What *walk* saw of each folder in the newest full pass (and the writes of this process since)."""
    return {folder: found for (made_by, folder), found in _last_walks.seen.items() if made_by is inspect.unwrap(walk)}


def expire(folder: Optional[Path] = None, *, index: bool = True) -> None:
    """Skill files changed in this process: start the next pass now instead of at its time. *folder*: the one skill
    folder that was written, made or removed; without it a new session walks every folder again until that pass.
    ``index=False``: no index row changed, so the kept indexes stay good."""
    global _next_pass, _writes, _index_write
    drop_names()
    with _lock:
        _writes += 1
        _written[folder] = _writes
        if index:
            _index_write = _writes
        _next_pass = 0.0
    _wake.set()
    if folder is not None:
        _current_walks()  # here, not on the turn of the next new session


def drop_names() -> None:
    """Forget the name tables: until a pass that starts after this, every lookup by name walks the folders."""
    with _lock:
        for key, item in _kept.items():
            if key[0] == NAMES:
                # A pass already running must not put it back, also one that has seen a newer write than the table had.
                item.value, item.started, item.writes = None, time.monotonic(), _writes


def refresh(*, everything: bool = True) -> None:
    """One pass on the calling thread: every kept answer, or only the missing ones."""
    with _pass_lock:
        with _lock:
            # The prompt index and the name tables first ("index" < "names" < "search"): they are cheap, a
            # search index rebuild takes seconds.
            items = [(key, item, *item.asked) for key, item in sorted(_kept.items(), key=lambda kept: kept[0][0])
                     if everything or item.value is None]
        started, writes, walked, profiles = time.monotonic(), _writes, {}, set()
        kept_early = False

        def keep_walks() -> None:
            global _last_walks
            with _lock:
                _last_walks = _Walks(started, dict(walked), frozenset(profiles), writes)
                for folder in [folder for folder, write in _written.items() if write <= writes]:
                    del _written[folder]

        for key, item, compute, asked_in in items:
            if everything and key[0] == "search" and not kept_early:
                kept_early = True
                keep_walks()  # new sessions need the folder walks now, not after a search index rebuild
            profiles.add(_profile(key))
            context = asked_in.copy()
            context.run(WALKED.set, walked)
            try:
                if not context.run(enabled):
                    continue
                value = context.run(compute)
            except Exception:
                item.failures += 1
                # The 2nd, 4th, 8th ... failure in a row: visible, without a line every pass.
                loud = item.failures > 1 and item.failures & (item.failures - 1) == 0
                logger.log(logging.WARNING if loud else logging.DEBUG,
                           "skills refresh: %s for %s failed %d time(s) in a row; turns keep reading the previous answer",
                           key[0], key[1], item.failures, exc_info=True)
                continue
            with _lock:
                item.publish(value, started, writes)
        if everything:
            keep_walks()


def clear() -> None:
    """Test / maintenance hook: drop every kept answer once a running pass is done."""
    global _last_walks
    with _pass_lock, _lock:
        _kept.clear()
        _written.clear()
        _last_walks = _NO_WALKS


def _loop() -> None:
    global _next_pass
    while True:
        _wake.wait(max(0.0, _next_pass - time.monotonic()))
        _wake.clear()
        with _lock:
            everything = time.monotonic() >= _next_pass
            if everything:
                _next_pass = math.inf
        refresh(everything=everything)
        with _lock:
            # From the END of the pass: on a loaded host one takes as long as the interval, and counted from its start
            # the next followed at once, in every process (t_80e24f69). An expire() during the pass still stands.
            if _next_pass == math.inf:
                _next_pass = time.monotonic() + REFRESH_SECONDS
