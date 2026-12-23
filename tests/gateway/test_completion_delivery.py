"""Lifecycle-scoped gateway delivery regressions for terminal completions.

The gateway contract here is deliberately narrower than exactly-once: one live
GatewayRunner suppresses concurrent/replayed copies after successful adapter
injection, failed injection remains retryable, and durable async-delegation
state is acknowledged in the producer's JSON outbox and legacy SQLite ledger. A push-adapter wake
is only queued at acceptance, so its JSON outbox reads ``admitted`` (not ``delivered``) until the
consumption sweep finds it in the transcript (t_97a879af); ``admitted`` is never replayed at boot.
"""

import asyncio
import json
import queue
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway import run_notifications
from gateway.config import Platform
from gateway.run import GatewayRunner
from tests.module_clock import install_module_clock
from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from tests._delegation_ledger import ledger_transaction


class AdmittingHandler(AsyncMock):
    """Fake transport whose successful insertion issues the production receipt."""

    async def _execute_mock_call(self, event, *args, **kwargs):
        result = await super()._execute_mock_call(event, *args, **kwargs)
        event._gateway_accepted = True
        return result


@pytest.fixture(autouse=True)
def _agent_notify_on(monkeypatch):
    """These tests pin the completion-injection mechanics, which only run when
    display.background_process_agent_notify is on (default off since t_ec17f15f)."""
    from gateway.run import GatewayRunner as _GR
    monkeypatch.setattr(_GR, "_load_background_agent_notify_mode", staticmethod(lambda: "on"))


@pytest.fixture(autouse=True)
def isolated_registry(tmp_path, monkeypatch):
    """Any current/future durable compatibility path must stay in tmp state."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import terminal_backends.process_registry as pr_module

    monkeypatch.setattr(pr_module, "CHECKPOINT_PATH", tmp_path / "processes.json")
    registry = pr_module.ProcessRegistry()
    monkeypatch.setattr(pr_module, "process_registry", registry)
    return registry


class _LendingStore(SimpleNamespace):
    """Upstream #98573: the runner BORROWS ``session_store._db``; lend the active scope's registry handle."""

    @property
    def _db(self):
        from hermes_state_registry import acquire
        return acquire()


class _ScopedStore(_LendingStore):
    @property
    def persistence(self):
        """The active profile's storage handle, one per home; the test closes ``_opened``."""
        from persistence_assembly import open_persistence, profile_scope
        scope = profile_scope()
        handles = self._opened
        if scope.profile_dir not in handles:
            handles[scope.profile_dir] = open_persistence(scope, eager=True)
        return handles[scope.profile_dir]


def _owner_lookup(**get):
    """A storage interface whose ``sessions.get`` is an AsyncMock built from *get*."""
    return SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=AsyncMock(**get))))


def _owner_row(**fields):
    return SimpleNamespace(**{"ended_at": None, "end_reason": None, "source": None, "created_source": None,
                              "session_key": None, "model_config": {}, **fields})


def _runner(adapter, *, origins=None):
    runner = object.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = _LendingStore(
        _ensure_loaded=lambda: None,
        _entries=origins or {},
    )
    runner._session_source_cache = {}
    runner._completion_delivery_lock = __import__("threading").Lock()
    runner._completion_deliveries_inflight = set()
    runner._completion_deliveries_delivered = OrderedDict()
    runner._completion_delivery_retention = 2048
    runner._background_tasks = set()
    return runner


def _async_event(delegation_id="deleg_duplicate"):
    return {
        "type": "async_delegation",
        "delegation_id": delegation_id,
        "session_key": "agent:main:telegram:dm:12345:678",
        "goal": "Investigate flaky test",
        "status": "completed",
        "summary": "Found it",
        "api_calls": 1,
        "duration_seconds": 12.0,
        "dispatched_at": 1000.0,
        "completed_at": 1012.0,
        # PR #62479 stamps these on gateway-owned events. They must not
        # change the producer identity used for queue replay.
        "origin_profile": "default",
        "origin_hermes_home": "/tmp/hermes-default",
    }


def _seed_json_outbox(events, home):
    """Seed the real restart outbox, independently of the legacy SQLite ledger."""
    from tools import async_delegation_store as store

    registry = store.empty_registry()
    for event in events:
        event.setdefault("event_id", f"{event['delegation_id']}:terminal:g1")
        event["_registry_profile_home"] = str(home)
        event.setdefault("attempt_generation", 1)
        registry["records"][event["delegation_id"]] = {
            "delegation_id": event["delegation_id"],
            "state": "done",
            "attempt": {"generation": event["attempt_generation"]},
            "outbox": [{
                "event_id": event["event_id"],
                "type": event["type"],
                "state": "pending",
                "queued_boot_id": None,
                "payload": dict(event),
                "delivered_at": None,
                "drop_reason": None,
            }],
        }
    store.write_for_tests(registry, profile_home=home)


def _json_outbox_states(home):
    from tools import async_delegation_store as store

    return [
        event["state"]
        for record in store.read_registry(profile_home=home)["records"].values()
        for event in record["outbox"]
    ]


@pytest.mark.parametrize("event_type", ["async_delegation", "async_delegation_restarted"])
def test_json_outbox_delivery_is_not_replayed_after_restart(
    event_type, tmp_path, isolated_registry,
):
    from agent.subagents import background as ad

    event = dict(_async_event(), type=event_type)
    _seed_json_outbox([event], tmp_path)
    assert ad.get_durable_delegation(event["delegation_id"]) is None
    assert ad.enqueue_pending_outbox(current_boot_id="boot-one", profile_home=tmp_path) == 1
    queued = isolated_registry.completion_queue.get_nowait()
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    assert asyncio.run(runner._deliver_completion_notification("finished", queued)) is True
    adapter.handle_message.assert_awaited_once()
    assert _json_outbox_states(tmp_path) == ["admitted"]
    assert ad.enqueue_pending_outbox(current_boot_id="boot-two", profile_home=tmp_path) == 0
    assert isolated_registry.completion_queue.empty()


def test_coalesced_json_outbox_siblings_are_all_acknowledged(tmp_path, isolated_registry):
    from agent.subagents import background as ad

    events = [_async_event("deleg_primary"), _async_event("deleg_sibling")]
    _seed_json_outbox(events, tmp_path)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    assert asyncio.run(_runner(adapter)._deliver_async_delegation_group(events)) is True
    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.call_args.args[0].text
    assert "deleg_primary" in delivered and "deleg_sibling" in delivered
    assert _json_outbox_states(tmp_path) == ["admitted", "admitted"]
    assert ad.enqueue_pending_outbox(current_boot_id="next-boot", profile_home=tmp_path) == 0


def test_json_outbox_temporary_failure_remains_retryable(tmp_path):
    event = _async_event()
    _seed_json_outbox([event], tmp_path)
    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=[RuntimeError("offline"), None]))
    runner = _runner(adapter)
    assert asyncio.run(runner._deliver_completion_notification("finished", event)) is False
    assert _json_outbox_states(tmp_path) == ["pending"]
    assert asyncio.run(runner._deliver_completion_notification("finished", event)) is True
    assert adapter.handle_message.await_count == 2
    assert _json_outbox_states(tmp_path) == ["admitted"]


@pytest.mark.parametrize("event_type", ["async_delegation", "async_delegation_restarted"])
@pytest.mark.parametrize("gone_parent", [False, True])
def test_json_outbox_drop_requires_proven_terminal_target(tmp_path, monkeypatch, gone_parent, event_type):
    from agent.subagents import background as ad

    event = dict(_async_event(), type=event_type)
    if gone_parent:
        event["parent_session_id"] = "closed-parent"
    else:
        event["session_key"] = ""
    _seed_json_outbox([event], tmp_path)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    monkeypatch.setattr(runner, "_classify_completion_owner", AsyncMock(return_value=("terminal", "", "")))
    # Merged vocabulary: a proven-terminal target is None (dropped with a durable receipt); a
    # consumer with no route for the event is False (retryable, outbox stays pending).
    assert asyncio.run(runner._deliver_completion_notification("finished", event)) is (None if gone_parent else False)
    adapter.handle_message.assert_not_awaited()
    assert _json_outbox_states(tmp_path) == ["dropped" if gone_parent else "pending"]
    # This consumer lacking a route is not proof no future consumer can deliver.
    assert ad.enqueue_pending_outbox(
        current_boot_id="next-boot", profile_home=tmp_path,
    ) == (0 if gone_parent else 1)


def test_json_outbox_transient_pinned_lookup_failure_retries(tmp_path, monkeypatch):
    event = dict(_async_event(), parent_session_id="parent")
    _seed_json_outbox([event], tmp_path)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    live = _owner_row()
    runner.session_store.persistence = _owner_lookup(side_effect=[live, RuntimeError("db unavailable"), live, live])
    monkeypatch.setattr(runner, "_async_session_store", SimpleNamespace(
        get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_id="other")),
    ), raising=False)
    assert asyncio.run(runner._deliver_completion_notification("done", event)) is False
    adapter.handle_message.assert_not_awaited()
    assert _json_outbox_states(tmp_path) == ["pending"]
    assert asyncio.run(runner._deliver_completion_notification("done", event)) is True
    adapter.handle_message.assert_awaited_once()
    assert _json_outbox_states(tmp_path) == ["admitted"]


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("event_type", ["async_delegation", "async_delegation_restarted"])
def test_accepted_completion_retries_receipt_without_reinjection(tmp_path, monkeypatch, caplog, persistent, event_type):
    from agent.subagents import background as ad

    event = dict(_async_event(), type=event_type)
    _seed_json_outbox([event], tmp_path)
    original = ad.acknowledge_outbox_event
    attempts = []

    def receipt(*args, **kwargs):
        attempts.append(args)
        if persistent or len(attempts) == 1:
            raise OSError("receipt unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(ad, "acknowledge_outbox_event", receipt)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    assert asyncio.run(runner._deliver_completion_notification("done", event)) is True
    assert asyncio.run(runner._deliver_completion_notification("done", event)) is None
    adapter.handle_message.assert_awaited_once()
    assert len(attempts) == (3 if persistent else 2)
    assert _json_outbox_states(tmp_path) == ["pending" if persistent else "admitted"]
    assert ad.enqueue_pending_outbox(current_boot_id="next-boot", profile_home=tmp_path) == int(persistent)
    assert "receipt" in caplog.text.lower()


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("injection_fails", [False, True, "raise"])
def test_completion_lifecycle_uses_producer_profile(tmp_path, monkeypatch, batched, injection_fails):
    import hermes_state
    from gateway import run as gateway_run
    from hermes_constants import get_hermes_home
    from agent.subagents import background as ad

    root = tmp_path / "root"
    secondary = tmp_path / "secondary"
    root.mkdir()
    secondary.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    for home in (root, secondary):
        with gateway_run._profile_runtime_scope(home):
            db = hermes_state.SessionDB()
            if home == secondary:
                db.create_session("secondary-only", source="telegram")
            assert (db.get_session("secondary-only") is not None) == (home == secondary)
            db.close()
    events = [dict(_async_event(f"scope-{i}"), parent_session_id="secondary-only") for i in range(2 if batched else 1)]
    _seed_json_outbox(events, secondary)
    with gateway_run._profile_runtime_scope(secondary):
        for event in events:
            _persist_pending_completion(event)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    runner.session_store = _ScopedStore(_ensure_loaded=lambda: None, _entries={}, _opened={})
    injected_homes = []

    async def inject(*args, **kwargs):
        injected_homes.append(get_hermes_home())
        if injection_fails == "raise":
            raise RuntimeError("injection failed")
        return False if injection_fails else True

    monkeypatch.setattr(runner, "_inject_watch_notification", inject)
    try:
        operation = runner._deliver_async_delegation_group(events) if batched else runner._deliver_completion_notification("done", events[0])
        if injection_fails == "raise":
            with pytest.raises(RuntimeError, match="injection failed"):
                asyncio.run(operation)
        else:
            assert asyncio.run(operation) == (False if injection_fails else True)
        assert injected_homes == [secondary]
        assert get_hermes_home() == root
        assert _json_outbox_states(secondary) == ["pending" if injection_fails else "delivered"] * len(events)
        with gateway_run._profile_runtime_scope(secondary):
            for event in events:
                assert ad.get_durable_delegation(event["delegation_id"])["delivery_state"] == ("pending" if injection_fails else "delivered")
                if injection_fails:
                    assert ad.claim_event_delivery(event, "retry") is not None
        assert get_hermes_home() == root
    finally:
        for handle in runner.session_store._opened.values():
            handle.close()


def test_async_completion_batch_key_separates_producer_profiles():
    first = dict(_async_event(), _registry_profile_home="/root")
    second = dict(first, _registry_profile_home="/secondary")
    assert GatewayRunner._async_delegation_group_key(first) != GatewayRunner._async_delegation_group_key(second)


def test_completion_dedup_keeps_profiles_and_generations_distinct(tmp_path):
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    for name, generation in [("root", 1), ("secondary", 1), ("secondary", 2)]:
        home = tmp_path / name
        event = dict(_async_event(), event_id=f"deleg_duplicate:terminal:g{generation}", attempt_generation=generation)
        _seed_json_outbox([event], home)
        assert asyncio.run(runner._deliver_completion_notification("done", event)) is True
        assert _json_outbox_states(home) == ["admitted"]
    assert adapter.handle_message.await_count == 3


@pytest.mark.parametrize("consumer", ["gateway", "cli-tui"])
@pytest.mark.parametrize("generation", [0, 1])
@pytest.mark.parametrize("state", ["held", "delivered", "dropped", "parked", "other-generation", "missing-generation", "other-event"])
def test_false_claim_reconciles_only_matching_terminal_receipt(tmp_path, state, consumer, generation):
    from agent.subagents import background as ad

    event = dict(_async_event(), attempt_generation=generation,
                 event_id=f"deleg_duplicate:terminal:g{generation}")
    _seed_json_outbox([event], tmp_path)
    persisted = dict(event)
    if state == "other-generation":
        persisted["attempt_generation"] = 1 - generation
    if state == "missing-generation":
        persisted.pop("attempt_generation")
    if state == "other-event":
        persisted["event_id"] = "another-event"
    _persist_pending_completion(persisted)
    claim = ad.claim_event_delivery(persisted, "first-holder")
    if state in {"delivered", "other-generation", "missing-generation", "other-event"}:
        assert ad.complete_completion_delivery(event["delegation_id"], claim)
    elif state == "dropped":
        assert ad.drop_completion_delivery(event["delegation_id"], claim)
    elif state == "parked":
        with ad._DB_LOCK, ledger_transaction() as conn:
            conn.execute("UPDATE async_delegations SET delivery_state='parked' WHERE delegation_id=?", (event["delegation_id"],))
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    if consumer == "gateway":
        assert asyncio.run(_runner(adapter)._deliver_completion_notification("done", event)) is None
    else:
        assert ad.claim_event_delivery(event, "another-consumer") is None
    adapter.handle_message.assert_not_awaited()
    expected = state if state in {"delivered", "dropped"} else "pending"
    assert _json_outbox_states(tmp_path) == [expected]
    assert ad.enqueue_pending_outbox(current_boot_id="next-boot", profile_home=tmp_path) == int(expected == "pending")


def test_coalesced_receipt_failures_are_independent(tmp_path, monkeypatch, caplog):
    from agent.subagents import background as ad

    events = [_async_event(f"receipt-{i}") for i in range(3)]
    _seed_json_outbox(events, tmp_path)
    original = ad.acknowledge_outbox_event
    attempts = {}

    def receipt(event_id, **kwargs):
        attempts[event_id] = attempts.get(event_id, 0) + 1
        if event_id == events[1]["event_id"] or attempts[event_id] == 1:
            raise OSError("receipt unavailable")
        return original(event_id, **kwargs)

    monkeypatch.setattr(ad, "acknowledge_outbox_event", receipt)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    assert asyncio.run(runner._deliver_async_delegation_group(events)) is True
    assert asyncio.run(runner._deliver_async_delegation_group(events)) is None
    adapter.handle_message.assert_awaited_once()
    assert [attempts[event["event_id"]] for event in events] == [2, 3, 2]
    assert _json_outbox_states(tmp_path) == ["admitted", "pending", "admitted"]
    assert "receipt" in caplog.text.lower()


def test_cancelling_receipt_wait_does_not_undo_accepted_delivery(tmp_path, monkeypatch):
    import threading
    from hermes_constants import get_hermes_home
    from agent.subagents import background as ad

    secondary = tmp_path / "secondary"
    event = _async_event()
    _seed_json_outbox([event], secondary)
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original = ad.acknowledge_outbox_event

    def receipt(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            assert get_hermes_home() == secondary
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(ad, "acknowledge_outbox_event", receipt)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def exercise():
        delivery = asyncio.create_task(runner._deliver_completion_notification("done", event))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            delivery.cancel()
            with pytest.raises(asyncio.CancelledError):
                await delivery
            assert get_hermes_home() == tmp_path
            assert await runner._deliver_completion_notification("done", event) is None
            assert _json_outbox_states(secondary) == ["pending"]
        finally:
            release.set()
            assert await asyncio.to_thread(finished.wait, 5)

    asyncio.run(exercise())
    adapter.handle_message.assert_awaited_once()
    assert _json_outbox_states(secondary) == ["admitted"]
    assert ad.enqueue_pending_outbox(current_boot_id="next-boot", profile_home=secondary) == 0


def test_json_receipt_failure_does_not_skip_legacy_sqlite_ack(tmp_path, monkeypatch):
    from agent.subagents import background as ad

    event = _async_event()
    _seed_json_outbox([event], tmp_path)
    _persist_pending_completion(event)
    claim = ad.claim_event_delivery(event, "test-consumer")

    def unavailable(*args, **kwargs):
        raise OSError("JSON store unavailable")

    monkeypatch.setattr(ad, "acknowledge_outbox_event", unavailable)
    with pytest.raises(OSError, match="JSON store unavailable"):
        ad.complete_event_delivery(event, claim)
    assert ad.get_durable_delegation(event["delegation_id"])["delivery_state"] == "delivered"
    assert _json_outbox_states(tmp_path) == ["pending"]


def test_terminal_receipt_failure_is_retryable_without_losing_sqlite_claim(tmp_path, monkeypatch):
    from agent.subagents import background as ad

    event = dict(_async_event(), parent_session_id="closed-parent")
    _seed_json_outbox([event], tmp_path)
    _persist_pending_completion(event)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    monkeypatch.setattr(runner, "_classify_completion_owner", AsyncMock(return_value=("terminal", "", "")))

    def unavailable(*args, **kwargs):
        raise OSError("JSON store unavailable")

    monkeypatch.setattr(ad, "acknowledge_outbox_event", unavailable)
    assert asyncio.run(runner._deliver_completion_notification("done", event)) is False
    assert _json_outbox_states(tmp_path) == ["pending"]
    assert ad.get_durable_delegation(event["delegation_id"])["delivery_state"] == "pending"
    assert ad.claim_completion_delivery(event["delegation_id"], "next-attempt")


@pytest.mark.parametrize("mode", ["single", "coalesced", "terminal"])
def test_json_receipts_run_off_the_gateway_event_loop(mode, tmp_path, monkeypatch):
    import threading
    from agent.subagents import background as ad

    events = [_async_event("deleg_primary")]
    if mode == "coalesced":
        events.append(_async_event("deleg_sibling"))
    if mode == "terminal":
        events[0]["parent_session_id"] = "closed-parent"
    _seed_json_outbox(events, tmp_path)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    if mode == "terminal":
        monkeypatch.setattr(runner, "_classify_completion_owner", AsyncMock(return_value=("terminal", "", "")))
    original = ad.acknowledge_outbox_event
    receipt_threads = []

    def observe(*args, **kwargs):
        receipt_threads.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(ad, "acknowledge_outbox_event", observe)
    loop_thread = threading.get_ident()
    if mode == "coalesced":
        result = asyncio.run(runner._deliver_async_delegation_group(events))
    else:
        result = asyncio.run(runner._deliver_completion_notification("done", events[0]))
    assert result == (None if mode == "terminal" else True)
    assert len(receipt_threads) == len(events)
    assert all(thread != loop_thread for thread in receipt_threads)


@pytest.mark.parametrize("event_type", ["async_delegation", "async_delegation_restarted"])
def test_shared_delivery_ack_uses_outbox_profile_not_current_home(event_type, tmp_path):
    from agent.subagents import background as ad

    owner_home = tmp_path / "other-profile"
    event = dict(_async_event(), type=event_type)
    _seed_json_outbox([dict(event)], tmp_path)
    _seed_json_outbox([event], owner_home)
    claim = ad.claim_event_delivery(event, "test-consumer")
    assert claim is not None
    ad.complete_event_delivery(event, claim)
    assert _json_outbox_states(owner_home) == ["delivered"]
    assert _json_outbox_states(tmp_path) == ["pending"]


def _completion_event(*, started_at, session_id="proc_reused"):
    return {
        "type": "completion",
        "session_id": session_id,
        "session_key": "agent:main:telegram:dm:123",
        "platform": "telegram",
        "chat_type": "dm",
        "chat_id": "123",
        "started_at": started_at,
        "command": "echo done",
        "exit_code": 0,
        "completion_reason": "exited",
        "output": "done\n",
    }


def _stop_after_sleeps(monkeypatch, runner, count, *, minutes_apart=False):
    """``minutes_apart``: each watcher tick is a minute later, so a refused retry's backoff is due."""
    sleep_calls = 0
    clock = install_module_clock(monkeypatch, run_notifications) if minutes_apart else None

    async def _bounded_sleep(_delay):
        nonlocal sleep_calls
        sleep_calls += 1
        if clock is not None:
            clock.now += 60
        if sleep_calls >= count:
            runner._running = False

    monkeypatch.setattr(asyncio, "sleep", _bounded_sleep)


def test_duplicate_async_queue_replay_injects_once(monkeypatch, isolated_registry):
    """Byte-identical queue replays produce one turn in one gateway lifecycle."""
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(dict(_async_event()))
    isolated.put(dict(_async_event()))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()


def test_unroutable_async_event_remains_retryable(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    event = _async_event("deleg_desktop_or_cli")
    event["session_key"] = "20260711_unparseable_ui_session"
    isolated.put(event)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_not_awaited()
    assert not isolated.empty()


def test_concurrent_claims_share_the_same_narrow_delivery_seam():
    """Concurrent consumers in one runner cannot both enter the adapter."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _blocked_injection(_event):
        entered.set()
        await release.wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_blocked_injection))
    runner = _runner(adapter)
    event = _async_event()
    text = "completion"

    async def _exercise():
        first = asyncio.create_task(runner._deliver_completion_notification(text, dict(event)))
        await entered.wait()
        second = asyncio.create_task(runner._deliver_completion_notification(text, dict(event)))
        await asyncio.sleep(0)
        release.set()
        return await asyncio.gather(first, second)

    # 2026-07-15 parity merge: completion delivery now returns explicit
    # outcome strings; "delivered" is the successful adapter-acceptance state.
    assert sorted(asyncio.run(_exercise()), key=str) == [None, True]
    adapter.handle_message.assert_awaited_once()


def test_failed_async_injection_is_retried_and_only_success_is_acked(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(_async_event())

    adapter = SimpleNamespace(
        handle_message=AdmittingHandler(side_effect=[RuntimeError("temporary"), None])
    )
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=3, minutes_apart=True)

    from agent.subagents import background as async_delegation

    acknowledgements = []
    monkeypatch.setattr(
        async_delegation,
        "complete_completion_delivery",
        lambda delegation_id, _claim_id: acknowledgements.append(delegation_id) or True,
        raising=False,
    )

    asyncio.run(runner._async_delegation_watcher(interval=0))

    assert adapter.handle_message.await_count == 2
    assert acknowledgements == ["deleg_duplicate"]


def test_an_undeliverable_async_completion_is_parked_by_elapsed_time(monkeypatch, isolated_registry, caplog):
    """Parked after about 30 minutes (operator ruling, parity slice 2). The retries back off up to a minute
    apart, so a count (900) would hold it for about 15 hours."""
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(_async_event())
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    offered = []

    async def _refuse(group):
        offered.append(run_notifications.time.monotonic())
        return False

    monkeypatch.setattr(runner, "_deliver_async_delegation_group", _refuse)
    _stop_after_sleeps(monkeypatch, runner, count=45, minutes_apart=True)

    with caplog.at_level("WARNING"):
        asyncio.run(runner._async_delegation_watcher(interval=0))

    assert isolated.empty()
    assert 1800 <= offered[-1] - offered[0] <= 1800 + 180  # one backoff step late at most
    assert "parking until next boot" in caplog.text


def _persist_pending_completion(event):
    from agent.subagents import background as async_delegation

    async_delegation._persist_dispatch({
        "delegation_id": event["delegation_id"],
        "session_key": event["session_key"],
        "origin_ui_session_id": "",
        "parent_session_id": event.get("parent_session_id"),
        "dispatched_at": event["dispatched_at"],
    })
    async_delegation._persist_completion(event, {
        "status": "completed",
        "summary": event["summary"],
    })


@pytest.mark.parametrize("count", [1, 3])
def test_sqlite_acceptance_is_delivered_and_never_restored(monkeypatch, isolated_registry, count):
    """Exercise the SQLite-only rail, without a JSON outbox or mocked receipt."""
    import time
    from agent.subagents import background as ad

    events = [_distinct_async_event(f"deleg_sqlite_{i}") for i in range(count)]
    for event in events:
        event["dispatched_at"] = time.time() - 12
        event["completed_at"] = time.time()
        _persist_pending_completion(event)
    pending = queue.Queue()
    # Prove recovery can see these exact rows before consumption; fresh dates
    # ensure the staleness guard cannot make the post-delivery check vacuous.
    assert ad.restore_undelivered_completions(pending) == count
    monkeypatch.setattr(isolated_registry, "completion_queue", pending)

    async def accept(_event):
        for event in events:
            row = ad.get_durable_delegation(event["delegation_id"])
            assert row is not None
            assert row["delivery_state"] == "pending"

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=accept))
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)
    asyncio.run(runner._async_delegation_watcher(interval=0))
    adapter.handle_message.assert_awaited_once()
    for event in events:
        row = ad.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert row["delivery_state"] == "delivered"
        assert row["delivery_attempts"] == 1
    after_restart = queue.Queue()
    assert ad.restore_undelivered_completions(after_restart) == 0
    assert after_restart.empty()


def test_sqlite_session_switch_is_dropped_not_falsely_acknowledged():
    import time
    from agent.subagents import background as ad

    event = _distinct_async_event("deleg_closed_parent")
    event["dispatched_at"] = time.time() - 12
    event["completed_at"] = time.time()
    event["parent_session_id"] = "closed-parent"
    _persist_pending_completion(event)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    runner.session_store.persistence = _owner_lookup(return_value=_owner_row(
        ended_at=time.time(), end_reason="session_switch"))
    assert asyncio.run(runner._deliver_completion_notification("completion", event)) is None
    adapter.handle_message.assert_not_awaited()
    row = ad.get_durable_delegation(event["delegation_id"])
    assert row is not None
    assert row["delivery_state"] == "dropped"
    assert ad.restore_undelivered_completions(queue.Queue()) == 0


def test_explicit_kill_returns_output_before_consuming_notification(monkeypatch):
    import terminal_backends.process_registry as pr_module

    registry = ProcessRegistry()
    session = ProcessSession(
        id="proc_kill_consumed",
        command="sleep 999",
        task_id="task",
        started_at=1.0,
        output_buffer="important terminal output\n",
        notify_on_complete=True,
    )
    session.process = MagicMock()
    session.process.pid = 4242
    registry._running[session.id] = session
    monkeypatch.setattr(registry, "_terminate_host_pid", lambda *_a, **_kw: None)
    monkeypatch.setattr(registry, "_write_checkpoint", lambda: None)
    monkeypatch.setattr(pr_module, "process_registry", registry)

    result = registry.kill_process(session.id)
    assert result["status"] == "killed"
    assert result["output"] == "important terminal output\n"
    assert registry.is_completion_consumed(session.id)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _instant_sleep(*_a, **_kw):
        pass

    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    asyncio.run(runner._run_process_watcher({
        "session_id": session.id,
        "check_interval": 0,
        "session_key": "agent:main:telegram:dm:123",
        "platform": "telegram",
        "chat_type": "dm",
        "chat_id": "123",
        "notify_on_complete": True,
    }))

    adapter.handle_message.assert_not_awaited()


def test_process_tool_redacts_explicit_kill_output(monkeypatch):
    from tools import process_manage_tool as pr_module

    registry = ProcessRegistry()
    session = ProcessSession(
        id="proc_kill_redacted",
        command="printenv",
        task_id="task",
        started_at=1.0,
        output_buffer="PRIVATE_TOKEN=opaque-value\n",
        exited=True,
        exit_code=0,
    )
    registry._finished[session.id] = session
    monkeypatch.setattr(pr_module, "process_registry", registry)
    monkeypatch.setattr("terminal_backends.process_registry.process_registry", registry)

    def _redact(result):
        assert result["output"] == "PRIVATE_TOKEN=opaque-value\n"
        result["output"] = "PRIVATE_TOKEN=<redacted>\n"
        return result

    monkeypatch.setattr(pr_module, "_redact_process_result", _redact)

    result = json.loads(pr_module._handle_process({
        "action": "kill",
        "session_id": session.id,
    }))
    assert result["output"] == "PRIVATE_TOKEN=<redacted>\n"


def test_autonomous_completion_redacts_real_command_and_output_secrets(monkeypatch):
    import agent.redact as redact_module
    import terminal_backends.process_registry as pr_module

    secret = "abc123randomopaquetokenvalue999"
    registry = ProcessRegistry()
    session = ProcessSession(
        id="proc_autonomous_redaction",
        command=f"printenv MY_SERVICE_TOKEN={secret}",
        task_id="task",
        started_at=1234.5,
        output_buffer=f"MY_SERVICE_TOKEN={secret}\nHOME=/home/user\n",
        exited=True,
        exit_code=0,
        notify_on_complete=True,
    )
    registry._finished[session.id] = session
    monkeypatch.setattr(pr_module, "process_registry", registry)
    monkeypatch.setattr(redact_module, "_REDACT_ENABLED", True)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _instant_sleep(*_a, **_kw):
        pass

    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    asyncio.run(runner._run_process_watcher({
        "session_id": session.id,
        "check_interval": 0,
        "session_key": "agent:main:telegram:dm:123",
        "platform": "telegram",
        "chat_type": "dm",
        "chat_id": "123",
        "notify_on_complete": True,
    }))

    delivered = adapter.handle_message.await_args.args[0]
    assert secret not in delivered.text
    assert "HOME=/home/user" in delivered.text


def test_concurrent_process_watchers_coalesce_one_session_completion_turn(monkeypatch):
    """Concurrent terminal watchers for one session must re-enter the agent once."""
    import terminal_backends.process_registry as pr_module

    registry = ProcessRegistry()
    watchers = []
    for index in range(3):
        session = ProcessSession(
            id=f"proc_batch_{index}",
            command=f"printf batch-{index}",
            task_id=f"task-{index}",
            started_at=1000.0 + index,
            output_buffer=f"batch-{index}\n",
            exited=True,
            exit_code=0,
            notify_on_complete=True,
        )
        registry._finished[session.id] = session
        watchers.append({
            "session_id": session.id,
            "check_interval": 0,
            "session_key": "agent:main:telegram:dm:123",
            "platform": "telegram",
            "chat_type": "dm",
            "chat_id": "123",
            "notify_on_complete": True,
        })
    monkeypatch.setattr(pr_module, "process_registry", registry)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _exercise():
        await asyncio.gather(*(
            runner._run_process_watcher(watcher)
            for watcher in watchers
        ))

    asyncio.run(_exercise())

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "3 background processes completed" in delivered.text
    for index in range(3):
        assert f"proc_batch_{index}" in delivered.text


def test_completion_arriving_during_batch_delivery_schedules_next_flush():
    """A new event cannot be stranded behind an in-flight batch for its route."""
    first_delivery_entered = asyncio.Event()
    release_first_delivery = asyncio.Event()
    delivery_count = 0

    async def _deliver(_event):
        nonlocal delivery_count
        delivery_count += 1
        if delivery_count == 1:
            first_delivery_entered.set()
            await release_first_delivery.wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_deliver))
    runner = _runner(adapter)

    async def _exercise():
        first = asyncio.create_task(runner._enqueue_process_completion_notification(
            "first completion",
            _completion_event(started_at=1.0, session_id="proc_first"),
        ))
        await first_delivery_entered.wait()
        second = asyncio.create_task(runner._enqueue_process_completion_notification(
            "second completion",
            _completion_event(started_at=2.0, session_id="proc_second"),
        ))
        release_first_delivery.set()
        assert await first is True
        assert await asyncio.wait_for(second, timeout=1.0) is True

    asyncio.run(_exercise())

    assert adapter.handle_message.await_count == 2


def test_completion_batches_do_not_cross_conversation_routes():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    first = _completion_event(started_at=1.0, session_id="proc_route_a")
    second = _completion_event(started_at=2.0, session_id="proc_route_b")
    second["session_key"] = "agent:main:telegram:dm:456"
    second["chat_id"] = "456"

    async def _exercise():
        return await asyncio.gather(
            runner._enqueue_process_completion_notification("first", first),
            runner._enqueue_process_completion_notification("second", second),
        )

    assert asyncio.run(_exercise()) == [True, True]
    assert adapter.handle_message.await_count == 2


def test_failed_coalesced_delivery_retries_all_entries():
    attempts = 0

    async def _deliver(_event):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary adapter failure")

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_deliver))
    runner = _runner(adapter)
    events = [
        _completion_event(started_at=float(index), session_id=f"proc_retry_{index}")
        for index in range(2)
    ]

    async def _enqueue_all():
        return await asyncio.gather(*(
            runner._enqueue_process_completion_notification(f"event-{index}", event)
            for index, event in enumerate(events)
        ))

    async def _exercise():
        assert await _enqueue_all() == [False, False]
        assert await _enqueue_all() == [True, True]

    asyncio.run(_exercise())
    assert adapter.handle_message.await_count == 2


def test_coalesced_success_records_every_completion_identity():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    events = [
        _completion_event(started_at=float(index), session_id=f"proc_ledger_{index}")
        for index in range(3)
    ]

    async def _exercise():
        return await asyncio.gather(*(
            runner._enqueue_process_completion_notification(f"event-{index}", event)
            for index, event in enumerate(events)
        ))

    assert asyncio.run(_exercise()) == [True, True, True]
    for event in events:
        identity = runner._completion_delivery_identity(event)
        assert identity in runner._completion_deliveries_delivered


def test_coalesced_format_bounds_details_and_reports_omitted_count():
    async def _format():
        loop = asyncio.get_running_loop()
        entries = [
            (
                f"event-{index}",
                _completion_event(
                    started_at=float(index), session_id=f"proc_bound_{index}"
                ),
                loop.create_future(),
            )
            for index in range(12)
        ]
        return GatewayRunner._format_coalesced_process_completions(entries)

    text = asyncio.run(_format())

    for index in range(10):
        assert f"proc_bound_{index}" in text
    assert "proc_bound_10" not in text
    assert "proc_bound_11" not in text
    assert "and 2 more completion(s)" in text


def test_coalesced_format_force_redacts_output_when_redaction_disabled(monkeypatch):
    """A user setting cannot disable the gateway's outbound secret floor."""
    import agent.redact as redact_module

    secret = "abc123randomopaquetokenvalue999"
    monkeypatch.setattr(redact_module, "_REDACT_ENABLED", False)

    async def _format():
        loop = asyncio.get_running_loop()
        first = _completion_event(started_at=1.0, session_id="proc_secret")
        first["output"] = (
            f"MY_SERVICE_TOKEN={secret}\n"
            "HOME=/home/user\n"
        )
        second = _completion_event(started_at=2.0, session_id="proc_control")
        return GatewayRunner._format_coalesced_process_completions([
            ("first", first, loop.create_future()),
            ("second", second, loop.create_future()),
        ])

    text = asyncio.run(_format())

    assert secret not in text
    assert "HOME=/home/user" in text


def test_coalesced_format_redacts_before_truncating_output(monkeypatch):
    """Truncation cannot remove the prefix needed to recognize a secret."""
    import agent.redact as redact_module

    marker = "SHOULD_NOT_SURVIVE"
    monkeypatch.setattr(redact_module, "_REDACT_ENABLED", False)

    async def _format():
        loop = asyncio.get_running_loop()
        first = _completion_event(started_at=1.0, session_id="proc_long_secret")
        first["output"] = f"MY_SERVICE_TOKEN={'x' * 900}{marker}\n"
        second = _completion_event(started_at=2.0, session_id="proc_control")
        return GatewayRunner._format_coalesced_process_completions([
            ("first", first, loop.create_future()),
            ("second", second, loop.create_future()),
        ])

    text = asyncio.run(_format())

    assert marker not in text


def test_duplicate_primary_does_not_discard_fresh_batch_sibling():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    duplicate = _completion_event(started_at=1.0, session_id="proc_duplicate")
    fresh = _completion_event(started_at=2.0, session_id="proc_fresh")
    duplicate_identity = runner._completion_delivery_identity(duplicate)
    runner._completion_deliveries_delivered[duplicate_identity] = None

    async def _exercise():
        return await asyncio.gather(
            runner._enqueue_process_completion_notification("duplicate", duplicate),
            runner._enqueue_process_completion_notification("fresh", fresh),
        )

    assert asyncio.run(_exercise()) == [True, True]
    adapter.handle_message.assert_awaited_once()
    fresh_identity = runner._completion_delivery_identity(fresh)
    assert fresh_identity in runner._completion_deliveries_delivered


def test_batch_format_failure_resolves_waiters_for_retry(monkeypatch):
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    monkeypatch.setattr(
        runner,
        "_format_coalesced_process_completions",
        MagicMock(side_effect=ValueError("bad batch")),
    )
    events = [
        _completion_event(started_at=float(index), session_id=f"proc_format_{index}")
        for index in range(2)
    ]

    async def _exercise():
        pending = asyncio.gather(*(
            runner._enqueue_process_completion_notification(f"event-{index}", event)
            for index, event in enumerate(events)
        ))
        return await asyncio.wait_for(pending, timeout=1.0)

    assert asyncio.run(_exercise()) == [False, False]
    adapter.handle_message.assert_not_awaited()


def test_shutdown_cancels_batch_during_window_and_settles_waiter_for_retry():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    sleep_entered = asyncio.Event()
    release_sleep = asyncio.Event()
    real_sleep = asyncio.sleep
    event = _completion_event(started_at=1.0, session_id="proc_cancel_window")

    async def _controlled_sleep(delay):
        if delay == runner._completion_notification_batch_window:
            sleep_entered.set()
            await release_sleep.wait()
            return
        await real_sleep(delay)

    async def _exercise():
        pending = asyncio.create_task(
            runner._enqueue_process_completion_notification("completion", event)
        )
        await sleep_entered.wait()
        flush_task = next(iter(runner._completion_notification_batch_tasks.values()))
        assert flush_task in runner._background_tasks

        await runner._cancel_process_completion_batch_tasks()

        assert await asyncio.wait_for(pending, timeout=1.0) is False
        assert flush_task.cancelled()
        assert flush_task not in runner._background_tasks
        assert runner._completion_notification_batches == {}
        assert runner._completion_notification_batch_tasks == {}

    with patch("gateway.run.asyncio.sleep", new=_controlled_sleep):
        asyncio.run(_exercise())
    adapter.handle_message.assert_not_awaited()


def test_shutdown_cancels_blocked_batch_delivery_and_keeps_it_retryable():
    delivery_entered = asyncio.Event()

    async def _blocked_delivery(_event):
        delivery_entered.set()
        await asyncio.Event().wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_blocked_delivery))
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 0
    event = _completion_event(started_at=1.0, session_id="proc_cancel_delivery")

    async def _exercise():
        pending = asyncio.create_task(
            runner._enqueue_process_completion_notification("completion", event)
        )
        await delivery_entered.wait()
        flush_task = next(iter(runner._completion_notification_batch_flush_tasks))

        await runner._cancel_process_completion_batch_tasks()

        assert await asyncio.wait_for(pending, timeout=1.0) is False
        assert flush_task.cancelled()
        assert runner._completion_delivery_identity(event) not in runner._completion_deliveries_inflight
        assert runner._completion_delivery_identity(event) not in runner._completion_deliveries_delivered
        assert runner._completion_notification_batches == {}
        assert runner._completion_notification_batch_tasks == {}

    asyncio.run(_exercise())
    adapter.handle_message.assert_awaited_once()


def test_completion_enqueue_stays_retryable_after_shutdown_starts():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _exercise():
        await runner._cancel_process_completion_batch_tasks()
        return await runner._enqueue_process_completion_notification(
            "completion",
            _completion_event(started_at=1.0, session_id="proc_after_shutdown"),
        )

    assert asyncio.run(_exercise()) is False
    assert runner._completion_notification_batches == {}
    assert runner._completion_notification_batch_tasks == {}
    adapter.handle_message.assert_not_awaited()


def test_successful_batch_releases_all_lifecycle_task_references():
    adapter = SimpleNamespace(handle_message=AdmittingHandler(return_value=None))
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 0

    async def _exercise():
        result = await runner._enqueue_process_completion_notification(
            "completion",
            _completion_event(started_at=1.0, session_id="proc_success_cleanup"),
        )
        await asyncio.sleep(0)
        return result

    assert asyncio.run(_exercise()) is True
    assert runner._completion_notification_batch_tasks == {}
    assert runner._completion_notification_batch_flush_tasks == set()
    assert runner._background_tasks == set()


def test_shutdown_cancels_overlapping_flushes_for_same_route():
    delivery_entered = asyncio.Event()

    async def _blocked_delivery(_event):
        delivery_entered.set()
        await asyncio.Event().wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_blocked_delivery))
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 0
    first_event = _completion_event(started_at=1.0, session_id="proc_old_flush")
    second_event = _completion_event(started_at=2.0, session_id="proc_new_flush")

    async def _exercise():
        first = asyncio.create_task(
            runner._enqueue_process_completion_notification("first", first_event)
        )
        await delivery_entered.wait()

        # The first task has detached from the route index while blocked in
        # adapter delivery.  A new completion for the same route must create a
        # second flush, and shutdown must still own and cancel both tasks.
        assert runner._completion_notification_batch_tasks == {}
        runner._completion_notification_batch_window = 3600
        second = asyncio.create_task(
            runner._enqueue_process_completion_notification("second", second_event)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        flush_tasks = set(runner._completion_notification_batch_flush_tasks)
        assert len(flush_tasks) == 2

        await runner._cancel_process_completion_batch_tasks()

        assert await asyncio.gather(first, second) == [False, False]
        assert all(task.cancelled() for task in flush_tasks)
        assert runner._completion_notification_batches == {}
        assert runner._completion_notification_batch_tasks == {}
        assert runner._completion_notification_batch_flush_tasks == set()
        assert runner._background_tasks == set()

    asyncio.run(_exercise())
    adapter.handle_message.assert_awaited_once()


# ---------------------------------------------------------------------------
# Async-delegation same-tick coalescing (#70300)
# ---------------------------------------------------------------------------


def _distinct_async_event(delegation_id, session_key="agent:main:telegram:dm:12345:678"):
    event = _async_event(delegation_id)
    event["session_key"] = session_key
    event["summary"] = f"Result for {delegation_id}"
    return event


def test_same_tick_async_batch_coalesces_into_one_turn_and_acks_all_rows(
    monkeypatch, isolated_registry,
):
    """Three same-session async completions in one drain -> one synthetic turn.

    All three durable delegation rows must be honestly acknowledged only
    after the single consolidated injection was accepted by the adapter.
    """
    from agent.subagents import background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_batch_{i}") for i in range(3)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "3 background subagent delegations" in delivered.text
    for i in range(3):
        assert f"Result for deleg_batch_{i}" in delivered.text
    for event in events:
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert row["delivery_state"] == "delivered"
    assert isolated.empty()


def test_same_tick_async_events_for_different_sessions_do_not_coalesce(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(_distinct_async_event("deleg_route_a"))
    isolated.put(_distinct_async_event(
        "deleg_route_b", session_key="agent:main:telegram:dm:99999:678",
    ))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    assert adapter.handle_message.await_count == 2
    texts = [call.args[0].text for call in adapter.handle_message.await_args_list]
    assert not any("background subagent delegations" in text for text in texts)
    assert any("deleg_route_a" in text for text in texts)
    assert any("deleg_route_b" in text for text in texts)


def test_single_async_event_latency_and_text_are_unchanged(
    monkeypatch, isolated_registry,
):
    """A lone completion keeps the plain per-event formatter output."""
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(_distinct_async_event("deleg_single"))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "background subagent delegations" not in delivered.text
    assert "deleg_single" in delivered.text


def test_failed_coalesced_async_batch_releases_claims_and_retries(
    monkeypatch, isolated_registry,
):
    """A rejected consolidated injection leaves every durable row pending."""
    from agent.subagents import background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_retry_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))

    adapter = SimpleNamespace(
        handle_message=AdmittingHandler(side_effect=[RuntimeError("temporary"), None])
    )
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=3, minutes_apart=True)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    # First tick fails as one batch, second tick delivers the same batch.
    assert adapter.handle_message.await_count == 2
    for event in events:
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert row["delivery_state"] == "delivered"
    assert isolated.empty()


def test_sibling_claimed_by_other_consumer_is_not_double_delivered(
    monkeypatch, isolated_registry,
):
    """A sibling owned elsewhere is excluded from the consolidated turn."""
    from agent.subagents import background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_owned_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))
    # Simulate another live consumer holding the second row's claim.
    assert async_delegation.claim_completion_delivery(
        events[1]["delegation_id"], "other-consumer:claim",
    )

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "Result for deleg_owned_0" in delivered.text
    assert "Result for deleg_owned_1" not in delivered.text
    row = async_delegation.get_durable_delegation(events[1]["delegation_id"])
    assert row["delivery_state"] == "pending"


@pytest.mark.parametrize("unavailable", ["raw_adapter", "transport", "owner_db", "api_db"])
@pytest.mark.parametrize("batch_size", [1, 2])
def test_unavailable_delivery_preserves_budget_across_restarts(tmp_path, unavailable, batch_size):
    """Unavailable owners/transports cannot consume any sibling's durable attempts."""
    from tests.fixtures.storage_read import transcript_rows
    from tests.fixtures.storage_seed import seed_session
    from agent.subagents import background as async_delegation

    events = [_async_event(f"deleg_unavailable_{i}") for i in range(batch_size)]
    raw = unavailable in {"raw_adapter", "api_db"}
    for event in events:
        if raw:
            event["session_key"] = "opaque-client-session"
        if unavailable == "owner_db":
            event["parent_session_id"] = "parent-session"
        _persist_pending_completion(event)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    api = SimpleNamespace(supports_async_delivery=False, _ensure_store=lambda: None)
    for _restart in range(3):
        runner = _runner(adapter)
        runner.adapters = {Platform.API_SERVER: api} if unavailable == "api_db" else {}
        if unavailable == "owner_db":
            runner.adapters = {Platform.TELEGRAM: adapter}
        assert asyncio.run(runner._deliver_async_delegation_group(events)) is False
        for event in events:
            row = async_delegation.get_durable_delegation(event["delegation_id"])
            assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)

    from persistence_assembly import open_persistence, profile_scope
    runner = _runner(adapter)
    store = open_persistence(profile_scope(home=tmp_path / "owner"))
    try:
        if raw:
            seed_session(store, "opaque-client-session", "api_server")
            api._ensure_store, api._store_beside = (lambda: store), (lambda _db: store)
            runner.adapters = {Platform.API_SERVER: api}
        if unavailable == "owner_db":
            runner.session_store.persistence = _owner_lookup(return_value=_owner_row())
        assert asyncio.run(runner._deliver_async_delegation_group(events)) is True
        for event in events:
            row = async_delegation.get_durable_delegation(event["delegation_id"])
            assert (row["delivery_state"], row["delivery_attempts"]) == ("delivered", 1)
        if raw:
            rows = transcript_rows(store, "opaque-client-session")
            assert len(rows) == 1
            assert rows[0]["display_kind"] == "async_delegation_complete"
            adapter.handle_message.assert_not_awaited()
        else:
            adapter.handle_message.assert_awaited_once()
    finally:
        store.close()


@pytest.mark.parametrize("available", [False, True])
def test_completion_profile_transport_never_falls_back(monkeypatch, isolated_registry, available):
    primary = SimpleNamespace(handle_message=AdmittingHandler(), send=AsyncMock())
    secondary = SimpleNamespace(handle_message=AdmittingHandler(), send=AsyncMock())
    runner = _runner(primary)
    runner._profile_adapters = {"research": {Platform.TELEGRAM: secondary}} if available else {}
    evt = dict(_completion_event(started_at=1), session_key="agent:research:telegram:dm:12345")
    result = asyncio.run(runner._inject_watch_notification("private result", evt))
    assert result is available
    asyncio.run(runner._send_watcher_message("telegram", "12345", None, "raw result", evt))
    primary.send.assert_not_awaited()
    assert secondary.send.await_count == int(available)
    primary.handle_message.assert_not_awaited()
    assert secondary.handle_message.await_count == int(available)
    if available:
        assert secondary.handle_message.await_args.args[0].source.profile == "research"


@pytest.mark.parametrize("event_type", ["watch_match", "watch_disabled"])
@pytest.mark.parametrize("mode", ["concise", "off"])
def test_idle_watch_drain_respects_notify_mode(monkeypatch, isolated_registry, event_type, mode):
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    runner._load_background_notifications_mode = lambda: mode
    evt = dict(_completion_event(started_at=1), type=event_type,
               pattern="READY", output="READY", message="Watch patterns disabled")
    isolated_registry.completion_queue.put(evt)
    _stop_after_sleeps(monkeypatch, runner, count=2)
    asyncio.run(runner._async_delegation_watcher(interval=0))
    assert adapter.handle_message.await_count == (0 if mode == "off" else 1)
    assert isolated_registry.completion_queue.empty()


def test_watch_drain_retries_transport_failure(monkeypatch, isolated_registry):
    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=[RuntimeError("offline"), None]))
    runner = _runner(adapter)
    runner._load_background_notifications_mode = lambda: "concise"
    evt = dict(_completion_event(started_at=1), type="watch_match", pattern="READY", output="READY")
    isolated_registry.completion_queue.put(evt)
    _stop_after_sleeps(monkeypatch, runner, count=3)
    # The refused event backs off (#140899): each watcher tick is a minute later, so the retry is due.
    clock = install_module_clock(monkeypatch, run_notifications)
    bounded_sleep = asyncio.sleep

    async def minute_later(delay):
        clock.now += 60
        await bounded_sleep(delay)
    monkeypatch.setattr(asyncio, "sleep", minute_later)
    asyncio.run(runner._async_delegation_watcher(interval=0))
    assert adapter.handle_message.await_count == 2
    assert isolated_registry.completion_queue.empty()
