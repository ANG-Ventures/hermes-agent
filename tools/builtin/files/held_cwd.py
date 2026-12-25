"""The directory one caller's file operations run in, while other tasks share the same ``Shell``."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, NamedTuple, Optional

if TYPE_CHECKING:
    from tools.builtin.files.operations import Shell


class HeldCwd(NamedTuple):
    shell: "Shell"
    cwd: str
    known: bool
    task_path: Optional[Callable[[str], str]]


# A context variable, because threads share one Shell.
_held_cwd: ContextVar[Optional[HeldCwd]] = ContextVar("held_cwd", default=None)


@contextmanager
def hold_cwd(shell: "Shell", cwd: str, *, known: bool = True,
             task_path: Optional[Callable[[str], str]] = None) -> Generator[None]:
    """Make ``shell.cwd`` read ``cwd`` for this caller. Tasks share one shell, so another task's ``cd`` could
    otherwise land between a search and the read checks on what it found. ``known=False``: ``cwd`` only gives
    commands a place to run, and a relative path means nothing. ``task_path``: how the caller resolves a found
    path, for the read rules to judge as well (``Shell.judged_paths``)."""
    token = _held_cwd.set(HeldCwd(shell, cwd, known, task_path))
    try:
        yield
    finally:
        _held_cwd.reset(token)


def held_for(shell: "Shell") -> Optional[HeldCwd]:
    """What this caller holds on ``shell``, or None."""
    held = _held_cwd.get()
    return held if held is not None and held.shell is shell else None
