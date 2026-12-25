"""The seven cases PR 1356 left open, where session_model consent read the wrong words (t_c358d1f3).

Same method as test_recorded_words: the REAL adapter's event opens a turn in which the "model" calls the REAL tool.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import inbound_record
from tests.gateway.session_model.test_recorded_words import ASK, M, _check, _got, _source, _telegram_text_then_voice
from tests.tools.test_session_model_mid_turn_steer import _model_refused, _steer, _turn, _typed, _voice, _voice_rig
from tests.tools.test_session_model_speed import _not_a_kanban_worker  # noqa: F401

DECLINE = f"don't switch to {M}"


@pytest.fixture
def x(monkeypatch):
    from tests.gateway import test_matrix_inbound_record as x
    monkeypatch.setattr(x.evidence, "_now", lambda: x.NOW)
    return x


# 1. dcf37c4c5457
@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True], ids=["text", "caption"])
@pytest.mark.parametrize("quoted,body,own,counts", [
    (f"hello<br>{ASK}", f"> <@bob:x.org> hello\n{ASK}\n\nwhat?", "what?", False),
    (f"<p>hello</p><p>{ASK}</p>", f"> <@bob:x.org> hello\n\n{ASK}\n\nwhat?", "what?", False),
    (f"hello<br>{ASK}", f"> <@bob:x.org> hello\n{ASK}\n\n{DECLINE}", DECLINE.replace("'", "&#39;"), False),
    (f"hello<br>{ASK}", f"> <@bob:x.org> hello\n> {ASK}\n\n{ASK}", ASK, True),
    ("which one?", f"> <@bob:x.org> which one?\n\n1. {ASK}\n2. see [a](https://a.b)",
     f"<ol><li>{ASK}</li><li>see <a href='https://a.b'>a</a></li></ol>", True),
], ids=["second line unmarked", "blank line in the quote", "his decline repeats the line", "he repeats the line", "markdown"])
async def test_a_matrix_reply_fallback_with_an_unmarked_line(tmp_path, monkeypatch, x, quoted, body, own, counts, caption):
    a = x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    extra = {"msgtype": "m.audio", "filename": "clip.ogg", "url": "mxc://example.org/v"} if caption else {}
    await a._on_room_message(x.event(
        body=body, format="org.matrix.custom.html", **extra, **{"m.relates_to": {"m.in_reply_to": {"event_id": "$q"}}},
        formatted_body=f'<mx-reply><blockquote><a href="u">In reply to</a> bob<br>{quoted}</blockquote></mx-reply>{own}'))
    await _check(tmp_path, monkeypatch, _got(a), counts, said="good morning")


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


# 5. db774493af9c
@pytest.mark.asyncio
@pytest.mark.parametrize("msgtype", ["m.audio", "m.file"])
async def test_a_matrix_caption_whose_record_is_sealed(tmp_path, monkeypatch, x, msgtype):
    """A clip beside it does not count either: the dropped caption may be what withdrew it."""
    a = x._group_adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    await a._on_room_message(x.event(msgtype=msgtype, body=f"{ASK} {x.BOT}{x.VISA}", filename="clip.ogg",
                                     url="mxc://example.org/v", **{"m.mentions": {"user_ids": [x.BOT]}}))
    event = _got(a)
    assert inbound_record.display_metadata(event)[inbound_record.KEY]["redacted"] and x.VISA in event.text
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
@pytest.mark.parametrize("later,counts", [("don't switch", False), ("no, do not switch yet.", False),
                                          ("/steer don't switch", False),
                                          ("don't switch the lights off", True)])
async def test_a_later_steer_that_only_says_dont_switch(tmp_path, monkeypatch, later, counts):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, ASK)
    _steer(rig, agent, later)
    out = await rig.call(action="set", model=M)
    assert (out.get("status") == "queued") if counts else (_model_refused(out) and rig.nothing_queued()), out


# 7. caae18cb58af
FENCED = "```py\n>>> import x\n```\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("where,text,counts", [
    ("discord", f"{FENCED}{ASK}", True), ("telegram", f">>> import x\n{ASK}", True), ("matrix", f">>> import x\n{ASK}", True),
    ("discord", f"look: {FENCED}{ASK}", True), ("discord", f"```\n> {ASK}\n```\nwhat is this?", False),
    ("discord", f">>> import x\n{ASK}", False), ("discord", f"{FENCED}>>> he said\n{ASK}", False),
    ("discord", f">>> {FENCED}{ASK}", False), ("discord", f"> ```\n>>> a\n{ASK}\n```", False),
    ("discord", f"```\n>>> he said\n{ASK}", False), ("telegram", f">>> {ASK}\nwhat is this?", False),
    ("telegram", f"> {ASK}\nwhat is this?", False),
], ids=["fence", "telegram", "matrix", "fence mid-line", "quoted line in a fence", "discord quote", "quote after a fence", "fence in a quote", "fence opened in a quote",
        "fence never closed", "telegram quoted line", "telegram one-mark line"])
async def test_a_request_after_a_python_example(tmp_path, monkeypatch, x, where, text, counts):
    if where == "discord":
        event = _typed(text)
        assert event.source.platform.value == "discord"
    elif where == "telegram":
        from tests.gateway.test_inbound_record import _event
        event = _event(text=text)[1]
    else:
        a = x.adapter()
        await a._on_room_message(x.event(body=text))
        event = _got(a)
    event.source = _source("901")
    await _check(tmp_path, monkeypatch, event, counts)
