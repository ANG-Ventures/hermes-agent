"""The marks that keep a shared turn from a memory provider (session_rules/shared_turns.py) must be in the store: the gateway
reads the history from there for every turn. Real agent loop, flush, compaction and store; only the model is faked."""

import json
from unittest.mock import MagicMock

import pytest

from agent.interrupt_control import steer_senders
from agent.memory_manager import MemoryManager
from gateway.run import _build_gateway_agent_history
from gateway.run_turn import bound_model_input_without_hygiene
from session_rules.shared_turns import mark_shared, shared_mark, without_shared_turns
from session_rules.turns import _SUMMARY_END_MARKER
from tests.agent.test_micro_compaction import _compressor
from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db, _make_agent, _mock_response, _mock_tool_call)
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import conversation
from tests.gateway.test_capture_off_excluded_turns import _Keeps
from tests.run_agent.test_steer_persist_cross_turn_prefix import _run_turn
from hermes_cli.partial_compress import rejoin_compressed_head_and_tail, split_history_for_partial_compress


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

    def turn(text, correction=None, how="steer", before_correction=lambda agent: None):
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
        steer = agent.steer
        agent.steer = lambda words: (before_correction(agent), steer(words))[1]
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


def test_a_correction_after_a_compaction_marks_the_copy_the_compaction_stored(chat):
    """The dict the turn was staged with is no longer the row: neither the list nor the store has it."""
    def compacted(agent):
        messages = agent._session_messages
        messages[:] = [{k: v for k, v in row.items() if k not in ("_row_id", "_db_persisted_row_id")} for row in messages]
    chat("ALPHA")
    chat("BRAVO", correction="CHARLIE", before_correction=compacted)
    chat("DELTA")
    text = chat.provider.transcripts[-1]
    assert [word in text for word in ("re ALPHA", "found DELTA", "BRAVO", "CHARLIE")] == [True, True, False, False]


@pytest.mark.parametrize("in_place", [True, False])
def test_a_correction_after_a_summary_took_the_opener_marks_the_stored_summary(chat, in_place):
    """The summary has the assistant's role, so no user row holds the turn's opener any more. The rows the turn wrote
    between the compaction and the correction go with it."""
    seen = []

    def compacted(agent):
        engine = agent.context_compressor = MagicMock(
            compression_count=1, last_prompt_tokens=0, last_completion_tokens=0, _last_summary_error=None,
            _last_compress_aborted=False, _last_aux_model_failure_model=None, _last_aux_model_failure_error=None)
        engine.compress.side_effect = lambda messages, *a, **k: [
            {"role": "user", "content": "ALPHA"},
            {"role": "assistant", "content": "SUMMARY of BRAVO", "_compressed_summary": True},
            {"role": "user", "content": "go on"}, *messages[-1:]]
        agent._compression_feasibility_checked, agent.compression_in_place = True, in_place
        messages = agent._session_messages
        messages[:] = agent._compress_context(messages, "", approx_tokens=100, force=True)[0]
        seen.append(agent)
    chat("ALPHA")
    chat("BRAVO", correction="CHARLIE", before_correction=compacted)
    [agent] = seen
    assert (agent.session_id == "s") is in_place
    rows = [row for row in conversation(agent._session_db, agent.session_id) if row["role"] != "system"]
    assert [word in str(rows) for word in ("SUMMARY", "go on", "found BRAVO", "CHARLIE", "re BRAVO")] == [True] * 5
    assert _private(rows) == ["ALPHA"]
    if in_place:   # the next turn loads this session
        chat("DELTA")
        assert [word in chat.provider.transcripts[-1] for word in ("ALPHA", "found DELTA", "SUMMARY", "BRAVO")] == [
            True, True, False, False]


@pytest.mark.parametrize("role", ["assistant", "user"])
@pytest.mark.parametrize("restated", [True, False])
def test_a_correction_after_a_restated_opener_marks_the_summary_before_it_too(chat, role, restated):
    """The compressor restates the unfinished request behind its summary, under the request's own uid. An opener that was
    not restated is in no summary: the one before it is about earlier turns."""
    def compacted(agent):
        messages = agent._session_messages
        opener = next(row for row in messages if row["content"] == "BRAVO")
        engine = agent.context_compressor = MagicMock(
            compression_count=1, last_prompt_tokens=0, last_completion_tokens=0, _last_summary_error=None,
            _last_compress_aborted=False, _last_aux_model_failure_model=None, _last_aux_model_failure_error=None)
        summary = {"role": role, "content": f"SUMMARY of {'BRAVO' if restated else 'ALPHA'}\n\n{_SUMMARY_END_MARKER}",
                   "_compressed_summary": True}
        tail = [{"role": "assistant", "content": "kept"}] if role == "user" else []

        def compress(rows, *_a, **_k):
            if not restated:
                return [summary, *tail, *rows[rows.index(opener):]]
            head = [{"role": "user", "content": "ALPHA"}] if role == "assistant" else []
            return _compressor("")._reappend_inflight_user_task([*head, summary, *tail], opener)
        engine.compress.side_effect = compress
        agent._compression_feasibility_checked, agent.compression_in_place = True, True
        messages[:] = agent._compress_context(messages, "", approx_tokens=100, force=True)[0]
        assert any("BRAVO" in str(row["content"]) and row["role"] == "user" and not row.get("_compressed_summary")
                   for row in messages)
    chat("ALPHA")
    chat("BRAVO", correction="CHARLIE", before_correction=compacted)
    chat("DELTA")
    text = chat.provider.transcripts[-1]
    assert [word in text for word in ("found DELTA", "SUMMARY", "BRAVO", "CHARLIE")] == [True, not restated, False, False]


@pytest.mark.parametrize("opener_is", ["summarized", "restated", "rewritten"])
@pytest.mark.parametrize("corrected, first_write_fails", [(True, False), (True, True), (False, False)])
def test_a_correction_reaches_the_tool_round_a_compaction_kept(chat, monkeypatch, opener_is, corrected, first_write_fails):
    """Behind an earlier shared turn the compaction says "private" on the first row it kept as it was. When that row is of
    the running turn, a mark on the summary or the opener before it ends there."""
    seen = []

    def compacted(agent):
        messages = agent._session_messages
        opener = next(row for row in messages if row["content"] == "BRAVO")
        engine = agent.context_compressor = MagicMock(
            compression_count=1, last_prompt_tokens=0, last_completion_tokens=0, _last_summary_error=None,
            _last_compress_aborted=False, _last_aux_model_failure_model=None, _last_aux_model_failure_error=None)

        def compress(rows, *_a, **_k):
            tail = rows[rows.index(opener) + 1:]
            if opener_is == "rewritten":
                return [{**opener, "content": "SUMMARY, then BRAVO"}, *tail]
            kept = [{"role": "user", "content": "ZERO"},
                    {"role": "assistant", "content": f"SUMMARY of BRAVO\n\n{_SUMMARY_END_MARKER}", "_compressed_summary": True}, *tail]
            return kept if opener_is == "summarized" else _compressor("")._reappend_inflight_user_task(kept, opener)
        engine.compress.side_effect = compress
        agent._compression_feasibility_checked, agent.compression_in_place = True, True
        messages[:] = agent._compress_context(messages, "", approx_tokens=100, force=True)[0]
        seen.extend(shared_mark(row) for row in messages if row.get("tool_calls"))
        if first_write_fails:
            from agent import session_persistence
            merge, tried = session_persistence._merge_row_metadata, set()

            def fails_once(agent_, row_id, patch):
                if "shared_turn" in patch and row_id not in tried:
                    tried.add(row_id)
                    return False
                return merge(agent_, row_id, patch)
            monkeypatch.setattr(session_persistence, "_merge_row_metadata", fails_once)
    chat("ALPHA", correction="CHARLIE")
    chat("BRAVO", correction="ECHO" if corrected else None, before_correction=compacted)
    kept = _private([row for row in chat.history() if row["role"] != "system"])   # a later load may hide a wrong mark
    chat("DELTA")
    text = chat.provider.transcripts[-1]
    if corrected:
        assert kept == []
        assert seen == [False]   # the layout this is about
    assert [word in text for word in ("found DELTA", "found BRAVO", "c-BRAVO", "ECHO", "SUMMARY", "ALPHA")] == [
        True, not corrected, not corrected, False, False, False]


def test_a_turn_nobody_corrects_stores_no_mark(chat):
    chat("ALPHA")
    chat("DELTA")
    assert "shared_turn" not in json.dumps(chat.history())


def test_by_default_a_corrected_turn_stores_no_mark(chat, monkeypatch):
    """Capture is on unless the config says otherwise: neither the store nor the provider sees the key."""
    from tools.session_search_tool import group_memory_capture
    monkeypatch.setattr("agent.memory_manager.group_memory_capture", group_memory_capture)
    chat("ALPHA")
    chat("BRAVO", correction="CHARLIE")
    chat("DELTA")
    assert "shared_turn" not in json.dumps(chat.history()) + "".join(chat.provider.transcripts)
    assert "CHARLIE" in chat.provider.transcripts[-1]


def test_a_mark_outlives_the_clean_up_of_the_row_that_has_it():
    note = {"role": "user", "content": ""}
    mark_shared(note)
    history, _ = _build_gateway_agent_history([note, {"role": "assistant", "content": "BRAVO"}])
    assert [row["content"] for row in history] == ["BRAVO"] and without_shared_turns(history) == []


def _stretch(*turns):
    """One exchange per turn, marked as ``open_turn`` marks them: only where the answer changes."""
    rows, before = [], False
    for n, shared in enumerate(turns):
        row = {"role": "user", "content": f"ask {n}"}
        if shared != before:
            mark_shared(row, shared)
        rows, before = [*rows, row, {"role": "assistant", "content": f"reply {n}"}], shared
    return rows


def _private(rows):
    return [row["content"] for row in without_shared_turns(rows)]


def test_the_history_cap_keeps_what_a_dropped_row_said():
    capped = bound_model_input_without_hygiene(_stretch(True, True, False), 4)
    assert [row["content"] for row in capped] == ["ask 1", "reply 1", "ask 2", "reply 2"]
    assert _private(capped) == ["ask 2", "reply 2"]


@pytest.mark.parametrize("turns, kept", [
    ((False, False, True), []), ((True, True, True), []), ((True, True, False), ["ask 2", "reply 2"]),
    ((True, False, False), ["ask 2", "reply 2"]),   # the tail starts inside the private stretch: no row of it says so
    ((False, False, False), ["ask 2", "reply 2"])])
def test_a_kept_tail_is_as_shared_as_it_was(turns, kept):
    """``/compress here 1``, behind a head that ends on the other side and behind one it is folded into."""
    head, tail = split_history_for_partial_compress(_stretch(*turns), 1)
    summary = {"role": "assistant", "content": "summary"}
    if any(turns[:2]):
        mark_shared(summary)
    assert [text for text in _private(rejoin_compressed_head_and_tail([summary], tail)) if text != "summary"] == kept
    folded = rejoin_compressed_head_and_tail([{**summary, "role": "user"}], tail)
    assert len(folded) == 2
    if any(turns):   # only the folded row holds words of both sides
        assert _private(folded) == kept[1:]
    else:
        assert _private(folded) == ["summary\n\nask 2", "reply 2"]


def test_a_fold_into_a_shared_summary_costs_no_later_private_turn():
    _head, tail = split_history_for_partial_compress(_stretch(True, False, False), 2)
    summary = {"role": "user", "content": "summary"}
    mark_shared(summary)
    assert _private(rejoin_compressed_head_and_tail([summary], tail)) == ["reply 1", "ask 2", "reply 2"]


@pytest.mark.parametrize("in_place", [True, False])
def test_compress_marks_what_is_left_of_the_shared_turns(tmp_path, in_place):
    """``/compress`` (AIAgent._compress_context): the summary takes the row that said it for the shared rows it keeps."""
    from persistence.conversation.messages import NewMessage
    agent = _make_agent()
    db = _attach_real_session_db(agent, tmp_path / "state.db", "s")
    db.messages.append_batch("s", [NewMessage.from_live(row) for row in _stretch(True, True, True, False)])
    engine = agent.context_compressor = MagicMock(
        compression_count=1, last_prompt_tokens=0, last_completion_tokens=0, _last_summary_error=None,
        _last_compress_aborted=False, _last_aux_model_failure_model=None, _last_aux_model_failure_error=None)
    engine.compress.side_effect = lambda messages, *a, **k: [
        {"role": "user", "content": "SUMMARY of ask 0"}, {"role": "assistant", "content": "ok"},
        *({key: value for key, value in row.items() if not key.startswith("_")} for row in messages[2:])]
    agent._compression_feasibility_checked, agent.compression_in_place = True, in_place
    returned, _prompt = agent._compress_context(conversation(db, "s"), "", approx_tokens=100, force=True)
    assert engine.compress.called
    for rows in (returned, conversation(db, agent.session_id)):
        assert any("SUMMARY" in str(row["content"]) for row in rows) and any(row["content"] == "ask 1" for row in rows)
        assert _private([row for row in rows if row["role"] != "system"]) == ["ask 3", "reply 3"]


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
