"""A voice note whose turn a restart drain cancels mid-STT must reach the model once, as its transcript.

The cancel path (``_stt_surviving_stop``) persists the note row under the platform message id
before the handler re-raises. For a person's /stop that row is the final record: the note is
heard with the next turn and never replayed. A shutdown/restart drain cancels the handler with no
run-generation invalidation; then the row was never carried to the model. Restart redelivery
(``has_platform_message_id_answerable``) treats it as absent so the message replays once, and no
turn's model history carries that row: only the replay's own row (written by the production
persist path, ``_hmwa_persist_turn_transcript``) does.

Each boot is a fresh GatewayRunner + SessionStore over the same sessions dir and state.db; only the
speech service and the model call are stubbed.
"""

import asyncio
import time
from unittest.mock import patch

import pytest

from gateway.auto_resume import POST_STOP_VOICE_NOTE_KEY, UNANSWERED_VOICE_NOTE_KEY, has_resumable_work
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner, _build_gateway_agent_history
from gateway.session import SessionSource, SessionStore
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle  # noqa: F401

_STT = "speech.transcription.transcriber.transcribe_audio"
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
    store._db = storage_handle(tmp_path)
    runner.session_store = store
    runner._session_db = store._db
    runner._has_setup_skill = lambda: False
    runner._should_echo_stt_transcripts = lambda: False
    entry = store.get_or_create_session(_source())
    runner.key, runner.sid = entry.session_key, entry.session_id
    return runner


def _voice(message_id=_MID):
    return MessageEvent(
        text="(The user sent a message with no text content)", message_type=MessageType.VOICE,
        source=_source(), media_urls=["/cache/audio/note.ogg"], media_types=["audio/ogg"], message_id=message_id,
    )


def _slow_stt(started):
    loop = asyncio.get_running_loop()

    def stt(path, *a, **k):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.3)
        return {"success": True, "transcript": "the words"}
    return stt


async def _turn_cancelled_mid_stt(runner, *, invalidation_reason=None, event=None):
    """Start a turn (as run_turn does: claim its generation), cancel it once STT is in flight."""
    runner._begin_turn_run_generation(runner.key)
    event = event or _voice()
    started = asyncio.Event()
    with patch(_STT, side_effect=_slow_stt(started)):
        task = asyncio.ensure_future(runner._prepare_inbound_message_text(
            event=event, source=event.source, history=[], session_key=runner.key, session_id=runner.sid,
        ))
        await asyncio.wait_for(started.wait(), 5)
        if invalidation_reason:  # /stop and /new (/reset) invalidate before cancelling
            runner._invalidate_session_run_generation(runner.key, reason=invalidation_reason)
        task.cancel()   # a restart drain (cancel_background_tasks) cancels with no invalidation
        with pytest.raises(asyncio.CancelledError):
            await task
        await runner._await_voice_persist_barrier(runner.sid)


def _redelivery_sees(runner):
    answered, present = runner.session_store.has_platform_message_id_answerable(runner.sid, _MID)
    assert answered
    return present


def _fast_stt(path, *a, **k):
    return {"success": True, "transcript": "the words"}


async def _replay_turn(runner, *, outcome="ok"):
    """One boot's restart redelivery of the note: the backfill's authority check, then the turn as
    run_turn runs it (barrier, history load, STT, model, production transcript persist).

    Returns ``None`` when redelivery skips the message, else the history the model was given."""
    if _redelivery_sees(runner):
        return None
    event = _voice()
    runner._begin_turn_run_generation(runner.key)
    await runner._await_voice_persist_barrier_for_turn(event, runner.sid, runner.key)
    history = await runner.async_session_store.load_transcript(runner.sid)
    model_history, _ = _build_gateway_agent_history(history)
    with patch(_STT, side_effect=_fast_stt):
        text = await runner._prepare_inbound_message_text(
            event=event, source=_source(), history=history, session_key=runner.key, session_id=runner.sid,
        )
    if outcome == "failed":  # transient provider failure before the agent's turn-start flush
        result = {"failed": True, "final_response": "provider down", "messages": [], "agent_persisted": False}
    else:
        result = {"final_response": "ack", "agent_persisted": False, "history_offset": len(model_history),
                  "messages": [*model_history, {"role": "user", "content": text},
                               {"role": "assistant", "content": "ack"}]}
    entry = runner.session_store.get_or_create_session(_source())
    prepared = GatewayRunner._PreparedTurn(history, "", text, None, None, None, runner.sid, "owner")
    await runner._hmwa_persist_turn_transcript(
        event=event, source=_source(), session_entry=entry, session_key=runner.key, agent_result=result,
        agent_messages=result["messages"], prepared=prepared, response=result["final_response"],
        agent_failed_early=outcome == "failed", hidden_reasoning_incomplete=False,
        is_context_overflow_failure=False,
    )
    return model_history


def _model_view(runner):
    """What the next turn's model would be given as history."""
    rows = runner.session_store.load_transcript(runner.sid)
    return [m.get("content") for m in _build_gateway_agent_history(rows)[0]]


def _notes_in(contents):
    return sum('"the words"' in (c or "") for c in contents)


def _flags(runner):
    return [r.get("display_metadata") or {} for r in runner.session_store.load_transcript_rows(runner.sid)]


@pytest.mark.asyncio
async def test_restart_cancel_mid_stt_leaves_note_recoverable(tmp_path):
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner)

    rows = runner.session_store.load_transcript_rows(runner.sid)
    assert len(rows) == 1 and '"the words"' in rows[0]["content"]          # still upgraded in place
    assert rows[0]["display_metadata"] == {POST_STOP_VOICE_NOTE_KEY: True, UNANSWERED_VOICE_NOTE_KEY: True}
    assert _redelivery_sees(_runner(tmp_path)) is False                     # a fresh boot replays it


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stop_command", "new_command"])
async def test_person_invalidation_mid_stt_is_final_and_never_replayed(tmp_path, reason):
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner, invalidation_reason=reason)

    assert _flags(runner) == [{POST_STOP_VOICE_NOTE_KEY: True}]
    boot = _runner(tmp_path)
    assert await _replay_turn(boot) is None
    assert _notes_in(_model_view(boot)) == 1                                # heard as history, once


@pytest.mark.asyncio
async def test_replay_persists_one_answerable_row_and_the_next_boot_skips(tmp_path):
    await _turn_cancelled_mid_stt(_runner(tmp_path))    # boot 1: drain mid-STT

    boot2 = _runner(tmp_path)
    model_history = await _replay_turn(boot2)
    assert model_history == [], "the replay must not also read the unanswered row"
    rows = boot2.session_store.load_transcript_rows(boot2.sid)
    answerable = [r for r in rows if (r.get("platform_message_id") or r.get("message_id")) == _MID
                  and not (r.get("display_metadata") or {}).get(UNANSWERED_VOICE_NOTE_KEY)]
    assert [r["content"] for r in answerable] == [
        '"the words"\n[User sent audio: /cache/audio/note.ogg]']  # one answerable row

    boot3 = _runner(tmp_path)
    assert boot3.sid == boot2.sid
    assert await _replay_turn(boot3) is None                                # second boot skips it
    assert _notes_in(_model_view(boot3)) == 1


@pytest.mark.asyncio
async def test_replay_failing_before_persistence_stays_recoverable(tmp_path):
    await _turn_cancelled_mid_stt(_runner(tmp_path))

    boot2 = _runner(tmp_path)
    append = boot2.session_store.append_to_transcript

    def fail_user_append(sid, row, **kwargs):
        if row["role"] == "user":
            raise OSError("synthetic transcript write failure")
        return append(sid, row, **kwargs)

    with patch.object(boot2.session_store, "append_to_transcript", side_effect=fail_user_append):
        with pytest.raises(OSError, match="synthetic transcript write failure"):
            await _replay_turn(boot2)
    boot3 = _runner(tmp_path)
    assert _flags(boot3).count({POST_STOP_VOICE_NOTE_KEY: True, UNANSWERED_VOICE_NOTE_KEY: True}) == 1
    assert _redelivery_sees(boot3) is False
    assert await _replay_turn(boot3) == []                                  # boot 3 replays it again
    assert await _replay_turn(_runner(tmp_path)) is None                    # boot 4 skips it
    assert _notes_in(_model_view(boot3)) == 1


@pytest.mark.asyncio
async def test_replay_failed_early_writes_its_own_row_once(tmp_path):
    """The #47237 dedupe guard must not take the unanswered row for this turn's own row."""
    await _turn_cancelled_mid_stt(_runner(tmp_path))

    boot2 = _runner(tmp_path)
    assert await _replay_turn(boot2, outcome="failed") == []
    assert _notes_in(_model_view(boot2)) == 1                               # note kept in live context
    assert await _replay_turn(_runner(tmp_path)) is None                    # not replayed again


@pytest.mark.asyncio
async def test_two_successive_restarts_then_one_delivery(tmp_path):
    await _turn_cancelled_mid_stt(_runner(tmp_path))    # restart 1 mid-STT
    boot2 = _runner(tmp_path)
    assert _redelivery_sees(boot2) is False
    await _turn_cancelled_mid_stt(boot2)                 # restart 2 cuts the replay too

    boot3 = _runner(tmp_path)
    assert await _replay_turn(boot3) == []                                  # boot 3 delivers it
    assert await _replay_turn(_runner(tmp_path)) is None                    # boot 4 skips it
    assert _notes_in(_model_view(boot3)) == 1


@pytest.mark.asyncio
async def test_intervening_turn_and_boot_resume_do_not_consume_the_note(tmp_path):
    """Before the replay runs, another turn's history and the boot-resume tail leave the row out:
    only the replay's own row carries it, so it is answered once."""
    runner = _runner(tmp_path)
    await _turn_cancelled_mid_stt(runner)
    assert _notes_in(_model_view(runner)) == 0
    rows = runner.session_store.load_transcript_rows(runner.sid)
    done = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello", "finish_reason": "stop"}]
    assert has_resumable_work(done + rows) is False

    await _replay_turn(_runner(tmp_path))
    assert _notes_in(_model_view(runner)) == 1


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


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,message_id", [(Platform.DISCORD, None), (Platform.SLACK, _MID)])
async def test_note_without_backfill_stays_visible_history(tmp_path, platform, message_id):
    runner = _runner(tmp_path)
    event = _voice(message_id)
    event.source.platform = platform
    await _turn_cancelled_mid_stt(runner, event=event)
    assert _flags(runner) == [{POST_STOP_VOICE_NOTE_KEY: True}]
    assert _notes_in(_model_view(runner)) == 1
