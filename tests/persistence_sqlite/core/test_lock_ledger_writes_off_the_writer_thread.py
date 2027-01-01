"""The lock-holder ledger never does its file I/O on a thread that holds the write lock (t_45dbc53f).

98 of 285 stack samples of background delegation units' long holds were inside the ledger's own file writes, made
between the last statement and COMMIT. A slow hold made itself slower, for every queued child.
"""

import json
import os
import threading
from pathlib import Path

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import lockowners


@pytest.fixture
def db(tmp_path):
    d = StoreHolder(tmp_path / "state.db")
    yield d
    d.close()


def _play_the_watchdog(monkeypatch):
    monkeypatch.setattr(lockowners, "_HOLD_RECORD_MIN_S", 0.0)
    monkeypatch.setattr(lockowners, "_watchdog_running", True)  # no real watchdog: the test runs its ticks
    monkeypatch.setattr(lockowners, "_watchdog_pid", os.getpid())


def _tick():
    for hold in lockowners._select_due_holds() or ():
        lockowners._publish_holding(hold)
    lockowners._publish_deferred()


def test_a_long_hold_writes_no_ledger_file_on_the_writer_thread(db, monkeypatch):
    _play_the_watchdog(monkeypatch)
    wrote_on = []
    for name in ("_write_record", "_append_history"):
        real = getattr(lockowners, name)
        monkeypatch.setattr(lockowners, name, lambda *a, _real=real, _name=name, **k: (
            wrote_on.append((_name, threading.get_ident())), _real(*a, **k))[1])

    def body(_conn):  # the watchdog publishes "holding" while the callback still runs, so commit has a phase to add
        ticker = threading.Thread(target=_tick)
        ticker.start()
        ticker.join()

    db._execute_write(body)
    writer = threading.get_ident()
    assert wrote_on, "the watchdog published the hold"
    assert [name for name, tid in wrote_on if tid == writer] == []

    _tick()
    rec = json.loads((Path(lockowners._ledger_dir(db.db_path)) / f"{os.getpid()}.json").read_text(encoding="utf-8"))
    assert rec["state"] == "released" and "commit_s" in rec, rec
    assert len(lockowners.ledger_history(db.db_path, 0, rec["released_at"] + 1)) == 1
