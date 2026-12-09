"""t_2f738d70: a mid-turn wake fork is cut at the parent's LAST COMPLETED REQUEST, read from its stored
rows (owner ruling Discord 1580108791565918218; rule from probe t_2fdefa74 comment 585482 section 3).

Every CAN and CANNOT shape of that rule, the overlay never re-cutting a busy cut, and the idle parent's
fork staying on main's path (no stored-row read, main's prefix).
"""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as ah
from tools import delegate_tool_fork as fork
from tests.tools.test_boomerang_busy_parent_fork import _StoredRows, _wake_build
from tests.tools.test_delegate_tool_fork_mode import _build, _child_first_request, _prefix_digest, _run, _warm_parent


def _tc(*ids):
    return [{"id": i, "type": "function", "function": {"name": "terminal", "arguments": "{}"}} for i in ids]


U0 = {"role": "user", "content": "earlier turn"}
A0 = {"role": "assistant", "content": "done earlier", "finish_reason": "stop"}
U = {"role": "user", "content": "IN_FLIGHT roll the canary"}
A1 = {"role": "assistant", "content": "", "tool_calls": _tc("c1"), "finish_reason": "tool_calls"}
T1 = {"role": "tool", "tool_call_id": "c1", "content": "step 1 ok"}
A2 = {"role": "assistant", "content": "", "tool_calls": _tc("c2"), "finish_reason": "tool_calls"}
AP = {"role": "assistant", "content": "", "tool_calls": _tc("ca", "cb"), "finish_reason": "tool_calls"}
TA = {"role": "tool", "tool_call_id": "ca", "content": "a returned"}
AI = {"role": "assistant", "content": "working ...", "finish_reason": "incomplete"}
AF = {"role": "assistant", "content": "all done", "finish_reason": "stop"}
DONE = [U0, A0]


@pytest.mark.parametrize("rows,cut", [
    # a completed tool round, the next answer's tool still running: the request that got A2 sent [.., U, A1, T1]
    (DONE + [U, A1, T1, A2], DONE + [U, A1, T1]),
    # the turn's first answer is a running tool call: its request sent [.., U]
    (DONE + [U, A1], DONE + [U]),
    # parallel tool calls partly returned: A's result goes with the answer, no call is left unanswered
    (DONE + [U, AP, TA], DONE + [U]),
    # an incomplete assistant row is a completed response with a continuation in flight: cut before it
    (DONE + [U, AI], DONE + [U]),
    (DONE + [U, A1, T1, AI], DONE + [U, A1, T1]),
    # no earlier turn at all: the in-flight turn alone
    ([U, A1, T1, A2], [U, A1, T1]),
], ids=["tool_round_done", "first_answer_running", "parallel_partly_returned", "incomplete_row",
        "incomplete_after_round", "first_turn"])
def test_can_shapes_cut_at_the_last_completed_request(rows, cut):
    assert fork.last_completed_request_cut(copy.deepcopy(rows)) == (cut, "ok")


@pytest.mark.parametrize("rows,why", [
    (DONE + [U], "first_request_unanswered"),            # only [.., U] in flight: nothing completed carries U
    (DONE + [U, AF], "turn_done"),                       # the final answer is in: wait for idle
    ([A0], "no_user_row"),
    (DONE + [U, A1, A2], "prefix_not_closed"),           # A1's call never got its result
    (DONE + [U, AI, A2], "prefix_not_closed"),           # the prefix would end in an assistant row
    ("not rows", "rows_unreadable"),
    ([U, "junk"], "rows_unreadable"),
], ids=["unanswered", "turn_done", "no_user", "orphan_call", "assistant_tail",
        "not_a_list", "not_dicts"])
def test_cannot_shapes_return_a_reason(rows, why):
    assert fork.last_completed_request_cut(copy.deepcopy(rows) if isinstance(rows, list) else rows) == (None, why)


def _agent(rows, *, sid="20261209_000000_p", count=0, key="same"):
    agent = SimpleNamespace(session_id=sid, context_compressor=SimpleNamespace(compression_count=count),
                            _session_db=_StoredRows(rows))
    agent._turn_cut_key = fork.turn_cut_key(agent) if key == "same" else key
    return agent


def test_stored_rows_decide_the_cut_not_the_lagging_memory_list():
    agent = _agent(DONE + [U, A1, T1, A2])
    agent._session_messages = DONE + [U, A1, T1]   # one request behind while tools run
    assert fork.stored_request_prefix(agent) == (DONE + [U, A1, T1], "ok")
    assert agent._session_db.reads == 1


@pytest.mark.parametrize("change,why", [
    ("compaction", "compaction_in_turn"),
    ("session_rotated", "compaction_in_turn"),
    ("no_key", "turn_key_unknown"),
    ("no_db", "no_session_db"),
    ("db_raises", "session_db_read_failed:OSError"),
    ("compaction_during_read", "compaction_in_turn"),
])
def test_cannot_prove_the_stored_rows_equal_a_request(change, why):
    agent = _agent(DONE + [U, A1, T1, A2])
    if change == "compaction":
        agent.context_compressor.compression_count += 1
    elif change == "session_rotated":
        agent.session_id = "20261209_000001_p"
    elif change == "no_key":
        agent._turn_cut_key = None
    elif change == "no_db":
        agent._session_db = None
    elif change == "db_raises":
        agent._session_db.get_messages_as_conversation = lambda _sid: (_ for _ in ()).throw(OSError("locked"))
    else:
        real = agent._session_db.get_messages_as_conversation

        def read(sid):
            agent.context_compressor.compression_count += 1   # the parent compacts while the rows are read
            return real(sid)

        agent._session_db.get_messages_as_conversation = read
    assert fork.stored_request_prefix(agent) == (None, why)


def test_turn_start_stamps_the_cut_key():
    parent = _warm_parent()
    try:
        assert parent._turn_cut_key == (parent.session_id, parent.context_compressor.compression_count)
    finally:
        parent.close()


def test_overlay_keeps_a_busy_cut_and_never_recuts_it():
    """apply_fork_overlay ran main's finished-turn rule over every view (probe: a 5-row view became 2)."""
    parent = _warm_parent()
    completed = list(parent._session_messages)
    in_flight = [dict(U), dict(A1), dict(T1)]
    parent._session_db = _StoredRows(completed + in_flight + [dict(A2)])
    parent._turn_cut_key = fork.turn_cut_key(parent)
    view, why = ah._busy_fork_parent(parent)
    assert why == "ok" and fork.fork_prefix_messages(view._session_messages) == completed   # main's rule would cut
    child = _wake_build(view)
    try:
        assert child._inherit_route == "fork"
        assert child._fork_history == completed + in_flight
        req = _child_first_request(child)
        body = json.dumps(req["messages"], default=str)
        assert "IN_FLIGHT roll the canary" in body and "step 1 ok" in body
    finally:
        child.close()
        parent.close()


def test_idle_parent_fork_is_mains_fork():
    """The idle path is unchanged: the agent itself is the parent, its prefix is main's finished-turn cut,
    and the stored rows are never read."""
    parent = _warm_parent()
    parent._session_db = _StoredRows([])
    parent._session_db.get_messages_as_conversation = lambda _sid: pytest.fail("an idle fork read the stored rows")
    child = _build(parent)
    try:
        assert child._inherit_mode == "fork" and not hasattr(parent, "_fork_prefix_cut")
        assert child._fork_history == fork.fork_prefix_messages(parent._session_messages) == parent._session_messages
        frame, history = fork.fork_run_inputs(child, "verify the canary")
        assert history == parent._session_messages
        req = _child_first_request(child)
        _, parent_next = _run(parent, "and the next thing", parent._session_messages)
        assert _prefix_digest(req) == _prefix_digest(parent_next[0])
    finally:
        child.close()
        parent.close()
