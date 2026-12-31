"""The connector's inbound half against the gateway side of the relay contract (card t_21c280ac).

``discord_inbound_events.json`` holds 200 messages the live gateway recorded with the session key its native adapter
gave each. Only ids and kinds were read, and the ids were replaced, so no text or name of a real chat is here.
"""

import asyncio
import base64
import contextlib
import json
import os
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import psutil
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
from fabric.connector.ownership import SET_DOWN_LINE, ChatOwnership, chat_of
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platform_registry import platform_registry
from gateway.relay import register_relay_adapter
from gateway.relay.auth import link_proof, make_token, make_upgrade_token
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


async def prove(ws, secret=SECRET):
    """Answer the holder's challenge on a link dialled by hand, as the gateway's transport does."""
    challenge = json.loads(await ws.receive_str())
    assert challenge["type"] == "link_challenge"
    await ws.send_str(json.dumps({"type": "link_proof", "proof": link_proof(challenge["nonce"], secret)}) + "\n")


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


@pytest.fixture
def pages(tmp_path, monkeypatch):
    """The install's pager is a script that writes its arguments to the file returned, one line a page."""
    import hermes_constants

    pager, written = tmp_path / "root" / "scripts" / "lib" / "episode_pager.py", tmp_path / "pages.jsonl"
    pager.parent.mkdir(parents=True)
    pager.write_text("import json, sys\nwith open(%r, 'a') as out:\n    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                     % str(written))
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path / "root")
    return written


@pytest.fixture
def later(monkeypatch):
    """Moves the wall clock on by so many seconds."""
    import time
    real, moved = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + moved[0])

    def move(seconds):
        moved[0] += seconds
    return move


@contextlib.asynccontextmanager
async def holder_running(wrapped, buffer, *texts):
    """The holder process for bot 999 on *buffer*, which Discord gives one message in a chat of its own for each
    of *texts* as it connects. Yields the holder's URL."""
    wrapped.disconnect = AsyncMock()

    async def connect_and_dispatch():
        for number, text in enumerate(texts):
            await wrapped._dispatch_incoming_message(message(DMChannel(11 + number), id=5000 + number, text=text))
        return True
    wrapped.connect = connect_and_dispatch
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    running = asyncio.ensure_future(DiscordHolder(wrapped, HolderSettings(url, "999", HOST), SECRET, buffer).run())
    try:
        await async_wait_until(lambda: len(buffer.chats()) >= len(texts) or running.done(), what="the messages")
        yield url
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def gateway_link(url, expect, ack=(), fail=()):
    """One link of the gateway to the holder at *url*: it is written *expect* messages, says of those with a text
    in *fail* that their offer failed, then acknowledges those in *ack*, and goes when the holder has read that.
    Returns ``{text: bufferId}`` of what it was written."""
    offered, synced = {}, []

    async def read(ws, until):
        while not until():
            for frame in map(json.loads, filter(str.strip, (await ws.receive_str()).split("\n"))):
                if frame["type"] == "inbound":
                    offered[frame["event"]["text"]] = frame["bufferId"]
                synced.extend([frame] if frame["type"] == "outbound_result" else [])

    async with aiohttp.ClientSession() as http:
        ws = await http.ws_connect(f"{url}/relay",
                                   headers={"Authorization": f"Bearer {make_upgrade_token(HOST, SECRET)}"})
        await prove(ws)
        await ws.send_str(json.dumps({"type": "hello", "platform": "discord", "botId": "999"}) + "\n")
        await asyncio.wait_for(read(ws, lambda: len(offered) >= expect), 10)
        for text in fail:
            await ws.send_str(json.dumps({"type": "inbound_failed", "bufferId": offered[text],
                                          "error": "OperationalError: no room"}) + "\n")
        for text in ack:
            await ws.send_str(json.dumps({"type": "inbound_ack", "bufferId": offered[text]}) + "\n")
        await ws.send_str(json.dumps({"type": "outbound", "requestId": "read", "platform": "discord", "botId": "999",
                                      "action": {"op": "fabric_hold"}}) + "\n")
        await asyncio.wait_for(read(ws, lambda: synced), 10)
        await ws.close()
    return offered


async def fails_for_ten_minutes(url, later, text, *, taken=()):
    """Five links, the first to the last ten minutes apart: each is told the offer of *text* failed, and the
    first takes the messages in *taken*. Returns the bufferId of *text*."""
    from fabric.connector.ownership import MAX_OFFERS, SET_DOWN_SPAN_S

    offered = await gateway_link(url, 1 + len(taken), ack=taken, fail=[text])
    for _offer in range(1, MAX_OFFERS):
        later(SET_DOWN_SPAN_S / (MAX_OFFERS - 1))
        await gateway_link(url, 1, fail=[text])
    return offered[text]


@pytest.mark.asyncio
async def test_a_message_the_gateway_fails_five_times_goes_to_the_dead_letter_file_with_one_page(
        adapter, tmp_path, pages, later, caplog):
    """The 16:3x ruling, point 2, at the holder process: the message and the error of each try are one JSON line
    in a file only its owner reads (also when the file was there, readable by all), the page names the chat and
    the file and goes out once, and the message waits for nobody any more."""
    from fabric.connector.holder import dead_letter_path
    from fabric.connector.ownership import MAX_OFFERS

    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead = dead_letter_path(buffer.path, "999")
    dead.write_text("")
    dead.chmod(0o644)
    made, told = adapter(), []

    async def send(chat_id, content, **_kwargs):
        told.append((chat_id, content))
        return SendResult(success=True, message_id="1")
    made.send = send
    async with holder_running(made, buffer, "synthetic text", "another") as url:
        offered = await fails_for_ten_minutes(url, later, "synthetic text", taken=["another"])
        await async_wait_until(pages.exists, timeout=30, what="the page")
        await async_wait_until(lambda: Path(f"{dead}.paged").exists(), what="the page is noted")
        assert not buffer.chats()
    line, = map(json.loads, dead.read_text().splitlines())
    assert (line["buffer_id"], line["event"]["text"], line["chat"][2]) == (offered, "synthetic text", "11")
    # The person is told, in the chat the message came from, and asked to send it again: nobody else will run it.
    assert told == [("11", SET_DOWN_LINE)] and "send it again" in SET_DOWN_LINE
    assert [one["error"] for one in line["tries"]] == ["OperationalError: no room"] * MAX_OFFERS
    assert dead.stat().st_mode & 0o777 == 0o600
    page, = map(json.loads, pages.read_text().splitlines())
    said = page[page.index("--text") + 1]
    assert page[0] == "page" and page[page.index("--key") + 1] == f"dead-999-{offered}"
    assert "chat 11" in said and str(dead) in said and "synthetic text" not in said
    assert [record.levelname for record in caplog.records if str(dead) in record.getMessage()] == ["ERROR"]


@pytest.mark.asyncio
async def test_a_full_dead_letter_file_takes_no_line_and_the_message_stays_held(
        adapter, tmp_path, pages, later, monkeypatch):
    """The file has a bound. A line that would pass it is not written and its message is not dropped: it stays
    in the buffer, and the holder pages once that the file is full, however many failed offers find it so. With
    room again the message's next failed offer sets it down."""
    from fabric.connector import holder
    from fabric.connector.holder import dead_letter_path

    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead = dead_letter_path(buffer.path, "999")
    monkeypatch.setattr(holder, "DEAD_LETTER_MAX_BYTES", 100)
    async with holder_running(adapter(), buffer, "synthetic text", "another") as url:
        await fails_for_ten_minutes(url, later, "synthetic text", taken=["another"])
        await gateway_link(url, 1, fail=["synthetic text"])
        await async_wait_until(pages.exists, timeout=30, what="the page")
        assert (dead.read_text(), len(buffer.chats())) == ("", 1)
        monkeypatch.setattr(holder, "DEAD_LETTER_MAX_BYTES", 1 << 20)    # the operator moved the file away
        await gateway_link(url, 1, fail=["synthetic text"])
        await async_wait_until(lambda: len(pages.read_text().splitlines()) == 2, timeout=30, what="its own page")
        assert (len(dead.read_text().splitlines()), buffer.chats()) == (1, set())
    full, set_down = [page[page.index("--key") + 1] for page in map(json.loads, pages.read_text().splitlines())]
    assert (full, set_down.startswith("dead-999-")) == ("dead-full-999", True)


@pytest.mark.asyncio
async def test_a_full_file_page_the_pager_did_not_take_goes_out_again(
        adapter, tmp_path, pages, later, monkeypatch, caplog):
    """Prism 45155e9e233d: the pager exits 3 on the first page that the file is full. No later failed offer paged
    again, so nobody was told while the messages stayed held. It is tried until the pager takes it, by one task
    however many offers find the file full meanwhile, and then no more."""
    from fabric.connector import holder

    monkeypatch.setattr(holder, "DEAD_LETTER_MAX_BYTES", 100)
    monkeypatch.setattr(holder, "PAGE_AGAIN_S", 0.2)
    script, runs = tmp_path / "root" / "scripts" / "lib" / "episode_pager.py", tmp_path / "runs"
    works = script.read_text()
    script.write_text(f"import sys\nwith open({str(runs)!r}, 'a') as out:\n    out.write('x')\nsys.exit(3)\n")
    async with holder_running(adapter(), Buffer(path=tmp_path / "holder-999.db"), "synthetic text", "another") as url:
        await fails_for_ten_minutes(url, later, "synthetic text", taken=["another"])
        await async_wait_until(runs.exists, timeout=30, what="the page the pager does not take")
        await gateway_link(url, 1, fail=["synthetic text"])
        script.write_text(works)
        await async_wait_until(pages.exists, timeout=20, what="the page")
        await gateway_link(url, 1, fail=["synthetic text"])
        monkeypatch.setattr(holder, "DEAD_LETTER_MAX_BYTES", 1 << 20)    # the operator moved the file away
        await gateway_link(url, 1, fail=["synthetic text"])
        await async_wait_until(lambda: len(pages.read_text().splitlines()) >= 2, timeout=30, what="the line's own page")
    full, set_down = [page[page.index("--key") + 1] for page in map(json.loads, pages.read_text().splitlines())]
    assert (full, set_down.startswith("dead-999-")) == ("dead-full-999", True)
    assert sum("is full" in record.getMessage() and record.levelname == "ERROR" and "holder: Discord holder" in
               record.getMessage() for record in caplog.records) == 1


@pytest.mark.asyncio
async def test_one_page_at_a_time_says_that_the_file_is_full(adapter, tmp_path, monkeypatch):
    """A line was written while that page waits for the pager, and the file is full again: no second one beside it.
    Once it went out, a file that is full anew is paged for."""
    from fabric.connector import holder

    calls, taken = [], asyncio.Event()

    async def page(key, _text):
        calls.append(key)
        await taken.wait()
        return True
    monkeypatch.setattr(holder, "_page", page)
    buffer = Buffer(path=tmp_path / "holder-999.db")
    entry = buffer.add(("discord", "agent:main:discord:dm:11", "11"), {"text": "synthetic"})
    made = DiscordHolder(adapter(), HolderSettings("http://127.0.0.1:1", "999", HOST), SECRET, buffer)

    async def full():
        monkeypatch.setattr(holder, "DEAD_LETTER_MAX_BYTES", 10)
        with pytest.raises(holder.DeadLetterFull):
            made._set_down(tmp_path / "dead.jsonl", entry)
        await asyncio.sleep(0)

    def room():
        monkeypatch.setattr(holder, "DEAD_LETTER_MAX_BYTES", 1 << 20)
        made._set_down(tmp_path / "dead.jsonl", entry)
    await full()
    room()
    await full()
    assert calls == ["dead-full-999"]
    taken.set()
    await made._full_page
    room()
    await full()
    assert calls == ["dead-full-999"] * 2


@pytest.fixture
def hung_pager(pages, tmp_path):
    """The install's pager starts a sender and neither ends. Returns what reads the pids of all that were started."""
    script, started = tmp_path / "root" / "scripts" / "lib" / "episode_pager.py", tmp_path / "started"
    script.write_text(
        "import os, subprocess, sys, time\n"
        "sender = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"with open({str(started)!r}, 'a') as out:\n    out.write(f'{{os.getpid()}} {{sender.pid}}\\n')\n"
        "time.sleep(120)\n")

    def pids():
        return [[int(pid) for pid in line.split()] for line in started.read_text().splitlines()] if started.exists() else []
    yield pids
    for pid in sum(pids(), []):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)


def runs(pid):
    """Whether process *pid* is there and has not ended (a sender whose pager is gone is reaped by init)."""
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def ended(pids):
    """*pids* were killed: a sender, which is not the holder's own child, may take a moment to be gone."""
    await async_wait_until(lambda: not any(map(runs, pids)), timeout=10, what=f"the end of {pids}")


@pytest.mark.asyncio
async def test_a_pager_that_hangs_is_ended_before_the_next_and_with_the_holder(
        adapter, tmp_path, hung_pager, monkeypatch):
    """Prism 77d19a4e40bf: a pager given up on ran on, and the next try started another beside it. It is ended, with
    the sender it started, before the page is tried again; the one that runs when the holder stops ends with it."""
    from fabric.connector import holder
    from fabric.connector.holder import dead_letter_path

    monkeypatch.setattr(holder, "PAGER_TIMEOUT_S", 2.0, raising=False)
    monkeypatch.setattr(holder, "PAGE_AGAIN_S", 0.1)
    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead = dead_letter_path(buffer.path, "999")
    dead.write_text(json.dumps({"at": 1.0, "buffer_id": "1", "chat": ["discord", "agent:main:discord:dm:11", "11"],
                                "tries": [{"at": 1.0, "error": "RuntimeError: no"}], "event": {"text": "x"}}) + "\n")
    async with holder_running(adapter(), buffer):
        await async_wait_until(lambda: len(hung_pager()) == 2, timeout=30, what="the second try")
        first, second = hung_pager()
        assert (runs(first[0]), runs(second[0])) == (False, True)
        await ended(first)
    assert not runs(second[0])
    await ended(second)
    assert not Path(f"{dead}.paged").exists()                      # not paged for: the next holder tries again


@pytest.mark.asyncio
async def test_a_holder_that_stops_ends_the_page_that_the_file_is_full(adapter, tmp_path, hung_pager, later, monkeypatch):
    from fabric.connector import holder

    monkeypatch.setattr(holder, "DEAD_LETTER_MAX_BYTES", 100)
    async with holder_running(adapter(), Buffer(path=tmp_path / "holder-999.db"), "synthetic text", "another") as url:
        await fails_for_ten_minutes(url, later, "synthetic text", taken=["another"])
        await async_wait_until(hung_pager, timeout=30, what="the pager")
        (started,) = hung_pager()
        assert [runs(pid) for pid in started] == [True] * 2
    assert not runs(started[0])
    await ended(started)


@pytest.mark.asyncio
async def test_a_holder_stopped_before_it_paged_pages_at_its_next_start(adapter, tmp_path, pages, later, monkeypatch):
    """The fifth reader's H7b: the line is written, the message forgotten, and the holder stops before the pager
    has run. The next holder pages for the line, once; the one after it does not page again."""
    from fabric.connector import holder
    from fabric.connector.holder import dead_letter_path

    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead, paging = dead_letter_path(buffer.path, "999"), holder._page

    async def never(_key, _text):
        await asyncio.Event().wait()
    monkeypatch.setattr(holder, "_page", never)
    async with holder_running(adapter(), buffer, "synthetic text", "another") as url:
        await fails_for_ten_minutes(url, later, "synthetic text", taken=["another"])
        await async_wait_until(lambda: not buffer.chats(), what="the message is set down")
    assert (len(dead.read_text().splitlines()), pages.exists()) == (1, False)

    monkeypatch.setattr(holder, "_page", paging)
    noted = Path(f"{dead}.paged")
    async with holder_running(adapter(), buffer):
        await async_wait_until(lambda: noted.exists() and noted.read_text().split()[0] == "1", timeout=30, what="the page, noted")
    assert len(pages.read_text().splitlines()) == 1

    again = []

    async def record(key, _text):
        again.append(key)
        return True
    monkeypatch.setattr(holder, "_page", record)
    async with holder_running(adapter(), buffer, "a new one") as url:
        await gateway_link(url, 1, ack=["a new one"])
    assert again == []


@pytest.mark.asyncio
async def test_a_holder_killed_between_the_line_and_the_forgetting_writes_no_second_line(
        adapter, tmp_path, pages, later, monkeypatch):
    """The fifth reader's H7a: the line is in the file and the message still in the buffer. The next holder does
    not offer it again (it could run, with its line saying nobody read it) and writes no second line."""
    from fabric.connector.holder import dead_letter_path, forget_set_down

    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead = dead_letter_path(buffer.path, "999")

    def killed(_buffer_id):
        raise RuntimeError("the holder dies here")
    async with holder_running(adapter(), buffer, "synthetic text", "another") as url:
        await gateway_link(url, 2, ack=["another"], fail=["synthetic text"])
        monkeypatch.setattr(buffer, "ack", killed)
        await fails_for_ten_minutes(url, later, "synthetic text")
    assert len(dead.read_text().splitlines()) == 1

    buffer = Buffer(path=buffer.path)                              # the next process reads the file
    assert [entry.event["text"] for entry in buffer.unacked(buffer.chats())] == ["synthetic text"]
    async with holder_running(adapter(), buffer, "a new one") as url:
        assert await gateway_link(url, 1, ack=["a new one"]) == {"a new one": "3"}
    assert (len(dead.read_text().splitlines()), buffer.chats()) == (1, set())

    # A buffer file begun anew numbers from 1 again: a line with the same id is of another message.
    renewed = Buffer(path=tmp_path / "holder-999-anew.db")
    entry = renewed.add(("discord", "agent:main:discord:dm:11", "11"), {"text": "not that message"})
    for offer in range(5):
        renewed.note_failed(entry.buffer_id, "RuntimeError: no", float(offer), 5)
    forget_set_down(renewed, dead)
    assert renewed.get(entry.buffer_id) is entry


@pytest.mark.asyncio
async def test_a_dead_letter_file_begun_after_the_last_was_moved_away_is_paged_for_from_its_first_line(
        adapter, tmp_path, pages):
    """The operator moves a full file away and leaves ``.paged`` beside it. The mark is of the file that went:
    the line a new file begins with was not paged for, however many lines the old one had."""
    from fabric.connector.holder import dead_letter_path

    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead = dead_letter_path(buffer.path, "999")

    def line(buffer_id, at):
        return json.dumps({"at": at, "buffer_id": buffer_id, "chat": ["discord", "agent:main:discord:dm:11", "11"],
                           "tries": [{"at": at, "error": "RuntimeError: no"}], "event": {"text": "synthetic"}}) + "\n"

    def keys():
        written = pages.read_text().splitlines() if pages.exists() else []
        return [page[page.index("--key") + 1] for page in map(json.loads, written)]
    dead.write_text(line("1", 1.0))
    async with holder_running(adapter(), buffer):
        await async_wait_until(lambda: Path(f"{dead}.paged").exists(), timeout=30, what="the page, noted")
    assert keys() == ["dead-999-1"]
    dead.rename(tmp_path / "moved-away.jsonl")
    dead.write_text(line("7", 2.0))
    async with holder_running(adapter(), buffer):
        await async_wait_until(lambda: len(keys()) == 2, timeout=30, what="the page for the new file's line")
    assert keys() == ["dead-999-1", "dead-999-7"]


@pytest.mark.asyncio
async def test_a_dead_letter_line_with_no_end_is_not_a_line_and_the_next_is_not_joined_to_it(
        adapter, tmp_path, pages, later, monkeypatch):
    """A write cut short (a full disk) left every byte of the line but its newline. It is not written: the next
    holder keeps the message and offers it, and the gateway takes it. The line written after it, for another
    message, is one of its own, and the one cut short is never a line: no page says nobody read what was read."""
    from fabric.connector.holder import dead_letter_path

    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead = dead_letter_path(buffer.path, "999")

    def killed(_buffer_id):
        raise RuntimeError("the holder dies here")
    async with holder_running(adapter(), buffer, "synthetic text", "another") as url:
        await gateway_link(url, 2, ack=["another"], fail=["synthetic text"])
        monkeypatch.setattr(buffer, "ack", killed)
        offered = await fails_for_ten_minutes(url, later, "synthetic text")
    dead.write_bytes(dead.read_bytes().removesuffix(b"\n"))
    Path(f"{dead}.paged").unlink(missing_ok=True)

    def keys():
        written = pages.read_text().splitlines() if pages.exists() else []
        return [page[page.index("--key") + 1] for page in map(json.loads, written)]
    before = len(keys())                                         # the first holder may have paged for its line

    buffer = Buffer(path=buffer.path)
    async with holder_running(adapter(), buffer, "a new one") as url:
        await async_wait_until(lambda: len(buffer.unacked(buffer.chats())) == 2, what="the new message")
        new = await fails_for_ten_minutes(url, later, "a new one", taken=["synthetic text"])
        await async_wait_until(lambda: f"dead-999-{new}" in keys()[before:], timeout=30, what="the page")
    cut, whole = dead.read_text().splitlines()
    with pytest.raises(ValueError):
        json.loads(cut)
    assert (json.loads(whole)["buffer_id"], keys()[before:], buffer.chats()) == (new, [f"dead-999-{new}"], set())
    assert offered != new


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


# ---- the sixth reader's faults (reader-holder-r6.md, card t_17a5d7b8) -----------------------------------------------

@pytest.mark.asyncio
async def test_with_no_pager_a_set_down_stays_unpaged_until_there_is_one_and_the_page_quotes_no_error(
        adapter, tmp_path, later, monkeypatch, caplog):
    """The sixth reader's h: with no ``episode_pager.py`` on the holder's computer the line was marked as paged,
    so a pager installed later was never asked; the page carried 200 chars of the gateway's error text; a
    dead-letter file that came readable by all stayed so until the next line."""
    import hermes_constants
    from fabric.connector import holder
    from fabric.connector.holder import dead_letter_path

    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path / "root")
    monkeypatch.setattr(holder, "PAGE_AGAIN_S", 0.05)
    buffer = Buffer(path=tmp_path / "holder-999.db")
    dead, written = dead_letter_path(buffer.path, "999"), tmp_path / "pages.jsonl"
    dead.write_text("")
    dead.chmod(0o644)
    async with holder_running(adapter(), buffer, "synthetic text", "another") as url:
        assert dead.stat().st_mode & 0o777 == 0o600              # at the start, not at the next line
        with caplog.at_level("ERROR", logger="fabric.connector.holder"):
            await fails_for_ten_minutes(url, later, "synthetic text", taken=["another"])
            await async_wait_until(lambda: not buffer.chats(), what="the message set down")
            await async_wait_until(lambda: "not paged, no " in caplog.text, what="the word that nobody was paged")
        assert not Path(f"{dead}.paged").exists()
        pager = tmp_path / "root" / "scripts" / "lib" / "episode_pager.py"
        pager.parent.mkdir(parents=True)
        pager.write_text("import json, sys\nwith open(%r, 'a') as out:\n    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                         % str(written))
        await async_wait_until(lambda: Path(f"{dead}.paged").exists(), timeout=30, what="the page, once a pager is there")
    page, = map(json.loads, written.read_text().splitlines())
    said = page[page.index("--text") + 1]
    assert "chat 11" in said and str(dead) in said and "no room" not in said and "OperationalError" not in said
    assert caplog.text.count("not paged, no ") == 1 and "Last error: OperationalError: no room" in caplog.text


@pytest.mark.asyncio
async def test_a_chat_the_holder_sees_for_the_first_time_is_written_down_before_its_message_is_taken(
        adapter, tmp_path, monkeypatch):
    """The reader of PR 2381, B6 (Prism 5d2db993ef93): the chats to read again after a restart are written at
    most every 10 s. A holder killed within 10 s of a chat's first message came back not knowing the chat, and
    what was typed there meanwhile was lost with no word. Known when the message is handed on: by then the
    file names the chat; a chat it names already costs no write."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    made = DiscordHolder(adapter(), HolderSettings("http://127.0.0.1:1", "999", HOST), SECRET,
                         Buffer(path=tmp_path / "holder-999.db"))
    made._is_our_bot = True
    recovery, on_disk = made._adapter._restart_recovery, []

    def named():
        try:
            return sorted(json.loads(recovery._writer._path.read_text())["active_channels"])
        except FileNotFoundError:
            return []

    async def sink(_inbound):
        on_disk.append((named(), recovery._writer.writes))
    made._sink = sink
    for chat_id, thread_id in [("11", None), ("12", "120"), ("11", None)]:
        await made._take(SimpleNamespace(wire={"source": {"chat_id": chat_id, "thread_id": thread_id}}))
    assert [chats for chats, _writes in on_disk] == [["11"], ["11", "120"], ["11", "120"]]
    assert on_disk[2][1] == on_disk[1][1]


def test_a_holder_file_that_is_whole_and_locked_stays_where_it_is(tmp_path, monkeypatch):
    """Prism 0820a3f9bca5: "database is locked" is a ``sqlite3.DatabaseError`` too. A whole file that another
    writer held past the busy timeout was set aside as damaged, and what it held was offered no more."""
    import sqlite3

    from fabric.connector.holder import open_buffer

    first = open_buffer(tmp_path, "999")
    first.add(("discord", "key", "13"), {"text": "held"}, ["5"])
    path = first.path
    del first
    writer = sqlite3.connect(path)
    writer.execute("BEGIN EXCLUSIVE")
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(*args, **{**kwargs, "timeout": 0.05}))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        open_buffer(tmp_path, "999")
    writer.rollback()
    writer.close()
    assert [one.name for one in path.parent.iterdir() if ".damaged-" in one.name] == []
    assert open_buffer(tmp_path, "999").chats() == {("discord", "key", "13")}


@pytest.mark.asyncio
async def test_only_the_holders_adapter_has_the_two_heartbeat_rules(adapter, tmp_path):
    """The reader of PR 2381, A1: a gateway that holds its own connection keeps the old rules
    (``tests/gateway/test_discord_liveness.py`` says what each set does)."""
    own, held = adapter(), adapter()
    DiscordHolder(held, HolderSettings("http://127.0.0.1:1", "999", HOST), SECRET, Buffer(path=tmp_path / "holder-999.db"))
    assert (own.heartbeat_race_rules, held.heartbeat_race_rules) == (False, True)


@pytest.mark.parametrize("content", [b"this is not a database, " * 200, b""], ids=["garbage", "empty"])
def test_a_holder_file_that_is_damaged_or_empty_is_said_and_the_damaged_one_set_aside(tmp_path, caplog, content):
    """The sixth reader's d: on a ``holder-<bot>.db`` full of garbage the holder exited 1 with a traceback at
    every start, for ever; one cut to 0 bytes it took for a new file with no word, and what was held was never
    answered. The first is set aside and the holder goes on; both are said at ERROR (and paged, ``run``)."""
    from fabric.connector.holder import open_buffer

    first = open_buffer(tmp_path, "999")
    first.add(("discord", "key", "13"), {"text": "held"}, ["5"])
    assert first.lost == "" and "holder:" not in caplog.text
    path = first.path
    del first
    path.write_bytes(content)
    with caplog.at_level("ERROR", logger="fabric.connector.holder"):
        again = open_buffer(tmp_path, "999")
    aside = [one for one in path.parent.iterdir() if ".damaged-" in one.name]
    assert again.chats() == set() and str(path) in again.lost and again.lost in caplog.text
    assert path.stat().st_mode & 0o777 == 0o600
    if content:
        assert [one.read_bytes() for one in aside] == [content] and str(aside[0]) in again.lost
    else:
        assert aside == [] and "was there and empty" in again.lost
    assert open_buffer(tmp_path, "999").lost == ""               # said once: the new file is whole


@pytest.mark.asyncio
async def test_a_caught_bearer_opens_no_link_and_does_not_take_the_gateways(server, session_host, monkeypatch):
    """M7. The gateway dials whoever listens on its port, and a bearer is good for 300 s and any number of
    uses: a process that caught one opened a link at the real holder and posted with it."""
    monkeypatch.setattr("fabric.connector.core.server.PROOF_WAIT_S", 0.5)
    host, connected = await session_host()
    assert connected
    real = server.link_for(HOST)
    caught = {"Authorization": f"Bearer {make_upgrade_token(HOST, SECRET)}"}
    async with aiohttp.ClientSession() as http:
        for answer in (None, link_proof("0" * 32, SECRET), link_proof("{nonce}", "wrong" * 13)):
            async with http.ws_connect(f"{server.public_url}/relay", headers=caught) as ws:
                challenge = json.loads(await ws.receive_str())
                await ws.send_str(json.dumps({"type": "hello", "platform": "discord", "botId": "999"}) + "\n")
                if answer is not None:
                    await ws.send_str(json.dumps({"type": "link_proof", "proof": answer}) + "\n")
                refused = await asyncio.wait_for(ws.receive(), 15)
                # None in time is no wrong secret: 4401 would switch a slow gateway's Discord off for good.
                assert challenge["type"] == "link_challenge" and ws.close_code == (4408 if answer is None else 4401), refused
    assert server.link_for(HOST) is real and not real.ws.closed


def _twin_alarm(adapter, monkeypatch, tmp_path):
    """A holder on a clock of the test's own; the keys it pages for."""
    from fabric.connector import holder

    pages, now = [], [1000.0]
    monkeypatch.setattr(holder, "_page_until_taken", lambda key, _text: pages.append(key) or asyncio.sleep(0))
    monkeypatch.setattr(holder, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    made = DiscordHolder(adapter(), HolderSettings("http://127.0.0.1:1", "999", HOST), SECRET,
                         Buffer(path=tmp_path / "holder-999.db"))
    link = SimpleNamespace(name="a link")
    return pages, now, lambda: made._on_link_replaced(link, link)


@pytest.mark.asyncio
async def test_two_gateways_with_one_identity_are_paged_for_each_hour_at_the_slowest_they_redial(
        adapter, monkeypatch, tmp_path):
    """Each twin dials again only after the other took its link, and waits up to ``HOLDER_REDIAL_MAX_S``. The
    alarm's count fits its window when every one of those waits is the longest there is."""
    from gateway.relay.holder_switch import HOLDER_REDIAL_MAX_S

    pages, now, taken_over = _twin_alarm(adapter, monkeypatch, tmp_path)
    while now[0] < 1000.0 + 3 * 3600:
        taken_over()
        now[0] += HOLDER_REDIAL_MAX_S
        await asyncio.sleep(0)  # the page is made
        if now[0] == 1060.0:
            assert len(pages) == 1
    assert len(set(pages)) >= 3


@pytest.mark.asyncio
async def test_one_gateway_whose_link_stalls_again_and_again_is_not_paged_for(adapter, monkeypatch, tmp_path):
    pages, now, taken_over = _twin_alarm(adapter, monkeypatch, tmp_path)
    for _ in range(100):  # it dials over a link the holder has open still, every 20 s
        taken_over()
        now[0] += 20
        await asyncio.sleep(0)
    assert pages == []


@pytest.mark.asyncio
async def test_a_gateway_whose_proof_is_late_twice_running_links_again(server, session_host, monkeypatch):
    """The second reader's N2: the holder closed 4401, which a gateway takes for a revoked secret: at the second
    one it switched its Discord off until a restart."""
    host, connected = await session_host()
    assert connected
    transport, late = host._transport, [1, 2]
    monkeypatch.setattr("fabric.connector.core.server.PROOF_WAIT_S", 0.2)
    monkeypatch.setattr(transport._redial, "next_delay", lambda: 0.01)
    prove_link = transport._FRAME_HANDLERS["link_challenge"]

    async def slow(self, frame):
        if late:
            await asyncio.wait_for(self._ws.wait_closed(), 10)  # the holder gave up waiting
            late.pop()
        await prove_link(self, frame)
    monkeypatch.setitem(transport._FRAME_HANDLERS, "link_challenge", slow)
    await server.link_for(HOST).ws.close()
    await async_wait_until(lambda: not late and server.link_for(HOST) is not None
                           and transport.is_platform_ready("discord"), what="the link after two late proofs")
    assert not transport.auth_revoked


@pytest.mark.asyncio
@pytest.mark.parametrize("asks", [True, False])
async def test_a_holder_that_asks_for_no_proof_is_said_once(server, session_host, monkeypatch, caplog, asks):
    """An older holder links as before, with none of the protection of the challenge: nothing said so."""
    monkeypatch.setattr("gateway.relay.ws_transport.discord_holder", lambda: object())  # this host is behind a holder
    if not asks:
        monkeypatch.setattr(server, "_proven", AsyncMock(return_value=[]))
    host, connected = await session_host()
    monkeypatch.setattr(host._transport._redial, "next_delay", lambda: 0.01)
    assert connected
    first = server.link_for(HOST)
    await first.ws.close()
    await async_wait_until(lambda: server.link_for(HOST) not in (None, first)
                           and host._transport.is_platform_ready("discord"), what="the next link")
    assert caplog.text.count("asked for no proof") == (0 if asks else 1)


def test_a_link_proof_is_no_bearer():
    """Whoever listens on the gateway's port picks the nonce: the proof of it must sign no ``gateway:expiry``."""
    for nonce in ("0", str(2**40)):
        forged = f"link:{nonce}:{link_proof(nonce, SECRET)}".encode()
        with pytest.raises(LinkRefused):
            verify_token("Bearer " + base64.urlsafe_b64encode(forged).decode(), lambda _id: [SECRET])


def test_the_full_file_drops_its_oldest_in_the_write_of_the_new_one(tmp_path):
    """Prism d97b8555bb52: the oldest was deleted after the new one was committed. A file locked between the two
    raised from ``add``, whose caller took the new one for not kept and wrote it a second time."""
    import sqlite3

    buffer = Buffer(max_entries=2, path=tmp_path / "holder.db")
    chat = ("discord", "1", "13")
    for number in (1, 2):
        buffer.add(chat, {"message_id": str(number), "source": {"chat_id": "13"}})
    other = sqlite3.connect(tmp_path / "holder.db", timeout=0, isolation_level=None)

    def lock_before_the_delete(statement):
        if statement.startswith("DELETE FROM entry"):
            with contextlib.suppress(sqlite3.OperationalError):  # the file is this buffer's: one write, no gap
                other.execute("BEGIN IMMEDIATE")
    buffer._db.set_trace_callback(lock_before_the_delete)
    buffer.add(chat, {"message_id": "3", "source": {"chat_id": "13"}})
    other.close()
    assert [entry.event["message_id"] for entry in buffer.dropped] == ["1"]
    kept = Buffer(max_entries=2, path=tmp_path / "holder.db")
    assert [entry.event["message_id"] for entry in kept.unacked({chat})] == ["2", "3"]
