"""The third reader's faults of the Discord holder mode (card t_d08cfd84, his numbers): the real holder and its Discord
adapter, a real link, and the real gateway runner with its relay adapter. Only Discord and the model call are fake."""

import asyncio
import contextlib
import json
import socket
import sys
import threading
import time
import urllib.error
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import hermes_yaml as yaml

import gateway.relay.media as relay_media
from gateway.relay import begun_commands
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.relay.adapter import RelayAdapter
from gateway.relay.holder_link import framed
from gateway.relay.holder_switch import discord_holder
from gateway.relay.ws_transport import WebSocketRelayTransport
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from persistence.core.errors import AuthorityRefusal
from tests.fabric import test_connector_inbound as inbound_tests
from tests.fabric import test_connector_outbound as outbound_tests
from tests.fabric.test_connector_inbound import (
    HOST, SECRET, Buffer, DiscordHolder, DMChannel, HolderSettings, discord_descriptor, message)
from tests.gateway.relay.test_relay_native_turn_lifecycle import _admission_failing, _stub_model
from tests.waiting import async_wait_until

adapter, discord_types, pages = inbound_tests.adapter, inbound_tests.discord_types, inbound_tests.pages
fake_types = outbound_tests.fake_types
_ids = iter(range(5000, 9000))  # of all holders: a message id is never used again
PDF = b"%PDF-1.4 synthetic\n"


def _shorter(monkeypatch, **seconds):
    """Waits cut short. One the code does not have (the commit before the fix) is no error: the test then says what
    goes wrong there."""
    for name, value in seconds.items():
        module, _, constant = name.partition("__")
        with contextlib.suppress(ImportError, AttributeError):
            monkeypatch.setattr(f"{MODULES[module]}.{constant}", value)


MODULES = {"media": "gateway.relay.media", "peer": "gateway.relay.holder_peer", "access": "gateway.relay.holder_access",
           "server": "fabric.connector.core.server"}


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as free:
        return free.getsockname()[1]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """The gateway's home. Its settings name the holder on ``home.port``."""
    made = SimpleNamespace(path=tmp_path / "home", port=free_port())
    made.path.mkdir()
    made.url = f"http://127.0.0.1:{made.port}"
    monkeypatch.setenv("HERMES_HOME", str(made.path))
    monkeypatch.setenv("GATEWAY_RELAY_SECRET", SECRET)

    def settings(**discord):
        (made.path / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {
            "connection": "holder", "holder": {"url": made.url, "bot_id": "999", "gateway_id": HOST}, **discord}}}))
    settings()
    made.settings = settings
    assert discord_holder() is not None
    return made


class Discord(outbound_tests.FakeDiscord):
    """And the DMs of users 42 (channel 11) and 77 (channel 17)."""

    def __init__(self):
        super().__init__()
        for id, user in ((11, 42), (17, 77)):
            self.channels[id] = outbound_tests.fake_channel(self, DMChannel, id)
            self.channels[id].recipient = SimpleNamespace(id=user)

    def said(self, id):
        return [posted.content for posted in self.channels[id].posted.values()]


@asynccontextmanager
async def holding(adapter, folder, port, **extra):
    """A holder process's insides, on a file in *folder*."""
    held = adapter(**extra)
    held._client, held.disconnect = Discord(), AsyncMock()

    async def connect():
        held._derive_connect_gates()
        return True
    held.connect = connect
    folder.mkdir(exist_ok=True)
    made = DiscordHolder(held, HolderSettings(f"http://127.0.0.1:{port}", "999", HOST), SECRET,
                         Buffer(path=folder / "holder-999.db"))
    held._wire_plugin_handlers(held._client)
    made.adapter, made.discord, made.ids = held, held._client, _ids

    async def types(text, channel=11, user=42, **fields):
        where = made.discord.channels[channel]
        assert await held._dispatch_incoming_message(
            message(where, id=next(made.ids), user=user, text=text, **fields)) in (True, False, None)
    made.types = types
    running = asyncio.ensure_future(made.run())
    await async_wait_until(lambda: made.server._runner is not None or running.done(), what="the holder listens")
    try:
        yield made
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def dialling(port, instance="", **options):
    made = WebSocketRelayTransport(
        f"ws://127.0.0.1:{port}/relay", "discord", "999", gateway_id=HOST, upgrade_secret=SECRET, reconnect=True,
        reconnect_backoff_s=0.05, reconnect_max_backoff_s=0.05, to_holder=True, **options)
    if instance:
        made.instance = instance
    return made


@asynccontextmanager
async def gateway(tmp_path, port, name="first", expect_link=True):
    """A gateway on *port*. ``turns`` is the text of every model turn."""
    from gateway.session_authority import initialize_session_authority

    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / f"sessions-{name}"))
    authority = await initialize_session_authority(runner, profile_id="default", instance_id=f"third-reader-{name}")
    made = RelayAdapter(PlatformConfig(enabled=True), discord_descriptor(2000, ["send"]), dialling(port, name))
    made.gateway_runner = runner
    runner.adapters[Platform.RELAY] = made
    runner._wire_adapter_handlers(made)
    made.runner = runner
    try:
        connecting = asyncio.ensure_future(made.connect())
        if expect_link:
            assert await connecting
        yield made
        connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)
    finally:
        await made.disconnect()
        authority.persistence.close()


# ---- 1: who may talk ------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("where", [".env", "config.yaml"])
async def test_who_may_talk_is_what_the_gateways_settings_say_now(adapter, home, tmp_path, monkeypatch, where):
    """The holder's copy of the settings names 42. So do the gateway's, until 42 is taken off and 77 put on there."""
    monkeypatch.delenv("DISCORD_ALLOW_ALL_USERS")
    monkeypatch.delenv("DISCORD_ALLOWED_USERS", raising=False)

    def allow(user):
        if where == ".env":
            (home.path / ".env").write_text(f"DISCORD_ALLOWED_USERS={user}\n")
        else:
            home.settings(allow_from=[user])
    allow("42")
    async with holding(adapter, tmp_path / "holder", home.port, allow_from=["42"]) as held, \
            gateway(tmp_path, home.port) as made:
        turns = _stub_model(made.runner, monkeypatch)
        await held.types("from 42")
        await async_wait_until(lambda: turns == ["from 42"], timeout=20, what="the turn of 42")
        allow("77")
        await held.types("removed")  # at once: the holder was told nothing yet
        await async_wait_until(lambda: held.adapter._is_allowed_user("77"), timeout=15, what="the holder is told")
        await held.types("approved", channel=17, user=77)
        await async_wait_until(lambda: "approved" in turns, timeout=20, what="the turn of 77")
        assert turns == ["from 42", "approved"] and not held.adapter._is_allowed_user("42")


@pytest.mark.asyncio
async def test_a_message_the_holder_kept_from_a_person_removed_meanwhile_is_not_run(
        adapter, home, tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_ALLOW_ALL_USERS")
    monkeypatch.delenv("DISCORD_ALLOWED_USERS", raising=False)
    (home.path / ".env").write_text("DISCORD_ALLOWED_USERS=77\n")
    async with holding(adapter, tmp_path / "holder", home.port, allow_from=["42", "77"]) as held:
        await held.types("typed while the gateway was away")
        await held.types("mine too", channel=17, user=77)
        await async_wait_until(lambda: len(held._buffer.chats()) == 2, what="both are held")
        async with gateway(tmp_path, home.port) as made:
            turns = _stub_model(made.runner, monkeypatch)
            await async_wait_until(lambda: not held._buffer.chats(), timeout=20, what="nothing is held")
            await async_wait_until(lambda: "mine too" in turns, timeout=20, what="the turn of 77")
            await held.types("and this", channel=17, user=77)  # a whole turn later the other one had its time to run
            await async_wait_until(lambda: "and this" in turns, timeout=20, what="the next turn of 77")
            assert turns == ["mine too", "and this"]


@pytest.mark.asyncio
async def test_a_button_pressed_by_a_person_removed_meanwhile_answers_nothing(adapter, home, tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_ALLOW_ALL_USERS")
    monkeypatch.delenv("DISCORD_ALLOWED_USERS", raising=False)
    (home.path / ".env").write_text("DISCORD_ALLOWED_USERS=77\n")
    async with holding(adapter, tmp_path / "holder", home.port, allow_from=["42", "77"]), \
            gateway(tmp_path, home.port) as made:
        pressed = []

        async def consume(event):
            pressed.append(event.source.user_id)
            return True
        monkeypatch.setattr(made, "_consume_prompt_response", consume)
        for user in ("42", "77"):
            await made._on_inbound(MessageEvent(
                text="/approve", message_id=f"press-{user}", prompt_response={"prompt_id": "p", "option_id": "approve"},
                source=SessionSource(platform=Platform.DISCORD, chat_id="11", chat_type="dm", user_id=user)))
        assert pressed == ["77"]


@pytest.mark.asyncio
async def test_a_restarted_holder_still_goes_by_what_the_gateway_said(adapter, home, tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_ALLOW_ALL_USERS")
    monkeypatch.delenv("DISCORD_ALLOWED_USERS", raising=False)
    (home.path / ".env").write_text("DISCORD_ALLOWED_USERS=77\n")
    async with holding(adapter, tmp_path / "holder", home.port, allow_from=["42"]) as held, \
            gateway(tmp_path, home.port):
        await async_wait_until(lambda: held.adapter._is_allowed_user("77"), timeout=15, what="the holder is told")
        assert not held.adapter._is_allowed_user("42")
    async with holding(adapter, tmp_path / "holder", free_port(), allow_from=["42"]) as held:
        assert held.adapter._is_allowed_user("77") and not held.adapter._is_allowed_user("42")


@pytest.mark.asyncio
async def test_an_account_name_put_on_the_list_later_is_heard(adapter, home, tmp_path, monkeypatch):
    """The holder began with ids alone, so Discord lists no members to it. Its look-up dropped the name."""
    monkeypatch.delenv("DISCORD_ALLOW_ALL_USERS")
    monkeypatch.delenv("DISCORD_ALLOWED_USERS", raising=False)
    (home.path / ".env").write_text("DISCORD_ALLOWED_USERS=42,alice\n")

    def called(id, name, **names):
        return SimpleNamespace(**{"id": id, "name": name, "display_name": name, "global_name": name, "bot": False, **names})
    async with holding(adapter, tmp_path / "holder", home.port, allow_from=["42"]) as held:
        held.discord.guilds = [SimpleNamespace(name="guild", members=[], member_count=9)]  # no intent, no members
        async with gateway(tmp_path, home.port) as made:
            turns = _stub_model(made.runner, monkeypatch)
            await async_wait_until(lambda: held.adapter._username_resolved_ids == set() and held._access._word, timeout=15,
                                   what="the holder is told")
            await held.types("no alice", channel=17, user=78, author=called(78, "bob", display_name="alice"))
            await held.types("from alice", channel=17, user=77, author=called(77, "Alice"))
            await async_wait_until(lambda: turns, timeout=20, what="the turn of alice")
            assert turns == ["from alice"]


@pytest.mark.asyncio
async def test_a_dm_comes_with_the_roles_its_sender_has(adapter, home, tmp_path, monkeypatch):
    """A DM's author has no roles on it. The holder named every role on the list, and one the sender never had counted."""
    monkeypatch.delenv("DISCORD_ALLOW_ALL_USERS")
    monkeypatch.setattr("plugins.platforms.discord.adapter_authorization._read_dm_role_auth_guild", lambda: 1)
    (home.path / ".env").write_text("DISCORD_ALLOWED_ROLES=200\n")  # 100 was taken off meanwhile
    async with holding(adapter, tmp_path / "holder", home.port, allowed_roles=["100", "200"]) as held:
        has = {42: 100, 77: 200}
        held.discord.get_guild = lambda _id: SimpleNamespace(
            id=1, get_member=lambda user: SimpleNamespace(roles=[SimpleNamespace(id=has[user]), SimpleNamespace(id=7)]))
        await held.types("had 100")
        await held.types("has 200", channel=17, user=77)
        assert [one.event["admitted_by"] for one in held._buffer.unacked(held._buffer.chats())] == [
            {"roles": ["100"]}, {"roles": ["200"]}]
        async with gateway(tmp_path, home.port) as made:
            turns = _stub_model(made.runner, monkeypatch)
            await async_wait_until(lambda: turns and not held._buffer.chats(), timeout=20, what="nothing is held")
            assert turns == ["has 200"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed, runs", [("12", True), ("#channel", True), ("77", False)])
async def test_a_channel_taken_off_the_list_meanwhile_lets_nobody_talk(
        adapter, home, tmp_path, monkeypatch, allowed, runs):
    """With no user and no role listed, the allowed channels say who may talk. Any list of them let every channel in."""
    monkeypatch.delenv("DISCORD_ALLOW_ALL_USERS")
    home.settings(allowed_channels=["12"])
    async with holding(adapter, tmp_path / "holder", home.port, allowed_channels=["12"]) as held:
        await held.types("typed in 12", channel=12)
        home.settings(allowed_channels=[allowed])
        async with gateway(tmp_path, home.port) as made:
            turns = _stub_model(made.runner, monkeypatch)
            await async_wait_until(lambda: not held._buffer.chats(), timeout=20, what="nothing is held")
            home.settings(allowed_channels=["12"])
            await held.types("and this", channel=12)
            await async_wait_until(lambda: "and this" in turns, timeout=20, what="the next turn")
            assert turns == ["typed in 12"] * runs + ["and this"]


# ---- 2 and 3: attachments -------------------------------------------------------------------------------------------

def _document():
    return SimpleNamespace(filename="notes.pdf", content_type="application/pdf", size=len(PDF),
                           url="https://cdn.invalid/x")


def _files(monkeypatch, made):
    """What the turns of *made* find in their files."""
    found = []

    async def turn(event, *_args, **_kwargs):
        from gateway.session_results import execution_result

        found.append((event.text, [Path(path).read_bytes() for path in event.media_urls]))
        execution_result.get()["result"] = {"final_response": "done", "messages": []}
        return "done"
    monkeypatch.setattr(made.runner, "_handle_message_with_agent", turn)
    return found


@pytest.mark.asyncio
async def test_a_file_whose_download_fails_is_fetched_again_while_the_holder_has_it(
        adapter, home, tmp_path, monkeypatch):
    """2. One blip of the forward dropped the file, and the holder forgot the message."""
    fetch, tries = relay_media.open_credentialed_url, []

    def blips(req, timeout=None):
        tries.append(req.full_url)
        if len(tries) < 3:
            raise urllib.error.URLError("the forward blinked")
        return fetch(req, timeout=timeout)
    monkeypatch.setattr(relay_media, "open_credentialed_url", blips)
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        held.adapter._cache_discord_document = AsyncMock(return_value=PDF)
        found = _files(monkeypatch, made)
        await held.types("look", attachments=[_document()])
        await async_wait_until(lambda: found, timeout=20, what="the turn")
        assert [files for _text, files in found] == [[PDF]] and len(tries) == 3


@pytest.mark.asyncio
async def test_a_file_whose_link_went_while_it_was_fetched_comes_again_with_its_message(
        adapter, home, tmp_path, monkeypatch):
    fetch, tries = relay_media.open_credentialed_url, []
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        held.adapter._cache_discord_document = AsyncMock(return_value=PDF)
        loop = asyncio.get_running_loop()

        def cut(req, timeout=None):
            tries.append(req.full_url)
            if len(tries) == 1:
                asyncio.run_coroutine_threadsafe(held.server.link_for(HOST).ws.close(), loop).result(10)
                raise urllib.error.URLError("the forward went")
            return fetch(req, timeout=timeout)
        monkeypatch.setattr(relay_media, "open_credentialed_url", cut)
        found = _files(monkeypatch, made)
        await held.types("look", attachments=[_document()])
        await async_wait_until(lambda: found, timeout=20, what="the turn")
        await async_wait_until(lambda: not held._buffer.chats(), timeout=20, what="the message is taken")
        assert [files for _text, files in found] == [[PDF]]


@pytest.mark.asyncio
async def test_a_slow_file_holds_up_no_other_chat_and_no_answer(adapter, home, tmp_path, monkeypatch):
    """3. Reproduced by the reader: a 5 s download held another chat's ready answer 5.7 s."""
    fetch, begun, go = relay_media.open_credentialed_url, threading.Event(), threading.Event()

    def slow(req, timeout=None):
        begun.set()
        go.wait(60)
        return fetch(req, timeout=timeout)
    monkeypatch.setattr(relay_media, "open_credentialed_url", slow)
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        held.adapter._cache_discord_document = AsyncMock(return_value=PDF)
        found = _files(monkeypatch, made)
        await held.types("look", attachments=[_document()])
        try:
            await async_wait_until(begun.is_set, timeout=20, what="the download")
            await held.types("quick", channel=17, user=77)
            await async_wait_until(lambda: any("done" in (text or "") for text in held.discord.said(17)), timeout=20,
                                   what="the answer in the other chat, with the file still on its way")
        finally:
            go.set()
        await async_wait_until(lambda: len(found) == 2, timeout=20, what="the turn with the file")
        assert found[1][1] == [PDF]


@pytest.mark.asyncio
async def test_a_file_that_trickles_is_ended_and_its_sender_told(adapter, home, tmp_path, monkeypatch):
    """3. The bound was for each network read: a file of which a byte came now and then had none."""
    _shorter(monkeypatch, media__FILE_TRY_S=0.5)
    monkeypatch.setattr("gateway.relay.adapter_inbound_media.FILE_WAIT_S", 0.5, raising=False)
    ends, never = time.monotonic() + 15, threading.Event()

    class Trickle:
        headers = {"Content-Length": "1000000"}

        def read1(self, _size):
            never.wait(0.05)
            return b"x" if time.monotonic() < ends else b""

        def read(self, size):
            return b"".join(iter(lambda: self.read1(1), b""))

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False
    monkeypatch.setattr(relay_media, "open_credentialed_url", lambda _req, timeout=None: Trickle())
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        held.adapter._cache_discord_document = AsyncMock(return_value=PDF)
        found = _files(monkeypatch, made)
        await held.types("look", attachments=[_document()])
        await async_wait_until(lambda: found, timeout=8, what="the turn without the file")
        assert found[0][1] == []
        await async_wait_until(lambda: any("could not be fetched" in text for text in held.discord.said(11)), timeout=10,
                               what="the sender is told")


@pytest.mark.asyncio
async def test_a_file_whose_message_has_no_time_left_is_not_asked_for(home, monkeypatch):
    """Each further file of a message got a whole try of its own, and held up the chat by as much."""
    asked = []
    monkeypatch.setattr(relay_media, "open_credentialed_url", lambda req, timeout=None: asked.append(req))
    client = relay_media.RelayMediaClient(home.url, HOST, SECRET)
    assert await client.download_from_holder(f"{home.url}/relay/media/x", suggested_name=None, sha256="0", mime=None,
                                             link_up=lambda: True, until=time.monotonic()) is None
    assert asked == []


# ---- 4: a command begun with the link down --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_command_begun_with_the_link_down_is_not_run_by_the_next_gateway(adapter, home, tmp_path, monkeypatch):
    """Reproduced by the reader: it begins with no acknowledgement sent. ``/restart`` ran twice."""
    from gateway import session_ingress_live_turn as live

    ran = []
    async with holding(adapter, tmp_path / "holder", home.port) as held:
        async def begin(made, name):
            made.runner.config.quick_commands = {"q1": {"type": "exec", "command": "true"}}

            async def execute(*_a, **_k):
                ran.append(name)
                return "ran"
            monkeypatch.setattr(made.runner, "_hm_run_exec_quick_command", execute, raising=False)
        async with gateway(tmp_path, home.port) as made:
            await begin(made, "first")
            lets_go = live.let_go

            async def link_down(event):
                made._transport.hold_redial()
                await held.server.link_for(HOST).ws.close()
                await async_wait_until(lambda: not made._transport.is_platform_ready("discord"), what="no link")
                with contextlib.suppress(Exception):
                    await lets_go(event)
            acts = sys.modules[RelayAdapter.note_command_starts.__module__]
            monkeypatch.setattr(acts, "let_go", link_down)
            await held.types("/q1")
            await async_wait_until(lambda: ran == ["first"], timeout=20, what="it ran")
            assert held._buffer.chats(), "the holder knows nothing of it"
        monkeypatch.setattr(acts, "let_go", lets_go)
        live._kept.clear()  # a new process
        live._consumed.clear()
        begun_commands._begun_here.clear()
        async with gateway(tmp_path, home.port, "next") as made:
            await begin(made, "next")
            await async_wait_until(lambda: not held._buffer.chats(), timeout=20, what="it is acknowledged")
            await held.types("/q1")  # typed anew, it runs
            await async_wait_until(lambda: len(ran) > 1, timeout=20, what="the new one")
            await async_wait_until(lambda: not held._buffer.chats(), timeout=20, what="all is acknowledged")
            assert ran == ["first", "next"]


@pytest.mark.asyncio
async def test_a_command_whose_gateway_was_killed_before_it_ran_is_told_in_its_chat(
        adapter, home, tmp_path, monkeypatch):
    """Written down as begun, then killed: the next gateway cannot know that it never ran, and dropped it in silence."""
    async with holding(adapter, tmp_path / "holder", home.port) as held:
        await held.types("/q1")
        entry, = held._buffer.unacked(held._buffer.chats())
        (home.path / begun_commands.BEGUN_FILE).write_text(
            json.dumps({f"discord:11:{entry.event['message_id']}": time.time()}))
        async with gateway(tmp_path, home.port):
            await async_wait_until(lambda: not held._buffer.chats(), timeout=20, what="it is acknowledged")
            assert len([text for text in held.discord.said(11) if "/q1" in text and "may not have run" in text]) == 1


# ---- 5: a chat of another profile -----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_chat_routed_to_another_profile_is_behind_the_holder_too(tmp_path):
    """Reproduced by the reader: in that profile's home the answer was "no holder"."""
    from gateway.relay.holder_link import _send_key
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    other = tmp_path / "other"
    other.mkdir()
    (other / "config.yaml").write_text("{}\n")
    edit = {"op": "edit", "chat_id": "1", "message_id": "2", "content": "x"}
    sent = []

    class Transport:
        to_holder = True

        async def send_outbound(self, action, platform=None):
            sent.append(action)
            return {"success": True, "message_id": "5"}
    made = RelayAdapter(PlatformConfig(enabled=True), discord_descriptor(2000, ["send", "edit"]), Transport())
    token = set_hermes_home_override(str(other))
    try:
        assert discord_holder() is None
        assert "edit_seq" in framed(made, edit)
        await made._send_with_retry("11", "a reply")
    finally:
        reset_hermes_home_override(token)
    assert _send_key.get() is None and sent[0]["send_key"]


# ---- 6 and 7: two of one ---------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_second_gateway_with_the_name_of_one_that_answers_gets_no_link(
        adapter, home, tmp_path, monkeypatch, pages, caplog):
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        turns = _stub_model(made.runner, monkeypatch)
        first = held.server.link_for(HOST)
        second = dialling(home.port, "second")
        given = []

        async def take(event):
            given.append(event.text)
        second.set_inbound_handler(take)
        second._supervisor = asyncio.create_task(second._reconnect_loop())
        try:
            await async_wait_until(pages.exists, timeout=30, what="the page")
            await held.types("who takes it")
            await async_wait_until(lambda: turns == ["who takes it"], timeout=20, what="the turn")
            assert held.server.link_for(HOST) is first and not first.ws.closed and given == []
            assert "second gateway" in pages.read_text() and len(pages.read_text().splitlines()) == 1
        finally:
            await second.disconnect(budget_s=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["stopped", "killed", "dark"])
async def test_the_next_gateway_has_the_place_of_one_that_is_gone(adapter, home, tmp_path, monkeypatch, how):
    """It said goodbye, its process died, or its computer went dark with the connection open: only the last one waits."""
    _shorter(monkeypatch, server__ALIVE_WAIT_S=1.0)
    async with holding(adapter, tmp_path / "holder", home.port) as held:
        first = dialling(home.port, "first")
        assert await first.connect()
        await first.handshake()
        if how == "stopped":
            await first.disconnect(budget_s=0)
        elif how == "killed":
            first._closing = True
            first._ws.transport.abort()
        else:
            first._FRAME_HANDLERS = {}  # it reads, and answers nothing
        began = time.monotonic()
        monkeypatch.setattr("gateway.relay.holder_peer.up_s", lambda: 0.0)  # a new process
        async with gateway(tmp_path, home.port, "next"):
            assert held.server.link_for(HOST).instance == "next"
            assert time.monotonic() - began < (8 if how == "dark" else 4)
        first._closing = True
        await first.disconnect(budget_s=0)


@pytest.mark.asyncio
async def test_a_gateway_whose_link_broke_has_its_place_back_before_one_that_ran_beside_it(
        adapter, home, tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.relay.holder_peer.up_s", lambda: 3600.0)
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        second = dialling(home.port, "second")
        second._supervisor = asyncio.create_task(second._reconnect_loop())
        try:
            for _ in range(3):
                link = held.server.link_for(HOST)
                made._transport._ws.transport.abort()  # as a cut cable leaves it: nobody said goodbye
                await async_wait_until(lambda: held.server.link_for(HOST) not in (None, link), timeout=20,
                                       what="the next link")
                assert held.server.link_for(HOST).instance == "first"
        finally:
            await second.disconnect(budget_s=0)


@pytest.mark.asyncio
async def test_a_gateway_that_began_just_before_the_break_waits_as_long(adapter, home, tmp_path, monkeypatch):
    """It waited only until the break was older than its own age at the dial."""
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        began = time.monotonic() - 0.5
        monkeypatch.setattr("gateway.relay.holder_peer.up_s", lambda: time.monotonic() - began)
        link, second = held.server.link_for(HOST), dialling(home.port, "second")
        made._transport.hold_redial()
        made._transport._ws.transport.abort()
        await async_wait_until(lambda: held.server.link_for(HOST) is None, what="the break")
        second._supervisor = asyncio.create_task(second._reconnect_loop())
        asyncio.get_running_loop().call_later(3, made._transport.release_redial)
        try:
            await async_wait_until(lambda: held.server.link_for(HOST) not in (None, link), timeout=20, what="a link")
            assert held.server.link_for(HOST).instance == "first"
        finally:
            await second.disconnect(budget_s=0)


def _last_seen(home):
    return json.loads((home.path / "discord_holder_link.json").read_text())["seen_at"]


@pytest.mark.asyncio
async def test_a_holder_begun_some_seconds_before_the_first_one_went_is_a_second_one(adapter, home, tmp_path, caplog):
    """When there was a link last was written down every 30 s, so up to 30 s beside the first one were not seen."""
    spare_port = free_port()
    async with contextlib.AsyncExitStack() as spares:
        async with holding(adapter, tmp_path / "holder", home.port), gateway(tmp_path, home.port):
            spare = await spares.enter_async_context(holding(adapter, tmp_path / "spare", spare_port))
            began = time.time()
            await async_wait_until(lambda: _last_seen(home) > began + 2, timeout=20, what="a newer sign of the first one")
        await spare.types("held beside the first")
        async with gateway(tmp_path, spare_port, "later", expect_link=False):
            await async_wait_until(lambda: "second holder" in caplog.text, timeout=10, what="it is refused")
            assert spare._buffer.chats()


@pytest.mark.asyncio
async def test_a_holder_that_no_longer_answers_is_not_written_down_as_there(adapter, home, tmp_path, monkeypatch):
    """Its computer went dark and the connection still looks open: the holder begun in its place is no second one."""
    _shorter(monkeypatch, access__CHECK_S=0.05, access___NOTE_HOLDER_S=0.1)
    async with holding(adapter, tmp_path / "holder", home.port), gateway(tmp_path, home.port) as made:
        first = _last_seen(home)
        await async_wait_until(lambda: _last_seen(home) > first, timeout=10, what="it is written down again")
        asked = []

        async def ping():
            asked.append(time.time())
            return asyncio.get_running_loop().create_future()
        made._transport._ws.ping = ping
        await async_wait_until(lambda: len(asked) > 3, timeout=10, what="it is asked")
        assert _last_seen(home) < asked[1]


@pytest.mark.asyncio
async def test_the_messages_of_a_second_holder_are_not_taken(adapter, home, tmp_path, monkeypatch, caplog):
    """7. It ran beside the first and stored every message too. They were all given to the gateway whose forward was
    pointed at it later."""
    spare_port = free_port()
    _shorter(monkeypatch, peer___SLACK_S=0.0)
    async with holding(adapter, tmp_path / "spare", spare_port) as spare:
        async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
            turns = _stub_model(made.runner, monkeypatch)
            for one in (held, spare):
                await one.types("once")
            await async_wait_until(lambda: any("reply once" in text for text in held.discord.said(11)), timeout=20,
                                   what="the answer")
            assert turns == ["once"]
        async with gateway(tmp_path, spare_port, "later", expect_link=False) as made:
            turns = _stub_model(made.runner, monkeypatch)
            with pytest.raises((AssertionError, TimeoutError)):
                await async_wait_until(lambda: turns or not spare._buffer.chats(), timeout=3, what="a message of it")
            assert "second holder" in caplog.text
    # The holder that takes its place on another computer, begun after the first one stopped, is no second one.
    async with holding(adapter, tmp_path / "new", home.port) as held, gateway(tmp_path, home.port, "after") as made:
        turns = _stub_model(made.runner, monkeypatch)
        await held.types("hello", channel=17, user=77)
        await async_wait_until(lambda: turns == ["hello"], timeout=20, what="the turn")


# ---- 10 and 11: a person is told --------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_link_that_stays_down_is_paged_for_once_each_time(adapter, home, tmp_path, monkeypatch, pages):
    _shorter(monkeypatch, peer__LINK_DOWN_PAGE_S=1.0)

    def paged():
        return [line[line.index("--text") + 1] for line in map(json.loads, pages.read_text().splitlines())
                ] if pages.exists() else []
    async with holding(adapter, tmp_path / "holder", home.port), gateway(tmp_path, home.port):
        with pytest.raises((AssertionError, TimeoutError)):
            await async_wait_until(paged, timeout=1.5, what="a page with the link up")
    made = dialling(home.port)
    made._supervisor = asyncio.create_task(made._reconnect_loop())
    try:
        await async_wait_until(paged, timeout=20, what="the page")
        with pytest.raises((AssertionError, TimeoutError)):
            await async_wait_until(lambda: len(paged()) > 1, timeout=2, what="another page for this time")
        assert "no link to its connection holder" in paged()[0]
        async with holding(adapter, tmp_path / "holder", home.port):
            await async_wait_until(lambda: made.is_platform_ready("discord"), timeout=20, what="the link")
        await async_wait_until(lambda: len(paged()) == 2, timeout=20, what="the page of the next time")
    finally:
        await made.disconnect(budget_s=0)


@pytest.mark.asyncio
async def test_a_message_refused_for_good_is_told_in_its_chat_and_paged_once(
        adapter, home, tmp_path, monkeypatch, pages):
    """11. Acknowledged and gone, with a line in the log. A mistake in the settings does it to every message."""
    async with holding(adapter, tmp_path / "holder", home.port) as held, gateway(tmp_path, home.port) as made:
        turns = _stub_model(made.runner, monkeypatch)
        _admission_failing(monkeypatch, dict.fromkeys(
            ("one", "two", "three"), lambda: AuthorityRefusal("profile_mismatch")))
        await held.types("one")
        await held.types("two", channel=17, user=77)
        await async_wait_until(lambda: not held._buffer.chats(), timeout=20, what="both acknowledged")
        for chat in (11, 17):
            assert len([text for text in held.discord.said(chat) if "refused" in text]) == 1
        await async_wait_until(pages.exists, timeout=20, what="the page")
        await held.types("taken")
        await async_wait_until(lambda: turns == ["taken"], timeout=20, what="one is taken")
        assert len(pages.read_text().splitlines()) == 1
        await held.types("three")
        await async_wait_until(lambda: len(pages.read_text().splitlines()) == 2, timeout=20, what="the next episode's")
