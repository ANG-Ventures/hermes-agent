"""A wake delivered to an IDLE session during a restart drain must not be lost.

t_cff27691: the kanban notifier keeps ticking while the gateway drains, so it
can call ``deliver_wake`` (internal MessageEvent -> ``adapter.handle_message``)
into an idle session. ``_handle_message`` refused it at the generic
``if self._draining`` gate ("not accepting new work") without spooling, after
the notifier had already advanced its cursor, so the wake was gone.

Busy sessions already park such events (``_handle_active_session_busy_message``
-> pending slot -> restart spool); this covers the idle path. Oracle: the
on-disk restart spool (``take_followups``), independent of the run.py code.
"""

import asyncio
from types import SimpleNamespace

import pytest

from gateway.drain_notice import kept, replay_carried
from gateway.fork_ext import restart_followups as rf
from gateway.kanban_owner_wake import deliver_turn
from gateway.platforms.base import MessageEvent, MessageType
from gateway.wake import WakeRefused, deliver_wake, offer
from tests.gateway.restart_test_helpers import (
    RestartTestAdapter,
    make_restart_runner,
    make_restart_source,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()
    return tmp_path


def _draining_runner(*, restart_requested: bool, mode: str = "queue"):
    adapter = RestartTestAdapter()
    runner, adapter = make_restart_runner(adapter)
    adapter.set_message_handler(runner._handle_message)
    adapter.gateway_runner = runner  # as the running gateway wires it
    runner.chat_queue_in_process = True
    runner._busy_input_mode = mode
    runner._draining = True
    runner._restart_requested = restart_requested
    return runner, adapter


async def _settle(adapter):
    for _ in range(50):
        tasks = [t for t in getattr(adapter, "_background_tasks", set()) if not t.done()]
        if not tasks:
            break
        await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_idle_session_wake_during_restart_drain_is_spooled(home):
    runner, adapter = _draining_runner(restart_requested=True)
    src = make_restart_source(chat_id="4242")

    await deliver_wake(adapter, text="kanban: t_x done", source=src)
    await _settle(adapter)

    records, _stale = rf.take_followups()
    assert [r["text"] for r in records] == ["kanban: t_x done"], records
    assert records[0]["source"]["chat_id"] == "4242"
    # Replays as the same internal event (no user-auth gate on boot).
    assert (records[0].get("event") or {}).get("internal") is True
    # The user-facing refusal is not posted for a system wake.
    assert not any("not accepting new work" in s for s in adapter.sent), adapter.sent


@pytest.mark.asyncio
async def test_idle_internal_event_direct_handle_message_returns_none_and_spools(home):
    runner, _adapter = _draining_runner(restart_requested=True, mode="steer")
    event = MessageEvent(
        text="wake", message_type=MessageType.TEXT,
        source=make_restart_source(chat_id="7"), internal=True,
    )
    assert await runner._handle_message(event) is None
    records, _ = rf.take_followups()
    assert [r["text"] for r in records] == ["wake"]


@pytest.mark.asyncio
async def test_user_message_to_idle_session_during_drain_still_refused(home):
    """Scope guard: only internal events are spooled on the idle path."""
    runner, _adapter = _draining_runner(restart_requested=True)
    event = MessageEvent(
        text="hello", message_type=MessageType.TEXT, source=make_restart_source(chat_id="8"),
    )
    reply = await runner._handle_message(event)
    assert "not accepting new work" in str(reply)
    assert rf.take_followups()[0] == []


@pytest.mark.asyncio
async def test_internal_event_not_spooled_when_stopping_not_restarting(home):
    """Only a card wake is kept on a plain stop: any other internal event is refused, and the chat is not told."""
    runner, _adapter = _draining_runner(restart_requested=False)
    event = MessageEvent(
        text="wake", message_type=MessageType.TEXT,
        source=make_restart_source(chat_id="9"), internal=True,
    )
    assert await runner._handle_message(event) is None
    assert rf.take_followups()[0] == []


# t_9488ed0e: a SIGTERM (launchd) drains without ``_restart_requested``. The card wake it caught was refused after its
# producer had counted it as delivered (t_3c4d99ff, 2026-12-30 04:19).


def _owner_wake(runner, src):
    entry = SimpleNamespace(origin=src, session_key=runner._session_key_for_source(src), session_id="s1")
    card = {"task_id": "t_x", "board": "default",
            "items": [{"kind": "blocked", "trigger": "needs_input", "event_id": 1, "event_ts": 1.0}]}
    return deliver_turn(runner, entry, "kanban: t_x blocked", [card])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["queue", "interrupt"])
async def test_owner_wake_caught_by_a_shutdown_is_delivered_once_after_the_next_start(home, mode):
    runner, adapter = _draining_runner(restart_requested=False, mode=mode)
    assert await _owner_wake(runner, make_restart_source(chat_id="4242")) is True
    await _settle(adapter)

    booted, booted_adapter = _draining_runner(restart_requested=False, mode=mode)
    booted._draining = False
    got = []

    async def _handle(event):
        got.append(event)

    booted_adapter.handle_message = _handle
    assert await booted._load_restart_followups() == 1
    await booted._drain_startup_restore_queue()
    assert [(e.text, e.internal, e.source.chat_id) for e in got] == [("kanban: t_x blocked", True, "4242")]
    assert rf.take_followups()[0] == []  # nothing left for a third start


@pytest.mark.asyncio
async def test_card_wake_for_a_busy_chat_in_a_shutdown_is_kept_and_accepted(home):
    runner, _adapter = _draining_runner(restart_requested=False)
    event = MessageEvent(text="wake", message_type=MessageType.TEXT, internal=True, wake_kind="kanban",
                         source=make_restart_source(chat_id="6"))
    await runner._send_busy_drain_notice(event, runner._session_key_for_source(event.source), "queue")
    assert event._gateway_accepted is True
    assert [r["text"] for r in rf.take_followups()[0]] == ["wake"]


def _shutdown_during_admission(runner, adapter):
    """A SIGTERM lands while ``handle_message`` runs, before the chat is claimed."""
    runner._draining = False
    take_in = adapter.handle_message

    async def _shutdown_begins(event):
        runner._draining = True
        await take_in(event)

    adapter.handle_message = _shutdown_begins


def _card_wake(runner, adapter, producer):
    src = make_restart_source(chat_id="7")
    if producer == "owner":
        return _owner_wake(runner, src)
    return deliver_wake(adapter, text="kanban: t_x blocked", source=src, wake_kind="kanban")


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["owner", "deliver_wake"])
async def test_card_wake_is_stored_before_its_producer_is_told_it_was_taken(home, producer):
    runner, adapter = _draining_runner(restart_requested=False)
    _shutdown_during_admission(runner, adapter)
    await _card_wake(runner, adapter, producer)
    assert [r["text"] for r in rf.take_followups()[0]] == ["kanban: t_x blocked"]  # no task of the chat ran yet
    await _settle(adapter)
    assert len(rf.take_followups()[0]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["owner", "deliver_wake"])
async def test_card_wake_a_shutdown_cannot_store_stays_with_its_producer(home, monkeypatch, producer):
    monkeypatch.setattr(rf, "spool_followup", lambda **_kw: None)  # the disk is full
    runner, adapter = _draining_runner(restart_requested=False)
    _shutdown_during_admission(runner, adapter)
    with pytest.raises(WakeRefused):
        await _card_wake(runner, adapter, producer)
    assert not adapter._active_sessions


@pytest.mark.asyncio
async def test_card_wake_queued_behind_a_turn_as_a_shutdown_begins_is_stored_by_the_stop(home):
    """The busy handler had queued it when the SIGTERM came: the queue is not discarded, the stop stores it."""
    runner, adapter = _draining_runner(restart_requested=False)
    runner._draining = False
    src = make_restart_source(chat_id="7")
    key = runner._session_key_for_source(src)
    adapter._active_sessions[key] = asyncio.Event()

    async def _queues_then_shutdown(event, session_key):
        runner._queue_or_replace_pending_event(session_key, event)
        runner._draining = True
        return True

    adapter._busy_session_handler = _queues_then_shutdown
    adapter._heal_stale_session_lock = lambda _key: False
    await deliver_wake(adapter, text="kanban: t_x done", source=src, wake_kind="kanban")
    assert adapter._pending_messages[key].text == "kanban: t_x done"
    await runner._spool_queued_for_restart()  # what stop() runs before it waits for the turns
    assert not adapter._pending_messages
    assert [r["text"] for r in rf.take_followups()[0]] == ["kanban: t_x done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("caught_by", ["offer", "drain gate"])
async def test_card_wake_stored_in_a_shutdown_replays_after_the_older_ones_queued_before_it(home, caught_by):
    """The stop stores the queue last. Replayed newest first, the older wake of a card would replace the newer one."""
    runner, adapter = _draining_runner(restart_requested=False)
    src = make_restart_source(chat_id="7")
    key = runner._session_key_for_source(src)

    def _wake(text):
        return MessageEvent(text=text, message_type=MessageType.TEXT, source=src, internal=True, wake_kind="kanban",
                            metadata={"card_id": "t_x"})

    adapter._pending_messages[key] = _wake("older")
    runner._session_state(key).conversation.queued_events.append(_wake("old"))
    if caught_by == "offer":
        assert await offer(adapter, _wake("new")) is True
    else:
        await runner._send_busy_drain_notice(_wake("new"), key, "queue")
    await runner._spool_queued_for_restart()
    assert [r["text"] for r in rf.take_followups()[0]] == ["older", "old", "new"]


@pytest.mark.asyncio
async def test_a_called_off_shutdown_leaves_no_old_time_for_the_next_one(home):
    """Else what a later shutdown stores would sort, and expire, by the time of the first."""
    runner, adapter = _draining_runner(restart_requested=False)
    src = make_restart_source(chat_id="7")
    event = MessageEvent(text="wake", message_type=MessageType.TEXT, source=src, internal=True, wake_kind="kanban")
    assert await offer(adapter, event) is True
    assert kept(runner).since
    runner._draining = False
    replay_carried(runner)
    await asyncio.gather(*runner._background_tasks)
    assert not kept(runner).since
