"""A CVC or expiry written before its card number is never on screen in a live stream (t_ccbdec72).

The mask knows such a value only once the card arrives, and a published frame cannot be taken back on a native or
append-only stream. So the value, and all after it, waits until its card came, its window passed, or the segment
ended, and a stream that stops first puts it on screen. Every number here is made up.
"""

import asyncio
import contextlib
import random
import re
from itertools import pairwise
from types import SimpleNamespace

import pytest

from agent import redact_cards
from agent.redact_cards import mask_reply_text
from tests.gateway.test_stream_consumer_card_before_scrub import _GROUPED, _VISA
from tests.gateway.test_stream_consumer_held_card_exits import (
    _TRANSPORTS, _cancel, _cancel_nothing_acked, _consumer, _feed, _finish, _finish_edits_refused, _loop_error,
    _segment_break, _segment_break_edits_refused, _turn_reset)
from tests.waiting import async_wait_until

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
_VALUE = re.compile(r"417|08/29|30 August 2029")


def _shown_values(text: str, frames: list) -> list:
    """Each readable character a frame shows where ``text`` holds a value (a frame is a prefix of the text, and the
    mask keeps the length), so a single digit of a month or a year counts too."""
    spans = [m.span() for m in _VALUE.finditer(text)]
    return [(text[a:b], f[a:b]) for f in frames for a, b in spans if re.search(r"[^\W_X]", f[a:b])]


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
        assert not _shown_values(text, frames), (deltas, frames[-1])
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


async def _commentary_then_cancel(consumer, task):
    consumer.on_commentary("working on it")
    await async_wait_until(consumer._queue.empty, timeout=5, what="commentary drained")
    await _cancel(consumer, task)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("reply", _NO_CARD)
@pytest.mark.parametrize("leave", _STOPS, ids=lambda f: f.__name__.strip("_"))
async def test_a_stopped_stream_ends_with_all_of_a_reply_that_holds_no_card(leave, reply, transport):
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
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("leave", [_finish, _cancel], ids=lambda f: f.__name__.strip("_"))
@pytest.mark.parametrize("start, rest, masked", [
    ("Expiry: 8 ", "/ 29", "Expiry: X / XX"), ("Expiry: 08 ", "/ 29", "Expiry: XX / XX"),
    ("Expiry: 8 ", "September 2029", "Expiry: X XXXXXXXXX XXXX"),
    ("Expires on 30 ", "Aug 2029", "Expires on XX XXX XXXX")])
@pytest.mark.parametrize("card_first", [True, False], ids=["card_first", "expiry_first"])
async def test_a_number_and_a_space_after_an_expiry_label_wait_for_the_rest(card_first, start, rest, masked, leave,
                                                                            transport):
    card = f"Card: {_VISA}\n"
    deltas = [f"hello\n{card}{start}", f"{rest}\nbye\n"] if card_first else [f"hello\n{start}", f"{rest}\n{card}bye\n"]
    consumer = _consumer(frames := [], transport)
    await leave(consumer, await _feed(consumer, deltas))
    assert f"{masked}\n" in frames[-1]
    assert not any(start in f for f in frames)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_nothing_waits_when_the_replies_mask_is_off(monkeypatch, transport):
    knob = redact_cards.card_knob
    monkeypatch.setattr(redact_cards, "card_knob", lambda name: name != "mask_card_numbers_replies" and knob(name))
    deltas = ["hello there\n", "The CVC: 123 is on the back, ", "it expires 08/29.\n"]
    consumer = _consumer(frames := [], transport)
    task = await _feed(consumer, deltas)
    assert [f for f in frames if f] == ["".join(deltas[:i]) for i in (1, 2, 3)]
    await _finish(consumer, task)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("leave", [_cancel, _turn_reset, _loop_error], ids=lambda f: f.__name__.strip("_"))
async def test_a_first_line_of_code_held_back_is_sent_at_a_stop_though_the_buffer_is_past_it(leave):
    """The secret filter holds an open label over the line's end, so the frame still ends in the opening line."""
    _, messages, _ = await _stopped(["```sh\n", "Authorization\n"], leave, "edit")
    assert messages == ["```sh\nAuthorization\n```"]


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
