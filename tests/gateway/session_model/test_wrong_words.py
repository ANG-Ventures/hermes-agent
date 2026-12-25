"""The cases PR 1356 left open, where session_model consent read the wrong words (t_c358d1f3).

Same method as test_recorded_words: the REAL adapter's event opens a turn in which the "model" calls the REAL tool.
"""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import inbound_record
from gateway.platforms.base import merge_pending_message_event
from tests.gateway.session_model.test_recorded_words import ASK, M, _check, _got, _source, _telegram_text_then_voice
from tests.tools.test_session_model_mid_turn_steer import (
    _model_refused, _steer, _turn, _typed, _voice, _voice_rig, _voice_steer)
from tests.tools.test_session_model_speed import _not_a_kanban_worker  # noqa: F401
from tools.session_model_tool import _BARE_DECLINE

DECLINE = f"don't switch to {M}"


@pytest.fixture
def x(monkeypatch):
    from tests.gateway import test_matrix_inbound_record as x
    monkeypatch.setattr(x.evidence, "_now", lambda: x.NOW)
    return x


# 1. dcf37c4c5457: a Matrix message that may hold a quotation asks for nothing, and takes an earlier request back
Q = "> <@bob:x.org> hello\n\n"
BLOCK = "<mx-reply><blockquote>In reply to bob<br>hello</blockquote></mx-reply>"
REPLY = {"m.relates_to": {"m.in_reply_to": {"event_id": "$q"}}}


async def _matrix(x, body, html=None, caption=False, a=None, **extra):
    a = a or x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    if caption:
        extra.update({"msgtype": "m.audio", "filename": "clip.ogg", "url": "mxc://example.org/v",
                      "org.matrix.msc3245.voice": {}})
    if html is not None:
        extra.update(format="org.matrix.custom.html", formatted_body=html)
    await a._on_room_message(x.event(body=body, **extra))
    return _got(a)


QUOTING = {
    "unmarked line": (f"> <@bob:x.org> hello\n{ASK}\n\nwhat?", f"{BLOCK}what?", REPLY),
    "his own words": (f"{Q}{ASK}", f"{BLOCK}{ASK}", REPLY),
    "nested block": (f"> <@bob:x.org> hello\n{ASK}\n\nwhat?",
                     f"<mx-reply><blockquote><mx-reply>old</mx-reply>{ASK}</blockquote></mx-reply>what?", REPLY),
    "upper case": (f"{ASK}\nwhat?", f"<BLOCKQUOTE>{ASK}</BLOCKQUOTE>what?", {}),
    "blockquote, no reply": (f"{ASK}\nwhat?", f"<blockquote>{ASK}</blockquote>what?", {}),
    "no html": (f"> <@bob:x.org> hello\n{ASK}\n\nwhat?", None, REPLY),
    "blank line first": (f"\n > <@bob:x.org> hello\n{ASK}\n\nwhat?", None, REPLY),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True], ids=["text", "caption"])
@pytest.mark.parametrize("body,html,extra", QUOTING.values(), ids=QUOTING)
async def test_a_matrix_message_with_a_quotation_asks_for_nothing(tmp_path, monkeypatch, x, body, html, extra, caption):
    """The clip beside such a caption does not count either."""
    event = await _matrix(x, body, html, caption, **extra)
    await _check(tmp_path, monkeypatch, event, False, said=ASK)


@pytest.mark.asyncio
@pytest.mark.parametrize("body,html,extra,counts", [
    (f"{Q}{DECLINE}", None, REPLY, False), (f"{Q}{DECLINE}", f"{BLOCK}{DECLINE}", REPLY, False),
    (f"hello\n{DECLINE}", f"<blockquote>hello</blockquote>{DECLINE}", {}, False),
    ("clip.ogg", None, REPLY, True), (None, None, {}, True),
], ids=["body", "body and html", "html", "no quotation", "no body"])
async def test_a_matrix_clip_with_a_quotation_and_no_filename(tmp_path, monkeypatch, x, body, html, extra, counts):
    """Without a ``filename`` the body is the file's name, but one that quotes someone may hold a decline."""
    a = x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    content = {"msgtype": "m.audio", "url": "mxc://example.org/v", "org.matrix.msc3245.voice": {}, "body": body,
               **({"formatted_body": html} if html else {}), **extra}
    await a._handle_media_message("!room:example.org", "@alice:example.org", "$v", 0, content,
                                  extra.get("m.relates_to", {}), "m.audio", mention_claimed=True)
    await _check(tmp_path, monkeypatch, _got(a), counts, said=ASK)


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True], ids=["text", "caption"])
@pytest.mark.parametrize("html", [None, f"<p>Switch to <strong>{M}</strong></p>"], ids=["plain", "html"])
async def test_a_matrix_reply_without_a_quotation_still_counts(tmp_path, monkeypatch, x, html, caption):
    """What a current Element client sends: the reply relation and no copy of the quoted message."""
    await _check(tmp_path, monkeypatch, await _matrix(x, ASK, html, caption, **REPLY), True, said="good morning")


@pytest.mark.asyncio
@pytest.mark.parametrize("ask,args", [(ASK, {"model": M}), ("switch to priority speed", {"speed": "fast"}),
                                      ("use high reasoning", {"effort": "high"})], ids=["model", "speed", "effort"])
@pytest.mark.parametrize("body,html,extra", [
    (f"{Q}{DECLINE}", None, REPLY), (f"{Q}leave the model alone", None, REPLY), (f"{Q}no, **don't**", f"{BLOCK}no, <b>don't</b>", REPLY),
], ids=["no html", "left alone", "html"])
async def test_a_matrix_steer_that_cannot_be_read_takes_the_request_back(tmp_path, monkeypatch, x, ask, args, body, html, extra):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    _r, agent = _turn(rig, "check the tablets")

    def steer(event):
        event.source = _source("901", user_id="ace")
        assert rig.runner._try_agent_verb(agent, "steer", event.text, rig.ka, event=event) and agent._drain_pending_steer()
    steer(_typed(ask))
    steer(await _matrix(x, body, html, **extra))
    out = await rig.call(action="set", **args)
    assert out.get("error") and rig.nothing_queued(), out
    steer(_typed(ask))      # asked again: it counts
    assert (await rig.call(action="set", **args)).get("status") == "queued"


# 2. fcf317d29c52
@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", [False, True])
async def test_a_parked_matrix_voice_keeps_the_sdks_forwarded_mark(tmp_path, monkeypatch, x, forwarded):
    """``_trust`` (the SDK's own marks) is stubbed: mautrix is not in every test environment."""
    monkeypatch.setattr(x.evidence, "_trust", lambda event, pending: (True, not forwarded, forwarded))
    a = x._group_adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    voice = x.event(msgtype="m.audio", body="clip.ogg", url="mxc://example.org/v", **{"org.matrix.msc3245.voice": {}})
    await a._on_room_message(voice)
    assert not a.handle_message.await_args   # parked
    mention = x.event(body=x.BOT, **{"m.mentions": {"user_ids": [x.BOT]}})
    mention.event_id = "$mention"
    await a._on_room_message(mention)
    event = _got(a)
    assert event.message_id == voice.event_id and event.media_urls
    await _check(tmp_path, monkeypatch, event, not forwarded, said=ASK)


@pytest.mark.asyncio
@pytest.mark.parametrize("parked", [False, True])
@pytest.mark.parametrize("trust,counts", [((True, True, False), True), ((True, False, True), False),
                                          ((False, False, False), False)], ids=["his", "forwarded", "unreadable"])
async def test_a_matrix_clip_without_a_usable_timestamp(tmp_path, monkeypatch, x, trust, counts, parked):
    """No record, so the mark is read from the SDK event (``_trust``, stubbed as above)."""
    monkeypatch.setattr(x.evidence, "_trust", lambda event, pending: trust)
    a = x._group_adapter() if parked else x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    voice = x.event(msgtype="m.audio", body="clip.ogg", url="mxc://example.org/v", **{"org.matrix.msc3245.voice": {}})
    voice.timestamp = None
    await a._on_room_message(voice)
    if parked:
        mention = x.event(body=x.BOT, **{"m.mentions": {"user_ids": [x.BOT]}})
        mention.event_id = "$mention"
        await a._on_room_message(mention)
    event = _got(a)
    assert event.media_urls and inbound_record.KEY not in event.metadata
    await _check(tmp_path, monkeypatch, event, counts, said=ASK)


# 3. d74efe220de2
@pytest.mark.asyncio
@pytest.mark.parametrize("typed,spoken,counts", [("listen to this", ASK, False), (ASK, "good morning", True)],
                         ids=["the bot's clip asks", "he typed the ask"])
async def test_telegram_voice_sent_through_an_inline_bot(tmp_path, monkeypatch, typed, spoken, counts):
    """The clip is still delivered and transcribed (``_check`` finds the ask in the turn)."""
    from tests.gateway import test_telegram_documents as d
    make = d._make_update

    def update(msg):
        msg.via_bot = SimpleNamespace(id=9) if msg.voice else None
        return make(msg)
    monkeypatch.setattr(d, "_make_update", update)
    event = await _telegram_text_then_voice(typed)
    assert event.media_urls == ["/tmp/own.ogg"]
    await _check(tmp_path, monkeypatch, event, counts, said=spoken)


# 4. 64c886d3ebe5
@pytest.mark.asyncio
@pytest.mark.parametrize("lead", ["/queue @hermes_bot", "/queue @hermes_bot,", "/queue edit 1 @hermes_bot",
                                  "/queue @hermes_bot add", "@hermes_bot /queue", "/queue@hermes_bot", "@hermes_bot"])
@pytest.mark.parametrize("quoted", [True, False], ids=["quote", "asked"])
async def test_a_quote_after_a_command_and_the_bots_address(tmp_path, monkeypatch, lead, quoted):
    from tests.gateway.test_inbound_record import _event
    prompt = f"> {ASK}" if quoted else ASK
    event = _event(text=f"{lead} {prompt}")[1]
    queued = _voice_rig(tmp_path, monkeypatch, None).runner._queued_turn_event(event, prompt, False)
    await _check(tmp_path, monkeypatch, queued, not quoted)


@pytest.mark.parametrize("text", ["@" + "/" * 100_000, "@" + "a/" * 50_000, "@a " * 33_000, "@a" + " " * 100_000 + "x",
                                  "/queue " + "@a " * 33_000, "/queue " + "edit 1 " * 14_000, "no, " * 25_000,
                                  "don't switch" + " it" * 33_000 + " x", "don't switch" + ", " * 50_000 + "x",
                                  "don't" + " " * 100_000 + "x", "don't" + " to that" * 12_500 + " x",
                                  "don't do" + " that one" * 11_000 + " x"],
                         ids=lambda t: t[:14].strip())
def test_a_long_message_is_read_in_linear_time(text):
    started = time.process_time()
    inbound_record.said(text)
    _BARE_DECLINE.match(text)
    assert time.process_time() - started < 1   # quadratic: over 30 s


# 5. db774493af9c
@pytest.mark.asyncio
@pytest.mark.parametrize("msgtype", ["m.audio", "m.file"])
@pytest.mark.parametrize("stamp", [1797550200000, None], ids=["recorded", "no record"])
async def test_a_matrix_caption_whose_record_is_sealed(tmp_path, monkeypatch, x, msgtype, stamp):
    """A clip beside it does not count either: the dropped caption may be what withdrew it."""
    a = x._group_adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    monkeypatch.setattr(x.evidence, "_trust", lambda event, pending: (True, True, False))
    media = x.event(msgtype=msgtype, body=f"{ASK} {x.BOT}{x.VISA}", filename="clip.ogg", url="mxc://example.org/v",
                    **{"m.mentions": {"user_ids": [x.BOT]}})
    media.timestamp = stamp
    await a._on_room_message(media)
    event = _got(a)
    assert stamp is None or inbound_record.display_metadata(event)[inbound_record.KEY]["redacted"]
    assert x.VISA in event.text
    await _check(tmp_path, monkeypatch, event, False, said=ASK)


# 6. ef29668bb732
@pytest.mark.asyncio
@pytest.mark.parametrize("spoken,edit,user,counts", [
    (ASK, "don't switch", "ace", False), (ASK, DECLINE, "ace", False), (ASK, "leave the model alone", "ace", False),
    (ASK, "what is this?", "ace", True), (DECLINE, ASK, "ace", True), (ASK, "don't switch", "bob", True),
], ids=["declined", "declined by name", "left alone", "other text", "asked last", "another person's decline"])
async def test_a_queue_edit_is_a_later_message_than_the_items_voice_note(tmp_path, monkeypatch, spoken, edit, user, counts):
    rig = _voice_rig(tmp_path, monkeypatch, spoken)
    item = _voice()
    rig.runner._session_state(rig.ka).conversation.held_queue = [item]
    by = _typed(f"/queue edit 1 {edit}", user=user)
    await rig.runner._busy_queue_command(by, rig.ka, by.source)
    assert edit in item.text
    await _check(tmp_path, monkeypatch, item, counts, said=spoken)


@pytest.mark.asyncio
@pytest.mark.parametrize("later,counts", [
    *((text, False) for text in (
        "don't switch", "no, do not switch yet.", "/steer don't switch", "/steer @bot don't switch",
        "!queue edit 1 don't switch", "/queue @bot edit 1 don't switch", "/queue edit 1 @bot don't switch",
        "@bot, don't switch", "don't switch, please", "don't switch models", "don't switch to it, please.",
        "don't switch to that", "Don\u2019t switch to this.", "do not change to that yet", "no, don't", "No, please don't!", "don't",
        "don't do that", "no, don't do it", "don't do it yet", "don't switch to that one")),
    ("don't do that thing with the lights", True), ("don't do the lights", True),
    ("don't switch the lights off", True), ("don't switch to it yet, first check the lights", True),
    ("no, don't restart the lights", True), ("don't switch to that lamp", True)])
async def test_a_later_steer_that_only_says_dont_switch(tmp_path, monkeypatch, later, counts):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, ASK)
    _steer(rig, agent, later)
    out = await rig.call(action="set", model=M)
    assert (out.get("status") == "queued") if counts else (_model_refused(out) and rig.nothing_queued()), out


# A batch of his own quick messages (the REAL batcher) asks for nothing, and takes an earlier request back
@pytest.mark.asyncio
@pytest.mark.parametrize("batch,recorded", [
    (("wait", DECLINE), True), (("wait", "don't switch"), True), (("wait", ASK), True), (("wait", DECLINE), False),
], ids=["declined by name", "declined", "asked", "nobody recorded it"])
async def test_a_batched_steer_takes_the_request_back(tmp_path, monkeypatch, batch, recorded):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    _r, agent = _turn(rig, "check the tablets")

    async def steer_batch():
        events = [_typed(text, message_id=f"b{i}") for i, text in enumerate(batch)]
        for event in events:
            event._said = event._said if recorded else None
            rig.adapter._enqueue_text_event(event)
        key = rig.adapter._text_batch_key(events[0])
        merged = rig.adapter._pending_text_batches.pop(key)
        rig.adapter._pending_text_batch_tasks.pop(key).cancel()
        assert merged.inbound_merged and all(text in merged.text for text in batch)
        assert rig.runner._try_agent_verb(agent, "steer", merged.text, rig.ka, event=merged) and agent._drain_pending_steer()
    await steer_batch()
    assert _model_refused(await rig.call(action="set", model=M))   # never a request
    _steer(rig, agent, ASK)
    await steer_batch()
    out = await rig.call(action="set", model=M)
    assert _model_refused(out) and rig.nothing_queued(), out
    _steer(rig, agent, ASK)      # asked again: it counts
    assert (await rig.call(action="set", model=M)).get("status") == "queued"


@pytest.mark.asyncio
async def test_a_decline_batched_with_a_voice_clip_takes_the_request_back(tmp_path, monkeypatch):
    rig = _voice_rig(tmp_path, monkeypatch, "good morning")
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, ASK)
    event = _typed("don't switch")
    merge_pending_message_event({rig.ka: event}, rig.ka, _voice(), merge_text=True)
    assert event.inbound_merged and event.media_urls
    await _voice_steer(rig, agent, event)
    out = await rig.call(action="set", model=M)
    assert _model_refused(out) and rig.nothing_queued(), out


# 7. caae18cb58af, ruled by-design: ``>>>`` quotes to the end of the message on every platform, also in a code block
FENCED = "```py\n>>> import x\n```\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["discord", "telegram", "matrix"])
@pytest.mark.parametrize("text", [
    f"use `` ``` `` here\n>>> bob: ```x```\n{ASK}", f"{FENCED}{ASK}", f">>> import x\n{ASK}", f"> {ASK}\nwhat is this?",
], ids=["backticks before a quote", "fence", "quote", "one-mark line"])
async def test_a_block_quote_runs_to_the_end_of_the_message(tmp_path, monkeypatch, x, where, text):
    if where == "discord":
        event = _typed(text)
    elif where == "telegram":
        from tests.gateway.test_inbound_record import _event
        event = _event(text=text)[1]
    else:
        a = x.adapter()
        await a._on_room_message(x.event(body=text))
        event = _got(a)
    await _check(tmp_path, monkeypatch, event, False)
