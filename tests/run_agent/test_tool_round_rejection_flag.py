"""Settlement reads whether the LAST response's tool batch ran nothing (Prism 40dd3eaff176, edc811d29505).

A batch whose every call the executor rejects for non-object arguments ran nothing, so a final iteration
that ends on it is not a clean cap. The flag is scoped to the current response: a rejection on an earlier
iteration must not turn a later clean cap into a counted failure.
"""
from types import SimpleNamespace
from unittest.mock import patch

from tests.run_agent._run_agent_helpers import _mock_assistant_msg, _mock_tool_call


def test_executor_counts_non_object_argument_rejections(agent):
    tc = _mock_tool_call(name="web_search", arguments="[]", call_id="c1")
    agent._tool_round_arg_rejections = 0
    with patch("model_tools.handle_function_call", return_value="ok") as hfc:
        agent._execute_tool_calls(_mock_assistant_msg(content="", tool_calls=[tc]), [], "task-1")
        hfc.assert_not_called()
    assert agent._tool_round_arg_rejections == 1


def test_executor_does_not_count_a_dispatched_call(agent):
    tc = _mock_tool_call(name="web_search", arguments='{"q": "x"}', call_id="c1")
    agent._tool_round_arg_rejections = 0
    with patch("model_tools.handle_function_call", return_value="ok"):
        agent._execute_tool_calls(_mock_assistant_msg(content="", tool_calls=[tc]), [], "task-1")
    assert agent._tool_round_arg_rejections == 0


def test_each_iteration_clears_the_previous_rejection():
    from agent.turn_iteration_prep import begin_iteration

    agent = SimpleNamespace(
        _interrupt_requested=False, quiet_mode=True, max_iterations=10,
        _drain_pending_redirect=lambda: None, _checkpoint_mgr=SimpleNamespace(new_turn=lambda: None),
        _last_tool_round_rejected=True, _budget_grace_call=False,
        iteration_budget=SimpleNamespace(remaining=5, consume=lambda: True),
        _touch_activity=lambda *_a: None,
    )
    with patch("agent.conversation_loop._review_input_budget_exhausted", return_value=False):
        begin_iteration(
            agent, messages=[], conversation_history=[], original_user_message="hi",
            api_call_count=0, interrupted=False, _turn_exit_reason="unknown",
        )
    assert agent._api_call_count == 1
    assert agent._last_tool_round_rejected is False
