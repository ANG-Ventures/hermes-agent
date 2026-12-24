"""session_model with an effort in the model argument, through the tool AND the real handlers (t_54fd656c).

Since chat ``/model`` refuses any ``--reasoning`` (#1051, t_d61d063b), the tool queues the model switch and the
effort as two commands, each under its own consent. Real adapter session task, real ``/model`` and
``/reasoning`` handlers run at the turn boundary, real SessionStore; ``switch_model`` is stubbed.
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.gateway.test_model_command_reasoning_flag_refused import REFUSED, _effort, _harness
from tests.gateway.test_model_switch_reply_first import _drained, _switched
from tests.gateway.test_turn_lease_flush_window import _wait_for

USER = "u1"


def _typed(text):
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="12345", chat_type="dm", user_id=USER)
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id=text)


async def _turn_calling_the_tool(h, monkeypatch, typed, args):
    """The user's turn: the agent calls session_model(set, **args) from its worker thread."""
    from types import SimpleNamespace
    from gateway.session_context import clear_session_vars, set_session_vars
    from tools.registry import registry
    import tools.session_model_tool  # noqa: F401  (registers the tool)

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    runner, result = h.runner, {}

    async def handler(event):
        if event.get_command() in ("model", "m"):
            return await runner._handle_model_command(event)
        key = runner._session_key_for_source(event.source)
        await runner.async_session_store.get_or_create_session(event.source)
        runner._running_agents[key] = SimpleNamespace(
            _turn_user_row={"content": event.text}, _turn_sender_words=(event.text,))
        runner._gateway_loop = asyncio.get_running_loop()

        def _tool():
            tokens = set_session_vars(session_key=key, cron_session="", user_id=USER)
            try:
                with patch("gateway.run._gateway_runner_ref", return_value=runner):
                    return json.loads(registry.dispatch("session_model", {"action": "set", **args}))
            finally:
                clear_session_vars(tokens)

        result["out"] = await asyncio.to_thread(_tool)
        runner._running_agents.pop(key, None)
        return "turn reply"

    h.adapter.set_message_handler(handler)
    await h.adapter.handle_message(_typed(typed))
    await _wait_for(lambda: h.sent_with("turn reply"), "the turn reply")
    return result


@pytest.mark.asyncio
async def test_model_and_effort_asked_for_both_change(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    result = await _turn_calling_the_tool(h, monkeypatch, "switch to gpt-5.5 with high effort",
                                          {"model": "gpt-5.5 --reasoning high"})
    assert result["out"]["status"] == "queued", result
    await _wait_for(lambda: h.sent_with(_switched("gpt-5.5")), "the /model confirmation")
    await _wait_for(lambda: _effort(h) == "high", "the /reasoning high to land")
    await _drained(h)
    assert h.runner._session_model_overrides[h.key()]["model"] == "gpt-5.5"
    assert not h.sent_with(REFUSED)


@pytest.mark.asyncio
async def test_an_effort_the_user_did_not_ask_for_leaves_effort_untouched(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    result = await _turn_calling_the_tool(h, monkeypatch, "switch to gpt-5.5",
                                          {"model": "gpt-5.5 --reasoning high"})
    assert "--reasoning high" in result["out"]["model"]["dropped"], result
    await _wait_for(lambda: h.sent_with(_switched("gpt-5.5")), "the /model confirmation")
    await _drained(h)
    assert h.runner._session_model_overrides[h.key()]["model"] == "gpt-5.5"
    assert _effort(h) == "low"
    assert not h.sent_with(REFUSED)
