"""Who holds ``<cron>/.jobs.lock``: written into the lock file at acquire, read by a process that waits.

A wait that ran out used to log only "another process is holding it" (t_0bc4cc90). The holder's record is one JSON
line in the lock file itself, wiped before the release, so a file without one means the lock was taken by a script
that does not go through ``cron.jobs._jobs_lock``. The waiter reads it at every poll: the record at the deadline alone
could name a short section that followed the long one. POSIX only: Windows locks the byte the record would start at.
A lock path that is a symlink or hard link gets no record: writing one would destroy the linked file's content.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from types import FrameType
from typing import Optional

_MAX_BYTES = 2048
_SITE_FRAMES = 3
# The only arguments a record repeats: any other one may be a prompt, a URL with a token in it, or a name.
_COMMANDS = frozenset({
    "gateway", "run", "start", "restart", "cron", "runner", "tick", "status", "list", "create", "add", "edit", "pause",
    "resume", "remove", "kanban", "chat", "dashboard", "update", "--external-worker-file"})

# This thread's current wait. .seen: raw record -> seconds it stayed from one poll to the next; .last: (record, time)
_wait = threading.local()


def _command() -> str:
    """The program and the known command words among its arguments."""
    if not sys.argv:
        return "?"
    return " ".join(["/".join(Path(sys.argv[0]).parts[-2:]), *(arg for arg in sys.argv[1:] if arg in _COMMANDS)])


def _call_site(frame: Optional[FrameType]) -> str:
    """The section's caller and what called it, innermost first."""
    sites: list[str] = []
    while frame is not None and len(sites) < _SITE_FRAMES:
        code = frame.f_code
        if code.co_filename != contextlib.__file__:
            sites.append(f"{'/'.join(Path(code.co_filename).parts[-2:])}:{frame.f_lineno} {code.co_name}")
        frame = frame.f_back
    return " < ".join(sites)


def _is_only_the_lock(fd: int, path: Path) -> bool:
    """*path* itself is the open file and no other name leads to it."""
    try:
        opened, named = os.fstat(fd), os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(named.st_mode) and named.st_nlink == 1 and os.path.samestat(opened, named)


def write_record(fd: int, path: Path, frame: Optional[FrameType]) -> bool:
    """Name this thread as the holder; True when ``clear_record`` is due. The caller has the lock on *path* and *fd*
    appends. Never raises ``OSError``."""
    if not _is_only_the_lock(fd, path):
        return False
    record = json.dumps({"pid": os.getpid(), "command": _command(), "thread": threading.current_thread().name,
                         "site": _call_site(frame), "at": time.time()})
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.write(fd, record.encode()[:_MAX_BYTES])
    return True


def clear_record(fd: int) -> None:
    """Before the release: the next holder may be a script that writes no record."""
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)


def begin_wait() -> None:
    _wait.seen, _wait.last = {}, None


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
    before, _wait.last = _wait.last, (raw, now)
    seen[raw] = seen.get(raw, 0.0) + (now - before[1] if before and before[0] == raw else 0.0)


def _exited(pid: int) -> bool:
    from gateway.status import _pid_exists

    return not _pid_exists(pid)


def describe_wait() -> str:
    """The holder this thread saw for the longest part of its wait, and how many others it saw."""
    seen = getattr(_wait, "seen", None) or {}
    _wait.seen = None
    if not seen:
        return "Holder: not seen."
    raw, held = max(seen.items(), key=lambda item: item[1])
    others = f"; {len(seen) - 1} other holder record(s) seen in this wait" if len(seen) > 1 else ""
    try:
        record = json.loads(raw)
        if _exited(record["pid"]):  # killed in its section: the record outlives the lock
            return (f"Holder: unnamed for {held:.1f}s of the wait (the record in the lock file is of pid "
                    f"{record['pid']}, which has exited; it was at {record['site']}){others}.")
        return (f"Holder: pid {record['pid']} ({record['command']}), thread {record['thread']}, at {record['site']}, "
                f"seen for {held:.1f}s of the wait, took it {time.time() - record['at']:.1f}s ago{others}.")
    except (ValueError, KeyError, TypeError):
        return (f"Holder: unnamed for {held:.1f}s of the wait (no record in the lock file: a script that takes "
                f"it without cron.jobs, or older code){others}.")
