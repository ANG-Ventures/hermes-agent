"""The adapters that ask for a key before ``handle_message`` does, while no chat can be looked up (t_0458b8aa)."""
import hashlib
import hmac
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway import ask_taps
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.parked_route_refusal import PARKED_ROUTE_NOTICE
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, SessionStore
from plugins.platforms.discord import ask_buttons
from tests.discord.test_restart_backfill import _build_adapter_with_store, _FakeAuthor, _FakeChannel, _make_msg
from tests.gateway.test_discord_ask_buttons import OTHER, OWNER, _ask, _question, _source, _tap
from tests.gateway.test_discord_ask_buttons import _adapter as discord
from tests.waiting import async_wait_until
from hermes_cli import conversations


def _raise(*args, **kwargs):
    raise conversations.ConversationStoreUnavailable("gone")


@pytest.fixture
def outage(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    return lambda: monkeypatch.setattr(conversations, "conversation_key", _raise)


def ready(adapter):
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="n"))
    adapter.gateway_runner = SimpleNamespace(_thread_metadata_for_source=lambda source: None)
    adapter.set_message_handler(AsyncMock())
    return adapter


async def told(adapter):
    await async_wait_until(lambda: adapter.send.await_count, what="the notice")
    await async_wait_until(lambda: not adapter._background_tasks, what="no other notice")
    assert [call.args[1] for call in adapter.send.await_args_list] == [PARKED_ROUTE_NOTICE]
    adapter._message_handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["text", "photo"])
async def test_telegram_text_and_photo(outage, kind):
    from plugins.platforms.telegram.adapter import TelegramAdapter

    adapter = ready(TelegramAdapter(PlatformConfig(enabled=True, token="t")))
    event = MessageEvent(text="hi", source=SessionSource(Platform.TELEGRAM, "7", user_id="7"), message_id="1")
    outage()
    if kind == "text":
        adapter._enqueue_text_event(event)
    else:
        event.message_type, event.media_urls = MessageType.PHOTO, ["/x.jpg"]
        await adapter._route_photo_event(SimpleNamespace(media_group_id=None), event)
    await told(adapter)
    assert not adapter._pending_text_batches and not adapter._pending_photo_batches


@pytest.mark.asyncio
async def test_slack_slash_command_and_a_reply_in_a_thread_of_ours(outage, tmp_path):
    from plugins.platforms.slack.adapter import SlackAdapter

    adapter = ready(SlackAdapter(PlatformConfig(enabled=True, token="xoxb-t")))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    adapter.set_session_store(store)
    store.get_or_create_session(adapter._thread_session_source("C1", "17.1", "U1", "", "group"))
    outage()
    assert adapter._has_active_session_for_thread("C1", "17.1", "U1")  # goes on, and is refused out loud
    assert not adapter._has_active_session_for_thread("C1", "18.1", "U1")
    await adapter._handle_slash_command({"command": "/usage", "text": "", "user_id": "U1", "channel_id": "D1"})
    await told(adapter)


@pytest.mark.asyncio
async def test_raft(outage):
    from tests.gateway.test_raft_adapter import _make_adapter

    adapter = ready(_make_adapter())
    outage()
    await adapter.handle_message(MessageEvent(text="hi", source=SessionSource(Platform("raft"), "r", user_id="u")))
    await told(adapter)


@pytest.mark.asyncio
async def test_a_discord_tap_leaves_its_question_open(outage):
    adapter = ready(discord())
    buttons = await _ask(adapter, _question())
    outage()
    tap = _tap(buttons[0])
    await ask_buttons.handle_interaction(adapter, tap)
    tap.followup.send.assert_awaited_once()
    assert not adapter._background_tasks  # one notice: the chat is not asked to send a tap again
    adapter.send.assert_not_awaited()
    tap.message.edit.assert_not_awaited()
    assert list(adapter._asks_dir.glob("*.json"))


def test_a_discord_question_whose_owner_cannot_be_checked_is_typed(outage):
    adapter = discord(ask_owner_id=OWNER)
    bot = _source(user_id=OTHER, is_bot=True)
    assert ask_taps.tap_owner(adapter, bot) == OWNER
    outage()
    assert ask_taps.tap_owner(adapter, bot) is None


def test_the_discord_sweep_does_not_read_an_outage_as_a_new_chat(outage, tmp_path):
    adapter, _store, _db = _build_adapter_with_store(tmp_path)
    message = _make_msg(5, channel=_FakeChannel(9, []), author=_FakeAuthor(1))
    assert adapter._resolve_session_id_for_message(message) is None
    outage()
    with pytest.raises(conversations.ConversationStoreUnavailable):
        adapter._resolve_session_id_for_message(message)


@pytest.mark.asyncio
async def test_a_webhook_is_answered_with_an_error_and_its_retry_is_taken(outage, monkeypatch):
    from gateway.platforms.webhook import WebhookAdapter
    from tests.gateway.fixtures.webhook_route_authority import mount_authority

    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        "secret": "s", "routes": {"fixture": {"prompt": "{text}", "deliver": "log"}}}))
    app = web.Application()
    mount_authority(app, adapter)
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    body = b'{"text": "hi"}'
    headers = {"X-GitHub-Delivery": "one",
               "X-Hub-Signature-256": "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()}
    async with TestClient(TestServer(app)) as client:
        with monkeypatch.context() as during:
            during.setattr(conversations, "conversation_key", _raise)
            assert (await client.post("/webhooks/fixture", data=body, headers=headers)).status >= 500
        assert (await client.post("/webhooks/fixture", data=body, headers=headers)).status == 202


@pytest.mark.asyncio
async def test_a_relay_frame_is_not_acknowledged(monkeypatch):
    """Raised, the transport withholds the ACK and the connector gives the frame again."""
    from gateway.platforms import webhook_ingress
    from gateway.relay import inbound_admission

    async def admit(adapter, event):
        _raise()

    monkeypatch.setattr(webhook_ingress, "admit_producer", admit)
    event = MessageEvent(text="hi", source=SessionSource(Platform.TELEGRAM, "7", user_id="7"))
    with pytest.raises(conversations.ConversationStoreUnavailable):
        await inbound_admission._admit(SimpleNamespace(), SimpleNamespace(), event)
