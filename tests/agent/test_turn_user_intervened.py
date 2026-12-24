"""A turn reports ``user_intervened`` when the user steered, redirected or interrupted it, even when
the correction was fully absorbed and the turn still ``completed`` (first-task-done detection)."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.run_agent._run_agent_helpers import _mock_response
from tools.registry import registry

_PROBE = "intervention_probe"
_DURING_TOOL: list = []  # callables run inside the tool, i.e. while the turn is executing tools


def _probe(args, **_kw):
    for fn in _DURING_TOOL:
        fn()
    return "probe ok"


registry.register(
    name=_PROBE, toolset="utility",
    schema={"name": _PROBE, "description": "probe", "parameters": {"type": "object", "properties": {}}},
    handler=_probe, override=True)


@pytest.fixture(autouse=True)
def _clear_tool_hooks():
    _DURING_TOOL.clear()
    yield
    _DURING_TOOL.clear()


def _loop_agent():
    from run_agent import AIAgent
    schema = {"type": "function", "function": {
        "name": _PROBE, "description": "probe", "parameters": {"type": "object", "properties": {}}}}
    with (patch("tools.schemas.get_tool_definitions", return_value=[schema]),
          patch("tools.schemas.check_toolset_requirements", return_value={}),
          patch("agent.process_bootstrap.OpenAI")):
        agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1",
                        quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent.client = MagicMock()
    agent._disable_streaming = True
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _run(agent, model_call, text="do the task"):
    agent._interruptible_api_call = model_call
    with (patch.object(agent, "_flush_messages_to_session_db"), patch.object(agent, "_persist_session"),
          patch.object(agent, "_save_trajectory"), patch.object(agent, "_cleanup_task_resources")):
        return agent.run_conversation(text)


def _tool_then_reply(agent, intervene):
    calls = []

    def model_call(api_kwargs):
        calls.append(1)
        if len(calls) == 1:
            call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name=_PROBE, arguments="{}"))
            return _mock_response(content=None, finish_reason="tool_calls", tool_calls=[call])
        if len(calls) == 2 and intervene == "redirect":
            assert agent.redirect("actually, do it differently") is True
            raise InterruptedError("redirect cancelled the in-flight request")
        return _mock_response(content="all done", finish_reason="stop")

    if intervene == "steer":
        # Lands while the tool runs; the steer drain absorbs it fully before the next request.
        _DURING_TOOL.append(lambda: agent.steer("also mention the weather"))
    return model_call


@pytest.mark.parametrize("intervene", ["steer", "redirect"])
def test_absorbed_correction_still_marks_the_completed_turn(intervene):
    agent = _loop_agent()
    result = _run(agent, _tool_then_reply(agent, intervene))
    assert result["completed"] is True and not result.get("pending_steer")
    assert result["user_intervened"] is True


def test_next_untouched_turn_starts_clean():
    agent = _loop_agent()
    assert _run(agent, _tool_then_reply(agent, "redirect"))["user_intervened"] is True
    result = _run(agent, lambda api_kwargs: _mock_response(content="hi", finish_reason="stop"), "hello")
    assert result["completed"] is True
    assert result["user_intervened"] is False


@pytest.mark.parametrize("intervene", ["steer", "redirect", None])
def test_the_result_says_when_the_message_joined(intervene):
    """The /goal hook compares it with ``quiet_reports()``; an untouched turn, or the next one, carries none."""
    agent = _loop_agent()
    before = time.time()
    result = _run(agent, _tool_then_reply(agent, intervene))
    if intervene is None:
        assert "input_joined_at" not in result
        return
    assert before <= agent._current_turn_timestamp <= result["input_joined_at"] <= time.time()
    result = _run(agent, lambda api_kwargs: _mock_response(content="hi", finish_reason="stop"), "hello")
    assert "input_joined_at" not in result


def test_a_steer_accepted_before_the_loop_starts_joined_this_turn():
    """The gateway opens a cached agent to steers before ``run_conversation`` runs."""
    agent = _loop_agent()
    assert agent.steer("one more thing")
    result = _run(agent, _tool_then_reply(agent, None))
    assert result["input_joined_at"] > 0


def test_a_steer_is_buffered_and_stamped_as_one_step():
    """A turn ending between the two would hand the steer back without saying it had joined."""
    agent = _loop_agent()
    lock, seen = agent._pending_steer_lock, []

    class Lock:
        def __enter__(self):
            return lock.__enter__()

        def __exit__(self, *exc):
            seen.append((bool(agent._pending_steer), getattr(agent, "_turn_input_joined_at", 0.0) > 0))
            return lock.__exit__(*exc)

    agent._pending_steer_lock = Lock()
    assert agent.steer("one more thing")
    assert (True, False) not in seen and (True, True) in seen
