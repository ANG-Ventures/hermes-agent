"""Malformed tool-call arguments under a normal finish_reason are not an output truncation.

Incident 2026-12-10 (gemini-bridge, t_e737137b / t_4ba331a3): the model streamed a
``terminal`` call whose JSON string carried shell escapes JSON does not allow (``\\|``),
with finish_reason ``tool_calls``. The stream assembler could not repair the arguments,
stamped the reply ``length``, and the truncation handler re-sent the identical request
with a larger max_tokens four times (~230K prompt tokens each). A complete-but-invalid
reply cannot be fixed by a larger output budget; the parse error goes back to the model
as the tool result so the next request extends the history instead of repeating it.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent
from tests.run_agent._run_agent_helpers import _make_chunk, _make_tc_delta, _make_tool_defs

# Complete object, invalid escape inside the string: what Gemini sent on 2026-12-10.
_BAD_ESCAPE_ARGS = r'{"command": "grep -E \"a\|b\" log.txt"}'


@pytest.fixture()
def agent():
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs("terminal")),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        a = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
    a.client = MagicMock()
    a._cached_system_prompt = "You are helpful."
    a._use_prompt_caching = False
    a.compression_enabled = False
    a.save_trajectories = False
    a.tool_delay = 0
    # A registered stream consumer forces the streaming path with a mock client.
    a.stream_delta_callback = lambda _text: None
    return a


def _tool_stream(args, finish_reason):
    return iter([
        _make_chunk(tool_calls=[_make_tc_delta(0, "call_1", "terminal", args)]),
        _make_chunk(finish_reason=finish_reason),
    ])


def _text_stream(text):
    return iter([_make_chunk(content=text), _make_chunk(finish_reason="stop")])


def _run(agent, streams):
    sent, caps = [], []
    mock_client = MagicMock()

    def _create(**kwargs):
        sent.append(json.loads(json.dumps(kwargs.get("messages"), default=str)))
        caps.append(kwargs.get("max_tokens") or kwargs.get("max_completion_tokens"))
        return streams.pop(0)

    mock_client.chat.completions.create.side_effect = _create
    with (
        patch("run_agent.AIAgent._create_request_openai_client", return_value=mock_client),
        patch("run_agent.AIAgent._close_request_openai_client"),
        patch("tools.calls.handle_function_call", return_value='{"output": "ok"}') as hfc,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("count the matches")
    agent._test_caps = caps
    return result, sent, hfc


@pytest.mark.parametrize("finish_reason", ["tool_calls", "stop"])
def test_unrepairable_args_with_normal_finish_are_not_resent(agent, finish_reason):
    streams = [_tool_stream(_BAD_ESCAPE_ARGS, finish_reason) for _ in range(5)]
    streams.append(_text_stream("Done."))

    result, sent, hfc = _run(agent, streams)

    # No request repeats the one before it: each re-send must carry new history.
    # (On main before the fix: 4 identical re-sends, then the turn gave up.)
    identical = sum(cur == prev for prev, cur in zip(sent, sent[1:]))
    assert identical == 0, f"{identical} identical re-sends after a {finish_reason!r} reply with malformed args"
    # No larger output budget was armed for a reply that was not truncated.
    assert len(set(agent._test_caps)) == 1, agent._test_caps
    # The parse error reached the model as the tool result of the broken call.
    second = sent[1]
    tool_rows = [m for m in second if m.get("role") == "tool"]
    assert tool_rows and tool_rows[-1]["tool_call_id"] == "call_1"
    assert "Invalid JSON arguments" in tool_rows[-1]["content"]
    # The malformed call itself never ran.
    hfc.assert_not_called()
    assert result.get("partial") is not True


def test_model_corrects_after_parse_error_and_tool_runs(agent):
    good = json.dumps({"command": "grep -E 'a|b' log.txt"})
    streams = [
        _tool_stream(_BAD_ESCAPE_ARGS, "tool_calls"),
        _tool_stream(good, "tool_calls"),
        _text_stream("Done."),
    ]

    result, sent, hfc = _run(agent, streams)

    assert len(sent) == 3
    assert sent[1] != sent[0]
    hfc.assert_called_once()
    assert result["final_response"] == "Done."


def test_true_truncation_with_length_finish_keeps_boosted_retry(agent):
    # Control: finish_reason=length with cut-off args is a real output cap. The
    # identical request is re-sent with a larger output budget, as before.
    cut = '{"command": "grep -E \\"a'
    good = json.dumps({"command": "grep -E 'a|b' log.txt"})
    streams = [
        _tool_stream(cut, "length"),
        _tool_stream(good, "tool_calls"),
        _text_stream("Done."),
    ]

    result, sent, hfc = _run(agent, streams)

    assert len(sent) == 3
    assert sent[1] == sent[0]  # same messages, re-sent with a boosted max_tokens
    assert agent._test_caps[1] and agent._test_caps[1] > (agent._test_caps[0] or 0)
    hfc.assert_called_once()
    assert result["final_response"] == "Done."
