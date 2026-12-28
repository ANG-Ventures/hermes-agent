"""The connector's inbound half against the gateway side of the relay contract (card t_21c280ac).

``discord_inbound_events.json`` holds 200 messages the live gateway recorded with the session key its native adapter
gave each. Only ids and kinds were read, and the ids were replaced, so no text or name of a real chat is here.
"""

import asyncio
import contextlib
import json
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from websockets.exceptions import ConnectionClosedError

from tests.gateway.conftest import _ensure_discord_mock

_ensure_discord_mock()

import plugins.platforms.discord.adapter as discord_platform
from fabric.connector.buffer import Buffer
from fabric.connector.core import (
    CONTRACT_VERSION,
    MAX_FRAME_BYTES,
    ConnectorServer,
    FrameTooLarge,
    LinkRefused,
    MediaShelf,
    encode_frame,
    verify_token,
)
from fabric.connector.discord.inbound import DiscordInbound, discord_descriptor
from fabric.connector.holder import DiscordHolder, HolderFailed, Taken, adapter_config
from fabric.connector.ownership import ChatOwnership, chat_of
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platform_registry import platform_registry
from gateway.relay import register_relay_adapter
from gateway.relay.auth import make_token, make_upgrade_token
from gateway.relay.descriptor import CONTRACT_VERSION as GATEWAY_CONTRACT_VERSION
from gateway.relay.holder_switch import Holder as HolderSettings
from gateway.relay.ws_transport import _event_from_wire
from gateway.session import SessionStore
from tests.waiting import async_wait_until

RECORDED = json.loads((Path(__file__).parent / "discord_inbound_events.json").read_text())["events"]
BOT = SimpleNamespace(id=999, bot=True)
HOST, SECRET = "msa2-3", "s" * 64


class Channel:
    def __init__(self, id, guild=None, parent_id=None, history=()):
        self.id, self.guild, self.parent_id = id, guild and SimpleNamespace(id=guild, name="guild"), parent_id
        self.name, self.topic, self.parent = "channel", None, None
        self._history = history

    def history(self, **_):
        async def messages():
            for message in self._history:
                yield message
        return messages()


class DMChannel(Channel):
    pass


class Thread(Channel):
    pass


def message(channel, *, id=5000, user=42, text="synthetic text", kind="default", **fields):
    author = SimpleNamespace(id=user, name="sender", display_name="Sender", bot=False)
    return SimpleNamespace(**{
        "id": id, "content": text, "channel": channel, "guild": channel.guild, "author": author, "mentions": [],
        "attachments": [], "reference": None, "created_at": datetime.now(UTC), "webhook_id": None,
        "type": getattr(discord_platform.discord.MessageType, kind), **fields})


@pytest.fixture(autouse=True)
def discord_types(monkeypatch):
    monkeypatch.setattr(discord_platform.discord, "DMChannel", DMChannel)
    monkeypatch.setattr(discord_platform.discord, "Thread", Thread)
    monkeypatch.setenv("DISCORD_ALLOW_ALL_USERS", "true")


@pytest.fixture
def adapter():
    """Builds a real Discord adapter; only the platform client is fake."""
    def build(**extra):
        made = discord_platform.DiscordAdapter(PlatformConfig(
            enabled=True, token="fake", extra={"require_mention": False, "auto_thread": False, **extra}))
        made._client = SimpleNamespace(user=BOT, get_channel=lambda _id: None)
        made._ready_event.set()
        made._text_batch_delay_seconds = 0
        return made
    return build


def record_keys(native):
    """The keys *native* starts turns under, taken where it would start them."""
    keys = []
    native.set_message_handler(AsyncMock(return_value=None))
    native._start_session_processing = lambda event, key: keys.append(key) or True
    return keys


def connect(adapter, share_file=str):
    """*adapter* behind the connector, with the events it hands over."""
    taken = []

    async def sink(event):
        taken.append(event)
    DiscordInbound(adapter, share_file, sink)
    return taken


@pytest_asyncio.fixture
async def server():
    made = ConnectorServer(lambda gateway_id: [SECRET] if gateway_id == HOST else [])
    made.front(str(BOT.id), discord_descriptor(2000, ["send"]))

    async def idle(link, _frame):  # what the buffer's owner will add; a host's disconnect waits for this ack
        await link.send({"type": "going_idle_ack"})
    made.handlers["going_idle"] = idle
    await made.start("127.0.0.1", 0)
    yield made
    await made.stop()


@pytest_asyncio.fixture
async def session_host(server, monkeypatch):
    """Dials *server* as a session host does: the registered relay adapter, from its environment."""
    made = []

    async def dial(secret=SECRET):
        for name, value in {
            "URL": server.public_url, "PLATFORMS": "discord", "BOT_IDS": json.dumps({"discord": {"botId": "999"}}),
            "ID": HOST, "SECRET": secret,
        }.items():
            monkeypatch.setenv(f"GATEWAY_RELAY_{name}", value)
        assert register_relay_adapter()
        host = platform_registry.create_adapter("relay", PlatformConfig(enabled=True))
        host._transport._connect_timeout_s = 1
        made.append(host)
        try:
            return host, await host.connect()
        except ConnectionClosedError:  # refused before the hello was out
            return host, False
    yield dial
    for host in made:
        await host.disconnect()


# ---- the session key ------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_200_recorded_events_get_the_key_the_native_adapter_gave(adapter):
    native, wrapped = adapter(), adapter()
    native_keys, taken = record_keys(native), connect(wrapped)
    for guild, parent, channel_id, kind, user, message_id, _key in RECORDED:
        channel = (Thread if kind == "thread" else Channel)(channel_id, guild, parent)
        for one in (native, wrapped):
            assert await one._dispatch_incoming_message(message(channel, id=message_id, user=user))
    live_keys = [event[-1] for event in RECORDED]
    assert len(live_keys) == 200
    assert [event.session_key for event in taken] == native_keys == live_keys
    # The session host derives the same key from what crosses the wire.
    host_side = session_host_keys(event.wire for event in taken)
    assert host_side == live_keys


def session_host_keys(wires):
    register_relay_adapter(force=True)
    host = platform_registry.create_adapter("relay", PlatformConfig(enabled=True))
    return [host._source_session_key(_event_from_wire(json.loads(encode_frame(wire))).source) for wire in wires]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"group_sessions_per_user": False}, {"thread_sessions_per_user": True}])
@pytest.mark.parametrize("make", [
    lambda: message(DMChannel(11)),
    lambda: message(Channel(12, guild=1)),
    lambda: message(Thread(13, guild=1, parent_id=12)),
    lambda: message(Channel(12, guild=1), text="/status"),
], ids=["dm", "channel", "thread", "typed-command"])
async def test_key_follows_the_adapters_own_config(adapter, make, extra):
    native, wrapped = adapter(**extra), adapter(**extra)
    native_keys, taken = record_keys(native), connect(wrapped)
    assert await native._dispatch_incoming_message(make())
    assert await wrapped._dispatch_incoming_message(make())
    assert [event.session_key for event in taken] == native_keys
    assert len(native_keys) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"group_sessions_per_user": False}, {"thread_sessions_per_user": True}])
@pytest.mark.parametrize("make", [
    lambda: message(DMChannel(11)),
    lambda: message(Channel(12, guild=1)),
    lambda: message(Thread(13, guild=1, parent_id=12)),
], ids=["dm", "channel", "thread"])
async def test_the_holder_and_a_placed_session_name_the_same_chat(adapter, make, extra, tmp_path):
    """A gateway that places a session (``gateway/fabric_turn.py``, hermes-agent#1688) has it hold ``{"scope_id":
    session key, "chat_id": source.chat_id}``. The holder must keep the chat's messages under that very name."""
    own = ChatOwnership(ConnectorServer(lambda _: []), {}, AsyncMock(), say=AsyncMock(), coordinator_up=AsyncMock())
    wrapped, crossed = adapter(**extra), []

    async def sink(event):
        crossed.append(event.wire)
        await own.take(event)
    DiscordInbound(wrapped, str, sink)
    assert await wrapped._dispatch_incoming_message(make())

    source = _event_from_wire(json.loads(encode_frame(crossed[0]))).source
    store = SessionStore(tmp_path, GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(extra=extra)}))
    held = {"scope_id": store._generate_session_key(source), "chat_id": str(source.chat_id)}
    assert own.buffer.chats() == {chat_of("discord", held)}


def test_only_what_came_since_the_holders_first_start_can_be_missed(tmp_path, monkeypatch):
    """The adapter's sweep recovers what ``Taken`` calls not handled, after a restart and after a lost connection."""
    def sent(at):                                    # a Discord message id begins with its time
        return str((int(at * 1000) - 1_420_070_400_000) << 22)
    start = 1_800_000_000.0
    clock = SimpleNamespace(time=lambda: start)
    monkeypatch.setattr("fabric.connector.buffer.time", clock)
    buffer = Buffer(path=tmp_path / "holder.db")
    buffer.add(("discord", "key", "13"), {"text": "taken"}, [sent(start + 5)])
    clock.time = lambda: start + 60
    for one in (buffer, Buffer(path=tmp_path / "holder.db")):
        handled = [Taken(one).has_platform_message_id_answerable("", sent(at))
                   for at in (start - 5, start + 5, start + 9)]
        assert handled == [(True, True), (True, True), (True, False)]


@pytest.mark.asyncio
async def test_a_message_to_another_bot_than_the_configured_one_is_not_kept(adapter, tmp_path):
    buffer = Buffer(path=tmp_path / "holder.db")

    async def run_as(bot_id):
        wrapped = adapter()                          # bot 999, whatever the holder was told
        wrapped.disconnect = AsyncMock()

        async def connect_and_dispatch():            # Discord sends messages before ``connect`` has returned
            with contextlib.suppress(HolderFailed):
                await wrapped._dispatch_incoming_message(message(DMChannel(11)))
            return True
        wrapped.connect = connect_and_dispatch
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        await DiscordHolder(wrapped, HolderSettings(f"http://127.0.0.1:{port}", bot_id, HOST), SECRET, buffer).run()
    with pytest.raises(HolderFailed, match="the token is bot 999's"):
        await run_as("111")
    assert buffer.chats() == set()

    assert adapter_config(PlatformConfig()).extra.get("restart_backfill", True)   # a first start may lose its link too
    running = asyncio.ensure_future(run_as("999"))
    await async_wait_until(buffer.chats, what="the message to the configured bot")
    running.cancel()


@pytest.mark.asyncio
async def test_a_message_the_gateway_fails_five_times_goes_to_the_dead_letter_file_with_one_page(
        adapter, tmp_path, monkeypatch, caplog):
    """The 16:3x ruling, point 2, at the holder process: the message and the error of each try are one JSON line
    in a file only its owner reads, the page names the chat and the file and goes out once, and the message waits
    for nobody any more."""
    import hermes_constants
    from fabric.connector.holder import dead_letter_path
    from fabric.connector.ownership import MAX_OFFERS

    pager, pages = tmp_path / "root" / "scripts" / "lib" / "episode_pager.py", tmp_path / "pages.jsonl"
    pager.parent.mkdir(parents=True)
    pager.write_text("import json, sys\nwith open(%r, 'a') as out:\n    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                     % str(pages))
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path / "root")
    buffer = Buffer(path=tmp_path / "holder-999.db")
    wrapped = adapter()
    wrapped.disconnect = AsyncMock()

    async def connect_and_dispatch():
        await wrapped._dispatch_incoming_message(message(DMChannel(11)))
        return True
    wrapped.connect = connect_and_dispatch
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    running = asyncio.ensure_future(DiscordHolder(wrapped, HolderSettings(url, "999", HOST), SECRET, buffer).run())
    try:
        await async_wait_until(buffer.chats, what="the message")
        async with aiohttp.ClientSession() as http:
            ws = await http.ws_connect(f"{url}/relay",
                                       headers={"Authorization": f"Bearer {make_upgrade_token(HOST, SECRET)}"})
            await ws.send_str(json.dumps({"type": "hello", "platform": "discord", "botId": "999"}) + "\n")
            offered = None
            while offered is None:
                for frame in map(json.loads, filter(str.strip, (await ws.receive_str()).split("\n"))):
                    offered = frame["bufferId"] if frame["type"] == "inbound" else offered
            for offer in range(MAX_OFFERS):
                await ws.send_str(json.dumps({"type": "inbound_failed", "bufferId": offered,
                                              "error": f"OperationalError: try {offer}"}) + "\n")
            dead = dead_letter_path(buffer.path, "999")
            await async_wait_until(dead.exists, what="the dead-letter line")
            await async_wait_until(pages.exists, timeout=30, what="the page")
            await async_wait_until(lambda: not buffer.chats(), what="the message waits no more")
            await ws.close()
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    line, = map(json.loads, dead.read_text().splitlines())
    assert (line["buffer_id"], line["event"]["text"], line["chat"][2]) == (offered, "synthetic text", "11")
    assert [one["error"] for one in line["tries"]] == [f"OperationalError: try {offer}" for offer in range(MAX_OFFERS)]
    assert dead.stat().st_mode & 0o777 == 0o600
    page, = map(json.loads, pages.read_text().splitlines())
    said = page[page.index("--text") + 1]
    assert page[0] == "page" and page[page.index("--key") + 1] == f"dead-999-{offered}"
    assert "chat 11" in said and str(dead) in said and "synthetic text" not in said
    assert [record.levelname for record in caplog.records if str(dead) in record.getMessage()] == ["ERROR"]


@pytest.mark.asyncio
async def test_an_auto_threaded_message_is_keyed_on_its_new_thread(adapter):
    native, wrapped = adapter(auto_thread=True), adapter(auto_thread=True)
    native_keys, taken = record_keys(native), connect(wrapped)
    for one in (native, wrapped):
        one._auto_create_thread = AsyncMock(return_value=Thread(77, guild=1, parent_id=12))
        assert await one._dispatch_incoming_message(message(Channel(12, guild=1)))
    assert [event.session_key for event in taken] == native_keys == ["agent:main:discord:thread:77:77"]
    source = _event_from_wire(taken[0].wire).source
    assert (source.thread_id, source.parent_chat_id, source.auto_thread_created) == ("77", "12", True)


@pytest.mark.asyncio
async def test_a_slash_command_is_an_inbound_event(adapter):
    native, wrapped = adapter(), adapter()
    native_keys, taken = record_keys(native), connect(wrapped)
    channel = Thread(13, guild=1, parent_id=12)
    for one in (native, wrapped):
        interaction = SimpleNamespace(
            channel=channel, channel_id=13, guild_id=1, user=message(channel).author,
            response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(),
            delete_original_response=AsyncMock())
        await one._run_simple_slash(interaction, "/status")
    assert [event.session_key for event in taken] == native_keys == ["agent:main:discord:thread:13:13"]
    event = _event_from_wire(taken[0].wire)
    assert (event.text, event.message_type.value) == ("/status", "command")


@pytest.mark.asyncio
async def test_a_split_message_crosses_once(adapter):
    wrapped = adapter()
    wrapped._text_batch_delay_seconds = 0.05
    taken = connect(wrapped)
    for n, text in enumerate(("first part", "second part")):
        await wrapped._dispatch_incoming_message(message(DMChannel(11), id=n + 1, text=text))
    await async_wait_until(lambda: taken, what="the batch")
    assert [event.wire["text"] for event in taken] == ["first part\nsecond part"]


@pytest.mark.asyncio
async def test_an_event_the_sink_did_not_take_is_not_accepted(adapter):
    wrapped, seen = adapter(), []

    async def sink(event):
        seen.append(event.event)
        raise ConnectionError("no session host")
    DiscordInbound(wrapped, str, sink)
    with pytest.raises(ConnectionError):
        await wrapped._dispatch_incoming_message(message(DMChannel(11)))
    assert seen[0]._gateway_accepted is False


# ---- the link -------------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_session_host_shakes_hands_and_gets_the_event_with_its_file(adapter, server, session_host, tmp_path):
    host, connected = await session_host()
    assert connected
    assert host.descriptor == discord_descriptor(2000, ["send"])
    turns = []
    host.set_message_handler(AsyncMock(return_value=None))
    host._start_session_processing = lambda event, key: turns.append((key, event)) or True

    wrapped, keys = adapter(), []

    async def sink(event):
        keys.append(event.session_key)
        assert await server.deliver(HOST, event.wire)
    DiscordInbound(wrapped, server.share_file, sink)
    note = SimpleNamespace(filename="notes v1.pdf", content_type="application/pdf", size=9, url="https://cdn.invalid/x")
    wrapped._cache_discord_document = AsyncMock(return_value=b"%PDF-1.4\n")
    quoted = SimpleNamespace(id=4000, content="the quoted line", author=BOT, attachments=[])
    await wrapped._dispatch_incoming_message(message(
        Thread(13, guild=1, parent_id=12), attachments=[note],
        reference=SimpleNamespace(message_id=4000, channel_id=13, resolved=quoted), kind="reply"))

    await async_wait_until(lambda: turns, what="the turn on the session host")
    [(key, event)] = turns
    assert [key] == keys == ["agent:main:discord:thread:13:13"]
    assert (event.text, event.message_id, event.source.user_id, event.source.scope_id) == (
        "synthetic text", "5000", "42", "1")
    assert (event.reply_to_message_id, event.reply_to_text, event.reply_to_is_own_message) == (
        "4000", "the quoted line", True)
    assert event.media_filenames == ["notes v1.pdf"]
    assert Path(event.media_urls[0]).read_bytes() == b"%PDF-1.4\n"


@pytest.mark.asyncio
async def test_history_reaches_the_host_under_one_heading(adapter):
    wrapped = adapter()
    wrapped._fetch_channel_context = AsyncMock(return_value="[Recent channel messages]\n[Sender] earlier line")
    taken = connect(wrapped)
    await wrapped._dispatch_incoming_message(message(Thread(13, guild=1, parent_id=12)))
    assert _event_from_wire(taken[0].wire).channel_context == "[Recent channel messages]\n[Sender] earlier line"


@pytest.mark.asyncio
async def test_a_link_with_the_wrong_secret_is_refused(server, session_host):
    _, connected = await session_host(secret="wrong" * 10)
    assert not connected
    assert server.link_for(HOST) is None
    assert not await server.deliver(HOST, {"source": {"platform": "discord"}})
    async with aiohttp.ClientSession() as http:
        for headers in ({}, {"Authorization": f"Bearer {make_upgrade_token(HOST, 'wrong')}"}):
            async with http.ws_connect(f"{server.public_url}/relay", headers=headers) as ws:
                await ws.receive()
                assert ws.close_code == 4401
            async with http.get(server.share_file(__file__), headers=headers) as answer:
                assert answer.status == 401


def test_token_checks():
    def valid(gateway_id):
        return {HOST: ["new", "old"], "blank": [""]}.get(gateway_id, [])

    def refusal(token, now=0.0):
        with pytest.raises(LinkRefused) as refused:
            verify_token(token, valid, lambda: now)
        return str(refused.value)
    assert verify_token("Bearer " + make_upgrade_token(HOST, "old"), valid, lambda: 0.0) == HOST
    assert refusal("Bearer " + make_upgrade_token(HOST, "old"), now=1e12) == "expired"
    assert refusal("Bearer " + make_upgrade_token(HOST, "forged"), now=1e12) == "unauthorized"
    for bad in (None, "", "Bearer", "Bearer !!", "Bearer YTpiOmM", "Basic x", "Bearer " + make_token("other", "new"),
                "Bearer " + make_token("blank", "")):
        assert refusal(bad) == "unauthorized"


@pytest.mark.asyncio
async def test_outbound_frames_are_answered(server, session_host):
    host, _ = await session_host()
    action = {"op": "send", "chat_id": "13", "content": "x"}
    assert await host._transport.send_outbound(action, platform="discord") == {
        "success": False, "error": "this connector does not send"}

    async def outbound(link, frame):
        if frame["action"]["content"] == "boom":
            raise RuntimeError("platform")
        return {"success": True, "message_id": f"{link.gateway_id}:{frame['action']['chat_id']}"}
    server.outbound = outbound
    assert (await host._transport.send_outbound(action, platform="discord"))["message_id"] == f"{HOST}:13"
    failed = await host._transport.send_outbound({**action, "content": "boom"}, platform="discord")
    assert (failed["success"], failed["ambiguous"]) == (False, True)


@pytest.mark.asyncio
async def test_a_host_asking_for_another_bot_gets_no_events(server, session_host, caplog):
    server.front("1000", discord_descriptor(2000, ["send"]))  # this holder now fronts bot 1000; the host asks for 999
    _, connected = await session_host()
    assert not connected
    assert "GATEWAY_RELAY_BOT_IDS" in caplog.text
    assert not await server.deliver(HOST, {"source": {"platform": "discord"}})


def test_media_references_run_out(tmp_path):
    clock = [0.0]
    shelf = MediaShelf(keep_s=10, now=lambda: clock[0])
    (tmp_path / "a").write_bytes(b"a")
    kept = shelf.put(tmp_path / "a")
    assert shelf.get(kept) == tmp_path / "a"
    assert shelf.get("../a") is None
    clock[0] = 10
    assert shelf.get(kept) is None


# ---- the contract and the switch ------------------------------------------------------------------------------------

def test_the_pinned_contract_version_is_the_gateways():
    assert CONTRACT_VERSION == GATEWAY_CONTRACT_VERSION, "review fabric/connector against the new contract first"


def test_a_frame_that_would_close_the_hosts_link_is_refused():
    with pytest.raises(FrameTooLarge):
        encode_frame({"type": "inbound", "event": {"text": "x" * MAX_FRAME_BYTES}})


def test_plain_http_is_refused_off_loopback():
    with pytest.raises(ValueError, match="https"):
        ConnectorServer(lambda _: [], public_url="http://10.0.0.5:8080")


@pytest.mark.asyncio
async def test_without_a_relay_url_nothing_calls_the_connector(server, monkeypatch):
    """Off (no ``gateway.relay_url``) is today's path: no relay adapter, so no dial."""
    calls = []
    monkeypatch.setattr(server, "authenticate", calls.append)
    monkeypatch.delenv("GATEWAY_RELAY_URL", raising=False)
    assert register_relay_adapter() is False
    assert calls == []


def test_a_gateway_loads_no_connector_code():
    loaded = subprocess.run(
        [sys.executable, "-c", "import sys, gateway.run, gateway.relay.adapter\n"
                               "print([m for m in sys.modules if m.startswith('fabric.connector')])"],
        capture_output=True, text=True, timeout=120, check=True, cwd=Path(__file__).parents[2])
    assert loaded.stdout.strip().splitlines()[-1] == "[]"
