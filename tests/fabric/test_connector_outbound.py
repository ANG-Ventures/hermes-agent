"""The connector's outbound half (card t_e3e336b1).

The host is the gateway's real relay adapter on a real link; only Discord is fake. Where the native adapter has the
same action, the test runs both and compares what Discord was left with.
"""

import asyncio
import errno
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio

from tests.gateway.conftest import _ensure_discord_mock

_ensure_discord_mock()

import plugins.platforms.discord.adapter as discord_platform
from fabric.connector.buffer import Buffer
from fabric.connector.core import ConnectorServer
from fabric.connector.discord import outbound as outbound_module
from fabric.connector.discord.inbound import DiscordInbound, discord_descriptor
from fabric.connector.discord.outbound import DISCORD_OPS, DiscordOutbound
from gateway import delivery_ledger as dl
from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.relay import register_relay_adapter
from gateway.relay.auth import make_upgrade_token
from gateway.relay.media import filename_from_header
from gateway.relay.obligation_replay import wire_relay_obligation_replay
from gateway.run_turn_final_reconcile import FINISHING_STREAMED_REPLY
from gateway.session import SessionSource
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
from persistence_assembly import profile_scope
from tests.fabric import test_connector_inbound as inbound_tests
from tests.fabric.test_connector_inbound import BOT, HOST, SECRET, Channel, DMChannel, Thread, message
from tests.gateway.test_delivery_ledger import TestGatewayRedeliverySweep as _ReplayHarness, _execute, _holder
from tests.waiting import async_wait_until

adapter, session_host = inbound_tests.adapter, inbound_tests.session_host
discord_types = inbound_tests.discord_types

CHAT = "13"
QUESTION = "90"


class Posted:
    """A message on the fake Discord."""

    def __init__(self, channel, id, content=None, files=(), embed=None, view=None, reference=None, author=BOT):
        self.channel, self.id, self.content, self.reference, self.author = channel, id, content, reference, author
        self.attachments, self.embed, self.view = list(files), embed, view
        self.reactions = []

    async def edit(self, *, content=None, attachments=None, view=None):
        self.content = self.content if content is None else content
        self.attachments = self.attachments if attachments is None else attachments
        self.view = self.view if view is None else view

    async def delete(self):
        del self.channel.posted[self.id]

    @property
    def components(self):
        return [SimpleNamespace(children=self.view.children)] if self.view else []

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)

    async def remove_reaction(self, emoji, user):
        assert user is BOT
        self.reactions.remove(emoji)

    def shown(self):
        return {"in": self.channel.id, "text": self.content, "files": self.attachments, "quotes": self.reference,
                "card": self.embed and self.embed.title, "reactions": list(self.reactions)}


class FakeDiscord:
    """The platform client: channels that keep what was posted, and the raw requests."""

    def __init__(self):
        self.user, self.requests, self.http, self.listeners = BOT, [], self, []
        self.channels = {12: fake_channel(self, Channel, 12), 13: fake_channel(self, Thread, 13)}
        self.channels[13].parent = self.channels[12]
        self.ids = iter(range(100, 10_000))

    def get_channel(self, id):
        return self.channels.get(id)

    def is_closed(self):
        return False

    def is_ready(self):
        return True

    async def request(self, route, **_):
        self.requests.append(route)

    def add_listener(self, listener, name):
        self.listeners.append((name, listener))

    def shown(self):
        return [m.shown() for c in self.channels.values() for m in c.posted.values()]


def fake_channel(discord, base, id):
    class Made(base):
        def __init__(self):
            super().__init__(id, guild=1, parent_id=12 if base is Thread else None)
            self.posted = {}

        async def send(self, content=None, *, reference=None, files=(), file=None, embed=None, view=None, nonce=None):
            if content is not None and len(content) > 2000:
                raise RuntimeError("error code: 50035 Must be 2000 or fewer in length.")
            posted = Posted(self, next(discord.ids), content, files or ([file] if file else []), embed, view, reference)
            self.posted[posted.id] = posted
            return posted

        def get_partial_message(self, id):
            return self.posted[id]

        async def fetch_message(self, id):
            return self.posted[id]

        async def create_thread(self, *, name, **kwargs):
            made = discord.channels[77] = fake_channel(discord, Thread, 77)
            made.name = name
            return made
    return Made()


@pytest.fixture(autouse=True)
def fake_types(monkeypatch):
    """Values the comparisons can read, where the library (or its stand-in) has opaque objects."""
    discord = discord_platform.discord
    monkeypatch.setitem(sys.modules, "discord", discord)  # one stand-in, however it is imported
    monkeypatch.setattr(discord, "File", lambda file, filename: (
        filename, Path(file).read_bytes() if isinstance(file, str) else file.read()))
    monkeypatch.setattr(discord, "MessageReference", lambda **ids: ids["message_id"])
    monkeypatch.setattr(discord.http, "Route", lambda method, path, **ids: (method, path, ids))


@pytest.fixture
def native(adapter):
    made = adapter()
    made._client = FakeDiscord()
    return made


@pytest.fixture
def held(adapter):
    """The adapter inside the holder."""
    made = adapter()
    made._client = FakeDiscord()
    return made


@pytest_asyncio.fixture
async def server(held):
    made = ConnectorServer(lambda gateway_id: [SECRET] if gateway_id == HOST else [])
    made.front(str(BOT.id), discord_descriptor(2000, DISCORD_OPS))

    async def idle(link, _frame):
        await link.send({"type": "going_idle_ack"})
    made.handlers["going_idle"] = idle
    made.clock = [1000.0]
    made.chats = Buffer()  # the chats a message came from: the channel and its thread
    made.chats.add(("discord", "1", "12"), {"source": {"chat_id": "12", "thread_id": CHAT}})
    made.out = DiscordOutbound(held, made, now=lambda: made.clock[0], chats=made.chats)

    async def deliver(event):
        assert await made.deliver(HOST, event.wire)
    DiscordInbound(held, made.share_file, made.out.answering(deliver))
    held._wire_plugin_handlers(held._client)
    await made.start("127.0.0.1", 0)
    yield made
    await made.stop()


@pytest_asyncio.fixture
async def host(session_host, monkeypatch):
    # Who may talk is tested in test_holder_third_reader.py; here its first read costs each test a second.
    monkeypatch.setattr("gateway.relay.holder_access.keep_told", AsyncMock())
    made, connected = await session_host()
    assert connected
    made.set_message_handler(AsyncMock(return_value=None))
    return made


def seed(*adapters, id=int(QUESTION), channel=13):
    """The owner's message in the thread."""
    for one in adapters:
        there = one._client.channels[channel]
        there.posted[id] = Posted(there, id, "the owner's question")


def turn(message_id=QUESTION, chat_id=CHAT, **source):
    return MessageEvent(text="q", message_id=message_id, source=SessionSource(
        platform=Platform.DISCORD, chat_id=chat_id, chat_type="thread", thread_id=chat_id, user_id="42", scope_id="1",
        **source))


# ---- the eight operations -------------------------------------------------------------------------------------------

async def _typing(one):
    await one.send_typing(CHAT)
    await asyncio.sleep(0)
    await BasePlatformAdapter._stop_typing_quietly(one, CHAT)


async def _edit(one):
    sent = await one.send(CHAT, "first words")
    assert (await one.edit_message(CHAT, sent.message_id, "first words and `<https://x.test>`")).success


async def _reactions(one):
    await one.on_processing_start(turn())
    await one.on_processing_complete(turn(), ProcessingOutcome.SUCCESS)


async def _file(one, send, name, **kwargs):
    path = Path(kwargs.pop("folder")) / name
    path.write_bytes(name.encode())
    result = await getattr(one, send)(CHAT, str(path), caption="look", **kwargs)
    assert result.success, result.error


ACTIONS = {
    "send": lambda one, _: one.send(CHAT, "a reply", reply_to=QUESTION, metadata={"thread_id": CHAT, "notify": True}),
    "send-table": lambda one, _: one.send(CHAT, "| a | b |\n|---|---|\n| 1 | 2 |"),
    "send-long": lambda one, _: one.send(CHAT, "word " * 900, reply_to=QUESTION),
    "edit": lambda one, _: _edit(one),
    "typing": lambda one, _: _typing(one),
    "react": lambda one, _: _reactions(one),
    "thread_create": lambda one, _: one.create_handoff_thread("12", "a new thread"),
    "send_media-image": lambda one, tmp: _file(one, "send_image_file", "chart v1.png", folder=tmp),
    "send_media-video": lambda one, tmp: _file(one, "send_video", "clip.mp4", folder=tmp),
    "send_media-voice": lambda one, tmp: _file(one, "send_voice", "note.mp3", folder=tmp),
    "send_media-document": lambda one, tmp: _file(one, "send_document", "x.bin", folder=tmp, file_name="Résumé.pdf"),
    "send_media-album": lambda one, tmp: _album(one, tmp, 3),
}


async def _album(one, folder, count, metadata=None):
    images = []
    for n in range(count):
        (Path(folder) / f"{n}.png").write_bytes(b"%d" % n)
        images.append((f"file://{folder}/{n}.png", ""))
    assert (await one.send_multiple_images(CHAT, images, metadata=metadata)).success


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ACTIONS)
async def test_an_action_leaves_discord_as_the_native_adapter_does(name, native, held, host, tmp_path, monkeypatch):
    for one in (native, held):
        monkeypatch.setattr(one, "_ogg_opus_voice_payload", AsyncMock(return_value=None))  # no ffmpeg
    seed(native, held)
    before = native._client.shown()
    by_native, by_host = await ACTIONS[name](native, tmp_path), await ACTIONS[name](host, tmp_path)
    assert held._client.shown() == native._client.shown()
    assert held._client.requests == native._client.requests
    assert set(held._client.channels) == set(native._client.channels)
    assert native._client.shown() != before or native._client.requests or 77 in native._client.channels
    if name.startswith("send"):
        assert getattr(by_host, "message_id", None) == getattr(by_native, "message_id", None)
    if name == "thread_create":
        assert by_host == by_native == "77"


@pytest.mark.asyncio
async def test_a_message_that_opened_its_thread_is_reacted_to_in_the_parent(native, held, host):
    seed(native, held, id=13, channel=12)
    for one in (native, host):
        event = turn("13", parent_chat_id="12")
        event.source.auto_thread_created = True
        await one.on_processing_start(event)
    assert held._client.shown() == native._client.shown()
    assert held._client.channels[12].posted[13].reactions == ["👀"]


@pytest.mark.asyncio
async def test_typing_is_asked_for_as_often_as_natively(held, host, server):
    for _ in range(3):
        await host.send_typing(CHAT)
    assert len(held._client.requests) == 1
    server.clock[0] += 5
    await host.send_typing(CHAT)
    assert len(held._client.requests) == 2
    assert held._typing_tasks == {}, "a loop here would type until the holder restarts"


@pytest.mark.asyncio
async def test_an_operation_the_connector_does_not_know_is_refused(host, held):
    assert {*DISCORD_OPS} == {"send", "edit", "delete", "typing", "follow_up", "send_media", "prompt", "prompt_close",
                              "react", "thread_create"}
    answer = await host._transport.send_outbound({"op": "pin", "chat_id": CHAT})
    assert answer == {"success": False, "error": "unsupported op pin"}
    assert held._client.shown() == []


# ---- albums and files -----------------------------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("between, messages", [("nothing", 1), ("text", 2), ("a pause", 2), ("ten files", 2)])
async def test_only_images_of_one_album_share_a_message(between, messages, held, host, server, tmp_path):
    await _album(host, tmp_path, 10 if between == "ten files" else 1)
    if between == "text":
        await host.send(CHAT, "and now for something else")
    if between == "a pause":
        server.clock[0] += 60
    await _album(host, tmp_path, 1)
    assert sum(bool(m["files"]) for m in held._client.shown()) == messages


@pytest.mark.asyncio
async def test_an_image_discord_will_not_add_goes_out_on_its_own(held, host, tmp_path, monkeypatch):
    monkeypatch.setattr(Posted, "edit", AsyncMock(side_effect=RuntimeError("error code: 50013")))
    await _album(host, tmp_path, 2)
    assert [m["files"] for m in held._client.shown()] == [[("0.png", b"0")], [("1.png", b"1")]]


@pytest.mark.asyncio
async def test_an_upload_needs_the_hosts_secret_and_a_size_the_contract_allows(server, monkeypatch):
    monkeypatch.setattr(outbound_module, "MEDIA_MAX_BYTES", 10)
    good = {"Authorization": f"Bearer {make_upgrade_token(HOST, SECRET)}", "X-Media-Filename": "../../etc/x.txt"}
    bad = {"Authorization": f"Bearer {make_upgrade_token(HOST, 'wrong')}"}
    async with aiohttp.ClientSession() as http:
        async def post(headers, body):
            async with http.post(f"{server.public_url}/relay/media", data=body, headers=headers) as answer:
                return answer.status, await answer.json()
        assert (await post(bad, b"x"))[0] == 401
        assert (await post(good, b"x" * 11))[0] == 413
        status, answer = await post(good, b"0123456789")
    assert (status, answer["size"]) == (200, 10)
    kept = server.media.get(answer["id"])
    assert kept.name == "x.txt" and kept.is_relative_to(server.out._uploads)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Résumé.mp4", "履歴書.mp4"])
async def test_an_uploaded_file_keeps_its_name_in_any_script(name, held, host, tmp_path):
    await _file(host, "send_video", name, folder=tmp_path)
    assert [m["files"] for m in held._client.shown() if m["files"]] == [[(name, name.encode())]]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["é" * 130 + ".pdf", "履" * 200 + ".pdf", "a." + "履" * 200],
                         ids=["accented", "non-latin", "long-extension"])
async def test_a_name_too_long_for_the_disk_is_still_shown_whole(name, held, host, tmp_path):
    await _file(host, "send_document", "x.bin", folder=tmp_path, file_name=name)
    assert [m["files"] for m in held._client.shown() if m["files"]] == [[(name, b"x.bin")]]


def test_a_name_cut_for_the_disk_keeps_its_extension():
    kept = filename_from_header("履" * 200 + ".pdf")
    assert kept == "履" * 83 + ".pdf" and len(kept.encode()) <= 255


@pytest.mark.asyncio
async def test_a_sent_file_is_not_kept(server, host, tmp_path):
    await _file(host, "send_document", "a.pdf", folder=tmp_path)
    assert list(server.out._uploads.iterdir()) == []


@pytest.mark.asyncio
async def test_a_file_discord_did_not_take_can_be_sent_again(server, held, host, tmp_path, monkeypatch):
    frames, carry_out = [], server.outbound

    async def seen(link, frame):
        frames.append(frame["action"])
        return await carry_out(link, frame)
    server.outbound = seen
    (tmp_path / "a.pdf").write_bytes(b"a")
    with monkeypatch.context() as down:
        down.setattr(held._client.channels[13], "send", AsyncMock(side_effect=ConnectionRefusedError("refused")))
        assert not (await host.send_document(CHAT, str(tmp_path / "a.pdf"))).success
    again = await host._transport.send_outbound(frames[0])
    assert again["success"], again["error"]
    assert [m["files"] for m in held._client.shown() if m["files"]] == [[("a.pdf", b"a")]]
    assert list(server.out._uploads.iterdir()) == []


@pytest.mark.asyncio
async def test_an_upload_survives_another_ones_removal(server, monkeypatch):
    """A file is sent, and removed, while the next upload looks for old ones."""
    listed = Path.iterdir

    def removed_once_listed(folder):
        for entry in list(listed(folder)):
            shutil.rmtree(entry)
            yield entry
    server.out._store("sent.png", b"1")
    monkeypatch.setattr(Path, "iterdir", removed_once_listed)
    assert server.out._store("next.png", b"2").read_bytes() == b"2"


# ---- buttons --------------------------------------------------------------------------------------------------------

def press(channel, posted, label, user=42):
    [button] = [b for b in posted.view.children if b.label == label]
    return SimpleNamespace(
        data={"custom_id": button.custom_id}, channel=channel, channel_id=channel.id, guild_id=1, guild=channel.guild,
        user=message(channel, user=user).author, response=AsyncMock(), followup=AsyncMock(),
        message=SimpleNamespace(id=posted.id, components=[SimpleNamespace(children=posted.view.children)]))


async def ask(host, held, kind):
    if kind == "approval":
        result = await host.send_exec_approval(CHAT, "rm -rf build", "key", request_id="r1")
    elif kind == "confirm":
        result = await host.send_slash_confirm(CHAT, "Reload MCP?", "It drops the prompt cache.", "key", "c1")
    else:
        result = await host.send_clarify(CHAT, "Which one?", ["red", "blue"], "q1", "key")
    assert result.success, result.error
    return held._client.channels[13].posted[int(result.message_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "confirm", "clarify"])
async def test_a_question_has_the_native_card_and_buttons_that_stay(kind, native, held, host):
    on_native, on_held = await ask(native, native, kind), await ask(host, held, kind)
    assert getattr(on_held.embed, "title", None) == getattr(on_native.embed, "title", None)
    assert (on_held.embed is None) is (kind == "clarify")
    assert [b.label for b in on_held.view.children] == {
        "approval": ["Allow Once", "Allow Session", "Always Allow", "Deny"],
        "confirm": ["Approve Once", "Always Approve", "Cancel"],
    }.get(kind, ["red", "blue", "✏️ Other (type answer)"])
    assert on_held.view.timeout is None and on_held.view.is_finished()
    assert {"approval": "rm -rf build", "confirm": "It drops the prompt cache."}.get(kind, "Which one?") in on_held.content


@pytest.mark.asyncio
async def test_a_press_reaches_the_host_that_asked(held, host, monkeypatch):
    answers = []
    monkeypatch.setattr("approval.clarify_gateway.resolve_gateway_clarify", lambda *a: answers.append(a) or True)
    posted = await ask(host, held, "clarify")
    [(name, listener)] = held._client.listeners
    assert name == "on_interaction"
    pressed = press(held._client.channels[13], posted, "blue")
    await listener(pressed)
    await async_wait_until(lambda: answers, what="the answer on the host")
    assert answers == [("q1", "blue")]
    pressed.response.defer.assert_awaited_once()
    pressed.followup.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_answered_question_takes_no_second_press(held, host, monkeypatch):
    """As the adapter's own card: once answered, its buttons are switched off, and a press that was already on
    its way answers nothing."""
    answers = []
    monkeypatch.setattr("approval.clarify_gateway.resolve_gateway_clarify", lambda *a: answers.append(a) or True)
    channel = held._client.channels[13]
    posted = await ask(host, held, "clarify")
    [(_, listener)] = held._client.listeners
    await listener(press(channel, posted, "blue"))
    await async_wait_until(lambda: all(button.disabled for button in posted.view.children),
                           what="the answered question's buttons switched off")
    assert [button.label for button in posted.view.children] == ["red", "blue", "✏️ Other (type answer)"]
    assert posted.content.startswith("❓ Which one?")
    await listener(press(channel, posted, "red"))
    after = await ask(host, held, "clarify")
    assert not any(button.disabled for button in after.view.children), "a question nobody answered stays open"
    await listener(press(channel, after, "red"))
    await async_wait_until(lambda: len(answers) > 1, what="the next question's answer")  # the link keeps the order
    assert answers == [("q1", "blue"), ("q1", "red")]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra, user, label, passes", [
    ({}, 42, "Deny", True),
    ({"require_admin_for_exec_approval": True, "allow_admin_from": ["7"]}, 42, "Allow Once", False),
    ({"require_admin_for_exec_approval": True, "allow_admin_from": ["7"]}, 7, "Allow Once", True),
    ({"require_admin_for_exec_approval": True}, 42, "Allow Once", False),
    ({"ignored_channels": "12"}, 42, "Deny", False),
])
async def test_who_may_press_is_the_bots_own_rule(extra, user, label, passes, held, host, server, monkeypatch):
    posted = await ask(host, held, "approval")
    held.config.extra.update(extra)
    delivered = AsyncMock(return_value=True)
    monkeypatch.setattr(server, "deliver", delivered)
    pressed = press(held._client.channels[13], posted, label, user)
    await server.out.on_interaction(pressed)
    assert delivered.await_count == passes
    assert pressed.followup.send.await_count == (not passes)


@pytest.mark.asyncio
async def test_a_press_no_host_took_is_said_to_the_one_who_pressed(held, host, server, monkeypatch):
    posted = await ask(host, held, "clarify")
    monkeypatch.setattr(server, "deliver", AsyncMock(return_value=False))
    pressed = press(held._client.channels[13], posted, "red")
    await server.out.on_interaction(pressed)
    pressed.followup.send.assert_awaited_once()
    other = SimpleNamespace(data={"custom_id": "ask:abc:0:0"}, response=AsyncMock())
    await server.out.on_interaction(other)
    other.response.defer.assert_not_awaited()


# ---- slash commands -------------------------------------------------------------------------------------------------

def slash(channel):
    return SimpleNamespace(
        id=5555, channel=channel, channel_id=channel.id, guild_id=1, guild=channel.guild,
        user=message(channel).author, response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [True, False], ids=["busy", "idle"])
async def test_a_slash_command_is_answered_where_the_native_adapter_answers_it(busy, native, held, host):
    seen = []
    for one, runs in ((native, native), (held, host)):
        runs.set_message_handler(AsyncMock(return_value="42 % of the week is used"))
        channel = one._client.channels[13]
        interaction = slash(channel)
        if busy:
            runs._active_sessions["agent:main:discord:thread:13:13"] = asyncio.Event()
        await one._run_simple_slash(interaction, "/usage")
        if not busy:
            await async_wait_until(lambda: channel.posted, what="the answer in the channel")
        seen.append((interaction.edit_original_response.await_args_list,
                     interaction.delete_original_response.await_count, one._client.shown()))
    assert seen[1] == seen[0]
    private, _, public = seen[1]
    assert (len(private), len(public)) == ((1, 0) if busy else (0, 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [True, False], ids=["busy", "idle"])
async def test_a_command_that_expired_before_it_was_deferred_keeps_its_id_and_is_answered_in_the_channel(
        busy, native, held, host):
    """The id is all a restarted gateway can know it by when the holder gives it again."""
    shown, given = [], []
    take = host._transport._inbound

    async def note(event):
        given.append(event.message_id)
        return await take(event)
    host._transport._inbound = note
    for one, runs in ((native, native), (held, host)):
        runs.set_message_handler(AsyncMock(return_value="42 % of the week is used"))
        interaction = slash(one._client.channels[13])
        interaction.response.defer.side_effect = type("NotFound", (Exception,), {"code": 10062, "status": 404})()
        if busy:
            runs._active_sessions["agent:main:discord:thread:13:13"] = asyncio.Event()
        await one._run_simple_slash(interaction, "/usage")
        await async_wait_until(lambda: one._client.shown(), what="the answer in the channel")
        interaction.edit_original_response.assert_not_awaited()
        shown.append(one._client.shown())
    assert given == ["5555"] and shown[1] == shown[0]


@pytest.mark.asyncio
async def test_a_command_nobody_answered_in_time_is_answered_in_the_channel(held, host, monkeypatch):
    monkeypatch.setattr(outbound_module, "_COMMAND_WAIT_S", 0.01)
    host.handle_message = AsyncMock()
    interaction = slash(held._client.channels[13])
    await held._run_simple_slash(interaction, "/usage")
    interaction.delete_original_response.assert_awaited_once()
    await host.send(CHAT, "late", reply_to="5555")
    assert [(m["text"], m["quotes"]) for m in held._client.shown()] == [("late", None)]


@pytest.mark.asyncio
async def test_a_private_command_answer_sent_again_under_its_key_is_not_posted_in_the_channel(held, host, server):
    """Prism 0169d7a59e41: the first try of a keyed reply to a slash command settled the command, privately,
    before its key was looked at. The gateway never heard that and sent again; the command was settled by then,
    and the same text went into the channel for everyone."""
    answers, done = [], asyncio.Event()

    async def answer(_event):
        for _try in range(2):
            answers.append(await server.out.handle(None, {"action": {
                "op": "send", "chat_id": CHAT, "content": "42 % of the week is used", "reply_to": "5555",
                "send_key": "reply-1"}}))
        done.set()
    tasks = []

    async def off_the_reader(event):
        tasks.append(asyncio.create_task(answer(event)))
    host.handle_message = off_the_reader
    interaction = slash(held._client.channels[13])
    await held._run_simple_slash(interaction, "/usage")
    await asyncio.wait_for(done.wait(), 10)
    interaction.edit_original_response.assert_awaited_once_with(content="42 % of the week is used")
    assert [one["success"] for one in answers] == [True, True] and held._client.shown() == []


@pytest.mark.asyncio
async def test_follow_up_answers_the_sessions_command_privately(held, host):
    async def answer(event):
        for text in ("first", "second"):
            result = await host.send_follow_up(host._event_session_key(event), "discord.interaction_token", text)
            assert result.success, result.error
        done.set()
    done, tasks = asyncio.Event(), []

    async def off_the_reader(event):
        tasks.append(asyncio.create_task(answer(event)))
    host.handle_message = off_the_reader
    interaction = slash(held._client.channels[13])
    await held._run_simple_slash(interaction, "/usage")
    await asyncio.wait_for(done.wait(), 10)
    interaction.edit_original_response.assert_awaited_once_with(content="first")
    interaction.followup.send.assert_awaited_once_with("second", ephemeral=True, wait=True)
    assert held._client.shown() == []
    refused = await host.send_follow_up("agent:main:discord:thread:99:99", "discord.interaction_token", "x")
    assert not refused.success


@pytest.mark.asyncio
@pytest.mark.parametrize("same_user", [True, False], ids=["same user", "another user of the thread"])
async def test_a_follow_up_after_an_expired_command_goes_to_its_user_or_nowhere(held, host, same_user):
    """The expired command's token never worked. The one before it still does, but shows the answer to its own user."""
    events = []
    host.handle_message = AsyncMock(side_effect=events.append)
    usable, expired = slash(held._client.channels[13]), slash(held._client.channels[13])
    expired.id = 5556
    if not same_user:
        expired.user = SimpleNamespace(**{**vars(usable.user), "id": usable.user.id + 1})
    expired.response.defer.side_effect = type("NotFound", (Exception,), {"code": 10062, "status": 404})()
    first = asyncio.create_task(held._run_simple_slash(usable, "/usage"))
    await async_wait_until(lambda: len(events) == 1, what="the first command at the gateway")
    await held._run_simple_slash(expired, "/usage")
    await async_wait_until(lambda: len(events) == 2, what="the expired command at the gateway")
    assert host._event_session_key(events[0]) == host._event_session_key(events[1])
    sent = await host.send_follow_up(host._event_session_key(events[1]), "discord.interaction_token", "42 %")
    assert sent.success is same_user, sent.error
    if not same_user:  # the first user's reply is still open, for their own answer
        await host.send("13", "41 %", reply_to="5555")
    await first
    usable.edit_original_response.assert_awaited_once_with(content="42 %" if same_user else "41 %")
    usable.followup.send.assert_not_awaited()
    expired.followup.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bob_expired", [False, True], ids=["usable", "expired"])
async def test_a_follow_up_never_skips_another_users_newer_command(held, host, bob_expired):
    """The frame names the shared session only: with Alice's last command expired, the answer may be Bob's."""
    events = []
    host.handle_message = AsyncMock(side_effect=events.append)
    alice, bob, expired = (slash(held._client.channels[13]) for _ in range(3))
    bob.id, expired.id = 5556, 5557
    bob.user = SimpleNamespace(**{**vars(alice.user), "id": alice.user.id + 1})
    for command in (bob, expired) if bob_expired else (expired,):
        command.response.defer.side_effect = type("NotFound", (Exception,), {"code": 10062, "status": 404})()
    runs = []
    for count, command in enumerate((alice, bob, expired), 1):
        runs.append(asyncio.create_task(held._run_simple_slash(command, "/usage")))
        await async_wait_until(lambda: len(events) == count, what="a command at the gateway")
    assert len({host._event_session_key(event) for event in events}) == 1
    sent = await host.send_follow_up(host._event_session_key(events[1]), "discord.interaction_token", "Bob's")
    assert not sent.success
    await host.send("13", "for Alice", reply_to="5555")
    if not bob_expired:
        await host.send("13", "for Bob", reply_to="5556")
    await asyncio.gather(*runs)
    alice.edit_original_response.assert_awaited_once_with(content="for Alice")
    if not bob_expired:
        bob.edit_original_response.assert_awaited_once_with(content="for Bob")


# ---- a link or a Discord connection that is down --------------------------------------------------------------------

@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=tmp_path))
    monkeypatch.setattr(dl, "ledger_enabled", lambda: True)

    def rows():
        with _holder()._read_ctx() as conn:
            return [tuple(row) for row in conn.execute("SELECT state, last_error FROM delivery_obligations")]
    return rows


def replaying(host):
    """The gateway runner's own replay, woken by this host's handshakes."""
    runner = _ReplayHarness._runner()
    runner._async_session_store.lookup_by_session_key = AsyncMock(return_value=None)
    runner.adapters = {Platform.RELAY: host}
    runner._running, runner._background_tasks = True, set()
    wire_relay_obligation_replay(runner, host)


@pytest.mark.asyncio
async def test_a_final_reply_the_link_lost_arrives_once_after_the_next_handshake(
        server, held, host, ledger, monkeypatch):
    replaying(host)
    transport, carry_out, frames = host._transport, server.outbound, []
    monkeypatch.setattr(transport._redial, "next_delay", lambda: 0.01)
    monkeypatch.setattr(host, "_send_with_retry", partial(host._send_with_retry, max_retries=0))

    async def link_breaks(link, frame):
        frames.append(frame["action"]["op"])
        await link.ws.close()
        return {"success": False, "error": "never reached Discord"}
    server.outbound = link_breaks
    edit = asyncio.create_task(host.edit_message(CHAT, QUESTION, "a preview"))
    await async_wait_until(lambda: frames, what="the edit")
    assert not (await edit).success  # skipped: nothing sends it again
    result, _ = await host.send_final_ledgered(
        turn(), "agent:main:discord:thread:13:13", "the whole answer", {"thread_id": CHAT}, reply_to=QUESTION)
    assert not result.success and held._client.shown() == []
    assert [state for state, _ in ledger()] == ["failed"]
    _execute("UPDATE delivery_obligations SET updated_at=updated_at-3600")  # the ledger's retry wait has passed

    server.outbound = carry_out
    for _ in range(2):  # the second handshake finds nothing left to send
        old = server.link_for(HOST)
        if old is not None:
            await old.ws.close()
        await async_wait_until(lambda: server.link_for(HOST) not in (None, old), what="the next link")
        await async_wait_until(lambda: ledger()[0][0] == "delivered", what="the replay")
    [shown] = held._client.shown()
    assert shown["text"].endswith("the whole answer")


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["gone", "failing"])
async def test_a_reply_refused_while_discord_is_down_is_retried_on_a_timer(client, held, host, native):
    """The adapter's own word for it makes the ledger wait for the relay to reconnect, which it never lost."""
    for one in (native, held):
        one._client.channels[13].send = AsyncMock(side_effect=ConnectionResetError("reset by peer"))
        if client == "gone":
            one._client = None
    assert dl.is_reconnect_only((await native.send(CHAT, "x")).error)
    refused = await host.send(CHAT, "x")
    assert not refused.success and not dl.is_reconnect_only(refused.error)
    assert BasePlatformAdapter._is_retryable_error(refused.error)
    typed = await host._transport.send_outbound({"op": "typing", "chat_id": CHAT})
    assert typed == ({"success": False, "error": refused.error} if client == "gone" else {"success": True})


@pytest.mark.asyncio
async def test_a_streamed_reply_that_outgrows_its_message_loses_nothing(held, host):
    """A table grows when it becomes a list, so an edit the host thinks fits can be over Discord's limit."""
    rows = [f"| {n:03} | v{n:03} | w{n:03} |" for n in range(75)]
    text = "\n".join(["| key | first column | second column |", "|---|---|---|", *rows])
    assert len(text) < 1900
    assert len(held.format_message(text)) > held.MAX_MESSAGE_LENGTH
    consumer = GatewayStreamConsumer(host, CHAT, StreamConsumerConfig(edit_interval=0, buffer_threshold=1, cursor=""))
    running = asyncio.create_task(consumer.run())
    consumer.on_delta(text[:200])
    await async_wait_until(held._client.shown, what="the preview")
    consumer.on_delta(text[200:])
    consumer.finish()
    await asyncio.wait_for(running, 20)
    shown = "\n".join(m["text"] for m in held._client.shown())
    assert [n for n in range(75) if f"w{n:03}" not in shown] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["between edits", "during an edit", "longer than a reply is tried again"])
async def test_a_streamed_reply_the_link_cut_is_finished_in_the_message_it_began(cut, server, held, host, monkeypatch):
    """The link to the holder drops while a reply streams, and is back after the reply is complete. The reply's
    beginning is in the chat already: it is edited up to the whole reply (what does not fit goes on in a new
    message). It was left as it was cut, and the whole reply was posted beside it.

    A cut longer than ``SEND_AGAIN_S``: the edit is given up, the reply is sent whole when the link is back, and
    the cut beginning is then removed."""
    from gateway.run import GatewayRunner

    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    transport, carry_out = host._transport, server.outbound
    monkeypatch.setattr(transport._redial, "next_delay", lambda: 0.01)
    seed(held)
    lines = [f"{n:03} streamed text for row 4 streamed text for row 4 \n" for n in range(1, 60)]
    text = "".join(lines)
    assert len(text) > held.MAX_MESSAGE_LENGTH
    consumer = GatewayStreamConsumer(host, CHAT, StreamConsumerConfig(edit_interval=0, buffer_threshold=1, cursor=""),
                                     initial_reply_to_id=QUESTION)
    running = asyncio.create_task(consumer.run())
    consumer.on_delta(text[:479])
    await async_wait_until(lambda: any(len(m["text"] or "") == 479 for m in held._client.shown()), what="the beginning")
    transport.hold_redial()
    if cut == "during an edit":
        async def link_breaks(link, _frame):
            await link.ws.close()
            return {"success": False, "error": "never reached Discord"}
        server.outbound = link_breaks
        consumer.on_delta(text[479:600])
    else:
        await server.link_for(HOST).ws.close()
    await async_wait_until(lambda: not transport.is_platform_ready("discord"), what="the link gone")
    server.outbound = carry_out
    consumer.on_delta(text[600 if cut == "during an edit" else 479:])
    consumer.finish()
    with suppress(asyncio.TimeoutError):  # the turn gives its stream this long, then ends it
        await asyncio.wait_for(running, 5)
    assert [len(m["text"]) for m in held._client.shown()[1:]] == [479]

    response = {"final_response": text}
    turn_ctx = SimpleNamespace(stream_consumer_holder=[consumer], source=SimpleNamespace(chat_id=CHAT), session_key="k")
    runner = SimpleNamespace(
        _run_agent_stream_confirmed_final_delivery=GatewayRunner._run_agent_stream_confirmed_final_delivery)
    back = partial(asyncio.get_running_loop().call_later, 0.5, transport.release_redial)
    if long_cut := cut == "longer than a reply is tried again":
        monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    else:
        back()  # the link is back while the edit is tried again
    await GatewayRunner._run_agent_mark_streamed_delivery(runner, response, turn_ctx)
    if long_cut:
        assert not response.get("already_sent")
        monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 240.0)
        back()  # ... and only while the reply is sent whole
    if not response.get("already_sent"):  # the gateway's normal final send
        await host._send_with_retry(CHAT, text, reply_to=QUESTION)
    shown = [m["text"] for m in held._client.shown()[1:]]
    assert [sum(part.count(line.strip()) for part in shown) for line in lines] == [1] * len(lines), [len(p) for p in shown]
    assert shown[0].startswith(lines[0]) and len(shown[0]) > 479, "no cut beginning is left"


@pytest.mark.asyncio
@pytest.mark.parametrize("posted", [True, False], ids=["the-answer-lost", "never-posted"])
@pytest.mark.parametrize("cut", ["short", "longer than the stream"])
async def test_the_first_piece_of_a_reply_whose_link_broke_is_shown_once(cut, posted, server, held, host, monkeypatch):
    """The third reader's 8. The link breaks while the FIRST piece of a streamed reply is posted. It was taken for not
    posted, and the whole reply was sent under it: its opening showed twice."""
    from gateway.run import GatewayRunner

    for where in ("gateway.relay.adapter.process_has_holder", "gateway.relay.holder_link.process_has_holder"):
        monkeypatch.setattr(where, lambda: True)
    transport, carry_out, broke = host._transport, server.outbound, []
    monkeypatch.setattr(transport._redial, "next_delay", lambda: 0.01)
    seed(held)

    async def link_breaks(link, frame):
        if broke or frame["action"]["op"] != "send":
            return await carry_out(link, frame)
        broke.append(frame)
        if cut != "short":
            transport.hold_redial()
        answer = await carry_out(link, frame) if posted else {"success": False, "error": "never reached Discord"}
        await link.ws.close()
        return answer
    server.outbound = link_breaks
    lines = [f"{n:02} streamed text for the reply\n" for n in range(1, 20)]
    text = "".join(lines)
    consumer = GatewayStreamConsumer(host, CHAT, StreamConsumerConfig(edit_interval=0, buffer_threshold=1, cursor=""),
                                     initial_reply_to_id=QUESTION)
    running = asyncio.create_task(consumer.run())
    consumer.on_delta(text[:200])
    await async_wait_until(lambda: broke, what="the link broke")
    consumer.on_delta(text[200:])
    consumer.finish()
    await GatewayRunner._await_stream_task(running) if cut != "short" else await asyncio.wait_for(running, 20)
    if cut != "short":
        asyncio.get_running_loop().call_later(0.5, transport.release_redial)
    response = {"final_response": text}
    turn_ctx = SimpleNamespace(stream_consumer_holder=[consumer], source=SimpleNamespace(chat_id=CHAT), session_key="k")
    await GatewayRunner._run_agent_mark_streamed_delivery(SimpleNamespace(
        _run_agent_stream_confirmed_final_delivery=GatewayRunner._run_agent_stream_confirmed_final_delivery),
        response, turn_ctx)
    if not response.get("already_sent"):  # the gateway's normal final send
        await host._send_with_retry(CHAT, text, reply_to=QUESTION)
    shown = [m["text"] for m in held._client.shown()[1:]]
    assert [sum(part.count(line.strip()) for part in shown) for line in lines] == [1] * len(lines), shown


@pytest.mark.asyncio
@pytest.mark.parametrize("whose", ["its own", "the next question's"])
async def test_a_first_piece_still_unanswered_when_its_stream_ends_is_found_by_its_own_reply(
        whose, server, held, host, monkeypatch):
    """The stream is ended while the holder still owes the answer to its first piece. The reply to that question takes
    the piece's place. Another question's that begins alike does not: it removed all the chat showed of the first."""
    for where in ("gateway.relay.adapter.process_has_holder", "gateway.relay.holder_link.process_has_holder"):
        monkeypatch.setattr(where, lambda: True)
    seed(held)
    seed(held, id=91)
    carry_out, posted, answer = server.outbound, asyncio.Event(), asyncio.Event()

    async def late(link, frame):
        result = await carry_out(link, frame)
        if not posted.is_set():
            posted.set()
            await answer.wait()
        return result
    server.outbound = late
    opening = "Here is the summary you asked for, with the open points first. "
    piece = asyncio.create_task(host.send(CHAT, opening, reply_to=QUESTION, metadata={"expect_edits": True}))
    await asyncio.wait_for(posted.wait(), 10)
    piece.cancel()
    await asyncio.gather(piece, return_exceptions=True)
    answer.set()
    reply_to = QUESTION if whose == "its own" else "91"
    assert (await host._send_with_retry(CHAT, opening + "There are two.", reply_to=reply_to)).success
    shown = [m["text"] for m in held._client.shown()[2:]]
    assert len(shown) == (1 if whose == "its own" else 2), shown


async def _finishing_edit(host, message_id, text):
    """The gateway's edit that finishes a streamed reply (``edit_streamed_message``)."""
    token = FINISHING_STREAMED_REPLY.set(True)
    try:
        return await host.edit_message(CHAT, message_id, text, finalize=True)
    finally:
        FINISHING_STREAMED_REPLY.reset(token)


@pytest.mark.asyncio
async def test_a_last_edit_whose_answer_was_lost_posts_its_continuations_once(server, held, host, monkeypatch):
    """The holder makes a reply's last edit, with a continuation for what does not fit the message, and the
    link drops before its answer is back. The edit is made again under its key: the continuation was posted a
    second time."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    monkeypatch.setattr(host._transport._redial, "next_delay", lambda: 0.01)
    seed(held)
    begun = await host.send(CHAT, "the beginning", reply_to=QUESTION)
    lines = [f"{n:03} streamed text for row 4 streamed text for row 4 \n" for n in range(1, 60)]
    carry_out, lost = server.outbound, []

    async def answer_lost(link, frame):
        answer = await carry_out(link, frame)
        if not lost:
            lost.append(frame)
            await link.ws.close()
        return answer
    server.outbound = answer_lost
    assert (await _finishing_edit(host, begun.message_id, "".join(lines))).success
    shown = [m["text"] for m in held._client.shown()[1:]]
    assert lost and [sum(part.count(line.strip()) for part in shown) for line in lines] == [1] * len(lines), \
        [len(p) for p in shown]


@pytest.mark.asyncio
async def test_a_cut_beginning_is_removed_only_by_the_reply_sent_in_its_place(server, held, host, monkeypatch):
    """The last edit of a streamed reply is given up, and so is the whole reply sent in its place (the link
    stayed down). The next reply in that chat is another turn's: the beginning, all the chat shows of the
    earlier reply, stays. It was deleted."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    transport = host._transport
    monkeypatch.setattr(transport._redial, "next_delay", lambda: 0.01)
    seed(held)
    begun = await host.send(CHAT, "the beginning", reply_to=QUESTION)
    transport.hold_redial()
    await server.link_for(HOST).ws.close()
    await async_wait_until(lambda: not transport.is_platform_ready("discord"), what="the link gone")
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    assert not (await _finishing_edit(host, begun.message_id, "the whole reply")).success
    assert not (await host._send_with_retry(CHAT, "the whole reply", reply_to=QUESTION)).success
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 240.0)
    transport.release_redial()
    assert (await host._send_with_retry(CHAT, "another turn's reply")).success
    assert [m["text"] for m in held._client.shown()[1:]] == ["the beginning", "another turn's reply"]


@pytest.mark.asyncio
async def test_another_reply_sent_first_does_not_remove_a_cut_beginning(server, held, host, monkeypatch):
    """The last edit of a streamed reply is given up. Another reply reaches that chat before the whole reply is
    sent in the beginning's place: it removed the beginning. The whole reply, sent after it, does."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    transport = host._transport
    monkeypatch.setattr(transport._redial, "next_delay", lambda: 0.01)
    seed(held)
    begun = await host.send(CHAT, "the beginning", reply_to=QUESTION)
    transport.hold_redial()
    await server.link_for(HOST).ws.close()
    await async_wait_until(lambda: not transport.is_platform_ready("discord"), what="the link gone")
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    assert not (await _finishing_edit(host, begun.message_id, "the beginning and the rest")).success
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 240.0)
    transport.release_redial()
    assert (await host._send_with_retry(CHAT, "another turn's reply")).success
    assert [m["text"] for m in held._client.shown()[1:]] == ["the beginning", "another turn's reply"]
    assert (await host._send_with_retry(CHAT, "the beginning and the rest", reply_to=QUESTION)).success
    assert [m["text"] for m in held._client.shown()[1:]] == ["another turn's reply", "the beginning and the rest"]


@pytest.mark.asyncio
async def test_a_last_edit_that_shows_only_a_part_is_not_a_delivered_reply(server, held, host, monkeypatch):
    """Discord takes the last edit and refuses the continuation for what does not fit the message. The holder
    answered success and the rest of the reply was never shown. Answered as not delivered, the reply is sent
    whole and the part is removed."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    seed(held)
    begun = await host.send(CHAT, "the beginning", reply_to=QUESTION)
    lines = [f"{n:03} streamed text for row 4 streamed text for row 4 \n" for n in range(1, 60)]
    channel = held._client.channels[int(CHAT)]
    real, channel.send = channel.send, AsyncMock(side_effect=ConnectionResetError("reset by peer"))
    assert not (await _finishing_edit(host, begun.message_id, "".join(lines))).success
    channel.send = real
    assert (await host._send_with_retry(CHAT, "".join(lines), reply_to=QUESTION)).success
    shown = [m["text"] for m in held._client.shown()[1:]]
    assert [sum(part.count(line.strip()) for part in shown) for line in lines] == [1] * len(lines), [len(p) for p in shown]


@pytest.mark.asyncio
async def test_the_holder_deletes_only_what_the_bot_wrote(held, host):
    seed(held)
    channel = held._client.channels[int(CHAT)]
    channel.posted[7000] = Posted(channel, 7000, "a member's line", author=SimpleNamespace(id=BOT.id + 1))
    own = await host.send(CHAT, "the bot's line")
    assert not await host.delete_message(CHAT, "7000")
    assert await host.delete_message(CHAT, own.message_id)
    assert [m["text"] for m in held._client.shown()[1:]] == ["a member's line"]


# ---- history, and the switch ----------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_holder_reads_what_it_missed_and_does_not_ask_again_once_answered(held, host, server, tmp_path):
    held.config.extra["missed_message_backfill"] = {"enabled": True, "channels": ["13"]}
    channel, taken = held._client.channels[13], []
    missed = message(channel, id=6000, created_at=datetime.now(UTC))
    channel._history = [missed]
    host._start_session_processing = lambda event, _key: taken.append(event.message_id) or True
    await held._run_missed_message_backfill()
    await async_wait_until(lambda: taken, what="the missed message on the host")
    await host.send(CHAT, "the answer", reply_to="6000", metadata={"thread_id": CHAT, "notify": True})
    held._dedup.discard("6000")  # a restarted holder
    await held._run_missed_message_backfill()
    assert taken == ["6000"]


@pytest.mark.asyncio
async def test_without_a_relay_url_nothing_calls_the_connector(server, native, monkeypatch):
    """Off (no ``gateway.relay_url``) is today's path: no relay adapter, and the native adapter is not wrapped."""
    calls = []
    server.outbound = AsyncMock(side_effect=calls.append)
    monkeypatch.delenv("GATEWAY_RELAY_URL", raising=False)
    assert register_relay_adapter() is False
    native._wire_plugin_handlers(native._client)
    assert (await native.send(CHAT, "x")).success
    assert (calls, native._client.listeners) == ([], [])


def test_a_gateway_does_not_load_the_outbound_half():
    loaded = subprocess.run(
        [sys.executable, "-c", "import json, sys, gateway.run, gateway.relay.adapter, plugins.platforms.discord.adapter\n"
                               "print(json.dumps([m for m in sys.modules if m.startswith('fabric.connector')]))"],
        capture_output=True, text=True, timeout=120, check=True, cwd=Path(__file__).parents[2])
    assert json.loads(loaded.stdout.strip().splitlines()[-1]) == []


@pytest.mark.asyncio
async def test_a_reply_sent_again_under_its_key_is_posted_once_and_one_that_failed_is_posted_by_the_next_try(
        held, server, monkeypatch):
    """Card t_17a5d7b8, the link between two computers: the gateway sends a reply again when it never heard the
    holder's answer (the link went dark). The holder that posted it, or is still posting it, answers the repeat
    with the first try's result. A try that failed posted nothing, and the next one posts."""
    seed(held)

    def send(key, content="the reply"):
        return server.out.handle(None, {"action": {"op": "send", "chat_id": CHAT, "content": content, "send_key": key}})

    first, again = await asyncio.gather(send("k1"), send("k1"))
    late = await send("k1", "(Response formatting failed, plain text:) the reply")
    assert first["success"] and first == again == late
    assert [one["text"] for one in held._client.shown() if one["text"] and "the reply" in one["text"]] == ["the reply"]
    assert (await send("k2"))["message_id"] != first["message_id"]           # another reply with the same words

    channel = held._client.channels[int(CHAT)]
    real, refused = channel.send, [True]

    async def send_or_refuse(*args, **kwargs):
        if refused.pop() if refused else False:
            raise RuntimeError("Discord said no")
        return await real(*args, **kwargs)
    monkeypatch.setattr(channel, "send", send_or_refuse)
    assert not (await send("k3", "third"))["success"]
    assert (await send("k3", "third"))["success"]
    assert [one["text"] for one in held._client.shown()].count("third") == 1


# ---- the reader's findings H2, H3 and H5 (card t_d639a3d8) ---------------------------------------------------------

def _raw(host, **action):
    """One action on the host's real link, as the holder's answer to it."""
    return host._transport.send_outbound({"chat_id": CHAT, **action})


@pytest.mark.asyncio
async def test_an_edit_that_a_newer_one_overtook_does_not_land_after_it(held, host, server, monkeypatch):
    """H2. Each frame is its own task at the holder: a stream's edit that Discord answers late landed after the
    edit that finished the reply, which then showed its own beginning."""
    sent = await host.send(CHAT, "k0")
    late, plain = asyncio.Event(), Posted.edit

    async def edit(self, *, content=None, **rest):
        if content == "the beginning":
            await late.wait()
        await plain(self, content=content, **rest)
    monkeypatch.setattr(Posted, "edit", edit)
    arrived, handle = [], server.outbound

    async def counted(link, frame):
        arrived.append(frame["action"].get("edit_seq"))
        return await handle(link, frame)
    server.outbound = counted
    old = asyncio.ensure_future(_raw(host, op="edit", message_id=sent.message_id, content="the beginning", edit_seq=5))
    await async_wait_until(lambda: late._waiters, what="the old edit at Discord")
    older = asyncio.ensure_future(_raw(host, op="edit", message_id=sent.message_id, content="the middle", edit_seq=7))
    new = asyncio.ensure_future(_raw(host, op="edit", message_id=sent.message_id, content="the whole reply",
                                     edit_seq=9))
    await async_wait_until(lambda: arrived == [5, 7, 9], what="both later edits at the holder")
    late.set()
    older, newest, _ = await asyncio.gather(older, new, old)
    assert newest["success"] and not older["success"] and "newer edit" in older["error"], (newest, older)
    assert [m["text"] for m in held._client.shown()] == ["the whole reply"]


@pytest.mark.asyncio
async def test_an_edit_from_a_link_that_a_newer_one_replaced_is_refused_and_logged(held, host, server, caplog):
    """H2. The edits written into a link that went dark arrive when it is back, and a newer link is there."""
    sent = await host.send(CHAT, "the whole reply")
    stale = outbound_module.Link(HOST, None, None, generation=1, remote="127.0.0.1")
    frame = {"action": {"op": "edit", "chat_id": CHAT, "message_id": sent.message_id, "content": "the beginning"}}
    assert not server.is_current(stale) and server.is_current(server.link_for(HOST))
    answer = await server.out.handle(stale, frame)
    assert not answer["success"] and "replaced" in answer["error"]
    assert [m["text"] for m in held._client.shown()] == ["the whole reply"]
    assert f"{HOST}#1@127.0.0.1" in caplog.text
    assert (await server.out.handle(server.link_for(HOST), frame))["success"]


def _refuse_part(held, monkeypatch, number, times):
    """Discord refuses the *number*-th message posted to the thread, *times* times."""
    there, posts, refused = held._client.channels[13], [0], [0]
    plain = there.send

    async def send(content=None, **rest):
        posts[0] += 1
        if content != outbound_module.INCOMPLETE_LINE and posts[0] >= number and refused[0] < times:
            refused[0] += 1
            raise RuntimeError("403 Forbidden (error code: 50001): Missing Access")
        return await plain(content, **rest)
    monkeypatch.setattr(there, "send", send)
    monkeypatch.setattr(outbound_module, "_PART_AGAIN_S", (0, 0, 0))


@pytest.mark.asyncio
async def test_a_part_discord_refused_once_is_posted_again_and_the_reply_is_whole(held, host, monkeypatch):
    """H3. The reply stopped at its first part and was sent again cut at 3,500 characters, counted as delivered."""
    reply = " ".join(f"k{n:04d}" for n in range(900))
    _refuse_part(held, monkeypatch, 2, times=1)
    result = await host._send_with_retry(CHAT, reply)
    assert result.success
    shown = " ".join(m["text"] for m in held._client.shown()).split()
    assert [word for word in shown if word.startswith("k")] == reply.split()


@pytest.mark.asyncio
async def test_a_part_that_cannot_be_posted_is_said_in_the_chat_and_the_reply_is_not_delivered(
        held, host, monkeypatch):
    """H3. Not delivered to the gateway, a line to the person, and no cut copy of the reply."""
    reply = " ".join(f"k{n:04d}" for n in range(900))
    _refuse_part(held, monkeypatch, 2, times=99)
    result = await host._send_with_retry(CHAT, reply)
    assert not result.success and result.raw_response["partial_overflow"]
    shown = [m["text"] for m in held._client.shown()]
    assert shown[1:] == [outbound_module.INCOMPLETE_LINE] and reply.startswith(shown[0].rsplit(" (1/", 1)[0])


@pytest.mark.asyncio
async def test_the_holder_acts_only_in_a_chat_a_message_came_from_or_the_config_names(
        held, host, server, caplog):
    """H5. Whoever has the link secret posted wherever the token reaches: another guild, a stranger's DM."""
    client = held._client
    client.channels[50] = fake_channel(client, Channel, 50)       # no message ever came from it
    client.channels[60] = fake_channel(client, DMChannel, 60)     # a stranger's DM
    client.channels[60].recipient = SimpleNamespace(id=4242)
    client.channels[70] = fake_channel(client, Channel, 70)       # the config names it
    held.config.extra["free_response_channels"] = "70"
    refused = [await _raw(host, op="send", chat_id="50", content="x"),
               await _raw(host, op="send", chat_id="60", content="x"),
               await _raw(host, op="send", content="x", metadata={"thread_id": "50"}),
               await _raw(host, op="thread_create", chat_id="50", thread_name="made"),
               await _raw(host, op="typing", chat_id="50")]
    assert [answer["success"] for answer in refused] == [False] * 5, refused
    assert held._client.shown() == [] and 77 not in client.channels and client.requests == []
    assert "send to chat 50 refused" in caplog.text and f"link {HOST}#" in caplog.text
    allowed = [await _raw(host, op="send", content="in the thread a message came from"),
               await _raw(host, op="send", chat_id="12", content="in its channel"),
               await _raw(host, op="send", chat_id="70", content="where the config says")]
    assert [answer["success"] for answer in allowed] == [True] * 3, allowed
    server.chats.add(("discord", "1", "60"), {"source": {"chat_id": "60"}})  # the stranger writes to the bot
    assert (await _raw(host, op="send", chat_id="60", content="an answer"))["success"]


# ---- Prism round 1 on #2587 ------------------------------------------------------------------------------------------

def test_a_file_from_before_the_chat_table_knows_the_chats_of_what_it_holds(tmp_path):
    """Its pending messages are given to the gateway, and the replies to their chats were refused."""
    old = Buffer(path=tmp_path / "holder.db")
    old.add(("discord", "1", "50"), {"source": {"chat_id": "50", "thread_id": "51"}})
    old._db.execute("DROP TABLE chat")
    old._db.commit()
    old._db.close()
    again = Buffer(path=tmp_path / "holder.db")
    assert again.knows_chat("50") and again.knows_chat("51") and not again.knows_chat("52")


def test_a_files_note_a_locked_file_refused_is_written_with_its_event(tmp_path):
    """The note is written before the event is: refused after sqlite's 5 s, it cost the whole message."""
    buffer = Buffer(path=tmp_path / "holder.db")
    other = sqlite3.connect(tmp_path / "holder.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    buffer.note_file("abc", "/cache/notes.png")
    assert buffer.file("abc") == "/cache/notes.png"
    other.execute("ROLLBACK")
    other.close()
    buffer.add(("discord", "1", "13"), {"source": {"chat_id": "13"}, "media": [{"url": "x/relay/media/abc"}]})
    assert Buffer(path=tmp_path / "holder.db").file("abc") == "/cache/notes.png"


def test_a_files_note_written_after_a_refused_one_is_the_one_kept(tmp_path):
    """A note the locked file refused stayed owed after a later note for that file was written: the owed path
    was the one read, and the next event wrote it over the later one."""
    buffer = Buffer(path=tmp_path / "holder.db")
    other = sqlite3.connect(tmp_path / "holder.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    buffer.note_file("abc", "/cache/old.png")
    other.execute("ROLLBACK")
    other.close()
    buffer.note_file("abc", "/cache/new.png")
    assert buffer.file("abc") == "/cache/new.png"
    buffer.add(("discord", "1", "13"), {"source": {"chat_id": "13"}})
    assert Buffer(path=tmp_path / "holder.db").file("abc") == "/cache/new.png"


@pytest.mark.asyncio
async def test_a_reply_takes_the_place_of_its_own_cut_beginning_not_of_one_it_begins_with(host):
    """Two cut replies in one chat, the earlier the start of the later. The later reply, sent whole, removed
    the earlier one's beginning and left its own."""
    host._cut_beginnings[CHAT] = {"1": "Done.", "2": "Done. More details."}
    assert host._cut_beginning_of(CHAT, "Done. More details.") == "2"
    assert host._cut_beginning_of(CHAT, "Done.\n(a line more)") == "1"


@pytest.mark.asyncio
async def test_an_archived_threads_receipt_is_posted_only_in_a_chat_of_ours(held, server, caplog):
    """The adapter posts it in the thread's parent, which the holder's check of the send did not see."""
    client, posted = held._client, []
    thread = client.channels[13]
    for parent_id in (60, 12):  # a parent no message came from, then the fixture's
        client.channels[parent_id] = thread.parent = parent = fake_channel(client, Channel, parent_id)
        plain = parent.send
        parent.send = AsyncMock(wraps=plain)
        await held._archived_thread_receipt(thread, "13", f"reply {parent_id}", None, {"notify": True})
        posted.append(parent.send.await_count)
    assert posted == [0, 1], caplog.text
    assert "no receipt in chat 60" in caplog.text, caplog.text


# ---- the reader's findings M1, M2, M4, M5, M6 and M9 (card t_d639a3d8) ---------------------------------------------

def _posts_a_nonce_once(held):
    """As Discord does: a message whose nonce it has is not posted again, the first one is the answer."""
    there, by_nonce = held._client.channels[13], {}
    plain = there.send

    async def send(content=None, *, nonce=None, **rest):
        if nonce is not None and nonce in by_nonce:
            return by_nonce[nonce]
        posted = await plain(content, **rest)
        if nonce is not None:
            by_nonce[nonce] = posted
        return posted
    there.send = send


@pytest.mark.asyncio
async def test_a_last_edit_made_again_after_the_holder_restarted_posts_no_continuation_twice(held, host, server):
    """M1. The holder forgot the edit's key with its process, and the continuations carried no nonce."""
    _posts_a_nonce_once(held)
    begun = await host.send(CHAT, "the beginning")
    lines = [f"{n:03} streamed text for row 4 streamed text for row 4 \n" for n in range(1, 60)]
    edit = dict(op="edit", message_id=begun.message_id, content="".join(lines), finalize=True, send_key="k" * 32)
    assert (await _raw(host, **edit))["success"]
    server.out._sent.clear()  # what a restart of the holder leaves of its memory
    assert (await _raw(host, **edit))["success"]
    shown = [m["text"] for m in held._client.shown()]
    assert [sum(part.count(line.strip()) for part in shown) for line in lines] == [1] * len(lines), len(shown)


@pytest.mark.asyncio
async def test_two_cut_replies_with_one_opening_are_each_removed_by_their_own_reply(server, held, host, monkeypatch):
    """M2. The note was one per chat and tied to the reply by its first 80 characters: another turn's reply with
    the same opening removed the beginning, and of two cut replies one beginning stayed for good."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    transport, opening = host._transport, "Here is the summary you asked for, with the open points first and the numbers: "
    monkeypatch.setattr(transport._redial, "next_delay", lambda: 0.01)
    first, second = await host.send(CHAT, "beginning of A"), await host.send(CHAT, "beginning of C")
    transport.hold_redial()
    await server.link_for(HOST).ws.close()
    await async_wait_until(lambda: not transport.is_platform_ready("discord"), what="the link gone")
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    assert not (await _finishing_edit(host, first.message_id, opening + "A")).success
    assert not (await _finishing_edit(host, second.message_id, opening + "C")).success
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 240.0)
    transport.release_redial()
    assert (await host._send_with_retry(CHAT, opening + "B, another turn's")).success
    assert [m["text"] for m in held._client.shown()][:2] == ["beginning of A", "beginning of C"]
    assert (await host._send_with_retry(CHAT, opening + "C")).success
    assert (await host._send_with_retry(CHAT, opening + "A")).success
    assert [m["text"][len(opening):] for m in held._client.shown()] == ["B, another turn's", "C", "A"]


@pytest.mark.asyncio
@pytest.mark.parametrize("then", ["a link", "no link"])
async def test_a_card_whose_answer_was_lost_is_asked_once(server, held, host, monkeypatch, then):
    """M4. Taken for "no buttons here", the question was asked again as text and the card had dead buttons."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    monkeypatch.setattr(host._transport._redial, "next_delay", lambda: 0.01)
    carry_out, lost = server.outbound, []

    async def answer_lost(link, frame):
        answer = await carry_out(link, frame)
        if not lost:
            lost.append(frame)
            await link.ws.close()
        return answer
    server.outbound = answer_lost
    write, tries = host._transport.send_outbound, []

    async def send_outbound(action, **more):  # the second try may find that the new link went as well
        tries.append(action["op"])
        if then == "no link" and len(tries) == 2:
            return {"success": False, "error": "relay transport not connected"}
        return await write(action, **more)
    monkeypatch.setattr(host._transport, "send_outbound", send_outbound)
    asked = await host._send_prompt(CHAT, prompt_kind="clarify", text="Which colour?", prompt_id="owner.1a2b",
                                    options=[{"id": "c0", "label": "red"}, {"id": "other", "label": "Other"}])
    assert lost and asked is not None and asked.success
    cards = [m for m in held._client.channels[13].posted.values() if m.view is not None]
    assert len(cards) == 1 and asked.message_id == str(cards[0].id)


@pytest.mark.asyncio
async def test_a_press_on_a_card_from_before_the_gateways_restart_is_answered(held, host, monkeypatch):
    """M5. The new process took the press for another gateway's and said nothing; behind a holder there is none."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    press = turn()
    press.prompt_response = {"prompt_id": "elsewhere.1a2b", "option_id": "once", "prompt_message_id": None}
    assert await host._consume_prompt_response(press)
    await async_wait_until(lambda: any("no longer waiting" in (m["text"] or "") for m in held._client.shown()),
                           what="the presser told that the card expired")


@pytest.mark.asyncio
async def test_an_attachment_with_no_answer_from_the_holder_is_said_to_be_unconfirmed(held, host, monkeypatch, tmp_path):
    """M6: written into a link that had gone dark, it was lost and reported as sent. The second reader's N5: it was
    then said to be not delivered, also when it is in the chat and only the answer was lost."""
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)  # this host is behind a holder
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    carry_out = host._gated_op

    async def answer_lost(chat_id, action, **more):
        answer = await carry_out(chat_id, action, **more)
        return {"success": False, "ambiguous": True, "error": "relay transport connection lost"} \
            if action["op"] == "send_media" else answer
    monkeypatch.setattr(host, "_gated_op", answer_lost)
    (tmp_path / "report.txt").write_text("data")
    result = await host.send_document(CHAT, str(tmp_path / "report.txt"), caption="the report")
    file, said = held._client.shown()
    assert file["files"] == [("report.txt", b"data")]
    assert "(report.txt), and could not confirm that it arrived" in said["text"] and "deliver" not in said["text"]
    assert result.raw_response["ambiguous"] and result.raw_response["failure_notice_sent"]
    assert "may be in the chat" in result.raw_response["error"]


@pytest.mark.asyncio
async def test_a_batch_goes_on_after_an_attachment_the_holder_did_not_answer_for(held, host, monkeypatch, tmp_path):
    """Prism 9bb71d1ee631: the unconfirmed file was a failure to ``send_message``, which then sent no later file
    and told the model the send had failed, so that it sent the first one again."""
    from gateway.outbound.send import _send_live_adapter_media

    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)  # this host is behind a holder
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    carry_out = host._gated_op

    async def first_answer_lost(chat_id, action, **more):
        answer = await carry_out(chat_id, action, **more)
        return {"success": False, "ambiguous": True, "error": "relay transport connection lost"} \
            if action["op"] == "send_media" and action.get("filename") == "one.txt" else answer
    monkeypatch.setattr(host, "_gated_op", first_answer_lost)
    for name in ("one.txt", "two.txt"):
        (tmp_path / name).write_text(name)
    result = await _send_live_adapter_media(
        host, CHAT, "", [(str(tmp_path / "one.txt"), False), (str(tmp_path / "two.txt"), False)])
    assert [name for shown in held._client.shown() for name, _ in shown.get("files") or ()] == ["one.txt", "two.txt"]
    assert result.get("success") and "[1] of 2" in result["delivery_unconfirmed"], result


# ---- the second reader's finding N1 (card t_d639a3d8) ----------------------------------------------------------------

LONG = " ".join(f"k{n:04d}" for n in range(1200))


def _missing(held):
    shown = " ".join(m["text"] or "" for m in held._client.shown())
    return sum(word not in shown for word in LONG.split())


@pytest.mark.asyncio
async def test_a_reply_is_whole_while_another_process_has_the_holders_file(held, host, server, tmp_path):
    """Whose chat it is was read from the file: refused, the reply went out as one plain-text message cut at 3,500
    characters and counted as delivered."""
    chats = server.out._chats = Buffer(path=tmp_path / "holder.db")
    chats.add(("discord", "1", "12"), {"source": {"chat_id": "12", "thread_id": CHAT}})
    other = sqlite3.connect(tmp_path / "holder.db", isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    try:
        assert (await host._send_with_retry(CHAT, LONG)).success
    finally:
        other.close()
    assert _missing(held) == 0


@pytest.mark.asyncio
async def test_a_reply_waits_when_discord_cannot_say_whose_chat_it_is(held, host, monkeypatch):
    """The other answer that can be missing: the look-up of a thread the holder has not seen a message from."""
    client, asked = held._client, []
    there = fake_channel(client, Thread, 99)

    async def fetch_channel(_id):
        asked.append(_id)
        if len(asked) == 1:
            raise ConnectionResetError("Discord went away")
        client.channels[99] = there
        return there
    client.fetch_channel = fetch_channel
    assert (await host._send_with_retry("99", LONG, base_delay=0.01)).success
    assert len(asked) == 2 and _missing(held) == 0


# ---- t_4cd9a2b8: the second reader's smaller faults ------------------------------------------------------------------

def test_a_note_of_a_settled_message_needs_no_new_room_on_the_disk(tmp_path):
    """b8ba3df58988: on a full disk the sender was told to send again, the note of it could not be written either,
    and after a restart both copies ran."""
    path = tmp_path / "holder.db"
    buffer = Buffer(path=path)
    notes = path.with_name("holder.db.settled")
    reserved = notes.stat()
    assert reserved.st_size >= 64 * 1024 and reserved.st_blocks * 512 >= 64 * 1024  # written, not a hole
    full = sqlite3.connect(path, isolation_level=None)
    full.execute("BEGIN IMMEDIATE")  # the database takes no write, as on a full disk
    buffer.note_taken(["111", "222"])
    buffer.note_taken(["333"])
    assert notes.stat().st_size == reserved.st_size  # overwritten in place
    full.execute("ROLLBACK")
    full.close()
    again = Buffer(path=path)
    assert [again.has_taken(one) for one in ("111", "222", "333", "444")] == [True, True, True, False]
    assert notes.read_bytes().strip() == b"" and notes.stat().st_size == reserved.st_size  # room for the next ones


def test_a_holder_starts_on_a_disk_that_is_still_full_and_keeps_its_notes(tmp_path, monkeypatch):
    path = tmp_path / "holder.db"
    with Buffer(path=path)._db as db:
        db.execute("INSERT INTO taken VALUES ('old', 0)")  # past its time: the start deletes it, which needs room too
    notes = path.with_name("holder.db.settled")
    notes.write_bytes(b"111\n" + b" " * 1000)

    class Full(sqlite3.Connection):
        def execute(self, sql, *values):
            if sql.startswith("DELETE FROM taken"):
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(sql, *values)

        def executemany(self, sql, rows):
            rows = list(rows)
            if "INTO taken" in sql and rows:
                raise sqlite3.OperationalError("database or disk is full")
            return super().executemany(sql, rows)
    connect = sqlite3.connect
    with monkeypatch.context() as full:
        full.setattr(sqlite3, "connect", lambda *args, **more: connect(*args, factory=Full, **more))
        started = Buffer(path=path)
        started.note_taken(["222"])
        assert started.has_taken("111") and started.has_taken("222")
    again = Buffer(path=path)
    assert again.has_taken("111") and again.has_taken("222") and notes.read_bytes().strip() == b""


def test_two_holders_on_one_file_keep_both_their_notes(tmp_path):
    """One that starts while the other still runs: each wrote its note at the same place in the file."""
    path = tmp_path / "holder.db"
    first, second = Buffer(path=path), Buffer(path=path)
    locked = sqlite3.connect(path, isolation_level=None)
    locked.execute("BEGIN IMMEDIATE")
    first.note_taken(["111"])
    second.note_taken(["222"])
    first.note_taken(["333"])
    locked.execute("ROLLBACK")
    locked.close()
    again = Buffer(path=path)
    assert [again.has_taken(one) for one in ("111", "222", "333")] == [True] * 3


def test_two_holders_keep_each_others_notes_where_there_is_no_flock(tmp_path, monkeypatch):
    """Windows has byte locks (``msvcrt``) and no ``fcntl``: the second writer waits there too. Without a lock both read
    the same end of the notes, and one note was lost."""
    import fcntl
    import threading
    from pm import filesystem

    def locking(fd, mode, _size):  # the byte lock of Windows, on this system's own
        try:
            fcntl.flock(fd, fcntl.LOCK_UN if mode == "unlock" else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as held:
            raise OSError(errno.EACCES, "locked") from held
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK="lock", LK_UNLCK="unlock", locking=locking))
    monkeypatch.setattr(filesystem, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    monkeypatch.setattr("fabric.connector.buffer.fcntl", None, raising=False)
    path = tmp_path / "holder.db"
    first, second = Buffer(path=path), Buffer(path=path)
    entered = threading.Event()

    def enter():
        with second._notes_aside():
            entered.set()
    with first._notes_aside() as notes:
        other = threading.Thread(target=enter)
        other.start()
        assert not entered.wait(0.5)
        notes.write(b"111\n")
    other.join(20)
    assert entered.is_set()


@pytest.mark.asyncio
async def test_a_killed_holders_uploads_are_kept_for_the_next_one_and_not_in_the_temp_folder(held, tmp_path, monkeypatch):
    """Each killed holder left an empty ``connector-uploads-*`` folder in the temp directory."""
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temp"))
    path = tmp_path / "holder.db"
    killed = DiscordOutbound(held, ConnectorServer(lambda _: []), chats=Buffer(path=path))
    uploaded, old = killed._store("report.txt", b"data"), killed._store("never-sent.txt", b"1")
    os.utime(old.parent, (1, 1))
    after = DiscordOutbound(held, ConnectorServer(lambda _: []), chats=Buffer(path=path))
    after._store("new.txt", b"2")
    assert uploaded.read_bytes() == b"data" and not old.exists() and not any((tmp_path / "temp").iterdir())
    after._server.media = {"id": uploaded}  # the gateway names the file it gave the holder before this one
    answer = await after._send_media({"op": "send_media", "chat_id": CHAT, "media_kind": "document", "content": "",
                                      "source_url": "http://holder/relay/media/id", "metadata": {}, "send_key": "k",
                                      "sha256": hashlib.sha256(b"data").hexdigest()})
    assert answer["success"] and not uploaded.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "clarify"])
async def test_a_card_whose_answer_never_came_keeps_its_buttons(kind, server, held, host, monkeypatch):
    """07d87f9c73d3: with the link away past ``SEND_AGAIN_S`` the prompt was taken down. The card in the chat had
    dead buttons, and the turn went on with no answer."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)  # this host is behind a holder
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    carry_out = server.outbound

    async def answer_lost(link, frame):
        answer = await carry_out(link, frame)
        host._transport.hold_redial()
        await link.ws.close()
        return answer
    server.outbound = answer_lost
    if kind == "approval":
        asked = await host.send_exec_approval(CHAT, "rm -rf build", "key", request_id="r1")
    else:
        asked = await host.send_clarify(CHAT, "Which one?", ["red", "blue"], "q1", "key")
    assert asked.success, "taken for no buttons here, it is asked again as text or the turn goes on"
    [card] = [m for m in held._client.channels[13].posted.values() if m.view is not None]
    prompt_id = card.view.children[0].custom_id.split(":")[1]
    assert prompt_id in host._pending_prompts


@pytest.mark.asyncio
async def test_a_card_that_never_left_is_not_counted_as_asked(host, monkeypatch):
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.2)
    monkeypatch.setattr(host._transport, "send_outbound", AsyncMock(
        return_value={"success": False, "error": "relay transport not connected"}))
    asked = await host.send_exec_approval(CHAT, "rm -rf build", "key", request_id="r1")
    assert not asked.success and not host._pending_prompts


@pytest.mark.asyncio
async def test_a_file_that_arrived_is_asked_about_again_and_posted_once(server, held, host, monkeypatch, tmp_path):
    """The file was in the chat, its answer was lost with the link, and the chat was told that it may not be."""
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)  # this host is behind a holder
    monkeypatch.setattr(host._transport._redial, "next_delay", lambda: 0.01)
    carry_out, lost = server.outbound, []

    async def answer_lost(link, frame):
        answer = await carry_out(link, frame)
        if not lost:
            lost.append(frame)
            await link.ws.close()
        return answer
    server.outbound = answer_lost
    (tmp_path / "report.txt").write_text("data")
    result = await host.send_document(CHAT, str(tmp_path / "report.txt"))
    assert lost and result.success and not (result.raw_response or {}).get("ambiguous")
    assert [m["files"] for m in held._client.shown()] == [[("report.txt", b"data")]]


@pytest.mark.asyncio
async def test_a_forum_reply_with_a_refused_part_is_not_counted_as_delivered(server, held, host, monkeypatch):
    """a49e15dec867: part of the text was missing, the send reported success, and nobody was told."""
    client = held._client
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, channel: channel.id == 12)
    monkeypatch.setattr(outbound_module, "_PART_AGAIN_S", (0, 0))
    refuse = ["middle"] * 2
    post = fake_channel(client, Thread, 77)
    client.channels[77] = post
    send = post.send

    async def refusing(content=None, **more):
        if refuse and "middle" in (content or ""):
            refuse.pop()
            raise RuntimeError("503 Service Unavailable")
        return await send(content, **more)
    post.send = refusing

    async def create_thread(*, name, content, **_):
        return SimpleNamespace(id=77, thread=post, message=await send(content))
    client.channels[12].create_thread = create_thread
    text = "a" * 1900 + "\n" + "middle " * 250 + "\n" + "z" * 1900
    direct = await held._send_to_forum(client.channels[12], text)
    assert not direct.success and direct.raw_response["undelivered_chunks"]
    post.posted.clear()
    refuse[:] = ["middle"] * 2
    answer = await _raw(host, op="send", chat_id="12", content=text)  # the holder posts the refused part again
    shown = "".join(m["text"] for m in client.shown())
    assert answer["success"] and shown.count("middle") == 250 and "z" * 1900 in shown
    assert {m["in"] for m in client.shown()} == {77}
    post.posted.clear()
    refuse[:] = ["middle"] * 50
    answer = await _raw(host, op="send", chat_id="12", content=text)
    assert not answer["success"] and answer["partial_overflow"]
    assert client.shown()[-1] == {**client.shown()[-1], "in": 77, "text": outbound_module.INCOMPLETE_LINE}
    assert "z" * 1900 in client.shown()[-2]["text"], "given up, the refused part does not keep back the one after it"


#: Discord may have the message: no answer in time, or a connection that ended before the answer.
NO_ANSWER = pytest.mark.parametrize(
    "error", [TimeoutError(), aiohttp.ServerDisconnectedError(), aiohttp.ClientOSError(32, "gone")],
    ids=["timeout", "disconnected", "broken"])


@pytest.mark.asyncio
@NO_ANSWER
@pytest.mark.parametrize("where", ["channel", "forum"])
async def test_a_file_discord_never_answered_for_is_posted_once(held, host, monkeypatch, tmp_path, where, error):
    """The holder said "timed out", which the host took for a lost answer of the holder's own: it asked again under the
    same key, and the file was posted a second time."""
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)  # this host is behind a holder
    channel, tries = held._client.channels[13 if where == "channel" else 12], []
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, one: where == "forum" and one is channel)

    async def no_answer(*_, **more):
        tries.append(more)
        raise error
    channel.send = channel.create_thread = no_answer
    (tmp_path / "report.txt").write_text("data")
    held._client.channels[13].send = no_answer if where == "channel" else held._client.channels[13].send
    result = await asyncio.wait_for(host.send_document(str(channel.id), str(tmp_path / "report.txt")), 20)
    assert len([one for one in tries if "file" in one or "files" in one]) == 1
    assert result.success and result.raw_response["ambiguous"]  # "could not confirm", not "was not delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ServerDisconnectedError()], ids=["timeout", "disconnected"])
@pytest.mark.parametrize("behind_holder", [True, False])
async def test_a_forum_reply_with_an_unanswered_part_opens_one_post(held, host, monkeypatch, behind_holder, error):
    """The next try of the key opened a second post with the same beginning. A local connection makes no second try."""
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, channel: channel.id == 12)
    client, opened, by_nonce = held._client, [], {}
    post = client.channels[77] = fake_channel(client, Thread, 77)
    send = post.send

    async def first_unanswered(content=None, *, nonce=None, **more):  # Discord posts a nonce once
        if nonce is None or nonce not in by_nonce:
            by_nonce[nonce] = await send(content, **more)
            if len(by_nonce) == 1:
                raise error
        return by_nonce[nonce]
    post.send = first_unanswered

    async def create_thread(*, name, content, **_):
        opened.append(name)
        return SimpleNamespace(id=77, thread=post, message=await send(content))
    client.channels[12].create_thread = create_thread
    text = "a" * 1900 + "\n" + "b" * 1900 + "\n" + "c" * 1900
    result = await (host if behind_holder else held)._send_with_retry("12", text, base_delay=0.01)
    assert len(opened) == 1 and result.success is behind_holder
    assert [m["text"][:1] for m in client.shown()] == (["a", "b", "c"] if behind_holder else ["a", "b"])


@pytest.mark.asyncio
@pytest.mark.parametrize("key, error", [({}, TimeoutError()), ({"send_key": "k"}, TimeoutError()),
                                        ({"send_key": "k"}, aiohttp.ServerDisconnectedError())],
                         ids=["no key-timeout", "key-timeout", "key-disconnected"])
async def test_the_holder_does_not_post_an_unanswered_forum_part_again(held, host, monkeypatch, key, error):
    """Discord took the part and the connection ended: the holder took it for a refused one and posted it again."""
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, channel: channel.id == 12)
    monkeypatch.setattr(outbound_module, "_PART_AGAIN_S", (0, 0, 0))
    client, tries = held._client, []
    post = client.channels[77] = fake_channel(client, Thread, 77)
    send = post.send

    async def first_unanswered(content=None, **more):
        tries.append(content[:1])
        made = await send(content, **{name: value for name, value in more.items() if name != "nonce"})
        if len(tries) == 1:
            raise error
        return made
    post.send = first_unanswered

    async def create_thread(*, name, content, **_):
        return SimpleNamespace(id=77, thread=post, message=await send(content))
    client.channels[12].create_thread = create_thread
    answer = await _raw(host, op="send", chat_id="12", content="a" * 1900 + "\n" + "b" * 1900 + "\n" + "c" * 1900, **key)
    assert tries == ["b"] and not answer["success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [1, 99], ids=["once", "always"])
@pytest.mark.parametrize("arrived", [True, False])
async def test_a_forum_report_without_a_key_is_whole_after_a_disconnect(held, host, monkeypatch, arrived, lost):
    """A cron report has no key, so no host sends it again: one disconnect on a part lost that part and all after it."""
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, channel: channel.id == 12)
    monkeypatch.setattr(outbound_module, "_PART_AGAIN_S", (0, 0, 0))
    client, by_nonce, hits = held._client, {}, []
    post = client.channels[77] = fake_channel(client, Thread, 77)
    send = post.send

    async def disconnecting(content=None, *, nonce=None, **more):  # Discord posts a nonce once
        hit = content.startswith("b") and len(hits) < lost
        if hit:
            hits.append(nonce)
        if hit and not arrived:
            raise aiohttp.ServerDisconnectedError
        if nonce is None or nonce not in by_nonce:
            by_nonce[nonce] = await send(content, **more)
        if hit:
            raise aiohttp.ServerDisconnectedError
        return by_nonce[nonce]
    post.send = disconnecting

    async def create_thread(*, name, content, **_):
        return SimpleNamespace(id=77, thread=post, message=await send(content))
    client.channels[12].create_thread = create_thread
    text = "\n".join(letter * 1900 for letter in "abcd")
    for _ in range(2):  # the same report the next day is a post of its own
        hits.clear()
        post.posted.clear()
        answer = await _raw(host, op="send", chat_id="12", content=text)
        shown = [m["text"] for m in client.shown()]
        assert [one[:1] for one in shown if one != outbound_module.INCOMPLETE_LINE] == (
            ["a", "b", "c", "d"] if arrived or lost == 1 else ["a", "c", "d"])
        assert answer["success"] is (lost == 1)
        assert (outbound_module.INCOMPLETE_LINE in shown) is (lost == 99)


@pytest.mark.asyncio
@NO_ANSWER
@pytest.mark.parametrize("where", ["channel", "forum"])
async def test_images_discord_never_answered_for_are_posted_once(held, monkeypatch, tmp_path, where, error):
    """One message with all of them; they are not uploaded one by one after it, here or by the caller ("")."""
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, _: where == "forum")
    tries = []

    async def no_answer(*_, **more):
        tries.append(more)
        raise error
    held._client.channels[13].send = held._client.channels[13].create_thread = no_answer
    for name in ("one.png", "two.png"):
        (tmp_path / name).write_bytes(b"image")
    result = await held.send_multiple_images(CHAT, [(f"file://{tmp_path / name}", "") for name in ("one.png", "two.png")])
    assert len(tries) == 1 and not result.success
    assert list(result.raw_response["undelivered_images"].values()) == ["", ""]


@pytest.mark.asyncio
@NO_ANSWER
async def test_an_album_image_discord_never_answered_for_is_posted_once(held, host, monkeypatch, tmp_path, error):
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)
    for name in ("one.png", "two.png"):
        (tmp_path / name).write_bytes(b"image")
    assert (await host.send_image_file(CHAT, str(tmp_path / "one.png"))).success
    edit = Posted.edit

    async def unanswered(self, **changes):
        await edit(self, **changes)
        raise error
    monkeypatch.setattr(Posted, "edit", unanswered)
    result = await host.send_image_file(CHAT, str(tmp_path / "two.png"))
    assert result.raw_response["ambiguous"]
    assert sum(name == "two.png" for m in held._client.shown() for name, _ in m["files"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("behind_holder", [True, False])
async def test_a_forum_post_discord_never_answered_for_is_opened_once(held, host, monkeypatch, behind_holder):
    monkeypatch.setattr("gateway.relay.holder_link.process_has_holder", lambda: True)
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, channel: channel.id == 12)
    opened = []

    async def unanswered(**post):
        opened.append(post)
        raise TimeoutError
    held._client.channels[12].create_thread = unanswered
    sent = (host if behind_holder else held)._send_with_retry("12", "a" * 1900 + "\n" + "b" * 1900, base_delay=0.01)
    assert not (await asyncio.wait_for(sent, 20)).success and len(opened) == 1


@pytest.mark.asyncio
async def test_a_forum_post_discord_never_answered_for_is_not_opened_by_the_next_try_of_its_key(held, host, monkeypatch):
    """The holder's first answer is lost on the link: the gateway asks again under the key, and the same holder, which
    had forgotten that the post may be there, opened a second one."""
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, channel: channel.id == 12)
    opened = []

    async def unanswered(**post):
        opened.append(post)
        raise TimeoutError
    held._client.channels[12].create_thread = unanswered
    first, again = [await _raw(host, op="send", chat_id="12", content="a report", send_key="k") for _ in range(2)]
    assert len(opened) == 1 and again == first and not first["success"]
    assert first["partial_overflow"]  # the gateway ends its tries on this


@pytest.mark.asyncio
async def test_a_retry_key_goes_on_only_in_a_post_of_its_own_forum(held, monkeypatch):
    """The post a key opened was looked up by the key alone: a reply to another forum went on in it."""
    monkeypatch.setattr(type(held), "_is_forum_parent", lambda self, channel: channel.id in (12, 14))
    client, posts = held._client, {}

    def forum(forum_id, post_id):
        post = posts[forum_id] = fake_channel(client, Thread, post_id)

        async def create_thread(*, name, content, **_):
            return SimpleNamespace(id=post_id, thread=post, message=await post.send(content))
        return SimpleNamespace(id=forum_id, create_thread=create_thread)
    one, other = forum(12, 77), forum(14, 78)
    text = "a" * 1900 + "\n" + "b" * 1900
    for where in (other, one):
        assert (await held._send_to_forum(where, text, {"send_key": "k"})).success
    assert [len(posts[forum_id].posted) for forum_id in (12, 14)] == [2, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["send_document", "send_image_file"])
async def test_a_file_a_killed_holder_was_posting_is_not_posted_by_the_next_one(call, server, held, host, monkeypatch,
                                                                                tmp_path):
    """Discord had the file, the holder was killed before it read the answer, and the next holder posted it again."""
    for where in ("gateway.relay.adapter.process_has_holder", "gateway.relay.holder_link.process_has_holder"):
        monkeypatch.setattr(where, lambda: object())  # this host is behind a holder
    monkeypatch.setattr(host._transport._redial, "next_delay", lambda: 0.01)
    path = tmp_path / "holder.db"
    chats = Buffer(path=path)
    chats.add(("discord", "1", "12"), {"source": {"chat_id": "12", "thread_id": CHAT}})
    server.out._chats = chats
    channel, posted = held._client.channels[13], asyncio.Event()
    send, first = channel.send, server.outbound

    async def never_answered(*args, **more):
        made = await send(*args, **more)
        if more.get("file") or more.get("files"):
            posted.set()
            await asyncio.Event().wait()  # the killed process never goes on
        return made
    channel.send = never_answered

    async def until_killed(link, frame):
        if frame["action"]["op"] != "send_media":
            return await first(link, frame)
        going = asyncio.create_task(first(link, frame))
        await posted.wait()
        channel.send = send
        server.out = DiscordOutbound(held, server, chats=Buffer(path=path))  # the next holder, on the same file
        await link.ws.close()
        return await going
    server.outbound = until_killed
    (tmp_path / "report.png").write_bytes(b"data")
    result = await asyncio.wait_for(getattr(host, call)(CHAT, str(tmp_path / "report.png")), 30)
    shown = held._client.shown()
    assert sum(bool(m["files"]) for m in shown) == 1
    assert result.raw_response["ambiguous"] and "could not confirm" in shown[-1]["text"]


@pytest.mark.asyncio
async def test_a_file_discord_refused_is_posted_by_the_next_try_of_its_key(held, tmp_path):
    """Also by another holder: only a try whose end is not known keeps the next one from posting."""
    path = tmp_path / "holder.db"
    out = DiscordOutbound(held, ConnectorServer(lambda _: []), chats=Buffer(path=path))
    channel = held._client.channels[13]
    send, channel.send = channel.send, AsyncMock(side_effect=RuntimeError("500 Internal Server Error"))
    uploaded = out._store("report.txt", b"data")
    action = {"op": "send_media", "chat_id": CHAT, "media_kind": "document", "content": "", "metadata": {},
              "source_url": "http://holder/relay/media/id", "send_key": "k", "filename": "report.txt",
              "sha256": hashlib.sha256(b"data").hexdigest()}
    out._server.media = {"id": uploaded}
    refused = await out._send_media(action)
    assert not refused["success"] and not refused.get("delivery_uncertain")
    channel.send = send
    after = DiscordOutbound(held, ConnectorServer(lambda _: []), chats=Buffer(path=path))
    after._server.media = {"id": uploaded}
    assert (await after._send_media(action))["success"]
    assert [m["files"] for m in held._client.shown()] == [[("report.txt", b"data")]]


@pytest.mark.asyncio
@pytest.mark.parametrize("unanswered", ["native", "file"])
@pytest.mark.parametrize("behind_holder", [True, False])
@NO_ANSWER
async def test_a_voice_message_discord_never_answered_for_is_posted_once(held, host, monkeypatch, tmp_path, unanswered,
                                                                         behind_holder, error):
    """It was posted again as a file, so the chat had it twice."""
    monkeypatch.setattr("gateway.relay.adapter.process_has_holder", lambda: True)
    monkeypatch.setattr(held, "_ogg_opus_voice_payload", AsyncMock(
        return_value=(b"OggS", 1.0) if unanswered == "native" else None))
    tries = []

    async def no_answer(*_, **more):
        tries.append(more)
        raise error
    held._client.request = no_answer
    channel, send = held._client.channels[13], held._client.channels[13].send
    channel.send = lambda *args, **more: (no_answer if "file" in more else send)(*args, **more)
    (tmp_path / "note.ogg").write_bytes(b"OggS")
    sent = (host if behind_holder else held).send_voice(CHAT, str(tmp_path / "note.ogg"))
    result = await asyncio.wait_for(sent, 20)
    assert len(tries) == 1
    assert result.raw_response["ambiguous" if behind_holder else "delivery_uncertain"]
    assert result.success is behind_holder  # "could not confirm" is said in the chat, and counts as sent


@pytest.mark.asyncio
async def test_a_native_voice_message_discord_refused_still_goes_out_as_a_file(held, monkeypatch, tmp_path):
    monkeypatch.setattr(held, "_ogg_opus_voice_payload", AsyncMock(return_value=(b"OggS", 1.0)))
    held._client.request = AsyncMock(side_effect=RuntimeError("400 Bad Request"))
    (tmp_path / "note.ogg").write_bytes(b"OggS")
    assert (await held.send_voice(CHAT, str(tmp_path / "note.ogg"))).success
    assert [m["files"] for m in held._client.shown()] == [[("note.ogg", b"OggS")]]


@pytest.mark.asyncio
@NO_ANSWER
@pytest.mark.parametrize("call", ["send_voice", "send_document"])
async def test_a_channel_lookup_without_an_answer_is_no_possible_upload(held, monkeypatch, tmp_path, call, error):
    monkeypatch.setattr(held, "_resolve_channel", AsyncMock(side_effect=error))
    (tmp_path / "note.ogg").write_bytes(b"OggS")
    result = await getattr(held, call)(CHAT, str(tmp_path / "note.ogg"))
    assert not result.success and result.error and not result.raw_response


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError("channel lookup timed out"), ConnectionRefusedError("timed out")],
                         ids=["unanswered", "never left"])
async def test_the_host_does_not_take_a_failed_channel_lookup_for_a_possible_upload(server, held, host, monkeypatch,
                                                                                    tmp_path, error):
    """The host reads "timed out" in an error as a lost answer: the chat was told that the file may be there."""
    for where in ("gateway.relay.adapter.process_has_holder", "gateway.relay.holder_link.process_has_holder"):
        monkeypatch.setattr(where, lambda: object())  # this host is behind a holder
    monkeypatch.setattr("gateway.relay.holder_link.SEND_AGAIN_S", 0.1)
    server.out._chats.add(("discord", "1", "12"), {"source": {"chat_id": "12", "thread_id": CHAT}})
    monkeypatch.setattr(held, "_resolve_channel", AsyncMock(side_effect=error))
    (tmp_path / "a.pdf").write_bytes(b"data")
    result = await asyncio.wait_for(host.send_document(CHAT, str(tmp_path / "a.pdf")), 20)
    assert not (result.raw_response or {}).get("ambiguous")
