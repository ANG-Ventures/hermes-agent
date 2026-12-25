"""session_model consent reads only the words the gateway recorded at intake (t_21e40b88).

Each case takes the event the REAL adapter or gateway constructor hands on and opens a turn with it, in which the
"model" calls the REAL tool. Discord, Telegram and Matrix record what a person typed. Every other adapter, every
gateway-built event and everybody else's words must refuse: nothing reads the assembled turn text instead.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import inbound_record
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from tests.gateway import test_discord_producer_matrix as producer
from tests.tools.test_session_model_mid_turn_steer import _forward, _model_refused, _open, _turn, _typed, _voice_rig
from tests.tools.test_session_model_speed import _not_a_kanban_worker, _source
from tests.waiting import async_wait_until

lane = producer.lane   # the fixture, bound here so a parameter of that name shadows no import
M = "gpt-6-astra"
ASK = f"Switch to {M}"


def _cap(a):
    a.handle_message = AsyncMock()
    return a


def _got(a):
    return a.handle_message.await_args.args[0]


def _slack_adapter():
    from plugins.platforms.slack.adapter import SlackAdapter
    a = SlackAdapter(PlatformConfig(enabled=True, token="***"))
    a._app = MagicMock()
    a._app.client = AsyncMock()
    a._app.client.users_info = AsyncMock(return_value={"user": {"is_bot": False, "profile": {"display_name": "T"}, "real_name": "T"}})
    a._app.client.conversations_replies = AsyncMock(return_value={"ok": True, "messages": []})
    a._bot_user_id, a._running = "U_BOT", True
    return _cap(a)


async def slack(mp, tmp, foreign):
    from tests.gateway.test_slack_forwarded_messages import _event, _share
    a = _slack_adapter()
    share = _share(text=ASK, fallback=ASK, message_blocks=[])
    await a._handle_slack_message(_event("<@U_BOT> " + ("look into this" if foreign else ASK), [share] if foreign else []))
    return _got(a)


async def slack_quote_block(mp, tmp, foreign):
    from tests.gateway.test_slack_forwarded_messages import _event, _rich, _text
    a = _slack_adapter()
    await a._handle_slack_message(_event("<@U_BOT> look into this", [], blocks=[
        _rich({"type": "rich_text_quote", "elements": [_text(ASK)]})]))
    return _got(a)


async def whatsapp(mp, tmp, foreign):
    from tests.gateway.test_whatsapp_from_owner import _dm_payload, _make_adapter
    mp.setenv("WHATSAPP_ALLOW_ALL_USERS", "true")
    kw = {"body": ASK}
    if foreign:   # a shared contact card whose name is the ask
        kw.update(mediaType="contact", nativeType="contact")
    return await _make_adapter()._build_message_event(_dm_payload(**kw))


async def whatsapp_cloud(mp, tmp, foreign):
    from tests.gateway.test_whatsapp_cloud import _make_adapter
    mp.setenv("WHATSAPP_CLOUD_ALLOW_ALL_USERS", "true")
    raw = {"from": "1555", "id": "wamid.1", "timestamp": "0", "type": "text", "text": {"body": ASK}}
    if foreign:   # Meta's own forwarded flag
        raw["context"] = {"forwarded": True}
    a = _make_adapter()
    a._should_process_message = lambda data: True
    return await a._build_message_event_from_cloud(raw, {"1555": "U"}, {"phone_number_id": "1"})


async def email(mp, tmp, foreign):
    for k, v in {"EMAIL_ADDRESS": "hermes@test.com", "EMAIL_PASSWORD": "x", "EMAIL_IMAP_HOST": "i", "EMAIL_SMTP_HOST": "s",
                 "EMAIL_ALLOW_ALL_USERS": "true"}.items():
        mp.setenv(k, v)
    from plugins.platforms.email.adapter import EmailAdapter
    a = _cap(EmailAdapter(PlatformConfig(enabled=True)))
    body = f"what do you think?\n\nOn Tue, Bob <bob@x.com> wrote:\n> {ASK}" if foreign else ASK
    await a._dispatch_message({"uid": b"1", "sender_addr": "user@test.com", "sender_name": "U", "subject": "Re: hi",
                               "message_id": "<m1>", "in_reply_to": "", "body": body, "attachments": [], "date": "",
                               "sender_authenticated": True})
    return _got(a)


async def line(mp, tmp, foreign):
    from tests.gateway.test_line_plugin import LineAdapter
    a = _cap(LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": "t", "channel_secret": "s"})))
    msg = {"type": "location", "id": "1", "title": ASK, "address": "x"} if foreign else {"type": "text", "id": "1", "text": ASK}
    await a._handle_message_event({"type": "message", "replyToken": "r", "source": {"type": "user", "userId": "U1"}, "message": msg})
    return _got(a)


async def signal(mp, tmp, foreign):
    from tests.gateway.test_signal import _make_dm_envelope, _make_signal_adapter
    a = _cap(_make_signal_adapter(mp))
    await a._handle_envelope(_make_dm_envelope("+15550000001", [], ASK))
    return _got(a)


async def mattermost(mp, tmp, foreign):
    from tests.gateway.test_mattermost import _make_adapter
    a = _cap(_make_adapter())
    a._bot_user_id, a._bot_username = "b", "hermes-bot"
    await a._handle_ws_event({"event": "posted", "data": {"channel_type": "D", "sender_name": "@a", "post": json.dumps(
        {"id": "p", "user_id": "u", "channel_id": "c", "message": ASK})}})
    return _got(a)


async def google_chat(mp, tmp, foreign):
    from tests.gateway import test_google_chat as g
    from plugins.platforms.google_chat.adapter import _ThreadCountStore
    a = g.GoogleChatAdapter(g._base_config())
    a._thread_count_store = _ThreadCountStore(tmp / "c.json")
    env = g._make_chat_envelope(ASK)["chat"]["messagePayload"]
    return await a._build_message_event(env["message"], env)


async def teams(mp, tmp, foreign):
    from tests.gateway.test_teams import TestTeamsAttachmentClassification as T
    t = T()
    a = t._make_adapter()
    await a._on_message(t._make_ctx(t._make_activity([], text=ASK)))
    return _got(a)


async def irc(mp, tmp, foreign):
    from tests.gateway.test_irc_adapter import IRCAdapter
    a = _cap(IRCAdapter(PlatformConfig(enabled=True, extra={"server": "l", "nickname": "b", "channel": "#x"})))
    a._message_handler = AsyncMock()
    await a._dispatch_message(ASK, "nick", "dm", "nick", "nick")
    return _got(a)


async def ntfy(mp, tmp, foreign):
    from tests.gateway.test_ntfy_plugin import NtfyAdapter
    a = _cap(NtfyAdapter(PlatformConfig(enabled=True, extra={"topic": "t"})))
    await a._on_message({"id": "e", "event": "message", "topic": "t", "message": ASK, "time": 1700000000})
    return _got(a)


async def sms(mp, tmp, foreign):
    from tests.gateway.test_sms import TestWebhookSignatureEnforcement as T
    from urllib.parse import urlencode
    mp.setenv("SMS_INSECURE_NO_SIGNATURE", "true")
    t = T()
    a = _cap(t._make_adapter())
    await a._handle_webhook(t._mock_request(urlencode({"From": "+15551234567", "To": "+15550001111", "Body": ASK, "MessageSid": "S"}).encode()))
    await async_wait_until(lambda: a.handle_message.await_args, timeout=10, what="the adapter's dispatch")
    return _got(a)


async def simplex(mp, tmp, foreign):
    from plugins.platforms.simplex.adapter import SimplexAdapter
    from tests.gateway.test_simplex_inbound_files import _chat_item
    a = SimplexAdapter(PlatformConfig(enabled=True, extra={"ws_url": "ws://127.0.0.1:1"}))
    got = []
    a._enqueue_text_event = got.append
    item = _chat_item(4, file_id=1, file_name="x", msg_type="text", text=ASK)
    item["chatItem"].pop("file")
    await a._handle_chat_item(item)
    return got[0]


async def bluebubbles(mp, tmp, foreign):
    from tests.gateway.test_bluebubbles_plugin import _FakeBlueBubblesRequest, _make_adapter
    a = _cap(_make_adapter(mp, send_read_receipts=False))
    await a._handle_webhook(_FakeBlueBubblesRequest({"type": "new-message", "data": {
        "guid": "m", "text": ASK, "handle": {"address": "+15550000100"}, "isFromMe": False, "chats": [{"guid": "iMessage;-;x"}]}}))
    await async_wait_until(lambda: a.handle_message.await_args, timeout=10, what="the adapter's dispatch")
    return _got(a)


async def buzz(mp, tmp, foreign):
    from tests.gateway import test_buzz_adapter as b
    a = _cap(b._make_adapter())
    a._message_handler, a.send_reaction = AsyncMock(), AsyncMock()
    await a._dispatch_message(text=ASK, chat_id="c", chat_type="dm", user_id="u", user_name="u", message_id="m" * 12, created_at=1000)
    return _got(a)


async def photon(mp, tmp, foreign):
    from tests.plugins.platforms.photon.test_inbound import _capture, _dm_event, _make_adapter
    a = _make_adapter(mp)
    got = _capture(a, mp)
    e = _dm_event(ASK)
    if foreign:   # a shared link: its page title is the ask
        e["content"] = {"type": "richlink", "url": "https://x.com/a", "title": ASK, "summary": ""}
    await a._dispatch_inbound(e)
    return got[0]


async def a2a(mp, tmp, foreign):
    from plugins.platforms.a2a import security
    a = SimpleNamespace(platform=Platform("a2a"))
    return MessageEvent(text=security.wrap_inbound("peer", ASK), source=_other(a.platform), message_id="t")


def _other(platform):
    from gateway.session import SessionSource
    return SessionSource(platform=platform, chat_id="901", chat_type="dm", user_id="ace")


async def relay(mp, tmp, foreign):
    from gateway.relay.ws_transport import _event_from_wire
    return _event_from_wire({"text": ASK, "message_type": "text", "message_id": "m", "forwarded": foreign,
                             "source": {"platform": "discord", "chat_id": "c", "chat_type": "dm", "user_id": "ace"}})


async def telegram(mp, tmp, foreign):
    from tests.gateway.test_inbound_record import _event
    return _event(text=ASK, **({"forward_origin": SimpleNamespace(type="user")} if foreign else {}))[1]


async def telegram_big_file(mp, tmp, foreign):
    from tests.gateway import test_telegram_documents as d
    a = _cap(d.TelegramAdapter(PlatformConfig(enabled=True, token="t")))
    a._is_callback_user_authorized = lambda user_id, **_k: True
    msg = d._make_message(document=d._make_document(file_name=f"{ASK} plan.zip", mime_type="application/zip", file_size=10**10), caption="look")
    msg.forward_origin = msg.forward_date = msg.forward_from = msg.forward_from_chat = msg.is_automatic_forward = None
    await a._handle_media_message(d._make_update(msg), MagicMock())
    return _got(a)


async def matrix(mp, tmp, foreign):
    from tests.gateway import test_matrix_inbound_record as x
    mp.setattr(x.evidence, "_now", lambda: x.NOW)
    a = x.adapter()
    await a._on_room_message(x.event(body=ASK, **({"m.forwarded": True} if foreign else {})))
    return _got(a)


async def matrix_quote_block(mp, tmp, foreign):
    from tests.gateway import test_matrix_inbound_record as x
    mp.setattr(x.evidence, "_now", lambda: x.NOW)
    a = x.adapter()
    await a._on_room_message(x.event(body=f"> {ASK}\n\nwhat is this?"))
    return _got(a)


async def telegram_quote_block(mp, tmp, foreign):
    from tests.gateway.test_inbound_record import _event
    return _event(text=f"{ASK}\nwhat is this?", entities=[SimpleNamespace(type="blockquote", offset=0, length=len(ASK))])[1]


async def telegram_inline_bot(mp, tmp, foreign):
    from tests.gateway.test_inbound_record import _event
    return _event(text=ASK, via_bot=SimpleNamespace(id=9))[1]


RECORDED = [telegram, matrix]   # and Discord, below
UNRECORDED = [slack, whatsapp, whatsapp_cloud, email, line, signal, mattermost, google_chat, teams, irc, ntfy, sms,
              simplex, bluebubbles, buzz, photon, a2a, relay]
FOREIGN = [slack, slack_quote_block, whatsapp, whatsapp_cloud, email, line, photon, telegram, telegram_big_file,
           telegram_quote_block, telegram_inline_bot, matrix, matrix_quote_block]


async def _check(tmp_path, mp, event, counts, said=None):
    assert M in event.text or said, event.text   # else the case proves nothing
    rig = _voice_rig(tmp_path, mp, said)
    event.source = _source("901")   # the tool rig's own chat; the event's words are untouched
    out, seen = await _open(rig, event, model=M)
    assert M in seen, seen
    if counts:
        assert out.get("status") == "queued", (out, seen)
    else:
        assert _model_refused(out) and "type /model" in out["error"] and rig.nothing_queued(), (out, seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("build,foreign", [(b, False) for b in RECORDED + UNRECORDED] + [(b, True) for b in FOREIGN],
                         ids=lambda v: getattr(v, "__name__", str(v)))
async def test_adapter(tmp_path, monkeypatch, build, foreign):
    await _check(tmp_path, monkeypatch, await build(monkeypatch, tmp_path, foreign), build in RECORDED and not foreign)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["typed", "forward", "quote block", "slash", "ask button"])
async def test_discord(lane, tmp_path, monkeypatch, how):
    from datetime import datetime
    _r, adapter, channel, _s, _h, received = lane
    author = SimpleNamespace(id=456, name="u", display_name="u", bot=False)
    if how == "slash":
        adapter._check_slash_authorization = AsyncMock(return_value=True)
        adapter._defer_unless_expired = AsyncMock(return_value=False)
        _cap(adapter)
        await adapter._run_simple_slash(SimpleNamespace(channel=channel, channel_id=123, user=author), ASK)
        event = _got(adapter)
    elif how == "ask button":   # ask_buttons.py: the question and the choice are the bot's own words
        event = adapter._build_slash_event(SimpleNamespace(channel=channel, channel_id=123, user=author), f"> which?\n\n{ASK}")
    else:
        fwd = [SimpleNamespace(content=ASK, attachments=[])] if how == "forward" else []
        assert await adapter._handle_message(SimpleNamespace(
            channel=channel, content="" if fwd else f"> {ASK}\nwhat is this?" if how == "quote block" else ASK, author=author, guild=None, id=789, attachments=[], message_snapshots=fwd,
            mentions=[], reference=None, created_at=datetime.now(), type=None))
        event = received[0]
    await _check(tmp_path, monkeypatch, event, how in ("typed", "slash"))


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["carry_over", "steer_fallback", "retry", "heartbeat", "goal_resume", "goal_kickoff",
                                 "queue_forward", "leftover_drain", "merged_other", "merged_decline"])
async def test_constructor(tmp_path, monkeypatch, how):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    r = rig.runner
    src = _source("901")
    if how == "carry_over":   # a forwarded steer, unread, agent evicted
        _turn(rig, "check")
        monkeypatch.setattr(r, "_pinned_channel_inputs", lambda k, p, s, internal: (None, s), raising=False)
        event = r._carry_over_event(rig.ka, src, ASK)
    elif how == "steer_fallback":
        fwd = _forward("/steer " + ASK)
        queued = []
        monkeypatch.setattr(r, "_enqueue_fifo", lambda k, e, a: queued.append(e), raising=False)
        monkeypatch.setattr(r, "_peek_session_state", lambda k: None, raising=False)
        await r._busy_steer_command(fwd, rig.ka, src)
        event = queued[0]
    elif how == "retry":
        entry = SimpleNamespace(session_id="s1", last_prompt_tokens=0)
        r._async_session_store = SimpleNamespace(
            _store=r.session_store, get_or_create_session=AsyncMock(return_value=entry), rewrite_transcript=AsyncMock(return_value=True),
            load_transcript=AsyncMock(return_value=[{"role": "user", "content": ASK}, {"role": "assistant", "content": "refused"}]))
        r._retry_owned_store = lambda *a: None
        r._retry_readmission_reply = lambda *a: None
        r._record_model_friction = lambda *a: None
        r._handle_message = AsyncMock()
        said = await r._handle_retry_command(MessageEvent(text="/retry", source=src, _said=inbound_record.said("/retry")))
        assert r._handle_message.await_args, said
        event = r._handle_message.await_args.args[0]
    elif how == "heartbeat":
        event = r._synthetic_prompt_event(src, ASK, internal=False, wake_kind="heartbeat")
    elif how.startswith("goal"):
        queued = []
        monkeypatch.setattr(r, "_adapter_and_key_for", lambda e: (rig.adapter, rig.ka), raising=False)
        monkeypatch.setattr(r, "_enqueue_fifo", lambda k, e, a: queued.append(e), raising=False)
        r._enqueue_goal_turn(MessageEvent(text="/goal resume", source=src), ASK, label="x", kickoff=how == "goal_kickoff")
        event = queued[0]
    elif how == "queue_forward":
        fwd = _forward("/queue " + ASK)
        event = r._queued_turn_event(fwd, ASK, False)
    elif how == "leftover_drain":   # the drain spools (text, no event); the boot replay builds an event from text + source
        event = MessageEvent(text=ASK, source=src)
    else:
        from gateway.platforms.base import merge_pending_message_event
        first, second = ("look", ASK) if how == "merged_other" else (ASK, "leave the model unchanged")
        event = _typed(first)
        other = _typed(second, user="bob" if how == "merged_other" else "ace", message_id="2")
        merge_pending_message_event({"k": event}, "k", other, merge_text=True)
    await _check(tmp_path, monkeypatch, event, False)


@pytest.mark.asyncio
async def test_auto_skill(tmp_path, monkeypatch):
    """The skill text a new session prepends to event.text, beside the words he typed."""
    event = _typed("hello")
    event.text = f"[skill loaded]\nuse {M} for this\n\nhello"
    await _check(tmp_path, monkeypatch, event, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [_forward(ASK), _typed(ASK)], ids=["forward", "typed"])
async def test_durable_queue_text(tmp_path, monkeypatch, before):
    """``gateway.chat_queue_in_process: false``: the envelope does not carry the record, so its turn refuses."""
    from tests.tools.test_session_model_mid_turn_steer import _durable_queue
    await _check(tmp_path, monkeypatch, _durable_queue(before), False)


@pytest.mark.parametrize("forwarded", [False, True])
def test_a_queue_edit_never_turns_an_unrecorded_event_into_consent(forwarded):
    event = MessageEvent(text="look", source=_source("901"), _said=() if forwarded else None)
    event._said = inbound_record.retyped(event, _typed(ASK))
    assert inbound_record.sender_words(event) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["busy", "idle"])
@pytest.mark.parametrize("edit,counts", [
    (_typed(f"/queue edit 1 {ASK}"), True), (_forward(f"/queue edit 1 {ASK}"), False),
    (MessageEvent(text=f"/queue edit 1 {ASK}", source=_source("901")), False),
    (_typed(f"/queue edit 1 {ASK}", user="bob"), False), (_typed(f"/queue edit 1 > {ASK}"), False),
], ids=["his own", "a forward", "unrecorded", "another person", "a quote"])
async def test_a_queue_edit_counts_only_as_its_own_senders_words(tmp_path, monkeypatch, path, edit, counts):
    rig = _voice_rig(tmp_path, monkeypatch, None)
    r, item = rig.runner, _typed("look into this")
    r._session_state(rig.ka).conversation.held_queue = [item]
    await (r._busy_queue_command if path == "busy" else lambda e, k, src: r._hm_cmd_queue(e, src, k))(edit, rig.ka, edit.source)
    assert ASK in item.text
    await _check(tmp_path, monkeypatch, item, counts)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,counts", [(ASK, True), (f"> {ASK}\nwhat is this?", False), (f"> which one?\n{ASK}", True)],
                         ids=["asked", "quote first", "quote then asked"])
async def test_a_quote_that_opens_a_discord_slash_queue_prompt(lane, tmp_path, monkeypatch, prompt, counts):
    _r, adapter, channel, _s, _h, _received = lane
    adapter._check_slash_authorization = AsyncMock(return_value=True)
    adapter._defer_unless_expired = AsyncMock(return_value=False)
    _cap(adapter)
    slash = adapter._slash_proxy("queue", (("prompt", str, "", "x", None),), "/queue {prompt}", None)
    slash = getattr(slash, "callback", slash)
    user = SimpleNamespace(id=456, name="u", display_name="u", bot=False)
    await slash(SimpleNamespace(channel=channel, channel_id=123, user=user), prompt=prompt)
    event = _got(adapter)
    queued = _voice_rig(tmp_path, monkeypatch, None).runner._queued_turn_event(event, event.get_command_args(), False)
    await _check(tmp_path, monkeypatch, queued, counts)


@pytest.mark.asyncio
@pytest.mark.parametrize("stamped", [True, False], ids=["recorded", "no record"])
async def test_a_matrix_message_whose_record_was_sealed_is_a_decline(tmp_path, monkeypatch, stamped):
    """Mention stripping exposed a card number: the record dropped his words, so consent does not keep them either.
    They may have taken an earlier request back (t_c358d1f3)."""
    from tests.gateway import test_matrix_inbound_record as x
    monkeypatch.setattr(x.evidence, "_now", lambda: x.NOW)
    a = x._group_adapter()
    sent = x.event(body=f"{ASK} {x.BOT}{x.VISA}", **{"m.mentions": {"user_ids": [x.BOT]}})
    sent.timestamp = sent.timestamp if stamped else None
    await a._on_room_message(sent)
    event = _got(a)
    assert x.VISA in event.text
    assert event.metadata[inbound_record.KEY]["redacted"] if stamped else inbound_record.KEY not in event.metadata
    assert inbound_record.sender_words(event) == ("don't switch",)
    await _check(tmp_path, monkeypatch, event, False)


_HTML_QUOTES = [
    (f"| {ASK}\nwhat does he mean?", f"<blockquote>{ASK}<br/></blockquote>what does he mean?", False),
    (f"> hello all\n{ASK}\n\nwhat?", f"<BLOCKQUOTE type=x><p>hello all<br>{ASK}</p></BLOCKQUOTE><p>what?</p>", False),
    (f"| hello all\n{ASK}", f"<blockquote>hello all</blockquote>{ASK}", False),   # his own ask beside a quote: a known refusal
    (f"> <@bob:x.org> hello\n\n{ASK}", f"<mx-reply><blockquote>hello</blockquote></mx-reply>{ASK}", False),   # the same, in a reply
    (ASK, f"<strong>{ASK}</strong>", True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True], ids=["text", "caption"])
@pytest.mark.parametrize("body,html,counts", _HTML_QUOTES,
                         ids=["pipe lines", "second line unmarked", "quote and his ask", "plain reply", "bold"])
async def test_a_matrix_quote_that_only_the_html_marks(tmp_path, monkeypatch, body, html, counts, caption):
    from tests.gateway import test_matrix_inbound_record as x
    monkeypatch.setattr(x.evidence, "_now", lambda: x.NOW)
    a = x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    extra = {"m.relates_to": {"m.in_reply_to": {"event_id": "$q"}}} if "mx-reply" in html else {}
    if caption:
        extra.update(msgtype="m.audio", filename="clip.ogg", url="mxc://example.org/v")
    a._fetch_reply_context = AsyncMock(return_value=("hello", "@bob:x.org"))
    await a._on_room_message(x.event(body=body, format="org.matrix.custom.html", formatted_body=html, **extra))
    await _check(tmp_path, monkeypatch, _got(a), counts, said="good morning")


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["telegram", "matrix", "discord"])
async def test_a_failure_while_recording_costs_the_consent_not_the_message(lane, tmp_path, monkeypatch, caplog, where):
    def broken(*_a, **_k):
        raise RuntimeError(f"cannot read {ASK}")
    with monkeypatch.context() as m:
        m.setattr(inbound_record, "said", broken)
        if where == "discord":
            from datetime import datetime
            _r, adapter, channel, _s, _h, received = lane
            assert await adapter._handle_message(SimpleNamespace(
                channel=channel, content=ASK, author=SimpleNamespace(id=456, name="u", display_name="u", bot=False), guild=None,
                id=789, attachments=[], message_snapshots=[], mentions=[], reference=None, created_at=datetime.now(), type=None))
            event = received[0]
        else:
            event = await (telegram if where == "telegram" else matrix)(m, tmp_path, False)
    warned = [r.getMessage() for r in caplog.records if "words not recorded" in r.getMessage()]
    assert len(warned) == 1 and M not in warned[0], warned
    await _check(tmp_path, monkeypatch, event, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,entity", [
    (ASK, {"offset": None, "length": 3}), (ASK, {}), (ASK, {"offset": "0", "length": 3}), ("\ud83d " + ASK, None),
], ids=["offset None", "no offset", "string offset", "lone surrogate"])
async def test_a_telegram_message_whose_words_cannot_be_read_is_still_handed_on(text, entity):
    from tests.gateway.test_inbound_record import _event
    event = _event(text=text, entities=[] if entity is None else [SimpleNamespace(type="blockquote", **entity)])[1]
    assert event.text == text and inbound_record.sender_words(event) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocks,counts", [
    ([{"type": "paragraph", "text": ["Switch to ", {"type": "bold", "text": M}]}], True),
    ([{"type": "paragraph", "text": ["see ", {"type": "url", "text": "docs", "url": f"https://x.com/switch to {M}"}]}], False),
    *[([{"type": kind, "blocks": [{"type": "paragraph", "text": ASK}]}, {"type": "paragraph", "text": "what is this?"}], False)
      for kind in ("blockquote", "expandable_blockquote")],
    ([{"type": "pullquote", "text": ASK}, {"type": "paragraph", "text": "what is this?"}], False),
    ([{"type": "list", "items": [{"label": "1.", "blocks": [{"type": "blockquote", "blocks": [{"type": "paragraph", "text": ASK}]}]}]}], False),
], ids=["typed", "hidden url", "blockquote", "expandable", "pullquote", "quote in a list"])
async def test_telegram_text_that_arrives_only_as_rich_blocks(tmp_path, monkeypatch, blocks, counts):
    from tests.gateway.test_inbound_record import _event
    event = _event(text=None, api_kwargs={"rich_message": {"blocks": blocks}})[1]
    await _check(tmp_path, monkeypatch, event, counts)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["discord", "telegram", "matrix"])
async def test_a_message_typed_in_the_web_ui_into_a_chat_session_is_refused(tmp_path, monkeypatch, where):
    """A stated choice (ruling 2 on t_21e40b88), not a gap: ``session.submit`` records nobody's words, as for
    api_server turns. The refusal names ``/model``, which works there (the next test)."""
    event = (await _submit(tmp_path, monkeypatch, where, ASK))[0]
    assert event.source.platform.value == where and not event.internal
    (tmp_path / "rig").mkdir()
    await _check(tmp_path / "rig", monkeypatch, event, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["discord", "telegram", "matrix"])
async def test_typed_model_command_in_the_web_ui_reaches_the_model_handler(tmp_path, monkeypatch, where):
    ran = await _submit(tmp_path, monkeypatch, where, f"/model {M} --session", handler="_handle_model_command")
    assert [e.text for e in ran] == [f"/model {M} --session"]


async def _submit(tmp_path, mp, where, text, handler="_handle_message"):
    """The events *handler* got from a viewer's ``session.submit`` of *text* into an existing *where* session."""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import LiveSession, initialize_session_authority
    from gateway.session_contract import SessionActor, SessionRef, Submission
    from tests.fixtures.storage_seed import seed_session
    mp.setenv("HERMES_HOME", str(tmp_path))
    mp.setenv(f"{where.upper()}_ALLOW_ALL_USERS", "true")
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    seen = []

    async def answer(event):
        seen.append(event)
        return "ok"

    mp.setattr(runner, handler, answer)
    try:
        caps = frozenset({"session:create", "session:submit", "session:read", "session:operator", "session:control"})
        source = _other(Platform(where))
        seed_session(authority.persistence, "chat1", where)
        authority.sessions["chat1"] = LiveSession(source, runner._session_key_for_source(source))
        await authority.submit(SessionActor("web-user", "default", caps, "viewer"),
                               Submission("typed", SessionRef("default", "chat1"), {"text": text}, "queue"))
        await async_wait_until(lambda: seen, timeout=15, what="the submitted turn")
    finally:
        runner.session_store.close_all_db_handles()
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("typed,forwarded,spoken,counts", [
    (ASK, None, "good morning", True), ("listen to this", None, f"don't use {M}", False),
    (ASK, "voice", "good morning", True), ("listen to this", "voice", ASK, False),
    ("look at this", "text", ASK, True), (ASK, "text", "good morning", False), (ASK, "both", ASK, False),
], ids=["asked", "not asked", "asked, forwarded clip", "clip forwarded", "forward then his voice", "text forwarded", "both forwarded"])
async def test_telegram_text_then_at_once_a_voice_note(tmp_path, monkeypatch, typed, forwarded, spoken, counts):
    """The voice note absorbs the text still in the batcher. Each message counts on its own: one that he forwarded
    adds no words and takes none away."""
    event = await _telegram_text_then_voice(typed, forwarded)
    await _check(tmp_path, monkeypatch, event, counts, said=spoken)


@pytest.mark.asyncio
@pytest.mark.parametrize("drained", [True, False], ids=["read this turn", "left over"])
@pytest.mark.parametrize("typed,spoken,counts", [
    (ASK, f"don't switch to {M}", False), (ASK, f"on second thought, please don't switch to {M}", False),
    (ASK, "leave the model unchanged", False), (ASK, "good morning", True), (f"don't switch to {M}", ASK, True),
], ids=["declined by name", "declined by name later on", "declined", "asked", "asked last"])
async def test_a_telegram_text_and_voice_pair_steered_in_stays_two_messages(tmp_path, monkeypatch, typed, spoken, counts, drained):
    """The pair is one steer, but the later of the two messages decides, as it does when the pair opens a turn."""
    from gateway.run_busy import leftover_steer_display_metadata
    event = await _telegram_text_then_voice(typed)
    event.source = _source("901")
    rig = _voice_rig(tmp_path, monkeypatch, spoken)
    _r, agent = _turn(rig, "check the tablets")
    rig.runner._session_state(rig.ka).turn.agent = agent
    assert await rig.runner._steer_busy_followup(event, rig.ka, agent) == "steered"
    text = agent._drain_pending_steer()
    assert typed in text and spoken in text
    if drained:
        out = await rig.call(action="set", model=M)
    else:
        opener = rig.runner._leftover_steer_event(text, leftover_steer_display_metadata(agent, text), event.source, None)
        out, _seen = await _open(rig, opener, model=M)
    assert (out.get("status") == "queued") if counts else (_model_refused(out) and rig.nothing_queued()), out


@pytest.mark.asyncio
async def test_the_refusal_names_the_session_only_model_command(tmp_path, monkeypatch):
    """A bare ``/model NAME`` changes the profile default when ``model.persist_switch_by_default`` is on."""
    out, _seen = await _open(_voice_rig(tmp_path, monkeypatch, None), _forward(ASK), model=M)
    assert _model_refused(out) and "type /model NAME --session" in out["error"], out


async def _telegram_text_then_voice(typed, forwarded=None):
    """The one event the REAL Telegram adapter hands on for a typed text and the voice note sent right after it."""
    from tests.gateway import test_telegram_documents as d
    a = _cap(d.TelegramAdapter(PlatformConfig(enabled=True, token="t")))
    a._is_callback_user_authorized = lambda user_id, **_k: True

    def msg(message_id, text=None, voice=None, fwd=None):
        m = d._make_message()
        m.message_id, m.text, m.voice, m.reply_to_message, m.entities, m.via_bot = message_id, text, voice, None, [], None
        m.forward_origin, m.forward_date, m.forward_from, m.forward_from_chat, m.is_automatic_forward = fwd, None, None, None, None
        return m

    async def clip(_msg, event, *_a):
        event.media_urls, event.media_types = ["/tmp/own.ogg"], ["audio/ogg"]
    a._cache_inbound_av, fwd = clip, SimpleNamespace(type="user")
    a._text_batch_delay_seconds = 5
    await a._handle_text_message(d._make_update(msg(1, typed, fwd=fwd if forwarded in ("text", "both") else None)), MagicMock())
    assert a._pending_text_batches
    voice = msg(2, voice=SimpleNamespace(), fwd=fwd if forwarded in ("voice", "both") else None)
    await a._handle_media_message(d._make_update(voice), MagicMock())
    event = _got(a)
    assert not a._pending_text_batches and typed in event.text
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("msgtype", ["m.audio", "m.file"])
@pytest.mark.parametrize("filename,counts", [(None, False), (f"{ASK}.ogg", False), ("clip.ogg", True)],
                         ids=["body alone", "body is the filename", "caption beside a filename"])
async def test_a_matrix_file_name_with_spaces_is_not_a_caption(tmp_path, monkeypatch, msgtype, filename, counts):
    from tests.gateway import test_matrix_inbound_record as x
    monkeypatch.setattr(x.evidence, "_now", lambda: x.NOW)
    a = x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    await a._on_room_message(x.event(msgtype=msgtype, body=ASK if counts else f"{ASK}.ogg", url="mxc://example.org/v",
                                     **({"filename": filename} if filename else {})))
    await _check(tmp_path, monkeypatch, _got(a), counts, said="good morning")


@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", [False, True])
async def test_a_matrix_voice_parked_for_a_later_mention(tmp_path, monkeypatch, forwarded):
    """The claimed clip carries no record: whether it is a forward is read from its own content."""
    from tests.gateway import test_matrix_inbound_record as x
    a = x.adapter()
    a._download_and_cache_media = AsyncMock(return_value="/tmp/clip.ogg")
    content = {"msgtype": "m.audio", "body": "clip.ogg", "url": "mxc://example.org/v", "org.matrix.msc3245.voice": {},
               **({"m.forwarded": True} if forwarded else {})}
    await a._handle_media_message("!room:example.org", "@alice:example.org", "$v", 0, content, {}, "m.audio", mention_claimed=True)
    event = _got(a)
    assert inbound_record.KEY not in event.metadata
    await _check(tmp_path, monkeypatch, event, not forwarded, said=ASK)
