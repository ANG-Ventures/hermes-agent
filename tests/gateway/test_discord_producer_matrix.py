"""Real producer paths converge before a session is opened (SDK/network faked)."""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_key
from plugins.platforms.discord.adapter import DiscordAdapter


@pytest.fixture(params=[("TextChannel", "group"), ("DMChannel", "dm"), ("Thread", "thread")])
def lane(request, tmp_path, monkeypatch):
    for name in ("TextChannel", "DMChannel", "Thread"):
        monkeypatch.setattr(discord, name, type(name, (), {}))
    cls, kind = request.param
    channel = getattr(discord, cls)()
    channel.id, channel.name = 123, "test"
    channel.guild = channel.recipient = channel.parent = channel.parent_id = channel.topic = None
    adapter = DiscordAdapter(PlatformConfig(enabled=True, extra={"require_mention": False, "auto_thread": False}))
    adapter._client = MagicMock()
    adapter._client.get_channel.return_value = channel
    adapter._client.fetch_channel = AsyncMock(return_value=channel)
    adapter._text_batch_delay_seconds = 0
    adapter.send = AsyncMock(return_value=SendResult(success=True))
    adapter._fetch_channel_context = AsyncMock(return_value="")
    adapter._discord_require_mention = lambda: False
    monkeypatch.setenv("DISCORD_AUTO_THREAD", "false")
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    runner.adapters = {Platform.DISCORD: adapter}
    runner.session_store._db = None
    adapter._session_store = runner.session_store
    source = SessionSource(platform=Platform.DISCORD, chat_id="123", chat_type=kind,
                           user_id="456", thread_id="123" if kind == "thread" else None)
    human = runner.session_store.get_or_create_session(source)
    received = []

    async def capture(self, event):
        # Inspect the producer's envelope before the store can repair it, AND
        # prove the durable destination is the same session, not just same type.
        assert event.source.chat_type == kind
        assert build_session_key(event.source) == human.session_key
        entry = runner.session_store.get_or_create_session(event.source)
        assert entry.session_id == human.session_id
        received.append(event)
        # The production receipt (gateway.wake.admit_internal_event): an internal
        # wake the transport accepted stamps the event, else it is WakeNotAccepted.
        event._gateway_accepted = True

    monkeypatch.setattr(BasePlatformAdapter, "handle_message", capture)
    return runner, adapter, channel, source, human, received


@pytest.mark.asyncio
async def test_inbound_and_native_model_slash(lane):
    runner, adapter, channel, source, human, received = lane
    author = SimpleNamespace(id=456, name="user", display_name="user", bot=False)
    message = SimpleNamespace(channel=channel, content="hello", author=author, guild=None,
                              id=789, attachments=[], message_snapshots=[], mentions=[],
                              reference=None, created_at=datetime.now(), type=None)
    assert await adapter._handle_message(message)
    interaction = SimpleNamespace(channel=channel, channel_id=123, user=author)
    await adapter.handle_message(adapter._build_slash_event(interaction, "/model pinned"))
    assert len(received) == 2


@pytest.mark.asyncio
async def test_notify_wake_and_restart_resume(lane):
    from gateway.wake import deliver_wake
    runner, adapter, channel, source, human, received = lane
    wrong = replace(source, chat_type="channel", thread_id=None)
    await deliver_wake(adapter, text="wake", source=wrong)
    await runner._run_startup_resume_event(
        adapter, MessageEvent(text="", source=replace(source, chat_type="channel"), internal=True),
        human.session_key,
    )
    assert len(received) == 2


@pytest.mark.asyncio
async def test_delegate_completion(lane):
    runner, adapter, channel, source, human, received = lane
    result = await runner._inject_watch_notification("delegate finished", {
        "type": "async_delegation", "platform": "discord", "chat_id": "123",
        "chat_type": "channel", "user_id": "456",
    })
    # F02c ledger: the injection seam speaks upstream's True (accepted) vocabulary.
    assert result is True
    assert len(received) == 1


def test_store_and_runner_keys_ignore_wrong_type(lane):
    runner, adapter, channel, source, human, received = lane
    for wrong in ("channel", "dm", "group", "thread"):
        candidate = replace(source, chat_type=wrong, thread_id=None)
        assert runner._session_key_for_source(candidate) == human.session_key
        assert runner.session_store.get_or_create_session(candidate).session_id == human.session_id


@pytest.mark.asyncio
async def test_kanban_notify_wake_tick(lane, tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_notify as kbn
    from tests.gateway.test_kanban_wake_key_identity import _run_one_notifier_tick
    runner, adapter, channel, source, human, received = lane
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    kb.init_db()
    conn = kb.connect()
    try:
        task = kb.create_task(conn, boomerang_wake=False, title="test", assignee="worker", session_id=human.session_key)
        kbn.add_notify_sub(conn, task_id=task, platform="discord", chat_id="123",
                          chat_type="channel", user_id="456", delivery_mode="notify+wake")
        kb.complete_task(conn, task, summary="finished")
    finally:
        conn.close()
    runner._running = True
    runner._kanban_dispatcher_lock_handle = object()
    await _run_one_notifier_tick(monkeypatch, runner)
    assert len(received) == 1


def test_cron_seed_converges_to_inbound(lane, monkeypatch):
    # Parity 2026-10-01: upstream extracted the seeders into cron.scheduler_delivery.
    from cron.scheduler_delivery import _seed_cron_channel_session, _seed_cron_thread_session
    import gateway.mirror
    runner, adapter, channel, source, human, received = lane
    mirror = MagicMock(return_value=True)
    monkeypatch.setattr(gateway.mirror, "mirror_to_session", mirror)
    if source.chat_type == "thread":
        _seed_cron_thread_session({"id": "test"}, adapter, "discord", "999", "123", "brief", is_dm=True)
    else:
        _seed_cron_channel_session({"id": "test"}, adapter, "discord", "123", "brief",
                                   user_id="456", is_dm=source.chat_type != "dm")
    assert mirror.called, "Cron seed was refused before it reached the chat's session"
    assert mirror.call_args.kwargs["session_id"] == human.session_id
    assert {entry.session_key for entry in runner.session_store.snapshot_entries()} == {human.session_key}


@pytest.mark.asyncio
@pytest.mark.parametrize("own,quoted,forwarded,count,clips", [
    (["own"], [], [], 1, ["own"]),
    (["own"], ["bot"], [], 1, ["own"]),      # a voice reply to a message that has its own clip
    ([], ["bot"], [], 0, []),                # a typed reply to someone's clip
    ([], [], ["fwd"], 0, []),
])
async def test_event_says_which_clips_are_the_senders(lane, own, quoted, forwarded, count, clips):
    """t_73b5f25b: session_model consent counts the sender's own clip, never one he replied to or forwarded."""
    from gateway import inbound_record
    _runner, adapter, channel, _source, _human, received = lane

    def att(name):
        return SimpleNamespace(content_type="audio/ogg", filename=f"{name}.ogg", url=f"/tmp/{name}.ogg", size=1,
                               is_voice_message=lambda: True)

    async def cache(attachment, ext):
        return attachment.url
    adapter._cache_discord_audio = cache
    author = SimpleNamespace(id=456, name="user", display_name="user", bot=False)
    reference = None
    if quoted:
        replied = SimpleNamespace(id=5, content="hi", author=author, attachments=[att(n) for n in quoted])
        reference = SimpleNamespace(message_id=5, resolved=replied)
    message = SimpleNamespace(
        channel=channel, content="", author=author, guild=None, id=789, attachments=[att(n) for n in own],
        message_snapshots=[SimpleNamespace(content="", attachments=[att(n) for n in forwarded])] if forwarded else [],
        mentions=[], reference=reference, created_at=datetime.now(), type=None)
    assert await adapter._handle_message(message)
    event = received[0]
    assert event.media_urls == [f"/tmp/{n}.ogg" for n in own + forwarded + quoted]
    assert event._sender_media_count == count and event._forwarded is bool(forwarded)
    inbound_record.attach_own_transcripts(event, [{"path": u, "transcript": u[5:-4]} for u in event.media_urls])
    assert list(event._own_transcripts) == clips


@pytest.mark.asyncio
@pytest.mark.parametrize("whose", ["own", "quoted"])
async def test_a_skipped_files_notice_is_not_the_senders_caption(lane, whose):
    """t_73b5f25b: the notice for an over-cap file puts its NAME in the turn text; consent reads the caption."""
    from gateway import inbound_record
    _runner, adapter, channel, _source, _human, received = lane
    clip = SimpleNamespace(content_type="audio/ogg", filename="own.ogg", url="/tmp/own.ogg", size=1,
                           is_voice_message=lambda: True)
    big = SimpleNamespace(content_type="application/zip", filename="Switch to opus plan.zip", url="/tmp/z", size=10**10)

    async def cache(attachment, ext):
        return attachment.url
    adapter._cache_discord_audio = cache
    author = SimpleNamespace(id=456, name="user", display_name="user", bot=False)
    reference = SimpleNamespace(message_id=5, resolved=SimpleNamespace(
        id=5, content="hi", author=author, attachments=[big])) if whose == "quoted" else None
    message = SimpleNamespace(
        channel=channel, content="see this", author=author, guild=None, id=789,
        attachments=[clip, big] if whose == "own" else [clip], message_snapshots=[], mentions=[],
        reference=reference, created_at=datetime.now(), type=None)
    assert await adapter._handle_message(message)
    event = received[0]
    assert "Switch to opus plan.zip" in event.text
    inbound_record.attach_own_transcripts(event, [{"path": "/tmp/own.ogg", "transcript": "what do you think?"}])
    assert inbound_record.sender_words(event) == "what do you think?\nsee this"


@pytest.mark.asyncio
async def test_text_typed_beside_a_voice_clip_and_a_text_file_is_the_caption(lane):
    """t_73b5f25b: the file's text is inlined into the turn text; what he typed still counts, the file's text never."""
    from gateway import inbound_record
    _runner, adapter, channel, _source, _human, received = lane
    clip = SimpleNamespace(content_type="audio/ogg", filename="own.ogg", url="/tmp/own.ogg", size=1,
                           is_voice_message=lambda: True)
    note = SimpleNamespace(content_type="text/plain", filename="n.txt", url="/tmp/n.txt", size=5)

    async def cache(attachment, ext):
        return attachment.url

    async def read(attachment, ext):
        return b"use sonnet"
    adapter._cache_discord_audio, adapter._cache_discord_document = cache, read
    message = SimpleNamespace(
        channel=channel, content="Switch to opus", guild=None, id=789, attachments=[clip, note], message_snapshots=[],
        author=SimpleNamespace(id=456, name="user", display_name="user", bot=False), mentions=[], reference=None,
        created_at=datetime.now(), type=None)
    assert await adapter._handle_message(message)
    event = received[0]
    assert "use sonnet" in event.text and True in event.media_text_inlined
    inbound_record.attach_own_transcripts(event, [{"path": "/tmp/own.ogg", "transcript": "see attached"}])
    assert inbound_record.sender_words(event) == "see attached\nSwitch to opus"
