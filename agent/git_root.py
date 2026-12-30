"""The git root the context files of a folder are looked for under, once a build (t_65ab534b).

Every kind of context file asks for it, and each look checks all parents; under load that was seconds of a new session.
"""

from __future__ import annotations

import contextlib
import contextvars
from pathlib import Path
from typing import Iterator, Optional

_LOOKED_UP: contextvars.ContextVar[Optional[dict[Path, Optional[Path]]]] = contextvars.ContextVar(
    "context_files_git_roots", default=None)


@contextlib.contextmanager
def one_git_root_lookup() -> Iterator[None]:
    """Until the block ends, ``find_git_root`` looks up each folder once."""
    token = _LOOKED_UP.set({})
    try:
        yield
    finally:
        _LOOKED_UP.reset(token)


def find_git_root(start: Path) -> Optional[Path]:
    """Nearest ancestor (or *start* itself) containing ``.git``, else None."""
    looked_up = _LOOKED_UP.get()
    if looked_up is None:
        return _look_up(start)
    if start not in looked_up:
        looked_up[start] = _look_up(start)
    return looked_up[start]


def _look_up(start: Path) -> Optional[Path]:
    current = start.resolve()
    # A parent the process may not stat (locked-down /home on shared hosts) is "no .git here", not a crash.
    return next((p for p in (current, *current.parents) if exists_or_denied(p / ".git")), None)


def exists_or_denied(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False
