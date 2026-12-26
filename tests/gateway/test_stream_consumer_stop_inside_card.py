"""A stream split or stopped between a value and its card number, or inside the number (t_ccbdec72).

Every number here is made up.
"""

import asyncio
import re

import pytest

from tests.gateway.test_stream_consumer_card_before_scrub import _GROUPED, _VISA
from tests.gateway.test_stream_consumer_held_card_exits import (
    _TRANSPORTS, _cancel, _consumer, _feed, _finish, _segment_break)
from tests.gateway.stream_stops import _STOPS, _stopped


# ── A value and its card on either side of an overflow split ────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("leave", [_finish, _cancel], ids=lambda f: f.__name__.strip("_"))
@pytest.mark.parametrize("deltas", [
    [f"Card: {_VISA}\nCVC: `", "417", "`\n"], [f"Card: {_VISA}\nCVC:", "417", "\n"],
    [f"Card: {_VISA}\nCVC:**", "417", "**\n"], [f"Card: {_VISA}\nExp: `", "08/29", "`\n"],
    ["CVC: `", "417", f"`\nCard: {_VISA}\n"], ["Exp:", "08/29", f"\nCard: {_VISA}\n"],
], ids=["inline_code", "glued", "bold", "expiry", "inline_code_before", "glued_before"])
async def test_a_split_between_a_value_and_its_card_never_shows_the_value(deltas, leave, transport):
    async def one(under: int) -> None:  # the first delta ends ``under`` characters below the 3,900 of one message
        head = 3900 - under - len(deltas[0]) - 1  # one less for the first line break
        lead = "x" * (head % 5) + "\n" + "note\n" * (head // 5)
        consumer = _consumer(frames := [], transport)
        await leave(consumer, await _feed(consumer, [lead + deltas[0], *deltas[1:], "a\nb\nc\nd\ne\nf\n"]))
        assert not re.search(r"417|08/29", "\n".join(frames).replace(_VISA, "")), (under, frames[-1][-60:])

    await asyncio.gather(*(one(under) for under in range(-1, 5)))


# ── A stop inside what can still become a card number ───────────────────────
_CUT_CARDS = {
    "eight": _VISA[:8], "fifteen": _VISA[:15], "two_groups": _GROUPED[:9], "a_group_and_its_space": _GROUPED[:10],
    "last_group": _GROUPED[:18], "dashes": _GROUPED[:12].replace(" ", "-"), "amex": "3714 123456 1",
}
_CUT_LAYOUTS = {
    "one_line": ("CVC 417, exp 08/29, card ", "CVC XXX, exp XX/XX, card "),
    "lines": ("CVC: 417\nExp: 08/29\nCard: ", "CVC: XXX\nExp: XX/XX\nCard: "),
    "table": ("| CVC | Expiry | Card |\n|---|---|---|\n| 417 | 08/29 | ",
              "| CVC | Expiry | Card |\n|---|---|---|\n| XXX | XX/XX | "),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("leave", (*_STOPS, _finish), ids=lambda f: f.__name__.strip("_"))
@pytest.mark.parametrize("layout", _CUT_LAYOUTS)
async def test_a_stop_inside_a_card_number_masks_the_value_before_it(layout, leave, transport):
    raw, masked = _CUT_LAYOUTS[layout]

    async def one(number: str) -> None:
        deltas = ["hello there\n", *raw.splitlines(keepends=True), number]
        consumer, _, shown = await _stopped(deltas, leave, transport)
        assert not re.search(r"417|08/29", shown), (number, shown)
        assert masked.rsplit("\n", 1)[-1] + number.rstrip() in shown
        if leave is _finish:  # else the gateway sends the reply again, value and all
            assert consumer.delivered_final_matches("".join(deltas)) is True

    await asyncio.gather(*map(one, _CUT_CARDS.values()))


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("tail", [
    _VISA[:7], _GROUPED[:8], "12345678", "1234 5678", "+1 805 555 0123", "805-555-0123", _VISA[:8] + ".",
    _VISA[:8] + " ", _GROUPED[:12] + "\n", "a" + _VISA[:8], _GROUPED[:7] + " 12",
], ids=["seven_digits", "seven_grouped", "no_network", "no_network_grouped", "phone", "phone_dashes", "a_full_stop",
        "no_card_group", "line_ended", "glued_to_a_letter", "other_grouping"])
async def test_a_stop_after_a_number_that_cannot_become_a_card_publishes_the_value(tail, transport):
    text = f"hello there\nsecurity code 9912, order {tail}"
    _, _, shown = await _stopped(text.splitlines(keepends=True), _cancel, transport)
    assert shown.rstrip() == text.rstrip()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_reply_or_segment_that_ended_normally_on_a_long_number_shows_the_value(transport):
    text = f"hello there\nsecurity code 9912, order {_VISA[:10]}"

    async def finish_known(consumer, task):
        consumer.finish(text)
        await task

    for leave in (finish_known, _segment_break):
        _, _, shown = await _stopped(text.splitlines(keepends=True), leave, transport)
        if transport in ("append_only", "native") and leave is _segment_break:
            continue  # one stream per turn: its segments are closed together, by the bare finish
        assert "security code 9912, order " + _VISA[:10] in shown


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_long_number_right_after_its_own_label_is_not_a_value_before_a_card(transport):
    text = f"hello there\nsecurity code {_GROUPED[:9]}"
    _, _, shown = await _stopped(text.splitlines(keepends=True), _cancel, transport)
    assert shown == text
