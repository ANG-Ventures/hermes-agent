"""The marks that keep a shared turn from a memory provider (session_rules/shared_turns.py) must be in the store: the gateway
reads the history from there for every turn. Real agent loop, flush, compaction and store; only the model is faked."""

import json

import pytest

from agent.interrupt_control import steer_senders
from agent.memory_manager import MemoryManager
from gateway.run import _build_gateway_agent_history
from session_rules.shared_turns import mark_shared, shared_mark, without_shared_turns
from tests.agent.test_micro_compaction import _compressor
from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db, _make_agent, _mock_response, _mock_tool_call)
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import conversation
from tests.gateway.test_capture_off_excluded_turns import _Keeps
from tests.run_agent.test_steer_persist_cross_turn_prefix import _run_turn


@pytest.fixture
def chat(monkeypatch, tmp_path):
    """``turn(text, correction=, how=)`` runs a turn of one tool call on an agent of its own that loads the history from the
    store; *correction* comes from a chat nobody could count."""
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", lambda: False)
    provider, manager = _Keeps(), MemoryManager()
    manager.add_provider(provider)
    manager.initialize_all("s", platform="matrix", chat_type="dm")
    stores = []

    def history():
        return _build_gateway_agent_history(conversation(stores[-1], "s"))[0] if stores else []

    def turn(text, correction=None, how="steer"):
        agent, before = _make_agent(), history()
        agent.valid_tool_names = {*agent.valid_tool_names, "web_search"}
        stores.append(_attach_real_session_db(agent, tmp_path / "state.db", "s"))
        agent._memory_manager = manager
        if how != "steer":   # Codex takes the text itself: no row of the transcript holds it
            def native(_agent, _name):
                def request_steer(_text):
                    if how == "codex, no answer":
                        raise TimeoutError
                    return True
                return request_steer
            monkeypatch.setattr("agent.interrupt_control._ic_codex_method", native)
            agent.steer = agent.redirect
        with steer_senders(None, shared=bool(correction)):
            _run_turn(agent, text, before, [
                _mock_response(content="", finish_reason="tool_calls", tool_calls=[_mock_tool_call(call_id=f"c-{text}")]),
                _mock_response(content=f"re {text}")], steer=correction, output=f"found {text}")
        assert manager.flush_pending(timeout=10)
    turn.history, turn.provider, turn.manager = history, provider, manager
    return turn


@pytest.mark.parametrize("how", ["steer", "codex", "codex, no answer"])
def test_a_corrected_turn_is_left_out_whole_by_every_later_hand_off(chat, how):
    chat("ALPHA")
    chat("BRAVO", correction="CHARLIE", how=how)
    chat("DELTA")
    assert chat.provider.turns == ["ALPHA", "DELTA"]
    chat.manager.on_session_end(chat.history())
    chat.manager.on_pre_compress(chat.history())
    for text in (chat.provider.transcripts[-1], chat.provider.ends[0], chat.provider.compactions[0]):
        assert [word in text for word in ("re ALPHA", "found DELTA", "BRAVO", "CHARLIE")] == [True, True, False, False]


def test_a_turn_nobody_corrects_stores_no_mark(chat):
    chat("ALPHA")
    chat("DELTA")
    assert "shared_turn" not in json.dumps(chat.history())


def test_a_mark_outlives_the_clean_up_of_the_row_that_has_it():
    note = {"role": "user", "content": ""}
    mark_shared(note)
    history, _ = _build_gateway_agent_history([note, {"role": "assistant", "content": "BRAVO"}])
    assert [row["content"] for row in history] == ["BRAVO"] and without_shared_turns(history) == []


def test_a_micro_compaction_stores_the_marks_it_moves(tmp_path):
    from persistence.conversation.messages import NewMessage
    from tests.agent.test_micro_compaction import _resume
    from tests.fixtures.storage_seed import seed_session
    from tests.gateway.fixtures.storage_handles import storage_handle
    db, compressor = storage_handle(tmp_path), _compressor("SUMMARY")
    seed_session(db, "s", "cli")
    compressor._session_db = compressor._persistence = db
    compressor._session_id = "s"
    rows = [{"role": "user", "content": "start"}, {"role": "assistant", "content": "ready"}]
    for n in range(7):
        rows += [{"role": "user", "content": f"ask {n}"}, {"role": "assistant", "content": f"reply {n}"}]
    mark_shared(rows[6])          # ask 2 .. reply 3 are shared; before and after it is a chat of one person
    mark_shared(rows[10], False)
    db.messages.append_batch("s", [NewMessage.from_live(row) for row in rows])
    for _pass in range(3):
        compressor._micro_compact(_resume(db)[0])
    stored = conversation(db, "s")
    said = [row["content"] for row in without_shared_turns(stored)]
    assert any("SUMMARY" in str(row["content"]) for row in stored)
    assert not any("SUMMARY" in str(text) or text in ("ask 2", "reply 2", "ask 3", "reply 3") for text in said)
    assert "reply 6" in said and any(shared_mark(row) for row in stored)
    # a carried row whose mark alone changed is the same row: search must not show its original beside it
    kept = {row["content"] for row in stored}
    with raw_holder(db)._read_ctx() as conn:
        archived = [r[0] for r in conn.execute("SELECT content FROM messages WHERE compacted = 1")]
    assert not kept & set(archived)
