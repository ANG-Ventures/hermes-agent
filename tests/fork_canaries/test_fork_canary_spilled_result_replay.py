"""Fork canary: a tool result the turn budget spilled survives save, reload and re-send, twice, unchanged.

The fault of hermes-agent #1229 (t_b659ba64): the spilled result was swapped in memory and its row was not, so each
reload sent the full output again. The request grew past the context window and its cached prefix broke. The fork
stamped the sent bytes beside the row (``api_content``); since parity slice 3 the row itself is rewritten (upstream).

RED-PROVABLE: drop the ``sync_rewritten_tool_rows`` call in ``agent.tool_executor._finalize_tool_batch``.
"""

import json
import sqlite3

from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db,
    _make_agent,
    _mock_response,
    _mock_tool_call,
    _no_swallowed_tool_repersist_failure,  # noqa: F401 - autouse: a failed row write is only logged
)
from tests.run_agent.test_steer_persist_cross_turn_prefix import (
    BIG_OUTPUT,
    _reload,
    _run_turn,
    _turn_boundary_violations,
)
from tools.results import PERSISTED_OUTPUT_TAG

SESSION = "spill-canary"


def _tool_rows(db_path):
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT id, active, tool_call_id, content, api_content FROM messages "
                            "WHERE session_id = ? AND role = 'tool' ORDER BY id", (SESSION,)).fetchall()


def _fresh_agent(db_path):
    agent = _make_agent()  # a restarted gateway: nothing in memory, only the store
    _attach_real_session_db(agent, db_path, SESSION)
    return agent


def test_a_spilled_result_is_byte_stable_over_two_reloads(tmp_path):
    db_path = tmp_path / "state.db"
    call = _mock_tool_call(name="web_search", call_id="c1", arguments=json.dumps({"query": "a"}))
    _, sent = _run_turn(
        _fresh_agent(db_path), "look it up", [],
        [_mock_response(content="", finish_reason="tool_calls", tool_calls=[call]), _mock_response(content="DONE")],
        output=BIG_OUTPUT, turn_budget=1000)
    previous, rows = sent[-1], _tool_rows(db_path)
    [spilled] = [m["content"] for m in previous["messages"] if m["role"] == "tool"]
    assert PERSISTED_OUTPUT_TAG in spilled and BIG_OUTPUT not in spilled
    assert [(row[3], row[4]) for row in rows if row[1]] == [(spilled, None)]

    for question in ("second question", "third question"):
        _, sent = _run_turn(_fresh_agent(db_path), question, _reload(db_path, SESSION), [_mock_response(content="ok")])
        assert len(sent) == 1, "the request was refused and retried"
        messages = sent[0]["messages"]
        assert _turn_boundary_violations(previous, sent[0]) == []
        assert [m["content"] for m in messages if m["role"] == "tool"] == [spilled]
        # Only the last answer and the new question are added: every call keeps its one result, in place.
        assert [m["role"] for m in messages[len(previous["messages"]):]] == ["assistant", "user"]
        assert _tool_rows(db_path) == rows, "a reload rewrote or duplicated the stored row"
        previous = sent[0]


def test_a_row_the_earlier_release_stamped_still_replays_the_reference(tmp_path):
    """Stores hold rows with the full output in ``content`` and the sent reference in ``api_content``."""
    db_path = tmp_path / "state.db"
    call = {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
    seed = _fresh_agent(db_path)
    seed._flush_messages_to_session_db([
        {"role": "user", "content": "look it up"}, {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "name": "web_search", "content": BIG_OUTPUT},
        {"role": "assistant", "content": "DONE"}])
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("UPDATE messages SET api_content = 'reference' WHERE role = 'tool'").rowcount == 1
    rows = _tool_rows(db_path)
    for question in ("second question", "third question"):
        _, sent = _run_turn(_fresh_agent(db_path), question, _reload(db_path, SESSION), [_mock_response(content="ok")])
        assert [m["content"] for m in sent[0]["messages"] if m["role"] == "tool"] == ["reference"]
        assert _tool_rows(db_path) == rows
