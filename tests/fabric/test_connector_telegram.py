"""The connector for Telegram (FAB-H2, card t_45966f4b; fabric spec v2.1 section 4.6).

The adapter, python-telegram-bot and the session host's relay adapter are the real ones; Telegram is the Bot API
stand-in, over HTTP. ``telegram_inbound_events.json`` holds 100 messages the live gateways recorded with the key of
the session each ran in. Only ids and kinds were read, and the ids were replaced.
"""

import asyncio
import json
import logging
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio

telegram = pytest.importorskip("telegram", reason="needs the real python-telegram-bot")

import plugins.platforms.telegram.adapter as telegram_platform
from fabric.connector.core import ConnectorServer, encode_frame, event_to_wire
from fabric.connector.ownership import ChatOwnership
from fabric.connector.telegram import offsets as offsets_module
from fabric.connector.telegram.inbound import (
    NOT_SHARED_LINE,
    TOO_LARGE_LINE,
    TOO_LATE_LINE,
    TelegramInbound,
    _update_ids,
    telegram_descriptor,
)
from fabric.connector.telegram.offsets import UpdateOffsets
from fabric.connector.telegram.outbound import TELEGRAM_OPS, TelegramOutbound
from fabric.contracts import wire
from gateway import fabric_turn, inbound_record
from gateway.config import Platform, PlatformConfig
from gateway.platform_registry import platform_registry
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.relay import register_relay_adapter
from gateway.relay.adapter import RelayAdapter
from gateway.relay.adapter_inbound_media import localize_inbound_media
from gateway.relay.ws_transport import _event_from_wire
from gateway.session import SessionSource
from plugins.platforms.telegram import telegram_status_indicator
from tests.fabric.test_connector_inbound import SECRET, record_keys, session_host_keys
from tests.fabric.test_connector_ownership import KEY, KEY_ID, KEYS, A, B, Host
from tests.fakes.platforms.telegram_standin import BOT_ID, TelegramStandin
from tests.waiting import async_wait_until
from hermes_constants import get_hermes_home

RECORDED = json.loads((Path(__file__).parent / "telegram_inbound_events.json").read_text())["events"]
USER = 42
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 32


class FakeTelegram(TelegramStandin):
    """The stand-in, with Telegram's one reader per bot and its 100 updates per answer."""

    def __init__(self):
        super().__init__()
        self.reading, self.refused = False, 0

    async def _api(self, request):
        if request.match_info["method"] != "getUpdates":
            return await super()._api(request)
        try:  # a caller that hung up is gone a moment later
            await async_wait_until(lambda: not self.reading, timeout=0.3)
        except AssertionError:
            self.refused += 1
            return aiohttp.web.json_response(
                {"ok": False, "error_code": 409, "description": "Conflict: terminated by other getUpdates request; "
                                                                "make sure that only one bot instance is running"},
                status=409)
        self.reading = True
        try:
            return await super()._api(request)
        finally:
            self.reading = False

    async def _get_updates(self, params):
        return (await super()._get_updates({**params, "timeout": 0.2}))[:100]

    def _m_getWebhookInfo(self, _params):
        return {"url": "", "has_custom_certificate": False, "pending_update_count": len(self._updates)}

    def _m_createForumTopic(self, params):
        return {"message_thread_id": 77, "name": params["name"], "icon_color": 1}

    def command(self, text):
        """A command as a client marks it: the adapter hands it over at once, not from a batch."""
        return self._inbound({"id": USER, "type": "private", "first_name": "S"}, USER, text=text,
                             entities=[{"type": "bot_command", "offset": 0, "length": len(text)}])

    def kept(self):
        """The updates Telegram still has: nobody confirmed them."""
        with self._lock:
            return [update["update_id"] for update in self._updates]

    def did(self):
        """What was asked of it, leaving out reading and a connection's own housekeeping."""
        return [(call.method, call.params) for call in self.calls if call.method.startswith(("send", "edit"))
                or call.method in {"setMessageReaction", "createForumTopic"}]


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
    monkeypatch.setenv("HERMES_TELEGRAM_DISABLE_FALLBACK_IPS", "1")
    monkeypatch.setattr(offsets_module, "ASK_AGAIN_S", 0.05)


@pytest.fixture
def bot_api():
    with FakeTelegram() as fake:
        yield fake


def build(bot_api=None, **extra):
    """A real Telegram adapter."""
    where = {"base_url": bot_api.api_base, "base_file_url": bot_api.file_base} if bot_api else {}
    made = telegram_platform.TelegramAdapter(PlatformConfig(
        enabled=True, token=bot_api.token if bot_api else "1:fake",
        extra={"require_mention": False, "reactions": True, **where, **extra}))
    made._text_batch_delay_seconds = made._media_batch_delay_seconds = 0
    return made


class Holder:
    """The holder process: the connector on loopback, its bot, and the chats' owners."""

    def __init__(self, bot_api, **extra):
        self.adapter = build(bot_api, **extra)
        self.server = ConnectorServer(lambda host: [SECRET] if host in (A, B) else [])
        self.server.front(str(BOT_ID), telegram_descriptor(self.adapter.MAX_MESSAGE_LENGTH, TELEGRAM_OPS))
        self.out = TelegramOutbound(self.adapter, self.server)
        self.own = ChatOwnership(self.server, KEYS, self.out.handle, say=AsyncMock(),
                                 coordinator_up=AsyncMock(return_value=True), wall_ms=lambda: 1_800_000_000_000)
        self.inbound = TelegramInbound(self.adapter, self.server.share_file, self.own)

    async def start(self):
        await self.server.start("127.0.0.1", 0)
        assert await self.adapter.connect()
        return self

    async def stop(self):
        await self.adapter.disconnect()
        await self.server.stop()

    async def host(self, host_id=A, chat=USER, epoch=1, session="s1"):
        """A session host on a raw socket, whose session holds *chat*."""
        made = await TelegramHost.dial(SimpleNamespace(server=self.server), host_id)
        grant = wire.sign_grant({"session_id": session, "host": host_id, "epoch": epoch, "coordinator_epoch": 1,
                                 "expires_at_ms": 1_800_000_060_000, "held_until_ms": 0, "hold_reason": ""}, KEY_ID, KEY)
        assert await made.hold(grant, chat={"scope_id": f"agent:main:telegram:dm:{chat}", "chat_id": str(chat)}) == {session: ""}
        return made


class TelegramHost(Host):
    async def _write(self, frame):
        await super()._write({**frame, "platform": "telegram", "botId": str(BOT_ID)} if "platform" in frame else frame)


@pytest_asyncio.fixture
async def holders(bot_api):
    made = []

    async def start(**extra):
        made.append(Holder(bot_api, **extra))
        return await made[-1].start()
    yield start
    for holder in made:
        await holder.stop()


# ---- the session key ------------------------------------------------------------------------------------------------

def update(number, chat, user=USER, **fields):
    return {"update_id": number, "message": {
        "message_id": number, "date": 1_800_000_000, "chat": chat,
        "from": {"id": user, "is_bot": False, "first_name": "Sender"}, **fields}}


CONTENT = {
    "text": {"text": "synthetic text"},
    "voice": {"voice": {"file_id": "v", "file_unique_id": "v", "duration": 1, "mime_type": "audio/ogg"}},
    "photo": {"photo": [{"file_id": "p", "file_unique_id": "p", "width": 1, "height": 1}]},
}


async def key_of(one, raw, keys):
    """The key *one* gives the message, with only the file download faked."""
    file = SimpleNamespace(file_path="file.jpg", download_as_bytearray=AsyncMock(return_value=bytearray(JPEG)))
    bot = SimpleNamespace(id=BOT_ID, username="bot", defaults=None, get_file=AsyncMock(return_value=file))
    message = telegram.Update.de_json(raw, bot)
    handle = one._handle_text_message if message.message.text else one._handle_media_message
    before = len(keys)
    await handle(message, None)
    await async_wait_until(lambda: len(keys) > before, what="the event")


def wrap(adapter):
    """*adapter* behind the connector, with the events it hands over."""
    taken = []

    async def take(event):
        taken.append(event)
    TelegramInbound(adapter, str, SimpleNamespace(take=take))
    return taken


@pytest.mark.asyncio
async def test_100_recorded_events_get_the_key_the_native_adapter_gave():
    native, wrapped = build(), build()
    native_keys, taken = record_keys(native), wrap(wrapped)
    for number, (chat_type, chat, user, message_id, kind, _key) in enumerate(RECORDED):
        kind_of_chat = {"type": "private", "first_name": "Sender"} if chat_type == "dm" else {
            "type": "supergroup" if str(chat).startswith("-100") else "group", "title": "group"}
        raw = update(number + 1, {"id": chat, **kind_of_chat}, user, **CONTENT[kind])
        raw["message"]["message_id"] = message_id
        await key_of(native, raw, native_keys)
        await key_of(wrapped, raw, taken)
    live_keys = [event[-1] for event in RECORDED]
    assert len(live_keys) == 100
    assert [event.session_key for event in taken] == native_keys == live_keys
    # The session host derives the same key from what crosses the wire.
    assert session_host_keys(event.wire for event in taken) == live_keys


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"group_sessions_per_user": False}, {"thread_sessions_per_user": True}])
@pytest.mark.parametrize("chat, fields", [
    ({"id": USER, "type": "private", "first_name": "S"}, {"message_thread_id": 9, "is_topic_message": True}),
    ({"id": -1005, "type": "supergroup", "title": "g", "is_forum": True},
     {"message_thread_id": 9, "is_topic_message": True}),
    ({"id": -1005, "type": "supergroup", "title": "g", "is_forum": True}, {}),
    ({"id": -1005, "type": "supergroup", "title": "g"}, {"message_thread_id": 9}),
], ids=["private-topic", "forum-topic", "forum-general", "reply-in-a-group"])
async def test_key_follows_topics_and_the_adapters_own_config(extra, chat, fields):
    native, wrapped = build(**extra), build(**extra)
    native_keys, taken = record_keys(native), wrap(wrapped)
    raw = update(1, chat, text="synthetic text", **fields)
    await key_of(native, raw, native_keys)
    await key_of(wrapped, raw, taken)
    assert [event.session_key for event in taken] == native_keys
    assert len(native_keys) == 1


# ---- the offset waits for the session host --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_host_killed_before_it_acknowledges_gets_the_message_again(bot_api, holders):
    holder = await holders()
    host = await holder.host()
    first, second = bot_api.dm(USER, "first"), bot_api.dm(USER + 1, "someone else's chat")
    await async_wait_until(lambda: host.inbound, what="the message")
    await host.close()  # killed: nothing was acknowledged
    reads = len(bot_api.calls_of("getUpdates"))
    await async_wait_until(lambda: len(bot_api.calls_of("getUpdates")) > reads + 2, what="more reading")
    assert bot_api.kept() == [first["update_id"], second["update_id"]], "Telegram was told to forget it"

    host = await holder.host()
    message_id = str(first["message"]["message_id"])
    await async_wait_until(lambda: host.inbound, what="the message, again")
    assert host.messages() == [message_id]
    await host.ack(host.inbound[0][1])
    await async_wait_until(lambda: bot_api.kept() == [second["update_id"]], what="Telegram to be told")
    await host.close()

    host = await holder.host()  # acknowledged: it is not sent again
    third = bot_api.dm(USER, "third")
    await async_wait_until(lambda: host.inbound, what="the next message")
    assert host.messages() == [str(third["message"]["message_id"])]
    await host.close()


@pytest.mark.asyncio
async def test_the_next_holder_reads_what_was_never_acknowledged(bot_api, holders):
    holder = await holders()
    host = await holder.host()
    done = bot_api.dm(USER, "acknowledged")
    await async_wait_until(lambda: host.inbound, what="the first message")
    await host.ack(host.inbound[0][1])
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")
    owed = bot_api.dm(USER, "never acknowledged")
    await async_wait_until(lambda: len(host.inbound) == 2, what="the second message")
    await host.close()
    await holder.stop()  # the library's last call on a stop would confirm all it has read
    assert bot_api.kept() == [owed["update_id"]]

    host = await (await holders()).host()
    await async_wait_until(lambda: host.inbound, what="the message on the next holder")
    assert host.messages() == [str(owed["message"]["message_id"])]
    assert str(done["message"]["message_id"]) not in host.messages()
    await host.close()


@pytest.mark.asyncio
async def test_what_reaches_no_host_is_confirmed(bot_api, holders):
    """An update that is no event for the agent must not hold the offset back."""
    await holders()
    bot_api._push({"update_id": next(bot_api._update_ids), "my_chat_member": {}})
    bot_api._inbound({"id": USER, "type": "private", "first_name": "S"}, USER, new_chat_title="x")
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")


def test_an_update_waits_for_every_event_it_went_into():
    batching = [False]
    offsets = UpdateOffsets(lambda: batching[0])
    assert offsets.offset(None) is None
    assert offsets.read(None, [5, 6, 7]) == {5, 6, 7}
    assert offsets.offset(8) == 5, "read, not yet handled"
    for number in (5, 6, 7):
        offsets.begin(number)
        offsets.end(number)
    batching[0] = True
    assert offsets.offset(8) == 5, "5 and 6 wait to be joined"
    joined = offsets.hand([5, 6])
    batching[0] = False
    assert offsets.offset(8) == 5
    assert offsets.read(5, [5, 6, 7, 8]) == {8}
    offsets.begin(8)
    offsets.end(8)
    offsets.acknowledged(offsets.hand([8]))
    assert offsets.offset(9) == 5, "a later one was acknowledged first"
    offsets.acknowledged(joined)
    assert offsets.offset(9) == 9
    assert not offsets.holding


def test_an_update_lost_with_its_connection_is_read_again():
    offsets = UpdateOffsets(lambda: False)
    offsets.read(None, [5, 6])
    offsets.begin(5)  # 6 was still queued when the connection was replaced; the new one asks from the start
    assert offsets.offset(0) == 5
    assert offsets.offset(0) == 5, "the first call may have failed"
    assert offsets.read(5, [5, 6]) == {6}
    offsets.interrupted(5)  # the application stopped while it was handled
    assert offsets.offset(7) == 5
    assert offsets.read(5, [5, 6]) == set(), "not by the same connection"
    assert offsets.offset(0) == 5
    assert offsets.read(5, [5, 6]) == {5, 6}


def test_an_interrupted_update_stays_owed_when_it_is_read_again():
    """A host has it from the first reading. The second makes no event, and must not confirm it in the host's place."""
    offsets = UpdateOffsets(lambda: False)
    offsets.read(None, [42])
    offsets.begin(42)
    event = offsets.hand([42])
    offsets.interrupted(42)
    assert offsets.offset(0) == 42
    assert offsets.read(42, [42]) == {42}
    offsets.begin(42)
    offsets.end(42)
    assert offsets.offset(43) == 42
    offsets.acknowledged(event)
    assert offsets.offset(43) == 43


def test_an_update_given_up_when_it_was_interrupted_does_not_hold_the_offset(monkeypatch):
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", ())
    offsets = UpdateOffsets(lambda: False)
    offsets.read(None, [42])
    offsets.begin(42)
    offsets.failed(42)
    offsets.interrupted(42)
    assert offsets.offset(43) == 43


def test_an_answer_the_library_never_got_is_read_again():
    offsets = UpdateOffsets(lambda: False)
    offsets.read(None, [5])
    offsets.read(5, [5, 6, 7])
    assert offsets.offset(6) == 5, "it asks for 6 again"
    assert offsets.read(5, [5, 6, 7]) == {6, 7}


def test_a_new_connection_gets_past_a_full_window_it_already_has():
    """The library asks from 0 until it is given something, and all of Telegram's first 100 are known here."""
    offsets, waiting = UpdateOffsets(lambda: False), list(range(1, 102))

    def poll(asked):
        offset = offsets.offset(asked)
        waiting[:] = [i for i in waiting if i >= (offset or 0)]
        return offsets.read(offset, waiting[:100])
    assert poll(0) == set(range(1, 101))
    events = []
    for number in range(1, 101):
        offsets.begin(number)
        events.append(offsets.hand([number]))
        offsets.end(number)
    assert poll(0) == set()
    for event in events:
        offsets.acknowledged(event)
    assert poll(0) == {101}


@pytest.mark.asyncio
async def test_a_new_connection_of_the_same_holder_asks_from_the_oldest_owed_update(bot_api, holders):
    holder = await holders()
    host = await holder.host()
    owed = bot_api.dm(USER, "never acknowledged")
    await async_wait_until(lambda: host.inbound, what="the message")
    await holder.adapter.disconnect()
    bot_api.calls.clear()
    assert await holder.adapter.connect(is_reconnect=True)
    await async_wait_until(lambda: len(bot_api.calls_of("getUpdates")) > 1, what="reading")
    assert {int(call.params["offset"]) for call in bot_api.calls_of("getUpdates")} == {owed["update_id"]}
    assert len(host.inbound) == 1
    await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [1, 9])
async def test_an_update_the_adapter_fails_on_is_read_again(bot_api, holders, monkeypatch, caplog, fails):
    """The library catches what a handler raises. The update is in no event yet, so Telegram keeps it for a while."""
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.01, 0.01))
    holder = await holders()
    host = await holder.host()
    native, tries = holder.adapter._build_triggered_event, []

    async def build_event(*args):
        tries.append(bot_api.kept())
        if len(tries) <= fails:
            raise OSError("no space left")
        return await native(*args)
    holder.adapter._build_triggered_event = build_event
    sent = bot_api.dm(USER, "hello")
    if fails == 1:
        await async_wait_until(lambda: host.inbound, what="the message")
        assert host.messages() == [str(sent["message"]["message_id"])]
        await host.ack(host.inbound[0][1])
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")
    assert tries == [[sent["update_id"]]] * (2 if fails == 1 else 3), "Telegram was told to forget it"
    assert (f"update {sent['update_id']} is given up" in caplog.text) == (fails == 9)
    await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("batched", [True, False])
@pytest.mark.parametrize("buffered", [False, True])
async def test_a_handover_that_fails_is_tried_again_unless_the_buffer_has_it(
        bot_api, holders, monkeypatch, batched, buffered):
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.01, 0.01))
    holder = await holders()
    holder.adapter._backlog_cutoff -= 60  # it has been connected for a while
    host = await holder.host()
    take, tries = holder.own.take, []

    async def failing_take(event):
        tries.append(bot_api.kept())
        if buffered or len(tries) > 1:
            await take(event)
        if len(tries) == 1:
            raise OSError("no space left")
    holder.own.take = failing_take
    sent = bot_api.dm(USER, "hello") if batched else bot_api.command("/status")
    await async_wait_until(lambda: host.inbound, what="the message")
    await host.ack(host.inbound[0][1])
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")
    assert tries == [[sent["update_id"]]] * (1 if buffered else 2), "Telegram was told to forget it"
    assert host.messages() == [str(sent["message"]["message_id"])]
    assert holder.inbound._handed == {}
    await host.close()


async def failing_once(holder):
    """*holder* with its first handover failing before the buffer has the event. Returns the texts it tried."""
    take, tries = holder.own.take, []

    async def failing_take(event):
        tries.append(event.wire["text"])
        if len(tries) == 1:
            raise OSError("no space left")
        await take(event)
    holder.own.take = failing_take
    holder.adapter._backlog_cutoff -= 60  # it has been connected for a while
    return tries


@pytest.mark.asyncio
@pytest.mark.parametrize("batched", [True, False])
async def test_a_later_message_does_not_overtake_one_whose_handover_is_tried_again(
        bot_api, holders, monkeypatch, batched):
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.5, 0.5))
    holder = await holders()
    host = await holder.host()
    tries = await failing_once(holder)
    first = bot_api.dm(USER, "hello") if batched else bot_api.command("/new")
    await async_wait_until(lambda: tries, what="the first try")
    second = bot_api.command("/status")
    await async_wait_until(lambda: len(host.inbound) == 2, what="both messages")
    assert host.messages() == [str(sent["message"]["message_id"]) for sent in (first, second)]
    await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_moved_live_location_whose_handover_fails_is_not_lost(bot_api, holders, monkeypatch, cancelled):
    """The adapter compares a position with the last one it noted, so a second reading would be no news to it."""
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.5, 0.5) if cancelled else (0.01, 0.01))
    holder = await holders()
    host = await holder.host()
    pin = bot_api._inbound({"id": USER, "type": "private", "first_name": "S"}, USER,
                           location={"latitude": 0.0, "longitude": 0.0, "live_period": 900})
    await async_wait_until(lambda: host.inbound, what="the pin")
    await host.ack(host.inbound[0][1])
    tries = await failing_once(holder)
    share, handling = holder.inbound._share, []

    async def noted_share(event):
        handling.append(asyncio.current_task())
        return await share(event)
    holder.inbound._share = noted_share
    message = pin["message"]
    bot_api._push({"update_id": next(bot_api._update_ids), "edited_message": {
        **message, "edit_date": message["date"] + 5,
        "location": {"latitude": 0.0, "longitude": 0.001, "live_period": 900}}})
    if cancelled:
        await async_wait_until(lambda: tries, what="the first try")
        handling[0].cancel()
    await async_wait_until(lambda: tries and (len(host.inbound) == 2 or not bot_api.kept()), what="the move")
    assert len(host.inbound) == 2, "Telegram was told to forget it"
    assert "longitude: 0.001" in tries[-1]
    await host.ack(host.inbound[1][1])
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")
    await host.close()


@pytest.mark.asyncio
async def test_a_stopped_share_does_not_lose_the_move_that_is_read_again(bot_api, holders, monkeypatch):
    """The stop edit is handled while the cancelled move waits at Telegram, and takes the share's note with it."""
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.5, 0.5))
    holder = await holders()
    host = await holder.host()
    pin = bot_api._inbound({"id": USER, "type": "private", "first_name": "S"}, USER,
                           location={"latitude": 0.0, "longitude": 0.0, "live_period": 900})
    await async_wait_until(lambda: host.inbound, what="the pin")
    await host.ack(host.inbound[0][1])
    tries = await failing_once(holder)
    share, handling = holder.inbound._share, []

    async def noted_share(event):
        handling.append(asyncio.current_task())
        return await share(event)
    holder.inbound._share = noted_share
    message = pin["message"]
    for seconds, location in ((5, {"latitude": 0.0, "longitude": 0.001, "live_period": 900}),
                              (6, {"latitude": 0.0, "longitude": 0.001})):
        bot_api._push({"update_id": next(bot_api._update_ids), "edited_message": {
            **message, "edit_date": message["date"] + seconds, "location": location}})
    await async_wait_until(lambda: tries, what="the first try")
    handling[0].cancel()
    await async_wait_until(lambda: len(host.inbound) == 2 or not bot_api.kept(), what="the move, or its loss")
    assert len(host.inbound) == 2, "Telegram was told to forget the move, and no host has it"
    assert "longitude: 0.001" in tries[-1]
    await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["_share", "the wait for another try"])
async def test_a_message_cancelled_before_its_handover_is_read_again(bot_api, holders, monkeypatch, during):
    """The adapter holds a cancelled batch itself, but not a command, which it hands over at once."""
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.01, 0.01) if during == "_share" else (0.5, 0.5))
    holder = await holders()
    holder.adapter._backlog_cutoff -= 60
    host = await holder.host()
    share, handling = holder.inbound._share, []
    tries = await failing_once(holder) if during != "_share" else None

    async def slow_share(event):
        handling.append(asyncio.current_task())
        if len(handling) == 1 and tries is None:
            await asyncio.Event().wait()
        return await share(event)
    holder.inbound._share = slow_share
    bot_api.command("/status")
    await async_wait_until(lambda: handling and tries != [], what="the first try")
    handling[0].cancel()
    await async_wait_until(lambda: host.inbound, what="the command, again")
    await host.ack(host.inbound[0][1])
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")
    await host.close()


def fail_to_send(adapter, how, times):
    """*adapter*'s first *times* sends fail. Returns the texts it was asked to send."""
    send, asked = adapter.send, []

    async def failing_send(chat_id, text, **kwargs):
        asked.append(text)
        if len(asked) > times:
            return await send(chat_id, text, **kwargs)
        if how == "raises":
            raise OSError("no route")
        return SendResult(success=False, error=how, **{
            "in doubt": {"raw_response": {"delivery_uncertain": True}}, "flood": {"retry_after": 0.5},
            "long flood": {"retry_after": 600.0}}.get(how, {}))
    adapter.send = failing_send
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("how, times", [("raises", 1), ("refused", 1), ("raises", 9)])
@pytest.mark.parametrize("line", [TOO_LATE_LINE, TOO_LARGE_LINE], ids=["too-late", "too-large"])
async def test_a_notice_that_fails_is_tried_again_and_then_given_up(
        bot_api, holders, monkeypatch, caplog, how, times, line):
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.01, 0.01))
    holder = await holders()
    if line == TOO_LARGE_LINE:
        monkeypatch.setattr("fabric.connector.core.contract.MAX_FRAME_BYTES", 2000)
    else:
        holder.adapter._backlog_cutoff += 60  # a command sent now was sent before it connected
    asked = fail_to_send(holder.adapter, how, times)
    sent = bot_api.dm(USER, "x" * 3000 if line == TOO_LARGE_LINE else "/new")
    await async_wait_until(lambda: asked and not bot_api.kept(), what="Telegram to be told")
    assert asked == [line] * (2 if times == 1 else 3)
    assert len(bot_api.visible(USER)) == (times == 1)
    assert (f"message {sent['message']['message_id']} was not told" in caplog.text) == (times == 9)


@pytest.mark.asyncio
@pytest.mark.parametrize("how, sends, told", [("in doubt", 1, True), ("long flood", 1, False), ("flood", 2, True)])
async def test_a_notice_waits_out_a_flood_and_is_not_repeated_in_doubt(
        bot_api, holders, monkeypatch, caplog, how, sends, told):
    monkeypatch.setattr(offsets_module, "FAILED_AGAIN_S", (0.0, 0.0))
    monkeypatch.setattr("fabric.connector.core.contract.MAX_FRAME_BYTES", 2000)
    holder = await holders()
    asked, began = fail_to_send(holder.adapter, how, 1), asyncio.get_running_loop().time()
    bot_api.dm(USER, "x" * 3000)
    await async_wait_until(lambda: asked and not bot_api.kept(), what="Telegram to be told")
    assert asked == [TOO_LARGE_LINE] * sends
    assert ("was not told" in caplog.text) == (not told)
    assert how != "flood" or asyncio.get_running_loop().time() - began >= 0.5


@pytest.mark.asyncio
async def test_a_command_that_ran_is_not_called_unread_after_a_restart(bot_api, holders):
    """An older update is still owed, so the next holder reads the acknowledged command again."""
    holder = await holders()
    holder.adapter._backlog_cutoff -= 60
    host = await holder.host()
    bot_api.dm(USER + 1, "a chat no host has")
    bot_api.command("/new")
    await async_wait_until(lambda: host.inbound, what="the command")
    await host.ack(host.inbound[0][1])
    await async_wait_until(lambda: len(holder.inbound._handed) == 1, what="the acknowledgement")
    await host.close()
    await holder.stop()
    await holders()
    await async_wait_until(lambda: bot_api.visible(USER), what="the notice")
    [notice] = [message.text for message in bot_api.visible(USER)]
    assert "not read" not in notice and "may already have been carried out" in notice


@pytest.mark.asyncio
async def test_only_the_receipts_do_not_outlive_the_holder(bot_api, holders):
    """Telegram's flood waits and the bot's own description are in the profile home, as without the connector."""
    holder = await holders()
    host = await holder.host()
    bot_api.dm(USER, "acknowledged")
    await async_wait_until(lambda: host.inbound, what="the message")
    await host.ack(host.inbound[0][1])
    holder.adapter._record_send_flood_cooldown(USER, 60)
    telegram_status_indicator._save_entry(holder.adapter, "bot", {"original": "mine"})
    await host.close()
    await holder.stop()
    following = (await holders()).adapter
    assert following._send_flood_cooldown_remaining(USER) > 0
    assert telegram_status_indicator._captures(following) == {"bot": {"original": "mine"}}
    assert not list(get_hermes_home().glob("telegram_update_receipts_*"))


@pytest.mark.asyncio
async def test_a_command_too_old_to_run_is_answered(bot_api, holders):
    """The adapter runs no command sent before it connected: an old /stop must not stop what runs now."""
    holder = await holders()
    holder.adapter._backlog_cutoff -= 60  # it has been connected for a while
    command = bot_api.dm(USER, "/new")
    await async_wait_until(lambda: holder.inbound._handed, what="the command")
    await holder.stop()
    assert bot_api.kept() == [command["update_id"]], "no host had it"
    host = await (await holders()).host()
    await async_wait_until(lambda: bot_api.visible(USER), what="the notice")
    [params] = [params for method, params in bot_api.did() if method == "sendMessage"]
    assert params["text"].replace("\\", "") == TOO_LATE_LINE
    assert params["reply_parameters"]["message_id"] == command["message"]["message_id"]
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")
    assert host.inbound == []
    await host.close()


# ---- who may talk to the bot ----------------------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("env, extra, reach", [
    ({}, {}, []),
    ({"GATEWAY_ALLOWED_USERS": "42"}, {}, [USER]),
    ({"TELEGRAM_ALLOWED_USERS": "42"}, {}, [USER]),
    ({"TELEGRAM_GROUP_ALLOWED_CHATS": "-1005"}, {}, [USER, 43]),
    ({}, {"group_allow_from": ["43"]}, [43]),
], ids=["nobody-named", "gateway-list", "telegram-list", "chat-list", "config-list"])
async def test_only_senders_the_gateway_would_serve_reach_a_host(monkeypatch, env, extra, reach):
    """The host takes a relayed message as already checked, so the holder has to have checked it."""
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    one = build(**extra)
    taken = wrap(one)
    for number, user in enumerate((USER, 43), 1):
        raw = update(number, {"id": -1005, "type": "supergroup", "title": "g"}, user, text="hello")
        message = telegram.Update.de_json(raw, None).message
        await one.handle_message(one._build_message_event(message, MessageType.TEXT, update_id=number))
    assert [int(event.wire["source"]["user_id"]) for event in taken] == reach


@pytest.mark.asyncio
async def test_updates_kept_at_telegram_are_not_a_dead_reader(bot_api, holders):
    """The adapter restarts polling when two probes in a row find updates queued at Telegram."""
    holder = await holders()
    host = await holder.host()
    bot_api.dm(USER, "never acknowledged")
    await async_wait_until(lambda: host.inbound, what="the message")
    adapter = holder.adapter
    assert not any([await adapter._probe_pending_updates(adapter._bot, 5) for _ in range(3)])
    assert not adapter._recovery_in_flight()
    await host.ack(host.inbound[0][1])
    await async_wait_until(lambda: not holder.inbound.offsets.holding, what="nothing to be owed")
    bot_api._m_getWebhookInfo = lambda _params: {"url": "", "has_custom_certificate": False, "pending_update_count": 1}
    assert await adapter._probe_pending_updates(adapter._bot, 5), "with nothing held it still looks"
    await host.close()


@pytest.mark.asyncio
async def test_a_full_window_is_reported_once(caplog):
    offsets = UpdateOffsets(lambda: False)
    full = json.dumps({"ok": True, "result": [{"update_id": n} for n in range(1, 101)]}).encode()
    assert len(json.loads(await offsets._answer(None, None, 200, full))["result"]) == 100
    for _ in range(3):
        assert json.loads(await offsets._answer(101, 1, 200, full))["result"] == []
    assert caplog.text.count("wait behind update 1,") == 1


def host_ids(taken):
    """What the session host's own relay adapter tells repeats by."""
    return [RelayAdapter._inbound_dedupe_key(None, _event_from_wire(event.wire)) for event in taken]


async def read_together(raws, delay=0.05):
    """The events a connector makes of *raws* when they are read in one go, and its offsets."""
    one = build()
    one._text_batch_delay_seconds = delay
    taken = []

    async def take(event):
        taken.append(event)
    inbound = TelegramInbound(one, str, SimpleNamespace(take=take))
    bot = SimpleNamespace(id=BOT_ID, username="bot", defaults=None)
    inbound.offsets.read(None, [raw["update_id"] for raw in raws])
    for raw in raws:
        inbound.offsets.begin(raw["update_id"])
        await one._handle_text_message(telegram.Update.de_json(raw, bot), None)
        inbound.offsets.end(raw["update_id"])
    await async_wait_until(lambda: taken and not inbound._batching(), what="the events")
    return taken, inbound


PRIVATE = {"id": USER, "type": "private", "first_name": "S"}


@pytest.mark.asyncio
async def test_messages_joined_on_a_second_reading_are_no_repeat():
    """A host has message 11 and drops it when it comes again. Joined with 12, which it does not have, it must not."""
    one, two = update(11, PRIVATE, text="eleven"), update(12, PRIVATE, text="twelve")
    alone, _ = await read_together([one])
    joined, inbound = await read_together([one, two])
    assert [event.wire["text"] for event in joined] == ["eleven\ntwelve"]
    assert host_ids(alone) == ["telegram:42:11"] and host_ids(joined) != host_ids(alone)
    assert host_ids((await read_together([one, two]))[0]) == host_ids(joined), "the same again is a repeat"
    assert inbound.offsets.offset(13) == 11
    inbound._ownership.buffer.add(("telegram", "", CHAT), joined[0].wire)
    inbound._ownership.buffer.ack("1")
    assert inbound.offsets.offset(13) == 13


@pytest.mark.asyncio
async def test_an_edit_is_no_repeat_of_its_message():
    sent = update(11, PRIVATE, text="red")
    edited = {"update_id": 12, "edited_message": {**sent["message"], "text": "blue", "edit_date": 1_800_000_001}}
    [first], [second] = (await read_together([sent]))[0], (await read_together([edited]))[0]
    assert second.wire["text"] == "blue"
    assert host_ids([first]) != host_ids([second])


def names_there(event):
    """What a session host names the messages of *event* by when it places the turn (``fabric_turn._parts``)."""
    made_of = inbound_record.sent(_event_from_wire(json.loads(encode_frame(event.wire))))
    return {part["id"] for one in made_of for part in fabric_turn._parts("s", one)}


@pytest.mark.asyncio
async def test_a_host_knows_each_message_of_a_joined_event_by_its_own_name():
    """Prism 5d297d49ed43: joined messages came under one id made for the join, so a message that came again alone or
    in other company was one nobody knew, and ran again."""
    raws = [update(number, PRIVATE, text=text) for number, text in ((11, "eleven"), (12, "twelve"), (13, "thirteen"))]
    [eleven], [twelve], [thirteen] = [(await read_together([raw]))[0] for raw in raws]
    [first], [second] = (await read_together(raws[:2]))[0], (await read_together(raws[1:]))[0]
    assert names_there(first) == names_there(eleven) | names_there(twelve)
    assert names_there(second) == names_there(twelve) | names_there(thirteen)
    edited = {"update_id": 14, "edited_message": {**raws[0]["message"], "text": "blue", "edit_date": 1_800_000_001}}
    [edit] = (await read_together([edited]))[0]
    assert not names_there(edit) & names_there(eleven)
    assert names_there(edit) <= names_there((await read_together([edited, raws[1]]))[0][0])


def test_an_album_keeps_each_items_file_through_the_link_and_the_hosts_download(tmp_path):
    """A photo that is read again without the rest of its album is the same photo; one that cannot be fetched is in no
    message."""
    def item(number):
        path = tmp_path / f"{number}.png"
        path.write_bytes(b"photo %d" % number)
        return MessageEvent(text="", source=SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, user_id=CHAT),
                            message_id=str(number), message_type=MessageType.PHOTO, media_urls=[str(path)], media_types=["image/png"])

    def arrived(event, missing=()):
        class Client:
            def is_relay_media_url(self, _url):
                return True

            async def download_with_name(self, url, suggested_name=None):
                if url in missing:
                    return None
                here = tmp_path / f"fetched-{uuid.uuid4().hex}"
                here.write_bytes(Path(url.removeprefix("https://c/relay/media")).read_bytes())
                return str(here), suggested_name
        there = _event_from_wire(json.loads(encode_frame(event_to_wire(event, lambda path: f"https://c/relay/media{path}"))))
        asyncio.run(localize_inbound_media(there, Client))
        return [{part["id"] for part in fabric_turn._parts("s", one)} for one in inbound_record.sent(there)]
    alone = [arrived(item(number))[0] for number in (1, 2)]
    album, second = item(1), item(2)
    inbound_record.note_sent(album)
    album.extend_media(second)
    inbound_record.mark_merged(album, second)
    assert arrived(album) == alone
    without = arrived(album, missing=[f"https://c/relay/media{second.media_urls[0]}"])
    assert without[0] == alone[0] and not without[1] & alone[1]


@pytest.mark.parametrize("made_of", ["x", [1], [{"files": "x"}], [{"message_id": "1", "files": [7, -1, "0", True]}]])
def test_a_made_of_that_is_none_costs_no_message(made_of):
    event = _event_from_wire({"text": "hi", "message_id": "1", "media_urls": ["https://x/a"], "made_of": made_of,
                              "source": {"platform": "telegram", "chat_id": CHAT}})
    assert event.text == "hi" and all(one.files == () for one in event._made_of or ())


@pytest.mark.asyncio
async def test_an_acknowledged_command_does_not_confirm_a_text_still_waiting_for_its_photo():
    """A comment in one topic waits for its photo while a command from another topic is taken and acknowledged."""
    inbound = (await read_together([update(9, PRIVATE, text="x")]))[1]
    comment, photo = (inbound._adapter._build_message_event(
        telegram.Update.de_json(update(n, PRIVATE, text=str(n)), None).message, MessageType.TEXT, update_id=n)
        for n in (10, 12))
    offsets = UpdateOffsets(lambda: False)
    offsets.read(None, [10, 11, 12])
    for number in (10, 11, 12):
        offsets.begin(number)
        offsets.end(number)
    offsets.acknowledged(offsets.hand([11]))
    photo.absorb_reply_expected(comment)
    offsets.hand(_update_ids(photo))
    assert offsets.offset(13) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [1, 9])
async def test_a_message_whose_file_cannot_be_shared(fails, monkeypatch):
    """It is tried again while Telegram keeps it. Given up, its sender is told."""
    monkeypatch.setattr("fabric.connector.telegram.inbound.SHARE_AGAIN_S", (0, 0))
    one, taken, kept = build(), [], []

    def share(path):
        kept.append(inbound.offsets.offset(2))
        if len(kept) <= fails:
            raise OSError("no space left")
        return f"http://holder/{Path(path).name}"

    async def take(event):
        taken.append(event)
    inbound = TelegramInbound(one, share, SimpleNamespace(take=take))
    one.send = AsyncMock(return_value=SendResult(success=True))
    inbound.offsets.read(None, [1])
    inbound.offsets.begin(1)
    event = one._build_message_event(
        telegram.Update.de_json(update(1, PRIVATE, text="look"), None).message, MessageType.TEXT, update_id=1)
    event.media_urls, event.media_types = ["/tmp/a.jpg"], ["image/jpeg"]
    inbound.offsets.end(1)
    await one.handle_message(event)
    assert set(kept) == {1}, "Telegram was told to forget it"
    assert len(taken) == (fails == 1)
    assert [call.args[1] for call in one.send.await_args_list] == ([] if taken else [NOT_SHARED_LINE])
    assert inbound.offsets.offset(2) == (1 if taken else 2)


# ---- one reader -----------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_second_reader_is_refused_and_said_once(bot_api, monkeypatch, caplog):
    class Hurried:
        """asyncio, with the adapter's waits between its tries cut short (its heartbeat's 90 s is left alone)."""
        def __getattr__(self, name):
            return getattr(asyncio, name)

        @staticmethod
        async def sleep(seconds, *result):
            seconds = 0.01 if 10 <= seconds <= 60 else seconds
            return await asyncio.sleep(seconds, *result)  # health: allow HX013 -- passes the adapter's own waits on
    monkeypatch.setattr(telegram_platform, "asyncio", Hurried())
    bot_api.reading = True  # another process reads this bot
    holder = Holder(bot_api)
    await holder.server.start("127.0.0.1", 0)
    try:
        await holder.adapter.connect()
        await async_wait_until(lambda: bot_api.refused >= 2, what="two refusals")
        said = [r for r in caplog.records if r.name.startswith("fabric.") and r.levelno >= logging.ERROR]
        assert ["Telegram refused this reader" in r.getMessage() for r in said] == [True]
    finally:
        bot_api.reading = False
        await holder.stop()


@pytest.mark.asyncio
async def test_a_refusal_after_reading_worked_is_said_again(caplog):
    offsets = UpdateOffsets(lambda: False)
    for status in (409, 409, 502, 409, 200, 409):
        await offsets._answer(None, None, status, b'{"ok": true, "result": []}')
    assert caplog.text.count("Telegram refused this reader") == 2


@pytest.mark.asyncio
async def test_a_webhook_is_refused(bot_api, monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.test/telegram")
    holder = Holder(bot_api)
    assert not await holder.adapter.connect()
    assert "Unset TELEGRAM_WEBHOOK_URL" in holder.adapter.fatal_error_message
    await holder.adapter.disconnect()


# ---- a message no link can carry ------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_message_too_large_for_the_link_is_answered_in_its_chat(bot_api, holders, monkeypatch):
    holder = await holders()
    host = await holder.host()
    monkeypatch.setattr("fabric.connector.core.contract.MAX_FRAME_BYTES", 2000)
    sent = bot_api.dm(USER, "x" * 3000)
    await async_wait_until(lambda: bot_api.visible(USER), what="the notice")
    [params] = [params for method, params in bot_api.did() if method == "sendMessage"]
    assert params["text"].replace("\\", "") == TOO_LARGE_LINE
    assert params["reply_parameters"]["message_id"] == sent["message"]["message_id"]
    await async_wait_until(lambda: not bot_api.kept(), what="Telegram to be told")
    assert host.inbound == []
    await host.close()


# ---- outbound: the real relay adapter against the native one --------------------------------------------------------

@pytest_asyncio.fixture
async def relay(bot_api, holders, monkeypatch):
    """(the holder, the gateway's own relay adapter linked to it). The epoch check is FAB-H3's and has its tests."""
    holder = await holders()
    holder.server.outbound = holder.out.handle
    for name, value in {"URL": holder.server.public_url, "PLATFORMS": "telegram", "ID": A, "SECRET": SECRET,
                        "BOT_IDS": json.dumps({"telegram": {"botId": str(BOT_ID)}})}.items():
        monkeypatch.setenv(f"GATEWAY_RELAY_{name}", value)
    assert register_relay_adapter()
    host = platform_registry.create_adapter("relay", PlatformConfig(enabled=True))
    host._transport._to_holder = True  # as platforms.discord.connection: holder makes it
    assert await host.connect()
    host.set_message_handler(AsyncMock(return_value=None))
    yield holder, host
    await host.disconnect()


@pytest_asyncio.fixture
async def native():
    with FakeTelegram() as fake:
        made = build(fake)
        assert await made.connect()
        yield fake, made
        await made.disconnect()


CHAT = str(USER)


async def _edit(one, _folder):
    sent = await one.send(CHAT, "first words")
    assert (await one.edit_message(CHAT, sent.message_id, "first words and **bold**.", finalize=True)).success


async def _file(one, folder, name, send, **kwargs):
    (folder / name).write_bytes(JPEG)
    result = await getattr(one, send)(CHAT, str(folder / name), caption="look", **kwargs)
    assert result.success, result.error


async def _reactions(one, _folder):
    event = MessageEvent(text="q", message_id="90", source=SessionSource(
        platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id=CHAT))
    await one.on_processing_start(event)
    await one.on_processing_complete(event, ProcessingOutcome.SUCCESS)


ACTIONS = {
    "send": lambda one, _: one.send(CHAT, "a *reply* with `code`.", reply_to="90", metadata={"notify": True}),
    "send-long": lambda one, _: one.send(CHAT, "word " * 1500),
    "send-topic": lambda one, _: one.send("-1005", "in a topic", metadata={"thread_id": "9"}),
    "edit": _edit,
    "typing": lambda one, _: one.send_typing(CHAT),
    "react": _reactions,
    "thread_create": lambda one, _: one.create_handoff_thread("-1005", "a new topic"),
    "image": lambda one, folder: _file(one, folder, "chart.jpg", "send_image_file"),
    "document": lambda one, folder: _file(one, folder, "x.bin", "send_document"),
    "document-accented": lambda one, folder: _file(one, folder, "Résumé.pdf", "send_document"),
    "document-non-latin": lambda one, folder: _file(one, folder, "履歴書.pdf", "send_document"),
    "document-long-name": lambda one, folder: _file(
        one, folder, "x.pdf", "send_document", file_name="é" * 130 + ".pdf"),
}


def comparable(calls):
    """The host clears its reaction before it sets the next; natively the next replaces it. Same end."""
    return [(method, params) for method, params in calls
            if not (method == "setMessageReaction" and not params.get("reaction"))]


@pytest.mark.asyncio
async def test_an_action_asks_of_telegram_what_the_native_adapter_asks(bot_api, relay, native, tmp_path):
    """One pair of connections for all of them: connecting is what takes the time."""
    (holder, host), (fake, one) = relay, native
    for name, act in ACTIONS.items():
        for adapter, api in ((one, fake), (holder.adapter, bot_api)):
            adapter._telegram_chat_outbound_slot_until = {}  # the wait between two sends to a chat
            api.calls.clear()
        by_native, by_host = await act(one, tmp_path), await act(host, tmp_path)
        assert comparable(bot_api.did()) == comparable(fake.did()) != [], name
        if name.startswith("send"):
            assert (by_host.success, by_host.message_id) == (True, by_native.message_id), name
        if name == "thread_create":
            assert by_host == by_native == "77"


@pytest.mark.asyncio
async def test_a_message_is_deleted(bot_api, relay):
    _, host = relay
    sent = await host.send(CHAT, "gone soon")
    assert await host.delete_message(CHAT, sent.message_id)
    assert bot_api.visible(CHAT) == []


@pytest.mark.asyncio
async def test_no_edit_is_skipped_or_cut_short(bot_api, relay):
    """Either could be the last one, and the frame does not say so."""
    _, host = relay
    sent = await host.send(CHAT, "one")
    for text in ("one two", "one two three"):
        assert (await host.edit_message(CHAT, sent.message_id, text)).success
    assert [message.text for message in bot_api.visible(CHAT)] == ["one two three"]
    for too_long in ("word " * 1500, "# **x**\n" * 600 + "END"):  # the second fits once it is formatted
        assert not (await host.edit_message(CHAT, sent.message_id, too_long)).success


@pytest.mark.asyncio
async def test_a_send_that_may_have_landed_is_not_sent_again(relay):
    holder, host = relay
    holder.adapter._bot = SimpleNamespace(send_message=AsyncMock(side_effect=telegram.error.TimedOut()))
    answer = await host._transport.send_outbound({"op": "send", "chat_id": CHAT, "content": "maybe"})
    assert (answer["success"], answer["ambiguous"], answer["delivery_uncertain"]) == (False, True, True)
    holder.adapter._bot.send_message.reset_mock()
    assert not (await host._send_with_retry(CHAT, "maybe")).success
    assert holder.adapter._bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_a_lost_answer_stays_in_doubt_when_the_rest_lands(relay):
    holder, host = relay
    landed = SimpleNamespace(message_id=2)
    holder.adapter._bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=[telegram.error.TimedOut(), landed, landed]), send_chat_action=AsyncMock())
    answer = await host._transport.send_outbound({"op": "send", "chat_id": CHAT, "content": "word " * 1500})
    assert holder.adapter._bot.send_message.await_count > 1
    assert (answer["success"], answer["ambiguous"]) == (False, True)


@pytest.mark.asyncio
async def test_an_upload_telegram_puts_off_is_not_reported_as_failed(relay, tmp_path):
    holder, host = relay
    holder.adapter.send_document = AsyncMock(return_value=SendResult(
        success=False, error="flood_control:6", raw_response={"deferred_upload": True, "failure_notice_sent": True}))
    (tmp_path / "a.pdf").write_bytes(b"a")
    result = await host.send_document(CHAT, str(tmp_path / "a.pdf"))
    assert result.success and result.raw_response["ambiguous"]


@pytest.mark.asyncio
async def test_a_path_on_the_holder_is_not_sent(bot_api, relay, tmp_path):
    _, host = relay
    (tmp_path / "private.gif").write_bytes(b"GIF89a")
    answer = await host._transport.send_outbound({
        "op": "send_media", "chat_id": CHAT, "media_kind": "image", "source_url": str(tmp_path / "private.gif")})
    assert not answer["success"]
    assert bot_api.did() == []


@pytest.mark.asyncio
async def test_a_reply_to_a_marked_id_reaches_the_message(bot_api, relay):
    _, host = relay
    assert (await host.send(CHAT, "yes", reply_to="90~0123456789ab")).success
    [(_, params)] = bot_api.did()
    assert params["reply_parameters"]["message_id"] == 90


@pytest.mark.asyncio
async def test_without_a_connection_the_host_is_told_so(relay):
    holder, host = relay
    holder.adapter._bot = None
    assert "network connection to Telegram is down" in (await host.send(CHAT, "x")).error
    assert (await host._transport.send_outbound({"op": "pin", "chat_id": CHAT}))["error"] == "unsupported op pin"


@pytest.mark.asyncio
async def test_a_tap_goes_back_to_the_host_that_asked(bot_api, relay):
    holder, host = relay
    result = await host.send_clarify(CHAT, "Which one?", ["red", "blue"], "q1", "key")
    assert result.success, result.error
    red, blue, _other = bot_api.buttons(CHAT)
    assert (red["text"], blue["text"]) == ("red", "blue")
    answers = []
    host._consume_prompt_response = AsyncMock(side_effect=lambda event: answers.append(event) or True)

    async def deliver(inbound):
        assert await holder.server.deliver(A, inbound.wire)
    holder.own.take = deliver
    bot_api.callback(USER, USER, blue["message_id"], blue["callback_data"])
    await async_wait_until(lambda: answers and bot_api.calls_of("answerCallbackQuery"), what="the answer")
    [event] = answers
    assert event.prompt_response["option_id"] == "c1"
    assert (event.source.user_id, event.source.chat_id, event.source.chat_type) == (CHAT, CHAT, "dm")
    assert host._source_session_key(event.source) == f"agent:main:telegram:dm:{CHAT}"


@pytest.mark.asyncio
async def test_a_tap_by_someone_not_allowed_reaches_no_host(bot_api, relay, monkeypatch):
    holder, host = relay
    await host.send_clarify(CHAT, "Which one?", ["red", "blue"], "q1", "key")
    holder.own.take = AsyncMock()
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "7")
    button = bot_api.buttons(CHAT)[0]
    bot_api.callback(USER, USER, button["message_id"], button["callback_data"])
    await async_wait_until(lambda: bot_api.calls_of("answerCallbackQuery"), what="the refusal")
    holder.own.take.assert_not_awaited()


# ---- the switch -----------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_adapter_without_the_connector_confirms_as_before(bot_api, native):
    """Off is today's path: nothing builds a TelegramInbound, and the adapter's own offset confirms at once."""
    fake, one = native
    assert type(one._app).__name__ == "TelegramApplication"
    one.set_message_handler(AsyncMock(return_value=None))
    fake.dm(USER, "hello")
    await async_wait_until(lambda: not fake.kept(), what="the native confirmation")
