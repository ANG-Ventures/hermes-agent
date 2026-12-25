"""t_ca2719f5: a fork built under ``FORK_TOOL_ALLOWLIST`` runs only those names, on an unchanged request.

Real fork build and real tool round (the harness of ``test_boomerang_fork_permissions``).
"""
from __future__ import annotations

import pytest

from gateway.session_ask import FORK_TOOLS
from tests.tools.test_boomerang_fork_permissions import _parent_with_denied_tools, _run_fork_turn, _schema, _tool_use
from tests.tools.test_delegate_tool_fork_mode import _build, _child_first_request, _prefix_digest
from tools.delegate_tool_fork import FORK_TOOL_ALLOWLIST

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

_FORBIDDEN = ["terminal", "write_file", "kanban_complete", "kanban_comment", "tool_call", "send_message"]


@pytest.fixture
def pair():
    parent = _parent_with_denied_tools()
    names = {t["function"]["name"] for t in parent.tools}
    extra = [n for n in [*_FORBIDDEN, "kanban_show"] if n not in names]
    parent.tools = list(parent.tools) + [_schema(n) for n in extra]
    parent.valid_tool_names = set(parent.valid_tool_names) | set(extra)
    token = FORK_TOOL_ALLOWLIST.set(FORK_TOOLS)
    try:
        ask = _build(parent)
    finally:
        FORK_TOOL_ALLOWLIST.reset(token)
    plain = _build(parent)
    yield ask, plain
    for agent in (ask, plain, parent):
        agent.close()


def test_only_reading_tools_are_callable(pair):
    ask, plain = pair
    assert ask.valid_tool_names == {"read_file", "kanban_show"}
    assert "terminal" in plain.valid_tool_names   # the fence is this caller's, not every fork's


@pytest.mark.parametrize("name", _FORBIDDEN)
def test_a_forbidden_verb_is_refused_by_name_and_never_runs(pair, name):
    names_run, rows = _run_fork_turn(pair[0], _tool_use(name))
    assert names_run == []
    assert f"Tool '{name}' is not available to this forked child" in rows["toolu_00"]


def test_the_cached_prefix_is_the_plain_forks(pair):
    ask, plain = pair
    assert _prefix_digest(_child_first_request(ask)) == _prefix_digest(_child_first_request(plain))
