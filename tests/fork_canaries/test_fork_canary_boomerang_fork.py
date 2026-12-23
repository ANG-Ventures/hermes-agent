"""Fork canary: ``/boomerang`` and ``inherit_mode=fork`` (audit L01).

Surfaces: ``cli.py`` ``_handle_boomerang_command`` (what the classic CLI runs after ``/boomerang``) and
``tools/delegate_tool_child_run.py`` (``_ChildRun.await_child``, its worker, ``_validate_child_output_schema``).
Upstream owns both files. A merge that takes upstream's side leaves ``/boomerang`` printing nothing useful,
or a fork child that starts cold, or a child whose result claims the parent's old tool calls as its own.

The live supervisor is ``delegate_tool._run_single_child``. ``tests/tools/test_delegate_tool_fork_evidence.py``
holds its ``fork_run_inputs`` call and its first-turn strip. It does not hold the strip after a schema retry
(``delegate_tool._apply_output_schema``); ``test_live_schema_retry_...`` below does. ``_ChildRun`` is upstream's
supervisor, importable but not called in production today: a merge that switches back to it must find the fork
behaviour already there.
"""

from __future__ import annotations

import copy
import json
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent
from tests.tools.test_delegate_tool_fork_evidence import _PARENT_TOOL_OUTPUT, _delegate, _parent_with_tool_round
from tests.tools.test_delegate_tool_fork_mode import _anthropic_response, _build, _patches
from tools.delegate_tool_child_run import _build_result_entry, _ChildRun, _SchemaOutcome, _validate_child_output_schema

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url


def _cli():
    from cli import HermesCLI

    cli = HermesCLI.__new__(HermesCLI)
    cli.session_id = "canary"
    cli.config = {}
    cli._pending_agent_seed = None
    cli._pending_resume_sessions = None
    return cli


def test_slash_boomerang_runs_the_task_as_the_next_turn():
    """RED-PROVABLE: in ``cli.py`` drop ``self._pending_agent_seed = seed`` from ``_handle_boomerang_command``
    (or the handler itself): the typed command starts no turn."""
    turn = _cli()._tui_run_slash_input("/boomerang --fork Fix the Flaky test")
    assert turn, "/boomerang queued no agent turn"
    assert "Fix the Flaky test" in turn and "--fork" not in turn
    assert 'inherit_mode="fork"' in turn


def test_slash_boomerang_without_a_task_starts_no_turn(capsys):
    assert _cli()._tui_run_slash_input("/boomerang") is None


@pytest.fixture
def provider():
    """The provider call is the only stub: ``replies`` in, captured requests out."""
    requests, replies = [], ["done: the canary is fine"]

    def _create(self, kwargs, **_kw):
        requests.append(copy.deepcopy(kwargs))
        return _anthropic_response(replies[min(len(requests), len(replies)) - 1])

    with ExitStack() as st:
        _patches(st)
        st.enter_context(patch.object(AIAgent, "_create_request_anthropic_client", lambda self, *a, **k: MagicMock()))
        st.enter_context(patch.object(AIAgent, "_anthropic_messages_create", _create))
        st.enter_context(patch("agent.turn_api_call._should_stream", return_value=False))
        st.enter_context(patch.object(AIAgent, "_persist_session", lambda self, *a, **k: None))
        st.enter_context(patch.object(AIAgent, "_save_trajectory", lambda self, *a, **k: None))
        yield requests, replies


def _run_child(parent):
    child = _build(parent)
    assert child._inherit_mode == "fork"
    run = _ChildRun(child, parent, 0, "verify the canary", None, None)
    run.seed_workspace()
    result, error, _deferred = run.await_child()
    assert error is None, error
    return child, result


def test_fork_child_starts_from_the_parents_transcript(provider):
    """RED-PROVABLE: in ``_ChildRun.await_child`` drop the ``fork_run_inputs`` line (``fork_history = None``):
    the child's first request no longer holds what the parent saw."""
    requests, _ = provider
    _run_child(_parent_with_tool_round())
    assert _PARENT_TOOL_OUTPUT in json.dumps(requests[0]["messages"], default=str), "the fork child started cold"


def test_fork_child_result_reports_only_its_own_work(provider):
    """RED-PROVABLE: in ``_run_with_thread_capture`` return ``child.run_conversation(...)`` without
    ``strip_inherited_from_result``: the parent's ``terminal`` call shows up in the child's tool trace."""
    child, result = _run_child(_parent_with_tool_round())
    entry = _build_result_entry(child, result, 0, 1.0, _SchemaOutcome(None, None, [], 0))
    assert entry["status"] == "completed", entry
    assert entry["tool_trace"] == [], "the child was credited with the parent's tool calls"


def test_schema_retry_of_a_fork_child_reports_only_its_own_work(provider):
    """RED-PROVABLE: drop the ``strip_inherited_from_result`` line in ``_validate_child_output_schema``.

    Today the retry call passes no history, so the strip is a second guard. The test makes the retry return the
    inherited rows (as a loop that keeps its own transcript would) and checks the guard holds."""
    requests, replies = provider
    replies[:] = ["not json", '{"ok": true}']
    child, result = _run_child(_parent_with_tool_round())
    child._delegate_output_schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
    first_turn = child.run_conversation

    def _continue(user_message, **kw):
        return first_turn(user_message, conversation_history=copy.deepcopy(child._fork_history), **kw)

    child.run_conversation = _continue
    outcome = _validate_child_output_schema(child, result, 0, "canary-child", None)
    entry = _build_result_entry(child, result, 0, 1.0, outcome)
    assert len(requests) == 2 and entry["schema_valid"] is True, entry
    assert entry["tool_trace"] == [], "the schema retry credited the child with the parent's tool calls"


def test_live_schema_retry_of_a_fork_child_reports_only_its_own_work(monkeypatch):
    """RED-PROVABLE: drop the ``strip_inherited_from_result`` line in ``delegate_tool._apply_output_schema``.

    Same second guard as above, on the path ``delegate_task`` runs today: the correction turn is made to return
    the inherited rows."""
    parent = _parent_with_tool_round()
    real_turn, retries = AIAgent.run_conversation, []

    def _turn(self, user_message, **kw):
        history = getattr(self, "_fork_history", None)
        if history and "conversation_history" not in kw:
            retries.append(user_message)
            kw["conversation_history"] = copy.deepcopy(history)
        return real_turn(self, user_message, **kw)

    monkeypatch.setattr(AIAgent, "run_conversation", _turn)
    schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
    out, _requests, _hooks = _delegate(parent, replies=("not json", '{"ok": true}'), inherit_context=True,
                                       inherit_mode="fork", output_schema=schema)
    entry = out["results"][0]
    assert len(retries) == 1 and entry["schema_valid"] is True, entry
    assert entry["tool_trace"] == [], "the live schema retry credited the child with the parent's tool calls"
