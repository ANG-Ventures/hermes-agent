"""t_bd57a584 (operator cut of #1083): a hold past 5 s names itself with a stack sample, and a kanban
worker's transcript patience ends before the dispatcher's reaper kills it.

- The sample reads code objects and line numbers only: no linecache, no loader ``get_source``.
- The sample reaches the ledger only in the "released" record, written once the transaction is closed;
  a "holding" record published while the write is open carries no stack.
- Worker patience is below TERMINAL_WORKER_REAP_GRACE_SECONDS, read from the dispatcher, so the test
  fails if either side changes alone.
"""

import importlib.abc
import importlib.util
import json
import linecache
import os
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_db_dispatch
from persistence.sqlite import _holder as holder_mod
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import lockowners


class _RecordingLoader(importlib.abc.SourceLoader):
    """A module whose source is only reachable through its loader; records every source lookup."""

    SOURCE = "def holder_waits_here(started, release):\n    started.set()\n    release.wait(30)\n"

    def __init__(self):
        self.calls = []

    def get_filename(self, fullname):
        return f"/nonexistent/tbd5/{fullname}.py"

    def get_data(self, path):
        self.calls.append(("get_data", path))
        return self.SOURCE.encode()

    def get_source(self, fullname):
        self.calls.append(("get_source", fullname))
        return self.SOURCE


def _load_holder_module():
    loader = _RecordingLoader()
    spec = importlib.util.spec_from_loader("tbd5_holder_mod", loader, origin=loader.get_filename("tbd5_holder_mod"))
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    loader.calls.clear()  # loading compiled it; only lookups after this point count
    return module, loader


@pytest.fixture
def db(tmp_path):
    d = StoreHolder(tmp_path / "state.db")
    yield d
    d.close()


def test_a_hold_over_5s_gets_a_stack_with_no_source_read_and_publishes_it_only_on_release(db, monkeypatch):
    monkeypatch.setattr(lockowners, "_watchdog_running", True)  # we play the watchdog by hand
    monkeypatch.setattr(lockowners, "_watchdog_pid", os.getpid())
    module, loader = _load_holder_module()
    source_reads = []
    for name in ("getline", "getlines", "updatecache", "checkcache", "lazycache"):
        real = getattr(linecache, name)
        monkeypatch.setattr(linecache, name,
                            lambda *a, _n=name, _r=real, **k: (source_reads.append(_n), _r(*a, **k))[1])

    started, release, token = threading.Event(), threading.Event(), []

    def _holder():
        token.append(lockowners.hold_started(db.db_path, "slow_op"))
        module.holder_waits_here(started, release)

    holder = threading.Thread(target=_holder, daemon=True)
    holder.start()
    assert started.wait(10)
    try:
        with lockowners._holds_lock:
            hold = lockowners._active_holds[token[0]]
            hold["t0"] -= 6.0  # open for 6 s: past both the record and the sample thresholds
        due = lockowners._select_due_holds()
        assert [h["op"] for h in due] == ["slow_op"]
        stack = hold["stack"]
        # innermost frame last: the Event.wait the holder blocks in, called from line 3 of the module
        assert stack[-1].endswith(" wait") and "threading.py:" in stack[-1], stack
        assert "tbd5/tbd5_holder_mod.py:3 holder_waits_here" in stack, stack
        assert hold["stack_at_s"] >= 5.0
        assert loader.calls == [] and source_reads == [], (loader.calls, source_reads)

        lockowners._publish_holding(hold)  # the write is still open: no stack in the ledger yet
        per_pid = Path(lockowners._ledger_dir(db.db_path)) / f"{os.getpid()}.json"
        rec = json.loads(per_pid.read_text(encoding="utf-8"))
        assert rec["state"] == "holding" and "stack" not in rec, rec

        assert lockowners._select_due_holds() == []  # sampled once per hold
        assert hold["stack"] is stack
    finally:
        release.set()
        holder.join(10)
    lockowners.hold_ended(token[0])  # after commit/rollback: the released record carries the sample
    rec = json.loads(per_pid.read_text(encoding="utf-8"))
    assert rec["state"] == "released" and rec["stack"] == stack and rec["stack_at_s"] >= 5.0, rec
    history = Path(lockowners._ledger_dir(db.db_path)) / lockowners._HISTORY_NAME
    last = json.loads(history.read_text(encoding="utf-8").splitlines()[-1])
    assert last["stack"] == stack, last


def test_a_hold_under_5s_is_not_sampled(db, monkeypatch):
    monkeypatch.setattr(lockowners, "_watchdog_running", True)
    monkeypatch.setattr(lockowners, "_watchdog_pid", os.getpid())
    token = lockowners.hold_started(db.db_path, "short_op")
    with lockowners._holds_lock:
        hold = lockowners._active_holds[token]
        hold["t0"] -= 3.0
    lockowners._select_due_holds()
    assert "stack" not in hold
    lockowners.hold_ended(token)
    rec = json.loads((Path(lockowners._ledger_dir(db.db_path)) / f"{os.getpid()}.json").read_text(encoding="utf-8"))
    assert rec["state"] == "released" and "stack" not in rec, rec


def test_a_kanban_worker_gives_up_its_transcript_write_before_the_reaper_kills_it(tmp_path, monkeypatch):
    grace = kanban_db_dispatch.TERMINAL_WORKER_REAP_GRACE_SECONDS
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    plain = StoreHolder(tmp_path / "plain.db")
    try:
        assert plain._TRANSCRIPT_WRITE_PATIENCE_S == StoreHolder._TRANSCRIPT_WRITE_PATIENCE_S
    finally:
        plain.close()

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test")
    worker = StoreHolder(tmp_path / "worker.db")
    try:
        assert 0 < worker._TRANSCRIPT_WRITE_PATIENCE_S < grace, (worker._TRANSCRIPT_WRITE_PATIENCE_S, grace)
    finally:
        worker.close()

    # The grace is read from the dispatcher, not copied: move it and the worker's patience follows.
    monkeypatch.setattr(kanban_db_dispatch, "TERMINAL_WORKER_REAP_GRACE_SECONDS", 40)
    assert 0 < holder_mod._transcript_write_patience_s(StoreHolder._TRANSCRIPT_WRITE_PATIENCE_S) < 40
    monkeypatch.setattr(kanban_db_dispatch, "TERMINAL_WORKER_REAP_GRACE_SECONDS", 10_000)
    assert holder_mod._transcript_write_patience_s(StoreHolder._TRANSCRIPT_WRITE_PATIENCE_S) == \
        StoreHolder._TRANSCRIPT_WRITE_PATIENCE_S  # never longer than the normal budget
