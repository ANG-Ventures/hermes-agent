"""A macOS worker in the Utility tier runs at normal speed while it holds a board's write lock (t_6ed5ec48), or the
writer mutex of a session store (``persistence/sqlite/_state/write.py``, t_45dbc53f).

``taskpolicy -c utility`` (``kanban.worker_cpu_priority: background``) and launchd's default process type both put a
ceiling on the whole process: priority 20 of 63. A busy Mac pauses such a thread for up to seconds, and when it holds
the board's lock every other writer waits with it.

A process cannot raise itself above that ceiling with ``pthread_set_qos_class_self_np``, a QoS override,
``setpriority`` or a thread precedence: each reports success and changes nothing. The time-constraint policy is the
one that the ceiling does not cover, so the thread has it from just before BEGIN until COMMIT or ROLLBACK has
returned. In the Background tier (``taskpolicy -b`` or ``-c background``) that has no effect either.

The kernel drops a time-constraint thread to priority 0 once it has computed for 1 s without a pause, which is far
worse than Utility. ``check`` therefore ends the lift after ``MAX_CPU_S``. It runs after each statement and, through
SQLite's progress handler, every ``PROGRESS_STEPS`` steps inside a long one.

Off switch: ``touch ~/.hermes/state/kanban-lock-lift.off`` (the root home, for every profile). A process looks once, at
its first write that would be lifted, so the file acts on each worker that starts after it. No deploy, no restart.
"""
from __future__ import annotations

import ctypes
import functools
import sqlite3
import sys
import threading
import time
from typing import Iterator, NamedTuple, Optional

from hermes_constants import get_default_hermes_root

MAX_CPU_S = 0.25
PROGRESS_STEPS = 10_000         # SQLite runs tens of millions a second; a heartbeat takes a few hundred
UTILITY_CEILING = 20            # highest priority a thread can have under the Utility clamp

# <mach/thread_policy.h>, <mach/thread_info.h>, <mach/policy.h>
_STANDARD_POLICY, _TIME_CONSTRAINT_POLICY = 1, 2
_EXTENDED_INFO, _EXTENDED_INFO_WORDS = 5, 28
_POLICY_WORD, _MAX_PRIORITY_WORD = 5, 11
_POLICY_TIMESHARE = 1
_PERIOD_NONE, _COMPUTATION_NS, _CONSTRAINT_NS, _PREEMPTIBLE = 0, 5_000_000, 10_000_000, 1


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


class _Darwin(NamedTuple):
    lib: ctypes.PyDLL
    time_constraint: ctypes.Array
    standard: ctypes.Array


@functools.cache
def _darwin() -> Optional[_Darwin]:
    if sys.platform != "darwin":
        return None
    lib = ctypes.PyDLL(None)    # PyDLL keeps the GIL: these calls take microseconds
    lib.pthread_self.restype = ctypes.c_void_p
    lib.pthread_mach_thread_np.argtypes = [ctypes.c_void_p]
    lib.pthread_mach_thread_np.restype = ctypes.c_uint32
    base = _Timebase()
    lib.mach_timebase_info(ctypes.byref(base))
    computation, constraint = (ns * base.denom // base.numer for ns in (_COMPUTATION_NS, _CONSTRAINT_NS))
    return _Darwin(lib, (ctypes.c_uint32 * 4)(_PERIOD_NONE, computation, constraint, _PREEMPTIBLE),
                   (ctypes.c_uint32 * 1)(1))


def _info(lib: ctypes.PyDLL, thread: int) -> tuple[int, int]:
    """(scheduling policy, highest allowed priority) of ``thread``; (0, 0) when the kernel does not say."""
    words, count = (ctypes.c_int32 * _EXTENDED_INFO_WORDS)(), ctypes.c_uint32(_EXTENDED_INFO_WORDS)
    if lib.thread_info(thread, _EXTENDED_INFO, words, ctypes.byref(count)):
        return 0, 0
    return words[_POLICY_WORD], words[_MAX_PRIORITY_WORD]


_running = threading.local()    # .lift: the Lift that this thread's policy belongs to


@functools.cache
def _switched_off() -> bool:
    return (get_default_hermes_root() / "state" / "kanban-lock-lift.off").exists()


class Lift:
    """One lift of the calling thread, from ``start`` to ``end``. A thread that is not held at the Utility ceiling is
    left alone, and so is every thread off macOS. A write on one board inside a write on another shares the outer
    write's lift: it checks that one's CPU limit and does not end it. ``conn`` is the connection that writes; its
    progress handler is ours until ``end``. Without one nothing could check the CPU limit, so there is no lift."""

    def __init__(self, conn: Optional[sqlite3.Connection]) -> None:
        self._thread, self._cpu, self._conn, self._over = 0, 0.0, conn, False
        self._owner: Optional[Lift] = None
        self._caught: Optional[BaseException] = None

    @property
    def applied(self) -> bool:
        return self._owner is not None

    @property
    def ended_early(self) -> bool:
        return self._owner is not None and self._owner._over

    def start(self) -> None:
        darwin = _darwin()
        if darwin is None or self._conn is None:
            return
        self._owner = getattr(_running, "lift", None)
        if self._owner is None:
            thread = darwin.lib.pthread_mach_thread_np(darwin.lib.pthread_self())
            if _info(darwin.lib, thread) != (_POLICY_TIMESHARE, UTILITY_CEILING) or _switched_off():
                return
            # Ours before the call: an interrupt right after it must still find something to end.
            self._thread, self._cpu, self._owner, _running.lift = thread, time.thread_time(), self, self
            if darwin.lib.thread_policy_set(thread, _TIME_CONSTRAINT_POLICY, darwin.time_constraint, 4):
                self._restore()
                self._owner = None
                return
        handler = self._handler()
        next(handler)       # to its first yield, inside the try
        self._conn.set_progress_handler(handler.__next__, PROGRESS_STEPS)

    def _handler(self) -> Iterator[int]:
        """SQLite's progress handler. A signal such as Ctrl-C can be handled while it runs. sqlite3 would drop the
        exception and interrupt the statement, and an interrupted INSERT, UPDATE or DELETE rolls the whole write back.
        So it is kept for ``raise_caught`` and the statement runs on, as it does without a handler.

        A generator, because it resumes inside the ``try``: a function takes the signal before it gets to one."""
        while True:
            try:
                yield 0
                self.check()
            except GeneratorExit:
                raise
            except BaseException as exc:  # health: allow BLE001 -- not swallowed: raise_caught raises it again
                self._caught = exc

    def raise_caught(self) -> None:
        exc, self._caught = self._caught, None
        if exc is not None:
            raise exc

    def check(self) -> None:
        owner = self._owner
        if owner is not None and owner._thread and time.thread_time() - owner._cpu > MAX_CPU_S:
            owner._over = True
            owner._restore()    # the handler stays: SQLite forbids changing it from inside a statement

    def end(self) -> None:
        """Back to the tier the process was started in. Safe to call again."""
        self._restore()
        self.detach()

    def detach(self) -> None:
        """Take the progress handler off the connection; the thread stays lifted until ``end``."""
        conn, self._conn = self._conn, None
        if conn is not None and self.applied:
            conn.set_progress_handler(None, 0)

    def _restore(self) -> None:
        darwin = _darwin()
        if self._thread and darwin is not None:
            darwin.lib.thread_policy_set(self._thread, _STANDARD_POLICY, darwin.standard, 1)
            self._thread, _running.lift = 0, None
