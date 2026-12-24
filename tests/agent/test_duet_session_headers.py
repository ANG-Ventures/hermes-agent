"""claude-duet session headers (t_98d2b1cd): the duet shim keys one Duet room per conversation on x-hermes-session,
and after a compaction on x-hermes-session-parent (the session the child was compacted from), so the conversation
keeps its room. A fork that shares the parent's id (background review, /btw) never shares its key."""
import types

import pytest

from agent import conversation_compression as cc
from agent.chat_completion_helpers import _merge_pool_affinity_headers, _pool_affinity_headers
from hermes_state import SessionDB

SID = "20261221_101500_abc123"


SHIM = "http://127.0.0.1:18824/v1"


def _agent(provider="claude-duet", session_id=SID, base_url=SHIM, **kw):
    return types.SimpleNamespace(provider=provider, session_id=session_id, _delegate_depth=0, platform="cli",
                                 base_url=base_url, api_mode="chat_completions", **kw)


def test_duet_gets_the_session_and_nothing_else():
    assert _pool_affinity_headers(_agent()) == {"x-hermes-session": SID}


def test_a_turn_is_named_to_the_shim_and_to_nobody_else():   # t_249ff479
    turn = SID + ":task:0a1b2c3d"
    assert _pool_affinity_headers(_agent(_current_turn_id=turn)) == {"x-hermes-session": SID, "x-hermes-turn": turn}
    assert _pool_affinity_headers(_agent(_current_turn_id=turn, base_url="https://duet.example.com/v1")) == {}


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


def test_an_off_host_duet_endpoint_gets_no_session():
    """Prism 77854dd3e7c3: the ids ride only to a loopback shim."""
    assert _pool_affinity_headers(_agent(base_url="https://duet.example.com/v1",
                                         _compaction_parent=(SID, "parent"))) == {}


def test_a_custom_runtime_named_claude_duet_gets_it():
    a = _agent(provider="custom", requested_provider="claude-duet")
    assert _pool_affinity_headers(a) == {"x-hermes-session": SID}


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
            _session_db=db, persistence=db._store, model="m", _session_init_model_config=None, working_directory=None, _memory_manager=None,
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


def _rotated(db, parent="parent"):
    db.create_session(parent, source="cli")
    db.append_message(parent, "user", "hello")
    agent = _agent(session_id=parent)
    agent.__dict__.update(
        _session_db=db, persistence=db._store, model="m", _session_init_model_config=None, working_directory=None, _memory_manager=None,
        context_compressor=types.SimpleNamespace(), _flush_messages_to_session_db=lambda *a, **k: None,
        _persist_user_message_idx=None, _session_messages=None, _gateway_session_key=None,
        _cached_system_prompt="sys")
    cc._publish_rotated_compaction(
        agent, [{"role": "user", "content": "hello"}], [{"role": "user", "content": "[handoff]"}],
        new_system_prompt="sys", lease=types.SimpleNamespace(holder=None, ttl=60.0, watermark=None),
        old_session_id=parent, compressed_user_turn_outcome="none")
    return agent.session_id


def test_a_fresh_agent_on_a_compaction_child_finds_the_parent_in_the_store(tmp_path):
    """Prism 07f86da7ce7b: gateway /compress rotates on a temporary agent; the next turn's agent is a new one."""
    db = SessionDB(tmp_path / "state.db")
    try:
        child = _rotated(db)
        fresh = _agent(session_id=child, _session_db=db)
        assert _pool_affinity_headers(fresh) == {"x-hermes-session": child, "x-hermes-session-parent": "parent"}
        assert fresh._duet_parent_lookup == (child, "parent")   # read once per id
    finally:
        db.close()


def test_a_child_that_is_not_a_compaction_has_no_parent(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("p", source="cli")
        db.create_session("c", source="cli", parent_session_id="p")   # a fork or reset: the parent did not compact
        assert _pool_affinity_headers(_agent(session_id="c", _session_db=db)) == {"x-hermes-session": "c"}
    finally:
        db.close()
