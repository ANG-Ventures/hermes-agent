"""Counting the C calls that give up the interpreter lock: file calls and SQLite.

In a gateway every one of them can wait for each computing thread to have its turn, so their number, not their own
cost, is what a fresh session's build pays under load.
"""
import sys
from typing import Callable

from tests import home_io_guard

_RELEASING = frozenset({
    "execute", "executescript", "fetchone", "fetchall", "commit", "connect",
    "stat", "lstat", "readlink", "chmod", "mkdir", "open", "scandir", "listdir"})


def _is_the_guards(frame) -> bool:
    """Made by the suite's home guard for its own check. What its wrappers pass on is the code's own call."""
    while frame is not None:
        code = frame.f_code
        if code.co_filename == home_io_guard.__file__ and code.co_name not in ("guarded", "guarded_realpath"):
            return True
        frame = frame.f_back
    return False


def count_lock_releases(work: Callable[[], object]) -> int:
    """How many such calls *work* makes on this thread."""
    count = 0

    def on_event(frame, event, arg):
        nonlocal count
        if event == "c_call" and arg.__name__ in _RELEASING and not _is_the_guards(frame):
            count += 1

    sys.setprofile(on_event)
    try:
        work()
    finally:
        sys.setprofile(None)
    return count
