"""A streamed reply's MEDIA paths are looked at off the event loop, and the display is unchanged by it.

The display hides a tag only when its file will be delivered, so it needs the validator's answer.
2026-12-27: that validation held the gateway loop for 44 s (t_d5a007b5); the stream consumer still
ran it inline (t_70ff15f2).
"""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms import base
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.run_turn import GatewayTurnMixin
from gateway.stream_consumer import _FLUSH, GatewayStreamConsumer, StreamConsumerConfig
from tests.waiting import async_wait_until


class _Chat(BasePlatformAdapter):
    """Records every text put on screen; ``refuse_edits`` sends the stream down the fallback path."""

    DRAFT_STREAM_PREFIX_STABLE = True

    def __init__(self, *, drafts=False, refuse_edits=False):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)
        self.drafts, self.refuse_edits = drafts, refuse_edits
        self.shown, self.frames = [], []

    async def connect(self, *, is_reconnect=False):
        return True

    async def disconnect(self):
        return None

    async def get_chat_info(self, chat_id):
        return {}

    def supports_draft_streaming(self, **_kw):
        return self.drafts

    async def send_draft(self, chat_id, draft_id, content, metadata=None):
        self.frames.append(content)
        return SendResult(success=True)

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.shown.append(content)
        return SendResult(success=True, message_id=str(len(self.shown)))

    async def edit_message(self, chat_id, message_id, content, *, finalize=False, **_kw):
        if self.refuse_edits:
            return SendResult(success=False, error="edit refused")
        self.shown.append(content)
        return SendResult(success=True, message_id=message_id)


@pytest.fixture
def validator_threads(monkeypatch):
    """The threads the real validator ran on."""
    threads, real = [], base.validate_media_delivery_path

    def spy(path, *args, **kwargs):
        threads.append(threading.current_thread())
        return real(path, *args, **kwargs)
    monkeypatch.setattr(base, "validate_media_delivery_path", spy)
    return threads


async def _stream(adapter, deltas, final, *, commentary=None):
    consumer = GatewayStreamConsumer(adapter, "c1", StreamConsumerConfig(
        edit_interval=0.0, buffer_threshold=1, cursor=" ▉", transport="draft" if adapter.drafts else "edit"))
    passes, tick = [], consumer._tick
    consumer._tick = lambda: (passes.append(None), tick())[1]
    task = asyncio.create_task(consumer.run())
    for delta in deltas:
        done = len(passes) + 2  # a whole pass of the run loop saw this delta: its frame went out
        consumer.on_delta(delta)
        await async_wait_until(lambda done=done: len(passes) >= done)
    if commentary:
        consumer.on_commentary(commentary)
    consumer.finish(final)
    await asyncio.wait_for(task, timeout=10)
    return consumer


@pytest.mark.parametrize("tag", ["MEDIA:{}", "`MEDIA:{}`"], ids=["unknown-extension", "inline-code"])
@pytest.mark.parametrize("chat", [{}, {"drafts": True}, {"refuse_edits": True}], ids=["edit", "draft", "fallback"])
def test_streamed_media_paths_are_never_validated_on_the_loop(tmp_path, validator_threads, chat, tag):
    real = tmp_path / "result.weird"
    real.write_text("x")
    good, bad = tag.format(real), tag.format(tmp_path / "gone.weird")
    deltas = ["Here is the file.\n", f"{good}\n", f"This one is missing: {bad} as said.\n", "Bye now."]
    final = "".join(deltas)
    adapter = _Chat(**chat)

    async def run():
        consumer = await _stream(adapter, deltas, final)
        # the gateway's own reconcile runs on the loop too, after the consumer has exited
        response = {"final_response": final}
        await GatewayTurnMixin()._run_agent_mark_streamed_delivery(response, SimpleNamespace(
            stream_consumer_holder=[consumer], source=SimpleNamespace(platform="telegram", chat_id="c1"),
            session_key="s1"))
        return response
    response = asyncio.run(run())

    assert validator_threads and threading.main_thread() not in validator_threads
    assert response.get("already_sent") is True
    everything = "\n".join(adapter.shown)
    assert str(real) not in everything  # delivered as a file, so hidden
    for kept in ("Here is the file.", str(tmp_path / "gone.weird"), "as said.", "Bye now."):
        assert kept in everything  # an undeliverable tag is reply text
    frames = [f.removesuffix(" ▉").rstrip() for f in adapter.frames]
    assert all(later.startswith(earlier) for earlier, later in zip(frames, frames[1:], strict=False)), frames


def test_commentary_paths_are_validated_off_the_loop(tmp_path, validator_threads):
    real = tmp_path / "note.weird"
    real.write_text("x")
    adapter = _Chat()
    asyncio.run(_stream(adapter, [], "Done.", commentary=f"Interim file:\nMEDIA:{real}"))
    assert validator_threads and threading.main_thread() not in validator_threads
    assert adapter.shown[0] == "Interim file:"


def test_a_file_written_after_its_tag_streamed_is_hidden_in_the_final(tmp_path):
    late = tmp_path / "late.weird"
    text = f"Writing it.\nMEDIA:{late}\nAll done now."
    adapter = _Chat()

    async def run():
        consumer = GatewayStreamConsumer(adapter, "c1", StreamConsumerConfig(edit_interval=0.0, buffer_threshold=1))
        task = asyncio.create_task(consumer.run())
        consumer.on_delta(text)
        await async_wait_until(lambda: any(str(late) in s for s in adapter.shown), what="tag shown while no file exists")
        late.write_text("x")
        consumer.finish(text)
        await asyncio.wait_for(task, timeout=10)
    asyncio.run(run())
    assert str(late) not in adapter.shown[-1] and adapter.shown[-1].endswith("All done now.")


def test_stop_during_a_slow_look_publishes_nothing_more(tmp_path, monkeypatch):
    """The look awaits, so /stop can land inside it; a flush waiter must not be left hanging either."""
    looking, release, current = threading.Event(), threading.Event(), [True]

    def slow(path, *_a, **_kw):
        looking.set()
        assert release.wait(10)
    monkeypatch.setattr(base, "validate_media_delivery_path", slow)
    adapter = MagicMock()
    adapter.MAX_MESSAGE_LENGTH = 4096
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="m1"))
    flushed = threading.Event()

    async def run():
        consumer = GatewayStreamConsumer(adapter, "c1", StreamConsumerConfig(edit_interval=0.0, buffer_threshold=1),
                                         run_still_current=lambda: current[0])
        consumer.on_delta(f"Stale reply.\nMEDIA:{tmp_path / 'a.weird'}\nmore")
        consumer._queue.put((_FLUSH, flushed))
        task = asyncio.create_task(consumer.run())
        await async_wait_until(looking.is_set)  # the loop is free while the look is stuck
        current[0] = False
        release.set()
        await asyncio.wait_for(task, timeout=10)
    asyncio.run(run())
    adapter.send.assert_not_called()
    assert flushed.is_set()


def test_a_tag_only_the_gateways_final_holds_is_looked_at_off_the_loop(tmp_path, validator_threads):
    """The stream never saw the tag: unlooked-at it would read as unseen text and post the reply twice."""
    real = tmp_path / "extra.weird"
    real.write_text("x")
    response = {"final_response": f"All done now.\nMEDIA:{real}"}

    async def run():
        consumer = await _stream(_Chat(), ["All done now."], None)
        await GatewayTurnMixin()._run_agent_mark_streamed_delivery(response, SimpleNamespace(
            stream_consumer_holder=[consumer], source=SimpleNamespace(platform="telegram", chat_id="c1"),
            session_key="s1"))
    asyncio.run(run())
    assert response.get("already_sent") is True
    assert validator_threads and threading.main_thread() not in validator_threads
