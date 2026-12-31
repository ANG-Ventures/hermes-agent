"""A changed member count is noted at intake without the event loop waiting for state.db's write lock: an automatic VACUUM
or a large delete in another process holds that for seconds to minutes, and every chat of the gateway would wait."""

import asyncio
import dataclasses
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import kanban_wake_defer
from gateway.config import GatewayConfig, Platform
from gateway.inbound_record import client_source, keep_last_count, recounted
from gateway.kanban_watchers_notifier import _KanbanNotification
from gateway.platforms.base import MessageEvent
from gateway.run import GatewayRunner
from gateway.run_profile_home import completion_event_scope_or_refuse
from gateway.session import SessionStore
from gateway.session_contract import SessionRef
from gateway.session_ingress import execute_admission
from tests.gateway.test_automation_notification_category import _native_owner
from tests.gateway.test_captured_turn_of_a_restart_or_client import SLACK_GROUP_DM, SUB, _viewer_writes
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


# ---- the turns the gateway opens in a stored DM, while the index owes the store a write another process holds up

async def _control_wake(runner):
    params = {**{k: v for k, v in SUB.items() if isinstance(v, str)}, "text": "done"}
    assert (await runner._deliver_control_wake(params))["delivered"]


async def _deferred_wake(runner):
    rows = {"k": {"task_id": "t_1", "platform": "slack", "chat_id": SUB["chat_id"], "sub": SUB, "kinds": ["completed"]}}
    runner._kanban_pending_wakes = SimpleNamespace(
        rows=rows, window=[], unread="", unsaved=False, unlisted=(), ready=lambda _on, _known: list(rows.items()),
        write=lambda: None)
    assert await kanban_wake_defer.tick(runner, downgrade=lambda row: None) == 1


async def _notifier_wake(runner):
    unit = _KanbanNotification.__new__(_KanbanNotification)
    vars(unit).update(runner=runner, sub=SUB, plat=Platform.SLACK, platform_str="slack", sub_profile=None, synth="done",
                      adapter=runner.adapters[Platform.SLACK], is_push_adapter=True, session_key="k",
                      wake_diagnostic=False, wake_kinds=["completed"], task_id="t_1")
    await unit.wake()


async def _completion(runner):
    scope = await completion_event_scope_or_refuse(runner, {"session_key": "", **SUB}, "completion")
    async with scope:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("opens", [_control_wake, _deferred_wake, _notifier_wake, _completion])
async def test_a_turn_the_gateway_opens_does_not_stop_the_loop_while_the_store_is_locked(
        runner, tmp_path, monkeypatch, opens):
    store, woken = runner.session_store, []
    store.get_or_create_session(SLACK_GROUP_DM)

    async def wake(_adapter, *, source, **_kw):
        woken.append(source)

    async def evaluated(_state, _key, row, _on):
        return False, None, row
    monkeypatch.setattr("gateway.wake.deliver_wake", wake)
    monkeypatch.setattr("gateway.kanban_watchers._wake_downgrade_reason", lambda *a: None)
    monkeypatch.setattr(kanban_wake_defer, "prepare", lambda _runner: None)
    monkeypatch.setattr(kanban_wake_defer, "_evaluate_row", evaluated)
    runner.adapters = {Platform.SLACK: type("Adapter", (), {})()}
    monkeypatch.setattr(runner, "_kanban_route_adapter", lambda *a: runner.adapters[Platform.SLACK])
    monkeypatch.setattr("gateway.kanban_watchers_notifier._adapter_for_subscription",
                        lambda *a: runner.adapters[Platform.SLACK])
    await _never_frozen(store, tmp_path, lambda: opens(runner))
    assert all(source.shared_session for source in woken) and bool(woken) is (opens is not _completion)


@pytest.mark.asyncio
async def test_a_clients_text_does_not_stop_the_loop_while_the_store_is_locked(tmp_path, monkeypatch):
    dm = dict(chat_id="7", chat_type="dm", user_id="42", user_name="Dana Example")
    runner, authority, _adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1", dm)
    store = runner.session_store
    try:
        ref = SessionRef("default", authority.logical_owner(metadata["gateway_session_id"]))
        store.get_or_create_session(dataclasses.replace(source, shared_session=True))
        live, frozen = authority.sessions[ref.session_id], []
        assert not live.source.shared_session

        async def turn(authority, ref, row):
            frozen.append(await _frozen_while_locked(store, tmp_path, lambda: execute_admission(authority, ref, row)))
            authority.persistence.admissions.settle(epoch=authority.epoch, admission_id=row["admission_id"],
                                                    generation=row["generation"], outcome="completed")
        monkeypatch.setattr("gateway.session_ingress.execute_admission", turn)
        for n in range(ATTEMPTS):
            live.source = dataclasses.replace(live.source, shared_session=False)
            event = await _viewer_writes(authority, monkeypatch, ref, request_id=f"v{n}")
            assert event.source.shared_session
            if frozen[-1] < MAX_FROZEN_S:
                break
        assert min(frozen) < MAX_FROZEN_S, frozen
    finally:
        store.close_all_db_handles()


async def _never_frozen(store, tmp_path, work):
    frozen = []
    for _ in range(ATTEMPTS):
        frozen.append(await _frozen_while_locked(store, tmp_path, work))
        if frozen[-1] < MAX_FROZEN_S:
            break
    assert min(frozen) < MAX_FROZEN_S, frozen


async def _frozen_while_locked(store, tmp_path, work):
    store._state.routing_db_sync_pending, store._state.routing_db_retry_at = True, 0.0
    thread, released = _hold(tmp_path)

    async def ends():
        await work()
        await asyncio.to_thread(thread.join)
    frozen = await _frozen(ends())
    assert released.is_set() and not store._state.db_retry_due()   # the write it owed was tried
    return frozen


@pytest.mark.asyncio
async def test_a_count_that_arrives_during_a_clients_look_up_is_the_one_its_turn_goes_by(runner, monkeypatch):
    store, loop = runner.session_store, asyncio.get_running_loop()
    store.get_or_create_session(_counted(2, 1.0))
    live = SimpleNamespace(source=_counted(2, 1.0))
    asked = []

    def retry():   # in the look-up's thread: a third member's message is counted meanwhile
        asked.append(threading.get_ident())
        done = threading.Event()
        loop.call_soon_threadsafe(lambda: (recounted(live, _counted(3, 2.0)), done.set()))
        assert done.wait(10)
        store._state.routing_db_sync_pending = False
    monkeypatch.setattr(store, "_retry_routing_db_sync_unlocked", retry)
    store._state.routing_db_sync_pending, store._state.routing_db_retry_at = True, 0.0
    source = await client_source(runner, live)
    assert asked and threading.get_ident() not in asked
    assert source is live.source and (source.shared_session, source.members_counted_at) == (True, 2.0)
