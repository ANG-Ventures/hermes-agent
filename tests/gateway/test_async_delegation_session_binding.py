"""Gateway-side session binding for async delegations (#57498, #55578).

Three invariants on the messaging-gateway surface, mirroring the TUI rules:

1. Completions are pinned to the spawning session (contributor commit).
2. A dead/ended spawning session is never resurrected: the injection is
   dropped, fail-closed (never rerouted to the peer's current session).
3. /new interrupts the old conversation's in-flight async delegations.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import agent.subagents.background as ad
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_messages, seed_session
from persistence_assembly import store_location


def _record(row):
    """A session row as the storage interface's record: the fields the resolver reads, as attributes."""
    if row is None:
        return None
    return SimpleNamespace(**{"ended_at": None, "end_reason": None, "source": None, "created_source": None, "model_config": {}, **row})


@pytest.fixture(autouse=True)
def _reset_async_delegation():
    ad._reset_for_tests()
    yield
    ad._reset_for_tests()


def _seed_record(delegation_id, session_key="", parent_session_id="", status="running"):
    fn = MagicMock()
    with ad._records_lock:
        ad._records[delegation_id] = {
            "delegation_id": delegation_id,
            "status": status,
            "session_key": session_key,
            "parent_session_id": parent_session_id,
            "interrupt_fn": fn,
        }
    return fn


class TestInterruptForSessionByParentId:
    def test_parent_session_id_selector(self):
        mine = _seed_record("d1", session_key="agent:main:telegram:dm:1", parent_session_id="sess_old")
        other = _seed_record("d2", session_key="agent:main:telegram:dm:2", parent_session_id="sess_other")
        n = ad.interrupt_for_session(parent_session_id="sess_old")
        assert n == 1
        mine.assert_called_once()
        other.assert_not_called()


class TestGatewayPinningFailsClosed:
    """The gateway must follow only verified compression continuations."""

    def _make_runner(self, rows):
        from gateway.run import GatewayRunner
        from gateway.session import AsyncSessionStore

        runner = object.__new__(GatewayRunner)
        handle = MagicMock()
        handle.aio.sessions.get = AsyncMock(side_effect=lambda session_id: _record(rows.get(session_id)))
        runner.session_store = MagicMock()
        runner.session_store.persistence = handle
        runner.session_store.switch_session = MagicMock()
        runner.session_store.advance_compression_session = MagicMock()
        runner._async_session_store = AsyncSessionStore(runner.session_store)
        return runner

    @staticmethod
    def _assert_no_route_change(runner):
        runner.session_store.switch_session.assert_not_called()
        runner.session_store.advance_compression_session.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ownership", [{"_chat_adopted": True}, {"_reset_from": "sess_prev"}])
    async def test_chat_owned_subagent_continuation_still_delivers(self, ownership):
        runner = self._make_runner(
            {"sess_cont": {"id": "sess_cont", "source": "telegram", "created_source": "subagent",
                           "model_config": ownership}}
        )
        verdict, owner, _row = await runner._lookup_completion_owner("sess_cont", "", "")
        assert (verdict, owner) == ("deliver", "sess_cont")
        self._assert_no_route_change(runner)


@pytest.mark.asyncio
async def test_process_child_pin_cannot_take_over_human_route(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.base import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    from gateway.turn_lease import SessionTurnLeaseRegistry
    from hermes_state import SessionDB, AsyncSessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = GatewayRunner(GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm")
    entry = runner.session_store.get_or_create_session(source)
    db = SessionDB(db_path=tmp_path / "fixture.db")
    db.create_session(entry.session_id, source="telegram")
    db.create_session("child", source="telegram", parent_session_id=entry.session_id,
                      model_config={"_delegate_from": entry.session_id})
    runner._session_db = AsyncSessionDB(db)
    runner._cache_session_source = lambda *a: None
    runner._recover_telegram_topic_thread_id = lambda s: None
    leases = SessionTurnLeaseRegistry()
    held = await leases.acquire("child", owner_key="child", generation=1)
    seen = []

    async def receive(event):
        resolved = await runner._hmwa_resolve_session(event, event.source)
        if resolved is not None:
            sid = resolved[1].session_id
            token = await leases.acquire(sid, owner_key="human", generation=1, timeout=0.1)
            seen.append(sid)
            leases.release(token)
        event._gateway_accepted = True

    adapter = SimpleNamespace(handle_message=receive)
    runner.adapters[Platform.TELEGRAM] = adapter
    event = {"type": "completion", "session_id": "proc_child", "session_key": entry.session_key,
             "parent_session_id": "child", "platform": "telegram", "chat_id": "123"}
    try:
        await runner._inject_watch_notification("child finished", event)
        print("ROUTE", runner.session_store.lookup_by_session_key(entry.session_key).session_id, "seen", seen)
        assert runner.session_store.lookup_by_session_key(entry.session_key).session_id == entry.session_id
        await asyncio.wait_for(receive(MessageEvent(text="follow up", source=source)), 2)
        assert seen == [entry.session_id] * 2  # the child's result, then the follow-up: both on the human's session
        # A child's pin is delivered to the human session that owns it (operator ruling, parity slice 2).
        assert await runner._classify_completion_owner("child") == ("deliver", entry.session_id, entry.session_id)
        assert await runner._classify_completion_target(entry.session_id) == "deliver"
        assert await runner._classify_completion_target("missing") == "terminal"
    finally:
        leases.release(held)
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["none", "revoke", "replace"])
async def test_pending_pin_respects_concurrent_boundary(tmp_path, boundary, monkeypatch):
    """A non-compression re-pin that resolved its row across an await must not move the route
    after the run was invalidated (/stop) or the route was replaced (/new, /resume) meanwhile;
    an undisturbed pin still lands. Real store + real resolver; the DB lookup is event-gated.
    Scenario by the #113690 reporter."""
    import asyncio

    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import AsyncSessionStore, SessionSource, SessionStore

    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="test-chat", chat_type="dm", user_id="test-user")
    entry = store.get_or_create_session(source)
    runner = object.__new__(GatewayRunner)
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    generation = runner._begin_session_run_generation(entry.session_key)
    entered, release = asyncio.Event(), asyncio.Event()

    async def get_session(session_id):
        entered.set()
        await release.wait()
        return _record({"session_id": session_id, "ended_at": None})

    handle = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=AsyncMock(side_effect=get_session))))
    monkeypatch.setattr(GatewayRunner, "persistence", handle)
    task = asyncio.create_task(runner._resolve_async_delegation_session(entry, "test-pinned"))
    await asyncio.wait_for(entered.wait(), 3)
    expected = "test-pinned"
    if boundary != "none":
        runner._invalidate_session_run_generation(entry.session_key, reason="test boundary")
        assert not runner._is_session_run_current(entry.session_key, generation)
        expected = entry.session_id
    if boundary == "replace":
        store.switch_session(entry.session_key, "test-replacement")
        expected = "test-replacement"
    release.set()
    result = await asyncio.wait_for(task, 3)

    assert store.lookup_by_session_key(entry.session_key).session_id == expected
    if boundary == "none":
        assert result is not None and result.session_id == expected
    else:
        assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["new_session", "user_exit", "session_switch"])
async def test_user_closed_delegated_completion_is_terminal(tmp_path, monkeypatch, reason):
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from hermes_state import SessionDB, AsyncSessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = GatewayRunner(GatewayConfig())
    db = SessionDB(db_path=tmp_path / "fixture.db")
    db.create_session("child", source="tool", model_config={"_delegate_from": "parent"})
    db.end_session("child", reason)
    runner._session_db = AsyncSessionDB(db)
    try:
        claim = await runner._preflight_completion_delivery(
            {"type": "completion", "session_id": "proc_closed", "parent_session_id": "child"})
        assert not claim.proceed
        assert claim.early_result is not False, "terminal must stop the watcher, not ask it to retry"
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [True, False])
@pytest.mark.parametrize("source", ["tool", "telegram"])
async def test_delegated_origin_watcher_stops_once(
    tmp_path, monkeypatch, caplog, ended, source,
):
    """The real process watcher must dispose a child-origin completion, not re-poll forever."""
    import asyncio
    import logging
    import time
    from types import SimpleNamespace

    import gateway.run_notifications as notifications
    import terminal_backends.process_registry as processes
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    from hermes_state import AsyncSessionDB, SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = GatewayRunner(GatewayConfig())
    route = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm")
    entry = runner.session_store.get_or_create_session(route)
    db = SessionDB(db_path=tmp_path / "fixture.db")
    db.create_session("child", source=source, model_config={"_delegate_from": "nonhuman-parent"})
    if ended:
        db.end_session("child", "completed")
    runner._session_db = AsyncSessionDB(db)
    # Advance only notification time: no wall-clock wait and no changes to DB timestamps.
    now = [db.get_session("child")["started_at"]]
    monkeypatch.setattr(notifications, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic))
    process = SimpleNamespace(
        exited=True, output_buffer="done\n", exit_code=0, command="echo done",
        started_at=now[0], parent_session_id="child",
    )
    registry = SimpleNamespace(get=MagicMock(return_value=process), is_completion_consumed=lambda sid: False)
    monkeypatch.setattr(processes, "process_registry", registry)
    runner._load_background_notifications_mode = lambda: "off"
    runner._launching_turn_active = AsyncMock(return_value=False)
    runner._inject_watch_notification = AsyncMock(return_value=True)
    # Bypass only the coalescing delay; retain real watcher -> delivery -> preflight.
    runner._enqueue_process_completion_notification = runner._deliver_completion_notification
    polls = 0

    async def tick(_interval):
        nonlocal polls
        polls += 1
        assert polls <= 7, "a completion with no human owner was retried"
        now[0] += 60

    monkeypatch.setattr(asyncio, "sleep", tick)
    watcher = {"session_id": "proc_child", "check_interval": 60, "notify_on_complete": True,
               "parent_session_id": "child", "agent_notify_mode": "all",
               "session_key": entry.session_key, "platform": "telegram", "chat_id": "123", "chat_type": "dm"}
    try:
        with caplog.at_level(logging.WARNING, logger="gateway.run"):
            await runner._run_process_watcher(watcher)
        assert polls == 1  # no human session owns this chain: an immediate terminal verdict, no hold
        warnings = [r for r in caplog.records if r.name == "gateway.run" and r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        assert "dropping notification" in warnings[0].getMessage()
        runner._inject_watch_notification.assert_not_awaited()
        assert runner.session_store.lookup_by_session_key(entry.session_key).session_id == entry.session_id
    finally:
        db.close()


def _delegated_route_fixture(tmp_path, monkeypatch):
    """t_b9d81184: a live chat route whose CURRENT session carries an inherited ``_delegate_from``
    (prod: discord thread route 20261108_212456_25ca27, created_source=gateway_recovery off a
    subagent-created ancestor). Real runner, real SessionStore, real SessionDB."""
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    from hermes_state import AsyncSessionDB, SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = GatewayRunner(GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm")
    entry = runner.session_store.get_or_create_session(source)
    db = SessionDB(db_path=tmp_path / "fixture.db")
    db.create_session(entry.session_id, source="telegram", session_key=entry.session_key,
                      model_config={"_delegate_from": "old-subagent-ancestor"})
    runner._session_db = AsyncSessionDB(db)
    runner._cache_session_source = lambda *a: None
    runner._recover_telegram_topic_thread_id = lambda s: None
    return runner, source, entry, db


def _kanban_wake(source, entry, pinned):
    from gateway.platforms.base import MessageEvent

    return MessageEvent(text="[boomerang-wake] child surfaced t_x", source=source, internal=True,
                        metadata={"kanban_owner_wake": True, "card_id": "t_x",
                                  "gateway_session_key": entry.session_key,
                                  "gateway_session_id": pinned})


@pytest.mark.asyncio
async def test_kanban_wake_pinned_to_route_own_session_starts_turn(tmp_path, monkeypatch):
    """The drop point: an owner/boomerang wake pins gateway_session_id to the route's own live
    session; the #140 child-takeover refusal dropped it after admission (no turn, no page)."""
    from gateway import turn_error_pager

    pages = []
    monkeypatch.setattr(turn_error_pager, "page_dropped_wake", lambda *a, **k: pages.append(a) or True,
                        raising=False)
    runner, source, entry, db = _delegated_route_fixture(tmp_path, monkeypatch)
    try:
        resolved = await runner._hmwa_resolve_session(_kanban_wake(source, entry, entry.session_id), source)
        assert resolved is not None, "wake to the route's own session was dropped"
        assert resolved[1].session_id == entry.session_id
        assert pages == []
        assert runner.session_store.lookup_by_session_key(entry.session_key).session_id == entry.session_id
        # Same class, async-completion pre-flight: the route's own session is a human owner.
        assert await runner._classify_completion_target(entry.session_id) == "deliver"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_kanban_wake_pinned_to_a_child_reaches_its_human_owner(tmp_path, monkeypatch):
    """A wake pinned to a DIFFERENT delegated session runs on the human session that owns that child
    (operator ruling, parity slice 2; it used to be dropped with a page). The child never takes the route."""
    from gateway import turn_error_pager

    pages = []
    monkeypatch.setattr(turn_error_pager, "page_dropped_wake", lambda *a, **k: pages.append(a) or True,
                        raising=False)
    runner, source, entry, db = _delegated_route_fixture(tmp_path, monkeypatch)
    db.create_session("child", source="telegram", model_config={"_delegate_from": entry.session_id})
    try:
        resolved = await runner._hmwa_resolve_session(_kanban_wake(source, entry, "child"), source)
        assert resolved is not None and resolved[1].session_id == entry.session_id
        assert runner.session_store.lookup_by_session_key(entry.session_key).session_id == entry.session_id
        assert pages == []
        assert await runner._classify_completion_owner("child") == ("deliver", entry.session_id, entry.session_id)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_page_dropped_wake_once_per_room_episode(monkeypatch):
    from types import SimpleNamespace

    from gateway import turn_error_pager

    sent = []
    monkeypatch.setattr(turn_error_pager, "_dispatch", lambda args, key: sent.append(args))
    monkeypatch.setattr(turn_error_pager, "_open_episodes", {})
    event = SimpleNamespace(source=SimpleNamespace(platform="discord", chat_id="155"),
                            metadata={"card_id": "t_x"})
    assert turn_error_pager.page_dropped_wake(event, "refused pin", "k") is True
    assert turn_error_pager.page_dropped_wake(event, "refused pin", "k") is False
    assert len(sent) == 1
    assert sent[0][:5] == ["page", "--producer", turn_error_pager.WAKE_DROP_PRODUCER, "--key", "discord:155"]
    assert "t_x" in sent[0][6] and "refused pin" in sent[0][6]
    for handle in turn_error_pager._open_episodes.values():
        handle.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["readiness", "claimed"])
@pytest.mark.parametrize("fault", [
    "parent_tip_error", "parent_tip_none", "parent_tip_self", "tip_row_error",
    "tip_row_missing", "tip_row_ended", "route_row_error", "route_row_missing",
    "route_tip_error", "route_tip_none",
])
async def test_compression_uncertainty_keeps_durable_completion_retryable(
    tmp_path, monkeypatch, phase, fault, request, private_db_probe_cleanup,
):
    """Uncertain lineage never consumes the result or mutates its route; replay recovers."""
    import dataclasses
    from typing import Any, cast

    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.session import SessionSource

    with _profile_runtime_scope(tmp_path):
        runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
        store = runner.session_store
        request.addfinalizer(runner.close_all_session_db_handles)
        request.addfinalizer(store.close_all_db_handles)
        entry = store.get_or_create_session(SessionSource(
            platform=Platform.TELEGRAM, chat_id="compression-owner", chat_type="dm",
        ))
        db = store.persistence
        parent = entry.session_id
        db.sessions.end(parent, "compression")
        seed_session(db, "middle", "telegram", parent_session_id=parent)
        entry = store.switch_session(entry.session_key, "middle")
        assert entry is not None
        db.sessions.end("middle", "compression")
        seed_session(db, "tip", "telegram", parent_session_id="middle")
        before = {sid: session_row(db, sid) for sid in (parent, "middle", "tip")}
        handle = runner.persistence
        get_session = handle.sessions.get
        get_tip = handle.lineage.tip
        parent_reads = 0
        enabled = True
        resolver_probe = True

        def failing():
            return enabled and (resolver_probe or phase == "readiness" or parent_reads >= 2)

        def lookup_session(sid):
            nonlocal parent_reads
            if sid == parent:
                parent_reads += 1
            if failing() and sid == {"tip_row_error": "tip", "tip_row_missing": "tip",
                                    "tip_row_ended": "tip", "route_row_error": "middle",
                                    "route_row_missing": "middle"}.get(fault):
                if fault.endswith("error"):
                    raise RuntimeError("temporary session lookup failure")
                if fault.endswith("missing"):
                    return None
                row = get_session(sid)
                return dataclasses.replace(row, ended_at=1, end_reason="compression")
            return get_session(sid)

        def lookup_tip(sid):
            if failing() and ((sid == parent and fault.startswith("parent_tip"))
                              or (sid == "middle" and fault.startswith("route_tip"))):
                if fault.endswith("error"):
                    raise RuntimeError("temporary compression lookup failure")
                return sid if fault.endswith("self") else None
            return get_tip(sid)

        monkeypatch.setattr(handle.sessions, "get", lookup_session)
        monkeypatch.setattr(handle.lineage, "tip", lookup_tip)
        assert await runner._resolve_async_delegation_session(entry, parent) is None
        current = store.lookup_by_session_key(entry.session_key)
        assert current is not None and current.session_id == "middle"
        for sid, row in before.items():
            assert get_session(sid).as_session_row() == row
        resolver_probe = False
        parent_reads = 0
        resolved = []

        async def accept(event):
            current = store.lookup_by_session_key(entry.session_key)
            assert current is not None
            result = await runner._resolve_async_delegation_session(current, event.metadata["gateway_session_id"])
            assert result is not None
            resolved.append(result.session_id)
            event._gateway_accepted = True

        runner.adapters[Platform.TELEGRAM] = cast(BasePlatformAdapter, SimpleNamespace(handle_message=accept))
        event: dict[str, Any] = {"type": "async_delegation", "delegation_id": "uncertain-compression",
                                "session_key": entry.session_key, "parent_session_id": parent,
                                "dispatched_at": 1.0, "summary": "completed result", "status": "completed"}
        ad._persist_dispatch(event)
        ad._persist_completion(event, {"status": "completed", "summary": event["summary"]})
        assert await runner._deliver_completion_notification("completed result", event) is False
        row = ad.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)
        import sqlite3
        with sqlite3.connect(store_location(ad._scope())) as conn:
            assert conn.execute("SELECT delivery_claim FROM async_delegations WHERE delegation_id=?",
                                (event["delegation_id"],)).fetchone() == (None,)
        assert not resolved
        current = store.lookup_by_session_key(entry.session_key)
        assert current is not None and current.session_id == "middle"
        for sid, original in before.items():
            assert get_session(sid).as_session_row() == original
        enabled = False
        assert await runner._deliver_completion_notification("completed result", event) is True
        assert resolved == ["tip"]
        current = store.lookup_by_session_key(entry.session_key)
        assert current is not None and current.session_id == "tip"
        row = ad.get_durable_delegation(event["delegation_id"])
        assert row is not None and row["delivery_state"] == "delivered"
        assert await runner._deliver_completion_notification("completed result", event) is None
        assert resolved == ["tip"]


def _build_delegate_chain(db, parent, case):
    """Delegate children of ``parent`` recorded the way delegate_tool records them, plus the case's corruption."""
    import json
    import sqlite3

    from persistence_assembly import store_location

    previous = parent
    children = []
    for index in range({"nested": 2, "intermediate_boundary": 2, "limit": 16, "over_limit": 17}.get(case, 1)):
        child = f"worker-{index}"
        seed_session(db, child, "telegram" if case == "relabeled" else "subagent",
                     parent_session_id=previous, model_config={"_delegate_from": previous})
        children.append(child)
        previous = child
    pinned = children[-1]
    configs = {
        "missing": {"_delegate_from": "missing-parent"}, "cycle": {"_delegate_from": pinned},
        "malformed": "{broken", "nonobject": [], "invalid_marker": {"_delegate_from": 7},
        "empty_marker": {"_delegate_from": ""}, "null_marker": {"_delegate_from": None},
        "markerless": {}, "null_config": "null", "absent_config": None,
        "generic_parent": {}, "current_malformed": "{broken",
    }
    if case in configs:
        config = configs[case]
        raw = config if config is None or isinstance(config, str) else json.dumps(config)
        with sqlite3.connect(store_location(db.scope)) as conn:
            conn.execute("UPDATE sessions SET model_config=? WHERE id=?", (raw, pinned))
    if case == "generic_parent":
        with sqlite3.connect(store_location(db.scope)) as conn:
            conn.execute("UPDATE sessions SET source='telegram' WHERE id=?", (pinned,))
    return children, pinned


def _apply_route_case(store, db, source, entry, parent, pinned, children, case):
    """Move the route or end sessions as the case describes; ``children`` collects every session created."""
    if case == "foreground":
        pinned = parent
    if case in {"current", "current_malformed", "current_boundary", "child_to_current"}:
        entry = store.switch_session(entry.session_key, pinned)
        assert entry is not None
        if case == "child_to_current":
            seed_session(db, "grandchild", "subagent", model_config={"_delegate_from": pinned})
            children.append("grandchild")
            pinned = "grandchild"
    if case == "current_boundary":
        db.sessions.end(pinned, "session_reset")
    if case == "parent_boundary":
        db.sessions.end(parent, "session_reset")
    if case == "child_ended":
        db.sessions.end(pinned, "agent_close")
    if case == "child_boundary":
        db.sessions.end(pinned, "session_reset")
    if case == "intermediate_boundary":
        db.sessions.end(children[0], "session_reset")
    if case in {"child_boundary", "intermediate_boundary"}:
        # The live ancestor must not override a newer user-selected route.
        entry = store.get_or_create_session(source, force_new=True)
        children.append(entry.session_id)
    if case == "idle":
        db.sessions.end(parent, "idle")
    if case in {"compression", "compression_foreign"}:
        seed_session(db, "continuation", "telegram", parent_session_id=parent)
        db.sessions.end(parent, "compression")
        children.append("continuation")
        if case == "compression_foreign":
            entry = store.get_or_create_session(source, force_new=True)
            children.append(entry.session_id)
    return entry, pinned


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["single", "group"])
@pytest.mark.parametrize("case", [
    "single", "nested", "relabeled", "limit", "over_limit", "missing", "cycle",
    "malformed", "nonobject", "invalid_marker", "empty_marker", "null_marker",
    "markerless", "null_config", "absent_config", "generic_parent", "foreground",
    "current", "current_malformed", "child_to_current", "current_boundary",
    "parent_boundary", "child_ended", "child_boundary", "intermediate_boundary",
    "compression", "compression_foreign", "idle",
])
async def test_delegate_completion_preserves_real_route_ownership(
    tmp_path, case, delivery, request, private_db_probe_cleanup,
):
    """Real durable admission and route resolution agree before any destructive switch."""
    from types import SimpleNamespace
    from typing import Any, cast

    from gateway.platforms.base import BasePlatformAdapter
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.session import SessionSource
    from agent.subagents import background as ad

    with _profile_runtime_scope(tmp_path):
        runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
        store = runner.session_store
        request.addfinalizer(runner.close_all_session_db_handles)
        request.addfinalizer(store.close_all_db_handles)
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="owner-chat", chat_type="dm")
        entry = store.get_or_create_session(source)
        db = store.persistence
        parent = entry.session_id
        children, pinned = _build_delegate_chain(db, parent, case)
        entry, pinned = _apply_route_case(store, db, source, entry, parent, pinned, children, case)
        before = {sid: session_row(db, sid) for sid in [parent, *children]}
        current = store.lookup_by_session_key(entry.session_key)
        assert current is not None
        route_before = current.session_id
        rejected = case in {
            "over_limit", "missing", "cycle", "malformed", "nonobject", "invalid_marker",
            "empty_marker", "null_marker", "markerless", "null_config", "absent_config", "generic_parent",
            "current_boundary", "parent_boundary", "child_boundary", "intermediate_boundary", "compression_foreign",
        }
        resolved = []

        async def accept(event):
            current = store.lookup_by_session_key(event.metadata["gateway_session_key"])
            assert current is not None
            result = await runner._resolve_async_delegation_session(current, event.metadata["gateway_session_id"])
            resolved.append(result.session_id if result else None)
            event._gateway_accepted = True

        runner.adapters[Platform.TELEGRAM] = cast(
            BasePlatformAdapter, SimpleNamespace(handle_message=accept),
        )
        events = []
        for index in range(2 if delivery == "group" else 1):
            event: dict[str, Any] = {"type": "async_delegation", "delegation_id": f"deleg-{index}",
                     "session_key": entry.session_key, "parent_session_id": pinned,
                     "dispatched_at": 1.0, "summary": "completed result", "status": "completed"}
            ad._persist_dispatch(event)
            ad._persist_completion(event, {"status": "completed", "summary": event["summary"]})
            events.append(event)
        if delivery == "group":
            await runner._deliver_async_delegation_group(events)
        else:
            await runner._deliver_completion_notification("completed result", events[0])
        # This detects the deterministic false ack: live child accepted, resolver
        # rejects its provenance, yet the durable row previously became delivered.
        for event in events:
            row = ad.get_durable_delegation(event["delegation_id"])
            assert row is not None
            assert row["delivery_state"] == ("dropped" if rejected else "delivered")
        expected = "continuation" if case == "compression" else route_before
        assert resolved == ([] if rejected else [expected])
        current = store.lookup_by_session_key(entry.session_key)
        assert current is not None
        result = await runner._resolve_async_delegation_session(current, pinned)
        assert (result.session_id if result else None) == (None if rejected else expected)
        current = store.lookup_by_session_key(entry.session_key)
        assert current is not None
        assert current.session_id == (route_before if rejected else expected)
        if case != "compression":
            for sid, row in before.items():
                after = session_row(db, sid)
                for field in ("ended_at", "end_reason", "source", "session_key", "model_config"):
                    assert after[field] == row[field], (case, sid, field)


@pytest.mark.asyncio
@pytest.mark.parametrize("config, delivered_to", [
    ({}, None), ({"_delegate_from": ""}, None), ({"_delegate_from": "gone-parent"}, None),
    ({"_chat_adopted": True}, "worker"), ("marked", "parent"), ("over_hop_limit", None), ("taken_over", "parent"),
    ("taken_over_newer_chat", None), ("taken_over_other_key", None), ("taken_over_keyless_worker", "parent"),
    ("taken_over_adopted_owner", "parent"), ("compressed_tip", None), ("compressed_tip_marked_worker", "parent"),
    ("compressed_tip_marked_worker_taken_over", None), ("taken_over_suspended", None),
    ("resumed_worker_owner", "parent"), ("resumed_worker_owner_newer_chat", None),
    ("resumed_worker_owner_suspended", None),
], ids=["markerless", "blank_marker", "missing_parent", "adopted", "marked", "over_hop_limit", "taken_over",
        "taken_over_newer_chat", "taken_over_other_key", "taken_over_keyless_worker", "taken_over_adopted_owner",
        "compressed_tip", "compressed_tip_marked_worker", "compressed_tip_marked_worker_taken_over",
        "taken_over_suspended", "resumed_worker_owner", "resumed_worker_owner_newer_chat",
        "resumed_worker_owner_suspended"])
async def test_a_completion_pinned_to_the_worker_a_stale_route_names(
    tmp_path, request, private_db_probe_cleanup, config, delivered_to,
):
    """A capture left the route naming a relabelled worker row (#141940) and a completion pinned to that worker
    arrives before the next message heals the route. Preflight and the turn, which heals the route first, agree:
    a completion the turn drops is recorded as dropped, never acked as delivered."""
    from dataclasses import replace
    from typing import Any, cast

    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.session import SessionSource

    with _profile_runtime_scope(tmp_path):
        runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
        store = runner.session_store
        request.addfinalizer(runner.close_all_session_db_handles)
        request.addfinalizer(store.close_all_db_handles)
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="owner-chat", chat_type="dm")
        entry = store.get_or_create_session(source)
        db = store.persistence
        parent = entry.session_id
        seed_messages(db, parent, {"role": "user", "content": "host apps on the cluster"})
        taken_over = isinstance(config, str) and "taken_over" in config
        compressed = isinstance(config, str) and config.startswith("compressed_tip")
        resumed = isinstance(config, str) and config.startswith("resumed_worker_owner")
        marked = config == "marked" or taken_over or resumed
        model_config = {"_delegate_from": parent} if marked else config
        if compressed:  # the tip carries no marker; only the _marked_worker legs mark the worker itself
            model_config = {"_delegate_from": parent} if "marked_worker" in config else {}
        if config == "over_hop_limit":  # worker -> link-1 .. link-16 -> parent: one climb past the walk's budget
            from gateway.run_notifications_ownership import _MAX_DELEGATE_PROVENANCE_HOPS as limit
            links = [f"link-{i}" for i in range(1, limit + 1)]
            for link, up in reversed(list(zip(links, links[1:] + [parent]))):
                seed_session(db, link, "subagent", parent_session_id=up, model_config={"_delegate_from": up})
            model_config = {"_delegate_from": links[0]}
        seed_session(db, "worker", "subagent", parent_session_id=parent, model_config=model_config)
        db.routing.record_session_peer("worker", source="telegram", session_key=entry.session_key,
                                       chat_id="owner-chat", chat_type="dm")
        if taken_over:  # a pre-#136225 completion re-pin: the chat's row ended session_switch
            assert store.switch_session(entry.session_key, "worker") is not None
            raw_holder(db)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET model_config = json_remove(model_config, '$._chat_adopted') WHERE id = 'worker'"))
        if config in ("taken_over_newer_chat", "resumed_worker_owner_newer_chat"):  # the owner proof fails
            seed_session(db, "newer-chat", "telegram", session_key=entry.session_key, chat_id="owner-chat")
        if config == "taken_over_keyless_worker":  # the proof runs on the route's key, not the worker row's
            raw_holder(db)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET session_key = NULL WHERE id = 'worker'"))
        if resumed:  # the chat is a worker the user resumed; /resume closed the older chat
            seed_session(db, "older", "telegram", session_key=entry.session_key)
            parent_row = session_row(db, parent)
            assert parent_row is not None
            started = parent_row["started_at"]
            raw_holder(db)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET started_at = ?, ended_at = ?, end_reason = 'session_switch' WHERE id = 'older'",
                (started - 60, started)))
            raw_holder(db)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET model_config = ? WHERE id = ?",
                ('{"_delegate_from": "older", "_chat_adopted": true}', parent)))
        if config == "taken_over_adopted_owner":  # the proven owner keeps a marker to an older, closed row
            seed_session(db, "older", "telegram", end_reason="new_session")
            raw_holder(db)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET model_config = ? WHERE id = ?",
                ('{"_delegate_from": "older", "_chat_adopted": true}', parent)))
        route_id = "worker"
        if compressed:  # the route already names the worker's compression tip, which carries no marker
            assert db.coordination.try_acquire_compression_lock(session_id="worker", holder="h", ttl_seconds=60)
            route_id = "worker-c1"
            db.lineage.publish_compression_child(
                "worker", CompressionChild(session_id=route_id, source="subagent", system_prompt="p", model_config={}),
                [NewMessage.from_live({"role": "user", "content": "summary"})], compression_lock_holder="h")
        if config == "taken_over_other_key":  # the chat row belongs to another route key
            raw_holder(db)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET session_key = 'agent:main:telegram:dm:elsewhere' WHERE id = ?", (parent,)))
        suspended = isinstance(config, str) and config.endswith("_suspended")
        with store._lock:  # the capture: the route names the worker, written without switch_session
            # A suspended route: the turn resets it to a fresh session instead of handing it back.
            store._entries[entry.session_key] = replace(entry, session_id=route_id, suspended=suspended)
            store._save()
        resolved, admitted = [], []

        async def accept(event):  # the turn path: get_or_create_session heals the route, then resolution
            admitted.append(event.metadata["gateway_session_id"])
            current = await runner.async_session_store.get_or_create_session(source)
            result = await runner._resolve_async_delegation_session(current, event.metadata["gateway_session_id"])
            resolved.append(result.session_id if result else None)
            event._gateway_accepted = True

        runner.adapters[Platform.TELEGRAM] = cast(BasePlatformAdapter, SimpleNamespace(handle_message=accept))
        event: dict[str, Any] = {"type": "async_delegation", "delegation_id": "deleg-0",
                                 "session_key": entry.session_key, "parent_session_id": "worker",
                                 "dispatched_at": 1.0, "summary": "done", "status": "completed"}
        ad._persist_dispatch(event)
        ad._persist_completion(event, {"status": "completed", "summary": "done"})
        await runner._deliver_completion_notification("done", event)

        row = ad.get_durable_delegation("deleg-0")
        assert row is not None
        target = {"worker": "worker", "parent": parent}.get(delivered_to)
        assert (row["delivery_state"], resolved) == (("delivered", [target]) if target else ("dropped", []))
        # Admission checks the route as saved, before the turn heals it: a deliverable completion names that row.
        assert admitted == (["worker"] if target else [])
