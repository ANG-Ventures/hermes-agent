"""A reply the agent stores after a gateway stop cancelled its turn goes out at the next start, once.

Kill rig, seed 14, message m019: a SIGTERM came while a resumed turn was still setting up. The stop cancelled the turn and
closed the adapter, the agent's thread ran on and stored the reply, and the stop ended as a clean one. The next start
found a finished conversation and resumed nothing, and nobody had sent the reply.
"""
import asyncio
import time

import pytest

from tests.discord.test_restart_backfill_last_seen import home  # noqa: F401
from tests.discord.test_suspended_chat_unanswered_message import _Gateway
from gateway.platforms.event import MessageEvent


async def _stopped_during(gateway, *, reply, typed_stop=None, clean=True):
    """A turn of the chat begins, a SIGTERM stop cancels it, and ``reply`` is stored after that. *typed_stop*: the
    person's /stop cancels it instead while the gateway drains, "before" or "after" the reply is stored."""
    runner, adapter, store = gateway.runner, gateway.adapter, gateway.store
    runner._background_tasks, adapter.gateway_runner = set(), runner
    key, begun = store.get_or_create_session(gateway.source).session_key, asyncio.Event()

    async def turn(event):
        await runner._mark_durable_active_turn(event, key)
        store.append_to_transcript(gateway.entry().session_id, {"role": "user", "content": "question", "timestamp": time.time()})
        begun.set()
        await asyncio.Event().wait()
    adapter.set_message_handler(turn)
    task = asyncio.create_task(adapter._process_message_background(MessageEvent(text="question", source=gateway.source), key))
    adapter._background_tasks.add(task)
    adapter._session_tasks[key] = task
    await asyncio.wait_for(begun.wait(), 10)
    runner._draining = True
    if typed_stop == "after":
        gateway.agent_stored(reply, "stop")
    if typed_stop:
        assert store.mark_user_stopped(key)
        await adapter.cancel_session_processing(key)
    store.mark_resume_pending(key, "restart_interrupted")  # the stop re-marks a resume it cancels
    await adapter.cancel_background_tasks()
    if reply and typed_stop != "after":
        gateway.agent_stored(reply, "stop")
    if clean:
        (gateway.home / ".clean_shutdown").touch()


@pytest.mark.asyncio
async def test_a_reply_stored_after_the_stop_cancelled_its_turn_is_sent_once_at_the_next_start(home, monkeypatch):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    await _stopped_during(gateway, reply="the answer")

    owed = await gateway.start()

    assert [(chat, text) for chat, text, _marker in owed] == [(str(gateway.chat.id), "the answer")], "stored, never sent"
    assert not gateway.entry().resume_pending, "answered: the turn does not run again"
    assert await gateway.start() == [], "once"


@pytest.mark.parametrize("clean", [True, False])
@pytest.mark.parametrize("typed_stop", ["before", "after"])
@pytest.mark.asyncio
async def test_a_reply_the_person_stopped_during_the_drain_is_never_sent(home, monkeypatch, typed_stop, clean):  # noqa: F811
    """The drain keeps a cancelled turn's crash marker, and the next start sent the reply of a turn /stop had ended."""
    gateway = _Gateway(home, monkeypatch)
    await _stopped_during(gateway, reply="the stopped answer", typed_stop=typed_stop, clean=clean)

    assert await gateway.start() == []
    assert not gateway.entry().active_turn_token and not gateway.entry().resume_pending
    assert await gateway.start() == []


@pytest.mark.asyncio
async def test_a_turn_begun_after_the_persons_stop_is_owed_its_reply(home, monkeypatch):  # noqa: F811
    """The /stop of an earlier turn is still on the entry; it ended that turn, not this one."""
    gateway = _Gateway(home, monkeypatch)
    assert gateway.store.mark_user_stopped(gateway.store.get_or_create_session(gateway.source).session_key)
    await _stopped_during(gateway, reply="the answer", clean=False)

    assert [text for _chat, text, _marker in await gateway.start()] == ["the answer"]


@pytest.mark.asyncio
async def test_a_turn_the_stop_cancelled_before_any_reply_still_resumes(home, monkeypatch):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    await _stopped_during(gateway, reply=None)

    assert await gateway.start() == []
    assert gateway.entry().resume_pending


@pytest.mark.parametrize("fails", ["record_crash_left_reply", "ledger_enabled"])
@pytest.mark.asyncio
async def test_a_stored_reply_the_ledger_refused_once_is_sent_by_the_next_start(home, monkeypatch, fails):  # noqa: F811
    """The clean start threw away the marker, the only record that the reply was not sent."""
    gateway = _Gateway(home, monkeypatch)
    await _stopped_during(gateway, reply="the answer")

    def refuses(*_args, **_row):
        raise OSError("disk full")
    with monkeypatch.context() as broken:
        broken.setattr(f"gateway.delivery_ledger.{fails}", refuses)
        assert await gateway.start() == []

    assert [text for _chat, text, _marker in await gateway.start()] == ["the answer"]
