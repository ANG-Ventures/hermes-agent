"""The dispatcher tick waits its turn for the board lock (t_3e5a3881).

2026-12-26, 08:17 to 08:45: 4 ticks ran and 11 were skipped, because the tick tried the lock once while every
``kanban admit`` polled it for up to 300 s.
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatch_turn as turn


class Clock:
    """The turn module's clock: a sleep advances it and calls ``on_sleep`` with the new time."""

    def __init__(self, on_sleep=lambda now: None):
        self.now, self.on_sleep = 0.0, on_sleep

    def install(self, monkeypatch):
        monkeypatch.setattr(turn, "time", SimpleNamespace(
            monotonic=lambda: self.now, time=lambda: 1_800_000_000.0 + self.now, sleep=self.sleep))
        return self

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep(self.now)


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return kb.kanban_db_path(board="default")


@pytest.fixture
def conn(db_path):
    with kbc.connect_closing() as c:
        yield c


@pytest.fixture
def holder(db_path):
    """The board lock, held by an admit until ``close()``."""
    held = contextlib.ExitStack()
    assert held.enter_context(kbc._dispatch_tick_lock(db_path, who="admit t_hold"))
    with held:
        yield held


def test_a_tick_runs_when_the_lock_is_released_after_5_s(conn, holder, monkeypatch):
    tid = kb.create_task(conn, title="t", assignee="w")
    monkeypatch.setattr(kbd, "_dispatch_once_locked",
                        lambda c, **kw: kb.DispatchResult(spawned=[(tid, "w", "")]))
    Clock(lambda now: holder.close() if now >= 5 else None).install(monkeypatch)
    res = kbd.dispatch_once(conn, lock_wait_s=turn.TICK_LOCK_WAIT_S)
    assert not res.skipped_locked and res.spawned == [(tid, "w", "")]
    assert res.lock_waited_s == pytest.approx(5.0, abs=0.1)


def test_a_lock_held_for_60_s_skips_the_tick_at_its_bound_and_names_the_holder(conn, holder, monkeypatch, caplog):
    clock = Clock(lambda now: holder.close() if now >= 60 else None).install(monkeypatch)
    with caplog.at_level(logging.WARNING):
        res = kbd.dispatch_once(conn, lock_wait_s=turn.TICK_LOCK_WAIT_S)
    assert res.skipped_locked and clock.now == pytest.approx(15.0)
    assert res.lock_holder["pid"] == os.getpid()
    [line] = [m for m in caplog.messages if m.startswith("skipped: board dispatcher lock")]
    assert f"pid {os.getpid()}" in line and "(admit t_hold)" in line and "this tick waited 15.0s" in line


def test_an_admit_leaves_the_free_lock_to_the_waiting_tick(conn, holder, monkeypatch):
    """The lock is free and the admit asks first, between two polls of the waiting tick: the tick still gets it."""
    order = []
    monkeypatch.setattr(kbd, "_dispatch_once_locked", lambda c, **kw: order.append(kw["entry"]) or kb.DispatchResult())

    def admit_between_polls(_now):
        if not order:
            holder.close()
            assert kbd.admit_once(conn, "t_queued", "studio", lock_wait_s=0).skipped_locked

    Clock(admit_between_polls).install(monkeypatch)
    kbd.dispatch_once(conn, lock_wait_s=turn.TICK_LOCK_WAIT_S)
    assert not kbd.admit_once(conn, "t_queued", "studio", lock_wait_s=0).skipped_locked
    assert order == ["gateway", "admit"]


def test_the_waiting_tick_gets_the_next_gap_before_queued_admits(db_path, holder, monkeypatch):
    """Real locks, eight real ``admit_once`` callers already queued: the tick is first, then every admit runs."""
    order = []
    monkeypatch.setattr(kbd, "_dispatch_once_locked", lambda c, **kw: order.append(kw["entry"]) or kb.DispatchResult())
    skipped = []

    def admit():
        with kbc.connect_closing() as own:
            skipped.append(kbd.admit_once(own, "t_queued", "studio", lock_wait_s=60).skipped_locked)

    def tick():
        with kbc.connect_closing() as own:
            kbd.dispatch_once(own, lock_wait_s=30)

    ticker = threading.Thread(target=tick)
    admits = [threading.Thread(target=admit) for _ in range(8)]
    for t in (*admits, ticker):
        t.start()
    assert kbc.poll_until(lambda: turn.tick_is_waiting(db_path), 20, 0.01)
    holder.close()
    for t in (ticker, *admits):
        t.join(60)
    assert order == ["gateway"] + ["admit"] * 8
    assert skipped == [False] * 8


def test_admit_is_not_starved_when_ticks_are_frequent(conn, db_path, holder, monkeypatch):
    """Ticks that wait back to back (two dispatchers, a short interval) leave admit at least half of the time."""
    seen = []
    clock = Clock(lambda now: seen.append((now, turn.tick_is_waiting(db_path)))).install(monkeypatch)
    while clock.now < 180:
        assert kbd.dispatch_once(conn, lock_wait_s=turn.TICK_LOCK_WAIT_S).skipped_locked
    share = sum(waiting for _, waiting in seen) / len(seen)
    assert 0.25 < share <= 0.51
    since = longest = 0.0
    for now, waiting in seen:
        since = since if waiting else now
        longest = max(longest, now - since)
    assert longest <= turn.TICK_LOCK_WAIT_S + 0.1

    # A frequent tick in the other half of the window: the gap goes to the admit.
    monkeypatch.setattr(kbd, "_dispatch_once_locked", lambda c, **kw: kb.DispatchResult())
    ran = []

    def admit_in_the_gap(_now):
        if not ran and not turn.tick_is_waiting(db_path):
            holder.close()
            ran.append(kbd.admit_once(conn, "t_queued", "studio", lock_wait_s=0).skipped_locked)

    clock.on_sleep = admit_in_the_gap
    while not ran:
        kbd.dispatch_once(conn, lock_wait_s=turn.TICK_LOCK_WAIT_S)
    assert ran == [False]


def test_a_dispatcher_that_died_waiting_leaves_no_turn(db_path):
    stale = turn._turn_path(db_path)
    stale.write_text("1800000000.0", encoding="ascii")
    assert not turn.tick_is_waiting(db_path)


def test_a_one_try_tick_takes_no_turn(conn, db_path, holder):
    assert kbd.dispatch_once(conn).skipped_locked
    assert not turn._turn_path(db_path).exists()


@pytest.mark.parametrize("op", ["truncate", "write"])
def test_a_stamp_that_cannot_be_written_means_no_turn_and_the_tick_still_runs(
        conn, db_path, holder, monkeypatch, op):
    """A full disk under the turn file: the tick keeps polling the board lock and admits are not held off."""
    real_open = Path.open

    class FullDisk:
        def __init__(self, handle):
            self._handle = handle

        def __getattr__(self, name):
            return self._refuse if name == op else getattr(self._handle, name)

        def _refuse(self, *_a):
            raise OSError(28, "No space left on device")

    def opened(path, mode="r", *a, **kw):
        handle = real_open(path, mode, *a, **kw)
        return FullDisk(handle) if path == turn._turn_path(db_path) and mode == "a+b" else handle

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(kbd, "_dispatch_once_locked", lambda c, **kw: kb.DispatchResult())
    waiting = []

    def look(now):
        waiting.append(turn.tick_is_waiting(db_path))
        if now >= 5:
            holder.close()

    Clock(look).install(monkeypatch)
    res = kbd.dispatch_once(conn, lock_wait_s=turn.TICK_LOCK_WAIT_S)
    assert not res.skipped_locked and res.lock_waited_s == pytest.approx(5.0, abs=0.1)
    assert waiting and not any(waiting)


def test_an_admit_yields_when_a_tick_takes_its_turn_after_the_first_look(conn, db_path, monkeypatch):
    """The tick claims its turn between the admit's look and the admit's lock: the admit hands the lock back."""
    ran = []
    monkeypatch.setattr(kbd, "_dispatch_once_locked", lambda c, **kw: ran.append(kw["entry"]) or kb.DispatchResult())
    real_lock = kbc._dispatch_tick_lock
    waiting_tick = turn._Turn(db_path, turn.TICK_LOCK_WAIT_S)

    def lock_after_the_claim(path, who=""):
        waiting_tick.claim()
        return real_lock(path, who)

    monkeypatch.setattr(kbc, "_dispatch_tick_lock", lock_after_the_claim)
    assert kbd.admit_once(conn, "t_queued", "studio", lock_wait_s=0).skipped_locked and not ran
    with real_lock(db_path) as free:
        assert free
    waiting_tick.close()
    monkeypatch.setattr(kbc, "_dispatch_tick_lock", real_lock)
    assert not kbd.admit_once(conn, "t_queued", "studio", lock_wait_s=0).skipped_locked and ran == ["admit"]
