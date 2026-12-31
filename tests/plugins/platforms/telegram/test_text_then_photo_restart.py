"""A text joined into the photo sent right after it is one record of two messages: an answer to one of the two does
not delete the other at a restart, and who said and wrote what stays in the order of the joined text."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway import inbound_record, written
from gateway.platforms.base import MessageEvent
from gateway.run import GatewayRunner
from tests.gateway.test_silent_restart_kept_messages import _emptied, _note, _settled, _started
from tests.gateway.test_silent_restart_replies import _Life, _source, _spooled, home as _home
from tests.plugins.platforms.telegram.test_text_then_photo_one_turn import _adapter, _slow_photo, _text, _update
from tests.waiting import async_wait_until

home = _home  # the fixture, under its own name


async def _pair(image, caption=None, forwarded=False):
    """The one event the real adapter hands on for a typed question (id 1) and the photo (id 2) sent after it."""
    adapter, there = _adapter(), asyncio.Event()
    adapter._text_batch_delay_seconds = 5
    there.set()
    question, photo = _text("question"), _slow_photo(there)
    question.message_id, photo.message_id, photo.caption, photo.caption_entities = 1, 2, caption, []
    for msg in (question, photo):
        msg.via_bot = msg.forward_origin = msg.forward_date = msg.forward_from = msg.forward_from_chat = None
        msg.is_automatic_forward, msg.edit_date, msg.from_user.is_bot = None, None, False
    if forwarded:
        photo.forward_origin = SimpleNamespace(type="user")
    with patch("plugins.platforms.telegram.adapter.cache_image_from_bytes_async", new=AsyncMock(return_value=str(image))):
        await adapter._handle_text_message(_update(question), MagicMock())
        await adapter._handle_media_message(_update(photo), MagicMock())
        await async_wait_until(lambda: adapter.handle_message.await_count, timeout=5)
    (call,) = adapter.handle_message.await_args_list
    return call.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("answered, again", [("photo", True), ("both", False)])
async def test_an_answer_to_the_photo_alone_leaves_the_text_joined_into_it_to_the_next_start(home, answered, again):
    image = home / "post.jpg"
    image.write_bytes(b"post")
    pair = await _pair(image)
    pair.source = _source()
    first = await _started(home)
    first.drain()
    await first.adapter.handle_message(pair)
    await async_wait_until(_spooled, what="the store")
    await first.stop()
    killed = _Life(home, False)
    killed.adapter.handle_message = lambda event: _note(killed.turns, event)
    await killed.start()
    await async_wait_until(lambda: killed.turns, what="the hand-over")
    joined = killed.turns[0]
    assert (joined.text, joined.message_id) == ("question", "2")
    killed.record(joined if answered == "both" else MessageEvent(text="[photo]", source=_source(), message_id="2"), "done")
    # No stop(): the process is killed here.
    last = await _started(home)
    await _settled(last)
    assert [e.text for e in last.turns] == (["question"] if again else [])
    await _emptied()
    await last.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("caption, forwarded, words, origin", [
    (None, False, ("question", ""), ("human", None)),
    ("caption", False, ("question", "caption"), ("human", None)),
    ("/goal go", False, ("/goal go", "question"), ("human", None)),
    ("caption", True, ("question",), (None, [("human", "question"), (None, "caption")])),
])
async def test_the_pair_is_joined_and_keeps_each_part_in_the_order_of_its_text(caption, forwarded, words, origin):
    pair = await _pair("/tmp/post.jpg", caption, forwarded)
    one, parts = written.fitted(pair)
    assert pair.inbound_merged and pair.metadata[inbound_record.KEY]["merged"]
    assert inbound_record.sender_words(pair) == words
    assert (one, parts and [(p.origin, p.text) for p in parts]) == origin


@pytest.mark.asyncio
async def test_a_third_message_ends_the_consent_the_pair_keeps():
    pair = await _pair("/tmp/post.jpg")
    copy = GatewayRunner._queued_turn_event(pair, "question", True)   # as ``/queue`` does
    assert copy.inbound_merged and not inbound_record.words_mixed(copy)
    inbound_record.mark_merged(pair, MessageEvent(text="more", source=pair.source))
    assert inbound_record.words_mixed(pair)
