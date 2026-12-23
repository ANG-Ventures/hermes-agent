"""t_fdefac57 (owner ruling 2026-12-23): a COLD wake child runs on the ``opus`` slot, a warm fork on its parent's model.

Cold = the owning chat has no live agent, so there is no prompt cache to reuse. Both cases go through
``resolve_parent`` and the real child builder; only the network and the credential reads are replaced.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway import kanban_boomerang_wake as ah
from tests.tools.test_boomerang_busy_parent_fork import _wake_build
from tests.tools.test_delegate_tool_fork_mode import _warm_parent
from tools.delegate_tool import _build_child_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

OPUS, FABLE = "claude-opus-5-6", "claude-fable-5-2"
SLOTS = {"opus": OPUS, "fable": FABLE, "mythos": "claude-mythos-5-2", "sol": "gpt-6.2-sol", "astra": "gpt-6.3-astra"}
CATALOG = {"claude-alr": (OPUS, FABLE), "claude-btpr": (OPUS, FABLE), "fable-only": (FABLE,), "cpa": ("gpt-6.2-sol",)}
# The root config's shape: Fable rungs first, then Opus, then Sol; plus the flagships that must never serve a cold wake.
CHAIN = [{"provider": "claude-dtlr", "model": "fable"}, {"provider": "claude-btpr", "model": "fable"},
         {"provider": "claude-alr", "model": "opus"}, {"provider": "claude-dtlr", "model": "opus"},
         {"provider": "cpa", "model": "astra"}, {"provider": "cpa", "model": "sol"}]
HOME = SimpleNamespace(session_key="k1", session_id="20261223_000000_parent", origin=None)


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    from gateway import kanban_owner_wake as owner
    from hermes_cli import model_registry, model_switch

    monkeypatch.setattr(model_registry, "slot_view", lambda: dict(SLOTS))
    monkeypatch.setattr(model_registry, "catalog_for", lambda p, **_k: CATALOG.get(p, ()))
    monkeypatch.setattr(model_switch, "_load_direct_aliases", lambda *_a: (
        {"opus": model_switch.DirectAlias(model="opus", provider="claude-alr", base_url="")}, True))
    monkeypatch.setattr(owner, "resolve_owner", lambda *_a, **_k: HOME)


def _runtime(provider, **_kw):
    return {"provider": provider, "requested_provider": provider, "api_key": "synthetic",
            "base_url": f"http://localhost:1/{provider}", "api_mode": "anthropic_messages"}


def _runner(model=FABLE, provider="claude-btpr", live=None, chain=CHAIN):
    return SimpleNamespace(
        session_store=None, _running_agents={}, _agent_cache={"k1": (live, 0)} if live else {}, _agent_cache_lock=None,
        _resolve_session_agent_runtime=lambda **_kw: (model, _runtime(provider)),
        _refresh_fallback_model=lambda: [dict(r) for r in chain])


def _resolve(runner):
    return asyncio.run(ah.resolve_parent(runner, {"home_sid": HOME.session_id}, wait_s=0.0))


def _cold_child(runner):
    parent, mode = _resolve(runner)
    assert mode == ah.MODE_FRESH
    with patch("tools.delegate_tool._load_config", return_value={}):
        child = _build_child_agent(task_index=0, goal="read the card", context=ah.FRESH_BRIEF, toolsets=None, model=None,
                                   max_iterations=5, task_count=1, parent_agent=parent, inherit_parent_route=True)
    try:
        return child.provider, child.model, [(r["provider"], r["model"]) for r in child._fallback_chain]
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("model", [FABLE, "fable", "mythos"])
def test_cold_wake_of_a_flagship_parent_starts_its_child_on_the_opus_slot(model):
    provider, ran, chain = _cold_child(_runner(model))
    assert (provider, ran) == ("claude-btpr", OPUS)   # the session's own lane serves Opus: kept
    assert chain == [("claude-dtlr", "opus"), ("claude-alr", "opus"), ("cpa", "sol")]


@pytest.mark.parametrize("model,provider", [("sol", "cpa"), ("astra", "cpa"), (FABLE, "fable-only")])
def test_a_session_lane_without_opus_uses_the_configured_opus_lane(monkeypatch, model, provider):
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime)
    assert _cold_child(_runner(model, provider))[:2] == ("claude-alr", OPUS)


def test_warm_fork_of_the_same_fable_parent_still_starts_on_fable():
    live = _warm_parent()   # one completed turn on a Fable id
    parent, mode = _resolve(_runner(live=live))
    assert parent is live and mode == "fork"
    child = _wake_build(parent)
    try:
        assert child._inherit_route == "fork" and child.model == live.model and "fable" in child.model
    finally:
        child.close()
        live.close()


def test_no_opus_lane_never_runs_a_flagship_and_keeps_any_other_model(monkeypatch):
    def dead(*_a, **_k):
        raise RuntimeError("no credentials")

    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", dead)
    with pytest.raises(RuntimeError, match="opus"):   # becomes the claim's "dispatch failed" line to the home
        _resolve(_runner("astra", "cpa"))
    assert _cold_child(_runner("sol", "cpa"))[:2] == ("cpa", "gpt-6.2-sol")
