"""A changed member count is noted at intake without the event loop waiting for state.db's write lock: an automatic VACUUM
or a large delete in another process holds that for seconds to minutes, and every chat of the gateway would wait."""

import asyncio
import dataclasses
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from gateway.config import GatewayConfig
from gateway.inbound_record import keep_last_count
from gateway.platforms.base import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionStore
from tests.gateway.test_member_count_order import THREE, _counted

HELD_S = 3.0
MAX_FROZEN_S = 0.1
ATTEMPTS = 3   # a busy machine may stall one of them; a loop that waits for the lock stalls every one


@pytest.fixture
def runner(tmp_path):
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    yield runner
    runner.session_store.close_all_db_handles()


def _hold(tmp_path):
    """Hold the write lock of every state.db for HELD_S, as another process does: ``(thread, released)``."""
    paths = {p.resolve() for home in (Path(os.environ["HERMES_HOME"]), tmp_path) for p in home.rglob("state.db")}
    ready, released, never = threading.Event(), threading.Event(), threading.Event()

    def hold():
        holders = [sqlite3.connect(path, isolation_level=None) for path in paths]
        for conn in holders:
            conn.execute("BEGIN IMMEDIATE")
        ready.set()
        never.wait(HELD_S)
        released.set()
        for conn in holders:
            conn.execute("ROLLBACK")
            conn.close()
    assert paths
    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(10)
    return thread, released


async def _frozen(work):
    """The longest time the event loop stood still while *work* ran."""
    gaps, done = [], False

    async def beat():
        last = time.monotonic()
        while not done:
            await asyncio.sleep(0.005)  # health: allow HX013 -- the ticker's period is the event-loop stall measurement
            now = time.monotonic()
            gaps.append(now - last)
            last = now
    ticker = asyncio.create_task(beat())
    await asyncio.sleep(0)
    await work
    done = True
    await ticker
    return max(gaps)


def _stored(tmp_path, source):
    """What a gateway that starts now reads."""
    store = SessionStore(tmp_path / "sessions", GatewayConfig(sessions_dir=tmp_path / "sessions"))
    try:
        return store.lookup_by_session_key(store._generate_session_key(source)).origin.shared_session
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("a_turn_follows", [True, False])   # a steer opens none
async def test_a_changed_count_does_not_stop_the_loop_while_the_store_is_locked(runner, tmp_path, a_turn_follows):
    runner.session_store.get_or_create_session(_counted(2, 1.0))
    frozen, members = [], 2
    for at in range(2, 2 + ATTEMPTS):
        members = 5 - members
        source = _counted(members, float(at))
        thread, released = _hold(tmp_path)

        async def message():
            await runner._hm_admit_event(MessageEvent(text="hi", source=source, message_id=source.message_id))
            entry = runner.session_store.lookup_by_session_key(runner.session_store._generate_session_key(source))
            assert entry.origin.shared_session is (members > 2)
            if a_turn_follows:
                await runner.async_session_store.get_or_create_session(source)
            await asyncio.to_thread(thread.join)
        frozen.append(await _frozen(message()))
        assert released.is_set()
        if frozen[-1] < MAX_FROZEN_S:
            break
    assert min(frozen) < MAX_FROZEN_S
    deadline = time.monotonic() + 20
    while _stored(tmp_path, source) is not (members > 2):
        assert time.monotonic() < deadline, "the count was never saved"
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("counted", [True, False])
async def test_an_index_that_owes_the_store_a_write_is_not_written_on_the_loop(runner, monkeypatch, counted):
    """``_ensure_loaded`` retries a failed save of the index: a message must not do that on the event loop either."""
    store = runner.session_store
    store.get_or_create_session(_counted(3, 1.0))
    threads, retry = [], store._retry_routing_db_sync_unlocked
    monkeypatch.setattr(store, "_retry_routing_db_sync_unlocked", lambda: (threads.append(threading.get_ident()), retry()))
    store._state.routing_db_sync_pending, store._state.routing_db_retry_at = True, 0.0
    source = _counted(2, 2.0) if counted else dataclasses.replace(THREE, message_id="$u", shared_unproven=True)
    await keep_last_count(runner, source)
    assert threads and threading.get_ident() not in threads
    entry = store.lookup_by_session_key(store._generate_session_key(source))
    assert (entry.origin.shared_session, source.shared_session, source.shared_unproven) == (
        (False, False, False) if counted else (True, True, False))
