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
        self.shown, self.posts, self.references, self.first_id = [], 0, [], 9000

    async def send(self, content=None, reference=None, **_kwargs):
        self.posts += 1
        fault = self.faults.get(self.posts)
        if fault is None or self.posts in self.lands:
            self.shown.append(content)
            self.references.append(reference)
        if fault is not None:
            raise fault
        return SimpleNamespace(id=self.first_id + self.posts)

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


@pytest.mark.parametrize("failed_post", [1, 2])
def test_a_connection_that_timed_out_before_the_post_left_is_tried_again(send, failed_post):
    from aiohttp import ConnectionTimeoutError

    channel = Channel({failed_post: ConnectionTimeoutError("Connection timeout to host")})
    assert send(channel).success and channel.parts() == ["part-1", "part-2", "part-3"]


@pytest.fixture
def cron(tmp_path, monkeypatch):
    """Deliver the report as cron does, over a real ledger: the lines the run reports, the standalone sends, and
    the texts a reconnect would send."""
    import threading

    import cron.scheduler_delivery as sd
    from gateway import delivery_ledger as dl
    from persistence_assembly import profile_scope

    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=tmp_path))
    monkeypatch.setattr(dl, "ledger_enabled", lambda config=None: True)
    monkeypatch.setattr(sd, "_maybe_mirror_cron_delivery", lambda *a, **k: None)
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "default")
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    def run(channel, *, reconnect=True):
        adapter, standalone, errors = _adapter(channel), [], []
        monkeypatch.setattr(sd, "_standalone_send", lambda t, content, media: standalone.append(content) or ({}, None))

        class Transport:
            is_relay = False

            async def send(self, platform, chat_id, content, metadata=None):
                return await adapter.send(chat_id, content, metadata=metadata)

        transport = Transport()
        transport.adapter = adapter
        fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
        fields.update(job={"id": "report"}, platform=Platform.DISCORD, platform_name="discord", chat_id="555",
                      transport=transport, config=GatewayConfig(), loop=loop, target_adapters={}, mirror_text="", origin={})
        t, soft = sd._TargetDelivery(**fields), []
        if not sd._deliver_via_live_adapter(
                t, REPLY, [], target_errors=soft, delivery_errors=errors, unverified_targets=[]):
            sd._deliver_standalone(t, REPLY, [], soft, errors)
        return SimpleNamespace(standalone=standalone, errors=errors,
                               owed=[row["content"] for row in dl.sweep_failed_for_runtime("discord")] if reconnect else None)

    yield run
    loop.call_soon_threadsafe(loop.stop)


def test_the_rest_of_a_cron_report_waits_for_the_reconnect(cron):
    channel = Channel({n: ConnectionResetError("connection reset") for n in (2, 3, 4)})
    run = cron(channel)
    assert channel.parts() == ["part-1"] and run.standalone == []
    assert len(run.owed) == 1 and "part-1" not in run.owed[0] and "part-2" in run.owed[0] and "part-3" in run.owed[0]


def test_two_cut_reports_that_end_alike_are_both_finished(cron):
    """The same job ran twice before Discord came back; only the first parts differ."""
    for first_id, reconnect in ((9000, False), (9500, True)):
        channel = Channel({n: ConnectionResetError("connection reset") for n in (2, 3, 4)})
        channel.first_id = first_id
        run = cron(channel, reconnect=reconnect)
    assert len(run.owed) == 2


def test_the_parts_a_reconnect_sends_survive_a_second_formatting():
    """The queued rest goes through ``send()`` again, which formats it again."""
    adapter = _adapter(Channel({}))
    text = "**bold** `code` <https://x.y/a_b>\n| a | b |\n|---|---|\n| 1_2 | *3* |\n```py\nx = '|'\n```\n`https://x.y/z`"
    once = adapter.format_message(text)
    assert adapter.format_message(once) == once


def test_a_tail_in_a_platforms_own_markup_is_not_queued(monkeypatch):
    """Telegram names its owed chunks already escaped; escaping them again would show the backslashes."""
    import cron.scheduler_delivery_standalone as standalone
    from gateway.delivery import PartialDeliveryError
    from gateway.platforms.base import SendResult

    queued, errors = [], []
    monkeypatch.setattr(standalone, "_queue_for_live_reconnect", lambda *args: queued.append(args))
    result = SendResult(success=False, error="send_path_degraded", retryable=True, raw_response={
        "partial_overflow": True, "undelivered_chunks": ("a\\.b",)})
    target = SimpleNamespace(job={"id": "report"}, where="telegram:1")
    assert standalone._live_send_was_cut(target, PartialDeliveryError("send_path_degraded", result), errors)
    assert queued == [] and len(errors) == 1


def test_a_cron_report_whose_second_part_gets_no_answer_is_not_sent_again(cron):
    channel = Channel({2: asyncio.TimeoutError()}, lands=(2,))
    run = cron(channel)
    assert channel.parts() == ["part-1", "part-2"]
    assert run.standalone == [] and run.owed == [] and len(run.errors) == 1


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
