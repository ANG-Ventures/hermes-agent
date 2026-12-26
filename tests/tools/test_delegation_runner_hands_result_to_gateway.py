"""A deprioritised unit runner never holds the registry lock a gateway needs (t_c72cb596).

2026-12-25 (Studio, load 206): runners at nice 19 with a QoS clamp rewrote async-delegations.json under its lock and
held it 18 s at the median, 68 s at worst; the gateway does the same write in 1.2 s. Its dispatches were refused.
"""
from __future__ import annotations

import os
import threading
import time

import pytest

from agent.subagents import background as ad
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store
from tools import delegation_unit_worker as duw
from tools.delegation_store import spill

from tests.tools import test_async_delegation_result_never_lost as kept
from tests.tools import test_delegation_unit_worker as units
from tests.tools.test_async_delegation_lock_contention import _hold_lock
from tests.tools.test_delegation_unit_worker import Model, _parent, _record

home, unit = units.home, units.unit
short_waits, completions = kept.short_waits, kept.completions


class _AnotherProcess(set):
    """``spill._writers`` as the gateway sees it: the runner is not one of its threads."""

    def add(self, item):
        pass


@pytest.fixture
def lock_takers(monkeypatch):
    """The names of the threads that took the registry lock."""
    names = []

    def timing(path, write, started, acquired_at, caller="?"):
        if acquired_at is not None:
            names.append(threading.current_thread().name)

    monkeypatch.setattr(store, "_log_lock_timing", timing)
    return names


@pytest.fixture
def gateway(home, completions, monkeypatch):
    """A live gateway: its sweep marker is fresh and its drain ticks."""
    monkeypatch.setattr(spill, "_writers", _AnotherProcess())
    store.note_sweeper_serves()
    stop = threading.Event()

    def ticks():
        while not stop.wait(0.05):
            akb.drain_profile(home, "200:2.0", scan=lambda task_id: [])

    thread = threading.Thread(target=ticks, name="gateway", daemon=True)
    thread.start()
    yield
    stop.set()
    thread.join(10)


def test_dispatches_are_not_refused_while_a_slow_runner_finishes(unit, gateway, short_waits, completions, monkeypatch):
    """The runner gets so little CPU that two dispatches are decided during each of its loads of the registry."""
    monkeypatch.setattr(spill, "DISPATCH_BUDGET_SECONDS", 0.4)
    runner_thread, real, decided = threading.current_thread(), store._load, threading.Semaphore(0)

    def load(*args, **kwargs):
        if threading.current_thread() is runner_thread:
            while decided.acquire(blocking=False):
                pass
            assert decided.acquire(timeout=30) and decided.acquire(timeout=30)
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "_load", load)
    refusals, done = [], threading.Event()

    def dispatches():
        while not done.wait(0.05):
            refusals.append(ad.preflight_admission(max_async_children=3, durable=True))
            decided.release()

    dispatcher = threading.Thread(target=dispatches, daemon=True)
    dispatcher.start()
    assert duw.run(runner_factory=Model().factory, parent_factory=_parent) == 0
    done.set()
    dispatcher.join(10)
    assert refusals and [r for r in refusals if r is not None] == []
    assert completions.get(timeout=10)["summary"] == "unit answer"


@pytest.mark.parametrize("raises, state", [(None, "done"), (ValueError("boom"), "failed")])
def test_the_gateway_writes_the_result_and_the_runner_never_takes_the_lock(
        unit, home, gateway, completions, lock_takers, raises, state):
    lock_takers.clear()  # the fixtures dispatched the unit from this thread
    assert duw.run(runner_factory=Model(raises=raises).factory, parent_factory=_parent) == 0
    assert set(lock_takers) == {"gateway"}
    assert _record(unit.did)["state"] == state
    payload = completions.get(timeout=10)
    assert payload["delegation_id"] == unit.did
    assert payload["summary"] == "unit answer" if state == "done" else "boom" in payload["error"]
    akb.drain_profile(home, "200:2.0", scan=lambda task_id: [])
    assert completions.empty() and kept._undelivered() == [] and kept._unclaimed() == []


def test_a_gateway_that_does_not_drain_leaves_the_write_to_the_runner(unit, monkeypatch, caplog):
    """An old gateway, or a stalled one: its marker is fresh but nobody takes the file."""
    monkeypatch.setattr(spill, "HANDOFF_SECONDS", 0.3)
    store.note_sweeper_serves()
    assert duw.run(runner_factory=Model().factory, parent_factory=_parent) == 0
    assert "async_delegation_handoff_not_taken" in caplog.text
    assert _record(unit.did)["state"] == "done" and kept._undelivered() == []


def test_the_runner_does_not_wait_for_a_gateway_that_is_gone(unit, caplog):
    store.note_sweeper_serves()
    gone = time.time() - spill.DRAIN_ALIVE_SECONDS - 5
    os.utime(store.sweep_marker_path(), (gone, gone))
    t0 = time.monotonic()
    assert duw.run(runner_factory=Model().factory, parent_factory=_parent) == 0
    assert time.monotonic() - t0 < spill.HANDOFF_SECONDS
    assert "async_delegation_handoff_not_taken" not in caplog.text and _record(unit.did)["state"] == "done"


@pytest.mark.skipif(os.name == "nt", reason="a reader keeps the lock on Windows")
def test_a_unit_starts_while_the_lock_is_held(unit):
    holder = _hold_lock(3.0)
    body, record = duw.read_unit(unit.task_id)
    assert record["delegation_id"] == body["delegation_id"] == unit.did
    assert holder.is_alive(), "the read waited for the holder"
