"""``discord_admin archive_thread``: a thread closed from its own chat stays closed (t_ca7c591a).

The tool runs through the real registry and the gateway tick through the real scopes; only Discord's HTTP is faked,
with its rule that a message posted to an archived thread reopens it."""

import json
from types import SimpleNamespace

import pytest

from gateway import thread_archive
from tools import discord_tool
from tools.registry import registry

THREAD = "1585614505604284437"
KEY = f"agent:main:discord:thread:{THREAD}:{THREAD}"


class Discord:
    def __init__(self):
        self.archived, self.type, self.fail, self.patches = False, 11, [], 0

    def request(self, method, path, token, params=None, body=None, timeout=15):
        assert path == f"/channels/{THREAD}" and token == "tok"
        if method == "PATCH":
            self.patches += 1
            if self.fail:
                raise self.fail.pop(0)
            self.archived = body["archived"]
        return {"id": THREAD, "name": "echo fixes", "type": self.type, "thread_metadata": {"archived": self.archived}}

    def post_message(self):
        self.archived = False


class Runner:
    config = SimpleNamespace(multiplex_profiles=False)

    def __init__(self):
        self.running = []

    def _running_agent_items(self):
        return [(key, object()) for key in self.running]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    discord, clock, pages = Discord(), SimpleNamespace(now=1_000_000.0), []
    monkeypatch.setattr(discord_tool, "_discord_request", discord.request)
    monkeypatch.setattr(thread_archive, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(thread_archive, "gateway_serves_home", lambda: True)
    monkeypatch.setattr(thread_archive, "_page", lambda text: pages.append(text) or True)
    return SimpleNamespace(discord=discord, clock=clock, pages=pages, runner=Runner(), home=tmp_path)


def ask(**args):
    return json.loads(registry.dispatch("discord_admin", {"action": "archive_thread", "channel_id": THREAD, **args}))


def stored(rig):
    return list((rig.home / "state" / "discord-thread-archives").glob("*"))


@pytest.mark.asyncio
async def test_a_thread_closed_from_its_own_chat_stays_closed_after_the_reply(rig):
    rig.runner.running = [KEY]
    assert ask(delay_s=10)["status"] == "scheduled"
    assert not rig.discord.archived
    rig.clock.now += 60  # the delay is over and the turn still runs
    await thread_archive.tick(rig.runner)
    assert rig.discord.patches == 0
    rig.runner.running = []
    rig.clock.now += 5  # the turn has just ended; its reply is still on the way
    await thread_archive.tick(rig.runner)
    rig.discord.post_message()
    assert rig.discord.patches == 0
    rig.clock.now += thread_archive.SETTLE_S
    await thread_archive.tick(rig.runner)
    assert rig.discord.archived and stored(rig) == [] and rig.pages == []


@pytest.mark.asyncio
async def test_a_turn_in_another_thread_does_not_hold_it(rig):
    rig.runner.running = ["agent:main:discord:thread:7:7"]
    ask(delay_s=0)
    await thread_archive.tick(rig.runner)
    assert rig.discord.archived


@pytest.mark.asyncio
async def test_a_thread_somebody_closed_first_is_done(rig):
    ask(delay_s=0)
    rig.discord.archived, rig.discord.fail = True, [discord_tool.DiscordAPIError(400, "Thread is archived")]
    await thread_archive.tick(rig.runner)
    assert stored(rig) == [] and rig.pages == []


@pytest.mark.asyncio
async def test_a_refused_archive_pages_once_and_says_why(rig):
    rig.discord.fail = [discord_tool.DiscordAPIError(403, "Missing Permissions")]
    ask(delay_s=0)
    await thread_archive.tick(rig.runner)
    await thread_archive.tick(rig.runner)
    assert len(rig.pages) == 1 and "echo fixes" in rig.pages[0] and "MANAGE_THREADS" in rig.pages[0]
    assert rig.discord.patches == 1 and stored(rig) == []


@pytest.mark.asyncio
async def test_a_discord_outage_is_retried_and_pages_only_when_the_attempts_are_used_up(rig):
    rig.discord.fail = [discord_tool.DiscordAPIError(503, "down")] * thread_archive.MAX_ATTEMPTS
    ask(delay_s=0)
    for attempt in range(1, thread_archive.MAX_ATTEMPTS + 1):
        assert rig.pages == []
        await thread_archive.tick(rig.runner)
        assert rig.discord.patches == attempt
        rig.clock.now += 3600
    assert len(rig.pages) == 1 and stored(rig) == []


@pytest.mark.asyncio
async def test_an_archive_that_reads_back_open_is_not_reported_as_done(rig, monkeypatch):
    real = rig.discord.request
    monkeypatch.setattr(discord_tool, "_discord_request", lambda method, *a, **k: (
        real(method, *a, **k) if method == "GET" else None))
    ask(delay_s=0)
    await thread_archive.tick(rig.runner)
    assert len(stored(rig)) == 1  # kept for another attempt


@pytest.mark.parametrize("args,channel_type,serves,message", [
    ({}, 0, True, "not a thread"),
    ({"delay_s": -1}, 11, True, "delay_s must be"),
    ({"delay_s": "soon"}, 11, True, "delay_s must be"),
    ({}, 11, False, "No gateway is running"),
])
def test_a_request_that_could_not_work_is_refused_in_the_same_turn(rig, monkeypatch, args, channel_type, serves, message):
    rig.discord.type = channel_type
    monkeypatch.setattr(thread_archive, "gateway_serves_home", lambda: serves)
    assert message in ask(**args)["error"]
    assert stored(rig) == []


def test_the_gateway_starts_the_watcher():
    from gateway.run import GatewayRunner
    assert "_thread_archive_watcher" in GatewayRunner._POST_RECONNECT_WATCHERS
    assert callable(GatewayRunner._thread_archive_watcher)
