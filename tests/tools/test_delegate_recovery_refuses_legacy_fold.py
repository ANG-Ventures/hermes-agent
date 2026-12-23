"""t_cbd87e59 r3 item 3: a record written before the fold route was removed is not replayed in any form.

A recovery record written before the change stores the fold (main's
``_fold_conversation_history_to_context`` output) as the child's materialized prefill, or names the
removed mode. Its replay builds no child and chooses no route: it ends as a failed delegation with one
line to its parent. A replayed fork request is a fork or a refusal, never a fresh child.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.subagents import spawn as dt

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
    captured, calls = [], []
    monkeypatch.setattr("run_agent.AIAgent", lambda **kw: captured.append(kw))
    real = dt.delegate_task
    monkeypatch.setattr(dt, "delegate_task", lambda **kw: calls.append(kw) or real(**kw))
    monkeypatch.setattr("agent.subagents.config._load_config", lambda: {"model": "parent"})
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kw: {
        "provider": "openrouter", "api_key": "k", "base_url": "http://parent", "api_mode": "chat_completions"})
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", lambda provider, **kw: {
        "provider": provider, "api_key": "k", "base_url": "http://" + provider, "api_mode": "chat_completions"})
    route = {"source": "parent", "provider": "openrouter", "model": "parent", "api_mode": "chat_completions",
             "fallback_chain": [], "request_overrides": {}}
    record = {"source": {"kind": "single", "tasks": [{**task, "goal": "finish the note", "context": "brief",
                                                     "route_source": "live-parent", "parent_route": route}]},
              "execution": {"model": "parent", "provider": "openrouter", "fallback_chain": [],
                            "credential_ref": {"source": "provider", "provider": "openrouter"}},
              "route": {}}
    return dt.build_recovered_delegation_runner(record, None, _parent())(), captured, calls


@pytest.mark.parametrize("old_shape", [
    {"inherit_mode": "summary", "inherit_context": True, "materialized_prefill_messages": [MAIN_FOLD]},
    {"inherit_context": True, "materialized_prefill_messages": [MAIN_FOLD]},   # inherit_context alone folded on main
    {"inherit_mode": "summary", "inherit_context": True},                      # the removed mode, no stored fold
])
def test_legacy_record_is_not_replayed_and_fails_with_one_line(monkeypatch, old_shape):
    result, captured, calls = _replay(monkeypatch, old_shape)
    assert result == {"error": "interrupted by the upgrade that removed history folds; dispatch it again"}
    assert captured == [] and calls == []   # no child built, no route chosen
    assert PARENT_SECRET not in json.dumps(result)


def test_replayed_fork_record_is_refused_never_run_fresh(monkeypatch):
    """A fork record written after the change replays as a fork request: the reconstructed parent cannot
    fork, so it is refused with one line; its stored prefill is never run as a fresh child."""
    own = [{"role": "user", "content": "parent's own boot prefill"}]
    result, captured, _calls = _replay(monkeypatch, {"inherit_mode": "fork", "materialized_prefill_messages": own})
    assert result["error"].startswith("fork refused: ") and "\n" not in result["error"]
    assert captured == []


def test_top_level_removed_mode_is_refused_even_when_every_task_overrides_it(monkeypatch):
    """r1 C (F85 finding 4): the removed mode is refused wherever it is passed."""
    constructed = []
    monkeypatch.setattr("run_agent.AIAgent", lambda **kw: constructed.append(kw))
    out = json.loads(dt.delegate_task(tasks=[{"goal": "g", "inherit_mode": "fork"}],
                                      inherit_mode="summ" + "ary", parent_agent=_parent()))
    assert "'fork'" in out.get("error", "") and "goal/context" in out["error"], out
    assert constructed == []
