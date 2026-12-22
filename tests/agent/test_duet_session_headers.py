"""claude-duet session headers (t_98d2b1cd): the duet shim keys one Duet room per conversation on x-hermes-session,
and after a compaction on x-hermes-session-parent (the session the child was compacted from), so the conversation
keeps its room. A fork that shares the parent's id (background review, /btw) never shares its key."""
import types

import pytest

from agent import conversation_compression as cc
from agent.chat_completion_helpers import _merge_pool_affinity_headers, _pool_affinity_headers
from hermes_state import SessionDB

SID = "20261221_101500_abc123"


def _agent(provider="claude-duet", session_id=SID, **kw):
    return types.SimpleNamespace(provider=provider, session_id=session_id, _delegate_depth=0, platform="cli", **kw)


def test_duet_gets_the_session_and_nothing_else():
    assert _pool_affinity_headers(_agent()) == {"x-hermes-session": SID}


def test_the_compaction_child_names_its_parent():
    a = _agent(session_id="child", _compaction_parent=("child", "parent"))
    assert _pool_affinity_headers(a) == {"x-hermes-session": "child", "x-hermes-session-parent": "parent"}


def test_a_later_session_never_names_the_old_parent():
    a = _agent(session_id="after-new", _compaction_parent=("child", "parent"))   # /new, or another session resumed
    assert _pool_affinity_headers(a) == {"x-hermes-session": "after-new"}


@pytest.mark.parametrize("attrs,tag", [
    ({"_bridge_route_suffix": "review", "_memory_write_origin": "background_review"}, "-review"),
    ({"_bridge_route_suffix": "fork-abc"}, "-fork-abc"),
    ({"_memory_write_origin": "side_question"}, "-side_question"),
])
def test_a_fork_sharing_the_id_has_its_own_key(attrs, tag):
    a = _agent(session_id="child", _compaction_parent=("child", "parent"), **attrs)
    assert _pool_affinity_headers(a) == {"x-hermes-session": "child" + tag, "x-hermes-session-parent": "parent" + tag}


def test_no_session_no_header():
    assert _pool_affinity_headers(_agent(session_id=None)) == {}


def test_other_providers_unchanged():
    assert "x-hermes-session-parent" not in _pool_affinity_headers(
        _agent("claude-apr", _compaction_parent=(SID, "parent")))
    assert _pool_affinity_headers(_agent("openai-codex")) == {}


def test_the_chat_completions_request_carries_it():
    kw = _merge_pool_affinity_headers(_agent(session_id="child", _compaction_parent=("child", "parent")),
                                      {"extra_headers": {"x-other": "1"}})
    assert kw["extra_headers"] == {"x-hermes-session": "child", "x-hermes-session-parent": "parent", "x-other": "1"}


def test_a_rotated_compaction_records_child_and_parent(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("parent", source="cli")
        db.append_message("parent", "user", "hello")
        agent = _agent(session_id="parent")
        agent.__dict__.update(
            _session_db=db, model="m", _session_init_model_config=None, working_directory=None, _memory_manager=None,
            context_compressor=types.SimpleNamespace(), _flush_messages_to_session_db=lambda *a, **k: None,
            _persist_user_message_idx=None, _session_messages=None, _gateway_session_key=None,
            _cached_system_prompt="sys")
        cc._publish_rotated_compaction(
            agent, [{"role": "user", "content": "hello"}], [{"role": "user", "content": "[handoff]"}],
            new_system_prompt="sys", lease=types.SimpleNamespace(holder=None, ttl=60.0, watermark=None),
            old_session_id="parent", compressed_user_turn_outcome="none")
        assert agent.session_id != "parent" and agent._compaction_parent == (agent.session_id, "parent")
        assert _pool_affinity_headers(agent) == {"x-hermes-session": agent.session_id,
                                                 "x-hermes-session-parent": "parent"}
    finally:
        db.close()
