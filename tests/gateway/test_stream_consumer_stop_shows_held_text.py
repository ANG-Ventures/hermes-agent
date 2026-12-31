"""A stopped stream puts the text it held back on screen, with a card's own values masked (t_ccbdec72).

Every number here is made up.
"""

import asyncio
import re

import pytest

from tests.gateway.stream_stops import _STOPS, _cancel_edits_refused, _refuse, _stopped
from tests.gateway.test_stream_consumer_card_before_scrub import _VISA
from tests.gateway.test_stream_consumer_held_card_exits import (
    _TRANSPORTS, _cancel, _consumer, _feed, _finish_edits_refused, _loop_error,
    _segment_break_edits_refused, _turn_reset)
from tests.waiting import async_wait_until


# ── A stop publishes the held text ──────────────────────────────────────────
_LONG = "CVC: 123 and then " + "word " * 1500
_NO_CARD = {
    "sentence": ["hello there\n", "The CVC: 123 is printed on the back.\n"],
    "sentence_and_more": ["hello there\n", "The CVC: 123 is printed on the back.\n", "bye\n"],
    "only_a_value": ["CVC: 123"],
    "code_block": ["look:\n```\na = 1\n", "cvc = 417\n", "exp = 2029\n```\ndone\n"],
    "first_line_of_code_unfinished": ["```python\n", "x = pri"],
    "longer_than_one_message": [_LONG[i:i + 500] for i in range(0, len(_LONG), 500)],
}


async def _commentary_then_cancel(consumer, task):
    consumer.on_commentary("working on it")
    await async_wait_until(consumer._queue.empty, timeout=5, what="commentary drained")
    await _cancel(consumer, task)


async def _ends_with_all_of(leave, reply, transport):
    deltas = _NO_CARD[reply]
    _, messages, shown = await _stopped(deltas, leave, transport)
    want = "".join(deltas)
    if reply == "longer_than_one_message":  # a split adds its "(1/2)" and drops the space it cuts at
        shown, want = (re.sub(r"\s|\(\d/\d\)", "", s) for s in (shown, want))
    elif reply == "code_block" and len(messages) > 1:  # the second message opens the block again
        assert messages[0] == "look:\n```\na = 1\n```" and messages[1].startswith("```\ncvc = 417\n")
        shown = messages[0].removesuffix("```") + messages[1].removeprefix("```\n")
    if reply == "first_line_of_code_unfinished":  # a message is closed for display
        shown = shown.removesuffix("\n```")
    assert shown.rstrip() == want.rstrip()


_AT_ONCE = 24  # a batch has to end within the 60 s one test may take


@pytest.fixture(scope="module")
def outcomes() -> dict:
    """What each row raised, or None, by node id. A row whose batch was broken off has no entry."""
    return {}


@pytest.fixture(scope="module")
def waiting(request) -> dict:
    """The selected rows that no batch has taken yet, by node id."""
    return {item.nodeid: item.callspec.params for item in request.session.items
            if item.path == request.path and "waiting" in item.fixturenames}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("reply", _NO_CARD)
@pytest.mark.parametrize("leave", _STOPS, ids=lambda f: f.__name__.strip("_"))
async def test_a_stopped_stream_ends_with_all_of_a_reply_that_holds_no_card(
        request, outcomes, waiting, leave, reply, transport):
    """A row mostly sleeps, so the first of a batch runs the next selected rows beside its own. Each row reports its
    own result, and one selected by its id runs alone."""
    row = request.node.nodeid
    if row not in outcomes:
        batch = {row: request.node.callspec.params}
        if row in waiting:  # else its batch was broken off: now it runs alone
            batch |= dict([item for item in waiting.items() if item[0] != row][:_AT_ONCE - 1])
        for nodeid in batch:
            waiting.pop(nodeid, None)
        ended = await asyncio.gather(*(asyncio.wait_for(_ends_with_all_of(**params), 45) for params in batch.values()),
                                     return_exceptions=True)
        outcomes.update(zip(batch, ended, strict=True))
    if outcomes[row] is not None:
        raise outcomes[row]


async def _reset_edits_refused(consumer, task):
    consumer.adapter.edit_message = _refuse
    await _turn_reset(consumer, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["sentence", "sentence_and_more"])
async def test_stop_or_new_leaves_the_held_text_on_screen_when_edits_are_refused(reply):
    """The stream sees both commands as one thing: its turn is no longer the current one. The fallback send checks for
    that too, and must not drop text that came before the command."""
    _, _, shown = await _stopped(_NO_CARD[reply], _reset_edits_refused, "edit")
    assert shown.rstrip() == "".join(_NO_CARD[reply]).rstrip()


@pytest.mark.asyncio
@pytest.mark.parametrize("deltas, want", [
    (["set `cvc 417` here\n"], ["set", "`cvc 417` here"]),
    (["look:\n```\na = 1\n", "cvc = 417\n", "```\n"], ["look:\n```\na = 1\n```", "```\ncvc = 417\n```"]),
], ids=["inline_code", "code_block"])
@pytest.mark.parametrize("leave", [_cancel_edits_refused, _finish_edits_refused, _segment_break_edits_refused],
                         ids=lambda f: f.__name__.strip("_"))
async def test_text_held_back_in_code_goes_on_in_a_second_message_with_nothing_repeated(leave, deltas, want):
    _, messages, _ = await _stopped(deltas, leave, "edit")
    assert [m.strip() for m in messages] == want


@pytest.mark.asyncio
async def test_an_unfinished_first_line_of_code_is_sent_when_commentary_follows_it():
    _, messages, _ = await _stopped(["```python\n", "x = pri"], _commentary_then_cancel, "edit")
    assert messages == ["```python\nx = pri\n```", "working on it"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("leave", _STOPS, ids=lambda f: f.__name__.strip("_"))
async def test_a_stopped_stream_masks_a_value_its_card_followed(leave, transport):
    text = f"hello there\nCVC: 417\nExp: 08/29\nCard: {_VISA}"  # nothing after it: the card itself still waits
    consumer = _consumer(frames := [], transport)
    await leave(consumer, await _feed(consumer, text.splitlines(keepends=True)))
    assert not re.search(r"417|08|/29", "\n".join(frames).replace(_VISA, ""))
    assert "XXX\nExp: XX/XX\nCard: " in frames[-1]  # after a refused edit the value starts a second message


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 4, 7, 100])
async def test_a_first_line_of_code_held_back_leaves_no_stub_when_every_edit_is_refused(size):
    text = "```\ncvc = 417\nexp = 2029\n```\ndone\n"
    deltas = [text[i:i + size] for i in range(0, len(text), size)]
    _, messages, _ = await _stopped(deltas, _finish_edits_refused, "edit")
    assert [m.rstrip() for m in messages] == ["".join(deltas).rstrip()]


@pytest.mark.asyncio
@pytest.mark.parametrize("leave", [_cancel, _turn_reset, _loop_error], ids=lambda f: f.__name__.strip("_"))
async def test_a_first_line_of_code_held_back_is_sent_at_a_stop_though_the_buffer_is_past_it(leave):
    """The secret filter holds an open label over the line's end, so the frame still ends in the opening line."""
    _, messages, _ = await _stopped(["```sh\n", "Authorization\n"], leave, "edit")
    assert messages == ["```sh\nAuthorization\n```"]
