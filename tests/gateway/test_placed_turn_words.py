"""What a turn for a pool computer is told its sender wrote (card t_d570baa6, Prism c0f777c20c16).

``gateway.fabric_turn`` names a message for the pool computer by the platform's id of it and by its sender's
words, so that the same message delivered again has the same name and does not run twice. Those words must be
the platform's own: the event's text as the turn handler has it has a bound skill put before it on a new
session only, and the text the model is sent differs again. The real turn handler runs here up to the point
where it asks ``run_off_host``."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import fabric_turn, inbound_record
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionEntry, SessionSource

QUESTION = "Why does my connection pool exhaust after a deployment?"


class _TurnObserved(BaseException):
    """Stop where the turn is handed to ``run_off_host``."""


async def _handed_over(tmp_path, monkeypatch, *, new_session, said, heard=None):
    """``run_off_host``'s arguments for one delivery of the message ``m1``."""
    monkeypatch.setattr("agent.skill_commands._load_skill_payload", lambda name, **kw: (
        {"name": name, "content": "# alpha\nFollow alpha procedures.\n"}, tmp_path / name, name))
    monkeypatch.setattr("gateway.run._load_gateway_config", dict)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    source = SessionSource(platform=Platform.DISCORD, chat_id="channel", user_id="user", user_name="Example")
    event = MessageEvent(text=QUESTION, source=source, message_id="m1", auto_skill="alpha")
    if said:
        event.record_said(QUESTION)     # as an adapter that notes what the sender typed
    if heard:                           # a voice note with no caption, as the transcription step leaves it
        event.record_said("", ["voice.ogg"])
        inbound_record.heard(event, [{"path": "/cache/voice.ogg", "transcript": heard}])
    entry = SessionEntry(session_id="words-test", session_key="discord:words-test",
                         created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1))
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config, runner.adapters = GatewayConfig(), {}
    runner.hooks = SimpleNamespace(emit=AsyncMock())
    runner._hmwa_resolve_session = AsyncMock(return_value=(source, entry, entry.session_key))
    runner._hmwa_open_session = AsyncMock(return_value=(False, new_session))
    runner._set_session_env = lambda context: {}
    runner._clear_session_env = lambda tokens: None
    runner._pinned_session_context_prompt = lambda *args, **kwargs: ""
    runner._hmwa_acquire_turn_lease = AsyncMock()
    runner._mark_durable_active_turn = AsyncMock()
    runner.session_store = object()
    runner._async_session_store = SimpleNamespace(_store=runner.session_store, load_transcript=AsyncMock(return_value=[]))
    runner._hmwa_run_session_hygiene = AsyncMock(return_value=[])
    runner._hmwa_first_contact_notes = AsyncMock()
    runner._voice_channel_sidecar_note = lambda *args: None
    runner._consume_pending_native_image_paths = lambda key: []
    runner._adapter_for_source = lambda source: None
    runner._bind_adapter_run_generation = lambda *args: None
    runner._session_run_generation[entry.session_key] = 1

    async def propagate_error(exc, *args):
        raise exc
    runner._hmwa_agent_error_reply = propagate_error
    handed = {}

    async def observe(_runner, **turn):
        handed.update(turn)
        raise _TurnObserved
    monkeypatch.setattr("gateway.run_turn.run_off_host", observe)
    runner._run_agent = runner._run_agent_inner
    with pytest.raises(_TurnObserved):
        await runner._handle_message_with_agent(event, source, entry.session_key, 1)
    return handed


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [True, False], ids=["the adapter noted the typed words", "it noted nothing"])
async def test_a_message_delivered_again_to_a_session_that_is_no_longer_new_has_the_same_name(
        tmp_path, monkeypatch, said):
    first = await _handed_over(tmp_path, monkeypatch, new_session=True, said=said)
    again = await _handed_over(tmp_path, monkeypatch, new_session=False, said=said)
    assert "Follow alpha procedures." in first["message"] and "Follow alpha procedures." not in again["message"]
    assert first["persist"]["words"] == again["persist"]["words"] == QUESTION
    names = [fabric_turn._entry("words-test", turn["message"], turn["inbound_message_id"], turn["persist"])["owner"]
             for turn in (first, again)]
    assert names[0] == names[1]
    edited = {**again["persist"], "words": QUESTION + " (edited)"}
    assert fabric_turn._entry("words-test", again["message"], "m1", edited)["owner"] != names[0]


@pytest.mark.asyncio
async def test_a_voice_note_delivered_again_has_the_same_name_whatever_was_heard_in_it(tmp_path, monkeypatch):
    """Prism 1f86b07c69bc: what was heard in a clip is among its sender's words, and hearing the same clip
    again can give other words. The name is of what he typed."""
    first = await _handed_over(tmp_path, monkeypatch, new_session=False, said=False, heard="Buy one ticket")
    again = await _handed_over(tmp_path, monkeypatch, new_session=False, said=False, heard="Buy one ticket.")
    names = [fabric_turn._entry("words-test", turn["message"], turn["inbound_message_id"], turn["persist"])["owner"]
             for turn in (first, again)]
    assert names[0] == names[1]
