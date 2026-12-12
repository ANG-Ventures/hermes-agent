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


def test_cap_note_says_the_cap_is_per_turn():
    """Prism 02b566ecf97c: a correction turn starts a fresh IterationBudget, so the cap bounds a turn."""
    prompt = _build_child_system_prompt("g", max_iterations=7)
    assert "up to 7 tool-calling iterations per turn" in prompt
    assert "for this task" not in prompt


def test_cap_note_limits_the_capped_marker_to_the_first_turn():
    """Prism 3cc85b2a9d20: a schema-correction turn that hits the cap keeps the first turn's exit_reason,
    so the note only promises the capped marker for the first turn."""
    prompt = _build_child_system_prompt("g", max_iterations=7)
    assert "When this happens on your first turn, your result returns to the parent marked as capped" in prompt
    assert "a cap reached on a later correction turn is not marked" in prompt


def test_fork_frame_states_the_cap_once():
    """Prism 06fe1e034f16: a fork inherits the parent's prompt, so its uncached frame carries the cap."""
    from types import SimpleNamespace

    from tools.delegate_tool_fork import build_fork_frame, fork_run_inputs

    assert "tool-calling iterations" not in build_fork_frame("g", "p", "d")
    child = SimpleNamespace(_fork_history=[], _fork_parent_session_id="p", _delegation_id="d", max_iterations=3)
    frame, history = fork_run_inputs(child, "verify")
    assert frame.count("up to 3 tool-calling iterations per turn") == 1
    assert "marked as capped" in frame
    assert history == []
