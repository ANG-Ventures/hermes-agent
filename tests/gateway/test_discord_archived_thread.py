"""An archived Discord thread refuses edits (400, code 50083): the bubble stops, and a refused final leaves a receipt."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from plugins.platforms.discord.adapter import DiscordAdapter
from tests.gateway.test_progress_bubble_reconnect import _long_call_agent, _Registry, _turn
from tests.gateway.test_run_progress_topics import ProgressCaptureAdapter

ARCHIVED = "400 Bad Request (error code: 50083): Thread is archived"


class _Chat:
    def __init__(self, chat_id, *, refuses=None, parent_id=None):
        self.id, self.guild, self.parent_id, self.refuses, self.sent = chat_id, None, parent_id, refuses, []

    def get_partial_message(self, message_id):
        async def edit(**_kwargs):
            raise RuntimeError(self.refuses)

        return SimpleNamespace(id=message_id, edit=edit)

    async def send(self, content=None, **_kwargs):
        if self.refuses:
            raise RuntimeError(self.refuses)
        self.sent.append(content)
        return SimpleNamespace(id=9000 + len(self.sent))


def _adapter(*chats):
    by_id = {chat.id: chat for chat in chats}
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._client = MagicMock(get_channel=by_id.get, user=SimpleNamespace(id=1))
    return adapter


@pytest.mark.parametrize("text", ["short", "x" * 4500])
def test_an_edit_in_an_archived_thread_is_typed_and_not_an_error(text, caplog):
    adapter = _adapter(_Chat(555, refuses=ARCHIVED, parent_id=77))
    with caplog.at_level(logging.INFO):
        result = asyncio.run(adapter.edit_message("555", "1", text, finalize=True))
    assert not result.success and not result.retryable
    assert result.raw_response == {"thread_archived": True}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_another_edit_failure_is_still_an_error(caplog):
    adapter = _adapter(_Chat(555, refuses="403 Forbidden (error code: 50001): Missing Access"))
    result = asyncio.run(adapter.edit_message("555", "1", "short"))
    assert not result.success and result.raw_response is None
    assert [r for r in caplog.records if r.levelno == logging.ERROR]


@pytest.mark.parametrize("refusal", [ARCHIVED, "403 Forbidden (error code: 160005): Thread is locked"])
def test_a_refused_final_leaves_one_receipt_in_the_parent(refusal):
    thread, parent = _Chat(555, refuses=refusal, parent_id=77), _Chat(77)
    adapter = _adapter(thread, parent)

    async def deliver():
        for _ in range(2):  # the ledger's redelivery repeats the same reply
            last = await adapter._send_with_retry("555", "the private answer", metadata={"notify": True})
        return last

    result = asyncio.run(deliver())
    assert not result.success, "the reply itself was not delivered"
    assert len(parent.sent) == 1 and "<#555>" in parent.sent[0]
    assert "private answer" not in parent.sent[0]


def test_two_replies_with_the_same_text_leave_a_receipt_each():
    thread, parent = _Chat(555, refuses=ARCHIVED, parent_id=77), _Chat(77)
    adapter = _adapter(thread, parent)

    async def deliver():
        for anchor in ("901", "902", "902"):  # the last one is a retry
            await adapter.send("555", "Done.", reply_to=anchor, metadata={"notify": True})

    asyncio.run(deliver())
    assert len(parent.sent) == 2


def test_the_receipt_does_not_end_the_parent_channels_history_scan():
    thread, parent = _Chat(555, refuses=ARCHIVED, parent_id=77), _Chat(77)
    adapter = _adapter(thread, parent)
    bot, ann = adapter._client.user, SimpleNamespace(id=42, name="ann", display_name="Ann", bot=False)

    def message(message_id, author, content):
        return SimpleNamespace(id=message_id, author=author, content=content, clean_content=content, attachments=[],
                               type=discord.MessageType.default, webhook_id=None)

    async def history(**_kwargs):  # newest first; the first receipt gets id 9001
        yield message(9001, bot, parent.sent[0])
        yield message(8000, ann, "said before the receipt")
        yield message(7000, bot, "the last real reply")

    parent.history = history

    async def turn():
        await adapter.send("555", "Done.", metadata={"notify": True})
        return await adapter._fetch_channel_context(parent, before=message(9500, ann, "now"))

    context = asyncio.run(turn())
    assert "said before the receipt" in context
    assert "the last real reply" not in context


def test_a_refused_status_line_leaves_no_receipt():
    thread, parent = _Chat(555, refuses=ARCHIVED, parent_id=77), _Chat(77)
    asyncio.run(_adapter(thread, parent).send("555", "working"))
    assert parent.sent == []


def test_the_progress_bubble_does_not_reopen_an_archived_thread(monkeypatch):
    class _Archived(ProgressCaptureAdapter):
        async def edit_message(self, chat_id, message_id, content):
            self.edits.append(content)
            return SendResult(success=False, error=ARCHIVED, raw_response={"thread_archived": True})

    adapter = _Archived(Platform.DISCORD)
    tr, st, _ = _turn(monkeypatch, _Registry(adapter), _long_call_agent(5))

    async def paint():
        for line in ("one", "two"):
            tr._progress_absorb(st, line)
            await tr._progress_send_or_edit(st, line)

    asyncio.run(paint())
    assert len(adapter.edits) == 1 and adapter.sent == []


@pytest.mark.parametrize("first", ["progress", "heartbeat"])
def test_the_two_status_workers_share_the_archived_thread(monkeypatch, first):
    """The first refused edit stops both: a line the other one posts would reopen the thread before the final reply."""
    from tests.gateway.test_wake_progress_header import _bare_runner

    class _Archived(ProgressCaptureAdapter):
        async def edit_message(self, chat_id, message_id, content):
            self.edits.append(content)
            return SendResult(success=False, error=ARCHIVED, raw_response={"thread_archived": True})

    adapter, agent = _Archived(Platform.DISCORD), _long_call_agent(5)
    tr, st, _ = _turn(monkeypatch, _Registry(adapter), agent)
    ctx = tr._ctx
    ctx.session_key = "sess"
    monkeypatch.setenv("HERMES_AGENT_NOTIFY_INTERVAL", "0.01")
    runner = _bare_runner()
    runner._delivery_adapter_for = lambda _source: adapter
    runner._agent_activity_summary = staticmethod(lambda _agent: {})
    runner._running_agents["sess"] = agent
    disp = MagicMock()
    disp._display_surface_mode.return_value = "on"
    disp._generic_status_phrase.return_value = "working"

    async def progress():
        tr._progress_absorb(st, "one")
        await tr._progress_send_or_edit(st, "one")

    async def heartbeat():
        await asyncio.wait_for(runner._run_agent_notify_long_running(disp, ctx, [None]), 5)

    async def turn():
        if first == "progress":
            await progress()
            await heartbeat()
            return
        await heartbeat()          # posts its line, then its first edit is refused
        st.progress_msg_id = None  # the next progress line would open a new bubble
        await progress()

    asyncio.run(turn())
    assert len(adapter.edits) == 1
    assert len(adapter.sent) == (0 if first == "progress" else 1)


@pytest.mark.parametrize("worker", ["progress", "heartbeat"])
def test_a_status_line_already_posted_is_not_edited_once_the_thread_is_known_archived(monkeypatch, worker):
    """The other worker's edit was refused: this one makes no request for its own line, which a reopened thread takes."""
    from tests.gateway.test_wake_progress_header import _bare_runner

    adapter, agent = ProgressCaptureAdapter(Platform.DISCORD), _long_call_agent(5)
    tr, st, _ = _turn(monkeypatch, _Registry(adapter), agent)
    ctx = tr._ctx
    ctx.session_key = "sess"
    monkeypatch.setenv("HERMES_AGENT_NOTIFY_INTERVAL", "0.01")
    runner = _bare_runner()
    runner._delivery_adapter_for = lambda _source: adapter
    runner._agent_activity_summary = staticmethod(lambda _agent: {})
    runner._running_agents["sess"] = agent
    disp = MagicMock()
    disp._display_surface_mode.return_value = "on"
    disp._generic_status_phrase.return_value = "working"
    refused = SendResult(success=False, error=ARCHIVED, raw_response={"thread_archived": True})

    async def turn():
        if worker == "progress":
            assert st.progress_msg_id
            ctx.status_thread_closed(refused)
            tr._progress_absorb(st, "one")
            await tr._progress_send_or_edit(st, "one")
            return
        send = adapter.send

        async def send_then_archive(*args, **kwargs):
            result = await send(*args, **kwargs)
            ctx.status_thread_closed(refused)
            return result

        adapter.send = send_then_archive
        await asyncio.wait_for(runner._run_agent_notify_long_running(disp, ctx, [None]), 2)

    asyncio.run(turn())
    assert adapter.edits == []
    assert len(adapter.sent) == (0 if worker == "progress" else 1)
