"""A deprioritised unit runner never holds the registry lock a gateway needs (t_c72cb596).

2026-12-25 (Studio, load 206): runners at nice 19 with a QoS clamp rewrote async-delegations.json under its lock and
held it 18 s at the median, 68 s at worst; the gateway does the same write in 1.2 s. Its dispatches were refused.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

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


def _finished(unit, home, **extra):
    payload = store.append_terminal(unit.did, unit.attempt, {"status": "completed", "summary": "x", **extra},
                                    "completed", queued_boot_id=None)
    event = {**payload, "_registry_profile_home": str(home)}
    ad._persist_dispatch({"delegation_id": unit.did, "session_key": event["session_key"], "origin_ui_session_id": "",
                          "parent_session_id": None, "dispatched_at": event["dispatched_at"]})
    ad._persist_completion(event, {"status": "completed", "summary": "x"})
    with ad._ledger() as ledger:
        assert ledger.delegation_mirror.get_delegation_receipt(delegation_id=unit.did).delivery_state == "pending"
    return event


def test_a_claim_waits_for_a_writer_that_is_dropping_the_event(unit, home, monkeypatch):
    """The writer holds the lock and has not replaced the file yet: the old file still says pending."""
    event = _finished(unit, home)
    real, writing, go_on = store._write, threading.Event(), threading.Event()

    def paused(*args, **kwargs):
        writing.set()
        assert go_on.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "_write", paused)
    dropper = threading.Thread(target=store.acknowledge, args=(event["event_id"],),
                               kwargs={"outcome": "dropped", "reason": "gone", "profile_home": home}, daemon=True)
    dropper.start()
    assert writing.wait(10)
    threading.Timer(0.5, go_on.set).start()
    assert ad.claim_completion_delivery(unit.did, "consumer", event=event) is False
    dropper.join(10)


def test_a_pending_event_is_claimed(unit, home):
    assert ad.claim_completion_delivery(unit.did, "consumer", event=_finished(unit, home)) is True


@pytest.mark.parametrize("killed_before_unlink", [False, True])
def test_a_handed_off_result_that_cannot_be_archived_keeps_its_accounting(
        unit, home, completions, monkeypatch, killed_before_unlink):
    monkeypatch.setattr(spill, "_taken_by_drain", lambda *args: True)
    result = {"status": "completed", "summary": "answer", "api_calls": 7, "duration_seconds": 3.5,
              "exit_reason": "completed", "extra": Path("metadata")}
    assert store.append_terminal(unit.did, unit.attempt, result, "completed", hand_to_drain=True) is None
    if killed_before_unlink:
        with monkeypatch.context() as patch:
            patch.setattr(spill.Path, "unlink", lambda *a, **k: None)
            akb._deliver_spilled(home, "200:2.0", {"queued": 0})
        assert len(kept._undelivered()) == 1
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    payload = completions.get_nowait()
    assert spill.PARTIAL_KEY not in payload
    # As when the runner writes it itself: a reduced result is never recorded as the execution's archive.
    assert "result" not in _record(unit.did)["terminal"]
    assert (payload["summary"], payload["api_calls"], payload["duration_seconds"], payload["exit_reason"]) == (
        "answer", 7, 3.5, "completed")
    assert completions.empty() and kept._undelivered() == [] and kept._unclaimed() == []


def test_the_drain_shrinks_before_it_writes_and_only_when_a_result_waits(unit, home, completions, monkeypatch):
    calls, real = [], store._append_terminal_once
    monkeypatch.setattr(store, "shrink_registry", lambda path: calls.append("shrink"))
    monkeypatch.setattr(store, "_append_terminal_once", lambda *a, **k: calls.append("write") or real(*a, **k))
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert calls == []
    monkeypatch.setattr(spill, "_taken_by_drain", lambda *args: True)
    store.append_terminal(unit.did, unit.attempt, {"status": "completed", "summary": "x"}, "completed",
                          hand_to_drain=True)
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert calls == ["shrink", "write"]
