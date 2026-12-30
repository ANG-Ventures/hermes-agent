"""/stop, /new and /reset are acknowledged while the reply they stop is still being sent (t_83c41311).

Telegram sends one message at a time per chat. The command's answer waited for that lock, held by the blocked
reply, and the reply was cancelled only after the answer: 16 s on the in-process chat queue.
"""

import asyncio
import sqlite3

import pytest

from agent.i18n import t
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from tests.gateway.test_shared_busy_receive_loop import Adapter
from tests.waiting import async_wait_until
from hermes_constants import get_hermes_home


class OneAtATime(Adapter):
    """A send lock per chat, as Telegram's adapter has; the reply to ``one`` blocks inside it."""

    def __init__(self):
        super().__init__()
        self.lock, self.blocked, self.release = asyncio.Lock(), asyncio.Event(), asyncio.Event()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        async with self.lock:
            if content == "reply to one":
                self.blocked.set()
                await self.release.wait()
            return await super().send(chat_id, content, reply_to, metadata)


@pytest.fixture
def busy(monkeypatch):
    from gateway.run import GatewayRunner

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "fixture-user")
    # /new acts at once; with the confirmation on, its first answer is a question and stops nothing.
    (get_hermes_home() / "config.yaml").write_text("approvals:\n  destructive_slash_confirm: false\n")
    runner, adapter = GatewayRunner(GatewayConfig()), OneAtATime()
    runner.adapters = {Platform.TELEGRAM: adapter}
    adapter.gateway_runner = runner
    runner._wire_adapter_handlers(adapter)

    async def turn(event, source, quick_key, run_generation):
        return "reply to " + event.text
    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)

    def message(text):
        source = adapter.build_source(chat_id="X", chat_type="dm", user_id="fixture-user")
        return MessageEvent(text=text, source=source, message_id="m-" + text)
    return adapter, message


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/stop", "/new", "/reset"])
async def test_the_command_is_answered_before_the_blocked_reply_ends(busy, command):
    adapter, message = busy
    await adapter.handle_message(message("one"))
    await asyncio.wait_for(adapter.blocked.wait(), 10)
    await asyncio.wait_for(adapter.handle_message(message(command)), 10)
    assert adapter.sent, "the command was answered"
    assert t("gateway.stop.no_active") not in adapter.sent[0], "it did stop a reply"
    # Nothing is owed any more: the next boot must not send the reply the user stopped.
    with sqlite3.connect(f"file:{get_hermes_home() / 'state.db'}?mode=ro", uri=True) as db:
        assert db.execute("SELECT state FROM delivery_obligations").fetchall() == [("delivered",)]
    adapter.release.set()
    await adapter.handle_message(message("two"))
    await async_wait_until(lambda: "reply to two" in adapter.sent)
    assert "reply to one" not in adapter.sent


@pytest.mark.asyncio
async def test_a_queued_message_still_runs_when_the_answer_cannot_be_sent(busy, monkeypatch):
    """The turn is already cancelled by then, so the command itself must hand the session on."""
    adapter, message = busy
    await adapter.handle_message(message("one"))
    await asyncio.wait_for(adapter.blocked.wait(), 10)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("answer not sent")
    with monkeypatch.context() as patched:
        patched.setattr(adapter, "_deliver_inline_command_reply", broken)
        await asyncio.wait_for(asyncio.gather(
            adapter.handle_message(message("/stop")), return_exceptions=True), 10)
    await adapter.handle_message(message("two"))
    await async_wait_until(lambda: "reply to two" in adapter.sent)
