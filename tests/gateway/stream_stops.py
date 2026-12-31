"""Ways a stream stops, and what a reader sees after one, for the stream consumer tests.

Not a test file: it holds no tests. CI's test selection (scripts/ci/test_impact.py) follows the imports at the top of
helpers and of test files alike.
"""

import asyncio
import contextlib
from types import SimpleNamespace

# Not used here: a change to either selects every test that imports this module.
from agent import redact_cards as _redact_cards
from tests import waiting as _waiting
from tests.gateway.test_stream_consumer_held_card_exits import (
    _cancel, _cancel_nothing_acked, _consumer, _feed, _finish, _finish_edits_refused, _loop_error, _turn_reset)


async def _refuse(**kw):
    return SimpleNamespace(success=False, message_id=None, error="bad request")


async def _boom(**kw):
    raise RuntimeError("edit boom")


async def _cancel_edit_raises(consumer, task):
    consumer.adapter.edit_message = _boom
    await _cancel(consumer, task)


async def _cancel_edits_refused(consumer, task):
    consumer.adapter.edit_message = _refuse
    await _cancel(consumer, task)


async def _finish_edit_raises(consumer, task):
    consumer.adapter.edit_message = _boom
    await _finish(consumer, task)


async def _timeout(consumer, task):
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(task, 0.0005)


_STOPS = (_cancel, _timeout, _cancel_nothing_acked, _cancel_edit_raises, _cancel_edits_refused, _turn_reset,
          _loop_error, _finish_edit_raises, _finish_edits_refused)


def _screen(consumer) -> dict:
    """What a reader sees: ``messages`` by id, and the text of the ``live`` draft or native stream."""
    screen, adapter = {"messages": {}, "live": ""}, consumer.adapter
    ids = iter(f"s{i}" for i in range(1000))

    async def send(*args, **kw):
        message_id = next(ids)
        screen["messages"][message_id] = kw["content"]
        return SimpleNamespace(success=True, message_id=message_id)

    async def edit_message(**kw):
        screen["messages"][kw["message_id"]] = kw["content"]
        return SimpleNamespace(success=True, message_id=kw["message_id"])

    async def send_draft(**kw):
        screen["live"] = kw["content"]
        return SimpleNamespace(success=True, message_id=None)

    async def send_stream_frame(text, **kw):
        screen["live"] = text
        return True

    async def abandon_open_draft(self, chat_id, text, metadata=None):
        screen["live"] = text

    adapter.send, adapter.edit_message = send, edit_message
    adapter.send_draft, adapter.send_stream_frame = send_draft, send_stream_frame
    if hasattr(type(adapter), "abandon_open_draft"):
        type(adapter).abandon_open_draft = abandon_open_draft
    return screen


async def _stopped(deltas: list, leave, transport: str):
    """The messages on screen after ``leave``, and all the text a reader has: a final message replaces a preview, a
    stream stopped after a split goes on in its live part."""
    consumer = _consumer([], transport)
    screen = _screen(consumer)
    await leave(consumer, await _feed(consumer, deltas))
    messages = list(screen["messages"].values())
    finished = messages and leave in (_finish_edit_raises, _finish_edits_refused)
    return consumer, messages, "".join(messages) + ("" if finished else screen["live"])
