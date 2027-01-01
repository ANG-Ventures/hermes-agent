"""What a turn for a pool computer is told its sender wrote (card t_d570baa6, Prism c0f777c20c16).

``gateway.fabric_turn`` names a message for the pool computer by the platform's id of it and by its sender's
words, so that the same message delivered again has the same name and does not run twice. Those words must be
the platform's own: the event's text as the turn handler has it has a bound skill put before it on a new
session only, and the text the model is sent differs again. The real turn handler runs here up to the point
where it asks ``run_off_host``."""
import copy
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import fabric_turn, inbound_record
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionEntry, SessionSource
from gateway.session_authority import initialize_session_authority
from gateway.session_envelope import restore_native
from gateway.session_queue_batch import _native_key
from gateway.turn_context import TurnContext
from persistence_assembly import close_stores_under

QUESTION = "Why does my connection pool exhaust after a deployment?"


class _TurnObserved(BaseException):
    """Stop where the turn is handed to ``run_off_host``."""


async def _handed_over(tmp_path, monkeypatch, *, new_session=False, said=False, heard=None, event=None):
    """``run_off_host``'s arguments for one delivery of the message ``m1``, or of *event*."""
    monkeypatch.setattr("agent.skill_commands._load_skill_payload", lambda name, **kw: (
        {"name": name, "content": "# alpha\nFollow alpha procedures.\n"}, tmp_path / name, name))
    monkeypatch.setattr("gateway.run._load_gateway_config", dict)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    source = SessionSource(platform=Platform.DISCORD, chat_id="channel", user_id="user", user_name="Example")
    event = event or MessageEvent(text=QUESTION, source=source, message_id="m1", auto_skill="alpha")
    if said:
        event.record_said(QUESTION)     # as an adapter that notes what the sender typed
    if heard:                           # a voice note with no caption, as the transcription step leaves it
        event.record_said("", ["voice.ogg"])
        inbound_record.heard(event, [{"path": "/cache/voice.ogg", "transcript": heard}])
    entry = SessionEntry(session_id="words-test", session_key="discord:words-test",
                         created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1))
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config, runner.adapters = GatewayConfig(), {}
    runner.hooks = SimpleNamespace(emit=AsyncMock())
    runner._hmwa_resolve_session = AsyncMock(return_value=(source, entry, entry.session_key))
    runner._hmwa_open_session = AsyncMock(return_value=(False, new_session))
    runner._set_session_env = lambda context: {}
    runner._clear_session_env = lambda tokens: None
    runner._pinned_session_context_prompt = lambda *args, **kwargs: ""
    runner._hmwa_acquire_turn_lease = AsyncMock()
    runner._mark_durable_active_turn = AsyncMock()
    runner.session_store = object()
    runner._async_session_store = SimpleNamespace(_store=runner.session_store, load_transcript=AsyncMock(return_value=[]))
    runner._hmwa_run_session_hygiene = AsyncMock(return_value=[])
    runner._hmwa_first_contact_notes = AsyncMock()
    runner._voice_channel_sidecar_note = lambda *args: None
    runner._consume_pending_native_image_paths = lambda key: []
    runner._adapter_for_source = lambda source: None
    runner._bind_adapter_run_generation = lambda *args: None
    runner._session_run_generation[entry.session_key] = 1

    async def propagate_error(exc, *args):
        raise exc
    runner._hmwa_agent_error_reply = propagate_error
    handed = {}

    async def observe(_runner, **turn):
        handed.update(turn)
        raise _TurnObserved
    monkeypatch.setattr("gateway.run_turn.run_off_host", observe)
    runner._run_agent = runner._run_agent_inner
    with pytest.raises(_TurnObserved):
        await runner._handle_message_with_agent(event, source, entry.session_key, 1)
    return handed


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [True, False], ids=["the adapter noted the typed words", "it noted nothing"])
async def test_a_message_delivered_again_to_a_session_that_is_no_longer_new_has_the_same_name(
        tmp_path, monkeypatch, said):
    first = await _handed_over(tmp_path, monkeypatch, new_session=True, said=said)
    again = await _handed_over(tmp_path, monkeypatch, new_session=False, said=said)
    assert "Follow alpha procedures." in first["message"] and "Follow alpha procedures." not in again["message"]
    assert [one.words for turn in (first, again) for one in turn["persist"]["sent"]] == [QUESTION, QUESTION]
    names = [fabric_turn._entry("words-test", turn["message"], turn["inbound_message_id"], turn["persist"])["owner"]
             for turn in (first, again)]
    assert names[0] == names[1]
    edited = {**again["persist"], "sent": (again["persist"]["sent"][0]._replace(words=QUESTION + " (edited)"),)}
    assert fabric_turn._entry("words-test", again["message"], "m1", edited)["owner"] != names[0]


@pytest.mark.asyncio
async def test_a_voice_note_delivered_again_has_the_same_name_whatever_was_heard_in_it(tmp_path, monkeypatch):
    """Prism 1f86b07c69bc: what was heard in a clip is among its sender's words, and hearing the same clip
    again can give other words. The name is of what he typed."""
    first = await _handed_over(tmp_path, monkeypatch, new_session=False, said=False, heard="Buy one ticket")
    again = await _handed_over(tmp_path, monkeypatch, new_session=False, said=False, heard="Buy one ticket.")
    names = [fabric_turn._entry("words-test", turn["message"], turn["inbound_message_id"], turn["persist"])["owner"]
             for turn in (first, again)]
    assert names[0] == names[1]


# ---- card t_a10bd3a7: what names a message whose platform gives it no message id, and an edit on Slack


def _name(turn):
    """The name of a handed-over turn's message, as ``_on_pinned_host`` makes it."""
    return fabric_turn._entry("words-test", turn["message"], turn["inbound_message_id"], turn["persist"])["owner"]


def _names(turn):
    """The ids the pool computer keeps of a handed-over turn."""
    return {part["id"] for delivery in
            fabric_turn._entry("words-test", turn["message"], turn["inbound_message_id"], turn["persist"])["deliveries"]
            for part in delivery["parts"]}


async def _as_follow_up(monkeypatch, event, prepare=None):
    """What ``run_off_host`` is asked for *event* when it waited behind a running turn."""
    from tests.gateway.test_internal_event_pin_wiring import KEY, _make_runner
    from tests.gateway.test_pending_steer_drain import Adapter
    runner, handed = _make_runner(monkeypatch), {}
    runner._run_agent_deliver_first_response = AsyncMock()
    runner._refresh_agent_cache_message_count = AsyncMock()
    runner._persist_prompt_pins = AsyncMock()
    runner._session_key_for_source = lambda _source: KEY

    async def prepared(*, event, **_more):
        if prepare:
            return await prepare(runner, event)
        event.text = f"{event.text}\n\nwhat the gateway read for the model"     # as a transcript or a file is put in
        return event.text
    runner._prepare_profile_scoped_inbound_message_text = prepared

    async def observe(_runner, **turn):
        handed.update(turn)
        return {"final_response": "ok", "messages": []}
    monkeypatch.setattr("gateway.run_turn.run_off_host", observe)
    runner._run_agent = runner._run_agent_inner
    ctx = TurnContext(source=event.source, context_prompt="", session_key=KEY, session_id="words-test",
                      run_generation=1, history=[])
    result = {"final_response": "done", "messages": []}
    adapter = Adapter(PlatformConfig(enabled=True), event.source.platform)
    runner._enqueue_fifo(KEY, event, adapter)
    pending_event, pending = await runner._run_agent_drain_pending(result, adapter, event.source, KEY)
    await runner._run_agent_queued_followup(ctx, adapter, pending, pending_event, result, result, None)
    return handed


async def _signal(monkeypatch, sent_at, text=QUESTION, photos=None):
    """The event the Signal adapter makes of a message (signal-cli gives it again with the same sender and time).
    *photos*: the id of each photo of the message -> the path it was fetched to, None when the fetch failed."""
    from tests.gateway.test_signal import _make_dm_envelope, _make_signal_adapter
    adapter, events = _make_signal_adapter(monkeypatch), []
    adapter.handle_message = AsyncMock(side_effect=events.append)
    photos = photos or {}
    adapter._is_sender_authorized = lambda *_args, **_kwargs: True
    adapter._fetch_attachment = AsyncMock(side_effect=lambda photo: (photos[photo], ".jpg"))
    attachments = [{"id": photo, "contentType": "image/jpeg", "size": 3} for photo in photos]
    envelope = _make_dm_envelope("+15550001111", attachments, text=text)
    envelope["envelope"]["timestamp"] = sent_at
    await adapter._handle_envelope(envelope)
    return events[0]


async def _simplex(_monkeypatch, item_id, text=QUESTION):
    """The event the SimpleX adapter makes of a message (the daemon names it by its shared id)."""
    from plugins.platforms.simplex.adapter import SimplexAdapter
    adapter, events = SimplexAdapter(PlatformConfig(enabled=True, extra={"ws_url": "ws://127.0.0.1:1"})), []
    adapter._enqueue_text_event = events.append
    await adapter._handle_chat_item({
        "chatInfo": {"type": "direct", "contact": {"contactId": 4, "localDisplayName": "someone"}},
        "chatItem": {"chatDir": {"type": "directRcv"}, "meta": {"itemTs": "2026-01-01T00:00:00Z", "itemSharedMsgId": str(item_id)},
                     "content": {"type": "rcvMsgContent", "msgContent": {"type": "text", "text": text}}}})
    return events[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("deliver", [_signal, _simplex])
async def test_a_message_with_no_message_id_has_the_same_name_when_it_is_delivered_again(
        tmp_path, monkeypatch, deliver):
    """Signal and SimpleX give a message no id to reply to; their adapters name each delivery by ``delivery_id``.
    It was not read: each delivery had a fresh random name, and the pool computer ran the second one too. Also
    when one of the two deliveries waited behind a running turn, and never for the same words sent anew."""
    first = await _handed_over(tmp_path, monkeypatch, event=await deliver(monkeypatch, 1700000000000))
    again = await _handed_over(tmp_path, monkeypatch, event=await deliver(monkeypatch, 1700000000000))
    assert first["inbound_message_id"] is None      # still no message to reply or react to
    assert _name(first) == _name(again)
    anew = await _handed_over(tmp_path, monkeypatch, event=await deliver(monkeypatch, 1700000009999))
    assert _name(anew) != _name(first)
    waited = await _as_follow_up(monkeypatch, await deliver(monkeypatch, 1700000000000))
    assert _name(waited) == _name(first)


async def _simplex_file(tmp_path, *, late, caption="here you go", after=False):
    """The event a SimpleX adapter that was just started makes of a picture: whole, or its caption alone because the
    file was *late*; *after*: the late file's own, without the caption."""
    from plugins.platforms.simplex.adapter import SimplexAdapter
    adapter, events = SimplexAdapter(PlatformConfig(enabled=True, extra={"ws_url": "ws://127.0.0.1:1"})), []
    adapter._enqueue_text_event = events.append
    adapter.handle_message = AsyncMock(side_effect=events.append)
    adapter._request_file = AsyncMock()
    adapter._may_receive_file = lambda _item: True
    adapter._file_wait_seconds = 0
    picture = tmp_path / "snap.jpg"
    picture.write_bytes(b"\xff\xd8\xff")
    item = {"chatInfo": {"type": "direct", "contact": {"contactId": 4, "localDisplayName": "someone"}},
            "chatItem": {"chatDir": {"type": "directRcv"}, "meta": {"itemTs": "2026-01-01T00:00:00Z", "itemSharedMsgId": "img-61"},
                         "content": {"type": "rcvMsgContent", "msgContent": {"type": "image", "text": caption}},
                         "file": {"fileId": 61, "fileName": "snap.jpg", "fileStatus": {"type": "rcvTransfer"}}}}
    if late:
        await adapter._on_new_chat_items({"chatItems": [copy.deepcopy(item)]})
        await next(iter(adapter._pending_file_timeouts.values()))
    if after:
        events.clear()
    if after or not late:
        item["chatItem"]["file"].update(fileStatus={"type": "rcvComplete"}, fileSource={"filePath": str(picture)})
        await adapter._on_rcv_file_complete({"chatItem": item})
    assert [bool(event.media_urls) for event in events] == [after or not late]
    return events[0]


@pytest.mark.asyncio
async def test_a_simplex_file_that_comes_after_its_caption_ran_is_not_skipped(tmp_path, monkeypatch):
    """Prism 3b0eeb6a2db3: the caption of a late file runs alone. After a restart the adapter has forgotten that and
    hands on the whole message, same id and same words: under the caption's name its file reached nobody."""
    async def names(*, waited=False, **how):
        event = await _simplex_file(tmp_path, **how)
        return _names(await (_as_follow_up(monkeypatch, event) if waited else
                             _handed_over(tmp_path, monkeypatch, event=event)))
    caption, whole = await names(late=True), await names(late=False)
    assert caption < whole
    assert await names(late=True, waited=True) == caption
    assert await names(late=False, waited=True) == whole
    # The file ran without its caption, which had run alone: nothing of the whole message is new.
    assert caption | await names(late=True, after=True) == whole
    # A typed /approve is used up by the id, so the id itself stays the same.
    assert (await _simplex_file(tmp_path, late=True)).delivery_id == (await _simplex_file(tmp_path, late=False)).delivery_id


@pytest.mark.asyncio
async def test_a_signal_photo_that_could_not_be_fetched_the_first_time_is_not_skipped(tmp_path, monkeypatch):
    """Prism bba7a53c4406: a message of two photos runs with the one that was fetched. Delivered again with both, it
    had the same name and the second photo reached nobody. With the same photos it is the same message, wherever
    they were kept."""
    fetched = []

    async def names(**photos):
        for photo, content in photos.items():
            if content is not None:
                fetched.append(tmp_path / f"{len(fetched)}.jpg")    # a path of its own at each fetch
                fetched[-1].write_bytes(content)
                photos[photo] = str(fetched[-1])
        event = await _signal(monkeypatch, 1700000000000, photos=photos)
        assert len(event.media_urls) == sum(path is not None for path in photos.values())
        return _names(await _handed_over(tmp_path, monkeypatch, event=event))
    first, both = await names(a=b"one", b=None), await names(a=b"one", b=b"two")
    assert first < both and len(both) == 3      # the text, the photo that ran, and the one that did not
    assert await names(a=b"one", b=b"two") == both
    assert len(await names(a=None, b=b"two") & first) == 1      # as many files, and another one


@pytest.mark.asyncio
@pytest.mark.parametrize("noted", [True, False], ids=["the adapter noted the clip", "it noted nothing"])
async def test_a_voice_note_that_waited_has_the_name_of_one_that_did_not(tmp_path, monkeypatch, noted):
    """A note with no caption, transcribed while its turn is prepared: no name holds what was heard."""
    def voice():
        event = MessageEvent(text="", source=SessionSource(platform=Platform.DISCORD, chat_id="channel", user_id="user"),
                             message_id="m1", media_urls=["/cache/voice.ogg"], media_types=["audio/ogg"],
                             message_type=MessageType.VOICE)
        if noted:
            event.record_said("", ["/cache/voice.ogg"])
        return event

    def hears(words):
        async def transcribe(_runner, event, *_args, **_kwargs):
            inbound_record.heard(event, [{"path": "/cache/voice.ogg", "transcript": words}])
            return words
        return transcribe
    names = []
    for words, waited in (("buy one ticket", True), ("Buy one ticket.", True), ("buy 1 ticket", False)):
        if waited:
            names.append(_name(await _as_follow_up(monkeypatch, voice(), prepare=hears(words))))
        else:
            monkeypatch.setattr(GatewayRunner, "_prepare_inbound_message_text",
                                lambda self, *, event, _hear=hears(words), **_more: _hear(self, event))
            names.append(_name(await _handed_over(tmp_path, monkeypatch, event=voice())))
    assert len(set(names)) == 1


def test_a_queue_command_keeps_what_its_platform_names_it_by():
    """``/queue`` makes an event of its own from the command's."""
    source = SessionSource(platform=Platform.SIGNAL, chat_id="+15550001111", user_id="+15550001111")
    command = MessageEvent(text="/queue buy one ticket", source=source, delivery_id="+15550001111:17")
    assert GatewayRunner._queued_turn_event(command, "buy one ticket", False).delivery_id == "+15550001111:17"


@pytest.mark.asyncio
async def test_the_durable_queue_keeps_the_delivery_id_and_still_joins_waiting_messages(tmp_path, monkeypatch):
    """A turn runs the event read back from its admission row, so the name has to be in the row. Two messages
    that wait are still one turn, though each has an id of its own."""
    monkeypatch.setenv("SIGNAL_ALLOWED_USERS", "+15550001111")
    first, second = await _signal(monkeypatch, 1700000000000), await _signal(monkeypatch, 1700000000001, "and this")
    from tests.gateway.test_signal import _make_signal_adapter
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    adapter = _make_signal_adapter(monkeypatch)
    adapter.gateway_runner, runner.adapters = runner, {Platform.SIGNAL: adapter}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="named")
    runner._wire_adapter_handlers(adapter)
    try:
        receipts = [await authority.admit_native(event) for event in (first, second)]
        rows = [{"principal_id": row.principal_id, "payload": row.payload} for row in
                authority.persistence.admissions.list(session_id=receipts[0].ref.session_id, pending_only=False)]
        assert [restore_native(row["payload"]).delivery_id for row in rows] == [first.delivery_id, second.delivery_id]
        live = SimpleNamespace(source=first.source)
        assert _native_key(live, rows[0]) is not None and _native_key(live, rows[0]) == _native_key(live, rows[1])
        # ``/queue edit`` of one whose adapter names its version beside the id (Slack): the new text is not that version.
        slack = await _signal(monkeypatch, 1700000000002, "buy one")
        slack.message_id, slack.delivery_id = "m3", "as sent"
        receipt = await authority.admit_native(slack)
        store = authority.persistence.admissions
        store.replace_queued_text(epoch=authority.epoch, session_id=receipt.ref.session_id,
                                  admission_id=receipt.admission_id, text="buy two")
        [row] = [row for row in store.list(session_id=receipt.ref.session_id, pending_only=False)
                 if row.admission_id == receipt.admission_id]
        assert inbound_record.sent(restore_native(row.payload)) == (inbound_record.Sent("m3", words="buy two"),)
    finally:
        close_stores_under(authority.persistence.scope.profile_dir)


@pytest.mark.asyncio
async def test_the_durable_queue_keeps_what_was_typed_where_the_text_holds_more(tmp_path, monkeypatch):
    """A turn that waited in memory has its adapter's note of the typed words, and one read back from its row has not:
    the same message had two names."""
    from gateway.session_envelope import prepare_native
    monkeypatch.setenv("SIGNAL_ALLOWED_USERS", "*")
    monkeypatch.setenv("SIGNAL_ALLOW_ALL_USERS", "true")
    from tests.gateway.test_signal import _make_signal_adapter
    event = await _signal(monkeypatch, 1700000000000, "> somebody else's words\nbuy one ticket")
    event.record_said(event.text)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    adapter = _make_signal_adapter(monkeypatch)
    adapter.gateway_runner, runner.adapters = runner, {Platform.SIGNAL: adapter}
    await initialize_session_authority(runner, profile_id="default", instance_id="named")
    runner._wire_adapter_handlers(adapter)
    restored = restore_native(json.loads(json.dumps(await prepare_native(runner, event))))
    assert inbound_record.sent(restored) == inbound_record.sent(event)
    assert inbound_record.sent(event)[0].words != event.text


SLACK_TS = "1787365409.908499"


async def _slack(text, edited=None, unfurl=False):
    """The event a Slack adapter that was just started (it remembers no earlier message) makes of the message
    SLACK_TS: as it was sent, as its edit at *edited* changed it, or as a link preview did."""
    from plugins.platforms.slack.adapter import SlackAdapter
    adapter, events = SlackAdapter(PlatformConfig(enabled=True, token="xoxb-fake")), []
    adapter._bot_user_id = "U_BOT"
    adapter._app = MagicMock()
    adapter._app.client = AsyncMock()
    adapter._app.client.users_info = AsyncMock(return_value={"user": {"is_bot": False, "real_name": "Example"}})
    adapter.handle_message = AsyncMock(side_effect=events.append)
    message = {"type": "message", "user": "U_USER", "text": text, "ts": SLACK_TS, "client_msg_id": "c1"}
    where = {"channel": "D123", "channel_type": "im", "team": "T1"}
    if edited:
        message["edited"] = {"user": "U_USER", "ts": edited}
    if unfurl:
        message["attachments"] = [{"title": "A table for two", "title_link": "https://example.com/a", "text": "Open late"}]
    if edited or unfurl:
        at = edited or "1787365411.012100"
        await adapter._handle_slack_message({"type": "message", "subtype": "message_changed", "ts": at, "event_ts": at,
                                             "message": message, **where})
    else:
        await adapter._handle_slack_message({**message, **where})
    return events[0]


@pytest.mark.asyncio
async def test_a_slack_edit_after_a_restart_is_a_message_of_its_own(tmp_path, monkeypatch):
    """The adapter drops an edit of a message it routed, and forgets what it routed when the gateway restarts. The
    edit then reached the pool computer under the name of the message it edits, and was skipped as already run: an
    edit back to the first words, and any edit when both it and the message waited behind a running turn."""
    async def name(event, waited=False):
        turn = await (_as_follow_up(monkeypatch, event) if waited else _handed_over(tmp_path, monkeypatch, event=event))
        return _name(turn)
    for waited in (False, True):
        sent = await name(await _slack("Use draft A"), waited)
        edit = await name(await _slack("Use draft B", edited="1787365500.000100"), waited)
        back = await name(await _slack("Use draft A", edited="1787365600.000100"), waited)
        assert len({sent, edit, back}) == 3
        assert await name(await _slack("Use draft B", edited="1787365500.000100"), waited) == edit  # given again
    assert await name(await _slack("Use draft A")) == await name(await _slack("Use draft A"), waited=True)


@pytest.mark.asyncio
async def test_a_slack_link_preview_is_no_edit(tmp_path, monkeypatch):
    """Slack sends a link preview as a change of the message too, with no ``edited``: it is no new input. An adapter
    that was restarted hands it on, with the preview in its text: that gave it a name of its own, and the pool
    computer ran the message twice."""
    async def name(event, waited=False):
        return _name(await (_as_follow_up(monkeypatch, event) if waited else
                            _handed_over(tmp_path, monkeypatch, event=event)))
    words = "book the table on https://example.com/a"
    sent, preview = await _slack(words), await _slack(words, unfurl=True)
    assert "A table for two" in preview.text and "A table for two" not in sent.text
    assert await name(sent) == await name(preview) == await name(await _slack(words, unfurl=True), waited=True)
