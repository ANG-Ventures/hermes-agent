"""A CVC or expiry written before its card number is never on screen in a live stream (t_ccbdec72).

The mask knows such a value only once the card arrives, and a published frame cannot be taken back on a native or
append-only stream. So the value, and all after it, waits until its card came, its window passed, or the segment
ended. Every number here is made up.
"""

import asyncio
import random
import re
from itertools import pairwise

import pytest

from agent.redact_cards import mask_reply_text
from tests.gateway.test_stream_consumer_card_before_scrub import _GROUPED, _VISA
from tests.gateway.test_stream_consumer_held_card_exits import (
    _TRANSPORTS, _cancel, _cancel_nothing_acked, _consumer, _feed, _finish, _segment_break)

_ROW = f"| 417 | 08/29 | {_GROUPED} |\n"
_LAYOUTS = {
    "one_line": f"CVC 417, exp 08/29, card {_VISA}\n",
    "three_lines": f"CVC: 417\nExp: 08/29\nCard: {_VISA}\n",
    "blank_lines": f"CVC: 417\n\nExp: 08/29\n\nName: A B\n\nCard: {_GROUPED}\n",
    "columns_before_the_card": "| CVC | Expiry | Card |\n|---|---|---|\n" + _ROW * 6,
    "no_outer_pipes": "Card | CVC | Expiry\n---|---|---\n" + f"{_GROUPED} | 417 | 08/29\n" * 7,
    "label_word_in_a_cardless_row":
        f"| CVC | Expiry | Card | Note |\n|---|---|---|---|\n| - | - | none | expires soon |\n{_ROW.rstrip()} ok |\n" * 2,
    "day_month_year": f"Expires on 30 August 2029, CVC is 417, card {_GROUPED}\n",
}
_SHOWN = re.compile(r"41(?!\d)|417|08/|2029|202|August")


def _chunks(text: str, seed: int) -> list:
    rng, deltas = random.Random(seed), []
    while text:
        size = rng.choice([1, 3, 7, 16, 40])
        deltas.append(text[:size])
        text = text[size:]
    return deltas


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("leave", [_finish, _cancel], ids=lambda f: f.__name__.strip("_"))
async def test_no_frame_shows_a_value_written_before_its_card(layout, leave, transport):
    text = "hello there\n" + _LAYOUTS[layout] + "bye\n"

    async def one(deltas: list) -> None:
        frames = []
        consumer = _consumer(frames, transport)
        await leave(consumer, await _feed(consumer, deltas))
        assert not [m[0] for f in frames for m in _SHOWN.finditer(f)], (deltas, frames[-1])
        if transport in ("append_only", "native"):  # shown text is only ever added to
            live = frames[:-1]
            assert all(b.startswith(a.rstrip()) for a, b in pairwise(live))
        if leave is _finish:
            assert "XXX" in frames[-1]
            assert consumer.delivered_final_matches(text) is True

    await asyncio.gather(one(text.splitlines(keepends=True)), *(one(_chunks(text, seed)) for seed in range(2)))


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("held", ["CVC: 41", "Expiry: 08/2", "Expiry: 30 Aug"])
@pytest.mark.parametrize("leave", [_finish, _segment_break, _cancel_nothing_acked], ids=lambda f: f.__name__.strip("_"))
async def test_a_value_cut_short_is_masked_when_the_segment_ends_without_a_final_text(leave, held, transport):
    frames = []
    consumer = _consumer(frames, transport)
    text = f"hello there\nCard: {_VISA}\n{held}"
    await leave(consumer, await _feed(consumer, text.splitlines(keepends=True)))
    value = held.split(": ")[1]
    assert not any(f.endswith(value) for f in frames)
    if leave is _finish:
        assert frames[-1].endswith(re.sub(r"\w", "X", value))
        assert consumer.delivered_final_matches(text) is True


@pytest.mark.asyncio
async def test_a_short_number_in_the_authoritative_final_is_not_cut_short():
    frames = []
    consumer = _consumer(frames)
    text = f"hello there\nCard: {_VISA}\nCVC: 41"
    task = await _feed(consumer, text.splitlines(keepends=True))
    consumer.finish(text)
    await task
    assert frames[-1] == mask_reply_text(text) and frames[-1].endswith("CVC: 41")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_table_without_a_card_streams_with_no_hold(transport):
    text = "| host | load | free |\n|---|---|---|\n| ci-box | 12 | 3400 |\n| studio | Dec | 417 |\n"
    frames = []
    consumer = _consumer(frames, transport)
    words = re.findall(r"\S+\s*", text)
    await _finish(consumer, await _feed(consumer, words))
    shown = ["".join(words[:i]) for i in range(1, len(words) + 1)]
    assert [f for f in frames if f][:len(shown)] == shown


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_value_with_no_card_near_is_shown_once_its_window_has_passed_or_the_reply_ends(transport):
    lines = ["hello there\n", "The offer expires 08/29.\n", "one\n", "two\n", "three\n", "four\n", "CVC: 417\n"]
    frames = []
    consumer = _consumer(frames, transport)
    task = await _feed(consumer, lines)
    before = "".join(lines[:2]).index("08/29")
    assert {f for f in frames if f and "one" not in f} == {lines[0], "".join(lines)[:before]}
    assert frames[-1] == "".join(lines[:6]) + "CVC: "
    await _finish(consumer, task)
    assert frames[-1].rstrip() == "".join(lines).rstrip()
