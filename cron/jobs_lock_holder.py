"""Who holds ``<cron>/.jobs.lock``: written into the lock file at acquire, read by a process that waits.

A wait that ran out used to log only "another process is holding it" (t_0bc4cc90). The holder's record is one JSON
line in the lock file itself, wiped before the release, so a file without one means the lock was taken by a script
that does not go through ``cron.jobs._jobs_lock``. The waiter reads it at every poll: the record at the deadline alone
could name a short section that followed the long one. POSIX only: Windows locks the byte the record would start at.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from types import FrameType
from typing import Optional

_MAX_BYTES = 2048
_SITE_FRAMES = 3
_COMMAND_WORDS = 6
_WORD = re.compile(r"[\w./:@+-]{1,60}")  # a subcommand, flag, id or path; anything else may be prompt text

_wait = threading.local()  # .seen: raw record -> [first poll, last poll] of this thread's current wait


def _command() -> str:
    """The process's leading command words, without prompt text or values given as ``--flag=value``."""
    if not sys.argv:
        return "?"
    words = ["/".join(Path(sys.argv[0]).parts[-2:])]
    for arg in sys.argv[1:_COMMAND_WORDS]:
        if not _WORD.fullmatch(arg):
            break
        words.append(arg)
    return " ".join(words)


def _call_site(frame: Optional[FrameType]) -> str:
    """The section's caller and what called it, innermost first."""
    sites: list[str] = []
    while frame is not None and len(sites) < _SITE_FRAMES:
        code = frame.f_code
        if code.co_filename != contextlib.__file__:
            sites.append(f"{'/'.join(Path(code.co_filename).parts[-2:])}:{frame.f_lineno} {code.co_name}")
        frame = frame.f_back
    return " < ".join(sites)


def write_record(fd: int, frame: Optional[FrameType]) -> None:
    """Name this thread as the holder. The caller has the lock and *fd* appends. Never raises ``OSError``."""
    record = json.dumps({"pid": os.getpid(), "command": _command(), "thread": threading.current_thread().name,
                         "site": _call_site(frame), "at": time.time()})
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.write(fd, record.encode()[:_MAX_BYTES])


def clear_record(fd: int) -> None:
    """Before the release: the next holder may be a script that writes no record."""
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)


def begin_wait() -> None:
    _wait.seen = {}


def note_busy(fd: int) -> None:
    """One poll found the lock taken: remember whose record the file has now."""
    seen = getattr(_wait, "seen", None)
    if seen is None:
        return
    try:
        raw = os.pread(fd, _MAX_BYTES, 0)
    except OSError:
        raw = b""
    now = time.monotonic()
    seen.setdefault(raw, [now, now])[1] = now


def describe_wait() -> str:
    """The holder this thread saw for the longest part of its wait, and how many others it saw."""
    seen = getattr(_wait, "seen", None) or {}
    _wait.seen = None
    if not seen:
        return "Holder: not seen."
    raw, (first, last) = max(seen.items(), key=lambda item: item[1][1] - item[1][0])
    others = f"; {len(seen) - 1} other holder record(s) seen in this wait" if len(seen) > 1 else ""
    try:
        record = json.loads(raw)
        return (f"Holder: pid {record['pid']} ({record['command']}), thread {record['thread']}, at {record['site']}, "
                f"seen for {last - first:.1f}s of the wait, took it {time.time() - record['at']:.1f}s ago{others}.")
    except (ValueError, KeyError, TypeError):
        return (f"Holder: unnamed for {last - first:.1f}s of the wait (no record in the lock file: a script that takes "
                f"it without cron.jobs, or older code){others}.")
