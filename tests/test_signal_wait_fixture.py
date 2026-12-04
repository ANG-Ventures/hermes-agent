"""tests/_fixtures/signal_wait.py: a child's wait must end when the signal's C handler ran before it.

The lost wakeup behind main run 47402600271 (four SIGTERM tests, child parked in clock_nanosleep
after SIGTERM, t_af257407) needs the C handler to run in the few microseconds between the last
pending-signal check and the sleep syscall. This test makes that ordering deterministic: the main
thread blocks SIGTERM, so the kernel hands it to an idle helper thread, whose C handler queues the
Python handler without interrupting the main thread's blocking call. ``time.sleep`` sleeps on
through it (the control arm); ``wait_for_signal`` returns and the handler runs.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

_CHILD = textwrap.dedent(
    """
    import os, signal, sys, threading, time
    from tests._fixtures.signal_wait import arm_signal_wakeup, wait_for_signal

    signal.signal(signal.SIGTERM, lambda *_: os._exit(7))
    wake = arm_signal_wakeup()
    threading.Thread(target=threading.Event().wait, daemon=True).start()  # SIGTERM unblocked here
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})  # ... and blocked in the main thread
    print("READY", flush=True)
    if sys.argv[1] == "sleep":
        time.sleep(60)
    else:
        wait_for_signal(wake, 60)
    """
)


def _signal_child(mode: str, settle_s: float) -> int | None:
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, mode], cwd=str(REPO), stdout=subprocess.PIPE,
                            text=True, env={**os.environ, "PYTHONPATH": str(REPO)})
    try:
        assert proc.stdout.readline().strip() == "READY"
        proc.send_signal(signal.SIGTERM)
        try:
            return proc.wait(timeout=settle_s)
        except subprocess.TimeoutExpired:
            return None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


@pytest.mark.platforms("linux")
def test_time_sleep_misses_a_signal_whose_handler_ran_on_another_thread():
    """Control: the harness reproduces the lost wakeup, so the arm below proves something."""
    started = time.monotonic()
    assert _signal_child("sleep", 3) is None, "time.sleep woke up: the harness no longer reproduces the race"
    assert time.monotonic() - started < 30


@pytest.mark.platforms("linux")
def test_wait_for_signal_returns_and_runs_the_handler():
    assert _signal_child("wait", 30) == 7
