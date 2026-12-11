"""A delegated child is told its real iteration cap once, and what happens when it fires.

The cap (delegation.max_iterations) used to be invisible to the child. The opening system prompt now
states the number the child agent is actually built with, and says a capped run returns to the
parent marked as capped. No countdown: the note appears exactly once.
"""
from unittest.mock import MagicMock, patch

from tests.tools.test_delegate import _make_mock_parent
from tools.delegate_tool import _build_child_agent
from tools.delegate_tool_progress import _build_child_system_prompt


def test_built_child_prompt_states_the_real_cap_once():
    with patch("run_agent.AIAgent") as MockAgent:
        MockAgent.return_value = MagicMock()
        _build_child_agent(task_index=0, goal="g", context=None, toolsets=None, model=None,
                           max_iterations=137, parent_agent=_make_mock_parent(), task_count=1, role="leaf")
    _, kwargs = MockAgent.call_args
    assert kwargs["max_iterations"] == 137
    prompt = kwargs["ephemeral_system_prompt"]
    assert prompt.count("up to 137 tool-calling iterations") == 1
    assert "marked as capped" in prompt
    assert "max_iterations" in prompt


def test_no_cap_note_without_a_cap():
    assert "tool-calling iterations" not in _build_child_system_prompt("g")
