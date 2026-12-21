"""A reply that is exactly the interrupt placeholder is never delivered, whatever ``interrupted`` says.

2026-12-20 (session 20261008_184838_dbe0955f, kimi-k3.1): a turn nobody interrupted returned
final_response "Operation interrupted: waiting for model response (29.0s elapsed)." (the model copied an
earlier interrupt row from its context). The gateway blanks the placeholder only for interrupted results,
so it was sent, and the queued follow-up path sent it as the first response.
"""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import gateway.run as gateway_run
from gateway.config import GatewayConfig, Platform
from gateway.run_turn import GatewayTurnMixin, _unexpected_silence_reply
from gateway.session import SessionSource
from gateway.turn_context import TurnContext

_PLACEHOLDER = "Operation interrupted: waiting for model response (29.0s elapsed)."


def _result(text=_PLACEHOLDER):
    return {"final_response": text, "messages": [], "api_calls": 1, "completed": True,
            "interrupted": False, "failed": False, "model": "refuseless/kimi-k3.1-pro-abliterated"}


class _Runner(GatewayTurnMixin):
    def __init__(self):
        self._draining = False
        self.async_session_store = SimpleNamespace(clear_resume_pending=self._noop)

    async def _noop(self, *_a, **_k):
        return None

    async def _clear_restart_failure_count(self, *_a, **_k):
        return None

    def _apply_post_turn_resume_gate(self, *_a, **_k):
        return None


async def _shape(agent_result):
    source = SimpleNamespace(chat_id="c1", platform=SimpleNamespace(value="discord"))
    response, _silent, _messages = await _Runner()._hmwa_shape_agent_response(
        agent_result, source, history=[], session_entry=SimpleNamespace(session_id="s"), session_key="sk-1",
        _quick_key=None, run_generation=0, _run_start_session_id="s", _platform_name="discord",
        _msg_start_time=0.0,
    )
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    _PLACEHOLDER,
    "Operation interrupted: retrying API call after error (retry 2/3).",
    "Operation interrupted.",
])
async def test_finalize_path_never_delivers_a_model_authored_placeholder(caplog, text):
    with caplog.at_level(logging.WARNING):
        response = await _shape(_result(text))
    assert "Operation interrupted" not in response
    assert response == _unexpected_silence_reply()
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING and "interrupt placeholder" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert "sk-1" in warnings[0] and "kimi-k3.1" in warnings[0]


@pytest.mark.asyncio
async def test_finalize_path_stays_silent_on_a_silence_allowed_turn():
    # A turn that may go silent (reply_expected False) gets silence, not the empty-reply warning.
    source = SimpleNamespace(chat_id="c1", platform=SimpleNamespace(value="discord"))
    response, silent, _messages = await _Runner()._hmwa_shape_agent_response(
        dict(_result("Operation interrupted."), effective_reply_expected=False), source, history=[],
        session_entry=SimpleNamespace(session_id="s"), session_key="sk-1", _quick_key=None, run_generation=0,
        _run_start_session_id="s", _platform_name="discord", _msg_start_time=0.0,
    )
    assert silent is True and response == ""


@pytest.mark.asyncio
async def test_finalize_path_still_delivers_prose_that_opens_with_the_words():
    text = "Operation interrupted is the error you saw; here is why."
    assert await _shape(_result(text)) == text


def _source():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="-1001", chat_type="group", user_id="12345")


@pytest.mark.asyncio
async def test_queued_first_response_path_never_sends_a_model_authored_placeholder(caplog):
    runner = gateway_run.GatewayRunner(GatewayConfig())
    runner._deliver_queued_first_response = AsyncMock(return_value=True)
    turn_ctx = TurnContext(
        session_key="agent:main:telegram:group:-1001:12345", stream_consumer_holder=[None],
        mute_notification_reply=False, persist_user_display_kind=None, human_engaged=False,
        reply_expected=None, source=_source(), _status_thread_metadata=None, event_message_id=None,
        inbound_message_id="msg-42", run_generation=1,
    )
    result = _result()
    with caplog.at_level(logging.WARNING):
        await runner._run_agent_deliver_first_response(turn_ctx, None, result, result, None)

    sent = [c.args[0] for c in runner._deliver_queued_first_response.await_args_list]
    assert not any("Operation interrupted" in s for s in sent), sent
    assert sent == [_unexpected_silence_reply()]
    assert any("interrupt placeholder" in r.getMessage() for r in caplog.records
               if r.levelno == logging.WARNING)
