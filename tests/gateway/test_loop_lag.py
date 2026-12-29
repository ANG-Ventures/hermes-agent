"""t_4060d18a: the gateway logs its event loop's lag once a minute and every long full garbage collection."""
from __future__ import annotations

import asyncio
import gc
import logging
import re
import threading
import time

from gateway.loop_lag import LoopLagMeter
from tests.waiting import async_wait_until


def _lines(caplog, phase: str) -> list[dict[str, str]]:
    found = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"PHASE={phase} ")]
    return [dict(re.findall(r"(\w+)=(\S+)", line)) for line in found]


def _run(caplog, body, **meter) -> None:
    async def scenario():
        armed = LoopLagMeter(asyncio.get_running_loop(), interval=0.02, **meter)
        try:
            await body()
        finally:
            armed.stop()

    with caplog.at_level(logging.INFO, logger="gateway.loop_lag"):
        asyncio.run(scenario())


def test_a_forced_pause_of_the_loop_is_one_late_sample_in_the_next_line(caplog):
    async def stall():
        time.sleep(0.6)  # health: allow HX013 -- the stall of the loop is what the meter must report
        await async_wait_until(lambda: _lines(caplog, "loop_lag"), timeout=30)

    _run(caplog, stall, report_every=0.5)

    line = _lines(caplog, "loop_lag")[0]
    assert float(line["max_ms"]) >= 500
    assert (line["samples"], line["over_200ms"]) == ("1", "1"), "one stall is one sample, not one per missed tick"


class _SlowToFree:
    """Garbage in a cycle whose finalizer makes the collection that frees it take ``seconds``."""

    def __init__(self, seconds: float) -> None:
        self.seconds, self.me = seconds, self

    def __del__(self) -> None:
        time.sleep(self.seconds)  # health: allow HX013 -- the length of the collection is the behaviour under test


def test_a_long_full_collection_is_logged_with_its_thread_and_a_short_one_is_not(caplog):
    def collect(name: str, seconds: float) -> None:
        threading.current_thread().name = name
        _SlowToFree(seconds)
        gc.collect()

    async def pauses():
        for name, seconds in (("quick", 0.0), ("slow", 0.4)):
            await asyncio.to_thread(collect, name, seconds)
        await async_wait_until(lambda: any(line["thread"] == "slow" for line in _lines(caplog, "gc_pause")), timeout=30)

    gc.collect()  # what the test process left behind is not ours to time
    _run(caplog, pauses)

    lines = _lines(caplog, "gc_pause")
    [slow] = [line for line in lines if line["thread"] == "slow"]
    assert slow["generation"] == "2" and float(slow["ms"]) >= 400 and int(slow["collected"]) >= 1
    assert all(float(line["ms"]) >= 100 for line in lines)


def test_the_gateway_arms_the_meter_even_without_the_watchdog_and_stop_disarms_it():
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner

    async def scenario():
        runner = object.__new__(GatewayRunner)
        runner.config = GatewayConfig(loop_watchdog=False)
        before = list(gc.callbacks)
        runner._start_loop_liveness_guards(asyncio.get_running_loop())
        armed = list(gc.callbacks)
        runner._start_loop_liveness_guards(asyncio.get_running_loop())
        assert len(armed) == len(before) + 1 and gc.callbacks == armed
        runner._stop_loop_liveness_guards()
        assert gc.callbacks == before and runner._loop_lag_meter is None

    asyncio.run(scenario())
