"""A stopped stream puts the text it held back on screen, with a card's own values masked (t_ccbdec72).

Every number here is made up.
"""

import asyncio
import contextlib
import contextvars
import gc
import re
import weakref
from unittest.mock import Mock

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


_BATCH = contextvars.ContextVar("batch", default=None)  # its tasks; one inherits it from the task that started it
_OURS = object()  # marks our factory; a mock answers any attribute with something truthy, but never with this


def _note_what_a_batch_starts(loop):
    """Python 3.11 has no ``Task.get_context``, so each task is noted as it starts. This stays on the test's own loop:
    taking it off when one batch ends could blind another that is still running. Later batches share it, since a
    wrapper per batch ends in a RecursionError."""
    current = loop.get_task_factory()
    if getattr(current, "notes_batches", None) is _OURS:
        return
    make = current or (lambda loop, coro, **options: asyncio.Task(coro, loop=loop, **options))

    def start(loop, coro, **options):
        task = make(loop, coro, **options)
        context = options.get("context")
        batch = _BATCH.get() if context is None else context.get(_BATCH)
        if batch is not None:
            batch.add(task)
        return task

    start.notes_batches = _OURS
    loop.set_task_factory(start)


def _collect(task):
    """Read what a task raised, so that asyncio does not log it as never retrieved."""
    if not task.cancelled():
        task.exception()


async def _side_by_side(rows: list, limit: float) -> list:
    """What each row raised, or None. A row still running at ``limit`` has failed, whatever its cancel then does: a
    cancelled stream publishes its held text and ends normally, so ``asyncio.wait_for`` would pass that row."""
    batch = weakref.WeakSet()
    _note_what_a_batch_starts(asyncio.get_running_loop())
    outside = _BATCH.set(batch)
    tasks = [asyncio.create_task(row) for row in rows]
    _BATCH.reset(outside)
    for task in tasks:
        task.add_done_callback(_collect)
    try:
        _, late = await asyncio.wait(tasks, timeout=limit)
    finally:  # the late rows, and any stream a failed row left running
        if left := {task for task in asyncio.all_tasks() if task in batch}:
            for task in left:
                task.add_done_callback(_collect)
                task.cancel()
            await asyncio.wait(left, timeout=5)
    ended = await asyncio.gather(*(task for task in tasks if task not in late), return_exceptions=True)
    return [TimeoutError(f"still running after {limit} s") if task in late else ended.pop(0) for task in tasks]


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
        ended = await _side_by_side([_ends_with_all_of(**params) for params in batch.values()], 45)
        outcomes.update(zip(batch, ended, strict=True))
    if outcomes[row] is not None:
        raise outcomes[row]


async def _ends_normally_when_cancelled(ended: list):
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.Event().wait()
    ended.append("cancelled")


@pytest.mark.asyncio
async def test_a_row_that_hangs_fails_though_its_cancel_ends_normally():
    async def finishes():
        pass

    async def fails():
        asyncio.create_task(asyncio.Event().wait(), name="left running")
        raise AssertionError("text missing")

    before, ended = asyncio.all_tasks(), []
    hung, normal, failed = await _side_by_side([_ends_normally_when_cancelled(ended), finishes(), fails()], 0.01)
    assert isinstance(hung, TimeoutError) and normal is None and str(failed) == "text missing"
    assert ended == ["cancelled"] and asyncio.all_tasks() == before


@pytest.mark.asyncio
async def test_a_cancelled_batch_ends_its_rows_and_stays_cancelled():
    before, ended = asyncio.all_tasks(), []
    batch = asyncio.create_task(_side_by_side([_ends_normally_when_cancelled(ended)], 45))
    await async_wait_until(lambda: len(asyncio.all_tasks() - before) == 2, what="row started")
    await asyncio.sleep(0)  # the row reaches its wait
    batch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await batch
    assert ended == ["cancelled"] and asyncio.all_tasks() == before


async def _raises_when_cancelled():
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise ValueError("text incomplete") from None


async def _leaves_a_task_that_raises():
    asyncio.create_task(_raises_when_cancelled())
    await _raises_when_cancelled()


@pytest.mark.asyncio
async def test_cleanup_spares_a_task_the_batch_did_not_start():
    started = []

    async def starts_another_later():
        await asyncio.sleep(0)
        started.append(asyncio.create_task(asyncio.Event().wait()))

    other = asyncio.create_task(starts_another_later())
    late, = await _side_by_side([_raises_when_cancelled()], 0.02)
    await other
    assert isinstance(late, TimeoutError)
    assert not started[0].cancelling()
    started[0].cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancels", [0, 1, 2])
async def test_cleanup_collects_what_its_tasks_raise(cancels):
    """At the deadline, when the batch is cancelled, and when a second cancel breaks off the cleanup too."""
    seen = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: seen.append(context["message"]))

    async def fails():
        raise AssertionError("text missing")

    before = asyncio.all_tasks()
    batch = asyncio.create_task(_side_by_side([_leaves_a_task_that_raises(), fails()], 45 if cancels else 0.02))
    if cancels:
        await async_wait_until(lambda: len(asyncio.all_tasks() - before) == 3, what="row and its task started")
        await asyncio.sleep(0)
        for _ in range(cancels):
            batch.cancel()
            await asyncio.sleep(0)
        await asyncio.wait([batch])  # a caught CancelledError would hold the tasks, and so hide the log
        assert batch.cancelled()
    else:
        late, failed = await batch
        assert isinstance(late, TimeoutError) and str(failed) == "text missing"
    del batch
    await async_wait_until(lambda: asyncio.all_tasks() == before, what="batch ended")
    gc.collect()
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", [lambda make: make, lambda make: Mock(side_effect=make)], ids=["function", "mock"])
async def test_batches_on_one_loop_share_one_task_factory_and_each_ends_only_its_own_tasks(wrap):
    loop, made = asyncio.get_running_loop(), []

    def custom(loop, coro, **options):
        made.append(asyncio.Task(coro, loop=loop, **options))
        return made[-1]

    async def row():
        asyncio.create_task(asyncio.Event().wait())
        await asyncio.Event().wait()

    loop.set_task_factory(wrap(custom))
    other = asyncio.create_task(asyncio.Event().wait())
    longer = asyncio.create_task(_side_by_side([row()], 45))
    await async_wait_until(lambda: len(made) == 4, what="longer batch, its row and the row's task started")
    shared = loop.get_task_factory()
    for shorter in (1, 2):
        late, = await _side_by_side([row()], 0.01)
        assert isinstance(late, TimeoutError) and loop.get_task_factory() is shared
        # the loop's own factory still makes each task, once; only the shorter batches' rows and their tasks have ended
        assert [task.done() for task in made] == [False] * 4 + [True] * 2 * shorter
    longer.cancel()
    await asyncio.wait([longer])
    assert [task for task in made if not task.done()] == [other]
    other.cancel()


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
