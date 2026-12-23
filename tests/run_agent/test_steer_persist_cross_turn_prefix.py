"""Turn N+1 must replay turn N's history byte-identical after a session reload.

Live finding (card t_a17e2305, rig t_65de70fe, 2026-09-30): the blackbox
prefix guard logged a ``messages`` mutation at seq 0 of EVERY turn that
followed a tool turn, because the history the gateway reloads from state.db
differed from what the previous turn sent:

1. 18 bytes on every tool row (159->141, 155->137): the live tool message
   carries ``"name": "<tool>"`` (``make_tool_result_message``), the chat
   transport sends it, and the reloaded row came back without it.
2. A mid-turn /steer appended to an already-flushed tool row (448->137): the
   flush is append-only, so the steer marker never reached state.db. The
   steer vanished from history and the cached prefix broke. The fix stamps the
   sent bytes as the row's ``api_content`` sidecar.

#1555's cache-prefix test covers the within-turn invariant with the flush
patched out. These tests run the real flush against a real SessionDB, reload
the transcript the way the gateway does, and compare the last request of
turn N with the first request of turn N+1 using the blackbox comparator.
"""

import copy
import json

from agent.agent_runtime_helpers import _prepend_corruption_marker
from agent.context_compressor import ContextCompressor, _estimate_msg_budget_tokens, salvage_grown_transcript
from agent.model_metadata import estimate_messages_tokens_rough
from agent.prompt_builder import STEER_MARKER_OPEN
from agent.replay_cleanup import _INTERRUPTED_NOTICES
from agent.tool_dispatch_helpers import make_tool_result_message
from agent.tool_executor import _finalize_tool_batch
from plugins.blackbox.prefix_guard import compare, fingerprint_request
from tests.agent.test_tool_call_incremental_persistence import (
    SessionDB,
    _attach_real_session_db,
    _make_agent,
    _mock_response,
    _mock_tool_call,
    _no_swallowed_tool_repersist_failure,  # noqa: F401 - autouse here too
)
from tools.budget_config import BudgetConfig
from tools.tool_result_storage import PERSISTED_OUTPUT_TAG
from unittest.mock import patch

BIG_OUTPUT = "BIG-OUTPUT-LINE\n" * 400
STEER = "STEER-2B: in your final reply also include the word BANANA-2B."


def _reload(db_path, session_id):
    # Same call as gateway/session.py's live-replay transcript load.
    db = SessionDB(db_path=db_path)
    try:
        return db.get_messages_as_conversation(
            session_id, include_timestamp=True, repair_alternation=True
        )
    finally:
        db.close()


def _run_turn(agent, user_text, history, responses, *, steer=None, output='{"output": "ok"}', turn_budget=None):
    sent: list[dict] = []
    queue = list(responses)

    def _create(*args, **kwargs):
        sent.append(copy.deepcopy(kwargs))
        return queue.pop(0)

    agent.client.chat.completions.create.side_effect = _create

    def _execute(assistant_message, messages, effective_task_id, api_call_count=0):
        if steer:
            assert agent.steer(steer)
        for i, tc in enumerate(assistant_message.tool_calls):
            text = output if isinstance(output, str) else output[i]
            messages.append(make_tool_result_message(tc.function.name, text, tc.id))
            # The real sequential executor flushes each result as it lands,
            # BEFORE the end-of-batch output budget and steer delivery.
            agent._flush_messages_to_session_db(messages)
        if turn_budget is not None:
            _finalize_tool_batch(agent, messages, effective_task_id, len(assistant_message.tool_calls),
                                 BudgetConfig(turn_budget=turn_budget))
            return
        agent._apply_pending_steer_to_tool_results(messages, len(assistant_message.tool_calls))

    with (
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch.object(agent, "_execute_tool_calls", side_effect=_execute),
    ):
        result = agent.run_conversation(user_text, conversation_history=history)
    return result, sent


def _turn_boundary_violations(prev_request, next_request):
    prev_fp = fingerprint_request(prev_request)
    next_fp = fingerprint_request(next_request)
    return [v for v in compare(prev_fp, next_fp, turn_boundary=True) if v["segment"] == "messages"]


def _two_turns(tmp_path, *, steer=None, calls=(("web_search", "c1"),), **tool_kwargs):
    agent = _make_agent()
    agent.valid_tool_names = {*agent.valid_tool_names, *(name for name, _ in calls)}
    db_path = tmp_path / "state.db"
    session_id = "steer-cross-turn"
    _attach_real_session_db(agent, db_path, session_id)

    result_n, sent_n = _run_turn(
        agent,
        "run the command, then reply DONE",
        [],
        [
            _mock_response(content="", finish_reason="tool_calls", tool_calls=[
                # Distinct arguments: the loop drops repeated identical calls.
                _mock_tool_call(name=n, call_id=c, arguments=json.dumps({"command": c})) for n, c in calls]),
            _mock_response(content="DONE"),
        ],
        steer=steer,
        **tool_kwargs,
    )
    assert result_n["final_response"] == "DONE"

    history = _reload(db_path, session_id)
    _result, sent_n1 = _run_turn(agent, "next question", history, [_mock_response(content="ok")])
    return sent_n, sent_n1, history


def test_tool_turn_reload_replays_tool_rows_byte_identical(tmp_path):
    sent_n, sent_n1, _history = _two_turns(tmp_path, steer=None)
    assert _turn_boundary_violations(sent_n[-1], sent_n1[0]) == []


def test_steered_turn_reload_keeps_steer_and_prefix(tmp_path):
    sent_n, sent_n1, history = _two_turns(tmp_path, steer=STEER)

    # The steer reached the model in turn N as a standalone user row right
    # after the tool result (upstream #110979 delivery; the tool row is never
    # rewritten) ...
    msgs = sent_n[-1]["messages"]
    tool_idx = max(i for i, m in enumerate(msgs) if m.get("role") == "tool")
    assert msgs[tool_idx]["content"] == '{"output": "ok"}'
    steer_row = msgs[tool_idx + 1]
    assert steer_row["role"] == "user"
    assert STEER_MARKER_OPEN in steer_row["content"] and STEER in steer_row["content"]
    # ... is durable user intent in the reloaded history: the tool row is the
    # clean output and the steer is its own persisted user row ...
    tool_rows = [m for m in history if m.get("role") == "tool"]
    assert tool_rows[-1]["content"] == '{"output": "ok"}'
    assert any(m.get("role") == "user" and STEER in str(m.get("content")) for m in history)
    # ... and turn N+1 starts on the same cached prefix.
    assert _turn_boundary_violations(sent_n[-1], sent_n1[0]) == []


def test_budget_replaced_tool_result_reload_replays_what_was_sent(tmp_path):
    """The per-turn output budget swaps an already-flushed result for a spill reference. The reload must
    replay the reference the model saw, not the full output (t_b659ba64)."""
    sent_n, sent_n1, history = _two_turns(tmp_path, output=BIG_OUTPUT, turn_budget=1000)

    tool_sent = [m for m in sent_n[-1]["messages"] if m.get("role") == "tool"][-1]["content"]
    assert PERSISTED_OUTPUT_TAG in tool_sent and BIG_OUTPUT not in tool_sent
    tool_row = [m for m in history if m.get("role") == "tool"][-1]
    assert BIG_OUTPUT in tool_row["content"]  # the output as first written stays
    assert tool_row["api_content"] == tool_sent
    # The compaction estimators charge the reference that ships, not the stored output.
    as_sent = {k: v for k, v in {**tool_row, "content": tool_sent}.items() if k != "api_content"}
    assert estimate_messages_tokens_rough([tool_row]) == estimate_messages_tokens_rough([as_sent])
    assert _estimate_msg_budget_tokens(tool_row) == _estimate_msg_budget_tokens(as_sent)
    assert _turn_boundary_violations(sent_n[-1], sent_n1[0]) == []


def test_interrupted_command_notice_is_not_hidden_by_the_spill_sidecar(tmp_path):
    """Default budget, five ~42,000 character results, the last one interrupted: the budget spills it, and the
    marker is its last line, so the preview never shows it. The reload must send the UNKNOWN-effect notice."""
    outputs = [json.dumps({"output": "x" * 42_000, "exit_code": 0})] * 4
    outputs.append(json.dumps({"output": "y" * 42_500 + "\n[Command interrupted]", "exit_code": 130}))
    sent_n, sent_n1, history = _two_turns(
        tmp_path, calls=[("terminal", f"c{i}") for i in range(5)], output=outputs,
        turn_budget=BudgetConfig().turn_budget)

    def last_tool(messages):
        return [m for m in messages if m.get("role") == "tool"][-1]

    spilled = last_tool(sent_n[-1]["messages"])["content"]
    assert PERSISTED_OUTPUT_TAG in spilled and "[Command interrupted]" not in spilled
    assert last_tool(history)["api_content"] == spilled
    assert last_tool(sent_n1[0]["messages"])["content"] == _INTERRUPTED_NOTICES[0]


def test_every_replacement_of_a_flushed_tool_row_reaches_its_row_only(tmp_path):
    agent = _make_agent()
    db = _attach_real_session_db(agent, tmp_path / "state.db", "repersist")
    try:
        rows = [
            {"role": "user", "content": "same"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": c, "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
                for c in ("c1", "c2")]},
            make_tool_result_message("web_search", "same", "c1"),
            make_tool_result_message("web_search", "same", "c2"),
        ]
        agent._flush_messages_to_session_db(rows)
        for replacement in ("first", "second"):
            rows[3]["content"] = replacement
            agent._flush_messages_to_session_db(rows)
            stored = db.get_messages("repersist")
            assert [r["api_content"] for r in stored] == [None, None, None, replacement]
            assert [r["content"] for r in stored][2:] == ["same", "same"]

        user_id, _, _, tool_id = [r["id"] for r in stored]
        assert db.set_tool_row_api_content("repersist", user_id, "x") == 0  # not a tool row
        assert db.set_tool_row_api_content("other", tool_id, "x") == 0  # foreign session
        assert db.deactivate_message("repersist", tool_id) == 1
        assert db.set_tool_row_api_content("repersist", tool_id, "x") == 0  # archived
    finally:
        db.close()


def test_a_replacement_that_reaches_no_row_is_logged_once(tmp_path, caplog):
    agent = _make_agent()
    db = _attach_real_session_db(agent, tmp_path / "state.db", "norow")
    try:
        rows = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
            make_tool_result_message("web_search", "full output", "c1"),
        ]
        agent._flush_messages_to_session_db(rows)
        assert db.deactivate_message("norow", db.get_messages("norow")[-1]["id"]) == 1
        rows[2]["content"] = "spill reference"
        for _ in range(3):
            agent._flush_messages_to_session_db(rows)
        warned = [r for r in caplog.records if "matched no active row" in r.getMessage()]
        assert len(warned) == 1, "a lost sidecar must be visible, and only once"
    finally:
        db.close()
        caplog.clear()  # the autouse guard fails any other test that logs this


def test_compaction_rewrite_of_a_tool_row_is_not_hidden_by_its_sidecar():
    """Dedupe, demotion and salvage replace the body; a kept sidecar would replay instead of it."""
    def tool(call_id):
        return {"role": "tool", "tool_call_id": call_id, "content": BIG_OUTPUT, "api_content": f"reference {call_id}"}

    same = {"api_content": "same reference\n" * 40}
    rows = [{**tool("c1"), **same}, {**tool("c2"), **same}]
    assert ContextCompressor._dedupe_tool_results(rows) == 1
    assert "api_content" not in rows[0]
    assert rows[1] == {**tool("c2"), **same}  # not rewritten: still replays what was sent

    assert ContextCompressor._demote_tool_result_at(rows, 1, {"c2": ("web_search", "{}")}, 200)
    assert rows[1]["content"] != BIG_OUTPUT and "api_content" not in rows[1]

    source = [{"role": "user", "content": "go"}, *(tool(f"c{i}") for i in range(8))]
    salvaged = salvage_grown_transcript(source, source, budget=10**6)
    assert salvaged[1]["content"] != BIG_OUTPUT and "api_content" not in salvaged[1]
    assert salvaged[-1] == source[-1]


def test_dedupe_keeps_a_full_output_whose_newer_copy_replays_truncated():
    """Equal stored outputs, but the newer row replays a cut copy: the older one is the only full output sent."""
    full = {"role": "tool", "tool_call_id": "c1", "content": BIG_OUTPUT}
    cut = {**full, "tool_call_id": "c2", "api_content": BIG_OUTPUT[:1500] + "[truncated]"}
    rows = [dict(full), dict(cut)]
    assert ContextCompressor._dedupe_tool_results(rows) == 0
    assert rows == [full, cut]


def test_persisted_corruption_marker_clears_the_stored_sidecar(tmp_path):
    """The marker is saved with the repaired arguments, so no later reload makes it again."""
    agent = _make_agent()
    db = _attach_real_session_db(agent, tmp_path / "state.db", "marker")
    try:
        call = {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": '{"q": '}}
        rows = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [call]},
            make_tool_result_message("web_search", BIG_OUTPUT, "c1"),
        ]
        agent._flush_messages_to_session_db(rows)
        rows[2]["content"] = "reference"
        agent._flush_messages_to_session_db(rows)
        assert db.get_messages("marker")[2]["api_content"] == "reference"

        assert agent._sanitize_tool_call_arguments(rows) == 1
        marked = rows[2]["content"]
        assert marked != "reference" and marked.endswith("reference")
        agent._flush_messages_to_session_db(rows)
        stored = db.get_messages("marker")
        assert len(stored) == 3
        assert stored[2]["content"] == marked and stored[2]["api_content"] is None
    finally:
        db.close()


def test_corruption_marker_is_not_hidden_by_a_stale_tool_sidecar():
    row = {"role": "tool", "tool_call_id": "c1", "content": "full", "api_content": "reference"}
    _prepend_corruption_marker(row, "[marker]")
    assert row["content"].startswith("[marker]") and "api_content" not in row
