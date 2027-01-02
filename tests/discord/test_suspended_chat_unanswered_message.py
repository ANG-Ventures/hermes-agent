"""A chat the stuck-loop guard suspends mid-turn is told that its message was not answered.

Kill rig, seed 14: a message was stored, its turn began and the gateway was killed before the model call. That was the
third start in a row with a cut turn in the chat, so the guard suspended it and the turn did not resume, while the
Discord sweep counted the message as finished because the transcript had its row. Nobody answered and nobody was told.
These tests drive the real start-up recovery, session store, delivery ledger and sweep over three starts.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.discord.test_restart_backfill_last_seen import PERSON, _Chat, _client, _id, home  # noqa: F401
from tests.discord.test_restart_backfill import _build_adapter_with_store
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.session import SessionStore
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
        broken.setattr("persistence.sqlite.gateway._delivery_ledger._prune_unlocked",
                       MagicMock(side_effect=OSError("disk full")))
        assert await gateway.start() == []
    assert gateway.entry().suspended and gateway.unfinished(message), "neither answered nor told: not finished"

    assert len(await gateway.start()) == 1, "the next start tells the chat"
    assert not gateway.unfinished(message)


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
