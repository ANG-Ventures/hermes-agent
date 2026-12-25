"""The cases PR 1356 left open, where session_model consent read the wrong words (t_c358d1f3).

Same method as test_recorded_words: the REAL adapter's event opens a turn in which the "model" calls the REAL tool.
"""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import inbound_record
from tests.gateway.session_model.test_recorded_words import ASK, M, _check, _got, _telegram_text_then_voice
from tests.tools.test_session_model_mid_turn_steer import _model_refused, _steer, _turn, _typed, _voice, _voice_rig
from tests.tools.test_session_model_speed import _not_a_kanban_worker  # noqa: F401
from tools.session_model_tool import _BARE_DECLINE

DECLINE = f"don't switch to {M}"


@pytest.fixture
def x(monkeypatch):
    from tests.gateway import test_matrix_inbound_record as x
    monkeypatch.setattr(x.evidence, "_now", lambda: x.NOW)
    return x


# 1. dcf37c4c5457
FALLBACK = '<mx-reply><blockquote><a href="u">In reply to</a> bob<br>{}</blockquote></mx-reply>'
PILL = '<a href="https://matrix.to/#/@bot:example.org">{}</a>'
Q = "> <@bob:x.org> hello\n\n"


async def _matrix_reply(x, body, html, caption, a=None, **extra):
    a = a or x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    if caption:
        extra.update(msgtype="m.audio", filename="clip.ogg", url="mxc://example.org/v")
    if html is not None:
        extra.update(format="org.matrix.custom.html", formatted_body=html)
    await a._on_room_message(x.event(body=body, **extra, **{"m.relates_to": {"m.in_reply_to": {"event_id": "$q"}}}))
    return _got(a)


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True], ids=["text", "caption"])
@pytest.mark.parametrize("quoted,body,own,counts", [
    (f"hello<br>{ASK}", f"> <@bob:x.org> hello\n{ASK}\n\nwhat?", "what?", False),
    (f"<p>hello</p><p>{ASK}</p>", f"{Q}{ASK}\n\nwhat?", "what?", False),
    (f"hello<br>{ASK}", f"> <@bob:x.org> hello\n{ASK}\n\n{DECLINE}", DECLINE.replace("'", "&#39;"), False),
    (f"hello<br>{ASK}", f"> <@bob:x.org> hello\n> {ASK}\n\n{ASK}", ASK, True),
    ("hello<br>there", f"> <@bob:x.org> hello\nthere\n\nyes.\n{ASK}", f"<p>yes.</p><p><b>Switch</b>  to {M}</p>", True),
    ("hello", f"{Q}1. {ASK}\n2. see [a](https://a.b)", f"<ol><li>{ASK}</li><li>see <a href='https://a.b'>a</a></li></ol>", False),
    ("hello", f"{Q}{ASK}\nno, **don't**", f"{ASK}<br>no, <b>don't</b>", False),
    ("hello", f"{Q}look\n> {ASK}", f"look<hr>&gt; {ASK}", False),
    ("hello", f"{Q}look\n{ASK}", f"look<hr>&gt; {ASK}", False),
    ("hello", f"{Q}look> {ASK}", f"look<hr>&gt; {ASK}", False),
    ("hello", f"{Q}look\n> {ASK}", f"<table><tr><td>look</td></tr><tr><td>&gt; {ASK}</td></tr></table>", False),
    ("hello", f"{Q}look\n{ASK}", f"<table><tr><td>look</td></tr><tr><td>&gt; {ASK}</td></tr></table>", False),
    ("hello", f"{Q}Bot > {ASK}", f"{PILL.format('Bot')} &gt; {ASK}", False),
    ("hello", f"{Q}look\n@bot:example.org > {ASK}", f"look<br>{PILL.format('@bot:example.org')} &gt; {ASK}", False),
    (ASK, f"> <@bob:x.org> {ASK}\n\nsee this", f'<a href="u" title="bob> {ASK}">see this</a>', False),
    (ASK, f"> <@bob:x.org> {ASK}\n\nhello", ASK, False),
    ("hello", f"{Q}>>> bob\n{ASK}", ASK, False),
    ("hello", f"{Q}{ASK}", "", False),
    ("hello", f"{Q}{ASK}", f"<mx-reply>{ASK}</mx-reply>", False),
], ids=["second line unmarked", "blank line in the quote", "his decline repeats the line", "he repeats the line",
        "his lines after an unmarked one", "markdown list", "markdown decline", "rule", "rule, body unmarked",
        "rule, body in one line", "table row", "table row, body unmarked", "named pill", "id pill", "tag attribute",
        "html alone asks", "quote to the end", "html has no words", "second block"])
async def test_a_matrix_reply_fallback_with_an_unmarked_line(tmp_path, monkeypatch, x, quoted, body, own, counts, caption):
    """The HTML after the block can only take lines of the body away, never add one."""
    event = await _matrix_reply(x, body, FALLBACK.format(quoted) + own, caption)
    await _check(tmp_path, monkeypatch, event, counts, said="good morning")


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True], ids=["text", "caption"])
@pytest.mark.parametrize("html", [None, f"<p>hello</p>{ASK}"], ids=["no html", "html without the block"])
async def test_a_matrix_reply_with_a_quote_and_no_block_records_nothing(tmp_path, monkeypatch, x, html, caption):
    event = await _matrix_reply(x, f"> <@bob:x.org> hello\n{ASK}\n\nwhat?", html, caption)
    await _check(tmp_path, monkeypatch, event, False, said="good morning")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["@bot:example.org", "Bot"])
async def test_a_matrix_group_reply_that_addresses_the_bot(tmp_path, monkeypatch, x, name):
    """The adapter strips the bot's id from the turn text; the HTML line is read without it too."""
    a = x._group_adapter()
    a._is_bot_mentioned = lambda *_a: True
    event = await _matrix_reply(x, f"{Q}{name}: {ASK}", f"{FALLBACK.format('hello')}{PILL.format(name)}: {ASK}", False, a)
    await _check(tmp_path, monkeypatch, event, True)


@pytest.mark.asyncio
async def test_a_matrix_clip_whose_caption_cannot_be_read(tmp_path, monkeypatch, x):
    """The unread caption may be what withdrew the clip's request."""
    event = await _matrix_reply(x, f"{Q}no, **don't**", FALLBACK.format("hello") + "no, <b>don't</b>", True,
                                **{"org.matrix.msc3245.voice": {}})
    await _check(tmp_path, monkeypatch, event, False, said=ASK)


@pytest.mark.asyncio
async def test_a_sealed_matrix_reply_stays_empty(tmp_path, monkeypatch, x):
    a, words = x._group_adapter(), f"{ASK} {x.BOT}{x.VISA}"
    a._is_bot_mentioned = lambda *_a: True
    event = await _matrix_reply(x, f"{Q}{words}", FALLBACK.format("hello") + words, False, a)
    assert not any(inbound_record.sender_words(event)) and x.evidence.typed_text(event.raw_message, "") == ""
    await _check(tmp_path, monkeypatch, event, False)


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
                                  "don't switch" + " it" * 33_000 + " x", "don't switch" + ", " * 50_000 + "x"],
                         ids=lambda t: t[:14].strip())
def test_a_long_message_is_read_in_linear_time(text):
    started = time.process_time()
    inbound_record.said(text)
    _BARE_DECLINE.match(text)
    assert time.process_time() - started < 1   # quadratic: over 30 s


@pytest.mark.parametrize("own", ["<" * 100_000, "<p" * 50_000, "\u00a0" * 100_000, "&gt;" * 25_000, "<br>" * 25_000 + "@" * 9],
                         ids=lambda t: t[:4])
def test_a_long_matrix_reply_is_read_in_linear_time(x, own):
    content = {"body": own, "formatted_body": f"{FALLBACK.format('hello')}{own}"}
    started = time.process_time()
    x.evidence.typed_text(content, own, x.adapter()._strip_mention)
    assert time.process_time() - started < 1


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
        "@bot, don't switch", "don't switch, please", "don't switch models", "don't switch to it, please.")),
    ("don't switch the lights off", True), ("don't switch to it yet, first check the lights", True)])
async def test_a_later_steer_that_only_says_dont_switch(tmp_path, monkeypatch, later, counts):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    _r, agent = _turn(rig, "check the tablets")
    _steer(rig, agent, ASK)
    _steer(rig, agent, later)
    out = await rig.call(action="set", model=M)
    assert (out.get("status") == "queued") if counts else (_model_refused(out) and rig.nothing_queued()), out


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
