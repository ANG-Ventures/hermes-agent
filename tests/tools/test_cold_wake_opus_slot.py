"""t_fdefac57 (owner ruling 2026-12-23): a flagship chat's COLD wake runs on the ``opus`` slot; a warm fork, and a
cold wake of any other chat, on the chat's model; an operator override wins over the swap.

Cold = the owning chat has no live agent, so there is no prompt cache to reuse. Both cases go through
``resolve_parent`` and the real child builder; only the network and the credential reads are replaced.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway import kanban_boomerang_wake as ah
from tests.tools.test_boomerang_busy_parent_fork import _wake_build
from tests.tools.test_delegate_tool_fork_mode import _warm_parent
from agent.subagents.spawn import _build_child_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

OPUS, FABLE = "claude-opus-5-6", "claude-fable-5-2"
SLOTS = {"opus": OPUS, "sonnet": "claude-sonnet-5-2", "fable": FABLE, "mythos": "claude-mythos-5-2", "sol": "gpt-6.2-sol", "astra": "gpt-6.3-astra"}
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

    monkeypatch.setattr("gateway.kanban_wake_child_route.read_provider_routing", lambda: None)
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
    with patch("agent.subagents.config._load_config", return_value={}):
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


@pytest.mark.parametrize("model,provider", [("astra", "cpa"), (FABLE, "fable-only")])
def test_a_session_lane_without_opus_uses_the_configured_opus_lane(monkeypatch, model, provider):
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime)
    assert _cold_child(_runner(model, provider))[:2] == ("claude-alr", OPUS)


def test_a_session_seat_reserved_for_fable_uses_the_configured_opus_lane(monkeypatch):
    """t_a88e2722: the seat lists Opus and answers it 503 ``fable_reserved``."""
    from hermes_cli import kanban_provider_health as ph

    monkeypatch.setattr(ph, "seat_fable_reserved", lambda provider, _model: provider == "claude-btpr")
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime)
    assert _cold_child(_runner())[:2] == ("claude-alr", OPUS)
    monkeypatch.setattr(ph, "seat_fable_reserved", lambda *_a: True)   # the alias lane too
    assert "fable_reserved" in _resolve(_runner())[0]._cold_refusal


def test_a_cold_wake_never_asks_another_vendors_lane_for_opus(monkeypatch):
    """Prism bb7e90a67018: a model list can be a network read, and the answer could not be used."""
    from hermes_cli import model_registry

    asked = []
    monkeypatch.setattr(model_registry, "catalog_for", lambda p, **_k: asked.append(p) or CATALOG.get(p, ()))
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime)
    from gateway.kanban_wake_child_route import cold_route

    assert cold_route("astra", _runtime("cpa"), None)[1]["provider"] == "claude-alr"
    assert "cpa" not in asked


def test_a_relay_with_malformed_metadata_does_not_abort_a_cold_wake(monkeypatch, claude_lane_table):
    """Prism 2caad942316e, on the cold path: the raise would have failed the dispatch."""
    from hermes_cli import kanban_provider_health as ph

    monkeypatch.setitem(CATALOG, "claude-alx-27", (OPUS, FABLE))
    monkeypatch.setattr(ph, "_SEAT_TABLES", {})
    monkeypatch.setattr(ph, "_fetch", lambda *_a: {"fable_enforced_keys": ["sub-vps-27"], "fable_reserve": "on"})
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime)
    assert _cold_child(_runner(provider="claude-alx-27"))[:2] == ("claude-alr", OPUS)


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


_NO_FLAGSHIP = [(r["provider"], r["model"]) for r in CHAIN if r["model"] in ("opus", "sol")]


@pytest.mark.parametrize("model,provider,ran", [("sol", "cpa", "gpt-6.2-sol"), ("sonnet", "claude-btpr", "claude-sonnet-5-2"),
                                                (OPUS, "claude-alr", OPUS), ("duet", "claude-duet", "duet")])
def test_cold_wake_of_a_non_flagship_chat_keeps_its_model_and_lane_and_no_flagship_rung(model, provider, ran):
    assert _cold_child(_runner(model, provider)) == (provider, ran, _NO_FLAGSHIP)


@pytest.mark.parametrize("model,provider", [(OPUS, "claude-alr"), ("duet", "claude-duet")])
def test_a_spent_helper_chain_never_ends_on_the_flagship_of_the_chats_own_list(monkeypatch, model, provider):
    """t_c5b7a0f1 (opus_cold, duet_cold of the chain proof): every route refuses, only Fable would answer."""
    monkeypatch.setitem(CATALOG, "claude-dtlr", (OPUS, FABLE))
    ran = []

    def walk(kw):
        """The child's turn: its route, then the list it was built with, until a route answers."""
        parent = kw["parent_agent"]
        own = kw.get("provider")
        routes = [(own or parent.provider, kw.get("model") or parent.model)]
        routes += [] if own else [(r["provider"], r["model"]) for r in parent._fallback_chain]
        for n, (lane, name) in enumerate(routes):
            ran.append(name)
            answered = "fable" in name or "astra" in name
            if answered or n == len(routes) - 1:
                return {"status": "completed" if answered else "failed", "summary": "read", "api_calls": n + 1,
                        "model": name, "route": {"provider": lane, "model": name, "fallback_activated": n > 0}}

    _children, [reason] = _dispatched(monkeypatch, _runner(model, provider), result=walk, wake_child={
        "model": "opus", "provider": "claude-alr", "fallback": ["claude-alr/opus", "claude-dtlr/opus", "cpa/sol"]})
    assert not [m for m in ran if "fable" in m or "astra" in m]
    assert reason.startswith("child failed")
    assert ran[:4] == [OPUS, OPUS, "gpt-6.2-sol", model]   # the chain in its order, then the chat's own route


@pytest.mark.parametrize("fallback, cycles", [({"fallback": ["cpa/sol"]}, [1, 1, 1]), ({}, [5, 5])])
def test_a_helper_with_a_chain_leaves_an_overloaded_route_after_one_recovery_cycle(monkeypatch, fallback, cycles):
    """t_c5b7a0f1: five cycles held a helper 300 s on a 503 before its next route. With no chain: unchanged."""
    built = []

    def build(kw):
        with patch("agent.subagents.config._load_config", return_value={}):
            child = _build_child_agent(task_index=0, goal="read", context="brief", toolsets=None, model=None, max_iterations=5,
                                       task_count=1, parent_agent=kw["parent_agent"], inherit_parent_route=True)
        built.append(child._auto_recovery_cycles)
        child.close()
        return {"status": "failed", "error": "overloaded"}

    _dispatched(monkeypatch, _runner(OPUS, "claude-alr"), result=build, wake_child={"model": "opus", **fallback})
    assert built == cycles


@pytest.mark.parametrize("who", ["helper", "session ask", "its own subagent"])
def test_only_a_card_event_helper_of_a_live_chat_loses_the_flagship_rungs(who):
    """A live chat's list is the chat's: the child's copy is filtered, and its ladder is cut to one cycle with a chain."""
    from agent.subagents.card_event import HAS_CHAIN
    from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
    from terminal_backends.delegated_child_qos import CARD_EVENT_HELPER

    parent, _mode = _resolve(_runner("sol", "cpa"))
    parent._fallback_chain = [dict(r) for r in CHAIN]   # as a gateway turn builds it
    whole = [(r["provider"], r["model"]) for r in CHAIN]
    tokens = [(v, v.set(x)) for v, x in ((CARD_EVENT_HELPER, who != "session ask"), (HAS_CHAIN, True),
                                         (DETACHED_FROM_PARENT_TURN, object() if who == "its own subagent" else parent))]
    try:
        with patch("agent.subagents.config._load_config", return_value={}):
            child = _build_child_agent(task_index=0, goal="read", context="brief", toolsets=None, model=None, max_iterations=5,
                                       task_count=1, parent_agent=parent, inherit_parent_route=True)
    finally:
        for var, token in tokens:
            var.reset(token)
    try:
        assert [(r["provider"], r["model"]) for r in child._fallback_chain] == (_NO_FLAGSHIP if who == "helper" else whole)
        assert child._auto_recovery_cycles == (1 if who == "helper" else parent._auto_recovery_cycles) != 0
        assert len(parent._fallback_chain) == len(CHAIN) and parent._auto_recovery_cycles == 5
    finally:
        child.close()
        parent.close()


def _dead(*_a, **_k):
    raise RuntimeError("no credentials")


def _dispatched(monkeypatch, runner, *, card=None, wake_child=None, result=None):
    """``(children started, failure reasons)`` of one cold wake through the real dispatcher; every child fails,
    or ends as ``result(kwargs)`` says."""
    from gateway import kanban_wake_child_route as wcr
    from agent.subagents import spawn as delegate_tool

    children, reasons = [], []
    claim = {"key": "c1", "task_id": "t_1", "delegation_id": "d1", "home_sid": HOME.session_id, "wake_model": card,
             "event_id": 7}

    class State:
        path = ah.state_path()   # the emergency stop is read beside it

        def get_claim(self, _key):
            return dict(claim)

        def update_claim(self, _key, unless_state=(), **kw):
            claim.update(kw)
            return dict(claim)

    async def fail(_runner, _entry, reason, _state, *_a, **_kw):
        reasons.append(reason)

    def delegate(**kw):
        parent = kw["parent_agent"]
        children.append((kw.get("provider") or parent.provider, kw.get("model") or parent.model))
        return json.dumps({"results": [result(kw) if result else {"status": "failed", "error": "stop here"}]})

    monkeypatch.setattr(wcr, "_delegation_cfg", lambda: {"boomerang": {"wake_child": wake_child or {}}})
    monkeypatch.setattr(delegate_tool, "delegate_task", delegate)
    monkeypatch.setattr(ah, "build_goal", lambda _entry: "read the card")
    monkeypatch.setattr(ah, "ledger_append", lambda *_a, **_k: None)
    monkeypatch.setattr(ah, "_fail", fail)
    asyncio.run(ah._run_entry_scoped(runner, dict(claim), State()))
    return children, reasons


@pytest.mark.parametrize("override", [{"card": "sol"}, {"wake_child": {"model": "sol"}}])
@pytest.mark.parametrize("opus_lane", ["works", "dead"])
def test_an_override_wins_over_the_cold_swap(monkeypatch, override, opus_lane):
    """The override is read against the chat's own lane (cpa), not Opus's. The child fails here, so the rerun
    shows too: on Opus, and none at all (never the flagship) when no Opus lane works."""
    works = opus_lane == "works"
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime if works else _dead)
    children, _reasons = _dispatched(monkeypatch, _runner("astra", "cpa"), **override)
    assert children == [("cpa", "gpt-6.2-sol")] + ([("claude-alr", OPUS)] if works else [])


@pytest.mark.parametrize("why", ["no credentials", "provider routing filters are configured"])
def test_a_flagship_wake_with_no_usable_opus_lane_starts_no_child(monkeypatch, why):
    runner = _runner("astra", "cpa")
    filtered = why != "no credentials"   # another lane would send the brief without the filter
    runner._provider_routing = {"data_collection": "deny"} if filtered else {}
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime if filtered else _dead)
    children, [reason] = _dispatched(monkeypatch, runner)
    assert children == [] and why in reason and "not run on astra" in reason


@pytest.mark.parametrize("card", [None, "opus"])
def test_the_relay_seat_table_is_never_read_on_the_event_loop(monkeypatch, claude_lane_table, card):
    """``seat_fable_reserved`` does a blocking HTTP read. Through the real dispatcher, the cold swap
    (``_db_parent``) and an override (``_wake_route``) both make it on a worker thread."""
    from hermes_cli import kanban_provider_health as ph
    from hermes_cli import model_switch

    on_loop = []

    def fetch(*_a):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return {"fable_enforced_keys": []}

    class NeverKept(dict):   # every lookup reads, so no call site hides behind an earlier one's table
        def __setitem__(self, *_a):
            pass

    # The table is read only for a one-seat lane: here the one the operator named for Opus.
    monkeypatch.setitem(CATALOG, "claude-alx-27", (OPUS, FABLE))
    monkeypatch.setattr(model_switch, "_load_direct_aliases", lambda *_a: (
        {"opus": model_switch.DirectAlias(model="opus", provider="claude-alx-27", base_url="")}, True))
    monkeypatch.setattr(ph, "_SEAT_TABLES", NeverKept())
    monkeypatch.setattr(ph, "_fetch", fetch)
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _runtime)
    children, _reasons = _dispatched(monkeypatch, _runner(provider="claude-alx-26"), card=card)
    assert children and set(children) == {("claude-alx-27", OPUS)}
    assert len(on_loop) >= (2 if card else 1) and not any(on_loop)
