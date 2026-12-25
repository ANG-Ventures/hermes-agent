"""A SIGTERM'd finite ``GatewayChatView`` run is gone within ``HERMES_SIGTERM_GRACE``, whatever its loop does.

The owner is a stub in a real child process: the signal, its handler and the exit status are real.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX signals")

_CHILD = """
import asyncio, sys, time
from hermes_cli.gateway_chat_view import GatewayChatView
mode = sys.argv[1]

class Owner:
    def __init__(self):
        self.events = asyncio.Queue()

    async def rpc(self, method, **params):
        if method == "prompt.submit":
            asyncio.get_running_loop().call_later(0.1, running)
            return {"admission_id": "a", "status": "started"}
        print(method, params.get("terminal_error"), flush=True)
        if mode == "silent":
            await asyncio.sleep(params.get("_timeout") or 30)
            raise TimeoutError
        return {"admission_id": "a", "status": "started"}  # stopping, never settles

def running():
    print("ready", flush=True)
    if mode == "blocked":
        time.sleep(60)

async def main():
    await GatewayChatView(Owner(), {"stored_session_id": "s"}, quiet=True).run("hi", oneshot=True)

asyncio.run(main())
"""


def _kill(mode, grace, *repeats):
    """``(rc, seconds from the first SIGTERM to the exit, the stops it sent)``; *repeats*: delays of more SIGTERMs."""
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    env.pop("HERMES_SIGTERM_GRACE", None)
    if grace is not None:
        env["HERMES_SIGTERM_GRACE"] = grace
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, mode], env=env,
                            stdout=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        assert proc.stdout.readline() == "ready\n"
        begin = time.monotonic()
        proc.terminate()
        for delay in repeats:
            time.sleep(delay)  # health: allow HX013 -- the gap between two kills is what is tested
            proc.terminate()
        proc.wait(timeout=20)
        return proc.returncode, time.monotonic() - begin, proc.stdout.read().splitlines()
    finally:
        proc.kill()
        proc.communicate()


@pytest.mark.parametrize("mode", ["blocked", "silent", "unsettled"])
def test_one_sigterm_ends_the_run_at_the_grace(mode):
    """``blocked``: the loop never runs again. ``silent``: the owner never answers the stop. ``unsettled``: it
    answers, the turn never settles. One deadline covers all three."""
    rc, took, stops = _kill(mode, "0.5")
    assert rc == -signal.SIGTERM
    assert 0.4 < took < 1.4
    assert stops == ([] if mode == "blocked" else ["prompt.cancel signal_15"])


def test_the_default_grace_is_the_quiet_paths():
    rc, took, _ = _kill("unsettled", None)
    assert rc == -signal.SIGTERM and 1.4 < took < 3


def test_a_repeated_sigterm_ends_a_blocked_run_at_once():
    rc, took, _ = _kill("blocked", "15", 0.5)
    assert rc == -signal.SIGTERM and took < 2


def test_timeout1s_double_sigterm_is_one_kill():
    """``timeout`` signals its child and then the child's process group: two SIGTERMs back to back. The second
    must not cut the stop that names the signal."""
    rc, _, stops = _kill("unsettled", "1", 0.02)
    assert rc == -signal.SIGTERM and stops == ["prompt.cancel signal_15"]
