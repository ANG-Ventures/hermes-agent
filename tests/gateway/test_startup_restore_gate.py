"""Tests for the startup-restore queue ACK.

Covers the user-facing half of the "slash command silently queued after a
restart" bug. The *bounded wait* half (a slow boot-resume turn holding the
inbound gate) shipped separately in PR #256; this adds the missing feedback:
when a fresh inbound message is queued during startup restore, the user gets a
one-time "still starting up" ack per chat instead of silence.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from gateway.config import Platform
from gateway.drain_notice import park_during_start
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


def _bind(runner):
    """Bind the ack methods-under-test onto an object.__new__ runner."""
    for name in (
        "_queue_startup_restore_event",
        "_maybe_ack_startup_restore_queue",
        "_send_startup_restore_ack",
    ):
        setattr(runner, name, getattr(GatewayRunner, name).__get__(runner, GatewayRunner))
    return runner


def _make_event(source):
    ev = MagicMock()
    ev.source = source
    ev.internal = False
    return ev


class TestQueueAck:
    def test_ack_sent_once_per_chat(self):
        adapter = AsyncMock()
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {Platform.TELEGRAM: adapter}
        runner._startup_restore_in_progress = True

        async def _drive():
            src = make_restart_source(chat_id="c1")
            runner._queue_startup_restore_event(_make_event(src))
            runner._queue_startup_restore_event(_make_event(src))
            runner._queue_startup_restore_event(_make_event(src))
            await asyncio.sleep(0.05)  # let fire-and-forget ack tasks run

        asyncio.run(_drive())
        # Three queued messages, ONE ack; all three still queued for the drain.
        assert adapter.send.await_count == 1
        assert len(runner._startup_restore_queue) == 3

    def test_ack_per_distinct_chat(self):
        adapter = AsyncMock()
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {Platform.TELEGRAM: adapter}
        runner._startup_restore_in_progress = True

        async def _drive():
            runner._queue_startup_restore_event(_make_event(make_restart_source(chat_id="a")))
            runner._queue_startup_restore_event(_make_event(make_restart_source(chat_id="b")))
            await asyncio.sleep(0.05)

        asyncio.run(_drive())
        assert adapter.send.await_count == 2

    def test_ack_reset_between_restore_cycles(self):
        adapter = AsyncMock()
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {Platform.TELEGRAM: adapter}
        runner._startup_restore_in_progress = True

        async def _drive():
            src = make_restart_source(chat_id="c1")
            runner._queue_startup_restore_event(_make_event(src))
            await asyncio.sleep(0.02)
            # Simulate a NEW restart cycle resetting the dedupe set.
            runner._startup_restore_acked_chats = set()
            runner._queue_startup_restore_event(_make_event(src))
            await asyncio.sleep(0.02)

        asyncio.run(_drive())
        assert adapter.send.await_count == 2

    def test_no_ack_when_adapter_missing(self):
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {}  # no adapter for the platform
        runner._startup_restore_in_progress = True

        async def _drive():
            runner._queue_startup_restore_event(_make_event(make_restart_source(chat_id="c1")))
            await asyncio.sleep(0.02)

        asyncio.run(_drive())  # must not raise; simply no ack
        assert len(runner._startup_restore_queue) == 1

    def test_ack_send_failure_is_swallowed(self):
        adapter = AsyncMock()
        adapter.send.side_effect = RuntimeError("boom")
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {Platform.TELEGRAM: adapter}
        runner._startup_restore_in_progress = True

        async def _drive():
            runner._queue_startup_restore_event(_make_event(make_restart_source(chat_id="c1")))
            await asyncio.sleep(0.05)

        asyncio.run(_drive())  # a failing ack must not break queuing
        assert len(runner._startup_restore_queue) == 1


class TestGreptileRaces:
    """The three #258 review races, each pinned."""

    def test_missing_adapter_does_not_burn_dedupe_key(self):
        """Greptile: adapter absent at queue time must NOT consume the one ack
        slot — a later queued message (adapter now registered) still acks."""
        adapter = AsyncMock()
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {}  # not registered yet
        runner._startup_restore_in_progress = True

        async def _drive():
            src = make_restart_source(chat_id="c1")
            runner._queue_startup_restore_event(_make_event(src))
            await asyncio.sleep(0.02)
            runner.adapters = {Platform.TELEGRAM: adapter}  # adapter comes up
            runner._queue_startup_restore_event(_make_event(src))
            await asyncio.sleep(0.05)

        asyncio.run(_drive())
        assert adapter.send.await_count == 1  # the ack still fired

    def test_no_ack_after_restore_gate_released(self):
        """Greptile: the fire-and-forget ack must not land AFTER the gate
        released (it would arrive after the real response as noise)."""
        adapter = AsyncMock()
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {Platform.TELEGRAM: adapter}
        runner._startup_restore_in_progress = True

        async def _drive():
            src = make_restart_source(chat_id="c1")
            runner._queue_startup_restore_event(_make_event(src))
            # Gate releases BEFORE the fire-and-forget task runs.
            runner._startup_restore_in_progress = False
            await asyncio.sleep(0.05)

        asyncio.run(_drive())
        assert adapter.send.await_count == 0  # stale ack suppressed

    def test_ack_scheduling_error_never_breaks_queuing(self):
        """Greptile: an unexpected exception inside the ack helper must not
        propagate out of _queue_startup_restore_event (queuing is load-bearing)."""
        runner, _ = make_restart_runner()
        _bind(runner)
        runner._startup_restore_in_progress = True
        # Poison adapters so .get raises TypeError (not a dict).
        runner.adapters = object()

        async def _drive():
            runner._queue_startup_restore_event(_make_event(make_restart_source(chat_id="c1")))

        asyncio.run(_drive())  # must not raise
        assert len(runner._startup_restore_queue) == 1

    def test_no_loop_unburns_dedupe_key(self):
        """Greptile #396: a RuntimeError from create_task (no running loop) must
        un-burn the dedupe key so the chat can still ack later in the cycle."""
        adapter = AsyncMock()
        runner, _ = make_restart_runner()
        _bind(runner)
        runner.adapters = {Platform.TELEGRAM: adapter}
        runner._startup_restore_in_progress = True

        src = make_restart_source(chat_id="c1")
        # No running loop here (sync context) -> create_task raises RuntimeError.
        runner._queue_startup_restore_event(_make_event(src))
        acked = getattr(runner, "_startup_restore_acked_chats", set())
        assert len(acked) == 0  # key un-burned

        async def _drive():
            runner._queue_startup_restore_event(_make_event(src))
            await asyncio.sleep(0.05)

        asyncio.run(_drive())
        assert adapter.send.await_count == 1  # ack still fired once a loop exists


def test_messages_and_commands_typed_in_a_row_during_the_start_all_wait_in_order():
    """Kill rig, message, command, message, command: each that came while the one before was being parked went to the
    adapter's slot, where a second command replaced the first, or to the queue behind it, which only a turn empties."""
    async def _drive(connected, notices=True):
        runner, adapter = make_restart_runner()
        runner.config.platforms[Platform.TELEGRAM].gateway_restart_notification = notices
        runner.session_store = MagicMock()
        runner._startup_restore_in_progress = True
        if not connected:
            runner.adapters = {}  # its messages come before the runner has the adapter
        entered, go = asyncio.Event(), asyncio.Event()

        async def parks(event):
            if event.text == typed[0]:
                entered.set()
                await go.wait()
            park_during_start(runner, event)
        adapter.set_message_handler(parks)
        typed = ["/one", "/status", "first", "/two", "second", "/three"]  # /status goes past the busy handler
        park_during_start(runner, MessageEvent(text="elsewhere", source=make_restart_source(chat_id="other"), message_id="x"))
        await adapter.handle_message(MessageEvent(text=typed[0], source=make_restart_source(), message_id="0"))
        await asyncio.wait_for(entered.wait(), 10)
        for n, text in enumerate(typed[1:], 1):
            await adapter.handle_message(MessageEvent(text=text, source=make_restart_source(), message_id=str(n)))
        go.set()
        await asyncio.gather(*adapter._background_tasks)
        assert not adapter._pending_messages
        assert [e.text for e in runner._startup_restore_queue] == ["elsewhere", *typed]
        if not notices:  # stored too: the next process sorts by this
            stored = [e._hermes_kept_ts for e in runner._startup_restore_queue]
            assert stored == sorted(set(stored))

    for connected in (True, False):
        asyncio.run(_drive(connected))
    asyncio.run(_drive(True, notices=False))


def test_inputs_that_reach_the_queue_late_each_get_their_own_place():
    async def _drive():
        runner, _adapter = make_restart_runner()
        runner.config.platforms[Platform.TELEGRAM].gateway_restart_notification = False
        runner.session_store = MagicMock()
        one, two, three = (MessageEvent(text=text, source=make_restart_source(), message_id=text) for text in ("1", "2", "3"))
        left = MessageEvent(text="left by the process before", source=make_restart_source(), message_id="0")
        runner._queue_startup_restore_event(left)  # loaded now, and older than all of them
        for event in (three, one, two):
            park_during_start(runner, event)
        assert runner._startup_restore_queue == [left, one, two, three]
        assert one._hermes_kept_ts < two._hermes_kept_ts < three._hermes_kept_ts

    asyncio.run(_drive())


def test_a_stranger_who_writes_while_a_message_is_being_parked_is_neither_stored_nor_answered():
    """It waits with the others, as on an idle chat; the store and the replay each ask who sent it."""
    async def _drive():
        runner, adapter = make_restart_runner()
        runner.config.platforms[Platform.TELEGRAM].gateway_restart_notification = False
        runner.session_store = MagicMock()
        runner._startup_restore_in_progress = True
        runner._is_user_authorized_for_source = lambda source: source.user_id != "stranger"
        runner._followup_to_spool = MagicMock(return_value=None)
        source = make_restart_source(chat_type="group")
        source.user_id = "stranger"
        event = MessageEvent(text="let me in", source=source, message_id="7")
        key = runner._session_key_for_source(source)
        assert await runner._handle_active_session_busy_message(event, key) is True
        assert runner._startup_restore_queue == [event]
        await event._hermes_storing
        assert runner._followup_to_spool.call_count == 0
        assert adapter.sent == []
        known = MessageEvent(text="hello", source=make_restart_source(chat_type="group"), message_id="8")
        assert await runner._handle_active_session_busy_message(known, key) is True
        await known._hermes_storing
        assert runner._followup_to_spool.call_count == 1, "one who may write is stored"
        runner._startup_restore_in_progress = False
        event._hermes_startup_restore_replay = True
        runner._handle_message_with_agent = AsyncMock()
        assert await runner._handle_message(event) is None  # the chat is idle again
        adapter._active_sessions[key] = asyncio.Event()
        assert await runner._handle_active_session_busy_message(event, key) is True  # or a turn runs
        assert not adapter._pending_messages and not runner._handle_message_with_agent.called

    asyncio.run(_drive())
