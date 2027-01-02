"""A chat the stuck-loop guard suspends mid-turn is told that its message was not answered.

Kill rig, seed 14: a message was stored, its turn began and the gateway was killed before the model call. That was the
third start in a row with a cut turn in the chat, so the guard suspended it and the turn did not resume, while the
Discord sweep counted the message as finished because the transcript had its row. Nobody answered and nobody was told.
These tests drive the real start-up recovery, session store, delivery ledger and sweep over three starts.
"""
import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.discord.test_restart_backfill_last_seen import PERSON, _Chat, _client, _id, home  # noqa: F401
from tests.discord.test_restart_backfill import _build_adapter_with_store
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.session import SessionStore
from persistence.conversation.messages import NewMessage
from plugins.platforms.discord.adapter import _DiscordRestartRecoveryState


class _Gateway:
    """One chat of a gateway that is killed in the middle of a turn, again and again."""

    def __init__(self, home, monkeypatch):
        monkeypatch.setattr("gateway.run._hermes_home", home)
        self.home, self.chat = home, _Chat(987900)
        self.adapter, *_ = _build_adapter_with_store(home)
        self.source = self.adapter.build_source(
            chat_id=str(self.chat.id), chat_name="general", chat_type="group", user_id=str(PERSON.id),
            user_name="alice", guild_id=str(self.chat.guild.id))
        self._new_process()

    def _new_process(self):
        self.store = SessionStore(sessions_dir=self.home / "sessions", config=GatewayConfig())
        self.adapter._session_store = self.store
        self.runner = runner = object.__new__(GatewayRunner)
        runner.config, runner.session_store, runner.hooks = GatewayConfig(), self.store, MagicMock()
        runner.adapters = {Platform.DISCORD: self.adapter}
        for name in ("_start_register_plugins_relay_hooks", "_start_relay_provision_retry", "_subscribe_plugin_rewire"):
            setattr(runner, name, lambda *_: None)
        runner._recover_process_checkpoints = lambda _registry: 0
        runner._sweep_restart_initiated_breadcrumbs = lambda: 0
        self.adapter._restart_recovery.flush()
        self.adapter._restart_recovery = _DiscordRestartRecoveryState(persist_interval_s=0.0)
        _client(self.adapter, [self.chat])

    def heard(self, seconds_ago, text):
        """A message whose turn is cut before the model call: its row is stored, the recovery file says unfinished."""
        message = self.chat.say(_id(seconds_ago), text)
        self.adapter._restart_recovery.note_message(message)
        entry = self.store.get_or_create_session(self.source)
        self.store.mark_turn_active(entry.session_key)
        self.store.append_to_transcript(
            entry.session_id, {"role": "user", "content": text, "platform_message_id": str(message.id)})
        return message

    def answered(self, text):
        entry = self.store.get_or_create_session(self.source)
        self.store.append_to_transcript(entry.session_id, {"role": "assistant", "content": text, "finish_reason": "stop"})

    def agent_stored(self, content, finish_reason):
        """A reply row as the agent writes it: unlike ``append_to_transcript`` it keeps the finish reason."""
        self.store.persistence.messages.append(self.entry().session_id, NewMessage(
            role="assistant", content=content, finish_reason=finish_reason, timestamp=time.time()))

    async def start(self):
        """Killed, then started up to the sweep. Returns the texts this start owes the chat."""
        self.store.close_all_db_handles()
        self._new_process()
        await self.runner._start_recover_previous_run()
        await self.adapter._backfill_missed_messages()
        return [(row["chat_id"], row["content"], row["needs_marker"])
                for row in await self.runner._claim_pending_obligations()]

    def entry(self):
        return self.store.lookup_by_session_key(self.store._generate_session_key(self.source))

    def unfinished(self, message):
        return self.adapter._restart_recovery.unfinished_of([message.id]) == [message.id]


async def _cut_twice(gateway):
    gateway.heard(60, "first question")
    assert await gateway.start() == []
    gateway.store.mark_turn_active(gateway.entry().session_key)  # the resumed turn is cut too
    assert await gateway.start() == []
    assert gateway.entry().resume_pending and not gateway.entry().suspended


@pytest.mark.asyncio
async def test_third_cut_turn_in_a_row_tells_the_chat_its_messages_were_not_answered(home, monkeypatch):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    await _cut_twice(gateway)
    message = gateway.heard(5, "second question")

    owed = await gateway.start()

    assert gateway.entry().suspended, "the guard still ends the loop"
    assert gateway.adapter._dispatched == [], "and the message that may cause it is not run again"
    assert [(chat, marker) for chat, _text, marker in owed] == [(str(gateway.chat.id), False)], \
        f"nobody is told; recovery state finished={not gateway.unfinished(message)}"
    assert "alice, your last 2 messages here were not answered" in owed[0][1]
    assert not gateway.unfinished(message)
    assert await gateway.start() == [], "told once"


@pytest.mark.asyncio
async def test_the_message_stays_unfinished_while_the_notice_cannot_be_stored(home, monkeypatch):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    await _cut_twice(gateway)
    message = gateway.heard(5, "second question")

    with monkeypatch.context() as broken:
        _store_refuses(broken)
        assert await gateway.start() == []
    assert gateway.entry().suspended and gateway.unfinished(message), "neither answered nor told: not finished"

    assert len(await gateway.start()) == 1, "the next start tells the chat"
    assert not gateway.unfinished(message)


def _store_refuses(monkeypatch):
    monkeypatch.setattr("persistence.sqlite.gateway._delivery_ledger._prune_unlocked",
                        MagicMock(side_effect=OSError("disk full")))


@pytest.mark.asyncio
async def test_a_notice_that_could_not_be_stored_is_told_without_another_start(home, monkeypatch):  # noqa: F811
    """Nothing tried again while the process ran, so the chat heard nothing until the next restart."""
    gateway = _Gateway(home, monkeypatch)
    await _cut_twice(gateway)
    gateway.heard(5, "second question")
    monkeypatch.setattr("gateway.stuck_loop_counts.UNANSWERED_RETRY_S", 0.01, raising=False)
    with monkeypatch.context() as broken:
        _store_refuses(broken)
        assert await gateway.start() == []
        retries = list(gateway.runner.__dict__.get("_background_tasks", ()))
    sent = gateway.runner._redeliver_claimed_obligations = AsyncMock(return_value=1)

    assert retries, "nothing tries again"
    await asyncio.wait_for(asyncio.gather(*retries), 20)

    assert ["not answered" in row["content"] for row in sent.await_args.args[0]] == [True]


@pytest.mark.asyncio
async def test_a_new_message_does_not_erase_a_notice_that_was_not_stored(home, monkeypatch):  # noqa: F811
    """The only record was the suspended conversation's resume mark, and the next message replaces that conversation."""
    gateway = _Gateway(home, monkeypatch)
    await _cut_twice(gateway)
    message = gateway.heard(5, "second question")
    with monkeypatch.context() as broken:
        _store_refuses(broken)
        assert await gateway.start() == []
    old = gateway.entry().session_id
    assert gateway.store.get_or_create_session(gateway.source).session_id != old

    owed = await gateway.start()

    assert [text.startswith("⚠️ alice, your earlier 2 messages here were not answered") for _c, text, _m in owed] == [True], \
        f"nobody is told; recovery state finished={not gateway.unfinished(message)}"
    assert await gateway.start() == [], "told once"


def _cut_and_suspended(gateway, text):
    """A turn of the chat's newest conversation was cut, and a breaker suspended the conversation."""
    gateway.heard(5, text)
    key = gateway.entry().session_key
    gateway.store.mark_resume_pending(key, "shutdown_timeout")
    gateway.store.suspend_session(key)
    gateway.store._update_entry(key, lambda e: (setattr(e, "active_turn_token", None), setattr(e, "active_turn_started_at", None)))


@pytest.mark.asyncio
async def test_two_replaced_conversations_are_both_told(home, monkeypatch):  # noqa: F811
    """Only the newest was kept when a third conversation began."""
    gateway = _Gateway(home, monkeypatch)
    for text in ("first question", "second question"):
        _cut_and_suspended(gateway, text)
    gateway.store.get_or_create_session(gateway.source)

    owed = await gateway.start()

    assert ["your earlier message here was not answered" in text for _chat, text, _marker in owed] == [True, True]
    assert await gateway.start() == [], "told once"


@pytest.mark.asyncio
async def test_a_bot_that_writes_next_does_not_cancel_the_persons_notice(home, monkeypatch):  # noqa: F811
    """A shared thread: the notice asked whether the newest sender is a bot, and bots get none."""
    import dataclasses
    gateway = _Gateway(home, monkeypatch)
    _cut_and_suspended(gateway, "first question")
    gateway.store.get_or_create_session(dataclasses.replace(gateway.source, is_bot=True))

    owed = await gateway.start()

    assert ["your earlier message here was not answered" in text for _chat, text, _marker in owed] == [True]


@pytest.mark.asyncio
async def test_an_old_notice_leaves_the_newer_cut_turn_to_resume(home, monkeypatch):  # noqa: F811
    """Its ledger row has the chat's key and is newer than the cut turn: it counted as that turn's answer."""
    gateway = _Gateway(home, monkeypatch)
    _cut_and_suspended(gateway, "first question")
    gateway.heard(5, "second question")  # in a new conversation, and cut too

    owed = await gateway.start()

    assert ["your earlier message here was not answered" in text for _chat, text, _marker in owed] == [True]
    assert gateway.entry().resume_pending, "the second question is neither answered nor told about"


@pytest.mark.asyncio
async def test_a_notice_stored_while_the_conversation_is_replaced_erases_no_other(home, monkeypatch):  # noqa: F811
    from gateway.session import AsyncSessionStore
    from gateway.session_lifecycle import untold_cut_turns
    from gateway.stuck_loop_counts import _tell_cut_turn

    gateway = _Gateway(home, monkeypatch)
    for text in ("first question", "second question"):
        _cut_and_suspended(gateway, text)
    store, entry = gateway.store, gateway.entry()
    second = entry.session_id
    older, _newer = untold_cut_turns(entry)
    from gateway import delivery_ledger
    stored = delivery_ledger.record_boot_notice

    def replaced_meanwhile(**row):
        store.get_or_create_session(gateway.source)
        return stored(**row)
    monkeypatch.setattr(delivery_ledger, "record_boot_notice", replaced_meanwhile)

    await _tell_cut_turn(AsyncSessionStore(store), entry, older)

    assert [cut.session_id for cut in untold_cut_turns(gateway.entry())] == [second]


@pytest.mark.asyncio
async def test_the_notice_of_a_replaced_conversation_reads_its_own_profiles_store(tmp_path, monkeypatch):
    from persistence_assembly import open_persistence, profile_scope
    from gateway.session import AsyncSessionStore
    from gateway.session_lifecycle import CutTurn
    from gateway.stuck_loop_counts import _tell_cut_turn
    from tests.fixtures.storage_seed import seed_messages, seed_session

    launch, work = tmp_path / "launch", tmp_path / "profiles" / "work"
    for folder in (launch, work):
        folder.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    store = SessionStore(sessions_dir=launch / "sessions", config=GatewayConfig(multiplex_profiles=True))
    store._profile_home_cache["work"] = work
    with open_persistence(profile_scope(home=work)) as other:
        seed_session(other, "old", "discord")
        seed_messages(other, "old", {"role": "user", "content": "question", "platform_message_id": "42"})
    told = MagicMock()
    monkeypatch.setattr("gateway.delivery_ledger.record_boot_notice", told)
    source = SimpleNamespace(platform=Platform.DISCORD, chat_id="1", thread_id=None, chat_type="dm", user_id="7",
                             user_name="alice", scope_id=None, profile="work")
    entry = SimpleNamespace(session_key="agent:work:discord:dm:1", origin=source, transport_profile="work")

    await _tell_cut_turn(AsyncSessionStore(store), entry, CutTurn("old", time.time(), True, source, "work"))

    assert told.call_count == 1, "no message was found in the launch profile's store"
    store.close_all_db_handles()


@pytest.mark.parametrize("hours, told", [(3, True), (25, False)])
@pytest.mark.asyncio
async def test_a_gateway_that_was_down_for_hours_still_tells_the_chat(home, monkeypatch, caplog, hours, told):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    entry = gateway.store.get_or_create_session(gateway.source)
    gateway.heard(5, "question")
    gateway.store.mark_resume_pending(entry.session_key, "shutdown_timeout")
    gateway.store.suspend_session(entry.session_key)
    gateway.store._update_entry(entry.session_key, lambda e: setattr(
        e, "last_resume_marked_at", e.last_resume_marked_at - timedelta(hours=hours)))

    assert len(await gateway.start()) == told
    assert not gateway.entry().resume_pending, "and the state ends"
    assert ("PHASE=unanswered_notice_expired" in caplog.text) is not told


@pytest.mark.asyncio
async def test_a_transcript_that_cannot_be_read_is_given_up_after_a_day(home, monkeypatch, caplog):  # health: allow F811 -- pytest fixture
    """It was tried every hour until the process ended: whether the cut is a day old was asked after the read."""
    gateway = _Gateway(home, monkeypatch)
    await _cut_twice(gateway)
    gateway.heard(5, "second question")
    monkeypatch.setattr("gateway.stuck_loop_counts.UNANSWERED_RETRY_S", 0.01)
    monkeypatch.setattr("gateway.session.SessionStore.load_transcript_rows", MagicMock(side_effect=OSError("unreadable")))
    assert await gateway.start() == []
    retries = list(gateway.runner.__dict__.get("_background_tasks", ()))
    gateway.runner._redeliver_pending_obligations = AsyncMock()
    assert retries, "within the day it is tried again"

    monkeypatch.setattr("gateway.session_lifecycle.UNANSWERED_NOTICE_WITHIN_S", -1)
    await asyncio.wait_for(asyncio.gather(*retries), 20)

    assert "PHASE=unanswered_notice_expired" in caplog.text
    assert not gateway.entry().resume_pending, "and the state ends"


@pytest.mark.asyncio
async def test_a_notice_goes_out_when_its_adapter_connects_after_the_boot_claim(home, monkeypatch):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    await _cut_twice(gateway)
    gateway.heard(5, "second question")
    gateway.adapter._backfill_missed_messages = AsyncMock()
    connect = gateway._new_process

    def without_discord():
        connect()
        gateway.runner.adapters = {}
    gateway._new_process = without_discord
    assert await gateway.start() == [], "Discord is not connected yet"

    runner, queued = gateway.runner, []
    runner._failed_platforms, runner.delivery_router = {Platform.DISCORD: {}}, SimpleNamespace()
    runner._publish_primary_adapter = lambda platform, adapter: runner.adapters.update({platform: adapter})
    runner._update_platform_runtime_status = runner._schedule_restart_notice_replay = lambda *_a, **_k: None
    runner._schedule_resume_pending_sessions = lambda **_k: 0
    runner._queue_claimed_obligations = lambda rows: queued.extend(rows) or []
    runner._redeliver_failed_obligations_for_platform = AsyncMock()
    runner._arm_flood_timers_for_waiting_rows = AsyncMock()
    monkeypatch.setattr("gateway.channel_directory.build_channel_directory", AsyncMock())
    await runner._install_reconnected_adapter(Platform.DISCORD, gateway.adapter)

    assert ["not answered" in row["content"] for row in queued] == [True], "it waits for the next restart"
    assert runner._arm_flood_timers_for_waiting_rows.await_count, "a row taken over inside its wait has no timer"


@pytest.mark.parametrize("reason", ["verification_required", "background_completion_pending"])
@pytest.mark.asyncio
async def test_a_draft_the_turn_went_on_from_is_not_an_answer(home, monkeypatch, reason):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    await _cut_twice(gateway)
    gateway.heard(5, "second question")
    for content, finish in (("a draft", reason), ("Operation interrupted.", "interrupt_close")):
        gateway.agent_stored(content, finish)

    owed = await gateway.start()

    assert ["2 messages here were not answered" in text for _chat, text, _marker in owed] == [True]


@pytest.mark.asyncio
async def test_a_draft_a_kill_left_last_is_not_sent_as_the_reply(home, monkeypatch):  # noqa: F811
    gateway = _Gateway(home, monkeypatch)
    gateway.heard(5, "question")
    gateway.agent_stored("a draft", "verification_required")

    assert await gateway.start() == []
    assert gateway.entry().resume_pending, "the turn goes on instead"


@pytest.mark.asyncio
async def test_a_stored_reply_of_a_suspended_chat_is_sent(home, monkeypatch):  # noqa: F811
    """A breaker can suspend a chat during a stop while its turn still answers. Killed before the send, the reply
    counted as the answer and stayed unsent."""
    gateway = _Gateway(home, monkeypatch)
    gateway.heard(5, "question")
    gateway.agent_stored("the answer", "stop")
    gateway.store.mark_resume_pending(gateway.entry().session_key, "restart_interrupted")
    gateway.store.suspend_session(gateway.entry().session_key)

    assert [text for _chat, text, _marker in await gateway.start()] == ["the answer"]


@pytest.mark.asyncio
async def test_a_suspended_chat_whose_last_message_was_answered_is_told_nothing(home, monkeypatch):  # noqa: F811
    """A cut background wake leaves nobody waiting: the person's own message has its answer."""
    gateway = _Gateway(home, monkeypatch)
    gateway.heard(60, "question")
    gateway.answered("answer")
    entry = gateway.entry()
    gateway.store.append_to_transcript(entry.session_id, {
        "role": "user", "content": "[process finished]", "display_kind": "internal_notification"})
    gateway.store.mark_resume_pending(entry.session_key, "shutdown_timeout")
    gateway.store.suspend_session(entry.session_key)

    assert await gateway.start() == []
    assert not gateway.entry().resume_pending


@pytest.mark.asyncio
async def test_a_command_that_begins_leaves_a_log_line(caplog):
    from gateway.platforms.helpers import note_command_starts
    event = SimpleNamespace(message_id="42", get_command=lambda: "status")
    with caplog.at_level("INFO"):
        assert await note_command_starts(SimpleNamespace(note_command_starts=AsyncMock(return_value=False)), event) is False
        assert "PHASE=command_start" not in caplog.text, "one that may not run did not begin"
        assert await note_command_starts(SimpleNamespace(note_command_starts=AsyncMock()), event) is True
    assert "PHASE=command_start msg_id=42" in caplog.text
