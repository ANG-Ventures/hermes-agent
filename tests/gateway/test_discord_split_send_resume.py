"""A long Discord reply that breaks off goes on from the next message; it is not posted again (t_cb0d6d9b).

Every test drives the real ``_send_with_retry`` and the real Discord adapter over a channel double.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.delivery import DeliveryRouter, DeliveryTarget
from gateway.platforms import base
from plugins.platforms.discord.adapter import DiscordAdapter

# Three messages: each paragraph fills most of one.
PARTS = [f"part-{n} " + "x" * 1500 for n in (1, 2, 3)]
REPLY = "\n\n".join(PARTS)


class Channel:
    """``faults`` maps the number of a post (from 1) to its error; ``lands`` are the failed posts that did arrive."""

    def __init__(self, faults, lands=()):
        self.id, self.guild, self.faults, self.lands = 555, None, faults, lands
        self.shown, self.posts, self.references = [], 0, []

    async def send(self, content=None, reference=None, **_kwargs):
        self.posts += 1
        fault = self.faults.get(self.posts)
        if fault is None or self.posts in self.lands:
            self.shown.append(content)
            self.references.append(reference)
        if fault is not None:
            raise fault
        return SimpleNamespace(id=9000 + self.posts)

    def parts(self):
        return [next(f"part-{n}" for n in (1, 2, 3) if f"part-{n}" in text) for text in self.shown]


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    async def sleep(_delay):
        return None

    monkeypatch.setattr(base.asyncio, "sleep", sleep)


def _adapter(channel):
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._client = MagicMock(get_channel=lambda _id: channel, user=SimpleNamespace(id=1))
    return adapter


@pytest.fixture
def send():
    def run(channel, reply=REPLY):
        return asyncio.run(_adapter(channel)._send_with_retry("555", reply, reply_to="77", metadata={"notify": True}))

    return run


def test_a_reply_cut_after_its_first_part_ends_as_three_messages(send):
    channel = Channel({2: ConnectionResetError("connection reset")})
    result = send(channel)
    assert result.success and channel.parts() == ["part-1", "part-2", "part-3"]
    assert result.raw_response["message_ids"] == ["9001", "9003", "9004"], "the ids of the first try are kept"
    assert [ref is not None for ref in channel.references] == [True, False, False], "only the first part is the reply"


def test_each_retry_goes_on_from_where_the_last_one_stopped(send):
    channel = Channel({2: ConnectionResetError("connection reset"), 4: ConnectionResetError("connection reset")})
    assert send(channel).success
    assert channel.parts() == ["part-1", "part-2", "part-3"]


def test_a_refused_part_does_not_post_the_reply_again(send):
    channel = Channel({2: RuntimeError("400 Bad Request")})
    result = send(channel)
    assert not result.success and channel.parts() == ["part-1"]


@pytest.mark.parametrize("reply, faults, shown", [
    ("part-1 short", {1: asyncio.TimeoutError()}, ["part-1"]),
    (REPLY, {2: asyncio.TimeoutError()}, ["part-1", "part-2"]),
])
def test_a_part_with_no_answer_may_have_arrived_and_is_not_posted_again(send, reply, faults, shown):
    """The timeout carries no text. It is reported as one, which the callers read as "unknown"."""
    channel = Channel(faults, lands=tuple(faults))
    result = send(channel, reply)
    assert not result.success and base.BasePlatformAdapter._is_timeout_error(result.error)
    assert channel.parts() == shown


def test_a_retry_that_gets_no_answer_is_not_followed_by_a_plain_text_copy(send):
    channel = Channel({1: ConnectionResetError("connection reset"), 2: asyncio.TimeoutError()}, lands=(2,))
    assert not send(channel).success and channel.parts() == ["part-1"]


def test_a_cron_report_cut_after_its_first_part_ends_as_three_messages():
    """The live cron send goes through the router, which has no retry of its own."""
    channel = Channel({2: ConnectionResetError("connection reset")})
    router = DeliveryRouter(GatewayConfig(), {Platform.DISCORD: _adapter(channel)})
    result = asyncio.run(router._deliver_to_platform(DeliveryTarget.parse("discord:555"), REPLY, {"job_id": "report"}))
    assert result.success and channel.parts() == ["part-1", "part-2", "part-3"]


def test_a_channel_lookup_that_times_out_does_not_end_the_retries():
    channel, lookups = Channel({2: ConnectionResetError("connection reset")}), []

    async def resolve(_target):
        lookups.append(1)
        if len(lookups) == 2:
            raise asyncio.TimeoutError
        return channel

    adapter = _adapter(channel)
    adapter._resolve_channel = resolve
    assert asyncio.run(adapter._send_with_retry("555", REPLY)).success
    assert channel.parts() == ["part-1", "part-2", "part-3"]
