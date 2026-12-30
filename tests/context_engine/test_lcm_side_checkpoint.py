"""``lcm.side_checkpoint``: lcm.db's WAL checkpoints run on state.db's side checkpointer, not inside a turn's commit
(t_adaefd15). The tell for "the checkpoint ran inside the commit" is the main file: a checkpoint copies the WAL into it."""

import os
import sqlite3
import threading
from contextlib import closing

import pytest

import sqlite_support
from plugins.context_engine.lcm import config as lcm_config
from plugins.context_engine.lcm.assertion_store import AssertionStore
from plugins.context_engine.lcm.dag import SummaryDAG
from plugins.context_engine.lcm.lifecycle_state import LifecycleStateStore
from plugins.context_engine.lcm.store import MessageStore
from tests.waiting import wait_until

_BIG = [{"role": "user", "content": f"message {n} " + "some words " * 400} for n in range(1000)]
_BIG_BYTES = 8 * 1024 * 1024  # what those rows take at least: 2,000 pages, four times LCM's automatic checkpoint mark


@pytest.fixture
def switch(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    def set_switch(on):
        (home / "config.yaml").write_text("" if on is None else f"lcm:\n  side_checkpoint: {str(on).lower()}\n")
        lcm_config._reset_config_yaml_cache()

    yield set_switch
    lcm_config._reset_config_yaml_cache()


@pytest.fixture
def wal_reset_fixed(monkeypatch):
    """The switch also asks for a SQLite without the WAL-reset bug; the interpreter running the tests may have it."""
    if sqlite_support.is_sqlite_wal_reset_vulnerable():
        pytest.skip("this SQLite has the WAL-reset bug")


def _mark(store) -> int:
    return store._conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]


def _save(store, times: int) -> None:
    for n in range(times):
        store.append("s", {"role": "user", "content": f"small {n}"})


@pytest.mark.usefixtures("wal_reset_fixed")
def test_a_big_commit_leaves_the_checkpoint_to_the_side_thread(tmp_path, switch):
    """Red on base: the append copied its pages into the main file before it returned."""
    switch(True)
    store = MessageStore(tmp_path / "lcm.db")
    try:
        before = os.path.getsize(store.db_path)
        store.append_batch("s", _BIG)
        assert os.path.getsize(store.db_path) - before < _BIG_BYTES // 4, "the commit checkpointed"
        _save(store, 50)
        wait_until(lambda: os.path.getsize(store.db_path) - before >= _BIG_BYTES // 2, timeout=10)
    finally:
        store.close()


@pytest.mark.usefixtures("wal_reset_fixed")
def test_saves_and_close_do_not_wait_for_a_running_checkpoint(tmp_path, switch, monkeypatch):
    from persistence.sqlite import _side_checkpoint

    entered, finish, real, ran = threading.Event(), threading.Event(), _side_checkpoint.passive_checkpoint, []

    def slow(conn, path):
        ran.append(conn)
        entered.set()
        assert finish.wait(30)
        real(conn, path)

    monkeypatch.setattr(_side_checkpoint, "passive_checkpoint", slow)
    switch(True)
    store, dag = MessageStore(tmp_path / "lcm.db"), SummaryDAG(tmp_path / "lcm.db")
    side = store._conn._side
    assert side is dag._conn._side, "one checkpointer per file"
    try:
        _save(store, 50)
        assert entered.wait(10)
        _save(store, 120)  # returns while the checkpoint is held; the one it asks for is void once the stores close
        store.close()
        dag.close()
        assert len(ran) == 1
        assert side._conn is not None
    finally:
        finish.set()
    wait_until(lambda: side._conn is None, timeout=10)  # the checkpoint closes its connection once nobody uses the file
    assert not _side_checkpoint._shared


@pytest.fixture
def side(tmp_path):
    """The checkpointer of a small database, held once."""
    from persistence.sqlite import _side_checkpoint

    path = tmp_path / "plain.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (x)")
    checkpointer = _side_checkpoint.SideCheckpointer(path)
    checkpointer._holders = 1
    yield checkpointer
    checkpointer._holders = 0
    checkpointer._close_if_unused()


def _commit(side, times: int) -> None:
    for _ in range(times):
        side.wrote()


def test_the_side_connection_syncs_what_it_copies_on_every_platform(side, monkeypatch):
    """Red on base: only the macOS helper set it, so a SQLite built with synchronous=OFF for WAL copied unsynced."""
    from persistence.sqlite import _side_checkpoint

    connect = _side_checkpoint._connect_tracked_db

    def built_with_off(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute("PRAGMA synchronous=OFF")
        return conn

    monkeypatch.setattr(_side_checkpoint, "_connect_tracked_db", built_with_off)
    monkeypatch.setattr(_side_checkpoint, "_enforce_macos_synchronous_full", lambda conn: None)
    _commit(side, 50)
    wait_until(lambda: side._conn is not None and not side._running, timeout=10)
    assert side._conn.execute("PRAGMA synchronous").fetchone()[0] == 2


def test_an_interval_that_ends_during_a_checkpoint_gets_one_more(side, monkeypatch):
    """Red on base: it was dropped, and its pages stayed in the WAL until the next interval."""
    from persistence.sqlite import _side_checkpoint

    entered, finish, ran = threading.Event(), threading.Event(), []

    def held(conn, path):
        ran.append(path)
        entered.set()
        assert finish.wait(30)

    monkeypatch.setattr(_side_checkpoint, "passive_checkpoint", held)
    _commit(side, 50)
    assert entered.wait(10)
    _commit(side, 100)  # two intervals: one checkpoint covers both
    finish.set()
    assert wait_until(lambda: not side._running, timeout=10)
    assert len(ran) == 2


def test_a_queued_worker_has_nothing_to_do_once_the_last_holder_left(side, monkeypatch):
    from persistence.sqlite import _side_checkpoint

    ran = []
    monkeypatch.setattr(_side_checkpoint, "passive_checkpoint", lambda *_: ran.append(1))
    side._holders, side._running = 0, True
    side._checkpoint()
    assert ran == [] and side._conn is None and not side._running


def test_a_queued_worker_does_not_recreate_a_deleted_database(side, monkeypatch, tmp_path):
    """Red on base: the worker opened the path after a reset had deleted the file, and left an empty database."""
    from persistence.sqlite import _side_checkpoint

    queued = []

    class Queued:
        def __init__(self, target, **_kwargs):
            queued.append(target)

        def start(self):
            pass

    monkeypatch.setattr(_side_checkpoint.threading, "Thread", Queued)
    _commit(side, 50)
    for holders in (0, 1):  # released; and still held, or acquired again, when the file goes
        side._holders, side._running = holders, True
        side._db_path.unlink(missing_ok=True)
        queued[0]()
        assert not list(tmp_path.glob("plain.db*"))
        assert side._conn is None and not side._running


@pytest.mark.usefixtures("wal_reset_fixed")
@pytest.mark.parametrize("on,mark", [(True, 0), (False, 500), (None, 500)])
def test_every_store_follows_the_switch_and_it_is_off_by_default(tmp_path, switch, on, mark):
    switch(on)
    stores = [cls(tmp_path / "lcm.db") for cls in (MessageStore, SummaryDAG, LifecycleStateStore, AssertionStore)]
    try:
        assert [_mark(store) for store in stores] == [mark] * 4
        assert [store._conn._side is None for store in stores] == [not on] * 4
    finally:
        for store in stores:
            store.close()


def test_switched_off_a_commit_checkpoints_as_before(tmp_path, switch):
    switch(None)
    store = MessageStore(tmp_path / "lcm.db")
    try:
        before = os.path.getsize(store.db_path)
        store.append_batch("s", _BIG)
        assert os.path.getsize(store.db_path) - before >= _BIG_BYTES // 2
    finally:
        store.close()


def test_a_sqlite_with_the_wal_reset_bug_keeps_its_own_checkpoints(tmp_path, switch, monkeypatch):
    from persistence.sqlite import _side_checkpoint

    monkeypatch.setattr(_side_checkpoint, "is_sqlite_wal_reset_vulnerable", lambda: True)
    switch(True)
    store = MessageStore(tmp_path / "lcm.db")
    try:
        assert _mark(store) == 500
    finally:
        store.close()
