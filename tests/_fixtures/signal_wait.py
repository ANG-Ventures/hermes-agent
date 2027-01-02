"""A child process's "run until the test signals me" wait that cannot miss the signal (t_af257407).

Tests that stop a child with SIGTERM let it print ``READY`` and then ``time.sleep(600)``. The
parent signals as soon as it reads the line. If the signal's C handler runs after the
interpreter's last pending-signal check and before ``clock_nanosleep`` starts, the Python handler
is only queued: the sleep is not interrupted and the child sits out the whole sleep. Measured on
A CI host (CPython 3.14.8, load ~220/256): 20 of 60 000 such children were still asleep 10 s after
SIGTERM, with SigPnd 0, SIGTERM caught, wchan hrtimer_nanosleep. Main run 47402600271 shows the
same stacks (only the main thread, parked in clock_nanosleep at the sleep line).

``arm_signal_wakeup`` points ``signal.set_wakeup_fd`` at a pipe, so the C handler writes a byte
whenever the signal lands. ``wait_for_signal`` selects on that pipe: a signal that arrived before
the wait leaves the byte behind and the select returns at once; the Python handler then runs at
the next bytecode boundary. Arm it in the main thread BEFORE the child announces readiness.
"""

from __future__ import annotations

import os
import select
import signal
import time


def arm_signal_wakeup() -> int:
    """Route every caught signal's wakeup byte to a fresh pipe; return its read end."""
    r, w = os.pipe()
    os.set_blocking(w, False)
    signal.set_wakeup_fd(w)
    return r


def wait_for_signal(fd: int, seconds: float) -> None:
    """Block up to ``seconds`` or until a signal's handler has run (it usually exits)."""
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        if select.select([fd], [], [], left)[0]:
            os.read(fd, 512)  # the queued Python handler runs right after this call returns
