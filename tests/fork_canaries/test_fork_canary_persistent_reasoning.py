"""Fork canary (A21): a delegated child never inherits persistent reasoning.

Persistent reasoning is a session-only mode with a 24 h budget. ``tools/delegate_tool_config.py::
_resolve_child_runtime`` strips it with ``agent.persistent_reasoning.strip_for_child`` (fork-only). The shipped test
only checks that the name ``strip_for_child`` occurs in the file. The background-review fork is guarded by
``tests/agent/test_persistent_reasoning.py::test_fork_and_background_review_drop_persistent``.

RED: in ``_resolve_child_runtime`` pass ``parent_agent.reasoning_config`` through without ``strip_for_child``.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from agent.persistent_reasoning import persistent_config
from tests.tools.test_delegate import _make_mock_parent
from agent.subagents.spawn import _build_child_agent

HIGH = {"enabled": True, "effort": "high"}


@pytest.mark.parametrize("parent_mode, inherited", [(persistent_config(), None), (HIGH, HIGH)])
def test_a_child_gets_the_parents_effort_but_never_its_persistent_mode(parent_mode, inherited):
    parent = _make_mock_parent(depth=0)
    parent.reasoning_config = parent_mode
    with patch("tools.delegate_tool._load_config", return_value={}), patch("run_agent.AIAgent") as agent:
        agent.return_value = MagicMock()
        _build_child_agent(task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=5,
                           parent_agent=parent, task_count=1)
    assert agent.call_args.kwargs["reasoning_config"] == inherited
