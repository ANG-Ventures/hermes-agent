"""t_cbd87e59 r1 invariant A: no child ever receives a flattened copy of a parent's history, on replay too.

A recovery record written before the fold route was deleted stores the fold (main's
``_fold_conversation_history_to_context`` output) as the child's materialized prefill. Replaying it
must DROP that fold and run the child fresh (route ``none``); a stored fork prefill replays as is.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tools import delegate_tool as dt

PARENT_SECRET = "PARENT-HISTORY-7f3a: the deploy key lives in vault slot 9"
# Exactly the message main's builder (bc6f607332 _fold_conversation_history_to_context) wrote.
MAIN_FOLD = {"role": "user", "content": (
    "=== INHERITED CONTEXT FROM PARENT SESSION (read-only background; treat as established facts already "
    "gathered this session, not your own prior actions) ===\n\n"
    f"User: {PARENT_SECRET}\nAssistant: noted\n\n=== END INHERITED CONTEXT ===")}


def _parent():
    return SimpleNamespace(model="parent", provider="openrouter", api_mode="chat_completions",
        base_url="http://parent", api_key="test", client=None, _client_kwargs={}, _fallback_chain=[],
        request_overrides={}, _session_db=None, _delegate_depth=0, _active_children=[],
        _active_children_lock=threading.Lock(), session_id="recovery-parent", platform="cli",
        enabled_toolsets=[], disabled_toolsets=[], prefill_messages=None)


def _replay(monkeypatch, task):
    captured, children = [], []

    def construct(**kw):
        captured.append(kw)
        child = MagicMock()
        child.run_conversation.return_value = {"final_response": "done", "completed": True, "api_calls": 1}
        child.get_activity_summary.return_value = {"api_call_count": 1}
        children.append(child)
        return child

    monkeypatch.setattr("run_agent.AIAgent", construct)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kw: {
        "provider": "openrouter", "api_key": "k", "base_url": "http://parent", "api_mode": "chat_completions"})
    monkeypatch.setattr(dt, "_load_config", lambda: {"model": "parent"})
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", lambda provider, **kw: {
        "provider": provider, "api_key": "k", "base_url": "http://" + provider, "api_mode": "chat_completions"})
    route = {"source": "parent", "provider": "openrouter", "model": "parent", "api_mode": "chat_completions",
             "fallback_chain": [], "request_overrides": {}}
    record = {"source": {"kind": "single", "tasks": [{**task, "goal": "finish the note", "context": "brief",
                                                     "route_source": "live-parent", "parent_route": route}]},
              "execution": {"model": "parent", "provider": "openrouter", "fallback_chain": [],
                            "credential_ref": {"source": "provider", "provider": "openrouter"}},
              "route": {}}
    result = dt.build_recovered_delegation_runner(record, None, _parent())()
    assert not result.get("error"), result
    assert len(captured) == 1
    return captured[0], children[0]


@pytest.mark.parametrize("old_shape", [
    {"inherit_mode": "summary", "inherit_context": True},   # the removed mode, named
    {"inherit_context": True},                              # inherit_context alone meant the fold on main
])
def test_legacy_fold_record_replays_fresh_with_no_parent_text(monkeypatch, old_shape):
    kw, child = _replay(monkeypatch, {**old_shape, "materialized_prefill_messages": [MAIN_FOLD]})
    sent = json.dumps({"prefill": kw.get("prefill_messages"), "system": kw.get("ephemeral_system_prompt"),
                       "run": [repr(c) for c in child.run_conversation.call_args_list]}, default=str)
    assert PARENT_SECRET not in sent
    assert "INHERITED CONTEXT" not in sent
    assert child._inherit_route == "none"


def test_stored_fork_prefill_replays_unchanged(monkeypatch):
    own = [{"role": "user", "content": "parent's own boot prefill"}]
    kw, child = _replay(monkeypatch, {"inherit_mode": "fork", "materialized_prefill_messages": own})
    assert kw.get("prefill_messages") == own


def test_top_level_removed_mode_is_refused_even_when_every_task_overrides_it(monkeypatch):
    """r1 C (F85 finding 4): the removed mode is refused wherever it is passed."""
    constructed = []
    monkeypatch.setattr("run_agent.AIAgent", lambda **kw: constructed.append(kw))
    out = json.loads(dt.delegate_task(tasks=[{"goal": "g", "inherit_mode": "fork"}],
                                      inherit_mode="summ" + "ary", parent_agent=_parent()))
    assert "'fork'" in out.get("error", "") and "goal/context" in out["error"], out
    assert constructed == []



@pytest.mark.parametrize("old_shape", [
    {"inherit_mode": "summary", "inherit_context": True},
    {"inherit_context": True},
])
def test_legacy_fold_replay_keeps_the_parent_route(monkeypatch, old_shape):
    """Prism 85eb817a48b0: dropping the fold must not drop the route. A record older than per-task
    ``parent_route`` and ``credential_ref.inherited_route`` still replays on the restored parent's route
    and routing filters (allowlist, data_collection deny), not as an explicit provider pin."""
    captured = []

    def construct(**kw):
        captured.append(kw)
        child = MagicMock()
        child.run_conversation.return_value = {"final_response": "done", "completed": True, "api_calls": 1}
        child.get_activity_summary.return_value = {"api_call_count": 1}
        return child

    monkeypatch.setattr("run_agent.AIAgent", construct)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kw: {
        "provider": "openrouter", "api_key": "k", "base_url": "http://pinned", "api_mode": "chat_completions"})
    monkeypatch.setattr(dt, "_load_config", lambda: {"model": "parent"})
    parent = _parent()
    parent.providers_allowed = ["anthropic"]
    parent.provider_data_collection = "deny"
    record = {"source": {"kind": "single", "tasks": [{**old_shape, "goal": "finish the note", "context": "brief",
                                                     "materialized_prefill_messages": [MAIN_FOLD]}]},
              "execution": {"model": "parent", "provider": "openrouter", "fallback_chain": [],
                            "credential_ref": {"source": "provider", "provider": "openrouter"}},
              "route": {}}
    result = dt.build_recovered_delegation_runner(record, None, parent)()
    assert not result.get("error"), result
    assert len(captured) == 1
    kw = captured[0]
    assert kw.get("providers_allowed") == ["anthropic"]
    assert kw.get("provider_data_collection") == "deny"
    assert PARENT_SECRET not in json.dumps(kw.get("prefill_messages"), default=str)



@pytest.mark.parametrize("old_shape", [
    {"inherit_mode": "summary", "inherit_context": True},
    {"inherit_context": True},
])
def test_legacy_fold_replay_with_parent_route_snapshot_runs_on_the_snapshot(monkeypatch, old_shape):
    """r2 invariant: a legacy record with a task ``parent_route`` snapshot replays on that snapshot
    (provider, model, routing filters), exactly as main's replay did; only the fold is not sent."""
    captured = []

    def construct(**kw):
        captured.append(kw)
        child = MagicMock()
        child.run_conversation.return_value = {"final_response": "done", "completed": True, "api_calls": 1}
        child.get_activity_summary.return_value = {"api_call_count": 1}
        return child

    monkeypatch.setattr("run_agent.AIAgent", construct)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kw: {
        "provider": "openrouter", "api_key": "k", "base_url": "http://pinned", "api_mode": "chat_completions"})
    monkeypatch.setattr(dt, "_load_config", lambda: {"model": "parent"})
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", lambda provider, **kw: {
        "provider": provider, "api_key": "k", "base_url": "http://" + provider, "api_mode": "chat_completions"})
    snapshot = {"source": "parent", "provider": "snapprov", "model": "snap-model", "api_mode": "chat_completions",
                "fallback_chain": [], "request_overrides": {},
                "routing_filters": {"providers_allowed": ["anthropic"], "provider_data_collection": "deny"}}
    record = {"source": {"kind": "single", "tasks": [{**old_shape, "goal": "finish the note", "context": "brief",
                                                     "materialized_prefill_messages": [MAIN_FOLD],
                                                     "route_source": "live-parent", "parent_route": snapshot}]},
              "execution": {"model": "parent", "provider": "openrouter", "fallback_chain": [],
                            "credential_ref": {"source": "provider", "provider": "openrouter"}},
              "route": {}}
    result = dt.build_recovered_delegation_runner(record, None, _parent())()
    assert not result.get("error"), result
    assert len(captured) == 1
    kw = captured[0]
    assert kw.get("model") == "snap-model"
    assert kw.get("base_url") == "http://snapprov"
    assert kw.get("providers_allowed") == ["anthropic"]
    assert kw.get("provider_data_collection") == "deny"
    assert PARENT_SECRET not in json.dumps(kw.get("prefill_messages"), default=str)
