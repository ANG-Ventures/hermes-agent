"""One typed ``/approve`` gives one gateway restart, and only of this gateway.

The real ``/approve`` handler answers the real ``gateway_restart`` prompt. Only the final restart signal is a stub: every
test counts its calls.
"""

import asyncio
import json
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from approval import gate
from approval.gateway_wait import _ApprovalEntry
from fabric.connector.buffer import Buffer
from fabric.connector.core import ConnectorServer
from fabric.connector.discord.inbound import DiscordInbound
from fabric.connector.discord.outbound import DiscordOutbound
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.relay.ws_transport import _event_from_wire
from gateway.session import SessionSource
from gateway.session_identity import RoutingIdentity
from tests.fabric import test_connector_inbound as inbound_tests
from tests.fabric.test_connector_inbound import DMChannel, message
from tests.tools.test_gateway_restart_tool import _Chat

adapter = inbound_tests.adapter
discord_types = inbound_tests.discord_types


def _typed(text, message_id, user="77", topic=None, bot=None):
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm", user_id=user, thread_id=topic)
    if bot:
        source._identity = RoutingIdentity(bot, bot, Path("/x"), Path("/x"), multiplexed=False)
    return MessageEvent(text=text, source=source, message_id=message_id)


class _Gateway:
    """One boot of the gateway: its own runner and coordinator over the same home."""

    def __init__(self, home, monkeypatch, boot, restarts, topic=None, **chat):
        monkeypatch.setattr("approval.context._get_approval_timeout", lambda: 1)
        self.chat = _Chat(home, monkeypatch, **chat)
        self.runner = self.chat.runner
        if topic:
            self.chat.source.thread_id = topic
            self.chat.key = self.runner.session_store.get_or_create_session(self.chat.source).session_key
            self.runner._running_agents[self.chat.key] = object()
        self.runner._current_boot_id = lambda: f"{boot}:1.0"
        self.runner.request_restart = lambda **_kw: restarts.append(boot) or True
        self.runner._reconcile_deferred_restarts_at_boot()

    async def turn(self, *answers):
        """The agent asks for a restart, *answers* arrive while it waits, and the turn ends. Returns
        ``(the tool's result, the replies to the answers)``."""
        replies = []

        def deliver(data):
            for answer in answers:
                event = answer(data["request_id"]) if callable(answer) else answer
                replies.append(asyncio.run(self.runner._handle_approve_command(event)))

        self.chat._ask = deliver
        out = await asyncio.to_thread(self.chat.call)
        key, runner = self.chat.key, self.runner
        generation = runner._begin_session_run_generation(key)
        runner._release_running_agent_state(key, run_generation=generation)
        self.chat.adapter.acknowledge_response_delivery(key, generation=generation)
        await asyncio.gather(*runner._background_tasks)
        runner._running_agents[key] = object()  # the next turn
        return out, replies


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["/approve", "/approve always"])
async def test_a_redelivered_approve_restarts_nothing_after_the_restart_it_gave(tmp_path, monkeypatch, word):
    restarts = []
    out, _ = await _Gateway(tmp_path, monkeypatch, 1, restarts).turn(_typed(word, "900"))
    assert out["status"] == "filed" and restarts == [1]

    after = _Gateway(tmp_path, monkeypatch, 2, restarts)
    out, [reply] = await after.turn(_typed(word, "900"))
    assert restarts == [1]
    assert "Nothing was filed" in out["error"] or "not filed" in out["error"]
    assert "already used" in reply

    out, _ = await after.turn(_typed(word, "900"), _typed(word, "901"))  # a new message is a new approval
    assert out["status"] == "filed" and restarts == [1, 2]


@pytest.mark.asyncio
async def test_a_redelivered_approve_routed_to_another_topic_is_still_used(tmp_path, monkeypatch):
    """Topic-mode DMs route a message without a thread to the newest topic, which may differ on redelivery."""
    restarts = []
    await _Gateway(tmp_path, monkeypatch, 1, restarts, topic="111").turn(_typed("/approve", "900", topic="111"))
    assert restarts == [1]

    after = _Gateway(tmp_path, monkeypatch, 2, restarts, topic="222")
    _, [reply] = await after.turn(_typed("/approve", "900", topic="222"))
    assert restarts == [1] and "already used" in reply


@pytest.mark.asyncio
async def test_the_same_message_id_from_another_bot_is_another_approval(tmp_path, monkeypatch):
    restarts = []
    for boot, bot in enumerate(("default", "coder"), 1):  # Telegram numbers each bot's DM messages separately
        await _Gateway(tmp_path, monkeypatch, boot, restarts).turn(_typed("/approve", "900", bot=bot))
    assert restarts == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("args,restarted,command_result", [
    ("{restart}", [1], None),  # the restart it names, not the older command
    ("all {command}", [], None),  # names only the command, so it may not take the restart along
    ("all", [1], "once"),
])
async def test_with_a_command_ahead_an_approve_settles_what_it_names(
        tmp_path, monkeypatch, args, restarted, command_result):
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    command = _ApprovalEntry({"command": "rm -rf build", "request_id": "c0" * 16})

    def answer(request_id):
        gate._gateway_queues[gateway.chat.key].insert(0, command)
        return _typed("/approve " + args.format(restart=request_id, command="c0" * 16), "900")

    await gateway.turn(answer)
    assert restarts == restarted and command.result == command_result


@pytest.mark.asyncio
async def test_an_approve_that_answered_a_command_does_not_come_back_as_a_restart(tmp_path, monkeypatch):
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    command = _ApprovalEntry({"command": "rm -rf build"})
    gate._gateway_queues[gateway.chat.key] = [command]
    await gateway.runner._handle_approve_command(_typed("/approve", "900"))
    assert command.result == "once"

    _, [reply] = await gateway.turn(_typed("/approve", "900"))
    assert "already used" in reply and restarts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["other-gateway", "session other-gateway", "all other-gateway", "0123abcd"])
async def test_an_approve_that_names_something_else_restarts_nothing(tmp_path, monkeypatch, args):
    restarts = []
    out, [reply] = await _Gateway(tmp_path, monkeypatch, 1, restarts).turn(_typed(f"/approve {args}", "900"))
    assert restarts == [] and "not filed" in out["error"]
    assert "only this gateway" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["", "once", "session", "all", "{request_id}"])
async def test_an_approve_that_names_this_request_or_nothing_restarts_once(tmp_path, monkeypatch, args):
    restarts = []
    await _Gateway(tmp_path, monkeypatch, 1, restarts).turn(
        lambda request_id: _typed("/approve " + args.format(request_id=request_id), "900"))
    assert restarts == [1]


@pytest.mark.asyncio
async def test_an_approve_whose_use_cannot_be_recorded_restarts_nothing(tmp_path, monkeypatch):
    def full(*_args, **_kw):
        raise OSError("no space left on device")

    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    monkeypatch.setattr("gateway.typed_restart_approval.atomic_json_write", full)
    _, [reply] = await gateway.turn(_typed("/approve", "900"))
    assert restarts == [] and "could not be recorded" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("damaged", [
    '{"telegram', "[]", "null", '"x"', '{"k": 1}', '{"k": {}}', '{"k": {"at": "soon"}}', '{"k": {"at": true}}',
    pytest.param('{"k": {"at": 1' + "0" * 309 + "}}", id="at is over the largest float"),
    '{"k": {"at": -1e309}}', '{"k": {"at": 1e309}}', '{"k": {"at": NaN}}'])
async def test_an_unreadable_record_of_uses_refuses_a_restart_but_not_a_command(tmp_path, monkeypatch, caplog, damaged):
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    used = tmp_path / "gateway" / "used_approvals.json"
    used.parent.mkdir(exist_ok=True)
    used.write_text(damaged)
    _, [reply] = await gateway.turn(_typed("/approve", "900"))
    assert restarts == [] and "could not be recorded" in reply
    assert [str(used) in r.getMessage() for r in caplog.records if r.name == "gateway.typed_restart_approval"] == [True]

    command = _ApprovalEntry({"command": "rm -rf build"})
    gate._gateway_queues[gateway.chat.key] = [command]
    await gateway.runner._handle_approve_command(_typed("/approve", "901"))
    assert command.result == "once" and used.read_text() == damaged


async def _slash_through_the_holder(adapter, expired):
    """``/approve`` as Discord's slash command in the DM, as the holder's connector writes it on the link."""
    held, frames = adapter(), []
    chats = Buffer()
    out = DiscordOutbound(held, ConnectorServer(lambda _gateway: []), chats=chats)

    async def sink(inbound):
        frames.append(json.dumps(inbound.wire))
        chats.add(("discord", inbound.session_key, "123"), inbound.wire)  # as the holder keeps what it takes
        if not expired:
            await out.handle(None, {"action": {"op": "send", "chat_id": "123", "content": "ok", "reply_to": "5555"}})
    DiscordInbound(held, str, out.answering(sink))
    interaction = SimpleNamespace(
        id=5555, channel=DMChannel(123), channel_id=123, guild_id=None, guild=None, response=AsyncMock(),
        user=SimpleNamespace(id=77, name="ace", display_name="Ace", bot=False), edit_original_response=AsyncMock())
    if expired:
        interaction.response.defer.side_effect = type("NotFound", (Exception,), {"code": 10062, "status": 404})()
    await held._run_simple_slash(interaction, "/approve")
    [frame] = frames
    return frame


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_a_slash_approve_the_holder_gives_again_after_the_restart_restarts_nothing(
        tmp_path, monkeypatch, adapter, expired):
    """The holder keeps a command until the gateway acknowledged it, so one that restarted first gets it again."""
    frame, restarts = await _slash_through_the_holder(adapter, expired), []
    replies = []
    for boot in (1, 2):
        gateway = _Gateway(tmp_path, monkeypatch, boot, restarts, platform=Platform.DISCORD)
        replies += (await gateway.turn(_event_from_wire(json.loads(frame))))[1]
    assert restarts == [1] and "already used" in replies[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_again", ["_dispatch_incoming_message", "_dispatch_recovered_message"])
async def test_the_discord_adapters_history_sweeps_never_dispatch_a_slash_command(adapter, read_again):
    """Why a slash command on the gateway's own connection needs no record: nothing here gives it a second time. That
    Discord's session does not either is ``tests/e2e/core/platforms/test_discord_slash_not_replayed.py``."""
    made = adapter()
    made.handle_message = AsyncMock()
    for id, kind, dispatched in ((5001, "chat_input_command", 0), (5002, "default", 1)):
        await getattr(made, read_again)(message(DMChannel(123), id=id, user=77, text="/approve", kind=kind))
        assert made.handle_message.await_count == dispatched


def _slack_command(text="/approve", trigger="13345224609.738474920.8088930838d88f008e0"):
    from plugins.platforms.slack.adapter import SlackAdapter

    made = SlackAdapter(PlatformConfig(enabled=True, token="xoxb-synthetic"))
    command, _, args = text.partition(" ")
    return made, made._handle_slash_command({
        "command": command, "text": args, "user_id": "77", "channel_id": "123", "trigger_id": trigger})


def _signal_message(text="/approve", at=1700000000000):
    from plugins.platforms.signal.adapter import SignalAdapter

    made = SignalAdapter(PlatformConfig(enabled=True, extra={"account": "+15550000000"}))
    return made, made._handle_envelope({"envelope": {
        "sourceNumber": "123", "timestamp": at, "dataMessage": {"timestamp": at, "message": text}}})


def _simplex_message(text="/approve", shared="ZVRUSUlFblhnQzBaZHFqMA==", row=8):
    from plugins.platforms.simplex.adapter import SimplexAdapter

    made = SimplexAdapter(PlatformConfig(enabled=True))
    made._enqueue_text_event = lambda event: made._background_tasks.add(asyncio.ensure_future(made.handle_message(event)))
    return made, made._handle_event({"resp": {"type": "newChatItems", "chatItems": [{
        "chatInfo": {"type": "direct", "contact": {"contactId": 123, "localDisplayName": "ace"}},
        "chatItem": {"chatDir": {"type": "directRcv"}, "meta": {"itemId": row, "itemSharedMsgId": shared},
                     "content": {"type": "rcvMsgContent", "msgContent": {"type": "text", "text": text}}}}]}})


async def _given(made, delivery):
    """The event the real adapter *made* hands the gateway for one *delivery* from its platform."""
    made.handle_message = AsyncMock()
    await delivery
    await asyncio.gather(*made._background_tasks)
    [call] = made.handle_message.await_args_list
    assert call.args[0].message_id is None  # nothing replies to it, reacts to it or stores it as a message id
    return call.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,deliver,another,chat", [
    ("slack", _slack_command, {"trigger": "13345224610.738474920.1"}, {"chat_type": "group"}),
    ("signal", _signal_message, {"at": 1700000000001}, {"user": "123", "admins": ("123",)}),
    ("simplex", _simplex_message, {"shared": "S1MwU053NmpWZWVLZHdqMA=="}, {"user": "123", "admins": ("123",)}),
    ("simplex", partial(_simplex_message, shared=None), {"row": 9}, {"user": "123", "admins": ("123",)}),
], ids=["slack slash", "signal", "simplex", "simplex without a shared id"])
async def test_an_approve_without_a_message_id_given_again_after_the_restart_restarts_nothing(
        tmp_path, monkeypatch, platform, deliver, another, chat):
    restarts, replies = [], []
    for boot, same in ((1, {}), (2, {}), (3, another)):
        event = await _given(*deliver(**same))
        gateway = _Gateway(tmp_path, monkeypatch, boot, restarts, platform=Platform(platform), **chat)
        replies += (await gateway.turn(event))[1]
    assert restarts == [1, 3] and "already used" in replies[1]


@pytest.mark.asyncio
async def test_a_denial_restarts_nothing(tmp_path, monkeypatch):
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    monkeypatch.setattr(gateway.runner, "_handle_approve_command", gateway.runner._handle_deny_command)
    out, _ = await gateway.turn(_typed("/deny other-gateway", "900"))
    assert restarts == [] and "not approved" in out["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sender,count", [("88", 1), ("77", 0)])
async def test_the_chats_admin_list_decides_even_over_the_configured_owner(tmp_path, monkeypatch, sender, count):
    """Meant: where the chat lists admins, that list is who may restart (the prompt says so). ``owner_reach.owner_ids``
    is the fallback for a chat with no list."""
    monkeypatch.setattr("hermes_cli.config.read_host_root_config",
                        lambda: {"gateway": {"owner_reach": {"owner_ids": {"telegram": "77"}}}})
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts, admins=("88",), user="88")
    await gateway.turn(_typed("/approve", "900", user=sender))
    assert len(restarts) == count
