"""A voice note whose turn a restart drain cancels mid-STT must reach the model once, as its transcript.

The cancel path (``_stt_surviving_stop``) persists the note row under the platform message id
before the handler re-raises. For a person's /stop that row is the final record: the note is
heard with the next turn and never replayed. A shutdown/restart drain cancels the handler with no
run-generation invalidation; then the row was never carried to the model, and restart redelivery
(``has_platform_message_id_answerable``) must treat it as absent so the message replays once. The
replayed turn retires that row before it reads history, and its own row is the delivered record.

Real SessionStore + SessionDB; only the speech service is stubbed.
"""

import asyncio
import time
from unittest.mock import patch

import pytest

from gateway.auto_resume import POST_STOP_VOICE_NOTE_KEY, UNANSWERED_VOICE_NOTE_KEY
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from hermes_state import SessionDB

_STT = "tools.transcription_tools.transcribe_audio"
_MID = "m-voice"


def _source():
    return SessionSource(platform=Platform.DISCORD, chat_id="1", chat_type="thread", user_id="42", user_name="u")


def _runner(tmp_path):
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="fake")}, stt_enabled=True,
    )
    runner.adapters = {}
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    store._db = SessionDB(db_path=tmp_path / "state.db")
    runner.session_store = store
    runner._has_setup_skill = lambda: False
    runner._should_echo_stt_transcripts = lambda: False
    entry = store.get_or_create_session(_source())
    runner.key, runner.sid = entry.session_key, entry.session_id
    return runner


def _voice():
    return MessageEvent(
        text="(The user sent a message with no text content)", message_type=MessageType.VOICE,
        source=_source(), media_urls=["/cache/audio/note.ogg"], media_types=["audio/ogg"], message_id=_MID,
    )


def _slow_stt(started):
    def stt(path, *a, **k):
        started.set()
        time.sleep(0.3)
        return {"success": True, "transcript": "the words"}
    return stt


async def _turn_cancelled_mid_stt(runner, *, person_stop: bool):
    """Start a turn (as run_turn does: claim its generation), cancel it once STT is in flight."""
    runner._begin_turn_run_generation(runner.key)
    started = asyncio.Event()
    with patch(_STT, side_effect=_slow_stt(started)):
        task = asyncio.ensure_future(runner._prepare_inbound_message_text(
            event=_voice(), source=_source(), history=[], session_key=runner.key, session_id=runner.sid,
        ))
        await asyncio.wait_for(started.wait(), 5)
        if person_stop:  # /stop bumps the generation (_interrupt_running_turn) BEFORE it cancels the task
            runner._invalidate_session_run_generation(runner.key, reason="stop_command")
        task.cancel()   # a restart drain (cancel_background_tasks) cancels with no invalidation
        with pytest.raises(asyncio.CancelledError):
            await task
        await runner._await_voice_persist_barrier(runner.sid)


def _redelivery_sees(runner):
    answered, present = runner.session_store.has_platform_message_id_answerable(runner.sid, _MID)
    assert answered
    return present


async def _replayed_turn_reaches_model(runner):
    """The restart replay: run_turn's pre-history hook, then the agent persists the delivered row."""
    runner._begin_turn_run_generation(runner.key)
    await runner._await_voice_persist_barrier_for_turn(_voice(), runner.sid, runner.key)
    history = runner.session_store.load_transcript_rows(runner.sid)
    runner.session_store._db.append_message(
        session_id=runner.sid, role="user", content='"the words"', platform_message_id=_MID,
    )
    return history


def _flags(runner):
    return [r.get("display_metadata") or {} for r in runner.session_store.load_transcript_rows(runner.sid)]


@pytest.mark.asyncio
async def test_restart_cancel_mid_stt_leaves_note_recoverable(tmp_path):
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner, person_stop=False)

    rows = runner.session_store.load_transcript_rows(runner.sid)
    assert len(rows) == 1 and '"the words"' in rows[0]["content"]          # still upgraded in place
    assert rows[0]["display_metadata"] == {POST_STOP_VOICE_NOTE_KEY: True, UNANSWERED_VOICE_NOTE_KEY: True}
    assert _redelivery_sees(runner) is False                                 # replayed on the next boot


@pytest.mark.asyncio
async def test_person_stop_mid_stt_is_final_and_never_replayed(tmp_path):
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner, person_stop=True)

    assert _flags(runner) == [{POST_STOP_VOICE_NOTE_KEY: True}]
    assert _redelivery_sees(runner) is True


@pytest.mark.asyncio
async def test_replay_retires_the_unanswered_row_and_is_delivered_once(tmp_path):
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner, person_stop=False)

    history = await _replayed_turn_reaches_model(runner)
    assert history == [], "the replayed turn must not also read the unanswered row"
    rows = runner.session_store.load_transcript_rows(runner.sid)
    assert [r["content"] for r in rows] == ['"the words"']
    assert _redelivery_sees(runner) is True                                  # the next boot skips it


@pytest.mark.asyncio
async def test_two_successive_restarts_then_one_delivery(tmp_path):
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner, person_stop=False)                 # restart 1 mid-STT
    assert _redelivery_sees(runner) is False

    # Boot 2 replays it, and restart 2 cuts that replay mid-STT as well.
    runner._begin_turn_run_generation(runner.key)
    await runner._await_voice_persist_barrier_for_turn(_voice(), runner.sid, runner.key)
    await _turn_cancelled_mid_stt(runner, person_stop=False)
    assert _redelivery_sees(runner) is False
    assert len(runner.session_store.load_transcript_rows(runner.sid)) == 1  # one live row, not two

    await _replayed_turn_reaches_model(runner)                               # boot 3 delivers it
    assert _redelivery_sees(runner) is True
    assert [r["content"] for r in runner.session_store.load_transcript_rows(runner.sid)] == ['"the words"']


@pytest.mark.asyncio
async def test_normal_turn_for_another_message_leaves_the_row_alone(tmp_path):
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner, person_stop=False)
    other = MessageEvent(text="hi", message_type=MessageType.TEXT, source=_source(), message_id="m-other")
    await runner._await_voice_persist_barrier_for_turn(other, runner.sid, runner.key)
    assert len(runner.session_store.load_transcript_rows(runner.sid)) == 1
    assert _redelivery_sees(runner) is False


@pytest.mark.asyncio
async def test_unknown_session_state_keeps_the_row_final(tmp_path):
    """No run-generation record to judge the cancel by: fail toward no replay (the pre-fix record)."""
    runner = _runner(tmp_path)
    started = asyncio.Event()
    with patch(_STT, side_effect=_slow_stt(started)):
        task = asyncio.ensure_future(runner._prepare_inbound_message_text(
            event=_voice(), source=_source(), history=[], session_key=runner.key, session_id=runner.sid,
        ))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await runner._await_voice_persist_barrier(runner.sid)
    assert _flags(runner) == [{POST_STOP_VOICE_NOTE_KEY: True}]
    assert _redelivery_sees(runner) is True
