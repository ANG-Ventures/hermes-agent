"""A macOS worker in the Utility tier runs at normal speed while it holds a board's write lock (t_6ed5ec48).

``taskpolicy -c utility`` (``kanban.worker_cpu_priority: background``) and launchd's default process type both put a
ceiling on the whole process: priority 20 of 63. A busy Mac pauses such a thread for up to seconds, and when it holds
the board's lock every other writer waits with it.

A process cannot raise itself above that ceiling with ``pthread_set_qos_class_self_np``, a QoS override,
``setpriority`` or a thread precedence: each reports success and changes nothing. The time-constraint policy is the
one that the ceiling does not cover, so the thread has it from just before BEGIN until COMMIT or ROLLBACK has
returned. In the Background tier (``taskpolicy -b`` or ``-c background``) that has no effect either.

The kernel drops a time-constraint thread to priority 0 once it has computed for 1 s without a pause, which is far
worse than Utility. ``check`` therefore ends the lift after ``MAX_CPU_S``.
"""
from __future__ import annotations

import ctypes
import functools
import sys
import time
from typing import NamedTuple, Optional

MAX_CPU_S = 0.25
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


class Lift:
    """One lift of the calling thread. A thread that is not held at the Utility ceiling, or that is already lifted
    (a write on one board inside a write on another), is left alone, and so is every thread off macOS."""

    def __init__(self) -> None:
        self._thread = 0
        darwin = _darwin()
        if darwin is None:
            return
        thread = darwin.lib.pthread_mach_thread_np(darwin.lib.pthread_self())
        if _info(darwin.lib, thread) != (_POLICY_TIMESHARE, UTILITY_CEILING):
            return
        if darwin.lib.thread_policy_set(thread, _TIME_CONSTRAINT_POLICY, darwin.time_constraint, 4) == 0:
            self._thread, self._cpu = thread, time.thread_time()

    def check(self) -> None:
        if self._thread and time.thread_time() - self._cpu > MAX_CPU_S:
            self.end()

    def end(self) -> None:
        """Back to the tier the process was started in. Safe to call again."""
        thread, self._thread = self._thread, 0
        darwin = _darwin()
        if thread and darwin is not None:
            darwin.lib.thread_policy_set(thread, _STANDARD_POLICY, darwin.standard, 1)
