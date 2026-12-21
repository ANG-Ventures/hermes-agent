"""Fork children: failed-turn notices are withheld from the inherited history, and a child that
answers with the notice is a typed failure for the parent (t_f9acc071, third instance).

2026-12-21 04:11:05 PT: a boomerang FORK child of session 20261008_184838_dbe0955f
(20261221_041047_7b8787, cpa/kimi-k3.1-pro) inherited a parent history holding failed_turn rows.
One call, out=32, finish_reason=stop: its whole final message was the notice, and the wake
executor reported "unparseable verdict". Driven through the real fork build
(``_build_child_agent`` -> ``apply_fork_overlay`` -> ``fork_run_inputs``) and the real child
request path (``AIAgent.run_conversation`` -> ``turn_context.build_api_messages`` -> transport),
with only the provider call patched.
"""
from __future__ import annotations

import copy
import json
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND, FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
from tests.tools.test_delegate_tool_fork_mode import _anthropic_response, _build, _make_parent, _patches, _run
from tools import delegate_tool_fork as fork
from tools.delegate_tool import _classify_child_outcome

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

_NOTICES = (FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE)


def _parent_with_failed_rows():
    """The incident's parent: refused turns closed by typed failed_turn rows, the last row of the
    transcript a notice (so the fork prefix ends on it), plus one untyped legacy row."""
    # One real (warm) parent turn over the failed history, so the fork is eligible; then a last
    # refused turn, closed by the typed row, as the newest complete assistant row.
    parent = _make_parent()
    result, _ = _run(parent, "hello?", [
        {"role": "user", "content": "deploy the thing"},
        {"role": "assistant", "content": FAILED_TURN_NOTICE, "display_kind": FAILED_TURN_DISPLAY_KIND},
        {"role": "user", "content": "run the migration"},
        {"role": "assistant", "content": PARTIAL_FAILED_TURN_NOTICE, "display_kind": FAILED_TURN_DISPLAY_KIND},
        {"role": "user", "content": "status?"},
        {"role": "assistant", "content": FAILED_TURN_NOTICE + "\n"},  # untyped legacy row
    ])
    parent._session_messages = result["messages"] + [
        {"role": "user", "content": "[boomerang-wake] card t_x is blocked"},
        {"role": "assistant", "content": FAILED_TURN_NOTICE, "display_kind": FAILED_TURN_DISPLAY_KIND},
    ]
    return parent


def _run_child(child, replies):
    """The child's first turn on the fork inputs; the provider answers from ``replies``."""
    user_message, history = fork.fork_run_inputs(child, "give the verdict block for t_0100952f")
    assert isinstance(history, list) and history, "not a fork: no inherited history"
    captured, queue = [], list(replies)

    def _create(kwargs, **_kw):
        captured.append(copy.deepcopy(kwargs))
        return _anthropic_response(queue.pop(0) if queue else "DONE")

    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(child, "_create_request_anthropic_client", return_value=MagicMock()))
        stack.enter_context(patch.object(child, "_anthropic_messages_create", side_effect=_create))
        stack.enter_context(patch.object(child, "_persist_session"))
        stack.enter_context(patch.object(child, "_save_trajectory"))
        stack.enter_context(patch.object(child, "_cleanup_task_resources"))
        result = child.run_conversation(user_message, conversation_history=history)
    return result, captured, history


def _fork_child():
    parent = _parent_with_failed_rows()
    child = _build(parent)
    assert getattr(child, "_inherit_mode", None) == "fork"
    return parent, child


def test_fork_child_inherits_failed_rows_but_sends_none_of_them():
    parent, child = _fork_child()
    snapshot = json.loads(json.dumps(parent._session_messages))
    result, captured, history = _run_child(child, ["VERDICT: blocked on review"])
    # The fork really inherited the rows (apply_fork_overlay -> fork_prefix_messages)...
    assert sum(1 for m in history if (m.get("content") or "").strip() in _NOTICES) == 4
    # ...and not one reached the provider, on any request of the child's turn.
    assert captured
    for kwargs in captured:
        wire = json.dumps(kwargs.get("messages"), default=str)
        for notice in _NOTICES:
            assert notice not in wire, f"inherited notice reached the provider: {notice!r}"
    assert parent._session_messages == snapshot  # the parent's transcript is untouched
    assert result["final_response"] == "VERDICT: blocked on review"


def test_fork_child_that_parrots_twice_is_a_typed_failure_for_the_parent():
    _, child = _fork_child()
    result, captured, _ = _run_child(child, [FAILED_TURN_NOTICE, FAILED_TURN_NOTICE + "\n"])
    assert len(captured) == 2  # retried once
    assert result.get("failed") is True and result.get("failure_reason") == "invalid_response"
    assert FAILED_TURN_NOTICE not in (result.get("final_response") or "")
    # delegate_tool's classifier (used by _run_single_child / child_run) reports a failure, not a reply.
    assert _classify_child_outcome(result) == ("failed", "error")


def test_fork_child_that_parrots_once_then_answers_delivers_the_answer():
    _, child = _fork_child()
    result, captured, _ = _run_child(child, [FAILED_TURN_NOTICE, "VERDICT: blocked on review"])
    assert len(captured) == 2
    assert result["final_response"] == "VERDICT: blocked on review" and not result.get("failed")
    assert _classify_child_outcome(result)[0] == "completed"
    assert FAILED_TURN_NOTICE not in json.dumps(captured[1].get("messages"), default=str)
