"""A remainder that is only whitespace has nothing to send, however long it is (t_35839050).

Over the message limit and with no message id, the run loop took it for a head whose send failed and kept it for a
retry. The tick that carried the finish, tool boundary or commentary was dropped with it, so ``run()`` never returned.
"""

import asyncio

import pytest

from tests.gateway.test_stream_consumer_held_card_exits import _TRANSPORTS, _consumer, _feed

_ANSWER = "Here is the answer.\n"
_REPLIES = {
    "spaces_in_one_delta": [" " * 5000],
    "answer_then_spaces": [_ANSWER] + [" " * 400] * 23,
    "blank_lines_over_many_messages": ["\n \t \t" * 800] * 25,
}


async def _finishes(consumer, task) -> None:
    consumer.finish()
    # Not wait_for: run() absorbs the cancel, so wait_for would report a hang as a normal return.
    done, _ = await asyncio.wait({task}, timeout=3)
    if not done:
        task.cancel()
        await task
    assert done, "run() did not return after finish()"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("reply", _REPLIES)
async def test_run_returns_after_finish(reply, transport):
    frames = []
    consumer = _consumer(frames, transport)
    if len(_REPLIES[reply]) == 1:  # text and finish drained in one tick
        consumer.on_delta(_REPLIES[reply][0])
        task = asyncio.create_task(consumer.run())
    else:
        task = await _feed(consumer, _REPLIES[reply])
    await _finishes(consumer, task)
    shown = {f.strip() for f in frames} - {""}
    if reply == "answer_then_spaces":
        assert shown == {_ANSWER.strip()}
    else:  # native closes its open bubble with a placeholder
        assert shown == ({"✅"} if transport == "native" else set())


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("boundary", ["commentary", "segment_break", "flush"])
async def test_a_boundary_after_it_is_not_dropped(boundary, transport):
    frames = []
    consumer = _consumer(frames, transport)
    consumer.on_delta(" " * 5000)
    task = asyncio.create_task(consumer.run())
    if boundary == "commentary":
        consumer.on_commentary("working on it")
    elif boundary == "segment_break":
        consumer.on_segment_break()
    else:
        assert await asyncio.to_thread(consumer.flush_pending_sync)
    consumer.on_delta(_ANSWER)
    await _finishes(consumer, task)
    shown = [f.strip() for f in frames if f.strip()]
    assert shown[-1] == _ANSWER.strip()
    assert ("working on it" in shown) == (boundary == "commentary")
    if transport in ("edit", "draft"):  # the boundary ends the message, so the answer does not carry the spaces
        assert set(shown) <= {"working on it", _ANSWER.strip()}
