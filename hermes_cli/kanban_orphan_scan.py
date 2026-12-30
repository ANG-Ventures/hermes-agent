"""The process walk of the terminal-workspace orphan sweep (``kanban_db.sweep_terminal_workspace_orphans``).

The walk answers one question for the whole host: which of our init-parented processes sit in which directory.
Every board asked it for itself, so a gateway with 32 boards walked every process 32 times in one tick, each
time holding the GIL that turns need (t_281d31ff). Inside :func:`shared` the boards use one walk for
``SHARE_SECONDS``. A shared answer only picks candidates: :func:`confirm` reads each of them again before
anything is signalled.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from contextvars import ContextVar
from typing import Any, Iterable, Iterator, Mapping, NamedTuple, Optional

import psutil

# Below the sweep's 300 s cadence, so each round of boards starts from a new walk.
SHARE_SECONDS = 120.0


class Orphan(NamedTuple):
    proc: psutil.Process
    cwd: str
    real_cwd: str


_SHARING: ContextVar[bool] = ContextVar("kanban_orphan_scan_sharing", default=False)
_LOCK = threading.Lock()
_last: Optional[tuple[float, list[Orphan]]] = None
_clock = time.monotonic


@contextlib.contextmanager
def shared(kanban_cfg: Mapping[str, Any]) -> Iterator[None]:
    """Sweeps in this context may use a walk another board did less than ``SHARE_SECONDS`` ago.
    ``kanban.orphan_sweep_shared_scan: false`` gives every board its own walk again."""
    token = _SHARING.set(kanban_cfg.get("orphan_sweep_shared_scan", True) is not False)
    try:
        yield
    finally:
        _SHARING.reset(token)


def orphans() -> list[Orphan]:
    """This user's init-parented processes and their directories; walked now unless :func:`shared`."""
    global _last
    if not _SHARING.get():
        return _walk()
    with _LOCK:  # one board walks, the others wait here without the GIL
        if _last is None or _clock() - _last[0] >= SHARE_SECONDS:
            _last = (_clock(), _walk())
        return _last[1]


def confirm(found: Iterable[Orphan]) -> list[Orphan]:
    """``found`` as is after a walk of our own; after a shared one, only the processes that are still the same
    process, still ours, still init-parented and still in the same directory."""
    found = list(found)
    if not _SHARING.get():
        return found
    from hermes_cli import kanban_db as kb

    same, uid = [], os.getuid()  # windows-footgun: ok (the sweep returns early without getuid)
    for item in found:
        try:
            if item.proc.is_running() and item.proc.uids().real == uid and kb._init_parented(item.proc, item.proc.ppid()):
                same.append(item)
        except (psutil.Error, OSError):
            continue
    cwds = _probe(item.proc.pid for item in same)
    return [item for item in same if cwds.get(item.proc.pid) == item.cwd]


def _probe(pids: Iterable[int]) -> dict[int, str]:
    # Out of process: a cwd on a dead NFS mount blocks psutil's cwd() with the GIL held.
    from hermes_proc_cwd import probe_cwds

    return probe_cwds(pids)


def _walk() -> list[Orphan]:
    from hermes_cli import kanban_db as kb

    me, uid = os.getpid(), os.getuid()  # windows-footgun: ok (the sweep returns early without getuid)
    procs = []
    for proc in psutil.process_iter(["pid", "ppid", "uids"]):
        info = proc.info
        pid = info.get("pid") or 0
        uids = info.get("uids")
        # uid before _init_parented: on Linux that reads the PARENT's name per process
        # (a 12.8k-process shared host spent seconds per tick on other users' parents).
        if pid <= 1 or pid == me or uids is None or uids.real != uid:
            continue
        if kb._init_parented(proc, info.get("ppid")):
            procs.append(proc)
    if not procs:
        return []
    from hermes_proc_cwd import probe_real_cwds

    # The real paths out of process too: this may run under the lock every board's sweep waits for.
    cwds = probe_real_cwds(p.pid for p in procs)
    return [Orphan(p, *cwds[p.pid]) for p in procs if p.pid in cwds]
