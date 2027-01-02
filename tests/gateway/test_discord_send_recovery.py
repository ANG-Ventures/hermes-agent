"""A reply Discord's API did not take is sent when the API answers again, and only what it lacks (t_309adf95).

The adapter stays up through such an outage (discord.py reconnects by itself), so the reply waited in the ledger for the
next restart. The real runner, ledger and Discord adapter; Discord is a channel that posts a nonce once.
"""

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.delivery_ledger import RECONNECTED_MARKER
from gateway.platforms.event import MessageEvent
from plugins.platforms.discord.adapter import DiscordAdapter
from tests.waiting import async_wait_until

PARTS = [f"part-{n} " + "x" * 1500 for n in (1, 2, 3)]
REPLY = "\n\n".join(PARTS)


class Discord:
    """``fault(text)`` names what happens to a post: None, "refused" or "lost" (posted, and the answer never came)."""

    id, guild = 555, None

    def __init__(self):
        self.asked, self.up, self.fault, self.shown, self.nonces, self.remembers = 0, True, lambda _text: None, [], {}, True

    async def send(self, content=None, reference=None, nonce=None, **_kwargs):
        assert nonce is None or len(nonce) <= 25, "Discord refuses a longer nonce"
        fault = self.fault(content)
        if fault == "refused":
            raise ConnectionRefusedError("connection refused")
        if nonce is None or not self.remembers or nonce not in self.nonces:
            self.shown.append(content)
            self.nonces[nonce] = SimpleNamespace(id=9000 + len(self.shown))
        if fault == "lost":
            raise ConnectionResetError("connection reset")
        return self.nonces[nonce]

    async def request(self, _route, **_kwargs):
        self.asked += 1
        if not self.up:
            raise ConnectionRefusedError("connection refused")

    def replies(self):
        return [text for text in self.shown if "Message delivery failed" not in text]


@pytest_asyncio.fixture
async def rig(monkeypatch):
    from gateway.run import GatewayRunner

    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda delay, *args: sleep(min(delay, 0.01), *args))
    runner, discord = GatewayRunner(GatewayConfig()), Discord()
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._client = MagicMock(get_channel=lambda _id: discord, user=SimpleNamespace(id=1),
                                http=SimpleNamespace(request=discord.request))
    runner._running = adapter._running = True
    adapter.gateway_runner, runner.adapters = runner, {Platform.DISCORD: adapter}

    async def reply(text):
        source = adapter.build_source(chat_id="555", chat_type="dm", user_id="7")
        await adapter.send_final_ledgered(
            MessageEvent(text="q", source=source, message_id="77"), "k", text, {"notify": True}, reply_to=None)

    yield SimpleNamespace(discord=discord, adapter=adapter, runner=runner, reply=reply)
    tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def row():
    from hermes_constants import get_hermes_home
    with sqlite3.connect(f"file:{get_hermes_home() / 'state.db'}?mode=ro", uri=True) as db:
        return db.execute("SELECT state, attempts FROM delivery_obligations").fetchone()


async def delivered():
    await async_wait_until(lambda: row()[0] == "delivered", what="the reply to be delivered")


@pytest.mark.asyncio
async def test_a_reply_due_in_an_outage_is_sent_when_discord_answers_and_waiting_spends_no_try(rig):
    rig.discord.up, rig.discord.fault = False, lambda _text: "refused"
    await rig.reply("the answer")
    await async_wait_until(lambda: rig.discord.asked > 10, what="Discord to be asked many times")
    assert rig.discord.shown == [] and row() == ("failed", 0)
    rig.discord.up, rig.discord.fault = True, lambda _text: None
    await delivered()
    assert rig.discord.shown == ["the answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["refused", "lost"])
async def test_a_long_reply_cut_by_an_outage_goes_on_from_the_part_that_is_missing(rig, fault):
    rig.discord.up, rig.discord.fault = False, lambda text: fault if "part-1" not in text else None
    await rig.reply(REPLY)
    rig.discord.up, rig.discord.fault = True, lambda _text: None
    await delivered()
    assert [text[:6] for text in rig.discord.replies()] == ["part-1", "part-2", "part-3"]


@pytest.mark.asyncio
async def test_a_reply_whose_answer_is_lost_at_every_try_is_shown_once(rig):
    rig.discord.up, rig.discord.fault = False, lambda _text: "lost"
    await rig.reply("the answer")
    rig.discord.up, rig.discord.fault = True, lambda _text: None
    await delivered()
    assert rig.discord.replies() == ["the answer"]


@pytest.mark.asyncio
async def test_the_notice_of_a_failed_reply_does_not_stand_for_the_reply(rig):
    """Posted under the reply's key, the notice was Discord's answer to the next try of the reply, which never came."""
    rig.discord.up, rig.discord.fault = False, lambda text: "refused" if "answer" in text else None
    await rig.reply("the answer")
    assert len(rig.discord.shown) == 1 and rig.discord.replies() == []
    rig.discord.up, rig.discord.fault = True, lambda _text: None
    await delivered()
    assert rig.discord.replies() == ["the answer"]


@pytest.mark.asyncio
async def test_a_second_copy_discord_may_no_longer_hold_back_says_so(rig, monkeypatch):
    from plugins.platforms.discord import send_recovery
    monkeypatch.setattr(send_recovery, "_POSTED_ONCE_S", -1.0)
    rig.discord.up, rig.discord.fault = False, lambda _text: "lost"
    await rig.reply("the answer")
    rig.discord.up, rig.discord.fault, rig.discord.remembers = True, lambda _text: None, False
    await delivered()
    assert rig.discord.replies()[-1] == RECONNECTED_MARKER + "the answer"


@pytest.mark.asyncio
async def test_a_reply_that_fails_while_the_waiting_ones_are_sent_is_sent_too(rig):
    """Its row may be written after the running pass read the ledger."""
    sweep, passes = rig.runner._redeliver_failed_obligations_for_platform, []

    async def sweep_then_fail(platform, **kwargs):
        queued = await sweep(platform, **kwargs)
        passes.append(queued)
        if len(passes) == 1:
            rig.discord.fault = lambda text: "refused" if text == "second" else None
            await rig.reply("second")
            rig.discord.fault = lambda _text: None
        return queued
    rig.runner._redeliver_failed_obligations_for_platform = sweep_then_fail
    rig.discord.up, rig.discord.fault = False, lambda _text: "refused"
    await rig.reply("first")
    rig.discord.up, rig.discord.fault = True, lambda _text: None
    await async_wait_until(lambda: sorted(rig.discord.replies()) == ["first", "second"], what="both replies")


@pytest.mark.asyncio
async def test_a_reply_refused_while_the_api_answers_goes_when_discord_takes_a_post_again(rig):
    """Only the posting was down: the resends failed too, and the last try then waited for a restart."""
    from hermes_constants import get_hermes_home
    rig.discord.up, rig.discord.fault = False, lambda _text: "refused"
    await rig.reply("first")
    with sqlite3.connect(get_hermes_home() / "state.db") as db:
        db.execute("UPDATE delivery_obligations SET attempts = 1")  # the first resend failed as well
    rig.discord.up = True
    await async_wait_until(lambda: row() == ("failed", 2), what="the second resend to fail")
    rig.discord.fault = lambda _text: None
    await rig.reply("second")
    await async_wait_until(lambda: sorted(rig.discord.replies()) == ["first", "second"], what="both replies")


@pytest.mark.asyncio
async def test_a_forum_part_that_was_passed_over_is_posted_under_its_own_nonce(rig, monkeypatch):
    """It went out under the nonce of the part after it: Discord answered with that one, and the part was never shown."""
    thread, metadata, refused = rig.discord, {"send_key": "one-reply"}, True

    async def create_thread(name=None, content=None):
        await thread.send(content)
        return SimpleNamespace(id=777, thread=thread, message=SimpleNamespace(id=1))
    forum = SimpleNamespace(id=556, create_thread=create_thread)
    monkeypatch.setattr(rig.adapter, "_is_forum_parent", lambda channel: channel is forum)
    send = thread.send

    async def send_or_refuse(content=None, **kwargs):
        if refused and "part-2" in content:
            raise RuntimeError("400 Bad Request")
        return await send(content, **kwargs)
    thread.send = send_or_refuse
    first = await rig.adapter._send_to_forum(forum, REPLY, metadata)
    again = await rig.adapter._resume_partial_send("555", first, reply_to=None, metadata=metadata)
    assert not again.success and [text[:6] for text in thread.shown] == ["part-1", "part-3"]
    refused = False
    done = await rig.adapter._resume_partial_send("555", again, reply_to=None, metadata=metadata)
    assert done.success and [text[:6] for text in thread.shown] == ["part-1", "part-3", "part-2"]
