"""Text held back by a live stream goes through the card mask on every way out (t_c3cec45d).

The settled head of the buffer already has its card masked, so masking the buffer again at a cancel found no card
and let the held ``CVC: 417`` beside it out. Every number here is made up.
"""

import asyncio
import random
import re
from types import SimpleNamespace

import pytest

from gateway import stream_consumer
from tests.gateway.test_stream_consumer_card_before_scrub import (
    _CARD, _CVC, _EXPIRY, _FORMS, _VALUE_SHOWN, _VISA, _consumer as _base_consumer)
from tests.waiting import async_wait_until

_TRANSPORTS = ("edit", "draft", "append_only", "native")


def _consumer(frames: list, transport: str = "edit"):
    """The consumer of the card tests, plus ``native`` (WeCom: every frame goes through send_stream_frame)."""
    consumer = _base_consumer(frames, "edit" if transport == "native" else transport)
    adapter = consumer.adapter

    async def send(*args, **kw):  # the boundary fallback passes chat and content by position
        frames.append(kw["content"] if "content" in kw else args[1])
        return SimpleNamespace(success=True, message_id=f"m{len(frames)}")

    async def send_stream_frame(text, **kw):
        frames.append(text)
        return True

    async def abandon_open_draft(self, chat_id, text, metadata=None):
        frames.append(text)

    adapter.send = send
    if transport == "native":
        type(adapter).SUPPORTS_NATIVE_STREAMING = True
        adapter.supports_native_streaming = lambda chat_type=None, metadata=None: True
        adapter.send_stream_frame = send_stream_frame
    elif transport != "edit":
        type(adapter).abandon_open_draft = abandon_open_draft
    return consumer


async def _feed(consumer, deltas) -> asyncio.Task:
    """Run the real consumer over ``deltas``, one full tick each, and leave it running."""
    drains, drain = [], consumer._drain_queue
    consumer._drain_queue = lambda: (drains.append(None), drain())[1]
    task = asyncio.create_task(consumer.run())
    for delta in deltas:
        consumer.on_delta(delta)
        await async_wait_until(consumer._queue.empty, timeout=5, what="delta drained")
        seen = len(drains)
        await async_wait_until(lambda: len(drains) > seen + 1, timeout=5, what="tick done")
    return task


def _shown(frames: list) -> list:
    return [m[0] for f in frames for m in _VALUE_SHOWN.finditer(f)]


async def _cancel(consumer, task):
    task.cancel()
    await task


async def _finish(consumer, task):
    consumer.finish()
    await task


async def _finish_edits_refused(consumer, task):
    async def refuse(**kw):
        return SimpleNamespace(success=False, message_id=None, error="bad request")
    consumer.adapter.edit_message = refuse
    await _finish(consumer, task)


async def _segment_break(consumer, task):
    consumer.on_segment_break()
    await _finish(consumer, task)


async def _segment_break_edits_refused(consumer, task):
    consumer.on_segment_break()
    await _finish_edits_refused(consumer, task)


async def _commentary(consumer, task):
    consumer.on_commentary("working on it")
    await _finish(consumer, task)


async def _flush(consumer, task):
    assert await asyncio.to_thread(consumer.flush_pending_sync)
    await _finish(consumer, task)


async def _approval(consumer, task):
    consumer.close_for_approval_prompt()
    await _finish(consumer, task)


async def _approval_frame_refused(consumer, task):
    async def refuse(text, **kw):
        return False
    consumer.adapter.send_stream_frame = refuse
    await _approval(consumer, task)


async def _turn_reset(consumer, task):
    consumer._run_still_current = lambda: False
    await task


async def _turn_reset_nothing_acked(consumer, task):
    consumer._last_sent_text = ""  # every draft so far was deferred by the platform
    await _turn_reset(consumer, task)


async def _cancel_nothing_acked(consumer, task):
    consumer._last_sent_text = ""
    await _cancel(consumer, task)


async def _loop_error(consumer, task):
    def boom():
        raise RuntimeError("boom")
    consumer._drain_queue = boom
    await task


async def _withdraw(consumer, task):
    consumer.withdraw()
    await task


_EXITS = (_cancel, _cancel_nothing_acked, _finish, _finish_edits_refused, _segment_break,
          _segment_break_edits_refused, _commentary, _flush, _approval, _approval_frame_refused, _turn_reset,
          _turn_reset_nothing_acked, _loop_error, _withdraw)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("leave", _EXITS, ids=lambda f: f.__name__.strip("_"))
async def test_no_way_out_shows_a_held_cvc(leave, transport):
    async def one(card: str, held: str) -> None:
        frames = []
        consumer = _consumer(frames, transport)
        task = await _feed(consumer, ["hello there\n", f"Card: {card}\n", held])
        assert not _shown(frames)  # held back while it streams
        assert consumer._accumulated.endswith(held[-3:])
        await leave(consumer, task)
        assert not _shown(frames), (card, held, frames[-1])

    await asyncio.gather(*(one(card, held) for card in _FORMS
                           for held in ("CVC: 417", "Expiry: 08/29", "token=\"x CVC: 417")))


@pytest.mark.asyncio
async def test_a_cancel_shows_the_held_line_masked_and_records_it():
    frames = []
    consumer = _consumer(frames)
    text = f"hello there\nCard: {_VISA}\nCVC: 417"
    task = await _feed(consumer, text.splitlines(keepends=True))
    await _cancel(consumer, task)
    assert frames[-1] == f"hello there\nCard: XXXXXXXXXXXX{_VISA[-4:]}\nCVC: XXX"
    assert consumer.delivered_final_matches(text) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("block", range(4))
async def test_a_cancel_after_any_chunk_never_shows_a_cvc_or_expiry(transport, block):
    """Property: a card block near the split point, cut anywhere, cancelled after any delta."""
    async def one(seed: int) -> None:
        rng = random.Random(seed)
        text = "note\n" * rng.choice([2, rng.randint(780, 810)])
        at = len(text)
        text += f"Card: {rng.choice(_FORMS)}\n{_CVC}{_EXPIRY}"
        text = text[:rng.randint(text.index(_CVC) + 4, len(text))]  # mid-digits too
        deltas, i = [], 0
        while i < len(text):
            size = rng.choice([1, 3, 7, 16, 40]) if i >= at - 5 else at - rng.randint(0, 5) - i
            deltas.append(text[i:i + size])
            i += size
        frames = []
        consumer = _consumer(frames, transport)
        task = await _feed(consumer, deltas)
        await _cancel(consumer, task)
        assert not _shown(frames), f"seed {seed} {transport}: {deltas[1:]}"

    await asyncio.gather(*(one(seed) for seed in range(block * 25, block * 25 + 25)))


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["CVC: 4", "CVC: 41", "Expiry: 0", "Expiry: 08/", "Expiry: 08/2", "exp 202"])
async def test_a_cancel_masks_a_value_cut_mid_digits_only_beside_a_card(held):
    for first, masked in ((f"Card: {_VISA}\n", True), ("no number here\n", False)):
        frames = []
        consumer = _consumer(frames)
        task = await _feed(consumer, ["hello there\n", first, held])
        await _cancel(consumer, task)
        assert frames[-1].endswith(re.sub(r"\d", "X", held) if masked else held)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["edit", "draft", "append_only"])  # a native stream drops its held text
@pytest.mark.parametrize("before, held, masked", [
    (f"Card: {_VISA}\n", "Expiry: Aug 20", "Expiry: XXX XX"),
    (f"Card: {_VISA}\n", "Expiry: Aug 2", "Expiry: XXX X"),
    (f"Card: {_VISA}\n", "Expiry: Sept", "Expiry: XXXX"),
    (f"Card: {_VISA}\n", "Expiry: Au", "Expiry: XX"),
    (f"| Card | CVC |\n|---|---|\n| {_VISA} ", "| 41", "| XX"),
    (f"| Card | Expiry |\n|---|---|\n| {_VISA} ", "| Aug 2", "| XXX X"),
    ("no number here\n", "Expiry: Aug 2", "Expiry: Aug 2"),
    ("| Item | Count |\n|---|---|\n| pens ", "| 41", "| 41"),
    (f"| Card | Count |\n|---|---|\n| {_VISA} ", "| 41", "| 41"),
], ids=["month_and_day", "month_and_digit", "month", "half_month", "cvc_cell", "month_cell", "month_no_card",
        "cell_no_card", "cell_other_column"])
async def test_a_cancel_masks_a_month_or_table_cell_cut_short_only_beside_a_card(transport, before, held, masked):
    frames = []
    consumer = _consumer(frames, transport)
    task = await _feed(consumer, ["hello there\n", before, held])
    # Held back while it streams; a cell under no CVC or expiry label is not.
    assert any(f.endswith(held) for f in frames) == (held == "| 41" and not masked.endswith("X"))
    # A draft that has shown a frame is sealed with that frame, so the held text goes out only without one.
    await (_cancel if transport == "edit" else _cancel_nothing_acked)(consumer, task)
    assert frames[-1].endswith(masked)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["edit", "draft"])
@pytest.mark.parametrize("leave", [_cancel, _cancel_nothing_acked], ids=["cancel", "cancel_nothing_acked"])
async def test_a_cancel_masks_a_cvc_and_expiry_shown_before_their_card(leave, transport):
    frames = []
    consumer = _consumer(frames, transport)
    task = await _feed(consumer, ["hello there\n", "CVC: 417\n", "Exp: 09/29\n", f"Card: {_VISA}"])
    await leave(consumer, task)
    if transport == "edit" or leave is _cancel_nothing_acked:
        assert frames[-1].endswith(f"CVC: XXX\nExp: XX/XX\nCard: XXXXXXXXXXXX{_VISA[-4:]}")


@pytest.mark.asyncio
async def test_a_skipped_whole_reply_pass_is_logged_without_the_text(caplog):
    frames = []
    consumer = _consumer(frames)
    consumer._turn_id = "turn-one"  # a random id can hold the digits looked for below
    task = await _feed(consumer, ["hello there\n", f"Card: {_VISA}\n", "CVC: 417"])
    consumer._stream_ledger = "something else"
    await _cancel(consumer, task)
    assert not _shown(frames)  # the incremental mask still covers it
    lines = [r.getMessage() for r in caplog.records if "whole-reply pass skipped" in r.getMessage()]
    assert len(lines) == 1
    assert "chat=chat" in lines[0] and "turn=turn-one" in lines[0] and "transport=edit" in lines[0]
    assert "417" not in lines[0] and _VISA[-4:] not in lines[0]


@pytest.mark.asyncio
async def test_a_reply_resumed_after_a_refused_upload_masks_a_cvc_whose_card_is_in_an_earlier_message():
    frames = []
    consumer = _consumer(frames)

    async def refuse_upload(self, *args, **kw):
        return SimpleNamespace(success=False, message_id=None, error="refused", raw_response=None)

    type(consumer.adapter).MAX_SPLIT_MESSAGES = 2
    type(consumer.adapter).send_document = refuse_upload
    text = f"hello there\nCard: {_VISA}\nCVC: 417 thanks"
    at = text.index("CVC")
    # The state a handoff leaves: the head up to the card is sealed, the raw rest is what resumes.
    consumer._len_fn, consumer._safe_limit = len, 3900
    consumer._stream_ledger, consumer._accumulated = text, text[at:]
    consumer._turn_split_delivery = True
    consumer._begin_handoff(final=True)
    assert consumer._handoff_consumed == at
    consumer.finish()
    await consumer.run()
    assert frames == ["CVC: XXX thanks"]


@pytest.mark.asyncio
@pytest.mark.parametrize("leave", [_cancel, _finish], ids=["cancel", "finish"])
async def test_a_card_is_found_across_separators_that_are_not_line_breaks(leave):
    """``str.splitlines`` also cuts at a form feed; the card mask does not, so the CVC is still beside its card."""
    frames = []
    consumer = _consumer(frames)
    task = await _feed(consumer, ["hello there\n", f"Card: {_VISA}" + " \f" * 6 + " ", "CVC: 417"])
    await leave(consumer, task)
    assert not _shown(frames)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [20_000, 80_000, 320_000])
async def test_masking_work_at_a_cancel_grows_in_step_with_the_reply(monkeypatch, size):
    """Counted characters, not a clock: the cancel masks a fixed number of times the reply's length."""
    mask, scanned = stream_consumer.mask_reply_text, []
    monkeypatch.setattr(stream_consumer, "mask_reply_text", lambda text, **kw: (scanned.append(len(text)), mask(text, **kw))[1])
    frames = []
    consumer = _consumer(frames)
    consumer.adapter.MAX_MESSAGE_LENGTH = 1_000_000  # one message, so the whole reply is one buffer
    body = (f"Card: +{_CARD}\n{_CVC}" + "note\n" * 193) * (size // 1000) + f"Card: +{_CARD}\nCVC: 417"
    task = await _feed(consumer, [body[i:i + size // 4] for i in range(0, len(body), size // 4)])
    scanned.clear()
    await _cancel(consumer, task)
    assert frames[-1].endswith("CVC: XXX")
    assert len(body) <= sum(scanned) <= 6 * len(body)
