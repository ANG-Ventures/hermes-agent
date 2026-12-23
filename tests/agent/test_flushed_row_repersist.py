"""Changes to an already-flushed row reach the store through the storage interface (fork, t_a17e2305)."""

import pytest

from persistence_assembly import open_persistence, profile_scope
from tests.agent.test_identity_flush import SESSION_ID, _make_agent
from tests.fixtures.storage_read import transcript_rows


@pytest.fixture
def store(tmp_path):
    handle = open_persistence(profile_scope(home=tmp_path))
    yield handle
    handle.close()


def _turn():
    call = {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
    return [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "name": "web_search", "content": "result"},
    ]


def _rows(store):
    return [(r["role"], r["content"], r.get("finish_reason")) for r in transcript_rows(store, SESSION_ID)]


def test_text_appended_to_a_flushed_tool_result_is_stored_once(store):
    agent, messages = _make_agent(store), _turn()
    assert agent._flush_messages_to_session_db(messages) is True
    messages[2]["content"] += "\n\nnotice"
    agent._flush_messages_to_session_db(messages)
    agent._flush_messages_to_session_db(messages)
    assert [c for role, c, _ in _rows(store) if role == "tool"] == ["result\n\nnotice"]


def test_a_pruned_tool_result_leaves_the_stored_row_alone(store):
    agent, messages = _make_agent(store), _turn()
    agent._flush_messages_to_session_db(messages)
    messages[2]["content"] = "[pruned]"
    agent._flush_messages_to_session_db(messages)
    assert [c for role, c, _ in _rows(store) if role == "tool"] == ["result"]


def test_interrupt_close_stamped_after_the_flush_reaches_the_row(store):
    agent, messages = _make_agent(store), [{"role": "user", "content": "q"}, {"role": "assistant", "content": "part"}]
    agent._flush_messages_to_session_db(messages)
    messages[1]["finish_reason"] = "interrupt_close"
    agent._flush_messages_to_session_db(messages)
    assert _rows(store)[-1] == ("assistant", "part", "interrupt_close")


def test_a_superseded_turn_stores_only_its_interrupt_close_tail(store):
    agent, messages = _make_agent(store), _turn()
    agent._flush_messages_to_session_db(messages[:1])
    agent._persist_superseded = True
    messages.append({"role": "assistant", "content": "stopped", "finish_reason": "interrupt_close"})
    agent._flush_messages_to_session_db(messages)
    assert [(role, c) for role, c, _ in _rows(store)] == [("user", "q"), ("assistant", "stopped")]


def test_a_pending_user_rewrite_lands_on_its_row(store):
    from agent.message_metadata import PENDING_USER_CONTENT_REWRITE

    agent, messages = _make_agent(store), [{"role": "user", "content": "raw"}]
    agent._flush_messages_to_session_db(messages)
    messages[0]["content"] = "relabelled"
    messages[0][PENDING_USER_CONTENT_REWRITE] = (SESSION_ID, "relabelled")
    agent._flush_messages_to_session_db(messages)
    assert [(role, c) for role, c, _ in _rows(store)] == [("user", "relabelled")]
    assert PENDING_USER_CONTENT_REWRITE not in messages[0]
