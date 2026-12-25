"""The card mask sees a reply before the general scrub rewrites it (t_ae188be5, Prism 2500c32d93b8).

``+<15-digit card>`` is also an E.164 phone number. Scrubbed first it reads ``+341****2347``; the card mask
then finds no card and leaves the CVC and expiry beside it in cleartext. The number here is made up.
"""

import asyncio
import random
import re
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


def _consumer(frames: list, transport: str = "edit") -> GatewayStreamConsumer:
    """``transport``: edit, draft (a preview, then a real send) or append_only (Slack: the draft is the message)."""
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

    async def send_draft(**kw):
        frames.append(kw["content"])
        return SimpleNamespace(success=True, message_id=None)

    adapter.send, adapter.edit_message = send, edit_message
    if transport != "edit":
        adapter.supports_draft_streaming = lambda chat_type=None, metadata=None: True
        adapter.send_draft = send_draft
        adapter.draft_stream_is_message = transport == "append_only"
    return GatewayStreamConsumer(adapter, "chat", StreamConsumerConfig(
        transport="auto", chat_type="dm",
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
    """The agent's final has the CVC masked (t_060fd625). It is the same reply, so it neither replaces the
    streamed copy nor makes the gateway send the reply again."""
    frames = []
    consumer = _consumer(frames)
    deltas = ["hello there, here it is\n", f"Card: +{_CARD}\n", _CVC, _EXPIRY, "thanks"]
    final = redact_assistant_reply("".join(deltas))
    assert "417" not in final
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


_VISA = next(n for n in (f"453201511283036{d}" for d in range(10)) if luhn(n))
_FORMS = (f"+{_CARD}", _CARD, _VISA, " ".join(_VISA[i:i + 4] for i in range(0, 16, 4)))
_TRANSPORTS = ("edit", "draft", "append_only")
_VALUE_SHOWN = re.compile(r"CVC: ?\d|Expiry: ?\d|417|08/29")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("card", _FORMS, ids=["plus_amex", "amex", "visa", "visa_grouped"])
async def test_a_cvc_held_while_its_card_is_split_off_is_masked(card, transport):
    """Prism d2a56fc803b5: the open quote holds the CVC back while the overflow seals the card's text; what is
    left fits one message, and is final."""
    frames = []
    consumer = _consumer(frames, transport)
    await _stream(consumer, ["note\n" * 5, "note\n" * 797 + f"Card: {card}\ntoken=\"x CVC: 417"])
    assert consumer._turn_split_delivery
    assert "CVC: XXX" in frames[-1]
    assert not _VALUE_SHOWN.search("\n".join(frames))


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("block", range(4))
async def test_no_chunking_ever_shows_a_cvc_or_expiry(transport, block):
    """Property: a card block near the split point, cut anywhere, never leaves with a CVC or expiry digit in any
    frame, and the reply still counts as delivered. The seeds are fixed, so a failure names its stream."""
    async def one(seed: int) -> None:
        rng = random.Random(seed)
        card = rng.choice(_FORMS)
        text = "note\n" * rng.randint(720, 830) + "y" * rng.randint(0, 60) + "\n"
        at = len(text)
        text += f"Card: {card}\n{_CVC}{_EXPIRY}" + "note\n" * rng.choice([0, 1, 60, 900])
        deltas, i = [], 0
        while i < len(text):
            near = at - 30 < i < at + 60
            size = rng.choice([1, 3, 7, 16, 40] if near else [400, 1500, 3900, 9000])
            if i <= at - 30:
                size = min(size, at - rng.randint(0, 29) - i)
            deltas.append(text[i:i + size])
            i += size
        frames = []
        consumer = _consumer(frames, transport)
        await _stream(consumer, deltas)
        where = f"seed {seed} {transport}: {[d for d in deltas if len(d) < 41]}"
        assert any("CVC: XXX" in f or "XXX\n" in f for f in frames), where
        shown = [m[0] for f in frames for m in _VALUE_SHOWN.finditer(f)]
        assert not shown, f"{shown} {where}"
        assert consumer.delivered_final_matches(text) is True, where

    await asyncio.gather(*(one(seed) for seed in range(block * 25, block * 25 + 25)))


def test_an_append_only_stream_only_ever_appends_beside_a_card():
    """Slack refuses a frame that rewrites sent text: the CVC is masked before it is first shown."""
    consumer = _consumer([], "append_only")
    consumer._use_draft_streaming = True
    shown = ""
    for piece in ["hello\nCard: ", *_VISA, *f"\n{_CVC}{_EXPIRY}bye"]:
        consumer._accumulated += piece
        settled = consumer._redact_settled_text(done=False)  # rewrites _accumulated: read it after
        frame = consumer._accumulated[:settled]
        assert frame.startswith(shown)
        shown = frame
    assert shown.endswith(f"Card: {_VISA}\nCVC: XXX\nExpiry: XX/XX\nbye")


_GROUPED = _FORMS[3]
_LAYOUTS = {
    "header_row": "| Card | CVC | Expiry |\n|---|---|---|\n" + f"| {_GROUPED} | 417 | 08/29 |\n" * 8,
    "field_per_row": f"| Card | {_GROUPED} |\n|---|---|\n| **CVC** | 417 |\n| **Expiry** | 08/29 |\n",
    "inline_code": f"Card `{_GROUPED}`\nCVC `417`\nExpiry `08/29`\n",
    "month_name": f"Card: {_GROUPED}\nExpiry: August 2029\nCVC: 417\n",
    "third_line_after": f"Card: {_GROUPED}\nName: A B\nZip: 93401\nCVC: 417\n",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_no_chunking_shows_a_value_in_a_chat_layout(layout, transport):
    """t_d2ee648e: a value after its card is masked before the first frame that would show it."""
    async def one(seed: int) -> None:
        rng = random.Random(seed)
        text = "note\n" * rng.choice([1, 720, 780]) + _LAYOUTS[layout] + "\nbye\n"
        at, deltas, i = text.index(_LAYOUTS[layout]), [], 0
        while i < len(text):
            size = rng.choice([1, 3, 7, 16]) if i >= at else at - i
            deltas.append(text[i:i + size])
            i += size
        frames = []
        consumer = _consumer(frames, transport)
        await _stream(consumer, deltas)
        shown = [m[0] for f in frames for m in re.finditer(r"41(?!\d)|417|08/|August|2029|202|(?<!\d)0?8/", f)]
        assert not shown, f"{shown} seed {seed}"
        assert "XXX" in frames[-1]
        assert consumer.delivered_final_matches(text) is True, seed

    await asyncio.gather(*(one(seed) for seed in range(12)))


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("fill", [1, 780])
async def test_a_cvc_before_its_card_is_masked_once_the_card_arrives(transport, fill):
    """The value is on screen before its card is known; the last frame has it masked, and the reply is not sent
    a second time."""
    async def one(seed: int) -> None:
        rng = random.Random(seed)
        head = "note\n" * fill
        text = head + f"CVC: 417\nExpiry: 08/29\nCard: {_GROUPED}\nbye\n"
        deltas, i = [head], len(head)
        while i < len(text):
            size = rng.choice([1, 3, 7, 16, 40])
            deltas.append(text[i:i + size])
            i += size
        frames = []
        consumer = _consumer(frames, transport)
        await _stream(consumer, deltas)
        assert "CVC: XXX\nExpiry: XX/XX\nCard: XXXX" in frames[-1], seed
        assert consumer.delivered_final_matches(text) is True, seed

    await asyncio.gather(*(one(seed) for seed in range(12)))
