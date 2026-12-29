"""Answers about the skill folders, kept in the process and refreshed off the turn's path.

A turn needs two of them: the skills index the session would build now
(``agent.skills_index_delta``) and the search index behind the optional skill hints
(``tools.skill_search``). Working either out walks every skill folder. In a busy gateway each file
call hands the GIL to another thread, so a walk of 0.02 s alone took over 10 s in front of the
reply. A turn therefore only :func:`read`\\ s the newest kept answer; one background thread works
all of them out again ``REFRESH_SECONDS`` after the end of its last full pass, and at once after an in-process skill write
(:func:`expire`). A new session's prompt takes the kept index too (:func:`settled`) unless a skill was written in
this process since; only then, or with nothing kept, is it worked out on the turn. The same pass fills the skill name table (``tools.skill_name_index``) that ``skill_view``
looks names up in; it is dropped, not kept, by a write. Within one pass every skill folder is walked once, whoever asks (:data:`WALKED`).
``skills.background_refresh: false`` turns the background work off for a profile: each turn then
works both answers out itself.
"""
from __future__ import annotations

import contextvars
import functools
import logging
import math
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

from agent.skill_utils import _skills_cfg_get, iter_skill_index_files

logger = logging.getLogger(__name__)

# A skill added or edited by another process is seen by the turns that start this much later, plus one pass.
REFRESH_SECONDS = 30.0
KEPT_MAX = 64
# A new session does not take an answer older than this: passes that take or fail this long are not refreshing it.
SETTLED_MAX_AGE_SECONDS = 300.0

# Key kind of the name tables. A write in this process drops them at once; other answers stay readable meanwhile.
NAMES = "names"

_T = TypeVar("_T")

# Folder manifests already walked in the running pass; None outside one (every walk is then real).
WALKED: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("skills_refresh_walked", default=None)


class SkillsManifest(dict):
    """``{relative path: file version}`` of a root's SKILL.md and DESCRIPTION.md files, plus what the same
    walk saw of the root's other Markdown outside skill packages (legacy flat ``<name>.md`` skills)."""

    __slots__ = ("markdown",)

    def __init__(self) -> None:
        super().__init__()
        self.markdown: list[str] = []


class _Kept:
    """One answer, and how its newest caller works it out: the callable and that caller's
    contextvars (profile home, session)."""

    __slots__ = ("asked", "failures", "started", "value")

    def __init__(self) -> None:
        self.value: Any = None
        self.started = 0.0
        self.failures = 0  # passes failed in a row

    def publish(self, value: Any, started: float) -> None:
        """An answer begun earlier never replaces a newer one (a prompt built while a pass runs)."""
        self.failures = 0
        if started >= self.started:
            self.value, self.started = value, started


_lock = threading.Lock()  # the state below; never held while computing
_pass_lock = threading.Lock()  # one pass at a time
_kept: OrderedDict[tuple, _Kept] = OrderedDict()
_wake = threading.Event()
_thread: Optional[threading.Thread] = None
_next_pass = 0.0
_written = 0.0  # when this process last wrote a skill (monotonic)
# The newest full pass: when it began, its folder walks, and the profiles (``_profile``) it made them for.
_last_walks: tuple[float, dict, frozenset] = (-math.inf, {}, frozenset())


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
    started = time.monotonic()
    value = compute()
    with _lock:
        _entry(key, compute).publish(value, started)
    return value


def _settled(started: float) -> bool:
    """Whether an answer begun at *started* saw every skill this process wrote and is recent."""
    return started > _written and time.monotonic() - started < SETTLED_MAX_AGE_SECONDS


def settled(key: tuple, compute: Callable[[], Any]) -> Any:
    """:func:`read` for a caller that must have an answer: the kept one, or else one worked out now, from the
    folder walks of the last pass when those are still good (another session's tools or platform, same folders).
    A pass that did not know this profile may have walked a deleted one's folders at the same paths."""
    if not enabled():
        return fresh(key, compute)
    with _lock:
        item = _entry(key, compute)
        if item.value is not None and not item.failures and _settled(item.started):
            return item.value
        walked_at, walks, walked_for = _last_walks
    if not _settled(walked_at) or _profile(key) not in walked_for:
        return fresh(key, compute)
    context = contextvars.copy_context()
    context.run(WALKED.set, dict(walks))
    value = context.run(compute)
    with _lock:
        item.publish(value, walked_at)
    return value


def once_per_pass(walk: Callable[[Path], _T]) -> Callable[[Path], _T]:
    """Within one background pass, *walk* a folder once and hand every asker that result."""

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


@once_per_pass
def skill_files(root: Path) -> list[Path]:
    return list(iter_skill_index_files(root, "SKILL.md"))


def expire() -> None:
    """Skill files changed in this process: start the next pass now instead of at its time."""
    global _next_pass, _written
    drop_names()
    with _lock:
        _next_pass, _written = 0.0, time.monotonic()
    _wake.set()


def drop_names() -> None:
    """Forget the name tables: until a pass that starts after this, every lookup by name walks the folders."""
    with _lock:
        for key, item in _kept.items():
            if key[0] == NAMES:
                item.value, item.started = None, time.monotonic()  # a pass already running must not put it back


def refresh(*, everything: bool = True) -> None:
    """One pass on the calling thread: every kept answer, or only the missing ones."""
    global _last_walks
    with _pass_lock:
        with _lock:
            # The prompt index and the name tables first ("index" < "names" < "search"): they are cheap, a
            # search index rebuild takes seconds.
            items = [(key, item, *item.asked) for key, item in sorted(_kept.items(), key=lambda kept: kept[0][0])
                     if everything or item.value is None]
        started, walked = time.monotonic(), {}
        for key, item, compute, asked_in in items:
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
                item.publish(value, started)
        if everything:
            with _lock:
                _last_walks = started, walked, frozenset(_profile(key) for key, *_ in items)


def clear() -> None:
    """Test / maintenance hook: drop every kept answer once a running pass is done."""
    global _last_walks
    with _pass_lock, _lock:
        _kept.clear()
        _last_walks = -math.inf, {}, frozenset()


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
