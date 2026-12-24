"""The card mask sees a reply before the general scrub rewrites it (t_ae188be5, Prism 2500c32d93b8).

``+<15-digit card>`` is also an E.164 phone number. Scrubbed first it reads ``+341****2347``; the card mask
then finds no card and leaves the CVC and expiry beside it in cleartext. The number here is made up.
"""

import asyncio
from types import SimpleNamespace

import pytest

from agent.redact_cards import has_network_prefix, luhn
from agent.redact_phone_policy import redact_assistant_reply
from gateway import stream_consumer
from gateway.platforms.base import BasePlatformAdapter
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
from tests.waiting import async_wait_until

_CARD = next(n for n in (f"34123456789234{d}" for d in range(10)) if luhn(n))
_FILL = "note\n" * 900
_CVC, _EXPIRY = "CVC: 417\n", "Expiry: 08/29\n"
_BLOCK = f"Card: +{_CARD}\n{_CVC}{_EXPIRY}"


def _consumer(frames: list) -> GatewayStreamConsumer:
    cls = type("ChatAdapter", (BasePlatformAdapter,), {"MAX_MESSAGE_LENGTH": 4000})
    cls.__abstractmethods__ = frozenset()
    adapter = cls.__new__(cls)
    adapter._typing_paused = set()
    adapter._fatal_error_message = None
    ids = iter(f"m{i}" for i in range(1000))

    async def send(**kw):
        frames.append(kw["content"])
        return SimpleNamespace(success=True, message_id=next(ids))

    async def edit_message(**kw):
        frames.append(kw["content"])
        return SimpleNamespace(success=True, message_id=kw["message_id"])

    adapter.send, adapter.edit_message = send, edit_message
    return GatewayStreamConsumer(adapter, "chat", StreamConsumerConfig(
        edit_interval=0.001, buffer_threshold=1, cursor=""))


async def _stream(consumer, deltas, final=None) -> None:
    """Each delta gets its own full tick, so the text before it is settled and scrubbed when it arrives."""
    drains, drain = [], consumer._drain_queue
    consumer._drain_queue = lambda: (drains.append(None), drain())[1]
    task = asyncio.create_task(consumer.run())
    for delta in deltas:
        consumer.on_delta(delta)
        await async_wait_until(consumer._queue.empty, timeout=5, what="delta drained")
        seen = len(drains)
        await async_wait_until(lambda: len(drains) > seen + 1, timeout=5, what="tick done")
    consumer.finish(final)
    await task


def _assert_masked(frames: list) -> None:
    shown = "\n".join(frames)
    assert has_network_prefix(_CARD)
    assert "Card: +" in shown and "CVC: " in shown  # the block did go out
    assert _CARD not in shown
    assert "417" not in shown
    assert "08/29" not in shown


@pytest.mark.asyncio
async def test_first_send_split_masks_the_cvc_beside_a_phone_shaped_card():
    frames = []
    consumer = _consumer(frames)
    consumer.on_delta(_FILL + _BLOCK)
    consumer.finish()
    await consumer.run()
    assert len(frames) > 1
    _assert_masked(frames)


@pytest.mark.asyncio
@pytest.mark.parametrize("deltas", [
    ["hello there\n", _FILL + _BLOCK],
    ["hello there\n", _FILL, f"Card: +{_CARD}\n", _CVC, _EXPIRY],
    [_FILL[:3900], f"Card: +{_CARD}\n", _CVC, _EXPIRY, _FILL],
    [f"Card: +{_CARD}" + " note" * 220 + "\n", _CVC + _EXPIRY + _FILL],
    [f"Card: +{_CARD}" + " note" * 220, " note" * 220 + "\n", _CVC, _EXPIRY + _FILL],
], ids=["one_batch", "cvc_after_the_card_was_scrubbed", "card_block_in_the_sealed_head", "card_early_on_a_long_line",
        "card_early_on_a_long_line_in_pieces"])
async def test_sealing_an_existing_message_masks_the_cvc_beside_a_phone_shaped_card(deltas):
    frames = []
    consumer = _consumer(frames)
    await _stream(consumer, deltas)
    assert consumer._turn_split_delivery
    _assert_masked(frames)


@pytest.mark.asyncio
async def test_a_longer_id_that_starts_like_a_card_is_delivered_whole():
    frames = []
    consumer = _consumer(frames)
    number = f"{_CARD[:4]} {_CARD[4:10]} {_CARD[10:]}"
    await _stream(consumer, ["hello there\n", f"ID: {number}", "8\n" + _FILL])
    assert consumer._turn_split_delivery
    assert f"ID: {number}8\n" in "\n".join(frames)
    assert not any(frame.rstrip().endswith(number) for frame in frames)


def test_digits_inside_an_identifier_stay_when_its_line_is_clipped():
    consumer = _consumer([])
    text = f"id{_CARD} " + "a " * 504
    for piece in (text, "more words "):
        consumer._accumulated += piece
        consumer._redact_settled_text(done=False)
    assert consumer._accumulated == text + "more words "


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [True, False])
async def test_the_agents_scrubbed_final_does_not_bring_the_cvc_back(streamed):
    """The agent's final is scrubbed before any card mask. It is the same reply, so it neither replaces the
    streamed copy nor makes the gateway send the reply again."""
    frames = []
    consumer = _consumer(frames)
    deltas = ["hello there, here it is\n", f"Card: +{_CARD}\n", _CVC, _EXPIRY, "thanks"]
    final = redact_assistant_reply("".join(deltas))
    assert "417" in final
    if streamed:
        await _stream(consumer, deltas, final)
    else:
        for delta in deltas:
            consumer.on_delta(delta)
        consumer.finish(final)
        await consumer.run()
    _assert_masked(frames)
    assert consumer.delivered_final_matches(final) is True
    assert consumer.delivered_final_matches(final + " and more") is False


@pytest.mark.asyncio
async def test_a_split_reply_without_message_ids_is_not_sent_again():
    frames = []
    consumer = _consumer(frames)

    async def send(**kw):
        frames.append(kw["content"])
        return SimpleNamespace(success=True, message_id=None)

    consumer.adapter.send = send
    deltas = [_FILL, f"Card: +{_CARD}\n", _CVC + _EXPIRY]
    final = redact_assistant_reply("".join(deltas))
    await _stream(consumer, deltas, final)
    _assert_masked(frames)
    assert consumer.delivered_final_matches(final) is True


@pytest.mark.asyncio
async def test_a_growing_settled_line_is_card_scanned_in_bounded_pieces(monkeypatch):
    scanned, mask = [], stream_consumer.mask_reply_text
    consumer = _consumer([])
    monkeypatch.setattr(stream_consumer, "mask_reply_text", lambda text: (scanned.append(len(text)), mask(text))[1])
    for _ in range(200):  # one line, no newline, never split
        consumer._accumulated += "plain words here " * 6
        consumer._redact_settled_text(done=False)
    assert len(consumer._accumulated) > 20000
    assert max(scanned) < 3000
